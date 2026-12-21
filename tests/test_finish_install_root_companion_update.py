"""Updating a mod that a Wabbajack/MO2 Root Builder install split in two.

Wabbajack lists install VTMB Loader plugins as "<mod>" (meta.ini with the Nexus
modid/version) plus "<mod> - Root" (rootFolder=true, bin/loader/*.vtm). Real-
world trigger (v1.16.0, Fashionista - Steam 2.5.0): installing "CaineCam 1.7.x"
merged the bin/-rooted archive into "<mod>", tripped the top-level check, and
left the old .vtm active in "- Root". The archive belongs in "- Root"; the new
version belongs in "<mod>"'s meta.ini.
"""
from __future__ import annotations

import configparser
from pathlib import Path
from types import SimpleNamespace

import pytest

import Utils.mods.mod_install as mi
from Nexus.nexus_meta import NexusModMeta, read_meta

VTMB_DATA_DIRS = {"cfg", "cl_dlls", "dlg", "dlls", "maps", "materials", "media",
                  "models", "particles", "python", "resource", "scripts",
                  "sound", "textures", "vdata"}
NAME = "CaineWorld - Loading speedup"
ROOT = NAME + " - Root"
ARCHIVE = "CaineWorld 448 1.7.3 2026-11-28T16-59Z ADr08nWj.zip"


@pytest.fixture
def indexed(monkeypatch):
    """No-op the commit steps after meta.ini; record which folder got indexed."""
    calls = []
    monkeypatch.setattr(mi, "_update_indexes",
                        lambda game, prof, name, root, log: calls.append(name))
    for name in ("_add_to_modlist", "_add_plugins",
                 "_check_nexus_flags_after_install"):
        monkeypatch.setattr(mi, name, lambda *a, **k: None)
    return calls


def _no_prompt(*_a):
    raise AssertionError("the Set-Prefix prompt must not fire")


def _game(staging: Path):
    return SimpleNamespace(
        get_effective_mod_staging_path=lambda: staging,
        mod_required_top_level_folders=VTMB_DATA_DIRS,
        mod_auto_strip_until_required=True,
        mod_root_folder_signal_dirs={"bin"},
        mod_root_loose_file_dests={".vtm": "bin/loader"},
        mod_root_loose_file_exts={".exe", ".dll"},
        mod_root_loose_file_skip_names={"vampire.dll", "client.dll"},
        game_id="vampire_bloodlines",
    )


def _wabbajack_install(staging: Path) -> None:
    (staging / NAME).mkdir(parents=True)
    (staging / NAME / "meta.ini").write_text(
        "[General]\ngameName=vampirebloodlines\nmodid=448\nversion=1.2.1.0\n"
        "installationFile=CaineWorld 448 1.2.1.zip\nrepository=Nexus\n\n"
        "[Wabbajack]\nmodlist = Fashionista - Steam\nmodlistVersion = 2.5.0\n")
    loader = staging / ROOT / "bin" / "loader"
    loader.mkdir(parents=True)
    (staging / ROOT / "meta.ini").write_text(
        "[Wabbajack]\nmodlist = Fashionista - Steam\nmodlistVersion = 2.5.0\n\n"
        "[General]\nrootFolder = true\n")
    (loader / "caineworld.vtm").write_text("1.2.1")
    (loader / "caineworld_1_2_only.txt").write_text("stale")


def _prepared(tmp_path: Path, game, files: dict[str, str]):
    extract = tmp_path / "extract"
    for rel, text in files.items():
        (extract / rel).parent.mkdir(parents=True, exist_ok=True)
        (extract / rel).write_text(text)
    meta = NexusModMeta(mod_id=448, version="1.7.3.0", game_domain="vampirebloodlines")
    return mi.PreparedInstall(Path(ARCHIVE), game, tmp_path / "profile", NAME,
                              extract, extract, None, None, prebuilt_meta=meta,
                              on_need_prefix=_no_prompt)


@pytest.mark.parametrize("silent", [True, False])
def test_root_layout_update_goes_into_the_root_companion(tmp_path, indexed, silent):
    staging = tmp_path / "mods"
    _wabbajack_install(staging)
    p = _prepared(tmp_path, _game(staging), {
        "bin/loader/caineworld.vtm": "1.7.3",
        "bin/loader/CaineWorld-README.md": "readme",
    })
    on_exists = None if silent else (lambda name, conflict: "replace")

    assert mi.finish_install(p, None, log_fn=lambda _m: None,
                             on_exists=on_exists) == NAME

    loader = staging / ROOT / "bin" / "loader"
    assert (loader / "caineworld.vtm").read_text() == "1.7.3"
    assert (loader / "CaineWorld-README.md").is_file()
    assert not (loader / "caineworld_1_2_only.txt").exists()
    assert read_meta(staging / ROOT / "meta.ini").root_folder is True

    # The plain folder keeps its files and gets the new version; it is NOT
    # turned into a root-folder mod.
    plain = read_meta(staging / NAME / "meta.ini")
    assert plain.version == "1.7.3.0"
    assert plain.installation_file == ARCHIVE
    assert plain.mod_id == 448
    assert plain.root_folder is False
    assert sorted(c.name for c in (staging / NAME).iterdir()) == ["meta.ini"]
    cp = configparser.ConfigParser()
    cp.read(staging / NAME / "meta.ini")
    assert cp.get("Wabbajack", "modlist") == "Fashionista - Steam"

    assert indexed == [ROOT]
    assert not any(d.name.startswith(".mosaic-replace-") for d in tmp_path.iterdir())


def test_data_layout_update_leaves_the_root_companion_alone(tmp_path, indexed):
    staging = tmp_path / "mods"
    _wabbajack_install(staging)
    p = _prepared(tmp_path, _game(staging), {"python/caineworld.py": "data"})

    assert mi.finish_install(p, None, log_fn=lambda _m: None) == NAME

    assert (staging / NAME / "python" / "caineworld.py").is_file()
    loader = staging / ROOT / "bin" / "loader"
    assert (loader / "caineworld.vtm").read_text() == "1.2.1"
    assert indexed == [NAME]


