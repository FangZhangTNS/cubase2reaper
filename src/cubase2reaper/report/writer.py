"""Structured conversion diagnostic report (JSON + Markdown)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from cubase2reaper.ir.model import PluginInstance, ProjectIR
from cubase2reaper.rpp.vst_catalog import VstCatalog


def _summarize_plugins(plugins: list[PluginInstance], catalog: VstCatalog) -> list[dict[str, Any]]:
    ordered = sorted(
        plugins,
        key=lambda p: 0 if catalog.resolve(p.guid, p.name, is_instrument_hint=p.is_instrument).is_instrument else 1,
    )
    out: list[dict[str, Any]] = []
    for p in ordered:
        entry = catalog.resolve(p.guid, p.name, is_instrument_hint=p.is_instrument)
        matched_local = entry.fourid != 0
        out.append(
            {
                "cubase_name": p.name,
                "guid": p.guid,
                "reaper_vst": entry.rpp_vst_name,
                "dll": entry.dll_name,
                "matched_reaper_cache": matched_local,
                "is_instrument": entry.is_instrument,
                "bypass": p.bypass,
                "component_state_bytes": len(p.component_state),
                "controller_state_bytes": len(p.controller_state),
            }
        )
    return out


def build_conversion_report(
    project: ProjectIR,
    rpp_path: Path,
    catalog: VstCatalog | None = None,
) -> dict[str, Any]:
    cat = catalog if catalog is not None else VstCatalog.load_default()
    total_midi_parts = sum(len(t.midi_parts) for t in project.tracks)
    total_notes = sum(len(p.notes) for t in project.tracks for p in t.midi_parts)
    total_cc = sum(len(p.ccs) for t in project.tracks for p in t.midi_parts)
    total_audio_events = sum(len(t.audio_events) for t in project.tracks)
    total_plugins = sum(len(t.plugin_chain) for t in project.tracks) + len(project.master_plugins)
    total_sends = sum(len(t.sends) for t in project.tracks)
    total_auto_points = (
        sum(len(lane.points) for t in project.tracks for lane in t.automations)
        + sum(len(lane.points) for lane in project.master_automations)
    )

    missing_audio: list[str] = []
    for t in project.tracks:
        for ae in t.audio_events:
            if ae.clip and ae.clip.file_path and not Path(ae.clip.file_path).is_file():
                missing_audio.append(ae.clip.file_path)

    tracks_summary = [
        {
            "index": i,
            "name": t.name,
            "kind": t.kind,
            "folder_depth": t.folder_depth,
            "volume_db": round(t.volume_db, 2),
            "pan": round(t.pan, 3),
            "mute": t.mute,
            "solo": t.solo,
            "midi_parts": len(t.midi_parts),
            "midi_notes": sum(len(p.notes) for p in t.midi_parts),
            "midi_cc": sum(len(p.ccs) for p in t.midi_parts),
            "audio_events": len(t.audio_events),
            "sends": len(t.sends),
            "automation_points": sum(len(a.points) for a in t.automations),
            "plugins": _summarize_plugins(t.plugin_chain, cat),
        }
        for i, t in enumerate(project.tracks)
    ]

    return {
        "source_cpr": project.source_path,
        "output_rpp": str(rpp_path.resolve()),
        "cubase_version": project.cubase_version,
        "sample_rate": project.sample_rate,
        "ppq": project.ppq,
        "tempo_points": len(project.tempos),
        "initial_bpm": round(project.tempos[0].bpm, 4) if project.tempos else 120.0,
        "time_sig_points": len(project.time_sigs),
        "markers": len(project.markers),
        "track_count": len(project.tracks),
        "total_midi_parts": total_midi_parts,
        "total_midi_notes": total_notes,
        "total_midi_cc": total_cc,
        "total_audio_events": total_audio_events,
        "total_plugins": total_plugins,
        "total_sends": total_sends,
        "total_automation_points": total_auto_points,
        "master_plugins": _summarize_plugins(project.master_plugins, cat),
        "missing_audio_files": sorted(set(missing_audio)),
        "warnings": project.warnings,
        "skipped_features": project.skipped_features,
        "tracks": tracks_summary,
    }


def write_conversion_reports(
    project: ProjectIR,
    rpp_path: Path,
    catalog: VstCatalog | None = None,
) -> tuple[Path, Path]:
    rep = build_conversion_report(project, rpp_path, catalog=catalog)
    json_path = rpp_path.with_suffix(".report.json")
    md_path = rpp_path.with_suffix(".report.md")
    json_path.write_text(json.dumps(rep, indent=2, ensure_ascii=False), encoding="utf-8")

    md_lines = [
        f"# Conversion Report: `{project.name}`",
        "",
        f"- **Source**: `{rep['source_cpr']}` ({rep['cubase_version'] or 'Unknown version'})",
        f"- **Output**: `{rep['output_rpp']}`",
        f"- **Project**: `{rep['sample_rate']} Hz` | `{rep['initial_bpm']} BPM` ({rep['tempo_points']} tempo pts) | `{rep['track_count']}` tracks",
        f"- **Content**: `{rep['total_midi_parts']}` MIDI parts (`{rep['total_midi_notes']}` notes, `{rep['total_midi_cc']}` CC) | `{rep['total_audio_events']}` audio events | `{rep['total_plugins']}` VST3 plugins | `{rep['total_sends']}` sends | `{rep['total_automation_points']}` auto pts",
        "",
        "## Tracks",
        "",
        "| # | Name | Kind | Vol (dB) | Pan | MIDI Notes | Audio | Auto Pts | VST3 Plugins (State) |",
        "|---:|---|---|---:|---:|---:|---:|---:|---|",
    ]
    for t in rep["tracks"]:
        plug_strs = [
            f"{p['reaper_vst']} ({p['component_state_bytes']}B)"
            for p in t["plugins"]
        ]
        plugs = "; ".join(plug_strs) if plug_strs else "-"
        md_lines.append(
            f"| {t['index']} | {t['name']} | {t['kind']} | {t['volume_db']} | {t['pan']} | {t['midi_notes']} | {t['audio_events']} | {t['automation_points']} | {plugs} |"
        )

    if rep["master_plugins"]:
        md_lines.extend(["", "## Master Bus Plugins", ""])
        for p in rep["master_plugins"]:
            md_lines.append(f"- `{p['reaper_vst']}` (`{p['guid']}`, state `{p['component_state_bytes']} B`)")

    if rep["missing_audio_files"]:
        md_lines.extend(["", "## Missing Audio Files", ""])
        for mf in rep["missing_audio_files"]:
            md_lines.append(f"- `{mf}`")

    if rep["skipped_features"]:
        md_lines.extend(["", "## Not Migrated (Explicit)", ""])
        for sf in rep["skipped_features"]:
            md_lines.append(f"- {sf}")

    if rep["warnings"]:
        md_lines.extend(["", "## Warnings", ""])
        for w in rep["warnings"]:
            md_lines.append(f"- {w}")

    md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    return json_path, md_path
