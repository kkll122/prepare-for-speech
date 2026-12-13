# -*- coding: utf-8 -*-
"""Language-Aware Printable Speaker Script & Bilingual Practice Handout PDF Exporter.

Coupled directly with the active translation (`trans`) model card:
- Exports strictly according to the user/agent-selected language(s), NOT hardcoded to EN/ZH.
- Supports two publication-grade print layouts rendered via headless Edge/Chrome:
  1. `bilingual_handout` (A4 Landscape, 1 slide per page):
     Top navy header bar (badge, language pair tag, title, timing/count pill) +
     Left column (16:9 slide preview PNG + Companion Language Script box) +
     Right column (Primary Speaking Language Script box) + auto-shrink zero-clipping script.
  2. `single_lang` (alias `pure_en` for backward compatibility; A4 Portrait, continuous flow):
     Single-language printable stage script in the selected language, separated by
     unmistakable `_____ PAGE XX / NN (PXX) _____` banners.

Both layouts automatically apply:
- **Bold (`<strong>`)** on all words in the user's Unfamiliar Vocabulary (`unfamiliar_vocab.json`)
  AND extracted Advanced Academic / Domain Vocabulary from enabled lexicon packs (plus explicit `**...**`).
- **Minimal-Unit Shaded Pills (`<span class="math-unit">`)** on mathematical/numerical/parameter/unit/standard-code
  atomic units across ALL languages (e.g., `14.4%`, `$4.6M`, `35`, `42`, `>90%`, `12×`, `1.6T`, `±5%`,
  `50 MPa`, `NB/T 10072`, `11.4.14`, plus explicit inline backticks `` `...` ``).
"""
from __future__ import annotations

import base64
import html
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from .lexicon_engine import LexiconEngine, simple_lemma_variants
from .state_store import StateStore, safe_slug, subprocess_no_window_kwargs

BROWSER_PATH_NAMES = (
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "microsoft-edge",
    "microsoft-edge-stable",
    "brave-browser",
    "msedge",
    "chrome",
)

CJK_LIKE_LANGS = {"zh", "zh-hant", "yue", "ja", "ko", "bo", "my", "th", "km", "lo"}
RTL_LANGS = {"ar", "he", "ug", "ur", "fa"}

FALLBACK_LANG_NAMES: dict[str, tuple[str, str]] = {
    "en": ("English", "英语"),
    "zh": ("Chinese", "中文"),
    "zh-hant": ("Traditional Chinese", "繁体中文"),
    "yue": ("Cantonese", "粤语"),
    "ja": ("Japanese", "日语"),
    "ko": ("Korean", "韩语"),
    "fr": ("French", "法语"),
    "de": ("German", "德语"),
    "es": ("Spanish", "西班牙语"),
    "pt": ("Portuguese", "葡萄牙语"),
    "ru": ("Russian", "俄语"),
    "ar": ("Arabic", "阿拉伯语"),
    "it": ("Italian", "意大利语"),
    "nl": ("Dutch", "荷兰语"),
    "vi": ("Vietnamese", "越南语"),
    "th": ("Thai", "泰语"),
    "id": ("Indonesian", "印尼语"),
}

# Minimal-unit regex for math / numeric / parameter / standard-code chips across languages.
MATH_UNIT_RE = re.compile(
    r"(?:"
    r"\b(?:GB|NB|DL|SL|ISO|IEC|IEEE|ASTM|ASCE|ANSI)(?:/[A-Z]+)?\s*\d{2,6}(?:[-–]\d{2,4})?\b"
    r"|"
    r"\b\d{1,2}\.\d{1,2}\.\d{1,3}\b"
    r"|"
    r"~?\$\d+(?:[.,]\d+)?[kKmMbBtT]?\+?(?:\s*[–—-]\s*~?\$?\d+(?:[.,]\d+)?[kKmMbBtT]?\+?)?"
    r"|"
    r"(?:[<>≤≥±~≈]\s*)?\d+(?:[.,]\d+)?%?(?:\s*[–—-]\s*\d+(?:[.,]\d+)?)?\s*(?:%|‰|×)"
    r"|"
    r"\b\d+(?:\.\d+)?/\d+(?:\.\d+)?\b"
    r"|"
    r"(?:[<>≤≥±~≈]\s*)?\d+(?:[.,]\d+)?(?:[kKmMbBtT]\b)?(?:\s*[–—-]\s*\d+(?:[.,]\d+)?(?:[kKmMbBtT]\b)?)?"
    r"(?:\s*(?:MPa|GPa|kPa|Pa|kW|MW|GW|kWh|MWh|GWh|WPM|wpm|Hz|kHz|MHz|GHz|mm|cm|km|m³|m3|m²|m2|m/s|kg|mg|ms|μs|ns|GB|MB|KB|TB|PB|GiB|MiB|fps|dB|°C|kV|mA|hrs|hr|min|sec)\b"
    r"|[kKmMbBtT]\b"
    r"|\s*(?:万亿|亿美元|万美元|万元|万|億|亿|倍|時間|小时|分钟|秒|毫米|兆帕))"
    r"|"
    r"(?:[<>≤≥±≈]\s*\d+(?:[.,]\d+)?|\b(?:[pP]|[rR]|[fF]\d?|[αβγλσΔθ])\s*[=<>≤≥]\s*\d+(?:[.,]\d+)?|\bR²\b)"
    r"|"
    r"\b\d{1,3}(?:,\d{3})+\b"
    r"|"
    r"\b\d+\.\d+\b"
    r"|"
    r"\b\d+\s*[–—]\s*\d+\b"
    r"|"
    r"\b(?!19\d\d\b)(?!20\d\d\b)\d{2,}\b"
    r")"
)

WORD_SCAN_RE = re.compile(r"\b[A-Za-z][A-Za-z'’-]{2,}\b")


