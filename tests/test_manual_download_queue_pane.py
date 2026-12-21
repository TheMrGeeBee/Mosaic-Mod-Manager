"""The manual-download queue pane, driven through a real Qt event loop.

``test_manual_download_queue.py`` covers ``pages_to_open`` on its own; this
file covers the parts that only exist once the widget is real: the pane
mounted inside the preflight view, its folder watch running on worker threads,
and the auto-open tab budget.

Three behaviours here are regressions that unit tests cannot see:

* **out-of-order pickup** -- the 40th of 40 archives landing first is picked up
  immediately. This is the whole reason ``MultiDownloadFinder`` exists, and it
  is invisible on the old one-at-a-time install path.
* **the pane surviving ``set_checks()``** -- it is mounted inside a check row,
  and the view's rebuild detaches and ``deleteLater``s every row. Without
  lifting the pane clear first, its live folder watch dies on every re-check.
* **no tabs on first paint** -- a remembered "open automatically" must not
  throw browser tabs at the user the moment the preflight screen appears.
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import time
from pathlib import Path
from threading import Event, current_thread, enumerate as live_threads

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from Utils.wabbajack.wabbajack_hash import hash_file  # noqa: E402
from Utils.wabbajack.wabbajack_manifest import ManualState, parse_modlist  # noqa: E402
from Utils.wabbajack.wabbajack_preflight import (  # noqa: E402
    FIX_MANUAL_DOWNLOADS,
    run_preflight,
)
from gui_qt.wabbajack.manual_download_queue import ManualDownloadQueue  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


# The pane hashes files on background threads that hold its signals, and it
# owns a running QTimer. A pane a test leaves behind is collected by Python
# whenever the collector next runs -- often inside a later test's event pump,
# while Qt is delivering to it, which is PySide's segfault on a collected
# QObject (conftest.py now collects between tests only, but a pane must not
# outlive its test either way).
# So every pane is torn down at the end of its own test: wait for its
# threads, stop it, and delete it while nothing is being delivered.
_QUEUE_THREADS = ("wabbajack-watch-downloads", "wabbajack-verify-manual")
# Panes whose worker outlived the teardown wait: kept alive for the rest of
# the session rather than deleted under a running thread.
_KEPT_ALIVE: list = []


@pytest.fixture(autouse=True)
def _tear_down_queue_panes(monkeypatch):
    from PySide6.QtCore import QEvent

    created: list[ManualDownloadQueue] = []
    real_init = ManualDownloadQueue.__init__

    def tracking_init(self, *args, **kwargs):
        real_init(self, *args, **kwargs)
        created.append(self)

    monkeypatch.setattr(ManualDownloadQueue, "__init__", tracking_init)
    # Only this test's workers count: one left behind by an earlier test
    # (already reported there) must not fail or slow down every later test.
    before = set(live_threads())
    yield
    if not created:
        return
    mine = [t for t in live_threads() if t.name in _QUEUE_THREADS and t not in before]
    deadline = time.time() + 30
    for thread in mine:
        thread.join(timeout=max(0.0, deadline - time.time()))
    running = [t.name for t in mine if t.is_alive()]
    if running:
        # Never delete a pane a worker can still deliver to: keep them all.
        for pane in created:
            try:
                pane.stop()
            except RuntimeError:
                pass
        _KEPT_ALIVE.extend(created)
        created.clear()
        pytest.fail(f"queue worker threads still running after the test: {running}")
    for pane in created:
        try:
            pane.stop()
            pane.deleteLater()
            # Scoped to this pane: a global flush would destroy widgets other
            # Qt tests still hold (see the note in the project's test notes).
            QApplication.sendPostedEvents(pane, QEvent.DeferredDelete)
        except RuntimeError:
            pass  # the test already deleted it
    created.clear()
    QApplication.processEvents()


@pytest.fixture
def isolated_settings(tmp_path, monkeypatch):
    """Keep the auto-open settings out of the user's real mosaic.ini."""
    from Utils import ui_config
    ini = tmp_path / "mosaic.ini"
    monkeypatch.setattr(ui_config, "get_ui_config_path", lambda: ini)
    return ini


