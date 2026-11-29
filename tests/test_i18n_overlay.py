"""Mosaic's translation overlays (gui_qt.i18n, tools/i18n_overlay.py).

The non-English languages are Amethyst's, synced as amethyst_<code>.qm, and
can't hold Mosaic's own strings; mosaic-overlay_<code>.qm adds them. The
overlay must be looked in first and must never show up as a language.
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication
from PySide6.QtWidgets import QApplication

from gui_qt import i18n

TOOL = Path(__file__).resolve().parent.parent / "tools" / "i18n_overlay.py"
LRELEASE = Path(sys.executable).parent / "pyside6-lrelease"


def _tool():
    spec = importlib.util.spec_from_file_location("i18n_overlay", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _qm(tool, path: Path, code: str, entries) -> None:
    ts = path.with_suffix(".ts")
    tool.write_ts(ts, code, entries)
    subprocess.run([str(LRELEASE), str(ts), "-qm", str(path)], check=True, capture_output=True)


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    if not LRELEASE.exists():
        pytest.skip("pyside6-lrelease not installed")
    cfg, builtin = tmp_path / "config", tmp_path / "builtin"
    cfg.mkdir()
    builtin.mkdir()
    monkeypatch.setattr(i18n, "_qm_search_dirs", lambda: [cfg, builtin])
    return cfg, builtin


def test_the_overlay_is_looked_in_first(app, dirs):
    cfg, builtin = dirs
    tool = _tool()
    _qm(tool, cfg / "amethyst_de.qm", "de", {
        ("MainWindow", "Check Updates", ""): "Nach Updates suchen",
        ("MainWindow", "Reinstall", ""): "Neu installieren (Amethyst)"})
    _qm(tool, builtin / "mosaic-overlay_de.qm", "de", {
        ("CollectionDetailView", "Install Revision {0}", ""): "Revision {0} installieren",
        ("MainWindow", "Reinstall", ""): "Neu installieren"})
    try:
        installed = i18n.install_translators(app, "de")
        assert len(installed) >= 2
        tr = QCoreApplication.translate
        assert tr("MainWindow", "Check Updates") == "Nach Updates suchen"       # Amethyst's
        assert tr("CollectionDetailView", "Install Revision {0}") == "Revision {0} installieren"
        assert tr("MainWindow", "Reinstall") == "Neu installieren"              # Mosaic's wins
    finally:
        for t in getattr(app, "_i18n_translators", []):
            app.removeTranslator(t)
        app._i18n_translators = []


def test_an_overlay_is_not_a_language(dirs):
    cfg, builtin = dirs
    (cfg / "amethyst_de.qm").write_bytes(b"")
    (builtin / "mosaic-overlay_de.qm").write_bytes(b"")
    (builtin / "mosaic-overlay_ja.qm").write_bytes(b"")
    codes = [c for _, c in i18n.available_languages()]
    assert codes == ["", "en", "de"]


def test_ts_round_trip_keeps_comments_and_newlines(tmp_path):
    tool = _tool()
    entries = {("A", "Line one\n\nLine two", ""): "Zeile eins\n\nZeile zwei",
               ("A", "Open", "menu"): "Öffnen",
               ("B", "'{0}' & <{1}>", ""): "„{0}“ & <{1}>"}
    tool.write_ts(tmp_path / "x.ts", "de", entries)
    assert tool.read_ts(tmp_path / "x.ts") == entries


def test_shipped_overlays_keep_every_placeholder():
    """A translation that drops or invents a {n} breaks .format() at runtime."""
    import re
    tool = _tool()
    folder = Path(i18n.TRANSLATIONS_DIR)
    overlays = sorted(folder.glob("mosaic-overlay_*.ts"))
    assert overlays
    for ts in overlays:
        for (ctx, src, _), tr in tool.read_ts(ts).items():
            assert set(re.findall(r"\{\d+\}", src)) == set(re.findall(r"\{\d+\}", tr)), \
                (ts.name, ctx, src, tr)
