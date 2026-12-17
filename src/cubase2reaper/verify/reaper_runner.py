"""REAPER CLI runner for silent single-session WAV render and ReaScript MIDI/project audit."""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
AUDIT_LUA = REPO_ROOT / "reascripts" / "export_midi_and_audit.lua"

WINDOW_MODES = ("hidden", "minimized", "normal")


def _discover_window_mode() -> str:
    env = (os.environ.get("C2R_REAPER_WINDOW_MODE") or "").strip().lower()
    if env in WINDOW_MODES:
        return env
    return "hidden"


DEFAULT_WINDOW_MODE = _discover_window_mode()


def _discover_reaper_exe() -> Path:
    env = os.environ.get("C2R_REAPER_EXE")
    if env:
        return Path(env)
    local_cfg = REPO_ROOT / "tests" / "fixtures.local.yaml"
    if local_cfg.is_file():
        try:
            cfg = yaml.safe_load(local_cfg.read_text(encoding="utf-8")) or {}
            if cfg.get("reaper_exe"):
                return Path(cfg["reaper_exe"])
        except Exception:
            pass
    which = shutil.which("reaper")
    if which:
        return Path(which)
    prog = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
    return prog / "REAPER (x64)" / "reaper.exe"


def _discover_silent_cfg() -> Path | None:
    """Locate a pre-configured REAPER reaper.ini (with pre-warmed VST cache, license, verchk=0, and FL Studio ASIO).

    Never synthesizes a blank -cfgfile ini (which causes audio-driver popups and full VST cold-scans).
    Returns None when absent so REAPER reuses the user's normal %APPDATA%\\REAPER configuration.
    """
    env = os.environ.get("C2R_REAPER_CFGFILE")
    if env:
        cand = Path(env)
        if cand.is_file():
            return cand
    local_cfg = REPO_ROOT / "tests" / "fixtures.local.yaml"
    if local_cfg.is_file():
        try:
            cfg = yaml.safe_load(local_cfg.read_text(encoding="utf-8")) or {}
            if cfg.get("reaper_cfgfile"):
                cand = Path(cfg["reaper_cfgfile"])
                if cand.is_file():
                    return cand
        except Exception:
            pass
    return None


DEFAULT_REAPER_EXE = _discover_reaper_exe()
DEFAULT_SILENT_CFG = _discover_silent_cfg()

# Required defaults for REAPER configuration files used by headless runs:
# - Disable automatic startup update checks (`verchk=0` under `[reaper]`)
# - Preserve FL Studio ASIO (`mode=3`, never Dummy `mode=4` or blank ASIO)
_REAPER_INI_REQUIRED: tuple[tuple[str, str, str], ...] = (
    ("reaper", "verchk", "0"),
    ("asiochan", "FL Studio ASIO", "0 1 0 1"),
    ("audioconfig", "mode", "3"),
    ("audioconfig", "asio_driver", "1"),
    ("audioconfig", "asio_driver_name", '"FL Studio ASIO"'),
    ("audioconfig", "asio_input0", "0"),
    ("audioconfig", "asio_input1", "1"),
    ("audioconfig", "asio_output0", "0"),
    ("audioconfig", "asio_output1", "1"),
    ("audioconfig", "asio_srate_use", "0"),
    ("audioconfig", "allow_sr_override", "1"),
)


def _set_ini_key(lines: list[str], section: str, key: str, value: str) -> list[str]:
    sec_low = section.lower()
    key_low = key.lower()
    out: list[str] = []
    in_sec = False
    sec_found = False
    key_written = False

    for line in lines:
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            if in_sec and not key_written:
                out.append(f"{key}={value}")
                key_written = True
            in_sec = s[1:-1].strip().lower() == sec_low
            if in_sec:
                sec_found = True
            out.append(line)
            continue
        if in_sec and "=" in line:
            k = line.split("=", 1)[0].strip()
            if k.lower() == key_low:
                if not key_written:
                    out.append(f"{key}={value}")
                    key_written = True
                continue
        out.append(line)

    if in_sec and not key_written:
        out.append(f"{key}={value}")
        key_written = True
    if not sec_found:
        out.append(f"[{section}]")
        out.append(f"{key}={value}")
    return out


