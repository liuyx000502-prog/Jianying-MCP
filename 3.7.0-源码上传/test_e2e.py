"""v2 端到端自测脚本：覆盖滤镜、画面特效、蒙版、背景填充、视频动画、文字衬底/阴影/动画、BGM 自动闪避与草稿编译。"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import engine


def main() -> None:
    ffmpeg = engine.get_ffmpeg_path()
    assert ffmpeg, "未找到 ffmpeg"

    tmp_dir = Path(tempfile.mkdtemp(prefix="local_jy_v2_test_"))
    drafts_tmp = tmp_dir / "drafts"
    drafts_tmp.mkdir(parents=True, exist_ok=True)
    proj_id = "_e2e_v2_" + tmp_dir.name

    try:
        vid1 = tmp_dir / "clip1.mp4"
        vid2 = tmp_dir / "clip2.mp4"
        voice = tmp_dir / "voice.wav"
        bgm = tmp_dir / "bgm.wav"
        subprocess.run(
            [ffmpeg, "-y", "-f", "lavfi", "-i", "color=c=0x1E88E5:s=720x1280:r=30:d=2.5", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(vid1)],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [ffmpeg, "-y", "-f", "lavfi", "-i", "color=c=0x43A047:s=720x1280:r=30:d=2.5", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(vid2)],
            check=True,
            capture_output=True,
        )
        subprocess.run([ffmpeg, "-y", "-f", "lavfi", "-i", "sine=frequency=520:duration=2.0", str(voice)], check=True, capture_output=True)
        subprocess.run([ffmpeg, "-y", "-f", "lavfi", "-i", "sine=frequency=330:duration=4.5", str(bgm)], check=True, capture_output=True)

        # 1. 验证资产枚举查询
        assert engine.list_jianying_assets("mask")["total_matched"] == 6
        assert engine.list_jianying_assets("filter", keyword="Lofi")["total_matched"] >= 1

        # 2. 创建工程
        engine.create_project(proj_id, width=1080, height=1920, fps=30, overwrite=True, auto_sync_jianying=False)

        # 3. 添加带全套精剪效果的视频片段
        engine.add_video_clip(
            proj_id,
            str(vid1),
            transition_name="叠加",
            intro_animation="动感放大",
            intro_duration_sec=0.4,
            filter_name="Lofi_II",
            filter_intensity=65.0,
            effects=[{"name": "CCD闪光", "kind": "scene"}],
            mask={"type": "线性", "center_x": 0.0, "center_y": 0.0, "size": 0.5, "feather": 10.0},
            background_filling={"fill_type": "blur", "blur": 0.0625},
            keyframes=[{"property": "uniform_scale", "time_offset_sec": 0.0, "value": 1.0}, {"property": "uniform_scale", "time_offset_sec": 2.0, "value": 1.08}],
        )
        engine.add_video_clip(proj_id, str(vid2), outro_animation="向下滑动", outro_duration_sec=0.4)

        # 4. 添加人声 + BGM 并跑自动闪避
        engine.add_audio_clip(proj_id, str(voice), start_sec=0.5, duration_sec=2.0, volume=1.0, track_name="audio_voice")
        bgm_node = engine.add_audio_clip(proj_id, str(bgm), start_sec=0.0, duration_sec=4.5, volume=0.6, fade_in_sec=0.3, fade_out_sec=0.5, track_name="audio_bgm")
        duck_res = engine.auto_duck_bgm(proj_id, bgm_node["node_id"], voice_track_name="audio_voice", normal_volume=0.6, duck_volume=0.18, ramp_sec=0.2)
        assert duck_res["keyframes_count"] >= 4

        # 5. 添加带衬底/阴影/动画的剪映花字
        engine.add_text_clip(
            proj_id,
            "导演级零积分精剪 v2 验收",
            start_sec=0.2,
            duration_sec=3.5,
            font_name="A1明朝",
            font_size=9.5,
            color_hex="#FFE600",
            bold=True,
            background={"color": "#111111", "alpha": 0.85, "round_radius": 0.25},
            shadow={"alpha": 0.7, "color_hex": "#000000", "diffuse": 12.0, "distance": 4.0},
            intro_animation="右上弹入",
            intro_duration_sec=0.3,
            outro_animation="向下擦除",
            outro_duration_sec=0.3,
        )

        # 6. 编译同步到临时剪映草稿目录并校验 0 警告
        sync_res = engine.sync_to_jianying(proj_id, drafts_dir=str(drafts_tmp), allow_replace=False)
        assert sync_res["draft_content_exists"] and sync_res["draft_content_bytes"] > 1000
        assert sync_res["warnings"] == [], f"存在未匹配警告: {sync_res['warnings']}"
        dc_json = json.loads((Path(sync_res["draft_path"]) / "draft_content.json").read_text(encoding="utf-8"))

        print(
            "E2E_V2_PASSED:",
            json.dumps(
                {
                    "draft_bytes": sync_res["draft_content_bytes"],
                    "tracks": len(dc_json.get("tracks", [])),
                    "bgm_duck_keyframes": duck_res["keyframes_count"],
                    "warnings": sync_res["warnings"],
                },
                ensure_ascii=False,
            ),
        )
    finally:
        pf = engine._project_file(proj_id)
        if pf.exists():
            pf.unlink()
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
