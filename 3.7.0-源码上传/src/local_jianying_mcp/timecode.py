"""帧级有理数时基、VFR 时间戳定位与时间码换算模块（V3.2）。

核心原则：
1. 固定帧率（CFR：24 / 25 / 30 / 60 / 30000/1001 / 24000/1001 等）全程使用 Fraction 有理数时基，
   禁止四位小数截断或毫秒取整引发 ±1 帧漂移。
2. 可变帧率（VFR）通过 ffprobe 读取真实帧数据包 PTS 列表，按实际时间戳定位源帧。
3. 锁定帧（locked_frames=True）禁止静默移动或改写。
"""

from __future__ import annotations

import json
import math
import subprocess
from fractions import Fraction
from pathlib import Path
from typing import Any

# 常见广电/电影标准有理数帧率映射（避免 float 29.97 / 23.976 误差）
STANDARD_FPS_MAP: dict[str, Fraction] = {
    "23.976": Fraction(24000, 1001),
    "23.98": Fraction(24000, 1001),
    "24": Fraction(24, 1),
    "25": Fraction(25, 1),
    "29.97": Fraction(30000, 1001),
    "29.970": Fraction(30000, 1001),
    "30": Fraction(30, 1),
    "48": Fraction(48, 1),
    "50": Fraction(50, 1),
    "59.94": Fraction(60000, 1001),
    "60": Fraction(60, 1),
    "120": Fraction(120, 1),
}

_PACKET_PTS_CACHE: dict[tuple[str, int, int], dict[str, Any]] = {}
_PACKET_PTS_CACHE_MAX = 128


def fps_to_fraction(fps: int | float | str | Fraction) -> Fraction:
    """将整型、浮点、分数字符串或 Fraction 解析为精确有理数帧率。"""
    if isinstance(fps, Fraction):
        if fps <= 0:
            raise ValueError(f"帧率必须为正数: {fps}")
        return fps
    if isinstance(fps, bool):
        raise ValueError("帧率不能为布尔值")
    if isinstance(fps, int):
        if fps <= 0:
            raise ValueError(f"帧率必须为正数: {fps}")
        return Fraction(fps, 1)
    if isinstance(fps, str):
        s = fps.strip()
        if not s:
            raise ValueError("帧率不能为空")
        if s in STANDARD_FPS_MAP:
            return STANDARD_FPS_MAP[s]
        if "/" in s:
            num_s, den_s = s.split("/", 1)
            num, den = int(num_s.strip()), int(den_s.strip())
            if num <= 0 or den <= 0:
                raise ValueError(f"无效有理数帧率: {fps}")
            return Fraction(num, den)
        fps = float(s)
    if isinstance(fps, float):
        if not math.isfinite(fps) or fps <= 0:
            raise ValueError(f"无效帧率: {fps}")
        for ref in (
            Fraction(24000, 1001),
            Fraction(30000, 1001),
            Fraction(60000, 1001),
        ):
            if abs(fps - float(ref)) < 0.005:
                return ref
        if abs(fps - round(fps)) < 1e-4:
            return Fraction(int(round(fps)), 1)
        return Fraction(str(fps)).limit_denominator(10000)
    raise ValueError(f"无法解析帧率: {fps!r}")


def format_fps_rational(fps: int | float | str | Fraction) -> str:
    f = fps_to_fraction(fps)
    return f"{f.numerator}/{f.denominator}"


def project_fps_fraction(project: dict[str, Any]) -> Fraction:
    if project.get("fps_rational"):
        return fps_to_fraction(project["fps_rational"])
    return fps_to_fraction(project.get("fps", 30))


def frame_to_fraction_sec(frame: int, fps: int | float | str | Fraction) -> Fraction:
    return Fraction(int(frame), 1) / fps_to_fraction(fps)


def frame_to_sec(frame: int, fps: int | float | str | Fraction) -> float:
    return float(frame_to_fraction_sec(frame, fps))