def find_headless_browser() -> Path | None:
    """Locate a Chromium-based headless browser across Windows, macOS, and Linux."""
    env_browser = os.environ.get("PREPARE_FOR_SPEECH_BROWSER_PATH", "").strip()
    if env_browser:
        p = Path(env_browser).expanduser()
        if p.is_file():
            return p
        w = shutil.which(env_browser)
        if w:
            return Path(w)

    candidates: list[Path] = []
    if os.name == "nt":
        local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        candidates.extend([
            Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
            Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
            local_app / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
            Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
            local_app / "Google" / "Chrome" / "Application" / "chrome.exe",
        ])
    elif sys.platform == "darwin":
        candidates.extend([
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
            Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
            Path("/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"),
            Path.home() / "Applications" / "Google Chrome.app" / "Contents" / "MacOS" / "Google Chrome",
            Path.home() / "Applications" / "Microsoft Edge.app" / "Contents" / "MacOS" / "Microsoft Edge",
            Path("/opt/homebrew/bin/chromium"),
            Path("/usr/local/bin/chromium"),
        ])
    else:
        candidates.extend([
            Path("/usr/bin/google-chrome"),
            Path("/usr/bin/google-chrome-stable"),
            Path("/usr/bin/chromium"),
            Path("/usr/bin/chromium-browser"),
            Path("/usr/bin/microsoft-edge"),
            Path("/usr/bin/microsoft-edge-stable"),
            Path("/snap/bin/chromium"),
            Path("/opt/google/chrome/chrome"),
        ])

    for p in candidates:
        if p.is_file():
            return p
    for name in BROWSER_PATH_NAMES:
        found = shutil.which(name)
        if found:
            return Path(found)
    return None


def resolve_lang_meta(code: str, active_card: dict[str, Any] | None = None) -> dict[str, str]:
    c = (code or "en").strip()
    clow = c.lower()
    if active_card:
        for item in active_card.get("languages") or []:
            if str(item.get("code") or "").lower() == clow:
                return {
                    "code": str(item["code"]),
                    "name_en": str(item.get("name_en") or item["code"]),
                    "name_zh": str(item.get("name_zh") or item.get("name_en") or item["code"]),
                }
    if clow in FALLBACK_LANG_NAMES:
        ne, nz = FALLBACK_LANG_NAMES[clow]
        return {"code": c, "name_en": ne, "name_zh": nz}
    return {"code": c, "name_en": c.upper(), "name_zh": c.upper()}


def resolve_export_languages(
    deck: dict[str, Any],
    mode: str,
    primary_lang: str = "",
    companion_lang: str = "",
) -> tuple[str, str]:
    """Resolve (primary_speaking_lang, companion_lang) dynamically from deck & selected source/target languages."""
    slot = str(deck.get("source_lang") or deck.get("primary_slot") or "en").strip() or "en"
    tgt = str(deck.get("target_lang") or ("zh" if slot == "en" else "en")).strip()
    role = str(deck.get("active_role") or "").strip().lower()
    p = (primary_lang or "").strip()
    c = (companion_lang or "").strip()

    if not p:
        if mode == "pure_en":
            p = "en"
        elif role == "target" and tgt:
            p = tgt
        elif role == "source":
            p = slot
        elif slot == "en" and tgt.lower() in ("zh", "zh-hant"):
            p = "en"
        elif tgt and tgt.lower() != slot.lower():
            p = tgt
        else:
            p = slot

    if not c:
        if slot.lower() != p.lower():
            c = slot
        elif tgt and tgt.lower() != p.lower():
            c = tgt
        else:
            c = "zh" if p.lower() != "zh" else "en"

    return p, c


def parse_slide_range(spec: str, total: int) -> list[int]:
    if not spec or not spec.strip():
        return list(range(1, total + 1))
    picked: set[int] = set()
    for part in re.split(r"[,;\s]+", spec.strip()):
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            if a.strip().isdigit() and b.strip().isdigit():
                lo = max(1, min(total, int(a.strip())))
                hi = max(1, min(total, int(b.strip())))
                for n in range(min(lo, hi), max(lo, hi) + 1):
                    picked.add(n)
        elif part.isdigit():
            n = int(part)
            if 1 <= n <= total:
                picked.add(n)
    return sorted(picked) if picked else list(range(1, total + 1))


def _is_cjk_like(lang_code: str) -> bool:
    return (lang_code or "").lower() in CJK_LIKE_LANGS


def _is_rtl(lang_code: str) -> bool:
    return (lang_code or "").lower() in RTL_LANGS


def _count_text_metrics(text: str, lang_code: str, target_wpm: float) -> tuple[int, str, float]:
    """Return (unit_count, display_label, est_minutes) adapted to the script family."""
    clean = (text or "").replace("**", "").replace("*", "").replace("`", "").strip()
    if _is_cjk_like(lang_code):
        chars = len(re.sub(r"\s+", "", clean))
        cpm = max(140.0, float(target_wpm or 125.0) * 1.85)
        unit = "字" if lang_code.lower().startswith(("zh", "yue", "ja")) else "chars"
        return chars, f"{chars} {unit}", chars / cpm
    words = len(re.findall(r"[^\W_]+(?:['’-][^\W_]+)*", clean, re.UNICODE))
    wpm = max(60.0, float(target_wpm or 125.0))
    return words, f"{words} words", words / wpm


def _choose_font_style(text: str, lang_code: str, is_companion: bool) -> tuple[float, float]:
    clean = (text or "").replace("**", "").replace("*", "").replace("`", "")
    bullets = sum(1 for ln in clean.splitlines() if ln.strip().startswith(("- ", "• ")))
    if _is_cjk_like(lang_code):
        chars = len(re.sub(r"\s+", "", clean))
        eff = chars + bullets * 16
        if is_companion:
            if eff <= 210:
                return (10.2, 1.50)
            if eff <= 320:
                return (9.5, 1.45)
            if eff <= 430:
                return (8.9, 1.40)
            if eff <= 560:
                return (8.3, 1.35)
            return (7.7, 1.30)
        if eff <= 260:
            return (12.6, 1.56)
        if eff <= 400:
            return (11.6, 1.48)
        if eff <= 540:
            return (10.6, 1.42)
        return (9.6, 1.35)

    words = len(re.findall(r"[^\W_]+(?:['’-][^\W_]+)*", clean, re.UNICODE))
    eff = words + bullets * 8
    if is_companion:
        if eff <= 110:
            return (9.8, 1.48)
        if eff <= 170:
            return (9.1, 1.42)
        if eff <= 240:
            return (8.4, 1.36)
        return (7.8, 1.30)
    if eff <= 120:
        return (13.2, 1.56)
    if eff <= 175:
        return (12.2, 1.50)
    if eff <= 235:
        return (11.4, 1.44)
    if eff <= 290:
        return (10.6, 1.38)
    return (9.8, 1.33)


