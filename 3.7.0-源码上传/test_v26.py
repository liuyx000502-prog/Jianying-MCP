import sys,os,json,tempfile,time,importlib.metadata
from pathlib import Path
from unittest.mock import patch
from PIL import Image
import numpy as np
if __name__=='__main__':
 with tempfile.TemporaryDirectory() as tmp:
    base=Path(tmp)
    home=base/'home'
    cache=base/'cache'
    drafts=base/'drafts'
    for p in (home,cache,drafts):p.mkdir()
    os.environ.update(LOCAL_JIANYING_HOME=str(home),LOCAL_JIANYING_CACHE_DIR=str(cache),LOCAL_JIANYING_DRAFTS_DIR=str(drafts))
    import server
    from local_jianying_mcp import catalog,client_assets,panel,resources
    assert importlib.metadata.version("local-jianying-mcp")=='3.7.0'
    rid='9519865324789153123'
    loc=cache/'effect'/rid
    def write(v,n,c):
        p=loc/v/n;p.parent.mkdir(exist_ok=True,parents=True);p.write_text(c,'utf8')
    write('v1','config.json','{"ok":true}')
    write('v2','anim.prefab','payload')
    assert catalog.inspect_local_cache('video_intro',rid)['cache_status']=='incomplete'
    write('v1','config.json','{broken')
    write('v2','config.json','{"ok":true}')
    r=resources.verify_resource_download('video_intro',resource_id=rid)
    assert r['downloaded'] and not r['compilable'] and not r['client_verified'] and r['source']=='disk_only'
    assert not catalog.search('video_intro',resource_id=rid,native_only=True)['total']
    client_assets.remember('video_intro',rid,'测试动画')
    q=catalog.lookup('video_intro',name='测试动画')['item']
    assert q['downloaded'] and q['resource_id']==rid and not q['compilable']
    assert not catalog.lookup('transition',resource_id=rid)['found']
    assert not resources.verify_resource_download('video_intro',resource_id=rid,observed_issue='paid_prompt')['verified']
    assert not resources.verify_resource_download('video_intro',resource_id=rid,observed_issue='not_logged_in')['verified']
    probe=resources.prepare_resource_probe_draft('flower',name='未收录素材测试')
    token=probe['probe_draft_name']
    assert probe['trial_write_mode']=='carrier_clip_for_client_download'
    assert client_assets.probe_info(token)['issued']
    for bad in ('../bad','..','C:/not-a-probe'):
        try:client_assets.probe_info(bad)
        except ValueError:pass
        else:raise AssertionError('invalid probe')
    with patch.object(panel,'_capture',side_effect=ValueError('window changed')):
        try:panel.inspect(token)
        except ValueError:pass
        else:raise AssertionError('unguarded capture')
    raw=np.full((350,500,3),30,dtype=np.uint8)
    raw[55:75,22:170]=66
    raw[15:25,230:252]=[0,210,220]
    raw[184:191,219:221]=255;raw[188:190,217:223]=255;raw[192,216:224]=255
    words=[('入场',95,64,11),('组合',410,64,11),('动画',242,20,11),('入场测试',202,215,11)]
    with patch.object(panel,'lines',return_value=words):
        x,y=panel.detect(Image.fromarray(raw),'video_intro','入场测试')
        assert abs(x-220)<=3 and abs(y-188)<=3
        for cat,name in [('text_intro','入场测试'),('video_intro','错误卡片')]:
            try:panel.detect(Image.fromarray(raw),cat,name)
            except ValueError:pass
            else:raise AssertionError('wrong card')
        try:panel.guard_title(Image.fromarray(raw),token)
        except ValueError:pass
        else:raise AssertionError('wrong draft')
    print('PASS metadata, orphan lookup, per-version cache, probe registration, payment stop, card guards')


