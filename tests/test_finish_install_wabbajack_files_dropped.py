"""Replacing a Wabbajack-built mod asks before deleting files the new archive
doesn't contain.

List authors build some mods from several archives (Fashionista - Steam: HD
Overhaul Complete takes 46% of its bytes from its own archive, Hecata 33%).
Updating such a mod from its single Nexus archive would silently throw away the
rest. The .wabbajack can't tell these mods apart -- its compiler credits
byte-identical files to whichever archive matched, so 290 of that list's 365
mods "use several archives" -- so the check compares real files at update time.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

import Utils.mods.mod_install as mi

NAME = "HD Overhaul"
ROOT = NAME + " - Root"
WJ = "\n[Wabbajack]\nmodlist = Fashionista - Steam\nmodlistVersion = 2.5.0\n"


@pytest.fixture(autouse=True)
def no_commit(monkeypatch):
    for name in ("_write_install_meta", "_update_indexes", "_add_to_modlist",
                 "_add_plugins", "_check_nexus_flags_after_install"):
        monkeypatch.setattr(mi, name, lambda *a, **k: None)


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)


def _setup(tmp_path, *, wabbajack=True, archive=None, on_files_dropped=None):
    staging = tmp_path / "mods"
    _write(staging / NAME, {
        "meta.ini": "[General]\nmodid=234\n" + (WJ if wabbajack else ""),
        "materials/own.vmt": "old",
        "materials/from_other_archive.vmt": "other",
        "Models/extra.mdl": "other",
    })
    _write(tmp_path / "extract", archive or {
        "materials/own.vmt": "new",
        "materials/added_in_new.vmt": "new",
        "models/shared.mdl": "new",
    })
    game = SimpleNamespace(get_effective_mod_staging_path=lambda: staging,
                           mod_required_top_level_folders={"materials", "models"},
                           mod_root_folder_signal_dirs={"bin"})
    p = mi.PreparedInstall(Path("HD Overhaul 2.0.zip"), game, tmp_path / "profile",
                           NAME, tmp_path / "extract", tmp_path / "extract",
                           None, None, on_files_dropped=on_files_dropped)
    return staging, p


def _install(p):
    return mi.finish_install(p, None, log_fn=lambda _m: None,
                             on_exists=lambda name, conflict: "replace")


def _leftovers(tmp_path) -> list[str]:
    return [d.name for d in tmp_path.iterdir() if d.name.startswith(".mosaic-replace-")]


def test_asks_with_the_files_the_new_archive_lacks(tmp_path):
    asked = []
    staging, p = _setup(tmp_path, on_files_dropped=lambda n, f: asked.append((n, f)) or "replace")
    assert _install(p) == NAME
    assert asked == [(NAME, [f"{NAME}/materials/from_other_archive.vmt",
                             f"{NAME}/Models/extra.mdl"])]


def test_keep_lays_the_new_archive_over_the_old_files(tmp_path):
    staging, p = _setup(tmp_path, on_files_dropped=lambda n, f: "keep")
    assert _install(p) == NAME
    mod = staging / NAME
    assert (mod / "materials" / "own.vmt").read_text() == "new"
    assert (mod / "materials" / "added_in_new.vmt").is_file()
    assert (mod / "materials" / "from_other_archive.vmt").read_text() == "other"
    # Joins the new archive's "models" folder instead of a second "Models".
    assert (mod / "models" / "extra.mdl").read_text() == "other"
    assert not (mod / "Models").exists()
    assert _leftovers(tmp_path) == []


def test_replace_drops_them(tmp_path):
    staging, p = _setup(tmp_path, on_files_dropped=lambda n, f: "replace")
    assert _install(p) == NAME
    mod = staging / NAME
    assert not (mod / "materials" / "from_other_archive.vmt").exists()
    assert (mod / "materials" / "own.vmt").read_text() == "new"


def test_cancel_leaves_the_mod_as_it_was(tmp_path):
    staging, p = _setup(tmp_path, on_files_dropped=lambda n, f: "cancel")
    assert _install(p) is None
    mod = staging / NAME
    assert (mod / "materials" / "own.vmt").read_text() == "old"
    assert (mod / "materials" / "from_other_archive.vmt").is_file()
    assert _leftovers(tmp_path) == []


def test_not_asked_for_a_mod_wabbajack_didnt_build(tmp_path):
    asked = []
    staging, p = _setup(tmp_path, wabbajack=False,
                        on_files_dropped=lambda n, f: asked.append(f) or "keep")
    assert _install(p) == NAME
    assert asked == []
    assert not (staging / NAME / "materials" / "from_other_archive.vmt").exists()


def test_not_asked_when_nothing_would_be_lost(tmp_path):
    asked = []
    staging, p = _setup(tmp_path, archive={
        "materials/own.vmt": "new", "materials/FROM_OTHER_ARCHIVE.vmt": "new",
        "models/extra.mdl": "new"},
        on_files_dropped=lambda n, f: asked.append(f) or "keep")
    assert _install(p) == NAME
    assert asked == []


def test_without_a_callback_it_replaces(tmp_path):
    staging, p = _setup(tmp_path)
    assert _install(p) == NAME
    assert not (staging / NAME / "materials" / "from_other_archive.vmt").exists()


def test_mixed_update_also_checks_the_root_companion(tmp_path):
    asked = []
    staging, p = _setup(tmp_path, archive={
        "materials/own.vmt": "new", "materials/from_other_archive.vmt": "new",
        "models/extra.mdl": "new", "bin/loader/hd.vtm": "new"},
        on_files_dropped=lambda n, f: asked.append(f) or "keep")
    _write(staging / ROOT, {
        "meta.ini": "[General]\nrootFolder = true\n" + WJ,
        "bin/loader/hd.vtm": "old",
        "bin/loader/helper.dll": "other",
    })
    assert _install(p) == NAME
    assert asked == [[f"{ROOT}/bin/loader/helper.dll"]]
    loader = staging / ROOT / "bin" / "loader"
    assert (loader / "hd.vtm").read_text() == "new"
    assert (loader / "helper.dll").read_text() == "other"
