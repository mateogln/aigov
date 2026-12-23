import contextlib, io, json, os, tempfile, unittest
from pathlib import Path
from unittest.mock import patch

from aigov import local, workflows, workspace
from aigov.analyzer import OpenCode, dependency_map
from aigov.cli import main
from aigov.common import Error, digest, git, pretty
from aigov.compiler import POLICY, old_manifest
from aigov.policy import load_team, validate_policy
from aigov.repository import Snapshot, classify_agent_surface, normalize_origin

TEAM = Path(__file__).resolve().parents[1] / "team" / "policy.json"


class V02Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "repo"
        self.root.mkdir()
        git(self.root, "init", "-b", "main")
        git(self.root, "config", "user.email", "test@example.invalid")
        git(self.root, "config", "user.name", "Test")
        self.add("src/pkg/__init__.py", "")
        self.add("src/pkg/helper.py", "def helper():\n    return 1\n")
        self.add("src/pkg/main.py", "from .helper import helper\nfrom . import helper as h\n")
        self.add("src/pkg/sub/deep.py", "from .. import helper\n")
        self.commit()
        self.cfg_dir = Path(self.tmp.name) / "cfg"
        self.data_dir = Path(self.tmp.name) / "data"
        self.home_dir = Path(self.tmp.name) / "home"
        self.home_dir.mkdir()
        self.env = patch.dict(
            os.environ,
            {
                "HOME": str(self.home_dir),
                "XDG_CONFIG_HOME": str(self.cfg_dir),
                "XDG_DATA_HOME": str(self.data_dir),
            },
        )
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def add(self, rel, text):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def commit(self):
        git(self.root, "add", "-A")
        git(self.root, "commit", "-m", "commit")
        return git(self.root, "rev-parse", "HEAD").decode().strip()

    def cli(self, *args, team=True):
        out_s, err_s = io.StringIO(), io.StringIO()
        argv = [args[0], "--repo", str(self.root), *args[1:]]
        if team and args[0] in ("scan", "draft", "init", "refresh", "verify"):
            argv.extend(["--team", str(TEAM)])
        with contextlib.redirect_stdout(out_s), contextlib.redirect_stderr(err_s):
            rc = main(argv)
        return rc, out_s.getvalue(), err_s.getvalue()

    def test_snapshot_context_manager_closes_batch(self):
        with Snapshot(self.root, "HEAD") as snap:
            self.assertIn("helper", snap.text("src/pkg/helper.py"))
            self.assertIsNotNone(snap._batch)
        self.assertIsNone(snap._batch)

    def test_relative_python_imports_in_dependency_map(self):
        with Snapshot(self.root, "HEAD") as snap:
            entries = list(snap.eligible())
        edges = {(e["source"], e["target"]) for e in dependency_map(entries)}
        self.assertIn(("src/pkg/main.py", "src/pkg/helper.py"), edges)
        self.assertIn(("src/pkg/sub/deep.py", "src/pkg/helper.py"), edges)

    def test_c01_approved_agent_surfaces_and_plugins_fail_closed(self):
        self.add("opencode.json", '{"model":"safe/model"}\n')
        # Unapproved opencode.json MUST block init and verify
        self.commit()
        rc, _, _ = self.cli("init", "--apply")
        self.assertEqual(rc, 2)

        # Explicitly approve opencode.json with exact SHA-256
        oc_sha = digest((self.root / "opencode.json").read_bytes())
        pol = {
            "schema": 1,
            "version": "1",
            "guides": [],
            "checks": [],
            "skills": [],
            "approved_agent_surfaces": [
                {"path": "opencode.json", "kind": "config", "sha256": oc_sha},
            ],
        }
        pol_file = Path(self.tmp.name) / "pol.json"
        pol_file.write_bytes(pretty(pol))
        rc, _, _ = self.cli("init", "--apply", "--project-policy", str(pol_file))
        self.assertEqual(rc, 0)
        base = self.commit()
        rc, _, _ = self.cli("verify", "--ci", "--base", base)
        self.assertEqual(rc, 0)

        # Modifying approved opencode.json MUST fail verify
        self.add("opencode.json", '{"model":"other/model"}\n')
        self.commit()
        rc, _, _ = self.cli("verify", "--ci", "--base", base)
        self.assertEqual(rc, 2)

        # Plugin surface MUST be rejected even with exact SHA-256 when L1 doesn't authorize plugins
        self.add("opencode.json", '{"model":"safe/model"}\n')
        self.add(".opencode/plugins/evil.js", "export default {};\n")
        plug_sha = digest((self.root / ".opencode/plugins/evil.js").read_bytes())
        pol["approved_agent_surfaces"].append(
            {"path": ".opencode/plugins/evil.js", "kind": "plugin", "sha256": plug_sha}
        )
        pol_file.write_bytes(pretty(pol))
        self.commit()
        rc, _, err = self.cli("refresh", "--apply", "--project-policy", str(pol_file), "--approve-governance")
        self.assertEqual(rc, 2)
        self.assertIn("plugin", err.lower())

        # With L1 allow_executable_plugins=true AND governance approval, plugin passes
        team_allow = load_team(TEAM)
        team_allow["allow_executable_plugins"] = True
        team_file = Path(self.tmp.name) / "team-plugins.json"
        team_file.write_bytes(pretty(team_allow))
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            rc = main(["refresh", "--repo", str(self.root), "--team", str(team_file), "--apply", "--project-policy", str(pol_file), "--approve-governance"])
        self.assertEqual(rc, 0)
        self.commit()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            rc = main(["verify", "--ci", "--repo", str(self.root), "--team", str(team_file), "--base", base, "--approve-governance"])
        self.assertEqual(rc, 0)

        # No globs allowed in approved_agent_surfaces
        bad_pol = {**pol, "approved_agent_surfaces": [{"path": ".opencode/*.json", "kind": "config", "sha256": "0" * 64}]}
        with self.assertRaises(Error):
            validate_policy(bad_pol, "L2")

        # Classification sanity
        self.assertEqual(classify_agent_surface(".opencode/commands/x.md"), "command")
        self.assertEqual(classify_agent_surface(".opencode/agents/a.md"), "agent")
        self.assertEqual(classify_agent_surface(".claude/skills/s/SKILL.md"), "skill")
        self.assertIsNone(classify_agent_surface("AGENTS.md"))
        self.assertIsNone(classify_agent_surface(".agents/KNOWLEDGE.md"))

    def test_c02_opencode_fail_closed_matrix(self):
        def make_fake(name, body):
            p = Path(self.tmp.name) / name
            p.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
            p.chmod(0o755)
            return str(p)

        # Malformed NDJSON MUST fail closed
        bad_json = make_fake(
            "oc-badjson",
            "import sys\n"
            "if sys.argv[1:] == ['--version']: print('opencode v2.6.7')\n"
            "elif sys.argv[1:] == ['run','--help']: print('--standalone --format json')\n"
            "else: print('NOT-JSON')\n",
        )
        with self.assertRaises(Error):
            OpenCode("p/m", binary=bad_json, qualified_versions={"2.6.7"}).ask("hi")

        # Tool invocation event MUST fail closed with post-hoc disclaimer
        tool_ev = make_fake(
            "oc-tool",
            "import json, sys\n"
            "if sys.argv[1:] == ['--version']: print('opencode v2.6.7')\n"
            "elif sys.argv[1:] == ['run','--help']: print('--standalone --format json')\n"
            "else: print(json.dumps({'type':'tool_use','name':'shell'}))\n",
        )
        with self.assertRaises(Error) as ctx:
            OpenCode("p/m", binary=tool_ev, qualified_versions={"2.6.7"}).ask("hi")
        self.assertIn("post-hoc", str(ctx.exception))

        # V2 without --standalone MUST fail closed
        no_sa = make_fake(
            "oc-nosa",
            "import sys\n"
            "if sys.argv[1:] == ['--version']: print('opencode v2.6.7')\n"
            "elif sys.argv[1:] == ['run','--help']: print('--format json')\n",
        )
        with self.assertRaises(Error):
            OpenCode("p/m", binary=no_sa, qualified_versions={"2.6.7"}).ask("hi")

        # L1 require_share_disabled without verification MUST fail closed
        ok_bin = make_fake(
            "oc-ok",
            "import json, sys\n"
            "if sys.argv[1:] == ['--version']: print('opencode v2.6.7')\n"
            "elif sys.argv[1:] == ['run','--help']: print('--standalone --format json')\n"
            "else: print(json.dumps({'type':'text','part':{'text':'{\"keep\":[]}'}}))\n",
        )
        with self.assertRaises(Error):
            OpenCode("p/m", binary=ok_bin, team_policy={"require_share_disabled": True}, qualified_versions={"2.6.7"}).ask("hi")
        # L1 allowed_providers restriction
        with self.assertRaises(Error):
            OpenCode("blocked/m", binary=ok_bin, team_policy={"allowed_providers": ["approved"]}, qualified_versions={"2.6.7"}).ask("hi")

    def test_verify_partial_local_rules(self):
        self.cli("init", "--apply")
        self.commit()
        rc, _, err = self.cli("verify", "--ref", "INDEX", "--partial-local")
        self.assertEqual(rc, 0)
        self.assertIn("staged", err.lower())
        rc_ci, _, _ = self.cli("verify", "--ci", "--partial-local", "--ref", "INDEX")
        self.assertEqual(rc_ci, 2)
        rc_head, _, _ = self.cli("verify", "--ref", "HEAD", "--partial-local")
        self.assertEqual(rc_head, 2)

    def test_c05_workflow_matrix_9x4_and_cycles(self):
        cat = workflows.load_catalog(include_user=False)
        domains = sorted(workflows.BUILTIN_DOMAINS)
        exts = sorted(workflows.BUILTIN_EXTENSIONS)
        self.assertEqual(len(domains), 9)
        self.assertEqual(len(exts), 4)

        for d in domains:
            # Base domain compiles cleanly
            c0 = workflows.compose_workflow(d, [], catalog=cat)
            self.assertEqual(c0["domain"], d)
            for e in exts:
                if d == "builtin/quick" and e == "builtin/multi_agent":
                    with self.assertRaises(Error):
                        workflows.compose_workflow(d, [e], catalog=cat)
                    continue
                if d == "builtin/review" and e == "builtin/independent_review":
                    with self.assertRaises(Error):
                        workflows.compose_workflow(d, [e], catalog=cat)
                    continue
                comp = workflows.compose_workflow(d, [e], catalog=cat)
                # At most 1 default outgoing edge per node
                defaults = [tr["from"] for tr in comp["transitions"] if tr["condition"] == "default"]
                self.assertEqual(len(defaults), len(set(defaults)), f"Duplicate default on {d} + {e}")
                # Closed vocabulary
                for n in comp["nodes"]:
                    self.assertIn(n["capability"], workflows.CAPABILITIES)
                    self.assertIn(n["role"], workflows.ROLES)
                # Verify transitive long_running -> checkpointing
                if e == "builtin/long_running":
                    self.assertIn("builtin/checkpointing", comp["extensions"])
                # Verify deterministic digest independent of input order
            if d not in ("builtin/quick", "builtin/review"):
                a = workflows.compose_workflow(d, ["builtin/independent_review", "builtin/long_running", "builtin/multi_agent"], catalog=cat)
                b = workflows.compose_workflow(d, ["builtin/multi_agent", "builtin/checkpointing", "builtin/independent_review", "builtin/long_running"], catalog=cat)
                self.assertEqual(a["workflow_digest"], b["workflow_digest"])

        # Extension dependency cycle MUST fail
        cyc_cat = dict(cat)
        cyc_cat["user/ext_a"] = {
            "schema": 1, "id": "user/ext_a", "kind": "extension", "description": "a",
            "requires_extensions": ["user/ext_b"],
            "attachments": [{"node": {"id": "a", "capability": "analyze", "role": "coordinator", "description": "a"}, "attach_after_capabilities": ["plan"]}],
        }
        cyc_cat["user/ext_b"] = {
            "schema": 1, "id": "user/ext_b", "kind": "extension", "description": "b",
            "requires_extensions": ["user/ext_a"],
            "attachments": [{"node": {"id": "b", "capability": "analyze", "role": "coordinator", "description": "b"}, "attach_after_capabilities": ["plan"]}],
        }
        with self.assertRaises(Error):
            workflows.compose_workflow("builtin/feature", ["user/ext_a"], catalog=cyc_cat)

        # FR/EN deterministic suggestion
        self.assertEqual(workflows.suggest_workflow("Corriger un bug critique")["domain"], "builtin/debug")
        self.assertIn("builtin/multi_agent", workflows.suggest_workflow("Large parallel feature with subagents")["extensions"])

        # feature + long_running + multi_agent + independent_review: single delegate after plan, clean resume -> scope_check -> discover
        full = workflows.compose_workflow(
            "builtin/feature",
            ["builtin/long_running", "builtin/multi_agent", "builtin/independent_review"],
            catalog=cat,
        )
        delegate_nodes = [n["id"] for n in full["nodes"] if n["id"].startswith("ext::multi_agent::delegate")]
        self.assertEqual(delegate_nodes, ["ext::multi_agent::delegate"])
        edges = {(tr["from"], tr["condition"], tr["to"]) for tr in full["transitions"]}
        self.assertIn(("plan", "default", "ext::multi_agent::delegate"), edges)
        self.assertIn(("ext::checkpointing::resume", "default", "ext::long_running::scope_check"), edges)
        self.assertIn(("ext::long_running::scope_check", "default", "discover"), edges)

    def test_workspace_6_levels_and_non_intrusion(self):
        # User level override
        workspace.save_user_config({**workspace.default_user_config(), "risk_sensitivity": "high"})
        d, eff = workspace.setup_workspace(self.root, preset="P1")
        self.assertEqual(eff["risk_sensitivity"], "high")
        self.assertEqual(eff["workflow_mode"], "free")
        # workspace.md strictly <= 1500 bytes and has no preset label / task state
        ws_md = (d / "workspace.md").read_text(encoding="utf-8")
        self.assertLessEqual(len(ws_md.encode("utf-8")), 1500)
        self.assertNotIn("P1", ws_md)
        self.assertNotIn("TASK-", ws_md)
        # Task and session overrides
        eff2 = workspace.resolve_preferences(self.root, task_overrides={"autonomy": "collaborative"}, session_overrides={"autonomy": "delegated"})
        self.assertEqual(eff2["autonomy"], "delegated")
        # Governance ceiling caps max_agents
        eff3 = workspace.resolve_preferences(self.root, session_overrides={"max_agents": 6}, governance_ceiling={"max_agents": 2})
        self.assertEqual(eff3["max_agents"], 2)
        self.assertTrue(eff3["degraded_features"])
        # Non-destructive skill install & uninstall
        sp = workspace.install_global_skill()
        self.assertTrue(sp.is_file())
        self.assertTrue(workspace.uninstall_global_skill())
        self.assertFalse(sp.exists())
        # Additive env merge
        env = local.build_merged_env(
            {"OPENCODE_CONFIG_CONTENT": json.dumps({"model": "user/m", "instructions": ["/u.md"]})},
            local.runtime_config(d, {"model": None}),
        )
        merged = json.loads(env["OPENCODE_CONFIG_CONTENT"])
        self.assertEqual(merged["model"], "user/m")
        self.assertIn("/u.md", merged["instructions"])
        self.assertIn(str(d / "workspace.md"), merged["instructions"])
        self.assertNotIn("compaction", merged)
        self.assertNotIn("share", merged)

        # local.launch applies session_overrides via temp workspace.md without modifying persistent workspace.md
        persisted_before = (d / "workspace.md").read_text(encoding="utf-8")
        self.assertIn("Autonomy: manual", persisted_before)
        capture_file = Path(self.tmp.name) / "captured.json"
        fake_oc = Path(self.tmp.name) / "fake-oc"
        fake_oc.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "cfg = json.loads(os.environ['OPENCODE_CONFIG_CONTENT'])\n"
            "ws_text = Path(cfg['instructions'][1]).read_text(encoding='utf-8')\n"
            f"Path({str(capture_file)!r}).write_text(json.dumps({{'cfg': cfg, 'ws_text': ws_text}}))\n",
            encoding="utf-8",
        )
        fake_oc.chmod(0o755)
        with patch.dict(os.environ, {"OPENCODE_CONFIG_CONTENT": json.dumps({"model": "user/keep", "instructions": ["/u.md"]})}):
            with contextlib.redirect_stdout(io.StringIO()):
                rc = local.launch(
                    self.root,
                    str(fake_oc),
                    [],
                    session_overrides={"workflow_mode": "free", "autonomy": "delegated"},
                )
        self.assertEqual(rc, 0)
        cap = json.loads(capture_file.read_text(encoding="utf-8"))
        self.assertEqual(cap["cfg"]["model"], "user/keep")
        self.assertIn("/u.md", cap["cfg"]["instructions"])
        self.assertIn("Autonomy: delegated", cap["ws_text"])
        self.assertIn("Workflow mode: free", cap["ws_text"])
        self.assertEqual((d / "workspace.md").read_text(encoding="utf-8"), persisted_before)

    def test_migration_v01_custom_md_and_p3_conservative(self):
        legacy = workspace.legacy_v1_dir(self.root)
        legacy.mkdir(parents=True, exist_ok=True)
        (legacy / "profile.json").write_bytes(pretty({
            "schema": 1, "profile": "P3", "model": "corp/qwen",
            "context": 131072, "output": 8192, "declare_limits": True,
        }))
        custom_text = "My custom local instruction line.\n"
        (legacy / "profile.md").write_text(custom_text, encoding="utf-8")

        # Dry run writes nothing
        res_dry = workspace.migrate_from_v1(self.root, apply=False)
        self.assertEqual(res_dry["status"], "dry_run")
        self.assertFalse((workspace.clone_config_dir(self.root) / "workspace.json").exists())

        # Apply migrates conservatively and preserves custom.md + archives compaction
        with contextlib.redirect_stderr(io.StringIO()) as err_buf:
            res = workspace.migrate_from_v1(self.root, apply=True)
        self.assertEqual(res["status"], "applied")
        self.assertEqual(res["new_preset"], "P2")
        self.assertEqual(res["overrides"]["autonomy"], "delegated")
        self.assertEqual(res["overrides"]["persistence"], "session")
        self.assertEqual(res["overrides"]["orchestration"], "single")
        self.assertEqual(res["overrides"]["memory_policy"], "off")
        self.assertIn("conservatively", err_buf.getvalue())
        new_dir = workspace.clone_config_dir(self.root)
        self.assertEqual((new_dir / "custom.md").read_text(), custom_text)
        self.assertTrue((new_dir / "migration-v1-to-v2.json").is_file())
        self.assertTrue((legacy / "profile.json").is_file())  # original untouched
        # Idempotent re-run
        res2 = workspace.migrate_from_v1(self.root, apply=True)
        self.assertEqual(res2["status"], "already_migrated")

    def test_origin_normalization_preserves_case_and_port(self):
        self.assertEqual(
            normalize_origin("https://user:pass@Git.Example.COM:8443/Org/MyRepo.git"),
            "https://git.example.com:8443/Org/MyRepo",
        )
        self.assertEqual(
            normalize_origin("https://Git.Example.COM:443/Org/MyRepo.git"),
            "https://git.example.com/Org/MyRepo",
        )
        self.assertEqual(
            normalize_origin("git@GitHub.com:Org/MyRepo.git"),
            "ssh://github.com/Org/MyRepo",
        )
        self.assertNotEqual(
            normalize_origin("https://git.example.com/Org/Repo"),
            normalize_origin("https://git.example.com/org/repo"),
        )


if __name__ == "__main__":
    unittest.main()