def _get_slide_script_for_lang(slide: dict[str, Any], deck: dict[str, Any], lang_code: str) -> str:
    scripts = slide.get("scripts") or {}
    if lang_code in scripts and str(scripts[lang_code] or "").strip():
        return str(scripts[lang_code]).strip()
    # Case-insensitive fallback lookup (e.g. zh-Hant vs zh-hant)
    clow = lang_code.lower()
    for k, v in scripts.items():
        if str(k).lower() == clow and str(v or "").strip():
            return str(v).strip()
    slot = str(slide.get("assigned_slot") or deck.get("primary_slot") or "en").lower()
    if clow == slot:
        return str(slide.get("raw_text") or "").strip()
    return ""


def _build_vocab_sets(
    lexicon: LexiconEngine,
    text: str,
    unfamiliar_entries: list[dict[str, Any]],
    include_unfamiliar: bool,
    include_advanced_vocab: bool,
) -> tuple[set[str], list[re.Pattern[str]], set[str]]:
    single_keys: set[str] = set()
    unfamiliar_keys: set[str] = set()
    phrases: list[str] = []

    def _add_term(term: str, is_unfamiliar: bool = False) -> None:
        t = (term or "").strip()
        if not t or len(t) < 2:
            return
        is_latin_word = bool(re.fullmatch(r"[A-Za-z][A-Za-z'’-]{2,}", t))
        if is_latin_word:
            for v in simple_lemma_variants(t):
                single_keys.add(v)
                if is_unfamiliar:
                    unfamiliar_keys.add(v)
            single_keys.add(t.lower())
            if is_unfamiliar:
                unfamiliar_keys.add(t.lower())
        else:
            phrases.append(t)

    if include_unfamiliar:
        for u in unfamiliar_entries:
            _add_term(str(u.get("term") or ""), is_unfamiliar=True)
            if u.get("lemma"):
                _add_term(str(u["lemma"]), is_unfamiliar=True)

    if include_advanced_vocab and text.strip():
        extracted = lexicon.extract_vocabulary(text, include_heuristic=True, hide_mastered=False, max_items=60)
        for it in (extracted.get("academic_advanced") or []) + (extracted.get("domain_terms") or []):
            if str(it.get("source") or "") == "pattern:standard_code":
                continue
            _add_term(str(it.get("term") or ""), is_unfamiliar=False)
            if it.get("matched_surface"):
                _add_term(str(it["matched_surface"]), is_unfamiliar=False)

    uniq_phrases = sorted({p for p in phrases if len(p) >= 2}, key=len, reverse=True)
    phrase_res: list[re.Pattern[str]] = []
    for p in uniq_phrases:
        if re.search(r"[A-Za-z]", p):
            phrase_res.append(re.compile(r"\b" + re.escape(p) + r"\b", re.IGNORECASE))
        else:
            phrase_res.append(re.compile(re.escape(p)))
    return single_keys, phrase_res, unfamiliar_keys


def _apply_bold_vocab_plain(
    plain: str,
    single_keys: set[str],
    phrase_res: list[re.Pattern[str]],
    unfamiliar_keys: set[str],
    already_bold: bool,
    stats: dict[str, int],
) -> str:
    if already_bold or (not single_keys and not phrase_res):
        return html.escape(plain)

    spans: list[tuple[int, int, str]] = []
    for prx in phrase_res:
        for m in prx.finditer(plain):
            s, e = m.start(), m.end()
            if any(not (e <= os or s >= oe) for os, oe, _ in spans):
                continue
            spans.append((s, e, "vocab-bold"))

    for m in WORD_SCAN_RE.finditer(plain):
        s, e = m.start(), m.end()
        if any(not (e <= os or s >= oe) for os, oe, _ in spans):
            continue
        tok = m.group(0)
        low = tok.lower()
        variants = simple_lemma_variants(tok)
        if low in single_keys or any(v in single_keys for v in variants):
            is_unf = low in unfamiliar_keys or any(v in unfamiliar_keys for v in variants)
            spans.append((s, e, "vocab-bold vocab-unf" if is_unf else "vocab-bold"))

    if not spans:
        return html.escape(plain)

    spans.sort(key=lambda x: x[0])
    out: list[str] = []
    pos = 0
    for s, e, cls in spans:
        if s > pos:
            out.append(html.escape(plain[pos:s]))
        stats["bold_vocab_hits"] += 1
        out.append(f'<strong class="{cls}">{html.escape(plain[s:e])}</strong>')
        pos = e
    if pos < len(plain):
        out.append(html.escape(plain[pos:]))
    return "".join(out)


def _render_plain_with_math_and_vocab(
    plain: str,
    single_keys: set[str],
    phrase_res: list[re.Pattern[str]],
    unfamiliar_keys: set[str],
    *,
    highlight_math: bool,
    apply_vocab_bold: bool,
    already_bold: bool,
    stats: dict[str, int],
) -> str:
    if not highlight_math:
        return (
            _apply_bold_vocab_plain(plain, single_keys, phrase_res, unfamiliar_keys, already_bold, stats)
            if apply_vocab_bold
            else html.escape(plain)
        )

    out: list[str] = []
    pos = 0
    for m in MATH_UNIT_RE.finditer(plain):
        if m.start() > pos:
            seg = plain[pos : m.start()]
            out.append(
                _apply_bold_vocab_plain(seg, single_keys, phrase_res, unfamiliar_keys, already_bold, stats)
                if apply_vocab_bold
                else html.escape(seg)
            )
        stats["math_unit_hits"] += 1
        out.append(f'<span class="math-unit">{html.escape(m.group(0))}</span>')
        pos = m.end()
    if pos < len(plain):
        seg = plain[pos:]
        out.append(
            _apply_bold_vocab_plain(seg, single_keys, phrase_res, unfamiliar_keys, already_bold, stats)
            if apply_vocab_bold
            else html.escape(seg)
        )
    return "".join(out)


MD_TOKEN_RE = re.compile(r"(\*\*[^*]+\*\*|`[^`]+`|\*[^*\n]+\*)")


