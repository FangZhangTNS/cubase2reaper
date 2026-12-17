"""Cubase Expression Map (.expressionmap XML & embedded .cpr) parser and reaper-frontend v2 (.rfmap) exporter."""

from __future__ import annotations

import base64
import json
from pathlib import Path
import re
from typing import Any
import xml.etree.ElementTree as ET

from cubase2reaper.ir.model import (
    ExpressionMap,
    ExpressionOutputAction,
    ExpressionSlot,
    ExpressionVisual,
    ProjectIR,
)


def _child_fields(el: ET.Element) -> dict[str, ET.Element]:
    out: dict[str, ET.Element] = {}
    for child in el:
        name = child.attrib.get("name", "")
        if name:
            out[name] = child
    return out


def _member_objs(member_el: ET.Element | None, expected_cls: str | None = None) -> list[ET.Element]:
    if member_el is None:
        return []
    out: list[ET.Element] = []
    for lst in member_el.findall("list"):
        if lst.attrib.get("name") != "obj":
            continue
        for obj in lst.findall("obj"):
            if expected_cls is None or obj.attrib.get("class") == expected_cls:
                out.append(obj)
    return out


def _int_val(el: ET.Element | None, default: int = 0) -> int:
    if el is None:
        return default
    raw = el.attrib.get("value")
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _float_val(el: ET.Element | None, default: float = 1.0) -> float:
    if el is None:
        return default
    raw = el.attrib.get("value")
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _str_val(el: ET.Element | None, default: str = "") -> str:
    if el is None:
        return default
    return (el.attrib.get("value") or default).strip()


def _parse_visual(obj: ET.Element) -> ExpressionVisual:
    fields = _child_fields(obj)
    grp = max(0, min(3, _int_val(fields.get("group"), 0)))
    atype = max(0, min(1, _int_val(fields.get("articulationtype"), 1)))
    return ExpressionVisual(
        group=grp,
        articulation_type=atype,
        text=_str_val(fields.get("text")),
        description=_str_val(fields.get("description")),
        symbol=_int_val(fields.get("symbol"), 0),
        display_type=_int_val(fields.get("displaytype"), 1),
    )


def _parse_output_event(obj: ET.Element) -> ExpressionOutputAction | None:
    fields = _child_fields(obj)
    status = _int_val(fields.get("status"), -1)
    data1 = _int_val(fields.get("data1"), -1)
    data2 = _int_val(fields.get("data2"), -1)
    if status == 192 and data2 == -1:
        data2 = 0
    if status not in (144, 176, 192):
        return None
    max_d1 = 119 if status == 176 else 127
    if not (0 <= data1 <= max_d1) or not (0 <= data2 <= 127):
        return None
    if status == 144 and data2 == 0:
        return None
    if status == 192 and data2 != 0:
        data2 = 0
    return ExpressionOutputAction(status=status, data1=data1, data2=data2)


