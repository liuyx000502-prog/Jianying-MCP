"""V2.4 regression tests: catalog states, cover preview safety, preflight, probe draft & verification."""
from __future__ import annotations

import base64
import io
import json
import os
import sqlite3
import tempfile
import urllib.error
from pathlib import Path
from unittest import mock

# Minimal valid 1x1 PNG bytes
PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _create_mock_rp_db(cache_root: Path, items: list[dict], effect_rows: list[tuple] | None = None) -> Path:
    db_dir = cache_root / "ressdk_db" / "10000000000000000001"
    db_dir.mkdir(parents=True, exist_ok=True)
    db_path = db_dir / "rp.db"
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE effect (panel_name TEXT, id TEXT, effect_id TEXT, resource_id TEXT, title TEXT, json_str TEXT)"
    )
    conn.execute("CREATE TABLE http_cache (timestamp INTEGER, response_body TEXT)")
    for row in effect_rows or []:
        conn.execute("INSERT INTO effect VALUES (?,?,?,?,?,?)", row)
    if items:
        body = json.dumps({"data": {"effect_item_list": items}}, ensure_ascii=False)
        conn.execute("INSERT INTO http_cache VALUES (1000, ?)", (body,))
    conn.commit()
    conn.close()
    return db_path


def _item(
    rid: str,
    title: str,
    effect_type: int = 1,
    effect_id: str | None = None,
    is_vip: bool = False,
    is_expired: bool = False,
    cover_small: str | None = None,
) -> dict:
    ca: dict = {
        "id": rid,
        "title": title,
        "effect_type": effect_type,
        "extra": json.dumps({"is_vip": is_vip, "is_expired": is_expired}),
    }
    if effect_id is not None:
        ca["effect_id"] = effect_id
    if cover_small is not None:
        ca["cover_url"] = {"small": cover_small}
    return {"common_attr": ca}


