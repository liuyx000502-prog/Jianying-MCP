"""Offline: generate opaque new IDs at run time, never rely on any known asset."""
from pathlib import Path
import sys,tempfile,os,secrets,json
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parent/"src"))
with tempfile.TemporaryDirectory() as tmp:
    os.environ.update(LOCAL_JIANYING_HOME=tmp,LOCAL_JIANYING_CACHE_DIR=str(Path(tmp)/"cache"),LOCAL_JIANYING_DRAFTS_DIR=tmp)
    from local_jianying_mcp import online as o,dynamic as d,engine as e,catalog as c,sync_guard as sg
    ident=lambda:str(10**18+secrets.randbelow(10**17))
    rows={}
    downloads=[]
    def new(t,groups):
        rid=ident()
        rows[rid]=dict(resource_id=rid,effect_id=ident(),title="随机同名候选",category_ids=groups,
            is_vip=True,rights_metadata=dict(account_access="unknown"),effect_type=o.KINDS[t],md5=secrets.token_hex(16))
        return rid
    def request(args):
        rid=args[args.index("--resource-id")+1]
        if args[0]=="query":return {"items":[rows[rid]]}
        assert args[0]=="download"
        downloads.append(rid)
        p=Path(args[-1])/rid/rows[rid]["md5"];p.mkdir(parents=True)
        (p/"config.json").write_text("{}")
        (p/("sample.ttf" if rows[rid]["effect_type"]==10 else "sample.lua")).write_bytes(b"fixture")
        return {"resource_id":rid,"path":str(p)}
    def base(k,**kw):
        e.create_project(k,auto_sync_jianying=False)
        e.add_text_clip(k,'A',start_sec=0,duration_sec=2,**kw)
        path=Path(e.sync_to_jianying(k)['draft_path'])/'draft_content.json'
        assert path.is_relative_to(tmp)
        return path,e.load_project(k)['nodes'][0]['node_id']
    def merge(k):
        pv=sg.preview_draft_sync(k)
        return sg.commit_draft_sync(k,pv['project_revision'],pv['expected_draft_hash'],commit=True)['status']
    def clip(p):return p['tracks'][0]['segments'][0]['clip']['transform']
    def load():return json.loads(path.read_text('utf8'))
    path,n=base('hand')
    a=load();clip(a)['x']=0.38;path.write_text(json.dumps(a),'utf8')
    e.update_node('hand',n,{'text':'BBBB'})
    print('hand1',merge('hand'),clip(load()))
    e.update_node('hand',n,{'transform_y':0.23})
    print('hand2',merge('hand'),clip(load()))
    assert clip(load())=={'x':.38,'y':.23}
    def rejects(fn,err=ValueError):
        try:fn()
        except err:return
        raise AssertionError("expected stop")
    assert e.load_project("hand")["nodes"][0]["transform_x"]==.38
    for kind in ("missing","duplicate","replace"):
        path,n=base(kind)
        a=load()
        segments=a["tracks"][0]["segments"]
        if kind=="missing":segments.clear()
        elif kind=="duplicate":segments.append(dict(segments[0]))
        else:segments[0]["material_id"]="swapped"
        path.write_text(json.dumps(a),"utf8")
        before=path.read_bytes()
        assert merge(kind)=="conflict_stopped" and path.read_bytes()==before
    path,n=base('fault')
    e.update_node('fault',n,{'text':'BBBB'})
    def state():
        return [f.read_bytes() for f in (path,e._project_file('fault'),sg._baseline_file('fault'))]
    before=state()
    with patch.object(e,'save_project',side_effect=OSError('simulated failure')):
        rejects(lambda:merge('fault'),OSError)
    assert before==state()
    real_save=e.save_project
    def fail_after_save(*a,**kw):
        real_save(*a,**kw)
        raise OSError("after project publish")
    with patch.object(e,'save_project',side_effect=fail_after_save):
        rejects(lambda:merge("fault"),OSError)
    assert before==state()
    original=Path.replace
    def fail_publish(src,dest):
        if dest==path:raise OSError("draft locked")
        return original(src,dest)
    with patch.object(Path,'replace',fail_publish):
        rejects(lambda:merge('fault'),OSError)
    assert before==state()
    assert merge('fault')=='merged'
    snap=next(sg._sync_history_dir('fault').glob('*.json')).stem
    merged=state()
    with patch.object(e,'save_project',side_effect=OSError('simulated failure')):
        rejects(lambda:sg.restore_draft_sync('fault',snap,commit=True),OSError)
    assert merged==state()
    assert sg.restore_draft_sync('fault',snap,commit=True)['status']=='restored'
    with patch.object(o,'membership',return_value='not_member') as m:
        rejects(lambda:base('vip',intro_animation='兔子弹跳'))
        assert m.called and not e.load_project('vip')['nodes']
        rejects(lambda:base('vipfont',font_name='毛体行楷'))
    with patch.object(o,'membership',return_value='member'),patch.object(o,'request',side_effect=request):
        rid=new('font',[])
        def fail(args):
            if args[0]=='download':raise TimeoutError()
            return request(args)
        with patch.object(o,'request',side_effect=fail):
            rejects(lambda:o.acquire('font',rid))
        with patch.object(o,'membership',return_value='not_member'):
            assert o.acquire('font',rid)['status']=='vip_required'
        assert o.acquire('font',rid)['download_attempted']
        assert not o.acquire('font',rid)['download_attempted']
        assert downloads.count(rid)==1
        path,n=base('apply')
        rev=e.revision(e.load_project('apply'))
        def apply(token=None,yes=False):
            return d.apply('apply',n,rev,'font',rid,'font',1,1,False,True,token,yes)
        rejects(apply)
        rejects(lambda:apply('0'*32,True))
        rejects(lambda:e.update_node('apply',n,{'font_name':d.ref('font',rid)}))
        from local_jianying_mcp import native_bridge
        from PIL import Image
        probe=d.probe('font',rid,'font')['probe_draft_name']
        grid=Path(tmp)/'grid.png'
        frames=[dict(timestamp_ms=i,variant=v,image_rect=[x,0,12,12]) for i in range(4) for x,v in [(0,'current'),(12,'without-text-style')]]
        (Path(tmp)/'manifest.json').write_text(json.dumps(dict(frame_details=frames)))
        with patch.object(native_bridge,'render_lyra_preview',return_value=dict(grid_image_path=str(grid),output_dir=tmp)):
            img=Image.new('RGB',(24,12))
            img.save(grid)
            from local_jianying_mcp import client_assets
            sample=Path(client_assets.probe_info(probe)['draft'])/'draft_content.json'
            original_bytes=sample.read_bytes()
            sample.write_bytes(original_bytes+b" ")
            rejects(lambda:d.review(probe))
            sample.write_bytes(original_bytes)
            with patch.object(o,"membership",return_value="not_member"):
                rejects(lambda:d.review(probe))
            assert d.review(probe)[0]['review_token'] is None
            img.paste('white',(0,0,12,12));img.save(grid)
            token=d.review(probe)[0]['review_token']
            assert token
            rejects(lambda:apply(token,False))
            assert apply(token,True)['committed']
        with patch.object(o,'membership',return_value='not_member'):
            rejects(lambda:e.sync_to_jianying('apply',draft_name='expired'))
        rid=new('sticker',[])
        o.acquire('sticker',rid)
        rejects(lambda:d.approve({},'sticker',rid,token,True))
        from local_jianying_mcp import server
        import subprocess
        video=Path(tmp)/"fixture.mp4"
        subprocess.run([e.get_ffmpeg_path(),"-loglevel","error","-f","lavfi","-i","color=blue:s=320x180:r=30:d=2",str(video)],check=True)
        e.create_project("stick",auto_sync_jianying=False)
        e.add_video_clip("stick",str(video),start_sec=0,duration_sec=2)
        args=dict(project_id="stick",resource_id=rid,start_sec=0,duration_sec=1,expected_revision=e.revision(e.load_project("stick")),commit=True)
        try:server.add_selected_sticker(**args)
        except Exception as ex:assert "目视" in str(ex) or "对照" in str(ex)
        else:raise AssertionError("unreviewed sticker")
        probe=d.probe("sticker",rid,"sticker")["probe_draft_name"]
        for frame in frames:
            if frame["variant"]!="current":frame["variant"]="without-sticker"
        (Path(tmp)/'manifest.json').write_text(json.dumps(dict(frame_details=frames)))
        with patch.object(native_bridge,'render_lyra_preview',return_value=dict(grid_image_path=str(grid),output_dir=tmp)):
            token=d.review(probe)[0]["review_token"]
        assert json.loads(server.add_selected_sticker(**args,review_token=token,visual_approved=True))["committed"]
        assert rid in (Path(e.sync_to_jianying("stick")["draft_path"])/"draft_content.json").read_text("utf8")
        rid=new('filter',[])
        with patch.object(o,'request',side_effect=fail):
            rejects(lambda:o.acquire('filter',rid))
            rejects(lambda:o.acquire('filter',rid))
        assert o.acquire('filter',rid)['status']=='retry_limit'
    vip=new("font",[]);free=new("font",[])
    rows[free]["is_vip"]=False
    def search(args):
        assert args[0]=="search"
        term=args[args.index("--prompt")+1]
        return dict(items=[rows[vip],rows[vip]] if term=="温柔 手写" else [rows[free]])
    with patch.object(o,"membership",return_value="not_member"),patch.object(o,"request",side_effect=search):
        data,_=o.discover("font","温柔 手写",preview=False)
        assert data["items"][0]["resource_id"]==free and data["matched_term"]=="温柔"
        assert data["excluded_reasons"]=={"membership":1} and data["broadened"]
        data,_=o.discover("font","温柔 手写",vip_only=True,preview=False)
        assert not data["items"] and len(data["search_terms"])==1
    print("PASS 3.4.3 identity conflicts, managed readback, filtered fallback, probe integrity")
    print("PASS 3.4.3 hand edits, merge/restore faults, VIP expiry, native evidence gates and bounded retry")


    # Independent regression cases for shared materials, hand timing and private search input.
    import copy
    def segment(a):return a["tracks"][0]["segments"][0]
    def branch(k):
        pv=sg.preview_draft_sync(k)
        before=[f.read_bytes() for f in (path,e._project_file(k),sg._baseline_file(k))]
        res=sg.commit_draft_sync(k,pv["project_revision"],pv["expected_draft_hash"],strategy="new_branch",commit=True)
        assert before==[f.read_bytes() for f in (path,e._project_file(k),sg._baseline_file(k))]
        return json.loads((Path(res["branch_draft_path"])/"draft_content.json").read_bytes())
    path,n=base("retime")
    a=load()
    times=dict(start=400123,duration=1200000)
    segment(a)["target_timerange"].update(times)
    path.write_text(json.dumps(a),"utf8")
    assert segment(branch("retime"))["target_timerange"]==times
    e.update_node("retime",n,{"text":"BBB"})
    assert merge("retime")=="merged"
    assert segment(branch("retime"))["target_timerange"]==times
    e.nudge_clip_frames("retime",n,delta_duration_frames=1)
    assert e.load_project("retime")["nodes"][0]["start_sec"]==.400123
    assert merge("retime")=="merged" and segment(load())["target_timerange"]["start"]==400123
    path,n=base("share")
    a=load();extra=copy.deepcopy(a["tracks"][0])
    extra["id"]="hand";extra["segments"][0]["id"]="handseg"
    a["tracks"].append(extra)
    original=copy.deepcopy(a["materials"]["texts"][0])
    path.write_text(json.dumps(a),"utf8")
    e.update_node("share",n,{"text":"B"})
    pv=sg.preview_draft_sync("share")
    result=sg.commit_draft_sync("share",pv["project_revision"],pv["expected_draft_hash"],commit=True)
    after=load()
    assert after["tracks"][1]==extra and after["materials"]["texts"][0]==original
    assert segment(after)["material_id"]!=original["id"]
    assert json.loads(after["materials"]["texts"][-1]["content"])["text"]=="B"
    assert sg.preview_draft_sync("share")["can_auto_merge"]
    assert sg.restore_draft_sync("share",result["undo_sync_id"],commit=True)["status"]=="restored" and load()==a
    for lock in (False,True):
        k="media"+str(lock)
        e.create_project(k,auto_sync_jianying=False)
        e.add_video_clip(k,str(video),start_frame=0,duration_frames=30,source_start_frame=0,locked_frames=lock)
        path=Path(e.sync_to_jianying(k)["draft_path"])/"draft_content.json"
        a=load()
        segment(a)["source_timerange"].update(start=200000,duration=800000)
        segment(a)["target_timerange"].update(start=100000,duration=800000)
        path.write_text(json.dumps(a),"utf8")
        if lock:
            assert merge(k)=="conflict_stopped" and load()==a
        else:
            assert merge(k)=="merged"
            br=segment(branch(k))
            for key in ("source_timerange","target_timerange"):assert br[key]==segment(a)[key]
            segment(a)["source_timerange"]["duration"]=777777
            path.write_text(json.dumps(a),"utf8")
            assert merge(k)=="conflict_stopped"
    with patch.object(native_bridge,"run_lyra_cli") as cli,patch.object(o,"request") as req:
        for bad in ("C:/Demo/a.mp4",r"C:\Demo\片名",r"\\NAS\share","/home/a","../file","file:///X","C%3A%5Cx","https://example.invalid","Ａ：／／ｘ","a.mov","a@b.com","~/.config","风格\n私人"):
            rejects(lambda:o.discover("font",bad,preview=False))
            rejects(lambda:native_bridge.search_official_materials("font",bad))
        assert not cli.called and not req.called
        assert o.search_term("轻快 弹跳")=="轻快 弹跳"
    print("PASS 3.4.3 isolated shared text, undo, exact time, frame lock, branch invariants and search privacy")
