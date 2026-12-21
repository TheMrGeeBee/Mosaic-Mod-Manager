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
    mod_required_top_level_folders = {"maps", "materials", "models", "python", "sound"}
    mod_auto_strip_until_required = True
    mod_root_folder_signal_dirs = {"bin"}
    mod_root_loose_file_exts = {".exe", ".dll"}
    mod_root_loose_file_dests = {".vtm": "bin/loader"}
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


def _install(tmp_path, files=MIXED, root_folder=False, **kw):
    staging = tmp_path / "mods"
    profile = tmp_path / "profile"
    profile.mkdir(exist_ok=True)
    logs = []
    meta = NexusModMeta(mod_name=NAME, mod_id=1, file_id=2, version="2.4.1")
    meta.root_folder = root_folder
    name = mi.install_collection_archive(
        str(_archive(tmp_path, files)), _VtmbGame(staging), profile, log_fn=logs.append,
        preferred_name=NAME, prebuilt_meta=meta, **kw)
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
    # Its other folder isn't a data folder: the mod is game-root content.
    (tmp_path / "mods" / NAME).mkdir(parents=True)
    (tmp_path / "mods" / NAME / "meta.ini").write_text("[General]\nrootFolder=true\n")
    _, staging, _, _ = _install(tmp_path, files={
        "bin/loader/cainelight.vtm": "2.4.1", "Unofficial_Patch/cfg/x.cfg": "c"})
    assert not (staging / ROOT).exists()
    assert (staging / NAME / "Unofficial_Patch" / "cfg" / "x.cfg").is_file()
    assert read_meta(staging / NAME / "meta.ini").root_folder


@pytest.mark.parametrize("files", [
    MIXED,
    {"Vampire.exe": "patched", "maps/a.bsp": "map"},
])
def test_a_root_folder_mod_with_data_folders_is_split_on_reinstall(
        tmp_path, quiet, files):
    """Kept whole, its data folders would deploy to the game root, where
    the game never reads them."""
    (tmp_path / "mods" / NAME).mkdir(parents=True)
    (tmp_path / "mods" / NAME / "meta.ini").write_text("[General]\nrootFolder=true\n")
    name, staging, _, logs = _install(tmp_path, files=files)
    assert name == NAME, logs
    assert read_meta(staging / ROOT / "meta.ini").root_folder
    assert not read_meta(staging / NAME / "meta.ini").root_folder
    data = next(k for k in files if not k.startswith(("bin/", "Vampire.exe")))
    assert (staging / NAME / data).is_file()
    assert not (staging / NAME / "bin").exists()
    assert not (staging / NAME / "Vampire.exe").exists()


def test_a_blocked_split_keeps_the_previous_version(tmp_path, quiet):
    # A "- Root" folder that isn't a Root Folder mod is in the way. Kept
    # whole, either half of the archive would deploy to the wrong place, so
    # the reinstall stops and the old mod is put back.
    (tmp_path / "mods" / NAME).mkdir(parents=True)
    (tmp_path / "mods" / NAME / "meta.ini").write_text("[General]\nrootFolder=true\n")
    (tmp_path / "mods" / NAME / "old.txt").write_text("1.0")
    (tmp_path / "mods" / ROOT).mkdir()
    (tmp_path / "mods" / ROOT / "mine.txt").write_text("user's")
    name, staging, _, logs = _install(tmp_path)
    assert name is None
    assert any("is in the way" in m for m in logs), logs
    assert sorted(c.name for c in (staging / NAME).iterdir()) == ["meta.ini", "old.txt"]
    assert read_meta(staging / NAME / "meta.ini").root_folder
    assert sorted(c.name for c in (staging / ROOT).iterdir()) == ["mine.txt"]


@pytest.mark.parametrize("extra", [{"LICENSE": "gpl", "NOTICE": "n"}, {}])
def test_a_split_mod_whose_archive_is_now_root_only_updates_its_root_folder(
        tmp_path, quiet, extra):
    """Installed before as "<mod>" + "<mod> - Root"; the new archive is only
    bin/ (with or without LICENSE/NOTICE), detected as root-only. Its "- Root"
    folder gets the new files instead of being left behind with stale ones."""
    _install(tmp_path)
    staging = tmp_path / "mods"
    (staging / ROOT / "bin" / "loader" / "old_only.vtm").write_text("stale")
    name, _, profile, logs = _install(tmp_path, {
        "bin/loader/cainelight.vtm": "2.5", **extra})
    assert name == NAME, logs
    assert (staging / ROOT / "bin" / "loader" / "cainelight.vtm").read_text() == "2.5"
    assert not (staging / ROOT / "bin" / "loader" / "old_only.vtm").exists()
    assert not (staging / NAME / "bin").exists()
    assert read_meta(staging / ROOT / "meta.ini").root_folder
    assert not read_meta(staging / NAME / "meta.ini").root_folder
    names = [e.name for e in read_modlist(profile / "modlist.txt")]
    assert names.index(ROOT) == names.index(NAME) + 1


