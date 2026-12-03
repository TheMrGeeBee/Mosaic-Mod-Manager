"""The Text Files editor saves with Ctrl+S."""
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


LONG = "a_mod_author_who_likes_very_long_and_descriptive_config_file_names_for_everything.ini"



@pytest.mark.parametrize("how", ["open", "load_file"])
def test_a_long_file_name_does_not_widen_the_splitter(qapp, tmp_path, how):
    """In the main window the editor sits in a splitter: a long name used to
    raise the editor's minimum width and push the splitter past the window."""
    import shiboken6
    from PySide6.QtWidgets import QSplitter, QWidget
    short, long_ = tmp_path / "a.ini", tmp_path / LONG
    short.write_text("x=1\n", encoding="utf-8")
    long_.write_text("x=1\n", encoding="utf-8")
    split = QSplitter()
    split.addWidget(QWidget())                  # the mod list's side
    if how == "open":
        ed = TextEditor(long_)
    else:
        ed = TextEditor(short)
    split.addWidget(ed)
    split.resize(800, 400)
    split.show()
    qapp.processEvents()
    if how == "load_file":
        ed.load_file(long_)
        qapp.processEvents()
    try:
        assert ed.minimumSizeHint().width() < 500
        assert split.width() == 800
        btn = ed._save_btn
        right = btn.mapTo(split, btn.rect().topRight()).x()
        assert btn.isVisible() and right <= split.width()
        assert ed._label.toolTip() == LONG
    finally:
        split.close()
        qapp.processEvents()
        if shiboken6.isValid(split):
            shiboken6.delete(split)
        qapp.processEvents()
