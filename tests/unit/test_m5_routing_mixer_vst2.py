"""Unit tests for P0/P1/P2 features: Group Bus routing, Sidechain, Send automation, Mixer fidelity, VST2, MIDI AT/SysEx."""

from __future__ import annotations

import base64
import struct
from pathlib import Path

import mido

from cubase2reaper.cpr.parser import parse_cpr
from cubase2reaper.ir.model import (
    AudioClipRef,
    AudioEvent,
    AutomationLane,
    AutomationPoint,
    MidiAftertouch,
    MidiNote,
    MidiPart,
    MidiSysEx,
    PluginInstance,
    ProjectIR,
    SendRoute,
    Track,
)
from cubase2reaper.rpp.emitter import (
    _cubase_norm_fader_to_linear,
    emit_rpp,
    encode_reaper_vst2_chunks,
    export_ir_to_midi,
    write_rpp,
)
from cubase2reaper.rpp.vst_catalog import VstCatalog


def _cstr_bom(text: str) -> bytes:
    raw = text.encode("utf-8") + b"\x00\xef\xbb\xbf"
    return struct.pack(">I", len(raw)) + raw


def _cstr_nul(text: str) -> bytes:
    raw = text.encode("utf-8") + b"\x00"
    return struct.pack(">I", len(raw)) + raw


def _nr_i64(name: str, val: int) -> bytes:
    return _cstr_nul(name) + b"\x00\x01" + struct.pack(">q", val)


def _nr_f64(name: str, val: float) -> bytes:
    return _cstr_nul(name) + b"\x00\x04" + struct.pack(">d", val)


def _nr_str(name: str, text: str) -> bytes:
    return _cstr_nul(name) + b"\x00\x08" + _cstr_bom(text)


def _nr_dict(name: str, items: list[bytes]) -> bytes:
    return _cstr_nul(name) + b"\x00\x02\x00\x06" + struct.pack(">I", len(items)) + b"".join(items)


def _nr_arr(name: str, groups: list[list[bytes]]) -> bytes:
    body = bytearray(struct.pack(">I", len(groups)))
    for grp in groups:
        body += struct.pack(">I", len(grp))
        for item in grp:
            body += item
    return _cstr_nul(name) + b"\x00\x02\x00\x05" + bytes(body)


def _nr_name(text: str) -> bytes:
    return _nr_dict("Name", [_nr_str("String", text)])


def _nr_vol(db: float) -> bytes:
    return _nr_dict("Volume", [_nr_f64("Value", 25856.0 if db > -140.0 else 0.0), _nr_f64("AnchorValue", db)])


def _arch_obj(cls_name: str, body: bytes, ver: int = 1) -> bytes:
    cname = cls_name.encode("ascii") + b"\x00"
    return struct.pack(">II", 0xFFFFFFFF, len(cname)) + cname + struct.pack(">HI", ver, len(body)) + body


def _make_cpr(arr_body: bytes, dev_body: bytes = b"", extra_tail: bytes = b"") -> bytes:
    def _section(name: str, root_cls: str, arch_body: bytes) -> bytes:
        rc = root_cls.encode("ascii")
        root_b = _cstr_nul(name) + struct.pack(">I", len(rc)) + rc
        arch_chunk = b"ARCH" + struct.pack(">I", len(arch_body)) + arch_body
        root_chunk = b"ROOT" + struct.pack(">I", len(root_b)) + root_b
        return root_chunk + arch_chunk

    ver_arch = _arch_obj("PAppVersion", b"Cubase\x00Version 14.0.10\x00WIN64\x00UTF-8\x00", ver=2)
    arr_arch = _arch_obj("PArrangement", arr_body + extra_tail, ver=3)
    payload = b"NUND" + _section("Version", "PAppVersion", ver_arch) + _section("Arrangement1", "PArrangement", arr_arch)
    if dev_body:
        dev_arch = _arch_obj("PDevices", dev_body, ver=1)
        payload += _section("Devices", "PDevices", dev_arch)
    return b"RIFF" + struct.pack(">I", len(payload)) + payload


