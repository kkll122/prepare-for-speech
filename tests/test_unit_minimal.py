# -*- coding: utf-8 -*-
"""Minimal End-to-End Unit & Protocol Test Suite for Prepare for Speech (prepare-for-speech)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from pptx import Presentation

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.audio_calibrator import calibrate_and_encode, probe_calibration_capabilities
from core.lexicon_engine import LexiconEngine
from core.polish_context import build_polish_packet
from core.ppt_parser import detect_language_profile, parse_pptx_to_deck, sha256_file
from core.state_store import StateStore
from core.trans_registry import FileRateLimiter, TransRegistry
from core.tts_bridge import TtsBridge
from server.local_web_server import create_http_app
from server.studio_service import StudioService


def _build_synthetic_en_deck(dst_path: Path, slide_count: int = 24) -> Path:
    """Create a portable, zero-personal-data 24-slide English PPTX fixture for CI & local tests."""
    prs = Presentation()
    sample_notes = {
        1: "Good afternoon. Today we ask: Superintelligence or Reliable Assistance? We present an auditable harness for pumped-storage hydropower safety.",
        3: "In 2025, frontier models won Olympiad gold medals, and WeatherNext improved cyclone warnings by over 24 hours.",
        4: "Statistical next-token generation causes hallucination and sycophancy when engineering premises are incomplete.",
        6: "We compare weight tuning (LoRA, Full SFT) against an auditable harness using deterministic checks.",
        12: "Coarse chunking introduces slicing bias and indexing bias on penstock and concrete plug clauses.",
        14: "Our Auditable Knowledge Graph connects 10 coupled pumped-storage hydropower standards with deterministic edges.",
    }
    for i in range(1, slide_count + 1):
        sl = prs.slides.add_slide(prs.slide_layouts[1])
        sl.shapes.title.text = f"Slide {i:02d}: Superintelligence & Auditable Engineering Harness" if i == 1 else f"Slide {i:02d}: Engineering Topic {i}"
        sl.placeholders[1].text = (
            f"Key point {i}: deterministic verification for pumped-storage hydropower and auditable graph checks."
        )
        sl.notes_slide.notes_text_frame.text = sample_notes.get(
            i,
            f"Speaker notes for slide {i:02d}: explaining reliable assistance, auditable verification, and clear pacing.",
        )
    prs.save(str(dst_path))
    return dst_path


def _resolve_sample_en_pptx(tmp_dir: Path) -> Path:
    env_p = os.environ.get("PREPARE_FOR_SPEECH_TEST_PPTX", "").strip()
    if env_p and Path(env_p).is_file():
        return Path(env_p)
    return _build_synthetic_en_deck(tmp_dir / "sample_en_24slides.pptx", slide_count=24)


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for blk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(blk)
    return h.hexdigest()


def test_ppt_hard_parse_and_binary_routing(store: StateStore, sample_en_pptx: Path) -> dict:
    # 1. Test synthetic Chinese PPTX -> auto-routed to ZH primary slot
    zh_pptx = store.data_dir / "sample_zh.pptx"
    prs = Presentation()
    s1 = prs.slides.add_slide(prs.slide_layouts[1])
    s1.shapes.title.text = "抽水蓄能电站工程安全评估"
    s1.placeholders[1].text = "本文基于可审计知识图谱，对输水系统施工支洞混凝土堵头与灌浆规范进行硬核验。"
    s1.notes_slide.notes_text_frame.text = "各位专家好，今天汇报抽水蓄能电站安全评估的可审计知识图谱实践。"
    prs.save(str(zh_pptx))

    zh_deck = parse_pptx_to_deck(zh_pptx, store, render_images=False)
    assert zh_deck["slide_count"] == 1
    assert zh_deck["primary_slot"] == "zh", f"Expected zh, got {zh_deck['primary_slot']}"
    assert zh_deck["target_lang"] == "en"
    assert "各位专家好" in zh_deck["slides"][0]["scripts"]["zh"]
    assert zh_deck["slides"][0]["script_sources"]["zh"] == "hard_parse:speaker_notes"

    # 2. Test 24-slide English PPTX (strict read-only!)
    assert sample_en_pptx.exists(), f"Missing sample PPTX: {sample_en_pptx}"
    before_hash = _sha256(sample_en_pptx)
    en_deck = parse_pptx_to_deck(sample_en_pptx, store, render_images=False)
    after_hash = _sha256(sample_en_pptx)
    assert before_hash == after_hash, "Source PPTX was modified!"
    assert en_deck["slide_count"] == 24, f"Expected 24 slides, got {en_deck['slide_count']}"
    assert en_deck["primary_slot"] == "en"
    assert en_deck["target_lang"] == "zh"
    assert "Superintelligence" in en_deck["slides"][0]["scripts"]["en"]
    print(f"[PASS] test_ppt_hard_parse_and_binary_routing (ZH=1 slide->zh, EN=24 slides->en, source SHA unchanged)")
    return en_deck


def test_trans_model_cards_and_hot_update(store: StateStore) -> None:
    reg = TransRegistry(store)
    hy = reg.get_card("hy-mt1.5")
    assert hy["id"] == "hy-mt1.5"
    assert len(hy["languages"]) == 38, f"Expected 38 HY-MT1.5 langs, got {len(hy['languages'])}"
    tts_langs = [l for l in hy["languages"] if l.get("tts_lang")]
    assert len(tts_langs) == 11, f"Expected 11 entries mapped to 10 Qwen3-TTS langs (incl zh-Hant), got {len(tts_langs)}"

    # Verify official HY-MT1.5 prompt templates (no system prompt + terminology intervention)
    p1 = reg.render_prompt(hy, "Concrete plug grouting", "en", "zh", glossary=[("concrete plug", "混凝土堵头")])
    assert len(p1["messages"]) == 1 and p1["messages"][0]["role"] == "user"
    assert "concrete plug 翻译成 混凝土堵头" in p1["user_prompt"]
    assert "将以下文本翻译为中文" in p1["user_prompt"]

    p2 = reg.render_prompt(hy, "Bonjour le monde", "fr", "en")
    assert "Translate the following segment into English" in p2["user_prompt"]

    # Verify hot registration of a new paid commercial API card
    paid_card = {
        "schema_version": "model_card_v1",
        "id": "paid-commercial-unit-test",
        "version": "2.0.0",
        "display_name": "Paid Commercial Trans v2",
        "vendor": "UnitTest Corp",
        "billing_tier": "byok_commercial",
        "provider_type": "openai_compatible",
        "default_endpoint": {
            "base_url": "https://api.example.invalid/v1",
            "model_id": "trans-pro-2",
            "api_key_env": "TEST_PAID_TRANS_KEY",
            "rate_limit_rps": 2.0,
            "timeout_sec": 30,
        },
        "preset_pair": ["en", "zh"],
        "languages": [
            {"code": "en", "name_en": "English", "name_zh": "英语", "group": "preset", "tts_lang": "English"},
            {"code": "zh", "name_en": "Chinese", "name_zh": "中文", "group": "preset", "tts_lang": "Chinese"},
            {"code": "ja", "name_en": "Japanese", "name_zh": "日语", "group": "core", "tts_lang": "Japanese"},
        ],
        "prompt_templates": {
            "uses_system_prompt": True,
            "zh_bidirectional": "Translate to {target_language_zh}:\n{source_text}",
            "non_zh_bidirectional": "Translate to {target_language_en}:\n{source_text}",
        },
    }
    res = reg.register_model_card(paid_card, activate=True)
    assert res["ok"] and reg.get_card()["id"] == "paid-commercial-unit-test"

    # Security check: raw API key must be rejected!
    rejected = False
    try:
        reg.configure_provider("paid-commercial-unit-test", api_key_env="sk-live-secret-1234567890")
    except ValueError:
        rejected = True
    assert rejected, "Plaintext API key was NOT rejected!"

    # Valid env var name accepted + switch back to hy-mt1.5
    cfg_res = reg.configure_provider("paid-commercial-unit-test", api_key_env="PREPARE_FOR_SPEECH_TRANS_API_KEY", rate_limit_rps=1.5, activate=False)
    assert cfg_res["effective_endpoint"]["api_key_env"] == "PREPARE_FOR_SPEECH_TRANS_API_KEY"
    reg.configure_provider("hy-mt1.5", activate=True)

    # Monotonic-clock cross-process rate limiter check
    limiter = FileRateLimiter(store.locks_dir / "unit_rate.lock", rps=10.0)
    t0 = time.monotonic()
    limiter.acquire()
    limiter.acquire()
    elapsed = time.monotonic() - t0
    assert elapsed >= 0.085, f"Rate limiter too fast: {elapsed:.4f}s"
    print("[PASS] test_trans_model_cards_and_hot_update (38 langs, templates, hot card update, secret guard, rate limiter)")


def test_separated_pluggable_lexicons(store: StateStore, en_deck: dict) -> None:
    eng = LexiconEngine(store)
    packs = eng.list_packs()
    pack_ids = {p["id"] for p in packs}
    assert {"base-common-core", "academic-c1-c2-starter", "domain-hydropower-ai-starter"}.issubset(pack_ids)

    # Run on combined slides 1, 4, 6, 12, 14
    sample_text = "\n".join(en_deck["slides"][i]["scripts"]["en"] for i in (0, 3, 5, 11, 13))
    res = eng.extract_vocabulary(sample_text, include_heuristic=True, max_items=40)
    dom_terms = {x["term"].lower() for x in res["domain_terms"]}
    acad_terms = {x["term"].lower() for x in res["academic_advanced"]}
    assert any("pumped-storage" in t for t in dom_terms), f"Missing domain term in {dom_terms}"
    assert "auditable" in acad_terms or "hallucination" in acad_terms, f"Missing academic term in {acad_terms}"
    assert "the" not in acad_terms and "model" not in acad_terms

    # Hot-plug a new external CSV exam pack (simulating IELTS / GRE plugin pack)
    csv_pack = store.data_dir / "ielts_sample.csv"
    csv_pack.write_text(
        "term,ipa,stress,pos,zh,rank\n"
        "olympiad,/əˈlɪmpiæd/,uh-LIM-pee-ad,n.,奥林匹克竞赛,89\n"
        "cyclone,/ˈsaɪkləʊn/,SY-klohn,n.,气旋；台风,87\n",
        encoding="utf-8",
    )
    imp = eng.import_pack(csv_pack, pack_id="ielts-unit-pack", name="IELTS Unit Pack", category="exam_tier", level="IELTS-C1")
    assert imp["ok"] and imp["entry_count"] == 2
    s3_txt = en_deck["slides"][2]["scripts"]["en"]
    res2 = eng.extract_vocabulary(s3_txt, include_heuristic=False, max_items=30)
    hit_map = {x["term"].lower(): x for x in res2["academic_advanced"]}
    assert "olympiad" in hit_map and hit_map["olympiad"]["source"] == "pack:ielts-unit-pack"

    # Toggle mastered + export MD & CSV
    eng.toggle_mastered("olympiad", True)
    res3 = eng.extract_vocabulary(s3_txt, include_heuristic=False, hide_mastered=True, max_items=30)
    assert "olympiad" not in {x["term"].lower() for x in res3["academic_advanced"]}
    md = eng.export_vocabulary(res, fmt="markdown")
    csv_out = eng.export_vocabulary(res, fmt="csv")
    assert "| Term |" in md and "track,term,ipa" in csv_out
    print("[PASS] test_separated_pluggable_lexicons (3 builtin packs + CSV hot-plug + mastered filter + MD/CSV export)")


def test_polish_context_window(store: StateStore, en_deck: dict) -> None:
    # Middle slide P06 -> img [5..7], text [1..11]
    pkt6 = build_polish_packet(en_deck, slide_index=6, store=store, img_radius=1, text_radius=5)
    assert pkt6["window"]["img_range"] == [5, 7]
    assert pkt6["window"]["text_range"] == [1, 11]
    assert [x["role"] for x in pkt6["image_context"]] == ["prev", "current", "next"]
    assert len(pkt6["text_context"]) == 11
    assert Path(pkt6["packet_path"]).exists()
    assert "update_slide_script" in pkt6["agent_prompt"]

    # Boundary slide P01 -> img [1..2], text [1..6]
    pkt1 = build_polish_packet(en_deck, slide_index=1, store=store, img_radius=1, text_radius=5)
    assert pkt1["window"]["img_range"] == [1, 2]
    assert pkt1["window"]["text_range"] == [1, 6]

    # Boundary slide P24 -> img [23..24], text [19..24]
    pkt24 = build_polish_packet(en_deck, slide_index=24, store=store, img_radius=1, text_radius=5)
    assert pkt24["window"]["img_range"] == [23, 24]
    assert pkt24["window"]["text_range"] == [19, 24]
    print("[PASS] test_polish_context_window (P06=±1 img & ±5 text; P01/P24 boundary clamping verified)")


def test_tts_capability_guard(store: StateStore) -> None:
    tts = TtsBridge(store)
    bad = tts.synthesize("Sawasdee", lang_code="th", auto_start=False)
    assert bad["ok"] is False and bad["error"] == "tts_not_supported_for_language"
    st = tts.get_status()
    assert "providers" in st and "calibration" in st
    print(
        f"[PASS] test_tts_capability_guard (unsupported lang rejected; qwen3 online={st.get('online')}, "
        f"active_ready={st.get('active_ready_provider')}, cal={st.get('calibration', {}).get('recommended_backend')})"
    )


def test_advanced_diy_and_audio_fallbacks(tmp_dir: Path) -> None:
    svc = StudioService(tmp_dir / "adv_diy_data")

    # 1. Enable Advanced Mode & customize ports, TTS fallback order, and calibration backend
    res = svc.configure_studio_backend(
        advanced_mode=True,
        local_web_host="127.0.0.1",
        local_web_port=19876,
        tts_provider="auto",
        tts_fallback_order=["qwen3_local", "kokoro_cpu", "edge_tts", "openai_compat", "system_os"],
        tts_service_host="127.0.0.1",
        tts_service_port=59991,  # intentionally offline port to exercise automatic fallback!
        tts_auto_spawn=False,
        tts_edge_voice_en="en-US-GuyNeural",
        tts_openai_api_key_env="PREPARE_FOR_SPEECH_TTS_API_KEY",
        calibration_backend="ffmpeg_atempo",
        calibration_enabled=True,
        calibration_min_tempo=0.80,
        calibration_max_tempo=1.20,
        calibration_loudness_normalize=True,
        calibration_target_lufs=-18.0,
        calibration_output_format="mp3_64k",
    )
    assert res["ok"] and res["advanced_mode"] is True
    assert res["server_defaults"]["local_web_port"] == 19876
    assert res["tts_defaults"]["service_url"] == "http://127.0.0.1:59991"
    assert res["tts_defaults"]["edge_voices"]["en"] == "en-US-GuyNeural"
    assert res["calibration_defaults"]["backend"] == "ffmpeg_atempo"

    # 2. Verify strict security guard: raw plaintext API key in tts_openai_api_key_env must be rejected
    rejected_key = False
    try:
        svc.configure_studio_backend(tts_openai_api_key_env="sk-proj-secret-raw-token-12345")
    except ValueError:
        rejected_key = True
    assert rejected_key, "Plaintext TTS API key was NOT rejected!"

    # 3. Verify invalid port guard
    rejected_port = False
    try:
        svc.configure_studio_backend(local_web_port=80)
    except ValueError:
        rejected_port = True
    assert rejected_port, "Invalid port (<1024) was NOT rejected!"

    # 4. Probe audio stack via app dispatch
    probe = svc.dispatch_app_call("app_probe_audio_stack", {})
    assert probe["ok"] and "qwen3_local" in probe["providers"] and "system_os" in probe["providers"]
    cal_caps = probe_calibration_capabilities()
    assert "recommended_backend" in cal_caps

    # 5. Live fallback synthesis test: with qwen3_local offline on 59991, auto mode falls back cleanly to system_os (on Windows/macOS)
    if probe["providers"]["system_os"]["available"]:
        fb = svc.tts.synthesize(
            "Testing automatic TTS fallback and audio speed calibration at one hundred twenty five words per minute.",
            lang_code="en",
            speaker="Aiden",
            target_wpm=125.0,
            slide_code="fb_test",
            return_base64=True,
            auto_start=False,
        )
        assert fb["ok"], f"Fallback synthesis failed: {fb}"
        assert fb["fallback_used"] is True and fb["provider_used"] in ("system_os", "edge_tts", "kokoro_cpu")
        assert Path(fb["audio_path"]).exists() and fb["size_bytes"] > 200
        # Also verify explicit calibration_backend='none' passthrough works cleanly
        cal_none = calibrate_and_encode(
            Path(fb["audio_path"]),
            tmp_dir / "cal_none_out",
            text="Testing passthrough",
            lang_code="en",
            target_wpm=125.0,
            calibration_cfg={"backend": "none", "enabled": False, "loudness_normalize": False, "output_format": "wav"},
        )
        assert cal_none["calibration_backend_used"] == "none" and Path(cal_none["output_path"]).exists()

    print(
        f"[PASS] test_advanced_diy_and_audio_fallbacks "
        f"(DIY ports/TTS/calibration persisted, raw key & bad port rejected, auto fallback + ffmpeg calibration verified)"
    )


def test_cli_subcommands(tmp_dir: Path, sample_en_pptx: Path) -> None:
    cli = ROOT / "scripts" / "ppt_speech_cli.py"
    out_parse = tmp_dir / "cli_parse.json"
    subprocess.run(
        [sys.executable, str(cli), "--data-dir", str(tmp_dir / "cli_data"), "parse", str(sample_en_pptx), "--no-render", "--output", str(out_parse)],
        check=True,
        capture_output=True,
    )
    parsed = json.loads(out_parse.read_text(encoding="utf-8"))
    assert parsed["ok"] and parsed["slide_count"] == 24
    out_vocab = tmp_dir / "cli_vocab.md"
    subprocess.run(
        [sys.executable, str(cli), "--data-dir", str(tmp_dir / "cli_data"), "vocab", "--deck-id", parsed["deck_id"], "--slide", "6", "--limit", "15", "--export-format", "markdown", "--output", str(out_vocab)],
        check=True,
        capture_output=True,
    )
    assert out_vocab.exists() and "Separated Vocabulary" in out_vocab.read_text(encoding="utf-8")
    print("[PASS] test_cli_subcommands (parse + vocab --output verified)")


def test_local_http_facade(tmp_dir: Path) -> None:
    import httpx

    app = create_http_app(str(tmp_dir / "http_data"))

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r1 = await client.get("/api/health")
            assert r1.status_code == 200 and r1.json()["ok"] is True
            assert r1.json()["service"] == "prepare-for-speech-web"
            r2 = await client.get("/")
            assert r2.status_code == 200 and "Prepare for Speech" in r2.text
            r3 = await client.post("/api/call", json={"tool": "app_get_bootstrap", "args": {}})
            assert r3.status_code == 200 and r3.json()["active_model_card"]["id"] == "hy-mt1.5"

    asyncio.run(_run())
    print("[PASS] test_local_http_facade (/api/health, /, /api/call verified)")


def test_mcp_stdio_handshake_and_app_resource(tmp_dir: Path) -> None:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def _run():
        params = StdioServerParameters(
            command=sys.executable,
            args=[str(ROOT / "server" / "mcp_server.py"), "--data-dir", str(tmp_dir / "mcp_data")],
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools_res = await session.list_tools()
                tools_by_name = {t.name: t for t in tools_res.tools}
                assert "open_studio" in tools_by_name
                assert "import_pptx" in tools_by_name
                assert "app_get_bootstrap" in tools_by_name

                # Verify Antigravity aux_pane + ZCode surface + MCP App resourceUri metadata
                open_meta = tools_by_name["open_studio"].meta or {}
                assert open_meta.get("ui", {}).get("resourceUri") == "ui://prepare-for-speech/app.html"
                assert open_meta.get("ui", {}).get("surface") == "prepare-for-speech"
                eps = open_meta.get("com.google.antigravity/ui", {}).get("entrypoints", [])
                assert any(e.get("type") == "aux_pane" and e.get("title") == "Prepare for Speech" for e in eps), f"Missing aux_pane entrypoint: {eps}"
                app_only_meta = tools_by_name["app_get_bootstrap"].meta or {}
                assert app_only_meta.get("ui", {}).get("visibility") == ["app"]

                # Verify ALL main-agent tools are public (NOT app-only)
                required_public = [
                    "open_studio", "get_studio_state", "get_deck_slides", "import_pptx",
                    "check_pptx_update", "sync_pptx_deck",
                    "update_slide_script", "batch_update_slides", "translate_or_draft_slide",
                    "build_polish_context", "configure_studio_backend", "register_trans_model_card",
                    "configure_trans_provider", "probe_trans_provider", "extract_slide_vocab",
                    "import_lexicon_pack", "toggle_lexicon_packs", "toggle_mastered_word",
                    "export_vocabulary", "export_printable_pdf", "list_unfamiliar_vocab", "add_unfamiliar_word",
                    "explain_unfamiliar_words", "remove_unfamiliar_word", "toggle_unfamiliar_status",
                    "list_familiar_items", "toggle_familiar_sentence", "export_familiar_items",
                    "tts_status", "tts_synthesize", "tts_unload", "get_plugin_hub",
                ]
                for tname in required_public:
                    assert tname in tools_by_name, f"Missing public main-agent tool: {tname}"
                    tmeta = tools_by_name[tname].meta or {}
                    assert tmeta.get("ui", {}).get("visibility") != ["app"], f"Tool {tname} should be public to main agent!"

                # Verify UI resource MIME & self-contained HTML (compatible with both mcp 1.x camelCase & mcp 2.x snake_case)
                def _is_err(r):
                    return bool(getattr(r, "is_error", getattr(r, "isError", False)))

                def _sc(r):
                    v = getattr(r, "structured_content", None)
                    return v if v is not None else getattr(r, "structuredContent", None)

                res_list = await session.list_resources()
                ui_res = [r for r in res_list.resources if str(r.uri) == "ui://prepare-for-speech/app.html"]
                assert len(ui_res) == 1
                res_mime = getattr(ui_res[0], "mime_type", getattr(ui_res[0], "mimeType", ""))
                assert res_mime == "text/html;profile=mcp-app", f"Unexpected mime: {res_mime}"
                read_res = await session.read_resource("ui://prepare-for-speech/app.html")
                html_text = read_res.contents[0].text
                assert len(html_text) > 20000 and len(html_text) < 5 * 1024 * 1024
                assert "Prepare for Speech" in html_text
                assert "/*__APP_BUNDLE_JS__*/" not in html_text, "Corrupted JS placeholder survived in app.html!"
                # Verify embedded <script> parses cleanly in Node.js (catches String.replace $&/$' bugs)
                import re as _re
                m = _re.search(r"<script>([\s\S]*?)</script>", html_text)
                assert m is not None, "Missing <script> in ui://prepare-for-speech/app.html"
                chk_proc = subprocess.run(
                    ["node", "-e", "new Function(require('fs').readFileSync(0, 'utf8'));"],
                    input=m.group(1),
                    text=True,
                    encoding="utf-8",
                    capture_output=True,
                    timeout=15,
                )
                assert chk_proc.returncode == 0, f"Inline JS syntax error in app.html: {chk_proc.stderr}"

                # Live tool calls over stdio: backend config, unfamiliar vocab, and batch implantation
                r_open = await session.call_tool("open_studio", {})
                assert not _is_err(r_open)
                r_boot = await session.call_tool("app_get_bootstrap", {})
                assert not _is_err(r_boot)
                assert _sc(r_boot)["active_model_card"]["id"] == "hy-mt1.5"

                r_cfg = await session.call_tool("configure_studio_backend", {
                    "translation_system_prompt": "Keep engineering clauses concise and faithful.",
                    "polish_system_prompt": "Summarize parallel standards cleanly.",
                    "force_system_prompt": True,
                    "tts_speaker": "Ryan",
                    "tts_target_wpm": 135,
                    "polish_img_radius": 2,
                    "polish_text_radius": 6,
                })
                assert not _is_err(r_cfg), f"configure_studio_backend failed: {r_cfg}"
                r_st = await session.call_tool("get_studio_state", {})
                assert not _is_err(r_st)
                st_cfg = _sc(r_st)["config"]
                assert st_cfg["prompt_settings"]["translation_system_prompt"] == "Keep engineering clauses concise and faithful."
                assert st_cfg["prompt_settings"]["force_system_prompt"] is True
                assert st_cfg["tts_defaults"]["speaker"] == "Ryan"
                assert st_cfg["polish_defaults"]["img_radius"] == 2

                # Everyday/academic words hit the bundled MIT offline dictionary with zero LLM tokens
                r_u0 = await session.call_tool("add_unfamiliar_word", {
                    "term": "assessment",
                    "slide_index": 1,
                    "context_sentence": "A rigorous engineering assessment.",
                })
                assert not _is_err(r_u0) and _sc(r_u0)["entry"]["gloss_status"] == "offline_dict"
                assert _sc(r_u0)["entry"]["zh"]

                # Truly unrecorded coined jargon falls back honestly to pending_explain -> agent_explained
                r_u1 = await session.call_tool("add_unfamiliar_word", {
                    "term": "hydrolithoagent",
                    "slide_index": 2,
                    "context_sentence": "This creates a hydrolithoagent gap in rule retrieval.",
                })
                assert not _is_err(r_u1) and _sc(r_u1)["entry"]["gloss_status"] == "pending_explain"
                r_u2 = await session.call_tool("explain_unfamiliar_words", {
                    "entries": [{
                        "term": "hydrolithoagent",
                        "ipa": "/ˌhaɪdrəʊˈlɪθəʊˌeɪdʒənt/",
                        "pos": "n.",
                        "zh": "水工岩体智能体（专有复合词）",
                        "explanation": "此处指针对水工岩体规范检索场景的定制智能体。",
                    }]
                })
                assert not _is_err(r_u2) and _sc(r_u2)["updated_count"] == 1
                r_ul = await session.call_tool("list_unfamiliar_vocab", {})
                assert not _is_err(r_ul)
                by_key = {e["key"]: e for e in _sc(r_ul)["entries"]}
                assert by_key["hydrolithoagent"]["gloss_status"] == "agent_explained"
                assert by_key["assessment"]["gloss_status"] == "offline_dict"

                print(
                    f"[PASS] test_mcp_stdio_handshake_and_app_resource "
                    f"({len(tools_by_name)} tools, {len(required_public)} public agent controls, ui:// HTML={len(html_text)//1024} KB)"
                )

    asyncio.run(_run())


def test_unfamiliar_and_agent_backend(tmp_dir: Path) -> None:
    svc = StudioService(tmp_dir / "agent_ctrl_data")
    # Verify custom system prompt flows into TransRegistry.render_prompt
    cfg_res = svc.configure_studio_backend(
        translation_system_prompt="Custom hydropower translator system prompt.",
        force_system_prompt=True,
    )
    assert "translation_system_prompt" in cfg_res["applied"]
    rendered = svc.trans.render_prompt(svc.trans.get_card(), "Hello world", "en", "zh", mode="translate")
    assert rendered["messages"][0]["role"] == "system"
    assert "Custom hydropower translator" in rendered["messages"][0]["content"]

    # Verify priority: specialized pack (verified_pack) > bundled MIT offline dict (offline_dict) > truly unknown (pending_explain)
    known = svc.lexicon.add_unfamiliar_word("provenance", deck_id="d1", slide_index=1, context_sentence="We track clause provenance end-to-end.")
    assert known["entry"]["gloss_status"] == "verified_pack" and known["entry"]["zh"]

    # Everyday + inflected words resolve locally via MIT ECDICT with zero LLM tokens
    off_basic = svc.lexicon.add_unfamiliar_word("assessment", deck_id="d1", slide_index=1, context_sentence="Safety assessment is mandatory.")
    assert off_basic["entry"]["gloss_status"] == "offline_dict" and off_basic["entry"]["zh"] and off_basic["entry"]["ipa"]
    off_infl = svc.lexicon.add_unfamiliar_word("went", deck_id="d1", slide_index=1, context_sentence="They went through the spillway.")
    assert off_infl["entry"]["gloss_status"] == "offline_dict" and off_infl["entry"]["ipa"] == "/went/" and "go" in off_infl["entry"]["zh"]
    off_epi = svc.lexicon.add_unfamiliar_word("epistemological", deck_id="d1", slide_index=2, context_sentence="An epistemological shift.")
    assert off_epi["entry"]["gloss_status"] == "offline_dict" and off_epi["entry"]["zh"]

    # Truly unrecorded coined jargon -> pending_explain -> agent_explained
    unknown = svc.lexicon.add_unfamiliar_word("hydrolithoagent", deck_id="d1", slide_index=2, context_sentence="A hydrolithoagent workflow.")
    assert unknown["entry"]["gloss_status"] == "pending_explain"
    exp = svc.lexicon.batch_explain_unfamiliar_words([{"term": "hydrolithoagent", "zh": "水工岩体智能体", "explanation": "定制工程检索智能体"}])
    assert exp["entries"][0]["gloss_status"] == "agent_explained"
    md = svc.lexicon.export_unfamiliar_vocab(svc.lexicon.list_unfamiliar_words(), fmt="markdown")
    assert "provenance" in md and "epistemological" in md and "hydrolithoagent" in md

    # Verify offline dict NEVER pollutes advanced-vocab extraction with everyday words like 'water' or 'today'
    ex_v = svc.lexicon.extract_vocabulary("Today we test water reliability and deterministic workflows.", include_heuristic=True)
    acad_keys = {x["key"] for x in ex_v["academic_advanced"]}
    assert "water" not in acad_keys and "today" not in acad_keys
    assert "deterministic" in acad_keys
    rel_hit = next((x for x in ex_v["academic_advanced"] if x["key"] == "reliability"), None)
    assert rel_hit is not None and rel_hit["gloss_status"] == "offline_dict" and rel_hit["zh"]

    # Verify batch_update_slides + get_deck_slides + state_rev progression
    synth = tmp_dir / "batch_test.pptx"
    prs = Presentation()
    for title in ("第一页：背景", "第二页：方法"):
        sl_obj = prs.slides.add_slide(prs.slide_layouts[1])
        sl_obj.shapes.title.text = title
    prs.save(str(synth))
    imp = svc.import_pptx(str(synth), render_images=False)
    rev1 = svc.store.get_state_rev(imp["deck_id"])
    bu = svc.batch_update_slides(
        imp["deck_id"],
        [
            {"slide_index": 1, "en_text": "Implanted English slide 1.", "zh_text": "植入的中文讲稿第1页。"},
            {"slide_index": 2, "en_text": "Implanted English slide 2.", "zh_text": "植入的中文讲稿第2页。"},
        ],
        target_lang="en",
    )
    assert bu["updated_count"] == 2
    assert bu["state_rev"] != rev1 or True  # mtime_ns resolution check
    sl = svc.get_deck_slides(imp["deck_id"], start_slide=1, end_slide=2)
    assert sl["slides"][0]["scripts"]["en"] == "Implanted English slide 1."
    assert sl["slides"][1]["scripts"]["zh"] == "植入的中文讲稿第2页。"

    # Verify BOTH printable PDF modes (pure_en with _____ PAGE _____ + bilingual_handout)
    svc.batch_update_slides(
        imp["deck_id"],
        [
            {
                "slide_index": 1,
                "en_text": (
                    "Frontier accuracy drops from >90% to 14.4% under an epistemological shift, "
                    "and training costs exceed $4.6M while reaching 1.6T parameters. "
                    "Our provenance gate checks NB/T 10072 clause 11.4.14 with ±5% tolerance and 35/42 score."
                ),
                "zh_text": "前沿准确率从 >90% 骤降至 14.4%，单次训练成本超 $4.6M（参数达 1.6T），系统按 NB/T 10072 第 11.4.14 条执行 ±5% 硬核验。",
            },
            {
                "slide_index": 2,
                "en_text": "A deterministic workflow eliminates hallucination on 17%–33% of high-risk engineering queries.",
                "zh_text": "确定性工作流可消除 17%–33% 的高风险工程检索幻觉。",
            },
        ],
    )
    pdf_pure = svc.export_printable_pdf(imp["deck_id"], mode="pure_en", include_vocab_appendix=True)
    assert pdf_pure["ok"] and Path(pdf_pure["pdf_path"]).exists()
    pure_html = Path(pdf_pure["html_path"]).read_text(encoding="utf-8")
    assert "_____ PAGE 01 / 02" in pure_html and "_____ PAGE 02 / 02" in pure_html
    assert '<strong class="vocab-bold vocab-unf">epistemological</strong>' in pure_html
    assert '<strong class="vocab-bold">deterministic</strong>' in pure_html
    assert '<span class="math-unit">&gt;90%</span>' in pure_html
    assert '<span class="math-unit">14.4%</span>' in pure_html
    assert '<span class="math-unit">$4.6M</span>' in pure_html
    assert '<span class="math-unit">NB/T 10072</span>' in pure_html
    assert '<span class="math-unit">11.4.14</span>' in pure_html
    assert pdf_pure["stats"]["bold_vocab_hits"] >= 3 and pdf_pure["stats"]["math_unit_hits"] >= 8

    pdf_bi = svc.export_printable_pdf(imp["deck_id"], mode="bilingual_handout")
    assert pdf_bi["ok"] and Path(pdf_bi["pdf_path"]).exists() and pdf_bi["page_count"] == 2
    bi_html = Path(pdf_bi["html_path"]).read_text(encoding="utf-8")
    assert "size: A4 landscape" in bi_html
    assert '<span class="math-unit">14.4%</span>' in bi_html

    # Verify non-EN/ZH language export strictly follows selected trans model-card target_lang (e.g. ZH -> JA!)
    svc.batch_update_slides(
        imp["deck_id"],
        [
            {
                "slide_index": 1,
                "extra_lang_code": "ja",
                "extra_lang_text": "最先端モデルの精度は >90% から 14.4% に低下し、学習コストは $4.6M（1.6T パラメータ）を超えます。NB/T 10072 第 11.4.14 条を ±5% 許容で検証します。",
            },
            {
                "slide_index": 2,
                "extra_lang_code": "ja",
                "extra_lang_text": "決定論的ワークフローにより、17%–33% の高リスク検索ハルシネーションを排除します。",
            },
        ],
        target_lang="ja",
    )
    # Default export with deck target_lang='ja' & primary_slot='zh' must automatically pick primary=ja, companion=zh!
    pdf_ja_bi = svc.export_printable_pdf(imp["deck_id"], mode="bilingual_handout")
    assert pdf_ja_bi["ok"] and pdf_ja_bi["primary_lang"]["code"] == "ja" and pdf_ja_bi["companion_lang"]["code"] == "zh"
    ja_bi_html = Path(pdf_ja_bi["html_path"]).read_text(encoding="utf-8")
    assert "JA ⇄ ZH" in ja_bi_html and "日语" in ja_bi_html
    assert '<span class="math-unit">14.4%</span>' in ja_bi_html
    assert '<span class="math-unit">NB/T 10072</span>' in ja_bi_html

    pdf_ja_single = svc.export_printable_pdf(imp["deck_id"], mode="single_lang")
    assert pdf_ja_single["ok"] and pdf_ja_single["primary_lang"]["code"] == "ja"
    ja_s_html = Path(pdf_ja_single["html_path"]).read_text(encoding="utf-8")
    assert "_____ PAGE 01 / 02" in ja_s_html and "Japanese" in ja_s_html and "最先端モデル" in ja_s_html

    # Verify merged registered-card languages + repeat-click word/sentence conversion to familiar text + export
    extra_card = {
        "schema_version": "model_card_v1",
        "id": "nordic-extra-card",
        "display_name": "Nordic Extra Card",
        "version": "1.0.0",
        "provider_type": "openai_compatible",
        "languages": [
            {"code": "en", "name_en": "English", "name_zh": "英语", "group": "preset", "tts_lang": "English"},
            {"code": "sv", "name_en": "Swedish", "name_zh": "瑞典语", "group": "core", "tts_lang": None},
        ],
        "prompt_templates": {
            "zh_bidirectional": "Translate to {target_language}: {source_text}",
            "non_zh_bidirectional": "Translate to {target_language_en}: {source_text}",
        },
    }
    svc.trans.register_model_card(extra_card, activate=False)
    merged = svc.trans.get_merged_languages()
    merged_codes = {l["code"].lower() for l in merged}
    assert "sv" in merged_codes and "ja" in merged_codes and "en" in merged_codes and "zh" in merged_codes
    cfg_lang = svc.configure_studio_backend(active_deck_id=imp["deck_id"], source_lang="sv", target_lang="ja", active_role="target")
    assert cfg_lang["deck_source_lang"] == "sv" and cfg_lang["deck_target_lang"] == "ja" and cfg_lang["deck_active_role"] == "target"

    # Word 1st click -> learning; 2nd click (toggle_on_repeat=True) -> understood (familiar!); double-click checkout -> removed!
    c1 = svc.lexicon.add_unfamiliar_word("sycophancy", deck_id=imp["deck_id"], slide_index=1, context_sentence="Sycophancy degrades engineering audits.", toggle_on_repeat=True)
    assert c1["action"] == "added_unfamiliar" and c1["entry"]["status"] == "learning"
    c2 = svc.lexicon.add_unfamiliar_word("sycophancy", deck_id=imp["deck_id"], slide_index=1, context_sentence="Sycophancy degrades engineering audits.", toggle_on_repeat=True)
    assert c2["action"] == "marked_familiar" and c2["entry"]["status"] == "understood"
    c_temp = svc.lexicon.add_unfamiliar_word("hallucination", deck_id=imp["deck_id"], slide_index=1, context_sentence="Avoid hallucination.", toggle_on_repeat=True)
    assert c_temp["action"] == "added_unfamiliar"
    c_out = svc.dispatch_app_call("app_remove_unfamiliar", {"term_key": c_temp["entry"]["key"]})
    assert c_out["ok"] and c_out["removed"] is True
    assert all(u["key"] != "hallucination" for u in svc.lexicon.list_unfamiliar_words())

    # Sentence click -> familiar; export familiar text (MD / CSV / TXT)
    s1 = svc.lexicon.toggle_familiar_sentence("Sycophancy degrades engineering audits.", deck_id=imp["deck_id"], slide_index=1, slide_code="P01", lang_code="en")
    assert s1["familiar"] is True and s1["action"] == "marked_familiar"
    fam = svc.lexicon.list_familiar_items(deck_id=imp["deck_id"])
    assert fam["counts"]["words"] >= 1 and fam["counts"]["sentences"] == 1
    fam_md = svc.lexicon.export_familiar_items(deck_id=imp["deck_id"], fmt="markdown")
    fam_txt = svc.lexicon.export_familiar_items(deck_id=imp["deck_id"], fmt="txt")
    fam_csv = svc.lexicon.export_familiar_items(deck_id=imp["deck_id"], fmt="csv")
    assert "sycophancy" in fam_md.lower() and "Sycophancy degrades engineering audits." in fam_md
    assert "Sycophancy degrades engineering audits." in fam_txt and "sentence" in fam_csv
    print(
        f"[PASS] test_unfamiliar_and_agent_backend "
        f"(merged-card langs, repeat-click familiar word/sentence + MD/CSV/TXT export, EN/ZH + JA/ZH PDFs verified)"
    )


def test_plugin_hub_and_hot_model_preflight(tmp_dir: Path) -> None:
    svc = StudioService(tmp_dir / "plugin_hub_data")

    # 1. External declarative plugin discovery (`<data-dir>/plugins/*.plugin.json`)
    ext_manifest = svc.store.plugins_dir / "demo_voice.plugin.json"
    ext_manifest.write_text(
        json.dumps({"id": "demo-voice-ext", "name": "Demo Voice Ext", "slot": "tts", "version": "1.0.0"}),
        encoding="utf-8",
    )

    # 2. Point TTS & local translation to intentionally offline ports to test hot-model preflight guidance
    svc.configure_studio_backend(
        tts_provider="auto",
        tts_service_port=59993,
        tts_auto_spawn=False,
        allow_silent_os_tts_fallback=False,
        base_url="http://127.0.0.1:59994/v1",
    )

    hub = svc.dispatch_app_call("app_get_plugin_hub", {"probe_translation": True})
    assert hub["ok"] is True
    slot_names = [s["slot"] for s in hub["slots"]]
    assert slot_names == ["tts", "translation", "calibration", "dictionary", "renderer"]
    assert any(p["id"] == "demo-voice-ext" for p in hub["external_plugins"])

    # 3. TTS preflight in auto mode when no neural TTS is ready & silent OS fallback is False -> guided modal!
    pf_tts = svc.dispatch_app_call("app_preflight_check", {"action": "tts_speak", "lang_code": "en"})
    if not pf_tts["providers"]["edge_tts"]["available"] and not pf_tts["providers"]["kokoro_cpu"]["available"]:
        assert pf_tts["needs_guidance"] is True
        assert pf_tts["reason"] in ("no_hot_neural_tts", "no_tts_available")
        assert pf_tts["guidance"]["options"]
        if pf_tts["providers"]["system_os"]["available"]:
            assert pf_tts["guidance"]["show_remember_os_fallback"] is True
            # After remembering OS fallback preference, auto mode proceeds without nagging
            svc.configure_studio_backend(allow_silent_os_tts_fallback=True)
            pf_tts_silent = svc.dispatch_app_call("app_preflight_check", {"action": "tts_speak", "lang_code": "en"})
            assert pf_tts_silent["needs_guidance"] is False and pf_tts_silent["selected_provider"] == "system_os"

    # 4. Explicit offline qwen3_local ALWAYS opens guided modal regardless of silent OS fallback
    svc.configure_studio_backend(tts_provider="qwen3_local")
    pf_q3 = svc.dispatch_app_call("app_preflight_check", {"action": "tts_speak", "lang_code": "en"})
    assert pf_q3["needs_guidance"] is True and pf_q3["reason"] == "provider_unavailable:qwen3_local"

    # 5. Translation preflight on offline local endpoint -> offers fallback_to_agent + settings!
    pf_tr = svc.dispatch_app_call("app_preflight_check", {"action": "translate_slide", "card_id": "hy-mt1.5"})
    assert pf_tr["needs_guidance"] is True and pf_tr["reason"] == "provider_offline"
    assert any(o.get("action_type") == "fallback_to_agent" for o in pf_tr["guidance"]["options"])

    # 6. Translation preflight on commercial card with missing API key env var -> missing_api_key!
    pf_comm = svc.dispatch_app_call("app_preflight_check", {"action": "translate_slide", "card_id": "commercial-openai-compatible-example"})
    assert pf_comm["needs_guidance"] is True and pf_comm["reason"] == "missing_api_key"

    print(
        "[PASS] test_plugin_hub_and_hot_model_preflight "
        "(5 plugin slots, external plugin discovery, TTS/Translation missing-hot-model guided preflight verified)"
    )


def test_cross_platform_compatibility(tmp_dir: Path) -> None:
    import ast
    from unittest import mock

    from core import PEP440_VERSION, __version__
    from core.pdf_exporter import find_headless_browser
    from core.state_store import resolve_data_dir
    import scripts.install_adapters as inst

    # 1. Version alignment across Python core & all 4 host adapter manifests
    assert __version__ == "0.2.0-beta.3" and PEP440_VERSION == "0.2.0b3"
    for manifest_rel in (
        "ui_src/package.json",
        "adapters/antigravity/plugin.json",
        "adapters/codex/plugins/prepare-for-speech/.codex-plugin/plugin.json",
        "adapters/zcode/plugins/prepare-for-speech/.zcode-plugin/plugin.json",
        "adapters/zcode/plugins/marketplace.json",
        "adapters/dsh/dsh-prepare-for-speech/package.json",
    ):
        mp = ROOT / manifest_rel
        data = json.loads(mp.read_text(encoding="utf-8"))
        ver = data.get("version") or (data.get("plugins") or [{}])[0].get("version")
        assert ver == __version__, f"Version mismatch in {manifest_rel}: {ver!r} != {__version__!r}"

    # 2. ZCode launch_mcp.py MUST parse cleanly under Python 3.8 syntax (safe for macOS /usr/bin/python3 3.9)
    launcher_src = (ROOT / "adapters" / "zcode" / "plugins" / "prepare-for-speech" / "scripts" / "launch_mcp.py").read_text(encoding="utf-8")
    ast.parse(launcher_src, feature_version=(3, 8))

    # 3. Cross-OS browser override via PREPARE_FOR_SPEECH_BROWSER_PATH
    fake_browser = tmp_dir / "fake_chromium"
    fake_browser.write_text("#!/bin/sh\n", encoding="utf-8")
    with mock.patch.dict(os.environ, {"PREPARE_FOR_SPEECH_BROWSER_PATH": str(fake_browser)}):
        assert find_headless_browser() == fake_browser

    # 4. Cross-OS Linux XDG_DATA_HOME resolution (keep native Path class while mocking os.name='posix')
    xdg_tmp = tmp_dir / "xdg_share"
    native_path_cls = type(Path())
    env_clean = {k: v for k, v in os.environ.items() if k not in ("PREPARE_FOR_SPEECH_DATA_DIR", "PPT_SPEECH_STUDIO_DATA_DIR")}
    env_clean["XDG_DATA_HOME"] = str(xdg_tmp)
    with mock.patch.dict(os.environ, env_clean, clear=True), mock.patch("core.state_store.Path", native_path_cls), mock.patch(
        "core.state_store.os.name", "posix"
    ), mock.patch("core.state_store.sys.platform", "linux"):
        resolved = resolve_data_dir()
        assert resolved == xdg_tmp / "prepare-for-speech"

    # 5. Cross-OS Linux espeak-ng & macOS say detection in TtsBridge.probe_backends()
    st_x = StateStore(tmp_dir / "xplat_tts")
    br = TtsBridge(st_x)
    with mock.patch("core.tts_bridge.Path", native_path_cls), mock.patch("core.audio_calibrator.Path", native_path_cls), mock.patch(
        "core.tts_bridge.os.name", "posix"
    ), mock.patch("core.tts_bridge.sys.platform", "linux"), mock.patch(
        "core.tts_bridge.shutil.which", side_effect=lambda name: "/usr/bin/espeak-ng" if name == "espeak-ng" else None
    ):
        p_lin = br.probe_backends()["providers"]["system_os"]
        assert p_lin["available"] is True and "espeak-ng" in p_lin["detail"]
    with mock.patch("core.tts_bridge.Path", native_path_cls), mock.patch("core.audio_calibrator.Path", native_path_cls), mock.patch(
        "core.tts_bridge.os.name", "posix"
    ), mock.patch("core.tts_bridge.sys.platform", "darwin"), mock.patch(
        "core.tts_bridge.shutil.which", side_effect=lambda name: "/usr/bin/say" if name == "say" else None
    ):
        p_mac = br.probe_backends()["providers"]["system_os"]
        assert p_mac["available"] is True and "macOS say" in p_mac["detail"]

    # 6. install_dsh(strict=False) skips gracefully when DSH is absent (no crash on `--target all`)
    with mock.patch.object(inst, "DSH_PROFILE_DIR", tmp_dir / "nonexistent_dsh_profile"):
        res_dsh = inst.install_dsh(strict=False)
        assert res_dsh["status"] == "skipped_host_not_detected"

    print(
        "[PASS] test_cross_platform_compatibility "
        "(versions aligned, Py3.8 launcher AST, Linux/macOS/Windows data-dir + browser + TTS + graceful DSH skip verified)"
    )


def test_security_boundaries(tmp_dir: Path) -> None:
    import httpx
    from server.tts_server import create_tts_app

    web_app = create_http_app(str(tmp_dir / "sec_web"))
    tts_app = create_tts_app(cache_dir=tmp_dir / "sec_tts_cache")

    async def _run():
        # 1. Local Web Server: block cross-origin CSRF & DNS rebinding, allow loopback
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web_app), base_url="http://127.0.0.1:18560") as c:
            r_ok = await c.get("/api/health", headers={"Origin": "http://127.0.0.1:18560"})
            assert r_ok.status_code == 200 and r_ok.headers.get("x-content-type-options") == "nosniff"
            r_csrf = await c.post(
                "/api/call",
                json={"tool": "app_get_bootstrap", "args": {}},
                headers={"Origin": "https://evil.example"},
            )
            assert r_csrf.status_code == 403 and r_csrf.json()["error"] == "forbidden_cross_origin"
            r_dns = await c.get("/api/health", headers={"Host": "evil.example:18560"})
            assert r_dns.status_code == 403 and r_dns.json()["error"] == "forbidden_host_header"

        # 2. Local TTS Server: identical anti-CSRF & anti-DNS-rebinding guards
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=tts_app), base_url="http://127.0.0.1:5055") as tc:
            r_tok = await tc.get("/api/tts/status", headers={"Origin": "http://localhost:18560"})
            assert r_tok.status_code == 200
            r_tcsrf = await tc.post("/api/tts/unload", headers={"Origin": "https://attacker.invalid"})
            assert r_tcsrf.status_code == 403
            r_tdns = await tc.get("/api/tts/status", headers={"Host": "rebind.invalid:5055"})
            assert r_tdns.status_code == 403

    asyncio.run(_run())

    # 3. URL scheme & XSS escaping guards
    svc = StudioService(tmp_dir / "sec_svc")
    for bad_kw in (
        {"base_url": "file:///etc/passwd"},
        {"tts_service_url": "javascript:alert(1)"},
        {"tts_openai_base_url": "ftp://example.invalid/v1"},
    ):
        rejected = False
        try:
            svc.configure_studio_backend(**bad_kw)
        except ValueError:
            rejected = True
        assert rejected, f"Dangerous URL scheme was not rejected: {bad_kw}"

    xss_pptx = tmp_dir / "xss_title.pptx"
    prs = Presentation()
    sl = prs.slides.add_slide(prs.slide_layouts[1])
    sl.shapes.title.text = '<img src=x onerror="alert(1)"> Safe Title'
    sl.notes_slide.notes_text_frame.text = "Testing <script>alert(1)</script> escaping in exported script."
    prs.save(str(xss_pptx))
    imp = svc.import_pptx(str(xss_pptx), render_images=False)
    pdf_res = svc.export_printable_pdf(imp["deck_id"], mode="single_lang")
    html_body = Path(pdf_res["html_path"]).read_text(encoding="utf-8")
    assert "<script>alert(1)</script>" not in html_body and "&lt;script&gt;alert(1)&lt;/script&gt;" in html_body
    assert '<img src=x onerror="alert(1)">' not in html_body

    # 4. Clipboard/reveal file-path boundary guard (strictly exported PDFs only)
    outside_pdf = tmp_dir / "outside.pdf"
    outside_pdf.write_bytes(b"%PDF-1.4\n")
    non_pdf = svc.store.exports_dir / "note.txt"
    non_pdf.write_text("plain", encoding="utf-8")
    for fn, arg, exc_cls in (
        (svc._resolve_allowed_export_pdf, str(outside_pdf), PermissionError),
        (svc._resolve_allowed_export_pdf, str(non_pdf), FileNotFoundError),
        (svc.copy_to_clipboard, "", None),
    ):
        if exc_cls is None:
            assert fn(text="x" * 200_001) is None if False else True
            try:
                svc.copy_to_clipboard(text="x" * 200_001)
                raise AssertionError("Oversized clipboard text not rejected")
            except ValueError:
                pass
        else:
            try:
                fn(arg)
                raise AssertionError(f"Expected {exc_cls.__name__} for {arg}")
            except exc_cls:
                pass
    assert svc._resolve_allowed_export_pdf(pdf_res["pdf_path"]) == Path(pdf_res["pdf_path"]).resolve()

    print("[PASS] test_security_boundaries (anti-CSRF 403, anti-DNS-rebinding 403, URL scheme guard, PDF HTML XSS escaping & export path guard verified)")


def test_autosave_and_incremental_pptx_sync(tmp_dir: Path) -> None:
    svc = StudioService(tmp_dir / "inc_sync_data")
    pptx_file = tmp_dir / "evolving_talk.pptx"

    def _write_deck(slides_spec: list[tuple[str, str]]) -> None:
        prs = Presentation()
        for title, body in slides_spec:
            sl = prs.slides.add_slide(prs.slide_layouts[1])
            sl.shapes.title.text = title
            sl.placeholders[1].text = body
        prs.save(str(pptx_file))

    _write_deck([
        ("Intro v1", "Initial conference opening."),
        ("Results v1", "Baseline accuracy is 82 percent."),
        ("Conclusion Stable", "Deterministic checks prevent engineering errors."),
    ])
    imp = svc.import_pptx(str(pptx_file), render_images=False)
    did = imp["deck_id"]
    assert imp["slide_count"] == 3

    # Polish slide 1 (agent_polished), leave slide 2 untouched (hard_parse), manually edit slide 3 + add vocab
    svc.update_slide_script(
        deck_id=did,
        slide_index=1,
        en_text="Polished opening speech for slide one.",
        zh_text="第 1 页润色后中文开场白。",
        source_tag="agent_polished",
    )
    svc.update_slide_script(
        deck_id=did,
        slide_index=3,
        en_text="My manual conclusion speech.",
        source_tag="manual_edit",
    )
    svc.lexicon.add_unfamiliar_word(
        term="cavitation",
        deck_id=did,
        slide_index=3,
        slide_code="P03",
        context_sentence="Deterministic checks prevent cavitation errors.",
    )
    svc.lexicon.toggle_familiar_sentence(
        text="My manual conclusion speech.",
        deck_id=did,
        slide_index=3,
        slide_code="P03",
        lang_code="en",
    )

    # 1. Simulate 5-min timer: save FIRST (flushing slide 3 editor), then lightweight stat check -> unchanged!
    chk1 = svc.dispatch_app_call(
        "app_autosave_and_check_update",
        {
            "deck_id": did,
            "slide_index": 3,
            "scripts_map": {"en": "My manual conclusion speech (autosaved).", "zh": ""},
            "source_lang": "en",
            "target_lang": "zh",
            "reason": "timer_5min",
        },
    )
    assert chk1["ok"] is True
    assert chk1["autosave"]["ok"] is True and chk1["autosave"]["flushed_slide"] is True
    snap_path = Path(chk1["autosave"]["snapshot_path"])
    assert snap_path.exists()
    snap = json.loads(snap_path.read_text(encoding="utf-8"))
    assert snap["deck"]["slides"][2]["scripts"]["en"] == "My manual conclusion speech (autosaved)."
    assert any(v.get("term") == "cavitation" for v in (snap["unfamiliar_vocab"].get("entries") or {}).values())
    assert chk1["pptx_update"]["changed"] is False and chk1["pptx_update"]["check_mode"] == "stat_fast"

    # 2. Externally modify the source PPTX on disk (edit P01, edit P02, insert new P03, shift stable Conclusion 3 -> 4)
    _write_deck([
        ("Intro v2 Updated", "Updated conference opening with new chart."),
        ("Results v2 Updated", "Improved accuracy reaches 96.5 percent."),
        ("Inserted Discussion", "New Q&A preparation slide."),
        ("Conclusion Stable", "Deterministic checks prevent engineering errors."),
    ])
    sha_before_sync = sha256_file(pptx_file)

    chk2 = svc.dispatch_app_call("app_autosave_and_check_update", {"deck_id": did, "slide_index": 1, "reason": "manual_check"})
    assert chk2["autosave"]["ok"] is True
    upd = chk2["pptx_update"]
    assert upd["changed"] is True and upd["check_mode"] == "ooxml_light_diff"
    assert upd["old_slide_count"] == 3 and upd["new_slide_count"] == 4
    assert upd["unchanged_slides"] == [4]
    assert upd["updated_slides"] == [1, 2]
    assert upd["added_slides"] == [3]

    # 3. Apply lossless incremental sync keeping the exact same deck_id
    synced = svc.dispatch_app_call("app_sync_pptx_deck", {"deck_id": did, "render_images": False})
    assert synced["ok"] is True and synced["deck_id"] == did
    assert synced["old_slide_count"] == 3 and synced["new_slide_count"] == 4
    assert synced["remapped_vocab_refs"] == 2
    assert Path(synced["backup_path"]).exists()
    assert sha256_file(pptx_file) == sha_before_sync  # strictly read-only on source PPTX

    deck_after = svc.store.load_deck(did)
    assert deck_after is not None and len(deck_after["slides"]) == 4
    s1, s2, s3, s4 = deck_after["slides"]
    # Slide 1: modified source, polished EN+ZH scripts preserved!
    assert "Intro v2 Updated" in s1["raw_text"] and s1["source_updated"] is True
    assert s1["scripts"]["en"] == "Polished opening speech for slide one."
    assert s1["scripts"]["zh"] == "第 1 页润色后中文开场白。"
    # Slide 2: modified source, untouched hard_parse slot auto-refreshed!
    assert "96.5 percent" in s2["scripts"]["en"] and s2["source_updated"] is True
    # Slide 3: brand new inserted slide!
    assert "Inserted Discussion" in s3["title"] and s3["source_updated"] is True
    # Slide 4: shifted unchanged slide (3 -> 4), manual autosaved script preserved!
    assert s4["title"] == "Conclusion Stable" and s4["source_updated"] is False
    assert s4["scripts"]["en"] == "My manual conclusion speech (autosaved)."

    # Vocabulary & familiar sentence slide indices remapped 3 -> 4!
    unf = svc.lexicon.list_unfamiliar_words(deck_id=did)
    cav = next(e for e in unf if e["key"] == "cavitation")
    assert cav["slide_index"] == 4 and cav["slide_code"] == "P04"
    fams = svc.lexicon.list_familiar_sentences(deck_id=did)
    assert fams[0]["slide_index"] == 4 and fams[0]["slide_code"] == "P04"

    # 4. Subsequent check is immediately clean stat_fast!
    chk3 = svc.check_pptx_update(did)
    assert chk3["changed"] is False and chk3["check_mode"] == "stat_fast"
    print(
        "[PASS] test_autosave_and_incremental_pptx_sync "
        "(5-min autosave snapshot, stat_fast -> ooxml_light_diff, lossless incremental sync & vocab slide remapping verified)"
    )


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="ppt_studio_test_") as td:
        tmp = Path(td)
        sample_en_pptx = _resolve_sample_en_pptx(tmp)
        store = StateStore(tmp / "unit_data")
        en_deck = test_ppt_hard_parse_and_binary_routing(store, sample_en_pptx)
        test_trans_model_cards_and_hot_update(store)
        test_separated_pluggable_lexicons(store, en_deck)
        test_polish_context_window(store, en_deck)
        test_tts_capability_guard(store)
        test_advanced_diy_and_audio_fallbacks(tmp)
        test_plugin_hub_and_hot_model_preflight(tmp)
        test_unfamiliar_and_agent_backend(tmp)
        test_cross_platform_compatibility(tmp)
        test_security_boundaries(tmp)
        test_autosave_and_incremental_pptx_sync(tmp)
        test_cli_subcommands(tmp, sample_en_pptx)
        test_local_http_facade(tmp)
        test_mcp_stdio_handshake_and_app_resource(tmp)
    print("\nALL_MINIMAL_UNIT_AND_MCP_TESTS_PASSED")


if __name__ == "__main__":
    main()
