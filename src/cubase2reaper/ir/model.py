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
    event_order: int = -1


@dataclass(slots=True)
class MidiCC:
    tick: float  # Absolute project tick (480 PPQ)
    channel: int
    controller: int
    value: int
    muted: bool = False
    event_order: int = -1


@dataclass(slots=True)
class MidiPitchBend:
    tick: float
    channel: int
    value: int  # -8192..8191
    muted: bool = False
    event_order: int = -1


@dataclass(slots=True)
class MidiProgramChange:
    tick: float
    channel: int
    program: int
    muted: bool = False
    event_order: int = -1


@dataclass(slots=True)
class MidiAftertouch:
    tick: float
    channel: int
    value: int  # 0..127 pressure
    pitch: int | None = None  # None = Channel Pressure (0xD0), 0..127 = Poly Aftertouch (0xA0)
    muted: bool = False
    event_order: int = -1


@dataclass(slots=True)
class MidiSysEx:
    tick: float
    data: bytes  # Raw SysEx bytes (excluding or including F0/F7)
    muted: bool = False
    event_order: int = -1


@dataclass(slots=True)
class ExpressionOutputAction:
    status: int  # 144 (Note On KS), 176 (CC), 192 (Program Change)
    data1: int
    data2: int = 0


@dataclass(slots=True)
class ExpressionVisual:
    group: int = 0  # 0..3
    articulation_type: int = 1  # 0 = Attribute (per-note), 1 = Direction (sustained)
    text: str = ""
    description: str = ""
    symbol: int = 0
    display_type: int = 1


@dataclass(slots=True)
class ExpressionSlot:
    name: str
    channel: int = -1  # -1 = inherit note channel, 0..15 = force output MIDI channel
    messages: list[ExpressionOutputAction] = field(default_factory=list)
    groups: int = 1  # 4-bit bitmask of active groups (1..15)
    visuals: list[ExpressionVisual] = field(default_factory=list)
    advance: int = 0  # Optional lookahead ticks (reaper-frontend v2 field)
    color: int = 0
    remote_status: int = 144
    remote_data1: int = -1
    transpose: int = 0
    velocity_factor: float = 1.0
    length_factor: float = 1.0
    min_pitch: int = 0
    max_pitch: int = 127
    min_velocity: int = 0
    max_velocity: int = 127


@dataclass(slots=True)
class ExpressionMap:
    name: str
    slots: list[ExpressionSlot] = field(default_factory=list)
    source_path: str = ""
    version: int = 2


@dataclass(slots=True)
class ArticulationAssignment:
    kind: str  # "direction" | "attribute"
    tick: float  # Absolute project tick (480 PPQ)
    slot_index: int
    group_mask: int = 1
    note_index: int | None = None  # Non-None for per-note "attribute" assignments
    name: str = ""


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
    aftertouches: list[MidiAftertouch] = field(default_factory=list)
    sysex_events: list[MidiSysEx] = field(default_factory=list)
    articulations: list[ArticulationAssignment] = field(default_factory=list)
    muted: bool = False


@dataclass(slots=True)
class AudioClipRef:
    name: str
    file_path: str
    sample_rate: float = 48000.0
    channels: int = 2
    bit_depth: int = 24
    total_frames: int = 0
    musical_mode: bool = False  # True when Cubase PAudioClip is in PPQ time domain (0) with PAudioWarpScale (ticks, not sample frames)
    source_bpm: float = 0.0  # Original clip BPM from PGridDefinition or PAudioWarpScale
    warp_anchors: list[tuple[float, float]] = field(default_factory=list)  # (sample_frame, tick_480ppq)


