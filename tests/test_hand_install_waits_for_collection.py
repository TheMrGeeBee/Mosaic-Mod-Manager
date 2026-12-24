"""A mod installed by hand while a collection installs waits until that is over.

The run decides at its start which mods the user has their own version of, so one
updated later was replaced again. It also points the shared game object at its own
profile, which an install started meanwhile would point elsewhere."""
from __future__ import annotations

import os
import re
import threading
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QMainWindow  # noqa: E402

from gui_qt.app import MainWindow  # noqa: E402
from gui_qt.app_parts import app_collections  # noqa: E402
from Modhold.modhold_download import ModholdDownloader  # noqa: E402
from Nexus import manual_download_watch as watch  # noqa: E402
from Nexus.nexus_download import (  # noqa: E402
    NexusDownloader,
    _write_sidecar_file_id,
    delete_archive_and_sidecar,
)
from test_collection_update_keeps_old_mods import World  # noqa: E402
from Utils.collections import collection_install as ci  # noqa: E402
from Utils.downloads import archive_claims  # noqa: E402

CONTROL = ci.CollectionInstallControl
SRC = Path(app_collections.__file__).parents[1]


class Window(QMainWindow):
    def __init__(self):
        super().__init__()
        self._install_running = self._deploy_running = self._staged_finish_running = False
        self._col_install_running = True
        self._col_install_control = self._col_install_overlay = None
        self._staged_finish_queue, self._pending_install_batches = [], []
        self._pending_after_staged = []
        self.installed, self.notes, self.logs = [], [], []
        self._gs = SimpleNamespace(
            game=SimpleNamespace(name="VTMB", is_configured=lambda: True), profile="Mine",
            reassert_active_profile=lambda: None, profiles=lambda: ["Mine"],
            # Reached only by an install that really starts:
            profile_dir=lambda: self.installed.append(self._gs.profile))

    def _notify(self, text, state="info", sticky=False):
        self.notes.append((text, state))

    def _append_log(self, text):
        self.logs.append(text)

    def _select_installed_collection_profile(self, name, rescan_index=False):
        self._gs.profile = name

    _on_profile_changed = _select_installed_collection_profile

    def _refresh_open_collection_buttons(self):
        pass

    def _show_failed_mods_report(self, then=None):
        pass

    def _show_offsite_reminder(self):
        pass


for _name in ("_install_paths", "_install_target", "_report_other_profile", "_drain_pending_installs", "_drain_pending_after_staged",
              "_run_staged_finish", "_end_col_install", "_release_after_col_install",
              "_on_col_finished", "_finish_import_bundle", "_on_import_bundle_done",
              "_install_collection", "_start_modhold_loadout"):
    setattr(Window, _name, getattr(MainWindow, _name))


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def win(app):
    return Window()


def _settle(app):
    for _ in range(5):
        app.processEvents()


@pytest.mark.parametrize("kind, payload", [
    ("done", (1, 0, 1, "Mine")), ("paused", (1, "Mine")),
    ("failed", {"profile_dir": "", "error": "x"})])
def test_it_is_queued_and_starts_when_the_run_is_over(app, win, kind, payload):
    win._install_paths(["/dl/CainePad-1.9.zip"])
    win._drain_pending_installs()                       # e.g. a restore finished
    _settle(app)
    assert win.installed == [] and len(win._pending_install_batches) == 1
    assert "current install finishes" in win.notes[-1][0]

    win._on_col_finished(kind, payload)
    assert win.installed == []                          # after the profile switch
    _settle(app)
    assert win.installed == ["Mine"] and win._pending_install_batches == []


def test_a_collection_that_never_starts_releases_it_too(app, win):
    win._install_paths(["/dl/a.zip"])
    win._end_col_install()
    _settle(app)
    assert win.installed == ["Mine"]


def test_every_way_out_of_a_collection_install_releases_the_queue():
    found = [(p.name, line.strip()) for p in SRC.rglob("*.py")
             for line in p.read_text(encoding="utf-8").splitlines()
             if re.search(r"_col_install_running\s*=\s*False", line)]
    assert sorted(n for n, _ in found) == ["app.py", "app_collections.py"]    # init, _end_...