def _make_send_folder(slots: list[tuple[int, int, float, int]]) -> bytes:
    """slots: list of (runtime_id, dest_bus_uid, level_db, pre_post)."""
    groups = []
    for rt, uid, db, pre in slots:
        groups.append(
            [
                _nr_i64("RuntimeID", rt),
                _nr_i64("On", 1),
                _nr_vol(db),
                _nr_dict("Output", [_nr_i64("Value", uid)]),
                _nr_i64("PrePost", pre),
            ]
        )
    return _nr_dict("SendFolder", [_nr_i64("Bypass", 0), _nr_arr("Slot", groups)])


def _make_auto_lane(points: list[tuple[float, float]], at_path: str, raw_pid: int) -> bytes:
    pes = b"".join(_arch_obj("MParamEvent", struct.pack(">df", t, v) + (b"\x00" * 6)) for t, v in points)
    list_node = _arch_obj("MAutoListNode", (b"\x00" * 16) + pes)
    pb = at_path.encode("utf-8") + b"\x00"
    at_node = _arch_obj("MAutomationTrack", struct.pack(">HII", 1, 7, len(pb)) + pb + (b"\x00" * 4))
    tail = (b"\x00" * 16) + struct.pack(">I", raw_pid) + (b"\x00" * 6)
    return _arch_obj("MAutomationTrackEvent", list_node + at_node + tail)


def test_group_bus_routing_nested_and_send_automation(tmp_path: Path) -> None:
    """Verify GroupChannel vs FXChannel distinction, nested Group OutputBusValue routing, and AUXVOLENV/AUXMUTEENV."""
    # Track 0: Vocal -> OutputBusValue=200 (Group1), Send Slot 1 -> FX 300 (with send_level), Slot 2 -> FX 301 (with send_mute)
    vocal_mixer = (
        _nr_name("Lead Vox")
        + _nr_vol(-2.0)
        + _nr_i64("Bus UID", 100)
        + b"SummingMode\x00"
        + _nr_dict("OutputBusValue", [_nr_i64("Value", 200)])
        + _make_send_folder([(1, 300, -6.0, 0), (2, 301, -3.0, 1)])
    )
    vocal_auto = _arch_obj(
        "MAutomationNode",
        _make_auto_lane([(0.0, 0.57033), (480.0, 0.78909)], "Sends\\Slot", 0x1001)
        + _make_auto_lane([(0.0, 1.0), (480.0, 0.0)], "Sends\\Slot 2", 0x1000),
    )
    tr_vox = _arch_obj(
        "MAudioTrackEvent",
        _arch_obj("MListNode", _cstr_bom("Lead Vox") + (b"\x00" * 12))
        + _arch_obj("MAudioTrack", vocal_mixer)
        + vocal_auto,
    )
    # Track 1: Group 1 (Bus UID 200) -> OutputBusValue=201 (Group 2)
    grp1 = _arch_obj(
        "MDeviceTrackEvent",
        _nr_name("Vox Group")
        + _nr_i64("Bus UID", 200)
        + b"GroupChannel\x00"
        + b"SummingMode\x00"
        + _nr_dict("OutputBusValue", [_nr_i64("Value", 201)]),
    )
    # Track 2: Group 2 (Bus UID 201) -> Stereo Out (default)
    grp2 = _arch_obj(
        "MDeviceTrackEvent",
        _nr_name("All Mix Group") + _nr_i64("Bus UID", 201) + b"GroupChannel\x00",
    )
    # Track 3 & 4: FX Reverb (300) & FX Delay (301)
    fx1 = _arch_obj("MDeviceTrackEvent", _nr_name("FX Reverb") + _nr_i64("Bus UID", 300))
    fx2 = _arch_obj("MDeviceTrackEvent", _nr_name("FX Delay") + _nr_i64("Bus UID", 301))

    arr = _arch_obj("MTrackList", _cstr_bom("") + tr_vox + grp1 + grp2 + fx1 + fx2)
    cpr = tmp_path / "groups_and_sends.cpr"
    cpr.write_bytes(_make_cpr(arr))

    ir = parse_cpr(cpr)
    assert [t.kind for t in ir.tracks] == ["audio", "group", "group", "fx", "fx"]
    assert [t.main_send for t in ir.tracks] == [False, False, True, True, True]

    rpp = emit_rpp(ir, catalog=VstCatalog(), include_vst_state=False)
    # Track 1 (Vox Group) receives Track 0 at unity audio-only
    assert "AUXRECV 0 0 1.000000 0 0 0 0 0 0 -1:U 31 -1 ''" in rpp
    # Track 2 (All Mix Group) receives Track 1 at unity audio-only
    assert "AUXRECV 1 0 1.000000 0 0 0 0 0 0 -1:U 31 -1 ''" in rpp
    # Send automations emitted under FX Reverb & FX Delay AUXRECVs
    assert "<AUXVOLENV" in rpp
    assert "<AUXMUTEENV" in rpp
    # Exact Cubase fader taper verification: 25856/32767 = 0.7890866 -> 1.000000 (0 dB), 18688/32767 = 0.57033 -> 0.500000 (-6 dB)
    assert abs(_cubase_norm_fader_to_linear(25856.0 / 32767.0) - 1.0) < 1e-5
    assert abs(_cubase_norm_fader_to_linear(18688.0 / 32767.0) - 0.5) < 1e-5
    assert abs(_cubase_norm_fader_to_linear(1.0) - 2.0) < 1e-5


