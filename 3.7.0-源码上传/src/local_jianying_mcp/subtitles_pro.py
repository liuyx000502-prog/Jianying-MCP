"""中文智能断句、逐词时序、局部原生样式与画面对比度/出界核验模块（V3.2 第 7 项）。

能力：
1. 中文断句：按横竖屏自适应行宽，尊重标点，避免孤字，不劈开英文单词与连续数字（如 "iPhone 16 Pro"、"30000/1001"）。
2. 逐字/逐词时序校验与按词拆分/高亮生成（word_timings）。
3. 局部字色/字号/加粗（style_ranges）以原生可编辑文本样式写入剪映 draft_content.json（绝不转 PNG）。
4. 阅读速度检查（中文字/秒、过短闪现）+ 区分「静态坐标估算」与「实际画面像素对比度/遮挡采样」。
"""

from __future__ import annotations

import math
import re
import subprocess
from io import BytesIO
from pathlib import Path
from typing import Any

from PIL import Image, ImageStat

from . import engine, qa28

# 将文本拆为不可劈开的词元：英文/数字连续块、中文单字、标点、空白
_TOKEN_RE = re.compile(r"[A-Za-z0-9]+(?:[./:_+-][A-Za-z0-9]+)*|[\u4e00-\u9fff]|[^\sA-Za-z0-9\u4e00-\u9fff]|\s+")
_TRAILING_PUNCT = set("，。！？；：、,.!?;:）》】」』”’%℃")
_LEADING_PUNCT = set("（《【「『“‘")


def _visual_width(tok: str) -> float:
    w = 0.0
    for ch in tok:
        if ord(ch) < 128:
            w += 0.56
        else:
            w += 1.0
    return w


def wrap_chinese_subtitle(
    text: str,
    orientation: str = "portrait",
    max_units_per_line: float | None = None,
    max_lines: int = 2,
) -> dict[str, Any]:
    """中文+英数混排智能断句，避免劈开英文数字与尾部孤字。"""
    clean = re.sub(r"\s+", " ", (text or "").strip())
    if not clean:
        return {"wrapped_text": "", "lines": [], "line_widths": [], "overflow_lines": False}

    limit = float(max_units_per_line) if max_units_per_line else (12.5 if orientation == "portrait" else 20.0)
    tokens = [t for t in _TOKEN_RE.findall(clean) if t]

    lines: list[str] = []
    cur = ""
    cur_w = 0.0

    for idx, tok in enumerate(tokens):
        tw = _visual_width(tok)
        if not cur and tok.isspace():
            continue
        if cur_w + tw <= limit or not cur:
            cur += tok
            cur_w += tw
            continue
        # 避免把尾标点挤到下一行开头
        if tok in _TRAILING_PUNCT and cur_w + tw <= limit + 1.2:
            cur += tok
            cur_w += tw
            continue
        # 若当前行末尾是开括号，把开括号带到下一行
        if cur and cur[-1] in _LEADING_PUNCT and len(cur) > 1:
            carry = cur[-1]
            cur = cur[:-1].rstrip()
            lines.append(cur)
            cur = carry + tok.lstrip()
            cur_w = _visual_width(cur)
        else:
            lines.append(cur.rstrip())
            cur = tok.lstrip()
            cur_w = _visual_width(cur)

    if cur.strip():
        lines.append(cur.strip())

    # 平衡 2 行长度，避免第二行出现 1-2 个字的孤字尾巴
    if len(lines) == 2 and _visual_width(lines[1]) <= 2.2 and _visual_width(lines[0]) >= 5.0:
        all_tokens = [t for t in _TOKEN_RE.findall(clean) if t]
        total_w = sum(_visual_width(t) for t in all_tokens)
        target = total_w / 2.0
        acc = 0.0
        best_split = None
        best_score = 1e9
        for i in range(1, len(all_tokens)):
            acc += _visual_width(all_tokens[i - 1])
            if all_tokens[i] in _TRAILING_PUNCT or all_tokens[i - 1] in _LEADING_PUNCT:
                continue
            # 优先在标点后断开
            punct_bonus = -1.8 if all_tokens[i - 1] in _TRAILING_PUNCT else 0.0
            score = abs(acc - target) + punct_bonus
            if score < best_score:
                best_score = score
                best_split = i
        if best_split is not None:
            l1 = "".join(all_tokens[:best_split]).strip()
            l2 = "".join(all_tokens[best_split:]).strip()
            if l1 and l2 and _visual_width(l1) <= limit + 0.8 and _visual_width(l2) <= limit + 0.8:
                lines = [l1, l2]

    widths = [round(_visual_width(ln), 2) for ln in lines]
    return {
        "wrapped_text": "\n".join(lines),
        "lines": lines,
        "line_count": len(lines),
        "line_widths": widths,
        "max_units_per_line": limit,
        "overflow_lines": len(lines) > int(max_lines),
    }


