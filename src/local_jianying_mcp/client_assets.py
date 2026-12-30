"""Local, non-authoritative resource labels and isolated client download observation."""
from __future__ import annotations
import json
from pathlib import Path
import time
import uuid
from . import catalog,engine

def _record(cat, rid, name, source, eid=""):
    return dict(category=cat,resource_id=rid,effect_id=eid,name=name,source=source,
                searchable=True,compilable=False,native=False,client_verified=False,is_vip=None,
                downloaded=False,cache_present=False,resource_status="unknown",expired=False)

def _labels():
    return engine.BASE_DIR/"local_state"/"observations.json"

def _read_labels():
    path=_labels()
    if not path.exists():return []
    data=json.loads(path.read_text("utf8"))
    if not isinstance(data,list):raise ValueError("本机标注格式错误")
    return data

def add_observations(rows,root,buckets):
    known={i for r in rows.values() for i in (r["resource_id"],r.get("effect_id"))}
    for r in _read_labels():
        if r["root"]!=str(root.resolve()):continue
        cat,rid=r["category"],r["id"]
        if rid in known:continue
        ids=buckets["artistEffect" if cat=="flower" else "effect"]
        if rid in ids:
            rows[cat,rid]=_record(cat,rid,r["name"],"local_observation")

def remember(category,resource_id,name):
    from .resources import PANEL_HINTS
    rid=str(resource_id)
    if category not in PANEL_HINTS or not rid.isascii() or not rid.isdigit() or not 1<=len(rid)<=24:
        raise ValueError("请输入明确分类和数字缓存编号")
    name=name.strip()
    if not name or len(name)>96 or not name.isprintable() or "://" in name:
        raise ValueError("仅接受面板显示名称")
    root=catalog.get_cache_root()
    if not catalog.inspect_local_cache(category,rid)["downloaded"]:
        raise ValueError("未找到有效的本机素材负载")
    rows,_=catalog._current_index()
    if any(r["source"]!="local_observation" and rid in (r["resource_id"],r.get("effect_id")) for r in rows):
        raise ValueError("目录已有此编号，不能用手工名称覆盖")
    entry=dict(root=str(root.resolve()),category=category,id=rid,name=name)
    old=_read_labels()
    keep=[r for r in old if (r["root"],r["id"])!=(entry["root"],rid)]
    if len(keep)!=len(old) and entry not in old:raise ValueError("该编号已有不同标注，拒绝替换")
    dest=_labels()
    dest.parent.mkdir(parents=True,exist_ok=True)
    tmp=dest.with_suffix("."+uuid.uuid4().hex+".tmp")
    tmp.write_text(json.dumps(keep+[entry],ensure_ascii=False),"utf8")
    tmp.replace(dest)
    catalog.clear_cache()
    return dict(name=name,category=category,resource_id=rid,source="local_observation",compilable=False,
                client_verified=False,hint="仅记录本机观察，未猜测原生效果编号，不能据此自动写入工程")

def disk_only(category,rid,eid,rows):
    code=str(rid or eid)
    if not code.isascii() or not code.isdigit() or len(code)>24:return None
    if any(code in (r["resource_id"],r.get("effect_id")) for r in rows):return None
    kinds=["flower","effect"] if category=="all" else [category]
    for kind in kinds:
        probe=catalog.inspect_local_cache(kind,code)
        if not probe["cache_dir_exists"]:continue
        hit=_record("unclassified",rid or "","缓存 "+code,"disk_only",eid or "")
        hit.update(downloaded=probe["downloaded"],resource_status=probe["cache_status"],
                   cache_present=probe["downloaded"],cache_reason=probe["cache_reason"],
                   preview_available=False,category_verified=False)
        return hit

def save_probe(folder,assets,resource,issued):
    entry={"issued":issued,"draft":str(folder.resolve()),"category":resource["category"],
           "rid":resource["resource_id"],"eid":resource.get("effect_id",""),"name":resource["name"]}
    (assets/"resource-probe.json").write_text(json.dumps(entry,ensure_ascii=False),"utf8")

def probe_info(name):
    if not name or name in (".","..") or engine._sanitize_name(name)!=name or Path(name).name!=name:
        raise ValueError("无效的试样草稿名")
    path=engine.BASE_DIR/"probes"/name/"resource-probe.json"
    if not path.is_file():return None
    entry=json.loads(path.read_text("utf8"))
    folder=Path(entry["draft"])
    if folder.name!=name or folder.is_symlink() or folder.is_junction():return None
    return entry

def watch(category,rid,eid,seconds):
    seconds=max(0,min(float(seconds),90))
    deadline=time.monotonic()+seconds
    good=0
    while True:
        info=catalog.inspect_local_cache(category,rid,eid)
        good=good+1 if info["downloaded"] else 0
        if good>=2 or not seconds or time.monotonic()>=deadline:
            return info
        time.sleep(min(.45,max(0,deadline-time.monotonic())))
