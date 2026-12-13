---
name: prepare-for-speech
description: >-
  Prepare for Speech: hard-parse .pptx decks (read-only), auto-classify bilingual primary slot,
  draft or translate oral speeches via updatable trans model cards (default HY-MT1.5 + commercial APIs),
  deep-polish slides with adjacent ±1 slide images and ±5 slides text context,
  separate advanced academic & domain vocabulary using pluggable external lexicon packs,
  and run multi-backend TTS shadowing (Qwen3-TTS GPU with Kokoro CPU / Edge-TTS / OpenAI-compat / OS fallbacks
  + FFmpeg tempo/loudness calibration + Advanced DIY Mode) in the right side pane across Antigravity, ZCode, Codex, and DSH NEXT.
---

# Prepare for Speech (`prepare-for-speech`)

## Overview

`prepare-for-speech` (**Prepare for Speech**) turns any PowerPoint (`.pptx`) deck into an interactive bilingual speaking & listening rehearsal studio loaded in the host's **right side pane** (MCP App `aux_pane` in Antigravity, UI Surface in ZCode, MCP Apps side tab in Codex, `sidebarRight` panel in DSH NEXT).

Core guarantees:
1. **Deterministic hard parse (read-only)**: Extracts slide titles, text frames, tables, and speaker notes via `python-pptx` + renders PNG slide previews via PowerPoint COM / PyMuPDF (or LibreOffice fallback; marks `render_status: not_available` honestly if neither is available). **Never modifies `.pptx` or embeds audio/video into `.pptx`.**
2. **Merged Registered-Card Source/Target Dropdowns + Binary Role Toggle**: All languages across registered `model_card_v1` cards are merged and deduplicated into **原文 (`source_lang`)** / **目标文种 (`target_lang`)** dropdowns with a binary **原文 / 目标** active-slot toggle (`active_role`), seamlessly supporting any registered language pair (EN⇄ZH, ZH⇄JA, EN⇄FR, etc.).
3. **Dual-channel script generation & context-aware deep polish**:
   - Fast default channel: calls the active `trans` provider (local LM Studio `HY-MT1.5` or a future commercial API configured via `configure_trans_provider` + `api_key_env`).
   - Dedicated **Deep Polish** channel: builds a persisted polish packet (`±1` adjacent slide images + `±5` slides text window + locked numbers/codes), dispatches it to the active agent, and writes polished scripts straight back via `update_slide_script`.
4. **Zero-token MIT offline dictionary, pluggable lexicon packs & Click-to-Unfamiliar Vocabulary**:
   - Bundles a compact MIT-licensed offline English-Chinese dictionary (`lexicons/ecdict_core.tsv.gz`, ~149.7k headwords + ~12.1k lemma links from `skywind3000/ECDICT`, swappable via `<data-dir>/lexicons/offline_dict.tsv.gz` or `ecdict.csv`) so everyday, academic, and engineering words resolve locally with IPA/POS/ZH glosses without burning LLM tokens.
   - Keeps basic exclusion words, exam tiers (CET-6/IELTS/TOEFL/GRE), and domain glossaries strictly in external `*.lexicon.json` packs (checked ahead of the general offline dictionary).
   - In the right-pane interactive reader (**📖 点词/熟句**), **single-clicking** a word looks up its local gloss and adds it to **陌生词库 (`unfamiliar_vocab.json`)**; **single-clicking the same word again** converts it to Familiar Text (`✓ 熟悉文本`, persisted in `familiar_sentences.json` + `unfamiliar_vocab.json`); **double-clicking (`dblclick`, 220ms debounced)** cleanly checks the word/familiar sentence out (removes it completely from the store and clears highlight). Familiar text can be exported as Markdown, CSV, or TXT via UI or `export_familiar_items`.