def parse_expression_map_xml(xml_data: str | bytes, source_path: str = "") -> ExpressionMap:
    """Parse a Cubase `<InstrumentMap>` XML document into an ExpressionMap IR."""
    text = xml_data.decode("utf-8", errors="replace") if isinstance(xml_data, (bytes, bytearray)) else xml_data
    text = text.lstrip("\ufeff \t\r\n")
    root = ET.fromstring(text)
    if root.tag != "InstrumentMap":
        raise ValueError(f"Expected <InstrumentMap> root tag, got <{root.tag}>")

    root_fields = _child_fields(root)
    map_name = _str_val(root_fields.get("name"), Path(source_path).stem if source_path else "Expression Map")
    slots: list[ExpressionSlot] = []

    for slot_obj in _member_objs(root_fields.get("slots"), "PSoundSlot"):
        sf = _child_fields(slot_obj)
        # Slot name
        name_el = sf.get("name")
        label = ""
        if name_el is not None:
            nf = _child_fields(name_el)
            label = _str_val(nf.get("s"))
        color = _int_val(sf.get("color"), 0)

        # Remote trigger
        remote_status = 144
        remote_data1 = -1
        remote_el = sf.get("remote")
        if remote_el is not None:
            rf = _child_fields(remote_el)
            remote_status = _int_val(rf.get("status"), 144)
            remote_data1 = _int_val(rf.get("data1"), -1)

        # Visuals & group bitmask
        visuals: list[ExpressionVisual] = []
        group_mask = 0
        for v_obj in _member_objs(sf.get("sv"), "USlotVisuals"):
            vis = _parse_visual(v_obj)
            visuals.append(vis)
            group_mask |= 1 << vis.group
        if group_mask == 0:
            group_mask = 1

        # Action (PSlotMidiAction + PSlotNoteChanger + POutputEvent)
        channel = -1
        messages: list[ExpressionOutputAction] = []
        transpose = 0
        vel_fact = 1.0
        len_fact = 1.0
        min_pitch, max_pitch = 0, 127
        min_vel, max_vel = 0, 127

        action_el = sf.get("action")
        if action_el is not None:
            af = _child_fields(action_el)
            action_ch = _int_val(af.get("channel"), -1)
            action_key = _int_val(af.get("key"), -1)
            transpose = _int_val(af.get("transpose"), 0)
            vel_fact = _float_val(af.get("velocityFact"), 1.0)
            len_fact = _float_val(af.get("lengthFact"), 1.0)
            min_pitch = _int_val(af.get("minPitch"), 0)
            max_pitch = _int_val(af.get("maxPitch"), 127)
            min_vel = _int_val(af.get("minVelocity"), 0)
            max_vel = _int_val(af.get("maxVelocity"), 127)

            nested_ch = -1
            for nc_obj in _member_objs(af.get("noteChanger"), "PSlotNoteChanger"):
                ncf = _child_fields(nc_obj)
                nested_ch = _int_val(ncf.get("channel"), -1)
                if "transpose" in ncf:
                    transpose = _int_val(ncf.get("transpose"), transpose)
                if "velocityFact" in ncf:
                    vel_fact = _float_val(ncf.get("velocityFact"), vel_fact)
                if "lengthFact" in ncf:
                    len_fact = _float_val(ncf.get("lengthFact"), len_fact)
                if "minPitch" in ncf:
                    min_pitch = _int_val(ncf.get("minPitch"), min_pitch)
                if "maxPitch" in ncf:
                    max_pitch = _int_val(ncf.get("maxPitch"), max_pitch)
                if "minVelocity" in ncf:
                    min_vel = _int_val(ncf.get("minVelocity"), min_vel)
                if "maxVelocity" in ncf:
                    max_vel = _int_val(ncf.get("maxVelocity"), max_vel)

            channel = action_ch if action_ch >= 0 else nested_ch
            for msg_obj in _member_objs(af.get("midiMessages"), "POutputEvent"):
                act = _parse_output_event(msg_obj)
                if act is not None:
                    messages.append(act)

            if action_key >= 0 and not messages:
                messages.append(ExpressionOutputAction(status=144, data1=min(127, action_key), data2=100))

        if not label and visuals:
            label = visuals[0].text or visuals[0].description
        if not label:
            label = f"Slot {len(slots) + 1}"

        slots.append(
            ExpressionSlot(
                name=label,
                channel=channel if -1 <= channel <= 15 else -1,
                messages=messages[:16],
                groups=group_mask,
                visuals=visuals,
                advance=0,
                color=color,
                remote_status=remote_status,
                remote_data1=remote_data1,
                transpose=transpose,
                velocity_factor=vel_fact,
                length_factor=len_fact,
                min_pitch=min_pitch,
                max_pitch=max_pitch,
                min_velocity=min_vel,
                max_velocity=max_vel,
            )
        )

    return ExpressionMap(name=map_name, slots=slots, source_path=source_path, version=2)


def load_expression_map_file(path: str | Path) -> ExpressionMap:
    """Load either a Cubase `.expressionmap` XML file or a reaper-frontend v2 `.rfmap` JSON file."""
    p = Path(path).resolve()
    assert p.is_file(), f"Expression map file not found: {p}"
    raw = p.read_bytes()
    if p.suffix.lower() == ".rfmap" or raw.lstrip().startswith(b"{"):
        data = json.loads(raw.decode("utf-8"))
        slots: list[ExpressionSlot] = []
        for s in data.get("slots") or []:
            msgs = [
                ExpressionOutputAction(status=int(m[0]), data1=int(m[1]), data2=int(m[2]))
                for m in (s.get("messages") or [])
                if isinstance(m, list) and len(m) == 3
            ]
            vis = [
                ExpressionVisual(
                    group=int(v.get("group", 0)),
                    articulation_type=int(v.get("articulationtype", 1)),
                    text=str(v.get("text", "")),
                    description=str(v.get("description", "")),
                    symbol=int(v.get("symbol", 0)),
                    display_type=int(v.get("displaytype", 1)),
                )
                for v in (s.get("visuals") or [])
            ]
            slots.append(
                ExpressionSlot(
                    name=str(s.get("name") or f"Slot {len(slots) + 1}"),
                    channel=int(s.get("channel", -1)),
                    messages=msgs,
                    groups=int(s.get("groups", 1)),
                    visuals=vis,
                    advance=int(s.get("advance", 0)),
                )
            )
        return ExpressionMap(
            name=str(data.get("name") or p.stem),
            slots=slots,
            source_path=str(p),
            version=int(data.get("version", 2)),
        )
    return parse_expression_map_xml(raw, source_path=str(p))


