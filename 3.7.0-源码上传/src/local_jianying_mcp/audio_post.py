"""声音后期精剪模块：真实人声活动闪避、J-cut/L-cut、响度/真峰值与尾字截断核查（V3.2 第 8 项）。

核心能力：
1. 保持对白(dialogue)/旁白(voice)/环境(ambient)/音效(sfx)/音乐(bgm)独立分轨。
2. smart_duck_audio：不是按片段框盲压 BGM，而是对人声轨实测 silencedetect 找出真正发声区间再打平滑闪避关键帧，
   同时检查是否存在“错标轨道”（如人声/对白被放到了 bgm 或普通轨道）。
3. apply_jl_cut：对指定切点施加 J-cut（声音提前进）或 L-cut（声音延后出），严格校验素材边界与淡入淡出，不动画面切点。
4. inspect_audio_mix：核查各轨与成片 EBU R128 响度(LUFS)、真峰值(dBTP)、尾字截断风险（片尾最后 80ms 能量骤断）及跨切点环境声连续性。
"""

from __future__ import annotations

import math
import re
import subprocess
from pathlib import Path
from typing import Any

from . import engine


def _detect_active_speech_intervals(
    file_path: str,
    src_start: float,
    src_dur: float,
    noise_db: float = -38.0,
    min_silence_sec: float = 0.35,
) -> list[tuple[float, float]]:
    """用 FFmpeg silencedetect 找出音频有效片段中真实有声音的活动区间（相对于片段起点 0..src_dur）。"""
    ffmpeg = engine.get_ffmpeg_path()
    if not ffmpeg:
        return [(0.0, src_dur)]
    cmd = [
        ffmpeg, "-nostdin", "-v", "info",
        "-i", file_path,
        "-af", f"atrim=start={max(0.0, src_start):.6f}:duration={max(0.05, src_dur):.6f},asetpts=PTS-STARTPTS,silencedetect=noise={noise_db}dB:d={min_silence_sec}",
        "-f", "null", "-",
    ]
    proc = subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90,
        creationflags=0x08000000 if hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
    )
    stderr = proc.stderr or ""
    silences: list[tuple[float, float]] = []
    cur_s: float | None = None
    for line in stderr.splitlines():
        ms = re.search(r"silence_start:\s*([-\d.]+)", line)
        if ms:
            cur_s = max(0.0, float(ms.group(1)))
        me = re.search(r"silence_end:\s*([-\d.]+)\s*\|\s*silence_duration:\s*([\d.]+)", line)
        if me:
            end_s = min(src_dur, float(me.group(1)))
            dur_s = float(me.group(2))
            st_s = cur_s if cur_s is not None else max(0.0, end_s - dur_s)
            if end_s > st_s:
                silences.append((st_s, end_s))
            cur_s = None
    if cur_s is not None and cur_s < src_dur:
        silences.append((cur_s, src_dur))

    # 反推出有声区间
    active: list[tuple[float, float]] = []
    cursor = 0.0
    for s, e in sorted(silences):
        if s > cursor + 0.02:
            active.append((cursor, s))
        cursor = max(cursor, e)
    if src_dur > cursor + 0.02:
        active.append((cursor, src_dur))
    return active


