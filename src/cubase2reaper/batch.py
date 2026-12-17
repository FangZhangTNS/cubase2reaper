"""Offline batch converter for Cubase .cpr project libraries."""

from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict, dataclass
import json
import time
from pathlib import Path
from typing import Any

from cubase2reaper.cpr.parser import parse_cpr
from cubase2reaper.report.writer import build_conversion_report, write_conversion_reports
from cubase2reaper.rpp.emitter import emit_rpp, write_rpp
from cubase2reaper.rpp.vst_catalog import DEFAULT_REAPER_VST_INI, VstCatalog


@dataclass(slots=True)
class BatchItemResult:
    source_cpr: str
    output_rpp: str
    status: str  # OK | SKIPPED | ERROR
    elapsed_sec: float
    cubase_version: str = ""
    track_count: int = 0
    midi_notes: int = 0
    midi_cc: int = 0
    audio_events: int = 0
    plugins: int = 0
    unmatched_plugin_guids: list[str] | None = None
    missing_audio_count: int = 0
    warnings: list[str] | None = None
    error: str = ""


def _convert_one_worker(task: dict[str, Any]) -> dict[str, Any]:
    t0 = time.perf_counter()
    cpr_path = Path(task["cpr_path"])
    out_rpp = Path(task["out_rpp"])
    dry_run = bool(task["dry_run"])
    skip_existing = bool(task["skip_existing"])
    write_reports = bool(task["write_reports"])
    include_vst_state = bool(task["include_vst_state"])
    relative_audio = bool(task.get("relative_audio", False))
    trim_overlaps = bool(task.get("trim_overlaps", False))
    vst_ini = Path(task["vst_ini"]) if task.get("vst_ini") else None
    plugin_map = Path(task["plugin_map"]) if task.get("plugin_map") else None

    if not dry_run and skip_existing and out_rpp.is_file():
        if out_rpp.stat().st_mtime >= cpr_path.stat().st_mtime:
            return asdict(
                BatchItemResult(
                    source_cpr=str(cpr_path),
                    output_rpp=str(out_rpp),
                    status="SKIPPED",
                    elapsed_sec=round(time.perf_counter() - t0, 3),
                )
            )

    try:
        cat = VstCatalog.load_default(vst_ini=vst_ini, plugin_map=plugin_map)
        proj = parse_cpr(cpr_path)
        if dry_run:
            _ = emit_rpp(proj, catalog=cat, include_vst_state=include_vst_state, trim_overlaps=trim_overlaps)
        else:
            write_rpp(
                proj,
                out_rpp,
                catalog=cat,
                include_vst_state=include_vst_state,
                relative_audio=relative_audio,
                trim_overlaps=trim_overlaps,
            )
            if write_reports:
                write_conversion_reports(proj, out_rpp, catalog=cat)

        rep = build_conversion_report(proj, out_rpp, catalog=cat)
        unmatched = sorted(
            {
                p["guid"]
                for t in rep["tracks"]
                for p in t["plugins"]
                if not p["matched_reaper_cache"]
            }
            | {
                p["guid"]
                for p in rep["master_plugins"]
                if not p["matched_reaper_cache"]
            }
        )
        return asdict(
            BatchItemResult(
                source_cpr=str(cpr_path),
                output_rpp=str(out_rpp),
                status="OK",
                elapsed_sec=round(time.perf_counter() - t0, 3),
                cubase_version=proj.cubase_version,
                track_count=rep["track_count"],
                midi_notes=rep["total_midi_notes"],
                midi_cc=rep["total_midi_cc"],
                audio_events=rep["total_audio_events"],
                plugins=rep["total_plugins"],
                unmatched_plugin_guids=unmatched,
                missing_audio_count=len(rep["missing_audio_files"]),
                warnings=rep["warnings"],
            )
        )
    except Exception as exc:
        return asdict(
            BatchItemResult(
                source_cpr=str(cpr_path),
                output_rpp=str(out_rpp),
                status="ERROR",
                elapsed_sec=round(time.perf_counter() - t0, 3),
                error=f"{type(exc).__name__}: {exc}",
            )
        )


