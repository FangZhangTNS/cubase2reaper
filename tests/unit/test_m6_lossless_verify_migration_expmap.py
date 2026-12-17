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

    def _pack_reaper_evts(evs: list[tuple[int, bytes, bool]]) -> str:
        buf = bytearray()
        last_t = 0
        for t, msg, muted in evs:
            buf += struct.pack("<iBi", t - last_t, 2 if muted else 0, len(msg)) + msg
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
    for i, (t, m, ev_m) in enumerate(mutated_evs):
        if (m[0] >> 4) == 0x8:
            mutated_evs[i] = (t, bytes([m[0], m[1], m[2] ^ 1]), ev_m)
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


def test_verify_rpp_and_compare_midi_fail_on_single_release_velocity_or_cc_value_mutation(tmp_path: Path) -> None:
    """Single-byte release velocity (64->65) or CC value (63->62) mutation must FAIL both compare_midi and verify_rpp."""
    proj = ProjectIR(
        name="control_mutations",
        source_path="control.cpr",
        ppq=480,
        tempos=[TempoPoint(0.0, 120.0, linear=True), TempoPoint(1920.0, 126.0, linear=False)],
        tracks=[
            Track(
                name="G1",
                kind="midi",
                midi_parts=[
                    MidiPart(
                        name="P1",
                        start_tick=0.0,
                        length_ticks=1920.0,
                        notes=[
                            MidiNote(0.0, 480.0, 0, 60, 100, release_velocity=64),
                            MidiNote(480.0, 480.0, 0, 64, 90, release_velocity=64),
                        ],
                        ccs=[MidiCC(tick=240.0, channel=0, controller=4, value=63)],
                    )
                ],
            )
        ],
    )
    rpp_p = write_rpp(proj, tmp_path / "control.rpp", catalog=VstCatalog(), include_vst_state=False)
    from cubase2reaper.verify.rpp_audit import export_rpp_readback_midi

    base_mid = export_rpp_readback_midi(parse_rpp_midi(rpp_p), tmp_path / "base_readback.mid", ppq=960)

    # Baseline unchanged reference must PASS
    pipe_ok = verify_rpp_pipeline(proj, rpp_p, reference_mid=base_mid, reference_kind="cubase_same_version")
    assert pipe_ok["overall_status"] == "PASS"
    assert pipe_ok["reference"]["midi_diff"]["status"] == "PASS"
    assert pipe_ok["reference"]["midi_diff"]["cc_match"] is True
    assert pipe_ok["reference"]["midi_diff"]["release_velocity_mismatches"] == 0

    # Control 1: mutate exactly one note_off release velocity 64 -> 65
    mf_rvel = mido.MidiFile(str(base_mid))
    changed_rvel = False
    for tr in mf_rvel.tracks:
        for msg in tr:
            if msg.type == "note_off" and msg.velocity == 64:
                msg.velocity = 65
                changed_rvel = True
                break
        if changed_rvel:
            break
    assert changed_rvel
    ctrl_rvel = tmp_path / "control-note_off.mid"
    mf_rvel.save(str(ctrl_rvel))

    rep_rvel = compare_midi(ctrl_rvel, base_mid, reference_kind="cubase_same_version")
    assert rep_rvel.status == "FAIL"
    assert rep_rvel.exact_hash_match is False
    assert rep_rvel.release_velocity_mismatches == 1

    pipe_rvel = verify_rpp_pipeline(proj, rpp_p, reference_mid=ctrl_rvel, reference_kind="cubase_same_version")
    assert pipe_rvel["overall_status"] == "FAIL"
    assert pipe_rvel["reference"]["midi_diff"]["status"] == "FAIL"
    assert pipe_rvel["reference"]["midi_diff"]["release_velocity_mismatches"] == 1

    # Control 2: mutate exactly one CC4 value 63 -> 62 (same CC count, value differs)
    mf_cc = mido.MidiFile(str(base_mid))
    changed_cc = False
    for tr in mf_cc.tracks:
        for msg in tr:
            if msg.type == "control_change" and msg.control == 4 and msg.value == 63:
                msg.value = 62
                changed_cc = True
                break
        if changed_cc:
            break
    assert changed_cc
    ctrl_cc = tmp_path / "control-control_change.mid"
    mf_cc.save(str(ctrl_cc))

    rep_cc = compare_midi(ctrl_cc, base_mid, reference_kind="cubase_same_version")
    assert rep_cc.status == "FAIL"
    assert rep_cc.cc_match is False

    pipe_cc = verify_rpp_pipeline(proj, rpp_p, reference_mid=ctrl_cc, reference_kind="cubase_same_version")
    assert pipe_cc["overall_status"] == "FAIL"
    assert pipe_cc["reference"]["midi_diff"]["status"] == "FAIL"
    assert pipe_cc["reference"]["midi_diff"]["cc_match"] is False


