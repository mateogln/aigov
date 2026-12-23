from __future__ import annotations
import json, os, re
from pathlib import Path
from .common import (
    ConflictError,
    Error,
    assert_no_secret_recursive,
    matches,
    safe_rel,
    text_clean,
    utc_now,
)
from .repository import (
    add_worktree,
    ahead_behind,
    commit_exists,
    current_branch,
    head_sha,
    is_branch_merged,
    remove_worktree,
    repo_identity,
    working_tree_state,
)
from .storage import SQLiteManager, check_row_clean, expect_revision
from .workflows import ROLES, canonical_workflow_id, compose_workflow, load_catalog

TASK_STATUSES = frozenset({"pending", "running", "paused", "blocked", "in_review", "completed", "cancelled"})
_TASK_ALLOWED = {
    "pending": {"running", "paused", "blocked", "cancelled"},
    "running": {"paused", "blocked", "in_review", "completed", "cancelled"},
    "paused": {"running", "blocked", "cancelled"},
    "blocked": {"running", "paused", "cancelled"},
    "in_review": {"running", "blocked", "completed", "cancelled"},
    "completed": {"running"},
    "cancelled": {"pending", "running"},
}
MISSION_STATUSES = frozenset({"created", "assigned", "running", "reported", "accepted", "rejected", "integrated", "abandoned"})
BOARD_KINDS = frozenset({"fact", "hypothesis", "decision", "contract", "blocker", "result"})
_SLOT_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,47}$")

_MISSION_ALLOWED = {
    "created": {"assigned", "abandoned"},
    "assigned": {"running", "reported", "abandoned"},
    "running": {"reported", "abandoned"},
    "reported": {"accepted", "rejected", "abandoned"},
    "rejected": {"assigned", "abandoned"},
    "accepted": {"integrated", "abandoned"},
    "integrated": set(),
    "abandoned": set(),
}


def resolve_task_id(
    db: SQLiteManager,
    root,
    explicit_task: str | None = None,
    for_write: bool = False,
    env_task_id_qualified: bool = False,
) -> str:
    """Resolve task identity (C04).

    Read:  --task > AIGOV_TASK_ID > workspace_bindings[workspace_id]
    Write: --task > (AIGOV_TASK_ID ONLY if qualified by Gate 0 G0-06).
           workspace_bindings alone is ALWAYS refused for agentic writes (exit 2).
    """
    if explicit_task:
        return explicit_task
    env_tid = os.environ.get("AIGOV_TASK_ID")
    if env_tid:
        if for_write and not env_task_id_qualified:
            raise Error(
                "Ambiguous task identity for write: AIGOV_TASK_ID is not qualified by Gate 0 G0-06. "
                "Pass explicit --task <TASK-ID>."
            )
        return env_tid
    if for_write:
        raise Error(
            "Explicit task identity required for write operations (--task <TASK-ID>). "
            "workspace_bindings is read-only to prevent cross-session contamination."
        )
    ident = repo_identity(root)
    with db.read() as conn:
        row = conn.execute("SELECT task_id FROM workspace_bindings WHERE workspace_id = ?", (ident.workspace_id,)).fetchone()
    if row is None:
        raise Error("No active task bound to this workspace; pass --task <TASK-ID> or run 'aigov task use <TASK-ID>'")
    return str(row["task_id"])