@pytest.fixture
def opened(monkeypatch):
    """Collect the URLs the pane would have opened in a browser."""
    import Utils.xdg
    urls: list[str] = []
    monkeypatch.setattr(Utils.xdg, "open_url", urls.append)
    return urls


def _watch(monkeypatch, *folders: Path):
    """Point the pane's folder watch at *folders* instead of ~/Downloads.

    The pane imports ``download_folders`` inside ``__init__``, so patching the
    module attribute is enough; the autouse conftest fixture has already
    pointed it at nothing.
    """
    from Utils.wabbajack import manual_downloads
    monkeypatch.setattr(manual_downloads, "download_folders",
                        lambda: [Path(f) for f in folders])


def _manual(*specs):
    """A parsed modlist's ``ManualState`` archives from ``(hash, name, size)``."""
    archives = [{"Hash": h, "Name": n, "Size": s,
                 "State": {"$type": "ManualDownloader, Wabbajack.Lib",
                           "Url": f"https://example.invalid/{n}",
                           "Prompt": "Grab it from the page"}}
                for h, n, s in specs]
    modlist = parse_modlist({"GameType": "SkyrimSpecialEdition",
                             "Directives": [], "Archives": archives})
    return modlist, [a for a in modlist.archives if type(a.state) is ManualState]


def _wait(cond, timeout: float = 15.0) -> bool:
    """Spin the event loop until *cond* holds -- the scan runs on a thread."""
    end = time.time() + timeout
    while time.time() < end:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    QApplication.processEvents()
    return bool(cond())


# ---------------------------------------------------------------------------
# mounted in the preflight view
# ---------------------------------------------------------------------------

def test_the_manual_check_offers_the_queue(tmp_path):
    """The check is what mounts the pane, so it has to carry the fix id."""
    modlist, manual = _manual(("aaa", "One.7z", 100), ("bbb", "Two.7z", 200))
    assert len(manual) == 2
    checks = run_preflight(modlist, active_game_name="Skyrim Special Edition",
                           staging_root=None, cache_dir=None, nexus_premium=True,
                           loverslab_logged_in=True, manual_resolved=0)
    manual_check = [c for c in checks if c.key == "manual"][0]
    assert manual_check.fix == FIX_MANUAL_DOWNLOADS
    assert not manual_check.ok
    # Blocks while outstanding, so the queue is finished here rather than
    # through the mid-install one-at-a-time prompt.
    assert manual_check.blocking


def test_the_pane_survives_a_set_checks_rebuild(app, isolated_settings,
                                                tmp_path, monkeypatch):
    """The controller re-runs ``set_checks()`` on *every* resolution, and that
    detaches and ``deleteLater``s each check row. The pane lives inside one, so
    its live folder watch has to come through the rebuild intact.

    Asserted through behaviour, not object identity: a destroyed C++ widget can
    still be the same Python object, and a surviving-but-stopped pane would
    satisfy an identity check while picking nothing up.
    """
    import shiboken6
    from gui_qt.wabbajack.wabbajack_import_view import WabbajackImportView

    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    _watch(monkeypatch, downloads)

    # Staged outside the watched folder so the pane's first scan finds nothing;
    # it is moved in only after the rebuild.
    staged = tmp_path / "One.7z"
    staged.write_bytes(b"n" * 100)
    real_hash = hash_file(staged)

    modlist, _archives = _manual((real_hash, "One.7z", 100), ("bbb", "Two.7z", 200))
    checks = run_preflight(modlist, active_game_name="Skyrim Special Edition",
                           staging_root=None, cache_dir=None, nexus_premium=True,
                           loverslab_logged_in=True, manual_resolved=0)
    resolved: dict[str, Path] = {}
    view = WabbajackImportView(modlist, checks, on_install=lambda *_: None,
                               on_login=lambda *_: None,
                               on_manual=lambda h, p: resolved.update({h: p}))
    try:
        pane = view._manual_pane
        assert isinstance(pane, ManualDownloadQueue)

        view.set_checks(checks)
        QApplication.processEvents()

        assert view._manual_pane is pane, "the pane was rebuilt instead of reused"
        assert shiboken6.isValid(pane), "set_checks() destroyed the pane"

        # The watch still works: a file arriving after the rebuild is reported.
        assert resolved == {}
        staged.rename(downloads / "One.7z")
        assert _wait(lambda: real_hash in resolved), \
            f"the folder watch did not survive the set_checks() rebuild: {resolved}"
    finally:
        view.stop_manual_queue()
        view.deleteLater()
        QApplication.processEvents()


