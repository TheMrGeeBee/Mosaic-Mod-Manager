"""UI flow for importing a Wabbajack modlist: pick a ``.wabbajack`` file,
show it with its preflight result, then install it into a new profile.

Kept out of ``gui_qt/app.py``: the main window only creates this controller
and calls :meth:`start_import`. Threading follows the Collection installer's
rule -- every callback the worker sees is a bare ``Signal.emit``; all widget
work happens in this object's slots on the UI thread. The two blocking
requests (manual download, LoversLab login) hand the worker a
``threading.Event`` that the UI sets once the user has answered.
"""

from __future__ import annotations

import re
import shutil
import threading
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QObject, Signal

from gui_qt.safe_emit import safe_emit


@dataclass
class _ImportDetails:
    game: object
    modlist: object
    repair: dict[str, str]
    update: dict[str, str]
    update_from: str
    fresh_archives: set[str] | None
    existing_archives: set[str] | None
    preferred_profile: str | None = None


def install_summary(report, profile_names) -> "tuple[str, bool]":
    """``(text, ok)`` describing a finished install, for the overlay.
    ``profile_names`` is the Mosaic profile(s) this run wrote."""
    names = [profile_names] if isinstance(profile_names, str) else list(profile_names)
    one = len(names) <= 1
    where = (f"the profile '{names[0]}'" if names else "the profile") if one \
        else f"{len(names)} profiles ({', '.join(names)})"
    if report.cancelled:
        kept, it = ((f"The profile '{names[0]}' keeps", "it") if one and names
                    else (f"The {len(names)} profiles keep", "them"))
        return (f"Install cancelled. {kept} what was installed so far; remove "
                f"{it} from the profile menu if you don't want {it}."), False
    parts = [f"Installed {len(report.installed_mods)} mod"
             f"{'' if len(report.installed_mods) == 1 else 's'} into {where}."]
    if getattr(report, "stock_game", ""):
        parts.append(f"The modlist's own game folder was built as a game copy at "
                     f"{report.stock_game}, and {'its profile runs' if one else 'its profiles run'} "
                     "on it. Your Steam install wasn't changed.")
    if report.failed_archives:
        parts.append(f"{len(report.failed_archives)} download(s) couldn't be completed.")
    if report.failed_directives:
        parts.append(f"{len(report.failed_directives)} file(s) couldn't be built.")
    if report.skipped_mods:
        parts.append(f"Skipped {len(report.skipped_mods)} mod(s) that only other "
                     "versions of the modlist use.")
    if report.root_builder_mods:
        parts.append(f"{len(report.root_builder_mods)} mod(s) use Root Builder and were "
                     "set up to install into the game folder: "
                     f"{', '.join(report.root_builder_mods)}.")
    if report.applied_profile_inis:
        parts.append(f"The modlist's {', '.join(report.applied_profile_inis)} "
                     f"{'is' if len(report.applied_profile_inis) == 1 else 'are'} set up "
                     "as the profile's own INI files.")
    if report.held_profile_files:
        parts.append(f"{len(report.held_profile_files)} other profile file(s) from the "
                     "modlist were saved in the profile's wabbajack_profile_files folder "
                     "but not applied.")
    if report.unplaced_files:
        groups = Counter(f.split("/", 1)[0] if "/" in f else "(top level)"
                         for f in report.unplaced_files)
        top = ", ".join(f"{name} ({n})" for name, n in groups.most_common(3))
        more = f" and {len(groups) - 3} more" if len(groups) > 3 else ""
        parts.append(f"Skipped {len(report.unplaced_files)} file(s) Mosaic doesn't use, such "
                     f"as Mod Organizer 2's own program files: {top}{more}.")
    if not report.ok:
        parts.append("See the log for the details.")
    return " ".join(parts), report.ok


def _profile_base_name(modlist_name: str) -> str:
    base = re.sub(r"[^\w\s\-]", "", modlist_name or "").strip().replace(" ", "_")
    return (base or "Wabbajack")[:64]


def _unique_profile_name(wanted: str, taken: "set[str]", game=None) -> str:
    """``wanted``, or ``wanted_2``, ``wanted_3``… until it is free.

    ``taken`` is matched case-insensitively, and for a game that derives a
    folder from the profile name (VtMB's ``-game Mosaic_<profile>``) the
    derived name has to be free too: two profiles that differ only in
    punctuation would otherwise deploy into the same folder.
    """
    def derived(n: str) -> str:
        fn = getattr(game, "get_mod_dir_name", None)
        try:
            return fn(n).lower() if fn is not None else ""
        except Exception:
            return ""

    lowered = {n.lower() for n in taken}
    derived_taken = {d for d in (derived(n) for n in taken) if d}
    name, n = wanted, 2
    while name.lower() in lowered or (derived(name) and derived(name) in derived_taken):
        name, n = f"{wanted}_{n}"[:64], n + 1
    return name


def _profile_names_for(modlist_name: str, mo2_profiles: "list[str]",
                       existing: "set[str]", game=None) -> "dict[str, str]":
    """``{MO2 profile: Mosaic profile}`` for one install.

    A modlist with several profiles names each after its own MO2 profile --
    that is the name the user picked and the one they'll see in the profile
    menu -- and only a list with none falls back to the modlist's name.
    """
    taken = set(existing)
    out: "dict[str, str]" = {}
    for mo2 in mo2_profiles or [""]:
        wanted = _profile_base_name(mo2) if mo2 else _profile_base_name(modlist_name)
        name = _unique_profile_name(wanted, taken, game)
        taken.add(name)
        out[mo2] = name
    return out


