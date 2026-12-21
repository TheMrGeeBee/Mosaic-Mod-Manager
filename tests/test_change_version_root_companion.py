"""A mod in two folders, "<mod>" and "<mod> - Root" (its files for the game folder),
is replaced and renamed as one.

Change Version from CaineLight 2.9.3 to 2.6.3 gave the mod a new folder name; removing
the previous version left the old "- Root" folder enabled, so two versions of the
plugin were deployed, and the new one sat at the top of the mod list."""
from __future__ import annotations

import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")

from gui_qt.app import MainWindow  # noqa: E402
from Utils.mods.modlist import read_modlist, replace_mod_entries  # noqa: E402

OLD, NEW = "CaineLight - Modern graphics", "CaineLight"


class Window:
    tr = staticmethod(lambda text: text)
    _resolve_staging_dir_name = staticmethod(MainWindow._resolve_staging_dir_name)
    _with_root_name = staticmethod(MainWindow._with_root_name)

    def __init__(self, tmp_path):
        self.staging, self.logs, self.notes = tmp_path / "mods", [], []
        self.staging.mkdir()
        self.modlist = tmp_path / "modlist.txt"
        game = SimpleNamespace(get_effective_mod_staging_path=lambda: self.staging)
        self._gs = SimpleNamespace(
            game=game, staging_dir=lambda: self.staging, profile_dir=lambda: tmp_path,
            modlist_path=lambda: self.modlist)

    def mod(self, name, root=False):
        folder = self.staging / name
        folder.mkdir()
        (folder / "meta.ini").write_text(
            "[General]\nrootFolder=true\n" if root else "[General]\nversion=1\n")
        (folder / "file.txt").write_text(name)

    def rows(self):
        return self.modlist.read_text().split("\n")[:-1]

    def folders(self):
        return sorted(p.name for p in self.staging.iterdir())

    def _append_log(self, text):
        self.logs.append(text)

    def _notify(self, text, *_a, **_k):
        self.notes.append(text)

    def _reload_modlist(self):
        pass

    _rebuild_conflicts_async = _reload_modlist


for _name in ("_maybe_prompt_remove_previous", "_remove_previous_version",
              "_root_companion_name", "_rename_mod_on_disk", "_replace_then_rename",
              "_do_rename_mod_on_disk"):
    setattr(Window, _name, getattr(MainWindow, _name))


@pytest.fixture
def win(tmp_path, monkeypatch):
    # Undeploying needs a real game; what is deleted from the mods folder doesn't.
    monkeypatch.setattr("Utils.mods.mod_remove.undeploy_mods", lambda *_a, **_k: None)
    return Window(tmp_path)


@pytest.fixture
def asked(monkeypatch):
    """Answers "Remove" and records how the previous version was named."""
    shown = []

    def show_over(_host, old, _new, on_done):
        shown.append(old)
        on_done("remove")
    monkeypatch.setattr(
        "gui_qt.overlays.remove_previous_overlay.RemovePreviousOverlay.show_over", show_over)
    return shown


def _replace_dialog(monkeypatch, answer="replace"):
    shown = []

    def show_over(_host, _name, _conflict, on_done, shown_name=None, **_k):
        shown.append(shown_name)
        on_done(answer)
    monkeypatch.setattr("gui_qt.overlays.mod_exists_overlay.ModExistsOverlay.show_over",
                        show_over)
    return shown


def test_the_previous_versions_root_folder_goes_too(win, asked):
    for name in (OLD, NEW, "Other"):
        win.mod(name)
    for name in (OLD + " - Root", NEW + " - Root", "Other - Root"):
        win.mod(name, root=True)
    # As the install leaves it: the new mod on top.
    win.modlist.write_text(f"+{NEW}\n+{NEW} - Root\n+Other\n+Other - Root\n"
                           f"-{OLD}\n+Between\n+{OLD} - Root\n+Last\n")
    win._maybe_prompt_remove_previous(OLD, NEW)
    assert asked == [f"{OLD} (+ {OLD} - Root)"]
    assert win.folders() == [NEW, NEW + " - Root", "Other", "Other - Root"]
    # Each in the place, and as enabled, as the one it replaces.
    assert win.rows() == ["+Other", "+Other - Root", f"-{NEW}", "+Between",
                          f"+{NEW} - Root", "+Last"]


def test_a_previous_version_without_a_root_folder(win, asked):
    win.mod(OLD)
    win.mod(NEW)
    win.mod(NEW + " - Root", root=True)
    win.modlist.write_text(f"+{NEW}\n+{NEW} - Root\n+Other\n-{OLD}\n+Last\n")
    win._maybe_prompt_remove_previous(OLD, NEW)
    assert asked == [OLD]
    assert win.rows() == ["+Other", f"-{NEW}", f"-{NEW} - Root", "+Last"]


