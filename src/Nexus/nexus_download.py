"""
nexus_download.py
Download manager for files from Nexus Mods CDN.

Handles the full flow:
  1. Resolve CDN links via the API (or from an nxm:// URL)
  2. Stream-download with progress callbacks
  3. Save to the user's Downloads directory (or a custom target)

Usage
-----
    from Nexus.nexus_api import NexusAPI
    from Nexus.nexus_download import NexusDownloader
    from Nexus.nxm_handler import NxmLink

    api = NexusAPI(api_key="...")
    dl  = NexusDownloader(api)

    # Download from an nxm:// link (free user)
    link = NxmLink.parse("nxm://skyrimspecialedition/mods/2014/files/1234?key=abc&expires=999")
    path = dl.download_from_nxm(link, progress_cb=lambda cur, total: print(f"{cur}/{total}"))

    # Direct download (premium user)
    path = dl.download_file("skyrimspecialedition", 2014, 1234)
"""

from __future__ import annotations

import os
import re
import threading
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Callable

import requests

from Utils.app_log import app_log
from Utils.ca_bundle import resolve_ca_bundle
from Utils.downloads import archive_claims, bandwidth_limit
from Utils.file_hash import md5_cache_forget, md5_matches

from .nexus_api import NexusAPI, NexusAPIError, NexusDownloadLink
from .nxm_handler import NxmLink

# Default chunk size for streaming downloads (256 KB)
_CHUNK_SIZE = 256 * 1024

# Archive extensions recognised for cache lookups
_ARCHIVE_EXTS = ('.zip', '.7z', '.rar', '.tar.gz', '.tar.bz2', '.tar.xz', '.tar')


def _clean_nexus_stem(stem: str, mod_id_str: str) -> str:
    """Strip the Nexus trailing metadata (``{modId} version timestamp``) from
    an archive stem, returning just the display-name portion.

    Handles both name shapes Nexus produces:
      * manager / CDN, hyphen-joined:
        ``"FDE Ysolda-124787-2-0-1725289331"`` → ``"FDE Ysolda"``
      * newer website "slow download", space-joined (with a random suffix):
        ``"powerofthree's Tweaks 51073 1.16.0 2026-07-12T16-59Z 587RqTEnz"``
        → ``"powerofthree's Tweaks"``

    The mod id is the anchor: everything from the mod-id *token* onward is
    Nexus metadata regardless of the delimiter.  Falls back to the full stem
    if the mod_id isn't present as a delimited token (so an id that merely
    appears inside the name doesn't truncate it).
    """
    if not mod_id_str:
        return stem
    # Match the mod id only as a whole token — bounded by a hyphen, space or
    # underscore (or the string ends), so "51073" inside "Mod510732" won't
    # match.  \b would treat "-" as a boundary but not reliably for digits
    # next to other digits, hence the explicit delimiter class.
    m = re.search(rf'(?:^|[-_ ]){re.escape(mod_id_str)}(?:[-_ ]|$)', stem)
    if m and m.start() > 0:
        # Cut at the delimiter just before the mod id (m.start() points at
        # that delimiter when the id isn't at the very start).
        cut = m.start()
        return stem[:cut].rstrip(' -_')
    return stem


def _fileid_sidecar(archive: Path) -> Path:
    """Return the path of the .fileid sidecar for *archive*."""
    return archive.with_suffix(archive.suffix + ".fileid")


def delete_archive_and_sidecar(archive_path: Path, reason: str = "deleted by Mosaic") -> None:
    """Remove an archive and its .fileid sidecar if present.

    Safe to call even if either file is missing.  Also drops any cached md5
    entry for this path. *reason* goes into the download-cache journal
    (Utils.cache_journal).
    """
    try:
        from Utils.cache_journal import changing
        with changing(archive_path, "removed", reason):
            archive_path.unlink(missing_ok=True)
        _fileid_sidecar(archive_path).unlink(missing_ok=True)
        md5_cache_forget(archive_path)
        archive_claims.release(archive_path)
    except Exception:
        pass


