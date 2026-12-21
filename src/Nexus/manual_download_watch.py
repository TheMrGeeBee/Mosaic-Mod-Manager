"""Toolkit-neutral watcher for browser ("Slow") downloads of a Nexus mod.

Free (non-premium) accounts can't use the API download endpoints, so the
browser Install flow opens the mod's files page for the site's download
buttons. "Download with Mod Manager" comes back to us via nxm:// links;
"Slow download" just saves through the browser with no notification at all.
This watcher covers the second path, like the manual collection installer:
poll the system Downloads dir + the user's extra download locations until an
archive matching one of the mod's files is complete on disk, then report it
so the caller can hand it to the install queue.

The game CACHE dirs are deliberately NOT watched — the app's own downloaders
(premium API, nxm) write there and install through their own pipelines, so
watching them would install the same archive twice.

Callbacks fire on the watcher THREAD — Qt callers must marshal (safe_emit).
"""

from __future__ import annotations

import shutil
import threading
import time
from pathlib import Path
from typing import Callable

from Nexus.nexus_download import _find_cached_archive, _get_downloads_dir
from Utils.app_log import noop_log
from Utils.downloads import archive_claims
from Utils.downloads.download_locations import (
    is_default_downloads_disabled,
    load_extra_download_locations,
)

# In-flight browser download names (exact final name + suffix): Firefox
# .part, Chromium .crdownload, Safari .download. Only used to surface
# progress; detection itself waits for the completed final file.
_PARTIAL_SUFFIXES = (".part", ".crdownload", ".download")

_POLL_S = 2.0
# Nothing has arrived after this long → say which folders are being watched,
# once (a download that lands outside them is otherwise a silent stall).
_QUIET_HINT_S = 60.0
# Give up after this long with NO change in the watched folders. Any change
# (a growing partial included) re-arms it, so a slow multi-GB free download
# never times out mid-transfer.
_IDLE_TIMEOUT_S = 15 * 60.0


def scan_download_dirs() -> "list[Path]":
    """Folders watched for the browser download: the system Downloads dir
    (unless disabled in download locations) + the extra download locations.
    Re-evaluated every poll — cheap, and picks up newly added locations."""
    dirs: list[Path] = []
    seen: set = set()
    if not is_default_downloads_disabled():
        d = _get_downloads_dir()
        try:
            if d.is_dir():
                dirs.append(d)
                seen.add(d.resolve())
        except OSError:
            pass
    for loc in load_extra_download_locations():
        p = Path(loc).expanduser()
        try:
            rp = p.resolve()
            if rp not in seen and p.is_dir():
                dirs.append(p)
                seen.add(rp)
        except OSError:
            continue
    return dirs


def should_fallback_to_browser(result) -> bool:
    """True when a failed premium (API) download is worth retrying via this
    module's browser + Downloads-folder watch — e.g. Nexus's download_link
    endpoint refusing an archived/old-version file that the plain website
    still serves. False for a rate limit (429) or an invalid/expired API key
    (401): neither is fixed by opening a browser, and for a bad key in
    particular, falling back anyway would replace one clear, actionable
    error with a browser tab (or a whole collection's worth of them)."""
    return ((not result.success) and result.status_code not in (401, 429)
            and not is_transient_failure(result))


def is_mod_removed(result, api=None, game_domain: str = "",
                   mod_id: int = 0) -> bool:
    """True when a failed download is because the MOD itself is gone from
    Nexus (deleted/removed), not just an archived file — opening a browser
    for that can only land on a "Not found" page and wait 15 minutes.

    The download_link endpoint says ``No Mod Found`` for some deleted mods but
    only ``No File found for mod`` for others, so a 404 of the second kind is
    confirmed with a mod-level lookup; if that lookup is itself a 404 the mod
    is gone. Any other lookup failure (network, rate limit) answers False so
    the browser fallback still runs."""
    if result.success or int(getattr(result, "status_code", 0) or 0) != 404:
        return False
    err = (getattr(result, "error", "") or "").lower()
    if "no mod found" in err:
        return True
    if "no file found" in err and api is not None and mod_id:
        try:
            api.get_mod(game_domain, int(mod_id))
        except Exception as exc:  # noqa: BLE001 — only a 404 proves removal
            return int(getattr(exc, "status_code", 0) or 0) == 404
    return False


# Wording of the errors NexusAPI raises for a dropped connection / timeout
# (both arrive with status_code 0, like an empty-links response, so the text
# is what tells them apart).
_TRANSIENT_ERROR_MARKERS = ("connection failed", "timed out")


