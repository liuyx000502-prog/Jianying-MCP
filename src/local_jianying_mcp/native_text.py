"""Only edit a verified plain subtitle using background typed draft operations. Never write native draft files."""
from pathlib import Path
import copy,json,os,time,uuid,hashlib,re,unicodedata
from . import engine as e,native_bridge as nb

def require(ok,msg):
    if not ok:raise ValueError(msg)

def read(path):
    result=nb.read_native_draft(str(path),include_xml=False,scope="full")
    data=result.get("extract")
    if isinstance(data,str):data=json.loads(data)
    require(isinstance(data,list) and data and data[0]["type"]=="draft","原生读取失败")
    return data

def target(data,sid):
    hits=[v for v in data if v.get("id")==sid and v["type"]=="text"]
    require(len(hits)==1,"字幕 ID 不唯一")
    return hits[0]

def content(v):
    return json.loads(v["attributes"]["content"])

def plain(v):
    c=content(v)
    ts=(v.get("text_search") or {}).get("content")
    require(len(c.get("styles",[]))==1 and not (v.get("attributes") or {}).get("caption_template")
            and ts is not None and c.get("text")==ts,"仅支持单一样式普通字幕")
    return c["text"]

from . import consistency as cc
media_stamp=cc.stamp
capture_sources=cc.sources

def _field(out,nid,key,old,new):
    import math
    if new is None:return
    require(type(new) in (int,float) and math.isfinite(new),"异常参数："+key)
    if old is None or not math.isclose(old,new,rel_tol=1e-6,abs_tol=1e-6):
        out.append(dict(node_id=nid,field=key,before=old,after=new))