def test_it_never_goes_into_another_profile(app, win):
    """A new collection opens its own profile when it is done."""
    ended, deployed = [], []
    win._install_paths(["/dl/a.zip"], on_all_done=lambda *a: ended.append(a))
    win._gs.profile = "New"
    win._install_paths(["/dl/b.zip"])
    win._pending_after_staged.append(lambda: deployed.append(1))
    win._on_col_finished("done", (1, 0, 1, "New"))
    _settle(app)
    assert ended == [(0, 1, [])]                        # Quick Update isn't left waiting
    note, = [t for t, state in win.notes if "a.zip" in t and state == "warning"]
    assert "'Mine'" in note
    assert any("a.zip" in line for line in win.logs)
    assert win.installed == ["New"]                     # only b.zip


def test_a_deploy_behind_a_dropped_install_still_runs(app, win):
    deployed = []
    win._install_paths(["/dl/a.zip"])
    win._pending_after_staged.append(lambda: deployed.append(1))
    win._on_col_finished("done", (1, 0, 1, "New"))
    _settle(app)
    assert win.installed == [] and deployed == [1]


def test_a_cancel_holds_it_until_the_clean_up_is_done(app, win, monkeypatch):
    monkeypatch.setattr(app_collections.threading, "Thread",
                        lambda **k: SimpleNamespace(start=lambda: None))
    win._install_paths(["/dl/a.zip"])
    win._on_col_finished("cancelled", {"profile_dir": "/p/Mine"})
    _settle(app)
    assert win._col_install_running and win.installed == []
    win._on_col_finished("_cancel_cleaned", {"deleted": False, "profile": "Mine"})
    _settle(app)
    assert not win._col_install_running and win.installed == ["Mine"]


def test_a_cancel_removes_only_what_the_run_downloaded(app, win, tmp_path, monkeypatch):
    """With "clear archives after install" on. It used to empty the game's cache,
    with the archives of mods the user was installing or still downloading."""
    from Modhold.modhold_download import sidecar_path
    cache, downloads = tmp_path / "cache", tmp_path / "Downloads"
    cache.mkdir()
    downloads.mkdir()
    own = [cache / "own.zip", cache / "queued.zip", cache / "gone.zip", downloads / "mine.zip"]
    for path in (own[0], own[1], own[3], cache / "own.zip.fileid", sidecar_path(own[0]),
                 cache / "queued.zip.fileid", cache / "quick-update.zip", cache / "old.zip"):
        path.write_text("x")
    monkeypatch.setattr(ci, "get_download_cache_dir_for_game", lambda _n: cache)
    monkeypatch.setattr("Utils.ui_config.load_clear_archive_after_install", lambda: True)
    events = []
    win._op_log = SimpleNamespace(emit=lambda _m: None)
    win._col_finished = SimpleNamespace(emit=lambda *a: events.append(a))
    win._col_install_control = CONTROL(own_archives={str(p) for p in own})
    monkeypatch.setattr(app_collections.threading, "Thread",
                        lambda target, **_k: SimpleNamespace(start=target))
    win._install_paths([str(cache / "queued.zip")])
    win._on_col_finished("cancelled", {"profile_dir": None})
    assert events[0][0] == "_cancel_cleaned"
    assert sorted(p.name for p in cache.iterdir()) == [
        "old.zip", "queued.zip", "queued.zip.fileid", "quick-update.zip"]
    assert own[3].exists()


def _nexus(cache, claim=True):
    return NexusDownloader(SimpleNamespace(get_download_links=lambda **_k: []), cache,
                           claim=claim)


def _fetch(cache, claim=True):
    return _nexus(cache, claim).download_file(
        "vtmb", 5, 9, known_file_name="Mod-5-1-0.zip", expected_size_bytes=100)


