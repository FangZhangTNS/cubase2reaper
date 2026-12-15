"""Unit & regression tests for M2: VST3 catalog/state chunks, FX ordering, sends, and automation."""

from __future__ import annotations

import base64
import struct
from pathlib import Path

import pytest

from cubase2reaper.cpr.parser import parse_cpr
from cubase2reaper.ir.model import (
    AutomationLane,
    AutomationPoint,
    PluginInstance,
    ProjectIR,
    SendRoute,
    TempoPoint,
    Track,
)
from cubase2reaper.rpp.emitter import emit_rpp, encode_reaper_vst3_chunks
from cubase2reaper.rpp.vst_catalog import VstCatalog


def test_vst_catalog_loads_reaper_ini_and_steinberg_xml(tmp_path: Path) -> None:
    ini = tmp_path / "reaper-vstplugins64.ini"
    ini.write_text(
        "[vstcache]\n"
        "AGTC.vst3=007EED553A8BD601,1852197357{56535441677463616D706C6520677569,Ample Guitar TC (Ample Sound)!!!VSTi\n",
        encoding="utf-8",
    )
    xml = tmp_path / "vst3plugins.xml"
    xml.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<plugins>"
        "<plugin><path>C:/Program Files/Common Files/VST3/FabFilter Pro-Q 3.vst3</path><vendor>FabFilter</vendor>"
        "<class><cid>72C4DB717A4D459AB97E51745D84B39D</cid><category>Audio Module Class</category>"
        "<name>Pro-Q 3</name><subCategories>Fx|EQ</subCategories><vendor>FabFilter</vendor></class></plugin>"
        "<plugin><path>C:/Program Files/Common Files/VST3/Pianoteq 9.vst3</path><vendor>Modartt</vendor>"
        "<class><cid>565354507439717069616E6F74657120</cid><category>Audio Module Class</category>"
        "<name>Pianoteq 9</name><subCategories>Instrument|Piano</subCategories><vendor>Modartt</vendor></class></plugin>"
        "</plugins>",
        encoding="utf-8",
    )

    cat = VstCatalog()
    assert cat.load_reaper_vst_ini(ini) == 1
    assert cat.load_steinberg_vst3_xml(xml) == 2

    e_agtc = cat.resolve("56535441677463616D706C6520677569", "custom_name")
    assert e_agtc.rpp_vst_name == "VST3i: Ample Guitar TC (Ample Sound)"
    assert e_agtc.rpp_id_token == "1852197357{56535441677463616D706C6520677569}"
    assert e_agtc.is_instrument is True

    e_pq = cat.resolve("72C4DB717A4D459AB97E51745D84B39D", "Pro-Q 3")
    assert e_pq.rpp_vst_name == "VST3: Pro-Q 3 (FabFilter)"
    assert e_pq.dll_name == "FabFilter Pro-Q 3.vst3"
    assert e_pq.is_instrument is False


def test_encode_reaper_vst3_chunks_layout() -> None:
    comp = b"VstW\x00\x00\x00\x08hello_preset"
    ctrl = b"ctrl_data"
    con, chunk = encode_reaper_vst3_chunks(comp, ctrl, num_inputs=0, num_outputs=2)

    assert con[:8] == b":\xfbA+\xee^\xed\xfe"
    nin, nout = struct.unpack_from("<II", con, 8)
    assert (nin, nout) == (0, 2)
    declared_chunk_len = struct.unpack_from("<I", con, 16 + 16)[0]
    assert declared_chunk_len == len(chunk)

    comp_len, flag = struct.unpack_from("<II", chunk, 0)
    assert comp_len == len(comp) and flag == 1
    assert chunk[8 : 8 + comp_len] == comp
    ctrl_len, ctrl_flag = struct.unpack_from("<II", chunk, 8 + comp_len)
    assert ctrl_len == len(ctrl) and ctrl_flag == 0
    assert chunk[16 + comp_len :] == ctrl


