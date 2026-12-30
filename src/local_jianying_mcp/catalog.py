"""Read-only local Jianying panel metadata, real cache payload verification, and safe cover preview.

No login data, no raw cached responses, no persisted or leaked signed URLs.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
import urllib.error
import urllib.request
from collections import Counter
from contextlib import closing
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

PANELS = {
    "flower": "flower",
    "flower2": "flower",
    "bubble": "bubble",
    "bubble2": "bubble",
    "fonts": "font",
    "effects2": "scene_effect",
    "transitions": "transition",
    "text": "text_animation",
    "video": "video_animation",
}

TYPES = {
    1: "flower",
    49: "bubble",
    34: "bubble",
    10: "font",
    12: "filter",
    7: "scene_effect",
    19: "transition",
    18: "text_animation",
    13: "video_animation",
    6: "text_template",
    48: "subtitle_template",
    2: "sticker",
    3: "audio_effect",
    97: "mask",
}

TRUSTED_COVER_HOST_SUFFIXES = (
    ".byteeffecttos.com",
    ".byteimg.com",
    ".bytedstatic.com",
    ".bytetos.com",
    ".ibytedtos.com",
    ".capcutstatic.com",
)

MAX_COVER_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 3

PRIMARY_CONFIG_FILENAMES = {
    "config.json",
    "content.json",
}

STYLE_PAYLOAD_JSONS = {
    "effectstyle.json",
    "algorithmconfig.json",
    "mdsp_preset.json",
}

METADATA_ONLY_JSONS = {
    "extra.json",
}

PANEL_TO_LIB_CATEGORIES: dict[str, set[str]] = {
    "transition": {"transition"},
    "font": {"font"},
    "filter": {"filter"},
    "mask": {"mask"},
    "audio_effect": {"audio_effect", "tone_effect"},
    "scene_effect": {"scene_effect", "character_effect"},
    "text_animation": {"text_intro", "text_outro", "text_loop"},
    "video_animation": {"video_intro", "video_outro", "video_group"},
}

COVER_FILENAMES = {
    "cover_icon.png",
    "cover_icon.jpg",
    "cover_icon.webp",
    "cover.png",
    "cover.jpg",
    "cover.webp",
    "icon.png",
    "thumb.png",
    "preview.png",
}

PAYLOAD_EXTENSIONS = {
    ".lua",
    ".ttf",
    ".otf",
    ".ttc",
    ".prefab",
    ".glsl",
    ".vert",
    ".frag",
    ".mp3",
    ".wav",
    ".ogg",
    ".m4a",
    ".bin",
    ".model",
    ".dat",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".svg",
    ".mp4",
    ".webm",
    ".js",
    ".scene",
    ".config",
    ".info",
    ".json",
}

IGNORED_TEMP_SUFFIXES = (
    "_modity_time.txt",
    ".tmp",
    ".part",
    ".download",
    ".crdownload",
)

ROOT = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local")) / "JianyingPro/User Data/Cache"

# In-memory only: maps (category, resource_id, effect_id) -> list of candidate official HTTPS cover URLs.
# Never serialized to tool JSON responses, logs, or draft files.
_COVER_URLS: dict[tuple[str, str, str], list[str]] = {}
_LOCAL_COVERS: dict[tuple[str, str, str], Path] = {}


def get_cache_root() -> Path:
    env_root = os.environ.get("LOCAL_JIANYING_CACHE_DIR", "").strip()
    if env_root:
        return Path(env_root)
    return ROOT


def obj(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    try:
        parsed = json.loads(value)
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def _is_trusted_cover_url(url: str) -> bool:
    if not isinstance(url, str) or not url:
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme != "https":
        return False
    host = (parsed.hostname or "").lower()
    if not host or parsed.username or parsed.password or ":" in parsed.netloc or "\\" in parsed.netloc:
        return False
    return any(host.endswith(suffix) for suffix in TRUSTED_COVER_HOST_SUFFIXES)


def _extract_cover_urls(container: dict[str, Any]) -> list[str]:
    urls: list[str] = []
    for key in ("cover_url", "static_img", "small", "preview_cover", "pc_cover_url", "icon_url"):
        val = container.get(key)
        if isinstance(val, str) and _is_trusted_cover_url(val):
            urls.append(val)
        elif isinstance(val, dict):
            for sub_key in ("static_img", "small", "medium", "large", "url"):
                sub_val = val.get(sub_key)
                if isinstance(sub_val, str) and _is_trusted_cover_url(sub_val):
                    urls.append(sub_val)
    dedup: list[str] = []
    for u in urls:
        if u not in dedup:
            dedup.append(u)
    return dedup


def _detect_image_mime(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    return None


def _is_valid_json_file(path: Path) -> bool:
    try:
        if path.stat().st_size <= 0:
            return False
        raw = path.read_text(encoding="utf-8", errors="strict")
        json.loads(raw)
        return True
    except (OSError, UnicodeDecodeError, ValueError):
        return False


def _is_ignored_file(name: str) -> bool:
    low = name.lower()
    return any(low.endswith(suf) for suf in IGNORED_TEMP_SUFFIXES)


def _clean_id(val: Any) -> str:
    s = str(val or "").strip()
    return "" if s in ("", "0", "None", "null") else s


def inspect_local_cache(
    category: str,
    resource_id: str,
    effect_id: str = "",
    cache_root: Path | None = None,
) -> dict[str, Any]:
    """Inspect real local Jianying cache directory for valid config & payload files.

    Never relies solely on directory existence; distinguishes missing / incomplete / valid_payload.
    """
    root = cache_root or get_cache_root()
    if not root.exists():
        return {
            "cache_status": "unknown",
            "downloaded": False,
            "cache_dir_exists": False,
            "cache_reason": "本机未检测到剪映缓存根目录",
            "local_cover_path": None,
        }

    bucket = "artistEffect" if category == "flower" else "effect"
    candidate_ids = [cid for cid in (_clean_id(resource_id), _clean_id(effect_id)) if cid and cid.isdecimal()]
    seen_ids: list[str] = []
    for cid in candidate_ids:
        if cid not in seen_ids:
            seen_ids.append(cid)

    matched_dirs = [root / bucket / cid for cid in seen_ids if (root / bucket / cid).is_dir()
                    and not (root/bucket/cid).is_symlink() and not (root/bucket/cid).is_junction()]
    if not matched_dirs:
        return {
            "cache_status": "missing",
            "downloaded": False,
            "cache_dir_exists": False,
            "cache_reason": "本地未发现对应资源缓存目录",
            "local_cover_path": None,
        }

    # Never combine a config in one version with a payload in another.
    reports=[]
    for folder in matched_dirs:
        try:
            items=list(os.scandir(folder))
        except OSError:
            continue
        versions=[Path(x.path) for x in items if x.is_dir(follow_symlinks=False) and not Path(x.path).is_junction()]
        if any(x.name.lower() in PRIMARY_CONFIG_FILENAMES for x in items):
            versions=[folder]
        for version in versions or [folder]:
            report=_inspect_version(version, category)
            if report["downloaded"]:
                return report
            reports.append(report)
    if reports:
        return max(reports,key=lambda r: (bool(r["local_cover_path"]), "损坏" in r["cache_reason"]))
    return dict(cache_status="unknown",downloaded=False,cache_dir_exists=True,
                cache_reason="目录暂不可读",local_cover_path=None)


def _inspect_version(folder,category):
    local_cover=None
    corrupt_configs=[]
    primary_configs=payload_files=font_files=metadata_configs=0
    stack=[(folder,0)]
    while stack:
        cur,depth=stack.pop()
        try:
            with os.scandir(cur) as stream:
                for entry in stream:
                    low=entry.name.lower()
                    if entry.is_symlink() or _is_ignored_file(low):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if depth<4 and not Path(entry.path).is_junction():
                            stack.append((entry.path,depth+1))
                        continue
                    if not entry.is_file(follow_symlinks=False):continue
                    size=entry.stat(follow_symlinks=False).st_size
                    if low in COVER_FILENAMES:
                        if size and not local_cover:local_cover=Path(entry.path)
                    elif low in PRIMARY_CONFIG_FILENAMES or low in STYLE_PAYLOAD_JSONS:
                        if not _is_valid_json_file(Path(entry.path)):
                            corrupt_configs.append(low)
                        elif low in PRIMARY_CONFIG_FILENAMES:primary_configs+=1
                        else:payload_files+=1
                    elif low in METADATA_ONLY_JSONS:
                        metadata_configs+=1
                    elif size:
                        suffix=os.path.splitext(low)[1]
                        if suffix in (".ttf",".otf",".ttc"):font_files+=1
                        if suffix in PAYLOAD_EXTENSIONS and suffix!=".json":payload_files+=1
        except OSError:
            continue
    if corrupt_configs:
        return {
            "cache_status": "incomplete",
            "downloaded": False,
            "cache_dir_exists": True,
            "cache_reason": f"配置文件为空或损坏: {', '.join(sorted(set(corrupt_configs)))}",
            "local_cover_path": local_cover,
        }

    # Valid payload requires real primary config + non-cover payload (or real font file for fonts).
    if (font_files >= 1 if category == "font" else primary_configs >= 1 and payload_files >= 1):
        return {
            "cache_status": "valid_payload",
            "downloaded": True,
            "cache_dir_exists": True,
            "cache_reason": "本地存在有效配置与资源负载",
            "local_cover_path": local_cover,
        }

    if local_cover is not None and primary_configs == 0 and payload_files == 0 and metadata_configs == 0:
        reason = "目录内仅有封面缩略图，缺少有效配置与效果负载"
    elif primary_configs == 0 and payload_files == 0 and metadata_configs == 0:
        reason = "缓存目录为空或仅残留临时标记文件"
    else:
        reason = "下载不完整：缺少有效配置文件或效果资源负载"

    return {
        "cache_status": "incomplete",
        "downloaded": False,
        "cache_dir_exists": True,
        "cache_reason": reason,
        "local_cover_path": local_cover,
    }


def local_rows(db: sqlite3.Connection):
    table = {r[1] for r in db.execute("pragma table_info(effect)")}
    if {"panel_name", "id", "title", "json_str"} <= table:
        cols = ["panel_name", "id", "title", "json_str"]
        has_eid = "effect_id" in table
        has_rid = "resource_id" in table
        has_small = "small" in table
        has_static = "static_img" in table
        has_preview = "preview_cover" in table
        has_pc = "pc_cover_url" in table
        if has_eid:
            cols.append("effect_id")
        if has_rid:
            cols.append("resource_id")
        if has_small:
            cols.append("small")
        if has_static:
            cols.append("static_img")
        if has_preview:
            cols.append("preview_cover")
        if has_pc:
            cols.append("pc_cover_url")
        sql = f"SELECT {','.join(cols)} FROM effect WHERE title<>''"
        for row in db.execute(sql):
            rec = dict(zip(cols, row))
            info = obj(rec.get("json_str"))
            rid = _clean_id(rec.get("resource_id")) or _clean_id(rec.get("id"))
            eid = _clean_id(rec.get("effect_id")) or rid
            cover_urls = _extract_cover_urls(rec) + _extract_cover_urls(info)
            yield PANELS.get(rec["panel_name"], rec["panel_name"]), rid, eid, rec["title"], info, cover_urls

    # Only the client resource panel's structured item list. Never return raw cached responses.
    if db.execute("select 1 from sqlite_master where type='table' and name='http_cache'").fetchone():
        for (body,) in db.execute(
            "select response_body from http_cache where instr(response_body,'effect_item_list')>0 order by timestamp"
        ):
            data = obj(body).get("data")
            if not isinstance(data, dict):
                continue
            nested=data.get("category_resources")
            groups=[data]+([v for v in nested.values() if isinstance(v,dict)] if isinstance(nested,dict) else [])
            for item in (i for group in groups for i in (group.get("effect_item_list") or [])):
                a = item.get("common_attr", {}) if isinstance(item, dict) else {}
                if not isinstance(a, dict) or not _clean_id(a.get("id")) or not a.get("title"):
                    continue
                rid = _clean_id(a.get("id"))
                eid = _clean_id(a.get("effect_id")) or rid
                cat = TYPES.get(a.get("effect_type"), "type_" + str(a.get("effect_type")))
                info = obj(a.get("extra"))
                cover_urls = _extract_cover_urls(a)
                yield cat, rid, eid, a["title"], info, cover_urls


def clear_cache() -> None:
    index.cache_clear()
    _COVER_URLS.clear()
    _LOCAL_COVERS.clear()


@lru_cache(maxsize=1)
def index(epoch: int, root_key: str = "") -> tuple[list[dict[str, Any]], str]:
    from .engine import ASSET_ENUM_MAP

    cache_root = Path(root_key) if root_key else get_cache_root()
    _COVER_URLS.clear()
    _LOCAL_COVERS.clear()

    rows: dict[tuple[str, str], dict[str, Any]] = {}
    for cat, enum in ASSET_ENUM_MAP.items():
        for e in enum:
            v = e.value
            rid = str(getattr(v, "resource_id", "") or e.name)
            eid = str(getattr(v, "effect_id", "") or "")
            # Preserve multiple enum aliases even when two entries in the same category share a resource_id.
            row_key = (cat, f"{rid}::{e.name}" if (cat, rid) in rows else rid)
            rows[row_key] = dict(
                category=cat,
                name=e.name,
                resource_id=rid,
                effect_id=eid,
                is_vip=getattr(v, "is_vip", None),
                source="library",
                native=True,
                searchable=True,
                compilable=True,
                downloaded=False,
                client_verified=False,
                resource_status="catalog_only",
                expired=False,
                cache_present=False,
            )

    status = "本机未找到剪映素材面板"
    panel_found = False
    seen: dict[tuple[str, str], tuple[str, str, dict[str, Any], list[str]]] = {}
    ressdk_dir = cache_root / "ressdk_db"
    paths = list(ressdk_dir.glob("*/rp.db")) if ressdk_dir.is_dir() else []

    def recent(p: Path) -> float:
        try:
            wal = p.parent / "rp.db-wal"
            w_mt = wal.stat().st_mtime if wal.exists() else 0.0
            return max(p.stat().st_mtime, w_mt)
        except OSError:
            return 0.0

    for path in sorted(paths, key=recent, reverse=True)[:1]:
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
                db.execute("pragma query_only=ON")
                db.execute("pragma trusted_schema=OFF")
                for cat, rid, eid, title, info, cover_urls in local_rows(db):
                    if not rid.isdecimal() or not cat or not isinstance(title, str):
                        continue
                    prev = seen.get((cat, rid))
                    merged_urls = list(cover_urls)
                    if prev:
                        for u in prev[3]:
                            if u not in merged_urls:
                                merged_urls.append(u)
                    seen[cat, rid] = (eid if eid.isdecimal() else rid, title, info, merged_urls)
            panel_found = True
            status = "本机最近使用的剪映面板缓存，不能证明账号授权或云端完整性"
        except sqlite3.Error as exc:
            status = "读取素材面板失败 " + str(exc)

    by_rid: dict[str, list[dict[str, Any]]] = {}
    by_eid: dict[str, list[dict[str, Any]]] = {}
    for r in rows.values():
        by_rid.setdefault(r["resource_id"], []).append(r)
        if r.get("effect_id"):
            by_eid.setdefault(r["effect_id"], []).append(r)

    for (cat, rid), (eid, title, info, cover_urls) in seen.items():
        vip = info.get("is_vip")
        expired = info.get("is_expired") is True
        if cat not in ("bubble", "flower"):
            compat_cats = PANEL_TO_LIB_CATEGORIES.get(cat, {cat})
            candidates: list[dict[str, Any]] = []
            seen_cand: set[tuple[str, str]] = set()
            for cand in by_rid.get(rid, []) + by_eid.get(eid, []):
                ck = (cand["category"], cand["name"])
                if cand["category"] in compat_cats and ck not in seen_cand:
                    seen_cand.add(ck)
                    candidates.append(cand)
            if candidates:
                exact_title = [c for c in candidates if c["name"] == title]
                targets = exact_title if exact_title else candidates
                for base in targets:
                    base.update(source="library+panel", panel_title=title)
                    if isinstance(vip, bool):
                        base["is_vip"] = vip
                    if expired:
                        base["expired"] = True
                        base["compilable"] = False
                        base["native"] = False
                        base["resource_status"] = "expired"
                    if cover_urls:
                        _COVER_URLS[base["category"], base["resource_id"], base.get("effect_id", "")] = cover_urls
                continue

        supported = cat in ("bubble", "flower")
        row = dict(
            category=cat,
            name=title,
            resource_id=rid,
            effect_id=eid or rid,
            is_vip=vip if isinstance(vip, bool) else None,
            source="panel",
            native=supported and not expired,
            searchable=True,
            compilable=supported and not expired,
            downloaded=False,
            client_verified=False,
            expired=expired,
            resource_status="expired" if expired else "missing",
            cache_present=False,
        )
        if cover_urls:
            _COVER_URLS[cat, rid, row["effect_id"]] = cover_urls
        rows[cat, rid] = row

    # One directory enumeration replaces tens of thousands of negative filesystem probes.
    buckets={}
    for bucket in ("artistEffect","effect"):
        try:
            with os.scandir(cache_root/bucket) as dirs:
                buckets[bucket]={d.name for d in dirs if d.name.isdecimal() and d.is_dir(follow_symlinks=False)}
        except OSError:
            buckets[bucket]=set()
    from .client_assets import add_observations
    add_observations(rows,cache_root,buckets)
    # Evaluate real local cache payload for every entry (not only flower/bubble!).
    cache_root_exists = cache_root.exists()
    for row in rows.values():
        rid = row["resource_id"]
        eid = row.get("effect_id", "")
        if row.get("expired"):
            row["resource_status"] = "expired"
            row["downloaded"] = False
            row["cache_present"] = False
            row["compilable"] = False
            row["native"] = False
            continue
        if not cache_root_exists:
            row["resource_status"] = "catalog_only" if row["source"] == "library" else "unknown"
            row["downloaded"] = False
            row["cache_present"] = False
            continue
        # Only numeric IDs map to Cache/artistEffect or Cache/effect directories
        if not (rid.isdecimal() or (eid and eid.isdecimal())):
            row["resource_status"] = "catalog_only" if row["source"] == "library" else "unknown"
            row["downloaded"] = False
            row["cache_present"] = False
            continue

        ids=buckets["artistEffect" if row["category"]=="flower" else "effect"]
        if rid not in ids and eid not in ids:
            row["resource_status"]="catalog_only" if row["source"]=="library" and not panel_found else "missing"
            row["cache_reason"]="本地未发现对应资源缓存目录"
            continue
        probe = inspect_local_cache(row["category"], rid, eid, cache_root=cache_root)
        if probe["local_cover_path"] is not None:
            _LOCAL_COVERS[row["category"], rid, eid] = probe["local_cover_path"]
        row["downloaded"] = probe["downloaded"]
        row["cache_present"] = probe["downloaded"]
        row["cache_reason"] = probe["cache_reason"]
        if probe["cache_status"] == "valid_payload":
            row["resource_status"] = "valid_payload"
        elif probe["cache_status"] == "incomplete":
            row["resource_status"] = "incomplete"
        elif row["source"] == "library" and not panel_found:
            row["resource_status"] = "catalog_only"
        else:
            row["resource_status"] = probe["cache_status"]

    from .online import ALIASES,selected
    from .engine import BASE_DIR
    chosen=BASE_DIR/"selected"
    ids={(p.parent.parent.name,p.parent.name) for name in ("package.ref","cache.ref") for p in chosen.glob(f"*/*/{name}")} if chosen.is_dir() else set()
    for row in rows.values():
        k=ALIASES.get(row["category"],row["category"])
        if not row.get("expired") and (k,row["resource_id"]) in ids and selected(k,row["resource_id"]):
            row.update(downloaded=True,resource_status="valid_payload",selected_package=True,cache_reason="独立按需资源包，非授权或渲染证明")
        key=(row["category"],row["resource_id"],row["effect_id"])
        row["preview_available"]=key in _LOCAL_COVERS or bool(_COVER_URLS.get(key))
    return list(rows.values()), status


def _current_index(refresh: bool = False) -> tuple[list[dict[str, Any]], str]:
    if refresh:
        clear_cache()
    root_key = str(get_cache_root())
    return index(int(time.monotonic() / 300), root_key)


def lookup(
    category: str = "all",
    resource_id: str | None = None,
    effect_id: str | None = None,
    name: str | None = None,
    refresh: bool = False,
) -> dict[str, Any]:
    """Exact lookup by resource_id, effect_id, or name (strictly separated, no silent cross-category match)."""
    rows, status = _current_index(refresh=refresh)
    if not any((resource_id, effect_id, name)):
        raise ValueError("lookup 至少需要提供 resource_id、effect_id 或 name 之一")

    matches: list[dict[str, Any]] = []
    for r in rows:
        if category != "all" and r["category"] != category:
            continue
        if resource_id is not None and str(r.get("resource_id", "")) != str(resource_id):
            continue
        if effect_id is not None and str(r.get("effect_id", "")) != str(effect_id):
            continue
        if name is not None and str(name) not in (r.get("name", ""), r.get("panel_title", "")):
            continue
        matches.append(r)

    if not matches and resource_id:
        from . import online,dynamic
        cand_cats = list(online.KINDS) if category == "all" else [category]
        for cand_cat in cand_cats:
            t=online.ALIASES.get(cand_cat,cand_cat)
            if t in online.KINDS and online.selected(t,str(resource_id)):
                try:d=dynamic.get(t,str(resource_id))
                except ValueError:d=None
                if d and (category=="all" or cand_cat in d["slots"]) and (not effect_id or str(effect_id)==d["effect_id"]) and (not name or name==d["title"]):
                    use_cat = d["slots"][0] if (category=="all" and d.get("slots")) else cand_cat
                    matches.append(dict(source="selected",category=use_cat,name=d["title"],resource_id=str(resource_id),
                        effect_id=d["effect_id"],downloaded=True,resource_status="valid_payload",native=True,
                        cache_reason="独立按需包，仍须复核权益及实际呈现",is_vip=d["is_vip"],compilable=True,client_verified=False))
                    break
    if not matches and not name and bool(resource_id)!=bool(effect_id):
        # A folder by itself cannot identify which panel an asset belongs to.
        from .client_assets import disk_only
        hit=disk_only(category,resource_id,effect_id,rows)
        if hit:matches.append(hit)
    if not matches:
        return {
            "found": False,
            "status": "not_found",
            "scope": status,
            "matches": [],
            "account_verified": False,
        }
    return {
        "found": True,
        "status": "ambiguous" if len(matches) > 1 else matches[0]["resource_status"],
        "ambiguous": len(matches) > 1,
        "scope": status,
        "item": matches[0] if len(matches) == 1 else None,
        "matches": matches,
        "account_verified": False,
    }


def search(
    category: str = "all",
    keyword: str = "",
    vip_only: bool = False,
    cached_only: bool = False,
    offset: int = 0,
    limit: int = 30,
    refresh: bool = False,
    native_only: bool = False,
    resource_id: str | None = None,
    effect_id: str | None = None,
    status_filter: str | None = None,
    preview_only: bool = False,
) -> dict[str, Any]:
    rows, status = _current_index(refresh=refresh)
    q = (keyword or "").casefold()
    if bool(resource_id)!=bool(effect_id):
        exact=lookup(category,resource_id,effect_id)
        rows=exact["matches"]
    hits = []
    for r in rows:
        if preview_only and not r.get("preview_available"):continue
        if native_only and not r["native"]:
            continue
        if category not in ("all", r["category"]) and r["source"]!="disk_only":
            continue
        if resource_id is not None and str(r.get("resource_id", "")) != str(resource_id):
            continue
        if effect_id is not None and str(r.get("effect_id", "")) != str(effect_id):
            continue
        if status_filter is not None and r.get("resource_status") != status_filter:
            continue
        if q:
            hay = f"{r['name']} {r.get('panel_title', '')} {r['resource_id']} {r.get('effect_id', '')}".casefold()
            if q not in hay:
                continue
        if vip_only and r["is_vip"] is not True:
            continue
        if cached_only and not r.get("downloaded"):
            continue
        hits.append(r)

    hits.sort(
        key=lambda r: (
            not r.get("downloaded"),
            not r["native"],
            r["category"],
            r["name"],
            r["resource_id"],
        )
    )
    start = max(0, offset)
    end = start + min(100, max(1, limit))
    return dict(
        scope=status,
        total=len(hits),
        categories=dict(Counter(r["category"] for r in hits)),
        status_counts=dict(Counter(r.get("resource_status", "unknown") for r in hits)),
        items=hits[start:end],
        next_offset=end if end < len(hits) else None,
        account_verified=False,
    )


def resolve(category: str, key: Any) -> dict[str, str] | None:
    if not key:
        return None
    if isinstance(key, dict):
        if all(isinstance(key.get(i), str) and key[i].isdecimal() for i in ("effect_id", "resource_id")):
            return {i: key[i] for i in ("effect_id", "resource_id")}
        raise ValueError("效果参数需要字符串 effect_id 和 resource_id")
    rows, _ = _current_index(refresh=False)
    skey = str(key)
    matches = [
        r
        for r in rows
        if r["category"] == category and skey in (r["name"], r["resource_id"], r.get("effect_id", ""))
    ]
    if len(matches) != 1:
        raise ValueError(f"{category} 未找到或重名，请用 search_resources 返回的资源编号")
    r = matches[0]
    if r.get("expired"):
        raise ValueError("该效果的缓存标记为已过期")
    if not r["compilable"]:raise ValueError("素材未验证可写入")
    return {i: r[i] for i in ("effect_id", "resource_id")}


class _TrustedRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, max_redirects: int = MAX_REDIRECTS):
        super().__init__()
        self._max_redirects = max_redirects
        self._count = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self._count += 1
        if self._count > self._max_redirects:
            raise urllib.error.HTTPError(req.full_url, code, "重定向次数超限", headers, fp)
        if not _is_trusted_cover_url(newurl):
            raise ValueError("封面重定向到非受信域名，已拒绝")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch_trusted_cover(url: str, timeout_sec: float = 6.0) -> tuple[bytes | None, str | None, str, str]:
    """Fetch an official cover image over HTTPS with strict host, redirect, MIME, and size checks.

    Never includes the URL or query signature in any returned message.
    Returns: (image_bytes, mime_type, cover_status, hint)
    """
    if not _is_trusted_cover_url(url):
        return None, None, "untrusted_source", "封面来源不在受信官方域名白名单内，已拒绝访问"

    opener = urllib.request.build_opener(_TrustedRedirectHandler(MAX_REDIRECTS))
    req = urllib.request.Request(url, headers={"User-Agent": "local-jianying-mcp/2.4"})
    try:
        with opener.open(req, timeout=max(1.0, min(float(timeout_sec), 15.0))) as resp:
            final_url = resp.geturl()
            if not _is_trusted_cover_url(final_url):
                return None, None, "untrusted_source", "封面最终地址不在受信域名白名单内，已拒绝"
            ctype = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype and not ctype.startswith("image/"):
                return None, None, "invalid_content_type", f"返回类型非图片({ctype})"
            data = resp.read(MAX_COVER_BYTES + 1)
            if len(data) > MAX_COVER_BYTES:
                return None, None, "too_large", "封面体积超过 2MB 上限，已拒绝"
            if not data:
                return None, None, "empty_response", "封面返回空内容"
            magic_mime = _detect_image_mime(data)
            if not magic_mime:
                return None, None, "invalid_image", "返回内容不是有效图片格式"
            return data, magic_mime, "ok", "已获取剪映面板官方缩略图（仅作选材预览，不代表已下载效果文件）"
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403, 404, 410):
            return None, None, "expired", f"官方封面链接已过期或失效(HTTP {exc.code})，请在剪映客户端刷新对应素材面板后重试"
        return None, None, "http_error", f"拉取官方封面失败(HTTP {exc.code})"
    except ValueError as exc:
        return None, None, "untrusted_source", str(exc)
    except (urllib.error.URLError, TimeoutError, OSError):
        return None, None, "network_unavailable", "网络不可用或拉取官方封面超时，请检查网络或直接使用本机已缓存素材"


def preview_resource(
    category: str = "all",
    resource_id: str | None = None,
    effect_id: str | None = None,
    name: str | None = None,
    allow_remote: bool = True,
    refresh: bool = False,
    timeout_sec: float = 6.0,
) -> tuple[dict[str, Any], bytes | None, str | None]:
    """Return resource metadata + optional thumbnail bytes (local cover preferred, then trusted HTTPS).

    Never returns signed URLs, never adds covers to any timeline.
    """
    res = lookup(category=category, resource_id=resource_id, effect_id=effect_id, name=name, refresh=refresh)
    if not res["found"]:
        return (
            {
                "found": False,
                "status": "not_found",
                "cover_source": "none",
                "cover_status": "not_found",
                "hint": "未找到匹配资源，请核对分类与 resource_id / effect_id，或在剪映客户端刷新面板后重试",
                "timeline_insert_allowed": False,
                "account_verified": False,
            },
            None,
            None,
        )
    if res.get("ambiguous"):
        return (
            {
                "found": True,
                "status": "ambiguous",
                "ambiguous": True,
                "cover_source": "none",
                "cover_status": "ambiguous",
                "hint": "存在重名资源，请改用精确的 resource_id 或 effect_id",
                "candidates": [
                    {
                        "category": m["category"],
                        "name": m["name"],
                        "resource_id": m["resource_id"],
                        "effect_id": m.get("effect_id", ""),
                        "resource_status": m.get("resource_status"),
                    }
                    for m in res["matches"][:20]
                ],
                "timeline_insert_allowed": False,
                "account_verified": False,
            },
            None,
            None,
        )

    item = res["item"]
    key = (item["category"], item["resource_id"], item.get("effect_id", ""))
    meta: dict[str, Any] = {
        "found": True,
        "name": item["name"],
        "category": item["category"],
        "resource_id": item["resource_id"],
        "effect_id": item.get("effect_id", ""),
        "is_vip": item.get("is_vip"),
        "source": item.get("source"),
        "resource_status": item.get("resource_status"),
        "searchable": item.get("searchable", True),
        "compilable": item.get("compilable", False),
        "downloaded": item.get("downloaded", False),
        "client_verified": False,
        "cache_reason": item.get("cache_reason"),
        "cover_source": "none",
        "cover_status": "unavailable",
        "hint": "",
        "timeline_insert_allowed": False,
        "account_verified": False,
    }

    # 1. Prefer real local cover image (auto-pick highest-variance frame for animated GIF/WebP covers)
    local_cover = _LOCAL_COVERS.get(key)
    if local_cover and local_cover.is_file():
        try:
            with local_cover.open("rb") as fp:data = fp.read(MAX_COVER_BYTES+1)
            mime = _detect_image_mime(data)
            if mime and len(data) <= MAX_COVER_BYTES:
                from . import visual_grid

                best_data, best_mime, frame_info = visual_grid.extract_best_frame_bytes(data, mime)
                meta["cover_source"] = "local_cache"
                meta["cover_status"] = "ok"
                meta["cover_frame_info"] = frame_info
                meta["hint"] = "已读取本机真实缓存封面（动图已自动取中段清晰帧；仅作选材预览，严禁写入时间线）"
                return meta, best_data, best_mime
        except OSError:
            pass

    # 2. Optional trusted official HTTPS cover from panel metadata
    urls = _COVER_URLS.get(key) or []
    if not urls:
        meta["cover_status"] = "no_cover_metadata"
        meta["hint"] = "本地无封面且面板缓存未记录官方封面地址，请在剪映客户端打开对应面板浏览后再刷新"
        return meta, None, None

    if not allow_remote:
        meta["cover_status"] = "remote_disabled"
        meta["hint"] = "本地无封面，当前 allow_remote=false 未拉取官方缩略图"
        return meta, None, None

    last_status = "unavailable"
    last_hint = ""
    deadline=time.monotonic()+max(.2,min(12.0,timeout_sec))
    for url in urls[:4]:
        remaining=deadline-time.monotonic()
        if remaining<=0:break
        data, mime, cstatus, chint = _fetch_trusted_cover(url, timeout_sec=remaining)
        if data and mime:
            from . import visual_grid

            best_data, best_mime, frame_info = visual_grid.extract_best_frame_bytes(data, mime)
            meta["cover_source"] = "official_panel_https"
            meta["cover_status"] = cstatus
            meta["cover_frame_info"] = frame_info
            meta["hint"] = chint
            return meta, best_data, best_mime
        last_status, last_hint = cstatus, chint

    meta["cover_status"] = last_status
    meta["cover_status"] = last_status
    meta["hint"] = last_hint
    return meta, None, None


def preview_resources_grid(
    category: str = "all",
    keyword: str = "",
    resource_ids: list[str] | None = None,
    limit: int = 6,
    columns: int = 3,
    allow_remote: bool = True,
    cached_only: bool = False,
    vip_only: bool = False,
    refresh: bool = False,
    timeout_sec: float = 12.0,
) -> tuple[dict[str, Any], bytes | None, str | None]:
    """将多个候选资源的封面拼合为单张 #242830 深灰底编号宫格图（动图自动抽取清晰中段帧），1 轮看图完成横向比选。"""
    from . import visual_grid

    cap = max(1, min(int(limit), 12))
    targets: list[dict[str, Any]] = []
    if resource_ids:
        for rid in resource_ids[:cap]:
            r = lookup(category=category, resource_id=str(rid), refresh=refresh)
            if r.get("found") and r.get("item"):
                targets.append(r["item"])
    else:
        sr = search(
            category=category,
            keyword=keyword,
            vip_only=vip_only,
            cached_only=cached_only,
            preview_only=True,
            limit=cap,
            refresh=refresh,
        )
        targets = sr.get("items") or []

    if not targets:
        return (
            {
                "count": 0,
                "items": [],
                "hint": "未找到带封面线索的候选资源，请放宽关键词或在剪映客户端浏览目标面板后刷新。",
                "timeline_insert_allowed": False,
            },
            None,
            None,
        )

    deadline = time.monotonic() + max(2.0, min(float(timeout_sec), 25.0))
    cells: list[dict[str, Any]] = []
    items_meta: list[dict[str, Any]] = []

    for idx, item in enumerate(targets, 1):
        rem = max(0.5, deadline - time.monotonic())
        m, img_bytes, _ = preview_resource(
            category=item["category"],
            resource_id=item["resource_id"],
            effect_id=item.get("effect_id") or None,
            allow_remote=allow_remote and (deadline - time.monotonic() > 0.3),
            refresh=False,
            timeout_sec=min(4.0, rem),
        )
        tag = "本地" if item.get("downloaded") else ("VIP" if item.get("is_vip") else "在线")
        label = f"#{idx} [{tag}] {item['name']}"
        cells.append({"label": label, "image_bytes": img_bytes})
        items_meta.append(
            {
                "index": idx,
                "category": item["category"],
                "name": item["name"],
                "resource_id": item["resource_id"],
                "effect_id": item.get("effect_id", ""),
                "is_vip": item.get("is_vip"),
                "downloaded": item.get("downloaded", False),
                "compilable": item.get("compilable", False),
                "resource_status": item.get("resource_status"),
                "cover_status": m.get("cover_status"),
                "cover_frame_info": m.get("cover_frame_info"),
            }
        )

    png_bytes, mime, grid_meta = visual_grid.compose_contact_sheet(
        cells,
        columns=max(1, min(int(columns), 4)),
        cell_width=320,
        cell_height=240,
        output_format="PNG",
    )
    return (
        {
            "count": len(items_meta),
            "grid": grid_meta,
            "items": items_meta,
            "timeline_insert_allowed": False,
            "account_verified": False,
            "hint": "单张宫格图展示全部候选封面（动图已取清晰中段帧、深灰底防白字隐身），选定后请用对应 resource_id 写入；严禁将封面图片放入时间线。",
        },
        png_bytes,
        mime,
    )