def test_the_pane_survives_a_rebuild_that_drops_the_manual_row(
        app, isolated_settings, tmp_path, monkeypatch):
    """An ordinary re-check happens to save the pane by re-adopting it into the
    new manual row before the deferred delete runs. A rebuild whose checks have
    no manual row does not, and the pane would go down with the old row --
    which is what lifting it clear in ``set_checks()`` is actually for.
    """
    import shiboken6
    from PySide6.QtCore import QEvent
    from gui_qt.wabbajack.wabbajack_import_view import WabbajackImportView

    def row_holding(view, widget):
        box = view._checks_box
        for i in range(box.count()):
            row = box.itemAt(i).widget()
            if row is not None and row.isAncestorOf(widget):
                return row
        return None

    _watch(monkeypatch, tmp_path)
    modlist, _archives = _manual(("aaa", "One.7z", 100), ("bbb", "Two.7z", 200))
    checks = run_preflight(modlist, active_game_name="Skyrim Special Edition",
                           staging_root=None, cache_dir=None, nexus_premium=True,
                           loverslab_logged_in=True, manual_resolved=0)
    view = WabbajackImportView(modlist, checks, on_install=lambda *_: None,
                               on_login=lambda *_: None, on_manual=lambda *_: None)
    try:
        pane = view._manual_pane
        assert isinstance(pane, ManualDownloadQueue)
        old_row = row_holding(view, pane)
        assert old_row is not None, "the pane is not mounted inside a check row"

        view.set_checks([c for c in checks if c.key != "manual"])
        # Run the row's own deferred delete, and only that one: flushing every
        # pending DeferredDelete would reach widgets other Qt tests still hold
        # in this shared QApplication, and abort the interpreter.
        QApplication.sendPostedEvents(old_row, QEvent.DeferredDelete)

        assert shiboken6.isValid(pane), \
            "the pane was destroyed with the check row that held it"
    finally:
        view.stop_manual_queue()
        view.deleteLater()
        QApplication.processEvents()


# ---------------------------------------------------------------------------
# the folder watch
# ---------------------------------------------------------------------------

def test_a_file_in_a_watched_folder_is_picked_up(app, isolated_settings,
                                                 tmp_path, monkeypatch):
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    payload = downloads / "BLOODLINES_EXTREME_2.1.8.zip"
    payload.write_bytes(b"x" * 4096)
    real_hash = hash_file(payload)

    _watch(monkeypatch, downloads)
    _modlist, manual = _manual((real_hash, payload.name, payload.stat().st_size),
                               ("zzz", "Other.7z", 999),
                               ("yyy", "Third.7z", 1234))

    resolved: dict[str, Path] = {}
    pane = ManualDownloadQueue(manual, on_resolved=lambda h, p: resolved.update({h: p}))
    try:
        # The pane kicks off a scan immediately, so a file downloaded before
        # the screen opened is not held up for a whole interval.
        assert _wait(lambda: real_hash in resolved), f"never found the file: {resolved}"
        assert resolved[real_hash] == payload
        assert len(pane.pending()) == 2
        assert pane.resolved() == {real_hash: payload}
    finally:
        pane.stop()


