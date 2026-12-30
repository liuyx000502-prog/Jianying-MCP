"""口播视频本地零积分自动精剪模块（去气口/去停顿/去重复 NG 片段，V2.5）。"""

from __future__ import annotations

import difflib
import math
import re
import subprocess
from pathlib import Path
from typing import Any

from . import engine

_PUNCT_RE = re.compile(r"[\s\W_]+", re.UNICODE)


def _normalize_speech_text(text: str) -> str:
    return _PUNCT_RE.sub("", text.strip().lower())


def _is_duplicate_take(earlier_norm: str, later_norm: str, threshold: float) -> tuple[bool, float, str]:
    if not earlier_norm or not later_norm:
        return False, 0.0, ""
    if earlier_norm == later_norm:
        return True, 1.0, "exact_repeat"
    # 前缀重说：前面说到一半卡住，紧接着把完整句子重新说了一遍
    if len(earlier_norm) >= 2 and later_norm.startswith(earlier_norm):
        cover = len(earlier_norm) / max(1, len(later_norm))
        if cover >= 0.4:
            return True, round(cover, 3), "prefix_restart"
    ratio = difflib.SequenceMatcher(None, earlier_norm, later_norm).ratio()
    if ratio >= threshold and len(later_norm) >= len(earlier_norm) * 0.75:
        return True, round(ratio, 3), "similar_retake"
    return False, round(ratio, 3), ""


def _parse_srt_cues(srt_path: str) -> list[dict[str, Any]]:
    p = Path(srt_path)
    if not p.is_file():
        raise FileNotFoundError(f"SRT 文件不存在: {srt_path}")
    raw = p.read_text(encoding="utf-8-sig")
    blocks = re.split(r"\r?\n\r?\n+", raw.strip())
    cues: list[dict[str, Any]] = []
    for block in blocks:
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if len(lines) < 2:
            continue
        t_idx = 1 if "-->" in lines[1] else (0 if "-->" in lines[0] else -1)
        if t_idx < 0:
            continue
        s_str, e_str = lines[t_idx].split("-->", 1)
        st = engine._parse_srt_time(s_str)
        et = engine._parse_srt_time(e_str)
        txt = "\n".join(lines[t_idx + 1 :]).strip()
        if et > st and txt:
            cues.append({"start_sec": st, "end_sec": et, "text": txt})
    cues.sort(key=lambda c: c["start_sec"])
    return cues


def _detect_silence_intervals(
    media_path: str,
    total_dur: float,
    noise_db: float,
    min_silence_sec: float,
) -> list[tuple[float, float]]:
    ffmpeg = engine.get_ffmpeg_path()
    if not ffmpeg:
        raise RuntimeError("未找到 ffmpeg，无法执行口播静音检测")
    cmd = [
        ffmpeg,
        "-nostdin",
        "-v",
        "info",
        "-i",
        media_path,
        "-vn",
        "-af",
        f"silencedetect=noise={noise_db:.1f}dB:d={min_silence_sec:.3f}",
        "-f",
        "null",
        "-",
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        creationflags=0x08000000 if hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
    )
    stderr = proc.stderr or ""
    silences: list[tuple[float, float]] = []
    cur_start: float | None = None
    for line in stderr.splitlines():
        ms = re.search(r"silence_start:\s*([-\d.]+)", line)
        if ms:
            cur_start = float(ms.group(1))
        me = re.search(r"silence_end:\s*([-\d.]+)\s*\|\s*silence_duration:\s*([-\d.]+)", line)
        if me:
            end_s = float(me.group(1))
            dur_s = float(me.group(2))
            st_s = cur_start if cur_start is not None else max(0.0, end_s - dur_s)
            silences.append((max(0.0, st_s), min(total_dur, end_s)))
            cur_start = None
    if cur_start is not None and total_dur - cur_start >= min_silence_sec:
        silences.append((max(0.0, cur_start), total_dur))
    return silences