def test_muted_midi_events_preserved_in_rpp_and_caught_if_dropped_or_unmuted(tmp_path: Path) -> None:
    """Individually muted notes and CCs must be emitted as REAPER 'Em' events and strictly audited."""
    proj = ProjectIR(
        name="muted_events",
        source_path="muted.cpr",
        ppq=480,
        tempos=[TempoPoint(0.0, 120.0)],
        tracks=[
            Track(
                name="Probe",
                kind="midi",
                midi_parts=[
                    MidiPart(
                        name="Probe",
                        start_tick=0.0,
                        length_ticks=1920.0,
                        notes=[
                            MidiNote(0.0, 240.0, 0, 60, 80, release_velocity=64, muted=False, event_order=0),
                            MidiNote(240.0, 240.0, 0, 62, 85, release_velocity=64, muted=True, event_order=1),
                        ],
                        ccs=[
                            MidiCC(tick=240.0, channel=0, controller=11, value=70, muted=True, event_order=2),
                        ],
                    )
                ],
            )
        ],
    )
    rpp_p = write_rpp(proj, tmp_path / "muted.rpp", catalog=VstCatalog(), include_vst_state=False)
    rpp_txt = rpp_p.read_text(encoding="utf-8")
    assert "E 0 90 3c 50" in rpp_txt
    assert "Em " in rpp_txt and "90 3e 55" in rpp_txt
    assert "80 3e 40" in rpp_txt
    assert "b0 0b 46" in rpp_txt

    audit = audit_cpr_vs_rpp(proj, rpp_p)
    assert audit["status"] == "PASS", audit
    assert audit["source_notes"] == 2 and audit["rpp_notes"] == 2
    assert audit["muted_notes"] == 1 and audit["rpp_muted_notes"] == 1
    assert audit["cc_mismatches"] == 0

    # Dropping muted events (simulating old buggy RPP) must FAIL audit!
    dropped_txt = "\n".join(ln for ln in rpp_txt.splitlines() if not ln.strip().startswith("Em ")) + "\n"
    dropped_rpp = tmp_path / "dropped_muted.rpp"
    dropped_rpp.write_text(dropped_txt, encoding="utf-8")
    audit_drop = audit_cpr_vs_rpp(proj, dropped_rpp)
    assert audit_drop["status"] == "FAIL", audit_drop
    assert audit_drop["source_notes"] == 2 and audit_drop["rpp_notes"] == 1
    assert audit_drop["unmatched_notes"] == 1 and audit_drop["cc_mismatches"] == 1

    # Unmuting a muted note ('Em' -> 'E') must also FAIL audit!
    unmuted_rpp = tmp_path / "unmuted.rpp"
    unmuted_rpp.write_text(rpp_txt.replace("Em ", "E ", 2), encoding="utf-8")
    audit_unmute = audit_cpr_vs_rpp(proj, unmuted_rpp)
    assert audit_unmute["status"] == "FAIL", audit_unmute


