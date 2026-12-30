"""Typed, per-selection resource adapter. No package enumeration or global Enum mutation."""
import json,re,uuid,math
from pathlib import Path
from . import online,engine,catalog

SLOTS={"font":["font"],"effect":["scene_effect"],"filter":["filter"],"sticker":["sticker"],
       "anim_text":["text_intro","text_outro","text_loop","text_caption"],
       "anim_video":["video_intro","video_outro","video_group"]}
# These are panel roles, never individual asset IDs. Accept an explicit role for an unknown panel.
ROLES={"anim_text":{"2066":"text_intro","2067":"text_outro","2133":"text_loop","39829":"text_caption"},
       "anim_video":{"3340":"video_intro","3341":"video_outro","3342":"video_group"}}
COMPARE={"font":"text-style","effect":"effect","filter":"filter","sticker":"sticker","anim_text":"text-animation","anim_video":"animation"}

from functools import lru_cache
import time

def panel_names():
    return _panel_names(str(catalog.get_cache_root()),int(time.monotonic()/300))

@lru_cache(maxsize=2)
def _panel_names(root,epoch):
    # Read only category labels; no URLs, search history, user identifiers or contents are retained.
    import sqlite3
    from contextlib import closing
    seen={}
    try:
        dbs=sorted((Path(root)/"ressdk_db").glob("*/rp.db"),key=lambda f:f.stat().st_mtime,reverse=True)
    except OSError:return {}
    for p in dbs[:3]:
        try:
            with closing(sqlite3.connect(p.as_uri()+"?mode=ro",uri=True,timeout=.4)) as db:
                db.execute("pragma query_only=ON")
                db.execute("pragma trusted_schema=OFF")
                for body, in db.execute("SELECT response_body FROM http_cache WHERE instr(response_body,'categories')>0 ORDER BY timestamp DESC LIMIT 60"):
                    data=catalog.obj(body).get("data")
                    if not isinstance(data,dict):continue
                    for v in data.get("categories") or []:
                        if not isinstance(v,dict):continue
                        label=v.get("category_name")
                        if label in ("入场","出场","循环","组合","字幕动画"):
                            seen.setdefault(str(v.get("category_id")),label)
        except (sqlite3.Error,OSError):continue
    return seen

def options(t,x,h):
    if t not in ROLES:return SLOTS[t]
    ids=[str(v) for v in (x.get("category_ids") or [])]
    labels={"入场":"intro","出场":"outro","循环":"loop","组合":"group","字幕动画":"caption"}
    prefix="text_" if t=="anim_text" else "video_"
    choices=[]
    for i in ids:
        label=panel_names().get(i)
        slot=prefix+labels[label] if label in labels else ROLES[t].get(i)
        if slot in SLOTS[t] and slot not in choices:choices.append(slot)
    if not choices and x.get("category_name") in labels:
        slot=prefix+labels[x["category_name"]]
        if slot in SLOTS[t]:choices=[slot]
    if not choices and h.get("category") in SLOTS[t]:choices=[h["category"]]
    return choices

def ref(cat,rid):return f"jy34:{cat}:{rid}"

def descriptor(t,item,r):
    rid=r["resource_id"]
    eid=str(item.get("effect_id") or rid)
    if not re.fullmatch(r"[0-9]{1,24}",eid):raise ValueError("剪映未提供可用的效果编号")
    return dict(asset_type=t,resource_id=rid,effect_id=eid,title=r["name"],is_vip=r["is_vip"],
                slots=r["slots"],version_tag=str(item.get("md5") or "")[:64])

def folder(t,rid):
    if t not in SLOTS or not re.fullmatch("[0-9]{1,24}",rid):raise ValueError("无效资源键")
    return engine.BASE_DIR/"selected"/t/rid

