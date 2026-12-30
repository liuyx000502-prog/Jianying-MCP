"""剪映 12 原生客户端实机终验脚本（含中文局部样式、画中画、转场、音频与帧准确度复核）。

注意：
- 本脚本默认需要显式传入 `--drafts-dir`（指向本机剪映专业版已索引的草稿目录）和 `--out-dir`；
- 仅新建带随机后缀的独立试样草稿 `v32_live_verify_<rand>`，绝不覆盖或修改用户任何已有草稿；
- 可选 `--cleanup-draft` 在导出与核验完成后自动删除临时试样草稿。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))


def main() -> int:
    ap = argparse.ArgumentParser(description="Local Jianying MCP V3.2 实机客户端原生导出验收脚本")
    ap.add_argument("--drafts-dir", required=True, help="剪映专业版实际索引的草稿箱目录（新建独立随机草稿，不碰旧草稿）")
    ap.add_argument("--out-dir", required=True, help="实机导出成片与核验报告输出目录")
    ap.add_argument("--cleanup-draft", action="store_true", help="验证完成后清理新建的临时试样草稿")
    args = ap.parse_args()

    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    drafts_dir = Path(args.drafts_dir).resolve()
    if not drafts_dir.is_dir():
        raise FileNotFoundError(f"草稿目录不存在: {drafts_dir}")

    with tempfile.TemporaryDirectory(prefix="jy_v32_live_") as tmp_s:
        tmp = Path(tmp_s)
        os.environ["LOCAL_JIANYING_HOME"] = str(tmp / "home")
        os.environ["LOCAL_JIANYING_DRAFTS_DIR"] = str(drafts_dir)
        os.environ.pop("LOCAL_JIANYING_DISABLE_NATIVE", None)

        import generate_v32_test_media as gen
        from local_jianying_mcp import engine, native_bridge, qa28

        media = tmp / "media"
        c1 = gen.encode_numbered_clip(media / "c1_24.mp4", 1, "c1", 96, "24", 1280, 720, with_audio=False)
        c2 = gen.encode_numbered_clip(media / "c2_24.mp4", 7, "c2", 96, "24", 1280, 720, with_audio=False)
        pip = gen.make_color_clip(media / "pip.mp4", (220, 60, 60), (255, 220, 60), 96, 24)
        aud = gen.make_wav(media / "tone.wav", [(4.0, 440, 0.3)])

        tag = f"v32_live_verify_{uuid.uuid4().hex[:6]}"
        pid = engine.create_project(tag, width=1280, height=720, fps=24, overwrite=True, auto_sync_jianying=False)["project_id"]
        engine.add_video_clip(pid, str(c1), start_frame=0, duration_frames=48, source_start_frame=10, transition_name="叠化", transition_duration_sec=0.5, volume=0.0)
        engine.add_video_clip(pid, str(c2), start_frame=48, duration_frames=48, source_start_frame=4, volume=0.0)
        engine.add_video_clip(pid, str(pip), start_frame=12, duration_frames=60, role="pip", scale_x=0.35, scale_y=0.35, transform_x=0.5, transform_y=0.35, volume=0.0)
        engine.add_text_clip(
            pid, "实机原生测试：局部高亮中文与123", start_sec=0.2, duration_sec=3.4,
            role="title", font_size=10.0, color_hex="#FFFFFF", transform_y=-0.45,
            style_ranges=[{"start": 7, "end": 11, "color_hex": "#FFE600", "font_size": 13.0, "bold": True}],
        )
        engine.add_audio_clip(pid, str(aud), start_sec=0.0, duration_sec=4.0, role="bgm", volume=0.7)

        sync_res = engine.sync_to_jianying(pid, draft_name=tag, drafts_dir=str(drafts_dir), allow_replace=False)
        dp = Path(sync_res["draft_path"])
        try:
            exp = native_bridge.export_native_video(
                draft_path=str(dp),
                request_id=f"req_{tag}",
                title=tag,
                directory=str(out_dir),
                resolution="720P",
                fmt="MP4",
                frame_rate=24,
                mode="session",
                wait_timeout_sec=120.0,
                auto_sync=False,
            )
            exp = qa28.validate_native(exp)
            report: dict = {"sync": sync_res, "export": exp}
            if exp.get("status") == "exported" and exp.get("output_path"):
                mp4 = Path(exp["output_path"])
                meta = engine.inspect_media(str(mp4))
                qa = qa28.inspect_output(engine.load_project(pid), str(mp4), freeze=2.0, black=0.04, tolerance=0.15)
                ev_bytes, ev_meta = qa28.evidence(engine.load_project(pid), str(mp4), engine.load_project(pid)["nodes"][0]["node_id"], None)
                ev_img = out_dir / f"{tag}_head_mid_tail.jpg"
                ev_img.write_bytes(ev_bytes)
                report.update(media_meta=meta, delivery_qa=qa, evidence_image=str(ev_img), evidence_meta=ev_meta)
            rep_file = out_dir / f"{tag}_report.json"
            rep_file.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            print(json.dumps({"status": exp.get("status"), "report": str(rep_file), "output_path": exp.get("output_path")}, ensure_ascii=False))
            return 0 if exp.get("status") == "exported" else 2
        finally:
            if args.cleanup_draft and dp.is_dir():
                shutil.rmtree(dp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