def _build_word_timings_evenly(text: str, start_sec: float, duration_sec: float) -> list[dict[str, Any]]:
    raw_tokens = _TOKEN_RE.findall(text)
    if not raw_tokens:
        return []
    # 保留完整字符覆盖：标点与空白/换行优先归并到前词（首部则归并到后词），确保 "".join == text 兼容 caption_animation
    grouped: list[str] = []
    leading_buf = ""
    for tok in raw_tokens:
        is_sep = (not tok.strip()) or tok in _TRAILING_PUNCT or tok in _LEADING_PUNCT
        if is_sep:
            if grouped:
                grouped[-1] += tok
            else:
                leading_buf += tok
        else:
            grouped.append(leading_buf + tok)
            leading_buf = ""
    if leading_buf:
        if grouped:
            grouped[-1] += leading_buf
        else:
            grouped.append(leading_buf)
    weights = [max(0.5, _visual_width(t)) for t in grouped]
    total_w = sum(weights)
    cursor = float(start_sec)
    end_limit = float(start_sec) + float(duration_sec)
    out: list[dict[str, Any]] = []
    for i, (tok, w) in enumerate(zip(grouped, weights)):
        seg_d = float(duration_sec) * (w / total_w)
        seg_end = end_limit if i == len(grouped) - 1 else (cursor + seg_d)
        out.append({
            "text": tok,
            "start_sec": round(cursor, 4),
            "end_sec": round(seg_end, 4),
        })
        cursor = seg_end
    return out


