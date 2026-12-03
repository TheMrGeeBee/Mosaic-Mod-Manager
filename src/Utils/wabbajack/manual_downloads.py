"""Finding archives the user downloaded by hand in their browser.

Real modlists ship many archives as ``ManualDownloader`` entries -- in a
2026-10-07 sample of 12 gallery lists, 279 of 303 manual entries pointed at
LoversLab (Wabbajack itself no longer logs in there), the rest at MediaFire,
Mega, GitHub and Yandex. The user downloads those in their own browser; this
module finds the result in their download folders (the system Downloads
folder, plus Mosaic's extra download locations) by exact size first and
Wabbajack hash second, so a file already downloaded earlier is picked up
without asking.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import wabbajack_hash
from .wabbajack_hash import hash_file, hashes_match

# Browsers' in-progress download names: never a finished file.
_PARTIAL_SUFFIXES = (".part", ".crdownload", ".download", ".partial", ".tmp")


def download_folders() -> "list[Path]":
    """Where the user's browser downloads land: the system Downloads folder
    (always -- the browser saves there whatever Mosaic's Downloads panel is
    set to show), plus Mosaic's extra download locations. Existing folders
    only, without duplicates."""
    from Utils.downloads.download_locations import (
        get_default_downloads_dir,
        load_extra_download_locations,
    )
    folders: "list[Path]" = []
    try:
        folders.append(Path(get_default_downloads_dir()))
    except Exception:
        pass
    try:
        folders += [Path(p) for p in load_extra_download_locations()]
    except Exception:
        pass
    out, seen = [], set()
    for f in folders:
        try:
            key = f.resolve()
        except OSError:
            continue
        if key not in seen and f.is_dir():
            seen.add(key)
            out.append(f)
    return out


class DownloadFinder:
    """Looks for one archive in some folders. Each candidate file (same size,
    not a partial download) is hashed once; a later :meth:`find` only looks
    at files that are new or changed since, so it's cheap to call every
    second while the user downloads."""

    def __init__(self, size: int, expected_hash: str, folders: "list[Path]"):
        self.size = int(size or 0)
        self.expected_hash = expected_hash
        self.folders = list(folders)
        self._checked: "dict[Path, tuple[int, float]]" = {}

    def find(self) -> "Path | None":
        if self.size <= 0 or not self.expected_hash:
            return None
        for folder in self.folders:
            try:
                entries = list(folder.iterdir())
            except OSError:
                continue
            for p in entries:
                if p.name.lower().endswith(_PARTIAL_SUFFIXES):
                    continue
                try:
                    st = p.stat()
                except OSError:
                    continue
                if not p.is_file() or st.st_size != self.size:
                    continue
                stamp = (st.st_size, st.st_mtime)
                if self._checked.get(p) == stamp:
                    continue
                self._checked[p] = stamp
                try:
                    if hashes_match(self.expected_hash, hash_file(p)):
                        return p
                except OSError:
                    continue
        return None


@dataclass(frozen=True)
class PickCheck:
    """What a hand-picked file turned out to be (see :func:`check_picked_file`)."""
    ok: bool                 # the file is the archive asked for
    size: int                # the picked file's size in bytes
    other: object = None     # another archive of the modlist the file is, if any


def check_picked_file(archive, path: "str | Path", others=()) -> PickCheck:
    """Check a file the user chose for ``archive``.

    A wrong file is usually another version of the right one: a download
    page that now serves a newer release than the list was built with, or
    a list that uses two versions of the same mod (the VtMB "Fashionista -
    Steam" list needs both BLOODLINES_EXTREME 2.2.11 and v2.2.12, from the
    same ModDB link). So beyond yes/no this says which of ``others`` (the
    list's other archives) the file is, so the user can be told what they
    picked.

    The hash decides, as it does for the install itself: a list that records
    a wrong size still gets the file it names. The digest is remembered for
    this run (``cached_hash_file``, not written beside the file), so the
    install's own check of the same file doesn't read it a second time."""
    picked = Path(path)
    size = picked.stat().st_size
    # Through the module, not a name imported here: tests slow it down.
    digest = wabbajack_hash.cached_hash_file(picked, persist=False)
    if hashes_match(archive.hash, digest):
        return PickCheck(True, size)
    other = next((a for a in others if a.hash and a.hash != archive.hash
                  and hashes_match(a.hash, digest)), None)
    return PickCheck(False, size, other)


def find_downloaded(archive, folders: "list[Path] | None" = None) -> "Path | None":
    """``archive`` (a modlist ``Archive``) if it's already in the download
    folders, verified by size and hash; else None."""
    return DownloadFinder(archive.size, archive.hash,
                          download_folders() if folders is None else folders).find()


class MultiDownloadFinder:
    """Watch one set of folders for *any* of several pending archives.

    :class:`DownloadFinder` is built for a single archive, which forces the
    manual-download flow to be strictly serial: archive 5 sitting in the
    Downloads folder is invisible until its turn comes, and one archive that
    never arrives blocks every other. A real list makes that costly -- the
    VtMB "Fashionista - Steam" list has 77 manual archives.

    Each candidate file is hashed at most once per (size, mtime), and only
    when its size matches something still pending, so watching 77 archives
    costs about the same as watching one.
    """

    def __init__(self, archives, folders: "list[Path]", *,
                 cache_dir: "Path | None" = None):
        """*cache_dir* is the game's download cache. An earlier install moved
        the manual archives it found there (``_adopt_into_cache``), so the
        first scan looks there too, the way the install itself does."""
        # hash -> archive, for everything still wanted
        self._pending = {a.hash: a for a in archives if a.hash and (a.size or 0) > 0}
        self._by_size: "dict[int, list]" = {}
        for a in self._pending.values():
            self._by_size.setdefault(int(a.size), []).append(a)
        self.folders = list(folders)
        self._checked: "dict[Path, tuple[int, float]]" = {}
        self._cache_dir = Path(cache_dir) if cache_dir else None
        self._cache_root = self._cache_dir

    def recheck_cache(self) -> None:
        """Look in the download cache again on the next scan. The cache is
        read once because only an install adds to it -- but an install that
        ran (and then stopped) moved the manual archives it found there."""
        self._cache_dir = self._cache_root

    def _find_in_cache(self, on_checking: Callable[[Path], None] | None = None
                       ) -> "dict[str, Path]":
        """Pending archives already in the download cache, by the name the
        install stores them under (checked with the install's own test, so
        the two agree). Runs once: the cache only grows during an install."""
        cache, self._cache_dir = self._cache_dir, None
        if cache is None or not cache.is_dir():
            return {}
        from .wabbajack_install import _cached  # lazy: that module imports this one
        hits: "dict[str, Path]" = {}
        for archive in list(self._pending.values()):
            try:
                path = _cached(archive, cache, on_checking=on_checking)
            except OSError:
                path = None
            if path is not None:
                hits[archive.hash] = path
                self.resolve(archive)
        # Keep what was hashed (in the folder's .mosaic_hashes.json), so the
        # install and the next run don't read those archives again.
        from .wabbajack_hash import flush_hash_cache
        flush_hash_cache()
        return hits

    def pending(self) -> list:
        """Archives not yet found, in no particular order."""
        return list(self._pending.values())

    def resolve(self, archive, path: "Path | None" = None) -> None:
        """Drop *archive* from the watch set — found elsewhere, or skipped."""
        self._pending.pop(archive.hash, None)
        same = self._by_size.get(int(archive.size or 0))
        if same:
            remaining = [a for a in same if a.hash != archive.hash]
            if remaining:
                self._by_size[int(archive.size or 0)] = remaining
            else:
                self._by_size.pop(int(archive.size or 0), None)

    def find_any(self, on_checking: Callable[[Path | None], None] | None = None
                 ) -> "dict[str, Path]":
        """Scan once; return ``{archive.hash: path}`` for newly found files.

        Found archives are removed from the watch set, so a later call only
        looks for what is still outstanding. If given, *on_checking* receives
        each path just before hashing and None when the scan exits.
        """
        try:
            return self._find_any(on_checking)
        finally:
            if on_checking is not None:
                on_checking(None)

    def _find_any(self, on_checking: Callable[[Path], None] | None) -> "dict[str, Path]":
        hits = self._find_in_cache(on_checking)
        if not self._pending:
            return hits
        for folder in self.folders:
            try:
                entries = list(folder.iterdir())
            except OSError:
                continue
            for p in entries:
                if not self._pending:
                    return hits
                if p.name.lower().endswith(_PARTIAL_SUFFIXES):
                    continue
                try:
                    st = p.stat()
                except OSError:
                    continue
                if not p.is_file():
                    continue
                candidates = self._by_size.get(st.st_size)
                if not candidates:
                    continue
                stamp = (st.st_size, st.st_mtime)
                if self._checked.get(p) == stamp:
                    continue
                self._checked[p] = stamp
                if on_checking is not None:
                    on_checking(p)
                try:
                    digest = hash_file(p)
                except OSError:
                    continue
                for archive in list(candidates):
                    if archive.hash in self._pending and hashes_match(archive.hash, digest):
                        hits[archive.hash] = p
                        self.resolve(archive)
                        break
        return hits
