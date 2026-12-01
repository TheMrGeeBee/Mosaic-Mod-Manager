"""Mosaic's own translations: .po files in src/translations, compiled to
mosaic_<code>.qm by tools/i18n.py and loaded by gui_qt.i18n.

The .po files are what people edit, so the tool must read and write them
exactly (an edit round-trips without noise), every translation must keep the
English text's {n} placeholders (a dropped one breaks .format()), and the
committed .qm and mosaic.pot must match the .po files and the code.
"""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QTranslator
from PySide6.QtWidgets import QApplication

from gui_qt import i18n

TOOL = Path(__file__).resolve().parent.parent / "tools" / "i18n.py"
LRELEASE = Path(sys.executable).parent / "pyside6-lrelease"
LUPDATE = Path(sys.executable).parent / "pyside6-lupdate"


def _load_tool():
    spec = importlib.util.spec_from_file_location("mosaic_i18n_tool", TOOL)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["mosaic_i18n_tool"] = mod
    spec.loader.exec_module(mod)
    return mod


t = _load_tool()
SHIPPED = sorted(t.TRANSLATIONS.glob("*.po"))
needs_lrelease = pytest.mark.skipif(not LRELEASE.exists(), reason="pyside6-lrelease missing")


def test_po_round_trip(tmp_path):
    entries = [
        t.Entry("A", "Line one\n\nLine two", msgstr=["Zeile eins\n\nZeile zwei"],
                locations=["gui_qt/a.py"]),
        t.Entry("A", 'Say "hi"\tnow \\ {0}', msgstr=["Sag „hallo“\tjetzt \\ {0}"]),
        t.Entry("B", "Open", comment="menu", msgstr=["Öffnen"], flags={"fuzzy"},
                notes=["check this"]),
        t.Entry("C", "%n mod(s)", plural="%n mod(s)", msgstr=["%n Mod", "%n Mods"]),
        t.Entry("C", "Trailing newline\n", msgstr=[""]),
    ]
    po = tmp_path / "de.po"
    t.write_po(po, t.header_for("de"), entries)
    header, back = t.read_po(po)
    assert back == entries
    assert header["Language"] == "de" and "nplurals=2" in header["Plural-Forms"]


@pytest.mark.parametrize("po", SHIPPED, ids=lambda p: p.name)
def test_shipped_po_rewrites_byte_for_byte(po, tmp_path):
    """The tool's own output: reading and writing it changes nothing, so
    the next `update` doesn't reformat a file someone edited by hand."""
    header, entries = t.read_po(po)
    out = tmp_path / po.name
    t.write_po(out, header, entries)
    assert out.read_bytes() == po.read_bytes()


@pytest.mark.parametrize("po", SHIPPED, ids=lambda p: p.name)
def test_shipped_translations_keep_their_placeholders(po):
    _, entries = t.read_po(po)
    bad = [(e.context, e.msgid, e.msgstr) for e in entries
           if e.translated and not t.placeholders_ok(e)]
    assert not bad, bad


@needs_lrelease
@pytest.mark.parametrize("po", SHIPPED, ids=lambda p: p.name)
def test_shipped_qm_matches_its_po(po, tmp_path):
    """The app reads the .qm: it must be compiled from the current .po
    (run `python tools/i18n.py compile` after editing one)."""
    fresh = tmp_path / "fresh.qm"
    t.compile_po(po, fresh)
    shipped = po.with_name(f"mosaic_{po.stem}.qm")
    assert shipped.is_file(), f"{shipped.name} missing: run python tools/i18n.py compile"
    assert shipped.read_bytes() == fresh.read_bytes(), \
        f"{shipped.name} is out of date: run python tools/i18n.py compile"


@pytest.mark.skipif(not LUPDATE.exists(), reason="pyside6-lupdate missing")
def test_template_and_po_files_match_the_code():
    """Every UI string is in mosaic.pot and every .po (run
    `python tools/i18n.py update` after changing UI text)."""
    code = [e.key for e in t.extract()]
    _, pot = t.read_po(t.TEMPLATE)
    assert [e.key for e in pot] == code, "mosaic.pot is stale: run python tools/i18n.py update"
    for po in SHIPPED:
        _, entries = t.read_po(po)
        assert [e.key for e in entries] == code, \
            f"{po.name} is stale: run python tools/i18n.py update"


def test_merge_keeps_translations_adds_new_and_drops_gone():
    template = [t.Entry("A", "Kept"), t.Entry("A", "New"),
                t.Entry("B", "%n file(s)", plural="%n file(s)")]
    old = [t.Entry("A", "Kept", msgstr=["Behalten"], flags={"fuzzy"}),
           t.Entry("A", "Gone", msgstr=["Weg"])]
    out = t.merge(template, old, "cs")
    assert [(e.msgid, e.msgstr) for e in out] == [
        ("Kept", ["Behalten"]), ("New", [""]), ("%n file(s)", ["", "", ""])]
    assert out[0].flags == {"fuzzy"}


