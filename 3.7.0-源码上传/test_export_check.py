import tempfile, os, json, subprocess
from pathlib import Path

if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as d:
        os.environ["LOCAL_JIANYING_HOME"] = d
        os.environ["LOCAL_JIANYING_DRAFTS_DIR"] = d
        import engine, server
        f = Path(d) / "sample.mp4"
        subprocess.run([engine.get_ffmpeg_path(), "-v", "error", "-f","lavfi","-i","testsrc2=s=320x180:r=30:d=2",
                        "-f","lavfi","-i","sine=frequency=440:duration=2,volume=enable='gte(t,1)':volume=0","-c:v","libx264","-c:a","aac",str(f)],check=True)
        engine.create_project("qc",320,180,30,auto_sync_jianying=False)
        engine.add_video_clip("qc",str(f),speed=2,duration_sec=1)
        engine.add_audio_clip("qc",str(f),speed=2,duration_sec=1,track_name="voice")
        engine.add_text_clip("qc","中文\n测试",0.125,0.625,track_name="字幕")
        sub=json.loads(server.export_subtitles("qc","字幕"))
        s=Path(sub["output_path"]).read_text("utf-8-sig")
        assert "00:00:00,125 --> 00:00:00,750" in s and "中文\n测试" in s
        assert json.loads(server.export_subtitles("qc","字幕"))["output_path"]!=sub["output_path"]
        a=engine.export_video("qc")
        b=engine.export_video("qc")
        assert a["output_path"]!=b["output_path"] and Path(a["output_path"]).exists()
        assert json.loads(server.verify_export("qc",a["output_path"],full_decode=True))["passed"]
        assert not json.loads(server.verify_export("qc",a["output_path"],fps=60))["passed"]
        import array
        samples=array.array("h",subprocess.check_output([engine.get_ffmpeg_path(),"-v","error","-i",a["output_path"],"-vn","-ar","8000","-ac","1","-f","s16le","-"]))
        assert max(map(abs,samples[800:2800]))>500 and max(map(abs,samples[5400:7400]))<100
        print("PASS 2x audio timing")
        silent=Path(d)/"silent.mp4"
        subprocess.run([engine.get_ffmpeg_path(),"-v","error","-i",a["output_path"],"-an","-c:v","copy",str(silent)],check=True)
        assert "缺少音轨" in json.loads(server.verify_export("qc",str(silent)))["errors"]
        x,y=[engine.preview_frames("qc",count=2) for _ in range(2)]
        assert x["snapshot_id"]!=y["snapshot_id"] and x["revision"]==y["revision"]
        assert len(x["omitted_nodes"])==1 and all(Path(i["image_path"]).stat().st_size for i in x["frames"]+y["frames"])
        print("PASS SRT, versioning, full decode, FPS, missing audio, isolated snapshots",a["actual_duration_sec"])
