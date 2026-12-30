import tempfile, os, subprocess,json
from pathlib import Path
with tempfile.TemporaryDirectory() as tmp:
    os.environ.update(LOCAL_JIANYING_HOME=tmp,LOCAL_JIANYING_DRAFTS_DIR=tmp,LOCAL_JIANYING_CACHE_DIR=str(Path(tmp)/"cache"))
    import server as S
    from local_jianying_mcp import engine as E,qa28
    f=str(Path(tmp)/'qa.mp4')
    subprocess.run([E.get_ffmpeg_path(),'-v','error','-f','lavfi','-i','color=c=black:s=320x180:r=25:d=2','-itsoffset','0.3','-f','lavfi','-i','sine=frequency=220:duration=1.7','-c:v','libx264','-c:a','aac',f],check=True)
    k='qa28'
    E.create_project(k,320,180,25,auto_sync_jianying=False)
    E.add_video_clip(k,f,duration_sec=2)
    E.add_text_clip(k,'字幕',0,1,transform_y=.99)
    E.add_text_clip(k,'字幕二',0,1,track_name='other',transform_y=.99)
    p=E.load_project(k); rev=E.revision(p); vid,txt,_=[n['node_id'] for n in p['nodes']]
    q=json.loads(S.production_preflight(k))
    assert {x['type'] for x in q['layout_estimates']} >= {'safe_area','possible_text_overlap'}
    ops=[dict(op='safe_text',node_id=txt),dict(op='frame',node_id=vid,points=[dict(t=0,zoom=1,x=.5,y=.5),dict(t=2,zoom=1.5,x=.7,y=.4)])]
    dry=json.loads(S.repair_project(k,rev,ops))
    assert E.revision(E.load_project(k))==rev and dry['after']!=rev
    edit=json.loads(S.repair_project(k,rev,ops,True))
    assert len(E.load_project(k)['nodes'][0]['keyframes'])==6
    try:E.save_project(p)
    except ValueError:pass
    else:raise AssertionError('stale write')
    assert E.revision(E.load_project(k))==edit['after']
    E.sync_to_jianying(k,allow_replace=False)
    undo=json.loads(S.restore_revision(k,edit['after'],edit['undo'],True))
    assert undo['after']==rev
    scan=json.loads(S.inspect_delivery(k,f))['scan']
    print(scan)
    assert {'freeze','black','audio_video_start'}<={a['type'] for a in scan['alerts']}
    page=S.effect_evidence(k,f,vid,f)
    assert page[1].mime_type=='image/jpeg' and max(json.loads(page[0].text)['mean_absolute_rgb_difference'])==0
    print('PASS 2.8.0')


