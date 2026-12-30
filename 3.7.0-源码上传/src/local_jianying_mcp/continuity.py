"""动作与空间连续性分析与视觉对照取证模块（V3.2 第 5 项）。

原则：
1. 对每个切点提取出点前连续帧与入点后连续帧，拼接为带帧号/时间码标注的对照宫格图。
2. 纯确定性块匹配/质心位移计算画面主体运动方向（左→右 / 右→左 / 上 / 下 / 静止）、画面亮度跳变与色彩跳变，
   识别潜在轴线/运动方向反转。
3. 人物视线、手位、道具状态等高层语义由具备视觉能力的 Agent 结合宫格图判断；低置信度一律标 pending_confirmation。
4. 绝不自动翻转画面（auto_flip_performed=False），绝不杜撰缺失动作。
"""

from __future__ import annotations

import math
import subprocess
import uuid
from io import BytesIO
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageStat

from . import engine, timecode


def _extract_frame_rgb(video_path: str, frame_idx: int, fps_frac, w: int = 320, h: int = 180) -> Image.Image | None:
    ffmpeg = engine.get_ffmpeg_path()
    if not ffmpeg:
        return None
    t_sec = max(0.0, float(frame_idx) / float(fps_frac))
    pre_seek = max(0.0, t_sec - 1.5)
    try:
        if pre_seek <= 0.0:
            proc = subprocess.run(
                [
                    ffmpeg, "-nostdin", "-v", "error",
                    "-i", video_path,
                    "-vf", f"select=eq(n\\,{max(0, int(frame_idx))}),scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black",
                    "-fps_mode", "passthrough", "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "-",
                ],
                capture_output=True,
                timeout=20,
                creationflags=0x08000000 if hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
            )
            if proc.returncode == 0 and proc.stdout:
                return Image.open(BytesIO(proc.stdout)).convert("RGB")
    except subprocess.TimeoutExpired:
        pass
    # fast timestamp seek (or fallback if select fails/times out on high frame)
    try:
        proc2 = subprocess.run(
            [
                ffmpeg, "-nostdin", "-v", "error", "-ss", f"{t_sec:.4f}", "-i", video_path,
                "-frames:v", "1", "-vf", f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black",
                "-f", "image2pipe", "-vcodec", "png", "-",
            ],
            capture_output=True,
            timeout=20,
            creationflags=0x08000000 if hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
        )
        if proc2.returncode == 0 and proc2.stdout:
            return Image.open(BytesIO(proc2.stdout)).convert("RGB")
    except subprocess.TimeoutExpired:
        pass
    return None


def _estimate_motion_vector(frames: list[Image.Image]) -> dict[str, Any]:
    """用下采样灰度帧差分质心与全局块平移互相关估算运动方向（不依赖 OpenCV）。"""
    if len(frames) < 2:
        return {"dx": 0.0, "dy": 0.0, "magnitude": 0.0, "direction": "unknown", "confidence": "low"}

    sw, sh = 64, 36
    grays = [list(im.convert("L").resize((sw, sh), Image.Resampling.BILINEAR).getdata()) for im in frames]

    # 1. 追踪帧间显著运动区域质心偏移（擅长前景人物/物体移动）
    centroids: list[tuple[float, float, float]] = []
    for k in range(len(grays) - 1):
        g0, g1 = grays[k], grays[k + 1]
        sum_w = 0.0
        cx = 0.0
        cy = 0.0
        for y in range(sh):
            row = y * sw
            for x in range(sw):
                diff = abs(g1[row + x] - g0[row + x])
                if diff > 14:
                    sum_w += diff
                    cx += x * diff
                    cy += y * diff
        if sum_w > 120.0:
            centroids.append((cx / sum_w, cy / sum_w, sum_w))

    if len(centroids) >= 2:
        dx = centroids[-1][0] - centroids[0][0]
        dy = centroids[-1][1] - centroids[0][1]
        mag = math.hypot(dx, dy)
        avg_energy = sum(c[2] for c in centroids) / len(centroids)
        if mag < 1.2:
            direction = "static"
            conf = "medium" if avg_energy < 800 else "low"
        elif abs(dx) >= abs(dy) * 1.2:
            direction = "left_to_right" if dx > 0 else "right_to_left"
            conf = "high" if abs(dx) >= 3.0 else "medium"
        elif abs(dy) >= abs(dx) * 1.2:
            direction = "top_to_bottom" if dy > 0 else "bottom_to_top"
            conf = "high" if abs(dy) >= 2.5 else "medium"
        else:
            direction = "diagonal"
            conf = "low"
        return {
            "dx": round(dx, 2),
            "dy": round(dy, 2),
            "magnitude": round(mag, 2),
            "motion_energy": round(avg_energy, 1),
            "direction": direction,
            "confidence": conf,
            "method": "foreground_diff_centroid",
        }

    # 2. 若无明显前景运动，判断是否为静态镜头
    return {"dx": 0.0, "dy": 0.0, "magnitude": 0.0, "motion_energy": 0.0, "direction": "static", "confidence": "low", "method": "static_fallback"}


