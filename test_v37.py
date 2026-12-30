"""3.7 offline regressions. Only temporary projects and local synthetic fixtures."""
import array
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))
home = tempfile.TemporaryDirectory(prefix="jy37-离线 ")
base = Path(home.name).resolve()
drafts = base / "草稿箱"
drafts.mkdir()
os.environ.update(LOCAL_JIANYING_HOME=str(base), LOCAL_JIANYING_CACHE_DIR=str(base/"cache"),
                  LOCAL_JIANYING_DRAFTS_DIR=str(drafts))
from local_jianying_mcp import engine as e, server, sync_guard as sg, native_bridge as nb, timecode, review_repair

media = base/"有声测试片.mp4"


def setUpModule():
    subprocess.run([e.get_ffmpeg_path(), "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                    "testsrc2=s=160x90:r=30:d=4", "-f", "lavfi", "-i",
                    "sine=frequency=600:sample_rate=48000:duration=4", "-c:v", "libx264",
                    "-c:a", "aac", str(media)], check=True, timeout=30)


def tearDownModule():
    home.cleanup()


def create(k, fps=30):
    e.create_project(k,160,90,fps,auto_sync_jianying=False)


def synced(k):
    return Path(e.sync_to_jianying(k)["draft_path"]) / "draft_content.json"


def caption(k):
    create(k)
    n = e.add_text_clip(k, "甲", 0, 2)["node_id"]
    return n, synced(k)


def merge(k):
    p = sg.preview_draft_sync(k)
    return sg.commit_draft_sync(k, p["project_revision"], p["expected_draft_hash"], commit=True)


def state(k, path):
    return [f.read_bytes() for f in (path, e._project_file(k), sg._baseline_file(k))]


