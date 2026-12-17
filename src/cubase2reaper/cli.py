"""CLI entrypoint for cubase2reaper."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from cubase2reaper import __version__
from cubase2reaper.batch import batch_convert
from cubase2reaper.cpr.container import dump_cpr_structure
from cubase2reaper.cpr.expression_map import (
    attach_expression_maps,
    export_expression_maps,
    expression_map_to_rfmap_v2,
    load_expression_map_file,
)
from cubase2reaper.cpr.parser import parse_cpr
from cubase2reaper.report.writer import build_conversion_report, write_conversion_reports
from cubase2reaper.rpp.emitter import export_ir_to_midi, write_rpp
from cubase2reaper.rpp.vst_catalog import DEFAULT_REAPER_VST_INI, VstCatalog
from cubase2reaper.verify.audio_diff import compare_audio, report_to_dict as audio_report_dict
from cubase2reaper.verify.cubase_runner import (
    check_cubase_cli_status,
    discover_reference_assets,
)
from cubase2reaper.verify.midi_diff import compare_midi, report_to_dict as midi_report_dict
from cubase2reaper.verify.rpp_audit import REFERENCE_KINDS, verify_rpp_pipeline
from cubase2reaper.verify.reaper_runner import (
    DEFAULT_REAPER_EXE,
    DEFAULT_SILENT_CFG,
    DEFAULT_WINDOW_MODE,
    WINDOW_MODES,
    audit_and_export_midi,
    render_project,
)


def _print_json(data: object) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cubase2reaper",
        description="Offline Cubase (.cpr) to REAPER (.rpp) converter & dual-DAW verifier",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    # convert
    p_conv = sub.add_parser("convert", help="Convert a Cubase .cpr project to REAPER .rpp offline")
    p_conv.add_argument("cpr", type=Path, help="Input .cpr file")
    p_conv.add_argument("-o", "--out", type=Path, default=None, help="Output .rpp path (default: beside .cpr)")
    p_conv.add_argument("--export-mid", type=Path, default=None, help="Also export parsed MIDI to SMF (.mid)")
    p_conv.add_argument("--no-report", action="store_true", help="Skip writing .report.json and .report.md")
    p_conv.add_argument("--vst-cache", type=Path, default=DEFAULT_REAPER_VST_INI, help="Path to REAPER reaper-vstplugins64.ini")
    p_conv.add_argument("--plugin-map", type=Path, default=None, help="Optional YAML/JSON plugin GUID/name remap file")
    p_conv.add_argument("--relative-audio", action="store_true", help="Emit relative audio paths when audio resides under output .rpp directory")
    p_conv.add_argument("--no-vst-state", action="store_true", help="Mount VST3/VST2 plugins without embedding binary state chunks")
    p_conv.add_argument("--trim-overlaps", action="store_true", help="Legacy mode: truncate overlapping same-pitch notes instead of lossless raw MIDI preservation")
    p_conv.add_argument("--expression-map", action="append", default=None, help="Attach Cubase .expressionmap/.rfmap (repeatable; format: path or TrackName=path)")
    p_conv.add_argument("--export-expression-maps", type=Path, default=None, help="Export project Expression Maps to reaper-frontend v2 .rfmap files in this directory")

    # batch
    p_bat = sub.add_parser("batch", help="Batch convert a directory tree of .cpr projects offline")
    p_bat.add_argument("input_dir", type=Path, help="Root folder containing .cpr files")
    p_bat.add_argument("-o", "--output-dir", type=Path, default=None, help="Output root mirroring input tree (default: beside each .cpr)")
    p_bat.add_argument("--no-recursive", action="store_true", help="Only scan top-level directory")
    p_bat.add_argument("--skip-existing", action="store_true", help="Skip .cpr when newer .rpp already exists")
    p_bat.add_argument("-j", "--jobs", type=int, default=4, help="Parallel worker processes (default: 4)")
    p_bat.add_argument("--vst-cache", type=Path, default=DEFAULT_REAPER_VST_INI)
    p_bat.add_argument("--plugin-map", type=Path, default=None, help="Optional YAML/JSON plugin GUID/name remap file")
    p_bat.add_argument("--relative-audio", action="store_true", help="Emit relative audio paths when audio resides under output .rpp directory")
    p_bat.add_argument("--no-vst-state", action="store_true", help="Skip embedding VST3/VST2 binary state blobs")
    p_bat.add_argument("--trim-overlaps", action="store_true", help="Legacy mode: truncate overlapping same-pitch notes")
    p_bat.add_argument("--no-report", action="store_true", help="Skip per-file .report.json/.md")
    p_bat.add_argument("--dry-run", action="store_true", help="Parse and emit in memory without writing .rpp files")

    # inspect
    p_ins = sub.add_parser("inspect", help="Inspect .cpr structure, version, sections, classes, and track names")
    p_ins.add_argument("cpr", type=Path, help="Path to .cpr project file")
    p_ins.add_argument("--refs", action="store_true", help="Also list reference MIDI/WAV/Audio pool assets")

    # verify-midi
    p_vm = sub.add_parser("verify-midi", help="Compare two MIDI files by canonical SHA-256, per-note alignment, and tempo timeline error")
    p_vm.add_argument("ref_mid", type=Path, help="Reference MIDI (e.g. from Cubase)")
    p_vm.add_argument("cand_mid", type=Path, help="Candidate MIDI (e.g. from REAPER)")
    p_vm.add_argument("--ppq", type=int, default=480, help="Target PPQ normalization (default: 480)")
    p_vm.add_argument("--tick-tol", type=int, default=1, help="Allowed tick delta for WARN grade (default: 1)")
    p_vm.add_argument("--reference-kind", choices=REFERENCE_KINDS, default="unknown", help="Provenance of the reference MIDI (default: unknown)")
    p_vm.add_argument("--tempo-tol-ms", type=float, default=2.0, help="Max timeline error (ms) considered tempo-equivalent (default: 2.0)")

    # verify-rpp
    p_vr = sub.add_parser("verify-rpp", help="Independent 3-stage verification: CPR IR <-> RPP raw MIDI <-> optional REAPER host & reference MIDI")
    p_vr.add_argument("cpr", type=Path, help="Source Cubase .cpr project")
    p_vr.add_argument("rpp", type=Path, help="Converted REAPER .rpp project")
    p_vr.add_argument("--reference", type=Path, default=None, help="Optional reference MIDI file")
    p_vr.add_argument("--reference-kind", choices=REFERENCE_KINDS, default="unknown", help="Reference MIDI provenance (default: unknown)")
    p_vr.add_argument("--tempo-tol-ms", type=float, default=2.0, help="Max timeline error (ms) considered tempo-equivalent (default: 2.0)")
    p_vr.add_argument("--tick-tol", type=float, default=1.0, help="Allowed tick delta (480 PPQ, default: 1.0)")
    p_vr.add_argument("--with-reaper", action="store_true", help="Also open RPP in hidden REAPER and verify live MIDI_GetAllEvts host readback")
    p_vr.add_argument("--with-vst", action="store_true", help="Keep VST plugins loaded during --with-reaper audit")
    p_vr.add_argument("--reaper-exe", type=Path, default=DEFAULT_REAPER_EXE)
    p_vr.add_argument("--cfgfile", type=Path, default=DEFAULT_SILENT_CFG)
    p_vr.add_argument("--window-mode", choices=WINDOW_MODES, default=DEFAULT_WINDOW_MODE)

    # expression-map
    p_em = sub.add_parser("expression-map", help="Convert Cubase .expressionmap or extract .cpr Expression Maps to reaper-frontend v2 .rfmap")
    p_em.add_argument("source", type=Path, help="Input .expressionmap, .rfmap, or .cpr file")
    p_em.add_argument("-o", "--out", type=Path, default=None, help="Output .rfmap file (for single map) or directory (for .cpr)")

    # verify-audio
    p_va = sub.add_parser("verify-audio", help="Compare two audio files (PCM hash, null residual, lag, Pearson r, LUFS)")
    p_va.add_argument("ref_audio", type=Path, help="Reference audio render (e.g. from Cubase)")
    p_va.add_argument("cand_audio", type=Path, help="Candidate audio render (e.g. from REAPER)")
    p_va.add_argument("--gate", choices=("L1", "L2", "L3"), default="L1", help="Verification gate level (default: L1)")
    p_va.add_argument("--max-lag-sec", type=float, default=1.0, help="Max alignment lag search window in seconds (default: 1.0; use e.g. 10.0 for Left-Locator exports)")

    # reaper-render
    p_rr = sub.add_parser("reaper-render", help="Render an .rpp project silently (Full-speed Offline) via REAPER CLI")
    p_rr.add_argument("rpp", type=Path, help="Input .rpp file")
    p_rr.add_argument("-o", "--out", type=Path, required=True, help="Output .wav path")
    p_rr.add_argument("--reaper-exe", type=Path, default=DEFAULT_REAPER_EXE)
    p_rr.add_argument("--cfgfile", type=Path, default=DEFAULT_SILENT_CFG, help="Optional pre-warmed REAPER reaper.ini (verchk=0, FL Studio ASIO default)")
    p_rr.add_argument("--sample-rate", type=int, default=None)
    p_rr.add_argument("--no-vst", action="store_true", help="Strip FX chains in staged RPP for fast pure-audio render")
    p_rr.add_argument("--new-instance", action="store_true", help="Launch a separate REAPER instance (-newinst)")
    p_rr.add_argument("--window-mode", choices=WINDOW_MODES, default=DEFAULT_WINDOW_MODE, help="REAPER window visibility on Windows (default: hidden via isolated Win32 desktop)")

    # reaper-audit
    p_ra = sub.add_parser("reaper-audit", help="Audit an .rpp, export headless MIDI, and optionally render WAV in one REAPER launch")
    p_ra.add_argument("rpp", type=Path, help="Input .rpp file")
    p_ra.add_argument("-o", "--out-dir", type=Path, required=True, help="Directory for audit JSON and .mid")
    p_ra.add_argument("--out-wav", type=Path, default=None, help="Optional WAV path rendered in the same REAPER launch")
    p_ra.add_argument("--sample-rate", type=int, default=None, help="Optional render sample rate when --out-wav is set")
    p_ra.add_argument("--reaper-exe", type=Path, default=DEFAULT_REAPER_EXE)
    p_ra.add_argument("--cfgfile", type=Path, default=DEFAULT_SILENT_CFG, help="Optional pre-warmed REAPER reaper.ini (verchk=0, FL Studio ASIO default)")
    p_ra.add_argument("--with-vst", action="store_true", help="Keep VST FX chains instead of stripping them for fast audit")
    p_ra.add_argument("--preload-wait", type=float, default=0.0, help="Non-blocking defer wait (seconds) before offline render for async-loading samplers (default: 0.0)")
    p_ra.add_argument("--new-instance", dest="new_instance", action="store_true", default=True, help="Launch a separate REAPER instance (-newinst, default)")
    p_ra.add_argument("--reuse-instance", dest="new_instance", action="store_false", help="Reuse an already running REAPER instance instead of -newinst")
    p_ra.add_argument("--window-mode", choices=WINDOW_MODES, default=DEFAULT_WINDOW_MODE, help="REAPER window visibility on Windows (default: hidden via isolated Win32 desktop)")

    # doctor
    p_doc = sub.add_parser("doctor", help="Check local REAPER CLI, Cubase CLI (ykms), and environment readiness")
    p_doc.add_argument("--reaper-exe", type=Path, default=DEFAULT_REAPER_EXE)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "convert":
        project = parse_cpr(args.cpr)
        if args.expression_map:
            attach_expression_maps(project, args.expression_map)
        catalog = VstCatalog.load_default(vst_ini=args.vst_cache, plugin_map=args.plugin_map)
        out_rpp = args.out if args.out is not None else args.cpr.with_suffix(".rpp")
        written_rpp = write_rpp(
            project,
            out_rpp,
            catalog=catalog,
            include_vst_state=not args.no_vst_state,
            relative_audio=args.relative_audio,
            trim_overlaps=args.trim_overlaps,
        )
        report = build_conversion_report(project, written_rpp, catalog=catalog)
        if not args.no_report:
            jpath, mpath = write_conversion_reports(project, written_rpp, catalog=catalog)
            report["report_json"] = str(jpath)
            report["report_md"] = str(mpath)
        if args.export_mid is not None:
            mid_p = export_ir_to_midi(project, args.export_mid, trim_overlaps=args.trim_overlaps)
            report["exported_mid"] = str(mid_p)
        if args.export_expression_maps is not None:
            written_maps = export_expression_maps(project, args.export_expression_maps)
            report["exported_expression_maps"] = [str(p) for p in written_maps]
        _print_json(report)
        return 0

    if args.command == "batch":
        summary = batch_convert(
            input_dir=args.input_dir,
            output_dir=args.output_dir,
            recursive=not args.no_recursive,
            skip_existing=args.skip_existing,
            jobs=args.jobs,
            include_vst_state=not args.no_vst_state,
            write_reports=not args.no_report,
            vst_cache=args.vst_cache,
            plugin_map=args.plugin_map,
            relative_audio=args.relative_audio,
            trim_overlaps=args.trim_overlaps,
            dry_run=args.dry_run,
        )
        # Print compact summary to stdout (omitting verbose per-item array when huge)
        compact = {k: v for k, v in summary.items() if k != "items"}
        _print_json(compact)
        return 0 if summary["error_count"] == 0 else 1

    if args.command == "inspect":
        data = dump_cpr_structure(args.cpr)
        if args.refs:
            data["reference_assets"] = discover_reference_assets(args.cpr)
        _print_json(data)
        return 0

    if args.command == "verify-midi":
        rep = compare_midi(
            args.ref_mid,
            args.cand_mid,
            target_ppq=args.ppq,
            tick_tolerance=args.tick_tol,
            reference_kind=args.reference_kind,
            tempo_tol_ms=args.tempo_tol_ms,
        )
        _print_json(midi_report_dict(rep))
        return 0 if rep.status in ("PASS", "WARN") else 1

    if args.command == "verify-rpp":
        import tempfile

        project = parse_cpr(args.cpr)
        host_audit: dict[str, object] | None = None
        if args.with_reaper:
            with tempfile.TemporaryDirectory(prefix="c2r_verify_rpp_") as td:
                ra = audit_and_export_midi(
                    args.rpp,
                    Path(td),
                    reaper_exe=args.reaper_exe,
                    no_vst=not args.with_vst,
                    cfgfile=args.cfgfile,
                    window_mode=args.window_mode,
                )
                if not ra["ok"] or not ra.get("audit"):
                    _print_json({"overall_status": "FAIL", "reason": "reaper_audit_failed", "reaper": ra})
                    return 1
                host_audit = ra["audit"]
        res = verify_rpp_pipeline(
            project,
            args.rpp,
            reference_mid=args.reference,
            reference_kind=args.reference_kind,
            host_audit=host_audit,
            tempo_pass_ms=args.tempo_tol_ms,
            tick_tolerance=args.tick_tol,
        )
        _print_json(res)
        return 0 if res["overall_status"] in ("PASS", "WARN") else 1

    if args.command == "expression-map":
        src = args.source.resolve()
        if src.suffix.lower() == ".cpr":
            project = parse_cpr(src)
            if args.out is not None:
                written = export_expression_maps(project, args.out)
                _print_json(
                    {
                        "source": str(src),
                        "maps": len(project.expression_maps),
                        "written": [str(p) for p in written],
                    }
                )
            else:
                _print_json(
                    {
                        "source": str(src),
                        "maps": [expression_map_to_rfmap_v2(m) for m in project.expression_maps],
                    }
                )
            return 0
        emap = load_expression_map_file(src)
        rf = expression_map_to_rfmap_v2(emap)
        if args.out is not None:
            dst = args.out.resolve()
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(json.dumps(rf, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            _print_json({"source": str(src), "output": str(dst), "name": rf["name"], "slots": len(rf["slots"])})
        else:
            _print_json(rf)
        return 0

    if args.command == "verify-audio":
        rep = compare_audio(args.ref_audio, args.cand_audio, gate_level=args.gate, max_lag_sec=args.max_lag_sec)
        _print_json(audio_report_dict(rep))
        return 0 if rep.status in ("PASS", "WARN") else 1

    if args.command == "reaper-render":
        res = render_project(
            args.rpp,
            args.out,
            reaper_exe=args.reaper_exe,
            sample_rate=args.sample_rate,
            no_vst=args.no_vst,
            new_instance=args.new_instance,
            cfgfile=args.cfgfile,
            window_mode=args.window_mode,
        )
        _print_json(res)
        return 0 if res["ok"] else 1

    if args.command == "reaper-audit":
        res = audit_and_export_midi(
            args.rpp,
            args.out_dir,
            reaper_exe=args.reaper_exe,
            no_vst=not args.with_vst,
            new_instance=args.new_instance,
            out_wav=args.out_wav,
            sample_rate=args.sample_rate,
            cfgfile=args.cfgfile,
            window_mode=args.window_mode,
            preload_wait_sec=args.preload_wait,
        )
        _print_json(res)
        return 0 if res["ok"] else 1

    if args.command == "doctor":
        cubase_st = check_cubase_cli_status()
        reaper_ok = Path(args.reaper_exe).is_file()
        _print_json(
            {
                "version": __version__,
                "reaper_cli_ready": reaper_ok,
                "reaper_exe": str(args.reaper_exe),
                "reaper_silent_cfg": str(DEFAULT_SILENT_CFG) if DEFAULT_SILENT_CFG else None,
                "cubase_cli": cubase_st,
            }
        )
        return 0 if reaper_ok else 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
