from __future__ import annotations
import json, re
from pathlib import Path
from .common import (
    Error,
    assert_no_secret_recursive,
    digest,
    list_of,
    matches,
    require_dict,
    safe_rel,
    string,
    text_clean,
    utc_now,
)
from .repository import commit_exists, diff_name_only, head_sha, path_exists_in_commit, working_tree_state
from .storage import SQLiteManager, check_row_clean, expect_revision

KNOWLEDGE_KINDS = frozenset({
    "convention", "pattern", "decision", "pitfall", "architecture", "glossary", "runbook", "preference",
})
KNOWLEDGE_STATUS = frozenset({"active", "validated", "superseded", "archived"})
PROPOSAL_STATUS = frozenset({"proposed", "checked", "published", "rejected"})
_K_ID = re.compile(r"^K-[A-Z0-9][A-Z0-9-]{0,62}$")
_SHA = re.compile(r"^[0-9a-f]{40,64}$")


def validate_knowledge(obj: dict) -> dict:
    require_dict(obj, "knowledge", ["schema", "entries"])
    if obj.get("schema") != 1:
        raise Error("Unsupported knowledge schema")
    assert_no_secret_recursive(obj, label="knowledge")
    seen: set[str] = set()
    for entry in list_of(obj.get("entries"), "knowledge entries", 500):
        require_dict(
            entry,
            "knowledge entry",
            [
                "id", "title", "content", "kind", "status", "source_path", "source_line",
                "tags", "invalidate_on", "observed_sha", "verified_sha", "verified_at",
                "evidence", "source_ref", "updated_at",
            ],
        )
        eid = entry.get("id")
        if not isinstance(eid, str) or not _K_ID.fullmatch(eid) or eid in seen:
            raise Error(f"Invalid or duplicate knowledge ID: {eid!r}")
        seen.add(eid)
        text_clean(entry.get("title"), f"{eid}.title", 200)
        text_clean(entry.get("content"), f"{eid}.content", 4000)
        if entry.get("kind") not in KNOWLEDGE_KINDS:
            raise Error(f"Invalid knowledge kind for {eid}: {entry.get('kind')}")
        if entry.get("status", "validated") not in KNOWLEDGE_STATUS:
            raise Error(f"Invalid knowledge status for {eid}: {entry.get('status')}")
        if entry.get("source_path"):
            safe_rel(entry["source_path"])
        if entry.get("source_line") is not None:
            if type(entry["source_line"]) is not int or entry["source_line"] < 1:
                raise Error(f"Invalid source_line for {eid}")
        for tag in list_of(entry.get("tags", []), f"{eid}.tags", 20):
            text_clean(tag, f"{eid}.tag", 60)
        for glob in list_of(entry.get("invalidate_on", []), f"{eid}.invalidate_on", 30):
            string(glob, f"{eid}.invalidate_on", 200)
        for sha_k in ("observed_sha", "verified_sha"):
            if entry.get(sha_k) is not None and not _SHA.fullmatch(str(entry[sha_k])):
                raise Error(f"Invalid {sha_k} for {eid}")
        for ev in list_of(entry.get("evidence", []), f"{eid}.evidence", 30):
            text_clean(ev, f"{eid}.evidence", 400)
    return obj


def empty_knowledge() -> dict:
    return {"schema": 1, "entries": []}


def render_knowledge_md(obj: dict) -> bytes:
    """Render deterministic Markdown projection (.agents/KNOWLEDGE.md)."""
    validate_knowledge(obj)
    lines = [
        "# AIGOV — Collective Knowledge (M5)",
        "",
        "Informative context only — never overrides L1/L2 rules or CI checks.",
        "Query selectively with: `aigov context knowledge --query \"...\"`",
        "",
    ]
    entries = sorted(obj.get("entries", []), key=lambda e: e["id"])
    if not entries:
        lines.append("_No collective knowledge entries published yet._")
    for e in entries:
        lines.append(f"## [{e['id']}] {e['title']} ({e['kind']}, {e.get('status', 'validated')})")
        lines.append(e["content"])
        meta = []
        if e.get("source_path"):
            loc = f"{e['source_path']}:{e['source_line']}" if e.get("source_line") else e["source_path"]
            meta.append(f"source: `{loc}`")
        if e.get("verified_sha") or e.get("observed_sha"):
            ref = (e.get("verified_sha") or e.get("observed_sha"))[:12]
            meta.append(f"ref: `{ref}`")
        if e.get("invalidate_on"):
            meta.append("invalidate_on: " + ", ".join(f"`{g}`" for g in e["invalidate_on"]))
        if meta:
            lines.append("- " + " | ".join(meta))
        lines.append("")
    return ("\n".join(lines).rstrip() + "\n").encode("utf-8")


