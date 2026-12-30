from pathlib import Path
import sys,copy,json
sys.path.insert(0,str(Path(__file__).resolve().parent/"src"))
from local_jianying_mcp import native_text as n
def reject(fn):
    try:fn()
    except ValueError:return
    raise AssertionError("expected conflict")
p=dict(nodes=[dict(node_id="t",track_type="text",text="B")])
b=dict(baseline_project_nodes=[dict(p["nodes"][0],text="A")],node_segment_map=[dict(node_id="t",segment_id="s")],baseline_tracks=[dict(id="r",segments=["s"])],native_timeline_id="timeline")
d=[dict(id="timeline",type="draft"),dict(id="r",type="track",attributes=dict(segments=["s"])),dict(type="text",id="s",attributes=dict(content=json.dumps(dict(text="A",styles=[{}]))),text_search=dict(content="A"))]
assert n.plan(p,b,d)["change"]["after"]=="B"
for ix,vals in [(0,dict(id="other")),(1,dict(id="swapped")),(1,dict(attributes=dict(segments=["s"],lock=True))),(2,dict(text_search=dict(content="manual")))]:
    a=copy.deepcopy(d);a[ix].update(vals);reject(lambda:n.plan(p,b,a))
a=copy.deepcopy(d);a[2]["attributes"]["content"]=json.dumps(dict(text="C",styles=[{}]));a[2]["text_search"]["content"]="C"
reject(lambda:n.plan(p,b,a))
reject(lambda:n.plan(p,b,d+[dict(d[2],id="ambiguous")]))
a[1]["attributes"]["mute"]=True
assert n.normalized(a,"s")!=n.normalized(d,"s")
print("PASS native preview, timeline, track, lock, text identity, manual conflict, duplicate, unrelated changes")
import tempfile
with tempfile.TemporaryDirectory() as tmp:
    media=Path(tmp)/"qa.mp4"
    media.write_bytes(b"probe")
    video=dict(node_id="v",track_type="video",file_path=str(media),volume=1.0,transform_x=0,transform_y=0)
    pr=copy.deepcopy(p);pr["nodes"].append(video)
    bl=copy.deepcopy(b);bl["baseline_project_nodes"].append(video)
    bl["baseline_tracks"].append(dict(id="vid",segments=["seg"],name="main"))
    bl["node_segment_map"].append(dict(node_id="v",segment_id="seg"))
    bl["source_stamps"]={"seg":n.media_stamp(media)}
    bl["baseline_segments"]={"s":dict(segment_id="s",track_type="text",text="A"),
                             "seg":dict(segment_id="seg",track_type="video",volume=1.0)}
    data=copy.deepcopy(d)+[dict(id="vid",type="track",attributes=dict(segments=["seg"],name="main")),
        dict(id="seg",type="video",attributes=dict(source=str(media),volume=.42),layout=dict(position_x=.2,position_y=-.3,scale_x=1.12,rotation=4))]
    result=n.plan(pr,bl,data)
    assert result["unverified_track_names"]==["r"]
    assert {c["field"] for c in result["user_changes"]}=={"position_x","position_y","volume","scale_x","rotation"}
    for ix,key,value in [(3,"name","renamed"),(3,"segments",[]),(4,"source",str(media)+"2")]:
        bad=copy.deepcopy(data);bad[ix]["attributes"][key]=value
        reject(lambda:n.plan(pr,bl,bad))
    media.write_bytes(b"probe replaced")
    reject(lambda:n.plan(pr,bl,data))
print("PASS native movement, volume, rename, mapping, source path and same-path replacement")
