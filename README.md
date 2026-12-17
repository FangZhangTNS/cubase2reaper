# cubase2reaper

Offline Cubase (`.cpr`) to REAPER (`.rpp`) converter and parallel batch processor, paired with a dual-DAW (Cubase CLI + REAPER CLI) MIDI and audio verification harness.

## Overview

`cubase2reaper` parses Cubase 12/14/16 binary project files (both 32-bit `RIFF` and 64-bit `RIF2` `NUND` containers) offline without launching Cubase. It emits UTF-8 REAPER `.rpp` projects together with structured JSON and Markdown conversion reports (`.report.json` and `.report.md`) so unsupported proprietary features are recorded explicitly instead of dropped silently.

## Quick Start

```powershell
uv sync
uv run cubase2reaper convert "path/to/project.cpr" -o "path/to/project.rpp"
uv run cubase2reaper batch "path/to/cubase_library" -o "path/to/reaper_out" --skip-existing -j 4
```

## CLI Commands

| Command | Purpose |
|---|---|
| `cubase2reaper convert <file.cpr> [-o out.rpp] [--export-mid out.mid] [--plugin-map map.yaml] [--expression-map [Track=]map.expressionmap] [--export-expression-maps dir] [--relative-audio] [--trim-overlaps] [--no-vst-state] [--no-report]` | Convert a single `.cpr` offline to lossless `.rpp` plus `.report.json`/`.md` and optional `.rfmap` v2 exports |
| `cubase2reaper batch <in_dir> [-o out_dir] [--skip-existing] [--plugin-map map.yaml] [--relative-audio] [--trim-overlaps] [-j N] [--dry-run]` | Parallel recursive batch conversion with per-file error isolation and `batch_summary.json`/`.md` |
| `cubase2reaper inspect <file.cpr> [--refs]` | Read-only structural dump (Cubase version, sections, classes, UTF-8 track names, local reference assets) |
| `cubase2reaper verify-rpp <file.cpr> <file.rpp> [--reference ref.mid] [--reference-kind unknown\|vendor_demo\|historical\|cubase_same_version] [--tempo-tol-ms 2.0] [--with-reaper] [--with-vst]` | Independent 3-stage verification (`CPR IR <-> RPP raw MIDI <-> REAPER MIDI_GetAllEvts host readback`) with continuous-ramp tempo timeline error and reference provenance gating |
| `cubase2reaper verify-midi <ref.mid> <cand.mid> [--ppq 480] [--tick-tol 1] [--reference-kind ...] [--tempo-tol-ms 2.0]` | Canonical cross-PPQ MIDI SHA-256 hash, per-note alignment, release velocity check, and tempo timeline equivalence |
| `cubase2reaper verify-audio <ref.wav> <cand.wav> [--gate L1\|L2\|L3] [--max-lag-sec 1.0]` | PCM SHA-256, FFT lag correlation, null-test residual (dBFS), Pearson `r`, and EBU R128 LUFS check |
| `cubase2reaper expression-map <file.expressionmap\|file.cpr> [-o out.rfmap\|dir]` | Parse Cubase `.expressionmap` XML or extract embedded `.cpr` Expression Maps into `reaper-frontend` v2 `.rfmap` JSON |
| `cubase2reaper reaper-audit <file.rpp> -o <dir> [--out-wav out.wav] [--with-vst] [--preload-wait 0.0] [--window-mode hidden]` | Audit `.rpp` in a single REAPER launch (including raw `MIDI_GetAllEvts` readback), export headless SMF Type 1 `.mid`, and optionally render offline WAV |
| `cubase2reaper reaper-render <file.rpp> -o <out.wav> [--sample-rate N] [--no-vst] [--window-mode hidden]` | Render `.rpp` to WAV silently via Full-speed Offline (`RENDER_1X 0`) |
| `cubase2reaper doctor` | Check REAPER CLI, Cubase installation, and optional `yoka-cubase-mcp` bridge readiness |

### Environment Overrides

- `C2R_REAPER_EXE`: override path to `reaper.exe`
- `C2R_REAPER_CFGFILE`: override path to a pre-warmed REAPER `reaper.ini` (never synthesize a blank `-cfgfile`)
- `C2R_REAPER_VST_INI`: override path to `reaper-vstplugins64.ini`
- `C2R_REAPER_WINDOW_MODE`: default Windows launch mode (`hidden`, `minimized`, or `normal`; defaults to `hidden` via isolated Win32 desktop `CreateDesktopW`)
- `C2R_VST_INVENTORY`: override path to JSON VST3 inventory fallback
- `C2R_PLUGIN_MAP`: optional YAML/JSON file remapping legacy plugin GUIDs or names to installed target plugins
- `C2R_CUBASE_EXE` / `C2R_YKMS_DIR`: override Cubase executable and `yoka-cubase-mcp` directory

## Supported Scope & Known Limitations

