# -*- coding: utf-8 -*-
"""Pluginized Capability Registry & Hot-Model Preflight Guidance Engine.

Provides a unified, declarative 5-slot plugin architecture across Prepare for Speech:
  1. `tts`         — Voice synthesis plugins (qwen3_local, kokoro_cpu, edge_tts, openai_compat, system_os)
  2. `translation` — Script drafting & translation plugins (registered model_card_v1 cards + agent_direct)
  3. `calibration` — Tempo & loudness calibration plugins (ffmpeg_rubberband, ffmpeg_atempo, none)
  4. `dictionary`  — Offline zero-token dictionary plugins (user custom drop-in / bundled MIT ECDICT)
  5. `renderer`    — PPTX slide preview renderer plugins (PowerPoint COM, LibreOffice + PyMuPDF)

Also discovers optional external declarative manifests under `<data-dir>/plugins/*.plugin.json`,
and powers on-demand interactive guidance modals whenever a user triggers an action whose hot
model or runtime plugin is missing, offline, or degraded.
"""
from __future__ import annotations

import importlib.util
import os
import shutil
import sys
from pathlib import Path
from typing import Any

from .lexicon_engine import LexiconEngine
from .ppt_parser import detect_libreoffice
from .state_store import StateStore, read_json_safe
from .trans_registry import TransRegistry
from .tts_bridge import TtsBridge

NEURAL_TTS_PROVIDERS = ("qwen3_local", "kokoro_cpu", "edge_tts", "openai_compat")


def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


def _detect_libreoffice() -> str | None:
    return detect_libreoffice()


def _libreoffice_install_cmd() -> str:
    if os.name == "nt":
        return "winget install --id TheDocumentFoundation.LibreOffice -e"
    if sys.platform == "darwin":
        return "brew install --cask libreoffice"
    return "sudo apt install -y libreoffice"


def _ffmpeg_install_cmd() -> str:
    if os.name == "nt":
        return "winget install --id Gyan.FFmpeg -e"
    if sys.platform == "darwin":
        return "brew install ffmpeg"
    return "sudo apt install -y ffmpeg"


def _model_matches(configured: str, loaded_models: list[str]) -> bool:
    cfg = (configured or "").strip().lower()
    if not cfg or not loaded_models:
        return False
    for m in loaded_models:
        ml = str(m or "").strip().lower()
        if not ml:
            continue
        if cfg == ml or cfg in ml or ml in cfg:
            return True
    return False


