"""A root payload shipped with extensionless LICENSE / NOTICE files is still
recognised as a Root Folder mod (Memory Limit Expansion for Bloodlines)."""
import pytest

from Utils.mods.mod_install import detect_root_folder_signal


def _files(*paths):
    return [(p, p, False) for p in paths]


MLE = ("Bin/loader/memory_expansion.ini", "Bin/loader/memory_expansion.vtm",
       "Bin/shaderapiempty.dll")


@pytest.mark.parametrize("extra", [
    (), ("LICENSE", "NOTICE"), ("COPYING",), ("README",), ("license.rtf",),
    ("readme.txt", "CHANGELOG.md"), ("Credits.nfo",),
])
def test_a_bin_payload_with_incidental_files_is_root(extra):
    assert detect_root_folder_signal(_files(*MLE, *extra), {"bin"})


@pytest.mark.parametrize("extra", [
    ("d3d9.dll",),              # a real loose file: not incidental
    ("README.res",),            # a known name with a payload extension
    ("LICENSE.dll",),
    ("python/foo.py",),         # a data folder next to Bin/
    ("LICENSE/notes.txt",),     # a folder that happens to be named LICENSE
])
def test_anything_else_at_the_top_keeps_it_from_being_root(extra):
    assert not detect_root_folder_signal(_files(*MLE, *extra), {"bin"})


def test_incidental_files_alone_are_not_root():
    assert not detect_root_folder_signal(_files("LICENSE", "NOTICE"), {"bin"})


# ---- find_root_signal_dir: single-folder wrappers ---------------------------
# Real-world trigger: CainePad 1.9.1 ships
# CainePad-1.9.1-loader/bin/loader/cainepad.vtm, and the update stopped at
# the Set-Prefix prompt because the wrapper hid bin/.

from pathlib import Path  # noqa: E402

from Utils.mods.mod_install import find_root_signal_dir  # noqa: E402


def _tree(root: Path, *paths: str) -> str:
    for rel in paths:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("x")
    return str(root)


CAINEPAD = ("bin/loader/cainepad.vtm", "bin/loader/SDL3.dll",
            "bin/loader/CainePad-README.md", "bin/loader/SDL3-LICENSE.txt")


def test_an_unwrapped_bin_payload_is_its_own_root(tmp_path):
    root = _tree(tmp_path, *CAINEPAD)
    assert find_root_signal_dir(root, {"bin"}) == root


def test_a_wrapper_folder_is_stepped_through(tmp_path):
    root = _tree(tmp_path, *(f"CainePad-1.9.1-loader/{p}" for p in CAINEPAD))
    assert find_root_signal_dir(root, {"bin"}) == str(tmp_path / "CainePad-1.9.1-loader")


def test_two_wrapper_levels_are_stepped_through(tmp_path):
    root = _tree(tmp_path, *(f"Outer/Inner/{p}" for p in CAINEPAD))
    assert find_root_signal_dir(root, {"bin"}) == str(tmp_path / "Outer" / "Inner")


def test_a_lone_signal_dir_is_never_unwrapped(tmp_path):
    # CET: bin/x64/... is a root payload as it stands; bin/ must stay.
    root = _tree(tmp_path, "bin/x64/plugins/cyber_engine_tweaks.asi")
    assert find_root_signal_dir(root, {"bin"}) == root
    # And a bin/ whose contents aren't a payload of their own isn't unwrapped
    # into one: bin/bin/... stays as found.
    nested = _tree(tmp_path / "n", "Bin/bin/loader/x.vtm")
    assert find_root_signal_dir(nested, {"bin"}) == nested


def test_a_wrapped_mixed_archive_is_not_root(tmp_path):
    # Wrapper/bin + Wrapper/materials: the mixed-archive split handles it.
    root = _tree(tmp_path, "Wrapper/bin/loader/x.vtm", "Wrapper/materials/a.vmt")
    assert find_root_signal_dir(root, {"bin"}) is None


def test_no_signal_dirs_means_no_root(tmp_path):
    root = _tree(tmp_path, *CAINEPAD)
    assert find_root_signal_dir(root, set()) is None


# ---- loose Loader plugins (VTMB Cheat Menu 0.8) ------------------------------

from types import SimpleNamespace  # noqa: E402

from Utils.mods.mod_install import find_root_payload, loose_root_prefix  # noqa: E402

LOADER = {".vtm": "bin/loader"}


def test_loose_plugin_files_belong_in_the_loader_folder():
    assert loose_root_prefix(_files("cheat_menu.vtm", "cheat_menu.ini"),
                             LOADER) == "bin/loader"
    assert loose_root_prefix(_files("X.VTM"), LOADER) == "bin/loader"
    assert loose_root_prefix(_files("cheat_menu.vtm", "Cheat_Menu.INI",
                                    "README.md", "LICENSE"), LOADER) == "bin/loader"