def format_chinese_subtitles(
    project_id: str,
    track_name: str | None = None,
    max_units_per_line: float | None = None,
    generate_word_timings: bool = False,
    highlight_keywords: list[dict[str, Any]] | None = None,
    commit: bool = False,
) -> dict[str, Any]:
    """对工程文字/字幕轨执行中文智能断句、可选逐词时序生成与关键词局部原生样式（style_ranges）标注。"""
    project = engine.load_project(project_id)
    orientation = "portrait" if int(project["height"]) > int(project["width"]) else "landscape"
    rev = engine.revision(project)

    changes: list[dict[str, Any]] = []
    for n in project["nodes"]:
        if n["track_type"] != "text":
            continue
        if track_name and n["track_name"] != track_name:
            continue
        orig_text = str(n.get("text") or "")
        wrapped = wrap_chinese_subtitle(orig_text, orientation=orientation, max_units_per_line=max_units_per_line)
        new_text = wrapped["wrapped_text"]

        new_ranges = list(n.get("style_ranges") or [])
        if highlight_keywords is not None:
            new_ranges = []
            # 去掉换行后的映射表，支持关键词被断句 \n 劈开时拆分为连续多段 range
            clean_chars: list[str] = []
            idx_map: list[int] = []
            for ci, ch in enumerate(new_text):
                if ch != "\n":
                    clean_chars.append(ch)
                    idx_map.append(ci)
            clean_text = "".join(clean_chars)
            for kw_cfg in highlight_keywords:
                kw = str(kw_cfg.get("keyword") or "")
                if not kw:
                    continue
                pos = 0
                while True:
                    idx = clean_text.find(kw, pos)
                    if idx < 0:
                        break
                    orig_indices = idx_map[idx : idx + len(kw)]
                    # 按连续区间切分（遇到 \n 断开为两个不跨换行的 range）
                    seg_start = orig_indices[0]
                    seg_prev = orig_indices[0]
                    spans: list[tuple[int, int]] = []
                    for oi in orig_indices[1:]:
                        if oi == seg_prev + 1:
                            seg_prev = oi
                        else:
                            spans.append((seg_start, seg_prev + 1))
                            seg_start = oi
                            seg_prev = oi
                    spans.append((seg_start, seg_prev + 1))
                    for sa, sb in spans:
                        sr: dict[str, Any] = {"start": sa, "end": sb}
                        for f in ("color_hex", "font_size", "bold", "italic", "underline"):
                            if kw_cfg.get(f) is not None:
                                sr[f] = kw_cfg[f]
                        new_ranges.append(sr)
                    pos = idx + len(kw)
        elif new_text != orig_text and new_ranges:
            # 文本因断句变化但未传 highlight_keywords，按非空白/非换行字符偏移重映射旧 style_ranges
            old_pos_to_clean: dict[int, int] = {}
            ci_old = 0
            for idx_o, ch_o in enumerate(orig_text):
                old_pos_to_clean[idx_o] = ci_old
                if ch_o not in ("\n", "\r"):
                    ci_old += 1
            old_pos_to_clean[len(orig_text)] = ci_old
            clean_to_new: list[int] = []
            for idx_n, ch_n in enumerate(new_text):
                if ch_n not in ("\n", "\r"):
                    clean_to_new.append(idx_n)
            remapped: list[dict[str, Any]] = []
            for sr in new_ranges:
                ca = old_pos_to_clean.get(max(0, min(len(orig_text), int(sr.get("start", 0)))), 0)
                cb = old_pos_to_clean.get(max(0, min(len(orig_text), int(sr.get("end", 0)))), 0)
                if cb > ca and ca < len(clean_to_new):
                    na = clean_to_new[ca]
                    nb = clean_to_new[min(cb - 1, len(clean_to_new) - 1)] + 1
                    remapped.append({**sr, "start": na, "end": nb})
            new_ranges = remapped

        new_wt = _build_word_timings_evenly(new_text, float(n["start_sec"]), float(n["duration_sec"])) if generate_word_timings else n.get("word_timings")

        if new_text != orig_text or new_ranges != (n.get("style_ranges") or []) or (generate_word_timings and new_wt):
            changes.append({
                "node_id": n["node_id"],
                "before_text": orig_text,
                "after_text": new_text,
                "line_count": wrapped["line_count"],
                "overflow_lines": wrapped["overflow_lines"],
                "style_ranges_count": len(new_ranges),
                "word_timings_count": len(new_wt) if new_wt else 0,
            })
            if commit:
                n["text"] = new_text
                if highlight_keywords is not None or new_ranges != (n.get("style_ranges") or []):
                    n["style_ranges"] = new_ranges if new_ranges else None
                if new_wt is not None:
                    n["word_timings"] = new_wt

    if commit and changes:
        engine.save_project(project)

    return {
        "project_id": project_id,
        "orientation": orientation,
        "status": "committed" if commit else "preview",
        "before_revision": rev,
        "after_revision": engine.revision(project),
        "updated_count": len(changes),
        "changes": changes,
        "native_editability": "保留原生可编辑文本与草稿 styles 分段局部样式，绝不转为图片。",
    }


def _sample_region_contrast(video_path: str, ts_sec: float, tx: float, ty: float, hw: float, hh: float, text_hex: str) -> dict[str, Any] | None:
    ffmpeg = engine.get_ffmpeg_path()
    if not ffmpeg:
        return None
    proc = subprocess.run(
        [
            ffmpeg, "-nostdin", "-v", "error", "-ss", f"{max(0.0, ts_sec):.4f}", "-i", video_path,
            "-frames:v", "1", "-vf", "scale=320:-2", "-f", "image2pipe", "-vcodec", "png", "-",
        ],
        capture_output=True,
        timeout=20,
        creationflags=0x08000000 if hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
    )
    if proc.returncode != 0 or not proc.stdout:
        return None
    im = Image.open(BytesIO(proc.stdout)).convert("RGB")
    w, h = im.size
    # 剪映归一化坐标 x∈[-1,1] 左到右, y∈[-1,1] 下到上
    cx = int(round((tx + 1.0) * 0.5 * w))
    cy = int(round((1.0 - (ty + 1.0) * 0.5) * h))
    rw = max(8, int(round(hw * w)))
    rh = max(8, int(round(hh * h)))
    box = (max(0, cx - rw), max(0, cy - rh), min(w, cx + rw), min(h, cy + rh))
    if box[2] <= box[0] or box[3] <= box[1]:
        return None
    crop = im.crop(box)
    st = ImageStat.Stat(crop)
    bg_luma = 0.299 * st.mean[0] + 0.587 * st.mean[1] + 0.114 * st.mean[2]
    tr, tg, tb = engine._hex_to_rgb01(text_hex or "#FFFFFF")
    fg_luma = (0.299 * tr + 0.587 * tg + 0.114 * tb) * 255.0
    contrast_diff = abs(fg_luma - bg_luma)
    bg_std = sum(st.stddev[:3]) / 3.0
    return {
        "sampled_pixel_box": list(box),
        "bg_mean_luma": round(bg_luma, 1),
        "fg_luma": round(fg_luma, 1),
        "luma_contrast_diff": round(contrast_diff, 1),
        "bg_texture_stddev": round(bg_std, 1),
        "low_contrast_risk": contrast_diff < 55.0,
        "busy_background_risk": bg_std > 48.0,
    }