def analyze_talking_head(
    file_path: str,
    srt_path: str | None = None,
    silence_noise_db: float = -35.0,
    min_silence_sec: float = 0.6,
    pad_sec: float = 0.12,
    detect_duplicate_takes: bool = True,
    similarity_threshold: float = 0.62,
    max_retake_gap_sec: float = 15.0,
) -> dict[str, Any]:
    """分析口播视频：检测长停顿气口与（配合 SRT 时）口误/重复 NG 片段，返回精剪保留方案。"""
    if not math.isfinite(float(silence_noise_db)) or not -100.0 <= float(silence_noise_db) <= 0.0:
        raise ValueError("silence_noise_db 应在 -100 到 0 dB 之间")
    if not math.isfinite(min_silence_sec) or min_silence_sec <= 0:
        raise ValueError("min_silence_sec 必须为正数")
    if not math.isfinite(pad_sec) or pad_sec < 0:
        raise ValueError("pad_sec 不能为负数")
    if not 0.3 <= similarity_threshold <= 1.0:
        raise ValueError("similarity_threshold 应在 0.3 到 1.0 之间")

    meta = engine.inspect_media(file_path)
    if meta["media_type"] not in ("video", "audio") or not meta.get("duration_sec"):
        raise ValueError("仅支持带有效时长的视频或音频文件")
    total_dur = float(meta["duration_sec"])

    keep_segments: list[dict[str, Any]] = []
    removed_segments: list[dict[str, Any]] = []
    kept_cues: list[dict[str, Any]] = []
    mode = "srt_and_heuristics" if srt_path else "audio_silence"

    if srt_path:
        cues = _parse_srt_cues(srt_path)
        if not cues:
            raise ValueError("SRT 中未解析到有效字幕条")
        norms = [_normalize_speech_text(c["text"]) for c in cues]
        drop_reason: dict[int, dict[str, Any]] = {}

        if detect_duplicate_takes:
            for i in range(len(cues)):
                for j in range(i + 1, min(len(cues), i + 3)):
                    if cues[j]["start_sec"] - cues[i]["end_sec"] > max_retake_gap_sec:
                        break
                    is_dup, score, kind = _is_duplicate_take(norms[i], norms[j], similarity_threshold)
                    if is_dup:
                        drop_reason[i] = {
                            "reason": "duplicate_take",
                            "kind": kind,
                            "similarity": score,
                            "superseded_by_index": j,
                            "superseded_by_text": cues[j]["text"],
                        }
                        break

        surviving: list[dict[str, Any]] = []
        for idx, cue in enumerate(cues):
            if idx in drop_reason:
                removed_segments.append(
                    {
                        "source_start_sec": round(cue["start_sec"], 4),
                        "source_end_sec": round(cue["end_sec"], 4),
                        "duration_sec": round(cue["end_sec"] - cue["start_sec"], 4),
                        "text": cue["text"],
                        **drop_reason[idx],
                    }
                )
            else:
                surviving.append(cue)

        # 将相邻间隔 <= min_silence_sec 的保留字幕合并为连续视频剪辑段，避免过度零碎切分
        raw_groups: list[dict[str, Any]] = []
        for cue in surviving:
            st = max(0.0, cue["start_sec"] - pad_sec)
            et = min(total_dur, cue["end_sec"] + pad_sec)
            if raw_groups and cue["start_sec"] - raw_groups[-1]["last_cue_end"] <= min_silence_sec:
                raw_groups[-1]["source_end_sec"] = max(raw_groups[-1]["source_end_sec"], et)
                raw_groups[-1]["last_cue_end"] = cue["end_sec"]
                raw_groups[-1]["cues"].append(cue)
            else:
                if raw_groups:
                    gap_s = raw_groups[-1]["source_end_sec"]
                    if st > gap_s + 0.05:
                        removed_segments.append(
                            {
                                "source_start_sec": round(gap_s, 4),
                                "source_end_sec": round(st, 4),
                                "duration_sec": round(st - gap_s, 4),
                                "reason": "silence",
                            }
                        )
                raw_groups.append(
                    {
                        "source_start_sec": st,
                        "source_end_sec": et,
                        "last_cue_end": cue["end_sec"],
                        "cues": [cue],
                    }
                )

        # 修正相邻段因 pad_sec 产生的微小重叠
        for i in range(1, len(raw_groups)):
            if raw_groups[i]["source_start_sec"] < raw_groups[i - 1]["source_end_sec"]:
                mid = (raw_groups[i - 1]["source_end_sec"] + raw_groups[i]["source_start_sec"]) / 2.0
                raw_groups[i - 1]["source_end_sec"] = mid
                raw_groups[i]["source_start_sec"] = mid

        timeline_cursor = 0.0
        last_sub_end = 0.0
        for g in raw_groups:
            st = round(g["source_start_sec"], 4)
            et = round(g["source_end_sec"], 4)
            dur = round(et - st, 4)
            if dur <= 0.05:
                continue
            keep_segments.append(
                {
                    "source_start_sec": st,
                    "source_end_sec": et,
                    "duration_sec": dur,
                    "timeline_start_sec": round(timeline_cursor, 4),
                    "text": " ".join(c["text"] for c in g["cues"]),
                }
            )
            for c in g["cues"]:
                raw_c_start = timeline_cursor + max(0.0, c["start_sec"] - st)
                c_start = round(max(last_sub_end, raw_c_start), 4)
                c_end = round(timeline_cursor + min(dur, max(0.05, c["end_sec"] - st)), 4)
                if c_end > c_start:
                    kept_cues.append(
                        {
                            "start_sec": c_start,
                            "duration_sec": round(c_end - c_start, 4),
                            "text": c["text"],
                        }
                    )
                    last_sub_end = c_end
            timeline_cursor += dur
    else:
        if not meta.get("has_audio"):
            raise ValueError("未提供 SRT 且素材不含音轨，无法执行静音分析")
        silences = _detect_silence_intervals(meta["path"], total_dur, silence_noise_db, min_silence_sec)
        cursor = 0.0
        raw_keeps: list[list[float]] = []
        for s_start, s_end in silences:
            if s_start > cursor:
                raw_keeps.append([max(0.0, cursor - pad_sec), min(total_dur, s_start + pad_sec)])
            removed_segments.append(
                {
                    "source_start_sec": round(s_start, 4),
                    "source_end_sec": round(s_end, 4),
                    "duration_sec": round(s_end - s_start, 4),
                    "reason": "silence",
                }
            )
            cursor = s_end
        if cursor < total_dur:
            raw_keeps.append([max(0.0, cursor - pad_sec), total_dur])

        # 合并重叠区间
        merged: list[list[float]] = []
        for s, e in raw_keeps:
            if e - s < 0.15:
                continue
            if merged and s <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], e)
            else:
                merged.append([s, e])

        timeline_cursor = 0.0
        for s, e in merged:
            st, et = round(s, 4), round(e, 4)
            dur = round(et - st, 4)
            keep_segments.append(
                {
                    "source_start_sec": st,
                    "source_end_sec": et,
                    "duration_sec": dur,
                    "timeline_start_sec": round(timeline_cursor, 4),
                }
            )
            timeline_cursor += dur

    kept_dur = round(sum(seg["duration_sec"] for seg in keep_segments), 4)
    saved_sec = round(max(0.0, total_dur - kept_dur), 4)
    return {
        "mode": mode,
        "file_path": meta["path"],
        "original_duration_sec": round(total_dur, 4),
        "kept_duration_sec": kept_dur,
        "saved_sec": saved_sec,
        "saved_ratio": round(saved_sec / total_dur, 4) if total_dur > 0 else 0.0,
        "keep_count": len(keep_segments),
        "removed_count": len(removed_segments),
        "keep_segments": keep_segments,
        "removed_segments": removed_segments,
        "cleaned_subtitles": kept_cues,
    }


