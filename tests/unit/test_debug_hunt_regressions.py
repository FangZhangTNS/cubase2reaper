"""Regression tests locking down all 10 bugs uncovered during free-hunting debug audit."""

from __future__ import annotations

import math
import struct
from pathlib import Path

import mido
import numpy as np
import pytest
import soundfile as sf

from cubase2reaper.cpr.container import parse_named_record
from cubase2reaper.cpr.parser import _extract_plugins_from_blob, parse_cpr
from cubase2reaper.ir.model import (
    AutomationLane,
    AutomationPoint,
    MidiNote,
    MidiPart,
    ProjectIR,
    TempoPoint,
    TimeSigPoint,
    Track,
)
from cubase2reaper.rpp.emitter import emit_rpp, export_ir_to_midi
from cubase2reaper.rpp.vst_catalog import VstCatalog
from cubase2reaper.verify.audio_diff import compare_audio
from cubase2reaper.verify.midi_diff import compare_midi


def test_parse_named_record_truncated_raises_value_error_not_struct_error() -> None:
    """Truncated buffers or implausible array counts must raise ValueError, never raw struct.error."""
    cases = [
        b"\x00\x00\x00\x05Send\x00\x00\x01\x00\x00",  # truncated i64
        b"\x00\x00\x00\x04Val\x00\x00\x04\x00\x00\x00",  # truncated f64
        b"\x00\x00\x00\x04Obj\x00\x00\x02\x00",  # truncated container subtype
        b"\x00\x00\x00\x04Arr\x00\x00\x02\x00\x02\x00\x01\x00\x00",  # truncated i64 array
        b"\x00\x00\x00\x04Blb\x00\x00\x02\x00\x07\x00\x00\x01\x00\xaa\xbb",  # truncated raw blob
    ]
    for buf in cases:
        with pytest.raises(ValueError):
            parse_named_record(buf, 0)


def test_multi_time_signature_parse_and_rpp_tempoenvex_emission(tmp_path: Path) -> None:
    """Parse multiple 16-byte time-sig entries (tick units, not bars) and emit REAPER TEMPOENVEX time-sig codes."""
    def cstr_z(s: str) -> bytes:
        b = s.encode("utf-8") + b"\x00"
        return struct.pack(">I", len(b)) + b

    def cls_node(name: str, ver: int, body: bytes) -> bytes:
        return b"\xff\xff\xff\xff" + cstr_z(name) + struct.pack(">HI", ver, len(body)) + body

    # 3 time-signature entries at 16-byte stride: 4/4 @ 0, 2/4 @ 193920, 4/4 @ 194880
    sig_body = (
        struct.pack(">I", 3)
        + struct.pack(">IHHQ", 0, 4, 4, 8)
        + struct.pack(">IHHQ", 193920, 2, 4, 0)
        + struct.pack(">IHHQ", 194880, 4, 4, 0)
    )
    tempo_ev = cls_node("MTempoTrackEvent", 2, struct.pack(">Ifd", 1, 0.5, 0.0) + b"\x00" * 8)
    sig_ev = cls_node("MSignatureTrackEvent", 3, sig_body)
    tlist = cls_node("MTrackList", 0, tempo_ev + sig_ev)
    arr_arch = cls_node("PArrangement", 3, tlist)
    ver_root = cstr_z("Version") + struct.pack(">I", len("PAppVersion")) + b"PAppVersion"
    ver_arch = cls_node("PAppVersion", 2, b"Cubase\x00Version 13.0.0\x00WIN64\x00UTF-8\x00")
    arr_root = cstr_z("Arrangement1") + struct.pack(">I", len("PArrangement")) + b"PArrangement"
    body = (
        b"ROOT" + struct.pack(">I", len(ver_root)) + ver_root
        + b"ARCH" + struct.pack(">I", len(ver_arch)) + ver_arch
        + b"ROOT" + struct.pack(">I", len(arr_root)) + arr_root
        + b"ARCH" + struct.pack(">I", len(arr_arch)) + arr_arch
    )
    cpr = tmp_path / "multisig.cpr"
    cpr.write_bytes(b"RIFF" + struct.pack(">I", len(body) + 4) + b"NUND" + body)

    proj = parse_cpr(cpr)
    assert [(s.tick, s.numerator, s.denominator) for s in proj.time_sigs] == [
        (0.0, 4, 4),
        (193920.0, 2, 4),
        (194880.0, 4, 4),
    ]
    rpp = emit_rpp(proj, include_vst_state=False)
    assert "<TEMPOENVEX" in rpp
    # (4 << 16) | 2 = 262146 (2/4), (4 << 16) | 4 = 262148 (4/4)
    assert f" {(4 << 16) | 2} 0 1" in rpp
    assert f" {(4 << 16) | 4} 0 1" in rpp


def test_duplicate_fixed_size_vst3_different_states_preserved() -> None:
    """Two instances of same VST3 with same state length but different bytes must both be preserved; identical mirrors deduplicated."""
    def cstr_z(s: str) -> bytes:
        b = s.encode("utf-8") + b"\x00"
        return struct.pack(">I", len(b)) + b

    def rec_str(k: str, v: str) -> bytes:
        b = v.encode("utf-8") + b"\x00\xef\xbb\xbf"
        return cstr_z(k) + b"\x00\x08" + struct.pack(">I", len(b)) + b

    def rec_dict(k: str, entries: list[bytes]) -> bytes:
        return cstr_z(k) + b"\x00\x02\x00\x06" + struct.pack(">I", len(entries)) + b"".join(entries)

    guid = "79F415E3C8E74807AD5DA3CF7024F618"

    def make_plug(state: bytes) -> bytes:
        return (
            rec_dict("Plugin UID", [rec_str("GUID", guid)])
            + rec_str("Original Plugin Name", "Pro-C 2")
            + b"audioComponent\x00\x00\x02\x00\x07" + struct.pack(">I", len(state)) + state
        )

    seg = make_plug(b"A" * 64) + make_plug(b"B" * 64) + make_plug(b"A" * 64)
    plugs = _extract_plugins_from_blob(seg, track_is_instrument=False)
    assert len(plugs) == 2
    assert plugs[0].component_state == b"A" * 64
    assert plugs[1].component_state == b"B" * 64


def test_audio_diff_rejects_channel_drop_and_truncation(tmp_path: Path) -> None:
    """Missing channel or severe truncation must FAIL L1 and never report exact_pcm_sha256_match=True."""
    sr = 48000
    t = np.linspace(0.0, 1.0, sr, endpoint=False)
    stereo = np.column_stack([0.5 * np.sin(2 * np.pi * 440 * t), 0.5 * np.sin(2 * np.pi * 880 * t)])
    ref_wav = tmp_path / "ref.wav"
    mono_wav = tmp_path / "mono_L.wav"
    trunc_wav = tmp_path / "trunc_10ms.wav"
    sf.write(str(ref_wav), stereo, sr, subtype="PCM_24")
    sf.write(str(mono_wav), stereo[:, :1], sr, subtype="PCM_24")
    sf.write(str(trunc_wav), stereo[:480, :], sr, subtype="PCM_24")

    rep_mono = compare_audio(ref_wav, mono_wav, gate_level="L1")
    assert rep_mono.status == "FAIL"
    assert rep_mono.exact_pcm_sha256_match is False

    rep_trunc = compare_audio(ref_wav, trunc_wav, gate_level="L1")
    assert rep_trunc.status == "FAIL"
    assert rep_trunc.exact_pcm_sha256_match is False


