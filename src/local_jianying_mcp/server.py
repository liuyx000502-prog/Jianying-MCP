"""本地零积分剪映 MCP 服务器 v2（导演级全功能精剪版）。

基于 pyJianYingDraft + FFmpeg/FFprobe，由调用方 Agent 直接驱动剪映原生多轨精剪，
全程不调用剪映云端 AI，零积分消耗。
"""

from __future__ import annotations
from . import (
    audio_post,
    catalog,
    color_grade,
    continuity,
    media_library,
    motion_speed,
    native_bridge,
    presets,
    preview_export,
    resources,
    review_repair,
    smartcut,
    subtitles_pro,
    sync_guard,
    templates,
    timecode,
    timeline_ops,
    tracks,
    variants,
    visual_grid,
)

import argparse
import base64
import json
import os
from functools import wraps
from pathlib import Path
import subprocess
from typing import Any

import mcp.types as types
from mcp.server.mcpserver import MCPServer

from mcp.server.mcpserver.exceptions import ToolError
from . import engine, client_assets, panel, online, dynamic, __version__

mcp = MCPServer(
    name="local-jianying-mcp",
    version=__version__,
    instructions=(
        f"Local Jianying MCP {__version__}：批量编辑传唯一 request_id 和 expected_revision。重试复用原编号；saved_sync_failed 只核对同步，不重复添加。原生导出请求未确认先查询，不另起编号。"
        "选定单项后 probe_online_resource → review_online_probe 目视审查 → apply_online_resource 或 add_selected_sticker → 新建同步、原生回看。binding 为空不表示不可用，优先按在线精确 ID 与 slots。包装前按意图调用 explore_online_resources 看未下载候选，先比较动态封面再决定。未知权限不能判定会员过期；禁止全库下载，封面不能用作作品素材。先试样后应用，原生回看；物理封死 /editor/task 与 /hub 计费路由。支持有理数帧级定位与 VFR 实测 PTS 剪辑（锁定帧不可静默移动）、三方手改保护与分支同步、动态区间/切点慢看及修改前后对照预览、单帧黑闪/淡出/暗景分类核验、批量素材增量分析与内容哈希重连、切点连续性帧证、多属性联动关键帧与变速曲线矩阵、中文智能断句与原生局部样式、真实人声活动闪避与 J/L-cut 及尾字截断检测、镜头调色测量与刻意色差保护、资源五态分离核查、A/B/C 多版本方案以及统一审片问题清单与外科返修。审美分歧交导演判断，未经确认不付费、不替换效果、不覆盖用户手改草稿。"
    ),
)


def _ok(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)


def input_errors(fn):
    @wraps(fn)
    def wrapped(*args,**kw):
        try:
            return fn(*args,**kw)
        except (ValueError,FileNotFoundError,KeyError,FileExistsError,RuntimeError,OSError,subprocess.TimeoutExpired) as exc:
            raise ToolError(str(exc)) from exc
    return wrapped


@mcp.tool()
@input_errors
def get_environment_state() -> str:
    """检查本机剪映草稿目录、剪映主程序、零积分原生引擎(lyra-cli / Native Bridge)、FFmpeg/FFprobe 与托管工程目录。"""
    drafts_dir, drafts_source = engine.detect_jianying_drafts_dir_with_source()
    return _ok(
        {
            "version": __version__,
            "track_roles": tracks.ROLES,
            "online_selection": "explore_online_resources",
            "online_types":list(online.KINDS),
            "jianying_drafts_dir": str(drafts_dir) if drafts_dir else None,
            "jianying_drafts_dir_source": drafts_source,
            "jianying_exe": engine.detect_jianying_exe(),
            "native_capabilities": native_bridge.get_native_capabilities_summary(),
            "ffmpeg": engine.get_ffmpeg_path(),
            "ffprobe": engine.get_ffprobe_path(),
            "projects_store": str(engine.PROJECTS_DIR),
            "jianying_cache_dir": str(catalog.get_cache_root()),
            "asset_categories": list(engine.ASSET_ENUM_MAP.keys()) + ["flower","bubble","sticker"],
            "text_presets": list(presets.TEXT_PRESETS.keys()),
            "motion_presets": list(presets.MOTION_PRESETS.keys()),
            "easing_curves": list(presets.EASING_FUNCS.keys()),
            "supported_transports": ["stdio", "sse", "streamable-http", "cli-oneshot"],
        }
    )


@mcp.tool()
@input_errors
def list_projects(include_jianying_drafts: bool = True, drafts_dir: str | None = None) -> str:
    """列出本地托管项目以及剪映草稿箱里的已有项目（标明草稿是否明文或已加密）。"""
    return _ok(engine.list_projects(include_jianying_drafts=include_jianying_drafts, drafts_dir=drafts_dir))


@mcp.tool()
@input_errors
def create_project(
    name: str,
    width: int = 1080,
    height: int = 1920,
    fps: int | float | str = 30,
    overwrite: bool = False,
    auto_sync_jianying: bool = False,
) -> str:
    """新建本地剪映项目（默认 1080x1920 竖屏 30fps，支持 24/25/30/'30000/1001' 等有理数帧率），默认仅创建托管工程。"""
    return _ok(
        engine.create_project(
            name=name,
            width=width,
            height=height,
            fps=fps,
            overwrite=overwrite,
            auto_sync_jianying=auto_sync_jianying,
        )
    )


@mcp.tool()
@input_errors
def open_project(
    project_id: str,
    launch_jianying: bool = False,
    side_by_side: bool = False,
) -> str:
    """查看托管项目详情与时间轴概览；launch_jianying=True 时同步草稿并优先通过 Native Bridge 直开目标工程（旧版自动退回拉起客户端）。"""
    proj = engine.load_project(project_id)
    launched = False
    sync_info = None
    native_open = None
    if launch_jianying:
        existing_draft = proj.get("last_synced_draft")
        if existing_draft and Path(existing_draft).is_dir():
            try:
                sync_info = engine.sync_to_jianying(project_id, allow_replace=False)
                open_name, open_path = sync_info["draft_name"], sync_info["draft_path"]
            except ValueError as sync_exc:
                sync_info = {"skipped_auto_sync": True, "reason": str(sync_exc), "draft_path": existing_draft, "draft_name": Path(existing_draft).name}
                open_name, open_path = Path(existing_draft).name, existing_draft
        else:
            sync_info = engine.sync_to_jianying(project_id, allow_replace=False)
            open_name, open_path = sync_info["draft_name"], sync_info["draft_path"]
        native_open = native_bridge.open_draft_in_jianying(
            draft_name=open_name,
            draft_path=open_path,
            launch_if_needed=True,
            side_by_side=side_by_side,
        )
        launched = bool(native_open.get("opened_directly") or native_open.get("launched_jianying"))
        proj = engine.load_project(project_id)
    return _ok(
        {
            "project_id": proj["project_id"],
            "name": proj["name"],
            "width": proj["width"],
            "height": proj["height"],
            "fps": proj["fps"],
            "node_count": len(proj.get("nodes", [])),
            "last_synced_draft": proj.get("last_synced_draft"),
            "sync_info": sync_info,
            "native_open": native_open,
            "launched_jianying": launched,
        }
    )


@mcp.tool()
@input_errors
def inspect_media(file_path: str) -> str:
    """用 ffprobe 探测本地视频、音频或图片的时长、校正旋转后的真实分辨率与横竖方向(orientation)、帧率与音轨信息。"""
    return _ok(engine.inspect_media(file_path))


@mcp.tool()
@input_errors
def analyze_clip_quality(
    file_path: str,
    check_black: bool = True,
    check_silence: bool = True,
    find_steady_window_sec: float | None = None,
) -> str:
    """本地 FFmpeg 零积分质检：检测真实横竖屏、音量均值/峰值、黑帧段、静音段，并可按指定秒数找出最稳黄金窗口（vidstabdetect）。"""
    return _ok(
        engine.analyze_clip_quality(
            file_path=file_path,
            check_black=check_black,
            check_silence=check_silence,
            find_steady_window_sec=find_steady_window_sec,
        )
    )


@mcp.tool()
@input_errors
def find_nodes(
    project_id: str,
    track_type: str = "all",
    keywords: str | None = None,
    node_id: str | None = None,
) -> str:
    """只读查询工程内的时间轴节点（支持按 node_id、track_type=video/audio/text/all、keywords 筛选）。"""
    return _ok(engine.find_nodes(project_id=project_id, track_type=track_type, keywords=keywords, node_id=node_id))


@mcp.tool()
@input_errors
def list_jianying_assets(category: str, keyword: str | None = None, limit: int = 50, offset: int = 0) -> str:
    """is_vip 为本地库标记，不代表账号授权。用 next_offset 继续分页。查询剪映原生效果/字体/动画/滤镜/蒙版/转场名称。

    category 可选: flower, bubble, transition, font, text_intro, text_outro, text_loop,
    video_intro, video_outro, video_group, filter, scene_effect,
    character_effect, mask, audio_effect, tone_effect, mix_mode
    """
    return _ok(engine.list_jianying_assets(category=category, keyword=keyword, limit=limit, offset=offset))


@mcp.tool()
@input_errors
def list_transitions(keyword: str | None = None, limit: int = 50) -> str:
    """快捷查询剪映原生转场名称（等价于 list_jianying_assets('transition')）。"""
    return _ok(engine.list_jianying_assets(category="transition", keyword=keyword, limit=limit)["items"])