def verify_freshness(
    entry: dict,
    repo_root: Path | None,
    dirty_paths: list[str] | None = None,
    scope: str | None = None,
) -> dict:
    """Compute technical freshness (C07): valid | stale | unknown | not_applicable.

    Absence of proof NEVER produces 'valid'.
    """
    kind = entry.get("kind")
    if kind == "preference" or scope == "global":
        return {"freshness": "not_applicable", "reason": "global or preference entry without Git anchor"}
    if repo_root is None:
        return {"freshness": "unknown", "reason": "no repository context available"}

    ref_sha = entry.get("verified_sha") or entry.get("observed_sha")
    if not ref_sha:
        return {"freshness": "unknown", "reason": "observed on uncommitted state or missing commit SHA"}

    invalidate_on = list(entry.get("invalidate_on") or [])
    source_path = entry.get("source_path")
    if not invalidate_on and not source_path:
        return {"freshness": "unknown", "reason": "no invalidate_on globs and no source_path proof"}

    if not commit_exists(repo_root, ref_sha):
        return {"freshness": "unknown", "reason": f"reference commit {ref_sha[:12]} unavailable locally (shallow or other clone)"}

    cur_head = head_sha(repo_root)
    if not cur_head:
        return {"freshness": "unknown", "reason": "HEAD commit unavailable"}

    patterns = list(invalidate_on)
    if source_path and source_path not in patterns:
        patterns.append(source_path)

    # Check source_path still exists in HEAD.
    if source_path and not path_exists_in_commit(repo_root, "HEAD", source_path):
        return {"freshness": "stale", "reason": f"source_path missing in HEAD: {source_path}"}

    # Check committed changes between ref_sha and HEAD (--no-renames catches both ends of renames).
    try:
        changed = diff_name_only(repo_root, ref_sha, "HEAD")
    except Error as e:
        return {"freshness": "unknown", "reason": f"git diff failed: {e}"}
    for p in changed:
        if matches(p, patterns):
            return {"freshness": "stale", "reason": f"invalidated by committed change: {p}"}

    # Check dirty working tree / index changes.
    if dirty_paths is None:
        wt = working_tree_state(repo_root)
        if wt["coverage_status"] == "unverifiable":
            return {"freshness": "unknown", "reason": "working tree state unverifiable"}
        dirty = wt["dirty_paths"]
    else:
        dirty = dirty_paths
    for p in dirty:
        if matches(p, patterns):
            return {"freshness": "stale", "reason": f"invalidated by uncommitted change: {p}"}

    return {"freshness": "valid", "reason": f"verified unchanged since {ref_sha[:12]}"}


def _compute_proposal_digests(title: str, content: str, kind: str, source_path, source_line, invalidate_on: list[str], evidence: list[str], observed_sha, verified_sha) -> tuple[str, str]:
    content_digest = digest({
        "title": title,
        "content": content,
        "kind": kind,
        "source_path": source_path,
        "source_line": source_line,
        "invalidate_on": sorted(invalidate_on),
    })
    evidence_digest = digest({
        "evidence": sorted(evidence),
        "observed_sha": observed_sha,
        "verified_sha": verified_sha,
    })
    return content_digest, evidence_digest


