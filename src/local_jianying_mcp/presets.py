"""高级动效缓动曲线、调色参数归一化与爆款文字/字幕排版预设模块（V2.5）。"""

from __future__ import annotations

import math
from typing import Any, Callable

# 符合 9:16 竖屏安全区（-0.55 <= transform_y <= 0.72）的剪映原生文字预设
TEXT_PRESETS: dict[str, dict[str, Any]] = {
    "douyin_caption_clean": {
        "description": "抖音高可读口播字幕：纯白加粗 + 黑色描边 + 轻阴影，默认置于安全区底部(-0.52)",
        "style": {
            "font_size": 7.5,
            "color_hex": "#FFFFFF",
            "bold": True,
            "border_color_hex": "#000000",
            "border_width": 45.0,
            "shadow": {"alpha": 0.65, "color_hex": "#000000", "diffuse": 10.0, "distance": 3.0, "angle": -45.0},
            "transform_y": -0.52,
            "max_line_width": 0.80,
        },
    },
    "douyin_caption_yellow_pop": {
        "description": "高留存强调字幕：明黄加粗 + 深黑描边 + 阴影，适合重点卖点/金句",
        "style": {
            "font_size": 8.5,
            "color_hex": "#FFE600",
            "bold": True,
            "border_color_hex": "#111111",
            "border_width": 55.0,
            "shadow": {"alpha": 0.75, "color_hex": "#000000", "diffuse": 12.0, "distance": 4.0, "angle": -45.0},
            "transform_y": -0.48,
            "max_line_width": 0.78,
        },
    },
    "viral_hook_hero": {
        "description": "前 3 秒大字爆点主标题：超大白字 + 粗描边 + 强投影，居中偏上(0.28)",
        "style": {
            "font_size": 12.0,
            "color_hex": "#FFFFFF",
            "bold": True,
            "border_color_hex": "#000000",
            "border_width": 65.0,
            "shadow": {"alpha": 0.85, "color_hex": "#000000", "diffuse": 16.0, "distance": 6.0, "angle": -45.0},
            "transform_y": 0.28,
            "max_line_width": 0.76,
            "letter_spacing": 2,
        },
    },
    "pill_tag_dark": {
        "description": "深色半透明圆角胶囊标签：适合左上/中上角场景说明与卖点角标",
        "style": {
            "font_size": 7.0,
            "color_hex": "#FFFFFF",
            "bold": True,
            "border_color_hex": None,
            "background": {"color": "#111111", "style": 1, "alpha": 0.82, "round_radius": 0.35, "height": 0.16, "width": 0.18},
            "transform_y": 0.58,
            "max_line_width": 0.75,
        },
    },
    "pill_tag_accent": {
        "description": "高对比暖色胶囊重点条：深色字配明黄圆角底框，抓人眼球",
        "style": {
            "font_size": 7.5,
            "color_hex": "#111111",
            "bold": True,
            "border_color_hex": None,
            "background": {"color": "#FFD400", "style": 1, "alpha": 0.95, "round_radius": 0.30, "height": 0.16, "width": 0.18},
            "transform_y": 0.52,
            "max_line_width": 0.75,
        },
    },
    "cinematic_subtitle": {
        "description": "电影感细字宽字距字幕：克制优雅，适合纪实/VLOG/品牌片",
        "style": {
            "font_size": 6.5,
            "color_hex": "#F5F5F5",
            "bold": False,
            "border_color_hex": None,
            "shadow": {"alpha": 0.6, "color_hex": "#000000", "diffuse": 14.0, "distance": 2.0, "angle": -90.0},
            "letter_spacing": 4,
            "transform_y": -0.52,
            "max_line_width": 0.82,
        },
    },
    "step_badge": {
        "description": "步骤/卖点卡片标题：深蓝底框 + 白色粗体，适合教程与工艺展示",
        "style": {
            "font_size": 8.0,
            "color_hex": "#FFFFFF",
            "bold": True,
            "border_color_hex": None,
            "background": {"color": "#163A5F", "style": 1, "alpha": 0.90, "round_radius": 0.25, "height": 0.18, "width": 0.20},
            "transform_y": 0.62,
            "max_line_width": 0.76,
        },
    },
}


