"""Unit tests for Multi-out VSTi routing, VST Instrument Rack, and VST3 <PARMENV> automation."""

from __future__ import annotations

import base64
import struct
from pathlib import Path

from cubase2reaper.cpr.parser import CUBASE_VST_PARAM_BASE, parse_cpr
from cubase2reaper.rpp.emitter import emit_rpp
from cubase2reaper.rpp.vst_catalog import VstCatalog, VstCatalogEntry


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


def _nr_name(text: str) -> bytes:
    return _nr_dict("Name", [_nr_str("String", text)])


def _nr_vol(db: float) -> bytes:
    return _nr_dict("Volume", [_nr_f64("Value", 0.789 if db > -140.0 else 0.0), _nr_f64("AnchorValue", db)])


def _nr_plugin_blob(
    guid: str,
    name: str,
    comp_state: bytes,
    *,
    is_synth: bool = False,
    runtime_id: int = 100,
    bypass: bool = False,
) -> bytes:
    prefix = b"Synth Slot\x00" if is_synth else b""
    ac = b"audioComponent\x00\x00\x02\x00\x07" + struct.pack(">I", len(comp_state)) + comp_state
    ec = b"editController\x00\x00\x02\x00\x07" + struct.pack(">I", 0)
    return (
        _nr_i64("RuntimeID", runtime_id)
        + prefix
        + _nr_dict("Plugin UID", [_nr_str("GUID", guid)])
        + _nr_str("Original Plugin Name", name)
        + ac
        + ec
        + _nr_i64("Active", 1)
        + _nr_i64("Bypass", 1 if bypass else 0)
    )


def _arch_obj(cls_name: str, body: bytes, ver: int = 1) -> bytes:
    cname = cls_name.encode("ascii") + b"\x00"
    return struct.pack(">II", 0xFFFFFFFF, len(cname)) + cname + struct.pack(">HI", ver, len(body)) + body


def _make_cpr(arr_body: bytes, dev_body: bytes = b"") -> bytes:
    def _section(name: str, root_cls: str, arch_body: bytes) -> bytes:
        rc = root_cls.encode("ascii")
        root_b = _cstr_nul(name) + struct.pack(">I", len(rc)) + rc
        arch_chunk = b"ARCH" + struct.pack(">I", len(arch_body)) + arch_body
        root_chunk = b"ROOT" + struct.pack(">I", len(root_b)) + root_b
        return root_chunk + arch_chunk

    ver_arch = _arch_obj("PAppVersion", b"Cubase\x00Version 14.0.10\x00WIN64\x00UTF-8\x00", ver=2)
    arr_arch = _arch_obj("PArrangement", arr_body, ver=3)
    payload = b"NUND" + _section("Version", "PAppVersion", ver_arch) + _section("Arrangement1", "PArrangement", arr_arch)
    if dev_body:
        dev_arch = _arch_obj("PDevices", dev_body, ver=1)
        payload += _section("Devices", "PDevices", dev_arch)
    return b"RIFF" + struct.pack(">I", len(payload)) + payload


def _make_midi_part_event(pitch: int = 60, tick: float = 0.0) -> bytes:
    ev = (
        bytes([0x90])
        + struct.pack(">d", tick)
        + bytes([0, pitch, 100])
        + struct.pack(">HHH", 0, 0, 0)
        + struct.pack(">d", 480.0)
        + (b"\x00" * 16)
        + bytes([64])
    )
    mp_body = _cstr_bom("Part1") + (b"\x00" * 12) + struct.pack(">IB", 1, 0) + ev
    mpe_body = struct.pack(">Hddd", 0, 0.0, 960.0, 0.0) + _arch_obj("MMidiPart", mp_body)
    return _arch_obj("MMidiPartEvent", mpe_body)


def _make_auto_lane(
    points: list[tuple[float, float]],
    *,
    at_tag: int | None = None,
    at_path: str = "",
    raw_pid: int = 0x0401,
    shte_ref: int | None = None,
    bare_ref: int | None = None,
) -> bytes:
    pes = b"".join(
        _arch_obj("MParamEvent", struct.pack(">df", t, v) + (b"\x00" * 6))
        for t, v in points
    )
    list_body = b"\x00" * 16 + pes
    children = _arch_obj("MAutoListNode", list_body)
    if at_tag is not None:
        if at_tag == 2:
            at_body = struct.pack(">HI", 1, 2) + (b"\x00" * 8)
        else:
            pb = at_path.encode("utf-8") + b"\x00"
            at_body = struct.pack(">HII", 1, at_tag, len(pb)) + pb + (b"\x00" * 4)
        children += _arch_obj("MAutomationTrack", at_body)
    if shte_ref is not None:
        tail_prefix = b"\x00\x00\x00\x01shtE\x00\x01\xff\xff\xff\xff\x11\x22\x33\x44" + struct.pack(">I", shte_ref)
        tail = tail_prefix + (b"\x00" * 16) + struct.pack(">I", raw_pid) + (b"\x00" * 6)
    elif bare_ref is not None:
        tail = b"\x00\x00\x00\x00" + struct.pack(">I", bare_ref) + (b"\x00" * 16) + struct.pack(">I", raw_pid) + (b"\x00" * 6)
    else:
        tail = (b"\x00" * 16) + struct.pack(">I", raw_pid) + (b"\x00" * 6)
    return _arch_obj("MAutomationTrackEvent", children + tail)


