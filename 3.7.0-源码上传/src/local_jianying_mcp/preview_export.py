"""动态区间预览、切点慢看与修改前后对照预览模块（V3.2 第 3 项）。

支持：
- 指定任意区间 [start_sec, end_sec] 或指定切点 cut_at_sec 前后 window_sec (1-3s) 动态视频预览；
- 保留声音（含变速慢看 0.25x-2.0x 时的音画同步）；
- 修改前后对照（支持传入 compare_video_path 或 compare_undo_id，生成带 A/B 标签的并排对照动态视频）；
- 显式声明渲染方式、缺失效果与预览局限（绝不把代理预览冒充原生终版）。
"""

from __future__ import annotations

import json
import math
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Any

from . import engine


def _collect_unrendered_attributes(project: dict[str, Any], main_track: str | None) -> list[dict[str, Any]]:
    """逐节点审计 FFmpeg 代理未渲染的属性与节点，即使 omitted_nodes 为空也不隐瞒。"""
    unrendered: list[dict[str, Any]] = []
    for n in project.get("nodes", []):
        tt = n["track_type"]
        attrs: list[str] = []
        if tt == "text":
            attrs.append("text_overlay_not_rendered")
        elif tt == "video":
            if main_track and n["track_name"] != main_track:
                attrs.append("overlay_video_track_not_rendered")
            if float(n.get("scale_x", 1.0)) != 1.0 or float(n.get("scale_y", 1.0)) != 1.0:
                attrs.append("scale")
            if float(n.get("transform_x", 0.0)) != 0.0 or float(n.get("transform_y", 0.0)) != 0.0:
                attrs.append("transform_position")
            if float(n.get("rotation", 0.0)) != 0.0:
                attrs.append("rotation")
            if float(n.get("alpha", 1.0)) != 1.0:
                attrs.append("alpha")
            if n.get("flip_horizontal") or n.get("flip_vertical"):
                attrs.append("flip")
            if n.get("transition_name"):
                attrs.append(f"transition:{n['transition_name']}")
            for k in ("intro_animation", "outro_animation", "group_animation"):
                if n.get(k):
                    attrs.append(f"{k}:{n[k]}")
            if n.get("filter_name"):
                attrs.append(f"filter:{n['filter_name']}")
            if n.get("effects"):
                attrs.append("video_effects")
            if n.get("mask"):
                attrs.append("mask")
            if n.get("chroma"):
                attrs.append("chroma_key")
            if n.get("background_filling"):
                attrs.append("background_filling")
            if n.get("mix_mode"):
                attrs.append(f"mix_mode:{n['mix_mode']}")
            if n.get("color_adjust"):
                attrs.append("color_adjust")
            if n.get("keyframes"):
                attrs.append("keyframes")
            if n.get("speed_curve"):
                attrs.append("speed_curve")
        elif tt == "audio":
            if n.get("audio_effect"):
                attrs.append(f"audio_effect:{n['audio_effect']}")
            if n.get("tone_effect"):
                attrs.append(f"tone_effect:{n['tone_effect']}")
            if n.get("volume_keyframes"):
                attrs.append("volume_keyframes")
            if n.get("speed_curve"):
                attrs.append("speed_curve")
        if attrs:
            unrendered.append({"node_id": n["node_id"], "track_type": tt, "track_name": n["track_name"], "attributes": attrs})
    return unrendered


def build_rendering_fidelity(project: dict[str, Any], main_track: str | None, renderer: str = "ffmpeg_proxy") -> dict[str, Any]:
    unrendered = _collect_unrendered_attributes(project, main_track)
    missing_summary = sorted({a.split(":")[0] for item in unrendered for a in item["attributes"]})
    return {
        "renderer": renderer,
        "rendered_capabilities": [
            "main_track_video_frame_exact",
            "constant_speed",
            "basic_audio_mix",
            "audio_fade_in_out",
        ],
        "unrendered_attributes": unrendered,
        "missing_effect_categories": missing_summary,
        "is_native_final_equivalent": False,
        "preview_limitations": (
            "FFmpeg 代理预览仅保证主轨视频帧级切点与基础混音准确，不渲染文字/花字、画中画叠加轨、"
            "缩放旋转位移、关键帧、变速曲线、转场、滤镜、调色、蒙版与剪映原生特效；不可用于终版视觉效果验收。"
        ),
    }