def record(t,item,r):
    p=folder(t,r["resource_id"])/"binding.json"
    d=descriptor(t,item,r)
    if p.exists():
        old=json.loads(p.read_text("utf8"))
        if old.get("version_tag")!=d["version_tag"] or old.get("effect_id")!=d["effect_id"]:
            raise ValueError("素材版本已变，保留旧包，需新版本试样")
    tmp=p.with_suffix("."+uuid.uuid4().hex+".tmp")
    tmp.write_text(json.dumps(d,ensure_ascii=False),"utf8")
    tmp.replace(p)

def get(t,rid):
    p=folder(t,rid)/"binding.json"
    if not p.is_file() or not online.selected(t,rid):raise ValueError("尚无本机已核验的单项包，请按 ID 获取")
    d=json.loads(p.read_text("utf8"))
    if d.get("resource_id")!=rid or d.get("asset_type")!=t:raise ValueError("素材登记身份不一致")
    return d

def role(t,slots,slot):
    if not slot and len(slots)==1:slot=slots[0]
    if slot not in SLOTS[t] or (slots and slot not in slots):
        raise ValueError("请按剪辑意图指定唯一 slot："+", ".join(slots or SLOTS[t]))
    return slot

def resolve(cls,key):
    from pyJianYingDraft.metadata.effect_meta import EffectMeta,AnimationMeta
    _,cat,rid=key.split(":")
    if cls is not engine.ASSET_ENUM_MAP.get("text_loop" if cat=="text_caption" else cat):raise ValueError("资源类型与节点字段不匹配")
    t=online.kind(cat)
    d=get(t,rid)
    role(t,d["slots"],cat)
    args=[d["title"],d["is_vip"]]
    ids=[rid,d["effect_id"],d["version_tag"]]
    meta=AnimationMeta(*args,0.6,*ids) if t in ROLES else EffectMeta(*args,*ids,params=[])
    # pyJianYingDraft tests the concrete enum class for the in/out/loop role.
    # Build one transient member; never insert it into the process-wide catalog.
    member=object.__new__(cls)
    member._name_=key
    member._value_=meta
    return member

def legacy_rights(cat,rid):
    member=online.membership()
    if member!="member":
        raise ValueError("当前账号没有会员权益，跳过会员资源" if member=="not_member" else "会员权益未确认，跳过会员资源")
    if cat in online.KINDS or cat in online.ALIASES:
        r=online.acquire(cat,rid,check_only=True,member_state=member,rights_only=True)
        if r["status"]!="eligible":raise ValueError(r["hint"])
    else:
        raise ValueError("无法逐项复核此类会员资源，停止自动使用")

def validate_changes(project,before):
    from .resources import _iter_node_resource_refs
    old={n["node_id"]:n for n in before.get("nodes",[])}
    def refs(n):return (list(_iter_node_resource_refs(n)),n.get("native_reviews"),n.get("selected_online"))
    changed=[n for n in project.get("nodes",[]) if refs(n)!=refs(old.get(n["node_id"],{}))]
    if changed:check_rights({"nodes":changed})

def issue_review(name,cat,rid,raw,status):
    import hashlib
    if status!="visual_review_required":return None
    t=online.kind(cat)
    if not online.selected(t,rid):return None
    token=uuid.uuid4().hex
    proof=dict(binding=get(t,rid),slot=cat,probe=name,issued=time.time(),draft_hash=hashlib.sha256(raw).hexdigest())
    (folder(t,rid)/(token+".review")).write_text(json.dumps(proof),"utf8")
    return token

