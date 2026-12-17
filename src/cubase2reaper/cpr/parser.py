"""Core offline Cubase .cpr parser producing a ProjectIR (tracks, MIDI, audio, VST3, sends, automation)."""

from __future__ import annotations

import hashlib
import math
import re
import struct
from pathlib import Path
from typing import Any, Callable

from cubase2reaper.cpr.arch_tree import ArchNode, parse_arch_tree
from cubase2reaper.cpr.container import (
    _read_cstr_u32,
    parse_named_record,
    parse_sections,
    parse_version_section,
)
from cubase2reaper.cpr.expression_map import (
    attach_expression_maps,
    extract_expression_maps_from_cpr_bytes,
)
from cubase2reaper.ir.model import (
    AudioClipRef,
    AudioEvent,
    AutomationLane,
    AutomationPoint,
    Marker,
    MidiAftertouch,
    MidiCC,
    MidiNote,
    MidiPart,
    MidiPitchBend,
    MidiProgramChange,
    MidiSysEx,
    PluginInstance,
    ProjectIR,
    SendRoute,
    TempoPoint,
    TimeSigPoint,
    Track,
)

DEFAULT_PPQ = 480
CUBASE_VST_PARAM_BASE = 0x1068  # 4200: Cubase VST3 automation tail_pid = 4200 + Vst::ParamID
# Localized Cubase system I/O bus folder names (EN, ZH-CN, DE, JA) skipped as non-musical buses
SYSTEM_FOLDER_NAMES = {
    "Input/Output Channels",
    "\u8f93\u5165/\u8f93\u51fa \u901a\u9053",
    "\u8f93\u5165/\u8f93\u51fa",
    "Eingangs-/Ausgangskan\u00e4le",
    "\u5165\u51fa\u529b\u30c1\u30e3\u30f3\u30cd\u30eb",
}
# Localized Cubase VST Instrument Rack folder names (plugins live in Devices -> Synth Rack)
VST_RACK_FOLDER_NAMES = {
    "VST Instruments",
    "VST-Instrumente",
    "\u673a\u67b6\u4e50\u5668",
    "VST \u4e50\u5668",
    "VST \u30a4\u30f3\u30b9\u30c8\u30a5\u30eb\u30e1\u30f3\u30c8",
}

# Built-in Cubase channel-strip / plumbing plugin names & GUIDs excluded from user VST3 FX chains
STOCK_CHANNEL_STRIP_NAMES = {
    "Input Filter",
    "Output",
    "Stereo Panner",
    "Standard Panner",
    "Stereo Combined Panner",
    "Stereo Balance Panner",
    "VST3 Panner",
    "SurroundPanner",
    "Channel EQ",
    "Pre Filter",
    "EQ",
    "Audio Input",
    "Audio Output",
    "MIDI Modifiers",
    "Splitter1",
    "Splitter2",
    "\u65e0\u6548\u679c",  # ZH-CN Cubase "No Effect" empty slot label
    "\u65e0\u97f3\u9636",  # ZH-CN Cubase "No Scale" empty slot label
}
STOCK_CHANNEL_STRIP_GUIDS = {
    "297BA567D83144E1AE921DEF07B41156",  # Cubase built-in Channel EQ
    "D56B9C6CA4F946018EED73EB83A74B58",  # Cubase Input Filter
    "44E1149EDB3E4387BDD827FEA3A39EE7",  # Cubase Standard Panner
    "A3CA1186A3A241FEA552717108932238",  # Cubase SurroundPan V2
    "56535453506132737572726F756E6470",  # Cubase SurroundPan
    "4A18B5A88A6B44D4B78F6E2FCC4746A2",  # Cubase DownmixPan
}


def _u32(buf: bytes, pos: int) -> int:
    return struct.unpack_from(">I", buf, pos)[0]


def _cubase_value_to_linear(val: float) -> float:
    """Exact Cubase fader taper (calibrated < 1e-6 dB against 700+ Value<->AnchorValue pairs).

    Knots: 32767 -> 2.0 (+6.02 dB), 25856 -> 1.0 (0 dB), 18688 -> 0.5 (-6.02 dB), 0 -> 0.0 (-inf).
    """
    if not math.isfinite(val) or val <= 0.0:
        return 0.0
    if val >= 25856.0:
        return min(4.0, 1.0 + (val - 25856.0) / 6911.0)
    if val >= 18688.0:
        return 0.5 + (val - 18688.0) / 14336.0
    return 0.5 * ((val / 18688.0) ** 2.0)


def _cubase_value_to_db(val: float) -> float:
    lin = _cubase_value_to_linear(val)
    if lin <= 1e-7:
        return -144.0
    return 20.0 * math.log10(lin)


def _decode_cubase_volume_dict(v: dict[str, Any]) -> float | None:
    """Decode Cubase Volume{Value, AnchorValue} dict to dB, handling Cubase 5 AnchorValue==0 quirk."""
    anchor = v.get("AnchorValue")
    raw_v = v.get("Value")
    if isinstance(raw_v, (int, float)) and raw_v <= 0.0:
        return -144.0
    if isinstance(anchor, (int, float)) and math.isfinite(anchor) and -144.0 <= anchor <= 24.0:
        # Cubase 5 leaves AnchorValue == 0.0 even when fader Value != 25856 (0 dB)
        if abs(anchor) < 1e-4 and isinstance(raw_v, (int, float)) and raw_v > 10.0 and abs(raw_v - 25856.0) > 1.0:
            return _cubase_value_to_db(float(raw_v))
        return float(anchor)
    if isinstance(raw_v, (int, float)) and raw_v > 10.0:
        return _cubase_value_to_db(float(raw_v))
    return None


def _read_first_cstr(data: bytes, node: ArchNode) -> str:
    if node.size < 4:
        return ""
    try:
        s, _ = _read_cstr_u32(data, node.start)
        return s
    except ValueError:
        return ""


def _parse_tempo_track(data: bytes, nodes: list[ArchNode]) -> list[TempoPoint]:
    tempos: list[TempoPoint] = []
    for nd in nodes:
        if nd.cls != "MTempoTrackEvent" or nd.size < 16:
            continue
        seg = data[nd.start : nd.end]
        cnt = _u32(seg, 0)
        if cnt == 0 or cnt > 50000:
            continue
        # Cubase stores cnt entries at 22-byte stride starting at offset 4:
        #   >f seconds_per_beat, >d time_sec, >d tick_480ppq, >H curve (0=step, 1=linear ramp)
        if len(seg) >= 4 + 22:
            parsed_cnt = 0
            for i in range(cnt):
                off = 4 + i * 22
                if off + 22 > len(seg):
                    break
                spb_i, _t_sec, tick_i, curve_i = struct.unpack_from(">fddH", seg, off)
                if 0.05 <= spb_i <= 6.0 and math.isfinite(tick_i) and -1e-6 <= tick_i < 1e10:
                    tempos.append(
                        TempoPoint(
                            tick=max(0.0, tick_i),
                            bpm=60.0 / spb_i,
                            linear=(curve_i == 1),
                        )
                    )
                    parsed_cnt += 1
                else:
                    break
            # Check Cubase Fixed ("Rehearsal") Tempo mode directly after the cnt * 22B table:
            # f32_be fixedModeBPM + u16_be modeFlag (1 = Fixed Tempo overrides inactive tempo track points).
            tail_off = 4 + parsed_cnt * 22
            if parsed_cnt == cnt and tail_off + 6 <= len(seg):
                fixed_bpm, mode_flag = struct.unpack_from(">fH", seg, tail_off)
                if mode_flag == 1 and math.isfinite(fixed_bpm) and 10.0 <= fixed_bpm <= 999.0:
                    return [TempoPoint(tick=0.0, bpm=float(fixed_bpm), linear=False)]
        else:
            # Compact single-entry fallback for minimal synthetic fixtures (<26 bytes)
            spb = struct.unpack_from(">f", seg, 4)[0]
            pos_tick = struct.unpack_from(">d", seg, 8)[0]
            if 0.05 <= spb <= 6.0 and math.isfinite(pos_tick) and abs(pos_tick) < 1e10:
                tempos.append(TempoPoint(tick=max(0.0, pos_tick), bpm=60.0 / spb))
    if not tempos:
        tempos.append(TempoPoint(tick=0.0, bpm=120.0))
    tempos.sort(key=lambda t: t.tick)
    return tempos


def _parse_signature_track(data: bytes, nodes: list[ArchNode]) -> list[TimeSigPoint]:
    sigs: list[TimeSigPoint] = []
    for nd in nodes:
        if nd.cls != "MSignatureTrackEvent" or nd.size < 12:
            continue
        seg = data[nd.start : nd.end]
        cnt = _u32(seg, 0)
        if cnt == 0 or cnt > 10000:
            continue
        # Cubase stores cnt entries at 16-byte stride starting at offset 4: (>I tick_480ppq, >H num, >H den, 8B pad/flags)
        for i in range(cnt):
            off = 4 + i * 16
            if off + 8 > len(seg):
                break
            pos_tick, num, den = struct.unpack_from(">IHH", seg, off)
            if 1 <= num <= 32 and den in (1, 2, 4, 8, 16, 32):
                sigs.append(TimeSigPoint(tick=float(pos_tick), numerator=num, denominator=den))
            else:
                break
    if not sigs:
        sigs.append(TimeSigPoint(tick=0.0, numerator=4, denominator=4))
    sigs.sort(key=lambda s: s.tick)
    return sigs


def _find_cstr_bom(buf: bytes, *, last: bool = False) -> str | None:
    """Extract a Cubase u32_be length-prefixed UTF-8 string terminated by '\\x00\\xef\\xbb\\xbf'.

    Validates the exact 4-byte length prefix so strings >= 32 bytes never swallow the low
    byte of the u32 length field (e.g. 0x20 ' ', 0x21 '!', 0x42 'B') as a leading character.
    """
    marker = b"\x00\xef\xbb\xbf"
    positions: list[int] = []
    pos = 0
    while True:
        idx = buf.find(marker, pos)
        if idx < 0:
            break
        positions.append(idx)
        pos = idx + 4
    if not positions:
        return None
    if last:
        positions.reverse()
    for bom_idx in positions:
        end = bom_idx + 4
        # Scan backwards up to 512 bytes for the matching u32_be length prefix
        lo = max(4, bom_idx - 512)
        for str_start in range(bom_idx, lo - 1, -1):
            expected_len = end - str_start
            if struct.unpack_from(">I", buf, str_start - 4)[0] == expected_len:
                raw = buf[str_start:bom_idx]
                if b"\x00" not in raw:
                    return raw.decode("utf-8", errors="replace")
    return None


def _parse_markers(
    data: bytes,
    nodes: list[ArchNode],
    sec_to_tick: Callable[[float], float] | None = None,
) -> list[Marker]:
    """Parse Cubase MMarkerEvent nodes into project Markers.

    Real Cubase MMarkerEvent layout:
      cstr_u32(name) + u32_be(marker_id) + u16_be(flags) + f64_be(pos_value)
    where pos_value is 480-PPQ ticks in musical mode or seconds when the parent
    MMarkerTrackEvent's MListNode uses linear timebase.
    """
    markers: list[Marker] = []
    linear_ranges: list[tuple[int, int]] = []
    for nd in nodes:
        if nd.cls == "MMarkerTrackEvent":
            ml = nd.find_first("MListNode")
            if ml is not None and _is_linear_list_node(data, ml):
                linear_ranges.append((ml.start, ml.end))

    for nd in nodes:
        if nd.cls != "MMarkerEvent" or nd.size < 12:
            continue
        seg = data[nd.start : nd.end]
        is_linear = any(lo <= nd.start < hi for lo, hi in linear_ranges)

        parsed_name: str | None = None
        pos_val: float | None = None

        # Primary: standard Cubase layout: cstr_u32(name) + u32_be(id) + u16_be(flags) + f64_be(pos)
        try:
            cand_name, off = _read_cstr_u32(seg, 0)
            if off + 14 <= len(seg):
                _mid, _mflags, cand_pos = struct.unpack_from(">IHd", seg, off)
                if math.isfinite(cand_pos) and -1e-6 <= cand_pos < 1e10:
                    parsed_name = cand_name or "Marker"
                    pos_val = max(0.0, float(cand_pos))
        except ValueError:
            pass

        # Fallback: compact synthetic fixture layout (u16 flags + f64 pos + BOM name)
        if pos_val is None and nd.size >= 12:
            cand_pos = struct.unpack_from(">d", seg, 2)[0]
            if math.isfinite(cand_pos) and 0.0 <= cand_pos < 1e10:
                pos_val = float(cand_pos)
                parsed_name = _find_cstr_bom(seg) or "Marker"

        if pos_val is None:
            continue
        tick = sec_to_tick(pos_val) if (is_linear and sec_to_tick is not None) else pos_val
        markers.append(Marker(tick=max(0.0, tick), name=parsed_name or "Marker"))

    markers.sort(key=lambda m: m.tick)
    return markers


def _skip_inline_obj(b: bytes, pos: int, is_64bit: bool = False) -> int | None:
    """Skip one serialized Steinberg object (0+ base decls + def/ref + size + body)."""
    tag_sz = 8 if is_64bit else 4
    sz_sz = 8 if is_64bit else 4
    tag_fmt = ">Q" if is_64bit else ">I"
    sz_fmt = ">Q" if is_64bit else ">I"
    cls_def = 0xFFFFFFFFFFFFFFFF if is_64bit else 0xFFFFFFFF
    cls_abs = 0xFFFFFFFFFFFFFFFE if is_64bit else 0xFFFFFFFE
    ref_msb = 0x8000000000000000 if is_64bit else 0x80000000

    while pos + tag_sz + 4 <= len(b) and struct.unpack_from(tag_fmt, b, pos)[0] == cls_abs:
        clen = _u32(b, pos + tag_sz)
        pos += tag_sz + 4 + clen + 2
    if pos + tag_sz + sz_sz > len(b):
        return None
    ref = struct.unpack_from(tag_fmt, b, pos)[0]
    if ref == cls_def:
        clen = _u32(b, pos + tag_sz)
        sz_off = pos + tag_sz + 4 + clen + 2
        if sz_off + sz_sz > len(b):
            return None
        sz = struct.unpack_from(sz_fmt, b, sz_off)[0]
        return sz_off + sz_sz + sz
    if ref & ref_msb:
        sz = struct.unpack_from(sz_fmt, b, pos + tag_sz)[0]
        return pos + tag_sz + sz_sz + sz
    return None


def _is_linear_list_node(data: bytes, list_node: ArchNode | None) -> bool:
    """Return True when an MListNode uses linear timebase (seconds instead of 480-PPQ ticks)."""
    if list_node is None or list_node.size < 16:
        return False
    seg = data[list_node.start : list_node.end]
    try:
        _, p2 = _read_cstr_u32(seg, 0)
    except ValueError:
        return False
    if p2 + 12 > len(seg):
        return False
    tb, scale_d = struct.unpack_from(">Id", seg, p2)
    return tb == 1 and abs(scale_d - 1.0) < 1e-6


def _is_linear_auto_list_node(data: bytes, list_node: ArchNode) -> bool:
    """Return True when an MAutoListNode uses linear timebase (seconds instead of ticks)."""
    if list_node.size < 16:
        return False
    tb, scale_d = struct.unpack_from(">Id", data, list_node.start + 4)
    return tb == 1 and abs(scale_d - 1.0) < 1e-6