def apply_talking_head_cut(
    project_id: str,
    file_path: str,
    srt_path: str | None = None,
    track_name: str = "video_main",
    role: str | None = "main",
    start_sec: float = 0.0,
    silence_noise_db: float = -35.0,
    min_silence_sec: float = 0.6,
    pad_sec: float = 0.12,
    detect_duplicate_takes: bool = True,
    similarity_threshold: float = 0.62,
    import_cleaned_subtitles: bool = True,
    subtitle_track_name: str = "text_subtitles",
    subtitle_preset: str | None = "douyin_caption_clean",
    dry_run: bool = False,
) -> dict[str, Any]:
    """将口播精剪方案一键写入工程时间线（无缝拼接保留片段，可选同步写入重定时后的干净字幕）。"""
    if not math.isfinite(float(start_sec)) or float(start_sec) < 0:
        raise ValueError("start_sec 必须为 >= 0 的有限数值")
    plan = analyze_talking_head(
        file_path=file_path,
        srt_path=srt_path,
        silence_noise_db=silence_noise_db,
        min_silence_sec=min_silence_sec,
        pad_sec=pad_sec,
        detect_duplicate_takes=detect_duplicate_takes,
        similarity_threshold=similarity_threshold,
    )
    if dry_run:
        return {"status": "preview", "plan": plan}
    if not plan["keep_segments"]:
        raise ValueError("未检测到可保留的口播片段，请调大 min_silence_sec 或调低 silence_noise_db")

    meta = engine.inspect_media(file_path)
    added_clips: list[str] = []
    added_subtitles: list[str] = []

    with engine.edit_batch(project_id):
        for idx, seg in enumerate(plan["keep_segments"], 1):
            tl_start = round(float(start_sec) + float(seg["timeline_start_sec"]), 4)
            if meta["media_type"] == "audio":
                node = engine.add_audio_clip(
                    project_id=project_id,
                    file_path=meta["path"],
                    start_sec=tl_start,
                    duration_sec=seg["duration_sec"],
                    source_start_sec=seg["source_start_sec"],
                    track_name=track_name if track_name != "video_main" else "audio_voice",
                    role=None if role == "main" else role,
                    label=f"口播片段_{idx:02d}",
                )
            else:
                node = engine.add_video_clip(
                    project_id=project_id,
                    file_path=meta["path"],
                    start_sec=tl_start,
                    duration_sec=seg["duration_sec"],
                    source_start_sec=seg["source_start_sec"],
                    track_name=track_name,
                    role=role,
                    label=f"口播片段_{idx:02d}",
                )
            added_clips.append(node["node_id"])

        if import_cleaned_subtitles and plan["cleaned_subtitles"]:
            for cue in plan["cleaned_subtitles"]:
                tnode = engine.add_text_clip(
                    project_id=project_id,
                    text=cue["text"],
                    start_sec=round(float(start_sec) + float(cue["start_sec"]), 4),
                    duration_sec=cue["duration_sec"],
                    track_name=subtitle_track_name,
                    preset=subtitle_preset,
                )
                added_subtitles.append(tnode["node_id"])

    return {
        "status": "applied",
        "added_clip_ids": added_clips,
        "added_subtitle_ids": added_subtitles,
        "summary": {
            "original_duration_sec": plan["original_duration_sec"],
            "kept_duration_sec": plan["kept_duration_sec"],
            "saved_sec": plan["saved_sec"],
            "saved_ratio": plan["saved_ratio"],
            "keep_count": plan["keep_count"],
            "removed_count": plan["removed_count"],
        },
    }
