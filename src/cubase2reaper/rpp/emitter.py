"""REAPER .rpp S-Expression generator (MIDI, Audio, VST3 FXCHAIN + state chunks, AUXRECV, Automation)."""

from __future__ import annotations

import base64
import math
import os
import struct
import uuid
from pathlib import Path

import mido

from cubase2reaper.cpr.expression_map import encode_rf_expression_ext
from cubase2reaper.ir.model import (
    AudioEvent,
    AutomationLane,
    MidiPart,
    PluginInstance,
    ProjectIR,
    Track,
)
from cubase2reaper.rpp.vst_catalog import VstCatalog, _extract_vst2_fourid_from_guid

REAPER_MIDI_PPQ = 960
REAPER_VST3_MAGIC = b":\xfbA+\xee^\xed\xfe"
REAPER_VST2_TAIL_MAGIC = b"\xee\x5e\xed\xfe"


def _rpp_quote(text: str) -> str:
    clean = text.replace('"', "'").replace("\r", " ").replace("\n", " ")
    return f'"{clean}"'


def _db_to_linear(db: float) -> float:
    if db <= -140.0:
        return 0.0
    return 10.0 ** (db / 20.0)


def _cubase_norm_fader_to_linear(norm: float) -> float:
    """Convert Cubase normalized 0..1 automation fader value to REAPER linear gain (exact < 1e-6 dB).

    Matches Cubase's calibrated piecewise-linear-in-gain taper (v = norm * 32767):
      32767 -> 2.0 (+6.02 dB), 25856 -> 1.0 (0 dB), 18688 -> 0.5 (-6.02 dB), 0 -> 0.0 (-inf).
    """
    v = max(0.0, float(norm)) * 32767.0
    if v <= 0.0:
        return 0.0
    if v >= 25856.0:
        return min(4.0, 1.0 + (v - 25856.0) / 6911.0)
    if v >= 18688.0:
        return 0.5 + (v - 18688.0) / 14336.0
    return 0.5 * ((v / 18688.0) ** 2.0)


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


def _unwrap_vst2_fxb_chunk(comp_state: bytes) -> bytes:
    """Extract raw VST2 opaque bank chunk from Cubase 'VstW' + 'CcnK'/'FBCh' state wrapper."""
    if not comp_state:
        return b""
    fxb = comp_state[16:] if comp_state.startswith(b"VstW") and len(comp_state) > 16 else comp_state
    if fxb.startswith(b"CcnK") and len(fxb) >= 160 and fxb[8:12] == b"FBCh":
        chk_len = struct.unpack_from(">I", fxb, 156)[0]
        if 0 < chk_len <= len(fxb) - 160:
            return fxb[160 : 160 + chk_len]
    return b""


def encode_reaper_vst2_chunks(
    fourid: int,
    component_state: bytes = b"",
    num_inputs: int = 2,
    num_outputs: int = 2,
) -> tuple[bytes, bytes, bytes]:
    """Build REAPER VST2 <VST> 3-block binary payload (header, opaque_chunk, footer)."""
    opaque = _unwrap_vst2_fxb_chunk(component_state)
    header = bytearray()
    header += struct.pack("<I", fourid & 0xFFFFFFFF)
    header += REAPER_VST2_TAIL_MAGIC
    header += struct.pack("<I", num_inputs)
    for ch in range(num_inputs):
        header += struct.pack("<Q", 1 << ch if ch < 64 else 0)
    header += struct.pack("<I", num_outputs)
    for ch in range(num_outputs):
        header += struct.pack("<Q", 1 << ch if ch < 64 else 0)
    header += struct.pack("<II", len(opaque), 1 if opaque else 0)
    header += b"\x00\x00\x10\x00"
    footer = b"\x00\x00\x10\x00\x00\x00"
    return bytes(header), opaque, footer


def adapt_vst3_component_state(
    comp_state: bytes,
    src_guid: str,
    target_guid: str,
    *,
    compat_redirected: bool = False,
) -> tuple[bytes, str]:
    """Adapt or guard plugin component state when migrating across GUIDs/formats into a target VST3.

    Returns `(adapted_bytes, state_mode)` where `state_mode` documents how the state was handled.
    Never injects incompatible raw VST2 (`VstW`) blobs into unrelated VST3 plugins.
    """
    if not comp_state:
        return b"", "empty"
    src_up = src_guid.strip().upper()
    tgt_up = target_guid.strip().upper()

    if not comp_state.startswith(b"VstW"):
        return comp_state, ("native" if src_up == tgt_up else "native_redirected")

    # VstW wrapper state targeting a JUCE native VST3 ('ABCDEF019182FAEB...')
    if tgt_up.startswith("ABCDEF019182FAEB") and src_up != tgt_up:
        vc_idx = comp_state.find(b"VC2!")
        if vc_idx >= 0 and vc_idx + 8 <= len(comp_state):
            xml_len = struct.unpack_from("<I", comp_state, vc_idx + 4)[0]
            end_pos = vc_idx + 8 + xml_len
            if 0 < xml_len and end_pos <= len(comp_state):
                if end_pos < len(comp_state) and comp_state[end_pos] == 0:
                    end_pos += 1
                return comp_state[vc_idx:end_pos], "juce_vc2_adapted"
        return b"", "incompatible_vst2_state_dropped"

    # Identical GUID or matching Steinberg VST2-compat 4CC ('565354<4CC>...') or IPluginCompatibility redirect
    if src_up == tgt_up:
        return comp_state, "vst2_wrapper_native"
    src_fid = _extract_vst2_fourid_from_guid(src_up)
    tgt_fid = _extract_vst2_fourid_from_guid(tgt_up)
    if src_fid is not None and tgt_fid is not None and src_fid == tgt_fid:
        return comp_state, "vst2_wrapper_compat"
    if compat_redirected:
        return comp_state, "iplugincompatibility_compat"

    # Cross-format / unrelated target VST3: drop incompatible VstW state cleanly to avoid host load warnings
    return b"", "incompatible_vst2_state_dropped"


