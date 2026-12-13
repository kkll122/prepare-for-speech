#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Portable ZCode MCP launcher: works in-repo, from an isolated plugin cache copy, or via pip/wheel install.
Intentionally written with Python 3.7+ compatible syntax so even macOS system /usr/bin/python3 (3.9)
can cleanly hand off to the user's Python 3.10+ environment recorded in runtime_paths.json."""
import importlib.util
import json
import os
import runpy
import shutil
import subprocess
import sys
from pathlib import Path

def _user_runtime_paths():
    if os.environ.get("PREPARE_FOR_SPEECH_DATA_DIR"):
        base = Path(os.environ["PREPARE_FOR_SPEECH_DATA_DIR"])
    elif os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "prepare-for-speech"
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / "prepare-for-speech"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share")) / "prepare-for-speech"
    rp = base / "runtime_paths.json"
    if rp.is_file():
        try:
            return json.loads(rp.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}

def _resolve_server():
    env_root = os.environ.get("PREPARE_FOR_SPEECH_ROOT", "").strip()
    if env_root:
        r = Path(env_root)
        if (r / "server" / "mcp_server.py").is_file():
            return r, r / "server" / "mcp_server.py", ""
    for parent in Path(__file__).resolve().parents:
        cand = parent / "server" / "mcp_server.py"
        if cand.is_file():
            return parent, cand, ""
    rt = _user_runtime_paths()
    rt_py = str(rt.get("python_exe") or "")
    if rt.get("mcp_server") and Path(rt["mcp_server"]).is_file():
        srv = Path(rt["mcp_server"])
        return Path(rt.get("repo_root") or srv.parent.parent), srv, rt_py
    return None, None, rt_py

def _main():
    root, srv_path, rt_py = _resolve_server()
    need_handoff = sys.version_info < (3, 10) or importlib.util.find_spec("mcp") is None
    if need_handoff:
        if rt_py and Path(rt_py).is_file() and Path(rt_py).resolve() != Path(sys.executable).resolve():
            if srv_path:
                raise SystemExit(subprocess.call([rt_py, str(srv_path)] + sys.argv[1:]))
            raise SystemExit(subprocess.call([rt_py, "-m", "server.mcp_server"] + sys.argv[1:]))
        cli_bin = shutil.which("prepare-for-speech-mcp")
        if cli_bin:
            raise SystemExit(subprocess.call([cli_bin] + sys.argv[1:]))
    if srv_path and root:
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        runpy.run_path(str(srv_path), run_name="__main__")
    else:
        from server.mcp_server import main as _mcp_main
        _mcp_main()

if __name__ == "__main__":
    _main()