def _ease_linear(t: float) -> float:
    return t


def _ease_in_quad(t: float) -> float:
    return t * t


def _ease_out_quad(t: float) -> float:
    return 1.0 - (1.0 - t) * (1.0 - t)


def _ease_in_out_quad(t: float) -> float:
    return 2.0 * t * t if t < 0.5 else 1.0 - pow(-2.0 * t + 2.0, 2) / 2.0


def _ease_in_cubic(t: float) -> float:
    return t * t * t


def _ease_out_cubic(t: float) -> float:
    return 1.0 - pow(1.0 - t, 3)


def _ease_in_out_cubic(t: float) -> float:
    return 4.0 * t * t * t if t < 0.5 else 1.0 - pow(-2.0 * t + 2.0, 3) / 2.0


def _ease_out_back(t: float) -> float:
    c1 = 1.70158
    c3 = c1 + 1.0
    return 1.0 + c3 * pow(t - 1.0, 3) + c1 * pow(t - 1.0, 2)


EASING_FUNCS: dict[str, Callable[[float], float]] = {
    "linear": _ease_linear,
    "ease_in_quad": _ease_in_quad,
    "ease_out_quad": _ease_out_quad,
    "ease_in_out_quad": _ease_in_out_quad,
    "ease_in_cubic": _ease_in_cubic,
    "ease_out_cubic": _ease_out_cubic,
    "ease_in_out_cubic": _ease_in_out_cubic,
    "ease_out_back": _ease_out_back,
}


MOTION_PRESETS: dict[str, dict[str, Any]] = {
    "punch_in": {
        "description": "强节奏缓出推近（适合口播强调瞬间，0.35s 从 1.0 推到 1.14）",
        "property": "uniform_scale",
        "start_value": 1.0,
        "end_value": 1.14,
        "easing": "ease_out_cubic",
        "default_duration_sec": 0.35,
    },
    "slow_zoom_in": {
        "description": "电影感缓慢推进（Ken Burns 推镜，1.0 -> 1.12）",
        "property": "uniform_scale",
        "start_value": 1.0,
        "end_value": 1.12,
        "easing": "ease_in_out_quad",
        "default_duration_sec": None,
    },
    "slow_zoom_out": {
        "description": "电影感缓慢拉远（1.12 -> 1.0）",
        "property": "uniform_scale",
        "start_value": 1.12,
        "end_value": 1.0,
        "easing": "ease_in_out_quad",
        "default_duration_sec": None,
    },
    "pan_left_to_right": {
        "description": "平滑从左到右横移（position_x: -0.06 -> 0.06）",
        "property": "position_x",
        "start_value": -0.06,
        "end_value": 0.06,
        "easing": "ease_in_out_quad",
        "default_duration_sec": None,
    },
    "pan_right_to_left": {
        "description": "平滑从右到左横移（position_x: 0.06 -> -0.06）",
        "property": "position_x",
        "start_value": 0.06,
        "end_value": -0.06,
        "easing": "ease_in_out_quad",
        "default_duration_sec": None,
    },
    "fade_in": {
        "description": "平滑淡入（alpha: 0.0 -> 1.0）",
        "property": "alpha",
        "start_value": 0.0,
        "end_value": 1.0,
        "easing": "ease_out_quad",
        "default_duration_sec": 0.5,
    },
    "fade_out": {
        "description": "平滑淡出（alpha: 1.0 -> 0.0）",
        "property": "alpha",
        "start_value": 1.0,
        "end_value": 0.0,
        "easing": "ease_in_quad",
        "default_duration_sec": 0.5,
    },
    "pop_in": {
        "description": "微过冲弹性弹出（uniform_scale: 0.75 -> 1.0，ease_out_back）",
        "property": "uniform_scale",
        "start_value": 0.75,
        "end_value": 1.0,
        "easing": "ease_out_back",
        "default_duration_sec": 0.35,
    },
}