def test_root_layout_without_a_companion_flags_the_mod_itself(tmp_path, indexed):
    staging = tmp_path / "mods"
    (staging / NAME).mkdir(parents=True)
    (staging / NAME / "meta.ini").write_text("[General]\nmodid=448\n")
    p = _prepared(tmp_path, _game(staging), {"bin/loader/caineworld.vtm": "1.7.3"})

    assert mi.finish_install(p, None, log_fn=lambda _m: None) == NAME

    assert (staging / NAME / "bin" / "loader" / "caineworld.vtm").is_file()
    assert read_meta(staging / NAME / "meta.ini").root_folder is True


# Real-world trigger: CainePad 1.9.1 wraps its Loader plugin in a version
# folder (CainePad-1.9.1-loader/bin/loader/...); the update stopped at the
# Set-Prefix prompt.
WRAPPED = {
    "CaineWorld-1.7.3-loader/bin/loader/caineworld.vtm": "1.7.3",
    "CaineWorld-1.7.3-loader/bin/loader/CaineWorld-README.md": "readme",
}


def test_wrapped_root_layout_update_goes_into_the_root_companion(tmp_path, indexed):
    staging = tmp_path / "mods"
    _wabbajack_install(staging)
    p = _prepared(tmp_path, _game(staging), WRAPPED)

    assert mi.finish_install(p, None, log_fn=lambda _m: None,
                             on_exists=lambda name, conflict: "replace") == NAME

    assert sorted(c.name for c in (staging / ROOT).iterdir()) == ["bin", "meta.ini"]
    loader = staging / ROOT / "bin" / "loader"
    assert (loader / "caineworld.vtm").read_text() == "1.7.3"
    assert (loader / "CaineWorld-README.md").is_file()
    assert not (loader / "caineworld_1_2_only.txt").exists()
    assert read_meta(staging / NAME / "meta.ini").version == "1.7.3.0"
    assert sorted(c.name for c in (staging / NAME).iterdir()) == ["meta.ini"]
    assert indexed == [ROOT]


def test_wrapped_root_layout_fresh_install_is_a_root_folder_mod(tmp_path, indexed):
    staging = tmp_path / "mods"
    staging.mkdir()
    p = _prepared(tmp_path, _game(staging), WRAPPED)

    assert mi.finish_install(p, None, log_fn=lambda _m: None) == NAME

    assert sorted(c.name for c in (staging / NAME).iterdir()) == ["bin", "meta.ini"]
    assert (staging / NAME / "bin" / "loader" / "caineworld.vtm").read_text() == "1.7.3"
    assert read_meta(staging / NAME / "meta.ini").root_folder is True
    assert not (staging / ROOT).exists()


# Real-world trigger: VTMB Cheat Menu 0.8 ships just cheat_menu.vtm and
# cheat_menu.ini, loose. Both went into "<mod>"; deploy routed the .vtm to
# Bin/loader but left the .ini in the -game folder, so the user had to move
# them into "<mod> - Root" by hand.
LOOSE = {"caineworld.vtm": "1.7.3", "caineworld.ini": "ini"}


def test_loose_plugin_update_goes_into_the_root_companion(tmp_path, indexed):
    staging = tmp_path / "mods"
    _wabbajack_install(staging)
    p = _prepared(tmp_path, _game(staging), LOOSE)

    assert mi.finish_install(p, None, log_fn=lambda _m: None,
                             on_exists=lambda name, conflict: "replace") == NAME

    loader = staging / ROOT / "bin" / "loader"
    assert (loader / "caineworld.vtm").read_text() == "1.7.3"
    assert (loader / "caineworld.ini").read_text() == "ini"
    assert not (loader / "caineworld_1_2_only.txt").exists()
    assert sorted(c.name for c in (staging / ROOT).iterdir()) == ["bin", "meta.ini"]
    assert read_meta(staging / NAME / "meta.ini").version == "1.7.3.0"
    assert sorted(c.name for c in (staging / NAME).iterdir()) == ["meta.ini"]
    assert indexed == [ROOT]


def test_loose_plugin_fresh_install_is_a_root_folder_mod(tmp_path, indexed):
    staging = tmp_path / "mods"
    staging.mkdir()
    p = _prepared(tmp_path, _game(staging),
                  {f"CaineWorld-1.7.3/{k}": v for k, v in LOOSE.items()})

    assert mi.finish_install(p, None, log_fn=lambda _m: None) == NAME

    loader = staging / NAME / "bin" / "loader"
    assert (loader / "caineworld.vtm").read_text() == "1.7.3"
    assert (loader / "caineworld.ini").is_file()
    assert sorted(c.name for c in (staging / NAME).iterdir()) == ["bin", "meta.ini"]
    assert read_meta(staging / NAME / "meta.ini").root_folder is True


def test_loose_plugin_flagged_root_still_goes_under_bin_loader(tmp_path, indexed):
    # The meta already says rootFolder (e.g. from a collection manifest).
    staging = tmp_path / "mods"
    staging.mkdir()
    p = _prepared(tmp_path, _game(staging), LOOSE)
    p.prebuilt_meta.root_folder = True

    assert mi.finish_install(p, None, log_fn=lambda _m: None) == NAME

    assert (staging / NAME / "bin" / "loader" / "caineworld.vtm").is_file()
    assert (staging / NAME / "bin" / "loader" / "caineworld.ini").is_file()
    assert not (staging / NAME / "caineworld.vtm").exists()


# Real-world shape: VTMB overhauls (Camarilla Edition, Clan Quest UPgraded...)
# ship a patched Vampire.exe and Loader.exe beside maps/ and Bin/; the HD
# Overhaul ships d3d9.dll and dxgi.dll beside materials/. Only bin/ went to
# "- Root", so an update put the exe and DLLs into the -game folder.
OVERHAUL = {
    "Vampire.exe": "patched", "Loader.exe": "loader", "d3d9.dll": "dxvk",
    "Bin/engine.dll": "engine", "Loader.txt": "readme",
    "maps/a.bsp": "map", "dlls/vampire.dll": "game dll",
}


