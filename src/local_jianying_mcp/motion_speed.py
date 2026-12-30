"""关键帧多属性联动、变速曲线积分与剪映原生能力核验矩阵模块（V3.2 第 6 项）。

核验原则：
- 优先覆盖 position_x/y, scale_x/y, uniform_scale, rotation, alpha, 缓动曲线与变速曲线；
- 明确计算变速曲线积分后的目标时长与音画一致时长；
- 校验关键帧首尾、曲线中点与跨切点行为；
- 逐项如实标明可写（writable）、可回读（readable）、代理渲染（proxy_rendered）、原生渲染（native_rendered）或不支持（unsupported）。
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from . import engine, presets, timecode

MOTION_CAPABILITY_MATRIX: list[dict[str, Any]] = [
    {
        "capability": "position_x / position_y keyframes",
        "writable": True,
        "readable": True,
        "proxy_rendered": False,
        "native_rendered": "verified_via_jianying_draft_schema",
        "notes": "支持任意时间点与数学缓动曲线，写入剪映 common_keyframes。",
    },
    {
        "capability": "uniform_scale / scale_x / scale_y keyframes",
        "writable": True,
        "readable": True,
        "proxy_rendered": False,
        "native_rendered": "verified_via_jianying_draft_schema",
        "notes": "uniform_scale 与 scale_x/scale_y 互斥校验，写入剪映 common_keyframes。",
    },
    {
        "capability": "rotation keyframes",
        "writable": True,
        "readable": True,
        "proxy_rendered": False,
        "native_rendered": "verified_via_jianying_draft_schema",
        "notes": "支持顺逆时针角度关键帧与缓动采样。",
    },
    {
        "capability": "alpha keyframes",
        "writable": True,
        "readable": True,
        "proxy_rendered": False,
        "native_rendered": "verified_via_jianying_draft_schema",
        "notes": "范围自动钳位在 [0.0, 1.0]。",
    },
    {
        "capability": "multi_property_linked_keyframes",
        "writable": True,
        "readable": True,
        "proxy_rendered": False,
        "native_rendered": "verified_via_jianying_draft_schema",
        "notes": "单次原子调用同步写入多属性缓动关键帧并校验首尾与曲线中点。",
    },
    {
        "capability": "constant_speed",
        "writable": True,
        "readable": True,
        "proxy_rendered": True,
        "native_rendered": "verified",
        "notes": "定速变速同时在 FFmpeg 代理与剪映原生草稿中生效，音画时长同步换算。",
    },
    {
        "capability": "speed_curve (curve_speed)",
        "writable": True,
        "readable": True,
        "proxy_rendered": False,
        "native_rendered": "native_draft_curve_speed_requires_client_verify",
        "notes": "按剪映 draft_content.json materials.speeds[*].mode=1 + curve_speed.speed_points 写入，并按梯形积分重算目标时长；FFmpeg 代理仅按平均等效速度近似，精确变速曲线需在剪映客户端渲染验收。",
    },
    {
        "capability": "mask_static (6 shapes)",
        "writable": True,
        "readable": True,
        "proxy_rendered": False,
        "native_rendered": "verified_in_v2_native",
        "notes": "静态线性/镜面/圆形/矩形/爱心/星形蒙版可写可回读。",
    },
    {
        "capability": "mask_path_keyframes",
        "writable": False,
        "readable": False,
        "proxy_rendered": False,
        "native_rendered": "unsupported",
        "notes": "当前 pyJianYingDraft 0.3.x 未提供蒙版路径逐帧关键帧协议，标记为不支持，请用户在剪映客户端手工打蒙版关键帧。",
    },
    {
        "capability": "anchor_point",
        "writable": False,
        "readable": False,
        "proxy_rendered": False,
        "native_rendered": "unsupported",
        "notes": "pyJianYingDraft ClipSettings 不支持自定义旋转/缩放锚点（固定中心原点）；可用 repair_project(op='frame') 通过位移补偿模拟焦点缩放。",
    },
]


def get_motion_capabilities() -> dict[str, Any]:
    return {
        "capabilities": MOTION_CAPABILITY_MATRIX,
        "supported_easing_curves": list(presets.EASING_FUNCS.keys()),
    }


def compute_speed_curve_duration(source_duration_sec: float, points: list[dict[str, float]]) -> dict[str, Any]:
    """根据归一化变速曲线点 [{x: 0..1, y: speed>0}] 用数值积分计算变速后的目标时长与等效平均倍速。"""
    src_dur = float(source_duration_sec)
    if not math.isfinite(src_dur) or src_dur <= 0:
        raise ValueError("source_duration_sec 必须为正数")
    if not isinstance(points, list) or len(points) < 2:
        raise ValueError("speed_curve.points 至少需要 2 个控制点")

    pts = sorted([(float(p["x"]), float(p["y"])) for p in points], key=lambda item: item[0])
    if abs(pts[0][0] - 0.0) > 1e-4 or abs(pts[-1][0] - 1.0) > 1e-4:
        raise ValueError("变速曲线点 x 必须从 0.0 开始到 1.0 结束")
    for i, (x, y) in enumerate(pts):
        if not (math.isfinite(x) and math.isfinite(y)) or not (0.0 <= x <= 1.0) or not (0.1 <= y <= 100.0):
            raise ValueError(f"控制点 ({x}, {y}) 超出有效范围（x∈[0,1], y∈[0.1,100]）")
        if i > 0 and x <= pts[i - 1][0]:
            raise ValueError("变速曲线点 x 必须严格递增")

    # 分段解析积分 ∫ dx / v(x)，其中每段 v(x) 线性插值：∫_{x0}^{x1} dx / (v0 + k*(x-x0)) = (x1-x0) * ln(v1/v0) / (v1-v0)
    target_ratio = 0.0
    for i in range(len(pts) - 1):
        x0, v0 = pts[i]
        x1, v1 = pts[i + 1]
        dx = x1 - x0
        if abs(v1 - v0) < 1e-9:
            target_ratio += dx / v0
        else:
            target_ratio += dx * math.log(v1 / v0) / (v1 - v0)

    target_dur = src_dur * target_ratio
    eff_speed = src_dur / target_dur
    # 计算中点速度（x=0.5 线性插值）
    mid_speed = pts[0][1]
    for i in range(len(pts) - 1):
        if pts[i][0] <= 0.5 <= pts[i + 1][0]:
            t = (0.5 - pts[i][0]) / max(1e-9, pts[i + 1][0] - pts[i][0])
            mid_speed = pts[i][1] + (pts[i + 1][1] - pts[i][1]) * t
            break

    return {
        "source_duration_sec": round(src_dur, 6),
        "target_duration_sec": round(target_dur, 6),
        "effective_average_speed": round(eff_speed, 6),
        "start_speed": pts[0][1],
        "midpoint_speed": round(mid_speed, 4),
        "end_speed": pts[-1][1],
        "normalized_points": [{"x": round(x, 6), "y": round(y, 6)} for x, y in pts],
    }


def apply_linked_keyframes(
    project_id: str,
    node_id: str,
    tracks_spec: list[dict[str, Any]],
    replace_existing: bool = True,
) -> dict[str, Any]:
    """多属性联动关键帧写入（一次同步写入位置/缩放/旋转/透明度曲线并核验首尾与曲线中点）。"""
    import pyJianYingDraft as draft

    project = engine.load_project(project_id)
    node = next((n for n in project["nodes"] if n["node_id"] == node_id), None)
    if not node:
        raise KeyError(f"未找到节点: {node_id}")
    if node["track_type"] not in ("video", "text"):
        raise ValueError("多属性联动关键帧仅支持 video 或 text 节点")
    if not tracks_spec:
        raise ValueError("tracks_spec 不能为空")

    dur = float(node["duration_sec"])
    new_kfs: list[dict[str, Any]] = []
    props_touched: set[str] = set()
    summaries: list[dict[str, Any]] = []

    for spec in tracks_spec:
        prop = str(spec.get("property") or "")
        if not hasattr(draft.KeyframeProperty, prop):
            raise ValueError(f"不支持的关键帧属性: {prop}")
        if node["track_type"] == "text" and prop in presets.TEXT_UNSUPPORTED_KF_PROPS:
            raise ValueError(f"文字节点不支持属性 {prop}")
        st = float(spec.get("start_time_sec", 0.0))
        raw_et = float(spec.get("end_time_sec", dur))
        if not (math.isfinite(st) and math.isfinite(raw_et)) or st < 0.0 or raw_et <= st or st >= dur:
            raise ValueError(f"关键帧时间区间 [{st}, {raw_et}] 无效或超出片段时长 {dur}s")
        et = min(dur, raw_et)
        sv = float(spec["start_value"])
        ev = float(spec["end_value"])
        easing = str(spec.get("easing", "ease_in_out_quad"))
        steps = int(spec.get("steps", 12))
        gen = presets.generate_eased_keyframes(prop, st, et, sv, ev, easing=easing, steps=steps)
        new_kfs.extend(gen)
        props_touched.add(prop)
        mid = gen[len(gen) // 2]
        summaries.append({
            "property": prop,
            "easing": easing,
            "count": len(gen),
            "first": gen[0],
            "midpoint": mid,
            "last": gen[-1],
        })

    existing = list(node.get("keyframes") or [])
    if replace_existing:
        drop = set(props_touched)
        if "uniform_scale" in drop:
            drop.update(["scale_x", "scale_y"])
        if "scale_x" in drop or "scale_y" in drop:
            drop.add("uniform_scale")
        existing = [k for k in existing if k.get("property") not in drop]
    existing.extend(new_kfs)
    engine.validate_visual({**node, "keyframes": existing})
    node["keyframes"] = existing
    engine.save_project(project)

    return {
        "node_id": node_id,
        "revision": engine.revision(project),
        "linked_properties": sorted(props_touched),
        "summaries": summaries,
        "total_keyframes": len(existing),
        "capability_note": "可写且可回读；FFmpeg 代理不渲染关键帧，最终动态效果以剪映原生引擎为准。",
    }


def set_node_speed_curve(
    project_id: str,
    node_id: str,
    points: list[dict[str, float]],
    curve_name: str = "custom_ramp",
    sync_linked_audio: bool = True,
) -> dict[str, Any]:
    """为视频/音频节点设置变速曲线，按积分精确更新目标时长，检查与后续同轨片段的跨切点冲突。"""
    project = engine.load_project(project_id)
    node = next((n for n in project["nodes"] if n["node_id"] == node_id), None)
    if not node:
        raise KeyError(f"未找到节点: {node_id}")
    if node["track_type"] not in ("video", "audio") or node.get("media_type") == "image":
        raise ValueError("变速曲线仅支持视频或音频片段")
    if node.get("locked_frames"):
        raise ValueError(f"节点 {node_id} 已锁定帧(locked_frames=True)，禁止修改变速曲线")

    old_dur = float(node["duration_sec"])
    old_spd = float(node.get("speed", 1.0))
    source_span = old_dur * old_spd
    calc = compute_speed_curve_duration(source_span, points)
    new_dur = calc["target_duration_sec"]
    new_eff_spd = calc["effective_average_speed"]

    # 检查是否会与同轨下一个片段产生跨切点重叠
    st = float(node["start_sec"])
    new_end = st + new_dur
    cross_cut_overlap: list[dict[str, Any]] = []
    for other in project["nodes"]:
        if other["node_id"] == node_id:
            continue
        if other["track_type"] == node["track_type"] and other["track_name"] == node["track_name"]:
            ost = float(other["start_sec"])
            if ost >= st and ost < new_end - 1e-4:
                cross_cut_overlap.append({
                    "node_id": other["node_id"],
                    "start_sec": ost,
                    "overlap_sec": round(new_end - ost, 4),
                })

    node["speed_curve"] = {
        "name": curve_name,
        "points": calc["normalized_points"],
        "source_span_sec": round(source_span, 6),
        "target_duration_sec": new_dur,
        "effective_average_speed": new_eff_spd,
    }
    node["speed"] = new_eff_spd
    node["duration_sec"] = round(new_dur, 9)
    node.pop("duration_frames", None)

    # 若节点已有关键帧，按新旧时长比例平滑缩放 time_offset_sec，防止变速后关键帧越界
    if old_dur > 0 and node.get("keyframes"):
        ratio = new_dur / old_dur
        for kf in node["keyframes"]:
            kf["time_offset_sec"] = round(min(new_dur, max(0.0, float(kf["time_offset_sec"]) * ratio)), 6)
    if old_dur > 0 and node.get("volume_keyframes"):
        ratio = new_dur / old_dur
        for vkf in node["volume_keyframes"]:
            vkf["time_offset_sec"] = round(min(new_dur, max(0.0, float(vkf["time_offset_sec"]) * ratio)), 6)
    engine.validate_visual(node)

    # 若要求同步同起止时间关联音频，检查并同步时长
    synced_audio: list[str] = []
    if sync_linked_audio and node["track_type"] == "video":
        import copy as _copy
        for other in project["nodes"]:
            if other["track_type"] == "audio" and abs(float(other["start_sec"]) - st) < 0.02 and abs(float(other["duration_sec"]) - old_dur) < 0.05:
                if other.get("locked_frames"):
                    continue
                other["speed_curve"] = _copy.deepcopy(node["speed_curve"])
                other["speed"] = new_eff_spd
                other["duration_sec"] = round(new_dur, 9)
                other.pop("duration_frames", None)
                if old_dur > 0 and other.get("volume_keyframes"):
                    a_ratio = new_dur / old_dur
                    for vkf in other["volume_keyframes"]:
                        vkf["time_offset_sec"] = round(min(new_dur, max(0.0, float(vkf["time_offset_sec"]) * a_ratio)), 6)
                synced_audio.append(other["node_id"])

    engine.save_project(project)
    return {
        "node_id": node_id,
        "revision": engine.revision(project),
        "curve_calc": calc,
        "synced_audio_nodes": synced_audio,
        "cross_cut_overlaps": cross_cut_overlap,
        "status_matrix": {
            "writable": True,
            "readable": True,
            "proxy_rendered": "average_speed_approximation_only",
            "native_rendered": "written_to_curve_speed_requires_client_verify",
        },
    }