def test_emit_rpp_fx_ordering_auxrecv_and_automation(tmp_path: Path) -> None:
    xml = tmp_path / "vst3plugins.xml"
    xml.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<plugins>"
        "<plugin><path>C:/VST3/Pro-Q 3.vst3</path><vendor>FabFilter</vendor>"
        "<class><cid>72C4DB717A4D459AB97E51745D84B39D</cid><category>Audio Module Class</category>"
        "<name>Pro-Q 3</name><subCategories>Fx|EQ</subCategories></class></plugin>"
        "<plugin><path>C:/VST3/Pianoteq 9.vst3</path><vendor>Modartt</vendor>"
        "<class><cid>565354507439717069616E6F74657120</cid><category>Audio Module Class</category>"
        "<name>Pianoteq 9</name><subCategories>Instrument|Piano</subCategories></class></plugin>"
        "</plugins>",
        encoding="utf-8",
    )
    cat = VstCatalog()
    cat.load_steinberg_vst3_xml(xml)

    # Intentionally place FX before Instrument (as Cubase serializes) to verify REAPER emitter reorders VST3i first
    proj = ProjectIR(
        name="m2_test",
        source_path="m2.cpr",
        tempos=[TempoPoint(tick=0.0, bpm=120.0)],
        tracks=[
            Track(
                name="LeadPiano",
                kind="instrument",
                plugin_chain=[
                    PluginInstance(name="Pro-Q 3", guid="72C4DB717A4D459AB97E51745D84B39D", component_state=b"eq_state"),
                    PluginInstance(name="Pianoteq 9", guid="565354507439717069616E6F74657120", is_instrument=True, component_state=b"piano_state"),
                ],
                sends=[SendRoute(dest_name="ReverbBus", level_db=-6.0, pre_fader=False, enabled=True)],
                automations=[
                    AutomationLane(param_type="volume", points=[AutomationPoint(tick=0.0, value=0.789), AutomationPoint(tick=960.0, value=0.5)]),
                    AutomationLane(param_type="pan", points=[AutomationPoint(tick=0.0, value=0.25)]),
                ],
            ),
            Track(name="ReverbBus", kind="fx"),
        ],
        master_plugins=[
            PluginInstance(name="Pro-Q 3", guid="72C4DB717A4D459AB97E51745D84B39D", component_state=b"master_eq"),
        ],
        master_automations=[
            AutomationLane(param_type="volume", points=[AutomationPoint(tick=480.0, value=0.789)]),
        ],
    )

    rpp = emit_rpp(proj, catalog=cat, include_vst_state=True)
    # Instrument MUST precede Audio FX inside track FXCHAIN
    idx_inst = rpp.index('"VST3i: Pianoteq 9 (Modartt)"')
    idx_fx = rpp.index('"VST3: Pro-Q 3 (FabFilter)"', idx_inst)
    assert idx_inst < idx_fx
    assert "<MASTERFXLIST" in rpp
    assert "<MASTERVOLENV2" in rpp
    assert "<VOLENV2" in rpp
    assert "<PANENV2" in rpp
    assert "AUXRECV 0 0 0.501187" in rpp
    # Verify base64 state chunk decodes cleanly
    b64_piano = base64.b64encode(encode_reaper_vst3_chunks(b"piano_state")[1]).decode("ascii")
    assert b64_piano in rpp


def test_local_multi_vst_extraction() -> None:
    import yaml

    cfg_path = Path(__file__).resolve().parents[1] / "fixtures.local.yaml"
    if not cfg_path.is_file():
        pytest.skip("Local fixtures.local.yaml not present")
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    item = next((f for f in (cfg.get("fixtures") or []) if f.get("id") == "golden_multi_vst"), None)
    if not item:
        pytest.skip("golden_multi_vst not configured in fixtures.local.yaml")

    cpr = Path(item["cpr"])
    if not cpr.is_file():
        pytest.skip("Local multi-VST CPR fixture not present")
    proj = parse_cpr(cpr)
    assert proj.warnings == []
    all_guids = {p.guid for t in proj.tracks for p in t.plugin_chain}
    for expected_guid in item.get("expected_guids") or []:
        assert expected_guid in all_guids
    assert sum(len(a.points) for a in proj.master_automations) >= 1


