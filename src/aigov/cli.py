from __future__ import annotations
import argparse, csv, math, os, sys
from pathlib import Path
from statistics import median
from . import __version__, context, knowledge, local, memory, tasks, workflows, workspace
from .analyzer import OpenCode, analyze, inventory
from .common import ConflictError, Error, digest, parse, pretty, repo_root, string, write_atomic
from .compiler import (
    BASELINE,
    KNOWLEDGE,
    LOCK,
    POLICY,
    evidence_check,
    load_markdown_skill_files,
    project_from_report,
    read_existing,
    read_existing_knowledge,
    read_manifest_info,
    render,
    scaffold_markdown_skill,
    shadow_check,
    validate_skill_folder_on_disk,
    verify_artifacts,
    write_plan,
)
from .policy import (
    ast_grep_version_qualified,
    check_all,
    counts,
    enforce_previous,
    load_team,
    merge,
    new_violations,
    validate_baseline,
    validate_policy,
)
from .repository import Snapshot, WorkingTreeSnapshot, head_sha, repo_identity, working_tree_state
from .storage import SQLiteManager


def out(obj) -> None:
    print(pretty(obj).decode(), end="")


def _repo(args) -> str:
    return getattr(args, "repo", None) or "."


def get_team(args, allow_local_default: bool = False, root=None, check_lock_digest: bool = False):
    p = getattr(args, "team", None) or os.environ.get("AIGOV_TEAM")
    used_default = False
    if not p and allow_local_default and not getattr(args, "ci", False):
        ucfg = workspace.load_user_config()
        p = ucfg.get("default_team_policy")
        used_default = bool(p)
    if not p:
        raise Error(
            "Set --team /trusted/policy.json or AIGOV_TEAM (or configure local default_team_policy via "
            "'aigov onboard --team ...' for non-CI local commands); no implicit trust in repository"
        )
    team = load_team(p)
    if used_default and check_lock_digest and root is not None:
        with Snapshot(root, "HEAD") as snap:
            if LOCK in snap.entries:
                lock_obj = snap.json(LOCK)
                if lock_obj.get("team_digest") and lock_obj["team_digest"] != digest(team):
                    raise Error(
                        f"Local default_team_policy ({p}) digest does not match repository {LOCK}. "
                        "Update your L1 policy or pass --team explicitly."
                    )
    return team


def _resolve_ast_grep_batch(args) -> bool:
    if getattr(args, "ast_grep_batch", False):
        return True
    mode = getattr(args, "ast_grep_mode", "auto")
    if mode == "batch":
        return True
    if mode == "unit":
        return False
    return ast_grep_version_qualified(getattr(args, "ast_grep", "ast-grep"))


def _clone_db(root) -> tuple[SQLiteManager, Path, dict]:
    user_cfg = workspace.load_user_config()
    ddir = workspace.clone_data_dir(root, user_cfg=user_cfg)
    rr = repo_root(root)
    return SQLiteManager(ddir / "state.db", user_cfg=user_cfg, repo_root=rr), ddir, user_cfg


def _memory_db(root, scope: str) -> tuple[SQLiteManager, dict]:
    user_cfg = workspace.load_user_config()
    rr = repo_root(root)
    if scope == "global":
        gdir = workspace.global_data_dir(user_cfg=user_cfg, repo_root_path=rr)
        return SQLiteManager(gdir / "global.db", user_cfg=user_cfg, repo_root=rr), user_cfg
    if scope == "project" and user_cfg.get("share_m3_across_clones"):
        pdir = workspace.shared_project_data_dir(root, user_cfg=user_cfg)
        return SQLiteManager(pdir / "state.db", user_cfg=user_cfg, repo_root=rr), user_cfg
    ddir = workspace.clone_data_dir(root, user_cfg=user_cfg)
    return SQLiteManager(ddir / "state.db", user_cfg=user_cfg, repo_root=rr), user_cfg


def _team_wfs_safe(root) -> dict[str, dict]:
    try:
        with Snapshot(root, "HEAD") as snap:
            return workflows.load_team_workflows_from_snapshot(snap)
    except Error:
        return {}


# --- Governance commands ---

def cmd_scan(args, snap, team) -> None:
    client = None
    if args.model:
        if not args.allow_model:
            raise Error("Model analysis sends curated repository excerpts to your configured provider; use --allow-model only if authorized")
        client = OpenCode(args.model, args.opencode_config, args.timeout, args.opencode, team_policy=team)
    cache = workspace.clone_config_dir(snap.root) / "cache" if client else None
    report = analyze(snap, team, client, args.workers, args.shard_budget, cache, args.reduce_budget)
    if args.output:
        destination = Path(args.output).expanduser().resolve()
        write_atomic(destination, pretty(report), 0o600)
        print(f"Review proposal: {destination} (not auto-promoted).")
    else:
        out(report)


def cmd_draft(args, snap, team) -> None:
    report = parse(Path(args.report).read_bytes(), "scan report")
    if report.get("source_sha") != snap.sha or report.get("team_digest") != digest(team):
        raise Error("Scan report is stale or belongs to a different policy")
    selected = set(args.select or [])
    rows = report.get("observations", [])
    if not args.all and not selected:
        out({"candidates": [{"id": digest(r)[:12], "kind": r["kind"], "text": r["text"]} for r in rows]})
        return
    if selected and not selected.issubset({digest(r)[:12] for r in rows}):
        raise Error("Unknown observation ID")
    project = read_existing(snap) or project_from_report(report)
    for r in rows:
        ident = digest(r)[:12]
        if not args.all and ident not in selected:
            continue
        if r["kind"] == "debt":
            continue
        if r["kind"] == "skill":
            sid = "project-" + ident
            if sid not in {x["id"] for x in project["skills"]}:
                project["skills"].append({
                    "id": sid,
                    "description": r["text"][:500],
                    "steps": [r["text"], "Verify the proposed procedure against the approved patterns and run the relevant checks."],
                    "references": sorted({e["path"] for e in r["evidence"]}),
                })
        else:
            gid = "L2-OBS-" + ident.upper()
            if gid not in {x["id"] for x in project["guides"]}:
                project["guides"].append({
                    "id": gid,
                    "text": r["text"],
                    "reason": r["reason"],
                    "retire_when": "Reassess if referenced patterns or architecture change.",
                    "evidence": r["evidence"],
                })
    validate_policy(project, "L2")
    merge(team, project)
    evidence_check(project, snap, read_existing(snap))
    if args.output:
        write_atomic(Path(args.output).expanduser().resolve(), pretty(project), 0o600)
        print("Draft generated; manually review before applying.")
    else:
        out(project)


def cmd_init_refresh(args, snap, team) -> None:
    old = read_existing(snap)
    if args.command == "refresh" and old is None:
        raise Error("Initialize repository first")
    if args.command == "init" and old is not None:
        raise Error("Already initialized; use refresh")
    report = analyze(snap, team)
    if args.project_policy:
        project = validate_policy(parse(Path(args.project_policy).read_bytes(), "project policy"), "L2")
        if old is not None and not args.approve_governance:
            enforce_previous(old, project)
    else:
        project = old.copy() if old else project_from_report(report)
    project = {**project, "facts": report["facts"], "source_sha": snap.sha}
    evidence_check(project, snap, old)
    merged = merge(team, project)
    use_batch = _resolve_ast_grep_batch(args)
    violations = check_all(snap, merged["checks"], args.ast_grep, skip_commands=True, ast_grep_batch=use_batch)
    secret_ids = {r["id"] for r in merged["checks"] if r["kind"] == "secret-scan"}
    secret_violations = [v for v in violations if v["rule"] in secret_ids]
    non_secret_violations = [v for v in violations if v["rule"] not in secret_ids]
    if secret_violations:
        print(f"Possible secrets detected ({len(secret_violations)}, never baselined):", file=sys.stderr)
        for v in secret_violations:
            print(f"  - {v['path']}:{v['line']}  [{v['rule']}] {v['message']}", file=sys.stderr)
        if not (sys.stdin.isatty() and sys.stderr.isatty()):
            raise Error("Possible secrets detected; resolve before initialization (never baselined).")
        try:
            print(
                f"Continue {args.command} anyway? (secrets will NOT be baselined) [y/N]: ",
                end="",
                flush=True,
                file=sys.stderr,
            )
            answer = input()
        except (EOFError, KeyboardInterrupt):
            answer = ""
            print(file=sys.stderr)
        if answer.strip().lower() not in ("y", "yes", "o", "oui"):
            raise Error("Initialization aborted due to possible secrets (never baselined).")
        print(
            "Continuing without baselining secrets; resolve or exclude them before running 'aigov verify'.",
            file=sys.stderr,
        )
    actual = counts(non_secret_violations)
    if old is None:
        if actual and not args.allow_baseline:
            out({"violations": non_secret_violations})
            raise Error("Existing violations; resolve or explicitly approve a legacy baseline with --allow-baseline")
        baseline = {"schema": 1, "counts": actual}
    else:
        previous = validate_baseline(snap.json(BASELINE))["counts"]
        additions = new_violations(non_secret_violations, previous)
        if additions and not args.allow_baseline:
            out({"violations": additions})
            raise Error("New violations; resolve before refresh")
        if additions and not args.approve_governance:
            raise Error("Baseline increases require explicit governance approval")
        baseline = {"schema": 1, "counts": actual}
    existing_k = read_existing_knowledge(snap)
    team_wfs = workflows.load_team_workflows_from_snapshot(snap)
    allow_plugins = bool(team.get("allow_executable_plugins", False))
    with WorkingTreeSnapshot(snap.root) as wt_snap:
        skill_files = load_markdown_skill_files(wt_snap, merged["skills"], allow_plugins=allow_plugins)
    files = render(
        team, project, baseline,
        knowledge_obj=existing_k, team_workflows=team_wfs, skill_files=skill_files,
    )
    shadow_check(snap, files, project=project, team=team)
    write_plan(snap.root, files, read_manifest_info(snap), args.apply)


