"""The downloads started from the Nexus browser tab, and installing them.

Owned by the main window, not by the tab: closing the tab used to take the
receiver of "download finished" with it, so the files arrived in the cache and
were never installed (2026-12-24, 42 files of one mod).

Everything here runs on the UI thread except the download workers, which report
back through the two signals.
"""

from __future__ import annotations

import threading

from PySide6.QtCore import QObject, Signal

from gui_qt.safe_emit import safe_emit


def separate_mod_names(entry, files) -> list[str]:
    """Mod folder names for several files of one Nexus mod installed as their
    own mods: each file's display name (made unique within the set)."""
    base = [(f.name or f.file_name or f"{entry.name or 'Mod'} {f.file_id}").strip()
            for f in files]
    out: list[str] = []
    for f, n in zip(files, base):
        if base.count(n) > 1:
            n = f"{n} {f.version}".strip() if f.version and \
                sum(1 for g, m in zip(files, base) if m == n and g.version == f.version) == 1 \
                else f"{n} ({f.file_id})"
        out.append(n)
    return out


class NexusDownloads(QObject):
    """*install_fn(paths, metas, preferred_names=...)* installs what arrived.
    *target_fn()* names the game and profile that are open; it is asked when a
    download starts and handed to *install_fn* as ``target``, so a mod never
    lands in a profile that was opened meanwhile. *progress_fn(key, name,
    downloaded, total)* drives the progress card; total < 0 hides it."""

    done = Signal(object, object, object)       # (archive_path|None, meta|None, dl_key)
    progress = Signal(object, object, "qlonglong", "qlonglong")  # (dl_key, name, downloaded, total bytes; 64-bit: >2GB)

    def __init__(self, install_fn=None, log_fn=None, progress_fn=None,
                 target_fn=None, parent=None):
        super().__init__(parent)
        self._install_fn = install_fn or (lambda paths, metas=None, **_kw: None)
        self._log = log_fn or (lambda m: None)
        self._progress_fn = progress_fn or (lambda key, name, d, t: None)
        self._target_fn = target_fn
        self._seq = 0                   # unique progress-card key per download
        # The downloads that are neither finished nor cancelled.
        self._active: set[str] = set()
        # dl_key → (game, profile) the download was started for.
        self._targets: dict = {}
        # Premium batch: dl_key → shared group dict for mods with more than one
        # file, so a mod's files install together in chooser order (main
        # before its optionals) rather than in download-completion order.
        self._groups: dict = {}
        # dl_key → mod folder name, for files that must install as their own
        # mod: several files picked from one Nexus page (e.g. a page bundling
        # unrelated tweaks as separate MAIN files). Without a name the second
        # one looks like an update of the first and asks Replace/Keep separate.
        self._names: dict[str, str] = {}
        self.done.connect(self.on_done)
        self.progress.connect(self._on_progress)

    # -- starting -----------------------------------------------------------
    def new_key(self, prefix: str = "nxb") -> str:
        """The key of a new download, started for the profile open now."""
        self._seq += 1
        key = f"{prefix}-{self._seq}"
        self._active.add(key)
        if self._target_fn is not None:
            self._targets[key] = self._target_fn()
        return key

    def forget(self, dl_key: str) -> None:
        """The download was cancelled: nothing will arrive for this key."""
        self._active.discard(dl_key)
        self._targets.pop(dl_key, None)
        self._names.pop(dl_key, None)

    def set_name(self, dl_key: str, name: str) -> None:
        """Install this download as its own mod called *name*."""
        self._names[dl_key] = name

    def start(self, api, domain: str, game_name: str, entry, file, sem=None) -> str:
        """Download *file* on a worker thread; returns its progress key. With
        *sem* (a batch's semaphore) the worker waits for a free slot first."""
        name = entry.name or f"Mod {entry.mod_id}"
        dl_label = file.file_name or name
        dl_key = self.new_key()
        self._log(f"Nexus: downloading {dl_label}…")
        # Show the popup immediately (indeterminate) so there's feedback even
        # before the first progress callback arrives.
        self._progress_fn(dl_key, dl_label, 0, 0)

        def worker():
            archive = None
            meta = None
            if sem is not None:
                sem.acquire()
            try:
                from Nexus.nexus_download import NexusDownloader
                from Utils.config_paths import get_download_cache_dir_for_game
                # Download into the per-game CACHE folder (the Downloads tab
                # scans this), matching the Tk Nexus browser — NOT ~/Downloads.
                dest = get_download_cache_dir_for_game(game_name)
                size = (file.size_in_bytes or 0) or (file.size_kb * 1024)
                result = NexusDownloader(api, download_dir=dest).download_file(
                    game_domain=domain, mod_id=entry.mod_id, file_id=file.file_id,
                    dest_dir=dest, known_file_name=file.file_name,
                    expected_size_bytes=size,
                    progress_cb=lambda d, t: safe_emit(
                        self.progress, dl_key, dl_label, int(d), int(t)))
                if result.success and result.file_path is not None:
                    archive = str(result.file_path)
                    # Build the meta from the KNOWN mod_id/file_id (the archive
                    # name can mis-parse), like the Tk browser — so the installed
                    # meta.ini records the right id and Reinstall detection works.
                    try:
                        from Nexus.nexus_meta import build_meta_from_download
                        meta = build_meta_from_download(
                            game_domain=domain, mod_id=entry.mod_id,
                            file_id=file.file_id, archive_name=result.file_name,
                            mod_info=entry, file_info=file)
                    except Exception:
                        meta = None
                else:
                    self._log(f"Nexus: download failed: "
                              f"{result.error or 'unknown error'}")
            except Exception as exc:
                self._log(f"Nexus: download error: {exc}")
            finally:
                if sem is not None:
                    sem.release()
            safe_emit(self.done, archive, meta, dl_key)

        threading.Thread(target=worker, daemon=True).start()
        return dl_key

    def start_batch(self, api, default_domain: str, game_name: str, plan) -> None:
        """Download every picked file, a few at a time (the collections'
        concurrency setting). A mod's files install together once all of them
        are in; single-file mods install as soon as they land."""
        try:
            from Utils.ui_config import load_collection_settings
            limit = max(1, int(load_collection_settings().get("max_concurrent", 8)))
        except Exception:
            limit = 4
        sem = threading.BoundedSemaphore(limit)
        n_files = sum(len(files) for _e, files in plan)
        self._log(f"Nexus: downloading {n_files} file(s) from {len(plan)} "
                  f"mod(s), up to {limit} at a time…")
        for entry, files in plan:
            domain = getattr(entry, "domain_name", "") or default_domain
            keys = [self.start(api, domain, game_name, entry, f, sem=sem) for f in files]
            if len(keys) > 1:
                self._names.update(zip(keys, separate_mod_names(entry, files)))
                # Safe to register after starting: completions reach on_done
                # through a queued signal, which can't run until this
                # UI-thread method returns.
                group = {"keys": keys, "results": {},
                         "name": entry.name or f"Mod {entry.mod_id}"}
                for k in keys:
                    self._groups[k] = group

    # -- arriving -----------------------------------------------------------
    def _on_progress(self, key, name, downloaded, total):
        """UI thread: forward download bytes to this download's progress card."""
        # An update from a worker can arrive after the download was cancelled
        # (or its tab closed): it would bring back a card nothing hides again.
        if key in self._active:
            self._progress_fn(key, name, downloaded, total)

    def on_done(self, archive, meta, dl_key):
        """UI thread: hand the downloaded archive (+ its prebuilt meta) to the
        app's install queue."""
        self._active.discard(dl_key)
        # Hide this download's card (the install queue shows its own progress).
        self._progress_fn(dl_key, "", 0, -1)
        group = self._groups.pop(dl_key, None)
        if group is None:
            group = {"keys": [dl_key], "results": {}, "name": ""}
        # One file of a multi-file batch mod: wait for its siblings, then
        # install them together in chooser order (main before optionals).
        group["results"][dl_key] = (archive, meta)
        if len(group["results"]) < len(group["keys"]):
            return
        paths, metas, names, target = [], {}, {}, None
        for k in group["keys"]:
            a, m = group["results"][k]
            name = self._names.pop(k, None)
            target = self._targets.pop(k, None) or target
            if a:
                paths.append(a)
                if m is not None:
                    metas[a] = m
                if name:
                    names[a] = name
        if not paths:
            return
        if group["name"]:
            self._log(f"Nexus: downloaded {len(paths)} file(s) for "
                      f"{group['name']}; installing…")
        else:
            self._log(f"Nexus: downloaded → {paths[0]}; installing…")
        extra = {"target": target} if target is not None else {}
        self._install_fn(paths, metas or None, preferred_names=names or None, **extra)
