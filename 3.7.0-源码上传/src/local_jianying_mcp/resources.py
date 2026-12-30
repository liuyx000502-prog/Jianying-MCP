"""V2.4 resource preflight, isolated probe draft preparation, and download verification.

All probe drafts are strictly isolated from user projects and existing formal drafts.
Never auto-clicks Jianying UI, never triggers paid AI or official MCP, never leaks signed URLs.
"""
from __future__ import annotations

import ctypes
import math
import os
import secrets
import struct
import subprocess
import wave
from collections import Counter
from pathlib import Path
from typing import Any

from . import catalog, engine, client_assets

PANEL_HINTS = {
    "flower": "文本 -> 花字",
    "bubble": "文本 -> 气泡",
    "font": "文本 -> 字体",
    "text_animation": "文本 -> 动画",
    "text_intro": "文本 -> 动画 -> 入场",
    "text_outro": "文本 -> 动画 -> 出场",
    "text_loop": "文本 -> 动画 -> 循环",
    "text_caption":"字幕 -> 字幕动画",
    "text_template": "文本 -> 文字模板",
    "subtitle_template": "文本 -> 字幕模板",
    "video_animation": "画面 -> 动画",
    "video_intro": "画面 -> 动画 -> 入场",
    "video_outro": "画面 -> 动画 -> 出场",
    "video_group": "画面 -> 动画 -> 组合",
    "transition": "转场",
    "filter": "滤镜",
    "scene_effect": "特效 -> 画面特效",
    "character_effect": "特效 -> 人物特效",
    "sticker": "贴纸",
    "mask": "画面 -> 蒙版",
    "audio_effect": "音频 -> 变声/音效",
    "tone_effect": "音频 -> 音色",
}

OBSERVED_ISSUE_POLICIES: dict[str, tuple[bool, str]] = {
    "not_logged_in": (True, "检测到客户端未登录提示：已停止该下载操作，请用户在剪映客户端正常登录后再试，禁止抓取凭证或绕过登录"),
    "vip_expired": (True, "剪映提示会员已失效，该会员资源当前不可用。停止下载、应用与重试，请确认账号权益。"),
    "vip_required": (True, "检测到会员/SVIP授权提示：已停止操作，请确认当前账号具备对应会员权益，禁止绕过授权"),
    "paid_prompt": (True, "检测到单点付费/购买积分提示：已立即停止操作，严格遵守零积分与零付费边界"),
    "timeout": (False, "客户端下载超时：请检查网络连接并在隔离试样草稿中重试，或改用预检给出的同分类已下载替代项"),
    "network_unavailable": (False, "客户端网络不可用：本地无法拉取未缓存资源，请恢复联网刷新面板或改用本地 valid_payload 替代项"),
    "user_switched_window": (True, "检测到用户切换窗口导致上下文丢失：已禁止任何界面操作，请回到隔离试样草稿确认上下文"),
}


def _list_visible_windows() -> tuple[int, list[dict[str, Any]]]:
    """Read-only Win32 top-level window enumeration with owning executable check (no clicks, no UI mutation)."""
    if os.name != "nt":
        return 0, []
    try:
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        user32.GetForegroundWindow.argtypes = []
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetClassNameW.restype = ctypes.c_int
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        fg_hwnd = int(user32.GetForegroundWindow() or 0)
        windows: list[dict[str, Any]] = []
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

        def _proc_name(hwnd: int) -> str:
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if not pid.value:
                return ""
            hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
            if not hproc:
                return ""
            try:
                buf = ctypes.create_unicode_buffer(520)
                sz = wintypes.DWORD(520)
                if kernel32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(sz)):
                    return Path(buf.value).name
                return ""
            finally:
                kernel32.CloseHandle(hproc)

        @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        def _enum_cb(hwnd, _lparam):
            h = int(hwnd or 0)
            if not h or not user32.IsWindowVisible(h):
                return True
            cls_buf = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(h, cls_buf, 256)
            length = int(user32.GetWindowTextLengthW(h) or 0)
            title_buf = ctypes.create_unicode_buffer(max(length + 2, 2))
            if length > 0:
                user32.GetWindowTextW(h, title_buf, length + 2)
            cls_name = cls_buf.value.strip()
            title = title_buf.value.strip()
            if cls_name or title:
                windows.append(
                    {
                        "hwnd": h,
                        "class_name": cls_name,
                        "title": title,
                        "process_name": _proc_name(h),
                    }
                )
            return True

        user32.EnumWindows(_enum_cb, 0)
        return fg_hwnd, windows
    except Exception:
        return 0, []


def _is_jianying_main_window(w: dict[str, Any]) -> bool:
    cls_low = (w.get("class_name") or "").lower()
    if "tooltip" in cls_low or "popup" in cls_low:
        return False
    proc_low = (w.get("process_name") or "").lower()
    if proc_low:
        return proc_low == "jianyingpro.exe"
    # Fallback when process_name is omitted (e.g. unit-test mocks): require Qt/QQuickWindow class, never Chrome/Explorer.
    title_low = (w.get("title") or "").lower()
    is_qt = cls_low.startswith(("qquickwindow", "qt"))
    return is_qt and ("剪映" in title_low or "jianying" in title_low)