def cmd_verify_working_tree(args, root, team) -> int:
    if args.ci:
        raise Error("--working-tree is forbidden with --ci")
    if args.partial_local:
        raise Error("--working-tree cannot be combined with --partial-local")
    if args.ref != "HEAD":
        raise Error("--working-tree cannot be combined with --ref")
    if args.base:
        raise Error("--base requires --ci")
    with WorkingTreeSnapshot(root) as wt_snap:
        if POLICY not in wt_snap.entries:
            raise Error(f"Repository not initialized ({POLICY} missing)")
        if BASELINE not in wt_snap.entries:
            raise Error(f"Baseline missing ({BASELINE})")
        project = validate_policy(wt_snap.json(POLICY), "L2")
        baseline = validate_baseline(wt_snap.json(BASELINE))
        if LOCK in wt_snap.entries:
            lock_obj = wt_snap.json(LOCK)
            if lock_obj.get("team_digest") and lock_obj["team_digest"] != digest(team):
                raise Error(
                    f"Team policy digest mismatch against {LOCK}; update L1 policy or run 'aigov refresh'"
                )
        merged = merge(team, project)
        allow_plugins = bool(team.get("allow_executable_plugins", False))
        load_markdown_skill_files(wt_snap, merged["skills"], allow_plugins=allow_plugins)
        violations = check_all(
            wt_snap,
            merged["checks"],
            args.ast_grep,
            execute_commands=args.execute_checks,
            ast_grep_batch=_resolve_ast_grep_batch(args),
        )
        secret_ids = {r["id"] for r in merged["checks"] if r["kind"] in ("secret-scan", "command")}
        bad = new_violations(violations, baseline["counts"])
        for v in violations:
            if v["rule"] in secret_ids and v not in bad:
                bad.append(v)
        result = {
            "status": "failed" if bad else "passed",
            "scope": "working_tree",
            "authoritative": False,
            "base_commit": wt_snap.sha,
            "changed_paths": sorted(wt_snap.changed_paths),
            "team": team["version"],
            "violations": bad,
            "legacy_occurrences": len(violations) - len(bad),
            "checks": len(merged["checks"]),
            "note": "Non-authoritative working-tree check; run 'aigov verify --ref INDEX' before committing and 'aigov verify --ci' in CI.",
        }
        out(result)
        return 1 if bad else 0


def cmd_verify(args, snap, team) -> int:
    if args.partial_local:
        if args.ci:
            raise Error("--partial-local is forbidden with --ci")
        if args.ref != "INDEX":
            raise Error("--partial-local requires --ref INDEX")
        print(
            "Warning: --partial-local verifies ONLY the staged Git index (not unstaged working tree changes).",
            file=sys.stderr,
        )
    project, baseline, _ = verify_artifacts(snap, team)
    if "source_sha" not in project:
        raise Error("Missing source snapshot")
    with Snapshot(snap.root, project["source_sha"]) as source:
        if inventory(source)[0] != project.get("facts"):
            raise Error("Project inventory does not match recorded source commit")
    merged = merge(team, project)
    allow_plugins = bool(team.get("allow_executable_plugins", False))
    if args.ci:
        if args.ref == "INDEX":
            raise Error("CI requires a committed revision")
        if not args.base and not args.bootstrap:
            raise Error("--ci requires --base <trusted-base-commit>, or protected --bootstrap for first adoption")
        if args.base:
            with Snapshot(snap.root, args.base) as base:
                if POLICY not in base.entries:
                    if not args.bootstrap:
                        raise Error("Base not initialized; first adoption must be specifically approved")
                elif not args.approve_governance:
                    old, oldbase, _ = verify_artifacts(base, team)
                    enforce_previous(old, project)
                    if old["guides"] != project["guides"] or old["skills"] != project["skills"]:
                        raise Error("New semantic L2 guides/skills require protected governance approval")
                    old_skill_files = load_markdown_skill_files(base, merge(team, old)["skills"], allow_plugins=allow_plugins)
                    new_skill_files = load_markdown_skill_files(snap, merged["skills"], allow_plugins=allow_plugins)
                    if old_skill_files != new_skill_files:
                        raise Error("Changes to native Markdown skills/resources (.agents/skills/**) require protected governance approval")
                    old_k = read_existing_knowledge(base)
                    new_k = read_existing_knowledge(snap)
                    if old_k != new_k:
                        raise Error("Changes to collective knowledge (.agents/knowledge.json) require protected governance approval")
                    old_wfs = workflows.load_team_workflows_from_snapshot(base)
                    new_wfs = workflows.load_team_workflows_from_snapshot(snap)
                    if old_wfs != new_wfs:
                        raise Error("Changes to team workflows (.agents/workflows/*.json) require protected governance approval")
                    for k, v in baseline["counts"].items():
                        if v > oldbase["counts"].get(k, 0):
                            raise Error("Candidate PR increased the legacy baseline")
    elif args.base:
        raise Error("--base requires --ci")
    violations = check_all(
        snap,
        merged["checks"],
        args.ast_grep,
        execute_commands=args.execute_checks,
        ast_grep_batch=_resolve_ast_grep_batch(args),
    )
    secret_ids = {r["id"] for r in merged["checks"] if r["kind"] in ("secret-scan", "command")}
    bad = new_violations(violations, baseline["counts"])
    for v in violations:
        if v["rule"] in secret_ids and v not in bad:
            bad.append(v)
    result = {
        "status": "failed" if bad else "passed",
        "commit": snap.sha,
        "team": team["version"],
        "violations": bad,
        "legacy_occurrences": len(violations) - len(bad),
        "checks": len(merged["checks"]),
    }
    if args.partial_local:
        result["scope"] = "staged_index_only"
    out(result)
    return 1 if bad else 0


def cmd_benchmark(path: str) -> None:
    groups: dict = {}
    opt_cols = ("resume_seconds", "context_bytes_injected", "checkpoint_drift_accurate", "coordination_overhead_seconds", "friction_score")
    with open(path, newline="", encoding="utf-8") as f:
        for i, row in enumerate(csv.DictReader(f), 2):
            try:
                mode = string(row["config"], "config", 100)
                ticket = string(row["ticket"], "ticket", 100)
                values = {k: float(row[k]) for k in ("resolved", "violations", "seconds", "tokens", "human_edits")}
                if any(not math.isfinite(v) or v < 0 for v in values.values()) or values["resolved"] not in (0, 1):
                    raise ValueError()
                extras = {}
                for col in opt_cols:
                    raw = row.get(col)
                    if raw is not None and raw.strip() != "":
                        fv = float(raw)
                        if not math.isfinite(fv) or fv < 0:
                            raise ValueError()
                        if col == "friction_score" and not 1 <= fv <= 5:
                            raise ValueError()
                        extras[col] = fv
            except (ValueError, KeyError) as e:
                raise Error(f"Invalid benchmark CSV line {i}") from e
            groups.setdefault(mode, []).append((ticket, values, extras))
    if not groups:
        raise Error("No benchmark rows")
    result = {}
    for mode, rows in groups.items():
        vals = [x[1] for x in rows]
        entry = {
            "runs": len(vals),
            "tickets": sorted({x[0] for x in rows}),
            "resolution_rate": sum(x["resolved"] for x in vals) / len(vals),
            **{"median_" + k: median(x[k] for x in vals) for k in ("violations", "seconds", "tokens", "human_edits")},
        }
        for col in opt_cols:
            col_vals = [x[2][col] for x in rows if col in x[2]]
            if col_vals:
                entry["median_" + col] = median(col_vals)
        result[mode] = entry
    comparable = len({tuple(v["tickets"]) for v in result.values()}) == 1
    out({
        "same_ticket_set": comparable,
        "note": "Opt-in aggregate measurements by configuration only (never per person); compare randomized repeated runs with identical base commits.",
        "configurations": result,
    })


# --- Workspace commands ---

def cmd_workspace(args) -> int:
    root = _repo(args)
    act = args.action
    if act == "setup":
        if args.uninstall_skill or args.uninstall_commands:
            res: dict = {}
            if args.uninstall_skill:
                res["global_skill_removed"] = workspace.uninstall_global_skill(target=args.skill_dir)
            if args.uninstall_commands:
                res["global_commands_removed"] = workspace.uninstall_global_commands()
            out(res)
            return 0
        overrides = {
            "autonomy": args.autonomy,
            "persistence": args.persistence,
            "orchestration": args.orchestration,
            "max_agents": args.max_agents,
            "workflow_mode": args.workflow_mode,
            "default_workflow": args.default_workflow,
            "default_extensions": args.extend if args.extend else None,
        }
        overrides = {k: v for k, v in overrides.items() if v is not None}
        d, eff = workspace.setup_workspace(
            root,
            preset=args.preset,
            overrides=overrides or None,
            model=args.model,
            standalone=True if args.standalone else None,
        )
        res = {"directory": str(d), "effective": eff}
        if args.install_skill:
            res["global_skill"] = str(workspace.install_global_skill(force=args.force, target=args.skill_dir))
        if args.install_commands:
            res["global_commands"] = [str(p) for p in workspace.install_global_commands()]
        out(res)
        return 0
    if act == "preset":
        d, eff = workspace.setup_workspace(root, preset=args.preset)
        out({"directory": str(d), "effective": eff})
        return 0
    if act == "config":
        if args.config_action == "show":
            if args.is_global:
                out(workspace.load_user_config())
            elif args.effective:
                out(workspace.resolve_preferences(root))
            else:
                out(workspace.load_workspace_config(root))
            return 0
        if args.config_action == "set":
            out(workspace.set_config_key(root, args.key, args.value, is_global=args.is_global))
            return 0
    if act == "migrate":
        out(workspace.migrate_from_v1(root, apply=args.apply))
        return 0
    if act == "doctor":
        tp = load_team(args.team) if args.team else None
        out(local.doctor(root, binary=args.opencode, team_policy=tp))
        return 0
    if act == "backup":
        db, _, _ = _clone_db(root)
        dest = db.backup(Path(args.output))
        out({"backup": str(dest)})
        return 0
    if act == "start":
        sess_ov = {}
        if args.free:
            sess_ov["workflow_mode"] = "free"
        if args.workflow:
            sess_ov["default_workflow"] = args.workflow
        if args.extend:
            sess_ov["default_extensions"] = args.extend
        if args.autonomy:
            sess_ov["autonomy"] = args.autonomy
        raw_args = args.args[1:] if args.args[:1] == ["--"] else args.args
        return local.launch(
            root,
            args.opencode,
            raw_args,
            variant=args.variant,
            standalone=args.standalone,
            task_id=args.task,
            session_overrides=sess_ov or None,
        )
    raise Error(f"Unknown workspace action: {act}")


