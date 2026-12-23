from __future__ import annotations
import json, os, shutil, subprocess, tempfile
from pathlib import Path
from .analyzer import QUALIFIED_OPENCODE_VERSIONS, detect_opencode_capabilities
from .common import Error, deep_merge, digest, parse, run, write_atomic, xdg_config_home
from .compiler import LOCK
from .policy import load_team
from .repository import Snapshot, repo_identity, repo_root
from .storage import SQLiteManager, check_sqlite_version, detect_filesystem, resolve_data_root
from .tasks import get_task
from .workspace import (
    PRESETS,
    clone_config_dir,
    clone_data_dir,
    get_installed_skill_status,
    install_global_commands,
    install_global_skill,
    legacy_v1_dir,
    load_user_config,
    load_workspace_config,
    render_workspace_md,
    resolve_preferences,
    save_user_config,
    setup_workspace,
)

PROFILES = {
    "P1": {"description": "Manual / free (quick tasks)", **PRESETS["P1"]},
    "P2": {"description": "Collaborative / adaptive", **PRESETS["P2"]},
    "P3": {"description": "Collaborative / long-running", **PRESETS["P3"]},
    "P4": {"description": "Delegated / native subagents", **PRESETS["P4"]},
    "P5": {"description": "Delegated / multi-task", **PRESETS["P5"]},
}


def location(root) -> Path:
    """Return private clone config directory (outside repository)."""
    return clone_config_dir(root)


def setup(root, profile: str = "P2", model: str | None = None, context: int = 262144, output: int = 16384, declare_limits: bool = False) -> Path:
    """Backwards-compatible v0.1.0 setup facade (ignores compaction/limit injection)."""
    if profile not in PROFILES:
        raise Error(f"Invalid profile: {profile}")
    if model is not None and "/" not in model:
        raise Error("Model must be provider/model")
    d, _ = setup_workspace(root, preset=profile, model=model)
    return d


def load(root) -> tuple[Path, dict]:
    """Backwards-compatible load returning (clone_config_dir, workspace_settings)."""
    d = clone_config_dir(root)
    if (d / "workspace.json").is_file():
        return d, load_workspace_config(root)
    old = legacy_v1_dir(root)
    if (old / "profile.json").is_file():
        raise Error("Legacy v0.1.0 profile detected; run 'aigov workspace migrate --apply' first")
    raise Error("Run 'aigov workspace setup' first")


def runtime_config(
    d: Path,
    settings: dict,
    variant: str = "v2",
    handoff_path: Path | None = None,
    workspace_md_override: Path | None = None,
) -> dict:
    """Build strictly minimal, additive OpenCode runtime config.

    Never emits 'compaction' and never implicitly overrides 'share'.
    """
    instructions = []
    ws_md = Path(workspace_md_override) if workspace_md_override is not None else (Path(d) / "workspace.md")
    for candidate in (ws_md, Path(d) / "custom.md"):
        if candidate.is_file():
            instructions.append(str(candidate))
    if handoff_path is not None and Path(handoff_path).is_file():
        instructions.append(str(handoff_path))
    result: dict = {}
    if instructions:
        result["instructions"] = instructions
    if settings.get("model"):
        result["model"] = settings["model"]
    return result


def build_merged_env(base_env: dict, runtime_cfg: dict) -> dict:
    env = dict(base_env)
    existing_raw = env.get("OPENCODE_CONFIG_CONTENT")
    if existing_raw:
        existing = parse(existing_raw, "OPENCODE_CONFIG_CONTENT")
        if not isinstance(existing, dict):
            raise Error("Existing OPENCODE_CONFIG_CONTENT must be a JSON object")
        merged = deep_merge(existing, runtime_cfg, concat_lists=True)
    else:
        merged = runtime_cfg
    if merged:
        env["OPENCODE_CONFIG_CONTENT"] = json.dumps(merged, ensure_ascii=False)
    return env


def _probe_opencode_share_disabled(binary: str, root: Path) -> bool | None:
    """Inspect resolved OpenCode config via 'debug config --standalone' (read-only) for share='disabled'."""
    try:
        res = run([binary, "debug", "config", "--standalone"], cwd=root, check=False, timeout=12)
    except Error:
        return None
    if res.returncode != 0 or not res.stdout.strip():
        return None
    try:
        sources = parse(res.stdout, "opencode debug config")
    except Error:
        return None
    if not isinstance(sources, list):
        return None
    effective_share = None
    for src in sources:
        if isinstance(src, dict):
            info = src.get("info")
            if isinstance(info, dict) and "share" in info:
                effective_share = info["share"]
    if effective_share is None:
        return False
    return str(effective_share).lower() == "disabled"


