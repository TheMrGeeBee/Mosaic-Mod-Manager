"""Downloads started in the Nexus tab finish and install after it is closed.

They reported to the tab itself, so closing it dropped the install: 42 files of
one mod arrived in the cache and nothing happened. (2026-12-24)"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QCoreApplication, QEvent, QObject  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from gui_qt.nexus.nexus_browser_view import NexusBrowserView  # noqa: E402
from gui_qt.nexus.nexus_downloads import NexusDownloads  # noqa: E402
from Nexus import nexus_download  # noqa: E402
from Nexus.nexus_download import DownloadResult  # noqa: E402
from test_hand_install_waits_for_collection import Window  # noqa: E402
from test_nexus_batch_download import FakeApi, entry, f  # noqa: E402

GAME = SimpleNamespace(name="Skyrim Special Edition")


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def release(monkeypatch, tmp_path):
    """Downloads wait for this event halfway, then finish."""
    event = threading.Event()

    class FakeDownloader:
        def __init__(self, api, download_dir=None):
            pass

        def download_file(self, *, file_id, known_file_name, progress_cb, **_kw):
            progress_cb(1, 2)
            assert event.wait(20)
            progress_cb(2, 2)
            if file_id == 404:
                return DownloadResult(success=False, error="gone")
            return DownloadResult(success=True, file_path=Path("/dl") / known_file_name,
                                  file_name=known_file_name)
    monkeypatch.setattr(nexus_download, "NexusDownloader", FakeDownloader)
    monkeypatch.setattr("Utils.config_paths.get_download_cache_dir_for_game",
                        lambda _name: tmp_path)
    yield event
    event.set()


class Host(QObject):
    """The main window's side of the tab."""

    def __init__(self):
        super().__init__()
        self.target = ("Skyrim Special Edition", "Mine")
        self.installs, self.logs, self.cards = [], [], {}
        self.downloads = NexusDownloads(
            install_fn=lambda paths, metas=None, **kw: self.installs.append((paths, kw)),
            log_fn=self.logs.append, progress_fn=self._card,
            target_fn=lambda: self.target, parent=self)

    def _card(self, key, _name, done, total):
        if total < 0:
            self.cards.pop(key, None)
        else:
            self.cards[key] = (done, total)

    def open_tab(self):
        return NexusBrowserView(FakeApi(), "skyrimspecialedition", GAME,
                                progress_fn=self._card, downloads=self.downloads)


def _close(view):
    view.deleteLater()
    QCoreApplication.sendPostedEvents(view, QEvent.Type.DeferredDelete)


def _until(app, check):
    end = time.monotonic() + 20
    while not check():
        assert time.monotonic() < end, "timed out"
        app.processEvents()
        time.sleep(0.002)


def test_a_batch_installs_after_the_tab_is_closed(app, release):
    host = Host()
    view = host.open_tab()
    files = [f(n, "MAIN", name=f"Voice {n}") for n in range(12)]
    view._start_batch_downloads([(entry(469), files), (entry(7), [f(70, "MAIN")])])
    _until(app, lambda: (1, 2) in host.cards.values())      # some are under way

    _close(view)
    release.set()
    _until(app, lambda: len(host.installs) == 2)

    by_size = sorted(host.installs, key=lambda i: len(i[0]))
    assert by_size[0][0] == ["/dl/file70.7z"]
    paths, kw = by_size[1]
    assert paths == [f"/dl/file{n}.7z" for n in range(12)]  # chooser order
    assert kw["preferred_names"]["/dl/file3.7z"] == "Voice 3"
    assert kw["target"] == ("Skyrim Special Edition", "Mine")
    assert host.cards == {}                                 # no card left behind
    assert not host.downloads._groups and not host.downloads._targets \
        and not host.downloads._names