def test_vst_catalog_compat_redirect_and_v3_to_v4_vc2_unwrap(tmp_path: Path) -> None:
    """Verify IPluginCompatibility redirect, legacy fourid=0 upgrade, data_con pin masks, and VstW->VC2! unwrap."""
    ini = tmp_path / "reaper-vstplugins64.ini"
    ini.write_text(
        "Kontakt_8.vst3=0029,952745140{5653544E694B386B6F6E74616B742038,Kontakt 8 (Native Instruments)!!!VSTi\n"
        "AGTC.vst3=002B,1147004234{ABCDEF019182FAEB4170736441677463,Ample Guitar TC (Ample Sound)!!!VSTi\n"
        "AmpliTube_5.vst3=0040,1566108953{56535441746235616D706C6974756265,AmpliTube 5 (IK Multimedia)\n"
        "5653544E6924446B6F6E74616B740000=5653544E694B386B6F6E74616B742038 - Kontakt_8.vst3/IPluginCompatibility\n",
        encoding="utf-8",
    )
    xml = tmp_path / "vst3plugins.xml"
    xml.write_text(
        "<vst3plugins><plugin><path>C:/VST3/AGTC.vst3</path><vendor>Ample Sound</vendor>"
        "<class><cid>56535441677463616D706C6520677569</cid><category>Audio Module Class</category>"
        "<name>Ample Guitar TC</name><subCategories>Instrument</subCategories></class></plugin></vst3plugins>",
        encoding="utf-8",
    )
    cat = VstCatalog()
    cat.load_reaper_vst_ini(ini)
    cat.load_steinberg_vst3_xml(xml)

    # 1. IPluginCompatibility legacy Kontakt -> installed Kontakt 8
    k_hit = cat.resolve("5653544E6924446B6F6E74616B740000", "Kontakt")
    assert k_hit.dll_name == "Kontakt_8.vst3"
    assert k_hit.fourid == 952745140

    # 2. Legacy v3 AGTC FUID (fourid=0 in Steinberg cache) upgrades to installed v4 JUCE AGTC
    agtc_hit = cat.resolve("56535441677463616D706C6520677569", "Ample Guitar TC", is_instrument_hint=True)
    assert agtc_hit.dll_name == "AGTC.vst3"
    assert agtc_hit.fourid == 1147004234
    assert agtc_hit.guid == "ABCDEF019182FAEB4170736441677463"

    # 3. Verify 2-in/2-out data_con header layout is 60 bytes (magic + num_in + 2*u64 + num_out + 2*u64 + len + flags)
    import struct

    con_fx, chk_fx = encode_reaper_vst3_chunks(b"amp_state", num_inputs=2, num_outputs=2)
    assert len(con_fx) == 60
    assert struct.unpack_from("<I", con_fx, 8)[0] == 2
    assert struct.unpack_from("<QQ", con_fx, 12) == (1, 2)
    assert struct.unpack_from("<I", con_fx, 28)[0] == 2
    assert struct.unpack_from("<QQ", con_fx, 32) == (1, 2)
    assert struct.unpack_from("<I", con_fx, 48)[0] == len(chk_fx)

    # 4. Verify VstW...VC2! XML state is cleanly unwrapped when targeting JUCE ABCDEF019182FAEB...
    xml_body = b'<?xml version="1.0"?><AEG_STATE Name="Custom"/>\x00'
    legacy_vstw = b"VstW\x00\x00\x00\x08" + b"\x00" * 32 + b"VC2!" + struct.pack("<I", len(xml_body) - 1) + xml_body
    proj = ProjectIR(
        name="ample_v3_v4",
        source_path="ample_v3_v4.cpr",
        tracks=[
            Track(
                name="Guitar",
                kind="instrument",
                plugin_chain=[
                    PluginInstance(
                        name="Ample Guitar TC",
                        guid="56535441677463616D706C6520677569",
                        is_instrument=True,
                        component_state=legacy_vstw,
                    )
                ],
            )
        ],
    )
    rpp = emit_rpp(proj, catalog=cat, include_vst_state=True)
    expected_vc2 = b"VC2!" + struct.pack("<I", len(xml_body) - 1) + xml_body
    _, expected_chk = encode_reaper_vst3_chunks(expected_vc2, num_inputs=0, num_outputs=2)
    assert base64.b64encode(expected_chk).decode("ascii") in rpp


