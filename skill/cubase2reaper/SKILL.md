---
name: cubase2reaper
description: "Convert Cubase (.cpr) projects offline to REAPER (.rpp) single-file or in parallel batches with VST3 plugin state chunks, MIDI/audio events, folders, sends, and automation, and verify fidelity using the dual-DAW MIDI hash and audio residual harness."
---

# `cubase2reaper` Offline Conversion and Dual-DAW Verification Guide

`cubase2reaper` parses Cubase 12/14/16 (32-bit `RIFF` and 64-bit `RIF2`) `.cpr` binary object trees offline with zero runtime dependency on Cubase, emitting UTF-8 REAPER `.rpp` files and structured diagnostic reports (`.report.json` and `.report.md`).

## 1. Core Commands

```powershell
# Environment readiness check (REAPER CLI, Cubase, optional ykms.py bridge)
cubase2reaper doctor

# Read-only .cpr inspection (version, sections, classes, track names, local reference assets)
cubase2reaper inspect "<file.cpr>" --refs

# Single-file offline conversion (writes .rpp plus .report.json and .report.md)
cubase2reaper convert "<file.cpr>" -o "<out.rpp>"
cubase2reaper convert "<file.cpr>" -o "<out.rpp>" --export-mid "<out.mid>"
cubase2reaper convert "<file.cpr>" -o "<out.rpp>" --plugin-map "<map.yaml>" --relative-audio
cubase2reaper convert "<file.cpr>" -o "<out.rpp>" --no-vst-state

# Recursive parallel batch conversion (use -o <out_dir> to keep source folders clean)
cubase2reaper batch "<input_dir>" -o "<output_dir>" --skip-existing --relative-audio -j 4
cubase2reaper batch "<input_dir>" --dry-run -j 8
```

## 2. Dual-DAW Verification Loop (MIDI Hash and Audio Residual)

Compare Cubase reference exports (`.mid` / `.wav`) against REAPER CLI outputs:

```powershell
# Single-session REAPER audit + headless SMF Type 1 MIDI + optional offline WAV render
cubase2reaper reaper-audit "<out.rpp>" -o "<audit_dir>"
cubase2reaper reaper-audit "<out.rpp>" -o "<audit_dir>" --out-wav "<reaper.wav>" --sample-rate 48000 --with-vst --preload-wait 8

# Standalone silent offline render (enforces RENDER_1X 0 and default --window-mode hidden)
cubase2reaper reaper-render "<out.rpp>" -o "<reaper.wav>" --sample-rate 48000 --window-mode hidden

# Canonical MIDI SHA-256 hash and per-note alignment check
cubase2reaper verify-midi "<cubase_ref.mid>" "<reaper_out.mid>"

# Audio PCM hash, lag correlation, null residual, and EBU R128 LUFS check (L1 / L2 / L3)
cubase2reaper verify-audio "<cubase_ref.wav>" "<reaper_out.wav>" --gate L1
cubase2reaper verify-audio "<cubase_ref.wav>" "<reaper_out.wav>" --gate L3 --max-lag-sec 10.0
```

### Headless REAPER Safety Invariants

- **Hidden desktop by default**: On Windows, `--window-mode hidden` (overridable via `C2R_REAPER_WINDOW_MODE`) launches REAPER on an isolated invisible Win32 desktop (`CreateDesktopW` + `CREATE_NO_WINDOW`) for zero visible windows and zero focus stealing.
- **No blank `-cfgfile` synthesis**: The runner uses an explicit pre-warmed `reaper.ini` (`--cfgfile` / `C2R_REAPER_CFGFILE`) or reuses REAPER's existing user profile so VST3 caches are never cold-scanned and audio-driver dialogs do not pop up. When a dedicated `cfgfile` is provided, `ensure_reaper_ini_defaults()` enforces `verchk=0` and FL Studio ASIO defaults (`mode=3`).
- **Offline silent render**: Every render enforces `RENDER_1X 0` (Full-speed Offline) so audio is never routed to speakers.
- **Async sampler preload**: Pass `--preload-wait <seconds>` when rendering async-loading samplers (such as Ample Sound v4 or Kontakt) inside `reaper-audit --with-vst --out-wav`.
- **Single-session batching**: Use `run_reaper_session(jobs)` to process multiple `.rpp` files in one REAPER launch instead of restarting REAPER per file. Never force-kill an existing user REAPER session.

## 3. Coverage and Boundaries

- **Migrated**: 32-bit `RIFF` / 64-bit `RIF2` containers, project header `AudioSampleRate`, nested folders, UTF-8 names, step/linear tempo ramps & Fixed Tempo mode (`modeFlag == 1`), time signatures, markers, MIDI parts (notes, channels, mute flags, CC, pitch bend, program change, Channel/Poly Aftertouch, SysEx `<X>`, part offsets, linear timebase), audio events (recursive local pool resolution, `--relative-audio`, source offset, gain, fade duration & curve shape, mute), mixer faders (exact calibrated taper + Cubase 5 fallback), Pre-Gain (`<VOLENV>`), Phase Invert (`IPHASE 1`), Standard & Combined Panner (`PANMODE 6`), Master static volume/mute, Group vs FX buses & `OutputBusValue` Group routing (`MAINSEND 0`), `SendFolder` `<AUXRECV>` + `<AUXVOLENV>`/`<AUXMUTEENV>`, Sidechain (`NCHAN 4` + `dst_chan=2`), Multi-out VSTi sub-tracks, VST Instrument Rack exact `IDString` & MIDI channel routing, VST3 & VST2 plugins (FUID + `.dll` uniqueID + `IPluginCompatibility`/`moduleinfo.json` + `--plugin-map` overrides, Ample `VC2!` & VST2 `FBCh` unwrapping, Xfer `OTT` `kIsBypass`, `<PARMENV -1:<Vst::ParamID>>` with `shtE` back-ref resolution, `VST3i/VSTi -> FX` ordering, `Stereo Out` scoping), and volume/pan/mute automation envelopes.
- **Reported in `skipped_features`**: AudioWarp / Elastique time-stretch, VariAudio, Chord Track metadata, and closed-source Steinberg channel-strip modules.