def test_mixed_update_sends_loose_exes_and_dlls_to_the_root_companion(tmp_path, indexed):
    staging = tmp_path / "mods"
    _wabbajack_install(staging)
    p = _prepared(tmp_path, _game(staging), OVERHAUL)

    assert mi.finish_install(p, None, log_fn=lambda _m: None,
                             on_exists=lambda name, conflict: "replace") == NAME

    root = staging / ROOT
    assert (root / "Vampire.exe").read_text() == "patched"
    assert (root / "Loader.exe").is_file()
    assert (root / "d3d9.dll").is_file()
    assert (root / "Bin" / "engine.dll").is_file()
    plain = staging / NAME
    assert (plain / "maps" / "a.bsp").is_file()
    assert (plain / "dlls" / "vampire.dll").is_file()     # the game's own DLL folder
    assert (plain / "Loader.txt").is_file()
    assert not (plain / "Vampire.exe").exists()
    assert not (plain / "d3d9.dll").exists()


def test_exe_and_bin_alone_install_as_a_root_folder_mod(tmp_path, indexed):
    # ATM crash fix minus its data part: Vampire.exe + Bin/engine.dll.
    staging = tmp_path / "mods"
    staging.mkdir()
    p = _prepared(tmp_path, _game(staging),
                  {"Vampire.exe": "patched", "Bin/engine.dll": "engine"})

    assert mi.finish_install(p, None, log_fn=lambda _m: None) == NAME

    assert (staging / NAME / "Vampire.exe").is_file()
    assert (staging / NAME / "Bin" / "engine.dll").is_file()
    assert read_meta(staging / NAME / "meta.ini").root_folder is True


def test_root_files_survive_the_auto_strip_of_a_wrapped_data_folder(tmp_path, indexed):
    # Vampire.exe + Bin/ at the top, the data one folder down: stripping
    # "Overhaul/" to expose maps/ used to drop the exes and flatten Bin/.
    staging = tmp_path / "mods"
    staging.mkdir()
    p = _prepared(tmp_path, _game(staging), {
        "Vampire.exe": "patched", "Loader.exe": "loader",
        "Bin/engine.dll": "engine", "Overhaul/maps/a.bsp": "map",
        "Overhaul/materials/x.vmt": "vmt"})

    assert mi.finish_install(p, None, log_fn=lambda _m: None) == NAME

    root = staging / ROOT
    assert (root / "Vampire.exe").read_text() == "patched"
    assert (root / "Loader.exe").is_file()
    assert (root / "Bin" / "engine.dll").is_file()
    plain = staging / NAME
    assert (plain / "maps" / "a.bsp").is_file()
    assert (plain / "materials" / "x.vmt").is_file()
    assert not (plain / "engine.dll").exists()
    assert not (plain / "Overhaul").exists()


