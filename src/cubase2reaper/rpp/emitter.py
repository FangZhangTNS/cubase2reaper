"""REAPER .rpp S-Expression generator (MIDI, Audio, VST3 FXCHAIN + state chunks, AUXRECV, Automation)."""

from __future__ import annotations

import base64
import struct
import uuid
from pathlib import Path

import mido

from cubase2reaper.ir.model import (
    AudioEvent,
    AutomationLane,
    MidiPart,
    PluginInstance,
    ProjectIR,
    Track,
)
from cubase2reaper.rpp.vst_catalog import VstCatalog

REAPER_MIDI_PPQ = 960
REAPER_VST3_MAGIC = b":\xfbA+\xee^\xed\xfe"


def _rpp_quote(text: str) -> str:
    clean = text.replace('"', "'").replace("\r", " ").replace("\n", " ")
    return f'"{clean}"'


def _db_to_linear(db: float) -> float:
    if db <= -140.0:
        return 0.0
    return 10.0 ** (db / 20.0)


def _source_type_for_path(file_path: str) -> str:
    ext = Path(file_path).suffix.lower()
    if ext == ".mp3":
        return "MP3"
    if ext == ".flac":
        return "FLAC"
    if ext == ".ogg":
        return "VORBIS"
    return "WAVE"


def _b64_lines(raw: bytes, indent: str, width: int = 128) -> list[str]:
    if not raw:
        return []
    enc = base64.b64encode(raw).decode("ascii")
    return [f"{indent}{enc[i : i + width]}" for i in range(0, len(enc), width)]


def encode_reaper_vst3_chunks(
    component_state: bytes,
    controller_state: bytes = b"",
    num_inputs: int = 0,
    num_outputs: int = 2,
) -> tuple[bytes, bytes]:
    """Build REAPER <VST> (data_con, data_chunk) binary blobs for a VST3 plugin state."""
    ctrl = controller_state or b""
    # REAPER VST3 state payload: u32_le(comp_len) + u32_le(1) + comp + u32_le(ctrl_len) + u32_le(0) + ctrl
    data_chunk = (
        struct.pack("<II", len(component_state), 1)
        + component_state
        + struct.pack("<II", len(ctrl), 0)
        + ctrl
    )

    # REAPER VST3 routing header (data_con):
    # magic(8B) + num_inputs(u32) + in_masks(num_inputs * u64) + num_outputs(u32) + out_masks(num_outputs * u64)
    # + payload_len(u32) + flags(8B)
    header = bytearray(REAPER_VST3_MAGIC)
    header += struct.pack("<I", num_inputs)
    for ch in range(num_inputs):
        header += struct.pack("<Q", 1 << ch if ch < 64 else 0)
    header += struct.pack("<I", num_outputs)
    for ch in range(num_outputs):
        header += struct.pack("<Q", 1 << ch if ch < 64 else 0)
    header += struct.pack("<I", len(data_chunk))
    header += b"\x01\x00\x00\x00\xff\xff\x10\x00"
    return bytes(header), data_chunk


def _adapt_vst3_component_state(comp_state: bytes, src_guid: str, target_guid: str) -> bytes:
    """Adapt legacy VST2-wrapped ('VstW') component state when migrating to a native JUCE VST3 ('ABCDEF019182FAEB...')."""
    if (
        comp_state.startswith(b"VstW")
        and target_guid.upper().startswith("ABCDEF019182FAEB")
        and src_guid.upper() != target_guid.upper()
    ):
        vc_idx = comp_state.find(b"VC2!")
        if vc_idx >= 0 and vc_idx + 8 <= len(comp_state):
            xml_len = struct.unpack_from("<I", comp_state, vc_idx + 4)[0]
            end_pos = vc_idx + 8 + xml_len
            if 0 < xml_len and end_pos <= len(comp_state):
                # Preserve trailing NUL if present in JUCE VC2! XML payload
                if end_pos < len(comp_state) and comp_state[end_pos] == 0:
                    end_pos += 1
                return comp_state[vc_idx:end_pos]
    return comp_state


