"""MainWindow's method-group modules must keep the ``MainWindow`` tr context.

``self.tr()`` looks up translations under the runtime class name (MainWindow)
but ``pyside6-lupdate`` reads the context from the enclosing ``class``
statement.  A mixin with any other name would file its strings under the
wrong context and orphan every existing (and upstream-synced) translation.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

PARTS = Path(__file__).resolve().parent.parent / "src" / "gui_qt" / "app_parts"
MODULES = sorted(p for p in PARTS.glob("*.py") if p.name != "__init__.py")


@pytest.mark.parametrize("path", MODULES, ids=lambda p: p.name)
def test_part_defines_single_class_named_mainwindow(path):
    classes = [n.name for n in ast.parse(path.read_text(encoding="utf-8")).body
               if isinstance(n, ast.ClassDef)]
    assert classes == ["MainWindow"], classes


def test_parts_are_wired_into_mainwindow(monkeypatch):
    import sys
    sys.path.insert(0, str(PARTS.parent.parent))
    from gui_qt.app import MainWindow
    mixins = {c.__module__ for c in MainWindow.__mro__}
    for p in MODULES:
        assert f"gui_qt.app_parts.{p.stem}" in mixins, p.name


def test_lupdate_files_every_string_under_mainwindow(tmp_path):
    """What lupdate actually extracts: a construct its Python parser trips
    on files every later string in the module under no context (real case:
    a ``def`` nested in an ``if`` in a module-level function of
    app_updates.py, 2026-11-29), and those strings never get translated."""
    import shutil
    import subprocess
    import sys
    import xml.etree.ElementTree as ET
    lupdate = Path(sys.executable).parent / "pyside6-lupdate"
    if not lupdate.exists() and shutil.which("pyside6-lupdate") is None:
        pytest.skip("pyside6-lupdate not installed")
    files = tmp_path / "files.txt"
    files.write_text("\n".join(str(p) for p in MODULES), encoding="utf-8")
    ts = tmp_path / "parts.ts"
    subprocess.run([str(lupdate) if lupdate.exists() else "pyside6-lupdate",
                    f"@{files}", "-ts", str(ts)], check=True, capture_output=True)
    stray = {}
    for ctx in ET.parse(ts).getroot().iter("context"):
        name = ctx.findtext("name") or ""
        if name != "MainWindow":
            for m in ctx.iter("message"):
                for loc in m.iter("location"):
                    stray.setdefault(Path(loc.get("filename")).name, set()).add(name)
    assert not stray, stray