def test_resume_finds_an_archive_the_install_moved_into_the_cache(
        app, isolated_settings, tmp_path, monkeypatch):
    """While the queue is stopped, the install moves the manual archives it
    finds into the download cache. After a cancelled or failed install the
    resumed pane must look there, or that archive would stay pending."""
    from Utils.wabbajack.wabbajack_install import _download_name

    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    cache = tmp_path / "cache"
    cache.mkdir()
    payload = tmp_path / "Moved.zip"
    payload.write_bytes(b"z" * 4096)
    real_hash = hash_file(payload)

    _watch(monkeypatch, downloads)
    _modlist, manual = _manual((real_hash, payload.name, payload.stat().st_size),
                               ("zzz", "Other.7z", 999))
    resolved: dict[str, Path] = {}
    pane = ManualDownloadQueue(manual, on_resolved=lambda h, p: resolved.update({h: p}),
                               cache_dir=cache)
    try:
        # Let the first scan read the (still empty) cache, then stop the queue.
        assert _wait(lambda: not pane._scanning and pane._finder._cache_dir is None)
        pane.stop()
        target = cache / _download_name(manual[0])
        payload.rename(target)

        pane.resume()
        assert _wait(lambda: real_hash in resolved), f"never found the file: {resolved}"
        assert resolved[real_hash] == target
    finally:
        pane.stop()


def test_a_stopped_pane_watches_again_after_resume(app, isolated_settings,
                                                  tmp_path, monkeypatch):
    """An install stops the queue; when it is cancelled or fails the preflight
    screen comes back with the same pane, which must work again."""
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    payload = tmp_path / "Later.zip"
    payload.write_bytes(b"y" * 4096)
    real_hash = hash_file(payload)

    _watch(monkeypatch, downloads)
    _modlist, manual = _manual((real_hash, payload.name, payload.stat().st_size),
                               ("zzz", "Other.7z", 999))
    resolved: dict[str, Path] = {}
    pane = ManualDownloadQueue(manual, on_resolved=lambda h, p: resolved.update({h: p}))
    try:
        pane.stop()
        # The file arrives while the queue is stopped: nothing picks it up.
        arrived = downloads / payload.name
        payload.rename(arrived)
        assert not _wait(lambda: real_hash in resolved, timeout=2.0)

        pane.resume()
        assert _wait(lambda: real_hash in resolved), f"never found the file: {resolved}"
        assert resolved[real_hash] == arrived
    finally:
        pane.stop()


@pytest.mark.parametrize("during_scan", ["keep", "stop", "delete"])
def test_scan_shows_the_file_being_checked(
        app, isolated_settings, tmp_path, monkeypatch, during_scan):
    from PySide6.QtCore import QEvent

    from Utils.wabbajack import manual_downloads

    candidate = tmp_path / "Candidate.7z"
    candidate.write_bytes(b"candidate")
    extra = tmp_path / "extra"
    extra.mkdir()
    (extra / "Second.7z").write_bytes(b"candidate")
    _watch(monkeypatch, tmp_path, extra)
    _modlist, manual = _manual(("wanted", "Wanted.7z", candidate.stat().st_size))
    release_hash = Event()
    workers = []

    def slow_hash(path):
        workers.append(current_thread())
        release_hash.wait(15)
        return hash_file(path)

    monkeypatch.setattr(manual_downloads, "hash_file", slow_hash)
    pane = ManualDownloadQueue(manual)
    watching = pane._watch.text()
    deleted = False
    try:
        assert _wait(lambda: workers and pane._watch.text() == "Checking Candidate.7z…")
        pane._toggle.click()
        assert pane._watch.text() == "Checking Candidate.7z…"
        assert pane._pick_btn.isEnabled()

        if during_scan == "stop":
            pane._resolve(manual[0].hash, candidate)
            pane.stop()
        elif during_scan == "delete":
            pane.close()
            pane.deleteLater()
            QApplication.sendPostedEvents(pane, QEvent.DeferredDelete)
            deleted = True
        release_hash.set()
        workers[0].join(15)
        assert not workers[0].is_alive()
        assert len(workers) == 2  # both paths were hashed, even after stop/delete
        QApplication.processEvents()

        if during_scan == "stop":
            assert pane._head.text() == "All 1 downloads are here"
            assert pane._watch.text() == ""
        elif during_scan == "keep":
            assert pane._watch.text() == watching
    finally:
        release_hash.set()
        if not deleted:
            pane.stop()


