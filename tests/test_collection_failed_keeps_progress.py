"""An unexpected error in the collection install worker must NOT be treated as a
cancel. A cancel deletes a freshly created profile (and, with "clear archives
after install" on, the game's whole download cache) — right for a user who backed
out, catastrophic for an error at mod 1,800 of 2,100 that the user never asked
for. The "failed" terminal state keeps both, so Install -> Continue can resume.
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QMainWindow  # noqa: E402

from gui_qt.app import MainWindow  # noqa: E402


class Overlay:
    def __init__(self):
        self.finished = None
        self.dismissed = False

    def finish(self, text):
        self.finished = text

    def dismiss(self):
        self.dismissed = True


class Harness(QMainWindow):
    def __init__(self):
        super().__init__()
        self._col_install_running = True
        self._col_install_control = None
        self._staged_finish_queue = []
        self._col_install_overlay = Overlay()
        self.notes: list[tuple] = []
        self.selected: list[str] = []
        self.refreshed = 0
        self.spawned_cleanup = False

    def _drain_pending_after_staged(self):
        pass

    def _refresh_open_collection_buttons(self):
        self.refreshed += 1

    def _select_installed_collection_profile(self, name, rescan_index=False):
        self.selected.append(name)

    def _notify(self, text, state="info", sticky=False):
        self.notes.append((text, state, sticky))

    def _dismiss_col_overlay(self):
        pass


Harness._on_col_finished = MainWindow._on_col_finished
Harness._end_col_install = MainWindow._end_col_install
Harness._release_after_col_install = lambda self: None
Harness._resume_collection_install = MainWindow._resume_collection_install


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def test_failed_install_keeps_the_profile_and_says_how_to_resume(app, tmp_path, monkeypatch):
    import threading
    started = []
    real_thread = threading.Thread
    monkeypatch.setattr(threading, "Thread",
                        lambda *a, **k: started.append(k.get("name")) or real_thread(*a, **k))
    profile = tmp_path / "profiles" / "GTS"
    (profile / "mods" / "Some Mod").mkdir(parents=True)
    h = Harness()
    h._on_col_finished("failed", {"profile_dir": str(profile), "error": "disk on fire"})

    assert (profile / "mods" / "Some Mod").is_dir()             # nothing deleted
    assert started == []                                        # no cancel-cleanup worker was spawned
    assert h._col_install_running is False                      # the install lock is released
    assert h.selected == ["GTS"]                                # the kept profile is selected
    assert h.refreshed == 1
    (text, state, sticky), = h.notes
    assert "disk on fire" in text and "Nothing was deleted" in text and "Continue" in text
    assert state == "error" and sticky
    assert "progress was kept" in h._col_install_overlay.finished


def test_failed_install_tolerates_a_missing_profile_dir(app, tmp_path):
    h = Harness()
    h._on_col_finished("failed", {"profile_dir": str(tmp_path / "gone"), "error": ""})
    assert h.selected == [] and h._col_install_running is False
    assert "unexpected error" in h.notes[0][0]


class _Control:
    unresolved_offsite = None
    failed_mods: list = []
    audit_warnings: list = []

    def __init__(self, complete):
        self.update_complete = complete


@pytest.mark.parametrize("kind, complete, stamped", [
    ("done", True, True), ("done", False, False),
    ("paused", None, False), ("failed", None, False)])
def test_only_a_complete_update_claims_the_new_revision(app, tmp_path, kind, complete, stamped):
    h = Harness()
    calls = []
    h._stamp_collection_profile = lambda *a: calls.append(a)
    h._show_failed_mods_report = lambda then=None: None
    h._show_offsite_reminder = lambda: None
    h._col_install_control = _Control(complete)
    h._col_update_stamp = ("dir", "domain", "slug", 2, set())
    h._on_col_finished(kind, {"done": (1, 0, 1, "P"), "paused": (1, "P"),
                              "failed": {"profile_dir": "", "error": "x"}}[kind])
    assert calls == ([("dir", "domain", "slug", 2, set())] if stamped else [])
    assert h._col_update_stamp is None                  # never leaks into the next install
    assert len(h._col_warnings) == (complete is False)  # says that it isn't finished
    if kind == "failed":
        assert "keep their old version" in h.notes[0][0]


@pytest.mark.parametrize("complete, warns", [(False, True), (None, False)])
def test_an_update_names_missing_bundled_mods(app, complete, warns):
    h = Harness()
    h._show_failed_mods_report = lambda then=None: None
    h._show_offsite_reminder = lambda: None
    h._col_install_control = _Control(complete)         # None: not an update
    h._col_install_control.missing_bundled = ["Tweaks"]
    h._on_col_finished("done", (1, 0, 1, "P"))
    if not warns:
        assert h._col_warnings == []
        return
    (warning,) = h._col_warnings
    assert "Tweaks" in warning and "author" in warning


@pytest.mark.parametrize("have, updates", [(1, True), (2, False), (None, False)])
def test_resuming_a_paused_update_is_an_update(app, tmp_path, monkeypatch, have, updates):
    from Utils.exe_launch import game_helpers
    from Utils.profile.profile_state import write_collection_revision
    profile = tmp_path / "profiles" / "P"
    profile.mkdir(parents=True)
    if have is not None:
        write_collection_revision(profile, have)
    monkeypatch.setattr(game_helpers, "find_profile_with_collection_slug", lambda *_a: "P")

    class Game:
        name = "G"

        def get_profile_root(self):
            return tmp_path
    h = Harness()
    went = []
    h._run_collection_update = lambda info: went.append("update")
    h._start_collection_pipeline = lambda info: went.append("continue")
    h._clear_collection_paused = lambda *_a: None
    h._resume_collection_install({"game": Game(), "slug": "s", "revision": 2})
    assert went == ["update" if updates else "continue"]