5. **Shadowing Shortcuts, Streaming Block Navigation & Full Main-Agent Control**:
   - `ArrowUp` / `ArrowDown` stream smoothly block-by-block through the current slide's spoken chunks and automatically flow into the previous slide's last block or next slide's first block at boundaries; `Enter` reads the active block.
   - `ArrowLeft` / `ArrowRight` seek the Qwen3-TTS audio `-5s` / `+5s` (never flip slides); `Space` toggles play/pause.
   - **Language-Aware Printable PDF Export (`export_printable_pdf`)**: Coupled directly to the active `trans` model card's selected languages (not hardcoded to EN/ZH). Export either `single_lang` (alias `pure_en`; A4 portrait continuous script in `primary_lang` separated by `_____ PAGE XX / NN _____` banners) or `bilingual_handout` (A4 landscape paginated practice sheets pairing 16:9 slide preview + `companion_lang` + `primary_lang`). Supports optional `auto_translate_missing=True` to fill missing slides via the active translation model card. Both modes automatically bold unfamiliar & advanced vocabulary and render minimal-unit shaded pills for mathematical/numerical/parameter/standard-code objects.
   - **Every studio option is open to the main agent** via 32 public MCP tools with automatic live sync (`state_rev`), 5-minute auto-save snapshots (scripts + unfamiliar/familiar vocab), and lightweight external `.pptx` change detection / incremental sync (`check_pptx_update`, `sync_pptx_deck`).

## Dependencies

- **`ppt-master`** *(optional companion)*: Use `ppt-master` when creating, redesigning, or rebuilding `.pptx` files. `prepare-for-speech` is strictly a read-only parser and oral rehearsal companion.
- **`ppt-comprehension`** *(optional companion)*: Use `ppt-comprehension` when the user wants a long-form textbook study guide rather than spoken conference rehearsal scripts.

## Quick Start

1. **Open or inspect the studio**: Call `open_studio()` or `get_studio_state()` to inspect decks, active slide, language settings, model card, system prompts, TTS status, and unfamiliar vocabulary.
2. **Import a deck & read slides**: Call `import_pptx(file_path="<abs-path-to-deck.pptx>")` and `get_deck_slides(deck_id=..., start_slide=1, end_slide=0)` to read hard-parsed text and existing scripts.
3. **Implant translations/scripts or configure backend directly**:
   - Configure language/slot, model card, endpoint, system prompts, TTS defaults, polish window, or lexicon packs in one call via `configure_studio_backend(...)`.
   - Implant translations/scripts for a single slide via `update_slide_script(...)`, or across multiple slides / an entire deck via `batch_update_slides(deck_id=..., updates=[...])`.
   - Or invoke the configured translation model card via `translate_or_draft_slide(deck_id=..., slide_index=1, mode="draft_speech")`.
4. **Deep polish with visual & narrative context**:
   - When the user clicks **✨ 深度润色本页** (or asks to polish slide `i`), call `build_polish_context(deck_id=..., slide_index=i, img_radius=1, text_radius=5)` if a packet was not already provided.
   - Read the `image_context` PNG files (`prev`, `current`, `next`) with your image/file reading tool AND read the saved `packet_path` JSON (`±5` slides text window + locked numbers/codes).
   - Polish the English and Chinese scripts so transitions match adjacent slides, exact numbers/units/standard IDs remain verbatim, and non-specific parallel standard/tag chains are summarized naturally (not read like a robot).
   - Write the polished scripts back immediately via `update_slide_script(deck_id=..., slide_index=i, en_text=..., zh_text=..., source_tag="agent_polished")`.
5. **Explain unfamiliar words & shadow with Qwen3-TTS**:
   - Call `list_unfamiliar_vocab(only_pending_explain=True)` to read words the user clicked in the right pane along with their original sentences, then call `explain_unfamiliar_words(entries=[{term, ipa, stress, pos, zh, explanation, usage_note}, ...])` to implant comprehension notes directly into the UI.
   - Control TTS via `tts_status()`, `tts_synthesize(...)`, and `tts_unload()`.

## MCP Tools (All Studio Controls Open to Main Agent)