def test_real_cubase_marker_layout_and_pattern_sequencer_decoding(tmp_path: Path) -> None:
    """Verify real Cubase MMarkerEvent (name + id + flags + f64 tick) and Cubase 14/16 MPatternEvent decoding."""
    def cstr_z(s: str) -> bytes:
        b = s.encode("utf-8") + b"\x00"
        return struct.pack(">I", len(b)) + b

    def cstr_bom(s: str) -> bytes:
        b = s.encode("utf-8") + b"\x00\xef\xbb\xbf"
        return struct.pack(">I", len(b)) + b

    def cls_node(name: str, ver: int, body: bytes) -> bytes:
        return b"\xff\xff\xff\xff" + cstr_z(name) + struct.pack(">HI", ver, len(body)) + body

    def nr_i64(k: str, v: int) -> bytes:
        return cstr_z(k) + b"\x00\x01" + struct.pack(">q", v)

    def nr_f64(k: str, v: float) -> bytes:
        return cstr_z(k) + b"\x00\x04" + struct.pack(">d", v)

    def nr_dict(k: str, items: list[bytes]) -> bytes:
        return cstr_z(k) + b"\x00\x02\x00\x06" + struct.pack(">I", len(items)) + b"".join(items)

    # 1. Real Cubase MMarkerEvent layout: cstr_bom(name) + u32(id) + u16(flags) + f64(tick)
    def make_marker(name: str, mid: int, tick: float) -> bytes:
        return cls_node("MMarkerEvent", 0, cstr_bom(name) + struct.pack(">IHd", mid, 0, tick) + b"\x00" * 16)

    mk_track = cls_node(
        "MMarkerTrackEvent",
        0,
        cls_node(
            "MListNode",
            0,
            cstr_bom("Marker") + struct.pack(">Id", 0, 1.0) + make_marker("Intro Swell", 6, 1920.0) + make_marker("Inst Intro", 1, 7680.0),
        ),
    )

    # 2. Cubase 16 MInstrumentTrackEvent with MPatternEvent + FAttributes Pattern Bank
    pat_ev = cls_node(
        "MPatternEvent",
        0,
        struct.pack(">I", 3) + nr_f64("Start", 7680.0) + nr_f64("Length", 3840.0) + nr_i64("patternNr", 0),
    )
    step_0 = nr_dict("0", [nr_i64("State", 1), nr_f64("Velocity", 0.8)])
    step_4 = nr_dict("4", [nr_i64("State", 1)])
    step_8_off = nr_dict("8", [nr_f64("Velocity", 0.5)])  # State absent -> inactive
    lane_0 = nr_dict("0", [nr_i64("NrOfSteps", 16), nr_dict("Steps", [step_0, step_4, step_8_off])])
    pat_0 = nr_dict("0", [nr_i64("NrOfSteps", 16), nr_i64("StepResolution", 3), nr_f64("Swing", 0.0), nr_dict("Lanes", [lane_0])])
    meta_0 = nr_dict("0", [nr_i64("Pitch", 36), nr_i64("Solo", 0), nr_i64("Mute", 0)])
    fa_bank = cls_node(
        "FAttributes",
        0,
        struct.pack(">I", 2) + nr_dict("LaneMetaDataList", [meta_0]) + nr_dict("Patterns", [pat_0]),
    )
    drum_tr = cls_node(
        "MInstrumentTrackEvent",
        3,
        cls_node("MListNode", 0, cstr_bom("DRUM RACK SHELLS") + pat_ev) + fa_bank,
    )

    # 3. Track with MPatternEvent but missing Pattern Bank -> must report explicit warning & skipped_feature
    orphan_pat = cls_node(
        "MPatternEvent",
        0,
        struct.pack(">I", 3) + nr_f64("Start", 0.0) + nr_f64("Length", 1920.0) + nr_i64("patternNr", 0),
    )
    orphan_tr = cls_node("MDrumTrackEvent", 3, cls_node("MListNode", 0, cstr_bom("ORPHAN DRUMS") + orphan_pat))

    tempo_ev = cls_node("MTempoTrackEvent", 2, struct.pack(">IfddH", 1, 0.5, 0.0, 0.0, 0))
    sig_ev = cls_node("MSignatureTrackEvent", 3, struct.pack(">IIHHQ", 1, 0, 4, 4, 0))
    arr_arch = cls_node("PArrangement", 3, cls_node("MTrackList", 0, tempo_ev + sig_ev + mk_track + drum_tr + orphan_tr))
    ver_root = cstr_z("Version") + struct.pack(">I", len("PAppVersion")) + b"PAppVersion"
    ver_arch = cls_node("PAppVersion", 2, b"Cubase\x00Version 16.0.5\x00WIN64\x00UTF-8\x00")
    arr_root = cstr_z("Arrangement1") + struct.pack(">I", len("PArrangement")) + b"PArrangement"
    body = (
        b"ROOT" + struct.pack(">I", len(ver_root)) + ver_root
        + b"ARCH" + struct.pack(">I", len(ver_arch)) + ver_arch
        + b"ROOT" + struct.pack(">I", len(arr_root)) + arr_root
        + b"ARCH" + struct.pack(">I", len(arr_arch)) + arr_arch
    )
    cpr = tmp_path / "c16_marker_pattern.cpr"
    cpr.write_bytes(b"RIFF" + struct.pack(">I", len(body) + 4) + b"NUND" + body)

    proj = parse_cpr(cpr)
    assert [(m.name, m.tick) for m in proj.markers] == [("Intro Swell", 1920.0), ("Inst Intro", 7680.0)]

    rpp = emit_rpp(proj, catalog=VstCatalog(), include_vst_state=False)
    # 120 BPM => 1920 ticks = 2.0s, 7680 ticks = 8.0s
    assert 'MARKER 1 2.000000000 "Intro Swell"' in rpp
    assert 'MARKER 2 8.000000000 "Inst Intro"' in rpp

    # DRUM RACK SHELLS: 2 bars (3840 ticks) of 16-step 1/16 pattern (1920 ticks/loop) with 2 hits/loop = 4 notes!
    shells = next(t for t in proj.tracks if t.name == "DRUM RACK SHELLS")
    assert len(shells.midi_parts) == 1
    part = shells.midi_parts[0]
    assert part.start_tick == 7680.0 and part.length_ticks == 3840.0
    assert [(n.start_tick, n.pitch, n.velocity) for n in part.notes] == [
        (7680.0, 36, 102),
        (8160.0, 36, 100),
        (9600.0, 36, 102),
        (10080.0, 36, 100),
    ]
    assert any("ORPHAN DRUMS" in s for s in proj.skipped_features)