def _emit_vst3_plugin(
    plug: PluginInstance,
    catalog: VstCatalog,
    include_state: bool,
    indent: str,
) -> list[str]:
    entry = catalog.resolve(plug.guid, plug.name, is_instrument_hint=plug.is_instrument)
    fxid = "{" + str(uuid.uuid4()).upper() + "}"
    bypass_flag = 1 if plug.bypass else 0

    lines = [
        f"{indent}BYPASS {bypass_flag} 0 0",
        f"{indent}<VST {_rpp_quote(entry.rpp_vst_name)} {_rpp_quote(entry.dll_name)} 0 \"\" {entry.rpp_id_token} \"\"",
    ]
    if include_state and plug.component_state:
        num_in = 0 if entry.is_instrument else 2
        comp = _adapt_vst3_component_state(plug.component_state, plug.guid, entry.guid)
        data_con, data_chunk = encode_reaper_vst3_chunks(
            comp,
            plug.controller_state,
            num_inputs=num_in,
            num_outputs=2,
        )
        lines.extend(_b64_lines(data_con, indent + "  "))
        lines.extend(_b64_lines(data_chunk, indent + "  "))
    lines.extend(
        [
            f"{indent}>",
            f"{indent}FLOATPOS 0 0 0 0",
            f"{indent}FXID {fxid}",
            f"{indent}WAK 0 0",
        ]
    )
    return lines


def _emit_fxchain(
    plugins: list[PluginInstance],
    catalog: VstCatalog,
    include_state: bool,
    tag_name: str = "FXCHAIN",
    indent: str = "    ",
) -> list[str]:
    if not plugins:
        return []
    lines = [
        f"{indent}<{tag_name}",
        f"{indent}  WNDRECT 0 0 0 0",
        f"{indent}  SHOW 0",
        f"{indent}  LASTSEL 0",
        f"{indent}  DOCKED 0",
    ]
    # Order FX chain properly for REAPER: VST3i instruments FIRST (to receive MIDI), then audio FX
    ordered = sorted(
        plugins,
        key=lambda p: 0 if catalog.resolve(p.guid, p.name, is_instrument_hint=p.is_instrument).is_instrument else 1,
    )
    for plug in ordered:
        lines.extend(_emit_vst3_plugin(plug, catalog, include_state=include_state, indent=indent + "  "))
    lines.append(f"{indent}>")
    return lines