def _proposal_row_to_dict(row) -> dict:
    d = {
        "id": row["id"],
        "target_id": row["target_id"],
        "revision": int(row["revision"]),
        "source_ref": row["source_ref"],
        "title": row["title"],
        "content": row["content"],
        "kind": row["kind"],
        "status": row["status"],
        "source_path": row["source_path"],
        "source_line": row["source_line"],
        "tags": json.loads(row["tags_json"]),
        "invalidate_on": json.loads(row["invalidate_on_json"]),
        "observed_sha": row["observed_sha"],
        "verified_sha": row["verified_sha"],
        "evidence": json.loads(row["evidence_json"]),
        "content_digest": row["content_digest"],
        "evidence_digest": row["evidence_digest"],
        "approved_content_digest": row["approved_content_digest"],
        "approved_evidence_digest": row["approved_evidence_digest"],
        "approved_head_sha": row["approved_head_sha"],
        "checked_at": row["checked_at"],
        "published_at": row["published_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
    return check_row_clean(d, f"proposal {d['id']}")


def propose_knowledge(
    db: SQLiteManager,
    source_ref: str,
    title: str,
    content: str,
    kind: str = "convention",
    target_id: str | None = None,
    source_path: str | None = None,
    source_line: int | None = None,
    tags: list[str] | None = None,
    invalidate_on: list[str] | None = None,
    observed_sha: str | None = None,
    verified_sha: str | None = None,
    evidence: list[str] | None = None,
) -> dict:
    if kind not in KNOWLEDGE_KINDS:
        raise Error(f"Invalid knowledge kind: {kind}")
    title = text_clean(title, "proposal.title", 200)
    content = text_clean(content, "proposal.content", 4000)
    source_ref = text_clean(source_ref, "proposal.source_ref", 120)
    if target_id is not None and not _K_ID.fullmatch(target_id):
        raise Error(f"Invalid target knowledge ID: {target_id!r}")
    if source_path is not None:
        safe_rel(source_path)
    tag_list = [text_clean(t, "tag", 60) for t in (tags or [])]
    inv_list = [string(g, "invalidate_on", 200) for g in (invalidate_on or [])]
    ev_list = [text_clean(e, "evidence", 400) for e in (evidence or [])]
    assert_no_secret_recursive(
        {
            "title": title, "content": content, "source_path": source_path,
            "tags": tag_list, "evidence": ev_list,
        },
        label="knowledge proposal",
    )
    cd, ed = _compute_proposal_digests(
        title, content, kind, source_path, source_line, inv_list, ev_list, observed_sha, verified_sha
    )
    now = utc_now()
    with db.write_tx() as conn:
        kp_id = db.next_id(conn, "KP")
        conn.execute(
            """INSERT INTO knowledge_proposals(
                id, target_id, revision, source_ref, title, content, kind, status,
                source_path, source_line, tags_json, invalidate_on_json,
                observed_sha, verified_sha, evidence_json,
                content_digest, evidence_digest, created_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                kp_id, target_id, 1, source_ref, title, content, kind, "proposed",
                source_path, source_line, json.dumps(tag_list), json.dumps(inv_list),
                observed_sha, verified_sha, json.dumps(ev_list),
                cd, ed, now, now,
            ),
        )
        row = conn.execute("SELECT * FROM knowledge_proposals WHERE id = ?", (kp_id,)).fetchone()
    return _proposal_row_to_dict(row)


def list_proposals(db: SQLiteManager) -> list[dict]:
    with db.read() as conn:
        rows = conn.execute("SELECT * FROM knowledge_proposals ORDER BY id").fetchall()
    return [_proposal_row_to_dict(r) for r in rows]


def get_proposal(db: SQLiteManager, kp_id: str) -> dict:
    with db.read() as conn:
        row = conn.execute("SELECT * FROM knowledge_proposals WHERE id = ?", (kp_id,)).fetchone()
    if row is None:
        raise Error(f"Unknown knowledge proposal: {kp_id}")
    return _proposal_row_to_dict(row)


def update_proposal_content(
    db: SQLiteManager,
    kp_id: str,
    expected_revision: int,
    title: str | None = None,
    content: str | None = None,
    evidence: list[str] | None = None,
    invalidate_on: list[str] | None = None,
) -> dict:
    """Edit a proposal; any change invalidates prior approval digests (C06)."""
    now = utc_now()
    with db.write_tx() as conn:
        row = conn.execute("SELECT * FROM knowledge_proposals WHERE id = ?", (kp_id,)).fetchone()
        if row is None:
            raise Error(f"Unknown knowledge proposal: {kp_id}")
        cur = _proposal_row_to_dict(row)
        new_title = text_clean(title, "title", 200) if title is not None else cur["title"]
        new_content = text_clean(content, "content", 4000) if content is not None else cur["content"]
        new_ev = [text_clean(e, "evidence", 400) for e in evidence] if evidence is not None else cur["evidence"]
        new_inv = [string(g, "invalidate_on", 200) for g in invalidate_on] if invalidate_on is not None else cur["invalidate_on"]
        assert_no_secret_recursive({"title": new_title, "content": new_content, "evidence": new_ev}, label="proposal update")
        cd, ed = _compute_proposal_digests(
            new_title, new_content, cur["kind"], cur["source_path"], cur["source_line"],
            new_inv, new_ev, cur["observed_sha"], cur["verified_sha"],
        )
        approval_invalidated = (cd != cur["content_digest"]) or (ed != cur["evidence_digest"])
        new_status = "proposed" if approval_invalidated and cur["status"] == "checked" else cur["status"]
        rc = conn.execute(
            """UPDATE knowledge_proposals
               SET title=?, content=?, evidence_json=?, invalidate_on_json=?,
                   content_digest=?, evidence_digest=?, status=?,
                   approved_content_digest=?, approved_evidence_digest=?, approved_head_sha=?,
                   revision=revision+1, updated_at=?
               WHERE id=? AND revision=?""",
            (
                new_title, new_content, json.dumps(new_ev), json.dumps(new_inv),
                cd, ed, new_status,
                None if approval_invalidated else cur["approved_content_digest"],
                None if approval_invalidated else cur["approved_evidence_digest"],
                None if approval_invalidated else cur["approved_head_sha"],
                now, kp_id, expected_revision,
            ),
        ).rowcount
        expect_revision(rc, conn, "knowledge_proposals", kp_id, expected_revision)
        row2 = conn.execute("SELECT * FROM knowledge_proposals WHERE id = ?", (kp_id,)).fetchone()
    return _proposal_row_to_dict(row2)


def check_proposal(
    db: SQLiteManager,
    repo_root: Path,
    kp_id: str,
    confirm_on_head: bool = False,
) -> dict:
    """Verify secrets, evidence, freshness on HEAD, and optionally confirm approval."""
    cur_head = head_sha(repo_root)
    with db.write_tx() as conn:
        row = conn.execute("SELECT * FROM knowledge_proposals WHERE id = ?", (kp_id,)).fetchone()
        if row is None:
            raise Error(f"Unknown knowledge proposal: {kp_id}")
        p = _proposal_row_to_dict(row)
        fresh = verify_freshness(p, repo_root)
        cd, ed = _compute_proposal_digests(
            p["title"], p["content"], p["kind"], p["source_path"], p["source_line"],
            p["invalidate_on"], p["evidence"], p["observed_sha"], p["verified_sha"],
        )
        approval_valid = bool(
            p["approved_content_digest"] == cd
            and p["approved_evidence_digest"] == ed
            and p["approved_head_sha"] == cur_head
            and fresh["freshness"] in ("valid", "not_applicable")
        )
        issues: list[str] = []
        if fresh["freshness"] not in ("valid", "not_applicable"):
            issues.append(f"freshness={fresh['freshness']}: {fresh['reason']}")
        if confirm_on_head and not issues:
            now = utc_now()
            conn.execute(
                """UPDATE knowledge_proposals
                   SET status='checked', content_digest=?, evidence_digest=?,
                       approved_content_digest=?, approved_evidence_digest=?, approved_head_sha=?,
                       checked_at=?, revision=revision+1, updated_at=?
                   WHERE id=?""",
                (cd, ed, cd, ed, cur_head, now, now, kp_id),
            )
            approval_valid = True
        elif p["status"] == "checked" and not approval_valid:
            # Invalidate stale/changed approval.
            conn.execute(
                """UPDATE knowledge_proposals
                   SET status='proposed', approved_content_digest=NULL,
                       approved_evidence_digest=NULL, approved_head_sha=NULL,
                       checked_at=?, revision=revision+1, updated_at=?
                   WHERE id=?""",
                (utc_now(), utc_now(), kp_id),
            )
        row2 = conn.execute("SELECT * FROM knowledge_proposals WHERE id = ?", (kp_id,)).fetchone()
    updated = _proposal_row_to_dict(row2)
    return {
        "proposal": updated,
        "head_sha": cur_head,
        "freshness": fresh,
        "approval_valid": approval_valid,
        "issues": issues,
    }


def prepare_publish(
    db: SQLiteManager,
    repo_root: Path,
    kp_id: str,
    expected_revision: int,
    existing_knowledge: dict | None = None,
) -> tuple[dict, dict]:
    """Validate revision, freshness and review digests; return (proposal, new_knowledge_obj)."""
    p = get_proposal(db, kp_id)
    if p["revision"] != expected_revision:
        raise ConflictError(kp_id, expected_revision, p["revision"])
    if p["status"] != "checked":
        raise Error(f"Proposal {kp_id} must pass 'knowledge proposal check --confirm-on-head' before publish (status={p['status']})")
    cur_head = head_sha(repo_root)
    cd, ed = _compute_proposal_digests(
        p["title"], p["content"], p["kind"], p["source_path"], p["source_line"],
        p["invalidate_on"], p["evidence"], p["observed_sha"], p["verified_sha"],
    )
    if p["approved_content_digest"] != cd or p["approved_evidence_digest"] != ed:
        raise Error(f"Proposal {kp_id} content or evidence changed since approval; re-run proposal check")
    if p["approved_head_sha"] != cur_head:
        raise Error(f"Repository HEAD changed since approval ({p['approved_head_sha']} -> {cur_head}); re-run proposal check")
    fresh = verify_freshness(p, repo_root)
    if fresh["freshness"] not in ("valid", "not_applicable"):
        raise Error(f"Proposal {kp_id} is not fresh on HEAD ({fresh['freshness']}: {fresh['reason']})")

    base = existing_knowledge if existing_knowledge is not None else empty_knowledge()
    validate_knowledge(base)
    entries = list(base.get("entries", []))
    if p["target_id"]:
        kid = p["target_id"]
    else:
        existing_ids = {e["id"] for e in entries}
        num = len(entries) + 1
        while f"K-{num:03d}" in existing_ids:
            num += 1
        kid = f"K-{num:03d}"

    now = utc_now()
    new_entry = {
        "id": kid,
        "title": p["title"],
        "content": p["content"],
        "kind": p["kind"],
        "status": "validated",
        "source_ref": p["source_ref"],
        "tags": p["tags"],
        "invalidate_on": p["invalidate_on"],
        "observed_sha": p["observed_sha"],
        "verified_sha": cur_head,
        "verified_at": now,
        "evidence": p["evidence"],
        "updated_at": now,
    }
    if p["source_path"]:
        new_entry["source_path"] = p["source_path"]
    if p["source_line"] is not None:
        new_entry["source_line"] = p["source_line"]

    replaced = False
    for i, e in enumerate(entries):
        if e["id"] == kid:
            entries[i] = new_entry
            replaced = True
            break
    if not replaced:
        entries.append(new_entry)
    entries.sort(key=lambda e: e["id"])
    new_obj = {"schema": 1, "entries": entries}
    validate_knowledge(new_obj)
    return p, new_obj


def mark_published(db: SQLiteManager, kp_id: str, expected_revision: int, target_id: str | None = None) -> dict:
    now = utc_now()
    with db.write_tx() as conn:
        if target_id:
            rc = conn.execute(
                """UPDATE knowledge_proposals
                   SET status='published', target_id=?, published_at=?, revision=revision+1, updated_at=?
                   WHERE id=? AND revision=?""",
                (target_id, now, now, kp_id, expected_revision),
            ).rowcount
        else:
            rc = conn.execute(
                """UPDATE knowledge_proposals
                   SET status='published', published_at=?, revision=revision+1, updated_at=?
                   WHERE id=? AND revision=?""",
                (now, now, kp_id, expected_revision),
            ).rowcount
        expect_revision(rc, conn, "knowledge_proposals", kp_id, expected_revision)
        row = conn.execute("SELECT * FROM knowledge_proposals WHERE id = ?", (kp_id,)).fetchone()
    return _proposal_row_to_dict(row)
