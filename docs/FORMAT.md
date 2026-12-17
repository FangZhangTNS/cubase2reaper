# Modern Cubase `.cpr` Binary Format Notes (Cubase 12 / 14 / 16)

Empirically verified against Cubase 12 / 14 / 16 (WIN64 / UTF-8) projects, building upon community notes (`cpr2rpp` MIT, `steinberg2reaper`) and verified against exact Cubase `.mid` SHA-256 exports.

## 1. Top-Level Container (`RIFF` 32-bit / `RIF2` 64-bit + `NUND`)

- **32-bit (`RIFF`)**:
  - Bytes `0..4`: `"RIFF"`, `4..8`: `u32_be` payload length, `8..12`: `"NUND"`.
  - Paired big-endian `ROOT` + `ARCH` chunks with `u32_be` sizes.
- **64-bit (`RIF2`, large / Cubase 13+ projects)**:
  - Bytes `0..4`: `"RIF2"`, `4..12`: `u64_be` payload length, `12..16`: `"NUND"`.
  - Paired big-endian `ROOT` + `ARCH` chunks with `u64_be` sizes; inline class tags (`0xFFFFFFFFFFFFFFFF`, `0xFFFFFFFFFFFFFFFE`, `0x8000000000xxxxxx`) and body sizes are 64-bit big-endian.
- Standard sections: `Version`, `Arrangement1`, `ComputerGuid`, `Devices`, `WindowLayouts`, `ProjectLayouts`, `Metadata`.

## 2. `ARCH` Serialized Object Tree

- **Concrete class definition (first occurrence)**:
  `0xFFFFFFFF | u32_be name_len | Name\0 | u16_be ver | u32_be body_size | <body_size bytes>`
- **Abstract/base class declaration**:
  `0xFFFFFFFE | u32_be name_len | BaseName\0 | u16_be ver`
- **Subsequent instance reference**:
  `(0x80000000 | offset_from_ARCH_body_start) | u32_be body_size | <body_size bytes>`

Because every concrete instance carries an explicit `body_size`, the entire `Arrangement1` chunk reconstructs cleanly into a nested object tree.

## 3. Arrangement & Track Hierarchy (`MTrackList`)

- `MTrackList` children represent top-level tracks in order:
  - `MFolderTrack` -> nested `MTrackList` (localized system I/O buses such as `"Input/Output Channels"` and its CJK/DE equivalents are skipped when emitting musical tracks).
  - `MInstrumentTrackEvent` / `MMidiTrackEvent` -> `MListNode` (starts with UTF-8 track name + child `MMidiPartEvent`s) + `MInstrumentTrack` / `MMidiTrack` (mixer & plugin state).
  - `MAudioTrackEvent` -> `MListNode` (UTF-8 track name + child `MAudioEvent`s) + `MAudioTrack` (mixer & plugin state).
  - `MTempoTrackEvent`: `u32_be count`, followed by `count` entries at **22-byte stride** (`>fddH`): `f32_be seconds_per_beat` (`BPM = 60 / spb`), `f64_be time_sec`, `f64_be tick_pos` (480 PPQ), `u16_be curve` (`0` = step/jump, `1` = linear ramp). Immediately after the table sits `f32_be fixedModeBPM` + `u16_be modeFlag` (`modeFlag == 1` enables Fixed/"Rehearsal" Tempo overriding the inactive point list).
  - `MSignatureTrackEvent`: `u32_be count`, followed by `count` entries at **16-byte stride** (`>IHHQ`): `u32_be tick_480ppq`, `u16_be numerator`, `u16_be denominator`, `8B` flags/pad.

## 4. `MMidiPartEvent` & `MMidiPart` Binary Event Stream (Verified 100% Byte-Exact)

