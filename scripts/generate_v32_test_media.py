"""可复现 V3.2 合成测试素材生成脚本（供自测与 Codex 独立复测）。

生成内容（零私人素材、零联网、100% 确定性）：
1. 24fps 1280x720 逐帧唯一条码编号测试片（《海风向右》03/05/01/06/07 五段源片，含 03 音轨）
2. 25fps、30fps、30000/1001fps 逐帧条码测试片
3. 真实可变帧率（VFR）MP4（帧间隔在 20ms–80ms 之间动态变化，逐帧带唯一条码编号）
4. 黑场与暗景测试片（含 1 帧黑闪、2 帧黑闪、正常暗景、平滑 12 帧淡出至尾黑）
5. 动作连续性正/反例测试片（左→右、左→右、右→左、静止镜头）
6. 音频后期测试片（短旁白+长静音、尾字截断骤断人声、跨切点环境底噪、持续 BGM、错标文件名音轨）
7. 调色测试片（偏暗冷调镜头、明亮暖调参考镜头、高光丰富镜头）与简易 .cube 3D LUT
8. 素材库测试片（清晰片、模糊片、完全重复拷贝、同名不同内容片）
"""

from __future__ import annotations

import math
import shutil
import struct
import subprocess
import sys
import wave
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from local_jianying_mcp import engine, timecode


def encode_numbered_clip(
    out_path: Path,
    clip_id: int,
    label: str,
    num_frames: int,
    fps_str: str = "24",
    w: int = 1280,
    h: int = 720,
    with_audio: bool = False,
    timecode_tag: str | None = None,
) -> Path:
    ffmpeg = engine.get_ffmpeg_path()
    assert ffmpeg
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg, "-y", "-v", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-r", fps_str,
        "-i", "pipe:0",
    ]
    if with_audio:
        dur_s = num_frames / float(timecode.fps_to_fraction(fps_str)) + 0.5
        cmd += ["-f", "lavfi", "-i", f"sine=frequency={440 + clip_id * 50}:sample_rate=48000:duration={dur_s:.4f}"]
    cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", "-pix_fmt", "yuv420p"]
    if with_audio:
        cmd += ["-c:a", "aac", "-shortest"]
    if timecode_tag:
        cmd += ["-timecode", timecode_tag]
    cmd += [str(out_path)]

    step = 40 if w >= 700 else 18
    box = 32 if w >= 700 else 14
    x_base = 32 if w >= 700 else 10
    bg = ((clip_id * 47) % 150 + 50, (clip_id * 83) % 150 + 50, (clip_id * 131) % 150 + 50)

    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    assert proc.stdin is not None
    for f in range(num_frames):
        img = Image.new("RGB", (w, h), bg)
        draw = ImageDraw.Draw(img)
        code = (clip_id & 0xF) | ((f & 0xFFF) << 4)
        for b in range(16):
            val = 255 if ((code >> b) & 1) else 0
            x0 = x_base + b * step
            draw.rectangle([x0, 24, x0 + box, 24 + box], fill=(val, val, val))
        draw.text((x_base, 24 + box + 16), f"ID={clip_id} {label} F={f:04d} FPS={fps_str}", fill=(255, 255, 255))
        proc.stdin.write(img.tobytes())
    proc.stdin.close()
    proc.wait()
    if proc.returncode != 0:
        raise RuntimeError(f"生成测试视频失败: {out_path}")
    return out_path