def _tick_to_reaper_seconds(project: ProjectIR, tick: float) -> float:
    """Convert absolute 480-PPQ tick into REAPER timeline seconds.

    REAPER's <TEMPOENVEX> linear ramp (shape=0) interpolates BPM linearly in TIME
    (average BPM = (b0+b1)/2 => dt_sec = 60 * dt_beats / ((b0+b1)/2)), whereas
    step points (shape=1) are identical to ProjectIR.tick_to_seconds.
    """
    if not project.tempos:
        return (tick / project.ppq) * (60.0 / 120.0)
    sorted_t = sorted(project.tempos, key=lambda x: x.tick)
    if tick <= sorted_t[0].tick:
        bpm = sorted_t[0].bpm if sorted_t[0].bpm > 0 else 120.0
        return (tick / project.ppq) * (60.0 / bpm)

    sec = 0.0
    if sorted_t[0].tick > 0:
        bpm0 = sorted_t[0].bpm if sorted_t[0].bpm > 0 else 120.0
        sec += (sorted_t[0].tick / project.ppq) * (60.0 / bpm0)

    for idx, tp in enumerate(sorted_t):
        bpm = tp.bpm if tp.bpm > 0 else 120.0
        has_next = idx + 1 < len(sorted_t)
        next_tick = sorted_t[idx + 1].tick if has_next else tick
        next_bpm = (sorted_t[idx + 1].bpm if sorted_t[idx + 1].bpm > 0 else bpm) if has_next else bpm

        def _reaper_seg_sec(t0: float, t1: float, b0: float, b1: float, linear: bool) -> float:
            dt = t1 - t0
            if dt <= 0.0:
                return 0.0
            if linear and abs(b1 - b0) > 1e-6 and b0 > 0.0 and b1 > 0.0:
                return (dt / project.ppq) * (120.0 / (b0 + b1))
            return (dt / project.ppq) * (60.0 / b0)

        if tick <= next_tick:
            if tp.linear and has_next and next_tick > tp.tick and abs(next_bpm - bpm) > 1e-6:
                # For linear-in-time BPM(t) = b0 + (b1-b0)*(t/T), solve quadratic for t in [0, T]
                # beats(t) = (b0*t + 0.5*(b1-b0)/T * t^2) / 60 => exact inversion matches REAPER TimeMap
                total_dt = next_tick - tp.tick
                T = _reaper_seg_sec(tp.tick, next_tick, bpm, next_bpm, True)
                target_beats = (tick - tp.tick) / project.ppq
                slope = (next_bpm - bpm) / T
                disc = max(0.0, bpm * bpm + 120.0 * slope * target_beats)
                t_local = (-bpm + disc**0.5) / slope if abs(slope) > 1e-12 else (target_beats * 60.0 / bpm)
                sec += max(0.0, t_local)
            else:
                sec += _reaper_seg_sec(tp.tick, tick, bpm, bpm, False)
            return sec
        sec += _reaper_seg_sec(tp.tick, next_tick, bpm, next_bpm, tp.linear and has_next)
    return sec


def _emit_automation(project: ProjectIR, lane: AutomationLane) -> list[str]:
    if not lane.points or lane.param_type not in ("volume", "pan", "mute"):
        return []
    tag_map = {"volume": "VOLENV2", "pan": "PANENV2", "mute": "MUTEENV"}
    tag = tag_map[lane.param_type]
    lines = [
        f"    <{tag}",
        "      ACT 1 -1",
        "      VIS 1 1 1",
        "      LANEHEIGHT 0 0",
        "      ARM 0",
        f"      DEFSHAPE {1 if lane.param_type == 'mute' else 0} -1 -1",
    ]
    for pt in lane.points:
        sec = _tick_to_reaper_seconds(project, pt.tick)
        shape = 0
        if lane.param_type == "volume":
            # Cubase normalized 0..1 fader approximation -> REAPER linear gain (0.789 ~ unity 1.0)
            val = max(0.0, min(4.0, (max(0.0, pt.value) / 0.789) ** 2.0))
        elif lane.param_type == "pan":
            # REAPER <PANENV2> polarity is inverted vs track VOLPAN: +1.0 = Hard Left, -1.0 = Hard Right
            val = max(-1.0, min(1.0, (0.5 - pt.value) * 2.0))
        else:
            # REAPER <MUTEENV> polarity is inverted vs track MUTESOLO: 0.0 = Muted, 1.0 = Unmuted (square step)
            val = 0.0 if pt.value >= 0.5 else 1.0
            shape = 1
        lines.append(f"      PT {sec:.9f} {val:.6f} {shape}")
    lines.append("    >")
    return lines