def _decode_midi_part(
    data: bytes,
    part_event: ArchNode,
    warnings: list[str],
    is_64bit: bool = False,
    is_linear: bool = False,
    sec_to_tick: Callable[[float], float] | None = None,
) -> MidiPart | None:
    if part_event.size < 26:
        return None
    part_flags = struct.unpack_from(">H", data, part_event.start)[0]
    part_muted = bool(part_flags & 0x0002)
    part_pos, part_len, part_offset = struct.unpack_from(">ddd", data, part_event.start + 2)
    part_end = part_pos + part_len if part_len > 0.0 else float("inf")
    mp = part_event.find_first("MMidiPart")
    if mp is None or mp.size < 20:
        return None

    b = data[mp.start : mp.end]
    try:
        part_name, pos = _read_cstr_u32(b, 0)
    except ValueError:
        part_name, pos = "MIDI", 0

    # Cubase MMidiPart header after part name:
    #   32-bit RIFF: 12B (u32 + u32 + u32) + u32 ev_cnt + u8 n_inline
    #   64-bit RIF2: 20B (u32 + u64 + u64) + u32 ev_cnt + u8 n_inline
    hdr_pad = 20 if is_64bit else 12
    if pos + hdr_pad + 5 > len(b):
        return None
    ev_cnt = _u32(b, pos + hdr_pad)
    pos += hdr_pad + 4
    n_inline = b[pos]
    pos += 1
    if n_inline > 0:
        for _ in range(n_inline):
            nxt = _skip_inline_obj(b, pos, is_64bit=is_64bit)
            if nxt is None:
                break
            pos = nxt

    notes: list[MidiNote] = []
    ccs: list[MidiCC] = []
    pbs: list[MidiPitchBend] = []
    pcs: list[MidiProgramChange] = []
    ats: list[MidiAftertouch] = []
    sysexs: list[MidiSysEx] = []

    for ei in range(ev_cnt):
        if pos >= len(b):
            warnings.append(f"MIDI part '{part_name}' ended early at event {ei}/{ev_cnt}")
            break
        status = b[pos]
        if status == 0x00:
            nxt = _skip_inline_obj(b, pos + 1, is_64bit=is_64bit)
            if nxt is None:
                ref = _u32(b, pos + 1) if pos + 5 <= len(b) else 0
                warnings.append(f"MIDI part '{part_name}' unknown embedded ref 0x{ref:08x} at event {ei}")
                break
            pos = nxt
            continue

        if pos + 18 > len(b):
            warnings.append(f"MIDI part '{part_name}' truncated header at event {ei}")
            break

        ev_type = status & 0xF0
        # Cubase stores 0-based MIDI channel (0..15) in b[pos+9] (low nibble of status is 0x00),
        # and event flags in big-endian u16 at b[pos+12:pos+14] (bit 0x0002 = muted).
        ch = (b[pos + 9] & 0x0F) if (status & 0x0F) == 0 else (status & 0x0F)
        ev_pos = struct.unpack_from(">d", b, pos + 1)[0]
        d1 = b[pos + 10]
        d2 = b[pos + 11]
        ev_flags = struct.unpack_from(">H", b, pos + 12)[0]
        pos += 16
        prop_cnt = struct.unpack_from(">H", b, pos)[0]
        pos += 2

        prop_ok = True
        for _ in range(prop_cnt):
            if pos + 6 > len(b):
                prop_ok = False
                break
            ptype = struct.unpack_from(">H", b, pos + 4)[0]
            pos += 6
            if ptype in (1, 4):
                pos += 8
            elif ptype == 8:
                if pos + 4 > len(b):
                    prop_ok = False
                    break
                slen = _u32(b, pos)
                pos += 4 + slen
            elif ptype == 2:
                nxt = _skip_inline_obj(b, pos, is_64bit=is_64bit)
                if nxt is None:
                    warnings.append(f"MIDI part '{part_name}' unknown ptype=2 object at event {ei}")
                    prop_ok = False
                    break
                pos = nxt
            else:
                warnings.append(f"MIDI part '{part_name}' unsupported prop type {ptype} at event {ei}")
                prop_ok = False
                break
        if not prop_ok:
            break

        # Cubase stores MIDI event positions in part-local coordinates:
        # project_abs_pos = part_pos + ev_pos - part_offset (ticks in musical mode, seconds in linear mode)
        abs_pos = part_pos + ev_pos - part_offset
        is_muted = bool(ev_flags & 0x0002)
        tol = 1e-4 if is_linear else 0.5

        if ev_type == 0x90:
            if pos + 25 > len(b):
                break
            dur = struct.unpack_from(">d", b, pos)[0]
            off_vel = b[pos + 24]
            pos += 25
            vel = d2 & 0x7F
            # Respect Cubase part trim boundaries [part_pos, part_pos + part_len) and ignore vel=0 ghost notes
            if (
                vel == 0
                or not (math.isfinite(abs_pos) and math.isfinite(dur))
                or abs_pos < part_pos - tol
                or abs_pos >= part_end - tol
            ):
                continue
            clipped_dur = max(0.0, dur)
            if math.isfinite(part_end) and abs_pos + clipped_dur > part_end:
                clipped_dur = max(0.0, part_end - abs_pos)
            if is_linear and sec_to_tick is not None:
                start_tick = sec_to_tick(abs_pos)
                dur_ticks = max(0.0, sec_to_tick(abs_pos + clipped_dur) - start_tick)
            else:
                start_tick = abs_pos
                dur_ticks = clipped_dur
            notes.append(
                MidiNote(
                    start_tick=start_tick,
                    duration_ticks=dur_ticks,
                    channel=ch,
                    pitch=d1 & 0x7F,
                    velocity=vel,
                    release_velocity=off_vel & 0x7F,
                    muted=is_muted,
                    event_order=ei,
                )
            )
        elif ev_type == 0xB0:
            if math.isfinite(abs_pos) and part_pos - tol <= abs_pos <= part_end + tol:
                ev_tick = sec_to_tick(abs_pos) if (is_linear and sec_to_tick is not None) else abs_pos
                ccs.append(
                    MidiCC(
                        tick=ev_tick,
                        channel=ch,
                        controller=d1 & 0x7F,
                        value=d2 & 0x7F,
                        muted=is_muted,
                        event_order=ei,
                    )
                )
        elif ev_type == 0xE0:
            if math.isfinite(abs_pos) and part_pos - tol <= abs_pos <= part_end + tol:
                ev_tick = sec_to_tick(abs_pos) if (is_linear and sec_to_tick is not None) else abs_pos
                pb_val = (((d2 & 0x7F) << 7) | (d1 & 0x7F)) - 8192
                pbs.append(MidiPitchBend(tick=ev_tick, channel=ch, value=pb_val, muted=is_muted, event_order=ei))
        elif ev_type == 0xC0:
            if math.isfinite(abs_pos) and part_pos - tol <= abs_pos <= part_end + tol:
                ev_tick = sec_to_tick(abs_pos) if (is_linear and sec_to_tick is not None) else abs_pos
                pcs.append(
                    MidiProgramChange(
                        tick=ev_tick,
                        channel=ch,
                        program=d1 & 0x7F,
                        muted=is_muted,
                        event_order=ei,
                    )
                )
        elif ev_type == 0xD0:
            if math.isfinite(abs_pos) and part_pos - tol <= abs_pos <= part_end + tol:
                ev_tick = sec_to_tick(abs_pos) if (is_linear and sec_to_tick is not None) else abs_pos
                ats.append(
                    MidiAftertouch(
                        tick=ev_tick,
                        channel=ch,
                        value=d1 & 0x7F,
                        pitch=None,
                        muted=is_muted,
                        event_order=ei,
                    )
                )
        elif ev_type == 0xA0:
            if math.isfinite(abs_pos) and part_pos - tol <= abs_pos <= part_end + tol:
                ev_tick = sec_to_tick(abs_pos) if (is_linear and sec_to_tick is not None) else abs_pos
                ats.append(
                    MidiAftertouch(
                        tick=ev_tick,
                        channel=ch,
                        value=d2 & 0x7F,
                        pitch=d1 & 0x7F,
                        muted=is_muted,
                        event_order=ei,
                    )
                )
        elif ev_type == 0xF0:
            # SysEx payload: u32_be len1 + u32_be len2 + <len2 raw SysEx bytes>
            if pos + 8 > len(b):
                break
            sysex_len = _u32(b, pos + 4)
            raw_sx = b[pos + 8 : pos + 8 + sysex_len]
            pos += 8 + sysex_len
            if raw_sx and math.isfinite(abs_pos) and part_pos - tol <= abs_pos <= part_end + tol:
                ev_tick = sec_to_tick(abs_pos) if (is_linear and sec_to_tick is not None) else abs_pos
                sysexs.append(MidiSysEx(tick=ev_tick, data=raw_sx, muted=is_muted, event_order=ei))
        else:
            warnings.append(f"MIDI part '{part_name}' stopped at unknown MIDI status 0x{status:02x} (event {ei})")
            break

    if is_linear and sec_to_tick is not None:
        out_start = max(0.0, sec_to_tick(part_pos))
        out_len = max(0.0, sec_to_tick(part_pos + part_len) - out_start) if part_len > 0.0 else 0.0
        out_off = sec_to_tick(part_offset) if part_offset > 0.0 else 0.0
    else:
        out_start = max(0.0, part_pos)
        out_len = max(0.0, part_len)
        out_off = part_offset

    return MidiPart(
        name=part_name or "MIDI",
        start_tick=out_start,
        length_ticks=out_len,
        offset_ticks=out_off,
        notes=notes,
        ccs=ccs,
        pitch_bends=pbs,
        program_changes=pcs,
        aftertouches=ats,
        sysex_events=sysexs,
        muted=part_muted,
    )


def _parse_fnpath(data: bytes, fn_node: ArchNode) -> tuple[str, str]:
    b = data[fn_node.start : fn_node.end]
    try:
        filename, pos = _read_cstr_u32(b, 0)
    except ValueError:
        return "", ""
    rest = b[pos:]
    # Prefer exact length-validated UTF-8 BOM path or Windows drive path before POSIX '/...'
    # so a u32_be(47) length prefix (low byte 0x2F = '/') never prepends a spurious leading slash.
    directory = ""
    bom_dir = _find_cstr_bom(rest)
    if bom_dir and (re.match(r"^[A-Za-z]:\\", bom_dir) or bom_dir.startswith("/")):
        directory = bom_dir
    else:
        m = re.search(rb"([A-Za-z]:\\[^\x00]{1,300})", rest) or re.search(rb"(/[^\x00]{1,300})", rest)
        if m:
            raw_dir = m.group(1)
            if raw_dir.endswith(b"\xef\xbb\xbf"):
                raw_dir = raw_dir[:-3]
            directory = raw_dir.decode("utf-8", errors="replace").rstrip("\x00")
    return filename, directory


def _resolve_audio_file(
    filename: str,
    directory: str,
    project_dir: Path,
    audio_index: dict[str, Path] | None = None,
) -> str:
    if directory and filename:
        cand = Path(directory) / filename
        if cand.is_file():
            return str(cand)
    if filename:
        for sub in ("Audio", "Edits", ""):
            cand = (project_dir / sub / filename) if sub else (project_dir / filename)
            if cand.is_file():
                return str(cand)
        if audio_index is not None:
            hit = audio_index.get(filename.lower())
            if hit is not None and hit.is_file():
                return str(hit)
        if directory:
            return str(Path(directory) / filename)
        return str(project_dir / "Audio" / filename)
    return ""


def _build_local_audio_index(project_dir: Path) -> dict[str, Path]:
    """Build a case-insensitive filename index of audio files under `project_dir` (for relocated projects)."""
    exts = {".wav", ".aif", ".aiff", ".flac", ".mp3", ".ogg", ".m4a", ".w64", ".caf"}
    idx: dict[str, Path] = {}
    if not project_dir.is_dir():
        return idx
    try:
        for p in project_dir.rglob("*"):
            if "__MACOSX" in p.parts or p.name.startswith("._"):
                continue
            if p.is_file() and p.suffix.lower() in exts:
                key = p.name.lower()
                if key not in idx:
                    idx[key] = p
    except OSError:
        pass
    return idx


def _parse_warp_anchors(data: bytes, ws_node: ArchNode) -> list[tuple[float, float]]:
    """Parse Cubase PAudioWarpScale anchor points: u32_be count + count * (>dd sample_frame, tick_480ppq)."""
    if ws_node.size < 4:
        return []
    seg = data[ws_node.start : ws_node.end]
    cnt = _u32(seg, 0)
    if cnt == 0 or cnt > 100_000 or 4 + cnt * 16 > len(seg):
        return []
    anchors: list[tuple[float, float]] = []
    for i in range(cnt):
        sample_f, tick_f = struct.unpack_from(">dd", seg, 4 + i * 16)
        if math.isfinite(sample_f) and math.isfinite(tick_f) and sample_f >= -1e-6 and tick_f >= -1e-6:
            anchors.append((max(0.0, float(sample_f)), max(0.0, float(tick_f))))
    return anchors


def _warp_tick_to_sample(clip: AudioClipRef, tick: float) -> float:
    """Map a Musical Mode clip tick (480 PPQ) to its source WAV sample frame via PAudioWarpScale or source_bpm."""
    if tick <= 0.0:
        return 0.0
    anchors = clip.warp_anchors
    if len(anchors) >= 2:
        # Piecewise linear interpolation along sorted (sample, tick) warp anchors
        if tick <= anchors[0][1]:
            if anchors[0][1] > 1e-6:
                return anchors[0][0] * (tick / anchors[0][1])
            return anchors[0][0]
        for (s0, t0), (s1, t1) in zip(anchors, anchors[1:]):
            if tick <= t1 and t1 > t0 + 1e-9:
                frac = (tick - t0) / (t1 - t0)
                return s0 + frac * (s1 - s0)
        # Extrapolate past last anchor using last non-degenerate segment (or overall span)
        s0, t0 = anchors[-2]
        s1, t1 = anchors[-1]
        if t1 <= t0 + 1e-9:
            s0, t0 = anchors[0]
        if t1 > t0 + 1e-9:
            return s1 + (tick - t1) * ((s1 - s0) / (t1 - t0))
    bpm = clip.source_bpm if clip.source_bpm > 0.0 else 120.0
    sr = clip.sample_rate if clip.sample_rate > 0.0 else 48000.0
    return (tick / DEFAULT_PPQ) * (60.0 / bpm) * sr


def _parse_audio_event_attrs(
    data: bytes,
    ev_node: ArchNode,
    clip_node: ArchNode | None,
    *,
    is_64bit: bool = False,
) -> dict[str, Any]:
    """Parse Cubase MAudioEvent tagged attributes right after PAudioClip / clip ref.

    Observed tags (reversed Steinberg FourCC):
      - 'FrtS' (StrF, type 0x0004 float64): real-time time-stretch factor (>1 = stretched longer)
      - 'FtiP' (PitF, type 0x0004 float64): real-time pitch factor (2**(semitones/12))
      - 'vPFC' (CFPv, type 0x0082 ref): crossfade previous MAudioEvent reference
      - 'tNFC' (CFNt, type 0x0092 inline): crossfade next inline MAudioEvent node
    """
    ref_sz = 8 if is_64bit else 4
    pos = clip_node.end if clip_node is not None else (ev_node.start + 26 + ref_sz)
    if pos + 4 > ev_node.end:
        return {}
    n_attrs = _u32(data, pos)
    pos += 4
    if n_attrs == 0 or n_attrs > 64:
        return {}
    attrs: dict[str, Any] = {}
    for _ in range(n_attrs):
        if pos + 6 > ev_node.end:
            break
        tag = data[pos : pos + 4].decode("latin1")
        typ = struct.unpack_from(">H", data, pos + 4)[0]
        pos += 6
        if typ == 0x0004:
            if pos + 8 > ev_node.end:
                break
            attrs[tag] = struct.unpack_from(">d", data, pos)[0]
            pos += 8
        elif typ == 0x0082:
            if pos + ref_sz > ev_node.end:
                break
            attrs[tag] = struct.unpack_from(">Q" if is_64bit else ">I", data, pos)[0]
            pos += ref_sz
        elif typ == 0x0092:
            if pos + 4 + ref_sz > ev_node.end:
                break
            obj_sz = struct.unpack_from(">Q" if is_64bit else ">I", data, pos + 4)[0]
            pos += 4 + ref_sz + obj_sz
            attrs[tag] = ("inline", obj_sz)
        elif typ == 0x0001:
            if pos + 2 > ev_node.end:
                break
            attrs[tag] = struct.unpack_from(">h", data, pos)[0]
            pos += 2
        elif typ == 0x0002:
            if pos + 4 > ev_node.end:
                break
            attrs[tag] = struct.unpack_from(">i", data, pos)[0]
            pos += 4
        elif typ == 0x0003:
            if pos + 4 > ev_node.end:
                break
            attrs[tag] = struct.unpack_from(">f", data, pos)[0]
            pos += 4
        else:
            break
    return attrs