def _render_bold_inner(inner: str, *, highlight_math: bool, stats: dict[str, int]) -> str:
    out: list[str] = []
    pos = 0
    for m in re.finditer(r"`([^`]+)`", inner):
        if m.start() > pos:
            out.append(
                _render_plain_with_math_and_vocab(
                    inner[pos : m.start()],
                    set(),
                    [],
                    set(),
                    highlight_math=highlight_math,
                    apply_vocab_bold=False,
                    already_bold=True,
                    stats=stats,
                )
            )
        stats["math_unit_hits"] += 1
        out.append(f'<span class="math-unit">{html.escape(m.group(1))}</span>')
        pos = m.end()
    if pos < len(inner):
        out.append(
            _render_plain_with_math_and_vocab(
                inner[pos:],
                set(),
                [],
                set(),
                highlight_math=highlight_math,
                apply_vocab_bold=False,
                already_bold=True,
                stats=stats,
            )
        )
    return "".join(out)


def render_annotated_inline(
    text: str,
    single_keys: set[str],
    phrase_res: list[re.Pattern[str]],
    unfamiliar_keys: set[str],
    *,
    highlight_math: bool = True,
    apply_vocab_bold: bool = True,
    stats: dict[str, int],
) -> str:
    out: list[str] = []
    pos = 0
    for m in MD_TOKEN_RE.finditer(text):
        if m.start() > pos:
            out.append(
                _render_plain_with_math_and_vocab(
                    text[pos : m.start()],
                    single_keys,
                    phrase_res,
                    unfamiliar_keys,
                    highlight_math=highlight_math,
                    apply_vocab_bold=apply_vocab_bold,
                    already_bold=False,
                    stats=stats,
                )
            )
        tok = m.group(0)
        if tok.startswith("`") and tok.endswith("`"):
            stats["math_unit_hits"] += 1
            out.append(f'<span class="math-unit">{html.escape(tok[1:-1])}</span>')
        elif tok.startswith("**") and tok.endswith("**"):
            out.append(f"<strong>{_render_bold_inner(tok[2:-2], highlight_math=highlight_math, stats=stats)}</strong>")
        elif tok.startswith("*") and tok.endswith("*"):
            out.append(
                "<em>"
                + _render_plain_with_math_and_vocab(
                    tok[1:-1],
                    single_keys,
                    phrase_res,
                    unfamiliar_keys,
                    highlight_math=highlight_math,
                    apply_vocab_bold=apply_vocab_bold,
                    already_bold=False,
                    stats=stats,
                )
                + "</em>"
            )
        pos = m.end()
    if pos < len(text):
        out.append(
            _render_plain_with_math_and_vocab(
                text[pos:],
                single_keys,
                phrase_res,
                unfamiliar_keys,
                highlight_math=highlight_math,
                apply_vocab_bold=apply_vocab_bold,
                already_bold=False,
                stats=stats,
            )
        )
    return "".join(out)


def render_script_blocks_html(
    text: str,
    single_keys: set[str],
    phrase_res: list[re.Pattern[str]],
    unfamiliar_keys: set[str],
    *,
    highlight_math: bool = True,
    apply_vocab_bold: bool = True,
    empty_hint: str = "(No script content yet)",
    stats: dict[str, int],
) -> str:
    paras = [p.strip() for p in re.split(r"\n\s*\n+", (text or "").strip()) if p.strip()]
    if not paras:
        return f'<p class="empty-note">{html.escape(empty_hint)}</p>'
    blocks: list[str] = []
    for p in paras:
        lines = [ln.strip() for ln in p.splitlines() if ln.strip()]
        cur_ul: list[str] = []
        for ln in lines:
            if ln.startswith(("- ", "• ")):
                cur_ul.append(
                    "<li>"
                    + render_annotated_inline(
                        ln[2:].strip(),
                        single_keys,
                        phrase_res,
                        unfamiliar_keys,
                        highlight_math=highlight_math,
                        apply_vocab_bold=apply_vocab_bold,
                        stats=stats,
                    )
                    + "</li>"
                )
            else:
                if cur_ul:
                    blocks.append("<ul>" + "".join(cur_ul) + "</ul>")
                    cur_ul = []
                blocks.append(
                    "<p>"
                    + render_annotated_inline(
                        ln,
                        single_keys,
                        phrase_res,
                        unfamiliar_keys,
                        highlight_math=highlight_math,
                        apply_vocab_bold=apply_vocab_bold,
                        stats=stats,
                    )
                    + "</p>"
                )
        if cur_ul:
            blocks.append("<ul>" + "".join(cur_ul) + "</ul>")
    return "\n".join(blocks)