def test_musical_mode_audio_clip_length_offset_playrate_and_fades(tmp_path: Path) -> None:
    """PAudioWarpScale clips store MAudioEvent length/offset/fades in 480-PPQ ticks, not sample frames."""
    def cstr_z(s: str) -> bytes:
        b = s.encode("utf-8") + b"\x00"
        return struct.pack(">I", len(b)) + b

    def cstr_bom(s: str) -> bytes:
        b = s.encode("utf-8") + b"\x00\xef\xbb\xbf"
        return struct.pack(">I", len(b)) + b

    def cls_node(name: str, ver: int, body: bytes) -> bytes:
        return b"\xff\xff\xff\xff" + cstr_z(name) + struct.pack(">HI", ver, len(body)) + body

    # 4-bar 128 BPM loop @ 44100 Hz = 330750 frames == 7680 ticks; placed in 122 BPM project (4 bars = 7.868852s)
    fn_node = cls_node("FNPath", 0, cstr_bom("loop_128.wav") + b"C:\\Audio\x00")
    af_node = cls_node("AudioFile", 1, struct.pack(">QHHHf", 330750, 24, 0, 2, 44100.0) + b"\x00" * 8)
    pg_node = cls_node("PGridDefinition", 0, struct.pack(">IIIf", 4, 4, 16, 128.0))
    ws_node = cls_node("PAudioWarpScale", 2, struct.pack(">Idddd", 2, 0.0, 0.0, 330750.0, 7680.0))
    clip_node = cls_node("PAudioClip", 4, cstr_bom("loop_128") + fn_node + pg_node + ws_node + af_node)

    # Event 1: full 4-bar loop (7680 ticks) @ bar 5 (7680 ticks), offset 0, fade-in 48 ticks
    fi_node = cls_node("MFadeIn", 0, b"\x00" * 52 + struct.pack(">dddd", 48.0, 0.0, 1.0, 0.5))
    ev1 = cls_node("MAudioEvent", 6, struct.pack(">Hddd", 0, 7680.0, 7680.0, 0.0) + clip_node + fi_node)
    # Event 2: 3-bar slice (5760 ticks) starting at 1-bar offset (1920 ticks into 128 BPM WAV = 1.875s)
    ev2 = cls_node(
        "MAudioEvent",
        6,
        struct.pack(">Hddd", 0, 15360.0, 5760.0, 1920.0) + b"\x00" * 8 + cstr_bom("loop_128") + struct.pack(">If", 0, 1.0),
    )

    tr_node = cls_node("MAudioTrackEvent", 3, cls_node("MListNode", 0, cstr_bom("DR Hat Back Loop") + ev1 + ev2))
    tempo_ev = cls_node("MTempoTrackEvent", 2, struct.pack(">IfddH", 1, 60.0 / 122.0, 0.0, 0.0, 0))
    sig_ev = cls_node("MSignatureTrackEvent", 3, struct.pack(">IIHHQ", 1, 0, 4, 4, 0))
    arr_arch = cls_node("PArrangement", 3, cls_node("MTrackList", 0, tempo_ev + sig_ev + tr_node))
    ver_root = cstr_z("Version") + struct.pack(">I", len("PAppVersion")) + b"PAppVersion"
    ver_arch = cls_node("PAppVersion", 2, b"Cubase\x00Version 16.0.5\x00WIN64\x00UTF-8\x00")
    arr_root = cstr_z("Arrangement1") + struct.pack(">I", len("PArrangement")) + b"PArrangement"
    body = (
        b"ROOT" + struct.pack(">I", len(ver_root)) + ver_root
        + b"ARCH" + struct.pack(">I", len(ver_arch)) + ver_arch
        + b"ROOT" + struct.pack(">I", len(arr_root)) + arr_root
        + b"ARCH" + struct.pack(">I", len(arr_arch)) + arr_arch
    )
    cpr = tmp_path / "musical_audio.cpr"
    cpr.write_bytes(b"RIFF" + struct.pack(">I", len(body) + 4) + b"NUND" + body)

    proj = parse_cpr(cpr)
    evs = proj.tracks[0].audio_events
    assert len(evs) == 2
    assert evs[0].clip is not None and evs[0].clip.musical_mode is True
    assert evs[0].clip.source_bpm == pytest.approx(128.0, abs=1e-3)
    assert evs[0].length_ticks == pytest.approx(7680.0)
    assert evs[0].fade_in_ticks == pytest.approx(48.0)
    assert evs[1].length_ticks == pytest.approx(5760.0)
    assert evs[1].src_offset_ticks == pytest.approx(1920.0)

    rpp = emit_rpp(proj, catalog=VstCatalog(), include_vst_state=False)
    lengths = [float(x) for x in re.findall(r"LENGTH ([0-9.]+)", rpp)]
    soffs = [float(x) for x in re.findall(r"SOFFS ([0-9.]+)", rpp)]
    playrates = [float(x) for x in re.findall(r"PLAYRATE ([0-9.]+) 1 0 -1 0 0\.0025", rpp)]
    fadeins = [float(x) for x in re.findall(r"FADEIN \d+ ([0-9.]+)", rpp)]
    # 4 bars @ 122 BPM = 16 * 60 / 122 = 7.868852s (NOT 7680/44100 = 0.174s!)
    # 3 bars @ 122 BPM = 12 * 60 / 122 = 5.901639s; SOFFS = 4 beats @ 128 BPM = 1.875s
    assert len(lengths) == 2
    assert lengths[0] == pytest.approx(16.0 * 60.0 / 122.0, abs=1e-5)
    assert lengths[1] == pytest.approx(12.0 * 60.0 / 122.0, abs=1e-5)
    assert len(soffs) == 2
    assert soffs[0] == pytest.approx(0.0, abs=1e-6)
    assert soffs[1] == pytest.approx(1.875, abs=1e-5)
    # PLAYRATE = 122 / 128 = 0.953125
    assert len(playrates) == 2
    assert playrates[0] == pytest.approx(122.0 / 128.0, abs=1e-5)
    assert playrates[1] == pytest.approx(122.0 / 128.0, abs=1e-5)
    # 48 ticks (0.1 beat) @ 122 BPM = 0.049180s
    assert fadeins[0] == pytest.approx(0.1 * 60.0 / 122.0, abs=1e-5)