def validate_review(slot,rid,token,fresh=False):
    import hashlib
    from . import client_assets
    t=online.kind(slot)
    if not isinstance(token,str) or not re.fullmatch("[0-9a-f]{32}",token):
        raise ValueError("缺少原生对照凭据，先 review_online_probe，目视通过后传 review_token 和 visual_approved=true")
    path=folder(t,rid)/(token+".review")
    if not path.is_file():raise ValueError("试样凭据不匹配")
    proof=json.loads(path.read_bytes())
    if proof["binding"]!=get(t,rid) or proof["slot"]!=slot:raise ValueError("试样版本或角色不匹配")
    if fresh:
        info=client_assets.probe_info(proof["probe"])
        stamp=engine.BASE_DIR/"probes"/proof["probe"]/"origin.json"
        if not stamp.is_file() or json.loads(stamp.read_bytes()).get("draft_hash")!=proof["draft_hash"]:
            raise ValueError("试样创建记录缺失或不符，需重新试样")
        if not info or not 0<=time.time()-proof["issued"]<=1800 or info["rid"]!=rid or info["category"]!=slot:
            raise ValueError("试样已失效，请重新回看")
        if hashlib.sha256((Path(info["draft"])/"draft_content.json").read_bytes()).hexdigest()!=proof["draft_hash"]:
            raise ValueError("试样已发生变更，请重新回看")

def approve(n,slot,rid,token,approved):
    if approved is not True:raise ValueError("必须查看原生对照，确认符合意图后才可提交 visual_approved=true")
    validate_review(slot,rid,token,True)
    n.setdefault("native_reviews",{})[slot+":"+rid]=token

def check_rights(project,*,isolated_probe=False):
    from .resources import _iter_node_resource_refs
    seen=set();legacy=set();reviews=[]
    for n in project.get("nodes",[]):
        for _,cat,v in _iter_node_resource_refs(n):
            if isinstance(v,str) and v.startswith("jy34:"):
                parts=v.split(":")
                if len(parts)!=3:raise ValueError(f"动态资源引用格式无效: {v}")
                _,slot,rid=parts
                if cat!=slot:raise ValueError("动态资源所属轨道不符")
            elif cat=="sticker" and n.get("selected_online"):
                slot,rid=cat,n["resource_id"]
            elif cat in ("flower","bubble","sticker") and isinstance(v,dict):
                rid=str(v.get("resource_id",""))
                rows=catalog.lookup(cat,resource_id=rid)["matches"]
                if any(x.get("expired") for x in rows):raise ValueError("资源已过期，停止使用")
                if any(x.get("is_vip") is True for x in rows):legacy.add((cat,rid))
                if cat=="sticker" and not isolated_probe:
                    raise ValueError("旧贴纸请通过 add_selected_sticker 重新核验")
                continue
            else:
                cls=engine.ASSET_ENUM_MAP.get("text_loop" if cat=="text_caption" else cat)
                if cls and isinstance(v,str):
                    entry=engine._resolve_enum(cls,v)
                    if entry and getattr(entry.value,"is_vip",False):
                        legacy.add((cat,str(entry.value.resource_id)))
                continue
            if not isolated_probe:reviews.append((slot,rid,n.get("native_reviews",{}).get(slot+":"+rid)))
            seen.add((online.kind(slot),rid))
    for cat,rid in legacy:legacy_rights(cat,rid)
    if not seen:return seen
    from concurrent.futures import ThreadPoolExecutor
    member=online.membership()
    def verify(pair):
        t,rid=pair
        result=online.acquire(t,rid,check_only=True,member_state=member)
        if result.get("status")!="local_package_only":raise ValueError(result.get("hint","单项复核未通过"))

    with ThreadPoolExecutor(max_workers=3) as pool:list(pool.map(verify,sorted(seen)))
    for args in reviews:validate_review(*args)
    return seen

