"""Unit tests for Round 2 P0/P1 upgrades: lossless MIDI, independent verification, VST2->VST3 migration, tempo equivalence, and Expression Maps."""

from __future__ import annotations

import base64
import json
from pathlib import Path
import re
import struct

import mido
import pytest

from cubase2reaper.cpr.expression_map import (
    attach_expression_maps,
    encode_rf_expression_ext,
    export_expression_maps,
    expression_map_to_rfmap_v2,
    extract_expression_maps_from_cpr_bytes,
    parse_expression_map_xml,
)
from cubase2reaper.cpr.parser import parse_cpr
from cubase2reaper.ir.model import (
    MidiCC,
    MidiNote,
    MidiPart,
    PluginInstance,
    ProjectIR,
    TempoPoint,
    Track,
)
from cubase2reaper.report.writer import build_conversion_report
from cubase2reaper.rpp.emitter import (
    adapt_vst3_component_state,
    emit_rpp,
    export_ir_to_midi,
    write_rpp,
)
from cubase2reaper.rpp.vst_catalog import VstCatalog
from cubase2reaper.verify.midi_diff import compare_midi
from cubase2reaper.verify.rpp_audit import (
    RppTempoMap,
    audit_cpr_vs_rpp,
    audit_rpp_vs_reaper_host,
    measure_tempo_timeline_error,
    parse_rpp_midi,
    verify_rpp_pipeline,
)


def _overlap_project() -> ProjectIR:
    """Synthetic project mirroring legacy95's 250-tick same-pitch overlap and distinct release velocities."""
    return ProjectIR(
        name="overlap_lossless",
        source_path="overlap.cpr",
        ppq=480,
        tempos=[TempoPoint(tick=0.0, bpm=120.0)],
        tracks=[
            Track(
                name="G1",
                kind="midi",
                midi_parts=[
                    MidiPart(
                        name="Part1",
                        start_tick=0.0,
                        length_ticks=2000.0,
                        notes=[
                            MidiNote(
                                start_tick=410.0,
                                duration_ticks=480.0,  # ends at 890 (crosses next onset 640 by 250 ticks!)
                                channel=0,
                                pitch=62,
                                velocity=100,
                                release_velocity=77,
                                event_order=0,
                            ),
                            MidiNote(
                                start_tick=640.0,
                                duration_ticks=60.0,  # ends at 700
                                channel=0,
                                pitch=62,
                                velocity=95,
                                release_velocity=55,
                                event_order=1,
                            ),
                        ],
                        ccs=[MidiCC(tick=410.0, channel=0, controller=11, value=120, event_order=2)],
                    )
                ],
            )
        ],
    )


def test_lossless_midi_preserves_overlap_duration_and_release_velocity(tmp_path: Path) -> None:
    """Default lossless emission keeps exact overlapping durations and release velocities; legacy trim is caught."""
    proj = _overlap_project()
    cat = VstCatalog()

    lossless_rpp = write_rpp(proj, tmp_path / "lossless.rpp", catalog=cat, include_vst_state=False)
    audit_ok = audit_cpr_vs_rpp(proj, lossless_rpp)
    assert audit_ok["status"] == "PASS", audit_ok
    assert audit_ok["source_notes"] == 2 and audit_ok["rpp_notes"] == 2
    assert audit_ok["source_overlaps"] == 1
    assert audit_ok["preserved_overlaps"] == 1
    assert audit_ok["trimmed_overlaps"] == 0
    assert audit_ok["max_trim_ticks"] == 0.0
    assert audit_ok["release_velocity_mismatches"] == 0
    assert audit_ok["velocity_mismatches"] == 0
    assert audit_ok["cc_mismatches"] == 0

    # Verify export_ir_to_midi preserves release_velocity and overlapping events by default
    out_mid = export_ir_to_midi(proj, tmp_path / "lossless.mid")
    mf = mido.MidiFile(str(out_mid))
    offs = [(m.note, m.velocity) for m in mf.tracks[1] if m.type == "note_off"]
    assert sorted(offs) == [(62, 55), (62, 77)]

    # Verify opt-in legacy trim_overlaps=True produces the 250-tick trim and independent audit catches it
    trimmed_rpp = write_rpp(proj, tmp_path / "trimmed.rpp", catalog=cat, include_vst_state=False, trim_overlaps=True)
    audit_trim = audit_cpr_vs_rpp(proj, trimmed_rpp)
    assert audit_trim["status"] == "WARN", audit_trim
    assert audit_trim["trimmed_overlaps"] == 1
    assert audit_trim["max_trim_ticks"] == pytest.approx(250.0, abs=0.5)


