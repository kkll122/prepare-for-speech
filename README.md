# Prepare for Speech (`prepare-for-speech`)

[![CI](https://github.com/kkll122/prepare-for-speech/actions/workflows/ci.yml/badge.svg)](https://github.com/kkll122/prepare-for-speech/actions/workflows/ci.yml)
[![Pre-release](https://img.shields.io/badge/pre--release-v0.2.0--beta.3-2563eb)](https://github.com/kkll122/prepare-for-speech/releases/tag/v0.2.0-beta.3)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776ab)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/License-MIT-059669.svg)](LICENSE)

Cross-host MCP App & side-pane workbench that turns any PowerPoint (`.pptx`) deck into a bilingual speaking, vocabulary, printable-handout, and shadowing rehearsal studio — **strictly read-only** on your source `.pptx`.

> **Latest Pre-release**: [`v0.2.0-beta.3` (`0.2.0b3`)](https://github.com/kkll122/prepare-for-speech/releases/tag/v0.2.0-beta.3) · [All Releases](https://github.com/kkll122/prepare-for-speech/releases) · [Changelog](CHANGELOG.md)

<p align="center">
  <img src="docs/demo.gif" alt="Prepare for Speech interactive demo: read-only PPTX workbench, zero-token offline dictionary, plugin hub, auto-save & lossless incremental PPTX sync, dark mode, and printable PDF export" width="920" />
</p>

## Highlights

- **Deterministic PPTX Hard-Parse & Incremental Sync (Read-Only)**: Extracts titles, text frames, tables, and speaker notes via `python-pptx`; renders 16:9 previews via PowerPoint COM (Windows) or isolated-profile LibreOffice + PyMuPDF (Windows / macOS / Linux), honestly degrading to `not_available` if no renderer is installed. Includes **5-minute auto-save** (scripts + unfamiliar/familiar vocab), save-first lightweight external `.pptx` diff detection, a non-intrusive bottom-right update prompt (`检测 PPT` / `↻`), and lossless incremental syncing that preserves polished scripts and remaps shifted vocab slide indices.
- **Updatable Translation Model Cards (`model_card_v1`)**: Works with local OpenAI-compatible servers (e.g., LM Studio `HY-MT1.5`), commercial BYOK APIs (env-var names only — plaintext keys rejected), or direct agent-powered drafting & **Deep Polish** (`±1` adjacent slide images + `±5` slides narrative context).
- **Multi-Backend TTS with Graceful Fallbacks**:
  1. `qwen3_local` — High-fidelity local GPU/MPS synthesis (`Qwen3-TTS-12Hz-1.7B-CustomVoice`, bundled server in `server/tts_server.py`, CUDA / Apple Silicon MPS / CPU).
  2. `kokoro_cpu` — Offline CPU 82M lightweight fallback (`kokoro-onnx`, zero GPU required).
  3. `edge_tts` — Zero-GPU free cloud neural voices (`pip install edge-tts`).
  4. `openai_compat` — Any OpenAI `/v1/audio/speech` compatible cloud or self-hosted endpoint (BYOK via `openai_api_key_env`).
  5. `system_os` — Zero-dependency OS native voice fallback (Windows SAPI5 / macOS `say` / Linux `espeak-ng` & `espeak` & `pico2wave`).
- **Audio Tempo & Loudness Calibration**: Auto-selects `ffmpeg rubberband` (formant-preserved WPM calibration) → `ffmpeg atempo` → `none`, plus EBU R128 loudness normalization.
- **Zero-Token Offline English-Chinese Dictionary + Pluggable Lexicons**: Ships a compact MIT-licensed offline dictionary subset (`lexicons/ecdict_core.tsv.gz`, ~149.7k headwords + ~12.1k lemma links from `skywind3000/ECDICT`) for instant click-to-lookup with IPA, POS, and Chinese glosses — saving LLM tokens for truly unknown jargon. Swappable anytime via `<data-dir>/lexicons/offline_dict.tsv.gz` or `ecdict.csv`.
- **Pluginized 5-Slot Hub & Guided Hot-Model Modals**: Unifies TTS, translation, audio calibration, offline dictionary, and slide renderer under one declarative plugin registry (extensible via `<data-dir>/plugins/*.plugin.json`). Clicking Speak, Local Translate, or Export without a loaded hot model or imported deck pops an actionable selector/guidance dialog with one-click fallback switching, live hot-model binding, or copyable install commands.
- **Language-Aware Printable PDF Export**: Generates paginated `bilingual_handout` (A4 landscape) or continuous `single_lang` (A4 portrait) PDFs using headless Edge / Chrome / Chromium across Windows, macOS, and Linux, with bolded vocabulary and shaded math/parameter minimal units.
- **Tech-Minimalist Responsive UI**: Flattened wide-screen workbench (`≥1120px`) + compact side-pane layout (`520px`) with one-click Light/Dark (`◐`) theme toggle and debounced click-in / repeat-familiar / double-click-out word & sentence gestures.
- **Advanced DIY Mode**: Toggle **Advanced Config Mode** in the settings drawer (or via `configure_studio_backend`) to customize local ports, TTS provider & fallback order, custom endpoints/voices/paths, and audio calibration parameters.

## Cross-OS Compatibility Matrix

| Capability | Windows (10/11) | macOS (Intel / Apple Silicon) | Linux (Ubuntu / Debian / Arch / Container) |
| :--- | :--- | :--- | :--- |
| **Core MCP / Web / CLI & PPTX Hard-Parse** | Native | Native | Native |
| **Slide Preview Rendering** | PowerPoint COM or LibreOffice + PyMuPDF | LibreOffice + PyMuPDF (`/Applications` / Homebrew) | LibreOffice + PyMuPDF (`/usr/bin` / Snap) |
| **Printable PDF Export** | Headless Edge / Chrome | Headless Chrome / Edge / Chromium / Brave | Headless Chrome / Chromium / Edge (auto `--no-sandbox` retry) |
| **Local GPU / Accelerator TTS (`qwen3_local`)** | NVIDIA CUDA / CPU | Apple Silicon MPS / CPU | NVIDIA CUDA / CPU |
| **Zero-GPU TTS Fallbacks** | `kokoro_cpu` / `edge_tts` / `openai_compat` / SAPI5 | `kokoro_cpu` / `edge_tts` / `openai_compat` / `say` (WAV) | `kokoro_cpu` / `edge_tts` / `openai_compat` / `espeak-ng` |
| **Audio Speed & Loudness Calibration** | FFmpeg (`rubberband` → `atempo` → `none`) | FFmpeg (auto-detects `/opt/homebrew/bin`) | FFmpeg (`rubberband` → `atempo` → `none`) |
| **Cross-Process Rate Limiter Lock** | `msvcrt.locking` | `fcntl.flock` | `fcntl.flock` |
| **Persistent User Data Dir** | `%LOCALAPPDATA%\prepare-for-speech\` | `~/Library/Application Support/prepare-for-speech/` | `${XDG_DATA_HOME:-~/.local/share}/prepare-for-speech/` |

## Supported Agent Hosts (4 Native Adapters)

| Host | Adapter Location | Side-Pane Surface | Install Command |
| :--- | :--- | :--- | :--- |
| **Antigravity** | `adapters/antigravity/` | Native MCP App (`aux_pane` + `global`) | `prepare-for-speech-install --target antigravity` |
| **OpenAI Codex** | `adapters/codex/` | Native `.codex-plugin` + MCP Apps side tab | `prepare-for-speech-install --target codex` |
| **ZCode (`Z.ai`)** | `adapters/zcode/plugins/` | Native `.zcode-plugin` + `ui.surfaces[]` | `prepare-for-speech-install --target zcode` (then paste printed `zcode-marketplace` dir in ZCode UI) |
| **DSH NEXT** | `adapters/dsh/dsh-prepare-for-speech/` | Cordis bundle + `sidebarRight` web panel | `prepare-for-speech-install --target dsh` |

## Quick Install (`v0.2.0-beta.3`)

```bash
# 1. Core install (cross-platform wheel from Releases, Python >= 3.10, zero GPU required)
pip install https://github.com/kkll122/prepare-for-speech/releases/download/v0.2.0-beta.3/prepare_for_speech-0.2.0b3-py3-none-any.whl
# Or from a local source checkout:
# pip install .
# pip install -e .

# Optional lightweight TTS fallbacks (pick any):
pip install ".[tts-edge]"       # Free cloud neural voices (zero GPU)
pip install ".[tts-kokoro]"     # Offline CPU 82M voices (zero GPU)
pip install ".[tts-qwen3]"      # Local CUDA / MPS studio voices

# 2. Install adapters into your detected Agent host(s)
#    (Gracefully skips hosts not present on your machine, e.g. DSH NEXT)
prepare-for-speech-install --target all
# Or pick one host explicitly:
# prepare-for-speech-install --target antigravity | codex | zcode | dsh | build-only
```

## CLI & Standalone Entrypoints

```bash
prepare-for-speech-mcp                         # Start unified MCP + MCP Apps stdio server
prepare-for-speech-web                         # Start standalone local web workbench (default http://127.0.0.1:18560)
prepare-for-speech-tts --port 5055             # Start optional local Qwen3-TTS server (CUDA / MPS / CPU)
prepare-for-speech-cli parse deck.pptx -o out.json
prepare-for-speech-install --target all        # Install/sync host adapters
```

## Shared Persistent Data Directory

- **Windows**: `%LOCALAPPDATA%\prepare-for-speech\`
- **macOS**: `~/Library/Application Support/prepare-for-speech/`
- **Linux**: `${XDG_DATA_HOME:-~/.local/share}/prepare-for-speech/`

Override anytime via `PREPARE_FOR_SPEECH_DATA_DIR`. Custom browser override for PDF export: `PREPARE_FOR_SPEECH_BROWSER_PATH`.

## License & Third-Party Notices

MIT License — see [LICENSE](LICENSE), [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md), and [CHANGELOG.md](CHANGELOG.md).