def plan(project,base,data):
    tracks=[(v["id"],v["attributes"]["segments"]) for v in data if v["type"]=="track"]
    expected=[(v["id"],v["segments"]) for v in base["baseline_tracks"]]
    require(tracks==expected,"轨道或片段身份、顺序发生变化，停止")
    unreadable=[]
    for track,expected_track in zip((v for v in data if v["type"]=="track"),base["baseline_tracks"]):
        names=[obj[k] for obj in (track,track["attributes"]) for k in ("name","track_name","display_name")
               if k in obj and obj[k] is not None]
        if not names:unreadable.append(track["id"])
        for name in names:
            require(name==expected_track.get("name"),"轨道改名，停止："+track["id"])
    tid=data[0]["id"]
    require(tid and base.get("native_timeline_id",tid)==tid,"时间线已变更")
    nodes={n["node_id"]:n for n in project["nodes"]}
    old={n["node_id"]:n for n in base["baseline_project_nodes"]}
    ids={m["node_id"]:m["segment_id"] for m in base["node_segment_map"]}
    require(len(nodes)==len(project["nodes"]) and nodes.keys()==old.keys()==ids.keys(),"托管节点结构变化")
    byid={v["id"]:v for v in data}
    require(len(byid)==len(data),"片段 ID 重复")
    require(len(ids)==len(set(ids.values())) and all(ids.values()),"托管映射不唯一")
    track_for={sid:v["attributes"] for v in data if v["type"]=="track" for sid in v["attributes"]["segments"]}
    paths={}
    pending=[]
    manual=[]
    for nid,node in nodes.items():
        sid=ids[nid]
        item=byid[sid]
        before=old[nid]
        diff={k for k in node.keys()|before.keys() if node.get(k)!=before.get(k)}
        kind=before["track_type"]
        oldseg=base.get("baseline_segments",{}).get(sid,{})
        observe_track=track_for[sid]
        cc.observe(before,oldseg,item,observe_track,manual)
        attrs=item.get("attributes",{})
        layout=item.get("layout",{})
        require(item["type"]==kind,"片段类型变化："+sid)
        if kind in ("video","audio"):
            origin=oldseg.get("file_path") or before.get("file_path")
            source=attrs.get("source")
            require(isinstance(source,str) and source and origin and Path(source).is_absolute()
                    and os.path.normcase(os.path.normpath(origin))==os.path.normcase(os.path.normpath(source)),
                    "素材路径变化或缺失，停止："+sid)
            paths[sid]=dict(track_type=kind,file_path=origin)
            _field(manual,nid,"volume",oldseg.get("volume",before.get("volume",1)),attrs.get("volume"))
        if kind in ("video","text"):
            for key,field,default in (("scale_x","scale_x",1),("scale_y","scale_y",1),
                                      ("position_x","transform_x",0),("position_y","transform_y",0),
                                      ("rotation","rotation",0)):
                _field(manual,nid,key,before.get(field,default),layout.get(key))
        if kind=="text":
            value=item.get("text_search",{}).get("content")
            if value is not None and before.get("text")!=value:
                manual.append(dict(node_id=nid,field="text",before=before.get("text"),after=value))
        if not diff:continue
        require(diff=={"text"} and node["track_type"]=="text","只支持修改一条已有字幕的文字")
        current=plain(item)
        new=node["text"]
        require(current in (before["text"],new),"同一字幕已被手改，禁止覆盖")
        def _valid_single_line(s):
            return bool(s and s.strip()) and not s.startswith("-") and all(
                c not in "\r\n\t\x0b\x0c\x85\u2028\u2029" and unicodedata.category(c) not in ("Cc","Zl","Zp")
                for c in s
            )
        require(_valid_single_line(current) and _valid_single_line(new) and len(new)<=500,"需要非空、单行普通文字")
        require(sum(v.get("text_search",{}).get("content")==current for v in data)==1,"存在重复字幕，不能唯一定位")
        require(not any(v["attributes"].get("lock") for v in data if v["type"]=="track" and sid in v["attributes"]["segments"]),"字幕轨已锁定")
        pending.append(dict(node_id=nid,segment_id=sid,before=current,after=new))
    report=cc.source_report(base,cc.sources(paths))
    require(not report["changed_sources"],"同路径素材被替换或修改："+",".join(report["changed_sources"]))
    if manual:
        try:cc.project_after(project,base,manual,data)
        except (ValueError,TypeError,KeyError,OverflowError) as exc:
            raise ValueError("手改字段无法安全回填："+str(exc)) from exc
    details=dict(timeline_id=tid,user_changes=manual,readback_digest=e.digest(data),
                 unverified_track_names=unreadable,**report)
    if not pending:return dict(change=None,**details)
    require(len(pending)==1,"没有待提交的单条字幕变化，或本次修改超过一条")
    return dict(change=pending[0],**details)

def fingerprint(path):
    h=hashlib.sha256()
    files=[path/"draft_content.json",path/"Timelines"/"project.json"]
    files.extend(sorted((path/"Timelines").glob("*/draft_content.json")))
    for f in files:
        if f.is_file():
            require(f.resolve().is_relative_to(path.resolve()),"时间线路径越界")
            h.update(str(f.relative_to(path)).encode()+b"\0"+hashlib.sha256(f.read_bytes()).digest())
    return h.hexdigest()

def offline(path,tid):
    root=e.detect_jianying_drafts_dir()
    require(root and path.resolve().parent==root.resolve() and path.name.strip()==path.name
            and not any(c in path.name for c in "?#%"),"后台仅支持剪映默认草稿箱中的明确目标")
    require(len(list((path/"Timelines").glob("*/draft_content.json")))<=1,"多时间线工程禁止自动提交")
    b=nb.discover_http_bridge()
    if b.get("available"):
        code,state=nb._http_json(b["origin"],"/editor/state",b["token"],method="GET",protocol=b["protocol"],timeout_sec=4)
        require(code==200 and "projectId" in state and not state.get("openingProjectId")
                and state.get("projectName")!=path.name and state.get("timelineId")!=tid
                and state.get("projectId")!=tid,"请先关闭目标草稿，避免内存中的旧版覆盖结果")
    else:
        import win32gui
        windows=[]
        def inspect(hwnd,_):
            title=win32gui.GetWindowText(hwnd) or ""
            if title=="剪映专业版" or "剪映专业版" in title:windows.append(hwnd)
        win32gui.EnumWindows(inspect,None)
        require(not windows,"无法确认剪映活动工程，请先退出剪映")
    lock=path/".locked"
    if lock.exists():
        import win32file
        try:
            handle=win32file.CreateFile(str(lock),0x80000000,0,None,3,0,None)
            try:pass
            finally:handle.Close()
        except Exception as exc:
            if getattr(exc,"winerror",None)!=2:raise