def test_stage_file_list_keeps_root_files_out_of_the_strip(tmp_path):
    for rel in ("Vampire.exe", "Bin/engine.dll", "Overhaul/maps/a.bsp"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x")
    files = mi.stage_file_list(_game(tmp_path / "unused"), str(tmp_path),
                               on_need_prefix=_no_prompt)
    assert sorted(d for _s, d, _f in files) == [
        "Bin/engine.dll", "Vampire.exe", "maps/a.bsp"]


def test_root_files_survive_a_shared_outer_wrapper(tmp_path, indexed):
    # Everything under "Pack/": the root files sit one level down.
    staging = tmp_path / "mods"
    staging.mkdir()
    p = _prepared(tmp_path, _game(staging), {
        "Pack/Vampire.exe": "patched", "Pack/Bin/engine.dll": "engine",
        "Pack/Overhaul/maps/a.bsp": "map", "Pack/readme.txt": "r"})

    assert mi.finish_install(p, None, log_fn=lambda _m: None) == NAME

    assert (staging / ROOT / "Vampire.exe").read_text() == "patched"
    assert (staging / ROOT / "Bin" / "engine.dll").is_file()
    assert (staging / NAME / "maps" / "a.bsp").is_file()
    assert not (staging / NAME / "engine.dll").exists()


def test_root_files_survive_a_wrapper_with_a_readme_beside_it(tmp_path, indexed):
    # The readme sits next to "Pack/", not in it: Pack/ is still the wrapper.
    staging = tmp_path / "mods"
    staging.mkdir()
    p = _prepared(tmp_path, _game(staging), {
        "readme.txt": "r", "Pack/Vampire.exe": "patched",
        "Pack/Bin/engine.dll": "engine", "Pack/Overhaul/maps/a.bsp": "map"})

    assert mi.finish_install(p, None, log_fn=lambda _m: None) == NAME

    assert (staging / ROOT / "Vampire.exe").read_text() == "patched"
    assert (staging / ROOT / "Bin" / "engine.dll").is_file()
    assert (staging / NAME / "maps" / "a.bsp").is_file()
    assert not (staging / NAME / "engine.dll").exists()
    assert (staging / NAME / "readme.txt").read_text() == "r"


@pytest.mark.parametrize("dll", ["vampire.dll", "Client.dll"])
def test_a_loose_game_dll_is_not_a_root_folder_mod(tmp_path, indexed, dll):
    # A patch shipping the -game folder's own DLL loose: in the game root it
    # would be ignored, so the user is asked where it goes.
    staging = tmp_path / "mods"
    staging.mkdir()
    p = _prepared(tmp_path, _game(staging), {dll: "patched", "readme.txt": "r"})
    asked = []
    p.on_need_prefix = lambda *a: asked.append(a) or "dlls"

    assert mi.finish_install(p, None, log_fn=lambda _m: None) == NAME

    assert asked
    assert (staging / NAME / "dlls" / dll).read_text() == "patched"
    assert not (staging / ROOT).exists()
    assert read_meta(staging / NAME / "meta.ini").root_folder is False


def test_a_proxy_dll_still_is_a_root_folder_mod(tmp_path, indexed):
    staging = tmp_path / "mods"
    staging.mkdir()
    p = _prepared(tmp_path, _game(staging), {"d3d9.dll": "proxy", "readme.txt": "r"})

    assert mi.finish_install(p, None, log_fn=lambda _m: None) == NAME

    assert (staging / NAME / "d3d9.dll").is_file()
    assert read_meta(staging / NAME / "meta.ini").root_folder is True


def test_stage_file_list_handles_an_archive_without_files(tmp_path):
    # Used to raise IndexError in the wrapper scan, and before that to open
    # the Set-Prefix prompt: nothing to stage, nothing to ask about.
    (tmp_path / "empty" / "folder").mkdir(parents=True)
    assert mi.stage_file_list(_game(tmp_path / "unused"), str(tmp_path / "empty"),
                              on_need_prefix=_no_prompt) == []


def test_a_loose_game_dll_beside_a_wrapped_data_folder_is_not_dropped(tmp_path):
    # Stripping "Overhaul/" to expose maps/ would discard vampire.dll; the
    # strip is refused and the user is asked instead.
    for rel in ("vampire.dll", "Overhaul/maps/a.bsp"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x")
    asked = []
    files = mi.stage_file_list(_game(tmp_path / "unused"), str(tmp_path),
                               on_need_prefix=lambda *a: asked.append(a) or "")
    assert asked
    assert sorted(d for _s, d, _f in files) == ["Overhaul/maps/a.bsp", "vampire.dll"]


def test_reinstall_drops_a_root_flag_that_no_longer_fits(tmp_path, indexed):
    # An earlier version installed a loose vampire.dll as a Root Folder mod;
    # reinstalled and mapped to dlls/, it is a plain data mod again.
    staging = tmp_path / "mods"
    (staging / NAME).mkdir(parents=True)
    (staging / NAME / "vampire.dll").write_text("old")
    (staging / NAME / "meta.ini").write_text("[General]\nrootFolder=true\n")
    p = _prepared(tmp_path, _game(staging), {"vampire.dll": "new", "readme.txt": "r"})
    p.on_need_prefix = lambda *a: "dlls"

    assert mi.finish_install(p, None, log_fn=lambda _m: None,
                             on_exists=lambda name, conflict: "replace") == NAME

    assert (staging / NAME / "dlls" / "vampire.dll").read_text() == "new"
    assert read_meta(staging / NAME / "meta.ini").root_folder is False


def test_reinstall_keeps_a_root_flag_on_a_non_data_layout(tmp_path, indexed):
    # The user's own Root Folder toggle on a mod of loose files stays.
    staging = tmp_path / "mods"
    (staging / NAME).mkdir(parents=True)
    (staging / NAME / "tool.cfg").write_text("old")
    (staging / NAME / "meta.ini").write_text("[General]\nrootFolder=true\n")
    p = _prepared(tmp_path, _game(staging), {"tool.cfg": "new"})
    p.on_need_prefix = lambda *a: ""

    assert mi.finish_install(p, None, log_fn=lambda _m: None,
                             on_exists=lambda name, conflict: "replace") == NAME

    assert read_meta(staging / NAME / "meta.ini").root_folder is True


def test_root_exts_need_root_signal_dirs(tmp_path):
    # Without signal dirs nothing routes the files to the game root, so they
    # are not held out of the data layout either.
    for rel in ("Pack/Tool.exe", "Pack/Data/x.txt"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x")
    game = SimpleNamespace(mod_root_loose_file_exts={".exe"})
    assert not mi._game_root_exts(game)
    files = mi.stage_file_list(game, str(tmp_path), on_need_prefix=_no_prompt)
    assert sorted(d for _s, d, _f in files) == ["Pack/Data/x.txt", "Pack/Tool.exe"]


def test_shared_wrappers_are_left_alone_without_root_exts(tmp_path):
    # A Bannerlord-style Module/bin/ is the module's own folder.
    for rel in ("MyModule/SubModule.xml", "MyModule/bin/Win64/x.dll"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x")
    game = SimpleNamespace(mod_root_folder_signal_dirs={"bin"})
    files = mi.stage_file_list(game, str(tmp_path), on_need_prefix=_no_prompt)
    assert sorted(d for _s, d, _f in files) == [
        "MyModule/SubModule.xml", "MyModule/bin/Win64/x.dll"]


@pytest.mark.parametrize("files", [
    ("dlls/vampire.dll", "dlls/extra/x.txt"),        # the game's own DLL folder
    ("Pack/dlls/vampire.dll", "Pack/dlls/extra/x.txt"),
])
def test_a_data_folder_is_never_unwrapped(tmp_path, files):
    for rel in files:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x")
    staged = mi.stage_file_list(_game(tmp_path / "unused"), str(tmp_path),
                                on_need_prefix=_no_prompt)
    assert sorted(d for _s, d, _f in staged) == [
        "dlls/extra/x.txt", "dlls/vampire.dll"]
    _data, root = mi._split_root_files(staged, {"bin"}, {".exe", ".dll"})
    assert root == []


def test_shared_wrapper_depth():
    files = [(p, p, False) for p in ("A/B/x", "A/B/C/y", "a/b/z")]
    assert mi._shared_wrapper_depth(files) == 2
    assert mi._shared_wrapper_depth([("x", "x", False), ("A/y", "A/y", False)]) == 0


def test_companion_needs_the_root_folder_flag(tmp_path):
    (tmp_path / ROOT).mkdir()
    (tmp_path / ROOT / "meta.ini").write_text("[General]\nmodid=1\n")
    assert mi._root_companion_folder(tmp_path, NAME) is None
    (tmp_path / ROOT / "meta.ini").write_text("[General]\nrootFolder = true\n")
    assert mi._root_companion_folder(tmp_path, NAME) == tmp_path / ROOT


def test_root_install_skips_the_data_layout_prompt(tmp_path):
    (tmp_path / "bin" / "loader").mkdir(parents=True)
    (tmp_path / "bin" / "loader" / "x.vtm").write_text("x")
    game = SimpleNamespace(mod_required_top_level_folders=VTMB_DATA_DIRS)
    files = mi.stage_file_list(game, str(tmp_path), is_root_install=True,
                               on_need_prefix=_no_prompt)
    assert [d for _s, d, _f in files] == ["bin/loader/x.vtm"]


# ---- mixed archives: root signal dirs next to data folders -----------------
# Real-world trigger: CaineLight 2.4.1 ships bin/loader/cainelight.vtm next to
# materials/ and shaders/. The whole archive went into "<mod>", so the old
# .vtm in "<mod> - Root" stayed the deployed one.

MIXED = {
    "bin/loader/caineworld.vtm": "1.7.3",
    "bin/loader/CaineWorld-README.md": "readme",
    "materials/new.vmt": "vmt",
    "shaders/new.fxc": "fxc",
}


def test_mixed_update_splits_between_mod_and_root_companion(tmp_path, indexed):
    staging = tmp_path / "mods"
    _wabbajack_install(staging)
    (staging / NAME / "materials").mkdir()
    (staging / NAME / "materials" / "old_only.vmt").write_text("stale")
    p = _prepared(tmp_path, _game(staging), MIXED)

    assert mi.finish_install(p, None, log_fn=lambda _m: None,
                             on_exists=lambda name, conflict: "replace") == NAME

    plain = staging / NAME
    assert (plain / "materials" / "new.vmt").is_file()
    assert (plain / "shaders" / "new.fxc").is_file()
    assert not (plain / "materials" / "old_only.vmt").exists()
    assert not (plain / "bin").exists()
    meta = read_meta(plain / "meta.ini")
    assert meta.version == "1.7.3.0"
    assert meta.root_folder is False

    loader = staging / ROOT / "bin" / "loader"
    assert (loader / "caineworld.vtm").read_text() == "1.7.3"
    assert (loader / "CaineWorld-README.md").is_file()
    assert not (loader / "caineworld_1_2_only.txt").exists()
    assert read_meta(staging / ROOT / "meta.ini").root_folder is True

    assert indexed == [NAME, ROOT]
    assert not any(d.name.startswith(".mosaic-replace-") for d in tmp_path.iterdir())


def _modlist_writes(monkeypatch, profile: Path, enabled: bool = True):
    """_add_to_modlist without the UI config: a new mod goes on top, a
    replaced one keeps its place."""
    from Utils.mods.modlist import ensure_mod_preserving_position, prepend_mod
    profile.mkdir(parents=True, exist_ok=True)

    def add(prof, name, log, preserve_position=False):
        add_fn = ensure_mod_preserving_position if preserve_position else prepend_mod
        add_fn(prof / "modlist.txt", name, enabled=enabled, preserve_existing_state=True)

    monkeypatch.setattr(mi, "_add_to_modlist", add)
    return profile / "modlist.txt"


@pytest.mark.parametrize("enabled", [True, False])
def test_fresh_mixed_install_creates_the_root_companion(tmp_path, indexed,
                                                        monkeypatch, enabled):
    staging = tmp_path / "mods"
    staging.mkdir()
    modlist = _modlist_writes(monkeypatch, tmp_path / "profile", enabled)
    modlist.write_text("+Other Mod\n")
    p = _prepared(tmp_path, _game(staging), MIXED)

    assert mi.finish_install(p, None, log_fn=lambda _m: None) == NAME

    assert (staging / NAME / "materials" / "new.vmt").is_file()
    assert (staging / NAME / "shaders" / "new.fxc").is_file()
    assert not (staging / NAME / "bin").exists()
    assert read_meta(staging / NAME / "meta.ini").root_folder is False

    loader = staging / ROOT / "bin" / "loader"
    assert (loader / "caineworld.vtm").read_text() == "1.7.3"
    assert (loader / "CaineWorld-README.md").is_file()
    root_meta = read_meta(staging / ROOT / "meta.ini")
    assert root_meta.root_folder is True
    assert not root_meta.mod_id  # the Nexus id stays on "<mod>" only

    sign = "+" if enabled else "-"
    assert modlist.read_text().splitlines() == [
        f"{sign}{NAME}", f"{sign}{ROOT}", "+Other Mod"]
    assert indexed == [NAME, ROOT]
    assert not any(d.name.startswith(".mosaic-replace-") for d in tmp_path.iterdir())


def test_replacing_a_single_mixed_mod_splits_it(tmp_path, indexed, monkeypatch):
    """A mod installed whole before this fix gets its "- Root" folder on its
    next update; the bin/ files moving there don't count as lost."""
    staging = tmp_path / "mods"
    loader = staging / NAME / "bin" / "loader"
    loader.mkdir(parents=True)
    (staging / NAME / "meta.ini").write_text(
        "[General]\nmodid=448\n\n[Wabbajack]\nmodlist = Fashionista - Steam\n")
    (loader / "caineworld.vtm").write_text("1.2.1")
    (staging / NAME / "materials").mkdir()
    (staging / NAME / "materials" / "new.vmt").write_text("old")
    modlist = _modlist_writes(monkeypatch, tmp_path / "profile")
    modlist.write_text(f"+Other Mod\n+{NAME}\n")
    p = _prepared(tmp_path, _game(staging), MIXED)
    asked = []
    p.on_files_dropped = lambda n, f: asked.append(f) or "cancel"

    assert mi.finish_install(p, None, log_fn=lambda _m: None,
                             on_exists=lambda name, conflict: "replace") == NAME

    assert asked == []
    assert not (staging / NAME / "bin").exists()
    assert (staging / ROOT / "bin" / "loader" / "caineworld.vtm").read_text() == "1.7.3"
    assert modlist.read_text().splitlines() == ["+Other Mod", f"+{NAME}", f"+{ROOT}"]


def test_a_same_named_folder_that_isnt_a_root_mod_blocks_the_split(tmp_path, indexed):
    staging = tmp_path / "mods"
    (staging / ROOT).mkdir(parents=True)
    (staging / ROOT / "meta.ini").write_text("[General]\nmodid=1\n")
    p = _prepared(tmp_path, _game(staging), MIXED)

    assert mi.finish_install(p, None, log_fn=lambda _m: None) == NAME

    assert (staging / NAME / "bin" / "loader" / "caineworld.vtm").is_file()
    assert sorted(c.name for c in (staging / ROOT).iterdir()) == ["meta.ini"]
    assert indexed == [NAME]


def test_split_root_files_matches_the_top_folder_case_insensitively():
    files = [("a", "Bin\\loader\\x.vtm", False), ("b", "binder/y.txt", False),
             ("c", "materials/bin/z.vmt", False), ("d", "BIN", True)]
    data, root = mi._split_root_files(files, {"bin"})
    assert [e[0] for e in root] == ["a", "d"]
    assert [e[0] for e in data] == ["b", "c"]


def test_insert_mod_after_places_it_below_the_anchor(tmp_path):
    from Utils.mods.modlist import insert_mod_after
    ml = tmp_path / "modlist.txt"
    ml.write_text("+A\n-B\n+C\n")
    insert_mod_after(ml, "B - Root", "b")
    assert ml.read_text().splitlines() == ["+A", "-B", "-B - Root", "+C"]
    insert_mod_after(ml, "b - root", "A")  # already listed: left alone
    assert ml.read_text().splitlines() == ["+A", "-B", "-B - Root", "+C"]
    insert_mod_after(ml, "D - Root", "D")  # anchor missing: on top
    assert ml.read_text().splitlines()[0] == "+D - Root"


def test_update_stops_when_a_folder_blocks_the_split(tmp_path, indexed):
    # A Root Folder mod replaced by Vampire.exe + maps/, with "<mod> - Root"
    # taken by a folder that isn't a Root Folder mod: kept whole, maps/ would
    # deploy to the game root; split into "<mod>", Vampire.exe would deploy
    # to the -game folder. Nothing changes.
    staging = tmp_path / "mods"
    (staging / NAME).mkdir(parents=True)
    (staging / NAME / "meta.ini").write_text("[General]\nrootFolder=true\n")
    (staging / NAME / "old.txt").write_text("1.0")
    (staging / ROOT).mkdir()
    (staging / ROOT / "mine.txt").write_text("user's")
    p = _prepared(tmp_path, _game(staging),
                  {"Vampire.exe": "patched", "maps/a.bsp": "map"})
    logs = []

    assert mi.finish_install(p, None, log_fn=logs.append,
                             on_exists=lambda name, conflict: "replace") is None

    assert any("is in the way" in m for m in logs), logs
    assert sorted(c.name for c in (staging / NAME).iterdir()) == ["meta.ini", "old.txt"]
    assert sorted(c.name for c in (staging / ROOT).iterdir()) == ["mine.txt"]
    assert not any(d.name.startswith(".mosaic-replace-") for d in tmp_path.iterdir())
    assert not any(d.name.startswith(".mosaic-replace-") for d in staging.iterdir())


def test_a_root_companion_given_a_mixed_archive_keeps_its_version(tmp_path, indexed):
    # Reinstalling "<mod> - Root" from the whole mixed archive: maps/ would
    # deploy to the game root, so it stops and names the mod to install as.
    staging = tmp_path / "mods"
    (staging / ROOT).mkdir(parents=True)
    (staging / ROOT / "meta.ini").write_text("[General]\nrootFolder=true\n")
    (staging / ROOT / "old.txt").write_text("1.0")
    p = _prepared(tmp_path, _game(staging),
                  {"Vampire.exe": "patched", "maps/a.bsp": "map"})
    p.mod_name = ROOT
    logs = []

    assert mi.finish_install(p, None, log_fn=logs.append,
                             on_exists=lambda name, conflict: "replace") is None

    assert any(f"Install it as '{NAME}' instead" in m for m in logs), logs
    assert sorted(c.name for c in (staging / ROOT).iterdir()) == ["meta.ini", "old.txt"]


@pytest.mark.parametrize("name,flagged", [(NAME + " - root", False), (ROOT, True)])
def test_a_root_companion_check_ignores_case_and_the_prebuilt_flag(
        tmp_path, indexed, name, flagged):
    staging = tmp_path / "mods"
    (staging / ROOT).mkdir(parents=True)
    (staging / ROOT / "meta.ini").write_text("[General]\nrootFolder=true\n")
    (staging / ROOT / "old.txt").write_text("1.0")
    p = _prepared(tmp_path, _game(staging),
                  {"Vampire.exe": "patched", "maps/a.bsp": "map"})
    p.mod_name = name
    p.prebuilt_meta.root_folder = flagged
    logs = []

    assert mi.finish_install(p, None, log_fn=logs.append,
                             on_exists=lambda n, conflict: "replace") is None

    assert any("Install it as" in m for m in logs), logs
    assert sorted(c.name for c in (staging / ROOT).iterdir()) == ["meta.ini", "old.txt"]


def test_root_files_survive_a_readme_between_wrappers(tmp_path, indexed):
    staging = tmp_path / "mods"
    staging.mkdir()
    p = _prepared(tmp_path, _game(staging), {
        "Outer/README.txt": "r", "Outer/Pack/Vampire.exe": "patched",
        "Outer/Pack/Bin/engine.dll": "engine",
        "Outer/Pack/Overhaul/maps/a.bsp": "map"})

    assert mi.finish_install(p, None, log_fn=lambda _m: None) == NAME

    assert (staging / ROOT / "Vampire.exe").read_text() == "patched"
    assert (staging / ROOT / "Bin" / "engine.dll").is_file()
    assert (staging / NAME / "maps" / "a.bsp").is_file()
    assert (staging / NAME / "README.txt").read_text() == "r"


def test_held_readmes_never_take_a_folder_name():
    others = [("a", "Outer_LICENSE/asset.dat", False), ("b", "maps/a.bsp", False)]
    got = mi._free_names([("c", "Outer_LICENSE", False), ("d", "maps", False)], others)
    assert [d for _s, d, _f in got] == ["Outer_LICENSE (2)", "maps (2)"]


def test_unwrapping_keeps_readmes_whose_names_collide():
    files = [(f, f, False) for f in (
        "LICENSE.txt", "Outer/LICENSE.txt", "Outer/Pack/LICENSE.txt",
        "Outer/Pack/Vampire.exe")]
    got = [d for _s, d, _f in mi._unwrap_level(files, 2)]
    assert len({d.lower() for d in got}) == 4
    assert got[2] == "LICENSE.txt"          # the payload's own keeps its name
    assert got[3] == "Vampire.exe"


def test_root_files_survive_colliding_licences_between_wrappers(tmp_path, indexed):
    staging = tmp_path / "mods"
    staging.mkdir()
    p = _prepared(tmp_path, _game(staging), {
        "Outer/LICENSE.txt": "outer", "Outer/Pack/LICENSE.txt": "pack",
        "Outer/Pack/Vampire.exe": "patched",
        "Outer/Pack/Overhaul/maps/a.bsp": "map"})

    assert mi.finish_install(p, None, log_fn=lambda _m: None) == NAME

    assert (staging / ROOT / "Vampire.exe").read_text() == "patched"
    texts = sorted(f.read_text() for f in (staging / NAME).iterdir()
                   if f.is_file() and f.name != "meta.ini")
    assert texts == ["outer", "pack"]


@pytest.mark.parametrize("outer", ["Outer", "Mod.v1"])
@pytest.mark.parametrize("lic", ["LICENSE", "LICENSE.pdf"])
def test_renamed_licences_survive_the_strip(tmp_path, indexed, lic, outer):
    # Renamed on a clash ("Outer_LICENSE"; "Mod.v1/" gives "Mod_v1_LICENSE"),
    # a licence must still count as paperwork, or the auto-strip after the
    # unwrap drops it.
    staging = tmp_path / "mods"
    staging.mkdir()
    p = _prepared(tmp_path, _game(staging), {
        f"{outer}/{lic}": "outer", f"{outer}/Pack/{lic}": "pack",
        f"{outer}/Pack/Vampire.exe": "patched",
        f"{outer}/Pack/Overhaul/maps/a.bsp": "map",
        # Exposed by the auto-strip under the name the outer licence gets.
        f"{outer}/Pack/Overhaul/{outer.replace('.', '_')}_{lic}": "data"})

    assert mi.finish_install(p, None, log_fn=lambda _m: None) == NAME

    assert (staging / ROOT / "Vampire.exe").read_text() == "patched"
    assert (staging / NAME / "maps" / "a.bsp").is_file()
    texts = sorted(f.read_text() for f in (staging / NAME).iterdir()
                   if f.is_file() and f.name != "meta.ini")
    assert texts == ["data", "outer", "pack"]


def test_a_renamed_licence_never_replaces_a_payload_folder(tmp_path, indexed):
    # The auto-strip exposes a folder under the name the outer licence gets.
    staging = tmp_path / "mods"
    staging.mkdir()
    p = _prepared(tmp_path, _game(staging), {
        "Mod.v1/LICENSE": "outer", "Mod.v1/Pack/LICENSE": "pack",
        "Mod.v1/Pack/Vampire.exe": "patched",
        "Mod.v1/Pack/Overhaul/maps/a.bsp": "map",
        "Mod.v1/Pack/Overhaul/Mod_v1_LICENSE/asset.dat": "asset"})

    assert mi.finish_install(p, None, log_fn=lambda _m: None) == NAME

    plain = staging / NAME
    assert (plain / "Mod_v1_LICENSE" / "asset.dat").read_text() == "asset"
    texts = sorted(f.read_text() for f in plain.iterdir()
                   if f.is_file() and f.name != "meta.ini")
    assert texts == ["outer", "pack"]


def test_renamed_readmes_fit_a_file_name():
    long = "W" * 120
    files = [(f, f, False) for f in (
        f"{long}/LICENSE.pdf", f"{long}/{long}/LICENSE.pdf",
        f"{long}/{long}/Vampire.exe")]
    got = [d for _s, d, _f in mi._unwrap_level(files, 2)]
    assert got[1] == "LICENSE.pdf"
    assert all(len(d.encode()) <= 255 for d in got)
    assert got[0].endswith("_LICENSE.pdf")
    assert mi._is_incidental_loose_file(got[0])
    full = "L" * 251 + ".txt"
    freed = mi._free_names([("a", full, False)], [("b", full, False)])
    assert len(freed[0][1].encode()) <= 255 and freed[0][1].endswith(" (2).txt")


def test_renamed_readmes_handle_names_that_arent_utf8():
    odd = b"Pack\xff".decode("utf-8", "surrogateescape")
    files = [(f, f, False) for f in (
        f"{odd}/LICENSE", f"{odd}/{odd}/LICENSE", f"{odd}/{odd}/Vampire.exe")]
    got = [d for _s, d, _f in mi._unwrap_level(files, 2)]
    assert got[1] == "LICENSE" and got[0].endswith("_LICENSE")
    freed = mi._free_names([("a", got[0], False)], [("b", got[0], False)])
    assert freed[0][1].endswith(" (2)")


def _snapshot(folder: Path) -> dict:
    return {f.relative_to(folder).as_posix(): f.read_bytes()
            for f in sorted(folder.rglob("*")) if f.is_file()}


def _refuse(monkeypatch, refuses):
    """os.rename (shutil.move uses it too) that fails where refuses(src, dst)."""
    import os
    real = os.rename

    def rename(src, dst, *a, **kw):
        if refuses(Path(src), Path(dst)):
            raise PermissionError(13, "Permission denied", str(src))
        return real(src, dst, *a, **kw)
    monkeypatch.setattr(os, "rename", rename)
    real_move = mi.shutil.move

    def move(src, dst, *a, **kw):       # else it copies when the rename fails
        if refuses(Path(src), Path(dst)):
            raise PermissionError(13, "Permission denied", str(src))
        return real_move(src, dst, *a, **kw)
    monkeypatch.setattr(mi.shutil, "move", move)


def _mixed_update(tmp_path, monkeypatch, refuses, *, companion=True):
    """(result, log, mods folder before, after) of a mixed update over the
    Wabbajack install, where some moves are refused."""
    import shutil
    staging = tmp_path / "mods"
    _wabbajack_install(staging)
    if not companion:
        shutil.move(str(staging / ROOT), str(tmp_path / "elsewhere"))
    p = _prepared(tmp_path, _game(staging), MIXED)
    before = _snapshot(staging)
    _refuse(monkeypatch, lambda s, d: refuses(staging, s, d))
    log: "list[str]" = []
    got = mi.finish_install(p, None, log_fn=log.append,
                            on_exists=lambda name, conflict: "replace")
    monkeypatch.undo()
    return got, log, before, _snapshot(staging)


@pytest.mark.parametrize("refuses", [
    lambda mods, s, d: s == mods / ROOT,                            # old one can't move
    lambda mods, s, d: d == mods / ROOT and s.name == "new",        # new one can't
    lambda mods, s, d: s == mods / NAME,                            # the same for <mod>
    lambda mods, s, d: d == mods / NAME and s.name == "new",
])
def test_a_mixed_update_changes_both_folders_or_none(tmp_path, indexed, monkeypatch, refuses):
    got, log, before, after = _mixed_update(tmp_path, monkeypatch, refuses)
    assert got is None
    assert after == before
    assert "Permission denied" in log[-1] and "left as it was" in log[-1]
    assert indexed == []
    assert not list(tmp_path.rglob(".mosaic-replace-*"))


def test_a_mixed_update_that_cant_create_the_root_folder(tmp_path, indexed, monkeypatch):
    got, _log, before, after = _mixed_update(
        tmp_path, monkeypatch, lambda mods, s, d: d == mods / ROOT, companion=False)
    assert got is None and after == before and indexed == []
    assert not list(tmp_path.rglob(".mosaic-replace-*"))


@pytest.mark.parametrize("half", [NAME, ROOT])
def test_a_half_that_cant_be_put_back_is_kept(tmp_path, indexed, monkeypatch, half):
    """The "- Root" folder can't be replaced, and one of them can't go back."""
    got, log, before, after = _mixed_update(
        tmp_path, monkeypatch,
        lambda mods, s, d: (d == mods / ROOT and s.name == "new")
        or (d == mods / half and s.parent.name == "old"))
    assert got is None and indexed == []
    kept, = tmp_path.glob(".mosaic-replace-*/old/*")
    assert str(kept) in log[-1] and "left as it was" not in log[-1]
    assert _snapshot(kept) == {k.removeprefix(f"{half}/"): v for k, v in before.items()
                               if k.startswith(f"{half}/")}
    assert after == {k: v for k, v in before.items() if not k.startswith(f"{half}/")}


def test_a_fresh_mixed_install_installs_both_folders_or_none(tmp_path, indexed, monkeypatch):
    staging = tmp_path / "mods"
    staging.mkdir()
    p = _prepared(tmp_path, _game(staging), MIXED)
    _refuse(monkeypatch, lambda s, d: d == staging / ROOT)
    log: "list[str]" = []
    assert mi.finish_install(p, None, log_fn=log.append) is None
    assert "Nothing was installed" in log[-1]
    assert list(staging.iterdir()) == [] and indexed == []
    assert not list(tmp_path.glob(".mosaic-replace-*"))


def test_the_log_names_a_new_folder_that_cant_be_removed(tmp_path, indexed, monkeypatch):
    """The "- Root" folder can't be created, and "<mod>" can't be taken out."""
    staging = tmp_path / "mods"
    staging.mkdir()
    p = _prepared(tmp_path, _game(staging), MIXED)
    _refuse(monkeypatch, lambda s, d: d == staging / ROOT or s == staging / NAME)
    log: "list[str]" = []
    assert mi.finish_install(p, None, log_fn=log.append) is None
    assert "Permission denied" in log[-1] and f"delete {staging / NAME}" in log[-1]
    assert "Nothing was installed" not in log[-1]
    assert [d.name for d in staging.iterdir()] == [NAME] and indexed == []


def test_a_root_folder_another_install_made_is_not_touched(tmp_path, indexed, monkeypatch):
    staging = tmp_path / "mods"
    staging.mkdir()
    p = _prepared(tmp_path, _game(staging), MIXED)
    real = mi._copy_file_list

    def copy(*a):
        real(*a)
        (staging / ROOT).mkdir(exist_ok=True)
        (staging / ROOT / "theirs.txt").write_text("theirs")
    monkeypatch.setattr(mi, "_copy_file_list", copy)
    log: "list[str]" = []
    assert mi.finish_install(p, None, log_fn=log.append) is None
    assert "in the way" in log[-1] and "Nothing was installed" in log[-1]
    assert _snapshot(staging) == {f"{ROOT}/theirs.txt": b"theirs"}
    assert not list(tmp_path.glob(".mosaic-replace-*"))


def test_a_new_install_that_fails_while_copying_leaves_nothing(tmp_path, indexed, monkeypatch):
    staging = tmp_path / "mods"
    staging.mkdir()
    p = _prepared(tmp_path, _game(staging), MIXED)
    real = mi._copy_file_list

    def copy(files, src, dest, log):
        real(files[:1], src, dest, log)
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(mi, "_copy_file_list", copy)
    with pytest.raises(OSError, match="No space left"):
        mi.finish_install(p, None, log_fn=lambda _m: None)
    assert list(staging.iterdir()) == []
    assert not list(tmp_path.glob(".mosaic-replace-*"))


def test_undoing_never_takes_a_mod_another_install_just_placed(tmp_path, indexed, monkeypatch):
    """While the "- Root" half fails, another install replaces "<mod>"."""
    import threading
    staging = tmp_path / "mods"
    _wabbajack_install(staging)
    p = _prepared(tmp_path, _game(staging), MIXED)
    theirs = mi._make_swap_dir(staging)
    (theirs / "new").mkdir()
    (theirs / "new" / "theirs.txt").write_text("theirs")
    other = threading.Thread(target=mi._swap_in_staged, args=(
        staging / NAME, theirs / "new", staging / NAME, theirs))

    def refuse(src, dst):
        if threading.current_thread() is other or src != staging / ROOT:
            return False
        if not other.ident:
            other.start()
            other.join(0.3)
            assert other.is_alive()         # waits until ours is undone
        return True
    _refuse(monkeypatch, refuse)
    assert mi.finish_install(p, None, log_fn=lambda _m: None,
                             on_exists=lambda name, conflict: "replace") is None
    other.join(5)
    assert [f.name for f in (staging / NAME).iterdir()] == ["theirs.txt"]
    assert not list(tmp_path.rglob(".mosaic-replace-*"))