def _parse_audio_clip(
    data: bytes,
    clip_node: ArchNode,
    project_dir: Path,
    audio_index: dict[str, Path] | None = None,
) -> AudioClipRef:
    clip_name = _read_first_cstr(data, clip_node)
    # Explicit PAudioClip time-domain enum right after clip_name\x00[\xef\xbb\xbf]:
    # 0 = Musical Mode (480-PPQ ticks), 10 (0x0A) = Sample-frame timebase (including Free Warp).
    clip_time_domain: int | None = None
    cseg = data[clip_node.start : clip_node.end]
    first_child_rel = (clip_node.children[0].tag - clip_node.start) if clip_node.children else len(cseg)
    try:
        _, name_end = _read_cstr_u32(cseg, 0)
        if cseg[name_end : name_end + 3] == b"\xef\xbb\xbf":
            name_end += 3
        if name_end + 4 <= first_child_rel:
            dom = _u32(cseg, name_end)
            if dom in (0, 10):
                clip_time_domain = dom
    except ValueError:
        pass

    fn_nodes = [n for n in clip_node.walk() if n.cls == "FNPath"]
    filename, directory = "", ""
    for fn in fn_nodes:
        f, d = _parse_fnpath(data, fn)
        if f:
            filename, directory = f, d
            break

    file_path = _resolve_audio_file(filename, directory, project_dir, audio_index=audio_index)
    sample_rate = 48000.0
    channels = 2
    bit_depth = 24
    total_frames = 0

    af_node = next((n for n in clip_node.walk() if n.cls == "AudioFile"), None)
    if af_node and af_node.size >= 18:
        seg = data[af_node.start : af_node.end]
        total_frames = struct.unpack_from(">Q", seg, 0)[0]
        bit_depth = struct.unpack_from(">H", seg, 8)[0]
        channels = struct.unpack_from(">H", seg, 12)[0]
        sr_val = struct.unpack_from(">f", seg, 14)[0]
        if 8000.0 <= sr_val <= 384000.0:
            sample_rate = float(sr_val)

    ws_node = next((n for n in clip_node.walk() if n.cls == "PAudioWarpScale"), None)
    warp_anchors = _parse_warp_anchors(data, ws_node) if ws_node is not None else []
    if ws_node is None:
        musical_mode = False
    elif clip_time_domain == 10:
        # Free Warp on a linear/sample-based clip: PAudioWarpScale maps sample -> warped sample, not ticks.
        musical_mode = False
    elif clip_time_domain == 0:
        musical_mode = True
    else:
        # Synthetic/legacy fallback: tick-domain anchors have tick/sample << 0.25 (~0.015..0.035),
        # whereas Free Warp sample-to-sample anchors have ratio ~1.0.
        if warp_anchors and warp_anchors[-1][0] > 0.0:
            musical_mode = (warp_anchors[-1][1] / warp_anchors[-1][0]) < 0.25
        else:
            musical_mode = True

    source_bpm = 0.0
    pg_node = next((n for n in clip_node.walk() if n.cls == "PGridDefinition"), None)
    if pg_node is not None and pg_node.size >= 16:
        bpm_val = struct.unpack_from(">f", data, pg_node.start + 12)[0]
        if math.isfinite(bpm_val) and 10.0 <= bpm_val <= 999.0:
            source_bpm = float(bpm_val)
    if musical_mode and source_bpm <= 0.0 and len(warp_anchors) >= 2 and sample_rate > 0.0:
        ds = warp_anchors[-1][0] - warp_anchors[0][0]
        dt = warp_anchors[-1][1] - warp_anchors[0][1]
        if ds > 0.0 and dt > 0.0:
            cand_bpm = 60.0 * (dt / DEFAULT_PPQ) / (ds / sample_rate)
            if math.isfinite(cand_bpm) and 10.0 <= cand_bpm <= 999.0:
                source_bpm = float(cand_bpm)

    return AudioClipRef(
        name=clip_name or filename or "AudioClip",
        file_path=file_path,
        sample_rate=sample_rate,
        channels=channels if 1 <= channels <= 64 else 2,
        bit_depth=bit_depth if bit_depth in (8, 16, 24, 32, 64) else 24,
        total_frames=int(total_frames),
        musical_mode=musical_mode,
        source_bpm=source_bpm,
        warp_anchors=warp_anchors if musical_mode else [],
    )


def _decode_audio_event(
    data: bytes,
    ev_node: ArchNode,
    project_dir: Path,
    clip_registry: dict[str, AudioClipRef],
    clip_by_ref: dict[int, AudioClipRef] | None = None,
    is_64bit: bool = False,
    is_linear: bool = False,
    sec_to_tick: Callable[[float], float] | None = None,
    audio_index: dict[str, Path] | None = None,
) -> AudioEvent | None:
    if ev_node.size < 26:
        return None
    ev_flags = struct.unpack_from(">H", data, ev_node.start)[0]
    ev_muted = bool(ev_flags & 0x0002)
    start_pos, raw_length, raw_src_offset = struct.unpack_from(">ddd", data, ev_node.start + 2)
    if not (math.isfinite(start_pos) and math.isfinite(raw_length) and raw_length > 0):
        return None
    start_tick = sec_to_tick(start_pos) if (is_linear and sec_to_tick is not None) else start_pos

    clip: AudioClipRef | None = None
    # Use direct child PAudioClip only so an inline tNFC child MAudioEvent's clip cannot hijack this event.
    clip_node = next((c for c in ev_node.children if c.cls == "PAudioClip"), None)
    if clip_node is not None:
        clip = _parse_audio_clip(data, clip_node, project_dir, audio_index=audio_index)
        clip_registry[clip.name] = clip
    elif clip_by_ref:
        ref_sz = 8 if is_64bit else 4
        if ev_node.size >= 26 + ref_sz:
            ref = struct.unpack_from(">Q" if is_64bit else ">I", data, ev_node.start + 26)[0]
            if ref in clip_by_ref:
                clip = clip_by_ref[ref]

    ev_attrs = _parse_audio_event_attrs(data, ev_node, clip_node, is_64bit=is_64bit)
    stretch_factor = 1.0
    raw_frts = ev_attrs.get("FrtS")
    if isinstance(raw_frts, float) and math.isfinite(raw_frts) and 0.01 <= raw_frts <= 100.0:
        stretch_factor = raw_frts
    pitch_semitones = 0.0
    raw_ftip = ev_attrs.get("FtiP")
    if isinstance(raw_ftip, float) and math.isfinite(raw_ftip) and 0.01 <= raw_ftip <= 100.0:
        cand_st = 12.0 * math.log2(raw_ftip)
        if abs(cand_st) > 1e-4:
            pitch_semitones = cand_st

    tail_start = max((c.end for c in ev_node.children), default=ev_node.start + 26)
    tail = data[tail_start : ev_node.end]
    ev_name = clip.name if clip else "AudioEvent"
    linear_gain = 1.0

    # Event name is the last length-prefixed UTF-8 BOM string in tail (earlier BOM strings may be ARA metadata);
    # immediately following \x00\xef\xbb\xbf is u32(0) + f32_be(linear_gain) + 4..6 zero trailing bytes.
    bom_idx = tail.rfind(b"\x00\xef\xbb\xbf")
    parsed_name = _find_cstr_bom(tail, last=True)
    if parsed_name:
        ev_name = parsed_name
        if clip is None and ev_name in clip_registry:
            clip = clip_registry[ev_name]

    if bom_idx >= 0 and bom_idx + 12 <= len(tail):
        g = struct.unpack_from(">f", tail, bom_idx + 8)[0]
        if math.isfinite(g) and 0.0 <= g <= 16.0:
            linear_gain = float(g)
    elif bom_idx < 0 and len(tail) >= 4:
        g = struct.unpack_from(">f", tail, len(tail) - 4)[0]
        if math.isfinite(g) and 0.0 < g <= 16.0:
            linear_gain = float(g)

    is_musical_clip = bool(clip is not None and clip.musical_mode)
    sr = clip.sample_rate if clip and clip.sample_rate > 0 else 48000.0
    length_ticks: float | None = None
    src_offset_ticks: float | None = None
    if is_musical_clip and clip is not None:
        length_ticks = float(raw_length)
        eff_off_ticks = max(0.0, float(raw_src_offset) / stretch_factor) if math.isfinite(raw_src_offset) else 0.0
        eff_len_ticks = float(raw_length) / stretch_factor
        src_offset_ticks = eff_off_ticks
        src_start_f = _warp_tick_to_sample(clip, eff_off_ticks)
        src_end_f = _warp_tick_to_sample(clip, eff_off_ticks + eff_len_ticks)
        length_frames = max(1.0, src_end_f - src_start_f)
        src_offset_frames = max(0.0, src_start_f)
    else:
        # Non-Musical Mode: raw_length is stretched timeline length in sample frames;
        # raw_src_offset is also scaled by stretch_factor (FrtS), so unstretched source WAV offset is raw_src_offset / stretch_factor.
        length_frames = float(raw_length)
        src_offset_frames = (
            max(0.0, float(raw_src_offset) / stretch_factor) if math.isfinite(raw_src_offset) else 0.0
        )

    fade_in_sec = 0.0
    fade_out_sec = 0.0
    fade_in_ticks = 0.0
    fade_out_ticks = 0.0
    fade_in_curve = 0.5
    fade_out_curve = 0.5
    for fnode in ev_node.children:
        if fnode.cls in ("MFadeIn", "MFadeOut") and fnode.size >= 40:
            # Active MFadeIn/MFadeOut nodes end with 32B: >dddd (fade_len, 0.0, 1.0, curve_0..1)
            # In Musical Mode clips fade_len is in 480-PPQ ticks; otherwise in timeline audio sample frames.
            val, c0, c1, c2 = struct.unpack_from(">dddd", data, fnode.end - 32)
            if (
                math.isfinite(val)
                and abs(c0) < 1e-6
                and abs(c1 - 1.0) < 1e-6
                and 0.0 <= c2 <= 1.0
                and 0.0 < val < raw_length
            ):
                if fnode.cls == "MFadeIn":
                    if is_musical_clip:
                        fade_in_ticks = float(val)
                    else:
                        fade_in_sec = val / sr
                    fade_in_curve = float(c2)
                else:
                    if is_musical_clip:
                        fade_out_ticks = float(val)
                    else:
                        fade_out_sec = val / sr
                    fade_out_curve = float(c2)

    return AudioEvent(
        name=ev_name,
        start_tick=max(0.0, start_tick),
        length_frames=length_frames,
        src_offset_frames=src_offset_frames,
        length_ticks=length_ticks,
        src_offset_ticks=src_offset_ticks,
        stretch_factor=stretch_factor,
        pitch_semitones=pitch_semitones,
        linear_gain=linear_gain,
        fade_in_sec=fade_in_sec,
        fade_out_sec=fade_out_sec,
        fade_in_ticks=fade_in_ticks,
        fade_out_ticks=fade_out_ticks,
        fade_in_curve=fade_in_curve,
        fade_out_curve=fade_out_curve,
        clip=clip,
        muted=ev_muted,
    )


