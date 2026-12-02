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

from .wabbajack_gallery import (
    GalleryError,
    GalleryModlist,
    load_gallery,
    local_file_for,
)

_UPDATE_REFRESH_AGE = 5 * 60


def cached_gallery(log, **kwargs) -> "list[GalleryModlist]":
    """Load the same cache used by the Wabbajack browser."""
    from Utils.config_paths import get_config_dir

    return load_gallery(get_config_dir() / "wabbajack" / "gallery.json", log=log, **kwargs)


def profile_gallery_update(info, game_name, log):
    """``(gallery entry, update)`` for a profile's list, from one gallery load.
    An update found in the cache is taken as is; otherwise the gallery is
    refetched when the cache is a few minutes old, and a failed refetch raises
    instead of answering "newest" from a stale cache. "Not found" is never
    answered from a gallery missing a repository that failed to load."""
    def refresh_if(entries, age, incomplete):
        entry, update = find_gallery_update(info, entries, game_name)
        # A list missing from a cache a failed repository left incomplete is
        # refetched at once; from a complete one, "not found" can stand.
        return ((entry is None and incomplete)
                or (age >= _UPDATE_REFRESH_AGE and update is None))

    report: dict = {}
    entries = cached_gallery(log, refresh_if=refresh_if, fallback=False, report=report)
    found = find_gallery_update(info, entries, game_name)
    if found[0] is None and report.get("incomplete"):
        raise GalleryError("couldn't load every Wabbajack gallery repository")
    return found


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
    return find_gallery_update(info, entries, game_name)[1]


def find_gallery_update(info: "dict | None", entries: "list[GalleryModlist]",
                        game_name: "str | None" = None
                        ) -> "tuple[GalleryModlist | None, dict | None]":
    """The matching gallery entry and any available update for it."""
    entry = gallery_entry_for(info, entries, game_name)
    if entry is None:
        return None, None
    installed = str((info or {}).get("version") or "")
    if not newer_version(installed, entry.version):
        return entry, None
    return entry, {"name": (info or {}).get("name") or entry.title, "title": entry.title,
                   "installed": installed, "latest": entry.version}