def _read_sidecar_file_id(archive: Path) -> int:
    """Return the file_id stored in the sidecar, or 0 if absent/unreadable."""
    try:
        return int(_fileid_sidecar(archive).read_text(encoding="utf-8").strip())
    except Exception:
        return 0


def _write_sidecar_file_id(archive: Path, file_id: int) -> None:
    """Write *file_id* to the sidecar next to *archive*."""
    try:
        _fileid_sidecar(archive).write_text(str(file_id))
    except Exception:
        pass


# Held while a download takes a file name and while a partial is deleted, so
# neither can happen halfway through the other.
_names_lock = threading.Lock()
# The files being downloaded right now. They are nobody's cached archive and
# nobody's leftover partial, whatever their size: see _find_cached_archive.
# Path -> the download's open file, which tells downloads that used the same
# name one after the other apart.
_in_flight: "dict[str, BinaryIO | None]" = {}


def _in_flight_key(path: Path) -> str:
    return os.path.join(os.path.realpath(path.parent), path.name)


def _create_archive(dest: Path, file_id: int) -> "tuple[Path, BinaryIO]":
    """Create and open *dest* for a new download, as "name (1).zip" and so on
    when the name is taken. Returns the path used and the open file. The file
    counts as in flight until _finish_archive."""
    folder, stem, suffix = dest.parent, dest.stem, dest.suffix
    counter = 1
    with _names_lock:
        while os.path.lexists(dest):
            dest = folder / f"{stem} ({counter}){suffix}"
            counter += 1
        # Before the file exists, so no lookup ever sees it as a cached one.
        key = _in_flight_key(dest)
        _in_flight[key] = None
        try:
            fh = open(dest, "xb")
        except BaseException:
            del _in_flight[key]
            raise
        _in_flight[key] = fh
        if file_id > 0:
            _write_sidecar_file_id(dest, file_id)
        return dest, fh


def _finish_archive(dest: Path, fh: "BinaryIO") -> None:
    """The download that wrote *fh* into *dest* has ended, well or badly. The
    name stays in flight when a newer download has taken it since."""
    key = _in_flight_key(dest)
    with _names_lock:
        if _in_flight.get(key) is fh:
            del _in_flight[key]


def _delete_partial(dest: Path, fh: "BinaryIO", reason: str) -> None:
    """Remove the partial file a download created, unless the name now belongs
    to another file (this one was deleted meanwhile, for example by hand, and
    the name used again). *fh* must still be open, as a closed and deleted
    file's inode number can be given to the new one."""
    with _names_lock:
        try:
            if not os.path.samestat(os.stat(dest), os.fstat(fh.fileno())):
                return
        except FileNotFoundError:
            pass        # gone already; its sidecar may not be
        except OSError:
            return
        delete_archive_and_sidecar(dest, reason)


def _zip_is_intact(path: Path) -> bool:
    """Return True if *path* is a valid, complete ZIP archive.

    Reads only the end-of-central-directory record (last ~22 bytes) so this
    is effectively instant regardless of archive size.  Returns True for
    non-ZIP files so callers skip the check for .7z/.rar/.tar.*

    The "is this a ZIP" test is on CONTENT, not on the filename: Nexus serves
    archives whose extension does not match their container (a RAR uploaded as
    ".zip"). Gating on the extension alone made such a file fail the integrity
    check forever — _find_cached_archive reported it incomplete, the caller
    deleted it as a partial download and re-fetched it, and the replacement was
    identical, so it re-downloaded on every single run. 7z reads it fine by
    content, so the install itself always worked and only the wasted download
    was visible.
    """
    if not path.name.lower().endswith('.zip'):
        return True  # can't cheaply verify; assume OK
    try:
        with open(path, 'rb') as fh:
            magic = fh.read(4)
    except OSError:
        return False
    # Too short to be any archive at all — a zero-byte or stub file is a
    # failed download, not "a format we cannot verify".
    if len(magic) < 4:
        return False
    # PK\x03\x04 (normal) / PK\x05\x06 (empty archive) — anything else is
    # simply not a ZIP, whatever it is called, so there is nothing to verify.
    if magic[:2] != b'PK':
        return True
    try:
        if not zipfile.is_zipfile(path):
            return False
        with zipfile.ZipFile(path, 'r') as z:
            return len(z.infolist()) > 0
    except Exception:
        return False