class PluginRegistry:
    def __init__(
        self,
        store: StateStore,
        tts: TtsBridge,
        trans: TransRegistry,
        lexicon: LexiconEngine,
    ) -> None:
        self.store = store
        self.tts = tts
        self.trans = trans
        self.lexicon = lexicon

    def list_external_plugins(self) -> list[dict[str, Any]]:
        """Discover optional declarative `*.plugin.json` manifests dropped into `<data-dir>/plugins/`."""
        out: list[dict[str, Any]] = []
        folder = self.store.plugins_dir
        if not folder.exists():
            return out
        for p in sorted(folder.glob("*.plugin.json")):
            data = read_json_safe(p)
            if not isinstance(data, dict) or not data.get("id"):
                continue
            out.append({
                "id": str(data.get("id")),
                "name": str(data.get("name") or data.get("id")),
                "slot": str(data.get("slot") or "custom"),
                "version": str(data.get("version") or "1.0.0"),
                "description": str(data.get("description") or ""),
                "enabled": bool(data.get("enabled", True)),
                "path": str(p),
            })
        return out

    def probe_renderers(self) -> dict[str, Any]:
        has_win_com = os.name == "nt" and (_has_module("win32com") or _has_module("comtypes"))
        soffice = _detect_libreoffice()
        has_fitz = _has_module("pymupdf") or _has_module("fitz")
        lo_ready = bool(soffice and has_fitz)
        return {
            "any_available": bool(has_win_com or lo_ready),
            "powerpoint_com": {
                "available": has_win_com,
                "status_label": "可用 (Windows COM)" if has_win_com else ("仅 Windows" if os.name != "nt" else "未装 pywin32"),
                "install_cmd": "pip install pywin32" if os.name == "nt" else "",
            },
            "libreoffice_pymupdf": {
                "available": lo_ready,
                "soffice_path": soffice or "",
                "pymupdf_installed": has_fitz,
                "status_label": "可用" if lo_ready else ("缺 LibreOffice" if not soffice else "缺 PyMuPDF"),
                "install_cmd": _libreoffice_install_cmd() if not soffice else "pip install PyMuPDF",
            },
        }

    def get_plugin_hub(self, probe_translation: bool = True) -> dict[str, Any]:
        """Return a unified 5-slot plugin & hot-model readiness matrix for the UI Plugin Hub and main agent."""
        cfg = self.store.get_config()
        tts_probe = self.tts.probe_backends()
        provs = tts_probe["providers"]
        cal = tts_probe["calibration"]
        renderers = self.probe_renderers()
        od_info = self.lexicon.offline_dict.get_info()

        active_card = self.trans.get_card()
        all_cards = self.trans.list_cards()
        trans_probe = self.trans.probe_provider(active_card["id"]) if probe_translation else {"online": False, "skipped": True}
        ep = self.trans.get_effective_endpoint(active_card)
        is_local_ep = any(h in str(ep.get("base_url") or "") for h in ("127.0.0.1", "localhost", "::1"))
        loaded_models = list(trans_probe.get("loaded_models") or [])
        hot_trans_ok = bool(
            trans_probe.get("online")
            and (
                not loaded_models
                and not is_local_ep
                or _model_matches(str(ep.get("model_id") or ""), loaded_models)
            )
        )

        # Build TTS slot items
        tts_cfg = cfg.get("tts_defaults") or {}
        tts_port = int(tts_cfg.get("service_port") or 5055)
        tts_items = [
            {
                "id": "qwen3_local",
                "name": "Qwen3-TTS (本地 GPU)",
                "available": bool(provs["qwen3_local"]["available"]),
                "hot_loaded": bool(provs["qwen3_local"]["available"] and provs["qwen3_local"]["model_loaded"]),
                "status_label": (
                    "热模型已驻留" if provs["qwen3_local"]["available"] and provs["qwen3_local"]["model_loaded"]
                    else ("服务在线·按需加载" if provs["qwen3_local"]["available"] else "服务未启动")
                ),
                "badge_cls": "ok" if provs["qwen3_local"]["available"] else "warn",
                "install_cmd": f"prepare-for-speech-tts --port {tts_port}",
                "can_auto_spawn": bool(provs["qwen3_local"]["can_auto_spawn"]),
            },
            {
                "id": "kokoro_cpu",
                "name": "Kokoro 82M (本地 CPU)",
                "available": bool(provs["kokoro_cpu"]["available"]),
                "hot_loaded": bool(provs["kokoro_cpu"]["available"]),
                "status_label": "已就绪" if provs["kokoro_cpu"]["available"] else ("缺模型路径" if provs["kokoro_cpu"]["package_installed"] else "未安装"),
                "badge_cls": "ok" if provs["kokoro_cpu"]["available"] else "",
                "install_cmd": "pip install kokoro-onnx soundfile numpy",
            },
            {
                "id": "edge_tts",
                "name": "Edge-TTS (免费云端神经声)",
                "available": bool(provs["edge_tts"]["available"]),
                "hot_loaded": bool(provs["edge_tts"]["available"]),
                "status_label": "已就绪" if provs["edge_tts"]["available"] else "未安装",
                "badge_cls": "ok" if provs["edge_tts"]["available"] else "",
                "install_cmd": "pip install edge-tts",
            },
            {
                "id": "openai_compat",
                "name": "OpenAI 兼容 TTS API",
                "available": bool(provs["openai_compat"]["available"]),
                "hot_loaded": bool(provs["openai_compat"]["available"]),
                "status_label": f"已配置 ({provs['openai_compat']['model']})" if provs["openai_compat"]["available"] else "未配置",
                "badge_cls": "ok" if provs["openai_compat"]["available"] else "",
                "install_cmd": "",
            },
            {
                "id": "system_os",
                "name": f"系统原生语音 ({provs['system_os']['detail']})",
                "available": bool(provs["system_os"]["available"]),
                "hot_loaded": bool(provs["system_os"]["available"]),
                "status_label": "兜底可用" if provs["system_os"]["available"] else "不可用",
                "badge_cls": "ok" if provs["system_os"]["available"] else "err",
                "install_cmd": "",
            },
        ]

        # Build Translation slot items
        trans_items = []
        for c in all_cards:
            cep = self.trans.get_effective_endpoint(c)
            is_act = c["id"] == active_card["id"]
            has_key = bool(cep.get("api_key_present"))
            needs_key = bool(cep.get("api_key_env")) and not any(h in str(cep.get("base_url") or "") for h in ("127.0.0.1", "localhost", "::1"))
            if is_act:
                if hot_trans_ok:
                    st_lbl, b_cls = "热模型就绪", "ok"
                elif trans_probe.get("online"):
                    st_lbl, b_cls = "在线·未加载目标模型", "warn"
                elif needs_key and not has_key:
                    st_lbl, b_cls = f"缺变量 {cep.get('api_key_env')}", "warn"
                else:
                    st_lbl, b_cls = "服务离线", "warn"
            else:
                st_lbl = "可切换" if (not needs_key or has_key) else f"缺变量 {cep.get('api_key_env')}"
                b_cls = ""
            trans_items.append({
                "id": c["id"],
                "name": c["display_name"],
                "active": is_act,
                "available": hot_trans_ok if is_act else (not needs_key or has_key),
                "hot_loaded": hot_trans_ok if is_act else False,
                "base_url": cep.get("base_url", ""),
                "model_id": cep.get("model_id", ""),
                "api_key_env": cep.get("api_key_env") or "",
                "api_key_present": has_key,
                "status_label": st_lbl,
                "badge_cls": b_cls,
            })
        trans_items.append({
            "id": "agent_direct",
            "name": "主智能体直出（免本地模型）",
            "active": False,
            "available": True,
            "hot_loaded": True,
            "status_label": "随时可用",
            "badge_cls": "ok",
        })

        slots = [
            {
                "slot": "tts",
                "title": "🔊 语音合成插件 (TTS)",
                "active": tts_probe["configured_provider"],
                "items": tts_items,
            },
            {
                "slot": "translation",
                "title": "🌐 翻译 / 初稿模型插件",
                "active": active_card["id"],
                "loaded_models": loaded_models,
                "items": trans_items,
            },
            {
                "slot": "calibration",
                "title": "🎛️ 语速与响度校正插件",
                "active": (cfg.get("calibration_defaults") or {}).get("backend", "auto"),
                "items": [
                    {
                        "id": "ffmpeg_rubberband",
                        "name": "FFmpeg Rubberband（保共振峰）",
                        "available": bool(cal.get("rubberband_available")),
                        "status_label": "可用" if cal.get("rubberband_available") else "未检出",
                        "badge_cls": "ok" if cal.get("rubberband_available") else "",
                        "install_cmd": "" if cal.get("rubberband_available") else _ffmpeg_install_cmd(),
                    },
                    {
                        "id": "ffmpeg_atempo",
                        "name": "FFmpeg atempo（通用变速）",
                        "available": bool(cal.get("atempo_available")),
                        "status_label": "可用" if cal.get("atempo_available") else "未检出",
                        "badge_cls": "ok" if cal.get("atempo_available") else "",
                        "install_cmd": "" if cal.get("atempo_available") else _ffmpeg_install_cmd(),
                    },
                    {
                        "id": "none",
                        "name": "原速直通（免 FFmpeg）",
                        "available": True,
                        "status_label": "兜底可用",
                        "badge_cls": "ok",
                        "install_cmd": "",
                    },
                ],
            },
            {
                "slot": "dictionary",
                "title": "📖 离线英汉词典插件",
                "active": od_info.get("source_id") or "none",
                "items": [
                    {
                        "id": od_info.get("source_id") or "ecdict-core-mit",
                        "name": f"离线词典 ({od_info.get('license') or 'MIT'})",
                        "available": bool(od_info.get("available")),
                        "status_label": f"就绪 · {od_info.get('size_kb', 0)} KB" if od_info.get("available") else "未找到",
                        "badge_cls": "ok" if od_info.get("available") else "warn",
                        "install_cmd": "",
                    }
                ],
            },
            {
                "slot": "renderer",
                "title": "🖼️ PPT 预览图渲染插件",
                "active": "powerpoint_com" if renderers["powerpoint_com"]["available"] else ("libreoffice_pymupdf" if renderers["libreoffice_pymupdf"]["available"] else "none"),
                "items": [
                    {
                        "id": "powerpoint_com",
                        "name": "Microsoft PowerPoint COM",
                        "available": bool(renderers["powerpoint_com"]["available"]),
                        "status_label": renderers["powerpoint_com"]["status_label"],
                        "badge_cls": "ok" if renderers["powerpoint_com"]["available"] else "",
                        "install_cmd": renderers["powerpoint_com"]["install_cmd"],
                    },
                    {
                        "id": "libreoffice_pymupdf",
                        "name": "LibreOffice + PyMuPDF",
                        "available": bool(renderers["libreoffice_pymupdf"]["available"]),
                        "status_label": renderers["libreoffice_pymupdf"]["status_label"],
                        "badge_cls": "ok" if renderers["libreoffice_pymupdf"]["available"] else "",
                        "install_cmd": renderers["libreoffice_pymupdf"]["install_cmd"],
                    },
                ],
            },
        ]

        return {
            "ok": True,
            "slots": slots,
            "external_plugins": self.list_external_plugins(),
            "plugins_dir": str(self.store.plugins_dir),
            "ui_preferences": dict(cfg.get("ui_preferences") or {}),
        }

    def preflight(self, action: str, **kwargs: Any) -> dict[str, Any]:
        """Fast hot-model / plugin readiness check before executing a UI action."""
        act = (action or "").strip().lower()
        if act == "tts_speak":
            return self._preflight_tts(lang_code=str(kwargs.get("lang_code") or "en"))
        if act == "translate_slide":
            return self._preflight_translate(card_id=str(kwargs.get("card_id") or "") or None)
        if act == "render_preview":
            return self._preflight_renderer()
        if act == "plugin_hub":
            return self.get_plugin_hub(probe_translation=True)
        raise ValueError(f"Unknown preflight action: {action}")

    def _preflight_tts(self, lang_code: str = "en") -> dict[str, Any]:
        cfg = self.store.get_config()
        ui_prefs = dict(cfg.get("ui_preferences") or {})
        guide_enabled = ui_prefs.get("guide_on_missing_hot_model", True) is not False
        silent_os = bool(ui_prefs.get("allow_silent_os_tts_fallback", False))

        probe = self.tts.probe_backends()
        provs = probe["providers"]
        configured = str(probe["configured_provider"] or "auto")
        order = list(probe["fallback_order"] or [])
        tts_cfg = cfg.get("tts_defaults") or {}
        tts_port = int(tts_cfg.get("service_port") or 5055)

        neural_ready = [p for p in order if p in NEURAL_TTS_PROVIDERS and provs.get(p, {}).get("available")]
        any_ready = [p for p in order if provs.get(p, {}).get("available")]

        # 1. Explicit provider configured
        if configured != "auto":
            p_info = provs.get(configured) or {}
            if p_info.get("available"):
                return {
                    "ok": True,
                    "action": "tts_speak",
                    "ready": True,
                    "needs_guidance": False,
                    "selected_provider": configured,
                    "hot_loaded": bool(p_info.get("model_loaded", True)),
                    "providers": provs,
                }
            # Explicit provider is missing/offline -> build targeted guidance modal!
            reason = f"provider_unavailable:{configured}"
        else:
            # Auto mode: ready immediately if ANY neural TTS engine is online/installed
            if neural_ready:
                return {
                    "ok": True,
                    "action": "tts_speak",
                    "ready": True,
                    "needs_guidance": False,
                    "selected_provider": neural_ready[0],
                    "hot_loaded": bool(provs[neural_ready[0]].get("model_loaded", True)),
                    "providers": provs,
                }
            # No neural TTS ready; only system_os left (or nothing at all)
            if provs.get("system_os", {}).get("available"):
                if not guide_enabled or silent_os:
                    return {
                        "ok": True,
                        "action": "tts_speak",
                        "ready": True,
                        "needs_guidance": False,
                        "selected_provider": "system_os",
                        "hot_loaded": False,
                        "providers": provs,
                    }
                reason = "no_hot_neural_tts"
            else:
                reason = "no_tts_available"

        # Build concise, actionable selector options
        options: list[dict[str, Any]] = []
        q3 = provs["qwen3_local"]
        ed = provs["edge_tts"]
        ko = provs["kokoro_cpu"]
        oa = provs["openai_compat"]
        so = provs["system_os"]

        # Put ready neural options first (if user picked an offline explicit engine while another neural engine IS ready)
        if q3["available"]:
            options.append({
                "id": "qwen3_local",
                "title": "Qwen3-TTS（本地 GPU 高音质）",
                "badge": "热模型就绪" if q3["model_loaded"] else "服务在线",
                "badge_cls": "ok",
                "detail": q3.get("service_url", ""),
                "action_type": "switch_and_retry",
                "action_label": "⚡ 切换并朗读",
                "provider_id": "qwen3_local",
            })
        if ed["available"]:
            options.append({
                "id": "edge_tts",
                "title": "Edge-TTS（免费云端神经语音）",
                "badge": "已就绪",
                "badge_cls": "ok",
                "detail": "免显卡 · 高清中英神经音色",
                "action_type": "switch_and_retry",
                "action_label": "⚡ 切换并朗读",
                "provider_id": "edge_tts",
            })
        if ko["available"]:
            options.append({
                "id": "kokoro_cpu",
                "title": "Kokoro 82M（本地 CPU 离线）",
                "badge": "已就绪",
                "badge_cls": "ok",
                "detail": f"音色: {ko.get('voice', 'am_michael')}",
                "action_type": "switch_and_retry",
                "action_label": "⚡ 切换并朗读",
                "provider_id": "kokoro_cpu",
            })
        if oa["available"]:
            options.append({
                "id": "openai_compat",
                "title": "OpenAI 兼容 TTS API",
                "badge": "已就绪",
                "badge_cls": "ok",
                "detail": f"{oa.get('model', 'tts-1')} · {oa.get('base_url', '')}",
                "action_type": "switch_and_retry",
                "action_label": "⚡ 切换并朗读",
                "provider_id": "openai_compat",
            })

        # Immediate zero-install OS fallback option
        if so["available"]:
            options.append({
                "id": "system_os",
                "title": f"系统原生语音（{so['detail']}）",
                "badge": "立即可用",
                "badge_cls": "ok",
                "detail": "免安装离线兜底 · 适合立刻试听",
                "action_type": "use_once_or_switch",
                "action_label": "🔊 先用系统语音朗读",
                "provider_id": "system_os",
            })

        # Actionable setup/launch cards for unready neural plugins
        if not q3["available"]:
            q3_opt: dict[str, Any] = {
                "id": "qwen3_local",
                "title": "Qwen3-TTS（本地 GPU 高音质）",
                "badge": "未启动",
                "badge_cls": "warn",
                "detail": f"端口 {q3.get('service_url', f'http://127.0.0.1:{tts_port}')} 未响应",
                "command": f"prepare-for-speech-tts --port {tts_port}",
                "provider_id": "qwen3_local",
            }
            if q3["can_auto_spawn"] and tts_cfg.get("qwen3_model_path"):
                q3_opt["action_type"] = "spawn_and_retry"
                q3_opt["action_label"] = "🚀 拉起并朗读"
            else:
                q3_opt["action_type"] = "open_diy"
                q3_opt["action_label"] = "⚙️ 配置"
            options.append(q3_opt)

        if not ed["available"]:
            options.append({
                "id": "edge_tts",
                "title": "Edge-TTS（推荐无显卡下位替代）",
                "badge": "未安装",
                "badge_cls": "",
                "detail": "安装后免 GPU 即享清晰神经语音",
                "command": "pip install edge-tts",
                "action_type": "install_guide",
                "action_label": "📋 复制安装命令",
                "provider_id": "edge_tts",
            })

        if not ko["available"]:
            options.append({
                "id": "kokoro_cpu",
                "title": "Kokoro 82M（本地纯 CPU 离线）",
                "badge": "缺模型路径" if ko["package_installed"] else "未安装",
                "badge_cls": "",
                "detail": "纯离线 CPU 合成 · 需配置 ONNX 与 Voices 路径",
                "command": "" if ko["package_installed"] else "pip install kokoro-onnx soundfile numpy",
                "action_type": "open_diy" if ko["package_installed"] else "install_guide",
                "action_label": "⚙️ 填模型路径" if ko["package_installed"] else "📋 复制安装命令",
                "provider_id": "kokoro_cpu",
            })

        if not oa["available"]:
            options.append({
                "id": "openai_compat",
                "title": "OpenAI 兼容云端 / 自建 TTS",
                "badge": "未配置",
                "badge_cls": "",
                "detail": "填写 Base URL 与 Key 环境变量名即可",
                "action_type": "open_diy",
                "action_label": "⚙️ 配置接口",
                "provider_id": "openai_compat",
            })

        title_map = {
            "no_hot_neural_tts": "🔊 未检测到热语音模型",
            "no_tts_available": "🔊 暂无可用语音引擎",
            "provider_unavailable:qwen3_local": "🔊 Qwen3-TTS 本地热模型未启动",
            "provider_unavailable:edge_tts": "🔊 Edge-TTS 插件未安装",
            "provider_unavailable:kokoro_cpu": "🔊 Kokoro CPU 引擎未就绪",
            "provider_unavailable:openai_compat": "🔊 OpenAI 兼容 TTS 未配置",
            "provider_unavailable:system_os": "🔊 系统语音不可用",
        }
        summary_map = {
            "no_hot_neural_tts": "本地 GPU 与轻量神经语音均未就绪，可先用系统语音试听，或选择下方插件。",
            "no_tts_available": "当前无可用语音插件，请安装 Edge-TTS / Kokoro 或配置 OpenAI TTS。",
            "provider_unavailable:qwen3_local": f"已选 Qwen3-TTS，但 {q3.get('service_url')} 离线；可拉起服务或一键切到替代引擎。",
            "provider_unavailable:edge_tts": "尚未安装 edge-tts，可复制安装命令或先切到其他可用语音。",
            "provider_unavailable:kokoro_cpu": "缺少 kokoro-onnx 或 ONNX/Voices 模型文件，可前往配置或切换其他引擎。",
            "provider_unavailable:openai_compat": "尚未填写 TTS Base URL 或 API Key 环境变量，可先切换其他引擎。",
        }

        return {
            "ok": True,
            "action": "tts_speak",
            "ready": False,
            "needs_guidance": True,
            "reason": reason,
            "guidance": {
                "kind": "tts",
                "title": title_map.get(reason, "🔊 请选择语音引擎"),
                "summary": summary_map.get(reason, "当前语音引擎未就绪，请选择替代方案或完成配置。"),
                "show_remember_os_fallback": reason == "no_hot_neural_tts" and bool(so["available"]),
                "options": options,
            },
            "providers": provs,
        }

    def _preflight_translate(self, card_id: str | None = None) -> dict[str, Any]:
        card = self.trans.get_card(card_id)
        ep = self.trans.get_effective_endpoint(card)
        base_url = str(ep.get("base_url") or "")
        configured_model = str(ep.get("model_id") or "")
        api_key_env = str(ep.get("api_key_env") or "")
        is_local = any(h in base_url for h in ("127.0.0.1", "localhost", "::1"))

        # Check missing API key for remote endpoints first (instant, zero network wait)
        if api_key_env and not ep.get("api_key_present") and not is_local:
            reason = "missing_api_key"
            probe = {"online": False, "loaded_models": [], "detail": f"Missing env var {api_key_env}"}
        else:
            probe = self.trans.probe_provider(card["id"])
            loaded_models = list(probe.get("loaded_models") or [])
            if probe.get("online"):
                if not loaded_models and is_local:
                    reason = "no_hot_model_loaded"
                elif loaded_models and configured_model and not _model_matches(configured_model, loaded_models):
                    reason = "hot_model_mismatch"
                else:
                    return {
                        "ok": True,
                        "action": "translate_slide",
                        "ready": True,
                        "needs_guidance": False,
                        "card_id": card["id"],
                        "model_id": configured_model,
                        "loaded_models": loaded_models,
                    }
            else:
                reason = "provider_offline"

        loaded_models = list(probe.get("loaded_models") or [])
        options: list[dict[str, Any]] = []

        # 1. If server IS online with other hot-loaded models, offer 1-click binding!
        for lm in loaded_models[:5]:
            options.append({
                "id": f"hot:{lm}",
                "title": f"已加载热模型：{lm}",
                "badge": "热模型就绪",
                "badge_cls": "ok",
                "detail": f"直接绑定 {base_url} 当前热模型并生成",
                "action_type": "bind_model_and_retry",
                "action_label": "⚡ 立即使用",
                "card_id": card["id"],
                "model_id": lm,
            })

        # 2. Always offer zero-config fallback to main agent
        options.append({
            "id": "agent_direct",
            "title": "主智能体直接生成 / 深度润色",
            "badge": "免配置可用",
            "badge_cls": "ok",
            "detail": "结合前后页图/文上下文直出，无需本地翻译模型",
            "action_type": "fallback_to_agent",
            "action_label": "✨ 改用主智能体",
        })

        # 3. Other registered model cards
        for other in self.trans.list_cards():
            if other["id"] == card["id"]:
                continue
            oep = self.trans.get_effective_endpoint(other)
            o_local = any(h in str(oep.get("base_url") or "") for h in ("127.0.0.1", "localhost", "::1"))
            o_ready = bool(o_local or not oep.get("api_key_env") or oep.get("api_key_present"))
            options.append({
                "id": f"card:{other['id']}",
                "title": f"切换模型卡：{other['display_name']}",
                "badge": "可切换" if o_ready else f"缺 {oep.get('api_key_env')}",
                "badge_cls": "ok" if o_ready else "",
                "detail": f"{oep.get('base_url', '')} · {oep.get('model_id', '')}",
                "action_type": "switch_card_and_retry" if o_ready else "open_settings",
                "action_label": "⚡ 切换并生成" if o_ready else "⚙️ 去配置",
                "card_id": other["id"],
            })

        # 4. Concrete repair hint for the current card
        if reason == "missing_api_key":
            env_cmd = (
                f'$env:{api_key_env}="your-api-key"' if os.name == "nt" else f'export {api_key_env}="your-api-key"'
            )
            options.append({
                "id": "fix_env",
                "title": f"设置密钥环境变量 {api_key_env}",
                "badge": "需配置",
                "badge_cls": "warn",
                "detail": "密钥仅从环境变量读取，严禁明文写入配置",
                "command": env_cmd,
                "action_type": "install_guide",
                "action_label": "📋 复制命令",
            })
        elif is_local:
            options.append({
                "id": "fix_local_llm",
                "title": f"启动本地推理服务并加载 {configured_model or card['id']}",
                "badge": "本地热模型",
                "badge_cls": "warn",
                "detail": f"在 LM Studio / Ollama 加载 {configured_model or card['id']} 并开启 {base_url}",
                "action_type": "open_settings",
                "action_label": "⚙️ 修改端口/模型",
            })

        title_map = {
            "missing_api_key": f"🔑 缺少环境变量 {api_key_env}",
            "provider_offline": "🌐 本地/远程翻译服务未启动",
            "no_hot_model_loaded": "🌐 推理服务在线，但未加载热模型",
            "hot_model_mismatch": f"🌐 未加载目标热模型 {configured_model}",
        }
        summary_map = {
            "missing_api_key": f"模型卡「{card['display_name']}」需要环境变量 {api_key_env}，可设置后重试或改由主智能体生成。",
            "provider_offline": f"无法连接 {base_url}（{card['display_name']}），可先改用主智能体或切换其他模型卡。",
            "no_hot_model_loaded": f"{base_url} 已连通但当前无已加载模型；请在推理服务加载热模型，或改用主智能体。",
            "hot_model_mismatch": f"目标模型 {configured_model} 未在 {base_url} 加载，可直接选用已热加载模型或改用主智能体。",
        }

        return {
            "ok": True,
            "action": "translate_slide",
            "ready": False,
            "needs_guidance": True,
            "reason": reason,
            "guidance": {
                "kind": "translation",
                "title": title_map.get(reason, "🌐 翻译模型未就绪"),
                "summary": summary_map.get(reason, "当前翻译模型不可用，请选择下方方案。"),
                "options": options,
            },
            "probe": probe,
        }

    def _preflight_renderer(self) -> dict[str, Any]:
        rend = self.probe_renderers()
        if rend["any_available"]:
            return {"ok": True, "action": "render_preview", "ready": True, "needs_guidance": False, "renderers": rend}
        cmd = _libreoffice_install_cmd()
        options = [
            {
                "id": "libreoffice",
                "title": "安装 LibreOffice（跨平台免费渲染 16:9 预览图）",
                "badge": "推荐",
                "badge_cls": "ok",
                "detail": "安装后重新导入 PPTX 即可生成全部页面预览图",
                "command": cmd,
                "action_type": "install_guide",
                "action_label": "📋 复制安装命令",
            },
        ]
        if os.name == "nt":
            options.append({
                "id": "pywin32",
                "title": "启用本机 PowerPoint COM 渲染",
                "badge": "Windows",
                "badge_cls": "",
                "detail": "若本机已装 Microsoft PowerPoint，安装 pywin32 即可直接调用",
                "command": "pip install pywin32",
                "action_type": "install_guide",
                "action_label": "📋 复制安装命令",
            })
        return {
            "ok": True,
            "action": "render_preview",
            "ready": False,
            "needs_guidance": True,
            "reason": "no_slide_renderer",
            "guidance": {
                "kind": "renderer",
                "title": "🖼️ 未检测到 PPT 预览图渲染组件",
                "summary": "文本硬解析与讲稿/跟读功能均不受影响；安装以下任一组件即可渲染 16:9 幻灯片预览图。",
                "options": options,
            },
            "renderers": rend,
        }
