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

    @property
    def rpp_vst_name(self) -> str:
        prefix = "VST3i: " if self.is_instrument else "VST3: "
        if self.display_name.startswith(("VST3i:", "VST3:", "VSTi:", "VST:")):
            return self.display_name
        return f"{prefix}{self.display_name}"

    @property
    def rpp_id_token(self) -> str:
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


class VstCatalog:
    """In-memory index of installed VST3 plugins keyed by 32-hex FUID and normalized name."""

    def __init__(self) -> None:
        self.by_guid: dict[str, VstCatalogEntry] = {}
        self.by_name: dict[str, VstCatalogEntry] = {}

    @classmethod
    def load_default(
        cls,
        vst_ini: Path | None = DEFAULT_REAPER_VST_INI,
        studio_inventory: Path | None = DEFAULT_STUDIO_VST_INVENTORY,
        include_steinberg_cache: bool = True,
    ) -> VstCatalog:
        cat = cls()
        # 1. REAPER caches first (exact fourid + REAPER underscore dll_name + display name)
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
        return cat

    def load_reaper_vst_ini(self, ini_path: Path) -> int:
        count = 0
        text = ini_path.read_text(encoding="utf-8", errors="replace")
        # Matches both standard `Foo.vst3=ts,fourid{GUID,DisplayName[!!!VSTi]`
        # and empty-display entries like `DX7_V.vst3=ts,fourid{GUID!!!VSTi`
        pat = re.compile(r"^([^=\r\n]+\.vst3)=[^,]+,(\d+)\{([0-9A-Fa-f]{32})(?:,(.*)|(.*))$")
        for line in text.splitlines():
            m = pat.match(line.strip())
            if not m:
                continue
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
            )
            if guid not in self.by_guid:
                self.by_guid[guid] = entry
                count += 1
            self._register_name_aliases(entry)
        # Second pass: index IPluginCompatibility & moduleinfo.json redirects
        # (e.g. legacy Kontakt/Pianoteq/Serum/SerumFX FUID -> installed VST3 CID)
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
        for alias in (entry.display_name, base_disp, Path(entry.dll_name).stem):
            k = _norm_name(alias)
            if k and k not in self.by_name:
                self.by_name[k] = entry

    def resolve(self, guid: str, name: str, is_instrument_hint: bool = False) -> VstCatalogEntry:
        clean_guid = guid.strip().upper().replace("-", "")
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

        nk = _norm_name(name)
        if nk in self.by_name:
            hit = self.by_name[nk]
            if not hit.guid and len(clean_guid) == 32:
                return VstCatalogEntry(
                    dll_name=hit.dll_name,
                    fourid=hit.fourid,
                    guid=clean_guid,
                    display_name=hit.display_name,
                    is_instrument=hit.is_instrument or is_instrument_hint,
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