def test_midi_diff_checks_cc_pb_pc_values_and_tolerates_chord_jitter(tmp_path: Path) -> None:
    """compare_midi must catch mutated CC/PB/PC values while tolerating ±1 tick chord order swaps."""
    def write_mid(path: Path, notes: list[tuple[int, int, int]], cc_val: int = 127, pb_val: int = 1000, pc_val: int = 5) -> None:
        mf = mido.MidiFile(ticks_per_beat=480)
        t0 = mido.MidiTrack()
        t0.append(mido.MetaMessage("set_tempo", tempo=500000, time=0))
        t0.append(mido.MetaMessage("time_signature", numerator=4, denominator=4, time=0))
        mf.tracks.append(t0)
        t1 = mido.MidiTrack()
        evs: list[tuple[int, int, mido.Message]] = [
            (0, 0, mido.Message("control_change", channel=0, control=64, value=cc_val, time=0)),
            (100, 0, mido.Message("pitchwheel", channel=0, pitch=pb_val, time=0)),
            (0, 0, mido.Message("program_change", channel=0, program=pc_val, time=0)),
        ]
        for st, pitch, dur in notes:
            evs.append((st, 2, mido.Message("note_on", channel=0, note=pitch, velocity=100, time=0)))
            evs.append((st + dur, 1, mido.Message("note_off", channel=0, note=pitch, velocity=0, time=0)))
        evs.sort(key=lambda x: (x[0], x[1]))
        last = 0
        for tk, _, msg in evs:
            t1.append(msg.copy(time=tk - last))
            last = tk
        mf.tracks.append(t1)
        mf.save(str(path))

    ref = tmp_path / "ref.mid"
    jitter = tmp_path / "jitter.mid"
    bad_cc = tmp_path / "bad_cc.mid"
    bad_pc = tmp_path / "bad_pc.mid"

    write_mid(ref, [(480, 60, 240), (480, 64, 240)])
    # E4 arrives 1 tick early (479), swapping chronological order relative to C4@480
    write_mid(jitter, [(480, 60, 240), (479, 64, 240)])
    write_mid(bad_cc, [(480, 60, 240), (480, 64, 240)], cc_val=0)
    write_mid(bad_pc, [(480, 60, 240), (480, 64, 240)], pc_val=9)

    assert compare_midi(ref, jitter, tick_tolerance=1).status == "WARN"
    assert compare_midi(ref, bad_cc, tick_tolerance=1).status == "FAIL"
    assert compare_midi(ref, bad_pc, tick_tolerance=1).status == "FAIL"


def test_zero_duration_and_same_tick_notes_never_emit_note_off_before_note_on(tmp_path: Path) -> None:
    """Zero-duration or duplicate-start same-pitch notes must never emit note_off prior to note_on."""
    proj = ProjectIR(
        name="stuck_guard",
        source_path="stuck.cpr",
        tempos=[TempoPoint(tick=0.0, bpm=120.0)],
        tracks=[
            Track(
                name="Synth",
                kind="instrument",
                midi_parts=[
                    MidiPart(
                        name="P1",
                        start_tick=0.0,
                        length_ticks=960.0,
                        notes=[
                            MidiNote(start_tick=0.0, duration_ticks=0.0, channel=0, pitch=60, velocity=100),
                            MidiNote(start_tick=480.0, duration_ticks=120.0, channel=0, pitch=64, velocity=90),
                            MidiNote(start_tick=480.0, duration_ticks=240.0, channel=0, pitch=64, velocity=100),
                        ],
                    )
                ],
            )
        ],
    )
    mid_path = export_ir_to_midi(proj, tmp_path / "out.mid", trim_overlaps=True)
    mf = mido.MidiFile(str(mid_path))
    active: dict[int, int] = {}
    for msg in mf.tracks[1]:
        if msg.type == "note_on" and msg.velocity > 0:
            active[msg.note] = active.get(msg.note, 0) + 1
        elif msg.type == "note_off" or (msg.type == "note_on" and msg.velocity == 0):
            assert active.get(msg.note, 0) > 0, f"note_off emitted before note_on for pitch {msg.note}"
            active[msg.note] -= 1
    assert all(v == 0 for v in active.values()), f"Stuck notes left active: {active}"


def test_linear_tempo_ramp_logarithmic_integration_and_negative_auto_clamp() -> None:
    """Verify logarithmic time integration for TempoPoint.linear=True and non-negative volume automation."""
    proj = ProjectIR(
        name="ramp",
        source_path="ramp.cpr",
        ppq=480,
        tempos=[
            TempoPoint(tick=0.0, bpm=120.0, linear=True),
            TempoPoint(tick=480.0, bpm=240.0, linear=False),
        ],
        tracks=[
            Track(
                name="T1",
                kind="audio",
                automations=[
                    AutomationLane(param_type="volume", points=[AutomationPoint(tick=0.0, value=-0.5)]),
                ],
            )
        ],
    )
    expected_full = (60.0 * 480.0 / (480.0 * (240.0 - 120.0))) * math.log(240.0 / 120.0)
    assert proj.tick_to_seconds(480.0) == pytest.approx(expected_full, rel=1e-6)
    # Midpoint tick=240 has linear BPM=180
    expected_mid = (60.0 * 240.0 / (480.0 * (180.0 - 120.0))) * math.log(180.0 / 120.0)
    assert proj.tick_to_seconds(240.0) == pytest.approx(expected_mid, rel=1e-6)

    rpp = emit_rpp(proj, include_vst_state=False)
    assert "PT 0.000000000 0.000000 0" in rpp


def test_vst_catalog_explicit_ini_priority_and_compat_uid_redirect(tmp_path: Path) -> None:
    """First-loaded user vst_ini must not be overwritten by subsequent ini; Steinberg compatUID redirects to active CID."""
    user_ini = tmp_path / "portable.ini"
    sys_ini = tmp_path / "appdata.ini"
    guid = "565354507439717069616E6F74657120"
    user_ini.write_text(f"Pianoteq_User.vst3=0001,111111{{{guid},Pianoteq 9 (Modartt)!!!VSTi\n", encoding="utf-8")
    sys_ini.write_text(f"Pianoteq_Sys.vst3=0002,222222{{{guid},Pianoteq 9 (Modartt)!!!VSTi\n", encoding="utf-8")

    xml = tmp_path / "vst3plugins.xml"
    xml.write_text(
        "<vst3plugins><plugin><path>C:/VST3/NewSynth.vst3</path><vendor>Vendor</vendor>"
        "<class><cid>AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA</cid><category>Audio Module Class</category>"
        "<name>NewSynth</name><subCategories>Instrument</subCategories>"
        "<compatibility><compatUID>BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB</compatUID></compatibility>"
        "</class></plugin></vst3plugins>",
        encoding="utf-8",
    )

    cat = VstCatalog()
    cat.load_reaper_vst_ini(user_ini)
    cat.load_reaper_vst_ini(sys_ini)
    cat.load_steinberg_vst3_xml(xml)

    hit = cat.resolve(guid, "Pianoteq 9")
    assert hit.dll_name == "Pianoteq_User.vst3"
    assert hit.fourid == 111111

    compat_hit = cat.resolve("BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB", "OldSynth")
    assert compat_hit.guid == "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"