def test_independent_audit_catches_release_velocity_mutation_and_orphan_note_and_host_readback(tmp_path: Path) -> None:
    """Independent CPR<->RPP<->Host chain must catch release velocity corruption, missing note_off, and host drift."""
    proj = _overlap_project()
    rpp_path = write_rpp(proj, tmp_path / "base.rpp", catalog=VstCatalog(), include_vst_state=False)
    rpp_text = rpp_path.read_text(encoding="utf-8")

    # 1. Corrupt a single note_off release velocity byte -> must FAIL direct audit
    mut_rvel, cnt = re.subn(
        r"(?m)^(\s*E \d+ 8[0-9a-f] [0-9a-f]{2} )([0-9a-f]{2})$",
        lambda m: m.group(1) + f"{int(m.group(2), 16) ^ 1:02x}",
        rpp_text,
        count=1,
    )
    assert cnt == 1
    bad_rvel_rpp = tmp_path / "bad_rvel.rpp"
    bad_rvel_rpp.write_text(mut_rvel, encoding="utf-8")
    rep_rv = audit_cpr_vs_rpp(proj, bad_rvel_rpp)
    assert rep_rv["status"] == "FAIL"
    assert rep_rv["release_velocity_mismatches"] == 1

    # 2. Delete a single note_off -> must FAIL with unpaired_events == 1
    mut_off = re.sub(r"(?m)^\s*E \d+ 8[0-9a-f] [0-9a-f]{2} [0-9a-f]{2}\r?\n?", "", rpp_text, count=1)
    bad_off_rpp = tmp_path / "bad_off.rpp"
    bad_off_rpp.write_text(mut_off, encoding="utf-8")
    rep_off = audit_cpr_vs_rpp(proj, bad_off_rpp)
    assert rep_off["status"] == "FAIL"
    assert rep_off["unpaired_events"] == 1

    # 3. Synthetic REAPER host MIDI_GetAllEvts packed stream verification (exact pass & mutated release fail)
    parsed = parse_rpp_midi(rpp_path)
    item = parsed.tracks[0][0]

    def _pack_reaper_evts(evs: list[tuple[int, bytes]]) -> str:
        buf = bytearray()
        last_t = 0
        for t, msg in evs:
            buf += struct.pack("<iBi", t - last_t, 0, len(msg)) + msg
            last_t = t
        buf += struct.pack("<iBi", 0, 0, 3) + b"\xb0\x7b\x00"
        return base64.b64encode(bytes(buf)).decode("ascii")

    good_host = {
        "ok": True,
        "tracks": [
            {
                "index": 0,
                "name": "G1",
                "fx_details": [],
                "midi_takes": [{"item_index": 0, "muted": False, "raw_events_b64": _pack_reaper_evts(item.events)}],
            }
        ],
    }
    host_ok = audit_rpp_vs_reaper_host(rpp_path, good_host)
    assert host_ok["status"] == "PASS", host_ok
    assert host_ok["event_mismatches"] == 0 and host_ok["release_velocity_mismatches"] == 0

    mutated_evs = list(item.events)
    for i, (t, m) in enumerate(mutated_evs):
        if (m[0] >> 4) == 0x8:
            mutated_evs[i] = (t, bytes([m[0], m[1], m[2] ^ 1]))
            break
    bad_host = {
        "ok": True,
        "tracks": [
            {
                "index": 0,
                "name": "G1",
                "fx_details": [],
                "midi_takes": [{"item_index": 0, "muted": False, "raw_events_b64": _pack_reaper_evts(mutated_evs)}],
            }
        ],
    }
    host_fail = audit_rpp_vs_reaper_host(rpp_path, bad_host)
    assert host_fail["status"] == "FAIL"
    assert host_fail["release_velocity_mismatches"] == 1