@mcp.tool()
@input_errors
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
) -> str:
    """role 可选 main/broll/pip/image/logo/overlay，指定时优先于 track_name。支持传 start_frame/duration_frames/source_start_frame（有理数帧级定位与 VFR 实测 PTS）、locked_frames 锁帧保护、speed_curve 与 color_intent。"""
    return _ok(
        engine.add_video_clip(
            project_id=project_id,
            file_path=file_path,
            start_sec=start_sec,
            duration_sec=duration_sec,
            source_start_sec=source_start_sec,
            track_name=track_name,
            speed=speed,
            volume=volume,
            scale_x=scale_x,
            scale_y=scale_y,
            transform_x=transform_x,
            transform_y=transform_y,
            rotation=rotation,
            alpha=alpha,
            flip_horizontal=flip_horizontal,
            flip_vertical=flip_vertical,
            transition_name=transition_name,
            transition_duration_sec=transition_duration_sec,
            intro_animation=intro_animation,
            intro_duration_sec=intro_duration_sec,
            outro_animation=outro_animation,
            outro_duration_sec=outro_duration_sec,
            group_animation=group_animation,
            group_duration_sec=group_duration_sec,
            filter_name=filter_name,
            filter_intensity=filter_intensity,
            effects=effects,
            mask=mask,
            chroma=chroma,
            background_filling=background_filling,
            mix_mode=mix_mode,
            color_adjust=color_adjust,
            keyframes=keyframes,
            role=role,
            label=label,
            start_frame=start_frame,
            duration_frames=duration_frames,
            source_start_frame=source_start_frame,
            locked_frames=locked_frames,
            speed_curve=speed_curve,
            color_intent=color_intent,
        )
    )


@mcp.tool()
@input_errors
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
) -> str:
    """role 可选 voice/dialogue/ambient/sfx/bgm，指定时优先于 track_name。支持帧级定位参数与锁定帧保护。"""
    return _ok(
        engine.add_audio_clip(
            project_id=project_id,
            file_path=file_path,
            start_sec=start_sec,
            duration_sec=duration_sec,
            source_start_sec=source_start_sec,
            track_name=track_name,
            speed=speed,
            volume=volume,
            fade_in_sec=fade_in_sec,
            fade_out_sec=fade_out_sec,
            audio_effect=audio_effect,
            tone_effect=tone_effect,
            volume_keyframes=volume_keyframes,
            role=role,
            label=label,
            start_frame=start_frame,
            duration_frames=duration_frames,
            source_start_frame=source_start_frame,
            locked_frames=locked_frames,
            speed_curve=speed_curve,
        )
    )


@mcp.tool()
@input_errors
def auto_duck_bgm(
    project_id: str,
    bgm_node_id: str,
    voice_track_name: str = "audio_voice",
    normal_volume: float = 0.6,
    duck_volume: float = 0.18,
    ramp_sec: float = 0.25,
) -> str:
    """自动给 BGM 音轨打音量闪避关键帧：人声出现时平滑压低到 duck_volume，停顿回升到 normal_volume。"""
    return _ok(
        engine.auto_duck_bgm(
            project_id=project_id,
            bgm_node_id=bgm_node_id,
            voice_track_name=voice_track_name,
            normal_volume=normal_volume,
            duck_volume=duck_volume,
            ramp_sec=ramp_sec,
        )
    )


@mcp.tool()
@input_errors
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
    border_color_hex: str | None = None,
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
) -> str:
    """role 可选 brand/title/subtitle/caption/step/number/english/company/note。支持 style_ranges 局部字色字号原生可编辑样式、word_timings 逐词时序与帧级定位。"""
    b_arg = engine._UNSET if border_color_hex is None else border_color_hex
    return _ok(
        engine.add_text_clip(
            project_id=project_id,
            text=text,
            start_sec=start_sec,
            duration_sec=duration_sec,
            track_name=track_name,
            font_name=font_name,
            font_size=font_size,
            color_hex=color_hex,
            bold=bold,
            italic=italic,
            align=align,
            border_color_hex=b_arg,
            border_width=border_width,
            background=background,
            shadow=shadow,
            intro_animation=intro_animation,
            intro_duration_sec=intro_duration_sec,
            outro_animation=outro_animation,
            outro_duration_sec=outro_duration_sec,
            loop_animation=loop_animation,
            transform_x=transform_x,
            transform_y=transform_y,
            scale_x=scale_x,
            scale_y=scale_y,
            auto_wrapping=auto_wrapping,
            max_line_width=max_line_width,
            letter_spacing=letter_spacing,
            line_spacing=line_spacing,
            alpha=alpha,
            keyframes=keyframes,
            flower=flower, bubble=bubble,
            role=role,
            preset=preset,
            label=label,
            start_frame=start_frame,
            duration_frames=duration_frames,
            locked_frames=locked_frames,
            style_ranges=style_ranges,
            word_timings=word_timings,
        )
    )


@mcp.tool()
@input_errors
def import_srt(
    project_id: str,
    srt_path: str,
    track_name: str = "text_subtitles",
    time_offset_sec: float = 0.0,
    font_name: str | None = None,
    font_size: float | None = None,
    color_hex: str | None = None,
    border_color_hex: str | None = None,
    background: dict[str, Any] | None = None,
    transform_y: float | None = None,
    preset: str | None = None,
) -> str:
    """批量导入 SRT 字幕文件为可单独编辑的文字节点（单次原子落盘，支持统一字体/描边/衬底或内置 preset，显式参数优先于 preset）。"""
    b_arg = engine._UNSET if border_color_hex is None else border_color_hex
    return _ok(
        engine.import_srt(
            project_id=project_id,
            srt_path=srt_path,
            track_name=track_name,
            time_offset_sec=time_offset_sec,
            font_name=font_name,
            font_size=font_size,
            color_hex=color_hex,
            border_color_hex=b_arg,
            background=background,
            transform_y=transform_y,
            preset=preset,
        )
    )


@mcp.tool()
@input_errors
def update_node(project_id: str, node_id: str, patch: dict[str, Any]) -> str:
    """按 node_id 局部修改任意片段属性（导演提意见后精准微调时间、动画、滤镜、蒙版、文字、音量等）。"""
    return _ok(engine.update_node(project_id=project_id, node_id=node_id, patch=patch))


@mcp.tool()
@input_errors
def delete_node(project_id: str, node_id: str) -> str:
    """按 node_id 删除指定时间轴节点。"""
    return _ok(engine.delete_node(project_id=project_id, node_id=node_id))


@mcp.tool()
@input_errors
def apply_edit_plan(
    project_id: str,
    plan: dict[str, Any],
    replace_existing: bool = False,
    auto_sync_jianying: bool = True,
    request_id: str | None = None,
    expected_revision: str | None = None,
) -> str:
    """批量应用 video_clips/audio_clips/text_clips。建议传唯一 request_id 及 find_nodes.revision；原参数重试不重复添加。
    saved_sync_failed 表示工程已保存但同步未完成，只核对同步，不重放剪辑计划。"""
    import re
    keys = {"video_clips", "audio_clips", "text_clips"}
    if set(plan) - keys or not any(plan.values()) or any(not isinstance(x,list) for x in plan.values()):
        raise ValueError("剪辑计划为空、含未知字段或片段列表格式有误")
    if request_id is not None and not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}",request_id):
        raise ValueError("请提供有效的请求编号")
    signature = engine.digest([plan,replace_existing,auto_sync_jianying,expected_revision])
    with engine.edit_batch(project_id) as proj:
        current = engine.revision(proj)
        old = proj.get("plan_receipts",{}).get(request_id) if request_id else None
        if old:
            if old["signature"] != signature:
                raise ValueError("请求编号已用于其他剪辑计划")
            return _ok(dict(status="already_applied",request_id=request_id,managed_saved=True,
                            added=old["added"],applied_revision=old["revision"],revision=current,
                            sync_result=None,message="未重复添加或同步。先核对当前版本及 preview_draft_sync。"))
        if expected_revision is not None and expected_revision != current:
            raise ValueError("时间线已变化，请重新 find_nodes")
        if replace_existing:
            proj["nodes"] = []
            engine.save_project(proj)

        added: dict[str, list[str]] = {"video": [], "audio": [], "text": []}
        for vc in (plan.get("video_clips") or []):
            if not isinstance(vc, dict):
                raise ValueError("video_clips 元素必须为对象(dict)")
            node = engine.add_video_clip(project_id=project_id, **vc)
            added["video"].append(node["node_id"])
        for ac in (plan.get("audio_clips") or []):
            if not isinstance(ac, dict):
                raise ValueError("audio_clips 元素必须为对象(dict)")
            node = engine.add_audio_clip(project_id=project_id, **ac)
            added["audio"].append(node["node_id"])
        for tc in (plan.get("text_clips") or []):
            if not isinstance(tc, dict):
                raise ValueError("text_clips 元素必须为对象(dict)")
            node = engine.add_text_clip(project_id=project_id, **tc)
            added["text"].append(node["node_id"])

        rev = engine.revision(proj)
        if request_id:
            proj.setdefault("plan_receipts",{})[request_id] = dict(signature=signature,revision=rev,added=added)

    result = dict(status="saved",managed_saved=True,added=added,request_id=request_id,
                  revision=rev,sync_result=None)
    if auto_sync_jianying:
        try:
            if engine.revision(engine.load_project(project_id)) != rev:
                raise ValueError("计划已保存，但其他客户端又修改了时间线")
            result["sync_result"] = json.loads(sync_to_jianying(project_id))
        except (OSError,ValueError,RuntimeError,ToolError,subprocess.TimeoutExpired) as exc:
            result.update(status="saved_sync_failed",sync_error=str(exc),
                          message="剪辑已保存，不要重复添加。先 preview_draft_sync 核对，再单独处理同步。")
    return _ok(result)