def extract_expression_maps_from_cpr_bytes(data: bytes, source_path: str = "") -> list[ExpressionMap]:
    """Scan a Cubase .cpr binary payload for embedded `<InstrumentMap>...</InstrumentMap>` XML blocks."""
    maps: list[ExpressionMap] = []
    seen_names: set[str] = set()

    # Pattern 1: UTF-8 / ASCII embedded <InstrumentMap>...</InstrumentMap>
    for m in re.finditer(rb"<InstrumentMap\b[^>]*>.*?</InstrumentMap>", data, flags=re.DOTALL):
        try:
            emap = parse_expression_map_xml(m.group(0), source_path=source_path)
            if emap.slots and emap.name not in seen_names:
                maps.append(emap)
                seen_names.add(emap.name)
        except Exception:
            continue

    # Pattern 2: UTF-16LE embedded <InstrumentMap>...</InstrumentMap>
    start_u16 = "<InstrumentMap".encode("utf-16-le")
    end_u16 = "</InstrumentMap>".encode("utf-16-le")
    pos = 0
    while True:
        s_idx = data.find(start_u16, pos)
        if s_idx < 0:
            break
        e_idx = data.find(end_u16, s_idx)
        if e_idx < 0:
            break
        pos = e_idx + len(end_u16)
        try:
            xml_str = data[s_idx:pos].decode("utf-16-le", errors="strict")
            emap = parse_expression_map_xml(xml_str, source_path=source_path)
            if emap.slots and emap.name not in seen_names:
                maps.append(emap)
                seen_names.add(emap.name)
        except Exception:
            continue

    return maps


def expression_map_to_rfmap_v2(emap: ExpressionMap) -> dict[str, Any]:
    """Serialize an ExpressionMap IR into the exact reaper-frontend v2 `.rfmap` JSON schema.

    Compatible with `reaper-frontend/bridge/map.cpp::readMap()` and `desktop/expression_map.hpp`.
    """
    out_slots: list[dict[str, Any]] = []
    seen_labels: set[str] = set()
    for slot in emap.slots[:256]:
        valid_msgs: list[list[int]] = []
        for act in slot.messages[:16]:
            if act.status not in (144, 176, 192):
                continue
            max_d1 = 119 if act.status == 176 else 127
            if not (0 <= act.data1 <= max_d1) or not (0 <= act.data2 <= 127):
                continue
            if act.status == 144 and act.data2 == 0:
                continue
            d2 = 0 if act.status == 192 else act.data2
            valid_msgs.append([act.status, act.data1, d2])

        ch = slot.channel if -1 <= slot.channel <= 15 else -1
        if ch < 0 and not valid_msgs:
            # reaper-frontend rejects slots with neither output channel nor MIDI output action
            continue

        label = slot.name.strip() or f"Slot {len(out_slots) + 1}"
        if label in seen_labels:
            suffix = 2
            while f"{label} ({suffix})" in seen_labels:
                suffix += 1
            label = f"{label} ({suffix})"
        seen_labels.add(label)

        groups = slot.groups if 1 <= slot.groups <= 15 else 1
        advance = max(0, min(9600, int(slot.advance)))
        visuals_out = [
            {
                "group": max(0, min(3, int(v.group))),
                "articulationtype": max(0, min(1, int(v.articulation_type))),
                "text": v.text or label,
                "description": v.description or v.text or label,
                "symbol": str(v.symbol),
                "displaytype": str(v.display_type),
            }
            for v in slot.visuals
        ]
        if not visuals_out:
            # Derive group index from lowest set bit of groups mask
            grp_idx = (groups & -groups).bit_length() - 1
            visuals_out.append(
                {
                    "group": max(0, min(3, grp_idx)),
                    "articulationtype": 1,
                    "text": label,
                    "description": label,
                    "symbol": "0",
                    "displaytype": "1",
                }
            )

        out_slots.append(
            {
                "name": label,
                "channel": ch,
                "messages": valid_msgs,
                "groups": groups,
                "visuals": visuals_out,
                "advance": advance,
            }
        )

    return {
        "version": 2,
        "name": emap.name.strip() or "Expression Map",
        "slots": out_slots,
    }


def encode_rf_expression_ext(emap: ExpressionMap) -> str:
    """Encode an ExpressionMap IR into the base64 payload stored in REAPER `P_EXT:RF_EXPRESSION_V1`."""
    payload = expression_map_to_rfmap_v2(emap)
    if not payload["slots"]:
        return ""
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.b64encode(raw).decode("ascii")


