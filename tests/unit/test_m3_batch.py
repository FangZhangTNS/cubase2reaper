"""Unit tests for M3 offline batch conversion, skip-existing, mirror tree, and error isolation."""

from __future__ import annotations

import json
import struct
from pathlib import Path

from cubase2reaper.batch import batch_convert


def _make_minimal_cpr(path: Path, track_name: str = "Piano") -> None:
    def cstr_z(s: str) -> bytes:
        b = s.encode("utf-8") + b"\x00"
        return struct.pack(">I", len(b)) + b

    def cstr_bom(s: str) -> bytes:
        b = s.encode("utf-8") + b"\x00\xef\xbb\xbf"
        return struct.pack(">I", len(b)) + b

    def cls_node(name: str, ver: int, body: bytes) -> bytes:
        return b"\xff\xff\xff\xff" + cstr_z(name) + struct.pack(">HI", ver, len(body)) + body

    note_ev = (
        bytes([0x90])
        + struct.pack(">d", 0.0)
        + bytes([0x00, 60, 100])
        + b"\x00\x00\x00\x00"
        + struct.pack(">H", 0)
        + struct.pack(">d", 480.0)
        + b"\x00" * 16
        + bytes([64])
    )
    mp_body = cstr_bom("Part1") + b"\x00" * 12 + struct.pack(">I", 1) + bytes([0]) + note_ev
    pe_body = b"\x00\x00" + struct.pack(">ddd", 0.0, 960.0, 0.0) + cls_node("MMidiPart", 2, mp_body)
    list_body = cstr_bom(track_name) + cls_node("MMidiPartEvent", 2, pe_body)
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
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"RIFF" + struct.pack(">I", len(body) + 4) + b"NUND" + body)


def test_batch_mirror_skip_and_error_isolation(tmp_path: Path) -> None:
    in_dir = tmp_path / "in"
    out_dir = tmp_path / "out"
    _make_minimal_cpr(in_dir / "a" / "song1.cpr", "TrackA")
    _make_minimal_cpr(in_dir / "b" / "song2.cpr", "TrackB")
    corrupt = in_dir / "bad.cpr"
    corrupt.parent.mkdir(parents=True, exist_ok=True)
    corrupt.write_bytes(b"CORRUPT_HEADER")

    # First pass: converts 2 valid files, isolates 1 corrupt file, writes mirror tree + summaries
    s1 = batch_convert(in_dir, output_dir=out_dir, jobs=1, vst_cache=None)
    assert s1["total_files"] == 3
    assert s1["ok_count"] == 2
    assert s1["error_count"] == 1
    assert s1["totals"]["midi_notes"] == 2
    assert (out_dir / "a" / "song1.rpp").is_file()
    assert (out_dir / "a" / "song1.report.json").is_file()
    assert (out_dir / "b" / "song2.rpp").is_file()
    assert (out_dir / "batch_summary.json").is_file()
    assert (out_dir / "batch_summary.md").is_file()

    # Second pass with skip_existing=True skips both already-converted projects
    s2 = batch_convert(in_dir, output_dir=out_dir, skip_existing=True, jobs=1, vst_cache=None)
    assert s2["skipped_count"] == 2
    assert s2["ok_count"] == 0
    assert s2["error_count"] == 1

    # Dry run does not write into a fresh output directory
    dry_out = tmp_path / "dry_out"
    s3 = batch_convert(in_dir / "a", output_dir=dry_out, jobs=1, dry_run=True, vst_cache=None)
    assert s3["ok_count"] == 1
    assert not dry_out.exists()


def test_rif2_64bit_empty_part_name_and_sysex(tmp_path: Path) -> None:
    """Verify 64-bit RIF2 container, empty MIDI part name (len=0), and 0xF0 SysEx skipping."""
    from cubase2reaper.cpr.parser import parse_cpr

    def cstr_z(s: str) -> bytes:
        b = s.encode("utf-8") + b"\x00"
        return struct.pack(">I", len(b)) + b

    def cls_node64(name: str, ver: int, body: bytes) -> bytes:
        return b"\xff\xff\xff\xff\xff\xff\xff\xff" + cstr_z(name) + struct.pack(">HQ", ver, len(body)) + body

    sysex_ev = (
        bytes([0xF0])
        + struct.pack(">d", 0.0)
        + bytes([0xF0, 0, 0])
        + b"\x00\x00\x00\x00"
        + struct.pack(">H", 0)
        + struct.pack(">II", 6, 6)
        + b"\xf0\x7e\x7f\x09\x01\xf7"
    )
    note_ev = (
        bytes([0x90])
        + struct.pack(">d", 480.0)
        + bytes([0x00, 62, 88])
        + b"\x00\x00\x00\x00"
        + struct.pack(">H", 0)
        + struct.pack(">d", 240.0)
        + b"\x00" * 16
        + bytes([64])
    )
    # Empty part name (u32 len = 0) + 64-bit RIF2 20-byte header pad (u32 + u64 + u64)
    mp_body = struct.pack(">I", 0) + b"\x00" * 20 + struct.pack(">I", 2) + bytes([0]) + sysex_ev + note_ev
    pe_body = b"\x00\x00" + struct.pack(">ddd", 0.0, 1920.0, 0.0) + cls_node64("MMidiPart", 2, mp_body)
    list_body = cstr_z("Rif2Track") + cls_node64("MMidiPartEvent", 2, pe_body)
    inst_ev = cls_node64("MInstrumentTrackEvent", 3, cls_node64("MListNode", 0, list_body))
    tempo_ev = cls_node64("MTempoTrackEvent", 2, struct.pack(">Ifd", 1, 0.5, 0.0) + b"\x00" * 8)
    sig_ev = cls_node64("MSignatureTrackEvent", 3, struct.pack(">IIHH", 1, 0, 4, 4))
    tlist = cls_node64("MTrackList", 0, tempo_ev + sig_ev + inst_ev)
    arr_arch = cls_node64("PArrangement", 3, tlist)

    ver_root = cstr_z("Version") + struct.pack(">I", len("PAppVersion")) + b"PAppVersion"
    ver_arch = cls_node64("PAppVersion", 2, b"Cubase\x00Version 14.0.10\x00WIN64\x00UTF-8\x00")
    arr_root = cstr_z("Arrangement1") + struct.pack(">I", len("PArrangement")) + b"PArrangement"
    body = (
        b"ROOT" + struct.pack(">Q", len(ver_root)) + ver_root
        + b"ARCH" + struct.pack(">Q", len(ver_arch)) + ver_arch
        + b"ROOT" + struct.pack(">Q", len(arr_root)) + arr_root
        + b"ARCH" + struct.pack(">Q", len(arr_arch)) + arr_arch
    )
    cpr = tmp_path / "rif2_test.cpr"
    cpr.write_bytes(b"RIF2" + struct.pack(">Q", len(body) + 4) + b"NUND" + body)

    proj = parse_cpr(cpr)
    assert proj.warnings == []
    assert proj.cubase_version == "Cubase 14.0.10"
    assert len(proj.tracks) == 1
    assert len(proj.tracks[0].midi_parts[0].notes) == 1
    assert proj.tracks[0].midi_parts[0].notes[0].pitch == 62
