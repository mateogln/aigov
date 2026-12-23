from __future__ import annotations
import copy, re
from collections import deque
from pathlib import Path
from .common import (
    Error,
    assert_no_secret_recursive,
    digest,
    list_of,
    parse,
    pretty,
    require_dict,
    string,
    strip_accents,
    text_clean,
    write_atomic,
    xdg_config_home,
)

CAPABILITIES = frozenset({
    "discover", "analyze", "plan", "implement", "test",
    "review", "delegate", "checkpoint", "resume", "learn",
})
ROLES = frozenset({
    "coordinator", "explorer", "architect", "implementer",
    "tester", "reviewer", "security", "curator",
})
CONDITIONS = frozenset({
    "default", "tests_failed", "review_changes_requested", "scope_changed",
    "has_blockers", "parallelizable", "high_risk", "session_ending",
})

_WF_ID = re.compile(r"^(?:builtin|team|user)/[a-z][a-z0-9_-]{0,62}$")
_SHORT_ID = re.compile(r"^[a-z][a-z0-9_-]{0,62}$")
_NODE_ID = re.compile(r"^[a-z][a-z0-9_-]{0,62}$")


def _node(nid: str, capability: str, role: str, description: str) -> dict:
    return {"id": nid, "capability": capability, "role": role, "description": description}


def _edge(src: str, dst: str, condition: str = "default") -> dict:
    return {"from": src, "to": dst, "condition": condition}