def _test_catalog() -> VstCatalog:
    cat = VstCatalog()
    dexed = VstCatalogEntry("Dexed.vst3", 475117838, "ABCDEF019182FAEB4447534244657864", "Dexed (Digital Suburban)", True)
    ott = VstCatalogEntry("OTT.vst3", 1090028261, "565354586654546F7474000000000000", "OTT (Xfer Records)", False)
    for e in (dexed, ott):
        cat.by_guid[e.guid] = e
        cat._register_name_aliases(e)
    return cat


def test_multiout_instrument_track_with_sparse_indices_and_folder_closure(tmp_path: Path) -> None:
    """Verify Multi-out Instrument Track splits sub-outputs, maps NCHAN/data_con/AUXRECV, and preserves folder depth."""
    dexed_guid = "ABCDEF019182FAEB4447534244657864"
    ott_guid = "565354586654546F7474000000000000"
    ott_state = struct.pack("<20f", *([0.5] * 19 + [0.0]))

    # Build MInstrumentTrack with host Out 0 + sparse sub-outputs Out 1 (Kick) and Out 3 (Snare with OTT)
    slot_type = _cstr_nul("SlotType") + b"\x00\x02\x00\x00" + struct.pack(">q", 0)
    host_blob = (
        _nr_name("Drums")
        + _nr_vol(-1.5)
        + _nr_i64("Bus UID", 100)
        + _nr_plugin_blob(dexed_guid, "Dexed", b"DEXED_STATE", is_synth=True, runtime_id=10)
        + _cstr_nul("Output Channels")
        + _nr_i64("Output Index", 0)
        + _nr_name("Drums")
        + _nr_vol(-1.5)
        + _nr_i64("Bus UID", 100)
        # Sub-output 1 -> stereo ch 3/4 (src_chan=2)
        + _nr_i64("Output Index", 1)
        + _nr_name("Kick Out")
        + _nr_vol(-3.0)
        + _nr_i64("Bus UID", 101)
        # Sub-output 3 (skipped index 2!) -> stereo ch 7/8 (src_chan=6) with its own OTT insert FX
        + _nr_i64("Output Index", 3)
        + _nr_name("Snare Out")
        + _nr_vol(-2.0)
        + _nr_i64("Bus UID", 103)
        + _cstr_nul("InsertFolder")
        + _nr_plugin_blob(ott_guid, "OTT", ott_state, is_synth=False, runtime_id=20)
        + slot_type
    )
    inst_ev = _arch_obj(
        "MInstrumentTrackEvent",
        _arch_obj("MListNode", _cstr_bom("Drums") + (b"\x00" * 12) + _make_midi_part_event(36))
        + _arch_obj("MInstrumentTrack", host_blob),
    )
    folder = _arch_obj("MFolderTrack", _arch_obj("MTrackList", _cstr_bom("DrumGroup") + inst_ev))
    arr = _arch_obj("MTrackList", _cstr_bom("") + folder)
    cpr_path = tmp_path / "multiout_folder.cpr"
    cpr_path.write_bytes(_make_cpr(arr))

    ir = parse_cpr(cpr_path)
    assert [t.name for t in ir.tracks] == ["DrumGroup", "Drums", "Kick Out", "Snare Out"]
    assert [t.kind for t in ir.tracks] == ["folder", "instrument", "instrument_out", "instrument_out"]
    # Folder opens at DrumGroup (+1) and closes cleanly at the LAST sub-output Snare Out (-1)
    assert [t.folder_depth for t in ir.tracks] == [1, 0, 0, -1]

    host_tr, kick_tr, snare_tr = ir.tracks[1], ir.tracks[2], ir.tracks[3]
    # Sparse max output_index = 3 -> (3 + 1) * 2 = 8 channels
    assert host_tr.num_channels == 8
    assert len(host_tr.plugin_chain) == 1
    assert host_tr.plugin_chain[0].name == "Dexed"
    assert host_tr.plugin_chain[0].num_outputs == 8
    # Sub-output insert FX stays isolated on Snare Out and never leaks into host track
    assert kick_tr.plugin_chain == []
    assert [p.name for p in snare_tr.plugin_chain] == ["OTT"]

    rpp = emit_rpp(ir, catalog=_test_catalog(), include_vst_state=True)
    assert "NCHAN 8" in rpp
    assert "AUXRECV 1 0 1.000000 0 0 0 0 2 0 -1:U 31 -1 ''" in rpp
    assert "AUXRECV 1 0 1.000000 0 0 0 0 6 0 -1:U 31 -1 ''" in rpp

    # Verify REAPER data_con binary routing header encodes num_outputs=8 with 1-to-1 channel masks
    rpp_lines = rpp.splitlines()
    vst_i = next(i for i, ln in enumerate(rpp_lines) if "Dexed.vst3" in ln)
    con_bytes = base64.b64decode(rpp_lines[vst_i + 1].strip())
    num_in = struct.unpack_from("<I", con_bytes, 8)[0]
    num_out = struct.unpack_from("<I", con_bytes, 12 + num_in * 8)[0]
    assert num_in == 0 and num_out == 8