class _FakeResponse:
    def __init__(self, body: bytes, content_type: str = "image/png", url: str = "https://lf3-effectcdn-tos.byteeffecttos.com/a.png"):
        self._buf = io.BytesIO(body)
        self.headers = {"Content-Type": content_type}
        self._url = url

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def geturl(self) -> str:
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def main() -> None:
    os.chdir(Path(__file__).resolve().parent)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        home_dir = root / "home"
        drafts_dir = root / "drafts"
        cache_empty = root / "cache_missing"
        home_dir.mkdir()
        drafts_dir.mkdir()

        os.environ["LOCAL_JIANYING_HOME"] = str(home_dir)
        os.environ["LOCAL_JIANYING_DRAFTS_DIR"] = str(drafts_dir)
        os.environ["LOCAL_JIANYING_CACHE_DIR"] = str(cache_empty)

        import engine
        import server
        from local_jianying_mcp import catalog

        # 1. Empty / missing cache root: library items are catalog_only, downloaded=False
        r_empty = json.loads(server.search_resources("video_intro", limit=5, refresh=True))
        assert r_empty["total"] > 0
        assert all(x["resource_status"] == "catalog_only" and not x["downloaded"] for x in r_empty["items"])
        assert json.loads(server.search_resources("flower", cached_only=True))["total"] == 0

        # 2. Build rich mock cache with all edge cases
        cache_dir = root / "cache"
        cache_dir.mkdir()
        os.environ["LOCAL_JIANYING_CACHE_DIR"] = str(cache_dir)

        signed_secret = "https://p3-heycan-jy-sign.byteimg.com/cover.png?x-expires=1700000000&x-signature=TOPSECRET999"
        untrusted_url = "https://evil.example.com/cover.png?sig=BAD"

        items = [
            _item("900001", "完整花字", effect_type=1, effect_id="900001", is_vip=True, cover_small=signed_secret),
            _item("900002", "空目录花字", effect_type=1, is_vip=False),
            _item("900003", "仅封面花字", effect_type=1, is_vip=False),
            _item("900004", "损坏花字", effect_type=1, is_vip=False),
            _item("900005", "缺失花字", effect_type=1, effect_id="990005", is_vip=True, cover_small=signed_secret),
            _item("900006", "过期花字", effect_type=1, is_expired=True),
            _item("900007", "重名花字", effect_type=1),
            _item("900008", "重名花字", effect_type=1),
            _item("900009", "非受信封面花字", effect_type=1, cover_small=untrusted_url),
            _item("900010", "样式型花字", effect_type=1),
            _item("900011", "动图型花字", effect_type=1),
            _item("910001", "完整气泡", effect_type=49, effect_id="910099", is_vip=False),
            _item("920001", "半成品动画", effect_type=13, effect_id="920001", is_vip=True),
            _item("7707545393730522418", "纵深显影", effect_type=13, effect_id="7707545393730522418", is_vip=True),
            _item("7042278078415901192", "电视故障_II_面板", effect_type=19, effect_id="7042278078415901192", is_vip=True),
        ]
        _create_mock_rp_db(cache_dir, items)

        # 900001: valid_payload + local cover
        d1 = cache_dir / "artistEffect" / "900001" / "ver1"
        d1.mkdir(parents=True)
        (d1 / "config.json").write_text('{"version":"1.0"}', encoding="utf-8")
        (d1 / "infoSticker.lua").write_text("return {}", encoding="utf-8")
        (d1 / "cover_icon.png").write_bytes(PNG_1X1)

        # 900002: empty dir + modity_time marker only -> incomplete
        d2 = cache_dir / "artistEffect" / "900002"
        d2.mkdir(parents=True)
        (d2 / "abc_modity_time.txt").write_text("12345", encoding="utf-8")

        # 900003: cover only, no config/payload -> incomplete
        d3 = cache_dir / "artistEffect" / "900003" / "ver1"
        d3.mkdir(parents=True)
        (d3 / "cover_icon.png").write_bytes(PNG_1X1)

        # 900004: corrupted JSON config -> incomplete
        d4 = cache_dir / "artistEffect" / "900004" / "ver1"
        d4.mkdir(parents=True)
        (d4 / "config.json").write_text("{broken json", encoding="utf-8")
        (d4 / "infoSticker.lua").write_text("return {}", encoding="utf-8")

        # 900010: TextStyle flower (config.json + effectStyle.json) -> valid_payload
        d10 = cache_dir / "artistEffect" / "900010" / "ver1"
        d10.mkdir(parents=True)
        (d10 / "config.json").write_text('{"effect":{"Link":[{"type":"TextStyle"}]}}', encoding="utf-8")
        (d10 / "effectStyle.json").write_text('{"text":{"fill":"#FFFFFF"}}', encoding="utf-8")

        # 900011: GIF flower (config.json + final.gif) -> valid_payload
        d11 = cache_dir / "artistEffect" / "900011" / "ver1"
        d11.mkdir(parents=True)
        (d11 / "config.json").write_text('{"effect":{"Link":[{"type":"InfoSticker","path":"final.gif"}]}}', encoding="utf-8")
        (d11 / "final.gif").write_bytes(b"GIF89a\x01\x00\x01\x00\x00\x00\x00;")

        # 910001 (effect_id=910099): valid bubble under effect/<effect_id>
        d_bub = cache_dir / "effect" / "910099" / "ver1" / "InfoSticker"
        d_bub.mkdir(parents=True)
        (cache_dir / "effect" / "910099" / "ver1" / "content.json").write_text('{"ok":true}', encoding="utf-8")
        (d_bub / "asset.png").write_bytes(PNG_1X1)

        # 920001: config.json + extra.json + EMPTY AmazingFeature -> MUST remain incomplete!
        d_inc = cache_dir / "effect" / "920001" / "ver1" / "AmazingFeature"
        d_inc.mkdir(parents=True)
        (cache_dir / "effect" / "920001" / "ver1" / "config.json").write_text('{"version":"1.0"}', encoding="utf-8")
        (cache_dir / "effect" / "920001" / "ver1" / "extra.json").write_text('{"panel":"video"}', encoding="utf-8")

        # 7707545393730522418: config.json + extra.json + nested AmazingFeature/lua/seek.lua -> valid_payload
        d_deep = cache_dir / "effect" / "7707545393730522418" / "ver1" / "AmazingFeature" / "lua"
        d_deep.mkdir(parents=True)
        (cache_dir / "effect" / "7707545393730522418" / "ver1" / "config.json").write_text('{"version":"1.0"}', encoding="utf-8")
        (cache_dir / "effect" / "7707545393730522418" / "ver1" / "extra.json").write_text('{"panel":"video"}', encoding="utf-8")
        (d_deep / "seek.lua").write_text("return {}", encoding="utf-8")

        # 3. Verify search_resources states, cached_only fix, dual-ID lookup, zero signed URL leakage
        all_flowers_raw = server.search_resources("flower", refresh=True, limit=50)
        assert "TOPSECRET999" not in all_flowers_raw and "x-signature" not in all_flowers_raw
        all_flowers = json.loads(all_flowers_raw)
        by_id = {x["resource_id"]: x for x in all_flowers["items"]}

        assert by_id["900001"]["resource_status"] == "valid_payload" and by_id["900001"]["downloaded"] is True
        assert by_id["900002"]["resource_status"] == "incomplete" and by_id["900002"]["downloaded"] is False
        assert by_id["900003"]["resource_status"] == "incomplete" and by_id["900003"]["downloaded"] is False
        assert by_id["900004"]["resource_status"] == "incomplete" and "损坏" in by_id["900004"]["cache_reason"]
        assert by_id["900005"]["resource_status"] == "missing" and by_id["900005"]["compilable"] is True
        assert by_id["900006"]["resource_status"] == "expired" and by_id["900006"]["compilable"] is False
        assert by_id["900010"]["resource_status"] == "valid_payload" and by_id["900010"]["downloaded"] is True
        assert by_id["900011"]["resource_status"] == "valid_payload" and by_id["900011"]["downloaded"] is True

        cached_only = json.loads(server.search_resources("flower", cached_only=True))
        assert {x["resource_id"] for x in cached_only["items"]} == {"900001", "900010", "900011"}

        # Verify config.json + extra.json with empty AmazingFeature is rejected as incomplete, while nested AmazingFeature passes
        va_all = json.loads(server.search_resources("video_animation", limit=20))
        va_by_id = {x["resource_id"]: x for x in va_all["items"]}
        assert va_by_id["920001"]["resource_status"] == "incomplete" and va_by_id["920001"]["downloaded"] is False
        assert va_by_id["7707545393730522418"]["resource_status"] == "valid_payload" and va_by_id["7707545393730522418"]["downloaded"] is True
        assert va_by_id["7707545393730522418"]["compilable"] is False  # Panel-only observed ID, never fake compilable

        # Cross-category resource_id collision guard (7042278078415901192 is both transition and text_outro; 6766524209620324877 is two fonts)
        tr_hit = json.loads(server.search_resources("transition", resource_id="7042278078415901192"))["items"]
        to_hit = json.loads(server.search_resources("text_outro", resource_id="7042278078415901192"))["items"]
        assert len(tr_hit) == 1 and tr_hit[0]["source"] == "library+panel" and tr_hit[0]["panel_title"] == "电视故障_II_面板"
        assert len(to_hit) == 1 and to_hit[0]["name"] == "放大_II" and to_hit[0].get("panel_title") != "电视故障_II_面板"
        dup_fonts = json.loads(server.search_resources("font", resource_id="6766524209620324877"))["items"]
        assert {f["name"] for f in dup_fonts} >= {"子どもたち", "玩童体"}

        # Lookup separately by resource_id vs effect_id
        by_eid = json.loads(server.search_resources("flower", effect_id="990005"))
        assert len(by_eid["items"]) == 1 and by_eid["items"][0]["resource_id"] == "900005"
        bub_by_eid = json.loads(server.search_resources("bubble", effect_id="910099"))
        assert len(bub_by_eid["items"]) == 1 and bub_by_eid["items"][0]["downloaded"] is True

        # 4. preview_resource: local cover preferred, cover-only still marked incomplete, ambiguous & not_found
        pv_local = server.preview_resource("flower", resource_id="900001")
        assert len(pv_local) == 2 and pv_local[1].type == "image" and pv_local[1].mime_type == "image/png"
        pv_local_meta = json.loads(pv_local[0].text)
        assert pv_local_meta["cover_source"] == "local_cache" and pv_local_meta["timeline_insert_allowed"] is False

        pv_cover_only = server.preview_resource("flower", resource_id="900003")
        assert len(pv_cover_only) == 2
        pv_co_meta = json.loads(pv_cover_only[0].text)
        assert pv_co_meta["resource_status"] == "incomplete" and pv_co_meta["downloaded"] is False

        pv_amb = server.preview_resource("flower", name="重名花字")
        assert len(pv_amb) == 1 and json.loads(pv_amb[0].text)["ambiguous"] is True

        pv_nf = server.preview_resource("flower", resource_id="888888")
        assert len(pv_nf) == 1 and json.loads(pv_nf[0].text)["status"] == "not_found"

        # Untrusted cover URL is ignored when indexing -> no_cover_metadata
        pv_untrusted = server.preview_resource("flower", resource_id="900009")
        assert len(pv_untrusted) == 1 and json.loads(pv_untrusted[0].text)["cover_status"] == "no_cover_metadata"

        # Remote trusted HTTPS cover: expired HTTP 403 must not leak signature
        with mock.patch("urllib.request.OpenerDirector.open", side_effect=urllib.error.HTTPError(signed_secret, 403, "Forbidden", {}, None)):
            pv_exp = server.preview_resource("flower", resource_id="900005", allow_remote=True)
            assert len(pv_exp) == 1
            assert "TOPSECRET999" not in pv_exp[0].text
            assert json.loads(pv_exp[0].text)["cover_status"] == "expired"

        # Remote network unavailable must not leak signature
        with mock.patch("urllib.request.OpenerDirector.open", side_effect=urllib.error.URLError("offline")):
            pv_net = server.preview_resource("flower", resource_id="900005", allow_remote=True)
            assert len(pv_net) == 1
            assert "TOPSECRET999" not in pv_net[0].text
            assert json.loads(pv_net[0].text)["cover_status"] == "network_unavailable"

        # Remote trusted HTTPS cover success returns ImageContent and still downloaded=False
        with mock.patch("urllib.request.OpenerDirector.open", return_value=_FakeResponse(PNG_1X1)):
            pv_ok = server.preview_resource("flower", resource_id="900005", allow_remote=True)
            assert len(pv_ok) == 2 and pv_ok[1].type == "image"
            pv_ok_meta = json.loads(pv_ok[0].text)
            assert pv_ok_meta["cover_source"] == "official_panel_https"
            assert pv_ok_meta["downloaded"] is False
            assert "TOPSECRET999" not in pv_ok[0].text

        # 5. preflight_project_resources: missing/incomplete/downloaded + no cross-category substitution
        server.create_project("预检测试")
        with mock.patch("local_jianying_mcp.dynamic.legacy_rights"):
            server.add_text_clip("预检测试", "已下载花字", 0, 2, flower="900001", role="title")
        with mock.patch("local_jianying_mcp.online.membership",return_value="not_member"):
            try:server.add_text_clip("预检测试", "缺失花字", 2, 2, flower="900005", role="subtitle")
            except Exception as exc:assert "没有会员权益" in str(exc)
            else:raise AssertionError("VIP flower should stop")
        with mock.patch("local_jianying_mcp.dynamic.legacy_rights"):
            server.add_text_clip("预检测试", "缺失花字", 2, 2, flower="900005", role="subtitle")
        server.add_text_clip("预检测试", "损坏花字", 4, 2, flower="900004", role="note")
        # Inject a cross-category wrong animation name directly into project JSON to test preflight guard
        proj = engine.load_project("预检测试")
        proj["nodes"][0]["intro_animation"] = "叠化"  # transition name, NOT text_intro!
        with mock.patch("local_jianying_mcp.dynamic.legacy_rights"):engine.save_project(proj)

        pf = json.loads(server.preflight_project_resources("预检测试"))
        assert pf["all_downloaded"] is False
        assert pf["client_verified"] is False
        unready_fields = {(x["field"], x["resource_status"]) for x in pf["missing_or_unready"]}
        assert ("flower", "missing") in unready_fields
        assert ("flower", "incomplete") in unready_fields
        assert ("intro_animation", "not_found") in unready_fields
        missing_flower = next(x for x in pf["missing_or_unready"] if x["resource_id"] == "900005")
        assert any(a["resource_id"] == "900001" for a in missing_flower["alternatives"])
        wrong_cat = next(x for x in pf["missing_or_unready"] if x["field"] == "intro_animation")
        assert "transition" in wrong_cat.get("wrong_category_hits", [])

        # 6. prepare_resource_probe_draft + window context + post-download auto-apply + auth/login stops
        from local_jianying_mcp import resources as res_mod
        from mcp.server.mcpserver.exceptions import ToolError

        before_proj = engine.load_project("预检测试")
        # Simulate user switching away from Jianying to Explorer
        with mock.patch.object(
            res_mod,
            "_list_visible_windows",
            return_value=(200, [{"hwnd": 100, "class_name": "QQuickWindow", "title": "剪映专业版"}, {"hwnd": 200, "class_name": "CabinetWClass", "title": "资源管理器"}]),
        ):
            with mock.patch("local_jianying_mcp.dynamic.legacy_rights"):  # synthetic window/metadata fixture only
                probe = json.loads(server.prepare_resource_probe_draft("flower", resource_id="900005"))
            assert probe["window_context"]["user_switched_window"] is True
            assert probe["window_context"]["context_status"] == "user_switched_window"
            assert probe["window_context"]["allow_auto_click"] is False

        # Simulate Jianying foreground on user's formal fish-oil draft -> other_draft_active
        with mock.patch.object(
            res_mod,
            "_list_visible_windows",
            return_value=(100, [{"hwnd": 100, "class_name": "QQuickWindow", "title": "剪映专业版 - 健康源_鱼油软胶囊车间_15秒"}]),
        ):
            ctx_other = res_mod.inspect_jianying_window_context(expected_draft_name=probe["probe_draft_name"])
            assert ctx_other["context_status"] == "other_draft_active" and ctx_other["allow_auto_click"] is False

        # Simulate browser/IDE window whose title mentions "Jianying MCP" -> must NEVER be mistaken for JianyingPro.exe!
        with mock.patch.object(
            res_mod,
            "_list_visible_windows",
            return_value=(300, [{"hwnd": 300, "class_name": "Chrome_WidgetWin_1", "title": "Jianying MCP - Antigravity", "process_name": "Antigravity.exe"}]),
        ):
            ctx_ide = res_mod.inspect_jianying_window_context(expected_draft_name=probe["probe_draft_name"])
            assert ctx_ide["jianying_running"] is False and ctx_ide["context_status"] == "not_running"

        assert probe["isolated"] is True and probe["touched_user_projects"] is False
        assert probe["trial_write_mode"] == "native_param_written"
        assert (Path(probe["probe_draft_path"]) / "draft_content.json").is_file()
        assert engine.load_project("预检测试") == before_proj

        # Panel-only video_animation (compilable=False, e.g. 7707545393730522418) must ALSO build an isolated carrier probe draft
        # without polluting drafts_dir with *_assets folders!
        with mock.patch("local_jianying_mcp.dynamic.legacy_rights"):  # synthetic window/metadata fixture only
            probe_va = json.loads(server.prepare_resource_probe_draft("video_animation", resource_id="7707545393730522418"))
        assert probe_va["trial_write_mode"] == "carrier_clip_for_client_download"
        assert probe_va["resource"]["compilable"] is False
        assert all((p / "draft_content.json").is_file() for p in drafts_dir.iterdir() if p.is_dir()), list(drafts_dir.iterdir())

        # Before download: record not_logged_in & paid_prompt stops
        v_login = json.loads(
            server.verify_resource_download(
                "flower",
                resource_id="900005",
                probe_draft_name=probe["probe_draft_name"],
                observed_issue="not_logged_in",
                client_note="弹出登录框",
            )
        )
        assert v_login["verified"] is False and v_login["stop_further_action"] is True and "未登录" in v_login["hint"]

        v_paid = json.loads(
            server.verify_resource_download("flower", resource_id="900005", observed_issue="paid_prompt")
        )
        assert v_paid["stop_further_action"] is True and "零付费" in v_paid["hint"]

        # Simulate Jianying downloading valid payload AND auto-applying/saving (encrypting) the isolated probe draft
        d5 = cache_dir / "artistEffect" / "900005" / "ver1"
        d5.mkdir(parents=True)
        (d5 / "config.json").write_text('{"ok":true}', encoding="utf-8")
        (d5 / "infoSticker.lua").write_text("return {}", encoding="utf-8")
        (Path(probe["probe_draft_path"]) / "draft_content.json").write_bytes(b"ENC_BY_JY_12_BINARY_PAYLOAD")

        v2 = json.loads(
            server.verify_resource_download(
                "flower",
                resource_id="900005",
                probe_draft_name=probe["probe_draft_name"],
                client_note="试样草稿已下载并自动应用到试样片段",
            )
        )
        assert v2["verified"] is True and v2["status"] == "valid_payload" and v2["downloaded"] is True
        assert v2["client_verified"] is False
        assert v2["probe_draft_state"]["application_confirmed"] is False and v2["probe_draft_state"]["draft_format"]=="non_plain"
        assert engine.load_project("预检测试") == before_proj  # Formal project remains 100% untouched!

        # 7. Refresh clears stale cache completely when DB changes
        _create_mock_rp_db(cache_dir, [_item("900001", "完整花字", effect_type=1)])
        refreshed = json.loads(server.search_resources("flower", refresh=True))
        assert [x["resource_id"] for x in refreshed["items"]] == ["900001"]

        # 8. V2.4.1: inspect_media rotation correction + analyze_clip_quality + text keyframes/spacing + review_timeline checks
        import subprocess
        raw_mp4 = root / "raw.mp4"
        rot_mp4 = root / "rot90.mp4"
        subprocess.run(
            [
                engine.get_ffmpeg_path(), "-y", "-v", "error",
                "-f", "lavfi", "-i", "testsrc=size=320x180:rate=30:duration=2.5",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=2.5",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                str(raw_mp4),
            ],
            check=True,
        )
        subprocess.run(
            [
                engine.get_ffmpeg_path(), "-y", "-v", "error",
                "-display_rotation", "90", "-i", str(raw_mp4),
                "-c", "copy", str(rot_mp4),
            ],
            check=True,
        )
        m_rot = json.loads(server.inspect_media(str(rot_mp4)))
        assert (m_rot["width"], m_rot["height"]) == (180, 320), m_rot
        assert m_rot["orientation"] == "portrait" and abs(m_rot["rotation"]) == 90

        q = json.loads(server.analyze_clip_quality(str(rot_mp4), find_steady_window_sec=1.5))
        assert q["mean_volume_db"] is not None and q["steady_window"] is not None
        assert "stability_score" in q["steady_window"]

        server.create_project("V241校验", width=1080, height=1920, fps=30)
        server.add_video_clip("V241校验", str(rot_mp4), start_sec=0.0, duration_sec=2.0)
        server.add_text_clip(
            "V241校验", "高级排版", 0.0, 2.0, role="title",
            transform_y=-0.75, letter_spacing=4, line_spacing=6, max_line_width=0.75, alpha=0.95,
            keyframes=[
                {"property": "alpha", "time_offset_sec": 0.0, "value": 0.0},
                {"property": "alpha", "time_offset_sec": 0.3, "value": 1.0},
            ],
        )
        rev = json.loads(server.review_timeline("V241校验"))
        assert not rev["errors"]
        assert any("底部保守禁区" in w for w in rev["warnings"]), rev["warnings"]
        assert "resource_preflight" in rev

        # Source overrun must be caught as error in review_timeline
        vnode_info = json.loads(server.add_video_clip("V241校验", str(rot_mp4), start_sec=2.0, duration_sec=3.0, source_start_sec=1.0))
        rev2 = json.loads(server.review_timeline("V241校验"))
        assert any("源素材越界" in e for e in rev2["errors"]), rev2["errors"]

        # 9. Hard code-level guard: forbid putting cover thumbnails or Jianying cache files into timeline!
        ext_cover = root / "cover_icon.png"
        ext_cover.write_bytes(PNG_1X1)
        for bad_path in (str(d1 / "cover_icon.png"), str(ext_cover)):
            try:
                server.add_video_clip("V241校验", bad_path)
            except ToolError as exc:
                assert "禁止" in str(exc)
            else:
                raise AssertionError(f"Expected rejection for {bad_path}")
        try:
            server.update_node("V241校验", vnode_info["node_id"], {"file_path": str(ext_cover)})
        except ToolError as exc:
            assert "禁止" in str(exc)
        else:
            raise AssertionError("Expected update_node rejection for cover_icon.png")

        # 10. Wire-level JSON-RPC stdio verification for preview_resource ImageContent mimeType
        import sys
        rpc_env = dict(
            os.environ,
            LOCAL_JIANYING_HOME=str(home_dir),
            LOCAL_JIANYING_DRAFTS_DIR=str(drafts_dir),
            LOCAL_JIANYING_CACHE_DIR=str(cache_dir),
        )
        rpc_proc = subprocess.Popen(
            [sys.executable, "-E", "-s", "-B", "-X", "utf8", "server.py"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=rpc_env,
        )
        try:
            assert rpc_proc.stdin is not None and rpc_proc.stdout is not None
            rpc_proc.stdin.write(
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}) + "\n"
            )
            rpc_proc.stdin.flush()
            init_line = json.loads(rpc_proc.stdout.readline())
            assert init_line["id"] == 1
            rpc_proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
            rpc_proc.stdin.write(
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "preview_resource", "arguments": {"category": "flower", "resource_id": "900001"}}}) + "\n"
            )
            rpc_proc.stdin.flush()
            call_line = json.loads(rpc_proc.stdout.readline())
            assert call_line["id"] == 2, call_line
            wire_res = call_line["result"]
            assert not wire_res.get("isError"), wire_res
            assert wire_res["content"][1]["type"] == "image" and wire_res["content"][1]["mimeType"] == "image/png"
        finally:
            if rpc_proc.stdin:
                rpc_proc.stdin.close()
            rpc_proc.wait(timeout=10)

        print("PASS V2.4.1 all 12 regression scenarios, collision guards, cover-in-timeline block, wire ImageContent, quality & review")


if __name__ == "__main__":
    main()