def cmd_onboard(args) -> int:
    root = _repo(args)
    res = local.onboard(
        root,
        team_policy=args.team or os.environ.get("AIGOV_TEAM"),
        preset=args.preset,
        install_skill=not args.no_skill,
        skill_target=args.skill_dir,
        install_commands=args.install_commands,
        opencode_bin=args.opencode,
    )
    out(res)
    return 0


def cmd_skill(args) -> int:
    root = _repo(args)
    rr = repo_root(root)
    act = args.action
    if act == "new":
        out(scaffold_markdown_skill(
            rr,
            args.skill_id,
            args.description,
            when_to_use=args.when_to_use,
            when_not_to_use=args.when_not_to_use,
            apply=args.apply,
        ))
        return 0
    if act == "validate":
        allow_plugins = False
        try:
            tp = get_team(args, allow_local_default=True)
            allow_plugins = bool(tp.get("allow_executable_plugins", False))
        except Error:
            allow_plugins = False
        if args.skill_id:
            out(validate_skill_folder_on_disk(rr, args.skill_id, allow_plugins=allow_plugins))
            return 0
        sdir = rr / ".agents" / "skills"
        if not sdir.is_dir():
            out({"validated": []})
            return 0
        results = []
        for sub in sorted(sdir.iterdir()):
            if sub.is_dir():
                results.append(validate_skill_folder_on_disk(rr, sub.name, allow_plugins=allow_plugins))
        out({"validated": results})
        return 0
    if act == "list":
        declared: dict[str, dict] = {}
        with WorkingTreeSnapshot(rr) as wt:
            if POLICY in wt.entries:
                proj = validate_policy(wt.json(POLICY), "L2")
                for s in proj.get("skills", []):
                    declared[s["id"]] = {
                        "id": s["id"],
                        "kind": s.get("kind", "inline"),
                        "description": s["description"],
                        "when_to_use": s.get("when_to_use"),
                        "resources": s.get("resources", []),
                        "source": "L2",
                    }
        try:
            tp = get_team(args, allow_local_default=True)
            for s in tp.get("skills", []):
                declared.setdefault(s["id"], {
                    "id": s["id"],
                    "kind": s.get("kind", "inline"),
                    "description": s["description"],
                    "when_to_use": s.get("when_to_use"),
                    "resources": s.get("resources", []),
                    "source": "L1",
                })
        except Error:
            pass
        on_disk = []
        sdir = rr / ".agents" / "skills"
        if sdir.is_dir():
            for sub in sorted(sdir.iterdir()):
                if sub.is_dir() and (sub / "SKILL.md").is_file():
                    on_disk.append(sub.name)
        undeclared = [sid for sid in on_disk if sid not in declared]
        out({"skills": [declared[k] for k in sorted(declared)], "undeclared_on_disk": undeclared})
        return 0
    if act == "show":
        info = validate_skill_folder_on_disk(rr, args.skill_id, allow_plugins=False)
        body = (rr / ".agents" / "skills" / args.skill_id / "SKILL.md").read_text(encoding="utf-8")
        if args.format == "json":
            out({**info, "content": body})
        else:
            print(body, end="" if body.endswith("\n") else "\n")
        return 0
    raise Error(f"Unknown skill action: {act}")


# --- Workflow commands ---

def cmd_workflow(args) -> int:
    root = _repo(args)
    cat = workflows.load_catalog(team_workflows=_team_wfs_safe(root))
    act = args.action
    if act == "list":
        items = []
        for wid in sorted(cat):
            w = cat[wid]
            if args.kind != "all" and w["kind"] != args.kind:
                continue
            items.append({"id": w["id"], "kind": w["kind"], "description": w["description"]})
        out({"workflows": items})
        return 0
    if act == "catalog":
        res = workflows.format_catalog(cat, fmt=args.format)
        if args.format == "json":
            out(res)
        else:
            print(res, end="")
        return 0
    if act == "show":
        if args.extend:
            out(workflows.compose_workflow(args.id, args.extend, catalog=cat))
        else:
            canon = workflows.canonical_workflow_id(args.id, cat)
            if canon not in cat:
                raise Error(f"Unknown workflow: {args.id}")
            if cat[canon]["kind"] == "domain":
                out(workflows.compose_workflow(canon, [], catalog=cat))
            else:
                out(cat[canon])
        return 0
    if act == "suggest":
        try:
            wt = working_tree_state(root)
        except Error:
            wt = None
        s = workflows.suggest_workflow(args.text, git_state=wt)
        if args.format == "json":
            out(s)
        else:
            print(f"Suggested domain: {s['domain']}")
            print(f"Extensions: {', '.join(s['extensions']) or 'none'}")
            print("Reasons: " + "; ".join(s["reasons"]))
        return 0
    if act == "create":
        obj = workflows.create_user_workflow(args.id, Path(args.from_file))
        out(obj)
        return 0
    raise Error(f"Unknown workflow action: {act}")


# --- Task, mission, board, worktree commands ---

