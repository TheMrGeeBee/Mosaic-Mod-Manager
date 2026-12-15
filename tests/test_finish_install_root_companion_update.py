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
