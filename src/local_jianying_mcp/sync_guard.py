"""用户手改保护与三方工程同步模块（V3.2 第 2 项）。

能力：
1. 每次 sync_to_jianying 写入草稿时，保存同步基线（含版本哈希、各节点关键字段快照与原草稿未知轨/字段信息）。
2. 三方比对：baseline（上次同步基线） vs user_draft（用户在剪映里当前草稿） vs agent_project（托管工程最新变更）。
3. 先预览差异（preview_draft_sync），再按 expected_revision + expected_draft_hash 提交（commit_draft_sync）。
4. 可确认的独立变更（如用户改字幕、Agent 改视频切点）自动无损合并，保留用户手改及全部未知字段/未知轨道；
   同一字段冲突或加密草稿无法可靠无损写回时，立即停止覆盖，提供新分支草稿选项，并支持完整回滚恢复。
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import shutil
import uuid
from pathlib import Path
from typing import Any

from . import engine, native_bridge, tracks, consistency as cc


def _baselines_dir() -> Path:
    d = engine.PROJECTS_DIR / ".sync_baselines"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _baseline_file(project_id: str) -> Path:
    return _baselines_dir() / f"{engine.digest(project_id)}.json"


def _sync_history_dir(project_id: str) -> Path:
    d = engine.PROJECTS_DIR / ".sync_history" / engine.digest(project_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _draft_content_hash(draft_path: Path) -> str:
    dc = draft_path / "draft_content.json"
    if not dc.is_file():
        return "missing"
    raw = dc.read_bytes()
    return hashlib.sha256(raw).hexdigest()


def _is_plain_json_draft(draft_path: Path) -> bool:
    dc = draft_path / "draft_content.json"
    if not dc.is_file():
        return False
    with dc.open("rb") as f:
        head = f.read(4096).removeprefix(b"\xef\xbb\xbf").lstrip()
        while not head and (block := f.read(4096)):
            head = block.lstrip()
    return head.startswith(b"{")


def _extract_text_from_material(mat: dict[str, Any]) -> str:
    raw = mat.get("content")
    if isinstance(raw, str):
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict) and "text" in obj:
                return str(obj["text"])
        except Exception:
            return raw
    return str(raw or "")


def _canonicalize_plain_draft(draft_content: dict[str, Any], node_map: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """将明文 draft_content.json 抽取为可按节点/轨道比对的规范化视图，同时识别未知轨道与未知字段。"""
    materials = draft_content.get("materials") or {}
    videos_by_id = {m.get("id"): m for m in (materials.get("videos") or []) if isinstance(m, dict)}
    audios_by_id = {m.get("id"): m for m in (materials.get("audios") or []) if isinstance(m, dict)}
    texts_by_id = {m.get("id"): m for m in (materials.get("texts") or []) if isinstance(m, dict)}

    seg_by_id: dict[str, dict[str, Any]] = {}
    managed_track_ids: set[str] = set()
    known_seg_ids = {m["segment_id"] for m in (node_map or []) if m.get("segment_id")}

    unknown_tracks: list[dict[str, Any]] = []
    for t_idx, tr in enumerate(draft_content.get("tracks") or []):
        t_type = tr.get("type")
        t_id = tr.get("id") or f"track_{t_idx}"
        segs = tr.get("segments") or []
        has_known = False
        for s_idx, seg in enumerate(segs):
            sid = seg.get("id")
            if sid in known_seg_ids:
                has_known = True
            mid = seg.get("material_id")
            tr_tgt = seg.get("target_timerange") or {}
            tr_src = seg.get("source_timerange") or {}
            entry: dict[str, Any] = {
                "segment_id": sid,
                "track_index": t_idx,
                "track_mute":bool(tr.get("mute",int(tr.get("attribute",0)) & 1)),
                "track_id": t_id,
                "track_type": t_type,
                "track_name": tr.get("name"),
                "material_id": mid,
                "target_start_us": int(tr_tgt.get("start") or 0),
                "target_duration_us": int(tr_tgt.get("duration") or 0),
                "source_start_us": int(tr_src.get("start") or 0) if tr_src else None,
                "source_duration_us": int(tr_src.get("duration") or 0) if tr_src else None,
                "speed": seg.get("speed"),
                "volume": seg.get("volume"),
                "clip": copy.deepcopy(seg.get("clip")),
            }
            if t_type == "text" and mid in texts_by_id:
                tmat = texts_by_id[mid]
                entry["text"] = _extract_text_from_material(tmat)
                entry["text_content_raw"] = tmat.get("content")
            elif t_type == "video" and mid in videos_by_id:
                entry["file_path"] = videos_by_id[mid].get("path")
                entry["crop"]=videos_by_id[mid].get("crop")
            elif t_type == "audio" and mid in audios_by_id:
                entry["file_path"] = audios_by_id[mid].get("path")
            if sid:
                seg_by_id[sid] = entry
        if has_known:
            managed_track_ids.add(t_id)
        elif t_type not in ("video", "audio", "text") or (node_map and not has_known):
            unknown_tracks.append({
                "track_id": t_id,
                "type": t_type,
                "name": tr.get("name"),
                "segment_count": len(segs),
            })

    return {
        "segments_by_id": seg_by_id,
        "unknown_tracks": unknown_tracks,
        "top_level_keys": sorted(draft_content.keys()),
    }


def _build_node_segment_map(project: dict[str, Any], draft_content: dict[str, Any]) -> list[dict[str, Any]]:
    """建立托管项目 node_id 与刚编译出的 draft_content.json segment_id 之间的精确映射。"""
    expected_tracks = tracks.ordered(project["nodes"])
    # 按编译顺序对齐：每条轨内按 start_sec 升序排列
    by_track: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for n in sorted(project["nodes"], key=lambda x: float(x["start_sec"])):
        by_track.setdefault((n["track_type"], n["track_name"]), []).append(n)

    mapping: list[dict[str, Any]] = []
    dc_tracks = draft_content.get("tracks") or []
    for (t_type, t_name), dc_tr in zip(expected_tracks, dc_tracks):
        nodes = by_track.get((t_type, t_name), [])
        segs = dc_tr.get("segments") or []
        for n, seg in zip(nodes, segs):
            mapping.append({
                "node_id": n["node_id"],
                "track_type": t_type,
                "track_name": t_name,
                "display_track_name": dc_tr.get("name"),
                "segment_id": seg.get("id"),
                "material_id": seg.get("material_id"),
            })
    return mapping


def _layout(dc):
    return [dict(id=t.get("id"),name=t.get("name"),type=t.get("type"),
                 segments=[s.get("id") for s in t.get("segments",[])])
            for t in dc.get("tracks",[])]

def _track_changes(old,new):
    if old is None:
        return [{"reason":"missing_track_baseline"}]
    out=[]
    for rows in (old,new):
        ids=[r["id"] for r in rows]
        if not all(ids) or len(set(ids))!=len(ids):
            return [{"reason":"ambiguous_track_id"}]
    left,right=({r["id"]:r for r in rows} for rows in (old,new))
    for i,r in enumerate(old):
        k=r["id"]
        if k not in right:
            out.append(dict(reason="track_deleted",before=r))
            if i<len(new) and new[i]["id"] not in left:
                out.append(dict(reason="track_replaced",before=r,after=new[i]))
        else:
            for field,reason in (("name","track_renamed"),("type","track_type_changed"),("segments","track_membership_changed")):
                if r[field]!=right[k][field]:
                    out.append(dict(reason=reason,track_id=k,before=r[field],after=right[k][field]))
    for k,r in right.items():
        if k not in left:out.append(dict(reason="track_added",after=r))
    if [k for k in left if k in right]!=[k for k in right if k in left]:
        out.append(dict(reason="track_reordered",before=list(left),after=list(right)))
    return out

def _verify(project,baseline,target,sha):
    pid=project["project_id"]
    disk=json.loads(engine._project_file(pid).read_bytes())
    stored=load_sync_baseline(pid)
    if (disk!=json.loads(json.dumps(project)) or not stored or stored!=json.loads(json.dumps(baseline))
        or stored["project_id"]!=pid or stored["project_revision"]!=engine.revision(disk)
        or stored["draft_path"]!=str(target.resolve()) or disk.get("last_synced_draft")!=str(target.resolve())
        or stored["draft_content_hash"]!=sha or _draft_content_hash(target)!=sha
        or stored["baseline_tracks"]!=_layout(json.loads((target/"draft_content.json").read_bytes()))):
        raise OSError("同步回读不一致：工程、版本、追踪路径、基线或草稿校验失败")

def record_sync_baseline(project: dict[str, Any], draft_path: Path) -> dict[str, Any]:
    """在 sync_to_jianying 成功后记录完整同步基线快照，用于后续三方差异检测与无损合并。"""
    dc_path = draft_path / "draft_content.json"
    dc = json.loads(dc_path.read_text(encoding="utf-8"))
    node_map = _build_node_segment_map(project, dc)
    canon = _canonicalize_plain_draft(dc, node_map)
    from .native_text import capture_sources

    baseline = {
        "source_stamps":capture_sources(canon["segments_by_id"]),
        "project_id": project["project_id"],
        "project_revision": engine.revision(project),
        "draft_path": str(draft_path.resolve()),
        "draft_name": draft_path.name,
        "draft_content_hash": _draft_content_hash(draft_path),
        "synced_at": engine._now_iso(),
        "node_segment_map": node_map,
        "baseline_project_nodes": copy.deepcopy(project["nodes"]),
        "baseline_segments": canon["segments_by_id"],
        "native_timeline_id":dc.get("id"),"baseline_tracks": _layout(dc),
        "baseline_top_keys": canon["top_level_keys"],
    }
    bf = _baseline_file(project["project_id"])
    if len(node_map)!=len(project["nodes"]) or _track_changes(baseline["baseline_tracks"],baseline["baseline_tracks"]):
        raise ValueError("无法确认全部节点和轨道身份")
    tmp=bf.with_suffix("."+uuid.uuid4().hex+".tmp")
    try:
        tmp.write_text(json.dumps(baseline,ensure_ascii=False,indent=2),encoding="utf8")
        tmp.replace(bf)
    finally:
        tmp.unlink(missing_ok=True)
    _verify(project,baseline,draft_path,baseline["draft_content_hash"])
    return {
        "baseline_file": str(bf),
        "project_revision": baseline["project_revision"],
        "draft_content_hash": baseline["draft_content_hash"],
        "mapped_nodes": len(node_map),
    }


def load_sync_baseline(project_id: str) -> dict[str, Any] | None:
    bf = _baseline_file(project_id)
    if not bf.is_file():
        return None
    return json.loads(bf.read_text(encoding="utf-8"))


def _node_timing_us(node: dict[str, Any], project: dict[str, Any]) -> tuple[int, int, int | None, int | None]:
    from . import timecode
    fps_frac = timecode.project_fps_fraction(project)
    st_us, dur_us = timecode.target_us(node,fps_frac)
    if node["track_type"] in ("video", "audio") and node.get("media_type") != "image":
        spd = float(node.get("speed", 1.0))
        if node.get("source_start_us") is not None:
            src_st_us = int(node["source_start_us"])
        elif node.get("source_start_frame") is not None and node.get("source_fps_rational"):
            src_st_us = timecode.frame_to_us(int(node["source_start_frame"]), node["source_fps_rational"])
        else:
            src_st_us = int(round(float(node.get("source_start_sec", 0.0)) * 1_000_000))
        src_dur_us = int(round(dur_us * spd))
    else:
        src_st_us = None
        src_dur_us = None
    return st_us, dur_us, src_st_us, src_dur_us


def _diff_node_vs_baseline(base_node: dict[str, Any], cur_node: dict[str, Any], project: dict[str, Any]) -> dict[str, Any]:
    changes: dict[str, Any] = {}
    keys = [
        "start_sec", "duration_sec", "source_start_sec", "start_frame", "duration_frames", "source_start_frame", "source_start_us", "source_fps_rational",
        "speed", "volume", "text", "font_name", "font_size", "color_hex", "bold", "italic",
        "transform_x", "transform_y", "scale_x", "scale_y", "rotation", "alpha",
        "transition_name", "filter_name", "color_adjust", "keyframes", "style_ranges",
    ]
    for k in sorted(set(keys)|set(base_node)|set(cur_node)):
        if base_node.get(k) != cur_node.get(k):
            changes[k] = {"before": base_node.get(k), "after": cur_node.get(k)}
    return changes


TIMING=("target_start_us","target_duration_us","source_start_us","source_duration_us","speed")

def _mirror_timing(node,seg,project):
    """Preserve integral microseconds and only retain frame indexes that still match."""
    from . import timecode
    from math import isfinite
    start,duration=seg["target_start_us"],seg["target_duration_us"]
    if start<0 or duration<=0:raise ValueError("非法时间范围")
    if node.get("speed_curve"):raise ValueError("曲线变速不能按恒速回读")
    fps=timecode.project_fps_fraction(project)
    was=_node_timing_us(node,project)
    for field,key,us,prior in (("start_sec","start_frame",start,was[0]),("duration_sec","duration_frames",duration,was[1])):
        if prior==us:continue
        if node.get("locked_frames"):raise ValueError("手改涉及已锁帧")
        if key in node:
            index=round(us*fps/1000000)
            if timecode.frame_to_us(index,fps)==us:node[key]=index
            else:node.pop(key,None)
        node[field]=us/1000000
    if was[2] is not None:
        src,span=seg.get("source_start_us"),seg.get("source_duration_us")
        speed=seg.get("speed")
        if speed is None:speed=node.get("speed",1)
        if not isinstance(speed,(int,float)) or not isfinite(speed) or speed<=0:
            raise ValueError("无法确认变速")
        if src is None or src<0 or span is None or span<=0 or round(duration*speed)!=span:
            raise ValueError("源区间与目标时长或速度不一致")
        if node.get("locked_frames") and (src!=was[2] or span!=was[3]):raise ValueError("源区间已锁帧")
        if src!=was[2]:
            node.pop("source_start_frame",None)
            node["source_start_us"]=src
            node["source_start_sec"]=src/1000000
        node["speed"]=float(speed)
    elif seg.get("speed") not in (None,1,1.0):raise ValueError("该轨变速不支持自动同步")
    if _node_timing_us(node,project)[:2]!=(start,duration):raise ValueError("时间无法精确还原")

def _diff_user_seg_vs_baseline(base_seg: dict[str, Any], cur_seg: dict[str, Any]) -> dict[str, Any]:
    changes: dict[str, Any] = {}
    for key in TIMING:
        if base_seg.get(key)!=cur_seg.get(key):
            changes[key]={"before":base_seg.get(key),"after":cur_seg.get(key)}
    if base_seg.get("text") != cur_seg.get("text"):
        changes["text"] = {"before": base_seg.get("text"), "after": cur_seg.get("text")}
    if base_seg.get("text_content_raw") != cur_seg.get("text_content_raw") and "text" not in changes:
        changes["text_style"] = {"changed": True}
    for field in ("crop","track_mute"):
        if field in base_seg and base_seg.get(field)!=cur_seg.get(field):
            changes[field]=dict(before=base_seg.get(field),after=cur_seg.get(field))
    if base_seg.get("volume") != cur_seg.get("volume"):
        changes["volume"] = {"before": base_seg.get("volume"), "after": cur_seg.get("volume")}
    if base_seg.get("clip") != cur_seg.get("clip"):
        changes["clip_transform"] = {"before": base_seg.get("clip"), "after": cur_seg.get("clip")}
    return changes


def _overlap_fields(user_chg: dict[str, Any], agent_chg: dict[str, Any]) -> list[str]:
    """检测用户手改与 Agent 变更是否触及同一逻辑字段组。"""
    u_groups: set[str] = set()
    for k in user_chg:
        if k in TIMING:
            u_groups.add("timing_or_cut")
        elif k in ("text", "text_style"):
            u_groups.add("text_content_or_style")
        elif k == "clip_transform":
            u_groups.add("transform")
        else:
            u_groups.add(k)

    a_groups: set[str] = set()
    for k in agent_chg:
        if k in ("start_sec", "duration_sec", "source_start_sec", "start_frame", "duration_frames", "source_start_frame", "source_start_us", "source_fps_rational", "speed"):
            a_groups.add("timing_or_cut")
        elif k in ("text", "font_name", "font_size", "color_hex", "bold", "italic", "style_ranges"):
            a_groups.add("text_content_or_style")
        elif k in ("transform_x", "transform_y", "scale_x", "scale_y", "rotation", "alpha"):
            a_groups.add("transform")
        else:
            a_groups.add(k)

    return sorted(u_groups & a_groups)


def preview_draft_sync(project_id: str, draft_path: str | None = None) -> dict[str, Any]:
    """三方差异预览：比较上次同步基线、用户当前草稿与 Agent 最新修改，输出合并可行性与冲突清单。"""
    project = engine.load_project(project_id)
    rev = engine.revision(project)
    project_id=project["project_id"]
    if cc.marker(project_id).exists():
        return dict(project_id=project_id,project_revision=rev,sync_mode="recovery_required",can_auto_merge=False,
                    conflicts=[dict(reason="中断记录未清理，先核实工程、草稿和基线",record=str(cc.marker(project_id)))])
    baseline = load_sync_baseline(project_id)
    resolved_draft = Path(draft_path or (baseline or {}).get("draft_path") or project.get("last_synced_draft") or "")

    if (baseline or project.get("last_synced_draft")) and (not baseline or not resolved_draft.is_dir()):
        return dict(project_id=project_id,project_revision=rev,has_baseline=bool(baseline),
                    draft_path=str(resolved_draft),sync_mode="blocked",can_auto_merge=False,
                    user_changes=[],agent_changes=[],track_changes=[],
                    conflicts=[dict(reason="missing_baseline_or_draft")],
                    reason="既有工程缺少同步基线或原草稿，禁止重建或覆盖，请人工核对。")
    if not baseline or not resolved_draft.is_dir():
        return {
            "project_id": project_id,
            "project_revision": rev,
            "has_baseline": bool(baseline),
            "draft_path": str(resolved_draft) if str(resolved_draft) else None,
            "sync_mode": "initial_sync_only",
            "can_auto_merge": False,
            "reason": "尚未存在同步基线或目标草稿目录不存在，建议先执行 sync_to_jianying 建立基线。",
            "user_changes": [],
            "agent_changes": [],
            "conflicts": [],
        }

    if (resolved_draft.resolve()!=Path(baseline["draft_path"]).resolve() or resolved_draft.is_symlink()
            or resolved_draft.is_junction() or (resolved_draft/"draft_content.json").is_symlink()):
        raise ValueError("目标不是基线草稿，禁止跨草稿同步")
    if (baseline.get("project_id")!=project["project_id"] or not project.get("last_synced_draft")
        or Path(project["last_synced_draft"]).resolve()!=resolved_draft.resolve()):
        raise ValueError("工程与追踪草稿不一致，停止同步")
    cur_hash = _draft_content_hash(resolved_draft)
    if cur_hash == "missing":
        return dict(project_id=project_id, project_revision=rev, draft_path=str(resolved_draft),
                    sync_mode="blocked",can_auto_merge=False,conflicts=[dict(reason="missing_draft_content")],
                    recommended_strategy="review_mapping",user_changes=[],agent_changes=[])
    if not _is_plain_json_draft(resolved_draft):
        from . import native_text as nt
        cur_hash=nt.fingerprint(resolved_draft)
        result=dict(project_id=project_id,project_revision=rev,expected_draft_hash=cur_hash,
                    baseline_draft_hash=baseline["draft_content_hash"],draft_path=str(resolved_draft),
                    draft_format="encrypted_by_jianying",can_auto_merge=False,
                    user_draft_modified=cur_hash!=baseline["draft_content_hash"])
        try:
            plan=nt.plan(project,baseline,nt.read(resolved_draft))
            nt.require(nt.fingerprint(resolved_draft)==cur_hash,"预览期间草稿发生变化")
            if plan["unverified_track_names"] and baseline.get("native_digest")==plan["readback_digest"] and result["user_draft_modified"]:
                return dict(result,**plan,conflicts=[dict(type="unexplained_change",message="草稿文件变化但原生字段未变，可能涉及轨道改名，请人工核实")],
                            sync_mode="native_blocked",recommended_strategy="review_mapping")
            if plan["missing_source_baselines"]:
                return dict(result,**plan,conflicts=[],agent_changes=[plan["change"]] if plan["change"] else [],
                    sync_mode="source_review",recommended_strategy="confirm_sources",note="缺少历史内容指纹，核对后再单独确认；本次不会改草稿")
            if plan["user_changes"] and not plan["change"]:
                return dict(result,**plan,conflicts=[],agent_changes=[],sync_mode="native_pull",recommended_strategy="native_pull")
            if not plan["change"]:
                return dict(result,**plan,conflicts=[],agent_changes=[],sync_mode="no_pending_edits",recommended_strategy="none")
            return dict(result,**plan,conflicts=[],sync_mode="native_text",recommended_strategy="native_text",
                        agent_changes=[plan["change"]],note="关闭目标草稿后纯后台修改单条字幕，按轨道与片段ID核对；原生读取不提供所有轨道名称。")
        except Exception as exc:
            return dict(result,sync_mode="native_blocked",recommended_strategy="review_mapping",
                        conflicts=[dict(type="native_edit_blocked",message=str(exc))])

    dc = json.loads((resolved_draft / "draft_content.json").read_bytes())
    if baseline.get("native_timeline_id") and dc.get("id")!=baseline["native_timeline_id"]:
        raise ValueError("明文时间线 ID 与基线不符")
    node_map = baseline.get("node_segment_map") or []
    cur_canon = _canonicalize_plain_draft(dc, node_map)
    base_segs = baseline.get("baseline_segments") or {}
    base_nodes_by_id = {n["node_id"]: n for n in (baseline.get("baseline_project_nodes") or [])}
    cur_nodes_by_id = {n["node_id"]: n for n in project["nodes"]}

    user_changes: list[dict[str, Any]] = []
    agent_changes: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []

    try:
        source_info=cc.source_report(baseline,cc.sources(base_segs))
    except (ValueError,OSError) as exc:
        source_info=dict(source_error=str(exc),changed_sources=["unreadable"],missing_source_baselines=[])
    if source_info["changed_sources"]:
        conflicts.append(dict(reason="source_changed_or_missing",segments=source_info["changed_sources"]))
    track_changes=_track_changes(baseline.get("baseline_tracks"),_layout(dc))
    conflicts.extend(c for c in track_changes if c["reason"]!="track_added")
    if track_changes:user_changes.append(dict(track_changes=track_changes))
    if _draft_content_hash(resolved_draft)!=cur_hash:raise ValueError("预览期间草稿发生变化")
    from collections import Counter
    segment_counts=Counter(seg.get("id") for tr in dc.get("tracks",[]) for seg in tr.get("segments",[]))
    text_counts=Counter(m.get("id") for m in dc.get("materials",{}).get("texts",[]))
    materials = dc.get("materials", {})
    media_counts = {kind:Counter(m.get("id") for m in materials.get(kind+"s",[])) for kind in ("audio","video")}
    mapped_ids = [m.get("node_id") for m in node_map]
    mapped_segments = [m.get("segment_id") for m in node_map]
    if (set(mapped_ids)!=set(base_nodes_by_id) or len(set(mapped_ids))!=len(mapped_ids)
        or len(set(mapped_segments))!=len(mapped_segments)
        or len(base_nodes_by_id)!=len(baseline.get("baseline_project_nodes") or [])
        or len(cur_nodes_by_id)!=len(project["nodes"])):
        conflicts.append(dict(reason="ambiguous_node_map"))
    mapped_node_ids: set[str] = set()
    mapped_seg_ids: set[str] = set()

    for m in node_map:
        nid = m["node_id"]
        sid = m["segment_id"]
        mapped_node_ids.add(nid)
        if sid:
            mapped_seg_ids.add(sid)

        b_node = base_nodes_by_id.get(nid)
        c_node = cur_nodes_by_id.get(nid)
        b_seg = base_segs.get(sid) if sid else None
        c_seg = cur_canon["segments_by_id"].get(sid) if sid else None

        # A missing, duplicated or reassigned segment cannot be identified by array position.
        if b_node:
            problem=None
            if not sid or not b_seg or not c_seg:problem="missing_or_deleted_segment"
            elif segment_counts[sid]!=1:problem="duplicate_segment_id"
            elif (
                b_seg.get("track_type") != c_seg.get("track_type")
                or b_seg.get("material_id") != c_seg.get("material_id")
                or (
                    (b_seg.get("file_path") or c_seg.get("file_path"))
                    and (
                        not b_seg.get("file_path")
                        or not c_seg.get("file_path")
                        or os.path.normcase(os.path.normpath(str(b_seg.get("file_path"))))
                        != os.path.normcase(os.path.normpath(str(c_seg.get("file_path"))))
                    )
                )
            ):
                problem="replaced_material_or_track"
            elif c_seg["track_type"]=="text" and text_counts[c_seg["material_id"]]!=1:
                problem="missing_or_duplicate_text_material"
            elif c_seg["track_type"] in media_counts and media_counts[c_seg["track_type"]][c_seg["material_id"]]!=1:
                problem="missing_or_duplicate_media_material"
            if problem:
                conflicts.append(dict(node_id=nid,segment_id=sid,conflict_fields=[problem],
                    reason="无法唯一对应手改片段；保留原稿，不自动恢复已删除的内容"))
        u_chg: dict[str, Any] = {}
        if b_seg and not c_seg:
            u_chg = {"deleted_by_user": True}
        elif b_seg and c_seg:
            u_chg = _diff_user_seg_vs_baseline(b_seg, c_seg)
            # Recover stale timing left by an older baseline even when the user has not touched it again.
            if b_node and not b_node.get("speed_curve"):
                prior=_node_timing_us(b_node,project)
                for key,old in zip(TIMING[:3],prior[:3]):
                    if old is not None and old!=c_seg.get(key) and old!=b_seg.get(key):
                        u_chg.setdefault(key,dict(before=old,after=c_seg.get(key),legacy_drift=True))

        a_chg: dict[str, Any] = {}
        if b_node and not c_node:
            a_chg = {"deleted_by_agent": True}
        elif b_node and c_node:
            a_chg = _diff_node_vs_baseline(b_node, c_node, project)

        if b_node and c_node and c_seg and any(k in u_chg for k in TIMING) and not _overlap_fields(u_chg,a_chg):
            try:_mirror_timing(copy.deepcopy(c_node),c_seg,project)
            except (ValueError,TypeError,OverflowError) as exc:
                conflicts.append(dict(node_id=nid,segment_id=sid,conflict_fields=["unrepresentable_timing"],reason=str(exc)))
        if u_chg:
            user_changes.append({"node_id": nid, "segment_id": sid, "track_type": m["track_type"], "changes": u_chg})
        if a_chg:
            agent_changes.append({"node_id": nid, "segment_id": sid, "track_type": m["track_type"], "changes": a_chg})

        if u_chg and a_chg:
            if u_chg.get("deleted_by_user") or a_chg.get("deleted_by_agent"):
                conflicts.append({
                    "node_id": nid,
                    "segment_id": sid,
                    "conflict_fields": ["delete_vs_modify"],
                    "user_changes": u_chg,
                    "agent_changes": a_chg,
                })
            else:
                ov = _overlap_fields(u_chg, a_chg)
                if ov:
                    conflicts.append({
                        "node_id": nid,
                        "segment_id": sid,
                        "conflict_fields": ov,
                        "user_changes": u_chg,
                        "agent_changes": a_chg,
                    })

    # 检测 Agent 新增的节点
    for nid, n in cur_nodes_by_id.items():
        if nid not in mapped_node_ids:
            agent_changes.append({
                "node_id": nid,
                "segment_id": None,
                "track_type": n["track_type"],
                "changes": {"added_by_agent": True},
            })

    # 检测用户在草稿里新增的段或未知轨道
    user_added_segments = [
        {
            "segment_id": sid,
            "track_type": seg["track_type"],
            "track_name": seg["track_name"],
        }
        for sid, seg in cur_canon["segments_by_id"].items()
        if sid not in mapped_seg_ids
    ]
    if user_added_segments:
        user_changes.append({"added_segments": user_added_segments})

    supported_merge_fields = {"start_sec", "duration_sec", "source_start_sec", "start_frame", "duration_frames", "source_start_frame", "source_start_us", "source_fps_rational", "speed", "volume", "text", "transform_x", "transform_y", "scale_x", "scale_y", "rotation", "alpha", "deleted_by_agent"}
    for ac in agent_changes:
        unsupported = sorted(set(ac["changes"]) - supported_merge_fields)
        if unsupported:
            conflicts.append({"node_id": ac["node_id"], "segment_id": ac.get("segment_id"), "conflict_fields": unsupported, "reason": "unsupported_agent_fields", "agent_changes": ac["changes"]})
    if agent_changes:
        conflicts.extend(_validate_merged_layout(dc,project,agent_changes))
    extra_top_keys = sorted(set(cur_canon["top_level_keys"]) - set(baseline.get("baseline_top_keys") or []))

    branch_unsafe = any(
        c.get("reason")
        or not c.get("conflict_fields")
        or set(c["conflict_fields"]) - {"timing_or_cut", "transform", "volume", "text_content_or_style"}
        for c in conflicts
    )

    return {
        "project_id": project_id,
        "project_revision": rev,
        "baseline_revision": baseline["project_revision"],
        "expected_draft_hash": cur_hash,
        "baseline_draft_hash": baseline["draft_content_hash"],
        "draft_path": str(resolved_draft),
        "draft_format": "plain_json",
        **source_info,
        "sync_mode":"source_review" if source_info["missing_source_baselines"] and not conflicts else "three_way_plain_json",
        "user_draft_modified": cur_hash != baseline["draft_content_hash"],
        "user_changes": user_changes,
        "agent_changes": agent_changes,
        "conflicts": conflicts,
        "unknown_tracks_preserved": cur_canon["unknown_tracks"],
        "track_changes": track_changes,
        "extra_top_keys_preserved": extra_top_keys,
        "can_auto_merge": not conflicts and not source_info["missing_source_baselines"],
        "can_fork_managed": (bool(conflicts) and not user_changes and not source_info["missing_source_baselines"]
                             and cur_hash == baseline["draft_content_hash"]
                             and all(c.get("reason")=="unsupported_agent_fields" for c in conflicts)),
        "recommended_strategy":"confirm_sources" if source_info["missing_source_baselines"] and not conflicts else "review_mapping" if source_info["changed_sources"] or track_changes or branch_unsafe else ("merge" if not conflicts else "new_branch"),
    }


def _validate_merged_layout(dc, project, changes):
    """Preflight operations against the actual track, including clips not managed by us."""
    actions = {a["segment_id"]:a for a in changes if a.get("segment_id")}
    nodes = {n["node_id"]:n for n in project["nodes"]}
    texts = {m["id"]:m for m in dc.get("materials",{}).get("texts",[]) if m.get("id")}
    problems = []
    for track in dc["tracks"]:
        segments = track.get("segments") or []
        affected = [s for s in segments if s.get("id") in actions]
        if not affected:
            continue
        if any(track.get(k) for k in ("lock","locked","is_locked")):
            problems.append(dict(reason="locked_track",track_id=track.get("id")))
            continue
        spans = []
        moved = False
        for seg in segments:
            sid = seg.get("id")
            action = actions.get(sid)
            target = seg.get("target_timerange") or {}
            start, duration = target.get("start",0), target.get("duration",0)
            if action:
                fields = action["changes"]
                if fields.get("deleted_by_agent"):
                    continue
                node = nodes[action["node_id"]]
                if "text" in fields:
                    mat = texts.get(seg.get("material_id"),{})
                    try:
                        content = json.loads(mat["content"])
                        words = mat.get("words") or {}
                        if (not isinstance(content,dict) or len(content.get("styles") or [])>1
                                or words.get("text") or node.get("caption_animation") or node.get("word_timings")):
                            raise ValueError
                    except (KeyError,AttributeError,TypeError,ValueError):
                        problems.append(dict(reason="complex_or_invalid_text",segment_id=sid))
                if fields.keys() & {"start_sec","duration_sec","start_frame","duration_frames"}:
                    moved = True
                    st,du,_,_ = _node_timing_us(node,project)
                    if fields.keys() & {"start_sec","start_frame"}:
                        start = st
                    if fields.keys() & {"duration_sec","duration_frames"} or _adjust_frame_span(node,fields,duration,du):
                        duration = du
            spans.append((start,start+duration,sid))
        if moved:
            spans.sort(key=lambda x:x[0])
            for i,(a,b,sid) in enumerate(spans):
                if a<0 or b<=a or (i and spans[i-1][1]>a):
                    problems.append(dict(reason="invalid_or_overlapping_timing",track_id=track.get("id"),segment_id=sid))
    return problems


def _adjust_frame_span(node,fields,old,new):
    # A frame-aligned clip shifted by a frame may need a 1us endpoint correction.
    return (bool({"start_sec","start_frame"} & fields.keys()) and node.get("duration_frames") is not None
            and abs(new-old)==1)


def _apply_agent_changes_to_draft_in_place(
    dc: dict[str, Any],
    project: dict[str, Any],
    baseline: dict[str, Any],
    preview: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """在保留用户手改及全部未知轨道/未知字段的基础上，精准打入 Agent 独立变更。"""
    merged_dc = copy.deepcopy(dc)
    node_map = {m["node_id"]: m for m in (baseline.get("node_segment_map") or [])}
    cur_nodes = {n["node_id"]: n for n in project["nodes"]}

    # 索引 segment 与 material 对象的可变引用
    seg_ref: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    for tr in merged_dc.get("tracks") or []:
        for seg in tr.get("segments") or []:
            if seg.get("id"):
                seg_ref[seg["id"]] = (tr, seg)
    mats = merged_dc.setdefault("materials", {})
    texts_ref = {m.get("id"): m for m in (mats.get("texts") or []) if isinstance(m, dict)}

    from collections import Counter
    refs=Counter(seg.get("material_id") for tr in merged_dc.get("tracks",[]) for seg in tr.get("segments",[]))
    extra_counts = Counter(mid for tr in merged_dc.get("tracks",[]) for s in tr.get("segments",[])
                           for mid in (s.get("extra_material_refs") or []))
    applied_ops: list[dict[str, Any]] = []
    user_touched_nodes = {c["node_id"]: c["changes"] for c in preview["user_changes"] if "node_id" in c}

    for ac in preview["agent_changes"]:
        nid = ac["node_id"]
        chgs = ac["changes"]
        if chgs.get("added_by_agent"):
            # 新增节点较复杂，安全降级由调用方选择 new_branch，防止破坏未知结构
            raise ValueError(f"Agent 新增了节点 {nid}，合并模式不支持在手改草稿上原地注入新节点，请改用 strategy='new_branch'")

        m = node_map.get(nid)
        if not m or not m.get("segment_id") or m["segment_id"] not in seg_ref:
            raise ValueError(f"Missing draft segment for node {nid}; merge stopped")
        sid = m["segment_id"]
        tr, seg = seg_ref[sid]
        if chgs.get("deleted_by_agent"):
            tr["segments"] = [s for s in tr["segments"] if s.get("id") != sid]
            applied_ops.append({"node_id": nid, "action": "deleted_segment"})
            continue

        node = cur_nodes[nid]
        # 仅写入 Agent 改动的字段，严禁覆盖用户改动的字段
        if any(k in chgs for k in ("start_sec", "duration_sec", "source_start_sec", "start_frame", "duration_frames", "source_start_frame", "source_start_us", "source_fps_rational", "speed")):
            st_us, dur_us, src_st_us, src_dur_us = _node_timing_us(node, project)
            duration_changed = (bool({"duration_sec","duration_frames"} & chgs.keys()) or
                                _adjust_frame_span(node,chgs,seg["target_timerange"]["duration"],dur_us))
            if {"start_sec","start_frame"} & chgs.keys():
                seg["target_timerange"]["start"] = st_us
            if duration_changed:
                seg["target_timerange"]["duration"] = dur_us
            if src_st_us is not None and src_dur_us is not None:
                if {"source_start_sec","source_start_frame","source_start_us","source_fps_rational"} & chgs.keys():
                    seg.setdefault("source_timerange",{})["start"] = src_st_us
                if duration_changed or "speed" in chgs:
                    seg.setdefault("source_timerange",{})["duration"] = src_dur_us
            if "speed" in chgs:
                new_speed = float(node.get("speed", 1.0))
                seg["speed"] = new_speed
                extras = seg.get("extra_material_refs") or []
                speeds = [sm for sm in mats.get("speeds",[]) if sm.get("id") in extras]
                if len(speeds)!=1 or speeds[0].get("curve_speed"):
                    raise ValueError("速度素材缺失、重复或涉及曲线变速，停止写入")
                sm = speeds[0]
                if extra_counts[sm["id"]] > 1:
                    old_id = sm["id"]
                    sm = dict(copy.deepcopy(sm), id=str(uuid.uuid4()).upper())
                    mats["speeds"].append(sm)
                    seg["extra_material_refs"] = [sm["id"] if key==old_id else key for key in extras]
                    applied_ops.append(dict(node_id=nid,action="detach_shared_speed"))
                sm["speed"] = new_speed
            applied_ops.append({"node_id": nid, "action": "updated_timing", "target_timerange": seg["target_timerange"], "source_timerange": seg.get("source_timerange")})

        if "volume" in chgs:
            seg["volume"] = float(node.get("volume", 1.0))
            applied_ops.append({"node_id": nid, "action": "updated_volume", "volume": seg["volume"]})

        if any(k in chgs for k in ("transform_x", "transform_y", "scale_x", "scale_y", "rotation", "alpha")):
            clip = seg.setdefault("clip", {})
            for key,group,default in (("transform","transform",0.0),("scale","scale",1.0)):
                for axis in ("x","y"):
                    field = key+"_"+axis
                    if field in chgs:
                        clip.setdefault(group,{})[axis] = float(node.get(field,default))
            if "rotation" in chgs:
                clip["rotation"] = float(node.get("rotation", 0.0))
            if "alpha" in chgs:
                clip["alpha"] = float(node.get("alpha", 1.0))
            applied_ops.append({"node_id": nid, "action": "updated_transform"})

        if "text" in chgs and seg.get("material_id") not in texts_ref:
            raise ValueError(f"Missing text material for node {nid}; merge stopped")
        if "text" in chgs and sid in seg_ref:
            mid = seg.get("material_id")
            if mid in texts_ref:
                tmat = texts_ref[mid]
                # A copied clip may still point to the original material. Detach this clip only.
                if refs[mid]>1:
                    tmat=copy.deepcopy(tmat)
                    tmat["id"]=str(uuid.uuid4()).upper()
                    seg["material_id"]=tmat["id"]
                    mats["texts"].append(tmat)
                    texts_ref[tmat["id"]]=tmat
                    applied_ops.append(dict(node_id=nid,action="detach_shared_text"))
                try:
                    cobj = json.loads(tmat["content"])
                    if len(cobj.get("styles") or []) > 1: raise ValueError(f"Multiple text styles for node {nid}; merge stopped")
                    cobj["text"] = node["text"]
                    if cobj.get("styles") and len(cobj["styles"]) == 1:
                        cobj["styles"][0]["range"] = [0, len(node["text"])]
                    tmat["content"] = json.dumps(cobj, ensure_ascii=False)
                    applied_ops.append({"node_id": nid, "action": "updated_text"})
                except Exception:
                    raise

    # 将用户的文本独立修改同步回托管工程（保证托管工程也保留用户手改）
    pulled_user_edits: list[dict[str, Any]] = []
    for nid, u_chg in user_touched_nodes.items():
        if nid in cur_nodes and "text" in u_chg and cur_nodes[nid]["track_type"] == "text":
            cur_nodes[nid]["text"] = u_chg["text"]["after"]
            pulled_user_edits.append({"node_id": nid, "field": "text", "value": u_chg["text"]["after"]})

    # Mirror representable hand edits so a later find_nodes or new project does not use stale values.
    import math
    for nid,changes in user_touched_nodes.items():
        node=cur_nodes.get(nid)
        if not node:continue
        if any(k in changes for k in TIMING):
            seg=seg_ref[node_map[nid]["segment_id"]][1]
            target=seg["target_timerange"]
            src=seg.get("source_timerange") or {}
            _mirror_timing(node,dict(target_start_us=target["start"],target_duration_us=target["duration"],
                source_start_us=src.get("start"),source_duration_us=src.get("duration"),speed=seg.get("speed")),project)
            pulled_user_edits.append(dict(node_id=nid,action="pull_hand_timing",target=target,source=src))
        fields={}
        if node["track_type"] in ("video","audio") and "volume" in changes:
            fields["volume"]=changes["volume"]["after"]
        if node["track_type"] in ("video","text") and "clip_transform" in changes:
            pair=changes["clip_transform"]
            before,after=pair["before"] or {},pair["after"] or {}
            for group in ("transform","scale"):
                for axis in ("x","y"):
                    val=(after.get(group) or {}).get(axis)
                    if val!=(before.get(group) or {}).get(axis):
                        fields[group+"_"+axis]=val
            for field in ("rotation","alpha"):
                if before.get(field)!=after.get(field):fields[field]=after.get(field)
            if node["track_type"]=="video":
                fb,fa=before.get("flip") or {},after.get("flip") or {}
                for axis,field in (("horizontal","flip_horizontal"),("vertical","flip_vertical")):
                    if fb.get(axis)!=fa.get(axis):fields[field]=fa.get(axis)
        for field,value in fields.items():
            if field in ("flip_horizontal","flip_vertical"):
                if type(value) is not bool:
                    raise ValueError("手改字段无法安全回读，停止合并："+field)
            elif type(value) not in (int,float) or not math.isfinite(value):
                raise ValueError("手改字段无法安全回读，停止合并："+field)
            node[field]=value
            pulled_user_edits.append(dict(node_id=nid,field=field,value=value,action="pull_hand_edit"))
    if any(op.get("action") in ("updated_timing","deleted_segment","pull_hand_timing") for op in applied_ops+pulled_user_edits):
        ends=[int(r.get("start",0))+int(r.get("duration",0)) for t in merged_dc.get("tracks",[])
              for seg in t.get("segments",[]) if (r:=seg.get("target_timerange"))]
        old_end = max((int(r.get("start",0))+int(r.get("duration",0)) for t in dc.get("tracks",[])
                       for seg in t.get("segments",[]) if (r:=seg.get("target_timerange"))),default=0)
        old_duration = int(dc.get("duration") or 0)
        # Preserve a manually authored tail. Only shrink an auto-sized timeline.
        if old_duration <= old_end or max(ends,default=0)>old_duration:
            merged_dc["duration"] = max(ends,default=0)
    return merged_dc, applied_ops + pulled_user_edits


def commit_draft_sync(
    project_id: str,
    expected_revision: str,
    expected_draft_hash: str,
    strategy: str = "merge",
    draft_path: str | None = None,
    branch_suffix: str | None = None,
    commit: bool = False,
    expected_source_digest: str | None = None,
) -> dict[str, Any]:
    """按版本号锁提交同步：支持三方无损合并（merge）或新建分支草稿（new_branch），并保存可回滚快照。"""
    project_id=engine.load_project(project_id)["project_id"]
    if strategy not in ("merge","new_branch","native_text","native_pull","confirm_sources"):
        raise ValueError("不支持该同步策略")

    preview = preview_draft_sync(project_id, draft_path=draft_path)
    if not expected_draft_hash or not preview.get("expected_draft_hash"):
        raise ValueError("缺少有效预览或草稿校验值，禁止提交")
    if preview["project_revision"] != expected_revision:
        raise ValueError("托管工程版本已变化，请重新 preview_draft_sync")
    if preview.get("expected_draft_hash") != expected_draft_hash:
        raise ValueError("剪映草稿已被外部修改（hash 不匹配），请重新 preview_draft_sync")

    if strategy=="confirm_sources":return cc.confirm(project_id,preview,expected_source_digest,commit)
    if preview.get("missing_source_baselines") or preview.get("changed_sources"):
        return dict(status="conflict_stopped",committed=False,conflicts=preview["conflicts"],message="素材身份变化或历史未核实，停止")
    if preview.get("sync_mode")=="native_blocked":
        return dict(status="conflict_stopped",committed=False,conflicts=preview["conflicts"],recommended_strategy="review_mapping")
    if strategy in ("native_text","native_pull"):
        from . import native_text
        return native_text.commit(project_id,preview,commit,strategy=="native_pull")
    if strategy == "merge" and not preview.get("can_auto_merge"):
        return {
            "status": "conflict_stopped",
            "strategy": strategy,
            "committed": False,
            "message": ("不支持原地合并。可用 create_project_variant 从托管时间线另建独立版本，不复制剪映独有字段。"
                        if preview.get("can_fork_managed") else "已停止覆盖。请核对手改、轨道、片段和素材，勿从旧工程强行重建。"),
            "conflicts": preview.get("conflicts"),
            "recommended_strategy": preview["recommended_strategy"],
        }

    project = engine.load_project(project_id)
    baseline = load_sync_baseline(project_id)
    if not baseline or (strategy=="merge" and
        (baseline["project_revision"]!=preview.get("baseline_revision") or
         baseline["draft_content_hash"]!=preview.get("baseline_draft_hash"))):
        raise ValueError("预演后基线已变更")
    target_draft = Path(preview["draft_path"])

    if strategy == "new_branch":
        unsafe=any(c.get("reason") or not c.get("conflict_fields") or
                   set(c["conflict_fields"])-{"timing_or_cut","transform","volume","text_content_or_style"}
                   for c in preview.get("conflicts",[]))
        if preview.get("draft_format")!="plain_json" or unsafe:
            return dict(status="conflict_stopped",committed=False,message="无法确认分支映射，不从旧参数重建")
        suffix = engine._sanitize_name(branch_suffix or f"branch_{uuid.uuid4().hex[:6]}")
        branch_name = f"{target_draft.name}_{suffix}"
        if not commit:
            return {
                "status": "preview",
                "strategy": "new_branch",
                "committed": False,
                "original_draft_preserved": str(target_draft),
                "planned_branch_name": branch_name,
                "conflicts_avoided": preview.get("conflicts", []),
            }
        # A branch must never update the main project's last_synced_draft or baseline, even temporarily.
        import tempfile
        branch=copy.deepcopy(project)
        source=json.loads((target_draft/"draft_content.json").read_bytes())
        # Only explicitly overlapping agent fields win on the separate branch.
        patch_preview=dict(preview,user_changes=[])
        branch_dc,_=_apply_agent_changes_to_draft_in_place(source,branch,baseline,patch_preview)
        parent=target_draft.parent
        branch_name=engine._sanitize_name(branch_name)
        dest=parent/branch_name
        num=1
        while dest.exists():
            num+=1
            dest=parent/f"{branch_name}_v{num:02}"
        with tempfile.TemporaryDirectory(dir=parent,prefix=".jy-branch-") as tmp:
            warnings=engine._compile(branch,Path(tmp),dest.name)
            staged=Path(tmp)/dest.name
            content=staged/"draft_content.json"
            identity=json.loads(content.read_bytes())
            for field in ("id","name","create_time","update_time"):
                if field in identity:branch_dc[field]=identity[field]
            content.write_text(json.dumps(branch_dc,ensure_ascii=False,allow_nan=False),"utf8")
            if json.loads(content.read_bytes())!=branch_dc:raise OSError("分支回读失败")
            with engine.project_guard(project_id):
                if (engine.revision(engine.load_project(project_id))!=expected_revision
                    or load_sync_baseline(project_id)!=baseline
                    or cc.sources(baseline["baseline_segments"])!=preview["source_stamps"]
                    or _draft_content_hash(target_draft)!=expected_draft_hash):
                    raise ValueError("分支生成期间发生新修改，未发布")
                staged.rename(dest)
        res=dict(draft_path=str(dest),draft_name=dest.name)
        return {
            "status": "branched",
            "warnings": warnings+["以明文草稿为底，冲突字段采用托管值；未复制外部依赖，原稿未动。"],
            "strategy": "new_branch",
            "committed": True,
            "original_draft_preserved": str(target_draft),
            "branch_draft_path": res["draft_path"],
            "branch_draft_name": res["draft_name"],
        }

    if (not preview["agent_changes"] and not preview["user_changes"]
            and not preview["user_draft_modified"] and expected_revision==baseline["project_revision"]):
        return dict(status="unchanged", strategy="merge",committed=False,planned_operations=[],
                    project_revision=expected_revision, draft_path=str(target_draft),draft_content_hash=expected_draft_hash)

    # strategy == "merge" on plain_json with 0 conflicts
    dc = json.loads((target_draft / "draft_content.json").read_bytes())
    proj_copy = copy.deepcopy(project)
    merged_dc, ops = _apply_agent_changes_to_draft_in_place(dc, proj_copy, baseline, preview)

    if not commit:
        return {
            "status": "preview",
            "strategy": "merge",
            "committed": False,
            "draft_path": str(target_draft),
            "planned_operations": ops,
            "user_changes_preserved": preview["user_changes"],
            "unknown_tracks_preserved": preview["unknown_tracks_preserved"],
            "extra_top_keys_preserved": preview["extra_top_keys_preserved"],
        }

    # Publish the user's draft LAST. Stage byte-exact rollback files before changing managed state.
    from contextlib import ExitStack
    snap_id = uuid.uuid4().hex
    hdir = _sync_history_dir(project_id)
    dc_file = target_draft / "draft_content.json"
    pf, bf = engine._project_file(project_id), _baseline_file(project_id)
    snap = hdir / f"{snap_id}.json"
    with engine.project_guard(project_id), ExitStack() as cleanup:
        def stage(path, raw):
            temp=path.with_name("."+uuid.uuid4().hex+".tmp")
            cleanup.callback(temp.unlink, missing_ok=True)
            temp.write_bytes(raw)
            return temp
        def encode(obj):
            return json.dumps(obj,ensure_ascii=False,allow_nan=False,separators=(",",":")).encode()
        if load_sync_baseline(project_id)!=baseline or engine.revision(engine.load_project(project_id))!=expected_revision:
            raise ValueError("工程或基线已变更，请重新预演")
        if _draft_content_hash(target_draft)!=expected_draft_hash:
            raise ValueError("草稿已变更，停止合并")
        original_bytes=dc_file.read_bytes()
        if hashlib.sha256(original_bytes).hexdigest()!=expected_draft_hash:raise ValueError("草稿已变化")
        snap_payload = {
            "snapshot_id": snap_id,
            "project_id": project_id,
            "draft_path": str(target_draft),
            "created_at": engine._now_iso(),
            "before_baseline": baseline,
            "before_project": dict(project),
            "before_draft_content": dc,
            "before_draft_bytes_b64": base64.b64encode(original_bytes).decode("ascii"),
        }
        if json.loads(original_bytes)!=dc:
            raise ValueError("草稿读取不一致，停止写入")
        # Pull-only and metadata-only operations need no write to the user's current draft.
        edit_draft = bool(preview["agent_changes"]) and merged_dc != dc
        if not edit_draft:
            merged_dc = dc
        prefix = b"\xef\xbb\xbf" if original_bytes.startswith(b"\xef\xbb\xbf") else b""
        raw = prefix+encode(merged_dc) if edit_draft else original_bytes
        new_hash=hashlib.sha256(raw).hexdigest()
        tmp_dc=stage(dc_file,raw) if edit_draft else None
        previous={p:p.read_bytes() for p in (pf,bf)}
        rollback={p:stage(p,v) for p,v in previous.items()}
        if cc.sources(baseline["baseline_segments"])!=preview["source_stamps"]:raise ValueError("提交前素材变化")
        barrier=cc.start(project_id,"merge",target_draft,snap)
        project["nodes"]=proj_copy["nodes"]
        published_dc=False
        try:
            engine.save_project(project,expected_revision=expected_revision,_locked=True)
            canon=_canonicalize_plain_draft(merged_dc,baseline.get("node_segment_map"))
            snap_payload.update(before_hash=expected_draft_hash,after_hash=new_hash,after_revision=engine.revision(project))
            new_baseline=dict(baseline,project_revision=engine.revision(project),
                undo_snapshot_id=snap_id,undo_snapshot_digest=engine.digest(snap_payload),
                draft_content_hash=new_hash,synced_at=engine._now_iso(),
                baseline_project_nodes=project["nodes"],baseline_segments=canon["segments_by_id"],
                baseline_tracks=_layout(merged_dc),baseline_top_keys=canon["top_level_keys"])
            from .native_text import capture_sources
            fresh=capture_sources(new_baseline["baseline_segments"])
            if any(fresh.get(sid)!=v for sid,v in preview["source_stamps"].items() if sid in fresh):raise ValueError("素材在合并期间变化")
            new_baseline["source_stamps"]=fresh
            new_baseline["node_segment_map"]=[dict(m,material_id=canon["segments_by_id"][m["segment_id"]]["material_id"])
                for m in baseline["node_segment_map"] if m["segment_id"] in canon["segments_by_id"]]
            stage(snap,encode(snap_payload)).replace(snap)
            stage(bf,encode(new_baseline)).replace(bf)
            if _draft_content_hash(target_draft)!=expected_draft_hash:
                raise ValueError("写前检测到手改，停止合并")
            if json.loads(pf.read_bytes())!=json.loads(encode(project)) or load_sync_baseline(project_id)!=json.loads(encode(new_baseline)) or json.loads(snap.read_bytes())!=json.loads(encode(snap_payload)):
                raise OSError("发布前工程、基线或快照未写入")
            if _draft_content_hash(target_draft)!=expected_draft_hash:raise ValueError("发布前手改")
            if edit_draft:
                tmp_dc.replace(dc_file)
                published_dc=True
            _verify(project,new_baseline,target_draft,new_hash)
            if cc.sources(new_baseline["baseline_segments"])!=fresh:raise ValueError("写入期间素材变化")
            barrier.unlink()
        except BaseException:
            failed=[]
            try:
                cur_dc_hash=_draft_content_hash(target_draft)
                if cur_dc_hash==new_hash and new_hash!=expected_draft_hash:
                    stage(dc_file,original_bytes).replace(dc_file)
                    if dc_file.read_bytes()!=original_bytes:failed.append(dc_file.name)
                elif published_dc and cur_dc_hash!=expected_draft_hash:
                    failed.append(dc_file.name)
            except OSError:failed.append(dc_file.name)
            for path in (bf,pf):
                try:
                    if not path.exists() or path.read_bytes()!=previous[path]:
                        rollback[path].replace(path)
                        if path.read_bytes()!=previous[path]:failed.append(path.name)
                except OSError:failed.append(path.name)
            if failed:raise RuntimeError(f"未发布草稿，托管文件需人工恢复 {failed}，快照 {snap_id}")
            barrier.unlink(missing_ok=True)
            snap.unlink(missing_ok=True)
            raise

    return {
        "status": "merged",
        "strategy": "merge",
        "committed": True,
        "undo_sync_id": snap_id,
        "project_revision": engine.revision(project),
        "draft_content_hash": new_hash,
        "draft_path": str(target_draft),
        "applied_operations": ops,
        "draft_edited": edit_draft,
        "user_changes_preserved": preview["user_changes"],
        "unknown_tracks_preserved": preview["unknown_tracks_preserved"],
        "extra_top_keys_preserved": preview["extra_top_keys_preserved"],
    }


def restore_draft_sync(project_id: str, undo_sync_id: str, commit: bool = False) -> dict[str, Any]:
    """根据 commit_draft_sync 返回的 undo_sync_id 恢复草稿与托管工程至合并前状态。"""
    import re
    if not re.fullmatch(r"[a-f0-9]{32}", undo_sync_id or ""):
        raise ValueError("无效的 undo_sync_id")
    current = engine.load_project(project_id)
    project_id = current["project_id"]
    snap_file = _sync_history_dir(project_id) / f"{undo_sync_id}.json"
    if not snap_file.is_file():
        raise FileNotFoundError(f"未找到同步恢复快照: {undo_sync_id}")
    bf = load_sync_baseline(project_id) or {}
    try:
        snap = json.loads(snap_file.read_bytes())
        target_draft = Path(snap["draft_path"])
        old = snap["before_project"]
        old_base = snap["before_baseline"]
        if (snap["snapshot_id"] != undo_sync_id or snap["project_id"] != project_id
                or old["project_id"] != project_id or old_base["project_id"] != project_id
                or Path(old["last_synced_draft"]).resolve() != target_draft.resolve()
                or Path(old_base["draft_path"]).resolve() != target_draft.resolve()
                or (bf.get("undo_snapshot_digest") and
                    (bf.get("undo_snapshot_id")!=undo_sync_id or engine.digest(snap)!=bf["undo_snapshot_digest"]))):
            raise ValueError("快照与工程或基线不匹配")
        if snap.get("before_draft_bytes_b64"):
            restore_bytes = base64.b64decode(snap["before_draft_bytes_b64"],validate=True)
        else:
            restore_bytes = json.dumps(snap["before_draft_content"],ensure_ascii=False,separators=(",",":")).encode()
        if (json.loads(restore_bytes)!=snap["before_draft_content"] or
                (snap.get("before_hash") and hashlib.sha256(restore_bytes).hexdigest()!=snap["before_hash"])):
            raise ValueError("快照原稿字节与原稿内容不符")
    except (ValueError,KeyError,TypeError,AttributeError,OverflowError) as exc:
        return dict(status="conflict_stopped",committed=False,message=f"快照损坏或不属于本次合并，未写入：{exc}")
    def safe():
        return (snap.get("project_id")==project_id and snap.get("before_baseline")
                and not target_draft.is_symlink() and not target_draft.is_junction()
                and not (target_draft/"draft_content.json").is_symlink()
                and engine.load_project(project_id).get("last_synced_draft")==str(target_draft.resolve())
                and load_sync_baseline(project_id)==bf
                and bf.get("project_revision")==snap.get("after_revision")
                and bf.get("draft_path")==str(target_draft.resolve())
                and snap.get("after_hash")==_draft_content_hash(target_draft)==bf.get("draft_content_hash")
                and snap.get("after_revision")==engine.revision(engine.load_project(project_id)))
    if not safe():
        return dict(status="conflict_stopped",committed=False,message="合并后又有修改、已切分支或旧快照缺少校验值；保留现状")
    if not commit:
        return {
            "status": "preview",
            "project_id": project_id,
            "undo_sync_id": undo_sync_id,
            "draft_path": str(target_draft),
            "created_at": snap.get("created_at"),
            "will_restore_nodes": len(snap["before_project"].get("nodes", [])),
        }

    # Restore the managed pair first, publish draft only after successful persistence.
    from contextlib import ExitStack
    dc_file=target_draft/"draft_content.json"
    proj=current
    with engine.project_guard(project_id), ExitStack() as cleanup:
        if not safe():raise ValueError("恢复前草稿或工程已变化")
        def stage(path,raw):
            temp=path.with_name("."+uuid.uuid4().hex+".tmp")
            cleanup.callback(temp.unlink,missing_ok=True)
            temp.write_bytes(raw)
            return temp
        tmp_dc=stage(dc_file,restore_bytes)
        pf,bfile=engine._project_file(project_id),_baseline_file(project_id)
        original={p:p.read_bytes() for p in (pf,bfile,dc_file)}
        rollback={p:stage(p,v) for p,v in original.items()}
        desired=tmp_dc.read_bytes()
        restored_baseline = copy.deepcopy(snap["before_baseline"])
        report=cc.source_report(restored_baseline,cc.sources(restored_baseline["baseline_segments"]))
        if report["changed_sources"] or report["missing_source_baselines"]:raise ValueError("恢复所需素材未通过校验")
        barrier=cc.start(project_id,"restore",target_draft,snap_file)
        proj["nodes"]=snap["before_project"]["nodes"]
        try:
            engine.save_project(proj,expected_revision=snap["after_revision"],_locked=True)
            stage(bfile,json.dumps(restored_baseline,ensure_ascii=False).encode()).replace(bfile)
            if (json.loads(pf.read_bytes())!=json.loads(json.dumps(proj))
                or load_sync_baseline(project_id)!=restored_baseline
                or _draft_content_hash(target_draft)!=snap["after_hash"]):
                raise OSError("恢复前校验失败")
            if original[dc_file]!=desired:
                tmp_dc.replace(dc_file)
            if (dc_file.read_bytes()!=desired
                or json.loads(pf.read_bytes())!=json.loads(json.dumps(proj))
                or load_sync_baseline(project_id)!=restored_baseline):
                raise OSError("恢复草稿或托管文件回读校验失败")
            barrier.unlink()
        except BaseException as exc:
            failed=[]
            for p,t in rollback.items():
                try:
                    if p==dc_file and p.read_bytes()!=desired:continue
                    if not p.exists() or p.read_bytes()!=original[p]:t.replace(p)
                    if p.read_bytes()!=original[p]:failed.append(str(p))
                except OSError:failed.append(str(p))
            if failed:raise RuntimeError(f"恢复回退异常 {failed}") from exc
            barrier.unlink(missing_ok=True)
            raise

    return {
        "status": "restored",
        "project_id": project_id,
        "undo_sync_id": undo_sync_id,
        "draft_path": str(target_draft),
        "project_revision": engine.revision(proj),
        "draft_content_hash": _draft_content_hash(target_draft),
    }
