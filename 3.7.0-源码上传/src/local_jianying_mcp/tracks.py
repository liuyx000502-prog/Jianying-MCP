"""Map editorial roles to independent, labelled Jianying tracks."""
import json
import re
from . import timecode
from collections import Counter
from pathlib import Path

ROLES={
 "video":{"main":"video_main","broll":"video_broll","pip":"video_pip","image":"video_image","logo":"video_logo","overlay":"video_overlay"},
 "text":{"brand":"text_brand","title":"text_title","subtitle":"text_subtitle","caption":"text_subtitles","step":"text_step","number":"text_number","english":"text_english","company":"text_company","note":"text_note"},
 "audio":{"voice":"audio_voice","dialogue":"audio_dialogue","ambient":"audio_ambient","sfx":"audio_sfx","bgm":"audio_bgm"}
}
NAMES={
 "video_main":"主画面","video_broll":"补充镜头","video_pip":"画中画","video_image":"图片","video_logo":"标志","video_overlay":"叠加素材",
 "text_brand":"品牌","text_title":"主标题","text_subtitle":"副标题","text_number":"工序编号","text_english":"英文","text_step":"工序名称","text_subtitles":"字幕","text_company":"公司名称","text_note":"说明文字","text_main":"正文",
 "audio_voice":"旁白","audio_dialogue":"对白","audio_ambient":"环境声","audio_sfx":"音效","audio_bgm":"背景音乐","audio_main":"普通音频"
}
TYPES={"sticker":"贴纸","video":"画面","text":"文字","audio":"声音"}

def choose(kind,track,role,source=""):
    if role:
        if role not in ROLES[kind]:
            raise ValueError(f"{kind} 可选用途 {list(ROLES[kind])}")
        return ROLES[kind][role]
    if not isinstance(track,str) or not track.strip():
        raise ValueError("轨道名称不能为空")
    if track=="audio_main":
        for pattern,label in [(r"旁白|配音|解说|voiceover|narration","audio_voice"),(r"环境声|ambient","audio_ambient"),(r"音效|sfx|foley","audio_sfx"),(r"配乐|音乐|bgm|music","audio_bgm")]:
            if re.search(pattern,Path(source).stem,re.I):return label
    return track.strip()

def place(project,n):
    base=n["track_name"]
    fps=timecode.project_fps_fraction(project)
    start,duration=timecode.target_us(n,fps)
    end=start+duration
    def overlaps(x):
        a,b=timecode.target_us(x,fps)
        return a<end and a+b>start
    k=1
    while True:
        track=base if k==1 else f"{base} #{k}"
        if not any(x["track_type"]==n["track_type"] and x["track_name"]==track
                   and overlaps(x) for x in project["nodes"]):
            n["track_name"]=track
            return
        k+=1

def ordered(nodes):
    keys=list(dict.fromkeys((n["track_type"],n["track_name"]) for n in nodes))
    def rank(key):
        kind,name=key
        base=name.split(" #")[0]
        # Preserve relative stacking of overlays and custom text layers.
        if kind=="video":return (0,0 if base=="video_main" else 1)
        if kind=="sticker":return (1,0)
        if kind=="text":return (1,0)
        if kind=="audio":return (2,list(NAMES).index(base) if base in NAMES else 100)
        raise ValueError("未知轨道类型 "+kind)
    return sorted(keys,key=rank)

def label(kind,name):
    base,sep,number=name.partition(" #")
    return TYPES[kind]+" · "+NAMES.get(base,base)+sep+number

def layout(nodes):
    counts=Counter((n["track_type"],n["track_name"]) for n in nodes)
    return [dict(type=k,track_name=t,display=label(k,t),clips=counts[k,t]) for k,t in ordered(nodes)]

def verify(path,nodes):
    d=json.loads(path.read_text("utf8"))
    tracks=d["tracks"]
    expected=layout(nodes)
    if d.get("group_container") or d.get("groups") or d["materials"].get("drafts"):
        raise ValueError("禁止分组或复合草稿")
    if len(tracks)!=len(expected):
        raise ValueError("轨道数量不匹配")
    seen=set()
    for t,info in zip(tracks,expected):
        if t["type"]!=info["type"] or t["name"]!=info["track_name"] or len(t["segments"])!=info["clips"]:
            raise ValueError("片段数量或轨道类型不匹配 "+str(info))
        for item in [t,*t["segments"]]:
            if any(item.get(k) for k in ("group_id","group_ids","compound_id","nested_draft_id","is_compound")):
                raise ValueError("检测到分组或复合片段")
        for seg in t["segments"]:
            if not seg.get("id") or seg["id"] in seen:raise ValueError("片段未独立编号")
            seen.add(seg["id"])
        t["name"]=info["display"]
        t["is_default_name"]=False
    path.write_text(json.dumps(d,ensure_ascii=False,separators=(",",":")),"utf8")