def test_r2_multi_tempo_22byte_layout_and_reaper_ramp_alignment(tmp_path: Path) -> None:
    """Verify 22-byte MTempoTrackEvent (>fddH: spb, t_sec, tick, curve) and REAPER linear-in-time TEMPOENVEX."""
    def cstr_z(s: str) -> bytes:
        b = s.encode("utf-8") + b"\x00"
        return struct.pack(">I", len(b)) + b

    def cls_node(name: str, ver: int, body: bytes) -> bytes:
        return b"\xff\xff\xff\xff" + cstr_z(name) + struct.pack(">HI", ver, len(body)) + body

    # 3 tempo points: 120 BPM @ tick 0 (ramp curve=1), 240 BPM @ tick 480 (step curve=0), 80 BPM @ tick 960 (step)
    t1_sec = (60.0 * 480.0 / (480.0 * 120.0)) * math.log(240.0 / 120.0)
    t2_sec = t1_sec + 0.25
    tempo_body = (
        struct.pack(">I", 3)
        + struct.pack(">fddH", 0.5, 0.0, 0.0, 1)
        + struct.pack(">fddH", 0.25, t1_sec, 480.0, 0)
        + struct.pack(">fddH", 0.75, t2_sec, 960.0, 0)
    )
    tempo_ev = cls_node("MTempoTrackEvent", 2, tempo_body)
    sig_ev = cls_node("MSignatureTrackEvent", 3, struct.pack(">IIHHQ", 1, 0, 4, 4, 0))
    tlist = cls_node("MTrackList", 0, tempo_ev + sig_ev)
    arr_arch = cls_node("PArrangement", 3, tlist)
    ver_root = cstr_z("Version") + struct.pack(">I", len("PAppVersion")) + b"PAppVersion"
    ver_arch = cls_node("PAppVersion", 2, b"Cubase\x00Version 13.0.40\x00WIN64\x00UTF-8\x00")
    arr_root = cstr_z("Arrangement1") + struct.pack(">I", len("PArrangement")) + b"PArrangement"
    body = (
        b"ROOT" + struct.pack(">I", len(ver_root)) + ver_root
        + b"ARCH" + struct.pack(">I", len(ver_arch)) + ver_arch
        + b"ROOT" + struct.pack(">I", len(arr_root)) + arr_root
        + b"ARCH" + struct.pack(">I", len(arr_arch)) + arr_arch
    )
    cpr = tmp_path / "multitempo.cpr"
    cpr.write_bytes(b"RIFF" + struct.pack(">I", len(body) + 4) + b"NUND" + body)

    proj = parse_cpr(cpr)
    assert len(proj.tempos) == 3
    assert [(round(t.tick, 2), round(t.bpm, 2), t.linear) for t in proj.tempos] == [
        (0.0, 120.0, True),
        (480.0, 240.0, False),
        (960.0, 80.0, False),
    ]
    # REAPER linear tempo ramp (120->240 over 1 beat) uses average BPM 180 => 1/3 sec = 0.333333333s
    rpp = emit_rpp(proj, include_vst_state=False)
    assert "PT 0.333333333 240.000000 1" in rpp
    assert "PT 0.583333333 80.000000 1" in rpp


def test_r2_panenv2_and_muteenv_inverted_polarity_and_square_shape() -> None:
    """REAPER <PANENV2> uses +1=Left/-1=Right; <MUTEENV> uses 0=Muted/1=Unmuted with square shape 1."""
    proj = ProjectIR(
        name="env_polarity",
        source_path="env.cpr",
        tempos=[TempoPoint(0.0, 120.0)],
        tracks=[
            Track(
                name="EnvTrack",
                kind="audio",
                automations=[
                    AutomationLane(
                        param_type="pan",
                        points=[
                            AutomationPoint(tick=0.0, value=0.0),   # Cubase Hard Left -> REAPER +1.0
                            AutomationPoint(tick=480.0, value=0.5), # Center -> 0.0
                            AutomationPoint(tick=960.0, value=1.0), # Cubase Hard Right -> REAPER -1.0
                        ],
                    ),
                    AutomationLane(
                        param_type="mute",
                        points=[
                            AutomationPoint(tick=0.0, value=1.0),   # Cubase Muted -> REAPER 0.0 (shape 1)
                            AutomationPoint(tick=480.0, value=0.0), # Cubase Unmuted -> REAPER 1.0 (shape 1)
                        ],
                    ),
                ],
            )
        ],
    )
    rpp = emit_rpp(proj, include_vst_state=False)
    assert "PT 0.000000000 1.000000 0" in rpp
    assert "PT 0.500000000 0.000000 0" in rpp
    assert "PT 1.000000000 -1.000000 0" in rpp
    assert "DEFSHAPE 1 -1 -1" in rpp
    assert "PT 0.000000000 0.000000 1" in rpp
    assert "PT 0.500000000 1.000000 1" in rpp


def test_r2_devices_master_bus_stops_at_output_channel_and_binary_auto_ids(tmp_path: Path) -> None:
    """Devices Stereo Out scan must not leak subsequent VSTi rack plugins; binary 0x0401/0x0403 auto lanes decoded."""
    def cstr_z(s: str) -> bytes:
        b = s.encode("utf-8") + b"\x00"
        return struct.pack(">I", len(b)) + b

    def rec_str(k: str, v: str) -> bytes:
        b = v.encode("utf-8") + b"\x00\xef\xbb\xbf"
        return cstr_z(k) + b"\x00\x08" + struct.pack(">I", len(b)) + b

    def rec_dict(k: str, entries: list[bytes]) -> bytes:
        return cstr_z(k) + b"\x00\x02\x00\x06" + struct.pack(">I", len(entries)) + b"".join(entries)

    def cls_node(name: str, ver: int, body: bytes) -> bytes:
        return b"\xff\xff\xff\xff" + cstr_z(name) + struct.pack(">HI", ver, len(body)) + body

    def make_plug(guid: str, pname: str, payload: bytes) -> bytes:
        return (
            rec_dict("Plugin UID", [rec_str("GUID", guid)])
            + rec_str("Original Plugin Name", pname)
            + b"audioComponent\x00\x00\x02\x00\x07" + struct.pack(">I", len(payload)) + payload
        )

    def make_auto_lane(param_id: int, val: float) -> bytes:
        pe = cls_node("MParamEvent", 0, struct.pack(">df", 480.0, val) + b"\x00" * 6)
        ln = cls_node("MAutoListNode", 0, b"\x00" * 16 + pe)
        at = cls_node("MAutomationTrack", 0, struct.pack(">HI", 1, 2) + b"\x00" * 8)
        tail = b"\x00" * 16 + struct.pack(">I", param_id) + b"\x00" * 6
        return cls_node("MAutomationTrackEvent", 0, b"\x00" * 26 + ln + at + tail)

    vol_lane = make_auto_lane(0x0401, 0.789)
    mute_lane = make_auto_lane(0x0403, 1.0)
    inst_ev = cls_node(
        "MInstrumentTrackEvent",
        3,
        cls_node("MListNode", 0, cstr_z("Track1")) + vol_lane + mute_lane,
    )
    tempo_ev = cls_node("MTempoTrackEvent", 2, struct.pack(">IfddH", 1, 0.5, 0.0, 0.0, 0))
    sig_ev = cls_node("MSignatureTrackEvent", 3, struct.pack(">IIHHQ", 1, 0, 4, 4, 0))
    arr_arch = cls_node("PArrangement", 3, cls_node("MTrackList", 0, tempo_ev + sig_ev + inst_ev))

    # Devices section: Stereo Out with Master Limiter -> OutputChannel -> VSTi Rack synth (must NOT leak!)
    dev_payload = (
        b"Stereo Out\x00"
        + make_plug("11111111111111111111111111111111", "Pro-L 2", b"LIM!")
        + b"OutputChannel\x00"
        + make_plug("22222222222222222222222222222222", "Ample Guitar M", b"GTR!")
    )
    dev_arch = cls_node("FAttributes", 0, dev_payload)

    ver_root = cstr_z("Version") + struct.pack(">I", len("PAppVersion")) + b"PAppVersion"
    ver_arch = cls_node("PAppVersion", 2, b"Cubase\x00Version 13.0.40\x00WIN64\x00UTF-8\x00")
    arr_root = cstr_z("Arrangement1") + struct.pack(">I", len("PArrangement")) + b"PArrangement"
    dev_root = cstr_z("Devices") + struct.pack(">I", len("FAttributes")) + b"FAttributes"
    body = (
        b"ROOT" + struct.pack(">I", len(ver_root)) + ver_root
        + b"ARCH" + struct.pack(">I", len(ver_arch)) + ver_arch
        + b"ROOT" + struct.pack(">I", len(arr_root)) + arr_root
        + b"ARCH" + struct.pack(">I", len(arr_arch)) + arr_arch
        + b"ROOT" + struct.pack(">I", len(dev_root)) + dev_root
        + b"ARCH" + struct.pack(">I", len(dev_arch)) + dev_arch
    )
    cpr = tmp_path / "devices_and_auto.cpr"
    cpr.write_bytes(b"RIFF" + struct.pack(">I", len(body) + 4) + b"NUND" + body)

    proj = parse_cpr(cpr)
    assert [p.name for p in proj.master_plugins] == ["Pro-L 2"]
    assert [a.param_type for a in proj.tracks[0].automations] == ["volume", "mute"]


