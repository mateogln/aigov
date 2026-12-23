import multiprocessing, os, tempfile, unittest
from pathlib import Path
from unittest.mock import patch

from aigov import storage, tasks, workspace
from aigov.common import ConflictError, Error, git

def _race_assign(args):
    db_path, task_id, mission_id, agent = args
    db = storage.SQLiteManager(Path(db_path))
    try:
        tasks.assign_mission(db, task_id, mission_id, expected_revision=1, assigned_to=agent)
        return "won"
    except ConflictError:
        return "conflict"


class V05Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "repo"
        self.root.mkdir()
        git(self.root, "init", "-b", "main")
        git(self.root, "config", "user.email", "test@example.invalid")
        git(self.root, "config", "user.name", "Test")
        (self.root / "src").mkdir()
        (self.root / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
        (self.root / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-m", "init")
        self.env = patch.dict(
            os.environ,
            {"XDG_CONFIG_HOME": str(Path(self.tmp.name) / "cfg"), "XDG_DATA_HOME": str(Path(self.tmp.name) / "data")},
        )
        self.env.start()
        self.ddir = workspace.clone_data_dir(self.root)
        self.db = storage.SQLiteManager(self.ddir / "state.db", repo_root=self.root)
        self.task = tasks.create_task(self.db, self.root, "Multi-agent task", extensions=["builtin/multi_agent"])

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_c10_mission_8_states_and_never_auto_accepted(self):
        m = tasks.create_mission(
            self.db, self.root, self.task["id"], "implementer", "Update module a",
            read_scope=["src/**"], write_scope=["src/a.py"], acceptance_criteria=["tests pass"],
        )
        self.assertEqual(m["status"], "created")
        # Cannot integrate before acceptance
        with self.assertRaises(Error):
            tasks.integrate_mission(self.db, self.task["id"], m["id"], expected_revision=1)
        m = tasks.assign_mission(self.db, self.task["id"], m["id"], expected_revision=1, assigned_to="agent-1", session_id="s1")
        self.assertEqual(m["status"], "assigned")
        m = tasks.start_mission(self.db, self.task["id"], m["id"], expected_revision=m["revision"])
        self.assertEqual(m["status"], "running")
        m = tasks.report_mission(self.db, self.task["id"], m["id"], expected_revision=m["revision"], summary="done", evidence=["src/a.py:1"])
        # Reported NEVER auto-accepts or integrates
        self.assertEqual(m["status"], "reported")
        with self.assertRaises(Error):
            tasks.integrate_mission(self.db, self.task["id"], m["id"], expected_revision=m["revision"])
        # Reject -> re-assign -> report -> accept -> integrate
        m = tasks.review_mission(self.db, self.task["id"], m["id"], expected_revision=m["revision"], accept=False, reason="missing edge case")
        self.assertEqual(m["status"], "rejected")
        m = tasks.assign_mission(self.db, self.task["id"], m["id"], expected_revision=m["revision"], assigned_to="agent-2")
        m = tasks.report_mission(self.db, self.task["id"], m["id"], expected_revision=m["revision"], summary="fixed")
        m = tasks.review_mission(self.db, self.task["id"], m["id"], expected_revision=m["revision"], accept=True, reason="verified")
        self.assertEqual(m["status"], "accepted")
        sha = git(self.root, "rev-parse", "HEAD").decode().strip()
        m = tasks.integrate_mission(self.db, self.task["id"], m["id"], expected_revision=m["revision"], sha=sha)
        self.assertEqual(m["status"], "integrated")
        # Terminal cannot abandon
        with self.assertRaises(Error):
            tasks.abandon_mission(self.db, self.task["id"], m["id"], expected_revision=m["revision"])

    def test_c10_concurrent_assign_exactly_one_wins(self):
        m = tasks.create_mission(self.db, self.root, self.task["id"], "implementer", "Race me")
        db_path = str(self.ddir / "state.db")
        with multiprocessing.Pool(2) as pool:
            outcomes = pool.map(_race_assign, [(db_path, self.task["id"], m["id"], "a1"), (db_path, self.task["id"], m["id"], "a2")])
        self.assertEqual(sorted(outcomes), ["conflict", "won"])

    def test_c10_conflicts_scope_actual_diff_out_of_scope_and_worktree_cleanup(self):
        m1 = tasks.create_mission(self.db, self.root, self.task["id"], "implementer", "Edit a", write_scope=["src/a.py"])
        m2 = tasks.create_mission(self.db, self.root, self.task["id"], "implementer", "Edit b", write_scope=["src/b.py"])
        wt1 = tasks.create_task_worktree(self.db, self.ddir, self.root, self.task["id"], "slot-a", mission_id=m1["id"])
        wt2 = tasks.create_task_worktree(self.db, self.ddir, self.root, self.task["id"], "slot-b", mission_id=m2["id"])
        self.assertEqual(len(tasks.list_task_worktrees(self.db, self.task["id"])), 2)

        # Clean scopes initially -> no conflicts
        self.assertFalse(tasks.mission_conflicts(self.db, self.task["id"])["has_conflicts"])

        # m1 edits src/b.py (out-of-scope) AND m2 edits src/b.py -> both actual overlap & out-of-scope detected!
        (Path(wt1["path"]) / "src" / "b.py").write_text("b = 10\n", encoding="utf-8")
        (Path(wt2["path"]) / "src" / "b.py").write_text("b = 20\n", encoding="utf-8")
        conf = tasks.mission_conflicts(self.db, self.task["id"])
        self.assertTrue(conf["has_conflicts"])
        self.assertTrue(conf["actual_diff_overlaps"])
        self.assertTrue(conf["out_of_scope_edits"])

        # Worktree clean MUST refuse while dirty/untracked
        (Path(wt1["path"]) / "untracked.txt").write_text("wip\n", encoding="utf-8")
        with self.assertRaises(Error) as ctx:
            tasks.clean_task_worktree(self.db, self.root, self.task["id"], "slot-a")
        self.assertIn("untracked", str(ctx.exception))

        # Commit on branch -> still unmerged into main -> MUST refuse without --force
        git(wt1["path"], "add", "-A")
        git(wt1["path"], "commit", "-m", "wip branch")
        with self.assertRaises(Error) as ctx2:
            tasks.clean_task_worktree(self.db, self.root, self.task["id"], "slot-a", target_branch="main")
        self.assertIn("not merged", str(ctx2.exception))

        # Attach active mission -> still MUST refuse without --force even after merge
        git(self.root, "merge", "--no-ff", wt1["branch"], "-m", "merge slot-a")
        m1_cur = tasks.list_missions(self.db, self.task["id"])[0]
        tasks.assign_mission(self.db, self.task["id"], m1_cur["id"], expected_revision=m1_cur["revision"], assigned_to="agent-1")
        with self.assertRaises(Error) as ctx3:
            tasks.clean_task_worktree(self.db, self.root, self.task["id"], "slot-a", target_branch="main")
        self.assertIn("active mission", str(ctx3.exception))

        # Force cleanup succeeds AND emits GC warning with last SHA
        res = tasks.clean_task_worktree(self.db, self.root, self.task["id"], "slot-a", target_branch="main", force=True)
        self.assertTrue(res["forced"])
        self.assertIsNotNone(res["last_sha"])
        self.assertIn("garbage collection", res["warning"])

        # Clean unmodified merged slot-b without force succeeds (restore b.py first)
        (Path(wt2["path"]) / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
        res2 = tasks.clean_task_worktree(self.db, self.root, self.task["id"], "slot-b", target_branch="main")
        self.assertFalse(res2["forced"])

    def test_board_m4_post_and_read_filters(self):
        tasks.post_board(self.db, self.task["id"], "architect", "decision", "storage", "Use SQLite WAL", evidence=["src/a.py:1"])
        tasks.post_board(self.db, self.task["id"], "tester", "blocker", "ci", "Flaky test X")
        decs = tasks.read_board(self.db, self.task["id"], kind="decision")
        self.assertEqual(len(decs), 1)
        self.assertEqual(decs[0]["topic"], "storage")


if __name__ == "__main__":
    unittest.main()