def doctor(root, binary: str = "opencode", team_policy: dict | None = None) -> dict:
    ident = repo_identity(root)
    user_cfg = load_user_config()
    d = clone_config_dir(root)
    ws_present = (d / "workspace.json").is_file()
    eff = resolve_preferences(root)
    warnings: list[str] = []
    blocking_alerts: list[str] = []

    old_dir = legacy_v1_dir(root)
    legacy_pending = (old_dir / "profile.json").is_file() and not (old_dir / "migrated-to.json").is_file()
    if legacy_pending:
        warnings.append(f"Legacy v0.1.0 profile found at {old_dir}; run 'aigov workspace migrate --apply'")

    # Check @aigov-workspace global skill installation & version freshness.
    skill_status = get_installed_skill_status()
    if not skill_status["installed"]:
        warnings.append("Global @aigov-workspace skill not installed; run 'aigov workspace setup --install-skill' (or 'aigov onboard')")
    elif not skill_status["up_to_date"]:
        warnings.append(
            f"Global @aigov-workspace skill is outdated (installed={skill_status['version']}, current={skill_status['current_version']}); "
            "re-run 'aigov workspace setup --install-skill'"
        )

    # Check default_team_policy coherence against repo governance.lock.json.
    default_tp_path = user_cfg.get("default_team_policy")
    team_policy_coherence: dict = {"default_team_policy": default_tp_path, "status": "not_configured"}
    if default_tp_path:
        try:
            loaded_tp = load_team(default_tp_path)
            team_policy_coherence["version"] = loaded_tp["version"]
            team_policy_coherence["digest"] = digest(loaded_tp)
            team_policy_coherence["status"] = "ok"
            if team_policy is None:
                team_policy = loaded_tp
            with Snapshot(ident.root, "HEAD") as snap:
                if LOCK in snap.entries:
                    lock_obj = snap.json(LOCK)
                    if lock_obj.get("team_digest") and lock_obj["team_digest"] != digest(loaded_tp):
                        team_policy_coherence["status"] = "digest_mismatch"
                        warnings.append(
                            f"default_team_policy ({default_tp_path}) digest differs from repo governance.lock.json; "
                            "update L1 policy or run 'aigov refresh'"
                        )
        except Error as e:
            team_policy_coherence["status"] = "error"
            team_policy_coherence["error"] = str(e)
            warnings.append(f"default_team_policy invalid: {e}")

    # Audit non-Git OpenCode config surfaces (informational only).
    for base in [
        xdg_config_home() / "opencode",
        Path.home() / ".agents",
        Path.home() / ".claude",
        Path("/etc/opencode"),
    ]:
        if (base / "AGENTS.md").exists():
            warnings.append(f"Review global/system instructions (outside Git governance): {base / 'AGENTS.md'}")
        if (base / "opencode.json").exists() or (base / "opencode.jsonc").exists():
            warnings.append(f"Review global/system OpenCode config (outside Git governance): {base}")
        if (base / "skills").exists():
            warnings.append(f"Review global/system skills for duplicate IDs: {base / 'skills'}")

    # SQLite & local filesystem qualification check + DB quick_check.
    sqlite_info = check_sqlite_version()
    if sqlite_info.get("wal_warning"):
        warnings.append(sqlite_info["wal_warning"])
    db_health = None
    try:
        data_root = resolve_data_root(user_cfg=user_cfg, repo_root=ident.root)
        fs_info = detect_filesystem(data_root)
        data_dir_path = clone_data_dir(root, user_cfg=user_cfg)
        data_dir_str = str(data_dir_path)
        db_file = data_dir_path / "state.db"
        if db_file.is_file():
            db_health = SQLiteManager(db_file, user_cfg=user_cfg, repo_root=ident.root).quick_check()
            if not db_health["ok"]:
                blocking_alerts.append(f"SQLite integrity quick_check failed: {db_health['result']}")
    except Error as e:
        fs_info = {"is_network": True, "error": str(e)}
        data_dir_str = None
        blocking_alerts.append(str(e))

    # OpenCode binary detection.
    oc_info = None
    share_disabled_enforced = None
    if shutil.which(binary) or Path(binary).is_file():
        try:
            oc_info = detect_opencode_capabilities(binary)
            oc_info["qualified_for_ai_analyzer"] = oc_info["version"] in QUALIFIED_OPENCODE_VERSIONS
            if oc_info.get("variant") == "v2":
                share_disabled_enforced = _probe_opencode_share_disabled(binary, ident.root)
                oc_info["share_disabled_enforced"] = share_disabled_enforced
        except Error as e:
            warnings.append(f"OpenCode probe failed: {e}")
    else:
        warnings.append(f"OpenCode binary '{binary}' not found on PATH (governance/CLI mode still works)")

    if team_policy and team_policy.get("require_share_disabled") is True:
        if share_disabled_enforced is True:
            warnings.append(
                "L1 requires share='disabled' (confirmed in resolved OpenCode config). "
                "Still run Gate 0 G0-05 before enabling 'aigov scan --model'."
            )
        else:
            blocking_alerts.append(
                "L1 policy requires share='disabled', which is NOT confirmed in resolved OpenCode config. "
                "Configure share='disabled' in enterprise OpenCode config and run Gate 0 G0-05."
            )

    for deg in eff.get("degraded_features", []):
        warnings.append(deg)

    return {
        "identity": {
            "clone_id": ident.clone_id,
            "workspace_id": ident.workspace_id,
            "project_id": ident.project_id,
            "normalized_origin": ident.normalized_origin,
        },
        "directory": str(d),
        "workspace_initialized": ws_present,
        "workspace_skill": skill_status,
        "team_policy": team_policy_coherence,
        "data_dir": data_dir_str,
        "db_health": db_health,
        "user_config": {
            "share_m3_across_clones": user_cfg.get("share_m3_across_clones", False),
            "env_task_id_qualified": user_cfg.get("env_task_id_qualified", False),
            "local_data_dir": user_cfg.get("local_data_dir"),
            "default_team_policy": default_tp_path,
        },
        "effective_preferences": eff,
        "legacy_v1_migration_pending": legacy_pending,
        "sqlite": sqlite_info,
        "filesystem": fs_info,
        "opencode": oc_info,
        "blocking_alerts": blocking_alerts,
        "warnings": warnings,
        "note": (
            "Git/CI governance protects versioned files only; local (~/.config/opencode/) and "
            "system (/etc/opencode/) configs are audited here for awareness."
        ),
    }