def ensure_reaper_ini_defaults(ini_path: Path) -> bool:
    """Ensure `verchk=0` and FL Studio ASIO (`mode=3`) defaults in a REAPER `.ini` file.

    Returns True if the file was modified, False if already compliant or missing.
    """
    if not ini_path.is_file():
        return False
    raw = ini_path.read_text(encoding="utf-8", errors="replace")
    orig_lines = raw.splitlines()
    lines = list(orig_lines)
    for sec, key, val in _REAPER_INI_REQUIRED:
        lines = _set_ini_key(lines, sec, key, val)
    if lines == orig_lines:
        return False
    newline = "\r\n" if "\r\n" in raw or sys.platform == "win32" else "\n"
    ini_path.write_text(newline.join(lines) + newline, encoding="utf-8")
    return True


def _run_on_hidden_desktop_win32(
    cmd: list[str],
    *,
    env: dict[str, str] | None,
    timeout_sec: int,
) -> tuple[int, str, bool]:
    """Launch `cmd` on an isolated invisible Win32 desktop (`CreateDesktopW` + `CreateProcessW`).

    Guarantees zero visible top-level windows and zero focus steal on the interactive desktop.
    """
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    user32.CreateDesktopW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    user32.CreateDesktopW.restype = wintypes.HANDLE
    user32.CloseDesktop.argtypes = [wintypes.HANDLE]
    user32.CloseDesktop.restype = wintypes.BOOL

    class _STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("lpReserved", wintypes.LPWSTR),
            ("lpDesktop", wintypes.LPWSTR),
            ("lpTitle", wintypes.LPWSTR),
            ("dwX", wintypes.DWORD),
            ("dwY", wintypes.DWORD),
            ("dwXSize", wintypes.DWORD),
            ("dwYSize", wintypes.DWORD),
            ("dwXCountChars", wintypes.DWORD),
            ("dwYCountChars", wintypes.DWORD),
            ("dwFillAttribute", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("wShowWindow", wintypes.WORD),
            ("cbReserved2", wintypes.WORD),
            ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
            ("hStdInput", wintypes.HANDLE),
            ("hStdOutput", wintypes.HANDLE),
            ("hStdError", wintypes.HANDLE),
        ]

    class _PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", wintypes.HANDLE),
            ("hThread", wintypes.HANDLE),
            ("dwProcessId", wintypes.DWORD),
            ("dwThreadId", wintypes.DWORD),
        ]

    kernel32.CreateProcessW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.BOOL,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        ctypes.POINTER(_STARTUPINFOW),
        ctypes.POINTER(_PROCESS_INFORMATION),
    ]
    kernel32.CreateProcessW.restype = wintypes.BOOL
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    GENERIC_ALL = 0x10000000
    STARTF_USESHOWWINDOW = 0x00000001
    SW_HIDE = 0
    WAIT_OBJECT_0 = 0x00000000
    WAIT_TIMEOUT = 0x00000102
    CREATE_NO_WINDOW = 0x08000000
    CREATE_UNICODE_ENVIRONMENT = 0x00000400

    desk_name = f"C2RHidden_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    hdesk = user32.CreateDesktopW(desk_name, None, None, 0, GENERIC_ALL, None)
    if not hdesk:
        raise OSError(f"CreateDesktopW failed (err={ctypes.get_last_error()})")

    si = _STARTUPINFOW()
    si.cb = ctypes.sizeof(_STARTUPINFOW)
    si.lpDesktop = desk_name
    si.dwFlags = STARTF_USESHOWWINDOW
    si.wShowWindow = SW_HIDE
    pi = _PROCESS_INFORMATION()

    cmd_buf = ctypes.create_unicode_buffer(subprocess.list2cmdline(cmd))
    flags = CREATE_NO_WINDOW
    env_buf = None
    if env is not None:
        env_str = "\0".join(f"{k}={v}" for k, v in env.items()) + "\0\0"
        env_buf = ctypes.create_unicode_buffer(env_str)
        flags |= CREATE_UNICODE_ENVIRONMENT

    try:
        ok = kernel32.CreateProcessW(
            None,
            cmd_buf,
            None,
            None,
            False,
            flags,
            ctypes.cast(env_buf, ctypes.c_void_p) if env_buf is not None else None,
            None,
            ctypes.byref(si),
            ctypes.byref(pi),
        )
        if not ok:
            raise OSError(f"CreateProcessW failed (err={ctypes.get_last_error()})")
        try:
            wait_ms = max(1, int(timeout_sec * 1000))
            wres = kernel32.WaitForSingleObject(pi.hProcess, wait_ms)
            if wres == WAIT_TIMEOUT:
                kernel32.TerminateProcess(pi.hProcess, 1)
                kernel32.WaitForSingleObject(pi.hProcess, 5000)
                return -1, "", True
            if wres != WAIT_OBJECT_0:
                return -2, f"WaitForSingleObject returned {wres}", False
            code = wintypes.DWORD(0)
            kernel32.GetExitCodeProcess(pi.hProcess, ctypes.byref(code))
            return int(code.value), "", False
        finally:
            kernel32.CloseHandle(pi.hThread)
            kernel32.CloseHandle(pi.hProcess)
    finally:
        user32.CloseDesktop(hdesk)