def smart_duck_audio(
    project_id: str,
    bgm_node_id: str,
    voice_track_names: list[str] | None = None,
    normal_volume: float = 0.65,
    duck_volume: float = 0.18,
    attack_sec: float = 0.18,
    release_sec: float = 0.30,
    silence_noise_db: float = -38.0,
    min_silence_sec: float = 0.35,
    include_audible_video_dialogue: bool = True,
) -> dict[str, Any]:
    """按真实发声区间（VAD/silencedetect）对 BGM 轨打平滑闪避关键帧，避免短旁白配长静音片段被整段压死。"""
    project = engine.load_project(project_id)
    bgm = next((n for n in project["nodes"] if n["node_id"] == bgm_node_id and n["track_type"] == "audio"), None)
    if not bgm:
        raise KeyError(f"未找到音频节点: {bgm_node_id}")

    target_voice_tracks = set(voice_track_names or ["audio_voice", "audio_dialogue"])
    mislabeled_warnings: list[dict[str, Any]] = []

    speech_sources: list[dict[str, Any]] = []
    for n in project["nodes"]:
        if n["node_id"] == bgm_node_id:
            continue
        if n["track_type"] == "audio":
            base_t = n["track_name"].split(" #")[0]
            if base_t in target_voice_tracks or n["track_name"] in target_voice_tracks:
                speech_sources.append(n)
            else:
                # 检测错标轨道：文件名或标签明显像旁白/对白却不在人声轨
                hint = f"{n.get('label', '')} {Path(n.get('file_path', '')).stem}".lower()
                if re.search(r"旁白|配音|对白|解说|voice|dialogue|narration|speech", hint):
                    mislabeled_warnings.append({
                        "node_id": n["node_id"],
                        "current_track": n["track_name"],
                        "warning": "疑似人声/旁白素材放错了轨道，已按提示纳入闪避核查提醒（未擅自改轨）",
                    })
                    speech_sources.append(n)
        elif include_audible_video_dialogue and n["track_type"] == "video" and n.get("media_type") != "image" and float(n.get("volume", 1.0)) > 0:
            meta = engine.inspect_media(n["file_path"])
            if meta.get("has_audio"):
                speech_sources.append(n)

    bgm_start = float(bgm["start_sec"])
    bgm_dur = float(bgm["duration_sec"])
    bgm_end = bgm_start + bgm_dur

    raw_intervals: list[tuple[float, float]] = []
    for src in speech_sources:
        st = float(src["start_sec"])
        dur = float(src["duration_sec"])
        spd = float(src.get("speed", 1.0))
        src_st = float(src.get("source_start_sec", 0.0))
        act = _detect_active_speech_intervals(
            src["file_path"], src_st, dur * spd,
            noise_db=silence_noise_db, min_silence_sec=min_silence_sec,
        )
        for a_s, a_e in act:
            tl_s = max(bgm_start, st + a_s / spd)
            tl_e = min(bgm_end, st + a_e / spd)
            if tl_e > tl_s + 0.02:
                raw_intervals.append((tl_s, tl_e))

    raw_intervals.sort()
    merged: list[list[float]] = []
    merge_gap = float(attack_sec) + float(release_sec)
    for s, e in raw_intervals:
        if merged and s - merged[-1][1] <= merge_gap:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])

    kfs: list[dict[str, float]] = [{"time_offset_sec": 0.0, "volume": float(normal_volume)}]
    for s, e in merged:
        rel_s = round(max(0.0, s - bgm_start), 4)
        rel_e = round(min(bgm_dur, e - bgm_start), 4)
        pre_s = round(max(0.0, rel_s - float(attack_sec)), 4)
        post_e = round(min(bgm_dur, rel_e + float(release_sec)), 4)
        if pre_s > 0.0:
            kfs.append({"time_offset_sec": pre_s, "volume": float(normal_volume)})
        kfs.append({"time_offset_sec": rel_s, "volume": float(duck_volume)})
        kfs.append({"time_offset_sec": rel_e, "volume": float(duck_volume)})
        if post_e < bgm_dur:
            kfs.append({"time_offset_sec": post_e, "volume": float(normal_volume)})
        elif rel_e < bgm_dur and float(release_sec) > 0:
            frac = min(1.0, max(0.0, (bgm_dur - rel_e) / float(release_sec)))
            end_v = float(duck_volume) + (float(normal_volume) - float(duck_volume)) * frac
            kfs.append({"time_offset_sec": round(bgm_dur, 4), "volume": round(end_v, 4)})

    dedup: dict[float, float] = {}
    for item in sorted(kfs, key=lambda x: x["time_offset_sec"]):
        dedup[item["time_offset_sec"]] = item["volume"]

    bgm["volume_keyframes"] = [{"time_offset_sec": t, "volume": v} for t, v in sorted(dedup.items())]
    engine.save_project(project)

    return {
        "bgm_node_id": bgm_node_id,
        "revision": engine.revision(project),
        "speech_sources_analyzed": [s["node_id"] for s in speech_sources],
        "active_speech_intervals_sec": [[round(s, 3), round(e, 3)] for s, e in merged],
        "mislabeled_track_warnings": mislabeled_warnings,
        "keyframes_count": len(bgm["volume_keyframes"]),
        "volume_keyframes": bgm["volume_keyframes"],
    }


