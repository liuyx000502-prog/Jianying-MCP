"""Local-only project QA. No calls to billing, upload or online providers."""
from pathlib import Path
from typing import Any
import copy, json, math, re, subprocess, uuid, time
from . import engine as E, resources, native_bridge
from PIL import Image
from io import BytesIO

def run(args, timeout=180):
    p=subprocess.run(args, capture_output=True, timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if p.returncode:
        raise ValueError(p.stderr.decode('utf8','replace')[-600:])
    return p

def nodes_at(project, start, end):
    return [n['node_id'] for n in project['nodes'] if n['start_sec']<end and n['start_sec']+n['duration_sec']>start][:60]

INSPECT_DELIVERY_BOUNDS = {
    "black_seconds": {"min": 0.001, "max": 30.0, "default": 0.2, "note": "支持 0.001–30s，含 24fps 单帧约 0.0417s；也可改用 black_frames=1 按帧检测"},
    "black_frames": {"min": 1, "max": 720, "default": 1, "note": "按帧检测短黑闪的最小连续黑帧数（1 帧起检）"},
    "freeze_seconds": {"min": 0.04, "max": 120.0, "default": 1.5},
    "av_tolerance": {"min": 0.005, "max": 2.0, "default": 0.12},
}


def _analyze_frame_luma_runs(video_path: str, fps_val: float, black_sec_thresh: float, min_black_frames: int = 1) -> dict[str, Any]:
    """逐帧 64x36 灰度扫描，区分单帧/两帧异常黑闪、合法淡入淡出黑场、正常暗景与持续黑场。"""
    w, h = 64, 36
    frame_bytes = w * h
    proc = run([
        E.get_ffmpeg_path(), "-nostdin", "-v", "error", "-i", video_path,
        "-map", "0:v:0", "-vf", f"scale={w}:{h},format=gray", "-f", "rawvideo", "pipe:1",
    ], timeout=180)
    raw = proc.stdout
    total_frames = len(raw) // frame_bytes
    if total_frames == 0:
        return {"total_frames": 0, "black_flashes": [], "sustained_blacks": [], "fade_blacks": [], "dark_scenes": []}

    means: list[float] = []
    maxs: list[int] = []
    p95s: list[int] = []
    idx95 = int(frame_bytes * 0.95)
    for i in range(total_frames):
        fb = raw[i * frame_bytes : (i + 1) * frame_bytes]
        s_val = sum(fb)
        means.append(s_val / frame_bytes)
        mx = max(fb)
        maxs.append(mx)
        if means[-1] <= 55.0:
            sb = sorted(fb)
            p95s.append(sb[idx95])
        else:
            p95s.append(mx)

    def _is_pure_black(i: int) -> bool:
        return means[i] <= 18.0 and p95s[i] <= 24 and maxs[i] <= 34

    def _is_dark_scene(i: int) -> bool:
        # 暗景有可见轮廓/层次，均值偏低但未全黑
        return (not _is_pure_black(i)) and means[i] <= 50.0 and (maxs[i] > 34 or p95s[i] > 24)

    # 聚合纯黑连续帧段
    black_runs: list[tuple[int, int]] = []
    i = 0
    while i < total_frames:
        if _is_pure_black(i):
            j = i + 1
            while j < total_frames and _is_pure_black(j):
                j += 1
            black_runs.append((i, j))
            i = j
        else:
            i += 1

    # 聚合正常暗景段（供报告参考，不误报为黑闪）
    dark_scenes: list[dict[str, Any]] = []
    i = 0
    while i < total_frames:
        if _is_dark_scene(i):
            j = i + 1
            while j < total_frames and _is_dark_scene(j):
                j += 1
            if j - i >= max(2, int(round(fps_val * 0.15))):
                dark_scenes.append({
                    "start_frame": i,
                    "end_frame": j,
                    "frame_count": j - i,
                    "start_sec": round(i / fps_val, 4),
                    "end_sec": round(j / fps_val, 4),
                    "avg_luma": round(sum(means[i:j]) / (j - i), 2),
                    "max_luma": max(maxs[i:j]),
                    "classification": "dark_scene_non_black",
                })
            i = j
        else:
            i += 1

    def _is_gradual_ramp_before(idx: int) -> bool:
        # 检查进入黑场前的 3-10 帧是否呈平滑渐变下降（淡出）
        if idx < 3:
            return False
        win = [means[k] for k in range(max(0, idx - 8), idx)]
        if len(win) < 3:
            return False
        # 紧邻黑场前一帧应已明显变暗，且整体呈递减趋势，不存在单帧断崖骤降
        if win[-1] > 42.0:
            return False
        drops = sum(1 for k in range(len(win) - 1) if win[k + 1] <= win[k] + 2.0)
        return (win[0] - win[-1] >= 12.0) and (drops >= len(win) - 2) and (win[-1] - means[idx] <= 38.0)

    def _is_gradual_ramp_after(end_idx: int) -> bool:
        # 检查离开黑场后的 3-10 帧是否呈平滑渐变上升（淡入）
        if end_idx >= total_frames - 2:
            return False
        win = [means[k] for k in range(end_idx, min(total_frames, end_idx + 8))]
        if len(win) < 3:
            return False
        if win[0] > 42.0:
            return False
        rises = sum(1 for k in range(len(win) - 1) if win[k + 1] >= win[k] - 2.0)
        return (win[-1] - win[0] >= 12.0) and (rises >= len(win) - 2) and (win[0] - means[end_idx - 1] <= 38.0)

    black_flashes: list[dict[str, Any]] = []
    sustained_blacks: list[dict[str, Any]] = []
    fade_blacks: list[dict[str, Any]] = []

    for s_f, e_f in black_runs:
        cnt = e_f - s_f
        dur_s = cnt / fps_val
        has_fade_in = _is_gradual_ramp_after(e_f)
        has_fade_out = _is_gradual_ramp_before(s_f)
        at_head = (s_f == 0)
        at_tail = (e_f == total_frames)
        prev_luma = means[s_f - 1] if s_f > 0 else 0.0
        next_luma = means[e_f] if e_f < total_frames else 0.0

        item = {
            "start_frame": s_f,
            "end_frame": e_f,
            "frame_count": cnt,
            "start_sec": round(s_f / fps_val, 4),
            "end_sec": round(e_f / fps_val, 4),
            "duration_sec": round(dur_s, 4),
            "prev_luma": round(prev_luma, 2),
            "next_luma": round(next_luma, 2),
        }

        if (at_tail and has_fade_out) or (at_head and has_fade_in) or (has_fade_out and has_fade_in):
            item["classification"] = "legitimate_fade_black"
            fade_blacks.append(item)
        elif cnt <= 3 and (not at_head and not at_tail) and prev_luma >= 32.0 and next_luma >= 32.0 and cnt >= min_black_frames:
            item["classification"] = "suspected_black_flash"
            black_flashes.append(item)
        elif dur_s + 1e-6 >= black_sec_thresh or (cnt >= min_black_frames and cnt <= 3 and (prev_luma >= 32.0 or next_luma >= 32.0)):
            if cnt <= 3 and (prev_luma >= 32.0 or next_luma >= 32.0) and not (at_head and has_fade_in) and not (at_tail and has_fade_out):
                item["classification"] = "suspected_black_flash"
                black_flashes.append(item)
            else:
                item["classification"] = "sustained_black"
                sustained_blacks.append(item)

    return {
        "total_frames": total_frames,
        "black_flashes": black_flashes,
        "sustained_blacks": sustained_blacks,
        "fade_blacks": fade_blacks,
        "dark_scenes": dark_scenes,
    }


def inspect_output(project, file_path, freeze, black, tolerance, black_frames=1, detect_short_black=True):
    if not (0.001<=black<=30 and 0.04<=freeze<=120 and 0.005<=tolerance<=2 and 1<=int(black_frames)<=720):
        raise ValueError(
            '无效黑帧、冻结或音画阈值；允许范围: '
            'black_seconds∈[0.001, 30], black_frames∈[1, 720], freeze_seconds∈[0.04, 120], av_tolerance∈[0.005, 2]'
        )
    f=str(Path(file_path).resolve(strict=True))
    streams=json.loads(run([E.get_ffprobe_path(),'-v','error','-show_entries','stream=codec_type,start_time,duration,avg_frame_rate,r_frame_rate','-of','json',f]).stdout)['streams']
    v=next((s for s in streams if s['codec_type']=='video'),None)
    a=next((s for s in streams if s['codec_type']=='audio'),None)
    if not v: raise ValueError('文件无视频轨')
    fps_val = float(E.inspect_media(f).get('fps') or project.get('fps') or 24)
    alerts=[]
    offsets={}
    if a:
        for key,fields in [('start',['start_time']),('end',['start_time','duration'])]:
            try: delta=sum(float(a[k])-float(v[k]) for k in fields)
            except (KeyError,ValueError): continue
            offsets[key]=round(delta,5)
            if abs(delta)>tolerance: alerts.append({'type':'audio_video_'+key,'audio_minus_video_sec':delta})
    vf=f'blackdetect=d={black}:pix_th=0.10:pic_th=0.98,freezedetect=n=-55dB:d={freeze}'
    p=run([E.get_ffmpeg_path(),'-nostdin','-nostats','-hide_banner','-xerror','-i',f,'-map','0:v:0','-map','0:a:0?','-vf',vf,'-f','null','-'],330)
    log=p.stderr.decode('utf8','replace')
    def event(kind,s,e,extra=None):
        rec=dict(type=kind,start_sec=s,end_sec=e,node_ids=nodes_at(project,s,e))
        if extra: rec.update(extra)
        alerts.append(rec)

    frame_scan = None
    if detect_short_black:
        frame_scan = _analyze_frame_luma_runs(f, fps_val, float(black), int(black_frames))
        for item in frame_scan['black_flashes']:
            event('black_flash', item['start_sec'], item['end_sec'], {
                'start_frame': item['start_frame'],
                'end_frame': item['end_frame'],
                'frame_count': item['frame_count'],
                'classification': item['classification'],
            })
        for item in frame_scan['sustained_blacks']:
            event('black', item['start_sec'], item['end_sec'], {
                'start_frame': item['start_frame'],
                'end_frame': item['end_frame'],
                'frame_count': item['frame_count'],
                'classification': item['classification'],
            })
    else:
        for b,c in re.findall(r'black_start:([\d.]+) black_end:([\d.]+)',log):
            event('black',float(b),float(c))

    start=None
    for k,t in re.findall(r'freeze_(start|end):\s*([\d.]+)',log):
        if k=='start': start=float(t)
        elif start is not None:
            event('freeze',start,float(t));start=None
    if start is not None:
        raw_dur = v.get('duration')
        try:
            end_dur = float(raw_dur) if raw_dur not in (None, '', 'N/A') else float(E.inspect_media(f)['duration_sec'])
        except (TypeError, ValueError):
            end_dur = float(E.inspect_media(f)['duration_sec'])
        event('freeze',start,end_dur)
    return dict(
        decoded=True,
        alerts=alerts[:200],
        alert_count=len(alerts),
        audio_minus_video_sec=offsets,
        audio_present=bool(a),
        frame_luma_analysis={
            'total_frames': frame_scan['total_frames'],
            'black_flashes': frame_scan['black_flashes'],
            'fade_blacks': frame_scan['fade_blacks'],
            'dark_scenes': frame_scan['dark_scenes'],
        } if frame_scan else None,
        parameter_bounds=INSPECT_DELIVERY_BOUNDS,
        limits='已区分单帧/两帧黑闪、正常淡入淡出黑场与暗景；静止镜头/刻意黑场仍需复核；音画仅比较流时间戳，不能证明口型同步。',
    )

def layout(p):
    boxes=[]; issues=[]
    for n in p['nodes']:
        if n['track_type']!='text': continue
        i=n['node_id']; t=n['start_sec']; end=t+n['duration_sec']
        lines=n['text'].splitlines() or ['']
        # Use normalized bounds, conservative estimate, not glyph-level measurement.
        h=n['font_size']*.005*abs(n.get('scale_y',1))
        unit=h*p['height']/p['width']*abs(n.get('scale_x',1))/max(.001,abs(n.get('scale_y',1)))
        widths=[unit*sum(.56 if ord(c)<128 else 1 for c in line) for line in lines]
        limit=max(.05,float(n.get('max_line_width') or .82))
        w=min(limit,max(widths)); h*=sum(max(1,math.ceil(x/limit)) for x in widths)
        x=n.get('transform_x',0); y=n.get('transform_y',0)
        if n.get('keyframes') or n.get('rotation'): issues.append(dict(type='dynamic_text_review',node_id=i))
        if abs(x)+w>.92 or abs(y)+h>.90:
            issues.append(dict(type='safe_area',node_id=i,half_width=w,half_height=h))
        for j,s,e,u,v,b,c in boxes:
            if max(t,s)<min(end,e) and abs(x-u)<w+b and abs(y-v)<h+c:
                issues.append(dict(type='possible_text_overlap',nodes=[j,i],start_sec=max(t,s)))
        boxes.append((i,t,end,x,y,w,h))
    return issues

def frame(n, points):
    if n['track_type']!='video' or not 2<=len(points)<=100: raise ValueError('视频节点需 2–100 个取景点')
    if n.get('rotation') or n.get('mask') or n.get('group_animation'): raise ValueError('旋转、蒙版、组合动画需单独取景')
    props={'uniform_scale','position_x','position_y','scale_x','scale_y'}
    k=[a for a in n.get('keyframes',[]) if a['property'] not in props]
    if any(a['property']=='rotation' for a in k): raise ValueError('旋转动画需单独取景')
    prev=-1
    for pt in points:
        t,z,x,y=[float(pt[key]) for key in ('t','zoom','x','y')]
        if not (prev<t<=n['duration_sec'] and 1<=z<=20 and 0<=x<=1 and 0<=y<=1):raise ValueError('时间须升序，zoom 1–20，焦点 x/y 0–1')
        # Focal point stays fixed as the image scales. No destructive source crop.
        for prop,val in [('uniform_scale',z),('position_x',(1-2*x)*(z-1)),('position_y',(2*y-1)*(z-1))]:
            k.append(dict(property=prop,time_offset_sec=t,value=round(val,7)))
        prev=t
    if float(points[0]['t'])!=0 or abs(prev-n['duration_sec'])>1e-5: raise ValueError('须覆盖片段首尾')
    n.update(scale_x=1.,scale_y=1.,transform_x=0.,transform_y=0.,keyframes=k)
    E.validate_visual(n)

def change(project_id,expected_revision,actions,commit,restore=''):
    p=E.load_project(project_id); rev=E.revision(p)
    if rev!=expected_revision: raise ValueError('工程版本冲突，请重新预检')
    old=copy.deepcopy(p); root=E.PROJECTS_DIR/'.history'/E.digest(p['project_id'])
    by={n['node_id']:n for n in p['nodes']}
    if restore:
        if not re.fullmatch('[a-f0-9]{32}',restore): raise ValueError('无效快照编号')
        snap=json.loads((root/(restore+'.json')).read_text('utf8'))
        if snap['project_id']!=p['project_id']: raise ValueError('工程不匹配')
        for key in ('nodes','width','height','fps'): p[key]=snap[key]
        if 'fps_rational' in snap: p['fps_rational']=snap['fps_rational']
        else: p.pop('fps_rational', None)
    for act in actions:
        n=by[act['node_id']]; op=act['op']
        if op=='frame':frame(n,act['points'])
        elif op=='safe_text':
            if n['track_type']!='text' or n.get('keyframes') or n.get('rotation'):raise ValueError('仅处理静态文字')
            for q in layout(p):
                if q['type']=='safe_area' and q['node_id']==n['node_id']:
                    for axis,bound in [('x',.92-q['half_width']),('y',.90-q['half_height'])]:
                        if bound<=0:raise ValueError('文字过大，请缩小字号或分行')
                        key='transform_'+axis;n[key]=max(-bound,min(bound,n[key]))
        elif op=='replace':
            field=act['field'];rid=str(act['resource_id'])
            pf=resources.preflight_project_resources(project_id,max_alternatives=10)
            matches=[a for q in pf['missing_or_unready'] if q['node_id']==n['node_id'] and q['field']==field for a in q['alternatives'] if rid and str(a['resource_id'])==rid]
            if len(matches)!=1:raise ValueError('仅接受预检中同分类、已下载的唯一替代编号')
            a=matches[0]; m=re.fullmatch(r'effects\[(\d+)\]\.name',field)
            if m:n['effects'][int(m[1])]['name']=a['name']
            else:n.update(E.normalize_patch(n,{field:rid if field in ('flower','bubble') else a['name']}))
            E.validate_visual(n)
        else:raise ValueError('未知操作')
    result=dict(before=rev,after=E.revision(p),status='preview',layout=layout(p),changed=[n['node_id'] for n in p['nodes'] if n not in old['nodes']],draft_synced=False)
    if commit and rev!=result['after']:
        root.mkdir(parents=True,exist_ok=True); sid=uuid.uuid4().hex
        with (root/(sid+'.json')).open('x',encoding='utf8') as f:json.dump(old,f,ensure_ascii=False)
        E.save_project(p,expected_revision=rev)
        result.update(status='saved',undo=sid)
    return result

def evidence(p,file_path,node_id,reference):
    from PIL import ImageChops,ImageStat,ImageDraw
    n=next((n for n in p['nodes'] if n['node_id']==node_id),None)
    if not n: raise ValueError('未知节点')
    s=n['start_sec']; d=n['duration_sec'];dt=1/p['fps']
    paths=[file_path]+([reference] if reference else [])
    def last_frame(x):
        meta=E.inspect_media(x)
        st_list=json.loads(run([E.get_ffprobe_path(),'-v','error','-select_streams','v:0','-show_entries','stream=duration','-of','json',meta['path']]).stdout).get('streams') or []
        if not st_list: raise ValueError(f'文件无视频流: {x}')
        raw_d = st_list[0].get('duration')
        try:
            dur_val = float(raw_d) if raw_d not in (None, '', 'N/A') else float(meta['duration_sec'])
        except (TypeError, ValueError):
            dur_val = float(meta['duration_sec'])
        return dur_val-1.1/float(meta.get('fps') or p['fps'])
    last=min(last_frame(x) for x in paths)
    if s>last or s+d>last+3*dt:raise ValueError('视频未覆盖节点')
    times=sorted(set(round(max(0,min(last,t)),5) for t in (s,s+min(.12,d/4),s+d/2,s+d-min(.12,d/4),s+d-dt,s+d+.06)))
    canvas=Image.new('RGB',(256*len(times),280*len(paths)),'#191919')
    draw=ImageDraw.Draw(canvas);base=[];diff=[]
    for row,path in enumerate(paths):
        for i,t in enumerate(times):
            buf=run([E.get_ffmpeg_path(),'-nostdin','-v','error','-ss',str(t),'-i',str(Path(path).resolve(strict=True)),'-frames:v','1','-vf','scale=256:256:force_original_aspect_ratio=decrease,pad=256:256:(ow-iw)/2:(oh-ih)/2','-f','image2pipe','-vcodec','png','-'],20).stdout
            if not buf:raise ValueError(f'{t}s 无可读帧')
            im=Image.open(BytesIO(buf)).convert('RGB')
            if row:diff.append(round(sum(ImageStat.Stat(ImageChops.difference(base[i],im)).mean)/3,3))
            else:base.append(im)
            canvas.paste(im,(256*i,row*280));draw.text((256*i+6,row*280+258),f"{'A' if row==0 else 'B'}   {t:.3f}s",fill='white')
    out=BytesIO();canvas.save(out,'JPEG',quality=91)
    return out.getvalue(),dict(times=times,mean_absolute_rgb_difference=diff,visual_review_required=True)


def validate_native(result,outputs=None):
    result=dict(result)
    if result.get('status')!='exported' or (outputs and 'video' not in outputs):return result
    try:
        f=Path(result.get('output_path') or '')
        if not f.is_file() or not result.get('ftyp_verified'): raise ValueError('未找到有效视频文件头')
        meta=E.inspect_media(str(f))
        if not meta.get('video_codec') or not (meta.get('duration_sec') or 0)>0: raise ValueError('缺少有效视频流')
        sample=run([E.get_ffmpeg_path(),'-nostdin','-v','error','-xerror','-i',str(f),'-map','0:v:0','-frames:v','1','-vf','scale=16:16','-pix_fmt','rgb24','-f','rawvideo','-'],20)
        if len(sample.stdout)!=768:raise ValueError('视频首帧解码失败')
        result.update(first_frame_verified=True,full_review_required=True)
    except Exception as exc:
        result.update(status='invalid_output',first_frame_verified=False,validation_error=str(exc)[:350])
    return result
