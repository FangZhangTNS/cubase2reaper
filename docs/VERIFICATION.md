# Dual-DAW Verification Protocol

`cubase2reaper` converts `.cpr` files offline without requiring Cubase at runtime.
During development and regression testing, both **Cubase CLI** and **REAPER CLI** act as a dual-host oracle on the same project.

## Verification Pipeline

1. **Reference side (Cubase)**:
   - Export reference MIDI (`.mid`) and reference audio (`.wav`, matching sample rate, bit depth, and time range) via Cubase (`File -> Export -> MIDI File / Audio Mixdown`, or via `yoka-cubase-mcp` MIDI Remote command slugs `file_export_midi_file`, `file_export_audio_mixdown_simple`, `export_dawproject`).
   - Existing project directories that already contain historical `.mid` / `.wav` exports can be auto-discovered with `cubase2reaper inspect <file.cpr> --refs`.
2. **Candidate side (Offline Converter + REAPER CLI)**:
   - Run `cubase2reaper convert <file.cpr>` to produce `<file.rpp>` offline.
   - Run `cubase2reaper reaper-audit <file.rpp> -o <dir> [--out-wav <reaper.wav> --with-vst --preload-wait 8]` to launch a single hidden-desktop REAPER session (`--window-mode hidden`, `RENDER_1X 0` Full-speed Offline), dump track/FX/item stats, write a headless SMF Type 1 `.reaper.mid`, and optionally render WAV in the same process.
   - For multi-project verification suites, call `run_reaper_session(jobs)` so all projects execute sequentially inside a single REAPER process without repeated startups.
   - For standalone audio rendering, run `cubase2reaper reaper-render <file.rpp> -o <out.wav>`.
3. **Automated Diff Gates**:
   - `cubase2reaper verify-midi <ref.mid> <cand.mid>`
   - `cubase2reaper verify-audio <ref.wav> <cand.wav> --gate L1|L2|L3 [--max-lag-sec 1.0]`
   - Use `--max-lag-sec` (e.g. `10.0` or `30.0`) when comparing against Cubase exports rendered from a non-zero Left Locator offset.

## Gate Definitions

| Gate | Target Scenario | PASS Criteria |
|---|---|---|
| **MIDI** | All MIDI / Instrument tracks | Canonical normalized SHA-256 exact match across tracks, tempo map, time signatures, notes, CC, pitch bend, and program changes (`WARN` if all notes match within `<= 1 tick` rounding) |
| **Audio L1** | Pure deterministic Audio tracks (no random DSP / resampling) | Exact PCM SHA-256 match, or `0 sample` lag + null-test residual RMS `<= -80 dBFS` + `max_abs_error <= 1e-4` |
| **Audio L2** | Deterministic VST3 instruments / FX | `|lag| <= 1 ms`, Pearson `r >= 0.995`, null residual `<= -40 dBFS`, `|delta LUFS| <= 0.2 dB` |
| **Audio L3** | Non-deterministic analog modeling / Round-Robin samplers / free LFOs | `|lag| <= 5 ms`, Pearson `r >= 0.95`, `|delta LUFS| <= 0.5 dB`, `|delta Peak| <= 0.5 dB` |
