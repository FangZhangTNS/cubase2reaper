"""Cubase CLI verification adapter (yoka-cubase-mcp + reference folder discovery)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any


def _default_ykms_dir() -> Path:
    env = os.environ.get("C2R_YKMS_DIR")
    return Path(env) if env else (Path.home() / "yoka-cubase-mcp")


def _default_cubase_exe() -> Path:
    env = os.environ.get("C2R_CUBASE_EXE")
    if env:
        return Path(env)
    prog = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Steinberg"
    for ver in ("Cubase 16", "Cubase 15", "Cubase 14", "Cubase 13", "Cubase 12"):
        cand = prog / ver / f"{ver}.exe"
        if cand.is_file():
            return cand
    return prog / "Cubase 16" / "Cubase 16.exe"


DEFAULT_YKMS_PYTHON = _default_ykms_dir() / ".venv" / "Scripts" / "python.exe"
DEFAULT_YKMS_SCRIPT = _default_ykms_dir() / "ykms.py"
DEFAULT_CUBASE_EXE = _default_cubase_exe()

EXPORT_COMMAND_SLUGS = {
    "audio_mixdown_simple": "file_export_audio_mixdown_simple",
    "midi_file": "file_export_midi_file",
    "midi_loop": "file_export_midi_loop",
    "dawproject": "export_dawproject",
}


def check_cubase_cli_status(
    ykms_python: str | Path = DEFAULT_YKMS_PYTHON,
    ykms_script: str | Path = DEFAULT_YKMS_SCRIPT,
    cubase_exe: str | Path = DEFAULT_CUBASE_EXE,
) -> dict[str, Any]:
    """Check whether Cubase executable and yoka-cubase-mcp CLI / MIDI bridge are ready."""
    py = Path(ykms_python)
    sc = Path(ykms_script)
    exe = Path(cubase_exe)
    status: dict[str, Any] = {
        "cubase_exe_exists": exe.is_file(),
        "cubase_exe": str(exe),
        "ykms_exists": py.is_file() and sc.is_file(),
        "ykms_script": str(sc),
        "export_command_slugs": EXPORT_COMMAND_SLUGS,
        "midi_bridge_ready": False,
        "bridge_detail": "",
    }
    if not status["ykms_exists"]:
        status["bridge_detail"] = "yoka-cubase-mcp not found"
        return status

    proc = subprocess.run(
        [str(py), str(sc), "call", "list_connected_daws", "{}"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    out = (proc.stdout or proc.stderr).strip()
    status["bridge_detail"] = out[:800]
    # Parse JSON body after "## list_connected_daws" header to check real initialization state
    status["ykms_cli_ready"] = False
    json_start = out.find("{")
    if proc.returncode == 0 and json_start >= 0:
        try:
            payload = json.loads(out[json_start:])
            status["ykms_cli_ready"] = bool(payload.get("ok"))
            cubase_obs = (payload.get("observed") or {}).get("cubase") or {}
            status["midi_bridge_ready"] = bool(cubase_obs.get("initialized"))
        except json.JSONDecodeError:
            pass
    return status


def discover_reference_assets(cpr_path: str | Path) -> dict[str, Any]:
    """Discover existing reference .mid / .wav / .flac / .dawproject files beside a .cpr."""
    p = Path(cpr_path).resolve()
    assert p.is_file(), f"CPR file not found: {p}"
    parent = p.parent
    mids = sorted(
        str(f) for f in parent.iterdir() if f.is_file() and f.suffix.lower() in (".mid", ".midi")
    )
    audios = sorted(
        str(f) for f in parent.iterdir() if f.is_file() and f.suffix.lower() in (".wav", ".flac", ".aif", ".aiff")
    )
    dawprojects = sorted(
        str(f) for f in parent.iterdir() if f.is_file() and f.suffix.lower() == ".dawproject"
    )
    pool_dir = parent / "Audio"
    pool_count = sum(1 for f in pool_dir.iterdir() if f.is_file()) if pool_dir.is_dir() else 0
    return {
        "cpr": str(p),
        "project_dir": str(parent),
        "audio_pool_dir": str(pool_dir) if pool_dir.is_dir() else None,
        "audio_pool_files": pool_count,
        "reference_midis": mids,
        "reference_audios": audios,
        "reference_dawprojects": dawprojects,
    }


def trigger_ykms_command(
    tool_name: str,
    args: dict[str, Any] | None = None,
    ykms_python: str | Path = DEFAULT_YKMS_PYTHON,
    ykms_script: str | Path = DEFAULT_YKMS_SCRIPT,
    timeout_sec: int = 30,
) -> dict[str, Any]:
    """Invoke a ykms.py tool directly for Cubase verification workflows."""
    py = Path(ykms_python)
    sc = Path(ykms_script)
    assert py.is_file() and sc.is_file(), "yoka-cubase-mcp CLI not installed"
    cmd = [str(py), str(sc), "call", tool_name, json.dumps(args or {}, ensure_ascii=False)]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout_sec,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "stdout": proc.stdout.strip(),
        "stderr": proc.stderr.strip(),
    }
