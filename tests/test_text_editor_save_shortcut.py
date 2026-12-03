"""The Text Files editor saves with Ctrl+S, and its Save button stays in view
on a narrow panel."""
from __future__ import annotations

import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from gui_qt.text_editor import TextEditor


@pytest.fixture(scope="module")
def qapp():
    yield QApplication.instance() or QApplication([])


@pytest.fixture
def editor(qapp, tmp_path):
    import shiboken6
    path = tmp_path / "caineworld.ini"
    path.write_text("[Loading]\nAllLoads=0\n", encoding="utf-8")
    ed = TextEditor(path, "Bin/loader/a very long folder name/caineworld.ini")
    ed.resize(700, 400)
    ed.show()
    qapp.processEvents()
    yield ed, path
    ed.close()
    qapp.processEvents()
    if shiboken6.isValid(ed):
        shiboken6.delete(ed)
    qapp.processEvents()


def _type(ed, qapp, text):
    ed._edit.setFocus()
    ed._edit.moveCursor(ed._edit.textCursor().MoveOperation.End)
    ed._edit.insertPlainText(text)
    qapp.processEvents()


@pytest.mark.parametrize("focus", ["text", "find"])
def test_ctrl_s_saves(editor, qapp, focus):
    ed, path = editor
    _type(ed, qapp, "Tips=1\n")
    assert ed.is_dirty
    target = ed._edit if focus == "text" else ed._find
    target.setFocus()
    qapp.processEvents()
    QTest.keyClick(target, Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
    qapp.processEvents()
    assert path.read_text(encoding="utf-8").endswith("Tips=1\n")
    assert not ed.is_dirty


def test_ctrl_s_with_nothing_changed_writes_nothing(editor, qapp):
    ed, path = editor
    before = path.stat().st_mtime_ns
    ed._edit.setFocus()
    QTest.keyClick(ed._edit, Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
    qapp.processEvents()
    assert path.stat().st_mtime_ns == before


def test_save_button_stays_in_view_on_a_narrow_panel(editor, qapp):
    ed, _path = editor
    ed.resize(330, 400)
    qapp.processEvents()
    btn = ed._save_btn
    right = btn.mapTo(ed, btn.rect().topRight()).x()
    assert btn.isVisible() and right <= ed.width()
    assert ed._label.toolTip() == "Bin/loader/a very long folder name/caineworld.ini"