def is_transient_failure(result) -> bool:
    """True for a failed download that is likely to work if simply tried again:
    a dropped connection, a timeout, or a Nexus server error (5xx / 408).

    Opening a browser for these is wrong — a network blip would open one tab
    per mod of a collection and each would wait up to 15 minutes — so callers
    retry with a delay instead (see the collection installer)."""
    if result.success:
        return False
    code = int(getattr(result, "status_code", 0) or 0)
    if code == 408 or 500 <= code <= 599:
        return True
    if code == 0:
        error = (getattr(result, "error", "") or "").lower()
        return any(marker in error for marker in _TRANSIENT_ERROR_MARKERS)
    return False


# Delays before each retry of a transiently failed download (a dropped
# connection, a timeout, a Nexus 5xx). Three retries span ~45 s, enough to ride
# out a network blip without stalling the batch for long.
DOWNLOAD_RETRY_DELAYS = (3.0, 10.0, 30.0)


def download_with_retry(call, stop_event, log_fn=noop_log, label: str = "",
                        delays=None, context: str = "Collection install"):
    """Run ``call()`` (a download returning a DownloadResult) and retry it after
    each delay while it fails *transiently*. Anything else — success, a real
    refusal (403/404, rate limit, bad key), a cancel — returns immediately, so
    the browser fallback still sees the original result. ``stop_event`` ends the
    wait early when the install is cancelled. *context* prefixes the log line."""
    delays = DOWNLOAD_RETRY_DELAYS if delays is None else delays
    result = call()
    for attempt, delay in enumerate(delays, start=1):
        if (result is None or result.success or stop_event.is_set()
                or not is_transient_failure(result)):
            break
        log_fn(f"{context}: '{label}' download failed ({result.error}) — "
               f"retry {attempt}/{len(delays)} in {delay:g}s")
        if stop_event.wait(delay):
            break
        result = call()
    return result


def _expected_size(f) -> int:
    """Expected archive bytes for a NexusModFile (same fallback the premium
    download path uses)."""
    return int((getattr(f, "size_in_bytes", 0) or 0)
               or (getattr(f, "size_kb", 0) or 0) * 1024)


def _match_name(f) -> str:
    """Name to match the downloaded archive against. Normally the API
    ``file_name``; for newer Nexus uploads GraphQL returns a CDN UUID *path*
    there (``ed/8d/27/…``) — useless for matching — so fall back to the
    display ``name``."""
    fn = (getattr(f, "file_name", "") or "").strip()
    if fn and "/" not in fn:
        return fn
    return (getattr(f, "name", "") or "").strip()


def move_into_cache(path: Path, cache_dir: "Path | None") -> Path:
    """Move a browser-downloaded archive from the browser's save folder into
    *cache_dir* (the per-game download cache) so it ends up beside the
    API-downloaded ones. Returns the archive's new path; any failure — or an
    existing, different file of the same name — leaves it where it was."""
    if cache_dir is None:
        return path
    try:
        cache_dir = Path(cache_dir)
        if path.parent.resolve() == cache_dir.resolve():
            return path
        cache_dir.mkdir(parents=True, exist_ok=True)
        dest = cache_dir / path.name
        # Claimed first: a collection install must not delete the cached copy
        # once this one is gone.
        archive_claims.claim(dest)
        if dest.exists():
            if not dest.is_file() or dest.stat().st_size != path.stat().st_size:
                return path
            path.unlink()               # same archive already cached
            return dest
        shutil.move(str(path), str(dest))
        return dest
    except OSError:
        return path


def find_existing_archive(mod_id: int, files: list,
                          extra_dirs=()) -> "tuple[Path, object] | None":
    """Return ``(path, file)`` for an already-complete cached archive matching
    any of *files*, or ``None`` if nothing is on disk yet.

    Same matching the watcher uses on its first poll — factored out so callers
    can short-circuit the browser-download flow: if the archive is already
    downloaded there is no need to open the Nexus download page at all, just
    install it directly. *files* are NexusModFile-likes (see the watcher)."""
    picks = [f for f in (files or []) if _match_name(f)]
    if not picks:
        return None
    mid = int(mod_id or 0)
    for folder in [*scan_download_dirs(), *(Path(d) for d in extra_dirs or ())]:
        for f in picks:
            found, complete = _find_cached_archive(
                folder, _match_name(f), _expected_size(f), mid,
                int(getattr(f, "file_id", 0) or 0))
            if found is not None and complete:
                return found, f
    return None