@pytest.mark.parametrize("by_hand", [True, False])
def test_a_cancel_keeps_an_archive_a_quick_update_reuses(tmp_path, monkeypatch, by_hand):
    """A Quick Update fetches all its files before it queues the first one."""
    archive = tmp_path / "Mod-5-1-0.zip"
    archive.write_bytes(b"x" * 100)
    _write_sidecar_file_id(archive, 9)
    monkeypatch.setattr("Nexus.nexus_download._zip_is_intact", lambda _p: True)
    monkeypatch.setattr(ci, "get_download_cache_dir_for_game", lambda _n: tmp_path)
    assert _fetch(tmp_path, claim=by_hand).from_cache
    ci.cleanup_cancelled_install(SimpleNamespace(name="VTMB"), None, archives=[str(archive)])
    assert archive.exists() is by_hand


def test_an_archive_deleted_just_before_it_is_reused_is_fetched_again(tmp_path, monkeypatch):
    gone = tmp_path / "Mod-5-1-0.zip"
    monkeypatch.setattr("Nexus.nexus_download._find_cached_archive", lambda *_a: (gone, True))
    result = _fetch(tmp_path)
    assert not result.success and result.error == "API returned no download links"


def _browser(cache, files, found, opened, **kw):
    return watch.start_manual_install(
        api=None, game_domain="vtmb", mod_id=5, files=files, open_url_fn=opened.append,
        on_archive=lambda p, _m, _f: found.append(p), **kw)


@pytest.mark.parametrize("by_hand", [True, False])
def test_a_browser_download_is_kept_from_the_moment_it_is_found(tmp_path, monkeypatch, by_hand):
    """Its mod info is looked up online before the archive is handed on."""
    archive = tmp_path / "Mod-5-1-0.zip"
    archive.write_bytes(b"x" * 100)
    file = SimpleNamespace(file_id=9, file_name=archive.name, size_in_bytes=100)
    monkeypatch.setattr(watch, "scan_download_dirs", lambda: [] if by_hand else [tmp_path])
    monkeypatch.setattr(watch, "_find_cached_archive", lambda *_a: (archive, True))
    monkeypatch.setattr(ci, "get_download_cache_dir_for_game", lambda _n: tmp_path)
    kept = []

    def slow_info(**_k):
        ci.cleanup_cancelled_install(SimpleNamespace(name="VTMB"), None, archives=[str(archive)])
        kept.append(archive.exists())
        return None
    monkeypatch.setattr("Nexus.nexus_meta.build_meta_from_download", slow_info)
    found, opened = [], []
    watcher, already = _browser(tmp_path, [file], found, opened,
                                cache_dir=tmp_path if by_hand else None)
    watcher._thread.join(5)
    assert already and not opened and found == [archive]
    assert kept == [by_hand]


def test_the_browser_opens_when_the_cached_archive_was_just_deleted(tmp_path, monkeypatch):
    gone = tmp_path / "Mod-5-1-0.zip"
    file = SimpleNamespace(file_id=9, file_name=gone.name, size_in_bytes=100)
    monkeypatch.setattr(watch, "scan_download_dirs", lambda: [tmp_path])
    monkeypatch.setattr(watch, "_find_cached_archive", lambda *_a: (gone, True))
    found, opened = [], []
    watcher, already = _browser(tmp_path, [file], found, opened, cache_dir=tmp_path)
    watcher._thread.join(0.3)
    waiting = watcher._thread.is_alive()
    watcher.stop()
    watcher._thread.join(10)
    assert not already and len(opened) == 1 and found == [] and waiting


def test_an_archive_moved_into_the_cache_is_kept(tmp_path):
    downloads, cache = tmp_path / "Downloads", tmp_path / "cache"
    downloads.mkdir()
    cache.mkdir()
    for name, cached in (("new.zip", False), ("same.zip", True)):
        (downloads / name).write_text("x")
        if cached:
            (cache / name).write_text("x")
        assert watch.move_into_cache(downloads / name, cache) == cache / name
        assert not (downloads / name).exists()
        assert archive_claims.remove_unclaimed(cache / name, lambda: None) is False


