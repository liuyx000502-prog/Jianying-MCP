"""Live visual discovery: no effect package requests on search or preview."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import io,re,subprocess,json
from PIL import Image,ImageDraw
from . import catalog,native_bridge,engine

KINDS={"font":10,"anim_text":18,"anim_video":13,"effect":7,"filter":12,"sticker":2}
CATS={"anim_text":["text_intro","text_outro","text_loop"],"anim_video":["video_intro","video_outro","video_group"],"effect":["scene_effect","character_effect"]}
ALIASES={cat:k for k,v in CATS.items() for cat in v}
ALIASES.update(text_caption="anim_text",text_animation="anim_text",video_animation="anim_video")
def kind(value):
    t=ALIASES.get(value,value)
    if t not in KINDS: raise ValueError("在线视觉分类: "+", ".join(KINDS))
    return t

def membership():
    try:
        res=native_bridge.run_lyra_cli(["auth","me"],timeout_sec=10)
        p=res.get("payload") or {}
        me=p.get("result") or {}
        if res.get("ok") and p.get("err_code")==0:
            if me.get("authenticated") is False:return "not_logged_in"
            if me.get("authenticated") is True:
                if me.get("is_vip") is True:return "member"
                if me.get("is_vip") is False:return "not_member"
    except (OSError,RuntimeError,subprocess.TimeoutExpired,AttributeError):pass
    return "unknown"

class TransientDownload(ValueError):pass

def request(args):
    if args and args[0]=="search":
        if args.count("--prompt")!=1:raise ValueError("选材请求缺少唯一关键词")
        search_term(args[args.index("--prompt")+1])
    try:
        res=native_bridge.run_lyra_cli(["material",*args],timeout_sec=24)
    except (subprocess.TimeoutExpired,TimeoutError,ConnectionError):
        raise TransientDownload("临时网络错误或超时") from None
    except (OSError,RuntimeError):
        raise ValueError("剪映本机素材命令不可用或超时；检查剪映安装和网络，未确认成功") from None
    p=res.get("payload") or {}
    if not res.get("ok") or p.get("err_code")!=0:
        msg=str(p.get("err_msg","")).lower()
        if any(x in msg for x in ("network timeout","connection reset","timed out","timeout","网络超时","连接超时")):
            raise TransientDownload("剪映网络超时")
        if any(x in msg for x in ("会员已过期","会员已失效","vip expired","membership expired")):
            raise ValueError("剪映提示会员已失效，该资源不可用；停止操作")
        if any(x in msg for x in ("登录","login","sign in","未授权","权限","vip","payment","付费","积分","paid","credits","denied","unauthorized","购买","会员")):
            raise ValueError("剪映提示登录、授权或付费限制；停止操作，不能推断会员已过期")
        raise ValueError("剪映素材请求失败；请核对客户端和网络，勿自动重复下载")
    return p.get("result") or {}

def cover(item):
    urls=item.get("cover_url") or {}
    if isinstance(urls,str):urls={"small_url":urls}
    if not isinstance(urls,dict):return [],"no_cover",[]
    status="no_cover"
    for url in dict.fromkeys(v for k in ("small_url","static_img_url") if isinstance((v:=urls.get(k)),str) and v):
        raw,_,status,_=catalog._fetch_trusted_cover(url,4)
        if not raw:continue
        try:
            with Image.open(io.BytesIO(raw)) as im:
                if im.width*im.height>4096000:continue
                frames=[];times=[];ms=0
                for i in range(min(150,24000000//(im.width*im.height))):
                    try:im.seek(i)
                    except EOFError:break
                    tile=im.convert("RGBA")
                    tile.thumbnail((176,142))
                    frames.append(tile);times.append(ms)
                    ms+=max(10,int(im.info.get("duration") or 100))
                if len(frames)>1:
                    ix=[round(i*(len(frames)-1)/4) for i in range(5)]
                    return [frames[i] for i in ix],"animated_cover",[times[i] for i in ix]
                if frames:return frames,"static_cover",[]
        except Exception:status="decode_failed"
    return [],status if status!="ok" else "no_safe_preview",[]

def restriction(item):
    flags=catalog.obj(item.get("extra"))
    rights=catalog.obj(item.get("rights_metadata"))
    def enabled(key):return any(str(x.get(key,"")).lower() in ("true","1","yes") for x in (item,flags,rights))
    if enabled("is_expired"):return "expired"
    if any(enabled(k) for k in ("is_paid","need_purchase","is_pay","need_pay","requires_payment","requires_credits")):return "paid"
    if enabled("is_svip") or enabled("is_svip_only") or enabled("requires_svip"):
        if rights.get("account_access") not in (True,"allowed","granted"):return "svip_unconfirmed"
    return None

def row(t,item):
    rid=str(item.get("resource_id",""))
    if not re.fullmatch("[0-9]{1,24}",rid) or item.get("effect_type")!=KINDS[t]:return None
    rights=catalog.obj(item.get("rights_metadata"))
    vip=item.get("is_vip")
    if rights.get("premium_tag") is True or catalog.obj(item.get("extra")).get("is_vip") is True:vip=True
    access=rights.get("account_access")
    if access is True:access="allowed"
    if access is False:access="denied"
    if access not in (None,"unknown","allowed","denied","expired","granted"):access="unrecognized"
    cats=CATS.get(t,[t])
    hits=[r for cat in cats for r in catalog.lookup(cat,resource_id=rid)["matches"] if r.get("compilable") and r["source"] not in ("disk_only","local_observation","selected")]
    if len(hits)==1:
        # Writing by name is safe only when the reverse mapping is unique.
        h=hits[0]
        if len(catalog.lookup(h["category"],name=h["name"])["matches"])!=1:hits=[]
    h=hits[0] if len(hits)==1 else {}
    probe=catalog.inspect_local_cache(h.get("category",cats[0]),rid,h.get("effect_id",""))
    from .dynamic import options,SLOTS
    slots=options(t,item,h)
    return dict(slots=slots,slot_options=slots or SLOTS[t],requires_slot=len(slots)!=1,adapter="library" if h else "live_metadata",asset_type=t,resource_id=rid,name=str(item.get("title","")).strip()[:100],
        is_vip=vip if isinstance(vip,bool) else None,account_access=access if access in ("allowed","denied","expired","granted","unrecognized") else "unknown",
        cache_status=probe["cache_status"],client_verified=False,
        binding={k:h[k] for k in ("category","name","resource_id","effect_id")} if h else None,
        selected_package=bool(selected(t,rid)),
        next_step="add_selected_sticker" if t=="sticker" and selected(t,rid) else ("download_official_material" if t=="sticker" else ("prepare_resource_probe_draft" if h else "client_confirmation_required")))

def search_term(value):
    """Only forward short search phrases. Never try to redact and forward a path."""
    import unicodedata
    from urllib.parse import unquote
    fail="只允许输入简短的选材关键词，不能传文件路径、网址、账号或文件名"
    if not isinstance(value,str) or not value.isprintable():raise ValueError(fail)
    q=unicodedata.normalize("NFKC",value).strip()
    if not 1<=len(q)<=80 or q.startswith("-"):raise ValueError(fail)
    check=unquote(q)
    if check!=q or any(not (c.isalnum() or c in " ,、-+_()#&!·'") for c in q):
        raise ValueError(fail)
    if not any(c.isalnum() for c in q) or re.search(r"(?:^| )--",q):raise ValueError(fail)
    return q

def discover(asset_type,keyword,limit=4,vip_only=False,preview=True):
    t=kind(asset_type);q=search_term(keyword)
    limit=max(1,min(limit,6))
    # Try the exact intent first. Broaden at most twice, without downloading packages.
    attempts=[]
    words=[v for v in re.split(r"[\s，、,/]+",q) if len(v)>1]
    if len(words)==1 and re.fullmatch(r"[一-龥]{4,12}",q):
        words=[q[-2:],q[:2]]
    member=membership()
    rows=[];items=[];seen=set();blocked=set();reasons={}
    for term in list(dict.fromkeys([q,*words]))[:3]:
        if term.startswith("-"):continue
        attempts.append(term)
        raw=request(["search","--type",t,"--prompt",term,"--limit","12"])
        for x in raw.get("items") or []:
            if not isinstance(x,dict):continue
            r=row(t,x)
            if not r:continue
            rid=r["resource_id"]
            if rid in seen or rid in blocked or (vip_only and r["is_vip"] is not True):continue
            reason=restriction(x)
            if not reason and r["account_access"] in ("denied","expired","unrecognized"):
                reason="access_"+r["account_access"]
            if not reason and r["is_vip"] is None:reason="unknown_tier"
            if not reason and r["is_vip"] and member in ("not_logged_in","not_member"):reason="membership"
            if reason:
                blocked.add(rid)
                reasons[reason]=reasons.get(reason,0)+1
                continue
            r["next_step"]="choose_slot" if r["requires_slot"] else "probe_online_resource"
            if r["is_vip"] and member!="member":r["next_step"]="confirm_membership_in_client"
            seen.add(rid);rows.append(r);items.append(x)
            r.update(index=len(rows),preview="not_requested",matched_term=term)
            if len(rows)>=limit:break
        # Do not mix loosely related matches into a successful exact search.
        if rows or (vip_only and member in ("not_logged_in","not_member")):break
    excluded=len(blocked)
    png=None
    if preview and items:
        sheet=Image.new("RGB",(966,len(rows)*166),(28,31,38));draw=ImageDraw.Draw(sheet)
        with ThreadPoolExecutor(3) as pool:
            for j,(frames,status,times) in enumerate(pool.map(cover,items)):
                rows[j].update(preview=status,cover_frame_ms=times)
                y=j*166
                draw.text((9,y+73),f"#{j+1:02}",fill="white")
                draw.line((0,y+165,965,y+165),fill="#515661")
                if not frames:draw.text((55,y+76),"No preview",fill="silver")
                for k,frame in enumerate(frames):
                    x=50+k*182
                    sheet.paste(frame,(x+(178-frame.width)//2,y+(148-frame.height)//2),frame)
                    if times:draw.text((x+60,y+149),str(times[k])+" ms",fill="#b6becd")
                if len(frames)==1:draw.text((250,y+76),"Static cover only",fill="silver")
        b=io.BytesIO();sheet.save(b,"PNG");png=b.getvalue()
    return dict(source="Jianying material search",membership=member,excluded=excluded,excluded_reasons=reasons,
                search_terms=attempts,broadened=len(attempts)>1,matched_term=attempts[-1] if rows else None,
                next_action=("compare_previews" if preview else "request_previews") if rows else ("use_free_candidates" if excluded else "refine_keywords"),
                notice={"not_member":"当前账号没有会员权益，已排除会员及权益不明项。","not_logged_in":"当前未登录，跳过会员项。","unknown":"会员状态未知，不能自动取得会员项。","member":"已确认会员，未区分SVIP；仍须逐项核对。"}.get(member),items=rows,count=len(rows),package_downloaded_by_call=False,
                hint="每行一个候选，从左到右为封面时间，不是实际成片时间。静图不证明动效。只按选中的精确ID获取；binding 只是本地库辅助信息；以 slots 和精确 ID 调用 probe_online_resource。多槽按目标选择；无槽需独立试样验证。"),png

def acquire(asset_type,rid,check_only=False,probe_slot=None,member_state=None,rights_only=False):
    from . import dynamic
    t=kind(asset_type)
    if not re.fullmatch("[0-9]{1,24}",rid or ""):raise ValueError("缺少精确资源编号")
    data=request(["query","--type",t,"--resource-id",rid])
    items=[x for x in data.get("items",[]) if str(x.get("resource_id"))==rid]
    r=row(t,items[0]) if len(items)==1 else None
    if not r:raise ValueError("单项复查分类或编号不符，停止")
    def stop(status,hint):
        return dict(**r,status=status,stop_further_action=True,hint=hint,download_attempted=False)
    why=restriction(items[0])
    if why:return stop(why,{"expired":"素材已过期，不等于会员到期","paid":"单项需支付或积分，已停止","svip_unconfirmed":"未能确认此项 SVIP 权益，跳过"}[why])
    if r["account_access"]=="expired":return stop("access_expired","该项授权已失效，不能继续。请核对剪映会员状态。")
    if r["account_access"]=="unrecognized":return stop("rights_unknown","客户端返回未知权限标记，停止")
    if r["account_access"]=="denied":return stop("access_denied","客户端未授权该资源")
    if r["is_vip"] is None:return stop("unknown_tier","无法辨认资源权益等级，停止")
    member=member_state if check_only and member_state else membership()
    if r["is_vip"] and member=="not_member":return stop("vip_required","当前账号没有会员权益，跳过该项。")
    if r["is_vip"] and member!="member":
        return stop("membership_unverified","未返回可核实的会员权益，不能推断已过期。请在剪映隔离试样中正常授权，不自动确认付费。")
    if rights_only:return dict(**r,status="eligible",download_attempted=False)
    if probe_slot is not None:dynamic.role(t,r["slots"],probe_slot)
    if check_only and not selected(t,rid):return stop("not_selected","所选资源包缺失，停止写入")
    if not selected(t,rid) and r["cache_status"]=="valid_payload":
        # Reuse only an exact, validated current package. Never transplant another account's files.
        version=str(items[0].get("md5") or "")
        cached=cache_hit(t,rid,version,(r["binding"] or {}).get("effect_id") or items[0].get("effect_id"))
        if cached:
            destination=dynamic.folder(t,rid)
            destination.mkdir(parents=True,exist_ok=True)
            dynamic.record(t,items[0],r)
            (destination/"cache.ref").write_text(cached.relative_to(catalog.get_cache_root()).as_posix(),"utf8")
            r.update(selected_package=True,next_step="probe_online_resource")
            return dict(**r,status="local_package_only",download_attempted=False,render_verified=False,source="client_cache")
        return stop("cache_only","缓存版本无法与在线版本精确对应，禁止自动覆盖或重复下载")
    folder=engine.BASE_DIR/"selected"/t/rid
    folder.parent.mkdir(parents=True,exist_ok=True)
    target=folder
    try:folder.mkdir()
    except FileExistsError:
        if selected(t,rid):
            dynamic.record(t,items[0],r)
            r["next_step"]="probe_online_resource"
            return dict(**r,status="local_package_only",download_attempted=False,render_verified=False)
        marker=folder/"transient.json"
        if not marker.is_file() or any((folder/f).exists() for f in ("package.ref","cache.ref","binding.json")):
            return stop("attempt_exists","已有尝试或未确认的包，请检查客户端，勿重复下载")
        if json.loads(marker.read_bytes())!=dynamic.descriptor(t,items[0],r):
            return stop("version_changed","素材版本已变，停止重试")
        target=folder/"retry-1"
        try:target.mkdir()
        except FileExistsError:return stop("retry_limit","重试中或已达到一次重试上限，请检查客户端")
    try:
        result=request(["download","--type",t,"--resource-id",rid,"--resource-dir",str(target.resolve())])
    except (ValueError,TimeoutError,ConnectionError,subprocess.TimeoutExpired) as exc:
        if isinstance(exc,ValueError) and not isinstance(exc,TransientDownload) and str(exc).strip().lower() not in ("timeout","network timeout","timed out","网络超时"):
            try:
                if target.is_dir() and not any(target.iterdir()):target.rmdir()
            except OSError:pass
            raise
        if target!=folder:raise ValueError("重试仍超时，停止并核对客户端") from exc
        marker=folder/"transient.json"
        temp=folder/".transient.tmp"
        temp.write_text(json.dumps(dynamic.descriptor(t,items[0],r)),"utf8")
        temp.replace(marker)
        raise TransientDownload("下载超时；网络恢复后可再次调用同一项，复核权限后最多重试一次") from exc
    p=Path(result.get("path") or ".").resolve()
    ok=(str(result.get("resource_id"))==rid and p.is_relative_to(target.resolve()) and p.exists()
        and (catalog._inspect_version(p,t)["downloaded"] if p.is_dir() else p.stat().st_size>0))
    if ok:
        ref_file=folder/"package.ref"
        ref_file.write_text(str(p.relative_to(folder.resolve())),"utf8")
        ok=bool(selected(t,rid))
        if not ok:
            ref_file.unlink(missing_ok=True)
        catalog.clear_cache()
        r["selected_package"]=ok
        if ok:
            dynamic.record(t,items[0],r)
            r["next_step"]="probe_online_resource"
        if t=="sticker" and ok:r["next_step"]="probe_online_resource"
    return dict(**r,status="local_package_only" if ok else "payload_unverified",download_attempted=True,
        package_path=str(p) if ok else None,stop_further_action=not ok,render_verified=False)

def cache_hit(t,rid,version,eid=None):
    if not re.fullmatch(r"[0-9a-fA-F]{32}",version):return None
    root=catalog.get_cache_root()
    for value in (rid,eid):
        if not str(value or "").isdecimal():continue
        p=root/"effect"/str(value)/version
        if p.is_dir() and p.resolve().is_relative_to(root.resolve()) and catalog._inspect_version(p,t)["downloaded"]:return p
    return None

def selected(t,rid):
    if t not in KINDS or not re.fullmatch("[0-9]{1,24}",rid):return None
    base=(engine.BASE_DIR/"selected"/t/rid).resolve()
    marker=base/"package.ref"
    if not marker.is_file():
        pointer=base/"cache.ref"
        if not pointer.is_file():return None
        try:
            raw_rel=pointer.read_text("utf8").strip()
            if not raw_rel:return None
            rel=Path(raw_rel)
            if len(rel.parts)!=3 or rel.parts[0]!="effect":return None
            hit=cache_hit(t,rid,rel.name,rel.parts[1])
            return hit if hit and hit.relative_to(catalog.get_cache_root())==rel else None
        except OSError:
            return None
    try:
        raw_ref=marker.read_text("utf8").strip()
        if not raw_ref:return None
        p=(base/raw_ref).resolve()
        if p.is_relative_to(base) and p.is_dir() and catalog._inspect_version(p,t)["downloaded"]:return p
        if p.is_relative_to(base) and p.is_file() and p.stat().st_size and t=="font" and p.suffix.lower() in (".ttf",".otf",".ttc"):return p
    except OSError:
        return None
    return None

def bind_selected(dc_file,verified):
    """Only modify the freshly compiled staging draft. Never rewrite an existing client draft."""
    if not (engine.BASE_DIR/"selected").is_dir():return
    data=json.loads(dc_file.read_text("utf8"));mats=data["materials"];changed=False
    def bind(item,t):
        nonlocal changed
        if (t,str(item.get("resource_id",""))) not in verified:return
        p=selected(t,str(item.get("resource_id","")))
        if p:
            item["path"]=p.as_posix()
            changed=True
    for item in mats.get("stickers",[]):bind(item,"sticker")
    for item in mats.get("effects",[]):
        if item.get("type")=="filter":bind(item,"filter")
    for item in mats.get("video_effects",[]):bind(item,"effect")
    for group in mats.get("material_animations",[]):
        for item in group.get("animations",[]):
            bind(item,"anim_video" if item.get("material_type")=="video" else "anim_text")
    for item in mats.get("texts",[]):
        content=catalog.obj(item.get("content"))
        for style in content.get("styles",[]):
            font=style.get("font") or {}
            if ("font",str(font.get("id",""))) not in verified:continue
            p=selected("font",str(font.get("id","")))
            if not p:continue
            files=[p] if p.is_file() else [x for x in p.rglob("*") if x.is_file() and x.suffix.lower() in (".ttf",".otf",".ttc")]
            if len(files)!=1:raise ValueError("所选字体含多个或缺少字库，禁止自动猜测")
            if len(files)==1:
                font["path"]=files[0].as_posix()
                item["content"]=json.dumps(content,ensure_ascii=False)
                changed=True
    if changed:dc_file.write_text(json.dumps(data,ensure_ascii=False,separators=(",",":")),"utf8")
