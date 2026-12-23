from __future__ import annotations
import fcntl, os, sqlite3, time
from contextlib import contextmanager
from pathlib import Path
from .common import (
    ConflictError,
    Error,
    assert_no_secret_recursive,
    parse,
    pretty,
    tokenize_search,
    write_atomic,
    xdg_data_home,
)

NETWORK_FS = frozenset({
    "nfs", "nfs4", "cifs", "smb", "smb2", "smb3", "smbfs",
    "sshfs", "fuse.sshfs", "afp", "afpfs", "9p", "davfs",
    "fuse.rclone", "glusterfs", "ceph", "lustre", "ncpfs", "vboxsf",
})

MIN_SQLITE_VERSION = (3, 35, 0)
SCHEMA_VERSION = 2

_MIGRATION_V1 = """
CREATE TABLE IF NOT EXISTS sequences (
    prefix TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    objective TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    domain_workflow TEXT NOT NULL,
    extensions_json TEXT NOT NULL DEFAULT '[]',
    composed_workflow_json TEXT NOT NULL,
    workflow_digest TEXT NOT NULL,
    current_node TEXT,
    completed_nodes_json TEXT NOT NULL DEFAULT '[]',
    needs_recheck_nodes_json TEXT NOT NULL DEFAULT '[]',
    overrides_json TEXT NOT NULL DEFAULT '{}',
    base_sha TEXT,
    branch TEXT,
    reopen_reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS task_dependencies (
    task_id TEXT NOT NULL,
    depends_on_task_id TEXT NOT NULL,
    PRIMARY KEY (task_id, depends_on_task_id),
    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE,
    FOREIGN KEY (depends_on_task_id) REFERENCES tasks(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS task_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT 'user',
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS checkpoints (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    task_revision INTEGER NOT NULL,
    summary TEXT NOT NULL,
    next_steps_json TEXT NOT NULL DEFAULT '[]',
    blockers_json TEXT NOT NULL DEFAULT '[]',
    head_sha TEXT,
    branch TEXT,
    git_index_digest TEXT,
    dirty_paths_json TEXT NOT NULL DEFAULT '[]',
    file_digests_json TEXT NOT NULL DEFAULT '{}',
    conflicts_json TEXT NOT NULL DEFAULT '[]',
    renames_json TEXT NOT NULL DEFAULT '[]',
    submodules_json TEXT NOT NULL DEFAULT '[]',
    coverage_status TEXT NOT NULL,
    omitted_files_count INTEGER NOT NULL DEFAULT 0,
    omitted_reasons_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS workspace_bindings (
    workspace_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS missions (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    role TEXT NOT NULL,
    objective TEXT NOT NULL,
    status TEXT NOT NULL,
    assigned_to TEXT,
    native_session_id TEXT,
    read_scope_json TEXT NOT NULL DEFAULT '[]',
    write_scope_json TEXT NOT NULL DEFAULT '[]',
    base_sha TEXT,
    worktree_path TEXT,
    branch TEXT,
    acceptance_criteria_json TEXT NOT NULL DEFAULT '[]',
    output_contract TEXT NOT NULL DEFAULT '',
    result_summary TEXT,
    evidence_json TEXT NOT NULL DEFAULT '[]',
    reviewed_by TEXT,
    review_reason TEXT,
    integrated_sha TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS mission_dependencies (
    mission_id TEXT NOT NULL,
    depends_on_mission_id TEXT NOT NULL,
    PRIMARY KEY (mission_id, depends_on_mission_id),
    FOREIGN KEY (mission_id) REFERENCES missions(id) ON DELETE CASCADE,
    FOREIGN KEY (depends_on_mission_id) REFERENCES missions(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS agent_board (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    mission_id TEXT,
    role TEXT NOT NULL,
    kind TEXT NOT NULL,
    topic TEXT NOT NULL,
    content TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS worktrees (
    slot TEXT NOT NULL,
    task_id TEXT NOT NULL,
    mission_id TEXT,
    path TEXT NOT NULL,
    branch TEXT NOT NULL,
    base_sha TEXT,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    cleaned_at TEXT,
    PRIMARY KEY (task_id, slot),
    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS task_memory (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    kind TEXT NOT NULL,
    content TEXT NOT NULL,
    status TEXT NOT NULL,
    source_path TEXT,
    source_line INTEGER,
    tags_json TEXT NOT NULL DEFAULT '[]',
    invalidate_on_json TEXT NOT NULL DEFAULT '[]',
    observed_sha TEXT,
    verified_sha TEXT,
    verified_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS personal_memory (
    id TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    project_id TEXT,
    revision INTEGER NOT NULL DEFAULT 1,
    kind TEXT NOT NULL,
    content TEXT NOT NULL,
    status TEXT NOT NULL,
    source_path TEXT,
    source_line INTEGER,
    tags_json TEXT NOT NULL DEFAULT '[]',
    invalidate_on_json TEXT NOT NULL DEFAULT '[]',
    observed_sha TEXT,
    verified_sha TEXT,
    verified_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS knowledge_proposals (
    id TEXT PRIMARY KEY,
    target_id TEXT,
    revision INTEGER NOT NULL DEFAULT 1,
    source_ref TEXT NOT NULL,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    source_path TEXT,
    source_line INTEGER,
    tags_json TEXT NOT NULL DEFAULT '[]',
    invalidate_on_json TEXT NOT NULL DEFAULT '[]',
    observed_sha TEXT,
    verified_sha TEXT,
    evidence_json TEXT NOT NULL DEFAULT '[]',
    content_digest TEXT NOT NULL,
    evidence_digest TEXT NOT NULL,
    approved_content_digest TEXT,
    approved_evidence_digest TEXT,
    approved_head_sha TEXT,
    checked_at TEXT,
    published_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

_MIGRATION_V2_INDEXES: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status)",
    "CREATE INDEX IF NOT EXISTS idx_checkpoints_task_created ON checkpoints(task_id, created_at DESC, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_missions_task_status ON missions(task_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_board_task_kind ON agent_board(task_id, kind)",
    "CREATE INDEX IF NOT EXISTS idx_task_memory_task_status ON task_memory(task_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_personal_memory_scope_status ON personal_memory(scope, status)",
    "CREATE INDEX IF NOT EXISTS idx_proposals_status ON knowledge_proposals(status)",
)

_MIGRATION_V2_FTS5: tuple[str, ...] = (
    """CREATE VIRTUAL TABLE IF NOT EXISTS task_memory_fts USING fts5(
        mem_id UNINDEXED, content, kind, tags, source_path,
        tokenize='unicode61 remove_diacritics 2'
    )""",
    """CREATE VIRTUAL TABLE IF NOT EXISTS personal_memory_fts USING fts5(
        mem_id UNINDEXED, content, kind, tags, source_path,
        tokenize='unicode61 remove_diacritics 2'
    )""",
    "DELETE FROM task_memory_fts",
    "INSERT INTO task_memory_fts(mem_id, content, kind, tags, source_path) "
    "SELECT id, content, kind, tags_json, COALESCE(source_path, '') FROM task_memory",
    "DELETE FROM personal_memory_fts",
    "INSERT INTO personal_memory_fts(mem_id, content, kind, tags, source_path) "
    "SELECT id, content, kind, tags_json, COALESCE(source_path, '') FROM personal_memory",
    """CREATE TRIGGER IF NOT EXISTS task_memory_fts_ai AFTER INSERT ON task_memory BEGIN
        INSERT INTO task_memory_fts(mem_id, content, kind, tags, source_path)
        VALUES (new.id, new.content, new.kind, new.tags_json, COALESCE(new.source_path, ''));
    END""",
    """CREATE TRIGGER IF NOT EXISTS task_memory_fts_au AFTER UPDATE ON task_memory BEGIN
        DELETE FROM task_memory_fts WHERE mem_id = old.id;
        INSERT INTO task_memory_fts(mem_id, content, kind, tags, source_path)
        VALUES (new.id, new.content, new.kind, new.tags_json, COALESCE(new.source_path, ''));
    END""",
    """CREATE TRIGGER IF NOT EXISTS task_memory_fts_ad AFTER DELETE ON task_memory BEGIN
        DELETE FROM task_memory_fts WHERE mem_id = old.id;
    END""",
    """CREATE TRIGGER IF NOT EXISTS personal_memory_fts_ai AFTER INSERT ON personal_memory BEGIN
        INSERT INTO personal_memory_fts(mem_id, content, kind, tags, source_path)
        VALUES (new.id, new.content, new.kind, new.tags_json, COALESCE(new.source_path, ''));
    END""",
    """CREATE TRIGGER IF NOT EXISTS personal_memory_fts_au AFTER UPDATE ON personal_memory BEGIN
        DELETE FROM personal_memory_fts WHERE mem_id = old.id;
        INSERT INTO personal_memory_fts(mem_id, content, kind, tags, source_path)
        VALUES (new.id, new.content, new.kind, new.tags_json, COALESCE(new.source_path, ''));
    END""",
    """CREATE TRIGGER IF NOT EXISTS personal_memory_fts_ad AFTER DELETE ON personal_memory BEGIN
        DELETE FROM personal_memory_fts WHERE mem_id = old.id;
    END""",
)


def has_fts5(conn: sqlite3.Connection) -> bool:
    try:
        rows = conn.execute("PRAGMA compile_options").fetchall()
        return any("FTS5" in str(r[0]).upper() for r in rows)
    except sqlite3.Error:
        return False


def _parse_sqlite_version(ver: str) -> tuple[int, int, int]:
    parts = ver.split(".")
    nums = []
    for p in parts[:3]:
        try:
            nums.append(int(p))
        except ValueError:
            nums.append(0)
    while len(nums) < 3:
        nums.append(0)
    return (nums[0], nums[1], nums[2])


def check_sqlite_version() -> dict:
    ver_str = sqlite3.sqlite_version
    ver = _parse_sqlite_version(ver_str)
    if ver < MIN_SQLITE_VERSION:
        raise Error(
            f"SQLite {ver_str} is too old; minimum required is "
            f"{'.'.join(map(str, MIN_SQLITE_VERSION))}"
        )
    wal_warning = None
    if ver < (3, 44, 6) or ((3, 45, 0) <= ver <= (3, 50, 6)) or ((3, 51, 0) <= ver <= (3, 51, 2)):
        wal_warning = (
            f"SQLite {ver_str} is affected by a rare inter-process WAL concurrency bug "
            "fixed in 3.44.6 / 3.50.7 / 3.51.3. Prefer upgrading SQLite in production."
        )
    return {"version": ver_str, "qualified_min": True, "wal_warning": wal_warning}


def _unescape_mount_path(p: str) -> str:
    return p.replace("\\040", " ").replace("\\011", "\t").replace("\\012", "\n").replace("\\134", "\\")


def _detect_mount_fstype(target: Path) -> str | None:
    """Return filesystem type for target by inspecting /proc/mounts (longest prefix match)."""
    mounts_file = Path("/proc/mounts")
    if not mounts_file.exists():
        return None
    target_str = str(target.resolve())
    best_len = -1
    best_fs: str | None = None
    try:
        content = mounts_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in content.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        mp = _unescape_mount_path(parts[1])
        fstype = parts[2].lower()
        if target_str == mp or target_str.startswith(mp.rstrip("/") + "/"):
            if len(mp) > best_len:
                best_len = len(mp)
                best_fs = fstype
    return best_fs


def detect_filesystem(path: Path) -> dict:
    p = Path(path).expanduser().resolve()
    probe = p
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    fstype = _detect_mount_fstype(probe)
    is_network = bool(fstype and (fstype in NETWORK_FS or any(fstype.startswith(n + ".") for n in ("nfs", "smb", "cifs"))))
    return {
        "path": str(p),
        "probe": str(probe),
        "fstype": fstype or "unknown",
        "is_network": is_network,
        "detection_exhaustive": fstype is not None,
    }


def _ensure_local_qualified(path: Path, user_cfg: dict | None = None) -> dict:
    info = detect_filesystem(path)
    if info["is_network"]:
        raise Error(
            f"Refusing concurrent SQLite storage on network filesystem ({info['fstype']}) at {info['path']}. "
            "Set AIGOV_LOCAL_DATA_DIR or user.json 'local_data_dir' to a qualified local disk path."
        )
    qualified_paths = set((user_cfg or {}).get("qualified_data_dirs") or [])
    info["explicitly_qualified"] = str(Path(path).expanduser().resolve()) in qualified_paths
    return info


def resolve_data_root(user_cfg: dict | None = None, repo_root: Path | None = None) -> Path:
    env_dir = os.environ.get("AIGOV_LOCAL_DATA_DIR")
    if env_dir:
        root = Path(env_dir).expanduser().resolve()
    elif user_cfg and user_cfg.get("local_data_dir"):
        root = Path(str(user_cfg["local_data_dir"])).expanduser().resolve()
    else:
        root = (xdg_data_home() / "aigov").resolve()
    if repo_root is not None:
        rr = Path(repo_root).resolve()
        if root == rr or rr in root.parents:
            raise Error("Local data directory must be outside repository")
    _ensure_local_qualified(root, user_cfg=user_cfg)
    return root


def _ensure_private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def _chmod_private_file(path: Path) -> None:
    if path.exists():
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


class SafeJSONStore:
    """Private JSON storage enforcing secret & hidden-instruction checks on BOTH write and read."""

    @staticmethod
    def write_json(path: Path, data, mode: int = 0o600, check_paths: bool = False) -> None:
        assert_no_secret_recursive(data, label=str(path), check_paths=check_paths)
        path = Path(path)
        _ensure_private_dir(path.parent)
        write_atomic(path, pretty(data), mode=mode)

    @staticmethod
    def read_json(path: Path, label: str | None = None, check_paths: bool = False):
        path = Path(path)
        data = parse(path.read_bytes(), label or str(path))
        assert_no_secret_recursive(data, label=label or str(path), check_paths=check_paths)
        return data


def check_row_clean(row: dict, label: str = "db_row") -> dict:
    assert_no_secret_recursive(row, label=label)
    return row


class SQLiteManager:
    """Local qualified SQLite manager with WAL, BEGIN IMMEDIATE retries, migrations, and safe backups."""

    def __init__(self, db_path: Path, user_cfg: dict | None = None, repo_root: Path | None = None):
        self.db_path = Path(db_path).expanduser().resolve()
        if repo_root is not None:
            rr = Path(repo_root).resolve()
            if self.db_path == rr or rr in self.db_path.parents:
                raise Error("SQLite database must reside outside the repository")
        self.sqlite_info = check_sqlite_version()
        self.fs_info = _ensure_local_qualified(self.db_path, user_cfg=user_cfg)
        _ensure_private_dir(self.db_path.parent)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    def _chmod_all(self) -> None:
        for suffix in ("", "-wal", "-shm", "-journal"):
            _chmod_private_file(Path(str(self.db_path) + suffix))

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            for attempt in range(5):
                try:
                    conn.execute("PRAGMA journal_mode = WAL")
                    break
                except sqlite3.OperationalError as e:
                    if "locked" in str(e).lower() or "busy" in str(e).lower():
                        if attempt == 4:
                            raise Error(f"SQLite database busy during init: {e}") from e
                        time.sleep(0.05 * (attempt + 1))
                    else:
                        raise Error(f"SQLite init failed: {e}") from e
            for attempt in range(5):
                try:
                    conn.execute("BEGIN EXCLUSIVE")
                    cur_ver = conn.execute("PRAGMA user_version").fetchone()[0]
                    if cur_ver < 1:
                        for stmt in _MIGRATION_V1.split(";"):
                            s = stmt.strip()
                            if s:
                                conn.execute(s)
                        conn.execute("PRAGMA user_version = 1")
                        cur_ver = 1
                    if cur_ver < 2:
                        for stmt in _MIGRATION_V2_INDEXES:
                            conn.execute(stmt)
                        if has_fts5(conn):
                            for stmt in _MIGRATION_V2_FTS5:
                                conn.execute(stmt)
                        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                    conn.execute("COMMIT")
                    break
                except sqlite3.OperationalError as e:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    if "locked" in str(e).lower() or "busy" in str(e).lower():
                        if attempt == 4:
                            raise Error(f"SQLite database busy during migration: {e}") from e
                        time.sleep(0.05 * (attempt + 1))
                    else:
                        raise Error(f"SQLite migration failed: {e}") from e
        finally:
            conn.close()
        self._chmod_all()

    @contextmanager
    def read(self):
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def write_tx(self):
        """Acquire BEGIN IMMEDIATE with bounded retries on SQLITE_BUSY/LOCKED."""
        conn = self._connect()
        try:
            for attempt in range(5):
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    break
                except sqlite3.OperationalError as e:
                    if "locked" in str(e).lower() or "busy" in str(e).lower():
                        if attempt == 4:
                            raise Error(f"SQLite write lock timeout: {e}") from e
                        time.sleep(0.04 * (attempt + 1))
                    else:
                        raise Error(f"SQLite error: {e}") from e
            try:
                yield conn
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        finally:
            conn.close()
            self._chmod_all()

    def next_id(self, conn: sqlite3.Connection, prefix: str, width: int = 3) -> str:
        conn.execute(
            "INSERT INTO sequences(prefix, value) VALUES(?, 1) "
            "ON CONFLICT(prefix) DO UPDATE SET value = value + 1",
            (prefix,),
        )
        val = conn.execute("SELECT value FROM sequences WHERE prefix = ?", (prefix,)).fetchone()[0]
        return f"{prefix}-{val:0{width}d}"

    def quick_check(self) -> dict:
        with self.read() as conn:
            res = conn.execute("PRAGMA quick_check").fetchone()[0]
            ver = conn.execute("PRAGMA user_version").fetchone()[0]
            fts = has_fts5(conn)
        return {"ok": str(res).lower() == "ok", "result": str(res), "schema_version": int(ver), "fts5": fts}

    def fts_search(self, table_fts: str, query: str, limit: int = 100) -> dict[str, float] | None:
        """Query FTS5 index with BM25 ranking (returns None if FTS5 unavailable)."""
        if table_fts not in ("task_memory_fts", "personal_memory_fts"):
            raise Error(f"Invalid FTS table: {table_fts}")
        tokens = tokenize_search(query)
        if not tokens:
            return None
        with self.read() as conn:
            if not has_fts5(conn):
                return None
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table_fts,),
            ).fetchone()
            if not exists:
                return None
            # Build safe FTS5 OR expression with prefix matching for >=4-char terms;
            # BM25 naturally ranks documents matching more distinct terms higher.
            parts = [f'"{t}"*' if len(t) >= 4 else f'"{t}"' for t in dict.fromkeys(tokens)]
            expr = " OR ".join(parts)
            try:
                rows = conn.execute(
                    f"SELECT mem_id, bm25({table_fts}) AS rank FROM {table_fts} "
                    f"WHERE {table_fts} MATCH ? ORDER BY rank LIMIT ?",
                    (expr, max(1, limit)),
                ).fetchall()
            except sqlite3.Error:
                return None
        return {str(r["mem_id"]): float(r["rank"]) for r in rows}

    def backup(self, dest_path: Path) -> Path:
        dest = Path(dest_path).expanduser().resolve()
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.parent / f".aigov-backup-{os.getpid()}-{int(time.time() * 1000)}.db"
        src_conn = self._connect()
        dst_conn = sqlite3.connect(str(tmp))
        try:
            src_conn.backup(dst_conn)
            dst_conn.close()
            os.chmod(tmp, 0o600)
            os.replace(tmp, dest)
        except Exception:
            try:
                dst_conn.close()
            except sqlite3.Error:
                pass
            if tmp.exists():
                tmp.unlink()
            raise
        finally:
            src_conn.close()
        return dest

    def write_projection_if_current(
        self,
        lock_path: Path,
        target_path: Path,
        content_bytes: bytes,
        task_id: str,
        expected_revision: int,
    ) -> bool:
        """Atomically write a Markdown projection only if DB revision still equals expected_revision."""
        marker = f"<!-- aigov-revision: {expected_revision} -->".encode("utf-8")
        if marker not in content_bytes:
            content_bytes = marker + b"\n" + content_bytes
        _ensure_private_dir(lock_path.parent)
        _ensure_private_dir(target_path.parent)
        with open(lock_path, "a+") as lf:
            _chmod_private_file(lock_path)
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                with self.read() as conn:
                    row = conn.execute("SELECT revision FROM tasks WHERE id = ?", (task_id,)).fetchone()
                if row is None or int(row["revision"]) != expected_revision:
                    return False
                write_atomic(target_path, content_bytes, mode=0o600)
                return True
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def expect_revision(updated_rows: int, conn: sqlite3.Connection, table: str, entity_id: str, expected: int) -> None:
    if updated_rows == 1:
        return
    row = conn.execute(f"SELECT revision FROM {table} WHERE id = ?", (entity_id,)).fetchone()
    current = int(row["revision"]) if row is not None else None
    raise ConflictError(entity_id, expected, current)