def _build_bilingual_handout_html(
    deck: dict[str, Any],
    slides: list[dict[str, Any]],
    lexicon: LexiconEngine,
    unfamiliar_entries: list[dict[str, Any]],
    *,
    primary_meta: dict[str, str],
    companion_meta: dict[str, str],
    target_wpm: float,
    include_unfamiliar: bool,
    include_advanced_vocab: bool,
    highlight_math: bool,
    stats: dict[str, int],
    missing_primary: list[str],
    missing_companion: list[str],
) -> str:
    total = len(slides)
    deck_name = deck.get("deck_name", deck["deck_id"])
    p_code, c_code = primary_meta["code"], companion_meta["code"]
    p_dir = ' dir="rtl"' if _is_rtl(p_code) else ""
    c_dir = ' dir="rtl"' if _is_rtl(c_code) else ""
    pair_tag = f"{p_code.upper()} ⇄ {c_code.upper()}"
    pages_html: list[str] = []

    for p_idx, s in enumerate(slides, 1):
        p_txt = _get_slide_script_for_lang(s, deck, p_code)
        c_txt = _get_slide_script_for_lang(s, deck, c_code)
        if not p_txt:
            missing_primary.append(s["code"])
        if not c_txt:
            missing_companion.append(s["code"])

        _, p_cnt_label, p_min = _count_text_metrics(p_txt, p_code, target_wpm)
        p_pt, p_lh = _choose_font_style(p_txt or "(empty)", p_code, is_companion=False)
        c_pt, c_lh = _choose_font_style(c_txt or "(empty)", c_code, is_companion=True)

        p_sk, p_pr, p_uk = _build_vocab_sets(
            lexicon, p_txt, unfamiliar_entries, include_unfamiliar=include_unfamiliar, include_advanced_vocab=include_advanced_vocab
        )
        c_sk, c_pr, c_uk = _build_vocab_sets(
            lexicon, c_txt, unfamiliar_entries, include_unfamiliar=include_unfamiliar, include_advanced_vocab=(include_advanced_vocab and c_code.lower() == "en")
        )

        p_html = render_script_blocks_html(
            p_txt,
            p_sk,
            p_pr,
            p_uk,
            highlight_math=highlight_math,
            apply_vocab_bold=True,
            empty_hint=f"（本页尚未生成 {primary_meta['name_zh']} [{p_code}] 讲稿，可勾选「缺稿自动调用翻译模型卡补全」或由主智能体植入）",
            stats=stats,
        )
        c_html = render_script_blocks_html(
            c_txt,
            c_sk,
            c_pr,
            c_uk,
            highlight_math=highlight_math,
            apply_vocab_bold=bool(c_sk or c_pr),
            empty_hint=f"（本页尚未生成 {companion_meta['name_zh']} [{c_code}] 对照稿，可勾选「缺稿自动调用翻译模型卡补全」或由主智能体植入）",
            stats=stats,
        )

        img_path = s.get("image_path")
        if img_path and Path(img_path).exists():
            img_uri = Path(img_path).resolve().as_uri()
            preview_block = f'<img src="{img_uri}" alt="{html.escape(s["code"])}" />'
        else:
            raw_preview = html.escape((s.get("raw_text") or "（无预览图）")[:420])
            preview_block = f'<div class="preview-fallback"><div class="pf-title">{html.escape(s["code"])} · {html.escape(s["title"])}</div><pre>{raw_preview}</pre></div>'

        badge = f"{s['code']} / {deck.get('slide_count', total)}"
        timing_str = f"~{p_min:.1f} min · {p_cnt_label}"

        pages_html.append(f"""
<section class="page">
  <header class="top-bar">
    <div class="top-left">
      <span class="slide-badge">{html.escape(badge)}</span>
      <span class="part-tag">{html.escape(pair_tag)}</span>
      <span class="slide-title">{html.escape(s.get('title') or s['code'])}</span>
    </div>
    <div class="timing-pill">{html.escape(timing_str)}</div>
  </header>
  <div class="body-grid">
    <div class="left-col">
      <div class="preview-frame">{preview_block}</div>
      <div class="zh-box">
        <div class="box-kicker">对照讲稿 · {html.escape(companion_meta['name_zh'])}（{html.escape(companion_meta['name_en'])} · {html.escape(c_code)}）</div>
        <div class="zh-content"{c_dir} style="font-size:{c_pt:.1f}pt; line-height:{c_lh:.2f};">
          {c_html}
        </div>
      </div>
    </div>
    <div class="right-col">
      <div class="en-header">
        <span class="en-kicker">SPOKEN SCRIPT · {html.escape(primary_meta['name_en'].upper())} ({html.escape(primary_meta['name_zh'])} · {html.escape(p_code)})</span>
        <span class="en-meta">粗体 = 陌生词 &amp; 高级词 · <span class="math-unit">底纹</span> = 数学/参数最小单元</span>
      </div>
      <div class="en-content"{p_dir} style="font-size:{p_pt:.1f}pt; line-height:{p_lh:.2f};">
        {p_html}
      </div>
    </div>
  </div>
  <footer class="foot-bar">
    <span>{html.escape(deck_name)} · Prepare for Speech ({html.escape(primary_meta['name_zh'])} ⇄ {html.escape(companion_meta['name_zh'])})</span>
    <span>Printed Handout Page {p_idx} / {total}</span>
  </footer>
</section>
""")

    return f"""<!DOCTYPE html>
<html lang="{html.escape(p_code)}">
<head>
<meta charset="utf-8" />
<title>{html.escape(deck_name)} — {html.escape(primary_meta['name_zh'])} ⇄ {html.escape(companion_meta['name_zh'])} Handout</title>
<style>
  @page {{ size: A4 landscape; margin: 0; }}
  * {{ box-sizing: border-box; -webkit-print-color-adjust: exact; print-color-adjust: exact; }}
  html, body {{
    margin: 0; padding: 0; background: #FFFFFF; color: #111827;
    font-family: "Segoe UI", -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", "Noto Sans CJK SC", "Source Han Sans SC", "WenQuanYi Micro Hei", "Yu Gothic UI", "Malgun Gothic", Arial, sans-serif;
  }}
  .page {{
    width: 297mm; height: 210mm; padding: 7.5mm 9mm 6.5mm 9mm;
    display: flex; flex-direction: column;
    page-break-after: always; break-after: page;
    overflow: hidden; background: #FFFFFF;
  }}
  .page:last-child {{ page-break-after: auto; break-after: auto; }}
  .top-bar {{
    display: flex; align-items: center; justify-content: space-between; gap: 4mm;
    padding-bottom: 2.2mm; border-bottom: 1.8px solid #0E2841; margin-bottom: 2.8mm; flex: 0 0 auto;
  }}
  .top-left {{ display: flex; align-items: center; gap: 2.4mm; min-width: 0; overflow: hidden; }}
  .slide-badge {{
    flex: 0 0 auto; font-size: 9.2pt; font-weight: 700; color: #FFFFFF;
    background: #0E2841; padding: 0.9mm 2.8mm; border-radius: 1.4mm; letter-spacing: 0.2px;
  }}
  .part-tag {{
    flex: 0 0 auto; font-size: 8.2pt; font-weight: 700; color: #156082;
    background: #EDF5F9; border: 0.8px solid #C1DCE8; padding: 0.6mm 2.2mm; border-radius: 1.2mm;
  }}
  .slide-title {{
    font-size: 10.6pt; font-weight: 700; color: #0E2841;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }}
  .timing-pill {{
    flex: 0 0 auto; font-size: 8.6pt; font-weight: 600; color: #1E3A5F;
    background: #F1F5F9; border: 0.8px solid #CBD5E1; padding: 0.8mm 2.8mm;
    border-radius: 999px; white-space: nowrap;
  }}
  .body-grid {{
    flex: 1 1 auto; display: grid; grid-template-columns: 120mm 1fr; gap: 5.5mm; min-height: 0;
  }}
  .left-col {{ display: flex; flex-direction: column; gap: 3.5mm; min-height: 0; }}
  .preview-frame {{
    flex: 0 0 auto; width: 120mm; height: 67.5mm;
    border: 1px solid #B8C7D6; border-radius: 1.8mm; overflow: hidden;
    background: #F8FAFC; box-shadow: 0 0.5mm 1.5mm rgba(14, 40, 65, 0.08);
  }}
  .preview-frame img {{ width: 100%; height: 100%; display: block; object-fit: contain; }}
  .preview-fallback {{ padding: 3mm 4mm; height: 100%; overflow: hidden; }}
  .preview-fallback .pf-title {{ font-size: 9pt; font-weight: 700; color: #0E2841; margin-bottom: 1.5mm; }}
  .preview-fallback pre {{ margin: 0; font-size: 7.5pt; white-space: pre-wrap; color: #334155; font-family: inherit; }}
  .zh-box {{
    flex: 1 1 auto; min-height: 0; background: #F8FAFC;
    border: 1px solid #D3DEE9; border-top: 2.2px solid #156082; border-radius: 1.8mm;
    padding: 3mm 3.8mm; display: flex; flex-direction: column; overflow: hidden;
  }}
  .box-kicker {{
    flex: 0 0 auto; font-size: 8.2pt; font-weight: 700; color: #156082; letter-spacing: 0.3px;
    padding-bottom: 1.4mm; margin-bottom: 1.8mm; border-bottom: 0.7px solid #DCE5EE;
  }}
  .zh-content {{ flex: 1 1 auto; min-height: 0; color: #1E293B; overflow: hidden; }}
  .zh-content p {{ margin: 0 0 1.9mm 0; }}
  .zh-content ul {{ margin: 0 0 1.8mm 0; padding-left: 4.2mm; }}
  .zh-content li {{ margin-bottom: 1.4mm; }}
  .zh-content li:last-child, .zh-content p:last-child {{ margin-bottom: 0; }}
  .zh-content strong {{ color: #0E2841; font-weight: 700; }}
  .right-col {{
    min-height: 0; background: #FFFFFF;
    border: 1.1px solid #C2D4E4; border-left: 3.5px solid #0E2841; border-radius: 1.8mm;
    padding: 3.8mm 5.2mm; display: flex; flex-direction: column; overflow: hidden;
  }}
  .en-header {{
    flex: 0 0 auto; display: flex; justify-content: space-between; align-items: baseline; gap: 3mm;
    padding-bottom: 1.6mm; margin-bottom: 2.6mm; border-bottom: 0.9px solid #DCE5EE;
  }}
  .en-kicker {{ font-size: 8.4pt; font-weight: 700; color: #0E2841; letter-spacing: 0.5px; }}
  .en-meta {{ font-size: 7.6pt; font-weight: 600; color: #475569; white-space: nowrap; }}
  .en-content {{ flex: 1 1 auto; min-height: 0; color: #111827; overflow: hidden; }}
  .en-content p {{ margin: 0 0 2.8mm 0; }}
  .en-content ul {{ margin: 0 0 2.6mm 0; padding-left: 4.8mm; }}
  .en-content li {{ margin-bottom: 2.2mm; }}
  .en-content li:last-child, .en-content p:last-child {{ margin-bottom: 0; }}
  .en-content strong, .vocab-bold {{ color: #0E2841; font-weight: 700; }}
  .vocab-unf {{ text-decoration: underline dotted #B45309; text-underline-offset: 2px; }}
  .math-unit {{
    font-family: "SF Mono", "Consolas", "JetBrains Mono", "DejaVu Sans Mono", "Segoe UI", monospace;
    font-size: 0.92em;
    background: #EAF2FA;
    color: #0D4E6B;
    border: 0.45px solid #C6DCEF;
    padding: 0.15mm 1.05mm;
    border-radius: 0.85mm;
    font-weight: 600;
    white-space: nowrap;
  }}
  .empty-note {{ color: #64748B; font-style: italic; }}
  .foot-bar {{
    flex: 0 0 auto; display: flex; justify-content: space-between; align-items: center;
    margin-top: 2.2mm; padding-top: 1.2mm; border-top: 0.7px solid #E2E8F0;
    font-size: 7.6pt; color: #64748B;
  }}
</style>
</head>
<body>
{''.join(pages_html)}
<script>
document.querySelectorAll(".zh-content, .en-content").forEach((el) => {{
  const isZh = el.classList.contains("zh-content");
  const minPt = isZh ? 7.4 : 9.0;
  let pt = parseFloat(el.style.fontSize) || (isZh ? 9.5 : 12.0);
  let lh = parseFloat(el.style.lineHeight) || 1.42;
  let guard = 0;
  while (el.scrollHeight > el.clientHeight + 1 && pt > minPt && guard < 36) {{
    pt = Math.max(minPt, +(pt - 0.25).toFixed(2));
    lh = Math.max(1.25, +(lh - 0.015).toFixed(3));
    el.style.fontSize = pt + "pt";
    el.style.lineHeight = String(lh);
    guard++;
  }}
}});
</script>
</body>
</html>
"""