@mcp.tool()
@input_errors
def sync_to_jianying(
    project_id: str,
    draft_name: str | None = None,
    drafts_dir: str | None = None,
    allow_replace: bool = False,
) -> str:
    """首次写入；已有工程返回差异预览，不写入。确认后用 commit_draft_sync。"""
    if allow_replace: raise ValueError("MCP 不直接替换旧草稿，请走三方同步或新建分支")
    from . import sync_guard as sg
    pid=engine.load_project(project_id)["project_id"]
    if engine.load_project(pid).get("last_synced_draft") or sg._baseline_file(pid).exists():
        return _ok(dict(status="preview",committed=False,**sg.preview_draft_sync(pid)))
    return _ok(
        engine.sync_to_jianying(
            project_id=project_id,
            draft_name=draft_name,
            drafts_dir=drafts_dir,
            allow_replace=allow_replace,
        )
    )


@mcp.tool()
@input_errors
def preview_frames(
    project_id: str,
    timestamps_sec: list[float] | None = None,
    count: int = 4,
    output_dir: str | None = None,
    make_grid: bool = True,
    renderer: str = "auto",
) -> str:
    """抽取时间线预览帧并默认生成 3×2 深灰底宫格图（renderer='auto' 在剪映 12 下自动用真·原生渲染，旧版自动退回 FFmpeg 代理）。"""
    return _ok(
        engine.preview_frames(
            project_id=project_id,
            timestamps_sec=timestamps_sec,
            count=count,
            output_dir=output_dir,
            make_grid=make_grid,
            renderer=renderer,
        )
    )


@mcp.tool()
@input_errors
def export_video(
    project_id: str,
    title: str | None = None,
    directory: str | None = None,
    resolution: str = "original",
    format: str = "MP4",
    fps: int | float | str | None = None,
) -> str:
    """用 FFmpeg 导出帧精确本地代理 MP4/MOV（显式返回 rendering_fidelity 说明未渲染属性，不可替代原生终版）。"""
    return _ok(
        engine.export_video(
            project_id=project_id,
            title=title,
            directory=directory,
            resolution=resolution,
            fmt=format,
            fps=fps,
        )
    )



@mcp.tool()
@input_errors
def review_timeline(project_id: str) -> str:
    """交付前检查素材存在性、主轨空隙、同轨重叠、越界音频与字幕，并在临时目录试编译。"""
    import tempfile
    from pathlib import Path
    import math
    project = engine.load_project(project_id)
    errors, warnings, ends = [], [], {}
    frames = 1 / max(1, project["fps"])
    is_portrait = int(project.get("height", 0)) > int(project.get("width", 0))
    media_dur_cache: dict[str, float | None] = {}
    for n in sorted(project["nodes"], key=lambda x: float(x["start_sec"])):
        key = (n["track_type"], n["track_name"])
        start, duration = float(n["start_sec"]), float(n["duration_sec"])
        tag = n["node_id"]
        if not math.isfinite(start + duration) or start < 0 or duration <= 0:
            errors.append(f"{tag} 时间无效")
            continue
        if key[0] in ("audio", "video"):
            fpath = n["file_path"]
            if not Path(fpath).is_file():
                errors.append(f"{tag} 缺失素材 {fpath}")
            elif n.get("media_type") != "image":
                if fpath not in media_dur_cache:
                    try:
                        media_dur_cache[fpath] = engine.inspect_media(fpath).get("duration_sec")
                    except Exception:
                        media_dur_cache[fpath] = None
                src_total = media_dur_cache[fpath]
                if src_total is not None:
                    need = float(n.get("source_start_sec", 0.0)) + duration * float(n.get("speed", 1.0))
                    if need > src_total + 0.05:
                        errors.append(f"{tag} 源素材越界：需要 {need:.3f}s，原片仅 {src_total:.3f}s")
        elif key[0] == "text" and is_portrait:
            ty = float(n.get("transform_y", 0.0))
            if ty < -0.58:
                warnings.append(f"{tag} 位于 9:16 底部保守禁区(transform_y={ty:.2f})，可能被抖音标题/组件遮挡")
            elif ty > 0.78:
                warnings.append(f"{tag} 位于 9:16 顶部保守禁区(transform_y={ty:.2f})，可能被顶部栏遮挡")
        prev = ends.get(key, 0)
        if start < prev - 0.0001:
            errors.append(f"{tag} 同轨重叠 {prev-start:.3f}s")
        if key == ("video", "video_main") and start - prev >= frames:
            warnings.append(f"{tag} 主轨空隙 {prev:.3f}–{start:.3f}s")
        ends[key] = max(prev, start + duration)
    end = max((v for k,v in ends.items() if k[0]=="video"), default=0)
    if not end:
        warnings.append("时间线没有画面")
    for key, t in ends.items():
        if t > end + frames:
            warnings.append(f"{key[1]} 超出画面 {t-end:.3f}s")
    if not errors:
        try:
            with tempfile.TemporaryDirectory() as root:
                warnings.extend(engine._compile(project, Path(root), "check"))
        except Exception as exc:
            errors.append(str(exc))
    pf = resources.preflight_project_resources(project_id, refresh=False, max_alternatives=0)
    resource_summary = {
        "total_references": pf["total_references"],
        "all_downloaded": pf["all_downloaded"],
        "unready_count": len(pf["missing_or_unready"]),
        "status_counts": pf["status_counts"],
    }
    return _ok(
        dict(
            editability=engine.audit_editability(project),
            resource_preflight=resource_summary,
            errors=errors,
            warnings=warnings,
            video_end_sec=end,
            node_count=len(project["nodes"]),
        )
    )


@mcp.tool()
@input_errors
def revise_timeline(project_id: str, expected_revision: str, request_id: str,
                    changes: list[dict[str, Any]], dry_run: bool = True) -> str:
    """按 find_nodes 返回的 revision 局部返修。changes 每项为 {"node_id":"…","patch":{"text":"新台词"}} 或 {"node_id":"…","delete":true}。
    默认只试编译。检查结果后用相同参数和 dry_run=false 提交。只修改托管工程，另行同步草稿。"""
    import re
    if not changes or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", request_id):
        raise ToolError("修改不能为空，请提供有效的请求编号")
    signature = engine.digest([expected_revision, changes])
    with engine.edit_batch(project_id, preview=dry_run) as project:
        current = engine.revision(project)
        receipts = project.setdefault("revision_receipts", {})
        if request_id in receipts:
            saved = receipts[request_id]
            if saved["signature"] != signature:
                raise ToolError("请求编号已用于其他修改")
            return _ok(dict(status="already_applied", applied_revision=saved["revision"], revision=current))
        if expected_revision != current:
            raise ToolError("时间线已变化，请重新 find_nodes")
        indexed = {n["node_id"]: n for n in project["nodes"]}
        diff = {}
        for change in changes:
            nid = change.get("node_id")
            if nid not in indexed or nid in diff:
                raise ToolError(f"未知或重复节点 {nid}")
            node = indexed[nid]
            if set(change) == {"node_id","delete"} and change["delete"] is True:
                diff[nid] = {"deleted": node.get("label") or node.get("text") or nid}
                project["nodes"].remove(node)
                continue
            patch = change.get("patch")
            if isinstance(patch,dict):
                try:
                    patch=engine.normalize_patch(node,patch,project)
                except ValueError as exc:
                    raise ToolError(str(exc)) from exc
            if (set(change) != {"node_id", "patch"} or not isinstance(patch, dict)
                    or not patch or set(patch) - node.keys()
                    or set(patch) & {"node_id","track_type","file_path","media_type"}):
                raise ToolError(f"{nid} 修改字段无效")
            diff[nid] = {k: {"before":node[k],"after":v} for k,v in patch.items()}
            node.update(patch)
        report = json.loads(review_timeline(project_id))
        if report["errors"] and not dry_run:
            raise ToolError(str(report["errors"]))
        result = engine.revision(project)
        if not dry_run:
            receipts[request_id] = dict(signature=signature, revision=result)
        return _ok(dict(status="preview" if dry_run else "applied", revision=result,
                        changes=diff, review=report))