def _extract_plugins_from_blob(seg: bytes, track_is_instrument: bool = False) -> list[PluginInstance]:
    """Extract user-mounted VST3 instruments & insert FX with their FUIDs and component/controller states."""
    uid_pat = struct.pack(">I", 11) + b"Plugin UID\x00"
    orig_name_pat = struct.pack(">I", 21) + b"Original Plugin Name\x00"
    name_pat = struct.pack(">I", 12) + b"Plugin Name\x00"
    ac_pat = b"audioComponent\x00\x00\x02\x00\x07"
    ec_pat = b"editController\x00\x00\x02\x00\x07"
    byp_pat = struct.pack(">I", 7) + b"Bypass\x00"
    act_pat = struct.pack(">I", 7) + b"Active\x00"
    ins_pat = struct.pack(">I", 13) + b"InsertFolder\x00"
    rt_pat = struct.pack(">I", 10) + b"RuntimeID\x00"
    slot_type_pat = struct.pack(">I", 9) + b"SlotType\x00"
    id_str_pat = struct.pack(">I", 9) + b"IDString\x00"
    sc_bus_pat = struct.pack(">I", 19) + b"Sidechain Bus Id 0\x00"

    # Track InsertFolder ranges ([ins_idx, ins_end)) for both channel-level bypass and 1-based slot indexing.
    insert_ranges: list[tuple[int, int, bool]] = []
    ins_pos = 0
    while True:
        ins_idx = seg.find(ins_pat, ins_pos)
        if ins_idx < 0:
            break
        ins_pos = ins_idx + len(ins_pat)
        is_bypassed = False
        bi = seg.find(byp_pat, ins_idx, min(len(seg), ins_idx + 128))
        if bi >= 0:
            try:
                (_, bval), _ = parse_named_record(seg, bi, max_depth=2)
                is_bypassed = bool(bval)
            except ValueError:
                pass
        ends = [
            p
            for kw in (
                struct.pack(">I", 11) + b"SendFolder\x00",
                b"SummingMode\x00",
                ins_pat,
            )
            if (p := seg.find(kw, ins_pos)) > ins_idx
        ]
        insert_ranges.append((ins_idx, min(ends) if ends else len(seg), is_bypassed))
    bypassed_insert_ranges = [(lo, hi) for lo, hi, byp in insert_ranges if byp]

    plugins: list[PluginInstance] = []
    seen_rt_keys: set[tuple[str, int]] = set()
    seen_state_keys: set[tuple[str, bytes, bytes]] = set()
    pos = 0
    while True:
        idx = seg.find(uid_pat, pos)
        if idx < 0:
            break
        pos = idx + len(uid_pat)
        try:
            (_, uid_obj), _ = parse_named_record(seg, idx, max_depth=3)
        except ValueError:
            continue
        guid = uid_obj.get("GUID", "") if isinstance(uid_obj, dict) else ""
        guid = str(guid).strip().upper()
        if len(guid) != 32 or not re.fullmatch(r"[0-9A-F]{32}", guid):
            continue
        if guid in STOCK_CHANNEL_STRIP_GUIDS:
            continue

        # Inspect slot header immediately preceding Plugin UID for RuntimeID and 'Synth Slot' marker
        pre_win = seg[max(0, idx - 160) : idx]
        is_synth_slot = b"Synth Slot\x00" in pre_win
        slot_rt: int | None = None
        ri = pre_win.rfind(rt_pat)
        if ri >= 0:
            try:
                (_, rt_val), _ = parse_named_record(pre_win, ri, max_depth=2)
                if isinstance(rt_val, int):
                    slot_rt = rt_val
            except ValueError:
                pass

        # Scope up to the next Plugin UID (or 4 MB max for huge samplers like Kontakt)
        nxt = seg.find(uid_pat, pos)
        scope_end = nxt if (nxt > 0 and nxt - idx <= 8 * 1024 * 1024) else min(len(seg), idx + 4 * 1024 * 1024)
        scope = seg[idx:scope_end]

        pname = ""
        # Prefer 'Original Plugin Name' (true plugin identity even after user renames the track)
        for pat in (orig_name_pat, name_pat):
            pi = scope.find(pat)
            if 0 <= pi < 4096:
                try:
                    (_, raw_n), _ = parse_named_record(scope, pi, max_depth=2)
                    if isinstance(raw_n, str) and raw_n.strip():
                        pname = raw_n.strip()
                        break
                except ValueError:
                    pass
        if pname in STOCK_CHANNEL_STRIP_NAMES:
            continue

        comp_state = b""
        comp_end = 0
        ai = scope.find(ac_pat)
        if ai >= 0:
            blen_pos = ai + len(ac_pat)
            if blen_pos + 4 <= len(scope):
                blen = _u32(scope, blen_pos)
                if 0 < blen <= len(scope) - (blen_pos + 4):
                    comp_state = scope[blen_pos + 4 : blen_pos + 4 + blen]
                    comp_end = blen_pos + 4 + blen

        ctrl_state = b""
        ctrl_end = comp_end
        ei = scope.find(ec_pat, comp_end)
        if ei >= 0:
            blen_pos = ei + len(ec_pat)
            if blen_pos + 4 <= len(scope):
                blen = _u32(scope, blen_pos)
                if 0 <= blen <= len(scope) - (blen_pos + 4):
                    if blen > 0:
                        ctrl_state = scope[blen_pos + 4 : blen_pos + 4 + blen]
                    ctrl_end = blen_pos + 4 + blen

        # Skip empty/uninstantiated stock slots without any state blob or recognizable name
        if not comp_state and not pname:
            continue

        # Parse slot Active / Bypass flags placed immediately after editController (up to next RuntimeID/Slot)
        bypass = any(lo <= idx < hi for lo, hi in bypassed_insert_ranges)
        slot_tail_end = min(len(scope), ctrl_end + 512)
        for boundary_pat in (rt_pat, struct.pack(">I", 5) + b"Slot\x00"):
            nxt_b = scope.find(boundary_pat, ctrl_end, slot_tail_end)
            if nxt_b > ctrl_end:
                slot_tail_end = nxt_b
        slot_tail = scope[ctrl_end:slot_tail_end]
        id_string = ""
        idi = slot_tail.find(id_str_pat)
        if idi >= 0:
            try:
                (_, idv), _ = parse_named_record(slot_tail, idi, max_depth=2)
                if isinstance(idv, str) and idv.strip():
                    id_string = idv.strip()
            except ValueError:
                pass
        sidechain_bus_uid: int | None = None
        sci = scope.find(sc_bus_pat, 0, min(len(scope), max(4096, comp_end + 512)))
        if sci >= 0:
            try:
                (_, scv), _ = parse_named_record(scope, sci, max_depth=2)
                if isinstance(scv, int) and scv > 0:
                    sidechain_bus_uid = scv
            except ValueError:
                pass
        aci = slot_tail.find(act_pat)
        if aci >= 0:
            try:
                (_, aval), _ = parse_named_record(slot_tail, aci, max_depth=2)
                if isinstance(aval, int) and aval == 0:
                    bypass = True
            except ValueError:
                pass
        bi = slot_tail.find(byp_pat)
        if bi >= 0:
            try:
                (_, bval), _ = parse_named_record(slot_tail, bi, max_depth=2)
                if bool(bval):
                    bypass = True
            except ValueError:
                pass

        # Xfer OTT.vst3 bug: when Cubase bypasses OTT via VST3 kIsBypass (float[19] == 1.0 in 80B state),
        # REAPER calling OTT::process() with host BYPASS=0 outputs -inf dB silence unless host bypass is set.
        if (
            guid == "565354586654546F7474000000000000"
            and len(comp_state) == 80
            and struct.unpack_from("<f", comp_state, 76)[0] >= 0.5
        ):
            bypass = True

        # Deduplicate mirror InsertFolder snapshots:
        # 1) Prefer (guid, slot_runtime_id) when present so nondeterministic plugin XMLs (AmpliTube/Waves)
        #    collapse across dual mirrors while distinct instances (different RuntimeIDs) are preserved.
        # 2) Fall back to exact state digest when no Slot RuntimeID precedes Plugin UID.
        state_key = (
            guid,
            hashlib.blake2b(comp_state, digest_size=16).digest(),
            hashlib.blake2b(ctrl_state, digest_size=16).digest(),
        )
        if slot_rt is not None:
            rt_key = (guid, slot_rt)
            if rt_key in seen_rt_keys:
                continue
            seen_rt_keys.add(rt_key)
            seen_state_keys.add(state_key)
        else:
            if state_key in seen_state_keys:
                continue
            seen_state_keys.add(state_key)

        # Compute 1-based Insert slot index (number of SlotType terminators preceding this slot in InsertFolder + 1)
        slot_index: int | None = None
        if not is_synth_slot:
            for lo, hi, _ in insert_ranges:
                if lo <= idx < hi:
                    slot_index = seg.count(slot_type_pat, lo, idx) + 1
                    break

        plugins.append(
            PluginInstance(
                name=pname or guid[:12],
                guid=guid,
                is_instrument=(track_is_instrument and is_synth_slot),
                bypass=bypass,
                component_state=comp_state,
                controller_state=ctrl_state,
                slot_index=slot_index,
                id_string=id_string,
                sidechain_bus_uid=sidechain_bus_uid,
            )
        )
    if track_is_instrument and plugins and not any(p.is_instrument for p in plugins):
        plugins[-1].is_instrument = True
        plugins[-1].slot_index = None
    return plugins


def _extract_sends_from_blob(
    seg: bytes,
    bus_uid_to_name: dict[int, str] | None = None,
    sidechain_uid_to_dest: dict[int, str] | None = None,
) -> list[SendRoute]:
    """Extract active mixer sends (FX/Group buses + VST3 sidechain targets) from a channel node."""
    sends: list[SendRoute] = []
    seen_rt: set[int] = set()
    seen_legacy: set[tuple[str, float, bool]] = set()

    # 1. Modern Cubase SendFolder -> Slot array (Output.Value maps to FX/Group Bus UID or Sidechain Bus Id 0)
    if bus_uid_to_name or sidechain_uid_to_dest:
        sf_pat = struct.pack(">I", 11) + b"SendFolder\x00"
        slot_pat = struct.pack(">I", 5) + b"Slot\x00"
        byp_pat = struct.pack(">I", 7) + b"Bypass\x00"
        pos = 0
        while True:
            si = seg.find(sf_pat, pos)
            if si < 0:
                break
            pos = si + len(sf_pat)
            # Respect channel-level SendFolder.Bypass
            sf_byp = False
            bi = seg.find(byp_pat, si, min(len(seg), si + 128))
            if bi >= 0:
                try:
                    (_, bval), _ = parse_named_record(seg, bi, max_depth=2)
                    sf_byp = bool(bval)
                except ValueError:
                    pass
            if sf_byp:
                continue
            sli = seg.find(slot_pat, si, min(len(seg), si + 256))
            if sli < 0:
                continue
            try:
                (_, slots), _ = parse_named_record(seg, sli, max_depth=6)
            except ValueError:
                continue
            if not isinstance(slots, list):
                continue
            for slot_idx_1, item in enumerate(slots, start=1):
                if not isinstance(item, dict) or not item.get("On"):
                    continue
                rt_id = item.get("RuntimeID")
                if isinstance(rt_id, int):
                    if rt_id in seen_rt:
                        continue
                    seen_rt.add(rt_id)
                out_obj = item.get("Output")
                dest_id = out_obj.get("Value") if isinstance(out_obj, dict) else None
                if not isinstance(dest_id, int):
                    continue
                is_sc = False
                if bus_uid_to_name and dest_id in bus_uid_to_name:
                    dest_name = bus_uid_to_name[dest_id]
                elif sidechain_uid_to_dest and dest_id in sidechain_uid_to_dest:
                    dest_name = sidechain_uid_to_dest[dest_id]
                    is_sc = True
                else:
                    continue
                lvl_obj = item.get("Volume")
                level_db = 0.0
                if isinstance(lvl_obj, dict):
                    dec_db = _decode_cubase_volume_dict(lvl_obj)
                    if dec_db is not None:
                        level_db = dec_db
                pre = bool(item.get("PrePost", item.get("PreFader", 0)))
                sends.append(
                    SendRoute(
                        dest_name=dest_name,
                        level_db=level_db,
                        pre_fader=pre,
                        enabled=True,
                        src_chan=0,
                        dst_chan=2 if is_sc else 0,
                        midi_flags=31 if is_sc else 0,
                        slot_index=slot_idx_1,
                        is_sidechain=is_sc,
                    )
                )

    # 2. Legacy named-record 'Send' fallback
    send_pat = struct.pack(">I", 5) + b"Send\x00"
    pos = 0
    while True:
        idx = seg.find(send_pat, pos)
        if idx < 0:
            break
        pos = idx + len(send_pat)
        try:
            (_, sval), _ = parse_named_record(seg, idx, max_depth=4)
        except ValueError:
            continue
        items = sval if isinstance(sval, list) else ([sval] if isinstance(sval, dict) else [])
        for item in items:
            if not isinstance(item, dict):
                continue
            dest = str(item.get("Destination") or item.get("DestName") or item.get("Name") or "").strip()
            enabled = bool(item.get("On", item.get("Enable", item.get("Active", 0))))
            if not dest or not enabled:
                continue
            lvl_obj = item.get("Level") or item.get("Volume")
            level_db = 0.0
            if isinstance(lvl_obj, dict) and isinstance(lvl_obj.get("AnchorValue"), (int, float)):
                level_db = float(lvl_obj["AnchorValue"])
            elif isinstance(lvl_obj, (int, float)):
                level_db = float(lvl_obj)
            pre = bool(item.get("PrePost", item.get("PreFader", 0)))
            lkey = (dest, round(level_db, 4), pre)
            if lkey not in seen_legacy:
                seen_legacy.add(lkey)
                sends.append(SendRoute(dest_name=dest, level_db=level_db, pre_fader=pre, enabled=enabled))
    return sends


_INSERTS_SLOT_RE = re.compile(
    r"^Inserts\\Slot(?:\s+(\d+))?\\([0-9A-Fa-f]{32})(?:-.*)?$"
)
_SYNTH_SLOT_RE = re.compile(r"^Slot\\([0-9A-Fa-f]{32})(?:-.*)?$")
_SENDS_SLOT_RE = re.compile(r"^Sends\\Slot(?:\s+(\d+))?$")


def _resolve_automation_track_node(
    data: bytes,
    auto_ev: ArchNode,
    tail: bytes,
    auto_track_by_ref: dict[int, ArchNode] | None,
    is_64bit: bool = False,
) -> ArchNode | None:
    """Return inline MAutomationTrack child or resolve a deduplicated ARCH back-reference ('shtE' or bare offset)."""
    at_node = auto_ev.find_first("MAutomationTrack")
    if at_node is not None:
        return at_node
    if not auto_track_by_ref:
        return None
    si = tail.find(b"shtE")
    if si >= 0:
        # 32-bit RIFF stores the ARCH-body offset at si + 14 (u32_be); 64-bit RIF2 may store u64_be or u32_be nearby.
        if not is_64bit and si + 18 <= len(tail):
            cand = struct.unpack_from(">I", tail, si + 14)[0]
            if cand in auto_track_by_ref:
                return auto_track_by_ref[cand]
        if is_64bit:
            for off in range(si + 10, min(len(tail) - 8, si + 28) + 1):
                cand64 = struct.unpack_from(">Q", tail, off)[0]
                if cand64 in auto_track_by_ref:
                    return auto_track_by_ref[cand64]
        for off in range(si + 8, min(len(tail) - 4, si + 24) + 1):
            cand32 = struct.unpack_from(">I", tail, off)[0]
            if cand32 in auto_track_by_ref:
                return auto_track_by_ref[cand32]
    # Older Cubase 34B bare-offset back-reference: tail[4:8] (32-bit) or tail[4:12] (64-bit)
    if is_64bit and len(tail) >= 12:
        cand64 = struct.unpack_from(">Q", tail, 4)[0]
        if cand64 in auto_track_by_ref:
            return auto_track_by_ref[cand64]
    if len(tail) >= 8:
        cand32 = struct.unpack_from(">I", tail, 4)[0]
        if cand32 in auto_track_by_ref:
            return auto_track_by_ref[cand32]
    return None


def _extract_automations(
    data: bytes,
    track_event_node: ArchNode,
    sec_to_tick: Callable[[float], float] | None = None,
    auto_track_by_ref: dict[int, ArchNode] | None = None,
    is_64bit: bool = False,
) -> list[AutomationLane]:
    """Extract non-empty MAutomationTrackEvent -> MAutoListNode -> MParamEvent curves.

    Supports track channel lanes (volume, pan, mute), VST3 insert & instrument parameter
    automation (Inserts\\Slot[ N]\\<FUID>, Slot\\<FUID> with tail_pid = 4200 + Vst::ParamID),
    send slot automation, and deduplicated 'shtE' MAutomationTrack back-references.
    """
    lanes: list[AutomationLane] = []
    for auto_ev in [n for n in track_event_node.walk() if n.cls == "MAutomationTrackEvent"]:
        list_node = auto_ev.find_first("MAutoListNode")
        if list_node is None:
            continue
        is_linear = _is_linear_auto_list_node(data, list_node)
        pts: list[AutomationPoint] = []
        for pe in list_node.find_children("MParamEvent"):
            if pe.size < 12:
                continue
            pos_val, val = struct.unpack_from(">df", data, pe.start)
            if math.isfinite(pos_val) and math.isfinite(val) and 0.0 <= pos_val < 1e10:
                tick = sec_to_tick(pos_val) if (is_linear and sec_to_tick is not None) else pos_val
                pts.append(AutomationPoint(tick=tick, value=float(val)))
        if not pts:
            continue
        pts.sort(key=lambda p: p.tick)

        last_child_end = max((c.end for c in auto_ev.children), default=auto_ev.start)
        tail = data[last_child_end : auto_ev.end]
        raw_pid = _u32(tail, len(tail) - 10) if len(tail) >= 10 else None
        at_node = _resolve_automation_track_node(
            data, auto_ev, tail, auto_track_by_ref=auto_track_by_ref, is_64bit=is_64bit
        )

        param_type = "unknown"
        plugin_guid = ""
        plugin_is_inst = False
        plugin_slot_idx: int | None = None
        vst_param_id: int | None = None
        param_name = ""

        if at_node is not None and at_node.size >= 6:
            at_seg = data[at_node.start : at_node.end]
            at_tag = _u32(at_seg, 2)
            if at_tag == 2 and raw_pid is not None:
                if raw_pid == 0x0401:
                    param_type = "volume"
                elif raw_pid == 0x0403:
                    param_type = "mute"
                elif raw_pid >= CUBASE_VST_PARAM_BASE and track_event_node.cls == "MDeviceTrackEvent":
                    # Rack/instrument synth device node parameter automation (e.g. inside VST Instruments/<SlotName>)
                    param_type = "vst_param"
                    plugin_is_inst = True
                    vst_param_id = raw_pid - CUBASE_VST_PARAM_BASE
                    param_name = f"Synth:{vst_param_id}"
            elif at_tag == 7 and len(at_seg) >= 10:
                slen = _u32(at_seg, 6)
                path_str = ""
                if 0 < slen <= len(at_seg) - 10:
                    path_str = at_seg[10 : 10 + slen].split(b"\x00")[0].decode("utf-8", errors="replace")
                if path_str == "Panner" or "Panner" in path_str:
                    param_type = "pan"
                elif m := _INSERTS_SLOT_RE.match(path_str):
                    param_type = "vst_param"
                    plugin_slot_idx = int(m.group(1)) if m.group(1) else 1
                    plugin_guid = m.group(2).upper()
                    plugin_is_inst = False
                    if raw_pid is not None and raw_pid >= CUBASE_VST_PARAM_BASE:
                        vst_param_id = raw_pid - CUBASE_VST_PARAM_BASE
                    param_name = f"InsertSlot{plugin_slot_idx}:{vst_param_id}" if vst_param_id is not None else path_str
                elif m := _SYNTH_SLOT_RE.match(path_str):
                    param_type = "vst_param"
                    plugin_guid = m.group(1).upper()
                    plugin_is_inst = True
                    plugin_slot_idx = None
                    if raw_pid is not None and raw_pid >= CUBASE_VST_PARAM_BASE:
                        vst_param_id = raw_pid - CUBASE_VST_PARAM_BASE
                    param_name = f"Synth:{vst_param_id}" if vst_param_id is not None else path_str
                elif m := _SENDS_SLOT_RE.match(path_str):
                    plugin_slot_idx = int(m.group(1)) if m.group(1) else 1
                    if raw_pid == 0x1001:
                        param_type = "send_level"
                    elif raw_pid == 0x1000:
                        param_type = "send_mute"
                    param_name = path_str
                elif path_str.startswith("DirectRouting\\"):
                    param_type = "direct_routing"
                    param_name = path_str
                elif path_str == "InputFilter":
                    param_type = "input_filter"
                    param_name = f"InputFilter:{raw_pid}" if raw_pid is not None else path_str
                elif path_str.startswith("Modulators\\"):
                    param_type = "modulator"
                    param_name = path_str
                elif path_str.lower() == "all controller":
                    param_type = "midi_cc_auto"
                    param_name = f"CC:{raw_pid}" if raw_pid is not None else path_str

        # String-marker fallback for synthetic/minimal fixtures without MAutomationTrack structure
        if param_type == "unknown":
            seg = data[auto_ev.start : auto_ev.end]
            if b"Volume\x00" in seg or b"MasterVolume" in seg:
                param_type = "volume"
            elif b"Standard Panner" in seg or b"Panner\x00" in seg or b"Pan\x00" in seg:
                param_type = "pan"
            elif b"Mute\x00" in seg:
                param_type = "mute"

        lanes.append(
            AutomationLane(
                param_type=param_type,
                points=pts,
                plugin_guid=plugin_guid,
                plugin_is_instrument=plugin_is_inst,
                plugin_slot_index=plugin_slot_idx,
                vst_param_id=vst_param_id,
                param_name=param_name,
            )
        )
    return lanes


