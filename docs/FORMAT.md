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
  - `MTempoTrackEvent`: `u32_be count`, followed by `count` entries at **22-byte stride** (`>fddH`): `f32_be seconds_per_beat` (`BPM = 60 / spb`), `f64_be time_sec`, `f64_be tick_pos` (480 PPQ), `u16_be curve` (`0` = step/jump, `1` = linear ramp).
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

Inside `MInstrumentTrack` / `MAudioTrack`:
- `Name -> String`: UTF-8 channel name.
- `Volume -> AnchorValue`: fader level directly in dB (`Value == 0.0` indicates `-inf dB`).
- `Solo` / `Mute`: `i64` boolean flags.
- `Panner -> audioComponent`: when a compact balance blob (`8..64` bytes), first two `f32_le` values in `[0.0, 1.0]` represent pan (`0.5` = center).

## 7. VST3 Plugins, State Chunks & Automation (Verified in M2)

- Inside `MInstrumentTrack`, `MAudioTrack`, and `Stereo Out` (`MDeviceTrackEvent`):
  - `Plugin UID -> GUID`: 32-character uppercase hex Steinberg VST3 ClassID (FUID), matching both `%APPDATA%\Steinberg\Cubase *_64\Cubase Pro VST3 Cache\vst3plugins.xml` (`<cid>`) and REAPER's `reaper-vstplugins64.ini` (`{<FUID>}`).
  - `Plugin Name`: instance label (may be renamed by the user; resolve authoritative plugin name & `Instrument` vs `Fx` category via FUID).
  - `audioComponent` (`00 02 00 07` raw blob): standard VST3 `IComponent::getState()` binary stream (e.g. `VstW...CcnK...` or native VST3 state); directly transcodable into REAPER `<VST>` Base64 `data_con` + `data_chunk`.
  - `editController` (`00 02 00 07` raw blob): optional VST3 `IEditController::getState()` stream.
  - **Mirror slots & Synth Slot**: `MInstrumentTrack` serializes dual mirror `InsertFolder` copies sharing identical `Slot.RuntimeID` (sandwiching the track instrument under `"Synth Slot\0"`, 105 bytes before its `Plugin UID`). Deduplicating by `(GUID, Slot.RuntimeID)` collapses nondeterministic plugin XMLs (AmpliTube / Waves) while preserving distinct multi-instance slots.
  - **FX/Group Channels & Sends**: Non-system `MDeviceTrackEvent` nodes with `Bus UID` (`i64`) define FX/Group buses (`Name -> String` + insert FX chain); track `SendFolder -> Slot` entries with `On == 1` reference destinations via `Output.Value == Bus UID` and level via `Volume.AnchorValue` (dB), mapping to REAPER `<AUXRECV>`.
  - **Xfer OTT `kIsBypass` quirk**: When bypassed in Cubase, `OTT.vst3` (`565354586654546F7474000000000000`, 80-byte state) sets `float[19] == 1.0`, which outputs digital silence in REAPER unless host `BYPASS 1 0 0` is emitted.
  - **Ordering caveat**: Cubase serializes track insert slots *before* the track's instrument synth slot. When emitting REAPER `<FXCHAIN>`, `VST3i` instruments must be sorted ahead of audio insert FX so track MIDI reaches the instrument first.
- Automation: `MAutomationTrackEvent -> MAutoListNode -> MParamEvent` (18 bytes: `f64_be pos`, `f32_be normalized_value`, 6 bytes curve/flags; `MAutoListNode` at `+4` carries `u32_be timebase == 1` + `f64_be 1.0` when `pos` is in linear seconds). Track channel parameter lanes have `MAutomationTrack` (`size == 14`, `u32_be@+2 == 2`) with parameter ID in `tail[-10:-6]` (`0x0401` = Volume, `0x0403` = Mute). Note REAPER envelope polarity differences: `<PANENV2>` uses `+1.0 = Left / -1.0 = Right` (inverted vs `VOLPAN`), and `<MUTEENV>` uses `0.0 = Muted / 1.0 = Unmuted` with square shape `1` (inverted vs `MUTESOLO`).
- Master Bus (`Devices` section): `Stereo Out` inserts end strictly at `OutputChannel` (or next `Name -> String` / `Control Room` boundary) so VST Instrument Rack slots serialized later in `Devices` never leak into `<MASTERFXLIST>`.