def _run_reaper_process(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout_sec: int = 300,
    window_mode: str = DEFAULT_WINDOW_MODE,
) -> tuple[int, str, bool]:
    """Run REAPER with the requested window mode (`hidden`, `minimized`, or `normal`)."""
    if window_mode not in WINDOW_MODES:
        raise ValueError(f"Unsupported window_mode={window_mode!r}; expected one of {WINDOW_MODES}")

    if sys.platform == "win32" and window_mode == "hidden":
        try:
            return _run_on_hidden_desktop_win32(cmd, env=env, timeout_sec=timeout_sec)
        except OSError:
            # Graceful fallback if session permissions disallow CreateDesktopW
            window_mode = "minimized"

    kwargs: dict[str, Any] = {
        "env": env,
        "capture_output": True,
        "text": True,
        "timeout": timeout_sec,
        "check": False,
    }
    if sys.platform == "win32" and window_mode == "minimized":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 7  # SW_SHOWMINNOACTIVE
        kwargs["startupinfo"] = si
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

    try:
        proc = subprocess.run(cmd, **kwargs)
        return proc.returncode, (proc.stderr or "").strip(), False
    except subprocess.TimeoutExpired:
        return -1, "", True


def _strip_missing_audio_sources(rpp_text: str, base_dir: Path) -> str:
    """Replace missing audio <SOURCE ... FILE "..."> blocks with <SOURCE EMPTY> in staged RPPs.

    Prevents REAPER's modal 'Replace Missing File' dialog from hanging unattended headless
    multi-project sessions when an imported project references audio files from another machine.
    Existing files are left completely untouched.
    """
    lines = rpp_text.splitlines()
    out: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        s = lines[i].strip()
        if s.startswith("<SOURCE ") and not s.startswith("<SOURCE MIDI") and not s.startswith("<SOURCE EMPTY"):
            # Collect full <SOURCE ...> block
            block = [lines[i]]
            depth = 1
            j = i + 1
            while j < n and depth > 0:
                sj = lines[j].strip()
                block.append(lines[j])
                if sj.startswith("<"):
                    depth += 1
                elif sj == ">":
                    depth -= 1
                j += 1
            missing = False
            for bl in block[1:-1]:
                bs = bl.strip()
                if bs.startswith("FILE "):
                    raw_f = bs[5:].strip().strip('"').strip("'")
                    if raw_f:
                        fp = Path(raw_f)
                        if not fp.is_absolute():
                            fp = base_dir / fp
                        if not fp.is_file():
                            missing = True
                    break
            if missing:
                indent = lines[i][: len(lines[i]) - len(lines[i].lstrip())]
                out.append(f"{indent}<SOURCE EMPTY")
                out.append(f"{indent}>")
            else:
                out.extend(block)
            i = j
            continue
        out.append(lines[i])
        i += 1
    return "\n".join(out) + "\n"


