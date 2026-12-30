"""V2.6.0 专项回归测试：参考草稿拆解与批量换料、口播去气口/去重拍精剪、调色/缓动关键帧/花字预设、代码优化与 HTTP/SSE 参数解析。"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import engine
import server
from local_jianying_mcp import presets, smartcut, templates


def _make_clip(ffmpeg: str, out: Path, color: str, dur: float = 3.0) -> None:
    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s=720x1280:r=30:d={dur}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:duration={dur}",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(out),
        ],
        check=True,
        capture_output=True,
    )


def _make_talking_head_clip(ffmpeg: str, out: Path) -> None:
    # 构造 7 秒口播测试片：0-1.5s 有声、1.5-3.0s 静音、3.0-5.0s 有声、5.0-6.2s 静音、6.2-7.0s 有声
    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=0x263238:s=720x1280:r=30:d=7.0",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=420:duration=1.5:sample_rate=44100",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=44100:cl=mono:d=1.5",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=420:duration=2.0:sample_rate=44100",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=44100:cl=mono:d=1.2",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=420:duration=0.8:sample_rate=44100",
            "-filter_complex",
            "[1:a][2:a][3:a][4:a][5:a]concat=n=5:v=0:a=1[aout]",
            "-map",
            "0:v",
            "-map",
            "[aout]",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(out),
        ],
        check=True,
        capture_output=True,
    )


def main() -> None:
    ffmpeg = engine.get_ffmpeg_path()
    assert ffmpeg, "未找到 ffmpeg"

    tmp_dir = Path(tempfile.mkdtemp(prefix="local_jy_v25_test_"))
    drafts_dir = tmp_dir / "drafts"
    drafts_dir.mkdir(parents=True, exist_ok=True)
    proj_tpl = "_v25_tpl_" + tmp_dir.name
    proj_cut = "_v25_cut_" + tmp_dir.name

    try:
        clip_a = tmp_dir / "clip_a.mp4"
        clip_b = tmp_dir / "clip_b.mp4"
        clip_short = tmp_dir / "clip_short.mp4"
        bgm_a = tmp_dir / "bgm_a.wav"
        bgm_b = tmp_dir / "bgm_b.wav"
        clip_talk = tmp_dir / "talking_head.mp4"
        _make_clip(ffmpeg, clip_a, "0x1E88E5", 3.0)
        _make_clip(ffmpeg, clip_b, "0xE53935", 3.0)
        _make_clip(ffmpeg, clip_short, "0x43A047", 1.2)
        subprocess.run([ffmpeg, "-y", "-f", "lavfi", "-i", "sine=frequency=330:duration=3.0", str(bgm_a)], check=True, capture_output=True)
        subprocess.run([ffmpeg, "-y", "-f", "lavfi", "-i", "sine=frequency=520:duration=3.0", str(bgm_b)], check=True, capture_output=True)
        _make_talking_head_clip(ffmpeg, clip_talk)

        # 1. 代码优化校验：inspect_media 缓存 + 非法时间参数早期拦截
        m1 = engine.inspect_media(str(clip_a))
        m2 = engine.inspect_media(str(clip_a))
        assert m1 == m2 and m1["orientation"] == "portrait"
        try:
            engine.create_project(proj_tpl, width=1080, height=1920, fps=30, overwrite=True, auto_sync_jianying=False)
            bad = False
            try:
                engine.add_video_clip(proj_tpl, str(clip_a), start_sec=-1.0)
            except ValueError:
                bad = True
            assert bad, "负数 start_sec 应被拦截"
        finally:
            pass

        # 2. 调色参数 + 缓动关键帧 + 爆款文字预设 + 未知关键帧属性告警
        preset_info = presets.list_text_presets()
        assert "viral_hook_hero" in preset_info["text_presets"]
        assert "punch_in" in preset_info["motion_presets"]

        vnode = engine.add_video_clip(
            proj_tpl,
            str(clip_a),
            duration_sec=3.0,
            color_adjust={"brightness": 15, "contrast": 0.12, "saturation": 0.2},
            keyframes=[
                {"property": "unknown_prop_xyz", "time_offset_sec": 0.5, "value": 1.0},
                {"property": "scale_x", "time_offset_sec": 0.0, "value": 1.0},
            ],
        )
        assert vnode["color_adjust"] == {"brightness": 0.15, "contrast": 0.12, "saturation": 0.2}
        engine.add_audio_clip(proj_tpl, str(bgm_a), start_sec=0.0, duration_sec=3.0, role="bgm")

        # Explicit easing="ease_out_quad" must override motion_preset default, and replace_property=True must clear conflicting scale_x!
        ekf = presets.add_eased_keyframes(proj_tpl, vnode["node_id"], motion_preset="punch_in", easing="ease_out_quad", steps=8)
        assert ekf["easing"] == "ease_out_quad"
        assert ekf["generated_count"] == 9
        assert ekf["keyframes"][0]["value"] == 1.0 and ekf["keyframes"][-1]["value"] == 1.14

        tnode = engine.add_text_clip(
            proj_tpl,
            "旧标题文案",
            start_sec=0.2,
            duration_sec=2.4,
            preset="viral_hook_hero",
        )
        assert tnode["font_size"] == 12.0 and tnode["transform_y"] == 0.28 and tnode["bold"] is True

        # Explicit style arguments (even matching old defaults like #FFFFFF / bold=False / font_size=8.0) must override preset!
        t_override = engine.add_text_clip(
            proj_tpl,
            "自定义覆盖预设",
            start_sec=0.2,
            duration_sec=1.5,
            role="note",
            preset="pill_tag_accent",
            color_hex="#FFFFFF",
            bold=False,
            font_size=8.0,
        )
        assert t_override["color_hex"] == "#FFFFFF" and t_override["bold"] is False and t_override["font_size"] == 8.0
        assert t_override["background"]["color"] == "#FFD400"

        # update_node patching preset must actually update node style fields!
        t_patched = engine.update_node(proj_tpl, t_override["node_id"], {"preset": "douyin_caption_yellow_pop"})
        assert t_patched["color_hex"] == "#FFE600" and t_patched["font_size"] == 8.5 and t_patched["transform_y"] == -0.48

        # Text nodes must reject video-only brightness keyframes, and mixing uniform_scale + scale_x must be rejected
        for bad_call in (
            lambda: presets.add_eased_keyframes(proj_tpl, tnode["node_id"], property_name="brightness", start_value=0.0, end_value=0.5),
            lambda: engine.update_node(
                proj_tpl,
                vnode["node_id"],
                {"keyframes": [{"property": "uniform_scale", "time_offset_sec": 0.0, "value": 1.0}, {"property": "scale_x", "time_offset_sec": 0.5, "value": 1.1}]},
            ),
        ):
            caught = False
            try:
                bad_call()
            except ValueError:
                caught = True
            assert caught, "预期拦截非法或互斥关键帧"
        engine.delete_node(proj_tpl, t_override["node_id"])

        sync_tpl = engine.sync_to_jianying(proj_tpl, draft_name="tpl_master", drafts_dir=str(drafts_dir), allow_replace=False)
        assert sync_tpl["draft_content_exists"]
        assert any("unknown_prop_xyz" in w for w in sync_tpl["warnings"]), "未知关键帧属性应产生 warning"

        # 验证草稿 JSON 中确实写入了亮度/对比度/饱和度与缩放关键帧
        dc = json.loads((Path(sync_tpl["draft_path"]) / "draft_content.json").read_text(encoding="utf-8"))
        vid_seg = dc["tracks"][0]["segments"][0]
        kf_types = {k.get("property_type") or k.get("property") for k in vid_seg.get("common_keyframes", [])}
        assert len(kf_types) >= 4, f"预期至少 4 类关键帧属性，实际: {kf_types}"

        # 3. 参考草稿拆解 + 模板批量换料（含音频替换、覆盖备份、短素材与未命中文本告警、禁止自覆盖） + 兼容性检查
        analysis = templates.analyze_reference_draft("tpl_master", drafts_dir=str(drafts_dir))
        assert analysis["readable"] is True
        assert analysis["canvas"]["width"] == 1080 and analysis["canvas"]["height"] == 1920
        assert len(analysis["material_slots"]) == 2
        assert len(analysis["text_slots"]) == 1 and analysis["text_slots"][0]["text"] == "旧标题文案"

        vid_slot = next(m for m in analysis["material_slots"] if m["material_type"] == "video")
        aud_slot = next(m for m in analysis["material_slots"] if m["material_type"] == "audio")
        old_mat_name = vid_slot["material_name"]
        old_aud_name = aud_slot["material_name"]

        batch_res = templates.batch_from_template(
            "tpl_master",
            items=[
                {
                    "output_draft_name": "batch_out_01",
                    "material_replacements": {old_mat_name: str(clip_b), old_aud_name: str(bgm_b)},
                    "text_replacements": {"旧标题文案": "批量新标题 01", "不存在文案": "不会命中"},
                },
                {
                    "output_draft_name": "batch_out_02",
                    "material_replacements": {vid_slot["material_id"]: str(clip_short)},
                    "text_replacements": [{"track_index": 0, "segment_index": 0, "text": "批量新标题 02"}],
                },
            ],
            drafts_dir=str(drafts_dir),
            allow_replace=True,
        )
        assert batch_res["succeeded"] == 2 and batch_res["failed"] == 0
        assert any("不存在文案" in w for w in batch_res["results"][0]["warnings"])
        assert any("短于模板片段" in w for w in batch_res["results"][1]["warnings"])

        # Overwriting batch_out_01 with allow_replace=True must create a backup!
        overwrite_res = templates.batch_from_template(
            "tpl_master",
            items=[{"output_draft_name": "batch_out_01", "text_replacements": {"旧标题文案": "二次覆盖标题"}}],
            drafts_dir=str(drafts_dir),
            allow_replace=True,
        )
        assert overwrite_res["succeeded"] == 1 and overwrite_res["results"][0]["backup"]
        assert Path(overwrite_res["results"][0]["backup"]).is_dir()

        # Self-overwrite of template draft must fail safely without corrupting tpl_master
        self_ov = templates.batch_from_template(
            "tpl_master",
            items=[{"output_draft_name": "tpl_master"}],
            drafts_dir=str(drafts_dir),
            allow_replace=True,
        )
        assert self_ov["failed"] == 1 and "不能与模板" in self_ov["results"][0]["error"]

        out1_analysis = templates.analyze_reference_draft("batch_out_01", drafts_dir=str(drafts_dir))
        out2_analysis = templates.analyze_reference_draft("batch_out_02", drafts_dir=str(drafts_dir))
        assert out1_analysis["text_slots"][0]["text"] == "二次覆盖标题"
        assert out2_analysis["text_slots"][0]["text"] == "批量新标题 02"

        # 模拟加密草稿并检验兼容工具不会崩溃
        enc_dir = drafts_dir / "fake_encrypted_draft"
        enc_dir.mkdir(parents=True, exist_ok=True)
        (enc_dir / "draft_content.json").write_bytes(b"ENCRYPTED_BINARY_HEADER_123456")
        enc_analysis = templates.analyze_reference_draft("fake_encrypted_draft", drafts_dir=str(drafts_dir))
        assert enc_analysis["readable"] is False and enc_analysis["draft_format"] == "encrypted_by_jianying"
        compat = templates.inspect_draft_compatibility("fake_encrypted_draft", drafts_dir=str(drafts_dir))
        assert compat["draft_counts"]["plain_json"] >= 3 and compat["draft_counts"]["encrypted_by_jianying"] == 1
        assert compat["target_draft"]["template_compatible"] is False

        # 4. 口播自动精剪：纯音频去静音 + SRT 去重复 NG 片段 & 同步干净字幕
        audio_plan = smartcut.analyze_talking_head(str(clip_talk), min_silence_sec=0.5, silence_noise_db=-30.0)
        assert audio_plan["mode"] == "audio_silence"
        assert audio_plan["keep_count"] == 3 and audio_plan["saved_sec"] > 1.0

        srt_file = tmp_dir / "talk.srt"
        srt_file.write_text(
            "1\n00:00:00,000 --> 00:00:01,400\n今天给大家介绍一款\n\n"
            "2\n00:00:03,000 --> 00:00:04,900\n今天给大家介绍一款超好用的剪辑工具\n\n"
            "3\n00:00:06,200 --> 00:00:07,000\n记得点赞收藏\n",
            encoding="utf-8",
        )
        srt_plan = smartcut.analyze_talking_head(str(clip_talk), srt_path=str(srt_file), min_silence_sec=0.5)
        assert srt_plan["mode"] == "srt_and_heuristics"
        dup_removed = [r for r in srt_plan["removed_segments"] if r.get("reason") == "duplicate_take"]
        assert len(dup_removed) == 1 and "今天给大家介绍一款" in dup_removed[0]["text"]
        assert len(srt_plan["cleaned_subtitles"]) == 2

        engine.create_project(proj_cut, width=1080, height=1920, fps=30, overwrite=True, auto_sync_jianying=False)
        cut_res = smartcut.apply_talking_head_cut(
            proj_cut,
            str(clip_talk),
            srt_path=str(srt_file),
            min_silence_sec=0.5,
            subtitle_preset="douyin_caption_clean",
        )
        assert cut_res["status"] == "applied"
        assert len(cut_res["added_clip_ids"]) == 2 and len(cut_res["added_subtitle_ids"]) == 2
        sync_cut = engine.sync_to_jianying(proj_cut, draft_name="talking_cut_out", drafts_dir=str(drafts_dir), allow_replace=False)
        assert sync_cut["draft_content_exists"]

        # 5. CLI 传输安全边界（回环地址限制 + 真实 streamable-http 请求闭环）+ import_srt 显式参数覆盖
        srt_ov = engine.import_srt(proj_cut, str(srt_file), track_name="text_ov_srt", preset="douyin_caption_clean", transform_y=-0.30)
        ov_nodes = [n for n in engine.load_project(proj_cut)["nodes"] if n["node_id"] in srt_ov["node_ids"]]
        assert all(n["transform_y"] == -0.30 for n in ov_nodes)

        a_stdio = server.parse_cli_args([])
        assert a_stdio.transport == "stdio"
        blocked_remote = False
        try:
            server.parse_cli_args(["--transport", "streamable-http", "--host", "0.0.0.0", "--port", "9000"])
        except ValueError:
            blocked_remote = True
        assert blocked_remote, "默认必须拦截 0.0.0.0 非回环无鉴权 HTTP 监听"

        a_http = server.parse_cli_args(["--transport", "streamable-http", "--host", "0.0.0.0", "--port", "9000", "--allow-remote"])
        assert a_http.transport == "streamable-http" and a_http.host == "0.0.0.0" and a_http.port == 9000 and a_http.allow_remote is True
        a_sse = server.parse_cli_args(["--transport", "sse", "--port", "8899"])
        assert a_sse.transport == "sse" and a_sse.port == 8899 and a_sse.host == "127.0.0.1"

        # 真实拉起 streamable-http 服务并完成 JSON-RPC initialize 握手验证
        import socket, sys, time, urllib.request
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            free_port = s.getsockname()[1]
        http_proc = subprocess.Popen(
            [sys.executable, "-E", "-s", "-B", "-X", "utf8", str(Path(__file__).with_name("server.py").resolve()),
             "--transport", "streamable-http", "--host", "127.0.0.1", "--port", str(free_port)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            init_payload = json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "v25_http", "version": "1"}},
            }).encode("utf-8")
            resp_text = ""
            for _ in range(30):
                if http_proc.poll() is not None:
                    err_out = http_proc.stderr.read().decode("utf-8", errors="replace") if http_proc.stderr else ""
                    raise RuntimeError(f"HTTP MCP 进程提前退出: {err_out}")
                try:
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{free_port}/mcp",
                        data=init_payload,
                        headers={
                            "Content-Type": "application/json",
                            "Accept": "application/json, text/event-stream",
                        },
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=2.0) as resp:
                        resp_text = resp.read().decode("utf-8", errors="replace")
                        break
                except Exception:
                    time.sleep(0.2)
            assert '"local-jianying-mcp"' in resp_text and '"3.7.0"' in resp_text, resp_text
        finally:
            http_proc.terminate()
            try:
                http_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                http_proc.kill()

        env_state = json.loads(server.get_environment_state())
        assert env_state["version"] == "3.7.0"
        assert "streamable-http" in env_state["supported_transports"]
        assert "cli-oneshot" in env_state["supported_transports"]

        # 6. 跨 Windows 电脑零配置移植回归：空 PATH 定位内置 ffmpeg + globalSetting(含 Qt 中文转义) + root_meta_info + 免挂载 --call CLI
        import os
        old_path_env = os.environ.get("PATH", "")
        try:
            os.environ["PATH"] = ""
            assert engine.get_ffmpeg_path() and Path(engine.get_ffmpeg_path()).is_file()
            assert engine.get_ffprobe_path() and Path(engine.get_ffprobe_path()).is_file()
        finally:
            os.environ["PATH"] = old_path_env

        fake_ud = tmp_dir / "fake_jy_userdata"
        custom_cn_drafts = tmp_dir / "自定义盘符_剪映草稿"
        custom_cn_drafts.mkdir(parents=True, exist_ok=True)
        (fake_ud / "Config").mkdir(parents=True, exist_ok=True)
        # Qt QSettings IniFormat style: escaped backslashes + \xHHHH UTF-16 escape for "剪映草稿"
        qt_escaped = str(custom_cn_drafts.parent).replace("\\", "\\\\") + "\\\\自定义盘符_\\x526a\\x6620\\x8349\\x7a3f"
        (fake_ud / "Config" / "globalSetting").write_text(f"[General]\ncurrentCustomDraftPath={qt_escaped}\n", encoding="utf-8")

        old_drafts_env = os.environ.pop("LOCAL_JIANYING_DRAFTS_DIR", None)
        try:
            os.environ["LOCAL_JIANYING_USERDATA_DIR"] = str(fake_ud)
            det_dir, det_src = engine.detect_jianying_drafts_dir_with_source()
            assert det_dir == custom_cn_drafts and det_src == "jianying_config:currentCustomDraftPath", (det_dir, det_src)

            # Fallback to root_meta_info.json when globalSetting has no valid path
            (fake_ud / "Config" / "globalSetting").unlink()
            rmi_drafts = tmp_dir / "meta_记录草稿箱"
            (rmi_drafts / "某草稿").mkdir(parents=True, exist_ok=True)
            rmi_file = fake_ud / "Projects" / "com.lveditor.draft" / "root_meta_info.json"
            rmi_file.parent.mkdir(parents=True, exist_ok=True)
            rmi_file.write_text(
                json.dumps({"all_draft_store": [{"draft_fold_path": str(rmi_drafts / "某草稿"), "tm_draft_modified": 999}]}),
                encoding="utf-8",
            )
            det_dir2, det_src2 = engine.detect_jianying_drafts_dir_with_source()
            assert det_dir2 == rmi_drafts and det_src2 == "jianying_meta:root_meta_info", (det_dir2, det_src2)
        finally:
            os.environ.pop("LOCAL_JIANYING_USERDATA_DIR", None)
            if old_drafts_env is not None:
                os.environ["LOCAL_JIANYING_DRAFTS_DIR"] = old_drafts_env

        # Test zero-restart CLI mode (--list-tools and --call with --args-file)
        srv_script = str(Path(__file__).with_name("server.py").resolve())
        lt_proc = subprocess.run(
            [sys.executable, "-E", "-s", "-B", "-X", "utf8", srv_script, "--list-tools"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
        )
        assert lt_proc.returncode == 0 and json.loads(lt_proc.stdout)["count"] == 85

        args_json_file = tmp_dir / "cli_args.json"
        args_json_file.write_text(json.dumps({"category": "mask"}, ensure_ascii=False), encoding="utf-8")
        call_proc = subprocess.run(
            [sys.executable, "-E", "-s", "-B", "-X", "utf8", srv_script, "--call", "list_jianying_assets", "--args-file", str(args_json_file)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
        )
        assert call_proc.returncode == 0 and json.loads(call_proc.stdout)["total_matched"] == 6

        print(
            "PASS V2.6.0 template batch, smartcut NG/silence, color_adjust, eased keyframes, text presets, HTTP/SSE & cross-PC CLI portability"
        )
    finally:
        for pid in (proj_tpl, proj_cut):
            pf = engine._project_file(pid)
            if pf.exists():
                pf.unlink()
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    main()