def apply_jl_cut(
    project_id: str,
    audio_node_id: str,
    cut_type: str,
    lead_or_trail_sec: float,
    fade_sec: float = 0.08,
) -> dict[str, Any]:
    """对音频片段应用 J-cut（声音提前进）或 L-cut（声音延后出），校验素材可用余量且不动画面轨。"""
    if cut_type not in ("j_cut", "l_cut"):
        raise ValueError("cut_type 仅支持 j_cut 或 l_cut")
    delta = float(lead_or_trail_sec)
    if not math.isfinite(delta) or delta <= 0:
        raise ValueError("lead_or_trail_sec 必须为正数")

    project = engine.load_project(project_id)
    node = next((n for n in project["nodes"] if n["node_id"] == audio_node_id and n["track_type"] == "audio"), None)
    if not node:
        raise KeyError(f"未找到音频节点: {audio_node_id}")
    if node.get("locked_frames"):
        raise ValueError(f"节点 {audio_node_id} 已锁定帧，禁止修改")

    meta = engine.inspect_media(node["file_path"])
    total_src = float(meta.get("duration_sec") or 0.0)
    st = float(node["start_sec"])
    dur = float(node["duration_sec"])
    src_st = float(node.get("source_start_sec", 0.0))
    spd = float(node.get("speed", 1.0))

    if cut_type == "j_cut":
        # 音频起点前移 delta（同时源入点前移 delta*spd），结尾时间点不变
        max_lead_tl = st
        max_lead_src = src_st / spd
        actual = min(delta, max_lead_tl, max_lead_src)
        if actual <= 0.005:
            raise ValueError(f"无法应用 J-cut：时间线起点({st:.3f}s)或源入点({src_st:.3f}s)无前移余量")
        node["start_sec"] = round(st - actual, 9)
        node["source_start_sec"] = round(src_st - actual * spd, 9)
        node["duration_sec"] = round(dur + actual, 9)
        node["fade_in_sec"] = max(float(node.get("fade_in_sec", 0.0)), float(fade_sec))
        if node.get("volume_keyframes"):
            for vkf in node["volume_keyframes"]:
                vkf["time_offset_sec"] = round(float(vkf["time_offset_sec"]) + actual, 6)
        node.pop("start_frame", None)
        node.pop("duration_frames", None)
        node.pop("source_start_frame", None)
        node.pop("source_start_us", None)
    else:
        # L-cut：音频结尾向后延长 delta（起点不变）
        cur_src_end = src_st + dur * spd
        max_trail = max(0.0, (total_src - cur_src_end) / spd) if total_src > 0 else delta
        actual = min(delta, max_trail)
        if actual <= 0.005:
            raise ValueError(f"无法应用 L-cut：源素材尾部余量不足（当前已用至 {cur_src_end:.3f}s / {total_src:.3f}s）")
        node["duration_sec"] = round(dur + actual, 9)
        node["fade_out_sec"] = max(float(node.get("fade_out_sec", 0.0)), float(fade_sec))
        node.pop("duration_frames", None)

    engine.save_project(project)
    return {
        "audio_node_id": audio_node_id,
        "cut_type": cut_type,
        "requested_sec": delta,
        "applied_sec": round(actual, 4),
        "new_start_sec": node["start_sec"],
        "new_duration_sec": node["duration_sec"],
        "new_source_start_sec": node.get("source_start_sec", 0.0),
        "fade_in_sec": node.get("fade_in_sec", 0.0),
        "fade_out_sec": node.get("fade_out_sec", 0.0),
        "revision": engine.revision(project),
    }


