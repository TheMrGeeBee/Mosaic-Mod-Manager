"""The file lists of Bloodlines' own pack archives (Vampire/pack*.vpk).

Not Valve's later VPK: each pack ends with a 9-byte footer (file count, the
directory's offset, a flag byte), and the directory holds one entry per file:
a 4-byte name length, the name, then 4-byte offset and size. Only the names
are read here, so Mosaic can tell where a game file lives.
"""

from __future__ import annotations

import struct
from pathlib import Path

_FOOTER = 9
_MAX_NAME = 1024


def vpk_names(path: Path) -> "list[str]":
    """The lowercased file paths in one pack, or [] for one that isn't a pack
    this reader understands (it is only a hint, never needed)."""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            if size < _FOOTER:
                return []
            f.seek(size - _FOOTER)
            count, offset, flag = struct.unpack("<IIB", f.read(_FOOTER))
            if flag:                # pack010: the game's folder list, no files
                return []
            if offset > size - _FOOTER or count > (size - _FOOTER - offset) // 12:
                return []
            f.seek(offset)
            data = f.read(size - _FOOTER - offset)
    except OSError:
        return []
    names, pos = [], 0
    for _ in range(count):
        if pos + 4 > len(data):
            return []
        (length,) = struct.unpack_from("<I", data, pos)
        if length > _MAX_NAME or pos + 4 + length + 8 > len(data):
            return []
        names.append(data[pos + 4:pos + 4 + length].decode("latin-1")
                     .replace("\\", "/").lower())
        pos += 4 + length + 8
    return names


def game_files(vanilla_dir: Path) -> "frozenset[str]":
    """Every file of the game's own content, lowercased and relative to
    *vanilla_dir*: the packs' contents and the loose files beside them."""
    out: "set[str]" = set()
    try:
        packs = sorted(vanilla_dir.glob("[pP][aA][cC][kK]*.[vV][pP][kK]"))
    except OSError:
        return frozenset()
    for pack in packs:
        out.update(vpk_names(pack))
    for path in vanilla_dir.rglob("*"):
        try:
            if path.is_file() and path.parent != vanilla_dir:
                out.add(path.relative_to(vanilla_dir).as_posix().lower())
        except OSError:
            continue
    return frozenset(out)
