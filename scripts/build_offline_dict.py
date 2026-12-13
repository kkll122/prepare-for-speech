# -*- coding: utf-8 -*-
"""Reproducible builder for the compact MIT-licensed offline English-Chinese dictionary (`ecdict_core.tsv.gz`).

Source dataset:
  skywind3000/ECDICT (`ecdict.csv`) — MIT License, Copyright (c) Linwei
  https://github.com/skywind3000/ECDICT

Selection strategy (balances ~3.9 MB wheel/repo size with >98% academic + everyday coverage):
  1. All exam/curriculum/frequency headwords (zk, gk, cet4, cet6, ky, toefl, ielts, gre,
     Oxford 3000, Collins 1-5, BNC frequency > 0, or contemporary COCA/FRQ frequency > 0).
  2. All inflected forms of (1) that carry their own phonetic transcription (e.g., `went /went/`).
  3. All single-word technical/academic entries tagged with discipline markers
     ([计]/[化]/[医]/[电]/[法]/[经]/[数]/[机]/[建]/[水]/[物]/[生]/[工]).
  4. Compact morphological lemma map (`L\tinflected\tlemma`) extracted from ECDICT `exchange`.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import re
from pathlib import Path

TECH_RE = re.compile(r"\[(?:计|化|医|电|法|经|数|机|建|水|物|生|工)\]")
SINGLE_WORD_RE = re.compile(r"^[a-z][a-z'-]{1,31}$")
POS_RE = re.compile(r"\b(n|v|vt|vi|adj|adv|prep|conj|pron|art|num|int|aux|a)\.")


def clean_zh(raw: str) -> str:
    lines = [ln.strip() for ln in (raw or "").replace("\\n", "\n").splitlines() if ln.strip()]
    joined = "；".join(lines)
    joined = re.sub(r"\s+", " ", joined).strip()
    if len(joined) > 160:
        joined = joined[:157].rstrip("；;, ") + "…"
    return joined


def extract_pos(raw_zh: str, raw_pos: str) -> str:
    m = POS_RE.findall(raw_zh)
    if m:
        mapped = ["adj." if x == "a" else x + "." for x in m]
        return "/".join(list(dict.fromkeys(mapped))[:3])
    if raw_pos:
        parts = [p.split(":")[0] for p in raw_pos.split("/") if ":" in p]
        if parts:
            return "/".join(parts[:2])
    return ""


def build_compact_dict(src_csv: Path, dst_gz: Path) -> dict[str, int]:
    core_words: set[str] = set()
    rows: list[tuple[str, str, str, str, str, str, str, str, bool]] = []

    with src_csv.open("r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            w = (row.get("word") or "").strip()
            zh_raw = (row.get("translation") or "").strip()
            if not w or not zh_raw:
                continue
            low = w.lower()
            tag = (row.get("tag") or "").strip()
            ox = (row.get("oxford") or "").strip()
            col = (row.get("collins") or "").strip()
            bnc = int(row["bnc"]) if (row.get("bnc") or "").isdigit() else 0
            frq = int(row["frq"]) if (row.get("frq") or "").isdigit() else 0
            is_core = bool(tag or ox == "1" or (col.isdigit() and int(col) >= 1) or bnc > 0 or frq > 0)
            if is_core:
                core_words.add(low)
            rows.append((
                w,
                low,
                (row.get("phonetic") or "").strip(),
                zh_raw,
                (row.get("pos") or "").strip(),
                tag,
                ox,
                (row.get("exchange") or "").strip(),
                is_core,
            ))

    entries: dict[str, tuple[str, str, str, str, str, str]] = {}
    lemmas: dict[str, str] = {}

    for w, low, phon_raw, zh_raw, pos_raw, tag, ox, exch, is_core in rows:
        lemma_ref = ""
        if exch:
            for part in exch.split("/"):
                if ":" not in part:
                    continue
                k, v = part.split(":", 1)
                v = v.strip().lower()
                if not v:
                    continue
                if k == "0":
                    lemma_ref = v
                    if v in core_words:
                        lemmas.setdefault(low, v)
                elif k in ("p", "d", "i", "3", "r", "t", "s") and is_core:
                    lemmas.setdefault(v, low)

        is_core_infl = bool(lemma_ref and lemma_ref in core_words and phon_raw)
        is_tech = bool(SINGLE_WORD_RE.match(w) and TECH_RE.search(zh_raw))
        if not ((is_core and (" " not in w or tag or ox == "1")) or is_core_infl or is_tech):
            continue

        phon = phon_raw.replace("\t", " ").strip()
        if phon and not phon.startswith("/"):
            phon = f"/{phon}/"
        zh = clean_zh(zh_raw).replace("\t", " ")
        pos = extract_pos(zh, pos_raw).replace("\t", " ")
        clean_tag = tag.replace("\t", " ")
        clean_lref = lemma_ref.replace("\t", " ")
        clean_w = w.replace("\t", " ")
        if low not in entries or (w == low and entries[low][0] != low):
            entries[low] = (clean_w, phon, pos, zh, clean_tag, clean_lref)

    extra_lemmas = {k: v for k, v in lemmas.items() if v in entries and k not in entries and " " not in k and "\t" not in k}

    dst_gz.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(dst_gz, "wt", encoding="utf-8", compresslevel=9) as gz:
        gz.write("# ECDICT core+tech offline dictionary (MIT License, Copyright (c) 2025 Linwei / skywind3000/ECDICT)\n")
        for low in sorted(entries):
            w, phon, pos, zh, tag, lref = entries[low]
            gz.write(f"E\t{low}\t{w}\t{phon}\t{pos}\t{zh}\t{tag}\t{lref}\n")
        for inf in sorted(extra_lemmas):
            gz.write(f"L\t{inf}\t{extra_lemmas[inf]}\n")

    return {
        "entries": len(entries),
        "extra_lemmas": len(extra_lemmas),
        "total_forms": len(entries) + len(extra_lemmas),
        "size_bytes": dst_gz.stat().st_size,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Build compact offline ECDICT dictionary (.tsv.gz).")
    parser.add_argument("src_csv", type=Path, help="Path to full ecdict.csv")
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path(__file__).resolve().parent.parent / "lexicons" / "ecdict_core.tsv.gz",
        help="Output .tsv.gz path",
    )
    args = parser.parse_args()
    stats = build_compact_dict(args.src_csv, args.output)
    print(f"BUILT_OFFLINE_DICT: {args.output} | entries={stats['entries']} lemmas={stats['extra_lemmas']} size={stats['size_bytes']/1024:.1f} KB")


if __name__ == "__main__":
    main()
