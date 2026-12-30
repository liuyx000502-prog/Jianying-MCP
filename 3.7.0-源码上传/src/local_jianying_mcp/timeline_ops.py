"""精简 Canonical XML 时间线快照与确定性波纹/批量编辑模块（V2.7.0，全离线跨设备可用）。

借鉴剪映官方内部 editing-xml-timeline 设计，大幅降低外部 Agent 的上下文 Token 与多步改稿成本：
1. export_timeline_xml：将托管工程渲染为极简 `<draft><main>...</main><multi>...</multi></draft>` XML，
   相比冗长的 JSON 节点列表减少 ~70% 上下文 Token。
2. ripple_edit_timeline：支持带 `expected_revision` 并发锁、`request_id` 幂等与 `dry_run=True` 预检的
   确定性时间线结构操作：
   - ripple_delete：删掉 [start_sec, end_sec) 区间，跨界片段自动精准截断/切分（同步按 speed 重算 source_start_sec），
     后续所有视频/音频/字幕自动前移对齐；
   - insert_gap：在 at_sec 处插入空隙，后续片段自动整体后移；
   - split_clip：将单片段在 split_at_sec 切分为 2 个完全独立可编辑片段；
   - batch_patch：按 track_type / track_name / role / 时间窗一键批量修改样式或属性。
"""

from __future__ import annotations

import copy
import math
import re
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape, quoteattr

from . import engine, tracks


def _fmt_sec(val: float) -> str:
    s = f"{float(val):.4f}".rstrip("0").rstrip(".")
    return s if s and s != "-0" else "0"


def _fmt_ms(val: float) -> str:
    return str(int(round(float(val) * 1000)))


