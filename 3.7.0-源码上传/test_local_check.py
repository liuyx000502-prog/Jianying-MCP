import sys, tempfile,os,json,subprocess
from pathlib import Path
if __name__ == "__main__":
    os.chdir(Path(__file__).resolve().parent)
    with tempfile.TemporaryDirectory() as d:
        os.environ['LOCAL_JIANYING_HOME']=d
        os.environ['LOCAL_JIANYING_DRAFTS_DIR']=d
        import server, engine
        print(engine.detect_jianying_exe())
        server.create_project('验收')
        clip=dict(text="测试",start_sec=0,duration_sec=2)
        server.apply_edit_plan('验收',{'text_clips':[clip]})
        print(server.review_timeline('验收'))
        a=Path(d)/'验收'/'draft_content.json'
        original=a.read_bytes()
        pv=json.loads(server.sync_to_jianying('验收'))
        assert pv["status"]=="preview" and not pv["committed"]
        assert Path(pv["draft_path"]).resolve()==a.parent.resolve() and not (Path(d)/"验收_v02").exists()
        assert a.read_bytes()==original
        try:server.sync_to_jianying('验收',allow_replace=True)
        except Exception as e:assert '不直接替换' in str(e)
        else:raise AssertionError
        assert a.read_bytes()==original
        before=engine.load_project('验收')
        try: server.apply_edit_plan('验收',{'text_clips':[clip,{}]},True)
        except TypeError: pass
        else: raise AssertionError
        assert engine.load_project('验收')==before
        print("rollback + backup OK")
        p_rpc=subprocess.Popen([sys.executable,"-E","-s","-B","-X","utf8","server.py"],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,encoding="utf8")
        try:
            p_rpc.stdin.write(json.dumps(dict(jsonrpc="2.0",id=1,method="initialize",params=dict(protocolVersion="2025-06-18",capabilities={},clientInfo=dict(name="test",version="1"))))+"\n")
            p_rpc.stdin.flush()
            init_msg=json.loads(p_rpc.stdout.readline())
            assert init_msg["id"]==1 and init_msg["result"]["serverInfo"]["version"]=="3.7.0", init_msg
            p_rpc.stdin.write(json.dumps(dict(jsonrpc="2.0",method="notifications/initialized"))+"\n")
            p_rpc.stdin.write(json.dumps(dict(jsonrpc="2.0",id=2,method="tools/list",params={}))+"\n")
            p_rpc.stdin.flush()
            list_msg=json.loads(p_rpc.stdout.readline())
            assert list_msg["id"]==2, list_msg
            tools = list_msg["result"]["tools"]
        finally:
            p_rpc.stdin.close()
            p_rpc.wait(timeout=15)
        names = {t['name'] for t in tools}
        expected = {
            "discover_visible_resource_panel",
            'get_environment_state','list_projects','create_project','open_project',
            'inspect_media','analyze_clip_quality','find_nodes','list_jianying_assets','list_transitions',
            'add_video_clip','add_audio_clip','auto_duck_bgm','add_text_clip','import_srt',
            'update_node','delete_node','apply_edit_plan','sync_to_jianying',
            'preview_frames','export_video','review_timeline','revise_timeline',
            'export_subtitles','verify_export','search_resources',
            'preview_resource','preflight_project_resources',
            'prepare_resource_probe_draft','verify_resource_download',
            'analyze_reference_draft','batch_from_template','inspect_draft_compatibility',
            'analyze_talking_head','apply_talking_head_cut',
            'remember_local_resource','inspect_probe_panel','download_probe_resource',
            'list_text_presets','add_eased_keyframes',
            'export_timeline_xml','ripple_edit_timeline','preview_resources_grid',
            'preview_timeline_visual','read_native_draft','download_official_material','explore_online_resources','add_selected_sticker','probe_online_resource','review_online_probe','apply_online_resource',
            'export_native_video',
        }
        expected.update(['production_preflight','repair_project','restore_revision','inspect_delivery','effect_evidence'])
        expected.update([
            'convert_timecode','nudge_clip_frames','preview_draft_sync','commit_draft_sync','restore_draft_sync',
            'preview_timeline_clip','query_native_export_status','scan_media_library','relink_project_media',
            'analyze_cut_continuity','get_motion_capabilities','apply_linked_keyframes','set_node_speed_curve',
            'format_chinese_subtitles','inspect_subtitle_layout','smart_duck_audio','apply_jl_cut','inspect_audio_mix',
            'analyze_shot_color','preview_color_match','inspect_resource_status','create_project_variant',
            'list_project_variants','compare_project_variants','select_project_variant','restore_variant_baseline',
            'audit_project_issues','surgical_repair_project',
        ])
        assert len(tools)==85 and names==expected, (len(tools), names ^ expected)
        print('tools',len(tools))

