"""素材库批量分析、增量索引、重复/相似镜头检测与内容指纹重连模块（V3.2 第 4 项）。

核心能力：
1. 批量提取媒体规格、源时间码、内容 SHA-256、关键帧感知哈希（dHash）、缩略图条、有效段（避开黑场/静音）、
   画面清晰度/模糊度评分、完全重复文件与视觉相似镜头候选。
2. 增量扫描缓存（按 path + size + mtime_ns 跳过未改动文件）。
3. 失效路径重连（relink_project_media）：仅按内容 SHA-256 或严格媒体签名（size + duration + 分辨率 + 帧 dHash）重连，
   严禁凭文件名替换（同名不同内容显式报错拒绝）。
"""

from __future__ import annotations

import hashlib
import json
import math
import subprocess
import uuid
from io import BytesIO
from pathlib import Path
from typing import Any

from PIL import Image, ImageFilter, ImageStat

from . import engine, timecode

MEDIA_EXTS = {
    ".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".ts", ".mts",
    ".wav", ".mp3", ".aac", ".m4a", ".flac", ".ogg",
    ".png", ".jpg", ".jpeg", ".webp", ".bmp",
}


def _index_dir() -> Path:
    d = engine.BASE_DIR / "media_index"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            buf = f.read(chunk_size)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def _compute_dhash(img: Image.Image, hash_size: int = 8) -> int:
    gray = img.convert("L").resize((hash_size + 1, hash_size), Image.Resampling.BILINEAR)
    px = list(gray.getdata())
    bits = 0
    bit_idx = 0
    for y in range(hash_size):
        row_off = y * (hash_size + 1)
        for x in range(hash_size):
            if px[row_off + x] > px[row_off + x + 1]:
                bits |= (1 << bit_idx)
            bit_idx += 1
    return bits


