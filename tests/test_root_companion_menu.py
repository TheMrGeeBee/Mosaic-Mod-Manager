"""The right-click menu of a "<mod> - Root" row. One download makes both folders,
but only "<mod>" records its page: Change Version was missing on the "- Root" row."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QTableView  # noqa: E402

from gui_qt.modlist.modlist_menu import build_context_menu  # noqa: E402
from gui_qt.modlist.modlist_model import ModListModel  # noqa: E402
from Utils.mods.modlist import ModEntry  # noqa: E402

ROOT = "rootFolder = true\n"


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _nexus_items(tmp_path, row, metas):
    """{menu text: action} of the Nexus submenu of *row*, and the called names."""
    for name, text in metas.items():
        (tmp_path / name).mkdir()
        (tmp_path / name / "meta.ini").write_text("[General]\n" + text)
    model = ModListModel([ModEntry(n, True, False) for n in metas])
    view = QTableView()
    view.setModel(model)
    view.staging_dir = tmp_path
    called = []
    view.on_change_version = called.append
    index = model.index(list(metas).index(row), 0)
    view.selectRow(index.row())
    menu = build_context_menu(view, index)
    view.kept = menu
    items = {}
    for action in menu.actions():
        if action.text() == "Nexus Actions":
            items = {a.text(): a for a in action.menu().actions()}
    return view, items, called


@pytest.mark.parametrize("own", ["", "modid=0\n", "modid=-1\n",
                                 "modid=-1\ngameName=vampirebloodlines\n"])
def test_change_version_on_the_root_row_is_that_of_its_mod(tmp_path, qapp, own):
    _view, items, called = _nexus_items(
        tmp_path, "Light - Root", {"light": "modid=442\n", "Light - Root": own + ROOT})
    items["Change Version"].trigger()
    assert called == ["light"]


def test_a_root_row_with_its_own_page_keeps_it(tmp_path, qapp):
    _view, items, called = _nexus_items(
        tmp_path, "Light - Root",
        {"Light": "modid=442\n", "Light - Root": "modid=7\n" + ROOT})
    items["Change Version"].trigger()
    assert called == ["Light - Root"]


@pytest.mark.parametrize("metas", [
    {"Light": "modid=442\n", "Light - Root": ""},           # not a Root Folder mod
    {"Light": "modid=0\n", "Light - Root": ROOT},           # its mod has no page either
    {"Light": "modid=-1\ngameName=vampirebloodlines\n", "Light - Root": ROOT},          # the same, as MO2 writes it
    {"Light - Root": ROOT},                                 # its mod is gone
])
def test_no_nexus_items_without_a_page(tmp_path, qapp, metas):
    _view, items, _called = _nexus_items(tmp_path, "Light - Root", metas)
    assert items == {}