@mcp.tool()
@input_errors
def export_subtitles(project_id: str, track_name: str = "text_subtitles", directory: str | None = None) -> str:
    """按文字轨导出 UTF-8 SRT 字幕，不含花字样式。同名自动另存。"""
    try:
        return _ok(engine.export_srt(project_id, track_name, directory))
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool()
@input_errors
def verify_export(project_id: str, file_path: str, resolution: str = "original",
                  fps: int | float | str | None = None, require_audio: bool | None = None,
                  full_decode: bool = False) -> str:
    """核对本地视频与托管时间线的规格、时长及音轨。可选全片解码，不判定画面内容或会员效果。"""
    project = engine.load_project(project_id)
    meta = engine.inspect_media(file_path)
    width, height = engine._resolve_resolution(project, resolution)
    raw_rate = project.get("fps_rational") or project["fps"] if fps is None else fps
    rate = float(timecode.fps_to_fraction(raw_rate)) if isinstance(raw_rate, str) else float(raw_rate)
    if rate <= 0:
        raise ToolError("帧率必须为正")
    if require_audio is None:
        require_audio = any(n["track_type"] == "audio" for n in project["nodes"])
    duration = max((n["start_sec"] + n["duration_sec"] for n in project["nodes"]), default=0)
    errors = engine.check_specs(meta, width, height, rate, duration, require_audio)
    decoded = None
    if full_decode:
        ffmpeg = engine.get_ffmpeg_path()
        if not ffmpeg:
            raise ToolError("未找到 FFmpeg")
        run = subprocess.run([ffmpeg,"-nostdin","-v","error","-xerror","-i",meta["path"],
                              "-map","0:v:0","-map","0:a?","-f","null","-"],
                             capture_output=True, encoding="utf8", errors="replace",
                             timeout=300, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        decoded = run.returncode == 0
        if not decoded:
            errors.append("解码失败 " + run.stderr[-400:])
    return _ok(dict(passed=not errors, errors=errors, full_decode=decoded, actual=meta,
                    revision=engine.revision(project), expected_audio=require_audio))


@mcp.tool()
@input_errors
def search_resources(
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
) -> str:
    """在线未下载选材请优先 explore_online_resources；本工具检索剪映面板缓存和本地库，支持按 resource_id/effect_id 分别精确查找与状态筛选（valid_payload/incomplete/missing/expired/catalog_only/unknown）。cached_only 仅返回本地存在有效配置与负载的资源。preview_only 筛选有封面线索的素材，实际可用性以 preview_resource 为准。native/compilable 仅表示写入能力，非账号授权证明。"""
    return _ok(
        catalog.search(
            category=category,
            keyword=keyword,
            vip_only=vip_only,
            cached_only=cached_only,
            offset=offset,
            limit=limit,
            refresh=refresh,
            native_only=native_only,
            resource_id=resource_id,
            effect_id=effect_id,
            status_filter=status_filter,
            preview_only=preview_only,
        )
    )


@mcp.tool()
@input_errors
def preview_resource(
    category: str = "all",
    resource_id: str | None = None,
    effect_id: str | None = None,
    name: str | None = None,
    allow_remote: bool = True,
    refresh: bool = False,
    timeout_sec: float = 6.0,
) -> list[types.TextContent | types.ImageContent]:
    """预览资源缩略图及元数据（优先本机真实封面，可选拉取剪映面板受信 HTTPS 官方缩略图）。绝不输出或持久化签名链接，禁止将封面写入时间线。"""
    meta, img_bytes, mime = catalog.preview_resource(
        category=category,
        resource_id=resource_id,
        effect_id=effect_id,
        name=name,
        allow_remote=allow_remote,
        refresh=refresh,
        timeout_sec=timeout_sec,
    )
    out: list[types.TextContent | types.ImageContent] = [types.TextContent(type="text", text=_ok(meta))]
    if img_bytes and mime:
        out.append(types.ImageContent(type="image", data=base64.b64encode(img_bytes).decode("ascii"), mime_type=mime))
    return out


@mcp.tool()
@input_errors
def preflight_project_resources(
    project_id: str,
    refresh: bool = False,
    max_alternatives: int = 3,
) -> str:
    """预检托管工程引用的全部原生资源：区分可编译与本地有效负载状态，列出缺失/残缺/过期项、受影响片段及同分类已下载替代项（禁止跨类混替）。"""
    return _ok(
        resources.preflight_project_resources(
            project_id=project_id,
            refresh=refresh,
            max_alternatives=max_alternatives,
        )
    )


@mcp.tool()
@input_errors
def prepare_resource_probe_draft(
    category: str,
    resource_id: str | None = None,
    effect_id: str | None = None,
    name: str | None = None,
    drafts_dir: str | None = None,
    probe_name: str | None = None,
    refresh: bool = False,
) -> str:
    """在新建专用隔离试样草稿中写入单个待核验资源并生成安全加载指引（不修改正式工程，不盲点剪映窗口，不触发付费 AI）。"""
    return _ok(
        resources.prepare_resource_probe_draft(
            category=category,
            resource_id=resource_id,
            effect_id=effect_id,
            name=name,
            drafts_dir=drafts_dir,
            probe_name=probe_name,
            refresh=refresh,
        )
    )


@mcp.tool()
@input_errors
def verify_resource_download(
    category: str,
    resource_id: str | None = None,
    effect_id: str | None = None,
    name: str | None = None,
    client_note: str | None = None,
    probe_draft_name: str | None = None,
    observed_issue: str | None = None,
    wait_seconds: float = 0,
) -> str:
    """刷新本地缓存索引、核查窗口与试样草稿状态并复查资源是否已具备有效本地配置与负载，可记录未登录/会员授权/付费拦截/超时/切窗状态。"""
    return _ok(
        resources.verify_resource_download(
            category=category,
            resource_id=resource_id,
            effect_id=effect_id,
            name=name,
            client_note=client_note,
            probe_draft_name=probe_draft_name,
            observed_issue=observed_issue,
            wait_seconds=wait_seconds,
        )
    )


@mcp.tool()
@input_errors
def analyze_reference_draft(
    draft_name_or_path: str,
    drafts_dir: str | None = None,
) -> str:
    """拆解现成剪映草稿结构：画布规格、轨道分布、可替换素材槽位与可替换文字槽位（自动识别明文/加密草稿）。"""
    return _ok(
        templates.analyze_reference_draft(
            draft_name_or_path=draft_name_or_path,
            drafts_dir=drafts_dir,
        )
    )


@mcp.tool()
@input_errors
def batch_from_template(
    template_draft: str,
    items: list[dict[str, Any]],
    drafts_dir: str | None = None,
    allow_replace: bool = False,
) -> str:
    """基于明文参考草稿批量复制并替换素材/文案，一键生成多条独立剪映草稿（适合爆款复刻与矩阵换料）。"""
    if allow_replace: raise ValueError("批量任务禁止替换既有草稿")
    return _ok(
        templates.batch_from_template(
            template_draft=template_draft,
            items=items,
            drafts_dir=drafts_dir,
            allow_replace=allow_replace,
        )
    )


@mcp.tool()
@input_errors
def inspect_draft_compatibility(
    draft_name_or_path: str | None = None,
    drafts_dir: str | None = None,
) -> str:
    """检查 pyJianYingDraft 版本、草稿箱明文/加密分布，以及指定草稿的 schema 兼容性。"""
    return _ok(
        templates.inspect_draft_compatibility(
            draft_name_or_path=draft_name_or_path,
            drafts_dir=drafts_dir,
        )
    )


@mcp.tool()
@input_errors
def analyze_talking_head(
    file_path: str,
    srt_path: str | None = None,
    silence_noise_db: float = -35.0,
    min_silence_sec: float = 0.6,
    pad_sec: float = 0.12,
    detect_duplicate_takes: bool = True,
    similarity_threshold: float = 0.62,
) -> str:
    """口播本地零积分分析：检测长停顿气口与（配合 SRT 时）口误/重复 NG 片段，返回精剪保留与删减方案。"""
    return _ok(
        smartcut.analyze_talking_head(
            file_path=file_path,
            srt_path=srt_path,
            silence_noise_db=silence_noise_db,
            min_silence_sec=min_silence_sec,
            pad_sec=pad_sec,
            detect_duplicate_takes=detect_duplicate_takes,
            similarity_threshold=similarity_threshold,
        )
    )


@mcp.tool()
@input_errors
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
) -> str:
    """将口播精剪方案一键写入工程时间线（无缝拼接保留片段，可选同步写入重定时后的干净字幕）。"""
    return _ok(
        smartcut.apply_talking_head_cut(
            project_id=project_id,
            file_path=file_path,
            srt_path=srt_path,
            track_name=track_name,
            role=role,
            start_sec=start_sec,
            silence_noise_db=silence_noise_db,
            min_silence_sec=min_silence_sec,
            pad_sec=pad_sec,
            detect_duplicate_takes=detect_duplicate_takes,
            similarity_threshold=similarity_threshold,
            import_cleaned_subtitles=import_cleaned_subtitles,
            subtitle_track_name=subtitle_track_name,
            subtitle_preset=subtitle_preset,
            dry_run=dry_run,
        )
    )


@mcp.tool()
@input_errors
def list_text_presets() -> str:
    """列出内置的爆款文字/字幕排版预设、动效预设及支持的缓动曲线名称。"""
    return _ok(presets.list_text_presets())


@mcp.tool()
@input_errors
def add_eased_keyframes(
    project_id: str,
    node_id: str,
    property_name: str | None = None,
    start_time_sec: float | None = None,
    end_time_sec: float | None = None,
    start_value: float | None = None,
    end_value: float | None = None,
    easing: str | None = None,
    steps: int = 12,
    motion_preset: str | None = None,
    replace_property: bool = True,
) -> str:
    """为视频或文字节点写入数学缓动关键帧（支持 punch_in/slow_zoom_in/pop_in 等动效预设或自定义属性与曲线）。"""
    return _ok(
        presets.add_eased_keyframes(
            project_id=project_id,
            node_id=node_id,
            property_name=property_name,
            start_time_sec=start_time_sec,
            end_time_sec=end_time_sec,
            start_value=start_value,
            end_value=end_value,
            easing=easing,
            steps=steps,
            motion_preset=motion_preset,
            replace_property=replace_property,
        )
    )


LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


@mcp.tool()
@input_errors
def remember_local_resource(category:str, resource_id:str, name:str) -> str:
    """仅在客户端已核对名称、分类和缓存编号后添加本机标注，不授予编译或使用权限。"""
    if not _LOCAL_UI:raise ValueError("仅限本机 stdio 或单次命令")
    return _ok(client_assets.remember(category,resource_id,name))


@mcp.tool()
@input_errors
def discover_visible_resource_panel(category: str) -> str:
    """只读识别前台剪映当前可见的动效面板文字，不需预知资源ID。需先打开对应面板并浏览或搜索；OCR可能误读，不是全库，也不证明分类、授权、下载或效果。候选需另行匹配和验证。"""
    if not _LOCAL_UI: raise ValueError("仅限本机 stdio 或单次命令")
    return _ok(panel.discover_visible(category))

@mcp.tool()
@input_errors
def inspect_probe_panel(probe_draft_name:str) -> str:
    """只读识别前台隔离试样中当前可见的动画名称。返回的可见文字不等于已下载或可写入。"""
    if not _LOCAL_UI:raise ValueError("仅限本机 stdio 或单次命令")
    return _ok(panel.inspect(probe_draft_name))


@mcp.tool()
@input_errors
def download_probe_resource(probe_draft_name:str, execute:bool=False, wait_seconds:float=8) -> str:
    """仅在自动编号试样的目标面板已打开时使用。默认仅识别，execute=true 双重检查后尝试一次下载。绝不触碰正式草稿和确认付费。"""
    if not _LOCAL_UI:
        raise ValueError("HTTP/SSE 接口禁止控制桌面，限本机 stdio 或单次命令")
    return _ok(panel.try_download(probe_draft_name,execute,wait_seconds))