def inspect_subtitle_layout(
    project_id: str,
    reference_video_path: str | None = None,
    max_chars_per_sec: float = 6.5,
    min_duration_sec: float = 0.5,
) -> dict[str, Any]:
    """全面核查字幕阅读时长、断句、安全区、互遮（静态坐标估算）及（传入视频时）实景背景明暗对比度。"""
    project = engine.load_project(project_id)
    static_issues = qa28.layout(project)
    reading_issues: list[dict[str, Any]] = []
    contrast_checks: list[dict[str, Any]] = []

    ref_vid = str(Path(reference_video_path).resolve(strict=True)) if reference_video_path else None

    for n in project["nodes"]:
        if n["track_type"] != "text":
            continue
        nid = n["node_id"]
        txt = str(n.get("text") or "")
        dur = float(n["duration_sec"])
        # 计算有效阅读字符数（中文=1，英文词按字符/2折算）
        cjk = len(re.findall(r"[\u4e00-\u9fff]", txt))
        latin_words = len(re.findall(r"[A-Za-z0-9]+", txt))
        eff_units = cjk + latin_words * 1.2
        cps = eff_units / max(0.01, dur)

        if dur < float(min_duration_sec):
            reading_issues.append({
                "type": "subtitle_too_short",
                "node_id": nid,
                "duration_sec": dur,
                "min_duration_sec": min_duration_sec,
                "suggestion": f"字幕仅停留 {dur:.2f}s，观众来不及阅读，建议不少于 {min_duration_sec}s",
            })
        if cps > float(max_chars_per_sec):
            reading_issues.append({
                "type": "reading_speed_too_fast",
                "node_id": nid,
                "effective_units": round(eff_units, 1),
                "duration_sec": dur,
                "chars_per_sec": round(cps, 2),
                "threshold": max_chars_per_sec,
                "suggestion": f"阅读速度约 {cps:.1f} 字/秒（高于 {max_chars_per_sec}），建议精简文案或延长停留时间",
            })

        if ref_vid:
            h_est = float(n.get("font_size", 8.0)) * 0.005 * abs(float(n.get("scale_y", 1.0))) * max(1, len(txt.splitlines()))
            w_est = min(float(n.get("max_line_width") or 0.82), 0.45)
            mid_t = float(n["start_sec"]) + dur / 2.0
            cinfo = _sample_region_contrast(
                ref_vid, mid_t,
                float(n.get("transform_x", 0.0)), float(n.get("transform_y", -0.75)),
                w_est * 0.5, max(0.03, h_est * 0.5),
                str(n.get("color_hex") or "#FFFFFF"),
            )
            if cinfo:
                cinfo["node_id"] = nid
                cinfo["has_border_or_bg"] = bool(n.get("border_color_hex") or n.get("background") or n.get("shadow"))
                contrast_checks.append(cinfo)

    return {
        "project_id": project_id,
        "revision": engine.revision(project),
        "bounds_estimation_mode": "static_coordinate_estimate",
        "pixel_contrast_checked": bool(ref_vid),
        "static_layout_issues": static_issues,
        "reading_speed_issues": reading_issues,
        "pixel_contrast_checks": contrast_checks,
        "note": (
            "static_layout_issues 基于字号与归一化坐标做保守估算，不等同于像素级人脸/物体遮挡识别；"
            "传入 reference_video_path 后可对字幕落区实景像素做明暗对比度与纹理复杂度采样。"
        ),
    }
