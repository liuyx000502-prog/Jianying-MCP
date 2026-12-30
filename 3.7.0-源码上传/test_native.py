import os,sys,tempfile,subprocess,json
from pathlib import Path
if __name__=="__main__":
 with tempfile.TemporaryDirectory() as tmp:
    os.environ["LOCAL_JIANYING_CACHE_DIR"]=str(Path(tmp)/"cache")
    os.environ["LOCAL_JIANYING_HOME"]=tmp
    os.environ["LOCAL_JIANYING_DRAFTS_DIR"]=tmp
    import server,engine
    from unittest.mock import patch as mock_patch
    src=str(Path(tmp)/"blue.mp4")
    subprocess.run([engine.get_ffmpeg_path(),"-loglevel","error","-f","lavfi","-i","color=blue:s=320x180:r=30:d=2",src],check=True)
    server.create_project("native")
    for i,m in enumerate(["线性","镜面","圆形","矩形","爱心","星形"]):
        opts=[dict(intro_animation="动感放大",intro_duration_sec=.3,outro_animation="渐隐",outro_duration_sec=.3),dict(group_animation="缩放",group_duration_sec=2)]
        server.add_video_clip("native",src,start_sec=i*2,duration_sec=2,mask=dict(type=m,size=.6),**(opts[i] if i<2 else {}))
    def ref(key,default):
        items=json.loads(server.search_resources(key,cached_only=True,limit=1))["items"]
        return items[0]["resource_id"] if items else dict(effect_id=default,resource_id=default)
    # The original fixture required a live VIP account. Test the stop and a free enum separately.
    before=engine.load_project("native")
    with mock_patch("local_jianying_mcp.online.membership",return_value="unknown"):
        try:engine.add_text_clip("native","会员检查",0,3,intro_animation="打字光标",intro_duration_sec=.4)
        except ValueError as exc:assert "会员" in str(exc)
        else:raise AssertionError("unverified VIP resource should be rejected")
    assert engine.load_project("native")==before
    server.add_text_clip("native","原生花字",0,3,flower=ref("flower","7371420451526020389"),intro_animation="变色输入",intro_duration_sec=.4,outro_animation="渐隐",outro_duration_sec=.3)
    server.add_text_clip("native","气泡",3,3,bubble=ref("bubble","6838834573413978631"),loop_animation="轻微跳动",intro_animation="渐显",intro_duration_sec=.3,outro_animation="渐隐",outro_duration_sec=.4)
    r=json.loads(server.sync_to_jianying("native"))
    assert not r["warnings"],r
    d=json.loads((Path(r['draft_path'])/"draft_content.json").read_text("utf8"))
    m=d["materials"]
    print({k:len(v) for k,v in m.items() if v})
    print([{k:x[k] for k in ("type","effect_id","resource_id")} for x in m["effects"]])
    print([(x['type'],x['name']) for a in m["material_animations"] for x in a["animations"]])
    assert len(m["common_mask"])==6
    assert {x["type"] for x in m["effects"]}=={"text_effect","text_shape"}
    assert len(m["texts"])==2
    assert {x["type"] for a in m["material_animations"] for x in a["animations"]}=={"in","out","loop","group"}
    refs={k for tr in d["tracks"] if tr["type"]=="text" for s in tr["segments"] for k in s["extra_material_refs"]}
    assert all(x["id"] in refs for x in m["effects"])
    print("PASS native text, bubble, animations, six masks")

    loop=next(x for a in m['material_animations'] for x in a['animations'] if x['type']=='loop')
    assert (loop['start'],loop['duration'])==(300000,2300000),loop
    state=engine.load_project('native')
    for idx,patch in [(0,dict(group_animation='缩放')),(1,dict(mask={'type':'圆形','round_corner':10})),(-1,dict(intro_duration_sec=3)),(-1,dict(flower='no_such_style_99002'))]:
        try:engine.update_node('native',state['nodes'][idx]['node_id'],patch)
        except ValueError:pass
        else:raise AssertionError(patch)
        assert engine.load_project('native')==state
    assert len(json.loads(server.search_resources('mask',native_only=True))['items'])==6
    assert engine._resolve_enum(engine.draft.TextIntro,'打字光') is None
    del state['nodes'][-1]['flower']
    engine.save_project(state)
    engine.update_node('native',state['nodes'][-1]['node_id'],dict(flower={'effect_id':'7371420451526020389','resource_id':'7371420451526020389'}))
    assert engine.load_project('native')['nodes'][-1]['flower']['resource_id']=='7371420451526020389'
    print('PASS loop timing, rejected conflicts, previous project compatibility')
