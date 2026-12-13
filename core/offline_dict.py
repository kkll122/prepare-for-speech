# -*- coding: utf-8 -*-
"""Zero-token Offline General English-Chinese Reference Dictionary Engine.

Design principles:
- Strictly separated from high-tier vocabulary extraction packs (`exam_tier` / `domain_glossary`):
  the offline dictionary ONLY provides instant local definitions (IPA, POS, concise Chinese gloss,
  and lemma references) for clicked words and heuristic academic candidates without polluting
  advanced-vocabulary extraction.
- Lazy-loaded on first lookup (~90 ms cold load, O(1) < 0.01 ms subsequent lookups), cached per
  resolved `(path, mtime_ns)`.
- User-swappable: drops in `<data-dir>/lexicons/offline_dict.tsv.gz` or `<data-dir>/lexicons/ecdict.csv`
  automatically take priority over the bundled MIT-licensed `lexicons/ecdict_core.tsv.gz`.
"""
from __future__ import annotations

import csv
import gzip
import re
from pathlib import Path
from typing import Any

from .state_store import BUILTIN_LEXICONS_DIR, StateStore

INFL_GLOSS_RE = re.compile(r"(?:的过去式|的过去分词|的现在分词|的复数|的第三人称单数|的比较级|的最高级|的变形)")
POS_RE = re.compile(r"\b(n|v|vt|vi|adj|adv|prep|conj|pron|art|num|int|aux|a)\.")

# Process-wide cache keyed by (str(path), mtime_ns) so repeated StudioService instances share RAM
_DICT_CACHE: dict[tuple[str, int], dict[str, Any]] = {}


def _clean_zh(raw: str) -> str:
    lines = [ln.strip() for ln in (raw or "").replace("\\n", "\n").splitlines() if ln.strip()]
    joined = "；".join(lines)
    joined = re.sub(r"\s+", " ", joined).strip()
    if len(joined) > 160:
        joined = joined[:157].rstrip("；;, ") + "…"
    return joined


def _extract_pos(zh: str, raw_pos: str = "") -> str:
    m = POS_RE.findall(zh)
    if m:
        mapped = ["adj." if x == "a" else x + "." for x in m]
        return "/".join(list(dict.fromkeys(mapped))[:3])
    if raw_pos:
        parts = [p.split(":")[0] for p in raw_pos.split("/") if ":" in p]
        if parts:
            return "/".join(parts[:2])
    return ""


def _simple_lemma_fallbacks(word: str) -> list[str]:
    w = word.lower().strip("'-")
    out: list[str] = []
    if len(w) > 5 and w.endswith("ies"):
        out.append(w[:-3] + "y")
    if len(w) > 5 and w.endswith("ied"):
        out.append(w[:-3] + "y")
    if len(w) > 5 and w.endswith("ing"):
        out.append(w[:-3])
        out.append(w[:-3] + "e")
        if len(w) > 6 and w[-4] == w[-5]:
            out.append(w[:-4])
    if len(w) > 4 and w.endswith("ed"):
        out.append(w[:-2])
        out.append(w[:-1])
        if len(w) > 5 and w[-3] == w[-4]:
            out.append(w[:-3])
    if len(w) > 4 and w.endswith("es"):
        out.append(w[:-2])
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        out.append(w[:-1])
    if len(w) > 5 and w.endswith("er"):
        out.append(w[:-2])
        out.append(w[:-1])
    if len(w) > 6 and w.endswith("est"):
        out.append(w[:-3])
        out.append(w[:-2])
    if len(w) > 5 and w.endswith("ly"):
        out.append(w[:-2])
    return list(dict.fromkeys(x for x in out if x and x != w))