@mcp.tool()
@input_errors
def export_timeline_xml(project_id: str, time_unit: str = "sec") -> str:
    """导出托管工程的精简 Canonical XML 时间线快照（<draft><main>...</main><multi>...</multi></draft>），直接交给你的 Agent 读懂全轨结构。"""
    return _ok(timeline_ops.export_timeline_xml(project_id=project_id, time_unit=time_unit))


@mcp.tool()
@input_errors
def ripple_edit_timeline(
    project_id: str,
    expected_revision: str,
    request_id: str,
    operation: str,
    start_sec: float | None = None,
    end_sec: float | None = None,
    at_sec: float | None = None,
    duration_sec: float | None = None,
    node_id: str | None = None,
    split_at_sec: float | None = None,
    patch: dict[str, Any] | None = None,
    track_types: list[str] | None = None,
    track_names: list[str] | None = None,
    role: str | None = None,
    split_straddling: bool = True,
    dry_run: bool = True,
) -> str:
    """确定性波纹/批量时间线操作（operation=ripple_delete|insert_gap|split_clip|batch_patch），带 expected_revision 并发锁与 request_id 幂等，默认 dry_run=true 预检。"""
    return _ok(
        timeline_ops.ripple_edit_timeline(
            project_id=project_id,
            expected_revision=expected_revision,
            request_id=request_id,
            operation=operation,
            start_sec=start_sec,
            end_sec=end_sec,
            at_sec=at_sec,
            duration_sec=duration_sec,
            node_id=node_id,
            split_at_sec=split_at_sec,
            patch=patch,
            track_types=track_types,
            track_names=track_names,
            role=role,
            split_straddling=split_straddling,
            dry_run=dry_run,
        )
    )


@mcp.tool()
@input_errors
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
) -> list[types.TextContent | types.ImageContent]:
    """将多个候选素材封面拼合成单张 #242830 深灰底编号宫格图（多帧动图自动取清晰中段帧，防白字隐身与第 0 帧空白陷阱），1 次看图完成横向选型。"""
    meta, img_bytes, mime = catalog.preview_resources_grid(
        category=category,
        keyword=keyword,
        resource_ids=resource_ids,
        limit=limit,
        columns=columns,
        allow_remote=allow_remote,
        cached_only=cached_only,
        vip_only=vip_only,
        refresh=refresh,
        timeout_sec=timeout_sec,
    )
    out: list[types.TextContent | types.ImageContent] = [types.TextContent(type="text", text=_ok(meta))]
    if img_bytes and mime:
        out.append(types.ImageContent(type="image", data=base64.b64encode(img_bytes).decode("ascii"), mime_type=mime))
    return out


@mcp.tool()
@input_errors
def preview_timeline_visual(
    project_id: str | None = None,
    draft_name_or_path: str | None = None,
    timestamps_sec: list[float] | None = None,
    count: int = 6,
    columns: int = 3,
    rows: int = 2,
    short_side: int = 480,
    renderer: str = "auto",
    compare_without: str | None = None,
    sync_before_render: bool = False,
) -> list[types.TextContent | types.ImageContent]:
    """直接返回单张时间线宫格预览图供你的 Agent 视觉审片：剪映 12 下自动走离线原生 VE 引擎真实渲染花字/特效/滤镜/转场（支持 compare_without A/B 对比），无剪映 12 自动退回 FFmpeg + Pillow 宫格。"""
    from pathlib import Path

    if not project_id and not draft_name_or_path:
        raise ValueError("请提供 project_id 或 draft_name_or_path")

    meta: dict[str, Any]
    grid_file: Path | None = None

    if draft_name_or_path:
        meta = native_bridge.render_lyra_preview(
            draft_name_or_path=draft_name_or_path,
            timestamps_sec=timestamps_sec,
            count=count,
            layout="grid",
            columns=columns,
            rows=rows,
            short_side=short_side,
            compare_without=compare_without,
        )
        if meta.get("grid_image_path"):
            grid_file = Path(meta["grid_image_path"])
    else:
        assert project_id is not None
        if sync_before_render:
            engine.sync_to_jianying(project_id, allow_replace=False)
        if compare_without:
            proj = engine.load_project(project_id)
            synced = proj.get("last_synced_draft")
            if not synced or not Path(synced).is_dir():
                synced = engine.sync_to_jianying(project_id, allow_replace=False)["draft_path"]
            info = engine._check_preview_revision(proj,synced)
            meta = native_bridge.render_lyra_preview(
                draft_name_or_path=str(synced),
                timestamps_sec=timestamps_sec,
                count=count,
                layout="grid",
                columns=columns,
                rows=max(2, rows if rows % 2 == 0 else rows + 1),
                short_side=short_side,
                compare_without=compare_without,
            )
            engine._verify_preview_revision(proj,synced,info)
            meta["revision"] = info["project_revision"]
            if meta.get("grid_image_path"):
                grid_file = Path(meta["grid_image_path"])
        else:
            meta = engine.preview_frames(
                project_id=project_id,
                timestamps_sec=timestamps_sec,
                count=count,
                make_grid=True,
                renderer=renderer,
            )
            if meta.get("grid_image_path"):
                grid_file = Path(meta["grid_image_path"])

    out: list[types.TextContent | types.ImageContent] = [types.TextContent(type="text", text=_ok(meta))]
    if grid_file and grid_file.is_file():
        raw = grid_file.read_bytes()
        mime = "image/png" if grid_file.suffix.lower() == ".png" else "image/jpeg"
        out.append(types.ImageContent(type="image", data=base64.b64encode(raw).decode("ascii"), mime_type=mime))
    return out


@mcp.tool()
@input_errors
def read_native_draft(
    draft_name_or_path: str,
    drafts_dir: str | None = None,
    include_xml: bool = True,
    scope: str = "summary",
) -> str:
    """离线读取剪映草稿（剪映 12 环境下可直接解密回读加密草稿与人工微调后的草稿为精简 XML + 摘要，旧版自动退回明文解析；零积分、不调剪映内置 Agent）。"""
    return _ok(
        native_bridge.read_native_draft(
            draft_name_or_path=draft_name_or_path,
            drafts_dir=drafts_dir,
            include_xml=include_xml,
            scope=scope,
        )
    )


@mcp.tool()
@input_errors
def add_selected_sticker(project_id:str,resource_id:str,start_sec:float,duration_sec:float,expected_revision:str,commit:bool=False,review_token:str|None=None,visual_approved:bool=False)->str:
    """提交须传 review_online_probe 的 review_token，且看图认可后传 visual_approved=true。已按需获取的贴纸→独立可编辑轨。预览后用同版本 commit=true。只证明写入托管节点，仍需同步后 compare_without=sticker 原生验收。"""
    import uuid,math
    p=engine.load_project(project_id)
    if engine.revision(p)!=expected_revision:raise ValueError("版本变化，重新读取")
    if not online.selected("sticker",resource_id):raise ValueError("缺少已验证单项包，先调用 download_official_material")
    if not math.isfinite(start_sec+duration_sec) or start_sec<0 or duration_sec<=0 or start_sec+duration_sec>max((n["start_sec"]+n["duration_sec"] for n in p["nodes"] if n["track_type"]=="video"),default=0):
        raise ValueError("贴纸须在画面区间内")
    r=online.acquire("sticker",resource_id,check_only=True)
    if r.get("status")!="local_package_only":return _ok(r)
    taken={x["track_name"] for x in p["nodes"] if x["track_type"]=="sticker"}
    track=next("装饰"+str(i) for i in range(1,len(taken)+2) if "装饰"+str(i) not in taken)
    n=dict(node_id="stk_"+uuid.uuid4().hex[:10],track_name=track,track_type="sticker",selected_online=True,resource_id=resource_id,label=r["name"],start_sec=start_sec,duration_sec=duration_sec)
    if commit:
        dynamic.approve(n,"sticker",resource_id,review_token,visual_approved)
        p["nodes"].append(n)
        engine.save_project(p,expected_revision=expected_revision)
    return _ok(dict(node=n,committed=commit,revision=engine.revision(p),client_verified=False))

@mcp.tool()
@input_errors
def probe_online_resource(asset_type:str,resource_id:str,slot:str|None=None)->str:
    """选定一项后才调用。自动复核当前权益、正常取得单个资源包，创建独立试样。多角色动效传 slots 之一；无已知子类时按意图传 slot_options 中一项供验证。用 review_online_probe 看原生对照。不会修改旧稿。"""
    return _ok(dynamic.probe(asset_type,resource_id,slot))

@mcp.tool()
@input_errors
def review_online_probe(probe_draft_name:str)->list[types.TextContent|types.ImageContent]:
    """仅回看本版登记且未被改动的隔离试样。旧试样须重新 probe_online_resource。核验资源编号，返回实际剪映原生 A/B 四组对照图和差异线索。必须视觉判断。"""
    meta,raw=dynamic.review(probe_draft_name)
    return [types.TextContent(type="text",text=_ok(meta)),types.ImageContent(type="image",data=base64.b64encode(raw).decode(),mime_type="image/png" if raw.startswith(b"\x89PNG") else "image/jpeg")]

@mcp.tool()
@input_errors
def apply_online_resource(project_id:str,node_id:str,expected_revision:str,asset_type:str,resource_id:str,
                          slot:str|None=None,duration_sec:float|None=None,intensity:float=80,replace:bool=False,commit:bool=False,review_token:str|None=None,visual_approved:bool=False)->str:
    """提交须传 review_online_probe 的 review_token，且看图认可后传 visual_approved=true。将已选且试样目视通过的在线资源按 ID 应用到具体片段。先预演，后同版本 commit=true。已有同槽默认拒绝替换。贴纸使用 add_selected_sticker。提交后另存并用 preview_timeline_visual 原生复验。"""
    return _ok(dynamic.apply(project_id,node_id,expected_revision,asset_type,resource_id,slot,duration_sec,intensity,replace,commit,review_token,visual_approved))