def cmd_task(args) -> int:
    root = _repo(args)
    db, ddir, user_cfg = _clone_db(root)
    env_qual = bool(user_cfg.get("env_task_id_qualified", False))
    act = args.action

    if act == "new":
        t = tasks.create_task(
            db,
            root,
            args.title,
            objective=args.objective or "",
            workflow_id=args.workflow or "builtin/feature",
            extensions=args.extend or [],
            depends_on=args.depends_on or [],
            team_workflows=_team_wfs_safe(root),
        )
        tasks.write_task_projections(db, ddir, t)
        out(t)
        return 0
    if act == "list":
        out({"tasks": tasks.list_tasks(db, status=args.status)})
        return 0
    if act == "use":
        out(tasks.bind_workspace_read_only(db, root, args.task_id))
        return 0
    if act == "status":
        tid = tasks.resolve_task_id(db, root, explicit_task=args.task, for_write=False, env_task_id_qualified=env_qual)
        t = tasks.get_task(db, tid)
        if args.format == "json":
            out(t)
        else:
            print(tasks._render_state_md(t).decode("utf-8"), end="")
        return 0
    if act == "transition":
        tid = tasks.resolve_task_id(db, root, explicit_task=args.task, for_write=True, env_task_id_qualified=env_qual)
        out(tasks.transition_task(
            db, ddir, tid, args.status, args.expected_revision,
            reason=args.reason, force_deps=args.force_deps,
        ))
        return 0
    if act == "step":
        tid = tasks.resolve_task_id(db, root, explicit_task=args.task, for_write=True, env_task_id_qualified=env_qual)
        step_act = "skip" if args.skip else "done"
        out(tasks.mark_node_completed(
            db, tid, args.node_id, args.expected_revision, action=step_act, data_dir=ddir,
        ))
        return 0
    if act == "depend":
        tasks.add_task_dependency(db, args.task_id, args.on)
        out(tasks.get_task(db, args.task_id))
        return 0
    if act == "config":
        if args.task_config_action == "set":
            tid = tasks.resolve_task_id(db, root, explicit_task=args.task, for_write=True, env_task_id_qualified=env_qual)
            out(tasks.set_task_override(db, ddir, tid, args.key, args.value, args.expected_revision))
            return 0
    if act == "switch-workflow":
        tid = tasks.resolve_task_id(db, root, explicit_task=args.task, for_write=True, env_task_id_qualified=env_qual)
        out(tasks.recompose_task_workflow(db, ddir, tid, args.expected_revision, new_domain=args.domain_id, team_workflows=_team_wfs_safe(root)))
        return 0
    if act == "extend":
        tid = tasks.resolve_task_id(db, root, explicit_task=args.task, for_write=True, env_task_id_qualified=env_qual)
        out(tasks.recompose_task_workflow(db, ddir, tid, args.expected_revision, add_ext=args.ext_id, team_workflows=_team_wfs_safe(root)))
        return 0
    if act == "unextend":
        tid = tasks.resolve_task_id(db, root, explicit_task=args.task, for_write=True, env_task_id_qualified=env_qual)
        out(tasks.recompose_task_workflow(db, ddir, tid, args.expected_revision, remove_ext=args.ext_id, team_workflows=_team_wfs_safe(root)))
        return 0
    if act == "checkpoint":
        tid = tasks.resolve_task_id(db, root, explicit_task=args.task, for_write=True, env_task_id_qualified=env_qual)
        t, cp = tasks.create_checkpoint(
            db, ddir, root, tid, args.summary, args.expected_revision,
            next_steps=args.next or [], blockers=args.blocker or [],
        )
        out({"task": t, "checkpoint": cp})
        return 0
    if act == "resume":
        info = tasks.resume_task(db, root, args.task_id)
        if args.format == "json":
            out(info)
        else:
            print(tasks._render_state_md(info["task"], latest_cp=info["latest_checkpoint"]).decode("utf-8"), end="")
            print(f"\nDrift: {info['drift']['drift']} — {info['drift']['reason']}")
        return 0
    if act == "mission":
        ma = args.mission_action
        if ma == "create":
            tid = tasks.resolve_task_id(db, root, explicit_task=args.task, for_write=True, env_task_id_qualified=env_qual)
            out(tasks.create_mission(
                db, root, tid, args.role, args.objective,
                read_scope=args.read_scope or [], write_scope=args.write_scope or [],
                depends_on=args.depends_on or [], acceptance_criteria=args.acceptance or [],
                output_contract=args.output_contract or "",
            ))
            return 0
        if ma == "list":
            tid = tasks.resolve_task_id(db, root, explicit_task=args.task, for_write=False, env_task_id_qualified=env_qual)
            ms = tasks.list_missions(db, tid)
            if args.format == "json":
                out({"task_id": tid, "missions": ms})
            else:
                for m in ms:
                    print(f"- [{m['id']}] rev={m['revision']} status={m['status']} role={m['role']} {m['objective']}")
            return 0
        if ma == "assign":
            tid = tasks.resolve_task_id(db, root, explicit_task=args.task, for_write=True, env_task_id_qualified=env_qual)
            out(tasks.assign_mission(db, tid, args.mission_id, args.expected_revision, args.assigned_to, session_id=args.session_id))
            return 0
        if ma == "start":
            tid = tasks.resolve_task_id(db, root, explicit_task=args.task, for_write=True, env_task_id_qualified=env_qual)
            out(tasks.start_mission(db, tid, args.mission_id, args.expected_revision))
            return 0
        if ma == "report":
            tid = tasks.resolve_task_id(db, root, explicit_task=args.task, for_write=True, env_task_id_qualified=env_qual)
            out(tasks.report_mission(db, tid, args.mission_id, args.expected_revision, args.summary, evidence=args.evidence or []))
            return 0
        if ma == "review":
            tid = tasks.resolve_task_id(db, root, explicit_task=args.task, for_write=True, env_task_id_qualified=env_qual)
            out(tasks.review_mission(db, tid, args.mission_id, args.expected_revision, accept=args.accept, reason=args.reason))
            return 0
        if ma == "integrate":
            tid = tasks.resolve_task_id(db, root, explicit_task=args.task, for_write=True, env_task_id_qualified=env_qual)
            out(tasks.integrate_mission(db, tid, args.mission_id, args.expected_revision, sha=args.sha))
            return 0
        if ma == "abandon":
            tid = tasks.resolve_task_id(db, root, explicit_task=args.task, for_write=True, env_task_id_qualified=env_qual)
            out(tasks.abandon_mission(db, tid, args.mission_id, args.expected_revision, reason=args.reason))
            return 0
        if ma == "conflicts":
            tid = tasks.resolve_task_id(db, root, explicit_task=args.task, for_write=False, env_task_id_qualified=env_qual)
            out(tasks.mission_conflicts(db, tid))
            return 0
        if ma == "brief":
            tid = tasks.resolve_task_id(db, root, explicit_task=args.task, for_write=False, env_task_id_qualified=env_qual)
            brief = tasks.render_mission_brief(db, tid, args.mission_id)
            if args.format == "json":
                out(brief)
            else:
                print(tasks.format_mission_brief_markdown(brief), end="")
            return 0
    if act == "board":
        ba = args.board_action
        if ba == "post":
            tid = tasks.resolve_task_id(db, root, explicit_task=args.task, for_write=True, env_task_id_qualified=env_qual)
            out(tasks.post_board(db, tid, args.role, args.kind, args.topic, args.content, mission_id=args.mission, evidence=args.evidence or []))
            return 0
        if ba == "read":
            tid = tasks.resolve_task_id(db, root, explicit_task=args.task, for_write=False, env_task_id_qualified=env_qual)
            entries = tasks.read_board(db, tid, role=args.role, kind=args.kind, topic=args.topic)
            if args.format == "json":
                out({"task_id": tid, "entries": entries})
            else:
                for e in entries:
                    print(f"- [{e['id']}] ({e['role']}/{e['kind']}/{e['topic']}) {e['content']}")
            return 0
    if act == "worktree":
        wa = args.worktree_action
        if wa == "add":
            tid = tasks.resolve_task_id(db, root, explicit_task=args.task, for_write=True, env_task_id_qualified=env_qual)
            out(tasks.create_task_worktree(db, ddir, root, tid, args.slot, mission_id=args.mission))
            return 0
        if wa == "list":
            out({"worktrees": tasks.list_task_worktrees(db, task_id=args.task)})
            return 0
        if wa == "clean":
            tid = tasks.resolve_task_id(db, root, explicit_task=args.task, for_write=True, env_task_id_qualified=env_qual)
            out(tasks.clean_task_worktree(db, root, tid, args.slot, target_branch=args.target_branch, force=args.force))
            return 0
    raise Error(f"Unknown task action: {act}")


# --- Memory commands ---

def _collect_memories_for_scopes(
    root,
    scope: str,
    task_id: str | None,
    query: str | None = None,
) -> tuple[list[dict], dict[str, float]]:
    scopes = ("task", "project", "global") if scope == "all" else (scope,)
    items: list[dict] = []
    fts_ranks: dict[str, float] = {}
    for sc in scopes:
        if sc == "task":
            db, _, user_cfg = _clone_db(root)
            tid = task_id
            if not tid:
                try:
                    tid = tasks.resolve_task_id(
                        db, root, explicit_task=None, for_write=False,
                        env_task_id_qualified=bool(user_cfg.get("env_task_id_qualified")),
                    )
                except Error:
                    if scope == "all":
                        continue
                    raise
            items.extend(memory.list_memories(db, "task", task_id=tid))
            if query:
                hits = db.fts_search("task_memory_fts", query, limit=200)
                if hits:
                    for mid, rk in hits.items():
                        fts_ranks[mid] = min(rk, fts_ranks.get(mid, rk))
        else:
            db, _ = _memory_db(root, sc)
            items.extend(memory.list_memories(db, sc))
            if query:
                hits = db.fts_search("personal_memory_fts", query, limit=200)
                if hits:
                    for mid, rk in hits.items():
                        fts_ranks[mid] = min(rk, fts_ranks.get(mid, rk))
    return items, fts_ranks


def cmd_memory(args) -> int:
    root = _repo(args)
    rr = repo_root(root)
    act = args.action
    if act == "add":
        db, user_cfg = _memory_db(root, args.scope)
        tid = None
        if args.scope == "task":
            tid = tasks.resolve_task_id(db, root, explicit_task=args.task, for_write=True, env_task_id_qualified=bool(user_cfg.get("env_task_id_qualified")))
        out(memory.add_memory(
            db, args.scope, args.kind, args.content,
            root=None if args.scope == "global" else rr,
            task_id=tid, expected_revision=args.expected_revision,
            source=args.source, tags=args.tag or [], invalidate_on=args.invalidate_on or [],
            status=args.status or "active",
        ))
        return 0
    if act == "list":
        db, user_cfg = _memory_db(root, args.scope)
        tid = None
        if args.scope == "task":
            tid = tasks.resolve_task_id(db, root, explicit_task=args.task, for_write=False, env_task_id_qualified=bool(user_cfg.get("env_task_id_qualified")))
        items = memory.list_memories(db, args.scope, task_id=tid)
        if args.format == "json":
            out({"memories": items})
        else:
            for m in items:
                print(f"- [{m['id']}] ({m['scope']}/{m['kind']}/{m['status']}, rev={m['revision']}) {m['content']}")
        return 0
    if act == "search":
        entries, fts_ranks = _collect_memories_for_scopes(root, args.scope, args.task, query=args.query)
        dirty = working_tree_state(rr)["dirty_paths"]
        found = memory.search_memories(
            entries, args.query, repo_root=rr,
            include_stale=args.include_stale, include_candidates=args.include_candidates,
            limit=args.limit, fts_ranks=fts_ranks or None, dirty_paths=dirty,
        )
        out({"results": found})
        return 0
    if act == "check":
        entries, _ = _collect_memories_for_scopes(root, args.scope, args.task)
        out({"results": memory.check_memories(entries, rr)})
        return 0
    if act == "revalidate":
        db, user_cfg = _memory_db(root, args.scope)
        tid = None
        if args.scope == "task":
            tid = tasks.resolve_task_id(db, root, explicit_task=args.task, for_write=True, env_task_id_qualified=bool(user_cfg.get("env_task_id_qualified")))
        out(memory.revalidate_memory(db, args.scope, args.mem_id, args.expected_revision, rr, task_id=tid))
        return 0
    if act == "forget":
        db, user_cfg = _memory_db(root, args.scope)
        tid = None
        if args.scope == "task":
            tid = tasks.resolve_task_id(db, root, explicit_task=args.task, for_write=True, env_task_id_qualified=bool(user_cfg.get("env_task_id_qualified")))
        out(memory.forget_memory(db, args.scope, args.mem_id, args.expected_revision, task_id=tid))
        return 0
    raise Error(f"Unknown memory action: {act}")


# --- Context Provider commands ---

def _emit_context(payload: dict, fmt: str) -> None:
    if fmt == "json":
        out(payload)
    else:
        print(context.format_context_markdown(payload), end="")


def _prefs_summary(eff: dict) -> dict:
    return {
        "autonomy": eff["autonomy"],
        "persistence": eff["persistence"],
        "orchestration": eff["orchestration"],
        "max_agents": eff["max_agents"],
        "workflow_mode": eff["workflow_mode"],
        "default_workflow": eff["default_workflow"],
        "default_extensions": eff["default_extensions"],
        "approval_preference": eff["approval_preference"],
        "memory_policy": eff["memory_policy"],
        "risk_sensitivity": eff["risk_sensitivity"],
        "budget_hint": eff["budget_hint"],
    }


