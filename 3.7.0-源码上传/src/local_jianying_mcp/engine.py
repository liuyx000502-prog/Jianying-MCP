"""本地零积分剪映草稿 + FFmpeg 辅助双引擎核心模块（v2 导演级精剪版）。

职责：
1. 维护明文工程状态（JSON），解决剪映 12.x 保存后加密 draft_content.json 导致无法二次读取的问题。
2. 完整封装 pyJianYingDraft 的剪映原生精剪能力：多轨视频/画中画、音频/BGM 自动闪避、字幕/花字衬底/阴影/动画、
   滤镜、画面与人物特效、蒙版、绿幕抠像、模糊背景填充、混合模式、转场、关键帧。
3. 使用 ffprobe/ffmpeg 作为辅助工具：精准探测素材时长与分辨率、快速抽帧给 Agent 视觉自检、可选本地直出粗剪。
"""

from __future__ import annotations
from . import catalog, presets, timecode, tracks
from fractions import Fraction

import json
import math
import hashlib
import tempfile
from contextvars import ContextVar
from contextlib import contextmanager
import os
import re
import shutil
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pyJianYingDraft as draft

_root = Path(__file__).resolve().parents[2]
BASE_DIR = Path(os.environ.get("LOCAL_JIANYING_HOME") or (_root if (_root / "pyproject.toml").exists() else Path.home() / "Documents" / "LocalJianying"))
PROJECTS_DIR = BASE_DIR / "projects"
PROJECTS_DIR.mkdir(parents=True, exist_ok=True)

