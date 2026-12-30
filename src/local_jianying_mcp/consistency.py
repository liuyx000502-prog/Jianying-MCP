"""Shared source validation, state projection and interrupted-write barriers."""
import copy,hashlib,json,math,os,uuid
from pathlib import Path
from . import engine as e

def check(ok,msg):
    if not ok:raise ValueError(msg)

def marker(pid):
    return e._project_file(pid).with_suffix(".sync-pending")

def start(pid,operation,path,backup=None):
    """Called under project_guard. A killed worker leaves a durable stop marker."""
    p=marker(pid)
    with p.open("x",encoding="utf8") as f:
        json.dump(dict(operation=operation,project_id=pid,draft=str(path),backup=str(backup or ""),
                       time=e._now_iso()),f,ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    return p

def stamp(source):
    path=Path(source)
    def stat():
        st=path.stat()
        return [st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns]
    a=stat()
    with path.open("rb") as f:
        digest=hashlib.file_digest(f,"sha256").hexdigest()
    check(stat()==a,"读取期间素材变化")
    return a+[digest]

def sources(segments,required=True):
    cache={}
    result={}
    for sid,seg in segments.items():
        path=seg.get("file_path")
        if seg.get("track_type") not in ("video","audio"):continue
        if not path:
            check(not required,"未找到素材路径："+sid)
            continue
        key=os.path.normcase(os.path.normpath(path))
        if key not in cache:
            try:cache[key]=stamp(path)
            except OSError as exc:
                if required:raise ValueError("素材无法读取："+sid) from exc
                continue
        result[sid]=cache[key]
    return result

def source_report(base,stamps):
    prior=base.get("source_stamps",{})
    changed=[]
    weak=[]
    for sid,now in stamps.items():
        prev=prior.get(sid)
        if prev:
            if len(prev)==5 and len(now)==5:
                if prev[2]!=now[2] or prev[4]!=now[4]:
                    changed.append(sid)
            elif len(prev) not in (4,5) or prev!=now[:len(prev)]:
                changed.append(sid)
        if not prev or len(prev)<5:weak.append(sid)
    return dict(source_stamps=stamps,changed_sources=sorted(changed),missing_source_baselines=sorted(weak),
                source_digest=e.digest([base.get("project_id"),base.get("draft_path"),stamps]))

def confirm(pid,pv,token,commit):
    """Explicitly accept current media, never replace an established mismatching fingerprint."""
    from . import sync_guard as sg
    check(pv.get("missing_source_baselines") and not pv.get("changed_sources") and not pv.get("conflicts"),
          "不能覆盖已有冲突或无待核对的旧素材")
    check(token and token==pv["source_digest"],"请核对素材并传回 expected_source_digest")
    if not commit:return dict(pv,committed=False,status="preview")
    with e.project_guard(pid):
        bf=sg._baseline_file(pid)
        before=bf.read_bytes()
        b=json.loads(before)
        latest=sg.preview_draft_sync(pid)
        check(not latest.get("conflicts") and not latest.get("changed_sources") and latest.get("missing_source_baselines")
              and all(pv.get(k)==latest.get(k) for k in ("project_revision","expected_draft_hash","source_digest","draft_path")),
              "工程、素材或草稿已变更")
        b["source_stamps"]=latest["source_stamps"]
        b["sources_confirmed_at"]=e._now_iso()
        tmp=bf.with_suffix("."+uuid.uuid4().hex+".tmp")
        try:
            tmp.write_text(json.dumps(b,ensure_ascii=False),"utf8")
            check(bf.read_bytes()==before,"同步基线已变化")
            tmp.replace(bf)
            check(json.loads(bf.read_bytes())==b,"素材基线写入失败")
        finally:tmp.unlink(missing_ok=True)
        return dict(status="sources_confirmed",committed=True,source_digest=token,draft_edited=False)

def value(a,b):
    return (isinstance(a,(int,float)) and isinstance(b,(int,float)) and math.isclose(a,b,abs_tol=1e-6,rel_tol=1e-8)) or a==b

def observe(node,segment,item,track,manual):
    """CLI timeline fields are milliseconds; source attributes and text_search are microseconds."""
    nid=node["node_id"]
    attr=item.get("attributes",{})
    tl=item.get("timeline",{})
    ts=item.get("text_search",{})
    def delta(key,old,new):
        if not value(old,new):manual.append(dict(node_id=nid,field=key,before=old,after=new))
    for key,api in (("target_start_us","start"),("target_duration_us","duration")):
        before=segment.get(key)
        if before is None:continue
        if api+"_us" in ts:now=int(ts[api+"_us"])
        elif api+".ms" in tl:
            now=round(tl[api+".ms"]*1000)
            if abs(now-before)<1000:continue
        else:continue
        if before!=now:manual.append(dict(node_id=nid,field=key,before=before,after=now))
    for key,api in (("source_start_us","start.ms"),("source_duration_us","duration.ms")):
        if segment.get(key) is not None and api in attr and segment[key]!=attr[api]:
            manual.append(dict(node_id=nid,field=key,before=segment[key],after=attr[api]))
    if "speed" in attr:delta("speed",segment.get("speed") or node.get("speed",1),attr["speed"])
    if "crop" in attr:delta("crop",segment.get("native_crop",[0,0,1,1]),attr["crop"])
    for key in ("mute","hide","lock"):
        if key in track:delta("track_"+key,segment.get("track_"+key,False),track[key])

def project_after(project,base,changes,data):
    from . import sync_guard as sg
    out=copy.deepcopy(project)
    segs=copy.deepcopy(base["baseline_segments"])
    bynode={n["node_id"]:n for n in out["nodes"]}
    ids={m["node_id"]:m["segment_id"] for m in base["node_segment_map"]}
    timing=set()
    for change in changes:
        nid=change["node_id"]
        node=bynode[nid]
        seg=segs[ids[nid]]
        key=change["field"]
        new=change["after"]
        if key in sg.TIMING:
            timing.add(nid)
            seg[key]=new
        elif key=="crop":seg["native_crop"]=new
        elif key.startswith("track_"):seg[key]=new
        elif key in ("scale_x","scale_y","rotation","volume","position_x","position_y","text"):
            field={"position_x":"transform_x","position_y":"transform_y"}.get(key,key)
            node[field]=new
            if key in ("volume","text"):seg[key]=new
    for nid in timing:
        node=bynode[nid];seg=segs[ids[nid]]
        sg._mirror_timing(node,seg,out)
    for nid,sid in ids.items():
        node=bynode[nid]
        if node["track_type"]=="text":segs[sid]["text"]=node["text"]
    return out,segs
