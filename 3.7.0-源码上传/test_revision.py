"""Run a private stdio server against disposable project files."""
import json, tempfile, subprocess, os, sys
from pathlib import Path


def test_revision():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        proc = subprocess.Popen([sys.executable, "-X", "utf8", str(Path(__file__).with_name("server.py").resolve())],
            env=dict(os.environ, LOCAL_JIANYING_HOME=d, LOCAL_JIANYING_DRAFTS_DIR=d),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf8")
        seq = 0

        def rpc(method, params, notify=False):
            nonlocal seq
            seq += 1
            msg = dict(jsonrpc="2.0", method=method, params=params)
            if not notify:
                msg["id"] = seq
            print(json.dumps(msg), file=proc.stdin, flush=True)
            if not notify:
                return json.loads(proc.stdout.readline())["result"]

        def call(name, fail=False, **kw):
            out = rpc("tools/call", dict(name=name, arguments=dict(project_id="demo", **kw)))
            text = out["content"][0]["text"]
            assert out.get("isError",False) == fail, text
            return text if fail else json.loads(text)

        try:
            rpc("initialize",dict(protocolVersion="2025-06-18",capabilities={},clientInfo=dict(name="test",version="1")))
            rpc("notifications/initialized",{},True)
            assert "revise_timeline" in [t["name"] for t in rpc("tools/list",{})["tools"]]
            rpc("tools/call",dict(name="create_project",arguments=dict(name="demo",auto_sync_jianying=False)))
            for i in range(2):
                call("add_text_clip",text=str(i),start_sec=i,duration_sec=1)
            data=call("find_nodes")
            one,two=data["nodes"]
            args=dict(expected_revision=data["revision"], request_id="fix1",
                      changes=[dict(node_id=one["node_id"],patch=dict(text="新版"))])
            file=root/"projects/demo.json"
            before=file.read_bytes()
            assert call("revise_timeline",**args)["status"]=="preview"
            assert file.read_bytes()==before
            args["dry_run"]=False
            assert call("revise_timeline",**args)["status"]=="applied"
            after=file.read_bytes()
            assert call("revise_timeline",**args)["status"]=="already_applied"
            args["request_id"]="fix2"
            assert "时间线已变化" in call("revise_timeline",fail=True,**args)
            current=call("find_nodes")
            assert current["nodes"][1]==two and current["nodes"][0]["text"]=="新版"
            args.update(expected_revision=current["revision"],changes=[dict(node_id=one["node_id"],patch=dict(duration_sec=2))])
            assert "重叠" in call("revise_timeline",fail=True,**args)
            assert file.read_bytes()==after
            assert not list(root.rglob("draft_content.json"))
            print("PASS stdio preview, commit, retry, stale, overlap, isolation")
        finally:
            proc.stdin.close()
            proc.wait(timeout=8)


if __name__=="__main__":
    test_revision()