def batch_convert(
    input_dir: str | Path,
    output_dir: str | Path | None = None,
    recursive: bool = True,
    skip_existing: bool = False,
    jobs: int = 4,
    include_vst_state: bool = True,
    write_reports: bool = True,
    vst_cache: Path | None = DEFAULT_REAPER_VST_INI,
    plugin_map: Path | None = None,
    relative_audio: bool = False,
    trim_overlaps: bool = False,
    dry_run: bool = False,
    summary_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Batch convert all .cpr files under `input_dir` offline with isolated error handling."""
    t_all = time.perf_counter()
    in_root = Path(input_dir).resolve()
    assert in_root.is_dir(), f"Input directory not found: {in_root}"
    out_root = Path(output_dir).resolve() if output_dir is not None else None

    pattern = "**/*.cpr" if recursive else "*.cpr"
    cpr_files = sorted(p for p in in_root.glob(pattern) if p.is_file())

    tasks: list[dict[str, Any]] = []
    for cpr in cpr_files:
        if out_root is not None:
            rel = cpr.relative_to(in_root)
            out_rpp = (out_root / rel).with_suffix(".rpp")
        else:
            out_rpp = cpr.with_suffix(".rpp")
        tasks.append(
            {
                "cpr_path": str(cpr),
                "out_rpp": str(out_rpp),
                "dry_run": dry_run,
                "skip_existing": skip_existing,
                "write_reports": write_reports,
                "include_vst_state": include_vst_state,
                "relative_audio": relative_audio,
                "trim_overlaps": trim_overlaps,
                "vst_ini": str(vst_cache) if vst_cache else None,
                "plugin_map": str(plugin_map) if plugin_map else None,
            }
        )

    results: list[dict[str, Any]] = []
    worker_cnt = max(1, int(jobs))
    if worker_cnt == 1 or len(tasks) <= 1:
        for t in tasks:
            results.append(_convert_one_worker(t))
    else:
        with ProcessPoolExecutor(max_workers=worker_cnt) as pool:
            futs = [pool.submit(_convert_one_worker, t) for t in tasks]
            for fut in as_completed(futs):
                results.append(fut.result())

    results.sort(key=lambda r: r["source_cpr"])

    ok_items = [r for r in results if r["status"] == "OK"]
    skip_items = [r for r in results if r["status"] == "SKIPPED"]
    err_items = [r for r in results if r["status"] == "ERROR"]
    warn_items = [r for r in ok_items if r.get("warnings")]

    summary: dict[str, Any] = {
        "input_dir": str(in_root),
        "output_dir": str(out_root) if out_root else str(in_root),
        "dry_run": dry_run,
        "elapsed_sec": round(time.perf_counter() - t_all, 2),
        "total_files": len(results),
        "ok_count": len(ok_items),
        "skipped_count": len(skip_items),
        "error_count": len(err_items),
        "warning_file_count": len(warn_items),
        "totals": {
            "tracks": sum(r["track_count"] for r in ok_items),
            "midi_notes": sum(r["midi_notes"] for r in ok_items),
            "midi_cc": sum(r["midi_cc"] for r in ok_items),
            "audio_events": sum(r["audio_events"] for r in ok_items),
            "plugins": sum(r["plugins"] for r in ok_items),
            "missing_audio_refs": sum(r["missing_audio_count"] for r in ok_items),
        },
        "errors": [{"source_cpr": r["source_cpr"], "error": r["error"]} for r in err_items],
        "warnings": [{"source_cpr": r["source_cpr"], "warnings": r["warnings"]} for r in warn_items],
        "items": results,
    }

    target_summary_dir = Path(summary_dir).resolve() if summary_dir else (out_root if out_root else None)
    if target_summary_dir is not None and not dry_run:
        target_summary_dir.mkdir(parents=True, exist_ok=True)
        jpath = target_summary_dir / "batch_summary.json"
        mpath = target_summary_dir / "batch_summary.md"
        jpath.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
        mpath.write_text(_render_summary_md(summary), encoding="utf-8")
        summary["summary_json"] = str(jpath)
        summary["summary_md"] = str(mpath)

    return summary


def _render_summary_md(summary: dict[str, Any]) -> str:
    tot = summary["totals"]
    lines = [
        "# Batch Conversion Summary",
        "",
        f"- **Input**: `{summary['input_dir']}`",
        f"- **Output**: `{summary['output_dir']}`",
        f"- **Result**: `{summary['ok_count']}` OK / `{summary['skipped_count']}` skipped / `{summary['error_count']}` errors (total `{summary['total_files']}`, `{summary['elapsed_sec']}s`)",
        f"- **Totals**: `{tot['tracks']}` tracks | `{tot['midi_notes']}` MIDI notes | `{tot['midi_cc']}` CC | `{tot['audio_events']}` audio events | `{tot['plugins']}` VST3 plugins",
        "",
    ]
    if summary["errors"]:
        lines.extend(["## Errors", ""])
        for e in summary["errors"]:
            lines.append(f"- `{e['source_cpr']}`: {e['error']}")
        lines.append("")
    if summary["warnings"]:
        lines.extend(["## Files with Warnings", ""])
        for w in summary["warnings"]:
            lines.append(f"- `{w['source_cpr']}`: {'; '.join(w['warnings'][:3])}")
        lines.append("")
    return "\n".join(lines) + "\n"