def test_vst_parmenv_with_slot_disambiguation_and_shte_backref(tmp_path: Path) -> None:
    """Verify Synth + multi-slot Insert <PARMENV> binding, shtE back-reference resolution, and Panner/Mute recovery."""
    dexed_guid = "ABCDEF019182FAEB4447534244657864"
    ott_guid = "565354586654546F7474000000000000"
    ott_state = struct.pack("<20f", *([0.5] * 19 + [0.0]))
    slot_type = _cstr_nul("SlotType") + b"\x00\x02\x00\x00" + struct.pack(">q", 0)

    # Track has 1 Synth (Dexed) + TWO distinct OTT instances in Insert Slot 1 and Insert Slot 2
    inst_blob = (
        _nr_name("Lead")
        + _cstr_nul("InsertFolder")
        + _nr_plugin_blob(ott_guid, "OTT", ott_state, is_synth=False, runtime_id=101)
        + slot_type
        + _nr_plugin_blob(ott_guid, "OTT", ott_state, is_synth=False, runtime_id=102)
        + slot_type
        + _nr_plugin_blob(dexed_guid, "Dexed", b"DEXED_STATE", is_synth=True, runtime_id=100)
    )

    # Build automation lanes; calculate exact ARCH body offset for shtE back-reference!
    list_node = _arch_obj("MListNode", _cstr_bom("Lead") + (b"\x00" * 12) + _make_midi_part_event(60))
    mit_node = _arch_obj("MInstrumentTrack", inst_blob)

    lane_synth = _make_auto_lane(
        [(0.0, 0.2), (480.0, 0.9)],
        at_tag=7,
        at_path=f"Slot\\{dexed_guid}-0",
        raw_pid=CUBASE_VST_PARAM_BASE + 48,  # Cutoff
    )
    lane_ott1 = _make_auto_lane(
        [(0.0, 0.1), (480.0, 0.8)],
        at_tag=7,
        at_path=f"Inserts\\Slot\\{ott_guid}-0",
        raw_pid=CUBASE_VST_PARAM_BASE + 0,  # Depth on Slot 1
    )
    lane_ott2 = _make_auto_lane(
        [(0.0, 0.3), (480.0, 0.7)],
        at_tag=7,
        at_path=f"Inserts\\Slot 2\\{ott_guid}-00",
        raw_pid=CUBASE_VST_PARAM_BASE + 3,  # Out Gain on Slot 2
    )
    lane_pan = _make_auto_lane([(0.0, 0.0), (480.0, 1.0)], at_tag=7, at_path="Panner", raw_pid=0x1069)
    lane_vol = _make_auto_lane([(0.0, 0.5), (480.0, 0.789)], at_tag=2, raw_pid=0x0401)

    # Assemble first pass inside PArrangement (matching real ARCH body offsets!) to locate exact offsets
    pre_auto_prefix = list_node + mit_node
    arr_hdr_probe = _arch_obj(
        "PArrangement",
        _arch_obj(
            "MTrackList",
            _cstr_bom("")
            + _arch_obj(
                "MInstrumentTrackEvent",
                pre_auto_prefix + _arch_obj("MAutomationNode", lane_synth + lane_ott1 + lane_ott2 + lane_pan + lane_vol),
            ),
        ),
        ver=3,
    )
    synth_at_off = arr_hdr_probe.index(b"MAutomationTrack\x00")
    # Convert class-name position -> ARCH tag offset (tag is 8 bytes before class name: 4B tag + 4B name_len)
    synth_at_tag = synth_at_off - 8
    vol_at_marker = struct.pack(">HI", 1, 2) + (b"\x00" * 8)
    vol_at_body = arr_hdr_probe.index(vol_at_marker)
    vol_at_ref = vol_at_body - 4

    # Add two deduplicated lanes:
    # 1) shtE back-ref to Synth MAutomationTrack -> Dexed Output (ParamID=50)
    # 2) bare 34B back-ref to channel tag=2 MAutomationTrack -> Track Mute (0x0403)
    lane_synth_shte = _make_auto_lane(
        [(0.0, 0.8), (480.0, 0.4)],
        shte_ref=synth_at_tag,
        raw_pid=CUBASE_VST_PARAM_BASE + 50,
    )
    lane_mute_bare = _make_auto_lane(
        [(0.0, 1.0), (480.0, 0.0)],
        bare_ref=vol_at_ref,
        raw_pid=0x0403,
    )

    full_auto = _arch_obj(
        "MAutomationNode",
        lane_synth + lane_ott1 + lane_ott2 + lane_pan + lane_vol + lane_synth_shte + lane_mute_bare,
    )
    arr = _arch_obj(
        "MTrackList",
        _cstr_bom("") + _arch_obj("MInstrumentTrackEvent", pre_auto_prefix + full_auto),
    )
    cpr_path = tmp_path / "parmenv_slots.cpr"
    cpr_path.write_bytes(_make_cpr(arr))

    ir = parse_cpr(cpr_path)
    tr = ir.tracks[0]
    vst_lanes = [l for l in tr.automations if l.param_type == "vst_param"]
    assert len(vst_lanes) == 4
    assert [(l.plugin_is_instrument, l.plugin_slot_index, l.vst_param_id) for l in vst_lanes] == [
        (True, None, 48),
        (False, 1, 0),
        (False, 2, 3),
        (True, None, 50),
    ]
    assert {l.param_type for l in tr.automations} == {"vst_param", "pan", "volume", "mute"}

    rpp = emit_rpp(ir, catalog=_test_catalog(), include_vst_state=True)
    # Verify exact placement: Dexed owns -1:48 and -1:50; OTT Slot 1 owns -1:0; OTT Slot 2 owns -1:3
    vst_blocks = rpp.split("BYPASS 0 0 0")[1:]
    assert len(vst_blocks) == 3
    assert "Dexed.vst3" in vst_blocks[0]
    assert "<PARMENV -1:48 0 1 0.5" in vst_blocks[0]
    assert "<PARMENV -1:50 0 1 0.5" in vst_blocks[0]
    assert "OTT.vst3" in vst_blocks[1]
    assert "<PARMENV -1:0 0 1 0.5" in vst_blocks[1]
    assert "<PARMENV -1:3 0 1 0.5" not in vst_blocks[1]
    assert "OTT.vst3" in vst_blocks[2]
    assert "<PARMENV -1:3 0 1 0.5" in vst_blocks[2]
    assert "<PARMENV -1:0 0 1 0.5" not in vst_blocks[2]
    assert "<PANENV2" in rpp and "<VOLENV2" in rpp and "<MUTEENV" in rpp