def _extract_mixer_and_plugins_from_blob(
    seg: bytes,
    track_is_instrument: bool = False,
    bus_uid_to_name: dict[int, str] | None = None,
    sidechain_uid_to_dest: dict[int, str] | None = None,
) -> dict[str, Any]:
    """Extract Volume dB, Pan/DualPan, PreGain, Phase, Solo, Mute, Bus UID, OutputBusValue, VST3 chain, and Sends."""
    info: dict[str, Any] = {
        "name": "",
        "volume_db": 0.0,
        "pan": 0.0,
        "pan_mode": 0,
        "dual_pan_l": -1.0,
        "dual_pan_r": 1.0,
        "phase_invert": False,
        "input_gain_db": 0.0,
        "mute": False,
        "solo": False,
        "bus_uid": None,
        "output_bus_uid": None,
        "plugins": [],
        "plugin_chain": [],
        "sends": [],
    }

    for key in (
        b"Name\x00",
        b"Volume\x00",
        b"InputGain\x00",
        b"InputPhase\x00",
        b"Solo\x00",
        b"Mute\x00",
        b"SoloFlag\x00",
        b"Bus UID\x00",
        b"OutputBusValue\x00",
    ):
        pat = struct.pack(">I", len(key)) + key
        # Channel mute ('SoloFlag') & Solo appear in the channel footer after SummingMode if present
        search_start = 0
        if key in (b"Solo\x00", b"SoloFlag\x00", b"OutputBusValue\x00"):
            sm = seg.find(b"SummingMode\x00")
            if sm >= 0:
                search_start = sm
        idx = seg.find(pat, search_start)
        if idx < 0 and search_start > 0:
            idx = seg.find(pat, 0)
        if idx < 0:
            continue
        try:
            (k, v), _ = parse_named_record(seg, idx, max_depth=4)
        except ValueError:
            continue
        if k == "Name" and isinstance(v, dict) and isinstance(v.get("String"), str):
            info["name"] = v["String"]
        elif k == "Volume" and isinstance(v, dict):
            dec_db = _decode_cubase_volume_dict(v)
            if dec_db is not None:
                info["volume_db"] = dec_db
        elif k == "InputGain" and isinstance(v, dict):
            raw_ig = v.get("Value")
            if isinstance(raw_ig, (int, float)) and math.isfinite(raw_ig) and 0.0 <= raw_ig <= 32767.0:
                if abs(float(raw_ig) - 16383.5) > 0.5:
                    info["input_gain_db"] = ((float(raw_ig) - 16383.5) / 16383.5) * 48.0
        elif k == "InputPhase":
            if isinstance(v, int) and v != 0:
                info["phase_invert"] = True
        elif k == "Solo":
            info["solo"] = bool(v)
        elif k == "Mute":
            info["mute"] = info["mute"] or bool(v)
        elif k == "SoloFlag":
            # Cubase stores channel Mute bit in SoloFlag (bit 0 = muted)
            if isinstance(v, int) and (v & 0x01):
                info["mute"] = True
        elif k == "Bus UID" and isinstance(v, int):
            info["bus_uid"] = v
        elif k == "OutputBusValue":
            out_uid = v.get("Value") if isinstance(v, dict) else v
            if isinstance(out_uid, int) and out_uid > 0:
                info["output_bus_uid"] = out_uid

    # Channel Output Panner decode: locate Standard Panner or Stereo Combined Panner after SummingMode (<700B)
    # audioComponent is 20 bytes: <f pos_l (0..1), <f pos_r (0..1), <I mode, <I ch, <f ...
    pan_anchor = b"audioComponent\x00\x00\x02\x00\x07"
    sm_pos = 0
    while True:
        sm_idx = seg.find(b"SummingMode\x00", sm_pos)
        if sm_idx < 0:
            break
        sm_pos = sm_idx + 12
        sp_idx = seg.find(b"Standard Panner\x00", sm_idx, sm_idx + 700)
        cp_idx = seg.find(b"Stereo Combined Panner\x00", sm_idx, sm_idx + 700)
        is_combined = cp_idx >= 0 and (sp_idx < 0 or cp_idx < sp_idx)
        pan_lbl_idx = cp_idx if is_combined else sp_idx
        if pan_lbl_idx < 0:
            continue
        pidx = seg.find(pan_anchor, pan_lbl_idx, pan_lbl_idx + 1024)
        if pidx < 0:
            continue
        blen_pos = pidx + len(pan_anchor)
        if blen_pos + 4 <= len(seg):
            blen = _u32(seg, blen_pos)
            if 8 <= blen <= 64 and blen_pos + 4 + 8 <= len(seg):
                p0, p1 = struct.unpack_from("<ff", seg, blen_pos + 4)
                if 0.0 <= p0 <= 1.0 and 0.0 <= p1 <= 1.0:
                    if is_combined:
                        info["pan_mode"] = 6
                        info["dual_pan_l"] = max(-1.0, min(1.0, (p0 - 0.5) * 2.0))
                        info["dual_pan_r"] = max(-1.0, min(1.0, (p1 - 0.5) * 2.0))
                        info["pan"] = max(-1.0, min(1.0, ((p0 + p1) * 0.5 - 0.5) * 2.0))
                    else:
                        info["pan"] = max(-1.0, min(1.0, (p0 - 0.5) * 2.0))
                    break

    chain = _extract_plugins_from_blob(seg, track_is_instrument=track_is_instrument)
    info["plugin_chain"] = chain
    info["plugins"] = [p.name for p in chain]
    info["sends"] = _extract_sends_from_blob(
        seg,
        bus_uid_to_name=bus_uid_to_name,
        sidechain_uid_to_dest=sidechain_uid_to_dest,
    )
    return info


def _extract_mixer_and_plugins(
    data: bytes,
    track_node: ArchNode,
    track_is_instrument: bool = False,
    bus_uid_to_name: dict[int, str] | None = None,
    sidechain_uid_to_dest: dict[int, str] | None = None,
) -> dict[str, Any]:
    """Extract Volume dB, Pan, PreGain, Phase, Solo, Mute, Name, OutputBusValue, VST3 plugin chain, and Sends."""
    seg = data[track_node.start : track_node.end]
    return _extract_mixer_and_plugins_from_blob(
        seg,
        track_is_instrument=track_is_instrument,
        bus_uid_to_name=bus_uid_to_name,
        sidechain_uid_to_dest=sidechain_uid_to_dest,
    )


def _extract_instrument_channels(
    seg: bytes,
    bus_uid_to_name: dict[int, str] | None = None,
    sidechain_uid_to_dest: dict[int, str] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], int]:
    """Split a Cubase MInstrumentTrack / Synth Rack slot into host channel + active multi-out sub-channels.

    Returns (host_mixer_info, sub_output_infos, host_num_channels).
    When no Output Index > 0 sub-channels exist, returns (host_mixer_info, [], 2).
    """
    oc_pat = struct.pack(">I", 16) + b"Output Channels\x00"
    oi_pat = struct.pack(">I", 13) + b"Output Index\x00"
    oc_idx = seg.find(oc_pat)
    if oc_idx < 0:
        return (
            _extract_mixer_and_plugins_from_blob(
                seg,
                track_is_instrument=True,
                bus_uid_to_name=bus_uid_to_name,
                sidechain_uid_to_dest=sidechain_uid_to_dest,
            ),
            [],
            2,
        )

    entries: list[tuple[int, int]] = []
    pos = oc_idx
    while True:
        oi = seg.find(oi_pat, pos)
        if oi < 0:
            break
        pos = oi + len(oi_pat)
        try:
            (_, out_idx), _ = parse_named_record(seg, oi, max_depth=2)
        except ValueError:
            continue
        if isinstance(out_idx, int) and 0 <= out_idx < 64:
            entries.append((oi, out_idx))

    sub_entries = [(i, oi, out_idx) for i, (oi, out_idx) in enumerate(entries) if out_idx > 0]
    if not sub_entries:
        return (
            _extract_mixer_and_plugins_from_blob(
                seg,
                track_is_instrument=True,
                bus_uid_to_name=bus_uid_to_name,
                sidechain_uid_to_dest=sidechain_uid_to_dest,
            ),
            [],
            2,
        )

    # Host track covers everything before the first sub-output (includes Synth Slot + Output Index 0 main channel)
    first_sub_off = sub_entries[0][1]
    host_info = _extract_mixer_and_plugins_from_blob(
        seg[:first_sub_off],
        track_is_instrument=True,
        bus_uid_to_name=bus_uid_to_name,
        sidechain_uid_to_dest=sidechain_uid_to_dest,
    )

    sub_outputs: list[dict[str, Any]] = []
    seen_out_indices: set[int] = set()
    max_out_idx = 0
    for list_i, start_off, out_idx in sub_entries:
        if out_idx in seen_out_indices:
            continue
        seen_out_indices.add(out_idx)
        end_off = entries[list_i + 1][0] if list_i + 1 < len(entries) else len(seg)
        sub_chunk = seg[start_off:end_off]
        sub_info = _extract_mixer_and_plugins_from_blob(
            sub_chunk,
            track_is_instrument=False,
            bus_uid_to_name=bus_uid_to_name,
            sidechain_uid_to_dest=sidechain_uid_to_dest,
        )
        sub_info["output_index"] = out_idx
        sub_outputs.append(sub_info)
        if out_idx > max_out_idx:
            max_out_idx = out_idx

    # Stereo channel pair [out_idx*2, out_idx*2+1] per output bus, capped at REAPER's 64-channel track limit
    host_num_channels = min(64, max(2, (max_out_idx + 1) * 2))
    if host_num_channels % 2 == 1:
        host_num_channels = min(64, host_num_channels + 1)
    for plug in host_info["plugin_chain"]:
        if plug.is_instrument:
            plug.num_outputs = host_num_channels
    return host_info, sub_outputs, host_num_channels


def _extract_midi_track_routing(seg: bytes) -> tuple[str, int | None]:
    """Decode modern Cubase MMidiTrack header -> (target_device_id, midi_channel_0_15_or_None).

    Header layout (big-endian):
      u16 conn_type(3), lpstr dev_name (e.g. '<FUID>-0'), 3..4B zero pad, lpstr port_name,
      u16 in_type, lpstr in_dev, u16 in_port_type, lpstr in_port, u32 midi_channel (0..15 or 0xFFFFFFFF=Any).
    """
    if len(seg) < 16:
        return "", None
    try:
        conn_type = struct.unpack_from(">H", seg, 0)[0]
        if conn_type not in (1, 2, 3, 4):
            return "", None
        dev_name, pos = _read_cstr_u32(seg, 2)
        if not dev_name:
            return "", None
        # Skip 3..4 zero padding bytes between dev_name and port_name lpstr
        gap_len = 0
        while pos + gap_len < len(seg) and seg[pos + gap_len] == 0 and gap_len < 12:
            gap_len += 1
        p_port = pos + max(0, gap_len - 3)
        if p_port + 4 > len(seg):
            return dev_name.strip(), None
        _, pos = _read_cstr_u32(seg, p_port)
        if pos + 2 > len(seg):
            return dev_name.strip(), None
        pos += 2  # in_type
        _, pos = _read_cstr_u32(seg, pos)  # in_dev
        if pos + 2 > len(seg):
            return dev_name.strip(), None
        pos += 2  # in_port_type
        _, pos = _read_cstr_u32(seg, pos)  # in_port
        if pos + 4 > len(seg):
            return dev_name.strip(), None
        raw_ch = struct.unpack_from(">I", seg, pos)[0]
        midi_ch = raw_ch if 0 <= raw_ch <= 15 else None
        return dev_name.strip(), midi_ch
    except ValueError:
        return "", None