def _adapt_vst3_component_state(comp_state: bytes, src_guid: str, target_guid: str) -> bytes:
    """Backward-compatible wrapper returning only the adapted component state bytes."""
    adapted, _ = adapt_vst3_component_state(comp_state, src_guid, target_guid)
    return adapted


def _emit_vst_parmenv(
    project: ProjectIR,
    lane: AutomationLane,
    indent: str,
) -> list[str]:
    """Emit a REAPER <PARMENV> block bound via VST3 Vst::ParamID (`-1:<vst3_param_id>`)."""
    if not lane.points or lane.vst_param_id is None:
        return []
    eguid = "{" + str(uuid.uuid4()).upper() + "}"
    lines = [
        f"{indent}<PARMENV -1:{lane.vst_param_id} 0 1 0.5",
        f"{indent}  EGUID {eguid}",
        f"{indent}  ACT 1 -1",
        f"{indent}  VIS 1 1 1",
        f"{indent}  LANEHEIGHT 0 0",
        f"{indent}  ARM 0",
        f"{indent}  DEFSHAPE 0 -1 -1",
    ]
    for pt in lane.points:
        sec = _tick_to_reaper_seconds(project, pt.tick)
        val = max(0.0, min(1.0, float(pt.value)))
        lines.append(f"{indent}  PT {sec:.9f} {val:.6f} 0")
    lines.append(f"{indent}>")
    return lines


def _emit_vst3_plugin(
    plug: PluginInstance,
    catalog: VstCatalog,
    include_state: bool,
    indent: str,
    project: ProjectIR | None = None,
    parmenvs: list[AutomationLane] | None = None,
    track_num_channels: int = 2,
) -> list[str]:
    res = catalog.resolve_with_migration(plug.guid, plug.name, is_instrument_hint=plug.is_instrument)
    entry = res.entry
    fxid = "{" + str(uuid.uuid4()).upper() + "}"
    bypass_flag = 1 if plug.bypass else 0

    lines = [
        f"{indent}BYPASS {bypass_flag} 0 0",
        f"{indent}<VST {_rpp_quote(entry.rpp_vst_name)} {_rpp_quote(entry.dll_name)} 0 \"\" {entry.rpp_id_token} \"\"",
    ]
    if entry.is_instrument:
        num_in = 0
    elif plug.sidechain_bus_uid is not None or track_num_channels >= 4:
        num_in = 4
    else:
        num_in = 2
    num_out = max(2, min(64, int(plug.num_outputs or 2)))

    if entry.is_vst2:
        raw_comp = plug.component_state if include_state else b""
        hdr, opaque, ftr = encode_reaper_vst2_chunks(
            entry.fourid,
            raw_comp,
            num_inputs=num_in,
            num_outputs=num_out,
        )
        lines.extend(_b64_lines(hdr, indent + "  "))
        if opaque:
            lines.extend(_b64_lines(opaque, indent + "  "))
        lines.extend(_b64_lines(ftr, indent + "  "))
    else:
        if include_state and plug.component_state:
            comp, state_mode = adapt_vst3_component_state(
                plug.component_state,
                plug.guid,
                entry.guid,
                compat_redirected=res.compat_redirected,
            )
            ctrl = plug.controller_state if state_mode != "incompatible_vst2_state_dropped" else b""
        else:
            comp = b""
            ctrl = b""
        # Always emit minimal REAPER data_con + data_chunk header: without it REAPER loads an
        # uninstantiated 3-param shell and silently drops multi-out pin routing and <PARMENV> lanes.
        data_con, data_chunk = encode_reaper_vst3_chunks(
            comp,
            ctrl,
            num_inputs=num_in,
            num_outputs=num_out,
        )
        lines.extend(_b64_lines(data_con, indent + "  "))
        lines.extend(_b64_lines(data_chunk, indent + "  "))
    lines.extend(
        [
            f"{indent}>",
            f"{indent}FLOATPOS 0 0 0 0",
            f"{indent}FXID {fxid}",
        ]
    )
    if project is not None and parmenvs:
        for lane in parmenvs:
            lines.extend(_emit_vst_parmenv(project, lane, indent=indent))
    lines.append(f"{indent}WAK 0 0")
    return lines