BUILTIN_DOMAINS: dict[str, dict] = {
    "builtin/quick": {
        "schema": 1,
        "id": "builtin/quick",
        "kind": "domain",
        "description": "Small targeted change with minimal ceremony.",
        "entry_points": ["implement"],
        "nodes": [
            _node("implement", "implement", "implementer", "Apply minimal targeted edit."),
            _node("verify", "test", "tester", "Run focused verification."),
        ],
        "transitions": [_edge("implement", "verify")],
    },
    "builtin/explore": {
        "schema": 1,
        "id": "builtin/explore",
        "kind": "domain",
        "description": "Read-only exploration and understanding of an unfamiliar area.",
        "entry_points": ["discover"],
        "nodes": [
            _node("discover", "discover", "explorer", "Map relevant files and entry points."),
            _node("analyze", "analyze", "architect", "Synthesize structure, invariants and risks."),
            _node("learn", "learn", "curator", "Record verified findings if durable."),
        ],
        "transitions": [_edge("discover", "analyze"), _edge("analyze", "learn")],
    },
    "builtin/debug": {
        "schema": 1,
        "id": "builtin/debug",
        "kind": "domain",
        "description": "Root-cause investigation, targeted fix and regression verification.",
        "entry_points": ["reproduce"],
        "nodes": [
            _node("reproduce", "discover", "explorer", "Reproduce failure and gather evidence."),
            _node("hypothesize", "analyze", "architect", "Form ranked root-cause hypotheses."),
            _node("fix", "implement", "implementer", "Implement minimal root-cause fix."),
            _node("verify", "test", "tester", "Verify fix and regression coverage."),
        ],
        "transitions": [
            _edge("reproduce", "hypothesize"),
            _edge("hypothesize", "fix"),
            _edge("fix", "verify"),
            _edge("verify", "hypothesize", "tests_failed"),
        ],
    },
    "builtin/feature": {
        "schema": 1,
        "id": "builtin/feature",
        "kind": "domain",
        "description": "End-to-end feature delivery with design, implementation, tests and review.",
        "entry_points": ["discover"],
        "nodes": [
            _node("discover", "discover", "explorer", "Inspect affected modules and constraints."),
            _node("plan", "plan", "architect", "Design minimal approach and acceptance checks."),
            _node("implement", "implement", "implementer", "Implement in small verified increments."),
            _node("test", "test", "tester", "Run unit/integration tests and governance checks."),
            _node("review", "review", "reviewer", "Self-review diff, scope and residual risks."),
        ],
        "transitions": [
            _edge("discover", "plan"),
            _edge("plan", "implement"),
            _edge("implement", "test"),
            _edge("test", "review"),
            _edge("test", "implement", "tests_failed"),
            _edge("review", "implement", "review_changes_requested"),
        ],
    },
    "builtin/refactor": {
        "schema": 1,
        "id": "builtin/refactor",
        "kind": "domain",
        "description": "Behavior-preserving restructuring backed by baseline tests.",
        "entry_points": ["baseline"],
        "nodes": [
            _node("baseline", "test", "tester", "Confirm baseline behavior before editing."),
            _node("plan", "plan", "architect", "Define safe incremental refactoring steps."),
            _node("refactor", "implement", "implementer", "Apply cohesive structural change."),
            _node("verify", "test", "tester", "Confirm behavior preservation."),
            _node("review", "review", "reviewer", "Verify no accidental scope creep."),
        ],
        "transitions": [
            _edge("baseline", "plan"),
            _edge("plan", "refactor"),
            _edge("refactor", "verify"),
            _edge("verify", "review"),
            _edge("verify", "refactor", "tests_failed"),
        ],
    },
    "builtin/review": {
        "schema": 1,
        "id": "builtin/review",
        "kind": "domain",
        "description": "Independent code, architecture and security review.",
        "entry_points": ["discover"],
        "nodes": [
            _node("discover", "discover", "explorer", "Inspect diff and affected context."),
            _node("analyze", "analyze", "security", "Check invariants, security and edge cases."),
            _node("review", "review", "reviewer", "Emit evidence-backed review findings."),
        ],
        "transitions": [_edge("discover", "analyze"), _edge("analyze", "review")],
    },
    "builtin/spec": {
        "schema": 1,
        "id": "builtin/spec",
        "kind": "domain",
        "description": "Draft and validate a technical specification or ADR.",
        "entry_points": ["discover"],
        "nodes": [
            _node("discover", "discover", "explorer", "Gather requirements and codebase facts."),
            _node("analyze", "analyze", "architect", "Compare options, trade-offs and risks."),
            _node("plan", "plan", "architect", "Write actionable specification and acceptance criteria."),
            _node("review", "review", "reviewer", "Check completeness and consistency."),
        ],
        "transitions": [
            _edge("discover", "analyze"),
            _edge("analyze", "plan"),
            _edge("plan", "review"),
            _edge("review", "plan", "review_changes_requested"),
        ],
    },
    "builtin/research": {
        "schema": 1,
        "id": "builtin/research",
        "kind": "domain",
        "description": "Evidence-based technical investigation without repository edits.",
        "entry_points": ["discover"],
        "nodes": [
            _node("discover", "discover", "explorer", "Collect primary sources and code evidence."),
            _node("analyze", "analyze", "architect", "Evaluate findings and distinguish facts vs hypotheses."),
            _node("learn", "learn", "curator", "Capture reusable knowledge candidates."),
        ],
        "transitions": [_edge("discover", "analyze"), _edge("analyze", "learn")],
    },
    "builtin/custom": {
        "schema": 1,
        "id": "builtin/custom",
        "kind": "domain",
        "description": "Flexible user-defined workflow skeleton.",
        "entry_points": ["plan"],
        "nodes": [
            _node("plan", "plan", "coordinator", "Define custom objective and steps."),
            _node("execute", "implement", "implementer", "Execute planned work."),
            _node("verify", "test", "tester", "Validate outcomes."),
        ],
        "transitions": [_edge("plan", "execute"), _edge("execute", "verify")],
    },
}