@dataclass(slots=True)
class AudioEvent:
    name: str
    start_tick: float
    length_frames: float
    src_offset_frames: float = 0.0
    length_ticks: float | None = None  # Non-None for Cubase Musical Mode clips (timeline length in 480-PPQ ticks)
    src_offset_ticks: float | None = None  # Non-None for Cubase Musical Mode clips (source offset in 480-PPQ ticks)
    stretch_factor: float = 1.0  # Cubase MAudioEvent 'FrtS' (StrF) time-stretch factor (>1 = slower, REAPER PLAYRATE = 1/stretch_factor)
    pitch_semitones: float = 0.0  # Cubase MAudioEvent 'FtiP' (PitF) real-time transpose in semitones (12 * log2(pitch_factor))
    linear_gain: float = 1.0
    fade_in_sec: float = 0.0
    fade_out_sec: float = 0.0
    fade_in_ticks: float = 0.0
    fade_out_ticks: float = 0.0
    fade_in_curve: float = 0.5  # Cubase 0.0..1.0 (0.5 = linear)
    fade_out_curve: float = 0.5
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
    num_outputs: int = 2
    slot_index: int | None = None  # 1-based Insert slot index (None for Synth Slot)
    id_string: str = ""  # Cubase instance IDString (e.g. '<FUID>-0')
    sidechain_bus_uid: int | None = None  # Cubase 'Sidechain Bus Id 0'


@dataclass(slots=True)
class SendRoute:
    dest_name: str
    level_db: float = 0.0
    pre_fader: bool = False
    enabled: bool = True
    src_chan: int = 0  # -1 = MIDI-only (no audio), 0 = stereo 1/2, 2 = stereo 3/4, ...
    dst_chan: int = 0
    midi_flags: int = 0  # 0 = all MIDI, 31 (0x1F) = audio-only (no MIDI), src|(dst<<5) = channel map
    dest_track_index: int | None = None
    slot_index: int | None = None  # 1-based SendFolder slot index (1..8) for send automation binding
    is_sidechain: bool = False


@dataclass(slots=True)
class AutomationPoint:
    tick: float
    value: float  # normalized 0.0..1.0 or raw param value


@dataclass(slots=True)
class AutomationLane:
    param_type: str  # "volume" | "pan" | "mute" | "vst_param" | "send_level" | "send_mute" | "unknown"
    points: list[AutomationPoint] = field(default_factory=list)
    plugin_guid: str = ""
    plugin_is_instrument: bool = False
    plugin_slot_index: int | None = None
    vst_param_id: int | None = None
    param_name: str = ""


@dataclass(slots=True)
class Track:
    name: str
    kind: str  # "folder" | "midi" | "instrument" | "instrument_out" | "audio" | "group" | "fx"
    folder_depth: int = 0  # REAPER ISBUS/folder delta: 1=open, 0=normal, -k=close k levels
    volume_db: float = 0.0
    pan: float = 0.0  # -1.0 (L) .. 0.0 (C) .. +1.0 (R)
    pan_mode: int = 0  # 0 = Balance (default), 6 = Dual Pan (Cubase Stereo Combined Panner)
    dual_pan_l: float = -1.0  # -1.0..1.0 when pan_mode == 6
    dual_pan_r: float = 1.0  # -1.0..1.0 when pan_mode == 6
    phase_invert: bool = False  # Cubase InputPhase -> REAPER IPHASE 1
    input_gain_db: float = 0.0  # Cubase channel Pre-Gain (dB)
    mute: bool = False
    solo: bool = False
    num_channels: int = 2  # REAPER NCHAN (even 2..64 for multi-out / sidechain tracks)
    main_send: bool = True  # REAPER MAINSEND (False for Group-routed or MIDI-to-Rack feeder tracks)
    bus_uid: int | None = None
    output_bus_uid: int | None = None  # Cubase OutputBusValue -> target Group Bus UID
    output_index: int | None = None  # Cubase Multi-out Output Index (>0 for sub-output tracks)
    midi_target_id: str = ""  # MMidiTrack header target Rack instance IDString
    midi_channel: int | None = None  # MMidiTrack header 0..15 target channel (None = Any)
    track_delay_ms: float = 0.0  # Track MIDI/audio timing offset in ms
    midi_parts: list[MidiPart] = field(default_factory=list)
    audio_events: list[AudioEvent] = field(default_factory=list)
    plugins: list[str] = field(default_factory=list)
    plugin_chain: list[PluginInstance] = field(default_factory=list)
    sends: list[SendRoute] = field(default_factory=list)
    automations: list[AutomationLane] = field(default_factory=list)
    expression_map_name: str = ""
    expression_map: ExpressionMap | None = None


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
    expression_maps: list[ExpressionMap] = field(default_factory=list)
    master_volume_db: float = 0.0
    master_mute: bool = False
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