def test_sidechain_routing_and_4ch_plugin_pins(tmp_path: Path) -> None:
    """Verify Sidechain Bus Id 0 target bumps destination NCHAN to 4, routes dst_chan=2, and sets VST num_inputs=4."""
    comp_guid = "72C4DB717A4D459AB97E51745D84B39D"
    kick_mixer = (
        _nr_name("Kick")
        + _nr_i64("Bus UID", 10)
        + _make_send_folder([(10, 382, 0.0, 0)])
    )
    bass_mixer = (
        _nr_name("Bass")
        + _nr_i64("Bus UID", 11)
        + _nr_dict("Plugin UID", [_nr_str("GUID", comp_guid)])
        + _nr_str("Original Plugin Name", "Pro-C 2")
        + _nr_i64("Sidechain Bus Id 0", 382)
        + b"audioComponent\x00\x00\x02\x00\x07"
        + struct.pack(">I", 4)
        + b"COMP"
        + b"editController\x00\x00\x02\x00\x07"
        + struct.pack(">I", 0)
    )
    tr_kick = _arch_obj("MAudioTrackEvent", _arch_obj("MListNode", _cstr_bom("Kick")) + _arch_obj("MAudioTrack", kick_mixer))
    tr_bass = _arch_obj("MAudioTrackEvent", _arch_obj("MListNode", _cstr_bom("Bass")) + _arch_obj("MAudioTrack", bass_mixer))
    arr = _arch_obj("MTrackList", _cstr_bom("") + tr_kick + tr_bass)
    cpr = tmp_path / "sidechain.cpr"
    cpr.write_bytes(_make_cpr(arr))

    ir = parse_cpr(cpr)
    assert len(ir.tracks[0].sends) == 1
    sc_snd = ir.tracks[0].sends[0]
    assert sc_snd.is_sidechain is True and sc_snd.dst_chan == 2 and sc_snd.dest_track_index == 1
    assert ir.tracks[1].num_channels == 4

    rpp = emit_rpp(ir, catalog=VstCatalog(), include_vst_state=True)
    assert "NCHAN 4" in rpp
    assert "AUXRECV 0 0 1.000000 0 0 0 0 0 2 -1:U 31 -1 ''" in rpp
    lines = rpp.splitlines()
    vst_i = next(i for i, ln in enumerate(lines) if "Pro-C 2" in ln)
    con = base64.b64decode(lines[vst_i + 1].strip())
    assert struct.unpack_from("<I", con, 8)[0] == 4