def _find_cached_archive(
    dl_dir: Path,
    display_name: str,
    expected_size_bytes: int,
    mod_id: int = 0,
    file_id: int = 0,
    expected_md5: str = "",
) -> "tuple[Path | None, bool]":
    """Scan *dl_dir* for an existing archive that matches this mod.

    Matching strategy
    -----------------
    0. If *file_id* > 0: check each archive's ``.fileid`` sidecar for an exact
       match.  This is the most reliable check and short-circuits everything
       else.
    1. If *expected_size_bytes* > 0: find a file whose size is within 1 % of
       the expected value AND whose filename contains the mod ID.  The display
       name is used as an additional hint (substring match) when available.
    2. Fallback (no expected size): find a file whose stem partially matches
       the normalised *display_name*.

    md5 verification
    ----------------
    If *expected_md5* is given, a size/name candidate is only accepted when
    its md5 matches.  Manually-downloaded archives lack the ``.fileid``
    sidecar so this extra check prevents false positives where an unrelated
    archive happens to share the same size and name shape.  The computed
    hash is cached in an ``.md5`` sidecar so repeat lookups don't rehash.

    Partial-download detection
    --------------------------
    If a file whose stem matches the display name exists but its size is
    < 95 % of *expected_size_bytes*, it is treated as an incomplete download
    and returned with ``is_complete=False`` so the caller can delete it.

    Returns
    -------
    (path, is_complete) — both ``None``/``False`` when nothing suitable found.
    """
    _SIZE_TOLERANCE = 0.01   # ±1 % — file is considered complete
    _PARTIAL_CUTOFF  = 0.95  # < 95 % of expected → treat as partial

    norm_name = re.sub(r'[^\w]', '', (display_name or '').lower())
    mod_id_str = str(mod_id) if mod_id > 0 else ""

    try:
        folder = os.path.realpath(dl_dir)
        candidates = [
            f for f in dl_dir.iterdir()
            if any(f.name.lower().endswith(e) for e in _ARCHIVE_EXTS) and f.is_file()
            # A file Mosaic is downloading right now is neither a finished
            # archive nor a leftover partial that may be deleted.
            and os.path.join(folder, f.name) not in _in_flight
        ]
    except Exception:
        return None, False

    # Pass 0: exact file_id match via sidecar (written on every download)
    if file_id > 0:
        for f in candidates:
            if _read_sidecar_file_id(f) == file_id:
                try:
                    actual = f.stat().st_size
                except Exception:
                    continue
                if expected_size_bytes > 0:
                    ratio = actual / expected_size_bytes
                    if ratio >= _PARTIAL_CUTOFF:
                        is_complete = ratio >= (1.0 - _SIZE_TOLERANCE) and _zip_is_intact(f)
                        return f, is_complete
                    # Sidecar matched but file is clearly truncated — treat as partial
                    return f, False
                return f, _zip_is_intact(f)

    best_partial: "Path | None" = None

    for f in candidates:
        # Skip files whose sidecar belongs to a different file_id — they are
        # unambiguously a different download and must never be treated as
        # partials of this one.  This prevents cross-contamination when two
        # files from the same mod (e.g. 76460) are being fetched in parallel
        # and one's filename is a prefix of the other.
        if file_id > 0:
            _sid = _read_sidecar_file_id(f)
            if _sid > 0 and _sid != file_id:
                continue

        try:
            actual = f.stat().st_size
        except Exception:
            continue

        if expected_size_bytes > 0:
            ratio = actual / expected_size_bytes
            if 1.0 - _SIZE_TOLERANCE <= ratio <= 1.0 + _SIZE_TOLERANCE:
                # Size match — also verify the mod ID appears in the filename
                # to prevent false positives with similarly-sized archives from
                # different mods.
                if mod_id_str and mod_id_str not in f.name:
                    continue
                # Use the display name as a loose hint (substring in either
                # direction) to distinguish two files from the same mod with
                # similar sizes.  We intentionally don't require exact equality
                # here because the GraphQL display name and the CDN filename
                # stem often differ (e.g. spaces vs hyphens, or extra suffixes).
                if mod_id_str and norm_name:
                    clean = re.sub(
                        r'[^\w]', '',
                        _clean_nexus_stem(f.stem, mod_id_str).lower()
                    )
                    if clean and norm_name not in clean and clean not in norm_name:
                        continue
                # Size (and optional name hint) match — verify md5 when
                # provided (e.g. from a collection manifest) to rule out
                # unrelated archives that happen to share the same size.
                if expected_md5 and not md5_matches(f, expected_md5):
                    continue
                return f, _zip_is_intact(f)
            if ratio < _PARTIAL_CUTOFF:
                # Might be a partial download of this file.  Require exact
                # normalized-stem equality (not substring) so that files whose
                # names are prefixes of each other — e.g. "Deathbell" vs
                # "Deathbell ENB-light" under the same mod ID — do not get
                # misidentified as partials of one another.  Strip any trailing
                # ``(N)`` collision counter the downloader may have appended.
                if not mod_id_str or mod_id_str in f.name:
                    raw_stem = re.sub(r'\s*\(\d+\)$', '', f.stem)
                    if mod_id_str and norm_name:
                        clean = re.sub(
                            r'[^\w]', '',
                            _clean_nexus_stem(raw_stem, mod_id_str).lower()
                        )
                        if clean and clean == norm_name:
                            best_partial = f
                    elif norm_name:
                        norm_stem = re.sub(r'[^\w]', '', raw_stem.lower())
                        if norm_stem == norm_name:
                            best_partial = f
        else:
            # No expected size: match by name stem only, verify integrity.
            # Require exact normalized equality for the same prefix-collision
            # reason described above.  Strip trailing ``(N)`` collision counter.
            raw_stem = re.sub(r'\s*\(\d+\)$', '', f.stem)
            # Compare display-portion to display-portion: strip the trailing
            # Nexus ``{modId} version timestamp`` metadata (hyphen- OR space-
            # joined) so the newer website "slow download" names still match.
            display_stem = _clean_nexus_stem(raw_stem, mod_id_str) \
                if mod_id_str else raw_stem
            norm_stem = re.sub(r'[^\w]', '', display_stem.lower())
            if norm_name and norm_stem == norm_name:
                if expected_md5 and not md5_matches(f, expected_md5):
                    continue
                return f, _zip_is_intact(f)

    if best_partial is not None:
        return best_partial, False
    return None, False