def test_vst2_to_vst3_migration_avoids_ample_bass_p_modal_warning_and_guards_incompatible_state(tmp_path: Path) -> None:
    """Installed ABP.vst3 must supersede Ample_Bass_P.dll regardless of INI order; incompatible VstW state is dropped."""
    ini = tmp_path / "reaper-vstplugins64.ini"
    ini.write_text(
        "Ample_Bass_P.dll=000D6BE1428BD601,1096970356,Ample Bass P (Ample Sound)!!!VSTi\n"
        "ABP.dll=000D6BE1428BD601\n"
        "ABP.vst3=00EAAA4456B0DC01,719883582{56535441627074616D706C6520626173,Ample Bass P (Ample Sound)!!!VSTi\n"
        "OnlyVST2.dll=0011223344556677,1145128242,Legacy Synth (Vendor)!!!VSTi\n",
        encoding="utf-8",
    )
    cat = VstCatalog.load_default(vst_ini=ini, include_steinberg_cache=False)

    # Exact Cubase 7.5 GUID for ABP: '565354' + 'Abpt' + 'abp\0...'
    res = cat.resolve_with_migration("56535441627074616270000000000000", "ABP", is_instrument_hint=True)
    assert res.entry.is_vst2 is False
    assert res.entry.dll_name == "ABP.vst3"
    assert res.entry.fourid == 719883582
    assert res.migrated_from_dll == "Ample_Bass_P.dll"
    assert res.migration_reason == "vst2_to_vst3_fourid"
    assert res.compat_redirected is True

    # Compat VST2-wrapper state (same 4CC 'Abpt') is preserved for ABP.vst3
    vstw_blob = b"VstW" + b"\x00" * 12 + b"CcnK" + b"\x00" * 32
    adapted, mode = adapt_vst3_component_state(
        vstw_blob,
        "56535441627074616270000000000000",
        res.entry.guid,
        compat_redirected=res.compat_redirected,
    )
    assert adapted == vstw_blob
    assert mode == "vst2_wrapper_compat"

    # Unrelated JUCE VST3 without VC2! XML must NOT receive raw VstW bytes
    dropped, drop_mode = adapt_vst3_component_state(
        vstw_blob,
        "56535441627074616270000000000000",
        "ABCDEF019182FAEB1122334455667788",
    )
    assert dropped == b""
    assert drop_mode == "incompatible_vst2_state_dropped"

    # VST2-only plugin (no VST3 installed) still resolves cleanly to VST2 .dll
    only2 = cat.resolve("565354444144326C6567616379000000", "Legacy Synth", is_instrument_hint=True)
    assert only2.is_vst2 is True and only2.dll_name == "OnlyVST2.dll"

    proj = ProjectIR(
        name="abp_test",
        source_path="abp.cpr",
        tracks=[
            Track(
                name="ABP",
                kind="instrument",
                plugin_chain=[
                    PluginInstance(
                        name="ABP",
                        guid="56535441627074616270000000000000",
                        is_instrument=True,
                        component_state=vstw_blob,
                    )
                ],
            )
        ],
    )
    rpp_text = emit_rpp(proj, catalog=cat, include_vst_state=True)
    assert '"ABP.vst3"' in rpp_text
    assert "Ample_Bass_P.dll" not in rpp_text
    rep = build_conversion_report(proj, tmp_path / "abp.rpp", catalog=cat)
    assert len(rep["plugin_migrations"]) == 1
    assert rep["plugin_migrations"][0]["to"] == "ABP.vst3"