@pytest.mark.parametrize("matches", [False, True])
def test_picking_a_file_shows_it_being_checked(
        app, isolated_settings, tmp_path, monkeypatch, matches):
    from Utils.wabbajack import wabbajack_hash
    from Utils.wine_proton import portal_filechooser

    _watch(monkeypatch)
    candidate = tmp_path / "Picked.7z"
    candidate.write_bytes(b"candidate")
    expected_hash = hash_file(candidate) if matches else "wanted"
    _modlist, manual = _manual((expected_hash, "Wanted.7z", candidate.stat().st_size))
    release_hash = Event()

    def slow_hash(path):
        release_hash.wait(15)
        return hash_file(path)

    def pick_file(_title, callback, *, filters):
        callback(candidate)

    monkeypatch.setattr(wabbajack_hash, "hash_file", slow_hash)
    monkeypatch.setattr(portal_filechooser, "pick_file", pick_file)
    pane = ManualDownloadQueue(manual)
    watching = pane._watch.text()
    try:
        pane._pick_btn.click()
        assert _wait(lambda: pane._watch.text() == "Checking Picked.7z…")
        assert pane._pick_btn.isEnabled()

        release_hash.set()
        if matches:
            assert _wait(lambda: pane._head.text() == "All 1 downloads are here")
            assert pane._watch.text() == ""
        else:
            assert _wait(lambda: pane._watch.text() == watching)
            assert "contents don't match" in pane._note.text()
    finally:
        release_hash.set()
        pane.stop()


def test_the_fortieth_of_forty_is_picked_up_out_of_order(app, isolated_settings,
                                                         tmp_path, monkeypatch):
    """The regression this pane exists for: on the serial install path, a file
    at the back of the queue stays invisible until its turn comes round."""
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    late = downloads / "Fortieth.7z"
    late.write_bytes(b"q" * 8192)
    late_hash = hash_file(late)

    _watch(monkeypatch, downloads)
    specs = [(f"h{i}", f"Mod{i}.7z", 100 + i) for i in range(39)]
    specs.append((late_hash, late.name, late.stat().st_size))
    _modlist, manual = _manual(*specs)
    assert len(manual) == 40

    resolved: dict[str, Path] = {}
    pane = ManualDownloadQueue(manual, on_resolved=lambda h, p: resolved.update({h: p}))
    try:
        assert _wait(lambda: late_hash in resolved), \
            f"the 40th archive was not picked up out of order: {resolved}"
        assert len(pane.pending()) == 39
        # One of the forty is done, so the header counts the user forward even
        # though the file that arrived was the last in the list.
        assert pane._head.text() == "Manual download 2 of 40"
        assert pane.pending()[0].name == "Mod0.7z"   # still the next to fetch
    finally:
        pane.stop()


# ---------------------------------------------------------------------------
# the auto-open tab budget
# ---------------------------------------------------------------------------

def test_auto_open_holds_to_the_tab_budget(app, isolated_settings, opened,
                                           tmp_path, monkeypatch):
    _watch(monkeypatch)        # no folders: nothing resolves behind our back
    _modlist, manual = _manual(*[(f"h{i}", f"Mod{i}.7z", 100 + i) for i in range(10)])

    pane = ManualDownloadQueue(manual)
    try:
        pane._auto.setChecked(True)
        pane._tabs.setValue(3)
        assert len(opened) == 3, opened

        # Every slot is still held, so a second pass opens nothing more.
        pane._maybe_auto_open()
        assert len(opened) == 3, f"reopened pages that were already open: {opened}"

        # Skipping frees exactly one slot, so exactly one more page opens.
        pane._skip_current()
        assert len(opened) == 4, opened
        assert len(pane.pending()) == 9
    finally:
        pane.stop()


