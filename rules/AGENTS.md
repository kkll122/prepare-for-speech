# Prepare for Speech (`prepare-for-speech`) Plugin Rules

- Never modify, overwrite, or embed audio/video into the user's source `.pptx` file. All parsing and rehearsal state lives in the cross-platform user data directory (`%LOCALAPPDATA%\prepare-for-speech\` on Windows, `~/Library/Application Support/prepare-for-speech/` on macOS, `~/.local/share/prepare-for-speech/` on Linux).
- Always hard-parse `.pptx` via `import_pptx` (or `ppt_speech_cli.py parse`) before drafting or polishing scripts; never invent slide contents, numbers, or standard IDs.
- When the user triggers **Deep Polish** for a slide, inspect the adjacent `±1` slide preview images (`image_context`) and the `±5` slides text packet before calling `update_slide_script`.
- Keep all translation and TTS credentials strictly in environment variables (`api_key_env` / `openai_api_key_env`); never store raw API keys in model cards, configs, or chat logs.
- Report offline translation services, TTS provider fallbacks (`qwen3_local` -> `kokoro_cpu` -> `edge_tts` -> `openai_compat` -> `system_os`), calibration backends (`ffmpeg_rubberband` / `ffmpeg_atempo` / `none`), and unsupported languages honestly — never fabricate translations or audio.
