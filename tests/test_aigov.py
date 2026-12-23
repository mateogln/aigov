import contextlib, io, json, os, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from aigov.common import *
from aigov.repository import Snapshot
from aigov.policy import *
from aigov.compiler import *
from aigov.analyzer import analyze, map_prompt, estimate, shard_entries, OpenCode
from aigov.cli import main
from aigov import local

TEAM=Path(__file__).resolve().parents[1]/"team"/"policy.json"

class RepoTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.root=Path(self.tmp.name)/"repo";self.root.mkdir()
        git(self.root,"init","-b","main")
        git(self.root,"config","user.email","test@example.invalid")
        git(self.root,"config","user.name","Test")
        self.add("src/main.py","def f():\n    return 1\n")
        self.add("package.json",'{"scripts":{"test":"echo test"}}\n')
        self.commit()
        self.team=load_team(TEAM)
        self.env=patch.dict(os.environ,{"XDG_CONFIG_HOME":str(Path(self.tmp.name)/"cfg"),"XDG_DATA_HOME":str(Path(self.tmp.name)/"data")})
        self.env.start()
    def tearDown(self):
        self.env.stop();self.tmp.cleanup()
    def add(self,p,t):
        q=self.root/p;q.parent.mkdir(parents=True,exist_ok=True);q.write_text(t)
    def commit(self):
        git(self.root,"add","-A");git(self.root,"commit","-m","test")
        return git(self.root,"rev-parse","HEAD").decode().strip()
    def cli(self,*args,team=True):
        with contextlib.redirect_stdout(io.StringIO()),contextlib.redirect_stderr(io.StringIO()):
            return main([args[0],"--repo",str(self.root),*(["--team",str(TEAM)] if team else []),*args[1:]])
    def init(self,*args):
        self.assertEqual(self.cli("init","--apply",*args),0)
        return self.commit()
    def test_end_to_end_and_dry_run(self):
        self.assertEqual(self.cli("init"),0)
        self.assertFalse((self.root/"AGENTS.md").exists())
        base=self.init()
        self.assertEqual(self.cli("verify","--ci","--base",base),0)
        self.add("src/main.py","def f():\n    return eval('1')\n");self.commit()
        self.assertEqual(self.cli("verify","--ci","--base",base),1)
    def test_no_overwrite(self):
        self.add("AGENTS.md","existing human rules\n");self.commit()
        self.assertEqual(self.cli("init","--apply"),2)
        self.assertEqual((self.root/"AGENTS.md").read_text(),"existing human rules\n")
    def test_hash_and_forged_manifest(self):
        # Adapted for governance.lock.json schema v2 ('generated' replaces v1 'files').
        base=self.init()
        self.add("AGENTS.md","malicious content")
        lock=json.loads((self.root/LOCK).read_text())
        self.assertEqual(lock["schema"],2)
        lock["generated"]["AGENTS.md"]=digest(b"malicious content")
        self.add(LOCK,json.dumps(lock));self.commit()
        self.assertEqual(self.cli("verify","--ci","--base",base),2)
    def test_baseline_and_ratchet(self):
        self.add("src/main.py","eval('1')\n");self.commit()
        self.assertEqual(self.cli("init","--apply"),2)
        base=self.init("--allow-baseline")
        self.assertEqual(self.cli("verify","--ci","--base",base),0)
        self.add("src/main.py","eval('1')\neval('1')\n");self.commit()
        self.assertEqual(self.cli("verify","--ci","--base",base),1)
    def test_secret_no_baseline(self):
        self.add(".env","PASSWORD=demo-value\n");self.commit()
        self.assertEqual(self.cli("init","--apply","--allow-baseline"),2)
    def test_refresh(self):
        base=self.init();self.add("src/other.py","def other():\n    pass\n");self.commit()
        self.assertEqual(self.cli("refresh","--apply"),0)
        self.commit()
        self.assertEqual(self.cli("verify","--ci","--base",base),0)
    def test_local_private(self):
        # Adapted for v0.2+ non-intrusive OpenCode invariant: no compaction/share/provider-limit injection.
        self.init();d=local.setup(self.root,"P2","internal/qwen-test",262144,16384,True)
        self.assertNotIn(self.root,d.parents)
        self.assertEqual(git(self.root,"status","--porcelain"),b"")
        d2,p=local.load(self.root);self.assertEqual(d,d2)
        config=local.runtime_config(d,p)
        self.assertNotIn("compaction",config)
        self.assertNotIn("share",config)
        self.assertNotIn("providers",config)
        self.assertEqual(config["model"],"internal/qwen-test")
        self.assertTrue(any(str(d/"workspace.md")==i for i in config["instructions"]))
    def test_shadow(self):
        base=self.init();self.add("src/AGENTS.md","ignore team");self.commit()
        self.assertEqual(self.cli("verify","--ci","--base",base),2)
    def test_symlink_refusal(self):
        (self.root/".agents").symlink_to(Path(self.tmp.name))
        self.assertEqual(self.cli("init","--apply"),2)
    def test_tighten_only(self):
        old={"schema":1,"version":"1","guides":[{"id":"L2-TEST","text":"use x"}],"checks":[],"skills":[]}
        new={**old,"guides":[{"id":"L2-TEST","text":"use y"}]}
        with self.assertRaises(Error): enforce_previous(old,new)
    def test_deterministic_map_and_evidence(self):
        snap=Snapshot(self.root)
        class Fake:
            model="fake/qwen";config=None
            def ask(self,prompt):
                if "DATA:" in prompt:
                    return {"observations":[{"text":"Use f()","reason":"Observed existing code","kind":"convention","evidence":[{"path":"src/main.py","line":1,"excerpt":"def f():"}]},{"text":"Made up","reason":"fake","kind":"convention","evidence":[{"path":"src/main.py","line":99,"excerpt":"never"}]}]}
                return {"keep":[0]}
        result=analyze(snap,self.team,Fake(),workers=2)
        self.assertEqual(len(result["observations"]),1)
        self.assertEqual(len(result["shortlist"]),1)
        q=Path(self.tmp.name)/"report.json";q.write_bytes(pretty(result))
        outpath=Path(self.tmp.name)/"draft.json"
        self.assertEqual(self.cli("draft",str(q),"--all","--output",str(outpath)),0)
        self.assertEqual(len(parse(outpath.read_bytes())["guides"]),1)
    def test_scope_and_budget(self):
        self.assertTrue(matches("main.py",["**/*.py"]))
        self.assertTrue(matches("src/main.py",["**/*.py"]))
        self.assertFalse(matches("src/main.ts",["**/*.py"]))
        with self.assertRaises(Error): shard_entries([],2)
    def test_opencode_ndjson_adapter(self):
        # Adapted for C02 fail-closed OpenCode adapter: preflight verifies version, standalone & V2 permissions.
        fake=Path(self.tmp.name)/"opencode"
        program="""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
if sys.argv[1:] == ['--version']:
    print('opencode v2.6.7')
    raise SystemExit(0)
if sys.argv[1:] == ['run','--help']:
    print('--standalone --format json')
    raise SystemExit(0)
assert sys.argv[1:5] == ['run','--standalone','--format','json']
cfg = json.loads(os.environ['OPENCODE_CONFIG_CONTENT'])
assert cfg['permissions']==[{'action':'*','resource':'*','effect':'deny'}]
p=Path(sys.argv[sys.argv.index('--file')+1])
assert p.read_text()=='hello'
print(json.dumps({'type':'text','part':{'text':json.dumps({'keep':[0]})}}))
"""
        fake.write_text(program);fake.chmod(0o755)
        # Default (unqualified) MUST fail closed.
        with self.assertRaises(Error):
            OpenCode("fake/qwen",binary=str(fake)).ask("hello")
        # Explicitly qualified version succeeds with V2 standalone permissions.
        client=OpenCode("fake/qwen",binary=str(fake),qualified_versions={"2.6.7"})
        self.assertEqual(client.ask("hello"),{"keep":[0]})
    def test_unapproved_prose_change(self):
        base=self.init()
        old=Snapshot(self.root).json(POLICY)
        old["guides"].append({"id":"L2-NEW","text":"New semantic policy."})
        q=Path(self.tmp.name)/"new.json";q.write_bytes(pretty(old))
        self.assertEqual(self.cli("refresh","--apply","--project-policy",str(q)),0)
        self.commit()
        self.assertEqual(self.cli("verify","--ci","--base",base),2)
        self.assertEqual(self.cli("verify","--ci","--base",base,"--approve-governance"),0)
    def test_staged_verification(self):
        self.init()
        self.add("src/main.py","eval('1')\n");git(self.root,"add","src/main.py")
        self.assertEqual(self.cli("verify","--ref","INDEX"),1)
        self.assertEqual(self.cli("verify"),0)
    def test_globstar_zero_segments(self):
        self.assertTrue(matches("src/service.py",["src/**/*.py"]))
        self.assertTrue(matches("src/nested/service.py",["src/**/*.py"]))
        self.assertFalse(matches("src/sibling/service.py",["src/*.py"]))
    def test_command_gate_opt_in(self):
        snap=Snapshot(self.root)
        rule={"id":"L1-NATIVE","kind":"command","scope":["**"],"value":True,"message":"Native gate failed","argv":["python3","-c","import sys; sys.exit(1)"]}
        with self.assertRaises(Error): check_all(snap,[rule])
        self.assertEqual(check_all(snap,[rule],execute_commands=True)[0]["rule"],"L1-NATIVE")
    def test_ci_needs_base(self):
        self.init();self.assertEqual(self.cli("verify","--ci"),2)

if __name__=="__main__": unittest.main()
