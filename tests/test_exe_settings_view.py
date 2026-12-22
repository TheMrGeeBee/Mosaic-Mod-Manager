"""The settings tab of an exe (the gear next to Play) has to open.

Real case (2026-12-22, in 1.17.1): filling the Proton list reused the name of
the tab's layout, so building the tab failed for every exe of every game and
clicking Settings did nothing."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QPushButton  # noqa: E402

from gui_qt.views.exe_settings_view import ExeSettingsView  # noqa: E402
from Utils.exe_launch import exe_launch  # noqa: E402
from Utils.wine_proton import steam_finder  # noqa: E402


@pytest.fixture
def view(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(steam_finder, "list_installed_proton",
                        lambda *a, **k: [tmp_path / "Proton 10.0" / "proton"])
    monkeypatch.setattr(exe_launch, "load_exe_args", lambda *a, **k: "-saved")
    monkeypatch.setattr(exe_launch, "load_launch_options", lambda *a, **k: "")
    monkeypatch.setattr(exe_launch, "load_proton_override", lambda *a, **k: "Proton 10")
    monkeypatch.setattr(exe_launch, "load_deploy_on_run", lambda *a, **k: False)
    game = SimpleNamespace(name="Starfield", exe_name="Starfield.exe",
                           get_game_path=lambda: tmp_path)
    made = []

    def make(name, **kind):
        (tmp_path / name).write_bytes(b"MZ")
        made.append(ExeSettingsView(game, tmp_path / name, on_close=None, **kind))
        return made[-1]

    yield make
    for v in made:
        v.deleteLater()
    app.processEvents()


@pytest.mark.parametrize("name, kind, remove", [
    ("sfse_loader.exe", {"is_auto": True}, "Hide from dropdown"),
    ("xEdit.exe", {}, "Remove EXE"),
    ("tool.exe", {"is_shared": True}, "Remove shared tool"),
    ("tool.jar", {}, "Remove EXE"),
])
def test_the_tab_opens_with_its_buttons_and_saved_settings(view, name, kind, remove):
    tab = view(name, **kind)
    buttons = {b.text() for b in tab.findChildren(QPushButton)}
    assert {remove, "Cancel", "Save"} <= buttons
    assert tab.layout().count() == 3                    # title bar, settings, buttons
    combo = tab._proton_combo
    assert [combo.itemData(i) for i in range(combo.count())] == ["Game default", "Proton 10.0"]
    assert combo.currentData() == "Proton 10.0"
    assert tab._args_box.toPlainText() == "-saved"
