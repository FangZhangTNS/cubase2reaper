"""Independent 3-stage MIDI & tempo verification chain (CPR IR <-> RPP raw events <-> REAPER host).

This module deliberately shares zero MIDI clipping, quantization, or normalization logic with
`cubase2reaper.rpp.emitter`, eliminating self-cancelling verification blind spots.
"""

from __future__ import annotations

import base64
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass, field
import math
from pathlib import Path
import struct
from typing import Any

import mido

from cubase2reaper.ir.model import ProjectIR

REFERENCE_KINDS = ("unknown", "vendor_demo", "historical", "cubase_same_version")


class RppTempoMap:
    """Exact REAPER <TEMPOENVEX> clock supporting both linear-in-time ramps (shape=0) and steps (shape=1)."""

    def __init__(self, points: list[tuple[float, float, int, int]]) -> None:
        if not points:
            raise ValueError("Empty tempo map")
        self.seconds: list[float] = []
        self.beats: list[float] = []
        self.bpms: list[float] = []
        self.slopes: list[float] = []
        self.shapes: list[int] = []
        self.meters: list[int] = []

        for i, (start, bpm, shape, meter) in enumerate(points):
            if (
                not math.isfinite(start)
                or not math.isfinite(bpm)
                or bpm <= 0.0
                or shape not in (0, 1)
                or (i == 0 and start != 0.0)
                or (i + 1 < len(points) and points[i + 1][0] <= start)
            ):
                raise ValueError(f"Invalid RPP tempo point at index {i}: {(start, bpm, shape, meter)}")
            self.beats.append(self.qn(start) if i else 0.0)
            self.seconds.append(start)
            self.bpms.append(bpm)
            self.shapes.append(shape)
            self.meters.append(meter)
            slope = 0.0
            if shape == 0 and i + 1 < len(points):
                end_s, target_bpm = points[i + 1][0], points[i + 1][1]
                slope = (target_bpm - bpm) / (end_s - start)
            self.slopes.append(slope)

    def qn(self, seconds: float) -> float:
        i = max(0, bisect_right(self.seconds, seconds) - 1)
        dt = seconds - self.seconds[i]
        return self.beats[i] + dt * (self.bpms[i] + 0.5 * self.slopes[i] * dt) / 60.0

    def time(self, qn: float) -> float:
        i = max(0, bisect_right(self.beats, qn) - 1)
        area = 60.0 * (qn - self.beats[i])
        bpm = self.bpms[i]
        disc = max(0.0, bpm * bpm + 2.0 * area * self.slopes[i])
        return self.seconds[i] + 2.0 * area / (bpm + math.sqrt(disc))


@dataclass(slots=True)
class RppMidiItem:
    position_sec: float
    length_sec: float
    ppq: int
    events: list[tuple[int, bytes, bool]]  # (cumulative_tick_in_item_ppq, raw_midi_bytes, muted)
    muted: bool = False
    unframed_sysex: list[tuple[int, bytes]] = field(default_factory=list)


@dataclass(slots=True)
class ParsedRppMidi:
    clock: RppTempoMap
    tempo_points: list[tuple[float, float, int, int]]
    tracks: list[list[RppMidiItem]]
    parts_count: int
    muted_parts_count: int
    tempo_ramps: int
    end_qn: float


def parse_rpp_midi(rpp_path: str | Path) -> ParsedRppMidi:
    """Independently parse tempo map and inline <SOURCE MIDI> streams directly from an .rpp file."""
    path = Path(rpp_path)
    assert path.is_file(), f"RPP file not found: {path}"

    points: list[tuple[float, float, int, int]] = []
    initial: tuple[float, float, int, int] = (0.0, 120.0, 1, 4 | (4 << 16))
    tracks: list[list[RppMidiItem]] = []
    stack: list[str] = []
    parts_count = 0
    muted_parts_count = 0

    in_midi = False
    cur_pos: float | None = None
    cur_len: float | None = None
    cur_muted = False
    cur_events: list[tuple[int, bytes, bool]] = []
    cur_unframed_sysex: list[tuple[int, bytes]] = []
    cur_tick = 0
    cur_ppq = 0

    with path.open(encoding="utf-8-sig") as stream:
        first_line = next(stream, "")
        if not first_line.startswith("<REAPER_PROJECT "):
            raise ValueError("Invalid RPP header")
        stack.append("REAPER_PROJECT")
        for line in stream:
            if "\x00" in line:
                raise ValueError("NUL byte in RPP text")
            fields = line.split()
            if not fields:
                continue
            tag = fields[0]
            if not stack:
                raise ValueError("Trailing content after RPP root close")
            parent = stack[-1]

            if tag == "TEMPO" and parent == "REAPER_PROJECT":
                initial = (0.0, float(fields[1]), 1, int(fields[2]) | (int(fields[3]) << 16))
            elif tag == "PT" and parent == "TEMPOENVEX":
                points.append(
                    (
                        float(fields[1]),
                        float(fields[2]),
                        int(fields[3]),
                        int(fields[4]) if len(fields) > 4 else 0,
                    )
                )
            elif tag == "<TRACK" and parent == "REAPER_PROJECT":
                tracks.append([])
            elif tag == "<ITEM" and parent == "TRACK":
                cur_pos = None
                cur_len = None
                cur_muted = False
            elif parent == "ITEM" and tag == "POSITION":
                cur_pos = float(fields[1])
            elif parent == "ITEM" and tag == "LENGTH":
                cur_len = float(fields[1])
            elif parent == "ITEM" and tag == "MUTE":
                cur_muted = int(fields[1]) != 0
            elif tag == "<SOURCE" and parent == "ITEM":
                in_midi = len(fields) >= 2 and fields[1] == "MIDI"
                if in_midi:
                    parts_count += 1
                    if cur_muted:
                        muted_parts_count += 1
                    cur_events = []
                    cur_unframed_sysex = []
                    cur_tick = 0
                    cur_ppq = 0
            elif parent == "SOURCE" and in_midi:
                if tag == "HASDATA" and len(fields) >= 4 and fields[1] == "1" and fields[3] == "QN":
                    cur_ppq = int(fields[2])
                elif tag in ("E", "e", "Em", "em"):
                    cur_tick += int(fields[1])
                    msg = bytes.fromhex("".join(fields[2:]))
                    if len(msg) == 3 and (msg[0] >> 4) == 0xD and msg[2] == 0:
                        msg = msg[:2]
                    cur_events.append((cur_tick, msg, tag in ("Em", "em")))
                elif tag in ("<X", "<x"):
                    cur_tick += int(fields[1])
                    b64_line = next(stream, "").strip()
                    raw_sx = base64.b64decode(b64_line, validate=True)
                    # REAPER <X> SysEx payloads must carry full F0 ... F7 framing; never fabricate missing framing.
                    if len(raw_sx) >= 2 and raw_sx[0] == 0xF0 and raw_sx[-1] == 0xF7:
                        cur_events.append((cur_tick, raw_sx, False))
                    else:
                        cur_unframed_sysex.append((cur_tick, raw_sx))
                elif tag == ">":
                    if cur_ppq <= 0 or not cur_events or cur_events[-1][1] != b"\xb0\x7b\x00":
                        raise ValueError("Missing MIDI source terminator (b0 7b 00)")
                    cur_events.pop()
                    if cur_pos is None or cur_len is None:
                        raise ValueError("MIDI item missing POSITION or LENGTH")
                    tracks[-1].append(
                        RppMidiItem(
                            position_sec=cur_pos,
                            length_sec=cur_len,
                            ppq=cur_ppq,
                            events=cur_events,
                            muted=cur_muted,
                            unframed_sysex=cur_unframed_sysex,
                        )
                    )
                    in_midi = False

            if tag.startswith("<"):
                stack.append(tag[1:])
            elif tag == ">":
                stack.pop()

    if stack:
        raise ValueError(f"Truncated RPP; unclosed blocks: {stack}")

    if not points or points[0][0] > 0.0:
        points.insert(0, initial)
    clock = RppTempoMap(points)
    end_qn = 0.0
    for tr_items in tracks:
        for item in tr_items:
            end_qn = max(end_qn, clock.qn(item.position_sec + item.length_sec))

    return ParsedRppMidi(
        clock=clock,
        tempo_points=points,
        tracks=tracks,
        parts_count=parts_count,
        muted_parts_count=muted_parts_count,
        tempo_ramps=sum(1 for p in points[:-1] if p[2] == 0),
        end_qn=end_qn,
    )