def cmd_context(args) -> int:
    root = _repo(args)
    rr = repo_root(root)
    db, _, user_cfg = _clone_db(root)
    env_qual = bool(user_cfg.get("env_task_id_qualified", False))
    act = args.action
    fmt = getattr(args, "format", "json")
    max_b = getattr(args, "max_bytes", context.DEFAULT_MAX_BYTES)
    cursor = getattr(args, "cursor", None)

    if act == "show":
        tid = None
        try:
            tid = tasks.resolve_task_id(db, root, explicit_task=args.task, for_write=False, env_task_id_qualified=env_qual)
        except Error:
            tid = None
        info = tasks.resume_task(db, root, tid) if tid else None
        task_ov = info["task"].get("overrides") if info else None
        eff = workspace.resolve_preferences(root, task_overrides=task_ov or None)
        items = []
        meta: dict = {"preferences": _prefs_summary(eff)}
        custom_md = workspace.read_custom_md(root)
        if custom_md:
            meta["custom_preferences"] = custom_md
        if info:
            t = info["task"]
            meta["task_id"] = tid
            meta["drift"] = info["drift"]
            items.append({
                "id": t["id"],
                "title": t["title"],
                "status": t["status"],
                "kind": "task",
                "content": (
                    f"revision={t['revision']} workflow={t['domain_workflow']} "
                    f"extensions={t['extensions']} node={t['current_node']}"
                ),
            })
            if info["latest_checkpoint"]:
                cp = info["latest_checkpoint"]
                items.append({
                    "id": cp["id"],
                    "kind": "checkpoint",
                    "status": cp["coverage_status"],
                    "content": cp["summary"],
                    "next_steps": cp.get("next_steps", []),
                    "blockers": cp.get("blockers", []),
                })
        payload = context.build_bounded_response("show", items, max_bytes=max_b, cursor=cursor, meta=meta)
        _emit_context(payload, fmt)
        return 0
    if act == "brief":
        tid = None
        try:
            tid = tasks.resolve_task_id(db, root, explicit_task=args.task, for_write=False, env_task_id_qualified=env_qual)
        except Error:
            tid = None
        info = tasks.resume_task(db, root, tid) if tid else None
        task_ov = info["task"].get("overrides") if info else None
        eff = workspace.resolve_preferences(root, task_overrides=task_ov or None)
        meta = {"preferences": _prefs_summary(eff)}
        custom_md = workspace.read_custom_md(root)
        if custom_md:
            meta["custom_preferences"] = custom_md
        if args.query:
            meta["query"] = args.query
        items = []
        if info:
            t = info["task"]
            meta["task_id"] = tid
            meta["drift"] = info["drift"]
            total_nodes = len(t["composed_workflow"].get("nodes", []))
            done_count = len(t.get("completed_nodes", []))
            recheck_s = f" recheck={t['needs_recheck_nodes']}" if t.get("needs_recheck_nodes") else ""
            items.append({
                "id": t["id"],
                "title": t["title"],
                "status": t["status"],
                "kind": "task",
                "content": (
                    f"revision={t['revision']} workflow={t['domain_workflow']} extensions={t['extensions']} "
                    f"node={t['current_node']} progress={done_count}/{total_nodes}{recheck_s}"
                ),
            })
            if info["latest_checkpoint"]:
                cp = info["latest_checkpoint"]
                items.append({
                    "id": cp["id"],
                    "kind": "checkpoint",
                    "status": cp["coverage_status"],
                    "content": cp["summary"],
                    "next_steps": cp.get("next_steps", []),
                    "blockers": cp.get("blockers", []),
                })
            active_ms = [m for m in tasks.list_missions(db, tid) if m["status"] not in ("integrated", "abandoned")]
            for m in active_ms[:5]:
                items.append({
                    "id": m["id"],
                    "kind": "mission",
                    "role": m["role"],
                    "revision": m["revision"],
                    "status": m["status"],
                    "objective": m["objective"],
                    "write_scope": m["write_scope"],
                    "worktree_path": m.get("worktree_path"),
                })
            decs = tasks.read_board(db, tid, kind="decision")[-5:]
            for d in decs:
                items.append({
                    "id": d["id"],
                    "kind": "decision",
                    "title": d["topic"],
                    "content": d["content"],
                })
        if args.query:
            dirty = working_tree_state(rr)["dirty_paths"]
            try:
                with Snapshot(rr, "HEAD") as snap:
                    kobj = read_existing_knowledge(snap) or knowledge.empty_knowledge()
                enriched_k = [
                    {**e, "freshness": (fr := knowledge.verify_freshness(e, rr, dirty_paths=dirty))["freshness"], "freshness_reason": fr["reason"]}
                    for e in kobj.get("entries", [])
                ]
                for ke in context.filter_knowledge_entries(enriched_k, args.query, include_stale=False)[:5]:
                    items.append({
                        "id": ke["id"],
                        "kind": f"knowledge/{ke['kind']}",
                        "title": ke["title"],
                        "freshness": ke["freshness"],
                        "content": ke["content"],
                    })
            except Error:
                pass
            entries, fts_ranks = _collect_memories_for_scopes(root, "all", tid, query=args.query)
            for me in memory.search_memories(
                entries, args.query, repo_root=rr,
                include_stale=False, include_candidates=False, limit=5,
                fts_ranks=fts_ranks or None, dirty_paths=dirty,
            ):
                items.append({
                    "id": me["id"],
                    "kind": f"memory/{me['scope']}/{me['kind']}",
                    "freshness": me["freshness"],
                    "content": me["content"],
                })
        payload = context.build_bounded_response("brief", items, max_bytes=max_b, cursor=cursor, meta=meta)
        _emit_context(payload, fmt)
        return 0
    if act == "workflow":
        tid = tasks.resolve_task_id(db, root, explicit_task=args.task, for_write=False, env_task_id_qualified=env_qual)
        t = tasks.get_task(db, tid)
        if fmt == "json":
            out({
                "banner": context.BANNER,
                "task_id": tid,
                "revision": t["revision"],
                "current_node": t["current_node"],
                "completed_nodes": t["completed_nodes"],
                "needs_recheck_nodes": t["needs_recheck_nodes"],
                "workflow_digest": t["workflow_digest"],
                "composed_workflow": t["composed_workflow"],
            })
        else:
            print(f"{context.BANNER}\n{tasks.render_workflow_progress_markdown(t)}", end="")
        return 0
    if act == "decisions":
        tid = tasks.resolve_task_id(db, root, explicit_task=args.task, for_write=False, env_task_id_qualified=env_qual)
        board = tasks.read_board(db, tid, kind="decision")
        mems = [m for m in memory.list_memories(db, "task", task_id=tid) if m["kind"] == "decision"]
        items = board + mems
        payload = context.build_bounded_response("decisions", items, max_bytes=max_b, cursor=cursor, meta={"task_id": tid})
        _emit_context(payload, fmt)
        return 0
    if act == "missions":
        tid = tasks.resolve_task_id(db, root, explicit_task=args.task, for_write=False, env_task_id_qualified=env_qual)
        ms = tasks.list_missions(db, tid)
        if args.mission:
            ms = [m for m in ms if m["id"] == args.mission]
        payload = context.build_bounded_response("missions", ms, max_bytes=max_b, cursor=cursor, meta={"task_id": tid})
        _emit_context(payload, fmt)
        return 0
    if act == "memory":
        entries, fts_ranks = _collect_memories_for_scopes(root, args.scope, args.task, query=args.query)
        dirty = working_tree_state(rr)["dirty_paths"]
        found = memory.search_memories(
            entries, args.query, repo_root=rr,
            include_stale=args.include_stale, include_candidates=args.include_candidates,
            limit=200, fts_ranks=fts_ranks or None, dirty_paths=dirty,
        )
        payload = context.build_bounded_response("memory", found, max_bytes=max_b, cursor=cursor, meta={"query": args.query})
        _emit_context(payload, fmt)
        return 0
    if act == "knowledge":
        with Snapshot(rr, "HEAD") as snap:
            kobj = read_existing_knowledge(snap) or knowledge.empty_knowledge()
        dirty = working_tree_state(rr)["dirty_paths"]
        enriched = [
            {**e, "freshness": (fr := knowledge.verify_freshness(e, rr, dirty_paths=dirty))["freshness"], "freshness_reason": fr["reason"]}
            for e in kobj.get("entries", [])
        ]
        found = context.filter_knowledge_entries(enriched, args.query, include_stale=args.include_stale)
        payload = context.build_bounded_response("knowledge", found, max_bytes=max_b, cursor=cursor, meta={"query": args.query})
        _emit_context(payload, fmt)
        return 0
    raise Error(f"Unknown context action: {act}")


# --- Collective knowledge M5 commands (cli coordinates knowledge -> compiler) ---

