# Security Policy

## Local-First Security Architecture (`prepare-for-speech`)

`prepare-for-speech` is designed as a strictly local-first, read-only presentation companion:

1. **Read-Only Source `.pptx` Guarantee**: Source presentation files are never modified, overwritten, or embedded with media. All parsed metadata, preview PNGs, audio caches, and PDF exports live strictly in the OS user data directory.
2. **Zero Plaintext Credential Storage**: Both translation (`api_key_env`) and TTS (`openai_api_key_env`) backends accept **environment variable names only**. Raw keys (`sk-`, `AIza`, `ghp_`, `hf_`, `Bearer `, etc.) are actively rejected and never persisted to disk.
3. **Loopback-Only HTTP Surface & Anti-CSRF / Anti-DNS-Rebinding Guards**:
   - Both the local web panel (`prepare-for-speech-web`) and bundled Qwen3-TTS server (`prepare-for-speech-tts`) bind to `127.0.0.1` by default.
   - CORS is restricted strictly to loopback origins (`127.0.0.1`, `localhost`, `[::1]`).
   - HTTP middleware validates both `Host` (preventing DNS rebinding) and `Origin` (preventing cross-site browser CSRF) with HTTP `403 Forbidden`, and sets `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, and loopback-restricted `Content-Security-Policy: frame-ancestors`.
   - Remote/LAN access is disabled by default unless explicitly opted in via `PREPARE_FOR_SPEECH_ALLOW_LAN=1`.
4. **URL Scheme & Subprocess Safety**:
   - External provider URLs (`base_url`, `tts_service_url`, `tts_openai_base_url`) enforce `http://` or `https://` schemes.
   - All subprocess invocations avoid `shell=True`; Windows PowerShell SAPI paths are passed via environment variables rather than command-string interpolation.
5. **Zero Telemetry**: No analytics, phone-home beacons, or hidden network requests. Network access occurs only when the user explicitly configures a cloud translation API, cloud TTS provider (`edge_tts` / `openai_compat`), or downloads Hugging Face model weights.

## Reporting a Vulnerability

If you discover a security vulnerability, please report it privately via the project repository's Security Advisories tab (or directly to the maintainers) instead of opening a public issue.