class Timeline(unittest.TestCase):
    def test_frame_patch(self):
        k = "按帧修正"
        create(k, 25)
        n = e.add_video_clip(k,str(media), start_frame=0,duration_frames=25,source_start_frame=0)
        x = e.update_node(k,n["node_id"],dict(start_frame=10,duration_frames=15,source_start_frame=9))
        self.assertEqual((x["start_sec"],x["duration_sec"],x["source_start_sec"],x["source_start_us"]),(.4,.6,.3,300000))
        d = json.loads(synced(k).read_bytes())["tracks"][0]["segments"][0]
        self.assertEqual(d["target_timerange"],dict(start=400000,duration=600000))
        self.assertEqual(d["source_timerange"]["start"],300000)

    def test_bad_patch_no_write(self):
        k = "越界保护"
        create(k)
        n = e.add_video_clip(k,str(media),duration_sec=1)
        old = e._project_file(k).read_bytes()
        for change in (dict(start_frame=-1),dict(duration_frames=0),dict(duration_frames=1.5),
                       dict(start_frame=1,start_sec=3),dict(source_start_us=-1),dict(source_start_sec=3.8),
                       dict(source_start_frame=10,source_start_us=5),dict(source_start_frame=5000)):
            with self.subTest(change=change):
                with self.assertRaises(ValueError):
                    e.update_node(k,n["node_id"],change)
                self.assertEqual(old,e._project_file(k).read_bytes())

    def test_revise_receipt(self):
        k = "预演按帧"
        create(k,25)
        n = e.add_text_clip(k,"题",0,1)
        rev = e.revision(e.load_project(k))
        args = (k,rev,"test_r",[dict(node_id=n["node_id"],patch=dict(start_frame=5,duration_frames=7))])
        a = json.loads(server.revise_timeline(*args))
        self.assertEqual(e.revision(e.load_project(k)),rev)
        b = json.loads(server.revise_timeline(*args,dry_run=False))
        self.assertEqual(a["revision"],b["revision"])
        self.assertEqual(e.load_project(k)["nodes"][0]["start_sec"],.2)

    def test_adjacent_frames(self):
        for fps in (24,30,"30000/1001","24000/1001",60):
            with self.subTest(fps=fps):
                k = "相邻"+str(fps).replace("/","_")
                create(k,fps)
                with e.edit_batch(k):
                    for j in range(12):
                        e.add_text_clip(k,"字",start_frame=j,duration_frames=1)
                d = json.loads(synced(k).read_bytes())
                self.assertEqual(len(d["tracks"]),1)
                spans = [n["target_timerange"] for n in d["tracks"][0]["segments"]]
                for j,s in enumerate(spans):
                    self.assertEqual(s["start"]+s["duration"],timecode.frame_to_us(j+1,fps))
                self.assertEqual(d["duration"],timecode.frame_to_us(12,fps))
                self.assertAlmostEqual(d["fps"],float(timecode.fps_to_fraction(fps)),places=5)

    def test_single_frame_export_and_sound(self):
        k = "连续单帧"
        from scripts.generate_v32_test_media import encode_numbered_clip,decode_barcode_frames
        testclip = encode_numbered_clip(base/"帧标.mp4",3,"cuts",30,"30",320,180,True)
        e.create_project(k,320,180,30,auto_sync_jianying=False)
        order = [0,7,3,20,8,16]
        with e.edit_batch(k):
            for i,source in enumerate(order):
                e.add_video_clip(k,str(testclip),start_frame=i,duration_frames=1,source_start_frame=source)
        p = synced(k)
        self.assertEqual(json.loads(p.read_bytes())["duration"],200000)
        exp = e.export_video(k)
        actual=e.inspect_media(exp["output_path"])
        self.assertEqual(actual["frame_count"],6)
        self.assertEqual(decode_barcode_frames(Path(exp["output_path"]),320,180),[(3,i) for i in order])
        self.assertAlmostEqual(actual["audio_duration_sec"],.2,delta=.025)

    def test_single_axis_repair(self):
        k = "仅改入点"
        create(k)
        n = e.add_video_clip(k,str(media),start_sec=.400123,duration_sec=1.004321,source_start_frame=0)
        act = dict(op="trim_or_nudge_frames",node_id=n["node_id"],delta_source_start_frames=3)
        review_repair.surgical_repair_project(k,e.revision(e.load_project(k)),[act],commit=True,recheck=False)
        x = e.load_project(k)["nodes"][0]
        self.assertEqual((x["start_sec"],x["duration_sec"],x["source_start_sec"]),(.400123,1.004321,.1))

    def test_override_export_rate(self):
        k = "换帧率不改时长"
        create(k,30)
        e.add_video_clip(k,str(media), start_frame=0,duration_frames=30,source_start_frame=0, volume=0)
        e.add_video_clip(k,str(media), start_frame=30,duration_frames=30,source_start_frame=30, volume=0)
        for rate in (25,60):
            with self.subTest(fps=rate):
                exp = e.export_video(k,fps=rate)
                actual = e.inspect_media(exp["output_path"])
                self.assertEqual((exp["expected_frames"],actual["frame_count"]),(2*rate,2*rate))
                self.assertAlmostEqual(actual["duration_sec"],2,places=2)
                self.assertTrue(json.loads(server.verify_export(k,exp["output_path"],fps=rate,full_decode=True))["passed"])

    def test_audio_trim_and_delay(self):
        k = "音频延迟"
        create(k)
        e.add_video_clip(k,str(media),start_sec=0,duration_sec=2,volume=0)
        e.add_audio_clip(k,str(media),start_sec=.5,source_start_sec=1.5,duration_sec=1,fade_in_sec=.2,fade_out_sec=.2)
        res = e.export_video(k)
        pcm = array.array("h",subprocess.check_output([e.get_ffmpeg_path(),"-v","error","-xerror","-i",res["output_path"],
                      "-vn","-ar","8000","-ac","1","-f","s16le","-"],timeout=30))
        peak = lambda t: max(map(abs,pcm[int(t*8000):int(t*8000)+200]),default=0)
        self.assertLess(peak(.2),100)
        self.assertGreater(peak(.92),2000)
        self.assertLess(peak(.51),1500)
        self.assertLess(peak(1.47),1500)

    def test_no_overlap_in_merge(self):
        k = "合并禁止穿插"
        create(k)
        n = e.add_text_clip(k,"甲",0,1)
        e.add_text_clip(k,"乙",1,1)
        path = synced(k)
        e.update_node(k,n["node_id"],{"duration_sec":1.3})
        prior = state(k,path)
        self.assertFalse(sg.preview_draft_sync(k)["can_auto_merge"])
        self.assertEqual(merge(k)["status"],"conflict_stopped")
        self.assertEqual(state(k,path),prior)