def frame_to_us(frame: int, fps: int | float | str | Fraction) -> int:
    """将帧号按有理数时基精确换算为整数微秒（最近取整）。"""
    us_frac = Fraction(int(frame) * 1_000_000, 1) / fps_to_fraction(fps)
    return int(round(us_frac))


def node_interval(node, fps):
    """Half-open timeline interval, evaluated once in the project timebase."""
    start = (frame_to_fraction_sec(node["start_frame"], fps) if node.get("start_frame") is not None
             else Fraction(str(node["start_sec"])))
    length = (frame_to_fraction_sec(node["duration_frames"], fps) if node.get("duration_frames") is not None
              else Fraction(str(node["duration_sec"])))
    if start < 0 or length <= 0:
        raise ValueError("非法时间范围")
    return start, start + length


def target_us(node, fps):
    # Round endpoints, never independent start and length (e.g. adjacent frames at 24 fps).
    left, right = node_interval(node, fps)
    start, end = sec_to_us(left), sec_to_us(right)
    if end <= start:
        raise ValueError("片段时长不足 1 微秒")
    return start, end - start


def sec_to_us(sec: float | Fraction) -> int:
    if isinstance(sec, Fraction):
        return int(round(sec * 1_000_000))
    return int(round(float(sec) * 1_000_000))


def sec_to_frame(
    sec: float | Fraction,
    fps: int | float | str | Fraction,
    mode: str = "nearest",
) -> int:
    """将秒数按有理数帧率换算为从 0 起算的帧号。"""
    f = fps_to_fraction(fps)
    if isinstance(sec, Fraction):
        exact = sec * f
    else:
        val = float(sec)
        if not math.isfinite(val):
            raise ValueError(f"无效秒数: {sec}")
        exact = Fraction(val).limit_denominator(10_000_000) * f
    if mode == "nearest":
        return int(round(exact))
    if mode == "floor":
        return math.floor(exact + Fraction(1, 1_000_000))
    if mode == "ceil":
        return math.ceil(exact - Fraction(1, 1_000_000))
    raise ValueError("mode 仅支持 nearest、floor 或 ceil")