def test_mixer_fidelity_pregain_phase_dualpan_master_fixed_tempo_and_samplerate(tmp_path: Path) -> None:
    """Verify Pre-Gain (<VOLENV), Phase Invert (IPHASE 1), Combined Panner (PANMODE 6), Master vol/mute, Fixed Tempo, and AudioSampleRate."""
    # Combined Panner blob: L=0.25 (-0.5), R=0.75 (+0.5)
    comb_pan_blob = struct.pack("<ffIII", 0.25, 0.75, 4, 2, 0)
    # InputGain = 16383.5 + (6/48)*16383.5 = +6.0 dB (~2.0 linear)
    ig_plus6 = 16383.5 * (1.0 + 6.0 / 48.0)
    tr_mixer = (
        _nr_name("Guitar")
        + _nr_dict("InputGain", [_nr_f64("Value", ig_plus6)])
        + _nr_i64("InputPhase", 1)
        + _nr_vol(-3.0)
        + b"SummingMode\x00"
        + b"Stereo Combined Panner\x00"
        + b"audioComponent\x00\x00\x02\x00\x07"
        + struct.pack(">I", len(comb_pan_blob))
        + comb_pan_blob
    )
    tr_ev = _arch_obj("MAudioTrackEvent", _arch_obj("MListNode", _cstr_bom("Guitar")) + _arch_obj("MAudioTrack", tr_mixer))
    # System Output Channels folder with Master volume -6.0 dB and Mute=1
    master_dev = _arch_obj(
        "MDeviceTrackEvent",
        _nr_name("Stereo Out") + _nr_vol(-6.0) + _nr_i64("Mute", 1) + b"OutputChannel\x00",
    )
    sys_folder = _arch_obj("MFolderTrack", _arch_obj("MTrackList", _cstr_bom("Input/Output Channels") + master_dev))
    # Tempo track with inactive 120 BPM point + Fixed Tempo flag=1 at 129.0 BPM
    tempo_body = struct.pack(">IfddHfH", 1, 0.5, 0.0, 0.0, 0, 129.0, 1)
    tempo_ev = _arch_obj("MTempoTrackEvent", tempo_body)
    sr_blob = b"AudioSampleRate\x00\x00\x00\x00\x05Type\x00\x00\x01\x00\x00\x00\x00\x00\x00\x00\x04Float\x00\x00\x04" + struct.pack(">d", 44100.0)

    arr = _arch_obj("MTrackList", _cstr_bom("") + tr_ev + sys_folder) + tempo_ev
    cpr = tmp_path / "mixer_fidelity.cpr"
    cpr.write_bytes(_make_cpr(arr, extra_tail=sr_blob))

    ir = parse_cpr(cpr)
    assert ir.sample_rate == 44100
    assert abs(ir.tempos[0].bpm - 129.0) < 1e-4
    assert abs(ir.master_volume_db - (-6.0)) < 1e-4
    assert ir.master_mute is True
    tr = ir.tracks[0]
    assert tr.phase_invert is True
    assert abs(tr.input_gain_db - 6.0) < 0.05
    assert tr.pan_mode == 6 and abs(tr.dual_pan_l - (-0.5)) < 1e-4 and abs(tr.dual_pan_r - 0.5) < 1e-4

    rpp = emit_rpp(ir, catalog=VstCatalog(), include_vst_state=False)
    assert "SAMPLERATE 44100 1 0" in rpp
    assert "TEMPO 129.000000 4 4" in rpp
    assert "MASTER_VOLUME 0.501187 0 -1 -1 0" in rpp
    assert "MASTERMUTESOLO 1" in rpp
    assert "PANMODE 6" in rpp
    assert "IPHASE 1" in rpp
    assert "<VOLENV\n" in rpp


