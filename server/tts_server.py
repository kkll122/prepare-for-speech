# -*- coding: utf-8 -*-
"""Portable On-Demand Local Qwen3-TTS FastAPI Server (Bundled with Prepare for Speech).

Features:
- Supports all 10 native Qwen3-TTS languages & 9 preset speakers.
- Zero hardcoded personal paths; configurable via CLI flags or environment variables:
    --host / PREPARE_FOR_SPEECH_TTS_HOST (default: 127.0.0.1)
    --port / PREPARE_FOR_SPEECH_TTS_PORT (default: 5055)
    --model-path / PREPARE_FOR_SPEECH_TTS_MODEL (default: Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice)
    --device / PREPARE_FOR_SPEECH_TTS_DEVICE (default: auto)
    --idle-unload-sec / PREPARE_FOR_SPEECH_TTS_IDLE_SEC (default: 300)
- Lazy GPU loading, single-inference lock, VRAM safety check, chunk-level disk caching,
  and automatic idle VRAM unload.
"""
from __future__ import annotations

import argparse
import gc
import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

LOOPBACK_ORIGIN_RE = re.compile(r"^https?://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?$", re.IGNORECASE)
ALLOWED_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]", "testserver"}


def _extract_host_without_port(host_header: str) -> str:
    h = (host_header or "").strip().lower()
    if h.startswith("["):
        end = h.find("]")
        return h[: end + 1] if end != -1 else h
    return h.split(":", 1)[0]

from core.audio_calibrator import normalize_text_for_tts
from core.state_store import resolve_data_dir

SUPPORTED_LANGUAGES = {
    "English",
    "Chinese",
    "Japanese",
    "Korean",
    "German",
    "French",
    "Russian",
    "Portuguese",
    "Spanish",
    "Italian",
}

SPEAKERS = [
    {"id": "Aiden", "label": "Aiden (美式学术男声 · 默认)", "lang": "English"},
    {"id": "Ryan", "label": "Ryan (清晰英文男声)", "lang": "English"},
    {"id": "Serena", "label": "Serena (中英双语女声)", "lang": "English"},
    {"id": "Vivian", "label": "Vivian (中英双语女声)", "lang": "English"},
    {"id": "Uncle_Fu", "label": "Uncle_Fu (沉稳中文男声)", "lang": "Chinese"},
    {"id": "Ono_Anna", "label": "Ono_Anna (日语女声)", "lang": "Japanese"},
    {"id": "Sohee", "label": "Sohee (韩语女声)", "lang": "Korean"},
    {"id": "Eric", "label": "Eric (四川话男声)", "lang": "Chinese"},
    {"id": "Dylan", "label": "Dylan (北京话男声)", "lang": "Chinese"},
]
VALID_SPEAKER_IDS = {s["id"] for s in SPEAKERS}

DEFAULT_INSTRUCTS = {
    "English": (
        "Clear, articulate academic speaker giving a presentation at a steady, "
        "unhurried pace of 125 words per minute, crisp pronunciation, calm authority"
    ),
    "Chinese": "清晰沉稳的学术报告语调，吐字准确，语速适中自然",
}
DEFAULT_GENERIC_INSTRUCT = "Clear, articulate presentation voice at a steady, natural pace."
MAX_BATCH_SIZE = 4
MAX_TEXT_CHARS = 8000


def _split_chunks(text: str, language: str) -> list[str]:
    cleaned = normalize_text_for_tts(text, "zh" if language == "Chinese" else "en")
    if not cleaned:
        return []
    if language in ("Chinese", "Japanese"):
        if len(cleaned) <= 120:
            return [cleaned]
        sents = re.split(r"(?<=[。！？；])", cleaned)
        chunks, cur = [], ""
        for s in sents:
            s = s.strip()
            if not s:
                continue
            if cur and len(cur) + len(s) > 120:
                chunks.append(cur)
                cur = s
            else:
                cur += s
        if cur:
            chunks.append(cur)
        return chunks or [cleaned]

    words = cleaned.split()
    if len(words) <= 58:
        return [cleaned]
    sents = re.split(r"(?<=[.!?])\s+(?=[A-Z\"'])", cleaned)
    chunks, cur_l, cur_w = [], [], 0
    for s in sents:
        w = len(s.split())
        if cur_l and cur_w + w > 58:
            chunks.append(" ".join(cur_l))
            cur_l, cur_w = [s], w
        else:
            cur_l.append(s)
            cur_w += w
    if cur_l:
        chunks.append(" ".join(cur_l))
    return chunks or [cleaned]