ASSET_ENUM_MAP: dict[str, Any] = {
    "transition": draft.TransitionType,
    "font": draft.FontType,
    "text_intro": draft.TextIntro,
    "text_outro": draft.TextOutro,
    "text_loop": draft.TextLoopAnim,
    "video_intro": draft.IntroType,
    "video_outro": draft.OutroType,
    "video_group": draft.GroupAnimationType,
    "filter": draft.FilterType,
    "scene_effect": draft.VideoSceneEffectType,
    "character_effect": draft.VideoCharacterEffectType,
    "mask": draft.MaskType,
    "audio_effect": draft.AudioSceneEffectType,
    "tone_effect": draft.ToneEffectType,
    "mix_mode": draft.MixModeType,
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _which_tool(name: str, extra_candidates: list[str] | None = None) -> str | None:
    for cand in extra_candidates or []:
        if cand and Path(cand).is_file():
            return str(Path(cand).resolve())
    found = shutil.which(name)
    if found:
        return found
    return None


def get_ffmpeg_path() -> str | None:
    import sys as _sys

    exe_dir = Path(_sys.executable).resolve().parent
    return _which_tool(
        "ffmpeg",
        [
            os.environ.get("LOCAL_JIANYING_FFMPEG", ""),
            str(_root / "runtime" / "ffmpeg.exe"),
            str(exe_dir / "ffmpeg.exe"),
        ],
    )


def get_ffprobe_path() -> str | None:
    import sys as _sys

    exe_dir = Path(_sys.executable).resolve().parent
    return _which_tool(
        "ffprobe",
        [
            os.environ.get("LOCAL_JIANYING_FFPROBE", ""),
            str(_root / "runtime" / "ffprobe.exe"),
            str(exe_dir / "ffprobe.exe"),
        ],
    )


def _decode_qsettings_path(raw: str) -> str:
    """Decode Qt QSettings IniFormat path values (handles escaped backslashes and \\xHHHH UTF-16 escapes)."""
    s = raw.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        s = s[1:-1]
    out: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        if s[i] == "\\" and i + 1 < n:
            nxt = s[i + 1]
            if nxt == "\\":
                out.append("\\")
                i += 2
                continue
            if nxt in ("x", "X") and i + 5 < n and all(c in "0123456789abcdefABCDEF" for c in s[i + 2 : i + 6]):
                out.append(chr(int(s[i + 2 : i + 6], 16)))
                i += 6
                continue
        out.append(s[i])
        i += 1
    return "".join(out).strip()


def _iter_windows_drives() -> list[Path]:
    if hasattr(os, "listdrives"):
        try:
            return [Path(d) for d in os.listdrives()]
        except OSError:
            pass
    return [Path(f"{ch}:\\") for ch in "CDEFGHIJKLMNOPQRSTUVWXYZ" if Path(f"{ch}:\\").exists()]


def _local_jianying_userdata_dir() -> Path:
    env_ud = os.environ.get("LOCAL_JIANYING_USERDATA_DIR", "").strip()
    if env_ud:
        return Path(env_ud)
    local_app = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    return local_app / "JianyingPro" / "User Data"


def detect_jianying_drafts_dir_with_source(override: str | None = None) -> tuple[Path | None, str]:
    """跨 Windows 电脑动态探测剪映草稿目录（零写死盘符，优先读 globalSetting 自定义草稿路径）。"""
    if override:
        return Path(override), "override_arg"

    env_dir = os.environ.get("LOCAL_JIANYING_DRAFTS_DIR", "").strip()
    if env_dir:
        p = Path(env_dir)
        if not p.is_dir():
            raise FileNotFoundError(p)
        return p, "env:LOCAL_JIANYING_DRAFTS_DIR"

    user_data = _local_jianying_userdata_dir()

    # 1. Read Jianying's official globalSetting -> currentCustomDraftPath (supports any drive & Chinese path)
    global_setting = user_data / "Config" / "globalSetting"
    if global_setting.is_file():
        try:
            for line in global_setting.read_text(encoding="utf-8", errors="ignore").splitlines():
                stripped = line.strip()
                if stripped.lower().startswith("currentcustomdraftpath="):
                    raw_val = stripped.split("=", 1)[1]
                    decoded = _decode_qsettings_path(raw_val)
                    if decoded:
                        cp = Path(decoded)
                        if cp.is_dir():
                            return cp, "jianying_config:currentCustomDraftPath"
        except OSError:
            pass

    # 2. Read root_meta_info.json active draft store parents
    rmi = user_data / "Projects" / "com.lveditor.draft" / "root_meta_info.json"
    if rmi.is_file():
        try:
            rmi_data = json.loads(rmi.read_text(encoding="utf-8", errors="ignore"))
            stores = rmi_data.get("all_draft_store") or []
            if isinstance(stores, list):
                best_parent: Path | None = None
                best_ts = -1
                for entry in stores:
                    if not isinstance(entry, dict):
                        continue
                    fp = entry.get("draft_fold_path")
                    if not fp or not isinstance(fp, str):
                        continue
                    parent = Path(fp).parent
                    ts = int(entry.get("tm_draft_modified") or 0)
                    if parent.is_dir() and ts >= best_ts:
                        best_ts = ts
                        best_parent = parent
                if best_parent is not None:
                    return best_parent, "jianying_meta:root_meta_info"
        except (OSError, ValueError, TypeError):
            pass

    # 3. Dynamically scan all mounted Windows drives + default LocalAppData folder
    default_draft_dir = user_data / "Projects" / "com.lveditor.draft"
    candidates: list[Path] = []
    for drv in _iter_windows_drives():
        candidates.append(drv / "JianyingPro Drafts")
        candidates.append(drv / "剪映草稿")
    candidates.append(default_draft_dir)

    existing: list[Path] = []
    seen: set[str] = set()
    for c in candidates:
        key = str(c).lower()
        if key not in seen and c.is_dir():
            seen.add(key)
            existing.append(c)

    for c in existing:
        try:
            if any(child.is_dir() and not child.name.startswith(".") for child in c.iterdir()):
                return c, "drive_scan_non_empty"
        except OSError:
            continue
    return (existing[0], "drive_scan_fallback") if existing else (None, "not_found")


def detect_jianying_drafts_dir(override: str | None = None) -> Path | None:
    """按优先级动态探测本机剪映草稿目录。"""
    path, _ = detect_jianying_drafts_dir_with_source(override)
    return path


def _iter_version_exe_candidates(base_dir: Path) -> list[Path]:
    out: list[Path] = []
    if not base_dir.is_dir():
        return out
    out.append(base_dir / "JianyingPro.exe")
    out.append(base_dir / "Apps" / "JianyingPro.exe")
    ver_dirs: list[tuple[tuple[int, ...], Path]] = []
    for root in (base_dir, base_dir / "Apps"):
        if not root.is_dir():
            continue
        try:
            for child in root.iterdir():
                if not child.is_dir():
                    continue
                m = re.match(r"^(\d+)\.(\d+)\.(\d+)(?:\.(\d+))?$", child.name)
                if m and (child / "JianyingPro.exe").is_file():
                    vt = tuple(int(g) for g in m.groups() if g is not None)
                    ver_dirs.append((vt, child / "JianyingPro.exe"))
        except OSError:
            continue
    for _, exe_p in sorted(ver_dirs, key=lambda x: x[0], reverse=True):
        out.append(exe_p)
    return out


def detect_jianying_exe() -> str | None:
    """跨 Windows 电脑动态探测 JianyingPro.exe（优先环境变量与注册表 installDir/Uninstall，兼容版本子目录与全盘符扫描）。"""
    env_exe = os.environ.get("LOCAL_JIANYING_EXE", "").strip()
    if env_exe and Path(env_exe).is_file():
        return str(Path(env_exe).resolve())

    candidates: list[Path] = []
    env_dir = os.environ.get("LOCAL_JIANYING_DIR", "").strip()
    if env_dir:
        candidates.extend(_iter_version_exe_candidates(Path(env_dir)))

    if os.name == "nt":
        try:
            import winreg

            reg_keys = [
                (winreg.HKEY_CURRENT_USER, r"Software\Bytedance\JianyingPro", "installDir"),
                (winreg.HKEY_LOCAL_MACHINE, r"Software\Bytedance\JianyingPro", "installDir"),
                (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Bytedance\JianyingPro", "installDir"),
                (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall\JianyingPro", "DisplayIcon"),
                (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Uninstall\JianyingPro", "DisplayIcon"),
                (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\JianyingPro", "DisplayIcon"),
            ]
            for hive, subkey, val_name in reg_keys:
                try:
                    with winreg.OpenKey(hive, subkey) as k:
                        raw_val, _ = winreg.QueryValueEx(k, val_name)
                        if isinstance(raw_val, str) and raw_val.strip():
                            cleaned = raw_val.strip().strip('"').split(",", 1)[0].strip()
                            rp = Path(cleaned)
                            base_dir = rp.parent if rp.suffix.lower() == ".exe" else rp
                            candidates.extend(_iter_version_exe_candidates(base_dir))
                except OSError:
                    continue
        except ImportError:
            pass

    local_app = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    candidates.extend(_iter_version_exe_candidates(local_app / "JianyingPro"))

    which_jy = shutil.which("JianyingPro") or shutil.which("JianyingPro.exe")
    if which_jy:
        candidates.append(Path(which_jy))

    for drv in _iter_windows_drives():
        for root in (
            drv / "JianyingPro",
            drv / "Program Files" / "JianyingPro",
            drv / "Program Files (x86)" / "JianyingPro",
        ):
            if root.is_dir():
                candidates.extend(_iter_version_exe_candidates(root))

    for c in candidates:
        try:
            if c.is_file():
                return str(c)
        except OSError:
            continue
    return None


def _sanitize_name(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name.strip()).strip(". ")
    if not cleaned:
        raise ValueError("名称不能为空或仅包含非法字符")
    if re.fullmatch(r"(?i)(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(\..*)?", cleaned):
        raise ValueError(f"名称不能使用 Windows 保留设备名: {name}")
    return cleaned


def _hex_to_rgb01(color_hex: str) -> tuple[float, float, float]:
    s = color_hex.strip().lstrip("#")
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    if len(s) != 6:
        raise ValueError(f"无效颜色值: {color_hex}，请使用如 #FFFFFF")
    r = int(s[0:2], 16) / 255.0
    g = int(s[2:4], 16) / 255.0
    b = int(s[4:6], 16) / 255.0
    return (round(r, 4), round(g, 4), round(b, 4))


def _resolve_enum(enum_cls: Any, name: str | None) -> Any | None:
    if not name:
        return None
    if isinstance(name,str) and name.startswith("jy34:"):
        from .dynamic import resolve
        return resolve(enum_cls,name)
    def clean(x):
        return re.sub(r"[ _]", "", str(x)).casefold()
    for e in enum_cls:
        if name in (e.name, getattr(e.value,"resource_id",None)):
            return e
    matches = [e for e in enum_cls if clean(name) in (clean(e.name),clean(getattr(e.value,"title","")))]
    return matches[0] if len(matches) == 1 else None


def audit_editability(project):
    notes=[]
    texts=[n for n in project["nodes"] if n["track_type"]=="text"]
    images=[n for n in project["nodes"] if n.get("media_type")=="image"]
    for n in images:
        if re.search("标题|文字|花字|字幕|title|type[0-9]|caption", n["track_name"]+" "+Path(n["file_path"]).stem,re.I):
            notes.append(f"{n['node_id']} 疑似图片文字，无法逐字编辑")
    for n in texts:
        if "\n" in n["text"].strip():
            notes.append(f"{n['node_id']} 多行文字在同一片段，独立文案请分轨")
    return dict(tracks=tracks.layout(project["nodes"]),text_clips=len(texts),text_tracks=len({n["track_name"] for n in texts}),
                image_clips=len(images),warnings=notes)


def list_jianying_assets(category: str, keyword: str | None = None, limit: int = 50, offset: int = 0) -> dict[str, Any]:
    if category in ("flower","bubble"):
        result=catalog.search(category,keyword,offset=offset,limit=limit)
        page=result["items"]
        return dict(category=category,total_matched=result["total"],items=[r["name"] for r in page],
                    resources=page,next_offset=result["next_offset"],scope=result["scope"])
    enum_cls = ASSET_ENUM_MAP.get(category)
    if enum_cls is None:
        raise ValueError(f"未知分类: {category}，可选: {', '.join(ASSET_ENUM_MAP.keys())}")
    names = [e.name for e in enum_cls]
    if keyword:
        kw = keyword.lower()
        names = [n for n in names if kw in n.lower()]
    total = len(names)
    offset = max(0, offset)
    page = names[offset:offset + max(1, min(limit, 200))]
    return {
        "category": category,
        "total_matched": total,
        "items": page,
        "next_offset": offset + len(page) if offset + len(page) < total else None,
        "is_vip": {name: getattr(enum_cls[name].value, "is_vip", None) for name in page},
    }


def _project_file(project_id: str) -> Path:
    safe_id = _sanitize_name(project_id)
    return PROJECTS_DIR / f"{safe_id}.json"


_editing = ContextVar("editing", default=None)


@contextmanager
def edit_batch(project_id, preview=False):
    project = load_project(project_id)
    original = digest(project)
    token = _editing.set((project_id, project))
    try:
        yield project
    finally:
        _editing.reset(token)
    if not preview and digest(project) != original:
        if digest(load_project(project_id)) != original:
            raise ValueError("工程已变更，取消写入")
        save_project(project)


def load_project(project_id: str) -> dict[str, Any]:
    active = _editing.get()
    if active and active[0] == project_id:
        return active[1]
    path = _project_file(project_id)
    if not path.is_file():
        for f in PROJECTS_DIR.glob("*.json"):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                continue
            if data.get("name") == project_id or data.get("project_id") == project_id:
                return _TrackedProject(data)
        raise FileNotFoundError(f"未找到托管项目: {project_id}")
    return _TrackedProject(json.loads(path.read_text(encoding="utf-8")))


class _TrackedProject(dict):
    def __init__(self, obj):
        super().__init__(obj)
        self.loaded_hash=digest(obj)

def save_project(project: dict[str, Any], expected_revision=None, *, _locked=False) -> Path:
    if _editing.get() and project is _editing.get()[1]:
        return _persist_project(project)
    from contextlib import nullcontext
    path=_project_file(project['project_id'])
    with nullcontext() if _locked else project_guard(project['project_id']):
        if expected_revision is not None or hasattr(project,'loaded_hash'):
            if not path.is_file():
                raise FileNotFoundError(f"托管项目已移走或不存在，拒绝重新创建: {project['project_id']}")
            else:
                disk=json.loads(path.read_text('utf8'))
                if expected_revision is not None and revision(disk)!=expected_revision:
                    raise ValueError('工程已变更，请重新读取')
                if hasattr(project,'loaded_hash') and digest(disk)!=project.loaded_hash:
                    raise ValueError('工程已变更，拒绝覆盖其他客户端的修改')
        from .dynamic import validate_changes
        validate_changes(project, json.loads(path.read_bytes()) if path.exists() else {})
        result=_persist_project(project)
        if hasattr(project,'loaded_hash'): project.loaded_hash=digest(project)
        return result


@contextmanager
def project_guard(project_id):
    path=_project_file(project_id)
    with path.with_suffix('.lock').open('a+b') as guard:
        import msvcrt
        from .consistency import marker
        try:
            import win32con, win32file, pywintypes
        except ImportError:
            win32file = None
        if win32file:
            hfile = msvcrt.get_osfhandle(guard.fileno())
            overlapped = pywintypes.OVERLAPPED()
            try:
                win32file.LockFileEx(hfile, win32con.LOCKFILE_EXCLUSIVE_LOCK | win32con.LOCKFILE_FAIL_IMMEDIATELY, 0, 1, overlapped)
            except pywintypes.error as ex:
                raise ValueError("其他客户端正在保存，请重新读取") from ex
        else:
            guard.seek(0)
            try:
                msvcrt.locking(guard.fileno(),msvcrt.LK_NBLCK,1)
            except OSError as ex:
                raise ValueError("其他客户端正在保存，请重新读取") from ex
        try:
            if marker(project_id).exists():
                raise ValueError("上次同步未完成，请先检查 "+str(marker(project_id)))
            yield
        finally:
            if win32file:
                win32file.UnlockFileEx(hfile, 0, 1, overlapped)
            else:
                guard.seek(0)
                msvcrt.locking(guard.fileno(),msvcrt.LK_UNLCK,1)


def _persist_project(project: dict[str, Any]) -> Path:
    project["updated_at"] = _now_iso()
    path = _project_file(project["project_id"])
    if _editing.get() and project is _editing.get()[1]:
        return path
    tmp = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
    try:
        payload = json.dumps(project, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")
        with tmp.open("xb") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(path)
        if path.read_bytes() != payload:
            raise OSError("工程保存回读不一致，未确认写入，请重新读取工程")
    finally:
        tmp.unlink(missing_ok=True)
    return path


_MEDIA_CACHE: dict[tuple[str, int, int], dict[str, Any]] = {}
_MEDIA_CACHE_MAX = 512


def _validate_timing(
    start_sec: float,
    duration_sec: float,
    source_start_sec: float = 0.0,
    speed: float = 1.0,
) -> None:
    for name, val in (
        ("start_sec", start_sec),
        ("duration_sec", duration_sec),
        ("source_start_sec", source_start_sec),
        ("speed", speed),
    ):
        if not math.isfinite(float(val)):
            raise ValueError(f"{name} 必须为有限数值")
    if float(start_sec) < 0:
        raise ValueError("start_sec 不能为负数")
    if float(duration_sec) <= 0:
        raise ValueError("duration_sec 必须大于 0")
    if float(source_start_sec) < 0:
        raise ValueError("source_start_sec 不能为负数")
    if float(speed) <= 0:
        raise ValueError("speed 必须大于 0")


def inspect_media(file_path: str) -> dict[str, Any]:
    """使用 ffprobe 探测本地视频/音频/图片元数据（带 mtime+size 进程内缓存）。"""
    p = Path(file_path)
    if not p.is_file():
        raise FileNotFoundError(f"素材文件不存在: {file_path}")

    resolved = str(p.resolve())
    st = p.stat()
    cache_key = (resolved, st.st_mtime_ns, st.st_size)
    cached = _MEDIA_CACHE.get(cache_key)
    if cached is not None:
        return dict(cached)

    ffprobe = get_ffprobe_path()
    if not ffprobe:
        raise RuntimeError("未找到 ffprobe，请确认 FFmpeg 已安装")

    cmd = [ffprobe, "-v", "error", "-show_format", "-show_streams", "-of", "json", resolved]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe 执行失败: {proc.stderr.strip()}")

    raw = json.loads(proc.stdout)
    fmt = raw.get("format", {})
    streams = raw.get("streams", [])
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    duration = None
    if fmt.get("duration") not in (None, "N/A"):
        duration = round(float(fmt["duration"]), 4)
    elif v_stream and v_stream.get("duration") not in (None, "N/A"):
        duration = round(float(v_stream["duration"]), 4)

    fps = None
    fps_rational = None
    r_rate_raw = v_stream.get("r_frame_rate") if v_stream else None
    avg_rate_raw = v_stream.get("avg_frame_rate") if v_stream else None
    is_vfr = False
    if v_stream:
        r_frac = timecode._parse_ratio_str(r_rate_raw)
        avg_frac = timecode._parse_ratio_str(avg_rate_raw)
        chosen_frac = avg_frac or r_frac
        if r_frac and avg_frac:
            rel_diff = abs(float(r_frac) - float(avg_frac)) / max(1e-6, float(avg_frac))
            if rel_diff > 0.015:
                is_vfr = True
        if chosen_frac:
            if not is_vfr:
                chosen_frac = timecode.fps_to_fraction(float(chosen_frac)) if abs(float(chosen_frac) - round(float(chosen_frac))) < 1e-3 else chosen_frac
            fps_rational = timecode.format_fps_rational(chosen_frac)
            fps = round(float(chosen_frac), 3)

    source_timecode = None
    for tag_src in ((v_stream.get("tags") if v_stream else None) or {}, fmt.get("tags") or {}):
        if isinstance(tag_src, dict) and tag_src.get("timecode"):
            source_timecode = str(tag_src["timecode"]).strip()
            break

    frame_count = None
    if v_stream and v_stream.get("nb_frames") not in (None, "N/A"):
        try:
            frame_count = int(v_stream["nb_frames"])
        except ValueError:
            frame_count = None
    start_pts_sec = 0.0
    if v_stream and v_stream.get("start_time") not in (None, "N/A"):
        try:
            start_pts_sec = round(float(v_stream["start_time"]), 6)
        except ValueError:
            start_pts_sec = 0.0

    ext = p.suffix.lower()
    is_image = ext in {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}
    media_type = "image" if is_image else ("video" if v_stream else ("audio" if a_stream else "unknown"))

    coded_w = int(v_stream["width"]) if v_stream and v_stream.get("width") else None
    coded_h = int(v_stream["height"]) if v_stream and v_stream.get("height") else None
    rotation = 0
    if v_stream:
        tags = v_stream.get("tags") or {}
        if tags.get("rotate") not in (None, ""):
            try:
                rotation = int(round(float(tags["rotate"])))
            except (TypeError, ValueError):
                rotation = 0
        if rotation == 0:
            for sd in v_stream.get("side_data_list") or []:
                if isinstance(sd, dict) and sd.get("rotation") is not None:
                    try:
                        rotation = int(round(float(sd["rotation"])))
                        break
                    except (TypeError, ValueError):
                        pass

    eff_w, eff_h = coded_w, coded_h
    if coded_w and coded_h and (abs(rotation) % 180) == 90:
        eff_w, eff_h = coded_h, coded_w

    orientation = None
    if eff_w and eff_h:
        orientation = "portrait" if eff_h > eff_w else ("landscape" if eff_w > eff_h else "square")

    result = {
        "path": resolved,
        "name": p.name,
        "media_type": media_type,
        "duration_sec": duration,
        "size_bytes": st.st_size,
        "width": eff_w,
        "height": eff_h,
        "coded_width": coded_w,
        "coded_height": coded_h,
        "rotation": rotation,
        "orientation": orientation,
        "fps": fps,
        "fps_rational": fps_rational,
        "r_frame_rate": r_rate_raw,
        "avg_frame_rate": avg_rate_raw,
        "is_vfr": is_vfr,
        "frame_count": frame_count,
        "audio_start_sec": float(a_stream["start_time"]) if a_stream and a_stream.get("start_time") not in (None,"N/A") else None,
        "audio_duration_sec": float(a_stream["duration"]) if a_stream and a_stream.get("duration") not in (None,"N/A") else None,
        "start_pts_sec": start_pts_sec,
        "source_timecode": source_timecode,
        "video_codec": v_stream.get("codec_name") if v_stream else None,
        "has_audio": a_stream is not None,
        "audio_codec": a_stream.get("codec_name") if a_stream else None,
        "sample_rate": int(a_stream["sample_rate"]) if a_stream and a_stream.get("sample_rate") else None,
    }
    if len(_MEDIA_CACHE) >= _MEDIA_CACHE_MAX:
        _MEDIA_CACHE.clear()
    _MEDIA_CACHE[cache_key] = result
    return dict(result)


def list_projects(include_jianying_drafts: bool = True, drafts_dir: str | None = None) -> dict[str, Any]:
    managed: list[dict[str, Any]] = []
    for f in sorted(PROJECTS_DIR.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            managed.append(
                {
                    "project_id": data["project_id"],
                    "name": data["name"],
                    "width": data["width"],
                    "height": data["height"],
                    "fps": data["fps"],
                    "node_count": len(data.get("nodes", [])),
                    "last_synced_draft": data.get("last_synced_draft"),
                    "updated_at": data.get("updated_at"),
                }
            )
        except Exception:
            continue

    jianying_drafts: list[dict[str, Any]] = []
    resolved_dir = detect_jianying_drafts_dir(drafts_dir) if include_jianying_drafts else None
    if include_jianying_drafts and resolved_dir and resolved_dir.exists():
        from .sync_guard import _is_plain_json_draft
        for d in sorted(
            (x for x in resolved_dir.iterdir() if x.is_dir()),
            key=lambda x: x.stat().st_mtime,
            reverse=True,
        )[:100]:
            dc = d / "draft_content.json"
            if dc.is_file():
                fmt = "plain_json" if _is_plain_json_draft(d) else "encrypted_by_jianying"
            else:
                fmt = "no_draft_content"
            jianying_drafts.append(
                {
                    "draft_name": d.name,
                    "path": str(d),
                    "draft_format": fmt,
                    "modified_at": datetime.fromtimestamp(d.stat().st_mtime).astimezone().isoformat(timespec="seconds"),
                }
            )

    return {
        "managed_projects": managed,
        "jianying_drafts_dir": str(resolved_dir) if resolved_dir else None,
        "jianying_drafts_count": len(jianying_drafts),
        "jianying_drafts_sample": jianying_drafts[:30],
    }


def create_project(
    name: str,
    width: int = 1080,
    height: int = 1920,
    fps: int | float | str = 30,
    overwrite: bool = False,
    auto_sync_jianying: bool = True,
) -> dict[str, Any]:
    if any(type(v) is not int or v <= 0 for v in (width,height)):
        raise ValueError("工程宽高必须是正整数")
    clean_name = _sanitize_name(name)
    project_id = clean_name
    path = _project_file(project_id)
    if path.exists() and not overwrite:
        raise FileExistsError(f"托管项目已存在: {project_id}（如需覆盖请传 overwrite=True）")

    fps_frac = timecode.fps_to_fraction(fps)
    if not 1 <= fps_frac <= 240:
        raise ValueError("工程帧率必须在 1–240 之间")
    fps_val: int | float = int(fps_frac) if fps_frac.denominator == 1 else round(float(fps_frac), 6)
    fps_rat = timecode.format_fps_rational(fps_frac)

    project = {
        "project_id": project_id,
        "name": clean_name,
        "width": int(width),
        "height": int(height),
        "fps": fps_val,
        "fps_rational": fps_rat,
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
        "last_synced_draft": None,
        "nodes": [],
    }
    with project_guard(project_id):
        if path.exists():
            if not overwrite:raise FileExistsError(project_id)
            if json.loads(path.read_bytes()).get("last_synced_draft"):raise ValueError("禁止重置已跟踪草稿，请另建工程")
        from . import sync_guard
        if sync_guard._baseline_file(project_id).exists():raise ValueError("已存在草稿基线，不覆盖")
        save_project(project,_locked=True)

    sync_result = sync_to_jianying(project_id, allow_replace=False) if auto_sync_jianying else None
    return {
        "project_id": project_id,
        "name": clean_name,
        "width": width,
        "height": height,
        "fps": fps_val,
        "fps_rational": fps_rat,
        "state_file": str(path),
        "sync_result": sync_result,
    }


def _next_node_id(track_type: str) -> str:
    return f"{track_type}_{uuid.uuid4().hex[:8]}"


def _timeline_end_for_track(project: dict[str, Any], track_type: str, track_name: str) -> float:
    end = 0.0
    for n in project.get("nodes", []):
        if n.get("track_type") == track_type and n.get("track_name") == track_name:
            end = max(end, float(n["start_sec"]) + float(n["duration_sec"]))
    return round(end, 4)


def _reject_forbidden_timeline_media(file_path: str) -> None:
    p = Path(file_path)
    if p.name.lower() in catalog.COVER_FILENAMES:
        raise ValueError("禁止把资源封面缩略图放进时间线，请改用剪映原生效果参数")
    try:
        rp = p.resolve()
    except OSError:
        rp = p
    for croot in (catalog.get_cache_root(), catalog.ROOT):
        try:
            rc = croot.resolve()
        except OSError:
            rc = croot
        if rp == rc or rc in rp.parents:
            raise ValueError("禁止将剪映缓存目录内的封面或内部效果资源文件直接放入时间线")


def add_video_clip(
    project_id: str,
    file_path: str,
    start_sec: float | None = None,
    duration_sec: float | None = None,
    source_start_sec: float = 0.0,
    track_name: str = "video_main",
    speed: float = 1.0,
    volume: float = 1.0,
    scale_x: float = 1.0,
    scale_y: float = 1.0,
    transform_x: float = 0.0,
    transform_y: float = 0.0,
    rotation: float = 0.0,
    alpha: float = 1.0,
    flip_horizontal: bool = False,
    flip_vertical: bool = False,
    transition_name: str | None = None,
    transition_duration_sec: float = 0.5,
    intro_animation: str | None = None,
    intro_duration_sec: float | None = None,
    outro_animation: str | None = None,
    outro_duration_sec: float | None = None,
    group_animation: str | None = None,
    group_duration_sec: float | None = None,
    filter_name: str | None = None,
    filter_intensity: float = 80.0,
    effects: list[dict[str, Any]] | None = None,
    mask: dict[str, Any] | None = None,
    chroma: dict[str, Any] | None = None,
    background_filling: dict[str, Any] | None = None,
    mix_mode: str | None = None,
    color_adjust: dict[str, Any] | None = None,
    keyframes: list[dict[str, Any]] | None = None,
    label: str | None = None,
    role: str | None = None,
    start_frame: int | None = None,
    duration_frames: int | None = None,
    source_start_frame: int | None = None,
    locked_frames: bool = False,
    speed_curve: dict[str, Any] | None = None,
    color_intent: str | None = None,
) -> dict[str, Any]:
    _reject_forbidden_timeline_media(file_path)
    track_name = tracks.choose("video",track_name,role)
    project = load_project(project_id)
    meta = inspect_media(file_path)
    if meta["media_type"] not in ("video", "image"):
        raise ValueError(f"画面轨仅支持视频或图片素材，当前文件类型为 {meta['media_type']}: {file_path}")
    proj_fps = timecode.project_fps_fraction(project)

    if start_frame is not None:
        if int(start_frame) < 0:
            raise ValueError("start_frame 不能为负数")
        start_sec = timecode.frame_to_sec(int(start_frame), proj_fps)
    elif start_sec is None:
        start_sec = _timeline_end_for_track(project, "video", track_name)

    source_start_us: int | None = None
    source_fps_rat = meta.get("fps_rational")
    if source_start_frame is not None and meta["media_type"] != "image":
        if int(source_start_frame) < 0:
            raise ValueError("source_start_frame 不能为负数")
        ffprobe = get_ffprobe_path()
        if ffprobe:
            pts_info = timecode.resolve_source_frame_pts(meta["path"], int(source_start_frame), ffprobe)
            source_start_sec = float(pts_info["pts_sec"])
            source_start_us = int(pts_info["pts_us"])
            source_fps_rat = pts_info.get("fps_rational") or source_fps_rat
        else:
            src_fps = timecode.fps_to_fraction(source_fps_rat or proj_fps)
            source_start_sec = timecode.frame_to_sec(int(source_start_frame), src_fps)
            source_start_us = timecode.frame_to_us(int(source_start_frame), src_fps)

    if duration_frames is not None:
        if int(duration_frames) <= 0:
            raise ValueError("duration_frames 必须大于 0")
        duration_sec = timecode.frame_to_sec(int(duration_frames), proj_fps)
    elif duration_sec is None:
        if meta["media_type"] == "image":
            duration_sec = 3.0
        elif meta["duration_sec"]:
            avail = max(0.04, float(meta["duration_sec"]) - float(source_start_sec))
            duration_sec = round(avail / max(0.01, float(speed)), 9)
        else:
            duration_sec = 3.0

    _validate_timing(start_sec, duration_sec, source_start_sec, speed)
    norm_color = presets.normalize_color_adjust(color_adjust)

    node = {
        "node_id": _next_node_id("vid"),
        "track_type": "video",
        "track_name": track_name,
        "label": label or Path(file_path).stem,
        "file_path": meta["path"],
        "media_type": meta["media_type"],
        "start_sec": round(float(start_sec), 9),
        "duration_sec": round(float(duration_sec), 9),
        "source_start_sec": round(float(source_start_sec), 9),
        "speed": float(speed),
        "volume": float(volume),
        "scale_x": float(scale_x),
        "scale_y": float(scale_y),
        "transform_x": float(transform_x),
        "transform_y": float(transform_y),
        "rotation": float(rotation),
        "alpha": float(alpha),
        "flip_horizontal": bool(flip_horizontal),
        "flip_vertical": bool(flip_vertical),
        "transition_name": transition_name,
        "transition_duration_sec": float(transition_duration_sec),
        "intro_animation": intro_animation,
        "intro_duration_sec": intro_duration_sec,
        "outro_animation": outro_animation,
        "outro_duration_sec": outro_duration_sec,
        "group_animation": group_animation,
        "group_duration_sec": group_duration_sec,
        "filter_name": filter_name,
        "filter_intensity": float(filter_intensity),
        "effects": effects or [],
        "mask": mask,
        "chroma": chroma,
        "background_filling": background_filling,
        "mix_mode": mix_mode,
        "color_adjust": norm_color,
        "keyframes": keyframes or [],
    }
    if start_frame is not None:
        node["start_frame"] = int(start_frame)
    if duration_frames is not None:
        node["duration_frames"] = int(duration_frames)
    if source_start_frame is not None:
        node["source_start_frame"] = int(source_start_frame)
    if source_start_us is not None:
        node["source_start_us"] = int(source_start_us)
    if source_fps_rat is not None and (start_frame is not None or duration_frames is not None or source_start_frame is not None):
        node["source_fps_rational"] = source_fps_rat
    if locked_frames:
        node["locked_frames"] = True
    if speed_curve is not None:
        node["speed_curve"] = speed_curve
    if color_intent is not None:
        node["color_intent"] = str(color_intent)
    validate_visual(node)
    tracks.place(project,node)
    project["nodes"].append(node)
    save_project(project)
    return node


def add_audio_clip(
    project_id: str,
    file_path: str,
    start_sec: float | None = None,
    duration_sec: float | None = None,
    source_start_sec: float = 0.0,
    track_name: str = "audio_main",
    speed: float = 1.0,
    volume: float = 1.0,
    fade_in_sec: float = 0.0,
    fade_out_sec: float = 0.0,
    audio_effect: str | None = None,
    tone_effect: str | None = None,
    volume_keyframes: list[dict[str, Any]] | None = None,
    label: str | None = None,
    role: str | None = None,
    start_frame: int | None = None,
    duration_frames: int | None = None,
    source_start_frame: int | None = None,
    locked_frames: bool = False,
    speed_curve: dict[str, Any] | None = None,
) -> dict[str, Any]:
    _reject_forbidden_timeline_media(file_path)
    track_name = tracks.choose("audio",track_name,role,file_path)
    project = load_project(project_id)
    meta = inspect_media(file_path)
    if meta["media_type"] == "image" or not meta.get("has_audio", meta["media_type"] == "audio"):
        raise ValueError(f"音频轨需要包含音轨的音频或视频素材: {file_path}")
    proj_fps = timecode.project_fps_fraction(project)

    if start_frame is not None:
        start_sec = timecode.frame_to_sec(int(start_frame), proj_fps)
    elif start_sec is None:
        start_sec = _timeline_end_for_track(project, "audio", track_name)

    if source_start_frame is not None:
        source_start_sec = timecode.frame_to_sec(int(source_start_frame), proj_fps)

    if duration_frames is not None:
        duration_sec = timecode.frame_to_sec(int(duration_frames), proj_fps)
    elif duration_sec is None:
        if meta["duration_sec"]:
            avail = max(0.04, float(meta["duration_sec"]) - float(source_start_sec))
            duration_sec = round(avail / max(0.01, float(speed)), 9)
        else:
            duration_sec = 3.0

    _validate_timing(start_sec, duration_sec, source_start_sec, speed)

    node = {
        "node_id": _next_node_id("aud"),
        "track_type": "audio",
        "track_name": track_name,
        "label": label or Path(file_path).stem,
        "file_path": meta["path"],
        "start_sec": round(float(start_sec), 9),
        "duration_sec": round(float(duration_sec), 9),
        "source_start_sec": round(float(source_start_sec), 9),
        "speed": float(speed),
        "volume": float(volume),
        "fade_in_sec": float(fade_in_sec),
        "fade_out_sec": float(fade_out_sec),
        "audio_effect": audio_effect,
        "tone_effect": tone_effect,
        "volume_keyframes": volume_keyframes or [],
    }
    if start_frame is not None:
        node["start_frame"] = int(start_frame)
    if duration_frames is not None:
        node["duration_frames"] = int(duration_frames)
    if source_start_frame is not None:
        node["source_start_frame"] = int(source_start_frame)
    if locked_frames:
        node["locked_frames"] = True
    if speed_curve is not None:
        node["speed_curve"] = speed_curve
    tracks.place(project,node)
    project["nodes"].append(node)
    save_project(project)
    return node


_UNSET: Any = object()


def add_text_clip(
    project_id: str,
    text: str,
    start_sec: float | None = None,
    duration_sec: float | None = None,
    track_name: str = "text_main",
    font_name: str | None = None,
    font_size: float | None = None,
    color_hex: str | None = None,
    bold: bool | None = None,
    italic: bool = False,
    align: int = 1,
    border_color_hex: Any = _UNSET,
    border_width: float | None = None,
    background: dict[str, Any] | None = None,
    shadow: dict[str, Any] | None = None,
    intro_animation: str | None = None,
    intro_duration_sec: float | None = None,
    outro_animation: str | None = None,
    outro_duration_sec: float | None = None,
    loop_animation: str | None = None,
    transform_x: float = 0.0,
    transform_y: float | None = None,
    scale_x: float = 1.0,
    scale_y: float = 1.0,
    auto_wrapping: bool = True,
    max_line_width: float | None = None,
    letter_spacing: int | None = None,
    line_spacing: int | None = None,
    alpha: float = 1.0,
    keyframes: list[dict[str, Any]] | None = None,
    label: str | None = None,
    flower: str | dict[str,str] | None = None,
    bubble: str | dict[str,str] | None = None,
    role: str | None = None,
    preset: str | None = None,
    start_frame: int | None = None,
    duration_frames: int | None = None,
    locked_frames: bool = False,
    style_ranges: list[dict[str, Any]] | None = None,
    word_timings: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    project = load_project(project_id)
    proj_fps = timecode.project_fps_fraction(project)
    if start_frame is not None:
        start_sec = timecode.frame_to_sec(int(start_frame), proj_fps)
    if duration_frames is not None:
        duration_sec = timecode.frame_to_sec(int(duration_frames), proj_fps)
    if start_sec is None or duration_sec is None:
        raise ValueError("文字片段必须提供 start_sec/duration_sec 或 start_frame/duration_frames")
    _validate_timing(start_sec, duration_sec)
    ps = presets.resolve_text_preset(preset) if preset else {}
    font_size = float(ps.get("font_size", 8.0) if font_size is None else font_size)
    color_hex = str(ps.get("color_hex", "#FFFFFF") if color_hex is None else color_hex)
    bold = bool(ps.get("bold", False) if bold is None else bold)
    if border_color_hex is _UNSET:
        border_color_hex = ps.get("border_color_hex", "#000000") if preset else "#000000"
    elif isinstance(border_color_hex, str) and border_color_hex.strip().lower() in ("", "none"):
        border_color_hex = None
    border_width = float(ps.get("border_width", 40.0) if border_width is None else border_width)
    if background is None and "background" in ps and ps["background"] is not None:
        background = dict(ps["background"])
    if shadow is None and "shadow" in ps and ps["shadow"] is not None:
        shadow = dict(ps["shadow"])
    transform_y = float(ps.get("transform_y", -0.75) if transform_y is None else transform_y)
    max_line_width = float(ps.get("max_line_width", 0.82) if max_line_width is None else max_line_width)
    letter_spacing = int(ps.get("letter_spacing", 0) if letter_spacing is None else letter_spacing)
    line_spacing = int(ps.get("line_spacing", 0) if line_spacing is None else line_spacing)
    track_name = tracks.choose("text",track_name,role)
    node = {
        "node_id": _next_node_id("txt"),
        "track_type": "text",
        "track_name": track_name,
        "label": label or text[:20],
        "text": text,
        "preset": preset,
        "flower": catalog.resolve("flower",flower),
        "bubble": catalog.resolve("bubble",bubble),
        "start_sec": round(float(start_sec), 9),
        "duration_sec": round(float(duration_sec), 9),
        "font_name": font_name,
        "font_size": float(font_size),
        "color_hex": color_hex,
        "bold": bool(bold),
        "italic": bool(italic),
        "align": int(align),
        "border_color_hex": border_color_hex,
        "border_width": float(border_width),
        "background": background,
        "shadow": shadow,
        "intro_animation": intro_animation,
        "intro_duration_sec": intro_duration_sec,
        "outro_animation": outro_animation,
        "outro_duration_sec": outro_duration_sec,
        "loop_animation": loop_animation,
        "transform_x": float(transform_x),
        "transform_y": float(transform_y),
        "scale_x": float(scale_x),
        "scale_y": float(scale_y),
        "auto_wrapping": bool(auto_wrapping),
        "max_line_width": float(max_line_width),
        "letter_spacing": int(letter_spacing),
        "line_spacing": int(line_spacing),
        "alpha": float(alpha),
        "keyframes": keyframes or [],
    }
    if start_frame is not None:
        node["start_frame"] = int(start_frame)
    if duration_frames is not None:
        node["duration_frames"] = int(duration_frames)
    if locked_frames:
        node["locked_frames"] = True
    if style_ranges is not None:
        node["style_ranges"] = style_ranges
    if word_timings is not None:
        node["word_timings"] = word_timings
    validate_visual(node)
    tracks.place(project,node)
    project["nodes"].append(node)
    save_project(project)
    return node


def auto_duck_bgm(
    project_id: str,
    bgm_node_id: str,
    voice_track_name: str = "audio_voice",
    normal_volume: float = 0.6,
    duck_volume: float = 0.18,
    ramp_sec: float = 0.25,
) -> dict[str, Any]:
    """根据人声轨道片段自动给 BGM 打音量闪避关键帧（说话时压低、停顿回升）。"""
    project = load_project(project_id)
    bgm = next((n for n in project["nodes"] if n["node_id"] == bgm_node_id and n["track_type"] == "audio"), None)
    if not bgm:
        raise KeyError(f"未找到音频节点: {bgm_node_id}")

    voice_clips = sorted(
        [n for n in project["nodes"] if n["track_type"] == "audio" and n["track_name"] == voice_track_name],
        key=lambda x: float(x["start_sec"]),
    )
    if not voice_clips:
        # 若没有独立人声轨，尝试参考带音量的主视频轨
        voice_clips = sorted(
            [n for n in project["nodes"] if n["track_type"] == "video" and float(n.get("volume", 1.0)) > 0],
            key=lambda x: float(x["start_sec"]),
        )

    bgm_start = float(bgm["start_sec"])
    bgm_dur = float(bgm["duration_sec"])
    bgm_end = bgm_start + bgm_dur

    # 合并相邻人声区间
    intervals: list[list[float]] = []
    for vc in voice_clips:
        s = max(bgm_start, float(vc["start_sec"]))
        e = min(bgm_end, float(vc["start_sec"]) + float(vc["duration_sec"]))
        if e <= s:
            continue
        if intervals and s - intervals[-1][1] <= ramp_sec * 2:
            intervals[-1][1] = max(intervals[-1][1], e)
        else:
            intervals.append([s, e])

    kfs: list[dict[str, float]] = [{"time_offset_sec": 0.0, "volume": float(normal_volume)}]
    for s, e in intervals:
        rel_s = round(max(0.0, s - bgm_start), 3)
        rel_e = round(min(bgm_dur, e - bgm_start), 3)
        pre_s = round(max(0.0, rel_s - ramp_sec), 3)
        post_e = round(min(bgm_dur, rel_e + ramp_sec), 3)
        if pre_s > 0:
            kfs.append({"time_offset_sec": pre_s, "volume": float(normal_volume)})
        kfs.append({"time_offset_sec": rel_s, "volume": float(duck_volume)})
        kfs.append({"time_offset_sec": rel_e, "volume": float(duck_volume)})
        if post_e < bgm_dur:
            kfs.append({"time_offset_sec": post_e, "volume": float(normal_volume)})

    # 按时间去重排序
    dedup: dict[float, float] = {}
    for item in sorted(kfs, key=lambda x: x["time_offset_sec"]):
        dedup[item["time_offset_sec"]] = item["volume"]

    bgm["volume_keyframes"] = [{"time_offset_sec": t, "volume": v} for t, v in sorted(dedup.items())]
    save_project(project)
    return {
        "bgm_node_id": bgm_node_id,
        "voice_intervals_count": len(intervals),
        "keyframes_count": len(bgm["volume_keyframes"]),
        "volume_keyframes": bgm["volume_keyframes"],
    }


def _parse_srt_time(ts: str) -> float:
    m = re.match(r"(\d+):(\d+):(\d+)[,.](\d+)", ts.strip())
    if not m:
        raise ValueError(f"无法解析 SRT 时间戳: {ts}")
    h, mi, s = int(m.group(1)), int(m.group(2)), int(m.group(3))
    frac = float("0." + m.group(4))
    return round(h * 3600 + mi * 60 + s + frac, 4)


def import_srt(
    project_id: str,
    srt_path: str,
    track_name: str = "text_subtitles",
    time_offset_sec: float = 0.0,
    font_name: str | None = None,
    font_size: float | None = None,
    color_hex: str | None = None,
    border_color_hex: Any = _UNSET,
    background: dict[str, Any] | None = None,
    transform_y: float | None = None,
    preset: str | None = None,
) -> dict[str, Any]:
    p = Path(srt_path)
    if not p.is_file():
        raise FileNotFoundError(f"SRT 文件不存在: {srt_path}")
    raw = p.read_text(encoding="utf-8-sig")
    blocks = re.split(r"\r?\n\r?\n+", raw.strip())
    eff_transform_y = (-0.78 if preset is None else None) if transform_y is None else transform_y
    added = []
    with edit_batch(project_id):
        for block in blocks:
            lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
            if len(lines) < 2:
                continue
            time_line_idx = 1 if "-->" in lines[1] else (0 if "-->" in lines[0] else -1)
            if time_line_idx < 0:
                continue
            start_str, end_str = lines[time_line_idx].split("-->", 1)
            st = _parse_srt_time(start_str) + float(time_offset_sec)
            et = _parse_srt_time(end_str) + float(time_offset_sec)
            txt = "\n".join(lines[time_line_idx + 1 :])
            if et <= 0 or et <= st or not txt:
                continue
            clamped_st = max(0.0, st)
            node = add_text_clip(
                project_id=project_id,
                text=txt,
                start_sec=clamped_st,
                duration_sec=round(et - clamped_st, 4),
                track_name=track_name,
                font_name=font_name,
                font_size=font_size,
                color_hex=color_hex,
                border_color_hex=border_color_hex,
                background=background,
                transform_y=eff_transform_y,
                preset=preset,
            )
            added.append(node["node_id"])
    return {"imported_count": len(added), "node_ids": added, "track_name": track_name}


def digest(value):
    data = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def revision(project):
    return digest({k: project[k] for k in ("project_id", "width", "height", "fps", "nodes")})


def find_nodes(
    project_id: str,
    track_type: str = "all",
    keywords: str | None = None,
    node_id: str | None = None,
) -> dict[str, Any]:
    project = load_project(project_id)
    nodes = project.get("nodes", [])
    if node_id:
        matched = [n for n in nodes if n.get("node_id") == node_id]
    else:
        matched = [n for n in nodes if track_type == "all" or n.get("track_type") == track_type]
        if keywords:
            terms = [t.strip().lower() for t in keywords.split("|") if t.strip()]
            matched = [
                n
                for n in matched
                if any(term in json.dumps(n, ensure_ascii=False).lower() for term in terms)
            ]
    matched.sort(key=lambda x: (x.get("track_type", ""), x.get("track_name", ""), float(x.get("start_sec", 0))))
    total_duration = max((float(n["start_sec"]) + float(n["duration_sec"]) for n in nodes), default=0.0)
    return {
        "project_id": project["project_id"],
        "total_duration_sec": round(total_duration, 4),
        "revision": revision(project),
        "matched_count": len(matched),
        "nodes": matched,
    }


def validate_visual(n):
    kind=n["track_type"]
    if kind not in ("video","text"):
        return
    if kind=="video" and n.get("group_animation") and (n.get("intro_animation") or n.get("outro_animation")):
        raise ValueError("视频组合动画与入场、出场互斥，请先清除另一种动画")
    length=round(n["duration_sec"]*1000000)
    active=0
    if n.get("caption_animation") and (kind!="text" or any(n.get(k+"_animation") for k in ("intro","outro","loop"))):
        raise ValueError("字幕动画必须独占文字动效")
    for phase in ("intro","outro","group","loop"):
        key=n.get(phase+"_animation")
        if not key:continue
        cat=kind+"_"+phase
        choice=_resolve_enum(ASSET_ENUM_MAP[cat],key) if cat in ASSET_ENUM_MAP else None
        if not choice:
            raise ValueError(f"找不到 {cat} 动画 {key}，请用 search_resources 精确检索")
        if phase=="loop":continue
        sec=n.get(phase+"_duration_sec")
        dur=round(float(sec)*1000000) if sec is not None else (length if phase=="group" else choice.value.duration)
        if dur<=0 or dur>length:
            raise ValueError(f"{key} 时长超出片段，请显式设置 {phase}_duration_sec")
        active+=dur
    if active>length or (n.get("loop_animation") and active>=length):
        raise ValueError("片段没有足够时长容纳入场、循环和出场动画")
    mask=n.get("mask")
    if mask:
        if not isinstance(mask,dict) or not _resolve_enum(draft.MaskType,mask.get("type")):
            raise ValueError("蒙版仅支持线性、镜面、圆形、矩形、爱心、星形")
        if kind!="video":raise ValueError("蒙版仅可设置在画面片段")
        allowed={"type","center_x","center_y","rotation","invert","size","feather"}
        if _resolve_enum(draft.MaskType,mask["type"])==draft.MaskType.矩形:
            allowed.update(["rect_width","round_corner"])
        if set(mask)-allowed:raise ValueError("此蒙版不支持 "+str(set(mask)-allowed))
        for field in ("center_x","center_y","rotation"):
            if field in mask and not math.isfinite(float(mask[field])):raise ValueError(field+" 必须为有限数值")
        for field in ("feather","round_corner"):
            if field in mask and (not math.isfinite(float(mask[field])) or not 0<=float(mask[field])<=100):raise ValueError(field+" 应在 0 至 100")
        for field in ("size","rect_width"):
            if field in mask and (not math.isfinite(float(mask[field])) or not float(mask[field])>0):raise ValueError(field+" 应为正数")
    kfs = n.get("keyframes")
    if kfs is not None:
        if not isinstance(kfs, list):
            raise ValueError("keyframes 必须为列表")
        kf_props: set[str] = set()
        dur_sec = float(n["duration_sec"])
        for kf in kfs:
            if not isinstance(kf, dict) or "property" not in kf or "time_offset_sec" not in kf or "value" not in kf:
                raise ValueError("关键帧项需包含 property、time_offset_sec 和 value")
            t_off = float(kf["time_offset_sec"])
            val = float(kf["value"])
            if not (math.isfinite(t_off) and math.isfinite(val)) or t_off < 0 or t_off > dur_sec + 1e-4:
                raise ValueError(f"关键帧时间偏移 {t_off} 超出片段有效范围 [0, {dur_sec}]")
            pname = str(kf["property"])
            if kind == "text" and pname in presets.TEXT_UNSUPPORTED_KF_PROPS:
                raise ValueError(f"文字片段不支持关键帧属性 {pname}")
            kf_props.add(pname)
        if "uniform_scale" in kf_props and ("scale_x" in kf_props or "scale_y" in kf_props):
            raise ValueError("同一片段关键帧不能同时混用 uniform_scale 与 scale_x/scale_y")


_TIMING_LOCKED_KEYS = {
    "start_sec", "duration_sec", "source_start_sec",
    "start_frame", "duration_frames", "source_start_frame",
    "source_start_us", "source_fps_rational", "speed", "speed_curve",
}


def _normalize_timing_patch(node, result, project):
    if not result.keys() & _TIMING_LOCKED_KEYS:
        return
    for key in ("start_frame","duration_frames","source_start_frame","source_start_us"):
        v = result.get(key)
        if v is not None and (type(v) is not int or v < int(key == "duration_frames")):
            raise ValueError(f"{key} 必须是范围内的整数")
    for key in ("start_sec","duration_sec","source_start_sec","speed"):
        if key in result and (type(result[key]) not in (int,float) or not math.isfinite(result[key])):
            raise ValueError(f"{key} 必须是有限数值")
    fps = timecode.project_fps_fraction(project) if project else None
    def set_sec(k, value):
        if k in result and timecode.sec_to_us(result[k]) != timecode.sec_to_us(value):
            raise ValueError(k+" 与指定帧号或微秒时间不一致")
        result[k] = round(value,9)

    for fk,sk in (("start_frame","start_sec"),("duration_frames","duration_sec")):
        if result.get(fk) is not None:
            if fps is None:
                raise ValueError("按帧修改需要工程时基")
            set_sec(sk, timecode.frame_to_sec(result[fk],fps))
        elif sk in result and node.get(fk) is not None:
            result[fk] = None
    src_keys = {"source_start_frame","source_start_us","source_start_sec","source_fps_rational"}
    if node["track_type"] not in ("audio","video") or node.get("media_type") == "image":
        if result.keys() & src_keys:
            raise ValueError("仅音视频支持修改源入点")
        return
    if "source_fps_rational" in result and result.get("source_start_frame") is None:
        raise ValueError("源帧率由素材决定，请传源入点帧")
    frame = result.get("source_start_frame")
    if frame is not None:
        if fps is None:
            raise ValueError("按帧修改需要工程时基")
        if node["track_type"] == "video":
            probe = get_ffprobe_path()
            if not probe:
                raise RuntimeError("缺少 ffprobe，无法定位源帧")
            pts = timecode.resolve_source_frame_pts(result.get("file_path") or node["file_path"],frame,probe)
            source_sec, source_us = pts["pts_sec"], pts["pts_us"]
            if result.get("source_fps_rational") and result["source_fps_rational"] != pts.get("fps_rational"):
                raise ValueError("源帧率与实际素材不一致")
            result["source_fps_rational"] = pts.get("fps_rational")
        else:
            source_sec, source_us = timecode.frame_to_sec(frame,fps), timecode.frame_to_us(frame,fps)
            if "source_fps_rational" in result:
                result["source_fps_rational"] = timecode.format_fps_rational(fps)
        if result.get("source_start_us") not in (None,source_us):
            raise ValueError("源帧号与微秒入点不一致")
        result["source_start_us"] = source_us
        set_sec("source_start_sec",source_sec)
    elif result.get("source_start_us") is not None or "source_start_sec" in result:
        if node.get("source_start_frame") is not None:
            result["source_start_frame"] = None
        if result.get("source_start_us") is not None:
            set_sec("source_start_sec",result["source_start_us"]/1_000_000)
        elif node.get("source_start_us") is not None:
            result["source_start_us"] = None
    if result.keys() & (src_keys | {"duration_sec","speed"}) and not node.get("speed_curve"):
        values = {**node,**result}
        maximum = inspect_media(values["file_path"]).get("duration_sec")
        end = values.get("source_start_sec",0) + values["duration_sec"] * values.get("speed",1)
        if maximum and end > maximum + .005:
            raise ValueError("源素材尾部越界")


def normalize_patch(node,patch,project=None):
    result=dict(patch)
    node_work=dict(node)
    if node_work.get("locked_frames") and (set(result) & _TIMING_LOCKED_KEYS) and result.get("locked_frames") is not False:
        raise ValueError(f"节点 {node_work.get('node_id')} 已锁定帧(locked_frames=True)，禁止静默更改时间/切点，请先显式解锁(locked_frames=False)")
    if "locked_frames" in result and type(result["locked_frames"]) is not bool:
        raise ValueError("locked_frames 必须是布尔值")
    _normalize_timing_patch(node_work,result,project)
    if "file_path" in result and result["file_path"]:
        _reject_forbidden_timeline_media(str(result["file_path"]))
    for k in ("start_frame", "duration_frames", "locked_frames"):
        if k in result:
            node_work.setdefault(k, None)
    if node_work["track_type"] in ("video", "audio"):
        for k in ("source_start_frame", "source_start_us", "source_fps_rational", "speed_curve"):
            if k in result:
                node_work.setdefault(k, None)
    if node_work["track_type"]=="video":
        node_work.setdefault("color_adjust",None)
        node_work.setdefault("keyframes",[])
        for k in ("color_intent", "color_advanced"):
            if k in result:
                node_work.setdefault(k, None)
        if "color_adjust" in result:
            result["color_adjust"]=presets.normalize_color_adjust(result["color_adjust"])
    if node_work["track_type"]=="text":
        for k, dval in (
            ("flower", None),
            ("bubble", None),
            ("preset", None),
            ("max_line_width", 0.82),
            ("letter_spacing", 0),
            ("line_spacing", 0),
            ("alpha", 1.0),
            ("keyframes", []),
            ("style_ranges", None),
            ("word_timings", None),
            ("caption_animation",None),
        ):
            if k in result or k in ("flower","bubble","preset","max_line_width","letter_spacing","line_spacing","alpha","keyframes"):
                node_work.setdefault(k, dval)
        for field in ("flower","bubble"):
            if field in result:
                result[field]=catalog.resolve(field,result[field])
        if "preset" in result and result["preset"] is not None:
            ps = presets.resolve_text_preset(result["preset"])
            for sk, sv in ps.items():
                if sk not in result:
                    result[sk] = dict(sv) if isinstance(sv, dict) else sv
    if set(result)-node_work.keys() or set(result)&{"node_id","track_type"}:
        raise ValueError("不能修改未知字段、节点编号或类型")
    merged = {**node_work, **result}
    _validate_timing(
        float(merged.get("start_sec", 0.0)),
        float(merged.get("duration_sec", 1.0)),
        float(merged.get("source_start_sec", 0.0)),
        float(merged.get("speed", 1.0)),
    )
    validate_visual(merged)
    for k, v in node_work.items():
        node.setdefault(k, v)
    return result


def nudge_clip_frames(
    project_id: str,
    node_id: str,
    delta_start_frames: int = 0,
    delta_source_start_frames: int = 0,
    delta_duration_frames: int = 0,
    unlock_override: bool = False,
) -> dict[str, Any]:
    """按帧精确微调片段时间线起帧、源入点帧或帧长（支持 ±1/±3/±5 帧，校验首尾边界与锁定帧保护）。"""
    project = load_project(project_id)
    node = next((n for n in project["nodes"] if n["node_id"] == node_id), None)
    if not node:
        raise KeyError(f"未找到节点: {node_id}")
    _nudge_node(project, node, delta_start_frames, delta_source_start_frames, delta_duration_frames, unlock_override)
    save_project(project)
    return dict(revision=revision(project), **{k:node.get(k) for k in (
        "node_id","start_frame","duration_frames","source_start_frame","start_sec","duration_sec","source_start_sec")})


def _nudge_node(project, node, delta_start_frames, delta_source_start_frames, delta_duration_frames, unlock_override):
    node_id = node["node_id"]
    proj_fps = timecode.project_fps_fraction(project)
    if any(type(v) is not int for v in (delta_start_frames,delta_source_start_frames,delta_duration_frames)):
        raise ValueError("帧偏移必须是整数")
    if node.get("locked_frames") and not unlock_override:
        raise ValueError(f"节点 {node_id} 已锁定帧(locked_frames=True)，禁止静默移动；如需修改请传 unlock_override=True")

    cur_sf = node.get("start_frame")
    if cur_sf is None:
        cur_sf = timecode.sec_to_frame(float(node["start_sec"]), proj_fps, mode="nearest")
    cur_df = node.get("duration_frames")
    if cur_df is None:
        cur_df = max(1, timecode.sec_to_frame(float(node["duration_sec"]), proj_fps, mode="nearest"))

    new_sf = int(cur_sf) + int(delta_start_frames)
    new_df = int(cur_df) + int(delta_duration_frames)
    if new_sf < 0:
        raise ValueError(f"时间线起帧不能小于 0（调整后为 {new_sf}）")
    if new_df <= 0:
        raise ValueError(f"片段帧长必须大于 0（调整后为 {new_df}）")

    patch = {}
    if delta_start_frames:
        patch["start_frame"] = new_sf
    if delta_duration_frames:
        patch["duration_frames"] = new_df
    if delta_source_start_frames:
        if node["track_type"] not in ("video","audio") or node.get("media_type") == "image":
            raise ValueError("仅音视频支持源帧微调")
        f = node.get("source_start_frame")
        if f is None:
            sec = float(node.get("source_start_sec",0))
            if node["track_type"] == "video":
                f = timecode.resolve_source_pts_to_frame(node["file_path"],sec,get_ffprobe_path())["source_frame"]
            else:
                f = timecode.sec_to_frame(sec,proj_fps)
        patch["source_start_frame"] = int(f)+delta_source_start_frames
    _normalize_timing_patch(node,patch,project)
    node.update(patch)
    validate_visual(node)


def update_node(project_id: str, node_id: str, patch: dict[str, Any]) -> dict[str, Any]:
    project = load_project(project_id)
    for n in project["nodes"]:
        if n["node_id"] == node_id:
            for k, v in normalize_patch(n,patch,project).items():
                if k in {"node_id", "track_type"}:
                    continue
                n[k] = v
            save_project(project)
            return n
    raise KeyError(f"未找到节点: {node_id}")


def delete_node(project_id: str, node_id: str) -> dict[str, Any]:
    project = load_project(project_id)
    before = len(project["nodes"])
    project["nodes"] = [n for n in project["nodes"] if n["node_id"] != node_id]
    if len(project["nodes"]) == before:
        raise KeyError(f"未找到节点: {node_id}")
    save_project(project)
    return {"deleted": node_id, "remaining_nodes": len(project["nodes"])}


def sync_to_jianying(
    project_id: str,
    draft_name: str | None = None,
    drafts_dir: str | None = None,
    allow_replace: bool = False,
) -> dict[str, Any]:
    from . import sync_guard as sg
    project_id=load_project(project_id)["project_id"]
    if allow_replace or _editing.get():raise ValueError("禁止替换草稿或在编辑事务中同步")
    with project_guard(project_id):
        project=load_project(project_id)
        if project.get("last_synced_draft") or sg._baseline_file(project_id).exists():
            pv=sg.preview_draft_sync(project_id)
            path=Path(pv.get("draft_path") or ".")
            if (pv.get("can_auto_merge") and not pv.get("user_draft_modified")
                and pv.get("baseline_revision")==revision(project)
                and (not draft_name or draft_name==path.name)
                and (not drafts_dir or Path(drafts_dir).resolve()==path.parent.resolve())):
                return dict(status="unchanged",draft_name=path.name,draft_path=str(path),project_id=project_id,project_revision=revision(project))
            raise ValueError("未写入，先 preview_draft_sync 核对差异，再 commit_draft_sync；缺基线须人工核对")
        return _initial_sync(project_id,draft_name,drafts_dir)

def _initial_sync(project_id,draft_name,drafts_dir):
    from . import sync_guard as sg
    project = load_project(project_id)
    target_root = detect_jianying_drafts_dir(drafts_dir)
    if not target_root:
        raise RuntimeError("未找到本机剪映草稿目录，请通过 drafts_dir 参数指定路径")
    target_root.mkdir(parents=True, exist_ok=True)

    final_name = _sanitize_name(draft_name or project["name"])
    target_root=target_root.resolve()
    dest=target_root/final_name
    version=1
    while dest.exists():
        version+=1
        dest=target_root/f"{final_name}_v{version:02}"
    final_name=dest.name
    backup=None
    draft_path=dest
    pf,bf=_project_file(project_id),sg._baseline_file(project_id)
    before=pf.read_bytes()
    rev=revision(project)
    with tempfile.TemporaryDirectory(dir=target_root,prefix=".jy-build-") as temp:
        warnings=_compile(project,Path(temp),final_name)
        staged=Path(temp)/final_name
        sha=sg._draft_content_hash(staged)
        if sha=="missing" or revision(project)!=rev:raise ValueError("编译结果或版本异常")
        from . import consistency as cc
        barrier=cc.start(project_id,"initial_sync",dest)
        try:staged.rename(dest)
        except BaseException:
            barrier.unlink()
            raise
        try:
            project["last_synced_draft"]=str(dest)
            save_project(project,expected_revision=rev,_locked=True)
            baseline_info=sg.record_sync_baseline(project,dest)
            if not baseline_info or baseline_info["project_revision"]!=rev or baseline_info["draft_content_hash"]!=sha:
                raise OSError("基线记录失败")
            sg._verify(project,sg.load_sync_baseline(project_id),dest,sha)
            barrier.unlink()
        except BaseException as exc:
            errors=[]
            try:
                if sg._draft_content_hash(dest)!=sha:raise OSError("草稿有外部变化，已保留")
                dest.rename(staged)
            except OSError as err:errors.append(str(err))
            try:bf.unlink(missing_ok=True)
            except OSError as err:errors.append(str(err))
            try:
                if not pf.exists() or pf.read_bytes()!=before:
                    tmp=pf.with_suffix("."+uuid.uuid4().hex+".rollback")
                    tmp.write_bytes(before)
                    tmp.replace(pf)
                if pf.read_bytes()!=before:errors.append("工程恢复校验失败")
            except OSError as err:errors.append(str(err))
            if errors:
                recovery=pf.with_suffix("."+uuid.uuid4().hex+".recovery")
                recovery.write_bytes(before)
                raise RuntimeError(f"回退未完成 {errors} 原工程: {recovery}") from exc
            barrier.unlink(missing_ok=True)
            raise

    dc = draft_path / "draft_content.json"
    return {
        "status": "synced",
        "project_revision":rev,"draft_content_hash":sha,
        "project_id": project["project_id"],
        "draft_name": final_name,
        "backup": str(backup) if backup else None,
        "draft_path": str(draft_path),
        "draft_content_exists": dc.is_file(),
        "draft_content_bytes": dc.stat().st_size if dc.is_file() else 0,
        "node_count": len(project["nodes"]),
        "sync_baseline": baseline_info,
        "warnings": warnings,
    }


def _resolve_resolution(project: dict[str, Any], resolution: str) -> tuple[int, int]:
    w, h = int(project["width"]), int(project["height"])
    if resolution == "original":
        return (w, h)
    short_map = {"480P": 480, "720P": 720, "1080P": 1080, "2K": 1440, "4K": 2160}
    target_short = short_map.get(resolution)
    if not target_short:
        raise ValueError("分辨率应为 original、480P、720P、1080P、2K 或 4K")
    if w <= h:
        new_w = target_short
        new_h = int(round(h * (target_short / w) / 2) * 2)
    else:
        new_h = target_short
        new_w = int(round(w * (target_short / h) / 2) * 2)
    return (new_w, new_h)


def _publish(temp: Path, target: Path) -> Path:
    # A same-volume hard link publishes the completed file without replacing a concurrent export.
    index = 1
    while True:
        candidate = target if index == 1 else target.with_name(f"{target.stem}_v{index:02}{target.suffix}")
        try:
            if os.name == "nt":
                temp.rename(candidate)
            else:
                os.link(temp, candidate)
            return candidate
        except FileExistsError:
            index += 1


def _tempo(speed):
    if not math.isfinite(speed) or not 0.01 <= speed <= 100:
        raise ValueError("代理变速范围为 0.01 到 100")
    factors = []
    while speed > 2:
        factors.append("atempo=2")
        speed /= 2
    while speed < 0.5:
        factors.append("atempo=0.5")
        speed *= 2
    if speed != 1:
        factors.append(f"atempo={speed:.10g}")
    return ["asetpts=PTS-STARTPTS", *factors]


def export_video(
    project_id: str,
    title: str | None = None,
    directory: str | None = None,
    resolution: str = "original",
    fmt: str = "MP4",
    fps: int | float | str | None = None,
) -> dict[str, Any]:
    """使用本机 FFmpeg 导出帧级精确本地代理视频（有理数时基 + VFR 实测 PTS + 48kHz 采样级音频对齐）。"""
    from . import preview_export

    ffmpeg = get_ffmpeg_path()
    ffprobe = get_ffprobe_path()
    if not ffmpeg:
        raise RuntimeError("未找到 ffmpeg，请确认 FFmpeg 已安装")

    project = load_project(project_id)
    out_w, out_h = _resolve_resolution(project, resolution)
    out_fps_frac = timecode.fps_to_fraction(fps) if fps is not None else timecode.project_fps_fraction(project)
    out_fps_float = float(out_fps_frac)
    out_fps_str = timecode.format_fps_rational(out_fps_frac)
    out_fps_ret: int | float = int(out_fps_frac) if out_fps_frac.denominator == 1 else round(out_fps_float, 6)
    if fmt.upper() not in ("MP4", "MOV") or not 1.0 <= out_fps_float <= 240.0:
        raise ValueError("仅支持 MP4/MOV，帧率 1 到 240")
    ext = "mov" if fmt.upper() == "MOV" else "mp4"

    out_dir = Path(directory) if directory else (BASE_DIR / "exports" / project["project_id"])
    out_dir.mkdir(parents=True, exist_ok=True)
    out_title = _sanitize_name(title or f"{project['name']}_export")
    out_path = out_dir / f"{out_title}.{ext}"

    video_nodes = sorted(
        [n for n in project["nodes"] if n["track_type"] == "video"],
        key=lambda x: (0 if x["track_name"] == "video_main" else 1, float(x["start_sec"])),
    )
    audio_nodes = sorted(
        [n for n in project["nodes"] if n["track_type"] == "audio"],
        key=lambda x: float(x["start_sec"]),
    )
    if not video_nodes:
        raise ValueError("当前工程没有任何视频/图片片段，无法导出视频")

    main_track = video_nodes[0]["track_name"]
    project_rate = timecode.project_fps_fraction(project)

    def _clip_tl_frames(n: dict[str, Any]) -> tuple[int, int]:
        # Timeline frame numbers are never output frame numbers when FPS is overridden.
        left, right = timecode.node_interval(n,project_rate)
        sf = timecode.sec_to_frame(left,out_fps_frac)
        ef = timecode.sec_to_frame(right,out_fps_frac)
        if ef <= sf:
            raise ValueError(f"片段 {n['node_id']} 在目标帧率下不足一帧，请调整帧率或片长")
        return sf, ef-sf

    main_clips = sorted((n for n in video_nodes if n["track_name"] == main_track),
                        key=lambda n:_clip_tl_frames(n)[0])

    video_end_frames = 0
    for n in main_clips:
        sf, df = _clip_tl_frames(n)
        video_end_frames = max(video_end_frames, sf + df)

    audio_end_sec = max((timecode.node_interval(n,project_rate)[1] for n in audio_nodes), default=0)
    audio_end_frames = timecode.sec_to_frame(audio_end_sec, out_fps_frac, mode="ceil") if audio_end_sec > 0 else 0
    total_frames = max(1, video_end_frames, audio_end_frames)
    total_dur = float(Fraction(total_frames, 1) / out_fps_frac)

    inputs: list[str] = []
    filter_parts: list[str] = []
    v_seg_labels: list[str] = []
    audio_labels: list[str] = []
    idx = 0
    cursor_frame = 0
    gap_idx = 0

    def _append_black_gap(n_frames: int) -> None:
        nonlocal gap_idx
        if n_frames <= 0:
            return
        g_lbl = f"gap{gap_idx}"
        gap_idx += 1
        g_dur = float(Fraction(n_frames + 2, 1) / out_fps_frac)
        filter_parts.append(
            f"color=c=black:s={out_w}x{out_h}:r={out_fps_str}:d={g_dur:.6f},"
            f"trim=end_frame={n_frames},setsar=1,format=yuv420p,setpts=PTS-STARTPTS[{g_lbl}]"
        )
        v_seg_labels.append(f"[{g_lbl}]")

    for n in main_clips:
        sf, df = _clip_tl_frames(n)
        if sf > cursor_frame:
            _append_black_gap(sf - cursor_frame)
            cursor_frame = sf
        elif sf < cursor_frame:
            raise ValueError(f"主轨片段 {n['node_id']} 与前段重叠 {cursor_frame - sf} 帧，禁止静默截断")

        st_exact = float(Fraction(sf, 1) / out_fps_frac)
        dur_exact = float(Fraction(df, 1) / out_fps_frac)
        spd = 1.0 if n.get("media_type") == "image" else float(n.get("speed", 1.0))
        tempo = ",".join(_tempo(spd))
        v_lbl = f"v{idx}"

        if n.get("media_type") == "image":
            inputs.extend(["-loop", "1", "-framerate", out_fps_str, "-t", f"{dur_exact + 0.5:.6f}", "-i", n["file_path"]])
            filter_parts.append(
                f"[{idx}:v]scale={out_w}:{out_h}:force_original_aspect_ratio=decrease,"
                f"pad={out_w}:{out_h}:(ow-iw)/2:(oh-ih)/2:black,setsar=1,format=yuv420p,"
                f"trim=end_frame={df},setpts=PTS-STARTPTS[{v_lbl}]"
            )
            v_seg_labels.append(f"[{v_lbl}]")
        else:
            meta = inspect_media(n["file_path"])
            is_vfr = bool(meta.get("is_vfr"))
            src_fps_frac = timecode.fps_to_fraction(meta["fps_rational"]) if meta.get("fps_rational") else out_fps_frac
            base_pts = float(meta.get("start_pts_sec") or 0.0)

            # 计算精确源入点（CFR 优先帧号/有理数；VFR 优先真实数据包 PTS）
            if n.get("source_start_frame") is not None and ffprobe:
                pinfo = timecode.resolve_source_frame_pts(n["file_path"], int(n["source_start_frame"]), ffprobe)
                src_st_exact = float(pinfo["pts_sec"])
                src_f0 = int(n["source_start_frame"])
                is_vfr = bool(pinfo.get("is_vfr"))
            else:
                src_st_exact = float(n.get("source_start_sec", 0.0))
                if not is_vfr:
                    est_f = (src_st_exact - base_pts) * float(src_fps_frac)
                    src_f0 = max(0, int(round(est_f)))
                    # 若原本来自精确帧（误差 < 0.01 帧），还原精确有理数时间，消除 0.4167 历史残留误差
                    if abs(est_f - src_f0) < 0.01:
                        src_st_exact = base_pts + float(Fraction(src_f0, 1) / src_fps_frac)
                else:
                    src_f0 = None

            use_cfr_exact_frame = (
                (not is_vfr)
                and abs(spd - 1.0) < 1e-9
                and src_fps_frac == out_fps_frac
                and src_f0 is not None
            )

            if use_cfr_exact_frame:
                assert src_f0 is not None
                if src_st_exact <= 15.0:
                    inputs.extend(["-i", n["file_path"]])
                    trim_expr = f"trim=start_frame={src_f0}:end_frame={src_f0 + df},setpts=PTS-STARTPTS"
                else:
                    # 超过 15 秒用 -copyts 快速前寻 3 秒，再按精确 PTS-半帧下界截断并取精确帧数
                    pre_seek = max(0.0, src_st_exact - 3.0)
                    eps_half = float(Fraction(1, 2) / src_fps_frac)
                    trim_start = max(0.0, src_st_exact - eps_half)
                    inputs.extend(["-copyts", "-ss", f"{pre_seek:.6f}", "-i", n["file_path"]])
                    trim_expr = f"trim=start={trim_start:.6f},setpts=PTS-STARTPTS,trim=end_frame={df},setpts=PTS-STARTPTS"
                filter_parts.append(
                    f"[{idx}:v]{trim_expr},"
                    f"scale={out_w}:{out_h}:force_original_aspect_ratio=decrease,"
                    f"pad={out_w}:{out_h}:(ow-iw)/2:(oh-ih)/2:black,setsar=1,format=yuv420p,"
                    f"fps=fps={out_fps_str}:round=near,trim=end_frame={df},setpts=PTS-STARTPTS[{v_lbl}]"
                )
            else:
                # 混合帧率 / 变速 / VFR 路径：按精确 PTS 截断（含微秒余量防跳帧），再以 out_fps_str 重采样并锁精确帧数
                src_span = dur_exact * spd
                eps = 0.0005 if is_vfr else float(Fraction(1, 3) / max(src_fps_frac, Fraction(1, 1)))
                trim_s = max(0.0, src_st_exact - eps)
                trim_e = src_st_exact + src_span + eps
                if src_st_exact <= 15.0:
                    inputs.extend(["-i", n["file_path"]])
                else:
                    pre_seek = max(0.0, src_st_exact - 3.0)
                    inputs.extend(["-copyts", "-ss", f"{pre_seek:.6f}", "-i", n["file_path"]])
                filter_parts.append(
                    f"[{idx}:v]trim=start={trim_s:.6f}:end={trim_e:.6f},setpts=(PTS-STARTPTS)/{spd:.9g},"
                    f"fps=fps={out_fps_str}:round=near,"
                    f"scale={out_w}:{out_h}:force_original_aspect_ratio=decrease,"
                    f"pad={out_w}:{out_h}:(ow-iw)/2:(oh-ih)/2:black,setsar=1,format=yuv420p,"
                    f"trim=end_frame={df},setpts=PTS-STARTPTS[{v_lbl}]"
                )
            v_seg_labels.append(f"[{v_lbl}]")

            if float(n.get("volume", 1.0)) > 0 and meta.get("has_audio"):
                a_lbl = f"va{idx}"
                delay_samples = int(round(st_exact * 48000))
                vol = float(n.get("volume", 1.0))
                a_src_s = max(0.0, src_st_exact)
                a_src_d = dur_exact * spd
                filter_parts.append(
                    f"[{idx}:a]atrim=start={a_src_s:.6f}:duration={a_src_d:.6f},"
                    f"{tempo},atrim=duration={dur_exact:.6f},volume={vol:.4f},"
                    f"aresample=48000,adelay={delay_samples}S:all=1,asetpts=N/SR/TB[{a_lbl}]"
                )
                audio_labels.append(f"[{a_lbl}]")

        cursor_frame += df
        idx += 1

    if cursor_frame < total_frames:
        _append_black_gap(total_frames - cursor_frame)

    if len(v_seg_labels) == 1:
        cur_v = v_seg_labels[0].strip("[]")
    else:
        # concat cannot infer duration from a one-frame segment. Rebuild timestamps
        # from the exact frame sequence, not from per-segment observed PTS.
        filter_parts.append(f"{''.join(v_seg_labels)}concat=n={len(v_seg_labels)}:v=1:a=0,"
                            f"settb=expr={out_fps_frac.denominator}/{out_fps_frac.numerator},setpts=N[vout]")
        cur_v = "vout"

    for n in audio_nodes:
        st = float(n["start_sec"])
        dur = float(n["duration_sec"])
        src_st = float(n.get("source_start_sec", 0.0))
        vol = float(n.get("volume", 1.0))
        speed = float(n.get("speed", 1.0))
        if src_st <= 15.0:
            inputs.extend(["-i", n["file_path"]])
            a_trim = f"atrim=start={src_st:.6f}:duration={dur * speed:.6f}"
        else:
            pre_seek = max(0.0, src_st - 2.0)
            inputs.extend(["-copyts", "-ss", f"{pre_seek:.6f}", "-i", n["file_path"]])
            a_trim = f"atrim=start={src_st:.6f}:duration={dur * speed:.6f}"
        a_lbl = f"a{idx}"
        delay_samples = int(round(st * 48000))
        af = [a_trim, *_tempo(speed), f"atrim=duration={dur:.6f}", f"volume={vol:.4f}"]
        fi = float(n.get("fade_in_sec", 0.0))
        fo = float(n.get("fade_out_sec", 0.0))
        if fi > 0:
            af.append(f"afade=t=in:st=0:d={fi:.4f}")
        if fo > 0 and dur > fo:
            af.append(f"afade=t=out:st={dur - fo:.4f}:d={fo:.4f}")
        af.extend(["aresample=48000", f"adelay={delay_samples}S:all=1", "asetpts=N/SR/TB"])
        filter_parts.append(f"[{idx}:a]{','.join(af)}[{a_lbl}]")
        audio_labels.append(f"[{a_lbl}]")
        idx += 1

    cmd = [ffmpeg, "-y", "-nostdin", *inputs]
    if audio_labels:
        filter_parts.append(
            f"{''.join(audio_labels)}amix=inputs={len(audio_labels)}:duration=longest:normalize=0,"
            f"apad=whole_len={round(total_dur*48000)},atrim=end_sample={round(total_dur*48000)},asetpts=N/SR/TB[aout]"
        )
        cmd.extend(["-filter_complex", ";".join(filter_parts), "-map", f"[{cur_v}]", "-map", "[aout]"])
    else:
        cmd.extend(["-filter_complex", ";".join(filter_parts), "-map", f"[{cur_v}]"])

    cmd.extend([
        "-r", out_fps_str,
        "-fps_mode", "cfr",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", "-crf", "20",
    ])
    if audio_labels:
        cmd.extend(["-c:a", "aac", "-ar", "48000", "-b:a", "192k"])

    with tempfile.TemporaryDirectory(dir=out_dir) as work:
        staged = Path(work) / ("render." + ext)
        proc = subprocess.run([*cmd, str(staged)], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
        if proc.returncode:
            raise RuntimeError(f"FFmpeg 导出失败: {proc.stderr[-1500:]}")
        meta = inspect_media(str(staged))
        checks = check_specs(meta, out_w, out_h, out_fps_float, total_dur, bool(audio_labels))
        if meta.get("frame_count") != total_frames:
            checks.append(f"期望 {total_frames} 帧，实际 {meta.get('frame_count')} 帧")
        if audio_labels and (abs(meta.get("audio_start_sec") or 0) > .05
                             or abs((meta.get("audio_duration_sec") or 0)-total_dur) > .05):
            checks.append("混音轨起点或时长异常")
        if checks:
            raise RuntimeError("代理核验异常 " + ", ".join(checks))
        out_path = _publish(staged, out_path)

    fidelity = preview_export.build_rendering_fidelity(project, main_track, renderer="ffmpeg_proxy")
    return {
        "status": "exported",
        "kind": "ffmpeg_proxy",
        "revision": revision(project),
        "actual_duration_sec": meta["duration_sec"],
        "actual_frames": meta["frame_count"],
        "expected_frames": total_frames,
        "omitted_nodes": [n["node_id"] for n in project["nodes"] if n["track_type"] in ("text","sticker") or (n["track_type"] == "video" and n["track_name"] != main_track)],
        "rendering_fidelity": fidelity,
        "output_path": str(out_path),
        "size_bytes": out_path.stat().st_size,
        "duration_sec": round(total_dur, 6),
        "resolution": f"{out_w}x{out_h}",
        "fps": out_fps_ret,
        "fps_rational": out_fps_str,
        "note": fidelity["preview_limitations"],
    }


def _check_preview_revision(project, synced):
    from . import sync_guard
    pid = project["project_id"]
    rev = revision(project)
    info = sync_guard.preview_draft_sync(pid)
    baseline = sync_guard.load_sync_baseline(pid)
    if (not baseline or info.get("project_revision") != rev or baseline.get("project_revision") != rev
            or info.get("conflicts") or info.get("missing_source_baselines")
            or info.get("agent_changes") or info.get("user_changes")
            or info.get("user_draft_modified") or not info.get("expected_draft_hash")
            or Path(info["draft_path"]).resolve()!=Path(synced).resolve()):
        raise ValueError("草稿与当前工程版本未确认一致，请先预览并核对同步")
    return info


def _verify_preview_revision(project, synced, info):
    from . import sync_guard
    if info.get("draft_format") == "plain_json":
        after = sync_guard._draft_content_hash(Path(synced))
    else:
        from .native_text import fingerprint
        after = fingerprint(Path(synced))
    latest = load_project(project["project_id"])
    if (after != info["expected_draft_hash"] or revision(latest) != revision(project)
            or latest.get("last_synced_draft") != str(synced)):
        raise ValueError("预览期间工程或草稿已变化，请重新核对")


def preview_frames(
    project_id: str,
    timestamps_sec: list[float] | None = None,
    count: int = 4,
    output_dir: str | None = None,
    make_grid: bool = True,
    renderer: str = "auto",
) -> dict[str, Any]:
    """抽取时间线预览帧并生成 3×2 深灰底宫格图（renderer='auto' 在已同步剪映 12 草稿时可选用原生渲染，否则自动走 FFmpeg 代理）。"""
    if renderer not in ("auto", "lyra", "ffmpeg"):
        raise ValueError("renderer 仅支持 auto、lyra 或 ffmpeg")

    project = load_project(project_id)
    rev = revision(project)
    preview_dir = Path(output_dir) if output_dir else (BASE_DIR / "previews" / _sanitize_name(project_id))
    snapshot = uuid.uuid4().hex
    preview_dir = preview_dir / snapshot
    preview_dir.mkdir(parents=True, exist_ok=False)

    fallback_reason = None
    # 当显式要求 lyra，或 auto 且本机已装剪映 12 并已同步过当前工程草稿时，尝试零积分原生 VE 渲染
    if renderer in ("auto", "lyra"):
        synced = project.get("last_synced_draft")
        if synced and Path(synced).is_dir():
            try:
                from . import native_bridge
                info = _check_preview_revision(project,synced)
                if native_bridge.detect_jianying_installation().get("lyra_available"):
                    lyra_res = native_bridge.render_lyra_preview(
                        draft_name_or_path=str(synced),
                        timestamps_sec=timestamps_sec,
                        count=count,
                        layout="both" if make_grid else "frames",
                        columns=min(3, max(1, int(count if not timestamps_sec else len(timestamps_sec)))),
                        rows=2,
                        short_side=480,
                        output_dir=str(preview_dir),
                    )
                    if lyra_res.get("frames") or lyra_res.get("grid_image_path"):
                        _verify_preview_revision(project,synced,info)
                        return {
                            "project_id": project_id,
                            "snapshot_id": snapshot,
                            "revision": rev,
                            "renderer": "lyra_native_ve",
                            "proxy_video": None,
                            "frames": lyra_res.get("frames") or [],
                            "grid_image_path": lyra_res.get("grid_image_path"),
                            "grids": lyra_res.get("grids") or [],
                            "omitted_nodes": [],
                            "note": lyra_res.get("note", "由剪映 12 原生引擎离线渲染，含花字/特效/滤镜/转场。"),
                        }
                raise ValueError("原生渲染不可用或未返回画面")
            except Exception as exc:
                if renderer == "lyra":
                    raise
                fallback_reason = str(exc)
        elif renderer == "lyra":
            raise ValueError("renderer='lyra' 需要先对工程执行 sync_to_jianying 同步到剪映草稿箱")

    ffmpeg = get_ffmpeg_path()
    if not ffmpeg:
        raise RuntimeError("未找到 ffmpeg")

    exp = export_video(project_id, title="_preview_proxy", directory=str(preview_dir), resolution="720P", fmt="MP4")
    proxy_mp4 = exp["output_path"]
    dur = float(exp["actual_duration_sec"])

    if not timestamps_sec:
        n = max(1, min(int(count), 12))
        timestamps_sec = [round(dur * (i + 0.5) / n, 2) for i in range(n)]

    frames: list[dict[str, Any]] = []
    for i, ts in enumerate(timestamps_sec):
        ts_clamped = max(0.0, min(float(ts), max(0.0, dur - max(0.05, 1.1 / exp["fps"]))))
        img_path = preview_dir / f"frame_{i:02d}_{ts_clamped:.2f}s.jpg"
        cmd = [ffmpeg, "-y", "-ss", f"{ts_clamped:.3f}", "-i", proxy_mp4, "-frames:v", "1", "-q:v", "3", str(img_path)]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
        if proc.returncode == 0 and img_path.is_file():
            frames.append({"timestamp_sec": ts_clamped, "image_path": str(img_path)})
        else:
            raise RuntimeError(f"第 {i+1} 帧抽取失败 {proc.stderr[-300:]}")

    grid_path: str | None = None
    grid_meta: dict[str, Any] | None = None
    if make_grid and frames:
        try:
            from . import visual_grid

            cells = [
                {"label": f"#{idx + 1}  {fr['timestamp_sec']:.2f}s", "image_path": fr["image_path"]}
                for idx, fr in enumerate(frames)
            ]
            g_bytes, _, grid_meta = visual_grid.compose_contact_sheet(
                cells,
                columns=min(3, len(cells)),
                cell_width=360,
                cell_height=270,
                output_format="JPEG",
            )
            gp = preview_dir / "contact_sheet_grid.jpg"
            gp.write_bytes(g_bytes)
            grid_path = str(gp)
        except Exception:
            grid_path = None

    return {
        "project_id": project_id,
        "snapshot_id": snapshot,
        "revision": exp["revision"],
        "renderer": "ffmpeg_proxy",
        "proxy_video": proxy_mp4,
        "native_fallback_reason": fallback_reason,
        "frames": frames,
        "grid_image_path": grid_path,
        "grid_meta": grid_meta,
        "omitted_nodes": exp["omitted_nodes"],
        "note": "仅主画面与基础混音，未模拟叠加画面、文字、原生效果、关键帧和转场；已同步草稿且本机装有剪映 12 时可自动走原生渲染。",
    }


def _apply_v32_draft_extensions(dc_path: Path, project: dict[str, Any], seg_meta: list[tuple[dict[str, Any], str, str]]) -> None:
    """将局部字符样式（style_ranges）与变速曲线（speed_curve）以原生剪映草稿结构写入 draft_content.json。"""
    need_patch = any(n.get("caption_animation") or n.get("style_ranges") or n.get("speed_curve") for n, _, _ in seg_meta)
    if not need_patch:
        return
    dc = json.loads(dc_path.read_text(encoding="utf-8"))
    mats = dc.get("materials") or {}
    texts_by_id = {m.get("id"): m for m in (mats.get("texts") or []) if isinstance(m, dict)}
    speeds_by_id = {m.get("id"): m for m in (mats.get("speeds") or []) if isinstance(m, dict)}
    segs_by_id: dict[str, dict[str, Any]] = {}
    for tr in dc.get("tracks") or []:
        for seg in tr.get("segments") or []:
            if seg.get("id"):
                segs_by_id[seg["id"]] = seg

    for n, seg_id, mat_id in seg_meta:
        if n.get("caption_animation"):
            m=texts_by_id[mat_id]
            text=n["text"]
            if not text:raise ValueError("字幕动画需要非空文字")
            words=n.get("word_timings") or []
            if words and "".join(w["text"] for w in words)!=text:raise ValueError("字时序与原文不一致，保留原文并停止")
            if not words:
                words=[dict(text=c,start_sec=n["start_sec"]+i*n["duration_sec"]/len(text),
                    end_sec=n["start_sec"]+(i+1)*n["duration_sec"]/len(text)) for i,c in enumerate(text)]
            dur_ms = max(1, round(n["duration_sec"] * 1000))
            starts=[round(1000*(w["start_sec"]-n["start_sec"])) for w in words]
            ends=[round(1000*(w["end_sec"]-n["start_sec"])) for w in words]
            adj_ends = [a + 1 if (b == a and a >= 0 and a + 1 <= dur_ms and w["end_sec"] > w["start_sec"]) else b for a, b, w in zip(starts, ends, words)]
            if any(a<0 or b<=a or b>dur_ms for a,b in zip(starts,adj_ends)):
                raise ValueError("字时序超出字幕范围")
            m["words"]=dict(start_time=starts,end_time=adj_ends,text=[w["text"] for w in words])
        # 1. 原生可编辑文字局部字色/字号/加粗（styles 区间拆分）
        if n["track_type"] == "text" and n.get("style_ranges") and mat_id in texts_by_id:
            tmat = texts_by_id[mat_id]
            try:
                cobj = json.loads(tmat["content"])
                text_str = str(cobj.get("text") or "")
                tlen = len(text_str)
                base_styles = cobj.get("styles") or []
                if tlen > 0 and base_styles:
                    base = base_styles[0]
                    # 收集切点构建不重叠分段
                    pts = {0, tlen}
                    norm_ranges: list[dict[str, Any]] = []
                    for sr in n["style_ranges"]:
                        a = max(0, min(tlen, int(sr["start"])))
                        b = max(0, min(tlen, int(sr["end"])))
                        if b > a:
                            pts.add(a)
                            pts.add(b)
                            norm_ranges.append({**sr, "start": a, "end": b})
                    sorted_pts = sorted(pts)
                    new_styles: list[dict[str, Any]] = []
                    for i in range(len(sorted_pts) - 1):
                        a, b = sorted_pts[i], sorted_pts[i + 1]
                        st_item = json.loads(json.dumps(base))
                        st_item["range"] = [a, b]
                        for sr in norm_ranges:
                            if sr["start"] <= a and b <= sr["end"]:
                                if sr.get("color_hex"):
                                    rgb = list(_hex_to_rgb01(str(sr["color_hex"])))
                                    st_item.setdefault("fill", {}).setdefault("content", {}).setdefault("solid", {})["color"] = rgb
                                if sr.get("font_size") is not None:
                                    st_item["size"] = float(sr["font_size"])
                                if sr.get("bold") is not None:
                                    st_item["bold"] = bool(sr["bold"])
                                if sr.get("italic") is not None:
                                    st_item["italic"] = bool(sr["italic"])
                                if sr.get("underline") is not None:
                                    st_item["underline"] = bool(sr["underline"])
                        new_styles.append(st_item)
                    cobj["styles"] = new_styles
                    tmat["content"] = json.dumps(cobj, ensure_ascii=False)
            except Exception:
                pass

        # 2. 原生变速曲线（curve_speed）
        if n["track_type"] in ("video", "audio") and n.get("speed_curve") and seg_id in segs_by_id:
            sc = n["speed_curve"]
            seg = segs_by_id[seg_id]
            speed_refs = [ref for ref in (seg.get("extra_material_refs") or []) if ref in speeds_by_id]
            if speed_refs:
                sp_mat = speeds_by_id[speed_refs[0]]
                pts = [{"x": round(float(p["x"]), 6), "y": round(float(p["y"]), 6)} for p in (sc.get("points") or [])]
                if len(pts) >= 2:
                    sp_mat["mode"] = 1
                    sp_mat["curve_speed"] = {
                        "id": uuid.uuid4().hex,
                        "name": str(sc.get("name") or "custom_curve"),
                        "speed_points": pts,
                    }

    dc_path.write_text(json.dumps(dc, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def _compile(project, target_root, final_name, *, isolated_probe=False):
    from .dynamic import check_rights
    verified=check_rights(project,isolated_probe=isolated_probe)
    folder = draft.DraftFolder(str(target_root))
    proj_fps_frac = timecode.project_fps_fraction(project)
    script = folder.create_draft(
        final_name,
        int(project["width"]),
        int(project["height"]),
        fps=int(round(float(proj_fps_frac))),
        allow_replace=False,
    )

    tracks_order = tracks.ordered(project["nodes"])
    type_map = {
        "sticker": draft.TrackType.sticker,
        "video": draft.TrackType.video,
        "audio": draft.TrackType.audio,
        "text": draft.TrackType.text,
    }
    track_refs: dict[tuple[str, str], Any] = {}
    for t_type, t_name in tracks_order:
        if t_type in type_map:
            track_refs[(t_type, t_name)] = script.append_track(draft.TrackSpec(type_map[t_type], name=t_name))

    warnings: list[str] = []
    sorted_nodes = sorted(project.get("nodes", []), key=lambda x: float(x["start_sec"]))
    seg_meta: list[tuple[dict[str, Any], str, str]] = []

    for n in sorted_nodes:
        validate_visual(n)
        t_type = n["track_type"]
        t_ref = track_refs.get((t_type, n["track_name"]))
        if t_ref is None:
            continue

        # 帧级精确微秒换算（杜绝 0.4167 -> 416700us 量化偏差）
        tgt_start_us, tgt_dur_us = timecode.target_us(n,proj_fps_frac)
        target_tr = draft.Timerange(tgt_start_us, max(1, tgt_dur_us))

        if t_type=="sticker":
            from pyJianYingDraft.video_segment import StickerSegment
            seg=StickerSegment(n["resource_id"],target_tr)
            script.add_segment(seg,track=t_ref)
            seg_meta.append((n,seg.segment_id,seg.material_id))
        elif t_type == "video":
            src_tr = None
            if n.get("media_type") != "image":
                spd = float(n.get("speed", 1.0))
                if n.get("source_start_us") is not None:
                    src_start_us = int(n["source_start_us"])
                elif n.get("source_start_frame") is not None and n.get("source_fps_rational"):
                    src_start_us = timecode.frame_to_us(int(n["source_start_frame"]), n["source_fps_rational"])
                else:
                    src_start_us = int(round(float(n.get("source_start_sec", 0.0)) * 1_000_000))
                src_dur_us = max(1, int(round(tgt_dur_us * spd)))
                src_tr = draft.Timerange(src_start_us, src_dur_us)
            clip_cfg = draft.ClipSettings(
                alpha=float(n.get("alpha", 1.0)),
                flip_horizontal=bool(n.get("flip_horizontal", False)),
                flip_vertical=bool(n.get("flip_vertical", False)),
                rotation=float(n.get("rotation", 0.0)),
                scale_x=float(n.get("scale_x", 1.0)),
                scale_y=float(n.get("scale_y", 1.0)),
                transform_x=float(n.get("transform_x", 0.0)),
                transform_y=float(n.get("transform_y", 0.0)),
            )
            seg = draft.VideoSegment(
                n["file_path"],
                target_tr,
                source_timerange=src_tr,
                speed=float(n.get("speed", 1.0)) if n.get("media_type") != "image" else None,
                volume=float(n.get("volume", 1.0)),
                clip_settings=clip_cfg,
            )

            # 转场
            seg.target_timerange.duration = tgt_dur_us
            if n.get("transition_name"):
                tr_enum = _resolve_enum(draft.TransitionType, n["transition_name"])
                if tr_enum:
                    seg.add_transition(tr_enum, duration=f"{float(n.get('transition_duration_sec', 0.5))}s")
                else:
                    warnings.append(f"节点 {n['node_id']} 未匹配到转场 '{n['transition_name']}'")

            # 入场/出场/组合动画
            for field, dur_field, enum_cls in [
                ("intro_animation", "intro_duration_sec", draft.IntroType),
                ("outro_animation", "outro_duration_sec", draft.OutroType),
                ("group_animation", "group_duration_sec", draft.GroupAnimationType),
            ]:
                if n.get(field):
                    anim = _resolve_enum(enum_cls, n[field])
                    if anim:
                        d_val = f"{float(n[dur_field])}s" if n.get(dur_field) is not None else None
                        seg.add_animation(anim, duration=d_val)
                    else:
                        warnings.append(f"节点 {n['node_id']} 未匹配到动画 '{n[field]}'")

            # 滤镜
            if n.get("filter_name"):
                flt = _resolve_enum(draft.FilterType, n["filter_name"])
                if flt:
                    seg.add_filter(flt, intensity=float(n.get("filter_intensity", 80.0)))
                else:
                    warnings.append(f"节点 {n['node_id']} 未匹配到滤镜 '{n['filter_name']}'")

            # 画面/人物特效
            for eff in n.get("effects", []):
                eff_name = eff.get("name") if isinstance(eff, dict) else str(eff)
                eff_kind = (eff.get("kind") or eff.get("type") or "scene") if isinstance(eff, dict) else "scene"
                eff_params = eff.get("params") if isinstance(eff, dict) else None
                enum_cls = draft.VideoCharacterEffectType if eff_kind == "character" else draft.VideoSceneEffectType
                ef_enum = _resolve_enum(enum_cls, eff_name)
                if ef_enum:
                    seg.add_effect(ef_enum, params=eff_params)
                else:
                    warnings.append(f"节点 {n['node_id']} 未匹配到特效 '{eff_name}'")

            # 蒙版
            if n.get("mask"):
                mk = n["mask"]
                mk_enum = _resolve_enum(draft.MaskType, mk.get("type"))
                if mk_enum:
                    seg.add_mask(
                        mk_enum,
                        center_x=float(mk.get("center_x", 0.0)),
                        center_y=float(mk.get("center_y", 0.0)),
                        size=float(mk.get("size", 0.5)),
                        rotation=float(mk.get("rotation", 0.0)),
                        feather=float(mk.get("feather", 0.0)),
                        invert=bool(mk.get("invert", False)),
                        rect_width=float(mk["rect_width"]) if mk.get("rect_width") is not None else None,
                        round_corner=float(mk["round_corner"]) if mk.get("round_corner") is not None else None,
                    )
                else:
                    warnings.append(f"节点 {n['node_id']} 未匹配到蒙版 '{mk.get('type')}'")

            # 绿幕抠像
            if n.get("chroma"):
                ch = n["chroma"]
                seg.add_chroma(
                    color=str(ch.get("color", "#00FF00")),
                    intensity=float(ch.get("intensity", 20.0)),
                    shadow=float(ch.get("shadow", 0.0)),
                    edge_smooth=float(ch.get("edge_smooth", 0.0)),
                    spill=float(ch.get("spill", 0.0)),
                )

            # 背景填充
            if n.get("background_filling"):
                bf = n["background_filling"]
                seg.add_background_filling(
                    fill_type=bf.get("fill_type", "blur"),
                    blur=float(bf.get("blur", 0.0625)),
                    color=str(bf.get("color", "#00000000")),
                )

            # 混合模式
            if n.get("mix_mode"):
                mm = _resolve_enum(draft.MixModeType, n["mix_mode"])
                if mm:
                    seg.set_mix_mode(mm)
                else:
                    warnings.append(f"节点 {n['node_id']} 未匹配到混合模式 '{n['mix_mode']}'")

            # 基础调色（brightness / contrast / saturation）
            kf_props = {str(kf.get("property")) for kf in n.get("keyframes", [])}
            for c_prop, c_val in (n.get("color_adjust") or {}).items():
                if c_prop not in kf_props and hasattr(draft.KeyframeProperty, c_prop):
                    seg.add_keyframe(getattr(draft.KeyframeProperty, c_prop), 0, float(c_val))

            # 关键帧
            for kf in n.get("keyframes", []):
                prop_name = kf.get("property")
                if hasattr(draft.KeyframeProperty, str(prop_name)):
                    prop = getattr(draft.KeyframeProperty, str(prop_name))
                    seg.add_keyframe(prop, f"{float(kf['time_offset_sec'])}s", float(kf["value"]))
                else:
                    warnings.append(f"节点 {n['node_id']} 忽略了未知关键帧属性 '{prop_name}'")

            script.add_segment(seg, track=t_ref)
            seg_meta.append((n, getattr(seg, "segment_id", ""), getattr(seg, "material_id", "")))

        elif t_type == "audio":
            spd = float(n.get("speed", 1.0))
            if n.get("source_start_us") is not None:
                a_src_start_us = int(n["source_start_us"])
            else:
                a_src_start_us = int(round(float(n.get("source_start_sec", 0.0)) * 1_000_000))
            src_tr = draft.Timerange(a_src_start_us, max(1, int(round(tgt_dur_us * spd))))
            seg = draft.AudioSegment(
                n["file_path"],
                target_tr,
                source_timerange=src_tr,
                speed=spd,
                volume=float(n.get("volume", 1.0)),
            )
            seg.target_timerange.duration = tgt_dur_us
            fi = float(n.get("fade_in_sec", 0.0))
            fo = float(n.get("fade_out_sec", 0.0))
            if fi > 0 or fo > 0:
                seg.add_fade(f"{fi}s", f"{fo}s")
            if n.get("audio_effect"):
                ae = _resolve_enum(draft.AudioSceneEffectType, n["audio_effect"])
                if ae:
                    seg.add_effect(ae)
                else:
                    warnings.append(f"节点 {n['node_id']} 未匹配到音频特效 '{n['audio_effect']}'")
            if n.get("tone_effect"):
                te = _resolve_enum(draft.ToneEffectType, n["tone_effect"])
                if te:
                    seg.add_effect(te)
                else:
                    warnings.append(f"节点 {n['node_id']} 未匹配到音色特效 '{n['tone_effect']}'")
            for vkf in n.get("volume_keyframes", []):
                offset_us = int(round(float(vkf["time_offset_sec"]) * 1_000_000))
                seg.add_keyframe(offset_us, float(vkf["volume"]))
            script.add_segment(seg, track=t_ref)
            seg_meta.append((n, getattr(seg, "segment_id", ""), getattr(seg, "material_id", "")))

        elif t_type == "text":
            font_enum = _resolve_enum(draft.FontType, n.get("font_name")) if n.get("font_name") else None
            if n.get("font_name") and not font_enum:
                warnings.append(f"节点 {n['node_id']} 未匹配到字体 '{n['font_name']}'")

            style = draft.TextStyle(
                size=float(n.get("font_size", 8.0)),
                bold=bool(n.get("bold", False)),
                italic=bool(n.get("italic", False)),
                color=_hex_to_rgb01(n.get("color_hex", "#FFFFFF")),
                alpha=float(n.get("alpha", 1.0)),
                align=int(n.get("align", 1)),
                letter_spacing=int(n.get("letter_spacing", 0)),
                line_spacing=int(n.get("line_spacing", 0)),
                auto_wrapping=bool(n.get("auto_wrapping", True)),
                max_line_width=float(n.get("max_line_width", 0.82)),
            )
            border = None
            if n.get("border_color_hex"):
                border = draft.TextBorder(
                    color=_hex_to_rgb01(n["border_color_hex"]),
                    width=float(n.get("border_width", 40.0)),
                )
            bg = None
            if n.get("background"):
                b = n["background"]
                bg = draft.TextBackground(
                    color=str(b.get("color", "#000000")),
                    style=int(b.get("style", 1)),
                    alpha=float(b.get("alpha", 0.85)),
                    round_radius=float(b.get("round_radius", 0.2)),
                    height=float(b.get("height", 0.14)),
                    width=float(b.get("width", 0.14)),
                )
            sh = None
            if n.get("shadow"):
                s = n["shadow"]
                sh = draft.TextShadow(
                    alpha=float(s.get("alpha", 0.8)),
                    color=_hex_to_rgb01(str(s.get("color_hex", "#000000"))),
                    diffuse=float(s.get("diffuse", 15.0)),
                    distance=float(s.get("distance", 5.0)),
                    angle=float(s.get("angle", -45.0)),
                )
            clip_cfg = draft.ClipSettings(
                transform_x=float(n.get("transform_x", 0.0)),
                transform_y=float(n.get("transform_y", -0.75)),
                scale_x=float(n.get("scale_x", 1.0)),
                scale_y=float(n.get("scale_y", 1.0)),
            )
            seg = draft.TextSegment(
                n["text"],
                target_tr,
                font=font_enum,
                style=style,
                border=border,
                background=bg,
                shadow=sh,
                clip_settings=clip_cfg,
            )
            for kind in ("flower","bubble"):
                ref = catalog.resolve(kind,n.get(kind))
                if not ref:
                    continue
                eid,rid = ref["effect_id"],ref["resource_id"]
                if kind == "flower":
                    seg.add_effect(eid)
                    seg.effect.resource_id = rid
                else:
                    seg.add_bubble(eid,rid)
            for field, dur_field, enum_cls in [
                ("intro_animation", "intro_duration_sec", draft.TextIntro),
                ("outro_animation", "outro_duration_sec", draft.TextOutro),
                ("loop_animation", None, draft.TextLoopAnim),
            ]:
                if n.get(field):
                    anim = _resolve_enum(enum_cls, n[field])
                    if anim:
                        d_val = f"{float(n[dur_field])}s" if (dur_field and n.get(dur_field) is not None) else None
                        seg.add_animation(anim, duration=d_val)
                    else:
                        warnings.append(f"节点 {n['node_id']} 未匹配到文字动画 '{n[field]}'")
            if n.get("caption_animation"):
                anim=_resolve_enum(draft.TextLoopAnim,n["caption_animation"])
                if not anim:raise ValueError("字幕动画未绑定")
                seg.add_animation(anim,duration=target_tr.duration)
                cap=seg.animations_instance.animations[-1]
                cap.animation_type="caption"
                cap.start,cap.duration=0,target_tr.duration
            # Restrict loops to the interval between intro and outro.
            if n.get("loop_animation") and seg.animations_instance:
                anims=seg.animations_instance.animations
                start=next((a.duration for a in anims if a.animation_type=="in"),0)
                end=target_tr.duration-next((a.duration for a in anims if a.animation_type=="out"),0)
                for a in anims:
                    if a.animation_type=="loop":
                        a.start,a.duration=start,end-start
            for kf in n.get("keyframes", []):
                prop_name = kf.get("property")
                if hasattr(draft.KeyframeProperty, str(prop_name)):
                    prop = getattr(draft.KeyframeProperty, str(prop_name))
                    seg.add_keyframe(prop, f"{float(kf['time_offset_sec'])}s", float(kf["value"]))
                else:
                    warnings.append(f"节点 {n['node_id']} 忽略了未知文字关键帧属性 '{prop_name}'")
            script.add_segment(seg, track=t_ref)
            seg_meta.append((n, getattr(seg, "segment_id", ""), getattr(seg, "material_id", "")))

    script.save()
    dc_file = target_root / final_name / "draft_content.json"
    # The bundled blank templates have constant IDs. Only allocate identities for new drafts.
    timeline=json.loads(dc_file.read_bytes())
    timeline["id"]=str(uuid.uuid4()).upper()
    if proj_fps_frac.denominator != 1:
        timeline["fps"] = float(proj_fps_frac)
    dc_file.write_text(json.dumps(timeline,ensure_ascii=False,allow_nan=False),"utf8")
    meta_file=dc_file.with_name("draft_meta_info.json")
    metadata=json.loads(meta_file.read_bytes())
    metadata.update(draft_id=str(uuid.uuid4()).upper(),draft_name=final_name)
    meta_file.write_text(json.dumps(metadata,ensure_ascii=False,allow_nan=False),"utf8")
    _apply_v32_draft_extensions(dc_file, project, seg_meta)
    tracks.verify(dc_file, project["nodes"])
    from .online import bind_selected
    bind_selected(dc_file,verified)
    warnings.extend(audit_editability(project)["warnings"])
    return warnings


def check_specs(meta, width, height, fps, duration, require_audio):
    errors = []
    fps_val = float(timecode.fps_to_fraction(fps))
    if meta["media_type"] != "video":
        errors.append("不是视频")
    if (meta["width"], meta["height"]) != (width, height):
        errors.append(f"分辨率应为 {width}×{height}")
    if abs((meta["fps"] or 0) - fps_val) > 0.15:
        errors.append(f"帧率应为 {fps}")
    if abs((meta["duration_sec"] or 0) - duration) > max(0.1, 2 / max(1.0, fps_val)):
        errors.append(f"时长应约为 {duration:.3f} 秒")
    if require_audio and not meta["has_audio"]:
        errors.append("缺少音轨")
    return errors


def export_srt(project_id, track_name, directory):
    project = load_project(project_id)
    nodes = [n for n in project["nodes"] if n["track_type"] == "text" and n["track_name"] == track_name]
    if not nodes:
        raise ValueError("没有匹配的文字轨，请用 find_nodes 查看轨道名称")
    def stamp(ms):
        h, rest = divmod(ms, 3600000)
        m, rest = divmod(rest, 60000)
        s, millis = divmod(rest, 1000)
        return f"{h:02}:{m:02}:{s:02},{millis:03}"
    blocks = []
    last = 0
    for i, n in enumerate(sorted(nodes, key=lambda n: n["start_sec"]), 1):
        start = round(1000 * n["start_sec"])
        end = round(1000 * (n["start_sec"] + n["duration_sec"]))
        content = "\n".join(line for line in n["text"].splitlines() if line.strip())
        if start < last or end <= start or not content:
            raise ValueError(f"第 {i} 条字幕为空、重叠或时间无效")
        blocks.append(f"{i}\n{stamp(start)} --> {stamp(end)}\n{content}\n")
        last = end
    folder = Path(directory) if directory else BASE_DIR / "exports" / project["project_id"]
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder) as work:
        tmp = Path(work) / "sub.srt"
        tmp.write_text("\n".join(blocks), encoding="utf-8-sig")
        dest = _publish(tmp, folder / (project["project_id"] + "_" + _sanitize_name(track_name) + ".srt"))
    return dict(output_path=str(dest), count=len(blocks), revision=revision(project))


def _parse_trf1_frames(buf: bytes) -> list[tuple[int, int]] | None:
    import struct as _struct

    if len(buf) < 24 or buf[:4] != b"TRF1":
        return None
    off = 24
    frames: list[tuple[int, int]] = []
    while off + 8 <= len(buf):
        _, cnt = _struct.unpack_from("<ii", buf, off)
        off += 8
        if cnt < 0 or cnt > 10000 or off + cnt * 26 > len(buf):
            return None
        if cnt == 0:
            frames.append((0, 0))
            continue
        dxs: list[int] = []
        dys: list[int] = []
        for i in range(cnt):
            vx, vy = _struct.unpack_from("<hh", buf, off + i * 26)
            dxs.append(vx)
            dys.append(vy)
        off += cnt * 26
        dxs.sort()
        dys.sort()
        mid = cnt // 2
        frames.append((dxs[mid], dys[mid]))
    return frames if off == len(buf) else None


def analyze_clip_quality(
    file_path: str,
    check_black: bool = True,
    check_silence: bool = True,
    find_steady_window_sec: float | None = None,
) -> dict[str, Any]:
    """Local FFmpeg media quality check: orientation, volume stats, black/silence intervals, and optional steadiest window."""
    meta = inspect_media(file_path)
    ffmpeg = get_ffmpeg_path()
    if not ffmpeg:
        raise RuntimeError("未找到 ffmpeg，无法执行本地质检")

    result: dict[str, Any] = {
        "media": meta,
        "black_segments": [],
        "silence_segments": [],
        "mean_volume_db": None,
        "max_volume_db": None,
        "integrated_lufs": None,
        "loudness_range_lu": None,
        "true_peak_dbtp": None,
        "douyin_gain_hint_db": None,
        "steady_window": None,
    }

    if meta["media_type"] in ("video", "audio"):
        cmd = [ffmpeg, "-nostdin", "-v", "info", "-i", meta["path"]]
        if meta["media_type"] == "video" and check_black:
            cmd.extend(["-vf", "blackdetect=d=0.25:pix_th=0.10"])
        if meta["has_audio"]:
            af = ["volumedetect", "ebur128=peak=true"]
            if check_silence:
                af.append("silencedetect=noise=-40dB:d=0.4")
            cmd.extend(["-af", ",".join(af)])
        cmd.extend(["-f", "null", "-"])
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
        stderr = proc.stderr or ""
        for m in re.finditer(r"black_start:([\d.]+)\s+black_end:([\d.]+)\s+black_duration:([\d.]+)", stderr):
            result["black_segments"].append(
                {
                    "start_sec": round(float(m.group(1)), 3),
                    "end_sec": round(float(m.group(2)), 3),
                    "duration_sec": round(float(m.group(3)), 3),
                }
            )
        cur_sil_start: float | None = None
        for line in stderr.splitlines():
            ms = re.search(r"silence_start:\s*([\d.]+)", line)
            if ms:
                cur_sil_start = float(ms.group(1))
            me = re.search(r"silence_end:\s*([\d.]+)\s*\|\s*silence_duration:\s*([\d.]+)", line)
            if me:
                end_s = float(me.group(1))
                dur_s = float(me.group(2))
                st_s = cur_sil_start if cur_sil_start is not None else max(0.0, end_s - dur_s)
                result["silence_segments"].append(
                    {"start_sec": round(st_s, 3), "end_sec": round(end_s, 3), "duration_sec": round(dur_s, 3)}
                )
                cur_sil_start = None
            mv = re.search(r"mean_volume:\s*([-\d.]+)\s*dB", line)
            if mv:
                result["mean_volume_db"] = float(mv.group(1))
            mx = re.search(r"max_volume:\s*([-\d.]+)\s*dB", line)
            if mx:
                result["max_volume_db"] = float(mx.group(1))
        m_i = re.search(r"Integrated loudness:\s*[\r\n]+\s*I:\s*([-\d.]+)\s*LUFS", stderr)
        if m_i:
            i_val = float(m_i.group(1))
            if math.isfinite(i_val) and i_val > -70.0:
                result["integrated_lufs"] = round(i_val, 2)
                result["douyin_gain_hint_db"] = round(-12.0 - i_val, 2)
        m_lra = re.search(r"Loudness range:\s*[\r\n]+\s*LRA:\s*([-\d.]+)\s*LU", stderr)
        if m_lra:
            result["loudness_range_lu"] = round(float(m_lra.group(1)), 2)
        m_tp = re.search(r"True peak:\s*[\r\n]+\s*Peak:\s*([-\d.]+)\s*dBFS", stderr)
        if m_tp:
            result["true_peak_dbtp"] = round(float(m_tp.group(1)), 2)

    if find_steady_window_sec is not None and meta["media_type"] == "video":
        win_sec = float(find_steady_window_sec)
        if not math.isfinite(win_sec) or win_sec <= 0:
            raise ValueError("find_steady_window_sec 必须为正数")
        win_frames = max(5, int(round(win_sec * 10)))
        with tempfile.TemporaryDirectory() as work:
            trf = Path(work) / "stab.trf"
            trf_esc = str(trf).replace("\\", "/").replace(":", "\\:")
            proc = subprocess.run(
                [
                    ffmpeg,
                    "-y",
                    "-nostdin",
                    "-v",
                    "error",
                    "-i",
                    meta["path"],
                    "-vf",
                    f"fps=10,scale=180:-2,vidstabdetect=shakiness=5:accuracy=9:result='{trf_esc}'",
                    "-f",
                    "null",
                    "-",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode == 0 and trf.is_file():
                frames = _parse_trf1_frames(trf.read_bytes())
                if frames and len(frames) >= win_frames + 2:
                    best = None
                    start_lo = min(2, max(1, len(frames) - win_frames))
                    end_hi = max(start_lo, len(frames) - win_frames - 1)
                    for i in range(start_lo, end_hi + 1):
                        m_sum = 0.0
                        j_sum = 0.0
                        max_j = 0.0
                        for k in range(i, i + win_frames):
                            cx, cy = frames[k]
                            px, py = frames[k - 1]
                            mv = math.hypot(cx, cy)
                            jv = math.hypot(cx - px, cy - py)
                            m_sum += mv
                            j_sum += jv
                            if jv > max_j:
                                max_j = jv
                        avg_m = m_sum / win_frames
                        avg_j = j_sum / win_frames
                        score = avg_j * 3.0 + avg_m * 0.5 + max_j * 0.5
                        if best is None or score < best["stability_score"]:
                            best = {
                                "start_sec": round(i / 10.0, 2),
                                "end_sec": round((i + win_frames) / 10.0, 2),
                                "avg_jitter": round(avg_j, 2),
                                "max_jitter": round(max_j, 2),
                                "avg_motion": round(avg_m, 2),
                                "stability_score": round(score, 2),
                            }
                    result["steady_window"] = best
                else:
                    result["steady_window"] = {"status": "too_short", "requested_sec": win_sec}
    return result