BUILTIN_EXTENSIONS: dict[str, dict] = {
    "builtin/checkpointing": {
        "schema": 1,
        "id": "builtin/checkpointing",
        "kind": "extension",
        "description": "Adds explicit checkpoint save points and a resume entry point.",
        "requires_extensions": [],
        "incompatible_domains": [],
        "incompatible_extensions": [],
        "attachments": [
            {
                "node": _node("save", "checkpoint", "coordinator", "Persist task checkpoint and Git state."),
                "attach_after_capabilities": ["plan", "implement"],
            },
            {
                "node": _node("resume", "resume", "coordinator", "Reload checkpoint and inspect Git drift."),
                "entry_point": True,
            },
        ],
    },
    "builtin/long_running": {
        "schema": 1,
        "id": "builtin/long_running",
        "kind": "extension",
        "description": "Adds scope and drift re-evaluation on resume for multi-session work.",
        "requires_extensions": ["builtin/checkpointing"],
        "incompatible_domains": [],
        "incompatible_extensions": [],
        "attachments": [
            {
                "node": _node("scope_check", "analyze", "coordinator", "Check scope changes, blockers and drift."),
                "attach_after_capabilities": ["resume"],
            },
        ],
    },
    "builtin/multi_agent": {
        "schema": 1,
        "id": "builtin/multi_agent",
        "kind": "extension",
        "description": "Adds native subagent delegation and coordinator consolidation.",
        "requires_extensions": [],
        "incompatible_domains": ["builtin/quick"],
        "incompatible_extensions": [],
        "attachments": [
            {
                "node": _node("delegate", "delegate", "coordinator", "Delegate independent scoped missions."),
                "attach_after_capabilities_priority": ["plan", "analyze"],
                "fallback_if_missing": "skip",
            },
            {
                "node": _node("consolidate", "analyze", "coordinator", "Consolidate mission results and check conflicts."),
                "attach_before_capabilities": ["test", "review"],
                "fallback_after_capability": "delegate",
            },
        ],
    },
    "builtin/independent_review": {
        "schema": 1,
        "id": "builtin/independent_review",
        "kind": "extension",
        "description": "Adds an independent reviewer pass after tests or implementation.",
        "requires_extensions": [],
        "incompatible_domains": ["builtin/review"],
        "incompatible_extensions": [],
        "attachments": [
            {
                "node": _node("review", "review", "reviewer", "Perform independent review of changes and evidence."),
                "attach_after_capabilities_priority": ["test", "implement"],
                "return_to_capability": "implement",
                "return_condition": "review_changes_requested",
            },
        ],
    },
}


def canonical_workflow_id(wf_id: str, catalog: dict[str, dict] | None = None) -> str:
    if "/" in wf_id:
        return wf_id
    for ns in ("team", "user", "builtin"):
        cand = f"{ns}/{wf_id}"
        if catalog is None or cand in catalog:
            return cand
    return f"builtin/{wf_id}"


def _validate_node(node: dict, allow_ext_prefix: bool = False) -> None:
    require_dict(node, "workflow node", ["id", "capability", "role", "description"])
    nid = node.get("id")
    if not isinstance(nid, str):
        raise Error(f"Invalid workflow node id: {nid!r}")
    if allow_ext_prefix:
        if not (_NODE_ID.fullmatch(nid) or re.fullmatch(r"ext::[a-z][a-z0-9_-]*::[a-z][a-z0-9_-]*", nid)):
            raise Error(f"Invalid composed node id: {nid!r}")
    elif not _NODE_ID.fullmatch(nid):
        raise Error(f"Invalid workflow node id: {nid!r}")
    if node.get("capability") not in CAPABILITIES:
        raise Error(f"Invalid capability: {node.get('capability')}")
    if node.get("role") not in ROLES:
        raise Error(f"Invalid role: {node.get('role')}")
    text_clean(node.get("description"), f"node {nid} description", 500)