def start_manual_install(
    *, api, game_domain: str, mod_id: int, files: list,
    open_url_fn: Callable[[str], None],
    log_fn: Callable[[str], None] = lambda _m: None,
    log_label: str = "",
    mod_info=None,
    mod_info_fallback=None,
    on_archive: Callable[[Path, object, object], None] = lambda p, m, f: None,
    on_progress: Callable[[int, int], None] = lambda d, t: None,
    on_timeout: Callable[[], None] = lambda: None,
    cache_dir: "Path | None" = None,
) -> "tuple[ManualDownloadWatcher, bool]":
    """Shared non-premium install flow (Nexus browser / Change Version /
    Reinstall — one implementation so new callers stay consistent).

    If a matching archive is already in the download folders the browser is
    NOT opened; otherwise the first file's own download page (file_id
    deep-link) is. Either way a ManualDownloadWatcher is armed — an existing
    archive is accepted on its first poll, so ``on_archive`` fires immediately
    for the already-downloaded case.

    ``on_archive(path, meta, file)`` runs on the WATCHER thread with a
    prebuilt NexusModMeta (or None on failure): ``mod_info`` is used verbatim
    when given (caller already has a NexusModInfo, e.g. a browser card entry);
    otherwise it is fetched via GraphQL with ``mod_info_fallback`` as the
    backstop. ``on_progress(done, total)`` / ``on_timeout()`` also run on the
    watcher thread — marshal to the UI thread in the callbacks.

    ``cache_dir`` (the game's download cache): also searched for an existing
    archive, and a freshly downloaded archive is moved into it before
    ``on_archive`` runs, so browser downloads land beside the API ones.

    ``log_label`` names the download in log lines (defaults to the first
    file's match name). Returns ``(watcher, already_downloaded)`` — the
    watcher is already started; keep it for cancel support."""
    from Nexus.nexus_meta import build_meta_from_download

    # A collection install passes no cache_dir. For the user's own installs an
    # archive counts as found once it is claimed: until then a collection install
    # that ends meanwhile may delete it from the cache.
    def _claim(path) -> bool:
        return cache_dir is None or archive_claims.claim(path)

    existing = find_existing_archive(
        mod_id, files, extra_dirs=[cache_dir] if cache_dir else ())
    already = existing is not None and _claim(existing[0])
    label = log_label or (_match_name(files[0]) if files else "")
    if not already and not scan_download_dirs():
        # Say so BEFORE the user downloads something nobody is watching for;
        # the watcher's own hint only fires after a quiet minute.
        log_fn(f"Nexus: WARNING — no download folder is being watched, so "
               f"'{label}' will NOT install automatically after you download "
               "it in the browser. Turn on the default Downloads folder, or "
               "add your browser's save folder, under download locations.")
    if already:
        log_fn(f"Nexus: archive already downloaded for '{label}'; "
               "installing without opening the browser.")
    else:
        fid = int(getattr(files[0], "file_id", 0) or 0) if files else 0
        open_url_fn(f"https://www.nexusmods.com/{game_domain}/mods/{mod_id}"
                    f"?tab=files&file_id={fid}")
        log_fn("Nexus: premium required for direct download — opened the "
               f"download page for '{label}'. It will install automatically "
               "once the browser download finishes.")

    def _found(path, file):
        info = mod_info
        if info is None:
            if api is not None:
                try:
                    fetched, _ = api.get_mod_and_file_info_graphql(
                        game_domain, mod_id,
                        int(getattr(file, "file_id", 0) or 0))
                    info = fetched if fetched is not None else mod_info_fallback
                except Exception:
                    info = mod_info_fallback
            else:
                info = mod_info_fallback
        try:
            meta = build_meta_from_download(
                game_domain=game_domain, mod_id=mod_id,
                file_id=int(getattr(file, "file_id", 0) or 0),
                archive_name=path.name, mod_info=info, file_info=file)
        except Exception:
            meta = None
        moved = move_into_cache(path, cache_dir)
        if moved != path:
            log_fn(f"Nexus: moved {path.name} into the download cache.")
        log_fn(f"Nexus: found downloaded archive → {moved}")
        on_archive(moved, meta, file)

    def _quiet(dirs):
        if not dirs:
            log_fn(f"Nexus: still waiting for '{label}' — no download folder "
                   "is being watched. Turn on the default Downloads folder, "
                   "or add your browser's save folder, under download "
                   "locations.")
            return
        where = ", ".join(str(d) for d in dirs)
        log_fn(f"Nexus: still waiting for '{label}' — nothing has arrived in "
               f"the watched download folders ({where}). If your browser "
               "saves elsewhere, add that folder under download locations.")

    watcher = ManualDownloadWatcher(
        mod_id=mod_id, files=files, on_found=_found,
        on_progress=on_progress, on_timeout=on_timeout, on_quiet=_quiet,
        accept=_claim, extra_dirs=[cache_dir] if cache_dir else ())
    watcher.start()
    return watcher, already