def test_vst2_catalog_fuid_resolution_remap_and_fbch_chunks(tmp_path: Path) -> None:
    """Verify REAPER VST2 .dll indexing, '565354' wrapper FUID match, FBCh unwrapping, and custom plugin_map."""
    ini = tmp_path / "reaper-vstplugins64.ini"
    ini.write_text(
        "Addictive_Drums_2_x64.dll=005828AE296DCF01,2017543218,Addictive Drums 2 (XLN Audio) (18 out)!!!VSTi\n"
        "Guitar_Rig_7.vst3=00E124A27DE0D901,1145777300{5653544E692454677569746172207269,Guitar Rig 7 (Native Instruments)\n",
        encoding="utf-8",
    )
    pmap = tmp_path / "plugin_map.yaml"
    pmap.write_text('"Guitar Rig 6": "Guitar Rig 7"\n', encoding="utf-8")

    cat = VstCatalog.load_default(vst_ini=ini, include_steinberg_cache=False, plugin_map=pmap)
    # 2017543218 == 0x78414432 == b'xAD2'
    ad2 = cat.resolve("56535478414432616464696374697665", "Addictive Drums 2", is_instrument_hint=True)
    assert ad2.is_vst2 is True
    assert ad2.fourid == 2017543218
    assert ad2.dll_name == "Addictive_Drums_2_x64.dll"
    assert ad2.rpp_vst_name.startswith("VSTi: ")
    assert ad2.rpp_id_token.startswith("2017543218<")

    gr6 = cat.resolve("5653544E694752360000000000000000", "Guitar Rig 6")
    assert gr6.dll_name == "Guitar_Rig_7.vst3" and gr6.is_vst2 is False

    # Build a synthetic VstW + CcnK/FBCh blob and verify REAPER VST2 3-block chunk encoding
    opaque = b"COTTAD2StateVersion\x003\x00"
    fxb = b"CcnK" + struct.pack(">I", 152 + len(opaque)) + b"FBCh" + (b"\x00" * 144) + struct.pack(">I", len(opaque)) + opaque
    vstw = b"VstW" + (b"\x00" * 12) + fxb
    hdr, chk, ftr = encode_reaper_vst2_chunks(ad2.fourid, vstw, num_inputs=0, num_outputs=4)
    assert hdr[:8] == struct.pack("<I", ad2.fourid) + b"\xee\x5e\xed\xfe"
    assert chk == opaque
    assert len(ftr) == 6

    proj = ProjectIR(
        name="vst2_test",
        source_path="vst2.cpr",
        tracks=[Track(name="Drums", kind="instrument", plugin_chain=[PluginInstance(name="Addictive Drums 2", guid="56535478414432616464696374697665", is_instrument=True, component_state=vstw, num_outputs=4)])],
    )
    rpp = emit_rpp(proj, catalog=cat, include_vst_state=True)
    assert 'Addictive_Drums_2_x64.dll' in rpp
    assert base64.b64encode(opaque).decode("ascii") in rpp


