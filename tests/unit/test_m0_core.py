"""Unit tests for M0 core modules: CPR container, MIDI diff, and audio diff."""

from __future__ import annotations

import struct
from pathlib import Path

import mido
import numpy as np
import pytest
import soundfile as sf

from cubase2reaper.cpr.container import (
    MIXER_NAME_ANCHOR,
    inspect_cpr,
    parse_named_record,
)
from cubase2reaper.verify.audio_diff import compare_audio
from cubase2reaper.verify.midi_diff import compare_midi


def _write_test_midi(path: Path, ppq: int = 480, note_shift: int = 0, extra_note: bool = False) -> None:
    mid = mido.MidiFile(ticks_per_beat=ppq)
    t0 = mido.MidiTrack()
    t0.append(mido.MetaMessage("set_tempo", tempo=500000, time=0))
    t0.append(mido.MetaMessage("time_signature", numerator=4, denominator=4, time=0))
    mid.tracks.append(t0)

    t1 = mido.MidiTrack()
    scale = ppq // 480
    t1.append(mido.Message("control_change", channel=0, control=64, value=127, time=0))
    t1.append(mido.Message("note_on", channel=0, note=60, velocity=100, time=max(0, note_shift)))
    t1.append(mido.Message("note_off", channel=0, note=60, velocity=0, time=480 * scale))
    if extra_note:
        t1.append(mido.Message("note_on", channel=0, note=64, velocity=90, time=0))
        t1.append(mido.Message("note_off", channel=0, note=64, velocity=0, time=240 * scale))
    mid.tracks.append(t1)
    mid.save(str(path))


def test_midi_diff_exact_across_ppq(tmp_path: Path) -> None:
    ref = tmp_path / "ref_480.mid"
    cand = tmp_path / "cand_960.mid"
    _write_test_midi(ref, ppq=480)
    _write_test_midi(cand, ppq=960)

    rep = compare_midi(ref, cand)
    assert rep.status == "PASS"
    assert rep.exact_hash_match is True
    assert rep.ref_sha256 == rep.cand_sha256
    assert rep.matched_notes == 1
    assert rep.mismatched_notes == 0


def test_midi_diff_warn_and_fail(tmp_path: Path) -> None:
    ref = tmp_path / "ref.mid"
    shifted = tmp_path / "shifted.mid"
    mismatch = tmp_path / "mismatch.mid"
    _write_test_midi(ref, ppq=480, note_shift=0)
    _write_test_midi(shifted, ppq=480, note_shift=1)
    _write_test_midi(mismatch, ppq=480, extra_note=True)

    rep_warn = compare_midi(ref, shifted, tick_tolerance=1)
    assert rep_warn.status == "WARN"
    assert rep_warn.exact_hash_match is False
    assert rep_warn.max_start_tick_delta == 1

    rep_fail = compare_midi(ref, mismatch)
    assert rep_fail.status == "FAIL"
    assert rep_fail.mismatched_notes == 1


def test_audio_diff_l1_exact_and_lag_detection(tmp_path: Path) -> None:
    sr = 48000
    t = np.arange(sr, dtype=np.float64) / sr
    sig = 0.3 * np.sin(2 * np.pi * 440.0 * t)
    stereo = np.stack([sig, sig * 0.8], axis=1)

    ref = tmp_path / "ref.wav"
    same = tmp_path / "same.wav"
    tiny_noise = tmp_path / "tiny.wav"
    lagged = tmp_path / "lagged.wav"

    sf.write(str(ref), stereo, sr, subtype="PCM_24")
    sf.write(str(same), stereo, sr, subtype="PCM_24")
    rng = np.random.default_rng(42)
    sf.write(str(tiny_noise), stereo + rng.normal(0.0, 1e-6, stereo.shape), sr, subtype="PCM_24")
    shifted = np.vstack([np.zeros((100, 2)), stereo[:-100]])
    sf.write(str(lagged), shifted, sr, subtype="PCM_24")

    rep_exact = compare_audio(ref, same, gate_level="L1")
    assert rep_exact.status == "PASS"
    assert rep_exact.exact_file_sha256_match is True
    assert rep_exact.exact_pcm_sha256_match is True
    assert rep_exact.estimated_lag_samples == 0

    rep_tiny = compare_audio(ref, tiny_noise, gate_level="L1")
    assert rep_tiny.status == "PASS"
    assert rep_tiny.null_residual_rms_dbfs < -80.0

    rep_lag = compare_audio(ref, lagged, gate_level="L1")
    assert rep_lag.status == "FAIL"
    assert rep_lag.estimated_lag_samples == 100


def test_cpr_synthetic_container_and_named_record(tmp_path: Path) -> None:
    def cstr(s: str) -> bytes:
        b = s.encode("utf-8") + b"\x00"
        return struct.pack(">I", len(b)) + b

    # Build a minimal valid RIFF/NUND with Version + Arrangement1
    ver_root = cstr("Version") + struct.pack(">I", len("PAppVersion")) + b"PAppVersion"
    ver_arch = b"\xff\xff\xff\xff" + cstr("PAppVersion") + b"\x00\x02Cubase\x00Version 12.0.70\x00WIN64\x00UTF-8\x00zh\x00"
    arr_root = cstr("Arrangement1") + struct.pack(">I", len("PArrangement")) + b"PArrangement"
    track_name = "\u94a2\u7434\u4e3b\u65cb\u5f8b"  # CJK UTF-8 round-trip fixture
    track_val = track_name.encode("utf-8") + b"\x00\xef\xbb\xbf"
    arr_arch = (
        b"\xff\xff\xff\xff" + cstr("MMidiPartEvent") + b"\x00\x01"
        + MIXER_NAME_ANCHOR + struct.pack(">I", len(track_val)) + track_val
    )

    body = (
        b"ROOT" + struct.pack(">I", len(ver_root)) + ver_root
        + b"ARCH" + struct.pack(">I", len(ver_arch)) + ver_arch
        + b"ROOT" + struct.pack(">I", len(arr_root)) + arr_root
        + b"ARCH" + struct.pack(">I", len(arr_arch)) + arr_arch
    )
    cpr_bytes = b"RIFF" + struct.pack(">I", len(body) + 4) + b"NUND" + body
    cpr_file = tmp_path / "synthetic.cpr"
    cpr_file.write_bytes(cpr_bytes)

    summary = inspect_cpr(cpr_file)
    assert summary.riff_magic == "RIFF"
    assert summary.form_type == "NUND"
    assert summary.app.app_name == "Cubase"
    assert summary.app.version == "12.0.70"
    assert summary.has_midi is True
    assert track_name in summary.detected_track_names

    # Also test parse_named_record directly on the anchor
    rec_bytes = MIXER_NAME_ANCHOR + struct.pack(">I", len(track_val)) + track_val
    (k, v), end_pos = parse_named_record(rec_bytes, 0)
    assert k == "Name"
    assert v == {"String": track_name}
    assert end_pos == len(rec_bytes)


def test_cpr_invalid_header(tmp_path: Path) -> None:
    bad = tmp_path / "bad.cpr"
    bad.write_bytes(b"NOTACPRFILE12345")
    with pytest.raises(ValueError, match="Unsupported .cpr container header"):
        inspect_cpr(bad)