def test_new_language_starts_from_the_template(tmp_path, monkeypatch):
    monkeypatch.setattr(t, "TRANSLATIONS", tmp_path)
    monkeypatch.setattr(t, "TEMPLATE", tmp_path / "mosaic.pot")
    t.write_po(t.TEMPLATE, t.header_for(""), [t.Entry("A", "Hello {0}")], template=True)
    assert t.main(["new", "pl"]) == 0
    header, entries = t.read_po(tmp_path / "pl.po")
    assert header["Language"] == "pl" and "nplurals=3" in header["Plural-Forms"]
    assert [(e.msgid, e.msgstr) for e in entries] == [("Hello {0}", [""])]
    assert t.main(["new", "pl"]) == 1                  # never overwrites


# -- loading ---------------------------------------------------------------------------

@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    cfg, builtin = tmp_path / "config", tmp_path / "builtin"
    cfg.mkdir()
    builtin.mkdir()
    monkeypatch.setattr(i18n, "_qm_search_dirs", lambda: [cfg, builtin])
    return cfg, builtin


def _qm(path: Path, text: str) -> None:
    po = path.with_suffix(".po")
    t.write_po(po, t.header_for("de"), [t.Entry("MainWindow", "Check Updates", msgstr=[text])])
    t.compile_po(po, path)


def _check_updates(app, code="de") -> str:
    try:
        i18n.install_translators(app, code)
        return QCoreApplication.translate("MainWindow", "Check Updates")
    finally:
        for tr in getattr(app, "_i18n_translators", []):
            app.removeTranslator(tr)
        app._i18n_translators = []


@needs_lrelease
def test_mosaics_file_wins_over_amethysts(app, dirs):
    cfg, builtin = dirs
    _qm(cfg / "amethyst_de.qm", "Amethyst")
    _qm(builtin / "mosaic_de.qm", "Mosaic")
    assert _check_updates(app) == "Mosaic"
    _qm(cfg / "mosaic_de.qm", "User")                  # the user's own copy wins
    assert _check_updates(app) == "User"


@needs_lrelease
def test_amethysts_file_still_serves_a_language_mosaic_lacks(app, dirs):
    cfg, _ = dirs
    _qm(cfg / "amethyst_de.qm", "Amethyst")
    assert _check_updates(app) == "Amethyst"


def test_a_language_is_listed_once(dirs):
    cfg, builtin = dirs
    for f in (cfg / "amethyst_de.qm", builtin / "mosaic_de.qm", builtin / "mosaic_ja.qm"):
        f.write_bytes(b"")
    assert [c for _, c in i18n.available_languages()] == ["", "en", "de", "ja"]


@pytest.mark.parametrize("code", [p.stem for p in SHIPPED])
def test_every_shipped_language_loads(code):
    tr = QTranslator()
    assert tr.load(f"mosaic_{code}", str(t.TRANSLATIONS))
    assert tr.translate("MainWindow", "Check Updates")


def test_a_placeholder_keeps_its_format_spec():
    """'Copy {0:.1f} GB' formats a float; a translation with a bare {0}
    would print 3.14159… instead of 3.1."""
    ok = t.Entry("C", "Copy {0:.1f} GB", msgstr=["{0:.1f} GB kopieren"])
    bare = t.Entry("C", "Copy {0:.1f} GB", msgstr=["{0} GB kopieren"])
    assert t.placeholders_ok(ok) and not t.placeholders_ok(bare)


def test_deploy_warnings_use_the_active_translation(app):
    from Utils.deploy.deploy_warning import DeployWarning
    from gui_qt.app_parts.app_deploy import MainWindow

    class Window:
        _gs = type("GameState", (), {"game": None})()
        _wizard_menu_path = MainWindow._wizard_menu_path

        def tr(self, source):
            return QCoreApplication.translate("MainWindow", source)

    window = Window()
    translator = QTranslator()
    assert translator.load("mosaic_nl", str(t.TRANSLATIONS))
    assert app.installTranslator(translator)
    try:
        prefix_warning = MainWindow._format_deploy_warning(
            window, DeployWarning("steam_prefix_mismatch", ("Skyrim", "/old/pfx", "/new/pfx"))
        )
        assert prefix_warning.startswith("Skyrim: Het opgeslagen Proton-prefix")
        assert "‘Spel instellen…’" in prefix_warning
        assert MainWindow._format_deploy_warning(
            window, DeployWarning("missing_requirement", ("Mod A", "Mod B"))
        ) == "Vereiste mods ontbreken voor Mod A: Mod B"
        assert MainWindow._format_deploy_warning(
            window, DeployWarning("missing_requirements", (2, "Mod A, Mod B"))
        ) == "Mods met ontbrekende vereisten (2): Mod A, Mod B"
        assert "Wizards → Onofficiële patch installeren" in MainWindow._format_deploy_warning(
            window, DeployWarning("bloodlines_stock_exe", ("vampire.exe",))
        )
        assert MainWindow._format_deploy_warning(window, "Legacy warning") == "Legacy warning"
    finally:
        app.removeTranslator(translator)