def frame_to_smpte(frame: int, fps: int | float | str | Fraction) -> str:
    """格式化为 HH:MM:SS:FF（NDF 展示用，用于审片时间码定位）。"""
    f = max(0, int(frame))
    nom = max(1, int(round(float(fps_to_fraction(fps)))))
    ff = f % nom
    total_sec = f // nom
    ss = total_sec % 60
    mm = (total_sec // 60) % 60
    hh = total_sec // 3600
    return f"{hh:02d}:{mm:02d}:{ss:02d}:{ff:02d}"


def sec_to_smpte(sec: float, fps: int | float | str | Fraction) -> str:
    return frame_to_smpte(sec_to_frame(max(0.0, float(sec)), fps, mode="nearest"), fps)


def _parse_ratio_str(ratio: str | None) -> Fraction | None:
    if not ratio or "/" not in ratio:
        return None
    try:
        n_s, d_s = ratio.split("/", 1)
        n, d = int(n_s), int(d_s)
        if n > 0 and d > 0:
            return Fraction(n, d)
    except (ValueError, ZeroDivisionError):
        return None
    return None


def probe_video_timing(file_path: str, ffprobe_path: str, include_packet_pts: bool = True) -> dict[str, Any]:
    """用 ffprobe 提取精确帧率有理数、VFR 判定、源时间码及（可选）逐帧 PTS 列表。"""
    p = Path(file_path).resolve(strict=True)
    st = p.stat()
    cache_key = (str(p), st.st_mtime_ns, st.st_size)
    cached = _PACKET_PTS_CACHE.get(cache_key)
    if cached is not None and (not include_packet_pts or cached.get("pts_probed")):
        return dict(cached)

    cmd = [
        ffprobe_path,
        "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=r_frame_rate,avg_frame_rate,time_base,nb_frames,start_time,duration:stream_tags=timecode:format_tags=timecode",
        "-of", "json",
        str(p),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe 探测时基失败: {proc.stderr.strip()}")
    raw = json.loads(proc.stdout or "{}")
    streams = raw.get("streams") or []
    v = streams[0] if streams else {}
    r_frac = _parse_ratio_str(v.get("r_frame_rate"))
    avg_frac = _parse_ratio_str(v.get("avg_frame_rate"))
    fps_frac = avg_frac or r_frac

    is_vfr = False
    if r_frac and avg_frac:
        rel_diff = abs(float(r_frac) - float(avg_frac)) / max(1e-6, float(avg_frac))
        if rel_diff > 0.015:
            is_vfr = True

    tc = None
    for src in (v.get("tags") or {}, (raw.get("format") or {}).get("tags") or {}):
        if isinstance(src, dict) and src.get("timecode"):
            tc = str(src["timecode"]).strip()
            break

    pts_list: list[float] = []
    pts_probed = False
    if include_packet_pts and streams:
        pcmd = [
            ffprobe_path,
            "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "packet=pts_time,dts_time,duration_time",
            "-of", "json",
            str(p),
        ]
        pproc = subprocess.run(pcmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        if pproc.returncode == 0:
            praw = json.loads(pproc.stdout or "{}")
            pkts = praw.get("packets") or []
            raw_pts: list[float] = []
            for pkt in pkts:
                t_val = pkt.get("pts_time")
                if t_val in (None, "N/A"):
                    t_val = pkt.get("dts_time")
                if t_val not in (None, "N/A"):
                    try:
                        raw_pts.append(float(t_val))
                    except ValueError:
                        pass
            raw_pts.sort()
            pts_list = raw_pts
            pts_probed = True
            if len(pts_list) >= 4:
                deltas = [pts_list[i + 1] - pts_list[i] for i in range(len(pts_list) - 1) if pts_list[i + 1] > pts_list[i]]
                if deltas:
                    d_min, d_max = min(deltas), max(deltas)
                    if d_min > 0 and (d_max - d_min) / d_min > 0.08:
                        is_vfr = True

    nb_frames = None
    if v.get("nb_frames") not in (None, "N/A"):
        try:
            nb_frames = int(v["nb_frames"])
        except ValueError:
            nb_frames = None
    if nb_frames is None and pts_list:
        nb_frames = len(pts_list)

    start_pts = 0.0
    if pts_list:
        start_pts = pts_list[0]
    elif v.get("start_time") not in (None, "N/A"):
        try:
            start_pts = float(v["start_time"])
        except ValueError:
            start_pts = 0.0

    # 若是标准 CFR，优先规整为标准有理数
    if not is_vfr and fps_frac is not None:
        fps_frac = fps_to_fraction(float(fps_frac)) if abs(float(fps_frac) - round(float(fps_frac))) < 1e-3 else fps_frac

    result = {
        "path": str(p),
        "r_frame_rate": v.get("r_frame_rate"),
        "avg_frame_rate": v.get("avg_frame_rate"),
        "fps_rational": format_fps_rational(fps_frac) if fps_frac else None,
        "fps": round(float(fps_frac), 6) if fps_frac else None,
        "time_base": v.get("time_base"),
        "is_vfr": is_vfr,
        "frame_count": nb_frames,
        "start_pts_sec": round(start_pts, 6),
        "source_timecode": tc,
        "pts_probed": pts_probed,
        "frame_pts_sec": pts_list,
    }
    if len(_PACKET_PTS_CACHE) >= _PACKET_PTS_CACHE_MAX:
        _PACKET_PTS_CACHE.clear()
    _PACKET_PTS_CACHE[cache_key] = result
    return dict(result)


def resolve_source_frame_pts(file_path: str, source_frame: int, ffprobe_path: str) -> dict[str, Any]:
    """将源素材帧号（0-indexed）解析为精确时间戳；CFR 用有理数，VFR 用真实包 PTS。"""
    if int(source_frame) < 0:
        raise ValueError("source_frame 不能为负数")
    info = probe_video_timing(file_path, ffprobe_path, include_packet_pts=True)
    pts_list = info.get("frame_pts_sec") or []
    idx = int(source_frame)
    if info["is_vfr"] and pts_list:
        if idx >= len(pts_list):
            raise ValueError(f"VFR 素材共 {len(pts_list)} 帧，源帧 {idx} 越界")
        pts = pts_list[idx]
        next_pts = pts_list[idx + 1] if idx + 1 < len(pts_list) else (pts + (pts_list[-1] - pts_list[-2]) if len(pts_list) >= 2 else pts + 1.0 / 30.0)
        return {
            "mode": "vfr_packet_pts",
            "source_frame": idx,
            "pts_sec": pts,
            "pts_us": int(round(pts * 1_000_000)),
            "frame_duration_sec": max(1e-6, next_pts - pts),
            "is_vfr": True,
            "fps_rational": info["fps_rational"],
            "frame_count": len(pts_list),
        }

    fps_frac = fps_to_fraction(info["fps_rational"] or 30)
    if info["frame_count"] and idx >= int(info["frame_count"]):
        raise ValueError(f"素材共 {info['frame_count']} 帧，源帧 {idx} 越界")
    base_pts = float(info.get("start_pts_sec") or 0.0)
    pts_frac = frame_to_fraction_sec(idx, fps_frac)
    pts = base_pts + float(pts_frac)
    return {
        "mode": "cfr_rational",
        "source_frame": idx,
        "pts_sec": pts,
        "pts_exact_rational": f"{pts_frac.numerator}/{pts_frac.denominator}" if base_pts == 0 else None,
        "pts_us": int(round(base_pts * 1_000_000)) + frame_to_us(idx, fps_frac),
        "frame_duration_sec": float(Fraction(1, 1) / fps_frac),
        "is_vfr": False,
        "fps_rational": format_fps_rational(fps_frac),
        "frame_count": info["frame_count"],
    }


def resolve_source_pts_to_frame(file_path: str, pts_sec: float, ffprobe_path: str) -> dict[str, Any]:
    """将源素材时间戳（秒）反查为最精确源帧号（支持 VFR 真实包 PTS 二分查找）。"""
    t = float(pts_sec)
    if not math.isfinite(t) or t < 0:
        raise ValueError("pts_sec 必须为非负有限数值")
    info = probe_video_timing(file_path, ffprobe_path, include_packet_pts=True)
    pts_list = info.get("frame_pts_sec") or []
    if info["is_vfr"] and pts_list:
        import bisect
        pos = bisect.bisect_left(pts_list, t)
        if pos == 0:
            best = 0
        elif pos >= len(pts_list):
            best = len(pts_list) - 1
        else:
            best = pos if abs(pts_list[pos] - t) < abs(pts_list[pos - 1] - t) else pos - 1
        return {
            "mode": "vfr_packet_pts",
            "pts_sec": t,
            "matched_pts_sec": pts_list[best],
            "source_frame": best,
            "delta_sec": round(t - pts_list[best], 6),
            "is_vfr": True,
            "frame_count": len(pts_list),
        }
    fps_frac = fps_to_fraction(info["fps_rational"] or 30)
    base_pts = float(info.get("start_pts_sec") or 0.0)
    f_idx = max(0, sec_to_frame(max(0.0, t - base_pts), fps_frac, mode="nearest"))
    matched = base_pts + frame_to_sec(f_idx, fps_frac)
    return {
        "mode": "cfr_rational",
        "pts_sec": t,
        "matched_pts_sec": matched,
        "source_frame": f_idx,
        "delta_sec": round(t - matched, 6),
        "is_vfr": False,
        "fps_rational": format_fps_rational(fps_frac),
        "frame_count": info["frame_count"],
    }


def convert_timecode(
    fps: int | float | str | None = None,
    project_id: str | None = None,
    file_path: str | None = None,
    timeline_frame: int | None = None,
    source_frame: int | None = None,
    sec: float | None = None,
    speed: float = 1.0,
) -> dict[str, Any]:
    """源帧、时间线帧、秒数、微秒与 SMPTE 时间码明确互转（兼容 CFR 有理数与 VFR 实测 PTS）。"""
    from . import engine

    if speed <= 0 or not math.isfinite(float(speed)):
        raise ValueError("speed 必须为正数")

    tl_fps_frac: Fraction
    if fps is not None:
        tl_fps_frac = fps_to_fraction(fps)
    elif project_id:
        proj = engine.load_project(project_id)
        tl_fps_frac = project_fps_fraction(proj)
    else:
        tl_fps_frac = Fraction(30, 1)

    out: dict[str, Any] = {
        "timeline_fps_rational": format_fps_rational(tl_fps_frac),
        "timeline_fps": round(float(tl_fps_frac), 6),
        "speed": float(speed),
    }

    if timeline_frame is not None:
        tf = int(timeline_frame)
        if tf < 0:
            raise ValueError("timeline_frame 不能为负数")
        sec_frac = frame_to_fraction_sec(tf, tl_fps_frac)
        out["timeline"] = {
            "frame": tf,
            "sec": float(sec_frac),
            "sec_rational": f"{sec_frac.numerator}/{sec_frac.denominator}",
            "us": frame_to_us(tf, tl_fps_frac),
            "smpte": frame_to_smpte(tf, tl_fps_frac),
        }
        sec_for_src = float(sec_frac) * float(speed)
    elif sec is not None:
        s_val = float(sec)
        if not math.isfinite(s_val) or s_val < 0:
            raise ValueError("sec 必须为非负有限数值")
        tf = sec_to_frame(s_val, tl_fps_frac, mode="nearest")
        out["timeline"] = {
            "input_sec": s_val,
            "nearest_frame": tf,
            "floor_frame": sec_to_frame(s_val, tl_fps_frac, mode="floor"),
            "ceil_frame": sec_to_frame(s_val, tl_fps_frac, mode="ceil"),
            "snapped_sec": frame_to_sec(tf, tl_fps_frac),
            "us": sec_to_us(s_val),
            "smpte": frame_to_smpte(tf, tl_fps_frac),
        }
        sec_for_src = s_val * float(speed)
    else:
        sec_for_src = None

    if file_path:
        ffprobe = engine.get_ffprobe_path()
        if not ffprobe:
            raise RuntimeError("未找到 ffprobe")
        if source_frame is not None:
            s_info = resolve_source_frame_pts(file_path, int(source_frame), ffprobe)
            out["source"] = s_info
            if "timeline" not in out:
                tl_sec = s_info["pts_sec"] / float(speed)
                tf = sec_to_frame(tl_sec, tl_fps_frac, mode="nearest")
                out["timeline_equivalent"] = {
                    "sec": tl_sec,
                    "nearest_frame": tf,
                    "us": sec_to_us(tl_sec),
                    "smpte": frame_to_smpte(tf, tl_fps_frac),
                }
        elif sec_for_src is not None:
            out["source"] = resolve_source_pts_to_frame(file_path, sec_for_src, ffprobe)
    elif source_frame is not None:
        sf = int(source_frame)
        if sf < 0:
            raise ValueError("source_frame 不能为负数")
        s_frac = frame_to_fraction_sec(sf, tl_fps_frac)
        out["source"] = {
            "mode": "cfr_rational",
            "source_frame": sf,
            "pts_sec": float(s_frac),
            "pts_exact_rational": f"{s_frac.numerator}/{s_frac.denominator}",
            "pts_us": frame_to_us(sf, tl_fps_frac),
            "is_vfr": False,
            "fps_rational": format_fps_rational(tl_fps_frac),
        }

    return out