def test_r2_vst_catalog_no_comma_entry_moduleinfo_redirect_and_report_match(tmp_path: Path) -> None:
    """Parse empty-display no-comma INI lines, /moduleinfo.json redirects, and accurate matched_reaper_cache."""
    from cubase2reaper.ir.model import PluginInstance
    from cubase2reaper.report.writer import build_conversion_report

    ini = tmp_path / "reaper-vstplugins64.ini"
    ini.write_text(
        "DX7_V.vst3=00F7F49E0610D501,13337948{41727475415649534478373150726F63!!!VSTi\n"
        "Serum.vst3=00AA,999999{56535458667358736572756D00000000,Serum (Xfer Records)!!!VSTi\n"
        "56535458667358736572756D5F783634=56535458667358736572756D00000000 - Serum.vst3/moduleinfo.json\n",
        encoding="utf-8",
    )
    xml = tmp_path / "vst3plugins.xml"
    xml.write_text(
        "<vst3plugins><plugin><path>C:/VST3/UninstalledOnlyInCubase.vst3</path><vendor>V</vendor>"
        "<class><cid>CCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC</cid><category>Audio Module Class</category>"
        "<name>Uninstalled</name><subCategories>Fx</subCategories></class></plugin></vst3plugins>",
        encoding="utf-8",
    )
    cat = VstCatalog()
    cat.load_reaper_vst_ini(ini)
    cat.load_steinberg_vst3_xml(xml)

    dx7 = cat.resolve("41727475415649534478373150726F63", "DX7 V")
    assert dx7.dll_name == "DX7_V.vst3"
    assert dx7.fourid == 13337948
    assert dx7.is_instrument is True
    assert dx7.display_name == "DX7 V"

    serum = cat.resolve("56535458667358736572756D5F783634", "Serum")
    assert serum.guid == "56535458667358736572756D00000000"
    assert serum.fourid == 999999

    proj = ProjectIR(
        name="rep_match",
        source_path="rep.cpr",
        tracks=[
            Track(
                name="T",
                kind="instrument",
                plugin_chain=[
                    PluginInstance(name="Serum", guid="56535458667358736572756D5F783634", is_instrument=True),
                    PluginInstance(name="Uninstalled", guid="CCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC"),
                ],
            )
        ],
    )
    rep = build_conversion_report(proj, tmp_path / "out.rpp", catalog=cat)
    by_name = {p["cubase_name"]: p["matched_reaper_cache"] for p in rep["tracks"][0]["plugins"]}
    assert by_name["Serum"] is True
    assert by_name["Uninstalled"] is False


def test_r2_reaper_runner_fx_strip_and_silent_offline_render_patch(tmp_path: Path) -> None:
    """no_vst strips FXCHAIN/MASTERFXLIST cleanly and _patch_rpp_render_target forces RENDER_1X 0."""
    from cubase2reaper.verify.reaper_runner import _patch_rpp_render_target, _strip_rpp_fxchains

    sample = (
        '<REAPER_PROJECT 0.1 "7.86" 1730000000\n'
        "  RENDER_1X 2\n"
        "  <MASTERFXLIST\n"
        "    <VST \"VST3: Pro-L 2\" Pro-L_2.vst3 0 \"\" 123{AAA} \"\"\n"
        "      AAAA\n"
        "    >\n"
        "  >\n"
        "  <TRACK\n"
        "    NAME \"Audio\"\n"
        "    <FXCHAIN\n"
        "      <VST \"VST3: Pro-Q 3\" Pro-Q_3.vst3 0 \"\" 456{BBB} \"\"\n"
        "        BBBB\n"
        "      >\n"
        "    >\n"
        "    <ITEM\n"
        "      NAME \"Clip\"\n"
        "    >\n"
        "  >\n"
        ">\n"
    )
    stripped = _strip_rpp_fxchains(sample)
    assert "<FXCHAIN" not in stripped
    assert "<MASTERFXLIST" not in stripped
    assert "<VST" not in stripped
    assert 'NAME "Audio"' in stripped
    assert 'NAME "Clip"' in stripped

    patched = _patch_rpp_render_target(stripped, out_wav=tmp_path / "out.wav", sample_rate=48000)
    assert "  RENDER_1X 0\n" in patched
    assert "RENDER_1X 2" not in patched
    assert "  RENDER_FMT 0 2 48000\n" in patched