def export_timeline_xml(project_id: str, time_unit: str = "sec") -> dict[str, Any]:
    """输出紧凑 Canonical XML 时间线快照，减少 ~70% LLM 上下文 Token 消耗。"""
    if time_unit not in ("sec", "ms"):
        raise ValueError("time_unit 仅支持 sec 或 ms")

    project = engine.load_project(project_id)
    nodes = sorted(project.get("nodes", []), key=lambda x: (float(x["start_sec"]), x.get("track_name", "")))
    rev = engine.revision(project)
    total_dur = max((float(n["start_sec"]) + float(n["duration_sec"]) for n in nodes), default=0.0)
    fmt = _fmt_ms if time_unit == "ms" else _fmt_sec

    main_nodes = [n for n in nodes if n["track_type"] == "video" and n["track_name"] == "video_main"]
    multi_nodes = [n for n in nodes if not (n["track_type"] == "video" and n["track_name"] == "video_main")]

    def _attrs(pairs: list[tuple[str, Any]]) -> str:
        parts = []
        for k, v in pairs:
            if v is None or v == "" or v is False:
                continue
            parts.append(f"{k}={quoteattr(str(v))}")
        return (" " + " ".join(parts)) if parts else ""

    lines: list[str] = [
        f'<draft project_id={quoteattr(project["project_id"])} width="{project["width"]}" '
        f'height="{project["height"]}" fps="{project["fps"]}" duration="{fmt(total_dur)}" '
        f'unit="{time_unit}" revision="{rev[:16]}">'
    ]

    # 轨道目录摘要
    layout = tracks.layout(nodes)
    if layout:
        lines.append("  <tracks>")
        for tr in layout:
            lines.append(
                f'    <track type={quoteattr(tr["type"])} name={quoteattr(tr["track_name"])} '
                f'display={quoteattr(tr["display"])} clips="{tr["clips"]}"/>'
            )
        lines.append("  </tracks>")

    def _render_node(n: dict[str, Any], indent: str) -> str:
        t = n["track_type"]
        if t == "video":
            a = _attrs(
                [
                    ("id", n["node_id"]),
                    ("track", n["track_name"]),
                    ("media", n.get("media_type", "video")),
                    ("src", Path(n["file_path"]).name),
                    ("start", fmt(n["start_sec"])),
                    ("dur", fmt(n["duration_sec"])),
                    ("src_start", fmt(n.get("source_start_sec", 0.0)) if float(n.get("source_start_sec", 0.0)) > 0 else None),
                    ("speed", _fmt_sec(n["speed"]) if float(n.get("speed", 1.0)) != 1.0 else None),
                    ("vol", _fmt_sec(n["volume"]) if float(n.get("volume", 1.0)) != 1.0 else None),
                    ("scale", f"{_fmt_sec(n.get('scale_x', 1.0))}x{_fmt_sec(n.get('scale_y', 1.0))}" if (float(n.get("scale_x", 1.0)) != 1.0 or float(n.get("scale_y", 1.0)) != 1.0) else None),
                    ("pos", f"{_fmt_sec(n.get('transform_x', 0.0))},{_fmt_sec(n.get('transform_y', 0.0))}" if (float(n.get("transform_x", 0.0)) != 0.0 or float(n.get("transform_y", 0.0)) != 0.0) else None),
                    ("transition", n.get("transition_name")),
                    ("filter", n.get("filter_name")),
                    ("intro", n.get("intro_animation")),
                    ("outro", n.get("outro_animation")),
                    ("group", n.get("group_animation")),
                    ("mask", (n.get("mask") or {}).get("type") if isinstance(n.get("mask"), dict) else None),
                    ("kf", len(n.get("keyframes") or []) if n.get("keyframes") else None),
                ]
            )
            return f"{indent}<video{a}/>"
        if t == "audio":
            a = _attrs(
                [
                    ("id", n["node_id"]),
                    ("track", n["track_name"]),
                    ("src", Path(n["file_path"]).name),
                    ("start", fmt(n["start_sec"])),
                    ("dur", fmt(n["duration_sec"])),
                    ("src_start", fmt(n.get("source_start_sec", 0.0)) if float(n.get("source_start_sec", 0.0)) > 0 else None),
                    ("speed", _fmt_sec(n["speed"]) if float(n.get("speed", 1.0)) != 1.0 else None),
                    ("vol", _fmt_sec(n.get("volume", 1.0))),
                    ("fade_in", fmt(n["fade_in_sec"]) if float(n.get("fade_in_sec", 0.0)) > 0 else None),
                    ("fade_out", fmt(n["fade_out_sec"]) if float(n.get("fade_out_sec", 0.0)) > 0 else None),
                    ("vol_kf", len(n.get("volume_keyframes") or []) if n.get("volume_keyframes") else None),
                ]
            )
            return f"{indent}<audio{a}/>"
        # text
        flower_ref = n.get("flower")
        bubble_ref = n.get("bubble")
        a = _attrs(
            [
                ("id", n["node_id"]),
                ("track", n["track_name"]),
                ("start", fmt(n["start_sec"])),
                ("dur", fmt(n["duration_sec"])),
                ("size", _fmt_sec(n.get("font_size", 8.0))),
                ("color", n.get("color_hex")),
                ("y", _fmt_sec(n.get("transform_y", -0.75))),
                ("x", _fmt_sec(n.get("transform_x", 0.0)) if float(n.get("transform_x", 0.0)) != 0.0 else None),
                ("preset", n.get("preset")),
                ("font", n.get("font_name")),
                ("flower", flower_ref.get("resource_id") if isinstance(flower_ref, dict) else flower_ref),
                ("bubble", bubble_ref.get("resource_id") if isinstance(bubble_ref, dict) else bubble_ref),
                ("intro", n.get("intro_animation")),
                ("outro", n.get("outro_animation")),
                ("loop", n.get("loop_animation")),
            ]
        )
        body = escape(str(n.get("text") or "")).replace("\n", "&#10;")
        return f"{indent}<text{a}>{body}</text>"

    lines.append("  <main>")
    for n in main_nodes:
        lines.append(_render_node(n, "    "))
    lines.append("  </main>")

    lines.append("  <multi>")
    for n in multi_nodes:
        lines.append(_render_node(n, "    "))
    lines.append("  </multi>")
    lines.append("</draft>")

    xml_str = "\n".join(lines)
    return {
        "project_id": project["project_id"],
        "revision": rev,
        "total_duration_sec": round(total_dur, 4),
        "node_count": len(nodes),
        "time_unit": time_unit,
        "xml": xml_str,
    }