def write(path,sid,text):
    require(re.fullmatch(r"[A-Fa-f0-9-]{32,36}",sid) and not text.startswith("-"),"无效片段ID或字幕参数")
    result=nb.run_lyra_cli(["draft","text","content","--ref","local://"+path.name,
                            "--seg-id",sid,"--content",text],timeout_sec=25)
    payload=result.get("payload") or {}
    affected=(payload.get("result") or {}).get("affected_segments") or []
    require(result.get("ok") and payload.get("err_code")==0 and not payload.get("warnings")
            and len(affected)==1 and affected[0].get("segment_id")==sid
            and affected[0].get("operator")=="update" and affected[0].get("segment_type")=="segment_text",
            "剪映未确认唯一目标写入："+str(payload.get("err_msg",""))[:100])

def normalized(data,sid):
    d=copy.deepcopy(data)
    v=target(d,sid)
    c=content(v)
    c.pop("text")
    c["styles"][0].pop("range",None)
    v["attributes"]["content"]=c
    v["text_search"].pop("content")
    return d

def commit(project_id,pv,confirmed,pull=False):
    from . import sync_guard as sg
    mode="native_pull" if pull else "native_text"
    require(pv.get("sync_mode")==mode and not pv.get("conflicts") and not pv.get("missing_source_baselines"),"原生同步条件不满足")
    if pull:require(not pv["change"] and pv["user_changes"],"没有可回填的手改")
    if not confirmed:return dict(pv,status="preview",committed=False)
    path=Path(pv["draft_path"])
    ch=pv["change"]
    sid=ch["segment_id"] if ch else None
    tid=pv["timeline_id"]
    with e.project_guard(project_id):
        bf=sg._baseline_file(project_id)
        previous=bf.read_bytes()
        base=json.loads(previous)
        pf=e._project_file(project_id)
        saved=pf.read_bytes()
        proj=json.loads(saved)
        require(e.revision(proj)==pv["project_revision"] and Path(proj["last_synced_draft"]).resolve()==path.resolve()==Path(base["draft_path"]).resolve(),"工程或追踪路径变化")
        require(base.get("project_id")==project_id and proj["project_id"]==project_id,"托管ID不一致")
        data=read(path)
        current=plan(proj,base,data)
        require(current["change"]==ch and current["source_stamps"]==pv["source_stamps"]
                and e.digest(data)==pv["readback_digest"],"预演已过期")
        offline(path,tid)
        require(fingerprint(path)==pv["expected_draft_hash"],"草稿变化，请重新预演")
        journal=sg._sync_history_dir(project_id)/("native-"+uuid.uuid4().hex+".json")
        projected,segments=cc.project_after(proj,base,current["user_changes"],data)
        if projected!=proj:projected["updated_at"]=e._now_iso()
        journal.write_text(json.dumps(dict(change=ch,before=base,before_project=proj,draft_path=str(path)),ensure_ascii=False),"utf8")
        tmp=bf.with_suffix("."+uuid.uuid4().hex+".tmp")
        wrote=bool(ch and ch["before"]!=ch["after"])
        write_attempted=False
        marker=cc.start(project_id,mode,path,journal)
        project_tmp=pf.with_suffix("."+uuid.uuid4().hex+".tmp")
        project_raw=json.dumps(projected,ensure_ascii=False,allow_nan=False).encode("utf8") if projected!=proj else saved
        try:
            require(fingerprint(path)==pv["expected_draft_hash"] and pf.read_bytes()==saved and bf.read_bytes()==previous,"发布前变化")
            if wrote:
                write_attempted=True
                write(path,sid,ch["after"])
            for _ in range(4):
                time.sleep(.45)
                sha=fingerprint(path)
                after=read(path)
                if (not wrote or plain(target(after,sid))==ch["after"]) and fingerprint(path)==sha:break
            else:raise OSError("剪映未保存目标文字")
            if wrote:require(normalized(data,sid)==normalized(after,sid),"非目标内容或样式发生变化")
            else:require(after==data and sha==pv["expected_draft_hash"],"回填期间原草稿变化")
            offline(path,tid)
            require(pf.read_bytes()==saved and bf.read_bytes()==previous and fingerprint(path)==sha,"提交期间工程变化")
            after_paths={}
            for item in after:
                if item.get("type") in ("video","audio") and item.get("id") in current["source_stamps"]:
                    src=(item.get("attributes") or {}).get("source")
                    if src:after_paths[item["id"]]=dict(track_type=item["type"],file_path=src)
            require(cc.sources(after_paths)==current["source_stamps"],"提交期间素材变化")
            updated=dict(copy.deepcopy(base),source_stamps=current["source_stamps"],project_revision=e.revision(projected),baseline_project_nodes=projected["nodes"],native_timeline_id=tid,
                         native_digest=e.digest(after),draft_content_hash=sha,synced_at=e._now_iso())
            updated["baseline_segments"]=segments
            if project_raw!=saved:
                project_tmp.write_bytes(project_raw)
                require(pf.read_bytes()==saved,"工程有并发修改")
                project_tmp.replace(pf)
                require(pf.read_bytes()==project_raw,"手改回填写入失败")
            tmp.write_text(json.dumps(updated,ensure_ascii=False),"utf8")
            published=tmp.read_bytes()
            tmp.replace(bf)
            require(json.loads(bf.read_bytes())==updated and pf.read_bytes()==project_raw and fingerprint(path)==sha,"原生提交回读异常")
            marker.unlink()
        except BaseException as ex:
            rollback="未修改或未确认；请核对"
            rollback_errs=[]
            try:
                if 'published' in locals() and (not bf.exists() or bf.read_bytes()==published):
                    tmp.write_bytes(previous)
                    tmp.replace(bf)
                    require(bf.read_bytes()==previous,"基线恢复失败")
            except Exception as rexc:rollback_errs.append(str(rexc))
            try:
                if pf.read_bytes()!=saved:
                    require(pf.read_bytes()==project_raw,"存在其他工程变更，保留中断记录")
                    project_tmp.write_bytes(saved)
                    project_tmp.replace(pf)
                    require(pf.read_bytes()==saved,"工程回退失败")
            except Exception as rexc:rollback_errs.append(str(rexc))
            if write_attempted:
                try:
                    undo_sha=fingerprint(path)
                    latest=read(path)
                    if latest==data:rollback="原稿未变"
                    elif (plain(target(latest,sid))==ch["after"] and normalized(latest,sid)==normalized(data,sid)
                          and pf.read_bytes()==saved):
                        offline(path,tid)
                        require(fingerprint(path)==undo_sha,"回退前草稿变化")
                        write(path,sid,ch["before"])
                        time.sleep(.8)
                        restored=read(path)
                        if normalized(restored,sid)==normalized(data,sid) and plain(target(restored,sid))==ch["before"]:rollback="已回退并复核"
                except Exception:pass
            else:
                rollback="原稿未变"
            if not rollback_errs and bf.read_bytes()==previous and pf.read_bytes()==saved and (not write_attempted or rollback in ("已回退并复核","原稿未变")):
                marker.unlink(missing_ok=True)
            raise RuntimeError(f"{ex}；{rollback}；记录 {journal.name}") from ex
        finally:
            tmp.unlink(missing_ok=True)
            project_tmp.unlink(missing_ok=True)
    return dict(status="native_pull_verified" if pull else ("native_text_verified" if wrote else "already_applied_verified"),committed=True,mirrored=current["user_changes"],
                draft_path=str(path),project_revision=e.revision(projected),draft_content_hash=sha,
                change=ch,other_native_fields_unchanged=True,journal=journal.name)