class WabbajackController(QObject):
    _picked = Signal(object)                 # Path | None from the portal picker
    _parsed = Signal(object, object, object)  # path, _ImportDetails | None, error | None
    _status = Signal(str)
    _log = Signal(str)
    _dl = Signal(str, object)                # "start"|"progress"|"finish", payload
    _build = Signal(int, int)
    _workers = Signal(int, str)              # archives built at once, why
    _packing = Signal(int, int, str)         # archive packing: done, total, name
    _needed = Signal(int, object)             # archives, bytes this run needs
    _finished = Signal(object, object)       # report | None, error | None
    _ask_manual = Signal(object)             # {"archive", "reason", "holder", "event"}
    _ask_login = Signal(object)              # {"holder", "event"}
    _ask_resume = Signal(object)             # {"present", "total", "holder", "event"}
    _vprogress = Signal(int, int, object, object)  # files, total files, bytes, total bytes
    _vfinished = Signal(object, object)      # [(staging, VerifyReport)] | None, error | None
    _profile_update_downloading = Signal()
    _profile_update_finished = Signal(str, object, object)  # outcome, path, Nexus origin

    def __init__(self, window):
        super().__init__(window)
        self._win = window
        self._view = None
        self._overlay = None
        self._control = None
        self._running = False
        self._profile_name = ""
        self._profile_names: "list[str]" = []
        self._profile_dirs: "list[Path]" = []
        # Manual archives already sitting in the download folders, found by
        # the preflight queue pane. The count re-renders the check; the paths
        # are handed to the install so it doesn't re-hash every candidate in
        # the download folders to find what the queue already located.
        self._manual_found: "dict[str, Path]" = {}
        # Nexus origin of the open list (see open_file): (path, origin) until
        # parsed, then the origin of the list on the import tab, or None.
        self._pending_nexus = None
        self._nexus_origin: "dict | None" = None
        # An update in progress: {"old": installed version, "prep": UpdatePrep}.
        self._update: "dict | None" = None
        self._profile_update_context = None
        self._profile_update_toast = None
        self._profile_update_downloading.connect(self._on_profile_update_downloading)
        self._profile_update_finished.connect(self._on_profile_update_finished)
        self._picked.connect(self._on_picked)
        self._parsed.connect(self._on_parsed)
        self._status.connect(lambda t: self._overlay and self._overlay.set_status(t))
        self._log.connect(lambda t: self._win._append_log(t))
        self._dl.connect(self._on_dl)
        self._build.connect(lambda d, t: self._overlay and self._overlay.build_progress(d, t))
        self._workers.connect(lambda n, r: self._overlay and self._overlay.set_workers(n, r))
        self._packing.connect(
            lambda d, t, nm: self._overlay and self._overlay.set_packing(d, t, nm))
        self._needed.connect(
            lambda n, b: self._overlay and self._overlay.set_download_totals(n, b))
        self._finished.connect(self._on_finished)
        self._ask_manual.connect(self._on_ask_manual)
        self._ask_login.connect(self._on_ask_login)
        self._ask_resume.connect(self._on_ask_resume)
        self._verify_overlay = None
        self._verify_results: "list" = []
        self._vprogress.connect(
            lambda f, tf, b, tb: self._verify_overlay and self._verify_overlay.progress(f, tf, b, tb))
        self._vfinished.connect(self._on_verify_finished)

    # -- pick + parse -----------------------------------------------------------
    def start_import(self) -> None:
        game = self._win._gs.game
        if game is None or not game.is_configured():
            self._win._notify(self.tr("No configured game selected."), "warning")
            return
        if self._running:
            self._win._notify(self.tr("A Wabbajack install is already running."), "warning")
            return
        from Utils.wine_proton.portal_filechooser import pick_file
        pick_file(self.tr("Import Wabbajack modlist"),
                  lambda p: safe_emit(self._picked, p),
                  filters=[("Wabbajack modlist (*.wabbajack)", ["*.wabbajack"]),
                           ("All files", ["*"])])

    # -- gallery browser ----------------------------------------------------------
    BROWSER_KEY = "wabbajack_browser"

    def open_browser(self) -> None:
        """Open (or focus) the Wabbajack modlist browser tab."""
        game = self._win._gs.game
        if game is None or not game.is_configured():
            self._win._notify(self.tr("No configured game selected."), "warning")
            return
        if self._win._tabs.has_key(self.BROWSER_KEY):
            self._win._tabs.focus_key(self.BROWSER_KEY)
            return
        from gui_qt.wabbajack.wabbajack_browser_view import WabbajackBrowserView
        from Utils.config_paths import get_config_dir
        root = get_config_dir() / "wabbajack"
        view = WabbajackBrowserView(
            game, cache_path=root / "gallery.json", files_dir=root / "modlists",
            on_file_ready=self.open_file, log_fn=self._win._append_log,
            notify=self._win._notify)
        self._browser = view
        view.destroyed.connect(lambda *_: setattr(self, "_browser", None))
        self._win._tabs.open_tab(view, self.tr("Wabbajack"), key=self.BROWSER_KEY)

    def on_game_changed(self, game) -> None:
        view = getattr(self, "_browser", None)
        if view is None:
            return
        if game is None:
            self._win._tabs.close_tab(self.BROWSER_KEY)
            return
        view.set_game(game)

    def open_file(self, path, nexus=None, *, preferred_profile=None) -> None:
        """Read a ``.wabbajack`` file and open its import tab. *nexus* is
        ``{"slug", "revision", "domain"}`` when the file is a Wabbajack list
        downloaded from Nexus collections: the profiles it installs record it
        (``Utils.wabbajack.nexus_origin``) for the update check. For a profile
        update, *preferred_profile* chooses the installed version to update."""
        if self._running:
            self._win._notify(self.tr("A Wabbajack install is already running."), "warning")
            return
        self._pending_nexus = (Path(path), nexus) if nexus else None
        self._on_picked(path, preferred_profile)

    # -- LoversLab ----------------------------------------------------------------
    def loverslab_login(self) -> None:
        from gui_qt.wabbajack.loverslab_login_overlay import LoversLabLoginOverlay

        def done(ok):
            if ok:
                self._win._notify(self.tr("Logged in to LoversLab."), "info")

        LoversLabLoginOverlay.show_over(self._win, done)

    def loverslab_logout(self) -> None:
        from Utils.wabbajack.downloaders import loverslab_auth
        loverslab_auth.clear_session()
        self._win._notify(self.tr("LoversLab login cleared."), "info")

    def _on_picked(self, picked, preferred_profile=None) -> None:
        if not picked:
            return
        path = Path(picked)
        self._win._notify(self.tr("Reading {0}…").format(path.name), "info")
        game = self._win._gs.game

        def _worker():
            from Utils.wabbajack.wabbajack_file import WabbajackFileError, read_modlist
            try:
                modlist = read_modlist(path)
                if game is None:
                    return
                repair = self._repair_targets(game, modlist)
                update, from_version = self._update_targets(
                    game, modlist, preferred_profile=preferred_profile)
                fresh, existing = self._archive_requirements(path, modlist, game, repair, update)
                safe_emit(self._parsed, path, _ImportDetails(
                    game, modlist, repair, update, from_version, fresh, existing,
                    preferred_profile), None)
            except WabbajackFileError as exc:
                safe_emit(self._parsed, path, None, str(exc))
            except Exception as exc:
                safe_emit(self._parsed, path, None, f"Couldn't read {path.name}: {exc}")

        threading.Thread(target=_worker, daemon=True, name="wabbajack-parse").start()

    def _preflight(self, modlist, used, manual_skipped=0):
        from Utils.config_paths import get_download_cache_dir_for_game
        from Utils.ui_config import load_nexus_last_premium
        from Utils.wabbajack.downloaders import loverslab_auth
        from Utils.wabbajack.downloaders.game_file_source import game_file_originals
        from Utils.wabbajack.wabbajack_preflight import run_preflight
        game = self._win._gs.game
        nexus_ok = self._win._ensure_nexus_api() is not None and bool(load_nexus_last_premium())
        try:
            # The list's game files come from the Steam install, not a game copy.
            game_root = game.get_steam_install_path()
        except Exception:
            game_root = None
        from Utils.wabbajack.wabbajack_stock_game import game_stock_dir
        stock_dest = self._stock_game_dest(game, modlist)
        return run_preflight(
            modlist, active_game_name=game.name,
            stock_dir=game_stock_dir(modlist, game),
            stock_game_dest=stock_dest,
            staging_root=game.get_effective_mod_staging_path(),
            cache_dir=get_download_cache_dir_for_game(game.name),
            nexus_premium=nexus_ok, game_root=game_root,
            originals=game_file_originals(game, game_root),
            loverslab_logged_in=bool(loverslab_auth.load_session()),
            manual_resolved=(len(self._manual_found) if used is None
                             else len(used.intersection(self._manual_found))),
            used=used, manual_skipped=manual_skipped)

    def _on_parsed(self, path, details, error) -> None:
        if error is not None:
            self._win._notify(error, "error")
            return
        if self._win._gs.game is not details.game:
            return
        from gui_qt.wabbajack.wabbajack_import_view import WabbajackImportView
        key = "wabbajack_import"
        if self._win._tabs.has_key(key):
            self._win._tabs.close_tab(key)
        modlist = details.modlist
        self._path, self._modlist = path, modlist
        self._nexus_origin = self._take_nexus_origin(path)
        self._manual_found.clear()
        from Utils.wabbajack.wabbajack_install import profile_choices
        repairable, updatable = details.repair, details.update
        used = details.existing_archives if repairable or updatable else details.fresh_archives
        self._view = WabbajackImportView(
            modlist, self._preflight(modlist, used), profiles=profile_choices(modlist),
            repair_profiles=sorted(repairable.values()),
            update_profiles=sorted(updatable.values()), update_from=details.update_from,
            preselect=sorted(p for p in (repairable or updatable) if p),
            on_repair=lambda _p=None: self._start_install(repair=self._repair_targets()),
            on_update=lambda: self._start_update(preferred_profile=details.preferred_profile),
            on_verify=self._start_verify,
            on_install=self._start_install, on_login=self._login_from_view,
            on_manual=self._manual_from_view,
            on_checks_changed=self._refresh_preflight,
            download_cache=self._download_cache_dir(),
            used_archives=used, fresh_archives=details.fresh_archives)
        self._win._tabs.open_tab(
            self._view, self.tr("Wabbajack: {0}").format(modlist.name or path.stem), key=key)

    def _archive_requirements(self, path, modlist, game, repair, update):
        """Get fresh and in-place archive requirements on the parse worker."""
        from Utils.wabbajack.wabbajack_install import (
            archives_used,
            resume_archives_used,
        )

        stock_dest = self._stock_game_dest(
            game, modlist, log=lambda message: safe_emit(self._log, message))
        try:
            fresh = archives_used(modlist, game, build_stock=stock_dest is not None)
        except Exception as exc:
            safe_emit(self._log, f"Wabbajack: couldn't work out which archives the "
                                 f"install uses ({exc}); counting all of them")
            fresh = None
        existing: set[str] = set()
        try:
            for targets in (repair, update):
                if targets:
                    existing.update(resume_archives_used(
                        modlist, game, path, self._target_dirs(game, targets),
                        stock_game_dest=stock_dest))
        except Exception as exc:
            safe_emit(self._log, f"Wabbajack: couldn't estimate which archives the "
                                 f"repair or update needs ({exc}); using the fresh install count")
            return fresh, fresh
        return fresh, existing

    def _download_cache_dir(self) -> "Path | None":
        """The active game's download cache, where the install keeps its
        archives (the same folder _install_worker passes as download_dir)."""
        game = self._win._gs.game
        if game is None:
            return None
        try:
            from Utils.config_paths import get_download_cache_dir_for_game
            return get_download_cache_dir_for_game(game.name)
        except Exception:
            return None

    def _manual_from_view(self, archive_hash, path) -> None:
        """Keep verified paths for either action and for the install worker."""
        self._manual_found[archive_hash] = path

    def _refresh_preflight(self) -> None:
        if self._view is not None and self._modlist is not None:
            self._view.set_checks(self._preflight(
                self._modlist, self._view.used_archives, self._view.manual_skipped()))

    def _login_from_view(self) -> None:
        from gui_qt.wabbajack.loverslab_login_overlay import LoversLabLoginOverlay

        def done(ok):
            if ok:
                self._refresh_preflight()

        LoversLabLoginOverlay.show_over(self._win, done)

    # -- install ----------------------------------------------------------------
    def _repair_targets(self, game=None, modlist=None) -> "dict[str, str]":
        """``{MO2 profile: Mosaic profile}`` for every existing profile
        installed from this same modlist (name and version). One modlist can
        have produced several, so the MO2 profile each came from -- recorded
        at install time -- is what tells them apart."""
        from Utils.exe_launch.game_helpers import _profiles_for_game
        from Utils.profile.profile_state import read_wabbajack_modlist_info
        if modlist is None:
            game, modlist = self._win._gs.game, self._modlist
        found: "dict[str, str]" = {}
        if game is None or modlist is None:
            return found
        for name in _profiles_for_game(game.name):
            info = read_wabbajack_modlist_info(Path(game.get_profile_root()) / "profiles" / name)
            if (info and info.get("name") == modlist.name
                    and info.get("version") == modlist.version):
                found.setdefault(info.get("mo2_profile") or "", name)
        return found

    def _update_targets(self, game=None, modlist=None, *,
                        preferred_profile=None) -> "tuple[dict[str, str], str]":
        """``({MO2 profile: Mosaic profile}, installed version)`` for the
        existing profiles installed from an older version of this modlist
        (same name). With several older versions installed, the newest of
        them is offered unless *preferred_profile* selects a version."""
        from Utils.exe_launch.game_helpers import _profiles_for_game
        from Utils.profile.profile_state import read_wabbajack_modlist_info
        from Utils.wabbajack.gallery_updates import newer_version
        if modlist is None:
            game, modlist = self._win._gs.game, self._modlist
        if game is None or modlist is None:
            return {}, ""
        by_version: "dict[str, dict[str, str]]" = {}
        preferred_version = ""
        for name in _profiles_for_game(game.name):
            info = read_wabbajack_modlist_info(Path(game.get_profile_root()) / "profiles" / name)
            if (info and info.get("name") == modlist.name
                    and newer_version(str(info.get("version") or ""), modlist.version)):
                version = str(info.get("version"))
                mo2 = info.get("mo2_profile") or ""
                targets = by_version.setdefault(version, {})
                if name == preferred_profile:
                    preferred_version = version
                    targets[mo2] = name
                else:
                    targets.setdefault(mo2, name)
        if preferred_profile is not None:
            return by_version.get(preferred_version, {}), preferred_version
        if not by_version:
            return {}, ""
        newest = ""
        for v in by_version:
            if not newest or newer_version(newest, v):
                newest = v
        return by_version[newest], newest

    @staticmethod
    def _target_dirs(game, targets) -> "dict[str, Path]":
        root = Path(game.get_profile_root()) / "profiles"
        return {mo2: root / name for mo2, name in targets.items()}

    def _start_update(self, *, preferred_profile=None) -> None:
        """Update the profiles installed from an older version of this list
        in place (see ``Utils.wabbajack.wabbajack_update``)."""
        if self._running:
            return
        targets, old = self._update_targets(preferred_profile=preferred_profile)
        if not targets:
            return
        from Utils.profile.profile_backup import (
            create_backup,
            set_backup_kept,
            set_backup_label,
        )
        game = self._win._gs.game
        label = self.tr("Before update to {0} {1}").format(
            self._modlist.name, self._modlist.version)
        for nm in targets.values():
            d = Path(game.get_profile_root()) / "profiles" / nm
            try:
                b = create_backup(d, manual=True)
                set_backup_kept(b, True)
                set_backup_label(b, label)
            except OSError as exc:
                self._win._append_log(
                    f"[wabbajack] couldn't back up {nm} before the update: {exc}")
        self._update = {"old": old, "prep": None}
        self._start_install(repair=targets)

    def _start_install(self, profiles=None, repair=None) -> None:
        """Install one or more of the modlist's MO2 profiles.

        Each becomes a Mosaic profile of its own, but they share one copy of
        the mods: every profile keeps ``profile_specific_mods`` and its own
        overwrite/filemap/index, while its ``mods`` entry is a symlink to one
        folder beside ``profiles/``. A modlist's profiles differ only in which
        of a shared pool they enable, so staging the pool once is the whole
        point -- Fashionista - Steam is 405 mods and 69 GB for all 17.
        """
        from gui_qt.wabbajack.wabbajack_install_overlay import WabbajackInstallOverlay
        from Utils.exe_launch.game_helpers import _create_profile, _profiles_for_game
        from Utils.profile.profile_state import link_shared_mods
        from Utils.wabbajack.wabbajack_install import (
            REUSING_MOD_FILES,
            WabbajackInstallCallbacks,
            WabbajackInstallControl,
        )
        if self._running:
            return
        game = self._win._gs.game
        modlist = self._modlist
        if isinstance(profiles, str):
            profiles = [profiles]
        if repair:
            targets = self._target_dirs(game, repair)
        else:
            names = _profile_names_for(modlist.name, list(profiles or []),
                                       set(_profiles_for_game(game.name)), game)
            group = _profile_base_name(modlist.name)
            # One profile needs no sharing: it keeps its own mods folder, as
            # every Wabbajack install did before.
            shared = (Path(game.get_mod_staging_path()).parent / "shared_mods" / group
                      if len(names) > 1 else None)
            targets, made = {}, []
            try:
                for mo2, nm in names.items():
                    d = Path(_create_profile(game.name, nm, profile_specific_mods=True))
                    made.append(d)
                    if shared is not None:
                        link_shared_mods(d, shared, group)
                    targets[mo2] = d
            except Exception as exc:
                for d in made:          # don't leave half a set behind
                    shutil.rmtree(d, ignore_errors=True)
                self._win._notify(self.tr("Could not create profile: {0}").format(exc), "error")
                return

        self._running = True
        self._profile_dirs = list(targets.values())
        self._profile_names = [d.name for d in targets.values()]
        name = self._profile_names[0]
        self._profile_name = name
        if self._view is not None:
            self._view.set_installing(True)
            # The install does its own download-folder scan; two watchers
            # hashing the same files helps nobody.
            self._view.stop_manual_queue()
        self._control = WabbajackInstallControl()
        self._overlay = WabbajackInstallOverlay.show_over(
            self._win, self.tr("Installing {0}").format(modlist.name or name),
            len(modlist.archives), modlist.total_archive_size,
            on_cancel=self._control.cancel.set, on_close=self._on_overlay_closed)

        def status(message):
            if message == REUSING_MOD_FILES:
                message = self.tr("Reusing installed mod files.")
            safe_emit(self._status, str(message))

        callbacks = WabbajackInstallCallbacks(
            on_status=status,
            on_log=lambda t: safe_emit(self._log, str(t)),
            on_download_start=lambda h, nm, sz: safe_emit(self._dl, "start", (h, nm, sz)),
            on_download_progress=lambda h, c, t: safe_emit(self._dl, "progress", (h, c, t)),
            on_download_finish=lambda h, ok: safe_emit(self._dl, "finish", (h, ok)),
            on_build_progress=lambda d, t: safe_emit(self._build, int(d), int(t)),
            on_workers=lambda n, r: safe_emit(self._workers, int(n), str(r)),
            on_packing=lambda d, t, nm: safe_emit(self._packing, int(d), int(t), str(nm)),
            on_archives_needed=lambda n, b: safe_emit(self._needed, int(n), int(b)),
            request_manual_download=self._blocking(self._ask_manual, ("archive", "reason")),
        )
        api = self._win._ensure_nexus_api()
        threading.Thread(target=self._install_worker,
                         args=(game, api, targets, callbacks, self._control, bool(repair)),
                         daemon=True, name="wabbajack-install").start()

    # -- check installed files --------------------------------------------------
    def _active_wabbajack_profile(self):
        from Utils.profile.profile_state import read_wabbajack_modlist_info
        game = self._win._gs.game
        if game is None or not game.is_configured():
            self._win._notify(self.tr("No configured game selected."), "warning")
            return
        if self._running:
            self._win._notify(self.tr("A Wabbajack install is already running."), "warning")
            return
        name = self._win._gs.profile
        profile_dir = Path(game.get_profile_root()) / "profiles" / name
        info = read_wabbajack_modlist_info(profile_dir)
        if not info:
            self._win._notify(self.tr("Profile '{0}' wasn't installed from a Wabbajack "
                                      "modlist.").format(name), "warning")
            return
        return game, name, profile_dir, info

    def update_active_profile(self) -> None:
        """Find the active profile's latest modlist and open it for import."""
        from Utils.wabbajack.nexus_origin import nexus_origin

        profile = self._active_wabbajack_profile()
        if profile is None or self._profile_update_context is not None:
            return
        game, profile_name, profile_dir, info = profile
        origin = nexus_origin(info)
        source = Path(info.get("source_file") or "")
        name = info.get("name") or (origin["slug"] if origin else source.stem) or profile_name
        version = info.get("version") or (str(origin["revision"]) if origin else "?")
        self._profile_update_context = game, profile_name, name, version
        self._profile_update_toast = self._win._notify(
            self.tr("Checking for updates to the Wabbajack list {0}…").format(name),
            "info", sticky=True)
        domain = getattr(game, "nexus_game_domain", "")
        api = getattr(self._win, "_nexus_api", None)
        threading.Thread(
            target=self._profile_update_worker,
            args=(info, game, profile_dir, source, origin, domain, api),
            daemon=True, name="wabbajack-profile-update").start()

    def _profile_update_worker(self, info, game, profile_dir, source, origin, domain, api) -> None:
        from Utils.config_paths import get_config_dir
        from Utils.wabbajack.gallery_updates import profile_gallery_update
        from Utils.wabbajack.wabbajack_gallery import fetch_modlist_file, local_file_for
        from Utils.wabbajack.wabbajack_update import (
            backfill_list_modlist,
            backfill_profiles_using_source,
        )

        log = lambda msg: safe_emit(self._log, msg)
        try:
            folder = get_config_dir() / "wabbajack" / "modlists"
            if origin:
                outcome, path, origin = self._nexus_profile_update(
                    origin, domain, api, folder,
                    before_download=lambda: backfill_list_modlist(profile_dir, game, log))
            else:
                entry, update = profile_gallery_update(info, game.name, log)
                if update:
                    safe_emit(self._profile_update_downloading)
                    backfill_list_modlist(profile_dir, game, log)
                    backfill_profiles_using_source(local_file_for(entry, folder), game, log)
                    path = fetch_modlist_file(entry, folder)
                    outcome = "open"
                else:
                    path = None
                    outcome = "missing" if entry is None else "current"
            if outcome in ("current", "missing") and source.is_file():
                path = source
            safe_emit(self._profile_update_finished, outcome, path, origin)
        except Exception as exc:
            safe_emit(self._log, f"[wabbajack] profile update failed: {exc}")
            safe_emit(self._profile_update_finished, "error", None, None)

    def _nexus_profile_update(self, origin, domain, api, folder, *, before_download):
        from Nexus.nexus_api import NexusAPI, is_wabbajack_schema
        from Nexus.nexus_oauth import load_oauth_tokens
        from Utils.wabbajack.nexus_origin import newer_revision, nexus_modlist_path

        if api is None:
            tokens = load_oauth_tokens()
            if tokens is None:
                return "login", None, None
            api = NexusAPI.from_oauth(tokens)
        slug = origin["slug"]
        domain = origin["domain"] or domain
        origin = {**origin, "domain": domain}
        release = api.get_collection_latest_release(slug, domain)
        if release is None or not is_wabbajack_schema(
                (release.get("collectionSchema") or {}).get("version")):
            return "missing", None, origin
        revision = int(release["revisionNumber"])
        if not newer_revision(origin, revision):
            return "current", None, origin
        dest = nexus_modlist_path(folder, slug, revision)
        if not dest.is_file():
            link = release.get("downloadLink")
            if not link:
                raise RuntimeError(f"No download link for Nexus list {slug} revision {revision}")
            safe_emit(self._profile_update_downloading)
            before_download()
            dest = api.download_collection_file(link, dest)
            if dest is None:
                raise RuntimeError(f"Couldn't download Nexus list {slug} revision {revision}")
        return "open", dest, {**origin, "revision": revision}

    def _on_profile_update_downloading(self) -> None:
        if self._profile_update_toast is not None:
            name = self._profile_update_context[2]
            self._profile_update_toast.set_text(
                self.tr("Downloading the Wabbajack list {0}…").format(name))

    def _on_profile_update_finished(self, outcome, path, origin) -> None:
        game, profile_name, name, version = self._profile_update_context
        self._profile_update_context = None
        toast = self._profile_update_toast
        self._profile_update_toast = None
        if toast is not None:
            toast.dismiss()
        if outcome == "error":
            self._win._notify(self.tr("Couldn't check for or download an update for '{0}'. "
                                      "See the log for details.").format(name), "error")
        elif outcome == "login":
            self._win._notify(self.tr("Log in to Nexus to check for updates to '{0}'.")
                              .format(name), "warning")
        elif outcome == "missing":
            self._win._notify(self.tr("Couldn't find '{0}' in the Wabbajack gallery or on Nexus.")
                              .format(name), "warning")
        elif outcome == "current":
            self._win._notify(self.tr("'{0}' {1} is the newest version.")
                              .format(name, version), "info")
        if path is not None:
            if game is self._win._gs.game and profile_name == self._win._gs.profile:
                self.open_file(path, nexus=origin, preferred_profile=profile_name)
            else:
                self._win._notify(self.tr("The active profile changed while checking for updates."),
                                  "warning")

    def verify_active_profile(self) -> None:
        """Wabbajack menu: check the active profile's files against the
        modlist it was installed from, without opening the modlist first."""
        profile = self._active_wabbajack_profile()
        if profile is None:
            return
        game, name, profile_dir, info = profile
        source = Path(info.get("source_file") or "")
        if not source.is_file():
            self._win._notify(self.tr("The modlist file this profile was installed from is "
                                      "gone: {0}. Import it again to check the profile.")
                              .format(source), "warning")
            return
        self._begin_verify(game, [(info.get("mo2_profile") or "", profile_dir)],
                           name, source=source)

    def _start_verify(self) -> None:
        """Import view: check every profile installed from this modlist."""
        game, modlist = self._win._gs.game, self._modlist
        repair = self._repair_targets()
        if self._running or game is None or modlist is None or not repair:
            return
        root = Path(game.get_profile_root()) / "profiles"
        self._begin_verify(game, [(mo2, root / nm) for mo2, nm in repair.items()],
                           ", ".join(sorted(repair.values())))

    def _begin_verify(self, game, targets, names: str, source: "Path | None" = None) -> None:
        """Check ``targets`` -- ``(MO2 profile, profile dir)`` -- against the
        modlist (see ``wabbajack_verify``) in the background. ``source`` is a
        ``.wabbajack`` to read first, when none is open."""
        from gui_qt.wabbajack.wabbajack_verify_overlay import WabbajackVerifyOverlay
        from Utils.wabbajack.wabbajack_install import WabbajackInstallControl
        self._running = True
        if self._view is not None:
            self._view.set_installing(True)
        self._control = WabbajackInstallControl()
        self._verify_overlay = WabbajackVerifyOverlay.show_over(
            self._win, self.tr("Checking the files of {0}").format(names),
            on_cancel=self._control.cancel.set, on_repair=self._repair_after_verify,
            on_close=self._on_verify_overlay_closed)
        threading.Thread(target=self._verify_worker,
                         args=(game, targets, self._control, source),
                         daemon=True, name="wabbajack-verify").start()

    def _verify_worker(self, game, targets, control, source=None) -> None:
        from Utils.wabbajack.wabbajack_verify import verify_install
        try:
            if source is not None:
                from Utils.wabbajack.wabbajack_file import read_modlist
                self._modlist, self._path = read_modlist(source), source
            # A Wabbajack profile keeps its own mods folder, or a link to the
            # one its modlist's profiles share: those are checked together.
            groups: "dict[Path, list]" = {}
            for mo2, profile_dir in targets:
                staging = profile_dir / "mods"
                groups.setdefault(staging.resolve(), []).append((profile_dir, mo2 or None))
            results = []
            for staging, profiles in groups.items():
                if control.cancel.is_set():
                    break
                report = verify_install(
                    self._modlist, self._path, game, profiles, staging,
                    cancel=control.cancel,
                    progress=lambda f, tf, b, tb: safe_emit(self._vprogress, f, tf, b, tb))
                results.append((staging, report))
            safe_emit(self._vfinished, results, None)
        except Exception as exc:
            import traceback
            safe_emit(self._log, f"[wabbajack] file check error: {exc}\n{traceback.format_exc()}")
            safe_emit(self._vfinished, None, str(exc))

    def _on_verify_finished(self, results, error) -> None:
        from Utils.wabbajack.wabbajack_verify import verify_summary
        self._running = False
        if self._view is not None:
            self._view.set_installing(False)
        if error is not None:
            if self._verify_overlay is not None:
                self._verify_overlay.finish(
                    self.tr("The check stopped with an error: {0}. "
                            "See the log for details.").format(error), False)
            return
        self._verify_results = results
        texts, bad, ok = [], 0, True
        for staging, report in results:
            log = self._win._append_log
            log(f"[wabbajack] checked {report.checked} file(s) in {staging}: "
                f"{len(report.repairable)} missing or damaged, "
                f"{len(report.problems) - len(report.repairable)} changed since the install")
            for mod, problems in report.by_mod().items():
                log(f"[wabbajack]   {mod}: {len(problems)} file(s)")
                for p in problems:
                    note = f" (same as {p.note})" if p.note else ""
                    log(f"[wabbajack]     {p.reason}: {p.path}{note}")
            texts.append(verify_summary(report))
            bad += len(report.repairable)
            ok = ok and report.ok
        if any(r.problems for _, r in results):
            texts.append(self.tr("Every file is listed in the log."))
        if self._verify_overlay is not None:
            self._verify_overlay.finish(" ".join(texts), ok,
                                        repairable=0 if any(r.cancelled for _, r in results)
                                        else bad)

    def _repair_after_verify(self) -> None:
        """Delete what the check rejected, then run a Repair: it rebuilds what
        is missing, which now includes those files."""
        from Utils.wabbajack.wabbajack_verify import remove_bad_files
        removed = 0
        for staging, report in self._verify_results:
            removed += remove_bad_files(report, staging, self._win._append_log)
        self._win._append_log(f"[wabbajack] deleted {removed} file(s) that didn't match; "
                              "repairing")
        self._verify_results = []
        self._start_install(repair=self._repair_targets())

    def _on_verify_overlay_closed(self) -> None:
        self._verify_overlay = None

    def _stock_game_dest(self, game, modlist=None, *, log=None) -> "Path | None":
        """Where this list's own game folder (Stock Game) is built as a game
        copy, or None when the list has none or the game can't use copies."""
        if not getattr(game, "supports_game_copy", False):
            return None
        from Utils.wabbajack.wabbajack_stock_game import (
            game_stock_dir,
            stock_game_destination,
        )
        modlist = modlist if modlist is not None else self._modlist
        if game_stock_dir(modlist, game) is None:
            return None
        try:
            return stock_game_destination(game, modlist)
        except Exception as exc:                          # noqa: BLE001
            (log or self._win._append_log)(f"[wabbajack] can't place the modlist's game copy: {exc}")
            return None

    def _install_worker(self, game, api, targets, callbacks, control, resume=False) -> None:
        from Nexus.nexus_download import NexusDownloader
        from Utils.config_paths import get_download_cache_dir_for_game
        from Utils.wabbajack.wabbajack_directives import path_substitutions
        from Utils.wabbajack.wabbajack_install import run_wabbajack_install
        from Utils.wine_proton.wine_paths import to_wine_path
        try:
            download_dir = get_download_cache_dir_for_game(game.name)
            profile_dir = next(iter(targets.values()))
            # Resolve the new profile's staging first: the substitution table
            # must describe where this profile's files actually live.
            game.set_active_profile_dir(profile_dir)
            game.load_paths()

            kept = keep_mods = mod_choices = None
            reuse_sources = []
            if resume:
                reuse_sources.extend(game.get_mod_staging_path_for_profile(other)
                                     for other in list(targets.values())[1:])
            update = self._update
            if update is not None:
                from Utils.wabbajack.wabbajack_update import backup_dir_for

                prep = self._prepare_update(game, targets, update["old"], callbacks, control)
                update["prep"] = prep
                if prep.cancelled:
                    from Utils.wabbajack.wabbajack_install import WabbajackInstallReport
                    report = WabbajackInstallReport()
                    report.cancelled = True
                    safe_emit(self._finished, report, None)
                    return
                kept, keep_mods = prep.kept, prep.keep_mods
                mod_choices = prep.choices
                # The same backup can still hold sources after an interrupted update.
                reuse_sources.append(prep.backup or backup_dir_for(
                    Path(game.get_effective_mod_staging_path()), self._modlist.name, update["old"]))
            elif resume:
                # A Repair rewrites modlist.txt too: keep what the user made of
                # it (their enable/disable changes, the mods they added).
                from Utils.wabbajack.wabbajack_update import capture_user_choices
                mod_choices, kept, _list_mods = capture_user_choices(
                    list(targets.values()), game,
                    Path(game.get_effective_mod_staging_path()), self._modlist.name,
                    lambda m: callbacks.on_log(f"[wabbajack] {m}"))

            # Deleting a profile does not delete shared staging, so a re-import
            # can usually reuse most of what the last run built. Offer that
            # rather than silently rebuilding -- or silently reusing files the
            # user may have meant to discard.
            if not resume:
                from Utils.wabbajack.wabbajack_install import prebuilt_mod_count
                present, total = prebuilt_mod_count(
                    self._modlist, Path(game.get_effective_mod_staging_path()))
                if present:
                    ask = self._blocking(self._ask_resume, ("present", "total"))
                    resume = bool(ask(present, total))

            # A list with its own game folder (Stock Game) gets it built as a
            # game copy its profiles run on; its files' GAME_PATH points there.
            stock_dest = self._stock_game_dest(game)
            game_path = stock_dest or game.get_game_path()
            substitutions = path_substitutions(
                game_path=to_wine_path(game_path) if game_path else None,
                install_path=to_wine_path(Path(game.get_effective_mod_staging_path()).parent),
                download_path=to_wine_path(download_dir))
            report = run_wabbajack_install(
                wabbajack_path=self._path, modlist=self._modlist, game=game,
                profile_dirs=targets, download_dir=download_dir,
                nexus_downloader=(NexusDownloader(api, download_dir=download_dir)
                                  if api is not None else None),
                substitutions=substitutions, callbacks=callbacks, control=control,
                manual_resolved=dict(self._manual_found), resume=resume, reuse_sources=reuse_sources,
                stock_game_dest=stock_dest, kept_entries=kept, keep_mods=keep_mods,
                mod_choices=mod_choices)
            safe_emit(self._finished, report, None)
        except Exception as exc:
            import traceback
            safe_emit(self._log, f"[wabbajack] install error: {exc}\n{traceback.format_exc()}")
            safe_emit(self._finished, None, str(exc))

    def _prepare_update(self, game, targets, old_version, callbacks, control):
        """Worker thread: check the installed files against the new version
        and move aside what it changed or dropped."""
        from Utils.wabbajack.wabbajack_update import prepare_update
        callbacks.on_status("Checking the installed files against the new version…")

        def progress(done, total, _b, _tb):
            callbacks.on_build_progress(done, total)
        return prepare_update(
            self._modlist, self._path, game,
            [(d, mo2 or None) for mo2, d in targets.items()],
            Path(game.get_effective_mod_staging_path()),
            list_name=self._modlist.name, old_version=old_version,
            log=lambda m: callbacks.on_log(f"[wabbajack] {m}"),
            progress=progress, cancel=control.cancel)

    @staticmethod
    def _blocking(signal, arg_names):
        """A worker-side callback that asks the UI and waits for the answer."""
        def ask(*args):
            payload = dict(zip(arg_names, args))
            payload.update(holder={"result": None}, event=threading.Event())
            safe_emit(signal, payload)
            payload["event"].wait()
            return payload["holder"]["result"]
        return ask

    # -- UI-thread slots --------------------------------------------------------
    def _on_dl(self, kind, payload) -> None:
        if self._overlay is None:
            return
        getattr(self._overlay, {"start": "dl_start", "progress": "dl_progress",
                                "finish": "dl_finish"}[kind])(*payload)

    def _answer(self, payload, result) -> None:
        payload["holder"]["result"] = result
        payload["event"].set()

    def _on_ask_manual(self, payload) -> None:
        from gui_qt.wabbajack.manual_download_overlay import ManualDownloadOverlay
        if self._control is not None and self._control.cancel.is_set():
            self._answer(payload, None)
            return
        from gui_qt.wabbajack.manual_download_overlay import CANCEL_INSTALL

        def done(result):
            if result == CANCEL_INSTALL:
                if self._control is not None:
                    self._control.cancel.set()
                result = None
            self._answer(payload, result)

        modlist = self._modlist
        ManualDownloadOverlay.show_over(
            self._win, payload["archive"], payload["reason"], done,
            others=modlist.archives if modlist is not None else ())

    def _on_ask_resume(self, payload) -> None:
        """Offer to reuse mod folders a previous run already built."""
        from PySide6.QtWidgets import QMessageBox
        if self._control is not None and self._control.cancel.is_set():
            self._answer(payload, False)
            return
        present, total = payload["present"], payload["total"]
        box = QMessageBox(self._win)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(self.tr("Reuse existing files?"))
        box.setText(self.tr("{0} of {1} mod folders from this modlist are already "
                            "in the staging folder.").format(present, total))
        box.setInformativeText(self.tr(
            "Reuse them and only build what is missing, or rebuild everything "
            "from scratch?\n\nFiles that don't match the modlist are rebuilt "
            "either way."))
        reuse = box.addButton(self.tr("Reuse"), QMessageBox.ButtonRole.AcceptRole)
        box.addButton(self.tr("Rebuild all"), QMessageBox.ButtonRole.DestructiveRole)
        box.setDefaultButton(reuse)
        box.exec()
        self._answer(payload, box.clickedButton() is reuse)

    def _on_ask_login(self, payload) -> None:
        from gui_qt.wabbajack.loverslab_login_overlay import LoversLabLoginOverlay
        LoversLabLoginOverlay.show_over(self._win, lambda ok: self._answer(payload, bool(ok)))

    def _on_finished(self, report, error) -> None:
        self._running = False
        update, self._update = self._update, None
        if self._view is not None:
            self._view.set_installing(False)
        if error is not None:
            if self._overlay is not None:
                self._overlay.finish(self.tr("The install stopped with an error: {0}. "
                                             "See the log for details.").format(error), False)
            return
        for name, why in report.failed_archives:
            self._win._append_log(f"[wabbajack] download failed: {name}: {why}")
        for to, why in report.failed_directives:
            self._win._append_log(f"[wabbajack] couldn't build {to}: {why}")
        self._snapshot_as_installed(report)
        self._record_nexus_origin()
        text, ok = install_summary(report, self._profile_names or [self._profile_name])
        if update is not None and not report.cancelled:
            from Utils.wabbajack.wabbajack_update import update_summary
            extra = update_summary(update["prep"], update["old"], self._modlist.version,
                                   report.kept_choices)
            if extra:
                text = f"{extra} {text}"
        if self._overlay is not None:
            self._overlay.finish(text, ok)
        if self._profile_name:
            self._win._select_installed_collection_profile(self._profile_name)

    def _take_nexus_origin(self, path) -> "dict | None":
        """The Nexus origin open_file was given, if *path* is the file it came
        with; a list opened another way (gallery, file picker) has none."""
        pending, self._pending_nexus = self._pending_nexus, None
        if pending is not None and Path(pending[0]) == Path(path):
            return pending[1]
        return None

    def _record_nexus_origin(self) -> None:
        """Record on each installed profile the Nexus collection the list was
        downloaded from, for the update check (Utils.wabbajack.nexus_origin)."""
        origin = self._nexus_origin
        if not origin:
            return
        from Utils.wabbajack.nexus_origin import record_nexus_origin
        for d in self._profile_dirs:
            try:
                record_nexus_origin(d, origin["slug"], origin["revision"],
                                    origin.get("domain", ""))
            except Exception as exc:
                self._win._append_log(f"[wabbajack] couldn't record the Nexus "
                                      f"revision on {Path(d).name}: {exc}")

    def _snapshot_as_installed(self, report) -> None:
        """Keep each new profile's as-installed state as a backup it can be
        reverted to.

        A Wabbajack modlist is a fixed setup its author tested; enabling or
        removing a mod afterwards should be undoable without reinstalling
        70 GB. The backup holds the profile's modlist, load order and
        settings -- which is the whole of what the modlist decides -- and is
        marked kept so pruning never reaches it.
        """
        from Utils.profile.profile_backup import (
            create_backup,
            set_backup_kept,
            set_backup_label,
        )
        label = self.tr("As installed — {0} {1}").format(
            getattr(self._modlist, "name", "") or self.tr("Wabbajack modlist"),
            getattr(self._modlist, "version", "") or "").strip()
        for d in self._profile_dirs:
            try:
                b = create_backup(d, manual=True)
                set_backup_kept(b, True)
                set_backup_label(b, label)
            except OSError as exc:
                self._win._append_log(
                    f"[wabbajack] couldn't save the as-installed state for {d.name}: {exc}")

    def _on_overlay_closed(self) -> None:
        self._overlay = None
