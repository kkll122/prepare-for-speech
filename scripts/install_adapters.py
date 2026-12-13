# -*- coding: utf-8 -*-
"""Generate, migrate, and install Prepare for Speech (`prepare-for-speech`) across Antigravity, ZCode, Codex, and DSH NEXT.

Repo-clean & Wheel-safe guarantees:
- Works BOTH from a source repository checkout (`python scripts/install_adapters.py`) AND from a non-editable
  wheel/pipx/uv installation (`prepare-for-speech-install`).
- Templates built under `adapters/` in a source checkout stay 100% portable (ZERO hardcoded local user paths).
- Machine-specific absolute paths are written ONLY into user-local host directories
  (`~/.gemini/config/plugins/...`, `~/.codex/config.toml`, `~/.dsh/...`, `<user-data-dir>/zcode-marketplace/`,
  and `<user-data-dir>/runtime_paths.json`).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import __version__
from core.state_store import ASSET_ROOT, atomic_write_json, now_iso, resolve_data_dir

PYTHON_EXE = sys.executable
MCP_SERVER_PY = ROOT / "server" / "mcp_server.py"
IS_SOURCE_CHECKOUT = (ROOT / "pyproject.toml").is_file() and (ROOT / "adapters").is_dir()

CANON_SKILL_DIR = ASSET_ROOT / "skills" / "prepare-for-speech"
CANON_RULES = ASSET_ROOT / "rules" / "AGENTS.md"
CANON_LOGO = ASSET_ROOT / "assets" / "logo.svg"
CANON_README = (ROOT / "README.md") if (ROOT / "README.md").is_file() else (ASSET_ROOT / "README.md")
DSH_SRC_BUNDLE = ASSET_ROOT / "adapters" / "dsh" / "dsh-prepare-for-speech"

VERSION = __version__

HOME = Path.home()
ANTIGRAVITY_PLUGIN_DIR = HOME / ".gemini" / "config" / "plugins" / "prepare-for-speech"
OLD_ANTIGRAVITY_PLUGIN_DIR = HOME / ".gemini" / "config" / "plugins" / "ppt-speech-studio"

AGENTS_SHARED_SKILL_DIR = HOME / ".agents" / "skills" / "prepare-for-speech"
OLD_AGENTS_SHARED_SKILL_DIR = HOME / ".agents" / "skills" / "ppt-speech-studio"

CODEX_CONFIG_TOML = HOME / ".codex" / "config.toml"
DSH_PROFILE_DIR = HOME / ".dsh" / "profiles" / "desktop"


def _staging_root(data_dir: Path | None = None) -> Path:
    if IS_SOURCE_CHECKOUT:
        return ROOT / "adapters"
    return resolve_data_dir(data_dir) / "adapters"


def _adapter_paths(data_dir: Path | None = None) -> dict[str, Path]:
    base = _staging_root(data_dir)
    zcode_root = base / "zcode" / "plugins"
    codex_root = base / "codex"
    return {
        "base": base,
        "antigravity": base / "antigravity",
        "zcode_root": zcode_root,
        "zcode_plugin": zcode_root / "prepare-for-speech",
        "codex_root": codex_root,
        "codex_plugin": codex_root / "plugins" / "prepare-for-speech",
        "dsh_plugin": base / "dsh" / "dsh-prepare-for-speech",
    }


def _write_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _copy_readme_or_fallback(dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if CANON_README.is_file():
        shutil.copy2(CANON_README, dst)
    else:
        dst.write_text(
            f"# Prepare for Speech (`prepare-for-speech` v{VERSION})\n\n"
            "Cross-host MCP App & side-pane workbench for deterministic PPTX hard-parsing, "
            "bilingual speech drafting/polishing, offline dictionary + pluggable lexicons, "
            "printable PDF handouts, and multi-backend TTS shadowing.\n",
            encoding="utf-8",
        )


def _sync_dir(src: Path, dst: Path) -> None:
    if src.resolve() == dst.resolve():
        return
    if dst.exists():
        try:
            shutil.rmtree(dst)
        except PermissionError:
            shutil.copytree(src, dst, dirs_exist_ok=True)
            return
    shutil.copytree(src, dst)


def _backup_file(path: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    bak = path.with_name(f"{path.name}.bak-prepare-for-speech-{stamp}")
    shutil.copy2(path, bak)
    return bak


def _launch_mcp_script_text() -> str:
    """Return a Python 3.7+ compatible portable MCP launcher (safe even under macOS /usr/bin/python3 3.9)."""
    return (
        "#!/usr/bin/env python3\n"
        "# -*- coding: utf-8 -*-\n"
        '"""Portable ZCode MCP launcher: works in-repo, from an isolated plugin cache copy, or via pip/wheel install.\n'
        "Intentionally written with Python 3.7+ compatible syntax so even macOS system /usr/bin/python3 (3.9)\n"
        'can cleanly hand off to the user\'s Python 3.10+ environment recorded in runtime_paths.json."""\n'
        "import importlib.util\n"
        "import json\n"
        "import os\n"
        "import runpy\n"
        "import shutil\n"
        "import subprocess\n"
        "import sys\n"
        "from pathlib import Path\n\n"
        "def _user_runtime_paths():\n"
        '    if os.environ.get("PREPARE_FOR_SPEECH_DATA_DIR"):\n'
        '        base = Path(os.environ["PREPARE_FOR_SPEECH_DATA_DIR"])\n'
        '    elif os.name == "nt":\n'
        '        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "prepare-for-speech"\n'
        '    elif sys.platform == "darwin":\n'
        '        base = Path.home() / "Library" / "Application Support" / "prepare-for-speech"\n'
        "    else:\n"
        '        base = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share")) / "prepare-for-speech"\n'
        '    rp = base / "runtime_paths.json"\n'
        "    if rp.is_file():\n"
        "        try:\n"
        '            return json.loads(rp.read_text(encoding="utf-8"))\n'
        "        except Exception:\n"
        "            pass\n"
        "    return {}\n\n"
        "def _resolve_server():\n"
        '    env_root = os.environ.get("PREPARE_FOR_SPEECH_ROOT", "").strip()\n'
        "    if env_root:\n"
        "        r = Path(env_root)\n"
        '        if (r / "server" / "mcp_server.py").is_file():\n'
        '            return r, r / "server" / "mcp_server.py", ""\n'
        "    for parent in Path(__file__).resolve().parents:\n"
        '        cand = parent / "server" / "mcp_server.py"\n'
        "        if cand.is_file():\n"
        '            return parent, cand, ""\n'
        "    rt = _user_runtime_paths()\n"
        '    rt_py = str(rt.get("python_exe") or "")\n'
        '    if rt.get("mcp_server") and Path(rt["mcp_server"]).is_file():\n'
        '        srv = Path(rt["mcp_server"])\n'
        '        return Path(rt.get("repo_root") or srv.parent.parent), srv, rt_py\n'
        "    return None, None, rt_py\n\n"
        "def _main():\n"
        "    root, srv_path, rt_py = _resolve_server()\n"
        "    need_handoff = sys.version_info < (3, 10) or importlib.util.find_spec(\"mcp\") is None\n"
        "    if need_handoff:\n"
        "        if rt_py and Path(rt_py).is_file() and Path(rt_py).resolve() != Path(sys.executable).resolve():\n"
        "            if srv_path:\n"
        "                raise SystemExit(subprocess.call([rt_py, str(srv_path)] + sys.argv[1:]))\n"
        '            raise SystemExit(subprocess.call([rt_py, "-m", "server.mcp_server"] + sys.argv[1:]))\n'
        '        cli_bin = shutil.which("prepare-for-speech-mcp")\n'
        "        if cli_bin:\n"
        "            raise SystemExit(subprocess.call([cli_bin] + sys.argv[1:]))\n"
        "    if srv_path and root:\n"
        "        if str(root) not in sys.path:\n"
        "            sys.path.insert(0, str(root))\n"
        '        runpy.run_path(str(srv_path), run_name="__main__")\n'
        "    else:\n"
        "        from server.mcp_server import main as _mcp_main\n"
        "        _mcp_main()\n\n"
        'if __name__ == "__main__":\n'
        "    _main()\n"
    )


