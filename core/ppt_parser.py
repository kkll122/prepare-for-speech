# -*- coding: utf-8 -*-
"""Deterministic PPTX Hard Parser + Language Auto-Router + Slide Image Renderer.

Guarantees:
- Strictly READ-ONLY on source .pptx (never modifies or embeds audio/media into .pptx).
- Deterministic OOXML extraction via python-pptx (titles, text boxes, tables, speaker notes).
- Deterministic EN/ZH primary slot assignment based on CJK vs Latin token ratios.
- Honest image rendering: PowerPoint COM -> PDF -> PyMuPDF PNG (or LibreOffice fallback);
  if unavailable, marks render_status='not_available' without faking images.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from pptx import Presentation

from .state_store import StateStore, atomic_write_json, now_iso, read_json_safe, safe_slug, subprocess_no_window_kwargs


def detect_libreoffice() -> str | None:
    """Locate LibreOffice `soffice` across Windows, macOS, and Linux (including Homebrew/Snap/ZCode)."""
    found = shutil.which("soffice") or shutil.which("libreoffice")
    if found:
        return found
    candidates: list[Path] = []
    if os.name == "nt":
        candidates.extend([
            Path.home() / ".zcode" / "preinstalled-tools" / "production" / "bin" / "zcode-soffice.exe",
            Path(r"C:\Program Files\LibreOffice\program\soffice.exe"),
            Path(r"C:\Program Files (x86)\LibreOffice\program\soffice.exe"),
        ])
    elif sys.platform == "darwin":
        candidates.extend([
            Path("/Applications/LibreOffice.app/Contents/MacOS/soffice"),
            Path.home() / "Applications" / "LibreOffice.app" / "Contents" / "MacOS" / "soffice",
            Path("/opt/homebrew/bin/soffice"),
            Path("/usr/local/bin/soffice"),
        ])
    else:
        candidates.extend([
            Path("/usr/bin/soffice"),
            Path("/usr/bin/libreoffice"),
            Path("/usr/local/bin/soffice"),
            Path("/snap/bin/libreoffice"),
        ])
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return None

CJK_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")
LATIN_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9'-]*")
KANA_RE = re.compile(r"[\u3040-\u30ff]")
HANGUL_RE = re.compile(r"[\uac00-\ud7af]")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def detect_language_profile(text: str) -> dict[str, Any]:
    """Deterministic text script classifier mapping content into preset binary slot (en | zh)."""
    cleaned = (text or "").strip()
    cjk_chars = len(CJK_RE.findall(cleaned))
    latin_words = LATIN_WORD_RE.findall(cleaned)
    latin_chars = sum(len(w) for w in latin_words)
    kana_chars = len(KANA_RE.findall(cleaned))
    hangul_chars = len(HANGUL_RE.findall(cleaned))
    # Weight each CJK char ~ 2.4 Latin chars so bilingual ratios match information density
    cjk_equiv = cjk_chars * 2.4
    total_equiv = cjk_equiv + latin_chars + kana_chars * 2.0 + hangul_chars * 2.0
    if total_equiv <= 0:
        return {
            "primary_slot": "en",
            "secondary_slot": "zh",
            "detected_script": "empty",
            "cjk_chars": 0,
            "latin_words": 0,
            "cjk_ratio": 0.0,
            "latin_ratio": 0.0,
        }
    cjk_ratio = round(cjk_equiv / total_equiv, 4)
    latin_ratio = round(latin_chars / total_equiv, 4)

    if cjk_ratio >= 0.35 and kana_chars < max(3, cjk_chars * 0.25):
        primary_slot = "zh"
        secondary_slot = "en"
        detected = "zh" if latin_ratio < 0.25 else "mixed_zh_dominant"
    else:
        primary_slot = "en"
        secondary_slot = "zh"
        if kana_chars >= 6:
            detected = "ja_routed_to_en_slot"
        elif hangul_chars >= 6:
            detected = "ko_routed_to_en_slot"
        else:
            detected = "en" if cjk_ratio < 0.20 else "mixed_en_dominant"

    return {
        "primary_slot": primary_slot,
        "secondary_slot": secondary_slot,
        "detected_script": detected,
        "cjk_chars": cjk_chars,
        "latin_words": len(latin_words),
        "cjk_ratio": cjk_ratio,
        "latin_ratio": latin_ratio,
    }


def _extract_shapes_recursive(shapes) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Extract text blocks and tables sorted in visual reading order (top, left)."""
    text_blocks: list[dict[str, Any]] = []
    tables: list[dict[str, Any]] = []
    img_count = 0

    for sh in shapes:
        shape_type = int(getattr(sh, "shape_type", 0) or 0)
        # GroupShape (6)
        if shape_type == 6 and hasattr(sh, "shapes"):
            sub_t, sub_tb, sub_i = _extract_shapes_recursive(sh.shapes)
            text_blocks.extend(sub_t)
            tables.extend(sub_tb)
            img_count += sub_i
            continue
        # Picture (13)
        if shape_type == 13:
            img_count += 1

        top = int(getattr(sh, "top", 0) or 0)
        left = int(getattr(sh, "left", 0) or 0)
        name = str(getattr(sh, "name", "") or "")
        is_placeholder = bool(getattr(sh, "is_placeholder", False))
        ph_type = None
        if is_placeholder:
            try:
                ph_type = str(sh.placeholder_format.type)
            except Exception:
                ph_type = None

        if getattr(sh, "has_text_frame", False):
            paras = []
            for p in sh.text_frame.paragraphs:
                t = (p.text or "").strip()
                if t:
                    paras.append(t)
            if paras:
                text_blocks.append({
                    "shape_id": int(getattr(sh, "shape_id", 0) or 0),
                    "name": name,
                    "top": top,
                    "left": left,
                    "is_title": bool(ph_type and ("TITLE" in ph_type.upper())),
                    "text": "\n".join(paras),
                })

        if getattr(sh, "has_table", False):
            rows: list[list[str]] = []
            for row in sh.table.rows:
                rows.append([(cell.text or "").replace("\r", " ").replace("\n", " ").strip() for cell in row.cells])
            if any(any(c for c in r) for r in rows):
                md_lines = []
                if rows:
                    md_lines.append("| " + " | ".join(rows[0]) + " |")
                    md_lines.append("| " + " | ".join(["---"] * len(rows[0])) + " |")
                    for r in rows[1:]:
                        md_lines.append("| " + " | ".join(r) + " |")
                tables.append({
                    "shape_id": int(getattr(sh, "shape_id", 0) or 0),
                    "top": top,
                    "left": left,
                    "rows": rows,
                    "markdown": "\n".join(md_lines),
                })

    text_blocks.sort(key=lambda b: (b["top"] // 150000, b["left"]))
    tables.sort(key=lambda b: (b["top"] // 150000, b["left"]))
    return text_blocks, tables, img_count


def _render_pptx_to_pngs(pptx_path: Path, out_dir: Path, max_width: int = 1280) -> tuple[str, list[Path], str]:
    """Render PPTX slides to PNG images using PowerPoint COM -> PDF -> PyMuPDF (or LibreOffice fallback)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    pdf_tmp = Path(tempfile.mkdtemp(prefix="ppt_studio_render_")) / "deck.pdf"
    engine_used = ""
    err_notes: list[str] = []

    # 1. Try Windows PowerPoint COM export to PDF (highest fidelity)
    if os.name == "nt":
        app = None
        pres = None
        com_inited = False
        try:
            import pythoncom  # type: ignore
            import win32com.client  # type: ignore

            pythoncom.CoInitialize()
            com_inited = True
            app = win32com.client.DispatchEx("PowerPoint.Application")
            pres = app.Presentations.Open(str(pptx_path.resolve()), ReadOnly=True, Untitled=False, WithWindow=False)
            # 32 == ppSaveAsPDF
            pres.SaveAs(str(pdf_tmp.resolve()), 32)
            engine_used = "powerpoint_com+pymupdf"
        except Exception as exc:
            err_notes.append(f"powerpoint_com: {exc}")
        finally:
            try:
                if pres is not None:
                    pres.Close()
            except Exception:
                pass
            try:
                if app is not None:
                    app.Quit()
            except Exception:
                pass
            if com_inited:
                try:
                    import pythoncom  # type: ignore
                    pythoncom.CoUninitialize()
                except Exception:
                    pass

    # 2. Fallback to LibreOffice headless if PDF not created (Windows / macOS / Linux)
    if not pdf_tmp.exists():
        soffice = detect_libreoffice()
        if soffice:
            lo_profile = pdf_tmp.parent / "lo_profile"
            lo_profile.mkdir(parents=True, exist_ok=True)
            try:
                subprocess.run(
                    [
                        soffice,
                        "--headless",
                        "--nologo",
                        "--nofirststartwizard",
                        f"-env:UserInstallation={lo_profile.resolve().as_uri()}",
                        "--convert-to",
                        "pdf",
                        "--outdir",
                        str(pdf_tmp.parent),
                        str(pptx_path.resolve()),
                    ],
                    check=True,
                    capture_output=True,
                    timeout=120,
                    **subprocess_no_window_kwargs(),
                )
                generated = pdf_tmp.parent / (pptx_path.stem + ".pdf")
                if generated.exists():
                    pdf_tmp = generated
                    engine_used = "libreoffice+pymupdf"
            except Exception as exc:
                err_notes.append(f"libreoffice: {exc}")

    if not pdf_tmp.exists():
        shutil.rmtree(pdf_tmp.parent, ignore_errors=True)
        return "not_available", [], "; ".join(err_notes) or "no_pdf_renderer_available"

    # 3. Rasterize PDF pages via PyMuPDF
    png_paths: list[Path] = []
    try:
        try:
            import pymupdf as fitz  # type: ignore
        except ImportError:
            import fitz  # type: ignore

        doc = fitz.open(str(pdf_tmp))
        try:
            for idx, page in enumerate(doc, 1):
                scale = max(1.0, min(2.2, max_width / max(1.0, float(page.rect.width))))
                pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
                out_png = out_dir / f"slide_{idx:02d}.png"
                pix.save(str(out_png))
                png_paths.append(out_png)
        finally:
            doc.close()
    except Exception as exc:
        err_notes.append(f"pymupdf: {exc}")
        return "not_available", [], "; ".join(err_notes)
    finally:
        shutil.rmtree(pdf_tmp.parent, ignore_errors=True)

    return "rendered", png_paths, engine_used


def _compose_baseline_script_from_slide(title: str, blocks: list[dict[str, Any]], tables: list[dict[str, Any]], notes: str) -> tuple[str, str]:
    """Return (baseline_script, source_kind). Prefers speaker notes if non-empty; else hard-parsed text."""
    if notes and len(notes.strip()) >= 12:
        return notes.strip(), "speaker_notes"
    parts: list[str] = []
    seen: set[str] = set()
    if title:
        parts.append(title)
        seen.add(title.lower())
    for b in blocks:
        t = b["text"].strip()
        if t and t.lower() not in seen:
            parts.append(t)
            seen.add(t.lower())
    for tb in tables:
        if tb["markdown"]:
            parts.append(tb["markdown"])
    return "\n\n".join(parts).strip(), "slide_text_extracted"


def compute_slide_fingerprint(slide_like: dict[str, Any]) -> str:
    """Deterministic lightweight content fingerprint for slide-level incremental diffing."""
    payload = "\n|\n".join([
        str(slide_like.get("title") or "").strip(),
        str(slide_like.get("raw_text") or "").strip(),
        str(slide_like.get("speaker_notes") or "").strip(),
        str(int(slide_like.get("shape_count") or 0)),
        str(int(slide_like.get("image_count") or 0)),
        "1" if slide_like.get("hidden") else "0",
    ])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _extract_raw_slides(prs: Presentation, png_paths: list[Path] | None = None) -> tuple[list[dict[str, Any]], list[str]]:
    raw_slides: list[dict[str, Any]] = []
    all_deck_text_chunks: list[str] = []
    pngs = png_paths or []

    for idx, slide in enumerate(prs.slides, 1):
        blocks, tables, img_count = _extract_shapes_recursive(slide.shapes)
        title = ""
        try:
            if slide.shapes.title and slide.shapes.title.text:
                title = slide.shapes.title.text.strip()
        except Exception:
            pass
        if not title:
            for b in blocks:
                if b.get("is_title"):
                    title = b["text"].splitlines()[0].strip()
                    break
        if not title and blocks:
            title = blocks[0]["text"].splitlines()[0].strip()[:90]

        notes = ""
        try:
            if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
                notes = (slide.notes_slide.notes_text_frame.text or "").strip()
        except Exception:
            notes = ""

        hidden = str(slide._element.get("show", "1")) == "0"
        combined_text = "\n".join(
            [b["text"] for b in blocks]
            + [tb["markdown"] for tb in tables]
            + ([notes] if notes else [])
        ).strip()
        all_deck_text_chunks.append(combined_text)

        lang_prof = detect_language_profile(combined_text)
        baseline_text, baseline_source = _compose_baseline_script_from_slide(title, blocks, tables, notes)
        img_path = str(pngs[idx - 1]) if idx - 1 < len(pngs) else None

        rec: dict[str, Any] = {
            "index": idx,
            "code": f"P{idx:02d}",
            "title": title or f"Slide {idx}",
            "hidden": hidden,
            "shape_count": len(slide.shapes),
            "image_count": img_count,
            "text_blocks": blocks,
            "tables": tables,
            "speaker_notes": notes,
            "raw_text": combined_text,
            "image_path": img_path,
            "lang_profile": lang_prof,
            "baseline_text": baseline_text,
            "baseline_source": baseline_source,
        }
        rec["slide_fingerprint"] = compute_slide_fingerprint(rec)
        raw_slides.append(rec)
    return raw_slides, all_deck_text_chunks


def _match_slides_incremental(
    old_slides: list[dict[str, Any]],
    new_raw: list[dict[str, Any]],
) -> tuple[dict[int, tuple[dict[str, Any], str]], list[int], list[int], list[int], int]:
    """Match new slides against old slides by exact fingerprint first, then in-place index fallback.

    Returns:
        matches: {new_idx: (old_slide, match_kind)} where match_kind in ('unchanged', 'modified')
        unchanged_idxs, updated_idxs, added_idxs, removed_count
    """
    old_by_fp: dict[str, list[dict[str, Any]]] = {}
    old_by_idx: dict[int, dict[str, Any]] = {}
    for os_item in old_slides:
        oidx = int(os_item.get("index") or 0)
        old_by_idx[oidx] = os_item
        fp = str(os_item.get("slide_fingerprint") or compute_slide_fingerprint(os_item))
        old_by_fp.setdefault(fp, []).append(os_item)

    used_old_idxs: set[int] = set()
    matches: dict[int, tuple[dict[str, Any], str]] = {}
    unchanged_idxs: list[int] = []
    updated_idxs: list[int] = []
    added_idxs: list[int] = []

    # Pass 1: exact content fingerprint match (handles insertions/deletions/reordering cleanly)
    for rs in new_raw:
        nidx = int(rs["index"])
        fp = rs["slide_fingerprint"]
        cands = [o for o in old_by_fp.get(fp, []) if int(o.get("index") or 0) not in used_old_idxs]
        if cands:
            cands.sort(key=lambda o: abs(int(o.get("index") or 0) - nidx))
            picked = cands[0]
            used_old_idxs.add(int(picked.get("index") or 0))
            matches[nidx] = (picked, "unchanged")
            unchanged_idxs.append(nidx)

    # Pass 2: in-place modified slide match by identical index
    for rs in new_raw:
        nidx = int(rs["index"])
        if nidx in matches:
            continue
        cand = old_by_idx.get(nidx)
        if cand is not None and nidx not in used_old_idxs:
            used_old_idxs.add(nidx)
            matches[nidx] = (cand, "modified")
            updated_idxs.append(nidx)
        else:
            added_idxs.append(nidx)

    removed_count = max(0, len(old_slides) - len(used_old_idxs))
    return matches, sorted(unchanged_idxs), sorted(updated_idxs), sorted(added_idxs), removed_count


def parse_pptx_to_deck(
    pptx_path: str | Path,
    store: StateStore,
    deck_name: str | None = None,
    render_images: bool = True,
    target_lang: str | None = None,
) -> dict[str, Any]:
    """Hard-parse a .pptx file into a persisted Deck record with auto EN/ZH slot assignment."""
    src = Path(pptx_path).expanduser().resolve()
    if not src.exists() or not src.is_file():
        raise FileNotFoundError(f"PPTX file not found: {src}")
    if src.suffix.lower() != ".pptx":
        raise ValueError(f"Only .pptx files are supported (got '{src.suffix}').")

    st = src.stat()
    file_hash = sha256_file(src)
    short_hash = file_hash[:10]
    base_slug = safe_slug(deck_name or src.stem, max_len=40)
    deck_id = f"{base_slug}-{short_hash}"
    deck_root = store.deck_dir(deck_id)
    slides_img_dir = deck_root / "slides_img"

    prs = Presentation(str(src))
    slide_width_pt = round(float(prs.slide_width) / 12700.0, 1) if prs.slide_width else 960.0
    slide_height_pt = round(float(prs.slide_height) / 12700.0, 1) if prs.slide_height else 540.0

    # Render images if requested (skip re-rendering if identical hash already rendered all slides)
    expected_count = len(prs.slides)
    existing_pngs = sorted(slides_img_dir.glob("slide_*.png")) if slides_img_dir.exists() else []
    if not render_images:
        render_status, png_paths, render_detail = "skipped", [], "render_images=False"
    elif len(existing_pngs) == expected_count and expected_count > 0:
        render_status, png_paths, render_detail = "rendered", existing_pngs, "reused_cached_pngs"
    else:
        render_status, png_paths, render_detail = _render_pptx_to_pngs(src, slides_img_dir)

    raw_slides, all_deck_text_chunks = _extract_raw_slides(prs, png_paths)

    # Deck-level binary language classification (EN vs ZH preset slot)
    deck_lang = detect_language_profile("\n\n".join(all_deck_text_chunks))
    primary_slot = deck_lang["primary_slot"]  # "en" or "zh"
    default_target = target_lang or deck_lang["secondary_slot"]

    # Preserve existing manual edits if re-importing exact same deck_id
    prev_deck = store.load_deck(deck_id)
    prev_by_idx = {s["index"]: s for s in (prev_deck.get("slides", []) if prev_deck else [])}

    slides_final: list[dict[str, Any]] = []
    for rs in raw_slides:
        idx = rs["index"]
        slot = rs["lang_profile"]["primary_slot"] if rs["lang_profile"]["detected_script"] != "empty" else primary_slot
        other_slot = "zh" if slot == "en" else "en"
        prev = prev_by_idx.get(idx, {})
        prev_scripts = prev.get("scripts") or {}

        scripts: dict[str, str] = {
            "en": prev_scripts.get("en", ""),
            "zh": prev_scripts.get("zh", ""),
        }
        for k, v in prev_scripts.items():
            if k not in scripts:
                scripts[k] = v

        script_sources: dict[str, str] = dict(prev.get("script_sources") or {})
        if not scripts.get(slot):
            scripts[slot] = rs["baseline_text"]
            script_sources[slot] = f"hard_parse:{rs['baseline_source']}"
        if other_slot not in script_sources and not scripts.get(other_slot):
            script_sources[other_slot] = "pending_generation"

        slides_final.append({
            "index": idx,
            "code": rs["code"],
            "title": rs["title"],
            "hidden": rs["hidden"],
            "shape_count": rs["shape_count"],
            "image_count": rs["image_count"],
            "text_blocks": rs["text_blocks"],
            "tables": rs["tables"],
            "speaker_notes": rs["speaker_notes"],
            "raw_text": rs["raw_text"],
            "image_path": rs["image_path"],
            "lang_profile": rs["lang_profile"],
            "slide_fingerprint": rs["slide_fingerprint"],
            "source_updated": False,
            "assigned_slot": slot,
            "scripts": scripts,
            "script_sources": script_sources,
            "vocab": prev.get("vocab") or None,
        })

    deck = {
        "schema_version": "deck_v1",
        "deck_id": deck_id,
        "deck_name": deck_name or src.stem,
        "source_path": str(src),
        "source_filename": src.name,
        "source_sha256": file_hash,
        "source_mtime_ns": int(st.st_mtime_ns),
        "source_size": int(st.st_size),
        "slide_width_pt": slide_width_pt,
        "slide_height_pt": slide_height_pt,
        "slide_count": len(slides_final),
        "deck_lang_profile": deck_lang,
        "primary_slot": primary_slot,
        "target_lang": default_target,
        "render_status": render_status,
        "render_detail": render_detail,
        "created_at": (prev_deck or {}).get("created_at") or now_iso(),
        "updated_at": now_iso(),
        "slides": slides_final,
    }
    return store.save_deck(deck)


def check_pptx_source_update(deck: dict[str, Any], store: StateStore) -> dict[str, Any]:
    """Ultra-lightweight 3-tier check (mtime+size -> SHA-256 -> OOXML slide diff; zero image rendering)."""
    src_raw = str(deck.get("source_path") or "").strip()
    if not src_raw:
        return {"ok": True, "available": False, "changed": False, "reason": "no_source_path", "check_mode": "none"}
    src = Path(src_raw)
    if not src.is_file():
        return {
            "ok": True,
            "available": False,
            "changed": False,
            "reason": "source_missing_or_moved",
            "source_path": src_raw,
            "check_mode": "stat_missing",
        }

    st = src.stat()
    cur_mtime = int(st.st_mtime_ns)
    cur_size = int(st.st_size)
    old_mtime = deck.get("source_mtime_ns")
    old_size = deck.get("source_size")
    old_sha = str(deck.get("source_sha256") or "")

    # Tier 1: O(1) stat fast-path (reads 0 bytes!)
    if old_mtime is not None and old_size is not None and int(old_mtime) == cur_mtime and int(old_size) == cur_size:
        return {
            "ok": True,
            "available": True,
            "changed": False,
            "check_mode": "stat_fast",
            "deck_id": deck["deck_id"],
            "source_path": str(src),
            "source_sha256": old_sha,
        }

    # Tier 2: SHA-256 verification
    new_sha = sha256_file(src)
    if old_sha and new_sha == old_sha:
        # File was touched/re-saved with identical bytes -> update stat cache cleanly
        deck["source_mtime_ns"] = cur_mtime
        deck["source_size"] = cur_size
        atomic_write_json(store.deck_json_path(deck["deck_id"]), deck)
        return {
            "ok": True,
            "available": True,
            "changed": False,
            "check_mode": "sha256_same",
            "deck_id": deck["deck_id"],
            "source_path": str(src),
            "source_sha256": new_sha,
        }

    # Tier 3: Lightweight OOXML slide diff (pure python-pptx, zero rendering!)
    old_slides = deck.get("slides") or []
    try:
        prs = Presentation(str(src))
        new_raw, _ = _extract_raw_slides(prs, None)
        _, unchanged_idxs, updated_idxs, added_idxs, removed_cnt = _match_slides_incremental(old_slides, new_raw)
    except Exception as exc:
        return {
            "ok": True,
            "available": True,
            "changed": True,
            "check_mode": "sha256_changed_ooxml_busy",
            "deck_id": deck["deck_id"],
            "source_path": str(src),
            "old_sha256": old_sha,
            "new_sha256": new_sha,
            "old_slide_count": len(old_slides),
            "new_slide_count": len(old_slides),
            "unchanged_slides": [],
            "updated_slides": [],
            "added_slides": [],
            "removed_slide_count": 0,
            "summary": f"检测到源 PPTX 文件有变动（{src.name}），可点击更新同步最新内容。",
            "detail": str(exc),
        }

    parts: list[str] = []
    if updated_idxs:
        parts.append(f"改动 {len(updated_idxs)} 页")
    if added_idxs:
        parts.append(f"新增 {len(added_idxs)} 页")
    if removed_cnt:
        parts.append(f"删减 {removed_cnt} 页")
    if not parts:
        parts.append("版式/样式或媒体已更新")
    summary = f"检测到源 PPTX 已更新（共 {len(new_raw)} 页：" + "、".join(parts) + f"，{len(unchanged_idxs)} 页未变）"

    return {
        "ok": True,
        "available": True,
        "changed": True,
        "check_mode": "ooxml_light_diff",
        "deck_id": deck["deck_id"],
        "source_path": str(src),
        "source_filename": src.name,
        "old_sha256": old_sha,
        "new_sha256": new_sha,
        "old_slide_count": len(old_slides),
        "new_slide_count": len(new_raw),
        "unchanged_slides": unchanged_idxs,
        "updated_slides": updated_idxs,
        "added_slides": added_idxs,
        "removed_slide_count": removed_cnt,
        "summary": summary,
    }


def _remap_vocab_slide_indices(store: StateStore, deck_id: str, old_to_new: dict[int, int]) -> int:
    """Update slide_index / slide_code references in unfamiliar & familiar stores when slides shift positions."""
    shifted = {k: v for k, v in old_to_new.items() if k != v}
    if not shifted:
        return 0
    remapped = 0
    for path in (store.unfamiliar_vocab_path, store.familiar_sentences_path):
        data = read_json_safe(path)
        if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
            continue
        dirty = False
        for entry in data["entries"].values():
            if isinstance(entry, dict) and entry.get("deck_id") == deck_id:
                old_i = int(entry.get("slide_index") or 0)
                if old_i in shifted:
                    new_i = shifted[old_i]
                    entry["slide_index"] = new_i
                    entry["slide_code"] = f"P{new_i:02d}"
                    dirty = True
                    remapped += 1
        if dirty:
            data["updated_at"] = now_iso()
            atomic_write_json(path, data)
    return remapped


def sync_pptx_deck(
    deck_id: str,
    store: StateStore,
    render_images: bool = True,
) -> dict[str, Any]:
    """Incrementally sync an existing deck from its modified source .pptx while preserving polished scripts & vocab."""
    deck = store.load_deck(deck_id or None)
    if not deck:
        raise FileNotFoundError(f"Deck not found: {deck_id or '(active)'}")
    src_raw = str(deck.get("source_path") or "").strip()
    if not src_raw:
        raise ValueError("Active deck has no bound source_path to sync from.")
    src = Path(src_raw).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Source PPTX not found: {src}")

    # Always write a full pre-sync recovery checkpoint of scripts + unfamiliar/familiar vocab first!
    backup = store.write_autosave_snapshot(deck["deck_id"], reason="pre_pptx_sync")

    st = src.stat()
    new_sha = sha256_file(src)
    prs = Presentation(str(src))
    slide_width_pt = round(float(prs.slide_width) / 12700.0, 1) if prs.slide_width else deck.get("slide_width_pt", 960.0)
    slide_height_pt = round(float(prs.slide_height) / 12700.0, 1) if prs.slide_height else deck.get("slide_height_pt", 540.0)

    deck_root = store.deck_dir(deck["deck_id"])
    slides_img_dir = deck_root / "slides_img"
    if not render_images:
        render_status, png_paths, render_detail = "skipped", [], "render_images=False"
    else:
        render_status, png_paths, render_detail = _render_pptx_to_pngs(src, slides_img_dir)
        # Clean up stale slide PNGs beyond new slide count
        if slides_img_dir.exists():
            valid_names = {p.name for p in png_paths}
            for old_png in slides_img_dir.glob("slide_*.png"):
                if old_png.name not in valid_names:
                    try:
                        old_png.unlink()
                    except OSError:
                        pass

    new_raw, all_chunks = _extract_raw_slides(prs, png_paths)
    old_slides = deck.get("slides") or []
    matches, unchanged_idxs, updated_idxs, added_idxs, removed_cnt = _match_slides_incremental(old_slides, new_raw)

    deck_lang = detect_language_profile("\n\n".join(all_chunks))
    primary_slot = str(deck.get("primary_slot") or deck_lang["primary_slot"])

    slides_final: list[dict[str, Any]] = []
    old_to_new: dict[int, int] = {}
    preserved_scripts_count = 0

    for rs in new_raw:
        nidx = int(rs["index"])
        slot = rs["lang_profile"]["primary_slot"] if rs["lang_profile"]["detected_script"] != "empty" else primary_slot
        other_slot = "zh" if slot == "en" else "en"
        matched = matches.get(nidx)

        if matched:
            prev, kind = matched
            old_to_new[int(prev.get("index") or nidx)] = nidx
            prev_scripts = dict(prev.get("scripts") or {})
            prev_sources = dict(prev.get("script_sources") or {})
            scripts: dict[str, str] = {"en": prev_scripts.get("en", ""), "zh": prev_scripts.get("zh", "")}
            for k, v in prev_scripts.items():
                if k not in scripts:
                    scripts[k] = v
            script_sources = dict(prev_sources)

            if kind == "unchanged":
                if not scripts.get(slot):
                    scripts[slot] = rs["baseline_text"]
                    script_sources[slot] = f"hard_parse:{rs['baseline_source']}"
                if any(str(v or "").strip() for v in scripts.values()):
                    preserved_scripts_count += 1
                src_updated_flag = False
            else:
                # Modified slide: auto-refresh strictly untouched hard_parse slots, NEVER wipe manual/agent/trans edits!
                prev_slot_src = str(script_sources.get(slot) or "")
                if not scripts.get(slot) or prev_slot_src.startswith("hard_parse:") or prev_slot_src == "pending_generation":
                    scripts[slot] = rs["baseline_text"]
                    script_sources[slot] = f"hard_parse:{rs['baseline_source']}"
                else:
                    preserved_scripts_count += 1
                if other_slot not in script_sources and not scripts.get(other_slot):
                    script_sources[other_slot] = "pending_generation"
                src_updated_flag = True

            slides_final.append({
                "index": nidx,
                "code": rs["code"],
                "title": rs["title"],
                "hidden": rs["hidden"],
                "shape_count": rs["shape_count"],
                "image_count": rs["image_count"],
                "text_blocks": rs["text_blocks"],
                "tables": rs["tables"],
                "speaker_notes": rs["speaker_notes"],
                "raw_text": rs["raw_text"],
                "image_path": rs["image_path"] or (prev.get("image_path") if kind == "unchanged" else None),
                "lang_profile": rs["lang_profile"],
                "slide_fingerprint": rs["slide_fingerprint"],
                "source_updated": src_updated_flag,
                "assigned_slot": prev.get("assigned_slot") or slot,
                "scripts": scripts,
                "script_sources": script_sources,
                "vocab": prev.get("vocab") if kind == "unchanged" else None,
            })
        else:
            scripts = {"en": "", "zh": ""}
            scripts[slot] = rs["baseline_text"]
            script_sources = {
                slot: f"hard_parse:{rs['baseline_source']}",
                other_slot: "pending_generation",
            }
            slides_final.append({
                "index": nidx,
                "code": rs["code"],
                "title": rs["title"],
                "hidden": rs["hidden"],
                "shape_count": rs["shape_count"],
                "image_count": rs["image_count"],
                "text_blocks": rs["text_blocks"],
                "tables": rs["tables"],
                "speaker_notes": rs["speaker_notes"],
                "raw_text": rs["raw_text"],
                "image_path": rs["image_path"],
                "lang_profile": rs["lang_profile"],
                "slide_fingerprint": rs["slide_fingerprint"],
                "source_updated": True,
                "assigned_slot": slot,
                "scripts": scripts,
                "script_sources": script_sources,
                "vocab": None,
            })

    remapped_vocab = _remap_vocab_slide_indices(store, deck["deck_id"], old_to_new)

    deck["source_sha256"] = new_sha
    deck["source_mtime_ns"] = int(st.st_mtime_ns)
    deck["source_size"] = int(st.st_size)
    deck["slide_width_pt"] = slide_width_pt
    deck["slide_height_pt"] = slide_height_pt
    deck["slide_count"] = len(slides_final)
    deck["deck_lang_profile"] = deck_lang
    deck["render_status"] = render_status
    deck["render_detail"] = render_detail
    deck["last_synced_at"] = now_iso()
    deck["slides"] = slides_final
    store.save_deck(deck)

    return {
        "ok": True,
        "deck_id": deck["deck_id"],
        "deck_name": deck.get("deck_name", deck["deck_id"]),
        "old_slide_count": len(old_slides),
        "new_slide_count": len(slides_final),
        "unchanged_slides": unchanged_idxs,
        "updated_slides": updated_idxs,
        "added_slides": added_idxs,
        "removed_slide_count": removed_cnt,
        "preserved_scripts_count": preserved_scripts_count,
        "remapped_vocab_refs": remapped_vocab,
        "render_status": render_status,
        "render_detail": render_detail,
        "source_sha256": new_sha,
        "backup_path": backup.get("recovery_path") or backup.get("snapshot_path"),
        "synced_at": deck["last_synced_at"],
    }