@pytest.mark.parametrize("files", [
    {"bin/loader/cainelight.vtm": "2.5", "LICENSE": "gpl"},     # root-only now
    {**MIXED, "bin/loader/cainelight.vtm": "2.5"},               # still mixed
])
def test_a_failed_reinstall_puts_both_folders_back(tmp_path, quiet, monkeypatch, files):
    _install(tmp_path)
    staging = tmp_path / "mods"
    before = {p.relative_to(tmp_path): p.read_bytes()
              for p in staging.rglob("*") if p.is_file()}
    real_copy = mi._copy_file_list
    calls = []

    def failing_copy(file_list, src, dest, log_fn):
        calls.append(dest)
        if len(calls) == 2:                 # the "- Root" copy went in; "<mod>" fails
            raise OSError(28, "No space left on device")
        return real_copy(file_list, src, dest, log_fn)
    monkeypatch.setattr(mi, "_copy_file_list", failing_copy)
    with pytest.raises(OSError):
        _install(tmp_path, files)
    after = {p.relative_to(tmp_path): p.read_bytes()
             for p in staging.rglob("*") if p.is_file()}
    assert after == before
    assert not list(tmp_path.glob(".mosaic-replace-*"))


@pytest.mark.parametrize("which", [NAME, ROOT])
def test_a_folder_that_cant_be_moved_aside_is_never_deleted(tmp_path, quiet, monkeypatch, which):
    import os
    _install(tmp_path)
    staging = tmp_path / "mods"
    before = {p.relative_to(tmp_path): p.read_bytes()
              for p in staging.rglob("*") if p.is_file()}
    real_rename = os.rename

    def failing_rename(src, dst, *a, **kw):
        if os.path.basename(os.fspath(src)) == which:
            raise OSError(16, "Device or resource busy", os.fspath(src))
        return real_rename(src, dst, *a, **kw)
    monkeypatch.setattr(os, "rename", failing_rename)
    with pytest.raises(OSError, match="busy"):
        _install(tmp_path, {**MIXED, "bin/loader/cainelight.vtm": "2.5"})
    monkeypatch.undo()
    after = {p.relative_to(tmp_path): p.read_bytes()
             for p in staging.rglob("*") if p.is_file()}
    assert after == before
    assert not list(tmp_path.glob(".mosaic-replace-*"))
    assert not list(staging.glob(".mosaic-replace-*"))


def test_a_mod_that_cant_be_put_back_is_reported_with_its_backup_path(
        tmp_path, quiet, monkeypatch):
    """<mod> was moved aside, the "- Root" move fails, and moving <mod> back
    fails too: the error says where <mod> is kept, and it is still there."""
    import os
    _install(tmp_path)
    staging = tmp_path / "mods"
    real_rename = os.rename

    def failing_rename(src, dst, *a, **kw):
        s, d = os.fspath(src), os.fspath(dst)
        if os.path.basename(s) == ROOT:                       # can't park "- Root"
            raise OSError(16, "Device or resource busy", s)
        if os.path.basename(d) == NAME and "/old/" in s:       # can't restore
            raise OSError(5, "Input/output error", s)
        return real_rename(src, dst, *a, **kw)
    monkeypatch.setattr(os, "rename", failing_rename)
    with pytest.raises(OSError) as err:
        _install(tmp_path, {**MIXED, "bin/loader/cainelight.vtm": "2.5"})
    monkeypatch.undo()
    msg = str(err.value)
    assert "busy" in msg and f"couldn't put '{NAME}' back" in msg
    kept = [p for p in tmp_path.glob(f".mosaic-replace-*/old/{NAME}")]
    assert len(kept) == 1 and str(kept[0]) in msg
    assert (kept[0] / "materials" / "fx" / "light.vmt").read_text() == "vmt"
    assert (staging / ROOT / "bin" / "loader" / "cainelight.vtm").read_text() == "2.4.1"


def test_a_successful_reinstall_leaves_no_parked_folders(tmp_path, quiet):
    _install(tmp_path)
    _install(tmp_path, {"bin/loader/cainelight.vtm": "2.5"})
    assert not list(tmp_path.glob(".mosaic-replace-*"))
    assert not list((tmp_path / "mods").glob(".mosaic-replace-*"))