def _tail_rms_db(file_path: str, src_start: float, src_dur: float, tail_window_sec: float = 0.08) -> float | None:
    """测量片段最后 tail_window_sec 秒内的平均电平（用于检测尾字截断风险）。"""
    ffmpeg = engine.get_ffmpeg_path()
    if not ffmpeg or src_dur <= 0.04:
        return None
    win = min(float(tail_window_sec), src_dur)
    t0 = max(0.0, src_start + src_dur - win)
    try:
        proc = subprocess.run(
            [
                ffmpeg, "-nostdin", "-v", "info", "-ss", f"{t0:.6f}", "-t", f"{win:.6f}", "-i", file_path,
                "-vn", "-af", "volumedetect",
                "-f", "null", "-",
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
            creationflags=0x08000000 if hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
        )
    except subprocess.TimeoutExpired:
        return None
    m = re.search(r"mean_volume:\s*([-\d.]+)\s*dB", proc.stderr or "")
    return float(m.group(1)) if m else None


def inspect_audio_mix(
    project_id: str,
    rendered_file_path: str | None = None,
    target_lufs: float = -14.0,
    max_true_peak_dbtp: float = -1.0,
) -> dict[str, Any]:
    """声音后期全面核查：独立分轨角色、响度/真峰值、尾字截断风险、错标轨道及跨切点环境声连续性。"""
    project = engine.load_project(project_id)
    audio_nodes = [n for n in project["nodes"] if n["track_type"] == "audio"]
    video_clips = sorted(
        [n for n in project["nodes"] if n["track_type"] == "video" and n["track_name"] == "video_main"],
        key=lambda x: float(x["start_sec"]),
    )

    tracks_used = sorted({n["track_name"] for n in audio_nodes})
    issues: list[dict[str, Any]] = []
    node_audits: list[dict[str, Any]] = []

    for n in audio_nodes:
        nid = n["node_id"]
        fp = n["file_path"]
        base_track = n["track_name"].split(" #")[0]
        src_st = float(n.get("source_start_sec", 0.0))
        dur = float(n["duration_sec"])
        spd = float(n.get("speed", 1.0))
        fo = float(n.get("fade_out_sec", 0.0))

        # 错标轨道检查
        hint = f"{n.get('label', '')} {Path(fp).stem}".lower()
        if base_track == "audio_bgm" and re.search(r"旁白|配音|对白|voice|dialogue|narration", hint):
            issues.append({
                "type": "mislabeled_track",
                "severity": "warning",
                "node_id": nid,
                "track_name": n["track_name"],
                "message": "背景音乐轨上出现疑似人声/旁白素材，请核对轨道角色",
            })
        elif base_track in ("audio_voice", "audio_dialogue") and re.search(r"bgm|music|配乐|背景音乐", hint):
            issues.append({
                "type": "mislabeled_track",
                "severity": "warning",
                "node_id": nid,
                "track_name": n["track_name"],
                "message": "人声/对白轨上出现疑似背景音乐素材，请核对轨道角色",
            })

        # 尾字截断风险检查（仅对人声/对白/普通音轨检查最后 80ms 能量；跳过长 BGM/环境声）
        tail_db = _tail_rms_db(fp, src_st, dur * spd, tail_window_sec=0.08) if base_track in ("audio_voice", "audio_dialogue", "audio_main") else None
        trunc_risk = False
        if tail_db is not None and tail_db > -28.0 and fo < 0.03:
            trunc_risk = True
            issues.append({
                "type": "possible_tail_word_truncation",
                "severity": "warning",
                "node_id": nid,
                "track_name": n["track_name"],
                "end_sec": round(float(n["start_sec"]) + dur, 4),
                "tail_80ms_rms_db": tail_db,
                "fade_out_sec": fo,
                "suggestion": f"片段末尾 80ms 平均电平高达 {tail_db:.1f} dBFS 且无淡出，疑似截断片尾最后一个字；建议延长尾端或补 0.05-0.1s 淡出。",
            })

        node_audits.append({
            "node_id": nid,
            "track_name": n["track_name"],
            "start_sec": n["start_sec"],
            "duration_sec": dur,
            "fade_in_sec": n.get("fade_in_sec", 0.0),
            "fade_out_sec": fo,
            "tail_80ms_rms_db": tail_db,
            "tail_truncation_risk": trunc_risk,
        })

    # 跨切点环境声连续性检查
    ambient_nodes = [n for n in audio_nodes if n["track_name"].split(" #")[0] == "audio_ambient"]
    cut_points = [float(c["start_sec"]) for c in video_clips[1:]]
    ambient_cross_cuts: list[dict[str, Any]] = []
    for cp in cut_points:
        bridging = [
            a["node_id"] for a in ambient_nodes
            if float(a["start_sec"]) < cp - 0.05 and float(a["start_sec"]) + float(a["duration_sec"]) > cp + 0.05
        ]
        ambient_cross_cuts.append({"cut_sec": round(cp, 4), "bridging_ambient_nodes": bridging, "continuous": bool(bridging)})

    # 实测成片或代理导出的响度 & 真峰值
    mix_stats = None
    target_path = rendered_file_path
    if target_path and Path(target_path).is_file():
        q = engine.analyze_clip_quality(target_path, check_black=False, check_silence=False)
        lufs = q.get("integrated_lufs")
        tp = q.get("true_peak_dbtp")
        mix_stats = {
            "file_path": str(Path(target_path).resolve()),
            "integrated_lufs": lufs,
            "loudness_range_lu": q.get("loudness_range_lu"),
            "true_peak_dbtp": tp,
            "mean_volume_db": q.get("mean_volume_db"),
            "max_volume_db": q.get("max_volume_db"),
            "gain_to_target_db": round(float(target_lufs) - float(lufs), 2) if lufs is not None else None,
        }
        if tp is not None and float(tp) > float(max_true_peak_dbtp):
            issues.append({
                "type": "true_peak_exceeded",
                "severity": "critical",
                "true_peak_dbtp": tp,
                "limit_dbtp": max_true_peak_dbtp,
                "suggestion": f"真峰值 {tp} dBTP 超过上限 {max_true_peak_dbtp} dBTP，存在削波失真风险，建议下调总轨或加限幅。",
            })

    return {
        "project_id": project_id,
        "revision": engine.revision(project),
        "audio_tracks": tracks_used,
        "node_audits": node_audits,
        "ambient_cross_cuts": ambient_cross_cuts,
        "mix_loudness": mix_stats,
        "issues": issues,
        "issue_count": len(issues),
        "note": "自动检测结果需结合实际人耳试听复核最终听感与对白清晰度。",
    }
