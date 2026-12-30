"""参考草稿拆解、模板批量换料与剪映草稿兼容性检查模块（V2.5）。"""

from __future__ import annotations

import importlib.metadata
import json
import tempfile
import uuid
from pathlib import Path
from typing import Any

import pyJianYingDraft as draft

from . import engine

_US = 1_000_000.0


def _resolve_draft_dir(draft_name_or_path: str, drafts_dir: str | None = None) -> Path:
    p = Path(draft_name_or_path)
    if p.is_dir():
        return p
    root = engine.detect_jianying_drafts_dir(drafts_dir)
    if not root:
        raise FileNotFoundError("未找到本机剪映草稿目录，请传 drafts_dir 或草稿完整路径")
    candidate = root / draft_name_or_path
    if candidate.is_dir():
        return candidate
    raise FileNotFoundError(f"未找到剪映草稿目录: {draft_name_or_path}")


def _detect_draft_format(draft_dir: Path) -> str:
    dc = draft_dir / "draft_content.json"
    if not dc.is_file():
        return "no_draft_content"
    from .sync_guard import _is_plain_json_draft
    return "plain_json" if _is_plain_json_draft(draft_dir) else "encrypted_by_jianying"


def _extract_plain_text(raw_content: Any) -> str:
    if not isinstance(raw_content, str):
        return ""
    s = raw_content.strip()
    if s.startswith("{"):
        try:
            obj = json.loads(s)
            if isinstance(obj, dict) and isinstance(obj.get("text"), str):
                return obj["text"]
        except Exception:
            pass
    return s


def analyze_reference_draft(
    draft_name_or_path: str,
    drafts_dir: str | None = None,
) -> dict[str, Any]:
    """解析现成剪映草稿结构：画布规格、轨道分布、可替换素材槽位与可替换文字槽位。"""
    draft_dir = _resolve_draft_dir(draft_name_or_path, drafts_dir=drafts_dir)
    fmt = _detect_draft_format(draft_dir)
    if fmt != "plain_json":
        return {
            "draft_name": draft_dir.name,
            "draft_path": str(draft_dir),
            "draft_format": fmt,
            "readable": False,
            "advice": (
                "该草稿的 draft_content.json 已被新版剪映加密，无法直接解析或作为模板替换。"
                "建议优先基于本 MCP 同步生成的明文草稿，或使用未加密版本草稿作为模板母版。"
                if fmt == "encrypted_by_jianying"
                else "该目录下缺少 draft_content.json，不是有效的剪映草稿。"
            ),
        }

    dc_path = draft_dir / "draft_content.json"
    data = json.loads(dc_path.read_text(encoding="utf-8-sig"))
    canvas = data.get("canvas_config") or {}
    materials = data.get("materials") or {}
    raw_tracks = data.get("tracks") or []

    video_mats = {m.get("id"): m for m in materials.get("videos", []) if isinstance(m, dict) and m.get("id")}
    audio_mats = {m.get("id"): m for m in materials.get("audios", []) if isinstance(m, dict) and m.get("id")}
    text_mats = {m.get("id"): m for m in materials.get("texts", []) if isinstance(m, dict) and m.get("id")}

    mat_usage: dict[str, int] = {}
    tracks_summary: list[dict[str, Any]] = []
    text_slots: list[dict[str, Any]] = []
    text_track_idx = 0

    for idx, tr in enumerate(raw_tracks):
        t_type = tr.get("type", "unknown")
        t_name = tr.get("name", "")
        segs = tr.get("segments") or []
        tracks_summary.append(
            {
                "track_index": idx,
                "type": t_type,
                "name": t_name,
                "segment_count": len(segs),
            }
        )
        for seg_idx, seg in enumerate(segs):
            mid = seg.get("material_id")
            if mid:
                mat_usage[mid] = mat_usage.get(mid, 0) + 1
            if t_type == "text" and mid in text_mats:
                t_tr = seg.get("target_timerange") or {}
                text_slots.append(
                    {
                        "text_track_index": text_track_idx,
                        "track_name": t_name,
                        "segment_index": seg_idx,
                        "start_sec": round(float(t_tr.get("start", 0)) / _US, 4),
                        "duration_sec": round(float(t_tr.get("duration", 0)) / _US, 4),
                        "text": _extract_plain_text(text_mats[mid].get("content", "")),
                    }
                )
        if t_type == "text":
            text_track_idx += 1

    material_slots: list[dict[str, Any]] = []
    for mid, m in video_mats.items():
        material_slots.append(
            {
                "material_type": "video",
                "material_id": mid,
                "material_name": m.get("material_name") or Path(str(m.get("path", ""))).name,
                "path": m.get("path"),
                "duration_sec": round(float(m.get("duration", 0)) / _US, 4),
                "width": m.get("width"),
                "height": m.get("height"),
                "used_count": mat_usage.get(mid, 0),
            }
        )
    for mid, m in audio_mats.items():
        material_slots.append(
            {
                "material_type": "audio",
                "material_id": mid,
                "material_name": m.get("name") or m.get("material_name") or Path(str(m.get("path", ""))).name,
                "path": m.get("path"),
                "duration_sec": round(float(m.get("duration", 0)) / _US, 4),
                "used_count": mat_usage.get(mid, 0),
            }
        )

    return {
        "draft_name": draft_dir.name,
        "draft_path": str(draft_dir),
        "draft_format": fmt,
        "readable": True,
        "canvas": {
            "width": canvas.get("width"),
            "height": canvas.get("height"),
            "fps": data.get("fps"),
            "duration_sec": round(float(data.get("duration", 0)) / _US, 4),
        },
        "tracks": tracks_summary,
        "material_slots": material_slots,
        "text_slots": text_slots,
        "effects_summary": {
            "transitions": len(materials.get("transitions", [])),
            "filters": len(materials.get("effects", [])),
            "video_effects": len(materials.get("video_effects", [])),
            "masks": len(materials.get("common_mask", [])),
        },
    }


