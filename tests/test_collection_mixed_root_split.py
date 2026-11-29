"""Collection installs split a mixed archive between a mod and its "- Root".

An archive mixing the game's root folders with data folders (VTMB's
CaineLight: bin/loader/*.vtm next to materials/) installs, outside a
collection, as "<mod>" plus "<mod> - Root" (rootFolder=true). A collection
install put it all in "<mod>", so the bin/ files sat in the data folder where
the game never reads them. Now it splits the same way, and the collection's
modlist writers keep the "- Root" folder right below its mod.
"""
from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

import Utils.mods.mod_install as mi
from Nexus.nexus_meta import NexusModMeta, read_meta
from Utils.collections import collection_install as ci
from Utils.mods.modlist import ModEntry, read_modlist, write_modlist

NAME = "CaineLight"
ROOT = NAME + " - Root"


class _VtmbGame:
    supports_bain = False
    plugin_extensions = None
    mod_required_top_level_folders = {"materials", "models", "python", "sound"}
    mod_auto_strip_until_required = True
    mod_root_folder_signal_dirs = {"bin"}
    game_id = "vampire_bloodlines"

    def __init__(self, staging: Path):
        self._staging = staging

    def get_effective_mod_staging_path(self):
        return self._staging


@pytest.fixture
def quiet(monkeypatch):
    for name in ("_add_plugins", "_update_indexes"):
        monkeypatch.setattr(mi, name, lambda *a, **k: None)


def _archive(tmp_path: Path, files: dict) -> Path:
    path = tmp_path / "CaineLight-2.4.1.zip"
    with zipfile.ZipFile(path, "w") as zf:
        for rel, text in files.items():
            zf.writestr(rel, text)
    return path


MIXED = {"bin/loader/cainelight.vtm": "2.4.1", "materials/fx/light.vmt": "vmt"}


def _install(tmp_path, files=MIXED, **kw):
    staging = tmp_path / "mods"
    profile = tmp_path / "profile"
    profile.mkdir(exist_ok=True)
    logs = []
    name = mi.install_collection_archive(
        str(_archive(tmp_path, files)), _VtmbGame(staging), profile, log_fn=logs.append,
        preferred_name=NAME,
        prebuilt_meta=NexusModMeta(mod_name=NAME, mod_id=1, file_id=2, version="2.4.1"),
        **kw)
    return name, staging, profile, logs


def test_mixed_archive_gets_its_root_folder(tmp_path, quiet):
    name, staging, profile, logs = _install(tmp_path)
    assert name == NAME, logs
    assert (staging / NAME / "materials" / "fx" / "light.vmt").is_file()
    assert not (staging / NAME / "bin").exists()
    assert (staging / ROOT / "bin" / "loader" / "cainelight.vtm").read_text() == "2.4.1"
    assert read_meta(staging / ROOT / "meta.ini").root_folder
    assert not read_meta(staging / NAME / "meta.ini").root_folder
    names = [e.name for e in read_modlist(profile / "modlist.txt")]
    assert names.index(ROOT) == names.index(NAME) + 1


def test_reinstall_replaces_the_root_folders_files_and_keeps_its_meta(tmp_path, quiet):
    _install(tmp_path)
    staging = tmp_path / "mods"
    (staging / ROOT / "bin" / "loader" / "old_only.txt").write_text("stale")
    meta = staging / ROOT / "meta.ini"
    meta.write_text(meta.read_text() + "\n[Wabbajack]\nmodlist=Fashionista - Steam\n")
    _install(tmp_path, {**MIXED, "bin/loader/cainelight.vtm": "2.4.2"})
    assert (staging / ROOT / "bin" / "loader" / "cainelight.vtm").read_text() == "2.4.2"
    assert not (staging / ROOT / "bin" / "loader" / "old_only.txt").exists()
    assert "Fashionista - Steam" in meta.read_text()


def test_a_folder_in_the_way_that_isnt_a_root_mod_keeps_the_archive_whole(tmp_path, quiet):
    (tmp_path / "mods" / ROOT).mkdir(parents=True)
    (tmp_path / "mods" / ROOT / "meta.ini").write_text("[General]\nmodid=9\n")
    name, staging, _, logs = _install(tmp_path)
    assert (staging / NAME / "bin" / "loader" / "cainelight.vtm").is_file()
    assert any("in the way" in m for m in logs)


def test_a_root_folder_mod_installed_whole_stays_whole(tmp_path, quiet):
    (tmp_path / "mods" / NAME).mkdir(parents=True)
    (tmp_path / "mods" / NAME / "meta.ini").write_text("[General]\nrootFolder=true\n")
    _, staging, _, _ = _install(tmp_path)
    assert not (staging / ROOT).exists()


@pytest.mark.parametrize("files", [{"bin/loader/a.vtm": "x"}, {"materials/a.vmt": "x"}])
def test_root_only_and_data_only_archives_dont_split(tmp_path, quiet, files):
    _, staging, _, _ = _install(tmp_path, files)
    assert not (staging / ROOT).exists()


# -- the collection's modlist writers ------------------------------------------------

def _root_mod(staging: Path, name: str) -> None:
    (staging / name).mkdir(parents=True)
    (staging / name / "meta.ini").write_text("[General]\nrootFolder=true\n")


def test_install_order_puts_each_root_folder_below_its_mod(tmp_path):
    _root_mod(tmp_path, ROOT)
    (tmp_path / "Other - Root").mkdir()          # not a Root Folder mod: ignored
    order = [(3, NAME), (4, "Other"), (5, "Next")]
    out = ci._with_root_companions(order, tmp_path)
    assert out == [(3, NAME), (3.5, ROOT), (4, "Other"), (5, "Next")]
    assert ci._with_root_companions(out, tmp_path) == out       # not added twice


def test_new_profile_modlist_keeps_the_root_folder_out_of_user_installed(tmp_path):
    _root_mod(tmp_path / "mods", ROOT)
    profile = tmp_path / "profile"
    profile.mkdir()
    modlist = profile / "modlist.txt"
    write_modlist(modlist, [ModEntry(ROOT, True, False), ModEntry(NAME, True, False)])
    order = ci._with_root_companions([(1, "First"), (2, NAME), (3, "Last")], tmp_path / "mods")
    ci._write_new_profile_modlist(profile, modlist, order, lambda _m: None)
    names = [e.name for e in read_modlist(modlist)]
    assert names == ["First", NAME, ROOT, "Last"]


def test_root_folder_follows_its_mods_place_and_state(tmp_path):
    modlist = tmp_path / "modlist.txt"
    write_modlist(modlist, [ModEntry(ROOT, True, False), ModEntry("A", True, False),
                            ModEntry(NAME, False, False), ModEntry("B", True, False)])
    logs = []
    ci._sync_root_companions(modlist, [(1, "A"), (2, NAME), (2.5, ROOT), (3, "B")],
                             logs.append)
    entries = read_modlist(modlist)
    assert [e.name for e in entries] == ["A", NAME, ROOT, "B"]
    assert entries[2].enabled is False                   # disabled with its mod
