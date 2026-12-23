from __future__ import annotations
import json
from pathlib import Path
from .common import (
    ConflictError,
    Error,
    assert_no_secret_recursive,
    desc_sort_key,
    safe_rel,
    score_text_relevance,
    text_clean,
    utc_now,
)
from .knowledge import verify_freshness
from .repository import head_sha, repo_identity, working_tree_state
from .storage import SQLiteManager, check_row_clean, expect_revision

MEMORY_SCOPES = frozenset({"task", "project", "global"})
MEMORY_KINDS = frozenset({
    "fact", "decision", "pitfall", "pattern", "preference", "convention", "glossary", "runbook", "hypothesis",
})
MEMORY_STATUS = frozenset({"candidate", "active", "validated", "superseded", "archived"})


def _row_to_dict(row, scope: str) -> dict:
    d = {
        "id": row["id"],
        "scope": scope,
        "revision": int(row["revision"]),
        "kind": row["kind"],
        "content": row["content"],
        "status": row["status"],
        "source_path": row["source_path"],
        "source_line": row["source_line"],
        "tags": json.loads(row["tags_json"]),
        "invalidate_on": json.loads(row["invalidate_on_json"]),
        "observed_sha": row["observed_sha"],
        "verified_sha": row["verified_sha"],
        "verified_at": row["verified_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
    if scope == "task":
        d["task_id"] = row["task_id"]
    else:
        d["project_id"] = row["project_id"]
    return check_row_clean(d, f"memory {d['id']}")


def _parse_source(source: str | None) -> tuple[str | None, int | None]:
    if not source:
        return None, None
    if ":" in source:
        p, ln_str = source.rsplit(":", 1)
        try:
            ln = int(ln_str)
            if ln < 1:
                raise ValueError()
            return safe_rel(p), ln
        except ValueError:
            return safe_rel(source), None
    return safe_rel(source), None


def _compute_observed_sha(root, source_path: str | None, invalidate_on: list[str], scope: str) -> str | None:
    if scope == "global" or root is None:
        return None
    wt = working_tree_state(root)
    if wt["coverage_status"] == "unverifiable" or not wt["head_sha"]:
        return None
    watch = set(invalidate_on)
    if source_path:
        watch.add(source_path)
    from .common import matches
    if watch and any(matches(p, list(watch)) for p in wt["dirty_paths"]):
        # Observed on uncommitted modification -> observed_sha must be None (yields 'unknown').
        return None
    if not watch and not wt["clean"]:
        return None
    return wt["head_sha"]


def add_memory(
    db: SQLiteManager,
    scope: str,
    kind: str,
    content: str,
    root=None,
    task_id: str | None = None,
    expected_revision: int | None = None,
    source: str | None = None,
    tags: list[str] | None = None,
    invalidate_on: list[str] | None = None,
    status: str = "active",
    project_id: str | None = None,
) -> dict:
    if scope not in MEMORY_SCOPES:
        raise Error(f"Invalid memory scope: {scope}")
    if kind not in MEMORY_KINDS:
        raise Error(f"Invalid memory kind: {kind}")
    if status not in MEMORY_STATUS:
        raise Error(f"Invalid memory status: {status}")
    if scope == "task" and not task_id:
        raise Error("Task-scoped memory requires --task <TASK-ID>")

    content_c = text_clean(content, "memory.content", 4000)
    src_path, src_line = _parse_source(source)
    tag_list = [text_clean(t, "memory.tag", 60) for t in (tags or [])]
    inv_list = [text_clean(g, "memory.invalidate_on", 200) for g in (invalidate_on or [])]
    assert_no_secret_recursive(
        {"content": content_c, "source_path": src_path, "tags": tag_list, "invalidate_on": inv_list},
        label="memory entry",
    )

    observed = _compute_observed_sha(root, src_path, inv_list, scope)
    now = utc_now()
    with db.write_tx() as conn:
        if scope == "task":
            trow = conn.execute("SELECT revision FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if trow is None:
                raise Error(f"Unknown task: {task_id}")
            if expected_revision is not None and int(trow["revision"]) != expected_revision:
                raise ConflictError(task_id, expected_revision, int(trow["revision"]))
            mid = db.next_id(conn, "MEM")
            conn.execute(
                """INSERT INTO task_memory(
                    id, task_id, revision, kind, content, status,
                    source_path, source_line, tags_json, invalidate_on_json,
                    observed_sha, verified_sha, verified_at, created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    mid, task_id, 1, kind, content_c, status,
                    src_path, src_line, json.dumps(tag_list), json.dumps(inv_list),
                    observed, None, None, now, now,
                ),
            )
            row = conn.execute("SELECT * FROM task_memory WHERE id = ?", (mid,)).fetchone()
            return _row_to_dict(row, "task")

        pid = project_id
        if scope == "project" and pid is None and root is not None:
            pid = repo_identity(root).project_id
        mid = db.next_id(conn, "MEM")
        conn.execute(
            """INSERT INTO personal_memory(
                id, scope, project_id, revision, kind, content, status,
                source_path, source_line, tags_json, invalidate_on_json,
                observed_sha, verified_sha, verified_at, created_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                mid, scope, pid, 1, kind, content_c, status,
                src_path, src_line, json.dumps(tag_list), json.dumps(inv_list),
                observed, None, None, now, now,
            ),
        )
        row = conn.execute("SELECT * FROM personal_memory WHERE id = ?", (mid,)).fetchone()
        return _row_to_dict(row, scope)


def get_memory(db: SQLiteManager, scope: str, mem_id: str, task_id: str | None = None) -> dict:
    with db.read() as conn:
        if scope == "task":
            if task_id:
                row = conn.execute("SELECT * FROM task_memory WHERE id = ? AND task_id = ?", (mem_id, task_id)).fetchone()
            else:
                row = conn.execute("SELECT * FROM task_memory WHERE id = ?", (mem_id,)).fetchone()
        else:
            row = conn.execute("SELECT * FROM personal_memory WHERE id = ? AND scope = ?", (mem_id, scope)).fetchone()
    if row is None:
        raise Error(f"Unknown {scope} memory entry: {mem_id}")
    return _row_to_dict(row, scope)


def list_memories(
    db: SQLiteManager,
    scope: str,
    task_id: str | None = None,
    include_archived: bool = False,
) -> list[dict]:
    with db.read() as conn:
        if scope == "task":
            if not task_id:
                raise Error("Listing task memory requires --task <TASK-ID>")
            if include_archived:
                rows = conn.execute("SELECT * FROM task_memory WHERE task_id = ? ORDER BY id", (task_id,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM task_memory WHERE task_id = ? AND status != 'archived' ORDER BY id", (task_id,)).fetchall()
        else:
            if include_archived:
                rows = conn.execute("SELECT * FROM personal_memory WHERE scope = ? ORDER BY id", (scope,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM personal_memory WHERE scope = ? AND status != 'archived' ORDER BY id", (scope,)).fetchall()
    return [_row_to_dict(r, scope) for r in rows]


def check_memories(entries: list[dict], repo_root: Path | None, dirty_paths: list[str] | None = None) -> list[dict]:
    dirty = dirty_paths
    if dirty is None and repo_root is not None:
        wt = working_tree_state(repo_root)
        if wt["coverage_status"] != "unverifiable":
            dirty = wt["dirty_paths"]
    out = []
    for e in entries:
        fr = verify_freshness(e, repo_root, dirty_paths=dirty, scope=e.get("scope"))
        out.append({**e, "freshness": fr["freshness"], "freshness_reason": fr["reason"]})
    return out


def search_memories(
    entries: list[dict],
    query: str,
    repo_root: Path | None = None,
    include_stale: bool = False,
    include_candidates: bool = False,
    limit: int = 20,
    fts_ranks: dict[str, float] | None = None,
    dirty_paths: list[str] | None = None,
) -> list[dict]:
    enriched = check_memories(entries, repo_root, dirty_paths=dirty_paths)
    scored = []
    for e in enriched:
        if e["status"] in ("archived", "superseded"):
            continue
        if e["status"] == "candidate" and not include_candidates:
            continue
        if e["freshness"] in ("stale", "unknown") and not include_stale:
            continue
        matched_terms, total_hits = score_text_relevance(
            query,
            [e["content"], e["kind"], " ".join(e.get("tags", [])), e.get("source_path") or ""],
        )
        fts_rank = (fts_ranks or {}).get(e["id"])
        if query.strip() and matched_terms == 0 and fts_rank is None:
            continue
        fresh_rank = {"valid": 0, "not_applicable": 1, "unknown": 2, "stale": 3}.get(e["freshness"], 4)
        status_rank = {"validated": 0, "active": 1, "candidate": 2}.get(e["status"], 3)
        # Prioritize freshness, editorial status, multi-term match count, BM25/hit count, then NEWEST first.
        bm25_sort = fts_rank if fts_rank is not None else 0.0
        scored.append((
            (fresh_rank, status_rank, -matched_terms, bm25_sort, -total_hits, desc_sort_key(e["updated_at"]), e["id"]),
            e,
        ))
    scored.sort(key=lambda item: item[0])
    return [item[1] for item in scored[: max(1, limit)]]


def revalidate_memory(
    db: SQLiteManager,
    scope: str,
    mem_id: str,
    expected_revision: int,
    root,
    task_id: str | None = None,
) -> dict:
    """Human revalidation: updates verified_sha = HEAD and verified_at while preserving observed_sha intact."""
    if scope not in ("task", "project"):
        raise Error("Revalidation applies to 'task' or 'project' memory scopes")
    sha = head_sha(root)
    if not sha:
        raise Error("Cannot revalidate without a HEAD commit")
    now = utc_now()
    with db.write_tx() as conn:
        if scope == "task":
            if not task_id:
                raise Error("Task memory revalidation requires --task <TASK-ID>")
            rc = conn.execute(
                """UPDATE task_memory
                   SET verified_sha=?, verified_at=?, status=CASE WHEN status='candidate' THEN 'validated' ELSE status END,
                       revision=revision+1, updated_at=?
                   WHERE id=? AND task_id=? AND revision=?""",
                (sha, now, now, mem_id, task_id, expected_revision),
            ).rowcount
            expect_revision(rc, conn, "task_memory", mem_id, expected_revision)
            row = conn.execute("SELECT * FROM task_memory WHERE id = ? AND task_id = ?", (mem_id, task_id)).fetchone()
        else:
            rc = conn.execute(
                """UPDATE personal_memory
                   SET verified_sha=?, verified_at=?, status=CASE WHEN status='candidate' THEN 'validated' ELSE status END,
                       revision=revision+1, updated_at=?
                   WHERE id=? AND scope='project' AND revision=?""",
                (sha, now, now, mem_id, expected_revision),
            ).rowcount
            expect_revision(rc, conn, "personal_memory", mem_id, expected_revision)
            row = conn.execute("SELECT * FROM personal_memory WHERE id = ? AND scope='project'", (mem_id,)).fetchone()
    return _row_to_dict(row, scope)


def forget_memory(
    db: SQLiteManager,
    scope: str,
    mem_id: str,
    expected_revision: int,
    task_id: str | None = None,
) -> dict:
    if scope not in MEMORY_SCOPES:
        raise Error(f"Invalid memory scope: {scope}")
    now = utc_now()
    with db.write_tx() as conn:
        if scope == "task":
            if not task_id:
                raise Error("Forgetting task memory requires --task <TASK-ID>")
            rc = conn.execute(
                "UPDATE task_memory SET status='archived', revision=revision+1, updated_at=? WHERE id=? AND task_id=? AND revision=?",
                (now, mem_id, task_id, expected_revision),
            ).rowcount
            expect_revision(rc, conn, "task_memory", mem_id, expected_revision)
            row = conn.execute("SELECT * FROM task_memory WHERE id = ? AND task_id = ?", (mem_id, task_id)).fetchone()
        else:
            rc = conn.execute(
                "UPDATE personal_memory SET status='archived', revision=revision+1, updated_at=? WHERE id=? AND scope=? AND revision=?",
                (now, mem_id, scope, expected_revision),
            ).rowcount
            expect_revision(rc, conn, "personal_memory", mem_id, expected_revision)
            row = conn.execute("SELECT * FROM personal_memory WHERE id = ? AND scope=?", (mem_id, scope)).fetchone()
    return _row_to_dict(row, scope)