def _next_unique_draft_name(root: Path, base_name: str, allow_replace: bool) -> str:
    clean = engine._sanitize_name(base_name)
    if allow_replace or not (root / clean).exists():
        return clean
    ver = 2
    while (root / f"{clean}_v{ver:02}").exists():
        ver += 1
    return f"{clean}_v{ver:02}"


def batch_from_template(
    template_draft: str,
    items: list[dict[str, Any]],
    drafts_dir: str | None = None,
    allow_replace: bool = False,
) -> dict[str, Any]:
    """基于明文参考草稿批量复制并替换素材/文案，生成多个独立剪映草稿。

    items 每项格式:
    {
      "output_draft_name": "批量成片_01",
      "material_replacements": {"旧素材名.mp4": "D:/path/new_clip.mp4"},
      "text_replacements": [
        {"track_index": 0, "segment_index": 0, "text": "新标题"}
      ]  // 或 {"旧文案": "新文案"}
      "replace_crop": false
    }
    """
    if not items:
        raise ValueError("items 不能为空，至少需要提供 1 条批量生成配置")

    tpl_dir = _resolve_draft_dir(template_draft, drafts_dir=drafts_dir).resolve()
    fmt = _detect_draft_format(tpl_dir)
    if fmt != "plain_json":
        raise ValueError(f"模板草稿 {tpl_dir.name} 格式为 {fmt}，仅支持 plain_json 明文草稿作为模板")

    tpl_json = json.loads((tpl_dir / "draft_content.json").read_text(encoding="utf-8-sig"))
    if tpl_json.get("group_container") or tpl_json.get("groups") or (tpl_json.get("materials") or {}).get("drafts"):
        raise ValueError("模板草稿包含分组或复合片段，违反独立可编辑片段规范")

    folder_root = tpl_dir.parent
    results: list[dict[str, Any]] = []
    succeeded = 0

    for idx, item in enumerate(items):
        raw_out_name = item.get("output_draft_name") or f"{tpl_dir.name}_batch_{idx + 1:02d}"
        try:
            final_name = _next_unique_draft_name(folder_root, str(raw_out_name), allow_replace=allow_replace)
            if (folder_root/final_name).resolve() == tpl_dir:
                raise ValueError("输出草稿名不能与模板母版草稿名相同")

            dest = folder_root / final_name
            backup: Path | None = None
            item_warnings: list[str] = []

            with tempfile.TemporaryDirectory(dir=folder_root, prefix=".jy-tpl-") as temp_str:
                temp_root = Path(temp_str)
                import shutil as _shutil

                staged = temp_root / final_name
                _shutil.copytree(tpl_dir, staged)
                content = staged / "draft_content.json"
                raw = content.read_bytes()
                if json.loads(raw) != tpl_json:
                    raise ValueError("生成过程中母版已变化")
                if raw.startswith(b"\xef\xbb\xbf"):
                    content.write_bytes(raw[3:])
                temp_folder = draft.DraftFolder(str(temp_root))
                script = temp_folder.load_template(final_name)

                mat_map = item.get("material_replacements") or {}
                replace_crop = bool(item.get("replace_crop", False))
                replaced_materials: list[dict[str, str]] = []
                for old_name, new_path in mat_map.items():
                    engine._reject_forbidden_timeline_media(str(new_path))
                    meta = engine.inspect_media(str(new_path))
                    if meta["media_type"] == "audio":
                        mat_obj: Any = draft.AudioMaterial(meta["path"])
                        bucket_key, name_field = "audios", "name"
                    else:
                        mat_obj = draft.VideoMaterial(meta["path"])
                        bucket_key, name_field = "videos", "material_name"

                    by_id_target = next(
                        (
                            m
                            for m in script.imported_materials.get(bucket_key, [])
                            if isinstance(m, dict) and m.get("id") == str(old_name)
                        ),
                        None,
                    )
                    if by_id_target is not None:
                        by_id_target.update(
                            {name_field: mat_obj.material_name, "path": mat_obj.path, "duration": mat_obj.duration}
                        )
                        if bucket_key == "videos":
                            by_id_target.update(
                                {
                                    "width": mat_obj.width,
                                    "height": mat_obj.height,
                                    "material_type": mat_obj.material_type,
                                }
                            )
                            if replace_crop:
                                by_id_target.update({"crop": mat_obj.crop_settings.export_json()})
                        matched_mid = by_id_target["id"]
                    else:
                        script.replace_material_by_name(str(old_name), mat_obj, replace_crop=replace_crop)
                        matched_mid = next(
                            (
                                m.get("id")
                                for m in script.imported_materials.get(bucket_key, [])
                                if isinstance(m, dict) and m.get("path") == mat_obj.path
                            ),
                            None,
                        )

                    if matched_mid and meta["media_type"] != "image" and meta.get("duration_sec"):
                        new_dur_sec = float(meta["duration_sec"])
                        for tr in script.imported_tracks:
                            for seg in getattr(tr, "segments", []):
                                raw_seg = getattr(seg, "raw_data", None) or {}
                                if getattr(seg, "material_id", raw_seg.get("material_id")) == matched_mid:
                                    st_obj = getattr(seg, "source_timerange", None)
                                    if st_obj is not None:
                                        need_sec = (st_obj.start + st_obj.duration) / _US
                                        if need_sec > new_dur_sec + 0.05:
                                            item_warnings.append(
                                                f"替换素材 '{Path(meta['path']).name}' 时长 {new_dur_sec:.2f}s 短于模板片段所需 {need_sec:.2f}s"
                                            )

                    replaced_materials.append({"old_name": str(old_name), "new_path": meta["path"]})

                text_rep = item.get("text_replacements")
                replaced_texts: list[dict[str, Any]] = []
                pre_analysis = analyze_reference_draft(str(staged))
                slot_text_map = {
                    (s["text_track_index"], s["segment_index"]): s["text"] for s in pre_analysis.get("text_slots", [])
                }
                if isinstance(text_rep, list):
                    for tr_item in text_rep:
                        t_idx = int(tr_item.get("track_index", 0))
                        s_idx = int(tr_item.get("segment_index", 0))
                        new_txt = str(tr_item["text"])
                        if not new_txt.strip():
                            raise ValueError("替换文字不能为空")
                        old_txt = slot_text_map.get((t_idx, s_idx), "")
                        track = script.get_imported_track(draft.TrackType.text, index=t_idx)
                        script.replace_text(track, s_idx, new_txt, recalc_style=bool(old_txt))
                        replaced_texts.append({"track_index": t_idx, "segment_index": s_idx, "text": new_txt})
                elif isinstance(text_rep, dict) and text_rep:
                    matched_keys: set[str] = set()
                    for slot in pre_analysis.get("text_slots", []):
                        old_txt = slot["text"]
                        if old_txt in text_rep:
                            new_txt = str(text_rep[old_txt])
                            if not new_txt.strip():
                                raise ValueError("替换文字不能为空")
                            matched_keys.add(old_txt)
                            track = script.get_imported_track(draft.TrackType.text, index=slot["text_track_index"])
                            script.replace_text(
                                track, slot["segment_index"], new_txt, recalc_style=bool(old_txt)
                            )
                            replaced_texts.append(
                                {
                                    "track_index": slot["text_track_index"],
                                    "segment_index": slot["segment_index"],
                                    "old_text": old_txt,
                                    "text": new_txt,
                                }
                            )
                    unmatched = sorted(set(text_rep.keys()) - matched_keys)
                    if unmatched:
                        item_warnings.append(f"未在模板文字槽位中找到待替换原文本: {unmatched}")

                script.save()
                out_json = json.loads((staged / "draft_content.json").read_text(encoding="utf-8-sig"))
                if out_json.get("group_container") or out_json.get("groups") or (out_json.get("materials") or {}).get("drafts"):
                    raise ValueError("禁止生成包含分组或复合片段的草稿")

                # Template copies must have separate identities in the native project index.
                out_json["id"] = str(uuid.uuid4()).upper()
                if "name" in out_json:
                    out_json["name"] = final_name
                content.write_text(json.dumps(out_json,ensure_ascii=False,allow_nan=False),"utf-8")
                metadata = staged / "draft_meta_info.json"
                meta = json.loads(metadata.read_bytes()) if metadata.is_file() else {}
                meta.update(draft_id=str(uuid.uuid4()).upper(),draft_name=final_name)
                if "draft_fold_path" in meta:
                    meta["draft_fold_path"] = dest.as_posix()
                metadata.write_text(json.dumps(meta,ensure_ascii=False,allow_nan=False),"utf-8")
                if json.loads(content.read_bytes())!=out_json or json.loads(metadata.read_bytes())!=meta:
                    raise OSError("模板输出回读失败")
                if allow_replace and dest.exists():
                    from . import engine as _eng
                    for managed in _eng.PROJECTS_DIR.glob("*.json"):
                        tracked=json.loads(managed.read_bytes()).get("last_synced_draft")
                        if tracked and Path(tracked).resolve()==dest.resolve():
                            raise ValueError("模板批量操作禁止覆盖 MCP 正在追踪的草稿")
                    if dest.is_symlink() or dest.is_junction() or not (dest / "draft_content.json").is_file():
                        raise ValueError("拒绝替换非草稿目录或符号链接")
                    backup = folder_root / f"{final_name}_backup_{uuid.uuid4().hex[:10]}"
                    dest.rename(backup)
                try:
                    staged.rename(dest)
                except Exception:
                    if backup and not dest.exists():
                        backup.rename(dest)
                    raise

            succeeded += 1
            results.append(
                {
                    "index": idx,
                    "status": "ok",
                    "draft_name": final_name,
                    "draft_path": str(dest),
                    "backup": str(backup) if backup else None,
                    "replaced_materials": replaced_materials,
                    "replaced_texts": replaced_texts,
                    "warnings": item_warnings,
                }
            )
        except Exception as exc:
            results.append(
                {
                    "index": idx,
                    "status": "error",
                    "requested_name": str(raw_out_name),
                    "error": str(exc),
                }
            )

    return {
        "template_draft": tpl_dir.name,
        "drafts_dir": str(folder_root),
        "total": len(items),
        "succeeded": succeeded,
        "failed": len(items) - succeeded,
        "results": results,
    }