def build_rpp_readback_midi(parsed_rpp: ParsedRppMidi, ppq: int = 960) -> mido.MidiFile:
    """Build an independent in-memory SMF Type 1 readback directly from parsed RPP inline MIDI streams."""
    smf = mido.MidiFile(ticks_per_beat=ppq)

    meta = smf.add_track()
    last_t = 0
    for sec, bpm, _, meter in parsed_rpp.tempo_points:
        tick = round(parsed_rpp.clock.qn(sec) * ppq)
        meta.append(mido.MetaMessage("set_tempo", tempo=max(1, round(60_000_000 / bpm)), time=max(0, tick - last_t)))
        if meter:
            meta.append(
                mido.MetaMessage(
                    "time_signature",
                    numerator=meter & 0xFFFF,
                    denominator=(meter >> 16) & 0xFFFF,
                    time=0,
                )
            )
        last_t = tick

    for tr_items in parsed_rpp.tracks:
        if not tr_items:
            continue
        mtrk = smf.add_track()
        abs_evs: list[tuple[int, int, bytes]] = []
        seq = 0
        for item in tr_items:
            if item.muted:
                continue
            start_qn = parsed_rpp.clock.qn(item.position_sec)
            for ev_tick, msg, ev_muted in item.events:
                if ev_muted:
                    continue
                when_qn = start_qn + ev_tick / item.ppq
                abs_evs.append((max(0, round(when_qn * ppq)), seq, msg))
                seq += 1
        last_t = 0
        for tick, _, msg in sorted(abs_evs, key=lambda e: (e[0], e[1])):
            mtrk.append(mido.Message.from_bytes(msg, time=max(0, tick - last_t)))
            last_t = tick

    return smf


def export_rpp_readback_midi(parsed_rpp: ParsedRppMidi, out_mid: str | Path, ppq: int = 960) -> Path:
    """Write an independent SMF Type 1 readback directly from parsed RPP inline MIDI streams."""
    dst = Path(out_mid).resolve()
    dst.parent.mkdir(parents=True, exist_ok=True)
    smf = build_rpp_readback_midi(parsed_rpp, ppq=ppq)
    smf.save(str(dst))
    return dst


