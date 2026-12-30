"""镜头调色测量、参考镜头匹配预览与刻意色差保护模块（V3.2 第 9 项）。

原则：
1. 逐镜头与切点相邻帧实测亮度、对比度、饱和度、RGB 偏色与高光/暗部裁切比例。
2. 提供参考镜头匹配预览（preview_color_match）：计算 brightness/contrast/saturation 建议值，
   用 FFmpeg eq 生成调色前后对照图并统计前后高光裁切变化，绝不自动套用统一风格。
3. 保护刻意色差（color_intent 字段或 protect_color_intent 阈值）。
4. 如实说明 LUT、色温、色调等高级参数在当前剪映草稿协议与代理中的实际生效范围。
"""

from __future__ import annotations

import colorsys
import math
import subprocess
import uuid
from io import BytesIO
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageStat

from . import engine

COLOR_EFFECTIVE_SCOPE: dict[str, dict[str, Any]] = {
    "brightness": {"native_draft": True, "proxy_preview": True, "notes": "写入剪映 brightness 关键帧，匹配预览支持 FFmpeg eq"},
    "contrast": {"native_draft": True, "proxy_preview": True, "notes": "写入剪映 contrast 关键帧，匹配预览支持 FFmpeg eq"},
    "saturation": {"native_draft": True, "proxy_preview": True, "notes": "写入剪映 saturation 关键帧，匹配预览支持 FFmpeg eq"},
    "color_temperature": {"native_draft": False, "proxy_preview": True, "notes": "pyJianYingDraft 未开放色温原生协议；仅支持匹配预览模拟（FFmpeg colorbalance），终版需在剪映客户端调节面板微调"},
    "tint": {"native_draft": False, "proxy_preview": True, "notes": "pyJianYingDraft 未开放色调原生协议；仅支持预览模拟，终版需在剪映客户端微调"},
    "lut_3d": {"native_draft": False, "proxy_preview": True, "notes": "pyJianYingDraft 未开放自定义 .cube 3D LUT 导入；支持预览期 FFmpeg lut3d 校验，剪映原生草稿需手动导入 LUT 或改用原生滤镜"},
}


def _extract_frame(file_path: str, ts_sec: float, w: int = 320, h: int = 180) -> Image.Image:
    ffmpeg = engine.get_ffmpeg_path()
    if not ffmpeg:
        raise RuntimeError("未找到 ffmpeg")
    proc = subprocess.run(
        [
            ffmpeg, "-nostdin", "-v", "error", "-ss", f"{max(0.0, ts_sec):.4f}", "-i", file_path,
            "-frames:v", "1", "-vf", f"scale={w}:{h}:force_original_aspect_ratio=decrease",
            "-f", "image2pipe", "-vcodec", "png", "-",
        ],
        capture_output=True, timeout=25,
        creationflags=0x08000000 if hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
    )
    if proc.returncode != 0 or not proc.stdout:
        raise RuntimeError(f"抽帧失败: {file_path} @{ts_sec}s")
    return Image.open(BytesIO(proc.stdout)).convert("RGB")


def measure_image_color(im: Image.Image) -> dict[str, Any]:
    """量化单帧亮度、对比度、饱和度、RGB 偏色、冷暖倾向及高光/暗部裁切占比。"""
    rgb = im.convert("RGB")
    pixels = list(rgb.getdata())
    n = max(1, len(pixels))
    lumas: list[float] = []
    sats: list[float] = []
    r_sum = g_sum = b_sum = 0.0
    clip_hi = 0
    clip_lo = 0

    for r, g, b in pixels:
        r_sum += r
        g_sum += g
        b_sum += b
        y = 0.299 * r + 0.587 * g + 0.114 * b
        lumas.append(y)
        if max(r, g, b) >= 250:
            clip_hi += 1
        if min(r, g, b) <= 5:
            clip_lo += 1
        _, s, _ = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
        sats.append(s)

    mean_y = sum(lumas) / n
    std_y = math.sqrt(sum((y - mean_y) ** 2 for y in lumas) / n)
    mean_s = sum(sats) / n
    mr, mg, mb = r_sum / n, g_sum / n, b_sum / n
    avg_c = (mr + mg + mb) / 3.0
    warm_bias = mr - mb  # >0 偏暖，<0 偏冷

    return {
        "luma_mean": round(mean_y, 2),
        "contrast_std": round(std_y, 2),
        "saturation_mean": round(mean_s, 4),
        "rgb_mean": [round(mr, 1), round(mg, 1), round(mb, 1)],
        "rgb_cast": [round(mr - avg_c, 2), round(mg - avg_c, 2), round(mb - avg_c, 2)],
        "warm_cool_bias": round(warm_bias, 2),
        "pct_clipped_highlights": round(clip_hi * 100.0 / n, 3),
        "pct_crushed_shadows": round(clip_lo * 100.0 / n, 3),
    }


