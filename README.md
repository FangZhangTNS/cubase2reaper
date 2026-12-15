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
| `cubase2reaper convert <file.cpr> [-o out.rpp] [--export-mid out.mid] [--no-vst-state] [--no-report]` | Convert a single `.cpr` offline to `.rpp` plus `.report.json`/`.md` |
| `cubase2reaper batch <in_dir> [-o out_dir] [--skip-existing] [-j N] [--dry-run]` | Parallel recursive batch conversion with per-file error isolation and `batch_summary.json`/`.md` |
| `cubase2reaper inspect <file.cpr> [--refs]` | Read-only structural dump (Cubase version, sections, classes, UTF-8 track names, local reference assets) |
| `cubase2reaper verify-midi <ref.mid> <cand.mid> [--ppq 480] [--tick-tol 1]` | Canonical cross-PPQ MIDI SHA-256 hash and per-note alignment check |
| `cubase2reaper verify-audio <ref.wav> <cand.wav> [--gate L1\|L2\|L3] [--max-lag-sec 1.0]` | PCM SHA-256, FFT lag correlation, null-test residual (dBFS), Pearson `r`, and EBU R128 LUFS check |
| `cubase2reaper reaper-audit <file.rpp> -o <dir> [--out-wav out.wav] [--with-vst] [--preload-wait 0.0] [--window-mode hidden]` | Audit `.rpp` in a single REAPER launch, export headless SMF Type 1 `.mid`, and optionally render offline WAV |
| `cubase2reaper reaper-render <file.rpp> -o <out.wav> [--sample-rate N] [--no-vst] [--window-mode hidden]` | Render `.rpp` to WAV silently via Full-speed Offline (`RENDER_1X 0`) |
| `cubase2reaper doctor` | Check REAPER CLI, Cubase installation, and optional `yoka-cubase-mcp` bridge readiness |

### Environment Overrides

- `C2R_REAPER_EXE`: override path to `reaper.exe`
- `C2R_REAPER_CFGFILE`: override path to a pre-warmed REAPER `reaper.ini` (never synthesize a blank `-cfgfile`)
- `C2R_REAPER_VST_INI`: override path to `reaper-vstplugins64.ini`
- `C2R_REAPER_WINDOW_MODE`: default Windows launch mode (`hidden`, `minimized`, or `normal`; defaults to `hidden` via isolated Win32 desktop `CreateDesktopW`)
- `C2R_VST_INVENTORY`: override path to JSON VST3 inventory fallback
- `C2R_CUBASE_EXE` / `C2R_YKMS_DIR`: override Cubase executable and `yoka-cubase-mcp` directory

## Supported Scope & Known Limitations

- **Supported**:
  - 32-bit `RIFF` and 64-bit `RIF2` `.cpr` containers with O(1) leaf-skip ARCH tree parsing.
  - Nested `MFolderTrack` hierarchies, UTF-8 track/part/marker/file names, tempo tracks (22-byte `>fddH` step and linear ramps), time signatures, and markers.
  - Byte-exact `MMidiPart` decoding (notes, channels, mute flags, CC, pitch bend, program change, SysEx, curve objects, part offsets, linear timebase).
  - `MAudioEvent` with pool path resolution, source offset, gain, fades (`MFadeIn`/`MFadeOut`), and inline or ARCH-offset `PAudioClip` references.
  - Mixer faders (dB), balance pan, solo/mute, FX/Group bus `Bus UID` resolution and `SendFolder` `<AUXRECV>` routing, track and master volume/pan/mute automation envelopes (with REAPER polarity conversion).
  - Third-party VST3 instruments and insert FX (32-hex FUID resolution against REAPER `reaper-vstplugins64.ini` + Steinberg `vst3plugins.xml` + `IPluginCompatibility` / `moduleinfo.json` redirects, Ample Sound v3-to-v4 `VC2!` unwrapping, Xfer `OTT` `kIsBypass` handling, Base64 `audioComponent`/`editController` state chunks, `VST3i -> VST3` chain ordering, and `Stereo Out` master bus scoping).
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