### State, Slides & Direct Script/Translation Implantation
- `open_studio(deck_id?, slide_index?)` — Open/focus right-pane Prepare for Speech workbench.
- `get_studio_state(deck_id?, slide_index?)` — Read full studio state (decks, active slide, language, model card, endpoint, system prompts, TTS defaults/status, lexicon packs, unfamiliar vocab).
- `get_deck_slides(deck_id?, start_slide=1, end_slide=0, include_raw_text=True, include_scripts=True)` — Read hard-parsed slide text/notes & scripts across any range.
- `import_pptx(file_path, deck_name?, render_images?, target_lang?)` — Deterministic hard-parse + EN/ZH routing.
- `check_pptx_update(deck_id?)` — Lightweight read-only external `.pptx` change check (0-byte `stat` fast-path → SHA-256 → OOXML slide diff, no rendering).
- `sync_pptx_deck(deck_id?, render_images=True)` — Pre-sync autosave checkpoint + lossless incremental sync keeping the same `deck_id`, preserving edited/polished scripts, and remapping shifted vocab slide numbers.
- `update_slide_script(deck_id, slide_index, en_text?, zh_text?, extra_lang_code?, extra_lang_text?, target_lang?, assigned_slot?, source_tag?)` — Implant/update one slide and live-refresh right pane.
- `batch_update_slides(deck_id, updates, target_lang?, source_tag?)` — Batch-implant translations/scripts/slots for multiple slides or whole deck in one call.
- `translate_or_draft_slide(deck_id, slide_index, source_lang?, target_lang?, mode?, card_id?)` — Local/API translation or oral draft with glossary injection.
- `build_polish_context(deck_id, slide_index, img_radius=1, text_radius=5, target_wpm=125.0, extra_instructions?)` — Build `±1` image + `±5` text polish packet.

### Backend Configuration (Language, Model, Endpoints, System Prompts, TTS)
- `configure_studio_backend(...)` — Master configurator for ALL backend & Advanced DIY Mode options: `advanced_mode`, `local_web_host`/`local_web_port`, `active_deck_id`, `slide_index`, `primary_slot`, `target_lang`, `active_model_card_id`, `base_url`, `model_id`, `api_key_env`, `rate_limit_rps`, `timeout_sec`, `translation_system_prompt`, `speech_draft_system_prompt`, `polish_system_prompt`, `force_system_prompt`, `custom_prompt_templates`, multi-backend TTS (`tts_provider`, `tts_fallback_order`, `tts_service_host`, `tts_service_port`, `tts_service_url`, `tts_python_exe`, `tts_server_script`, `tts_qwen3_model_path`, `tts_qwen3_device`, `tts_auto_spawn`, `tts_speaker`, `tts_target_wpm`, `tts_default_lang`, `tts_edge_voice_en`/`zh`, `tts_kokoro_*`, `tts_openai_*`), audio calibration (`calibration_backend`, `calibration_ffmpeg_path`, `calibration_enabled`, `calibration_min_tempo`, `calibration_max_tempo`, `calibration_loudness_normalize`, `calibration_target_lufs`, `calibration_output_format`), polish window radii, and lexicon packs.
- `register_trans_model_card(card_json_or_path, activate=False)` — Hot-register/update a `model_card_v1` JSON.
- `configure_trans_provider(card_id, base_url?, model_id?, api_key_env?, rate_limit_rps?, timeout_sec?, activate=True)` — Bind endpoint (env var NAME only; plaintext keys rejected).
- `probe_trans_provider(card_id?)` — Check LLM/translation endpoint reachability and loaded models.