- `MMidiPartEvent` header (at `start + 2`): three `f64_be` values: `(part_pos_ticks, part_length_ticks, part_offset_ticks)`.
- `MMidiPart` body:
  - `u32_be name_len` + UTF-8 BOM name string
  - 12 bytes fixed header (32-bit `RIFF`: `u32 + u32 + u32`) or **20 bytes** fixed header (64-bit `RIF2`: `u32 + u64 + u64`) + `u32_be event_count`
  - `u8 inline_class_count` (if `> 0`, followed by inline `MMidiEvent`..`MMidiSysex` class defs)
  - `event_count` sequential events:
    - If `status == 0x00`: embedded serialized object (`0xFFFFFFFF` or `0x80xxxxxx` + `u32_be size` + payload).
    - Otherwise standard MIDI status byte `status` (`type = status & 0xF0`; low nibble is `0x00` in real `.cpr` files):
      - `f64_be ev_pos` (part-local coordinates: `abs = part_pos + ev_pos - part_offset`, in 480-PPQ ticks for musical timebase or seconds when parent `MListNode` has `u32_be timebase == 1` + `f64_be 1.0` after track name)
      - `u8 channel` (`0..15`, 0-based MIDI channel), `u8 data1`, `u8 data2`, `u16_be ev_flags` (`bit 0x0002` = muted), `u16_be reserved`, `u16_be prop_count`
      - `prop_count` tagged properties: `4B FourCC | u16_be ptype | payload`:
        - `ptype in (1, 4)`: 8 bytes (`u64` / `f64`, e.g. `GLFX`, `Pler`, `adcn`, `yTuc`)
        - `ptype == 8`: `u32_be len` + string bytes
        - `ptype == 2`: serialized Steinberg object (`0+` `0xFFFFFFFE` base decls + `0xFFFFFFFF`/`0x80xxxxxx` + `u32_be size` + body, e.g. `bOuc` -> `MParamEventCurveRationalBezier`)
      - Note (`0x90`) trailing 25 bytes: `f64_be duration_ticks` + 16 bytes + `u8 release_velocity`.
      - SysEx (`0xF0`) trailing payload: `u32_be len1` + `u32_be len2` + `len2` raw SysEx bytes.
      - CC (`0xB0`), PitchBend (`0xE0`), ProgramChange (`0xC0`), AfterTouch (`0xD0`/`0xA0`): 0 trailing bytes.
  - Note: empty part names serialize as `u32_be(0)` with zero following bytes; inline class headers inside `MMidiPart` may contain both `0xFFFFFFFF` definitions and `0x80xxxxxx` references to previously defined classes.

## 5. `MAudioEvent`, `PAudioClip`, `FNPath`, `AudioFile`

- `MAudioEvent` header (at `start + 2`): `f64_be start_tick` (480 PPQ), `f64_be length_frames`, `f64_be src_offset_frames`, followed at `start + 26` by either an inline `PAudioClip` child or a `u32_be`/`u64_be` ARCH-body-relative offset pointer (`clip.start - arch_body_start - sz_bytes`) referencing an existing `PAudioClip`.
- Child `PAudioClip`:
  - First `FNPath` contains active filename and directory path (UTF-8).
  - `AudioFile` (`v1`, 26 bytes): `u64_be total_frames`, `u16_be bit_depth`, `u16_be unk`, `u16_be channels`, `f32_be sample_rate`.
- `MAudioEvent` tail after last child: last `u32_be` length-prefixed UTF-8 BOM display name (`\x00\xef\xbb\xbf`) + `u32(0)` + `f32_be linear_gain` + `4..6` trailing zero bytes.
- Active `MFadeIn` / `MFadeOut` children (`size >= 40`, typically 84 or 134 bytes) end with 32 bytes `>dddd (fade_frames, 0.0, 1.0, curve)`. Empty fades have `size == 12`.

## 6. Named-Record Mixer Grammar (Big-Endian)

Inside `MInstrumentTrack` / `MAudioTrack` / `MDeviceTrackEvent`:
- `Name -> String`: UTF-8 channel name.
- `Volume -> {Value, AnchorValue}`: `AnchorValue` is fader level directly in dB (`Value <= 0.0` indicates `-inf dB`). Cubase 5 leaves `AnchorValue == 0.0` and encodes the fader in `Value` using the calibrated piecewise-linear-in-gain taper (`32767 -> 2.0`, `25856 -> 1.0`, `18688 -> 0.5`, `0 -> 0.0`, accurate to `< 1e-6 dB`).
- `InputGain -> Value`: Pre-Gain slider (`0..32767`, neutral `16383.5 = 0 dB`, linear `-48..+48 dB`), emitted as REAPER Pre-FX `<VOLENV>`.
- `InputPhase`: `i64` boolean (`!= 0` -> REAPER `IPHASE 1`).
- `Solo` / `Mute` / `SoloFlag`: `i64` boolean flags (`SoloFlag & 1` = channel muted).
- `Panner -> audioComponent`: 20-byte little-endian blob (`<ffIII`): `Standard Panner` uses `p0` (`0.0=L .. 0.5=C .. 1.0=R`); `Stereo Combined Panner` uses `(p0, p1)` as Dual Pan L/R bounds (REAPER `PANMODE 6`).
- `OutputBusValue -> Value`: `i64` target Group/Output Bus UID. When pointing to a `GroupChannel` bus (`MDeviceTrackEvent` containing `GroupChannel`), the track disables `MAINSEND 0 0` and routes unity audio-only (`midi_flags=31`) to that Group track.
- `AudioSampleRate -> Float`: `f64_be` authoritative project sample rate in Hz.
- Named-record container types also include `0x0014` (owned inline object), `0x0015` (object reference), and `0x00C9` (owned-object list).

## 7. VST3/VST2 Plugins, Multi-Out, Synth Rack, Sidechain & Automation

