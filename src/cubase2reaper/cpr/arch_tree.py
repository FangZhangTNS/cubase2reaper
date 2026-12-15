"""Steinberg ARCH big-endian serialized object-tree parser (with fast leaf-node skipping)."""

from __future__ import annotations

from dataclasses import dataclass, field
import struct

# Concrete classes whose internal bodies do NOT contain structural child tracks/events/clips
# that the tree walker needs to descend into. Jumping directly to node.end skips hundreds of MB
# of VST3 state blobs / hitpoints / MIDI note streams in O(1).
OPAQUE_LEAF_CLASSES = frozenset(
    {
        "MInstrumentTrack",
        "MAudioTrack",
        "MMidiTrack",
        "MTrack",
        "FAttributes",
        "CmString",
        "CmBitSet",
        "FMemoryStream",
        "PTrackIconData",
        "MTrackVariationCollection",
        "MTrackVariation",
        "PChordTrackParam",
        "PDrumMapPool",
        "PMarkerAttributeSettings",
        "PSnaMidiSetup",
        "PControllerAutomationSetup",
        "UColorSet",
        "ChordPadsModelCubaseWrapper",
        "ScaleNoteAssistantObject",
        "VisibilitySyncGroupSettings",
        "VisibilityConfigurations",
        "EditorTrackListConfigurations",
        "SNADynamicDefinition",
        "PSNAParamSelection",
        "PControllerLaneSetup",
        "MHitPointEvent",
        "ElastiquePreset",
        "AXtProjectAudioEvent",
        "AXtProjectTrackEvent",
        "AudioFile",
        "AClusterSegment",
        "FNPath",
        "PGridDefinition",
        "MFadeIn",
        "MFadeOut",
        "MParamEvent",
        "MAutomationTrack",
        "MMidiPart",
    }
)


@dataclass(slots=True)
class ArchNode:
    cls: str
    ver: int
    tag: int
    start: int
    size: int
    end: int
    children: list[ArchNode] = field(default_factory=list)
    parent: ArchNode | None = None

    def find_children(self, cls_name: str) -> list[ArchNode]:
        return [c for c in self.children if c.cls == cls_name]

    def find_first(self, cls_name: str) -> ArchNode | None:
        for c in self.children:
            if c.cls == cls_name:
                return c
        return None

    def walk(self) -> list[ArchNode]:
        out: list[ArchNode] = [self]
        for c in self.children:
            out.extend(c.walk())
        return out


def _is_valid_class_name(raw: bytes) -> bool:
    if not raw or not (65 <= raw[0] <= 90 or 97 <= raw[0] <= 122):
        return False
    for b in raw:
        if not ((48 <= b <= 57) or (65 <= b <= 90) or (97 <= b <= 122) or b in (95, 58)):
            return False
    return True


def parse_arch_tree(
    data: bytes,
    arch_body_start: int,
    arch_size: int,
    is_64bit: bool = False,
) -> tuple[ArchNode, list[ArchNode]]:
    """Rebuild the structural object tree of a Steinberg ARCH chunk (32-bit RIFF or 64-bit RIF2).

    Skips opaque leaf payloads (mixer/VST3 blobs, MIDI note streams, hitpoints) in O(1)
    so even 1 GB+ .cpr projects parse in milliseconds.
    """
    A = arch_body_start
    E = min(len(data), A + arch_size)
    classes: dict[int, tuple[str, int]] = {}
    nodes: list[ArchNode] = []

    tag_sz = 8 if is_64bit else 4
    sz_sz = 8 if is_64bit else 4
    tag_fmt = ">Q" if is_64bit else ">I"
    sz_fmt = ">Q" if is_64bit else ">I"
    cls_def_tag = 0xFFFFFFFFFFFFFFFF if is_64bit else 0xFFFFFFFF
    cls_abs_tag = 0xFFFFFFFFFFFFFFFE if is_64bit else 0xFFFFFFFE
    ref_msb = 0x8000000000000000 if is_64bit else 0x80000000
    ref_mask = 0x7FFFFFFFFFFFFFFF if is_64bit else 0x7FFFFFFF

    j = A
    min_hdr = tag_sz + sz_sz
    while j < E - min_hdr:
        v = struct.unpack_from(tag_fmt, data, j)[0]
        if v == cls_def_tag:
            name_len = struct.unpack_from(">I", data, j + tag_sz)[0]
            name_start = j + tag_sz + 4
            sz_pos = name_start + name_len + 2
            if 2 <= name_len < 96 and sz_pos + sz_sz <= E and data[name_start + name_len - 1] == 0:
                raw_name = data[name_start : name_start + name_len - 1]
                if _is_valid_class_name(raw_name):
                    cname = raw_name.decode("ascii")
                    ver = struct.unpack_from(">H", data, name_start + name_len)[0]
                    body_sz = struct.unpack_from(sz_fmt, data, sz_pos)[0]
                    body_start = sz_pos + sz_sz
                    body_end = body_start + body_sz
                    if ver <= 64 and body_end <= E:
                        classes[j - A] = (cname, ver)
                        nodes.append(
                            ArchNode(
                                cls=cname,
                                ver=ver,
                                tag=j,
                                start=body_start,
                                size=body_sz,
                                end=body_end,
                            )
                        )
                        j = body_end if cname in OPAQUE_LEAF_CLASSES else body_start
                        continue
        elif v == cls_abs_tag:
            name_len = struct.unpack_from(">I", data, j + tag_sz)[0]
            name_start = j + tag_sz + 4
            end_decl = name_start + name_len + 2
            if 2 <= name_len < 96 and end_decl <= E and data[name_start + name_len - 1] == 0:
                raw_name = data[name_start : name_start + name_len - 1]
                if _is_valid_class_name(raw_name):
                    ver = struct.unpack_from(">H", data, name_start + name_len)[0]
                    if ver <= 64:
                        if j > A:
                            classes[j - A] = (raw_name.decode("ascii"), ver)
                        j = end_decl
                        continue
        elif (v & ref_msb) and (v & ref_mask) in classes:
            body_sz = struct.unpack_from(sz_fmt, data, j + tag_sz)[0]
            body_start = j + tag_sz + sz_sz
            body_end = body_start + body_sz
            if body_end <= E:
                cname, ver = classes[v & ref_mask]
                nodes.append(
                    ArchNode(
                        cls=cname,
                        ver=ver,
                        tag=j,
                        start=body_start,
                        size=body_sz,
                        end=body_end,
                    )
                )
                j = body_end if cname in OPAQUE_LEAF_CLASSES else body_start
                continue
        j += 1

    root = ArchNode(cls="ARCH", ver=0, tag=A, start=A, size=E - A, end=E)
    stack: list[ArchNode] = [root]
    for nd in nodes:
        while len(stack) > 1 and not (nd.tag >= stack[-1].start and nd.end <= stack[-1].end):
            stack.pop()
        nd.parent = stack[-1]
        stack[-1].children.append(nd)
        stack.append(nd)
    return root, nodes
