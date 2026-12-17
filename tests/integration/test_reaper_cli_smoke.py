"""Single-session REAPER CLI integration suite (zero driver popups, zero repeated launches)."""

from __future__ import annotations

import base64
import math
import struct
from pathlib import Path

import mido
import numpy as np
import pytest
import soundfile as sf

from cubase2reaper.ir.model import (
    AudioClipRef,
    AudioEvent,
    AutomationLane,
    AutomationPoint,
    MidiNote,
    MidiPart,
    ProjectIR,
    SendRoute,
    TempoPoint,
    TimeSigPoint,
    Track,
)
from cubase2reaper.rpp.emitter import export_ir_to_midi, write_rpp
from cubase2reaper.verify.audio_diff import compare_audio
from cubase2reaper.verify.midi_diff import canonicalize_midi, compare_midi
from cubase2reaper.verify.reaper_runner import DEFAULT_REAPER_EXE, run_reaper_session

pytestmark = [
    pytest.mark.reaper_live,
    pytest.mark.skipif(
        not DEFAULT_REAPER_EXE.is_file(),
        reason=f"REAPER CLI not installed at {DEFAULT_REAPER_EXE}",
    ),
]


def test_reaper_single_session_full_verification(tmp_path: Path) -> None:
    """Run MIDI/audio L1, PANENV2/MUTEENV polarity, linear tempo ramp, and optional multi-VST audit in ONE REAPER launch."""
    sr = 48000
    t1 = np.arange(sr, dtype=np.float64) / sr
    sig1 = 0.25 * np.sin(2 * np.pi * 440.0 * t1)
    stereo1 = np.stack([sig1, sig1 * 0.5], axis=1)
    src_wav = tmp_path / "src_tone.wav"
    sf.write(str(src_wav), stereo1, sr, subtype="PCM_24")

    t2 = np.arange(sr * 2, dtype=np.float64) / sr
    sine2 = (0.5 * np.sin(2 * math.pi * 440.0 * t2)).astype(np.float32)
    tone2_wav = tmp_path / "tone2.wav"
    sf.write(str(tone2_wav), np.column_stack([sine2, sine2]), sr, subtype="PCM_24")
    clip2 = AudioClipRef(name="tone2", file_path=str(tone2_wav), sample_rate=float(sr), channels=2, bit_depth=24, total_frames=sr * 2)

    # Job 1: Smoke L1 audio + exact MIDI SHA-256
    ref_mid = tmp_path / "ref.mid"
    mid = mido.MidiFile(ticks_per_beat=480)
    mt0 = mido.MidiTrack()
    mt0.append(mido.MetaMessage("set_tempo", tempo=500000, time=0))
    mt0.append(mido.MetaMessage("time_signature", numerator=4, denominator=4, time=0))
    mid.tracks.append(mt0)
    mt1 = mido.MidiTrack()
    mt1.append(mido.Message("note_on", channel=0, note=60, velocity=100, time=0))
    mt1.append(mido.Message("note_off", channel=0, note=60, velocity=0, time=480))
    mt1.append(mido.Message("note_on", channel=0, note=64, velocity=90, time=0))
    mt1.append(mido.Message("note_off", channel=0, note=64, velocity=0, time=480))
    mid.tracks.append(mt1)
    mid.save(str(ref_mid))

    wav_posix = str(src_wav).replace("\\", "/")
    smoke_rpp = tmp_path / "smoke.rpp"
    smoke_rpp.write_text(
        f"""<REAPER_PROJECT 0.1 "7.86" 1730000000
  SAMPLERATE 48000 1 0
  TEMPO 120 4 4
  RENDER_FMT 0 2 48000
  RENDER_1X 0
  RENDER_RANGE 0 0 1 18 1000
  RENDER_RESAMPLE 3 0 1
  RENDER_ADDTOPROJ 0
  RENDER_STEMS 0
  RENDER_DITHER 0
  <RENDER_CFG
    ZXZhdxgAAQ==
  >
  <TRACK
    NAME "Audio_Ref"
    VOLPAN 1 0 -1 -1 1
    <ITEM
      POSITION 0
      LENGTH 1
      FADEIN 0 0 0 0 0 0 0
      FADEOUT 0 0 0 0 0 0 0
      NAME "Tone440"
      <SOURCE WAVE
        FILE "{wav_posix}"
      >
    >
  >
  <TRACK
    NAME "MIDI_Ref"
    VOLPAN 1 0 -1 -1 1
    <ITEM
      POSITION 0
      LENGTH 1
      NAME "Notes"
      <SOURCE MIDI
        HASDATA 1 960 QN
        E 0 90 3c 64
        E 960 80 3c 00
        E 0 90 40 5a
        E 960 80 40 00
        E 0 b0 7b 00
      >
    >
  >
>
""",
        encoding="utf-8",
    )

    # Job 2: PANENV2 live polarity verification (Cubase 0.0=Hard Left -> 1.0=Hard Right)
    proj_pan = ProjectIR(
        name="pan_live",
        source_path="pan.cpr",
        sample_rate=sr,
        tracks=[
            Track(
                name="PanTrack",
                kind="audio",
                audio_events=[AudioEvent(name="tone2", start_tick=0.0, length_frames=float(sr * 2), clip=clip2)],
                automations=[
                    AutomationLane(
                        param_type="pan",
                        points=[
                            AutomationPoint(tick=0.0, value=0.0),
                            AutomationPoint(tick=959.0, value=0.0),
                            AutomationPoint(tick=960.0, value=1.0),
                            AutomationPoint(tick=1920.0, value=1.0),
                        ],
                    )
                ],
            )
        ],
    )
    pan_rpp = write_rpp(proj_pan, tmp_path / "pan.rpp", include_vst_state=False)

    # Job 3: MUTEENV live polarity verification (Cubase 1.0=Muted -> 0.0=Unmuted)
    proj_mute = ProjectIR(
        name="mute_live",
        source_path="mute.cpr",
        sample_rate=sr,
        tracks=[
            Track(
                name="MuteTrack",
                kind="audio",
                audio_events=[AudioEvent(name="tone2", start_tick=0.0, length_frames=float(sr * 2), clip=clip2)],
                automations=[
                    AutomationLane(
                        param_type="mute",
                        points=[
                            AutomationPoint(tick=0.0, value=1.0),
                            AutomationPoint(tick=959.0, value=1.0),
                            AutomationPoint(tick=960.0, value=0.0),
                            AutomationPoint(tick=1920.0, value=0.0),
                        ],
                    )
                ],
            )
        ],
    )
    mute_rpp = write_rpp(proj_mute, tmp_path / "mute.rpp", include_vst_state=False)

    # Job 4: Linear tempo ramp (120 -> 240 BPM over 1 beat = 480 ticks) + mid-song TimeSig change without tempo change
    proj_ramp = ProjectIR(
        name="ramp_live",
        source_path="ramp.cpr",
        sample_rate=sr,
        tempos=[TempoPoint(0.0, 120.0, linear=True), TempoPoint(480.0, 240.0, linear=False)],
        time_sigs=[TimeSigPoint(0.0, 4, 4), TimeSigPoint(1920.0, 3, 4)],
        tracks=[
            Track(
                name="RampMIDI",
                kind="midi",
                midi_parts=[
                    MidiPart(
                        name="P1",
                        start_tick=0.0,
                        length_ticks=2400.0,
                        notes=[
                            MidiNote(0.0, 240.0, 0, 60, 100),
                            MidiNote(480.0, 240.0, 0, 64, 100),
                            MidiNote(960.0, 240.0, 0, 67, 100),
                            MidiNote(1920.0, 240.0, 9, 36, 100),
                        ],
                    )
                ],
            )
        ],
    )
    ramp_rpp = write_rpp(proj_ramp, tmp_path / "ramp.rpp", include_vst_state=False)
    ramp_ref_mid = export_ir_to_midi(proj_ramp, tmp_path / "ramp.ir.mid")

    # Job 5: Live REAPER routing, send automation, sidechain, dual pan, phase invert, and pre-FX gain verification
    proj_mix = ProjectIR(
        name="mix_live",
        source_path="mix.cpr",
        sample_rate=sr,
        master_volume_db=-3.0,
        tracks=[
            Track(
                name="Vox",
                kind="audio",
                pan_mode=6,
                dual_pan_l=-0.6,
                dual_pan_r=0.4,
                phase_invert=True,
                input_gain_db=3.0,
                main_send=False,
                sends=[
                    SendRoute(dest_name="VoxGroup", level_db=0.0, enabled=True, src_chan=0, dst_chan=0, midi_flags=31, dest_track_index=1),
                    SendRoute(dest_name="FXReverb", level_db=-6.0, enabled=True, src_chan=0, dst_chan=0, midi_flags=0, dest_track_index=2, slot_index=1),
                    SendRoute(dest_name="BassSC", level_db=0.0, enabled=True, src_chan=0, dst_chan=2, midi_flags=31, dest_track_index=3, is_sidechain=True),
                ],
                automations=[
                    AutomationLane(
                        param_type="send_level",
                        plugin_slot_index=1,
                        points=[AutomationPoint(0.0, 0.57), AutomationPoint(480.0, 0.789)],
                    ),
                    AutomationLane(
                        param_type="send_mute",
                        plugin_slot_index=1,
                        points=[AutomationPoint(0.0, 1.0), AutomationPoint(480.0, 0.0)],
                    ),
                ],
            ),
            Track(name="VoxGroup", kind="group"),
            Track(name="FXReverb", kind="fx"),
            Track(name="BassSC", kind="audio", num_channels=4),
        ],
    )
    mix_rpp = write_rpp(proj_mix, tmp_path / "mix.rpp", include_vst_state=False)

    jobs: list[dict[str, object]] = [
        {
            "rpp": smoke_rpp,
            "out_json": tmp_path / "smoke.audit.json",
            "out_mid": tmp_path / "smoke.reaper.mid",
            "out_wav": tmp_path / "smoke.wav",
            "sample_rate": sr,
            "no_vst": True,
        },
        {
            "rpp": pan_rpp,
            "out_json": tmp_path / "pan.audit.json",
            "out_wav": tmp_path / "pan.wav",
            "sample_rate": sr,
            "no_vst": True,
        },
        {
            "rpp": mute_rpp,
            "out_json": tmp_path / "mute.audit.json",
            "out_wav": tmp_path / "mute.wav",
            "sample_rate": sr,
            "no_vst": True,
        },
        {
            "rpp": ramp_rpp,
            "out_json": tmp_path / "ramp.audit.json",
            "out_mid": tmp_path / "ramp.reaper.mid",
            "no_vst": True,
        },
        {
            "rpp": mix_rpp,
            "out_json": tmp_path / "mix.audit.json",
            "no_vst": True,
        },
    ]

    # Optional Job 5: Complex local multi-VST fixture (if present in fixtures.local.yaml)
    local_vst_ir_mid: Path | None = None
    local_vst_staged_rpp: Path | None = None
    cfg_path = Path(__file__).resolve().parents[1] / "fixtures.local.yaml"
    if cfg_path.is_file():
        import yaml
        from cubase2reaper.cpr.parser import parse_cpr
        from cubase2reaper.rpp.vst_catalog import VstCatalog

        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        item = next((f for f in (cfg.get("fixtures") or []) if f.get("id") == "hybrid_multi_vst"), None)
        if item and Path(item["cpr"]).is_file():
            proj_vst = parse_cpr(item["cpr"])
            assert proj_vst.warnings == []
            cat = VstCatalog.load_default()
            vst_rpp = write_rpp(proj_vst, tmp_path / "complex_vst.rpp", catalog=cat)
            local_vst_ir_mid = export_ir_to_midi(proj_vst, tmp_path / "complex_vst.ir.mid")
            local_vst_staged_rpp = tmp_path / "complex_vst.audit_staged.rpp"
            jobs.append(
                {
                    "rpp": vst_rpp,
                    "out_json": tmp_path / "complex_vst.audit.json",
                    "out_mid": tmp_path / "complex_vst.reaper.mid",
                    "no_vst": False,
                    "staged_rpp": local_vst_staged_rpp,
                }
            )

    # Execute ALL verification jobs inside ONE single silent REAPER session!
    session = run_reaper_session(jobs, new_instance=True, timeout_sec=180)
    assert session["ok"] is True, f"Single-session REAPER run failed: {session}"

    # Verify Job 1: Smoke L1 audio + exact MIDI SHA-256
    j_smoke = session["jobs"][0]
    assert j_smoke["audit"]["track_count"] == 2
    assert j_smoke["audit"]["midi_note_count"] == 2
    midi_rep = compare_midi(ref_mid, Path(j_smoke["exported_mid"]))
    assert midi_rep.status == "PASS" and midi_rep.exact_hash_match is True
    audio_rep = compare_audio(src_wav, Path(j_smoke["output_wav"]), gate_level="L1")
    assert audio_rep.status == "PASS"
    assert audio_rep.estimated_lag_samples == 0
    assert audio_rep.null_residual_rms_dbfs <= -80.0

    # Verify Job 2: PANENV2 polarity (0.2..0.8s = Hard Left, 1.2..1.8s = Hard Right)
    y_pan, _ = sf.read(session["jobs"][1]["output_wav"], always_2d=True)
    s1 = y_pan[int(0.2 * sr) : int(0.8 * sr)]
    s2 = y_pan[int(1.2 * sr) : int(1.8 * sr)]
    assert float(np.sqrt(np.mean(s1[:, 0] ** 2))) > 0.25
    assert float(np.sqrt(np.mean(s1[:, 1] ** 2))) < 0.01
    assert float(np.sqrt(np.mean(s2[:, 0] ** 2))) < 0.01
    assert float(np.sqrt(np.mean(s2[:, 1] ** 2))) > 0.25

    # Verify Job 3: MUTEENV polarity (0.2..0.8s = SILENT, 1.2..1.8s = AUDIBLE)
    y_mute, _ = sf.read(session["jobs"][2]["output_wav"], always_2d=True)
    m1 = y_mute[int(0.2 * sr) : int(0.8 * sr)]
    m2 = y_mute[int(1.2 * sr) : int(1.8 * sr)]
    assert float(np.sqrt(np.mean(m1 ** 2))) < 0.001
    assert float(np.sqrt(np.mean(m2 ** 2))) > 0.25

    # Verify Job 4: Linear tempo ramp lands on exact tick 480 & preserves mid-song 3/4 TimeSig without spurious tempo event
    ramp_rep = compare_midi(ramp_ref_mid, Path(session["jobs"][3]["exported_mid"]))
    assert ramp_rep.status == "PASS" and ramp_rep.exact_hash_match is True
    cm_ramp = canonicalize_midi(session["jobs"][3]["exported_mid"])
    assert cm_ramp.time_sig_events == [
        {"tick": 0, "numerator": 4, "denominator": 4},
        {"tick": 1920, "numerator": 3, "denominator": 4},
    ]
    assert [e["tick"] for e in cm_ramp.tempo_events] == [0, 480]

    # Verify Job 5: Live REAPER Group routing, sidechain NCHAN=4 + dst_chan=2, send envelopes, Dual Pan, Phase Invert, Pre-FX gain
    j_mix = session["jobs"][4]["audit"]
    t_vox, t_grp, t_fx, t_sc = j_mix["tracks"]
    assert t_vox["mainsend"] is False
    assert t_vox["panmode"] == 6
    assert t_vox["phase_invert"] is True
    vox_env_names = {e["name"] for e in t_vox["envelopes"]}
    assert "Volume (Pre-FX)" in vox_env_names
    assert "Send Volume" in vox_env_names
    assert "Send Mute" in vox_env_names
    assert len(t_grp["receives"]) == 1 and t_grp["receives"][0]["src_idx"] == 0
    assert len(t_fx["receives"]) == 1 and t_fx["receives"][0]["src_idx"] == 0
    assert t_sc["nchan"] == 4
    assert len(t_sc["receives"]) == 1 and t_sc["receives"][0]["dst_chan"] == 2

    # Verify Optional Job 6: Complex multi-VST project 100% VST3 load + exact MIDI SHA-256
    if local_vst_ir_mid is not None and local_vst_staged_rpp is not None:
        j_vst = session["jobs"][5]
        vst_rep = compare_midi(local_vst_ir_mid, Path(j_vst["exported_mid"]))
        assert vst_rep.status == "PASS" and vst_rep.exact_hash_match is True
        lines = local_vst_staged_rpp.read_text(encoding="utf-8", errors="replace").splitlines()
        vst_total = vst_loaded = 0
        for i, line in enumerate(lines):
            if line.strip().startswith("<VST ") and i + 1 < len(lines):
                vst_total += 1
                raw = base64.b64decode(lines[i + 1].strip())
                if len(raw) >= 4 and struct.unpack("<I", raw[:4])[0] not in (0, 725744442):
                    vst_loaded += 1
        assert vst_total >= 10
        assert vst_loaded == vst_total, f"Only {vst_loaded}/{vst_total} VST3s instantiated in REAPER"