def test_sysex_full_f0_f7_framing_and_muted_sysex_honest_reporting(tmp_path: Path) -> None:
    """Normal SysEx must emit full F0..F7 Base64; unframed SysEx FAILS audit; muted SysEx cannot report PASS."""
    from cubase2reaper.ir.model import MidiSysEx

    # 1. Normal unmuted SysEx: emitter frames raw body with F0..F7; audit PASSES; unframed <X> FAILS
    proj_ok = ProjectIR(
        name="sysex_framed",
        source_path="sx.cpr",
        ppq=480,
        tempos=[TempoPoint(0.0, 120.0)],
        tracks=[
            Track(
                name="Synth",
                kind="midi",
                midi_parts=[
                    MidiPart(
                        name="P1",
                        start_tick=0.0,
                        length_ticks=960.0,
                        notes=[MidiNote(0.0, 240.0, 0, 60, 100, release_velocity=64)],
                        sysex_events=[MidiSysEx(tick=60.0, data=b"\x7d\x01\x02\x03", muted=False)],
                    )
                ],
            )
        ],
    )
    rpp_ok = write_rpp(proj_ok, tmp_path / "sx_ok.rpp", catalog=VstCatalog(), include_vst_state=False)
    rpp_txt = rpp_ok.read_text(encoding="utf-8")
    framed_b64 = base64.b64encode(b"\xf0\x7d\x01\x02\x03\xf7").decode("ascii")
    unframed_b64 = base64.b64encode(b"\x7d\x01\x02\x03").decode("ascii")
    assert framed_b64 in rpp_txt
    assert unframed_b64 not in rpp_txt

    audit_ok = audit_cpr_vs_rpp(proj_ok, rpp_ok)
    assert audit_ok["status"] == "PASS", audit_ok
    assert audit_ok["sysex_mismatches"] == 0 and audit_ok["unframed_sysex"] == 0

    # Replace framed Base64 with unframed payload -> audit MUST FAIL (never fabricate F0..F7)
    bad_sx_rpp = tmp_path / "sx_unframed.rpp"
    bad_sx_rpp.write_text(rpp_txt.replace(framed_b64, unframed_b64), encoding="utf-8")
    audit_bad = audit_cpr_vs_rpp(proj_ok, bad_sx_rpp)
    assert audit_bad["status"] == "FAIL", audit_bad
    assert audit_bad["unframed_sysex"] == 1 and audit_bad["sysex_mismatches"] >= 1

    # 2. Muted SysEx: omitted from RPP (never fired unmuted), reported in skipped_features, audit returns WARN (never PASS)
    proj_mut = ProjectIR(
        name="sysex_muted",
        source_path="sx_mut.cpr",
        ppq=480,
        tempos=[TempoPoint(0.0, 120.0)],
        tracks=[
            Track(
                name="Synth",
                kind="midi",
                midi_parts=[
                    MidiPart(
                        name="P1",
                        start_tick=0.0,
                        length_ticks=960.0,
                        notes=[MidiNote(0.0, 240.0, 0, 60, 100, release_velocity=64)],
                        sysex_events=[MidiSysEx(tick=60.0, data=b"\xf0\x7d\x01\x02\x03\xf7", muted=True)],
                    )
                ],
            )
        ],
    )
    rpp_mut = write_rpp(proj_mut, tmp_path / "sx_mut.rpp", catalog=VstCatalog(), include_vst_state=False)
    assert "<X " not in rpp_mut.read_text(encoding="utf-8")
    rep_mut = build_conversion_report(proj_mut, rpp_mut, catalog=VstCatalog())
    assert rep_mut["muted_sysex_events"] == 1
    assert any("Muted SysEx" in s for s in rep_mut["skipped_features"])

    audit_mut = audit_cpr_vs_rpp(proj_mut, rpp_mut)
    assert audit_mut["status"] == "WARN", audit_mut
    assert audit_mut["unrepresentable_muted_sysex"] == 1
    assert audit_mut["reason"] == "muted_sysex_unrepresentable_in_rpp"

    # If an RPP wrongly emits that muted SysEx as an unmuted <X>, audit MUST FAIL!
    audit_mut_wrong = audit_cpr_vs_rpp(proj_mut, rpp_ok)
    assert audit_mut_wrong["status"] == "FAIL", audit_mut_wrong
    assert audit_mut_wrong["sysex_mismatches"] == 1