def analyze_shot_color(project_id: str, protect_contrast_threshold: float = 38.0) -> dict[str, Any]:
    """逐镜头测量亮度、对比、饱和度与偏色，并分析相邻镜头切点色差（标记刻意色差保护）。"""
    project = engine.load_project(project_id)
    clips = sorted(
        [n for n in project["nodes"] if n["track_type"] == "video" and n["track_name"] == "video_main"],
        key=lambda x: float(x["start_sec"]),
    )
    if not clips:
        raise ValueError("主画面轨没有视频/图片片段")

    def _load_rgb_capped(path: str) -> Image.Image:
        with Image.open(path) as src_im:
            im_c = src_im.convert("RGB")
            if im_c.width > 320 or im_c.height > 180:
                im_c.thumbnail((320, 180), Image.Resampling.BILINEAR)
            return im_c

    shots: list[dict[str, Any]] = []
    for c in clips:
        src_st = float(c.get("source_start_sec", 0.0))
        dur = float(c["duration_sec"]) * float(c.get("speed", 1.0))
        mid_t = 0.0 if c.get("media_type") == "image" else (src_st + dur * 0.5)
        im = _load_rgb_capped(c["file_path"]) if c.get("media_type") == "image" else _extract_frame(c["file_path"], mid_t)
        stats = measure_image_color(im)
        shots.append({
            "node_id": c["node_id"],
            "label": c.get("label"),
            "start_sec": c["start_sec"],
            "duration_sec": c["duration_sec"],
            "color_intent": c.get("color_intent"),
            "existing_color_adjust": c.get("color_adjust"),
            "metrics": stats,
        })

    adjacent_diffs: list[dict[str, Any]] = []
    for i in range(len(shots) - 1):
        a, b = shots[i], shots[i + 1]
        ma, mb = a["metrics"], b["metrics"]
        d_luma = round(mb["luma_mean"] - ma["luma_mean"], 2)
        d_sat = round(mb["saturation_mean"] - ma["saturation_mean"], 4)
        d_warm = round(mb["warm_cool_bias"] - ma["warm_cool_bias"], 2)
        has_intent = bool(a.get("color_intent") or b.get("color_intent"))
        large_shift = abs(d_luma) >= protect_contrast_threshold or abs(d_warm) >= protect_contrast_threshold
        adjacent_diffs.append({
            "from_node_id": a["node_id"],
            "to_node_id": b["node_id"],
            "delta_luma": d_luma,
            "delta_saturation": d_sat,
            "delta_warm_cool": d_warm,
            "protected_intentional_contrast": has_intent,
            "review_note": (
                "已声明刻意色差（color_intent），禁止自动拉平统一风格"
                if has_intent
                else ("跨镜亮度或色温落差较大，请先确认是否为刻意风格反差，再决定是否参考匹配" if large_shift else "相邻镜头色彩过渡平稳")
            ),
        })

    return {
        "project_id": project_id,
        "revision": engine.revision(project),
        "shots": shots,
        "adjacent_diffs": adjacent_diffs,
        "effective_scope": COLOR_EFFECTIVE_SCOPE,
        "auto_style_applied": False,
    }


