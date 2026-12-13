# -*- coding: utf-8 -*-
"""Cross-host persistent state store (Windows %LOCALAPPDATA%, macOS ~/Library/Application Support, Linux XDG)."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any


def _resolve_asset_root() -> Path:
    """Resolve read-only asset directory in both source checkouts and non-editable wheel installs."""
    repo_root = Path(__file__).resolve().parent.parent
    if (repo_root / "model_cards").is_dir() and (repo_root / "lexicons").is_dir():
        return repo_root
    bundled = repo_root / "prepare_for_speech_assets"
    if (bundled / "model_cards").is_dir():
        return bundled
    try:
        import importlib.resources as _ir

        pkg_root = Path(str(_ir.files("prepare_for_speech_assets")))
        if (pkg_root / "model_cards").is_dir():
            return pkg_root
    except Exception:
        pass
    return repo_root


REPO_ROOT = Path(__file__).resolve().parent.parent
ASSET_ROOT = _resolve_asset_root()
BUILTIN_MODEL_CARDS_DIR = ASSET_ROOT / "model_cards"
BUILTIN_LEXICONS_DIR = ASSET_ROOT / "lexicons"
BUNDLED_TTS_SERVER_SCRIPT = REPO_ROOT / "server" / "tts_server.py"
UI_DIST_HTML = ASSET_ROOT / "ui_dist" / "app.html"


def subprocess_no_window_kwargs() -> dict[str, Any]:
    """Suppress console window flashes on Windows while staying a no-op on macOS/Linux."""
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if flags:
            return {"creationflags": flags}
    return {}


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def resolve_data_dir(override: str | Path | None = None) -> Path:
    if override:
        base = Path(override)
    elif os.environ.get("PREPARE_FOR_SPEECH_DATA_DIR"):
        base = Path(os.environ["PREPARE_FOR_SPEECH_DATA_DIR"])
    elif os.environ.get("PPT_SPEECH_STUDIO_DATA_DIR"):
        base = Path(os.environ["PPT_SPEECH_STUDIO_DATA_DIR"])
    elif os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        base = Path(local_app) / "prepare-for-speech"
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / "prepare-for-speech"
    else:
        xdg = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
        base = Path(xdg) / "prepare-for-speech"
    base.mkdir(parents=True, exist_ok=True)
    for sub in ("decks", "model_cards", "lexicons", "plugins", "polish_packets", "tts_cache", "locks", "uploads", "exports", "autosave"):
        (base / sub).mkdir(parents=True, exist_ok=True)
    return base


def atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.{time.time_ns()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def read_json_safe(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def safe_slug(raw: str, max_len: int = 48) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", (raw or "").strip()).strip("-.").lower()
    return (s or "deck")[:max_len]


def _deep_merge_dict(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = json.loads(json.dumps(base))
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge_dict(out[k], v)
        else:
            out[k] = v
    return out


DEFAULT_EDGE_VOICES: dict[str, str] = {
    "en": "en-US-AndrewNeural",
    "zh": "zh-CN-XiaoxiaoNeural",
    "zh-Hant": "zh-TW-HsiaoChenNeural",
    "ja": "ja-JP-NanamiNeural",
    "ko": "ko-KR-SunHiNeural",
    "de": "de-DE-KatjaNeural",
    "fr": "fr-FR-DeniseNeural",
    "es": "es-ES-ElviraNeural",
    "ru": "ru-RU-SvetlanaNeural",
    "pt": "pt-BR-FranciscaNeural",
    "it": "it-IT-ElsaNeural",
}


DEFAULT_CONFIG: dict[str, Any] = {
    "schema_version": "studio_config_v2",
    "advanced_mode": False,
    "active_model_card_id": "hy-mt1.5",
    "provider_overrides": {},
    "enabled_lexicon_packs": [
        "base-common-core",
        "academic-c1-c2-starter",
        "domain-hydropower-ai-starter",
    ],
    "mastered_words": [],
    "polish_defaults": {
        "img_radius": 1,
        "text_radius": 5,
    },
    "prompt_settings": {
        "translation_system_prompt": "",
        "speech_draft_system_prompt": "",
        "polish_system_prompt": "",
        "force_system_prompt": False,
        "custom_prompt_templates": {},
    },
    "server_defaults": {
        "local_web_host": "127.0.0.1",
        "local_web_port": 18560,
    },
    "tts_defaults": {
        "provider": "auto",
        "fallback_order": ["qwen3_local", "kokoro_cpu", "edge_tts", "openai_compat", "system_os"],
        "service_host": "127.0.0.1",
        "service_port": 5055,
        "service_url": "http://127.0.0.1:5055",
        "tts_python_exe": "",
        "tts_server_script": "",
        "qwen3_model_path": "",
        "qwen3_device": "auto",
        "auto_spawn": False,
        "speaker": "Aiden",
        "target_wpm": 125.0,
        "default_lang": "en",
        "edge_voices": dict(DEFAULT_EDGE_VOICES),
        "kokoro_model_path": "",
        "kokoro_voices_path": "",
        "kokoro_voice": "am_michael",
        "openai_base_url": "",
        "openai_model": "tts-1",
        "openai_voice": "alloy",
        "openai_api_key_env": "",
    },
    "calibration_defaults": {
        "backend": "auto",
        "ffmpeg_path": "",
        "enabled": True,
        "min_tempo": 0.78,
        "max_tempo": 1.22,
        "loudness_normalize": True,
        "target_lufs": -18.0,
        "output_format": "mp3_64k",
    },
    "ui_preferences": {
        "guide_on_missing_hot_model": True,
        "allow_silent_os_tts_fallback": False,
    },
    "active_deck_id": None,
}


class StateStore:
    def __init__(self, data_dir: str | Path | None = None) -> None:
        self.data_dir = resolve_data_dir(data_dir)
        self.config_path = self.data_dir / "config.json"
        self.unfamiliar_vocab_path = self.data_dir / "unfamiliar_vocab.json"
        self.familiar_sentences_path = self.data_dir / "familiar_sentences.json"
        self.decks_dir = self.data_dir / "decks"
        self.model_cards_dir = self.data_dir / "model_cards"
        self.lexicons_dir = self.data_dir / "lexicons"
        self.plugins_dir = self.data_dir / "plugins"
        self.polish_dir = self.data_dir / "polish_packets"
        self.tts_cache_dir = self.data_dir / "tts_cache"
        self.locks_dir = self.data_dir / "locks"
        self.uploads_dir = self.data_dir / "uploads"
        self.exports_dir = self.data_dir / "exports"
        self.autosave_dir = self.data_dir / "autosave"

    def get_config(self) -> dict[str, Any]:
        cfg = read_json_safe(self.config_path, {})
        merged = _deep_merge_dict(DEFAULT_CONFIG, cfg if isinstance(cfg, dict) else {})
        # Keep service_url coherent with service_host/service_port when not explicitly overridden
        tts = merged.get("tts_defaults") or {}
        if not tts.get("service_url"):
            host = str(tts.get("service_host") or "127.0.0.1").strip()
            port = int(tts.get("service_port") or 5055)
            tts["service_url"] = f"http://{host}:{port}"
        return merged

    def save_config(self, cfg: dict[str, Any]) -> dict[str, Any]:
        cfg["schema_version"] = "studio_config_v2"
        cfg["updated_at"] = now_iso()
        atomic_write_json(self.config_path, cfg)
        return cfg

    def deck_dir(self, deck_id: str) -> Path:
        clean = safe_slug(deck_id, max_len=64)
        d = self.decks_dir / clean
        d.mkdir(parents=True, exist_ok=True)
        return d

    def deck_json_path(self, deck_id: str) -> Path:
        return self.deck_dir(deck_id) / "deck.json"

    def save_deck(self, deck: dict[str, Any]) -> dict[str, Any]:
        deck_id = deck["deck_id"]
        deck["updated_at"] = now_iso()
        atomic_write_json(self.deck_json_path(deck_id), deck)
        cfg = self.get_config()
        cfg["active_deck_id"] = deck_id
        self.save_config(cfg)
        return deck

    def load_deck(self, deck_id: str | None = None) -> dict[str, Any] | None:
        if not deck_id:
            deck_id = self.get_config().get("active_deck_id")
        if not deck_id:
            decks = self.list_decks()
            if not decks:
                return None
            deck_id = decks[0]["deck_id"]
        return read_json_safe(self.deck_json_path(deck_id), None)

    def list_decks(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if not self.decks_dir.exists():
            return out
        for d in sorted(self.decks_dir.iterdir()):
            jp = d / "deck.json"
            if not jp.is_file():
                continue
            data = read_json_safe(jp)
            if isinstance(data, dict) and data.get("deck_id"):
                out.append({
                    "deck_id": data["deck_id"],
                    "deck_name": data.get("deck_name", data["deck_id"]),
                    "source_filename": data.get("source_filename", ""),
                    "slide_count": len(data.get("slides", [])),
                    "primary_slot": data.get("primary_slot", "en"),
                    "target_lang": data.get("target_lang", "zh"),
                    "render_status": data.get("render_status", "not_available"),
                    "updated_at": data.get("updated_at", ""),
                })
        out.sort(key=lambda x: x.get("updated_at", ""), reverse=True)
        return out

    def write_autosave_snapshot(self, deck_id: str | None = None, reason: str = "timer_5min") -> dict[str, Any]:
        """Atomically persist a combined checkpoint of active deck scripts + unfamiliar & familiar vocab."""
        self.autosave_dir.mkdir(parents=True, exist_ok=True)
        deck = self.load_deck(deck_id)
        unf = read_json_safe(self.unfamiliar_vocab_path, {})
        fam = read_json_safe(self.familiar_sentences_path, {})
        ts = now_iso()
        did = deck["deck_id"] if isinstance(deck, dict) and deck.get("deck_id") else "global"
        payload = {
            "schema_version": "autosave_snapshot_v1",
            "saved_at": ts,
            "reason": reason,
            "deck_id": did,
            "deck": deck,
            "unfamiliar_vocab": unf,
            "familiar_sentences": fam,
        }
        latest_path = self.autosave_dir / f"{safe_slug(did, 48)}_latest.json"
        atomic_write_json(latest_path, payload)
        # Keep a distinct pre-sync recovery copy right before modifying a deck from external PPTX updates
        recovery_path = None
        if reason == "pre_pptx_sync":
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            recovery_path = self.autosave_dir / f"{safe_slug(did, 36)}_presync_{stamp}.json"
            atomic_write_json(recovery_path, payload)
        return {
            "ok": True,
            "saved_at": ts,
            "reason": reason,
            "deck_id": did,
            "slide_count": len((deck or {}).get("slides") or []),
            "unfamiliar_count": len((unf.get("entries") or {}) if isinstance(unf, dict) else []),
            "familiar_sentence_count": len((fam.get("entries") or {}) if isinstance(fam, dict) else []),
            "snapshot_path": str(latest_path),
            "recovery_path": str(recovery_path) if recovery_path else None,
        }

    def get_state_rev(self, deck_id: str | None = None) -> str:
        """Fast mtime-based revision fingerprint so side-pane UI auto-syncs after main-agent edits."""
        parts: list[str] = []
        for p in (self.config_path, self.unfamiliar_vocab_path, self.familiar_sentences_path):
            try:
                st = p.stat()
                parts.append(f"{p.name}:{st.st_mtime_ns}:{st.st_size}")
            except OSError:
                parts.append(f"{p.name}:0")
        did = deck_id or self.get_config().get("active_deck_id")
        if did:
            dp = self.deck_json_path(str(did))
            try:
                st = dp.stat()
                parts.append(f"deck:{did}:{st.st_mtime_ns}:{st.st_size}")
            except OSError:
                parts.append(f"deck:{did}:0")
        return "|".join(parts)