def list_text_presets() -> dict[str, Any]:
    """列出内置的爆款文字/字幕排版预设及动效预设。"""
    return {
        "text_presets": {
            name: {"description": cfg["description"], "style": cfg["style"]}
            for name, cfg in TEXT_PRESETS.items()
        },
        "motion_presets": MOTION_PRESETS,
        "easing_curves": list(EASING_FUNCS.keys()),
    }


def resolve_text_preset(preset_name: str | None) -> dict[str, Any]:
    if not preset_name:
        return {}
    cfg = TEXT_PRESETS.get(preset_name)
    if not cfg:
        raise ValueError(f"未知文字预设: {preset_name}，可选: {', '.join(TEXT_PRESETS.keys())}")
    return dict(cfg["style"])


def normalize_color_adjust(color_adjust: dict[str, Any] | None) -> dict[str, float] | None:
    """校验并归一化基础调色参数（brightness / contrast / saturation，统一映射到 -1.0 ~ 1.0）。"""
    if color_adjust is None:
        return None
    if not isinstance(color_adjust, dict):
        raise ValueError("color_adjust 必须为字典，如 {'brightness': 0.1, 'contrast': 0.15, 'saturation': 0.2}")
    allowed = {"brightness", "contrast", "saturation"}
    unknown = set(color_adjust) - allowed
    if unknown:
        raise ValueError(f"color_adjust 包含不支持的字段: {sorted(unknown)}，仅支持 brightness/contrast/saturation")
    out: dict[str, float] = {}
    for k, raw_v in color_adjust.items():
        if raw_v is None:
            continue
        v = float(raw_v)
        if not math.isfinite(v):
            raise ValueError(f"color_adjust.{k} 必须为有限数值")
        # 兼容 -100~100 百分制写法，自动归一化为 -1.0~1.0
        if abs(v) > 1.0:
            if abs(v) > 100.0:
                raise ValueError(f"color_adjust.{k} 超出范围（支持 -1.0~1.0 或 -100~100）")
            v = v / 100.0
        out[k] = round(max(-1.0, min(1.0, v)), 4)
    return out or None


def generate_eased_keyframes(
    property_name: str,
    start_time_sec: float,
    end_time_sec: float,
    start_value: float,
    end_value: float,
    easing: str = "ease_out_quad",
    steps: int = 12,
) -> list[dict[str, Any]]:
    """按数学缓动曲线采样生成平滑关键帧列表。"""
    fn = EASING_FUNCS.get(easing)
    if not fn:
        raise ValueError(f"未知缓动曲线: {easing}，可选: {', '.join(EASING_FUNCS.keys())}")
    st = float(start_time_sec)
    et = float(end_time_sec)
    if not (math.isfinite(st) and math.isfinite(et)) or st < 0 or et <= st:
        raise ValueError("start_time_sec 需 >= 0 且 end_time_sec 必须大于 start_time_sec")
    sv = float(start_value)
    ev = float(end_value)
    if not (math.isfinite(sv) and math.isfinite(ev)):
        raise ValueError("start_value 与 end_value 必须为有限数值")
    n_steps = max(2, min(int(steps), 60))
    frames: list[dict[str, Any]] = []
    for i in range(n_steps + 1):
        t = i / n_steps
        eased = fn(t)
        val = sv + (ev - sv) * eased
        if property_name == "alpha":
            val = max(0.0, min(1.0, val))
        elif property_name in ("scale_x", "scale_y", "uniform_scale"):
            val = max(0.01, val)
        frames.append(
            {
                "property": property_name,
                "time_offset_sec": round(st + (et - st) * t, 4),
                "value": round(val, 4),
            }
        )
    return frames


