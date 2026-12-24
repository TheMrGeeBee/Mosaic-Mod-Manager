"""safe_emit drops an emit on a view that is gone or going, and nothing else."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import sys
from pathlib import Path

import pytest

pytest.importorskip("PySide6")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from PySide6.QtCore import QCoreApplication, QEvent, QObject, Signal  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from gui_qt.safe_emit import safe_emit  # noqa: E402


class View(QWidget):
    progress = Signal(object, object, "qlonglong", "qlonglong")
    closed = Signal()


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def _destroy(view):
    view.deleteLater()
    QCoreApplication.sendPostedEvents(view, QEvent.Type.DeferredDelete)


@pytest.mark.parametrize("name, args", [
    ("progress", ("key", "name", 5, 2 ** 33)),
    ("closed", ()),
])
def test_emit_while_the_view_is_being_destroyed(app, name, args):
    """A child's destroyed signal runs in the middle of the view's own
    destruction: the moment a worker thread hit when the tab was closed."""
    view = View()
    sig = getattr(view, name)
    sig.emit(*args)     # PySide looks the signal up once; the lookup goes stale
    raw, safe = [], []

    def mid_destruction(*_):
        try:
            sig.emit(*args)
        except Exception as exc:
            raw.append(type(exc))
        try:
            safe_emit(sig, *args)
        except Exception as exc:
            safe.append(exc)

    child = QObject(view)
    child.destroyed.connect(mid_destruction)
    _destroy(view)

    assert raw == [TypeError]       # else PySide changed and this tests nothing
    assert safe == []


def test_emit_after_the_view_is_gone(app):
    view = View()
    sig = view.progress
    _destroy(view)

    safe_emit(sig, "key", "name", 1, 2)


def test_wrong_arguments_still_raise(app):
    view = View()
    with pytest.raises(TypeError, match="progress"):
        safe_emit(view.progress, 1, 2, 3, 4, 5)
    with pytest.raises(TypeError):
        safe_emit(view.closed, 1)
