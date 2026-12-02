"""Integration test for gui_qt.wabbajack.wabbajack_controller: the real
controller, import view, install overlay and manual-download overlay, with a
real install running on its worker thread. The worker's automatic download
fails its hash check, so it blocks on a manual-download request that the UI
thread answers -- exercising the signal/Event hand-off between the two
threads, not just each side alone.

Faked: the network (the downloader the dispatcher returns), the OS file
picker, profile creation, and the main window around the controller.
"""
from __future__ import annotations

import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMainWindow, QPushButton

from test_wabbajack_install_pipeline import _build
from Utils.wabbajack.downloaders.http_source import WabbajackDownloadResult


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def _wait_until(app, cond, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        app.processEvents()
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError("timed out waiting for the UI")


def _button(root, label):
    return next(b for b in root.findChildren(QPushButton) if b.text() == label and b.isVisible())


class FakeGame:
    name = "Skyrim Special Edition"

    def __init__(self, staging):
        self.staging = staging

    def is_configured(self):
        return True

    def set_active_profile_dir(self, path):
        pass

    def load_paths(self):
        pass

    def get_effective_mod_staging_path(self):
        return self.staging

    def get_game_path(self):
        return "/games/Skyrim"


class FakeTabs:
    def __init__(self):
        self.opened = {}

    def has_key(self, key):
        return key in self.opened

    def close_tab(self, key):
        self.opened.pop(key, None)

    def open_tab(self, widget, title, key=None):
        self.opened[key] = (widget, title)


class FakeWindow(QMainWindow):
    def __init__(self, game):
        super().__init__()
        self.resize(1000, 700)
        self._gs = SimpleNamespace(game=game)
        self._tabs = FakeTabs()
        self.notices, self.logs, self.selected = [], [], []

    def _notify(self, text, kind):
        self.notices.append((kind, text))

    def _append_log(self, text):
        self.logs.append(text)

    def _ensure_nexus_api(self):
        return None

    def _select_installed_collection_profile(self, name, rescan_index=False):
        self.selected.append(name)


def test_import_and_install_with_manual_fallback(qapp, tmp_path, monkeypatch):
    from Utils.exe_launch import game_helpers
    from Utils.wabbajack import wabbajack_install
    from Utils.wabbajack.downloaders import loverslab_auth
    from Utils.wine_proton import portal_filechooser
    from gui_qt.wabbajack import wabbajack_controller as wc

    wj, _modlist, src = _build(tmp_path)
    staging = tmp_path / "staging" / "mods"
    profile_dir = tmp_path / "staging" / "profiles" / "Test_List"

    def create_profile(game_name, name, profile_specific_mods=False):
        assert name == "Test_List"
        profile_dir.mkdir(parents=True)
        return str(profile_dir)

    monkeypatch.setattr(game_helpers, "_create_profile", create_profile)
    monkeypatch.setattr(game_helpers, "_profiles_for_game", lambda name: [])
    monkeypatch.setattr("Utils.config_paths.get_download_cache_dir_for_game",
                        lambda name: tmp_path / "downloads")
    monkeypatch.setattr("Utils.ui_config.load_nexus_last_premium", lambda: False)
    monkeypatch.setattr(loverslab_auth, "load_session", lambda: {})
    monkeypatch.setattr(wabbajack_install, "_rebuild_index", lambda *a: None)

    def corrupt(state, dest, **kw):
        dest.write_bytes(b"truncated")
        return WabbajackDownloadResult(success=True, file_path=dest)

    monkeypatch.setattr(wabbajack_install, "resolve_downloader", lambda state: corrupt)
    # The OS picker answers on a worker thread, like the real portal does.
    monkeypatch.setattr(portal_filechooser, "pick_file",
                        lambda title, cb, filters=None: cb(src))

    win = FakeWindow(FakeGame(staging))
    win.show()
    controller = wc.WabbajackController(win)

    # Pick the file -> parsed on a worker -> the import view opens.
    controller._picked.emit(wj)
    _wait_until(qapp, lambda: "wabbajack_import" in win._tabs.opened)
    view, title = win._tabs.opened["wabbajack_import"]
    assert title == "Wabbajack: Test List"
    win.setCentralWidget(view)
    qapp.processEvents()

    # Install: the worker's download fails its hash check, so it blocks on
    # the manual-download overlay until "Choose file…" is clicked.
    QTest.mouseClick(_button(view, "Install as new profile"), Qt.LeftButton)
    _wait_until(qapp, lambda: any(b.text() == "Choose file…" and b.isVisible()
                                  for b in win.findChildren(QPushButton)))
    QTest.mouseClick(_button(win, "Choose file…"), Qt.LeftButton)

    _wait_until(qapp, lambda: win.selected == ["Test_List"])
    overlay = controller._overlay
    assert overlay is not None
    assert overlay._summary.isVisible()
    assert overlay._summary.text().startswith("Installed 2 mods into the profile 'Test_List'.")
    assert (staging / "ModA" / "ModA.esp").read_bytes() == b"ESP BYTES"
    assert (profile_dir / "plugins.txt").read_bytes() == b"*ModA.esp\n"

    QTest.mouseClick(_button(win, "Close"), Qt.LeftButton)
    qapp.processEvents()
    assert controller._overlay is None


def test_unreadable_file_is_reported_not_opened(qapp, tmp_path):
    from gui_qt.wabbajack import wabbajack_controller as wc
    bad = tmp_path / "broken.wabbajack"
    bad.write_bytes(b"not a zip")
    win = FakeWindow(FakeGame(tmp_path / "mods"))
    controller = wc.WabbajackController(win)
    controller._picked.emit(bad)
    _wait_until(qapp, lambda: any(k == "error" for k, _ in win.notices))
    assert "wabbajack_import" not in win._tabs.opened


def test_install_summary_wording():
    from gui_qt.wabbajack.wabbajack_controller import install_summary
    from Utils.wabbajack.wabbajack_install import WabbajackInstallReport
    text, ok = install_summary(WabbajackInstallReport(installed_mods=["A"]), "P")
    assert ok and text == "Installed 1 mod into the profile 'P'."
    text, ok = install_summary(WabbajackInstallReport(
        installed_mods=["A", "B"], failed_archives=[("x", "404")]), "P")
    assert not ok and "1 download(s) couldn't be completed" in text and "See the log" in text
    text, ok = install_summary(WabbajackInstallReport(cancelled=True), "P")
    assert not ok and text.startswith("Install cancelled.")


def test_import_view_requires_a_profile_choice_when_there_are_several(qapp):
    from gui_qt.wabbajack.wabbajack_import_view import WabbajackImportView
    from Utils.wabbajack.wabbajack_manifest import parse_modlist
    chosen = []
    view = WabbajackImportView(parse_modlist({"Name": "Horizon"}), [],
                               profiles=["Horizon - GOG", "Horizon - Steam"],
                               on_install=chosen.append, on_login=lambda: None)
    view.show()
    qapp.processEvents()
    install = next(b for b in view.findChildren(QPushButton)
                   if b.text() == "Install as new profile")
    assert not install.isEnabled()  # nothing preselected
    assert view.selected_profiles() == []

    view._profile_list.item(1).setCheckState(Qt.Checked)
    qapp.processEvents()
    assert install.isEnabled()
    QTest.mouseClick(install, Qt.LeftButton)
    assert chosen == [["Horizon - Steam"]]


def test_import_view_installs_every_ticked_profile(qapp):
    """A modlist's profiles are variants of one setup, so several can be
    installed at once -- the VtMB list Fashionista - Steam ships 17."""
    from gui_qt.wabbajack.wabbajack_import_view import WabbajackImportView
    from Utils.wabbajack.wabbajack_manifest import parse_modlist
    chosen = []
    view = WabbajackImportView(parse_modlist({"Name": "Fashionista"}), [],
                               profiles=["Fashionista", "LA by Night", "War Games"],
                               on_install=chosen.append, on_login=lambda: None)
    view.show()
    qapp.processEvents()
    QTest.mouseClick(next(b for b in view.findChildren(QPushButton)
                          if b.text() == "Select all"), Qt.LeftButton)
    qapp.processEvents()
    install = next(b for b in view.findChildren(QPushButton)
                   if b.text() == "Install as 3 new profiles")
    assert install.isEnabled()
    QTest.mouseClick(install, Qt.LeftButton)
    assert chosen == [["Fashionista", "LA by Night", "War Games"]]

    QTest.mouseClick(next(b for b in view.findChildren(QPushButton)
                          if b.text() == "Select none"), Qt.LeftButton)
    qapp.processEvents()
    assert not install.isEnabled() and view.selected_profiles() == []


def test_import_view_has_no_picker_for_a_single_profile(qapp):
    from gui_qt.wabbajack.wabbajack_import_view import WabbajackImportView
    from Utils.wabbajack.wabbajack_manifest import parse_modlist
    chosen = []
    view = WabbajackImportView(parse_modlist({}), [], profiles=["Main"],
                               on_install=chosen.append, on_login=lambda: None)
    assert view._profile_list is None
    QTest.mouseClick(next(b for b in view.findChildren(QPushButton)
                          if b.text() == "Install as new profile"), Qt.LeftButton)
    assert chosen == [[]]


def test_install_summary_groups_skipped_files():
    from gui_qt.wabbajack.wabbajack_controller import install_summary
    from Utils.wabbajack.wabbajack_install import WabbajackInstallReport
    unplaced = ["ModOrganizer.exe"] + [f"dlls/{i}.dll" for i in range(40)] + \
               [f"plugins/{i}.py" for i in range(9)] + ["stylesheets/a.qss"] * 2
    text, _ok = install_summary(WabbajackInstallReport(installed_mods=["A"],
                                                       unplaced_files=unplaced), "P")
    assert "Skipped 52 file(s)" in text
    assert "dlls (40), plugins (9), stylesheets (2) and 1 more" in text
    assert "ModOrganizer.exe" not in text


def test_controller_passes_the_chosen_profile_to_the_install(qapp, tmp_path, monkeypatch):
    from Utils.exe_launch import game_helpers
    from Utils.wabbajack import wabbajack_install
    from Utils.wabbajack.wabbajack_manifest import parse_modlist
    from gui_qt.wabbajack import wabbajack_controller as wc

    monkeypatch.setattr(game_helpers, "_create_profile",
                        lambda g, name, profile_specific_mods=False: str(tmp_path / name))
    monkeypatch.setattr(game_helpers, "_profiles_for_game", lambda name: [])
    monkeypatch.setattr("Utils.config_paths.get_download_cache_dir_for_game",
                        lambda name: tmp_path / "downloads")
    seen = {}

    def fake_install(**kw):
        seen.update(kw)
        return wabbajack_install.WabbajackInstallReport(installed_mods=["A"])

    monkeypatch.setattr(wabbajack_install, "run_wabbajack_install", fake_install)
    win = FakeWindow(FakeGame(tmp_path / "mods"))
    win.show()
    controller = wc.WabbajackController(win)
    controller._path = tmp_path / "Horizon.wabbajack"
    controller._modlist = parse_modlist({"Name": "Horizon"})
    controller._start_install(["Horizon - Steam"])
    _wait_until(qapp, lambda: win.selected == ["Horizon_-_Steam"])
    assert list(seen["profile_dirs"]) == ["Horizon - Steam"]


def test_cancel_install_from_the_download_prompt_stops_the_install(qapp, tmp_path, monkeypatch):
    """'Cancel install' on a Download needed prompt stops the whole install
    instead of making the user Skip every remaining file."""
    from Utils.exe_launch import game_helpers
    from Utils.wabbajack import wabbajack_install
    from Utils.wabbajack.downloaders import loverslab_auth
    from Utils.wine_proton import portal_filechooser
    from gui_qt.wabbajack import wabbajack_controller as wc

    wj, _modlist, src = _build(tmp_path)
    staging = tmp_path / "staging" / "mods"
    profile_dir = tmp_path / "staging" / "profiles" / "Test_List"

    def create_profile(game_name, name, profile_specific_mods=False):
        profile_dir.mkdir(parents=True)
        return str(profile_dir)

    monkeypatch.setattr(game_helpers, "_create_profile", create_profile)
    monkeypatch.setattr(game_helpers, "_profiles_for_game", lambda name: [])
    monkeypatch.setattr("Utils.config_paths.get_download_cache_dir_for_game",
                        lambda name: tmp_path / "downloads")
    monkeypatch.setattr("Utils.ui_config.load_nexus_last_premium", lambda: False)
    monkeypatch.setattr(loverslab_auth, "load_session", lambda: {})
    monkeypatch.setattr(wabbajack_install, "_rebuild_index", lambda *a: None)
    monkeypatch.setattr(wabbajack_install, "resolve_downloader", lambda state: (
        lambda st, dest, **kw: WabbajackDownloadResult(success=False, error="manual")))
    monkeypatch.setattr(portal_filechooser, "pick_file", lambda title, cb, filters=None: cb(src))

    win = FakeWindow(FakeGame(staging))
    win.show()
    try:
        controller = wc.WabbajackController(win)
        controller._picked.emit(wj)
        _wait_until(qapp, lambda: "wabbajack_import" in win._tabs.opened)
        view, _ = win._tabs.opened["wabbajack_import"]
        win.setCentralWidget(view)
        qapp.processEvents()
        QTest.mouseClick(_button(view, "Install as new profile"), Qt.LeftButton)
        _wait_until(qapp, lambda: any(b.text() == "Cancel install" and b.isVisible()
                                      for b in win.findChildren(QPushButton)))
        QTest.mouseClick(_button(win, "Cancel install"), Qt.LeftButton)
        _wait_until(qapp, lambda: not controller._running)
        assert controller._control.cancel.is_set()
        assert controller._overlay._summary.text().startswith("Install cancelled.")
        assert not (staging / "ModA").exists()
    finally:
        import shiboken6
        win.close()
        qapp.processEvents()
        if shiboken6.isValid(win):
            shiboken6.delete(win)
        qapp.processEvents()


def test_manual_archive_bytes_reach_the_progress_total(qapp):
    """An archive with no automatic downloader must still count its bytes once
    the find-in-downloads or manual stage resolves it.

    Regression, real case: installing "Fashionista - Steam" with all 17
    profiles sat at "275 of 275 archives (54.6 GB of 57.2 GB)" for the whole
    build. ``_download_all`` reports every source without an automatic
    downloader as finished-unsuccessfully during the automatic pass, so the
    archive tally completed early while the 71 ModDB archives' 2.53 GiB never
    landed -- the shortfall was exactly their combined size.
    """
    from gui_qt.wabbajack.wabbajack_install_overlay import WabbajackInstallOverlay

    host = QMainWindow()
    host.resize(900, 600)
    overlay = WabbajackInstallOverlay.show_over(
        host, "Installing", total_archives=2, total_bytes=300, on_cancel=lambda: None)
    qapp.processEvents()

    # One ordinary archive downloaded automatically.
    overlay.dl_start("auto", "auto.7z", 100)
    overlay.dl_progress("auto", 100, 100)
    overlay.dl_finish("auto", True)

    # One manual archive: the automatic pass gives up on it...
    overlay.dl_start("manual", "manual.7z", 200)
    overlay.dl_finish("manual", False)
    assert overlay._done_bytes == 100
    assert len(overlay._settled) == 2          # both archives already tallied

    # ...then it's found in the user's downloads and re-reported.
    overlay.dl_start("manual", "manual.7z", 200)
    overlay.dl_finish("manual", True)

    assert overlay._done_bytes == 300, "manual archive's bytes must reach the total"
    assert len(overlay._settled) == 2, "re-reporting must not inflate the archive count"

    # A third success for the same hash must not double-add.
    overlay.dl_start("manual", "manual.7z", 200)
    overlay.dl_finish("manual", True)
    assert overlay._done_bytes == 300
    host.close()


def test_update_is_offered_for_profiles_of_an_older_version(qapp, tmp_path, monkeypatch):
    """Profiles installed from an older version of the same list are the
    update's targets; the newest of the older versions is the one offered."""
    from Utils.exe_launch import game_helpers
    from Utils.profile.profile_state import write_wabbajack_modlist_info
    from Utils.wabbajack.wabbajack_manifest import parse_modlist
    from gui_qt.wabbajack import wabbajack_controller as wc

    installed = {"Old": ("Fashionista - Steam", "2.4.0", "Fashionista"),
                 "Fashionista": ("Fashionista - Steam", "2.5.0", "Fashionista"),
                 "LA by Night": ("Fashionista - Steam", "2.5.0", "LA by Night"),
                 "Current": ("Fashionista - Steam", "2.6.0", "Fashionista"),
                 "Other": ("Something Else", "1.0", "")}
    for name, (lst, version, mo2) in installed.items():
        d = tmp_path / "profiles" / name
        d.mkdir(parents=True)
        write_wabbajack_modlist_info(d, {"name": lst, "version": version, "mo2_profile": mo2})
    monkeypatch.setattr(game_helpers, "_profiles_for_game", lambda name: list(installed))
    game = FakeGame(tmp_path / "mods")
    game.get_profile_root = lambda: tmp_path
    controller = wc.WabbajackController(FakeWindow(game))
    controller._modlist = parse_modlist({"Name": "Fashionista - Steam", "Version": "2.6.0"})
    assert controller._update_targets() == (
        {"Fashionista": "Fashionista", "LA by Night": "LA by Night"}, "2.5.0")

    controller._modlist = parse_modlist({"Name": "Fashionista - Steam", "Version": "2.5.0"})
    assert controller._update_targets() == ({"Fashionista": "Old"}, "2.4.0")


def test_import_view_offers_the_update_first(qapp):
    from gui_qt.wabbajack.wabbajack_import_view import WabbajackImportView
    from Utils.wabbajack.wabbajack_manifest import parse_modlist
    clicked = []
    view = WabbajackImportView(parse_modlist({"Name": "Fashionista - Steam"}), [],
                               update_profiles=["Fashionista"], update_from="2.5.0",
                               on_update=lambda: clicked.append(1),
                               on_install=lambda *_: None, on_login=lambda: None)
    view.show()
    qapp.processEvents()
    update = _button(view, "Update 'Fashionista' from 2.5.0")
    assert update.objectName() == "PrimaryButton"
    assert not view._install_btn.isVisible()
    view._target.setCurrentIndex(1)
    assert _button(view, "Install as new profile").objectName() == "FormButton"
    view._target.setCurrentIndex(0)
    QTest.mouseClick(update, Qt.LeftButton)
    assert clicked == [1]


@pytest.mark.parametrize("installed_version", ["2.5.0", "3.0.1"])
def test_existing_profile_preflight_counts_only_archives_still_needed(
        qapp, tmp_path, monkeypatch, installed_version):
    import threading

    from Games.base_game import BaseGame
    from gui_qt.wabbajack.wabbajack_controller import WabbajackController
    from Utils.exe_launch import game_helpers
    from Utils.profile.profile_state import (
        link_shared_mods,
        write_profile_settings,
        write_wabbajack_modlist_info,
    )
    from Utils.wabbajack import wabbajack_file, wabbajack_install
    from Utils.wabbajack.wabbajack_manifest import parse_modlist

    class Game(FakeGame):
        get_mod_staging_path_for_profile = BaseGame.get_mod_staging_path_for_profile

        def get_mod_staging_path(self):
            return self.staging

        def get_profile_root(self):
            return tmp_path

    # Two profiles share staging, while a third has its own files. The archive
    # missing in either staging directory belongs in the union.
    shared = tmp_path / "shared_mods" / "Fashionista"
    names = ("First", "Second", "Third")
    for name in names:
        profile = tmp_path / "profiles" / name
        profile.mkdir(parents=True)
        write_profile_settings(profile, {"profile_specific_mods": True})
        write_wabbajack_modlist_info(profile, {"name": "Fashionista",
                                               "version": installed_version,
                                               "mo2_profile": name})
        if name != "Third":
            link_shared_mods(profile, shared, "Fashionista")
    separate = tmp_path / "profiles" / "Third" / "mods"
    for staging, files in ((shared, ("built", "shared-only")),
                           (separate, ("built", "separate-only"))):
        (staging / "M").mkdir(parents=True)
        for name in files:
            (staging / "M" / name).write_bytes(b"file")
    hashes = ("built", "shared-only", "separate-only")
    modlist = parse_modlist({
        "Name": "Fashionista", "Version": "3.0.1", "GameType": "SkyrimSpecialEdition",
        "Archives": [{"Hash": h, "Name": f"{h}.zip", "Size": 10,
                      "State": {"$type": "ManualDownloader, Wabbajack.Lib"}}
                     for h in hashes],
        "Directives": [
            *({"$type": "FromArchive, Wabbajack.Lib", "To": f"mods/M/{h}",
               "Size": 4, "ArchiveHashPath": [h]} for h in hashes),
            *({"$type": "InlineFile, Wabbajack.Lib", "To": f"profiles/{name}/plugins.txt"}
              for name in names),
        ],
    })
    monkeypatch.setattr(game_helpers, "_profiles_for_game", lambda name: names)
    monkeypatch.setattr(wabbajack_file, "read_modlist", lambda path: modlist)
    monkeypatch.setattr("Utils.config_paths.get_download_cache_dir_for_game",
                        lambda name: tmp_path / "downloads")
    monkeypatch.setattr("Utils.wabbajack.manual_downloads.download_folders", lambda: [])
    staging_checks = []
    drop = wabbajack_install.drop_built_directives

    def record_drop(plan, staging):
        staging_checks.append((staging, threading.current_thread().name))
        return drop(plan, staging)

    monkeypatch.setattr(wabbajack_install, "drop_built_directives", record_drop)
    win = FakeWindow(Game(tmp_path / "mods"))
    controller = WabbajackController(win)
    controller.open_file(tmp_path / "list.wabbajack")
    _wait_until(qapp, lambda: "wabbajack_import" in win._tabs.opened)
    view, _ = win._tabs.opened["wabbajack_import"]
    win.setCentralWidget(view)
    win.show()
    qapp.processEvents()
    assert staging_checks == [(shared, "wabbajack-parse"), (separate, "wabbajack-parse")]
    updating = installed_version != "3.0.1"
    action = view._update_btn if updating else view._repair_btn
    assert (view._update_note is not None) == updating
    assert view._sizes.text().startswith("2 archives · 2 to download")
    assert [a.hash for a in view._manual_pane.pending()] == list(hashes[1:])
    assert not action.isEnabled()

    view._target.setCurrentIndex(1)
    assert view._sizes.text().startswith("3 archives · 3 to download")
    assert [a.hash for a in view._manual_pane.pending()] == list(hashes)
    assert not view._install_btn.isEnabled()
    view._manual_pane._resolve("built", tmp_path / "built.zip")

    view._target.setCurrentIndex(0)
    assert not action.isEnabled()
    for h in hashes[1:]:
        view._manual_pane._resolve(h, tmp_path / f"{h}.zip")
    assert action.isEnabled()

    view._target.setCurrentIndex(1)
    assert view._manual_pane.pending() == []
    assert view._install_btn.isEnabled()
    view.stop_manual_queue()
    win.close()


def test_update_backs_up_prepares_and_keeps_own_mods(qapp, tmp_path, monkeypatch):
    from Utils.exe_launch import game_helpers
    from Utils.profile import profile_backup
    from Utils.profile.profile_state import write_wabbajack_modlist_info
    from Utils.wabbajack import wabbajack_install, wabbajack_update
    from Utils.wabbajack.wabbajack_manifest import parse_modlist
    from gui_qt.wabbajack import wabbajack_controller as wc
    from gui_qt.wabbajack.wabbajack_install_overlay import WabbajackInstallOverlay

    profile = tmp_path / "profiles" / "Fashionista"
    profile.mkdir(parents=True)
    write_wabbajack_modlist_info(profile, {"name": "Fashionista - Steam", "version": "2.5.0",
                                           "mo2_profile": "Fashionista"})
    monkeypatch.setattr(game_helpers, "_profiles_for_game", lambda name: ["Fashionista"])
    monkeypatch.setattr("Utils.config_paths.get_download_cache_dir_for_game",
                        lambda name: tmp_path / "downloads")
    labels = []
    monkeypatch.setattr(profile_backup, "create_backup",
                        lambda d, manual=False: tmp_path / f"backup-{len(labels)}")
    monkeypatch.setattr(profile_backup, "set_backup_kept", lambda b, k: None)
    monkeypatch.setattr(profile_backup, "set_backup_label", lambda b, label: labels.append(label))
    kept = {profile: [("MyMod-entry", "ModB")]}
    monkeypatch.setattr(wabbajack_update, "prepare_update",
                        lambda *a, **kw: wabbajack_update.UpdatePrep(replaced=2, kept=kept,
                                                                     backup=tmp_path / "bk"))
    seen = {}

    def fake_install(**kw):
        seen.update(kw)
        return wabbajack_install.WabbajackInstallReport(installed_mods=["A"])

    monkeypatch.setattr(wabbajack_install, "run_wabbajack_install", fake_install)
    finished = []
    monkeypatch.setattr(WabbajackInstallOverlay, "finish",
                        lambda self, text, ok: finished.append(text))
    game = FakeGame(tmp_path / "mods")
    game.get_profile_root = lambda: tmp_path
    win = FakeWindow(game)
    win.show()
    controller = wc.WabbajackController(win)
    controller._path = tmp_path / "Fashionista.wabbajack"
    controller._modlist = parse_modlist({"Name": "Fashionista - Steam", "Version": "2.6.0"})
    controller._start_update()
    _wait_until(qapp, lambda: finished)
    assert labels[0] == "Before update to Fashionista - Steam 2.6.0"
    assert seen["resume"] is True and seen["kept_entries"] == kept
    assert seen["reuse_sources"] == [tmp_path / "bk"]
    assert dict(seen["profile_dirs"]) == {"Fashionista": profile}
    assert finished[0].startswith("Updated from 2.5.0 to 2.6.0.")
    assert controller._update is None


@pytest.mark.parametrize(("old_mod", "contents"), [
    ("ModA", b"OLD BYTES"), ("Old ModA", b"OLD BYTES"), ("Old ModA", b"ESP BYTES"),
])
def test_update_verifies_local_reuse_before_requesting_manual_archive(
        qapp, tmp_path, monkeypatch, old_mod, contents):
    from Games.base_game import BaseGame
    from gui_qt.wabbajack.wabbajack_controller import WabbajackController
    from Utils.exe_launch import game_helpers
    from Utils.profile.profile_state import write_wabbajack_modlist_info
    from Utils.wabbajack import wabbajack_hash, wabbajack_install
    from Utils.wabbajack.wabbajack_update import backup_dir_for
    from Utils.wine_proton import portal_filechooser

    class Game(FakeGame):
        get_mod_staging_path_for_profile = BaseGame.get_mod_staging_path_for_profile

        def get_mod_staging_path(self):
            return self.staging

        def get_profile_root(self):
            return tmp_path

    wj, _, source = _build(tmp_path, archive_state="ManualDownloader")
    profile = tmp_path / "profiles" / "Installed"
    profile.mkdir(parents=True)
    write_wabbajack_modlist_info(profile, {"name": "Test List", "version": "1.1",
                                           "mo2_profile": "Main"})
    staging = tmp_path / "mods"
    (staging / "ModA" / "textures").mkdir(parents=True)
    old = staging / old_mod
    old.mkdir(exist_ok=True)
    (old / "ModA.esp").write_bytes(contents)
    (old / "meta.ini").write_text("[Wabbajack]\nmodlist = Test List\n")
    (staging / "ModA" / "textures" / "a.dds").write_bytes(b"DDS BYTES")
    monkeypatch.setattr(game_helpers, "_profiles_for_game", lambda name: ["Installed"])
    monkeypatch.setattr("Utils.config_paths.get_download_cache_dir_for_game",
                        lambda name: tmp_path / "downloads")
    monkeypatch.setattr("Utils.wabbajack.manual_downloads.download_folders", lambda: [])
    monkeypatch.setattr(wabbajack_install, "_rebuild_index", lambda *a: None)
    monkeypatch.setattr(portal_filechooser, "pick_file",
                        lambda title, cb, filters=None: cb(source))
    hashed = []
    real_hash = wabbajack_hash.hash_file

    def record_hash(path):
        if Path(path).name == "ModA.esp":
            hashed.append(Path(path))
        return real_hash(path)

    monkeypatch.setattr(wabbajack_hash, "hash_file", record_hash)

    win = FakeWindow(Game(staging))
    controller = WabbajackController(win)
    controller.open_file(wj)
    _wait_until(qapp, lambda: "wabbajack_import" in win._tabs.opened)
    view, _ = win._tabs.opened["wabbajack_import"]
    win.setCentralWidget(view)
    win.show()
    qapp.processEvents()
    assert view._sizes.text().startswith("0 archives · nothing to download")
    assert view._manual_pane is None and view._update_btn.isEnabled()

    QTest.mouseClick(view._update_btn, Qt.LeftButton)
    if contents == b"OLD BYTES":
        _wait_until(qapp, lambda: any(b.text() == "Choose file…" and b.isVisible()
                                      for b in win.findChildren(QPushButton)))
        QTest.mouseClick(_button(win, "Choose file…"), Qt.LeftButton)
    _wait_until(qapp, lambda: win.selected == ["Installed"])
    assert (staging / "ModA" / "ModA.esp").read_bytes() == b"ESP BYTES"
    backup = backup_dir_for(staging, "Test List", "1.1")
    saved = backup / old_mod / "ModA.esp"
    assert saved.read_bytes() == contents
    assert hashed == [(old / "ModA.esp").resolve() if old_mod == "ModA" else saved.resolve()]
    assert controller._overlay._summary.text().startswith("Updated from 1.1 to 1.2.")
    win.close()