def _strip_rpp_fxchains(rpp_text: str) -> str:
    """Remove <FXCHAIN ...> and <MASTERFXLIST ...> blocks from a staged RPP for fast zero-plugin mode.

    Skipping plugins at the staged RPP level avoids spawning blank -cfgfile directories that
    trigger REAPER audio-driver dialogs and full VST3 cold-scans.
    """
    lines = rpp_text.splitlines()
    out: list[str] = []
    skip_depth = 0
    for line in lines:
        s = line.strip()
        if skip_depth > 0:
            if s.startswith("<"):
                skip_depth += 1
            elif s == ">":
                skip_depth -= 1
            continue
        if s.startswith("<FXCHAIN") or s.startswith("<MASTERFXLIST"):
            skip_depth = 1
            continue
        out.append(line)
    return "\n".join(out) + "\n"


def _patch_rpp_render_target(
    rpp_text: str,
    out_wav: Path,
    sample_rate: int | None = None,
) -> str:
    """Inject or replace RENDER_FILE and enforce silent Full-speed Offline (RENDER_1X 0)."""
    escaped = str(out_wav.resolve()).replace("\\", "/")
    lines = rpp_text.splitlines()
    out_lines: list[str] = []
    seen_file = False
    seen_add = False
    seen_fmt = False
    seen_1x = False

    for line in lines:
        stripped = line.lstrip()
        if stripped.startswith("RENDER_FILE "):
            out_lines.append(f'  RENDER_FILE "{escaped}"')
            seen_file = True
            continue
        if stripped.startswith("RENDER_ADDTOPROJ "):
            out_lines.append("  RENDER_ADDTOPROJ 0")
            seen_add = True
            continue
        if stripped.startswith("RENDER_FMT ") and sample_rate is not None:
            out_lines.append(f"  RENDER_FMT 0 2 {sample_rate}")
            seen_fmt = True
            continue
        if stripped.startswith("RENDER_1X "):
            # Always enforce Full-speed Offline (0) so headless renders never emit speaker audio
            out_lines.append("  RENDER_1X 0")
            seen_1x = True
            continue
        out_lines.append(line)

    inject: list[str] = []
    if not seen_file:
        inject.append(f'  RENDER_FILE "{escaped}"')
    if not seen_add:
        inject.append("  RENDER_ADDTOPROJ 0")
    if sample_rate is not None and not seen_fmt:
        inject.append(f"  RENDER_FMT 0 2 {sample_rate}")
    if not seen_1x:
        inject.append("  RENDER_1X 0")
    if inject and out_lines:
        out_lines = [out_lines[0], *inject, *out_lines[1:]]

    return "\n".join(out_lines) + "\n"


def _resolve_cfgfile(cfgfile: str | Path | None) -> Path | None:
    if cfgfile is None:
        return DEFAULT_SILENT_CFG
    p = Path(cfgfile)
    return p if p.is_file() else None


def _is_fresh(path: Path, prev_mtime_ns: int | None, start_ns: int) -> bool:
    if not path.is_file():
        return False
    cur = path.stat().st_mtime_ns
    if prev_mtime_ns is not None:
        return cur > prev_mtime_ns
    return cur >= start_ns - 2_000_000_000