TEXT_UNSUPPORTED_KF_PROPS = {"brightness", "contrast", "saturation", "volume"}


def add_eased_keyframes(
    project_id: str,
    node_id: str,
    property_name: str | None = None,
    start_time_sec: float | None = None,
    end_time_sec: float | None = None,
    start_value: float | None = None,
    end_value: float | None = None,
    easing: str | None = None,
    steps: int = 12,
    motion_preset: str | None = None,
    replace_property: bool = True,
) -> dict[str, Any]:
    """为指定视频或文字节点写入数学缓动关键帧（支持内置动效预设或自定义属性/曲线）。"""
    import pyJianYingDraft as draft
    from . import engine

    project = engine.load_project(project_id)
    node = next((n for n in project["nodes"] if n["node_id"] == node_id), None)
    if not node:
        raise KeyError(f"未找到节点: {node_id}")
    if node["track_type"] not in ("video", "text"):
        raise ValueError("缓动关键帧仅支持 video 或 text 节点")

    dur = float(node["duration_sec"])
    if motion_preset:
        mp = MOTION_PRESETS.get(motion_preset)
        if not mp:
            raise ValueError(f"未知动效预设: {motion_preset}，可选: {', '.join(MOTION_PRESETS.keys())}")
        property_name = property_name or mp["property"]
        start_value = mp["start_value"] if start_value is None else start_value
        end_value = mp["end_value"] if end_value is None else end_value
        resolved_easing = mp["easing"] if easing is None else easing
        default_d = mp["default_duration_sec"]
        if start_time_sec is None:
            start_time_sec = max(0.0, dur - default_d) if (motion_preset == "fade_out" and default_d) else 0.0
        if end_time_sec is None:
            end_time_sec = min(dur, start_time_sec + default_d) if default_d else dur
    else:
        if not property_name or start_value is None or end_value is None:
            raise ValueError("未指定 motion_preset 时，必须提供 property_name、start_value 和 end_value")
        resolved_easing = "ease_out_quad" if easing is None else easing
        start_time_sec = 0.0 if start_time_sec is None else float(start_time_sec)
        end_time_sec = dur if end_time_sec is None else float(end_time_sec)

    if not hasattr(draft.KeyframeProperty, str(property_name)):
        valid_props = [e.name for e in draft.KeyframeProperty]
        raise ValueError(f"不支持的关键帧属性: {property_name}，可选: {', '.join(valid_props)}")
    if node["track_type"] == "text" and str(property_name) in TEXT_UNSUPPORTED_KF_PROPS:
        raise ValueError(f"文字节点不支持 {property_name} 关键帧，仅画面节点支持该属性")

    end_time_sec = min(dur, float(end_time_sec))
    generated = generate_eased_keyframes(
        property_name=str(property_name),
        start_time_sec=float(start_time_sec),
        end_time_sec=end_time_sec,
        start_value=float(start_value),
        end_value=float(end_value),
        easing=resolved_easing,
        steps=steps,
    )

    existing = list(node.get("keyframes") or [])
    if replace_property:
        if property_name == "uniform_scale":
            drop_props = {"uniform_scale", "scale_x", "scale_y"}
        elif property_name in ("scale_x", "scale_y"):
            drop_props = {str(property_name), "uniform_scale"}
        else:
            drop_props = {str(property_name)}
        existing = [kf for kf in existing if kf.get("property") not in drop_props]
    existing.extend(generated)
    candidate_node = {**node, "keyframes": existing}
    engine.validate_visual(candidate_node)
    node["keyframes"] = existing
    engine.save_project(project)
    return {
        "node_id": node_id,
        "property": property_name,
        "easing": resolved_easing,
        "motion_preset": motion_preset,
        "generated_count": len(generated),
        "total_keyframes": len(node["keyframes"]),
        "keyframes": generated,
    }
