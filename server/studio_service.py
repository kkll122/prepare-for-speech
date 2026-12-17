# -*- coding: utf-8 -*-
"""Shared Studio Service Layer backing both MCP App (stdio) and Local HTTP Server (DSH/Web)."""
from __future__ import annotations

import base64
import ctypes
import io
import json
import shutil
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import __version__
from core.lexicon_engine import LexiconEngine
from core.pdf_exporter import export_printable_pdf, parse_slide_range, resolve_export_languages
from core.plugin_registry import PluginRegistry
from core.polish_context import build_polish_packet
from core.ppt_parser import check_pptx_source_update, parse_pptx_to_deck, sync_pptx_deck
from core.state_store import StateStore, now_iso, safe_slug, subprocess_no_window_kwargs
from core.trans_registry import TransRegistry
from core.tts_bridge import (
    QWEN3_TTS_LANGUAGES,
    QWEN3_TTS_SPEAKERS,
    VALID_PROVIDERS,
    TtsBridge,
    validate_api_key_env_name,
)


class StudioService:
    def __init__(self, data_dir: str | Path | None = None) -> None:
        self.store = StateStore(data_dir)
        self.trans = TransRegistry(self.store)
        self.lexicon = LexiconEngine(self.store)
        self.tts = TtsBridge(self.store)
        self.plugins = PluginRegistry(self.store, self.tts, self.trans, self.lexicon)
        self._exported_pdf_paths: set[str] = set()

    def _slide_summary(self, slide: dict[str, Any]) -> dict[str, Any]:
        return {
            "index": slide["index"],
            "code": slide["code"],
            "title": slide["title"],
            "assigned_slot": slide.get("assigned_slot", "en"),
            "has_image": bool(slide.get("image_path") and Path(slide["image_path"]).exists()),
            "has_en": bool((slide.get("scripts") or {}).get("en", "").strip()),
            "has_zh": bool((slide.get("scripts") or {}).get("zh", "").strip()),
            "source_updated": bool(slide.get("source_updated", False)),
            "script_sources": slide.get("script_sources") or {},
        }

    def get_bootstrap(self, deck_id: str = "", slide_index: int = 1) -> dict[str, Any]:
        cfg = self.store.get_config()
        decks = self.store.list_decks()
        deck = self.store.load_deck(deck_id or None)
        active_card = self.trans.get_card()
        all_cards = [
            {
                "id": c["id"],
                "display_name": c["display_name"],
                "version": c.get("version", "1.0.0"),
                "vendor": c.get("vendor", ""),
                "billing_tier": c.get("billing_tier", "local_free"),
                "provider_type": c.get("provider_type", "openai_compatible"),
                "language_count": len(c.get("languages") or []),
                "tts_supported_count": sum(1 for l in c.get("languages") or [] if l.get("tts_lang")),
                "origin": c.get("_origin", "builtin"),
                "endpoint": self.trans.get_effective_endpoint(c),
            }
            for c in self.trans.list_cards()
        ]

        cur_slide = None
        slide_list = []
        vocab = None
        if deck and deck.get("slides"):
            slides = deck["slides"]
            slide_list = [self._slide_summary(s) for s in slides]
            idx = max(1, min(len(slides), int(slide_index or 1)))
            cur_slide = slides[idx - 1]
            en_txt = (cur_slide.get("scripts") or {}).get("en") or cur_slide.get("raw_text") or ""
            vocab = self.lexicon.extract_vocabulary(en_txt, include_heuristic=True, hide_mastered=False, max_items=35)

        unfamiliar_all = self.lexicon.list_unfamiliar_words()
        familiar_sentences = self.lexicon.list_familiar_sentences()
        familiar_words = [x for x in unfamiliar_all if x.get("status") == "understood"]
        merged_languages = self.trans.get_merged_languages(active_card["id"])
        cur_deck_id = deck["deck_id"] if deck else ""
        cur_sidx = int(cur_slide["index"]) if cur_slide else 0
        unfamiliar_counts = {
            "total": len(unfamiliar_all),
            "learning": sum(1 for x in unfamiliar_all if x.get("status") != "understood"),
            "understood": len(familiar_words),
            "pending_explain": sum(1 for x in unfamiliar_all if x.get("gloss_status") == "pending_explain" or (not x.get("zh") and not x.get("explanation"))),
            "current_slide": sum(1 for x in unfamiliar_all if x.get("deck_id") == cur_deck_id and int(x.get("slide_index") or 0) == cur_sidx),
        }
        familiar_counts = {
            "words": len(familiar_words),
            "sentences": len(familiar_sentences),
            "total": len(familiar_words) + len(familiar_sentences),
        }

        return {
            "ok": True,
            "version": __version__,
            "state_rev": self.store.get_state_rev(cur_deck_id or None),
            "data_dir": str(self.store.data_dir),
            "config": {
                "advanced_mode": bool(cfg.get("advanced_mode", False)),
                "active_model_card_id": active_card["id"],
                "polish_defaults": cfg.get("polish_defaults", {"img_radius": 1, "text_radius": 5}),
                "prompt_settings": cfg.get("prompt_settings", {
                    "translation_system_prompt": "",
                    "speech_draft_system_prompt": "",
                    "polish_system_prompt": "",
                    "force_system_prompt": False,
                    "custom_prompt_templates": {},
                }),
                "server_defaults": cfg.get("server_defaults", {
                    "local_web_host": "127.0.0.1",
                    "local_web_port": 18560,
                }),
                "tts_defaults": dict(cfg.get("tts_defaults") or {}),
                "calibration_defaults": dict(cfg.get("calibration_defaults") or {}),
                "ui_preferences": dict(cfg.get("ui_preferences") or {}),
                "mastered_count": len(cfg.get("mastered_words") or []),
            },
            "decks": decks,
            "deck": None if not deck else {
                "deck_id": deck["deck_id"],
                "deck_name": deck["deck_name"],
                "source_path": deck.get("source_path", ""),
                "source_filename": deck.get("source_filename", ""),
                "slide_count": deck["slide_count"],
                "primary_slot": deck["primary_slot"],
                "source_lang": deck.get("source_lang") or deck["primary_slot"],
                "target_lang": deck.get("target_lang", "zh" if deck["primary_slot"] == "en" else "en"),
                "active_role": deck.get("active_role") or "source",
                "deck_lang_profile": deck.get("deck_lang_profile", {}),
                "render_status": deck.get("render_status", "not_available"),
                "render_detail": deck.get("render_detail", ""),
                "last_synced_at": deck.get("last_synced_at", ""),
                "slides_outline": slide_list,
            },
            "current_slide": cur_slide,
            "vocab": vocab,
            "unfamiliar_vocab": unfamiliar_all,
            "unfamiliar_counts": unfamiliar_counts,
            "familiar_sentences": familiar_sentences,
            "familiar_counts": familiar_counts,
            "merged_languages": merged_languages,
            "active_model_card": {
                "id": active_card["id"],
                "display_name": active_card["display_name"],
                "version": active_card.get("version", "1.0.0"),
                "billing_tier": active_card.get("billing_tier", "local_free"),
                "preset_pair": active_card.get("preset_pair", ["en", "zh"]),
                "languages": active_card.get("languages", []),
                "endpoint": self.trans.get_effective_endpoint(active_card),
            },
            "model_cards": all_cards,
            "lexicon_packs": self.lexicon.list_packs(),
            "offline_dict": self.lexicon.offline_dict.get_info(),
            "tts_status": self.tts.get_status(),
            "tts_speakers": QWEN3_TTS_SPEAKERS,
            "tts_supported_langs": QWEN3_TTS_LANGUAGES,
        }

    def get_slide_image_data_url(self, deck_id: str, slide_index: int) -> dict[str, Any]:
        deck = self.store.load_deck(deck_id)
        if not deck:
            return {"ok": False, "error": "deck_not_found"}
        slides = deck.get("slides") or []
        if not slides or slide_index < 1 or slide_index > len(slides):
            return {"ok": False, "error": "invalid_slide_index"}
        ip = slides[slide_index - 1].get("image_path")
        if not ip or not Path(ip).exists():
            return {"ok": True, "available": False, "render_status": deck.get("render_status", "not_available")}

        # Resize/compress cleanly to JPEG (< 160 KB) so MCP App single-call budget stays fast and well under 1 MiB
        with Image.open(ip) as im:
            rgb = im.convert("RGB")
            if rgb.width > 1120:
                new_h = max(1, int(round(rgb.height * (1120.0 / rgb.width))))
                rgb = rgb.resize((1120, new_h), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=84, optimize=True)
            raw = buf.getvalue()
        return {
            "ok": True,
            "available": True,
            "slide_index": slide_index,
            "image_path": str(ip),
            "size_bytes": len(raw),
            "data_url": "data:image/jpeg;base64," + base64.b64encode(raw).decode("ascii"),
        }

    def import_pptx(self, file_path: str, deck_name: str = "", render_images: bool = True, target_lang: str = "") -> dict[str, Any]:
        deck = parse_pptx_to_deck(
            pptx_path=file_path,
            store=self.store,
            deck_name=deck_name or None,
            render_images=render_images,
            target_lang=target_lang or None,
        )
        return {
            "ok": True,
            "deck_id": deck["deck_id"],
            "deck_name": deck["deck_name"],
            "slide_count": deck["slide_count"],
            "primary_slot": deck["primary_slot"],
            "target_lang": deck["target_lang"],
            "deck_lang_profile": deck["deck_lang_profile"],
            "render_status": deck["render_status"],
            "render_detail": deck["render_detail"],
            "first_slide_title": deck["slides"][0]["title"] if deck["slides"] else "",
        }

    def upload_pptx_base64(self, filename: str, data_base64: str, render_images: bool = True) -> dict[str, Any]:
        safe_name = safe_slug(Path(filename).stem, max_len=48) + ".pptx"
        raw = base64.b64decode(data_base64)
        if len(raw) > 80 * 1024 * 1024:
            raise ValueError("Uploaded PPTX exceeds 80 MB limit.")
        dst = self.store.uploads_dir / safe_name
        dst.write_bytes(raw)
        return self.import_pptx(str(dst), deck_name=Path(filename).stem, render_images=render_images)

    def check_pptx_update(self, deck_id: str = "") -> dict[str, Any]:
        deck = self.store.load_deck(deck_id or None)
        if not deck:
            return {"ok": True, "available": False, "changed": False, "reason": "no_deck"}
        res = check_pptx_source_update(deck, self.store)
        res["state_rev"] = self.store.get_state_rev(deck["deck_id"])
        return res

    def autosave_and_check_update(
        self,
        deck_id: str = "",
        slide_index: int = 1,
        scripts_map: dict[str, str] | None = None,
        source_lang: str = "",
        target_lang: str = "",
        reason: str = "timer_5min",
    ) -> dict[str, Any]:
        """Step 1: Flush dirty scripts + persist autosave snapshot (scripts & vocab). Step 2: Lightweight PPTX diff check."""
        deck = self.store.load_deck(deck_id or None)
        flushed_slide = False
        if deck and isinstance(scripts_map, dict) and deck.get("slides"):
            slides = deck["slides"]
            idx = max(1, min(len(slides), int(slide_index or 1)))
            s = slides[idx - 1]
            dirty = False
            for lcode, ltxt in scripts_map.items():
                lc = str(lcode or "").strip()
                if lc and ltxt is not None:
                    new_val = str(ltxt)
                    old_val = str((s.get("scripts") or {}).get(lc) or "")
                    if new_val != old_val:
                        s.setdefault("scripts", {})[lc] = new_val
                        s.setdefault("script_sources", {})[lc] = "manual_edit"
                        dirty = True
            if source_lang and source_lang.strip() and deck.get("source_lang") != source_lang.strip():
                deck["source_lang"] = source_lang.strip()
                deck["primary_slot"] = source_lang.strip()
                dirty = True
            if target_lang and target_lang.strip() and deck.get("target_lang") != target_lang.strip():
                deck["target_lang"] = target_lang.strip()
                dirty = True
            if dirty:
                self.store.save_deck(deck)
                flushed_slide = True

        did = deck["deck_id"] if deck else (deck_id or None)
        autosave = self.store.write_autosave_snapshot(did, reason=reason)
        autosave["flushed_slide"] = flushed_slide

        pptx_update = (
            check_pptx_source_update(deck, self.store)
            if deck
            else {"ok": True, "available": False, "changed": False, "reason": "no_deck"}
        )
        return {
            "ok": True,
            "autosave": autosave,
            "pptx_update": pptx_update,
            "state_rev": self.store.get_state_rev(did),
        }

    def sync_pptx_deck(self, deck_id: str = "", render_images: bool = True) -> dict[str, Any]:
        res = sync_pptx_deck(deck_id=deck_id, store=self.store, render_images=render_images)
        res["state_rev"] = self.store.get_state_rev(res["deck_id"])
        return res

    def update_slide_script(
        self,
        deck_id: str,
        slide_index: int,
        en_text: str | None = None,
        zh_text: str | None = None,
        extra_lang_code: str = "",
        extra_lang_text: str | None = None,
        scripts_map: dict[str, str] | None = None,
        source_lang: str = "",
        target_lang: str = "",
        assigned_slot: str = "",
        source_tag: str = "manual_edit",
    ) -> dict[str, Any]:
        deck = self.store.load_deck(deck_id or None)
        if not deck:
            raise FileNotFoundError(f"Deck not found: {deck_id}")
        slides = deck["slides"]
        idx = max(1, min(len(slides), int(slide_index)))
        s = slides[idx - 1]
        if en_text is not None:
            s["scripts"]["en"] = en_text
            s["script_sources"]["en"] = source_tag
        if zh_text is not None:
            s["scripts"]["zh"] = zh_text
            s["script_sources"]["zh"] = source_tag
        if extra_lang_code and extra_lang_text is not None:
            s["scripts"][extra_lang_code] = extra_lang_text
            s["script_sources"][extra_lang_code] = source_tag
        if isinstance(scripts_map, dict):
            for lcode, ltxt in scripts_map.items():
                lc = str(lcode or "").strip()
                if lc and ltxt is not None:
                    s["scripts"][lc] = str(ltxt)
                    s["script_sources"][lc] = source_tag
        if assigned_slot and assigned_slot.strip():
            s["assigned_slot"] = assigned_slot.strip()
        if source_lang and source_lang.strip():
            deck["source_lang"] = source_lang.strip()
            deck["primary_slot"] = source_lang.strip()
        if target_lang and target_lang.strip():
            deck["target_lang"] = target_lang.strip()
        self.store.save_deck(deck)
        en_for_vocab = s["scripts"].get("en") or s.get("raw_text") or ""
        vocab = self.lexicon.extract_vocabulary(en_for_vocab, include_heuristic=True, hide_mastered=False, max_items=35)
        return {
            "ok": True,
            "state_rev": self.store.get_state_rev(deck["deck_id"]),
            "deck_id": deck["deck_id"],
            "slide_index": idx,
            "code": s["code"],
            "assigned_slot": s.get("assigned_slot", deck.get("primary_slot", "en")),
            "scripts": s["scripts"],
            "script_sources": s["script_sources"],
            "vocab": vocab,
            "saved_at": now_iso(),
        }

    def get_deck_slides(
        self,
        deck_id: str = "",
        start_slide: int = 1,
        end_slide: int = 0,
        include_raw_text: bool = True,
        include_scripts: bool = True,
    ) -> dict[str, Any]:
        deck = self.store.load_deck(deck_id or None)
        if not deck:
            raise FileNotFoundError(f"Deck not found: {deck_id or '(active)'}")
        slides = deck.get("slides") or []
        total = len(slides)
        s1 = max(1, int(start_slide or 1))
        s2 = total if not end_slide or int(end_slide) <= 0 else min(total, int(end_slide))
        out = []
        for s in slides[s1 - 1 : s2]:
            rec: dict[str, Any] = {
                "index": s["index"],
                "code": s["code"],
                "title": s["title"],
                "assigned_slot": s.get("assigned_slot", deck.get("primary_slot", "en")),
                "script_sources": s.get("script_sources") or {},
            }
            if include_raw_text:
                rec["raw_text"] = s.get("raw_text") or ""
                rec["notes"] = s.get("notes") or ""
            if include_scripts:
                rec["scripts"] = s.get("scripts") or {}
            out.append(rec)
        return {
            "ok": True,
            "deck_id": deck["deck_id"],
            "deck_name": deck["deck_name"],
            "slide_count": total,
            "primary_slot": deck.get("primary_slot", "en"),
            "target_lang": deck.get("target_lang", "zh"),
            "range": [s1, s2],
            "slides": out,
        }

    def batch_update_slides(
        self,
        deck_id: str,
        updates: list[dict[str, Any]],
        target_lang: str = "",
        source_tag: str = "agent_implanted",
    ) -> dict[str, Any]:
        """Batch-implant translations / scripts / language slots across multiple slides in one transaction."""
        deck = self.store.load_deck(deck_id or None)
        if not deck:
            raise FileNotFoundError(f"Deck not found: {deck_id}")
        if not isinstance(updates, list) or not updates:
            raise ValueError("updates must be a non-empty list.")
        slides = deck["slides"]
        updated_codes: list[str] = []
        last_idx = 1
        for item in updates:
            if not isinstance(item, dict) or not item.get("slide_index"):
                continue
            idx = max(1, min(len(slides), int(item["slide_index"])))
            last_idx = idx
            s = slides[idx - 1]
            tag = str(item.get("source_tag") or source_tag)
            if item.get("en_text") is not None:
                s["scripts"]["en"] = str(item["en_text"])
                s["script_sources"]["en"] = tag
            if item.get("zh_text") is not None:
                s["scripts"]["zh"] = str(item["zh_text"])
                s["script_sources"]["zh"] = tag
            extra_code = str(item.get("extra_lang_code") or "").strip()
            if extra_code and item.get("extra_lang_text") is not None:
                s["scripts"][extra_code] = str(item["extra_lang_text"])
                s["script_sources"][extra_code] = tag
            slot = str(item.get("assigned_slot") or "").strip().lower()
            if slot in ("en", "zh"):
                s["assigned_slot"] = slot
            updated_codes.append(s["code"])
        if target_lang:
            deck["target_lang"] = target_lang
        self.store.save_deck(deck)
        return {
            "ok": True,
            "state_rev": self.store.get_state_rev(deck["deck_id"]),
            "deck_id": deck["deck_id"],
            "slide_index": last_idx,
            "updated_count": len(updated_codes),
            "updated_codes": updated_codes,
            "target_lang": deck.get("target_lang", ""),
            "saved_at": now_iso(),
        }

    def configure_studio_backend(
        self,
        *,
        advanced_mode: bool | None = None,
        local_web_host: str | None = None,
        local_web_port: int | None = None,
        active_deck_id: str | None = None,
        slide_index: int | None = None,
        primary_slot: str | None = None,
        source_lang: str | None = None,
        target_lang: str | None = None,
        active_role: str | None = None,
        active_model_card_id: str | None = None,
        base_url: str | None = None,
        model_id: str | None = None,
        api_key_env: str | None = None,
        rate_limit_rps: float | None = None,
        timeout_sec: float | None = None,
        translation_system_prompt: str | None = None,
        speech_draft_system_prompt: str | None = None,
        polish_system_prompt: str | None = None,
        force_system_prompt: bool | None = None,
        custom_prompt_templates: dict[str, str] | None = None,
        tts_provider: str | None = None,
        tts_fallback_order: list[str] | None = None,
        tts_service_host: str | None = None,
        tts_service_port: int | None = None,
        tts_service_url: str | None = None,
        tts_python_exe: str | None = None,
        tts_server_script: str | None = None,
        tts_qwen3_model_path: str | None = None,
        tts_qwen3_device: str | None = None,
        tts_auto_spawn: bool | None = None,
        tts_speaker: str | None = None,
        tts_target_wpm: float | None = None,
        tts_default_lang: str | None = None,
        tts_edge_voices: dict[str, str] | None = None,
        tts_edge_voice_en: str | None = None,
        tts_edge_voice_zh: str | None = None,
        tts_kokoro_model_path: str | None = None,
        tts_kokoro_voices_path: str | None = None,
        tts_kokoro_voice: str | None = None,
        tts_openai_base_url: str | None = None,
        tts_openai_model: str | None = None,
        tts_openai_voice: str | None = None,
        tts_openai_api_key_env: str | None = None,
        calibration_backend: str | None = None,
        calibration_ffmpeg_path: str | None = None,
        calibration_enabled: bool | None = None,
        calibration_min_tempo: float | None = None,
        calibration_max_tempo: float | None = None,
        calibration_loudness_normalize: bool | None = None,
        calibration_target_lufs: float | None = None,
        calibration_output_format: str | None = None,
        polish_img_radius: int | None = None,
        polish_text_radius: int | None = None,
        enabled_lexicon_packs: list[str] | None = None,
        guide_on_missing_hot_model: bool | None = None,
        allow_silent_os_tts_fallback: bool | None = None,
    ) -> dict[str, Any]:
        """Master backend configurator: exposes EVERY studio & Advanced DIY option to both main Agent and UI."""
        applied: list[str] = []
        cfg = self.store.get_config()

        # 0. Advanced DIY mode toggle & local web server port/host
        if advanced_mode is not None:
            cfg["advanced_mode"] = bool(advanced_mode)
            applied.append(f"advanced_mode={bool(advanced_mode)}")
        srv_d = dict(cfg.get("server_defaults") or {"local_web_host": "127.0.0.1", "local_web_port": 18560})
        if local_web_host is not None and local_web_host.strip():
            srv_d["local_web_host"] = local_web_host.strip()
            applied.append(f"local_web_host={srv_d['local_web_host']}")
        if local_web_port is not None:
            p_int = int(local_web_port)
            if not (1024 <= p_int <= 65535):
                raise ValueError("local_web_port must be between 1024 and 65535.")
            srv_d["local_web_port"] = p_int
            applied.append(f"local_web_port={p_int}")
        cfg["server_defaults"] = srv_d

        # 1. Model card & endpoint overrides
        target_card_id = active_model_card_id or cfg.get("active_model_card_id") or "hy-mt1.5"
        if active_model_card_id:
            card = self.trans.get_card(active_model_card_id)
            if card["id"] != active_model_card_id:
                raise KeyError(f"Model card '{active_model_card_id}' not found.")
            cfg["active_model_card_id"] = card["id"]
            self.store.save_config(cfg)
            applied.append(f"active_model_card_id={card['id']}")
        if any(x is not None for x in (base_url, model_id, api_key_env, rate_limit_rps, timeout_sec)):
            self.trans.configure_provider(
                card_id=target_card_id,
                base_url=base_url,
                model_id=model_id,
                api_key_env=api_key_env,
                rate_limit_rps=rate_limit_rps if (rate_limit_rps is not None and rate_limit_rps > 0) else None,
                timeout_sec=timeout_sec if (timeout_sec is not None and timeout_sec > 0) else None,
                activate=True,
            )
            cfg = self.store.get_config()
            applied.append(f"provider_endpoint({target_card_id})")

        # 2. System prompts & prompt templates
        ps = dict(cfg.get("prompt_settings") or {})
        if translation_system_prompt is not None:
            ps["translation_system_prompt"] = translation_system_prompt.strip()
            applied.append("translation_system_prompt")
        if speech_draft_system_prompt is not None:
            ps["speech_draft_system_prompt"] = speech_draft_system_prompt.strip()
            applied.append("speech_draft_system_prompt")
        if polish_system_prompt is not None:
            ps["polish_system_prompt"] = polish_system_prompt.strip()
            applied.append("polish_system_prompt")
        if force_system_prompt is not None:
            ps["force_system_prompt"] = bool(force_system_prompt)
            applied.append(f"force_system_prompt={bool(force_system_prompt)}")
        if custom_prompt_templates is not None:
            cur_tpls = dict(ps.get("custom_prompt_templates") or {})
            for k, v in custom_prompt_templates.items():
                if v is None or str(v).strip() == "":
                    cur_tpls.pop(k, None)
                else:
                    cur_tpls[str(k)] = str(v)
            ps["custom_prompt_templates"] = cur_tpls
            applied.append("custom_prompt_templates")
        cfg["prompt_settings"] = ps

        # 3. TTS defaults & multi-backend DIY configuration
        tts_d = dict(cfg.get("tts_defaults") or {})
        if tts_provider is not None and tts_provider.strip():
            pv = tts_provider.strip().lower()
            if pv not in VALID_PROVIDERS:
                raise ValueError(f"Unsupported tts_provider '{pv}'. Valid: {', '.join(VALID_PROVIDERS)}")
            tts_d["provider"] = pv
            applied.append(f"tts_provider={pv}")
        if tts_fallback_order is not None:
            cleaned_order = [
                str(x).strip().lower()
                for x in tts_fallback_order
                if str(x).strip().lower() in VALID_PROVIDERS and str(x).strip().lower() != "auto"
            ]
            if cleaned_order:
                tts_d["fallback_order"] = list(dict.fromkeys(cleaned_order))
                applied.append(f"tts_fallback_order={','.join(tts_d['fallback_order'])}")
        host_or_port_changed = False
        if tts_service_host is not None and tts_service_host.strip():
            tts_d["service_host"] = tts_service_host.strip()
            host_or_port_changed = True
            applied.append(f"tts_service_host={tts_d['service_host']}")
        if tts_service_port is not None:
            tp = int(tts_service_port)
            if not (1024 <= tp <= 65535):
                raise ValueError("tts_service_port must be between 1024 and 65535.")
            tts_d["service_port"] = tp
            host_or_port_changed = True
            applied.append(f"tts_service_port={tp}")
        if tts_service_url is not None and tts_service_url.strip():
            clean_tts_url = tts_service_url.strip().rstrip("/")
            if not clean_tts_url.lower().startswith(("http://", "https://")):
                raise ValueError("tts_service_url must use http:// or https:// scheme.")
            tts_d["service_url"] = clean_tts_url
            try:
                from urllib.parse import urlparse

                u = urlparse(tts_d["service_url"])
                if u.hostname:
                    tts_d["service_host"] = u.hostname
                if u.port:
                    tts_d["service_port"] = int(u.port)
            except Exception:
                pass
            applied.append(f"tts_service_url={tts_d['service_url']}")
        elif host_or_port_changed:
            tts_d["service_url"] = f"http://{tts_d.get('service_host', '127.0.0.1')}:{int(tts_d.get('service_port', 5055))}"
            applied.append(f"tts_service_url={tts_d['service_url']}")

        if tts_python_exe is not None:
            tts_d["tts_python_exe"] = tts_python_exe.strip()
            applied.append("tts_python_exe")
        if tts_server_script is not None:
            tts_d["tts_server_script"] = tts_server_script.strip()
            applied.append("tts_server_script")
        if tts_qwen3_model_path is not None:
            tts_d["qwen3_model_path"] = tts_qwen3_model_path.strip()
            applied.append("tts_qwen3_model_path")
        if tts_qwen3_device is not None and tts_qwen3_device.strip():
            tts_d["qwen3_device"] = tts_qwen3_device.strip()
            applied.append(f"tts_qwen3_device={tts_d['qwen3_device']}")
        if tts_auto_spawn is not None:
            tts_d["auto_spawn"] = bool(tts_auto_spawn)
            applied.append(f"tts_auto_spawn={bool(tts_auto_spawn)}")
        if tts_speaker is not None and tts_speaker.strip():
            tts_d["speaker"] = tts_speaker.strip()
            applied.append(f"tts_speaker={tts_d['speaker']}")
        if tts_target_wpm is not None and tts_target_wpm >= 0:
            tts_d["target_wpm"] = float(tts_target_wpm)
            applied.append(f"tts_target_wpm={tts_d['target_wpm']}")
        if tts_default_lang is not None and tts_default_lang.strip():
            tts_d["default_lang"] = tts_default_lang.strip()
            applied.append(f"tts_default_lang={tts_d['default_lang']}")

        ev = dict(tts_d.get("edge_voices") or {})
        if isinstance(tts_edge_voices, dict):
            for k, v in tts_edge_voices.items():
                if str(k).strip() and str(v).strip():
                    ev[str(k).strip()] = str(v).strip()
            applied.append("tts_edge_voices")
        if tts_edge_voice_en is not None and tts_edge_voice_en.strip():
            ev["en"] = tts_edge_voice_en.strip()
            applied.append(f"tts_edge_voice_en={ev['en']}")
        if tts_edge_voice_zh is not None and tts_edge_voice_zh.strip():
            ev["zh"] = tts_edge_voice_zh.strip()
            applied.append(f"tts_edge_voice_zh={ev['zh']}")
        tts_d["edge_voices"] = ev

        if tts_kokoro_model_path is not None:
            tts_d["kokoro_model_path"] = tts_kokoro_model_path.strip()
            applied.append("tts_kokoro_model_path")
        if tts_kokoro_voices_path is not None:
            tts_d["kokoro_voices_path"] = tts_kokoro_voices_path.strip()
            applied.append("tts_kokoro_voices_path")
        if tts_kokoro_voice is not None and tts_kokoro_voice.strip():
            tts_d["kokoro_voice"] = tts_kokoro_voice.strip()
            applied.append(f"tts_kokoro_voice={tts_d['kokoro_voice']}")

        if tts_openai_base_url is not None:
            clean_oai_url = tts_openai_base_url.strip().rstrip("/")
            if clean_oai_url and not clean_oai_url.lower().startswith(("http://", "https://")):
                raise ValueError("tts_openai_base_url must use http:// or https:// scheme.")
            tts_d["openai_base_url"] = clean_oai_url
            applied.append("tts_openai_base_url")
        if tts_openai_model is not None and tts_openai_model.strip():
            tts_d["openai_model"] = tts_openai_model.strip()
            applied.append(f"tts_openai_model={tts_d['openai_model']}")
        if tts_openai_voice is not None and tts_openai_voice.strip():
            tts_d["openai_voice"] = tts_openai_voice.strip()
            applied.append(f"tts_openai_voice={tts_d['openai_voice']}")
        if tts_openai_api_key_env is not None:
            tts_d["openai_api_key_env"] = validate_api_key_env_name(tts_openai_api_key_env)
            applied.append(f"tts_openai_api_key_env={tts_d['openai_api_key_env'] or '(none)'}")
        cfg["tts_defaults"] = tts_d

        # 3b. Calibration component DIY configuration
        cal_d = dict(cfg.get("calibration_defaults") or {})
        if calibration_backend is not None and calibration_backend.strip():
            cb = calibration_backend.strip().lower()
            if cb not in ("auto", "ffmpeg_rubberband", "ffmpeg_atempo", "none"):
                raise ValueError(f"Unsupported calibration_backend '{cb}'.")
            cal_d["backend"] = cb
            applied.append(f"calibration_backend={cb}")
        if calibration_ffmpeg_path is not None:
            cal_d["ffmpeg_path"] = calibration_ffmpeg_path.strip()
            applied.append("calibration_ffmpeg_path")
        if calibration_enabled is not None:
            cal_d["enabled"] = bool(calibration_enabled)
            applied.append(f"calibration_enabled={bool(calibration_enabled)}")
        if calibration_min_tempo is not None:
            cal_d["min_tempo"] = max(0.5, min(1.0, float(calibration_min_tempo)))
            applied.append(f"calibration_min_tempo={cal_d['min_tempo']}")
        if calibration_max_tempo is not None:
            cal_d["max_tempo"] = max(1.0, min(2.0, float(calibration_max_tempo)))
            applied.append(f"calibration_max_tempo={cal_d['max_tempo']}")
        if calibration_loudness_normalize is not None:
            cal_d["loudness_normalize"] = bool(calibration_loudness_normalize)
            applied.append(f"calibration_loudness_normalize={bool(calibration_loudness_normalize)}")
        if calibration_target_lufs is not None:
            cal_d["target_lufs"] = max(-30.0, min(-10.0, float(calibration_target_lufs)))
            applied.append(f"calibration_target_lufs={cal_d['target_lufs']}")
        if calibration_output_format is not None and calibration_output_format.strip():
            ofmt = calibration_output_format.strip().lower()
            if ofmt not in ("mp3_64k", "mp3_128k", "wav"):
                raise ValueError(f"Unsupported calibration_output_format '{ofmt}'.")
            cal_d["output_format"] = ofmt
            applied.append(f"calibration_output_format={ofmt}")
        cfg["calibration_defaults"] = cal_d

        # 4. Polish window defaults
        pd = dict(cfg.get("polish_defaults") or {"img_radius": 1, "text_radius": 5})
        if polish_img_radius is not None:
            pd["img_radius"] = max(0, min(5, int(polish_img_radius)))
            applied.append(f"polish_img_radius={pd['img_radius']}")
        if polish_text_radius is not None:
            pd["text_radius"] = max(0, min(15, int(polish_text_radius)))
            applied.append(f"polish_text_radius={pd['text_radius']}")
        cfg["polish_defaults"] = pd

        # 4b. Guided UX & plugin prompt preferences
        ui_p = dict(cfg.get("ui_preferences") or {"guide_on_missing_hot_model": True, "allow_silent_os_tts_fallback": False})
        if guide_on_missing_hot_model is not None:
            ui_p["guide_on_missing_hot_model"] = bool(guide_on_missing_hot_model)
            applied.append(f"guide_on_missing_hot_model={bool(guide_on_missing_hot_model)}")
        if allow_silent_os_tts_fallback is not None:
            ui_p["allow_silent_os_tts_fallback"] = bool(allow_silent_os_tts_fallback)
            applied.append(f"allow_silent_os_tts_fallback={bool(allow_silent_os_tts_fallback)}")
        cfg["ui_preferences"] = ui_p

        # 5. Active deck selection
        if active_deck_id:
            if not self.store.load_deck(active_deck_id):
                raise FileNotFoundError(f"Deck not found: {active_deck_id}")
            cfg["active_deck_id"] = active_deck_id
            applied.append(f"active_deck_id={active_deck_id}")

        self.store.save_config(cfg)

        # 6. Lexicon packs
        if enabled_lexicon_packs is not None:
            self.lexicon.set_enabled_packs(list(enabled_lexicon_packs))
            applied.append(f"enabled_lexicon_packs({len(enabled_lexicon_packs)})")

        # 7. Deck language slot (source_lang / primary_slot), target_lang, and binary active_role (source | target)
        deck = self.store.load_deck(active_deck_id or None)
        eff_src = (source_lang or primary_slot or "").strip()
        if deck and (eff_src or target_lang or active_role):
            merged_codes = {l["code"].lower(): l["code"] for l in self.trans.get_merged_languages()}
            if eff_src:
                slang = merged_codes.get(eff_src.lower(), eff_src)
                if merged_codes and eff_src.lower() not in merged_codes:
                    raise ValueError(f"source_lang '{eff_src}' not found in registered model cards.")
                deck["source_lang"] = slang
                deck["primary_slot"] = slang
                if slide_index and 1 <= int(slide_index) <= len(deck.get("slides") or []):
                    deck["slides"][int(slide_index) - 1]["assigned_slot"] = slang
                    applied.append(f"slide[{slide_index}].assigned_slot={slang}")
                else:
                    for s in deck.get("slides") or []:
                        s["assigned_slot"] = slang
                    applied.append(f"deck.source_lang={slang}")
            if target_lang:
                t_raw = target_lang.strip()
                tlang = merged_codes.get(t_raw.lower(), t_raw)
                if merged_codes and t_raw.lower() not in merged_codes:
                    raise ValueError(f"target_lang '{t_raw}' not found in registered model cards.")
                deck["target_lang"] = tlang
                applied.append(f"deck.target_lang={tlang}")
            if active_role:
                role = active_role.strip().lower()
                if role not in ("source", "target"):
                    raise ValueError("active_role must be 'source' or 'target'.")
                deck["active_role"] = role
                applied.append(f"deck.active_role={role}")
            self.store.save_deck(deck)

        fresh_cfg = self.store.get_config()
        active_card = self.trans.get_card()
        return {
            "ok": True,
            "state_rev": self.store.get_state_rev(deck["deck_id"] if deck else None),
            "deck_id": deck["deck_id"] if deck else "",
            "slide_index": int(slide_index or 1),
            "applied": applied,
            "active_model_card_id": active_card["id"],
            "effective_endpoint": self.trans.get_effective_endpoint(active_card),
            "advanced_mode": bool(fresh_cfg.get("advanced_mode", False)),
            "server_defaults": fresh_cfg.get("server_defaults"),
            "prompt_settings": fresh_cfg.get("prompt_settings"),
            "tts_defaults": fresh_cfg.get("tts_defaults"),
            "calibration_defaults": fresh_cfg.get("calibration_defaults"),
            "polish_defaults": fresh_cfg.get("polish_defaults"),
            "deck_primary_slot": deck.get("primary_slot") if deck else None,
            "deck_source_lang": (deck.get("source_lang") or deck.get("primary_slot")) if deck else None,
            "deck_target_lang": deck.get("target_lang") if deck else None,
            "deck_active_role": (deck.get("active_role") or "source") if deck else None,
            "enabled_lexicon_packs": fresh_cfg.get("enabled_lexicon_packs"),
        }

    def translate_or_draft_slide(
        self,
        deck_id: str,
        slide_index: int,
        source_lang: str = "",
        target_lang: str = "",
        mode: str = "translate",
        card_id: str = "",
    ) -> dict[str, Any]:
        deck = self.store.load_deck(deck_id or None)
        if not deck:
            raise FileNotFoundError(f"Deck not found: {deck_id}")
        slides = deck["slides"]
        idx = max(1, min(len(slides), int(slide_index)))
        s = slides[idx - 1]
        src_lang = source_lang or s.get("assigned_slot") or deck.get("primary_slot", "en")
        tgt_lang = target_lang or deck.get("target_lang") or ("zh" if src_lang == "en" else "en")
        src_text = (s["scripts"].get(src_lang) or s.get("raw_text") or "").strip()
        if not src_text:
            raise ValueError(f"Slide {s['code']} has no source text in '{src_lang}'.")

        # Pull domain terminology hits on this slide for HY-MT1.5 terminology intervention!
        vocab = self.lexicon.extract_vocabulary(s["scripts"].get("en") or s.get("raw_text") or "", include_heuristic=False, max_items=12)
        glossary: list[tuple[str, str]] = []
        for dt in vocab.get("domain_terms") or []:
            if dt.get("zh") and dt.get("gloss_status") == "verified_pack":
                if src_lang == "en" and tgt_lang.startswith("zh"):
                    glossary.append((dt["term"], dt["zh"]))
                elif src_lang.startswith("zh") and tgt_lang == "en":
                    glossary.append((dt["zh"], dt["term"]))

        res = self.trans.translate_or_draft(
            source_text=src_text,
            source_lang=src_lang,
            target_lang=tgt_lang,
            mode=mode,
            card_id=card_id or None,
            glossary=glossary[:8] if glossary else None,
        )
        s["scripts"][tgt_lang] = res["text"]
        s["script_sources"][tgt_lang] = f"trans:{res['card_id']}:{res['model_used']}"
        deck["target_lang"] = tgt_lang
        self.store.save_deck(deck)
        return {
            **res,
            "deck_id": deck["deck_id"],
            "slide_index": idx,
            "code": s["code"],
            "scripts": s["scripts"],
            "script_sources": s["script_sources"],
            "glossary_injected": len(glossary[:8]),
        }

    def build_polish_context(
        self,
        deck_id: str,
        slide_index: int,
        img_radius: int = 1,
        text_radius: int = 5,
        target_wpm: float = 125.0,
        extra_instructions: str = "",
    ) -> dict[str, Any]:
        deck = self.store.load_deck(deck_id or None)
        if not deck:
            raise FileNotFoundError(f"Deck not found: {deck_id}")
        return build_polish_packet(
            deck=deck,
            slide_index=slide_index,
            store=self.store,
            img_radius=img_radius,
            text_radius=text_radius,
            target_wpm=target_wpm,
            extra_instructions=extra_instructions,
        )

    def extract_slide_vocab(
        self,
        deck_id: str,
        slide_index: int = 0,
        enabled_packs: list[str] | None = None,
        include_heuristic: bool = True,
        hide_mastered: bool = False,
        max_items: int = 40,
    ) -> dict[str, Any]:
        deck = self.store.load_deck(deck_id or None)
        if not deck:
            raise FileNotFoundError(f"Deck not found: {deck_id}")
        if slide_index and 1 <= slide_index <= len(deck["slides"]):
            s = deck["slides"][slide_index - 1]
            txt = (s["scripts"].get("en") or s.get("raw_text") or "").strip()
        else:
            txt = "\n".join((s["scripts"].get("en") or s.get("raw_text") or "") for s in deck["slides"])
        res = self.lexicon.extract_vocabulary(
            txt,
            enabled_pack_ids=enabled_packs,
            include_heuristic=include_heuristic,
            hide_mastered=hide_mastered,
            max_items=max_items,
        )
        return {"ok": True, "deck_id": deck["deck_id"], "slide_index": slide_index, **res}

    def export_printable_pdf(
        self,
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
        return_base64: bool = False,
    ) -> dict[str, Any]:
        deck = self.store.load_deck(deck_id or None)
        if not deck:
            raise FileNotFoundError(f"Deck not found: {deck_id or '(active)'}")
        active_card = self.trans.get_card()
        norm_mode = "single_lang" if mode in ("single_lang", "pure_en", "pure_script") else mode
        p_code, c_code = resolve_export_languages(deck, mode=mode, primary_lang=primary_lang, companion_lang=companion_lang)

        auto_translated_count = 0
        auto_translate_errors: list[dict[str, Any]] = []
        if auto_translate_missing:
            slides_all = deck.get("slides") or []
            sel_idxs = parse_slide_range(slide_range, len(slides_all))
            needed_langs = [p_code] if norm_mode == "single_lang" else list(dict.fromkeys([p_code, c_code]))
            for idx in sel_idxs:
                s = slides_all[idx - 1]
                scripts = s.get("scripts") or {}
                slot = str(s.get("assigned_slot") or deck.get("primary_slot") or "en")
                for lang in needed_langs:
                    has_txt = bool(str(scripts.get(lang) or "").strip()) or (
                        lang.lower() == slot.lower() and bool(str(s.get("raw_text") or "").strip())
                    )
                    if has_txt:
                        continue
                    try:
                        self.translate_or_draft_slide(
                            deck_id=deck["deck_id"],
                            slide_index=idx,
                            target_lang=lang,
                            mode=translate_mode or "draft_speech",
                        )
                        auto_translated_count += 1
                    except Exception as exc:
                        auto_translate_errors.append({"slide_index": idx, "code": s["code"], "lang": lang, "error": str(exc)})
                        # Stop retrying subsequent slides if the translation endpoint itself is offline
                        if "offline" in str(exc).lower() or "unreachable" in str(exc).lower() or "connect" in str(exc).lower():
                            break
                if auto_translate_errors and (
                    "offline" in auto_translate_errors[-1]["error"].lower()
                    or "unreachable" in auto_translate_errors[-1]["error"].lower()
                    or "connect" in auto_translate_errors[-1]["error"].lower()
                ):
                    break
            deck = self.store.load_deck(deck["deck_id"]) or deck

        cfg_wpm = float((self.store.get_config().get("tts_defaults") or {}).get("target_wpm") or 125.0)
        res = export_printable_pdf(
            deck=deck,
            store=self.store,
            lexicon=self.lexicon,
            active_card=active_card,
            mode=mode,
            primary_lang=p_code,
            companion_lang=c_code,
            output_path=output_path,
            target_wpm=target_wpm if target_wpm > 0 else cfg_wpm,
            include_unfamiliar=include_unfamiliar,
            include_advanced_vocab=include_advanced_vocab,
            highlight_math=highlight_math,
            include_vocab_appendix=include_vocab_appendix,
            slide_range=slide_range,
            return_base64=return_base64,
        )
        if res.get("ok") and res.get("pdf_path"):
            try:
                self._exported_pdf_paths.add(str(Path(res["pdf_path"]).resolve()))
            except OSError:
                pass
        res["auto_translated_count"] = auto_translated_count
        res["auto_translate_errors"] = auto_translate_errors
        return res

    def _resolve_allowed_export_pdf(self, file_path: str) -> Path:
        raw = str(file_path or "").strip()
        if not raw:
            raise ValueError("file_path is required.")
        p = Path(raw).expanduser().resolve()
        if p.suffix.lower() != ".pdf" or not p.is_file():
            raise FileNotFoundError(f"Exported PDF not found: {raw}")
        exports_root = self.store.exports_dir.resolve()
        allowed = str(p) in self._exported_pdf_paths
        if not allowed:
            try:
                p.relative_to(exports_root)
                allowed = True
            except ValueError:
                allowed = False
        if not allowed:
            raise PermissionError("Only PDFs inside the plugin exports directory or exported in this session are allowed.")
        return p

    @staticmethod
    def _win32_set_clipboard(fmt: int, payload: bytes) -> None:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
        kernel32.GlobalAlloc.restype = ctypes.c_void_p
        kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalUnlock.restype = ctypes.c_int
        kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
        kernel32.GlobalFree.restype = ctypes.c_void_p
        user32.OpenClipboard.argtypes = [ctypes.c_void_p]
        user32.OpenClipboard.restype = ctypes.c_int
        user32.EmptyClipboard.argtypes = []
        user32.EmptyClipboard.restype = ctypes.c_int
        user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
        user32.SetClipboardData.restype = ctypes.c_void_p
        user32.CloseClipboard.argtypes = []
        user32.CloseClipboard.restype = ctypes.c_int

        opened = False
        for _ in range(8):
            if user32.OpenClipboard(None):
                opened = True
                break
            time.sleep(0.025)
        if not opened:
            raise OSError("Windows clipboard is temporarily locked by another application.")
        hmem = None
        try:
            user32.EmptyClipboard()
            hmem = kernel32.GlobalAlloc(0x0042, len(payload))  # GMEM_MOVEABLE | GMEM_ZEROINIT
            if not hmem:
                raise MemoryError("GlobalAlloc failed for clipboard payload.")
            ptr = kernel32.GlobalLock(hmem)
            if not ptr:
                raise MemoryError("GlobalLock failed for clipboard payload.")
            try:
                ctypes.memmove(ptr, payload, len(payload))
            finally:
                kernel32.GlobalUnlock(hmem)
            if not user32.SetClipboardData(fmt, hmem):
                raise OSError("SetClipboardData failed.")
            hmem = None  # Ownership transferred to Windows clipboard
        finally:
            if hmem:
                kernel32.GlobalFree(hmem)
            user32.CloseClipboard()

    def copy_to_clipboard(self, text: str = "", file_path: str = "") -> dict[str, Any]:
        """Native OS clipboard helper used as fallback when sandboxed MCP App iframes block navigator.clipboard."""
        if str(file_path or "").strip():
            p = self._resolve_allowed_export_pdf(file_path)
            if sys.platform == "win32":
                # DROPFILES header (20 bytes, fWide=1) + double-NUL-terminated UTF-16LE path
                header = struct.pack("<IiiII", 20, 0, 0, 0, 1)
                data = header + (str(p) + "\0\0").encode("utf-16-le")
                self._win32_set_clipboard(15, data)  # CF_HDROP
                return {"ok": True, "kind": "file", "backend": "win32_cf_hdrop", "file_path": str(p)}
            if sys.platform == "darwin":
                escaped = str(p).replace("\\", "\\\\").replace('"', '\\"')
                subprocess.run(
                    ["osascript", "-e", f'set the clipboard to POSIX file "{escaped}"'],
                    check=True,
                    capture_output=True,
                    timeout=5,
                )
                return {"ok": True, "kind": "file", "backend": "macos_osascript", "file_path": str(p)}
            uri_payload = (p.as_uri() + "\r\n").encode("utf-8")
            if shutil.which("wl-copy"):
                subprocess.run(["wl-copy", "--type", "text/uri-list"], input=uri_payload, check=True, capture_output=True, timeout=5)
                return {"ok": True, "kind": "file", "backend": "linux_wl_copy", "file_path": str(p)}
            if shutil.which("xclip"):
                subprocess.run(["xclip", "-selection", "clipboard", "-t", "text/uri-list"], input=uri_payload, check=True, capture_output=True, timeout=5)
                return {"ok": True, "kind": "file", "backend": "linux_xclip", "file_path": str(p)}
            return {"ok": False, "error": "clipboard_file_unavailable", "detail": "No supported file clipboard backend found."}

        txt = str(text or "")
        if not txt:
            return {"ok": False, "error": "empty_text"}
        if len(txt) > 200_000:
            raise ValueError("Clipboard text exceeds 200 KB safety limit.")
        if sys.platform == "win32":
            self._win32_set_clipboard(13, (txt + "\0").encode("utf-16-le"))  # CF_UNICODETEXT
            return {"ok": True, "kind": "text", "backend": "win32_cf_unicodetext", "length": len(txt)}
        if sys.platform == "darwin":
            subprocess.run(["pbcopy"], input=txt.encode("utf-8"), check=True, capture_output=True, timeout=5)
            return {"ok": True, "kind": "text", "backend": "macos_pbcopy", "length": len(txt)}
        for cmd_name, argv in (
            ("linux_wl_copy", ["wl-copy"]),
            ("linux_xclip", ["xclip", "-selection", "clipboard"]),
            ("linux_xsel", ["xsel", "--clipboard", "--input"]),
        ):
            if shutil.which(argv[0]):
                subprocess.run(argv, input=txt.encode("utf-8"), check=True, capture_output=True, timeout=5)
                return {"ok": True, "kind": "text", "backend": cmd_name, "length": len(txt)}
        return {"ok": False, "error": "clipboard_unavailable", "detail": "Install wl-copy, xclip, or xsel for native clipboard support."}

    def reveal_export_file(self, file_path: str) -> dict[str, Any]:
        """Reveal an exported PDF in the OS file manager (strictly restricted to allowed export paths)."""
        p = self._resolve_allowed_export_pdf(file_path)
        if sys.platform == "win32":
            subprocess.Popen(["explorer.exe", f"/select,{p}"], close_fds=True)
            return {"ok": True, "backend": "windows_explorer", "file_path": str(p)}
        if sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(p)], start_new_session=True, **subprocess_no_window_kwargs())
            return {"ok": True, "backend": "macos_finder", "file_path": str(p)}
        if shutil.which("xdg-open"):
            subprocess.Popen(["xdg-open", str(p.parent)], start_new_session=True)
            return {"ok": True, "backend": "linux_xdg_open", "file_path": str(p.parent)}
        return {"ok": False, "error": "file_manager_unavailable", "file_path": str(p)}

    def dispatch_app_call(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        """Unified dispatcher for local HTTP server (mirrors MCP app-only tools 1:1)."""
        a = args or {}
        if tool == "app_get_bootstrap":
            return self.get_bootstrap(deck_id=str(a.get("deck_id") or ""), slide_index=int(a.get("slide_index") or 1))
        if tool == "app_get_slide_image":
            return self.get_slide_image_data_url(str(a["deck_id"]), int(a["slide_index"]))
        if tool == "app_import_pptx":
            return self.import_pptx(str(a["file_path"]), str(a.get("deck_name") or ""), bool(a.get("render_images", True)), str(a.get("target_lang") or ""))
        if tool == "app_upload_pptx_base64":
            return self.upload_pptx_base64(str(a["filename"]), str(a["data_base64"]), bool(a.get("render_images", True)))
        if tool == "app_check_pptx_update":
            return self.check_pptx_update(deck_id=str(a.get("deck_id") or ""))
        if tool == "app_autosave_and_check_update":
            return self.autosave_and_check_update(
                deck_id=str(a.get("deck_id") or ""),
                slide_index=int(a.get("slide_index") or 1),
                scripts_map=a.get("scripts_map"),
                source_lang=str(a.get("source_lang") or ""),
                target_lang=str(a.get("target_lang") or ""),
                reason=str(a.get("reason") or "timer_5min"),
            )
        if tool == "app_sync_pptx_deck":
            return self.sync_pptx_deck(
                deck_id=str(a.get("deck_id") or ""),
                render_images=bool(a.get("render_images", True)),
            )
        if tool == "app_save_slide_scripts":
            return self.update_slide_script(
                deck_id=str(a["deck_id"]),
                slide_index=int(a["slide_index"]),
                en_text=a.get("en_text"),
                zh_text=a.get("zh_text"),
                extra_lang_code=str(a.get("extra_lang_code") or ""),
                extra_lang_text=a.get("extra_lang_text"),
                scripts_map=a.get("scripts_map"),
                source_lang=str(a.get("source_lang") or ""),
                target_lang=str(a.get("target_lang") or ""),
                source_tag=str(a.get("source_tag") or "manual_edit"),
            )
        if tool == "app_translate_slide":
            return self.translate_or_draft_slide(
                deck_id=str(a["deck_id"]),
                slide_index=int(a["slide_index"]),
                source_lang=str(a.get("source_lang") or ""),
                target_lang=str(a.get("target_lang") or ""),
                mode=str(a.get("mode") or "translate"),
                card_id=str(a.get("card_id") or ""),
            )
        if tool == "app_build_polish_packet":
            return self.build_polish_context(
                deck_id=str(a["deck_id"]),
                slide_index=int(a["slide_index"]),
                img_radius=int(a.get("img_radius", 1)),
                text_radius=int(a.get("text_radius", 5)),
                target_wpm=float(a.get("target_wpm", 125.0)),
                extra_instructions=str(a.get("extra_instructions") or ""),
            )
        if tool == "app_extract_vocab":
            return self.extract_slide_vocab(
                deck_id=str(a["deck_id"]),
                slide_index=int(a.get("slide_index") or 0),
                enabled_packs=a.get("enabled_packs"),
                include_heuristic=bool(a.get("include_heuristic", True)),
                hide_mastered=bool(a.get("hide_mastered", False)),
                max_items=int(a.get("max_items", 40)),
            )
        if tool == "app_toggle_lexicon_packs":
            return self.lexicon.set_enabled_packs(list(a.get("pack_ids") or []))
        if tool == "app_toggle_mastered":
            return self.lexicon.toggle_mastered(str(a["term_key"]), bool(a.get("mastered", True)))
        if tool == "app_import_lexicon_pack":
            return self.lexicon.import_pack(
                source_path_or_text=str(a["source_path_or_text"]),
                pack_id=a.get("pack_id") or None,
                name=a.get("name") or None,
                category=str(a.get("category") or "exam_tier"),
                level=str(a.get("level") or "Custom"),
                language=str(a.get("language") or "en"),
                fmt=str(a.get("fmt") or "auto"),
                enable=bool(a.get("enable", True)),
            )
        if tool == "app_export_vocab":
            res = self.extract_slide_vocab(
                deck_id=str(a["deck_id"]),
                slide_index=int(a.get("slide_index") or 0),
                include_heuristic=bool(a.get("include_heuristic", True)),
                hide_mastered=bool(a.get("hide_mastered", False)),
                max_items=120,
            )
            fmt = str(a.get("fmt") or "markdown")
            return {"ok": True, "fmt": fmt, "content": self.lexicon.export_vocabulary(res, fmt=fmt)}
        if tool == "app_tts_synthesize":
            return self.tts.synthesize(
                text=str(a["text"]),
                lang_code=str(a.get("lang_code") or "en"),
                speaker=str(a.get("speaker") or "Aiden"),
                target_wpm=float(a.get("target_wpm", 125.0)),
                slide_code=str(a.get("slide_code") or "clip"),
                force=bool(a.get("force", False)),
                return_base64=True,
                auto_start=bool(a.get("auto_start", False)),
                provider_override=str(a.get("provider") or ""),
            )
        if tool == "app_tts_status":
            return self.tts.get_status()
        if tool == "app_probe_audio_stack":
            return self.tts.probe_backends()
        if tool == "app_preflight_check":
            return self.plugins.preflight(
                action=str(a.get("action") or "tts_speak"),
                lang_code=str(a.get("lang_code") or "en"),
                card_id=str(a.get("card_id") or ""),
            )
        if tool == "app_get_plugin_hub":
            return self.plugins.get_plugin_hub(probe_translation=bool(a.get("probe_translation", True)))
        if tool == "app_tts_unload":
            return self.tts.unload()
        if tool == "app_switch_model_card":
            cfg = self.store.get_config()
            card = self.trans.get_card(str(a["card_id"]))
            cfg["active_model_card_id"] = card["id"]
            self.store.save_config(cfg)
            return {"ok": True, "active_model_card_id": card["id"], "card": card}
        if tool == "app_configure_provider":
            return self.trans.configure_provider(
                card_id=str(a["card_id"]),
                base_url=a.get("base_url") or None,
                model_id=a.get("model_id") or None,
                api_key_env=a.get("api_key_env") if "api_key_env" in a else None,
                rate_limit_rps=float(a["rate_limit_rps"]) if a.get("rate_limit_rps") else None,
                timeout_sec=float(a["timeout_sec"]) if a.get("timeout_sec") else None,
                activate=bool(a.get("activate", True)),
            )
        if tool == "app_register_model_card":
            return self.trans.register_model_card(a["card_json_or_path"], activate=bool(a.get("activate", True)))
        if tool == "app_probe_provider":
            return self.trans.probe_provider(a.get("card_id") or None)
        if tool == "app_poll_rev":
            did = str(a.get("deck_id") or "") or None
            return {"ok": True, "state_rev": self.store.get_state_rev(did)}
        if tool == "app_configure_backend":
            return self.configure_studio_backend(
                advanced_mode=a.get("advanced_mode") if "advanced_mode" in a else None,
                local_web_host=a.get("local_web_host"),
                local_web_port=int(a["local_web_port"]) if a.get("local_web_port") is not None else None,
                active_deck_id=a.get("active_deck_id"),
                slide_index=int(a["slide_index"]) if a.get("slide_index") else None,
                primary_slot=a.get("primary_slot"),
                source_lang=a.get("source_lang"),
                target_lang=a.get("target_lang"),
                active_role=a.get("active_role"),
                active_model_card_id=a.get("active_model_card_id"),
                base_url=a.get("base_url"),
                model_id=a.get("model_id"),
                api_key_env=a.get("api_key_env") if "api_key_env" in a else None,
                rate_limit_rps=float(a["rate_limit_rps"]) if a.get("rate_limit_rps") else None,
                timeout_sec=float(a["timeout_sec"]) if a.get("timeout_sec") else None,
                translation_system_prompt=a.get("translation_system_prompt"),
                speech_draft_system_prompt=a.get("speech_draft_system_prompt"),
                polish_system_prompt=a.get("polish_system_prompt"),
                force_system_prompt=a.get("force_system_prompt"),
                custom_prompt_templates=a.get("custom_prompt_templates"),
                tts_provider=a.get("tts_provider"),
                tts_fallback_order=a.get("tts_fallback_order"),
                tts_service_host=a.get("tts_service_host"),
                tts_service_port=int(a["tts_service_port"]) if a.get("tts_service_port") is not None else None,
                tts_service_url=a.get("tts_service_url"),
                tts_python_exe=a.get("tts_python_exe") if "tts_python_exe" in a else None,
                tts_server_script=a.get("tts_server_script") if "tts_server_script" in a else None,
                tts_qwen3_model_path=a.get("tts_qwen3_model_path") if "tts_qwen3_model_path" in a else None,
                tts_qwen3_device=a.get("tts_qwen3_device"),
                tts_auto_spawn=a.get("tts_auto_spawn") if "tts_auto_spawn" in a else None,
                tts_speaker=a.get("tts_speaker"),
                tts_target_wpm=float(a["tts_target_wpm"]) if a.get("tts_target_wpm") is not None else None,
                tts_default_lang=a.get("tts_default_lang"),
                tts_edge_voices=a.get("tts_edge_voices"),
                tts_edge_voice_en=a.get("tts_edge_voice_en"),
                tts_edge_voice_zh=a.get("tts_edge_voice_zh"),
                tts_kokoro_model_path=a.get("tts_kokoro_model_path") if "tts_kokoro_model_path" in a else None,
                tts_kokoro_voices_path=a.get("tts_kokoro_voices_path") if "tts_kokoro_voices_path" in a else None,
                tts_kokoro_voice=a.get("tts_kokoro_voice"),
                tts_openai_base_url=a.get("tts_openai_base_url") if "tts_openai_base_url" in a else None,
                tts_openai_model=a.get("tts_openai_model"),
                tts_openai_voice=a.get("tts_openai_voice"),
                tts_openai_api_key_env=a.get("tts_openai_api_key_env") if "tts_openai_api_key_env" in a else None,
                calibration_backend=a.get("calibration_backend"),
                calibration_ffmpeg_path=a.get("calibration_ffmpeg_path") if "calibration_ffmpeg_path" in a else None,
                calibration_enabled=a.get("calibration_enabled") if "calibration_enabled" in a else None,
                calibration_min_tempo=float(a["calibration_min_tempo"]) if a.get("calibration_min_tempo") is not None else None,
                calibration_max_tempo=float(a["calibration_max_tempo"]) if a.get("calibration_max_tempo") is not None else None,
                calibration_loudness_normalize=a.get("calibration_loudness_normalize") if "calibration_loudness_normalize" in a else None,
                calibration_target_lufs=float(a["calibration_target_lufs"]) if a.get("calibration_target_lufs") is not None else None,
                calibration_output_format=a.get("calibration_output_format"),
                polish_img_radius=int(a["polish_img_radius"]) if a.get("polish_img_radius") is not None else None,
                polish_text_radius=int(a["polish_text_radius"]) if a.get("polish_text_radius") is not None else None,
                enabled_lexicon_packs=a.get("enabled_lexicon_packs"),
                guide_on_missing_hot_model=a.get("guide_on_missing_hot_model") if "guide_on_missing_hot_model" in a else None,
                allow_silent_os_tts_fallback=a.get("allow_silent_os_tts_fallback") if "allow_silent_os_tts_fallback" in a else None,
            )
        if tool == "app_list_unfamiliar":
            items = self.lexicon.list_unfamiliar_words(
                deck_id=str(a.get("deck_id") or ""),
                slide_index=int(a.get("slide_index") or 0),
                status=str(a.get("status") or ""),
                only_pending_explain=bool(a.get("only_pending_explain", False)),
            )
            return {"ok": True, "entries": items, "count": len(items), "state_rev": self.store.get_state_rev(str(a.get("deck_id") or "") or None)}
        if tool == "app_add_unfamiliar":
            res = self.lexicon.add_unfamiliar_word(
                term=str(a["term"]),
                deck_id=str(a.get("deck_id") or ""),
                slide_index=int(a.get("slide_index") or 0),
                slide_code=str(a.get("slide_code") or ""),
                context_sentence=str(a.get("context_sentence") or ""),
                ipa=str(a.get("ipa") or ""),
                stress=str(a.get("stress") or ""),
                pos=str(a.get("pos") or ""),
                zh=str(a.get("zh") or ""),
                explanation=str(a.get("explanation") or ""),
                usage_note=str(a.get("usage_note") or ""),
                status=str(a.get("status") or "learning"),
                toggle_on_repeat=bool(a.get("toggle_on_repeat", False)),
            )
            res["state_rev"] = self.store.get_state_rev(str(a.get("deck_id") or "") or None)
            return res
        if tool == "app_list_familiar":
            res = self.lexicon.list_familiar_items(
                deck_id=str(a.get("deck_id") or ""),
                slide_index=int(a.get("slide_index") or 0),
            )
            res["state_rev"] = self.store.get_state_rev(str(a.get("deck_id") or "") or None)
            return res
        if tool == "app_toggle_familiar_sentence":
            res = self.lexicon.toggle_familiar_sentence(
                text=str(a["text"]),
                deck_id=str(a.get("deck_id") or ""),
                slide_index=int(a.get("slide_index") or 0),
                slide_code=str(a.get("slide_code") or ""),
                lang_code=str(a.get("lang_code") or "en"),
                familiar=a.get("familiar") if "familiar" in a and a.get("familiar") is not None else None,
            )
            res["state_rev"] = self.store.get_state_rev(str(a.get("deck_id") or "") or None)
            return res
        if tool == "app_remove_familiar_sentence":
            res = self.lexicon.remove_familiar_sentence(str(a["sentence_key"]))
            res["state_rev"] = self.store.get_state_rev()
            return res
        if tool == "app_export_familiar":
            fmt = str(a.get("fmt") or "markdown")
            content = self.lexicon.export_familiar_items(
                deck_id=str(a.get("deck_id") or ""),
                slide_index=int(a.get("slide_index") or 0),
                fmt=fmt,
            )
            return {"ok": True, "fmt": fmt, "content": content}
        if tool == "app_explain_unfamiliar":
            res = self.lexicon.batch_explain_unfamiliar_words(list(a.get("entries") or []))
            res["state_rev"] = self.store.get_state_rev()
            return res
        if tool == "app_remove_unfamiliar":
            res = self.lexicon.remove_unfamiliar_word(str(a["term_key"]))
            res["state_rev"] = self.store.get_state_rev()
            return res
        if tool == "app_toggle_unfamiliar_status":
            res = self.lexicon.toggle_unfamiliar_status(str(a["term_key"]), str(a.get("status") or "understood"))
            res["state_rev"] = self.store.get_state_rev()
            return res
        if tool == "app_export_unfamiliar":
            items = self.lexicon.list_unfamiliar_words(
                deck_id=str(a.get("deck_id") or ""),
                slide_index=int(a.get("slide_index") or 0),
                status=str(a.get("status") or ""),
            )
            fmt = str(a.get("fmt") or "markdown")
            return {"ok": True, "fmt": fmt, "content": self.lexicon.export_unfamiliar_vocab(items, fmt=fmt)}
        if tool == "app_export_pdf":
            return self.export_printable_pdf(
                deck_id=str(a.get("deck_id") or ""),
                mode=str(a.get("mode") or "bilingual_handout"),
                primary_lang=str(a.get("primary_lang") or ""),
                companion_lang=str(a.get("companion_lang") or ""),
                output_path=str(a.get("output_path") or ""),
                target_wpm=float(a.get("target_wpm") or 0.0),
                include_unfamiliar=bool(a.get("include_unfamiliar", True)),
                include_advanced_vocab=bool(a.get("include_advanced_vocab", True)),
                highlight_math=bool(a.get("highlight_math", True)),
                include_vocab_appendix=bool(a.get("include_vocab_appendix", False)),
                slide_range=str(a.get("slide_range") or ""),
                auto_translate_missing=bool(a.get("auto_translate_missing", False)),
                translate_mode=str(a.get("translate_mode") or "draft_speech"),
                return_base64=bool(a.get("return_base64", True)),
            )
        if tool == "app_copy_to_clipboard":
            return self.copy_to_clipboard(text=str(a.get("text") or ""), file_path=str(a.get("file_path") or ""))
        if tool == "app_reveal_export_file":
            return self.reveal_export_file(file_path=str(a.get("file_path") or ""))
        raise KeyError(f"Unknown app tool: {tool}")
