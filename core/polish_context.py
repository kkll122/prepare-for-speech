# -*- coding: utf-8 -*-
"""Dedicated Context-Aware Polish Packet Builder (default: ±1 adjacent slide images + ±5 slides text)."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .state_store import StateStore, atomic_write_json, now_iso

NUMBER_TOKEN_RE = re.compile(r"(?:\$?\d+(?:[.,]\d+)?%?(?:\s*[kMBT×x])?|\b(?:GB|NB|DL|SL|ISO|IEC)(?:/[A-Z]+)?\s*\d{2,6}(?:-\d{2,4})?\b)")


def build_polish_packet(
    deck: dict[str, Any],
    slide_index: int,
    store: StateStore,
    img_radius: int = 1,
    text_radius: int = 5,
    target_wpm: float = 125.0,
    extra_instructions: str = "",
) -> dict[str, Any]:
    slides = deck.get("slides") or []
    total = len(slides)
    if total == 0:
        raise ValueError("Deck has no slides.")
    idx = max(1, min(total, int(slide_index)))
    img_r = max(0, min(5, int(img_radius)))
    txt_r = max(0, min(15, int(text_radius)))

    img_start = max(1, idx - img_r)
    img_end = min(total, idx + img_r)
    txt_start = max(1, idx - txt_r)
    txt_end = min(total, idx + txt_r)

    image_context: list[dict[str, Any]] = []
    for s in slides[img_start - 1 : img_end]:
        role = "current" if s["index"] == idx else ("prev" if s["index"] < idx else "next")
        ip = s.get("image_path")
        image_context.append({
            "index": s["index"],
            "code": s["code"],
            "role": role,
            "title": s["title"],
            "image_path": ip,
            "image_exists": bool(ip and Path(ip).exists()),
        })

    text_context: list[dict[str, Any]] = []
    for s in slides[txt_start - 1 : txt_end]:
        text_context.append({
            "index": s["index"],
            "code": s["code"],
            "is_target": s["index"] == idx,
            "title": s["title"],
            "assigned_slot": s.get("assigned_slot", deck.get("primary_slot", "en")),
            "raw_text": (s.get("raw_text") or "")[:1800],
            "scripts": s.get("scripts") or {},
        })

    cur_slide = slides[idx - 1]
    locked_tokens = sorted(set(NUMBER_TOKEN_RE.findall(cur_slide.get("raw_text") or "")))[:40]
    cfg = store.get_config()
    polish_sys = str((cfg.get("prompt_settings") or {}).get("polish_system_prompt") or "").strip()

    packet_path = store.polish_dir / f"{deck['deck_id']}_P{idx:02d}.json"
    packet: dict[str, Any] = {
        "schema_version": "polish_packet_v1",
        "created_at": now_iso(),
        "deck_id": deck["deck_id"],
        "deck_name": deck.get("deck_name", deck["deck_id"]),
        "total_slides": total,
        "target_slide": {
            "index": idx,
            "code": cur_slide["code"],
            "title": cur_slide["title"],
            "assigned_slot": cur_slide.get("assigned_slot", "en"),
            "scripts": cur_slide.get("scripts") or {},
            "raw_text": cur_slide.get("raw_text") or "",
        },
        "window": {
            "img_radius": img_r,
            "text_radius": txt_r,
            "img_range": [img_start, img_end],
            "text_range": [txt_start, txt_end],
        },
        "image_context": image_context,
        "text_context": text_context,
        "invariants": {
            "locked_numbers_and_codes": locked_tokens,
            "rules": [
                "Preserve every number, unit, standard ID, and engineering polarity verbatim.",
                "Ensure natural spoken cadence around target WPM; smooth transition from previous slide and into next slide.",
                "De-robotize non-specific parallel lists of codes or tags (summarize generically unless an exact citation is required).",
                "Keep EN and ZH scripts semantically aligned and write the polished result back via update_slide_script.",
            ],
        },
        "target_wpm": target_wpm,
        "polish_system_prompt": polish_sys,
        "extra_instructions": extra_instructions.strip(),
        "packet_path": str(packet_path),
    }
    atomic_write_json(packet_path, packet)

    img_lines = "\n".join(
        f"- [{ic['role'].upper()}] {ic['code']} ({ic['title']}): `{ic['image_path']}`"
        if ic["image_exists"]
        else f"- [{ic['role'].upper()}] {ic['code']} ({ic['title']}): *(image not_available)*"
        for ic in image_context
    )
    sys_block = f"**系统提示词设定**：\n{polish_sys}\n\n" if polish_sys else ""
    agent_prompt = (
        f"请深度润色演示文稿 `{deck.get('deck_name')}`（deck_id=`{deck['deck_id']}`）第 **{cur_slide['code']}** 页"
        f"（《{cur_slide['title']}》）的中英文演讲稿。\n\n"
        f"{sys_block}"
        f"**请先读取以下上下文材料**：\n"
        f"1. **前后页视觉图像（±{img_r} 页）**：\n{img_lines}\n"
        f"2. **±{txt_r} 页文字与上下文数据包**：`{packet_path}`（覆盖第 P{txt_start:02d}–P{txt_end:02d} 页原始硬解析文字、现有中英文稿与数字/标准号锁）。\n\n"
        f"**润色要求**：\n"
        f"- 核对图文一致性，保持数字/单位/规范号/否定极性零改动；\n"
        f"- 衔接前后页逻辑过渡，口语流畅自然（英文目标约 {int(round(target_wpm))} WPM）；\n"
        f"- 避免机器式连续罗列非特指规范或标签（非精确指代时用概括词自然带过）；\n"
        f"{('- 附加要求：' + extra_instructions.strip() + chr(10)) if extra_instructions.strip() else ''}"
        f"- 润色完成后，请直接调用 MCP 工具 `update_slide_script(deck_id=\"{deck['deck_id']}\", slide_index={idx}, en_text=..., zh_text=..., source_tag=\"agent_polished\")` 回写到右侧工作台。"
    )
    packet["agent_prompt"] = agent_prompt
    atomic_write_json(packet_path, packet)
    return packet