def patch_for(n,t,slot,rid,duration,intensity,replace):
    if t=="sticker":raise ValueError("贴纸请使用独立轨 add_selected_sticker")
    required="text" if t in ("font","anim_text") else "video"
    if n["track_type"]!=required:raise ValueError("目标必须是 "+required+" 片段")
    key=ref(slot,rid)
    if t=="effect":
        effects=list(n.get("effects") or [])
        if not any(isinstance(x,dict) and x.get("name")==key for x in effects):
            effects.append({"kind":"scene","name":key})
        return {"effects":effects}
    if t=="font":field="font_name";changes={}
    elif t=="filter":
        if not 0<=intensity<=100:raise ValueError("滤镜强度 0–100")
        field="filter_name";changes={"filter_intensity":intensity}
    else:
        phase=slot.split("_")[1];field=phase+"_animation";changes={}
        if phase=="caption":
            if any(n.get(k+"_animation") for k in ("intro","outro","loop")):
                raise ValueError("逐字字幕动效与其他文字动效互斥，请先预览并移除冲突项")
        elif phase!="loop":
            sec=duration if duration is not None else (n["duration_sec"] if phase=="group" else min(.6,n["duration_sec"]))
            if not math.isfinite(sec) or not 0<sec<=n["duration_sec"]:raise ValueError("动效时长超出片段")
            changes[phase+"_duration_sec"]=sec
    if n.get(field) and n[field]!=key and not replace:raise ValueError("该位置已有素材；确认替换才可传 replace=True")
    changes[field]=key
    return changes

def apply(project_id,node_id,expected_revision,t,rid,slot,duration,intensity,replace,commit,review_token=None,visual_approved=False):
    t=online.kind(t)
    p=engine.load_project(project_id)
    if engine.revision(p)!=expected_revision:raise ValueError("工程已变，重新 find_nodes")
    n=next((x for x in p["nodes"] if x["node_id"]==node_id),None)
    if not n:raise ValueError("找不到指定片段")
    d=get(t,rid);slot=role(t,d["slots"],slot)
    changes=patch_for(n,t,slot,rid,duration,intensity,replace)
    n.update(engine.normalize_patch(n,changes))
    if commit:
        approve(n,slot,rid,review_token,visual_approved)
        engine.save_project(p,expected_revision=expected_revision)
    return dict(committed=commit,project_id=project_id,node_id=node_id,slot=slot,title=d["title"],patch=changes,
                revision=engine.revision(p) if commit else expected_revision,client_verified=False,
                compare_without=COMPARE[t],next_step="sync_to_jianying (new draft)" if commit else "commit=true")

def probe(t,rid,slot):
    from . import resources
    t=online.kind(t)
    if slot and slot not in SLOTS[t]:raise ValueError("该 slot 不适用")
    r=online.acquire(t,rid,probe_slot=slot or "")
    if r.get("status")!="local_package_only":return r
    d=get(t,rid);slot=role(t,d["slots"],slot)
    info=resources.prepare_resource_probe_draft(slot,resource_id=rid,selected_item=d)
    # Pin the exact generated draft BEFORE the first native comparison.
    import hashlib
    dc=Path(info["probe_draft_path"])/"draft_content.json"
    stamp=engine.BASE_DIR/"probes"/info["probe_draft_name"]/"origin.json"
    with stamp.open("x",encoding="utf8") as f:
        json.dump(dict(binding=get(t,rid),slot=slot,draft_hash=hashlib.sha256(dc.read_bytes()).hexdigest()),f)
    info.pop("manual_assist_steps",None)
    info["next_step"]="review_online_probe"
    info.update(compare_without=COMPARE[t],slot=slot,package_status=r["status"],download_attempted=r["download_attempted"])
    return info

