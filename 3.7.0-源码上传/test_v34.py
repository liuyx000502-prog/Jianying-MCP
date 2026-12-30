"""Offline: generate opaque new IDs at run time, never rely on any known asset."""
from pathlib import Path
import sys,tempfile,os,secrets,json
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parent/"src"))
with tempfile.TemporaryDirectory() as tmp:
    os.environ.update(LOCAL_JIANYING_HOME=tmp,LOCAL_JIANYING_CACHE_DIR=tmp,LOCAL_JIANYING_DRAFTS_DIR=tmp)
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
    def rejects(fn):
        try:fn()
        except ValueError:return
        raise AssertionError("should have stopped")
    with patch.object(o,"request",side_effect=request),patch.object(o,"membership",return_value="member"):
        for t,slots in d.SLOTS.items():
            for slot in slots:
                groups=[int(i) for i,s in d.ROLES.get(t,{}).items() if s==slot]
                rid=new(t,groups);item=rows[rid]
                x=o.row(t,item)
                assert x["adapter"]=="live_metadata" and x["slots"]==[slot]
                assert o.acquire(t,rid)["download_attempted"]
                assert not o.acquire(t,rid)["download_attempted"]
                assert downloads.count(rid)==1 and c.lookup(slot,resource_id=rid)["found"]
                if t!="sticker":
                    cls=e.ASSET_ENUM_MAP["text_loop" if slot=="text_caption" else slot]
                    old=len(cls)
                    a=e._resolve_enum(cls,d.ref(slot,rid))
                    assert a.value.resource_id==rid and len(cls)==old
                    if slot!="font":rejects(lambda:e._resolve_enum(e.ASSET_ENUM_MAP["font"],d.ref(slot,rid)))
                with patch.object(o,"membership",return_value="not_member"):
                    assert o.acquire(t,rid)["status"]=="vip_required"
                item["md5"]=secrets.token_hex(16)
                rejects(lambda:o.acquire(t,rid))
        with patch.object(d,"panel_names",return_value={"12345678":"出场"}):
            assert d.options("anim_video",{"category_ids":[12345678]}, {})==["video_outro"]
        many=new("anim_video",[3340,3341])
        rejects(lambda:d.probe("anim_video",many,None))
        assert many not in downloads
        blocked=new("font",[])
        for key in ["is_svip_only","need_pay","is_expired"]:
            rows[blocked]["extra"]={key:True}
            assert o.acquire("font",blocked)["stop_further_action"]
        assert blocked not in downloads
        wrong=new("filter",[])
        rejects(lambda:o.acquire("font",wrong))
        assert wrong not in downloads
        a=sg._diff_node_vs_baseline({"future":1},{"future":2,"effects":[{"name":"X"}]}, {})
        assert set(a)=={"future","effects"}
        assert "timing_or_cut" in sg._overlap_fields({"source_start_us":{}},{"source_start_us":{}})
        print("PASS dynamic binding random IDs",len(downloads),"roles; account switching, version drift, paid prompts, collisions, future fields")
