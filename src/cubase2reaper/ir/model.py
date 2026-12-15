"""Platform-agnostic project Intermediate Representation (IR) for cubase2reaper."""

from __future__ import annotations

from dataclasses import dataclass, field
import math


@dataclass(slots=True)
class TempoPoint:
    tick: float
    bpm: float
    linear: bool = False


@dataclass(slots=True)
class TimeSigPoint:
    tick: float
    numerator: int
    denominator: int


@dataclass(slots=True)
class Marker:
    tick: float
    name: str


@dataclass(slots=True)
class MidiNote:
    start_tick: float  # Absolute project tick (480 PPQ)
    duration_ticks: float
    channel: int
    pitch: int
    velocity: int
    release_velocity: int = 64
    muted: bool = False


@dataclass(slots=True)
class MidiCC:
    tick: float  # Absolute project tick (480 PPQ)
    channel: int
    controller: int
    value: int
    muted: bool = False


@dataclass(slots=True)
class MidiPitchBend:
    tick: float
    channel: int
    value: int  # -8192..8191
    muted: bool = False


@dataclass(slots=True)
class MidiProgramChange:
    tick: float
    channel: int
    program: int
    muted: bool = False


@dataclass(slots=True)
class MidiPart:
    name: str
    start_tick: float
    length_ticks: float
    offset_ticks: float = 0.0
    notes: list[MidiNote] = field(default_factory=list)
    ccs: list[MidiCC] = field(default_factory=list)
    pitch_bends: list[MidiPitchBend] = field(default_factory=list)
    program_changes: list[MidiProgramChange] = field(default_factory=list)
    muted: bool = False


@dataclass(slots=True)
class AudioClipRef:
    name: str
    file_path: str
    sample_rate: float = 48000.0
    channels: int = 2
    bit_depth: int = 24
    total_frames: int = 0


@dataclass(slots=True)
class AudioEvent:
    name: str
    start_tick: float
    length_frames: float
    src_offset_frames: float = 0.0
    linear_gain: float = 1.0
    fade_in_sec: float = 0.0
    fade_out_sec: float = 0.0
    clip: AudioClipRef | None = None
    muted: bool = False


@dataclass(slots=True)
class PluginInstance:
    name: str
    guid: str  # 32-char uppercase Steinberg VST3 FUID
    is_instrument: bool = False
    bypass: bool = False
    component_state: bytes = b""
    controller_state: bytes = b""


@dataclass(slots=True)
class SendRoute:
    dest_name: str
    level_db: float = 0.0
    pre_fader: bool = False
    enabled: bool = True


@dataclass(slots=True)
class AutomationPoint:
    tick: float
    value: float  # normalized 0.0..1.0 or raw param value


@dataclass(slots=True)
class AutomationLane:
    param_type: str  # "volume" | "pan" | "mute" | "unknown"
    points: list[AutomationPoint] = field(default_factory=list)


@dataclass(slots=True)
class Track:
    name: str
    kind: str  # "folder" | "midi" | "instrument" | "audio" | "group" | "fx"
    folder_depth: int = 0  # REAPER ISBUS/folder delta: 1=open, 0=normal, -k=close k levels
    volume_db: float = 0.0
    pan: float = 0.0  # -1.0 (L) .. 0.0 (C) .. +1.0 (R)
    mute: bool = False
    solo: bool = False
    midi_parts: list[MidiPart] = field(default_factory=list)
    audio_events: list[AudioEvent] = field(default_factory=list)
    plugins: list[str] = field(default_factory=list)
    plugin_chain: list[PluginInstance] = field(default_factory=list)
    sends: list[SendRoute] = field(default_factory=list)
    automations: list[AutomationLane] = field(default_factory=list)


