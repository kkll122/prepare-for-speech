# Changelog

All notable changes to `prepare-for-speech` are documented in this file.

## [0.2.0-beta.3] - 2026-12-17

Layout ergonomics and sandbox-safe PDF clipboard/file-handling update (`PEP 440: 0.2.0b3`, `SemVer: 0.2.0-beta.3`).

### UI Layout & Alignment
- **Full-Viewport 2×2 Bento Workspace (`ui_src/index.html`)**: On wide screens (`≥1120px`), unified the slide preview, bilingual script editor, TTS shadowing console, and vocabulary panel into a single `workspace-grid` (`44% : 56%` columns, `60% : 40%` viewport-scaled rows with safe `clamp` bounds), eliminating large bottom whitespace and keeping vertical/horizontal seams aligned across all 4 cards.
- **Pixel-Aligned EN/ZH Script Panes (CSS `subgrid`)**: Removed rigid `260px` / `36vh` caps on the script reader and slide preview, synchronized left/right editor header heights via CSS `subgrid`, moved the keyboard shortcut footer neatly beneath `.editors`, and widened deck/slide/language selectors to stop label truncation.
- **Evenly Distributed Toolbars & Equal-Height Vocab Cards**: Stretched the 5 vocabulary tabs evenly across the full strip, aligned action buttons inside each vocabulary card via `margin-top: auto`, balanced TTS console rows edge-to-edge, fixed narrow-pane (`520px`) editor stacking overlap, and compacted the `<600px` topbar to avoid orphan wrapping.

### Sandbox-Safe PDF Copy & Reveal
- **3-Tier Reliable Clipboard Copy (`ui_src/app.ts`, `server/studio_service.py`)**: Replaced bare `navigator.clipboard.writeText` calls (which sandboxed MCP App iframes can block) with `copyTextReliably`: `Clipboard API` → hidden `textarea` + `execCommand('copy')` → native OS fallback via new app-only `app_copy_to_clipboard` (Windows `ctypes` `CF_UNICODETEXT` / macOS `pbcopy` / Linux `wl-copy`, `xclip`, `xsel`).
- **Enhanced PDF Export Result Bar**: Added a click-to-select readonly path box, tactile button confirmation (`✅ 已复制路径`), **`📄 复制 PDF 文件`** (Windows `CF_HDROP` / macOS `POSIX file` / Linux `text/uri-list` for direct `Ctrl+V` into chat or Explorer), **`📂 打开文件夹`** (`app_reveal_export_file`), and delayed Blob URL revocation on download. Strictly restricts file clipboard/reveal operations to `.pdf` files inside `exports/` or exported in the current session.

## [0.2.0-beta.2] - 2026-12-13

Incremental update introducing 5-minute automatic persistence (scripts + unfamiliar/familiar vocabulary), lightweight external `.pptx` change detection, non-intrusive bottom-right update prompts, and lossless incremental slide syncing (`PEP 440: 0.2.0b2`, `SemVer: 0.2.0-beta.2`).

### New Features
- **5-Minute Periodic Auto-Save Snapshots (`core/state_store.py`)**: Every 5 minutes (and before manual checks or incremental sync), flushes current editor changes and persists a combined recovery checkpoint of slide scripts, unfamiliar vocabulary (`unfamiliar_vocab.json`), and familiar sentences (`familiar_sentences.json`) under `<data-dir>/autosave/`.
- **Save-First Lightweight PPTX Change Detection (`core/ppt_parser.py`)**: Runs a 3-tier read-only check after saving: `O(1)` `mtime_ns + size` fast-path (0 bytes read when unchanged) → SHA-256 verification → pure `python-pptx` slide-fingerprint OOXML diff with zero image rendering during polling.
- **Non-Intrusive Floating Update Prompt & Manual Refresh (`ui_src/index.html`, `ui_src/app.ts`)**: When external `.pptx` edits are detected, displays a compact floating dialog in the bottom-right corner without dimming or blocking the slide viewer (`是，增量更新` / `暂不`). Also adds a topbar **检测 PPT** button and hooks the `↻` refresh button for on-demand save + check.
- **Lossless Incremental PPTX Sync (`sync_pptx_deck`)**: Keeps the exact same `deck_id`, writes a timestamped pre-sync recovery snapshot first, matches unchanged slides by content fingerprint, preserves all manual / agent-polished / translated scripts on both unchanged and modified slides, auto-refreshes untouched `hard_parse:*` slots, remaps shifted slide numbers in unfamiliar & familiar vocabulary stores, and refreshes rendered slide previews.
- **New Public MCP Tools (32 total)**: Added `check_pptx_update` and `sync_pptx_deck` (plus app-only `app_autosave_and_check_update`, `app_check_pptx_update`, and `app_sync_pptx_deck`).

## [0.2.0-beta.1] - 2026-12-13