@mcp.tool()
@input_errors
def explore_online_resources(asset_type:str,keyword:str,limit:int=4,vip_only:bool=False,preview:bool=True)->list[types.TextContent|types.ImageContent]:
    """只传简短风格词，不传文件名、路径、链接或私人信息。选材第一步。在线按意图搜索未下载素材，返回 ID、静图或五帧、权限和 slots。binding 仅是旧库辅助项，空值仍可用 probe_online_resource。asset_type: font/anim_text/anim_video/effect/filter/sticker。1–6项；只取预览不下包。首批均不可用时最多再查两个子词，核对 matched_term 与 excluded_reasons，不能把放宽检索当精确命中。"""
    meta,png=online.discover(asset_type,keyword,limit,vip_only,preview)
    out=[types.TextContent(type="text",text=_ok(meta))]
    if png:out.append(types.ImageContent(type="image",data=base64.b64encode(png).decode("ascii"),mime_type="image/png"))
    return out

@mcp.tool()
@input_errors
def download_official_material(
    action: str = "search",
    asset_type: str = "sticker",
    keyword: str = "",
    resource_id: str | None = None,
    limit: int = 8,
    sub_type: str | None = None,
    category: str | None = None,
    resource_dir: str | None = None,
    resource_platform: str | None = None,
) -> str:
    """仅限视觉素材。选材用 explore_online_resources。选定后 download 按类型与 ID 复核权限并仅下载一项到独立目录。会员授权不明停止，成功也不等于已应用。"""
    if resource_dir or resource_platform or sub_type or category:
        raise ValueError("本版仅使用剪映默认来源和独立目录，不能指定来源或未经验证的子类")
    if action=="search":return _ok(online.discover(asset_type,keyword,limit,False,False)[0])
    if action=="download":return _ok(online.acquire(asset_type,resource_id))
    raise ValueError("action 仅支持 search 或 download")


@mcp.tool()
@input_errors
def export_native_video(
    project_id: str | None = None,
    draft_path: str | None = None,
    request_id: str | None = None,
    title: str | None = None,
    directory: str | None = None,
    resolution: str = "1080P",
    format: str = "MP4",
    frame_rate: float | None = None,
    outputs: list[str] | None = None,
    mode: str = "auto",
    wait_timeout_sec: float = 180.0,
    auto_sync: bool = True,
    auto_launch: bool = False,
    on_existing: str = "unique",
) -> str:
    """零积分直调剪映 12 原生导出引擎（含完整花字/滤镜/特效/蒙版/转场），带跨进程持久化 request_id 幂等、on_existing(unique|error|return_existing)、未知状态先查目录与任务防重提、`ftyp` 校验。"""
    return _ok(
        qa28.validate_native(native_bridge.export_native_video(
            project_id=project_id,
            draft_path=draft_path,
            request_id=request_id,
            title=title,
            directory=directory,
            resolution=resolution,
            fmt=format,
            frame_rate=frame_rate,
            outputs=outputs,
            mode=mode,
            wait_timeout_sec=wait_timeout_sec,
            auto_sync=auto_sync,
            auto_launch=auto_launch,
            on_existing=on_existing,
        ),outputs)
    )

from . import qa28

@mcp.tool()
@input_errors
def production_preflight(project_id:str, wait_seconds:float=0, refresh:bool=False)->str:
    """交付前扫描。等待已启动的剪映就绪，检查本地媒体、效果替代候选、文字安全区与重叠。无桥接不自动改用代理导出。"""
    p=engine.load_project(project_id)
    if not 0<=wait_seconds<=45: raise ValueError('等待须为 0–45 秒')
    b=native_bridge._wait_for_bridge(wait_seconds) if wait_seconds else native_bridge.discover_http_bridge()
    pf=resources.preflight_project_resources(project_id,refresh=refresh,max_alternatives=10)
    missing=[n['node_id'] for n in p['nodes'] if n.get('file_path') and not qa28.Path(n['file_path']).is_file()]
    return _ok(dict(revision=engine.revision(p),bridge_available=bool(b.get('available')),reason=b.get('reason'),
                    missing_media=missing,layout_estimates=qa28.layout(p),missing_resources=pf['missing_or_unready'],
                    compilable=pf['ready_for_draft_compile'],next_step='检查后使用 export_native_video' if b.get('available') else '在剪映中打开草稿，再等待连接；仍不可用则在客户端导出后执行 inspect_delivery。'))

@mcp.tool()
@input_errors
def repair_project(project_id:str, expected_revision:str, actions:list[dict[str,Any]], commit:bool=False)->str:
    """默认预览。每项提供 node_id 与 op。safe_text 收回越界静态文字；replace 指定 field、resource_id 选预检候选；frame 传 points=[{t,zoom,x,y},...]，秒数覆盖首尾、焦点从左上按 0–1，替换原缩放位移帧，适合已铺满画布的素材，不改源文件。提交后另行同步。"""
    return _ok(qa28.change(project_id,expected_revision,actions,commit))

@mcp.tool()
@input_errors
def restore_revision(project_id:str,expected_revision:str,undo:str,commit:bool=False)->str:
    """按 repair_project/restore_revision 返回的 undo 恢复托管时间线。默认预览，不覆盖剪映草稿。"""
    return _ok(qa28.change(project_id,expected_revision,[],commit,undo))

@mcp.tool()
@input_errors
def inspect_delivery(
    project_id: str,
    file_path: str,
    resolution: str = 'original',
    fps: int | float | str | None = None,
    require_audio: bool | None = None,
    freeze_seconds: float = 1.5,
    black_seconds: float = .2,
    av_tolerance: float = .12,
    black_frames: int = 1,
    detect_short_black: bool = True,
) -> str:
    """成片全量解码与异常核验。参数有效范围：black_seconds∈[0.001, 30]（24fps单帧约0.0417s）、black_frames∈[1, 720]、freeze_seconds∈[0.04, 120]、av_tolerance∈[0.005, 2]。默认开启逐帧短黑闪检测并区分单帧黑闪、正常淡入淡出黑场与暗景。"""
    spec = json.loads(verify_export(project_id, file_path, resolution, fps, require_audio, False))
    p = engine.load_project(project_id)
    if spec['revision'] != engine.revision(p):
        raise ValueError('工程已变化')
    result = qa28.inspect_output(
        p, file_path, freeze_seconds, black_seconds, av_tolerance,
        black_frames=black_frames, detect_short_black=detect_short_black,
    )
    return _ok(dict(spec=spec, scan=result, technical_pass=spec['passed'] and not result['alert_count'], visual_review_required=True))


# ---------------------------------------------------------------------------
# V3.2 新增 28 个导演级工具（完全兼容原 51 个 V2.8.0 工具）
# ---------------------------------------------------------------------------


@mcp.tool()
@input_errors
def convert_timecode(
    fps: int | float | str | None = None,
    project_id: str | None = None,
    file_path: str | None = None,
    timeline_frame: int | None = None,
    source_frame: int | None = None,
    sec: float | None = None,
    speed: float = 1.0,
) -> str:
    """源帧、时间线帧、秒数、微秒与 SMPTE 时间码明确互转；CFR 用有理数时基（支持 24/25/30/30000/1001），VFR 按实测数据包 PTS 定位。"""
    return _ok(timecode.convert_timecode(fps=fps, project_id=project_id, file_path=file_path, timeline_frame=timeline_frame, source_frame=source_frame, sec=sec, speed=speed))


@mcp.tool()
@input_errors
def nudge_clip_frames(
    project_id: str,
    node_id: str,
    delta_start_frames: int = 0,
    delta_source_start_frames: int = 0,
    delta_duration_frames: int = 0,
    unlock_override: bool = False,
) -> str:
    """按帧精确微调片段时间线起帧、源起帧或帧长（如 ±1/±3/±5 帧），校验素材首尾边界；锁定帧(locked_frames=True)拒绝静默改动。"""
    return _ok(engine.nudge_clip_frames(project_id, node_id, delta_start_frames, delta_source_start_frames, delta_duration_frames, unlock_override))


@mcp.tool()
@input_errors
def preview_draft_sync(project_id: str, draft_path: str | None = None) -> str:
    """三方同步差异预览：对比上次同步基线、用户在剪映中的当前草稿与 Agent 最新变更，标明独立可合并项、字段冲突、加密单向限制及受保护的未知轨道/字段。"""
    return _ok(sync_guard.preview_draft_sync(project_id, draft_path=draft_path))


@mcp.tool()
@input_errors
def commit_draft_sync(
    project_id: str,
    expected_revision: str,
    expected_draft_hash: str,
    strategy: str = "merge",
    draft_path: str | None = None,
    branch_suffix: str | None = None,
    commit: bool = False,
    expected_source_digest: str | None = None,
) -> str:
    """按版本号与草稿哈希锁提交同步（strategy=merge|native_pull|native_text|confirm_sources|new_branch；native_pull 只回填托管参数，不写原稿；旧素材经用户核对后 confirm_sources 传 expected_source_digest=预览的source_digest，不可自动确认，默认预览 commit=False）。加密草稿仅预览允许时显式用 native_text：关闭目标草稿后纯后台提交，修改一条唯一的普通字幕并验证。共享文字先拆分引用。手改时间无法精确回读、已锁帧或映射不明确则停止。明文分支保留原时间线，外部文件不复制。加密草稿不允许重建分支。"""
    return _ok(sync_guard.commit_draft_sync(project_id, expected_revision, expected_draft_hash, strategy=strategy, draft_path=draft_path, branch_suffix=branch_suffix, commit=commit, expected_source_digest=expected_source_digest))