def test_a_new_version_without_a_root_folder(win, asked):
    win.mod(OLD)
    win.mod(OLD + " - Root", root=True)
    win.mod(NEW)
    win.modlist.write_text(f"+{NEW}\n+Other\n+{OLD}\n+{OLD} - Root\n")
    win._maybe_prompt_remove_previous(OLD, NEW)
    assert win.folders() == [NEW] and win.rows() == ["+Other", f"+{NEW}"]


def test_a_same_named_folder_that_is_not_its_root_folder_stays(win, asked):
    for name in (OLD, OLD + " - Root", NEW):
        win.mod(name)
    win.modlist.write_text(f"+{NEW}\n+{OLD}\n+{OLD} - Root\n")
    win._maybe_prompt_remove_previous(OLD, NEW)
    assert asked == [OLD] and win.folders() == [NEW, OLD + " - Root"]
    assert win.rows() == [f"+{NEW}", f"+{OLD} - Root"]


def test_the_folder_just_installed_is_not_a_previous_version(win, asked):
    """Change Version on the "- Root" row itself: the install replaces that folder."""
    win.mod(NEW)
    win.mod(NEW + " - Root", root=True)
    win.modlist.write_text(f"+{NEW}\n+{NEW} - Root\n")
    win._maybe_prompt_remove_previous(NEW + " - Root", NEW)
    assert asked == [] and win.folders() == [NEW, NEW + " - Root"]


@pytest.mark.parametrize("gone", [NEW, NEW + " - Root"])
def test_the_previous_version_stays_when_the_new_one_is_gone(win, monkeypatch, tmp_path, gone):
    def show_over(_host, _old, _new, on_done):
        (win.staging / gone).rename(tmp_path / "elsewhere")
        on_done("remove")
    monkeypatch.setattr(
        "gui_qt.overlays.remove_previous_overlay.RemovePreviousOverlay.show_over", show_over)
    win.mod(OLD)
    win.mod(OLD + " - Root", root=True)
    win.mod(NEW)
    win.mod(NEW + " - Root", root=True)
    win.modlist.write_text(f"+{NEW}\n+{NEW} - Root\n+{OLD}\n+{OLD} - Root\n")
    rows = win.rows()
    win._maybe_prompt_remove_previous(OLD, NEW)
    assert {OLD, OLD + " - Root"} < set(win.folders()) and win.rows() == rows


def test_keep_changes_nothing(win, monkeypatch):
    monkeypatch.setattr(
        "gui_qt.overlays.remove_previous_overlay.RemovePreviousOverlay.show_over",
        lambda _h, _o, _n, on_done: on_done("keep"))
    for name in (OLD, NEW):
        win.mod(name)
        win.mod(name + " - Root", root=True)
    win.modlist.write_text(f"+{NEW}\n+{OLD}\n")
    win._maybe_prompt_remove_previous(OLD, NEW)
    assert len(win.folders()) == 4 and win.rows() == [f"+{NEW}", f"+{OLD}"]


def test_a_rename_takes_the_root_folder_along(win):
    win.mod(NEW)
    win.mod(NEW + " - Root", root=True)
    win.modlist.write_text(f"+{NEW}\n-{NEW} - Root\n+Other\n")
    assert win._rename_mod_on_disk(NEW, "Light") == "Light"
    assert win.folders() == ["Light", "Light - Root"]
    assert win.rows() == ["+Light", "-Light - Root", "+Other"]


def _rename_fails(monkeypatch, *failing):
    """The *failing* (from, to) names can't be renamed."""
    rename = os.rename

    def fails(src, dst):
        if (os.path.basename(src), os.path.basename(dst)) in failing:
            raise OSError("no")
        return rename(src, dst)
    monkeypatch.setattr(os, "rename", fails)


def _contents(win):
    return {p: p.read_text() for p in win.staging.rglob("*") if p.is_file()}


@pytest.mark.parametrize("replace", [True, False])
def test_a_rename_that_fails_half_way_changes_nothing(win, monkeypatch, replace):
    """Also not the mod it would have replaced."""
    _replace_dialog(monkeypatch)
    rows = [f"+{NEW}", f"+{NEW} - Root"]
    win.mod(NEW)
    win.mod(NEW + " - Root", root=True)
    if replace:
        win.mod(OLD)
        win.mod(OLD + " - Root", root=True)
        rows += [f"+{OLD}", f"-{OLD} - Root"]
    win.modlist.write_text("\n".join(rows) + "\n")
    before = _contents(win)
    _rename_fails(monkeypatch, (NEW + " - Root", OLD + " - Root"))
    assert win._rename_mod_on_disk(NEW, OLD) is None
    assert _contents(win) == before
    assert win.rows() == rows and win.notes == ["Rename failed: no"]
    assert not list(win.staging.parent.glob(".mosaic-replace-*"))