def test_a_root_only_archive_with_license_files_installs_whole(tmp_path, quiet):
    name, staging, _, logs = _install(tmp_path, {
        "bin/loader/a.vtm": "x", "LICENSE": "gpl", "NOTICE": "n"})
    assert name == NAME, logs
    assert (staging / NAME / "bin" / "loader" / "a.vtm").is_file()
    assert read_meta(staging / NAME / "meta.ini").root_folder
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


# -- loose Loader plugins (VTMB Cheat Menu 0.8: cheat_menu.vtm + .ini, loose) -------

LOOSE = {"cheat_menu.vtm": "0.8", "cheat_menu.ini": "ini"}


@pytest.mark.parametrize("root_folder", [False, True])
def test_loose_plugin_files_go_under_bin_loader(tmp_path, quiet, root_folder):
    # root_folder=True: an exported collection marks Root Folder mods
    # "dinput", so the re-install arrives already flagged root.
    name, staging, _, logs = _install(tmp_path, LOOSE, root_folder=root_folder)
    assert name == NAME, logs
    loader = staging / NAME / "bin" / "loader"
    assert (loader / "cheat_menu.vtm").read_text() == "0.8"
    assert (loader / "cheat_menu.ini").read_text() == "ini"
    assert sorted(c.name for c in (staging / NAME).iterdir()) == ["bin", "meta.ini"]
    assert read_meta(staging / NAME / "meta.ini").root_folder
    assert not (staging / ROOT).exists()


def test_a_flagged_root_mod_with_other_loose_files_stays_as_shipped(tmp_path, quiet):
    # A dinput-style root mod without a Loader plugin keeps its layout.
    _, staging, _, _ = _install(tmp_path, {"d3d9.dll": "x", "d3d9.ini": "y"},
                                root_folder=True)
    assert (staging / NAME / "d3d9.dll").is_file()
    assert not (staging / NAME / "bin").exists()


def test_a_flagged_root_mod_with_a_dll_beside_its_plugin_stays_as_shipped(tmp_path, quiet):
    # The .dll may belong in the game root: nothing is moved into bin/loader.
    _, staging, _, _ = _install(tmp_path, {"d3d9.dll": "x", "hook.vtm": "y"},
                                root_folder=True)
    assert (staging / NAME / "d3d9.dll").is_file()
    assert (staging / NAME / "hook.vtm").is_file()
    assert not (staging / NAME / "bin").exists()



def test_collection_split_sends_loose_dlls_to_the_root_folder(tmp_path, quiet, monkeypatch):
    # VTMB HD Overhaul: d3d9.dll / dxgi.dll beside materials/.
    monkeypatch.setattr(_VtmbGame, "mod_root_loose_file_exts", {".exe", ".dll"},
                        raising=False)
    name, staging, _, logs = _install(tmp_path, {
        "d3d9.dll": "x", "dxgi.dll": "y", "Readme.txt": "r",
        "materials/fx/light.vmt": "vmt"})
    assert name == NAME, logs
    assert (staging / ROOT / "d3d9.dll").is_file()
    assert (staging / ROOT / "dxgi.dll").is_file()
    assert (staging / NAME / "materials" / "fx" / "light.vmt").is_file()
    assert (staging / NAME / "Readme.txt").is_file()
    assert not (staging / NAME / "d3d9.dll").exists()


def test_a_root_companion_mod_is_never_split_again(tmp_path, quiet):
    # "<x> - Root" is itself the Root Folder half: no "<x> - Root - Root",
    # no stop over a folder that doesn't exist. A root-only archive updates it.
    name = ROOT
    staging = tmp_path / "mods"
    (staging / name).mkdir(parents=True)
    (staging / name / "meta.ini").write_text("[General]\nrootFolder=true\n")
    got, logs = _install_as(tmp_path, name, {
        "bin/loader/cainelight.vtm": "2.4.1", "Unofficial_Patch/cfg/x.cfg": "c"})
    assert got == name, logs
    assert not any("in the way" in m for m in logs), logs
    assert not (staging / (name + " - Root")).exists()
    assert (staging / name / "bin" / "loader" / "cainelight.vtm").is_file()
    assert read_meta(staging / name / "meta.ini").root_folder


def test_a_root_companion_given_a_mixed_archive_keeps_its_version(tmp_path, quiet):
    # Whole in "<x> - Root", materials/ would deploy to the game root.
    name = ROOT
    staging = tmp_path / "mods"
    (staging / name).mkdir(parents=True)
    (staging / name / "meta.ini").write_text("[General]\nrootFolder=true\n")
    (staging / name / "old.txt").write_text("1.0")
    got, logs = _install_as(tmp_path, name, MIXED)
    assert got is None
    assert any(f"Install it as '{NAME}' instead" in m for m in logs), logs
    assert sorted(c.name for c in (staging / name).iterdir()) == ["meta.ini", "old.txt"]
    assert not (staging / (name + " - Root")).exists()