@mcp.tool()
@input_errors
def restore_draft_sync(project_id: str, undo_sync_id: str, commit: bool = False) -> str:
    """按 commit_draft_sync 返回的 undo_sync_id 恢复草稿与托管工程至合并前状态（默认预览）。"""
    return _ok(sync_guard.restore_draft_sync(project_id, undo_sync_id, commit=commit))


@mcp.tool()
@input_errors
def preview_timeline_clip(
    project_id: str,
    start_sec: float | None = None,
    end_sec: float | None = None,
    cut_at_sec: float | None = None,
    window_sec: float = 2.0,
    playback_speed: float = 1.0,
    include_audio: bool = True,
    resolution: str = "720P",
    compare_video_path: str | None = None,
    compare_undo_id: str | None = None,
    output_dir: str | None = None,
) -> str:
    """生成指定区间或切点前后 1–3 秒动态预览视频（保留声音、支持 0.1x–4.0x 慢看/快看及修改前后并排对照），显式声明渲染方式、缺失效果与预览局限。"""
    return _ok(preview_export.preview_timeline_clip(
        project_id=project_id, start_sec=start_sec, end_sec=end_sec, cut_at_sec=cut_at_sec,
        window_sec=window_sec, playback_speed=playback_speed, include_audio=include_audio,
        resolution=resolution, compare_video_path=compare_video_path, compare_undo_id=compare_undo_id,
        output_dir=output_dir,
    ))


@mcp.tool()
@input_errors
def query_native_export_status(
    request_id: str | None = None,
    directory: str | None = None,
    title: str | None = None,
) -> str:
    """查询原生导出持久化台账、剪映活跃导出任务与目标目录已有文件；状态未知时先查不重复提交。"""
    return _ok(native_bridge.query_native_export_status(request_id=request_id, directory=directory, title=title))


@mcp.tool()
@input_errors
def scan_media_library(
    directory: str | None = None,
    file_paths: list[str] | None = None,
    recursive: bool = True,
    index_name: str = "default",
    incremental: bool = True,
    blur_threshold: float = 45.0,
    similarity_hamming_max: int = 10,
) -> str:
    """批量分析素材（支持增量扫描）：提取媒体参数、源时间码、内容 SHA-256、缩略图条、有效段、模糊候选、完全重复与相似镜头，每条建议可追溯至文件与帧段。"""
    return _ok(media_library.scan_media_library(
        directory=directory, file_paths=file_paths, recursive=recursive, index_name=index_name,
        incremental=incremental, blur_threshold=blur_threshold, similarity_hamming_max=similarity_hamming_max,
    ))


@mcp.tool()
@input_errors
def relink_project_media(
    project_id: str,
    search_dirs: list[str],
    expected_hashes: dict[str, str] | None = None,
    commit: bool = False,
) -> str:
    """失效路径安全重连（默认预览）：仅按内容 SHA-256 匹配，严格禁止凭文件名替换（同名不同内容显式拒绝）。"""
    return _ok(media_library.relink_project_media(project_id=project_id, search_dirs=search_dirs, expected_hashes=expected_hashes, commit=commit))


@mcp.tool()
@input_errors
def analyze_cut_continuity(
    project_id: str,
    cut_index: int | None = None,
    frames_each_side: int = 4,
    rendered_video_path: str | None = None,
    output_dir: str | None = None,
) -> str:
    """提取切点前后连续帧对照图，量化运动方向与亮度跳变并检测方向反转；视线/手位/道具语义交由视觉 Agent 确认，低置信度标 pending_confirmation，绝不自动翻转画面或杜撰动作。"""
    return _ok(continuity.analyze_cut_continuity(
        project_id=project_id, cut_index=cut_index, frames_each_side=frames_each_side,
        rendered_video_path=rendered_video_path, output_dir=output_dir,
    ))


@mcp.tool()
@input_errors
def get_motion_capabilities() -> str:
    """返回关键帧、缓动、多属性联动、定速/曲线变速、蒙版路径与锚点的逐项支持矩阵（明确标明可写/可回读/代理渲染/原生渲染/不支持）。"""
    return _ok(motion_speed.get_motion_capabilities())


@mcp.tool()
@input_errors
def apply_linked_keyframes(
    project_id: str,
    node_id: str,
    tracks_spec: list[dict[str, Any]],
    replace_existing: bool = True,
) -> str:
    """原子写入位置/缩放/旋转/透明度等多属性联动缓动关键帧，返回各属性首尾与曲线中点核验摘要。"""
    return _ok(motion_speed.apply_linked_keyframes(project_id=project_id, node_id=node_id, tracks_spec=tracks_spec, replace_existing=replace_existing))


@mcp.tool()
@input_errors
def set_node_speed_curve(
    project_id: str,
    node_id: str,
    points: list[dict[str, float]],
    curve_name: str = "custom_ramp",
    sync_linked_audio: bool = True,
) -> str:
    """设置视频/音频变速曲线（curve_speed），按精确数值积分更新目标时长与同步关联音轨，并检查跨切点重叠。"""
    return _ok(motion_speed.set_node_speed_curve(project_id=project_id, node_id=node_id, points=points, curve_name=curve_name, sync_linked_audio=sync_linked_audio))


@mcp.tool()
@input_errors
def format_chinese_subtitles(
    project_id: str,
    track_name: str | None = None,
    max_units_per_line: float | None = None,
    generate_word_timings: bool = False,
    highlight_keywords: list[dict[str, Any]] | None = None,
    commit: bool = False,
) -> str:
    """中文+英数混排智能断句（横竖屏自适应、防孤字、不劈英文数字），支持生成逐词时序与原生局部字色/字号样式（style_ranges，保留 100% 原生可编辑文字）。"""
    return _ok(subtitles_pro.format_chinese_subtitles(
        project_id=project_id, track_name=track_name, max_units_per_line=max_units_per_line,
        generate_word_timings=generate_word_timings, highlight_keywords=highlight_keywords, commit=commit,
    ))


@mcp.tool()
@input_errors
def inspect_subtitle_layout(
    project_id: str,
    reference_video_path: str | None = None,
    max_chars_per_sec: float = 6.5,
    min_duration_sec: float = 0.5,
) -> str:
    """核查字幕阅读时长、出界与互遮（显式标明静态坐标估算）；传入 reference_video_path 时实景采样背景像素对比度与明暗遮挡风险。"""
    return _ok(subtitles_pro.inspect_subtitle_layout(
        project_id=project_id, reference_video_path=reference_video_path,
        max_chars_per_sec=max_chars_per_sec, min_duration_sec=min_duration_sec,
    ))


@mcp.tool()
@input_errors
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
) -> str:
    """基于真实发声区间（silencedetect）给 BGM 打平滑闪避关键帧，同时检测并提示错标轨道（短旁白配长静音不再整段压死）。"""
    return _ok(audio_post.smart_duck_audio(
        project_id=project_id, bgm_node_id=bgm_node_id, voice_track_names=voice_track_names,
        normal_volume=normal_volume, duck_volume=duck_volume, attack_sec=attack_sec,
        release_sec=release_sec, silence_noise_db=silence_noise_db, min_silence_sec=min_silence_sec,
        include_audible_video_dialogue=include_audible_video_dialogue,
    ))


@mcp.tool()
@input_errors
def apply_jl_cut(
    project_id: str,
    audio_node_id: str,
    cut_type: str,
    lead_or_trail_sec: float,
    fade_sec: float = 0.08,
) -> str:
    """对音频节点施加 J-cut（声音提前进）或 L-cut（声音延后出），严格校验素材边界与自动淡入淡出，不动画面切点。"""
    return _ok(audio_post.apply_jl_cut(project_id=project_id, audio_node_id=audio_node_id, cut_type=cut_type, lead_or_trail_sec=lead_or_trail_sec, fade_sec=fade_sec))


@mcp.tool()
@input_errors
def inspect_audio_mix(
    project_id: str,
    rendered_file_path: str | None = None,
    target_lufs: float = -14.0,
    max_true_peak_dbtp: float = -1.0,
) -> str:
    """声音后期核查：对白/旁白/环境/音效/音乐分轨、错标轨道、尾字截断风险（末尾80ms能量骤断）、跨切点环境声连续性及 EBU R128 响度/真峰值。"""
    return _ok(audio_post.inspect_audio_mix(
        project_id=project_id, rendered_file_path=rendered_file_path,
        target_lufs=target_lufs, max_true_peak_dbtp=max_true_peak_dbtp,
    ))


@mcp.tool()
@input_errors
def analyze_shot_color(project_id: str, protect_contrast_threshold: float = 38.0) -> str:
    """逐镜头测量亮度、对比、饱和度、RGB 偏色与高光/暗部裁切，保护刻意色差（color_intent），不自动套统一风格。"""
    return _ok(color_grade.analyze_shot_color(project_id=project_id, protect_contrast_threshold=protect_contrast_threshold))


@mcp.tool()
@input_errors
def preview_color_match(
    project_id: str,
    target_node_id: str,
    reference_node_id: str,
    lut_path: str | None = None,
    temperature_shift: float = 0.0,
    output_dir: str | None = None,
    force_ignore_intent: bool = False,
) -> str:
    """按参考镜头生成调色匹配前后对比图与高光裁切变化报告（仅预览不自动套用），并标明 LUT/色温等高级参数实际生效范围。"""
    return _ok(color_grade.preview_color_match(
        project_id=project_id, target_node_id=target_node_id, reference_node_id=reference_node_id,
        lut_path=lut_path, temperature_shift=temperature_shift, output_dir=output_dir,
        force_ignore_intent=force_ignore_intent,
    ))


