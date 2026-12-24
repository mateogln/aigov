from __future__ import annotations
import fnmatch, os, re, subprocess, threading
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit, urlunsplit
from .common import Error, SECRET, SENSITIVE, digest, git, parse, repo_root, run, safe_rel, within

# Re-exported for backwards compatibility with v0.1.0 imports.
__all__ = [
    "SENSITIVE",
    "SECRET",
    "CODE_EXT",
    "GENERATED",
    "generated",
    "local_artifact",
    "classify_agent_surface",
    "alternate_instruction",
    "Entry",
    "Snapshot",
    "WorkingTreeSnapshot",
    "RepoIdentity",
    "normalize_origin",
    "repo_identity",
    "head_sha",
    "current_branch",
    "commit_exists",
    "ahead_behind",
    "diff_name_only",
    "path_exists_in_commit",
    "working_tree_state",
    "list_worktrees",
    "add_worktree",
    "remove_worktree",
    "is_branch_merged",
]

CODE_EXT = {
    ".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".java", ".kt", ".go", ".rs", ".cs", ".rb", ".php",
    ".cpp", ".c", ".h", ".swift", ".sql", ".sh", ".vue", ".svelte",
}
GENERATED = (".agents/", "AGENTS.md")
_CONFLICT_CODES = frozenset({"DD", "AU", "UD", "UA", "DU", "AA", "UU"})
_DEFAULT_PORTS = {"http": 80, "https": 443, "ssh": 22, "git": 9418, "git+ssh": 22}
_SCP_ORIGIN = re.compile(r"^(?:(?P<user>[^@:/]+)@)?(?P<host>[^:/]+):(?P<path>.+)$")


def generated(p: str) -> bool:
    return p == "AGENTS.md" or p.startswith(".agents/")


def local_artifact(p: str) -> bool:
    parts = PurePosixPath(p).parts
    return (
        any(x in ("AGENTS.local.md", "AGENTS.override.md", "CLAUDE.local.md", ".aigov-local", "aigov-local.json", "aigov-local") for x in parts)
        or p == ".opencode/aigov-local.jsonc"
        or (p.startswith(".opencode/") and ("profile-" in p or "/memory/" in p))
    )


def classify_agent_surface(p: str) -> str | None:
    """Classify versioned agent-influencing surfaces in a repository (C01)."""
    if p == "AGENTS.md" or p.startswith(".agents/"):
        return None
    parts = PurePosixPath(p).parts
    name = PurePosixPath(p).name
    if name in ("AGENTS.md", "CLAUDE.md", "AGENTS.override.md"):
        return "instructions"
    if name in ("opencode.json", "opencode.jsonc"):
        return "config"
    if ".opencode" in parts:
        idx = parts.index(".opencode")
        rest = parts[idx + 1:]
        if not rest:
            return "config"
        head = rest[0]
        if head in ("plugins", "plugin"):
            return "plugin"
        if head in ("commands", "command"):
            return "command"
        if head in ("agents", "agent"):
            return "agent"
        if head in ("skills", "skill"):
            return "skill"
        return "config"
    if ".claude" in parts:
        idx = parts.index(".claude")
        rest = parts[idx + 1:]
        if rest and rest[0] in ("skills", "skill"):
            return "skill"
        if rest and rest[0] in ("commands", "command"):
            return "command"
        if rest and rest[0] in ("agents", "agent"):
            return "agent"
        return "config"
    return None


def alternate_instruction(p: str) -> bool:
    return classify_agent_surface(p) is not None


@dataclass
class Entry:
    path: str
    oid: str
    mode: str
    size: int