def onboard(
    root,
    team_policy: str | None = None,
    preset: str = "P2",
    install_skill: bool = True,
    skill_target: str = "auto",
    install_commands: bool = False,
    opencode_bin: str = "opencode",
) -> dict:
    """One-command non-destructive developer onboarding for an enterprise team."""
    loaded_tp = None
    tp_saved = None
    if team_policy:
        tp_path = Path(team_policy).expanduser().resolve()
        loaded_tp = load_team(tp_path)
        ucfg = load_user_config()
        ucfg["default_team_policy"] = str(tp_path)
        save_user_config(ucfg)
        tp_saved = str(tp_path)

    ws_dir, eff = setup_workspace(root, preset=preset)
    skill_path = str(install_global_skill(target=skill_target)) if install_skill else None
    cmd_paths = [str(p) for p in install_global_commands()] if install_commands else []
    diag = doctor(root, binary=opencode_bin, team_policy=loaded_tp)
    return {
        "status": "ready" if not diag["blocking_alerts"] else "attention_required",
        "workspace_dir": str(ws_dir),
        "preset": preset,
        "default_team_policy": tp_saved,
        "skill_installed": skill_path,
        "commands_installed": cmd_paths,
        "effective_preferences": eff,
        "doctor": diag,
    }


def launch(
    root,
    binary: str,
    args: list[str],
    variant: str = "v2",
    standalone: bool = False,
    task_id: str | None = None,
    session_overrides: dict | None = None,
) -> int:
    d, settings = load(root)
    handoff = None
    task_overrides = None
    if task_id:
        user_cfg = load_user_config()
        ddir = clone_data_dir(root, user_cfg=user_cfg)
        cand = ddir / "tasks" / task_id / "handoff.md"
        if cand.is_file():
            handoff = cand
        db_file = ddir / "state.db"
        if db_file.is_file():
            try:
                db = SQLiteManager(db_file, user_cfg=user_cfg, repo_root=repo_root(root))
                t = get_task(db, task_id)
                task_overrides = t.get("overrides") or None
            except Error:
                task_overrides = None
    cmd = [binary]
    if standalone or settings.get("standalone"):
        cmd.append("--standalone")
    cmd.extend(args)

    def _exec(ws_override: Path | None) -> int:
        conf = runtime_config(d, settings, variant=variant, handoff_path=handoff, workspace_md_override=ws_override)
        env = build_merged_env(os.environ, conf)
        if task_id:
            env["AIGOV_TASK_ID"] = task_id
        print(f"Launching {binary} in {repo_root(root)} (additive L3 wrapper; no compaction/share override).", flush=True)
        try:
            return subprocess.call(cmd, cwd=repo_root(root), env=env)
        except OSError as e:
            raise Error(f"Cannot launch OpenCode: {e}") from e

    if session_overrides or task_overrides:
        eff = resolve_preferences(root, task_overrides=task_overrides, session_overrides=session_overrides)
        with tempfile.TemporaryDirectory(prefix="aigov-sess-") as td:
            tmp_ws = Path(td) / "workspace.md"
            write_atomic(tmp_ws, render_workspace_md(eff), mode=0o600)
            return _exec(tmp_ws)
    return _exec(None)