### Unfamiliar Vocabulary, Pluggable Lexicons & TTS
- `list_unfamiliar_vocab(deck_id?, slide_index?, status?, only_pending_explain?)` — Inspect user's clicked unfamiliar words & context sentences.
- `add_unfamiliar_word(term, deck_id?, slide_index?, context_sentence?, ipa?, stress?, pos?, zh?, explanation?, usage_note?, status?)` — Add or update an unfamiliar word.
- `explain_unfamiliar_words(entries)` — Batch-implant IPA, stress, Chinese gloss, contextual explanation & usage note into the unfamiliar vocabulary book.
- `remove_unfamiliar_word(term_key)` / `toggle_unfamiliar_status(term_key, status)` — Remove or mark `understood` / `learning`.
- `extract_slide_vocab(deck_id, slide_index=0, include_heuristic=True, hide_mastered=False, max_items=40)` — Dual-track academic & domain vocabulary separation.
- `import_lexicon_pack(...)` / `toggle_lexicon_packs(pack_ids)` / `toggle_mastered_word(term_key, mastered)` / `export_vocabulary(deck_id, slide_index=0, scope="extracted"|"unfamiliar", fmt="markdown"|"csv")`.
- `list_familiar_items(deck_id?, slide_index?)` / `toggle_familiar_sentence(text, deck_id?, slide_index?, slide_code?, lang_code?, familiar?)` / `export_familiar_items(deck_id?, slide_index?, fmt="markdown"|"csv"|"txt")` — Manage and export familiar words & sentences created via repeat-click.
- `export_printable_pdf(deck_id?, mode="bilingual_handout"|"single_lang", primary_lang?, companion_lang?, output_path?, target_wpm?, include_unfamiliar=True, include_advanced_vocab=True, highlight_math=True, include_vocab_appendix=False, slide_range?, auto_translate_missing=False, translate_mode="draft_speech")` — Export language-aware printable PDFs coupled with the active `trans` model card (bold vocab + minimal-unit math shading pills).
- `tts_status()` / `tts_synthesize(text, lang_code?, speaker?, target_wpm?, slide_code?, force?)` / `tts_unload()`.
- `get_plugin_hub(probe_translation=True)` — Inspect all 5 pluggable capability slots (TTS, translation, audio calibration, offline dictionary, PPT renderer), hot-model readiness, and user-dropped `plugins/*.plugin.json` manifests.

## Utility CLI (`scripts/ppt_speech_cli.py`)

For headless automation (always writes structured JSON/MD/CSV to `--output`):

```bash
prepare-for-speech-cli parse "/path/to/deck.pptx" --output parsed.json
prepare-for-speech-cli polish-packet --deck-id <id> --slide 6 --img-radius 1 --text-radius 5 --output polish_p06.json
prepare-for-speech-cli vocab --deck-id <id> --slide 0 --limit 50 --export-format markdown --output vocab.md
prepare-for-speech-cli lexicon-import "/path/to/ielts_c1.csv" --category exam_tier --level IELTS-C1 --output lex_import.json
```

Or run directly from the repository root with `python scripts/ppt_speech_cli.py ...`.

## Rate Limiting & Resource Guardrails

- Upstream translation/LLM API calls enforce cross-process file-lock + `time.monotonic()` pacing (default `5 req/s` for local LM Studio, `1 req/s` for external commercial APIs), exponential backoff on 5xx, and explicit `RateLimitError` on HTTP 429.
- TTS supports graceful multi-backend fallback (`qwen3_local` -> `kokoro_cpu` -> `edge_tts` -> `openai_compat` -> `system_os`) and configurable audio calibration (`ffmpeg_rubberband` -> `ffmpeg_atempo` -> `none`); `Qwen3-TTS` uses lazy GPU loading, single-inference lock, and automatic idle VRAM release. Never pretend TTS succeeded when all configured providers are unavailable or do not support the target language.

## Common Mistakes

1. **Pasting raw API keys into `api_key_env` / `tts_openai_api_key_env`**: Always pass only the environment variable name (e.g. `PREPARE_FOR_SPEECH_TRANS_API_KEY` or `OPENAI_API_KEY`); raw keys are intentionally rejected.
2. **Skipping the `±1` slide images during deep polish**: Always visually inspect the `prev` / `current` / `next` PNGs listed in `image_context` so spoken transitions match on-slide figures and callouts.
3. **Writing audio back into `.pptx`**: Venue decks must remain zero-audio; keep all TTS cache strictly in the user data directory (`tts_cache/`).
