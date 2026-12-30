"""Windows client helper for disposable single-clip probe drafts only."""
import asyncio
import ctypes
from ctypes import wintypes
import io
import os
import re
import time
from pathlib import Path
import numpy as np
from PIL import Image,ImageGrab
from . import catalog,client_assets,resources

TABS={"video_intro":"入场","video_outro":"出场","video_group":"组合",
      "text_intro":"入场","text_outro":"出场","text_loop":"循环","flower":"花字","bubble":"气泡"}
BLOCK=("会员已过期","会员已失效","权益已到期","购买","确认支付","开通会员","立即开通","请登录","消耗积分","使用积分","网络错误","登录后","授权登录","立即续费")

async def _lines(im,scale):
    from winrt.windows.media.ocr import OcrEngine
    from winrt.windows.globalization import Language
    from winrt.windows.graphics.imaging import SoftwareBitmap,BitmapPixelFormat,BitmapAlphaMode
    from winrt.windows.storage.streams import DataWriter
    import winrt.windows.foundation.collections
    o=OcrEngine.try_create_from_language(Language("zh-Hans-CN"))
    if not o:raise ValueError("Windows 中文 OCR 不可用")
    scale=min(scale,OcrEngine.max_image_dimension/max(im.size))
    im=im.resize(tuple(round(d*scale) for d in im.size))
    w=DataWriter()
    w.write_bytes(im.convert("RGBA").tobytes("raw","BGRA"))
    b=SoftwareBitmap.create_copy_from_buffer(w.detach_buffer(),BitmapPixelFormat.BGRA8,*im.size,BitmapAlphaMode.IGNORE)
    result=await o.recognize_async(b)
    out=[]
    for line in result.lines:
        boxes=[v.bounding_rect for v in line.words]
        if not boxes:continue
        x=min(v.x for v in boxes);y=min(v.y for v in boxes)
        x2=max(v.x+v.width for v in boxes);y2=max(v.y+v.height for v in boxes)
        out.append(("".join(line.text.split()),(x+x2)/2/scale,(y+y2)/2/scale,(y2-y)/scale))
    return out

def lines(im,scale=2.5):
    try:
        try:
            asyncio.get_running_loop()
            running=True
        except RuntimeError:
            running=False
        if running:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=1) as pool:
                return pool.submit(asyncio.run,_lines(im,scale)).result()
        return asyncio.run(_lines(im,scale))
    except (ImportError,RuntimeError,OSError,AttributeError) as e:
        raise ValueError("无法启动 Windows 中文 OCR，请用客户端手动加载") from e