def _extract_synth_rack_tracks(
    dev_blob: bytes,
    bus_uid_to_name: dict[int, str] | None = None,
    sidechain_uid_to_dest: dict[int, str] | None = None,
) -> tuple[list[Track], list[tuple[Track, Track, int]]]:
    """Extract VST Instrument Rack slots (and any multi-out sub-channels) from the Devices section."""
    sr_pat = struct.pack(">I", 11) + b"Synth Rack\x00"
    sr_idx = dev_blob.find(sr_pat)
    if sr_idx < 0:
        return [], []
    sr_end_markers = [
        p
        for kw in (b"Control Room", b"Monitor 1", b"Audition")
        if (p := dev_blob.find(kw, sr_idx + len(sr_pat))) > sr_idx
    ]
    sr_seg = dev_blob[sr_idx : (min(sr_end_markers) if sr_end_markers else len(dev_blob))]

    # Split Synth Rack by top-level instrument slots: each slot's real synth Plugin UID
    # is the LAST non-stock Plugin UID preceding its 'Output Channels' block.
    oc_pat = struct.pack(">I", 16) + b"Output Channels\x00"
    uid_pat = struct.pack(">I", 11) + b"Plugin UID\x00"
    rt_pat = struct.pack(">I", 10) + b"RuntimeID\x00"
    slot_starts: list[int] = []
    pos = 0
    while True:
        oc_i = sr_seg.find(oc_pat, pos)
        if oc_i < 0:
            break
        search_lo = max(pos, slot_starts[-1] + len(uid_pat) if slot_starts else 0)
        last_real_uid: int | None = None
        up = search_lo
        while True:
            ui = sr_seg.find(uid_pat, up, oc_i)
            if ui < 0:
                break
            up = ui + len(uid_pat)
            try:
                (_, uo), _ = parse_named_record(sr_seg, ui, max_depth=3)
                g = str(uo.get("GUID", "")).strip().upper() if isinstance(uo, dict) else ""
                if len(g) == 32 and g not in STOCK_CHANNEL_STRIP_GUIDS:
                    last_real_uid = ui
            except ValueError:
                pass
        if last_real_uid is not None:
            pre_lo = max(search_lo, last_real_uid - 256)
            rt_i = sr_seg.rfind(rt_pat, pre_lo, last_real_uid)
            start_anchor = rt_i if rt_i >= 0 else max(search_lo, last_real_uid - 160)
            slot_starts.append(start_anchor)
        pos = oc_i + len(oc_pat)

    if not slot_starts:
        return [], []

    tracks: list[Track] = []
    multiout_links: list[tuple[Track, Track, int]] = []
    for idx, st in enumerate(slot_starts):
        en = slot_starts[idx + 1] if idx + 1 < len(slot_starts) else len(sr_seg)
        chunk = sr_seg[st:en]
        host_info, sub_outputs, host_nchan = _extract_instrument_channels(
            chunk,
            bus_uid_to_name=bus_uid_to_name,
            sidechain_uid_to_dest=sidechain_uid_to_dest,
        )
        if not host_info["plugin_chain"]:
            continue
        inst_plug = next((p for p in host_info["plugin_chain"] if p.is_instrument), host_info["plugin_chain"][0])
        inst_plug.is_instrument = True
        inst_plug.num_outputs = host_nchan
        host_name = str(host_info.get("name") or inst_plug.name or f"Rack {idx + 1}").strip()
        host_tr = Track(
            name=host_name,
            kind="instrument",
            volume_db=float(host_info.get("volume_db", 0.0)),
            pan=float(host_info.get("pan", 0.0)),
            pan_mode=int(host_info.get("pan_mode", 0)),
            dual_pan_l=float(host_info.get("dual_pan_l", -1.0)),
            dual_pan_r=float(host_info.get("dual_pan_r", 1.0)),
            phase_invert=bool(host_info.get("phase_invert", False)),
            input_gain_db=float(host_info.get("input_gain_db", 0.0)),
            mute=bool(host_info.get("mute", False)),
            solo=bool(host_info.get("solo", False)),
            num_channels=host_nchan,
            bus_uid=host_info.get("bus_uid"),
            output_bus_uid=host_info.get("output_bus_uid"),
            plugins=list(host_info.get("plugins", [])),
            plugin_chain=list(host_info.get("plugin_chain", [])),
            sends=list(host_info.get("sends", [])),
        )
        tracks.append(host_tr)
        for sub in sub_outputs:
            out_i = int(sub["output_index"])
            sub_name = str(sub.get("name") or f"{host_name} Out {out_i + 1}").strip()
            sub_tr = Track(
                name=sub_name,
                kind="instrument_out",
                volume_db=float(sub.get("volume_db", 0.0)),
                pan=float(sub.get("pan", 0.0)),
                pan_mode=int(sub.get("pan_mode", 0)),
                dual_pan_l=float(sub.get("dual_pan_l", -1.0)),
                dual_pan_r=float(sub.get("dual_pan_r", 1.0)),
                phase_invert=bool(sub.get("phase_invert", False)),
                input_gain_db=float(sub.get("input_gain_db", 0.0)),
                mute=bool(sub.get("mute", False)),
                solo=bool(sub.get("solo", False)),
                bus_uid=sub.get("bus_uid"),
                output_bus_uid=sub.get("output_bus_uid"),
                output_index=out_i,
                plugins=list(sub.get("plugins", [])),
                plugin_chain=list(sub.get("plugin_chain", [])),
                sends=list(sub.get("sends", [])),
            )
            tracks.append(sub_tr)
            multiout_links.append((host_tr, sub_tr, out_i))
    return tracks, multiout_links


def _collect_bus_uid_map(data: bytes, nodes: list[ArchNode]) -> dict[int, str]:
    """Collect non-system FX/Group channel Bus UID -> channel name mappings."""
    uid_pat = struct.pack(">I", 8) + b"Bus UID\x00"
    name_pat = struct.pack(">I", 5) + b"Name\x00"
    bus_map: dict[int, str] = {}
    for nd in nodes:
        if nd.cls != "MDeviceTrackEvent":
            continue
        p = nd.parent
        p_name = _read_first_cstr(data, p) if (p is not None and p.cls == "MTrackList") else ""
        if p_name in SYSTEM_FOLDER_NAMES:
            continue
        seg = data[nd.start : nd.end]
        bi = seg.find(uid_pat)
        if bi < 0:
            continue
        try:
            (_, buid), _ = parse_named_record(seg, bi, max_depth=2)
        except ValueError:
            continue
        if not isinstance(buid, int):
            continue
        cname = ""
        pos = 0
        while True:
            ni = seg.find(name_pat, pos)
            if ni < 0:
                break
            pos = ni + len(name_pat)
            try:
                (_, nv), _ = parse_named_record(seg, ni, max_depth=3)
                if isinstance(nv, dict) and isinstance(nv.get("String"), str) and nv["String"].strip():
                    cname = nv["String"].strip()
                    break
                if isinstance(nv, str) and nv.strip():
                    cname = nv.strip()
                    break
            except ValueError:
                pass
        if cname:
            bus_map[buid] = cname
    return bus_map


def _collect_sidechain_bus_map(data: bytes, nodes: list[ArchNode]) -> dict[int, str]:
    """Collect plugin Sidechain Bus Id 0 -> owning track/bus name mappings."""
    sc_pat = struct.pack(">I", 19) + b"Sidechain Bus Id 0\x00"
    name_pat = struct.pack(">I", 5) + b"Name\x00"
    sc_map: dict[int, str] = {}
    for nd in nodes:
        if nd.cls not in ("MAudioTrack", "MInstrumentTrack", "MDeviceTrackEvent"):
            continue
        seg = data[nd.start : nd.end]
        if sc_pat not in seg:
            continue
        cname = ""
        ni = seg.find(name_pat)
        if ni >= 0:
            try:
                (_, nv), _ = parse_named_record(seg, ni, max_depth=3)
                cname = nv.get("String", "").strip() if isinstance(nv, dict) else str(nv).strip()
            except ValueError:
                pass
        if not cname and nd.parent is not None:
            ln = nd.parent.find_first("MListNode")
            if ln is not None:
                cname = _read_first_cstr(data, ln).strip()
        if not cname:
            continue
        pos = 0
        while True:
            si = seg.find(sc_pat, pos)
            if si < 0:
                break
            pos = si + len(sc_pat)
            try:
                (_, sc_id), _ = parse_named_record(seg, si, max_depth=2)
                if isinstance(sc_id, int) and sc_id > 0:
                    sc_map[sc_id] = cname
            except ValueError:
                pass
    return sc_map


def _extract_project_sample_rate(data: bytes) -> int | None:
    """Extract authoritative project sample rate from Cubase AudioSampleRate -> Float (f64_be)."""
    valid_rates = {22050, 32000, 44100, 48000, 88200, 96000, 176400, 192000, 384000}
    anchor = b"AudioSampleRate\x00"
    pos = 0
    while True:
        idx = data.find(anchor, pos)
        if idx < 0:
            return None
        pos = idx + len(anchor)
        fl_i = data.find(b"Float\x00\x00\x04", idx, min(len(data), idx + 160))
        if fl_i >= 0 and fl_i + 16 <= len(data):
            val = struct.unpack_from(">d", data, fl_i + 8)[0]
            if math.isfinite(val):
                iv = int(round(val))
                if iv in valid_rates:
                    return iv


def _extract_master_bus(
    data: bytes,
    top_tlist: ArchNode,
    sec_to_tick: Callable[[float], float] | None = None,
    auto_track_by_ref: dict[int, ArchNode] | None = None,
    is_64bit: bool = False,
) -> tuple[list[PluginInstance], list[AutomationLane], float, bool]:
    """Scan system Output Channels folder for master bus VST3 inserts, automations, volume dB, and mute."""
    master_plugs: list[PluginInstance] = []
    master_autos: list[AutomationLane] = []
    master_vol_db = 0.0
    master_mute = False
    found_mixer = False
    for child in top_tlist.children:
        if child.cls != "MFolderTrack":
            continue
        sub_list = child.find_first("MTrackList")
        folder_name = _read_first_cstr(data, sub_list) if sub_list else ""
        if folder_name not in SYSTEM_FOLDER_NAMES or sub_list is None:
            continue
        for dev in sub_list.children:
            seg = data[dev.start : dev.end]
            if b"Stereo Out" in seg or b"OutputChannel" in seg:
                if not found_mixer:
                    m_info = _extract_mixer_and_plugins_from_blob(seg, track_is_instrument=False)
                    master_vol_db = float(m_info.get("volume_db", 0.0))
                    master_mute = bool(m_info.get("mute", False))
                    found_mixer = True
                plugs = _extract_plugins_from_blob(seg, track_is_instrument=False)
                if plugs and not master_plugs:
                    master_plugs = plugs
                autos = _extract_automations(
                    data,
                    dev,
                    sec_to_tick=sec_to_tick,
                    auto_track_by_ref=auto_track_by_ref,
                    is_64bit=is_64bit,
                )
                if autos:
                    master_autos.extend(autos)
    return master_plugs, master_autos, master_vol_db, master_mute


# Cubase 14/16 Pattern Sequencer StepResolution enum -> step duration in 480-PPQ ticks
_PATTERN_STEP_RES_TICKS: dict[int, float] = {
    0: 960.0,   # 1/2
    1: 480.0,   # 1/4
    2: 240.0,   # 1/8
    3: 120.0,   # 1/16
    4: 60.0,    # 1/32
    5: 30.0,    # 1/64
    6: 320.0,   # 1/4T
    7: 160.0,   # 1/8T
    8: 80.0,    # 1/16T
    9: 40.0,    # 1/32T
}


def _parse_fa_record_dict(seg: bytes, max_depth: int = 10) -> dict[str, Any]:
    """Parse a Cubase FAttributes / MPatternEvent body prefixed by u32_be record count."""
    if len(seg) < 4:
        return {}
    cnt = _u32(seg, 0)
    if cnt == 0 or cnt > 4096:
        return {}
    pos = 4
    out: dict[str, Any] = {}
    for _ in range(cnt):
        if pos >= len(seg):
            break
        try:
            (k, v), pos = parse_named_record(seg, pos, max_depth=max_depth)
            out[k] = v
        except ValueError:
            break
    return out


def _decode_pattern_parts(
    data: bytes,
    track_node: ArchNode,
    list_node: ArchNode,
    track_name: str,
    warnings: list[str],
    skipped_out: list[str] | None = None,
    is_linear: bool = False,
    sec_to_tick: Callable[[float], float] | None = None,
) -> list[MidiPart]:
    """Decode Cubase 14/16 MPatternEvent + FAttributes Pattern Sequencer banks into MidiParts."""
    pat_events = list_node.find_children("MPatternEvent")
    if not pat_events:
        return []

    # Locate the track's Pattern Bank FAttributes node (contains 'Patterns' and 'LaneMetaDataList')
    pat_bank: dict[str, Any] = {}
    for fa in track_node.walk():
        if fa.cls != "FAttributes":
            continue
        seg = data[fa.start : fa.end]
        if b"Patterns\x00" not in seg:
            continue
        parsed_fa = _parse_fa_record_dict(seg, max_depth=10)
        if isinstance(parsed_fa.get("Patterns"), dict):
            pat_bank = parsed_fa
            break

    patterns_map = pat_bank.get("Patterns") if isinstance(pat_bank.get("Patterns"), dict) else None
    lane_meta_map = pat_bank.get("LaneMetaDataList") if isinstance(pat_bank.get("LaneMetaDataList"), dict) else {}
    if not patterns_map:
        msg = f"Pattern Sequencer events on track '{track_name}' ({len(pat_events)} event(s)) have no decodable Patterns bank"
        warnings.append(msg)
        if skipped_out is not None and msg not in skipped_out:
            skipped_out.append(msg)
        return []

    any_lane_solo = any(
        isinstance(m, dict) and bool(m.get("Solo", 0))
        for m in lane_meta_map.values()
    )

    parts: list[MidiPart] = []
    has_stochastic = False
    undecoded_count = 0

    for pe_idx, pe in enumerate(pat_events):
        rec = _parse_fa_record_dict(data[pe.start : pe.end], max_depth=4)
        raw_start = rec.get("Start")
        raw_len = rec.get("Length")
        pat_nr = rec.get("patternNr", 0)
        if not (isinstance(raw_start, (int, float)) and isinstance(raw_len, (int, float)) and raw_len > 0):
            undecoded_count += 1
            continue

        if is_linear and sec_to_tick is not None:
            part_start = max(0.0, sec_to_tick(float(raw_start)))
            part_end = max(part_start, sec_to_tick(float(raw_start) + float(raw_len)))
            part_len = part_end - part_start
        else:
            part_start = max(0.0, float(raw_start))
            part_len = max(0.0, float(raw_len))
            part_end = part_start + part_len

        pat_def = patterns_map.get(str(pat_nr))
        if not isinstance(pat_def, dict):
            undecoded_count += 1
            continue

        pat_steps = int(pat_def.get("NrOfSteps") or 16)
        step_res = int(pat_def.get("StepResolution", 3))
        step_ticks = _PATTERN_STEP_RES_TICKS.get(step_res, 120.0)
        pat_swing = float(pat_def.get("Swing", 0.0) or 0.0)
        lanes = pat_def.get("Lanes") if isinstance(pat_def.get("Lanes"), dict) else {}
        if isinstance(pat_def.get("AutoLanes"), dict) and pat_def["AutoLanes"]:
            has_stochastic = True

        notes: list[MidiNote] = []
        ev_seq = 0

        for lane_key, lane_def in sorted(lanes.items(), key=lambda kv: int(kv[0]) if str(kv[0]).isdigit() else 9999):
            if not isinstance(lane_def, dict):
                continue
            steps = lane_def.get("Steps")
            if not isinstance(steps, dict) or not steps:
                continue
            meta = lane_meta_map.get(str(lane_key))
            if not isinstance(meta, dict):
                continue
            pitch = meta.get("Pitch")
            if not isinstance(pitch, int) or not (0 <= pitch <= 127):
                continue
            lane_muted = bool(meta.get("Mute", 0)) or (any_lane_solo and not bool(meta.get("Solo", 0)))
            lane_steps = max(1, int(lane_def.get("NrOfSteps") or pat_steps))
            lane_offset = float(lane_def.get("Offset", 0.0) or 0.0)
            lane_swing = float(lane_def["Swing"]) if "Swing" in lane_def and lane_def["Swing"] is not None else pat_swing
            lane_cycle_ticks = lane_steps * step_ticks

            # Collect active steps once per lane, ordered chronologically
            active_steps: list[tuple[int, dict[str, Any]]] = []
            for sk, sd in steps.items():
                if not isinstance(sd, dict) or not str(sk).isdigit():
                    continue
                if sd.get("State", 0) != 1:
                    continue
                s_idx = int(sk)
                if 0 <= s_idx < lane_steps:
                    if "VelVar" in sd or "Probability" in sd:
                        has_stochastic = True
                    active_steps.append((s_idx, sd))
            active_steps.sort(key=lambda x: x[0])
            if not active_steps:
                continue

            cycle = 0
            while cycle * lane_cycle_ticks < part_len - 1e-6:
                base_cycle_tick = cycle * lane_cycle_ticks
                for s_idx, sd in active_steps:
                    rel_t = base_cycle_tick + (s_idx + lane_offset) * step_ticks
                    if s_idx % 2 == 1 and abs(lane_swing) > 1e-6:
                        rel_t += lane_swing * step_ticks * 0.5
                    if rel_t < -1e-6:
                        rel_t = 0.0
                    if rel_t >= part_len - 1e-6:
                        continue
                    note_start = part_start + rel_t
                    raw_gate = sd.get("Length")
                    gate_mult = float(raw_gate) if isinstance(raw_gate, (int, float)) and raw_gate > 0 else 1.0
                    note_dur = min(step_ticks * gate_mult, max(1.0, part_end - note_start))
                    raw_vel = sd.get("Velocity")
                    if isinstance(raw_vel, (int, float)) and math.isfinite(raw_vel):
                        vel = max(1, min(127, round(float(raw_vel) * 127.0))) if raw_vel <= 1.0 else max(1, min(127, round(float(raw_vel))))
                    else:
                        vel = 100
                    notes.append(
                        MidiNote(
                            start_tick=note_start,
                            duration_ticks=note_dur,
                            channel=0,
                            pitch=pitch,
                            velocity=vel,
                            release_velocity=64,
                            muted=lane_muted,
                            event_order=ev_seq,
                        )
                    )
                    ev_seq += 1
                cycle += 1

        notes.sort(key=lambda n: (n.start_tick, n.pitch, n.event_order))
        part_muted = bool(rec.get("Mute") or rec.get("Muted"))
        parts.append(
            MidiPart(
                name=f"Pattern {int(pat_nr) + 1}" if isinstance(pat_nr, int) else f"Pattern {pe_idx + 1}",
                start_tick=part_start,
                length_ticks=part_len,
                offset_ticks=0.0,
                notes=notes,
                muted=part_muted,
            )
        )

    if undecoded_count > 0:
        msg = f"Track '{track_name}': {undecoded_count}/{len(pat_events)} Pattern Sequencer event(s) could not be decoded"
        warnings.append(msg)
        if skipped_out is not None and msg not in skipped_out:
            skipped_out.append(msg)
    if has_stochastic and skipped_out is not None:
        note = "Pattern Sequencer stochastic parameters (VelVar/Probability/AutoLanes) materialized at nominal step velocity"
        if note not in skipped_out:
            skipped_out.append(note)

    return parts