def _match_parmenvs_to_plugins(
    ordered_plugins: list[PluginInstance],
    automations: list[AutomationLane] | None,
    catalog: VstCatalog,
) -> dict[int, list[AutomationLane]]:
    """Assign each vst_param AutomationLane to the best matching plugin index in `ordered_plugins`."""
    assigned: dict[int, list[AutomationLane]] = {}
    if not ordered_plugins or not automations:
        return assigned
    resolved_guids = [
        catalog.resolve(p.guid, p.name, is_instrument_hint=p.is_instrument).guid.upper()
        for p in ordered_plugins
    ]
    for lane in automations:
        if lane.param_type != "vst_param" or lane.vst_param_id is None or not lane.points:
            continue
        lg = lane.plugin_guid.strip().upper()
        target_idx: int | None = None
        # Pass 1: exact (guid, is_instrument, slot_index)
        for idx, p in enumerate(ordered_plugins):
            if (
                lg
                and (p.guid.upper() == lg or resolved_guids[idx] == lg)
                and p.is_instrument == lane.plugin_is_instrument
                and lane.plugin_slot_index is not None
                and p.slot_index == lane.plugin_slot_index
            ):
                target_idx = idx
                break
        # Pass 2: (guid, is_instrument)
        if target_idx is None:
            for idx, p in enumerate(ordered_plugins):
                if (
                    lg
                    and (p.guid.upper() == lg or resolved_guids[idx] == lg)
                    and p.is_instrument == lane.plugin_is_instrument
                ):
                    target_idx = idx
                    break
        # Pass 3: guid match regardless of instrument flag
        if target_idx is None and lg:
            for idx, p in enumerate(ordered_plugins):
                if p.guid.upper() == lg or resolved_guids[idx] == lg:
                    target_idx = idx
                    break
        if target_idx is not None:
            assigned.setdefault(target_idx, []).append(lane)
    return assigned