def _build_single_lang_html(
    deck: dict[str, Any],
    slides: list[dict[str, Any]],
    lexicon: LexiconEngine,
    unfamiliar_entries: list[dict[str, Any]],
    *,
    primary_meta: dict[str, str],
    target_wpm: float,
    include_unfamiliar: bool,
    include_advanced_vocab: bool,
    highlight_math: bool,
    include_vocab_appendix: bool,
    stats: dict[str, int],
    missing_primary: list[str],
) -> str:
    deck_name = deck.get("deck_name", deck["deck_id"])
    total_slides = deck.get("slide_count", len(slides))
    p_code = primary_meta["code"]
    p_dir = ' dir="rtl"' if _is_rtl(p_code) else ""
    total_units = 0
    total_min = 0.0
    sections_html: list[str] = []

    for s in slides:
        txt = _get_slide_script_for_lang(s, deck, p_code)
        if not txt:
            missing_primary.append(s["code"])
        cnt, cnt_label, mins = _count_text_metrics(txt, p_code, target_wpm)
        total_units += cnt
        total_min += mins

        single_keys, phrase_res, unf_keys = _build_vocab_sets(
            lexicon, txt, unfamiliar_entries, include_unfamiliar=include_unfamiliar, include_advanced_vocab=include_advanced_vocab
        )
        body_html = render_script_blocks_html(
            txt,
            single_keys,
            phrase_res,
            unf_keys,
            highlight_math=highlight_math,
            apply_vocab_bold=True,
            empty_hint=f"（本页尚未生成 {primary_meta['name_zh']} [{p_code}] 讲稿，可勾选「缺稿自动调用翻译模型卡补全」或由主智能体植入）",
            stats=stats,
        )
        title_clean = (s.get("title") or s["code"]).strip()
        sections_html.append(f"""
<article class="slide-sec">
  <div class="page-sep">
    <span class="sep-text">_____ PAGE {s['index']:02d} / {total_slides:02d} ({html.escape(s['code'])}) _____</span>
    <span class="sep-title">{html.escape(title_clean)}</span>
    <span class="sep-meta">{html.escape(cnt_label)} · ~{mins:.1f} min</span>
  </div>
  <div class="en-flow"{p_dir}>
    {body_html}
  </div>
</article>
""")

    appendix_html = ""
    if include_vocab_appendix and unfamiliar_entries:
        rows = []
        for u in unfamiliar_entries:
            ipa_s = " · ".join(x for x in (u.get("ipa", ""), u.get("stress", "")) if x)
            exp = " ".join(x for x in (u.get("zh", ""), u.get("explanation", "")) if x)
            rows.append(
                f"<tr><td><strong>{html.escape(u.get('term', ''))}</strong></td>"
                f"<td><code>{html.escape(ipa_s)}</code></td>"
                f"<td>{html.escape(exp or '—')}</td>"
                f"<td>{html.escape(u.get('slide_code', ''))}</td></tr>"
            )
        appendix_html = f"""
<section class="appendix">
  <div class="page-sep">
    <span class="sep-text">_____ APPENDIX · UNFAMILIAR VOCABULARY ({len(unfamiliar_entries)}) _____</span>
  </div>
  <table class="vocab-tbl">
    <thead><tr><th>Term</th><th>IPA / Stress</th><th>Gloss &amp; Explanation</th><th>Slide</th></tr></thead>
    <tbody>{''.join(rows)}</tbody>
  </table>
</section>
"""

    unit_name = "字" if _is_cjk_like(p_code) and p_code.lower().startswith(("zh", "yue", "ja")) else ("chars" if _is_cjk_like(p_code) else "words")
    return f"""<!DOCTYPE html>
<html lang="{html.escape(p_code)}">
<head>
<meta charset="utf-8" />
<title>{html.escape(deck_name)} — {html.escape(primary_meta['name_zh'])} ({html.escape(primary_meta['name_en'])}) Script</title>
<style>
  @page {{
    size: A4 portrait;
    margin: 13mm 15mm 14mm 15mm;
  }}
  * {{ box-sizing: border-box; -webkit-print-color-adjust: exact; print-color-adjust: exact; }}
  html, body {{
    margin: 0; padding: 0; background: #FFFFFF; color: #111827;
    font-family: "Segoe UI", -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", "Noto Sans CJK SC", "Source Han Sans SC", "WenQuanYi Micro Hei", "Yu Gothic UI", "Malgun Gothic", Arial, sans-serif;
    font-size: 11.2pt; line-height: 1.62;
  }}
  .doc-head {{
    border-bottom: 2px solid #0E2841; padding-bottom: 3mm; margin-bottom: 5mm;
    display: flex; flex-direction: column; gap: 1.5mm;
  }}
  .doc-title {{ font-size: 14pt; font-weight: 700; color: #0E2841; }}
  .doc-meta {{
    display: flex; flex-wrap: wrap; justify-content: space-between; gap: 3mm;
    font-size: 8.6pt; color: #475569;
  }}
  .slide-sec {{ margin-bottom: 5.5mm; }}
  .page-sep {{
    display: flex; flex-wrap: wrap; align-items: baseline; gap: 2.5mm;
    margin: 4.5mm 0 2.6mm 0; padding: 1.5mm 2.8mm;
    background: #F1F6FA; border-top: 1.2px solid #0E2841; border-bottom: 0.8px solid #CBD5E1;
    border-radius: 1mm;
    page-break-after: avoid; break-after: avoid;
  }}
  .sep-text {{
    font-family: "SF Mono", "Consolas", "JetBrains Mono", "DejaVu Sans Mono", "Segoe UI", monospace;
    font-size: 9.2pt; font-weight: 700; color: #0E2841; letter-spacing: 0.4px;
  }}
  .sep-title {{ font-size: 9.4pt; font-weight: 700; color: #156082; flex: 1 1 auto; }}
  .sep-meta {{ font-size: 8.2pt; color: #475569; font-weight: 600; white-space: nowrap; }}
  .en-flow p {{ margin: 0 0 2.6mm 0; }}
  .en-flow ul {{ margin: 0 0 2.6mm 0; padding-left: 5.5mm; }}
  .en-flow li {{ margin-bottom: 1.8mm; }}
  .en-flow strong, .vocab-bold {{ color: #0E2841; font-weight: 700; }}
  .vocab-unf {{ text-decoration: underline dotted #B45309; text-underline-offset: 2px; }}
  .math-unit {{
    font-family: "SF Mono", "Consolas", "JetBrains Mono", "DejaVu Sans Mono", "Segoe UI", monospace;
    font-size: 0.92em;
    background: #EAF2FA;
    color: #0D4E6B;
    border: 0.45px solid #C6DCEF;
    padding: 0.15mm 1.05mm;
    border-radius: 0.85mm;
    font-weight: 600;
    white-space: nowrap;
  }}
  .empty-note {{ color: #64748B; font-style: italic; }}
  .appendix {{ page-break-before: always; break-before: page; }}
  .vocab-tbl {{ width: 100%; border-collapse: collapse; font-size: 9pt; margin-top: 2mm; }}
  .vocab-tbl th, .vocab-tbl td {{ border: 0.6px solid #CBD5E1; padding: 1.6mm 2.2mm; text-align: left; vertical-align: top; }}
  .vocab-tbl th {{ background: #EDF5F9; color: #0E2841; font-weight: 700; }}
</style>
</head>
<body>
  <header class="doc-head">
    <div class="doc-title">{html.escape(deck_name)} — {html.escape(primary_meta['name_zh'])} ({html.escape(primary_meta['name_en'])}) Spoken Script</div>
    <div class="doc-meta">
      <span>{len(slides)} Slides · {total_units} {unit_name} · ~{total_min:.1f} min · 语种: {html.escape(p_code)}</span>
      <span><strong>Bold</strong> = 陌生词 &amp; 高级词 · <span class="math-unit">底纹</span> = 数学/参数最小单元</span>
    </div>
  </header>
  {''.join(sections_html)}
  {appendix_html}
</body>
</html>
"""


