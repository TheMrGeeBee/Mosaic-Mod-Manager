"""The Files-Not-in-the-New-Archive overlay reports keep / replace / cancel."""
from __future__ import annotations

import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMainWindow, QPlainTextEdit, QPushButton

from gui_qt.overlays.files_dropped_overlay import FilesDroppedOverlay


@pytest.fixture(scope="module")
def qapp():
    yield QApplication.instance() or QApplication([])


@pytest.fixture
def host(qapp):
    import shiboken6
    h = QMainWindow()
    h.resize(800, 600)
    h.show()
    qapp.processEvents()
    yield h
    h.close()
    qapp.processEvents()
    if shiboken6.isValid(h):
        shiboken6.delete(h)
    qapp.processEvents()


def _open(host, files):
    results = []
    ov = FilesDroppedOverlay(host, "HD Overhaul", files, results.append)
    QApplication.processEvents()
    return ov, results


@pytest.mark.parametrize("label, result", [
    ("Keep Them", "keep"), ("Replace Anyway", "replace"), ("Cancel", "cancel")])
def test_buttons_report_their_choice(host, label, result):
    ov, results = _open(host, ["HD Overhaul/a.vmt"])
    button = next(b for b in ov.findChildren(QPushButton) if b.text() == label)
    QTest.mouseClick(button, Qt.LeftButton)
    QApplication.processEvents()
    assert results == [result]


def test_lists_the_files_and_counts_the_rest(host):
    files = [f"HD Overhaul/f{i}.vmt" for i in range(205)]
    ov, results = _open(host, files)
    text = ov.findChild(QPlainTextEdit).toPlainText()
    assert "HD Overhaul/f0.vmt" in text
    assert "HD Overhaul/f204.vmt" not in text
    assert "5 more" in text
    QTest.mouseClick(next(b for b in ov.findChildren(QPushButton)
                          if b.text() == "Cancel"), Qt.LeftButton)
    QApplication.processEvents()