def attach_expression_maps(
    project: ProjectIR,
    map_specs: list[str] | None = None,
) -> list[str]:
    """Attach embedded or CLI-specified Expression Maps to tracks on `project`.

    Each spec in `map_specs` is either:
      - `<track_name_or_index>=<path.expressionmap|.rfmap>` (binds explicitly to matching track)
      - `<path.expressionmap|.rfmap>` (loads into `project.expression_maps` and binds to tracks matching map name or single MIDI/instrument track)
    Returns a list of human-readable attachment notes.
    """
    notes: list[str] = []
    by_name: dict[str, ExpressionMap] = {em.name.strip().lower(): em for em in project.expression_maps if em.name}

    # First bind tracks that already carry an embedded expression_map_name from .cpr
    for tr in project.tracks:
        if tr.expression_map is None and tr.expression_map_name:
            hit = by_name.get(tr.expression_map_name.strip().lower())
            if hit is not None:
                tr.expression_map = hit

    for spec in map_specs or []:
        target_sel: str | None = None
        raw_path = spec
        if "=" in spec and not Path(spec).is_file():
            lhs, rhs = spec.split("=", 1)
            target_sel = lhs.strip()
            raw_path = rhs.strip()
        emap = load_expression_map_file(raw_path)
        key = emap.name.strip().lower()
        if key not in by_name:
            project.expression_maps.append(emap)
            by_name[key] = emap

        bound = 0
        if target_sel is not None:
            if target_sel.isdigit():
                idx = int(target_sel)
                if 0 <= idx < len(project.tracks):
                    project.tracks[idx].expression_map = emap
                    project.tracks[idx].expression_map_name = emap.name
                    bound += 1
            else:
                sel_low = target_sel.lower()
                for tr in project.tracks:
                    if tr.name.strip().lower() == sel_low or sel_low in tr.name.strip().lower():
                        tr.expression_map = emap
                        tr.expression_map_name = emap.name
                        bound += 1
        else:
            # Auto-bind by track expression_map_name, track name, or plugin name
            for tr in project.tracks:
                if tr.expression_map_name and tr.expression_map_name.strip().lower() == key:
                    tr.expression_map = emap
                    bound += 1
                elif tr.kind in ("midi", "instrument"):
                    t_low = tr.name.strip().lower()
                    if t_low and (t_low in key or key in t_low):
                        tr.expression_map = emap
                        tr.expression_map_name = emap.name
                        bound += 1
                    elif any(key in p.name.lower() or p.name.lower() in key for p in tr.plugin_chain if p.name):
                        tr.expression_map = emap
                        tr.expression_map_name = emap.name
                        bound += 1
        notes.append(f"Loaded expression map '{emap.name}' ({len(emap.slots)} slots, bound to {bound} track(s))")
    return notes


def export_expression_maps(project: ProjectIR, out_dir: str | Path) -> list[Path]:
    """Write `.rfmap` v2 JSON files and a track-binding manifest into `out_dir`."""
    dst_dir = Path(out_dir).resolve()
    dst_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    manifest_maps: list[dict[str, Any]] = []

    seen: dict[str, str] = {}
    all_maps: list[ExpressionMap] = list(project.expression_maps)
    for tr in project.tracks:
        if tr.expression_map is not None and tr.expression_map.name not in {m.name for m in all_maps}:
            all_maps.append(tr.expression_map)

    for emap in all_maps:
        rf = expression_map_to_rfmap_v2(emap)
        if not rf["slots"]:
            continue
        safe_stem = re.sub(r'[<>:"/\\|?*]+', "_", emap.name).strip() or "expression_map"
        out_file = dst_dir / f"{safe_stem}.rfmap"
        out_file.write_text(json.dumps(rf, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        written.append(out_file)
        seen[emap.name] = out_file.name
        manifest_maps.append({"name": emap.name, "file": out_file.name, "slots": len(rf["slots"])})

    bindings = [
        {
            "track_index": idx,
            "track_name": tr.name,
            "expression_map": tr.expression_map.name if tr.expression_map else tr.expression_map_name,
            "rfmap_file": seen.get(tr.expression_map.name) if tr.expression_map else None,
        }
        for idx, tr in enumerate(project.tracks)
        if tr.expression_map is not None or tr.expression_map_name
    ]
    manifest_path = dst_dir / "expression_maps.manifest.json"
    manifest_path.write_text(
        json.dumps({"project": project.name, "maps": manifest_maps, "track_bindings": bindings}, indent=2, ensure_ascii=False)
        + "\n",
        encoding="utf-8",
    )
    written.append(manifest_path)
    return written
