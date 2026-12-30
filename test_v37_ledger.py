"""No Jianying client, credentials or network. A bridge stub and portable child processes."""
from pathlib import Path
import sys
import os
import tempfile
import json
import subprocess
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))
if len(sys.argv)>1 and sys.argv[1]=="worker":
    from local_jianying_mcp import native_bridge as nb
    key = sys.argv[2]
    saved = nb._save_export_record(key,{"signature":"abc","pid":100,"job_id":str(os.getpid())},reserve=True)
    print(int(saved))
    sys.exit(0)

run = tempfile.TemporaryDirectory(prefix="jy37-多端 ")
home = Path(run.name).resolve()
os.environ.update(LOCAL_JIANYING_HOME=str(home),LOCAL_JIANYING_DRAFTS_DIR=str(home),
                  LOCAL_JIANYING_CACHE_DIR=str(home/"cache"))
from local_jianying_mcp import native_bridge as nb

BRIDGE = dict(available=True,pid=100,origin="mock",protocol=1,token="offline")
draft = home/"草稿"
draft.mkdir()
(draft/"draft_meta_info.json").write_text(json.dumps({"draft_id":"abc"}),"utf8")
(draft/"draft_content.json").write_text("{}","utf8")


def tearDownModule():
    run.cleanup()


class Ledger(unittest.TestCase):
    def setUp(self):
        self.path = nb._ledger_path()
        self.path.unlink(missing_ok=True)
        self.starts = self.deletes = 0
        self.interrupt = None
        self.response = "failed"
        for obj in (patch.object(nb,"discover_http_bridge",return_value=BRIDGE),
                    patch.object(nb,"_http_json",side_effect=self.bridge)):
            obj.start()
            self.addCleanup(obj.stop)

    def bridge(self, origin, path, token, method="", body=None, **kw):
        if path == "/editor/state": return 200,dict(ready=True,projectId="abc")
        if method == "DELETE":
            self.deletes += 1
            return 200,{}
        if path.endswith("/session"): return 200,dict(session_id="offline")
        cmd = body.get("method") or body.get("operation")
        if cmd in ("startMcpVideoExport","start_export"):
            self.starts += 1
            if self.interrupt == "start": raise TimeoutError("start reply lost")
            job = dict(jobId="job-"+str(self.starts))
        else:
            if self.interrupt == "poll": raise TimeoutError("poll reply lost")
            job = dict(status=self.response)
        if path == "/editor/control":return 200,job
        return 200,dict(code=1,data=job)

    def export(self,key,mode="session",**kw):
        return nb.export_native_video(draft_path=str(draft),request_id=key,directory=str(home),
                                      mode=mode,**kw)

    def test_restart(self):
        a = self.export("restart")
        self.assertEqual(a["status"],"failed")
        self.assertTrue(self.path.is_file(),"原生任务必须落盘")
        self.assertEqual(json.loads(self.path.read_bytes())["restart"]["job_id"],"job-1")
        code = ("import sys;sys.path.insert(0,'src');from local_jianying_mcp import native_bridge as b;"
                "print(b._load_export_ledger()['restart']['job_id'])")
        read = subprocess.check_output([sys.executable,"-E","-s","-B","-X","utf8","-c",code],cwd=ROOT,timeout=30)
        self.assertEqual(read.strip(),b"job-1")
        self.assertTrue(self.export("restart")["idempotent_replay"])
        self.assertEqual(self.starts,1)

    def test_unknown_includes_generated_id(self):
        self.interrupt = "start"
        info=self.export(None)
        self.assertEqual(info["status"],"export_unknown")
        self.assertIn(info["request_id"],nb._load_export_ledger())
        self.assertEqual(self.export(info["request_id"])["status"],"already_submitted")
        self.assertEqual(self.starts,1)

    def test_replay_not_misattributed_after_change(self):
        p=draft/"draft_content.json"
        original=p.read_bytes()
        try:
            self.export("content_changed")
            p.write_bytes(original+b" ")
            with self.assertRaisesRegex(ValueError,"草稿"):
                self.export("content_changed")
            self.assertEqual(self.starts,1)
        finally:
            p.write_bytes(original)

    def test_interrupted_submit(self):
        self.interrupt = "start"
        for mode in ("session","editor"):
            key = mode+"_started"
            try:
                self.export(key,mode)
            except (OSError,RuntimeError):
                pass
            rec = nb._load_export_ledger().get(key,{})
            self.assertEqual(rec.get("phase"),"submitting")
            self.assertEqual(self.export(key,mode)["status"],"already_submitted")
        self.assertEqual(self.starts,2)

    def test_interrupted_poll_and_resume(self):
        self.interrupt = "poll"
        try:
            self.export("poll")
        except (OSError,RuntimeError):
            pass
        self.assertEqual(self.deletes,0,"未确认终态不能清理会话")
        self.interrupt = None
        self.response = "canceled"
        self.assertEqual(nb.query_native_export_status("poll")["live_job"]["status"],"canceled")
        self.assertEqual(self.deletes,1)
        self.assertEqual(self.export("poll")["status"],"canceled")
        self.assertEqual(self.starts,1)

    def test_corrupt_and_failed_writes(self):
        self.path.write_bytes(b"{")
        with self.assertRaises((OSError,ValueError,RuntimeError)):
            self.export("bad")
        self.assertEqual(self.path.read_bytes(),b"{")
        self.path.unlink()
        with patch.object(nb.os,"replace",side_effect=PermissionError("busy")):
            with self.assertRaises((OSError,RuntimeError)):
                self.export("readonly")
        self.assertEqual(self.starts,0)
        self.assertFalse(list(self.path.parent.glob("*.tmp")))

    def test_cross_process_contention(self):
        keys = ["lock","lock","other","lock","other2"]
        procs = []
        for key in keys:
            procs.append(subprocess.Popen([sys.executable,"-E","-s","-B","-X","utf8",str(Path(__file__).resolve()),"worker",key],
                                          cwd=ROOT,stdout=subprocess.PIPE,stderr=subprocess.PIPE))
        answers=[]
        for proc in procs:
            out,err=proc.communicate(timeout=60)
            answers.append((proc.returncode,out.strip(),err[-350:]))
        self.assertFalse(any(p[0] for p in answers),answers)
        self.assertEqual(sum(int(p[1]) for p in answers),3)
        self.assertEqual(set(nb._load_export_ledger()),set(keys))

    def test_editor_recheck(self):
        self.interrupt="poll"
        try:
            self.export("ed","editor")
        except (OSError,RuntimeError):
            pass
        self.interrupt=None
        self.response="completed"
        nb.query_native_export_status("ed")
        res = self.export("ed","editor")
        self.assertEqual(res["status"],"invalid_output","未给出有效文件不能报成功")
        self.assertEqual(self.starts,1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
