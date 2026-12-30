"""Generate local portable client entries without editing another application."""
from pathlib import Path
import sys,os,json,subprocess,tempfile
root=Path(__file__).resolve().parent
os.chdir(root)
exe=root/'runtime'/'python.exe'
args=['-E','-s','-B','-X','utf8',str(root/'server.py'),'--transport','stdio']
name='local-jianying'
entry={'command':str(exe),'args':args}
if __name__=='__main__':
    from check_isolated import verify_package
    verify_package()
    for path in (exe,root/'server.py',root/'runtime'/'ffmpeg.exe',root/'runtime'/'ffprobe.exe'):
        if not path.exists():raise SystemExit('文件不完整：'+str(path))
    for key in ('mcpServers','servers'):
        (root/(key+'.generated.json')).write_text(json.dumps({key:{name:entry}},ensure_ascii=False,indent=2),'utf8')
    (root/'codex.generated.toml').write_text('[mcp_servers."'+name+'"]\ncommand = '+json.dumps(str(exe),ensure_ascii=False)+'\nargs = '+json.dumps(args,ensure_ascii=False)+'\nstartup_timeout_sec = 60\ntool_timeout_sec = 180\n','utf8')
    import tomllib
    toml_entry=tomllib.loads((root/'codex.generated.toml').read_text("utf8"))["mcp_servers"][name]
    for key in ("mcpServers","servers"):
        config=json.loads((root/(key+".generated.json")).read_text("utf8"))[key][name]
        if config!=entry or any(config[k]!=toml_entry[k] for k in entry):
            raise SystemExit("配置回读失败")
    print("三份配置已回读核验。")
    print("已生成独立配置片段，未修改宿主或其他 MCP。",flush=True)
    with tempfile.TemporaryDirectory() as d:
        os.environ['LOCAL_JIANYING_HOME']=d
        sys.path.insert(0,str(root/'src'))
        from local_jianying_mcp import native_bridge as n,online
        inst=n.detect_jianying_installation()
        print('剪映:',inst.get('version') or '未发现兼容版本','在线选材命令:',bool(inst.get('lyra_available')),flush=True)
        if inst.get('lyra_available') and '--offline' not in sys.argv:
            print('当前权益:',{'not_member':'无会员，跳过会员项','not_logged_in':'未登录','member':'有会员，仍需单项复核','unknown':'未核实，不自动取得会员项'}[online.membership()],flush=True)
        subprocess.run([str(exe),*args[:-3],str(root/'wire.py'),'--generated'],check=True,timeout=180)
    if "--register-codex" in sys.argv:
        import shutil
        cli=shutil.which("codex.exe")
        if not cli:raise SystemExit("未发现 Codex CLI，未修改宿主。请使用生成的 TOML 配置片段。")
        def registered():
            file=Path(os.getenv("CODEX_HOME") or Path.home()/".codex")/"config.toml"
            cfg=tomllib.loads(file.read_text("utf-8-sig")) if file.exists() else {}
            # Codex CLI serializes an empty args vector by omitting it.
            servers=cfg.get("mcp_servers",{})
            for srv in servers.values():
                if "command" in srv:srv.setdefault("args",[])
            return servers
        def compatible(existing):
            if not existing:return False
            def norm(p):return os.path.normcase(os.path.normpath(str(p or "")))
            if norm(existing.get("command"))!=norm(entry["command"]):return False
            a=existing.get("args") or []
            return a==entry["args"] or a==entry["args"][:-2]
        old=registered()
        if name in old and not compatible(old[name]):
            raise SystemExit("同名服务路径或启动参数不同，已停止，未覆盖。")
        if name not in old:subprocess.run([cli,"mcp","add",name,"--",entry["command"],*args],check=True)
        new=registered()
        if any(new.get(k)!=v for k,v in old.items()) or not compatible(new.get(name)):
            raise SystemExit("配置回读不一致，需检查。")
        print("Codex 已登记 local-jianying（已存在且兼容时保留原条目），原服务保留。重新载入宿主后核对版本。")