def test_r3_cstr_bom_long_names_audio_gain_clip_ref_and_insert_folder_bypass(tmp_path: Path) -> None:
    """Verify >=32B UTF-8 BOM names never swallow u32 length byte, AudioEvent gain/ref pointer, and InsertFolder.Bypass."""
    from cubase2reaper.cpr.parser import _find_cstr_bom

    def cstr_z(s: str) -> bytes:
        b = s.encode("utf-8") + b"\x00"
        return struct.pack(">I", len(b)) + b

    def cstr_bom(s: str) -> bytes:
        b = s.encode("utf-8") + b"\x00\xef\xbb\xbf"
        return struct.pack(">I", len(b)) + b

    def cls_node(name: str, ver: int, body: bytes) -> bytes:
        return b"\xff\xff\xff\xff" + cstr_z(name) + struct.pack(">HI", ver, len(body)) + body

    def rec_int(k: str, v: int) -> bytes:
        return cstr_z(k) + b"\x00\x01" + struct.pack(">q", v)

    def rec_str(k: str, v: str) -> bytes:
        b = v.encode("utf-8") + b"\x00\xef\xbb\xbf"
        return cstr_z(k) + b"\x00\x08" + struct.pack(">I", len(b)) + b

    def rec_dict(k: str, entries: list[bytes]) -> bytes:
        return cstr_z(k) + b"\x00\x02\x00\x06" + struct.pack(">I", len(entries)) + b"".join(entries)

    # 1. Exact >=32B UTF-8 BOM string (low length byte 0x21 '!' / 0x20 ' ' must NOT be swallowed!)
    long_marker = "Long Marker Name \u30c6\u30b9\u30c8 Section 01!!!"  # > 32 UTF-8 bytes
    buf = b"\x00\x00" + cstr_bom(long_marker) + b"\x00\x00\x00\x00"
    assert _find_cstr_bom(buf) == long_marker

    # 2. Build synthetic .cpr with:
    #   - Long marker >= 32 bytes
    #   - AudioEvent #1 with inline PAudioClip + gain=0.75 + 6 trailing zero bytes
    #   - AudioEvent #2 referencing PAudioClip by ARCH-body offset pointer + long >=32B name + gain=0.5 + 6 trailing zeros
    #   - InsertFolder.Bypass = 1 bypassing insert FX (Pro-R) while keeping Synth (Pianoteq) active after SendFolder
    fn_body = cstr_bom("long_audio_sample_name_clip_01.wav") + b"C:\\Audio\x00"
    af_body = struct.pack(">QHHHf", 96000, 24, 0, 2, 48000.0) + b"\x00" * 8
    clip_body = (
        cstr_bom("KSHMR_Clap_FX_07_Reverb_Clap-01")
        + cls_node("FNPath", 0, fn_body)
        + cls_node("AudioFile", 1, af_body)
    )
    clip_node_bytes = cls_node("PAudioClip", 0, clip_body)

    ev1_tail = cstr_bom("KSHMR_Clap_FX_07_Reverb_Clap") + struct.pack(">If", 0, 0.75) + b"\x00" * 6
    ev1_body = struct.pack(">Hddd", 0, 0.0, 48000.0, 0.0) + clip_node_bytes + ev1_tail
    ev1_node = cls_node("MAudioEvent", 0, ev1_body)

    # Build marker & tempo/sig first so we can compute PAudioClip's exact ARCH-body offset
    tempo_ev = cls_node("MTempoTrackEvent", 2, struct.pack(">IfddH", 1, 0.5, 0.0, 0.0, 0))
    sig_ev = cls_node("MSignatureTrackEvent", 3, struct.pack(">IIHHQ", 1, 0, 4, 4, 0))
    mk_ev = cls_node("MMarkerEvent", 0, struct.pack(">Hd", 0, 480.0) + cstr_bom(long_marker))

    # Placeholder ev2 with 4-byte ref offset we'll patch once layout is assembled
    ev2_tail = cstr_bom("KSHMR_Clap_FX_07_Reverb_Clap") + struct.pack(">If", 0, 0.5) + b"\x00" * 6
    REF_PLACEHOLDER = b"\xde\xad\xbe\xef"
    ev2_body = struct.pack(">Hddd", 0, 960.0, 48000.0, 0.0) + REF_PLACEHOLDER + b"\x00" * 8 + ev2_tail
    ev2_node = cls_node("MAudioEvent", 0, ev2_body)

    list_audio = cls_node("MListNode", 0, cstr_bom("FXTrack") + ev1_node + ev2_node)
    # InsertFolder.Bypass = 1 around Pro-R; SendFolder separates Instrument Synth (Pianoteq)
    plug_fx = (
        rec_dict("Plugin UID", [rec_str("GUID", "11111111111111111111111111111111")])
        + rec_str("Original Plugin Name", "Pro-R")
        + b"audioComponent\x00\x00\x02\x00\x07" + struct.pack(">I", 4) + b"FXST"
    )
    plug_synth = (
        rec_dict("Plugin UID", [rec_str("GUID", "22222222222222222222222222222222")])
        + rec_str("Original Plugin Name", "Pianoteq 9")
        + b"audioComponent\x00\x00\x02\x00\x07" + struct.pack(">I", 4) + b"SYNT"
    )
    mixer_body = (
        cstr_z("InsertFolder") + b"\x00\x02\x00\x06" + struct.pack(">I", 1) + rec_int("Bypass", 1)
        + plug_fx
        + cstr_z("SendFolder") + b"\x00\x02\x00\x06" + struct.pack(">I", 0)
        + plug_synth
    )
    audio_tr = cls_node("MAudioTrackEvent", 3, list_audio + cls_node("MAudioTrack", 0, mixer_body))

    tlist = cls_node("MTrackList", 0, tempo_ev + sig_ev + mk_ev + audio_tr)
    arr_arch = cls_node("PArrangement", 3, tlist)
    # Compute PAudioClip body_size offset relative to arr_arch start (which IS arch_body_start!)
    clip_tag_pos = arr_arch.index(b"\xff\xff\xff\xff" + cstr_z("PAudioClip"))
    clip_sz_off = clip_tag_pos + 4 + len(cstr_z("PAudioClip")) + 2
    arr_arch = arr_arch.replace(REF_PLACEHOLDER, struct.pack(">I", clip_sz_off), 1)

    ver_root = cstr_z("Version") + struct.pack(">I", len("PAppVersion")) + b"PAppVersion"
    ver_arch = cls_node("PAppVersion", 2, b"Cubase\x00Version 14.0.10\x00WIN64\x00UTF-8\x00")
    arr_root = cstr_z("Arrangement1") + struct.pack(">I", len("PArrangement")) + b"PArrangement"
    body = (
        b"ROOT" + struct.pack(">I", len(ver_root)) + ver_root
        + b"ARCH" + struct.pack(">I", len(ver_arch)) + ver_arch
        + b"ROOT" + struct.pack(">I", len(arr_root)) + arr_root
        + b"ARCH" + struct.pack(">I", len(arr_arch)) + arr_arch
    )
    cpr = tmp_path / "r3_audio_marker_bypass.cpr"
    cpr.write_bytes(b"RIFF" + struct.pack(">I", len(body) + 4) + b"NUND" + body)

    proj = parse_cpr(cpr)
    assert len(proj.markers) == 1
    assert proj.markers[0].name == long_marker
    evs = proj.tracks[0].audio_events
    assert len(evs) == 2
    assert evs[0].name == "KSHMR_Clap_FX_07_Reverb_Clap"
    assert evs[0].linear_gain == pytest.approx(0.75, abs=1e-5)
    assert evs[0].clip is not None
    # Event #2 has no inline PAudioClip and its name differs from clip name (-01), resolved via exact ARCH pointer!
    assert evs[1].name == "KSHMR_Clap_FX_07_Reverb_Clap"
    assert evs[1].linear_gain == pytest.approx(0.5, abs=1e-5)
    assert evs[1].clip is not None
    assert evs[1].clip.name == "KSHMR_Clap_FX_07_Reverb_Clap-01"
    # Pro-R inside bypassed InsertFolder is bypassed; Pianoteq after SendFolder stays active!
    by_plug = {p.name: p.bypass for p in proj.tracks[0].plugin_chain}
    assert by_plug["Pro-R"] is True
    assert by_plug["Pianoteq 9"] is False


