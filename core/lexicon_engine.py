# -*- coding: utf-8 -*-
"""Separated Pluggable Lexicon Pack Engine for Advanced Vocabulary & Domain Term Separation.

Key properties:
- Zero hardcoded monolithic vocabulary inside Python code: every word list lives in an external
  `*.lexicon.json` pack under built-in `lexicons/` or persistent `%LOCALAPPDATA%/prepare-for-speech/lexicons/`.
- Supports hot-pluggable import of exam packs (CET-6, IELTS, TOEFL, GRE) and domain glossaries
  from `.lexicon.json`, `.csv`, or `.txt`.
- Two clean tracks:
  1. `domain_terms`: domain glossary pack matches + acronyms + standard/code identifiers.
  2. `academic_advanced`: enabled exam/academic pack matches (excluding base common core) +
     optional transparently tagged `heuristic` candidates (`gloss_status='not_in_pack'`).
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from pathlib import Path
from typing import Any

from .offline_dict import OfflineDictEngine
from .state_store import BUILTIN_LEXICONS_DIR, StateStore, atomic_write_json, now_iso, read_json_safe, safe_slug

SENT_SPLIT_RE = re.compile(r"(?<=[.!?。！？])\s+|\n+")
WORD_TOKEN_RE = re.compile(r"\b[A-Za-z][A-Za-z'-]{2,}\b")
ACRONYM_RE = re.compile(r"\b(?:[A-Z]{2,}[0-9A-Za-z/-]*|[A-Z][a-z]?[A-Z]{2,}[a-z]*)\b")
STD_CODE_RE = re.compile(r"\b(?:GB|NB|DL|SL|ISO|IEC|IEEE|ASTM|ASCE|ANSI)(?:/[A-Z]+)?\s*\d{2,6}(?:[-–]\d{2,4})?\b")
ACADEMIC_SUFFIX_RE = re.compile(
    r"(?:tion|sion|ment|ity|ance|ence|istic|ological|graphy|metry|ization|isation|ability|ibility|ative|atory|acious|aneous|itious|escence)$",
    re.IGNORECASE,
)
ACRONYM_IGNORE = {"OK", "US", "UK", "EU", "AI", "IT", "PC", "UI", "ID", "VS", "NO", "OR", "IN", "ON", "TO", "OF", "AN", "AS", "BY"}


def split_sentences(text: str) -> list[str]:
    parts = [p.strip() for p in SENT_SPLIT_RE.split((text or "").strip()) if p.strip()]
    return parts


def simple_lemma_variants(word: str) -> list[str]:
    w = word.lower().strip("'-")
    out = [w]
    if len(w) > 5 and w.endswith("ies"):
        out.append(w[:-3] + "y")
    if len(w) > 5 and w.endswith("ied"):
        out.append(w[:-3] + "y")
    if len(w) > 5 and w.endswith("ing"):
        out.append(w[:-3])
        out.append(w[:-3] + "e")
    if len(w) > 4 and w.endswith("ed"):
        out.append(w[:-2])
        out.append(w[:-1])
    if len(w) > 4 and w.endswith("es"):
        out.append(w[:-2])
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        out.append(w[:-1])
    if len(w) > 5 and w.endswith("ly"):
        out.append(w[:-2])
    return list(dict.fromkeys(out))


def validate_lexicon_pack(pack: dict[str, Any]) -> list[str]:
    errs: list[str] = []
    if not isinstance(pack, dict):
        return ["Lexicon pack must be a JSON object."]
    if pack.get("schema_version") != "lexicon_pack_v1":
        errs.append("schema_version must be 'lexicon_pack_v1'.")
    pid = str(pack.get("id") or "")
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,63}", pid):
        errs.append(f"Invalid pack id '{pid}'.")
    if pack.get("category") not in ("base_exclude", "exam_tier", "domain_glossary", "user_custom"):
        errs.append(f"Invalid category: {pack.get('category')!r}.")
    if not isinstance(pack.get("entries"), list):
        errs.append("entries must be a list.")
    return errs


class LexiconEngine:
    def __init__(self, store: StateStore) -> None:
        self.store = store
        self.offline_dict = OfflineDictEngine(store)

    def list_packs(self) -> list[dict[str, Any]]:
        cfg = self.store.get_config()
        enabled_set = set(cfg.get("enabled_lexicon_packs") or [])
        packs: dict[str, dict[str, Any]] = {}
        for origin, folder in (("builtin", BUILTIN_LEXICONS_DIR), ("user", self.store.lexicons_dir)):
            if not folder.exists():
                continue
            for p in sorted(folder.glob("*.lexicon.json")):
                data = read_json_safe(p)
                if isinstance(data, dict) and not validate_lexicon_pack(data):
                    pid = data["id"]
                    is_enabled = pid in enabled_set if enabled_set else bool(data.get("enabled_by_default", True))
                    packs[pid] = {
                        "id": pid,
                        "name": data.get("name", pid),
                        "version": data.get("version", "1.0.0"),
                        "category": data["category"],
                        "level": data.get("level", ""),
                        "language": data.get("language", "en"),
                        "description": data.get("description", ""),
                        "entry_count": len(data.get("entries") or []),
                        "enabled": is_enabled,
                        "origin": origin,
                        "path": str(p),
                    }
        return list(packs.values())

    def _load_pack_data(self, pack_id: str) -> dict[str, Any] | None:
        for folder in (self.store.lexicons_dir, BUILTIN_LEXICONS_DIR):
            p = folder / f"{pack_id}.lexicon.json"
            if p.exists():
                data = read_json_safe(p)
                if isinstance(data, dict):
                    return data
        for folder in (self.store.lexicons_dir, BUILTIN_LEXICONS_DIR):
            if not folder.exists():
                continue
            for p in folder.glob("*.lexicon.json"):
                data = read_json_safe(p)
                if isinstance(data, dict) and data.get("id") == pack_id:
                    return data
        return None

    def set_enabled_packs(self, pack_ids: list[str]) -> dict[str, Any]:
        available = {p["id"] for p in self.list_packs()}
        clean = [pid for pid in pack_ids if pid in available]
        cfg = self.store.get_config()
        cfg["enabled_lexicon_packs"] = clean
        self.store.save_config(cfg)
        return {"ok": True, "enabled_lexicon_packs": clean}

    def toggle_mastered(self, term_key: str, mastered: bool = True) -> dict[str, Any]:
        key = term_key.strip().lower()
        cfg = self.store.get_config()
        cur = set(cfg.get("mastered_words") or [])
        if mastered:
            cur.add(key)
        else:
            cur.discard(key)
        cfg["mastered_words"] = sorted(cur)
        self.store.save_config(cfg)
        return {"ok": True, "term": key, "mastered": mastered, "mastered_count": len(cur)}

    def import_pack(
        self,
        source_path_or_text: str | Path,
        pack_id: str | None = None,
        name: str | None = None,
        category: str = "exam_tier",
        level: str = "Custom",
        language: str = "en",
        fmt: str = "auto",
        enable: bool = True,
    ) -> dict[str, Any]:
        """Import an external lexicon pack from .lexicon.json, .csv, or .txt into persistent lexicons/."""
        raw_str = str(source_path_or_text)
        p = Path(raw_str).expanduser()
        is_file = len(raw_str) < 260 and p.exists() and p.is_file()
        if is_file:
            if p.stat().st_size > 20 * 1024 * 1024:
                raise ValueError("Lexicon file exceeds 20 MB limit.")
            content = p.read_text(encoding="utf-8-sig")
            detected_fmt = fmt if fmt != "auto" else p.suffix.lstrip(".").lower()
            default_id = safe_slug(pack_id or p.stem.replace(".lexicon", ""), max_len=48)
            default_name = name or p.stem
        else:
            content = raw_str
            detected_fmt = fmt if fmt != "auto" else ("json" if content.lstrip().startswith("{") else "txt")
            default_id = safe_slug(pack_id or f"custom-{level}", max_len=48)
            default_name = name or f"Custom Pack ({level})"

        if detected_fmt in ("json", "lexicon.json"):
            pack = json.loads(content)
            if pack_id:
                pack["id"] = safe_slug(pack_id, max_len=48)
            if name:
                pack["name"] = name
        elif detected_fmt == "csv":
            reader = csv.DictReader(io.StringIO(content))
            entries = []
            for row in reader:
                term = (row.get("term") or row.get("word") or row.get("Term") or row.get("Word") or "").strip()
                if not term:
                    continue
                item: dict[str, Any] = {"term": term}
                for col, dst_k in (("lemma", "lemma"), ("ipa", "ipa"), ("stress", "stress"), ("pos", "pos"), ("zh", "zh"), ("gloss", "zh"), ("meaning", "zh"), ("tip", "tip"), ("pattern", "pattern")):
                    val = (row.get(col) or "").strip()
                    if val and dst_k not in item:
                        item[dst_k] = val
                if (row.get("rank") or "").strip().isdigit():
                    item["rank"] = int(row["rank"].strip())
                entries.append(item)
            pack = {
                "schema_version": "lexicon_pack_v1",
                "id": default_id,
                "name": default_name,
                "version": "1.0.0",
                "category": category,
                "level": level,
                "language": language,
                "description": f"Imported from CSV ({len(entries)} entries).",
                "enabled_by_default": enable,
                "entries": entries,
            }
        else:
            entries = []
            for line in content.splitlines():
                ln = line.strip()
                if not ln or ln.startswith("#"):
                    continue
                if "\t" in ln:
                    cols = [c.strip() for c in ln.split("\t")]
                    entry: dict[str, Any] = {"term": cols[0]}
                    if len(cols) >= 2 and cols[1]:
                        entry["zh"] = cols[1]
                    if len(cols) >= 3 and cols[2]:
                        entry["ipa"] = cols[2]
                    entries.append(entry)
                else:
                    entries.append({"term": ln})
            pack = {
                "schema_version": "lexicon_pack_v1",
                "id": default_id,
                "name": default_name,
                "version": "1.0.0",
                "category": category,
                "level": level,
                "language": language,
                "description": f"Imported from text wordlist ({len(entries)} entries).",
                "enabled_by_default": enable,
                "entries": entries,
            }

        errs = validate_lexicon_pack(pack)
        if errs:
            raise ValueError("Invalid lexicon pack: " + "; ".join(errs))

        pack["imported_at"] = now_iso()
        dst = self.store.lexicons_dir / f"{pack['id']}.lexicon.json"
        atomic_write_json(dst, pack)

        if enable:
            cfg = self.store.get_config()
            enabled = list(cfg.get("enabled_lexicon_packs") or [])
            if pack["id"] not in enabled:
                enabled.append(pack["id"])
                cfg["enabled_lexicon_packs"] = enabled
                self.store.save_config(cfg)

        return {
            "ok": True,
            "pack_id": pack["id"],
            "name": pack["name"],
            "category": pack["category"],
            "level": pack["level"],
            "entry_count": len(pack["entries"]),
            "saved_path": str(dst),
            "enabled": enable,
        }

    def extract_vocabulary(
        self,
        text: str,
        enabled_pack_ids: list[str] | None = None,
        include_heuristic: bool = True,
        hide_mastered: bool = False,
        max_items: int = 40,
    ) -> dict[str, Any]:
        """Separate advanced academic words and domain terminology from spoken text."""
        cfg = self.store.get_config()
        mastered_set = set(cfg.get("mastered_words") or [])
        all_packs = self.list_packs()
        if enabled_pack_ids is None:
            active_ids = [p["id"] for p in all_packs if p["enabled"]]
        else:
            active_ids = list(enabled_pack_ids)

        exclude_words: set[str] = set()
        exam_index: dict[str, dict[str, Any]] = {}
        domain_entries: list[dict[str, Any]] = []
        active_pack_meta: list[dict[str, Any]] = []

        for pid in active_ids:
            pdata = self._load_pack_data(pid)
            if not pdata:
                continue
            cat = pdata["category"]
            lvl = pdata.get("level", "")
            active_pack_meta.append({"id": pid, "name": pdata.get("name", pid), "category": cat, "level": lvl})
            for raw_entry in pdata.get("entries") or []:
                if isinstance(raw_entry, str):
                    entry = {"term": raw_entry}
                else:
                    entry = dict(raw_entry)
                term = (entry.get("term") or "").strip()
                if not term:
                    continue
                if cat == "base_exclude":
                    exclude_words.add(term.lower())
                    if entry.get("lemma"):
                        exclude_words.add(str(entry["lemma"]).lower())
                elif cat == "exam_tier":
                    rec = {
                        "term": term,
                        "lemma": (entry.get("lemma") or term).lower(),
                        "ipa": entry.get("ipa", ""),
                        "stress": entry.get("stress", ""),
                        "pos": entry.get("pos", ""),
                        "zh": entry.get("zh", ""),
                        "tip": entry.get("tip", ""),
                        "rank": int(entry.get("rank", 80)),
                        "pack_id": pid,
                        "pack_level": lvl,
                        "source": f"pack:{pid}",
                    }
                    exam_index[term.lower()] = rec
                    exam_index[rec["lemma"]] = rec
                else:
                    domain_entries.append({
                        **entry,
                        "term": term,
                        "pack_id": pid,
                        "pack_level": lvl,
                        "source": f"pack:{pid}",
                    })

        sentences = split_sentences(text)
        domain_hits: dict[str, dict[str, Any]] = {}
        academic_hits: dict[str, dict[str, Any]] = {}
        matched_lower_tokens: set[str] = set()

        # 1. Domain glossary pack matches (phrases & regex patterns first)
        for de in domain_entries:
            pat = de.get("pattern")
            rx = re.compile(pat, re.IGNORECASE) if pat else re.compile(r"\b" + re.escape(de["term"]) + r"s?\b", re.IGNORECASE)
            sent_indices: list[int] = []
            example_sent = ""
            for si, sent in enumerate(sentences):
                if rx.search(sent):
                    sent_indices.append(si)
                    if not example_sent:
                        example_sent = sent
            if sent_indices:
                key = de["term"].lower()
                for tk in WORD_TOKEN_RE.findall(de["term"]):
                    matched_lower_tokens.add(tk.lower())
                domain_hits[key] = {
                    "term": de["term"],
                    "key": key,
                    "track": "domain",
                    "ipa": de.get("ipa", ""),
                    "stress": de.get("stress", ""),
                    "pos": de.get("pos", "term"),
                    "zh": de.get("zh", ""),
                    "rank": int(de.get("rank", 90)),
                    "source": de["source"],
                    "pack_level": de["pack_level"],
                    "gloss_status": "verified_pack" if de.get("zh") else "pack_entry",
                    "sentence_indices": sent_indices,
                    "example_sentence": example_sent,
                    "mastered": key in mastered_set,
                }

        # 2. Standard/code IDs and domain acronyms
        for si, sent in enumerate(sentences):
            for m in STD_CODE_RE.finditer(sent):
                code_str = re.sub(r"\s+", " ", m.group(0).strip())
                key = code_str.lower()
                if key not in domain_hits:
                    domain_hits[key] = {
                        "term": code_str,
                        "key": key,
                        "track": "domain",
                        "ipa": "",
                        "stress": "",
                        "pos": "standard",
                        "zh": "工程标准/规范编号",
                        "rank": 95,
                        "source": "heuristic:standard_id",
                        "pack_level": "Standard Code",
                        "gloss_status": "rule_detected",
                        "sentence_indices": [si],
                        "example_sentence": sent,
                        "mastered": key in mastered_set,
                    }
                elif si not in domain_hits[key]["sentence_indices"]:
                    domain_hits[key]["sentence_indices"].append(si)

            for m in ACRONYM_RE.finditer(sent):
                acr = m.group(0).strip()
                if acr in ACRONYM_IGNORE or len(acr) < 2 or len(acr) > 12:
                    continue
                if any(acr.lower() in dk for dk in domain_hits):
                    continue
                key = acr.lower()
                if key not in domain_hits:
                    domain_hits[key] = {
                        "term": acr,
                        "key": key,
                        "track": "domain",
                        "ipa": "",
                        "stress": "-".join(list(acr)) if acr.isupper() and len(acr) <= 5 else "",
                        "pos": "abbr.",
                        "zh": "",
                        "rank": 86,
                        "source": "heuristic:acronym",
                        "pack_level": "Acronym",
                        "gloss_status": "not_in_pack",
                        "sentence_indices": [si],
                        "example_sentence": sent,
                        "mastered": key in mastered_set,
                    }
                elif si not in domain_hits[key]["sentence_indices"]:
                    domain_hits[key]["sentence_indices"].append(si)

        # 3. Academic / exam-tier pack matches + optional heuristic candidates
        for si, sent in enumerate(sentences):
            for tok in WORD_TOKEN_RE.findall(sent):
                low = tok.lower()
                if low in matched_lower_tokens:
                    continue
                variants = simple_lemma_variants(low)

                matched_exam = None
                for v in variants:
                    if v in exam_index:
                        matched_exam = exam_index[v]
                        break

                if matched_exam:
                    key = matched_exam["lemma"]
                    if key not in academic_hits:
                        academic_hits[key] = {
                            "term": matched_exam["term"],
                            "matched_surface": tok,
                            "key": key,
                            "track": "academic",
                            "ipa": matched_exam["ipa"],
                            "stress": matched_exam["stress"],
                            "pos": matched_exam["pos"],
                            "zh": matched_exam["zh"],
                            "rank": matched_exam["rank"],
                            "source": matched_exam["source"],
                            "pack_level": matched_exam["pack_level"],
                            "gloss_status": "verified_pack" if matched_exam["zh"] else "pack_entry",
                            "sentence_indices": [si],
                            "example_sentence": sent,
                            "mastered": key in mastered_set,
                        }
                    elif si not in academic_hits[key]["sentence_indices"]:
                        academic_hits[key]["sentence_indices"].append(si)
                    continue

                if not include_heuristic:
                    continue
                if tok.isupper() or (tok[0].isupper() and si > 0 and sent.find(tok) > 0):
                    # Skip likely proper nouns mid-sentence
                    continue
                if any(v in exclude_words for v in variants):
                    continue
                is_long_academic = len(low) >= 10 or (len(low) >= 8 and bool(ACADEMIC_SUFFIX_RE.search(low)))
                if is_long_academic:
                    key = low
                    if key not in academic_hits:
                        od = self.offline_dict.lookup(low)
                        academic_hits[key] = {
                            "term": low,
                            "matched_surface": tok,
                            "key": key,
                            "track": "academic",
                            "ipa": od["ipa"] if od else "",
                            "stress": "",
                            "pos": (od["pos"] or "candidate") if od else "candidate",
                            "zh": od["zh"] if od else "",
                            "rank": 70,
                            "source": f"offline_dict:{od['source_pack']}" if od else "heuristic:academic_morphology",
                            "pack_level": od["pack_level"] if od and od.get("pack_level") else "Heuristic Candidate",
                            "gloss_status": "offline_dict" if (od and od.get("zh")) else "not_in_pack",
                            "sentence_indices": [si],
                            "example_sentence": sent,
                            "mastered": key in mastered_set,
                        }
                    elif si not in academic_hits[key]["sentence_indices"]:
                        academic_hits[key]["sentence_indices"].append(si)

        def _finalize(items_map: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
            arr = list(items_map.values())
            if hide_mastered:
                arr = [x for x in arr if not x["mastered"]]
            arr.sort(key=lambda x: (-int(x.get("rank", 0)), x["sentence_indices"][0] if x["sentence_indices"] else 999, x["term"].lower()))
            return arr[:max_items]

        domain_list = _finalize(domain_hits)
        academic_list = _finalize(academic_hits)
        return {
            "active_packs": active_pack_meta,
            "sentence_count": len(sentences),
            "sentences": sentences,
            "academic_advanced": academic_list,
            "domain_terms": domain_list,
            "counts": {
                "academic": len(academic_list),
                "domain": len(domain_list),
                "total": len(academic_list) + len(domain_list),
            },
        }

    def export_vocabulary(self, vocab_result: dict[str, Any], fmt: str = "markdown") -> str:
        items = list(vocab_result.get("domain_terms") or []) + list(vocab_result.get("academic_advanced") or [])
        if fmt == "csv":
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(["track", "term", "ipa", "stress", "pos", "zh", "pack_level", "source", "mastered", "example_sentence"])
            for it in items:
                writer.writerow([
                    it.get("track", ""),
                    it.get("term", ""),
                    it.get("ipa", ""),
                    it.get("stress", ""),
                    it.get("pos", ""),
                    it.get("zh", ""),
                    it.get("pack_level", ""),
                    it.get("source", ""),
                    "yes" if it.get("mastered") else "no",
                    it.get("example_sentence", ""),
                ])
            return buf.getvalue()

        lines = ["# Separated Vocabulary & Domain Terminology List", ""]
        for heading, key in (("Domain Terminology & Standard Codes", "domain_terms"), ("Advanced Academic Vocabulary", "academic_advanced")):
            arr = vocab_result.get(key) or []
            lines.append(f"## {heading} ({len(arr)})")
            lines.append("")
            lines.append("| Term | IPA / Stress | Gloss (ZH) | Source | Example |")
            lines.append("| :--- | :--- | :--- | :--- | :--- |")
            for it in arr:
                ipa_s = " / ".join(x for x in (it.get("ipa", ""), it.get("stress", "")) if x)
                ex = (it.get("example_sentence") or "").replace("|", "\\|")[:120]
                lines.append(f"| **{it['term']}** | `{ipa_s}` | {it.get('zh') or '*(not in pack)*'} | `{it.get('source','')}` | {ex} |")
            lines.append("")
        return "\n".join(lines)

    # =========================================================================
    # Familiar Text Store (Click-Again Words & Sentences Converted to Familiar)
    # =========================================================================

    def _load_familiar_sentences_store(self) -> dict[str, Any]:
        data = read_json_safe(self.store.familiar_sentences_path, None)
        if isinstance(data, dict) and isinstance(data.get("entries"), dict):
            return data
        return {"schema_version": "familiar_sentences_v1", "entries": {}, "updated_at": now_iso()}

    def _save_familiar_sentences_store(self, data: dict[str, Any]) -> None:
        data["schema_version"] = "familiar_sentences_v1"
        data["updated_at"] = now_iso()
        atomic_write_json(self.store.familiar_sentences_path, data)

    @staticmethod
    def make_sentence_key(text: str, deck_id: str = "", slide_index: int = 0) -> str:
        norm = re.sub(r"\s+", " ", (text or "").strip()).lower()
        return hashlib.sha1(f"{deck_id}|{int(slide_index or 0)}|{norm}".encode("utf-8")).hexdigest()[:16]

    def list_familiar_sentences(self, deck_id: str = "", slide_index: int = 0) -> list[dict[str, Any]]:
        db = self._load_familiar_sentences_store()
        items = list((db.get("entries") or {}).values())
        if deck_id:
            items = [x for x in items if x.get("deck_id") == deck_id]
        if slide_index and slide_index > 0:
            items = [x for x in items if int(x.get("slide_index") or 0) == int(slide_index)]
        items.sort(key=lambda x: x.get("updated_at", ""), reverse=True)
        return items

    def toggle_familiar_sentence(
        self,
        text: str,
        deck_id: str = "",
        slide_index: int = 0,
        slide_code: str = "",
        lang_code: str = "en",
        familiar: bool | None = None,
    ) -> dict[str, Any]:
        clean = re.sub(r"\s+", " ", (text or "").strip())
        if not clean:
            raise ValueError("sentence text must not be empty.")
        key = self.make_sentence_key(clean, deck_id=deck_id, slide_index=slide_index)
        db = self._load_familiar_sentences_store()
        entries = db.setdefault("entries", {})
        existed = key in entries
        want = (not existed) if familiar is None else bool(familiar)
        now = now_iso()

        if want:
            rec = {
                "key": key,
                "text": clean,
                "deck_id": deck_id,
                "slide_index": int(slide_index or 0),
                "slide_code": slide_code or (f"P{int(slide_index):02d}" if slide_index else ""),
                "lang_code": (lang_code or "en").strip(),
                "marked_at": (entries.get(key) or {}).get("marked_at") or now,
                "updated_at": now,
            }
            entries[key] = rec
            self._save_familiar_sentences_store(db)
            return {"ok": True, "familiar": True, "action": "marked_familiar", "entry": rec, "total_count": len(entries)}

        removed = entries.pop(key, None)
        self._save_familiar_sentences_store(db)
        return {"ok": True, "familiar": False, "action": "reverted_learning", "key": key, "removed": removed is not None, "total_count": len(entries)}

    def remove_familiar_sentence(self, sentence_key: str) -> dict[str, Any]:
        key = (sentence_key or "").strip()
        db = self._load_familiar_sentences_store()
        entries = db.setdefault("entries", {})
        removed = entries.pop(key, None) is not None
        self._save_familiar_sentences_store(db)
        return {"ok": True, "key": key, "removed": removed, "total_count": len(entries)}

    def list_familiar_items(self, deck_id: str = "", slide_index: int = 0) -> dict[str, Any]:
        words = self.list_unfamiliar_words(deck_id=deck_id, slide_index=slide_index, status="understood")
        sentences = self.list_familiar_sentences(deck_id=deck_id, slide_index=slide_index)
        return {
            "ok": True,
            "words": words,
            "sentences": sentences,
            "counts": {
                "words": len(words),
                "sentences": len(sentences),
                "total": len(words) + len(sentences),
            },
        }

    def export_familiar_items(self, deck_id: str = "", slide_index: int = 0, fmt: str = "markdown") -> str:
        data = self.list_familiar_items(deck_id=deck_id, slide_index=slide_index)
        words = data["words"]
        sentences = data["sentences"]
        if fmt == "csv":
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(["type", "text", "lang_or_ipa", "zh_gloss", "explanation", "slide_code", "context_sentence"])
            for w in words:
                ipa_s = " / ".join(x for x in (w.get("ipa", ""), w.get("stress", "")) if x)
                writer.writerow(["word", w.get("term", ""), ipa_s, w.get("zh", ""), w.get("explanation", ""), w.get("slide_code", ""), w.get("context_sentence", "")])
            for s in sentences:
                writer.writerow(["sentence", s.get("text", ""), s.get("lang_code", ""), "", "", s.get("slide_code", ""), ""])
            return buf.getvalue()
        if fmt == "txt":
            lines = [f"=== Familiar Words ({len(words)}) ==="]
            for w in words:
                gloss = f" — {w['zh']}" if w.get("zh") else ""
                ipa = f" {w['ipa']}" if w.get("ipa") else ""
                lines.append(f"- {w.get('term', '')}{ipa}{gloss}")
            lines.append("")
            lines.append(f"=== Familiar Sentences ({len(sentences)}) ===")
            for s in sentences:
                sc = f"[{s['slide_code']}] " if s.get("slide_code") else ""
                lines.append(f"- {sc}{s.get('text', '')}")
            lines.append("")
            return "\n".join(lines)

        lines = [f"# 熟悉文本导出 / Familiar Words & Sentences ({len(words)} words, {len(sentences)} sentences)", ""]
        lines.append(f"## 熟悉单词 ({len(words)})")
        lines.append("")
        lines.append("| Word | IPA / Stress | Gloss (ZH) | Explanation | Slide | Context |")
        lines.append("| :--- | :--- | :--- | :--- | :--- | :--- |")
        for w in words:
            ipa_s = " / ".join(x for x in (w.get("ipa", ""), w.get("stress", "")) if x)
            exp = (w.get("explanation") or "").replace("|", "\\|")
            ctx = (w.get("context_sentence") or "").replace("|", "\\|")[:120]
            lines.append(f"| **{w.get('term', '')}** | `{ipa_s}` | {w.get('zh') or '—'} | {exp} | {w.get('slide_code', '')} | {ctx} |")
        lines.append("")
        lines.append(f"## 熟悉单句 ({len(sentences)})")
        lines.append("")
        for i, s in enumerate(sentences, 1):
            sc = f"`{s['slide_code']}` " if s.get("slide_code") else ""
            lc = f"({s.get('lang_code', '')}) " if s.get("lang_code") else ""
            lines.append(f"{i}. {sc}{lc}{s.get('text', '')}")
        lines.append("")
        return "\n".join(lines)

    # =========================================================================
    # Unfamiliar Vocabulary Store (Click-to-Add English Words for Comprehension)
    # =========================================================================

    def _load_unfamiliar_store(self) -> dict[str, Any]:
        data = read_json_safe(self.store.unfamiliar_vocab_path, None)
        if isinstance(data, dict) and isinstance(data.get("entries"), dict):
            return data
        return {"schema_version": "unfamiliar_vocab_v1", "entries": {}, "updated_at": now_iso()}

    def _save_unfamiliar_store(self, data: dict[str, Any]) -> None:
        data["schema_version"] = "unfamiliar_vocab_v1"
        data["updated_at"] = now_iso()
        atomic_write_json(self.store.unfamiliar_vocab_path, data)

    def lookup_term_in_packs(self, term: str) -> dict[str, Any] | None:
        """Search specialized lexicon packs first (domain/exam/user), then the bundled MIT offline dictionary."""
        clean = term.strip()
        if not clean:
            return None
        variants = simple_lemma_variants(clean)
        variant_set = set(variants) | {clean.lower()}
        for pmeta in self.list_packs():
            if pmeta["category"] == "base_exclude":
                continue
            pdata = self._load_pack_data(pmeta["id"])
            if not pdata:
                continue
            for raw_entry in pdata.get("entries") or []:
                if isinstance(raw_entry, str):
                    continue
                eterm = str(raw_entry.get("term") or "").strip()
                elemma = str(raw_entry.get("lemma") or eterm).strip().lower()
                if eterm.lower() in variant_set or elemma in variant_set:
                    return {
                        "term": eterm or clean,
                        "lemma": elemma or clean.lower(),
                        "ipa": str(raw_entry.get("ipa") or ""),
                        "stress": str(raw_entry.get("stress") or ""),
                        "pos": str(raw_entry.get("pos") or ""),
                        "zh": str(raw_entry.get("zh") or ""),
                        "explanation": str(raw_entry.get("tip") or raw_entry.get("explanation") or ""),
                        "usage_note": str(raw_entry.get("usage_note") or ""),
                        "source_pack": pmeta["id"],
                        "pack_level": pmeta.get("level", ""),
                        "gloss_status": "verified_pack",
                    }
        # Fallback to zero-token local MIT-licensed offline general English-Chinese dictionary
        return self.offline_dict.lookup(clean)

    def list_unfamiliar_words(
        self,
        deck_id: str = "",
        slide_index: int = 0,
        status: str = "",
        only_pending_explain: bool = False,
    ) -> list[dict[str, Any]]:
        db = self._load_unfamiliar_store()
        items = list((db.get("entries") or {}).values())
        if deck_id:
            items = [x for x in items if x.get("deck_id") == deck_id]
        if slide_index and slide_index > 0:
            items = [x for x in items if int(x.get("slide_index") or 0) == int(slide_index)]
        if status:
            items = [x for x in items if x.get("status") == status]
        if only_pending_explain:
            items = [x for x in items if x.get("gloss_status") == "pending_explain" or (not x.get("zh") and not x.get("explanation"))]
        items.sort(key=lambda x: (0 if x.get("status") != "understood" else 1, x.get("updated_at", "")), reverse=False)
        # Put newest learning items first, understood items after
        learning = sorted([x for x in items if x.get("status") != "understood"], key=lambda x: x.get("updated_at", ""), reverse=True)
        understood = sorted([x for x in items if x.get("status") == "understood"], key=lambda x: x.get("updated_at", ""), reverse=True)
        return learning + understood

    def add_unfamiliar_word(
        self,
        term: str,
        deck_id: str = "",
        slide_index: int = 0,
        slide_code: str = "",
        context_sentence: str = "",
        ipa: str = "",
        stress: str = "",
        pos: str = "",
        zh: str = "",
        explanation: str = "",
        usage_note: str = "",
        status: str = "learning",
        toggle_on_repeat: bool = False,
    ) -> dict[str, Any]:
        clean = re.sub(r"^[^A-Za-z0-9]+|[^A-Za-z0-9]+$", "", (term or "").strip())
        if not clean:
            raise ValueError("term must contain at least one alphanumeric character.")
        key = clean.lower()
        db = self._load_unfamiliar_store()
        entries = db.setdefault("entries", {})
        existed = key in entries
        cur = dict(entries.get(key) or {})

        action = "updated" if existed else "added_unfamiliar"
        effective_status = status if status in ("learning", "understood") else (cur.get("status") or "learning")
        if toggle_on_repeat and existed:
            if cur.get("status") != "understood":
                effective_status = "understood"
                action = "marked_familiar"
            else:
                effective_status = "learning"
                action = "reverted_learning"

        pack_hit = self.lookup_term_in_packs(clean) if not (zh or explanation) else None
        now = now_iso()

        rec: dict[str, Any] = {
            "key": key,
            "term": cur.get("term") or clean,
            "lemma": cur.get("lemma") or (pack_hit["lemma"] if pack_hit else simple_lemma_variants(clean)[-1]),
            "ipa": ipa.strip() or cur.get("ipa") or (pack_hit["ipa"] if pack_hit else ""),
            "stress": stress.strip() or cur.get("stress") or (pack_hit["stress"] if pack_hit else ""),
            "pos": pos.strip() or cur.get("pos") or (pack_hit["pos"] if pack_hit else ""),
            "zh": zh.strip() or cur.get("zh") or (pack_hit["zh"] if pack_hit else ""),
            "explanation": explanation.strip() or cur.get("explanation") or (pack_hit["explanation"] if pack_hit else ""),
            "usage_note": usage_note.strip() or cur.get("usage_note") or (pack_hit.get("usage_note", "") if pack_hit else ""),
            "source_pack": cur.get("source_pack") or (pack_hit["source_pack"] if pack_hit else ""),
            "deck_id": deck_id or cur.get("deck_id") or "",
            "slide_index": int(slide_index or cur.get("slide_index") or 0),
            "slide_code": slide_code or cur.get("slide_code") or (f"P{int(slide_index):02d}" if slide_index else ""),
            "context_sentence": context_sentence.strip() or cur.get("context_sentence") or "",
            "status": effective_status,
            "lookup_count": int(cur.get("lookup_count") or 0) + 1,
            "added_at": cur.get("added_at") or now,
            "updated_at": now,
        }
        if zh.strip() or explanation.strip() or usage_note.strip():
            rec["gloss_status"] = "agent_explained"
        elif cur.get("gloss_status") in ("agent_explained", "verified_pack", "offline_dict") and (rec["zh"] or rec["explanation"]):
            rec["gloss_status"] = cur["gloss_status"]
        elif pack_hit and (rec["zh"] or rec["explanation"]):
            rec["gloss_status"] = str(pack_hit.get("gloss_status") or "verified_pack")
        else:
            rec["gloss_status"] = "pending_explain"

        entries[key] = rec
        self._save_unfamiliar_store(db)
        return {"ok": True, "already_existed": existed, "action": action, "entry": rec, "total_count": len(entries)}

    def batch_explain_unfamiliar_words(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        """Batch-implant IPA, Chinese gloss, contextual explanation, and usage notes into unfamiliar vocab."""
        if not isinstance(items, list) or not items:
            raise ValueError("entries must be a non-empty list of word explanation objects.")
        updated: list[dict[str, Any]] = []
        for raw in items:
            if not isinstance(raw, dict):
                continue
            term = str(raw.get("term") or raw.get("key") or "").strip()
            if not term:
                continue
            res = self.add_unfamiliar_word(
                term=term,
                deck_id=str(raw.get("deck_id") or ""),
                slide_index=int(raw.get("slide_index") or 0),
                slide_code=str(raw.get("slide_code") or ""),
                context_sentence=str(raw.get("context_sentence") or ""),
                ipa=str(raw.get("ipa") or ""),
                stress=str(raw.get("stress") or ""),
                pos=str(raw.get("pos") or ""),
                zh=str(raw.get("zh") or ""),
                explanation=str(raw.get("explanation") or ""),
                usage_note=str(raw.get("usage_note") or ""),
                status=str(raw.get("status") or "learning"),
            )
            updated.append(res["entry"])
        return {"ok": True, "updated_count": len(updated), "entries": updated}

    def remove_unfamiliar_word(self, term_key: str) -> dict[str, Any]:
        key = (term_key or "").strip().lower()
        db = self._load_unfamiliar_store()
        entries = db.setdefault("entries", {})
        removed = entries.pop(key, None) is not None
        self._save_unfamiliar_store(db)
        return {"ok": True, "key": key, "removed": removed, "total_count": len(entries)}

    def toggle_unfamiliar_status(self, term_key: str, status: str = "understood") -> dict[str, Any]:
        key = (term_key or "").strip().lower()
        if status not in ("learning", "understood"):
            raise ValueError("status must be 'learning' or 'understood'.")
        db = self._load_unfamiliar_store()
        entries = db.setdefault("entries", {})
        if key not in entries:
            raise KeyError(f"Unfamiliar word not found: {key}")
        entries[key]["status"] = status
        entries[key]["updated_at"] = now_iso()
        self._save_unfamiliar_store(db)
        return {"ok": True, "entry": entries[key]}

    def export_unfamiliar_vocab(self, items: list[dict[str, Any]], fmt: str = "markdown") -> str:
        if fmt == "csv":
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(["term", "ipa", "stress", "pos", "zh", "explanation", "usage_note", "status", "slide_code", "context_sentence"])
            for it in items:
                writer.writerow([
                    it.get("term", ""),
                    it.get("ipa", ""),
                    it.get("stress", ""),
                    it.get("pos", ""),
                    it.get("zh", ""),
                    it.get("explanation", ""),
                    it.get("usage_note", ""),
                    it.get("status", "learning"),
                    it.get("slide_code", ""),
                    it.get("context_sentence", ""),
                ])
            return buf.getvalue()
        lines = [f"# Unfamiliar Vocabulary Study List ({len(items)})", ""]
        lines.append("| Term | IPA / Stress | Gloss (ZH) | Explanation & Usage | Slide | Context Sentence |")
        lines.append("| :--- | :--- | :--- | :--- | :--- | :--- |")
        for it in items:
            ipa_s = " / ".join(x for x in (it.get("ipa", ""), it.get("stress", "")) if x)
            exp = " ".join(x for x in (it.get("explanation", ""), it.get("usage_note", "")) if x).replace("|", "\\|")
            ctx = (it.get("context_sentence") or "").replace("|", "\\|")[:140]
            lines.append(f"| **{it['term']}** | `{ipa_s}` | {it.get('zh') or '*(pending)*'} | {exp} | {it.get('slide_code', '')} | {ctx} |")
        lines.append("")
        return "\n".join(lines)