def inspect_jianying_window_context(expected_draft_name: str | None = None) -> dict[str, Any]:
    """Inspect current Jianying Qt/QML window state before any resource download flow.

    Enforces: never click without confirmed window, draft name, selected clip type, panel, and card.
    """
    fg_hwnd, windows = _list_visible_windows()
    jy_wins = [w for w in windows if _is_jianying_main_window(w)]
    jy_wins.sort(key=lambda w: (w.get("class_name") != "QQuickWindow", w.get("title") in ("JianyingPro", "")))
    if not jy_wins:
        return {
            "jianying_running": False,
            "foreground_is_jianying": False,
            "user_switched_window": False,
            "window_class": None,
            "window_title": None,
            "context_status": "not_running",
            "context_confirmed": False,
            "allow_auto_click": False,
            "auto_click_performed": False,
            "safety_reason": "当前未检测到已打开的剪映专业版可见窗口，禁止自动点击，需打开新建隔离试样草稿后操作",
        }

    fg_jy = next((w for w in jy_wins if w["hwnd"] == fg_hwnd), None)
    primary = fg_jy or jy_wins[0]
    foreground_is_jy = fg_jy is not None
    user_switched = not foreground_is_jy
    title = primary["title"]
    wclass = primary["class_name"]

    if user_switched:
        status = "user_switched_window"
        reason = "检测到用户已切换到非剪映前台窗口，上下文无法确认，严格禁止自动点击"
    elif expected_draft_name and expected_draft_name not in title and title not in ("剪映专业版", "JianyingPro"):
        status = "other_draft_active"
        reason = f"当前剪映窗口标题为「{title}」，并非目标隔离试样草稿「{expected_draft_name}」，严禁触碰用户当前窗口"
    else:
        status = "qml_inner_context_unverified"
        reason = (
            f"剪映顶层窗口为 {wclass or 'Qt/QML'}（标题：{title or '无'}），内部选中片段类型、面板与卡片无法无损确证，"
            "已禁止盲点坐标并启用安全人工协助"
        )

    return {
        "jianying_running": True,
        "foreground_is_jianying": foreground_is_jy,
        "user_switched_window": user_switched,
        "window_class": wclass,
        "window_title": title,
        "context_status": status,
        "context_confirmed": False,
        "allow_auto_click": False,
        "auto_click_performed": False,
        "safety_reason": reason,
    }


