# -*- coding: utf-8 -*-
"""Multi-Backend TTS Bridge with Lightweight Fallbacks & Integrated Audio Calibration.

Providers (all configurable in Advanced DIY Mode):
1. `qwen3_local`   — High-fidelity local GPU Qwen3-TTS service (bundled `server/tts_server.py` or custom URL/port)
2. `kokoro_cpu`    — Offline CPU 82M lightweight TTS (`kokoro-onnx`, no GPU required)
3. `edge_tts`      — Free cloud neural voices (`edge-tts`, zero GPU required)
4. `openai_compat` — Any OpenAI `/v1/audio/speech` compatible API (BYOK via `openai_api_key_env`; raw keys rejected)
5. `system_os`     — Zero-dependency OS native voice fallback (Windows SAPI / macOS `say`) for instant out-of-box testing

In `auto` mode, attempts providers cleanly along `fallback_order` and honestly reports
`provider_used`, `fallback_used`, `fallback_attempts`, and `calibration_backend_used`.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import httpx

from .audio_calibrator import (
    calibrate_and_encode,
    normalize_text_for_tts,
    probe_calibration_capabilities,
)
from .state_store import (
    BUNDLED_TTS_SERVER_SCRIPT,
    DEFAULT_EDGE_VOICES,
    StateStore,
    subprocess_no_window_kwargs,
)

QWEN3_TTS_LANGUAGES = {
    "en": "English",
    "zh": "Chinese",
    "zh-Hant": "Chinese",
    "ja": "Japanese",
    "ko": "Korean",
    "de": "German",
    "fr": "French",
    "ru": "Russian",
    "pt": "Portuguese",
    "es": "Spanish",
    "it": "Italian",
}

KOKORO_LANG_MAP = {
    "en": "en-us",
    "zh": "cmn",
    "ja": "ja",
    "fr": "fr-fr",
    "es": "es",
    "it": "it",
    "pt": "pt-br",
}

QWEN3_TTS_SPEAKERS = [
    {"id": "Aiden", "label": "Aiden (美式学术男声 · 默认)", "default_lang": "English"},
    {"id": "Ryan", "label": "Ryan (清晰英文男声)", "default_lang": "English"},
    {"id": "Serena", "label": "Serena (中英双语女声)", "default_lang": "English"},
    {"id": "Vivian", "label": "Vivian (中英双语女声)", "default_lang": "English"},
    {"id": "Uncle_Fu", "label": "Uncle_Fu (沉稳中文男声)", "default_lang": "Chinese"},
    {"id": "Ono_Anna", "label": "Ono_Anna (日语女声)", "default_lang": "Japanese"},
    {"id": "Sohee", "label": "Sohee (韩语女声)", "default_lang": "Korean"},
    {"id": "Eric", "label": "Eric (四川话男声)", "default_lang": "Chinese"},
    {"id": "Dylan", "label": "Dylan (北京话男声)", "default_lang": "Chinese"},
]

VALID_PROVIDERS = ("auto", "qwen3_local", "kokoro_cpu", "edge_tts", "openai_compat", "system_os")
ENV_VAR_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]{1,63}$")


def validate_api_key_env_name(name: str) -> str:
    """Strictly allow environment variable NAMES only; reject raw API keys."""
    clean = (name or "").strip()
    if not clean:
        return ""
    low = clean.lower()
    if low.startswith(("sk-", "pk-", "bearer ", "key-", "hf_", "ghp_")) or " " in clean or not ENV_VAR_NAME_RE.match(clean):
        raise ValueError(
            "api_key_env must be an uppercase ENVIRONMENT VARIABLE NAME (e.g. OPENAI_API_KEY or PREPARE_FOR_SPEECH_TTS_API_KEY), "
            "never a raw API key."
        )
    return clean


def _has_module(mod_name: str) -> bool:
    try:
        return importlib.util.find_spec(mod_name) is not None
    except Exception:
        return False


def _run_coro_sync(coro) -> Any:
    """Run an async coroutine safely even when called inside an active event loop (e.g. FastMCP / uvicorn)."""
    try:
        asyncio.get_running_loop()
        box: dict[str, Any] = {}

        def _worker():
            try:
                box["res"] = asyncio.run(coro)
            except Exception as exc:
                box["err"] = exc

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        t.join(timeout=120)
        if "err" in box:
            raise box["err"]
        return box.get("res")
    except RuntimeError:
        return asyncio.run(coro)


class TtsBridge:
    def __init__(self, store: StateStore) -> None:
        self.store = store

    def _tts_cfg(self) -> dict[str, Any]:
        return dict(self.store.get_config().get("tts_defaults") or {})

    def _cal_cfg(self) -> dict[str, Any]:
        return dict(self.store.get_config().get("calibration_defaults") or {})

    def _service_url(self) -> str:
        cfg = self._tts_cfg()
        explicit = str(cfg.get("service_url") or "").strip().rstrip("/")
        if explicit:
            return explicit
        host = str(cfg.get("service_host") or "127.0.0.1").strip()
        port = int(cfg.get("service_port") or 5055)
        return f"http://{host}:{port}"

    def _probe_qwen3_http(self) -> dict[str, Any]:
        url = self._service_url()
        try:
            r = httpx.get(f"{url}/api/tts/status", timeout=0.9)
            if r.status_code == 200:
                st = r.json()
                st["online"] = True
                st["service_url"] = url
                return st
            err = f"HTTP {r.status_code}"
        except Exception as exc:
            err = str(exc)
        return {"online": False, "service_url": url, "model_loaded": False, "busy": False, "detail": err}

    def probe_backends(self) -> dict[str, Any]:
        """Inspect availability of every TTS provider + audio calibration engine honestly."""
        cfg = self._tts_cfg()
        cal_cfg = self._cal_cfg()
        q3 = self._probe_qwen3_http()
        py_exe = Path(str(cfg.get("tts_python_exe") or sys.executable))
        srv_script = Path(str(cfg.get("tts_server_script") or BUNDLED_TTS_SERVER_SCRIPT))

        has_edge = _has_module("edge_tts")
        has_kokoro_pkg = _has_module("kokoro_onnx")
        k_model = Path(str(cfg.get("kokoro_model_path") or "")) if cfg.get("kokoro_model_path") else None
        k_voices = Path(str(cfg.get("kokoro_voices_path") or "")) if cfg.get("kokoro_voices_path") else None
        kokoro_ready = bool(has_kokoro_pkg and k_model and k_model.is_file() and k_voices and k_voices.is_file())

        oai_url = str(cfg.get("openai_base_url") or "").strip()
        oai_env = str(cfg.get("openai_api_key_env") or "").strip()
        oai_has_key = bool(oai_env and os.environ.get(oai_env))
        # Allow local OpenAI-compatible TTS endpoints (e.g. Kokoro-FastAPI / vLLM-Omni) without API key
        oai_is_local = any(h in oai_url.lower() for h in ("127.0.0.1", "localhost", "0.0.0.0"))
        oai_ready = bool(oai_url and (oai_has_key or oai_is_local or not oai_env))

        linux_espeak = shutil.which("espeak-ng") or shutil.which("espeak")
        linux_pico = shutil.which("pico2wave")
        if os.name == "nt":
            sys_os_ready = bool(shutil.which("powershell"))
            sys_os_detail = "Windows SAPI5" if sys_os_ready else "not_available"
        elif sys.platform == "darwin":
            sys_os_ready = bool(shutil.which("say"))
            sys_os_detail = "macOS say" if sys_os_ready else "not_available"
        else:
            sys_os_ready = bool(linux_espeak or linux_pico)
            sys_os_detail = (
                Path(linux_espeak).name if linux_espeak else ("pico2wave" if linux_pico else "not_available (install espeak-ng)")
            )

        providers = {
            "qwen3_local": {
                "available": bool(q3.get("online")),
                "can_auto_spawn": bool(py_exe.is_file() and srv_script.is_file()),
                "service_url": q3.get("service_url"),
                "model_loaded": bool(q3.get("model_loaded")),
                "busy": bool(q3.get("busy")),
                "gpu": q3.get("gpu") or {},
                "detail": "在线" if q3.get("online") else q3.get("detail", "offline"),
                "tier": "high_fidelity_local_gpu",
            },
            "kokoro_cpu": {
                "available": kokoro_ready,
                "package_installed": has_kokoro_pkg,
                "model_configured": bool(k_model and k_model.is_file()),
                "voices_configured": bool(k_voices and k_voices.is_file()),
                "voice": cfg.get("kokoro_voice", "am_michael"),
                "install_hint": "pip install kokoro-onnx soundfile numpy & configure kokoro-v1.0.onnx + voices-v1.0.bin",
                "tier": "lightweight_offline_cpu",
            },
            "edge_tts": {
                "available": has_edge,
                "package_installed": has_edge,
                "voices": cfg.get("edge_voices") or DEFAULT_EDGE_VOICES,
                "install_hint": "pip install edge-tts",
                "tier": "zero_gpu_free_cloud",
            },
            "openai_compat": {
                "available": oai_ready,
                "base_url": oai_url,
                "model": cfg.get("openai_model", "tts-1"),
                "voice": cfg.get("openai_voice", "alloy"),
                "api_key_env": oai_env,
                "api_key_present": oai_has_key,
                "tier": "byok_or_selfhosted_api",
            },
            "system_os": {
                "available": sys_os_ready,
                "platform": sys.platform,
                "detail": sys_os_detail,
                "tier": "zero_install_os_fallback",
            },
        }
        calibration = probe_calibration_capabilities(str(cal_cfg.get("ffmpeg_path") or ""))
        return {
            "ok": True,
            "configured_provider": cfg.get("provider", "auto"),
            "fallback_order": cfg.get("fallback_order") or ["qwen3_local", "kokoro_cpu", "edge_tts", "openai_compat", "system_os"],
            "providers": providers,
            "calibration": calibration,
            "calibration_config": cal_cfg,
        }

    def get_status(self) -> dict[str, Any]:
        probe = self.probe_backends()
        q3 = probe["providers"]["qwen3_local"]
        any_ready = any(p.get("available") for p in probe["providers"].values())
        active_ready = next(
            (name for name in self._resolve_provider_order() if probe["providers"].get(name, {}).get("available")),
            None,
        )
        return {
            "ok": True,
            "online": bool(q3.get("available")),
            "any_provider_available": any_ready,
            "active_ready_provider": active_ready,
            "configured_provider": probe["configured_provider"],
            "fallback_order": probe["fallback_order"],
            "service_url": q3.get("service_url"),
            "model_loaded": bool(q3.get("model_loaded")),
            "busy": bool(q3.get("busy")),
            "gpu": q3.get("gpu") or {},
            "detail": q3.get("detail", ""),
            "providers": probe["providers"],
            "calibration": probe["calibration"],
            "supported_lang_codes": sorted(QWEN3_TTS_LANGUAGES.keys()),
            "all_speakers": QWEN3_TTS_SPEAKERS,
        }

    def _resolve_provider_order(self) -> list[str]:
        cfg = self._tts_cfg()
        pref = str(cfg.get("provider") or "auto").strip().lower()
        order = [str(x).strip().lower() for x in (cfg.get("fallback_order") or []) if str(x).strip()]
        if pref != "auto" and pref in VALID_PROVIDERS:
            return [pref]
        default_order = ["qwen3_local", "kokoro_cpu", "edge_tts", "openai_compat", "system_os"]
        seen: set[str] = set()
        out: list[str] = []
        for item in (order or default_order):
            if item in VALID_PROVIDERS and item != "auto" and item not in seen:
                seen.add(item)
                out.append(item)
        return out or default_order

    def ensure_service(self, auto_start: bool = False) -> dict[str, Any]:
        st = self._probe_qwen3_http()
        if st.get("online"):
            return st
        cfg = self._tts_cfg()
        if not auto_start and not bool(cfg.get("auto_spawn", False)):
            return st
        py_exe = Path(str(cfg.get("tts_python_exe") or sys.executable))
        srv_script = Path(str(cfg.get("tts_server_script") or BUNDLED_TTS_SERVER_SCRIPT))
        if not py_exe.is_file() or not srv_script.is_file():
            return {**st, "error": f"TTS runtime not found (python={py_exe}, script={srv_script})."}

        host = str(cfg.get("service_host") or "127.0.0.1").strip()
        port = int(cfg.get("service_port") or 5055)
        cmd = [str(py_exe), str(srv_script)]
        # Pass DIY flags when launching the bundled portable server
        if srv_script.resolve() == BUNDLED_TTS_SERVER_SCRIPT.resolve():
            cmd += ["--host", host, "--port", str(port)]
            if cfg.get("qwen3_model_path"):
                cmd += ["--model-path", str(cfg["qwen3_model_path"])]
            if cfg.get("qwen3_device"):
                cmd += ["--device", str(cfg["qwen3_device"])]

        popen_kwargs: dict[str, Any] = {
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = (
                getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
        else:
            popen_kwargs["start_new_session"] = True
        subprocess.Popen(cmd, **popen_kwargs)
        for _ in range(30):
            time.sleep(0.35)
            cur = self._probe_qwen3_http()
            if cur.get("online"):
                return cur
        return self._probe_qwen3_http()

    def unload(self) -> dict[str, Any]:
        url = self._service_url()
        try:
            r = httpx.post(f"{url}/api/tts/unload", timeout=6.0)
            if r.status_code == 200 and r.text.strip():
                data = r.json()
                data.setdefault("ok", True)
                return data
            return {
                "ok": True,
                "unloaded": False,
                "reason": "service_offline",
                "detail": f"本地 Qwen3-TTS 服务（{url}）未运行或不支持显存释放，当前未占用 GPU 显存。",
            }
        except Exception:
            return {
                "ok": True,
                "unloaded": False,
                "reason": "service_offline",
                "detail": f"本地 Qwen3-TTS 服务（{url}）未运行，当前未占用 GPU 显存。",
            }

    # ------------------------------------------------------------------
    # Individual Provider Backends
    # ------------------------------------------------------------------

    def _synth_qwen3_local(
        self,
        *,
        text: str,
        lang_code: str,
        speaker: str,
        target_wpm: float,
        slide_code: str,
        force: bool,
        auto_start: bool,
        tmp_dir: Path,
    ) -> dict[str, Any]:
        tts_lang = QWEN3_TTS_LANGUAGES.get(lang_code)
        if not tts_lang:
            return {
                "ok": False,
                "error": "tts_not_supported_for_language",
                "detail": f"Qwen3-TTS natively supports only: {', '.join(sorted(QWEN3_TTS_LANGUAGES))}.",
            }
        st = self.ensure_service(auto_start=auto_start)
        if not st.get("online"):
            return {"ok": False, "error": "tts_service_offline", "detail": f"Qwen3-TTS at {self._service_url()} offline: {st.get('detail', '')}"}

        url = self._service_url()
        payload = {
            "slide_code": slide_code[:24],
            "text": text[:7800],
            "language": tts_lang,
            "speaker": speaker,
            "target_wpm": float(target_wpm) if tts_lang == "English" else 0.0,
            "variant": "auto",
            "force": bool(force),
        }
        try:
            r = httpx.post(f"{url}/api/tts/synthesize", json=payload, timeout=180.0)
        except Exception as exc:
            return {"ok": False, "error": "tts_request_failed", "detail": str(exc)}
        if r.status_code != 200:
            return {"ok": False, "error": f"tts_http_{r.status_code}", "detail": r.text[:400]}
        meta = r.json()
        audio_rel = str(meta.get("audio_url") or "")
        if not audio_rel or not audio_rel.startswith("/") or "://" in audio_rel or ".." in audio_rel or audio_rel.startswith("//"):
            return {"ok": False, "error": "invalid_audio_url", "detail": str(meta)}
        audio_resp = httpx.get(f"{url}{audio_rel}", timeout=30.0)
        if audio_resp.status_code != 200:
            return {"ok": False, "error": "audio_fetch_failed", "detail": f"HTTP {audio_resp.status_code}"}
        raw_path = tmp_dir / "qwen3_raw.wav"
        raw_path.write_bytes(audio_resp.content)
        # Legacy preview_tts_server already calibrates WPM; bundled server leaves calibration to AudioCalibrator
        already_cal = bool(meta.get("already_calibrated", meta.get("actual_wpm") is not None))
        return {
            "ok": True,
            "raw_path": raw_path,
            "already_calibrated": already_cal,
            "speaker_used": speaker,
            "language_label": tts_lang,
            "extra_meta": {
                "chunks_reused": meta.get("chunks_reused"),
                "chunks_generated": meta.get("chunks_generated"),
                "source": meta.get("source"),
            },
        }

    def _synth_edge_tts(self, *, text: str, lang_code: str, tmp_dir: Path) -> dict[str, Any]:
        if not _has_module("edge_tts"):
            return {"ok": False, "error": "edge_tts_not_installed", "detail": "edge-tts not installed (pip install edge-tts)."}
        cfg = self._tts_cfg()
        voices_map = dict(DEFAULT_EDGE_VOICES)
        if isinstance(cfg.get("edge_voices"), dict):
            voices_map.update(cfg["edge_voices"])
        voice = voices_map.get(lang_code) or voices_map.get(lang_code.split("-")[0])
        if not voice:
            return {"ok": False, "error": "tts_not_supported_for_language", "detail": f"No Edge-TTS voice mapped for '{lang_code}'."}

        import edge_tts  # type: ignore

        clean = normalize_text_for_tts(text, lang_code)
        raw_mp3 = tmp_dir / "edge_raw.mp3"

        async def _save():
            comm = edge_tts.Communicate(clean, voice=voice)
            await comm.save(str(raw_mp3))

        try:
            _run_coro_sync(_save())
        except Exception as exc:
            return {"ok": False, "error": "edge_tts_failed", "detail": str(exc)}
        if not raw_mp3.exists() or raw_mp3.stat().st_size < 100:
            return {"ok": False, "error": "edge_tts_empty_audio", "detail": "Edge-TTS returned empty audio."}
        return {
            "ok": True,
            "raw_path": raw_mp3,
            "already_calibrated": False,
            "speaker_used": voice,
            "language_label": lang_code,
            "extra_meta": {"source": "edge_tts_cloud"},
        }

    def _synth_kokoro_cpu(self, *, text: str, lang_code: str, tmp_dir: Path) -> dict[str, Any]:
        if not _has_module("kokoro_onnx"):
            return {"ok": False, "error": "kokoro_not_installed", "detail": "kokoro-onnx not installed (pip install kokoro-onnx soundfile numpy)."}
        cfg = self._tts_cfg()
        model_p = Path(str(cfg.get("kokoro_model_path") or ""))
        voices_p = Path(str(cfg.get("kokoro_voices_path") or ""))
        if not model_p.is_file() or not voices_p.is_file():
            return {"ok": False, "error": "kokoro_model_not_configured", "detail": "Configure kokoro_model_path & kokoro_voices_path in Advanced Mode."}
        klang = KOKORO_LANG_MAP.get(lang_code) or KOKORO_LANG_MAP.get(lang_code.split("-")[0])
        if not klang:
            return {"ok": False, "error": "tts_not_supported_for_language", "detail": f"Kokoro CPU does not support '{lang_code}'."}

        try:
            import soundfile as sf  # type: ignore
            from kokoro_onnx import Kokoro  # type: ignore

            kokoro = Kokoro(str(model_p), str(voices_p))
            voice = str(cfg.get("kokoro_voice") or "am_michael")
            clean = normalize_text_for_tts(text, lang_code)
            samples, sr = kokoro.create(clean, voice=voice, speed=1.0, lang=klang)
            raw_wav = tmp_dir / "kokoro_raw.wav"
            sf.write(str(raw_wav), samples, sr)
        except Exception as exc:
            return {"ok": False, "error": "kokoro_failed", "detail": str(exc)}
        return {
            "ok": True,
            "raw_path": raw_wav,
            "already_calibrated": False,
            "speaker_used": voice,
            "language_label": klang,
            "extra_meta": {"source": "kokoro_cpu_onnx"},
        }

    def _synth_openai_compat(self, *, text: str, lang_code: str, tmp_dir: Path) -> dict[str, Any]:
        cfg = self._tts_cfg()
        base_url = str(cfg.get("openai_base_url") or "").strip().rstrip("/")
        if not base_url:
            return {"ok": False, "error": "openai_tts_not_configured", "detail": "Set openai_base_url in Advanced Mode."}
        key_env = str(cfg.get("openai_api_key_env") or "").strip()
        headers = {"Content-Type": "application/json"}
        if key_env:
            token = os.environ.get(key_env, "").strip()
            if not token:
                return {"ok": False, "error": "openai_api_key_env_missing", "detail": f"Environment variable '{key_env}' is not set."}
            headers["Authorization"] = f"Bearer {token}"

        model = str(cfg.get("openai_model") or "tts-1")
        voice = str(cfg.get("openai_voice") or "alloy")
        endpoint = base_url if base_url.endswith("/audio/speech") else f"{base_url}/audio/speech"
        payload = {
            "model": model,
            "input": normalize_text_for_tts(text, lang_code)[:4096],
            "voice": voice,
            "response_format": "wav",
        }
        try:
            r = httpx.post(endpoint, headers=headers, json=payload, timeout=90.0)
        except Exception as exc:
            return {"ok": False, "error": "openai_tts_request_failed", "detail": str(exc)}
        if r.status_code != 200 or len(r.content) < 200:
            return {"ok": False, "error": f"openai_tts_http_{r.status_code}", "detail": r.text[:400]}
        ct = (r.headers.get("content-type") or "").lower()
        ext = ".mp3" if ("mpeg" in ct or "mp3" in ct) else ".wav"
        raw_path = tmp_dir / f"openai_raw{ext}"
        raw_path.write_bytes(r.content)
        return {
            "ok": True,
            "raw_path": raw_path,
            "already_calibrated": False,
            "speaker_used": f"{model}:{voice}",
            "language_label": lang_code,
            "extra_meta": {"source": "openai_compat_api"},
        }

    def _synth_system_os(self, *, text: str, lang_code: str, tmp_dir: Path) -> dict[str, Any]:
        if lang_code not in QWEN3_TTS_LANGUAGES:
            return {"ok": False, "error": "tts_not_supported_for_language", "detail": f"OS fallback does not map language '{lang_code}'."}
        clean = normalize_text_for_tts(text, lang_code)[:4000]
        raw_wav = tmp_dir / "system_os.wav"

        if os.name == "nt" and shutil.which("powershell"):
            txt_file = tmp_dir / "input.txt"
            txt_file.write_text(clean, encoding="utf-8")
            lang_prefix = re.sub(r"[^a-z]", "", "zh" if lang_code.startswith("zh") else lang_code.split("-")[0].lower()) or "en"
            ps = (
                "Add-Type -AssemblyName System.Speech; "
                "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
                "$lp = $env:PFS_LANG_PREFIX; "
                "$v = $s.GetInstalledVoices() | Where-Object { $_.Enabled -and $_.VoiceInfo.Culture.Name.ToLower().StartsWith($lp) } | Select-Object -First 1; "
                "if ($v) { $s.SelectVoice($v.VoiceInfo.Name) }; "
                "$s.SetOutputToWaveFile($env:PFS_WAV_OUT); "
                "$t = Get-Content -Raw -Encoding UTF8 -LiteralPath $env:PFS_TXT_IN; "
                "$s.Speak($t); $s.Dispose();"
            )
            ps_env = dict(os.environ)
            ps_env["PFS_LANG_PREFIX"] = lang_prefix
            ps_env["PFS_WAV_OUT"] = str(raw_wav)
            ps_env["PFS_TXT_IN"] = str(txt_file)
            try:
                res = subprocess.run(
                    ["powershell", "-NoProfile", "-Command", ps],
                    capture_output=True,
                    text=True,
                    timeout=60,
                    env=ps_env,
                    **subprocess_no_window_kwargs(),
                )
                if res.returncode == 0 and raw_wav.exists() and raw_wav.stat().st_size > 200:
                    return {
                        "ok": True,
                        "raw_path": raw_wav,
                        "already_calibrated": False,
                        "speaker_used": f"Windows-SAPI({lang_prefix})",
                        "language_label": lang_code,
                        "extra_meta": {"source": "system_os_sapi"},
                    }
                return {"ok": False, "error": "system_os_sapi_failed", "detail": (res.stderr or res.stdout)[:300]}
            except Exception as exc:
                return {"ok": False, "error": "system_os_sapi_failed", "detail": str(exc)}

        if sys.platform == "darwin" and shutil.which("say"):
            txt_file = tmp_dir / "input.txt"
            txt_file.write_text(clean, encoding="utf-8")
            try:
                subprocess.run(
                    [
                        "say",
                        "--file-format=WAVE",
                        "--data-format=LEI16@22050",
                        "-o",
                        str(raw_wav),
                        "-f",
                        str(txt_file),
                    ],
                    check=True,
                    capture_output=True,
                    timeout=60,
                )
                if raw_wav.exists() and raw_wav.stat().st_size > 200:
                    return {
                        "ok": True,
                        "raw_path": raw_wav,
                        "already_calibrated": False,
                        "speaker_used": "macOS-say",
                        "language_label": lang_code,
                        "extra_meta": {"source": "system_os_say"},
                    }
            except Exception as exc:
                return {"ok": False, "error": "system_os_say_failed", "detail": str(exc)}

        # Linux native fallback: espeak-ng / espeak / pico2wave
        if os.name != "nt" and sys.platform != "darwin":
            espeak_bin = shutil.which("espeak-ng") or shutil.which("espeak")
            if espeak_bin:
                txt_file = tmp_dir / "input.txt"
                txt_file.write_text(clean, encoding="utf-8")
                espeak_voice_map = {
                    "en": "en-us",
                    "zh": "cmn",
                    "zh-Hant": "cmn",
                    "ja": "ja",
                    "ko": "ko",
                    "de": "de",
                    "fr": "fr",
                    "es": "es",
                    "ru": "ru",
                    "pt": "pt-br",
                    "it": "it",
                }
                ev = espeak_voice_map.get(lang_code, "en-us")
                try:
                    res = subprocess.run(
                        [espeak_bin, "-v", ev, "-w", str(raw_wav), "-f", str(txt_file)],
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    if res.returncode == 0 and raw_wav.exists() and raw_wav.stat().st_size > 200:
                        return {
                            "ok": True,
                            "raw_path": raw_wav,
                            "already_calibrated": False,
                            "speaker_used": f"{Path(espeak_bin).name}({ev})",
                            "language_label": lang_code,
                            "extra_meta": {"source": "system_os_espeak"},
                        }
                    return {"ok": False, "error": "system_os_espeak_failed", "detail": (res.stderr or res.stdout)[:300]}
                except Exception as exc:
                    return {"ok": False, "error": "system_os_espeak_failed", "detail": str(exc)}

            pico_bin = shutil.which("pico2wave")
            if pico_bin:
                pico_map = {"en": "en-US", "de": "de-DE", "fr": "fr-FR", "es": "es-ES", "it": "it-IT"}
                pv = pico_map.get(lang_code)
                if pv:
                    try:
                        res = subprocess.run(
                            [pico_bin, "-l", pv, "-w", str(raw_wav), clean],
                            capture_output=True,
                            text=True,
                            timeout=60,
                        )
                        if res.returncode == 0 and raw_wav.exists() and raw_wav.stat().st_size > 200:
                            return {
                                "ok": True,
                                "raw_path": raw_wav,
                                "already_calibrated": False,
                                "speaker_used": f"pico2wave({pv})",
                                "language_label": lang_code,
                                "extra_meta": {"source": "system_os_pico2wave"},
                            }
                    except Exception as exc:
                        return {"ok": False, "error": "system_os_pico_failed", "detail": str(exc)}

        return {"ok": False, "error": "system_os_unavailable", "detail": "No native OS speech synthesizer found (install espeak-ng on Linux or edge-tts)."}

    # ------------------------------------------------------------------
    # Unified Synthesis Entrypoint (with Fallback Chain + Audio Calibration)
    # ------------------------------------------------------------------

    def synthesize(
        self,
        text: str,
        lang_code: str = "en",
        speaker: str = "Aiden",
        target_wpm: float = 125.0,
        slide_code: str = "clip",
        force: bool = False,
        return_base64: bool = True,
        auto_start: bool = False,
        provider_override: str = "",
    ) -> dict[str, Any]:
        clean_text = (text or "").strip()
        if not clean_text:
            raise ValueError("Empty text for TTS synthesis.")

        cfg = self._tts_cfg()
        cal_cfg = self._cal_cfg()
        pref = (provider_override or str(cfg.get("provider") or "auto")).strip().lower()
        providers_to_try = [pref] if (pref != "auto" and pref in VALID_PROVIDERS) else self._resolve_provider_order()

        # Check language guard cleanly when no candidate backend supports this language
        if lang_code not in QWEN3_TTS_LANGUAGES and lang_code not in DEFAULT_EDGE_VOICES and lang_code not in (cfg.get("edge_voices") or {}):
            if "openai_compat" not in providers_to_try or not str(cfg.get("openai_base_url") or "").strip():
                return {
                    "ok": False,
                    "error": "tts_not_supported_for_language",
                    "detail": (
                        f"Language '{lang_code}' is not supported by active local/fallback TTS providers. "
                        f"Supported core TTS languages: {', '.join(sorted(QWEN3_TTS_LANGUAGES))}."
                    ),
                }

        # Cache key includes provider preference + speaker + target_wpm + calibration settings
        cal_sig = f"{cal_cfg.get('backend','auto')}|{cal_cfg.get('enabled',True)}|{cal_cfg.get('loudness_normalize',True)}|{cal_cfg.get('output_format','mp3_64k')}"
        cache_key = hashlib.sha256(
            f"{pref}|{lang_code}|{speaker}|{round(float(target_wpm),1)}|{cal_sig}|{clean_text}".encode("utf-8")
        ).hexdigest()[:18]
        safe_code = re.sub(r"[^A-Za-z0-9_-]", "", slide_code or "clip")[:24] or "clip"
        cache_stem = self.store.tts_cache_dir / f"{safe_code}_{cache_key}"
        for ext in (".mp3", ".wav"):
            cached = cache_stem.with_suffix(ext)
            if not force and cached.exists():
                return self._pack_audio_response(
                    cached,
                    cache_hit=True,
                    lang=QWEN3_TTS_LANGUAGES.get(lang_code, lang_code),
                    lang_code=lang_code,
                    speaker=speaker,
                    target_wpm=target_wpm,
                    provider_used="cache",
                    fallback_used=False,
                    fallback_attempts=[],
                    cal_meta={"calibration_backend_used": "cache"},
                    return_base64=return_base64,
                )

        attempts: list[dict[str, Any]] = []
        with tempfile.TemporaryDirectory(prefix="pfs_tts_") as td:
            tmp_dir = Path(td)
            raw_res: dict[str, Any] | None = None
            used_provider = ""

            for idx, prov in enumerate(providers_to_try):
                if prov == "qwen3_local":
                    r = self._synth_qwen3_local(
                        text=clean_text,
                        lang_code=lang_code,
                        speaker=speaker,
                        target_wpm=target_wpm,
                        slide_code=safe_code,
                        force=force,
                        auto_start=bool(auto_start or cfg.get("auto_spawn", False)),
                        tmp_dir=tmp_dir,
                    )
                elif prov == "kokoro_cpu":
                    r = self._synth_kokoro_cpu(text=clean_text, lang_code=lang_code, tmp_dir=tmp_dir)
                elif prov == "edge_tts":
                    r = self._synth_edge_tts(text=clean_text, lang_code=lang_code, tmp_dir=tmp_dir)
                elif prov == "openai_compat":
                    r = self._synth_openai_compat(text=clean_text, lang_code=lang_code, tmp_dir=tmp_dir)
                elif prov == "system_os":
                    r = self._synth_system_os(text=clean_text, lang_code=lang_code, tmp_dir=tmp_dir)
                else:
                    r = {"ok": False, "error": "unknown_provider", "detail": prov}

                if r.get("ok"):
                    raw_res = r
                    used_provider = prov
                    break
                attempts.append({"provider": prov, "error": r.get("error"), "detail": r.get("detail")})

            if not raw_res:
                # Preserve exact error code if every provider rejected language
                if attempts and all(a.get("error") == "tts_not_supported_for_language" for a in attempts):
                    return {
                        "ok": False,
                        "error": "tts_not_supported_for_language",
                        "detail": attempts[0].get("detail") or f"Language '{lang_code}' unsupported.",
                        "fallback_attempts": attempts,
                    }
                return {
                    "ok": False,
                    "error": "all_tts_providers_unavailable",
                    "detail": "; ".join(f"{a['provider']}: {a.get('detail') or a.get('error')}" for a in attempts),
                    "fallback_attempts": attempts,
                }

            cal_meta = calibrate_and_encode(
                Path(raw_res["raw_path"]),
                cache_stem,
                text=clean_text,
                lang_code=lang_code,
                target_wpm=target_wpm,
                calibration_cfg=cal_cfg,
                already_calibrated=bool(raw_res.get("already_calibrated", False)),
            )

        out = self._pack_audio_response(
            Path(cal_meta["output_path"]),
            cache_hit=False,
            lang=str(raw_res.get("language_label") or lang_code),
            lang_code=lang_code,
            speaker=str(raw_res.get("speaker_used") or speaker),
            target_wpm=target_wpm,
            provider_used=used_provider,
            fallback_used=len(attempts) > 0,
            fallback_attempts=attempts,
            cal_meta=cal_meta,
            return_base64=return_base64,
        )
        for k, v in (raw_res.get("extra_meta") or {}).items():
            if v is not None:
                out[k] = v
        return out

    @staticmethod
    def _pack_audio_response(
        audio_path: Path,
        *,
        cache_hit: bool,
        lang: str,
        lang_code: str,
        speaker: str,
        target_wpm: float,
        provider_used: str,
        fallback_used: bool,
        fallback_attempts: list[dict[str, Any]],
        cal_meta: dict[str, Any],
        return_base64: bool,
    ) -> dict[str, Any]:
        mime = "audio/mpeg" if audio_path.suffix.lower() == ".mp3" else "audio/wav"
        raw = audio_path.read_bytes()
        out: dict[str, Any] = {
            "ok": True,
            "cache_hit": cache_hit,
            "provider_used": provider_used,
            "fallback_used": fallback_used,
            "fallback_attempts": fallback_attempts,
            "audio_path": str(audio_path),
            "filename": audio_path.name,
            "mime_type": mime,
            "size_bytes": len(raw),
            "language": lang,
            "lang_code": lang_code,
            "speaker": speaker,
            "target_wpm": target_wpm,
            "duration_sec": cal_meta.get("duration_sec"),
            "raw_duration_sec": cal_meta.get("raw_duration_sec"),
            "actual_wpm": cal_meta.get("actual_wpm"),
            "tempo_ratio": cal_meta.get("tempo_ratio"),
            "calibration_backend_used": cal_meta.get("calibration_backend_used"),
            "loudness_normalized": cal_meta.get("loudness_normalized"),
        }
        if return_base64 and len(raw) <= 680 * 1024:
            out["audio_base64"] = base64.b64encode(raw).decode("ascii")
        elif return_base64:
            out["audio_base64_omitted"] = "exceeds_inline_limit_use_local_url_or_sentence_chunk"
        return out