def _node_matches_scope(
    node: dict[str, Any],
    track_types: list[str] | None = None,
    track_names: list[str] | None = None,
    role: str | None = None,
    start_after_sec: float | None = None,
    end_before_sec: float | None = None,
) -> bool:
    if track_types and node.get("track_type") not in track_types:
        return False
    if track_names and node.get("track_name") not in track_names:
        return False
    if role:
        role_map = tracks.ROLES.get(node["track_type"], {})
        if role not in role_map:
            return False
        role_track = role_map[role]
        tname = node.get("track_name", "").split(" #")[0]
        if tname != role_track and not tname.startswith(role_track + "_"):
            return False
    st = float(node["start_sec"])
    et = st + float(node["duration_sec"])
    if start_after_sec is not None and st < float(start_after_sec) - 1e-4:
        return False
    if end_before_sec is not None and et > float(end_before_sec) + 1e-4:
        return False
    return True


def _trim_keyframes(kfs: list[dict[str, Any]], cut_offset: float, new_dur: float) -> list[dict[str, Any]]:
    out = []
    for kf in kfs:
        t = round(float(kf["time_offset_sec"]) - cut_offset, 4)
        if 0.0 <= t <= new_dur + 1e-4:
            item = dict(kf)
            item["time_offset_sec"] = max(0.0, min(t, new_dur))
            out.append(item)
    return out


def _ensure_unlocked(node: dict[str, Any], op: str) -> None:
    if node.get("locked_frames"):
        raise ValueError(f"节点 {node.get('node_id')} 已锁定帧(locked_frames=True)，禁止 {op} 静默改动其帧位置")


def _clear_frame_fields(node: dict[str, Any], *, start: bool = False, duration: bool = False, source: bool = False) -> None:
    if start:
        node.pop("start_frame", None)
    if duration:
        node.pop("duration_frames", None)
    if source:
        node.pop("source_start_frame", None)
        node.pop("source_start_us", None)


def _split_node_at(node: dict[str, Any], split_at_sec: float) -> tuple[dict[str, Any], dict[str, Any]]:
    _ensure_unlocked(node, "split_clip")
    if node.get("speed_curve"):
        raise ValueError(f"节点 {node.get('node_id')} 含有非线性变速曲线(speed_curve)，不支持线性拆分，请先清除变速曲线")
    st = float(node["start_sec"])
    dur = float(node["duration_sec"])
    et = st + dur
    if not (st + 0.02 < split_at_sec < et - 0.02):
        raise ValueError(f"切分时间 {split_at_sec}s 必须严格位于片段区间 ({st:.3f}s, {et:.3f}s) 内部")

    left_dur = round(split_at_sec - st, 9)
    right_dur = round(et - split_at_sec, 9)

    left = copy.deepcopy(node)
    left["duration_sec"] = left_dur
    _clear_frame_fields(left, duration=True)
    left["outro_animation"] = None
    left["outro_duration_sec"] = None
    if left.get("keyframes"):
        left["keyframes"] = _trim_keyframes(left["keyframes"], 0.0, left_dur)
    if left.get("volume_keyframes"):
        left["volume_keyframes"] = _trim_keyframes(left["volume_keyframes"], 0.0, left_dur)

    right = copy.deepcopy(node)
    prefix = {"video": "vid", "audio": "aud", "text": "txt"}.get(node["track_type"], "nod")
    right["node_id"] = engine._next_node_id(prefix)
    right["start_sec"] = round(split_at_sec, 9)
    right["duration_sec"] = right_dur
    _clear_frame_fields(right, start=True, duration=True)
    right["intro_animation"] = None
    right["intro_duration_sec"] = None
    right["transition_name"] = None
    if node["track_type"] in ("video", "audio") and node.get("media_type") != "image":
        spd = float(node.get("speed", 1.0))
        right["source_start_sec"] = round(float(node.get("source_start_sec", 0.0)) + left_dur * spd, 9)
        _clear_frame_fields(right, source=True)
    if right.get("keyframes"):
        right["keyframes"] = _trim_keyframes(right["keyframes"], left_dur, right_dur)
    if right.get("volume_keyframes"):
        right["volume_keyframes"] = _trim_keyframes(right["volume_keyframes"], left_dur, right_dur)

    engine.validate_visual(left)
    engine.validate_visual(right)
    return left, right