def measure_tempo_timeline_error(
    reference_mid: str | Path | None,
    clock: RppTempoMap,
    end_qn: float = 0.0,
    pass_ms: float = 2.0,
    warn_ms: float = 5.0,
) -> dict[str, Any]:
    """Analytically measure maximum absolute timeline drift (ms) between RPP tempo map and reference SMF."""
    unverified: dict[str, Any] = {
        "status": "UNVERIFIED",
        "equivalent": None,
        "max_abs_ms": None,
        "peak_qn": None,
        "end_qn": round(end_qn, 6) if end_qn else 0.0,
        "pass_threshold_ms": pass_ms,
        "warn_threshold_ms": warn_ms,
    }
    if not reference_mid:
        return dict(unverified, reason="no_reference")
    ref_p = Path(reference_mid)
    if not ref_p.is_file():
        return dict(unverified, reason="reference_not_found")

    mid = mido.MidiFile(str(ref_p))
    if mid.type == 2 or mid.ticks_per_beat <= 0:
        return dict(unverified, reason="no_shared_ppq")

    tempos: dict[int, int] = {}
    count = 0
    for track in mid.tracks:
        tick = 0
        for msg in track:
            tick += msg.time
            if msg.type == "set_tempo":
                if msg.tempo <= 0 or (tick in tempos and tempos[tick] != msg.tempo):
                    return dict(unverified, reason="ambiguous_tempo")
                tempos[tick] = int(msg.tempo)
                count += 1
        end_qn = max(end_qn, tick / mid.ticks_per_beat)

    if end_qn <= 0.0 or not tempos:
        return dict(unverified, reason="no_span_or_tempo")

    tempos.setdefault(0, 500_000)
    changes = {t / mid.ticks_per_beat: us / 1e6 for t, us in tempos.items()}
    boundaries = sorted(set(changes.keys()) | {q for q in clock.beats if q < end_qn} | {end_qn})

    elapsed = 0.0
    peak_sec = 0.0
    peak_qn = 0.0
    period = 0.5
    for lo, hi in zip(boundaries, boundaries[1:]):
        if hi <= lo:
            continue
        period = changes.get(lo, period)
        idx = max(0, bisect_right(clock.beats, lo) - 1)
        slope = clock.slopes[idx]
        probes = [hi]
        # On a linear-in-time BPM ramp, |t_rpp(q) - t_ref(q)| can peak inside (lo, hi)
        # where instantaneous BPM(q) == 60 / period.
        if abs(slope) > 1e-12:
            q_ext = clock.beats[idx] + ((60.0 / period) ** 2 - clock.bpms[idx] ** 2) / (120.0 * slope)
            if lo < q_ext < hi:
                probes.append(q_ext)
        for q in probes:
            delta = abs(clock.time(q) - (elapsed + (q - lo) * period))
            if delta > peak_sec:
                peak_sec = delta
                peak_qn = q
        elapsed += (hi - lo) * period

    max_abs_ms = round(peak_sec * 1000.0, 6)
    if max_abs_ms <= pass_ms:
        status = "PASS"
    elif max_abs_ms <= warn_ms:
        status = "WARN"
    else:
        status = "FAIL"

    return {
        "status": status,
        "equivalent": max_abs_ms <= pass_ms,
        "max_abs_ms": max_abs_ms,
        "peak_qn": round(peak_qn, 6),
        "end_qn": round(end_qn, 6),
        "reference_ppq": mid.ticks_per_beat,
        "reference_tempo_events": count,
        "rpp_tempo_points": len(clock.beats),
        "rpp_tempo_ramps": sum(1 for s in clock.shapes[:-1] if s == 0),
        "pass_threshold_ms": pass_ms,
        "warn_threshold_ms": warn_ms,
    }


def _match_raw_note_events(
    expected_evs: list[tuple[float, int]],
    observed_evs: list[tuple[float, int]],
    tick_tol: float,
) -> tuple[int, int, int, float]:
    """Match (tick, vel_or_rvel) events 1-to-1; prioritizes exact in-tolerance matches so a single trimmed
    note_off crossing another note_off cannot falsely cascade into unrelated notes.

    Returns (matched, timing_err, value_err, max_delta).
    """
    exp_s = sorted(expected_evs, key=lambda x: (x[0], x[1]))
    obs_s = sorted(observed_evs, key=lambda x: (x[0], x[1]))
    used_exp = [False] * len(exp_s)
    used_obs = [False] * len(obs_s)

    matched = 0
    timing_err = 0
    val_err = 0
    max_delta = 0.0

    # Pass 1: exact value & in-tolerance tick match (nearest observed event)
    for ei, (et, ev) in enumerate(exp_s):
        best_oi = -1
        best_d = float("inf")
        for oi, (ot, ov) in enumerate(obs_s):
            if used_obs[oi] or ov != ev:
                continue
            d = abs(ot - et)
            if d <= tick_tol and d < best_d:
                best_d = d
                best_oi = oi
        if best_oi >= 0:
            used_exp[ei] = True
            used_obs[best_oi] = True
            matched += 1
            max_delta = max(max_delta, best_d)

    # Pass 2: remaining events matched by same value first (e.g. a single trimmed note_off), then chronologically
    rem_exp = [ei for ei, u in enumerate(used_exp) if not u]
    rem_obs = [oi for oi, u in enumerate(used_obs) if not u]

    for ei in list(rem_exp):
        et, ev = exp_s[ei]
        same_val = [oi for oi in rem_obs if obs_s[oi][1] == ev]
        if same_val:
            oi = min(same_val, key=lambda idx: abs(obs_s[idx][0] - et))
            rem_exp.remove(ei)
            rem_obs.remove(oi)
            d = abs(obs_s[oi][0] - et)
            max_delta = max(max_delta, d)
            if d > tick_tol:
                timing_err += 1
            else:
                matched += 1

    for ei, oi in zip(rem_exp, rem_obs):
        et, ev = exp_s[ei]
        ot, ov = obs_s[oi]
        d = abs(ot - et)
        max_delta = max(max_delta, d)
        if ev != ov:
            val_err += 1
        if d > tick_tol:
            timing_err += 1
        if ev == ov and d <= tick_tol:
            matched += 1

    return matched, timing_err, val_err, max_delta