@pytest.mark.parametrize("root_left", [True, False])
@pytest.mark.parametrize("when", ["before the answer", "just before the move"])
def test_a_mod_is_not_replaced_by_one_that_is_gone(win, monkeypatch, tmp_path, root_left, when):
    win.mod(OLD)
    win.mod(OLD + " - Root", root=True)
    win.mod(NEW)
    if root_left:
        win.mod(NEW + " - Root", root=True)
    win.modlist.write_text(f"+{NEW}\n+{OLD}\n+{OLD} - Root\n")
    rows = win.rows()

    def vanish(*_a, **_k):
        (win.staging / NEW).rename(tmp_path / "elsewhere")

    def show_over(_host, _name, _conflict, on_done, **_k):
        if when == "before the answer":
            vanish()
        on_done("replace")
    monkeypatch.setattr("gui_qt.overlays.mod_exists_overlay.ModExistsOverlay.show_over",
                        show_over)
    if when == "just before the move":
        monkeypatch.setattr("Utils.mods.mod_remove.undeploy_mods", vanish)
    win._rename_mod_on_disk(NEW, OLD)
    left = [OLD, OLD + " - Root"] + ([NEW + " - Root"] if root_left else [])
    assert win.folders() == sorted(left) and win.rows() == rows
    assert (win.staging / (OLD + " - Root") / "file.txt").read_text() == OLD + " - Root"
    assert len(win.notes) == 1 and win.notes[0].startswith("Rename failed")


def test_a_folder_that_cannot_be_put_back_is_named(win, monkeypatch):
    win.mod(NEW)
    win.mod(NEW + " - Root", root=True)
    win.modlist.write_text(f"+{NEW}\n+{NEW} - Root\n")
    _rename_fails(monkeypatch, (NEW + " - Root", "Light - Root"), ("Light", NEW))
    assert win._rename_mod_on_disk(NEW, "Light") is None
    assert win.notes == [f"Rename failed: no; '{NEW}' is now at {win.staging / 'Light'}"]


@pytest.mark.parametrize("replace", [True, False])
def test_another_mods_folder_in_the_way_of_the_root_folder(win, monkeypatch, replace):
    """"Light - Root" isn't a Root Folder mod: not part of "Light", nor replaced."""
    _replace_dialog(monkeypatch)
    win.mod(NEW)
    win.mod(NEW + " - Root", root=True)
    win.mod("Light - Root")
    if replace:
        win.mod("Light")
    win.modlist.write_text(f"+{NEW}\n+{NEW} - Root\n+Light - Root\n")
    before = _contents(win)
    assert win._rename_mod_on_disk(NEW, "Light") is None
    assert _contents(win) == before and win.rows()[0] == f"+{NEW}"
    assert "Light - Root" in win.notes[0]


def test_a_plugin_both_mods_have_stays_in_the_load_order(win, monkeypatch):
    _replace_dialog(monkeypatch)
    win._gs.game.plugin_extensions = [".esp"]
    for name in (OLD, NEW):
        win.mod(name)
        (win.staging / name / "Shared.esp").write_text(name)
    (win.staging / OLD / "Gone.esp").write_text("x")
    win.modlist.write_text(f"+{NEW}\n+{OLD}\n")
    plugins = win.modlist.with_name("plugins.txt")
    plugins.write_text("*Shared.esp\n*Gone.esp\n")
    win._rename_mod_on_disk(NEW, OLD)
    assert win.folders() == [OLD] and plugins.read_text().split() == ["*Shared.esp"]


@pytest.mark.parametrize("main_left", [True, False])
def test_renaming_onto_an_existing_mod_replaces_both_its_folders(win, monkeypatch, main_left):
    """Also when only a "- Root" folder is left there from an earlier version."""
    shown = _replace_dialog(monkeypatch)
    if main_left:
        win.mod(OLD)
    win.mod(OLD + " - Root", root=True)
    win.mod(NEW)
    win.mod(NEW + " - Root", root=True)
    win.modlist.write_text(f"+{NEW}\n+{NEW} - Root\n+{OLD}\n+{OLD} - Root\n")
    win._rename_mod_on_disk(NEW, OLD)
    assert shown == [f"{OLD} (+ {OLD} - Root)"]
    assert win.folders() == [OLD, OLD + " - Root"]
    assert (win.staging / (OLD + " - Root") / "file.txt").read_text() == NEW + " - Root"
    assert win.rows() == [f"+{OLD}", f"+{OLD} - Root"]
    assert not list(win.staging.parent.glob(".mosaic-replace-*"))


def test_the_entries_of_other_mods_and_separators_stay(tmp_path):
    path = tmp_path / "modlist.txt"
    path.write_text("+new\n-A_separator\n+old\n+Old - ROOT\n*Locked\n")
    replace_mod_entries(path, "OLD", "New", "old - root", None)
    assert [e.name for e in read_modlist(path)] == ["A_separator", "new", "Locked"]
    assert path.read_text() == "-A_separator\n+new\n*Locked\n"