def validate_workflow(obj: dict, expected_kind: str | None = None) -> dict:
    require_dict(
        obj,
        "workflow",
        [
            "schema", "id", "kind", "description", "entry_points", "nodes", "transitions",
            "requires_extensions", "incompatible_domains", "incompatible_extensions", "attachments",
        ],
    )
    if obj.get("schema") != 1:
        raise Error("Unsupported workflow schema")
    wid = obj.get("id")
    if not isinstance(wid, str) or not _WF_ID.fullmatch(wid):
        raise Error(f"Invalid workflow id: {wid!r}")
    kind = obj.get("kind")
    if kind not in ("domain", "extension"):
        raise Error(f"Invalid workflow kind: {kind!r}")
    if expected_kind and kind != expected_kind:
        raise Error(f"Expected workflow kind {expected_kind}, got {kind}")
    text_clean(obj.get("description"), f"workflow {wid} description", 500)
    assert_no_secret_recursive(obj, label=f"workflow {wid}")

    if kind == "domain":
        nodes = list_of(obj.get("nodes"), f"workflow {wid} nodes", 50)
        if not nodes:
            raise Error(f"Workflow {wid} has no nodes")
        node_ids: set[str] = set()
        for n in nodes:
            _validate_node(n)
            if n["id"] in node_ids:
                raise Error(f"Duplicate node id in {wid}: {n['id']}")
            node_ids.add(n["id"])
        entries = list_of(obj.get("entry_points"), f"workflow {wid} entry_points", 10)
        if not entries:
            raise Error(f"Workflow {wid} has no entry_points")
        for ep in entries:
            if ep not in node_ids:
                raise Error(f"Workflow {wid} entry_point not in nodes: {ep}")
        transitions = list_of(obj.get("transitions", []), f"workflow {wid} transitions", 200)
        default_seen: set[str] = set()
        for tr in transitions:
            require_dict(tr, "transition", ["from", "to", "condition"])
            src, dst, cond = tr.get("from"), tr.get("to"), tr.get("condition", "default")
            if src not in node_ids or dst not in node_ids:
                raise Error(f"Invalid transition {src} -> {dst} in {wid}")
            if cond not in CONDITIONS:
                raise Error(f"Invalid transition condition: {cond}")
            if cond == "default":
                if src in default_seen:
                    raise Error(f"Multiple default transitions from {src} in {wid}")
                default_seen.add(src)
    else:
        for field in ("requires_extensions", "incompatible_domains", "incompatible_extensions"):
            for ref in list_of(obj.get(field, []), field, 50):
                if not isinstance(ref, str) or not _WF_ID.fullmatch(ref):
                    raise Error(f"Invalid workflow reference in {field}: {ref!r}")
        attachments = list_of(obj.get("attachments", []), "attachments", 30)
        if not attachments:
            raise Error(f"Extension {wid} has no attachments")
        for att in attachments:
            require_dict(
                att,
                "attachment",
                [
                    "node", "entry_point", "attach_after_capabilities",
                    "attach_after_capabilities_priority", "attach_before_capabilities",
                    "return_to_capability", "return_condition", "fallback_if_missing",
                    "fallback_after_capability",
                ],
            )
            _validate_node(att.get("node"))
            for cap_key in ("attach_after_capabilities", "attach_after_capabilities_priority", "attach_before_capabilities"):
                if cap_key in att:
                    for cap in list_of(att[cap_key], cap_key, 20):
                        if cap not in CAPABILITIES:
                            raise Error(f"Invalid capability in {cap_key}: {cap}")
            if "return_to_capability" in att and att["return_to_capability"] not in CAPABILITIES:
                raise Error(f"Invalid return_to_capability: {att['return_to_capability']}")
            if "return_condition" in att and att["return_condition"] not in CONDITIONS:
                raise Error(f"Invalid return_condition: {att['return_condition']}")
    return obj


def _user_workflows_dir() -> Path:
    return xdg_config_home() / "aigov" / "workflows"


def load_catalog(team_workflows: dict[str, dict] | None = None, include_user: bool = True) -> dict[str, dict]:
    catalog: dict[str, dict] = {}
    for k, v in BUILTIN_DOMAINS.items():
        catalog[k] = copy.deepcopy(v)
    for k, v in BUILTIN_EXTENSIONS.items():
        catalog[k] = copy.deepcopy(v)
    if team_workflows:
        for k, v in team_workflows.items():
            validate_workflow(v)
            if not k.startswith("team/") or v["id"] != k:
                raise Error(f"Team workflow must use team/<id> namespace: {k}")
            catalog[k] = copy.deepcopy(v)
    if include_user:
        udir = _user_workflows_dir()
        if udir.is_dir():
            for fp in sorted(udir.glob("*.json")):
                obj = parse(fp.read_bytes(), str(fp))
                validate_workflow(obj)
                if not obj["id"].startswith("user/"):
                    raise Error(f"User workflow {fp} must use user/<id> namespace")
                catalog[obj["id"]] = obj
    return catalog


