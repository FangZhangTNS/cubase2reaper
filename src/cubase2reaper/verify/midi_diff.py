"""Canonical MIDI extraction and SHA-256 verification for dual-DAW testing."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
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


def _rescale(tick: int, src_ppq: int, dst_ppq: int) -> int:
    if src_ppq == dst_ppq:
        return tick
    return round(tick * dst_ppq / src_ppq)


def canonicalize_midi(path: str | Path, target_ppq: int = 480) -> CanonicalMidi:
    """Load a Standard MIDI File and normalize events to a deterministic form."""
    midi_path = Path(path)
    assert midi_path.is_file(), f"MIDI file not found: {midi_path}"
    mid = mido.MidiFile(str(midi_path))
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
    notes.sort(key=lambda e: (e["start"], e["channel"], e["note"], e["duration"], e["velocity"]))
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
    ref_path: str | Path,
    cand_path: str | Path,
    target_ppq: int = 480,
    tick_tolerance: int = 1,
) -> MidiDiffReport:
    """Compare two MIDI files by canonical SHA-256 and per-note alignment."""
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
    time_sig_match = ref.time_sig_events == cand.time_sig_events

    max_start_delta = 0
    max_dur_delta = 0
    matched = 0
    mismatched = 0
    sample_diffs: list[dict[str, Any]] = []

    # Group notes by (channel, note) before aligning by start so ±1 tick jitter in a chord cannot swap note order
    ref_groups: dict[tuple[int, int], list[dict[str, Any]]] = {}
    cand_groups: dict[tuple[int, int], list[dict[str, Any]]] = {}
    for rn in ref.notes:
        ref_groups.setdefault((rn["channel"], rn["note"]), []).append(rn)
    for cn in cand.notes:
        cand_groups.setdefault((cn["channel"], cn["note"]), []).append(cn)

    for key in sorted(set(ref_groups.keys()) | set(cand_groups.keys())):
        rlist = sorted(ref_groups.get(key, []), key=lambda e: (e["start"], e["duration"], e["velocity"]))
        clist = sorted(cand_groups.get(key, []), key=lambda e: (e["start"], e["duration"], e["velocity"]))
        n_min = min(len(rlist), len(clist))
        for i in range(n_min):
            rn = rlist[i]
            cn = clist[i]
            d_start = abs(rn["start"] - cn["start"])
            d_dur = abs(rn["duration"] - cn["duration"])
            max_start_delta = max(max_start_delta, d_start)
            max_dur_delta = max(max_dur_delta, d_dur)
            if (
                rn["velocity"] == cn["velocity"]
                and d_start <= tick_tolerance
                and d_dur <= tick_tolerance
            ):
                matched += 1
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
        rg: dict[tuple[int, ...], list[dict[str, Any]]] = {}
        cg: dict[tuple[int, ...], list[dict[str, Any]]] = {}
        for ev in r_evs:
            rg.setdefault(tuple(ev[k] for k in group_keys), []).append(ev)
        for ev in c_evs:
            cg.setdefault(tuple(ev[k] for k in group_keys), []).append(ev)
        if rg.keys() != cg.keys():
            return False
        for gk, rl in rg.items():
            cl = cg[gk]
            if len(rl) != len(cl):
                return False
            rl_s = sorted(rl, key=lambda e: (e["tick"], e[val_key]))
            cl_s = sorted(cl, key=lambda e: (e["tick"], e[val_key]))
            for re_i, ce_i in zip(rl_s, cl_s):
                if re_i[val_key] != ce_i[val_key] or abs(re_i["tick"] - ce_i["tick"]) > tick_tolerance:
                    return False
        return True

    cc_match = _events_match(ref.control_changes, cand.control_changes, ("channel", "control"), "value")
    pb_match = _events_match(ref.pitch_bends, cand.pitch_bends, ("channel",), "pitch")
    pc_match = _events_match(ref.program_changes, cand.program_changes, ("channel",), "program")

    if exact:
        status = "PASS"
    elif (
        mismatched == 0
        and tempo_match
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
    )


def report_to_dict(report: MidiDiffReport) -> dict[str, Any]:
    return asdict(report)