def _emit_midi_item(project: ProjectIR, part: MidiPart) -> list[str]:
    """Emit a REAPER <ITEM> with inline <SOURCE MIDI> at 960 PPQ."""
    min_ev_tick = part.start_tick
    max_ev_tick = part.start_tick + part.length_ticks
    for n in part.notes:
        if not n.muted:
            min_ev_tick = min(min_ev_tick, max(0.0, n.start_tick))
            max_ev_tick = max(max_ev_tick, max(0.0, n.start_tick + n.duration_ticks))
    for c in part.ccs:
        if not c.muted:
            min_ev_tick = min(min_ev_tick, max(0.0, c.tick))
            max_ev_tick = max(max_ev_tick, max(0.0, c.tick))
    for pb in part.pitch_bends:
        if not pb.muted:
            min_ev_tick = min(min_ev_tick, max(0.0, pb.tick))
            max_ev_tick = max(max_ev_tick, max(0.0, pb.tick))
    for pc in part.program_changes:
        if not pc.muted:
            min_ev_tick = min(min_ev_tick, max(0.0, pc.tick))
            max_ev_tick = max(max_ev_tick, max(0.0, pc.tick))

    item_start_tick = max(0.0, min_ev_tick)
    item_end_tick = max(item_start_tick + 1.0, max_ev_tick)
    pos_sec = _tick_to_reaper_seconds(project, item_start_tick)
    end_sec = _tick_to_reaper_seconds(project, item_end_tick)
    len_sec = max(0.01, end_sec - pos_sec)

    scale = REAPER_MIDI_PPQ / project.ppq
    events: list[tuple[int, int, str]] = []

    # Trim overlapping same-(channel, pitch) notes so REAPER MIDI playback & SMF export match Cubase FIFO
    raw_notes: list[tuple[int, int, int, int, int, int]] = []
    for n in part.notes:
        if n.muted or n.velocity <= 0:
            continue
        s_rel = max(0, round((n.start_tick - item_start_tick) * scale))
        e_rel = max(s_rel, round((n.start_tick + n.duration_ticks - item_start_tick) * scale))
        raw_notes.append((s_rel, e_rel, n.channel & 0x0F, n.pitch & 0x7F, n.velocity & 0x7F, n.release_velocity & 0x7F))
    raw_notes.sort(key=lambda x: (x[2], x[3], x[0], x[1]))
    for idx, (s_rel, e_rel, ch, pitch, vel, rvel) in enumerate(raw_notes):
        if idx + 1 < len(raw_notes):
            ns, _, nch, npitch, _, _ = raw_notes[idx + 1]
            if nch == ch and npitch == pitch and e_rel > ns:
                e_rel = ns
        # Avoid note_off (order=1) sorting before note_on (order=2) at identical tick (prevents stuck notes)
        if e_rel <= s_rel:
            if idx + 1 < len(raw_notes) and raw_notes[idx + 1][2] == ch and raw_notes[idx + 1][3] == pitch and raw_notes[idx + 1][0] == s_rel:
                continue
            e_rel = s_rel + 1
        events.append((s_rel, 2, f"{0x90 | ch:02x} {pitch:02x} {vel:02x}"))
        events.append((e_rel, 1, f"{0x80 | ch:02x} {pitch:02x} {rvel:02x}"))

    for cc in part.ccs:
        if cc.muted:
            continue
        t_rel = max(0, round((cc.tick - item_start_tick) * scale))
        ch = cc.channel & 0x0F
        events.append((t_rel, 0, f"{0xB0 | ch:02x} {cc.controller & 0x7F:02x} {cc.value & 0x7F:02x}"))

    for pb in part.pitch_bends:
        if pb.muted:
            continue
        t_rel = max(0, round((pb.tick - item_start_tick) * scale))
        raw = max(0, min(16383, pb.value + 8192))
        lsb = raw & 0x7F
        msb = (raw >> 7) & 0x7F
        ch = pb.channel & 0x0F
        events.append((t_rel, 0, f"{0xE0 | ch:02x} {lsb:02x} {msb:02x}"))

    for pc in part.program_changes:
        if pc.muted:
            continue
        t_rel = max(0, round((pc.tick - item_start_tick) * scale))
        ch = pc.channel & 0x0F
        events.append((t_rel, 0, f"{0xC0 | ch:02x} {pc.program & 0x7F:02x}"))

    events.sort(key=lambda x: (x[0], x[1]))

    lines = [
        "    <ITEM",
        f"      POSITION {pos_sec:.9f}",
        f"      LENGTH {len_sec:.9f}",
        "      LOOP 0",
        "      ALLTAKES 0",
        "      FADEIN 0 0 0 0 0 0 0",
        "      FADEOUT 0 0 0 0 0 0 0",
        f"      MUTE {1 if part.muted else 0} 0",
        f"      NAME {_rpp_quote(part.name)}",
        "      <SOURCE MIDI",
        f"        HASDATA 1 {REAPER_MIDI_PPQ} QN",
    ]

    last_t = 0
    for tick_rel, _, hex_msg in events:
        dt = max(0, tick_rel - last_t)
        last_t = tick_rel
        lines.append(f"        E {dt} {hex_msg}")

    end_rel = max(last_t, round((item_end_tick - item_start_tick) * scale))
    lines.append(f"        E {max(0, end_rel - last_t)} b0 7b 00")
    lines.extend(["      >", "    >"])
    return lines