def write_local_runtime_paths(data_dir: Path | None = None) -> Path:
    """Persist machine-local runtime & python paths into user data dir (never committed to repo)."""
    d = resolve_data_dir(data_dir)
    rp = d / "runtime_paths.json"
    atomic_write_json(
        rp,
        {
            "version": VERSION,
            "repo_root": str(ROOT),
            "asset_root": str(ASSET_ROOT),
            "python_exe": PYTHON_EXE,
            "mcp_server": str(MCP_SERVER_PY),
            "tts_server": str(ROOT / "server" / "tts_server.py"),
            "web_server": str(ROOT / "server" / "local_web_server.py"),
            "updated_at": now_iso(),
        },
    )
    return rp


def build_all_adapter_sources(data_dir: Path | None = None) -> dict:
    """Materialize all 4 portable host adapter bundles cleanly with ZERO hardcoded user paths."""
    paths = _adapter_paths(data_dir)
    ad_agy = paths["antigravity"]
    ad_zcode_root = paths["zcode_root"]
    ad_zcode_plugin = paths["zcode_plugin"]
    ad_codex_root = paths["codex_root"]
    ad_codex_plugin = paths["codex_plugin"]
    ad_dsh_plugin = paths["dsh_plugin"]

    # 1. Antigravity portable adapter template
    if ad_agy.exists():
        shutil.rmtree(ad_agy)
    (ad_agy / "assets").mkdir(parents=True)
    (ad_agy / "rules").mkdir(parents=True)
    shutil.copy2(CANON_LOGO, ad_agy / "assets" / "logo.svg")
    shutil.copy2(CANON_RULES, ad_agy / "rules" / "AGENTS.md")
    _copy_readme_or_fallback(ad_agy / "README.md")
    _sync_dir(CANON_SKILL_DIR, ad_agy / "skills" / "prepare-for-speech")
    _write_json(
        ad_agy / "plugin.json",
        {
            "name": "prepare-for-speech",
            "displayName": "Prepare for Speech",
            "version": VERSION,
            "author": {"name": "Prepare for Speech Contributors"},
            "description": "Hard-parse PPTX decks into bilingual speech slots, draft & context-polish scripts via updatable trans model cards, separate pluggable lexicons, export printable handouts, and rehearse with multi-backend TTS + audio calibration in the right side pane.",
            "logo": "assets/logo.svg",
            "suggestedPrompts": [
                "Open Prepare for Speech in the right pane and import my .pptx presentation",
                "Deep-polish slide 6 using adjacent slide images and ±5 slides of text context",
                "Extract separated academic and domain vocabulary and run 125 WPM shadowing rehearsal",
            ],
        },
    )
    _write_json(
        ad_agy / "mcp_config.json",
        {
            "mcpServers": {
                "studio": {
                    "command": "prepare-for-speech-mcp",
                    "args": [],
                }
            }
        },
    )

    # 2. ZCode portable adapter (uses cross-OS console entrypoint `prepare-for-speech-mcp` + ships Python 3.7+ launch_mcp.py)
    if ad_zcode_root.exists():
        shutil.rmtree(ad_zcode_root)
    (ad_zcode_plugin / ".zcode-plugin").mkdir(parents=True)
    (ad_zcode_plugin / "scripts").mkdir(parents=True)
    _sync_dir(CANON_SKILL_DIR, ad_zcode_plugin / "skills" / "prepare-for-speech")
    _copy_readme_or_fallback(ad_zcode_plugin / "README.md")
    launcher_path = ad_zcode_plugin / "scripts" / "launch_mcp.py"
    launcher_path.write_text(_launch_mcp_script_text(), encoding="utf-8", newline="\n")
    try:
        launcher_path.chmod(launcher_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    except OSError:
        pass
    _write_json(
        ad_zcode_plugin / ".zcode-plugin" / "plugin.json",
        {
            "name": "prepare-for-speech",
            "version": VERSION,
            "description": "Prepare for Speech: hard-parse PPTX decks, draft/polish bilingual speeches via updatable trans model cards, separate pluggable lexicons, and rehearse with multi-backend TTS in ZCode's side panel.",
            "description_i18n": {
                "en": "Prepare for Speech: deterministic PPTX hard-parsing, bilingual auto-routing, updatable trans model cards, ±1 image + ±5 text polish, separated lexicons, multi-backend TTS fallbacks, and Advanced DIY Mode.",
                "zh-CN": "Prepare for Speech（演讲准备工作台）：程序硬解析 PPTX、双语自动归槽、可更新翻译模型卡、±1图/±5文智能体深度润色、分离式可插拔词库、多后端 TTS 自动降级与高级 DIY 配置。",
            },
            "author": {"name": "Prepare for Speech Contributors"},
            "license": "MIT",
            "skills": "./skills",
            "mcpServers": {
                "studio": {
                    "type": "stdio",
                    "command": "prepare-for-speech-mcp",
                    "args": [],
                    "timeoutMs": 120000,
                }
            },
            "ui": {
                "surfaces": [
                    {
                        "id": "prepare-for-speech",
                        "title": {
                            "zh-CN": "Prepare for Speech",
                            "en-US": "Prepare for Speech",
                        },
                        "icon": "presentation",
                        "server": "studio",
                        "resourceUri": "ui://prepare-for-speech/app.html",
                        "availability": "session",
                    }
                ]
            },
        },
    )
    _write_json(
        ad_zcode_root / "marketplace.json",
        {
            "name": "dev-prepare-for-speech",
            "plugins": [
                {
                    "name": "prepare-for-speech",
                    "source": "./prepare-for-speech",
                    "version": VERSION,
                    "description": "Prepare for Speech: hard-parse PPTX decks, draft/polish bilingual speeches via updatable trans model cards, separate pluggable lexicons, and rehearse with multi-backend TTS in ZCode's side panel.",
                    "displayName": "Prepare for Speech",
                    "displayName_i18n": {"zh-CN": "Prepare for Speech（演讲准备）"},
                    "description_i18n": {
                        "zh-CN": "PPT 硬解析、双语自动归槽、可更新翻译模型卡、±1图/±5文深度润色、分离式词库、多后端 TTS 跟读与高级 DIY 配置侧栏工作台。"
                    },
                    "category": "productivity",
                }
            ],
        },
    )

    # 3. Codex portable adapter
    if ad_codex_root.exists():
        shutil.rmtree(ad_codex_root)
    (ad_codex_plugin / ".codex-plugin").mkdir(parents=True)
    (ad_codex_plugin / "assets").mkdir(parents=True)
    shutil.copy2(CANON_LOGO, ad_codex_plugin / "assets" / "logo.svg")
    _copy_readme_or_fallback(ad_codex_plugin / "README.md")
    _sync_dir(CANON_SKILL_DIR, ad_codex_plugin / "skills" / "prepare-for-speech")
    _write_json(
        ad_codex_plugin / ".mcp.json",
        {
            "mcpServers": {
                "prepare_for_speech": {
                    "command": "prepare-for-speech-mcp",
                    "args": [],
                    "startup_timeout_sec": 30,
                    "tool_timeout_sec": 180,
                }
            }
        },
    )
    _write_json(
        ad_codex_plugin / ".codex-plugin" / "plugin.json",
        {
            "name": "prepare-for-speech",
            "version": VERSION,
            "description": "Prepare for Speech: hard-parse PPTX decks, draft/polish bilingual speeches via updatable trans model cards, separate pluggable lexicons, and shadow with multi-backend TTS in an interactive MCP App side panel.",
            "author": {"name": "Prepare for Speech Contributors"},
            "license": "MIT",
            "keywords": ["pptx", "presentation", "speech", "translation", "tts", "vocabulary", "mcp-app"],
            "skills": "./skills/",
            "mcpServers": "./.mcp.json",
            "interface": {
                "displayName": "Prepare for Speech",
                "shortDescription": "PPTX speech & multi-backend TTS rehearsal studio",
                "longDescription": "Deterministic PPTX hard parser, bilingual auto-routing, updatable trans model cards, context-aware ±1 image + ±5 text polishing, pluggable exam/domain lexicons, multi-backend TTS fallbacks, and Advanced DIY Mode.",
                "developerName": "Prepare for Speech Contributors",
                "category": "Productivity",
                "capabilities": ["Interactive", "Read", "Write"],
                "logo": "./assets/logo.svg",
                "defaultPrompt": [
                    "Open Prepare for Speech and import my .pptx presentation",
                    "Deep-polish slide 6 using adjacent slide images and ±5 slides of context",
                    "Extract separated advanced vocabulary and launch 125 WPM TTS shadowing",
                ],
            },
        },
    )
    _write_json(
        ad_codex_root / ".agents" / "plugins" / "marketplace.json",
        {
            "name": "local-prepare-for-speech",
            "plugins": [
                {
                    "name": "prepare-for-speech",
                    "source": {"source": "local", "path": "./plugins/prepare-for-speech"},
                    "policy": {"installation": "AVAILABLE", "authentication": "ON_USE"},
                    "category": "Productivity",
                }
            ],
        },
    )

    # 4. Sync canonical skill into DSH adapter bundle (copies base bundle when staging outside repo)
    if DSH_SRC_BUNDLE.exists() and DSH_SRC_BUNDLE.resolve() != ad_dsh_plugin.resolve():
        _sync_dir(DSH_SRC_BUNDLE, ad_dsh_plugin)
    dsh_skills_root = ad_dsh_plugin / "skills"
    if dsh_skills_root.exists():
        shutil.rmtree(dsh_skills_root)
    _sync_dir(CANON_SKILL_DIR, dsh_skills_root / "prepare-for-speech")

    return {
        "version": VERSION,
        "source_checkout": IS_SOURCE_CHECKOUT,
        "antigravity_src": str(ad_agy),
        "zcode_market_root": str(ad_zcode_root),
        "codex_market_root": str(ad_codex_root),
        "dsh_bundle_src": str(ad_dsh_plugin),
    }


def _mcp_local_command_and_args() -> tuple[str, list[str]]:
    if MCP_SERVER_PY.is_file():
        return PYTHON_EXE, [str(MCP_SERVER_PY)]
    return PYTHON_EXE, ["-m", "server.mcp_server"]


def install_antigravity(data_dir: Path | None = None) -> dict:
    ad_agy = _adapter_paths(data_dir)["antigravity"]
    removed_old = False
    if OLD_ANTIGRAVITY_PLUGIN_DIR.exists():
        shutil.rmtree(OLD_ANTIGRAVITY_PLUGIN_DIR)
        removed_old = True
    _sync_dir(ad_agy, ANTIGRAVITY_PLUGIN_DIR)
    cmd, cmd_args = _mcp_local_command_and_args()
    _write_json(
        ANTIGRAVITY_PLUGIN_DIR / "mcp_config.json",
        {
            "mcpServers": {
                "studio": {
                    "command": cmd,
                    "args": cmd_args,
                }
            }
        },
    )
    return {
        "host": "antigravity",
        "status": "installed",
        "installed_dir": str(ANTIGRAVITY_PLUGIN_DIR),
        "removed_old_ppt_speech_studio": removed_old,
    }


def install_codex(data_dir: Path | None = None) -> dict:
    ad_codex_root = _adapter_paths(data_dir)["codex_root"]
    removed_old_skill = False
    if OLD_AGENTS_SHARED_SKILL_DIR.exists():
        shutil.rmtree(OLD_AGENTS_SHARED_SKILL_DIR)
        removed_old_skill = True
    _sync_dir(CANON_SKILL_DIR, AGENTS_SHARED_SKILL_DIR)

    bak = None
    if CODEX_CONFIG_TOML.exists():
        bak = _backup_file(CODEX_CONFIG_TOML)
        txt = CODEX_CONFIG_TOML.read_text(encoding="utf-8")
    else:
        CODEX_CONFIG_TOML.parent.mkdir(parents=True, exist_ok=True)
        txt = ""

    old_start = "# >>> ppt-speech-studio managed block >>>"
    old_end = "# <<< ppt-speech-studio managed block <<<"
    if old_start in txt and old_end in txt:
        txt = re.sub(r"\n?" + re.escape(old_start) + r"[\s\S]*?" + re.escape(old_end) + r"\n?", "\n", txt)

    marker_start = "# >>> prepare-for-speech managed block >>>"
    marker_end = "# <<< prepare-for-speech managed block <<<"
    cmd, cmd_args = _mcp_local_command_and_args()
    py_toml = cmd.replace("'", "''")
    args_toml = ", ".join("'" + a.replace("'", "''") + "'" for a in cmd_args)
    mkt_toml = str(ad_codex_root).replace("'", "''")

    block = (
        f"\n{marker_start}\n"
        f"[marketplaces.local-prepare-for-speech]\n"
        f'source_type = "local"\n'
        f"source = '{mkt_toml}'\n\n"
        f'[plugins."prepare-for-speech@local-prepare-for-speech"]\n'
        f"enabled = true\n\n"
        f"[mcp_servers.prepare_for_speech]\n"
        f"command = '{py_toml}'\n"
        f"args = [{args_toml}]\n"
        f"startup_timeout_sec = 30\n"
        f"tool_timeout_sec = 180\n"
        f"{marker_end}\n"
    )
    if marker_start in txt and marker_end in txt:
        txt = re.sub(
            re.escape(marker_start) + r"[\s\S]*?" + re.escape(marker_end) + r"\n?",
            lambda _: block.lstrip("\n"),
            txt,
        )
    else:
        txt = txt.rstrip() + "\n" + block

    CODEX_CONFIG_TOML.write_text(txt, encoding="utf-8")

    # Python 3.10 does not include stdlib tomllib (added in 3.11)
    toml_valid: bool | str = "skipped_py310_no_tomli"
    toml_mod = None
    try:
        import tomllib as toml_mod  # type: ignore
    except ImportError:
        try:
            import tomli as toml_mod  # type: ignore
        except ImportError:
            toml_mod = None
    if toml_mod is not None:
        toml_mod.loads(CODEX_CONFIG_TOML.read_text(encoding="utf-8"))
        toml_valid = True

    return {
        "host": "codex",
        "status": "installed",
        "shared_skill_dir": str(AGENTS_SHARED_SKILL_DIR),
        "removed_old_skill": removed_old_skill,
        "config_toml": str(CODEX_CONFIG_TOML),
        "backup": str(bak) if bak else None,
        "toml_valid": toml_valid,
    }


def install_zcode(data_dir: Path | None = None) -> dict:
    """Stage a local venv-bound ZCode marketplace copy in user data dir (keeps repo 100% portable)."""
    ad_zcode_root = _adapter_paths(data_dir)["zcode_root"]
    dst_market = resolve_data_dir(data_dir) / "zcode-marketplace"
    _sync_dir(ad_zcode_root, dst_market)
    plugin_json = dst_market / "prepare-for-speech" / ".zcode-plugin" / "plugin.json"
    meta = json.loads(plugin_json.read_text(encoding="utf-8"))
    meta["mcpServers"]["studio"]["command"] = PYTHON_EXE
    meta["mcpServers"]["studio"]["args"] = ["${CLAUDE_PLUGIN_ROOT}/scripts/launch_mcp.py"]
    _write_json(plugin_json, meta)
    return {
        "host": "zcode",
        "status": "staged_local_marketplace",
        "market_root_to_paste": str(dst_market),
        "catalog_file": str(dst_market / "marketplace.json"),
        "portable_repo_market_root": str(ad_zcode_root),
        "plugin_id": "prepare-for-speech@dev-prepare-for-speech",
        "version": VERSION,
    }


def install_dsh(data_dir: Path | None = None, strict: bool = True) -> dict:
    if not DSH_PROFILE_DIR.exists():
        if not strict:
            return {
                "host": "dsh",
                "status": "skipped_host_not_detected",
                "expected_dir": str(DSH_PROFILE_DIR),
            }
        raise FileNotFoundError(f"DSH profile directory not found: {DSH_PROFILE_DIR}")

    ad_dsh_plugin = _adapter_paths(data_dir)["dsh_plugin"]
    pkg_path = DSH_PROFILE_DIR / "package.json"
    old_nm = DSH_PROFILE_DIR / "node_modules" / "dsh-ppt-speech-studio"
    nm_dst = DSH_PROFILE_DIR / "node_modules" / "dsh-prepare-for-speech"

    bak_pkg = _backup_file(pkg_path) if pkg_path.exists() else None

    removed_old = False
    if old_nm.exists():
        shutil.rmtree(old_nm)
        removed_old = True

    _sync_dir(ad_dsh_plugin, nm_dst)
    dsh_patch = nm_dst / "cordis.patch.yml"
    cmd, cmd_args = _mcp_local_command_and_args()
    py_q = cmd.replace("'", "''")
    args_yml = ", ".join("'" + a.replace("'", "''") + "'" for a in cmd_args)
    dsh_patch.write_text(
        "- insert:\n"
        "    - id: dsh-prepare-for-speech\n"
        "      name: dsh-prepare-for-speech\n"
        "    - id: mcp-prepare-for-speech\n"
        '      name: "@deepseek-ai/dsh-mcp-client"\n'
        "      config:\n"
        "        serverName: prepare-for-speech\n"
        "        transport: stdio\n"
        f"        command: '{py_q}'\n"
        f"        args: [ {args_yml} ]\n"
        "        toolCallTimeoutMs: 180000\n"
        "        failOnStartupError: false\n",
        encoding="utf-8",
    )

    if pkg_path.exists():
        pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
        deps = pkg.setdefault("dependencies", {})
        deps.pop("dsh-ppt-speech-studio", None)
        deps["dsh-prepare-for-speech"] = f"file:{ad_dsh_plugin.as_posix()}"

        bundles = pkg.setdefault("dsh", {}).setdefault("profile", {}).setdefault("bundles", [])
        bundles[:] = [b for b in bundles if b != "dsh-ppt-speech-studio"]
        if "dsh-prepare-for-speech" not in bundles:
            bundles.append("dsh-prepare-for-speech")
        pkg_path.write_text(json.dumps(pkg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return {
        "host": "dsh",
        "status": "installed",
        "bundle_installed": str(nm_dst),
        "removed_old_dsh_bundle": removed_old,
        "package_json": str(pkg_path),
        "bundle_cordis_patch": str(nm_dst / "cordis.patch.yml"),
        "backups": [str(bak_pkg)] if bak_pkg else [],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Build and install Prepare for Speech host adapters")
    ap.add_argument(
        "--target",
        choices=("build-only", "antigravity", "codex", "zcode", "dsh", "all"),
        default="build-only",
    )
    ap.add_argument("--data-dir", default=None, help="Override persistent user data directory")
    args = ap.parse_args(argv)
    dd = Path(args.data_dir) if args.data_dir else None

    out: dict = {"version": VERSION, "built": build_all_adapter_sources(dd), "installed": []}
    if args.target != "build-only":
        out["runtime_paths"] = str(write_local_runtime_paths(dd))
    if args.target in ("antigravity", "all"):
        out["installed"].append(install_antigravity(dd))
    if args.target in ("codex", "all"):
        out["installed"].append(install_codex(dd))
    if args.target in ("zcode", "all"):
        out["installed"].append(install_zcode(dd))
    if args.target == "dsh":
        out["installed"].append(install_dsh(dd, strict=True))
    elif args.target == "all":
        out["installed"].append(install_dsh(dd, strict=False))

    paths = _adapter_paths(dd)
    zcode_local = resolve_data_dir(dd) / "zcode-marketplace"
    out["zcode_handoff"] = {
        "status": "ready_to_add_in_zcode_ui",
        "market_root_to_paste": str(zcode_local if zcode_local.exists() else paths["zcode_root"]),
        "portable_market_root": str(paths["zcode_root"]),
        "catalog_file": str((zcode_local if zcode_local.exists() else paths["zcode_root"]) / "marketplace.json"),
        "marketplace_name": "dev-prepare-for-speech",
        "plugin_id": "prepare-for-speech@dev-prepare-for-speech",
        "version": VERSION,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
