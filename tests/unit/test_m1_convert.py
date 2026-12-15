"""Unit & regression tests for M1 offline .cpr -> IR -> .rpp conversion."""

from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest

from cubase2reaper.cpr.parser import parse_cpr
from cubase2reaper.ir.model import (
    AudioClipRef,
    AudioEvent,
    Marker,
    MidiCC,
    MidiNote,
    MidiPart,
    MidiPitchBend,
    MidiProgramChange,
    ProjectIR,
    TempoPoint,
    TimeSigPoint,
    Track,
)
from cubase2reaper.report.writer import build_conversion_report, write_conversion_reports
from cubase2reaper.rpp.emitter import emit_rpp, export_ir_to_midi, write_rpp
from cubase2reaper.verify.midi_diff import canonicalize_midi, compare_midi


def test_tempo_map_tick_to_seconds() -> None:
    # 0..480 ticks at 120 BPM = 0.5s; 480..960 ticks at 60 BPM = 1.0s => total 1.5s
    proj = ProjectIR(
        name="tempo_test",
        source_path="tempo.cpr",
        ppq=480,
        tempos=[TempoPoint(tick=0.0, bpm=120.0), TempoPoint(tick=480.0, bpm=60.0)],
    )
    assert proj.tick_to_seconds(0.0) == pytest.approx(0.0)
    assert proj.tick_to_seconds(480.0) == pytest.approx(0.5)
    assert proj.tick_to_seconds(960.0) == pytest.approx(1.5)


def test_emit_rpp_and_reports_utf8_folders_midi_audio(tmp_path: Path) -> None:
    wav_file = tmp_path / "vocal.wav"
    wav_file.write_bytes(b"RIFF")  # placeholder for path existence check

    proj_name = "utf8_project_\u30c6\u30b9\u30c8"
    marker_name = "\u526f\u6b4c"
    folder_name = "\u94a2\u7434\u7ec4"
    inst_name = "Pianoteq 9 \u4e3b\u594f"
    vocal_name = "\u4eba\u58f0"

    proj = ProjectIR(
        name=proj_name,
        source_path=str(tmp_path / f"{proj_name}.cpr"),
        cubase_version="Cubase 12.0.70",
        sample_rate=48000,
        ppq=480,
        tempos=[TempoPoint(tick=0.0, bpm=120.0), TempoPoint(tick=1920.0, bpm=150.0)],
        time_sigs=[TimeSigPoint(tick=0.0, numerator=4, denominator=4)],
        markers=[Marker(tick=480.0, name=marker_name)],
        tracks=[
            Track(name=folder_name, kind="folder", folder_depth=1),
            Track(
                name=inst_name,
                kind="instrument",
                folder_depth=-1,
                volume_db=-3.0,
                pan=0.25,
                solo=True,
                midi_parts=[
                    MidiPart(
                        name="MIDI",
                        start_tick=0.0,
                        length_ticks=1920.0,
                        notes=[
                            MidiNote(start_tick=0.0, duration_ticks=480.0, channel=0, pitch=60, velocity=100),
                            MidiNote(start_tick=480.0, duration_ticks=480.0, channel=0, pitch=64, velocity=95),
                        ],
                        ccs=[MidiCC(tick=0.0, channel=0, controller=64, value=127)],
                        pitch_bends=[MidiPitchBend(tick=240.0, channel=0, value=1024)],
                        program_changes=[MidiProgramChange(tick=0.0, channel=0, program=1)],
                    )
                ],
                plugins=["Pianoteq 9"],
            ),
            Track(
                name=vocal_name,
                kind="audio",
                audio_events=[
                    AudioEvent(
                        name="vocal_take1",
                        start_tick=480.0,
                        length_frames=96000.0,
                        src_offset_frames=4800.0,
                        linear_gain=0.8,
                        fade_in_sec=0.01,
                        fade_out_sec=0.02,
                        clip=AudioClipRef(name="vocal", file_path=str(wav_file), sample_rate=48000.0),
                    )
                ],
            ),
        ],
    )

    rpp_path = write_rpp(proj, tmp_path / "out.rpp")
    rpp_txt = rpp_path.read_text(encoding="utf-8")
    assert '<REAPER_PROJECT 0.1' in rpp_txt
    assert f'NAME "{folder_name}"' in rpp_txt
    assert "ISBUS 1 1" in rpp_txt
    assert "ISBUS 2 -1" in rpp_txt
    assert "<TEMPOENVEX" in rpp_txt
    assert f'MARKER 1 0.500000000 "{marker_name}"' in rpp_txt
    assert "HASDATA 1 960 QN" in rpp_txt
    assert "<SOURCE WAVE" in rpp_txt
    assert "SOFFS 0.100000000" in rpp_txt

    jpath, mpath = write_conversion_reports(proj, rpp_path)
    rep = json.loads(jpath.read_text(encoding="utf-8"))
    assert rep["track_count"] == 3
    assert rep["total_midi_notes"] == 2
    assert rep["total_midi_cc"] == 1
    assert rep["total_audio_events"] == 1
    assert rep["missing_audio_files"] == []
    assert inst_name in mpath.read_text(encoding="utf-8")

    # Export IR to SMF and verify canonical events
    mid_path = export_ir_to_midi(proj, tmp_path / "out.mid")
    canon = canonicalize_midi(mid_path)
    assert len(canon.notes) == 2
    assert len(canon.control_changes) == 1
    assert len(canon.pitch_bends) == 1
    assert len(canon.program_changes) == 1
    assert len(canon.tempo_events) == 2


