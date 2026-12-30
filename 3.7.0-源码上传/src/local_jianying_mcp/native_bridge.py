"""剪映官方零积分原生能力桥接模块（V2.7.0）。

双通道零积分架构（跨设备自动发现 + 优雅降级，严禁触发剪映内置 AI Agent 或积分消费）：
1. 离线引擎通道（无需打开剪映 GUI）：动态发现本机剪映 12 安装目录自带的签名宿主 `bun.exe` 与
   21.9MB 原生引擎 `lyra-cli.exe`，支持离线真·原生渲染宫格预览、加密草稿回读为精简 XML、
   以及官方素材库无头检索与下载。
2. 在线 Native Bridge 通道（剪映 11.9.1+ / 12+ 运行中）：读取 `%TEMP%/infinite-canvas-native-bridge.json`，
   通过 `/.infinite-canvas-native-bridge/health` + `/handshake` 协议握手后，支持零积分原生异步导出
   (`startMcpVideoExport` / `/editor/control`)、直开指定工程 (`/editor/project/open`)、实时状态查询与分屏排布。

零积分红线：本模块在代码层物理拦截 `/editor/task` 与 `/hub` 路径，绝不调用剪映内置 LLM/云端 Agent。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import threading
import uuid
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from . import engine

NATIVE_DISCOVERY_FILENAME = "infinite-canvas-native-bridge.json"
NATIVE_TOKEN_HEADER = "x-infinite-canvas-native-token"
NATIVE_PROTOCOL_HEADER = "x-jianying-mcp-protocol"
BRIDGE_PROTOCOL_MIN = 1
BRIDGE_PROTOCOL_MAX = 1
COMPAT_MCP_VERSION = "0.8.123"

# 物理防火墙：严禁调用会触发剪映内置 Agent 或消耗积分的路由
FORBIDDEN_CREDIT_PREFIXES = ("/editor/task", "/hub/", "/hub")

# Durable before dispatch: never accept an in-memory-only submission as a receipt.
_LEDGER_LOCK = threading.Lock()


def _ledger_path() -> Path:
    d = engine.BASE_DIR / "exports"
    d.mkdir(parents=True, exist_ok=True)
    return d / ".native_export_ledger.json"


def _load_export_ledger() -> dict[str, dict[str, Any]]:
    lp = _ledger_path()
    try:
        data = json.loads(lp.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        raise ValueError(f"导出台账损坏，已停止提交。请保留并核对 {lp}") from exc
    if not isinstance(data, dict) or any(not isinstance(r, dict) or not r.get("signature") for r in data.values()):
        raise ValueError(f"无效导出台账，禁止重复提交: {lp}")
    return data


def _save_export_record(req_id: str, record: dict[str, Any], *, reserve: bool = False) -> bool:
    """Serialize read/modify/replace across clients; hold no lock during a bridge call."""
    import msvcrt
    lp = _ledger_path()
    with _LEDGER_LOCK, lp.with_suffix(".lock").open("a+b") as lock:
        deadline = time.monotonic() + 8
        while True:
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise RuntimeError("导出台账正忙，先查询原 request_id，勿重复提交") from exc
                time.sleep(0.04)
        try:
            records = _load_export_ledger()
            old = records.get(req_id)
            if old:
                if old["signature"] != record["signature"]:
                    raise ValueError("request_id 已用于不同导出参数")
                if reserve or old.get("terminal_result"):
                    return False
                if old.get("job_id") and old["job_id"] != record.get("job_id"):
                    raise ValueError("同一 request_id 对应不同任务，停止更新台账")
            records[req_id] = record
            tmp = lp.with_name(f"{lp.name}.{uuid.uuid4().hex}.tmp")
            try:
                with tmp.open("x", encoding="utf-8") as f:
                    json.dump(records, f, ensure_ascii=False, allow_nan=False, separators=(",",":"))
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, lp)
                if _load_export_ledger().get(req_id) != json.loads(json.dumps(record)):
                    raise OSError("原生导出记录回读失败，禁止重复提交")
            finally:
                tmp.unlink(missing_ok=True)
            return True
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def _terminal(req_id, rec, job):
    """Apply the same output checks to direct polling and reconnects."""
    st = str(job.get("status") or "").lower()
    editor = rec["mode"] == "editor"
    if st not in ("completed", "failed", "canceled", "cancelled", "partial") and not (editor and job.get("terminal")):
        return None
    out = job.get("videoPath") if editor else (job.get("outputPath") or job.get("videoPath"))
    if not editor and not out and not rec.get("existing_output_detected"):
        out = rec.get("expected_output_path")
    checked = bool(st == "completed" and out and _validate_mp4_mov_ftyp(Path(out)))
    status = st or "failed"
    if st == "completed":
        if not editor and not out and rec.get("existing_output_detected"):
            status = "output_path_unknown"
        elif (out and not checked) or (not out and rec.get("expects_video",True)):
            status = "invalid_output"
        else:
            status = "exported"
    result = dict(status=status, engine="jianying_native_"+rec["mode"], zero_credit=True,
                  request_id=req_id, job_id=rec["job_id"], draft_path=rec.get("draft_path"),
                  output_path=out, ftyp_verified=checked, native_result=job,
                  size_bytes=Path(out).stat().st_size if out and Path(out).is_file() else 0)
    if editor:
        result.update(editor_project_id=rec["editor_project_id"],artifacts=job.get("artifacts"))
    else:
        result.update(existing_output_detected=rec.get("existing_output_detected"),sync_info=rec.get("sync_info"))
    rec.update(phase="terminal", terminal_result=result)
    _save_export_record(req_id, rec)
    return result


def _scan_matching_output_files(directory: str | None, title: str | None, ext: str | None = None) -> list[dict[str, Any]]:
    if not directory:
        return []
    dp = Path(directory)
    if not dp.is_dir():
        return []
    entries: list[tuple[float, Path, int]] = []
    prefix = (title or "").lower()
    try:
        items = list(dp.iterdir())
    except OSError:
        return []
    for p in items:
        try:
            if not p.is_file():
                continue
            if ext and p.suffix.lower().lstrip(".") != ext.lower().lstrip("."):
                continue
            if prefix and not p.stem.lower().startswith(prefix):
                continue
            st = p.stat()
            entries.append((st.st_mtime, p, st.st_size))
        except OSError:
            continue
    entries.sort(key=lambda x: x[0], reverse=True)
    out: list[dict[str, Any]] = []
    for _, p, sz in entries[:20]:
        try:
            out.append({
                "path": str(p.resolve()),
                "size_bytes": sz,
                "ftyp_verified": _validate_mp4_mov_ftyp(p) if p.suffix.lower() in (".mp4", ".mov") else None,
            })
        except OSError:
            continue
    return out


def query_native_export_status(
    request_id: str | None = None,
    directory: str | None = None,
    title: str | None = None,
) -> dict[str, Any]:
    """查询原生导出台账、桥接活跃任务状态与目标目录已有文件（未知状态时先查不重提）。"""
    ledger = _load_export_ledger()
    bridge = discover_http_bridge(timeout_sec=1.2)
    rec = ledger.get(request_id) if request_id else None
    scan_dir = directory or (rec or {}).get("directory")
    scan_title = title or (rec or {}).get("title")
    discovered = _scan_matching_output_files(scan_dir, scan_title)
    live_job = None
    if rec and not rec.get("terminal_result") and bridge.get("available") and rec.get("pid") == bridge.get("pid") and rec.get("job_id"):
        if rec.get("mode") == "editor" and rec.get("editor_project_id"):
            try:
                q_code, q_body = _http_json(
                    bridge["origin"], "/editor/control", bridge["token"],
                    method="POST",
                    body={"projectId": rec["editor_project_id"], "jobId": rec["job_id"], "operation": "export_status"},
                    protocol=bridge["protocol"],
                    timeout_sec=5.0,
                )
                if q_code == 200:
                    live_job = q_body
            except (OSError, RuntimeError, ValueError):
                pass
            if live_job:
                _terminal(request_id, rec, live_job)
        elif rec.get("mode") == "session" and rec.get("session_id"):
            try:
                p_code, p_body = _http_json(
                    bridge["origin"],
                    f"/infinite-canvas/session/{rec['session_id']}/jsb",
                    bridge["token"],
                    method="POST",
                    body={"method": "getMcpVideoExport", "params": {"jobId": rec["job_id"]}},
                    protocol=bridge["protocol"],
                    timeout_sec=5.0,
                )
                if p_code == 200 and p_body.get("code") == 1:
                    live_job = p_body.get("data") or {}
            except (OSError, RuntimeError, ValueError):
                pass
            if live_job and _terminal(request_id, rec, live_job):
                try:
                    _http_json(bridge["origin"], f"/infinite-canvas/session/{rec['session_id']}",
                               bridge["token"], method="DELETE", protocol=bridge["protocol"], timeout_sec=5.0)
                except (OSError, RuntimeError, ValueError):
                    pass
    return {
        "request_id": request_id,
        "record": rec,
        "bridge_available": bool(bridge.get("available")),
        "bridge_pid": bridge.get("pid"),
        "pid_matches_record": bool(rec and bridge.get("available") and rec.get("pid") == bridge.get("pid")),
        "live_job": live_job,
        "discovered_files": discovered,
        "recent_request_ids": list(ledger.keys())[-15:],
    }

_VERSION_DIR_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:\.(\d+))?$")

_ALLOWED_RESOLUTIONS = {"original", "480P", "720P", "1080P", "2K", "4K", "8K"}
_ALLOWED_FORMATS = {"MP4", "MOV"}
_ALLOWED_OUTPUTS = ("video", "audio", "gif", "subtitle")
_ALLOWED_FRAME_RATES = {23.976, 23.98, 24, 25, 29.97, 30, 50, 59.94, 60, 120}

_BUN_SPAWN_LYRA_JS = r"""
const exe = process.env.LOCAL_JY_LYRA_EXE;
const args = JSON.parse(process.env.LOCAL_JY_LYRA_ARGS_JSON || "[]");
const cwd = process.env.LOCAL_JY_LYRA_CWD || undefined;
const proc = Bun.spawnSync([exe, ...args], {
  cwd,
  stdout: "pipe",
  stderr: "pipe",
});
if (proc.stdout && proc.stdout.length) {
  await Bun.write(Bun.stdout, proc.stdout);
}
if (proc.stderr && proc.stderr.length) {
  await Bun.write(Bun.stderr, proc.stderr);
}
process.exit(typeof proc.exitCode === "number" ? proc.exitCode : 1);
""".strip()


def is_native_disabled() -> bool:
    return os.environ.get("LOCAL_JIANYING_DISABLE_NATIVE", "").strip().lower() in ("1", "true", "yes")


def _parse_version_tuple(name: str) -> tuple[int, ...] | None:
    m = _VERSION_DIR_RE.match(name.strip())
    if not m:
        return None
    return tuple(int(g) for g in m.groups() if g is not None)


def _iter_candidate_install_roots() -> list[Path]:
    """跨 Windows 电脑动态收集剪映专业版安装根目录候选（零写死盘符）。"""
    roots: list[Path] = []

    def add(p: Path | str | None) -> None:
        if not p:
            return
        try:
            cand = Path(p)
            if cand.is_file():
                cand = cand.parent
            if cand.is_dir():
                roots.append(cand)
                # 若落在版本子目录如 E:\JianyingPro\12.1.0.15067，也把上级目录加入
                if _parse_version_tuple(cand.name) and cand.parent.is_dir():
                    roots.append(cand.parent)
        except OSError:
            pass

    add(os.environ.get("LOCAL_JIANYING_DIR", "").strip())
    env_exe = os.environ.get("LOCAL_JIANYING_EXE", "").strip()
    if env_exe:
        add(env_exe)

    detected_exe = engine.detect_jianying_exe()
    if detected_exe:
        add(detected_exe)

    # 注册表全量探测（兼容 Bytedance\JianyingPro 及 Uninstall 下中文“剪映专业版”）
    if os.name == "nt":
        try:
            import winreg

            for hive, subkey, val_name in (
                (winreg.HKEY_CURRENT_USER, r"Software\Bytedance\JianyingPro", "installDir"),
                (winreg.HKEY_LOCAL_MACHINE, r"Software\Bytedance\JianyingPro", "installDir"),
                (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Bytedance\JianyingPro", "installDir"),
                (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall\JianyingPro", "DisplayIcon"),
                (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Uninstall\JianyingPro", "DisplayIcon"),
                (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\JianyingPro", "DisplayIcon"),
            ):
                try:
                    with winreg.OpenKey(hive, subkey) as k:
                        val, _ = winreg.QueryValueEx(k, val_name)
                        if isinstance(val, str) and val.strip():
                            cleaned = val.strip().strip('"').split(",", 1)[0].strip()
                            add(cleaned)
                except OSError:
                    continue
        except ImportError:
            pass

    local_app = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    add(local_app / "JianyingPro" / "Apps")
    add(local_app / "JianyingPro")

    for drv in engine._iter_windows_drives():
        add(drv / "JianyingPro")
        add(drv / "JianyingPro" / "Apps")
        add(drv / "Program Files" / "JianyingPro")
        add(drv / "Program Files (x86)" / "JianyingPro")

    dedup: list[Path] = []
    seen: set[str] = set()
    for r in roots:
        key = str(r).lower()
        if key not in seen:
            seen.add(key)
            dedup.append(r)
    return dedup


def detect_jianying_installation() -> dict[str, Any]:
    """探测本机剪映安装目录、最新版本号目录以及离线原生引擎 (bun.exe + lyra-cli.exe)。"""
    if is_native_disabled():
        return {
            "install_root": None,
            "version_dir": None,
            "version": None,
            "jianying_exe": engine.detect_jianying_exe(),
            "bun_exe": None,
            "lyra_cli_exe": None,
            "lyra_available": False,
            "reason": "disabled_by_env",
        }

    # 显式环境变量覆盖优先
    env_bun = os.environ.get("LOCAL_JIANYING_BUN", "").strip()
    env_lyra = os.environ.get("LOCAL_JIANYING_LYRA_CLI", "").strip()
    if env_bun and env_lyra and Path(env_bun).is_file() and Path(env_lyra).is_file():
        vdir = Path(env_lyra).resolve().parent
        return {
            "install_root": str(vdir.parent),
            "version_dir": str(vdir),
            "version": vdir.name if _parse_version_tuple(vdir.name) else None,
            "jianying_exe": engine.detect_jianying_exe(),
            "bun_exe": str(Path(env_bun).resolve()),
            "lyra_cli_exe": str(Path(env_lyra).resolve()),
            "lyra_available": True,
            "reason": "env_override",
        }

    best_lyra: tuple[tuple[int, ...], Path, Path, Path] | None = None
    best_root: Path | None = None
    best_exe: str | None = engine.detect_jianying_exe()

    for root in _iter_candidate_install_roots():
        if best_root is None:
            best_root = root
        # 检查根目录本身
        direct_bun = root / "bun.exe"
        direct_lyra = root / "lyra-cli.exe"
        if direct_bun.is_file() and direct_lyra.is_file():
            vt = _parse_version_tuple(root.name) or (0, 0, 0, 0)
            if best_lyra is None or vt > best_lyra[0]:
                best_lyra = (vt, root, direct_bun, direct_lyra)

        # 检查版本号子目录（如 12.1.0.15067）
        try:
            for child in root.iterdir():
                if not child.is_dir():
                    continue
                vt = _parse_version_tuple(child.name)
                if not vt:
                    continue
                if not best_exe and (child / "JianyingPro.exe").is_file():
                    best_exe = str(child / "JianyingPro.exe")
                cbun = child / "bun.exe"
                clyra = child / "lyra-cli.exe"
                if cbun.is_file() and clyra.is_file():
                    if best_lyra is None or vt > best_lyra[0]:
                        best_lyra = (vt, child, cbun, clyra)
        except OSError:
            continue

    if best_lyra is not None:
        vt, vdir, bun_p, lyra_p = best_lyra
        return {
            "install_root": str(vdir.parent),
            "version_dir": str(vdir),
            "version": vdir.name if vt != (0, 0, 0, 0) else None,
            "jianying_exe": best_exe or (str(vdir / "JianyingPro.exe") if (vdir / "JianyingPro.exe").is_file() else None),
            "bun_exe": str(bun_p),
            "lyra_cli_exe": str(lyra_p),
            "lyra_available": True,
            "reason": "ok",
        }

    return {
        "install_root": str(best_root) if best_root else None,
        "version_dir": None,
        "version": None,
        "jianying_exe": best_exe,
        "bun_exe": None,
        "lyra_cli_exe": None,
        "lyra_available": False,
        "reason": "lyra_cli_not_found",
    }


def _parse_lyra_json_stdout(stdout: str) -> dict[str, Any] | None:
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    for line in reversed(text.splitlines()):
        s = line.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                continue
    return None


def run_lyra_cli(
    args: list[str],
    timeout_sec: float = 120.0,
    cwd: str | None = None,
) -> dict[str, Any]:
    """通过剪映自带签名 bun.exe 无头调用离线 lyra-cli.exe（零积分、不启 GUI、防中文转义问题）。"""
    inst = detect_jianying_installation()
    if not inst.get("lyra_available"):
        raise RuntimeError(
            "本机未检测到剪映 12 离线原生引擎 (bun.exe + lyra-cli.exe)，"
            "已自动退回纯本地 pyJianYingDraft/FFmpeg 模式"
        )

    env = dict(os.environ)
    env["LOCAL_JY_LYRA_EXE"] = str(inst["lyra_cli_exe"])
    env["LOCAL_JY_LYRA_ARGS_JSON"] = json.dumps(list(args), ensure_ascii=False)
    if cwd:
        env["LOCAL_JY_LYRA_CWD"] = str(cwd)
    else:
        env.pop("LOCAL_JY_LYRA_CWD", None)

    timeout_val = max(5.0, float(timeout_sec))
    proc = subprocess.Popen(
        [str(inst["bun_exe"]), "-"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=cwd or str(engine.BASE_DIR),
    )
    try:
        out_str, err_str = proc.communicate(input=_BUN_SPAWN_LYRA_JS, timeout=timeout_val)
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    timeout=5.0,
                )
            except Exception:
                proc.kill()
        else:
            proc.kill()
        try:
            proc.communicate(timeout=5.0)
        except Exception:
            pass
        raise
    payload = _parse_lyra_json_stdout(out_str)
    ok = proc.returncode == 0 and (payload is None or payload.get("err_code", 0) == 0)
    return {
        "ok": ok,
        "exit_code": proc.returncode,
        "payload": payload,
        "stdout": out_str,
        "stderr": err_str,
        "version": inst.get("version"),
    }


def list_native_drafts() -> dict[str, Any]:
    """通过离线 lyra-cli 列出剪映草稿箱中的全部本地工程引用（含加密草稿）。"""
    res = run_lyra_cli(["draft", "project", "list"], timeout_sec=30.0)
    if not res["ok"] or not isinstance(res["payload"], dict):
        err = (res["payload"] or {}).get("err_msg") if isinstance(res["payload"], dict) else res["stderr"]
        raise RuntimeError(f"lyra-cli 列举草稿失败: {err or res['exit_code']}")
    result = res["payload"].get("result") or {}
    return {
        "engine": "lyra_cli",
        "jianying_version": res.get("version"),
        "focused_ref": result.get("focused_ref"),
        "count": len(result.get("projects") or []),
        "projects": result.get("projects") or [],
    }


def _resolve_lyra_draft_ref(draft_name_or_path: str, drafts_dir: str | None = None) -> tuple[str, Path | None]:
    raw = draft_name_or_path.strip()
    if raw.startswith("local://"):
        return raw, None
    p = Path(raw)
    if p.is_dir():
        return f"local://{p.name}", p
    root = engine.detect_jianying_drafts_dir(drafts_dir)
    if root and (root / raw).is_dir():
        return f"local://{raw}", root / raw
    return f"local://{raw}", None


def read_native_draft(
    draft_name_or_path: str,
    drafts_dir: str | None = None,
    include_xml: bool = True,
    scope: str = "summary",
) -> dict[str, Any]:
    """读取任意剪映草稿（支持剪映 12 加密草稿离线解密回读为精简 XML + 结构摘要；旧版自动降级）。"""
    from . import templates

    allowed_scopes = {"summary", "timeline", "layout", "identify", "attribute", "full"}
    if scope not in allowed_scopes:
        raise ValueError(f"scope 仅支持 {sorted(allowed_scopes)}")

    inst = detect_jianying_installation()
    ref, resolved_dir = _resolve_lyra_draft_ref(draft_name_or_path, drafts_dir=drafts_dir)

    if not inst.get("lyra_available"):
        # 无剪映 12 时平滑降级到纯本地明文拆解
        plain = templates.analyze_reference_draft(draft_name_or_path, drafts_dir=drafts_dir)
        plain["engine"] = "local_plain_fallback"
        plain["lyra_available"] = False
        return plain

    out: dict[str, Any] = {
        "engine": "lyra_cli",
        "jianying_version": inst.get("version"),
        "draft_ref": ref,
        "draft_path": str(resolved_dir) if resolved_dir else None,
        "readable": False,
    }

    extract_args = ["draft", "extract", "--ref", ref, "--scope", scope]
    if resolved_dir is not None:
        extract_args.extend(["--dir", str(resolved_dir.parent)])
    elif drafts_dir:
        extract_args.extend(["--dir", str(drafts_dir)])

    ex = run_lyra_cli(extract_args, timeout_sec=60.0)
    if ex["ok"] and isinstance(ex["payload"], dict):
        res_data = ex["payload"].get("result") or {}
        out["readable"] = True
        out["extract"] = res_data.get("json_result", res_data)
    else:
        out["extract_error"] = (
            (ex["payload"] or {}).get("err_msg") if isinstance(ex["payload"], dict) else (ex["stderr"] or "").strip()[:300]
        )

    if include_xml:
        sync_args = ["draft", "blueprint", "sync", "--ref", ref, "--include-tracks"]
        if resolved_dir is not None:
            sync_args.extend(["--dir", str(resolved_dir.parent)])
        elif drafts_dir:
            sync_args.extend(["--dir", str(drafts_dir)])
        sy = run_lyra_cli(sync_args, timeout_sec=60.0)
        if sy["ok"] and isinstance(sy["payload"], dict):
            sres = sy["payload"].get("result") or {}
            xml_text = sres.get("xml") or sres.get("draft_xml") or sres.get("current_xml")
            if xml_text:
                out["readable"] = True
                out["blueprint_xml"] = xml_text
            else:
                out["blueprint_sync"] = sres
        else:
            out["xml_error"] = (
                (sy["payload"] or {}).get("err_msg") if isinstance(sy["payload"], dict) else (sy["stderr"] or "").strip()[:300]
            )

    # 若 lyra-cli 定位不到自定义目录草稿，尝试回退明文读取
    if not out["readable"]:
        try:
            fallback = templates.analyze_reference_draft(draft_name_or_path, drafts_dir=drafts_dir)
            if fallback.get("readable"):
                fallback["engine"] = "local_plain_fallback"
                fallback["lyra_note"] = out.get("extract_error") or out.get("xml_error")
                return fallback
        except Exception:
            pass
    return out


def render_lyra_preview(
    draft_name_or_path: str,
    timestamps_sec: list[float] | None = None,
    count: int = 6,
    layout: str = "both",
    columns: int = 3,
    rows: int = 2,
    short_side: int = 480,
    compare_without: str | None = None,
    output_dir: str | None = None,
    timeout_sec: float = 180.0,
) -> dict[str, Any]:
    """调用剪映 12 离线原生 C++ 引擎渲染真实时间线预览帧/宫格（含花字、滤镜、转场、蒙版、关键帧）。"""
    if layout not in ("frames", "grid", "both"):
        raise ValueError("layout 仅支持 frames、grid 或 both")
    allowed_compare = {
        "transition", "animation", "text-animation", "filter", "effect",
        "sticker", "mask", "adjust", "matting", "portrait", "background",
        "text-style", "keyframe", "tracking",
    }
    if compare_without and compare_without not in allowed_compare:
        raise ValueError(f"compare_without 不支持 '{compare_without}'，可选: {sorted(allowed_compare)}")

    ref, resolved = _resolve_lyra_draft_ref(draft_name_or_path)
    if resolved is not None:
        configured=engine.detect_jianying_drafts_dir()
        if not configured or resolved.resolve().parent!=configured.resolve():
            raise ValueError("原生引擎只按草稿名定位；路径不在当前草稿箱，拒绝预览同名其他草稿")
    out_parent = Path(output_dir) if output_dir else (engine.BASE_DIR / "previews" / "_lyra_native")
    out_parent.mkdir(parents=True, exist_ok=True)

    args = [
        "draft", "preview",
        "--ref", ref,
        "--output-dir", str(out_parent),
        "--layout", layout,
        "--short-side", f"{max(120, min(int(short_side), 1440))}px",
    ]
    if layout in ("grid", "both"):
        if compare_without and rows%2:rows+=1
        args.extend(["--columns", str(max(1, min(int(columns), 8))), "--rows", str(max(1, min(int(rows), 8)))])
    if timestamps_sec:
        ts_str = ",".join(f"{int(round(max(0.0, float(t)) * 1000))}ms" for t in timestamps_sec)
        args.extend(["--timestamps", ts_str])
    else:
        args.extend(["--count", str(max(1, min(int(count), 24)))])
    if compare_without:
        args.extend(["--compare-without", compare_without])

    res = run_lyra_cli(args, timeout_sec=timeout_sec)
    if not res["ok"] or not isinstance(res["payload"], dict):
        err = (res["payload"] or {}).get("err_msg") if isinstance(res["payload"], dict) else res["stderr"]
        raise RuntimeError(f"剪映原生渲染预览失败: {err or res['exit_code']}")

    result = res["payload"].get("result") or {}
    actual_dir = Path(str(result.get("output_dir") or out_parent))
    def artifact(value):
        rel=value.get("path") if isinstance(value,dict) else value
        if not isinstance(rel,str) or not rel:return None
        path=(actual_dir/rel).resolve()
        if path.is_relative_to(actual_dir.resolve()) and path.suffix.lower() in (".jpg",".jpeg",".png",".webp") and path.is_file():return path
        return None
    grids = [str(path) for g in result.get("grids",[]) if (path:=artifact(g))]
    if layout=="grid" and not grids:raise ValueError("原生预览未生成有效宫格图，请核对客户端版本")
    frames_raw = result.get("frames") or []
    ts_ms = result.get("timestamps_ms") or []
    frames: list[dict[str, Any]] = []
    for idx, rel in enumerate(frames_raw):
        fp = artifact(rel)
        if fp and fp.is_file():
            t_sec = round(float(ts_ms[idx]) / 1000.0, 3) if idx < len(ts_ms) else None
            frames.append({"timestamp_sec": t_sec, "image_path": str(fp)})

    return {
        "engine": "lyra_native_ve",
        "jianying_version": res.get("version"),
        "draft_ref": ref,
        "output_dir": str(actual_dir),
        "timestamps_ms": ts_ms,
        "grids": grids,
        "grid_image_path": grids[0] if grids else None,
        "frames": frames,
        "compare_without": compare_without,
        "note": "由本机剪映 12 原生 C++ 渲染引擎离线出图（含花字、气泡、滤镜、特效、蒙版、转场与关键帧），零积分消耗。",
    }


def search_official_materials(
    asset_type: str,
    keyword: str,
    limit: int = 8,
    sub_type: str | None = None,
    category: str | None = None,
) -> dict[str, Any]:
    """通过离线 lyra-cli 检索剪映官方平台素材库（免开试样草稿、零积分）。"""
    from .online import search_term
    asset_type=search_term(asset_type)
    keyword=search_term(keyword)
    if category:category=search_term(category)
    if sub_type:sub_type=search_term(sub_type)
    if not asset_type or not asset_type.strip():
        raise ValueError("asset_type 不能为空")
    item: dict[str, Any] = {
        "type": asset_type.strip(),
        "keyword": keyword.strip(),
        "limit": max(1, min(int(limit), 30)),
    }
    if sub_type:
        item["sub_type"] = sub_type.strip()
    if category:
        item["category"] = category.strip()

    req_json = json.dumps({"search": [item]}, ensure_ascii=False)
    res = run_lyra_cli(["draft", "blueprint", "resource", "--search", req_json], timeout_sec=45.0)
    if not res["ok"] or not isinstance(res["payload"], dict):
        err = (res["payload"] or {}).get("err_msg") if isinstance(res["payload"], dict) else res["stderr"]
        raise RuntimeError(f"官方素材检索失败: {err or res['exit_code']}")
    result = res["payload"].get("result") or {}
    items = result.get("items") or result.get("resolved_assets") or result.get("assets") or []
    return {
        "engine": "lyra_cli",
        "asset_type": asset_type,
        "keyword": keyword,
        "count": len(items),
        "items": items,
        "warnings": result.get("warnings") or [],
        "errors": result.get("errors") or [],
    }


def download_official_material(
    asset_type: str,
    resource_id: str,
    resource_dir: str | None = None,
    resource_platform: str | None = None,
) -> dict[str, Any]:
    """通过离线 lyra-cli 无头下载指定官方素材到本地（零积分、免 OCR 与 GUI 点击）。"""
    if not asset_type.strip() or not resource_id.strip():
        raise ValueError("asset_type 和 resource_id 不能为空")

    args = [
        "material", "download",
        "--type", asset_type.strip(),
        "--resource-id", resource_id.strip(),
    ]
    if resource_dir:
        out_dir = Path(resource_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        args.extend(["--resource-dir", str(out_dir)])
    if resource_platform:
        args.extend(["--resource-platform", resource_platform.strip()])

    res = run_lyra_cli(args, timeout_sec=90.0)
    if not res["ok"] or not isinstance(res["payload"], dict):
        err = (res["payload"] or {}).get("err_msg") if isinstance(res["payload"], dict) else res["stderr"]
        raise RuntimeError(f"官方素材下载失败: {err or res['exit_code']}")
    result = res["payload"].get("result") or {}
    return {
        "engine": "lyra_cli",
        "asset_type": asset_type.strip(),
        "resource_id": resource_id.strip(),
        "path": result.get("path"),
        "result": result,
        "note": "已通过本机剪映 12 离线引擎下载素材实体，零积分消耗；如为付费会员素材，最终渲染导出权益以本机剪映账号为准。",
    }


# ---------------------------------------------------------------------------
# Part 2: 在线 Native Bridge HTTP 通道（对齐官方 native-discovery / native-bridge / native-export）
# ---------------------------------------------------------------------------


def iter_discovery_paths() -> list[Path]:
    """按剪映 Qt QDir::temp() / Win32 GetTempPathW 顺序生成 discovery JSON 候选路径。"""
    explicit = os.environ.get("CUSTOM_AGENT_NATIVE_BRIDGE_DISCOVERY_PATH", "").strip()
    if explicit:
        return [Path(explicit)]

    dirs: list[str] = []
    for k in ("TMP", "TEMP"):
        v = os.environ.get(k, "").strip()
        if v:
            dirs.append(v)
    dirs.append(tempfile.gettempdir())
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    user_prof = os.environ.get("USERPROFILE", "").strip()
    win_dir = os.environ.get("SystemRoot", "").strip() or os.environ.get("windir", "").strip()
    if local_app:
        dirs.append(str(Path(local_app) / "Temp"))
    if user_prof:
        dirs.append(str(Path(user_prof) / "AppData" / "Local" / "Temp"))
        dirs.append(user_prof)
    if win_dir:
        dirs.append(str(Path(win_dir) / "Temp"))

    seen: set[str] = set()
    out: list[Path] = []
    for d in dirs:
        cand = Path(d) / NATIVE_DISCOVERY_FILENAME
        key = str(cand).lower()
        if key not in seen:
            seen.add(key)
            out.append(cand)
    return out


def _read_discovery_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    for attempt in range(3):
        try:
            raw = path.read_text(encoding="utf-8")
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return obj
            return None
        except PermissionError:
            if attempt < 2:
                time.sleep(0.025 * (attempt + 1))
                continue
            return None
        except (OSError, ValueError):
            return None
    return None


class _LocalOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        return None

def _open_local(req,timeout):
    if not req.full_url.startswith("http://127.0.0.1:") or req.host.split(":")[0]!="127.0.0.1" or not req.host.split(":")[-1].isdigit():
        raise ValueError("Native Bridge 仅允许本机回环")
    return urllib.request.build_opener(urllib.request.ProxyHandler({}),_LocalOnly()).open(req,timeout=timeout)

def _http_json(
    origin: str,
    path: str,
    token: str,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    protocol: int | None = None,
    timeout_sec: float = 5.0,
) -> tuple[int, dict[str, Any]]:
    # 物理零积分防火墙
    norm_path = path.split("?", 1)[0]
    for forbidden in FORBIDDEN_CREDIT_PREFIXES:
        if norm_path == forbidden or norm_path.startswith(forbidden):
            raise PermissionError(f"零积分红线拦截：禁止调用会触发剪映内置 Agent/积分消费的路由 '{norm_path}'")

    url = f"{origin.rstrip('/')}{path}"
    headers: dict[str, str] = {NATIVE_TOKEN_HEADER: token}
    if protocol is not None:
        headers[NATIVE_PROTOCOL_HEADER] = str(protocol)
    data_bytes: bytes | None = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")

    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
    try:
        with _open_local(req, timeout=timeout_sec) as resp:
            raw = resp.read(2 * 1024 * 1024).decode("utf-8", errors="replace")
            return int(resp.status), (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read(512 * 1024).decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw.strip() else {}
        except ValueError:
            parsed = {"raw": raw[:300]}
        return int(exc.code), parsed


def discover_http_bridge(timeout_sec: float = 1.5) -> dict[str, Any]:
    """探测正在运行的剪映专业版 Native Bridge 并完成只读健康检查与协议握手。"""
    if is_native_disabled():
        return {"available": False, "reason": "disabled_by_env"}

    found_file: Path | None = None
    last_reason = "discovery_file_not_found"

    for path in iter_discovery_paths():
        info = _read_discovery_json(path)
        if not info:
            continue
        found_file = path
        port = info.get("port")
        token = info.get("token")
        pid = info.get("pid")
        if not isinstance(port, int) or isinstance(port, bool) or not (1 <= port <= 65535) or not isinstance(token, str) or not token:
            last_reason = "invalid_discovery_payload"
            continue

        origin = f"http://127.0.0.1:{port}"
        try:
            status, health = _http_json(origin, "/.infinite-canvas-native-bridge/health", token, method="GET", timeout_sec=timeout_sec)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            last_reason = "bridge_unreachable_or_starting"
            continue

        if status != 200 or not health.get("ok"):
            last_reason = f"health_http_{status}"
            continue

        compat = health.get("compatibility") or {}
        selected_protocol = BRIDGE_PROTOCOL_MIN
        handshake_ok = False
        try:
            h_status, h_body = _http_json(
                origin,
                "/.infinite-canvas-native-bridge/handshake",
                token,
                method="POST",
                body={
                    "handshakeVersion": 1,
                    "mcpVersion": COMPAT_MCP_VERSION,
                    "bridgeProtocol": {"min": BRIDGE_PROTOCOL_MIN, "max": BRIDGE_PROTOCOL_MAX},
                },
                timeout_sec=min(2.5, max(timeout_sec, 1.5)),
            )
            if h_status == 200 and h_body.get("ok") is True and isinstance(h_body.get("selectedProtocol"), int):
                selected_protocol = int(h_body["selectedProtocol"])
                handshake_ok = True
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            pass

        return {
            "available": True,
            "origin": origin,
            "port": port,
            "pid": pid,
            "token": token,
            "discovery_path": str(path),
            "protocol": selected_protocol,
            "handshake_ok": handshake_ok,
            "application": compat.get("application") or {},
            "capabilities": compat.get("capabilities") or {},
            "editor_control_version": health.get("editor_control_version"),
            "health": health,
        }

    return {
        "available": False,
        "reason": last_reason,
        "stale_discovery_path": str(found_file) if found_file else None,
    }


def get_native_capabilities_summary() -> dict[str, Any]:
    """汇总本机两套零积分原生能力状态（不含敏感 token，供 get_environment_state 安全展示）。"""
    inst = detect_jianying_installation()
    bridge = discover_http_bridge(timeout_sec=0.8)
    safe_bridge: dict[str, Any] = {
        "available": bool(bridge.get("available")),
        "reason": bridge.get("reason", "ok") if not bridge.get("available") else "ok",
    }
    if bridge.get("available"):
        safe_bridge.update(
            {
                "port": bridge.get("port"),
                "pid": bridge.get("pid"),
                "protocol": bridge.get("protocol"),
                "application": bridge.get("application"),
                "capabilities": bridge.get("capabilities"),
                "editor_control_version": bridge.get("editor_control_version"),
            }
        )
        # 只读附带当前打开的编辑器状态
        try:
            st_code, st_body = _http_json(
                bridge["origin"],
                "/editor/state",
                bridge["token"],
                method="GET",
                protocol=bridge["protocol"],
                timeout_sec=1.2,
            )
            if st_code == 200 and isinstance(st_body, dict):
                safe_bridge["editor_state"] = {
                    "ready": st_body.get("ready"),
                    "projectId": st_body.get("projectId"),
                    "timelineId": st_body.get("timelineId"),
                }
        except Exception:
            pass

    return {
        "zero_credit_firewall": True,
        "lyra_offline_engine": {
            "available": bool(inst.get("lyra_available")),
            "version": inst.get("version"),
            "version_dir": inst.get("version_dir"),
            "reason": inst.get("reason"),
        },
        "native_http_bridge": safe_bridge,
    }


def _wait_for_bridge(wait_seconds: float = 12.0) -> dict[str, Any]:
    deadline = time.monotonic() + max(1.0, float(wait_seconds))
    while True:
        bridge = discover_http_bridge(timeout_sec=1.2)
        if bridge.get("available"):
            return bridge
        if time.monotonic() >= deadline:
            return bridge
        time.sleep(0.5)


def open_draft_in_jianying(
    draft_name: str,
    draft_path: str | None = None,
    launch_if_needed: bool = True,
    wait_seconds: float = 10.0,
    side_by_side: bool = False,
) -> dict[str, Any]:
    """优先通过 Native Bridge 直开目标草稿；无 Bridge（如旧版剪映）时平滑降级为直接启动 JianyingPro.exe。"""
    bridge = discover_http_bridge(timeout_sec=1.2)
    launched_exe = False

    if not bridge.get("available") and launch_if_needed:
        exe = detect_jianying_installation().get("jianying_exe") or engine.detect_jianying_exe()
        if exe:
            subprocess.Popen([exe], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            launched_exe = True
            bridge = _wait_for_bridge(wait_seconds=wait_seconds)

    if not bridge.get("available"):
        return {
            "opened_directly": False,
            "launched_jianying": launched_exe,
            "mode": "exe_launch_fallback",
            "reason": bridge.get("reason", "native_bridge_unavailable"),
            "draft_name": draft_name,
            "draft_path": draft_path,
            "note": "剪映 Native Bridge 未就绪（可能是旧版剪映或刚启动加载中），已回退为启动客户端，请在草稿箱中点开目标草稿。",
        }

    # 通过 /editor/projects/query 按草稿名定位 projectId
    project_id: str | None = None
    try:
        q_code, q_body = _http_json(
            bridge["origin"],
            "/editor/projects/query",
            bridge["token"],
            method="POST",
            body={"query": draft_name, "kind": "editor", "pageSize": 20},
            protocol=bridge["protocol"],
            timeout_sec=5.0,
        )
        if q_code == 200 and isinstance(q_body.get("projects"), list):
            for proj in q_body["projects"]:
                if not isinstance(proj, dict):
                    continue
                pname = proj.get("draft_name") or proj.get("name") or proj.get("project_name") or ""
                ppath = proj.get("draft_path") or ""
                if pname == draft_name or (draft_path and ppath and Path(ppath).resolve() == Path(draft_path).resolve()):
                    project_id = proj.get("project_id") or proj.get("projectId")
                    break
    except Exception:
        pass

    if not project_id:
        return {
            "opened_directly": False,
            "launched_jianying": launched_exe,
            "mode": "bridge_connected_draft_unindexed",
            "draft_name": draft_name,
            "draft_path": draft_path,
            "note": "Native Bridge 已连接，但剪映尚未索引到刚写入的新草稿，请在剪映草稿箱刷新后打开。",
        }

    o_code, o_body = _http_json(
        bridge["origin"],
        "/editor/project/open",
        bridge["token"],
        method="POST",
        body={"projectId": project_id},
        protocol=bridge["protocol"],
        timeout_sec=10.0,
    )
    layout_result = None
    if o_code == 200 and side_by_side:
        try:
            l_code, l_body = _http_json(
                bridge["origin"],
                "/editor/window/layout",
                bridge["token"],
                method="POST",
                body={"preset": "side_by_side"},
                protocol=bridge["protocol"],
                timeout_sec=3.0,
            )
            layout_result = {"status": l_code, "body": l_body}
        except Exception:
            pass

    return {
        "opened_directly": o_code == 200,
        "launched_jianying": launched_exe,
        "mode": "native_bridge",
        "project_id": project_id,
        "draft_name": draft_name,
        "draft_path": draft_path,
        "http_status": o_code,
        "response": o_body,
        "layout": layout_result,
    }


def _validate_mp4_mov_ftyp(file_path: Path) -> bool:
    if not file_path.is_file() or file_path.is_symlink():
        return False
    size = file_path.stat().st_size
    if size < 12:
        return False
    with file_path.open("rb") as fp:
        head = fp.read(12)
    return head[4:8] == b"ftyp"


def _validate_export_options(
    title: str | None,
    directory: str | None,
    resolution: str | None,
    fmt: str | None,
    frame_rate: float | None,
    outputs: list[str] | None,
) -> dict[str, Any]:
    opts: dict[str, Any] = {}
    if title is not None:
        clean_title = engine._sanitize_name(title)
        if len(clean_title) > 180:
            raise ValueError("导出标题长度不能超过 180 字符")
        opts["title"] = clean_title
    if directory is not None:
        dp = Path(directory)
        if not dp.is_absolute():
            raise ValueError("directory 必须为绝对路径")
        dp.mkdir(parents=True, exist_ok=True)
        opts["directory"] = str(dp.resolve())
    if resolution is not None:
        if resolution not in _ALLOWED_RESOLUTIONS:
            raise ValueError(f"resolution 仅支持 {sorted(_ALLOWED_RESOLUTIONS)}")
        opts["resolution"] = resolution
    if fmt is not None:
        u = fmt.upper()
        if u not in _ALLOWED_FORMATS:
            raise ValueError(f"format 仅支持 {sorted(_ALLOWED_FORMATS)}")
        opts["format"] = u
    if frame_rate is not None:
        fr = float(frame_rate)
        if fr not in _ALLOWED_FRAME_RATES:
            raise ValueError(f"frame_rate 仅支持 {sorted(_ALLOWED_FRAME_RATES)}")
        opts["frameRate"] = int(fr) if fr.is_integer() else fr
    if outputs is not None:
        if not outputs or any(o not in _ALLOWED_OUTPUTS for o in outputs) or len(set(outputs)) != len(outputs):
            raise ValueError(f"outputs 仅支持去重后的 {_ALLOWED_OUTPUTS}")
        opts["outputs"] = [o for o in _ALLOWED_OUTPUTS if o in outputs]
    return opts


def export_native_video(
    project_id: str | None = None,
    draft_path: str | None = None,
    request_id: str | None = None,
    title: str | None = None,
    directory: str | None = None,
    resolution: str = "1080P",
    fmt: str = "MP4",
    frame_rate: float | None = None,
    outputs: list[str] | None = None,
    mode: str = "auto",
    wait_timeout_sec: float = 180.0,
    auto_sync: bool = True,
    auto_launch: bool = False,
    on_existing: str = "unique",
) -> dict[str, Any]:
    """零积分调用剪映 12 原生导出引擎（含全部花字/滤镜/特效/蒙版/转场），不调用剪映内置 Agent。

    支持：
    - session 模式（默认优先）：直接按 draft_path 建立 `/infinite-canvas/session` 并调用 `startMcpVideoExport` /
      `getMcpVideoExport`，不抢前台焦点，不要求剪映手工切草稿；
    - editor 模式：当需要同时导出 `audio/gif/subtitle` 多产物时，对剪映当前已打开工程走 `/editor/control`；
    - 幂等与安全：`request_id` 跨进程持久化防重、输出已存在检测（on_existing=unique|error|return_existing）、
      PID 重启/状态未知先查任务与目录绝不盲目重复提交、`ftyp` 魔数校验。
    """
    if mode not in ("auto", "session", "editor"):
        raise ValueError("mode 仅支持 auto、session 或 editor")
    if on_existing not in ("unique", "error", "return_existing"):
        raise ValueError("on_existing 仅支持 unique、error 或 return_existing")

    req_id = request_id or f"exp_{time.time_ns()}_{os.getpid()}"
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", req_id):
        raise ValueError("request_id 仅允许字母、数字、下划线和短横线（1-128 字符）")

    if project_id and draft_path:
        raise ValueError("请只传 project_id 或 draft_path，避免导出错误工程")
    opts = _validate_export_options(title, directory, resolution, fmt, frame_rate, outputs)
    ledger = _load_export_ledger()

    resolved_draft_path: Path | None = None
    sync_info: dict[str, Any] | None = None
    if project_id:
        proj = engine.load_project(project_id)
        if not opts.get("title"):
            opts["title"] = engine._sanitize_name(f"{proj['name']}_native")
        if auto_sync and req_id not in ledger:
            sync_info = engine.sync_to_jianying(project_id, allow_replace=False)
            resolved_draft_path = Path(sync_info["draft_path"]).resolve()
        elif proj.get("last_synced_draft") and Path(proj["last_synced_draft"]).is_dir():
            resolved_draft_path = Path(proj["last_synced_draft"]).resolve()
        else:
            raise ValueError("该托管工程尚未同步到剪映草稿箱，请传 auto_sync=True 或先调用 sync_to_jianying")
    elif draft_path:
        dp = Path(draft_path)
        if not dp.is_dir():
            raise FileNotFoundError(f"草稿目录不存在: {draft_path}")
        resolved_draft_path = dp.resolve()
        if not opts.get("title"):
            opts["title"] = engine._sanitize_name(f"{resolved_draft_path.name}_native")
    else:
        raise ValueError("请提供 project_id 或 draft_path")

    if not opts.get("directory"):
        default_dir = (engine.BASE_DIR / "exports" / (project_id or resolved_draft_path.name))
        default_dir.mkdir(parents=True, exist_ok=True)
        opts["directory"] = str(default_dir.resolve())

    # 幂等签名校验（先查进程内与落盘台账）
    sig = engine.digest([str(resolved_draft_path), mode, opts])
    from .sync_guard import _draft_content_hash
    draft_hash = _draft_content_hash(resolved_draft_path)
    if draft_hash == "missing":
        raise ValueError("未找到草稿内容，停止导出")
    existing = ledger.get(req_id)
    if existing and (existing.get("draft_hash",draft_hash) != draft_hash or
                     (project_id and existing.get("revision") and existing["revision"] != engine.revision(proj))):
        raise ValueError("该 request_id 对应的草稿或工程版本已改变，请先查询历史任务，不可当成当前版本")
    if existing and existing.get("signature") != sig:
        raise ValueError(f"request_id '{req_id}' 已用于其他导出参数，请更换新的 request_id")

    ext = (opts.get("format") or "MP4").lower()
    planned_out = Path(opts["directory"]) / f"{opts['title']}.{ext}"
    existing_output_detected = planned_out.is_file()
    if existing_output_detected and not existing:
        if on_existing == "error":
            return {
                "status": "output_already_exists",
                "zero_credit": True,
                "request_id": req_id,
                "existing_path": str(planned_out.resolve()),
                "ftyp_verified": _validate_mp4_mov_ftyp(planned_out),
                "size_bytes": planned_out.stat().st_size,
                "message": "目标输出文件已存在且 on_existing='error'，未提交导出。",
            }
        if on_existing == "return_existing" and _validate_mp4_mov_ftyp(planned_out):
            return {
                "status": "exported",
                "engine": "existing_output_reused",
                "zero_credit": True,
                "request_id": req_id,
                "draft_path": str(resolved_draft_path),
                "output_path": str(planned_out.resolve()),
                "ftyp_verified": True,
                "size_bytes": planned_out.stat().st_size,
                "reused_existing": True,
            }

    bridge = discover_http_bridge(timeout_sec=1.5)
    if not bridge.get("available") and auto_launch:
        exe = detect_jianying_installation().get("jianying_exe") or engine.detect_jianying_exe()
        if exe:
            subprocess.Popen([exe], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            bridge = _wait_for_bridge(wait_seconds=15.0)

    if not bridge.get("available"):
        discovered = _scan_matching_output_files(opts.get("directory"), opts.get("title"), ext)
        return {
            "status": "native_bridge_unavailable",
            "zero_credit": True,
            "reason": bridge.get("reason", "jianying_not_running"),
            "draft_path": str(resolved_draft_path),
            "sync_info": sync_info,
            "discovered_files": discovered,
            "fallback_hint": (
                "本机剪映 12 Native Bridge 当前未运行（剪映未打开或为不支持 Native Bridge 的旧版）。"
                "草稿已同步落盘，可：① 打开本机剪映专业版 11.9.1+/12+ 后重试本工具；"
                "② 在剪映内手工点导出；③ 或调用 export_video 走内置 FFmpeg 粗剪代理导出。"
            ),
        }

    # PID 重启与任务未知状态保护：先查任务与输出目录，绝不盲目重提
    if existing:
        if existing.get("pid") != bridge.get("pid"):
            discovered = _scan_matching_output_files(opts.get("directory"), opts.get("title"), ext)
            return {
                "status": "export_unknown",
                "code": "jianying_restarted",
                "request_id": req_id,
                "previous_job_id": existing.get("job_id"),
                "discovered_files": discovered,
                "message": "剪映客户端已重启，原导出任务结果未知；已先核查目标目录文件列表，不会自动重复导出。",
            }
        if existing.get("terminal_result"):
            return {**existing["terminal_result"], "idempotent_replay": True}

        discovered = _scan_matching_output_files(opts.get("directory"), opts.get("title"), ext)
        return {
            "status": "already_submitted",
            "request_id": req_id,
            "job_id": existing.get("job_id"),
            "discovered_files": discovered,
            "message": "相同 request_id 的导出任务已提交过，请先用 query_native_export_status 核查进度与输出目录。",
        }

    effective_mode = mode
    if effective_mode == "auto":
        effective_mode = "editor" if (opts.get("outputs") and set(opts["outputs"]) != {"video"}) else "session"

    origin = bridge["origin"]
    token = bridge["token"]
    proto = bridge["protocol"]
    deadline = time.monotonic() + max(10.0, float(wait_timeout_sec))

    def reserve(**kw):
        if (_draft_content_hash(resolved_draft_path) != draft_hash or
                (project_id and engine.revision(engine.load_project(project_id)) != engine.revision(proj))):
            raise ValueError("提交前草稿或工程已变化，未提交导出")
        record = dict(signature=sig, phase="submitting", pid=bridge.get("pid"), mode=effective_mode,
                      draft_hash=draft_hash,revision=engine.revision(proj) if project_id else None,
                      directory=opts["directory"], title=opts["title"], draft_path=str(resolved_draft_path),
                      expects_video="video" in (opts.get("outputs") or ["video"]), **kw)
        if not _save_export_record(req_id, record, reserve=True):
            return None
        return record

    def dispatch(*args,**kw):
        # The caller must get the generated identifier even if the response was lost.
        try:
            return _http_json(*args,**kw)
        except (OSError, ValueError, RuntimeError) as exc:
            return 0, {"error":type(exc).__name__}

    def uncertain(code, rec):
        return dict(status="export_unknown",request_id=req_id,job_id=rec.get("job_id"),
                    phase=rec["phase"],http_code=code,expected_directory=opts["directory"],
                    message="提交后未获得可靠回执，请用原 request_id 调用 query_native_export_status，勿重复提交。")

    duplicate = dict(status="already_submitted",request_id=req_id,
                     message="另一客户端已登记，请用 query_native_export_status 查询，勿重复提交")
    if effective_mode == "session":
        index_deadline=min(deadline,time.monotonic()+20)
        while True:
            s_code, s_body = _http_json(
                origin,
                "/infinite-canvas/session",
                token,
                method="POST",
                body={"draft_path": str(resolved_draft_path)},
                protocol=proto,
                timeout_sec=15.0,
            )
            if s_code!=404 or s_body.get("error")!="draft_not_found":break
            if time.monotonic()>=index_deadline:
                return {"status":"draft_not_indexed","draft_path":str(resolved_draft_path),"message":"未提交导出。请在剪映刷新后使用同一草稿，auto_sync=False。"}
            time.sleep(1)
        if s_code != 200 or not s_body.get("session_id"):
            raise RuntimeError(f"创建剪映原生导出会话失败(HTTP {s_code}): {s_body}")
        session_id = str(s_body["session_id"])
        keep_session = False
        try:
            ext = (opts.get("format") or "MP4").lower()
            out_file = str(Path(opts["directory"]) / f"{opts['title']}.{ext}")
            rec = reserve(session_id=session_id, expected_output_path=out_file,
                          existing_output_detected=existing_output_detected, sync_info=sync_info)
            if not rec:
                return duplicate
            # A lost start/poll response does not prove that the client stopped exporting.
            keep_session = True
            jsb_code, jsb_body = dispatch(
                origin,
                f"/infinite-canvas/session/{session_id}/jsb",
                token,
                method="POST",
                body={
                    "method": "startMcpVideoExport",
                    "params": {
                        "output_path": out_file,
                        "suppress_inactive_activation": True,
                        "unique_output": True,
                        "export_options": opts,
                    },
                },
                protocol=proto,
                timeout_sec=30.0,
            )
            if jsb_code != 200 or jsb_body.get("code") != 1 or not (jsb_body.get("data") or {}).get("jobId"):
                return uncertain(jsb_code, rec)
            job_id = str(jsb_body["data"]["jobId"])
            rec.update(phase="running", job_id=job_id)
            _save_export_record(req_id, rec)

            while True:
                p_code, p_body = dispatch(
                    origin,
                    f"/infinite-canvas/session/{session_id}/jsb",
                    token,
                    method="POST",
                    body={"method": "getMcpVideoExport", "params": {"jobId": job_id}},
                    protocol=proto,
                    timeout_sec=15.0,
                )
                if p_code != 200 or p_body.get("code") != 1:
                    return uncertain(p_code, rec)
                job = p_body.get("data") or {}
                result = _terminal(req_id, rec, job)
                if result:
                    keep_session = False
                    return result
                if time.monotonic() >= deadline:
                    keep_session = True
                    return {
                        "status": "timeout_running",
                        "engine": "jianying_native_session",
                        "zero_credit": True,
                        "request_id": req_id,
                        "job_id": job_id,
                        "session_id": session_id,
                        "draft_path": str(resolved_draft_path),
                        "message": "导出仍在剪映后台执行中，请调用 query_native_export_status 查询进度或检查目标目录，勿更换 request_id 重复发起导出。",
                    }
                time.sleep(0.8)
        finally:
            if not keep_session:
                try:
                    _http_json(origin, f"/infinite-canvas/session/{session_id}", token, method="DELETE", protocol=proto, timeout_sec=5.0)
                except Exception:
                    pass

    # editor 模式（/editor/control，多产物 video/audio/gif/subtitle）
    st_code, st_body = _http_json(origin, "/editor/state", token, method="GET", protocol=proto, timeout_sec=5.0)
    if st_code != 200 or not st_body.get("ready") or not st_body.get("projectId"):
        return {
            "status": "project_not_open_in_editor",
            "engine": "jianying_native_editor",
            "zero_credit": True,
            "message": "editor 多产物导出模式需要先在剪映中打开目标工程；或改用 mode='session' 直接按草稿路径导出视频。",
        }
    active_pid = str(st_body["projectId"])
    meta_path=resolved_draft_path/"draft_meta_info.json"
    target_id = None
    if meta_path.is_file():
        try:
            target_id = json.loads(meta_path.read_text("utf-8-sig")).get("draft_id")
        except (OSError, ValueError):
            target_id = None
    if not target_id or str(target_id).casefold()!=active_pid.casefold():
        return {"status":"wrong_active_project","message":"当前剪映工程与目标不符，未导出。"}
    rec_ed = reserve(editor_project_id=active_pid)
    if not rec_ed:
        return duplicate
    c_code, c_body = dispatch(
        origin,
        "/editor/control",
        token,
        method="POST",
        body={
            "projectId": active_pid,
            "requestId": req_id,
            "operation": "start_export",
            "confirmed": True,
            "suppress_inactive_activation": True,
            "unique_output": True,
            "exportOptions": opts,
        },
        protocol=proto,
        timeout_sec=30.0,
    )
    if c_code != 200 or not c_body.get("jobId"):
        return uncertain(c_code, rec_ed)
    job_id = str(c_body["jobId"])
    rec_ed.update(phase="running", job_id=job_id)
    _save_export_record(req_id, rec_ed)

    while True:
        q_code, q_body = dispatch(
            origin,
            "/editor/control",
            token,
            method="POST",
            body={"projectId": active_pid, "jobId": job_id, "operation": "export_status"},
            protocol=proto,
            timeout_sec=15.0,
        )
        if q_code != 200:
            return uncertain(q_code, rec_ed)
        result = _terminal(req_id, rec_ed, q_body)
        if result:
            return result
        if time.monotonic() >= deadline:
            return {
                "status": "timeout_running",
                "engine": "jianying_native_editor",
                "zero_credit": True,
                "request_id": req_id,
                "job_id": job_id,
                "message": "多轨导出仍在后台运行，请稍后核对导出目录，勿重复发起。",
            }
        time.sleep(0.8)

