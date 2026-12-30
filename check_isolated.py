"""Isolated Windows validation. No host registration, user projects or cloud calls."""
from pathlib import Path
import argparse
import hashlib
import importlib.metadata
import json
import os
import subprocess
import sys
import tempfile
import time
import tomllib

ROOT = Path(__file__).resolve().parent
SUITES = (
    "test_local_check.py","test_e2e.py","test_revision.py","test_export_check.py",
    "test_native.py","test_tracks.py","test_resources.py","test_v25.py","test_v26.py",
    "test_v27.py","test_v28.py","test_v32.py","test_v33.py","test_v34.py","test_v341.py",
    "test_native_text.py","test_consistency.py","test_syncfix.py",
    "test_v37.py","test_v37_ledger.py","wire.py",
)
FLAGS = ["-E","-s","-B","-X","utf8"]


def verify_package():
    """Check the shipped files, never hash user-generated drafts, receipts or configs."""
    manifest = ROOT / "package-manifest.json"
    entries = json.loads(manifest.read_bytes())
    if not isinstance(entries,dict) or not {"runtime/python.exe","runtime/ffmpeg.exe","server.py","uv.lock",
                                             "src/local_jianying_mcp/engine.py",*SUITES} <= entries.keys():
        raise ValueError("清单不完整")
    bad = []
    for member, expected in entries.items():
        file = ROOT / member
        try:
            if not file.resolve().is_relative_to(ROOT):
                raise ValueError("无效清单路径")
            with file.open("rb") as f:
                if hashlib.file_digest(f,"sha256").hexdigest() != expected:
                    bad.append(member)
        except OSError:
            bad.append(member)
    if bad:
        raise ValueError(f"文件缺失或内容已改变（{len(bad)} 项）：{bad[:10]}。请解压到新的空目录，不要覆盖旧版。")
    project = tomllib.loads((ROOT/"pyproject.toml").read_text("utf8"))["project"]
    lock = tomllib.loads((ROOT/"uv.lock").read_text("utf8"))["package"]
    locked = [pkg["version"] for pkg in lock if pkg["name"] == project["name"]]
    sys.path.insert(0,str(ROOT/"src"))
    from local_jianying_mcp import __version__
    if not (__version__ == project["version"] == importlib.metadata.version(project["name"]) and locked == [__version__]):
        raise ValueError("源码、项目、锁文件或内置运行时版本不一致")
    print(f"PASS integrity: {len(entries)} SHA-256 files; version {__version__}",flush=True)


def run_suite(name):
    with tempfile.TemporaryDirectory(prefix="jy-qa-") as temp:
        d=Path(temp).resolve()
        for leaf in ("drafts","cache","userdata"):
            (d/leaf).mkdir()
        env = {k:v for k,v in os.environ.items() if not k.upper().startswith("LOCAL_JIANYING_")}
        env.update(TEMP=str(d), TMP=str(d), LOCAL_JIANYING_HOME=str(d),
                   LOCAL_JIANYING_USERDATA_DIR=str(d/"userdata"),LOCAL_JIANYING_DRAFTS_DIR=str(d/"drafts"),
                   LOCAL_JIANYING_CACHE_DIR=str(d/"cache"), LOCAL_JIANYING_DISABLE_NATIVE="1",
                   CUSTOM_AGENT_NATIVE_BRIDGE_DISCOVERY_PATH=str(d/"none.json"),
                   NO_PROXY="localhost,127.0.0.1,::1",PATH=str(ROOT/"runtime")+os.pathsep+env.get("PATH",""))
        cmd=[sys.executable,*FLAGS,str(ROOT/name)]
        if name=="test_syncfix.py":
            sample=d/"带声音的样片.mp4"
            subprocess.run([str(ROOT/"runtime"/"ffmpeg.exe"),"-v","error","-nostdin","-f","lavfi",
                            "-i","testsrc2=s=320x180:r=30:d=4","-f","lavfi","-i","anullsrc=r=48000:cl=mono",
                            "-t","4","-c:v","libx264","-c:a","aac",str(sample)],env=env,timeout=45,check=True)
            cmd.append(str(sample))
        subprocess.run(cmd,cwd=ROOT,env=env,timeout=480,check=True)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--quick",action="store_true",help="Integrity, V3.7 regression and stdio")
    parser.add_argument("--integrity",action="store_true",help="Only verify installed files and versions")
    args=parser.parse_args()
    verify_package()
    if args.integrity:
        return
    failed=[]
    suites=SUITES[-3:] if args.quick else SUITES
    for idx,name in enumerate(suites,1):
        print(f"RUN {name} [{idx}/{len(suites)}]",flush=True)
        start=time.monotonic()
        try:
            run_suite(name)
        except (OSError,subprocess.SubprocessError) as exc:
            failed.append(name)
            print("FAIL",name,exc,flush=True)
        else:
            print(f"OK {name} {time.monotonic()-start:.2f}s",flush=True)
    if failed:
        sys.exit("FAILED: "+", ".join(failed))
    print("PASS - all",len(suites),"isolated suites")


if __name__=="__main__":
    main()