# Callback signature: (bytes_downloaded, total_bytes_or_zero)
ProgressCallback = Callable[[int, int], None]


@dataclass
class DownloadResult:
    """Result of a completed (or failed) download."""
    success: bool
    file_path: Path | None = None
    file_name: str = ""
    error: str = ""
    bytes_downloaded: int = 0
    game_domain: str = ""
    mod_id: int = 0
    file_id: int = 0
    from_cache: bool = False   # True when found already on disk, not fetched over the network
    # HTTP status behind a failed download_link call (0 = no HTTP status
    # involved, e.g. an empty-links response or a local error). 401/429 mean
    # a browser retry won't help (bad key / rate limit) — see
    # manual_download_watch.should_fallback_to_browser.
    status_code: int = 0
    # True when Nexus no longer has the MOD at all (deleted/removed), so no
    # retry or browser fallback can help — see manual_download_watch.is_mod_removed.
    mod_removed: bool = False


class DownloadCancelled(Exception):
    """Raised when a download is cancelled via the cancel event."""


def _get_downloads_dir() -> Path:
    """Return the user's Downloads directory."""
    xdg = os.environ.get("XDG_DOWNLOAD_DIR")
    if xdg:
        return Path(xdg)
    return Path.home() / "Downloads"


class NexusDownloader:
    """
    Manages downloading mod files from Nexus Mods.

    Parameters
    ----------
    api : NexusAPI
        An authenticated API client instance.
    download_dir : Path | None
        Where to save downloaded files. Defaults to ~/Downloads.
    claim : bool
        Keep what it returns from collection installs (Utils.downloads.archive_claims).
        False for the downloader of a collection install itself.
    """

    def __init__(self, api: NexusAPI,
                 download_dir: Path | None = None, *, claim: bool = True):
        self._api = api
        self._claim = claim
        self._download_dir = download_dir or _get_downloads_dir()
        self._download_dir.mkdir(parents=True, exist_ok=True)

    @property
    def download_dir(self) -> Path:
        return self._download_dir

    @download_dir.setter
    def download_dir(self, path: Path) -> None:
        self._download_dir = path
        self._download_dir.mkdir(parents=True, exist_ok=True)

    # -- Cache reuse --------------------------------------------------------

    def _reuse_cached(self, dest: Path, file_name: str, expected_size_bytes: int,
                      game_domain: str, mod_id: int, file_id: int
                      ) -> "DownloadResult | None":
        """A finished result for an archive already in *dest*, else None.

        An archive that is found but incomplete (a truncated earlier download)
        is deleted so the caller's fresh download starts cleanly.  With no
        name and no size only the exact ``.fileid`` sidecar can match, which
        needs no API call."""
        cached, is_complete = _find_cached_archive(
            dest, file_name, expected_size_bytes, mod_id, file_id
        )
        if cached is not None and not is_complete:
            # Look again with the names locked: since that lookup another
            # download can have replaced the partial, or be writing to it.
            with _names_lock:
                cached, is_complete = _find_cached_archive(
                    dest, file_name, expected_size_bytes, mod_id, file_id
                )
                if cached is not None and not is_complete:
                    app_log(f"Removing partial download before retry: {cached.name}")
                    delete_archive_and_sidecar(
                        cached, "Nexus download: incomplete copy, downloading again")
                    return None
        if cached is None:
            return None
        if self._claim and not archive_claims.claim(cached):
            return None             # a collection install just deleted it
        app_log(f"Skipping download — cached archive found: {cached.name}")
        return DownloadResult(
            success=True,
            file_path=cached,
            file_name=cached.name,
            bytes_downloaded=cached.stat().st_size,
            game_domain=game_domain,
            mod_id=mod_id,
            file_id=file_id,
            from_cache=True,
        )

    # -- Public API ---------------------------------------------------------

    def download_from_nxm(
        self,
        link: NxmLink,
        dest_dir: Path | None = None,
        progress_cb: ProgressCallback | None = None,
        cancel: threading.Event | None = None,
        known_file_name: str = "",
        expected_size_bytes: int = 0,
    ) -> DownloadResult:
        """
        Download a file using a parsed NXM link.

        This is the primary entry point for free-user downloads triggered
        by clicking "Download with Manager" on the Nexus website.

        Parameters
        ----------
        link        : Parsed nxm:// URL.
        dest_dir    : Override download directory. Defaults to self.download_dir.
        progress_cb : Called periodically with (bytes_so_far, total_bytes).
        cancel      : Set this event to abort the download.
        known_file_name / expected_size_bytes : Optional, from the caller; the
                      missing ones are read from the file's API record.

        An identical, complete archive already in the download folder is reused
        instead of fetching it again (and instead of saving ``Name (1).zip``
        beside it): matched by the ``.fileid`` sidecar Mosaic writes, else by
        name and size, which also finds archives downloaded by hand.  A hit
        returns ``from_cache=True`` without using the NXM key.  When the size
        cannot be determined nothing is reused and the file is downloaded.

        Returns
        -------
        DownloadResult with file_path on success, or error message on failure.
        """
        dest = dest_dir or self._download_dir
        file_name = known_file_name or ""
        size = expected_size_bytes

        # The file's size is needed to tell a finished archive from a truncated
        # one (the sidecar is written when a download *starts*), so read it
        # from the API record when the caller did not pass it.  That call was
        # made here anyway, just after the download links.
        if not file_name or not size:
            try:
                file_info = self._api.get_file_info(
                    link.game_domain, link.mod_id, link.file_id)
                file_name = file_name or file_info.file_name
                size = size or (file_info.size_in_bytes or 0)
            except Exception:
                pass
        if size:
            hit = self._reuse_cached(
                dest, file_name, size, link.game_domain, link.mod_id, link.file_id)
            if hit is not None:
                return hit

        try:
            links = self._api.get_download_links(
                game_domain=link.game_domain,
                mod_id=link.mod_id,
                file_id=link.file_id,
                key=link.key or None,
                expires=link.expires or None,
            )
        except NexusAPIError as exc:
            return DownloadResult(
                success=False, error=str(exc),
                game_domain=link.game_domain,
                mod_id=link.mod_id, file_id=link.file_id,
                status_code=getattr(exc, "status_code", 0),
            )

        if not links:
            return DownloadResult(
                success=False, error="API returned no download links",
                game_domain=link.game_domain,
                mod_id=link.mod_id, file_id=link.file_id,
            )

        return self._download_from_links(
            links=links,
            file_name=file_name,
            dest_dir=dest,
            progress_cb=progress_cb,
            cancel=cancel,
            game_domain=link.game_domain,
            mod_id=link.mod_id,
            file_id=link.file_id,
        )

    def download_direct_url(
        self,
        url: str,
        file_name: str,
        dest_dir: Path | None = None,
        progress_cb: ProgressCallback | None = None,
        cancel: threading.Event | None = None,
    ) -> DownloadResult:
        """
        Download a plain, already-resolved URL directly — no Nexus API call,
        no signed CDN link. For a collection's off-site mods (manifest
        ``source.type: "direct"``, e.g. a GitHub release asset): those carry
        a real, public, downloadable URL the manifest gives us outright, so
        there's nothing to resolve first.

        Reuses the same streaming/atomic-naming/bandwidth-throttle/cancel
        machinery as a Nexus download, just without a mod_id/file_id (both
        stay 0, so no ``.fileid`` sidecar gets written — cache re-matching
        for this file has to go by name/size/md5 alone, exactly what
        ``_find_cached_archive`` already falls back to when mod_id is 0).

        Unlike ``_download_from_links`` (Nexus mirrors, tried in order),
        there's only ever one URL here, so this mirrors its cancel/error
        handling directly rather than going through that wrapper.
        """
        try:
            return self._stream_download(
                url=url,
                file_name=file_name,
                dest_dir=dest_dir or self._download_dir,
                progress_cb=progress_cb,
                cancel=cancel,
                game_domain="",
                mod_id=0,
                file_id=0,
            )
        except DownloadCancelled:
            return DownloadResult(success=False, error="Download cancelled",
                                  game_domain="", mod_id=0, file_id=0)
        except Exception as exc:
            return DownloadResult(success=False, error=str(exc),
                                  game_domain="", mod_id=0, file_id=0)

    def download_file(
        self,
        game_domain: str,
        mod_id: int,
        file_id: int,
        dest_dir: Path | None = None,
        progress_cb: ProgressCallback | None = None,
        cancel: threading.Event | None = None,
        known_file_name: str = "",
        expected_size_bytes: int = 0,
    ) -> DownloadResult:
        """
        Download a file directly (premium users only — no key needed).

        Parameters
        ----------
        game_domain          : Nexus game domain.
        mod_id               : Nexus mod ID.
        file_id              : Nexus file ID.
        dest_dir             : Override download directory.
        progress_cb          : Progress callback.
        cancel               : Cancellation event.
        known_file_name      : If the caller already has the archive display
                               name (e.g. from a prior get_mod_files call),
                               pass it here to enable the cache check and to
                               skip an extra get_file_info API call.
        expected_size_bytes  : Expected size of the finished archive in bytes
                               (from the API).  Used to validate cached files
                               and detect partial downloads.  Pass 0 if
                               unknown.

        Returns
        -------
        DownloadResult with file_path on success.
        """
        # ------------------------------------------------------------------
        # Cache / partial-download check
        # ------------------------------------------------------------------
        # Check for an already-downloaded archive.  The sidecar (.fileid file)
        # gives an exact match on file_id; name+size heuristics are used as
        # fallback.  Partial downloads (size < 95 % of expected) are deleted
        # so the download starts cleanly.
        _dest = dest_dir or self._download_dir
        hit = self._reuse_cached(
            _dest, known_file_name, expected_size_bytes, game_domain, mod_id, file_id)
        if hit is not None:
            return hit

        # Fetch a fresh signed CDN link (one rate-limited API call per download).
        try:
            links = self._api.get_download_links(
                game_domain=game_domain,
                mod_id=mod_id,
                file_id=file_id,
            )
        except NexusAPIError as exc:
            return DownloadResult(
                success=False, error=str(exc),
                game_domain=game_domain,
                mod_id=mod_id, file_id=file_id,
                status_code=getattr(exc, "status_code", 0),
            )

        if not links:
            return DownloadResult(
                success=False, error="API returned no download links",
                game_domain=game_domain,
                mod_id=mod_id, file_id=file_id,
            )

        # Use the caller-supplied filename if available; otherwise fall back to
        # a dedicated get_file_info call (costs 1 rate-limited request).
        file_name = known_file_name or ""
        if not file_name:
            try:
                file_info = self._api.get_file_info(
                    game_domain, mod_id, file_id)
                file_name = file_info.file_name
            except Exception:
                pass

        result = self._download_from_links(
            links=links,
            file_name=file_name,
            dest_dir=dest_dir or self._download_dir,
            progress_cb=progress_cb,
            cancel=cancel,
            game_domain=game_domain,
            mod_id=mod_id,
            file_id=file_id,
        )
        return result

    # -- Internal -----------------------------------------------------------

    def _download_from_links(
        self,
        links: list[NexusDownloadLink],
        file_name: str,
        dest_dir: Path,
        progress_cb: ProgressCallback | None,
        cancel: threading.Event | None,
        game_domain: str,
        mod_id: int,
        file_id: int,
    ) -> DownloadResult:
        """Try each mirror in order until one succeeds."""

        last_error = ""
        for link in links:
            try:
                result = self._stream_download(
                    url=link.URI,
                    file_name=file_name,
                    dest_dir=dest_dir,
                    progress_cb=progress_cb,
                    cancel=cancel,
                    game_domain=game_domain,
                    mod_id=mod_id,
                    file_id=file_id,
                )
                if result.success:
                    return result
                last_error = result.error
            except DownloadCancelled:
                return DownloadResult(
                    success=False, error="Download cancelled",
                    game_domain=game_domain,
                    mod_id=mod_id, file_id=file_id,
                )
            except Exception as exc:
                last_error = str(exc)
                app_log(f"Mirror {link.name} failed: {exc}")
                continue

        return DownloadResult(
            success=False,
            error=f"All mirrors failed. Last error: {last_error}",
            game_domain=game_domain,
            mod_id=mod_id, file_id=file_id,
        )

    @staticmethod
    def _write_body(resp, dest: Path, fh: "BinaryIO", file_name: str, total: int,
                    progress_cb: ProgressCallback | None,
                    cancel: threading.Event | None) -> int:
        """Write the response into *fh* (the new file *dest*) and close it.
        Returns the bytes written. A failure or cancel deletes the file."""
        downloaded = 0
        progress_failed = False
        with fh:
            try:
                for chunk in resp.iter_content(_CHUNK_SIZE):
                    if cancel and cancel.is_set():
                        raise DownloadCancelled()

                    fh.write(chunk)
                    downloaded += len(chunk)
                    bandwidth_limit.throttle(len(chunk), cancel)

                    if progress_cb:
                        # Only a display: an error in it must not cost the
                        # download.
                        try:
                            progress_cb(downloaded, total)
                        except Exception as exc:
                            if not progress_failed:
                                progress_failed = True
                                app_log(f"Download progress for {file_name} "
                                        f"could not be shown: {exc!r}")
                fh.flush()      # a full disk may only show here
            except BaseException as exc:
                # Leave no partial behind: the next mirror (or a retry) would
                # see the name as taken and save as "name (1).zip".
                _delete_partial(
                    dest, fh, "Nexus download cancelled: partial file"
                    if isinstance(exc, DownloadCancelled)
                    else f"Nexus download failed ({type(exc).__name__}): partial file")
                raise
        return downloaded

    def _stream_download(
        self,
        url: str,
        file_name: str,
        dest_dir: Path,
        progress_cb: ProgressCallback | None,
        cancel: threading.Event | None,
        game_domain: str,
        mod_id: int,
        file_id: int,
    ) -> DownloadResult:
        """Stream-download a single URL to disk."""

        with requests.get(url, stream=True, timeout=60, verify=resolve_ca_bundle() or True) as resp:
            resp.raise_for_status()

            # Determine filename with the correct extension.
            # The provided file_name may be a GraphQL display name with no
            # extension (e.g. "UI Info Suite 2 v2.3.7").  In that case, derive
            # the real filename from the CDN URL path, then Content-Disposition,
            # with the provided name as a last resort.
            _has_archive_ext = any(file_name.lower().endswith(e) for e in _ARCHIVE_EXTS)
            if not _has_archive_ext:
                # Try the URL path first — CDN URLs always embed the real filename
                try:
                    from urllib.parse import unquote, urlparse
                    _url_path = unquote(urlparse(url).path)
                    _url_basename = os.path.basename(_url_path)
                    if _url_basename and any(_url_basename.lower().endswith(e) for e in _ARCHIVE_EXTS):
                        file_name = _url_basename
                        _has_archive_ext = True
                except Exception:
                    pass
            if not _has_archive_ext:
                cd = resp.headers.get("Content-Disposition", "")
                if "filename=" in cd:
                    file_name = cd.split("filename=")[-1].strip(' "\'')
            if not file_name:
                file_name = f"{game_domain}_{mod_id}_{file_id}.zip"

            total = int(resp.headers.get("Content-Length", 0))
            dest, fh = _create_archive(dest_dir / file_name, file_id)
            try:
                downloaded = self._write_body(
                    resp, dest, fh, file_name, total, progress_cb, cancel)
                app_log(f"Downloaded {file_name} ({downloaded} bytes) → {dest}")
                if self._claim:
                    archive_claims.claim(dest)
            finally:
                _finish_archive(dest, fh)

        return DownloadResult(
            success=True,
            file_path=dest,
            file_name=file_name,
            bytes_downloaded=downloaded,
            game_domain=game_domain,
            mod_id=mod_id,
            file_id=file_id,
        )