@pytest.mark.parametrize("paths", [
    ("cheat_menu.ini", "readme.txt"),               # no plugin file
    ("cheat_menu.vtm", "python/cheat.py"),          # a folder next to it
    ("bin/loader/cheat_menu.vtm",),                 # already placed: not loose
    ("cheat_menu.vtm", "d3d9.dll"),                 # a root file of its own
    ("cheat_menu.vtm", "Loader.exe"),
    ("cheat_menu.vtm", "other.ini"),                # not the plugin's companion
    ("hook.vtm", "hook.dll"),                       # same name, but not settings
    ("hook.vtm", "hook.exe"),
])
def test_anything_but_loose_plugin_files_is_not_matched(paths):
    assert loose_root_prefix(_files(*paths), LOADER) is None


def test_no_loose_dests_means_no_match():
    assert loose_root_prefix(_files("cheat_menu.vtm"), {}) is None


def _vtmb():
    return SimpleNamespace(mod_root_folder_signal_dirs={"bin"},
                           mod_root_loose_file_dests=LOADER)


def test_find_root_payload_prefers_a_signal_dir_layout(tmp_path):
    root = _tree(tmp_path, *CAINEPAD)
    assert find_root_payload(root, _vtmb()) == (root, "")


def test_find_root_payload_finds_wrapped_loose_plugin_files(tmp_path):
    root = _tree(tmp_path, "Cheat Menu/cheat_menu.vtm", "Cheat Menu/cheat_menu.ini")
    assert find_root_payload(root, _vtmb()) == (str(tmp_path / "Cheat Menu"),
                                                "bin/loader")


def test_find_root_payload_leaves_a_data_mod_alone(tmp_path):
    root = _tree(tmp_path, "python/cheat.py", "materials/a.vmt")
    assert find_root_payload(root, _vtmb()) is None
    assert find_root_payload(root, SimpleNamespace()) is None


# ---- loose game-root files (VTMB: patched Vampire.exe, HD Overhaul's d3d9.dll)

from Utils.mods.mod_install import _split_root_files  # noqa: E402

ROOT_EXTS = {".exe", ".dll"}


def test_loose_root_files_next_to_bin_are_a_root_payload():
    files = _files("Vampire.exe", "Bin/engine.dll", "readme.txt")
    assert detect_root_folder_signal(files, {"bin"}, ROOT_EXTS)
    assert not detect_root_folder_signal(files, {"bin"})        # setting off
    assert detect_root_folder_signal(_files("d3d9.dll", "dxgi.dll"), {"bin"}, ROOT_EXTS)


def test_loose_root_files_next_to_data_folders_are_not_root_only():
    files = _files("Vampire.exe", "Bin/engine.dll", "maps/a.bsp")
    assert not detect_root_folder_signal(files, {"bin"}, ROOT_EXTS)


def test_the_split_sends_loose_root_files_to_root():
    files = _files("Vampire.exe", "Loader.exe", "d3d9.dll", "Bin/engine.dll",
                   "dlls/vampire.dll", "maps/a.bsp", "Loader.txt", "Version.inf")
    data, root = _split_root_files(files, {"bin"}, ROOT_EXTS)
    assert sorted(d for _s, d, _f in root) == [
        "Bin/engine.dll", "Loader.exe", "Vampire.exe", "d3d9.dll"]
    assert sorted(d for _s, d, _f in data) == [
        "Loader.txt", "Version.inf", "dlls/vampire.dll", "maps/a.bsp"]
    # Without the setting only bin/ moves, as before.
    _data, root = _split_root_files(files, {"bin"})
    assert [d for _s, d, _f in root] == ["Bin/engine.dll"]


def test_find_root_payload_uses_the_games_root_exts(tmp_path):
    root = _tree(tmp_path, "Vampire.exe", "Bin/engine.dll")
    game = SimpleNamespace(mod_root_folder_signal_dirs={"bin"},
                           mod_root_loose_file_exts=ROOT_EXTS)
    assert find_root_payload(root, game) == (root, "")
    assert find_root_payload(root, SimpleNamespace(
        mod_root_folder_signal_dirs={"bin"})) is None


@pytest.mark.parametrize("paths", [
    ("dlls/vampire.dll",),                       # the -game folder's own DLL
    ("dlls/vampire.dll", "dlls/readme.txt"),
    ("Pack/dlls/vampire.dll",),
])
def test_root_detection_never_unwraps_a_data_folder(tmp_path, paths):
    root = _tree(tmp_path, *paths)
    game = SimpleNamespace(mod_root_folder_signal_dirs={"bin"},
                           mod_root_loose_file_exts=ROOT_EXTS,
                           mod_root_loose_file_dests=LOADER,
                           mod_required_top_level_folders={"dlls", "python", "maps"})
    assert find_root_payload(root, game) is None



def test_a_loader_plugin_in_a_data_named_folder_still_goes_to_bin_loader(tmp_path):
    # A .vtm is only read from bin/loader, whatever folder wraps it.
    root = _tree(tmp_path, "python/hook.vtm", "python/hook.ini")
    game = SimpleNamespace(mod_root_folder_signal_dirs={"bin"},
                           mod_root_loose_file_exts=ROOT_EXTS,
                           mod_root_loose_file_dests=LOADER,
                           mod_required_top_level_folders={"dlls", "python", "maps"})
    assert find_root_payload(root, game) == (str(tmp_path / "python"), "bin/loader")