def review(name):
    """Evaluate native paired frames, excluding timestamps and labels. Never equate pixel delta with approval."""
    from . import native_bridge,client_assets
    from PIL import Image
    import numpy as np
    import time
    entry=client_assets.probe_info(name)
    if not entry or not re.fullmatch("JY[0-9]{10}",name):raise ValueError("只回看已登记的随机隔离试样")
    cat=entry["category"];t=online.kind(cat);rid=entry["rid"]
    if not rid or not str(rid).isdecimal():raise ValueError("缺少精确资源 ID")
    draft=Path(entry["draft"])
    root=engine.detect_jianying_drafts_dir()
    if not root or draft.resolve().parent!=root.resolve():raise ValueError("试样不在本机草稿箱")
    dc=draft/"draft_content.json"
    raw=dc.read_bytes()
    import hashlib
    stamp=engine.BASE_DIR/"probes"/name/"origin.json"
    if not stamp.is_file():raise ValueError("试样缺少创建记录，请重新 probe_online_resource，优先复用已授权包")
    origin=json.loads(stamp.read_bytes())
    if origin.get("draft_hash")!=hashlib.sha256(raw).hexdigest() or origin.get("slot")!=cat:
        raise ValueError("原生试样已变化，不签发凭据。请重新创建独立试样")
    rights=online.acquire(t,rid,check_only=True)
    if rights.get("status")!="local_package_only":raise ValueError(rights.get("hint","权限复核未通过"))
    if origin.get("binding")!=get(t,rid):raise ValueError("试样对应的素材已变化，需重新试样")
    def contains(value):
        if isinstance(value,dict):
            fval=value.get("font")
            fid=str(fval.get("id","")) if isinstance(fval,dict) else ""
            return str(value.get("resource_id",""))==rid or fid==rid or any(contains(v) for v in value.values())
        if isinstance(value,list):return any(contains(v) for v in value)
        if isinstance(value,str) and value.startswith("{"):return contains(catalog.obj(value))
        return False
    if not raw.removeprefix(b"\xef\xbb\xbf").lstrip().startswith(b"{") or not contains(json.loads(raw)["materials"]):
        raise ValueError("试样非明文或未写入目标编号，不将画面归因于该素材")
    times=[.04,.20,.41,.9]
    if cat.endswith("_outro"):times=[2.01,2.17,2.33,2.46] if t=="anim_video" else [2.52,2.66,2.81,2.95]
    elif cat.endswith(("_loop","_group","_caption")) or t in ("effect","sticker"):times=[.08,.42,1.12,1.97]
    for i in range(3):
        try:
            result=native_bridge.render_lyra_preview(str(draft),timestamps_sec=times,columns=4,rows=2,
                short_side=230,layout="grid",compare_without=COMPARE[t],timeout_sec=70)
            break
        except RuntimeError as e:
            if "draft not found" not in str(e).lower() or i==2:raise ValueError("剪映原生预览未完成；请检查试样是否被索引，勿重新下载") from None
            time.sleep(1.5)
    if raw!=dc.read_bytes():raise ValueError("回看期间试样发生改变，请重核")
    path=Path(result["grid_image_path"])
    img=Image.open(path).convert("RGB")
    manifest=json.loads((Path(result["output_dir"])/"manifest.json").read_text("utf8"))
    pairs={}
    for f in manifest.get("frame_details",[]):
        if f.get("grid_index",0)!=0:continue
        x,y,w,h=f["image_rect"]
        if not (0<=x<x+w<=img.width and 0<=y<y+h<=img.height):continue
        pairs.setdefault(f["timestamp_ms"],{})[f["variant"]]=np.asarray(img.crop((x,y,x+w,y+h)),dtype=np.int16)
    scores=[]
    for ms,p in sorted(pairs.items()):
        a=p.get("current");b=p.get("without-"+COMPARE[t])
        if a is None or b is None or a.shape!=b.shape:continue
        delta=np.abs(a-b)
        scores.append(dict(ms=ms,mean=round(float(delta.mean()),3),changed_pixels=int((delta.max(axis=2)>36).sum())))
    status="visual_review_required" if len(scores)==4 and any(s["changed_pixels"]>=40 for s in scores) else "inconclusive"
    return dict(status=status,probe_draft_name=name,category=cat,resource_id=rid,name=entry["name"],native_frame_pairs=scores,
        review_token=issue_review(name,cat,rid,raw,status),visual_approval=False,hint="上排禁用该类效果，下排当前画面。差异仅作线索，必须看图判断；无差异或缺帧不可宣布成功。"),path.read_bytes()