def ripple_edit_timeline(
    project_id: str,
    expected_revision: str,
    request_id: str,
    operation: str,
    start_sec: float | None = None,
    end_sec: float | None = None,
    at_sec: float | None = None,
    duration_sec: float | None = None,
    node_id: str | None = None,
    split_at_sec: float | None = None,
    patch: dict[str, Any] | None = None,
    track_types: list[str] | None = None,
    track_names: list[str] | None = None,
    role: str | None = None,
    split_straddling: bool = True,
    dry_run: bool = True,
) -> dict[str, Any]:
    """确定性波纹/批量时间线编辑（带乐观锁 expected_revision + request_id 幂等 + dry_run 试编译预检）。"""
    if operation not in ("ripple_delete", "insert_gap", "split_clip", "batch_patch"):
        raise ValueError("operation 仅支持 ripple_delete、insert_gap、split_clip 或 batch_patch")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", request_id or ""):
        raise ValueError("请提供有效的 request_id（1-128 位字母/数字/下划线/短横线）")

    sig = engine.digest(
        [
            expected_revision,
            operation,
            start_sec,
            end_sec,
            at_sec,
            duration_sec,
            node_id,
            split_at_sec,
            patch,
            track_types,
            track_names,
            role,
            split_straddling,
        ]
    )

    with engine.edit_batch(project_id, preview=dry_run) as project:
        current = engine.revision(project)
        receipts = project.setdefault("revision_receipts", {})
        if request_id in receipts:
            saved = receipts[request_id]
            if saved["signature"] != sig:
                raise ValueError("请求编号已用于其他修改")
            return {"status": "already_applied", "applied_revision": saved["revision"], "revision": current}
        if expected_revision != current:
            raise ValueError("时间线已变化，请重新 find_nodes 或 export_timeline_xml 获取最新 revision")

        summary: dict[str, Any] = {"operation": operation}

        if operation == "ripple_delete":
            if start_sec is None or end_sec is None:
                raise ValueError("ripple_delete 必须提供 start_sec 和 end_sec")
            s_cut, e_cut = float(start_sec), float(end_sec)
            if not (math.isfinite(s_cut) and math.isfinite(e_cut)) or s_cut < 0 or e_cut <= s_cut:
                raise ValueError("ripple_delete 区间无效，要求 0 <= start_sec < end_sec")
            cut_len = round(e_cut - s_cut, 9)
            new_nodes: list[dict[str, Any]] = []
            deleted_ids: list[str] = []
            trimmed_ids: list[str] = []
            split_created: list[str] = []
            shifted_count = 0

            for n in project["nodes"]:
                if not _node_matches_scope(n, track_types=track_types, track_names=track_names, role=role):
                    new_nodes.append(n)
                    continue
                nst = float(n["start_sec"])
                ndur = float(n["duration_sec"])
                net = nst + ndur
                if net <= s_cut + 1e-4:
                    new_nodes.append(n)
                elif nst >= e_cut - 1e-4:
                    _ensure_unlocked(n, "ripple_delete")
                    n["start_sec"] = round(max(0.0, nst - cut_len), 9)
                    _clear_frame_fields(n, start=True)
                    shifted_count += 1
                    new_nodes.append(n)
                elif nst >= s_cut - 1e-4 and net <= e_cut + 1e-4:
                    _ensure_unlocked(n, "ripple_delete")
                    deleted_ids.append(n["node_id"])
                elif nst < s_cut and net > e_cut:
                    _ensure_unlocked(n, "ripple_delete")
                    if n.get("speed_curve"):
                        raise ValueError(f"节点 {n.get('node_id')} 含有非线性变速曲线(speed_curve)，不支持横跨波纹删除")
                    # 横跨删除区间：拆为左右两段并把右段左移无缝拼接
                    left = copy.deepcopy(n)
                    left_dur = round(s_cut - nst, 9)
                    left["duration_sec"] = left_dur
                    _clear_frame_fields(left, duration=True)
                    left["outro_animation"] = None
                    left["outro_duration_sec"] = None
                    if left.get("keyframes"):
                        left["keyframes"] = _trim_keyframes(left["keyframes"], 0.0, left_dur)
                    if left.get("volume_keyframes"):
                        left["volume_keyframes"] = _trim_keyframes(left["volume_keyframes"], 0.0, left_dur)

                    right = copy.deepcopy(n)
                    prefix = {"video": "vid", "audio": "aud", "text": "txt"}.get(n["track_type"], "nod")
                    right["node_id"] = engine._next_node_id(prefix)
                    right_dur = round(net - e_cut, 9)
                    right["start_sec"] = round(s_cut, 9)
                    right["duration_sec"] = right_dur
                    _clear_frame_fields(right, start=True, duration=True)
                    right["intro_animation"] = None
                    right["intro_duration_sec"] = None
                    if n["track_type"] in ("video", "audio") and n.get("media_type") != "image":
                        spd = float(n.get("speed", 1.0))
                        right["source_start_sec"] = round(float(n.get("source_start_sec", 0.0)) + (e_cut - nst) * spd, 9)
                        _clear_frame_fields(right, source=True)
                    if right.get("keyframes"):
                        right["keyframes"] = _trim_keyframes(right["keyframes"], e_cut - nst, right_dur)
                    if right.get("volume_keyframes"):
                        right["volume_keyframes"] = _trim_keyframes(right["volume_keyframes"], e_cut - nst, right_dur)

                    engine.validate_visual(left)
                    engine.validate_visual(right)
                    new_nodes.extend([left, right])
                    trimmed_ids.append(n["node_id"])
                    split_created.append(right["node_id"])
                elif nst < s_cut < net <= e_cut + 1e-4:
                    _ensure_unlocked(n, "ripple_delete")
                    if n.get("speed_curve"):
                        raise ValueError(f"节点 {n.get('node_id')} 含有非线性变速曲线(speed_curve)，不支持波纹截断")
                    new_dur = round(s_cut - nst, 9)
                    if new_dur >= 0.02:
                        n["duration_sec"] = new_dur
                        _clear_frame_fields(n, duration=True)
                        if n.get("keyframes"):
                            n["keyframes"] = _trim_keyframes(n["keyframes"], 0.0, new_dur)
                        if n.get("volume_keyframes"):
                            n["volume_keyframes"] = _trim_keyframes(n["volume_keyframes"], 0.0, new_dur)
                        engine.validate_visual(n)
                        new_nodes.append(n)
                        trimmed_ids.append(n["node_id"])
                    else:
                        deleted_ids.append(n["node_id"])
                else:
                    # s_cut <= nst < e_cut < net
                    _ensure_unlocked(n, "ripple_delete")
                    if n.get("speed_curve"):
                        raise ValueError(f"节点 {n.get('node_id')} 含有非线性变速曲线(speed_curve)，不支持波纹截断")
                    trim_head = round(e_cut - nst, 9)
                    new_dur = round(net - e_cut, 9)
                    if new_dur >= 0.02:
                        n["start_sec"] = round(s_cut, 9)
                        n["duration_sec"] = new_dur
                        _clear_frame_fields(n, start=True, duration=True)
                        if n["track_type"] in ("video", "audio") and n.get("media_type") != "image":
                            spd = float(n.get("speed", 1.0))
                            n["source_start_sec"] = round(float(n.get("source_start_sec", 0.0)) + trim_head * spd, 9)
                            _clear_frame_fields(n, source=True)
                        if n.get("keyframes"):
                            n["keyframes"] = _trim_keyframes(n["keyframes"], trim_head, new_dur)
                        if n.get("volume_keyframes"):
                            n["volume_keyframes"] = _trim_keyframes(n["volume_keyframes"], trim_head, new_dur)
                        engine.validate_visual(n)
                        new_nodes.append(n)
                        trimmed_ids.append(n["node_id"])
                    else:
                        deleted_ids.append(n["node_id"])

            project["nodes"] = new_nodes
            summary.update(
                {
                    "deleted_range_sec": [s_cut, e_cut],
                    "removed_duration_sec": cut_len,
                    "deleted_node_ids": deleted_ids,
                    "trimmed_node_ids": trimmed_ids,
                    "split_created_node_ids": split_created,
                    "shifted_count": shifted_count,
                }
            )

        elif operation == "insert_gap":
            if at_sec is None or duration_sec is None:
                raise ValueError("insert_gap 必须提供 at_sec 和 duration_sec")
            at_t, gap = float(at_sec), float(duration_sec)
            if not (math.isfinite(at_t) and math.isfinite(gap)) or at_t < 0 or gap <= 0:
                raise ValueError("insert_gap 参数无效，要求 at_sec >= 0 且 duration_sec > 0")
            new_nodes = []
            shifted_count = 0
            split_created = []
            for n in project["nodes"]:
                if not _node_matches_scope(n, track_types=track_types, track_names=track_names, role=role):
                    new_nodes.append(n)
                    continue
                nst = float(n["start_sec"])
                net = nst + float(n["duration_sec"])
                if nst >= at_t - 1e-4:
                    _ensure_unlocked(n, "insert_gap")
                    n["start_sec"] = round(nst + gap, 9)
                    n.pop("start_frame", None)
                    shifted_count += 1
                    new_nodes.append(n)
                elif split_straddling and nst + 0.02 < at_t < net - 0.02:
                    left, right = _split_node_at(n, at_t)
                    right["start_sec"] = round(at_t + gap, 9)
                    _clear_frame_fields(right, start=True)
                    split_created.append(right["node_id"])
                    shifted_count += 1
                    new_nodes.extend([left, right])
                else:
                    new_nodes.append(n)
            project["nodes"] = new_nodes
            summary.update({"at_sec": at_t, "gap_sec": gap, "shifted_count": shifted_count, "split_created_node_ids": split_created})

        elif operation == "split_clip":
            if not node_id or split_at_sec is None:
                raise ValueError("split_clip 必须提供 node_id 和 split_at_sec")
            idx = next((i for i, n in enumerate(project["nodes"]) if n["node_id"] == node_id), None)
            if idx is None:
                raise KeyError(f"未找到节点: {node_id}")
            left, right = _split_node_at(project["nodes"][idx], float(split_at_sec))
            project["nodes"][idx : idx + 1] = [left, right]
            summary.update(
                {
                    "left_node_id": left["node_id"],
                    "right_node_id": right["node_id"],
                    "split_at_sec": float(split_at_sec),
                }
            )

        elif operation == "batch_patch":
            if not isinstance(patch, dict) or not patch:
                raise ValueError("batch_patch 必须提供非空 patch 字典")
            if set(patch) & {"node_id", "track_type", "file_path", "media_type"}:
                raise ValueError("batch_patch 不允许修改 node_id/track_type/file_path/media_type")
            matched_ids: list[str] = []
            for n in project["nodes"]:
                if not _node_matches_scope(
                    n,
                    track_types=track_types,
                    track_names=track_names,
                    role=role,
                    start_after_sec=start_sec,
                    end_before_sec=end_sec,
                ):
                    continue
                norm = engine.normalize_patch(n, patch, project)
                n.update(norm)
                matched_ids.append(n["node_id"])
            if not matched_ids:
                raise ValueError("batch_patch 未命中任何节点，请检查筛选条件")
            summary.update({"matched_count": len(matched_ids), "matched_node_ids": matched_ids, "patch_keys": sorted(patch.keys())})

        new_rev = engine.revision(project)
        if not dry_run:
            receipts[request_id] = {"signature": sig, "revision": new_rev}

        return {
            "status": "preview" if dry_run else "applied",
            "project_id": project["project_id"],
            "previous_revision": current,
            "revision": new_rev,
            "node_count": len(project["nodes"]),
            "summary": summary,
        }