def test_r4_midi_channel_vs_mute_linear_timebase_fades_fnpath_and_mirror_plugins(tmp_path: Path) -> None:
    """Lock down Plan-A core fixes: b[pos+9] channel, b[pos+12:14]&0x02 mute, linear timebase, fades, FNPath, RuntimeID dedup."""
    def cstr_z(s: str) -> bytes:
        b = s.encode("utf-8") + b"\x00"
        return struct.pack(">I", len(b)) + b

    def cstr_bom(s: str) -> bytes:
        b = s.encode("utf-8") + b"\x00\xef\xbb\xbf"
        return struct.pack(">I", len(b)) + b

    def cls_node(name: str, ver: int, body: bytes) -> bytes:
        return b"\xff\xff\xff\xff" + cstr_z(name) + struct.pack(">HI", ver, len(body)) + body

    def rec_int(k: str, v: int) -> bytes:
        return cstr_z(k) + b"\x00\x01" + struct.pack(">q", v)

    def rec_str(k: str, v: str) -> bytes:
        b = v.encode("utf-8") + b"\x00\xef\xbb\xbf"
        return cstr_z(k) + b"\x00\x08" + struct.pack(">I", len(b)) + b

    def rec_dict(k: str, entries: list[bytes]) -> bytes:
        return cstr_z(k) + b"\x00\x02\x00\x06" + struct.pack(">I", len(entries)) + b"".join(entries)

    # 1. MIDI note on GM Ch10 (byte+9 = 9, NOT muted!) + truly muted note (byte+12:14 = 0x0002)
    #    inside a LINEAR timebase (timebase == 1, scale == 1.0) track at 120 BPM (1.0s == 960 ticks).
    def make_note(ev_pos: float, ch: int, pitch: int, vel: int, dur: float, ev_flags: int = 0) -> bytes:
        return (
            bytes([0x90])
            + struct.pack(">d", ev_pos)
            + bytes([ch, pitch, vel])
            + struct.pack(">HH", ev_flags, 0)
            + struct.pack(">H", 0)
            + struct.pack(">d", dur)
            + b"\x00" * 16
            + bytes([64])
        )

    mp_body = (
        cstr_bom("DrumsLinear")
        + b"\x00" * 12
        + struct.pack(">I", 2)
        + bytes([0])
        + make_note(1.0, 9, 36, 110, 0.5, ev_flags=0x0000)  # Ch10 (idx 9), unmuted, 1.0s..1.5s -> 960..1440 ticks
        + make_note(2.0, 1, 38, 100, 0.25, ev_flags=0x0002)  # Ch2 (idx 1), truly muted!
    )
    pe_body = struct.pack(">Hddd", 0, 0.0, 4.0, 0.0) + cls_node("MMidiPart", 2, mp_body)
    list_midi = cls_node("MListNode", 0, cstr_bom("DrumTrack") + struct.pack(">Id", 1, 1.0) + cls_node("MMidiPartEvent", 2, pe_body))

    # 2. Mirror InsertFolder with nondeterministic XML state but same RuntimeID=500 + Synth Slot instrument
    fx_guid = "56535441746235616D706C6974756265"
    synth_guid = "565354507439717069616E6F74657120"
    fx_mirror_1 = (
        rec_int("RuntimeID", 500)
        + rec_dict("Plugin UID", [rec_str("GUID", fx_guid)])
        + rec_str("Original Plugin Name", "AmpliTube 5")
        + b"audioComponent\x00\x00\x02\x00\x07" + struct.pack(">I", 6) + b"GUID_1"
    )
    fx_mirror_2 = (
        rec_int("RuntimeID", 500)
        + rec_dict("Plugin UID", [rec_str("GUID", fx_guid)])
        + rec_str("Original Plugin Name", "AmpliTube 5")
        + b"audioComponent\x00\x00\x02\x00\x07" + struct.pack(">I", 6) + b"GUID_2"
    )
    synth_slot = (
        b"Synth Slot\x00" + b"\x00" * 20 + rec_int("RuntimeID", 501)
        + rec_dict("Plugin UID", [rec_str("GUID", synth_guid)])
        + rec_str("Original Plugin Name", "Pianoteq 9")
        + b"audioComponent\x00\x00\x02\x00\x07" + struct.pack(">I", 4) + b"SYNT"
    )
    inst_ev = cls_node("MInstrumentTrackEvent", 3, list_midi + cls_node("MInstrumentTrack", 0, fx_mirror_1 + synth_slot + fx_mirror_2))

    # 3. Audio track with 47-byte FNPath dir (0x2F='/' low length byte!) + real MFadeIn/MFadeOut trailing 32B
    #    + linear timebase automation lane
    dir_43 = "E:\\Projects\\AudioDir\\ExactLength43BytesDir1"
    assert len(dir_43.encode("utf-8")) + 4 == 47  # 0x2F == '/'
    fn_body = cstr_bom("take.wav") + cstr_bom(dir_43)
    af_body = struct.pack(">QHHHf", 96000, 24, 0, 2, 48000.0) + b"\x00" * 8
    clip_node = cls_node("PAudioClip", 0, cstr_bom("take") + cls_node("FNPath", 0, fn_body) + cls_node("AudioFile", 1, af_body))
    fade_in = cls_node("MFadeIn", 0, b"\x00" * 52 + struct.pack(">dddd", 4800.0, 0.0, 1.0, 0.5))   # 0.1s @ 48k
    fade_out = cls_node("MFadeOut", 0, b"\x00" * 52 + struct.pack(">dddd", 9600.0, 0.0, 1.0, 0.5))  # 0.2s @ 48k
    aev = cls_node("MAudioEvent", 0, struct.pack(">Hddd", 0, 2.0, 48000.0, 0.0) + clip_node + fade_in + fade_out)
    list_audio = cls_node("MListNode", 0, cstr_bom("AudioLinear") + struct.pack(">Id", 1, 1.0) + aev)
    # Linear MAutoListNode (timebase == 1 at +4, scale == 1.0 at +8): point at 1.5s -> 1440 ticks @ 120 BPM
    pe_auto = cls_node("MParamEvent", 0, struct.pack(">df", 1.5, 0.789) + b"\x00" * 6)
    auto_ev = cls_node(
        "MAutomationTrackEvent",
        0,
        b"Volume\x00" + cls_node("MAutoListNode", 0, struct.pack(">IId", 0, 1, 1.0) + pe_auto),
    )
    audio_ev = cls_node("MAudioTrackEvent", 3, list_audio + auto_ev)

    # 4. Garbage fake class tag with ver=8832 must NOT swallow subsequent tracks
    fake_icvt = b"\xff\xff\xff\xff" + cstr_z("iCVT") + struct.pack(">HI", 8832, 999999)
    tempo_ev = cls_node("MTempoTrackEvent", 2, struct.pack(">IfddH", 1, 0.5, 0.0, 0.0, 0))
    sig_ev = cls_node("MSignatureTrackEvent", 3, struct.pack(">IIHHQ", 1, 0, 4, 4, 0))
    arr_arch = cls_node("PArrangement", 3, cls_node("MTrackList", 0, tempo_ev + sig_ev + fake_icvt + inst_ev + audio_ev))

    ver_root = cstr_z("Version") + struct.pack(">I", len("PAppVersion")) + b"PAppVersion"
    ver_arch = cls_node("PAppVersion", 2, b"Cubase\x00Version 14.0.10\x00WIN64\x00UTF-8\x00")
    arr_root = cstr_z("Arrangement1") + struct.pack(">I", len("PArrangement")) + b"PArrangement"
    body = (
        b"ROOT" + struct.pack(">I", len(ver_root)) + ver_root
        + b"ARCH" + struct.pack(">I", len(ver_arch)) + ver_arch
        + b"ROOT" + struct.pack(">I", len(arr_root)) + arr_root
        + b"ARCH" + struct.pack(">I", len(arr_arch)) + arr_arch
    )
    cpr = tmp_path / "r4_core.cpr"
    cpr.write_bytes(b"RIFF" + struct.pack(">I", len(body) + 4) + b"NUND" + body)

    proj = parse_cpr(cpr)
    assert len(proj.tracks) == 2

    # Check MIDI channel, mute, linear timebase, and mirror plugin dedup + Synth Slot detection
    tr_midi = proj.tracks[0]
    notes = tr_midi.midi_parts[0].notes
    assert len(notes) == 2
    assert notes[0].channel == 9 and notes[0].muted is False
    assert notes[0].start_tick == pytest.approx(960.0, abs=1e-3)
    assert notes[0].duration_ticks == pytest.approx(480.0, abs=1e-3)
    assert notes[1].channel == 1 and notes[1].muted is True
    assert notes[1].start_tick == pytest.approx(1920.0, abs=1e-3)
    assert [(p.name, p.is_instrument) for p in tr_midi.plugin_chain] == [
        ("AmpliTube 5", False),
        ("Pianoteq 9", True),
    ]

    # Check Audio linear timebase, FNPath without leading '/', real fades, and linear automation
    tr_aud = proj.tracks[1]
    ev = tr_aud.audio_events[0]
    assert ev.start_tick == pytest.approx(1920.0, abs=1e-3)
    assert ev.clip is not None and not ev.clip.file_path.startswith("/")
    assert ev.clip.file_path.startswith("E:\\Projects\\AudioDir\\ExactLength43BytesDir")
    assert ev.fade_in_sec == pytest.approx(0.1, abs=1e-5)
    assert ev.fade_out_sec == pytest.approx(0.2, abs=1e-5)
    assert tr_aud.automations[0].points[0].tick == pytest.approx(1440.0, abs=1e-3)


