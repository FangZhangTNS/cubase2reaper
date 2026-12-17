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
3. **Independent 3-Stage Verification & Automated Diff Gates**:
   - `cubase2reaper verify-rpp <file.cpr> <file.rpp> [--reference <ref.mid>] [--reference-kind unknown|vendor_demo|historical|cubase_same_version] [--tempo-tol-ms 2.0] [--with-reaper] [--with-vst]`
     - **Stage 1 (`CPR IR <-> RPP raw MIDI`)**: Parses `<SOURCE MIDI>` inline events independently of the emitter (zero shared clipping logic) to verify exact onset/release velocities, overlapping same-pitch note preservation (`trimmed_overlaps == 0`), event balance, and CC/PB/PC/AT/SysEx parity.
     - **Stage 2 (`RPP raw MIDI <-> REAPER Host`)**: Decodes live `reaper.MIDI_GetAllEvts(take)` streams from `reaper-audit` to confirm REAPER loaded every event, release velocity, and overlapping note identically, and flags any offline plugins.
     - **Stage 3 (`Tempo Equivalence & Reference Provenance`)**: Analytically integrates REAPER's continuous/stepped `<TEMPOENVEX>` clock against reference SMF `set_tempo` events (including interior ramp extrema) to measure exact `max_abs_ms`, and separates authoritative same-version Cubase exports (`cubase_same_version`) from historical/vendor-bundled reference MIDIs (`vendor_demo` / `historical`).
   - `cubase2reaper verify-midi <ref.mid> <cand.mid> [--reference-kind ...] [--tempo-tol-ms 2.0]`
   - `cubase2reaper verify-audio <ref.wav> <cand.wav> --gate L1|L2|L3 [--max-lag-sec 1.0]`
   - Use `--max-lag-sec` (e.g. `10.0` or `30.0`) when comparing against Cubase exports rendered from a non-zero Left Locator offset.

## Gate Definitions

| Gate | Target Scenario | PASS Criteria |
|---|---|---|
| **Independent RPP Audit (`verify-rpp`)** | All MIDI / Instrument tracks | `0` velocity/release-velocity/timing/CC mismatches, `0` unpaired events, `0` trimmed overlaps (`preserved_overlaps == source_overlaps`), and `0` REAPER host `MIDI_GetAllEvts` diffs |
| **Tempo Equivalence** | Continuous ramp vs. stepped SMF tempo maps | Exact structural match OR analytical timeline drift `max_abs_ms <= 2.0 ms` (`WARN` up to `5.0 ms`) |
| **MIDI (`verify-midi`)** | SMF comparison | Canonical normalized SHA-256 exact match across tracks, tempo map, time signatures, notes, CC, pitch bend, and program changes (`WARN` if all notes match within `<= 1 tick` rounding and tempo is structurally matched or timeline-equivalent) |
| **Audio L1** | Pure deterministic Audio tracks (no random DSP / resampling) | Exact PCM SHA-256 match, or `0 sample` lag + null-test residual RMS `<= -80 dBFS` + `max_abs_error <= 1e-4` |
| **Audio L2** | Deterministic VST3 instruments / FX | `|lag| <= 1 ms`, Pearson `r >= 0.995`, null residual `<= -40 dBFS`, `|delta LUFS| <= 0.2 dB` |
| **Audio L3** | Non-deterministic analog modeling / Round-Robin samplers / free LFOs | `|lag| <= 5 ms`, Pearson `r >= 0.95`, `|delta LUFS| <= 0.5 dB`, `|delta Peak| <= 0.5 dB` |