- Inside `MInstrumentTrack`, `MAudioTrack`, and `Stereo Out` (`MDeviceTrackEvent`):
  - `Plugin UID -> GUID`: 32-character uppercase hex Steinberg VST3 ClassID (FUID), matching both `%APPDATA%\Steinberg\Cubase *_64\Cubase Pro VST3 Cache\vst3plugins.xml` (`<cid>`) and REAPER's `reaper-vstplugins64.ini` (`{<FUID>}`). Legacy VST2 wrapper FUIDs (`565354` + 4B uniqueID + lowercased name) also resolve against installed REAPER VST2 `.dll` entries via uniqueID.
  - `Plugin Name` / `Original Plugin Name`: plugin identity; `IDString` carries the disambiguated `<FUID>-<N>` instance key used by `MMidiTrack` Rack routing.
  - `audioComponent` (`00 02 00 07` raw blob): standard VST3 `IComponent::getState()` stream (transcoded into REAPER `<VST>` Base64 `data_con` + `data_chunk`), or `VstW` + `CcnK`/`FBCh` VST2 bank unwrapped into REAPER's 3-block VST2 `<VST>` payload. Always emit minimal `data_con` + `data_chunk` even without saved state so REAPER instantiates full plugin parameters and pin routing.
  - `editController` (`00 02 00 07` raw blob): optional VST3 `IEditController::getState()` stream.
  - `Sidechain Bus Id 0` (`i64`): plugin auxiliary sidechain bus UID. A `SendFolder -> Slot` whose `Output.Value` matches this UID maps to a 4-channel sidechain receive (`NCHAN 4`, `AUXRECV ... dst_chan=2`, `midi_flags=31`, plugin `num_inputs=4`).
  - **Multi-out VSTi (`Output Channels` / `Output Index`)**: `Output Index > 0` sub-channels split into `instrument_out` tracks with isolated FX/sends; host track sets `NCHAN = (max_out_idx + 1) * 2` and routes each stereo pair `src_chan = out_idx * 2` audio-only (`midi_flags=31`).
  - **VST Instrument Rack (`Devices -> Synth Rack`)**: Each Rack slot's synth is the last non-stock `Plugin UID` preceding its `Output Channels` block. `MMidiTrack` headers (`u16 conn_type, lpstr target_id, 3..4B pad, lpstr port, ..., u32 midi_ch`) bind each MIDI track 1:1 to its exact Rack instance (`IDString`) and target MIDI channel (`midi_flags = (ch + 1) << 5` or `0` for `0xFFFFFFFF` Any).
  - **Mirror slots & Synth Slot**: `MInstrumentTrack` serializes dual mirror `InsertFolder` copies sharing identical `Slot.RuntimeID` (sandwiching the track instrument under `"Synth Slot\0"`, 105 bytes before its `Plugin UID`). Deduplicating by `(GUID, Slot.RuntimeID)` collapses nondeterministic plugin XMLs (AmpliTube / Waves) while preserving distinct multi-instance slots.
  - **FX/Group Channels & Sends**: Non-system `MDeviceTrackEvent` nodes with `Bus UID` (`i64`) define `Group` (`GroupChannel`) or `FX` buses (`Name -> String` + insert FX chain); track `SendFolder -> Slot` entries with `On == 1` reference destinations via `Output.Value == Bus UID` and level via `Volume` (dB), mapping to REAPER `<AUXRECV>` (with slot-matched `<AUXVOLENV>` / `<AUXMUTEENV>`).
  - **Xfer OTT `kIsBypass` quirk**: When bypassed in Cubase, `OTT.vst3` (`565354586654546F7474000000000000`, 80-byte state) sets `float[19] == 1.0`, which outputs digital silence in REAPER unless host `BYPASS 1 0 0` is emitted.
  - **Ordering caveat**: Cubase serializes track insert slots *before* the track's instrument synth slot. When emitting REAPER `<FXCHAIN>`, `VST3i`/`VSTi` instruments must be sorted ahead of audio insert FX so track MIDI reaches the instrument first.
- Automation: `MAutomationTrackEvent -> MAutoListNode -> MParamEvent` (18 bytes: `f64_be pos`, `f32_be normalized_value`, 6 bytes curve/flags; `MAutoListNode` at `+4` carries `u32_be timebase == 1` + `f64_be 1.0` when `pos` is in linear seconds). Supports deduplicated `shtE` / bare-offset `MAutomationTrack` back-references. Channel lanes (`at_tag == 2`): `0x0401` Volume, `0x0403` Mute; path lanes (`at_tag == 7`): `Panner`, `Inserts\Slot[ N]\<FUID>` / `Slot\<FUID>` (`tail_pid = 4200 + Vst::ParamID` -> `<PARMENV -1:<ParamID>>`), and `Sends\Slot[ N]` (`0x1001` send level -> `<AUXVOLENV>`, `0x1000` send mute -> `<AUXMUTEENV>`). Note REAPER envelope polarity differences: `<PANENV2>` uses `+1.0 = Left / -1.0 = Right` (inverted vs `VOLPAN`), and `<MUTEENV>` / `<AUXMUTEENV>` use `0.0 = Muted / 1.0 = Unmuted` with square shape `1`.
- Master Bus (`Devices` section): `Stereo Out` inserts end strictly at `OutputChannel` (or next `Name -> String` / `Control Room` boundary) so VST Instrument Rack slots serialized later in `Devices` never leak into `<MASTERFXLIST>`.
