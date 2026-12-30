"""统一审片问题清单与局部外科返修工作流模块（V3.2 第 12 项）。

核心设计：
1. audit_project_issues：整合缺素材、单帧黑闪/黑场、静帧、字幕出界/互遮/阅读速度、声音尾字截断/响度真峰值、
   资源未就绪、连续性预警等全部检查，每条问题严格携带：
   timecode、start_sec/end_sec、track_name、node_id、evidence、severity、suggestion、auto_fixable。
2. 明确区分技术故障与审美分歧：审美/风格/节奏判断一律标 severity="director_judgment" 且 auto_fixable=False，
   绝不以自动评分替代导演观看。
3. surgical_repair_project：支持预演(commit=False)、提交(commit=True)、回滚(restore_revision)、提交后自动复检(recheck=True)，
   并在返回中显式核验未涉及片段的字节级零位移（untouched_nodes_verified=True）。
"""

from __future__ import annotations

import copy
import json
import uuid
from pathlib import Path
from typing import Any

from . import audio_post, engine, media_library, qa28, resources, subtitles_pro, timecode


def audit_project_issues(
    project_id: str,
    rendered_file_path: str | None = None,
    black_seconds: float = 0.04,
    black_frames: int = 1,
    freeze_seconds: float = 1.5,
    av_tolerance: float = 0.12,
    include_aesthetic_prompts: bool = True,
) -> dict[str, Any]:
    """生成带时间码、轨道、节点、证据、严重度与建议的统一审片问题清单。"""
    project = engine.load_project(project_id)
    fps_frac = timecode.project_fps_fraction(project)
    rev = engine.revision(project)
    nodes_by_id = {n["node_id"]: n for n in project["nodes"]}
    issues: list[dict[str, Any]] = []

    def add_issue(
        category: str,
        severity: str,
        start_sec: float,
        end_sec: float,
        track_name: str | None,
        node_id: str | None,
        evidence: dict[str, Any],
        suggestion: str,
        auto_fixable: bool = False,
    ) -> None:
        issues.append({
            "issue_id": f"iss_{len(issues) + 1:03d}",
            "category": category,
            "severity": severity,
            "timecode": timecode.sec_to_smpte(start_sec, fps_frac),
            "start_sec": round(float(start_sec), 4),
            "end_sec": round(float(end_sec), 4),
            "track_name": track_name,
            "node_id": node_id,
            "evidence": evidence,
            "suggestion": suggestion,
            "auto_fixable": auto_fixable,
        })

    # 1. 缺素材检查
    for n in project["nodes"]:
        fp = n.get("file_path")
        if fp and not Path(fp).is_file():
            add_issue(
                category="missing_media",
                severity="critical",
                start_sec=float(n["start_sec"]),
                end_sec=float(n["start_sec"]) + float(n["duration_sec"]),
                track_name=n["track_name"],
                node_id=n["node_id"],
                evidence={"missing_path": fp, "content_sha256": n.get("content_sha256")},
                suggestion="使用 relink_project_media 按内容 SHA-256 重连，或由人工指定新素材路径（禁凭文件名替换）。",
                auto_fixable=False,
            )

    # 2. 字幕出界、互遮、阅读速度
    sub_rep = subtitles_pro.inspect_subtitle_layout(project_id, reference_video_path=rendered_file_path)
    for it in sub_rep["static_layout_issues"]:
        t = it["type"]
        if t == "safe_area":
            nid = it["node_id"]
            n = nodes_by_id.get(nid, {})
            add_issue(
                category="subtitle_oob",
                severity="warning",
                start_sec=float(n.get("start_sec", 0.0)),
                end_sec=float(n.get("start_sec", 0.0)) + float(n.get("duration_sec", 0.0)),
                track_name=n.get("track_name"),
                node_id=nid,
                evidence=it,
                suggestion="使用 surgical_repair_project(op='safe_text') 将静态文字收回安全区，或手工缩小字号/分行。",
                auto_fixable=not (n.get("keyframes") or n.get("rotation")),
            )
        elif t == "possible_text_overlap":
            nid = it["nodes"][1]
            n = nodes_by_id.get(nid, {})
            add_issue(
                category="subtitle_overlap",
                severity="warning",
                start_sec=float(it.get("start_sec", n.get("start_sec", 0.0))),
                end_sec=float(n.get("start_sec", 0.0)) + float(n.get("duration_sec", 0.0)),
                track_name=n.get("track_name"),
                node_id=nid,
                evidence=it,
                suggestion="调整重叠字幕的纵向位置(transform_y)或错开时间区间。",
                auto_fixable=False,
            )
    for it in sub_rep["reading_speed_issues"]:
        nid = it["node_id"]
        n = nodes_by_id.get(nid, {})
        add_issue(
            category=it["type"],
            severity="info",
            start_sec=float(n.get("start_sec", 0.0)),
            end_sec=float(n.get("start_sec", 0.0)) + float(n.get("duration_sec", 0.0)),
            track_name=n.get("track_name"),
            node_id=nid,
            evidence=it,
            suggestion=it["suggestion"],
            auto_fixable=False,
        )

    # 3. 声音尾字截断、错标轨道、真峰值
    aud_rep = audio_post.inspect_audio_mix(project_id, rendered_file_path=rendered_file_path)
    for it in aud_rep["issues"]:
        nid = it.get("node_id")
        n = nodes_by_id.get(nid, {}) if nid else {}
        add_issue(
            category=it["type"],
            severity=it.get("severity", "warning"),
            start_sec=float(n.get("start_sec", 0.0)),
            end_sec=float(it.get("end_sec", float(n.get("start_sec", 0.0)) + float(n.get("duration_sec", 0.0)))),
            track_name=it.get("track_name") or n.get("track_name"),
            node_id=nid,
            evidence=it,
            suggestion=it.get("suggestion") or it.get("message", "请人工复核音轨设置"),
            auto_fixable=(it["type"] == "possible_tail_word_truncation" and bool(nid)),
        )

    # 4. 实际渲染文件核验（单帧黑闪 / 持续黑场 / 静帧 / 音画偏移）
    delivery_scan = None
    if rendered_file_path and Path(rendered_file_path).is_file():
        delivery_scan = qa28.inspect_output(
            project, rendered_file_path,
            freeze=freeze_seconds, black=black_seconds, tolerance=av_tolerance,
            black_frames=black_frames, detect_short_black=True,
        )
        for al in delivery_scan["alerts"]:
            atype = al["type"]
            st = float(al.get("start_sec", 0.0))
            et = float(al.get("end_sec", st))
            nids = al.get("node_ids") or []
            primary_nid = nids[0] if nids else None
            primary_track = nodes_by_id[primary_nid]["track_name"] if primary_nid in nodes_by_id else None
            sev = "critical" if atype in ("black_flash", "black") else "warning"
            sug = {
                "black_flash": "检测到 1-3 帧疑似异常黑闪，检查切点空隙或源素材坏帧，并用帧级微调去除。",
                "black": "检测到持续黑场，确认是否为刻意留黑或切点间隙。",
                "freeze": "检测到画面静帧冻结，核对是否为静止图片/定格镜头或编码异常。",
            }.get(atype, "核对音视频流首尾偏移与导出参数。")
            add_issue(
                category=atype,
                severity=sev,
                start_sec=st,
                end_sec=et,
                track_name=primary_track,
                node_id=primary_nid,
                evidence=al,
                suggestion=sug,
                auto_fixable=False,
            )

    # 5. 原生资源就绪度
    pf = resources.preflight_project_resources(project_id, refresh=False, max_alternatives=3)
    for miss in pf.get("missing_or_unready") or []:
        nid = miss.get("node_id")
        n = nodes_by_id.get(nid, {})
        add_issue(
            category="resource_unready",
            severity="warning",
            start_sec=float(n.get("start_sec", 0.0)),
            end_sec=float(n.get("start_sec", 0.0)) + float(n.get("duration_sec", 0.0)),
            track_name=n.get("track_name"),
            node_id=nid,
            evidence={
                "field": miss.get("field"),
                "category": miss.get("category"),
                "resource_status": miss.get("resource_status"),
                "alternatives_count": len(miss.get("alternatives") or []),
            },
            suggestion="下载目标资源缓存或在用户确认后用同分类已下载替代项替换（严禁未经确认自动替换或付费）。",
            auto_fixable=False,
        )

    # 6. 审美与叙事判断交还导演（绝不以自动打分替代观看）
    if include_aesthetic_prompts:
        add_issue(
            category="aesthetic_review",
            severity="director_judgment",
            start_sec=0.0,
            end_sec=max((float(n["start_sec"]) + float(n["duration_sec"]) for n in project["nodes"]), default=0.0),
            track_name=None,
            node_id=None,
            evidence={"note": "技术指标全部通过不代表艺术表达达标"},
            suggestion="剪辑节奏、情绪留白、风格色差与表演感染力等审美分歧须交导演亲自观看定夺，系统不提供替代观看的自动评分。",
            auto_fixable=False,
        )

    counts: dict[str, int] = {}
    for it in issues:
        counts[it["severity"]] = counts.get(it["severity"], 0) + 1

    return {
        "project_id": project_id,
        "revision": rev,
        "rendered_file_checked": rendered_file_path,
        "issue_count": len(issues),
        "severity_counts": counts,
        "technical_issue_count": sum(1 for i in issues if i["severity"] in ("critical", "warning")),
        "issues": issues,
        "policy": "客观定位技术缺陷并附证据；审美分歧一律交导演判断，不以自动评分替代观看。",
    }