def test_tempo_timeline_equivalence_and_reference_provenance_gating(tmp_path: Path) -> None:
    """Continuous-vs-stepped tempo equivalence must pass within ms tolerance and separate historical ref drift."""
    # 1. Exact interior ramp peak verification: 60->180 BPM over 2s vs constant 120 BPM => peak at QN 1.5, 250 ms
    clock = RppTempoMap([(0.0, 60.0, 0, 0), (2.0, 180.0, 1, 0)])
    const_mid = tmp_path / "const120.mid"
    mf = mido.MidiFile(ticks_per_beat=240)
    tr = mf.add_track()
    tr.append(mido.MetaMessage("set_tempo", tempo=500_000, time=0))
    mf.save(str(const_mid))
    tl = measure_tempo_timeline_error(const_mid, clock, end_qn=4.0, pass_ms=2.0, warn_ms=5.0)
    assert tl["status"] == "FAIL"
    assert tl["equivalent"] is False
    assert tl["peak_qn"] == pytest.approx(1.5, abs=1e-5)
    assert tl["max_abs_ms"] == pytest.approx(250.0, abs=1e-4)

    # 2. Stepped approximation of a 120->130 BPM ramp over 4 beats with < 1 ms timeline drift -> PASS / equivalent
    proj = ProjectIR(
        name="tempo_equiv",
        source_path="tempo.cpr",
        ppq=480,
        tempos=[TempoPoint(0.0, 120.0, linear=True), TempoPoint(1920.0, 130.0, linear=False)],
        tracks=[
            Track(
                name="Piano",
                kind="midi",
                midi_parts=[
                    MidiPart(
                        name="P1",
                        start_tick=0.0,
                        length_ticks=1920.0,
                        notes=[MidiNote(0.0, 480.0, 0, 60, 90, release_velocity=64)],
                    )
                ],
            )
        ],
    )
    rpp_p = write_rpp(proj, tmp_path / "ramp.rpp", catalog=VstCatalog(), include_vst_state=False)
    parsed_rpp = parse_rpp_midi(rpp_p)

    # Build a 32-step midpoint reference SMF approximating the same ramp (structurally 33 events != 2 points, drift < 0.2 ms)
    stepped_ref = tmp_path / "stepped_ref.mid"
    mf2 = mido.MidiFile(ticks_per_beat=480)
    t0 = mf2.add_track()
    steps = 32
    last_tk = 0
    t_total = parsed_rpp.clock.time(4.0)
    for i in range(steps):
        tk = round(i * 1920 / steps)
        mid_qn = (i + 0.5) * 4.0 / steps
        sec = parsed_rpp.clock.time(mid_qn)
        bpm_mid = 120.0 + (130.0 - 120.0) * (sec / t_total)
        t0.append(mido.MetaMessage("set_tempo", tempo=round(60_000_000 / bpm_mid), time=tk - last_tk))
        last_tk = tk
    t0.append(mido.MetaMessage("set_tempo", tempo=round(60_000_000 / 130.0), time=1920 - last_tk))
    t1 = mf2.add_track()
    t1.append(mido.Message("note_on", channel=0, note=60, velocity=90, time=0))
    t1.append(mido.Message("note_off", channel=0, note=60, velocity=64, time=480))
    mf2.save(str(stepped_ref))

    tl2 = measure_tempo_timeline_error(stepped_ref, parsed_rpp.clock, end_qn=4.0, pass_ms=2.0)
    assert tl2["status"] == "PASS" and tl2["equivalent"] is True and tl2["max_abs_ms"] < 2.0

    # Reference provenance gating: historical MIDI with an unrelated extra note must NOT fail converter health
    bad_hist = tmp_path / "vendor_hist.mid"
    t1.append(mido.Message("note_on", channel=0, note=72, velocity=100, time=100))
    t1.append(mido.Message("note_off", channel=0, note=72, velocity=64, time=100))
    mf2.save(str(bad_hist))

    pipe_vendor = verify_rpp_pipeline(proj, rpp_p, reference_mid=bad_hist, reference_kind="vendor_demo")
    assert pipe_vendor["converter_status"] == "PASS"
    assert pipe_vendor["overall_status"] == "PASS"
    assert pipe_vendor["reference"]["reliable"] is False
    assert pipe_vendor["reference"]["midi_diff"]["status"] == "FAIL"

    pipe_same = verify_rpp_pipeline(proj, rpp_p, reference_mid=bad_hist, reference_kind="cubase_same_version")
    assert pipe_same["converter_status"] == "PASS"
    assert pipe_same["overall_status"] == "FAIL"
    assert pipe_same["reference"]["reliable"] is True