def test_a_fresh_mixed_install_named_in_lowercase_still_splits(tmp_path, quiet):
    # Collections look folders up by exact name: "<x> - root" is a mod of
    # its own, split like any other (as before).
    name = NAME + " - root"
    got, logs = _install_as(tmp_path, name, MIXED)
    staging = tmp_path / "mods"
    assert got == name, logs
    assert (staging / name / "materials" / "fx" / "light.vmt").is_file()
    assert (staging / (name + " - Root") / "bin" / "loader" / "cainelight.vtm").is_file()


@pytest.mark.parametrize("files", [
    MIXED,
    {"Pack/" + k: v for k, v in MIXED.items()},     # inside a wrapper
    {"Outer/README.txt": "r",                       # a readme between wrappers
     **{"Outer/Pack/" + k: v for k, v in MIXED.items()}},
])
def test_a_root_companion_check_ignores_the_manifest_flag(tmp_path, quiet, files):
    # Marked a Root Folder mod ("dinput") by the manifest: still not given
    # the data folders.
    staging = tmp_path / "mods"
    (staging / ROOT).mkdir(parents=True)
    (staging / ROOT / "meta.ini").write_text("[General]\nrootFolder=true\n")
    (staging / ROOT / "old.txt").write_text("1.0")
    got, logs = _install_as(tmp_path, ROOT, files, root_folder=True)
    assert got is None
    assert any("Install it as" in m for m in logs), logs
    assert sorted(c.name for c in (staging / ROOT).iterdir()) == ["meta.ini", "old.txt"]


def _install_as(tmp_path, name, files, root_folder=False):
    profile = tmp_path / "profile"
    profile.mkdir(exist_ok=True)
    logs = []
    meta = NexusModMeta(mod_name=name, mod_id=1, file_id=2, version="2.4.1")
    meta.root_folder = root_folder
    got = mi.install_collection_archive(
        str(_archive(tmp_path, files)), _VtmbGame(tmp_path / "mods"), profile,
        log_fn=logs.append, preferred_name=name, prebuilt_meta=meta)
    return got, logs


@pytest.mark.parametrize("which", [NAME, ROOT])
@pytest.mark.parametrize("fails", [False, True])
def test_a_folder_another_install_made_meanwhile_is_not_touched(
        tmp_path, quiet, monkeypatch, which, fails):
    """A mod installed by hand while the collection's is being copied."""
    theirs = tmp_path / "mods" / which
    real_copy = mi._copy_file_list

    def copy(*a):
        real_copy(*a)
        theirs.mkdir(parents=True, exist_ok=True)
        (theirs / "theirs.txt").write_text("theirs")
        if fails:
            raise OSError(28, "No space left on device")
    monkeypatch.setattr(mi, "_copy_file_list", copy)
    with pytest.raises(OSError, match="No space left" if fails else "in the way"):
        _install(tmp_path)
    assert [p.relative_to(tmp_path / "mods").as_posix()
            for p in (tmp_path / "mods").rglob("*") if p.is_file()] == [f"{which}/theirs.txt"]
    assert not list(tmp_path.rglob(".mosaic-replace-*"))


@pytest.mark.parametrize("which", [NAME, ROOT])
def test_a_mod_updated_by_hand_meanwhile_is_kept(tmp_path, quiet, monkeypatch, which):
    """The user updates it while the collection's version is being copied."""
    _install(tmp_path)
    staging = tmp_path / "mods"
    before = {p.relative_to(staging): p.read_bytes()
              for p in staging.rglob("*") if p.is_file()}
    real_copy, by_hand = mi._copy_file_list, []

    def copy(*a):
        real_copy(*a)
        if not by_hand:
            swap = mi._make_swap_dir(staging)
            by_hand.append(swap)
            (swap / "new").mkdir()
            (swap / "new" / "mine.txt").write_text("mine")
            mi._swap_in_staged(staging / which, swap / "new", staging / which, swap)
    monkeypatch.setattr(mi, "_copy_file_list", copy)
    with pytest.raises(OSError, match="meanwhile"):
        _install(tmp_path, {**MIXED, "bin/loader/cainelight.vtm": "2.5"})
    after = {p.relative_to(staging): p.read_bytes()
             for p in staging.rglob("*") if p.is_file()}
    assert after == {**{k: v for k, v in before.items() if k.parts[0] != which},
                     Path(which, "mine.txt"): b"mine"}
    assert not list(tmp_path.rglob(".mosaic-replace-*"))
