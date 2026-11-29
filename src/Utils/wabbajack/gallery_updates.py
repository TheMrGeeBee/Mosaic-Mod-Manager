"""Is a newer version of an installed Wabbajack list in the gallery?

A list opened from the gallery is saved as ``<machineURL>.wabbajack`` (see
:func:`wabbajack_gallery.local_file_for`), and the profile records that path
as ``source_file`` along with the list's ``version``. So the gallery entry is
found by file name, not by title: the gallery's title and the list's own name
differ (gallery "Fashionista", list "Fashionista - Steam").
"""
from __future__ import annotations

import re
from pathlib import Path

from .wabbajack_gallery import GalleryModlist, local_file_for


def gallery_entry_for(info: "dict | None", entries: "list[GalleryModlist]",
                      game_name: "str | None" = None) -> "GalleryModlist | None":
    """The gallery entry the profile described by *info* was installed from,
    or None. *game_name* (Mosaic's), when given, skips other games' lists."""
    source = str((info or {}).get("source_file") or "")
    if not source:
        return None
    name = Path(source).name
    for entry in entries:
        if game_name and not entry.for_game(game_name):
            continue
        if local_file_for(entry, "").name == name:
            return entry
    return None


def _version_key(version: str) -> "tuple[int, ...]":
    parts = [int(p) for p in re.findall(r"\d+", version or "")]
    while parts and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def newer_version(installed: str, published: str) -> bool:
    """True when *published* is a later version than *installed*. Versions
    without numbers count as newer only when they differ."""
    installed, published = (installed or "").strip(), (published or "").strip()
    if not published or not installed:
        return False
    a, b = _version_key(installed), _version_key(published)
    if a and b:
        return b > a
    return installed != published


def gallery_update(info: "dict | None", entries: "list[GalleryModlist]",
                   game_name: "str | None" = None) -> "dict | None":
    """``{"name", "title", "installed", "latest"}`` when the gallery has a
    newer version of the list *info* describes, else None."""
    entry = gallery_entry_for(info, entries, game_name)
    if entry is None:
        return None
    installed = str((info or {}).get("version") or "")
    if not newer_version(installed, entry.version):
        return None
    return {"name": (info or {}).get("name") or entry.title, "title": entry.title,
            "installed": installed, "latest": entry.version}
