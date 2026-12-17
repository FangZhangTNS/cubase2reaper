"""Structured conversion diagnostic report (JSON + Markdown)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from cubase2reaper.ir.model import PluginInstance, ProjectIR
from cubase2reaper.rpp.emitter import adapt_vst3_component_state
from cubase2reaper.rpp.vst_catalog import VstCatalog


def _summarize_plugins(plugins: list[PluginInstance], catalog: VstCatalog) -> list[dict[str, Any]]:
    ordered = sorted(
        plugins,
        key=lambda p: 0 if catalog.resolve(p.guid, p.name, is_instrument_hint=p.is_instrument).is_instrument else 1,
    )
    out: list[dict[str, Any]] = []
    for p in ordered:
        res = catalog.resolve_with_migration(p.guid, p.name, is_instrument_hint=p.is_instrument)
        entry = res.entry
        matched_local = entry.fourid != 0
        redirected = matched_local and bool(p.guid) and entry.guid.upper() != p.guid.strip().upper()
        if entry.is_vst2:
            state_mode = "vst2_fxb" if p.component_state else "empty"
        else:
            _, state_mode = adapt_vst3_component_state(
                p.component_state,
                p.guid,
                entry.guid,
                compat_redirected=res.compat_redirected,
            )
        out.append(
            {
                "cubase_name": p.name,
                "guid": p.guid,
                "reaper_vst": entry.rpp_vst_name,
                "dll": entry.dll_name,
                "format": "VST2" if entry.is_vst2 else "VST3",
                "matched_reaper_cache": matched_local,
                "redirected": redirected,
                "migration_reason": res.migration_reason,
                "migrated_from_dll": res.migrated_from_dll,
                "state_mode": state_mode,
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
    multi_out_tracks = sum(1 for t in project.tracks if t.kind == "instrument_out")
    group_tracks = sum(1 for t in project.tracks if t.kind == "group")
    sidechain_routes = sum(1 for t in project.tracks for s in t.sends if s.is_sidechain and s.enabled)
    output_bus_routed_tracks = sum(1 for t in project.tracks if not t.main_send and t.kind not in ("folder", "midi"))
    vst_param_lanes = (
        sum(1 for t in project.tracks for lane in t.automations if lane.param_type == "vst_param")
        + sum(1 for lane in project.master_automations if lane.param_type == "vst_param")
    )
    send_auto_lanes = sum(
        1 for t in project.tracks for lane in t.automations if lane.param_type in ("send_level", "send_mute")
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
            "num_channels": t.num_channels,
            "output_index": t.output_index,
            "automation_points": sum(len(a.points) for a in t.automations),
            "vst_param_lanes": sum(1 for a in t.automations if a.param_type == "vst_param"),
            "expression_map": t.expression_map.name if t.expression_map else t.expression_map_name,
            "plugins": _summarize_plugins(t.plugin_chain, cat),
        }
        for i, t in enumerate(project.tracks)
    ]
    master_plugs_summary = _summarize_plugins(project.master_plugins, cat)
    plugin_migrations = [
        {
            "plugin": p["cubase_name"],
            "from": p["migrated_from_dll"] or p["guid"],
            "to": p["dll"],
            "reason": p["migration_reason"],
            "state_mode": p["state_mode"],
        }
        for p in [*master_plugs_summary, *(pl for t in tracks_summary for pl in t["plugins"])]
        if p["migration_reason"]
    ]

    musical_mode_audio_events = sum(
        1 for t in project.tracks for ae in t.audio_events if ae.length_ticks is not None
    )
    muted_sysex_events = sum(
        1 for t in project.tracks for p in t.midi_parts for sx in p.sysex_events if sx.muted and sx.data
    )
    skipped_features = list(project.skipped_features)
    if muted_sysex_events > 0 and not any("Muted SysEx" in s for s in skipped_features):
        skipped_features.append(
            f"Muted SysEx events ({muted_sysex_events}) omitted: REAPER .rpp <X> does not persist per-event SysEx mute flags"
        )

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
        "musical_mode_audio_events": musical_mode_audio_events,
        "muted_sysex_events": muted_sysex_events,
        "total_plugins": total_plugins,
        "total_sends": total_sends,
        "total_automation_points": total_auto_points,
        "group_tracks": group_tracks,
        "output_bus_routed_tracks": output_bus_routed_tracks,
        "sidechain_routes": sidechain_routes,
        "multi_out_tracks": multi_out_tracks,
        "vst_param_lanes": vst_param_lanes,
        "send_auto_lanes": send_auto_lanes,
        "expression_maps": [
            {"name": em.name, "slots": len(em.slots), "source": em.source_path}
            for em in project.expression_maps
        ],
        "plugin_migrations": plugin_migrations,
        "master_volume_db": round(project.master_volume_db, 2),
        "master_mute": project.master_mute,
        "master_plugins": master_plugs_summary,
        "missing_audio_files": sorted(set(missing_audio)),
        "warnings": project.warnings,
        "skipped_features": skipped_features,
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
        f"- **Content**: `{rep['total_midi_parts']}` MIDI parts (`{rep['total_midi_notes']}` notes, `{rep['total_midi_cc']}` CC) | `{rep['total_audio_events']}` audio events | `{rep['total_plugins']}` VST plugins | `{rep['total_sends']}` sends (`{rep['sidechain_routes']}` sidechain) | `{rep['group_tracks']}` group buses (`{rep['output_bus_routed_tracks']}` routed tracks) | `{rep['total_automation_points']}` auto pts (`{rep['vst_param_lanes']}` VST param, `{rep['send_auto_lanes']}` send auto) | `{rep['multi_out_tracks']}` multi-out sub-tracks",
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