def cmd_knowledge(args) -> int:
    root = _repo(args)
    rr = repo_root(root)
    db, _, _ = _clone_db(root)
    act = args.action

    if act == "list":
        with Snapshot(rr, "HEAD") as snap:
            kobj = read_existing_knowledge(snap) or knowledge.empty_knowledge()
        if args.format == "json":
            out(kobj)
        else:
            print(knowledge.render_knowledge_md(kobj).decode("utf-8"), end="")
        return 0
    if act == "check":
        with Snapshot(rr, "HEAD") as snap:
            kobj = read_existing_knowledge(snap) or knowledge.empty_knowledge()
        dirty = working_tree_state(rr)["dirty_paths"]
        results = []
        has_issue = False
        for e in kobj.get("entries", []):
            fr = knowledge.verify_freshness(e, rr, dirty_paths=dirty)
            if fr["freshness"] in ("stale", "unknown"):
                has_issue = True
            results.append({"id": e["id"], "title": e["title"], "status": e.get("status"), **fr})
        out({"entries": results, "has_stale_or_unknown": has_issue})
        return 1 if has_issue else 0
    if act == "propose":
        src = args.source_ref
        if ":" in src:
            tid, bid = src.split(":", 1)
            entry = tasks.get_board_entry(db, tid, bid)
            ev_list = entry.get("evidence", [])
            src_path = None
            src_line = None
            inv_list = list(getattr(args, "invalidate_on", None) or [])
            for ev in ev_list:
                try:
                    ep, eln = memory._parse_source(ev)
                except Error:
                    continue
                if src_path is None:
                    src_path, src_line = ep, eln
                if ep and ep not in inv_list:
                    inv_list.append(ep)
            obs_sha = memory._compute_observed_sha(rr, src_path, inv_list, "project")
            p = knowledge.propose_knowledge(
                db,
                source_ref=src,
                title=args.title or f"{entry['topic']} ({entry['kind']})",
                content=entry["content"],
                kind="decision" if entry["kind"] == "decision" else "pattern",
                target_id=args.target_id,
                source_path=src_path,
                source_line=src_line,
                invalidate_on=inv_list,
                evidence=ev_list,
                observed_sha=obs_sha,
            )
        else:
            sc = args.scope
            mdb, _ = _memory_db(root, sc)
            mem = memory.get_memory(mdb, sc, src, task_id=args.task)
            p = knowledge.propose_knowledge(
                db,
                source_ref=src,
                title=args.title or f"{mem['kind']}: {mem['content'][:60]}",
                content=mem["content"],
                kind=mem["kind"] if mem["kind"] in knowledge.KNOWLEDGE_KINDS else "pattern",
                target_id=args.target_id,
                source_path=mem.get("source_path"),
                source_line=mem.get("source_line"),
                tags=mem.get("tags", []),
                invalidate_on=mem.get("invalidate_on", []),
                observed_sha=mem.get("observed_sha"),
                verified_sha=mem.get("verified_sha"),
                evidence=[f"{mem['source_path']}:{mem['source_line']}"] if mem.get("source_path") and mem.get("source_line") else ([mem["source_path"]] if mem.get("source_path") else []),
            )
        out(p)
        return 0
    if act == "proposal":
        pa = args.proposal_action
        if pa == "list":
            out({"proposals": knowledge.list_proposals(db)})
            return 0
        if pa == "show":
            out(knowledge.get_proposal(db, args.kp_id))
            return 0
        if pa == "check":
            res = knowledge.check_proposal(db, rr, args.kp_id, confirm_on_head=args.confirm_on_head)
            out(res)
            return 1 if res["issues"] else 0
        if pa == "edit":
            out(knowledge.update_proposal_content(
                db, args.kp_id, args.expected_revision,
                title=args.title, content=args.content,
                evidence=args.evidence, invalidate_on=args.invalidate_on,
            ))
            return 0
    if act == "publish":
        team = get_team(args, allow_local_default=True, root=rr, check_lock_digest=True)
        with Snapshot(rr, "HEAD") as snap:
            project = read_existing(snap)
            if project is None:
                raise Error("Repository must be initialized ('aigov init --apply') before publishing M5 knowledge")
            baseline = validate_baseline(snap.json(BASELINE))
            existing_k = read_existing_knowledge(snap) or knowledge.empty_knowledge()
            old_ids = {e["id"] for e in existing_k.get("entries", [])}
            team_wfs = workflows.load_team_workflows_from_snapshot(snap)
            merged = merge(team, project)
            allow_plugins = bool(team.get("allow_executable_plugins", False))
            skill_files = load_markdown_skill_files(snap, merged["skills"], allow_plugins=allow_plugins)
            p, new_k = knowledge.prepare_publish(db, rr, args.kp_id, args.expected_revision, existing_knowledge=existing_k)
            files = render(
                team, project, baseline,
                knowledge_obj=new_k, team_workflows=team_wfs, skill_files=skill_files,
            )
            shadow_check(snap, files, project=project, team=team)
            manifest_info = read_manifest_info(snap)
        write_plan(rr, files, manifest_info, apply=args.apply)
        if args.apply:
            target_id = p["target_id"]
            if not target_id:
                added = [e["id"] for e in new_k["entries"] if e["id"] not in old_ids]
                target_id = added[0] if added else None
            updated_p = knowledge.mark_published(db, args.kp_id, args.expected_revision, target_id=target_id)
            out({"status": "published", "target_id": target_id, "proposal": updated_p})
        return 0
    raise Error(f"Unknown knowledge action: {act}")


# --- Argument parser ---