def audit_cpr_vs_rpp(
    project: ProjectIR,
    rpp_path: str | Path,
    tick_tolerance: float = 1.0,
) -> dict[str, Any]:
    """Directly compare parsed CPR ProjectIR events against raw inline RPP <SOURCE MIDI> streams.

    Handles both non-overlapping and true overlapping same-pitch notes, verifies exact onset
    velocity and release velocity, detects any overlap truncation, and checks CC/PB/PC/AT/SysEx.
    """
    parsed = parse_rpp_midi(rpp_path)
    ppq = project.ppq
    clock = parsed.clock
    resolutions = {item.ppq for tr in parsed.tracks for item in tr}

    result: dict[str, Any] = {
        "status": "PASS",
        "source_ppq": ppq,
        "rpp_ppq": next(iter(resolutions)) if len(resolutions) == 1 else None,
        "source_notes": 0,
        "rpp_notes": 0,
        "muted_notes": 0,
        "rpp_muted_notes": 0,
        "compared_notes": 0,
        "source_overlaps": 0,
        "preserved_overlaps": 0,
        "trimmed_overlaps": 0,
        "max_trim_ticks": 0.0,
        "velocity_mismatches": 0,
        "release_velocity_mismatches": 0,
        "timing_mismatches": 0,
        "unmatched_notes": 0,
        "unpaired_events": 0,
        "max_start_tick_delta": 0.0,
        "max_end_tick_delta": 0.0,
        "cc_mismatches": 0,
        "pitch_bend_mismatches": 0,
        "program_change_mismatches": 0,
        "aftertouch_mismatches": 0,
        "sysex_mismatches": 0,
        "unframed_sysex": 0,
        "muted_sysex_events": 0,
        "unrepresentable_muted_sysex": 0,
        "sample_diffs": [],
    }

    if len(project.tracks) != len(parsed.tracks) or any(
        len(t.midi_parts) != len(items) for t, items in zip(project.tracks, parsed.tracks)
    ):
        result["status"] = "FAIL"
        result["reason"] = "part_mapping_mismatch"
        return result

    def _add_diff(entry: dict[str, Any]) -> None:
        if len(result["sample_diffs"]) < 20:
            result["sample_diffs"].append(entry)

    for tr_idx, (track, items) in enumerate(zip(project.tracks, parsed.tracks)):
        for part_idx, (part, item) in enumerate(zip(track.midi_parts, items)):
            if item.muted != part.muted:
                result["status"] = "FAIL"
                result["reason"] = "part_mute_mismatch"
                _add_diff({"track": tr_idx, "part": part_idx, "expected_muted": part.muted, "rpp_muted": item.muted})
                return result

            origin_tick = clock.qn(item.position_sec) * ppq
            half_rpp_tick = 0.5 * ppq / item.ppq

            exp_notes_by_kp: dict[tuple[int, int, bool], list[Any]] = defaultdict(list)
            exp_ons_by_kp: dict[tuple[int, int, bool], list[tuple[float, int]]] = defaultdict(list)
            exp_offs_by_kp: dict[tuple[int, int, bool], list[tuple[float, int]]] = defaultdict(list)

            for n in part.notes:
                if n.velocity <= 0:
                    continue
                is_m = bool(n.muted)
                if is_m:
                    result["muted_notes"] += 1
                kp = (n.channel & 0x0F, n.pitch & 0x7F, is_m)
                exp_notes_by_kp[kp].append(n)
                exp_ons_by_kp[kp].append((n.start_tick, n.velocity & 0x7F))
                # Zero-duration notes are clamped to +1 RPP tick to prevent stuck notes
                exp_end = n.start_tick + max(n.duration_ticks, ppq / item.ppq if n.duration_ticks <= 0 else 0.0)
                exp_offs_by_kp[kp].append((exp_end, n.release_velocity & 0x7F))
                result["source_notes"] += 1

            obs_ons_by_kp: dict[tuple[int, int, bool], list[tuple[float, int]]] = defaultdict(list)
            obs_offs_by_kp: dict[tuple[int, int, bool], list[tuple[float, int]]] = defaultdict(list)
            obs_ccs: list[tuple[int, int, int, bool, float]] = []
            obs_pbs: list[tuple[int, int, bool, float]] = []
            obs_pcs: list[tuple[int, int, bool, float]] = []
            obs_ats: list[tuple[int, int | None, int, bool, float]] = []
            obs_sxs: list[tuple[bytes, float]] = []

            balance: dict[tuple[int, int, bool], int] = defaultdict(int)
            for ev_tick, msg, ev_muted in item.events:
                if not msg:
                    continue
                when = origin_tick + ev_tick * ppq / item.ppq
                status = msg[0]
                if status == 0xF0:
                    raw_body = msg[1:-1] if msg.endswith(b"\xf7") else msg[1:]
                    obs_sxs.append((raw_body, when))
                    continue
                kind = status >> 4
                ch = status & 0x0F
                if kind == 0x9 and len(msg) >= 3 and msg[2] > 0:
                    kp = (ch, msg[1] & 0x7F, ev_muted)
                    balance[kp] += 1
                    obs_ons_by_kp[kp].append((when, msg[2] & 0x7F))
                    result["rpp_notes"] += 1
                    if ev_muted:
                        result["rpp_muted_notes"] += 1
                elif (kind == 0x8 and len(msg) >= 3) or (kind == 0x9 and len(msg) >= 3 and msg[2] == 0):
                    kp = (ch, msg[1] & 0x7F, ev_muted)
                    if balance[kp] > 0:
                        balance[kp] -= 1
                    else:
                        result["unpaired_events"] += 1
                        _add_diff({"track": tr_idx, "part": part_idx, "type": "orphan_note_off", "key": list(kp), "tick": round(when, 3)})
                    obs_offs_by_kp[kp].append((when, msg[2] & 0x7F))
                elif kind == 0xB and len(msg) >= 3:
                    obs_ccs.append((ch, msg[1] & 0x7F, msg[2] & 0x7F, ev_muted, when))
                elif kind == 0xE and len(msg) >= 3:
                    pb_val = (((msg[2] & 0x7F) << 7) | (msg[1] & 0x7F)) - 8192
                    obs_pbs.append((ch, pb_val, ev_muted, when))
                elif kind == 0xC and len(msg) >= 2:
                    obs_pcs.append((ch, msg[1] & 0x7F, ev_muted, when))
                elif kind == 0xD and len(msg) >= 2:
                    obs_ats.append((ch, None, msg[1] & 0x7F, ev_muted, when))
                elif kind == 0xA and len(msg) >= 3:
                    obs_ats.append((ch, msg[1] & 0x7F, msg[2] & 0x7F, ev_muted, when))

            for kp, rem in balance.items():
                if rem > 0:
                    result["unpaired_events"] += rem
                    _add_diff({"track": tr_idx, "part": part_idx, "type": "unclosed_note_on", "key": list(kp), "count": rem})

            all_kps = set(exp_ons_by_kp.keys()) | set(obs_ons_by_kp.keys()) | set(obs_offs_by_kp.keys())
            for kp in sorted(all_kps):
                exp_ons = exp_ons_by_kp.get(kp, [])
                exp_offs = exp_offs_by_kp.get(kp, [])
                obs_ons = obs_ons_by_kp.get(kp, [])
                obs_offs = obs_offs_by_kp.get(kp, [])

                if len(exp_ons) != len(obs_ons) or len(exp_offs) != len(obs_offs):
                    diff_cnt = max(abs(len(exp_ons) - len(obs_ons)), abs(len(exp_offs) - len(obs_offs)))
                    result["unmatched_notes"] += diff_cnt
                    _add_diff(
                        {
                            "track": tr_idx,
                            "part": part_idx,
                            "type": "note_count_mismatch",
                            "key": list(kp),
                            "expected": len(exp_ons),
                            "observed_on": len(obs_ons),
                            "observed_off": len(obs_offs),
                        }
                    )
                    continue

                # Check source overlaps and classify each as preserved vs trimmed
                src_sorted = sorted(exp_notes_by_kp.get(kp, []), key=lambda n: (n.start_tick, n.duration_ticks))
                obs_off_ticks = sorted(t for t, _ in obs_offs)
                for i in range(len(src_sorted) - 1):
                    a = src_sorted[i]
                    b = src_sorted[i + 1]
                    a_end = a.start_tick + a.duration_ticks
                    if a_end > b.start_tick + half_rpp_tick + 1e-6:
                        result["source_overlaps"] += 1
                        # Check whether an observed note_off exists at original a_end or was pulled back to b.start_tick
                        has_orig_off = any(abs(ot - a_end) <= tick_tolerance for ot in obs_off_ticks)
                        if has_orig_off:
                            result["preserved_overlaps"] += 1
                        else:
                            lost = a_end - b.start_tick
                            has_trimmed_off = any(abs(ot - b.start_tick) <= tick_tolerance for ot in obs_off_ticks)
                            if has_trimmed_off and lost > half_rpp_tick + 1e-6:
                                result["trimmed_overlaps"] += 1
                                result["max_trim_ticks"] = max(result["max_trim_ticks"], lost)
                                _add_diff(
                                    {
                                        "track": tr_idx,
                                        "part": part_idx,
                                        "type": "trimmed_overlap",
                                        "key": list(kp),
                                        "orig_end": round(a_end, 3),
                                        "trimmed_to": round(b.start_tick, 3),
                                        "lost_ticks": round(lost, 3),
                                    }
                                )

                # Match Note-On events (start tick + onset velocity)
                _, on_t_err, on_v_err, on_max = _match_raw_note_events(exp_ons, obs_ons, tick_tolerance)
                result["max_start_tick_delta"] = max(result["max_start_tick_delta"], on_max)
                result["velocity_mismatches"] += on_v_err
                result["timing_mismatches"] += on_t_err

                # Match Note-Off events (end tick + release velocity)
                _, off_t_err, off_rv_err, off_max = _match_raw_note_events(exp_offs, obs_offs, tick_tolerance)
                result["max_end_tick_delta"] = max(result["max_end_tick_delta"], off_max)
                result["release_velocity_mismatches"] += off_rv_err
                # Do not double-count explicitly attributed overlap trims as generic timing mismatches
                # when caller explicitly ran legacy trim mode; trimmed_overlaps still downgrades status.
                result["timing_mismatches"] += off_t_err
                result["compared_notes"] += len(exp_ons)

                if on_v_err or off_rv_err or on_t_err or off_t_err:
                    _add_diff(
                        {
                            "track": tr_idx,
                            "part": part_idx,
                            "type": "note_event_diff",
                            "key": list(kp),
                            "on_timing_err": on_t_err,
                            "off_timing_err": off_t_err,
                            "vel_err": on_v_err,
                            "rvel_err": off_rv_err,
                        }
                    )

            # Check non-note MIDI events (CC, PB, PC, AT, SysEx)
            def _check_channel_events(
                exp_list: list[tuple[Any, ...]],
                obs_list: list[tuple[Any, ...]],
            ) -> int:
                exp_g: dict[tuple[Any, ...], list[float]] = defaultdict(list)
                obs_g: dict[tuple[Any, ...], list[float]] = defaultdict(list)
                for row in exp_list:
                    exp_g[row[:-1]].append(row[-1])
                for row in obs_list:
                    obs_g[row[:-1]].append(row[-1])
                errs = 0
                for k in set(exp_g.keys()) | set(obs_g.keys()):
                    el = sorted(exp_g.get(k, []))
                    ol = sorted(obs_g.get(k, []))
                    if len(el) != len(ol):
                        errs += abs(len(el) - len(ol))
                    for et, ot in zip(el, ol):
                        if abs(ot - et) > tick_tolerance:
                            errs += 1
                return errs

            exp_ccs = [(c.channel & 0x0F, c.controller & 0x7F, c.value & 0x7F, bool(c.muted), c.tick) for c in part.ccs]
            exp_pbs = [(pb.channel & 0x0F, max(-8192, min(8191, pb.value)), bool(pb.muted), pb.tick) for pb in part.pitch_bends]
            exp_pcs = [(pc.channel & 0x0F, pc.program & 0x7F, bool(pc.muted), pc.tick) for pc in part.program_changes]
            exp_ats = [
                (at.channel & 0x0F, (at.pitch & 0x7F) if at.pitch is not None else None, at.value & 0x7F, bool(at.muted), at.tick)
                for at in part.aftertouches
            ]
            if item.unframed_sysex:
                for u_tick, u_raw in item.unframed_sysex:
                    result["unframed_sysex"] += 1
                    result["sysex_mismatches"] += 1
                    _add_diff(
                        {
                            "track": tr_idx,
                            "part": part_idx,
                            "type": "unframed_sysex",
                            "tick": round(origin_tick + u_tick * ppq / item.ppq, 3),
                            "hex": u_raw.hex(),
                        }
                    )

            exp_sxs: list[tuple[bytes, float]] = []
            for sx in part.sysex_events:
                if not sx.data:
                    continue
                body = sx.data[1:] if sx.data.startswith(b"\xf0") else sx.data
                body = body[:-1] if body.endswith(b"\xf7") else body
                if not body:
                    continue
                if sx.muted:
                    result["muted_sysex_events"] += 1
                    result["unrepresentable_muted_sysex"] += 1
                    _add_diff(
                        {
                            "track": tr_idx,
                            "part": part_idx,
                            "type": "unrepresentable_muted_sysex",
                            "tick": round(sx.tick, 3),
                            "hex": (b"\xf0" + body + b"\xf7").hex(),
                        }
                    )
                    continue
                exp_sxs.append((body, sx.tick))

            result["cc_mismatches"] += _check_channel_events(exp_ccs, obs_ccs)
            result["pitch_bend_mismatches"] += _check_channel_events(exp_pbs, obs_pbs)
            result["program_change_mismatches"] += _check_channel_events(exp_pcs, obs_pcs)
            result["aftertouch_mismatches"] += _check_channel_events(exp_ats, obs_ats)
            result["sysex_mismatches"] += _check_channel_events(exp_sxs, obs_sxs)

    for k in ("max_start_tick_delta", "max_end_tick_delta", "max_trim_ticks"):
        result[k] = round(float(result[k]), 6)

    hard_fail = (
        result["source_notes"] != result["rpp_notes"]
        or result["unmatched_notes"] > 0
        or result["unpaired_events"] > 0
        or result["velocity_mismatches"] > 0
        or result["release_velocity_mismatches"] > 0
        or result["cc_mismatches"] > 0
        or result["pitch_bend_mismatches"] > 0
        or result["program_change_mismatches"] > 0
        or result["aftertouch_mismatches"] > 0
        or result["sysex_mismatches"] > 0
        or (result["timing_mismatches"] > 0 and result["trimmed_overlaps"] == 0)
        or (result["timing_mismatches"] > result["trimmed_overlaps"])
    )
    if hard_fail:
        result["status"] = "FAIL"
    elif result["trimmed_overlaps"] > 0 or result["unrepresentable_muted_sysex"] > 0:
        result["status"] = "WARN"
        if result["unrepresentable_muted_sysex"] > 0:
            result["reason"] = "muted_sysex_unrepresentable_in_rpp"
    else:
        result["status"] = "PASS"
    return result