class Snapshot:
    def __init__(self, root, ref: str = "HEAD"):
        self.root = repo_root(root)
        self.sha = (
            git(self.root, "write-tree")
            if ref == "INDEX"
            else git(self.root, "rev-parse", "--verify", ref + "^{commit}")
        ).decode().strip()
        self._batch = None
        self._lock = threading.Lock()
        self.entries: dict[str, Entry] = {}
        for rec in git(self.root, "ls-tree", "-rlz", self.sha).split(b"\0"):
            if not rec:
                continue
            meta, path_b = rec.split(b"\t", 1)
            mode, _kind, oid, size = meta.decode().split()
            path = safe_rel(path_b.decode("utf-8", "strict"))
            self.entries[path] = Entry(path, oid, mode, int(size) if size != "-" else 0)

    def __enter__(self) -> "Snapshot":
        return self

    def __exit__(self, *exc) -> bool:
        self.close()
        return False

    def read(self, path: str, max_bytes: int = 2_000_000) -> bytes:
        e = self.entries.get(path)
        if not e:
            raise Error(f"Missing tracked file: {path}")
        if e.mode not in ("100644", "100755"):
            raise Error(f"Non-regular file refused: {path}")
        if e.size > max_bytes:
            raise Error(f"File too large ({e.size} > {max_bytes} bytes): {path}")
        with self._lock:
            if self._batch is None:
                self._batch = subprocess.Popen(
                    ["git", "-C", str(self.root), "cat-file", "--batch"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
            b = self._batch
            try:
                b.stdin.write(e.oid.encode() + b"\n")
                b.stdin.flush()
                header = b.stdout.readline().split()
                if len(header) != 3 or header[1] != b"blob" or int(header[2]) != e.size:
                    raise Error(f"Invalid blob: {path}")
                blob = b.stdout.read(e.size)
                if len(blob) != e.size or b.stdout.read(1) != b"\n":
                    raise Error(f"Truncated blob: {path}")
                return blob
            except (OSError, ValueError) as err:
                raise Error(f"Git blob read failed: {path}") from err

    def iter_chunks(self, path: str, chunk_size: int = 1_048_576):
        e = self.entries.get(path)
        if not e:
            raise Error(f"Missing tracked file: {path}")
        if e.mode not in ("100644", "100755"):
            raise Error(f"Non-regular file refused: {path}")
        if e.size <= 2_000_000:
            data = self.read(path, max_bytes=2_000_000)
            for i in range(0, len(data), chunk_size):
                yield data[i : i + chunk_size]
            return
        proc = subprocess.Popen(
            ["git", "-C", str(self.root), "cat-file", "blob", e.oid],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        completed = False
        try:
            assert proc.stdout is not None
            while True:
                chunk = proc.stdout.read(chunk_size)
                if not chunk:
                    break
                yield chunk
            completed = True
        finally:
            if proc.stdout is not None:
                proc.stdout.close()
            if not completed:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                if proc.stderr is not None:
                    proc.stderr.close()
            else:
                err_out = proc.stderr.read() if proc.stderr is not None else b""
                if proc.stderr is not None:
                    proc.stderr.close()
                rc = proc.wait()
                if rc != 0:
                    raise Error(f"Git blob stream failed for {path}: {err_out.decode(errors='replace')[-500:]}")

    def close(self) -> None:
        if self._batch:
            b = self._batch
            self._batch = None
            try:
                b.stdin.close()
                b.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                b.kill()
                b.wait()
            finally:
                b.stdout.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def json(self, path: str):
        return parse(self.read(path), path)

    def text(self, path: str, max_bytes: int = 2_000_000) -> str:
        try:
            t = self.read(path, max_bytes).decode("utf-8")
            if "\0" in t:
                raise UnicodeError("binary")
            return t
        except UnicodeError as e:
            raise Error(f"Non UTF-8/binary: {path}") from e

    def exclusions(self) -> list[str]:
        if ".aigovignore" not in self.entries:
            return []
        return [s.strip() for s in self.text(".aigovignore").splitlines() if s.strip() and not s.lstrip().startswith("#")]

    def eligible(self):
        patterns = self.exclusions()
        for p, e in sorted(self.entries.items()):
            if (
                generated(p)
                or local_artifact(p)
                or SENSITIVE.search(p)
                or e.mode not in ("100644", "100755")
                or e.size > 500_000
                or any(fnmatch.fnmatchcase(p, g) for g in patterns)
            ):
                continue
            if any(part in ("node_modules", "vendor", "dist", "build", ".git") for part in PurePosixPath(p).parts):
                continue
            try:
                t = self.text(p, 500_000)
            except Error:
                continue
            if SECRET.search(t):
                continue
            yield p, t, e


class WorkingTreeSnapshot:
    """Non-destructive read-only snapshot overlaying working-tree edits & untracked files onto HEAD.

    Intended strictly for local developer feedback ('aigov verify --working-tree');
    never authoritative and strictly forbidden in CI.
    """

    def __init__(self, root):
        self.root = repo_root(root)
        self._head_snap: Snapshot | None = None
        self.entries: dict[str, Entry] = {}
        self._disk_paths: set[str] = set()
        self.changed_paths: set[str] = set()

        h = head_sha(self.root)
        self.sha = f"WORKING_TREE@{h[:12]}" if h else "WORKING_TREE"
        if h:
            self._head_snap = Snapshot(self.root, "HEAD")
            self.entries = dict(self._head_snap.entries)

        status_res = run(
            ["git", "-C", str(self.root), "status", "--porcelain=v1", "-z", "-uall"],
            check=True,
        )
        records, _conflicts, _renames = _parse_porcelain_z(status_res.stdout)
        for rec in records:
            xy = rec["xy"]
            rel = rec["path"]
            orig = rec["orig_path"]
            if orig:
                try:
                    safe_orig = safe_rel(orig)
                    self.entries.pop(safe_orig, None)
                    self.changed_paths.add(safe_orig)
                except Error:
                    pass
            try:
                safe_p = safe_rel(rel)
            except Error:
                continue
            self.changed_paths.add(safe_p)
            # Deleted from working tree
            if xy[1] == "D" or (xy[0] == "D" and xy[1] == " "):
                self.entries.pop(safe_p, None)
                continue
            try:
                full = within(self.root, safe_p)
            except Error:
                # Symlink or unsafe path: record non-regular mode so checks handle/refuse it safely.
                self.entries[safe_p] = Entry(safe_p, "0" * 40, "120000", 0)
                self._disk_paths.add(safe_p)
                continue
            if not full.exists():
                self.entries.pop(safe_p, None)
                continue
            if full.is_dir():
                continue
            st = full.stat()
            mode = "100755" if (st.st_mode & 0o111) else "100644"
            self.entries[safe_p] = Entry(safe_p, "working-tree", mode, st.st_size)
            self._disk_paths.add(safe_p)

    def __enter__(self) -> "WorkingTreeSnapshot":
        return self

    def __exit__(self, *exc) -> bool:
        self.close()
        return False

    def close(self) -> None:
        if self._head_snap is not None:
            self._head_snap.close()
            self._head_snap = None

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def read(self, path: str, max_bytes: int = 2_000_000) -> bytes:
        e = self.entries.get(path)
        if not e:
            raise Error(f"Missing file in working tree snapshot: {path}")
        if e.mode not in ("100644", "100755"):
            raise Error(f"Non-regular file refused: {path}")
        if e.size > max_bytes:
            raise Error(f"File too large ({e.size} > {max_bytes} bytes): {path}")
        if path in self._disk_paths or self._head_snap is None:
            full = within(self.root, path)
            try:
                data = full.read_bytes()
            except OSError as err:
                raise Error(f"Working tree read failed: {path}") from err
            if len(data) > max_bytes:
                raise Error(f"File too large ({len(data)} > {max_bytes} bytes): {path}")
            return data
        return self._head_snap.read(path, max_bytes=max_bytes)

    def iter_chunks(self, path: str, chunk_size: int = 1_048_576):
        e = self.entries.get(path)
        if not e:
            raise Error(f"Missing file in working tree snapshot: {path}")
        if e.mode not in ("100644", "100755"):
            raise Error(f"Non-regular file refused: {path}")
        if path in self._disk_paths or self._head_snap is None:
            full = within(self.root, path)
            try:
                with full.open("rb") as fh:
                    while True:
                        chunk = fh.read(chunk_size)
                        if not chunk:
                            break
                        yield chunk
            except OSError as err:
                raise Error(f"Working tree stream read failed: {path}") from err
            return
        yield from self._head_snap.iter_chunks(path, chunk_size=chunk_size)

    def json(self, path: str):
        return parse(self.read(path), path)

    def text(self, path: str, max_bytes: int = 2_000_000) -> str:
        try:
            t = self.read(path, max_bytes).decode("utf-8")
            if "\0" in t:
                raise UnicodeError("binary")
            return t
        except UnicodeError as e:
            raise Error(f"Non UTF-8/binary: {path}") from e


@dataclass(frozen=True)
class RepoIdentity:
    root: Path
    common_dir: Path
    clone_id: str
    workspace_id: str
    project_id: str
    normalized_origin: str | None


def normalize_origin(url: str) -> str:
    """Normalize a Git remote URL while preserving path case and non-default ports."""
    raw = url.strip()
    if not raw:
        raise Error("Empty remote URL")
    if "://" in raw:
        sp = urlsplit(raw)
        scheme = sp.scheme.lower()
        host = (sp.hostname or "").lower()
        if not host:
            return raw.removesuffix(".git").rstrip("/")
        port = sp.port
        if port is not None and _DEFAULT_PORTS.get(scheme) != port:
            netloc = f"{host}:{port}" if ":" not in host else f"[{host}]:{port}"
        else:
            netloc = host if ":" not in host else f"[{host}]"
        path = sp.path.rstrip("/")
        if path.endswith(".git"):
            path = path[:-4].rstrip("/")
        return urlunsplit((scheme, netloc, path, "", ""))
    m = _SCP_ORIGIN.match(raw)
    if m:
        host = m.group("host").lower()
        path = m.group("path").strip("/").rstrip("/")
        if path.endswith(".git"):
            path = path[:-4].rstrip("/")
        return f"ssh://{host}/{path}"
    path = raw.rstrip("/")
    if path.endswith(".git"):
        path = path[:-4].rstrip("/")
    return path


def repo_identity(path) -> RepoIdentity:
    root = repo_root(path)
    common_raw = Path(os.fsdecode(git(root, "rev-parse", "--git-common-dir").strip()))
    if not common_raw.is_absolute():
        common_raw = root / common_raw
    common_dir = common_raw.resolve()
    clone_id = digest(str(common_dir).encode())[:20]
    workspace_id = digest(str(root).encode())[:16]
    origin_res = run(["git", "-C", str(root), "config", "--get", "remote.origin.url"], check=False)
    origin_raw = origin_res.stdout.decode("utf-8", errors="replace").strip() if origin_res.returncode == 0 else ""
    norm = normalize_origin(origin_raw) if origin_raw else None
    project_id = digest(norm.encode())[:20] if norm else f"local-{clone_id}"
    return RepoIdentity(
        root=root,
        common_dir=common_dir,
        clone_id=clone_id,
        workspace_id=workspace_id,
        project_id=project_id,
        normalized_origin=norm,
    )


def head_sha(root) -> str | None:
    res = run(["git", "-C", str(root), "rev-parse", "--verify", "HEAD^{commit}"], check=False)
    if res.returncode != 0:
        return None
    val = res.stdout.decode().strip()
    return val if re.fullmatch(r"[0-9a-f]{40,64}", val) else None


def current_branch(root) -> str | None:
    res = run(["git", "-C", str(root), "symbolic-ref", "--quiet", "--short", "HEAD"], check=False)
    if res.returncode != 0:
        return None
    val = res.stdout.decode("utf-8", errors="replace").strip()
    return val or None


def commit_exists(root, sha: str) -> bool:
    if not sha or not re.fullmatch(r"[0-9a-f]{40,64}", sha):
        return False
    res = run(["git", "-C", str(root), "cat-file", "-e", f"{sha}^{{commit}}"], check=False)
    return res.returncode == 0


def ahead_behind(root, base_sha: str, target_ref: str = "HEAD") -> tuple[int, int] | None:
    if not commit_exists(root, base_sha):
        return None
    res = run(
        ["git", "-C", str(root), "rev-list", "--left-right", "--count", f"{base_sha}...{target_ref}"],
        check=False,
    )
    if res.returncode != 0:
        return None
    parts = res.stdout.decode().strip().split()
    if len(parts) != 2:
        return None
    try:
        behind, ahead = int(parts[0]), int(parts[1])
        return ahead, behind
    except ValueError:
        return None


def diff_name_only(root, ref_a: str, ref_b: str = "HEAD") -> list[str]:
    res = run(
        ["git", "-C", str(root), "diff", "--name-only", "--no-renames", "-z", f"{ref_a}..{ref_b}"],
        check=False,
    )
    if res.returncode != 0:
        raise Error(f"git diff failed for {ref_a}..{ref_b}")
    return sorted({x.decode("utf-8", errors="replace") for x in res.stdout.split(b"\0") if x})


def path_exists_in_commit(root, ref: str, rel_path: str) -> bool:
    safe_rel(rel_path)
    res = run(["git", "-C", str(root), "cat-file", "-e", f"{ref}:{rel_path}"], check=False)
    return res.returncode == 0


def _parse_porcelain_z(raw: bytes) -> tuple[list[dict], list[str], list[dict]]:
    tokens = raw.split(b"\0")
    records = []
    conflicts = []
    renames = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if not tok:
            continue
        if len(tok) < 4:
            continue
        xy = tok[:2].decode("ascii", errors="replace")
        path = tok[3:].decode("utf-8", errors="replace")
        orig_path = None
        if "R" in xy or "C" in xy:
            if i < len(tokens):
                orig_path = tokens[i].decode("utf-8", errors="replace")
                i += 1
            renames.append({"status": xy, "from": orig_path, "to": path})
        if xy in _CONFLICT_CODES:
            conflicts.append(path)
        records.append({"xy": xy, "path": path, "orig_path": orig_path})
    return records, sorted(set(conflicts)), renames


def working_tree_state(root, max_files: int = 200, max_file_bytes: int = 2_000_000) -> dict:
    """Inspect working tree state non-destructively (C08). Never runs reset/stash/checkout/commit."""
    root = repo_root(root)
    sha = head_sha(root)
    branch = current_branch(root)
    status_res = run(["git", "-C", str(root), "status", "--porcelain=v1", "-z", "-uall"], check=False)
    if status_res.returncode != 0:
        return {
            "head_sha": sha,
            "branch": branch,
            "git_index_digest": None,
            "clean": False,
            "dirty_paths": [],
            "conflicts": [],
            "renames": [],
            "submodules": [],
            "file_digests": {},
            "coverage_status": "unverifiable",
            "omitted_files_count": 0,
            "omitted_reasons": ["git status failed"],
        }
    wt_res = run(["git", "-C", str(root), "write-tree"], check=False)
    omitted_reasons: list[str] = []
    coverage = "complete"
    if wt_res.returncode != 0:
        index_tree = b""
        # write-tree fails when there are unmerged conflicts; still hash porcelain output.
        records, conflicts, _ = _parse_porcelain_z(status_res.stdout)
        if conflicts:
            git_index_digest = digest(b"CONFLICT\n" + status_res.stdout)
        else:
            git_index_digest = None
            coverage = "unverifiable"
            omitted_reasons.append("git write-tree failed")
    else:
        index_tree = wt_res.stdout.strip()
        git_index_digest = digest(index_tree + b"\n" + status_res.stdout)

    records, conflicts, renames = _parse_porcelain_z(status_res.stdout)

    # Detect submodules (mode 160000) in index
    stage_res = run(["git", "-C", str(root), "ls-files", "--stage", "-z"], check=False)
    submodules: list[str] = []
    if stage_res.returncode == 0:
        for entry in stage_res.stdout.split(b"\0"):
            if not entry or b"\t" not in entry:
                continue
            meta, p_b = entry.split(b"\t", 1)
            mode = meta.split(b" ", 1)[0].decode("ascii", errors="replace")
            if mode == "160000":
                submodules.append(p_b.decode("utf-8", errors="replace"))
    submodules = sorted(set(submodules))

    dirty_paths_set: set[str] = set()
    for rec in records:
        dirty_paths_set.add(rec["path"])
        if rec["orig_path"]:
            dirty_paths_set.add(rec["orig_path"])
    dirty_paths = sorted(dirty_paths_set)

    file_digests: dict[str, str] = {}
    omitted_count = 0
    for idx, rel in enumerate(dirty_paths):
        if idx >= max_files:
            omitted_count += 1
            if "max_files_exceeded" not in omitted_reasons:
                omitted_reasons.append("max_files_exceeded")
            if coverage == "complete":
                coverage = "partial"
            continue
        if rel in submodules:
            file_digests[rel] = "submodule"
            omitted_count += 1
            if "submodule_content_not_hashed" not in omitted_reasons:
                omitted_reasons.append("submodule_content_not_hashed")
            if coverage == "complete":
                coverage = "partial"
            continue
        try:
            full = within(root, rel)
        except Error:
            file_digests[rel] = "unsafe_or_symlink"
            omitted_count += 1
            if "symlink_or_unsafe_path" not in omitted_reasons:
                omitted_reasons.append("symlink_or_unsafe_path")
            if coverage == "complete":
                coverage = "partial"
            continue
        if not full.exists():
            file_digests[rel] = "deleted"
            continue
        if full.is_dir():
            file_digests[rel] = "directory"
            omitted_count += 1
            if "directory_entry_not_hashed" not in omitted_reasons:
                omitted_reasons.append("directory_entry_not_hashed")
            if coverage == "complete":
                coverage = "partial"
            continue
        try:
            size = full.stat().st_size
            if size > max_file_bytes:
                file_digests[rel] = f"too_large:{size}"
                omitted_count += 1
                if "max_file_bytes_exceeded" not in omitted_reasons:
                    omitted_reasons.append("max_file_bytes_exceeded")
                if coverage == "complete":
                    coverage = "partial"
                continue
            file_digests[rel] = digest(full.read_bytes())
        except OSError:
            file_digests[rel] = "unreadable"
            omitted_count += 1
            if "unreadable_file" not in omitted_reasons:
                omitted_reasons.append("unreadable_file")
            if coverage == "complete":
                coverage = "partial"

    return {
        "head_sha": sha,
        "branch": branch,
        "git_index_digest": git_index_digest,
        "clean": len(records) == 0,
        "dirty_paths": dirty_paths,
        "conflicts": conflicts,
        "renames": renames,
        "submodules": submodules,
        "file_digests": file_digests,
        "coverage_status": coverage,
        "omitted_files_count": omitted_count,
        "omitted_reasons": omitted_reasons,
    }


def list_worktrees(root) -> list[dict]:
    raw = git(root, "worktree", "list", "--porcelain", "-z")
    items: list[dict] = []
    current: dict = {}
    for tok in raw.split(b"\0"):
        if not tok:
            if current:
                items.append(current)
                current = {}
            continue
        line = tok.decode("utf-8", errors="replace")
        if " " in line:
            k, v = line.split(" ", 1)
            current[k] = v
        else:
            current[line] = True
    if current:
        items.append(current)
    return items


def add_worktree(root, path, branch: str, start_ref: str = "HEAD") -> str:
    dest = Path(path).expanduser().resolve()
    if dest.exists():
        raise Error(f"Worktree target already exists: {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    # Create a new branch starting at start_ref; if branch already exists, refuse to avoid silently reusing stale refs.
    res = run(["git", "-C", str(root), "worktree", "add", "-b", branch, str(dest), start_ref], check=False)
    if res.returncode != 0:
        raise Error(f"Cannot create worktree: {res.stderr.decode(errors='replace').strip()}")
    return str(dest)


def is_branch_merged(root, branch_or_sha: str, target_branch: str) -> bool:
    res = run(["git", "-C", str(root), "merge-base", "--is-ancestor", branch_or_sha, target_branch], check=False)
    return res.returncode == 0


def remove_worktree(root, path, force: bool = False) -> None:
    args = ["worktree", "remove"]
    if force:
        args.append("--force")
    args.append(str(path))
    git(root, *args)