def test_a_folder_with_the_archives_name_in_the_cache_is_left_alone(tmp_path):
    archive, cache = tmp_path / "Mod.zip", tmp_path / "cache"
    (cache / "Mod.zip").mkdir(parents=True)
    # (The same size as the folder: size alone must not make it "already cached".)
    archive.write_bytes(b"x" * (cache / "Mod.zip").stat().st_size)
    assert watch.move_into_cache(archive, cache) == archive
    assert archive.is_file() and list((cache / "Mod.zip").iterdir()) == []


def test_a_modhold_download_is_kept_too(tmp_path):
    for claim in (True, False):
        archive = tmp_path / f"{claim}.zip"
        archive.write_text("x")
        assert ModholdDownloader(None, tmp_path, claim=claim)._keep(archive)
        assert archive_claims.remove_unclaimed(archive, lambda: None) is not claim


def test_an_archive_cannot_be_claimed_while_it_is_being_deleted(tmp_path):
    archive, order = tmp_path / "a.zip", []
    archive.write_text("x")
    other = threading.Thread(target=lambda: order.append(archive_claims.claim(archive)))

    def remove():
        other.start()
        other.join(0.2)
        order.append("deleted")
        delete_archive_and_sidecar(archive)
    assert archive_claims.remove_unclaimed(archive, remove) is True
    other.join(5)
    assert order == ["deleted", False]          # the claim learns that it is gone


def test_deleting_an_archive_ends_its_claim(tmp_path):
    archive = tmp_path / "a.zip"
    archive.write_text("x")
    archive_claims.claim(archive)
    delete_archive_and_sidecar(archive)
    assert archive_claims.remove_unclaimed(archive, lambda: None) is True


def test_only_the_downloaders_of_a_collection_install_do_not_claim():
    src = "".join((SRC / "app_parts" / f"{n}.py").read_text(encoding="utf-8")
                  for n in ("app_collections", "app_modhold"))
    assert len(re.findall(r"claim=False", src)) == 4


@pytest.mark.parametrize("queued", [True, False])
def test_the_run_keeps_an_archive_a_queued_install_needs(win, tmp_path, monkeypatch, queued):
    world = World(tmp_path, monkeypatch)
    monkeypatch.setattr(ci, "load_clear_archive_after_install", lambda: True)
    archive = world.cache / "file-11.zip"
    if queued:
        win._install_paths([str(archive)])
    control = CONTROL()
    monkeypatch.setattr(ci, "CollectionInstallControl", lambda: control)
    world.update()
    assert world.ended == ["done"], world.logs
    assert archive.exists() is queued
    assert not (world.cache / "file-21.zip").exists()
    assert control.own_archives == {
        str(world.cache / f"file-{n}.zip") for n in (11, 21, 41)}


def test_an_import_holds_it_until_its_own_mods_are_in(app, win, tmp_path):
    bundle = tmp_path / "x.mosaic"
    bundle.write_bytes(b"")
    win._col_bundle_zip = str(bundle)
    win._finish_import_bundle = lambda *a: None         # still extracting
    win._install_paths(["/dl/a.zip"])
    win._on_col_finished("done", (1, 0, 1, "Mine"))
    _settle(app)
    assert win._col_install_running and win.installed == []
    win._on_import_bundle_done(("Mine", 1, 1, 0))
    _settle(app)
    assert not win._col_install_running and win.installed == ["Mine"]


@pytest.mark.parametrize("busy", ["_install_running", "_pending_install_batches"])
def test_a_collection_does_not_start_during_an_install(win, busy):
    win._col_install_running = False
    setattr(win, busy, [{}] if busy.startswith("_pending") else True)
    win._install_collection(SimpleNamespace(), SimpleNamespace(), [], set())
    win._start_modhold_loadout(None, None, "P", True)
    assert [s for _t, s in win.notes] == ["warning", "warning"]
    assert win._col_install_running is False