def _add_repo_flag(p, suppress: bool = True) -> None:
    if suppress:
        p.add_argument("--repo", default=argparse.SUPPRESS)
    else:
        p.add_argument("--repo", default=".")


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="aigov", description="Governance & workspace orchestration for Git repositories, OpenCode-first")
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("--repo", default=".", help="Target Git repository path")
    sub = p.add_subparsers(dest="command", required=True)

    def gov(name: str, hlp: str):
        q = sub.add_parser(name, help=hlp)
        _add_repo_flag(q)
        q.add_argument("--ref", default="HEAD")
        q.add_argument("--team")
        return q

    a = gov("scan", "Extract facts and candidate observations (read-only)")
    a.add_argument("--model")
    a.add_argument("--allow-model", action="store_true")
    a.add_argument("--opencode", default="opencode")
    a.add_argument("--opencode-config")
    a.add_argument("--timeout", type=int, default=180)
    a.add_argument("--workers", type=int, default=2)
    a.add_argument("--shard-budget", type=int, default=32000)
    a.add_argument("--reduce-budget", type=int, default=48000)
    a.add_argument("--output")

    a = gov("draft", "Convert selected observations into reviewable L2 policy/skills")
    a.add_argument("report")
    a.add_argument("--select", action="append")
    a.add_argument("--all", action="store_true")
    a.add_argument("--output")

    for name in ("init", "refresh"):
        a = gov(name, "Generate a reviewable governance diff")
        a.add_argument("--project-policy")
        a.add_argument("--apply", action="store_true")
        a.add_argument("--allow-baseline", action="store_true")
        a.add_argument("--approve-governance", action="store_true")
        a.add_argument("--ast-grep", default="ast-grep")
        a.add_argument("--ast-grep-batch", action="store_true")
        a.add_argument("--ast-grep-mode", choices=("auto", "unit", "batch"), default="auto")

    a = gov("verify", "Check exact committed artifacts and deterministic rules")
    a.add_argument("--ci", action="store_true")
    a.add_argument("--base")
    a.add_argument("--bootstrap", action="store_true")
    a.add_argument("--partial-local", action="store_true")
    a.add_argument("--working-tree", action="store_true")
    a.add_argument("--approve-governance", action="store_true")
    a.add_argument("--ast-grep", default="ast-grep")
    a.add_argument("--ast-grep-batch", action="store_true")
    a.add_argument("--ast-grep-mode", choices=("auto", "unit", "batch"), default="auto")
    a.add_argument("--execute-checks", action="store_true")

    # One-command onboarding (v1.0)
    a = sub.add_parser("onboard", help="One-command non-destructive developer onboarding")
    _add_repo_flag(a)
    a.add_argument("--team", help="Path to trusted L1 team policy (saved as local default_team_policy)")
    a.add_argument("--preset", choices=workspace.DIMENSION_CHOICES["preset"], default="P2")
    a.add_argument("--skill-dir", choices=("auto", "agents", "opencode"), default="auto")
    a.add_argument("--install-commands", action="store_true")
    a.add_argument("--no-skill", action="store_true")
    a.add_argument("--opencode", default="opencode")

    # Skills management (v1.0)
    sk = sub.add_parser("skill", help="Manage native Markdown repository skills (.agents/skills/<id>/)")
    _add_repo_flag(sk)
    sksp = sk.add_subparsers(dest="action", required=True)
    b = sksp.add_parser("list")
    _add_repo_flag(b)
    b.add_argument("--team")
    b = sksp.add_parser("show")
    _add_repo_flag(b)
    b.add_argument("skill_id")
    b.add_argument("--format", choices=("json", "markdown"), default="markdown")
    b = sksp.add_parser("validate")
    _add_repo_flag(b)
    b.add_argument("skill_id", nargs="?")
    b.add_argument("--team")
    b = sksp.add_parser("new")
    _add_repo_flag(b)
    b.add_argument("skill_id")
    b.add_argument("--description", required=True)
    b.add_argument("--when-to-use")
    b.add_argument("--when-not-to-use")
    b.add_argument("--apply", action="store_true")

    # Backwards-compatible v0.1.0 local alias
    a = sub.add_parser("local", help="Manage private local profiles (legacy alias for workspace)")
    _add_repo_flag(a)
    sp = a.add_subparsers(dest="action", required=True)
    b = sp.add_parser("setup")
    _add_repo_flag(b)
    b.add_argument("--profile", choices=tuple(local.PROFILES), default="P2")
    b.add_argument("--model")
    b.add_argument("--context", type=int, default=262144)
    b.add_argument("--output", type=int, default=16384)
    b.add_argument("--declare-limits", action="store_true")
    b = sp.add_parser("profile")
    _add_repo_flag(b)
    b.add_argument("profile", choices=tuple(local.PROFILES))
    b = sp.add_parser("doctor")
    _add_repo_flag(b)
    b.add_argument("--opencode", default="opencode")
    b = sp.add_parser("run")
    _add_repo_flag(b)
    b.add_argument("--opencode", default="opencode")
    b.add_argument("--variant", choices=["v1", "v2"], default="v2")
    b.add_argument("args", nargs=argparse.REMAINDER)

    # Workspace (v0.2+)
    ws = sub.add_parser("workspace", help="Manage L3 private workspace preferences and tooling")
    _add_repo_flag(ws)
    wsp = ws.add_subparsers(dest="action", required=True)
    b = wsp.add_parser("setup")
    _add_repo_flag(b)
    b.add_argument("--preset", choices=workspace.DIMENSION_CHOICES["preset"])
    b.add_argument("--autonomy", choices=workspace.DIMENSION_CHOICES["autonomy"])
    b.add_argument("--persistence", choices=workspace.DIMENSION_CHOICES["persistence"])
    b.add_argument("--orchestration", choices=workspace.DIMENSION_CHOICES["orchestration"])
    b.add_argument("--max-agents", type=int)
    b.add_argument("--workflow-mode", choices=workspace.DIMENSION_CHOICES["workflow_mode"])
    b.add_argument("--default-workflow")
    b.add_argument("--extend", action="append")
    b.add_argument("--model")
    b.add_argument("--standalone", action="store_true")
    b.add_argument("--install-skill", action="store_true")
    b.add_argument("--uninstall-skill", action="store_true")
    b.add_argument("--skill-dir", choices=("auto", "agents", "opencode"), default="auto")
    b.add_argument("--install-commands", action="store_true")
    b.add_argument("--uninstall-commands", action="store_true")
    b.add_argument("--force", action="store_true")

    b = wsp.add_parser("preset")
    _add_repo_flag(b)
    b.add_argument("preset", choices=workspace.DIMENSION_CHOICES["preset"])

    bc = wsp.add_parser("config")
    _add_repo_flag(bc)
    bcsp = bc.add_subparsers(dest="config_action", required=True)
    b = bcsp.add_parser("show")
    _add_repo_flag(b)
    b.add_argument("--effective", action="store_true")
    b.add_argument("--global", dest="is_global", action="store_true")
    b = bcsp.add_parser("set")
    _add_repo_flag(b)
    b.add_argument("key")
    b.add_argument("value")
    b.add_argument("--global", dest="is_global", action="store_true")

    b = wsp.add_parser("migrate")
    _add_repo_flag(b)
    b.add_argument("--apply", action="store_true")

    b = wsp.add_parser("doctor")
    _add_repo_flag(b)
    b.add_argument("--opencode", default="opencode")
    b.add_argument("--team")

    b = wsp.add_parser("backup")
    _add_repo_flag(b)
    b.add_argument("--output", required=True)

    b = wsp.add_parser("start")
    _add_repo_flag(b)
    b.add_argument("--free", action="store_true")
    b.add_argument("--workflow")
    b.add_argument("--extend", action="append")
    b.add_argument("--autonomy", choices=workspace.DIMENSION_CHOICES["autonomy"])
    b.add_argument("--task")
    b.add_argument("--standalone", action="store_true")
    b.add_argument("--opencode", default="opencode")
    b.add_argument("--variant", choices=["v1", "v2"], default="v2")
    b.add_argument("args", nargs=argparse.REMAINDER)

    # Workflows (v0.2+)
    wf = sub.add_parser("workflow", help="Inspect, suggest and compose workflows")
    _add_repo_flag(wf)
    wfsp = wf.add_subparsers(dest="action", required=True)
    b = wfsp.add_parser("list")
    _add_repo_flag(b)
    b.add_argument("--kind", choices=("domain", "extension", "all"), default="all")
    b = wfsp.add_parser("catalog")
    _add_repo_flag(b)
    b.add_argument("--format", choices=("json", "markdown"), default="json")
    b = wfsp.add_parser("show")
    _add_repo_flag(b)
    b.add_argument("id")
    b.add_argument("--extend", action="append")
    b = wfsp.add_parser("suggest")
    _add_repo_flag(b)
    b.add_argument("text")
    b.add_argument("--format", choices=("json", "markdown"), default="json")
    b = wfsp.add_parser("create")
    _add_repo_flag(b)
    b.add_argument("id")
    b.add_argument("--from", dest="from_file", required=True)

    # Tasks, missions, board, worktrees (v0.3 & v0.5)
    tk = sub.add_parser("task", help="Manage persistent tasks, checkpoints, missions, board and worktrees")
    _add_repo_flag(tk)
    tksp = tk.add_subparsers(dest="action", required=True)
    b = tksp.add_parser("new")
    _add_repo_flag(b)
    b.add_argument("title")
    b.add_argument("--objective")
    b.add_argument("--workflow")
    b.add_argument("--extend", action="append")
    b.add_argument("--depends-on", action="append")

    b = tksp.add_parser("list")
    _add_repo_flag(b)
    b.add_argument("--status", default="all")

    b = tksp.add_parser("use")
    _add_repo_flag(b)
    b.add_argument("task_id")

    b = tksp.add_parser("status")
    _add_repo_flag(b)
    b.add_argument("--task")
    b.add_argument("--format", choices=("json", "markdown"), default="json")

    b = tksp.add_parser("transition")
    _add_repo_flag(b)
    b.add_argument("status")
    b.add_argument("--task")
    b.add_argument("--expected-revision", type=int, required=True)
    b.add_argument("--reason")
    b.add_argument("--force-deps", action="store_true")

    b = tksp.add_parser("step")
    _add_repo_flag(b)
    b.add_argument("node_id")
    b.add_argument("--task")
    b.add_argument("--expected-revision", type=int, required=True)
    grp = b.add_mutually_exclusive_group()
    grp.add_argument("--done", action="store_true")
    grp.add_argument("--skip", action="store_true")

    b = tksp.add_parser("depend")
    _add_repo_flag(b)
    b.add_argument("task_id")
    b.add_argument("--on", required=True)

    tc = tksp.add_parser("config")
    _add_repo_flag(tc)
    tcsp = tc.add_subparsers(dest="task_config_action", required=True)
    b = tcsp.add_parser("set")
    _add_repo_flag(b)
    b.add_argument("key")
    b.add_argument("value")
    b.add_argument("--task")
    b.add_argument("--expected-revision", type=int, required=True)

    b = tksp.add_parser("switch-workflow")
    _add_repo_flag(b)
    b.add_argument("domain_id")
    b.add_argument("--task")
    b.add_argument("--expected-revision", type=int, required=True)

    for nm in ("extend", "unextend"):
        b = tksp.add_parser(nm)
        _add_repo_flag(b)
        b.add_argument("ext_id")
        b.add_argument("--task")
        b.add_argument("--expected-revision", type=int, required=True)

    b = tksp.add_parser("checkpoint")
    _add_repo_flag(b)
    b.add_argument("summary")
    b.add_argument("--task")
    b.add_argument("--expected-revision", type=int, required=True)
    b.add_argument("--next", action="append")
    b.add_argument("--blocker", action="append")

    b = tksp.add_parser("resume")
    _add_repo_flag(b)
    b.add_argument("task_id")
    b.add_argument("--format", choices=("json", "markdown"), default="json")

    ms = tksp.add_parser("mission")
    _add_repo_flag(ms)
    mssp = ms.add_subparsers(dest="mission_action", required=True)
    b = mssp.add_parser("create")
    _add_repo_flag(b)
    b.add_argument("--task")
    b.add_argument("--role", required=True)
    b.add_argument("--objective", required=True)
    b.add_argument("--read-scope", action="append")
    b.add_argument("--write-scope", action="append")
    b.add_argument("--depends-on", action="append")
    b.add_argument("--acceptance", action="append")
    b.add_argument("--output-contract")

    b = mssp.add_parser("list")
    _add_repo_flag(b)
    b.add_argument("--task")
    b.add_argument("--format", choices=("json", "markdown"), default="json")

    b = mssp.add_parser("assign")
    _add_repo_flag(b)
    b.add_argument("mission_id")
    b.add_argument("--task")
    b.add_argument("--expected-revision", type=int, required=True)
    b.add_argument("--assigned-to", required=True)
    b.add_argument("--session-id")

    b = mssp.add_parser("start")
    _add_repo_flag(b)
    b.add_argument("mission_id")
    b.add_argument("--task")
    b.add_argument("--expected-revision", type=int, required=True)

    b = mssp.add_parser("report")
    _add_repo_flag(b)
    b.add_argument("mission_id")
    b.add_argument("--task")
    b.add_argument("--expected-revision", type=int, required=True)
    b.add_argument("--summary", required=True)
    b.add_argument("--evidence", action="append")

    b = mssp.add_parser("review")
    _add_repo_flag(b)
    b.add_argument("mission_id")
    b.add_argument("--task")
    b.add_argument("--expected-revision", type=int, required=True)
    grp = b.add_mutually_exclusive_group(required=True)
    grp.add_argument("--accept", action="store_true")
    grp.add_argument("--reject", action="store_true")
    b.add_argument("--reason")

    b = mssp.add_parser("integrate")
    _add_repo_flag(b)
    b.add_argument("mission_id")
    b.add_argument("--task")
    b.add_argument("--expected-revision", type=int, required=True)
    b.add_argument("--sha")

    b = mssp.add_parser("abandon")
    _add_repo_flag(b)
    b.add_argument("mission_id")
    b.add_argument("--task")
    b.add_argument("--expected-revision", type=int, required=True)
    b.add_argument("--reason")

    b = mssp.add_parser("conflicts")
    _add_repo_flag(b)
    b.add_argument("--task")

    b = mssp.add_parser("brief")
    _add_repo_flag(b)
    b.add_argument("mission_id")
    b.add_argument("--task")
    b.add_argument("--format", choices=("json", "markdown"), default="json")

    bd = tksp.add_parser("board")
    _add_repo_flag(bd)
    bdsp = bd.add_subparsers(dest="board_action", required=True)
    b = bdsp.add_parser("post")
    _add_repo_flag(b)
    b.add_argument("--task")
    b.add_argument("--role", required=True)
    b.add_argument("--kind", required=True, choices=sorted(tasks.BOARD_KINDS))
    b.add_argument("--topic", required=True)
    b.add_argument("--mission")
    b.add_argument("--evidence", action="append")
    b.add_argument("content")

    b = bdsp.add_parser("read")
    _add_repo_flag(b)
    b.add_argument("--task")
    b.add_argument("--role")
    b.add_argument("--kind")
    b.add_argument("--topic")
    b.add_argument("--format", choices=("json", "markdown"), default="json")

    wt = tksp.add_parser("worktree")
    _add_repo_flag(wt)
    wtsp = wt.add_subparsers(dest="worktree_action", required=True)
    b = wtsp.add_parser("add")
    _add_repo_flag(b)
    b.add_argument("slot")
    b.add_argument("--task")
    b.add_argument("--mission")

    b = wtsp.add_parser("list")
    _add_repo_flag(b)
    b.add_argument("--task")

    b = wtsp.add_parser("clean")
    _add_repo_flag(b)
    b.add_argument("slot")
    b.add_argument("--task")
    b.add_argument("--target-branch")
    b.add_argument("--force", action="store_true")

    # Memory (v0.4)
    mm = sub.add_parser("memory", help="Manage M2/M3 typed memories with freshness verification")
    _add_repo_flag(mm)
    mmsp = mm.add_subparsers(dest="action", required=True)
    b = mmsp.add_parser("add")
    _add_repo_flag(b)
    b.add_argument("--scope", choices=("task", "project", "global"), required=True)
    b.add_argument("--kind", required=True)
    b.add_argument("--task")
    b.add_argument("--expected-revision", type=int)
    b.add_argument("--source")
    b.add_argument("--tag", action="append")
    b.add_argument("--invalidate-on", action="append")
    b.add_argument("--status", choices=sorted(memory.MEMORY_STATUS))
    b.add_argument("content")

    b = mmsp.add_parser("list")
    _add_repo_flag(b)
    b.add_argument("--scope", choices=("task", "project", "global"), required=True)
    b.add_argument("--task")
    b.add_argument("--format", choices=("json", "markdown"), default="json")

    b = mmsp.add_parser("search")
    _add_repo_flag(b)
    b.add_argument("query")
    b.add_argument("--scope", choices=("all", "task", "project", "global"), default="all")
    b.add_argument("--task")
    b.add_argument("--include-stale", action="store_true")
    b.add_argument("--include-candidates", action="store_true")
    b.add_argument("--limit", type=int, default=20)

    b = mmsp.add_parser("check")
    _add_repo_flag(b)
    b.add_argument("--scope", choices=("all", "task", "project", "global"), default="all")
    b.add_argument("--task")

    b = mmsp.add_parser("revalidate")
    _add_repo_flag(b)
    b.add_argument("mem_id")
    b.add_argument("--scope", choices=("task", "project"), required=True)
    b.add_argument("--expected-revision", type=int, required=True)
    b.add_argument("--task")

    b = mmsp.add_parser("forget")
    _add_repo_flag(b)
    b.add_argument("mem_id")
    b.add_argument("--scope", choices=("task", "project", "global"), required=True)
    b.add_argument("--expected-revision", type=int, required=True)
    b.add_argument("--task")

    # Context Provider (v0.4)
    cx = sub.add_parser("context", help="Unified bounded Context Provider (DATA ONLY)")
    _add_repo_flag(cx)
    cxsp = cx.add_subparsers(dest="action", required=True)
    b = cxsp.add_parser("show")
    _add_repo_flag(b)
    b.add_argument("--task")
    b.add_argument("--max-bytes", type=int, default=context.DEFAULT_MAX_BYTES)
    b.add_argument("--cursor")
    b.add_argument("--format", choices=("json", "markdown"), default="json")

    b = cxsp.add_parser("brief")
    _add_repo_flag(b)
    b.add_argument("--task")
    b.add_argument("--query")
    b.add_argument("--max-bytes", type=int, default=context.DEFAULT_MAX_BYTES)
    b.add_argument("--cursor")
    b.add_argument("--format", choices=("json", "markdown"), default="json")

    b = cxsp.add_parser("workflow")
    _add_repo_flag(b)
    b.add_argument("--task")
    b.add_argument("--format", choices=("json", "markdown"), default="json")

    b = cxsp.add_parser("decisions")
    _add_repo_flag(b)
    b.add_argument("--task")
    b.add_argument("--max-bytes", type=int, default=context.DEFAULT_MAX_BYTES)
    b.add_argument("--cursor")
    b.add_argument("--format", choices=("json", "markdown"), default="json")

    b = cxsp.add_parser("missions")
    _add_repo_flag(b)
    b.add_argument("--task")
    b.add_argument("--mission")
    b.add_argument("--max-bytes", type=int, default=context.DEFAULT_MAX_BYTES)
    b.add_argument("--cursor")
    b.add_argument("--format", choices=("json", "markdown"), default="json")

    b = cxsp.add_parser("memory")
    _add_repo_flag(b)
    b.add_argument("--query", required=True)
    b.add_argument("--scope", choices=("all", "task", "project", "global"), default="all")
    b.add_argument("--task")
    b.add_argument("--include-stale", action="store_true")
    b.add_argument("--include-candidates", action="store_true")
    b.add_argument("--max-bytes", type=int, default=context.DEFAULT_MAX_BYTES)
    b.add_argument("--cursor")
    b.add_argument("--format", choices=("json", "markdown"), default="json")

    b = cxsp.add_parser("knowledge")
    _add_repo_flag(b)
    b.add_argument("--query", required=True)
    b.add_argument("--include-stale", action="store_true")
    b.add_argument("--max-bytes", type=int, default=context.DEFAULT_MAX_BYTES)
    b.add_argument("--cursor")
    b.add_argument("--format", choices=("json", "markdown"), default="json")

    # Knowledge M5 (v0.6)
    kn = sub.add_parser("knowledge", help="Manage collective M5 knowledge and promotion proposals")
    _add_repo_flag(kn)
    knsp = kn.add_subparsers(dest="action", required=True)
    b = knsp.add_parser("list")
    _add_repo_flag(b)
    b.add_argument("--format", choices=("json", "markdown"), default="json")

    b = knsp.add_parser("check")
    _add_repo_flag(b)

    b = knsp.add_parser("propose")
    _add_repo_flag(b)
    b.add_argument("--from", dest="source_ref", required=True)
    b.add_argument("--id", dest="target_id")
    b.add_argument("--scope", choices=("task", "project", "global"), default="project")
    b.add_argument("--task")
    b.add_argument("--title")
    b.add_argument("--invalidate-on", action="append")

    kp = knsp.add_parser("proposal")
    _add_repo_flag(kp)
    kpsp = kp.add_subparsers(dest="proposal_action", required=True)
    b = kpsp.add_parser("list")
    _add_repo_flag(b)
    b = kpsp.add_parser("show")
    _add_repo_flag(b)
    b.add_argument("kp_id")
    b = kpsp.add_parser("check")
    _add_repo_flag(b)
    b.add_argument("kp_id")
    b.add_argument("--confirm-on-head", action="store_true")
    b = kpsp.add_parser("edit")
    _add_repo_flag(b)
    b.add_argument("kp_id")
    b.add_argument("--expected-revision", type=int, required=True)
    b.add_argument("--title")
    b.add_argument("--content")
    b.add_argument("--evidence", action="append")
    b.add_argument("--invalidate-on", action="append")

    b = knsp.add_parser("publish")
    _add_repo_flag(b)
    b.add_argument("kp_id")
    b.add_argument("--expected-revision", type=int, required=True)
    b.add_argument("--team")
    b.add_argument("--apply", action="store_true")

    a = sub.add_parser("benchmark", help="Summarize measured benchmark CSV")
    a.add_argument("csv")
    return p


