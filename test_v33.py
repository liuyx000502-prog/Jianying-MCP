"""Focused contract tests. No network or real projects."""
import os,sys,json,tempfile,io,sqlite3
from pathlib import Path
from unittest.mock import patch
from PIL import Image
sys.path.insert(0,str(Path(__file__).resolve().parent/'src'))
with tempfile.TemporaryDirectory() as tmp:
    os.environ.update(LOCAL_JIANYING_HOME=tmp,LOCAL_JIANYING_CACHE_DIR=tmp,LOCAL_JIANYING_DRAFTS_DIR=tmp)
    from local_jianying_mcp import online as o, catalog as c, resources as r
    db=sqlite3.connect(':memory:')
    db.execute('create table http_cache(response_body text,timestamp int)')
    item=dict(common_attr=dict(effect_type=2,id='12981',title='测试',extra='{"is_vip":true}'))
    db.execute('insert into http_cache values(?,1)',(json.dumps(dict(data=dict(category_resources={'a':dict(effect_item_list=[item])}))),))
    assert list(c.local_rows(db))[0][:2]==('sticker','12981')
    b=io.BytesIO()
    a=Image.new('RGB',(48,48),'red')
    a.save(b,'GIF',save_all=True,append_images=[Image.new('RGB',(48,48),'blue')],duration=100)
    row=dict(resource_id='12981',title='测试',effect_type=2,is_vip=True,rights_metadata={'account_access':'unknown'},cover_url={'small_url':'https://p3.byteimg.com/test?secret=example'})
    def mock(args):
        assert args[0] in ('search','query')
        return {'items':[row]}
    with patch.object(o,'request',side_effect=mock),patch.object(c,'_fetch_trusted_cover',return_value=(b.getvalue(),'image/gif','ok','')):
        for m in ('not_member','not_logged_in','unknown','member'):
            with patch.object(o,'membership',return_value=m):
                data,png=o.discover('sticker','测试')
                if m in ('not_member','not_logged_in'):
                    assert not data['items'] and data['excluded']==1
                else:
                    assert png and data['items'][0]['preview']=='animated_cover' and 'secret' not in str(data)
                if m!='member':assert o.acquire('sticker','12981')['stop_further_action']
        with patch.object(o,'membership',return_value='member'):
            for v in ('expired','denied',False,'unexpected'):
                row['rights_metadata']['account_access']=v
                assert o.acquire('sticker','12981')['stop_further_action']
    v=r.verify_resource_download('font',resource_id='12981',observed_issue='vip_expired')
    assert v['stop_further_action'] and '失效' in v['hint']
    d=Path(tmp)/'effect/12981/v';d.mkdir(parents=True)
    (d/'config.json').write_text('{}');(d/'infoSticker.lua').write_text('return {}')
    assert not c.inspect_local_cache('font','12981')['downloaded']
    print('PASS nested panels, cover-only search, rights stops, membership expiry, wrong payload')