def _emit_audio_item(project: ProjectIR, ev: AudioEvent) -> list[str]:
    sr = ev.clip.sample_rate if (ev.clip and ev.clip.sample_rate > 0) else float(project.sample_rate)
    pos_sec = _tick_to_reaper_seconds(project, ev.start_tick)
    len_sec = max(0.001, ev.length_frames / sr)
    soffs_sec = max(0.0, ev.src_offset_frames / sr)
    file_path = ev.clip.file_path if ev.clip else ""
    src_type = _source_type_for_path(file_path)
    posix_path = file_path.replace("\\", "/")

    lines = [
        "    <ITEM",
        f"      POSITION {pos_sec:.9f}",
        f"      LENGTH {len_sec:.9f}",
        "      LOOP 0",
        f"      SOFFS {soffs_sec:.9f}",
        f"      VOLPAN {ev.linear_gain:.6f} 0 1 -1",
        f"      FADEIN 1 {ev.fade_in_sec:.6f} 0 1 0 0 0",
        f"      FADEOUT 1 {ev.fade_out_sec:.6f} 0 1 0 0 0",
        f"      MUTE {1 if ev.muted else 0} 0",
        f"      NAME {_rpp_quote(ev.name)}",
    ]
    if posix_path:
        lines.extend(
            [
                f"      <SOURCE {src_type}",
                f"        FILE {_rpp_quote(posix_path)}",
                "      >",
            ]
        )
    lines.append("    >")
    return lines


def _emit_track(
    project: ProjectIR,
    tr: Track,
    receives: list[tuple[int, float, bool]],
    catalog: VstCatalog,
    include_vst_state: bool,
) -> list[str]:
    vol_lin = _db_to_linear(tr.volume_db)
    pan = max(-1.0, min(1.0, tr.pan))
    mute_flag = 1 if tr.mute else 0
    solo_flag = 2 if tr.solo else 0

    if tr.folder_depth > 0:
        isbus = f"1 {tr.folder_depth}"
    elif tr.folder_depth < 0:
        isbus = f"2 {tr.folder_depth}"
    else:
        isbus = "0 0"

    lines = [
        "  <TRACK",
        f"    NAME {_rpp_quote(tr.name)}",
        f"    VOLPAN {vol_lin:.6f} {pan:.6f} -1 -1 1",
        f"    MUTESOLO {mute_flag} {solo_flag} 0",
        f"    ISBUS {isbus}",
        "    MAINSEND 1 0",
    ]
    # Emit AUXRECV lines on destination tracks for resolved sends
    for src_idx, level_db, pre_fader in receives:
        mode = 3 if pre_fader else 0
        gain = _db_to_linear(level_db)
        lines.append(f"    AUXRECV {src_idx} {mode} {gain:.6f} 0 0 0 0 0 0 -1:U 0 -1 ''")

    # Emit track automation envelopes
    for lane in tr.automations:
        lines.extend(_emit_automation(project, lane))

    # Emit VST3 FX chain
    if tr.plugin_chain:
        lines.extend(_emit_fxchain(tr.plugin_chain, catalog, include_state=include_vst_state, tag_name="FXCHAIN", indent="    "))

    for mp in tr.midi_parts:
        lines.extend(_emit_midi_item(project, mp))
    for ae in tr.audio_events:
        lines.extend(_emit_audio_item(project, ae))
    lines.append("  >")
    return lines