First public cross-platform & cross-host beta release (`PEP 440: 0.2.0b1`, `SemVer: 0.2.0-beta.1`).

### Cross-Platform & Packaging Hardening
- **Self-contained Wheel & Sdist Packaging**: Bundled `ui_dist/app.html`, `lexicons/` (including MIT `ecdict_core.tsv.gz`), `model_cards/`, `assets/`, `rules/`, `skills/`, and `adapters/` under `prepare_for_speech_assets` so non-editable `pip install` / `pipx` / `uv tool` installs work out of the box on Windows, macOS, and Linux.
- **New `prepare-for-speech-install` Entrypoint**: Works from both source checkouts and installed wheels without writing into `site-packages`; `--target all` gracefully skips uninstalled optional hosts (such as DSH NEXT) instead of failing, adds `--target zcode` local marketplace staging, and stays compatible with Python 3.10 (`tomli` fallback when stdlib `tomllib` is absent).
- **Cross-OS PDF Export (`core/pdf_exporter.py`)**: Full headless Chrome / Chromium / Edge / Brave discovery across Windows, macOS (`/Applications` + Homebrew), and Linux (`/usr/bin` + Snap + `PREPARE_FOR_SPEECH_BROWSER_PATH`), automatic Linux `--no-sandbox` / `--headless` fallback retries, and cross-OS CJK + Latin + Monospace print font stacks.
- **Cross-OS Native TTS & Accelerator Support**:
  - Added Linux `system_os` fallback (`espeak-ng` / `espeak` / `pico2wave`).
  - Fixed macOS `say` invocation to pass `--file-format=WAVE` and `-f <input.txt>` safely.
  - Added Apple Silicon `mps` support and multi-GPU CUDA index handling in `server/tts_server.py`.
  - Fixed POSIX process detachment (`start_new_session=True`) and Windows console-flash suppression (`CREATE_NO_WINDOW`).
- **Cross-OS LibreOffice & FFmpeg Discovery**: Unified LibreOffice discovery across `ppt_parser.py` and `plugin_registry.py`, added isolated `-env:UserInstallation` profiles so headless conversion never collides with open desktop LibreOffice windows, and added `/opt/homebrew/bin` + `/usr/local/bin` fallback probing for macOS GUI hosts.
- **Cross-Host Adapter Polish**:
  - Unified portable MCP entrypoint (`prepare-for-speech-mcp`) across Antigravity, Codex, ZCode, and DSH NEXT templates; made `launch_mcp.py` Python 3.7+ compatible so macOS `/usr/bin/python3` (3.9) can cleanly hand off to a Python 3.10+ environment.
  - Added wheel-safe web panel fallback (`prepare-for-speech-web` / `python -m server.local_web_server`) in DSH NEXT `dist/index.js`.
- **Real Local Timezone Timestamps**: Switched `now_iso()` from fixed UTC+8 to system local timezone (`datetime.now().astimezone()`).
- **MCP SDK 1.x & 2.x + PyMuPDF 2.x Dual Compatibility**: Auto-selects `mcp.server.mcpserver.MCPServer` (`mcp >= 2.0`) with clean fallback to `mcp.server.fastmcp.FastMCP` (`mcp 1.x`), and prefers `import pymupdf` over deprecated `import fitz` for clean zero-warning installs on fresh Python environments.
- **Localhost Security Hardening (`SECURITY.md`)**: Replaced wildcard CORS on `local_web_server.py` and `tts_server.py` with loopback-only CORS + `Host`/`Origin` anti-CSRF & anti-DNS-rebinding middleware (`403` on untrusted cross-origin or non-loopback hosts), enforced `http(s)://` URL schemes, passed Windows SAPI paths strictly via environment variables, and hardened UI HTML escaping.

### Core Product Features Included in Beta 1
- Read-only deterministic `.pptx` hard-parser + EN/ZH primary slot routing + 16:9 preview renderer.
- Updatable translation model cards (`model_card_v1`, HY-MT1.5 + BYOK commercial endpoints with strict env-var-only secret guard) + `±1` slide image & `±5` slides text Deep Polish packet builder.
- Zero-token MIT offline English-Chinese dictionary (`ecdict_core.tsv.gz`, 149.7k headwords + 12.1k lemma links) + pluggable exam/domain lexicon packs + debounced click-in / repeat-familiar / double-click-out word & sentence gestures.
- Pluginized 5-slot Capability Hub & interactive missing-hot-model guidance modals.
- Multi-backend TTS (`qwen3_local`, `kokoro_cpu`, `edge_tts`, `openai_compat`, `system_os`) + FFmpeg `rubberband` / `atempo` speed & EBU R128 loudness calibration + Advanced DIY Mode.
- Tech-Minimalist responsive Light/Dark UI (`app.html`, wide-screen flattened + narrow side-pane modes) and 30 public MCP tools.
