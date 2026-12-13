# -*- coding: utf-8 -*-
"""Updatable Translation Model Card Registry + Pluggable Provider Adapter + Cross-Process Rate Limiter.

Supports:
- Default minimal unit: Tencent HY-MT1.5 (33 core languages + 5 dialects/ethnic variants,
  official user-prompt templates including terminology intervention & contextual translation).
- Hot-updatable model cards (`model_cards/*.card.json` + `%LOCALAPPDATA%/prepare-for-speech/model_cards/`).
- Future paid commercial API migration (OpenAI / DeepSeek / Qwen-MT / OpenRouter / custom OpenAI-compatible)
  via `register_model_card()` and `configure_provider()`, strictly binding credentials by env var name only.
- Cross-process monotonic-clock file-lock rate limiting + 5xx exponential backoff + explicit RateLimitError on 429.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

import httpx

from .state_store import BUILTIN_MODEL_CARDS_DIR, StateStore, atomic_write_json, now_iso, read_json_safe


class RateLimitError(RuntimeError):
    """Raised when an upstream translation/LLM API responds with HTTP 429."""


class ProviderOfflineError(RuntimeError):
    """Raised honestly when the configured translation endpoint is unreachable."""


class FileRateLimiter:
    """Cross-process rate limiter using time.monotonic() + OS file lock."""

    def __init__(self, lock_file: Path, rps: float) -> None:
        self.lock_file = lock_file
        self.min_interval = 1.0 / max(0.05, float(rps))
        self._last_mono = 0.0

    def acquire(self) -> float:
        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        waited = 0.0
        with self.lock_file.open("a+b") as fh:
            self._lock(fh)
            try:
                fh.seek(0)
                raw = fh.read().decode("utf-8", errors="ignore").strip()
                now_wall = time.time()
                now_mono = time.monotonic()
                wait_sec = 0.0
                if raw:
                    try:
                        last_wall = float(raw)
                        elapsed_wall = now_wall - last_wall
                        if 0 <= elapsed_wall < self.min_interval:
                            wait_sec = max(wait_sec, self.min_interval - elapsed_wall)
                    except ValueError:
                        pass
                if self._last_mono > 0:
                    elapsed_mono = now_mono - self._last_mono
                    if elapsed_mono < self.min_interval:
                        wait_sec = max(wait_sec, self.min_interval - elapsed_mono)
                if wait_sec > 0:
                    time.sleep(wait_sec)
                    waited = wait_sec
                self._last_mono = time.monotonic()
                fh.seek(0)
                fh.truncate()
                fh.write(f"{time.time():.6f}".encode("utf-8"))
                fh.flush()
            finally:
                self._unlock(fh)
        return round(waited, 4)

    @staticmethod
    def _lock(fh) -> None:
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            while True:
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                    return
                except OSError:
                    time.sleep(0.02)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)

    @staticmethod
    def _unlock(fh) -> None:
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def validate_model_card(card: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if not isinstance(card, dict):
        return ["Model card must be a JSON object."]
    if card.get("schema_version") != "model_card_v1":
        errors.append("schema_version must be 'model_card_v1'.")
    cid = str(card.get("id") or "")
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,63}", cid):
        errors.append(f"Invalid card id '{cid}' (must match ^[a-z0-9][a-z0-9._-]{{1,63}}$).")
    if not card.get("display_name"):
        errors.append("display_name is required.")
    if card.get("provider_type") not in ("openai_compatible", "anthropic", "gemini", "deepl", "custom_http"):
        errors.append(f"Unsupported provider_type: {card.get('provider_type')!r}.")
    langs = card.get("languages")
    if not isinstance(langs, list) or len(langs) < 2:
        errors.append("languages must be a list with at least 2 language entries.")
    else:
        for i, item in enumerate(langs):
            if not isinstance(item, dict) or not all(item.get(k) for k in ("code", "name_en", "name_zh")):
                errors.append(f"languages[{i}] missing code/name_en/name_zh.")
    tpls = card.get("prompt_templates")
    if not isinstance(tpls, dict) or not tpls.get("zh_bidirectional") or not tpls.get("non_zh_bidirectional"):
        errors.append("prompt_templates must define zh_bidirectional and non_zh_bidirectional.")
    # Guard against accidental plaintext secrets in card files
    ep = card.get("default_endpoint") or {}
    if isinstance(ep, dict) and ("api_key" in ep or "secret" in ep):
        errors.append("Plaintext api_key/secret is forbidden in model cards; use api_key_env instead.")
    return errors


def _validate_api_key_env(env_name: str | None) -> str | None:
    if env_name is None or str(env_name).strip() == "":
        return None
    s = str(env_name).strip()
    if s.startswith(("sk-", "AIza", "Bearer ", "ghp_")) or len(s) > 64 or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", s):
        raise ValueError(
            "api_key_env must be an environment variable NAME (e.g. PPT_SPEECH_TRANS_API_KEY), "
            "never a raw API key."
        )
    return s


class TransRegistry:
    def __init__(self, store: StateStore) -> None:
        self.store = store

    def list_cards(self) -> list[dict[str, Any]]:
        cards_by_id: dict[str, dict[str, Any]] = {}
        for origin, folder in (("builtin", BUILTIN_MODEL_CARDS_DIR), ("user", self.store.model_cards_dir)):
            if not folder.exists():
                continue
            for p in sorted(folder.glob("*.card.json")):
                data = read_json_safe(p)
                if isinstance(data, dict) and not validate_model_card(data):
                    data = dict(data)
                    data["_origin"] = origin
                    data["_path"] = str(p)
                    cards_by_id[data["id"]] = data
        return list(cards_by_id.values())

    def get_card(self, card_id: str | None = None) -> dict[str, Any]:
        cfg = self.store.get_config()
        target_id = card_id or cfg.get("active_model_card_id") or "hy-mt1.5"
        cards = {c["id"]: c for c in self.list_cards()}
        if target_id in cards:
            return cards[target_id]
        if "hy-mt1.5" in cards:
            return cards["hy-mt1.5"]
        if cards:
            return next(iter(cards.values()))
        raise RuntimeError("No valid translation model cards found in model_cards/.")

    def get_merged_languages(self, active_card_id: str | None = None) -> list[dict[str, Any]]:
        """Merge and deduplicate languages across ALL registered model cards (active card first)."""
        active = self.get_card(active_card_id)
        all_cards = self.list_cards()
        ordered = [active] + [c for c in all_cards if c["id"] != active["id"]]
        merged: dict[str, dict[str, Any]] = {}
        order_keys: list[str] = []
        for card in ordered:
            cid = card["id"]
            is_act = cid == active["id"]
            for raw in card.get("languages") or []:
                code = str(raw.get("code") or "").strip()
                if not code:
                    continue
                k = code.lower()
                if k not in merged:
                    merged[k] = {
                        "code": code,
                        "name_en": str(raw.get("name_en") or code),
                        "name_zh": str(raw.get("name_zh") or raw.get("name_en") or code),
                        "group": str(raw.get("group") or ("preset" if k in ("en", "zh") else "core")),
                        "tts_lang": raw.get("tts_lang"),
                        "in_active_card": is_act,
                        "supported_cards": [cid],
                    }
                    order_keys.append(k)
                else:
                    if cid not in merged[k]["supported_cards"]:
                        merged[k]["supported_cards"].append(cid)
                    if is_act:
                        merged[k]["in_active_card"] = True
                    if not merged[k].get("tts_lang") and raw.get("tts_lang"):
                        merged[k]["tts_lang"] = raw.get("tts_lang")
                    if raw.get("group") == "preset":
                        merged[k]["group"] = "preset"

        group_rank = {"preset": 0, "core": 1, "dialect_or_ethnic": 2}
        items = [merged[k] for k in order_keys]
        items.sort(key=lambda x: (group_rank.get(x["group"], 1), 0 if x["in_active_card"] else 1))
        return items

    def get_effective_endpoint(self, card: dict[str, Any]) -> dict[str, Any]:
        cfg = self.store.get_config()
        ep = dict(card.get("default_endpoint") or {})
        ov = (cfg.get("provider_overrides") or {}).get(card["id"]) or {}
        ep.update({k: v for k, v in ov.items() if v is not None})
        ep.setdefault("base_url", "http://127.0.0.1:1234/v1")
        ep.setdefault("model_id", card["id"])
        is_local = any(h in str(ep["base_url"]) for h in ("127.0.0.1", "localhost", "::1"))
        ep.setdefault("rate_limit_rps", 5.0 if is_local else 1.0)
        ep.setdefault("timeout_sec", 90)
        api_key_env = ep.get("api_key_env")
        ep["api_key_present"] = bool(api_key_env and os.environ.get(str(api_key_env)))
        return ep

    def register_model_card(self, card_or_path: dict[str, Any] | str | Path, activate: bool = False) -> dict[str, Any]:
        if isinstance(card_or_path, (str, Path)):
            p = Path(card_or_path).expanduser().resolve()
            if p.exists() and p.is_file():
                card = json.loads(p.read_text(encoding="utf-8"))
            else:
                card = json.loads(str(card_or_path))
        else:
            card = dict(card_or_path)

        errs = validate_model_card(card)
        if errs:
            raise ValueError("Invalid model card: " + "; ".join(errs))

        card.setdefault("update_metadata", {})
        card["update_metadata"]["registered_at"] = now_iso()
        dst = self.store.model_cards_dir / f"{card['id']}.card.json"
        atomic_write_json(dst, card)

        if activate:
            cfg = self.store.get_config()
            cfg["active_model_card_id"] = card["id"]
            self.store.save_config(cfg)

        return {
            "ok": True,
            "card_id": card["id"],
            "version": card.get("version", "1.0.0"),
            "language_count": len(card["languages"]),
            "tts_supported_count": sum(1 for l in card["languages"] if l.get("tts_lang")),
            "saved_path": str(dst),
            "activated": activate,
        }

    def configure_provider(
        self,
        card_id: str,
        base_url: str | None = None,
        model_id: str | None = None,
        api_key_env: str | None = None,
        rate_limit_rps: float | None = None,
        timeout_sec: float | None = None,
        activate: bool = True,
    ) -> dict[str, Any]:
        card = self.get_card(card_id)
        if card["id"] != card_id:
            raise KeyError(f"Model card '{card_id}' not found. Register it first via register_trans_model_card.")
        validated_env = _validate_api_key_env(api_key_env) if api_key_env is not None else None

        cfg = self.store.get_config()
        overrides = dict(cfg.get("provider_overrides") or {})
        cur = dict(overrides.get(card_id) or {})
        if base_url is not None:
            clean_url = base_url.strip().rstrip("/")
            if clean_url and not clean_url.lower().startswith(("http://", "https://")):
                raise ValueError("base_url must use http:// or https:// scheme.")
            cur["base_url"] = clean_url
        if model_id is not None:
            cur["model_id"] = model_id.strip()
        if api_key_env is not None:
            cur["api_key_env"] = validated_env
        if rate_limit_rps is not None:
            cur["rate_limit_rps"] = max(0.05, float(rate_limit_rps))
        if timeout_sec is not None:
            cur["timeout_sec"] = max(5.0, float(timeout_sec))
        overrides[card_id] = cur
        cfg["provider_overrides"] = overrides
        if activate:
            cfg["active_model_card_id"] = card_id
        self.store.save_config(cfg)
        return {
            "ok": True,
            "card_id": card_id,
            "activated": activate,
            "effective_endpoint": self.get_effective_endpoint(card),
        }

    def render_prompt(
        self,
        card: dict[str, Any],
        source_text: str,
        source_lang: str,
        target_lang: str,
        mode: str = "translate",
        glossary: list[tuple[str, str]] | None = None,
        context_text: str | None = None,
    ) -> dict[str, Any]:
        langs = {l["code"]: l for l in card["languages"]}
        if target_lang not in langs:
            raise ValueError(f"Target language '{target_lang}' is not supported by model card '{card['id']}'.")
        tgt = langs[target_lang]
        cfg = self.store.get_config()
        ps = cfg.get("prompt_settings") or {}
        custom_tpls = ps.get("custom_prompt_templates") or {}
        tpls = dict(card["prompt_templates"])
        for k, v in custom_tpls.items():
            if isinstance(v, str) and v.strip():
                tpls[k] = v

        glossary_lines = "\n".join(f"{src} 翻译成 {dst}" for src, dst in (glossary or []) if src and dst)
        fmt_vars = {
            "source_text": source_text.strip(),
            "target_language_en": tgt["name_en"],
            "target_language_zh": tgt["name_zh"],
            "target_language": tgt["name_zh"] if source_lang.startswith("zh") or target_lang.startswith("zh") else tgt["name_en"],
            "glossary_lines": glossary_lines,
            "context": (context_text or "").strip(),
        }

        if mode == "draft_speech":
            if target_lang == "en" and tpls.get("speech_draft_en"):
                tpl = tpls["speech_draft_en"]
            elif target_lang.startswith("zh") and tpls.get("speech_draft_zh"):
                tpl = tpls["speech_draft_zh"]
            else:
                tpl = tpls["zh_bidirectional"] if (source_lang.startswith("zh") or target_lang.startswith("zh")) else tpls["non_zh_bidirectional"]
        elif glossary_lines and tpls.get("terminology_intervention"):
            tpl = tpls["terminology_intervention"]
        elif context_text and tpls.get("contextual_translation"):
            tpl = tpls["contextual_translation"]
        elif source_lang.startswith("zh") or target_lang.startswith("zh"):
            tpl = tpls["zh_bidirectional"]
        else:
            tpl = tpls["non_zh_bidirectional"]

        user_prompt = tpl.format(**fmt_vars)
        default_sys = (
            "You are a precise bilingual academic presentation translator and oral speechwriter. "
            "Never invent facts, numbers, or standards."
        )
        draft_sys = str(ps.get("speech_draft_system_prompt") or "").strip()
        trans_sys = str(ps.get("translation_system_prompt") or "").strip()
        chosen_sys = (draft_sys or trans_sys) if mode == "draft_speech" else trans_sys
        should_use_sys = bool(chosen_sys or ps.get("force_system_prompt") or tpls.get("uses_system_prompt"))

        messages = []
        system_prompt_used = ""
        if should_use_sys:
            system_prompt_used = chosen_sys or default_sys
            messages.append({"role": "system", "content": system_prompt_used})
        messages.append({"role": "user", "content": user_prompt})
        return {
            "card_id": card["id"],
            "target_lang": tgt,
            "mode": mode,
            "messages": messages,
            "system_prompt_used": system_prompt_used,
            "user_prompt": user_prompt,
            "recommended_params": dict(card.get("recommended_params") or {}),
        }

    def probe_provider(self, card_id: str | None = None, timeout: float = 1.8) -> dict[str, Any]:
        card = self.get_card(card_id)
        ep = self.get_effective_endpoint(card)
        url = ep["base_url"].rstrip("/") + "/models"
        headers = {}
        if ep.get("api_key_env") and os.environ.get(str(ep["api_key_env"])):
            headers["Authorization"] = f"Bearer {os.environ[str(ep['api_key_env'])]}"
        try:
            r = httpx.get(url, headers=headers, timeout=timeout)
            if r.status_code == 200:
                models = [m.get("id") for m in (r.json().get("data") or []) if isinstance(m, dict)]
                return {
                    "online": True,
                    "card_id": card["id"],
                    "base_url": ep["base_url"],
                    "configured_model": ep["model_id"],
                    "loaded_models": models,
                }
            return {
                "online": False,
                "card_id": card["id"],
                "base_url": ep["base_url"],
                "http_status": r.status_code,
                "detail": r.text[:300],
            }
        except Exception as exc:
            return {
                "online": False,
                "card_id": card["id"],
                "base_url": ep["base_url"],
                "detail": str(exc),
            }

    def translate_or_draft(
        self,
        source_text: str,
        source_lang: str,
        target_lang: str,
        mode: str = "translate",
        card_id: str | None = None,
        glossary: list[tuple[str, str]] | None = None,
        context_text: str | None = None,
    ) -> dict[str, Any]:
        if not source_text or not source_text.strip():
            raise ValueError("source_text is empty.")

        card = self.get_card(card_id)
        ep = self.get_effective_endpoint(card)
        rendered = self.render_prompt(
            card=card,
            source_text=source_text,
            source_lang=source_lang,
            target_lang=target_lang,
            mode=mode,
            glossary=glossary,
            context_text=context_text,
        )

        provider_type = card.get("provider_type", "openai_compatible")
        if provider_type != "openai_compatible":
            raise NotImplementedError(
                f"Provider type '{provider_type}' requires an OpenAI-compatible gateway or custom adapter hook."
            )

        url = ep["base_url"].rstrip("/") + "/chat/completions"
        headers = {"Content-Type": "application/json"}
        api_key_env = ep.get("api_key_env")
        if api_key_env:
            key_val = os.environ.get(str(api_key_env))
            if not key_val:
                raise ProviderOfflineError(
                    f"Missing environment variable '{api_key_env}' required by commercial provider '{card['id']}'."
                )
            headers["Authorization"] = f"Bearer {key_val}"

        # Resolve active model id (for local LM Studio, if configured model isn't loaded, match HY-MT or first chat model honestly)
        model_id = str(ep["model_id"])
        is_local = any(h in str(ep["base_url"]) for h in ("127.0.0.1", "localhost", "::1"))
        if is_local:
            probe = self.probe_provider(card["id"])
            if not probe.get("online"):
                raise ProviderOfflineError(
                    f"本地翻译模型服务未启动或不可达 ({ep['base_url']})。请先在 LM Studio 启动服务器并加载 "
                    f"{model_id}（或通过「模型卡设置」切换商业 API / 使用「✨ 深度润色」交由当前对话智能体生成）。"
                )
            loaded = [m for m in probe.get("loaded_models", []) if m and "embed" not in m.lower()]
            if loaded and model_id not in loaded:
                hy = [m for m in loaded if "hy-mt" in m.lower() or "mt" in m.lower()]
                model_id = hy[0] if hy else loaded[0]

        payload: dict[str, Any] = {
            "model": model_id,
            "messages": rendered["messages"],
            "stream": False,
        }
        rec = rendered["recommended_params"]
        for k in ("temperature", "top_p", "max_tokens"):
            if k in rec:
                payload[k] = rec[k]
        if is_local:
            for k in ("top_k", "repetition_penalty"):
                if k in rec:
                    payload[k] = rec[k]

        limiter = FileRateLimiter(
            self.store.locks_dir / f"trans_{card['id']}.lock",
            rps=float(ep["rate_limit_rps"]),
        )
        max_attempts = 3
        last_err = ""
        for attempt in range(1, max_attempts + 1):
            limiter.acquire()
            try:
                resp = httpx.post(url, headers=headers, json=payload, timeout=float(ep["timeout_sec"]))
            except httpx.RequestError as exc:
                last_err = str(exc)
                if attempt < max_attempts:
                    backoff = 1.0 * (2 ** (attempt - 1))
                    print(f"[trans_registry] Retry {attempt}/{max_attempts} after {backoff}s: {exc}", file=sys.stderr)
                    time.sleep(backoff)
                    continue
                raise ProviderOfflineError(
                    f"Translation API unreachable at {url} (rate_limit={ep['rate_limit_rps']} rps): {last_err}"
                ) from exc

            if resp.status_code == 429:
                raise RateLimitError(
                    f"HTTP 429 Rate Limit from {url} (configured {ep['rate_limit_rps']} rps): {resp.text[:400]}"
                )
            if 500 <= resp.status_code < 600:
                last_err = f"HTTP {resp.status_code}: {resp.text[:300]}"
                if attempt < max_attempts:
                    backoff = 1.5 * (2 ** (attempt - 1))
                    print(f"[trans_registry] Retry {attempt}/{max_attempts} on {resp.status_code}", file=sys.stderr)
                    time.sleep(backoff)
                    continue
                raise RuntimeError(f"Translation API failed at {url}: {last_err}")
            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code} from {url}: {resp.text[:600]}")

            data = resp.json()
            text_out = ""
            choices = data.get("choices") or []
            if choices:
                text_out = ((choices[0].get("message") or {}).get("content") or "").strip()
            # Strip <think>...</think> if a reasoning model was loaded
            text_out = re.sub(r"<think>[\s\S]*?</think>", "", text_out).strip()
            return {
                "ok": True,
                "card_id": card["id"],
                "model_used": data.get("model") or model_id,
                "target_lang": target_lang,
                "mode": mode,
                "text": text_out,
                "usage": data.get("usage") or {},
            }

        raise RuntimeError(f"Translation failed: {last_err}")
