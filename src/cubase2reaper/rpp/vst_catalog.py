"""REAPER + Steinberg VST3 catalog loader mapping 32-hex FUIDs to exact plugin metadata."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]


def _discover_reaper_vst_ini() -> Path | None:
    env = os.environ.get("C2R_REAPER_VST_INI")
    if env:
        return Path(env)
    local_cfg = REPO_ROOT / "tests" / "fixtures.local.yaml"
    if local_cfg.is_file():
        try:
            cfg = yaml.safe_load(local_cfg.read_text(encoding="utf-8")) or {}
            if cfg.get("reaper_exe"):
                cand = Path(cfg["reaper_exe"]).parent / "reaper-vstplugins64.ini"
                if cand.is_file():
                    return cand
        except Exception:
            pass
    appdata = os.environ.get("APPDATA")
    if appdata:
        cand = Path(appdata) / "REAPER" / "reaper-vstplugins64.ini"
        if cand.is_file():
            return cand
    return None


def _discover_studio_vst_inventory() -> Path | None:
    env = os.environ.get("C2R_VST_INVENTORY")
    if env:
        return Path(env)
    local_cfg = REPO_ROOT / "tests" / "fixtures.local.yaml"
    if local_cfg.is_file():
        try:
            cfg = yaml.safe_load(local_cfg.read_text(encoding="utf-8")) or {}
            if cfg.get("vst_inventory"):
                cand = Path(cfg["vst_inventory"])
                if cand.is_file():
                    return cand
        except Exception:
            pass
    return None


DEFAULT_REAPER_VST_INI = _discover_reaper_vst_ini()
DEFAULT_STUDIO_VST_INVENTORY = _discover_studio_vst_inventory()


@dataclass(slots=True)
class VstCatalogEntry:
    dll_name: str
    fourid: int
    guid: str  # 32 uppercase hex chars
    display_name: str
    is_instrument: bool
    is_vst2: bool = False

    @property
    def rpp_vst_name(self) -> str:
        if self.is_vst2:
            prefix = "VSTi: " if self.is_instrument else "VST: "
        else:
            prefix = "VST3i: " if self.is_instrument else "VST3: "
        if self.display_name.startswith(("VST3i:", "VST3:", "VSTi:", "VST:")):
            return self.display_name
        return f"{prefix}{self.display_name}"

    @property
    def rpp_id_token(self) -> str:
        if self.is_vst2:
            return f"{self.fourid}<{self.guid}>" if self.guid else str(self.fourid)
        return f"{self.fourid}{{{self.guid}}}"


def _discover_steinberg_vst3_xmls() -> list[Path]:
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return []
    base = Path(appdata) / "Steinberg"
    if not base.is_dir():
        return []
    # Prefer newest Cubase Pro cache first, then fallback to older/Elements caches
    found = sorted(
        base.glob("Cubase*/Cubase*VST3 Cache/vst3plugins.xml"),
        key=lambda p: p.as_posix(),
        reverse=True,
    )
    return [p for p in found if p.is_file()]


def _make_vst2_compat_guid(fourid: int, stem: str) -> str:
    """Build Steinberg/REAPER 32-hex VST2-in-VST3 FUID: 'VST' + u32_be(fourid) + lower(stem)[:9], NUL-padded."""
    raw = bytearray(16)
    raw[0:3] = b"VST"
    raw[3:7] = (fourid & 0xFFFFFFFF).to_bytes(4, "big")
    clean = re.sub(r"[^a-z0-9 ]+", "", stem.replace("_", " ").lower()).encode("ascii", errors="ignore")[:9]
    raw[7 : 7 + len(clean)] = clean
    return raw.hex().upper()


def _extract_vst2_fourid_from_guid(guid: str) -> int | None:
    """Extract 4-byte VST2 uniqueID from a '565354...' ('VST' + 4CC + name) wrapper FUID."""
    if len(guid) == 32 and guid.startswith("565354"):
        try:
            return int(guid[6:14], 16)
        except ValueError:
            return None
    return None


class VstCatalog:
    """In-memory index of installed VST3 & VST2 plugins keyed by 32-hex FUID, VST2 fourid, and normalized name."""

    def __init__(self) -> None:
        self.by_guid: dict[str, VstCatalogEntry] = {}
        self.by_name: dict[str, VstCatalogEntry] = {}
        self.by_vst2_fourid: dict[int, VstCatalogEntry] = {}
        self.custom_remap: dict[str, str] = {}  # normalized source guid/name -> target guid/name

    @classmethod
    def load_default(
        cls,
        vst_ini: Path | None = DEFAULT_REAPER_VST_INI,
        studio_inventory: Path | None = DEFAULT_STUDIO_VST_INVENTORY,
        include_steinberg_cache: bool = True,
        plugin_map: Path | None = None,
    ) -> VstCatalog:
        cat = cls()
        # 1. REAPER caches first (exact fourid + REAPER dll_name + display name for both VST3 and VST2)
        seen_inis: set[Path] = set()
        candidates: list[Path] = []
        if vst_ini and vst_ini.is_file():
            candidates.append(vst_ini.resolve())
        appdata = os.environ.get("APPDATA")
        if appdata:
            app_ini = Path(appdata) / "REAPER" / "reaper-vstplugins64.ini"
            if app_ini.is_file():
                candidates.append(app_ini.resolve())
        for ini_p in candidates:
            if ini_p not in seen_inis:
                seen_inis.add(ini_p)
                cat.load_reaper_vst_ini(ini_p)
        # 2. Steinberg Cubase VST3 XML caches (fills any GUID missing from REAPER ini)
        if include_steinberg_cache:
            for xml_path in _discover_steinberg_vst3_xmls():
                cat.load_steinberg_vst3_xml(xml_path)
        # 3. Studio inventory fallback
        if studio_inventory and studio_inventory.is_file():
            cat.load_studio_inventory(studio_inventory)
        # 4. Optional user plugin remap table (explicit path or C2R_PLUGIN_MAP env var)
        map_path = plugin_map or (Path(os.environ["C2R_PLUGIN_MAP"]) if os.environ.get("C2R_PLUGIN_MAP") else None)
        if map_path and map_path.is_file():
            cat.load_plugin_map(map_path)
        return cat

    def load_plugin_map(self, map_path: Path) -> int:
        """Load optional JSON/YAML mapping from legacy GUID or plugin name to installed target GUID/name."""
        try:
            raw = yaml.safe_load(map_path.read_text(encoding="utf-8")) or {}
        except Exception:
            return 0
        if not isinstance(raw, dict):
            return 0
        count = 0
        for src, dst in raw.items():
            if not isinstance(src, str) or not isinstance(dst, str):
                continue
            s_clean = src.strip()
            d_clean = dst.strip()
            if not s_clean or not d_clean:
                continue
            if re.fullmatch(r"[0-9A-Fa-f]{32}", s_clean):
                self.custom_remap[s_clean.upper()] = d_clean
            else:
                self.custom_remap[_norm_name(s_clean)] = d_clean
            count += 1
        return count

    def load_reaper_vst_ini(self, ini_path: Path) -> int:
        count = 0
        text = ini_path.read_text(encoding="utf-8", errors="replace")
        # Pass 1a: VST3 entries `Foo.vst3=ts,fourid{GUID,DisplayName[!!!VSTi]`
        pat_vst3 = re.compile(r"^([^=\r\n]+\.vst3)=[^,]+,(\d+)\{([0-9A-Fa-f]{32})(?:,(.*)|(.*))$")
        # Pass 1b: VST2 entries `Foo.dll=ts,fourid,DisplayName[!!!VSTi]` (supports optional signed int32)
        pat_vst2 = re.compile(r"^([^=\r\n]+\.dll)=[^,]+,(-?\d+),(.*)$", re.IGNORECASE)
        for line in text.splitlines():
            sline = line.strip()
            m = pat_vst3.match(sline)
            if m:
                dll_name = m.group(1).strip()
                fourid = int(m.group(2))
                guid = m.group(3).upper()
                raw_disp = (m.group(4) if m.group(4) is not None else (m.group(5) or "")).strip()
                is_inst = raw_disp.endswith("!!!VSTi")
                disp = raw_disp.removesuffix("!!!VSTi").strip()
                if not disp:
                    disp = Path(dll_name).stem.replace("_", " ").strip()
                entry = VstCatalogEntry(
                    dll_name=dll_name,
                    fourid=fourid,
                    guid=guid,
                    display_name=disp,
                    is_instrument=is_inst,
                    is_vst2=False,
                )
                if guid not in self.by_guid:
                    self.by_guid[guid] = entry
                    count += 1
                self._register_name_aliases(entry)
                continue

            m2 = pat_vst2.match(sline)
            if m2:
                dll_name = m2.group(1).strip()
                fourid = int(m2.group(2)) & 0xFFFFFFFF
                raw_disp = m2.group(3).strip()
                is_inst = raw_disp.endswith("!!!VSTi")
                disp = raw_disp.removesuffix("!!!VSTi").strip()
                if not disp:
                    disp = Path(dll_name).stem.replace("_", " ").strip()
                compat_guid = _make_vst2_compat_guid(fourid, Path(dll_name).stem)
                entry2 = VstCatalogEntry(
                    dll_name=dll_name,
                    fourid=fourid,
                    guid=compat_guid,
                    display_name=disp,
                    is_instrument=is_inst,
                    is_vst2=True,
                )
                if fourid != 0 and fourid not in self.by_vst2_fourid:
                    self.by_vst2_fourid[fourid] = entry2
                    count += 1
                if compat_guid not in self.by_guid:
                    self.by_guid[compat_guid] = entry2
                self._register_name_aliases(entry2)
        # Pass 2: index IPluginCompatibility & moduleinfo.json redirects
        compat_pat = re.compile(
            r"^([0-9A-Fa-f]{32})=([0-9A-Fa-f]{32})\s*-\s*([^\s/]+)/(?:IPluginCompatibility|moduleinfo\.json)$"
        )
        for line in text.splitlines():
            cm = compat_pat.match(line.strip())
            if not cm:
                continue
            old_guid = cm.group(1).upper()
            new_guid = cm.group(2).upper()
            if old_guid not in self.by_guid and new_guid in self.by_guid:
                self.by_guid[old_guid] = self.by_guid[new_guid]
                count += 1
        return count

    def load_steinberg_vst3_xml(self, xml_path: Path) -> int:
        """Load Steinberg vst3plugins.xml mapping exact Audio Module Class CID -> Name/Vendor/Instrument."""
        try:
            tree = ET.parse(xml_path)
        except Exception:
            return 0
        root = tree.getroot()
        count = 0
        for plug_el in root.findall("plugin"):
            raw_path = (plug_el.findtext("path") or "").strip()
            # Extract .vst3 filename (handles both single-file and bundle .../Foo.vst3/Contents/x86_64-win/Foo.vst3)
            dll_name = Path(raw_path).name if raw_path else ""
            plug_vendor = (plug_el.findtext("vendor") or "").strip()

            for cls_el in plug_el.findall("class"):
                cat_txt = (cls_el.findtext("category") or "").strip()
                if cat_txt != "Audio Module Class":
                    continue
                cid = (cls_el.findtext("cid") or "").strip().upper()
                if len(cid) != 32:
                    continue
                name = (cls_el.findtext("name") or "").strip()
                vendor = (cls_el.findtext("vendor") or plug_vendor).strip()
                subcats = (cls_el.findtext("subCategories") or "").strip()
                is_inst = "Instrument" in subcats and "Fx" not in subcats.split("|")[0]
                disp = f"{name} ({vendor})" if (name and vendor) else (name or cid[:12])

                entry = VstCatalogEntry(
                    dll_name=dll_name or f"{name}.vst3",
                    fourid=0,
                    guid=cid,
                    display_name=disp,
                    is_instrument=is_inst,
                )
                if cid not in self.by_guid:
                    self.by_guid[cid] = entry
                    count += 1
                self._register_name_aliases(entry)

                # Also index compatibility UIDs redirecting to the installed plugin's active CID
                compat = cls_el.find("compatibility")
                if compat is not None:
                    for cuid_el in compat.findall("compatUID"):
                        cuid = (cuid_el.text or "").strip().upper()
                        if len(cuid) == 32 and cuid not in self.by_guid:
                            self.by_guid[cuid] = entry
        return count

    def load_studio_inventory(self, inv_path: Path) -> int:
        try:
            payload = json.loads(inv_path.read_text(encoding="utf-8"))
        except Exception:
            return 0
        count = 0
        for item in payload.get("items") or []:
            if item.get("kind") != "vst3":
                continue
            name = str(item.get("name") or "").strip()
            path_str = str(item.get("path") or "")
            dll_name = Path(path_str).name if path_str else f"{name}.vst3"
            key = _norm_name(name)
            if key and key not in self.by_name:
                self.by_name[key] = VstCatalogEntry(
                    dll_name=dll_name,
                    fourid=0,
                    guid="",
                    display_name=name,
                    is_instrument=False,
                )
                count += 1
        return count

    def _register_name_aliases(self, entry: VstCatalogEntry) -> None:
        base_disp = re.sub(r"\s*\([^)]*\)\s*$", "", entry.display_name).strip()
        # Strip trailing "(18 out)" / "(64 out)" suffixes used by REAPER VST2 display names
        base_disp_no_out = re.sub(r"\s*\(\d+\s+out\)\s*$", "", base_disp, flags=re.IGNORECASE).strip()
        base_disp_no_vendor = re.sub(r"\s*\([^)]*\)\s*$", "", base_disp_no_out).strip()
        stem = Path(entry.dll_name).stem
        stem_no_x64 = re.sub(r"[_\s-]+x64$", "", stem, flags=re.IGNORECASE).strip()
        for alias in (entry.display_name, base_disp, base_disp_no_out, base_disp_no_vendor, stem, stem_no_x64):
            k = _norm_name(alias)
            if not k:
                continue
            # Prefer installed REAPER VST3 (fourid != 0 and not is_vst2) over VST2 or uncached XML entries
            prev = self.by_name.get(k)
            if prev is None:
                self.by_name[k] = entry
            elif prev.fourid == 0 and entry.fourid != 0:
                self.by_name[k] = entry
            elif prev.is_vst2 and not entry.is_vst2 and entry.fourid != 0:
                self.by_name[k] = entry

    def resolve(self, guid: str, name: str, is_instrument_hint: bool = False) -> VstCatalogEntry:
        clean_guid = guid.strip().upper().replace("-", "")
        nk = _norm_name(name)

        # 0. Optional user-provided custom remap override
        if self.custom_remap:
            remap_target = self.custom_remap.get(clean_guid) or self.custom_remap.get(nk)
            if remap_target:
                rt_up = remap_target.strip().upper()
                if rt_up in self.by_guid:
                    return self.by_guid[rt_up]
                rt_nk = _norm_name(remap_target)
                if rt_nk in self.by_name:
                    return self.by_name[rt_nk]

        if len(clean_guid) == 32 and clean_guid in self.by_guid:
            hit = self.by_guid[clean_guid]
            # If matched only via legacy Steinberg cache (fourid==0), prefer an installed REAPER entry
            # for the same DLL/plugin name (e.g. Ample Sound v3 FUID -> installed v4 JUCE VST3)
            if hit.fourid == 0:
                for alias in (Path(hit.dll_name).stem, hit.display_name, name):
                    ak = _norm_name(alias)
                    cand = self.by_name.get(ak)
                    if cand is not None and cand.fourid != 0 and cand.is_instrument == hit.is_instrument:
                        return cand
            return hit

        # 1b. VST2-in-VST3 wrapper FUID ('565354' + 4B uniqueID + lowercased name) -> match installed REAPER VST2 .dll
        vst2_fid = _extract_vst2_fourid_from_guid(clean_guid)
        if vst2_fid is not None and vst2_fid in self.by_vst2_fourid:
            return self.by_vst2_fourid[vst2_fid]

        if nk in self.by_name:
            hit = self.by_name[nk]
            if not hit.guid and len(clean_guid) == 32:
                return VstCatalogEntry(
                    dll_name=hit.dll_name,
                    fourid=hit.fourid,
                    guid=clean_guid,
                    display_name=hit.display_name,
                    is_instrument=hit.is_instrument or is_instrument_hint,
                    is_vst2=hit.is_vst2,
                )
            return hit

        safe_dll = f"{name}.vst3" if name else f"{clean_guid[:8]}.vst3"
        return VstCatalogEntry(
            dll_name=safe_dll,
            fourid=0,
            guid=clean_guid,
            display_name=name or clean_guid[:12],
            is_instrument=is_instrument_hint,
        )


def _norm_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", name.lower())