def _parse_track_list(
    data: bytes,
    tlist_node: ArchNode,
    project_dir: Path,
    clip_registry: dict[str, AudioClipRef],
    tracks_out: list[Track],
    warnings: list[str],
    is_64bit: bool = False,
    clip_by_ref: dict[int, AudioClipRef] | None = None,
    sec_to_tick: Callable[[float], float] | None = None,
    bus_uid_to_name: dict[int, str] | None = None,
    sidechain_uid_to_dest: dict[int, str] | None = None,
    audio_index: dict[str, Path] | None = None,
    auto_track_by_ref: dict[int, ArchNode] | None = None,
    pending_multiout_links: list[tuple[Track, Track, int]] | None = None,
    rack_automations_out: list[AutomationLane] | None = None,
    skipped_out: list[str] | None = None,
) -> None:
    bus_uid_pat = struct.pack(">I", 8) + b"Bus UID\x00"
    for child in tlist_node.children:
        if child.cls == "MFolderTrack":
            sub_list = child.find_first("MTrackList")
            folder_name = _read_first_cstr(data, sub_list) if sub_list else "Folder"
            if folder_name in SYSTEM_FOLDER_NAMES:
                continue
            if folder_name in VST_RACK_FOLDER_NAMES:
                # Rack instrument plugins live in Devices -> Synth Rack (or linked MInstrumentTrackEvent);
                # collect any Rack parameter automation lanes keyed by sub-folder slot name.
                if rack_automations_out is not None and sub_list is not None:
                    for rack_sub in sub_list.children:
                        r_sub_list = rack_sub.find_first("MTrackList") if rack_sub.cls == "MFolderTrack" else None
                        slot_label = _read_first_cstr(data, r_sub_list) if r_sub_list is not None else ""
                        dev_nodes = (
                            [c for c in r_sub_list.children if c.cls == "MDeviceTrackEvent"]
                            if r_sub_list is not None
                            else ([rack_sub] if rack_sub.cls == "MDeviceTrackEvent" else [])
                        )
                        for dnode in dev_nodes:
                            for lane in _extract_automations(
                                data,
                                dnode,
                                sec_to_tick=sec_to_tick,
                                auto_track_by_ref=auto_track_by_ref,
                                is_64bit=is_64bit,
                            ):
                                if slot_label and not lane.param_name.startswith(slot_label + ":"):
                                    lane.param_name = f"{slot_label}:{lane.param_name or lane.param_type}"
                                rack_automations_out.append(lane)
                continue
            nested: list[Track] = []
            if sub_list is not None:
                _parse_track_list(
                    data,
                    sub_list,
                    project_dir,
                    clip_registry,
                    nested,
                    warnings,
                    is_64bit=is_64bit,
                    clip_by_ref=clip_by_ref,
                    sec_to_tick=sec_to_tick,
                    bus_uid_to_name=bus_uid_to_name,
                    sidechain_uid_to_dest=sidechain_uid_to_dest,
                    audio_index=audio_index,
                    auto_track_by_ref=auto_track_by_ref,
                    pending_multiout_links=pending_multiout_links,
                    rack_automations_out=rack_automations_out,
                    skipped_out=skipped_out,
                )
            if not nested:
                continue
            tracks_out.append(Track(name=folder_name or "Folder", kind="folder", folder_depth=1))
            nested[-1].folder_depth -= 1
            tracks_out.extend(nested)

        elif child.cls in ("MInstrumentTrackEvent", "MMidiTrackEvent", "MDrumTrackEvent"):
            list_node = child.find_first("MListNode")
            tr_name = _read_first_cstr(data, list_node) if list_node else ""
            is_inst = child.cls in ("MInstrumentTrackEvent", "MDrumTrackEvent")
            mixer_node = (
                child.find_first("MInstrumentTrack")
                or child.find_first("MDrumTrack")
                or child.find_first("MMidiTrack")
            )
            sub_outputs: list[dict[str, Any]] = []
            host_nchan = 2
            if mixer_node is not None and is_inst:
                mixer, sub_outputs, host_nchan = _extract_instrument_channels(
                    data[mixer_node.start : mixer_node.end],
                    bus_uid_to_name=bus_uid_to_name,
                    sidechain_uid_to_dest=sidechain_uid_to_dest,
                )
            elif mixer_node is not None:
                mixer = _extract_mixer_and_plugins(
                    data,
                    mixer_node,
                    track_is_instrument=False,
                    bus_uid_to_name=bus_uid_to_name,
                    sidechain_uid_to_dest=sidechain_uid_to_dest,
                )
            else:
                mixer = {}
            midi_target_id, midi_ch = ("", None)
            if not is_inst and mixer_node is not None and mixer_node.cls == "MMidiTrack":
                midi_target_id, midi_ch = _extract_midi_track_routing(data[mixer_node.start : mixer_node.end])
            name = tr_name or mixer.get("name") or ("Instrument" if is_inst else "MIDI")

            midi_parts: list[MidiPart] = []
            if list_node is not None:
                is_linear = _is_linear_list_node(data, list_node)
                for pe in list_node.find_children("MMidiPartEvent"):
                    part = _decode_midi_part(
                        data,
                        pe,
                        warnings,
                        is_64bit=is_64bit,
                        is_linear=is_linear,
                        sec_to_tick=sec_to_tick,
                    )
                    if part is not None:
                        midi_parts.append(part)
                pattern_parts = _decode_pattern_parts(
                    data,
                    child,
                    list_node,
                    name,
                    warnings,
                    skipped_out=skipped_out,
                    is_linear=is_linear,
                    sec_to_tick=sec_to_tick,
                )
                if pattern_parts:
                    midi_parts.extend(pattern_parts)
                    midi_parts.sort(key=lambda mp: mp.start_tick)

            host_tr = Track(
                name=name,
                kind="instrument" if is_inst else "midi",
                volume_db=float(mixer.get("volume_db", 0.0)),
                pan=float(mixer.get("pan", 0.0)),
                pan_mode=int(mixer.get("pan_mode", 0)),
                dual_pan_l=float(mixer.get("dual_pan_l", -1.0)),
                dual_pan_r=float(mixer.get("dual_pan_r", 1.0)),
                phase_invert=bool(mixer.get("phase_invert", False)),
                input_gain_db=float(mixer.get("input_gain_db", 0.0)),
                mute=bool(mixer.get("mute", False)),
                solo=bool(mixer.get("solo", False)),
                num_channels=host_nchan,
                bus_uid=mixer.get("bus_uid"),
                output_bus_uid=mixer.get("output_bus_uid"),
                midi_target_id=midi_target_id,
                midi_channel=midi_ch,
                midi_parts=midi_parts,
                plugins=list(mixer.get("plugins", [])),
                plugin_chain=list(mixer.get("plugin_chain", [])),
                sends=list(mixer.get("sends", [])),
                automations=_extract_automations(
                    data,
                    child,
                    sec_to_tick=sec_to_tick,
                    auto_track_by_ref=auto_track_by_ref,
                    is_64bit=is_64bit,
                ),
            )
            tracks_out.append(host_tr)

            for sub in sub_outputs:
                out_i = int(sub["output_index"])
                sub_name = str(sub.get("name") or f"{name} Out {out_i + 1}").strip()
                sub_tr = Track(
                    name=sub_name,
                    kind="instrument_out",
                    volume_db=float(sub.get("volume_db", 0.0)),
                    pan=float(sub.get("pan", 0.0)),
                    pan_mode=int(sub.get("pan_mode", 0)),
                    dual_pan_l=float(sub.get("dual_pan_l", -1.0)),
                    dual_pan_r=float(sub.get("dual_pan_r", 1.0)),
                    phase_invert=bool(sub.get("phase_invert", False)),
                    input_gain_db=float(sub.get("input_gain_db", 0.0)),
                    mute=bool(sub.get("mute", False)),
                    solo=bool(sub.get("solo", False)),
                    bus_uid=sub.get("bus_uid"),
                    output_bus_uid=sub.get("output_bus_uid"),
                    output_index=out_i,
                    plugins=list(sub.get("plugins", [])),
                    plugin_chain=list(sub.get("plugin_chain", [])),
                    sends=list(sub.get("sends", [])),
                )
                tracks_out.append(sub_tr)
                if pending_multiout_links is not None:
                    pending_multiout_links.append((host_tr, sub_tr, out_i))

        elif child.cls == "MAudioTrackEvent":
            list_node = child.find_first("MListNode")
            tr_name = _read_first_cstr(data, list_node) if list_node else ""
            mixer_node = child.find_first("MAudioTrack")
            mixer = (
                _extract_mixer_and_plugins(
                    data,
                    mixer_node,
                    track_is_instrument=False,
                    bus_uid_to_name=bus_uid_to_name,
                    sidechain_uid_to_dest=sidechain_uid_to_dest,
                )
                if mixer_node
                else {}
            )
            name = tr_name or mixer.get("name") or "Audio"

            audio_events: list[AudioEvent] = []
            if list_node is not None:
                is_linear = _is_linear_list_node(data, list_node)
                # Walk list_node to include crossfaded MAudioEvents serialized inline inside a predecessor's tNFC attribute.
                for ev in (n for n in list_node.walk() if n.cls == "MAudioEvent"):
                    aev = _decode_audio_event(
                        data,
                        ev,
                        project_dir,
                        clip_registry,
                        clip_by_ref=clip_by_ref,
                        is_64bit=is_64bit,
                        is_linear=is_linear,
                        sec_to_tick=sec_to_tick,
                        audio_index=audio_index,
                    )
                    if aev is not None:
                        audio_events.append(aev)
                audio_events.sort(key=lambda ae: ae.start_tick)

            tracks_out.append(
                Track(
                    name=name,
                    kind="audio",
                    volume_db=float(mixer.get("volume_db", 0.0)),
                    pan=float(mixer.get("pan", 0.0)),
                    pan_mode=int(mixer.get("pan_mode", 0)),
                    dual_pan_l=float(mixer.get("dual_pan_l", -1.0)),
                    dual_pan_r=float(mixer.get("dual_pan_r", 1.0)),
                    phase_invert=bool(mixer.get("phase_invert", False)),
                    input_gain_db=float(mixer.get("input_gain_db", 0.0)),
                    mute=bool(mixer.get("mute", False)),
                    solo=bool(mixer.get("solo", False)),
                    bus_uid=mixer.get("bus_uid"),
                    output_bus_uid=mixer.get("output_bus_uid"),
                    audio_events=audio_events,
                    plugins=list(mixer.get("plugins", [])),
                    plugin_chain=list(mixer.get("plugin_chain", [])),
                    sends=list(mixer.get("sends", [])),
                    automations=_extract_automations(
                        data,
                        child,
                        sec_to_tick=sec_to_tick,
                        auto_track_by_ref=auto_track_by_ref,
                        is_64bit=is_64bit,
                    ),
                )
            )

        elif child.cls == "MDeviceTrackEvent":
            seg = data[child.start : child.end]
            if bus_uid_pat not in seg:
                continue
            mixer = _extract_mixer_and_plugins(
                data,
                child,
                track_is_instrument=False,
                bus_uid_to_name=bus_uid_to_name,
                sidechain_uid_to_dest=sidechain_uid_to_dest,
            )
            is_group_bus = b"GroupChannel" in seg
            name = str(mixer.get("name") or "").strip() or ("Group" if is_group_bus else "FX")
            tracks_out.append(
                Track(
                    name=name,
                    kind="group" if is_group_bus else "fx",
                    volume_db=float(mixer.get("volume_db", 0.0)),
                    pan=float(mixer.get("pan", 0.0)),
                    pan_mode=int(mixer.get("pan_mode", 0)),
                    dual_pan_l=float(mixer.get("dual_pan_l", -1.0)),
                    dual_pan_r=float(mixer.get("dual_pan_r", 1.0)),
                    phase_invert=bool(mixer.get("phase_invert", False)),
                    input_gain_db=float(mixer.get("input_gain_db", 0.0)),
                    mute=bool(mixer.get("mute", False)),
                    solo=bool(mixer.get("solo", False)),
                    bus_uid=mixer.get("bus_uid"),
                    output_bus_uid=mixer.get("output_bus_uid"),
                    plugins=list(mixer.get("plugins", [])),
                    plugin_chain=list(mixer.get("plugin_chain", [])),
                    sends=list(mixer.get("sends", [])),
                    automations=_extract_automations(
                        data,
                        child,
                        sec_to_tick=sec_to_tick,
                        auto_track_by_ref=auto_track_by_ref,
                        is_64bit=is_64bit,
                    ),
                )
            )


def _match_midi_track_to_rack_host(midi_tr: Track, rack_hosts: list[tuple[int, Track]]) -> int | None:
    """Match a Rack-fed MIDI track to its target Synth Rack host track index.

    Priority:
      1) Exact Cubase IDString match (e.g. '56535441676C70616D706C6520677569-2' -> instance #2)
      2) GUID match from midi_target_id prefix (32-hex FUID)
      3) Track/plugin name substring match (single-host fallback)
    """
    if not rack_hosts:
        return None
    tgt = midi_tr.midi_target_id.strip()
    if tgt:
        tgt_up = tgt.upper()
        # Pass 1: exact IDString match on host instrument plugin
        for host_idx, host_tr in rack_hosts:
            for p in host_tr.plugin_chain:
                if p.id_string and p.id_string.strip().upper() == tgt_up:
                    return host_idx
        # Pass 2: GUID prefix match (first 32 hex chars) + optional '-N' instance ordinal
        m_id = re.match(r"^([0-9A-F]{32})(?:-(\d+))?$", tgt_up)
        if m_id:
            tgt_guid = m_id.group(1)
            tgt_ord = int(m_id.group(2)) if m_id.group(2) is not None else 0
            guid_hits = [
                host_idx
                for host_idx, host_tr in rack_hosts
                if any(p.guid.upper() == tgt_guid for p in host_tr.plugin_chain)
            ]
            if guid_hits:
                return guid_hits[min(tgt_ord, len(guid_hits) - 1)]
        # Pass 2b: exact display name match (SX-style routeName)
        tgt_low = tgt.lower()
        for host_idx, host_tr in rack_hosts:
            if host_tr.name.strip().lower() == tgt_low:
                return host_idx

    if len(rack_hosts) == 1:
        return rack_hosts[0][0]
    m_low = re.sub(r"[^a-z0-9]+", "", midi_tr.name.lower())
    best: tuple[int, int] | None = None
    for host_idx, host_tr in rack_hosts:
        cands = [host_tr.name] + [p.name for p in host_tr.plugin_chain if p.is_instrument]
        for cand in cands:
            c_low = re.sub(r"[^a-z0-9]+", "", cand.lower())
            if len(c_low) >= 2 and c_low in m_low:
                score = len(c_low)
                if best is None or score > best[0]:
                    best = (score, host_idx)
    if best is not None:
        return best[1]
    return rack_hosts[0][0]


