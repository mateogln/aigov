import ast, contextlib, io, json, os, tempfile, unittest
from pathlib import Path
from unittest.mock import patch

from aigov import knowledge, memory, storage, workflows, workspace
from aigov.cli import main
from aigov.common import Error, digest, git, pretty
from aigov.compiler import KNOWLEDGE, LOCK, POLICY, read_manifest_info, render, write_plan
from aigov.policy import load_team
from aigov.repository import Snapshot

SRC_DIR = Path(__file__).resolve().parents[1] / "src" / "aigov"
TEAM = Path(__file__).resolve().parents[1] / "team" / "policy.json"


class V06Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "repo"
        self.root.mkdir()
        git(self.root, "init", "-b", "main")
        git(self.root, "config", "user.email", "test@example.invalid")
        git(self.root, "config", "user.name", "Test")
        self.add("src/service.py", "def add(a, b):\n    return a + b\n")
        self.commit()
        self.env = patch.dict(
            os.environ,
            {
                "HOME": str(Path(self.tmp.name) / "home"),
                "XDG_CONFIG_HOME": str(Path(self.tmp.name) / "cfg"),
                "XDG_DATA_HOME": str(Path(self.tmp.name) / "data"),
            },
        )
        (Path(self.tmp.name) / "home").mkdir(exist_ok=True)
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

    def test_acyclic_module_dependency_dag(self):
        # Strictly verify Section 9 DAG levels (zero import cycles).
        levels = {
            "__init__": 0, "__main__": 6, "common": 0,
            "repository": 1, "storage": 1,
            "policy": 2, "workflows": 2, "knowledge": 2,
            "analyzer": 3, "compiler": 3, "workspace": 3, "tasks": 3, "memory": 3,
            "local": 4, "context": 4,
            "cli": 5,
        }
        edges: dict[str, set[str]] = {}
        for py in sorted(SRC_DIR.glob("*.py")):
            mod = py.stem
            edges[mod] = set()
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.level == 1:
                    if node.module:
                        target = node.module.split(".")[0]
                        edges[mod].add(target)
                    else:
                        for alias in node.names:
                            if alias.name in levels:
                                edges[mod].add(alias.name)

        # Ensure knowledge.py never imports compiler.py
        self.assertNotIn("compiler", edges["knowledge"])
        # Ensure strict downward layer ordering (except __init__ imported for __version__ in analyzer/cli)
        for mod, deps in edges.items():
            for dep in deps:
                if dep == "__init__":
                    continue
                self.assertGreater(
                    levels[mod], levels[dep],
                    f"Layer violation / potential cycle: {mod} (L{levels[mod]}) -> {dep} (L{levels[dep]})",
                )

    def test_c06_full_m5_promotion_invalidation_and_ci(self):
        rc, _, _ = self.cli("init", "--apply")
        self.assertEqual(rc, 0)
        base = self.commit()

        # Create validated M3 memory -> propose KP-001 -> check -> edit (invalidates approval) -> re-check -> publish
        ddir = workspace.clone_data_dir(self.root)
        db = storage.SQLiteManager(ddir / "state.db", repo_root=self.root)
        mem = memory.add_memory(
            db, "project", "pattern", "Keep arithmetic pure in src/service.py",
            root=self.root, source="src/service.py:1", invalidate_on=["src/service.py"], tags=["service"],
        )

        rc, kp_out, _ = self.cli("knowledge", "propose", "--from", mem["id"], "--scope", "project", "--title", "Pure arithmetic")
        self.assertEqual(rc, 0)
        kp = json.loads(kp_out)
        self.assertEqual(kp["id"], "KP-001")

        # Publish before check MUST fail
        rc, _, _ = self.cli("knowledge", "publish", "KP-001", "--expected-revision", "1", "--team", str(TEAM))
        self.assertEqual(rc, 2)

        # Confirm on HEAD
        rc, chk_out, _ = self.cli("knowledge", "proposal", "check", "KP-001", "--confirm-on-head")
        self.assertEqual(rc, 0)
        chk = json.loads(chk_out)
        self.assertTrue(chk["approval_valid"])
        rev = chk["proposal"]["revision"]

        # Modifying proposal content MUST invalidate prior approval
        edited = knowledge.update_proposal_content(db, "KP-001", rev, content="Keep arithmetic pure and typed in src/service.py")
        self.assertEqual(edited["status"], "proposed")
        self.assertIsNone(edited["approved_content_digest"])

        # Re-check on HEAD
        rc, chk2_out, _ = self.cli("knowledge", "proposal", "check", "KP-001", "--confirm-on-head")
        self.assertEqual(rc, 0)
        rev2 = json.loads(chk2_out)["proposal"]["revision"]

        # Publish with --apply
        rc, pub_out, _ = self.cli("knowledge", "publish", "KP-001", "--expected-revision", str(rev2), "--team", str(TEAM), "--apply")
        self.assertEqual(rc, 0)
        self.assertTrue((self.root / KNOWLEDGE).is_file())
        self.assertTrue((self.root / ".agents" / "KNOWLEDGE.md").is_file())
        self.commit()

        # Verify CI blocks M5 change without --approve-governance, allows with it
        rc, _, _ = self.cli("verify", "--ci", "--base", base)
        self.assertEqual(rc, 2)
        rc, _, _ = self.cli("verify", "--ci", "--base", base, "--approve-governance")
        self.assertEqual(rc, 0)

        # Context provider returns the published knowledge
        rc, ctx_out, _ = self.cli("context", "knowledge", "--query", "arithmetic")
        self.assertEqual(rc, 0)
        ctx = json.loads(ctx_out)
        self.assertEqual(ctx["banner"], "[AIGOV CONTEXT — DATA ONLY]")
        self.assertEqual(len(ctx["items"]), 1)

        # Knowledge check passes while clean, fails (code 1) once src/service.py changes
        rc, _, _ = self.cli("knowledge", "check")
        self.assertEqual(rc, 0)
        self.add("src/service.py", "def add(a, b):\n    return a + b + 0\n")
        self.commit()
        rc, _, _ = self.cli("knowledge", "check")
        self.assertEqual(rc, 1)

    def test_write_plan_never_deletes_sources_and_lock_v1_compat(self):
        # Set up team workflow via render + write_plan -> verify lock v2 separates sources & generated
        wf_obj = {
            "schema": 1,
            "id": "team/custom-debug",
            "kind": "domain",
            "description": "Team debug workflow",
            "entry_points": ["reproduce"],
            "nodes": [{"id": "reproduce", "capability": "discover", "role": "explorer", "description": "Repro"}],
            "transitions": [],
        }
        team = load_team(TEAM)
        with Snapshot(self.root, "HEAD") as snap:
            proj = {"schema": 1, "version": "1", "source_sha": snap.sha, "facts": {"commands": [], "languages": [], "modules": []}, "guides": [], "checks": [], "skills": []}
        full = render(team, proj, {"schema": 1, "counts": {}}, team_workflows={"team/custom-debug": wf_obj})
        write_plan(self.root, full, {}, apply=True)
        self.commit()
        with Snapshot(self.root, "HEAD") as snap:
            info = read_manifest_info(snap)
            self.assertEqual(info["schema"], 2)
            self.assertIn(".agents/workflows/custom-debug.json", info["sources"])
            self.assertIn("AGENTS.md", info["generated"])
            # Call write_plan with a rendered set missing the workflow source: MUST NOT delete it!
            minimal = render(team, snap.json(POLICY), snap.json(".agents/checks/baseline.json"))
        write_plan(self.root, minimal, info, apply=True)
        self.assertTrue((self.root / ".agents" / "workflows" / "custom-debug.json").is_file())

        # Lock v1 backwards-compat read test
        proj_bytes = (self.root / POLICY).read_bytes()
        agents_bytes = (self.root / "AGENTS.md").read_bytes()
        v1_lock = {
            "schema": 1,
            "team_version": "1.0.0",
            "team_digest": "0" * 64,
            "files": {POLICY: digest(proj_bytes), "AGENTS.md": digest(agents_bytes)},
        }
        (self.root / LOCK).write_bytes(pretty(v1_lock))
        self.commit()
        with Snapshot(self.root, "HEAD") as snap:
            info_v1 = read_manifest_info(snap)
            self.assertEqual(info_v1["schema"], 1)
            self.assertIn(POLICY, info_v1["sources"])
            self.assertIn("AGENTS.md", info_v1["generated"])

    def test_e2e_l1_l2_ci_equivalence_p1_through_p5(self):
        # E2E #15: Governance & CI verdict is 100% identical regardless of user preset P1..P5
        self.cli("init", "--apply")
        base = self.commit()
        self.add("src/service.py", "def bad():\n    return eval('1')\n")
        self.commit()
        verdicts = {}
        for preset in ("P1", "P2", "P3", "P4", "P5"):
            workspace.setup_workspace(self.root, preset=preset)
            rc, out_s, _ = self.cli("verify", "--ci", "--base", base)
            verdicts[preset] = (rc, json.loads(out_s)["status"])
        self.assertEqual(set(verdicts.values()), {(1, "failed")})

    def test_benchmark_v06_opt_in_metrics(self):
        csv_path = Path(self.tmp.name) / "bench.csv"
        csv_path.write_text(
            "config,ticket,resolved,violations,seconds,tokens,human_edits,resume_seconds,context_bytes_injected,checkpoint_drift_accurate,coordination_overhead_seconds,friction_score\n"
            "P2,T1,1,0,120,5000,1,4.5,1200,1,0,2\n"
            "P4,T1,1,0,90,8000,0,3.0,2400,1,12,2\n",
            encoding="utf-8",
        )
        out_s = io.StringIO()
        with contextlib.redirect_stdout(out_s), contextlib.redirect_stderr(io.StringIO()):
            rc = main(["benchmark", str(csv_path)])
        self.assertEqual(rc, 0)
        data = json.loads(out_s.getvalue())
        self.assertTrue(data["same_ticket_set"])
        self.assertEqual(data["configurations"]["P2"]["median_resume_seconds"], 4.5)
        self.assertEqual(data["configurations"]["P4"]["median_friction_score"], 2.0)

    def test_knowledge_propose_from_board_with_evidence_and_dirty_check(self):
        rc, _, _ = self.cli("init", "--apply")
        self.assertEqual(rc, 0)
        self.commit()

        rc, t_out, _ = self.cli("task", "new", "Board proposal task")
        self.assertEqual(rc, 0)
        tid = json.loads(t_out)["id"]

        rc, b_out, _ = self.cli(
            "task", "board", "post",
            "--task", tid, "--role", "architect", "--kind", "decision",
            "--topic", "api", "--evidence", "src/service.py:1",
            "Keep add signature stable",
        )
        self.assertEqual(rc, 0)
        bid = json.loads(b_out)["id"]

        # Propose from TASK-XXX:B-YYY while clean -> captures source_path, invalidate_on, observed_sha
        rc, kp_out, _ = self.cli("knowledge", "propose", "--from", f"{tid}:{bid}")
        self.assertEqual(rc, 0)
        kp = json.loads(kp_out)
        self.assertEqual(kp["source_path"], "src/service.py")
        self.assertEqual(kp["source_line"], 1)
        self.assertIn("src/service.py", kp["invalidate_on"])
        self.assertIsNotNone(kp["observed_sha"])

        rc, chk_out, _ = self.cli("knowledge", "proposal", "check", kp["id"], "--confirm-on-head")
        self.assertEqual(rc, 0)
        chk = json.loads(chk_out)
        self.assertTrue(chk["approval_valid"])

        rc, pub_out, _ = self.cli(
            "knowledge", "publish", kp["id"],
            "--expected-revision", str(chk["proposal"]["revision"]),
            "--team", str(TEAM), "--apply",
        )
        self.assertEqual(rc, 0)
        self.assertTrue((self.root / KNOWLEDGE).is_file())

        # Propose from board while evidence file is dirty -> observed_sha must be None (yields unknown, never valid)
        self.add("src/service.py", "def add(a, b):\n    return a + b + 1\n")
        rc, kp2_out, _ = self.cli("knowledge", "propose", "--from", f"{tid}:{bid}")
        self.assertEqual(rc, 0)
        kp2 = json.loads(kp2_out)
        self.assertIsNone(kp2["observed_sha"])
        rc, chk2_out, _ = self.cli("knowledge", "proposal", "check", kp2["id"], "--confirm-on-head")
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(chk2_out)["freshness"]["freshness"], "unknown")


if __name__ == "__main__":
    unittest.main()
