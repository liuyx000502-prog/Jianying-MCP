"""V2.8.0 专项回归测试：零积分防火墙、跨设备版本探测与平滑降级、模拟 Native Bridge 导出幂等/PID 保护、
动图封面最佳帧抽取与宫格拼图、精简 XML 快照、波纹剪辑与 EBU R128 响度。"""

from __future__ import annotations

import http.server
import io
import json
import os
import subprocess
import tempfile
import threading
from pathlib import Path
from PIL import Image, ImageDraw

if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="local_jy_v27_test_") as tmp:
        base = Path(tmp)
        home = base / "home"
        drafts = base / "drafts"
        exports_dir = base / "exports"
        for p in (home, drafts, exports_dir):
            p.mkdir(parents=True, exist_ok=True)

        os.environ["LOCAL_JIANYING_HOME"] = str(home)
        os.environ["LOCAL_JIANYING_DRAFTS_DIR"] = str(drafts)

        import engine
        import server
        from local_jianying_mcp import native_bridge, timeline_ops, visual_grid

        # 1. 物理零积分防火墙：绝不允许向 /editor/task 或 /hub 发送请求
        for forbidden in ("/editor/task", "/hub/access", "/hub/index"):
            blocked = False
            try:
                native_bridge._http_json("http://127.0.0.1:9", forbidden, "tok")
            except PermissionError:
                blocked = True
            assert blocked, f"零积分防火墙未拦截 {forbidden}"

        # 2. 跨设备版本子目录动态探测 + 无剪映 12 时的优雅降级
        fake_root = base / "FakeJianyingPro"
        for ver in ("11.8.0.1000", "12.1.0.15067"):
            vdir = fake_root / ver
            vdir.mkdir(parents=True, exist_ok=True)
            (vdir / "JianyingPro.exe").write_bytes(b"MZ")
            if ver.startswith("12."):
                (vdir / "bun.exe").write_bytes(b"MZ")
                (vdir / "lyra-cli.exe").write_bytes(b"MZ")

        old_dir = os.environ.get("LOCAL_JIANYING_DIR")
        old_exe = os.environ.get("LOCAL_JIANYING_EXE")
        old_dis = os.environ.get("LOCAL_JIANYING_DISABLE_NATIVE")
        try:
            os.environ["LOCAL_JIANYING_DIR"] = str(fake_root)
            os.environ.pop("LOCAL_JIANYING_EXE", None)
            os.environ.pop("LOCAL_JIANYING_DISABLE_NATIVE", None)
            inst = native_bridge.detect_jianying_installation()
            assert inst["lyra_available"] is True and inst["version"] == "12.1.0.15067", inst
            det_exe = engine.detect_jianying_exe()
            assert det_exe and "12.1.0.15067" in det_exe, det_exe

            # 模拟同事电脑无剪映 12 / 禁用原生桥接时的完全降级
            os.environ["LOCAL_JIANYING_DISABLE_NATIVE"] = "1"
            inst_off = native_bridge.detect_jianying_installation()
            assert inst_off["lyra_available"] is False
            bridge_off = native_bridge.discover_http_bridge()
            assert bridge_off["available"] is False
            env_state = json.loads(server.get_environment_state())
            assert env_state["version"] == "3.7.0"
            assert env_state["native_capabilities"]["zero_credit_firewall"] is True
            assert env_state["native_capabilities"]["lyra_offline_engine"]["available"] is False
            assert env_state["native_capabilities"]["native_http_bridge"]["available"] is False
        finally:
            for k, v in (
                ("LOCAL_JIANYING_DIR", old_dir),
                ("LOCAL_JIANYING_EXE", old_exe),
                ("LOCAL_JIANYING_DISABLE_NATIVE", old_dis),
            ):
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        # 3. 动图封面第 0 帧空白陷阱修复 + 深灰底宫格合成
        gif_frames = []
        # 帧 0、1 为入场前近空白态，帧 2、3、4 逐步放大出现高对比度图形（避免 GIF 编码器合并完全相同帧）
        for idx in range(5):
            im = Image.new("RGBA", (120, 120), (0, 0, 0, 0))
            dr = ImageDraw.Draw(im)
            if idx < 2:
                dr.point((idx, idx), fill=(10, 10, 10, 255))
            else:
                pad = max(10, 35 - idx * 6)
                dr.rectangle([pad, pad, 120 - pad, 120 - pad], fill=(255, 220, 40, 255), outline=(255, 255, 255, 255), width=4)
                dr.line([pad, pad, 120 - pad, 120 - pad], fill=(20, 20, 20, 255), width=6)
            gif_frames.append(im)
        gif_buf = io.BytesIO()
        gif_frames[0].save(gif_buf, format="GIF", save_all=True, append_images=gif_frames[1:], duration=100, loop=0)
        best_bytes, best_mime, finfo = visual_grid.extract_best_frame_bytes(gif_buf.getvalue(), "image/gif")
        assert best_mime == "image/png" and finfo["animated"] is True and finfo["n_frames"] == 5 and finfo["selected_frame"] >= 2, finfo

        sheet_bytes, sheet_mime, sheet_meta = visual_grid.compose_contact_sheet(
            [
                {"label": "#1 测试花字A", "image_bytes": best_bytes},
                {"label": "#2 测试花字B", "image_bytes": gif_buf.getvalue()},
                {"label": "#3 无封面占位", "image_bytes": None},
            ],
            columns=3,
        )
        assert sheet_mime == "image/png" and sheet_meta["rendered_count"] == 2 and len(sheet_bytes) > 500

        # 4. EBU R128 响度 + 精简 XML 快照 + 波纹剪辑（split_clip / ripple_delete / insert_gap / batch_patch）+ 宫格预览
        ffmpeg = engine.get_ffmpeg_path()
        assert ffmpeg
        clip = base / "clip.mp4"
        subprocess.run(
            [
                ffmpeg, "-y", "-v", "error",
                "-f", "lavfi", "-i", "testsrc2=s=360x640:r=30:d=8",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=8",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                str(clip),
            ],
            check=True,
        )

        qc = engine.analyze_clip_quality(str(clip))
        assert qc["integrated_lufs"] is not None and qc["douyin_gain_hint_db"] is not None, qc

        engine.create_project("v27_demo", 360, 640, 30, overwrite=True, auto_sync_jianying=False)
        v1 = engine.add_video_clip("v27_demo", str(clip), start_sec=0.0, duration_sec=6.0, role="main")
        t1 = engine.add_text_clip("v27_demo", "第一句字幕", start_sec=0.0, duration_sec=2.0, role="subtitle")
        t2 = engine.add_text_clip("v27_demo", "第二句字幕", start_sec=3.0, duration_sec=2.0, role="subtitle")

        xml_snap = json.loads(server.export_timeline_xml("v27_demo"))
        assert "<draft " in xml_snap["xml"] and "<main>" in xml_snap["xml"] and "第一句字幕" in xml_snap["xml"]

        # 4a. split_clip
        rev0 = xml_snap["revision"]
        sp_pre = json.loads(
            server.ripple_edit_timeline(
                "v27_demo", rev0, "req_split_1", "split_clip", node_id=v1["node_id"], split_at_sec=2.5, dry_run=True
            )
        )
        assert sp_pre["status"] == "preview" and sp_pre["node_count"] == 4
        sp_ok = json.loads(
            server.ripple_edit_timeline(
                "v27_demo", rev0, "req_split_1", "split_clip", node_id=v1["node_id"], split_at_sec=2.5, dry_run=False
            )
        )
        assert sp_ok["status"] == "applied" and sp_ok["node_count"] == 4
        # 幂等重放
        sp_dup = json.loads(
            server.ripple_edit_timeline(
                "v27_demo", rev0, "req_split_1", "split_clip", node_id=v1["node_id"], split_at_sec=2.5, dry_run=False
            )
        )
        assert sp_dup["status"] == "already_applied"

        # 4b. ripple_delete [2.0, 3.0) -> 后续 t2 (原 3.0s) 应左移到 2.0s
        rev1 = sp_ok["revision"]
        rd_ok = json.loads(
            server.ripple_edit_timeline(
                "v27_demo", rev1, "req_rdel_1", "ripple_delete", start_sec=2.0, end_sec=3.0, dry_run=False
            )
        )
        assert rd_ok["status"] == "applied"
        nodes_after_del = engine.load_project("v27_demo")["nodes"]
        t2_after = next(n for n in nodes_after_del if n["node_id"] == t2["node_id"])
        assert abs(t2_after["start_sec"] - 2.0) < 1e-3, t2_after

        # 4c. insert_gap at 2.0s (+1.5s) -> t2 应回到 3.5s
        rev2 = rd_ok["revision"]
        gap_ok = json.loads(
            server.ripple_edit_timeline(
                "v27_demo", rev2, "req_gap_1", "insert_gap", at_sec=2.0, duration_sec=1.5, dry_run=False
            )
        )
        t2_gap = next(n for n in engine.load_project("v27_demo")["nodes"] if n["node_id"] == t2["node_id"])
        assert abs(t2_gap["start_sec"] - 3.5) < 1e-3, t2_gap

        # 4d. batch_patch 按 role 批量改所有字幕字号和位置
        rev3 = gap_ok["revision"]
        bp_ok = json.loads(
            server.ripple_edit_timeline(
                "v27_demo",
                rev3,
                "req_bp_1",
                "batch_patch",
                role="subtitle",
                patch={"font_size": 9.5, "transform_y": -0.52},
                dry_run=False,
            )
        )
        assert bp_ok["summary"]["matched_count"] == 2
        for tn in [n for n in engine.load_project("v27_demo")["nodes"] if n["track_type"] == "text"]:
            assert tn["font_size"] == 9.5 and tn["transform_y"] == -0.52

        # 4e. 宫格预览工具（禁用原生引擎时平滑走 FFmpeg + Pillow 宫格）
        os.environ["LOCAL_JIANYING_DISABLE_NATIVE"] = "1"
        try:
            vis = server.preview_timeline_visual(project_id="v27_demo", count=3, renderer="auto")
            assert len(vis) == 2 and vis[1].type == "image"
            vis_meta = json.loads(vis[0].text)
            assert vis_meta["renderer"] == "ffmpeg_proxy" and Path(vis_meta["grid_image_path"]).is_file()
            # 降级回读明文草稿
            sync_res = engine.sync_to_jianying("v27_demo", drafts_dir=str(drafts))
            read_fb = json.loads(server.read_native_draft(sync_res["draft_path"], drafts_dir=str(drafts)))
            assert read_fb["readable"] is True and read_fb["engine"] == "local_plain_fallback"
        finally:
            os.environ.pop("LOCAL_JIANYING_DISABLE_NATIVE", None)

        # 5. 模拟剪映 Native Bridge HTTP 服务端：验证握手、直开草稿、零积分原生导出、ftyp 校验、幂等与 PID 重启保护
        mock_token = "test-native-token-v27"
        mock_pid = 42424
        exported_mp4 = exports_dir / "mock_native_out.mp4"
        exported_mp4.write_bytes(b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isommp41")
        state = {"poll_count": 0, "opened_project_id": None, "deleted_sessions": []}

        class MockBridgeHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def _send(self, code: int, obj: dict):
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _read_body(self) -> dict:
                ln = int(self.headers.get("Content-Length") or "0")
                return json.loads(self.rfile.read(ln).decode("utf-8")) if ln else {}

            def do_GET(self):
                if self.headers.get(native_bridge.NATIVE_TOKEN_HEADER) != mock_token:
                    return self._send(401, {"error": "unauthorized"})
                if self.path == "/.infinite-canvas-native-bridge/health":
                    return self._send(
                        200,
                        {
                            "ok": True,
                            "editor_control_version": 10,
                            "compatibility": {
                                "handshakeVersion": 1,
                                "instanceId": "inst-test",
                                "bridgeProtocol": {"min": 1, "max": 1},
                                "capabilities": {"native.bridge": 2, "video.export": 1, "editor.control": 10},
                                "application": {"version": "12.1.0", "build": "15067"},
                            },
                        },
                    )
                if self.path == "/editor/state":
                    return self._send(200, {"ready": True, "projectId": "jy_proj_001", "timelineId": "tl_001"})
                self._send(404, {"error": "not_found"})

            def do_POST(self):
                if self.headers.get(native_bridge.NATIVE_TOKEN_HEADER) != mock_token:
                    return self._send(401, {"error": "unauthorized"})
                body = self._read_body()
                if self.path == "/.infinite-canvas-native-bridge/handshake":
                    return self._send(200, {"ok": True, "selectedProtocol": 1})
                if self.path == "/editor/projects/query":
                    return self._send(200, {"projects": [{"project_id": "jy_proj_001", "name": "v27_demo"}]})
                if self.path == "/editor/project/open":
                    state["opened_project_id"] = body.get("projectId")
                    return self._send(200, {"ok": True, "projectId": body.get("projectId")})
                if self.path == "/infinite-canvas/session":
                    if not state.get("indexed"):
                        state["indexed"]=True
                        return self._send(404,{"error":"draft_not_found"})
                    return self._send(200, {"session_id": "sess_mock_1", "draft_path": body.get("draft_path")})
                if self.path == "/infinite-canvas/session/sess_mock_1/jsb":
                    m = body.get("method")
                    if m == "startMcpVideoExport":
                        return self._send(200, {"code": 1, "data": {"jobId": "job_mock_99"}})
                    if m == "getMcpVideoExport":
                        state["poll_count"] += 1
                        if state["poll_count"] < 2:
                            return self._send(200, {"code": 1, "data": {"jobId": "job_mock_99", "status": "running"}})
                        return self._send(
                            200,
                            {
                                "code": 1,
                                "data": {"jobId": "job_mock_99", "status": "completed", "outputPath": str(exported_mp4)},
                            },
                        )
                self._send(404, {"error": "not_found"})

            def do_DELETE(self):
                if self.headers.get(native_bridge.NATIVE_TOKEN_HEADER) != mock_token:
                    return self._send(401, {"error": "unauthorized"})
                state["deleted_sessions"].append(self.path)
                self._send(200, {"ok": True})

        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockBridgeHandler)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        disc_file = base / "infinite-canvas-native-bridge.json"
        disc_file.write_text(json.dumps({"app": "infinite_canvas", "pid": mock_pid, "port": port, "token": mock_token, "version": 1}), encoding="utf-8")

        old_disc = os.environ.get("CUSTOM_AGENT_NATIVE_BRIDGE_DISCOVERY_PATH")
        try:
            os.environ["CUSTOM_AGENT_NATIVE_BRIDGE_DISCOVERY_PATH"] = str(disc_file)
            b = native_bridge.discover_http_bridge()
            assert b["available"] is True and b["handshake_ok"] is True and b["protocol"] == 1

            op = native_bridge.open_draft_in_jianying("v27_demo", launch_if_needed=False)
            assert op["opened_directly"] is True and state["opened_project_id"] == "jy_proj_001"

            exp = json.loads(
                server.export_native_video(
                    project_id="v27_demo",
                    request_id="req_native_exp_1",
                    directory=str(exports_dir),
                    resolution="1080P",
                    auto_sync=True,
                )
            )
            assert exp["status"] == "invalid_output" and not exp["first_frame_verified"] and exp["ftyp_verified"] is True and exp["zero_credit"] is True, exp
            assert "/infinite-canvas/session/sess_mock_1" in state["deleted_sessions"]

            # 相同 request_id 幂等回放
            exp_replay = json.loads(
                server.export_native_video(
                    project_id="v27_demo",
                    request_id="req_native_exp_1",
                    directory=str(exports_dir),
                    resolution="1080P",
                    auto_sync=False,
                )
            )
            assert exp_replay.get("idempotent_replay") is True

            # 模拟剪映重启（PID 变更），同一 request_id 必须报 export_unknown 绝不重复导出
            disc_file.write_text(json.dumps({"app": "infinite_canvas", "pid": mock_pid + 1, "port": port, "token": mock_token, "version": 1}), encoding="utf-8")
            exp_restarted = json.loads(
                server.export_native_video(
                    project_id="v27_demo",
                    request_id="req_native_exp_1",
                    directory=str(exports_dir),
                    resolution="1080P",
                    auto_sync=False,
                )
            )
            assert exp_restarted["status"] == "export_unknown" and exp_restarted["code"] == "jianying_restarted"
        finally:
            httpd.shutdown()
            httpd.server_close()
            if old_disc is None:
                os.environ.pop("CUSTOM_AGENT_NATIVE_BRIDGE_DISCOVERY_PATH", None)
            else:
                os.environ["CUSTOM_AGENT_NATIVE_BRIDGE_DISCOVERY_PATH"] = old_disc

        print("PASS V2.8.0 firewall, cross-device discovery/fallback, animated cover picker, contact-sheet grid, XML/ripple edit, EBU R128 & Native Bridge export")



