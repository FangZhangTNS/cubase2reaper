"""Unit tests for REAPER runner INI defaults (`verchk=0` + FL Studio ASIO) and window-mode CLI options."""

from __future__ import annotations

from pathlib import Path

import pytest

from cubase2reaper.cli import build_parser
from cubase2reaper.verify.reaper_runner import (
    _run_reaper_process,
    ensure_reaper_ini_defaults,
)


def test_ensure_reaper_ini_defaults_enforces_verchk_and_fl_studio_asio(tmp_path: Path) -> None:
    ini = tmp_path / "reaper.ini"
    ini.write_text(
        "\r\n".join(
            [
                "[reaper]",
                "langpack=Chinese (Simplified).ReaperLangPack",
                "verchk=1",
                "[verchk]",
                "lastt=1797283941",
                "[audioconfig]",
                "mode=4",
                "asio_driver=0",
                "asio_driver_name=",
                "asio_srate_use=1",
                "allow_sr_override=0",
                "[Recent]",
                "recent01=C:\\tmp\\demo.rpp",
            ]
        )
        + "\r\n",
        encoding="utf-8",
    )

    changed = ensure_reaper_ini_defaults(ini)
    assert changed is True

    text = ini.read_text(encoding="utf-8")
    assert "verchk=0" in text
    assert "verchk=1" not in text
    assert "mode=3" in text
    assert "mode=4" not in text
    assert "asio_driver=1" in text
    assert 'asio_driver_name="FL Studio ASIO"' in text
    assert "asio_srate_use=0" in text
    assert "allow_sr_override=1" in text
    assert "[asiochan]" in text
    assert "FL Studio ASIO=0 1 0 1" in text
    # Unrelated keys remain intact
    assert "langpack=Chinese (Simplified).ReaperLangPack" in text
    assert "recent01=C:\\tmp\\demo.rpp" in text

    # Second call is a strict no-op
    assert ensure_reaper_ini_defaults(ini) is False


def test_cli_window_mode_flags() -> None:
    parser = build_parser()
    rr_default = parser.parse_args(["reaper-render", "in.rpp", "-o", "out.wav"])
    assert rr_default.window_mode == "hidden"
    rr_min = parser.parse_args(["reaper-render", "in.rpp", "-o", "out.wav", "--window-mode", "minimized"])
    assert rr_min.window_mode == "minimized"

    ra_default = parser.parse_args(["reaper-audit", "in.rpp", "-o", "audit_dir"])
    assert ra_default.window_mode == "hidden"
    assert ra_default.preload_wait == 0.0
    ra_norm = parser.parse_args(
        ["reaper-audit", "in.rpp", "-o", "audit_dir", "--window-mode", "normal", "--preload-wait", "6.5"]
    )
    assert ra_norm.window_mode == "normal"
    assert ra_norm.preload_wait == pytest.approx(6.5)


def test_run_reaper_session_manifest_writes_preload_wait(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from cubase2reaper.verify import reaper_runner as rr

    fake_exe = tmp_path / "reaper.exe"
    fake_exe.write_bytes(b"")
    rpp = tmp_path / "demo.rpp"
    rpp.write_text('<REAPER_PROJECT 0.1 "7.79"\n  RENDER_1X 0\n>\n', encoding="utf-8")

    captured: dict[str, object] = {}

    def fake_run(cmd, *, env=None, timeout_sec=300, window_mode="hidden"):
        captured["cmd"] = cmd
        captured["env"] = env or {}
        manifest = Path(captured["env"]["C2R_BATCH_MANIFEST"])
        captured["manifest_text"] = manifest.read_text(encoding="utf-8")
        return 0, "", False

    monkeypatch.setattr(rr, "_run_reaper_process", fake_run)
    rr.run_reaper_session(
        [
            {
                "rpp": rpp,
                "out_json": tmp_path / "a.json",
                "out_wav": tmp_path / "a.wav",
                "preload_wait_sec": 5.5,
            }
        ],
        reaper_exe=fake_exe,
    )
    cols = str(captured["manifest_text"]).strip().split("\t")
    assert len(cols) == 6
    assert cols[3] == "1"
    assert cols[5] == "5.500"


def test_run_reaper_process_rejects_invalid_window_mode() -> None:
    with pytest.raises(ValueError, match="Unsupported window_mode"):
        _run_reaper_process(["reaper.exe"], window_mode="bogus")
