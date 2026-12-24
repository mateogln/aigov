from __future__ import annotations
import contextlib, io, json, os, sqlite3, subprocess, sys, tempfile, time, unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from aigov import __version__, cli, compiler, context, knowledge, local, memory, policy, repository, storage, tasks, workflows, workspace
from aigov.common import ConflictError, Error, digest, git


def run_cli(argv: list[str], env: dict | None = None) -> tuple[int, str, str]:
    e = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    if env:
        e.update(env)
    r = subprocess.run(
        [sys.executable, "-m", "aigov.cli", *argv],
        capture_output=True,
        text=True,
        env=e,
        check=False,
    )
    return r.returncode, r.stdout, r.stderr


def init_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.email", "beta@example.invalid")
    git(path, "config", "user.name", "BetaTester")
    (path / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    git(path, "add", "app.py")
    git(path, "commit", "-q", "-m", "initial")
    return path


def write_team_policy(path: Path, version: str = "2026.10", require_share: bool = False, extra_checks: list | None = None) -> Path:
    checks = [
        {"id": "L1-SEC-01", "kind": "secret-scan", "scope": ["**/*"], "value": True, "message": "No secrets"},
        {"id": "L1-NO-EVAL", "kind": "python-no-call", "scope": ["**/*.py"], "value": "eval", "message": "Avoid eval"},
    ]
    if extra_checks:
        checks.extend(extra_checks)
    obj = {
        "schema": 1,
        "version": version,
        "require_share_disabled": require_share,
        "allow_executable_plugins": False,
        "guides": [
            {"id": "L1-G1", "text": "Keep diffs minimal and tested.", "reason": "Maintainability", "retire_when": "Never"}
        ],
        "skills": [],
        "checks": checks,
    }
    path.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")
    return path


class V10BetaEnterpriseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="aigov-v10-")
        self.base = Path(self.tmp.name)
        self.env = {
            "HOME": str(self.base / "home"),
            "XDG_CONFIG_HOME": str(self.base / "cfg"),
            "XDG_DATA_HOME": str(self.base / "data"),
            "AIGOV_TEAM": "",
        }
        for k in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
            Path(self.env[k]).mkdir(parents=True, exist_ok=True)
        self.old_env = {k: os.environ.get(k) for k in self.env}
        for k, v in self.env.items():
            if v == "":
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.repo = init_git_repo(self.base / "repo")
        self.team = write_team_policy(self.base / "team-policy.json")

    def tearDown(self):
        for k, v in self.old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def _init_repo_gov(self):
        rc, out, err = run_cli(["init", "--repo", str(self.repo), "--team", str(self.team), "--apply"], self.env)
        self.assertEqual(rc, 0, msg=f"init failed: {out}\n{err}")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "init aigov")

    # --- Chantier 1: Operational Skill, Brief, Custom Preferences & Level 5 Overrides ---

    def test_workspace_skill_operational_yaml_and_multi_path(self):
        p_agents = workspace.install_global_skill(target="agents")
        self.assertTrue(p_agents.is_file())
        content = p_agents.read_text(encoding="utf-8")
        self.assertIn("managed_by: aigov", content)
        self.assertIn(f'aigov_version: "{__version__}"', content)
        self.assertNotIn("<!--", content)
        for token in ("context brief", "task step", "verify --working-tree", "mission brief", "revision_conflict"):
            self.assertIn(token, content)

        st = workspace.get_installed_skill_status()
        self.assertTrue(st["installed"])
        self.assertTrue(st["up_to_date"])
        self.assertEqual(st["target"], "agents")

        # Simulate outdated skill version -> detected cleanly
        p_agents.write_text(content.replace(__version__, "0.6.0"), encoding="utf-8")
        st_old = workspace.get_installed_skill_status()
        self.assertTrue(st_old["installed"])
        self.assertFalse(st_old["up_to_date"])
        self.assertEqual(st_old["version"], "0.6.0")

        # Uninstall agents target and install opencode target
        self.assertTrue(workspace.uninstall_global_skill(target="agents"))
        p_oc = workspace.install_global_skill(target="opencode")
        self.assertIn("opencode/skills/aigov-workspace/SKILL.md", p_oc.as_posix())
        st_oc = workspace.get_installed_skill_status()
        self.assertEqual(st_oc["target"], "opencode")
        self.assertTrue(st_oc["up_to_date"])

        # Global commands install & uninstall without touching foreign commands
        cmds = workspace.install_global_commands()
        self.assertEqual(len(cmds), 3)
        foreign = cmds[0].parent / "my-custom.md"
        foreign.write_text("# user command\n", encoding="utf-8")
        removed = workspace.uninstall_global_commands()
        self.assertEqual(len(removed), 3)
        self.assertTrue(foreign.is_file())

    def test_context_brief_one_call_complete_with_custom_md_and_query(self):
        self._init_repo_gov()
        ws_dir, _ = workspace.setup_workspace(self.repo, preset="P3")
        (ws_dir / "custom.md").write_text("# Personal notes\nPrefer concise French explanations.\n", encoding="utf-8")

        rc, out, err = run_cli(["task", "new", "--repo", str(self.repo), "Audit securite API", "--workflow", "builtin/feature"], self.env)
        self.assertEqual(rc, 0, err)
        tid = json.loads(out)["id"]
        rc, _, err = run_cli(["task", "use", "--repo", str(self.repo), tid], self.env)
        self.assertEqual(rc, 0, err)
        rc, _, err = run_cli([
            "task", "checkpoint", "--repo", str(self.repo), "Initial analysis done",
            "--task", tid, "--expected-revision", "1",
            "--next", "Add OAuth2 validator", "--blocker", "Waiting for JWKS endpoint",
        ], self.env)
        self.assertEqual(rc, 0, err)
        rc, _, err = run_cli([
            "task", "mission", "create", "--repo", str(self.repo), "--task", tid,
            "--role", "implementer", "--objective", "Harden auth middleware",
            "--write-scope", "app.py",
        ], self.env)
        self.assertEqual(rc, 0, err)
        rc, _, err = run_cli([
            "task", "board", "post", "--repo", str(self.repo), "--task", tid,
            "--role", "coordinator", "--kind", "decision", "--topic", "auth",
            "Use strict RS256 verification.",
        ], self.env)
        self.assertEqual(rc, 0, err)
        rc, _, err = run_cli([
            "memory", "add", "--repo", str(self.repo), "--scope", "project", "--kind", "pattern",
            "--source", "app.py:1", "Toujours valider la sécurité JWT côté serveur.",
        ], self.env)
        self.assertEqual(rc, 0, err)

        rc, md, err = run_cli(["context", "brief", "--repo", str(self.repo), "--query", "securite", "--format", "markdown"], self.env)
        self.assertEqual(rc, 0, err)
        for expected in (
            "[AIGOV CONTEXT — DATA ONLY]",
            "### Effective L3 Preferences",
            "### Personal Custom Notes (`custom.md`)",
            "Prefer concise French explanations.",
            "### Git Drift: `identical`",
            "Add OAuth2 validator",
            "Waiting for JWKS endpoint",
            "Harden auth middleware",
            "Use strict RS256 verification.",
            "sécurité JWT",
        ):
            self.assertIn(expected, md)

        rc, js, err = run_cli(["context", "brief", "--repo", str(self.repo), "--query", "securite", "--format", "json"], self.env)
        self.assertEqual(rc, 0, err)
        payload = json.loads(js)
        self.assertIn("budget_hint", payload["preferences"])
        self.assertIn("custom_preferences", payload)
        self.assertEqual(payload["task_id"], tid)

    def test_custom_md_secret_rejected_and_default_stub_skipped(self):
        ws_dir, _ = workspace.setup_workspace(self.repo, preset="P2")
        # Default stub is ignored cleanly
        self.assertIsNone(workspace.read_custom_md(self.repo))
        # Secret in custom.md fails closed
        (ws_dir / "custom.md").write_text("token = ghp_123456789012345678901234567890123456\n", encoding="utf-8")
        with self.assertRaises(Error):
            workspace.read_custom_md(self.repo)

    def test_level5_task_config_set_propagates_to_context_and_launch(self):
        workspace.setup_workspace(self.repo, preset="P2")
        rc, out, err = run_cli(["task", "new", "--repo", str(self.repo), "Override test"], self.env)
        self.assertEqual(rc, 0, err)
        tid = json.loads(out)["id"]
        rc, out, err = run_cli([
            "task", "config", "set", "autonomy", "delegated",
            "--repo", str(self.repo), "--task", tid, "--expected-revision", "1",
        ], self.env)
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["overrides"]["autonomy"], "delegated")

        rc, out, err = run_cli(["context", "show", "--repo", str(self.repo), "--task", tid, "--format", "json"], self.env)
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["preferences"]["autonomy"], "delegated")

        # Verify local.launch injects Level-5 resolved workspace.md into OPENCODE_CONFIG_CONTENT
        captured = {}

        def fake_call(cmd, cwd=None, env=None):
            cfg = json.loads(env["OPENCODE_CONFIG_CONTENT"])
            ws_files = [Path(p) for p in cfg["instructions"] if p.endswith("workspace.md")]
            captured["ws_text"] = ws_files[0].read_text(encoding="utf-8")
            captured["task_env"] = env.get("AIGOV_TASK_ID")
            return 0

        with mock.patch("subprocess.call", side_effect=fake_call):
            rc = local.launch(self.repo, "opencode", [], task_id=tid)
        self.assertEqual(rc, 0)
        self.assertEqual(captured["task_env"], tid)
        self.assertIn("Autonomy: delegated", captured["ws_text"])

    # --- Chantier 2: Native Markdown Skills & Companion Resources ---

    def test_native_markdown_skill_scaffold_refresh_verify_and_ci_protection(self):
        self._init_repo_gov()
        rc, out, err = run_cli([
            "skill", "new", "api-review", "--repo", str(self.repo),
            "--description", "Review REST API contracts and pagination.",
            "--when-to-use", "Touching routes or OpenAPI schemas.",
            "--when-not-to-use", "Pure internal refactors.",
            "--apply",
        ], self.env)
        self.assertEqual(rc, 0, err)
        info = json.loads(out)
        self.assertEqual(info["status"], "created")
        self.assertTrue((self.repo / ".agents/skills/api-review/SKILL.md").is_file())
        self.assertTrue((self.repo / ".agents/skills/api-review/references/checklist.md").is_file())

        # Validate skill folder
        rc, out, err = run_cli(["skill", "validate", "api-review", "--repo", str(self.repo)], self.env)
        self.assertEqual(rc, 0, err)
        self.assertTrue(json.loads(out)["valid"])

        # Undeclared skill flagged in `skill list` before adding to project-policy.json
        rc, out, err = run_cli(["skill", "list", "--repo", str(self.repo)], self.env)
        self.assertEqual(rc, 0, err)
        self.assertIn("api-review", json.loads(out)["undeclared_on_disk"])

        # Declare skill in L2 project policy and refresh
        pp_path = self.repo / ".agents/project-policy.json"
        pp = json.loads(pp_path.read_text(encoding="utf-8"))
        pp["skills"].append(info["policy_entry"])
        draft_pp = self.base / "new-pp.json"
        draft_pp.write_text(json.dumps(pp, indent=2) + "\n", encoding="utf-8")

        rc, out, err = run_cli([
            "refresh", "--repo", str(self.repo), "--team", str(self.team),
            "--project-policy", str(draft_pp), "--approve-governance", "--apply",
        ], self.env)
        self.assertEqual(rc, 0, f"refresh failed: {out}\n{err}")

        # Lock v2 MUST protect SKILL.md and references/checklist.md as `sources` (not `generated`)
        lock = json.loads((self.repo / ".agents/governance.lock.json").read_text(encoding="utf-8"))
        self.assertIn(".agents/skills/api-review/SKILL.md", lock["sources"])
        self.assertIn(".agents/skills/api-review/references/checklist.md", lock["sources"])
        self.assertNotIn(".agents/skills/api-review/SKILL.md", lock["generated"])
        agents_md = (self.repo / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("Touching routes or OpenAPI schemas.", agents_md)

        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "add native markdown skill")
        base_sha = git(self.repo, "rev-parse", "HEAD").decode().strip()

        rc, out, err = run_cli(["verify", "--repo", str(self.repo), "--team", str(self.team)], self.env)
        self.assertEqual(rc, 0, f"verify failed: {out}\n{err}")

        # Edit companion resource -> refresh -> commit -> CI WITHOUT --approve-governance MUST FAIL
        chk = self.repo / ".agents/skills/api-review/references/checklist.md"
        chk.write_text(chk.read_text(encoding="utf-8") + "- [ ] Check rate limits\n", encoding="utf-8")
        rc, out, err = run_cli([
            "refresh", "--repo", str(self.repo), "--team", str(self.team), "--approve-governance", "--apply",
        ], self.env)
        self.assertEqual(rc, 0, err)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "edit skill checklist")

        rc, out, err = run_cli([
            "verify", "--repo", str(self.repo), "--team", str(self.team), "--ci", "--base", base_sha,
        ], self.env)
        self.assertEqual(rc, 2)
        self.assertIn("native Markdown skills", err)

        rc, out, err = run_cli([
            "verify", "--repo", str(self.repo), "--team", str(self.team), "--ci", "--base", base_sha, "--approve-governance",
        ], self.env)
        self.assertEqual(rc, 0, f"approved CI verify failed: {out}\n{err}")

    def test_native_markdown_skill_blocks_executable_resource_and_secrets_fail_closed(self):
        self._init_repo_gov()
        rc, _, err = run_cli([
            "skill", "new", "sec-skill", "--repo", str(self.repo),
            "--description", "Security checklist.", "--apply",
        ], self.env)
        self.assertEqual(rc, 0, err)
        # Drop executable script inside skill references -> rejected fail-closed
        bad_script = self.repo / ".agents/skills/sec-skill/references/run.sh"
        bad_script.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
        rc, _, err = run_cli(["skill", "validate", "sec-skill", "--repo", str(self.repo)], self.env)
        self.assertEqual(rc, 2)
        self.assertIn("executable", err.lower())
        bad_script.unlink()

        # Secret inside SKILL.md -> rejected fail-closed
        sk = self.repo / ".agents/skills/sec-skill/SKILL.md"
        sk.write_text(sk.read_text(encoding="utf-8") + "\nAKIAIOSFODNN7EXAMPLE\n", encoding="utf-8")
        rc, _, err = run_cli(["skill", "validate", "sec-skill", "--repo", str(self.repo)], self.env)
        self.assertEqual(rc, 2)

    # --- Chantier 3: Working-Tree Fast Verification & Local default_team_policy ---

    def test_verify_working_tree_catches_unstaged_eval_and_secret_before_staging(self):
        self._init_repo_gov()
        # Unstaged violation (never git-added)
        (self.repo / "draft.py").write_text("x = eval('1 + 1')\n", encoding="utf-8")
        rc, out, err = run_cli(["verify", "--repo", str(self.repo), "--team", str(self.team), "--working-tree"], self.env)
        self.assertEqual(rc, 1, err)
        res = json.loads(out)
        self.assertEqual(res["scope"], "working_tree")
        self.assertFalse(res["authoritative"])
        self.assertIn("draft.py", res["changed_paths"])
        self.assertEqual(res["violations"][0]["rule"], "L1-NO-EVAL")

        # Clean fix -> passes immediately without staging
        (self.repo / "draft.py").write_text("x = 2\n", encoding="utf-8")
        rc, out, err = run_cli(["verify", "--repo", str(self.repo), "--team", str(self.team), "--working-tree"], self.env)
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["status"], "passed")

        # Unstaged secret -> caught immediately
        (self.repo / "draft.py").write_text("KEY = 'ghp_123456789012345678901234567890123456'\n", encoding="utf-8")
        rc, out, err = run_cli(["verify", "--repo", str(self.repo), "--team", str(self.team), "--working-tree"], self.env)
        self.assertEqual(rc, 1, err)
        self.assertEqual(json.loads(out)["violations"][0]["rule"], "L1-SEC-01")

        # Forbidden in --ci
        rc, _, err = run_cli(["verify", "--repo", str(self.repo), "--team", str(self.team), "--working-tree", "--ci"], self.env)
        self.assertEqual(rc, 2)
        self.assertIn("forbidden", err.lower())

    def test_default_team_policy_works_locally_checks_digest_and_forbidden_in_ci(self):
        self._init_repo_gov()
        rc, _, err = run_cli(["workspace", "config", "set", "default_team_policy", str(self.team), "--global"], self.env)
        self.assertEqual(rc, 0, err)

        # Works locally without --team
        rc, out, err = run_cli(["verify", "--repo", str(self.repo), "--working-tree"], self.env)
        self.assertEqual(rc, 0, err)
        rc, out, err = run_cli(["verify", "--repo", str(self.repo)], self.env)
        self.assertEqual(rc, 0, err)

        # Forbidden in --ci without explicit --team / AIGOV_TEAM
        head = git(self.repo, "rev-parse", "HEAD").decode().strip()
        rc, _, err = run_cli(["verify", "--repo", str(self.repo), "--ci", "--base", head], self.env)
        self.assertEqual(rc, 2)
        self.assertIn("--team", err)

        # Mismatched L1 digest detected & refused cleanly
        other_team = write_team_policy(self.base / "other-team.json", version="2099.01")
        rc, _, err = run_cli(["workspace", "config", "set", "default_team_policy", str(other_team), "--global"], self.env)
        self.assertEqual(rc, 0, err)
        rc, _, err = run_cli(["verify", "--repo", str(self.repo), "--working-tree"], self.env)
        self.assertEqual(rc, 2)
        self.assertIn("digest", err.lower())

    # --- Chantier 4: Task Lifecycle, Step, Deps, Mission Brief, Proposal Edit, Memory Revision ---

    def test_task_step_progression_and_workflow_progress_markdown(self):
        rc, out, err = run_cli(["task", "new", "--repo", str(self.repo), "Build feature", "--workflow", "builtin/feature"], self.env)
        self.assertEqual(rc, 0, err)
        t = json.loads(out)
        self.assertEqual(t["current_node"], "discover")

        rc, out, err = run_cli([
            "task", "step", "discover", "--done", "--repo", str(self.repo),
            "--task", t["id"], "--expected-revision", "1",
        ], self.env)
        self.assertEqual(rc, 0, err)
        t2 = json.loads(out)
        self.assertIn("discover", t2["completed_nodes"])
        self.assertEqual(t2["current_node"], "plan")

        # Invalid node name refused
        rc, _, err = run_cli([
            "task", "step", "nonexistent", "--done", "--repo", str(self.repo),
            "--task", t["id"], "--expected-revision", str(t2["revision"]),
        ], self.env)
        self.assertEqual(rc, 2)

        # Rich workflow progress Markdown
        rc, md, err = run_cli(["context", "workflow", "--repo", str(self.repo), "--task", t["id"], "--format", "markdown"], self.env)
        self.assertEqual(rc, 0, err)
        self.assertIn("- [x] `discover`", md)
        self.assertIn("- [>] `plan`", md)
        self.assertIn("- [ ] `implement`", md)

    def test_task_strict_state_machine_and_task_dependencies(self):
        rc, o1, _ = run_cli(["task", "new", "--repo", str(self.repo), "Parent task"], self.env)
        t1 = json.loads(o1)
        rc, o2, _ = run_cli(["task", "new", "--repo", str(self.repo), "Child task"], self.env)
        t2 = json.loads(o2)

        # Wire dependency via CLI
        rc, out, err = run_cli(["task", "depend", t2["id"], "--on", t1["id"], "--repo", str(self.repo)], self.env)
        self.assertEqual(rc, 0, err)
        self.assertIn(t1["id"], json.loads(out)["depends_on"])

        # Direct pending -> completed refused
        rc, _, err = run_cli(["task", "transition", "completed", "--repo", str(self.repo), "--task", t2["id"], "--expected-revision", "1"], self.env)
        self.assertEqual(rc, 2)

        # Start child task
        rc, out, _ = run_cli(["task", "transition", "running", "--repo", str(self.repo), "--task", t2["id"], "--expected-revision", "1"], self.env)
        self.assertEqual(rc, 0)
        rev2 = json.loads(out)["revision"]

        # Completing child while parent is pending MUST FAIL
        rc, _, err = run_cli(["task", "transition", "completed", "--repo", str(self.repo), "--task", t2["id"], "--expected-revision", str(rev2)], self.env)
        self.assertEqual(rc, 2)
        self.assertIn("unmet dependencies", err.lower())

        # Complete parent -> then child succeeds
        run_cli(["task", "transition", "running", "--repo", str(self.repo), "--task", t1["id"], "--expected-revision", "1"], self.env)
        run_cli(["task", "transition", "completed", "--repo", str(self.repo), "--task", t1["id"], "--expected-revision", "2"], self.env)
        rc, out, err = run_cli(["task", "transition", "completed", "--repo", str(self.repo), "--task", t2["id"], "--expected-revision", str(rev2)], self.env)
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["status"], "completed")

    def test_mission_dependencies_and_mission_brief_json_and_markdown(self):
        rc, out, _ = run_cli(["task", "new", "--repo", str(self.repo), "Multi-agent feature"], self.env)
        tid = json.loads(out)["id"]
        rc, m1s, m1e = run_cli([
            "task", "mission", "create", "--repo", str(self.repo), "--task", tid,
            "--role", "explorer", "--objective", "Define API schema",
            "--write-scope", "schema.json",
        ], self.env)
        self.assertEqual(rc, 0, m1e)
        m1 = json.loads(m1s)
        rc, m2s, _ = run_cli([
            "task", "mission", "create", "--repo", str(self.repo), "--task", tid,
            "--role", "implementer", "--objective", "Implement endpoints",
            "--read-scope", "schema.json", "--write-scope", "app.py",
            "--depends-on", m1["id"],
            "--acceptance", "All unit tests pass",
            "--output-contract", "Return changed files and test output",
        ], self.env)
        m2 = json.loads(m2s)

        # Assigning MSN-0002 while MSN-0001 is not accepted/integrated MUST FAIL
        rc, _, err = run_cli([
            "task", "mission", "assign", m2["id"], "--repo", str(self.repo), "--task", tid,
            "--expected-revision", "1", "--assigned-to", "subagent-2",
        ], self.env)
        self.assertEqual(rc, 2)
        self.assertIn("unmet dependencies", err.lower())

        # Complete & accept MSN-0001
        run_cli(["task", "mission", "assign", m1["id"], "--repo", str(self.repo), "--task", tid, "--expected-revision", "1", "--assigned-to", "subagent-1"], self.env)
        run_cli(["task", "mission", "start", m1["id"], "--repo", str(self.repo), "--task", tid, "--expected-revision", "2"], self.env)
        run_cli(["task", "mission", "report", m1["id"], "--repo", str(self.repo), "--task", tid, "--expected-revision", "3", "--summary", "Schema defined"], self.env)
        run_cli(["task", "mission", "review", m1["id"], "--repo", str(self.repo), "--task", tid, "--expected-revision", "4", "--accept"], self.env)

        # Now MSN-0002 can be assigned and started
        rc, out, err = run_cli([
            "task", "mission", "assign", m2["id"], "--repo", str(self.repo), "--task", tid,
            "--expected-revision", "1", "--assigned-to", "subagent-2",
        ], self.env)
        self.assertEqual(rc, 0, err)
        rc, out, err = run_cli([
            "task", "mission", "start", m2["id"], "--repo", str(self.repo), "--task", tid,
            "--expected-revision", "2",
        ], self.env)
        self.assertEqual(rc, 0, err)

        # Generate mission brief in Markdown and JSON
        rc, md, err = run_cli(["task", "mission", "brief", m2["id"], "--repo", str(self.repo), "--task", tid, "--format", "markdown"], self.env)
        self.assertEqual(rc, 0, err)
        for tok in ("COORDINAT", "All unit tests pass", "Return changed files", "Schema defined", "--expected-revision 3"):
            self.assertIn(tok, md)
        rc, js, err = run_cli(["task", "mission", "brief", m2["id"], "--repo", str(self.repo), "--task", tid, "--format", "json"], self.env)
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(js)["mission"]["id"], m2["id"])

    def test_knowledge_proposal_edit_invalidates_prior_approval(self):
        self._init_repo_gov()
        rc, m_out, _ = run_cli([
            "memory", "add", "--repo", str(self.repo), "--scope", "project", "--kind", "convention",
            "--source", "app.py:1", "Always annotate public functions.",
        ], self.env)
        mid = json.loads(m_out)["id"]
        rc, p_out, _ = run_cli(["knowledge", "propose", "--repo", str(self.repo), "--from", mid, "--scope", "project"], self.env)
        kp = json.loads(p_out)
        rc, _, err = run_cli(["knowledge", "proposal", "check", kp["id"], "--repo", str(self.repo), "--confirm-on-head"], self.env)
        self.assertEqual(rc, 0, err)

        # Edit proposal -> clears prior approval
        rc, e_out, err = run_cli([
            "knowledge", "proposal", "edit", kp["id"], "--repo", str(self.repo),
            "--expected-revision", "2", "--content", "Always annotate public functions and return types.",
        ], self.env)
        self.assertEqual(rc, 0, err)
        edited = json.loads(e_out)
        self.assertIsNone(edited["approved_content_digest"])
        self.assertEqual(edited["revision"], 3)

        # Publishing without re-checking MUST FAIL
        rc, _, err = run_cli([
            "knowledge", "publish", kp["id"], "--repo", str(self.repo), "--team", str(self.team),
            "--expected-revision", "3", "--apply",
        ], self.env)
        self.assertEqual(rc, 2)

    def test_task_memory_add_validates_but_does_not_mutate_task_revision(self):
        rc, out, _ = run_cli(["task", "new", "--repo", str(self.repo), "Rev stability"], self.env)
        tid = json.loads(out)["id"]

        # Stale expected-revision still rejected with ConflictError (exit 1)
        rc, _, _ = run_cli([
            "memory", "add", "--repo", str(self.repo), "--scope", "task", "--kind", "fact",
            "--task", tid, "--expected-revision", "99", "Wrong rev",
        ], self.env)
        self.assertEqual(rc, 1)

        # Valid expected-revision succeeds and does NOT bump task.revision
        rc, _, err = run_cli([
            "memory", "add", "--repo", str(self.repo), "--scope", "task", "--kind", "fact",
            "--task", tid, "--expected-revision", "1", "Fact one",
        ], self.env)
        self.assertEqual(rc, 0, err)
        rc, out, _ = run_cli(["task", "status", "--repo", str(self.repo), "--task", tid, "--format", "json"], self.env)
        self.assertEqual(json.loads(out)["revision"], 1)

    # --- Chantier 5: Chronological Sort, FTS5, Accents, Migration v1->v2, Suggest, 2000-File Scale ---

    def test_memory_and_knowledge_chronological_sort_newest_first(self):
        entries = [
            {"id": "MEM-0001", "scope": "global", "kind": "pattern", "content": "oauth retry policy", "tags": [], "status": "active", "source_path": None, "invalidate_on": [], "observed_sha": None, "verified_sha": None, "updated_at": "2025-01-01T00:00:00Z"},
            {"id": "MEM-0002", "scope": "global", "kind": "pattern", "content": "oauth retry policy", "tags": [], "status": "active", "source_path": None, "invalidate_on": [], "observed_sha": None, "verified_sha": None, "updated_at": "2026-12-20T00:00:00Z"},
        ]
        res = memory.search_memories(entries, "oauth", repo_root=None)
        self.assertEqual([r["id"] for r in res], ["MEM-0002", "MEM-0001"])

        k_entries = [
            {"id": "K-0001", "kind": "pattern", "title": "OAuth", "content": "oauth retry", "tags": [], "status": "active", "freshness": "valid", "updated_at": "2025-01-01T00:00:00Z"},
            {"id": "K-0002", "kind": "pattern", "title": "OAuth", "content": "oauth retry", "tags": [], "status": "active", "freshness": "valid", "updated_at": "2026-12-20T00:00:00Z"},
        ]
        kres = context.filter_knowledge_entries(k_entries, "oauth")
        self.assertEqual([r["id"] for r in kres], ["K-0002", "K-0001"])

    def test_fts5_and_accent_folded_french_search(self):
        rc, _, err = run_cli([
            "memory", "add", "--repo", str(self.repo), "--scope", "project", "--kind", "pattern",
            "--source", "app.py:1", "--tag", "sécurité",
            "Validation de sécurité OAuth2 pour les webhooks entrants.",
        ], self.env)
        self.assertEqual(rc, 0, err)
        rc, out, err = run_cli(["memory", "search", "securite webhook", "--repo", str(self.repo), "--scope", "project"], self.env)
        self.assertEqual(rc, 0, err)
        results = json.loads(out)["results"]
        self.assertEqual(len(results), 1)
        self.assertIn("OAuth2", results[0]["content"])

    def test_sqlite_nondestructive_migration_v1_to_v2_backfills_fts5(self):
        db_path = self.base / "legacy_v1.db"
        # Construct an authentic schema v1 DB (no v2 indexes, no FTS5 virtual tables)
        conn = sqlite3.connect(str(db_path))
        conn.executescript(storage._MIGRATION_V1)
        conn.execute(
            """INSERT INTO personal_memory(id, scope, kind, content, status, revision, created_at, updated_at)
               VALUES('MEM-0001', 'project', 'pattern', 'Migration sécurité Postgres sans verrou long', 'active', 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"""
        )
        conn.execute("PRAGMA user_version = 1")
        conn.commit()
        conn.close()

        mgr = storage.SQLiteManager(db_path)
        qc = mgr.quick_check()
        self.assertTrue(qc["ok"])
        self.assertEqual(qc["schema_version"], 2)

        with mgr.read() as c:
            row = c.execute("SELECT content FROM personal_memory WHERE id = 'MEM-0001'").fetchone()
            self.assertIn("Postgres", row["content"])
            idx_names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            self.assertIn("idx_personal_memory_scope_status", idx_names)

        if qc["fts5"]:
            hits = mgr.fts_search("personal_memory_fts", "securite postgres")
            self.assertIsNotNone(hits)
            self.assertIn("MEM-0001", hits)

    def test_suggest_workflow_word_boundaries_no_false_positives(self):
        s_prefix = workflows.suggest_workflow("Add prefix header to API response")
        self.assertEqual(s_prefix["domain"], "builtin/feature")
        self.assertNotEqual(s_prefix["domain"], "builtin/debug")

        s_bug = workflows.suggest_workflow("Corriger un bug critique de sécurité sur l'auth")
        self.assertEqual(s_bug["domain"], "builtin/debug")
        self.assertIn("builtin/independent_review", s_bug["extensions"])

        s_ref = workflows.suggest_workflow("Refactoriser le schéma et la migration SQL")
        self.assertEqual(s_ref["domain"], "builtin/refactor")
        self.assertIn("builtin/long_running", s_ref["extensions"])

    def test_ast_grep_version_qualification_helper(self):
        self.assertFalse(policy.ast_grep_version_qualified("nonexistent-ast-grep-binary-xyz"))
        fake_ok = mock.Mock(returncode=0, stdout=b"ast-grep 0.51.4\n", stderr=b"")
        fake_old = mock.Mock(returncode=0, stdout=b"ast-grep 0.40.0\n", stderr=b"")
        with mock.patch("aigov.policy.run", return_value=fake_ok):
            self.assertTrue(policy.ast_grep_version_qualified("ast-grep"))
        with mock.patch("aigov.policy.run", return_value=fake_old):
            self.assertFalse(policy.ast_grep_version_qualified("ast-grep"))

    def test_scale_benchmark_2000_files_ast_cache_and_working_tree(self):
        big_repo = init_git_repo(self.base / "big_repo")
        pkg = big_repo / "pkg"
        pkg.mkdir()
        for i in range(2000):
            (pkg / f"m_{i:04d}.py").write_text(f"def fn_{i}(x: int) -> int:\n    return x + {i}\n", encoding="utf-8")
        git(big_repo, "add", "pkg")
        git(big_repo, "commit", "-q", "-m", "add 2000 files")

        # Introduce 1 unstaged violation
        (pkg / "m_1999.py").write_text("def bad():\n    return eval('1')\n", encoding="utf-8")
        rules = [
            {"id": "R1", "kind": "python-no-call", "scope": ["**/*.py"], "value": "eval", "message": "no eval"},
            {"id": "R2", "kind": "python-no-call", "scope": ["**/*.py"], "value": "exec", "message": "no exec"},
            {"id": "R3", "kind": "python-no-import", "scope": ["**/*.py"], "value": "pickle", "message": "no pickle"},
            {"id": "R4", "kind": "secret-scan", "scope": ["**/*"], "message": "no secrets"},
        ]
        t0 = time.monotonic()
        with repository.WorkingTreeSnapshot(big_repo) as wt:
            violations = policy.check_all(wt, rules)
        elapsed = time.monotonic() - t0
        self.assertEqual(len(violations), 1)
        self.assertEqual(violations[0]["path"], "pkg/m_1999.py")
        self.assertLess(elapsed, 15.0, f"2000-file multi-rule AST scan took too long: {elapsed:.2f}s")

    # --- Chantier 6: Onboarding, Enhanced Doctor & GitLab CI Template Hygiene ---

    def test_onboard_one_command_and_enhanced_doctor(self):
        self._init_repo_gov()
        rc, out, err = run_cli([
            "onboard", "--repo", str(self.repo), "--team", str(self.team),
            "--preset", "P2", "--install-commands",
        ], self.env)
        self.assertEqual(rc, 0, err)
        res = json.loads(out)
        self.assertEqual(res["status"], "ready")
        self.assertEqual(res["preset"], "P2")
        self.assertTrue(Path(res["skill_installed"]).is_file())
        self.assertEqual(len(res["commands_installed"]), 3)
        diag = res["doctor"]
        self.assertTrue(diag["workspace_skill"]["up_to_date"])
        self.assertEqual(diag["team_policy"]["status"], "ok")

        # Probe share_disabled parsing helper directly
        fake_share = mock.Mock(
            returncode=0,
            stdout=json.dumps([{"info": {"share": "disabled"}}]).encode("utf-8"),
            stderr=b"",
        )
        with mock.patch("aigov.local.run", return_value=fake_share):
            self.assertTrue(local._probe_opencode_share_disabled("opencode", self.repo))

    def test_gitlab_ci_and_precommit_templates_exist_and_strict(self):
        gl = (ROOT / "examples/ci/gitlab-ci.yml").read_text(encoding="utf-8")
        pc = (ROOT / "examples/ci/pre-commit-config.yaml").read_text(encoding="utf-8")
        self.assertIn("aigov verify --ci", gl)
        self.assertIn("--base \"${BASE_SHA}\"", gl)
        self.assertIn("aigov:verify-governance-approved", gl)
        self.assertIn("--approve-governance", gl)
        self.assertIn("GIT_DEPTH: \"0\"", gl)
        self.assertIn("aigov verify --ref INDEX --partial-local", pc)

    def test_large_files_stream_secret_scan_and_ast_no_crash(self):
        # 1. Clean large JSON (> 2.5 MB), large Python (> 2.5 MB), and large binary (> 2.5 MB)
        big_json = self.repo / "package-lock.json"
        big_json.write_text('{"entries":[\n' + ('  "item-padding-value",\n' * 120_000) + '  "end"\n]}\n', encoding="utf-8")
        self.assertGreater(big_json.stat().st_size, 2_500_000)

        big_py = self.repo / "src" / "generated_table.py"
        big_py.parent.mkdir(parents=True, exist_ok=True)
        big_py.write_text("DATA = [\n" + ("    1234567890,\n" * 160_000) + "]\n", encoding="utf-8")
        self.assertGreater(big_py.stat().st_size, 2_500_000)

        big_bin = self.repo / "assets" / "blob.bin"
        big_bin.parent.mkdir(parents=True, exist_ok=True)
        big_bin.write_bytes(b"\x89PNG\r\n\x1a\n\x00" + (b"\xff\x00\xab\xcd" * 700_000))
        self.assertGreater(big_bin.stat().st_size, 2_500_000)

        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "add large files")

        # aigov init --apply and verify --ci and verify --working-tree must succeed (no File too large crash)
        rc, out, err = run_cli(["init", "--repo", str(self.repo), "--team", str(self.team), "--apply"], self.env)
        self.assertEqual(rc, 0, err)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "init with large files")
        base_sha = git(self.repo, "rev-parse", "HEAD").decode().strip()

        rc, out, err = run_cli(["verify", "--ci", "--repo", str(self.repo), "--team", str(self.team), "--base", base_sha], self.env)
        self.assertEqual(rc, 0, err)
        rc, out, err = run_cli(["verify", "--working-tree", "--repo", str(self.repo), "--team", str(self.team)], self.env)
        self.assertEqual(rc, 0, err)

        # 2. Unstaged secret appended to > 2.5 MB JSON is still detected with exact line number
        secret_tok = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2"
        with big_json.open("a", encoding="utf-8") as fh:
            fh.write(f"// leaked {secret_tok}\n")
        expected_line = big_json.read_text(encoding="utf-8").count("\n")

        rc, out, err = run_cli(["verify", "--working-tree", "--repo", str(self.repo), "--team", str(self.team)], self.env)
        self.assertEqual(rc, 1, f"Expected working-tree secret violation, got {rc}: {out} {err}")
        payload = json.loads(out)
        sec_hits = [v for v in payload["violations"] if v["path"] == "package-lock.json"]
        self.assertEqual(len(sec_hits), 1)
        self.assertEqual(sec_hits[0]["line"], expected_line)

        # Committed secret in > 2.5 MB JSON is also caught in CI via Snapshot streaming
        git(self.repo, "add", "package-lock.json")
        git(self.repo, "commit", "-q", "-m", "leak secret in large json")
        rc, out, err = run_cli(["verify", "--ci", "--repo", str(self.repo), "--team", str(self.team), "--base", base_sha], self.env)
        self.assertEqual(rc, 1, f"Expected CI secret violation, got {rc}: {out} {err}")
        ci_payload = json.loads(out)
        ci_hits = [v for v in ci_payload["violations"] if v["path"] == "package-lock.json"]
        self.assertEqual(len(ci_hits), 1)
        self.assertEqual(ci_hits[0]["line"], expected_line)
        self.assertEqual(ci_hits[0]["fingerprint"], sec_hits[0]["fingerprint"])

        # 3. Chunk-boundary equivalence: secret straddling chunk boundary matches in-memory scan identically
        boundary_file = self.repo / "boundary.txt"
        boundary_text = ("x" * 115) + "\n" + ("y" * 5) + " " + secret_tok + "\n" + ("z" * 100) + "\n"
        boundary_file.write_text(boundary_text, encoding="utf-8")
        git(self.repo, "add", "boundary.txt")
        git(self.repo, "commit", "-q", "-m", "boundary test")
        rule = {"id": "L1-SEC-TEST", "kind": "secret-scan", "scope": ["**"], "value": True, "message": "No secrets"}
        with repository.Snapshot(self.repo, "HEAD") as snap:
            stream_hits = policy._scan_secrets_stream(snap, rule, "boundary.txt", chunk_size=128, overlap=48)
        self.assertEqual(len(stream_hits), 1)
        self.assertEqual(stream_hits[0]["line"], 2)
        expected_fp = policy.violation(rule, "boundary.txt", 2, digest(secret_tok.encode()))["fingerprint"]
        self.assertEqual(stream_hits[0]["fingerprint"], expected_fp)

        # 4. AST check still catches violations inside a > 2.5 MB Python file
        with big_py.open("a", encoding="utf-8") as fh:
            fh.write("x = eval('1')\n")
        with repository.WorkingTreeSnapshot(self.repo) as wt:
            ast_rule = {"id": "L1-PY-EVAL", "kind": "python-no-call", "scope": ["**/*.py"], "value": "eval", "message": "no eval"}
            ast_hits = policy.check_all(wt, [ast_rule])
        self.assertEqual(len(ast_hits), 1)
        self.assertEqual(ast_hits[0]["path"], "src/generated_table.py")

    def test_check_exclude_globs_and_governance_protection(self):
        gen_py = self.repo / "generated" / "auto.py"
        gen_py.parent.mkdir(parents=True, exist_ok=True)
        gen_py.write_text("x = eval('1')\n", encoding="utf-8")
        bad_py = self.repo / "src" / "bad.py"
        bad_py.parent.mkdir(parents=True, exist_ok=True)
        bad_py.write_text("y = eval('2')\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "add generated and src eval")

        rule = {
            "id": "L2-NO-EVAL",
            "kind": "python-no-call",
            "scope": ["**/*.py"],
            "exclude": ["generated/**"],
            "value": "eval",
            "message": "no eval",
        }
        pol = {"schema": 1, "version": "1", "guides": [], "checks": [rule], "skills": []}
        policy.validate_policy(pol, "L2")
        with repository.Snapshot(self.repo, "HEAD") as snap:
            hits = policy.check_all(snap, [rule])
        self.assertEqual([h["path"] for h in hits], ["src/bad.py"])

        # Adding an exclude glob to an existing L2 check is rejected by enforce_previous without governance approval
        old_pol = {
            "schema": 1, "version": "1", "guides": [],
            "checks": [{"id": "L2-NO-EVAL", "kind": "python-no-call", "scope": ["**/*.py"], "value": "eval", "message": "no eval"}],
            "skills": [],
        }
        with self.assertRaises(Error):
            policy.enforce_previous(old_pol, pol)

    def test_init_secret_reports_locations_and_prompts_interactively(self):
        fake_secret = "ghp_" + "Z9y8X7w6V5u4T3s2R1q0P9o8"
        cfg = self.repo / "demo_config.py"
        cfg.write_text(f"# example\nTOKEN = '{fake_secret}'\n", encoding="utf-8")
        git(self.repo, "add", "demo_config.py")
        git(self.repo, "commit", "-q", "-m", "add fake secret")

        # 1. Non-interactive: fails closed (exit 2), prints path:line without leaking secret value
        err_buf = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_buf):
            rc = cli.main(["init", "--repo", str(self.repo), "--team", str(self.team), "--apply"])
        self.assertEqual(rc, 2)
        self.assertIn("demo_config.py:2", err_buf.getvalue())
        self.assertNotIn(fake_secret, err_buf.getvalue())
        self.assertFalse((self.repo / "AGENTS.md").exists())

        # 2. Interactive decline ('n'): aborts cleanly without writing AGENTS.md
        err_buf = io.StringIO()
        with (
            mock.patch.object(sys.stdin, "isatty", return_value=True),
            mock.patch.object(err_buf, "isatty", return_value=True),
            mock.patch("builtins.input", return_value="n"),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(err_buf),
        ):
            rc = cli.main(["init", "--repo", str(self.repo), "--team", str(self.team), "--apply"])
        self.assertEqual(rc, 2)
        self.assertIn("demo_config.py:2", err_buf.getvalue())
        self.assertFalse((self.repo / "AGENTS.md").exists())

        # 3. Interactive confirm ('y'): proceeds, writes AGENTS.md, never baselines the secret
        err_buf = io.StringIO()
        with (
            mock.patch.object(sys.stdin, "isatty", return_value=True),
            mock.patch.object(err_buf, "isatty", return_value=True),
            mock.patch("builtins.input", return_value="y"),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(err_buf),
        ):
            rc = cli.main(["init", "--repo", str(self.repo), "--team", str(self.team), "--apply"])
        self.assertEqual(rc, 0, err_buf.getvalue())
        self.assertTrue((self.repo / "AGENTS.md").is_file())
        self.assertIn("demo_config.py:2", err_buf.getvalue())
        self.assertNotIn(fake_secret, err_buf.getvalue())
        baseline = json.loads((self.repo / compiler.BASELINE).read_text(encoding="utf-8"))
        self.assertEqual(baseline["counts"], {})


if __name__ == "__main__":
    unittest.main()