def test_midi_aftertouch_sysex_rack_channel_and_relative_audio(tmp_path: Path) -> None:
    """Verify MIDI Channel/Poly Aftertouch + SysEx emission & SMF export, exact Rack IDString/channel, and relative audio paths."""
    audio_dir = tmp_path / "Audio"
    audio_dir.mkdir()
    wav_file = audio_dir / "vox.wav"
    wav_file.write_bytes(b"RIFF")

    proj = ProjectIR(
        name="p2_full",
        source_path=str(tmp_path / "p2.cpr"),
        tracks=[
            Track(
                name="Keys",
                kind="midi",
                midi_parts=[
                    MidiPart(
                        name="P1",
                        start_tick=0.0,
                        length_ticks=960.0,
                        notes=[MidiNote(0.0, 480.0, 0, 60, 100)],
                        aftertouches=[
                            MidiAftertouch(tick=120.0, channel=0, value=90, pitch=None),
                            MidiAftertouch(tick=240.0, channel=0, value=75, pitch=60),
                        ],
                        sysex_events=[MidiSysEx(tick=0.0, data=b"\xf0\x7e\x7f\x09\x01\xf7")],
                    )
                ],
            ),
            Track(
                name="Vox",
                kind="audio",
                audio_events=[
                    AudioEvent(
                        name="vox",
                        start_tick=0.0,
                        length_frames=48000.0,
                        fade_in_sec=0.1,
                        fade_out_sec=0.2,
                        fade_in_curve=0.75,
                        fade_out_curve=0.25,
                        clip=AudioClipRef(name="vox", file_path=str(wav_file)),
                    )
                ],
            ),
        ],
    )
    out_rpp = write_rpp(proj, tmp_path / "p2.rpp", catalog=VstCatalog(), include_vst_state=False, relative_audio=True)
    rpp = out_rpp.read_text(encoding="utf-8")
    assert "d0 5a 00" in rpp  # Channel Pressure value 90 (0x5a)
    assert "a0 3c 4b" in rpp  # Poly Aftertouch pitch 60 (0x3c), value 75 (0x4b)
    assert "<X 0 0" in rpp and base64.b64encode(b"\xf0\x7e\x7f\x09\x01\xf7").decode("ascii") in rpp
    assert 'FILE "Audio/vox.wav"' in rpp
    assert "FADEIN 1 0.100000 0 1 0 0.5000 0" in rpp
    assert "FADEOUT 1 0.200000 0 1 0 -0.5000 0" in rpp

    mid_path = export_ir_to_midi(proj, tmp_path / "p2.mid")
    mf = mido.MidiFile(str(mid_path))
    types = [m.type for t in mf.tracks for m in t]
    assert "aftertouch" in types and "polytouch" in types and "sysex" in types


def test_midi_diff_endpoint_quantization_tolerance(tmp_path: Path) -> None:
    """When start rounds +1 tick and end rounds -1 tick, both endpoints are within +/-1 tick even though duration differs by 2."""
    from cubase2reaper.verify.midi_diff import compare_midi

    def _write_single_note(path: Path, start: int, dur: int) -> None:
        mf = mido.MidiFile(ticks_per_beat=480)
        tr = mido.MidiTrack()
        mf.tracks.append(tr)
        tr.append(mido.MetaMessage("set_tempo", tempo=500000, time=0))
        tr.append(mido.Message("note_on", channel=0, note=60, velocity=80, time=start))
        tr.append(mido.Message("note_off", channel=0, note=60, velocity=0, time=dur))
        mf.save(str(path))

    ref = tmp_path / "ref.mid"
    cand = tmp_path / "cand.mid"
    # ref: [100, 300] (dur 200); cand: [101, 299] (dur 198) -> d_start=1, d_end=1, d_dur=2
    _write_single_note(ref, 100, 200)
    _write_single_note(cand, 101, 198)
    rep = compare_midi(ref, cand, tick_tolerance=1)
    assert rep.status == "WARN"
    assert rep.mismatched_notes == 0
    assert rep.max_start_tick_delta == 1
    assert rep.max_duration_tick_delta == 2

    # Out of tolerance: cand end=298 -> d_end=2 > 1 -> FAIL
    cand_bad = tmp_path / "cand_bad.mid"
    _write_single_note(cand_bad, 101, 197)
    rep_bad = compare_midi(ref, cand_bad, tick_tolerance=1)
    assert rep_bad.status == "FAIL"
    assert rep_bad.mismatched_notes == 1