def export_printable_pdf(
    *,
    deck: dict[str, Any],
    store: StateStore,
    lexicon: LexiconEngine,
    active_card: dict[str, Any] | None = None,
    mode: str = "bilingual_handout",
    primary_lang: str = "",
    companion_lang: str = "",
    output_path: str = "",
    target_wpm: float = 125.0,
    include_unfamiliar: bool = True,
    include_advanced_vocab: bool = True,
    highlight_math: bool = True,
    include_vocab_appendix: bool = False,
    slide_range: str = "",
    return_base64: bool = False,
) -> dict[str, Any]:
    """Generate a language-aware printable PDF (`bilingual_handout` or `single_lang` / `pure_en`)."""
    norm_mode = "single_lang" if mode in ("single_lang", "pure_en", "pure_script") else mode
    if norm_mode not in ("bilingual_handout", "single_lang"):
        raise ValueError("mode must be 'bilingual_handout' or 'single_lang' (alias 'pure_en').")

    all_slides = deck.get("slides") or []
    if not all_slides:
        raise ValueError("Deck has no slides to export.")
    selected_indices = parse_slide_range(slide_range, len(all_slides))
    slides = [all_slides[i - 1] for i in selected_indices]

    p_code, c_code = resolve_export_languages(deck, mode=mode, primary_lang=primary_lang, companion_lang=companion_lang)
    p_meta = resolve_lang_meta(p_code, active_card)
    c_meta = resolve_lang_meta(c_code, active_card)

    unfamiliar_entries = lexicon.list_unfamiliar_words() if include_unfamiliar else []
    stats = {"bold_vocab_hits": 0, "math_unit_hits": 0}
    missing_primary: list[str] = []
    missing_companion: list[str] = []

    if norm_mode == "bilingual_handout":
        html_doc = _build_bilingual_handout_html(
            deck,
            slides,
            lexicon,
            unfamiliar_entries,
            primary_meta=p_meta,
            companion_meta=c_meta,
            target_wpm=target_wpm,
            include_unfamiliar=include_unfamiliar,
            include_advanced_vocab=include_advanced_vocab,
            highlight_math=highlight_math,
            stats=stats,
            missing_primary=missing_primary,
            missing_companion=missing_companion,
        )
        lang_tag = f"{safe_slug(p_code, 12)}_{safe_slug(c_code, 12)}"
    else:
        html_doc = _build_single_lang_html(
            deck,
            slides,
            lexicon,
            unfamiliar_entries,
            primary_meta=p_meta,
            target_wpm=target_wpm,
            include_unfamiliar=include_unfamiliar,
            include_advanced_vocab=include_advanced_vocab,
            highlight_math=highlight_math,
            include_vocab_appendix=include_vocab_appendix,
            stats=stats,
            missing_primary=missing_primary,
        )
        lang_tag = safe_slug(p_code, 12)

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    base_slug = safe_slug(deck.get("deck_name") or deck["deck_id"], max_len=36)
    if output_path and output_path.strip():
        pdf_out = Path(output_path).expanduser().resolve()
        if pdf_out.suffix.lower() != ".pdf":
            pdf_out = pdf_out.with_suffix(".pdf")
        pdf_out.parent.mkdir(parents=True, exist_ok=True)
        html_out = pdf_out.with_suffix(".html")
    else:
        store.exports_dir.mkdir(parents=True, exist_ok=True)
        fname = f"{base_slug}_{norm_mode}_{lang_tag}_{ts}"
        pdf_out = store.exports_dir / f"{fname}.pdf"
        html_out = store.exports_dir / f"{fname}.html"

    html_out.write_text(html_doc, encoding="utf-8")

    browser = find_headless_browser()
    if browser is None:
        return {
            "ok": False,
            "error": "headless_browser_not_found",
            "detail": "Microsoft Edge / Google Chrome executable not found; saved printable HTML instead.",
            "html_path": str(html_out),
            "mode": norm_mode,
            "primary_lang": p_meta,
            "companion_lang": c_meta if norm_mode == "bilingual_handout" else None,
            "stats": stats,
        }

    base_args = [
        "--disable-gpu",
        "--no-pdf-header-footer",
        f"--print-to-pdf={pdf_out}",
        html_out.resolve().as_uri(),
    ]
    attempts = [
        [str(browser), "--headless=new", *base_args],
        [str(browser), "--headless=new", "--no-sandbox", *base_args],
        [str(browser), "--headless", "--no-sandbox", *base_args],
    ]
    if os.name == "nt":
        # On Windows --no-sandbox is unnecessary; keep --headless fallback for older Edge/Chrome
        attempts = [
            [str(browser), "--headless=new", *base_args],
            [str(browser), "--headless", *base_args],
        ]
    proc = None
    for cmd in attempts:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            **subprocess_no_window_kwargs(),
        )
        if proc.returncode == 0 and pdf_out.exists() and pdf_out.stat().st_size > 200:
            break
    if proc is None or proc.returncode != 0 or not pdf_out.exists():
        err_out = (proc.stderr if proc else "")[:400]
        raise RuntimeError(f"PDF print failed (rc={proc.returncode if proc else -1}): {err_out}")

    page_count = len(slides) if norm_mode == "bilingual_handout" else 0
    try:
        try:
            import pymupdf as fitz  # type: ignore
        except ImportError:
            import fitz  # type: ignore

        with fitz.open(str(pdf_out)) as doc:
            page_count = doc.page_count
    except Exception:
        pass

    size_bytes = pdf_out.stat().st_size
    result: dict[str, Any] = {
        "ok": True,
        "deck_id": deck["deck_id"],
        "deck_name": deck.get("deck_name", deck["deck_id"]),
        "mode": norm_mode,
        "primary_lang": p_meta,
        "companion_lang": c_meta if norm_mode == "bilingual_handout" else None,
        "slide_count": len(slides),
        "page_count": page_count,
        "pdf_path": str(pdf_out),
        "html_path": str(html_out),
        "size_bytes": size_bytes,
        "stats": stats,
        "missing_primary_slides": missing_primary,
        "missing_companion_slides": missing_companion if norm_mode == "bilingual_handout" else [],
        "unfamiliar_terms_included": len(unfamiliar_entries),
    }
    if return_base64 and size_bytes <= 8 * 1024 * 1024:
        result["pdf_base64"] = base64.b64encode(pdf_out.read_bytes()).decode("ascii")
        result["filename"] = pdf_out.name
    return result