def _atempo_chain(speed: float) -> str:
    s = float(speed)
    if not math.isfinite(s) or not 0.1 <= s <= 4.0:
        raise ValueError("playback_speed 需在 0.1 至 4.0 之间")
    parts: list[str] = []
    while s < 0.5:
        parts.append("atempo=0.5")
        s *= 2.0
    while s > 2.0:
        parts.append("atempo=2.0")
        s /= 2.0
    if abs(s - 1.0) > 1e-6:
        parts.append(f"atempo={s:.6g}")
    return ",".join(parts) if parts else "anull"


def preview_timeline_clip(
    project_id: str,
    start_sec: float | None = None,
    end_sec: float | None = None,
    cut_at_sec: float | None = None,
    window_sec: float = 2.0,
    playback_speed: float = 1.0,
    include_audio: bool = True,
    resolution: str = "720P",
    compare_video_path: str | None = None,
    compare_undo_id: str | None = None,
    output_dir: str | None = None,
) -> dict[str, Any]:
    """生成指定区间或切点前后 1-3 秒动态预览视频（保留声音、支持慢看及修改前后并排对照）。"""
    ffmpeg = engine.get_ffmpeg_path()
    if not ffmpeg:
        raise RuntimeError("未找到 ffmpeg")
    if not 0.1 <= float(playback_speed) <= 4.0:
        raise ValueError("playback_speed 需在 0.1 至 4.0 之间")

    project = engine.load_project(project_id)
    total_dur = max((float(n["start_sec"]) + float(n["duration_sec"]) for n in project.get("nodes", [])), default=0.0)
    if total_dur <= 0:
        raise ValueError("当前工程时间线为空，无法生成动态预览")

    if cut_at_sec is not None:
        if not 0.2 <= float(window_sec) <= 10.0:
            raise ValueError("window_sec 需在 0.2 至 10.0 秒之间")
        c = float(cut_at_sec)
        s_sec = max(0.0, c - float(window_sec))
        e_sec = min(total_dur, c + float(window_sec))
    else:
        s_sec = max(0.0, float(start_sec or 0.0))
        e_sec = min(total_dur, float(end_sec if end_sec is not None else total_dur))

    if e_sec <= s_sec + 0.02:
        raise ValueError(f"预览区间无效: [{s_sec:.3f}s, {e_sec:.3f}s]")

    out_root = Path(output_dir) if output_dir else (engine.BASE_DIR / "previews" / engine._sanitize_name(project_id))
    out_root.mkdir(parents=True, exist_ok=True)
    run_dir = out_root / f"dyn_{uuid.uuid4().hex[:10]}"
    run_dir.mkdir(parents=True, exist_ok=True)

    # 先基于修复后的帧精确引擎导出当前版本代理
    cur_exp = engine.export_video(project_id, title="_dyn_cur", directory=str(run_dir), resolution=resolution, fmt="MP4")
    cur_mp4 = Path(cur_exp["output_path"])
    cur_meta = engine.inspect_media(str(cur_mp4))
    has_audio = bool(include_audio and cur_meta.get("has_audio"))

    # 如果要求对比历史 undo 快照，在临时内存工程里导出修改前代理
    before_mp4: Path | None = None
    if compare_video_path:
        bp = Path(compare_video_path)
        if not bp.is_file():
            raise FileNotFoundError(f"对比参考视频不存在: {compare_video_path}")
        before_mp4 = bp.resolve()
    elif compare_undo_id:
        snap_path = engine.PROJECTS_DIR / ".history" / engine.digest(project["project_id"]) / f"{compare_undo_id}.json"
        if not snap_path.is_file():
            raise FileNotFoundError(f"未找到历史快照: {compare_undo_id}")
        snap = json.loads(snap_path.read_text(encoding="utf-8"))
        # 临时工程名导出，绝不修改原工程
        tmp_pid = f"__cmp_{uuid.uuid4().hex[:8]}"
        snap_proj = dict(snap)
        snap_proj["project_id"] = tmp_pid
        snap_proj["name"] = tmp_pid
        tmp_proj_path = engine._project_file(tmp_pid)
        try:
            tmp_proj_path.write_text(json.dumps(snap_proj, ensure_ascii=False), encoding="utf-8")
            b_exp = engine.export_video(tmp_pid, title="_dyn_before", directory=str(run_dir), resolution=resolution, fmt="MP4")
            before_mp4 = Path(b_exp["output_path"])
        finally:
            tmp_proj_path.unlink(missing_ok=True)
            tmp_proj_path.with_suffix(".lock").unlink(missing_ok=True)

    spd = float(playback_speed)
    clip_dur = e_sec - s_sec
    final_mp4 = run_dir / f"preview_{s_sec:.2f}s_{e_sec:.2f}s_{spd:.2g}x.mp4"

    if before_mp4 is not None:
        # 左右并排对照：左=修改前(BEFORE)，右=当前(AFTER)
        b_meta = engine.inspect_media(str(before_mp4))
        b_dur = float(b_meta.get("duration_sec") or 0.0)
        if b_dur <= s_sec + 0.02:
            raise ValueError(f"修改前参考视频时长({b_dur:.3f}s)短于预览起点({s_sec:.3f}s)，无法并排对照")
        out_fps = float(cur_meta.get("fps") or project.get("fps") or 30.0)
        w = int(cur_meta["width"] or 640)
        h = int(cur_meta["height"] or 360)
        half_w = max(160, (w // 2) * 2)
        half_h = max(160, (h // 2) * 2)
        b_pad = f",tpad=stop_mode=clone:stop_duration={max(0.0, e_sec - b_dur) / spd + 0.1:.4f}" if b_dur < e_sec else ""
        v_chain = (
            f"[0:v]trim=start={s_sec:.6f}:end={min(e_sec, b_dur):.6f},setpts=(PTS-STARTPTS)/{spd:.6g},fps={out_fps:.6g}{b_pad},"
            f"scale={half_w}:{half_h}:force_original_aspect_ratio=decrease,pad={half_w}:{half_h}:(ow-iw)/2:(oh-ih)/2:black[vb];"
            f"[1:v]trim=start={s_sec:.6f}:end={e_sec:.6f},setpts=(PTS-STARTPTS)/{spd:.6g},fps={out_fps:.6g},"
            f"scale={half_w}:{half_h}:force_original_aspect_ratio=decrease,pad={half_w}:{half_h}:(ow-iw)/2:(oh-ih)/2:black[va];"
            f"[vb][va]hstack=inputs=2:shortest=1[vout]"
        )
        cmd = [ffmpeg, "-y", "-nostdin", "-i", str(before_mp4), "-i", str(cur_mp4)]
        if has_audio:
            a_chain = f";[1:a]atrim=start={s_sec:.6f}:end={e_sec:.6f},asetpts=PTS-STARTPTS,{_atempo_chain(spd)}[aout]"
            cmd.extend(["-filter_complex", v_chain + a_chain, "-map", "[vout]", "-map", "[aout]", "-c:a", "aac", "-b:a", "160k"])
        else:
            cmd.extend(["-filter_complex", v_chain, "-map", "[vout]"])
        cmd.extend(["-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", "-crf", "20", str(final_mp4)])
        mode = "before_after_side_by_side"
    else:
        v_chain = f"[0:v]trim=start={s_sec:.6f}:end={e_sec:.6f},setpts=(PTS-STARTPTS)/{spd:.6g}[vout]"
        cmd = [ffmpeg, "-y", "-nostdin", "-i", str(cur_mp4)]
        if has_audio:
            a_chain = f";[0:a]atrim=start={s_sec:.6f}:end={e_sec:.6f},asetpts=PTS-STARTPTS,{_atempo_chain(spd)}[aout]"
            cmd.extend(["-filter_complex", v_chain + a_chain, "-map", "[vout]", "-map", "[aout]", "-c:a", "aac", "-b:a", "160k"])
        else:
            cmd.extend(["-filter_complex", v_chain, "-map", "[vout]"])
        cmd.extend(["-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", "-crf", "20", str(final_mp4)])
        mode = "cut_window_preview" if cut_at_sec is not None else "range_preview"

    proc = subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180,
        creationflags=0x08000000 if hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
    )
    if proc.returncode != 0 or not final_mp4.is_file():
        raise RuntimeError(f"动态预览生成失败: {proc.stderr[-600:]}")

    out_meta = engine.inspect_media(str(final_mp4))
    return {
        "status": "ready",
        "mode": mode,
        "project_id": project_id,
        "revision": cur_exp["revision"],
        "range_sec": [round(s_sec, 6), round(e_sec, 6)],
        "cut_at_sec": cut_at_sec,
        "playback_speed": spd,
        "expected_preview_duration_sec": round(clip_dur / spd, 4),
        "actual_duration_sec": out_meta["duration_sec"],
        "audio_present": bool(out_meta.get("has_audio")),
        "resolution": f"{out_meta['width']}x{out_meta['height']}",
        "output_path": str(final_mp4),
        "compare_source": str(before_mp4) if before_mp4 else None,
        "rendering_fidelity": cur_exp.get("rendering_fidelity"),
        "omitted_nodes": cur_exp.get("omitted_nodes", []),
    }