def load_team_workflows_from_snapshot(snapshot) -> dict[str, dict]:
    res: dict[str, dict] = {}
    for p in sorted(snapshot.entries):
        if p.startswith(".agents/workflows/") and p.endswith(".json"):
            obj = parse(snapshot.read(p), p)
            validate_workflow(obj)
            stem = Path(p).stem
            expected_id = f"team/{stem}"
            if obj["id"] != expected_id:
                raise Error(f"Team workflow {p} must have id {expected_id}, got {obj['id']}")
            res[expected_id] = obj
    return res


def create_user_workflow(raw_id: str, source_file: Path) -> dict:
    short = raw_id.split("/", 1)[1] if raw_id.startswith("user/") else raw_id
    if not _SHORT_ID.fullmatch(short):
        raise Error(f"Invalid workflow id: {raw_id!r}")
    obj = parse(Path(source_file).read_bytes(), str(source_file))
    obj["id"] = f"user/{short}"
    obj.setdefault("schema", 1)
    validate_workflow(obj)
    dest = _user_workflows_dir() / f"{short}.json"
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    write_atomic(dest, pretty(obj), mode=0o600)
    return obj


def _resolve_extension_order(requested: list[str], catalog: dict[str, dict]) -> list[str]:
    """Transitive closure of requires_extensions + deterministic topological sort (cycle -> Error)."""
    needed: set[str] = set()
    stack = list(requested)
    while stack:
        eid = canonical_workflow_id(stack.pop(), catalog)
        if eid not in catalog or catalog[eid]["kind"] != "extension":
            raise Error(f"Unknown workflow extension: {eid}")
        if eid in needed:
            continue
        needed.add(eid)
        for req in catalog[eid].get("requires_extensions", []):
            stack.append(req)

    # Build dependency graph: req -> eid
    in_deg: dict[str, int] = {eid: 0 for eid in needed}
    adj: dict[str, list[str]] = {eid: [] for eid in needed}
    for eid in sorted(needed):
        for req in sorted(set(catalog[eid].get("requires_extensions", []))):
            canon_req = canonical_workflow_id(req, catalog)
            if canon_req not in needed:
                raise Error(f"Missing required extension {canon_req} for {eid}")
            adj[canon_req].append(eid)
            in_deg[eid] += 1

    # Kahn's algorithm with lexicographical tie-breaking on canonical ID.
    ready = sorted(eid for eid, d in in_deg.items() if d == 0)
    ordered: list[str] = []
    while ready:
        cur = ready.pop(0)
        ordered.append(cur)
        for nxt in sorted(adj[cur]):
            in_deg[nxt] -= 1
            if in_deg[nxt] == 0:
                ready.append(nxt)
                ready.sort()
    if len(ordered) != len(needed):
        raise Error("Cyclic extension dependencies detected")
    return ordered


def _bfs_order(entry_points: list[str], transitions: list[dict], all_node_ids: list[str]) -> list[str]:
    adj: dict[str, list[str]] = {}
    for tr in transitions:
        adj.setdefault(tr["from"], []).append(tr["to"])
    visited: list[str] = []
    seen: set[str] = set()
    q = deque(entry_points)
    while q:
        cur = q.popleft()
        if cur in seen:
            continue
        seen.add(cur)
        visited.append(cur)
        for nxt in adj.get(cur, []):
            if nxt not in seen:
                q.append(nxt)
    for nid in all_node_ids:
        if nid not in seen:
            visited.append(nid)
    return visited


def _validate_composed_graph(composed: dict) -> None:
    node_ids = [n["id"] for n in composed["nodes"]]
    if len(node_ids) != len(set(node_ids)):
        raise Error("Composed workflow has duplicate node IDs")
    node_set = set(node_ids)
    for ep in composed["entry_points"]:
        if ep not in node_set:
            raise Error(f"Composed workflow entry_point missing: {ep}")
    defaults: set[str] = set()
    for tr in composed["transitions"]:
        if tr["from"] not in node_set or tr["to"] not in node_set:
            raise Error(f"Composed workflow broken transition: {tr}")
        if tr["condition"] not in CONDITIONS:
            raise Error(f"Composed workflow invalid condition: {tr['condition']}")
        if tr["condition"] == "default":
            if tr["from"] in defaults:
                raise Error(f"Composed workflow has multiple default transitions from {tr['from']}")
            defaults.add(tr["from"])