def test_a_second_tab_does_not_mix_with_the_first(app, release):
    host = Host()
    first = host.open_tab()
    first._begin_single_download(entry(1), f(1, "MAIN"))
    _close(first)
    second = host.open_tab()
    second._begin_single_download(entry(2), f(2, "MAIN"))
    assert len(host.cards) == 2

    release.set()
    _until(app, lambda: len(host.installs) == 2)
    assert sorted(i[0] for i in host.installs) == [["/dl/file1.7z"], ["/dl/file2.7z"]]
    _close(second)


def test_the_profile_is_the_one_open_at_the_start(app, release):
    host = Host()
    view = host.open_tab()
    view._begin_single_download(entry(1), f(1, "MAIN"))
    host.target = ("Fallout 4", "Default")
    release.set()
    _until(app, lambda: host.installs)
    assert host.installs[0][1]["target"] == ("Skyrim Special Edition", "Mine")
    _close(view)


def test_a_failed_download_installs_nothing(app, release):
    host = Host()
    view = host.open_tab()
    view._begin_single_download(entry(1), f(404, "MAIN"))
    _close(view)
    release.set()
    _until(app, lambda: host.cards == {})
    assert host.installs == [] and any("gone" in line for line in host.logs)
    assert not host.downloads._targets


def test_a_browser_download_ends_with_the_tab(app, monkeypatch):
    """Without Premium the tab watches the Downloads folder; that watch stops
    with it, and leaves nothing behind."""
    host = Host()
    view = host.open_tab()
    stopped = []
    monkeypatch.setattr("Nexus.manual_download_watch.start_manual_install",
                        lambda **_kw: (SimpleNamespace(stop=lambda: stopped.append(1)), False))
    view._open_manual_file(entry(1), f(1, "MAIN"))
    assert len(host.cards) == 1 and len(host.downloads._targets) == 1
    _close(view)
    app.processEvents()
    assert stopped and host.cards == {} and host.downloads._targets == {}


@pytest.mark.parametrize("how", ["tab closed", "cancelled"])
def test_late_progress_does_not_bring_the_card_back(app, monkeypatch, how):
    """The watcher reports from its own thread, so an update can still be on
    its way when the watch is stopped."""
    host = Host()
    view = host.open_tab()
    calls = {}

    def start(**kw):
        calls.update(kw)
        return SimpleNamespace(stop=lambda: None), False
    monkeypatch.setattr("Nexus.manual_download_watch.start_manual_install", start)

    def report(done):
        t = threading.Thread(target=lambda: calls["on_progress"](done, 100))
        t.start()
        t.join()

    view._open_manual_file(entry(1), f(1, "MAIN"))
    report(10)
    app.processEvents()
    assert list(host.cards.values()) == [(10, 100)]

    report(20)                  # queued, not delivered yet
    if how == "tab closed":
        _close(view)
    else:
        view.cancel_manual_watch(1)
    report(30)                  # the watcher's last round
    app.processEvents()
    assert host.cards == {}


# -- the app's side -----------------------------------------------------------

@pytest.fixture
def win(app):
    w = Window()
    w._col_install_running = False
    return w


def test_not_installed_into_another_profile(win):
    ended = []
    paths = [f"/dl/voice{n}.zip" for n in range(42)]
    win._install_paths(paths, target=("VTMB", "Other"), on_all_done=lambda *a: ended.append(a))

    assert win.installed == [] and win._pending_install_batches == []
    text, state = win.notes[-1]
    assert "Other" in text and "voice2.zip" in text and "voice3.zip" not in text
    assert "39 more" in text and state == "warning"
    assert "voice41.zip" in win.logs[-1]                # the log names them all
    assert ended == [(0, 42, [])]


def test_another_game_with_the_same_profile_name(win):
    win._install_paths(["/dl/a.zip"], target=("Skyrim", "Mine"))
    assert win.installed == [] and "Not installed" in win.notes[-1][0]


def test_installed_when_its_profile_is_open(win):
    win._install_paths(["/dl/a.zip"], target=("VTMB", "Mine"))
    assert win.installed == ["Mine"]