@dataclass(slots=True)
class ProjectIR:
    name: str
    source_path: str
    cubase_version: str = ""
    sample_rate: int = 48000
    ppq: int = 480
    tempos: list[TempoPoint] = field(default_factory=list)
    time_sigs: list[TimeSigPoint] = field(default_factory=list)
    markers: list[Marker] = field(default_factory=list)
    tracks: list[Track] = field(default_factory=list)
    master_plugins: list[PluginInstance] = field(default_factory=list)
    master_automations: list[AutomationLane] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    skipped_features: list[str] = field(default_factory=list)

    def tick_to_seconds(self, tick: float) -> float:
        """Integrate tempo map to convert an absolute 480-PPQ tick into seconds."""
        if not self.tempos:
            return (tick / self.ppq) * (60.0 / 120.0)
        sorted_t = sorted(self.tempos, key=lambda x: x.tick)
        if tick <= sorted_t[0].tick:
            bpm = sorted_t[0].bpm if sorted_t[0].bpm > 0 else 120.0
            return (tick / self.ppq) * (60.0 / bpm)

        sec = 0.0
        if sorted_t[0].tick > 0:
            bpm0 = sorted_t[0].bpm if sorted_t[0].bpm > 0 else 120.0
            sec += (sorted_t[0].tick / self.ppq) * (60.0 / bpm0)

        for idx, tp in enumerate(sorted_t):
            bpm = tp.bpm if tp.bpm > 0 else 120.0
            has_next = idx + 1 < len(sorted_t)
            next_tick = sorted_t[idx + 1].tick if has_next else tick
            next_bpm = (sorted_t[idx + 1].bpm if sorted_t[idx + 1].bpm > 0 else bpm) if has_next else bpm

            def _seg_seconds(t0: float, t1: float, b0: float, b1: float, linear: bool) -> float:
                dt = t1 - t0
                if dt <= 0.0:
                    return 0.0
                if linear and abs(b1 - b0) > 1e-6 and b0 > 0.0 and b1 > 0.0:
                    return (60.0 * dt / (self.ppq * (b1 - b0))) * math.log(b1 / b0)
                return (dt / self.ppq) * (60.0 / b0)

            if tick <= next_tick:
                if tp.linear and has_next and next_tick > tp.tick and abs(next_bpm - bpm) > 1e-6:
                    frac = (tick - tp.tick) / (next_tick - tp.tick)
                    b_at_tick = bpm + frac * (next_bpm - bpm)
                    sec += _seg_seconds(tp.tick, tick, bpm, b_at_tick, True)
                else:
                    sec += _seg_seconds(tp.tick, tick, bpm, bpm, False)
                return sec
            sec += _seg_seconds(tp.tick, next_tick, bpm, next_bpm, tp.linear and has_next)
        return sec

    def seconds_to_tick(self, target_sec: float) -> float:
        """Inverse of tick_to_seconds: convert linear timeline seconds into 480-PPQ ticks."""
        if not self.tempos:
            return target_sec * (120.0 / 60.0) * self.ppq
        sorted_t = sorted(self.tempos, key=lambda x: x.tick)
        bpm0 = sorted_t[0].bpm if sorted_t[0].bpm > 0 else 120.0
        sec0 = (sorted_t[0].tick / self.ppq) * (60.0 / bpm0) if sorted_t[0].tick > 0 else 0.0
        if target_sec <= sec0:
            return target_sec * (bpm0 / 60.0) * self.ppq

        sec = sec0
        for idx, tp in enumerate(sorted_t):
            bpm = tp.bpm if tp.bpm > 0 else 120.0
            has_next = idx + 1 < len(sorted_t)
            if not has_next:
                return tp.tick + (target_sec - sec) * (bpm / 60.0) * self.ppq
            next_tick = sorted_t[idx + 1].tick
            next_bpm = sorted_t[idx + 1].bpm if sorted_t[idx + 1].bpm > 0 else bpm
            dt_ticks = next_tick - tp.tick
            if dt_ticks <= 0.0:
                continue
            is_lin = tp.linear and abs(next_bpm - bpm) > 1e-6 and bpm > 0.0 and next_bpm > 0.0
            if is_lin:
                seg_sec = (60.0 * dt_ticks / (self.ppq * (next_bpm - bpm))) * math.log(next_bpm / bpm)
            else:
                seg_sec = (dt_ticks / self.ppq) * (60.0 / bpm)
            if target_sec <= sec + seg_sec:
                rem = target_sec - sec
                if is_lin:
                    # Inverse of Cubase linear-in-tick BPM(x) = b0 + k*x => t(x) = (60/(ppq*k))*ln(1 + k*x/b0)
                    k = (next_bpm - bpm) / dt_ticks
                    return tp.tick + (bpm / k) * (math.exp(rem * self.ppq * k / 60.0) - 1.0)
                return tp.tick + rem * (bpm / 60.0) * self.ppq
            sec += seg_sec
        last_bpm = sorted_t[-1].bpm if sorted_t[-1].bpm > 0 else 120.0
        return sorted_t[-1].tick + (target_sec - sec) * (last_bpm / 60.0) * self.ppq