def test_vst_instrument_rack_midi_routing(tmp_path: Path) -> None:
    """Verify Devices -> Synth Rack hosts are extracted and MMidiTrackEvent routes MIDI-only to matching host."""
    dexed_guid = "ABCDEF019182FAEB4447534244657864"
    midi_ev = _arch_obj(
        "MMidiTrackEvent",
        _arch_obj("MListNode", _cstr_bom("Dexed_Ch1") + (b"\x00" * 12) + _make_midi_part_event(64))
        + _arch_obj("MMidiTrack", _nr_name("Dexed_Ch1")),
    )
    rack_folder = _arch_obj(
        "MFolderTrack",
        _arch_obj("MTrackList", _cstr_bom("VST Instruments") + _arch_obj("MDeviceTrackEvent", b"\x00" * 16)),
    )
    arr = _arch_obj("MTrackList", _cstr_bom("") + midi_ev + rack_folder)
    dev_body = (
        _cstr_nul("Synth Rack")
        + _nr_plugin_blob(dexed_guid, "Dexed", b"DEXED_RACK", is_synth=True, runtime_id=500)
        + _cstr_nul("Output Channels")
        + _nr_i64("Output Index", 0)
        + _nr_name("Dexed Rack")
    )
    cpr_path = tmp_path / "rack.cpr"
    cpr_path.write_bytes(_make_cpr(arr, dev_body=dev_body))

    ir = parse_cpr(cpr_path)
    assert [t.kind for t in ir.tracks] == ["midi", "instrument"]
    assert ir.tracks[0].main_send is False
    assert len(ir.tracks[0].sends) == 1
    assert ir.tracks[0].sends[0].src_chan == -1
    assert ir.tracks[0].sends[0].dest_track_index == 1

    rpp = emit_rpp(ir, catalog=_test_catalog(), include_vst_state=True)
    assert "MAINSEND 0 0" in rpp
    assert "AUXRECV 0 0 1.000000 0 0 0 0 -1 0 -1:U 0 -1 ''" in rpp