def test_cpr_multi_part_offset_mute_pan_and_original_plugin_name(tmp_path: Path) -> None:
    """Verify part_pos+ev_pos-part_offset, part mute flags, SummingMode panner, SoloFlag mute, and Original Plugin Name."""
    import struct

    def cstr_z(s: str) -> bytes:
        b = s.encode("utf-8") + b"\x00"
        return struct.pack(">I", len(b)) + b

    def cstr_bom(s: str) -> bytes:
        b = s.encode("utf-8") + b"\x00\xef\xbb\xbf"
        return struct.pack(">I", len(b)) + b

    def cls_node(name: str, ver: int, body: bytes) -> bytes:
        return b"\xff\xff\xff\xff" + cstr_z(name) + struct.pack(">HI", ver, len(body)) + body

    def rec_int(key: str, val: int) -> bytes:
        return cstr_z(key) + b"\x00\x01" + struct.pack(">q", val)

    def rec_str(key: str, val: str) -> bytes:
        b = val.encode("utf-8") + b"\x00\xef\xbb\xbf"
        return cstr_z(key) + b"\x00\x08" + struct.pack(">I", len(b)) + b

    def rec_dict(key: str, entries: list[bytes]) -> bytes:
        return cstr_z(key) + b"\x00\x02\x00\x06" + struct.pack(">I", len(entries)) + b"".join(entries)

    # Note at ev_pos=240 inside part (pos=1920, len=1920, off=480) => abs_tick = 1920 + 240 - 480 = 1680 (outside! clipped!)
    # Note at ev_pos=960 inside same part => abs_tick = 1920 + 960 - 480 = 2400 (kept!)
    def make_note(ev_pos: float, pitch: int, vel: int, dur: float) -> bytes:
        return (
            bytes([0x90])
            + struct.pack(">d", ev_pos)
            + bytes([0x00, pitch, vel])
            + b"\x00\x00\x00\x00"
            + struct.pack(">H", 0)
            + struct.pack(">d", dur)
            + b"\x00" * 16
            + bytes([64])
        )

    mp_body = cstr_bom("ChorusGtr") + b"\x00" * 12 + struct.pack(">I", 2) + bytes([0]) + make_note(240.0, 60, 100, 240.0) + make_note(960.0, 64, 100, 480.0)
    # flags=0x0002 => part is muted!
    pe_body = struct.pack(">H", 0x0002) + struct.pack(">ddd", 1920.0, 1920.0, 480.0) + cls_node("MMidiPart", 2, mp_body)
    list_body = cstr_bom("LeadGtr") + cls_node("MMidiPartEvent", 2, pe_body)

    # Channel mixer blob: Renamed plugin ("LeadGtr") with Original Plugin Name ("Ample Guitar TC"), Active=0 bypass,
    # SummingMode -> Standard Panner with p0=0.85 (R70 => +0.70), SoloFlag=1 (muted)
    panner_payload = struct.pack("<ffIIf", 0.85, 0.5, 4, 2, 0.0)
    plugin_blob = (
        rec_dict("Plugin UID", [rec_str("GUID", "56535441677463616D706C6520677569")])
        + rec_str("Plugin Name", "LeadGtr")
        + rec_str("Original Plugin Name", "Ample Guitar TC")
        + b"audioComponent\x00\x00\x02\x00\x07" + struct.pack(">I", 4) + b"TEST"
        + b"editController\x00\x00\x02\x00\x07" + struct.pack(">I", 0)
        + rec_int("Active", 0)
    )
    mixer_body = (
        rec_int("SummingMode", 1)
        + rec_str("Plugin Name", "Standard Panner")
        + b"audioComponent\x00\x00\x02\x00\x07" + struct.pack(">I", len(panner_payload)) + panner_payload
        + rec_int("SoloFlag", 1)
        + plugin_blob
    )
    inst_ev = cls_node(
        "MInstrumentTrackEvent",
        3,
        cls_node("MListNode", 0, list_body) + cls_node("MInstrumentTrack", 0, mixer_body),
    )
    tempo_ev = cls_node("MTempoTrackEvent", 2, struct.pack(">Ifd", 1, 0.5, 0.0) + b"\x00" * 8)
    sig_ev = cls_node("MSignatureTrackEvent", 3, struct.pack(">IIHH", 1, 0, 4, 4))
    tlist = cls_node("MTrackList", 0, tempo_ev + sig_ev + inst_ev)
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
    cpr_file = tmp_path / "ample_complex_synth.cpr"
    cpr_file.write_bytes(b"RIFF" + struct.pack(">I", len(body) + 4) + b"NUND" + body)

    proj = parse_cpr(cpr_file)
    assert len(proj.tracks) == 1
    tr = proj.tracks[0]
    assert tr.mute is True
    assert tr.pan == pytest.approx(0.70, abs=1e-3)
    assert len(tr.plugin_chain) == 1
    assert tr.plugin_chain[0].name == "Ample Guitar TC"
    assert tr.plugin_chain[0].bypass is True
    assert len(tr.midi_parts) == 1
    part = tr.midi_parts[0]
    assert part.muted is True
    assert len(part.notes) == 1
    assert part.notes[0].pitch == 64
    assert part.notes[0].start_tick == pytest.approx(2400.0)
