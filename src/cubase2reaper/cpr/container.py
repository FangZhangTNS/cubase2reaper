"""Cubase .cpr binary container reader and diagnostic inspector."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import re
import struct
from pathlib import Path
from typing import Any


@dataclass(slots=True)
class CprSection:
    name: str
    class_name: str
    root_offset: int
    root_size: int
    arch_offset: int
    arch_size: int
    arch_body_offset: int = 0
    is_64bit: bool = False


@dataclass(slots=True)
class AppVersionInfo:
    app_name: str = ""
    version: str = ""
    build_date: str = ""
    platform: str = ""
    encoding: str = ""
    locale: str = ""


@dataclass(slots=True)
class CprInspectSummary:
    path: str
    file_size: int
    riff_magic: str
    form_type: str
    app: AppVersionInfo
    sections: list[dict[str, Any]]
    class_count: int
    key_classes: list[str]
    has_audio: bool
    has_midi: bool
    has_automation: bool
    xml_chunk_count: int
    detected_track_names: list[str]


KEY_CLASS_PATTERNS = (
    "Track",
    "Event",
    "Part",
    "Clip",
    "Tempo",
    "Signature",
    "Marker",
    "Automation",
    "Midi",
    "Audio",
    "Folder",
    "Instrument",
    "Plugin",
    "Vst",
    "Fx",
    "Send",
    "Mixer",
    "Bus",
    "Group",
)

# Anchor documented in modern Cubase 12+ CPR named-record grammar:
# u32(5) "Name\0" u16(2) u16(6) u32(1) u32(7) "String\0" u16(8)
MIXER_NAME_ANCHOR = (
    b"\x00\x00\x00\x05Name\x00"
    b"\x00\x02\x00\x06\x00\x00\x00\x01"
    b"\x00\x00\x00\x07String\x00\x00\x08"
)


def _read_u32_be(buf: bytes, pos: int) -> tuple[int, int]:
    return struct.unpack_from(">I", buf, pos)[0], pos + 4


def _read_cstr_u32(buf: bytes, pos: int) -> tuple[str, int]:
    """Read big-endian u32 length + string bytes (tolerating empty length=0 and trailing NUL/UTF-8 BOM)."""
    if pos + 4 > len(buf):
        raise ValueError(f"Unexpected EOF reading string length at offset 0x{pos:x}")
    length, pos = _read_u32_be(buf, pos)
    if length == 0:
        return "", pos
    if pos + length > len(buf):
        raise ValueError(f"Invalid string length {length} at offset 0x{pos - 4:x}")
    raw = buf[pos : pos + length]
    pos += length
    if raw.endswith(b"\x00\xef\xbb\xbf"):
        raw = raw[:-4]
    elif raw.endswith(b"\xef\xbb\xbf"):
        raw = raw[:-3]
    raw = raw.rstrip(b"\x00")
    return raw.decode("utf-8", errors="replace"), pos


def parse_sections(data: bytes) -> tuple[str, str, list[CprSection]]:
    """Parse top-level RIFF (32-bit) or RIF2 (64-bit) / NUND header and paired ROOT/ARCH chunks."""
    if len(data) < 16:
        raise ValueError("File too short to be a valid .cpr container")
    magic = data[:4].decode("ascii", errors="replace")
    if magic == "RIFF":
        is_64 = False
        hdr_sz = 8
        form = data[8:12].decode("ascii", errors="replace")
        pos = 12
    elif magic == "RIF2":
        is_64 = True
        hdr_sz = 12
        form = data[12:16].decode("ascii", errors="replace")
        pos = 16
    else:
        raise ValueError(f"Unsupported .cpr container header: {magic!r}")

    if form != "NUND":
        raise ValueError(f"Unsupported .cpr container header: {magic!r}/{form!r}")

    def _read_sz(off: int) -> int:
        return struct.unpack_from(">Q" if is_64 else ">I", data, off)[0]

    sections: list[CprSection] = []
    n = len(data)
    while pos + hdr_sz <= n:
        cid = data[pos : pos + 4]
        sz = _read_sz(pos + 4)
        if cid != b"ROOT" or pos + hdr_sz + sz > n:
            break
        root_offset = pos
        root_body = data[pos + hdr_sz : pos + hdr_sz + sz]
        rpos = 0
        try:
            sec_name, rpos = _read_cstr_u32(root_body, rpos)
            sec_class, _ = _read_cstr_u32(root_body, rpos)
        except ValueError:
            sec_name, sec_class = "<unknown>", "<unknown>"

        arch_pos = pos + hdr_sz + sz
        if arch_pos + hdr_sz > n or data[arch_pos : arch_pos + 4] != b"ARCH":
            sections.append(
                CprSection(
                    name=sec_name,
                    class_name=sec_class,
                    root_offset=root_offset,
                    root_size=sz,
                    arch_offset=arch_pos,
                    arch_size=0,
                    arch_body_offset=arch_pos + hdr_sz,
                    is_64bit=is_64,
                )
            )
            pos = arch_pos
            continue

        arch_sz = _read_sz(arch_pos + 4)
        if arch_pos + hdr_sz + arch_sz > n:
            arch_sz = max(0, n - (arch_pos + hdr_sz))
        sections.append(
            CprSection(
                name=sec_name,
                class_name=sec_class,
                root_offset=root_offset,
                root_size=sz,
                arch_offset=arch_pos,
                arch_size=arch_sz,
                arch_body_offset=arch_pos + hdr_sz,
                is_64bit=is_64,
            )
        )
        pos = arch_pos + hdr_sz + arch_sz

    return magic, form, sections


def parse_version_section(data: bytes, sections: list[CprSection]) -> AppVersionInfo:
    """Extract Cubase application version metadata from the Version ARCH section."""
    ver_sec = next((s for s in sections if s.name == "Version"), None)
    if ver_sec is None or ver_sec.arch_size == 0:
        return AppVersionInfo()

    bstart = ver_sec.arch_body_offset or (ver_sec.arch_offset + (12 if ver_sec.is_64bit else 8))
    body = data[bstart : bstart + ver_sec.arch_size]
    # Locate PAppVersion payload after header marker
    marker = b"PAppVersion\x00"
    idx = body.find(marker)
    if idx < 0:
        return AppVersionInfo()

    # After marker: u16 ver + u32 payload_len + sequential u32-prefixed strings (with u32/u64 ints between)
    tail = body[idx + len(marker) :]
    strings = [
        m.group(0).decode("ascii", errors="ignore")
        for m in re.finditer(rb"[A-Za-z0-9][A-Za-z0-9 ._+-]{1,40}", tail)
    ]
    info = AppVersionInfo()
    for s in strings:
        if s in ("Cubase", "Nuendo") and not info.app_name:
            info.app_name = s
        elif s.startswith("Version ") and not info.version:
            info.version = s.removeprefix("Version ").strip()
        elif re.match(r"^(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d", s):
            info.build_date = s
        elif s in ("WIN64", "WIN32", "MAC64", "MACARM64") and not info.platform:
            info.platform = s
        elif s.upper() in ("UTF-8", "UTF8", "ASCII", "LATIN1") and not info.encoding:
            info.encoding = s
        elif re.match(r"^[a-z]{2}(?:_[A-Z]{2})?$", s) and not info.locale:
            info.locale = s
    return info


def extract_inline_classes(data: bytes) -> list[str]:
    """Extract all inline class definitions (FF FF FF FF / FF FF FF FE + u32 len + Name\\0)."""
    classes: set[str] = set()
    pattern = re.compile(rb"\xff\xff\xff[\xfe\xff]([\x00][\x00][\x00].{1})([A-Za-z][A-Za-z0-9_:]{2,60})\x00")
    for m in pattern.finditer(data):
        clen = struct.unpack(">I", m.group(1))[0]
        cname = m.group(2).decode("ascii", errors="ignore")
        if clen == len(cname) + 1:
            classes.add(cname)
    return sorted(classes)


def extract_named_channel_names(data: bytes) -> list[str]:
    """Scan named-record mixer/channel Name -> String anchors (UTF-8 aware)."""
    names: list[str] = []
    pos = 0
    n = len(data)
    alen = len(MIXER_NAME_ANCHOR)
    while True:
        idx = data.find(MIXER_NAME_ANCHOR, pos)
        if idx < 0:
            break
        spos = idx + alen
        if spos + 4 <= n:
            try:
                val, next_pos = _read_cstr_u32(data, spos)
                if val and len(val) <= 200:
                    names.append(val)
                pos = next_pos
                continue
            except ValueError:
                pass
        pos = idx + alen
    return names


def inspect_cpr(path: str | Path) -> CprInspectSummary:
    """Read a .cpr file and return a structured inspection summary."""
    cpr_path = Path(path)
    assert cpr_path.is_file(), f"CPR file not found: {cpr_path}"
    data = cpr_path.read_bytes()
    magic, form, sections = parse_sections(data)
    app = parse_version_section(data, sections)
    classes = extract_inline_classes(data)
    key_classes = [c for c in classes if any(k in c for k in KEY_CLASS_PATTERNS)]
    xml_count = len(re.findall(rb"<\?xml|<VST3|<Plugin|<VstPreset", data, re.IGNORECASE))
    channel_names = extract_named_channel_names(data)
    # Deduplicate preserving order for quick overview
    seen: set[str] = set()
    unique_names: list[str] = []
    for name in channel_names:
        if name not in seen:
            seen.add(name)
            unique_names.append(name)

    return CprInspectSummary(
        path=str(cpr_path.resolve()),
        file_size=len(data),
        riff_magic=magic,
        form_type=form,
        app=app,
        sections=[asdict(s) for s in sections],
        class_count=len(classes),
        key_classes=key_classes,
        has_audio=("MAudioEvent" in classes or "MAudioTrack" in classes),
        has_midi=("MMidiPartEvent" in classes or "MInstrumentTrack" in classes or "MMidiTrack" in classes),
        has_automation=("MAutomationTrack" in classes or "MAutomationNode" in classes),
        xml_chunk_count=xml_count,
        detected_track_names=unique_names[:64],
    )


def parse_named_record(
    buf: bytes,
    pos: int,
    max_depth: int = 8,
    _depth: int = 0,
) -> tuple[tuple[str, Any], int]:
    """Parse one Cubase big-endian named record at `pos`."""
    if _depth > max_depth:
        raise ValueError("Max named-record recursion depth exceeded")
    name, pos = _read_cstr_u32(buf, pos)
    if pos + 2 > len(buf):
        raise ValueError(f"Unexpected EOF reading type for {name!r}")
    rtype = struct.unpack_from(">H", buf, pos)[0]
    pos += 2

    if rtype == 1:  # i64
        if pos + 8 > len(buf):
            raise ValueError(f"Unexpected EOF reading i64 for {name!r}")
        val = struct.unpack_from(">q", buf, pos)[0]
        return (name, val), pos + 8
    if rtype == 4:  # f64
        if pos + 8 > len(buf):
            raise ValueError(f"Unexpected EOF reading f64 for {name!r}")
        val = struct.unpack_from(">d", buf, pos)[0]
        return (name, val), pos + 8
    if rtype == 8:  # string
        val, pos = _read_cstr_u32(buf, pos)
        return (name, val), pos
    if rtype == 2:  # container
        if pos + 2 > len(buf):
            raise ValueError(f"Unexpected EOF reading container subtype for {name!r}")
        subtype = struct.unpack_from(">H", buf, pos)[0]
        pos += 2
        if subtype == 0x0006:  # object
            count, pos = _read_u32_be(buf, pos)
            if count > 10000:
                raise ValueError(f"Implausible object child count {count} for {name!r}")
            obj: dict[str, Any] = {}
            for _ in range(count):
                (k, v), pos = parse_named_record(buf, pos, max_depth=max_depth, _depth=_depth + 1)
                if k in obj:
                    if not isinstance(obj[k], list):
                        obj[k] = [obj[k]]
                    obj[k].append(v)
                else:
                    obj[k] = v
            return (name, obj), pos
        if subtype == 0x0005:  # array of record-groups
            n_items, pos = _read_u32_be(buf, pos)
            if n_items > 10000:
                raise ValueError(f"Implausible array size {n_items} for {name!r}")
            items: list[dict[str, Any]] = []
            for _ in range(n_items):
                rec_cnt, pos = _read_u32_be(buf, pos)
                if rec_cnt > 10000:
                    raise ValueError(f"Implausible record-group size {rec_cnt} for {name!r}")
                item: dict[str, Any] = {}
                for _ in range(rec_cnt):
                    (k, v), pos = parse_named_record(buf, pos, max_depth=max_depth, _depth=_depth + 1)
                    item[k] = v
                items.append(item)
            return (name, items), pos
        if subtype == 0x0002:  # i64 array
            n_items, pos = _read_u32_be(buf, pos)
            if n_items > 100000 or pos + 8 * n_items > len(buf):
                raise ValueError(f"Implausible/truncated i64 array size {n_items} for {name!r}")
            vals = list(struct.unpack_from(f">{n_items}q", buf, pos))
            return (name, vals), pos + 8 * n_items
        if subtype == 0x0004:  # string array
            n_items, pos = _read_u32_be(buf, pos)
            if n_items > 10000:
                raise ValueError(f"Implausible string array size {n_items} for {name!r}")
            vals_s: list[str] = []
            for _ in range(n_items):
                sv, pos = _read_cstr_u32(buf, pos)
                vals_s.append(sv)
            return (name, vals_s), pos
        if subtype == 0x0007:  # raw blob
            blen, pos = _read_u32_be(buf, pos)
            if blen > len(buf) - pos:
                raise ValueError(f"Truncated raw blob length {blen} for {name!r}")
            blob = buf[pos : pos + blen]
            return (name, {"_blob_len": blen, "_preview_hex": blob[:32].hex()}), pos + blen
        raise ValueError(f"Unsupported container subtype 0x{subtype:04x} for {name!r}")
    if rtype == 0x0014:  # owned inline object: lpstr className + u32(0) + u32(objId) + u32(n) + n records
        cls_name, pos = _read_cstr_u32(buf, pos)
        if pos + 12 > len(buf):
            raise ValueError(f"Truncated owned object header for {name!r}")
        _, obj_id, count = struct.unpack_from(">III", buf, pos)
        pos += 12
        if count > 10000:
            raise ValueError(f"Implausible owned object child count {count} for {name!r}")
        obj14: dict[str, Any] = {"_class": cls_name, "_obj_id": obj_id}
        for _ in range(count):
            (k, v), pos = parse_named_record(buf, pos, max_depth=max_depth, _depth=_depth + 1)
            obj14[k] = v
        return (name, obj14), pos
    if rtype == 0x0015:  # object reference: u32(0) + u32(objId)
        if pos + 8 > len(buf):
            raise ValueError(f"Truncated object ref for {name!r}")
        _, obj_id = struct.unpack_from(">II", buf, pos)
        return (name, {"_ref_id": obj_id}), pos + 8
    if rtype == 0x00C9:  # owned-object list: u32(n) + n tagged objects (0x0014 or null 0x0000)
        n_items, pos = _read_u32_be(buf, pos)
        if n_items > 10000:
            raise ValueError(f"Implausible owned-object list size {n_items} for {name!r}")
        objs: list[Any] = []
        for _ in range(n_items):
            if pos + 2 > len(buf):
                raise ValueError(f"Truncated owned-object list item for {name!r}")
            tag = struct.unpack_from(">H", buf, pos)[0]
            pos += 2
            if tag == 0:
                objs.append(None)
            elif tag == 0x0014:
                cls_name, pos = _read_cstr_u32(buf, pos)
                if pos + 12 > len(buf):
                    raise ValueError(f"Truncated owned-object list entry for {name!r}")
                _, obj_id, cnt = struct.unpack_from(">III", buf, pos)
                pos += 12
                if cnt > 10000:
                    raise ValueError(f"Implausible owned-object entry count {cnt} for {name!r}")
                entry: dict[str, Any] = {"_class": cls_name, "_obj_id": obj_id}
                for _ in range(cnt):
                    (k, v), pos = parse_named_record(buf, pos, max_depth=max_depth, _depth=_depth + 1)
                    entry[k] = v
                objs.append(entry)
            elif tag == 0x0015:
                if pos + 8 > len(buf):
                    raise ValueError(f"Truncated owned-object ref in list for {name!r}")
                _, obj_id = struct.unpack_from(">II", buf, pos)
                pos += 8
                objs.append({"_ref_id": obj_id})
            else:
                raise ValueError(f"Unsupported owned-object list tag 0x{tag:04x} for {name!r}")
        return (name, objs), pos

    raise ValueError(f"Unsupported record type 0x{rtype:04x} for {name!r}")


def dump_cpr_structure(path: str | Path) -> dict[str, Any]:
    """Produce a diagnostic JSON dump of sections, classes, and metadata."""
    summary = inspect_cpr(path)
    return asdict(summary)
