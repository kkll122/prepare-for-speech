# -*- coding: utf-8 -*-
"""Prepare for Speech CLI — Multi-subcommand automation tool (writes structured JSON to --output)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.lexicon_engine import LexiconEngine
from core.polish_context import build_polish_packet
from core.ppt_parser import parse_pptx_to_deck
from core.state_store import StateStore
from core.trans_registry import TransRegistry
from core.tts_bridge import TtsBridge


def _write_out(out_path: str | None, payload: dict) -> None:
    if out_path:
        p = Path(out_path).expanduser().resolve()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"OK: wrote {p}")
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2))


def main() -> int:
    parser = argparse.ArgumentParser(prog="prepare-for-speech-cli", description="Prepare for Speech CLI")
    parser.add_argument("--data-dir", default=None, help="Override persistent data directory")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_parse = sub.add_parser("parse", help="Hard-parse a .pptx deck and classify EN/ZH slot")
    p_parse.add_argument("pptx_path")
    p_parse.add_argument("--deck-name", default=None)
    p_parse.add_argument("--no-render", action="store_true")
    p_parse.add_argument("--output", required=True)

    p_trans = sub.add_parser("translate", help="Translate or draft slide script using active trans model card")
    p_trans.add_argument("--deck-id", required=True)
    p_trans.add_argument("--slide", type=int, required=True)
    p_trans.add_argument("--target-lang", default=None)
    p_trans.add_argument("--mode", choices=("translate", "draft_speech"), default="translate")
    p_trans.add_argument("--card-id", default=None)
    p_trans.add_argument("--output", required=True)

    p_polish = sub.add_parser("polish-packet", help="Build ±1 image + ±5 text context packet for agent polishing")
    p_polish.add_argument("--deck-id", required=True)
    p_polish.add_argument("--slide", type=int, required=True)
    p_polish.add_argument("--img-radius", type=int, default=1)
    p_polish.add_argument("--text-radius", type=int, default=5)
    p_polish.add_argument("--output", required=True)

    p_vocab = sub.add_parser("vocab", help="Extract separated advanced academic & domain vocabulary")
    p_vocab.add_argument("--deck-id", required=True)
    p_vocab.add_argument("--slide", type=int, default=0, help="Slide index (0 = entire deck)")
    p_vocab.add_argument("--limit", type=int, required=True, help="Explicit max items per track")
    p_vocab.add_argument("--export-format", choices=("json", "markdown", "csv"), default="json")
    p_vocab.add_argument("--output", required=True)

    p_card = sub.add_parser("card-register", help="Register or update a translation model card JSON")
    p_card.add_argument("card_json_path")
    p_card.add_argument("--activate", action="store_true")
    p_card.add_argument("--output", required=True)

    p_lex = sub.add_parser("lexicon-import", help="Import an external lexicon pack (.lexicon.json/.csv/.txt)")
    p_lex.add_argument("source_path")
    p_lex.add_argument("--pack-id", default=None)
    p_lex.add_argument("--name", default=None)
    p_lex.add_argument("--category", choices=("base_exclude", "exam_tier", "domain_glossary", "user_custom"), default="exam_tier")
    p_lex.add_argument("--level", default="Custom")
    p_lex.add_argument("--output", required=True)

    p_tts = sub.add_parser("tts", help="Synthesize shadowing audio via local Qwen3-TTS")
    p_tts.add_argument("--text", required=True)
    p_tts.add_argument("--lang", default="en")
    p_tts.add_argument("--speaker", default="Aiden")
    p_tts.add_argument("--wpm", type=float, default=125.0)
    p_tts.add_argument("--output", required=True)

    args = parser.parse_args()
    store = StateStore(args.data_dir)

    try:
        if args.cmd == "parse":
            deck = parse_pptx_to_deck(args.pptx_path, store, deck_name=args.deck_name, render_images=not args.no_render)
            summary = {
                "ok": True,
                "deck_id": deck["deck_id"],
                "deck_name": deck["deck_name"],
                "slide_count": deck["slide_count"],
                "primary_slot": deck["primary_slot"],
                "target_lang": deck["target_lang"],
                "render_status": deck["render_status"],
                "deck_json_path": str(store.deck_json_path(deck["deck_id"])),
            }
            _write_out(args.output, summary)
        elif args.cmd == "translate":
            deck = store.load_deck(args.deck_id)
            if not deck:
                raise FileNotFoundError(f"Deck not found: {args.deck_id}")
            slide = deck["slides"][args.slide - 1]
            src_lang = slide.get("assigned_slot", deck["primary_slot"])
            tgt_lang = args.target_lang or ("zh" if src_lang == "en" else "en")
            src_txt = (slide["scripts"].get(src_lang) or slide.get("raw_text") or "").strip()
            reg = TransRegistry(store)
            res = reg.translate_or_draft(src_txt, src_lang, tgt_lang, mode=args.mode, card_id=args.card_id)
            slide["scripts"][tgt_lang] = res["text"]
            slide["script_sources"][tgt_lang] = f"trans:{res['card_id']}:{res['model_used']}"
            store.save_deck(deck)
            _write_out(args.output, res)
        elif args.cmd == "polish-packet":
            deck = store.load_deck(args.deck_id)
            if not deck:
                raise FileNotFoundError(f"Deck not found: {args.deck_id}")
            pkt = build_polish_packet(deck, args.slide, store, img_radius=args.img_radius, text_radius=args.text_radius)
            _write_out(args.output, pkt)
        elif args.cmd == "vocab":
            deck = store.load_deck(args.deck_id)
            if not deck:
                raise FileNotFoundError(f"Deck not found: {args.deck_id}")
            eng = LexiconEngine(store)
            if args.slide > 0:
                s = deck["slides"][args.slide - 1]
                txt = (s["scripts"].get("en") or s.get("raw_text") or "").strip()
            else:
                txt = "\n".join((s["scripts"].get("en") or s.get("raw_text") or "") for s in deck["slides"])
            res = eng.extract_vocabulary(txt, max_items=args.limit)
            if args.export_format == "json":
                _write_out(args.output, res)
            else:
                out_p = Path(args.output).expanduser().resolve()
                out_p.parent.mkdir(parents=True, exist_ok=True)
                out_p.write_text(eng.export_vocabulary(res, fmt=args.export_format), encoding="utf-8")
                print(f"OK: exported {args.export_format} to {out_p}")
        elif args.cmd == "card-register":
            res = TransRegistry(store).register_model_card(args.card_json_path, activate=args.activate)
            _write_out(args.output, res)
        elif args.cmd == "lexicon-import":
            res = LexiconEngine(store).import_pack(
                args.source_path, pack_id=args.pack_id, name=args.name, category=args.category, level=args.level
            )
            _write_out(args.output, res)
        elif args.cmd == "tts":
            res = TtsBridge(store).synthesize(
                text=args.text, lang_code=args.lang, speaker=args.speaker, target_wpm=args.wpm, return_base64=False
            )
            _write_out(args.output, res)
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