def _luma_rgb_mean(im: Image.Image) -> tuple[float, tuple[float, float, float]]:
    st = ImageStat.Stat(im)
    r, g, b = st.mean[:3]
    luma = 0.299 * r + 0.587 * g + 0.114 * b
    return round(luma, 2), (round(r, 1), round(g, 1), round(b, 1))


def analyze_cut_continuity(
    project_id: str,
    cut_index: int | None = None,
    frames_each_side: int = 4,
    rendered_video_path: str | None = None,
    output_dir: str | None = None,
) -> dict[str, Any]:
    """生成切点前后连续帧对照图并量化运动方向/亮度跳变，低置信度与视线/手位/道具语义标待视觉确认。"""
    project = engine.load_project(project_id)
    proj_fps = timecode.project_fps_fraction(project)
    n_side = max(2, min(int(frames_each_side), 8))

    main_clips = sorted(
        [n for n in project["nodes"] if n["track_type"] == "video" and n["track_name"] == "video_main"],
        key=lambda x: float(x["start_sec"]),
    )
    if len(main_clips) < 2:
        raise ValueError("主画面轨至少需要 2 个视频片段才能分析切点连续性")

    out_root = Path(output_dir) if output_dir else (engine.BASE_DIR / "previews" / engine._sanitize_name(project_id) / f"continuity_{uuid.uuid4().hex[:8]}")
    out_root.mkdir(parents=True, exist_ok=True)

    # 若未传外部视频，先生成帧精确代理视频以精确抽取切点前后连续帧
    if rendered_video_path:
        vpath = str(Path(rendered_video_path).resolve(strict=True))
    else:
        exp = engine.export_video(project_id, title="_continuity_proxy", directory=str(out_root), resolution="720P")
        vpath = exp["output_path"]

    vmeta = engine.inspect_media(vpath)
    total_f = int(vmeta.get("frame_count") or timecode.sec_to_frame(float(vmeta.get("duration_sec") or 0), proj_fps))

    cuts_to_check = list(range(len(main_clips) - 1))
    if cut_index is not None:
        if not 0 <= int(cut_index) < len(main_clips) - 1:
            raise ValueError(f"cut_index 超出范围（共 {len(main_clips) - 1} 个切点）")
        cuts_to_check = [int(cut_index)]

    results: list[dict[str, Any]] = []
    for ci in cuts_to_check:
        c_out = main_clips[ci]
        c_in = main_clips[ci + 1]
        cut_frame = (
            int(c_in["start_frame"])
            if c_in.get("start_frame") is not None
            else timecode.sec_to_frame(float(c_in["start_sec"]), proj_fps, mode="nearest")
        )
        cut_sec = round(timecode.frame_to_sec(cut_frame, proj_fps), 6)

        out_indices = [max(0, cut_frame - n_side + k) for k in range(n_side)]
        in_indices = [min(max(0, total_f - 1), cut_frame + k) for k in range(n_side)]

        out_imgs: list[tuple[int, Image.Image]] = []
        in_imgs: list[tuple[int, Image.Image]] = []
        for fi in out_indices:
            im = _extract_frame_rgb(vpath, fi, proj_fps)
            if im is not None:
                out_imgs.append((fi, im))
        for fi in in_indices:
            im = _extract_frame_rgb(vpath, fi, proj_fps)
            if im is not None:
                in_imgs.append((fi, im))

        out_motion = _estimate_motion_vector([im for _, im in out_imgs])
        in_motion = _estimate_motion_vector([im for _, im in in_imgs])

        # 检测明显水平/垂直运动方向反转（如左→右 接 右→左）
        opposites = {
            ("left_to_right", "right_to_left"),
            ("right_to_left", "left_to_right"),
            ("top_to_bottom", "bottom_to_top"),
            ("bottom_to_top", "top_to_bottom"),
        }
        reversal = (out_motion["direction"], in_motion["direction"]) in opposites

        luma_jump = None
        rgb_shift = None
        if out_imgs and in_imgs:
            ly1, rgb1 = _luma_rgb_mean(out_imgs[-1][1])
            ly2, rgb2 = _luma_rgb_mean(in_imgs[0][1])
            luma_jump = round(ly2 - ly1, 2)
            rgb_shift = [round(rgb2[k] - rgb1[k], 1) for k in range(3)]

        # 拼接两行对照接触表（上行：出点尾帧；下行：入点首帧）
        cell_w, cell_h, label_h = 320, 180, 26
        cols = max(len(out_imgs), len(in_imgs), 1)
        sheet = Image.new("RGB", (cols * cell_w, 2 * (cell_h + label_h)), (28, 30, 36))
        draw = ImageDraw.Draw(sheet)
        for col, (fi, im) in enumerate(out_imgs):
            x = col * cell_w
            sheet.paste(im, (x, 0))
            draw.text((x + 8, cell_h + 6), f"OUT F{fi} ({timecode.frame_to_smpte(fi, proj_fps)})", fill=(230, 230, 230))
        for col, (fi, im) in enumerate(in_imgs):
            x = col * cell_w
            y = cell_h + label_h
            sheet.paste(im, (x, y))
            draw.text((x + 8, y + cell_h + 6), f"IN  F{fi} ({timecode.frame_to_smpte(fi, proj_fps)})", fill=(160, 230, 180))

        sheet_path = out_root / f"cut_{ci:02d}_F{cut_frame}.jpg"
        sheet.save(sheet_path, "JPEG", quality=90)

        low_conf = out_motion["confidence"] == "low" or in_motion["confidence"] == "low"
        status = (
            "possible_direction_reversal"
            if reversal
            else ("pending_confirmation" if low_conf else "direction_consistent_visual_check_required")
        )

        results.append({
            "cut_index": ci,
            "cut_frame": cut_frame,
            "cut_sec": cut_sec,
            "cut_timecode": timecode.frame_to_smpte(cut_frame, proj_fps),
            "outgoing_node_id": c_out["node_id"],
            "incoming_node_id": c_in["node_id"],
            "outgoing_motion": out_motion,
            "incoming_motion": in_motion,
            "motion_direction_reversal": reversal,
            "luma_jump": luma_jump,
            "rgb_shift": rgb_shift,
            "status": status,
            "evidence_sheet_path": str(sheet_path),
            "visual_semantics_checklist": [
                "核对视线方向是否越轴",
                "核对道具手持位置与状态是否连续",
                "核对人物手位/动作起止是否衔接（不可杜撰缺失动作）",
            ],
            "needs_visual_confirmation": True,
            "auto_flip_performed": False,
        })

    return {
        "project_id": project_id,
        "revision": engine.revision(project),
        "cuts_analyzed": len(results),
        "cuts": results,
        "policy": "仅输出客观连续帧证据与运动向量估算，严禁自动翻转画面或杜撰缺失动作；视线/道具/手位语义需视觉 Agent 复核。",
    }
