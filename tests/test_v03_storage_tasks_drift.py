import contextlib, io, json, multiprocessing, os, stat, tempfile, unittest
from pathlib import Path
from unittest.mock import patch

from aigov import storage, tasks, workspace
from aigov.cli import main
from aigov.common import ConflictError, Error, git

TEAM = Path(__file__).resolve().parents[1] / "team" / "policy.json"


def _mp_create_task(args):
    db_path, n = args
    db = storage.SQLiteManager(Path(db_path))
    for i in range(n):
        with db.write_tx() as conn:
            tid = db.next_id(conn, "TASK")
            conn.execute(
                """INSERT INTO tasks(
                    id, title, objective, status, revision,
                    domain_workflow, extensions_json, composed_workflow_json, workflow_digest,
                    created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (tid, f"t-{i}", "", "pending", 1, "builtin/quick", "[]", "{}", "0" * 64, "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
            )
    return n


class V03Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "repo"
        self.root.mkdir()
        git(self.root, "init", "-b", "main")
        git(self.root, "config", "user.email", "test@example.invalid")
        git(self.root, "config", "user.name", "Test")
        (self.root / "app.py").write_text("x = 1\n", encoding="utf-8")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-m", "initial")
        self.cfg_dir = Path(self.tmp.name) / "cfg"
        self.data_dir = Path(self.tmp.name) / "data"
        self.env = patch.dict(
            os.environ,
            {"XDG_CONFIG_HOME": str(self.cfg_dir), "XDG_DATA_HOME": str(self.data_dir)},
        )
        self.env.start()
        self.ddir = workspace.clone_data_dir(self.root)
        self.db = storage.SQLiteManager(self.ddir / "state.db", repo_root=self.root)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_c03_network_fs_refused_and_permissions_0600_and_backup(self):
        # Simulate NFS mount detection
        with patch.object(storage, "_detect_mount_fstype", return_value="nfs4"):
            with self.assertRaises(Error) as ctx:
                storage.SQLiteManager(Path(self.tmp.name) / "nfs_test" / "state.db")
            self.assertIn("nfs4", str(ctx.exception))

        # Permissions 0o700 dir / 0o600 db file
        self.assertEqual(stat.S_IMODE(self.ddir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.ddir / "state.db").stat().st_mode), 0o600)

        # Safe backup
        tasks.create_task(self.db, self.root, "Backup me")
        bpath = Path(self.tmp.name) / "backup.db"
        self.db.backup(bpath)
        self.assertTrue(bpath.is_file())
        self.assertEqual(stat.S_IMODE(bpath.stat().st_mode), 0o600)
        bmgr = storage.SQLiteManager(bpath)
        self.assertEqual(len(tasks.list_tasks(bmgr)), 1)

    def test_c03_four_process_concurrency(self):
        db_path = str(self.ddir / "state.db")
        with multiprocessing.Pool(4) as pool:
            pool.map(_mp_create_task, [(db_path, 10) for _ in range(4)])
        self.assertEqual(len(tasks.list_tasks(self.db)), 40)

    def test_c04_session_isolation_and_revision_conflicts(self):
        t_a = tasks.create_task(self.db, self.root, "Task A")
        t_b = tasks.create_task(self.db, self.root, "Task B")
        tasks.bind_workspace_read_only(self.db, self.root, t_a["id"])

        # Reading via workspace_bindings works
        self.assertEqual(tasks.resolve_task_id(self.db, self.root, for_write=False), t_a["id"])
        # Writing via workspace_bindings alone MUST fail (code 2)
        with self.assertRaises(Error):
            tasks.resolve_task_id(self.db, self.root, for_write=True)
        # Writing via unqualified AIGOV_TASK_ID MUST fail
        with patch.dict(os.environ, {"AIGOV_TASK_ID": t_b["id"]}):
            with self.assertRaises(Error):
                tasks.resolve_task_id(self.db, self.root, for_write=True, env_task_id_qualified=False)
            self.assertEqual(tasks.resolve_task_id(self.db, self.root, for_write=True, env_task_id_qualified=True), t_b["id"])

        # Optimistic concurrency conflict returns exit code 1 via CLI
        t1 = tasks.transition_task(self.db, self.ddir, t_a["id"], "running", expected_revision=1)
        self.assertEqual(t1["revision"], 2)
        with self.assertRaises(ConflictError) as ctx:
            tasks.transition_task(self.db, self.ddir, t_a["id"], "paused", expected_revision=1)
        self.assertEqual(ctx.exception.exit_code, 1)
        self.assertEqual(ctx.exception.current, 2)

        # CLI conflict returns 1 and JSON payload
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            rc = main(["task", "--repo", str(self.root), "transition", "paused", "--task", t_a["id"], "--expected-revision", "1"])
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(buf.getvalue())["error"], "revision_conflict")

        # Projection guards stale revision
        proj_path = self.ddir / "tasks" / t_a["id"] / "state.md"
        self.assertIn(f"<!-- aigov-revision: 2 -->", proj_path.read_text(encoding="utf-8"))
        wrote_stale = self.db.write_projection_if_current(
            self.ddir / "tasks" / t_a["id"] / ".projection.lock",
            proj_path, b"stale", t_a["id"], expected_revision=1,
        )
        self.assertFalse(wrote_stale)
        self.assertIn(f"<!-- aigov-revision: 2 -->", proj_path.read_text(encoding="utf-8"))

    def test_c08_workflow_recompose_and_all_6_drift_states(self):
        t = tasks.create_task(self.db, self.root, "Long task", workflow_id="builtin/feature", extensions=["builtin/checkpointing"])
        t = tasks.mark_node_completed(self.db, t["id"], "discover", expected_revision=1)
        # Recompose preserves completed evidence and marks needs_recheck
        t = tasks.recompose_task_workflow(self.db, self.ddir, t["id"], expected_revision=2, new_domain="builtin/debug", add_ext="builtin/long_running")
        self.assertIn("discover", t["needs_recheck_nodes"])
        self.assertIn("builtin/checkpointing", t["extensions"])

        # Valid lifecycle pending -> running -> completed, then reopen requires reason
        with self.assertRaises(Error):
            tasks.transition_task(self.db, self.ddir, t["id"], "completed", expected_revision=t["revision"])
        t = tasks.transition_task(self.db, self.ddir, t["id"], "running", expected_revision=t["revision"])
        t = tasks.transition_task(self.db, self.ddir, t["id"], "completed", expected_revision=t["revision"])
        with self.assertRaises(Error):
            tasks.transition_task(self.db, self.ddir, t["id"], "running", expected_revision=t["revision"])
        t = tasks.transition_task(self.db, self.ddir, t["id"], "running", expected_revision=t["revision"], reason="found regression")

        # 1. unverifiable (no checkpoint)
        self.assertEqual(tasks.resume_task(self.db, self.root, t["id"])["drift"]["drift"], "unverifiable")

        # 2. identical
        t, cp = tasks.create_checkpoint(self.db, self.ddir, self.root, t["id"], "clean state", expected_revision=t["revision"])
        self.assertEqual(cp["coverage_status"], "complete")
        self.assertEqual(tasks.resume_task(self.db, self.root, t["id"])["drift"]["drift"], "identical")

        # 3. dirty
        (self.root / "app.py").write_text("x = 2\n", encoding="utf-8")
        self.assertEqual(tasks.resume_task(self.db, self.root, t["id"])["drift"]["drift"], "dirty")

        # 4. descendant
        git(self.root, "add", "app.py")
        git(self.root, "commit", "-m", "advance")
        res_desc = tasks.resume_task(self.db, self.root, t["id"])["drift"]
        self.assertEqual(res_desc["drift"], "descendant")

        # 5. diverged (branch change)
        git(self.root, "checkout", "-q", "-b", "other")
        self.assertEqual(tasks.resume_task(self.db, self.root, t["id"])["drift"]["drift"], "diverged")

        # 6. partial_match (oversized file > 2 MiB omitted -> NEVER identical)
        git(self.root, "checkout", "-q", "main")
        (self.root / "big.bin").write_bytes(b"a" * 2_000_001)
        t, cp_part = tasks.create_checkpoint(
            self.db, self.ddir, self.root, t["id"], "partial cp",
            expected_revision=t["revision"],
        )
        self.assertEqual(cp_part["coverage_status"], "partial")
        self.assertEqual(tasks.resume_task(self.db, self.root, t["id"])["drift"]["drift"], "partial_match")

        # 7. Committing a previously dirty checkpoint cleanly yields 'descendant'
        (self.root / "big.bin").unlink()
        (self.root / "app.py").write_text("x = 3\n", encoding="utf-8")
        t, cp_dirty = tasks.create_checkpoint(
            self.db, self.ddir, self.root, t["id"], "dirty cp",
            expected_revision=t["revision"],
        )
        self.assertTrue(cp_dirty["dirty_paths"])
        git(self.root, "add", "app.py")
        git(self.root, "commit", "-m", "commit dirty checkpoint")
        self.assertEqual(tasks.resume_task(self.db, self.root, t["id"])["drift"]["drift"], "descendant")

    def test_task_dependency_cycle_refused(self):
        t1 = tasks.create_task(self.db, self.root, "One")
        t2 = tasks.create_task(self.db, self.root, "Two", depends_on=[t1["id"]])
        with self.assertRaises(Error):
            tasks.add_task_dependency(self.db, t1["id"], t2["id"])


if __name__ == "__main__":
    unittest.main()