def surgical_repair_project(
    project_id: str,
    expected_revision: str,
    actions: list[dict[str, Any]],
    commit: bool = False,
    recheck: bool = True,
    rendered_file_path: str | None = None,
) -> dict[str, Any]:
    """局部外科返修：支持预演、提交、回滚(undo)与自动复检，并严格证明未涉及片段未被意外移动。

    除保留 V2.8.0 的 safe_text / frame / replace 操作外，新增：
    - add_audio_fade: {op, node_id, fade_in_sec?, fade_out_sec?}
    - trim_or_nudge_frames: {op, node_id, delta_start_frames?, delta_source_start_frames?, delta_duration_frames?}
    - wrap_subtitle: {op, node_id, max_units_per_line?}
    - set_field: {op, node_id, patch: {...}}
    """
    project = engine.load_project(project_id)
    rev = engine.revision(project)
    if rev != expected_revision:
        raise ValueError("工程版本冲突，请重新审计/预检获取最新 revision")
    if not actions:
        raise ValueError("actions 不能为空")

    before_snapshot = copy.deepcopy(dict(project))
    before_by_id = {n["node_id"]: copy.deepcopy(n) for n in project["nodes"]}
    targeted_ids = {str(a.get("node_id")) for a in actions if a.get("node_id")}

    # 分离经典 qa28 操作与扩展外科操作，在同一内存中一次性预演/提交
    by_id = {n["node_id"]: n for n in project["nodes"]}
    proj_fps = timecode.project_fps_fraction(project)

    for act in actions:
        nid = str(act.get("node_id") or "")
        if nid not in by_id:
            raise KeyError(f"未知节点: {nid}")
        n = by_id[nid]
        op = str(act.get("op") or "")

        if op == "frame":
            qa28.frame(n, act["points"])
        elif op == "safe_text":
            if n["track_type"] != "text" or n.get("keyframes") or n.get("rotation"):
                raise ValueError("safe_text 仅处理静态文字")
            for q in qa28.layout(project):
                if q["type"] == "safe_area" and q["node_id"] == nid:
                    for axis, bound in [("x", 0.92 - q["half_width"]), ("y", 0.90 - q["half_height"])]:
                        if bound <= 0:
                            raise ValueError("文字过大，请缩小字号或分行")
                        key = "transform_" + axis
                        n[key] = max(-bound, min(bound, n[key]))
        elif op == "replace":
            field = act["field"]
            rid = str(act["resource_id"])
            pf = resources.preflight_project_resources(project_id, max_alternatives=10)
            matches = [
                a for q in pf["missing_or_unready"]
                if q["node_id"] == nid and q["field"] == field
                for a in q["alternatives"]
                if rid and str(a["resource_id"]) == rid
            ]
            if len(matches) != 1:
                raise ValueError("仅接受预检中同分类、已下载的唯一替代编号")
            a = matches[0]
            import re
            m = re.fullmatch(r"effects\[(\d+)\]\.name", field)
            if m:
                n["effects"][int(m[1])]["name"] = a["name"]
            else:
                n.update(engine.normalize_patch(n, {field: rid if field in ("flower", "bubble") else a["name"]}))
            engine.validate_visual(n)
        elif op == "add_audio_fade":
            if n["track_type"] != "audio":
                raise ValueError("add_audio_fade 仅支持音频节点")
            if act.get("fade_in_sec") is not None:
                n["fade_in_sec"] = max(0.0, float(act["fade_in_sec"]))
            if act.get("fade_out_sec") is not None:
                n["fade_out_sec"] = max(0.0, float(act["fade_out_sec"]))
        elif op == "trim_or_nudge_frames":
            if n.get("locked_frames") and not act.get("unlock_override"):
                raise ValueError(f"节点 {nid} 已锁定帧，禁止返修移动")
            sf = int(n["start_frame"]) if n.get("start_frame") is not None else timecode.sec_to_frame(float(n["start_sec"]), proj_fps)
            df = int(n["duration_frames"]) if n.get("duration_frames") is not None else max(1, timecode.sec_to_frame(float(n["duration_sec"]), proj_fps))
            sf += int(act.get("delta_start_frames", 0))
            df += int(act.get("delta_duration_frames", 0))
            if sf < 0 or df <= 0:
                raise ValueError("调整后帧位置或帧长无效")
            n["start_frame"] = sf
            n["duration_frames"] = df
            n["start_sec"] = round(timecode.frame_to_sec(sf, proj_fps), 9)
            n["duration_sec"] = round(timecode.frame_to_sec(df, proj_fps), 9)
            dsf = int(act.get("delta_source_start_frames", 0))
            if dsf != 0 and n["track_type"] in ("video", "audio") and n.get("media_type") != "image":
                src_f = int(n.get("source_start_frame") or timecode.sec_to_frame(float(n.get("source_start_sec", 0.0)), proj_fps)) + dsf
                if src_f < 0:
                    raise ValueError("源起帧不能为负")
                n["source_start_frame"] = src_f
                n["source_start_sec"] = round(timecode.frame_to_sec(src_f, proj_fps), 9)
            engine.validate_visual(n)
        elif op == "wrap_subtitle":
            if n["track_type"] != "text":
                raise ValueError("wrap_subtitle 仅支持文字节点")
            ori = "portrait" if int(project["height"]) > int(project["width"]) else "landscape"
            wrapped = subtitles_pro.wrap_chinese_subtitle(str(n.get("text") or ""), orientation=ori, max_units_per_line=act.get("max_units_per_line"))
            n["text"] = wrapped["wrapped_text"]
        elif op == "set_field":
            patch = act.get("patch")
            if not isinstance(patch, dict) or not patch:
                raise ValueError("set_field 需要非空 patch 字典")
            n.update(engine.normalize_patch(n, patch))
        else:
            raise ValueError(f"未知返修操作: {op}")

    # 严格核验：所有未在 targeted_ids 里的片段必须字节级完全不变！
    untouched_diffs: list[str] = []
    changed_ids: list[str] = []
    for n in project["nodes"]:
        nid = n["node_id"]
        if n != before_by_id.get(nid):
            changed_ids.append(nid)
            if nid not in targeted_ids:
                untouched_diffs.append(nid)

    if untouched_diffs:
        raise RuntimeError(f"安全不变量违背：未涉及节点被意外修改 {untouched_diffs}")

    after_rev = engine.revision(project)
    result: dict[str, Any] = {
        "project_id": project_id,
        "status": "preview",
        "before_revision": rev,
        "after_revision": after_rev,
        "changed_nodes": changed_ids,
        "untouched_nodes_count": len(project["nodes"]) - len(changed_ids),
        "untouched_nodes_verified": True,
        "draft_synced": False,
    }

    if commit and after_rev != rev:
        hist_root = engine.PROJECTS_DIR / ".history" / engine.digest(project["project_id"])
        hist_root.mkdir(parents=True, exist_ok=True)
        sid = uuid.uuid4().hex
        (hist_root / f"{sid}.json").write_text(json.dumps(before_snapshot, ensure_ascii=False), encoding="utf-8")
        engine.save_project(project, expected_revision=rev)
        result.update(status="saved", undo=sid)
        if recheck:
            result["recheck_audit"] = audit_project_issues(
                project_id,
                rendered_file_path=rendered_file_path,
                include_aesthetic_prompts=False,
            )

    return result
