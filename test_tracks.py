import os,tempfile,json,subprocess
from pathlib import Path
if __name__=="__main__":
 with tempfile.TemporaryDirectory() as tmp:
    os.environ["LOCAL_JIANYING_HOME"]=tmp
    os.environ["LOCAL_JIANYING_DRAFTS_DIR"]=tmp
    import server,engine
    from local_jianying_mcp import tracks
    src=str(Path(tmp)/'check.mp4')
    subprocess.run([engine.get_ffmpeg_path(),'-loglevel','error','-f','lavfi','-i','color=c=blue:s=320x180:r=30:d=2','-f','lavfi','-i','anullsrc=r=48000:cl=stereo','-t','2','-c:a','aac',src],check=True)
    wav=str(Path(tmp)/'audio.wav')
    subprocess.run([engine.get_ffmpeg_path(),'-v','error','-i',src,'-vn',wav],check=True)
    server.create_project('tracktest')
    def clip(role,start=0):return dict(file_path=wav if role in ("bgm","sfx","voice") else src,role=role,duration_sec=1,start_sec=start)
    plan=dict(video_clips=[clip("broll"),clip("main"),clip("main",1)],audio_clips=[clip("bgm"),clip("sfx"),clip("voice")],text_clips=[dict(text=r,start_sec=0,duration_sec=1,role=r) for r in ["title","subtitle","caption","title"]])
    out=json.loads(server.apply_edit_plan('tracktest',plan))
    path=Path(out['sync_result']['draft_path'])/'draft_content.json'
    d=json.loads(path.read_text('utf8'))
    labels=[t['name'] for t in d['tracks']]
    print(labels)
    assert len(labels)==9 and labels[0]=='画面 · 主画面' and '文字 · 主标题 #2' in labels and len(d['tracks'][0]['segments'])==2
    assert not d.get("group_container") and not d["materials"]["drafts"]
    assert len({s['id'] for t in d['tracks'] for s in t['segments']})==10
    d['group_container']={'groups':['test']}
    path.write_text(json.dumps(d),'utf8')
    try:tracks.verify(path,engine.load_project('tracktest')['nodes'])
    except ValueError as e:assert '分组' in str(e)
    else:raise AssertionError()
    print('PASS labelled tracks, overlap, individual clips, group guard')