def parse_cpr(path: str | Path) -> ProjectIR:
    """Parse a Cubase .cpr file offline into a platform-agnostic ProjectIR."""
    cpr_path = Path(path).resolve()
    assert cpr_path.is_file(), f"CPR file not found: {cpr_path}"
    data = cpr_path.read_bytes()
    _, _, sections = parse_sections(data)
    app = parse_version_section(data, sections)

    arr_sec = next((s for s in sections if s.name.startswith("Arrangement")), None)
    if arr_sec is None or arr_sec.arch_size == 0:
        raise ValueError(f"No Arrangement section found in {cpr_path}")

    bstart = arr_sec.arch_body_offset or (arr_sec.arch_offset + (12 if arr_sec.is_64bit else 8))
    root, nodes = parse_arch_tree(data, bstart, arr_sec.arch_size, is_64bit=arr_sec.is_64bit)
    warnings: list[str] = []
    skipped: list[str] = []

    tempos = _parse_tempo_track(data, nodes)
    time_sigs = _parse_signature_track(data, nodes)
    sec_to_tick = ProjectIR(name="", source_path="", ppq=DEFAULT_PPQ, tempos=tempos).seconds_to_tick
    markers = _parse_markers(data, nodes, sec_to_tick=sec_to_tick)

    tracks: list[Track] = []
    clip_registry: dict[str, AudioClipRef] = {}
    clip_by_ref: dict[int, AudioClipRef] = {}
    auto_track_by_ref: dict[int, ArchNode] = {}
    audio_index = _build_local_audio_index(cpr_path.parent)
    ref_sz = 8 if arr_sec.is_64bit else 4
    for cnode in nodes:
        if cnode.cls == "PAudioClip":
            cref = _parse_audio_clip(data, cnode, cpr_path.parent, audio_index=audio_index)
            clip_registry[cref.name] = cref
            clip_by_ref[cnode.start - bstart - ref_sz] = cref
            clip_by_ref[cnode.tag - bstart] = cref
            clip_by_ref[cnode.tag - bstart + ref_sz] = cref
        elif cnode.cls == "MAutomationTrack":
            auto_track_by_ref[cnode.start - bstart - ref_sz] = cnode
            auto_track_by_ref[cnode.tag - bstart] = cnode
            auto_track_by_ref[cnode.tag - bstart + ref_sz] = cnode

    master_plugins: list[PluginInstance] = []
    master_automations: list[AutomationLane] = []
    master_vol_db = 0.0
    master_mute = False
    pending_multiout_links: list[tuple[Track, Track, int]] = []
    rack_automations: list[AutomationLane] = []
    bus_uid_to_name = _collect_bus_uid_map(data, nodes)
    sidechain_uid_to_dest = _collect_sidechain_bus_map(data, nodes)
    top_tlist = next((n for n in nodes if n.cls == "MTrackList"), None)
    if top_tlist is not None:
        _parse_track_list(
            data,
            top_tlist,
            cpr_path.parent,
            clip_registry,
            tracks,
            warnings,
            is_64bit=arr_sec.is_64bit,
            clip_by_ref=clip_by_ref,
            sec_to_tick=sec_to_tick,
            bus_uid_to_name=bus_uid_to_name,
            sidechain_uid_to_dest=sidechain_uid_to_dest,
            audio_index=audio_index,
            auto_track_by_ref=auto_track_by_ref,
            pending_multiout_links=pending_multiout_links,
            rack_automations_out=rack_automations,
            skipped_out=skipped,
        )
        master_plugins, master_automations, master_vol_db, master_mute = _extract_master_bus(
            data,
            top_tlist,
            sec_to_tick=sec_to_tick,
            auto_track_by_ref=auto_track_by_ref,
            is_64bit=arr_sec.is_64bit,
        )
    else:
        warnings.append("No top-level MTrackList node found in Arrangement1")

    # Cubase may store Stereo Out master bus inserts and VST Instrument Rack inside the 'Devices' section;
    # scope Stereo Out strictly to its sub-region to avoid pulling Control Room or Rack plugins onto Master Bus.
    dev_sec = next((s for s in sections if s.name == "Devices"), None)
    if dev_sec is not None and dev_sec.arch_size > 0:
        dstart = dev_sec.arch_body_offset or (dev_sec.arch_offset + (12 if dev_sec.is_64bit else 8))
        dev_blob = data[dstart : dstart + dev_sec.arch_size]
        so_idx = dev_blob.find(b"Stereo Out\x00")
        if so_idx >= 0:
            name_anchor = (
                b"\x00\x00\x00\x05Name\x00"
                b"\x00\x02\x00\x06\x00\x00\x00\x01"
                b"\x00\x00\x00\x07String\x00\x00\x08"
            )
            end_markers = [
                pos
                for kw in (b"OutputChannel", b"Control Room", b"Monitor 1", b"Audition", name_anchor)
                if (pos := dev_blob.find(kw, so_idx + 11)) > so_idx
            ]
            so_end = min(end_markers) if end_markers else min(len(dev_blob), so_idx + 512 * 1024)
            so_seg = dev_blob[so_idx:so_end]
            if abs(master_vol_db) < 1e-4 and not master_mute:
                dev_m = _extract_mixer_and_plugins_from_blob(so_seg, track_is_instrument=False)
                if abs(float(dev_m.get("volume_db", 0.0))) > 1e-4:
                    master_vol_db = float(dev_m["volume_db"])
                master_mute = master_mute or bool(dev_m.get("mute", False))
            dev_plugs = _extract_plugins_from_blob(so_seg, track_is_instrument=False)
            existing_keys = {
                (
                    p.guid,
                    hashlib.blake2b(p.component_state, digest_size=16).digest(),
                    hashlib.blake2b(p.controller_state, digest_size=16).digest(),
                )
                for p in master_plugins
            }
            for dp in dev_plugs:
                dk = (
                    dp.guid,
                    hashlib.blake2b(dp.component_state, digest_size=16).digest(),
                    hashlib.blake2b(dp.controller_state, digest_size=16).digest(),
                )
                if dk not in existing_keys:
                    master_plugins.append(dp)
                    existing_keys.add(dk)

        # Extract VST Instrument Rack hosts when MIDI tracks or Rack folder automations exist
        has_midi_tracks = any(t.kind == "midi" for t in tracks)
        if has_midi_tracks or rack_automations:
            rack_tracks, rack_multiout_links = _extract_synth_rack_tracks(
                dev_blob,
                bus_uid_to_name=bus_uid_to_name,
                sidechain_uid_to_dest=sidechain_uid_to_dest,
            )
            if rack_tracks:
                base_idx = len(tracks)
                tracks.extend(rack_tracks)
                pending_multiout_links.extend(rack_multiout_links)
                if has_midi_tracks:
                    rack_hosts = [
                        (base_idx + i, rt) for i, rt in enumerate(rack_tracks) if rt.kind == "instrument"
                    ]
                    for tr in tracks[:base_idx]:
                        if tr.kind == "midi" and (tr.midi_parts or tr.midi_target_id):
                            host_idx = _match_midi_track_to_rack_host(tr, rack_hosts)
                            if host_idx is not None:
                                # Route MIDI-only (src_chan=-1); map target channel when MMidiTrack specifies 0..15
                                midi_flags = ((tr.midi_channel + 1) << 5) if tr.midi_channel is not None else 0
                                tr.main_send = False
                                tr.sends.append(
                                    SendRoute(
                                        dest_name=tracks[host_idx].name,
                                        level_db=0.0,
                                        pre_fader=False,
                                        enabled=True,
                                        src_chan=-1,
                                        dst_chan=0,
                                        midi_flags=midi_flags,
                                        dest_track_index=host_idx,
                                    )
                                )

    # Attach any collected VST Instruments folder automations to matching instrument host tracks
    if rack_automations:
        inst_hosts = [t for t in tracks if t.kind == "instrument" and any(p.is_instrument for p in t.plugin_chain)]
        for lane in rack_automations:
            if lane.param_type != "vst_param":
                continue
            target: Track | None = None
            if lane.plugin_guid:
                target = next(
                    (
                        t
                        for t in inst_hosts
                        if any(p.guid.upper() == lane.plugin_guid.upper() for p in t.plugin_chain)
                    ),
                    None,
                )
            if target is None and ":" in lane.param_name:
                slot_lbl = lane.param_name.split(":", 1)[0].strip().lower()
                if slot_lbl:
                    m_ord = re.match(r"^(.+?)\s*(\d+)$", slot_lbl)
                    base_lbl = m_ord.group(1).strip() if m_ord else slot_lbl
                    ord_idx = max(0, int(m_ord.group(2)) - 1) if m_ord else 0
                    matched_hosts = [
                        t
                        for t in inst_hosts
                        if (
                            slot_lbl in t.name.lower()
                            or base_lbl in t.name.lower()
                            or any(
                                slot_lbl in p.name.lower()
                                or base_lbl in p.name.lower()
                                or (len(p.name.strip()) >= 2 and p.name.strip().lower() in slot_lbl)
                                for p in t.plugin_chain
                                if p.is_instrument
                            )
                        )
                    ]
                    if matched_hosts:
                        target = matched_hosts[min(ord_idx, len(matched_hosts) - 1)]
            if target is not None:
                if not lane.plugin_guid:
                    inst_p = next((p for p in target.plugin_chain if p.is_instrument), None)
                    if inst_p is not None:
                        lane.plugin_guid = inst_p.guid
                target.automations.append(lane)

    # Resolve global track indices for all multi-out instrument host -> sub-output stereo channel routes
    if pending_multiout_links:
        idx_by_id = {id(tr): i for i, tr in enumerate(tracks)}
        for host_tr, sub_tr, out_i in pending_multiout_links:
            sub_idx = idx_by_id.get(id(sub_tr))
            if sub_idx is None:
                continue
            src_ch = out_i * 2
            if src_ch + 2 > host_tr.num_channels:
                continue
            host_tr.sends.append(
                SendRoute(
                    dest_name=sub_tr.name,
                    level_db=0.0,
                    pre_fader=False,
                    enabled=True,
                    src_chan=src_ch,
                    dst_chan=0,
                    midi_flags=31,  # Audio-only multi-out tap (no MIDI forwarded to sub-output)
                    dest_track_index=sub_idx,
                )
            )

    # Resolve Track Output Bus Routing -> Group/FX bus tracks (OutputBusValue -> MAINSEND 0 + unity AUXRECV)
    bus_idx_by_uid: dict[int, int] = {
        tr.bus_uid: i
        for i, tr in enumerate(tracks)
        if tr.bus_uid is not None and tr.kind in ("group", "fx")
    }
    if bus_idx_by_uid:
        def _would_cycle(src_i: int, dst_i: int) -> bool:
            cur: int | None = dst_i
            seen = {src_i}
            while cur is not None:
                if cur in seen:
                    return True
                seen.add(cur)
                nxt_uid = tracks[cur].output_bus_uid
                cur = bus_idx_by_uid.get(nxt_uid) if nxt_uid is not None else None
            return False

        for src_i, tr in enumerate(tracks):
            if tr.kind in ("folder", "midi") or tr.output_bus_uid is None:
                continue
            dst_i = bus_idx_by_uid.get(tr.output_bus_uid)
            if dst_i is None or dst_i == src_i or _would_cycle(src_i, dst_i):
                continue
            # Route main audio output exclusively to the target Group/FX bus
            tr.main_send = False
            tr.sends.append(
                SendRoute(
                    dest_name=tracks[dst_i].name,
                    level_db=0.0,
                    pre_fader=False,
                    enabled=True,
                    src_chan=0,
                    dst_chan=0,
                    midi_flags=31,  # Audio-only bus routing
                    dest_track_index=dst_i,
                )
            )

    # Bump destination track channel count (>= 4) for any resolved sidechain receives (dst_chan >= 2)
    name_to_tr_idx: dict[str, int] = {}
    for i, tr in enumerate(tracks):
        key = tr.name.strip().lower()
        if key and (key not in name_to_tr_idx or tr.kind in ("group", "fx")):
            name_to_tr_idx[key] = i
    for tr in tracks:
        for snd in tr.sends:
            if not snd.enabled or not snd.is_sidechain:
                continue
            dst_i = snd.dest_track_index
            if dst_i is None:
                dst_i = name_to_tr_idx.get(snd.dest_name.strip().lower())
                if dst_i is not None:
                    snd.dest_track_index = dst_i
            if dst_i is not None and 0 <= dst_i < len(tracks):
                tracks[dst_i].num_channels = max(tracks[dst_i].num_channels, 4)

    # Project sample rate: prefer authoritative Cubase header AudioSampleRate -> Float, then AudioClip fallback
    sample_rate = _extract_project_sample_rate(data) or 48000
    if sample_rate == 48000 and _extract_project_sample_rate(data) is None:
        for clip in clip_registry.values():
            if clip.sample_rate in (44100.0, 48000.0, 88200.0, 96000.0, 192000.0):
                sample_rate = int(clip.sample_rate)
                break

    cls_set = {n.cls for n in nodes}
    if "ElastiquePreset" in cls_set or "MHitPointEvent" in cls_set:
        skipped.append("AudioWarp / Elastique time-stretch & Hitpoints (Cubase-proprietary)")
    if "PChordTrackParam" in cls_set:
        skipped.append("Chord Track / Scale Assistant metadata (Cubase-proprietary)")
    muted_sysex_cnt = sum(
        1 for tr in tracks for mp in tr.midi_parts for sx in mp.sysex_events if sx.muted and sx.data
    )
    if muted_sysex_cnt > 0:
        skipped.append(
            f"Muted SysEx events ({muted_sysex_cnt}) omitted: REAPER .rpp <X> does not persist per-event SysEx mute flags"
        )

    # Extract any embedded Cubase Expression Maps (<InstrumentMap> XML) and bind matching tracks
    expression_maps = extract_expression_maps_from_cpr_bytes(data, source_path=str(cpr_path))
    if expression_maps:
        map_by_low = {em.name.strip().lower(): em for em in expression_maps if em.name}
        # Scan MIDI / instrument track ARCH segments for embedded map name references
        if top_tlist is not None:
            midi_track_objs = [t for t in tracks if t.kind in ("midi", "instrument")]
            map_name_bytes = [(em.name.encode("utf-8"), em) for em in expression_maps if len(em.name.strip()) >= 2]
            for tr_node in top_tlist.walk():
                if tr_node.cls not in ("MMidiTrackEvent", "MInstrumentTrackEvent"):
                    continue
                tseg = data[tr_node.start : tr_node.end]
                tr_list = tr_node.find_first("MListNode")
                tname = _read_first_cstr(data, tr_list).strip() if tr_list is not None else ""
                matched_map = next((em for mb, em in map_name_bytes if mb in tseg), None)
                if matched_map is not None and tname:
                    for tr_ir in midi_track_objs:
                        if tr_ir.name.strip() == tname and tr_ir.expression_map is None:
                            tr_ir.expression_map = matched_map
                            tr_ir.expression_map_name = matched_map.name
                            break
        # Bind any remaining tracks whose expression_map_name was populated
        for tr_ir in tracks:
            if tr_ir.expression_map is None and tr_ir.expression_map_name:
                hit_em = map_by_low.get(tr_ir.expression_map_name.strip().lower())
                if hit_em is not None:
                    tr_ir.expression_map = hit_em

    project_ir = ProjectIR(
        name=cpr_path.stem,
        source_path=str(cpr_path),
        cubase_version=f"{app.app_name} {app.version}".strip(),
        sample_rate=sample_rate,
        ppq=DEFAULT_PPQ,
        tempos=tempos,
        time_sigs=time_sigs,
        markers=markers,
        tracks=tracks,
        expression_maps=expression_maps,
        master_volume_db=master_vol_db,
        master_mute=master_mute,
        master_plugins=master_plugins,
        master_automations=master_automations,
        warnings=warnings,
        skipped_features=skipped,
    )
    if expression_maps:
        attach_expression_maps(project_ir)
    return project_ir