def guard_title(im,token):
    if not re.fullmatch(r"JY[0-9]{10}",token):raise ValueError("只允许 MCP 创建的随机编号试样")
    w,h=im.size
    names=lines(im.crop((int(w*.23),0,int(w*.77),min(110,h//9))),3)
    if not any(t==token and abs(x-w*.27)<w*.12 and y<min(65,h*.068) for t,x,y,_ in names):raise ValueError("前台标题与专用试样不符，停止操作")
    if any(any(b in t for b in BLOCK) for t,*_ in lines(im.crop((w//4,h//5,w*3//4,h*4//5)),1.25)):
        raise ValueError("检测到登录、付费或拦截提示，停止操作")

def _arrow(gray,cx,cy,unit):
    # Detect the stem, arrowhead and underline, not just a bright patch.
    size=round(8*unit)
    if size<6:return False
    x=round(cx);y=round(cy)
    region=gray[y-size:y+size,x-size:x+size]
    if region.shape!=(size*2,size*2):return False
    data=np.asarray(Image.fromarray(region).resize((16,16)),dtype=float)
    fg=np.zeros((16,16),bool)
    fg[4:11,7:9]=True;fg[8:10,5:11]=True;fg[12,4:12]=True
    if data[12,5:11].mean()<140 or data[4:8,7:9].mean()<122:return 0
    return float(data[fg].mean()-data[~fg].mean())

def detect(panel,cat,name,cover=None):
    text=lines(panel)
    rgb=np.array(panel.convert("RGB"))
    gray=np.asarray(panel.convert("L"))
    if any(any(b in t for b in BLOCK) for t,*_ in text):raise ValueError("面板有阻断提示")
    expected=TABS[cat]
    tabs=[(x,y,h) for t,x,y,h in text if t==expected and y<panel.height*.34]
    if len(tabs)!=1:raise ValueError("没有唯一匹配的选中分类 "+expected)
    tx,ty,th=tabs[0]
    z=max(.75,th/11)
    def around(x,y,w,h):
        return rgb[max(0,round(y-h)):round(y+h),max(0,round(x-w)):round(x+w)]
    # Selected tab is a light pill on the dark toolbar.
    bar=around(tx,ty,38*z,6*z)
    if not bar.size or not 52<=np.median(bar)<=100:raise ValueError("分类标签未选中")
    if cat not in ("flower","bubble"):
        active=[]
        for t,x,y,h in text:
            if t=="动画" and y<ty:
                b=around(x,y,15*z,8*z).astype(int)
                if ((b[:,:,1]-b[:,:,0]>60)&(b[:,:,2]-b[:,:,0]>55)).sum()>10:active.append(y)
        if len(active)!=1:raise ValueError("未确认动画面板")
        z=(ty-active[0])/44
        if not .72<z<2.6:raise ValueError("无法确认面板缩放比例")
        # The types of available tabs distinguish text animation from video.
        other="循环" if cat.startswith("text") else "组合"
        if not any(t==other and abs(y-ty)<12*z for t,x,y,h in text) and not (
            cat.startswith("video") and {"画面","变速"} <= {t for t,x,y,h in text if abs(y-active[0])<9*z}):
            raise ValueError("无法确证已选片段类型")
        targets=[(x,y-44*z) for t,x,y,h in text if t=="".join(name.split()) and y>ty+70*z]
    else:
        if cover is None:raise ValueError("未拿到对应官方缩略图，不自动选卡")
        if not any(t=="基础" and abs(y-ty)<12*z for t,x,y,h in text):raise ValueError("未确认文本样式面板")
        # Infer grid pitch from category spacing. Match only a distinctive, near-identical official cover.
        base=next(x for t,x,y,h in text if t=="基础" and abs(y-ty)<12*z)
        z=(tx-base)/(320 if cat=="flower" else 160)
        if not .72<z<2.6:raise ValueError("面板布局不匹配")
        canvas=Image.new("RGB",cover.size,(56,56,56))
        rgba=cover.convert("RGBA")
        canvas.paste(rgba,(0,0),rgba)
        def signature(im):return np.asarray(im.resize((24,24)),dtype=float)[4:19,3:21].flatten()
        query=signature(canvas)
        if query.std()<20:raise ValueError("缩略图特征太少")
        targets=[]
        for row in range(8):
            for col in range(6):
                x=base+(-49+78*col)*z
                y=ty+(109+80*row)*z
                if y+32*z>=panel.height:continue
                patch=signature(panel.crop(tuple(round(v) for v in (x-31*z,y-31*z,x+31*z,y+31*z))))
                if patch.std()>20 and np.mean(abs(query-patch))<19 and np.corrcoef(query,patch)[0,1]>.94:
                    targets.append((x,y))
    if len(targets)!=1:raise ValueError("没有唯一精确匹配的可见素材卡片，请切换到对应面板或刷新")
    x,y=targets[0]
    best=(74,0,0)
    for dy in range(-4,5):
        for dx in range(-4,5):
            ax=round(x+18*z)+dx;ay=round(y+17*z)+dy
            best=max(best,(_arrow(gray,ax,ay,z),ax,ay))
    if best[0]>74:return best[1:]
    raise ValueError("目标卡片未检测到下载箭头，不点击")

def _user32():
    u=ctypes.windll.user32
    if hasattr(ctypes,"POINTER") and hasattr(u,"GetClientRect"):
        u.GetForegroundWindow.argtypes=[]
        u.GetForegroundWindow.restype=wintypes.HWND
        u.GetClientRect.argtypes=[wintypes.HWND,ctypes.POINTER(wintypes.RECT)]
        u.GetClientRect.restype=wintypes.BOOL
        u.ClientToScreen.argtypes=[wintypes.HWND,ctypes.POINTER(wintypes.POINT)]
        u.ClientToScreen.restype=wintypes.BOOL
        u.IsIconic.argtypes=[wintypes.HWND]
        u.IsIconic.restype=wintypes.BOOL
        u.WindowFromPoint.argtypes=[wintypes.POINT]
        u.WindowFromPoint.restype=wintypes.HWND
        u.PostMessageW.argtypes=[wintypes.HWND,wintypes.UINT,wintypes.WPARAM,wintypes.LPARAM]
        u.PostMessageW.restype=wintypes.BOOL
    return u

def _capture(readonly=False):
    if os.name!="nt":raise ValueError("仅支持 Windows")
    foreground,windows=resources._list_visible_windows()
    candidates=[w for w in windows if w["hwnd"]==foreground and
        w.get("process_name","").lower()=="jianyingpro.exe" and (w["class_name"].startswith("MainWindow_QML") or (readonly and re.fullmatch(r"Qt\d+QWindowIcon",w["class_name"]) and w.get("title")=="剪映专业版"))]
    if not candidates:raise ValueError("剪映编辑器不在前台，停止操作")
    u=_user32()
    rect=wintypes.RECT();pt=wintypes.POINT(0,0)
    if not u.GetClientRect(foreground,ctypes.byref(rect)) or not u.ClientToScreen(foreground,ctypes.byref(pt)):
        raise ValueError("无法读取窗口位置")
    if rect.right<1050 or rect.bottom<560 or u.IsIconic(foreground):raise ValueError("剪映窗口太小或已最小化")
    im=ImageGrab.grab((pt.x,pt.y,pt.x+rect.right,pt.y+rect.bottom),all_screens=True)
    if int(u.GetForegroundWindow() or 0)!=foreground:raise ValueError("窗口已切换")
    return foreground,im,(pt.x,pt.y)

def _area(im,cat):
    w,h=im.size
    left,top=int(w*.315),round(h*.035)
    region=im.crop((left,top,w,round(h*.60)))
    words=lines(region.crop((0,0,region.width,min(206,region.height))),2.5)
    # Derive panel bounds from the visible sub-tabs instead of absolute coordinates.
    labels=("基础","气泡","花字") if cat in ("flower","bubble") else ("入场","出场","循环" if cat.startswith("text") else "组合")
    coords=[]
    for i,label in enumerate(labels):
        hits=[(i,x,y) for t,x,y,_ in words if t==label]
        if len(hits)==1:coords+=hits
    if len(coords)<2:raise ValueError("未能识别唯一面板，停止操作")
    i,x,y=coords[0];j,x2,y2=coords[-1]
    pitch=(x2-x)/(j-i)
    if not 110<=pitch<=390 or abs(y2-y)>12:raise ValueError("面板标签布局不匹配")
    a=round(x-(i+.58)*pitch);b=round(a+3.15*pitch)
    t=round(y-.39*pitch)
    if a<0 or b>region.width+10:raise ValueError("面板未完整显示")
    t=max(0,t)
    return region.crop((a,t,b,region.height)),left+a,top+t


def inspect(token):
    entry=client_assets.probe_info(token)
    if not entry or not entry.get("issued") or entry["category"] not in TABS:
        raise ValueError("未登记的试样或不支持的分类")
    hwnd,im,_=_capture()
    guard_title(im,token)
    area,_,_=_area(im,entry["category"])
    labels=lines(area)
    if ctypes.windll.user32.GetForegroundWindow()!=hwnd:raise ValueError("窗口已切换")
    return dict(status="visible_panel_only",category=entry["category"],auto_click_performed=False,
                visible_labels=[t for t,x,y,h in labels if y>area.height*.2 and len(t)<=30],
                hint="OCR 仅识别可见文字，可能误读。花字和气泡须另用封面匹配。")


def _locate(token,entry,cover):
    hwnd,im,origin=_capture()
    guard_title(im,token)
    area,left,top=_area(im,entry["category"])
    x,y=detect(area,entry["category"],entry["name"],cover)
    return hwnd,x+left,y+top,im,origin

def try_download(token,execute=False,wait_seconds=8):
    entry=client_assets.probe_info(token)
    if not entry or not entry.get("issued") or not (Path(entry["draft"])/"draft_content.json").is_file():
        raise ValueError("找不到已登记的试样草稿")
    cat,rid=entry["category"],entry["rid"]
    if cat not in TABS:raise ValueError("此分类仅允许人工协助")
    if not rid:
        raise ValueError("仅名称试样可只读识别。未确认唯一素材编号，不触发下载。")
    res=catalog.lookup(cat,resource_id=rid)
    item=res.get("item")
    if not item or item["name"]!=entry["name"] or item["effect_id"]!=entry["eid"] or item.get("expired"):
        raise ValueError("资源元数据已变化或无法核实")
    if len(catalog.lookup(cat,name=entry["name"])["matches"])!=1:
        raise ValueError("目录存在重名，不触发下载")
    if catalog.inspect_local_cache(cat,rid,entry["eid"])["downloaded"]:
        return dict(status="already_cached",auto_click_performed=False,client_verified=False)
    cover=None
    if cat in ("flower","bubble"):
        _,raw,_=catalog.preview_resource(cat,resource_id=rid)
        if raw:cover=Image.open(io.BytesIO(raw)).convert("RGBA")
    hwnd,x,y,before,origin=_locate(token,entry,cover)
    if not execute:return dict(status="matched",auto_click_performed=False,resource=entry["name"])
    if item.get("is_vip") is not False:
        from .online import membership
        if membership()!="member":
            raise ValueError("会员权益未确认，跳过自动下载")
    # Second independent identification and immediate frame comparison. No global clicks or keyboard input.
    h2,x2,y2,again,org2=_locate(token,entry,cover)
    h3,final,org3=_capture()
    if (hwnd,x,y,origin)!=(h2,x2,y2,org2) or hwnd!=h3 or origin!=org3 or again.size!=final.size:
        raise ValueError("窗口或卡片位置发生变化")
    for box in ((0,0,final.width,75),(x-60,y-60,x+28,y+42)):
        if again.crop(box).tobytes()!=final.crop(box).tobytes():raise ValueError("页面有变化，不操作")
    u=_user32()
    pt=wintypes.POINT(origin[0]+x,origin[1]+y)
    if int(u.WindowFromPoint(pt) or 0)!=hwnd or int(u.GetForegroundWindow() or 0)!=hwnd:raise ValueError("前台或遮挡检查失败")
    loc=((int(y)&0xFFFF)<<16)|(int(x)&0xFFFF)
    receipt=client_assets.engine.BASE_DIR/"probes"/token/"download.attempt"
    try:
        with receipt.open("x") as fp:fp.write(str(time.time()))
    except FileExistsError:
        raise ValueError("本试样已有一次自动尝试，请先复查，不重复触发")
    if int(u.GetForegroundWindow() or 0)!=hwnd or int(u.WindowFromPoint(pt) or 0)!=hwnd:
        receipt.unlink(missing_ok=True)
        raise ValueError("窗口已切换")
    if not u.PostMessageW(hwnd,0x201,1,loc):
        receipt.unlink(missing_ok=True)
        raise ValueError("客户端没有接收操作")
    if not u.PostMessageW(hwnd,0x202,0,loc):raise ValueError("窗口状态发生变化，请检查试样，勿重复操作")
    result=client_assets.watch(cat,rid,entry["eid"],min(30,max(1,wait_seconds)))
    catalog.clear_cache()
    return dict(status=result["cache_status"],downloaded=result["downloaded"],auto_click_performed=True,
                client_verified=False,account_verified=False,stop_further_action=not result["downloaded"],
                hint="仅尝试一次下载，不确认付费。未检出负载请检查客户端提示，勿反复触发。")

def discover_visible(category):
    if category not in TABS: raise ValueError("不支持该面板分类")
    hwnd, im, _ = _capture(True)
    area, _, _ = _area(im, category)
    labels = lines(area)
    if int(_user32().GetForegroundWindow() or 0) != hwnd: raise ValueError("窗口已切换")
    return dict(status="visible_panel_only", requested_category=category, selected_category_verified=False, auto_click_performed=False, visible_labels=[t for t,x,y,h in labels if y > area.height*.2 and 1 < len(t) <= 30], hint="仅识别当前可见文字，可能误读；分类、身份、权限和下载状态均未验证，不代表全库。")
