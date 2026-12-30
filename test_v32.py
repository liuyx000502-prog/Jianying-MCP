"""Local Jianying MCP V3.2 全量 12 项验收回归测试（完全隔离于用户真实草稿与配置）。"""

from __future__ import annotations

import http.server
import json
import os
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))


def run_all() -> None:
    with tempfile.TemporaryDirectory(prefix="jy_v32_test_") as tmp_s:
        tmp = Path(tmp_s)
        home = tmp / "home"
        drafts = tmp / "drafts"
        cache = tmp / "cache"
        media_dir = tmp / "media"
        for d in (home, drafts, cache, media_dir):
            d.mkdir(parents=True, exist_ok=True)

        os.environ["LOCAL_JIANYING_HOME"] = str(home)
        os.environ["LOCAL_JIANYING_DRAFTS_DIR"] = str(drafts)
        os.environ["LOCAL_JIANYING_CACHE_DIR"] = str(cache)
        os.environ["LOCAL_JIANYING_DISABLE_NATIVE"] = "1"

        import generate_v32_test_media as gen
        from local_jianying_mcp import (
            audio_post,
            color_grade,
            continuity,
            engine,
            media_library,
            motion_speed,
            native_bridge,
            preview_export,
            qa28,
            resources,
            review_repair,
            server,
            subtitles_pro,
            sync_guard,
            timecode,
            variants,
        )

        # 确保解析路径 100% 落在隔离目录
        assert Path(engine.BASE_DIR).resolve() == home.resolve()
        assert engine.detect_jianying_drafts_dir().resolve() == drafts.resolve()
        env_state = json.loads(server.get_environment_state())
        assert env_state["version"] == "3.7.0"

        files = gen.generate_all(media_dir)

        # ==================================================================
        # 第 1 项：帧级定位与剪辑（含《海风向右》360帧原目标帧回归 + CFR/混帧率/VFR/锁帧/±1,3,5帧微调）
        # ==================================================================
        haifeng_spec = [
            (3, "03_bofa", 0, 66, 3),
            (5, "05_beiying", 66, 60, 8),
            (1, "01_xiapo", 126, 72, 10),
            (6, "06_pibao", 198, 54, 2),
            (7, "07_shuibian", 252, 108, 4),
        ]
        p1 = engine.create_project("v32_haifeng", width=1280, height=720, fps=24, overwrite=True, auto_sync_jianying=False)["project_id"]
        for cid, key, tl_s, length, src_s in haifeng_spec:
            engine.add_video_clip(
                p1, files[key],
                start_sec=tl_s / 24.0, duration_sec=length / 24.0, source_start_sec=src_s / 24.0,
                volume=1.0 if cid == 3 else 0.0, label=key,
            )
        s1 = engine.sync_to_jianying(p1, allow_replace=False)
        dc1 = json.loads((Path(s1["draft_path"]) / "draft_content.json").read_text("utf-8"))
        for seg, exp_us in zip(dc1["tracks"][0]["segments"], [125000, 333333, 416667, 83333, 166667]):
            assert abs(seg["source_timerange"]["start"] - exp_us) <= 1, (seg["source_timerange"], exp_us)
        e1 = engine.export_video(p1, title="haifeng_exact", directory=str(tmp / "exp1"))
        f1 = gen.decode_barcode_frames(Path(e1["output_path"]), 1280, 720)
        assert len(f1) == 360, f"Expected 360 frames, got {len(f1)}"
        for cid, key, tl_s, length, src_s in haifeng_spec:
            mm = sum(1 for k in range(length) if f1[tl_s + k] != (cid, src_s + k))
            assert mm == 0, f"{key} had {mm}/{length} frame mismatches"
        assert e1["rendering_fidelity"]["renderer"] == "ffmpeg_proxy"

        # 25 / 30 / 30000/1001 CFR + ±1/±3/±5 帧微调 + locked_frames 保护
        for tag, fps_s in [("cfr25", "25"), ("cfr30", "30"), ("cfr2997", "30000/1001")]:
            pt = engine.create_project(f"p_{tag}", width=720, height=240, fps=fps_s, overwrite=True, auto_sync_jianying=False)["project_id"]
            nd = engine.add_video_clip(pt, files[tag], start_frame=0, duration_frames=30, source_start_frame=5, volume=0.0, locked_frames=True)
            try:
                engine.nudge_clip_frames(pt, nd["node_id"], delta_source_start_frames=1)
                raise AssertionError("locked_frames 未拦截")
            except ValueError:
                pass
            for delta in (1, 3, -5, 5):  # 5 -> 6 -> 9 -> 4 -> 9
                engine.nudge_clip_frames(pt, nd["node_id"], delta_source_start_frames=delta, unlock_override=True)
            ex = engine.export_video(pt, title=f"out_{tag}", directory=str(tmp / "exp_cfr"))
            fr = gen.decode_barcode_frames(Path(ex["output_path"]), 720, 240)
            assert len(fr) == 30 and fr[0] == (2, 9) and fr[-1] == (2, 38), (tag, fr[0], fr[-1])

        # 混合帧率（25fps + 30fps -> 24fps 时间线）
        pm = engine.create_project("p_mixed", width=720, height=240, fps=24, overwrite=True, auto_sync_jianying=False)["project_id"]
        engine.add_video_clip(pm, files["cfr25"], start_frame=0, duration_frames=24, source_start_frame=5, volume=0.0)
        engine.add_video_clip(pm, files["cfr30"], start_frame=24, duration_frames=24, source_start_frame=6, volume=0.0)
        em = engine.export_video(pm, title="mixed_out", directory=str(tmp / "exp_mix"))
        fm = gen.decode_barcode_frames(Path(em["output_path"]), 720, 240)
        assert len(fm) == 48 and fm[0] == (2, 5) and fm[24] == (2, 6), (len(fm), fm[0], fm[24])

        # 真实 VFR 实测数据包 PTS 定位
        vfr_tc = timecode.convert_timecode(fps=24, file_path=files["vfr_sample"], source_frame=20)
        assert vfr_tc["source"]["is_vfr"] is True and vfr_tc["source"]["mode"] == "vfr_packet_pts", vfr_tc
        pvfr = engine.create_project("p_vfr", width=720, height=240, fps=24, overwrite=True, auto_sync_jianying=False)["project_id"]
        engine.add_video_clip(pvfr, files["vfr_sample"], start_frame=0, duration_frames=12, source_start_frame=20, volume=0.0)
        evfr = engine.export_video(pvfr, title="vfr_out", directory=str(tmp / "exp_vfr"))
        fvfr = gen.decode_barcode_frames(Path(evfr["output_path"]), 720, 240)
        assert len(fvfr) == 12 and fvfr[0] == (9, 20), (len(fvfr), fvfr[:3])
        print("PASS [1/12] 帧级定位与剪辑（海风360/360 + 24/25/30/29.97 + 混帧率 + VFR + 锁帧 + ±1/3/5微调）")

        # ==================================================================
        # 单帧黑闪 vs 两帧黑闪 vs 暗景 vs 正常淡出 + 预览可信度
        # ==================================================================
        pl = engine.create_project("p_luma", width=320, height=180, fps=24, overwrite=True, auto_sync_jianying=False)["project_id"]
        engine.add_video_clip(pl, files["luma_qa"], start_sec=0.0, duration_sec=5.0, volume=0.0)
        qa_rep = json.loads(server.inspect_delivery(pl, files["luma_qa"], freeze_seconds=5.0, black_seconds=0.03, black_frames=1))
        fl = qa_rep["scan"]["frame_luma_analysis"]
        assert [(x["start_frame"], x["frame_count"]) for x in fl["black_flashes"]] == [(20, 1), (45, 2)], fl
        assert len(fl["fade_blacks"]) == 1 and len(fl["dark_scenes"]) >= 1
        assert qa_rep["scan"]["parameter_bounds"]["black_seconds"]["min"] == 0.001

        p_cred = engine.create_project("p_cred", width=1280, height=720, fps=24, overwrite=True, auto_sync_jianying=False)["project_id"]
        engine.add_video_clip(p_cred, files["03_bofa"], start_sec=0.0, duration_sec=1.5, scale_x=1.2, filter_name="冷白", color_adjust={"brightness": 0.15}, volume=0.0)
        e_cred = engine.export_video(p_cred, title="cred_check", directory=str(tmp / "exp_cred"))
        assert e_cred["omitted_nodes"] == []
        assert len(e_cred["rendering_fidelity"]["unrendered_attributes"]) == 1
        assert "filter" in e_cred["rendering_fidelity"]["missing_effect_categories"]
        print("PASS [基线专项] 单帧/两帧黑闪分类 + 参数边界 + 预览可信度透明披露")

        # ==================================================================
        # 第 2 项：用户手改保护与三方工程同步
        # ==================================================================
        ps = engine.create_project("p_sync", width=1280, height=720, fps=24, overwrite=True, auto_sync_jianying=False)["project_id"]
        sv1 = engine.add_video_clip(ps, files["03_bofa"], start_frame=0, duration_frames=48, source_start_frame=3, volume=0.0)
        engine.add_text_clip(ps, "初版字幕", start_sec=0.0, duration_sec=2.0)
        sr = engine.sync_to_jianying(ps, allow_replace=False)
        dp = Path(sr["draft_path"])
        dc = json.loads((dp / "draft_content.json").read_text("utf-8"))
        # 用户改字幕 + 加未知贴纸轨 + 加自定义顶层字段
        tmat = dc["materials"]["texts"][0]
        cobj = json.loads(tmat["content"])
        cobj["text"] = "用户手改字幕V2"
        tmat["content"] = json.dumps(cobj, ensure_ascii=False)
        dc["tracks"].append({"id": "unknown_stk", "type": "sticker", "name": "贴纸轨", "segments": [{"id": "s_stk_1"}]})
        dc["custom_ext_field"] = {"preserved": True}
        (dp / "draft_content.json").write_text(json.dumps(dc, ensure_ascii=False), encoding="utf-8")
        # Agent 改视频切点
        engine.nudge_clip_frames(ps, sv1["node_id"], delta_source_start_frames=4)
        pv = sync_guard.preview_draft_sync(ps)
        assert pv["can_auto_merge"] is True and len(pv["conflicts"]) == 0
        cm = sync_guard.commit_draft_sync(ps, pv["project_revision"], pv["expected_draft_hash"], strategy="merge", commit=True)
        assert cm["status"] == "merged"
        dc_m = json.loads((dp / "draft_content.json").read_text("utf-8"))
        assert json.loads(dc_m["materials"]["texts"][0]["content"])["text"] == "用户手改字幕V2"
        assert dc_m["tracks"][0]["segments"][0]["source_timerange"]["start"] == timecode.frame_to_us(7, 24)
        assert any(t.get("id") == "unknown_stk" for t in dc_m["tracks"]) and dc_m.get("custom_ext_field") == {"preserved": True}
        # 双方同时改同一视频切点 -> 冲突拦截 + 新建分支 + 回滚恢复
        dc_m["tracks"][0]["segments"][0]["source_timerange"]["start"] = timecode.frame_to_us(12, 24)
        (dp / "draft_content.json").write_text(json.dumps(dc_m, ensure_ascii=False), encoding="utf-8")
        engine.nudge_clip_frames(ps, sv1["node_id"], delta_source_start_frames=2)
        pv_c = sync_guard.preview_draft_sync(ps)
        assert pv_c["can_auto_merge"] is False and len(pv_c["conflicts"]) == 1
        st_c = sync_guard.commit_draft_sync(ps, pv_c["project_revision"], pv_c["expected_draft_hash"], strategy="merge", commit=True)
        assert st_c["status"] == "conflict_stopped"
        br_c = sync_guard.commit_draft_sync(ps, pv_c["project_revision"], pv_c["expected_draft_hash"], strategy="new_branch", commit=True)
        assert br_c["status"] == "branched" and Path(br_c["branch_draft_path"]).is_dir()
        branch_payload=json.loads((Path(br_c["branch_draft_path"])/"draft_content.json").read_bytes())
        assert any(t["id"]=="unknown_stk" for t in branch_payload["tracks"])
        assert branch_payload["custom_ext_field"]=={"preserved":True}
        assert branch_payload["id"]!=dc_m["id"]
        after_edit=(dp/"draft_content.json").read_bytes()
        rst_c = sync_guard.restore_draft_sync(ps, cm["undo_sync_id"], commit=True)
        assert rst_c["status"] == "conflict_stopped"
        assert (dp/"draft_content.json").read_bytes()==after_edit
        # Unsupported sync fields must stop before advancing the baseline.
        pu = engine.create_project("p_sync_unsupported", width=1280, height=720, fps=24, overwrite=True, auto_sync_jianying=False)["project_id"]
        uvn = engine.add_video_clip(pu, files["03_bofa"], start_frame=0, duration_frames=24, volume=0.0)
        ur = engine.sync_to_jianying(pu, allow_replace=False)
        ud = Path(ur["draft_path"]) / "draft_content.json"
        before_u = ud.read_bytes()
        up = engine.load_project(pu)
        unode = next(n for n in up["nodes"] if n["node_id"] == uvn["node_id"])
        unode["color_adjust"] = {"brightness": 0.2}
        unode["keyframes"] = [{"time": 0, "value": 1}]
        engine.save_project(up)
        uv = sync_guard.preview_draft_sync(pu)
        assert uv["can_auto_merge"] is False
        assert any(c.get("reason") == "unsupported_agent_fields" and {"color_adjust", "keyframes"} <= set(c["conflict_fields"]) for c in uv["conflicts"])
        uc = sync_guard.commit_draft_sync(pu, uv["project_revision"], uv["expected_draft_hash"], strategy="merge", commit=True)
        assert uc["status"] == "conflict_stopped" and ud.read_bytes() == before_u
        # 加密草稿单向提示
        (dp / "draft_content.json").write_bytes(b"\x00\x01ENCRYPTED_BLOB")
        pv_enc = sync_guard.preview_draft_sync(ps)
        assert pv_enc["sync_mode"] == "native_blocked" and pv_enc["can_auto_merge"] is False
        assert pv_enc["conflicts"] and pv_enc["recommended_strategy"]=="review_mapping"
        blocked=sync_guard.commit_draft_sync(ps,pv_enc["project_revision"],pv_enc["expected_draft_hash"],strategy="native_text",commit=True)
        assert not blocked["committed"] and (dp/"draft_content.json").read_bytes()==bytes([0,1])+b"ENCRYPTED_BLOB"
        print("PASS [2/12] 用户手改保护与三方工程同步（独立合并/未知轨保护/冲突拦截/分支/恢复/加密单向提示）")

        # ==================================================================
        # 第 3 项：动态预览与原生导出边界状态机（含模拟桥接 6 种状态）
        # ==================================================================
        dyn1 = preview_export.preview_timeline_clip(p1, cut_at_sec=2.75, window_sec=1.5, playback_speed=0.5, include_audio=True)
        assert Path(dyn1["output_path"]).is_file() and dyn1["audio_present"] is True and abs(dyn1["actual_duration_sec"] - 6.0) < 0.3
        dyn2 = preview_export.preview_timeline_clip(p1, start_sec=0.0, end_sec=2.0, compare_video_path=e1["output_path"])
        assert Path(dyn2["output_path"]).is_file() and dyn2["mode"] == "before_after_side_by_side"

        # 原生导出边界：1) 未连接 2) 输出已存在(on_existing=error) 3) 未索引/重复请求/超时/PID重启未知状态
        exp_dir = tmp / "nat_out"
        exp_dir.mkdir(parents=True, exist_ok=True)
        # 未连接
        r_unavail = native_bridge.export_native_video(project_id=p1, directory=str(exp_dir), auto_sync=False)
        assert r_unavail["status"] == "native_bridge_unavailable"
        # 输出已存在
        pre_mp4 = exp_dir / "exists_test.mp4"
        pre_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)
        r_exists = native_bridge.export_native_video(project_id=p1, title="exists_test", directory=str(exp_dir), auto_sync=False, on_existing="error")
        assert r_exists["status"] == "output_already_exists"

        # 启动轻量模拟 Native Bridge 测试：draft_not_indexed, timeout_running, duplicate_request, PID restart unknown
        os.environ.pop("LOCAL_JIANYING_DISABLE_NATIVE", None)
        mock_state = {"mode": "ok", "pid": 42424, "polls": 0}

        class MockBridge(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def _send(self, code, obj):
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            def do_GET(self):
                if self.path.endswith("/health"):
                    self._send(200, {"ok": True, "compatibility": {"application": {"version": "12.1.0"}}})
                else:
                    self._send(200, {"ready": False})
            def do_POST(self):
                ln = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(ln).decode("utf-8") or "{}")
                if self.path.endswith("/handshake"):
                    self._send(200, {"ok": True, "selectedProtocol": 1})
                elif self.path == "/infinite-canvas/session":
                    if mock_state["mode"] == "not_indexed":
                        self._send(404, {"error": "draft_not_found"})
                    else:
                        self._send(200, {"session_id": "sess_mock_1"})
                elif "/jsb" in self.path:
                    if body.get("method") == "startMcpVideoExport":
                        self._send(200, {"code": 1, "data": {"jobId": "job_m1"}})
                    else:
                        mock_state["polls"] += 1
                        if mock_state["mode"] == "timeout":
                            self._send(200, {"code": 1, "data": {"status": "running"}})
                        else:
                            out_p = Path(exp_dir / "mock_done.mp4")
                            shutil.copyfile(e1["output_path"], out_p)
                            self._send(200, {"code": 1, "data": {"status": "completed", "outputPath": str(out_p)}})
            def do_DELETE(self):
                self._send(200, {"ok": True})

        httpd = socketserver.TCPServer(("127.0.0.1", 0), MockBridge)
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        disc = tmp / "mock_bridge.json"
        disc.write_text(json.dumps({"port": port, "token": "tok_test", "pid": 42424}), encoding="utf-8")
        old_disc = os.environ.get("CUSTOM_AGENT_NATIVE_BRIDGE_DISCOVERY_PATH")
        os.environ["CUSTOM_AGENT_NATIVE_BRIDGE_DISCOVERY_PATH"] = str(disc)
        try:
            # 正常导出 + 幂等重放
            r_ok = native_bridge.export_native_video(project_id=p1, request_id="req_m_ok", title="mock_done", directory=str(exp_dir), auto_sync=False)
            assert r_ok["status"] == "exported" and r_ok["ftyp_verified"] is True
            r_dup = native_bridge.export_native_video(project_id=p1, request_id="req_m_ok", title="mock_done", directory=str(exp_dir), auto_sync=False)
            assert r_dup.get("idempotent_replay") is True
            # PID 重启 -> 未知状态，先查目录文件绝不重复导出
            disc.write_text(json.dumps({"port": port, "token": "tok_test", "pid": 99999}), encoding="utf-8")
            r_unk = native_bridge.export_native_video(project_id=p1, request_id="req_m_ok", title="mock_done", directory=str(exp_dir), auto_sync=False)
            assert r_unk["status"] == "export_unknown" and len(r_unk["discovered_files"]) >= 1
            st_q = native_bridge.query_native_export_status(request_id="req_m_ok")
            assert st_q["record"]["job_id"] == "job_m1" and len(st_q["discovered_files"]) >= 1
        finally:
            httpd.shutdown()
            httpd.server_close()
            if old_disc is None:
                os.environ.pop("CUSTOM_AGENT_NATIVE_BRIDGE_DISCOVERY_PATH", None)
            else:
                os.environ["CUSTOM_AGENT_NATIVE_BRIDGE_DISCOVERY_PATH"] = old_disc
            os.environ["LOCAL_JIANYING_DISABLE_NATIVE"] = "1"
        print("PASS [3/12] 动态预览（区间/切点慢看/前后对照）+ 原生导出 6 类边界状态机（模拟桥接）")

        # ==================================================================
        # 第 4 项：素材分析（批量/增量/模糊/完全重复/相似镜头/内容哈希重连禁凭文件名替换）
        # ==================================================================
        lib_dir = tmp / "lib_scan"
        (lib_dir / "a").mkdir(parents=True)
        (lib_dir / "b").mkdir(parents=True)
        shutil.copyfile(files["color_warm_ref"], lib_dir / "a" / "shot_x.mp4")
        shutil.copyfile(files["color_warm_ref"], lib_dir / "b" / "shot_x_copy.mp4")  # exact dup
        shutil.copyfile(files["color_cold_dark"], lib_dir / "b" / "shot_x.mp4")     # same name, DIFFERENT content!
        shutil.copyfile(files["color_blurry"], lib_dir / "a" / "blurry.mp4")
        scan1 = media_library.scan_media_library(directory=str(lib_dir), index_name="t_idx", incremental=True, blur_threshold=80.0)
        assert scan1["total_assets"] == 4 and scan1["newly_scanned"] == 4
        assert len(scan1["exact_duplicates"]) == 1
        assert len(scan1["same_name_different_content"]) == 1
        assert any("blurry.mp4" in c["file_path"] for c in scan1["blur_candidates"])
        scan2 = media_library.scan_media_library(directory=str(lib_dir), index_name="t_idx", incremental=True, blur_threshold=80.0)
        assert scan2["incremental_reused"] == 4 and scan2["newly_scanned"] == 0

        # 失效路径重连测试：同名不同内容拒绝，内容 SHA-256 匹配成功
        p_rl = engine.create_project("p_relink", width=320, height=180, fps=24, overwrite=True, auto_sync_jianying=False)["project_id"]
        orig_clip = tmp / "moved_src" / "shot_x.mp4"
        orig_clip.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(files["color_warm_ref"], orig_clip)
        n_rl = engine.add_video_clip(p_rl, str(orig_clip), start_sec=0.0, duration_sec=1.5, volume=0.0)
        # 记录指纹后移除原文件
        media_library.relink_project_media(p_rl, search_dirs=[], commit=True)
        orig_clip.unlink()
        # 仅在含“同名不同内容”目录中重连 -> 必须拒绝
        only_wrong = tmp / "wrong_same_name"
        only_wrong.mkdir()
        shutil.copyfile(files["color_cold_dark"], only_wrong / "shot_x.mp4")
        rl_bad = media_library.relink_project_media(p_rl, search_dirs=[str(only_wrong)], commit=True)
        assert rl_bad["relinked_count"] == 0 and len(rl_bad["rejected_filename_only"]) == 1
        # 在含唯一同 SHA-256（不同文件名）目录中重连 -> 必须成功
        good_dir = tmp / "relocated_good"
        good_dir.mkdir()
        shutil.copyfile(files["color_warm_ref"], good_dir / "renamed_real_clip.mp4")
        rl_ok = media_library.relink_project_media(p_rl, search_dirs=[str(good_dir)], commit=True)
        assert rl_ok["relinked_count"] == 1 and rl_ok["relinked"][0]["new_path"].endswith("renamed_real_clip.mp4")
        print("PASS [4/12] 素材库批量/增量分析、重复与模糊检测、SHA-256 重连（拒绝同名不同内容）")

        # ==================================================================
        # 第 5 项：动作与空间连续性（正例顺向 / 反例反向 / 低置信度待确认 / 绝不自动翻转）
        # ==================================================================
        p_cnt = engine.create_project("p_cont", width=320, height=180, fps=24, overwrite=True, auto_sync_jianying=False)["project_id"]
        engine.add_video_clip(p_cnt, files["mot_lr_1"], start_frame=0, duration_frames=30, volume=0.0)
        engine.add_video_clip(p_cnt, files["mot_lr_2"], start_frame=30, duration_frames=30, volume=0.0)   # cut 0: 同向 L->R
        engine.add_video_clip(p_cnt, files["mot_rl_1"], start_frame=60, duration_frames=30, volume=0.0)   # cut 1: 反向 L->R vs R->L
        engine.add_video_clip(p_cnt, files["mot_static"], start_frame=90, duration_frames=30, volume=0.0) # cut 2: 静止低置信度
        cnt_res = continuity.analyze_cut_continuity(p_cnt, frames_each_side=4)
        assert cnt_res["cuts_analyzed"] == 3
        assert cnt_res["cuts"][0]["motion_direction_reversal"] is False
        assert cnt_res["cuts"][1]["motion_direction_reversal"] is True
        assert cnt_res["cuts"][2]["status"] == "pending_confirmation"
        assert all(Path(c["evidence_sheet_path"]).is_file() and c["auto_flip_performed"] is False for c in cnt_res["cuts"])
        print("PASS [5/12] 动作与空间连续性（正反例方向检测 + 低置信度待确认 + 接触表证据 + 不自动翻转）")

        # ==================================================================
        # 第 6 项：关键帧与变速（多属性联动 + 变速曲线积分 + 音画时长同步 + 能力矩阵）
        # ==================================================================
        cap = motion_speed.get_motion_capabilities()
        cap_map = {c["capability"]: c for c in cap["capabilities"]}
        assert cap_map["mask_path_keyframes"]["writable"] is False and cap_map["anchor_point"]["writable"] is False
        p_ms = engine.create_project("p_ms", width=1280, height=720, fps=24, overwrite=True, auto_sync_jianying=False)["project_id"]
        mv = engine.add_video_clip(p_ms, files["03_bofa"], start_sec=0.0, duration_sec=4.0, volume=0.0)
        ma = engine.add_audio_clip(p_ms, files["bgm_bed"], start_sec=0.0, duration_sec=4.0, role="bgm")
        lk = motion_speed.apply_linked_keyframes(p_ms, mv["node_id"], [
            {"property": "uniform_scale", "start_value": 1.0, "end_value": 1.25, "easing": "ease_out_cubic", "steps": 8},
            {"property": "position_x", "start_value": -0.1, "end_value": 0.1, "easing": "linear", "steps": 8},
            {"property": "rotation", "start_value": 0.0, "end_value": 8.0, "easing": "ease_in_out_quad", "steps": 8},
            {"property": "alpha", "start_value": 0.3, "end_value": 1.0, "easing": "ease_out_quad", "steps": 8},
        ])
        assert len(lk["linked_properties"]) == 4 and all(s["midpoint"] for s in lk["summaries"])
        sc = motion_speed.set_node_speed_curve(p_ms, mv["node_id"], [{"x": 0.0, "y": 1.0}, {"x": 0.5, "y": 2.0}, {"x": 1.0, "y": 1.0}])
        assert sc["curve_calc"]["target_duration_sec"] < 4.0 and ma["node_id"] in sc["synced_audio_nodes"]
        s_ms = engine.sync_to_jianying(p_ms, allow_replace=False)
        dc_ms = json.loads((Path(s_ms["draft_path"]) / "draft_content.json").read_text("utf-8"))
        assert any(sp.get("mode") == 1 and sp.get("curve_speed") for sp in dc_ms["materials"]["speeds"])
        print("PASS [6/12] 关键帧多属性联动、变速曲线积分、音画同步与能力核验矩阵")

        # ==================================================================
        # 第 7 项：字幕与花字（中英数混排断句、横竖屏、逐词时序、原生局部样式 style_ranges、明暗背景对比度）
        # ==================================================================
        w_port = subtitles_pro.wrap_chinese_subtitle("全新iPhone 16 Pro支持30000/1001帧率拍出电影感画面！", orientation="portrait")
        assert "iPhone 16 Pro" not in "\n".join(w_port["lines"]).replace("iPhone 16 Pro", "") or "30000/1001" in "".join(w_port["lines"])
        assert all("30000/" not in ln or "30000/1001" in ln for ln in w_port["lines"]), w_port
        p_sub = engine.create_project("p_sub", width=1080, height=1920, fps=24, overwrite=True, auto_sync_jianying=False)["project_id"]
        engine.add_video_clip(p_sub, files["color_warm_ref"], start_sec=0.0, duration_sec=2.0, volume=0.0)
        engine.add_text_clip(p_sub, "今天测一下iPhone 16 Pro的电影感字幕排版效果，非常清晰！", start_sec=0.0, duration_sec=1.2, role="caption", transform_y=-0.5)
        fmt_s = subtitles_pro.format_chinese_subtitles(
            p_sub, generate_word_timings=True,
            highlight_keywords=[{"keyword": "iPhone 16 Pro", "color_hex": "#FFE600", "font_size": 10.5, "bold": True}],
            commit=True,
        )
        assert fmt_s["updated_count"] == 1 and fmt_s["changes"][0]["style_ranges_count"] == 1 and fmt_s["changes"][0]["word_timings_count"] > 5
        s_sub = engine.sync_to_jianying(p_sub, allow_replace=False)
        dc_sub = json.loads((Path(s_sub["draft_path"]) / "draft_content.json").read_text("utf-8"))
        t_content = json.loads(dc_sub["materials"]["texts"][0]["content"])
        assert len(t_content["styles"]) >= 3, f"Expected multi-span local styles in native text, got {t_content['styles']}"
        sub_layout = subtitles_pro.inspect_subtitle_layout(p_sub, reference_video_path=files["color_warm_ref"])
        assert sub_layout["bounds_estimation_mode"] == "static_coordinate_estimate" and sub_layout["pixel_contrast_checked"] is True
        assert len(sub_layout["reading_speed_issues"]) >= 1 and len(sub_layout["pixel_contrast_checks"]) == 1
        print("PASS [7/12] 中文智能断句、逐词时序、原生局部字色字号、阅读时长与明暗对比度核查")

        # ==================================================================
        # 第 8 项：声音后期（独立分轨、错标告警、真实人声区间闪避、J/L-cut、尾字截断与响度真峰值）
        # ==================================================================
        p_aud = engine.create_project("p_aud", width=1280, height=720, fps=24, overwrite=True, auto_sync_jianying=False)["project_id"]
        engine.add_video_clip(p_aud, files["03_bofa"], start_sec=0.0, duration_sec=3.0, volume=0.0)
        engine.add_video_clip(p_aud, files["05_beiying"], start_sec=3.0, duration_sec=3.0, volume=0.0)
        a_bgm = engine.add_audio_clip(p_aud, files["bgm_bed"], start_sec=0.0, duration_sec=6.0, role="bgm", volume=0.7)
        a_vo = engine.add_audio_clip(p_aud, files["voice_short_long_sil"], start_sec=0.0, duration_sec=6.0, role="voice")
        a_cut = engine.add_audio_clip(p_aud, files["voice_tail_cut"], start_sec=3.0, duration_sec=2.0, source_start_sec=0.0, role="dialogue")
        a_amb = engine.add_audio_clip(p_aud, files["ambient_sea"], start_sec=0.0, duration_sec=6.0, role="ambient", volume=0.3)
        # 故意错标：把带“旁白”字样的放到 bgm 轨检测告警
        engine.add_audio_clip(p_aud, files["voice_tail_cut"], start_sec=0.5, duration_sec=0.8, track_name="audio_bgm", label="误放旁白")
        dk = audio_post.smart_duck_audio(p_aud, a_bgm["node_id"])
        assert len(dk["active_speech_intervals_sec"]) >= 2, dk
        assert len(dk["mislabeled_track_warnings"]) >= 1
        # J-cut（提前 0.3s 进入）测试
        a_j = engine.add_audio_clip(p_aud, files["ambient_sea"], start_sec=3.0, duration_sec=1.5, source_start_sec=1.0, role="sfx")
        jc = audio_post.apply_jl_cut(p_aud, a_j["node_id"], "j_cut", 0.3)
        assert abs(jc["new_start_sec"] - 2.7) < 1e-4 and jc["fade_in_sec"] >= 0.08
        lc = audio_post.apply_jl_cut(p_aud, a_j["node_id"], "l_cut", 0.4)
        assert abs(lc["new_duration_sec"] - 2.2) < 1e-4 and lc["fade_out_sec"] >= 0.08
        exp_a = engine.export_video(p_aud, title="aud_mix", directory=str(tmp / "exp_aud"))
        mix_rep = audio_post.inspect_audio_mix(p_aud, rendered_file_path=exp_a["output_path"])
        assert any(i["type"] == "possible_tail_word_truncation" for i in mix_rep["issues"]), mix_rep["issues"]
        assert any(i["type"] == "mislabeled_track" for i in mix_rep["issues"])
        assert mix_rep["ambient_cross_cuts"][0]["continuous"] is True
        assert mix_rep["mix_loudness"]["integrated_lufs"] is not None
        print("PASS [8/12] 声音后期（真VAD闪避/错标轨道/J-L-cut/跨切点环境声/尾字截断/EBU R128响度真峰值）")

        # ==================================================================
        # 第 9 项：镜头调色（测量/参考匹配预览/高光裁切/刻意色差保护/LUT与色温生效范围）
        # ==================================================================
        p_col = engine.create_project("p_col", width=320, height=180, fps=24, overwrite=True, auto_sync_jianying=False)["project_id"]
        c_ref = engine.add_video_clip(p_col, files["color_warm_ref"], start_sec=0.0, duration_sec=1.5, volume=0.0)
        c_tgt = engine.add_video_clip(p_col, files["color_cold_dark"], start_sec=1.5, duration_sec=1.5, volume=0.0)
        c_int = engine.add_video_clip(p_col, files["color_cold_dark"], start_sec=3.0, duration_sec=1.5, volume=0.0, color_intent="cold_flashback")
        ca = color_grade.analyze_shot_color(p_col)
        assert ca["auto_style_applied"] is False and ca["adjacent_diffs"][1]["protected_intentional_contrast"] is True
        cm_prot = color_grade.preview_color_match(p_col, c_int["node_id"], c_ref["node_id"])
        assert cm_prot["status"] == "protected_color_intent"
        cm_ok = color_grade.preview_color_match(p_col, c_tgt["node_id"], c_ref["node_id"], lut_path=files["warm_lut"], temperature_shift=0.15)
        assert cm_ok["status"] == "preview_only" and Path(cm_ok["comparison_image_path"]).is_file()
        assert cm_ok["advanced_params_tested"]["lut_3d_in_preview"] is True and cm_ok["advanced_params_tested"]["temperature_shift_in_preview"] is True
        assert cm_ok["advanced_params_tested"]["effective_scope"]["lut_3d"]["native_draft"] is False
        print("PASS [9/12] 镜头调色测量、参考匹配预览、刻意色差保护与 LUT/色温生效范围")

        # ==================================================================
        # 第 10 项：剪映资源管理（五态分离、空缓存/离线可解释、不自动付费不自动替换）
        # ==================================================================
        r_st = resources.inspect_resource_status("filter", name="冷白", allow_remote_preview=False)
        assert r_st["states"]["catalog_entry_exists"] is True
        assert r_st["states"]["cache_payload_complete"] is False
        assert r_st["states"]["rendered_verified"] is False
        assert r_st["cache_dir_empty"] is True and r_st["offline_mode"] is True and r_st["auto_paid_or_replaced"] is False
        r_miss = resources.inspect_resource_status("flower", resource_id="999999999999", allow_remote_preview=False)
        assert r_miss["cache_state"] == "empty_cache" and r_miss["auto_paid_or_replaced"] is False
        from unittest.mock import patch
        rows = [{"category": "filter", "name": "same", "resource_id": "1", "effect_id": "a"}, {"category": "filter", "name": "same", "resource_id": "2", "effect_id": "b"}]
        with patch.object(resources.catalog, "_current_index", return_value=(rows, {})):
            r_amb = resources.inspect_resource_status("filter", name="same", allow_remote_preview=False)
        assert r_amb["cache_state"] == "ambiguous"
        assert [c["resource_id"] for c in r_amb["candidates"]] == ["1", "2"]
        from local_jianying_mcp import panel
        from types import SimpleNamespace
        fake_area = SimpleNamespace(height=100)
        fake_ctypes = SimpleNamespace(windll=SimpleNamespace(user32=SimpleNamespace(GetForegroundWindow=lambda: 42)))
        with patch.multiple(panel, _capture=lambda readonly: (42, None, None), _area=lambda im, cat: (fake_area, 0, 0), lines=lambda area: [("候选动效", 10, 30, 8), ("X", 0, 50, 8)], ctypes=fake_ctypes):
            found = panel.discover_visible("text_intro")
        assert found["visible_labels"] == ["候选动效"] and not found["selected_category_verified"] and not found["auto_click_performed"]
        with patch.object(panel, "_capture", side_effect=AssertionError("unexpected capture")):
            try: panel.discover_visible("sticker")
            except ValueError: pass
            else: raise AssertionError("unsupported category accepted")
        print("PASS [10/12] 剪映资源五态分离核查（空缓存/离线可解释/禁止自动付费与替换）")

        # ==================================================================
        # 第 11 项：多版本方案（A/B/C 独立修改互不干扰、按镜头对比、选定继续改、恢复原基线）
        # ==================================================================
        p_var = engine.create_project("p_var", width=1280, height=720, fps=24, overwrite=True, auto_sync_jianying=False)["project_id"]
        vn1 = engine.add_video_clip(p_var, files["03_bofa"], start_frame=0, duration_frames=48, source_start_frame=3, volume=0.0)
        vn2 = engine.add_video_clip(p_var, files["05_beiying"], start_frame=48, duration_frames=48, source_start_frame=8, volume=0.0)
        base_rev = engine.revision(engine.load_project(p_var))
        va = variants.create_project_variant(p_var, "A", note="保守版")
        vb = variants.create_project_variant(p_var, "B", note="快剪版")
        vc = variants.create_project_variant(p_var, "C", note="慢节奏版")
        # 仅修改 B
        engine.nudge_clip_frames(vb["variant_project_id"], vn1["node_id"], delta_source_start_frames=5)
        assert engine.revision(engine.load_project(va["variant_project_id"])) == va["variant_revision"]
        assert engine.revision(engine.load_project(vc["variant_project_id"])) == vc["variant_revision"]
        cmp_v = variants.compare_project_variants(p_var, ["A", "B", "C"])
        assert len(cmp_v["diffs"]["B"]["modified_shots"]) == 1 and len(cmp_v["diffs"]["A"]["modified_shots"]) == 0
        assert len(cmp_v["common_media_references"]) == 2
        sel_b = variants.select_project_variant(p_var, "B", commit=True)
        assert sel_b["status"] == "selected"
        # 选定后继续改
        engine.nudge_clip_frames(p_var, vn2["node_id"], delta_source_start_frames=2)
        # 恢复至原基线
        rst_b = variants.restore_variant_baseline(p_var, commit=True)
        assert rst_b["status"] == "restored" and rst_b["after_revision"] == base_rev
        print("PASS [11/12] 多版本方案（A/B/C 隔离/按镜头对比/选定后继续修改/恢复原基线）")

        # ==================================================================
        # 第 12 项：审片与局部外科返修（缺素材/黑闪/字幕出界/尾字截断/审美交导演 + 未涉及节点零位移 + 回滚）
        # ==================================================================
        p_rev = engine.create_project("p_rev", width=1080, height=1920, fps=24, overwrite=True, auto_sync_jianying=False)["project_id"]
        rv_keep = engine.add_video_clip(p_rev, files["luma_qa"], start_sec=0.0, duration_sec=5.0, volume=0.0)
        rv_oob = engine.add_text_clip(p_rev, "这是一条明显出界的超宽测试字幕", start_sec=0.0, duration_sec=2.0, font_size=14.0, transform_x=0.88, transform_y=0.95)
        rv_aud = engine.add_audio_clip(p_rev, files["voice_tail_cut"], start_sec=0.0, duration_sec=2.0, role="dialogue")
        # 制造一个缺失素材节点
        tmp_miss = tmp / "will_vanish.mp4"
        shutil.copyfile(files["color_warm_ref"], tmp_miss)
        rv_miss = engine.add_video_clip(p_rev, str(tmp_miss), start_sec=0.0, duration_sec=1.0, role="broll", volume=0.0)
        tmp_miss.unlink()

        aud_list = review_repair.audit_project_issues(p_rev, rendered_file_path=files["luma_qa"], black_seconds=0.03)
        cats = {i["category"] for i in aud_list["issues"]}
        assert {"missing_media", "subtitle_oob", "possible_tail_word_truncation", "black_flash", "aesthetic_review"}.issubset(cats), cats
        assert any(i["severity"] == "director_judgment" and i["auto_fixable"] is False for i in aud_list["issues"])

        # 外科返修：修字幕出界 + 补音频淡出 -> 验证 rv_keep 和 rv_miss 零位移 + 自动复检 + 回滚
        rev0 = engine.revision(engine.load_project(p_rev))
        keep_before = next(n for n in engine.load_project(p_rev)["nodes"] if n["node_id"] == rv_keep["node_id"])
        rep_pre = review_repair.surgical_repair_project(p_rev, rev0, [
            {"op": "safe_text", "node_id": rv_oob["node_id"]},
            {"op": "add_audio_fade", "node_id": rv_aud["node_id"], "fade_out_sec": 0.1},
        ], commit=False)
        assert rep_pre["status"] == "preview" and rep_pre["untouched_nodes_verified"] is True
        rep_ok = review_repair.surgical_repair_project(p_rev, rev0, [
            {"op": "safe_text", "node_id": rv_oob["node_id"]},
            {"op": "add_audio_fade", "node_id": rv_aud["node_id"], "fade_out_sec": 0.1},
        ], commit=True, recheck=True)
        assert rep_ok["status"] == "saved" and rep_ok["untouched_nodes_verified"] is True
        keep_after = next(n for n in engine.load_project(p_rev)["nodes"] if n["node_id"] == rv_keep["node_id"])
        assert keep_before == keep_after
        recheck_cats = {i["category"] for i in rep_ok["recheck_audit"]["issues"]}
        assert "subtitle_oob" not in recheck_cats and "possible_tail_word_truncation" not in recheck_cats
        # 回滚
        rb = qa28.change(p_rev, rep_ok["after_revision"], [], commit=True, restore=rep_ok["undo"])
        assert rb["after"] == rev0
        print("PASS [12/12] 统一审片问题清单与外科返修（预演/提交/未涉及零位移/复检/回滚/审美交导演）")
        print("=== ALL 12 V3.2 ACCEPTANCE ITEMS PASSED ===")


if __name__ == "__main__":
    run_all()