def inspect_draft_compatibility(
    draft_name_or_path: str | None = None,
    drafts_dir: str | None = None,
) -> dict[str, Any]:
    """检查 pyJianYingDraft 版本、草稿箱明文/加密分布，以及指定草稿的 schema 兼容性。"""
    try:
        pyjyd_ver = importlib.metadata.version("pyjianyingdraft")
    except Exception:
        pyjyd_ver = "unknown"

    root = engine.detect_jianying_drafts_dir(drafts_dir)
    summary: dict[str, Any] = {
        "pyjianyingdraft_version": pyjyd_ver,
        "jianying_drafts_dir": str(root) if root else None,
        "draft_counts": {"plain_json": 0, "encrypted_by_jianying": 0, "no_draft_content": 0},
    }

    if root and root.is_dir():
        for child in root.iterdir():
            if child.is_dir():
                fmt = _detect_draft_format(child)
                summary["draft_counts"][fmt] = summary["draft_counts"].get(fmt, 0) + 1

    if draft_name_or_path:
        draft_dir = _resolve_draft_dir(draft_name_or_path, drafts_dir=drafts_dir)
        fmt = _detect_draft_format(draft_dir)
        detail: dict[str, Any] = {
            "draft_name": draft_dir.name,
            "draft_path": str(draft_dir),
            "draft_format": fmt,
            "template_compatible": fmt == "plain_json",
        }
        if fmt == "plain_json":
            data = json.loads((draft_dir / "draft_content.json").read_text(encoding="utf-8-sig"))
            required_keys = ["canvas_config", "tracks", "materials"]
            missing = [k for k in required_keys if k not in data]
            detail["schema_version"] = data.get("version") or data.get("new_version")
            detail["missing_keys"] = missing
            detail["template_compatible"] = not missing
        else:
            detail["note"] = (
                "剪映 12.x 保存后会对 draft_content.json 加密；本 MCP 托管工程采用独立明文 JSON 状态，"
                "可随时重新编译同步草稿，避免加密草稿无法二次编辑的问题。"
            )
        summary["target_draft"] = detail

    return summary