class Drafts(unittest.TestCase):
    def test_open_existing(self):
        k = "打开已有"
        _, path = caption(k)
        with patch.object(nb,"open_draft_in_jianying",return_value={"opened_directly":True}) as op:
            r = json.loads(server.open_project(k,launch_jianying=True))
            self.assertTrue(r["launched_jianying"])
            self.assertEqual(Path(op.call_args.kwargs["draft_path"]),path.parent)

    def test_no_stale_native_preview(self):
        k = "旧稿不能冒充新预览"
        n,_ = caption(k)
        e.update_node(k,n,{"text":"已经修改"})
        with patch.object(nb,"detect_jianying_installation",return_value={"lyra_available":True}), \
             patch.object(nb,"render_lyra_preview",return_value={"frames":["stale"]}) as render:
            with self.assertRaisesRegex(ValueError,"同步|版本"):
                e.preview_frames(k,renderer="lyra")
            render.assert_not_called()

    def test_exact_noop(self):
        k = "不重写"
        _, path = caption(k)
        prior = state(k,path)
        res = merge(k)
        self.assertEqual((res["status"],res["committed"]),("unchanged",False))
        self.assertEqual(state(k,path),prior)
        self.assertFalse(list(sg._sync_history_dir(k).glob("*.json")))

    def test_pull_preserves_original(self):
        k = "只回填不碰原稿"
        _, path = caption(k)
        d = json.loads(path.read_bytes())
        d["tracks"][0]["segments"][0]["clip"]["transform"]["x"] = .25
        path.write_text(json.dumps(d,indent=4),"utf-8")
        before = path.read_bytes()
        self.assertEqual(merge(k)["status"],"merged")
        self.assertEqual(path.read_bytes(),before)
        self.assertEqual(e.load_project(k)["nodes"][0]["transform_x"],.25)

    def test_bom_and_undo(self):
        k = "带签名明文"
        n,path = caption(k)
        raw = b"\xef\xbb\xbf" + b" "*48 + path.read_bytes()
        path.write_bytes(raw)
        e.update_node(k,n,{"text":"乙"})
        with patch("local_jianying_mcp.native_text.read",side_effect=AssertionError("not native")):
            self.assertEqual(sg.preview_draft_sync(k)["draft_format"],"plain_json")
            result = merge(k)
        self.assertTrue(path.read_bytes().startswith(b"\xef\xbb\xbf"))
        self.assertEqual(sg.restore_draft_sync(k,result["undo_sync_id"],True)["status"],"restored")
        self.assertEqual(path.read_bytes(),raw)

    def test_corrupt_snapshot(self):
        k = "受损快照"
        n,path = caption(k)
        e.update_node(k,n,{"text":"新版"})
        sid = merge(k)["undo_sync_id"]
        snap = sg._sync_history_dir(k)/(sid+".json")
        d = json.loads(snap.read_bytes())
        d["before_draft_bytes_b64"] = "e30="
        snap.write_text(json.dumps(d),"utf-8")
        prior = state(k,path)
        res = sg.restore_draft_sync(k,sid,commit=True)
        self.assertEqual(res["status"],"conflict_stopped")
        self.assertEqual(state(k,path),prior)

    def test_draft_duration_shrink(self):
        k = "删除尾段"
        create(k)
        e.add_text_clip(k,"一",0,1)
        n = e.add_text_clip(k,"二",1,2)
        path = synced(k)
        e.delete_node(k,n["node_id"])
        self.assertEqual(merge(k)["status"],"merged")
        self.assertEqual(json.loads(path.read_bytes())["duration"],1000000)

    def test_shared_speed(self):
        k = "共享变速"
        create(k)
        n = e.add_video_clip(k,str(media),duration_sec=1)
        path = synced(k)
        d = json.loads(path.read_bytes())
        extra = copy.deepcopy(d["tracks"][0])
        extra["id"] = "copied"
        extra["segments"][0]["id"] = "copied-segment"
        d["tracks"].append(extra)
        sm = copy.deepcopy(d["materials"]["speeds"][0])
        path.write_text(json.dumps(d),"utf-8")
        e.update_node(k,n["node_id"],{"speed":1.5})
        self.assertEqual(merge(k)["status"],"merged")
        d = json.loads(path.read_bytes())
        self.assertEqual(d["materials"]["speeds"][0],sm)
        self.assertEqual(d["tracks"][1],extra)
        self.assertNotIn(sm["id"],d["tracks"][0]["segments"][0]["extra_material_refs"])
        self.assertEqual(d["materials"]["speeds"][-1]["speed"],1.5)

    def test_locked_plain_track(self):
        k = "轨锁"
        n,path = caption(k)
        d = json.loads(path.read_bytes())
        d["tracks"][0]["lock"] = True
        path.write_text(json.dumps(d),"utf-8")
        e.update_node(k,n,{"text":"乙"})
        prior = state(k,path)
        self.assertEqual(merge(k)["status"],"conflict_stopped")
        self.assertEqual(state(k,path),prior)

    def test_missing_state_not_resurrected(self):
        k = "外部移走工程"
        create(k)
        proj = e.load_project(k)
        file = e._project_file(k)
        file.unlink()
        with self.assertRaises(FileNotFoundError):
            e.save_project(proj)
        self.assertFalse(file.exists())

    def test_silent_save_is_error(self):
        k = "吞写"
        create(k)
        pf = e._project_file(k)
        before = pf.read_bytes()
        with patch.object(Path,"replace",return_value=None):
            with self.assertRaises(OSError):
                e.add_text_clip(k,"写不进去",0,1)
        self.assertEqual(pf.read_bytes(),before)


