"""多版本方案管理模块（A/B/C 独立分支、按镜头对比、选定切换与基线恢复，V3.2 第 11 项）。

核心能力：
1. create_project_variant：从一个项目基线分出独立版本 A/B/C（如 var_A / var_B / var_C），
   复用同一份原始素材路径引用（零媒体拷贝），独立保存节点与画布状态。
2. 编辑任一版本（如 B）完全不影响 A、C 与原基线。
3. compare_project_variants：按镜头/轨道逐项对比多个版本的源素材、入出点、帧长、特效、字幕与音频差异。
4. select_project_variant：预览或将选定版本提升为当前主工程（自动保留原基线快照以便随时回滚）。
5. restore_variant_baseline：一键恢复回分叉时的原始基线。
"""

from __future__ import annotations

import copy
import json
import re
import uuid
from pathlib import Path
from typing import Any

from . import engine, timecode


def _variants_root(project_id: str) -> Path:
    d = engine.PROJECTS_DIR / ".variants" / engine.digest(project_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _manifest_file(project_id: str) -> Path:
    return _variants_root(project_id) / "manifest.json"


def _load_manifest(project_id: str) -> dict[str, Any]:
    mf = _manifest_file(project_id)
    if mf.is_file():
        return json.loads(mf.read_text(encoding="utf-8"))
    return {"project_id": project_id, "baseline": None, "variants": {}}


def _save_manifest(project_id: str, manifest: dict[str, Any]) -> None:
    target = _manifest_file(project_id)
    tmp = target.with_suffix("."+uuid.uuid4().hex+".tmp")
    try:
        tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
        tmp.replace(target)
        if json.loads(target.read_bytes()) != manifest:
            raise OSError("版本清单写入校验失败")
    finally:
        tmp.unlink(missing_ok=True)


def _clean_variant_name(name: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fff]", "_", (name or "").strip())
    if not clean or len(clean) > 48:
        raise ValueError("版本名称需为 1-48 位字母/数字/中文/下划线/短横线")
    return clean


def create_project_variant(
    project_id: str,
    variant_name: str,
    note: str = "",
    from_variant: str | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """从主工程基线（或指定版本）分出独立可编辑版本方案，共享原始素材引用，零素材拷贝。"""
    pid = engine.load_project(project_id)["project_id"]
    with engine.project_guard(pid):
        return _create_variant(pid,variant_name,note,from_variant,overwrite)


def _check_source(proj):
    from . import sync_guard
    pid = proj["project_id"]
    if not proj.get("last_synced_draft") and not sync_guard._baseline_file(pid).exists():
        return
    preview = sync_guard.preview_draft_sync(pid)
    if (preview.get("missing_source_baselines") or preview.get("changed_sources")
            or preview.get("user_changes") or preview.get("sync_mode") in ("blocked","recovery_required")
            or preview.get("project_revision") != engine.revision(proj)
            or (preview.get("conflicts") and not preview.get("can_fork_managed"))):
        raise ValueError("先核对并回填原工程手改，再创建版本")


def _create_variant(project_id,variant_name,note,from_variant,overwrite):
    base_proj = engine.load_project(project_id)
    _check_source(base_proj)
    vname = _clean_variant_name(variant_name)
    manifest = _load_manifest(project_id)

    # 首次分叉时锁定原始基线快照
    if manifest.get("baseline") is None:
        base_snap = copy.deepcopy(dict(base_proj))
        base_file = _variants_root(project_id) / "baseline.json"
        base_file.write_text(json.dumps(base_snap, ensure_ascii=False, indent=2), encoding="utf-8")
        manifest["baseline"] = {
            "revision": engine.revision(base_proj),
            "created_at": engine._now_iso(),
            "file": str(base_file),
            "node_count": len(base_proj.get("nodes", [])),
        }

    if from_variant:
        src_entry = manifest["variants"].get(_clean_variant_name(from_variant))
        if not src_entry:
            raise KeyError(f"未找到源版本: {from_variant}")
        src_proj = engine.load_project(src_entry["variant_project_id"])
        _check_source(src_proj)
    else:
        src_proj = base_proj

    var_pid = f"{base_proj['project_id']}__var_{vname}"
    var_file = engine._project_file(var_pid)
    if var_file.exists() and not overwrite:
        raise FileExistsError(f"版本方案 '{vname}' 已存在（{var_pid}），如需重建请传 overwrite=True")

    var_proj = copy.deepcopy(dict(src_proj))
    var_proj["project_id"] = var_pid
    var_proj["name"] = f"{base_proj['name']}_{vname}"
    var_proj["parent_project_id"] = base_proj["project_id"]
    var_proj["variant_name"] = vname
    var_proj["variant_note"] = note
    var_proj["last_synced_draft"] = None
    for field in ("revision_receipts","plan_receipts","active_variant"):
        var_proj.pop(field,None)
    var_proj["created_at"] = engine._now_iso()
    var_proj["updated_at"] = engine._now_iso()
    from . import sync_guard
    with engine.project_guard(var_pid):
        if var_file.exists():
            current = engine.load_project(var_pid)
            if (not overwrite or current.get("last_synced_draft") or current.get("parent_project_id")!=project_id
                    or current.get("variant_name")!=vname or var_pid==src_proj["project_id"]):
                raise ValueError("已有版本正在追踪或不可覆盖")
        if sync_guard._baseline_file(var_pid).exists():raise ValueError("版本已有草稿基线，不能重置")
        engine.save_project(var_proj,_locked=True)

    manifest["variants"][vname] = {
        "variant_name": vname,
        "variant_project_id": var_pid,
        "note": note,
        "created_at": engine._now_iso(),
        "source_revision": engine.revision(src_proj),
    }
    _save_manifest(project_id, manifest)

    shared_media = sorted({n["file_path"] for n in var_proj.get("nodes", []) if n.get("file_path")})
    return {
        "project_id": project_id,
        "variant_name": vname,
        "variant_project_id": var_pid,
        "baseline_revision": manifest["baseline"]["revision"],
        "variant_revision": engine.revision(var_proj),
        "node_count": len(var_proj.get("nodes", [])),
        "shared_media_count": len(shared_media),
        "note": "该版本为完全独立托管工程，可直接对其调用全部剪辑/预览/同步工具，修改不会影响基线或其他版本。",
    }


def list_project_variants(project_id: str) -> dict[str, Any]:
    """列出主工程的基线与全部 A/B/C 版本方案及当前 revision。"""
    base_proj = engine.load_project(project_id)
    manifest = _load_manifest(project_id)
    items: list[dict[str, Any]] = []
    for vname, info in manifest.get("variants", {}).items():
        vpid = info["variant_project_id"]
        exists = engine._project_file(vpid).is_file()
        cur_rev = None
        ncount = None
        if exists:
            vp = engine.load_project(vpid)
            cur_rev = engine.revision(vp)
            ncount = len(vp.get("nodes", []))
        items.append({
            **info,
            "exists": exists,
            "current_revision": cur_rev,
            "node_count": ncount,
        })
    return {
        "project_id": project_id,
        "active_revision": engine.revision(base_proj),
        "baseline": manifest.get("baseline"),
        "variants": items,
        "variant_count": len(items),
    }


def _shot_summary(proj: dict[str, Any]) -> list[dict[str, Any]]:
    fps = timecode.project_fps_fraction(proj)
    out = []
    for n in sorted(proj.get("nodes", []), key=lambda x: (x["track_type"], x["track_name"], float(x["start_sec"]))):
        out.append({
            "node_id": n["node_id"],
            "track_type": n["track_type"],
            "track_name": n["track_name"],
            "label": n.get("label"),
            "file_path": n.get("file_path"),
            "text": n.get("text"),
            "start_sec": n["start_sec"],
            "duration_sec": n["duration_sec"],
            "start_frame": n.get("start_frame") if n.get("start_frame") is not None else timecode.sec_to_frame(float(n["start_sec"]), fps),
            "source_start_sec": n.get("source_start_sec"),
            "source_start_frame": n.get("source_start_frame"),
            "speed": n.get("speed"),
            "filter_name": n.get("filter_name"),
            "transition_name": n.get("transition_name"),
            "color_adjust": n.get("color_adjust"),
        })
    return out


def compare_project_variants(
    project_id: str,
    variant_names: list[str] | None = None,
    include_baseline: bool = True,
) -> dict[str, Any]:
    """按镜头与轨道逐项对比 A/B/C 版本与基线的差异，核验共同素材引用。"""
    manifest = _load_manifest(project_id)
    snapshots: dict[str, dict[str, Any]] = {}

    if include_baseline and manifest.get("baseline") and Path(manifest["baseline"]["file"]).is_file():
        snapshots["baseline"] = json.loads(Path(manifest["baseline"]["file"]).read_text(encoding="utf-8"))
    else:
        snapshots["active"] = dict(engine.load_project(project_id))

    chosen = variant_names or list(manifest.get("variants", {}).keys())
    for vn in chosen:
        c_vn = _clean_variant_name(vn)
        info = manifest.get("variants", {}).get(c_vn)
        if not info:
            raise KeyError(f"未找到版本: {vn}")
        snapshots[c_vn] = dict(engine.load_project(info["variant_project_id"]))

    ref_key = "baseline" if "baseline" in snapshots else "active"
    ref_nodes = {s["node_id"]: s for s in _shot_summary(snapshots[ref_key])}
    all_media_sets = [
        {n["file_path"] for n in p.get("nodes", []) if n.get("file_path")}
        for p in snapshots.values()
    ]
    common_media = sorted(set.intersection(*all_media_sets)) if all_media_sets else []

    per_variant_diff: dict[str, Any] = {}
    for label, proj in snapshots.items():
        if label == ref_key:
            continue
        cur_nodes = {s["node_id"]: s for s in _shot_summary(proj)}
        added = [s for nid, s in cur_nodes.items() if nid not in ref_nodes]
        removed = [s for nid, s in ref_nodes.items() if nid not in cur_nodes]
        modified: list[dict[str, Any]] = []
        for nid, cur in cur_nodes.items():
            if nid in ref_nodes and cur != ref_nodes[nid]:
                diff_fields = {k: {"before": ref_nodes[nid][k], "after": cur[k]} for k in cur if cur[k] != ref_nodes[nid].get(k)}
                modified.append({"node_id": nid, "track_type": cur["track_type"], "track_name": cur["track_name"], "fields": diff_fields})
        total_dur = max((float(n["start_sec"]) + float(n["duration_sec"]) for n in proj.get("nodes", [])), default=0.0)
        per_variant_diff[label] = {
            "revision": engine.revision(proj),
            "node_count": len(proj.get("nodes", [])),
            "total_duration_sec": round(total_dur, 4),
            "added_shots": added,
            "removed_shots": removed,
            "modified_shots": modified,
        }

    return {
        "project_id": project_id,
        "reference": ref_key,
        "compared_variants": [k for k in snapshots if k != ref_key],
        "common_media_references": common_media,
        "diffs": per_variant_diff,
    }


def select_project_variant(
    project_id: str,
    variant_name: str,
    commit: bool = False,
) -> dict[str, Any]:
    """将选定版本方案应用到主工程（默认预览；提交后可继续编辑，且随时可用 restore_variant_baseline 恢复基线）。"""
    vname = _clean_variant_name(variant_name)
    manifest = _load_manifest(project_id)
    info = manifest.get("variants", {}).get(vname)
    if not info:
        raise KeyError(f"未找到版本: {variant_name}")

    base_proj = engine.load_project(project_id)
    var_proj = engine.load_project(info["variant_project_id"])
    before_rev = engine.revision(base_proj)
    target_rev = engine.revision(var_proj)

    if not commit:
        return {
            "status": "preview",
            "project_id": project_id,
            "selected_variant": vname,
            "before_revision": before_rev,
            "target_revision": target_rev,
            "target_node_count": len(var_proj.get("nodes", [])),
        }

    for k in ("nodes", "width", "height", "fps"):
        if k in var_proj:
            base_proj[k] = copy.deepcopy(var_proj[k])
    if "fps_rational" in var_proj:
        base_proj["fps_rational"] = copy.deepcopy(var_proj["fps_rational"])
    else:
        base_proj.pop("fps_rational", None)
    base_proj["active_variant"] = vname
    engine.save_project(base_proj, expected_revision=before_rev)

    return {
        "status": "selected",
        "project_id": project_id,
        "selected_variant": vname,
        "before_revision": before_rev,
        "after_revision": engine.revision(base_proj),
        "baseline_available": bool(manifest.get("baseline")),
        "note": "已应用选定版本，可继续修改，并可随时调用 restore_variant_baseline 恢复原基线。",
    }


def restore_variant_baseline(project_id: str, commit: bool = False) -> dict[str, Any]:
    """恢复主工程至多版本分叉时的原始基线（不影响已存在的 A/B/C 版本文件）。"""
    manifest = _load_manifest(project_id)
    binfo = manifest.get("baseline")
    if not binfo or not Path(binfo["file"]).is_file():
        raise FileNotFoundError(f"工程 {project_id} 尚未建立多版本基线快照")

    base_snap = json.loads(Path(binfo["file"]).read_text(encoding="utf-8"))
    proj = engine.load_project(project_id)
    before_rev = engine.revision(proj)

    if not commit:
        return {
            "status": "preview",
            "project_id": project_id,
            "before_revision": before_rev,
            "baseline_revision": binfo["revision"],
            "baseline_node_count": len(base_snap.get("nodes", [])),
        }

    for k in ("nodes", "width", "height", "fps"):
        if k in base_snap:
            proj[k] = copy.deepcopy(base_snap[k])
    if "fps_rational" in base_snap:
        proj["fps_rational"] = copy.deepcopy(base_snap["fps_rational"])
    else:
        proj.pop("fps_rational", None)
    proj["active_variant"] = "baseline"
    engine.save_project(proj, expected_revision=before_rev)

    return {
        "status": "restored",
        "project_id": project_id,
        "before_revision": before_rev,
        "after_revision": engine.revision(proj),
        "baseline_revision": binfo["revision"],
    }