def compose_workflow(
    domain_id: str,
    extension_ids: list[str] | None = None,
    catalog: dict[str, dict] | None = None,
) -> dict:
    """Deterministically compose a domain workflow with operational extensions (C05)."""
    cat = catalog if catalog is not None else load_catalog()
    dom_canon = canonical_workflow_id(domain_id, cat)
    if dom_canon not in cat or cat[dom_canon]["kind"] != "domain":
        raise Error(f"Unknown domain workflow: {domain_id}")
    domain = copy.deepcopy(cat[dom_canon])
    ordered_exts = _resolve_extension_order(list(extension_ids or []), cat)

    # Check domain/extension and extension/extension incompatibilities.
    ext_set = set(ordered_exts)
    for eid in ordered_exts:
        ext = cat[eid]
        if dom_canon in [canonical_workflow_id(x, cat) for x in ext.get("incompatible_domains", [])]:
            raise Error(f"Extension {eid} is incompatible with domain workflow {dom_canon}")
        for inc in ext.get("incompatible_extensions", []):
            inc_c = canonical_workflow_id(inc, cat)
            if inc_c in ext_set:
                raise Error(f"Extension {eid} is incompatible with extension {inc_c}")

    nodes: list[dict] = copy.deepcopy(domain["nodes"])
    transitions: list[dict] = copy.deepcopy(domain["transitions"])
    entry_points: list[str] = list(domain["entry_points"])

    def _node_by_id(nid: str) -> dict | None:
        for n in nodes:
            if n["id"] == nid:
                return n
        return None

    def _unique_id(base_id: str) -> str:
        existing = {n["id"] for n in nodes}
        if base_id not in existing:
            return base_id
        idx = 2
        while f"{base_id}__{idx}" in existing:
            idx += 1
        return f"{base_id}__{idx}"

    def _splice_after(anchor_id: str, new_node: dict) -> None:
        nodes.append(new_node)
        nid = new_node["id"]
        old_default_idx = None
        for i, tr in enumerate(transitions):
            if tr["from"] == anchor_id and tr["condition"] == "default":
                old_default_idx = i
                break
        if old_default_idx is not None:
            target = transitions[old_default_idx]["to"]
            transitions[old_default_idx] = _edge(anchor_id, nid, "default")
            transitions.append(_edge(nid, target, "default"))
        else:
            transitions.append(_edge(anchor_id, nid, "default"))

    def _splice_before(target_id: str, new_node: dict) -> None:
        nodes.append(new_node)
        nid = new_node["id"]
        moved = False
        for tr in transitions:
            if tr["to"] == target_id and tr["condition"] == "default" and tr["from"] != nid:
                tr["to"] = nid
                moved = True
        if not moved:
            for i, ep in enumerate(entry_points):
                if ep == target_id:
                    entry_points[i] = nid
        transitions.append(_edge(nid, target_id, "default"))

    def _find_anchors(caps: set[str], skip_prefix: str) -> list[str]:
        order = _bfs_order(entry_points, transitions, [n["id"] for n in nodes])
        out = []
        for nid in order:
            n = _node_by_id(nid)
            if n and n["capability"] in caps and not nid.startswith(skip_prefix):
                out.append(nid)
        return out

    primary_entry = entry_points[0]

    for eid in ordered_exts:
        ext = cat[eid]
        ext_short = eid.split("/", 1)[1]
        prefix = f"ext::{ext_short}::"

        for att in ext.get("attachments", []):
            base_node = att["node"]
            ns_id_base = f"{prefix}{base_node['id']}"

            if att.get("entry_point"):
                new_node = {**copy.deepcopy(base_node), "id": _unique_id(ns_id_base)}
                nodes.append(new_node)
                entry_points.append(new_node["id"])
                transitions.append(_edge(new_node["id"], primary_entry, "default"))
                continue

            if "attach_after_capabilities" in att:
                anchors = _find_anchors(set(att["attach_after_capabilities"]), prefix)
                if not anchors:
                    continue
                for anchor_id in anchors:
                    new_node = {**copy.deepcopy(base_node), "id": _unique_id(ns_id_base)}
                    _splice_after(anchor_id, new_node)
                continue

            if "attach_after_capabilities_priority" in att:
                chosen: list[str] = []
                for cap in att["attach_after_capabilities_priority"]:
                    found = _find_anchors({cap}, "ext::")
                    if found:
                        chosen = [found[-1]]
                        break
                if not chosen:
                    # Fallback: tail node (no outgoing default edge).
                    has_default = {tr["from"] for tr in transitions if tr["condition"] == "default"}
                    tails = [n["id"] for n in nodes if n["id"] not in has_default]
                    chosen = [tails[-1]] if tails else [nodes[-1]["id"]]
                for anchor_id in chosen:
                    new_node = {**copy.deepcopy(base_node), "id": _unique_id(ns_id_base)}
                    _splice_after(anchor_id, new_node)
                    if "return_to_capability" in att:
                        ret_cap = att["return_to_capability"]
                        ret_targets = _find_anchors({ret_cap}, "ext::")
                        if ret_targets:
                            cond = att.get("return_condition", "review_changes_requested")
                            transitions.append(_edge(new_node["id"], ret_targets[0], cond))
                continue

            if "attach_before_capabilities" in att:
                targets = _find_anchors(set(att["attach_before_capabilities"]), prefix)
                if targets:
                    new_node = {**copy.deepcopy(base_node), "id": _unique_id(ns_id_base)}
                    _splice_before(targets[0], new_node)
                elif att.get("fallback_after_capability"):
                    fb = _find_anchors({att["fallback_after_capability"]}, prefix)
                    if fb:
                        new_node = {**copy.deepcopy(base_node), "id": _unique_id(ns_id_base)}
                        _splice_after(fb[-1], new_node)

    composed = {
        "schema": 1,
        "domain": dom_canon,
        "extensions": ordered_exts,
        "entry_points": entry_points,
        "nodes": nodes,
        "transitions": transitions,
    }
    _validate_composed_graph(composed)
    composed["workflow_digest"] = digest(composed)
    return composed