def render_project(
    rpp_path: str | Path,
    out_wav: str | Path,
    reaper_exe: str | Path = DEFAULT_REAPER_EXE,
    sample_rate: int | None = None,
    no_vst: bool = False,
    new_instance: bool = False,
    timeout_sec: int = 300,
    cfgfile: str | Path | None = None,
    window_mode: str = DEFAULT_WINDOW_MODE,
) -> dict[str, Any]:
    """Render an .rpp project silently via Full-speed Offline (`RENDER_1X 0`).

    When `no_vst=True`, strips `<FXCHAIN>`/`<MASTERFXLIST>` in the temporary staged `.rpp`
    instead of launching REAPER with a blank `-cfgfile` (preventing driver popups and VST cold-scans).
    """
    exe = Path(reaper_exe)
    src = Path(rpp_path).resolve()
    dst = Path(out_wav).resolve()
    assert exe.is_file(), f"REAPER executable not found: {exe}"
    assert src.is_file(), f"RPP file not found: {src}"
    dst.parent.mkdir(parents=True, exist_ok=True)

    raw_rpp = src.read_text(encoding="utf-8", errors="replace")
    if no_vst:
        raw_rpp = _strip_rpp_fxchains(raw_rpp)
    staged_rpp = dst.with_suffix(".render.rpp")
    patched = _patch_rpp_render_target(raw_rpp, out_wav=dst, sample_rate=sample_rate)
    staged_rpp.write_text(patched, encoding="utf-8")

    prev_mtime = dst.stat().st_mtime_ns if dst.is_file() else None
    start_ns = time.time_ns()

    cmd = [str(exe)]
    resolved_cfg = _resolve_cfgfile(cfgfile)
    if resolved_cfg is not None:
        ensure_reaper_ini_defaults(resolved_cfg)
        cmd.extend(["-cfgfile", str(resolved_cfg)])
    if new_instance:
        cmd.append("-newinst")
    cmd.extend(["-nosplash", "-ignoreerrors", "-renderproject", str(staged_rpp)])

    rc, stderr, timed_out = _run_reaper_process(
        cmd,
        timeout_sec=timeout_sec,
        window_mode=window_mode,
    )
    if timed_out:
        return {
            "ok": False,
            "returncode": -1,
            "command": cmd,
            "window_mode": window_mode,
            "staged_rpp": str(staged_rpp),
            "output_wav": None,
            "output_bytes": 0,
            "stderr": f"Timed out after {timeout_sec}s while rendering {staged_rpp.name}.",
        }

    produced: Path | None = dst if _is_fresh(dst, prev_mtime, start_ns) else None
    if produced is None:
        candidates = [
            p
            for p in sorted(dst.parent.glob(f"{dst.stem}*.wav"), key=lambda p: p.stat().st_mtime_ns, reverse=True)
            if p.stat().st_mtime_ns >= start_ns - 2_000_000_000
        ]
        if candidates:
            produced = candidates[0]

    return {
        "ok": rc == 0 and produced is not None,
        "returncode": rc,
        "command": cmd,
        "window_mode": window_mode,
        "staged_rpp": str(staged_rpp),
        "output_wav": str(produced) if produced else None,
        "output_bytes": produced.stat().st_size if produced else 0,
        "stderr": stderr,
    }


def audit_and_export_midi(
    rpp_path: str | Path,
    out_dir: str | Path,
    reaper_exe: str | Path = DEFAULT_REAPER_EXE,
    lua_script: str | Path = AUDIT_LUA,
    no_vst: bool = True,
    new_instance: bool = True,
    timeout_sec: int = 120,
    out_wav: str | Path | None = None,
    sample_rate: int | None = None,
    cfgfile: str | Path | None = None,
    window_mode: str = DEFAULT_WINDOW_MODE,
    preload_wait_sec: float = 0.0,
) -> dict[str, Any]:
    """Open .rpp in REAPER once to run Lua audit, headless MIDI export, and optional offline WAV render."""
    src = Path(rpp_path).resolve()
    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    job: dict[str, Any] = {
        "rpp": src,
        "out_json": out / f"{src.stem}.audit.json",
        "out_mid": out / f"{src.stem}.reaper.mid",
        "out_wav": Path(out_wav).resolve() if out_wav else None,
        "sample_rate": sample_rate,
        "no_vst": no_vst,
        "staged_rpp": out / f"{src.stem}.audit_staged.rpp",
        "preload_wait_sec": max(0.0, float(preload_wait_sec)),
    }
    res = run_reaper_session(
        [job],
        reaper_exe=reaper_exe,
        lua_script=lua_script,
        new_instance=new_instance,
        timeout_sec=timeout_sec,
        cfgfile=cfgfile,
        window_mode=window_mode,
    )
    item = res["jobs"][0]
    return {
        "ok": res["ok"] and item["ok"],
        "returncode": res["returncode"],
        "command": res["command"],
        "window_mode": res["window_mode"],
        "audit_json": item["audit_json"],
        "exported_mid": item["exported_mid"],
        "output_wav": item["output_wav"],
        "output_bytes": item["output_bytes"],
        "audit": item["audit"],
        "stderr": res["stderr"],
    }


