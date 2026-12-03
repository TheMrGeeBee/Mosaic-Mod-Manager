"""The selected backup card is plain to see: the card covers its list row,
so the row's own highlight showed only in the card's rounded corners."""
from __future__ import annotations

import time

import pytest
from PySide6.QtWidgets import QApplication

from gui_qt.theme.theme_qt import _c, active_palette
from gui_qt.views.backup_restore_view import BackupRestoreView
from Utils.profile.profile_backup import create_backup


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def test_the_selected_card_and_only_it_is_highlighted(app, tmp_path):
    profile = tmp_path / "Profile"
    profile.mkdir()
    (profile / "modlist.txt").write_text("+A\n", encoding="utf-8")
    create_backup(profile, manual=True)
    time.sleep(1.1)                      # backup folders are named by the second
    create_backup(profile)
    view = BackupRestoreView(profile, "Profile")
    select = _c(active_palette(), "BG_SELECT")
    rows = sorted(view._cards)
    assert len(rows) == 2
    view._list.setCurrentRow(rows[0])
    assert select in view._cards[rows[0]][0].styleSheet()
    assert select not in view._cards[rows[1]][0].styleSheet()
    view._list.setCurrentRow(rows[1])
    assert select not in view._cards[rows[0]][0].styleSheet()
    assert select in view._cards[rows[1]][0].styleSheet()


def test_clearing_the_selection_clears_the_card_and_restore(app, tmp_path):
    profile = tmp_path / "Profile"
    profile.mkdir()
    (profile / "modlist.txt").write_text("+A\n", encoding="utf-8")
    create_backup(profile, manual=True)
    view = BackupRestoreView(profile, "Profile")
    select = _c(active_palette(), "BG_SELECT")
    (row,) = view._cards
    view._list.setCurrentRow(row)
    assert view._restore_btn.isEnabled()
    view._list.clearSelection()                  # current row stays set
    assert view._list.currentRow() == row
    assert view._selected_backup() is None
    assert not view._restore_btn.isEnabled()
    assert select not in view._cards[row][0].styleSheet()