def emit_rpp(
    project: ProjectIR,
    catalog: VstCatalog | None = None,
    include_vst_state: bool = True,
) -> str:
    """Serialize a ProjectIR into a UTF-8 REAPER .rpp project string."""
    cat = catalog if catalog is not None else VstCatalog.load_default()
    bpm0 = project.tempos[0].bpm if project.tempos else 120.0
    sig0 = project.time_sigs[0] if project.time_sigs else None
    num0 = sig0.numerator if sig0 else 4
    den0 = sig0.denominator if sig0 else 4

    lines: list[str] = [
        '<REAPER_PROJECT 0.1 "7.86" 1730000000',
        f"  SAMPLERATE {project.sample_rate} 1 0",
        f"  TEMPO {bpm0:.6f} {num0} {den0}",
        f"  RENDER_FMT 0 2 {project.sample_rate}",
        "  RENDER_1X 0",
        "  RENDER_RANGE 1 0 0 18 1000",
        "  RENDER_RESAMPLE 3 0 1",
        "  RENDER_ADDTOPROJ 0",
        "  RENDER_STEMS 0",
        "  RENDER_DITHER 0",
        "  <RENDER_CFG",
        "    ZXZhdxgAAQ==",
        "  >",
    ]

    if project.master_plugins:
        lines.extend(
            _emit_fxchain(
                project.master_plugins,
                cat,
                include_state=include_vst_state,
                tag_name="MASTERFXLIST",
                indent="  ",
            )
        )
    for lane in project.master_automations:
        if lane.param_type == "volume" and lane.points:
            lines.append("  <MASTERVOLENV2")
            lines.append("    ACT 1 -1")
            lines.append("    VIS 1 1 1")
            lines.append("    LANEHEIGHT 0 0")
            lines.append("    ARM 0")
            lines.append("    DEFSHAPE 0 -1 -1")
            for pt in lane.points:
                sec = _tick_to_reaper_seconds(project, pt.tick)
                val = max(0.0, min(4.0, (max(0.0, pt.value) / 0.789) ** 2.0))
                lines.append(f"    PT {sec:.9f} {val:.6f} 0")
            lines.append("  >")

    for idx, mk in enumerate(project.markers, start=1):
        sec = _tick_to_reaper_seconds(project, mk.tick)
        lines.append(f"  MARKER {idx} {sec:.9f} {_rpp_quote(mk.name)} 0 0 1 R")

    if len(project.tempos) > 1 or len(project.time_sigs) > 1:
        lines.append("  <TEMPOENVEX")
        lines.append("    ACT 1 -1")
        lines.append("    VIS 1 0 1")
        # Merge tempo points and time signature changes chronologically into REAPER PT entries
        sorted_tempos = sorted(project.tempos, key=lambda t: t.tick) or []
        tempo_by_tick: dict[float, tuple[float, int]] = {
            tp.tick: (tp.bpm, 0 if tp.linear else 1) for tp in sorted_tempos
        }
        sig_by_tick: dict[float, tuple[int, int]] = {
            ts.tick: (ts.numerator, ts.denominator) for ts in sorted(project.time_sigs, key=lambda s: s.tick)
        }

        def _bpm_and_shape_at_tick(t: float) -> tuple[float, int]:
            if not sorted_tempos:
                return bpm0, 1
            for idx, tp in enumerate(sorted_tempos):
                has_next = idx + 1 < len(sorted_tempos)
                if not has_next or t < sorted_tempos[idx + 1].tick:
                    if t >= tp.tick and tp.linear and has_next and sorted_tempos[idx + 1].tick > tp.tick:
                        nxt = sorted_tempos[idx + 1]
                        t0_s = _tick_to_reaper_seconds(project, tp.tick)
                        t1_s = _tick_to_reaper_seconds(project, nxt.tick)
                        tc_s = _tick_to_reaper_seconds(project, t)
                        frac = (tc_s - t0_s) / (t1_s - t0_s) if t1_s > t0_s else 0.0
                        return tp.bpm + frac * (nxt.bpm - tp.bpm), 0
                    return tp.bpm, (0 if tp.linear and has_next else 1)
            return sorted_tempos[-1].bpm, 1

        for tick in sorted(set(tempo_by_tick.keys()) | set(sig_by_tick.keys())):
            sec = _tick_to_reaper_seconds(project, tick)
            bpm, shape = tempo_by_tick.get(tick, _bpm_and_shape_at_tick(tick))
            if tick in sig_by_tick:
                num, den = sig_by_tick[tick]
                ts_code = (den << 16) | num
                # REAPER TEMPOENVEX PT with time signature change: PT sec bpm shape ts_code selected bitfield(1=set timesig)
                lines.append(f"    PT {sec:.9f} {bpm:.6f} {shape} {ts_code} 0 1")
            else:
                lines.append(f"    PT {sec:.9f} {bpm:.6f} {shape}")
        lines.append("  >")

    # Build AUXRECV table: dest_track_index -> list[(src_track_index, level_db, pre_fader)]
    # Prefer FX/Group bus tracks when names collide and ignore empty names.
    name_to_idx: dict[str, int] = {}
    for i, tr in enumerate(project.tracks):
        key = tr.name.strip().lower()
        if not key:
            continue
        if key not in name_to_idx or tr.kind in ("fx", "group"):
            name_to_idx[key] = i
    receives_by_dest: dict[int, list[tuple[int, float, bool]]] = {}
    for src_i, tr in enumerate(project.tracks):
        for snd in tr.sends:
            if not snd.enabled:
                continue
            key = snd.dest_name.strip().lower()
            dest_i = name_to_idx.get(key) if key else None
            if dest_i is not None and dest_i != src_i:
                receives_by_dest.setdefault(dest_i, []).append((src_i, snd.level_db, snd.pre_fader))

    for i, tr in enumerate(project.tracks):
        lines.extend(
            _emit_track(
                project,
                tr,
                receives=receives_by_dest.get(i, []),
                catalog=cat,
                include_vst_state=include_vst_state,
            )
        )

    lines.append(">")
    return "\n".join(lines) + "\n"