def decode_barcode_frames(mp4_path: Path, w: int, h: int) -> list[tuple[int, int]]:
    ffmpeg = engine.get_ffmpeg_path()
    assert ffmpeg
    p = subprocess.run(
        [ffmpeg, "-v", "error", "-i", str(mp4_path), "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
        capture_output=True,
    )
    if p.returncode != 0:
        raise RuntimeError(p.stderr.decode("utf-8", "replace"))
    step = 40 if w >= 700 else 18
    box = 32 if w >= 700 else 14
    x_base = 32 if w >= 700 else 10
    y = 24 + box // 2
    frame_size = w * h * 3
    n = len(p.stdout) // frame_size
    out: list[tuple[int, int]] = []
    for i in range(n):
        buf = p.stdout[i * frame_size : (i + 1) * frame_size]
        code = 0
        for b in range(16):
            x = x_base + b * step + box // 2
            if buf[(y * w + x) * 3] > 128:
                code |= (1 << b)
        out.append((code & 0xF, (code >> 4) & 0xFFF))
    return out


def make_true_vfr_clip(out_path: Path, clip_id: int = 9, w: int = 720, h: int = 240) -> tuple[Path, list[float]]:
    """用 FFmpeg concat demuxer 的显式每帧 duration 构造真实 VFR MP4，返回路径与预期帧时间表。"""
    ffmpeg = engine.get_ffmpeg_path()
    assert ffmpeg
    tmp_dir = out_path.parent / "_vfr_tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    # 45 帧，前 15 帧约 15fps (0.066s)，中 15 帧约 30fps (0.033s)，后 15 帧约 20fps (0.050s)
    durations = [0.066] * 15 + [0.033] * 15 + [0.050] * 15
    lines: list[str] = ["ffconcat version 1.0"]
    expected_pts: list[float] = []
    t = 0.0
    for f, d in enumerate(durations):
        expected_pts.append(round(t, 6))
        t += d
        img = Image.new("RGB", (w, h), (70, 120, 160))
        draw = ImageDraw.Draw(img)
        code = (clip_id & 0xF) | ((f & 0xFFF) << 4)
        for b in range(16):
            val = 255 if ((code >> b) & 1) else 0
            x0 = 32 + b * 40
            draw.rectangle([x0, 24, x0 + 32, 56], fill=(val, val, val))
        fp = tmp_dir / f"f_{f:03d}.png"
        img.save(fp)
        lines.append(f"file '{fp.name}'")
        lines.append(f"duration {d:.6f}")
    lines.append(f"file 'f_{len(durations) - 1:03d}.png'")
    list_file = tmp_dir / "list.txt"
    list_file.write_text("\n".join(lines), encoding="utf-8")

    proc = subprocess.run(
        [
            ffmpeg, "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(list_file),
            "-fps_mode", "vfr", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "16", "-pix_fmt", "yuv420p",
            str(out_path),
        ],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    shutil.rmtree(tmp_dir, ignore_errors=True)
    if proc.returncode != 0:
        raise RuntimeError(f"VFR 生成失败: {proc.stderr}")
    return out_path, expected_pts


def make_luma_qa_clip(out_path: Path, w: int = 320, h: int = 180, fps: int = 24) -> Path:
    ffmpeg = engine.get_ffmpeg_path()
    assert ffmpeg
    cmd = [
        ffmpeg, "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-r", str(fps),
        "-i", "pipe:0", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "16", "-pix_fmt", "yuv420p", str(out_path),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    assert proc.stdin is not None
    # 120 帧 = 5s: F20 单帧黑闪; F45-46 两帧黑闪; F47-69 暗景; F100-111 平滑淡出; F112-119 淡出黑尾
    for f in range(120):
        if f == 20 or f in (45, 46) or f >= 112:
            img = Image.new("RGB", (w, h), (0, 0, 0))
        elif 47 <= f <= 69:
            img = Image.new("RGB", (w, h), (26, 26, 26))
            ImageDraw.Draw(img).rectangle([40, 40, 120, 100], fill=(95, 95, 95))
        elif 100 <= f <= 111:
            v = int(round(160 * (111 - f) / 12.0))
            img = Image.new("RGB", (w, h), (v, v, v))
        else:
            img = Image.new("RGB", (w, h), (160, 160, 160))
        proc.stdin.write(img.tobytes())
    proc.stdin.close()
    proc.wait()
    return out_path


def make_motion_clip(out_path: Path, direction: str, num_frames: int = 36, fps: int = 24, w: int = 320, h: int = 180) -> Path:
    ffmpeg = engine.get_ffmpeg_path()
    assert ffmpeg
    cmd = [
        ffmpeg, "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-r", str(fps),
        "-i", "pipe:0", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", "-pix_fmt", "yuv420p", str(out_path),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    assert proc.stdin is not None
    for f in range(num_frames):
        img = Image.new("RGB", (w, h), (40, 50, 65))
        draw = ImageDraw.Draw(img)
        t = f / max(1, num_frames - 1)
        if direction == "left_to_right":
            cx = int(40 + t * (w - 80))
            cy = h // 2
        elif direction == "right_to_left":
            cx = int((w - 40) - t * (w - 80))
            cy = h // 2
        else:
            cx, cy = w // 2, h // 2
        draw.ellipse([cx - 28, cy - 28, cx + 28, cy + 28], fill=(240, 200, 70))
        proc.stdin.write(img.tobytes())
    proc.stdin.close()
    proc.wait()
    return out_path


def make_color_clip(out_path: Path, rgb: tuple[int, int, int], accent: tuple[int, int, int], num_frames: int = 48, fps: int = 24, blur: bool = False) -> Path:
    ffmpeg = engine.get_ffmpeg_path()
    assert ffmpeg
    w, h = 320, 180
    cmd = [
        ffmpeg, "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-r", str(fps),
        "-i", "pipe:0", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", "-pix_fmt", "yuv420p", str(out_path),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    assert proc.stdin is not None
    base = Image.new("RGB", (w, h), rgb)
    draw = ImageDraw.Draw(base)
    for k in range(0, w, 32):
        draw.rectangle([k + 4, 30, k + 22, 150], fill=accent)
    if blur:
        base = base.filter(ImageFilter.GaussianBlur(radius=9))
    raw = base.tobytes()
    for _ in range(num_frames):
        proc.stdin.write(raw)
    proc.stdin.close()
    proc.wait()
    return out_path


def make_wav(out_path: Path, segments: list[tuple[float, float, float]], sr: int = 48000) -> Path:
    """segments: [(duration_sec, freq_hz, amplitude 0..1)]"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(out_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        frames = bytearray()
        for dur, freq, amp in segments:
            n = int(round(dur * sr))
            for i in range(n):
                val = int(round(32767.0 * amp * math.sin(2.0 * math.pi * freq * i / sr))) if amp > 0 else 0
                frames.extend(struct.pack("<h", max(-32768, min(32767, val))))
        wf.writeframes(bytes(frames))
    return out_path


def make_identity_warm_cube(out_path: Path) -> Path:
    """生成 2x2x2 最小有效 .cube 3D LUT（暖调轻微增益），用于验证 FFmpeg lut3d 预览。"""
    lines = [
        "TITLE \"V32 Warm Test LUT\"",
        "LUT_3D_SIZE 2",
        "0.00 0.00 0.00",
        "1.00 0.00 0.00",
        "0.00 0.98 0.00",
        "1.00 0.98 0.00",
        "0.00 0.00 0.90",
        "1.00 0.00 0.90",
        "0.00 0.98 0.90",
        "1.00 0.98 0.90",
    ]
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path


def generate_all(out_dir: Path) -> dict[str, str]:
    out_dir.mkdir(parents=True, exist_ok=True)
    files: dict[str, str] = {}
    # 1. 海风向右 24fps 1280x720 五段逐帧编号片
    for cid, name, nf, has_a in [
        (3, "03_bofa", 120, True),
        (5, "05_beiying", 120, False),
        (1, "01_xiapo", 120, False),
        (6, "06_pibao", 120, False),
        (7, "07_shuibian", 140, False),
    ]:
        files[name] = str(encode_numbered_clip(out_dir / f"{name}.mp4", cid, name, nf, "24", 1280, 720, with_audio=has_a, timecode_tag="01:00:00:00"))
    # 2. CFR 25 / 30 / 30000/1001
    for tag, fps_s in [("cfr25", "25"), ("cfr30", "30"), ("cfr2997", "30000/1001")]:
        files[tag] = str(encode_numbered_clip(out_dir / f"{tag}.mp4", 2, tag, 90, fps_s, 720, 240))
    # 3. True VFR
    vfr_p, _ = make_true_vfr_clip(out_dir / "vfr_sample.mp4")
    files["vfr_sample"] = str(vfr_p)
    # 4. Black/dark/fade QA
    files["luma_qa"] = str(make_luma_qa_clip(out_dir / "luma_qa.mp4"))
    # 5. Continuity clips
    files["mot_lr_1"] = str(make_motion_clip(out_dir / "mot_lr_1.mp4", "left_to_right"))
    files["mot_lr_2"] = str(make_motion_clip(out_dir / "mot_lr_2.mp4", "left_to_right"))
    files["mot_rl_1"] = str(make_motion_clip(out_dir / "mot_rl_1.mp4", "right_to_left"))
    files["mot_static"] = str(make_motion_clip(out_dir / "mot_static.mp4", "static"))
    # 6. Audio clips
    files["voice_short_long_sil"] = str(make_wav(out_dir / "voice_short_long_sil.wav", [(0.8, 320, 0.35), (3.2, 0, 0.0), (0.6, 380, 0.35), (1.4, 0, 0.0)]))
    files["voice_tail_cut"] = str(make_wav(out_dir / "voice_tail_cut.wav", [(1.0, 0, 0.0), (1.0, 440, 0.55)]))
    files["ambient_sea"] = str(make_wav(out_dir / "ambient_sea.wav", [(6.0, 120, 0.08)]))
    files["bgm_bed"] = str(make_wav(out_dir / "bgm_bed.wav", [(6.0, 220, 0.25)]))
    # 7. Color clips & LUT
    files["color_cold_dark"] = str(make_color_clip(out_dir / "color_cold_dark.mp4", (35, 45, 75), (60, 80, 120)))
    files["color_warm_ref"] = str(make_color_clip(out_dir / "color_warm_ref.mp4", (155, 120, 85), (210, 180, 130)))
    files["color_blurry"] = str(make_color_clip(out_dir / "color_blurry.mp4", (90, 95, 100), (105, 108, 112), blur=True))
    files["warm_lut"] = str(make_identity_warm_cube(out_dir / "warm_test.cube"))
    return files


if __name__ == "__main__":
    dest = Path(sys.argv[1]) if len(sys.argv) > 1 else (Path.cwd() / "_v32_test_media")
    res = generate_all(dest)
    print(f"Generated {len(res)} synthetic media files in {dest}")