def test_r4_audio_diff_rejects_inverted_silence_nan_empty_and_midi_diff_collapses_redundant_tempo(tmp_path: Path) -> None:
    """audio_diff must FAIL inverted sine, inverted DC, silence-vs-noise, NaN, and 0-frame WAV; midi_diff ignores redundant same-BPM markers."""
    import json

    sr = 48000
    t = np.linspace(0.0, 1.0, sr, endpoint=False)
    sine = np.column_stack([0.5 * np.sin(2 * np.pi * 440 * t)] * 2)
    inv_sine = -sine
    silence = np.zeros_like(sine)
    rng = np.random.default_rng(42)
    noise = rng.uniform(-0.3, 0.3, size=sine.shape)
    dc_pos = np.full_like(sine, 0.5)
    dc_neg = np.full_like(sine, -0.5)
    nan_buf = sine.copy()
    nan_buf[100, 0] = np.nan

    def _w(name: str, arr: np.ndarray, subtype: str = "PCM_24") -> Path:
        p = tmp_path / name
        sf.write(str(p), arr, sr, subtype=subtype)
        return p

    p_sine = _w("sine.wav", sine)
    p_inv = _w("inv_sine.wav", inv_sine)
    p_sil = _w("silence.wav", silence)
    p_noise = _w("noise.wav", noise)
    p_dc_p = _w("dc_pos.wav", dc_pos)
    p_dc_n = _w("dc_neg.wav", dc_neg)
    p_nan = _w("nan.wav", nan_buf, subtype="FLOAT")
    p_empty = _w("empty.wav", np.zeros((0, 2), dtype=np.float32))

    # Inverted sine must NOT shift by half-cycle to pass L2/L3
    r_inv = compare_audio(p_sine, p_inv, gate_level="L2")
    assert r_inv.status == "FAIL" and r_inv.pearson_r < -0.9

    # Silence vs white noise must FAIL L3 (not WARN)
    assert compare_audio(p_sil, p_noise, gate_level="L3").status == "FAIL"

    # Inverted DC must FAIL L3 (not PASS with pearson_r=1.0)
    r_dc = compare_audio(p_dc_p, p_dc_n, gate_level="L3")
    assert r_dc.status == "FAIL" and r_dc.pearson_r == 0.0

    # NaN vs identical NaN must FAIL L1 and serialize to valid JSON (no NaN tokens)
    from cubase2reaper.verify.audio_diff import report_to_dict as audio_report_to_dict

    r_nan = compare_audio(p_nan, p_nan, gate_level="L1")
    assert r_nan.status == "FAIL" and r_nan.exact_pcm_sha256_match is False
    json.dumps(audio_report_to_dict(r_nan), allow_nan=False)

    # 0-frame empty WAV must FAIL L1
    r_emp = compare_audio(p_empty, p_empty, gate_level="L1")
    assert r_emp.status == "FAIL" and r_emp.exact_pcm_sha256_match is False

    # MIDI diff: redundant same-BPM set_tempo at mid-song TimeSig change must match clean IR export
    m1 = tmp_path / "ir.mid"
    m2 = tmp_path / "reaper.mid"
    for p, extra_tempo in ((m1, False), (m2, True)):
        mf = mido.MidiFile(ticks_per_beat=480)
        t0 = mido.MidiTrack()
        t0.append(mido.MetaMessage("set_tempo", tempo=500000, time=0))
        t0.append(mido.MetaMessage("time_signature", numerator=4, denominator=4, time=0))
        if extra_tempo:
            t0.append(mido.MetaMessage("set_tempo", tempo=500000, time=1920))
            t0.append(mido.MetaMessage("time_signature", numerator=3, denominator=4, time=0))
        else:
            t0.append(mido.MetaMessage("time_signature", numerator=3, denominator=4, time=1920))
        mf.tracks.append(t0)
        t1 = mido.MidiTrack()
        t1.append(mido.Message("note_on", channel=0, note=60, velocity=100, time=0))
        t1.append(mido.Message("note_off", channel=0, note=60, velocity=0, time=480))
        mf.tracks.append(t1)
        mf.save(str(p))

    mrep = compare_midi(m1, m2)
    assert mrep.status == "PASS" and mrep.exact_hash_match is True