class ManualDownloadWatcher:
    """Poll the download folders for one mod's browser-downloaded archive.

    *files* is the mod's full file list (NexusModFile-likes; only
    ``file_name``/``file_id``/size fields are read). The first file whose
    archive appears complete wins — the user picks the actual file on the
    website, so every listed file is an acceptable match. A matching archive
    that already exists is accepted immediately (manual collection installer
    parity: "already downloaded" is a valid answer).

    Callbacks (all on the watcher thread):
      on_found(path, file)        — a complete archive matched *file*
      on_progress(done, total)    — an in-flight download's bytes (best match)
      on_timeout()                — gave up (idle timeout / nothing to watch)
      on_quiet(dirs)              — once, after _QUIET_HINT_S with nothing
                                    arrived; *dirs* = folders being watched
    """

    def __init__(self, *, mod_id: int, files: list,
                 on_found: Callable[[Path, object], None],
                 on_progress: Callable[[int, int], None] = lambda d, t: None,
                 on_timeout: Callable[[], None] = lambda: None,
                 on_quiet: Callable[[list], None] = lambda dirs: None,
                 accept: Callable[[Path], bool] = lambda _p: True,
                 extra_dirs=(),
                 poll_s: float = _POLL_S,
                 idle_timeout_s: float = _IDLE_TIMEOUT_S):
        self._mod_id = int(mod_id or 0)
        self._files = [f for f in (files or []) if _match_name(f)]
        self._on_found = on_found
        self._accept = accept
        self._on_progress = on_progress
        self._on_timeout = on_timeout
        self._on_quiet = on_quiet
        self._extra_dirs = [Path(d) for d in extra_dirs or ()]
        self._poll_s = poll_s
        self._idle_timeout_s = idle_timeout_s
        self._stop = threading.Event()
        self._thread: "threading.Thread | None" = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run, daemon=True,
            name=f"nexus-manual-watch-{self._mod_id}")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    # -- internals ----------------------------------------------------------
    @staticmethod
    def _folder_sig(folder: Path):
        """Cheap change signature: (name, size) of every file in *folder*.
        Sizes are included so a growing download (partial or final-named)
        keeps the signature changing."""
        try:
            return tuple(sorted(
                (e.name, e.stat().st_size) for e in folder.iterdir()
                if e.is_file()))
        except OSError:
            return None

    def _partial_bytes(self, folder: Path) -> int:
        """Bytes of an in-flight browser download for this mod.

        Browsers name the temp file after the *download* name (which, for the
        newer Nexus website naming, contains the mod id as a space-delimited
        token) — NOT after the API ``file_name``.  So match any in-progress
        temp file (``.part``/``.crdownload``/``.download``) whose name carries
        this mod's id.  Cosmetic only (drives the progress card); completion
        detection is done by _find_cached_archive on the finished archive.
        """
        mid = str(self._mod_id)
        best = 0
        try:
            for e in folder.iterdir():
                if not e.is_file():
                    continue
                low = e.name.lower()
                if not any(low.endswith(s) for s in _PARTIAL_SUFFIXES):
                    continue
                if mid and mid not in e.name:
                    continue
                try:
                    best = max(best, e.stat().st_size)
                except OSError:
                    pass
        except OSError:
            pass
        return best

    def _run(self) -> None:
        files = self._files
        if not files:
            self._on_timeout()
            return
        sigs: dict[str, object] = {}
        deadline = time.monotonic() + self._idle_timeout_s
        best_done = 0
        quiet_at = time.monotonic() + _QUIET_HINT_S
        hinted = False
        while not self._stop.is_set():
            prog_done = prog_total = 0
            any_change = False
            for folder in [*scan_download_dirs(), *self._extra_dirs]:
                sig = self._folder_sig(folder)
                key = str(folder)
                if sigs.get(key, ()) == sig:
                    continue        # nothing changed in this folder
                sigs[key] = sig
                any_change = True
                # In-flight browser temp file for this mod (name shape unknown,
                # so matched by mod-id token) → progress card. Per folder, not
                # per file, since we can't tell which file a .part belongs to.
                part_sz = self._partial_bytes(folder)
                for f in files:
                    exp = _expected_size(f)
                    found, complete = _find_cached_archive(
                        folder, _match_name(f), exp, self._mod_id,
                        int(getattr(f, "file_id", 0) or 0))
                    if found is not None:
                        if complete and not self._accept(found):
                            continue            # deleted just now: keep watching
                        if complete:
                            if not self._stop.is_set():
                                self._on_found(found, f)
                            return
                        try:        # incomplete final-named file → progress
                            sz = found.stat().st_size
                        except OSError:
                            sz = 0
                        if exp > 0 and sz > prog_done:
                            prog_done, prog_total = sz, exp
                    if exp > 0 and part_sz > prog_done:
                        prog_done, prog_total = part_sz, exp
            if any_change:
                deadline = time.monotonic() + self._idle_timeout_s
                if prog_done > best_done:
                    best_done = prog_done
                    self._on_progress(prog_done, prog_total)
            if not hinted and best_done == 0 and time.monotonic() >= quiet_at:
                hinted = True
                self._on_quiet([*scan_download_dirs(), *self._extra_dirs])
            if time.monotonic() >= deadline:
                self._on_timeout()
                return
            self._stop.wait(self._poll_s)