def format_catalog(catalog: dict[str, dict], fmt: str = "json"):
    items = []
    for wid in sorted(catalog):
        w = catalog[wid]
        items.append({
            "id": w["id"],
            "kind": w["kind"],
            "description": w["description"],
            "requires_extensions": w.get("requires_extensions", []),
            "incompatible_domains": w.get("incompatible_domains", []),
            "incompatible_extensions": w.get("incompatible_extensions", []),
        })
    if fmt == "json":
        return {"schema": 1, "capabilities": sorted(CAPABILITIES), "roles": sorted(ROLES), "workflows": items}
    lines = ["# AIGOV Workflow Catalog", "", "## Domain workflows"]
    for it in items:
        if it["kind"] == "domain":
            lines.append(f"- `{it['id']}`: {it['description']}")
    lines.extend(["", "## Extensions"])
    for it in items:
        if it["kind"] == "extension":
            extras = []
            if it["requires_extensions"]:
                extras.append("requires=" + ",".join(it["requires_extensions"]))
            if it["incompatible_domains"]:
                extras.append("incompatible=" + ",".join(it["incompatible_domains"]))
            suffix = f" ({'; '.join(extras)})" if extras else ""
            lines.append(f"- `{it['id']}`: {it['description']}{suffix}")
    return "\n".join(lines) + "\n"