def run_reaper_session(
    jobs: list[dict[str, Any]],
    reaper_exe: str | Path = DEFAULT_REAPER_EXE,
    lua_script: str | Path = AUDIT_LUA,
    new_instance: bool = True,
    timeout_sec: int = 180,
    cfgfile: str | Path | None = None,
    window_mode: str = DEFAULT_WINDOW_MODE,
) -> dict[str, Any]:
    """Execute one or more audit/MIDI/render jobs inside a SINGLE silent REAPER launch.

    Each job dict accepts:
      - rpp (str | Path, required): source .rpp file
      - out_json (str | Path | None): audit JSON output path
      - out_mid (str | Path | None): headless SMF Type 1 MIDI output path
      - out_wav (str | Path | None): optional WAV path rendered via Action 42230 in the same session
      - sample_rate (int | None): optional render sample rate override
      - no_vst (bool, default False): strip FXCHAIN/MASTERFXLIST in staged copy (no blank -cfgfile)
      - staged_rpp (str | Path | None): optional custom path for throwaway staged copy
      - preload_wait_sec (float, default 0.0): optional non-blocking defer wait before Action 42230 render
    """
    assert jobs, "run_reaper_session requires at least one job"
    exe = Path(reaper_exe)
    script = Path(lua_script).resolve()
    assert exe.is_file(), f"REAPER executable not found: {exe}"
    assert script.is_file(), f"Audit ReaScript not found: {script}"

    staged_meta: list[dict[str, Any]] = []
    manifest_lines: list[str] = []
    start_ns = time.time_ns()

    for idx, job in enumerate(jobs):
        src = Path(job["rpp"]).resolve()
        assert src.is_file(), f"RPP file not found: {src}"
        out_json = Path(job["out_json"]).resolve() if job.get("out_json") else None
        out_mid = Path(job["out_mid"]).resolve() if job.get("out_mid") else None
        out_wav = Path(job["out_wav"]).resolve() if job.get("out_wav") else None
        no_vst = bool(job.get("no_vst", False))
        sample_rate = job.get("sample_rate")
        preload_wait_sec = max(0.0, float(job.get("preload_wait_sec", 0.0) or 0.0))

        for p in (out_json, out_mid, out_wav):
            if p is not None:
                p.parent.mkdir(parents=True, exist_ok=True)

        if job.get("staged_rpp"):
            staged = Path(job["staged_rpp"]).resolve()
        else:
            base_dir = (out_json or out_mid or out_wav or src).parent
            staged = base_dir / f"{src.stem}.session_{idx}.staged.rpp"
        staged.parent.mkdir(parents=True, exist_ok=True)

        text = src.read_text(encoding="utf-8", errors="replace")
        text = _strip_missing_audio_sources(text, base_dir=src.parent)
        if no_vst:
            text = _strip_rpp_fxchains(text)
        if out_wav is not None:
            text = _patch_rpp_render_target(text, out_wav=out_wav, sample_rate=sample_rate)
        staged.write_text(text, encoding="utf-8")

        staged_meta.append(
            {
                "staged": staged,
                "out_json": out_json,
                "out_mid": out_mid,
                "out_wav": out_wav,
                "prev_json_ns": out_json.stat().st_mtime_ns if (out_json and out_json.is_file()) else None,
                "prev_mid_ns": out_mid.stat().st_mtime_ns if (out_mid and out_mid.is_file()) else None,
                "prev_wav_ns": out_wav.stat().st_mtime_ns if (out_wav and out_wav.is_file()) else None,
            }
        )
        manifest_lines.append(
            "\t".join(
                [
                    str(staged),
                    str(out_json) if out_json else "",
                    str(out_mid) if out_mid else "",
                    "1" if out_wav else "0",
                    "1",
                    f"{preload_wait_sec:.3f}",
                ]
            )
        )

    manifest_path = staged_meta[0]["staged"].parent / "_c2r_reaper_manifest.tsv"
    manifest_path.write_text("\n".join(manifest_lines) + "\n", encoding="utf-8")

    env = os.environ.copy()
    env["C2R_BATCH_MANIFEST"] = str(manifest_path)
    env["C2R_QUIT_AFTER"] = "1" if new_instance else "0"
    env["C2R_SAVE_BEFORE_QUIT"] = "1"

    cmd = [str(exe)]
    resolved_cfg = _resolve_cfgfile(cfgfile)
    if resolved_cfg is not None:
        ensure_reaper_ini_defaults(resolved_cfg)
        cmd.extend(["-cfgfile", str(resolved_cfg)])
    if new_instance:
        cmd.append("-newinst")
    cmd.extend(["-nosplash", "-ignoreerrors", str(staged_meta[0]["staged"]), str(script)])

    rc, stderr, timed_out = _run_reaper_process(
        cmd,
        env=env,
        timeout_sec=timeout_sec,
        window_mode=window_mode,
    )
    if timed_out:
        return {
            "ok": False,
            "returncode": -1,
            "command": cmd,
            "window_mode": window_mode,
            "jobs": [
                {
                    "ok": False,
                    "staged_rpp": str(m["staged"]),
                    "audit_json": None,
                    "exported_mid": None,
                    "output_wav": None,
                    "output_bytes": 0,
                    "audit": None,
                }
                for m in staged_meta
            ],
            "stderr": f"Timed out after {timeout_sec}s during single-session REAPER run ({len(jobs)} jobs).",
        }

    job_results: list[dict[str, Any]] = []
    all_ok = rc == 0
    for m in staged_meta:
        out_json = m["out_json"]
        out_mid = m["out_mid"]
        out_wav = m["out_wav"]

        json_fresh = out_json is not None and _is_fresh(out_json, m["prev_json_ns"], start_ns)
        mid_fresh = out_mid is not None and _is_fresh(out_mid, m["prev_mid_ns"], start_ns)
        wav_produced: Path | None = None
        if out_wav is not None:
            if _is_fresh(out_wav, m["prev_wav_ns"], start_ns):
                wav_produced = out_wav
            else:
                cands = [
                    p
                    for p in sorted(
                        out_wav.parent.glob(f"{out_wav.stem}*.wav"),
                        key=lambda p: p.stat().st_mtime_ns,
                        reverse=True,
                    )
                    if p.stat().st_mtime_ns >= start_ns - 2_000_000_000
                ]
                if cands:
                    wav_produced = cands[0]

        audit_data = json.loads(out_json.read_text(encoding="utf-8")) if json_fresh and out_json else None
        job_ok = (
            rc == 0
            and (out_json is None or (audit_data is not None and bool(audit_data.get("ok"))))
            and (out_mid is None or mid_fresh)
            and (out_wav is None or wav_produced is not None)
        )
        all_ok = all_ok and job_ok
        job_results.append(
            {
                "ok": job_ok,
                "staged_rpp": str(m["staged"]),
                "audit_json": str(out_json) if json_fresh and out_json else None,
                "exported_mid": str(out_mid) if mid_fresh and out_mid else None,
                "output_wav": str(wav_produced) if wav_produced else None,
                "output_bytes": wav_produced.stat().st_size if wav_produced else 0,
                "audit": audit_data,
            }
        )

    return {
        "ok": all_ok,
        "returncode": rc,
        "command": cmd,
        "window_mode": window_mode,
        "jobs": job_results,
        "stderr": stderr,
    }