class OfflineDictEngine:
    def __init__(self, store: StateStore) -> None:
        self.store = store

    def _resolve_dict_path(self) -> tuple[Path | None, str]:
        candidates = [
            (self.store.lexicons_dir / "offline_dict.tsv.gz", "user:offline_dict"),
            (self.store.lexicons_dir / "ecdict_core.tsv.gz", "user:ecdict_core"),
            (self.store.lexicons_dir / "ecdict.csv", "user:ecdict_csv"),
            (BUILTIN_LEXICONS_DIR / "ecdict_core.tsv.gz", "ecdict-core-mit"),
        ]
        for path, source_id in candidates:
            if path.is_file() and path.stat().st_size > 0:
                return path, source_id
        return None, ""

    def _load(self) -> dict[str, Any] | None:
        path, source_id = self._resolve_dict_path()
        if not path:
            return None
        try:
            mtime_ns = path.stat().st_mtime_ns
        except OSError:
            return None
        cache_key = (str(path), mtime_ns)
        cached = _DICT_CACHE.get(cache_key)
        if cached is not None:
            return cached

        entries: dict[str, tuple[str, str, str, str, str, str]] = {}
        lemmas: dict[str, str] = {}

        if path.name.endswith(".tsv.gz"):
            with gzip.open(path, "rt", encoding="utf-8") as gz:
                for line in gz:
                    if not line or line[0] == "#":
                        continue
                    parts = line.rstrip("\n").split("\t")
                    if parts[0] == "E" and len(parts) >= 6:
                        low = parts[1]
                        w = parts[2]
                        phon = parts[3]
                        pos = parts[4]
                        zh = parts[5]
                        tag = parts[6] if len(parts) > 6 else ""
                        lref = parts[7] if len(parts) > 7 else ""
                        entries[low] = (w, phon, pos, zh, tag, lref)
                    elif parts[0] == "L" and len(parts) >= 3:
                        lemmas[parts[1]] = parts[2]
        elif path.suffix.lower() == ".csv":
            with path.open("r", encoding="utf-8-sig", newline="") as f:
                for row in csv.DictReader(f):
                    w = (row.get("word") or "").strip()
                    zh_raw = (row.get("translation") or row.get("zh") or "").strip()
                    if not w or not zh_raw:
                        continue
                    low = w.lower()
                    phon = (row.get("phonetic") or row.get("ipa") or "").strip()
                    if phon and not phon.startswith("/"):
                        phon = f"/{phon}/"
                    zh = _clean_zh(zh_raw)
                    pos = _extract_pos(zh, (row.get("pos") or "").strip())
                    tag = (row.get("tag") or "").strip()
                    exch = (row.get("exchange") or "").strip()
                    lref = ""
                    if exch:
                        for part in exch.split("/"):
                            if ":" not in part:
                                continue
                            k, v = part.split(":", 1)
                            v = v.strip().lower()
                            if not v:
                                continue
                            if k == "0":
                                lref = v
                                lemmas.setdefault(low, v)
                            elif k in ("p", "d", "i", "3", "r", "t", "s"):
                                lemmas.setdefault(v, low)
                    if low not in entries or (w == low and entries[low][0] != low):
                        entries[low] = (w, phon, pos, zh, tag, lref)

        data = {
            "source_id": source_id,
            "path": str(path),
            "license": "MIT (ECDICT)" if "ecdict" in source_id else "Custom User Dict",
            "entries": entries,
            "lemmas": lemmas,
        }
        _DICT_CACHE[cache_key] = data
        return data

    def get_info(self) -> dict[str, Any]:
        path, source_id = self._resolve_dict_path()
        if not path:
            return {"available": False, "source_id": "", "entry_count": 0, "lemma_count": 0, "path": ""}
        cache_key = (str(path), path.stat().st_mtime_ns)
        cached = _DICT_CACHE.get(cache_key)
        return {
            "available": True,
            "source_id": source_id,
            "license": "MIT (skywind3000/ECDICT)" if "ecdict" in source_id else "Custom",
            "loaded": cached is not None,
            "entry_count": len(cached["entries"]) if cached else 0,
            "lemma_count": len(cached["lemmas"]) if cached else 0,
            "size_kb": round(path.stat().st_size / 1024, 1),
            "path": str(path),
        }

    def lookup(self, term: str) -> dict[str, Any] | None:
        clean = (term or "").replace("’", "'").strip()
        clean = re.sub(r"^[^A-Za-z0-9]+|[^A-Za-z0-9]+$", "", clean)
        if not clean:
            return None
        db = self._load()
        if not db:
            return None

        entries: dict[str, tuple[str, str, str, str, str, str]] = db["entries"]
        lemmas: dict[str, str] = db["lemmas"]
        source_id: str = db["source_id"]
        low = clean.lower()

        def _format_hit(
            rec: tuple[str, str, str, str, str, str],
            matched_term: str,
            resolved_via_lemma: str = "",
        ) -> dict[str, Any]:
            w, phon, pos, zh, tag, lref = rec
            usage_note = ""
            # If the exact entry is a short inflection cross-ref (e.g. went -> "go的过去式"),
            # enrich with the lemma's core Chinese meaning while preserving went's own IPA!
            if not resolved_via_lemma and lref and lref != low and lref in entries:
                l_w, l_phon, _, l_zh, _, _ = entries[lref]
                if len(zh) <= 32 and INFL_GLOSS_RE.search(zh):
                    brief_lzh = l_zh[:72].rstrip("；;, ") + ("…" if len(l_zh) > 72 else "")
                    zh = f"{zh} · {brief_lzh}"
                    usage_note = f"原形：{l_w}" + (f" {l_phon}" if l_phon else "")
                elif not phon and l_phon:
                    usage_note = f"原形：{l_w} {l_phon}"
            elif resolved_via_lemma:
                # Don't stamp lemma IPA directly onto an inflected surface form (pronunciation may differ)
                usage_note = f"原形：{w}" + (f" {phon}" if phon else "")
                phon = ""

            return {
                "term": matched_term,
                "lemma": lref or w.lower(),
                "ipa": phon,
                "stress": "",
                "pos": pos,
                "zh": zh,
                "explanation": "",
                "usage_note": usage_note,
                "source_pack": source_id,
                "pack_level": tag.upper() if tag else "Offline Dict",
                "gloss_status": "offline_dict",
            }

        # 1. Exact headword hit
        if low in entries:
            return _format_hit(entries[low], clean)

        # 2. Exact ECDICT morphological lemma table hit
        if low in lemmas and lemmas[low] in entries:
            target = lemmas[low]
            return _format_hit(entries[target], clean, resolved_via_lemma=target)

        # 3. Rule-based regular inflection fallback
        for cand in _simple_lemma_fallbacks(low):
            if cand in entries:
                return _format_hit(entries[cand], clean, resolved_via_lemma=cand)
            if cand in lemmas and lemmas[cand] in entries:
                target = lemmas[cand]
                return _format_hit(entries[target], clean, resolved_via_lemma=target)

        return None