- **Supported**:
  - 32-bit `RIFF` and 64-bit `RIF2` `.cpr` containers with O(1) leaf-skip ARCH tree parsing and authoritative `AudioSampleRate` header extraction.
  - Nested `MFolderTrack` hierarchies, UTF-8 track/part/marker/file names, tempo tracks (22-byte `>fddH` step and linear ramps, plus Cubase Fixed/"Rehearsal" Tempo `modeFlag == 1`), time signatures, and markers.
  - Lossless raw `MMidiPart` decoding & emission by default (preserves overlapping same-pitch notes, exact original durations, `release_velocity`, original event ordering, channels, mute flags, CC, pitch bend, program change, Channel/Poly Aftertouch, SysEx `<X>`, curve objects, part offsets, linear timebase; opt-in `--trim-overlaps` for legacy normalization).
  - Expression Map migration: extracts embedded `<InstrumentMap>` XML from `.cpr` or loads `.expressionmap`/`.rfmap` files via `--expression-map`, exports `reaper-frontend` v2 `.rfmap` JSON (`expression-map` CLI / `--export-expression-maps`), and embeds track-level `<EXT RF_EXPRESSION_V1 ...>` directly in `.rpp`.
  - Independent 3-stage verification (`verify-rpp`): directly compares `CPR IR` against raw `.rpp` `<SOURCE MIDI>` streams and live REAPER `MIDI_GetAllEvts` host readback without shared clipping logic, alongside analytical continuous-ramp tempo timeline drift (ms) and reference MIDI provenance gating.
  - `MAudioEvent` with recursive local pool resolution, optional `--relative-audio`, source offset, gain, fades (`MFadeIn`/`MFadeOut` duration + curve shape), and inline or ARCH-offset `PAudioClip` references.
  - Mixer faders (exact calibrated Cubase fader taper `< 1e-6 dB`, including Cubase 5 `AnchorValue == 0` fallback), channel Pre-Gain (`InputGain` -> REAPER Pre-FX `<VOLENV>`), Phase Invert (`InputPhase` -> `IPHASE 1`), `Standard Panner` & `Stereo Combined Panner` (`PANMODE 6`), solo/mute, and Master Bus static `MASTER_VOLUME` / `MASTERMUTESOLO`.
  - Routing & Buses: `GroupChannel` vs `FX` bus distinction, Track `OutputBusValue` -> Group Bus routing (`MAINSEND 0` + cycle-safe unity `<AUXRECV>`), `SendFolder` `<AUXRECV>` sends with `<AUXVOLENV>` / `<AUXMUTEENV>` automation, VST3 Sidechain routing (`Sidechain Bus Id 0` -> `NCHAN 4` + `dst_chan=2` + 4-in VST pin matrix), Multi-out VSTi splitting (`Output Channels` / `Output Index` -> `NCHAN` + `instrument_out` sub-tracks), and VST Instrument Rack (`Devices -> Synth Rack` + exact `MMidiTrack` target `IDString` & MIDI channel routing).
  - Third-party VST3 & VST2 instruments and insert FX (32-hex FUID + REAPER `.dll` VST2 uniqueID lookup + automatic VST2-to-installed-compatible-VST3 migration preventing REAPER modal load warnings + cross-format `VstW` state safety guard + Steinberg `vst3plugins.xml` + `IPluginCompatibility` / `moduleinfo.json` redirects + optional `--plugin-map` overrides, Ample Sound v3-to-v4 `VC2!` unwrapping, Cubase `VstW`/`FBCh` -> REAPER VST2 3-block chunk transcoding, Xfer `OTT` `kIsBypass` handling, Base64 `audioComponent`/`editController` state chunks, `<PARMENV -1:<Vst::ParamID>>` plugin parameter automation with slot disambiguation & `shtE` back-reference resolution, `VST3i -> VST3` chain ordering, and `Stereo Out` master bus scoping).
- **Explicitly not migrated (reported in `skipped_features`)**: AudioWarp / Elastique time-stretch, VariAudio pitch edits, Chord Track metadata, and closed-source Steinberg channel-strip modules.
- **Async-loading samplers**: Instruments that load sample libraries asynchronously after plugin instantiation (such as Ample Sound v4 or large Kontakt libraries) should pass `--preload-wait <seconds>` (e.g. `6` to `15`) when rendering via `reaper-audit --with-vst --out-wav`.
- **REAPER evaluation builds**: Unregistered REAPER builds display an evaluation dialog on cold `-newinst` launch; pass `--reuse-instance` against an open REAPER session or use a licensed REAPER installation for unattended runs.

## Testing & Documentation

```powershell
uv run pytest -v
uv run pytest -v -m ""   # includes single-session live REAPER integration test
```

- [docs/FORMAT.md](docs/FORMAT.md): reverse-engineered Cubase 12/14/16 `.cpr` binary format notes.
- [docs/VERIFICATION.md](docs/VERIFICATION.md): dual-DAW verification protocol and L1/L2/L3 gates.
- [skill/cubase2reaper/SKILL.md](skill/cubase2reaper/SKILL.md): companion Agent SKILL definition.

## License

MIT License. See [LICENSE](LICENSE).

## Changelog

- **v0.1.0**: Initial release with offline 32-bit `RIFF` / 64-bit `RIF2` `.cpr` parser, UTF-8 `.rpp` emitter (MIDI, audio, mixer, folders, VST3 state chunks, sends, automation), parallel `batch` CLI, single-session hidden-desktop REAPER verification harness with `--preload-wait`, dual-DAW MIDI/audio diff gates (`--max-lag-sec`), and companion Agent SKILL.
