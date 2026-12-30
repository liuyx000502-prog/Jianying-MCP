import asyncio,json,os,sys,tempfile,subprocess
from pathlib import Path
from mcp import ClientSession,StdioServerParameters
from mcp.client.stdio import stdio_client
root=Path(__file__).resolve().parent
async def run(home):
    d=home/'drafts';d.mkdir()
    cache=home/"cache"
    cache.mkdir()
    env=dict(os.environ,LOCAL_JIANYING_HOME=str(home),LOCAL_JIANYING_DRAFTS_DIR=str(d),LOCAL_JIANYING_CACHE_DIR=str(cache))
    if "--online" not in sys.argv:
        env.update(LOCAL_JIANYING_DISABLE_NATIVE="1",LOCAL_JIANYING_TRANSPORT="stdio",
                   LOCAL_JIANYING_FFMPEG=str(root/"runtime"/"ffmpeg.exe"),LOCAL_JIANYING_FFPROBE=str(root/"runtime"/"ffprobe.exe"))
    params=StdioServerParameters(command=sys.executable,args=['-E','-s','-B','-X','utf8',str(root/'server.py')],env=env)
    if "--generated" in sys.argv:
        entry=json.loads((root/"mcpServers.generated.json").read_text("utf8"))["mcpServers"]["local-jianying"]
        assert Path(entry["command"])==root/"runtime/python.exe" and entry["args"]==["-E","-s","-B","-X","utf8",str(root/"server.py"),"--transport","stdio"]
        params=StdioServerParameters(**entry,env=env)
    async with stdio_client(params) as streams,ClientSession(*streams) as s:
        init=(await s.initialize()).server_info
        names={tool.name for tool in (await s.list_tools()).tools}
        assert len(names)==85 and init.version=="3.7.0" and {"explore_online_resources","add_selected_sticker"}<=names
        print(init,len(names))
        async def call(tool,**args):
            r=await s.call_tool(tool,args)
            if r.is_error:raise RuntimeError(tool+': '+r.content[0].text[:250])
            return json.loads(r.content[0].text)
        if "--online" in sys.argv:
            import base64
            for t,q in [('font','毛体行楷'),('anim_text','兔子弹跳'),('anim_video','柔光渐显'),('filter','胶片感'),('effect','白线冲刺'),('sticker','开心跳跃小兔子')]:
                r=await s.call_tool("explore_online_resources",dict(asset_type=t,keyword=q,vip_only=True,limit=2))
                assert not r.is_error,r.content[0].text[:200]
                a=json.loads(r.content[0].text)
                print(t,[(x["name"],x["preview"],x["cache_status"],(x["binding"] or {}).get("category")) for x in a["items"]])
                assert not a["package_downloaded_by_call"]
                if a["membership"] in ("not_member","not_logged_in"):
                    print(a["notice"]);break
                assert a["count"] and len(r.content)==2
                assert all(x["preview"] in ("static_cover","animated_cover") for x in a["items"])
                if os.getenv("REVIEW_DIR"):(Path(os.environ["REVIEW_DIR"])/(t+".png")).write_bytes(base64.b64decode(r.content[1].data))
            print("online check complete")
        f=home/'source.mp4'
        subprocess.run([str(root/'runtime/ffmpeg.exe'),'-loglevel','error','-f','lavfi','-i','testsrc2=size=360x640:rate=25:duration=4','-c:v','libx264',str(f)],check=True)
        p='RC_test'
        await call('create_project',name=p,width=360,height=640,fps=25)
        for i in range(2):
            a=await call('add_video_clip',project_id=p,file_path=str(f),start_sec=i,duration_sec=1,source_start_sec=i*2)
        b=await call('review_timeline',project_id=p)
        assert b["node_count"]==2 and b["video_end_sec"]==2 and not b["errors"]
        await call('nudge_clip_frames',project_id=p,node_id=a['node_id'],delta_source_start_frames=1)
        await call('add_text_clip',project_id=p,text="样片",start_sec=0,duration_sec=1.6,track_name="text_title",intro_animation="右上弹入",intro_duration_sec=.5)
        info=await call('sync_to_jianying',project_id=p)
        dc=Path(info['draft_path'])/'draft_content.json'
        assert dc.parent.parent.resolve()==d.resolve()
        raw=dc.read_text('utf8');data=json.loads(raw)
        assert "7074854080388010532" in raw and data['tracks'][0]['segments'][1]['source_timerange']['start']==2040000
        assert len(data['tracks'])==2
        data['proof_of_hand_edit']=1;dc.write_text(json.dumps(data),'utf8')
        before=dc.read_bytes()
        await call('nudge_clip_frames',project_id=p,node_id=a['node_id'],delta_source_start_frames=1)
        pv=await call('preview_draft_sync',project_id=p)
        kw=dict(project_id=p,expected_revision=pv["project_revision"],expected_draft_hash=pv["expected_draft_hash"],strategy="merge")
        await call('commit_draft_sync',**kw,commit=False)
        assert dc.read_bytes()==before
        save=await call('commit_draft_sync',**kw,commit=True)
        assert save['status']=='merged' and json.loads(dc.read_bytes())['proof_of_hand_edit']==1
        undo=dict(project_id=p,undo_sync_id=save['undo_sync_id'])
        assert (await call('restore_draft_sync',**undo,commit=True))['status']=='restored'
        assert json.loads(dc.read_bytes())==data
        v=await call('preview_timeline_clip',project_id=p,cut_at_sec=1,window_sec=.5,include_audio=False)
        assert Path(v["output_path"]).stat().st_size>0
        print("PASS stdio rough/fine, independent tracks, animation ID, preview, merge, undo")
        pid = "多端 重试"
        await call("create_project",name=pid,width=160,height=90,fps=25)
        rev = (await call("find_nodes",project_id=pid))["revision"]
        plan = dict(project_id=pid,expected_revision=rev,request_id="wire_batch",auto_sync_jianying=False,
                    plan=dict(text_clips=[dict(text="小样",start_frame=0,duration_frames=10)]))
        first = await call("apply_edit_plan",**plan)
        second = await call("apply_edit_plan",**plan)
        assert first["managed_saved"] and second["status"]=="already_applied" and first["added"]==second["added"]
        assert (await call("find_nodes",project_id=pid))["matched_count"]==1
        print("PASS stdio idempotent batch, UTF-8, frame inputs")
with tempfile.TemporaryDirectory() as t:asyncio.run(run(Path(t)))

