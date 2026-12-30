"""Isolated media, readback, contention and interruption acceptance."""
import os,sys,json,copy,tempfile,subprocess
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parent/'src'))
def rejects(fn):
    try:fn()
    except (ValueError,OSError,RuntimeError):return
    raise AssertionError('expected stop')
def worker():
    from local_jianying_mcp import engine as e,sync_guard as sg
    k='qa'
    if sys.argv[1]=='lock':
        rejects(lambda:e.update_node(k,e.load_project(k)['nodes'][0]['node_id'],dict(scale_x=1.35)))
        return
    pv=sg.preview_draft_sync(k)
    original=e.save_project
    def kill(*args,**kw):
        original(*args,**kw)
        os._exit(57)
    with patch.object(e,'save_project',kill):
        sg.commit_draft_sync(k,pv['project_revision'],pv['expected_draft_hash'],commit=True)
if len(sys.argv)>1:
    worker()
    sys.exit()
with tempfile.TemporaryDirectory() as tmp:
    root=Path(tmp).resolve()
    drafts=root/'drafts';drafts.mkdir()
    os.environ.update(LOCAL_JIANYING_HOME=str(root),LOCAL_JIANYING_DRAFTS_DIR=str(drafts),LOCAL_JIANYING_CACHE_DIR=str(root/'cache'))
    from local_jianying_mcp import engine as e,sync_guard as sg,native_text as n,consistency as cc
    from PIL import Image
    media=root/'solid.bmp'
    Image.new('RGB',(80,60),'red').save(media)
    original=media.read_bytes()
    def init(k):
        e.create_project(k,auto_sync_jianying=False)
        e.add_video_clip(k,str(media),duration_sec=4)
        e.add_text_clip(k,'A',start_sec=0,duration_sec=4)
        return Path(e.sync_to_jianying(k)['draft_path'])/'draft_content.json'
    k='qa';f=init(k);g=init('other')
    assert json.loads(f.read_bytes())['id']!=json.loads(g.read_bytes())['id']
    assert json.loads((f.parent/'draft_meta_info.json').read_bytes())['draft_id']!=json.loads((g.parent/'draft_meta_info.json').read_bytes())['draft_id']
    def commit(pv,strategy='merge',**kw):
        return sg.commit_draft_sync(k,pv['project_revision'],pv['expected_draft_hash'],strategy=strategy,commit=True,**kw)
    st=media.stat()
    pv=sg.preview_draft_sync(k)
    before=f.read_bytes()
    Image.new('RGB',(80,60),'blue').save(media)
    os.utime(media,ns=(st.st_atime_ns,st.st_mtime_ns))
    assert media.stat().st_size==st.st_size
    assert not sg.preview_draft_sync(k)['can_auto_merge'] and not commit(pv)['committed']
    assert f.read_bytes()==before
    media.write_bytes(original);os.utime(media,ns=(st.st_atime_ns,st.st_mtime_ns))
    bf=sg._baseline_file(k)
    b=sg.load_sync_baseline(k);b.pop('source_stamps')
    bf.write_text(json.dumps(b),'utf8')
    pv=sg.preview_draft_sync(k)
    assert pv['sync_mode']=='source_review' and not commit(pv)['committed']
    rejects(lambda:commit(pv,'confirm_sources',expected_source_digest='wrong'))
    assert commit(pv,'confirm_sources',expected_source_digest=pv['source_digest'])['committed']
    assert f.read_bytes()==before
    dc=json.loads(before)
    dc["tracks"][0]["attribute"]=1
    dc["materials"]["videos"][0]["crop"]["upper_left_x"]=.1
    f.write_bytes(json.dumps(dc).encode())
    pv=sg.preview_draft_sync(k)
    assert {'track_mute','crop'}<=set(pv['user_changes'][0]['changes'])
    f.write_bytes(before)
    cmd=[sys.executable,'-B','-X','utf8',str(Path(__file__).resolve())]
    with e.project_guard(k):
        subprocess.run(cmd+['lock'],timeout=20,check=True)
    # V3.7 skips empty commits: provide a real pending edit for the crash injection.
    e.update_node(k,e.load_project(k)['nodes'][1]['node_id'],dict(text="B"))
    assert subprocess.run(cmd+['kill'],timeout=20).returncode==57
    assert cc.marker(k).is_file() and sg.preview_draft_sync(k)['sync_mode']=='recovery_required'
    assert f.read_bytes()==before
    rejects(lambda:e.update_node(k,e.load_project(k)['nodes'][0]['node_id'],dict(scale_x=1.25)))
    print('PASS plain source SHA256, legacy confirmation, unique IDs, crop/mute, process lock and interrupted merge')
    k='mergeqa';fm=init(k)
    dm=json.loads(fm.read_bytes())
    dm["tracks"][0]["attribute"]=1
    dm["materials"]["videos"][0]["crop"]["upper_left_x"]=.1
    cm=dm["tracks"][0]["segments"][0]["clip"]
    cm["flip"]={"horizontal":True,"vertical":False}
    cm["scale"]={"x":1.2,"y":1.2}
    fm.write_bytes(json.dumps(dm,ensure_ascii=False).encode())
    pm=e.load_project(k)
    txt_id=next(n["node_id"] for n in pm["nodes"] if n["track_type"]=="text")
    e.update_node(k,txt_id,{"text":"代理修改"})
    pv=sg.preview_draft_sync(k)
    assert pv["can_auto_merge"] and not pv["conflicts"] and pv["user_changes"],pv
    cmr=commit(pv)
    assert cmr["status"]=="merged",cmr
    pm2=e.load_project(k)
    vn2=next(n for n in pm2["nodes"] if n["track_type"]=="video")
    assert vn2["flip_horizontal"] is True and vn2["flip_vertical"] is False and abs(vn2["scale_x"]-1.2)<1e-9 and abs(vn2["scale_y"]-1.2)<1e-9,vn2
    dm2=json.loads(fm.read_bytes())
    assert dm2["tracks"][0]["attribute"]==1 and dm2["materials"]["videos"][0]["crop"]["upper_left_x"]==.1
    tmat2=next(m for m in dm2["materials"]["texts"] if m["id"]==next(s["material_id"] for t in dm2["tracks"] if t["type"]=="text" for s in t["segments"]))
    assert json.loads(tmat2["content"])["text"]=="代理修改"
    pv2=sg.preview_draft_sync(k)
    assert pv2["sync_mode"]=="three_way_plain_json" and pv2["can_auto_merge"] and not pv2["user_changes"] and not pv2["conflicts"],pv2
    print('PASS plain merge keeps/mirrors hand crop, mute, flip and scale while applying agent text')
    k='other';base=sg.load_sync_baseline(k)
    proj=e.load_project(k)
    vid,txt=[m['segment_id'] for m in base['node_segment_map']]
    tracks=[dict(type='track',id=t['id'],attributes=dict(segments=t['segments'],mute=True)) for t in base['baseline_tracks']]
    data=[dict(type='draft',id=base['native_timeline_id']),*tracks,
          dict(type='video',id=vid,attributes={'source':str(media),'crop':[.1,0,1,1],'volume':.4},
               layout=dict(scale_x=1.12,scale_y=1.12,position_x=.22),timeline={'start.ms':500,'duration.ms':3000}),
          dict(type='text',id=txt,text_search=dict(content='A'))]
    plan=n.plan(proj,base,data)
    out,segs=cc.project_after(proj,base,plan['user_changes'],data)
    node=out['nodes'][0]
    assert node['scale_x']==1.12 and node['transform_x']==.22 and node['volume']==.4 and node['start_sec']==.5 and node['duration_sec']==3
    assert segs[vid]['track_mute'] and segs[vid]['native_crop']==[.1,0,1,1]
    vidnode=proj['nodes'][0]
    vidnode['media_type']='video'
    vidnode['source_start_sec']=0;vidnode['speed']=1
    base['baseline_project_nodes']=copy.deepcopy(proj['nodes'])
    vs=base['baseline_segments'][vid]
    vs.update(source_start_us=0,source_duration_us=4000000,speed=1)
    data[-2]['attributes'].update({'start.ms':200000,'duration.ms':6000000,'speed':2})
    plan=n.plan(proj,base,data)
    out,segs=cc.project_after(proj,base,plan['user_changes'],data)
    assert out['nodes'][0]['source_start_us']==200000 and out['nodes'][0]['speed']==2
    assert {'source_start_us','source_duration_us','speed','target_start_us','target_duration_us','track_mute','crop'}<={c['field'] for c in plan['user_changes']}
    data[-2]['attributes']['duration.ms']=5100000
    rejects(lambda:cc.project_after(proj,base,n.plan(proj,base,data)['user_changes'],data))
    big=[dict(id="timeline",type="draft")]
    old=dict(native_timeline_id="timeline",baseline_tracks=[],node_segment_map=[],baseline_project_nodes=[],baseline_segments={})
    for i in range(500):
        sid=str(i)
        old['baseline_project_nodes'].append(dict(node_id=sid,track_type="text",text=sid))
        old['node_segment_map'].append(dict(node_id=sid,segment_id=sid))
        big.append(dict(type='text',id=sid,text_search=dict(content=sid)))
    ids=[str(i) for i in range(500)]
    old['baseline_tracks']=[dict(id='t',segments=ids)]
    big.append(dict(type='track',id='t',attributes=dict(segments=ids)))
    assert not n.plan(dict(nodes=old['baseline_project_nodes']),old,big)['user_changes']
    print("PASS native timing, speed, source, layout, crop, mute, 500 synthetic mapped captions")
    k='invalid_native';fpath=init(k)
    base=sg.load_sync_baseline(k);proj=e.load_project(k)
    vid,txt=[m['segment_id'] for m in base['node_segment_map']]
    tracks=[dict(type='track',id=t['id'],attributes={'segments':t['segments'],'mute':False}) for t in base['baseline_tracks']]
    data=[dict(type='draft',id=base['native_timeline_id']),*tracks,
          dict(type='video',id=vid,attributes={'source':base['baseline_segments'][vid]['file_path'],'duration.ms':3001000,'start.ms':0,'speed':1.25,'crop':[0,0,1,1],'volume':1.0},
               layout={'scale_x':1.0,'scale_y':1.0,'position_x':0.0,'position_y':0.0,'rotation':0.0},
               timeline={'start.ms':0,'duration.ms':3001}),
          dict(type='text',id=txt,text_search={'content':'A'},attributes={})]
    rejects(lambda:n.plan(proj,base,data))
    fpath.write_bytes(b'\x00ENCRYPTED')
    with patch.object(n,'read',return_value=data),patch.object(n,'fingerprint',return_value='f'*64):
        pv=sg.preview_draft_sync(k)
    assert pv['sync_mode']=='native_blocked' and pv['conflicts'] and pv['recommended_strategy']=='review_mapping',pv
    print('PASS native preview rejects unrepresentable manual changes before commit')