def _lookup_node_resource(category: str, value: Any, rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Resolve a single resource reference strictly within its declared category."""
    rid_q: str | None = None
    eid_q: str | None = None
    name_q: str | None = None

    if isinstance(value, dict):
        rid_q = str(value.get("resource_id") or "")
        eid_q = str(value.get("effect_id") or "")
    else:
        sval = str(value)
        if sval.isdecimal():
            rid_q = sval
        else:
            name_q = sval

    if name_q and name_q.startswith("jy34:"):
        from . import online,dynamic
        parts=name_q.split(":")
        if len(parts)!=3 or parts[1]!=category:
            return dict(found=False,ambiguous=False,name=name_q,resource_id="",effect_id="",
                source="selected",resource_status="invalid_dynamic_ref",compilable=False,downloaded=False,
                client_verified=False,is_vip=None,cache_reason="动态资源引用格式无效或分类不匹配")
        _,slot,rid=parts
        try:
            d=dynamic.get(online.kind(slot),rid)
        except (ValueError,OSError) as exc:
            return dict(found=False,ambiguous=False,name=name_q,resource_id=rid,effect_id="",
                source="selected",resource_status="missing_selected_package",compilable=False,downloaded=False,
                client_verified=False,is_vip=None,cache_reason=str(exc))
        return dict(found=True,ambiguous=False,name=d["title"],resource_id=rid,effect_id=d["effect_id"],
            source="selected",resource_status="valid_payload",compilable=True,downloaded=True,client_verified=False,
            is_vip=d["is_vip"],cache_reason="正常取得单项包，未确认呈现")
    matches: list[dict[str, Any]] = []
    for r in rows:
        if r["category"] != category:
            continue
        if isinstance(value, dict):
            if (rid_q or eid_q) and (not rid_q or r["resource_id"]==rid_q) and (not eid_q or r.get("effect_id")==eid_q):
                matches.append(r)
        elif rid_q:
            if r["resource_id"] == rid_q or r.get("effect_id") == rid_q:
                matches.append(r)
        elif name_q:
            if name_q in (r["name"], r.get("panel_title", "")):
                matches.append(r)

    if category=="sticker" and rid_q:
        from .online import selected
        if selected("sticker",rid_q):
            return dict(found=True,ambiguous=False,name="独立贴纸",resource_id=rid_q,effect_id="",is_vip=None,
                source="selected",resource_status="valid_payload",compilable=True,downloaded=True,client_verified=False,
                cache_reason="本机按需取得的贴纸包；未证明客户端呈现")
    if not matches and name_q and category in engine.ASSET_ENUM_MAP:
        enum_val = engine._resolve_enum(engine.ASSET_ENUM_MAP[category], name_q)
        if enum_val is not None:
            for r in rows:
                if r["category"] == category and r["name"] == enum_val.name:
                    matches.append(r)
                    break

    if not matches:
        # Check if user accidentally referenced a name that only exists in ANOTHER category.
        wrong_cats = sorted(
            {
                r["category"]
                for r in rows
                if r["category"] != category
                and (
                    (name_q and name_q in (r["name"], r.get("panel_title", "")))
                    or (rid_q and rid_q in (r["resource_id"], r.get("effect_id", "")))
                )
            }
        )
        return {
            "found": False,
            "resource_status": "not_found",
            "compilable": False,
            "downloaded": False,
            "client_verified": False,
            "wrong_category_hits": wrong_cats,
            "cache_reason": (
                f"在分类 {category} 中未找到，但在其他分类 {wrong_cats} 中存在同名/同号项（禁止跨类混用）"
                if wrong_cats
                else f"在分类 {category} 中未找到匹配资源"
            ),
            "name": name_q or "",
            "resource_id": rid_q or "",
            "effect_id": eid_q or "",
            "is_vip": None,
        }

    if len(matches) > 1:
        return {
            "found": True,
            "ambiguous": True,
            "resource_status": "unknown",
            "compilable": False,
            "downloaded": False,
            "client_verified": False,
            "cache_reason": f"分类 {category} 存在 {len(matches)} 条重名匹配，请改用精确 resource_id",
            "name": name_q or matches[0]["name"],
            "resource_id": rid_q or "",
            "effect_id": eid_q or "",
            "is_vip": None,
        }

    m = matches[0]
    return {
        "found": True,
        "ambiguous": False,
        "name": m["name"],
        "resource_id": m["resource_id"],
        "effect_id": m.get("effect_id", ""),
        "is_vip": m.get("is_vip"),
        "source": m.get("source"),
        "resource_status": m.get("resource_status", "unknown"),
        "compilable": bool(m.get("compilable")),
        "downloaded": bool(m.get("downloaded")),
        "client_verified": False,
        "cache_reason": m.get("cache_reason", ""),
    }


def _iter_node_resource_refs(node: dict[str, Any]):
    ttype = node.get("track_type")
    if ttype=="sticker" and node.get("resource_id"):yield "resource_id","sticker",{"resource_id":node["resource_id"]}
    if ttype == "video":
        mapping = [
            ("transition_name", "transition"),
            ("intro_animation", "video_intro"),
            ("outro_animation", "video_outro"),
            ("group_animation", "video_group"),
            ("filter_name", "filter"),
            ("mix_mode", "mix_mode"),
        ]
        for field, cat in mapping:
            if node.get(field):
                yield field, cat, node[field]
        mask = node.get("mask")
        if isinstance(mask, dict) and mask.get("type"):
            yield "mask.type", "mask", mask["type"]
        for idx, eff in enumerate(node.get("effects") or []):
            if isinstance(eff, str) and eff.strip():
                yield f"effects[{idx}]", "scene_effect", eff.strip()
                continue
            if not isinstance(eff, dict) or not eff.get("name"):
                continue
            eff_kind = eff.get("kind") or eff.get("type") or "scene"
            ecat = "character_effect" if eff_kind == "character" else "scene_effect"
            yield f"effects[{idx}].name", ecat, eff["name"]
    elif ttype == "text":
        mapping = [
            ("flower", "flower"),
            ("bubble", "bubble"),
            ("font_name", "font"),
            ("intro_animation", "text_intro"),
            ("outro_animation", "text_outro"),
            ("loop_animation", "text_loop"),
            ("caption_animation","text_caption"),
        ]
        for field, cat in mapping:
            if node.get(field):
                yield field, cat, node[field]
    elif ttype == "audio":
        for field, cat in (("audio_effect", "audio_effect"), ("tone_effect", "tone_effect")):
            if node.get(field):
                yield field, cat, node[field]


def preflight_project_resources(
    project_id: str,
    refresh: bool = False,
    max_alternatives: int = 3,
) -> dict[str, Any]:
    """Preflight all native resources referenced by a managed project.

    Strictly separates searchable / compilable / downloaded / client_verified,
    lists affected nodes, and suggests same-category downloaded alternatives only.
    """
    project = engine.load_project(project_id)
    rows, scope = catalog._current_index(refresh=refresh)

    downloaded_by_cat: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        if r.get("downloaded") and r.get("compilable"):
            downloaded_by_cat.setdefault(r["category"], []).append(r)

    references: list[dict[str, Any]] = []
    missing_or_unready: list[dict[str, Any]] = []
    status_counter: Counter[str] = Counter()

    for node in project.get("nodes", []):
        nid = node["node_id"]
        tname = node.get("track_name", "")
        for field, cat, val in _iter_node_resource_refs(node):
            # Mask & mix_mode are built-in engine params, not cached effect packs; still report accurately.
            info = _lookup_node_resource(cat, val, rows)
            entry = {
                "node_id": nid,
                "track_name": tname,
                "field": field,
                "category": cat,
                "query_value": val,
                "name": info.get("name", ""),
                "resource_id": info.get("resource_id", ""),
                "effect_id": info.get("effect_id", ""),
                "is_vip": info.get("is_vip"),
                "resource_status": info["resource_status"],
                "compilable": info["compilable"],
                "downloaded": info["downloaded"],
                "client_verified": False,
                "cache_reason": info.get("cache_reason", ""),
            }
            if info.get("wrong_category_hits"):
                entry["wrong_category_hits"] = info["wrong_category_hits"]
            references.append(entry)
            status_counter[entry["resource_status"]] += 1

            is_builtin_no_cache = cat in ("mask", "mix_mode") and info["found"] and info["compilable"]
            if not info["downloaded"] and not is_builtin_no_cache:
                alts = [
                    {
                        "name": a["name"],
                        "resource_id": a["resource_id"],
                        "effect_id": a.get("effect_id", ""),
                        "is_vip": a.get("is_vip"),
                        "resource_status": a["resource_status"],
                    }
                    for a in downloaded_by_cat.get(cat, [])
                    if a["resource_id"] != info.get("resource_id")
                ][: max(0, min(int(max_alternatives), 10))]
                item_warn = dict(entry)
                item_warn["alternatives"] = alts
                item_warn["panel_hint"] = PANEL_HINTS.get(cat, cat)
                missing_or_unready.append(item_warn)

    ready_for_compile = all(r["compilable"] for r in references)
    return {
        "project_id": project["project_id"],
        "project_name": project["name"],
        "scope": scope,
        "total_references": len(references),
        "status_counts": dict(status_counter),
        "all_downloaded": len(missing_or_unready) == 0,
        "ready_for_draft_compile": ready_for_compile,
        "client_verified": False,
        "account_verified": False,
        "missing_or_unready": missing_or_unready,
        "references": references,
    }


def _make_probe_video(dest: Path, width: int = 360, height: int = 640, duration_sec: float = 2.0) -> Path:
    ffmpeg = engine.get_ffmpeg_path()
    if not ffmpeg:
        raise RuntimeError("未找到 FFmpeg，无法生成隔离试样媒体")
    cmd = [
        ffmpeg,
        "-y",
        "-nostdin",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size={width}x{height}:rate=30:duration={duration_sec}",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        str(dest),
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode != 0 or not dest.is_file():
        raise RuntimeError(f"生成试样视频失败: {proc.stderr.strip()}")
    return dest


def _make_probe_wav(dest: Path, duration_sec: float = 2.0, sample_rate: int = 16000) -> Path:
    n_frames = int(duration_sec * sample_rate)
    with wave.open(str(dest), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        for i in range(n_frames):
            val = int(1200 * math.sin(2.0 * math.pi * 440.0 * i / sample_rate))
            frames.extend(struct.pack("<h", val))
        wf.writeframes(bytes(frames))
    return dest


def prepare_resource_probe_draft(
    category: str,
    resource_id: str | None = None,
    effect_id: str | None = None,
    name: str | None = None,
    drafts_dir: str | None = None,
    probe_name: str | None = None,
    refresh: bool = False,
    selected_item=None,
) -> dict[str, Any]:
    """Create a dedicated, strictly isolated probe draft for testing/downloading one resource.

    Never modifies user projects or existing drafts; never auto-clicks Jianying UI.
    """
    if category == "all":
        raise ValueError("请指定具体资源分类 category（不能为 all）")

    if selected_item:
        from .dynamic import ref
        res={"found":True,"item":dict(name=ref(category,resource_id),category=category,resource_id=resource_id,
            effect_id=selected_item["effect_id"],is_vip=selected_item["is_vip"],resource_status="valid_payload",downloaded=True,compilable=True)}
    else:
        res = catalog.lookup(category=category, resource_id=resource_id, effect_id=effect_id, name=name, refresh=refresh)
    if not res["found"]:
        if not (name and name.strip() and not resource_id and not effect_id and category in PANEL_HINTS and
                len(name)<=60 and name.isprintable() and "://" not in name):
            raise ValueError("目录未命中，可仅传分类和可见名称创建空白试样")
        res["item"]=dict(category=category,name=name.strip(),resource_id="",effect_id="",is_vip=None,
                         resource_status="not_found",compilable=False,downloaded=False)
    if res.get("ambiguous"):
        raise ValueError("存在重名资源，请提供精确的 resource_id 或 effect_id")

    item = res["item"]
    if not selected_item and item.get("is_vip") is True:
        from .dynamic import legacy_rights
        legacy_rights(category,str(item.get("resource_id") or ""))
    if item.get("source")=="selected":raise ValueError("动态素材请改用 probe_online_resource，禁止按显示名调用静态写入器")
    if item.get("expired"):
        raise ValueError("该资源已标记为过期，请在剪映客户端刷新素材面板后再核查")

    target_root = engine.detect_jianying_drafts_dir(drafts_dir)
    if not target_root:
        raise FileNotFoundError("未找到剪映草稿目录，请通过 drafts_dir 或 LOCAL_JIANYING_DRAFTS_DIR 指定")
    target_root.mkdir(parents=True, exist_ok=True)

    if item.get("source")=="disk_only":
        raise ValueError("缓存缺少分类，请核对面板后先标注")
    base_name=engine._sanitize_name(probe_name or f"JY{secrets.randbelow(10**10):010d}")
    draft_name = base_name
    ver = 2
    while (target_root / draft_name).exists() or (engine.BASE_DIR/"probes"/draft_name).exists():
        draft_name = f"{base_name}_v{ver:02d}"
        ver += 1

    # Store generated probe carrier media outside target_root so Jianying's drafts folder stays clean.
    probe_assets_dir = engine.BASE_DIR / "probes" / draft_name
    probe_assets_dir.mkdir(parents=True, exist_ok=True)

    is_compilable = bool(item.get("compilable")) and (category!="sticker" or bool(item.get("resource_id")))
    trial_write_mode = "native_param_written" if is_compilable else "carrier_clip_for_client_download"

    probe_project: dict[str, Any] = {
        "project_id": draft_name,
        "name": draft_name,
        "width": 1080,
        "height": 1920,
        "fps": 30,
        "nodes": [],
    }

    if category in (
        "flower",
        "bubble",
        "font",
        "text_intro",
        "text_outro",
        "text_loop","text_caption",
        "text_animation",
        "text_template",
        "subtitle_template",
    ):
        tnode: dict[str, Any] = {
            "node_id": "txt_probe01",
            "track_type": "text",
            "track_name": "text_title",
            "label": "资源试样文字",
            "text": "春风拂面 2026" if selected_item else f"试样 {item['name']}",
            "flower": (
                {"effect_id": item["effect_id"], "resource_id": item["resource_id"]}
                if (category == "flower" and is_compilable)
                else None
            ),
            "bubble": (
                {"effect_id": item["effect_id"], "resource_id": item["resource_id"]}
                if (category == "bubble" and is_compilable)
                else None
            ),
            "start_sec": 0.0,
            "duration_sec": 3.0,
            "font_name": item["name"] if (category == "font" and is_compilable) else None,
            "font_size": 10.0,
            "color_hex": "#FFFFFF",
            "bold": False,
            "italic": False,
            "align": 1,
            "border_color_hex": "#000000",
            "border_width": 40.0,
            "background": None,
            "shadow": None,
            "intro_animation": item["name"] if (category == "text_intro" and is_compilable) else None,
            "intro_duration_sec": 0.5 if (category == "text_intro" and is_compilable) else None,
            "outro_animation": item["name"] if (category == "text_outro" and is_compilable) else None,
            "outro_duration_sec": 0.5 if (category == "text_outro" and is_compilable) else None,
            "caption_animation":item["name"] if category=="text_caption" and is_compilable else None,
            "loop_animation": item["name"] if (category == "text_loop" and is_compilable) else None,
            "transform_x": 0.0,
            "transform_y": 0.0,
            "scale_x": 1.0,
            "scale_y": 1.0,
            "auto_wrapping": True,
        }
        probe_project["nodes"].append(tnode)
        clip_type_hint = "文字片段（文字 · 主标题）"
    elif category in ("audio_effect", "tone_effect"):
        wav_path = _make_probe_wav(probe_assets_dir / "probe_audio.wav", duration_sec=2.0)
        anode: dict[str, Any] = {
            "node_id": "aud_probe01",
            "track_type": "audio",
            "track_name": "audio_voice",
            "label": "资源试样音频",
            "file_path": str(wav_path.resolve()),
            "start_sec": 0.0,
            "duration_sec": 2.0,
            "source_start_sec": 0.0,
            "speed": 1.0,
            "volume": 1.0,
            "fade_in_sec": 0.0,
            "fade_out_sec": 0.0,
            "audio_effect": item["name"] if (category == "audio_effect" and is_compilable) else None,
            "tone_effect": item["name"] if (category == "tone_effect" and is_compilable) else None,
            "volume_keyframes": [],
        }
        probe_project["nodes"].append(anode)
        clip_type_hint = "音频片段（声音 · 旁白）"
    else:
        mp4_path = _make_probe_video(probe_assets_dir / "probe_video.mp4", duration_sec=2.5)
        vnode: dict[str, Any] = {
            "node_id": "vid_probe01",
            "track_type": "video",
            "track_name": "video_main",
            "label": "资源试样画面",
            "file_path": str(mp4_path.resolve()),
            "media_type": "video",
            "start_sec": 0.0,
            "duration_sec": 2.5,
            "source_start_sec": 0.0,
            "speed": 1.0,
            "volume": 0.0,
            "scale_x": 1.0,
            "scale_y": 1.0,
            "transform_x": 0.0,
            "transform_y": 0.0,
            "rotation": 0.0,
            "alpha": 1.0,
            "flip_horizontal": False,
            "flip_vertical": False,
            "transition_name": item["name"] if (category == "transition" and is_compilable) else None,
            "transition_duration_sec": 0.5,
            "intro_animation": item["name"] if (category == "video_intro" and is_compilable) else None,
            "intro_duration_sec": 0.5 if (category == "video_intro" and is_compilable) else None,
            "outro_animation": item["name"] if (category == "video_outro" and is_compilable) else None,
            "outro_duration_sec": 0.5 if (category == "video_outro" and is_compilable) else None,
            "group_animation": item["name"] if (category == "video_group" and is_compilable) else None,
            "group_duration_sec": 2.0 if (category == "video_group" and is_compilable) else None,
            "filter_name": item["name"] if (category == "filter" and is_compilable) else None,
            "filter_intensity": 80.0,
            "effects": (
                [{"type": "character" if category == "character_effect" else "scene", "name": item["name"]}]
                if (category in ("scene_effect", "character_effect") and is_compilable)
                else []
            ),
            "mask": {"type": item["name"], "size": 0.6} if (category == "mask" and is_compilable) else None,
            "chroma": None,
            "background_filling": None,
            "mix_mode": item["name"] if (category == "mix_mode" and is_compilable) else None,
            "keyframes": [],
        }
        probe_project["nodes"].append(vnode)
        if category == "transition":
            vnode2 = dict(vnode)
            vnode2["node_id"] = "vid_probe02"
            vnode2["start_sec"] = 2.5
            vnode2["transition_name"] = None
            probe_project["nodes"].append(vnode2)
        clip_type_hint = "视频片段（画面 · 主画面）"

    if category=="sticker" and selected_item:
        probe_project["nodes"].append(dict(node_id="stk_probe",track_type="sticker",track_name="装饰",
            start_sec=0,duration_sec=2.5,resource_id=resource_id,selected_online=True))
    warnings = engine._compile(probe_project, target_root, draft_name, isolated_probe=True)
    if selected_item:item["name"]=selected_item["title"]
    draft_path = target_root / draft_name
    client_assets.save_probe(draft_path,probe_assets_dir,item,issued=not probe_name and not selected_item)
    panel_hint = PANEL_HINTS.get(category, category)
    win_ctx = inspect_jianying_window_context(expected_draft_name=draft_name)

    return {
        "isolated": True,
        "touched_user_projects": False,
        "trial_write_mode": trial_write_mode,
        "probe_draft_name": draft_name,
        "probe_draft_path": str(draft_path),
        "probe_assets_dir": str(probe_assets_dir),
        "compile_warnings": warnings,
        "window_context": win_ctx,
        "auto_apply_protection": {
            "isolated_draft_only": True,
            "client_download_auto_applies_to_selected_clip": True,
            "rule": "剪映点击卡片下载箭头时会自动把效果应用到当前选中片段；必须在新建隔离试样草稿中选中试样片段操作，严禁在正式工程窗口执行下载。",
        },
        "resource": {
            "category": item["category"],
            "name": item["name"],
            "resource_id": item["resource_id"],
            "effect_id": item.get("effect_id", ""),
            "is_vip": item.get("is_vip"),
            "resource_status": item.get("resource_status"),
            "downloaded": item.get("downloaded", False),
            "compilable": is_compilable,
            "client_verified": False,
        },
        "manual_assist_steps": [
            f"1. 请在剪映专业版草稿箱中打开专用隔离试样草稿「{draft_name}」（切勿在用户正式工程中测试）。",
            f"2. 确认当前窗口标题与草稿名为「{draft_name}」后，选中时间线上的 {clip_type_hint}（注意点击卡片下载会自动应用到该试样片段）。",
            f"3. 打开面板「{panel_hint}」，定位「{item['name']}」并点击卡片下载/加载（若弹出登录、会员授权或付费提示，请立即停止并传 observed_issue 给 verify_resource_download）。",
            "4. 剪映加载完成后，调用 verify_resource_download 复查本地缓存负载是否完整。",
        ],
    }


def verify_resource_download(
    category: str,
    resource_id: str | None = None,
    effect_id: str | None = None,
    name: str | None = None,
    client_note: str | None = None,
    probe_draft_name: str | None = None,
    observed_issue: str | None = None,
    wait_seconds: float = 0,
) -> dict[str, Any]:
    """Refresh catalog, inspect window/probe draft state, and re-verify valid local cache payload."""
    win_ctx = inspect_jianying_window_context(expected_draft_name=probe_draft_name)
    issue_key = (observed_issue or "").strip() or None
    stop_action = False
    issue_policy_msg = None
    if issue_key:
        if issue_key in OBSERVED_ISSUE_POLICIES:
            stop_action, issue_policy_msg = OBSERVED_ISSUE_POLICIES[issue_key]
        else:
            stop_action = True
            issue_policy_msg = f"已记录客户端异常/提示: {issue_key}"

    probe_draft_state: dict[str, Any] | None = None
    if probe_draft_name:
        manifest=client_assets.probe_info(probe_draft_name)
        if not manifest:
            raise ValueError("不是本机登记的隔离试样，禁止将正式草稿用作下载试样")
        if (manifest["category"]!=category or (resource_id and manifest["rid"] and manifest["rid"]!=resource_id)
            or (effect_id and manifest["eid"] and manifest["eid"]!=effect_id) or (name and name!=manifest["name"])):
            raise ValueError("复查资源与试样不匹配")
        if manifest["rid"]:
            resource_id=manifest["rid"]
            effect_id=manifest["eid"] or None
        elif resource_id or effect_id:
            raise ValueError("仅名称试样不能绑定未确认的编号，请重新创建精确试样")
        else:
            name=manifest["name"]
        dc=Path(manifest["draft"])/"draft_content.json"
        probe_draft_state=dict(probe_draft_name=probe_draft_name,exists=dc.is_file(),
                               isolated_from_formal_projects=True,application_confirmed=False)
        if dc.is_file():
            from .sync_guard import _is_plain_json_draft
            probe_draft_state["draft_format"]="plain_json" if _is_plain_json_draft(dc.parent) else "non_plain"
        else:
            stop_action=True
            issue_policy_msg="试样草稿已不存在"
    res=catalog.lookup(category=category,resource_id=resource_id,effect_id=effect_id,name=name,refresh=True)
    if not stop_action and wait_seconds and not res.get("ambiguous"):
        row=res.get("item") or {}
        rid=row.get("resource_id") or resource_id or ""
        eid=row.get("effect_id") or effect_id or ""
        if (rid or eid) and not row.get("expired") and not row.get("downloaded"):
            client_assets.watch(category,rid,eid,wait_seconds)
            res=catalog.lookup(category=category,resource_id=resource_id,effect_id=effect_id,name=name,refresh=True)
    if not res["found"]:
        return {
            "verified": False,
            "status": "not_found",
            "downloaded": False,
            "client_verified": False,
            "observed_issue": issue_key,
            "stop_further_action": stop_action,
            "hint": issue_policy_msg or "刷新后仍未在本地目录或库中找到该资源；请在剪映客户端正常联网搜索/打开对应面板后再刷新",
            "client_note": client_note,
            "window_context": win_ctx,
            "probe_draft_state": probe_draft_state,
        }
    if res.get("ambiguous"):
        return {
            "verified": False,
            "status": "ambiguous",
            "downloaded": False,
            "client_verified": False,
            "observed_issue": issue_key,
            "stop_further_action": stop_action,
            "hint": issue_policy_msg or "存在重名资源，请改用精确的 resource_id 或 effect_id 复查",
            "client_note": client_note,
            "window_context": win_ctx,
            "probe_draft_state": probe_draft_state,
        }

    item = res["item"]
    downloaded = bool(item.get("downloaded"))
    rstatus = item.get("resource_status", "unknown")
    if issue_policy_msg:
        hint = issue_policy_msg
    elif downloaded:
        hint = "已复查本地缓存目录，存在有效配置与资源负载；实际客户端渲染效果仍需在隔离试样草稿中目视确认"
    elif rstatus == "incomplete":
        hint = f"本地目录存在但下载不完整（{item.get('cache_reason', '')}），请在隔离试样草稿中重新加载"
    elif rstatus == "expired":
        hint = "资源元数据标记已过期，请在剪映客户端刷新素材面板后重新检索"
    else:
        hint = "本地尚未检测到有效负载文件，请确认已在剪映客户端点击下载，且未遇到登录/会员/网络拦截"

    return {
        "verified": downloaded and not stop_action and not item.get("expired"),
        "verification_scope":"cache_payload_only", "render_verified": False,
        "source": item["source"],
        "category_verified":item["source"] not in ("disk_only","local_observation"),
        "status": rstatus,
        "name": item["name"],
        "category": item["category"],
        "resource_id": item["resource_id"],
        "effect_id": item.get("effect_id", ""),
        "is_vip": item.get("is_vip"),
        "searchable": item.get("searchable", True),
        "compilable": item.get("compilable", False),
        "downloaded": downloaded,
        "client_verified": False,
        "cache_reason": item.get("cache_reason", ""),
        "observed_issue": issue_key,
        "stop_further_action": stop_action,
        "hint": hint,
        "client_note": client_note,
        "window_context": win_ctx,
        "probe_draft_state": probe_draft_state,
        "account_verified": False,
    }


def inspect_resource_status(
    category: str,
    resource_id: str | None = None,
    effect_id: str | None = None,
    name: str | None = None,
    allow_remote_preview: bool = False,
    refresh: bool = False,
) -> dict[str, Any]:
    """五态分离核查资源状态（V3.2 第 10 项）：
    明确区分 1) 目录存在、2) 缓存完整、3) 客户端可用估算、4) 账号授权（永不冒充已授权）、5) 实片已渲染；
    对空缓存、失效/过期资源与离线模式给出可解释原因，未经确认绝不付费或自动替换效果。
    """
    cache_root = catalog.get_cache_root()
    cache_dir_exists = cache_root.is_dir()
    cache_empty = True
    if cache_dir_exists:
        try:
            cache_empty = not any(cache_root.iterdir())
        except OSError:
            cache_empty = True

    res = catalog.lookup(category=category, resource_id=resource_id, effect_id=effect_id, name=name, refresh=refresh)
    if not res.get("found"):
        reason = "本地缓存目录为空或未发现该资源" if cache_empty else "在指定分类的本地目录与内置库中未找到匹配项"
        return {
            "category": category,
            "query": {"resource_id": resource_id, "effect_id": effect_id, "name": name},
            "states": {
                "catalog_entry_exists": False,
                "cache_payload_complete": False,
                "client_usable_estimate": False,
                "account_entitlement": "unknown_unverified_in_client",
                "rendered_verified": False,
            },
            "cache_state": "empty_cache" if cache_empty else "not_found",
            "offline_mode": not allow_remote_preview,
            "explanation": reason,
            "auto_paid_or_replaced": False,
            "next_step": "请检查分类与 resource_id，或在联网剪映客户端刷新对应面板后再 refresh=True；未经用户确认不会自动替换或触发付费。",
        }

    if res.get("ambiguous"):
        return {
            "category": category,
            "query": {"resource_id": resource_id, "effect_id": effect_id, "name": name},
            "states": {
                "catalog_entry_exists": True,
                "cache_payload_complete": False,
                "client_usable_estimate": False,
                "account_entitlement": "unknown_unverified_in_client",
                "rendered_verified": False,
            },
            "cache_state": "ambiguous",
            "candidates": [
                {"name": c.get("name"), "resource_id": c.get("resource_id"), "effect_id": c.get("effect_id")}
                for c in (res.get("matches") or [])[:10]
            ],
            "explanation": "存在多个同名候选，请传入精确 resource_id 消除歧义。",
            "auto_paid_or_replaced": False,
        }

    item = res["item"]
    rstatus = item.get("resource_status", "unknown")
    payload_ok = bool(item.get("downloaded")) and rstatus == "valid_payload"
    compilable = bool(item.get("compilable"))
    is_vip = item.get("is_vip")

    preview_info: dict[str, Any] = {"attempted": False, "source": None, "offline_blocked": False}
    try:
        pmeta, pbytes, pmime = catalog.preview_resource(
            category=category,
            resource_id=item.get("resource_id") or resource_id,
            effect_id=item.get("effect_id") or effect_id,
            name=item.get("name") or name,
            allow_remote=allow_remote_preview,
            refresh=False,
        )
        preview_info = {
            "attempted": True,
            "has_image": bool(pbytes),
            "mime_type": pmime,
            "source": pmeta.get("preview_source"),
            "offline_blocked": (not pbytes) and (not allow_remote_preview),
        }
    except Exception as exc:
        preview_info = {"attempted": True, "has_image": False, "error": str(exc)[:200], "offline_blocked": not allow_remote_preview}

    explanations: list[str] = []
    if cache_empty:
        explanations.append("本机剪映缓存目录为空（未下载任何本地缓存实体）")
    if rstatus == "expired":
        explanations.append("资源元数据已标记过期（expired），需在剪映客户端刷新面板")
    elif rstatus == "incomplete":
        explanations.append(f"缓存目录存在但负载残缺（{item.get('cache_reason', 'incomplete')}）")
    elif not payload_ok:
        explanations.append(f"尚未下载有效本地负载（当前状态: {rstatus}）")
    else:
        explanations.append("本地缓存配置与负载文件完整（valid_payload）")

    if not allow_remote_preview and not preview_info.get("has_image"):
        explanations.append("当前处于离线预览模式（allow_remote_preview=False），未访问远程封面")
    if is_vip:
        explanations.append("本地目录标记为 VIP/会员资源；实际账号授权与是否收费以本机剪映客户端登录账号为准，禁止绕过或未经确认付费")

    return {
        "category": item["category"],
        "name": item["name"],
        "resource_id": item.get("resource_id", ""),
        "effect_id": item.get("effect_id", ""),
        "is_vip_catalog_flag": is_vip,
        "states": {
            "catalog_entry_exists": True,
            "cache_payload_complete": payload_ok,
            "client_usable_estimate": bool(compilable and payload_ok),
            "account_entitlement": "vip_flag_verify_in_client" if is_vip else "unknown_verify_in_client",
            "rendered_verified": False,
        },
        "resource_status": rstatus,
        "compilable": compilable,
        "cache_dir_empty": cache_empty,
        "offline_mode": not allow_remote_preview,
        "preview": preview_info,
        "explanation": "；".join(explanations),
        "auto_paid_or_replaced": False,
    }
