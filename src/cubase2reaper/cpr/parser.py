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
from cubase2reaper.ir.model import (
    AudioClipRef,
    AudioEvent,
    AutomationLane,
    AutomationPoint,
    Marker,
    MidiCC,
    MidiNote,
    MidiPart,
    MidiPitchBend,
    MidiProgramChange,
    PluginInstance,
    ProjectIR,
    SendRoute,
    TempoPoint,
    TimeSigPoint,
    Track,
)

DEFAULT_PPQ = 480
# Localized Cubase system I/O bus folder names (EN, ZH-CN, DE, JA) skipped as non-musical buses
SYSTEM_FOLDER_NAMES = {
    "Input/Output Channels",
    "\u8f93\u5165/\u8f93\u51fa \u901a\u9053",
    "\u8f93\u5165/\u8f93\u51fa",
    "Eingangs-/Ausgangskan\u00e4le",
    "\u5165\u51fa\u529b\u30c1\u30e3\u30f3\u30cd\u30eb",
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
}


def _u32(buf: bytes, pos: int) -> int:
    return struct.unpack_from(">I", buf, pos)[0]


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
                else:
                    break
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


def _parse_markers(data: bytes, nodes: list[ArchNode]) -> list[Marker]:
    markers: list[Marker] = []
    for nd in nodes:
        if nd.cls != "MMarkerEvent" or nd.size < 12:
            continue
        pos_tick = struct.unpack_from(">d", data, nd.start + 2)[0]
        if not (math.isfinite(pos_tick) and 0.0 <= pos_tick < 1e10):
            continue
        seg = data[nd.start : nd.end]
        name = _find_cstr_bom(seg) or "Marker"
        markers.append(Marker(tick=pos_tick, name=name))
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
                )
            )
        elif ev_type == 0xB0:
            if math.isfinite(abs_pos) and part_pos - tol <= abs_pos <= part_end + tol:
                ev_tick = sec_to_tick(abs_pos) if (is_linear and sec_to_tick is not None) else abs_pos
                ccs.append(MidiCC(tick=ev_tick, channel=ch, controller=d1 & 0x7F, value=d2 & 0x7F, muted=is_muted))
        elif ev_type == 0xE0:
            if math.isfinite(abs_pos) and part_pos - tol <= abs_pos <= part_end + tol:
                ev_tick = sec_to_tick(abs_pos) if (is_linear and sec_to_tick is not None) else abs_pos
                pb_val = (((d2 & 0x7F) << 7) | (d1 & 0x7F)) - 8192
                pbs.append(MidiPitchBend(tick=ev_tick, channel=ch, value=pb_val, muted=is_muted))
        elif ev_type == 0xC0:
            if math.isfinite(abs_pos) and part_pos - tol <= abs_pos <= part_end + tol:
                ev_tick = sec_to_tick(abs_pos) if (is_linear and sec_to_tick is not None) else abs_pos
                pcs.append(MidiProgramChange(tick=ev_tick, channel=ch, program=d1 & 0x7F, muted=is_muted))
        elif ev_type in (0xA0, 0xD0):
            pass
        elif ev_type == 0xF0:
            # SysEx payload: u32_be len1 + u32_be len2 + <len2 raw SysEx bytes>
            if pos + 8 > len(b):
                break
            sysex_len = _u32(b, pos + 4)
            pos += 8 + sysex_len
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


def _resolve_audio_file(filename: str, directory: str, project_dir: Path) -> str:
    if directory and filename:
        cand = Path(directory) / filename
        if cand.is_file():
            return str(cand)
    if filename:
        for sub in ("Audio", "Edits", ""):
            cand = (project_dir / sub / filename) if sub else (project_dir / filename)
            if cand.is_file():
                return str(cand)
        if directory:
            return str(Path(directory) / filename)
        return str(project_dir / "Audio" / filename)
    return ""


