"""
depot_manifest.py
The files a Steam install shipped with, read from Steam's own depot manifests.

Steam keeps the manifest of every installed depot in ``depotcache/`` as
``<depot>_<manifest>.manifest``. The client stores them with the file names
already decrypted, so the list of vanilla files can be read without a login.

Format: sections of ``<uint32 magic><uint32 length><payload>``; the section
with ``_PAYLOAD_MAGIC`` holds a protobuf ``ContentManifestPayload`` whose
field 1 repeats ``FileMapping {1: filename, 3: flags}``.
"""

from __future__ import annotations

import struct
from pathlib import Path

_PAYLOAD_MAGIC = 0x71F617D0
_FLAG_DIRECTORY = 64


def _varint(buf: bytes, i: int) -> "tuple[int, int]":
    result = shift = 0
    while True:
        byte = buf[i]
        i += 1
        result |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            return result, i


def _fields(buf: bytes):
    i = 0
    while i < len(buf):
        key, i = _varint(buf, i)
        field, wire = key >> 3, key & 7
        if wire == 0:
            value, i = _varint(buf, i)
        elif wire == 1:
            value, i = buf[i:i + 8], i + 8
        elif wire == 5:
            value, i = buf[i:i + 4], i + 4
        elif wire == 2:
            size, i = _varint(buf, i)
            value, i = buf[i:i + size], i + size
        else:
            raise ValueError(f"unsupported wire type {wire}")
        yield field, wire, value


def manifest_files(data: bytes) -> "list[str] | None":
    """The files (not directories) a manifest lists, as posix paths in the
    manifest's own case. None when it can't be read or lists no file."""
    try:
        magic, size = struct.unpack_from("<II", data, 0)
        if magic != _PAYLOAD_MAGIC or size == 0 or len(data) < 8 + size:
            return None             # cut short: a partial list is no list
        out: list[str] = []
        for field, wire, value in _fields(data[8:8 + size]):
            if field != 1 or wire != 2:
                continue
            name, flags = None, 0
            for f, w, v in _fields(value):
                if f == 1 and w == 2:
                    name = v.decode("utf-8")
                elif f == 3 and w == 0:
                    flags = v
            if name and not flags & _FLAG_DIRECTORY:
                out.append(name.replace("\\", "/"))
        return out or None
    except (struct.error, IndexError, ValueError, UnicodeDecodeError):
        return None


def _depotcache_dirs(game_root: Path) -> "list[Path]":
    from Utils.steam.depot_versions import steam_roots
    from Utils.wine_proton.steam_finder import library_steamapps_for
    dirs = [r / "depotcache" for r in steam_roots()]
    steamapps = library_steamapps_for(game_root)
    if steamapps is not None:
        dirs.append(steamapps / "depotcache")
    return [d for d in dirs if d.is_dir()]


def installed_files(game_root: "str | Path", app_id: str) -> "frozenset[str] | None":
    """Lowercased posix paths of every file the installed depots ship.

    None unless every installed depot's manifest is found and read: a partial
    list would make vanilla files look like leftovers.
    """
    from Utils.steam.depot_versions import read_installed_depots
    game_root = Path(game_root)
    try:
        depots = read_installed_depots(game_root, app_id)
    except OSError:
        return None
    if not depots:
        return None
    caches = _depotcache_dirs(game_root)
    files: set[str] = set()
    for depot, manifest in depots.items():
        names = None
        for cache in caches:
            path = cache / f"{depot}_{manifest}.manifest"
            if path.is_file():
                try:
                    names = manifest_files(path.read_bytes())
                except OSError:
                    names = None
                if names is not None:
                    break
        if names is None:
            return None
        files.update(n.lower() for n in names)
    return frozenset(files)