@mcp.tool()
@input_errors
def inspect_resource_status(
    category: str,
    resource_id: str | None = None,
    effect_id: str | None = None,
    name: str | None = None,
    allow_remote_preview: bool = False,
    refresh: bool = False,
) -> str:
    """五态分离核查字体/花字/转场/滤镜/特效状态：目录存在、缓存完整、客户端可用估算、账号授权与已渲染；可解释空缓存/失效/离线状态，未经确认不付费不替换。"""
    return _ok(resources.inspect_resource_status(
        category=category, resource_id=resource_id, effect_id=effect_id, name=name,
        allow_remote_preview=allow_remote_preview, refresh=refresh,
    ))


@mcp.tool()
@input_errors
def create_project_variant(
    project_id: str,
    variant_name: str,
    note: str = "",
    from_variant: str | None = None,
    overwrite: bool = False,
) -> str:
    """将托管时间线另存为独立版本，复用素材路径，不复制剪映独有字段。已同步工程新增节点不能原地合并时，仅在原明文草稿未变且身份可核实的情况下可另建版本。"""
    return _ok(variants.create_project_variant(project_id=project_id, variant_name=variant_name, note=note, from_variant=from_variant, overwrite=overwrite))


@mcp.tool()
@input_errors
def list_project_variants(project_id: str) -> str:
    """列出主工程的基线与全部 A/B/C 版本方案及当前 revision。"""
    return _ok(variants.list_project_variants(project_id=project_id))


@mcp.tool()
@input_errors
def compare_project_variants(
    project_id: str,
    variant_names: list[str] | None = None,
    include_baseline: bool = True,
) -> str:
    """按镜头与轨道逐项对比多个版本方案与基线的差异，核验共同素材引用。"""
    return _ok(variants.compare_project_variants(project_id=project_id, variant_names=variant_names, include_baseline=include_baseline))


@mcp.tool()
@input_errors
def select_project_variant(project_id: str, variant_name: str, commit: bool = False) -> str:
    """预览或选用指定版本方案为主工程（提交后可继续修改，随时可恢复原基线）。"""
    return _ok(variants.select_project_variant(project_id=project_id, variant_name=variant_name, commit=commit))


@mcp.tool()
@input_errors
def restore_variant_baseline(project_id: str, commit: bool = False) -> str:
    """预览或一键恢复主工程至多版本分叉前的原始基线。"""
    return _ok(variants.restore_variant_baseline(project_id=project_id, commit=commit))


@mcp.tool()
@input_errors
def audit_project_issues(
    project_id: str,
    rendered_file_path: str | None = None,
    black_seconds: float = 0.04,
    black_frames: int = 1,
    freeze_seconds: float = 1.5,
    av_tolerance: float = 0.12,
    include_aesthetic_prompts: bool = True,
) -> str:
    """统一审片问题清单：逐条给出时间码、轨道、节点、证据、严重度与建议；覆盖缺素材/单帧黑闪/静帧/字幕出界/尾字截断/资源未就绪，审美分歧标 director_judgment 交导演判断。"""
    return _ok(review_repair.audit_project_issues(
        project_id=project_id, rendered_file_path=rendered_file_path, black_seconds=black_seconds,
        black_frames=black_frames, freeze_seconds=freeze_seconds, av_tolerance=av_tolerance,
        include_aesthetic_prompts=include_aesthetic_prompts,
    ))


@mcp.tool()
@input_errors
def surgical_repair_project(
    project_id: str,
    expected_revision: str,
    actions: list[dict[str, Any]],
    commit: bool = False,
    recheck: bool = True,
    rendered_file_path: str | None = None,
) -> str:
    """局部外科返修：支持预演(commit=False)、提交(commit=True)、回滚(restore_revision)与自动复检，并硬核验未涉及片段零意外位移。"""
    return _ok(review_repair.surgical_repair_project(
        project_id=project_id, expected_revision=expected_revision, actions=actions,
        commit=commit, recheck=recheck, rendered_file_path=rendered_file_path,
    ))

@mcp.tool()
@input_errors
def effect_evidence(project_id:str,file_path:str,node_id:str,reference_file:str|None=None)->list[types.ImageContent|types.TextContent]:
    """对成片在节点入场、中段、出场和切点附近抽帧。首行成片，可选第二行同时间轴无效果对照，返回各帧像素差，需视觉确认效果，不自动判定特效生效。"""
    image,meta=qa28.evidence(engine.load_project(project_id),file_path,node_id,reference_file)
    return [types.TextContent(type='text',text=_ok(meta)),types.ImageContent(type='image',mimeType='image/jpeg',data=base64.b64encode(image).decode())]


def parse_cli_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=f"local-jianying-mcp V{__version__}")
    parser.add_argument(
        "--transport",
        choices=("stdio", "sse", "streamable-http"),
        default=os.environ.get("LOCAL_JIANYING_TRANSPORT", "stdio"),
        help="MCP 传输方式（默认 stdio，可选 sse / streamable-http）",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("LOCAL_JIANYING_HOST", "127.0.0.1"),
        help="HTTP/SSE 监听地址（默认仅允许本机回环 127.0.0.1 / localhost / ::1）",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("LOCAL_JIANYING_PORT", "8765")),
        help="HTTP/SSE 监听端口（默认 8765）",
    )
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        default=os.environ.get("LOCAL_JIANYING_ALLOW_REMOTE", "").strip().lower() in ("1", "true", "yes"),
        help="显式允许非回环地址监听无鉴权 HTTP/SSE（默认禁止，防止局域网未授权访问本地文件）",
    )
    parser.add_argument(
        "--list-tools",
        action="store_true",
        help="免挂载模式：输出全部工具名称与参数摘要 JSON 后退出",
    )
    parser.add_argument(
        "--call",
        metavar="TOOL_NAME",
        default=None,
        help="免挂载直调模式：直接执行单个 MCP 工具并输出 UTF-8 JSON（适合无法热重载 MCP 的 Agent 会话）",
    )
    parser.add_argument(
        "--args",
        metavar="JSON_STR",
        default=None,
        help="配合 --call 传入 JSON 参数字符串，如 '{\"project_id\":\"demo\"}'",
    )
    parser.add_argument(
        "--args-file",
        metavar="JSON_FILE",
        default=None,
        help="配合 --call 从 UTF-8 JSON 文件读取参数（推荐在 PowerShell 下传递复杂中文参数）",
    )
    parser.add_argument(
        "--save-image",
        metavar="IMAGE_PATH",
        default=None,
        help="配合 --call preview_resource 将返回的缩略图保存到指定本地路径",
    )
    args = parser.parse_args(argv)
    if args.args and args.args_file:
        raise ValueError("--args 与 --args-file 不能同时传入")
    if not 1 <= int(args.port) <= 65535:
        raise ValueError(f"端口号超出有效范围 (1-65535): {args.port}")
    if (
        not args.list_tools
        and not args.call
        and args.transport != "stdio"
        and str(args.host).strip().lower() not in LOOPBACK_HOSTS
        and not args.allow_remote
    ):
        raise ValueError(
            f"无鉴权 HTTP/SSE 默认仅允许绑定本机回环地址 {sorted(LOOPBACK_HOSTS)}，拒绝绑定 '{args.host}'；"
            "确需局域网监听请显式传 --allow-remote"
        )
    return args


def _run_cli_oneshot(args: argparse.Namespace) -> int:
    import anyio
    import sys as _sys
    from pathlib import Path
    for stream in (_sys.stdout, _sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    async def _dispatch() -> int:
        if args.list_tools:
            tools = await mcp.list_tools()
            payload = [
                {
                    "name": t.name,
                    "description": (t.description or "").splitlines()[0] if t.description else "",
                    "required": ((getattr(t, "input_schema", None) or getattr(t, "inputSchema", None) or {})).get("required", []),
                }
                for t in tools
            ]
            print(_ok({"version": __version__, "count": len(payload), "tools": payload}))
            return 0

        raw_args: dict[str, Any] = {}
        if args.args_file:
            raw_args = json.loads(Path(args.args_file).read_text(encoding="utf-8-sig"))
        elif args.args:
            raw_args = json.loads(args.args)
        if not isinstance(raw_args, dict):
            raise ValueError("工具参数必须是 JSON 对象 (dict)")

        res = await mcp.call_tool(args.call, raw_args)
        is_err = bool(getattr(res, "is_error", False) or getattr(res, "isError", False))
        contents = getattr(res, "content", []) or []
        texts: list[str] = []
        saved_img: str | None = None
        for block in contents:
            btype = getattr(block, "type", None)
            if btype == "text":
                texts.append(getattr(block, "text", ""))
            elif btype == "image":
                img_b64 = getattr(block, "data", "")
                mime = getattr(block, "mime_type", None) or getattr(block, "mimeType", "image/png")
                if args.save_image and img_b64:
                    out_p = Path(args.save_image)
                    out_p.parent.mkdir(parents=True, exist_ok=True)
                    out_p.write_bytes(base64.b64decode(img_b64))
                    saved_img = str(out_p.resolve())
                else:
                    texts.append(_ok({"image_returned": True, "mime_type": mime, "base64_len": len(img_b64)}))

        if saved_img:
            texts.append(_ok({"saved_image": saved_img}))
        print("\n".join(texts))
        return 1 if is_err else 0

    return anyio.run(_dispatch)


_LOCAL_UI=False

def main(argv: list[str] | None = None):
    global _LOCAL_UI
    args = parse_cli_args(argv)
    _LOCAL_UI=args.transport=="stdio" or bool(args.call)
    if args.list_tools or args.call:
        raise SystemExit(_run_cli_oneshot(args))
    if args.transport == "stdio":
        mcp.run(transport="stdio")
    else:
        mcp.run(transport=args.transport, host=args.host, port=args.port)