def _parse_audio_clip(data: bytes, clip_node: ArchNode, project_dir: Path) -> AudioClipRef:
    clip_name = _read_first_cstr(data, clip_node)
    fn_nodes = [n for n in clip_node.walk() if n.cls == "FNPath"]
    filename, directory = "", ""
    for fn in fn_nodes:
        f, d = _parse_fnpath(data, fn)
        if f:
            filename, directory = f, d
            break

    file_path = _resolve_audio_file(filename, directory, project_dir)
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

    return AudioClipRef(
        name=clip_name or filename or "AudioClip",
        file_path=file_path,
        sample_rate=sample_rate,
        channels=channels if 1 <= channels <= 64 else 2,
        bit_depth=bit_depth if bit_depth in (8, 16, 24, 32, 64) else 24,
        total_frames=int(total_frames),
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
) -> AudioEvent | None:
    if ev_node.size < 26:
        return None
    ev_flags = struct.unpack_from(">H", data, ev_node.start)[0]
    ev_muted = bool(ev_flags & 0x0002)
    start_pos, length_frames, src_offset_frames = struct.unpack_from(">ddd", data, ev_node.start + 2)
    if not (math.isfinite(start_pos) and math.isfinite(length_frames) and length_frames > 0):
        return None
    start_tick = sec_to_tick(start_pos) if (is_linear and sec_to_tick is not None) else start_pos

    clip: AudioClipRef | None = None
    clip_node = ev_node.find_first("PAudioClip")
    if clip_node is not None:
        clip = _parse_audio_clip(data, clip_node, project_dir)
        clip_registry[clip.name] = clip
    elif clip_by_ref:
        ref_sz = 8 if is_64bit else 4
        if ev_node.size >= 26 + ref_sz:
            ref = struct.unpack_from(">Q" if is_64bit else ">I", data, ev_node.start + 26)[0]
            if ref in clip_by_ref:
                clip = clip_by_ref[ref]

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

    fade_in_sec = 0.0
    fade_out_sec = 0.0
    sr = clip.sample_rate if clip and clip.sample_rate > 0 else 48000.0
    for fnode in ev_node.children:
        if fnode.cls in ("MFadeIn", "MFadeOut") and fnode.size >= 40:
            # Active MFadeIn/MFadeOut nodes end with 32B: >dddd (fade_frames, 0.0, 1.0, curve_0..1)
            val, c0, c1, c2 = struct.unpack_from(">dddd", data, fnode.end - 32)
            if (
                math.isfinite(val)
                and abs(c0) < 1e-6
                and abs(c1 - 1.0) < 1e-6
                and 0.0 <= c2 <= 1.0
                and 0.0 < val < length_frames
            ):
                if fnode.cls == "MFadeIn":
                    fade_in_sec = val / sr
                else:
                    fade_out_sec = val / sr

    return AudioEvent(
        name=ev_name,
        start_tick=max(0.0, start_tick),
        length_frames=float(length_frames),
        src_offset_frames=max(0.0, float(src_offset_frames)),
        linear_gain=linear_gain,
        fade_in_sec=fade_in_sec,
        fade_out_sec=fade_out_sec,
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

    # Detect bypassed InsertFolder ranges ([ins_idx, ins_end)) so channel-level "Bypass Inserts"
    # marks insert FX plugins bypassed without affecting the track's instrument synth outside InsertFolder.
    bypassed_insert_ranges: list[tuple[int, int]] = []
    ins_pos = 0
    while True:
        ins_idx = seg.find(ins_pat, ins_pos)
        if ins_idx < 0:
            break
        ins_pos = ins_idx + len(ins_pat)
        bi = seg.find(byp_pat, ins_idx, min(len(seg), ins_idx + 128))
        if bi >= 0:
            try:
                (_, bval), _ = parse_named_record(seg, bi, max_depth=2)
                if bool(bval):
                    ends = [
                        p
                        for kw in (
                            struct.pack(">I", 11) + b"SendFolder\x00",
                            b"SummingMode\x00",
                            ins_pat,
                        )
                        if (p := seg.find(kw, ins_pos)) > ins_idx
                    ]
                    bypassed_insert_ranges.append((ins_idx, min(ends) if ends else len(seg)))
            except ValueError:
                pass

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

        plugins.append(
            PluginInstance(
                name=pname or guid[:12],
                guid=guid,
                is_instrument=(track_is_instrument and is_synth_slot),
                bypass=bypass,
                component_state=comp_state,
                controller_state=ctrl_state,
            )
        )
    if track_is_instrument and plugins and not any(p.is_instrument for p in plugins):
        plugins[-1].is_instrument = True
    return plugins


def _extract_sends_from_blob(
    seg: bytes,
    bus_uid_to_name: dict[int, str] | None = None,
) -> list[SendRoute]:
    """Extract active mixer sends (destination name + level dB + pre/post) from a channel node."""
    sends: list[SendRoute] = []
    seen_rt: set[int] = set()
    seen_legacy: set[tuple[str, float, bool]] = set()

    # 1. Modern Cubase SendFolder -> Slot array (Output.Value maps to FX/Group channel Bus UID)
    if bus_uid_to_name:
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
            for item in slots:
                if not isinstance(item, dict) or not item.get("On"):
                    continue
                rt_id = item.get("RuntimeID")
                if isinstance(rt_id, int):
                    if rt_id in seen_rt:
                        continue
                    seen_rt.add(rt_id)
                out_obj = item.get("Output")
                dest_id = out_obj.get("Value") if isinstance(out_obj, dict) else None
                if not isinstance(dest_id, int) or dest_id not in bus_uid_to_name:
                    continue
                lvl_obj = item.get("Volume")
                level_db = 0.0
                if isinstance(lvl_obj, dict):
                    raw_v = lvl_obj.get("Value")
                    anchor = lvl_obj.get("AnchorValue")
                    if isinstance(raw_v, (int, float)) and raw_v <= 0.0:
                        level_db = -144.0
                    elif isinstance(anchor, (int, float)) and math.isfinite(anchor) and -144.0 <= anchor <= 24.0:
                        level_db = float(anchor)
                pre = bool(item.get("PrePost", item.get("PreFader", 0)))
                sends.append(SendRoute(dest_name=bus_uid_to_name[dest_id], level_db=level_db, pre_fader=pre, enabled=True))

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


def _extract_automations(
    data: bytes,
    track_event_node: ArchNode,
    sec_to_tick: Callable[[float], float] | None = None,
) -> list[AutomationLane]:
    """Extract non-empty MAutomationTrackEvent -> MAutoListNode -> MParamEvent curves."""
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

        # Infer parameter kind from explicit string markers OR Cubase channel automation param ID:
        # MAutomationTrack (size==14, u32@+2 == 2) + tail[-10:-6] u32_be param ID (0x0401=Volume, 0x0403=Mute)
        seg = data[auto_ev.start : auto_ev.end]
        param_type = "unknown"
        if b"Volume\x00" in seg or b"MasterVolume" in seg:
            param_type = "volume"
        elif b"Standard Panner" in seg or b"Panner\x00" in seg or b"Pan\x00" in seg:
            param_type = "pan"
        elif b"Mute\x00" in seg:
            param_type = "mute"
        else:
            at_node = auto_ev.find_first("MAutomationTrack")
            if at_node is not None and at_node.size == 14:
                at_tag = _u32(data, at_node.start + 2)
                last_child_end = max((c.end for c in auto_ev.children), default=auto_ev.start)
                tail = data[last_child_end : auto_ev.end]
                if at_tag == 2 and len(tail) >= 10:
                    param_id = _u32(tail, len(tail) - 10)
                    if param_id == 0x0401:
                        param_type = "volume"
                    elif param_id == 0x0403:
                        param_type = "mute"
        lanes.append(AutomationLane(param_type=param_type, points=pts))
    return lanes


def _extract_mixer_and_plugins(
    data: bytes,
    track_node: ArchNode,
    track_is_instrument: bool = False,
    bus_uid_to_name: dict[int, str] | None = None,
) -> dict[str, Any]:
    """Extract Volume dB, Pan, Solo, Mute, Name, VST3 plugin chain, and Sends."""
    info: dict[str, Any] = {
        "name": "",
        "volume_db": 0.0,
        "pan": 0.0,
        "mute": False,
        "solo": False,
        "plugins": [],
        "plugin_chain": [],
        "sends": [],
    }
    seg = data[track_node.start : track_node.end]

    for key in (b"Name\x00", b"Volume\x00", b"Solo\x00", b"Mute\x00", b"SoloFlag\x00"):
        pat = struct.pack(">I", len(key)) + key
        # Channel mute ('SoloFlag') & Solo appear in the channel footer after SummingMode if present
        search_start = 0
        if key in (b"Solo\x00", b"SoloFlag\x00"):
            sm = seg.find(b"SummingMode\x00")
            if sm >= 0:
                search_start = sm
        idx = seg.find(pat, search_start)
        if idx < 0:
            continue
        try:
            (k, v), _ = parse_named_record(seg, idx, max_depth=4)
        except ValueError:
            continue
        if k == "Name" and isinstance(v, dict) and isinstance(v.get("String"), str):
            info["name"] = v["String"]
        elif k == "Volume" and isinstance(v, dict):
            anchor = v.get("AnchorValue")
            raw_v = v.get("Value")
            if isinstance(raw_v, (int, float)) and raw_v <= 0.0:
                info["volume_db"] = -144.0
            elif isinstance(anchor, (int, float)) and math.isfinite(anchor) and -144.0 <= anchor <= 24.0:
                info["volume_db"] = float(anchor)
        elif k == "Solo":
            info["solo"] = bool(v)
        elif k == "Mute":
            info["mute"] = info["mute"] or bool(v)
        elif k == "SoloFlag":
            # Cubase stores channel Mute bit in SoloFlag (bit 0 = muted)
            if isinstance(v, int) and (v & 0x01):
                info["mute"] = True

    # Channel Output Panner decode: locate Standard Panner directly following SummingMode (<650B, PannerType=2)
    # audioComponent is 20 bytes: <f lr_pan (0.0=L..0.5=C..1.0=R), <f fr_pan (0.5), <I mode, <I ch, <f ...
    pan_anchor = b"audioComponent\x00\x00\x02\x00\x07"
    sm_pos = 0
    while True:
        sm_idx = seg.find(b"SummingMode\x00", sm_pos)
        if sm_idx < 0:
            break
        sm_pos = sm_idx + 12
        # Channel Output Panner immediately follows SummingMode (~480 bytes away); Send panners are >1000 bytes away
        sp_idx = seg.find(b"Standard Panner\x00", sm_idx, sm_idx + 700)
        if sp_idx < 0:
            continue
        pidx = seg.find(pan_anchor, sp_idx, sp_idx + 1024)
        if pidx < 0:
            continue
        blen_pos = pidx + len(pan_anchor)
        if blen_pos + 4 <= len(seg):
            blen = _u32(seg, blen_pos)
            if 8 <= blen <= 64 and blen_pos + 4 + 8 <= len(seg):
                p0, p1 = struct.unpack_from("<ff", seg, blen_pos + 4)
                if 0.0 <= p0 <= 1.0 and 0.0 <= p1 <= 1.0:
                    info["pan"] = max(-1.0, min(1.0, (p0 - 0.5) * 2.0))
                    break

    chain = _extract_plugins_from_blob(seg, track_is_instrument=track_is_instrument)
    info["plugin_chain"] = chain
    info["plugins"] = [p.name for p in chain]
    info["sends"] = _extract_sends_from_blob(seg, bus_uid_to_name=bus_uid_to_name)
    return info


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


def _extract_master_bus(
    data: bytes,
    top_tlist: ArchNode,
    sec_to_tick: Callable[[float], float] | None = None,
) -> tuple[list[PluginInstance], list[AutomationLane]]:
    """Scan system Output Channels folder for master bus VST3 inserts & automations."""
    master_plugs: list[PluginInstance] = []
    master_autos: list[AutomationLane] = []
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
                plugs = _extract_plugins_from_blob(seg, track_is_instrument=False)
                if plugs and not master_plugs:
                    master_plugs = plugs
                autos = _extract_automations(data, dev, sec_to_tick=sec_to_tick)
                if autos:
                    master_autos.extend(autos)
    return master_plugs, master_autos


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
) -> None:
    bus_uid_pat = struct.pack(">I", 8) + b"Bus UID\x00"
    for child in tlist_node.children:
        if child.cls == "MFolderTrack":
            sub_list = child.find_first("MTrackList")
            folder_name = _read_first_cstr(data, sub_list) if sub_list else "Folder"
            if folder_name in SYSTEM_FOLDER_NAMES:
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
                )
            if not nested:
                continue
            tracks_out.append(Track(name=folder_name or "Folder", kind="folder", folder_depth=1))
            nested[-1].folder_depth -= 1
            tracks_out.extend(nested)

        elif child.cls in ("MInstrumentTrackEvent", "MMidiTrackEvent"):
            list_node = child.find_first("MListNode")
            tr_name = _read_first_cstr(data, list_node) if list_node else ""
            is_inst = child.cls == "MInstrumentTrackEvent"
            mixer_node = child.find_first("MInstrumentTrack") or child.find_first("MMidiTrack")
            mixer = (
                _extract_mixer_and_plugins(
                    data,
                    mixer_node,
                    track_is_instrument=is_inst,
                    bus_uid_to_name=bus_uid_to_name,
                )
                if mixer_node
                else {}
            )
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

            tracks_out.append(
                Track(
                    name=name,
                    kind="instrument" if is_inst else "midi",
                    volume_db=float(mixer.get("volume_db", 0.0)),
                    pan=float(mixer.get("pan", 0.0)),
                    mute=bool(mixer.get("mute", False)),
                    solo=bool(mixer.get("solo", False)),
                    midi_parts=midi_parts,
                    plugins=list(mixer.get("plugins", [])),
                    plugin_chain=list(mixer.get("plugin_chain", [])),
                    sends=list(mixer.get("sends", [])),
                    automations=_extract_automations(data, child, sec_to_tick=sec_to_tick),
                )
            )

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
                )
                if mixer_node
                else {}
            )
            name = tr_name or mixer.get("name") or "Audio"

            audio_events: list[AudioEvent] = []
            if list_node is not None:
                is_linear = _is_linear_list_node(data, list_node)
                for ev in list_node.find_children("MAudioEvent"):
                    aev = _decode_audio_event(
                        data,
                        ev,
                        project_dir,
                        clip_registry,
                        clip_by_ref=clip_by_ref,
                        is_64bit=is_64bit,
                        is_linear=is_linear,
                        sec_to_tick=sec_to_tick,
                    )
                    if aev is not None:
                        audio_events.append(aev)

            tracks_out.append(
                Track(
                    name=name,
                    kind="audio",
                    volume_db=float(mixer.get("volume_db", 0.0)),
                    pan=float(mixer.get("pan", 0.0)),
                    mute=bool(mixer.get("mute", False)),
                    solo=bool(mixer.get("solo", False)),
                    audio_events=audio_events,
                    plugins=list(mixer.get("plugins", [])),
                    plugin_chain=list(mixer.get("plugin_chain", [])),
                    sends=list(mixer.get("sends", [])),
                    automations=_extract_automations(data, child, sec_to_tick=sec_to_tick),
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
            )
            name = str(mixer.get("name") or "").strip() or "FX"
            tracks_out.append(
                Track(
                    name=name,
                    kind="fx",
                    volume_db=float(mixer.get("volume_db", 0.0)),
                    pan=float(mixer.get("pan", 0.0)),
                    mute=bool(mixer.get("mute", False)),
                    solo=bool(mixer.get("solo", False)),
                    plugins=list(mixer.get("plugins", [])),
                    plugin_chain=list(mixer.get("plugin_chain", [])),
                    sends=list(mixer.get("sends", [])),
                    automations=_extract_automations(data, child, sec_to_tick=sec_to_tick),
                )
            )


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
    markers = _parse_markers(data, nodes)
    sec_to_tick = ProjectIR(name="", source_path="", ppq=DEFAULT_PPQ, tempos=tempos).seconds_to_tick

    tracks: list[Track] = []
    clip_registry: dict[str, AudioClipRef] = {}
    clip_by_ref: dict[int, AudioClipRef] = {}
    ref_sz = 8 if arr_sec.is_64bit else 4
    for cnode in nodes:
        if cnode.cls == "PAudioClip":
            cref = _parse_audio_clip(data, cnode, cpr_path.parent)
            clip_registry[cref.name] = cref
            clip_by_ref[cnode.start - bstart - ref_sz] = cref
            clip_by_ref[cnode.tag - bstart] = cref
            clip_by_ref[cnode.tag - bstart + ref_sz] = cref

    master_plugins: list[PluginInstance] = []
    master_automations: list[AutomationLane] = []
    bus_uid_to_name = _collect_bus_uid_map(data, nodes)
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
        )
        master_plugins, master_automations = _extract_master_bus(data, top_tlist, sec_to_tick=sec_to_tick)
    else:
        warnings.append("No top-level MTrackList node found in Arrangement1")

    # Cubase may store Stereo Out master bus inserts inside the 'Devices' section;
    # scope strictly to the 'Stereo Out' sub-region to avoid pulling Control Room monitor plugins.
    dev_sec = next((s for s in sections if s.name == "Devices"), None)
    if dev_sec is not None and dev_sec.arch_size > 0:
        dstart = dev_sec.arch_body_offset or (dev_sec.arch_offset + (12 if dev_sec.is_64bit else 8))
        dev_blob = data[dstart : dstart + dev_sec.arch_size]
        so_idx = dev_blob.find(b"Stereo Out\x00")
        if so_idx >= 0:
            # Stop strictly at Stereo Out channel footer ('OutputChannel') or next channel/Control Room
            # so VST Instrument Rack channels serialized later in Devices never leak onto Master Bus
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
            dev_plugs = _extract_plugins_from_blob(dev_blob[so_idx:so_end], track_is_instrument=False)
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

    sample_rate = 48000
    for clip in clip_registry.values():
        if clip.sample_rate in (44100.0, 48000.0, 88200.0, 96000.0, 192000.0):
            sample_rate = int(clip.sample_rate)
            break

    cls_set = {n.cls for n in nodes}
    if "ElastiquePreset" in cls_set or "MHitPointEvent" in cls_set:
        skipped.append("AudioWarp / Elastique time-stretch & Hitpoints (Cubase-proprietary)")
    if "PChordTrackParam" in cls_set:
        skipped.append("Chord Track / Scale Assistant metadata (Cubase-proprietary)")

    return ProjectIR(
        name=cpr_path.stem,
        source_path=str(cpr_path),
        cubase_version=f"{app.app_name} {app.version}".strip(),
        sample_rate=sample_rate,
        ppq=DEFAULT_PPQ,
        tempos=tempos,
        time_sigs=time_sigs,
        markers=markers,
        tracks=tracks,
        master_plugins=master_plugins,
        master_automations=master_automations,
        warnings=warnings,
        skipped_features=skipped,
    )