def decode_reaper_raw_midi_events(b64_payload: str) -> list[tuple[int, int, bytes]]:
    """Decode base64-encoded REAPER MIDI_GetAllEvts packed stream into (abs_ppq_tick, flags, msg_bytes)."""
    raw = base64.b64decode(b64_payload) if b64_payload else b""
    pos = 0
    tick = 0
    out: list[tuple[int, int, bytes]] = []
    while pos + 9 <= len(raw):
        offset, flags, msglen = struct.unpack_from("<iBi", raw, pos)
        pos += 9
        if msglen < 0 or pos + msglen > len(raw):
            raise ValueError("Corrupt REAPER MIDI_GetAllEvts buffer")
        msg = raw[pos : pos + msglen]
        pos += msglen
        tick += offset
        if msg:
            out.append((tick, flags, msg))
    return out


def audit_rpp_vs_reaper_host(
    rpp_path: str | Path,
    host_audit: dict[str, Any],
) -> dict[str, Any]:
    """Compare RPP inline <SOURCE MIDI> streams directly against REAPER host live MIDI_GetAllEvts readback."""
    parsed = parse_rpp_midi(rpp_path)
    host_tracks = host_audit.get("tracks") or []

    report: dict[str, Any] = {
        "status": "PASS",
        "tracks_rpp": len(parsed.tracks),
        "tracks_host": len(host_tracks),
        "takes_checked": 0,
        "total_events_rpp": 0,
        "total_events_host": 0,
        "event_mismatches": 0,
        "release_velocity_mismatches": 0,
        "offline_plugins": [],
        "sample_diffs": [],
    }

    if len(parsed.tracks) != len(host_tracks):
        report["status"] = "FAIL"
        report["reason"] = "track_count_mismatch"
        return report

    for tr_idx, (rpp_items, htr) in enumerate(zip(parsed.tracks, host_tracks)):
        for fxd in htr.get("fx_details") or []:
            if fxd.get("offline"):
                report["offline_plugins"].append({"track": tr_idx, "name": fxd.get("name", "")})

        host_takes = htr.get("midi_takes")
        if host_takes is None:
            # Older audit JSON without raw MIDI_GetAllEvts dump: fall back to note count check
            rpp_note_cnt = sum(
                1 for item in rpp_items for _, m, _ in item.events if len(m) >= 3 and (m[0] >> 4) == 0x9 and m[2] > 0
            )
            host_note_cnt = int(htr.get("midi_note_count", 0))
            if rpp_note_cnt != host_note_cnt:
                report["event_mismatches"] += abs(rpp_note_cnt - host_note_cnt)
            continue

        if len(rpp_items) != len(host_takes):
            report["status"] = "FAIL"
            report["reason"] = "midi_take_count_mismatch"
            return report

        for take_idx, (item, htake) in enumerate(zip(rpp_items, host_takes)):
            report["takes_checked"] += 1
            rpp_stream = [(t, m, ev_m) for t, m, ev_m in item.events]
            raw_host = decode_reaper_raw_midi_events(htake.get("raw_events_b64", ""))
            # Drop REAPER's trailing All-Notes-Off source terminator if present
            if raw_host and raw_host[-1][2] == b"\xb0\x7b\x00":
                raw_host.pop()
            # Normalize Channel Pressure 3-byte padding (0xDn val 00 -> 0xDn val) and preserve REAPER mute flag (bit 1)
            host_stream: list[tuple[int, bytes, bool]] = []
            for t, flags, m in raw_host:
                if len(m) == 3 and (m[0] >> 4) == 0xD and m[2] == 0:
                    m = m[:2]
                host_stream.append((t, m, bool(flags & 2)))

            report["total_events_rpp"] += len(rpp_stream)
            report["total_events_host"] += len(host_stream)

            c_rpp = Counter(rpp_stream)
            c_host = Counter(host_stream)
            if c_rpp != c_host:
                missing = c_rpp - c_host
                extra = c_host - c_rpp
                report["event_mismatches"] += sum(missing.values()) + sum(extra.values())
                # Specifically detect release-velocity alteration by REAPER
                for (t, m, ev_m), cnt in missing.items():
                    if len(m) >= 3 and (m[0] >> 4) == 0x8:
                        if any(
                            et == t and em_m == ev_m and len(em) >= 3 and em[0] == m[0] and em[1] == m[1] and em[2] != m[2]
                            for (et, em, em_m) in extra
                        ):
                            report["release_velocity_mismatches"] += cnt
                if len(report["sample_diffs"]) < 10:
                    report["sample_diffs"].append(
                        {
                            "track": tr_idx,
                            "take": take_idx,
                            "missing_in_host": [(t, m.hex(), ev_m) for (t, m, ev_m) in list(missing.elements())[:5]],
                            "extra_in_host": [(t, m.hex(), ev_m) for (t, m, ev_m) in list(extra.elements())[:5]],
                        }
                    )

    if report["event_mismatches"] > 0 or report["release_velocity_mismatches"] > 0:
        report["status"] = "FAIL"
    elif report["offline_plugins"]:
        report["status"] = "WARN"
    return report