class Compatibility(unittest.TestCase):
    def test_unique_template_identity(self):
        from local_jianying_mcp import templates
        _,path=caption("Root_copy")
        before=path.read_bytes()
        res=templates.batch_from_template(str(path.parent),[dict(output_draft_name=f"批量{i}") for i in range(2)])
        self.assertEqual(res["succeeded"],2,res)
        copies=[path.parent]+[Path(r["draft_path"]) for r in res["results"]]
        ids=[json.loads((d/"draft_content.json").read_bytes())["id"] for d in copies]
        meta=[json.loads((d/"draft_meta_info.json").read_bytes()) for d in copies]
        self.assertEqual(len(set(ids)),3)
        self.assertEqual(len({m["draft_id"] for m in meta}),3)
        self.assertEqual([m["draft_name"] for m in meta],[d.name for d in copies])
        self.assertEqual(path.read_bytes(),before)

    def test_bom_inventory(self):
        from local_jianying_mcp import templates
        _,path=caption("BOM_in_list")
        path.write_bytes(b"\xef\xbb\xbf"+b" "*64+path.read_bytes())
        draft = next(x for x in e.list_projects()["jianying_drafts_sample"] if x["draft_name"]=="BOM_in_list")
        self.assertEqual(draft["draft_format"],"plain_json")
        self.assertTrue(templates.analyze_reference_draft(str(path.parent))["readable"])

    def test_variant_after_append(self):
        from local_jianying_mcp import variants
        k="新增轨"
        _,path=caption(k)
        e.add_text_clip(k,"新增",2,1)
        before = state(k,path)
        self.assertEqual(merge(k)["status"],"conflict_stopped")
        other=variants.create_project_variant(k,"new")["variant_project_id"]
        self.assertIsNone(e.load_project(other)["last_synced_draft"])
        self.assertEqual(len(e.load_project(other)["nodes"]),2)
        self.assertNotEqual(synced(other),path)
        self.assertEqual(state(k,path),before)
        path.write_bytes(path.read_bytes()+b" ")
        with self.assertRaises(ValueError):
            variants.create_project_variant(k,"hand")

    def test_stale_comparison(self):
        k="过期对照"
        n,_=caption(k)
        e.update_node(k,n,{"text":"乙"})
        with patch.object(nb,"render_lyra_preview",return_value={}) as render:
            with self.assertRaises(server.ToolError):
                server.preview_timeline_visual(project_id=k,compare_without="text-style")
            render.assert_not_called()

    def test_timing_null_and_alias(self):
        k="移动帧"
        create(k)
        n=e.add_video_clip(k,str(media),start_frame=1,duration_frames=30,source_start_frame=5)
        r=e.update_node(k,n["node_id"],dict(start_sec=.27,source_start_sec=.23,duration_sec=.75))
        self.assertTrue(all(r.get(key) is None for key in ("start_frame","source_start_us","source_start_frame","duration_frames")))
        self.assertEqual(sg._node_timing_us(r,e.load_project(k)),(270000,750000,230000,750000))

    def test_preview_move_merge(self):
        k="帧边界移动"
        create(k,24)
        n=e.add_text_clip(k,"甲",start_frame=0,duration_frames=1)
        path=synced(k)
        e.update_node(k,n["node_id"],dict(start_frame=1))
        self.assertEqual(merge(k)["status"],"merged")
        d=json.loads(path.read_bytes())
        self.assertEqual(d["tracks"][0]["segments"][0]["target_timerange"],dict(start=41667,duration=41666))
        self.assertFalse(sg.preview_draft_sync(k)["user_changes"])

    def test_project_guard_propagates_errors(self):
        create("err")
        with self.assertRaisesRegex(ImportError,"inner"):
            with e.project_guard("err"):
                raise ImportError("inner")
        with e.project_guard("err"):
            pass

    def test_same_revision_receipt_not_inherited(self):
        from local_jianying_mcp import variants
        k="独立重试"
        create(k)
        kw=dict(request_id="task1",auto_sync_jianying=False)
        server.apply_edit_plan(k,dict(text_clips=[dict(text="主",start_sec=0,duration_sec=1)]),**kw)
        other=variants.create_project_variant(k,"B")["variant_project_id"]
        server.apply_edit_plan(other,dict(text_clips=[dict(text="支",start_sec=1,duration_sec=1)]),**kw)
        self.assertEqual(len(e.load_project(other)["nodes"]),2)
        self.assertEqual(len(e.load_project(k)["nodes"]),1)


