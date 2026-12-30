import os,sys,tempfile,json,copy
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parent/'src'))
with tempfile.TemporaryDirectory() as t:
    root=Path(t)
    drafts=root/'drafts'
    drafts.mkdir()
    os.environ.update(LOCAL_JIANYING_HOME=t,LOCAL_JIANYING_CACHE_DIR=str(root/'cache'),LOCAL_JIANYING_DRAFTS_DIR=str(drafts))
    from local_jianying_mcp import engine as e,sync_guard as sg,server
    assert e.PROJECTS_DIR.parent==root
    def init(k):
        e.create_project(k,auto_sync_jianying=False)
        return e.add_text_clip(k,'A',start_sec=0,duration_sec=2)['node_id']
    def stop(fn):
        try:fn()
        except (OSError,ValueError):return
        raise AssertionError('expected failure')
    for k in ['baseline_error','silent','save_missing','after_write']:
        init(k)
        pf=e._project_file(k)
        original=pf.read_bytes()
        def after(*a,**kw):
            real(*a,**kw)
            raise OSError('after')
        real=sg.record_sync_baseline
        fault={'baseline_error':OSError('blocked'),'silent':None,'after_write':after,'save_missing':None}[k]
        with patch.object(*((e,'save_project') if k=='save_missing' else (sg,'record_sync_baseline')),side_effect=fault,return_value=None):
            stop(lambda:e.sync_to_jianying(k))
        assert pf.read_bytes()==original and not sg._baseline_file(k).exists() and not list(drafts.iterdir())
        print('PASS',k)
    k='layout'
    n=init(k)
    path=Path(e.sync_to_jianying(k)['draft_path'])/'draft_content.json'
    old=path.read_bytes()
    e.update_node(k,n,{'text':'B'})
    def commit(p):
        return sg.commit_draft_sync(k,p['project_revision'],p['expected_draft_hash'],commit=True)
    def state():
        return [f.read_bytes() for f in (path,e._project_file(k),sg._baseline_file(k))]
    for reason in ['track_renamed','track_deleted','track_replaced','track_added','ambiguous_track_id','track_type_changed','track_membership_changed']:
        a=json.loads(old);tr=a['tracks'];r=tr[0]
        if reason=='track_renamed':r['name']='hand'
        if reason=='track_deleted':tr.clear()
        if reason=='track_replaced':r['id']='other'
        if reason=='track_added':tr.append(dict(r,id='addon',segments=[]))
        if reason=='ambiguous_track_id':tr.append(dict(r,segments=[]))
        if reason=='track_type_changed':r['type']='video'
        if reason=='track_membership_changed':tr.append(dict(r,id='other'));r['segments']=[]
        path.write_bytes(json.dumps(a).encode())
        before=state()
        p=json.loads(server.sync_to_jianying(k))
        assert not p['committed'] and reason in [v['reason'] for v in p['track_changes']],p
        if reason!='track_added':assert commit(p)['status']=='conflict_stopped'
        assert state()==before and len(list(drafts.iterdir()))==1
        print('PASS',reason)
    path.write_bytes(old)
    p=sg.preview_draft_sync(k)
    before=state()
    with patch.object(sg,'_verify',side_effect=OSError('after publish')):stop(lambda:commit(p))
    assert before==state()
    print('PASS post_publish_rollback')
    real_replace=Path.replace
    for f in [sg._baseline_file(k),path]:
        with patch.object(Path,'replace',lambda self,target:None if target==f else real_replace(self,target)):
            stop(lambda:commit(p))
        assert before==state()
        print('PASS silent_drop',f.suffix)
    path.write_bytes(old+b' ')
    stop(lambda:commit(p))
    print('PASS stale_preview')
    k='film'
    media=sys.argv[1]
    e.create_project(k,auto_sync_jianying=False)
    e.add_video_clip(k,media,duration_sec=2)
    import subprocess
    wav=str(root/'sound.wav')
    subprocess.run([e.get_ffmpeg_path(),'-v','error','-i',media,'-vn','-t','2.5',wav],check=True)
    e.add_audio_clip(k,wav,duration_sec=2)
    n=e.add_text_clip(k,'Before',start_sec=0,duration_sec=2)['node_id']
    path=Path(e.sync_to_jianying(k)['draft_path'])/'draft_content.json'
    a=json.loads(path.read_bytes())
    def track(a,typ):return next(x for x in a['tracks'] if x['type']==typ)
    track(a,'video')['segments'][0]['clip']['transform']['x']=0.17
    path.write_bytes(json.dumps(a).encode())
    e.update_node(k,n,{'text':'After'})
    p=json.loads(server.sync_to_jianying(k))
    assert p['user_changes'] and p['agent_changes'] and p['can_auto_merge'],p['conflicts']
    assert commit(p)['committed']
    b=json.loads(path.read_bytes())
    assert b['tracks']==a['tracks'] and 'After' in str(b['materials']['texts'])
    a['materials']['texts']=b['materials']['texts']
    assert a==b
    assert e.load_project(k)['nodes'][0]['transform_x']==0.17
    print('PASS real video + audio: all draft fields outside text materials identical')
    track(b,'video')['segments'][0]['clip']['transform']['x']=0.4
    path.write_bytes(json.dumps(b).encode())
    e.update_node(k,e.load_project(k)['nodes'][0]['node_id'],{'transform_x':0.5})
    before=state()
    assert commit(sg.preview_draft_sync(k))['status']=='conflict_stopped' and before==state()
    print('PASS same_field_conflict')
    e.create_project('batch',auto_sync_jianying=False)
    r=json.loads(server.apply_edit_plan('batch',{'text_clips':[dict(text='AB',start_sec=0,duration_sec=2)]}))
    assert r['sync_result']['status']=='synced'
    print('PASS batch')