def _emit_fxchain(
    plugins: list[PluginInstance],
    catalog: VstCatalog,
    include_state: bool,
    tag_name: str = "FXCHAIN",
    indent: str = "    ",
    project: ProjectIR | None = None,
    automations: list[AutomationLane] | None = None,
    track_num_channels: int = 2,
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
    parmenv_map = _match_parmenvs_to_plugins(ordered, automations, catalog)
    for idx, plug in enumerate(ordered):
        lines.extend(
            _emit_vst3_plugin(
                plug,
                catalog,
                include_state=include_state,
                indent=indent + "  ",
                project=project,
                parmenvs=parmenv_map.get(idx),
                track_num_channels=track_num_channels,
            )
        )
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
            val = _cubase_norm_fader_to_linear(pt.value)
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


def _emit_aux_automation(project: ProjectIR, lane: AutomationLane) -> list[str]:
    """Emit REAPER <AUXVOLENV> or <AUXMUTEENV> directly below the corresponding AUXRECV line."""
    if not lane.points or lane.param_type not in ("send_level", "send_mute"):
        return []
    tag = "AUXVOLENV" if lane.param_type == "send_level" else "AUXMUTEENV"
    def_shape = 1 if lane.param_type == "send_mute" else 0
    lines = [
        f"    <{tag}",
        "      ACT 1 -1",
        "      VIS 1 1 1",
        "      LANEHEIGHT 0 0",
        "      ARM 0",
        f"      DEFSHAPE {def_shape} -1 -1",
    ]
    for pt in lane.points:
        sec = _tick_to_reaper_seconds(project, pt.tick)
        if lane.param_type == "send_level":
            val = _cubase_norm_fader_to_linear(pt.value)
            shape = 0
        else:
            # Cubase send mute: >= 0.5 means muted -> REAPER AUXMUTEENV 0.0 = Muted, 1.0 = Unmuted
            val = 0.0 if pt.value >= 0.5 else 1.0
            shape = 1
        lines.append(f"      PT {sec:.9f} {val:.6f} {shape}")
    lines.append("    >")
    return lines


def _emit_midi_item(project: ProjectIR, part: MidiPart, trim_overlaps: bool = False) -> list[str]:
    """Emit a REAPER <ITEM> with inline <SOURCE MIDI> at 960 PPQ.

    By default (`trim_overlaps=False`), preserves raw lossless MIDI events:
    overlapping same-pitch notes, exact original durations, release velocities,
    and original Cubase event ordering are emitted untouched.
    """
    min_ev_tick = part.start_tick
    max_ev_tick = part.start_tick + part.length_ticks
    for n in part.notes:
        if n.velocity > 0:
            min_ev_tick = min(min_ev_tick, max(0.0, n.start_tick))
            max_ev_tick = max(max_ev_tick, max(0.0, n.start_tick + n.duration_ticks))
    for c in part.ccs:
        min_ev_tick = min(min_ev_tick, max(0.0, c.tick))
        max_ev_tick = max(max_ev_tick, max(0.0, c.tick))
    for pb in part.pitch_bends:
        min_ev_tick = min(min_ev_tick, max(0.0, pb.tick))
        max_ev_tick = max(max_ev_tick, max(0.0, pb.tick))
    for pc in part.program_changes:
        min_ev_tick = min(min_ev_tick, max(0.0, pc.tick))
        max_ev_tick = max(max_ev_tick, max(0.0, pc.tick))
    for at in part.aftertouches:
        min_ev_tick = min(min_ev_tick, max(0.0, at.tick))
        max_ev_tick = max(max_ev_tick, max(0.0, at.tick))
    for sx in part.sysex_events:
        if sx.data:
            min_ev_tick = min(min_ev_tick, max(0.0, sx.tick))
            max_ev_tick = max(max_ev_tick, max(0.0, sx.tick))

    item_start_tick = max(0.0, min_ev_tick)
    item_end_tick = max(item_start_tick + 1.0, max_ev_tick)
    pos_sec = _tick_to_reaper_seconds(project, item_start_tick)
    end_sec = _tick_to_reaper_seconds(project, item_end_tick)
    len_sec = max(0.01, end_sec - pos_sec)

    scale = REAPER_MIDI_PPQ / project.ppq
    # Tuple: (tick_rel, type_order, seq_idx, muted, hex_msg)
    events: list[tuple[int, int, int, bool, str]] = []
    next_seq = 0

    raw_notes: list[tuple[int, int, int, int, int, int, int, bool]] = []
    for n in part.notes:
        if n.velocity <= 0:
            continue
        s_rel = max(0, round((n.start_tick - item_start_tick) * scale))
        e_rel = max(s_rel, round((n.start_tick + n.duration_ticks - item_start_tick) * scale))
        seq = n.event_order if n.event_order >= 0 else next_seq
        next_seq += 1
        raw_notes.append(
            (s_rel, e_rel, n.channel & 0x0F, n.pitch & 0x7F, n.velocity & 0x7F, n.release_velocity & 0x7F, seq, bool(n.muted))
        )

    if trim_overlaps:
        # Optional legacy overlap-trimming mode: only trim overlaps among audible (non-muted) notes
        active_notes = [x for x in raw_notes if not x[7]]
        muted_notes = [x for x in raw_notes if x[7]]
        active_notes.sort(key=lambda x: (x[2], x[3], x[0], x[1], x[6]))
        for idx, (s_rel, e_rel, ch, pitch, vel, rvel, seq, is_m) in enumerate(active_notes):
            if idx + 1 < len(active_notes):
                ns, _, nch, npitch, _, _, _, _ = active_notes[idx + 1]
                if nch == ch and npitch == pitch and e_rel > ns:
                    e_rel = ns
            if e_rel <= s_rel:
                if (
                    idx + 1 < len(active_notes)
                    and active_notes[idx + 1][2] == ch
                    and active_notes[idx + 1][3] == pitch
                    and active_notes[idx + 1][0] == s_rel
                ):
                    continue
                e_rel = s_rel + 1
            events.append((s_rel, 2, seq, is_m, f"{0x90 | ch:02x} {pitch:02x} {vel:02x}"))
            events.append((e_rel, 1, seq, is_m, f"{0x80 | ch:02x} {pitch:02x} {rvel:02x}"))
        for s_rel, e_rel, ch, pitch, vel, rvel, seq, is_m in muted_notes:
            if e_rel <= s_rel:
                e_rel = s_rel + 1
            events.append((s_rel, 2, seq, is_m, f"{0x90 | ch:02x} {pitch:02x} {vel:02x}"))
            events.append((e_rel, 1, seq, is_m, f"{0x80 | ch:02x} {pitch:02x} {rvel:02x}"))
    else:
        # Lossless raw event mode: preserve overlapping same-pitch notes, exact durations, release velocity,
        # original order, and per-event mute flags (REAPER 'Em' vs 'E').
        for s_rel, e_rel, ch, pitch, vel, rvel, seq, is_m in raw_notes:
            if e_rel <= s_rel:
                e_rel = s_rel + 1
            events.append((s_rel, 2, seq, is_m, f"{0x90 | ch:02x} {pitch:02x} {vel:02x}"))
            events.append((e_rel, 1, seq, is_m, f"{0x80 | ch:02x} {pitch:02x} {rvel:02x}"))

    for cc in part.ccs:
        t_rel = max(0, round((cc.tick - item_start_tick) * scale))
        ch = cc.channel & 0x0F
        seq = cc.event_order if cc.event_order >= 0 else next_seq
        next_seq += 1
        events.append((t_rel, 0, seq, bool(cc.muted), f"{0xB0 | ch:02x} {cc.controller & 0x7F:02x} {cc.value & 0x7F:02x}"))

    for pb in part.pitch_bends:
        t_rel = max(0, round((pb.tick - item_start_tick) * scale))
        raw = max(0, min(16383, pb.value + 8192))
        lsb = raw & 0x7F
        msb = (raw >> 7) & 0x7F
        ch = pb.channel & 0x0F
        seq = pb.event_order if pb.event_order >= 0 else next_seq
        next_seq += 1
        events.append((t_rel, 0, seq, bool(pb.muted), f"{0xE0 | ch:02x} {lsb:02x} {msb:02x}"))

    for pc in part.program_changes:
        t_rel = max(0, round((pc.tick - item_start_tick) * scale))
        ch = pc.channel & 0x0F
        seq = pc.event_order if pc.event_order >= 0 else next_seq
        next_seq += 1
        events.append((t_rel, 0, seq, bool(pc.muted), f"{0xC0 | ch:02x} {pc.program & 0x7F:02x}"))

    for at in part.aftertouches:
        t_rel = max(0, round((at.tick - item_start_tick) * scale))
        ch = at.channel & 0x0F
        seq = at.event_order if at.event_order >= 0 else next_seq
        next_seq += 1
        if at.pitch is None:
            events.append((t_rel, 0, seq, bool(at.muted), f"{0xD0 | ch:02x} {at.value & 0x7F:02x} 00"))
        else:
            events.append((t_rel, 0, seq, bool(at.muted), f"{0xA0 | ch:02x} {at.pitch & 0x7F:02x} {at.value & 0x7F:02x}"))

    for sx in part.sysex_events:
        if sx.muted or not sx.data:
            # REAPER .rpp <X> blocks have no persistent per-event mute bit (verified on REAPER 7.79);
            # omit muted SysEx rather than firing it as an active unmuted message.
            continue
        t_rel = max(0, round((sx.tick - item_start_tick) * scale))
        framed_sx = sx.data
        if not framed_sx.startswith(b"\xf0"):
            framed_sx = b"\xf0" + framed_sx
        if not framed_sx.endswith(b"\xf7"):
            framed_sx = framed_sx + b"\xf7"
        if len(framed_sx) > 2:
            b64_sx = base64.b64encode(framed_sx).decode("ascii")
            seq = sx.event_order if sx.event_order >= 0 else next_seq
            next_seq += 1
            events.append((t_rel, 0, seq, False, f"__SYSEX__:{b64_sx}"))

    events.sort(key=lambda x: (x[0], x[1], x[2]))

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
    for tick_rel, _, _, is_muted, hex_msg in events:
        dt = max(0, tick_rel - last_t)
        last_t = tick_rel
        if hex_msg.startswith("__SYSEX__:"):
            b64_sx = hex_msg.removeprefix("__SYSEX__:")
            lines.append(f"        <X {dt} 0")
            lines.append(f"          {b64_sx}")
            lines.append("        >")
        else:
            ev_tag = "Em" if is_muted else "E"
            lines.append(f"        {ev_tag} {dt} {hex_msg}")

    end_rel = max(last_t, round((item_end_tick - item_start_tick) * scale))
    lines.append(f"        E {max(0, end_rel - last_t)} b0 7b 00")
    lines.extend(["      >", "    >"])
    return lines


def _emit_audio_item(
    project: ProjectIR,
    ev: AudioEvent,
    audio_base_dir: Path | None = None,
) -> list[str]:
    sr = ev.clip.sample_rate if (ev.clip and ev.clip.sample_rate > 0) else float(project.sample_rate)
    pos_sec = _tick_to_reaper_seconds(project, ev.start_tick)
    playrate = 1.0
    if ev.length_ticks is not None and ev.length_ticks > 0.0:
        # Cubase Musical Mode (PAudioWarpScale): event length and fades are in 480-PPQ musical ticks
        end_sec = _tick_to_reaper_seconds(project, ev.start_tick + ev.length_ticks)
        len_sec = max(0.001, end_sec - pos_sec)
        soffs_sec = max(0.0, ev.src_offset_frames / sr)
        src_len_sec = ev.length_frames / sr
        if src_len_sec > 0.0 and len_sec > 0.0:
            cand_rate = src_len_sec / len_sec
            if 0.01 <= cand_rate <= 100.0:
                playrate = cand_rate
        fi_sec = (
            max(0.0, _tick_to_reaper_seconds(project, ev.start_tick + ev.fade_in_ticks) - pos_sec)
            if ev.fade_in_ticks > 0.0
            else ev.fade_in_sec
        )
        fo_sec = (
            max(0.0, end_sec - _tick_to_reaper_seconds(project, ev.start_tick + ev.length_ticks - ev.fade_out_ticks))
            if ev.fade_out_ticks > 0.0
            else ev.fade_out_sec
        )
    else:
        len_sec = max(0.001, ev.length_frames / sr)
        soffs_sec = max(0.0, ev.src_offset_frames / sr)
        if ev.stretch_factor > 0.0 and abs(ev.stretch_factor - 1.0) > 1e-6:
            cand_rate = 1.0 / ev.stretch_factor
            if 0.01 <= cand_rate <= 100.0:
                playrate = cand_rate
        fi_sec = ev.fade_in_sec
        fo_sec = ev.fade_out_sec

    file_path = ev.clip.file_path if ev.clip else ""
    src_type = _source_type_for_path(file_path)
    if file_path and audio_base_dir is not None:
        try:
            rel_p = os.path.relpath(file_path, str(audio_base_dir))
            if not rel_p.startswith(".."):
                file_path = rel_p
        except ValueError:
            pass
    posix_path = file_path.replace("\\", "/")
    # Map Cubase fade curve [0..1] (0.5=linear) -> REAPER curvature [-1..1] (0=linear)
    fi_curv = max(-1.0, min(1.0, (ev.fade_in_curve - 0.5) * 2.0))
    fo_curv = max(-1.0, min(1.0, (ev.fade_out_curve - 0.5) * 2.0))
    fi_shape = 0 if abs(fi_curv) < 1e-4 else 1
    fo_shape = 0 if abs(fo_curv) < 1e-4 else 1

    lines = [
        "    <ITEM",
        f"      POSITION {pos_sec:.9f}",
        f"      LENGTH {len_sec:.9f}",
        "      LOOP 0",
        f"      SOFFS {soffs_sec:.9f}",
        f"      VOLPAN {ev.linear_gain:.6f} 0 1 -1",
    ]
    pitch_st = ev.pitch_semitones if math.isfinite(ev.pitch_semitones) else 0.0
    if abs(playrate - 1.0) > 1e-4 or abs(pitch_st) > 1e-4:
        pitch_str = "0" if abs(pitch_st) <= 1e-4 else f"{pitch_st:.6f}"
        lines.append(f"      PLAYRATE {playrate:.9f} 1 {pitch_str} -1 0 0.0025")
    lines.extend(
        [
            f"      FADEIN {fi_shape} {fi_sec:.6f} 0 1 0 {fi_curv:.4f} 0",
            f"      FADEOUT {fo_shape} {fo_sec:.6f} 0 1 0 {fo_curv:.4f} 0",
            f"      MUTE {1 if ev.muted else 0} 0",
            f"      NAME {_rpp_quote(ev.name)}",
        ]
    )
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
    receives: list[tuple[int, float, bool, int, int, int, list[AutomationLane]]],
    catalog: VstCatalog,
    include_vst_state: bool,
    audio_base_dir: Path | None = None,
    trim_overlaps: bool = False,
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

    nchan = max(2, min(64, int(tr.num_channels or 2)))
    if nchan % 2 == 1:
        nchan = min(64, nchan + 1)

    lines = [
        "  <TRACK",
        f"    NAME {_rpp_quote(tr.name)}",
    ]
    if tr.pan_mode == 6:
        d_l = max(-1.0, min(1.0, tr.dual_pan_l))
        d_r = max(-1.0, min(1.0, tr.dual_pan_r))
        lines.append("    PANMODE 6")
        lines.append(f"    VOLPAN {vol_lin:.6f} {pan:.6f} -1 {d_l:.6f} {d_r:.6f}")
    else:
        lines.append(f"    VOLPAN {vol_lin:.6f} {pan:.6f} -1 -1 1")
    lines.append(f"    MUTESOLO {mute_flag} {solo_flag} 0")
    if tr.phase_invert:
        lines.append("    IPHASE 1")
    lines.append(f"    ISBUS {isbus}")
    if nchan != 2:
        lines.append(f"    NCHAN {nchan}")
    lines.append(f"    MAINSEND {1 if tr.main_send else 0} 0")

    # Emit AUXRECV lines (and attached <AUXVOLENV>/<AUXMUTEENV>) on destination tracks
    for src_idx, level_db, pre_fader, src_chan, dst_chan, midi_flags, aux_envs in receives:
        mode = 3 if pre_fader else 0
        gain = _db_to_linear(level_db)
        lines.append(
            f"    AUXRECV {src_idx} {mode} {gain:.6f} 0 0 0 0 {src_chan} {dst_chan} -1:U {midi_flags} -1 ''"
        )
        for aux_lane in aux_envs:
            lines.extend(_emit_aux_automation(project, aux_lane))

    # Emit Cubase Pre-Gain (InputGain) as REAPER Pre-FX <VOLENV> envelope so gain staging precedes inserts
    if abs(tr.input_gain_db) > 0.01:
        pre_lin = max(0.0, min(16.0, _db_to_linear(tr.input_gain_db)))
        lines.extend(
            [
                "    <VOLENV",
                "      ACT 1 -1",
                "      VIS 0 1 1",
                "      LANEHEIGHT 0 0",
                "      ARM 0",
                "      DEFSHAPE 0 -1 -1",
                f"      PT 0.000000000 {pre_lin:.6f} 0",
                "    >",
            ]
        )

    # Emit reaper-frontend track-level Expression Map extension (P_EXT:RF_EXPRESSION_V1) when present
    if tr.expression_map is not None and tr.expression_map.slots:
        ext_b64 = encode_rf_expression_ext(tr.expression_map)
        if ext_b64:
            lines.extend(
                [
                    "    <EXT",
                    f"      RF_EXPRESSION_V1 {ext_b64}",
                    "    >",
                ]
            )

    # Emit track channel automation envelopes
    for lane in tr.automations:
        lines.extend(_emit_automation(project, lane))

    # Emit VST3 / VST2 FX chain (with attached <PARMENV> VST3 parameter envelopes)
    if tr.plugin_chain:
        lines.extend(
            _emit_fxchain(
                tr.plugin_chain,
                catalog,
                include_state=include_vst_state,
                tag_name="FXCHAIN",
                indent="    ",
                project=project,
                automations=tr.automations,
                track_num_channels=nchan,
            )
        )

    for mp in tr.midi_parts:
        lines.extend(_emit_midi_item(project, mp, trim_overlaps=trim_overlaps))
    for ae in tr.audio_events:
        lines.extend(_emit_audio_item(project, ae, audio_base_dir=audio_base_dir))
    lines.append("  >")
    return lines


def emit_rpp(
    project: ProjectIR,
    catalog: VstCatalog | None = None,
    include_vst_state: bool = True,
    audio_base_dir: Path | None = None,
    trim_overlaps: bool = False,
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
    if abs(project.master_volume_db) > 0.01:
        m_lin = _db_to_linear(project.master_volume_db)
        lines.append(f"  MASTER_VOLUME {m_lin:.6f} 0 -1 -1 0")
    if project.master_mute:
        lines.append("  MASTERMUTESOLO 1")

    if project.master_plugins:
        lines.extend(
            _emit_fxchain(
                project.master_plugins,
                cat,
                include_state=include_vst_state,
                tag_name="MASTERFXLIST",
                indent="  ",
                project=project,
                automations=project.master_automations,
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
                val = _cubase_norm_fader_to_linear(pt.value)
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

    # Build AUXRECV table: dest_track_index -> list[(src_idx, level_db, pre_fader, src_chan, dst_chan, midi_flags)]
    # Prefer explicit dest_track_index (exact multi-out / Rack links), then FX/Group bus names.
    name_to_idx: dict[str, int] = {}
    for i, tr in enumerate(project.tracks):
        key = tr.name.strip().lower()
        if not key:
            continue
        if key not in name_to_idx or tr.kind in ("fx", "group"):
            name_to_idx[key] = i
    receives_by_dest: dict[int, list[tuple[int, float, bool, int, int, int, list[AutomationLane]]]] = {}
    for src_i, tr in enumerate(project.tracks):
        # Index source track send automations by 1-based SendFolder slot index
        send_autos_by_slot: dict[int, list[AutomationLane]] = {}
        for lane in tr.automations:
            if lane.param_type in ("send_level", "send_mute") and lane.points and lane.plugin_slot_index is not None:
                send_autos_by_slot.setdefault(lane.plugin_slot_index, []).append(lane)
        for snd in tr.sends:
            if not snd.enabled:
                continue
            if snd.dest_track_index is not None and 0 <= snd.dest_track_index < len(project.tracks):
                dest_i: int | None = snd.dest_track_index
            else:
                key = snd.dest_name.strip().lower()
                dest_i = name_to_idx.get(key) if key else None
            if dest_i is not None and dest_i != src_i:
                aux_envs = send_autos_by_slot.get(snd.slot_index, []) if snd.slot_index is not None else []
                receives_by_dest.setdefault(dest_i, []).append(
                    (src_i, snd.level_db, snd.pre_fader, snd.src_chan, snd.dst_chan, snd.midi_flags, aux_envs)
                )

    for i, tr in enumerate(project.tracks):
        lines.extend(
            _emit_track(
                project,
                tr,
                receives=receives_by_dest.get(i, []),
                catalog=cat,
                include_vst_state=include_vst_state,
                audio_base_dir=audio_base_dir,
                trim_overlaps=trim_overlaps,
            )
        )

    lines.append(">")
    return "\n".join(lines) + "\n"


def write_rpp(
    project: ProjectIR,
    out_path: str | Path,
    catalog: VstCatalog | None = None,
    include_vst_state: bool = True,
    relative_audio: bool = False,
    trim_overlaps: bool = False,
) -> Path:
    dst = Path(out_path).resolve()
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(
        emit_rpp(
            project,
            catalog=catalog,
            include_vst_state=include_vst_state,
            audio_base_dir=dst.parent if relative_audio else None,
            trim_overlaps=trim_overlaps,
        ),
        encoding="utf-8",
    )
    return dst


def export_ir_to_midi(
    project: ProjectIR,
    out_mid: str | Path,
    track_index: int | None = None,
    trim_overlaps: bool = False,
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

        all_notes: list[tuple[int, int, int, int, int, int, int]] = []
        raw_evs: list[tuple[int, int, int, mido.Message]] = []
        next_seq = 0

        for part in tr.midi_parts:
            if part.muted:
                continue
            for n in part.notes:
                if n.muted or n.velocity <= 0:
                    continue
                s = max(0, round(n.start_tick + shift_ticks))
                e = max(s, round(n.start_tick + n.duration_ticks + shift_ticks))
                seq = n.event_order if n.event_order >= 0 else next_seq
                next_seq += 1
                all_notes.append(
                    (s, e, n.channel & 0x0F, n.pitch & 0x7F, n.velocity & 0x7F, n.release_velocity & 0x7F, seq)
                )
            for cc in part.ccs:
                if cc.muted:
                    continue
                seq = cc.event_order if cc.event_order >= 0 else next_seq
                next_seq += 1
                raw_evs.append(
                    (
                        max(0, round(cc.tick + shift_ticks)),
                        0,
                        seq,
                        mido.Message("control_change", channel=cc.channel & 0x0F, control=cc.controller & 0x7F, value=cc.value & 0x7F, time=0),
                    )
                )
            for pb in part.pitch_bends:
                if pb.muted:
                    continue
                seq = pb.event_order if pb.event_order >= 0 else next_seq
                next_seq += 1
                raw_evs.append(
                    (
                        max(0, round(pb.tick + shift_ticks)),
                        0,
                        seq,
                        mido.Message("pitchwheel", channel=pb.channel & 0x0F, pitch=max(-8192, min(8191, pb.value)), time=0),
                    )
                )
            for pc in part.program_changes:
                if pc.muted:
                    continue
                seq = pc.event_order if pc.event_order >= 0 else next_seq
                next_seq += 1
                raw_evs.append(
                    (
                        max(0, round(pc.tick + shift_ticks)),
                        0,
                        seq,
                        mido.Message("program_change", channel=pc.channel & 0x0F, program=pc.program & 0x7F, time=0),
                    )
                )
            for at in part.aftertouches:
                if at.muted:
                    continue
                if at.pitch is None:
                    msg = mido.Message("aftertouch", channel=at.channel & 0x0F, value=at.value & 0x7F, time=0)
                else:
                    msg = mido.Message("polytouch", channel=at.channel & 0x0F, note=at.pitch & 0x7F, value=at.value & 0x7F, time=0)
                seq = at.event_order if at.event_order >= 0 else next_seq
                next_seq += 1
                raw_evs.append((max(0, round(at.tick + shift_ticks)), 0, seq, msg))
            for sx in part.sysex_events:
                if sx.muted or not sx.data:
                    continue
                raw_sx = sx.data
                if raw_sx.startswith(b"\xf0"):
                    raw_sx = raw_sx[1:]
                if raw_sx.endswith(b"\xf7"):
                    raw_sx = raw_sx[:-1]
                if raw_sx:
                    seq = sx.event_order if sx.event_order >= 0 else next_seq
                    next_seq += 1
                    raw_evs.append(
                        (
                            max(0, round(sx.tick + shift_ticks)),
                            0,
                            seq,
                            mido.Message("sysex", data=list(raw_sx), time=0),
                        )
                    )

        if trim_overlaps:
            all_notes.sort(key=lambda x: (x[2], x[3], x[0], x[1], x[6]))
            trimmed: list[tuple[int, int, int, int, int, int, int]] = []
            for idx, (s, e, ch, pitch, vel, rvel, seq) in enumerate(all_notes):
                if idx + 1 < len(all_notes):
                    ns, _, nch, npitch, _, _, _ = all_notes[idx + 1]
                    if nch == ch and npitch == pitch and e > ns:
                        e = ns
                if e <= s:
                    if (
                        idx + 1 < len(all_notes)
                        and all_notes[idx + 1][2] == ch
                        and all_notes[idx + 1][3] == pitch
                        and all_notes[idx + 1][0] == s
                    ):
                        continue
                    e = s + 1
                trimmed.append((s, e, ch, pitch, vel, rvel, seq))
            all_notes = trimmed

        for s, e, ch, pitch, vel, rvel, seq in all_notes:
            if e <= s:
                e = s + 1
            raw_evs.append((s, 2, seq, mido.Message("note_on", channel=ch, note=pitch, velocity=vel, time=0)))
            raw_evs.append((e, 1, seq, mido.Message("note_off", channel=ch, note=pitch, velocity=rvel, time=0)))

        raw_evs.sort(key=lambda x: (x[0], x[1], x[2]))
        last_t = 0
        for tick, _, _, msg in raw_evs:
            mtrk.append(msg.copy(time=tick - last_t))
            last_t = tick
        mid.tracks.append(mtrk)

    mid.save(str(dst))
    return dst