def main(argv=None) -> int:
    args = parser().parse_args(argv)
    try:
        if args.command == "benchmark":
            cmd_benchmark(args.csv)
            return 0
        if args.command == "local":
            root = _repo(args)
            if args.action == "setup":
                print(local.setup(root, args.profile, args.model, args.context, args.output, args.declare_limits))
            elif args.action == "profile":
                _, s = local.load(root)
                print(local.setup(root, args.profile, s.get("model")))
            elif args.action == "doctor":
                out(local.doctor(root, args.opencode))
            elif args.action == "run":
                return local.launch(root, args.opencode, args.args[1:] if args.args[:1] == ["--"] else args.args, args.variant)
            return 0
        if args.command == "workspace":
            return cmd_workspace(args)
        if args.command == "onboard":
            return cmd_onboard(args)
        if args.command == "skill":
            return cmd_skill(args)
        if args.command == "workflow":
            return cmd_workflow(args)
        if args.command == "task":
            return cmd_task(args)
        if args.command == "memory":
            return cmd_memory(args)
        if args.command == "context":
            return cmd_context(args)
        if args.command == "knowledge":
            return cmd_knowledge(args)

        root = _repo(args)
        if args.command == "verify" and args.working_tree:
            if args.ci:
                raise Error("--working-tree is forbidden with --ci")
            team = get_team(args, allow_local_default=True, root=root, check_lock_digest=True)
            return cmd_verify_working_tree(args, root, team)
        with Snapshot(root, args.ref) as snap:
            allow_local_default = not getattr(args, "ci", False)
            check_lock = args.command == "verify"
            team = get_team(args, allow_local_default=allow_local_default, root=root, check_lock_digest=check_lock)
            if args.command == "scan":
                cmd_scan(args, snap, team)
            elif args.command == "draft":
                cmd_draft(args, snap, team)
            elif args.command in ("init", "refresh"):
                with Snapshot(root, "HEAD") as head_snap:
                    if snap.sha != head_snap.sha:
                        raise Error("Writing against non-HEAD is forbidden")
                cmd_init_refresh(args, snap, team)
            elif args.command == "verify":
                return cmd_verify(args, snap, team)
        return 0
    except ConflictError as e:
        out(e.to_dict())
        print(f"aigov: {e}", file=sys.stderr)
        return e.exit_code
    except (Error, OSError, UnicodeError, ValueError, KeyError, TypeError) as e:
        print(f"aigov: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
