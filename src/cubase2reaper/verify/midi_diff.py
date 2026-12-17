"""Canonical MIDI extraction and SHA-256 verification for dual-DAW testing."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import io
import json
from pathlib import Path
from typing import Any

import mido


@dataclass(slots=True)
class CanonicalMidi:
    ticks_per_beat: int
    tempo_events: list[dict[str, Any]]
    time_sig_events: list[dict[str, Any]]
    notes: list[dict[str, Any]]
    control_changes: list[dict[str, Any]]
    pitch_bends: list[dict[str, Any]]
    program_changes: list[dict[str, Any]]
    canonical_sha256: str


@dataclass(slots=True)
class MidiDiffReport:
    status: str  # PASS | WARN | FAIL
    exact_hash_match: bool
    ref_sha256: str
    cand_sha256: str
    ref_counts: dict[str, int]
    cand_counts: dict[str, int]
    max_start_tick_delta: int
    max_duration_tick_delta: int
    matched_notes: int
    mismatched_notes: int
    tempo_match: bool
    time_sig_match: bool
    sample_diffs: list[dict[str, Any]]
    cc_match: bool = True
    pitch_bend_match: bool = True
    program_change_match: bool = True
    tempo_equivalent: bool = True
    tempo_max_abs_ms: float | None = None
    release_velocity_mismatches: int = 0
    reference_kind: str = "unknown"
    reference_reliable: bool | None = None


def _rescale(tick: int, src_ppq: int, dst_ppq: int) -> int:
    if src_ppq == dst_ppq:
        return tick
    return round(tick * dst_ppq / src_ppq)


def _load_midi(src: str | Path | mido.MidiFile) -> mido.MidiFile:
    if isinstance(src, mido.MidiFile):
        return src
    midi_path = Path(src)
    assert midi_path.is_file(), f"MIDI file not found: {midi_path}"
    return mido.MidiFile(str(midi_path))


def measure_smf_tempo_timeline_error(
    ref_src: str | Path | mido.MidiFile,
    cand_src: str | Path | mido.MidiFile,
) -> float | None:
    """Analytically compute max absolute timeline drift (ms) between two SMF tempo maps over their shared QN span."""
    ref_mid = _load_midi(ref_src)
    cand_mid = _load_midi(cand_src)
    if ref_mid.type == 2 or cand_mid.type == 2 or ref_mid.ticks_per_beat <= 0 or cand_mid.ticks_per_beat <= 0:
        return None

    def _extract_changes(mid: mido.MidiFile) -> tuple[dict[float, float], float] | None:
        tempos: dict[int, int] = {}
        end_qn = 0.0
        for track in mid.tracks:
            tick = 0
            for msg in track:
                tick += msg.time
                if msg.type == "set_tempo":
                    if msg.tempo <= 0:
                        return None
                    tempos[tick] = int(msg.tempo)
            end_qn = max(end_qn, tick / mid.ticks_per_beat)
        tempos.setdefault(0, 500_000)
        return {t / mid.ticks_per_beat: us / 1e6 for t, us in tempos.items()}, end_qn

    r_res = _extract_changes(ref_mid)
    c_res = _extract_changes(cand_mid)
    if r_res is None or c_res is None:
        return None
    r_changes, r_end = r_res
    c_changes, c_end = c_res
    end_qn = max(r_end, c_end)
    if end_qn <= 0.0:
        return 0.0

    boundaries = sorted(set(r_changes.keys()) | set(c_changes.keys()) | {end_qn})
    r_sec = 0.0
    c_sec = 0.0
    r_per = r_changes.get(0.0, 0.5)
    c_per = c_changes.get(0.0, 0.5)
    peak_sec = 0.0
    for lo, hi in zip(boundaries, boundaries[1:]):
        if hi <= lo:
            continue
        r_per = r_changes.get(lo, r_per)
        c_per = c_changes.get(lo, c_per)
        dq = hi - lo
        r_sec += dq * r_per
        c_sec += dq * c_per
        peak_sec = max(peak_sec, abs(r_sec - c_sec))
    return round(peak_sec * 1000.0, 6)


def canonicalize_midi(path: str | Path | mido.MidiFile, target_ppq: int = 480) -> CanonicalMidi:
    """Load a Standard MIDI File and normalize events to a deterministic form."""
    mid = _load_midi(path)
    src_ppq = mid.ticks_per_beat or 480

    tempo_events: list[dict[str, Any]] = []
    time_sig_events: list[dict[str, Any]] = []
    notes: list[dict[str, Any]] = []
    control_changes: list[dict[str, Any]] = []
    pitch_bends: list[dict[str, Any]] = []
    program_changes: list[dict[str, Any]] = []

    for track_idx, track in enumerate(mid.tracks):
        abs_tick = 0
        # Active notes keyed by (channel, note) -> stack of (start_tick, velocity)
        active: dict[tuple[int, int], list[tuple[int, int]]] = {}
        for msg in track:
            abs_tick += msg.time
            norm_tick = _rescale(abs_tick, src_ppq, target_ppq)
            if msg.is_meta:
                if msg.type == "set_tempo":
                    tempo_events.append({"tick": norm_tick, "tempo_us": int(msg.tempo)})
                elif msg.type == "time_signature":
                    time_sig_events.append(
                        {
                            "tick": norm_tick,
                            "numerator": int(msg.numerator),
                            "denominator": int(msg.denominator),
                        }
                    )
                continue

            if msg.type == "note_on" and msg.velocity > 0:
                active.setdefault((msg.channel, msg.note), []).append((norm_tick, int(msg.velocity)))
            elif msg.type == "note_off" or (msg.type == "note_on" and msg.velocity == 0):
                stack = active.get((msg.channel, msg.note))
                if stack:
                    start_t, vel = stack.pop(0)
                    notes.append(
                        {
                            "channel": int(msg.channel),
                            "note": int(msg.note),
                            "start": start_t,
                            "duration": max(0, norm_tick - start_t),
                            "velocity": vel,
                            "release_velocity": int(msg.velocity) if msg.type == "note_off" else 0,
                        }
                    )
            elif msg.type == "control_change":
                control_changes.append(
                    {
                        "channel": int(msg.channel),
                        "tick": norm_tick,
                        "control": int(msg.control),
                        "value": int(msg.value),
                    }
                )
            elif msg.type == "pitchwheel":
                pitch_bends.append(
                    {
                        "channel": int(msg.channel),
                        "tick": norm_tick,
                        "pitch": int(msg.pitch),
                    }
                )
            elif msg.type == "program_change":
                program_changes.append(
                    {
                        "channel": int(msg.channel),
                        "tick": norm_tick,
                        "program": int(msg.program),
                    }
                )

        # Flush any unclosed notes cleanly at track end
        end_tick = _rescale(abs_tick, src_ppq, target_ppq)
        for (ch, note_num), stack in active.items():
            for start_t, vel in stack:
                notes.append(
                    {
                        "channel": int(ch),
                        "note": int(note_num),
                        "start": start_t,
                        "duration": max(0, end_tick - start_t),
                        "velocity": vel,
                        "release_velocity": 0,
                    }
                )

    # Deduplicate meta events that might appear on multiple tracks, sort, and collapse redundant same-BPM markers
    raw_tempos = sorted(
        {json.dumps(e, sort_keys=True): e for e in tempo_events}.values(),
        key=lambda e: (e["tick"], e["tempo_us"]),
    )
    tempo_events = []
    for ev in raw_tempos:
        if tempo_events and ev["tempo_us"] == tempo_events[-1]["tempo_us"]:
            continue
        tempo_events.append(ev)
    time_sig_events = sorted(
        {json.dumps(e, sort_keys=True): e for e in time_sig_events}.values(),
        key=lambda e: (e["tick"], e["numerator"], e["denominator"]),
    )
    notes.sort(
        key=lambda e: (
            e["start"],
            e["channel"],
            e["note"],
            e["duration"],
            e["velocity"],
            e["release_velocity"],
        )
    )
    control_changes.sort(key=lambda e: (e["tick"], e["channel"], e["control"], e["value"]))
    pitch_bends.sort(key=lambda e: (e["tick"], e["channel"], e["pitch"]))
    program_changes.sort(key=lambda e: (e["tick"], e["channel"], e["program"]))

    payload = {
        "ticks_per_beat": target_ppq,
        "tempo_events": tempo_events,
        "time_sig_events": time_sig_events,
        "notes": notes,
        "control_changes": control_changes,
        "pitch_bends": pitch_bends,
        "program_changes": program_changes,
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    return CanonicalMidi(
        ticks_per_beat=target_ppq,
        tempo_events=tempo_events,
        time_sig_events=time_sig_events,
        notes=notes,
        control_changes=control_changes,
        pitch_bends=pitch_bends,
        program_changes=program_changes,
        canonical_sha256=digest,
    )


def compare_midi(
    ref_path: str | Path | mido.MidiFile,
    cand_path: str | Path | mido.MidiFile,
    target_ppq: int = 480,
    tick_tolerance: int = 1,
    reference_kind: str = "unknown",
    tempo_tol_ms: float = 2.0,
    tempo_max_abs_ms_override: float | None = None,
) -> MidiDiffReport:
    """Compare two MIDI files by canonical SHA-256, per-note alignment, and tempo timeline equivalence."""
    ref = canonicalize_midi(ref_path, target_ppq=target_ppq)
    cand = canonicalize_midi(cand_path, target_ppq=target_ppq)

    exact = ref.canonical_sha256 == cand.canonical_sha256
    tempo_match = ref.tempo_events == cand.tempo_events or (
        len(ref.tempo_events) == len(cand.tempo_events)
        and all(
            abs(r["tick"] - c["tick"]) <= tick_tolerance and abs(r["tempo_us"] - c["tempo_us"]) <= 1
            for r, c in zip(ref.tempo_events, cand.tempo_events)
        )
    )
    tempo_max_abs_ms = (
        tempo_max_abs_ms_override
        if tempo_max_abs_ms_override is not None
        else measure_smf_tempo_timeline_error(ref_path, cand_path)
    )
    tempo_equivalent = tempo_match or (tempo_max_abs_ms is not None and tempo_max_abs_ms <= tempo_tol_ms)
    time_sig_match = ref.time_sig_events == cand.time_sig_events

    max_start_delta = 0
    max_dur_delta = 0
    matched = 0
    mismatched = 0
    release_velocity_mismatches = 0
    sample_diffs: list[dict[str, Any]] = []

    # Group notes by (channel, note, velocity) before aligning by start so ±1 tick jitter
    # between overlapping tracks with identical (ch, note) but different velocities cannot swap order.
    ref_groups: dict[tuple[int, int, int], list[dict[str, Any]]] = {}
    cand_groups: dict[tuple[int, int, int], list[dict[str, Any]]] = {}
    for rn in ref.notes:
        ref_groups.setdefault((rn["channel"], rn["note"], rn["velocity"]), []).append(rn)
    for cn in cand.notes:
        cand_groups.setdefault((cn["channel"], cn["note"], cn["velocity"]), []).append(cn)

    for key in sorted(set(ref_groups.keys()) | set(cand_groups.keys())):
        rlist = sorted(ref_groups.get(key, []), key=lambda e: (e["start"], e["duration"], e.get("release_velocity", 0)))
        clist = sorted(cand_groups.get(key, []), key=lambda e: (e["start"], e["duration"], e.get("release_velocity", 0)))
        n_min = min(len(rlist), len(clist))
        for i in range(n_min):
            rn = rlist[i]
            cn = clist[i]
            d_start = abs(rn["start"] - cn["start"])
            d_end = abs((rn["start"] + rn["duration"]) - (cn["start"] + cn["duration"]))
            d_dur = abs(rn["duration"] - cn["duration"])
            max_start_delta = max(max_start_delta, d_start)
            max_dur_delta = max(max_dur_delta, d_dur)
            rvel_diff = rn.get("release_velocity", 0) != cn.get("release_velocity", 0)
            if rvel_diff:
                release_velocity_mismatches += 1
            if d_start <= tick_tolerance and d_end <= tick_tolerance and not rvel_diff:
                matched += 1
            elif d_start <= tick_tolerance and d_end <= tick_tolerance and rvel_diff:
                matched += 1
                if len(sample_diffs) < 10:
                    sample_diffs.append({"type": "release_velocity", "key": list(key), "index": i, "ref": rn, "cand": cn})
            else:
                mismatched += 1
                if len(sample_diffs) < 10:
                    sample_diffs.append({"key": list(key), "index": i, "ref": rn, "cand": cn})
        if len(rlist) != len(clist):
            mismatched += abs(len(rlist) - len(clist))
            if len(sample_diffs) < 10:
                sample_diffs.append({"key": list(key), "count_mismatch": [len(rlist), len(clist)]})

    def _events_match(
        r_evs: list[dict[str, Any]],
        c_evs: list[dict[str, Any]],
        group_keys: tuple[str, ...],
        val_key: str,
    ) -> bool:
        if len(r_evs) != len(c_evs):
            return False
        full_keys = group_keys + (val_key,)
        rg: dict[tuple[int, ...], list[int]] = {}
        cg: dict[tuple[int, ...], list[int]] = {}
        for ev in r_evs:
            rg.setdefault(tuple(ev[k] for k in full_keys), []).append(ev["tick"])
        for ev in c_evs:
            cg.setdefault(tuple(ev[k] for k in full_keys), []).append(ev["tick"])
        if rg.keys() != cg.keys():
            return False
        for gk, rl in rg.items():
            cl = cg[gk]
            if len(rl) != len(cl):
                return False
            rl.sort()
            cl.sort()
            for rt, ct in zip(rl, cl):
                if abs(rt - ct) > tick_tolerance:
                    return False
        return True

    cc_match = _events_match(ref.control_changes, cand.control_changes, ("channel", "control"), "value")
    pb_match = _events_match(ref.pitch_bends, cand.pitch_bends, ("channel",), "pitch")
    pc_match = _events_match(ref.program_changes, cand.program_changes, ("channel",), "program")

    reference_reliable: bool | None = (
        True
        if reference_kind == "cubase_same_version"
        else (False if reference_kind in ("vendor_demo", "historical") else None)
    )

    if exact and release_velocity_mismatches == 0:
        status = "PASS"
    elif (
        mismatched == 0
        and release_velocity_mismatches == 0
        and (tempo_match or tempo_equivalent)
        and time_sig_match
        and cc_match
        and pb_match
        and pc_match
    ):
        status = "WARN"
    else:
        status = "FAIL"

    return MidiDiffReport(
        status=status,
        exact_hash_match=exact,
        ref_sha256=ref.canonical_sha256,
        cand_sha256=cand.canonical_sha256,
        ref_counts={
            "notes": len(ref.notes),
            "cc": len(ref.control_changes),
            "pitch_bend": len(ref.pitch_bends),
            "program_change": len(ref.program_changes),
            "tempo": len(ref.tempo_events),
            "time_sig": len(ref.time_sig_events),
        },
        cand_counts={
            "notes": len(cand.notes),
            "cc": len(cand.control_changes),
            "pitch_bend": len(cand.pitch_bends),
            "program_change": len(cand.program_changes),
            "tempo": len(cand.tempo_events),
            "time_sig": len(cand.time_sig_events),
        },
        max_start_tick_delta=max_start_delta,
        max_duration_tick_delta=max_dur_delta,
        matched_notes=matched,
        mismatched_notes=mismatched,
        tempo_match=tempo_match,
        time_sig_match=time_sig_match,
        sample_diffs=sample_diffs,
        cc_match=cc_match,
        pitch_bend_match=pb_match,
        program_change_match=pc_match,
        tempo_equivalent=tempo_equivalent,
        tempo_max_abs_ms=tempo_max_abs_ms,
        release_velocity_mismatches=release_velocity_mismatches,
        reference_kind=reference_kind,
        reference_reliable=reference_reliable,
    )


def report_to_dict(report: MidiDiffReport) -> dict[str, Any]:
    return asdict(report)
