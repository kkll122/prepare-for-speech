# -*- coding: utf-8 -*-
"""DIY Audio Speed Calibration, Loudness Normalization & Format Encoding Engine.

Supports graceful fallback chain without requiring extra binary Python extensions:
1. `ffmpeg_rubberband` — Formant-preserved pitch-accurate time-stretching (best for human speech)
2. `ffmpeg_atempo`     — Standard FFmpeg tempo filter (works on minimal FFmpeg builds without librubberband)
3. `none`              — Bypass tempo stretching cleanly (honest degradation when FFmpeg is absent or disabled)
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import wave
from pathlib import Path
from typing import Any

from .state_store import subprocess_no_window_kwargs

WORD_RE = re.compile(r"[A-Za-z0-9]+(?:['’-][A-Za-z0-9]+)*")


def count_en_words(text: str) -> int:
    return len(WORD_RE.findall(text or ""))


def normalize_text_for_tts(raw: str, lang_code: str = "en") -> str:
    """Clean markdown formatting and common technical symbols so any TTS engine reads naturally."""
    s = (raw or "").strip()
    s = re.sub(r"`([^`]*)`", r"\1", s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"\1", s)
    s = re.sub(r"\*([^*]+)\*", r"\1", s)
    s = re.sub(r"^\s*[-•]\s+", "", s, flags=re.MULTILINE)
    s = s.replace("“", '"').replace("”", '"').replace("’", "'").replace("‘", "'")
    if lang_code.lower().startswith("en"):
        replacements = [
            (r"§(\d+(?:\.\d+)*)", r"Section \1"),
            (r"\s*→\s*", ", to "),
            (r"\b(\d+)×", r"\1 times"),
            (r"(\d+(?:\.\d+)?)–(\d+(?:\.\d+)?)", r"\1 to \2"),
            (r"\+(\d+(?:\.\d+)?)", r"plus \1"),
            (r">(\d[\d,\.]*)", r"over \1"),
            (r"<(\d[\d,\.]*)", r"under \1"),
            (r"~(\d[\d,\.]*%?)", r"about \1"),
        ]
        for pat, rep in replacements:
            s = re.sub(pat, rep, s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def resolve_ffmpeg(custom_path: str = "") -> str | None:
    if custom_path and str(custom_path).strip():
        p = Path(str(custom_path).strip()).expanduser()
        if p.is_file():
            return str(p)
        found = shutil.which(str(custom_path).strip())
        if found:
            return found
    found = shutil.which("ffmpeg")
    if found:
        return found
    # GUI hosts on macOS/Linux often inherit minimal PATH without Homebrew/local bins
    if sys.platform == "darwin":
        for cand in (Path("/opt/homebrew/bin/ffmpeg"), Path("/usr/local/bin/ffmpeg")):
            if cand.is_file():
                return str(cand)
    elif os.name != "nt":
        for cand in (Path("/usr/bin/ffmpeg"), Path("/usr/local/bin/ffmpeg"), Path("/snap/bin/ffmpeg")):
            if cand.is_file():
                return str(cand)
    return None


def resolve_ffprobe(ffmpeg_exe: str | None) -> str | None:
    if ffmpeg_exe:
        cand = Path(ffmpeg_exe).with_name("ffprobe.exe" if os.name == "nt" else "ffprobe")
        if cand.is_file():
            return str(cand)
    found = shutil.which("ffprobe")
    if found:
        return found
    if sys.platform == "darwin":
        for cand in (Path("/opt/homebrew/bin/ffprobe"), Path("/usr/local/bin/ffprobe")):
            if cand.is_file():
                return str(cand)
    elif os.name != "nt":
        for cand in (Path("/usr/bin/ffprobe"), Path("/usr/local/bin/ffprobe")):
            if cand.is_file():
                return str(cand)
    return None


def probe_calibration_capabilities(ffmpeg_path: str = "") -> dict[str, Any]:
    """Probe local FFmpeg / rubberband / atempo / loudnorm / libmp3lame availability honestly."""
    ff = resolve_ffmpeg(ffmpeg_path)
    fp = resolve_ffprobe(ff)
    has_rubberband = False
    has_atempo = False
    has_loudnorm = False
    has_mp3 = False
    version_line = ""

    if ff:
        try:
            ver = subprocess.run([ff, "-version"], capture_output=True, text=True, timeout=8, **subprocess_no_window_kwargs())
            if ver.returncode == 0 and ver.stdout:
                version_line = ver.stdout.splitlines()[0].strip()
        except Exception:
            pass
        try:
            flt = subprocess.run([ff, "-hide_banner", "-filters"], capture_output=True, text=True, timeout=8, **subprocess_no_window_kwargs())
            txt = (flt.stdout or "") + "\n" + (flt.stderr or "")
            has_rubberband = bool(re.search(r"\brubberband\b", txt))
            has_atempo = bool(re.search(r"\batempo\b", txt))
            has_loudnorm = bool(re.search(r"\bloudnorm\b", txt))
        except Exception:
            pass
        try:
            enc = subprocess.run([ff, "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=8, **subprocess_no_window_kwargs())
            txt = (enc.stdout or "") + "\n" + (enc.stderr or "")
            has_mp3 = bool(re.search(r"\blibmp3lame\b", txt))
        except Exception:
            pass

    if has_rubberband:
        recommended = "ffmpeg_rubberband"
    elif has_atempo:
        recommended = "ffmpeg_atempo"
    else:
        recommended = "none"

    return {
        "ffmpeg_available": bool(ff),
        "ffmpeg_path": ff or "",
        "ffprobe_path": fp or "",
        "ffmpeg_version": version_line,
        "rubberband_available": has_rubberband,
        "atempo_available": has_atempo,
        "loudnorm_available": has_loudnorm,
        "mp3_encoder_available": has_mp3,
        "recommended_backend": recommended,
        "available_backends": [
            b
            for b, ok in (
                ("ffmpeg_rubberband", has_rubberband),
                ("ffmpeg_atempo", has_atempo),
                ("none", True),
            )
            if ok
        ],
    }


def measure_audio_duration(audio_path: Path, ffmpeg_exe: str | None = None) -> float | None:
    """Measure audio duration (seconds) using stdlib wave (for WAV) or ffprobe (for MP3/WAV/OGG)."""
    if audio_path.suffix.lower() == ".wav":
        try:
            with wave.open(str(audio_path), "rb") as wf:
                frames = wf.getnframes()
                rate = wf.getframerate()
                if rate > 0:
                    return float(frames) / float(rate)
        except Exception:
            pass

    fp = resolve_ffprobe(ffmpeg_exe)
    if fp:
        try:
            res = subprocess.run(
                [fp, "-v", "error", "-show_entries", "format=duration", "-of", "json", str(audio_path)],
                capture_output=True,
                text=True,
                timeout=15,
                **subprocess_no_window_kwargs(),
            )
            if res.returncode == 0 and res.stdout.strip():
                data = json.loads(res.stdout)
                dur = float((data.get("format") or {}).get("duration") or 0.0)
                if dur > 0:
                    return dur
        except Exception:
            pass
    return None


def _build_atempo_chain(tempo: float) -> str:
    """Build chained ffmpeg atempo filter string safely supporting any positive factor."""
    factors: list[float] = []
    cur = float(tempo)
    while cur < 0.5:
        factors.append(0.5)
        cur /= 0.5
    while cur > 2.0:
        factors.append(2.0)
        cur /= 2.0
    factors.append(cur)
    return ",".join(f"atempo={f:.6f}" for f in factors)


def calibrate_and_encode(
    input_path: Path,
    output_stem: Path,
    *,
    text: str = "",
    lang_code: str = "en",
    target_wpm: float = 0.0,
    calibration_cfg: dict[str, Any] | None = None,
    already_calibrated: bool = False,
) -> dict[str, Any]:
    """Run optional WPM speed calibration, loudness normalization, and output format encoding.

    Returns dict with `output_path`, `calibration_backend_used`, `raw_duration_sec`,
    `duration_sec`, `tempo_ratio`, `actual_wpm`, `loudness_normalized`, `output_format`.
    """
    cfg = dict(calibration_cfg or {})
    req_backend = str(cfg.get("backend") or "auto").strip().lower()
    ffmpeg_custom = str(cfg.get("ffmpeg_path") or "").strip()
    enabled = bool(cfg.get("enabled", True))
    min_tempo = max(0.5, min(1.0, float(cfg.get("min_tempo", 0.78))))
    max_tempo = max(1.0, min(2.0, float(cfg.get("max_tempo", 1.22))))
    loudness_norm = bool(cfg.get("loudness_normalize", True))
    target_lufs = max(-30.0, min(-10.0, float(cfg.get("target_lufs", -18.0))))
    out_fmt = str(cfg.get("output_format") or "mp3_64k").strip().lower()

    caps = probe_calibration_capabilities(ffmpeg_custom)
    ff = caps["ffmpeg_path"] or None
    raw_dur = measure_audio_duration(input_path, ff)

    # Determine tempo ratio for English speech when WPM calibration is active
    words = count_en_words(text) if lang_code.lower().startswith("en") else 0
    tempo = 1.0
    should_stretch = (
        enabled
        and not already_calibrated
        and req_backend != "none"
        and words >= 3
        and float(target_wpm or 0.0) > 0
        and raw_dur is not None
        and raw_dur > 0.35
    )
    if should_stretch:
        target_dur = words / float(target_wpm) * 60.0
        raw_tempo = raw_dur / max(0.3, target_dur)
        tempo = max(min_tempo, min(max_tempo, raw_tempo))
        if abs(tempo - 1.0) < 0.015:
            tempo = 1.0

    # Resolve effective calibration backend
    backend_used = "none"
    if not enabled or req_backend == "none" or not ff:
        backend_used = "none"
    elif req_backend == "ffmpeg_rubberband":
        backend_used = "ffmpeg_rubberband" if caps["rubberband_available"] else ("ffmpeg_atempo" if caps["atempo_available"] else "none")
    elif req_backend == "ffmpeg_atempo":
        backend_used = "ffmpeg_atempo" if caps["atempo_available"] else "none"
    else:  # auto
        backend_used = caps["recommended_backend"]

    want_mp3 = out_fmt in ("mp3_64k", "mp3_128k") and caps["mp3_encoder_available"]
    mp3_bitrate = "128k" if out_fmt == "mp3_128k" else "64k"
    final_ext = ".mp3" if want_mp3 else ".wav"
    out_path = output_stem.with_suffix(final_ext)

    filters: list[str] = []
    if abs(tempo - 1.0) >= 0.015 and backend_used != "none":
        if backend_used == "ffmpeg_rubberband":
            filters.append(f"rubberband=tempo={tempo:.6f}:formant=preserved:pitchq=quality:transients=smooth")
        elif backend_used == "ffmpeg_atempo":
            filters.append(_build_atempo_chain(tempo))
    else:
        if already_calibrated:
            backend_used = "upstream_server"
        elif abs(tempo - 1.0) < 0.015:
            tempo = 1.0

    applied_loudnorm = False
    if loudness_norm and ff and caps["loudnorm_available"]:
        filters.append(f"loudnorm=I={target_lufs:.1f}:TP=-1.5:LRA=11")
        applied_loudnorm = True

    # If FFmpeg is available and we need filtering or format conversion, run a single clean pass
    need_ffmpeg = bool(ff and (filters or input_path.suffix.lower() != final_ext or input_path.resolve() != out_path.resolve()))
    if need_ffmpeg and ff:
        with tempfile.TemporaryDirectory(prefix="pfs_cal_") as td:
            tmp_out = Path(td) / f"calibrated{final_ext}"
            cmd = [ff, "-y", "-hide_banner", "-loglevel", "error", "-i", str(input_path)]
            if filters:
                cmd += ["-af", ",".join(filters)]
            cmd += ["-ac", "1", "-ar", "24000"]
            if want_mp3:
                cmd += ["-codec:a", "libmp3lame", "-b:a", mp3_bitrate]
            else:
                cmd += ["-codec:a", "pcm_s16le"]
            cmd.append(str(tmp_out))

            res = subprocess.run(cmd, capture_output=True, text=True, timeout=90, **subprocess_no_window_kwargs())
            if res.returncode != 0 and backend_used == "ffmpeg_rubberband" and caps["atempo_available"]:
                # Automatic graceful fallback from rubberband to atempo if rubberband fails on a clip
                backend_used = "ffmpeg_atempo"
                fallback_filters = [_build_atempo_chain(tempo)] if abs(tempo - 1.0) >= 0.015 else []
                if applied_loudnorm:
                    fallback_filters.append(f"loudnorm=I={target_lufs:.1f}:TP=-1.5:LRA=11")
                cmd2 = [ff, "-y", "-hide_banner", "-loglevel", "error", "-i", str(input_path)]
                if fallback_filters:
                    cmd2 += ["-af", ",".join(fallback_filters)]
                cmd2 += ["-ac", "1", "-ar", "24000"]
                cmd2 += (["-codec:a", "libmp3lame", "-b:a", mp3_bitrate] if want_mp3 else ["-codec:a", "pcm_s16le"])
                cmd2.append(str(tmp_out))
                res = subprocess.run(cmd2, capture_output=True, text=True, timeout=90, **subprocess_no_window_kwargs())

            if res.returncode == 0 and tmp_out.exists() and tmp_out.stat().st_size > 200:
                out_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(tmp_out, out_path)
            else:
                # Honest passthrough fallback
                backend_used = "none"
                applied_loudnorm = False
                tempo = 1.0
                out_path = output_stem.with_suffix(input_path.suffix)
                if input_path.resolve() != out_path.resolve():
                    shutil.copy2(input_path, out_path)
    else:
        backend_used = "upstream_server" if already_calibrated else "none"
        applied_loudnorm = False
        tempo = 1.0
        out_path = output_stem.with_suffix(input_path.suffix)
        if input_path.resolve() != out_path.resolve():
            out_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(input_path, out_path)

    final_dur = measure_audio_duration(out_path, ff) or raw_dur
    actual_wpm = round(words / max(0.3, final_dur) * 60.0, 1) if (words > 0 and final_dur and final_dur > 0) else None
    return {
        "output_path": out_path,
        "calibration_backend_used": backend_used,
        "raw_duration_sec": round(raw_dur, 2) if raw_dur is not None else None,
        "duration_sec": round(final_dur, 2) if final_dur is not None else None,
        "tempo_ratio": round(tempo, 3),
        "actual_wpm": actual_wpm,
        "loudness_normalized": applied_loudnorm,
        "output_format": out_path.suffix.lstrip("."),
    }
