import json, os, tempfile, unittest
from pathlib import Path
from unittest.mock import patch

from aigov import context, knowledge, memory, storage, tasks, workspace
from aigov.common import ConflictError, Error, git

SECRET_SAMPLE = "ghp_" + "A" * 36


class V04Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "repo"
        self.root.mkdir()
        git(self.root, "init", "-b", "main")
        git(self.root, "config", "user.email", "test@example.invalid")
        git(self.root, "config", "user.name", "Test")
        (self.root / "src").mkdir()
        (self.root / "src" / "auth.py").write_text("def verify():\n    return True\n", encoding="utf-8")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-m", "initial")
        self.env = patch.dict(
            os.environ,
            {"XDG_CONFIG_HOME": str(Path(self.tmp.name) / "cfg"), "XDG_DATA_HOME": str(Path(self.tmp.name) / "data")},
        )
        self.env.start()
        self.ddir = workspace.clone_data_dir(self.root)
        self.db = storage.SQLiteManager(self.ddir / "state.db", repo_root=self.root)
        self.gdb = storage.SQLiteManager(workspace.global_data_dir(repo_root_path=self.root) / "global.db", repo_root=self.root)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_c07_freshness_four_states_and_revalidate_preserves_observed_sha(self):
        # 1. not_applicable (global / preference)
        m_glob = memory.add_memory(self.gdb, "global", "preference", "Prefer concise diffs")
        self.assertEqual(knowledge.verify_freshness(m_glob, self.root, scope="global")["freshness"], "not_applicable")

        # 2. valid (committed anchor, clean working tree, invalidate_on set)
        m_val = memory.add_memory(
            self.db, "project", "pattern", "Auth checks live in src/auth.py",
            root=self.root, source="src/auth.py:1", invalidate_on=["src/auth.py"],
        )
        orig_obs = m_val["observed_sha"]
        self.assertIsNotNone(orig_obs)
        self.assertEqual(knowledge.verify_freshness(m_val, self.root)["freshness"], "valid")

        # 3. stale (dirty uncommitted change)
        (self.root / "src" / "auth.py").write_text("def verify():\n    return False\n", encoding="utf-8")
        self.assertEqual(knowledge.verify_freshness(m_val, self.root)["freshness"], "stale")

        # 4. unknown (observed on uncommitted file -> observed_sha is None)
        m_unc = memory.add_memory(
            self.db, "project", "fact", "Observed while dirty",
            root=self.root, source="src/auth.py:1", invalidate_on=["src/auth.py"],
        )
        self.assertIsNone(m_unc["observed_sha"])
        self.assertEqual(knowledge.verify_freshness(m_unc, self.root)["freshness"], "unknown")

        # Commit change -> still stale until human revalidation
        git(self.root, "add", "-A")
        git(self.root, "commit", "-m", "modify auth")
        self.assertEqual(knowledge.verify_freshness(m_val, self.root)["freshness"], "stale")

        # Revalidate keeps observed_sha intact and updates verified_sha = HEAD
        m_rev = memory.revalidate_memory(self.db, "project", m_val["id"], expected_revision=1, root=self.root)
        self.assertEqual(m_rev["observed_sha"], orig_obs)
        self.assertIsNotNone(m_rev["verified_sha"])
        self.assertNotEqual(m_rev["verified_sha"], orig_obs)
        self.assertEqual(knowledge.verify_freshness(m_rev, self.root)["freshness"], "valid")

        # Stale on rename (committed --no-renames catches old path)
        git(self.root, "mv", "src/auth.py", "src/auth_v2.py")
        git(self.root, "commit", "-m", "rename auth")
        self.assertEqual(knowledge.verify_freshness(m_rev, self.root)["freshness"], "stale")

        # unknown when commit unavailable (simulated shallow clone SHA)
        m_shallow = {**m_rev, "verified_sha": "f" * 40}
        self.assertEqual(knowledge.verify_freshness(m_shallow, self.root)["freshness"], "unknown")

        # unknown when invalidate_on empty and no source_path
        m_no_proof = {**m_rev, "invalidate_on": [], "source_path": None}
        self.assertEqual(knowledge.verify_freshness(m_no_proof, self.root)["freshness"], "unknown")

    def test_memory_search_filters_and_revision_conflict(self):
        t = tasks.create_task(self.db, self.root, "Mem task")
        m_cand = memory.add_memory(
            self.db, "task", "fact", "candidate widget note",
            root=self.root, task_id=t["id"], source="src/auth.py", invalidate_on=["src/auth.py"], status="candidate",
        )
        m_act = memory.add_memory(
            self.db, "task", "fact", "active widget note",
            root=self.root, task_id=t["id"], source="src/auth.py", invalidate_on=["src/auth.py"], status="active",
        )
        entries = memory.list_memories(self.db, "task", task_id=t["id"])
        default_res = memory.search_memories(entries, "widget", repo_root=self.root)
        self.assertEqual([r["id"] for r in default_res], [m_act["id"]])
        with_cand = memory.search_memories(entries, "widget", repo_root=self.root, include_candidates=True)
        self.assertEqual(len(with_cand), 2)

        # Forget with wrong revision -> ConflictError
        with self.assertRaises(ConflictError):
            memory.forget_memory(self.db, "task", m_cand["id"], expected_revision=99, task_id=t["id"])
        memory.forget_memory(self.db, "task", m_cand["id"], expected_revision=1, task_id=t["id"])
        self.assertEqual(len(memory.list_memories(self.db, "task", task_id=t["id"])), 1)

    def test_c09_context_provider_bounded_utf8_pagination(self):
        entries = [
            {"id": f"M-{i:03d}", "kind": "fact", "status": "active", "freshness": "valid", "content": ("éàç€ " * 600)}
            for i in range(6)
        ]
        p1 = context.build_bounded_response("memory", entries, max_bytes=1800, cursor=None)
        raw1 = (json.dumps(p1, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
        self.assertLessEqual(len(raw1), 1800)
        self.assertEqual(p1["banner"], context.BANNER)
        self.assertTrue(p1["truncated"])
        self.assertIsNotNone(p1["next_cursor"])
        # Confirm valid UTF-8 and valid JSON roundtrip
        parsed = json.loads(raw1.decode("utf-8"))
        self.assertEqual(parsed["section"], "memory")

        # Drain pagination completely
        seen_ids = [it["id"] for it in p1["items"]]
        cur = p1["next_cursor"]
        while cur:
            pn = context.build_bounded_response("memory", entries, max_bytes=1800, cursor=cur)
            raw_n = (json.dumps(pn, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
            self.assertLessEqual(len(raw_n), 1800)
            seen_ids.extend(it["id"] for it in pn["items"])
            cur = pn["next_cursor"]
        self.assertEqual(seen_ids, [e["id"] for e in entries])

    def test_secrets_and_hidden_unicode_blocked_write_and_read(self):
        with self.assertRaises(Error):
            memory.add_memory(self.db, "project", "fact", f"Leak {SECRET_SAMPLE}", root=self.root)
        with self.assertRaises(Error):
            memory.add_memory(self.db, "project", "fact", "Bad <!-- hidden -->", root=self.root)
        with self.assertRaises(Error):
            memory.add_memory(self.db, "project", "fact", "Bad\u200bzero-width", root=self.root)
        with self.assertRaises(Error):
            memory.add_memory(self.db, "project", "fact", "Ref env", root=self.root, source=".env")

        # Tamper directly in DB -> read MUST reject too (Invariant 5: write AND read enforcement)
        m = memory.add_memory(self.db, "project", "fact", "clean", root=self.root)
        with self.db.write_tx() as conn:
            conn.execute("UPDATE personal_memory SET content=? WHERE id=?", (f"tampered {SECRET_SAMPLE}", m["id"]))
        with self.assertRaises(Error):
            memory.get_memory(self.db, "project", m["id"])

        # SafeJSONStore enforces on read too
        jp = Path(self.tmp.name) / "store.json"
        storage.SafeJSONStore.write_json(jp, {"ok": "hello"})
        jp.write_text(json.dumps({"leak": SECRET_SAMPLE}), encoding="utf-8")
        with self.assertRaises(Error):
            storage.SafeJSONStore.read_json(jp)

    def test_share_m3_across_clones_opt_in_only_and_tasks_isolated(self):
        # Create two clones sharing the same origin URL
        origin = Path(self.tmp.name) / "origin.git"
        git(self.tmp.name, "init", "--bare", str(origin))
        c1 = Path(self.tmp.name) / "clone1"
        c2 = Path(self.tmp.name) / "clone2"
        git(self.tmp.name, "clone", str(origin), str(c1))
        git(self.tmp.name, "clone", str(origin), str(c2))
        for c in (c1, c2):
            git(c, "config", "user.email", "test@example.invalid")
            git(c, "config", "user.name", "Test")
        (c1 / "f.py").write_text("x = 1\n", encoding="utf-8")
        git(c1, "add", "-A")
        git(c1, "commit", "-m", "init")
        git(c1, "push", "-u", "origin", "HEAD")
        git(c2, "pull")

        from aigov.cli import main
        import contextlib, io

        # Default (share_m3_across_clones=false): M3 memories are isolated between clones
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["memory", "--repo", str(c1), "add", "--scope", "project", "--kind", "pattern", "isolated note"]), 0)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["memory", "--repo", str(c2), "list", "--scope", "project"]), 0)
        self.assertEqual(json.loads(buf.getvalue())["memories"], [])

        # Enable opt-in share_m3_across_clones=true: M3 shared, tasks STILL strictly isolated
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["workspace", "config", "set", "share_m3_across_clones", "true", "--global"]), 0)
            self.assertEqual(main(["memory", "--repo", str(c1), "add", "--scope", "project", "--kind", "pattern", "shared note"]), 0)
            self.assertEqual(main(["task", "--repo", str(c1), "new", "Clone1 private task"]), 0)
        buf_m = io.StringIO()
        buf_t = io.StringIO()
        with contextlib.redirect_stdout(buf_m), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["memory", "--repo", str(c2), "list", "--scope", "project"]), 0)
        with contextlib.redirect_stdout(buf_t), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["task", "--repo", str(c2), "list"]), 0)
        self.assertEqual([m["content"] for m in json.loads(buf_m.getvalue())["memories"]], ["shared note"])
        self.assertEqual(json.loads(buf_t.getvalue())["tasks"], [])


if __name__ == "__main__":
    unittest.main()