def test_no_tabs_open_on_first_paint(app, isolated_settings, opened,
                                     tmp_path, monkeypatch):
    """A remembered auto-open setting is restored, but must not act until the
    user does: four tabs appearing the instant a modlist loads is not a
    download queue, it is an ambush."""
    from Utils.ui_config import (load_wabbajack_manual_settings,
                                 save_wabbajack_manual_settings)
    save_wabbajack_manual_settings(True, 4)
    assert load_wabbajack_manual_settings() == {"auto_open": True, "tabs_at_once": 4}

    _watch(monkeypatch)
    _modlist, manual = _manual(*[(f"h{i}", f"M{i}.7z", 10 + i) for i in range(6)])

    pane = ManualDownloadQueue(manual)
    try:
        QApplication.processEvents()
        assert pane._auto.isChecked() and pane._tabs.value() == 4, \
            "the remembered settings were not restored"
        assert opened == [], f"tabs opened before the user asked for any: {opened}"

        pane._skip_current()                   # the first thing the user does
        assert len(opened) == 4, opened
    finally:
        pane.stop()


def test_manual_settings_default_to_the_old_behaviour(isolated_settings):
    """No stored settings means one page at a time and nothing opened for you
    -- identical to how the manual path behaved before the queue existed."""
    from Utils.ui_config import load_wabbajack_manual_settings
    assert not isolated_settings.exists()
    assert load_wabbajack_manual_settings() == {"auto_open": False, "tabs_at_once": 1}


def test_a_late_check_says_nothing_under_the_next_archive(
        app, isolated_settings, tmp_path, monkeypatch):
    """Hashing a picked file takes a while; if the user skips on meanwhile,
    the verdict on the old pick must not show under the new archive."""
    from Utils.wabbajack import wabbajack_hash
    from Utils.wine_proton import portal_filechooser

    _watch(monkeypatch)
    candidate = tmp_path / "Picked.7z"
    candidate.write_bytes(b"candidate")
    size = candidate.stat().st_size
    _modlist, manual = _manual(("wanted1", "One.7z", size), ("wanted2", "Two.7z", 999))
    release_hash = Event()

    def slow_hash(path):
        release_hash.wait(15)
        return hash_file(path)

    monkeypatch.setattr(wabbajack_hash, "hash_file", slow_hash)
    monkeypatch.setattr(portal_filechooser, "pick_file",
                        lambda _t, cb, *, filters: cb(candidate))
    pane = ManualDownloadQueue(manual)
    try:
        pane._pick_btn.click()
        assert _wait(lambda: pane._watch.text() == "Checking Picked.7z…")
        pane._skip_current()
        assert pane._current().name == "Two.7z"
        note = pane._note.text()
        release_hash.set()
        assert _wait(lambda: "Checking" not in pane._watch.text())
        app.processEvents()
        assert pane._note.text() == note
        assert "match" not in pane._note.text()
    finally:
        release_hash.set()
        pane.stop()


def test_a_wrong_pick_is_named_from_the_whole_modlist(app, isolated_settings,
                                                      tmp_path, monkeypatch):
    """The queue holds only the manual archives the chosen profiles use; a
    pick that is another archive of the list (here an automatic one) is
    still named."""
    from Utils.wine_proton import portal_filechooser

    _watch(monkeypatch)
    picked = tmp_path / "Repack.7z"
    picked.write_bytes(b"the CDN repack")
    modlist, manual = _manual(("wanted", "Wanted.zip", 99))
    other = modlist.archives[0].__class__(
        hash=hash_file(picked), name="BLOODLINES_EXTREME_2.2.1 - Repack.7z",
        size=picked.stat().st_size)
    monkeypatch.setattr(portal_filechooser, "pick_file",
                        lambda _t, cb, *, filters: cb(picked))
    pane = ManualDownloadQueue(manual, others=[*manual, other])
    try:
        pane._pick_btn.click()
        assert _wait(lambda: "That's BLOODLINES_EXTREME_2.2.1 - Repack.7z" in pane._note.text())
    finally:
        pane.stop()
