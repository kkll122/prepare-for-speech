# -*- coding: utf-8 -*-
"""Unified MCP + MCP Apps Server (SEP-1865) for Antigravity, ZCode, Codex, and DSH NEXT."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import mcp.types as mcp_types

try:
    from mcp.server.mcpserver import MCPServer as _MCPServer  # mcp >= 2.0
except ImportError:
    from mcp.server.fastmcp import FastMCP as _MCPServer  # mcp 1.x

from core.state_store import UI_DIST_HTML
from server.studio_service import StudioService

APP_URI = "ui://prepare-for-speech/app.html"

PANE_META = {
    "ui": {"resourceUri": APP_URI, "surface": "prepare-for-speech"},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "Prepare for Speech"},
            {"type": "global", "title": "Prepare for Speech"},
        ]
    },
}

INLINE_META = {
    "ui": {"resourceUri": APP_URI},
}

APP_ONLY_META = {
    "ui": {"visibility": ["app"]},
}


def _make_tool_result(summary_text: str, structured: dict[str, Any], is_error: bool = False) -> mcp_types.CallToolResult:
    return mcp_types.CallToolResult(
        content=[mcp_types.TextContent(type="text", text=summary_text)],
        structuredContent=structured,
        isError=is_error,
    )


def create_mcp_server(data_dir: str | None = None) -> _MCPServer:
    svc = StudioService(data_dir)
    mcp = _MCPServer("prepare-for-speech")

    @mcp.resource(
        APP_URI,
        name="Prepare for Speech App",
        title="Prepare for Speech",
        description="Interactive side-pane PPT hard-parser, bilingual speech studio, pluggable lexicon extractor, and Qwen3-TTS shadowing trainer.",
        mime_type="text/html;profile=mcp-app",
        meta={"ui": {"prefersBorder": False}},
    )
    def app_html() -> str:
        override = os.environ.get("PREPARE_FOR_SPEECH_APP_HTML") or os.environ.get("PPT_SPEECH_APP_HTML")
        html_path = Path(override) if override else UI_DIST_HTML
        if not html_path.exists():
            return "<!doctype html><html><body><h3>Prepare for Speech UI not built yet.</h3></body></html>"
        return html_path.read_text(encoding="utf-8")

    # =========================================================================
    # Public Agent + App Tools (Model-callable & Side-Pane Driven)
    # =========================================================================

    @mcp.tool(
        name="open_studio",
        title="Prepare for Speech",
        description=(
            "Open or focus the interactive Prepare for Speech panel in the right side pane. "
            "All arguments are optional so entrypoint launches with {} open the latest deck or import screen."
        ),
        meta=PANE_META,
    )
    def open_studio(deck_id: str = "", slide_index: int = 1) -> mcp_types.CallToolResult:
        boot = svc.get_bootstrap(deck_id=deck_id, slide_index=slide_index)
        d = boot.get("deck")
        msg = (
            f"Opened Prepare for Speech on '{d['deck_name']}' ({d['slide_count']} slides, "
            f"primary={d['primary_slot']}, target={d['target_lang']}, slide P{slide_index:02d})."
            if d
            else "Opened Prepare for Speech (no deck imported yet; use import_pptx or the panel file picker)."
        )
        # Keep trajectory structuredContent compact (< 64 KB); app fetches heavy media via app-only tools
        compact = {
            "action": "open_studio",
            "deck_id": d["deck_id"] if d else "",
            "slide_index": slide_index,
            "deck_summary": d,
            "active_model_card_id": boot["active_model_card"]["id"],
            "deck_count": len(boot["decks"]),
        }
        return _make_tool_result(msg, compact)

    @mcp.tool(
        name="import_pptx",
        title="Import and Hard-Parse PPTX",
        description=(
            "Deterministically hard-parse a local .pptx file (read-only; never modifies .pptx), render slide previews, "
            "auto-classify primary language into English or Chinese preset slot, and open the result in the right pane."
        ),
        meta=PANE_META,
    )
    def import_pptx(
        file_path: str,
        deck_name: str = "",
        render_images: bool = True,
        target_lang: str = "",
    ) -> mcp_types.CallToolResult:
        try:
            res = svc.import_pptx(file_path=file_path, deck_name=deck_name, render_images=render_images, target_lang=target_lang)
            msg = (
                f"Hard-parsed '{res['deck_name']}' ({res['slide_count']} slides) -> "
                f"assigned primary_slot='{res['primary_slot']}', target_lang='{res['target_lang']}', "
                f"render_status='{res['render_status']}', deck_id='{res['deck_id']}'."
            )
            return _make_tool_result(msg, {"action": "import_pptx", "slide_index": 1, **res})
        except Exception as exc:
            return _make_tool_result(f"import_pptx failed: {exc}", {"ok": False, "error": str(exc)}, is_error=True)

    @mcp.tool(
        name="check_pptx_update",
        title="Lightweight Check for External PPTX Changes",
        description=(
            "Check whether the bound source .pptx file has changed on disk without re-rendering images "
            "(O(1) stat fast-path -> SHA-256 verification -> lightweight OOXML slide diff; strictly read-only on .pptx)."
        ),
        meta=PANE_META,
    )
    def check_pptx_update(deck_id: str = "") -> mcp_types.CallToolResult:
        try:
            res = svc.check_pptx_update(deck_id=deck_id)
            if not res.get("available"):
                msg = f"PPTX update check skipped: {res.get('reason', 'not_available')}."
            elif res.get("changed"):
                msg = str(res.get("summary") or f"Source PPTX changed ({res.get('check_mode')}).")
            else:
                msg = f"Source PPTX is up to date ({res.get('check_mode', 'unchanged')})."
            return _make_tool_result(msg, res)
        except Exception as exc:
            return _make_tool_result(f"check_pptx_update failed: {exc}", {"ok": False, "error": str(exc)}, is_error=True)

    @mcp.tool(
        name="sync_pptx_deck",
        title="Incrementally Sync Modified PPTX into Existing Deck",
        description=(
            "Save a pre-sync autosave checkpoint (scripts + unfamiliar/familiar vocab), then incrementally sync an "
            "externally modified source .pptx into the same deck_id: preserves polished/manual scripts and remaps "
            "shifted slide indices in vocabulary stores while refreshing untouched hard-parsed slides and previews."
        ),
        meta=PANE_META,
    )
    def sync_pptx_deck_tool(deck_id: str = "", render_images: bool = True) -> mcp_types.CallToolResult:
        try:
            res = svc.sync_pptx_deck(deck_id=deck_id, render_images=render_images)
            msg = (
                f"Incrementally synced '{res['deck_name']}' ({res['old_slide_count']}->{res['new_slide_count']} slides): "
                f"unchanged={len(res['unchanged_slides'])}, updated={len(res['updated_slides'])}, "
                f"added={len(res['added_slides'])}, removed={res['removed_slide_count']}, "
                f"preserved_scripts={res['preserved_scripts_count']}, remapped_vocab={res['remapped_vocab_refs']}."
            )
            return _make_tool_result(msg, {"action": "sync_pptx_deck", "slide_index": 1, **res})
        except Exception as exc:
            return _make_tool_result(f"sync_pptx_deck failed: {exc}", {"ok": False, "error": str(exc)}, is_error=True)

    @mcp.tool(
        name="get_studio_state",
        title="Inspect Full Studio State & Backend Config",
        description=(
            "Inspect the full current Prepare for Speech state: decks, active slide, primary/target language, "
            "active translation model card & endpoint, system prompts, TTS settings/status, lexicon packs, and unfamiliar vocabulary."
        ),
    )
    def get_studio_state(deck_id: str = "", slide_index: int = 1) -> mcp_types.CallToolResult:
        try:
            boot = svc.get_bootstrap(deck_id=deck_id, slide_index=slide_index)
            # Keep active_model_card languages compact for model context (codes + names)
            card = dict(boot["active_model_card"])
            card["language_codes"] = [l["code"] for l in card.get("languages") or []]
            card.pop("languages", None)
            compact = {
                **boot,
                "active_model_card": card,
            }
            d = boot.get("deck")
            msg = (
                f"Studio state: deck='{d['deck_name']}' ({d['slide_count']} slides, slot={d['primary_slot']}, target={d['target_lang']}), "
                f"model_card={card['id']}, unfamiliar={boot['unfamiliar_counts']['total']}."
                if d
                else f"Studio state: no deck imported, model_card={card['id']}, unfamiliar={boot['unfamiliar_counts']['total']}."
            )
            return _make_tool_result(msg, compact)
        except Exception as exc:
            return _make_tool_result(f"get_studio_state failed: {exc}", {"ok": False, "error": str(exc)}, is_error=True)

    @mcp.tool(
        name="get_deck_slides",
        title="Read Hard-Parsed Slides & Scripts",
        description="Read hard-parsed text, speaker notes, and existing EN/ZH/multi-language scripts for a slide range (end_slide=0 means all slides).",
    )
    def get_deck_slides(
        deck_id: str = "",
        start_slide: int = 1,
        end_slide: int = 0,
        include_raw_text: bool = True,
        include_scripts: bool = True,
    ) -> mcp_types.CallToolResult:
        try:
            res = svc.get_deck_slides(
                deck_id=deck_id,
                start_slide=start_slide,
                end_slide=end_slide,
                include_raw_text=include_raw_text,
                include_scripts=include_scripts,
            )
            msg = f"Loaded {len(res['slides'])} slides (P{res['range'][0]:02d}-P{res['range'][1]:02d}) from '{res['deck_name']}'."
            return _make_tool_result(msg, res)
        except Exception as exc:
            return _make_tool_result(f"get_deck_slides failed: {exc}", {"ok": False, "error": str(exc)}, is_error=True)

    @mcp.tool(
        name="update_slide_script",
        title="Write Slide Bilingual Script to Studio",
        description=(
            "Implant or update English/Chinese (or any model-card target language) speech scripts, translations, or language slot for a slide "
            "and immediately refresh the open right side pane."
        ),
        meta=PANE_META,
    )
    def update_slide_script(
        deck_id: str,
        slide_index: int,
        en_text: str | None = None,
        zh_text: str | None = None,
        extra_lang_code: str = "",
        extra_lang_text: str | None = None,
        target_lang: str = "",
        assigned_slot: str = "",
        source_tag: str = "agent_polished",
    ) -> mcp_types.CallToolResult:
        try:
            res = svc.update_slide_script(
                deck_id=deck_id,
                slide_index=slide_index,
                en_text=en_text,
                zh_text=zh_text,
                extra_lang_code=extra_lang_code,
                extra_lang_text=extra_lang_text,
                target_lang=target_lang,
                assigned_slot=assigned_slot,
                source_tag=source_tag,
            )
            msg = f"Updated {res['code']} scripts on deck '{res['deck_id']}' (source={source_tag})."
            return _make_tool_result(
                msg,
                {
                    "action": "update_slide_script",
                    "deck_id": res["deck_id"],
                    "slide_index": res["slide_index"],
                    "code": res["code"],
                    "assigned_slot": res["assigned_slot"],
                    "script_sources": res["script_sources"],
                    "vocab_counts": res["vocab"]["counts"],
                },
            )
        except Exception as exc:
            return _make_tool_result(f"update_slide_script failed: {exc}", {"ok": False, "error": str(exc)}, is_error=True)

    @mcp.tool(
        name="batch_update_slides",
        title="Batch-Implant Translations or Scripts Across Slides",
        description=(
            "Implant English/Chinese/extra-language translations, oral scripts, or slot assignments for multiple slides (or an entire deck) in one call. "
            "Each item in `updates` accepts {slide_index, en_text, zh_text, extra_lang_code, extra_lang_text, assigned_slot, source_tag}."
        ),
        meta=PANE_META,
    )
    def batch_update_slides(
        deck_id: str,
        updates: list[dict[str, Any]],
        target_lang: str = "",
        source_tag: str = "agent_implanted",
    ) -> mcp_types.CallToolResult:
        try:
            res = svc.batch_update_slides(deck_id=deck_id, updates=updates, target_lang=target_lang, source_tag=source_tag)
            msg = f"Batch-implanted {res['updated_count']} slides ({', '.join(res['updated_codes'][:8])}) on '{res['deck_id']}'."
            return _make_tool_result(msg, {"action": "batch_update_slides", **res})
        except Exception as exc:
            return _make_tool_result(f"batch_update_slides failed: {exc}", {"ok": False, "error": str(exc)}, is_error=True)

    @mcp.tool(
        name="configure_studio_backend",
        title="Configure Any Studio Backend & Advanced DIY Option (Ports, Multi-Backend TTS, Calibration, Model, Prompts, Lexicons)",
        description=(
            "Master configuration tool giving the main agent full control over EVERY Prepare for Speech option, including Advanced DIY Mode: "
            "advanced_mode toggle, local web host/port, multi-backend TTS provider (auto|qwen3_local|kokoro_cpu|edge_tts|openai_compat|system_os), "
            "fallback_order, custom TTS port/URL/script/model/voices/api_key_env, audio speed & loudness calibration backend (auto|ffmpeg_rubberband|ffmpeg_atempo|none), "
            "active deck/slide, language slots, translation model cards, system prompts, polish window radii, and lexicon packs."
        ),
        meta=PANE_META,
    )
    def configure_studio_backend(
        advanced_mode: bool | None = None,
        local_web_host: str = "",
        local_web_port: int = 0,
        active_deck_id: str = "",
        slide_index: int = 0,
        primary_slot: str = "",
        source_lang: str = "",
        target_lang: str = "",
        active_role: str = "",
        active_model_card_id: str = "",
        base_url: str = "",
        model_id: str = "",
        api_key_env: str = "",
        rate_limit_rps: float = 0.0,
        timeout_sec: float = 0.0,
        translation_system_prompt: str | None = None,
        speech_draft_system_prompt: str | None = None,
        polish_system_prompt: str | None = None,
        force_system_prompt: bool | None = None,
        custom_prompt_templates: dict[str, str] | None = None,
        tts_provider: str = "",
        tts_fallback_order: list[str] | None = None,
        tts_service_host: str = "",
        tts_service_port: int = 0,
        tts_service_url: str = "",
        tts_python_exe: str | None = None,
        tts_server_script: str | None = None,
        tts_qwen3_model_path: str | None = None,
        tts_qwen3_device: str = "",
        tts_auto_spawn: bool | None = None,
        tts_speaker: str = "",
        tts_target_wpm: float = -1.0,
        tts_default_lang: str = "",
        tts_edge_voice_en: str = "",
        tts_edge_voice_zh: str = "",
        tts_kokoro_model_path: str | None = None,
        tts_kokoro_voices_path: str | None = None,
        tts_kokoro_voice: str = "",
        tts_openai_base_url: str | None = None,
        tts_openai_model: str = "",
        tts_openai_voice: str = "",
        tts_openai_api_key_env: str | None = None,
        calibration_backend: str = "",
        calibration_ffmpeg_path: str | None = None,
        calibration_enabled: bool | None = None,
        calibration_min_tempo: float = -1.0,
        calibration_max_tempo: float = -1.0,
        calibration_loudness_normalize: bool | None = None,
        calibration_target_lufs: float = 0.0,
        calibration_output_format: str = "",
        polish_img_radius: int = -1,
        polish_text_radius: int = -1,
        enabled_lexicon_packs: list[str] | None = None,
    ) -> mcp_types.CallToolResult:
        try:
            res = svc.configure_studio_backend(
                advanced_mode=advanced_mode,
                local_web_host=local_web_host or None,
                local_web_port=local_web_port if local_web_port > 0 else None,
                active_deck_id=active_deck_id or None,
                slide_index=slide_index if slide_index > 0 else None,
                primary_slot=primary_slot or None,
                source_lang=source_lang or None,
                target_lang=target_lang or None,
                active_role=active_role or None,
                active_model_card_id=active_model_card_id or None,
                base_url=base_url or None,
                model_id=model_id or None,
                api_key_env=api_key_env if api_key_env else None,
                rate_limit_rps=rate_limit_rps if rate_limit_rps > 0 else None,
                timeout_sec=timeout_sec if timeout_sec > 0 else None,
                translation_system_prompt=translation_system_prompt,
                speech_draft_system_prompt=speech_draft_system_prompt,
                polish_system_prompt=polish_system_prompt,
                force_system_prompt=force_system_prompt,
                custom_prompt_templates=custom_prompt_templates,
                tts_provider=tts_provider or None,
                tts_fallback_order=tts_fallback_order,
                tts_service_host=tts_service_host or None,
                tts_service_port=tts_service_port if tts_service_port > 0 else None,
                tts_service_url=tts_service_url or None,
                tts_python_exe=tts_python_exe,
                tts_server_script=tts_server_script,
                tts_qwen3_model_path=tts_qwen3_model_path,
                tts_qwen3_device=tts_qwen3_device or None,
                tts_auto_spawn=tts_auto_spawn,
                tts_speaker=tts_speaker or None,
                tts_target_wpm=tts_target_wpm if tts_target_wpm >= 0 else None,
                tts_default_lang=tts_default_lang or None,
                tts_edge_voice_en=tts_edge_voice_en or None,
                tts_edge_voice_zh=tts_edge_voice_zh or None,
                tts_kokoro_model_path=tts_kokoro_model_path,
                tts_kokoro_voices_path=tts_kokoro_voices_path,
                tts_kokoro_voice=tts_kokoro_voice or None,
                tts_openai_base_url=tts_openai_base_url,
                tts_openai_model=tts_openai_model or None,
                tts_openai_voice=tts_openai_voice or None,
                tts_openai_api_key_env=tts_openai_api_key_env,
                calibration_backend=calibration_backend or None,
                calibration_ffmpeg_path=calibration_ffmpeg_path,
                calibration_enabled=calibration_enabled,
                calibration_min_tempo=calibration_min_tempo if calibration_min_tempo > 0 else None,
                calibration_max_tempo=calibration_max_tempo if calibration_max_tempo > 0 else None,
                calibration_loudness_normalize=calibration_loudness_normalize,
                calibration_target_lufs=calibration_target_lufs if calibration_target_lufs < 0 else None,
                calibration_output_format=calibration_output_format or None,
                polish_img_radius=polish_img_radius if polish_img_radius >= 0 else None,
                polish_text_radius=polish_text_radius if polish_text_radius >= 0 else None,
                enabled_lexicon_packs=enabled_lexicon_packs,
            )
            msg = f"Updated studio backend ({', '.join(res['applied']) or 'no-op'})."
            return _make_tool_result(msg, {"action": "configure_studio_backend", **res})
        except Exception as exc:
            return _make_tool_result(f"configure_studio_backend failed: {exc}", {"ok": False, "error": str(exc)}, is_error=True)

    @mcp.tool(
        name="translate_or_draft_slide",
        title="Translate or Draft Slide Script via Active Trans Model Card",
        description=(
            "Translate or draft the opposite-language speech script for a slide using the active translation model card "
            "(default: HY-MT1.5 local card; upgradable to paid commercial APIs) with automatic terminology intervention."
        ),
        meta=PANE_META,
    )
    def translate_or_draft_slide(
        deck_id: str,
        slide_index: int,
        source_lang: str = "",
        target_lang: str = "",
        mode: str = "translate",
        card_id: str = "",
    ) -> mcp_types.CallToolResult:
        try:
            res = svc.translate_or_draft_slide(
                deck_id=deck_id,
                slide_index=slide_index,
                source_lang=source_lang,
                target_lang=target_lang,
                mode=mode,
                card_id=card_id,
            )
            msg = (
                f"Generated '{res['target_lang']}' script for {res['code']} via {res['card_id']} ({res['model_used']}, "
                f"glossary_terms={res['glossary_injected']})."
            )
            return _make_tool_result(msg, {"action": "translate_or_draft_slide", **res})
        except Exception as exc:
            return _make_tool_result(f"translate_or_draft_slide failed: {exc}", {"ok": False, "error": str(exc)}, is_error=True)

    @mcp.tool(
        name="build_polish_context",
        title="Build Context Packet for Slide Polish (±1 Image / ±5 Text)",
        description=(
            "Build and save a structured polish context packet containing adjacent slide images (default ±1) "
            "and surrounding slide text/scripts (default ±5) plus locked numbers/codes."
        ),
    )
    def build_polish_context(
        deck_id: str,
        slide_index: int,
        img_radius: int = 1,
        text_radius: int = 5,
        target_wpm: float = 125.0,
        extra_instructions: str = "",
    ) -> mcp_types.CallToolResult:
        try:
            pkt = svc.build_polish_context(
                deck_id=deck_id,
                slide_index=slide_index,
                img_radius=img_radius,
                text_radius=text_radius,
                target_wpm=target_wpm,
                extra_instructions=extra_instructions,
            )
            msg = f"Built polish packet for {pkt['target_slide']['code']} at {pkt['packet_path']} (img ±{img_radius}, text ±{text_radius})."
            return _make_tool_result(
                msg,
                {
                    "ok": True,
                    "packet_path": pkt["packet_path"],
                    "window": pkt["window"],
                    "image_context": pkt["image_context"],
                    "agent_prompt": pkt["agent_prompt"],
                },
            )
        except Exception as exc:
            return _make_tool_result(f"build_polish_context failed: {exc}", {"ok": False, "error": str(exc)}, is_error=True)

    @mcp.tool(
        name="extract_slide_vocab",
        title="Extract Separated Advanced & Domain Vocabulary",
        description="Run the separated pluggable lexicon engine on a slide (slide_index>=1) or whole deck (slide_index=0).",
    )
    def extract_slide_vocab(
        deck_id: str,
        slide_index: int = 0,
        include_heuristic: bool = True,
        hide_mastered: bool = False,
        max_items: int = 40,
    ) -> mcp_types.CallToolResult:
        try:
            res = svc.extract_slide_vocab(
                deck_id=deck_id,
                slide_index=slide_index,
                include_heuristic=include_heuristic,
                hide_mastered=hide_mastered,
                max_items=max_items,
            )
            c = res["counts"]
            msg = f"Extracted {c['total']} terms ({c['domain']} domain + {c['academic']} academic) using {len(res['active_packs'])} lexicon packs."
            return _make_tool_result(msg, res)
        except Exception as exc:
            return _make_tool_result(f"extract_slide_vocab failed: {exc}", {"ok": False, "error": str(exc)}, is_error=True)

    @mcp.tool(
        name="register_trans_model_card",
        title="Register or Update Translation Model Card",
        description="Hot-register or update a model_card_v1 JSON file/payload (e.g., future paid commercial translation API or updated HY-MT card).",
        meta=PANE_META,
    )
    def register_trans_model_card(card_json_or_path: str, activate: bool = False) -> mcp_types.CallToolResult:
        try:
            res = svc.trans.register_model_card(card_json_or_path, activate=activate)
            return _make_tool_result(f"Registered model card '{res['card_id']}' v{res['version']} ({res['language_count']} langs).", res)
        except Exception as exc:
            return _make_tool_result(f"register_trans_model_card failed: {exc}", {"ok": False, "error": str(exc)}, is_error=True)

    @mcp.tool(
        name="configure_trans_provider",
        title="Configure Translation Provider Endpoint",
        description="Bind or update base_url, model_id, api_key_env (env var NAME only, never raw secrets), and rate_limit_rps for a registered model card.",
        meta=PANE_META,
    )
    def configure_trans_provider(
        card_id: str,
        base_url: str = "",
        model_id: str = "",
        api_key_env: str = "",
        rate_limit_rps: float = 0.0,
        timeout_sec: float = 0.0,
        activate: bool = True,
    ) -> mcp_types.CallToolResult:
        try:
            res = svc.trans.configure_provider(
                card_id=card_id,
                base_url=base_url or None,
                model_id=model_id or None,
                api_key_env=api_key_env if api_key_env else None,
                rate_limit_rps=rate_limit_rps if rate_limit_rps > 0 else None,
                timeout_sec=timeout_sec if timeout_sec > 0 else None,
                activate=activate,
            )
            return _make_tool_result(f"Configured provider '{card_id}' -> {res['effective_endpoint']['base_url']}.", res)
        except Exception as exc:
            return _make_tool_result(f"configure_trans_provider failed: {exc}", {"ok": False, "error": str(exc)}, is_error=True)

    @mcp.tool(
        name="probe_trans_provider",
        title="Probe Translation / LLM Backend Connectivity",
        description="Check whether the configured translation/LLM endpoint is reachable and list currently loaded models.",
    )
    def probe_trans_provider(card_id: str = "") -> mcp_types.CallToolResult:
        try:
            res = svc.trans.probe_provider(card_id or None)
            msg = (
                f"Provider '{res['card_id']}' ONLINE ({res['base_url']}), loaded={res.get('loaded_models', [])}."
                if res.get("online")
                else f"Provider '{res['card_id']}' OFFLINE ({res['base_url']}): {res.get('detail', res.get('http_status'))}"
            )
            return _make_tool_result(msg, res)
        except Exception as exc:
            return _make_tool_result(f"probe_trans_provider failed: {exc}", {"ok": False, "error": str(exc)}, is_error=True)

    @mcp.tool(
        name="import_lexicon_pack",
        title="Import External Lexicon Pack Plugin",
        description="Import an external exam or domain vocabulary pack (.lexicon.json, .csv, or .txt) into the separated lexicon library.",
        meta=PANE_META,
    )
    def import_lexicon_pack(
        source_path_or_text: str,
        pack_id: str = "",
        name: str = "",
        category: str = "exam_tier",
        level: str = "Custom",
        language: str = "en",
        fmt: str = "auto",
        enable: bool = True,
    ) -> mcp_types.CallToolResult:
        try:
            res = svc.lexicon.import_pack(
                source_path_or_text=source_path_or_text,
                pack_id=pack_id or None,
                name=name or None,
                category=category,
                level=level,
                language=language,
                fmt=fmt,
                enable=enable,
            )
            return _make_tool_result(f"Imported lexicon pack '{res['pack_id']}' ({res['entry_count']} entries).", res)
        except Exception as exc:
            return _make_tool_result(f"import_lexicon_pack failed: {exc}", {"ok": False, "error": str(exc)}, is_error=True)

    @mcp.tool(
        name="toggle_lexicon_packs",
        title="Enable or Disable Lexicon Packs",
        description="Set the active list of separated lexicon pack IDs used for vocabulary filtering and extraction.",
        meta=PANE_META,
    )
    def toggle_lexicon_packs(pack_ids: list[str]) -> mcp_types.CallToolResult:
        try:
            res = svc.lexicon.set_enabled_packs(pack_ids)
            return _make_tool_result(f"Enabled lexicon packs: {', '.join(res['enabled_lexicon_packs'])}.", res)
        except Exception as exc:
            return _make_tool_result(f"toggle_lexicon_packs failed: {exc}", {"ok": False, "error": str(exc)}, is_error=True)

    @mcp.tool(
        name="toggle_mastered_word",
        title="Mark Vocabulary Term Mastered / Unmastered",
        description="Mark a vocabulary term key as mastered or unmastered.",
        meta=PANE_META,
    )
    def toggle_mastered_word(term_key: str, mastered: bool = True) -> mcp_types.CallToolResult:
        try:
            res = svc.lexicon.toggle_mastered(term_key, mastered=mastered)
            return _make_tool_result(f"Word '{res['term']}' mastered={res['mastered']}.", res)
        except Exception as exc:
            return _make_tool_result(f"toggle_mastered_word failed: {exc}", {"ok": False, "error": str(exc)}, is_error=True)

    @mcp.tool(
        name="export_vocabulary",
        title="Export Vocabulary, Unfamiliar Words, or Familiar Text (Markdown / CSV / TXT)",
        description="Export separated academic/domain vocabulary (scope='extracted'), unfamiliar words (scope='unfamiliar'), or familiar words & sentences (scope='familiar').",
    )
    def export_vocabulary(deck_id: str = "", slide_index: int = 0, scope: str = "extracted", fmt: str = "markdown") -> mcp_types.CallToolResult:
        try:
            if scope == "familiar":
                data = svc.lexicon.list_familiar_items(deck_id=deck_id, slide_index=slide_index)
                content = svc.lexicon.export_familiar_items(deck_id=deck_id, slide_index=slide_index, fmt=fmt)
                return _make_tool_result(
                    f"Exported {data['counts']['total']} familiar items ({fmt}).",
                    {"ok": True, "scope": scope, "fmt": fmt, "counts": data["counts"], "content": content},
                )
            if scope == "unfamiliar":
                items = svc.lexicon.list_unfamiliar_words(deck_id=deck_id, slide_index=slide_index)
                content = svc.lexicon.export_unfamiliar_vocab(items, fmt=fmt)
                return _make_tool_result(f"Exported {len(items)} unfamiliar words ({fmt}).", {"ok": True, "scope": scope, "fmt": fmt, "count": len(items), "content": content})
            res = svc.extract_slide_vocab(deck_id=deck_id, slide_index=slide_index, max_items=120)
            content = svc.lexicon.export_vocabulary(res, fmt=fmt)
            return _make_tool_result(f"Exported {res['counts']['total']} extracted terms ({fmt}).", {"ok": True, "scope": scope, "fmt": fmt, "count": res["counts"]["total"], "content": content})
        except Exception as exc:
            return _make_tool_result(f"export_vocabulary failed: {exc}", {"ok": False, "error": str(exc)}, is_error=True)

    @mcp.tool(
        name="list_unfamiliar_vocab",
        title="List User Unfamiliar Vocabulary",
        description="List words clicked/added by the user to the unfamiliar vocabulary book, including context sentences and explanation status.",
    )
    def list_unfamiliar_vocab(
        deck_id: str = "",
        slide_index: int = 0,
        status: str = "",
        only_pending_explain: bool = False,
    ) -> mcp_types.CallToolResult:
        try:
            items = svc.lexicon.list_unfamiliar_words(
                deck_id=deck_id,
                slide_index=slide_index,
                status=status,
                only_pending_explain=only_pending_explain,
            )
            return _make_tool_result(f"Found {len(items)} unfamiliar vocabulary entries.", {"ok": True, "count": len(items), "entries": items})
        except Exception as exc:
            return _make_tool_result(f"list_unfamiliar_vocab failed: {exc}", {"ok": False, "error": str(exc)}, is_error=True)

    @mcp.tool(
        name="add_unfamiliar_word",
        title="Add or Update Unfamiliar English Word",
        description="Add an English word to the unfamiliar vocabulary book (with optional IPA, Chinese gloss, contextual explanation, and usage note).",
        meta=PANE_META,
    )
    def add_unfamiliar_word(
        term: str,
        deck_id: str = "",
        slide_index: int = 0,
        context_sentence: str = "",
        ipa: str = "",
        stress: str = "",
        pos: str = "",
        zh: str = "",
        explanation: str = "",
        usage_note: str = "",
        status: str = "learning",
    ) -> mcp_types.CallToolResult:
        try:
            res = svc.lexicon.add_unfamiliar_word(
                term=term,
                deck_id=deck_id,
                slide_index=slide_index,
                context_sentence=context_sentence,
                ipa=ipa,
                stress=stress,
                pos=pos,
                zh=zh,
                explanation=explanation,
                usage_note=usage_note,
                status=status,
            )
            e = res["entry"]
            return _make_tool_result(f"Saved unfamiliar word '{e['term']}' (gloss_status={e['gloss_status']}, zh={e['zh'] or 'pending'}).", res)
        except Exception as exc:
            return _make_tool_result(f"add_unfamiliar_word failed: {exc}", {"ok": False, "error": str(exc)}, is_error=True)

    @mcp.tool(
        name="explain_unfamiliar_words",
        title="Batch-Implant Explanations for Unfamiliar Words",
        description=(
            "Implant IPA, stress, part of speech, Chinese gloss, contextual explanation, and usage notes into the user's unfamiliar vocabulary book. "
            "Each item in `entries` accepts {term, ipa, stress, pos, zh, explanation, usage_note, status}."
        ),
        meta=PANE_META,
    )
    def explain_unfamiliar_words(entries: list[dict[str, Any]]) -> mcp_types.CallToolResult:
        try:
            res = svc.lexicon.batch_explain_unfamiliar_words(entries)
            return _make_tool_result(f"Implanted explanations for {res['updated_count']} unfamiliar words.", res)
        except Exception as exc:
            return _make_tool_result(f"explain_unfamiliar_words failed: {exc}", {"ok": False, "error": str(exc)}, is_error=True)

    @mcp.tool(
        name="remove_unfamiliar_word",
        title="Remove Unfamiliar Word",
        description="Remove a word from the unfamiliar vocabulary book by key/term.",
        meta=PANE_META,
    )
    def remove_unfamiliar_word(term_key: str) -> mcp_types.CallToolResult:
        try:
            res = svc.lexicon.remove_unfamiliar_word(term_key)
            return _make_tool_result(f"Removed '{res['key']}' (removed={res['removed']}).", res)
        except Exception as exc:
            return _make_tool_result(f"remove_unfamiliar_word failed: {exc}", {"ok": False, "error": str(exc)}, is_error=True)

    @mcp.tool(
        name="toggle_unfamiliar_status",
        title="Toggle Unfamiliar Word Status (learning / understood)",
        description="Mark an unfamiliar word as 'understood' or back to 'learning'.",
        meta=PANE_META,
    )
    def toggle_unfamiliar_status(term_key: str, status: str = "understood") -> mcp_types.CallToolResult:
        try:
            res = svc.lexicon.toggle_unfamiliar_status(term_key, status=status)
            return _make_tool_result(f"Unfamiliar word '{res['entry']['term']}' status -> {res['entry']['status']}.", res)
        except Exception as exc:
            return _make_tool_result(f"toggle_unfamiliar_status failed: {exc}", {"ok": False, "error": str(exc)}, is_error=True)

    @mcp.tool(
        name="list_familiar_items",
        title="List Familiar Words & Familiar Sentences",
        description="List all words and sentences the user has converted to familiar text (via repeat-click or status toggle).",
    )
    def list_familiar_items(deck_id: str = "", slide_index: int = 0) -> mcp_types.CallToolResult:
        try:
            res = svc.lexicon.list_familiar_items(deck_id=deck_id, slide_index=slide_index)
            c = res["counts"]
            return _make_tool_result(f"Found {c['total']} familiar items ({c['words']} words + {c['sentences']} sentences).", res)
        except Exception as exc:
            return _make_tool_result(f"list_familiar_items failed: {exc}", {"ok": False, "error": str(exc)}, is_error=True)

    @mcp.tool(
        name="toggle_familiar_sentence",
        title="Toggle Sentence / Block Familiarity",
        description="Convert a sentence/block to familiar text (familiar=True) or back to learning (familiar=False); omit familiar to toggle.",
        meta=PANE_META,
    )
    def toggle_familiar_sentence(
        text: str,
        deck_id: str = "",
        slide_index: int = 0,
        slide_code: str = "",
        lang_code: str = "en",
        familiar: bool | None = None,
    ) -> mcp_types.CallToolResult:
        try:
            res = svc.lexicon.toggle_familiar_sentence(
                text=text,
                deck_id=deck_id,
                slide_index=slide_index,
                slide_code=slide_code,
                lang_code=lang_code,
                familiar=familiar,
            )
            return _make_tool_result(f"Sentence familiar={res['familiar']} (action={res['action']}).", res)
        except Exception as exc:
            return _make_tool_result(f"toggle_familiar_sentence failed: {exc}", {"ok": False, "error": str(exc)}, is_error=True)

    @mcp.tool(
        name="export_familiar_items",
        title="Export Familiar Words & Sentences (Markdown / CSV / TXT)",
        description="Export all familiar words and familiar sentences as Markdown, CSV, or plain TXT.",
    )
    def export_familiar_items(deck_id: str = "", slide_index: int = 0, fmt: str = "markdown") -> mcp_types.CallToolResult:
        try:
            content = svc.lexicon.export_familiar_items(deck_id=deck_id, slide_index=slide_index, fmt=fmt)
            data = svc.lexicon.list_familiar_items(deck_id=deck_id, slide_index=slide_index)
            return _make_tool_result(
                f"Exported {data['counts']['total']} familiar items ({fmt}).",
                {"ok": True, "fmt": fmt, "counts": data["counts"], "content": content},
            )
        except Exception as exc:
            return _make_tool_result(f"export_familiar_items failed: {exc}", {"ok": False, "error": str(exc)}, is_error=True)

    @mcp.tool(
        name="export_printable_pdf",
        title="Export Language-Aware Printable Handout or Single-Language Script PDF",
        description=(
            "Export a printable PDF strictly following the selected language(s) from the active translation model card: "
            "mode='bilingual_handout' (A4 landscape paginated practice sheet: 16:9 slide preview + companion_lang + primary_lang) "
            "or mode='single_lang' (alias 'pure_en'; A4 portrait continuous script in primary_lang separated by _____ PAGE XX / NN _____ banners). "
            "Set auto_translate_missing=True to automatically call the active trans model card to fill slides missing scripts in the selected language(s). "
            "Automatically bolds unfamiliar & advanced vocabulary and highlights minimal-unit math/parameter/standard tokens with shaded pills."
        ),
    )
    def export_printable_pdf_tool(
        deck_id: str = "",
        mode: str = "bilingual_handout",
        primary_lang: str = "",
        companion_lang: str = "",
        output_path: str = "",
        target_wpm: float = 0.0,
        include_unfamiliar: bool = True,
        include_advanced_vocab: bool = True,
        highlight_math: bool = True,
        include_vocab_appendix: bool = False,
        slide_range: str = "",
        auto_translate_missing: bool = False,
        translate_mode: str = "draft_speech",
    ) -> mcp_types.CallToolResult:
        try:
            res = svc.export_printable_pdf(
                deck_id=deck_id,
                mode=mode,
                primary_lang=primary_lang,
                companion_lang=companion_lang,
                output_path=output_path,
                target_wpm=target_wpm,
                include_unfamiliar=include_unfamiliar,
                include_advanced_vocab=include_advanced_vocab,
                highlight_math=highlight_math,
                include_vocab_appendix=include_vocab_appendix,
                slide_range=slide_range,
                auto_translate_missing=auto_translate_missing,
                translate_mode=translate_mode,
                return_base64=False,
            )
            if not res.get("ok"):
                return _make_tool_result(f"PDF export unavailable: {res.get('detail') or res.get('error')}", res, is_error=True)
            pl = res["primary_lang"]["code"]
            cl = res["companion_lang"]["code"] if res.get("companion_lang") else ""
            lang_desc = f"{pl}<->{cl}" if cl else pl
            msg = (
                f"Exported printable PDF ({res['mode']}, lang={lang_desc}, {res['page_count']} pages, {res['size_bytes']//1024} KB, "
                f"bold_vocab={res['stats']['bold_vocab_hits']}, math_chips={res['stats']['math_unit_hits']}, "
                f"auto_translated={res.get('auto_translated_count', 0)}) -> {res['pdf_path']}"
            )
            return _make_tool_result(msg, res)
        except Exception as exc:
            return _make_tool_result(f"export_printable_pdf failed: {exc}", {"ok": False, "error": str(exc)}, is_error=True)

    @mcp.tool(
        name="tts_status",
        title="Check Multi-Backend TTS & Audio Calibration Status",
        description="Inspect all TTS backends (Qwen3-TTS GPU, Kokoro CPU, Edge-TTS, OpenAI-compat, OS fallback), GPU VRAM usage, and FFmpeg calibration capabilities.",
    )
    def tts_status() -> mcp_types.CallToolResult:
        try:
            st = svc.tts.get_status()
            cal = st.get("calibration") or {}
            msg = (
                f"TTS configured={st.get('configured_provider')}, active_ready={st.get('active_ready_provider')}, "
                f"qwen3_online={st.get('online')}, calibration={cal.get('recommended_backend')}."
            )
            return _make_tool_result(msg, st)
        except Exception as exc:
            return _make_tool_result(f"tts_status failed: {exc}", {"ok": False, "error": str(exc)}, is_error=True)

    @mcp.tool(
        name="tts_synthesize",
        title="Synthesize Speech Audio via Active TTS & Calibration Pipeline",
        description="Synthesize shadowing audio via active TTS provider (with automatic fallback chain & WPM/loudness calibration) into cache.",
    )
    def tts_synthesize(
        text: str,
        lang_code: str = "en",
        speaker: str = "",
        target_wpm: float = 0.0,
        slide_code: str = "clip",
        force: bool = False,
        provider: str = "",
    ) -> mcp_types.CallToolResult:
        try:
            cfg = svc.store.get_config().get("tts_defaults") or {}
            res = svc.tts.synthesize(
                text=text,
                lang_code=lang_code or str(cfg.get("default_lang") or "en"),
                speaker=speaker or str(cfg.get("speaker") or "Aiden"),
                target_wpm=target_wpm if target_wpm > 0 else float(cfg.get("target_wpm") or 125.0),
                slide_code=slide_code,
                force=force,
                return_base64=False,
                auto_start=bool(cfg.get("auto_spawn", False)),
                provider_override=provider,
            )
            msg = (
                f"Synthesized TTS clip (provider={res.get('provider_used')}, cal={res.get('calibration_backend_used')}, "
                f"lang={res.get('lang_code')}, cache_hit={res.get('cache_hit')}) -> {res.get('audio_path')}"
                if res.get("ok")
                else f"TTS synthesis not available: {res.get('detail') or res.get('error')}"
            )
            return _make_tool_result(msg, res, is_error=not bool(res.get("ok")))
        except Exception as exc:
            return _make_tool_result(f"tts_synthesize failed: {exc}", {"ok": False, "error": str(exc)}, is_error=True)

    @mcp.tool(
        name="tts_unload",
        title="Unload Qwen3-TTS Model from GPU VRAM",
        description="Release Qwen3-TTS GPU VRAM on demand.",
    )
    def tts_unload() -> mcp_types.CallToolResult:
        try:
            res = svc.tts.unload()
            return _make_tool_result(f"TTS unload: unloaded={res.get('unloaded')}.", res)
        except Exception as exc:
            return _make_tool_result(f"tts_unload failed: {exc}", {"ok": False, "error": str(exc)}, is_error=True)

    # =========================================================================
    # App-Only Tools (UI iframe <-> Server; keeps large images/audio off model context)
    # =========================================================================

    def _app_call(tool_name: str, payload: dict[str, Any]) -> mcp_types.CallToolResult:
        try:
            res = svc.dispatch_app_call(tool_name, payload)
            return _make_tool_result(json.dumps({"ok": res.get("ok", True)}), res)
        except Exception as exc:
            return _make_tool_result(str(exc), {"ok": False, "error": str(exc)}, is_error=True)

    @mcp.tool(name="app_get_bootstrap", meta=APP_ONLY_META)
    def app_get_bootstrap(deck_id: str = "", slide_index: int = 1) -> mcp_types.CallToolResult:
        return _app_call("app_get_bootstrap", {"deck_id": deck_id, "slide_index": slide_index})

    @mcp.tool(name="app_get_slide_image", meta=APP_ONLY_META)
    def app_get_slide_image(deck_id: str, slide_index: int) -> mcp_types.CallToolResult:
        return _app_call("app_get_slide_image", {"deck_id": deck_id, "slide_index": slide_index})

    @mcp.tool(name="app_import_pptx", meta=APP_ONLY_META)
    def app_import_pptx(file_path: str, deck_name: str = "", render_images: bool = True, target_lang: str = "") -> mcp_types.CallToolResult:
        return _app_call("app_import_pptx", {"file_path": file_path, "deck_name": deck_name, "render_images": render_images, "target_lang": target_lang})

    @mcp.tool(name="app_upload_pptx_base64", meta=APP_ONLY_META)
    def app_upload_pptx_base64(filename: str, data_base64: str, render_images: bool = True) -> mcp_types.CallToolResult:
        return _app_call("app_upload_pptx_base64", {"filename": filename, "data_base64": data_base64, "render_images": render_images})

    @mcp.tool(name="app_check_pptx_update", meta=APP_ONLY_META)
    def app_check_pptx_update(deck_id: str = "") -> mcp_types.CallToolResult:
        return _app_call("app_check_pptx_update", {"deck_id": deck_id})

    @mcp.tool(name="app_autosave_and_check_update", meta=APP_ONLY_META)
    def app_autosave_and_check_update(
        deck_id: str = "",
        slide_index: int = 1,
        scripts_map: dict[str, str] | None = None,
        source_lang: str = "",
        target_lang: str = "",
        reason: str = "timer_5min",
    ) -> mcp_types.CallToolResult:
        return _app_call(
            "app_autosave_and_check_update",
            {
                "deck_id": deck_id,
                "slide_index": slide_index,
                "scripts_map": scripts_map,
                "source_lang": source_lang,
                "target_lang": target_lang,
                "reason": reason,
            },
        )

    @mcp.tool(name="app_sync_pptx_deck", meta=APP_ONLY_META)
    def app_sync_pptx_deck(deck_id: str = "", render_images: bool = True) -> mcp_types.CallToolResult:
        return _app_call("app_sync_pptx_deck", {"deck_id": deck_id, "render_images": render_images})

    @mcp.tool(name="app_save_slide_scripts", meta=APP_ONLY_META)
    def app_save_slide_scripts(
        deck_id: str,
        slide_index: int,
        en_text: str | None = None,
        zh_text: str | None = None,
        extra_lang_code: str = "",
        extra_lang_text: str | None = None,
        scripts_map: dict[str, str] | None = None,
        source_lang: str = "",
        target_lang: str = "",
    ) -> mcp_types.CallToolResult:
        return _app_call(
            "app_save_slide_scripts",
            {
                "deck_id": deck_id,
                "slide_index": slide_index,
                "en_text": en_text,
                "zh_text": zh_text,
                "extra_lang_code": extra_lang_code,
                "extra_lang_text": extra_lang_text,
                "scripts_map": scripts_map,
                "source_lang": source_lang,
                "target_lang": target_lang,
            },
        )

    @mcp.tool(name="app_translate_slide", meta=APP_ONLY_META)
    def app_translate_slide(
        deck_id: str,
        slide_index: int,
        source_lang: str = "",
        target_lang: str = "",
        mode: str = "translate",
        card_id: str = "",
    ) -> mcp_types.CallToolResult:
        return _app_call(
            "app_translate_slide",
            {
                "deck_id": deck_id,
                "slide_index": slide_index,
                "source_lang": source_lang,
                "target_lang": target_lang,
                "mode": mode,
                "card_id": card_id,
            },
        )

    @mcp.tool(name="app_build_polish_packet", meta=APP_ONLY_META)
    def app_build_polish_packet(
        deck_id: str,
        slide_index: int,
        img_radius: int = 1,
        text_radius: int = 5,
        target_wpm: float = 125.0,
        extra_instructions: str = "",
    ) -> mcp_types.CallToolResult:
        return _app_call(
            "app_build_polish_packet",
            {
                "deck_id": deck_id,
                "slide_index": slide_index,
                "img_radius": img_radius,
                "text_radius": text_radius,
                "target_wpm": target_wpm,
                "extra_instructions": extra_instructions,
            },
        )

    @mcp.tool(name="app_extract_vocab", meta=APP_ONLY_META)
    def app_extract_vocab(
        deck_id: str,
        slide_index: int = 0,
        enabled_packs: list[str] | None = None,
        include_heuristic: bool = True,
        hide_mastered: bool = False,
    ) -> mcp_types.CallToolResult:
        return _app_call(
            "app_extract_vocab",
            {
                "deck_id": deck_id,
                "slide_index": slide_index,
                "enabled_packs": enabled_packs,
                "include_heuristic": include_heuristic,
                "hide_mastered": hide_mastered,
            },
        )

    @mcp.tool(name="app_toggle_lexicon_packs", meta=APP_ONLY_META)
    def app_toggle_lexicon_packs(pack_ids: list[str]) -> mcp_types.CallToolResult:
        return _app_call("app_toggle_lexicon_packs", {"pack_ids": pack_ids})

    @mcp.tool(name="app_toggle_mastered", meta=APP_ONLY_META)
    def app_toggle_mastered(term_key: str, mastered: bool = True) -> mcp_types.CallToolResult:
        return _app_call("app_toggle_mastered", {"term_key": term_key, "mastered": mastered})

    @mcp.tool(name="app_import_lexicon_pack", meta=APP_ONLY_META)
    def app_import_lexicon_pack(
        source_path_or_text: str,
        pack_id: str = "",
        name: str = "",
        category: str = "exam_tier",
        level: str = "Custom",
        language: str = "en",
        fmt: str = "auto",
        enable: bool = True,
    ) -> mcp_types.CallToolResult:
        return _app_call(
            "app_import_lexicon_pack",
            {
                "source_path_or_text": source_path_or_text,
                "pack_id": pack_id,
                "name": name,
                "category": category,
                "level": level,
                "language": language,
                "fmt": fmt,
                "enable": enable,
            },
        )

    @mcp.tool(name="app_export_vocab", meta=APP_ONLY_META)
    def app_export_vocab(deck_id: str, slide_index: int = 0, fmt: str = "markdown") -> mcp_types.CallToolResult:
        return _app_call("app_export_vocab", {"deck_id": deck_id, "slide_index": slide_index, "fmt": fmt})

    @mcp.tool(name="app_tts_synthesize", meta=APP_ONLY_META)
    def app_tts_synthesize(
        text: str,
        lang_code: str = "en",
        speaker: str = "Aiden",
        target_wpm: float = 125.0,
        slide_code: str = "clip",
        force: bool = False,
        provider: str = "",
    ) -> mcp_types.CallToolResult:
        return _app_call(
            "app_tts_synthesize",
            {
                "text": text,
                "lang_code": lang_code,
                "speaker": speaker,
                "target_wpm": target_wpm,
                "slide_code": slide_code,
                "force": force,
                "provider": provider,
            },
        )

    @mcp.tool(name="app_tts_status", meta=APP_ONLY_META)
    def app_tts_status() -> mcp_types.CallToolResult:
        return _app_call("app_tts_status", {})

    @mcp.tool(name="app_probe_audio_stack", meta=APP_ONLY_META)
    def app_probe_audio_stack() -> mcp_types.CallToolResult:
        return _app_call("app_probe_audio_stack", {})

    @mcp.tool(name="app_tts_unload", meta=APP_ONLY_META)
    def app_tts_unload() -> mcp_types.CallToolResult:
        return _app_call("app_tts_unload", {})

    @mcp.tool(name="app_switch_model_card", meta=APP_ONLY_META)
    def app_switch_model_card(card_id: str) -> mcp_types.CallToolResult:
        return _app_call("app_switch_model_card", {"card_id": card_id})

    @mcp.tool(name="app_configure_provider", meta=APP_ONLY_META)
    def app_configure_provider(
        card_id: str,
        base_url: str = "",
        model_id: str = "",
        api_key_env: str = "",
        rate_limit_rps: float = 0.0,
        activate: bool = True,
    ) -> mcp_types.CallToolResult:
        return _app_call(
            "app_configure_provider",
            {
                "card_id": card_id,
                "base_url": base_url,
                "model_id": model_id,
                "api_key_env": api_key_env,
                "rate_limit_rps": rate_limit_rps,
                "activate": activate,
            },
        )

    @mcp.tool(name="app_register_model_card", meta=APP_ONLY_META)
    def app_register_model_card(card_json_or_path: str, activate: bool = True) -> mcp_types.CallToolResult:
        return _app_call("app_register_model_card", {"card_json_or_path": card_json_or_path, "activate": activate})

    @mcp.tool(name="app_probe_provider", meta=APP_ONLY_META)
    def app_probe_provider(card_id: str = "") -> mcp_types.CallToolResult:
        return _app_call("app_probe_provider", {"card_id": card_id})

    @mcp.tool(name="app_poll_rev", meta=APP_ONLY_META)
    def app_poll_rev(deck_id: str = "") -> mcp_types.CallToolResult:
        return _app_call("app_poll_rev", {"deck_id": deck_id})

    @mcp.tool(name="app_configure_backend", meta=APP_ONLY_META)
    def app_configure_backend(
        advanced_mode: bool | None = None,
        local_web_host: str = "",
        local_web_port: int = 0,
        active_deck_id: str = "",
        slide_index: int = 0,
        primary_slot: str = "",
        source_lang: str = "",
        target_lang: str = "",
        active_role: str = "",
        active_model_card_id: str = "",
        base_url: str = "",
        model_id: str = "",
        api_key_env: str = "",
        rate_limit_rps: float = 0.0,
        timeout_sec: float = 0.0,
        translation_system_prompt: str | None = None,
        speech_draft_system_prompt: str | None = None,
        polish_system_prompt: str | None = None,
        force_system_prompt: bool | None = None,
        tts_provider: str = "",
        tts_fallback_order: list[str] | None = None,
        tts_service_host: str = "",
        tts_service_port: int = 0,
        tts_service_url: str = "",
        tts_python_exe: str | None = None,
        tts_server_script: str | None = None,
        tts_qwen3_model_path: str | None = None,
        tts_qwen3_device: str = "",
        tts_auto_spawn: bool | None = None,
        tts_speaker: str = "",
        tts_target_wpm: float = -1.0,
        tts_default_lang: str = "",
        tts_edge_voice_en: str = "",
        tts_edge_voice_zh: str = "",
        tts_kokoro_model_path: str | None = None,
        tts_kokoro_voices_path: str | None = None,
        tts_kokoro_voice: str = "",
        tts_openai_base_url: str | None = None,
        tts_openai_model: str = "",
        tts_openai_voice: str = "",
        tts_openai_api_key_env: str | None = None,
        calibration_backend: str = "",
        calibration_ffmpeg_path: str | None = None,
        calibration_enabled: bool | None = None,
        calibration_min_tempo: float = -1.0,
        calibration_max_tempo: float = -1.0,
        calibration_loudness_normalize: bool | None = None,
        calibration_target_lufs: float = 0.0,
        calibration_output_format: str = "",
        polish_img_radius: int = -1,
        polish_text_radius: int = -1,
        guide_on_missing_hot_model: bool | None = None,
        allow_silent_os_tts_fallback: bool | None = None,
    ) -> mcp_types.CallToolResult:
        payload: dict[str, Any] = {}
        if advanced_mode is not None:
            payload["advanced_mode"] = advanced_mode
        if local_web_host:
            payload["local_web_host"] = local_web_host
        if local_web_port > 0:
            payload["local_web_port"] = local_web_port
        if active_deck_id:
            payload["active_deck_id"] = active_deck_id
        if slide_index > 0:
            payload["slide_index"] = slide_index
        if primary_slot:
            payload["primary_slot"] = primary_slot
        if source_lang:
            payload["source_lang"] = source_lang
        if target_lang:
            payload["target_lang"] = target_lang
        if active_role:
            payload["active_role"] = active_role
        if active_model_card_id:
            payload["active_model_card_id"] = active_model_card_id
        if base_url:
            payload["base_url"] = base_url
        if model_id:
            payload["model_id"] = model_id
        if api_key_env:
            payload["api_key_env"] = api_key_env
        if rate_limit_rps > 0:
            payload["rate_limit_rps"] = rate_limit_rps
        if timeout_sec > 0:
            payload["timeout_sec"] = timeout_sec
        if translation_system_prompt is not None:
            payload["translation_system_prompt"] = translation_system_prompt
        if speech_draft_system_prompt is not None:
            payload["speech_draft_system_prompt"] = speech_draft_system_prompt
        if polish_system_prompt is not None:
            payload["polish_system_prompt"] = polish_system_prompt
        if force_system_prompt is not None:
            payload["force_system_prompt"] = force_system_prompt
        if tts_provider:
            payload["tts_provider"] = tts_provider
        if tts_fallback_order is not None:
            payload["tts_fallback_order"] = tts_fallback_order
        if tts_service_host:
            payload["tts_service_host"] = tts_service_host
        if tts_service_port > 0:
            payload["tts_service_port"] = tts_service_port
        if tts_service_url:
            payload["tts_service_url"] = tts_service_url
        if tts_python_exe is not None:
            payload["tts_python_exe"] = tts_python_exe
        if tts_server_script is not None:
            payload["tts_server_script"] = tts_server_script
        if tts_qwen3_model_path is not None:
            payload["tts_qwen3_model_path"] = tts_qwen3_model_path
        if tts_qwen3_device:
            payload["tts_qwen3_device"] = tts_qwen3_device
        if tts_auto_spawn is not None:
            payload["tts_auto_spawn"] = tts_auto_spawn
        if tts_speaker:
            payload["tts_speaker"] = tts_speaker
        if tts_target_wpm >= 0:
            payload["tts_target_wpm"] = tts_target_wpm
        if tts_default_lang:
            payload["tts_default_lang"] = tts_default_lang
        if tts_edge_voice_en:
            payload["tts_edge_voice_en"] = tts_edge_voice_en
        if tts_edge_voice_zh:
            payload["tts_edge_voice_zh"] = tts_edge_voice_zh
        if tts_kokoro_model_path is not None:
            payload["tts_kokoro_model_path"] = tts_kokoro_model_path
        if tts_kokoro_voices_path is not None:
            payload["tts_kokoro_voices_path"] = tts_kokoro_voices_path
        if tts_kokoro_voice:
            payload["tts_kokoro_voice"] = tts_kokoro_voice
        if tts_openai_base_url is not None:
            payload["tts_openai_base_url"] = tts_openai_base_url
        if tts_openai_model:
            payload["tts_openai_model"] = tts_openai_model
        if tts_openai_voice:
            payload["tts_openai_voice"] = tts_openai_voice
        if tts_openai_api_key_env is not None:
            payload["tts_openai_api_key_env"] = tts_openai_api_key_env
        if calibration_backend:
            payload["calibration_backend"] = calibration_backend
        if calibration_ffmpeg_path is not None:
            payload["calibration_ffmpeg_path"] = calibration_ffmpeg_path
        if calibration_enabled is not None:
            payload["calibration_enabled"] = calibration_enabled
        if calibration_min_tempo > 0:
            payload["calibration_min_tempo"] = calibration_min_tempo
        if calibration_max_tempo > 0:
            payload["calibration_max_tempo"] = calibration_max_tempo
        if calibration_loudness_normalize is not None:
            payload["calibration_loudness_normalize"] = calibration_loudness_normalize
        if calibration_target_lufs < 0:
            payload["calibration_target_lufs"] = calibration_target_lufs
        if calibration_output_format:
            payload["calibration_output_format"] = calibration_output_format
        if polish_img_radius >= 0:
            payload["polish_img_radius"] = polish_img_radius
        if polish_text_radius >= 0:
            payload["polish_text_radius"] = polish_text_radius
        if guide_on_missing_hot_model is not None:
            payload["guide_on_missing_hot_model"] = guide_on_missing_hot_model
        if allow_silent_os_tts_fallback is not None:
            payload["allow_silent_os_tts_fallback"] = allow_silent_os_tts_fallback
        return _app_call("app_configure_backend", payload)

    @mcp.tool(name="app_preflight_check", meta=APP_ONLY_META)
    def app_preflight_check(action: str = "tts_speak", lang_code: str = "en", card_id: str = "") -> mcp_types.CallToolResult:
        return _app_call("app_preflight_check", {"action": action, "lang_code": lang_code, "card_id": card_id})

    @mcp.tool(name="app_get_plugin_hub", meta=APP_ONLY_META)
    def app_get_plugin_hub(probe_translation: bool = True) -> mcp_types.CallToolResult:
        return _app_call("app_get_plugin_hub", {"probe_translation": probe_translation})

    @mcp.tool(
        name="get_plugin_hub",
        title="Inspect Pluggable Engines & Hot-Model Readiness",
        description="Inspect all 5 pluggable capability slots (TTS, translation, audio calibration, offline dictionary, PPT renderer), hot-model readiness, and user-dropped external plugins.",
    )
    def get_plugin_hub(probe_translation: bool = True) -> mcp_types.CallToolResult:
        try:
            res = svc.plugins.get_plugin_hub(probe_translation=probe_translation)
            ready_summary = ", ".join(f"{s['slot']}={s['active']}" for s in res.get("slots") or [])
            return _make_tool_result(f"Plugin hub status: {ready_summary}", res)
        except Exception as exc:
            return _make_tool_result(f"get_plugin_hub failed: {exc}", {"ok": False, "error": str(exc)}, is_error=True)

    @mcp.tool(name="app_list_unfamiliar", meta=APP_ONLY_META)
    def app_list_unfamiliar(deck_id: str = "", slide_index: int = 0, status: str = "", only_pending_explain: bool = False) -> mcp_types.CallToolResult:
        return _app_call(
            "app_list_unfamiliar",
            {"deck_id": deck_id, "slide_index": slide_index, "status": status, "only_pending_explain": only_pending_explain},
        )

    @mcp.tool(name="app_add_unfamiliar", meta=APP_ONLY_META)
    def app_add_unfamiliar(
        term: str,
        deck_id: str = "",
        slide_index: int = 0,
        slide_code: str = "",
        context_sentence: str = "",
        ipa: str = "",
        stress: str = "",
        pos: str = "",
        zh: str = "",
        explanation: str = "",
        usage_note: str = "",
        status: str = "learning",
        toggle_on_repeat: bool = False,
    ) -> mcp_types.CallToolResult:
        return _app_call(
            "app_add_unfamiliar",
            {
                "term": term,
                "deck_id": deck_id,
                "slide_index": slide_index,
                "slide_code": slide_code,
                "context_sentence": context_sentence,
                "ipa": ipa,
                "stress": stress,
                "pos": pos,
                "zh": zh,
                "explanation": explanation,
                "usage_note": usage_note,
                "status": status,
                "toggle_on_repeat": toggle_on_repeat,
            },
        )

    @mcp.tool(name="app_list_familiar", meta=APP_ONLY_META)
    def app_list_familiar(deck_id: str = "", slide_index: int = 0) -> mcp_types.CallToolResult:
        return _app_call("app_list_familiar", {"deck_id": deck_id, "slide_index": slide_index})

    @mcp.tool(name="app_toggle_familiar_sentence", meta=APP_ONLY_META)
    def app_toggle_familiar_sentence(
        text: str,
        deck_id: str = "",
        slide_index: int = 0,
        slide_code: str = "",
        lang_code: str = "en",
        familiar: bool | None = None,
    ) -> mcp_types.CallToolResult:
        return _app_call(
            "app_toggle_familiar_sentence",
            {"text": text, "deck_id": deck_id, "slide_index": slide_index, "slide_code": slide_code, "lang_code": lang_code, "familiar": familiar},
        )

    @mcp.tool(name="app_remove_familiar_sentence", meta=APP_ONLY_META)
    def app_remove_familiar_sentence(sentence_key: str) -> mcp_types.CallToolResult:
        return _app_call("app_remove_familiar_sentence", {"sentence_key": sentence_key})

    @mcp.tool(name="app_export_familiar", meta=APP_ONLY_META)
    def app_export_familiar(deck_id: str = "", slide_index: int = 0, fmt: str = "markdown") -> mcp_types.CallToolResult:
        return _app_call("app_export_familiar", {"deck_id": deck_id, "slide_index": slide_index, "fmt": fmt})

    @mcp.tool(name="app_remove_unfamiliar", meta=APP_ONLY_META)
    def app_remove_unfamiliar(term_key: str) -> mcp_types.CallToolResult:
        return _app_call("app_remove_unfamiliar", {"term_key": term_key})

    @mcp.tool(name="app_toggle_unfamiliar_status", meta=APP_ONLY_META)
    def app_toggle_unfamiliar_status(term_key: str, status: str = "understood") -> mcp_types.CallToolResult:
        return _app_call("app_toggle_unfamiliar_status", {"term_key": term_key, "status": status})

    @mcp.tool(name="app_export_unfamiliar", meta=APP_ONLY_META)
    def app_export_unfamiliar(deck_id: str = "", slide_index: int = 0, status: str = "", fmt: str = "markdown") -> mcp_types.CallToolResult:
        return _app_call("app_export_unfamiliar", {"deck_id": deck_id, "slide_index": slide_index, "status": status, "fmt": fmt})

    @mcp.tool(name="app_export_pdf", meta=APP_ONLY_META)
    def app_export_pdf(
        deck_id: str = "",
        mode: str = "bilingual_handout",
        primary_lang: str = "",
        companion_lang: str = "",
        output_path: str = "",
        target_wpm: float = 0.0,
        include_unfamiliar: bool = True,
        include_advanced_vocab: bool = True,
        highlight_math: bool = True,
        include_vocab_appendix: bool = False,
        slide_range: str = "",
        auto_translate_missing: bool = False,
        translate_mode: str = "draft_speech",
        return_base64: bool = True,
    ) -> mcp_types.CallToolResult:
        return _app_call(
            "app_export_pdf",
            {
                "deck_id": deck_id,
                "mode": mode,
                "primary_lang": primary_lang,
                "companion_lang": companion_lang,
                "output_path": output_path,
                "target_wpm": target_wpm,
                "include_unfamiliar": include_unfamiliar,
                "include_advanced_vocab": include_advanced_vocab,
                "highlight_math": highlight_math,
                "include_vocab_appendix": include_vocab_appendix,
                "slide_range": slide_range,
                "auto_translate_missing": auto_translate_missing,
                "translate_mode": translate_mode,
                "return_base64": return_base64,
            },
        )

    @mcp.tool(name="app_copy_to_clipboard", meta=APP_ONLY_META)
    def app_copy_to_clipboard(text: str = "", file_path: str = "") -> mcp_types.CallToolResult:
        return _app_call("app_copy_to_clipboard", {"text": text, "file_path": file_path})

    @mcp.tool(name="app_reveal_export_file", meta=APP_ONLY_META)
    def app_reveal_export_file(file_path: str) -> mcp_types.CallToolResult:
        return _app_call("app_reveal_export_file", {"file_path": file_path})

    return mcp


def main() -> None:
    parser = argparse.ArgumentParser(description="Prepare for Speech MCP App Server")
    parser.add_argument("--data-dir", default=None)
    args = parser.parse_args()
    mcp = create_mcp_server(data_dir=args.data_dir)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