def test_ab_ott_bypass_and_fx_bus_sendfolder_auxrecv(tmp_path: Path) -> None:
    """Xfer OTT kIsBypass (float[19]==1.0) must emit host BYPASS 1; FX Bus UID + SendFolder maps to REAPER AUXRECV."""
    def cstr_z(s: str) -> bytes:
        b = s.encode("utf-8") + b"\x00"
        return struct.pack(">I", len(b)) + b

    def cstr_bom(s: str) -> bytes:
        b = s.encode("utf-8") + b"\x00\xef\xbb\xbf"
        return struct.pack(">I", len(b)) + b

    def cls_node(name: str, ver: int, body: bytes) -> bytes:
        return b"\xff\xff\xff\xff" + cstr_z(name) + struct.pack(">HI", ver, len(body)) + body

    def rec_int(k: str, v: int) -> bytes:
        return cstr_z(k) + b"\x00\x01" + struct.pack(">q", v)

    def rec_f64(k: str, v: float) -> bytes:
        return cstr_z(k) + b"\x00\x04" + struct.pack(">d", v)

    def rec_str(k: str, v: str) -> bytes:
        b = v.encode("utf-8") + b"\x00\xef\xbb\xbf"
        return cstr_z(k) + b"\x00\x08" + struct.pack(">I", len(b)) + b

    def rec_dict(k: str, entries: list[bytes]) -> bytes:
        return cstr_z(k) + b"\x00\x02\x00\x06" + struct.pack(">I", len(entries)) + b"".join(entries)

    def rec_arr(k: str, groups: list[list[bytes]]) -> bytes:
        body = b"".join(struct.pack(">I", len(g)) + b"".join(g) for g in groups)
        return cstr_z(k) + b"\x00\x02\x00\x05" + struct.pack(">I", len(groups)) + body

    ott_guid = "565354586654546F7474000000000000"
    ott_byp_state = struct.pack("<20f", *([0.5] * 19 + [1.0]))
    ott_act_state = struct.pack("<20f", *([0.5] * 19 + [0.0]))
    reverb_guid = "036EB5302A5911E2A28170076288709B"

    def make_plug(rt_id: int, guid: str, pname: str, state: bytes) -> bytes:
        return (
            rec_int("RuntimeID", rt_id)
            + rec_dict("Plugin UID", [rec_str("GUID", guid)])
            + rec_str("Original Plugin Name", pname)
            + b"audioComponent\x00\x00\x02\x00\x07" + struct.pack(">I", len(state)) + state
        )

    # SendFolder with 1 active send to Bus UID 286 at -6.0 dB + 1 inactive send (duplicated once as Cubase mirror)
    send_slot_active = [
        rec_int("RuntimeID", 7001),
        rec_int("On", 1),
        rec_dict("Volume", [rec_f64("Value", 18000.0), rec_f64("AnchorValue", -6.0)]),
        rec_dict("Output", [rec_int("Value", 286)]),
    ]
    send_slot_off = [
        rec_int("RuntimeID", 7002),
        rec_int("On", 0),
        rec_dict("Volume", [rec_f64("Value", 25856.0), rec_f64("AnchorValue", 0.0)]),
        rec_dict("Output", [rec_int("Value", 286)]),
    ]
    send_folder = rec_dict("SendFolder", [rec_int("Bypass", 0), rec_arr("Slot", [send_slot_active, send_slot_off])])

    src_mixer = (
        rec_dict("Name", [rec_str("String", "Lead")])
        + make_plug(100, ott_guid, "OTT", ott_byp_state)
        + make_plug(101, ott_guid, "OTT", ott_act_state)
        + send_folder
        + send_folder  # Cubase dual mirror copy must deduplicate by RuntimeID!
    )
    src_track = cls_node(
        "MInstrumentTrackEvent",
        3,
        cls_node("MListNode", 0, cstr_bom("Lead")) + cls_node("MInstrumentTrack", 0, src_mixer),
    )

    fx_dev_body = (
        rec_dict("Name", [rec_str("String", "FX 01")])
        + rec_int("Bus UID", 286)
        + make_plug(200, reverb_guid, "Pro-R", b"VERB")
    )
    fx_dev = cls_node("MDeviceTrackEvent", 0, fx_dev_body)
    fx_folder_name = "FX \u901a\u9053"
    fx_folder = cls_node("MFolderTrack", 0, cls_node("MTrackList", 0, cstr_bom(fx_folder_name) + fx_dev))

    tempo_ev = cls_node("MTempoTrackEvent", 2, struct.pack(">IfddH", 1, 0.5, 0.0, 0.0, 0))
    sig_ev = cls_node("MSignatureTrackEvent", 3, struct.pack(">IIHHQ", 1, 0, 4, 4, 0))
    arr_arch = cls_node("PArrangement", 3, cls_node("MTrackList", 0, tempo_ev + sig_ev + src_track + fx_folder))

    ver_root = cstr_z("Version") + struct.pack(">I", len("PAppVersion")) + b"PAppVersion"
    ver_arch = cls_node("PAppVersion", 2, b"Cubase\x00Version 14.0.10\x00WIN64\x00UTF-8\x00")
    arr_root = cstr_z("Arrangement1") + struct.pack(">I", len("PArrangement")) + b"PArrangement"
    body = (
        b"ROOT" + struct.pack(">I", len(ver_root)) + ver_root
        + b"ARCH" + struct.pack(">I", len(ver_arch)) + ver_arch
        + b"ROOT" + struct.pack(">I", len(arr_root)) + arr_root
        + b"ARCH" + struct.pack(">I", len(arr_arch)) + arr_arch
    )
    cpr = tmp_path / "ott_and_fx_send.cpr"
    cpr.write_bytes(b"RIFF" + struct.pack(">I", len(body) + 4) + b"NUND" + body)

    proj = parse_cpr(cpr)
    assert [(t.name, t.kind) for t in proj.tracks] == [
        ("Lead", "instrument"),
        (fx_folder_name, "folder"),
        ("FX 01", "fx"),
    ]
    # First OTT (float[19]==1.0) is bypassed; second OTT (float[19]==0.0) stays active
    assert [p.bypass for p in proj.tracks[0].plugin_chain] == [True, False]
    # Dual mirror SendFolder deduplicated to 1 active send to FX 01 at -6.0 dB
    assert len(proj.tracks[0].sends) == 1
    assert proj.tracks[0].sends[0].dest_name == "FX 01"
    assert proj.tracks[0].sends[0].level_db == pytest.approx(-6.0)
    assert [p.name for p in proj.tracks[2].plugin_chain] == ["Pro-R"]

    rpp = emit_rpp(proj, catalog=VstCatalog(), include_vst_state=False)
    assert "BYPASS 1 0 0" in rpp
    assert "AUXRECV 0 0 0.501187" in rpp


def test_audio_diff_large_left_locator_offset_with_max_lag_sec(tmp_path: Path) -> None:
    """Cubase Left-Locator exports (>1s lead-in offset) align accurately when max_lag_sec is expanded."""
    import numpy as np
    import soundfile as sf
    from cubase2reaper.verify.audio_diff import compare_audio

    sr = 8000
    rng = np.random.default_rng(42)
    # 6s non-periodic burst signal (ref starts at Left Locator = +2.5s into cand)
    sig = rng.standard_normal((sr * 6, 2)).astype(np.float64) * 0.2
    lead_in = np.zeros((int(sr * 2.5), 2), dtype=np.float64)
    cand = np.vstack([lead_in, sig])

    ref_p = tmp_path / "ref_locator.wav"
    cand_p = tmp_path / "cand_full.wav"
    sf.write(ref_p, sig, sr, subtype="PCM_24")
    sf.write(cand_p, cand, sr, subtype="PCM_24")

    rep_default = compare_audio(ref_p, cand_p, gate_level="L3")
    assert abs(rep_default.estimated_lag_samples) <= sr  # clamped to default 1.0s

    rep_wide = compare_audio(ref_p, cand_p, gate_level="L3", max_lag_sec=5.0)
    assert rep_wide.estimated_lag_samples == int(sr * 2.5)
    assert rep_wide.pearson_r > 0.9999
    assert rep_wide.null_residual_rms_dbfs < -90.0