def test_synthetic_cpr_midi_ptype2_roundtrip(tmp_path: Path) -> None:
    """Verify binary CPR parsing including MMidiPart with ptype=2 curve object & embedded 0x00 event."""
    def cstr_z(s: str) -> bytes:
        b = s.encode("utf-8") + b"\x00"
        return struct.pack(">I", len(b)) + b

    def cstr_bom(s: str) -> bytes:
        b = s.encode("utf-8") + b"\x00\xef\xbb\xbf"
        return struct.pack(">I", len(b)) + b

    def cls_node(name: str, ver: int, body: bytes) -> bytes:
        return b"\xff\xff\xff\xff" + cstr_z(name) + struct.pack(">HI", ver, len(body)) + body

    # Build one CC event with a ptype=2 curve object + one Note event
    cc_ev = (
        bytes([0xB0])
        + struct.pack(">d", 0.0)
        + bytes([0x00, 64, 127])
        + b"\x00\x00\x00\x00"
        + struct.pack(">H", 1)
        + b"bOuc"
        + struct.pack(">H", 2)
        + cls_node("MParamEventCurveRationalBezier", 0, b"\x00" * 12)
    )
    note_ev = (
        bytes([0x90])
        + struct.pack(">d", 480.0)
        + bytes([0x00, 60, 100])
        + b"\x00\x00\x00\x00"
        + struct.pack(">H", 1)
        + b"GLFX"
        + struct.pack(">HQ", 1, 0)
        + struct.pack(">d", 240.0)
        + b"\x00" * 16
        + bytes([64])
    )
    mp_body = cstr_bom("TestPart") + b"\x00" * 12 + struct.pack(">I", 2) + bytes([0]) + cc_ev + note_ev
    pe_body = b"\x00\x00" + struct.pack(">ddd", 0.0, 1920.0, 0.0) + cls_node("MMidiPart", 2, mp_body)
    list_body = cstr_bom("PianoTrack") + cls_node("MMidiPartEvent", 2, pe_body)
    inst_ev = cls_node("MInstrumentTrackEvent", 3, cls_node("MListNode", 0, list_body))
    tempo_ev = cls_node("MTempoTrackEvent", 2, struct.pack(">Ifd", 1, 0.5, 0.0) + b"\x00" * 8)
    sig_ev = cls_node("MSignatureTrackEvent", 3, struct.pack(">IIHH", 1, 0, 4, 4))
    tlist = cls_node("MTrackList", 0, tempo_ev + sig_ev + inst_ev)
    arr_arch = cls_node("PArrangement", 3, tlist)

    ver_root = cstr_z("Version") + struct.pack(">I", len("PAppVersion")) + b"PAppVersion"
    ver_arch = cls_node("PAppVersion", 2, b"Cubase\x00Version 12.0.70\x00WIN64\x00UTF-8\x00")
    arr_root = cstr_z("Arrangement1") + struct.pack(">I", len("PArrangement")) + b"PArrangement"
    body = (
        b"ROOT" + struct.pack(">I", len(ver_root)) + ver_root
        + b"ARCH" + struct.pack(">I", len(ver_arch)) + ver_arch
        + b"ROOT" + struct.pack(">I", len(arr_root)) + arr_root
        + b"ARCH" + struct.pack(">I", len(arr_arch)) + arr_arch
    )
    cpr_file = tmp_path / "synth_midi.cpr"
    cpr_file.write_bytes(b"RIFF" + struct.pack(">I", len(body) + 4) + b"NUND" + body)

    proj = parse_cpr(cpr_file)
    assert proj.warnings == []
    assert proj.tempos[0].bpm == pytest.approx(120.0, abs=1e-3)
    assert len(proj.tracks) == 1
    assert proj.tracks[0].name == "PianoTrack"
    assert len(proj.tracks[0].midi_parts) == 1
    part = proj.tracks[0].midi_parts[0]
    assert len(part.notes) == 1
    assert part.notes[0].pitch == 60
    assert part.notes[0].start_tick == pytest.approx(480.0)
    assert part.notes[0].duration_ticks == pytest.approx(240.0)
    assert len(part.ccs) == 1
    assert part.ccs[0].controller == 64
    assert part.ccs[0].value == 127


def test_local_golden_exact_midi_sha256(tmp_path: Path) -> None:
    """Optional local regression: verify golden fixture matches Cubase export by exact SHA-256."""
    import yaml

    cfg_path = Path(__file__).resolve().parents[1] / "fixtures.local.yaml"
    if not cfg_path.is_file():
        pytest.skip("Local fixtures.local.yaml not present")
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    item = next((f for f in (cfg.get("fixtures") or []) if f.get("id") == "golden_midi_exact"), None)
    if not item:
        pytest.skip("golden_midi_exact not configured in fixtures.local.yaml")

    cpr = Path(item["cpr"])
    ref_mid = Path(item["ref_mid"])
    if not (cpr.is_file() and ref_mid.is_file()):
        pytest.skip("Local golden CPR fixture files not present")

    proj = parse_cpr(cpr)
    assert proj.warnings == []
    from copy import copy

    sub = copy(proj)
    track_indices = item.get("track_indices") or [0]
    sub.tracks = [proj.tracks[i] for i in track_indices]
    # Cubase exports MIDI relative to the Left Locator
    shift = float(item.get("shift_ticks", -sub.tracks[0].midi_parts[0].start_tick if sub.tracks and sub.tracks[0].midi_parts else 0.0))
    cand_mid = export_ir_to_midi(sub, tmp_path / "golden.mid", trim_overlaps=True, shift_ticks=shift)
    rep = compare_midi(ref_mid, cand_mid)
    assert rep.status == "PASS"
    assert rep.exact_hash_match is True
    assert rep.matched_notes == item.get("expected_notes", rep.matched_notes)