def test_audio_event_frts_stretch_ftip_pitch_freewarp_tnfc_and_bounds_audit(tmp_path: Path) -> None:
    """Verify FrtS time-stretch, FtiP pitch, Free Warp vs Musical Mode, nested tNFC events, and audio bounds audit."""
    import wave
    from cubase2reaper.verify.rpp_audit import audit_rpp_audio_bounds

    def cstr_z(s: str) -> bytes:
        b = s.encode("utf-8") + b"\x00"
        return struct.pack(">I", len(b)) + b

    def cstr_bom(s: str) -> bytes:
        b = s.encode("utf-8") + b"\x00\xef\xbb\xbf"
        return struct.pack(">I", len(b)) + b

    def cls_node(name: str, ver: int, body: bytes) -> bytes:
        return b"\xff\xff\xff\xff" + cstr_z(name) + struct.pack(">HI", ver, len(body)) + body

    # Create a real 14.942971s WAV (658985 frames @ 44100 Hz) in Audio/
    audio_dir = tmp_path / "Audio"
    audio_dir.mkdir()
    wav_path = audio_dir / "VO_Lead.wav"
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(44100)
        wf.writeframes(b"\x00\x00" * 658985)

    # Free Warp clip: explicit time_domain=10 (sample frames) + sample-to-sample PAudioWarpScale -> NOT Musical Mode!
    fn_node = cls_node("FNPath", 0, cstr_bom("VO_Lead.wav") + str(audio_dir).encode("utf-8") + b"\x00")
    af_node = cls_node("AudioFile", 1, struct.pack(">QHHHf", 658985, 16, 0, 1, 44100.0) + b"\x00" * 8)
    fw_ws = cls_node("PAudioWarpScale", 2, struct.pack(">Idddd", 2, 0.0, 0.0, 658985.0, 658985.0))
    clip_body = cstr_bom("VO_Lead") + struct.pack(">Id", 10, 1.0 / 44100.0) + fn_node + fw_ws + af_node
    clip_node = cls_node("PAudioClip", 4, clip_body)

    # Event 2 (nested inside Event 1's tNFC): stretched 4.307479x (FrtS) + transposed +1.0 st (FtiP) + 30ms fade-in
    frts = 4.307479224377
    ftip = 2.0 ** (1.0 / 12.0)
    fi_node = cls_node("MFadeIn", 0, b"\x00" * 52 + struct.pack(">dddd", 1323.0, 0.0, 1.0, 0.5))
    ev2_attrs = (
        struct.pack(">I", 2)
        + b"FrtS" + struct.pack(">Hd", 0x0004, frts)
        + b"FtiP" + struct.pack(">Hd", 0x0004, ftip)
    )
    ev2_node = cls_node(
        "MAudioEvent",
        6,
        struct.pack(">Hddd", 0, 67357.164, 79652.73477927921, 2746157.964551116)
        + struct.pack(">I", 0)  # ref=0 (falls back to clip_registry by ev_name)
        + ev2_attrs
        + fi_node
        + cstr_bom("VO_Lead")
        + struct.pack(">If", 0, 1.0),
    )

    # Event 1: unstretched lead clip with inline PAudioClip and tNFC (0x0092) embedding Event 2 inline
    ev1_attrs = struct.pack(">I", 1) + b"tNFC" + struct.pack(">H", 0x0092) + ev2_node
    ev1_node = cls_node(
        "MAudioEvent",
        6,
        struct.pack(">Hddd", 0, 53258.843, 626369.511701125, 0.0)
        + clip_node
        + ev1_attrs
        + cstr_bom("VO_Lead")
        + struct.pack(">If", 0, 1.0),
    )

    tr_node = cls_node("MAudioTrackEvent", 3, cls_node("MListNode", 0, cstr_bom("VO Pre Lead") + ev1_node))
    tempo_ev = cls_node("MTempoTrackEvent", 2, struct.pack(">IfddH", 1, 60.0 / 122.0, 0.0, 0.0, 0))
    sig_ev = cls_node("MSignatureTrackEvent", 3, struct.pack(">IIHHQ", 1, 0, 4, 4, 0))
    arr_arch = cls_node("PArrangement", 3, cls_node("MTrackList", 0, tempo_ev + sig_ev + tr_node))
    ver_root = cstr_z("Version") + struct.pack(">I", len("PAppVersion")) + b"PAppVersion"
    ver_arch = cls_node("PAppVersion", 2, b"Cubase\x00Version 16.0.5\x00WIN64\x00UTF-8\x00")
    arr_root = cstr_z("Arrangement1") + struct.pack(">I", len("PArrangement")) + b"PArrangement"
    body = (
        b"ROOT" + struct.pack(">I", len(ver_root)) + ver_root
        + b"ARCH" + struct.pack(">I", len(ver_arch)) + ver_arch
        + b"ROOT" + struct.pack(">I", len(arr_root)) + arr_root
        + b"ARCH" + struct.pack(">I", len(arr_arch)) + arr_arch
    )
    cpr = tmp_path / "frts_freewarp_tnfc.cpr"
    cpr.write_bytes(b"RIFF" + struct.pack(">I", len(body) + 4) + b"NUND" + body)

    proj = parse_cpr(cpr)
    evs = proj.tracks[0].audio_events
    assert len(evs) == 2  # Both Event 1 and nested tNFC Event 2 recovered
    assert evs[0].clip is not None and evs[0].clip.musical_mode is False  # Free Warp dom=10 is NOT Musical Mode
    assert evs[1].stretch_factor == pytest.approx(frts, abs=1e-6)
    assert evs[1].pitch_semitones == pytest.approx(1.0, abs=1e-4)
    assert evs[1].src_offset_frames == pytest.approx(2746157.964551116 / frts, abs=1e-3)
    assert evs[1].fade_in_sec == pytest.approx(1323.0 / 44100.0, abs=1e-6)

    rpp_path = write_rpp(proj, tmp_path / "out.rpp", catalog=VstCatalog(), include_vst_state=False)
    rpp_txt = rpp_path.read_text(encoding="utf-8")
    soffs = [float(x) for x in re.findall(r"SOFFS ([0-9.]+)", rpp_txt)]
    lengths = [float(x) for x in re.findall(r"LENGTH ([0-9.]+)", rpp_txt)]
    assert soffs[0] == pytest.approx(0.0, abs=1e-6)
    assert soffs[1] == pytest.approx(14.456519, abs=1e-5)
    assert lengths[1] == pytest.approx(1.806184, abs=1e-5)
    assert re.search(r"PLAYRATE 0\.232154\d* 1 1\.000000 -1 0 0\.0025", rpp_txt)

    # Independent audio bounds audit MUST PASS on valid RPP and FAIL if SOFFS is out-of-bounds
    ab_ok = audit_rpp_audio_bounds(rpp_path, project=proj)
    assert ab_ok["status"] == "PASS", ab_ok
    assert ab_ok["total_audio_items"] == 2 and ab_ok["checked_disk"] == 2
    assert ab_ok["oob_soffs"] == 0 and ab_ok["oob_end"] == 0

    bad_rpp = tmp_path / "bad_soffs.rpp"
    bad_rpp.write_text(rpp_txt.replace("SOFFS 14.456519", "SOFFS 62.271156"), encoding="utf-8")
    ab_bad = audit_rpp_audio_bounds(bad_rpp, project=proj)
    assert ab_bad["status"] == "FAIL", ab_bad
    assert ab_bad["oob_soffs"] == 1
    assert ab_bad["sample_issues"][0]["kind"] == "soffs_past_eof"

    pipe_bad = verify_rpp_pipeline(proj, bad_rpp)
    assert pipe_bad["converter_status"] == "FAIL"
    assert pipe_bad["overall_status"] == "FAIL"