def bind_workspace_read_only(db: SQLiteManager, root, task_id: str) -> dict:
    ident = repo_identity(root)
    with db.write_tx() as conn:
        row = conn.execute("SELECT id FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise Error(f"Unknown task: {task_id}")
        conn.execute(
            "INSERT INTO workspace_bindings(workspace_id, task_id, updated_at) VALUES(?,?,?) "
            "ON CONFLICT(workspace_id) DO UPDATE SET task_id=excluded.task_id, updated_at=excluded.updated_at",
            (ident.workspace_id, task_id, utc_now()),
        )
    return {"workspace_id": ident.workspace_id, "task_id": task_id, "mode": "read_only_shortcut"}


def _task_row_to_dict(row) -> dict:
    d = {
        "id": row["id"],
        "title": row["title"],
        "objective": row["objective"],
        "status": row["status"],
        "revision": int(row["revision"]),
        "domain_workflow": row["domain_workflow"],
        "extensions": json.loads(row["extensions_json"]),
        "composed_workflow": json.loads(row["composed_workflow_json"]),
        "workflow_digest": row["workflow_digest"],
        "current_node": row["current_node"],
        "completed_nodes": json.loads(row["completed_nodes_json"]),
        "needs_recheck_nodes": json.loads(row["needs_recheck_nodes_json"]),
        "overrides": json.loads(row["overrides_json"]),
        "base_sha": row["base_sha"],
        "branch": row["branch"],
        "reopen_reason": row["reopen_reason"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
    return check_row_clean(d, f"task {d['id']}")


def _has_cycle(edges: list[tuple[str, str]], start: str, target: str) -> bool:
    """Return True if adding edge start -> target creates a cycle."""
    adj: dict[str, list[str]] = {}
    for a, b in edges:
        adj.setdefault(a, []).append(b)
    adj.setdefault(start, []).append(target)
    visited: set[str] = set()
    stack = [target]
    while stack:
        cur = stack.pop()
        if cur == start:
            return True
        if cur in visited:
            continue
        visited.add(cur)
        stack.extend(adj.get(cur, []))
    return False


def create_task(
    db: SQLiteManager,
    root,
    title: str,
    objective: str = "",
    workflow_id: str = "builtin/feature",
    extensions: list[str] | None = None,
    depends_on: list[str] | None = None,
    overrides: dict | None = None,
    team_workflows: dict[str, dict] | None = None,
) -> dict:
    title = text_clean(title, "task.title", 200)
    objective_clean = text_clean(objective, "task.objective", 2000) if objective else ""
    assert_no_secret_recursive({"title": title, "objective": objective_clean, "overrides": overrides or {}}, label="task")
    catalog = load_catalog(team_workflows=team_workflows)
    composed = compose_workflow(workflow_id, extensions or [], catalog=catalog)
    sha = head_sha(root)
    branch = current_branch(root)
    now = utc_now()
    with db.write_tx() as conn:
        tid = db.next_id(conn, "TASK")
        deps = list(dict.fromkeys(depends_on or []))
        for dep in deps:
            if conn.execute("SELECT 1 FROM tasks WHERE id = ?", (dep,)).fetchone() is None:
                raise Error(f"Dependency task not found: {dep}")
        conn.execute(
            """INSERT INTO tasks(
                id, title, objective, status, revision,
                domain_workflow, extensions_json, composed_workflow_json, workflow_digest,
                current_node, completed_nodes_json, needs_recheck_nodes_json, overrides_json,
                base_sha, branch, created_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                tid, title, objective_clean, "pending", 1,
                composed["domain"], json.dumps(composed["extensions"]),
                json.dumps(composed, sort_keys=True), composed["workflow_digest"],
                composed["entry_points"][0], "[]", "[]", json.dumps(overrides or {}),
                sha, branch, now, now,
            ),
        )
        for dep in deps:
            conn.execute("INSERT INTO task_dependencies(task_id, depends_on_task_id) VALUES(?,?)", (tid, dep))
        conn.execute(
            "INSERT INTO task_events(task_id, kind, actor, payload_json, created_at) VALUES(?,?,?,?,?)",
            (tid, "created", "user", json.dumps({"workflow": composed["domain"], "extensions": composed["extensions"]}), now),
        )
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
    return _task_row_to_dict(row)


def add_task_dependency(db: SQLiteManager, task_id: str, depends_on_id: str) -> None:
    if task_id == depends_on_id:
        raise Error("Task cannot depend on itself")
    with db.write_tx() as conn:
        for tid in (task_id, depends_on_id):
            if conn.execute("SELECT 1 FROM tasks WHERE id = ?", (tid,)).fetchone() is None:
                raise Error(f"Unknown task: {tid}")
        edges = [(r["task_id"], r["depends_on_task_id"]) for r in conn.execute("SELECT task_id, depends_on_task_id FROM task_dependencies")]
        if _has_cycle(edges, task_id, depends_on_id):
            raise Error(f"Adding dependency {task_id} -> {depends_on_id} creates a cycle")
        conn.execute(
            "INSERT OR IGNORE INTO task_dependencies(task_id, depends_on_task_id) VALUES(?,?)",
            (task_id, depends_on_id),
        )


def get_task(db: SQLiteManager, task_id: str) -> dict:
    with db.read() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise Error(f"Unknown task: {task_id}")
        deps = [r["depends_on_task_id"] for r in conn.execute("SELECT depends_on_task_id FROM task_dependencies WHERE task_id = ? ORDER BY depends_on_task_id", (task_id,))]
    d = _task_row_to_dict(row)
    d["depends_on"] = deps
    return d


def list_tasks(db: SQLiteManager, status: str | None = None) -> list[dict]:
    with db.read() as conn:
        if status and status != "all":
            if status not in TASK_STATUSES:
                raise Error(f"Invalid task status: {status}")
            rows = conn.execute("SELECT * FROM tasks WHERE status = ? ORDER BY id", (status,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM tasks ORDER BY id").fetchall()
    return [_task_row_to_dict(r) for r in rows]


def _render_state_md(task: dict, latest_cp: dict | None = None) -> bytes:
    lines = [
        f"<!-- aigov-revision: {task['revision']} -->",
        f"# Task {task['id']} — {task['title']}",
        f"- Status: `{task['status']}` (rev {task['revision']})",
        f"- Workflow: `{task['domain_workflow']}` (ext: {', '.join(task['extensions']) or 'none'})",
        f"- Workflow digest: `{task['workflow_digest'][:16]}`",
        f"- Current node: `{task.get('current_node') or 'none'}`",
    ]
    if task.get("needs_recheck_nodes"):
        lines.append("- Needs recheck: " + ", ".join(f"`{n}`" for n in task["needs_recheck_nodes"]))
    if latest_cp:
        lines.extend([
            "",
            f"## Latest Checkpoint ({latest_cp['id']})",
            latest_cp["summary"],
            f"- Coverage: `{latest_cp['coverage_status']}`",
        ])
        for n in latest_cp.get("next_steps", []):
            lines.append(f"- Next: {n}")
        for b in latest_cp.get("blockers", []):
            lines.append(f"- Blocker: {b}")
    return ("\n".join(lines) + "\n").encode("utf-8")


def write_task_projections(db: SQLiteManager, data_dir: Path, task: dict, latest_cp: dict | None = None) -> dict:
    tdir = data_dir / "tasks" / task["id"]
    lock = tdir / ".projection.lock"
    body = _render_state_md(task, latest_cp=latest_cp)
    state_ok = db.write_projection_if_current(lock, tdir / "state.md", body, task["id"], task["revision"])
    handoff_body = (
        f"<!-- aigov-revision: {task['revision']} -->\n"
        f"# Handoff (read-only) — {task['id']}\n"
        f"Resume with: `aigov task resume {task['id']}`\n\n"
    ).encode("utf-8") + body.split(b"\n", 1)[1]
    handoff_ok = db.write_projection_if_current(lock, tdir / "handoff.md", handoff_body, task["id"], task["revision"])
    return {"state_written": state_ok, "handoff_written": handoff_ok, "dir": str(tdir)}


def transition_task(
    db: SQLiteManager,
    data_dir: Path,
    task_id: str,
    new_status: str,
    expected_revision: int,
    reason: str | None = None,
    actor: str = "user",
    force_deps: bool = False,
) -> dict:
    if new_status not in TASK_STATUSES:
        raise Error(f"Invalid task status: {new_status}")
    clean_reason = text_clean(reason, "reason", 500) if reason else None
    now = utc_now()
    with db.write_tx() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise Error(f"Unknown task: {task_id}")
        if int(row["revision"]) != expected_revision:
            raise ConflictError(task_id, expected_revision, int(row["revision"]))
        cur_status = row["status"]
        if new_status != cur_status and new_status not in _TASK_ALLOWED[cur_status]:
            raise Error(f"Invalid task transition '{cur_status}' -> '{new_status}'")
        if cur_status in ("completed", "cancelled") and new_status not in ("completed", "cancelled") and not clean_reason:
            raise Error(f"Reopening task from '{cur_status}' requires --reason")
        if new_status == "completed" and not force_deps:
            unmet = [
                f"{r['id']}({r['status']})"
                for r in conn.execute(
                    "SELECT t.id, t.status FROM task_dependencies d JOIN tasks t ON t.id = d.depends_on_task_id "
                    "WHERE d.task_id = ? AND t.status != 'completed' ORDER BY t.id",
                    (task_id,),
                )
            ]
            if unmet:
                raise Error(f"Cannot complete task {task_id}: unmet dependencies {', '.join(unmet)}")
        rc = conn.execute(
            "UPDATE tasks SET status=?, reopen_reason=?, revision=revision+1, updated_at=? WHERE id=? AND revision=?",
            (new_status, clean_reason if cur_status in ("completed", "cancelled") else row["reopen_reason"], now, task_id, expected_revision),
        ).rowcount
        expect_revision(rc, conn, "tasks", task_id, expected_revision)
        conn.execute(
            "INSERT INTO task_events(task_id, kind, actor, payload_json, created_at) VALUES(?,?,?,?,?)",
            (task_id, "status_transition", actor, json.dumps({"from": cur_status, "to": new_status, "reason": clean_reason, "force_deps": force_deps}), now),
        )
        updated = _task_row_to_dict(conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone())
    write_task_projections(db, data_dir, updated)
    return updated


def recompose_task_workflow(
    db: SQLiteManager,
    data_dir: Path,
    task_id: str,
    expected_revision: int,
    new_domain: str | None = None,
    add_ext: str | None = None,
    remove_ext: str | None = None,
    team_workflows: dict[str, dict] | None = None,
) -> dict:
    """Switch domain workflow or extend/unextend, preserving evidence and marking prior nodes needs_recheck."""
    catalog = load_catalog(team_workflows=team_workflows)
    now = utc_now()
    with db.write_tx() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise Error(f"Unknown task: {task_id}")
        cur = _task_row_to_dict(row)
        dom = new_domain or cur["domain_workflow"]
        exts = list(cur["extensions"])
        if add_ext:
            canon_add = canonical_workflow_id(add_ext, catalog)
            if canon_add not in exts:
                exts.append(canon_add)
        if remove_ext:
            canon_rem = canonical_workflow_id(remove_ext, catalog)
            exts = [e for e in exts if e != canon_rem]
        composed = compose_workflow(dom, exts, catalog=catalog)
        completed = list(cur["completed_nodes"])
        needs_recheck = list(dict.fromkeys(list(cur["needs_recheck_nodes"]) + completed))
        rc = conn.execute(
            """UPDATE tasks SET domain_workflow=?, extensions_json=?, composed_workflow_json=?,
                   workflow_digest=?, current_node=?, needs_recheck_nodes_json=?,
                   revision=revision+1, updated_at=?
               WHERE id=? AND revision=?""",
            (
                composed["domain"], json.dumps(composed["extensions"]),
                json.dumps(composed, sort_keys=True), composed["workflow_digest"],
                composed["entry_points"][0], json.dumps(needs_recheck),
                now, task_id, expected_revision,
            ),
        ).rowcount
        expect_revision(rc, conn, "tasks", task_id, expected_revision)
        conn.execute(
            "INSERT INTO task_events(task_id, kind, actor, payload_json, created_at) VALUES(?,?,?,?,?)",
            (
                task_id, "workflow_recomposed", "user",
                json.dumps({
                    "old_domain": cur["domain_workflow"], "new_domain": composed["domain"],
                    "old_extensions": cur["extensions"], "new_extensions": composed["extensions"],
                    "marked_needs_recheck": needs_recheck,
                }),
                now,
            ),
        )
        updated = _task_row_to_dict(conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone())
    write_task_projections(db, data_dir, updated)
    return updated


def mark_node_completed(
    db: SQLiteManager,
    task_id: str,
    node_id: str,
    expected_revision: int,
    action: str = "done",
    data_dir: Path | None = None,
) -> dict:
    if action not in ("done", "skip"):
        raise Error(f"Invalid step action: {action!r} (expected done|skip)")
    now = utc_now()
    with db.write_tx() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise Error(f"Unknown task: {task_id}")
        if int(row["revision"]) != expected_revision:
            raise ConflictError(task_id, expected_revision, int(row["revision"]))
        cur = _task_row_to_dict(row)
        wf = cur["composed_workflow"]
        valid_ids = {n["id"] for n in wf.get("nodes", [])}
        if node_id not in valid_ids:
            raise Error(f"Unknown workflow node '{node_id}' for task {task_id} (valid: {', '.join(sorted(valid_ids))})")
        completed = list(dict.fromkeys(cur["completed_nodes"] + [node_id]))
        recheck = [n for n in cur["needs_recheck_nodes"] if n != node_id]
        next_node = node_id
        for tr in wf.get("transitions", []):
            if tr["from"] == node_id and tr["condition"] == "default":
                next_node = tr["to"]
                break
        rc = conn.execute(
            "UPDATE tasks SET completed_nodes_json=?, needs_recheck_nodes_json=?, current_node=?, revision=revision+1, updated_at=? WHERE id=? AND revision=?",
            (json.dumps(completed), json.dumps(recheck), next_node, now, task_id, expected_revision),
        ).rowcount
        expect_revision(rc, conn, "tasks", task_id, expected_revision)
        conn.execute(
            "INSERT INTO task_events(task_id, kind, actor, payload_json, created_at) VALUES(?,?,?,?,?)",
            (task_id, "node_step", "user", json.dumps({"node": node_id, "action": action, "next_node": next_node}), now),
        )
        updated = _task_row_to_dict(conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone())
    if data_dir is not None:
        write_task_projections(db, data_dir, updated)
    return updated


_TASK_OVERRIDE_CHOICES = {
    "autonomy": ("manual", "collaborative", "delegated"),
    "persistence": ("session", "task", "multi_task"),
    "orchestration": ("single", "native_subagents"),
    "workflow_mode": ("free", "manual", "adaptive"),
    "approval_preference": ("every_edit", "per_milestone", "risk_based"),
    "memory_policy": ("off", "suggest", "auto_capture_candidates"),
    "risk_sensitivity": ("standard", "high"),
}


def set_task_override(
    db: SQLiteManager,
    data_dir: Path,
    task_id: str,
    key: str,
    raw_value: str,
    expected_revision: int,
) -> dict:
    """Set a Level-5 task-scoped preference override (validated, optimistic concurrency)."""
    if raw_value.lower() in ("null", "none"):
        val = None
    elif key == "max_agents":
        try:
            val = int(raw_value)
        except ValueError as e:
            raise Error("max_agents must be an integer 1..8") from e
        if not 1 <= val <= 8:
            raise Error("max_agents must be an integer 1..8")
    elif key in _TASK_OVERRIDE_CHOICES:
        if raw_value not in _TASK_OVERRIDE_CHOICES[key]:
            raise Error(f"Invalid {key}={raw_value!r} (allowed: {', '.join(_TASK_OVERRIDE_CHOICES[key])})")
        val = raw_value
    else:
        raise Error(f"Unsupported task override key: {key!r}")

    now = utc_now()
    with db.write_tx() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise Error(f"Unknown task: {task_id}")
        if int(row["revision"]) != expected_revision:
            raise ConflictError(task_id, expected_revision, int(row["revision"]))
        cur = _task_row_to_dict(row)
        ov = dict(cur["overrides"])
        if val is None:
            ov.pop(key, None)
        else:
            ov[key] = val
        rc = conn.execute(
            "UPDATE tasks SET overrides_json=?, revision=revision+1, updated_at=? WHERE id=? AND revision=?",
            (json.dumps(ov, sort_keys=True), now, task_id, expected_revision),
        ).rowcount
        expect_revision(rc, conn, "tasks", task_id, expected_revision)
        conn.execute(
            "INSERT INTO task_events(task_id, kind, actor, payload_json, created_at) VALUES(?,?,?,?,?)",
            (task_id, "task_override", "user", json.dumps({"key": key, "value": val}), now),
        )
        updated = _task_row_to_dict(conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone())
    write_task_projections(db, data_dir, updated)
    return updated


def render_workflow_progress_markdown(task: dict) -> str:
    wf = task["composed_workflow"]
    completed = set(task.get("completed_nodes", []))
    recheck = set(task.get("needs_recheck_nodes", []))
    current = task.get("current_node")
    by_from: dict[str, list[dict]] = {}
    for tr in wf.get("transitions", []):
        by_from.setdefault(tr["from"], []).append(tr)
    lines = [
        f"# Workflow — {task['id']} ({task['domain_workflow']}, rev={task['revision']})",
        f"- Extensions: {', '.join(task.get('extensions', [])) or 'none'}",
        f"- Digest: `{task['workflow_digest'][:16]}`",
        f"- Entry points: {', '.join(wf.get('entry_points', []))}",
        "",
        "## Steps",
    ]
    for n in wf.get("nodes", []):
        nid = n["id"]
        if nid in recheck:
            mark = "[!]"
        elif nid == current:
            mark = "[>]"
        elif nid in completed:
            mark = "[x]"
        else:
            mark = "[ ]"
        outs = ", ".join(f"{tr['condition']}->{tr['to']}" for tr in by_from.get(nid, []))
        out_s = f" | next: {outs}" if outs else ""
        lines.append(f"- {mark} `{nid}` ({n['capability']}/{n['role']}): {n['description']}{out_s}")
    return "\n".join(lines) + "\n"


def _cp_row_to_dict(row) -> dict:
    d = {
        "id": row["id"],
        "task_id": row["task_id"],
        "task_revision": int(row["task_revision"]),
        "summary": row["summary"],
        "next_steps": json.loads(row["next_steps_json"]),
        "blockers": json.loads(row["blockers_json"]),
        "head_sha": row["head_sha"],
        "branch": row["branch"],
        "git_index_digest": row["git_index_digest"],
        "dirty_paths": json.loads(row["dirty_paths_json"]),
        "file_digests": json.loads(row["file_digests_json"]),
        "conflicts": json.loads(row["conflicts_json"]),
        "renames": json.loads(row["renames_json"]),
        "submodules": json.loads(row["submodules_json"]),
        "coverage_status": row["coverage_status"],
        "omitted_files_count": int(row["omitted_files_count"]),
        "omitted_reasons": json.loads(row["omitted_reasons_json"]),
        "created_at": row["created_at"],
    }
    return check_row_clean(d, f"checkpoint {d['id']}")


def create_checkpoint(
    db: SQLiteManager,
    data_dir: Path,
    root,
    task_id: str,
    summary: str,
    expected_revision: int,
    next_steps: list[str] | None = None,
    blockers: list[str] | None = None,
    max_files: int = 200,
    max_file_bytes: int = 2_000_000,
) -> tuple[dict, dict]:
    summary_c = text_clean(summary, "checkpoint.summary", 2000)
    next_c = [text_clean(x, "next_step", 400) for x in (next_steps or [])]
    block_c = [text_clean(x, "blocker", 400) for x in (blockers or [])]
    assert_no_secret_recursive({"summary": summary_c, "next_steps": next_c, "blockers": block_c}, label="checkpoint")

    wt = working_tree_state(root, max_files=max_files, max_file_bytes=max_file_bytes)
    now = utc_now()
    with db.write_tx() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise Error(f"Unknown task: {task_id}")
        rc = conn.execute(
            "UPDATE tasks SET revision=revision+1, updated_at=? WHERE id=? AND revision=?",
            (now, task_id, expected_revision),
        ).rowcount
        expect_revision(rc, conn, "tasks", task_id, expected_revision)
        new_rev = expected_revision + 1
        cp_id = db.next_id(conn, "CP")
        conn.execute(
            """INSERT INTO checkpoints(
                id, task_id, task_revision, summary, next_steps_json, blockers_json,
                head_sha, branch, git_index_digest, dirty_paths_json, file_digests_json,
                conflicts_json, renames_json, submodules_json,
                coverage_status, omitted_files_count, omitted_reasons_json, created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                cp_id, task_id, new_rev, summary_c, json.dumps(next_c), json.dumps(block_c),
                wt["head_sha"], wt["branch"], wt["git_index_digest"],
                json.dumps(wt["dirty_paths"]), json.dumps(wt["file_digests"]),
                json.dumps(wt["conflicts"]), json.dumps(wt["renames"]), json.dumps(wt["submodules"]),
                wt["coverage_status"], wt["omitted_files_count"], json.dumps(wt["omitted_reasons"]),
                now,
            ),
        )
        conn.execute(
            "INSERT INTO task_events(task_id, kind, actor, payload_json, created_at) VALUES(?,?,?,?,?)",
            (task_id, "checkpoint", "user", json.dumps({"checkpoint_id": cp_id, "coverage_status": wt["coverage_status"]}), now),
        )
        cp = _cp_row_to_dict(conn.execute("SELECT * FROM checkpoints WHERE id = ?", (cp_id,)).fetchone())
        task = _task_row_to_dict(conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone())
    write_task_projections(db, data_dir, task, latest_cp=cp)
    return task, cp


def classify_drift(cp: dict | None, root, current_state: dict | None = None) -> dict:
    """Classify Git drift with strict priority order (C08):
    unverifiable > diverged > dirty > descendant > partial_match > identical.
    """
    if cp is None:
        return {"drift": "unverifiable", "reason": "no checkpoint recorded"}
    cp_sha = cp.get("head_sha")
    if not cp_sha or cp.get("coverage_status") == "unverifiable":
        return {"drift": "unverifiable", "reason": "checkpoint lacks commit SHA or had unverifiable coverage"}
    if not commit_exists(root, cp_sha):
        return {"drift": "unverifiable", "reason": f"checkpoint commit {cp_sha[:12]} not present locally"}

    wt = current_state if current_state is not None else working_tree_state(root)
    if wt["coverage_status"] == "unverifiable":
        return {"drift": "unverifiable", "reason": "current working tree state is unverifiable"}

    # 2. diverged: branch changed, behind > 0, or active Git conflicts
    if wt.get("conflicts"):
        return {"drift": "diverged", "reason": "active Git merge conflicts", "conflicts": wt["conflicts"]}
    if cp.get("branch") != wt.get("branch"):
        return {"drift": "diverged", "reason": f"branch changed ({cp.get('branch')} -> {wt.get('branch')})"}
    ab = ahead_behind(root, cp_sha, "HEAD")
    if ab is None:
        return {"drift": "unverifiable", "reason": "cannot compute ahead/behind relation"}
    ahead, behind = ab
    if behind > 0:
        return {"drift": "diverged", "reason": f"HEAD is behind checkpoint by {behind} commit(s)", "ahead": ahead, "behind": behind}

    # 3. descendant: behind == 0, ahead > 0, and current working tree is clean
    if ahead > 0 and wt.get("clean"):
        return {"drift": "descendant", "reason": f"HEAD advanced by {ahead} commit(s) with clean working tree", "ahead": ahead, "behind": behind}

    # 4. dirty: working tree or index differs from checkpoint (or uncommitted changes exist on descendant)
    if ahead > 0 and not wt.get("clean"):
        return {"drift": "dirty", "reason": "HEAD advanced with uncommitted changes", "ahead": ahead, "behind": behind}
    if wt.get("git_index_digest") != cp.get("git_index_digest") or wt.get("file_digests") != cp.get("file_digests"):
        return {"drift": "dirty", "reason": "working tree or index changed relative to checkpoint", "ahead": ahead, "behind": behind}

    # 5. partial_match: no detected delta in covered scope, but coverage is partial (NEVER identical)
    if cp.get("coverage_status") == "partial" or wt.get("coverage_status") == "partial":
        return {
            "drift": "partial_match",
            "reason": "no diff in covered area, but coverage is partial",
            "omitted_reasons": sorted(set(cp.get("omitted_reasons", []) + wt.get("omitted_reasons", []))),
        }

    # 6. identical
    return {"drift": "identical", "reason": "complete coverage and zero drift from checkpoint"}


def resume_task(db: SQLiteManager, root, task_id: str) -> dict:
    task = get_task(db, task_id)
    with db.read() as conn:
        cp_row = conn.execute(
            "SELECT * FROM checkpoints WHERE task_id = ? ORDER BY created_at DESC, id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
    cp = _cp_row_to_dict(cp_row) if cp_row else None
    drift = classify_drift(cp, root)
    return {"task": task, "latest_checkpoint": cp, "drift": drift}


# --- Missions (C10, v0.5) ---

def _mission_row_to_dict(row) -> dict:
    d = {
        "id": row["id"],
        "task_id": row["task_id"],
        "revision": int(row["revision"]),
        "role": row["role"],
        "objective": row["objective"],
        "status": row["status"],
        "assigned_to": row["assigned_to"],
        "native_session_id": row["native_session_id"],
        "read_scope": json.loads(row["read_scope_json"]),
        "write_scope": json.loads(row["write_scope_json"]),
        "base_sha": row["base_sha"],
        "worktree_path": row["worktree_path"],
        "branch": row["branch"],
        "acceptance_criteria": json.loads(row["acceptance_criteria_json"]),
        "output_contract": row["output_contract"],
        "result_summary": row["result_summary"],
        "evidence": json.loads(row["evidence_json"]),
        "reviewed_by": row["reviewed_by"],
        "review_reason": row["review_reason"],
        "integrated_sha": row["integrated_sha"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
    return check_row_clean(d, f"mission {d['id']}")


def create_mission(
    db: SQLiteManager,
    root,
    task_id: str,
    role: str,
    objective: str,
    read_scope: list[str] | None = None,
    write_scope: list[str] | None = None,
    depends_on: list[str] | None = None,
    acceptance_criteria: list[str] | None = None,
    output_contract: str = "",
) -> dict:
    if role not in ROLES:
        raise Error(f"Invalid mission role: {role}")
    obj_c = text_clean(objective, "mission.objective", 2000)
    rs = [text_clean(g, "read_scope", 200) for g in (read_scope or [])]
    ws = [text_clean(g, "write_scope", 200) for g in (write_scope or [])]
    ac = [text_clean(a, "acceptance_criteria", 400) for a in (acceptance_criteria or [])]
    oc = text_clean(output_contract, "output_contract", 1000) if output_contract else ""
    assert_no_secret_recursive(
        {"objective": obj_c, "read_scope": rs, "write_scope": ws, "acceptance_criteria": ac, "output_contract": oc},
        label="mission",
    )
    sha = head_sha(root)
    now = utc_now()
    with db.write_tx() as conn:
        if conn.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone() is None:
            raise Error(f"Unknown task: {task_id}")
        deps = list(dict.fromkeys(depends_on or []))
        for dep in deps:
            drow = conn.execute("SELECT task_id FROM missions WHERE id = ?", (dep,)).fetchone()
            if drow is None or drow["task_id"] != task_id:
                raise Error(f"Unknown dependency mission in task {task_id}: {dep}")
        mid = db.next_id(conn, "MSN")
        conn.execute(
            """INSERT INTO missions(
                id, task_id, revision, role, objective, status,
                read_scope_json, write_scope_json, base_sha,
                acceptance_criteria_json, output_contract, created_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                mid, task_id, 1, role, obj_c, "created",
                json.dumps(rs), json.dumps(ws), sha,
                json.dumps(ac), oc, now, now,
            ),
        )
        for dep in deps:
            conn.execute("INSERT INTO mission_dependencies(mission_id, depends_on_mission_id) VALUES(?,?)", (mid, dep))
        row = conn.execute("SELECT * FROM missions WHERE id = ?", (mid,)).fetchone()
    return _mission_row_to_dict(row)


def list_missions(db: SQLiteManager, task_id: str) -> list[dict]:
    with db.read() as conn:
        rows = conn.execute("SELECT * FROM missions WHERE task_id = ? ORDER BY id", (task_id,)).fetchall()
        out = []
        for r in rows:
            m = _mission_row_to_dict(r)
            m["depends_on"] = [
                d["depends_on_mission_id"]
                for d in conn.execute("SELECT depends_on_mission_id FROM mission_dependencies WHERE mission_id = ? ORDER BY depends_on_mission_id", (m["id"],))
            ]
            out.append(m)
    return out


def assign_mission(
    db: SQLiteManager,
    task_id: str,
    mission_id: str,
    expected_revision: int,
    assigned_to: str,
    session_id: str | None = None,
) -> dict:
    who = text_clean(assigned_to, "assigned_to", 120)
    sid = text_clean(session_id, "session_id", 120) if session_id else None
    now = utc_now()
    with db.write_tx() as conn:
        row = conn.execute("SELECT * FROM missions WHERE id = ? AND task_id = ?", (mission_id, task_id)).fetchone()
        if row is None:
            raise Error(f"Unknown mission {mission_id} for task {task_id}")
        if int(row["revision"]) != expected_revision:
            raise ConflictError(mission_id, expected_revision, int(row["revision"]))
        if "assigned" not in _MISSION_ALLOWED[row["status"]]:
            raise Error(f"Cannot assign mission {mission_id} in status '{row['status']}'")
        unmet = [
            f"{r['id']}({r['status']})"
            for r in conn.execute(
                "SELECT m.id, m.status FROM mission_dependencies d JOIN missions m ON m.id = d.depends_on_mission_id "
                "WHERE d.mission_id = ? AND m.status NOT IN ('accepted', 'integrated') ORDER BY m.id",
                (mission_id,),
            )
        ]
        if unmet:
            raise Error(f"Cannot assign mission {mission_id}: unmet dependencies {', '.join(unmet)}")
        rc = conn.execute(
            """UPDATE missions SET status='assigned', assigned_to=?, native_session_id=?,
                   revision=revision+1, updated_at=?
               WHERE id=? AND task_id=? AND revision=?""",
            (who, sid, now, mission_id, task_id, expected_revision),
        ).rowcount
        expect_revision(rc, conn, "missions", mission_id, expected_revision)
        return _mission_row_to_dict(conn.execute("SELECT * FROM missions WHERE id = ?", (mission_id,)).fetchone())


def start_mission(db: SQLiteManager, task_id: str, mission_id: str, expected_revision: int) -> dict:
    now = utc_now()
    with db.write_tx() as conn:
        row = conn.execute("SELECT * FROM missions WHERE id = ? AND task_id = ?", (mission_id, task_id)).fetchone()
        if row is None:
            raise Error(f"Unknown mission {mission_id} for task {task_id}")
        if int(row["revision"]) != expected_revision:
            raise ConflictError(mission_id, expected_revision, int(row["revision"]))
        if "running" not in _MISSION_ALLOWED[row["status"]]:
            raise Error(f"Cannot start mission {mission_id} in status '{row['status']}'")
        unmet = [
            f"{r['id']}({r['status']})"
            for r in conn.execute(
                "SELECT m.id, m.status FROM mission_dependencies d JOIN missions m ON m.id = d.depends_on_mission_id "
                "WHERE d.mission_id = ? AND m.status NOT IN ('accepted', 'integrated') ORDER BY m.id",
                (mission_id,),
            )
        ]
        if unmet:
            raise Error(f"Cannot start mission {mission_id}: unmet dependencies {', '.join(unmet)}")
        rc = conn.execute(
            "UPDATE missions SET status='running', revision=revision+1, updated_at=? WHERE id=? AND task_id=? AND revision=?",
            (now, mission_id, task_id, expected_revision),
        ).rowcount
        expect_revision(rc, conn, "missions", mission_id, expected_revision)
        return _mission_row_to_dict(conn.execute("SELECT * FROM missions WHERE id = ?", (mission_id,)).fetchone())


def render_mission_brief(db: SQLiteManager, task_id: str, mission_id: str) -> dict:
    """Build a self-contained delegation brief ready for a native OpenCode subagent."""
    task = get_task(db, task_id)
    with db.read() as conn:
        row = conn.execute("SELECT * FROM missions WHERE id = ? AND task_id = ?", (mission_id, task_id)).fetchone()
        if row is None:
            raise Error(f"Unknown mission {mission_id} for task {task_id}")
        m = _mission_row_to_dict(row)
        deps = [
            {"id": r["id"], "status": r["status"], "result_summary": r["result_summary"]}
            for r in conn.execute(
                "SELECT m.id, m.status, m.result_summary FROM mission_dependencies d "
                "JOIN missions m ON m.id = d.depends_on_mission_id WHERE d.mission_id = ? ORDER BY m.id",
                (mission_id,),
            )
        ]
        board_contracts = [
            _board_row_to_dict(r)
            for r in conn.execute(
                "SELECT * FROM agent_board WHERE task_id = ? AND kind IN ('contract','decision') ORDER BY id DESC LIMIT 10",
                (task_id,),
            )
        ]
    report_cmd = (
        f'aigov task mission report {mission_id} --task {task_id} '
        f'--expected-revision {m["revision"]} --summary "<summary>" [--evidence path:line]'
    )
    return {
        "banner": "[AIGOV MISSION BRIEF — COORDINATION CONTRACT, NOT AN OS SANDBOX]",
        "task_id": task_id,
        "task_title": task["title"],
        "mission": m,
        "dependencies": deps,
        "relevant_board": list(reversed(board_contracts)),
        "report_command": report_cmd,
        "invariants": [
            "L1/L2 rules in AGENTS.md and CI checks remain mandatory.",
            "Stay strictly inside write_scope; report any required out-of-scope edits instead of modifying them.",
            "Never self-accept or self-integrate; report evidence so the coordinator can verify and review.",
        ],
    }


def format_mission_brief_markdown(brief: dict) -> str:
    m = brief["mission"]
    lines = [
        brief["banner"],
        f"# Mission {m['id']} ({m['role']}) — Task {brief['task_id']}: {brief['task_title']}",
        f"- Status: `{m['status']}` (revision={m['revision']})",
        f"- Objective: {m['objective']}",
        f"- Read scope: {', '.join(f'`{g}`' for g in m['read_scope']) or 'unrestricted (read-only)'}",
        f"- Write scope (contract only): {', '.join(f'`{g}`' for g in m['write_scope']) or 'none (read-only mission)'}",
    ]
    if m.get("worktree_path"):
        lines.append(f"- Worktree: `{m['worktree_path']}` (branch `{m.get('branch')}`)")
    if m.get("acceptance_criteria"):
        lines.append("")
        lines.append("## Acceptance Criteria")
        for ac in m["acceptance_criteria"]:
            lines.append(f"- [ ] {ac}")
    if m.get("output_contract"):
        lines.extend(["", "## Output Contract", m["output_contract"]])
    if brief.get("dependencies"):
        lines.append("")
        lines.append("## Dependencies")
        for d in brief["dependencies"]:
            lines.append(f"- `{d['id']}` ({d['status']}): {d.get('result_summary') or ''}")
    if brief.get("relevant_board"):
        lines.append("")
        lines.append("## Relevant Decisions & Contracts")
        for b in brief["relevant_board"]:
            lines.append(f"- [{b['id']}] ({b['kind']}/{b['topic']}): {b['content']}")
    lines.extend([
        "",
        "## How to Report Back",
        f"```bash\n{brief['report_command']}\n```",
    ])
    return "\n".join(lines) + "\n"


def report_mission(
    db: SQLiteManager,
    task_id: str,
    mission_id: str,
    expected_revision: int,
    summary: str,
    evidence: list[str] | None = None,
) -> dict:
    """Record reported result. Reported NEVER automatically becomes accepted or integrated."""
    sum_c = text_clean(summary, "result_summary", 4000)
    ev_c = [text_clean(e, "evidence", 400) for e in (evidence or [])]
    assert_no_secret_recursive({"result_summary": sum_c, "evidence": ev_c}, label="mission report")
    now = utc_now()
    with db.write_tx() as conn:
        row = conn.execute("SELECT * FROM missions WHERE id = ? AND task_id = ?", (mission_id, task_id)).fetchone()
        if row is None:
            raise Error(f"Unknown mission {mission_id} for task {task_id}")
        if int(row["revision"]) != expected_revision:
            raise ConflictError(mission_id, expected_revision, int(row["revision"]))
        if "reported" not in _MISSION_ALLOWED[row["status"]]:
            raise Error(f"Cannot report mission {mission_id} in status '{row['status']}'")
        rc = conn.execute(
            """UPDATE missions SET status='reported', result_summary=?, evidence_json=?,
                   revision=revision+1, updated_at=?
               WHERE id=? AND task_id=? AND revision=?""",
            (sum_c, json.dumps(ev_c), now, mission_id, task_id, expected_revision),
        ).rowcount
        expect_revision(rc, conn, "missions", mission_id, expected_revision)
        return _mission_row_to_dict(conn.execute("SELECT * FROM missions WHERE id = ?", (mission_id,)).fetchone())


def review_mission(
    db: SQLiteManager,
    task_id: str,
    mission_id: str,
    expected_revision: int,
    accept: bool,
    reason: str | None = None,
    reviewer: str = "coordinator",
) -> dict:
    new_status = "accepted" if accept else "rejected"
    rc_reason = text_clean(reason, "review_reason", 1000) if reason else None
    now = utc_now()
    with db.write_tx() as conn:
        row = conn.execute("SELECT * FROM missions WHERE id = ? AND task_id = ?", (mission_id, task_id)).fetchone()
        if row is None:
            raise Error(f"Unknown mission {mission_id} for task {task_id}")
        if int(row["revision"]) != expected_revision:
            raise ConflictError(mission_id, expected_revision, int(row["revision"]))
        if new_status not in _MISSION_ALLOWED[row["status"]]:
            raise Error(f"Cannot review mission {mission_id} in status '{row['status']}'")
        rc = conn.execute(
            """UPDATE missions SET status=?, reviewed_by=?, review_reason=?,
                   revision=revision+1, updated_at=?
               WHERE id=? AND task_id=? AND revision=?""",
            (new_status, reviewer, rc_reason, now, mission_id, task_id, expected_revision),
        ).rowcount
        expect_revision(rc, conn, "missions", mission_id, expected_revision)
        return _mission_row_to_dict(conn.execute("SELECT * FROM missions WHERE id = ?", (mission_id,)).fetchone())


def integrate_mission(
    db: SQLiteManager,
    task_id: str,
    mission_id: str,
    expected_revision: int,
    sha: str | None = None,
) -> dict:
    if sha is not None and not re.fullmatch(r"[0-9a-f]{40,64}", sha):
        raise Error(f"Invalid commit SHA: {sha!r}")
    now = utc_now()
    with db.write_tx() as conn:
        row = conn.execute("SELECT * FROM missions WHERE id = ? AND task_id = ?", (mission_id, task_id)).fetchone()
        if row is None:
            raise Error(f"Unknown mission {mission_id} for task {task_id}")
        if int(row["revision"]) != expected_revision:
            raise ConflictError(mission_id, expected_revision, int(row["revision"]))
        if row["status"] != "accepted":
            raise Error(f"Only 'accepted' missions can be integrated (current status='{row['status']}')")
        rc = conn.execute(
            """UPDATE missions SET status='integrated', integrated_sha=?,
                   revision=revision+1, updated_at=?
               WHERE id=? AND task_id=? AND revision=?""",
            (sha, now, mission_id, task_id, expected_revision),
        ).rowcount
        expect_revision(rc, conn, "missions", mission_id, expected_revision)
        return _mission_row_to_dict(conn.execute("SELECT * FROM missions WHERE id = ?", (mission_id,)).fetchone())


def abandon_mission(db: SQLiteManager, task_id: str, mission_id: str, expected_revision: int, reason: str | None = None) -> dict:
    now = utc_now()
    rc_reason = text_clean(reason, "reason", 500) if reason else None
    with db.write_tx() as conn:
        row = conn.execute("SELECT * FROM missions WHERE id = ? AND task_id = ?", (mission_id, task_id)).fetchone()
        if row is None:
            raise Error(f"Unknown mission {mission_id} for task {task_id}")
        if int(row["revision"]) != expected_revision:
            raise ConflictError(mission_id, expected_revision, int(row["revision"]))
        if "abandoned" not in _MISSION_ALLOWED[row["status"]]:
            raise Error(f"Cannot abandon terminal mission {mission_id} in status '{row['status']}'")
        rc = conn.execute(
            "UPDATE missions SET status='abandoned', review_reason=?, revision=revision+1, updated_at=? WHERE id=? AND task_id=? AND revision=?",
            (rc_reason, now, mission_id, task_id, expected_revision),
        ).rowcount
        expect_revision(rc, conn, "missions", mission_id, expected_revision)
        return _mission_row_to_dict(conn.execute("SELECT * FROM missions WHERE id = ?", (mission_id,)).fetchone())


def _scopes_overlap(scope_a: list[str], scope_b: list[str]) -> bool:
    for a in scope_a:
        for b in scope_b:
            if a == b or matches(a, [b]) or matches(b, [a]):
                return True
            # Compare static directory prefixes if both contain globs.
            pa = a.split("*", 1)[0].rstrip("/")
            pb = b.split("*", 1)[0].rstrip("/")
            if pa and pb and (pa == pb or pa.startswith(pb + "/") or pb.startswith(pa + "/")):
                return True
    return False


def _mission_actual_changed_files(mission: dict) -> list[str]:
    wp = mission.get("worktree_path")
    if not wp or not Path(wp).is_dir():
        return []
    wt = working_tree_state(wp)
    changed = set(wt.get("dirty_paths", []))
    base_sha = mission.get("base_sha")
    if base_sha and commit_exists(wp, base_sha):
        from .repository import diff_name_only
        try:
            changed.update(diff_name_only(wp, base_sha, "HEAD"))
        except Error:
            pass
    return sorted(changed)


def mission_conflicts(db: SQLiteManager, task_id: str) -> dict:
    """Detect declared write_scope overlaps, real git diff overlaps, and out-of-scope edits."""
    missions = [m for m in list_missions(db, task_id) if m["status"] not in ("integrated", "abandoned")]
    declared_overlaps = []
    actual_overlaps = []
    out_of_scope = []
    actual_map = {m["id"]: _mission_actual_changed_files(m) for m in missions}

    for m in missions:
        if m["write_scope"] and actual_map[m["id"]]:
            outside = [p for p in actual_map[m["id"]] if not matches(p, m["write_scope"])]
            if outside:
                out_of_scope.append({"mission": m["id"], "files": outside, "write_scope": m["write_scope"]})

    for i in range(len(missions)):
        for j in range(i + 1, len(missions)):
            ma, mb = missions[i], missions[j]
            if _scopes_overlap(ma["write_scope"], mb["write_scope"]):
                declared_overlaps.append({
                    "missions": [ma["id"], mb["id"]],
                    "scopes": [ma["write_scope"], mb["write_scope"]],
                })
            shared = sorted(set(actual_map[ma["id"]]) & set(actual_map[mb["id"]]))
            if shared:
                actual_overlaps.append({"missions": [ma["id"], mb["id"]], "files": shared})

    return {
        "task_id": task_id,
        "has_conflicts": bool(declared_overlaps or actual_overlaps or out_of_scope),
        "declared_scope_overlaps": declared_overlaps,
        "actual_diff_overlaps": actual_overlaps,
        "out_of_scope_edits": out_of_scope,
        "note": "write_scope is a coordination contract only, not an OS sandbox.",
    }


# --- Agent Board (M4) ---

def _board_row_to_dict(row) -> dict:
    d = {
        "id": row["id"],
        "task_id": row["task_id"],
        "mission_id": row["mission_id"],
        "role": row["role"],
        "kind": row["kind"],
        "topic": row["topic"],
        "content": row["content"],
        "evidence": json.loads(row["evidence_json"]),
        "created_at": row["created_at"],
    }
    return check_row_clean(d, f"board {d['id']}")


def post_board(
    db: SQLiteManager,
    task_id: str,
    role: str,
    kind: str,
    topic: str,
    content: str,
    mission_id: str | None = None,
    evidence: list[str] | None = None,
) -> dict:
    if role not in ROLES:
        raise Error(f"Invalid role: {role}")
    if kind not in BOARD_KINDS:
        raise Error(f"Invalid board kind: {kind}")
    topic_c = text_clean(topic, "board.topic", 120)
    content_c = text_clean(content, "board.content", 4000)
    ev_c = [text_clean(e, "evidence", 400) for e in (evidence or [])]
    assert_no_secret_recursive({"topic": topic_c, "content": content_c, "evidence": ev_c}, label="board post")
    now = utc_now()
    with db.write_tx() as conn:
        if conn.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone() is None:
            raise Error(f"Unknown task: {task_id}")
        if mission_id and conn.execute("SELECT 1 FROM missions WHERE id = ? AND task_id = ?", (mission_id, task_id)).fetchone() is None:
            raise Error(f"Unknown mission {mission_id} for task {task_id}")
        bid = db.next_id(conn, "B")
        conn.execute(
            "INSERT INTO agent_board(id, task_id, mission_id, role, kind, topic, content, evidence_json, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (bid, task_id, mission_id, role, kind, topic_c, content_c, json.dumps(ev_c), now),
        )
        row = conn.execute("SELECT * FROM agent_board WHERE id = ?", (bid,)).fetchone()
    return _board_row_to_dict(row)


def read_board(
    db: SQLiteManager,
    task_id: str,
    role: str | None = None,
    kind: str | None = None,
    topic: str | None = None,
) -> list[dict]:
    clauses = ["task_id = ?"]
    params: list = [task_id]
    if role:
        clauses.append("role = ?")
        params.append(role)
    if kind:
        clauses.append("kind = ?")
        params.append(kind)
    if topic:
        clauses.append("topic = ?")
        params.append(topic)
    sql = f"SELECT * FROM agent_board WHERE {' AND '.join(clauses)} ORDER BY id"
    with db.read() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [_board_row_to_dict(r) for r in rows]


def get_board_entry(db: SQLiteManager, task_id: str, board_id: str) -> dict:
    with db.read() as conn:
        row = conn.execute("SELECT * FROM agent_board WHERE task_id = ? AND id = ?", (task_id, board_id)).fetchone()
    if row is None:
        raise Error(f"Unknown board entry {task_id}:{board_id}")
    return _board_row_to_dict(row)


# --- Worktrees (C10, safe cleanup) ---

def create_task_worktree(
    db: SQLiteManager,
    data_dir: Path,
    root,
    task_id: str,
    slot: str,
    mission_id: str | None = None,
) -> dict:
    if not _SLOT_RE.fullmatch(slot):
        raise Error(f"Invalid worktree slot name: {slot!r}")
    ident = repo_identity(root)
    wt_path = data_dir / "worktrees" / task_id / slot
    branch = f"aigov/{task_id.lower()}/{slot}"
    base = head_sha(root)
    if not base:
        raise Error("Cannot create worktree without a HEAD commit")
    now = utc_now()
    with db.write_tx() as conn:
        if conn.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone() is None:
            raise Error(f"Unknown task: {task_id}")
        existing = conn.execute("SELECT status FROM worktrees WHERE task_id = ? AND slot = ?", (task_id, slot)).fetchone()
        if existing and existing["status"] == "active":
            raise Error(f"Worktree slot already active: {task_id}/{slot}")
        if mission_id:
            mrow = conn.execute("SELECT 1 FROM missions WHERE id = ? AND task_id = ?", (mission_id, task_id)).fetchone()
            if mrow is None:
                raise Error(f"Unknown mission {mission_id} for task {task_id}")
    created_path = add_worktree(ident.root, wt_path, branch, start_ref=base)
    with db.write_tx() as conn:
        conn.execute(
            """INSERT INTO worktrees(slot, task_id, mission_id, path, branch, base_sha, status, created_at, cleaned_at)
               VALUES(?,?,?,?,?,?,?,?,NULL)
               ON CONFLICT(task_id, slot) DO UPDATE SET
                   mission_id=excluded.mission_id, path=excluded.path, branch=excluded.branch,
                   base_sha=excluded.base_sha, status='active', created_at=excluded.created_at, cleaned_at=NULL""",
            (slot, task_id, mission_id, created_path, branch, base, "active", now),
        )
        if mission_id:
            conn.execute(
                "UPDATE missions SET worktree_path=?, branch=?, revision=revision+1, updated_at=? WHERE id=? AND task_id=?",
                (created_path, branch, now, mission_id, task_id),
            )
    return {"slot": slot, "task_id": task_id, "mission_id": mission_id, "path": created_path, "branch": branch, "base_sha": base}


def list_task_worktrees(db: SQLiteManager, task_id: str | None = None) -> list[dict]:
    with db.read() as conn:
        if task_id:
            rows = conn.execute("SELECT * FROM worktrees WHERE task_id = ? ORDER BY slot", (task_id,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM worktrees ORDER BY task_id, slot").fetchall()
    return [dict(r) for r in rows]


def clean_task_worktree(
    db: SQLiteManager,
    root,
    task_id: str,
    slot: str,
    target_branch: str | None = None,
    force: bool = False,
) -> dict:
    """Safely remove a task worktree; refuses dirty/untracked/unmerged/active-mission unless --force."""
    ident = repo_identity(root)
    target = target_branch or current_branch(ident.root) or "HEAD"
    with db.read() as conn:
        row = conn.execute("SELECT * FROM worktrees WHERE task_id = ? AND slot = ?", (task_id, slot)).fetchone()
        if row is None or row["status"] != "active":
            raise Error(f"No active worktree slot {slot} for task {task_id}")
        wt = dict(row)
        active_missions = [
            r["id"] for r in conn.execute(
                "SELECT id FROM missions WHERE task_id = ? AND (id = ? OR worktree_path = ?) AND status IN ('assigned','running','reported')",
                (task_id, wt.get("mission_id"), wt["path"]),
            )
        ]

    wt_path = Path(wt["path"])
    last_sha = head_sha(wt_path) if wt_path.exists() else None
    reasons: list[str] = []

    if wt_path.exists():
        state = working_tree_state(wt_path)
        if not state["clean"] or state["dirty_paths"]:
            reasons.append(f"worktree has uncommitted or untracked files ({len(state['dirty_paths'])} paths)")
        if state["conflicts"]:
            reasons.append("worktree has merge conflicts")
    if not is_branch_merged(ident.root, wt["branch"], target):
        reasons.append(f"branch '{wt['branch']}' is not merged into '{target}'")
    if active_missions:
        reasons.append(f"active mission(s) still attached: {', '.join(active_missions)}")

    if reasons and not force:
        raise Error(f"Refusing to clean worktree {slot}: " + "; ".join(reasons))

    warning = None
    if reasons and force:
        warning = (
            f"Forced removal with last SHA={last_sha}. "
            "WARNING: an orphaned SHA is subject to Git garbage collection and is NOT a durable backup."
        )

    if wt_path.exists():
        remove_worktree(ident.root, wt_path, force=force)

    with db.write_tx() as conn:
        conn.execute(
            "UPDATE worktrees SET status='cleaned', cleaned_at=? WHERE task_id=? AND slot=?",
            (utc_now(), task_id, slot),
        )
    return {
        "slot": slot,
        "task_id": task_id,
        "branch": wt["branch"],
        "target_branch": target,
        "last_sha": last_sha,
        "forced": bool(reasons and force),
        "warning": warning,
    }