class Batch(unittest.TestCase):
    def test_replay_and_signature(self):
        k = "批量重试"
        create(k)
        rev = e.revision(e.load_project(k))
        plan = {"text_clips":[{"text":"字幕","start_sec":0,"duration_sec":1}]}
        kwargs = dict(auto_sync_jianying=False,request_id="retry_1",expected_revision=rev)
        first = json.loads(server.apply_edit_plan(k,plan,**kwargs))
        retry = json.loads(server.apply_edit_plan(k,plan,**kwargs))
        self.assertEqual(first["added"],retry["added"])
        self.assertEqual(retry["status"],"already_applied")
        self.assertEqual(len(e.load_project(k)["nodes"]),1)
        with self.assertRaises(server.ToolError):
            server.apply_edit_plan(k,plan,**dict(kwargs,request_id="retry_2"))
        with self.assertRaises(server.ToolError):
            server.apply_edit_plan(k,plan,**kwargs,replace_existing=True)

    def test_partial_success_explicit(self):
        k = "只保存未同步"
        create(k)
        plan = {"text_clips":[{"text":"甲","start_sec":0,"duration_sec":1}]}
        with patch.object(server,"sync_to_jianying",side_effect=OSError("draft in use")):
            a = json.loads(server.apply_edit_plan(k,plan,request_id="batch_once"))
        self.assertEqual(a["status"],"saved_sync_failed")
        self.assertTrue(a["managed_saved"])
        b = json.loads(server.apply_edit_plan(k,plan,request_id="batch_once"))
        self.assertEqual(b["status"],"already_applied")
        self.assertEqual(len(e.load_project(k)["nodes"]),1)
        self.assertFalse((drafts/k).exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