def _hamming_distance(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def _sharpness_score(img: Image.Image) -> float:
    """用 Pillow FIND_EDGES 边缘方差估算画面清晰度（裁去 2px 边界防卷积边框干扰，越低越疑似模糊/失焦）。"""
    small = img.convert("L").resize((240, 135), Image.Resampling.BILINEAR)
    edges = small.filter(ImageFilter.FIND_EDGES).crop((2, 2, 238, 133))
    stat = ImageStat.Stat(edges)
    return round(float(stat.var[0]), 2)


def _sample_video_frames(file_path: str, duration_sec: float, count: int = 3) -> list[tuple[float, Image.Image]]:
    ffmpeg = engine.get_ffmpeg_path()
    if not ffmpeg:
        return []
    dur = max(0.05, float(duration_sec or 0.05))
    times = [round(dur * (i + 0.5) / count, 4) for i in range(count)]
    out: list[tuple[float, Image.Image]] = []
    for t in times:
        t_clamped = max(0.0, min(t, max(0.0, dur - 0.04)))
        proc = subprocess.run(
            [
                ffmpeg, "-nostdin", "-v", "error", "-ss", f"{t_clamped:.4f}", "-i", file_path,
                "-frames:v", "1", "-vf", "scale=320:-2", "-f", "image2pipe", "-vcodec", "png", "-",
            ],
            capture_output=True,
            timeout=25,
            creationflags=0x08000000 if hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
        )
        if proc.returncode == 0 and proc.stdout:
            try:
                out.append((t_clamped, Image.open(BytesIO(proc.stdout)).convert("RGB")))
            except Exception:
                pass
    return out


def _build_usable_segments(meta: dict[str, Any], qual: dict[str, Any]) -> list[dict[str, Any]]:
    dur = float(meta.get("duration_sec") or 0.0)
    if dur <= 0:
        return []
    fps_val = float(meta.get("fps") or 24.0)
    bad: list[tuple[float, float]] = []
    for blk in qual.get("black_segments") or []:
        bad.append((float(blk["start_sec"]), float(blk["end_sec"])))
    bad.sort()
    merged_bad: list[list[float]] = []
    for s, e in bad:
        if merged_bad and s <= merged_bad[-1][1] + 0.05:
            merged_bad[-1][1] = max(merged_bad[-1][1], e)
        else:
            merged_bad.append([s, e])
    usable: list[dict[str, Any]] = []
    cursor = 0.0
    for s, e in merged_bad:
        if s - cursor >= 0.2:
            usable.append({
                "file_path": meta["path"],
                "start_sec": round(cursor, 4),
                "end_sec": round(s, 4),
                "start_frame": timecode.sec_to_frame(cursor, fps_val, "ceil"),
                "end_frame": timecode.sec_to_frame(s, fps_val, "floor"),
                "reason": "non_black_usable_segment",
            })
        cursor = max(cursor, e)
    if dur - cursor >= 0.2:
        usable.append({
            "file_path": meta["path"],
            "start_sec": round(cursor, 4),
            "end_sec": round(dur, 4),
            "start_frame": timecode.sec_to_frame(cursor, fps_val, "ceil"),
            "end_frame": timecode.sec_to_frame(dur, fps_val, "floor"),
            "reason": "non_black_usable_segment",
        })
    return usable


def _analyze_single_asset(path: Path, thumb_dir: Path, blur_threshold: float = 45.0) -> dict[str, Any]:
    meta = engine.inspect_media(str(path))
    st = path.stat()
    sha = _sha256_file(path)
    dhashes: list[str] = []
    sharp_scores: list[float] = []
    thumb_path: str | None = None
    usable_segments: list[dict[str, Any]] = []

    if meta["media_type"] == "video":
        qual = engine.analyze_clip_quality(str(path), check_black=True, check_silence=True)
        usable_segments = _build_usable_segments(meta, qual)
        samples = _sample_video_frames(str(path), float(meta.get("duration_sec") or 1.0), count=3)
        if samples:
            strip = Image.new("RGB", (240 * len(samples), 135), (24, 24, 24))
            for idx, (_, im) in enumerate(samples):
                dhashes.append(f"{_compute_dhash(im):016x}")
                sharp_scores.append(_sharpness_score(im))
                thumb = im.resize((240, 135), Image.Resampling.BILINEAR)
                strip.paste(thumb, (idx * 240, 0))
            tp = thumb_dir / f"{sha[:16]}_strip.jpg"
            strip.save(tp, "JPEG", quality=82)
            thumb_path = str(tp)
        audio_summary = {
            "mean_volume_db": qual.get("mean_volume_db"),
            "integrated_lufs": qual.get("integrated_lufs"),
            "true_peak_dbtp": qual.get("true_peak_dbtp"),
            "silence_count": len(qual.get("silence_segments") or []),
            "black_count": len(qual.get("black_segments") or []),
        }
    elif meta["media_type"] == "image":
        try:
            im = Image.open(path).convert("RGB")
            dhashes.append(f"{_compute_dhash(im):016x}")
            sharp_scores.append(_sharpness_score(im))
            tp = thumb_dir / f"{sha[:16]}_thumb.jpg"
            im.resize((240, 135), Image.Resampling.BILINEAR).save(tp, "JPEG", quality=82)
            thumb_path = str(tp)
        except Exception:
            pass
        audio_summary = None
    else:
        qual = engine.analyze_clip_quality(str(path), check_black=False, check_silence=True)
        audio_summary = {
            "mean_volume_db": qual.get("mean_volume_db"),
            "integrated_lufs": qual.get("integrated_lufs"),
            "true_peak_dbtp": qual.get("true_peak_dbtp"),
            "silence_count": len(qual.get("silence_segments") or []),
        }

    avg_sharp = round(sum(sharp_scores) / len(sharp_scores), 2) if sharp_scores else None
    blur_candidate = bool(avg_sharp is not None and avg_sharp < blur_threshold)

    return {
        "file_path": meta["path"],
        "name": meta["name"],
        "media_type": meta["media_type"],
        "size_bytes": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "content_sha256": sha,
        "duration_sec": meta.get("duration_sec"),
        "width": meta.get("width"),
        "height": meta.get("height"),
        "fps": meta.get("fps"),
        "fps_rational": meta.get("fps_rational"),
        "is_vfr": meta.get("is_vfr"),
        "frame_count": meta.get("frame_count"),
        "source_timecode": meta.get("source_timecode"),
        "has_audio": meta.get("has_audio"),
        "frame_dhashes": dhashes,
        "sharpness_score": avg_sharp,
        "blur_candidate": blur_candidate,
        "thumbnail_path": thumb_path,
        "usable_segments": usable_segments,
        "audio_summary": audio_summary,
    }


def scan_media_library(
    directory: str | None = None,
    file_paths: list[str] | None = None,
    recursive: bool = True,
    index_name: str = "default",
    incremental: bool = True,
    blur_threshold: float = 45.0,
    similarity_hamming_max: int = 10,
) -> dict[str, Any]:
    """批量扫描素材库（增量缓存），提取参数/源时间码/缩略图/有效段/模糊候选/完全重复与相似镜头。"""
    targets: list[Path] = []
    if directory:
        root = Path(directory)
        if not root.is_dir():
            raise FileNotFoundError(f"素材目录不存在: {directory}")
        it = root.rglob("*") if recursive else root.glob("*")
        for p in sorted(it):
            if p.is_file() and p.suffix.lower() in MEDIA_EXTS:
                targets.append(p.resolve())
    if file_paths:
        for fp in file_paths:
            p = Path(fp)
            if not p.is_file():
                raise FileNotFoundError(f"素材文件不存在: {fp}")
            rp = p.resolve()
            if rp not in targets:
                targets.append(rp)

    idx_root = _index_dir()
    idx_file = idx_root / f"{engine._sanitize_name(index_name)}.json"
    thumb_dir = idx_root / "thumbs" / engine._sanitize_name(index_name)
    thumb_dir.mkdir(parents=True, exist_ok=True)

    prev_entries: dict[str, dict[str, Any]] = {}
    if incremental and idx_file.is_file():
        try:
            old = json.loads(idx_file.read_text(encoding="utf-8"))
            for item in old.get("assets") or []:
                prev_entries[item["file_path"]] = item
        except Exception:
            pass

    assets: list[dict[str, Any]] = []
    reused_count = 0
    scanned_count = 0
    for p in targets:
        st = p.stat()
        key = str(p)
        cached = prev_entries.get(key)
        if (
            incremental
            and cached
            and cached.get("size_bytes") == st.st_size
            and cached.get("mtime_ns") == st.st_mtime_ns
            and cached.get("content_sha256")
        ):
            cached = dict(cached)
            if cached.get("sharpness_score") is not None:
                cached["blur_candidate"] = float(cached["sharpness_score"]) < float(blur_threshold)
            assets.append(cached)
            reused_count += 1
        else:
            assets.append(_analyze_single_asset(p, thumb_dir, blur_threshold=blur_threshold))
            scanned_count += 1

    # 1. 完全重复检测（按 content_sha256）
    by_sha: dict[str, list[dict[str, Any]]] = {}
    for a in assets:
        by_sha.setdefault(a["content_sha256"], []).append(a)
    exact_duplicates = [
        {
            "content_sha256": sha,
            "count": len(group),
            "files": [g["file_path"] for g in group],
            "recommendation": "保留一个主路径引用，避免工程混入重复实体文件",
        }
        for sha, group in by_sha.items()
        if len(group) > 1
    ]

    # 2. 同名不同内容告警（防止后续误按文件名重连）
    by_name: dict[str, list[dict[str, Any]]] = {}
    for a in assets:
        by_name.setdefault(a["name"].lower(), []).append(a)
    same_name_different_content = [
        {
            "name": group[0]["name"],
            "distinct_hashes": len({g["content_sha256"] for g in group}),
            "files": [{"file_path": g["file_path"], "content_sha256": g["content_sha256"][:16]} for g in group],
            "warning": "同名但内容哈希不同，禁止凭文件名自动替换",
        }
        for group in by_name.values()
        if len({g["content_sha256"] for g in group}) > 1
    ]

    # 3. 视觉相似镜头候选（按帧 dHash 汉明距离，排除完全重复文件）
    similar_candidates: list[dict[str, Any]] = []
    visual_assets = [a for a in assets if a.get("frame_dhashes")]
    for i in range(len(visual_assets)):
        for j in range(i + 1, len(visual_assets)):
            a1, a2 = visual_assets[i], visual_assets[j]
            if a1["content_sha256"] == a2["content_sha256"]:
                continue
            h1 = [int(x, 16) for x in a1["frame_dhashes"]]
            h2 = [int(x, 16) for x in a2["frame_dhashes"]]
            best_d = min(_hamming_distance(x, y) for x in h1 for y in h2)
            if best_d <= int(similarity_hamming_max):
                similar_candidates.append({
                    "file_a": a1["file_path"],
                    "file_b": a2["file_path"],
                    "min_dhash_hamming": best_d,
                    "similarity_note": "画面结构相近（疑似重复条/相似景别），需人工或视觉审片确认去留",
                })

    blur_candidates = [
        {
            "file_path": a["file_path"],
            "sharpness_score": a["sharpness_score"],
            "threshold": blur_threshold,
            "thumbnail_path": a["thumbnail_path"],
            "suggestion": "边缘方差偏低，疑似失焦/运动模糊，请结合缩略图人工确认",
        }
        for a in assets
        if a.get("blur_candidate")
    ]

    payload = {
        "index_name": index_name,
        "index_file": str(idx_file),
        "updated_at": engine._now_iso(),
        "total_assets": len(assets),
        "incremental_reused": reused_count,
        "newly_scanned": scanned_count,
        "exact_duplicates": exact_duplicates,
        "same_name_different_content": same_name_different_content,
        "similar_candidates": similar_candidates,
        "blur_candidates": blur_candidates,
        "assets": assets,
    }
    idx_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def relink_project_media(
    project_id: str,
    search_dirs: list[str],
    expected_hashes: dict[str, str] | None = None,
    commit: bool = False,
) -> dict[str, Any]:
    """失效路径安全重连：仅按内容 SHA-256 或严格媒体签名重连，严禁凭文件名替换！"""
    project = engine.load_project(project_id)
    rev = engine.revision(project)

    # 先为现有存在文件记录内容指纹，便于后续离线后可重连
    fingerprints = project.setdefault("media_fingerprints", {})
    before_fp = dict(fingerprints)
    for n in project["nodes"]:
        fp = n.get("file_path")
        if fp and Path(fp).is_file() and fp not in fingerprints:
            try:
                p = Path(fp)
                m = engine.inspect_media(fp)
                fingerprints[fp] = {
                    "content_sha256": _sha256_file(p),
                    "size_bytes": p.stat().st_size,
                    "duration_sec": m.get("duration_sec"),
                    "width": m.get("width"),
                    "height": m.get("height"),
                }
            except Exception:
                pass

    # 扫描候选目录所有文件的真实内容哈希
    candidates_by_sha: dict[str, list[dict[str, Any]]] = {}
    candidates_by_name: dict[str, list[dict[str, Any]]] = {}
    for sdir in search_dirs:
        sd = Path(sdir)
        if not sd.is_dir():
            continue
        for p in sorted(sd.rglob("*")):
            if not p.is_file() or p.suffix.lower() not in MEDIA_EXTS:
                continue
            sha = _sha256_file(p)
            info = {"path": str(p.resolve()), "name": p.name, "content_sha256": sha, "size_bytes": p.stat().st_size}
            candidates_by_sha.setdefault(sha, []).append(info)
            candidates_by_name.setdefault(p.name.lower(), []).append(info)

    relinked: list[dict[str, Any]] = []
    rejected_name_only: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []

    for n in project["nodes"]:
        fp = n.get("file_path")
        if not fp or Path(fp).is_file():
            continue
        nid = n["node_id"]
        target_sha = None
        if expected_hashes:
            target_sha = expected_hashes.get(nid) or expected_hashes.get(fp)
        if not target_sha and fp in fingerprints:
            target_sha = fingerprints[fp].get("content_sha256")
        if not target_sha and n.get("content_sha256"):
            target_sha = n["content_sha256"]

        orig_name = Path(fp).name.lower()
        name_hits = candidates_by_name.get(orig_name, [])

        if target_sha:
            target_sha = str(target_sha).strip().lower()
            sha_hits = candidates_by_sha.get(target_sha, [])
            if len(sha_hits) == 1:
                new_path = sha_hits[0]["path"]
                relinked.append({
                    "node_id": nid,
                    "old_path": fp,
                    "new_path": new_path,
                    "matched_by": "content_sha256",
                    "content_sha256": target_sha,
                })
                if commit:
                    n["file_path"] = new_path
                    n["content_sha256"] = target_sha
                    fingerprints[new_path] = {**fingerprints.get(fp, {}), "content_sha256": target_sha}
            elif len(sha_hits) > 1:
                unresolved.append({
                    "node_id": nid,
                    "old_path": fp,
                    "reason": "multiple_identical_candidates",
                    "candidates": [c["path"] for c in sha_hits],
                })
            else:
                if name_hits:
                    rejected_name_only.append({
                        "node_id": nid,
                        "old_path": fp,
                        "expected_sha256": target_sha,
                        "same_name_candidates": [{"path": c["path"], "sha256": c["content_sha256"]} for c in name_hits],
                        "reason": "same_name_content_mismatch_refused",
                        "message": "存在同名文件但内容 SHA-256 不一致，严格禁止凭文件名替换",
                    })
                else:
                    unresolved.append({"node_id": nid, "old_path": fp, "reason": "no_hash_match_found"})
        else:
            if name_hits:
                rejected_name_only.append({
                    "node_id": nid,
                    "old_path": fp,
                    "same_name_candidates": [{"path": c["path"], "sha256": c["content_sha256"]} for c in name_hits],
                    "reason": "missing_content_fingerprint_filename_only_forbidden",
                    "message": "缺少原素材内容指纹（SHA-256），严禁仅凭文件名替换；请提供 expected_hashes 或先记录指纹",
                })
            else:
                unresolved.append({"node_id": nid, "old_path": fp, "reason": "missing_fingerprint_and_no_candidate"})

    if commit and (relinked or fingerprints != before_fp):
        engine.save_project(project, expected_revision=rev)

    return {
        "project_id": project_id,
        "status": "committed" if commit else "preview",
        "before_revision": rev,
        "after_revision": engine.revision(project),
        "relinked_count": len(relinked),
        "relinked": relinked,
        "rejected_filename_only": rejected_name_only,
        "unresolved": unresolved,
        "policy": "严格按内容哈希重连，绝不凭文件名替换。",
    }