_DOMAIN_SIGNALS: dict[str, tuple[tuple[str, int], ...]] = {
    "builtin/debug": (
        (r"\b(?:bug|bugs|fix|fixes|crash|crashes|error|errors|erreur|erreurs|corrig\w*|panne|regression|debug|echec|fail|failing|broken|stacktrace|traceback)\b", 3),
        (r"\b(?:issue|incident|hotfix)\b", 1),
    ),
    "builtin/refactor": (
        (r"\b(?:refactor\w*|remani\w*|restructur\w*|clean\s+up|cleanup|nettoy\w*|rename|renomm\w*|decoupl\w*|simplify|simplif\w*)\b", 3),
        (r"\b(?:debt|dette|extract)\b", 2),
    ),
    "builtin/review": (
        (r"\b(?:review|revue|audit|code\s+review|mr\s+review|pr\s+review)\b", 3),
        (r"\b(?:inspect\w*|check\s+diff)\b", 2),
    ),
    "builtin/spec": (
        (r"\b(?:spec|specif\w*|adr|rfc|architecture|conception)\b", 3),
        (r"\b(?:design\s+doc|design)\b", 2),
    ),
    "builtin/research": (
        (r"\b(?:research|recherch\w*|compar\w*|etude|benchmark|investigat\w*|spike|poc)\b", 3),
    ),
    "builtin/explore": (
        (r"\b(?:explore|explor\w*|comprend\w*|understand|walkthrough|onboard|cartograph\w*)\b", 3),
    ),
    "builtin/quick": (
        (r"\b(?:typo|faute|one[- ]line|petite\s+modif\w*|quick|rapide|minor|mineur|tweak)\b", 3),
    ),
    "builtin/feature": (
        (r"\b(?:feature|fonctionnalit\w*|implement\w*|add|ajouter|ajout|create|creer|build|construire|endpoint|support)\b", 2),
    ),
}


def suggest_workflow(text: str, git_state: dict | None = None) -> dict:
    """Deterministic offline FR/EN workflow suggestion using word-boundary weighted scoring."""
    t = strip_accents(text).lower()
    reasons: list[str] = []
    extensions: list[str] = []

    scores: dict[str, int] = {}
    for dom, patterns in _DOMAIN_SIGNALS.items():
        sc = 0
        for pat, weight in patterns:
            matches_found = re.findall(pat, t)
            if matches_found:
                sc += weight * len(matches_found)
        scores[dom] = sc

    best_score = max(scores.values())
    if best_score > 0:
        # Deterministic tie-breaking by domain priority order
        priority = (
            "builtin/debug", "builtin/refactor", "builtin/review", "builtin/spec",
            "builtin/research", "builtin/explore", "builtin/quick", "builtin/feature",
        )
        domain = next(d for d in priority if scores[d] == best_score)
        reasons.append(f"highest weighted signal score ({best_score}) for {domain}")
    else:
        domain = "builtin/feature"
        reasons.append("defaulting to feature delivery workflow (no specialized domain keywords)")

    root_modules: set[str] = set()
    dirty_paths = (git_state or {}).get("dirty_paths") or []
    for p in dirty_paths:
        root_modules.add(p.split("/", 1)[0] if "/" in p else ".")
    if len(root_modules) >= 3:
        reasons.append(f"multiple root modules dirty ({len(root_modules)})")
        extensions.append("builtin/checkpointing")

    if re.search(r"\b(?:long|plusieurs\s+sessions|multi[- ]session|migration|overnight|complexe|complex|large)\b", t):
        extensions.extend(["builtin/checkpointing", "builtin/long_running"])
        reasons.append("multi-session/complexity signals detected")
    if re.search(r"\b(?:parallel\w*|subagent\w*|sous[- ]agent\w*|multi[- ]agent|delegate|deleg\w*)\b", t):
        if domain != "builtin/quick":
            extensions.append("builtin/multi_agent")
            reasons.append("parallelization signals detected")
    if re.search(r"\b(?:security|securit\w*|auth\w*|crypto\w*|billing|payment|paiement|critique|critical|high[- ]risk)\b", t):
        if domain != "builtin/review":
            extensions.append("builtin/independent_review")
            reasons.append("high-risk/security signals detected")

    dedup_ext = []
    for e in extensions:
        if e not in dedup_ext:
            dedup_ext.append(e)

    return {
        "domain": domain,
        "extensions": dedup_ext,
        "scores": {k: v for k, v in scores.items() if v > 0},
        "reasons": reasons,
        "mode": "deterministic_offline_fallback",
        "root_modules_detected": sorted(root_modules),
    }