def _unquote_rpp_value(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'", "`"):
        return s[1:-1]
    return s


def _read_wav_duration_sec(path: Path) -> float | None:
    """Read WAV duration (PCM, IEEE float, or extensible) from RIFF chunks without loading sample data."""
    try:
        with path.open("rb") as fh:
            hdr = fh.read(12)
            if len(hdr) < 12 or hdr[:4] not in (b"RIFF", b"RF64") or hdr[8:12] != b"WAVE":
                return None
            sr = ch = bps = 0
            data_sz = 0
            ds64_data_sz = 0
            while True:
                chdr = fh.read(8)
                if len(chdr) < 8:
                    break
                cid = chdr[:4]
                csz = struct.unpack_from("<I", chdr, 4)[0]
                if cid == b"ds64" and csz >= 24:
                    body = fh.read(csz)
                    if len(body) >= 16:
                        ds64_data_sz = struct.unpack_from("<Q", body, 8)[0]
                elif cid == b"fmt " and csz >= 16:
                    body = fh.read(csz)
                    if len(body) >= 16:
                        _, ch, sr, _, _, bps = struct.unpack_from("<HHIIHH", body, 0)
                elif cid == b"data":
                    data_sz = ds64_data_sz if (csz == 0xFFFFFFFF and ds64_data_sz > 0) else csz
                    if sr and ch and bps:
                        break
                    fh.seek(data_sz, 1)
                else:
                    fh.seek(csz, 1)
                if csz & 1:
                    fh.seek(1, 1)
            if sr > 0 and ch > 0 and bps > 0 and data_sz > 0:
                bytes_per_frame = ch * (bps // 8)
                if bytes_per_frame > 0:
                    return (data_sz / bytes_per_frame) / sr
    except OSError:
        return None
    return None


def audit_rpp_audio_bounds(
    rpp_path: str | Path,
    project: ProjectIR | None = None,
    *,
    end_tolerance_sec: float = 0.05,
) -> dict[str, Any]:
    """Independently audit every non-MIDI audio <ITEM> in an .rpp file against actual source durations."""
    path = Path(rpp_path)
    assert path.is_file(), f"RPP file not found: {path}"
    rpp_dir = path.parent

    # Optional fallback clip durations from ProjectIR (by full path and lowercase basename)
    ir_dur_by_path: dict[str, float] = {}
    ir_dur_by_name: dict[str, float] = {}
    proj_dir: Path | None = None
    expected_audio_items: int | None = None
    if project is not None:
        if project.source_path:
            p_src = Path(project.source_path)
            if p_src.parent.is_dir():
                proj_dir = p_src.parent
        expected_audio_items = sum(len(tr.audio_events) for tr in project.tracks)
        for tr in project.tracks:
            for ev in tr.audio_events:
                c = ev.clip
                if c is not None and c.total_frames > 0 and c.sample_rate > 0:
                    dur = c.total_frames / c.sample_rate
                    if c.file_path:
                        ir_dur_by_path[c.file_path.replace("\\", "/").lower()] = dur
                        ir_dur_by_name[Path(c.file_path).name.lower()] = dur

    wav_cache: dict[str, float | None] = {}
    stack: list[str] = []
    track_idx = 0
    track_name = ""
    item_idx = 0
    in_audio_source = False

    cur_pos = 0.0
    cur_len = 0.0
    cur_soffs = 0.0
    cur_playrate = 1.0
    cur_loop = False
    cur_name = ""
    cur_file = ""

    total_audio_items = 0
    checked_disk = 0
    checked_ir = 0
    unchecked = 0
    oob_soffs = 0
    oob_end = 0
    sample_issues: list[dict[str, Any]] = []

    with path.open(encoding="utf-8-sig") as stream:
        for line in stream:
            stripped = line.strip()
            if not stripped:
                continue
            fields = stripped.split()
            tag = fields[0]
            parent = stack[-1] if stack else ""

            if tag == "<TRACK" and parent == "REAPER_PROJECT":
                track_idx += 1
                track_name = ""
                item_idx = 0
            elif parent == "TRACK" and tag == "NAME":
                track_name = _unquote_rpp_value(stripped[len("NAME") :])
            elif tag == "<ITEM" and parent == "TRACK":
                item_idx += 1
                cur_pos = 0.0
                cur_len = 0.0
                cur_soffs = 0.0
                cur_playrate = 1.0
                cur_loop = False
                cur_name = ""
                cur_file = ""
                in_audio_source = False
            elif parent == "ITEM":
                if tag == "POSITION" and len(fields) >= 2:
                    cur_pos = float(fields[1])
                elif tag == "LENGTH" and len(fields) >= 2:
                    cur_len = float(fields[1])
                elif tag == "SOFFS" and len(fields) >= 2:
                    cur_soffs = float(fields[1])
                elif tag == "PLAYRATE" and len(fields) >= 2:
                    cur_playrate = float(fields[1])
                elif tag == "LOOP" and len(fields) >= 2:
                    cur_loop = int(fields[1]) != 0
                elif tag == "NAME":
                    cur_name = _unquote_rpp_value(stripped[len("NAME") :])
                elif tag == "<SOURCE" and len(fields) >= 2 and fields[1] != "MIDI":
                    in_audio_source = True
            elif parent == "SOURCE" and in_audio_source:
                if tag == "FILE":
                    cur_file = _unquote_rpp_value(stripped[len("FILE") :])
                elif tag == ">":
                    total_audio_items += 1
                    src_dur: float | None = None
                    src_basis = "none"
                    if cur_file:
                        cands: list[Path] = []
                        fp = Path(cur_file)
                        if fp.is_absolute():
                            cands.append(fp)
                        else:
                            cands.append(rpp_dir / fp)
                            if proj_dir is not None:
                                cands.append(proj_dir / fp)
                                cands.append(proj_dir / "Audio" / fp.name)
                        for cand in cands:
                            key = str(cand).lower()
                            if key not in wav_cache:
                                wav_cache[key] = _read_wav_duration_sec(cand) if cand.is_file() else None
                            if wav_cache[key] is not None:
                                src_dur = wav_cache[key]
                                src_basis = "disk"
                                break
                        if src_dur is None:
                            norm = cur_file.replace("\\", "/").lower()
                            src_dur = ir_dur_by_path.get(norm) or ir_dur_by_name.get(Path(cur_file).name.lower())
                            if src_dur is not None:
                                src_basis = "ir"

                    if src_dur is None or src_dur <= 0.0:
                        unchecked += 1
                    else:
                        if src_basis == "disk":
                            checked_disk += 1
                        else:
                            checked_ir += 1
                        src_end = cur_soffs + cur_len * cur_playrate
                        issue_kind: str | None = None
                        if cur_soffs < -1e-4:
                            oob_soffs += 1
                            issue_kind = "negative_soffs"
                        elif cur_soffs >= src_dur - 1e-4:
                            oob_soffs += 1
                            issue_kind = "soffs_past_eof"
                        elif not cur_loop and src_end > src_dur + end_tolerance_sec:
                            oob_end += 1
                            issue_kind = "read_past_eof"
                        if issue_kind is not None and len(sample_issues) < 20:
                            sample_issues.append(
                                {
                                    "kind": issue_kind,
                                    "track": track_idx,
                                    "track_name": track_name,
                                    "item": item_idx,
                                    "name": cur_name,
                                    "file": cur_file,
                                    "position_sec": round(cur_pos, 6),
                                    "length_sec": round(cur_len, 6),
                                    "soffs_sec": round(cur_soffs, 6),
                                    "playrate": round(cur_playrate, 6),
                                    "src_end_sec": round(src_end, 6),
                                    "source_duration_sec": round(src_dur, 6),
                                    "basis": src_basis,
                                }
                            )
                    in_audio_source = False

            if tag.startswith("<"):
                stack.append(tag[1:])
            elif tag == ">":
                if stack:
                    stack.pop()

    count_mismatch = (
        abs(total_audio_items - expected_audio_items)
        if expected_audio_items is not None
        else 0
    )
    status = "FAIL" if (oob_soffs > 0 or oob_end > 0 or count_mismatch > 0) else "PASS"
    return {
        "status": status,
        "total_audio_items": total_audio_items,
        "expected_audio_items": expected_audio_items,
        "count_mismatch": count_mismatch,
        "checked_disk": checked_disk,
        "checked_ir": checked_ir,
        "unchecked": unchecked,
        "oob_soffs": oob_soffs,
        "oob_end": oob_end,
        "sample_issues": sample_issues,
    }


def verify_rpp_pipeline(
    project: ProjectIR,
    rpp_path: str | Path,
    *,
    reference_mid: str | Path | None = None,
    reference_kind: str = "unknown",
    host_audit: dict[str, Any] | None = None,
    tempo_pass_ms: float = 2.0,
    tempo_warn_ms: float = 5.0,
    tick_tolerance: float = 1.0,
) -> dict[str, Any]:
    """Run the complete independent 3-stage verification chain for a converted project."""
    if reference_kind not in REFERENCE_KINDS:
        raise ValueError(f"Unsupported reference_kind={reference_kind!r}; expected one of {REFERENCE_KINDS}")

    from cubase2reaper.verify.midi_diff import compare_midi, report_to_dict

    parsed = parse_rpp_midi(rpp_path)
    cpr_vs_rpp = audit_cpr_vs_rpp(project, rpp_path, tick_tolerance=tick_tolerance)
    audio_bounds = audit_rpp_audio_bounds(rpp_path, project=project)
    tempo_timeline = measure_tempo_timeline_error(
        reference_mid,
        parsed.clock,
        end_qn=parsed.end_qn,
        pass_ms=tempo_pass_ms,
        warn_ms=tempo_warn_ms,
    )

    host_check: dict[str, Any] | None = None
    if host_audit is not None:
        host_check = audit_rpp_vs_reaper_host(rpp_path, host_audit)

    ref_check: dict[str, Any] | None = None
    if reference_mid is not None and Path(reference_mid).is_file():
        readback_smf = build_rpp_readback_midi(parsed, ppq=960)
        ref_rep = compare_midi(
            reference_mid,
            readback_smf,
            target_ppq=project.ppq,
            tick_tolerance=int(math.ceil(tick_tolerance)),
            reference_kind=reference_kind,
            tempo_tol_ms=tempo_pass_ms,
            tempo_max_abs_ms_override=tempo_timeline.get("max_abs_ms"),
        )
        ref_check = report_to_dict(ref_rep)

    reference_reliable: bool | None = (
        True
        if reference_kind == "cubase_same_version"
        else (False if reference_kind in ("vendor_demo", "historical") else None)
    )

    # Converter verdict: strictly governed by direct CPR <-> RPP, audio bounds, and RPP <-> REAPER host checks
    converter_statuses = [cpr_vs_rpp["status"], audio_bounds["status"]]
    if host_check is not None:
        converter_statuses.append(host_check["status"])
    if "FAIL" in converter_statuses:
        converter_status = "FAIL"
    elif "WARN" in converter_statuses:
        converter_status = "WARN"
    else:
        converter_status = "PASS"

    # Overall verdict: only treat reference MIDI as a hard gate when authoritative (or unknown)
    overall_status = converter_status
    if ref_check is not None and reference_reliable is not False:
        if ref_check["status"] == "FAIL":
            overall_status = "FAIL"
        elif ref_check["status"] == "WARN" and overall_status == "PASS":
            overall_status = "WARN"

    return {
        "overall_status": overall_status,
        "converter_status": converter_status,
        "rpp_structure": {
            "tracks": len(parsed.tracks),
            "parts": parsed.parts_count,
            "muted_parts": parsed.muted_parts_count,
            "tempo_points": len(parsed.tempo_points),
            "tempo_ramps": parsed.tempo_ramps,
            "end_qn": round(parsed.end_qn, 6),
        },
        "cpr_vs_rpp": cpr_vs_rpp,
        "audio_bounds": audio_bounds,
        "rpp_vs_reaper_host": host_check,
        "reference": {
            "path": str(Path(reference_mid).resolve()) if reference_mid else None,
            "kind": reference_kind if reference_mid else "none",
            "reliable": reference_reliable if reference_mid else None,
            "tempo_timeline": tempo_timeline,
            "midi_diff": ref_check,
        },
    }