class Qwen3TtsManager:
    def __init__(self, model_path: str, device: str, idle_unload_sec: int, cache_dir: Path) -> None:
        self.model_path = model_path or "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice"
        self.device_pref = device or "auto"
        self.idle_unload_sec = max(30, int(idle_unload_sec))
        self.cache_dir = cache_dir
        self.chunk_cache_dir = cache_dir / "chunks"
        self.slide_cache_dir = cache_dir / "slides"
        self.chunk_cache_dir.mkdir(parents=True, exist_ok=True)
        self.slide_cache_dir.mkdir(parents=True, exist_ok=True)

        self._lock = threading.Lock()
        self._model = None
        self._loaded_at: Optional[float] = None
        self._last_used_at: Optional[float] = None
        self._busy = False
        self._busy_label = ""
        self._stop_event = threading.Event()
        self._watchdog = threading.Thread(target=self._idle_loop, daemon=True)
        self._watchdog.start()

    def _idle_loop(self) -> None:
        while not self._stop_event.wait(15.0):
            if self._model is not None and not self._busy and self._last_used_at is not None:
                if time.time() - self._last_used_at >= self.idle_unload_sec:
                    self.unload()

    def _gpu_info(self) -> dict:
        try:
            import torch

            if torch.cuda.is_available():
                dev_idx = 0
                if self.device_pref.startswith("cuda:"):
                    try:
                        dev_idx = int(self.device_pref.split(":", 1)[1])
                    except ValueError:
                        dev_idx = 0
                free_b, total_b = torch.cuda.mem_get_info(dev_idx)
                alloc_b = torch.cuda.memory_allocated(dev_idx)
                return {
                    "cuda_available": True,
                    "mps_available": False,
                    "device": torch.cuda.get_device_name(dev_idx),
                    "vram_allocated_gb": round(alloc_b / (1024 ** 3), 2),
                    "vram_free_gb": round(free_b / (1024 ** 3), 2),
                    "vram_total_gb": round(total_b / (1024 ** 3), 2),
                }
            mps_ok = bool(getattr(torch.backends, "mps", None) and torch.backends.mps.is_available())
            if mps_ok:
                return {
                    "cuda_available": False,
                    "mps_available": True,
                    "device": "Apple Silicon MPS",
                    "vram_allocated_gb": 0.0,
                    "vram_free_gb": 0.0,
                    "vram_total_gb": 0.0,
                }
            return {
                "cuda_available": False,
                "mps_available": False,
                "device": "cpu",
                "vram_allocated_gb": 0.0,
                "vram_free_gb": 0.0,
                "vram_total_gb": 0.0,
            }
        except Exception:
            return {
                "cuda_available": False,
                "mps_available": False,
                "device": "unknown",
                "vram_allocated_gb": 0.0,
                "vram_free_gb": 0.0,
                "vram_total_gb": 0.0,
            }

    def status(self) -> dict:
        gpu = self._gpu_info()
        idle_remaining = None
        if self._model is not None and self._last_used_at is not None:
            idle_remaining = max(0, int(round(self.idle_unload_sec - (time.time() - self._last_used_at))))
        is_local_path = Path(self.model_path).exists()
        return {
            "ok": True,
            "server_kind": "bundled_qwen3_tts",
            "model_name": Path(self.model_path).name if is_local_path else self.model_path,
            "model_path": self.model_path,
            "model_exists_locally": is_local_path,
            "model_loaded": self._model is not None,
            "busy": self._busy,
            "busy_label": self._busy_label,
            "idle_unload_sec": self.idle_unload_sec,
            "idle_remaining_sec": idle_remaining,
            "gpu": gpu,
            "speakers": SPEAKERS,
            "supported_languages": sorted(SUPPORTED_LANGUAGES),
            "default_speaker": "Aiden",
            "default_wpm": 125,
        }

    def _ensure_loaded_locked(self) -> None:
        if self._model is not None:
            return
        import torch
        from qwen_tts import Qwen3TTSModel

        pref = (self.device_pref or "auto").strip().lower()
        use_cuda = pref not in ("cpu", "mps") and torch.cuda.is_available()
        mps_avail = bool(getattr(torch.backends, "mps", None) and torch.backends.mps.is_available())
        use_mps = (not use_cuda) and pref in ("auto", "mps") and mps_avail

        if use_cuda:
            device_map = pref if pref.startswith("cuda") else "cuda:0"
            dev_idx = 0
            if device_map.startswith("cuda:"):
                try:
                    dev_idx = int(device_map.split(":", 1)[1])
                except ValueError:
                    dev_idx = 0
            free_b, _ = torch.cuda.mem_get_info(dev_idx)
            if free_b < 4.5 * (1024 ** 3):
                raise RuntimeError(
                    f"Insufficient free VRAM ({free_b / 1024**3:.2f} GB < 4.5 GB required). Close heavy GPU jobs first."
                )
            load_dtype = torch.bfloat16
        elif use_mps:
            device_map = "mps"
            load_dtype = torch.float16
        else:
            device_map = "cpu"
            load_dtype = torch.float32

        t0 = time.perf_counter()
        self._model = Qwen3TTSModel.from_pretrained(
            self.model_path,
            device_map=device_map,
            dtype=load_dtype,
            attn_implementation="sdpa",
        )
        self._loaded_at = time.time()
        print(f"[prepare-for-speech-tts] Loaded {self.model_path} on {device_map} in {time.perf_counter() - t0:.2f}s", flush=True)

    def unload(self) -> dict:
        with self._lock:
            if self._busy:
                return {"unloaded": False, "reason": "busy"}
            if self._model is not None:
                del self._model
                self._model = None
                self._loaded_at = None
                self._last_used_at = None
                gc.collect()
                try:
                    import torch

                    if torch.cuda.is_available():
                        torch.cuda.empty_cache()
                    elif getattr(torch.backends, "mps", None) and torch.backends.mps.is_available() and hasattr(torch, "mps"):
                        torch.mps.empty_cache()
                except Exception:
                    pass
                return {"unloaded": True, "gpu": self._gpu_info()}
            return {"unloaded": False, "reason": "not_loaded", "gpu": self._gpu_info()}

    def synthesize(
        self,
        slide_code: str,
        text: str,
        language: str = "English",
        speaker: str = "Aiden",
        target_wpm: float = 125.0,
        force: bool = False,
    ) -> dict:
        if speaker not in VALID_SPEAKER_IDS:
            raise HTTPException(status_code=400, detail=f"Unsupported speaker: {speaker}")
        if language not in SUPPORTED_LANGUAGES:
            raise HTTPException(status_code=400, detail=f"Unsupported language: {language}")
        if not text or not text.strip():
            raise HTTPException(status_code=400, detail="Empty speech text.")
        if len(text) > MAX_TEXT_CHARS:
            raise HTTPException(status_code=400, detail=f"Text too long ({len(text)} > {MAX_TEXT_CHARS} chars).")

        chunks = _split_chunks(text, language=language)
        if not chunks:
            raise HTTPException(status_code=400, detail="No speakable text after cleaning.")

        digest = hashlib.sha256(
            json.dumps({"chunks": chunks, "language": language, "speaker": speaker}, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()[:16]
        safe_code = re.sub(r"[^A-Za-z0-9_-]", "", slide_code or "clip")[:24] or "clip"
        out_wav = self.slide_cache_dir / f"{safe_code}_{speaker}_{digest}.wav"
        out_meta = self.slide_cache_dir / f"{safe_code}_{speaker}_{digest}.json"

        if not force and out_wav.exists() and out_meta.exists():
            meta = json.loads(out_meta.read_text(encoding="utf-8"))
            meta["cache_hit"] = True
            meta["source"] = "server_cache"
            meta["audio_url"] = f"/api/tts/audio/{urllib.parse.quote(out_wav.name)}"
            return meta

        if not self._lock.acquire(blocking=False):
            raise HTTPException(status_code=409, detail=f"TTS model is busy ({self._busy_label}). Please retry shortly.")

        t_start = time.perf_counter()
        try:
            import numpy as np
            import soundfile as sf

            self._busy = True
            self._busy_label = f"{slide_code} ({speaker})"

            chunk_paths: list[Path] = []
            missing_jobs: list[tuple[int, str, Path]] = []
            reused = 0
            for ci, ch in enumerate(chunks):
                ck = hashlib.sha256(f"{language}|{speaker}|{ch}".encode("utf-8")).hexdigest()[:18]
                cp = self.chunk_cache_dir / f"{ck}.wav"
                chunk_paths.append(cp)
                if not force and cp.exists():
                    reused += 1
                else:
                    missing_jobs.append((ci, ch, cp))

            gen_gpu_sec = 0.0
            if missing_jobs:
                self._ensure_loaded_locked()
                instruct = DEFAULT_INSTRUCTS.get(language, DEFAULT_GENERIC_INSTRUCT)
                t_gpu = time.perf_counter()
                for b_start in range(0, len(missing_jobs), MAX_BATCH_SIZE):
                    batch = missing_jobs[b_start : b_start + MAX_BATCH_SIZE]
                    wavs, sr = self._model.generate_custom_voice(
                        text=[x[1] for x in batch],
                        language=[language] * len(batch),
                        speaker=[speaker] * len(batch),
                        instruct=[instruct] * len(batch),
                    )
                    for (_, _, dst), w in zip(batch, wavs):
                        arr = np.asarray(w, dtype=np.float32)
                        if arr.ndim > 1:
                            arr = arr.mean(axis=-1)
                        sf.write(str(dst), arr, sr, subtype="PCM_24")
                gen_gpu_sec = time.perf_counter() - t_gpu
                self._last_used_at = time.time()

            pieces = []
            sr_ref = 24000
            for idx, cp in enumerate(chunk_paths):
                arr, sr_ref = sf.read(str(cp), dtype="float32")
                if arr.ndim > 1:
                    arr = arr.mean(axis=-1)
                pieces.append(arr)
                if idx < len(chunk_paths) - 1:
                    pieces.append(np.zeros(int(round(0.38 * sr_ref)), dtype=np.float32))
            full_audio = np.concatenate(pieces, axis=0)
            sf.write(str(out_wav), full_audio, sr_ref, subtype="PCM_16")
            dur = round(len(full_audio) / float(sr_ref), 2)

            result = {
                "ok": True,
                "slide_code": slide_code,
                "cache_hit": False,
                "source": "live_gpu" if missing_jobs else "chunk_reassembled",
                "audio_url": f"/api/tts/audio/{urllib.parse.quote(out_wav.name)}",
                "filename": out_wav.name,
                "duration_sec": dur,
                "chunks_total": len(chunks),
                "chunks_reused": reused,
                "chunks_generated": len(missing_jobs),
                "gen_sec": round(time.perf_counter() - t_start, 2),
                "gpu_sec": round(gen_gpu_sec, 2),
                "speaker": speaker,
                "language": language,
                "target_wpm": target_wpm,
                "already_calibrated": False,
                "gpu": self._gpu_info(),
            }
            out_meta.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            return result
        finally:
            self._busy = False
            self._busy_label = ""
            self._lock.release()


class SynthesizeRequest(BaseModel):
    slide_code: str = Field(default="clip", max_length=32)
    text: str = Field(..., min_length=1, max_length=MAX_TEXT_CHARS)
    language: str = Field(default="English")
    speaker: str = Field(default="Aiden")
    target_wpm: float = Field(default=125.0, ge=0.0, le=220.0)
    variant: str = Field(default="auto")
    force: bool = Field(default=False)


def create_tts_app(
    model_path: str = "",
    device: str = "auto",
    idle_unload_sec: int = 300,
    cache_dir: Path | None = None,
) -> FastAPI:
    cdir = cache_dir or (resolve_data_dir() / "tts_server_cache")
    mgr = Qwen3TtsManager(model_path=model_path, device=device, idle_unload_sec=idle_unload_sec, cache_dir=cdir)

    app = FastAPI(title="Prepare for Speech — Portable Qwen3-TTS Server", docs_url=None, redoc_url=None)
    allow_lan = os.environ.get("PREPARE_FOR_SPEECH_ALLOW_LAN", "").strip() == "1"
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r".*" if allow_lan else LOOPBACK_ORIGIN_RE.pattern,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type", "Accept"],
    )

    @app.middleware("http")
    async def loopback_security_guard(request: Request, call_next):
        if not allow_lan:
            req_host = _extract_host_without_port(request.headers.get("host", ""))
            if req_host and req_host not in ALLOWED_LOOPBACK_HOSTS:
                return JSONResponse({"ok": False, "error": "forbidden_host_header"}, status_code=403)
            origin = (request.headers.get("origin") or "").strip()
            if origin and not LOOPBACK_ORIGIN_RE.match(origin):
                return JSONResponse({"ok": False, "error": "forbidden_cross_origin"}, status_code=403)
        resp = await call_next(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        return resp

    @app.get("/api/tts/status")
    def api_status():
        return JSONResponse(mgr.status())

    @app.post("/api/tts/synthesize")
    def api_synth(req: SynthesizeRequest):
        return JSONResponse(
            mgr.synthesize(
                slide_code=req.slide_code,
                text=req.text,
                language=req.language,
                speaker=req.speaker,
                target_wpm=req.target_wpm,
                force=req.force,
            )
        )

    @app.post("/api/tts/unload")
    def api_unload():
        return JSONResponse({"ok": True, **mgr.unload()})

    @app.get("/api/tts/audio/{filename}")
    def api_audio(filename: str):
        safe = Path(filename).name
        target = mgr.slide_cache_dir / safe
        if not target.exists() or target.suffix.lower() not in (".wav", ".mp3"):
            raise HTTPException(status_code=404, detail="Audio clip not found.")
        return FileResponse(str(target), media_type="audio/wav", filename=safe)

    return app


def main() -> None:
    ap = argparse.ArgumentParser(description="Prepare for Speech Portable Qwen3-TTS Server")
    ap.add_argument("--host", default=os.environ.get("PREPARE_FOR_SPEECH_TTS_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("PREPARE_FOR_SPEECH_TTS_PORT", "5055")))
    ap.add_argument(
        "--model-path",
        default=os.environ.get("PREPARE_FOR_SPEECH_TTS_MODEL", "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice"),
    )
    ap.add_argument("--device", default=os.environ.get("PREPARE_FOR_SPEECH_TTS_DEVICE", "auto"))
    ap.add_argument("--idle-unload-sec", type=int, default=int(os.environ.get("PREPARE_FOR_SPEECH_TTS_IDLE_SEC", "300")))
    ap.add_argument("--cache-dir", default=None)
    args = ap.parse_args()

    app = create_tts_app(
        model_path=args.model_path,
        device=args.device,
        idle_unload_sec=args.idle_unload_sec,
        cache_dir=Path(args.cache_dir) if args.cache_dir else None,
    )
    print(f"[prepare-for-speech-tts] Listening on http://{args.host}:{args.port} (model={args.model_path})", flush=True)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