def test_expression_map_xml_cpr_extraction_rfmap_v2_and_rpp_ext(tmp_path: Path) -> None:
    """Parse Cubase <InstrumentMap> XML (standalone & embedded in .cpr), export rfmap v2, and emit RPP <EXT."""
    sample_xml = """<?xml version="1.0" encoding="utf-8"?>
<InstrumentMap>
  <string name="name" value="Ample Guitar Test" wide="true"/>
  <member name="slots">
    <int name="ownership" value="1"/>
    <list name="obj" type="obj">
      <obj class="PSoundSlot" ID="1">
        <obj class="PSlotThruTrigger" name="remote" ID="2">
          <int name="status" value="144"/>
          <int name="data1" value="12"/>
        </obj>
        <obj class="PSlotMidiAction" name="action" ID="3">
          <int name="version" value="600"/>
          <member name="noteChanger">
            <int name="ownership" value="1"/>
            <list name="obj" type="obj">
              <obj class="PSlotNoteChanger" ID="4">
                <int name="channel" value="-1"/>
              </obj>
            </list>
          </member>
          <member name="midiMessages">
            <int name="ownership" value="1"/>
            <list name="obj" type="obj">
              <obj class="POutputEvent" ID="5">
                <int name="status" value="144"/>
                <int name="data1" value="24"/>
                <int name="data2" value="120"/>
              </obj>
              <obj class="POutputEvent" ID="6">
                <int name="status" value="176"/>
                <int name="data1" value="32"/>
                <int name="data2" value="10"/>
              </obj>
            </list>
          </member>
          <int name="channel" value="-1"/>
          <int name="key" value="24"/>
        </obj>
        <member name="sv">
          <int name="ownership" value="2"/>
          <list name="obj" type="obj">
            <obj class="USlotVisuals" ID="7">
              <int name="displaytype" value="1"/>
              <int name="articulationtype" value="1"/>
              <int name="symbol" value="73"/>
              <string name="text" value="Sustain" wide="true"/>
              <string name="description" value="Sustain" wide="true"/>
              <int name="group" value="0"/>
            </obj>
          </list>
        </member>
        <member name="name">
          <string name="s" value="Sustain" wide="true"/>
        </member>
        <int name="color" value="1"/>
      </obj>
      <obj class="PSoundSlot" ID="8">
        <obj class="PSlotMidiAction" name="action" ID="9">
          <int name="channel" value="2"/>
          <int name="key" value="-1"/>
        </obj>
        <member name="sv">
          <list name="obj" type="obj">
            <obj class="USlotVisuals" ID="10">
              <int name="articulationtype" value="0"/>
              <string name="text" value="Palm Mute" wide="true"/>
              <int name="group" value="1"/>
            </obj>
          </list>
        </member>
        <member name="name">
          <string name="s" value="Palm Mute" wide="true"/>
        </member>
      </obj>
    </list>
  </member>
</InstrumentMap>
"""
    emap = parse_expression_map_xml(sample_xml, source_path="ample.expressionmap")
    assert emap.name == "Ample Guitar Test"
    assert len(emap.slots) == 2
    assert [(a.status, a.data1, a.data2) for a in emap.slots[0].messages] == [(144, 24, 120), (176, 32, 10)]
    assert emap.slots[1].channel == 2 and emap.slots[1].groups == 2  # group 1 -> bitmask 1<<1 = 2

    rf = expression_map_to_rfmap_v2(emap)
    assert rf["version"] == 2 and rf["name"] == "Ample Guitar Test"
    assert len(rf["slots"]) == 2
    assert rf["slots"][0]["messages"] == [[144, 24, 120], [176, 32, 10]]
    assert rf["slots"][1]["channel"] == 2 and rf["slots"][1]["groups"] == 2

    # Embedded extraction from raw CPR-like bytes
    embedded = extract_expression_maps_from_cpr_bytes(b"\x00\x01garbage" + sample_xml.encode("utf-8") + b"\x00tail")
    assert len(embedded) == 1 and embedded[0].name == "Ample Guitar Test"

    # Attachment, RPP <EXT RF_EXPRESSION_V1 ...> emission, and sidecar .rfmap export
    map_file = tmp_path / "ample.expressionmap"
    map_file.write_text(sample_xml, encoding="utf-8")
    proj = ProjectIR(
        name="expr_proj",
        source_path="expr.cpr",
        tracks=[Track(name="Guitar", kind="instrument")],
    )
    attach_expression_maps(proj, [f"Guitar={map_file}"])
    assert proj.tracks[0].expression_map is not None
    rpp_text = emit_rpp(proj, catalog=VstCatalog(), include_vst_state=False)
    expected_b64 = encode_rf_expression_ext(emap)
    assert f"RF_EXPRESSION_V1 {expected_b64}" in rpp_text

    # Decode back from RPP <EXT and verify exact JSON
    decoded = json.loads(base64.b64decode(expected_b64).decode("utf-8"))
    assert decoded["version"] == 2 and decoded["name"] == "Ample Guitar Test"

    exported = export_expression_maps(proj, tmp_path / "maps_out")
    assert any(p.name == "Ample Guitar Test.rfmap" for p in exported)
    assert any(p.name == "expression_maps.manifest.json" for p in exported)