def write_rpp(
    project: ProjectIR,
    out_path: str | Path,
    catalog: VstCatalog | None = None,
    include_vst_state: bool = True,
) -> Path:
    dst = Path(out_path).resolve()
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(
        emit_rpp(project, catalog=catalog, include_vst_state=include_vst_state),
        encoding="utf-8",
    )
    return dst


def export_ir_to_midi(
    project: ProjectIR,
    out_mid: str | Path,
    track_index: int | None = None,
    trim_overlaps: bool = True,
    shift_ticks: float = 0.0,
) -> Path:
    """Export ProjectIR MIDI tracks directly to Standard MIDI File (Type 1) for fast offline verification."""
    dst = Path(out_mid).resolve()
    dst.parent.mkdir(parents=True, exist_ok=True)
    mid = mido.MidiFile(ticks_per_beat=project.ppq)

    t0 = mido.MidiTrack()
    meta_evs: list[tuple[int, int, mido.MetaMessage]] = []
    for tp in project.tempos:
        mpq = max(1, min(16_777_215, round(60_000_000 / max(1.0, tp.bpm))))
        meta_evs.append((max(0, round(tp.tick)), 0, mido.MetaMessage("set_tempo", tempo=mpq, time=0)))
    for ts in project.time_sigs:
        meta_evs.append(
            (
                max(0, round(ts.tick)),
                1,
                mido.MetaMessage("time_signature", numerator=ts.numerator, denominator=ts.denominator, time=0),
            )
        )
    meta_evs.sort(key=lambda x: (x[0], x[1]))
    last = 0
    for tick, _, msg in meta_evs:
        t0.append(msg.copy(time=tick - last))
        last = tick
    mid.tracks.append(t0)

    selected_tracks = [project.tracks[track_index]] if track_index is not None else project.tracks
    for tr in selected_tracks:
        if not tr.midi_parts:
            continue
        mtrk = mido.MidiTrack()
        safe_name = tr.name.encode("utf-8").decode("latin-1")
        mtrk.append(mido.MetaMessage("track_name", name=safe_name, time=0))

        all_notes: list[tuple[int, int, int, int, int]] = []
        raw_evs: list[tuple[int, int, mido.Message]] = []

        for part in tr.midi_parts:
            if part.muted:
                continue
            for n in part.notes:
                if n.muted or n.velocity <= 0:
                    continue
                s = max(0, round(n.start_tick + shift_ticks))
                e = max(s, round(n.start_tick + n.duration_ticks + shift_ticks))
                all_notes.append((s, e, n.channel & 0x0F, n.pitch & 0x7F, n.velocity & 0x7F))
            for cc in part.ccs:
                if cc.muted:
                    continue
                raw_evs.append(
                    (
                        max(0, round(cc.tick + shift_ticks)),
                        0,
                        mido.Message("control_change", channel=cc.channel & 0x0F, control=cc.controller & 0x7F, value=cc.value & 0x7F, time=0),
                    )
                )
            for pb in part.pitch_bends:
                if pb.muted:
                    continue
                raw_evs.append(
                    (
                        max(0, round(pb.tick + shift_ticks)),
                        0,
                        mido.Message("pitchwheel", channel=pb.channel & 0x0F, pitch=max(-8192, min(8191, pb.value)), time=0),
                    )
                )
            for pc in part.program_changes:
                if pc.muted:
                    continue
                raw_evs.append(
                    (
                        max(0, round(pc.tick + shift_ticks)),
                        0,
                        mido.Message("program_change", channel=pc.channel & 0x0F, program=pc.program & 0x7F, time=0),
                    )
                )

        if trim_overlaps:
            all_notes.sort(key=lambda x: (x[2], x[3], x[0], x[1]))
            trimmed: list[tuple[int, int, int, int, int]] = []
            for idx, (s, e, ch, pitch, vel) in enumerate(all_notes):
                if idx + 1 < len(all_notes):
                    ns, _, nch, npitch, _ = all_notes[idx + 1]
                    if nch == ch and npitch == pitch and e > ns:
                        e = ns
                if e <= s:
                    if idx + 1 < len(all_notes) and all_notes[idx + 1][2] == ch and all_notes[idx + 1][3] == pitch and all_notes[idx + 1][0] == s:
                        continue
                    e = s + 1
                trimmed.append((s, e, ch, pitch, vel))
            all_notes = trimmed

        for s, e, ch, pitch, vel in all_notes:
            if e <= s:
                e = s + 1
            raw_evs.append((s, 2, mido.Message("note_on", channel=ch, note=pitch, velocity=vel, time=0)))
            raw_evs.append((e, 1, mido.Message("note_off", channel=ch, note=pitch, velocity=0, time=0)))

        raw_evs.sort(key=lambda x: (x[0], x[1]))
        last_t = 0
        for tick, _, msg in raw_evs:
            mtrk.append(msg.copy(time=tick - last_t))
            last_t = tick
        mid.tracks.append(mtrk)

    mid.save(str(dst))
    return dst