def preview_color_match(
    project_id: str,
    target_node_id: str,
    reference_node_id: str,
    lut_path: str | None = None,
    temperature_shift: float = 0.0,
    output_dir: str | None = None,
    force_ignore_intent: bool = False,
) -> dict[str, Any]:
    """按参考镜头计算匹配参数并生成调色前后对照图 + 高光裁切变化报告（只预览不擅自套用）。"""
    ffmpeg = engine.get_ffmpeg_path()
    if not ffmpeg:
        raise RuntimeError("未找到 ffmpeg")

    project = engine.load_project(project_id)
    tgt = next((n for n in project["nodes"] if n["node_id"] == target_node_id and n["track_type"] == "video"), None)
    ref = next((n for n in project["nodes"] if n["node_id"] == reference_node_id and n["track_type"] == "video"), None)
    if not tgt or not ref:
        raise KeyError("未找到目标或参考视频节点")

    if tgt.get("color_intent") and not force_ignore_intent:
        return {
            "status": "protected_color_intent",
            "target_node_id": target_node_id,
            "color_intent": tgt.get("color_intent"),
            "message": f"目标镜头已标记刻意色差 '{tgt['color_intent']}'，已停止自动匹配；确需预览请传 force_ignore_intent=True。",
            "auto_applied": False,
        }

    def _mid_t(n):
        return 0.0 if n.get("media_type") == "image" else float(n.get("source_start_sec", 0.0)) + float(n["duration_sec"]) * float(n.get("speed", 1.0)) * 0.5

    def _load_rgb_capped(path: str) -> Image.Image:
        with Image.open(path) as src_im:
            im_c = src_im.convert("RGB")
            if im_c.width > 320 or im_c.height > 180:
                im_c.thumbnail((320, 180), Image.Resampling.BILINEAR)
            return im_c

    ref_im = _load_rgb_capped(ref["file_path"]) if ref.get("media_type") == "image" else _extract_frame(ref["file_path"], _mid_t(ref))
    tgt_im = _load_rgb_capped(tgt["file_path"]) if tgt.get("media_type") == "image" else _extract_frame(tgt["file_path"], _mid_t(tgt))

    ref_m = measure_image_color(ref_im)
    before_m = measure_image_color(tgt_im)

    # 计算保守且受限的 brightness / contrast / saturation 建议值（写入原生 color_adjust 范围 -1..1）
    sug_b = max(-0.45, min(0.45, (ref_m["luma_mean"] - before_m["luma_mean"]) / 255.0))
    c_ratio = (ref_m["contrast_std"] / max(8.0, before_m["contrast_std"])) if before_m["contrast_std"] > 0 else 1.0
    sug_c = max(-0.45, min(0.45, (c_ratio - 1.0) * 0.6))
    s_ratio = (ref_m["saturation_mean"] / max(0.05, before_m["saturation_mean"])) if before_m["saturation_mean"] > 0 else 1.0
    sug_s = max(-0.5, min(0.5, (s_ratio - 1.0) * 0.6))

    suggested_native = {
        "brightness": round(sug_b, 4),
        "contrast": round(sug_c, 4),
        "saturation": round(sug_s, 4),
    }

    # 用 FFmpeg 滤镜生成调色后的预览帧（支持可选 colorbalance 色温预览与 lut3d 验证）
    out_root = Path(output_dir) if output_dir else (engine.BASE_DIR / "previews" / engine._sanitize_name(project_id) / f"color_{uuid.uuid4().hex[:8]}")
    out_root.mkdir(parents=True, exist_ok=True)
    before_png = out_root / "before.png"
    after_png = out_root / "after.png"
    tgt_im.save(before_png)

    vf_parts = [
        f"eq=brightness={sug_b:.4f}:contrast={1.0 + sug_c:.4f}:saturation={1.0 + sug_s:.4f}"
    ]
    temp_applied = False
    if abs(float(temperature_shift)) > 1e-4:
        ts = max(-0.5, min(0.5, float(temperature_shift)))
        vf_parts.append(f"colorbalance=rm={ts:.4f}:bm={-ts:.4f}")
        temp_applied = True
    lut_applied = False
    if lut_path:
        lp = Path(lut_path)
        if not lp.is_file():
            raise FileNotFoundError(f"LUT 文件不存在: {lut_path}")
        lp_esc = str(lp.resolve()).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
        vf_parts.append(f"lut3d=file='{lp_esc}'")
        lut_applied = True

    proc = subprocess.run(
        [ffmpeg, "-y", "-nostdin", "-v", "error", "-i", str(before_png), "-vf", ",".join(vf_parts), str(after_png)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        creationflags=0x08000000 if hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
    )
    if proc.returncode != 0 or not after_png.is_file():
        raise RuntimeError(f"调色预览渲染失败: {proc.stderr[-300:]}")

    after_im = Image.open(after_png).convert("RGB")
    after_m = measure_image_color(after_im)

    # 拼装三联对比图：参考镜头 | 调色前 | 调色后
    w, h = tgt_im.size
    ref_resized = ref_im.resize((w, h), Image.Resampling.BILINEAR)
    comp = Image.new("RGB", (w * 3, h + 28), (24, 24, 28))
    draw = ImageDraw.Draw(comp)
    comp.paste(ref_resized, (0, 0))
    comp.paste(tgt_im, (w, 0))
    comp.paste(after_im, (w * 2, 0))
    draw.text((8, h + 6), f"REF L={ref_m['luma_mean']} HiClip={ref_m['pct_clipped_highlights']}%", fill=(230, 230, 230))
    draw.text((w + 8, h + 6), f"BEFORE L={before_m['luma_mean']} HiClip={before_m['pct_clipped_highlights']}%", fill=(230, 200, 160))
    draw.text((w * 2 + 8, h + 6), f"AFTER L={after_m['luma_mean']} HiClip={after_m['pct_clipped_highlights']}%", fill=(160, 235, 180))
    comp_path = out_root / "color_match_preview.jpg"
    comp.save(comp_path, "JPEG", quality=92)

    clip_delta = round(after_m["pct_clipped_highlights"] - before_m["pct_clipped_highlights"], 3)
    return {
        "status": "preview_only",
        "auto_applied": False,
        "target_node_id": target_node_id,
        "reference_node_id": reference_node_id,
        "suggested_native_color_adjust": suggested_native,
        "reference_metrics": ref_m,
        "before_metrics": before_m,
        "after_metrics": after_m,
        "highlight_clipping_delta_pct": clip_delta,
        "highlight_clipping_warning": clip_delta > 1.0,
        "comparison_image_path": str(comp_path),
        "advanced_params_tested": {
            "temperature_shift_in_preview": temp_applied,
            "lut_3d_in_preview": lut_applied,
            "effective_scope": COLOR_EFFECTIVE_SCOPE,
        },
        "note": "仅生成参考匹配预览，未自动套用；如需应用原生基础调色，请显式调用 update_node 写入 color_adjust。",
    }
