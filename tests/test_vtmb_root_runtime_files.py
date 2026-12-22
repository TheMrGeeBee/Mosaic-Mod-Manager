"""What the Loader plugins write into the game root (Bin/loader/*.ini, logs,
caches) stayed there after Restore: every profile then read the last one's
settings, and Clean Game Folder only looked in the empty Mosaic_<profile>/."""
from __future__ import annotations

import struct
from pathlib import Path

import pytest
from test_vampire_bloodlines import _game

from Utils.deploy import deploy_pipeline as dp
from Utils.deploy.deploy import LinkMode, restore_root_folder
from Utils.steam import depot_manifest

MODES = [LinkMode.SYMLINK, LinkMode.HARDLINK, LinkMode.COPY]


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def _files(folder: Path) -> "set[str]":
    return {p.relative_to(folder).as_posix() for p in folder.rglob("*")
            if p.is_file() or p.is_symlink()}


@pytest.fixture
def game(tmp_path, monkeypatch):
    g = _game(tmp_path)
    _write(g.get_profile_root() / "profiles/other/modlist.txt", "")
    state = {"last": "default", "active": False}
    g._test_state = state

    def saved(profile, **_k):
        state.update(last=profile, active=True)
    monkeypatch.setattr(g, "load_paths", lambda: True)
    monkeypatch.setattr(g, "save_last_deployed_profile", saved)
    monkeypatch.setattr(g, "get_last_deployed_profile", lambda: state["last"])
    monkeypatch.setattr(g, "get_deploy_active", lambda: state["active"])
    # Both profiles share the one Root_Folder (no profile-specific mods).
    _write(g.get_effective_root_folder_path() / "Bin/loader/cainehud.vtm", "plugin")
    _write(g._game_path / "Bin/engine.dll", "vanilla")
    return g


def _deploy(game, mode, profile="default"):
    monkey = pytest.MonkeyPatch()
    monkey.setattr(game, "get_deploy_mode", lambda: mode)
    try:
        log: list[str] = []
        assert dp.run_deploy_pipeline(game, profile, log_fn=log.append,
                                      do_backup=False), log
    finally:
        monkey.undo()


def _restore(game):
    """As the Restore button: the last-deployed profile's restore, then the
    root folder's."""
    last = game._test_state["last"]
    game.set_active_profile_dir(game.get_profile_root() / "profiles" / last)
    game.restore()
    restore_root_folder(game.get_effective_root_folder_path(), game._game_path)
    game._test_state["active"] = False


def _kept(game, profile="default") -> Path:
    return game.get_profile_root() / "profiles" / profile / "root_runtime"


INI = "Bin/loader/cainehud.ini"


@pytest.mark.parametrize("mode", MODES)
def test_what_the_plugins_wrote_goes_with_the_profile(game, mode):
    root, rf = game._game_path, game.get_effective_root_folder_path()
    _deploy(game, mode)
    assert (root / "Bin/loader/cainehud.vtm").read_text() == "plugin"
    _write(root / INI, "Scale=2")                                 # the plugin's own
    _write(root / "Bin/loader/blse/cache/files/a.bin", "cache")
    _write(root / "fp-feeding.log", "log")
    _write(root / "Vampire/cfg/config.cfg", "vanilla play")       # not ours

    _restore(game)
    assert _files(root) == {"Bin/engine.dll", "Vampire/pack000.vpk",
                            "Vampire/cfg/config.cfg"}
    kept = _kept(game)
    assert (kept / INI).read_text() == "Scale=2"
    assert (kept / "Bin/loader/blse/cache/files/a.bin").is_file()
    assert (kept / "fp-feeding.log").is_file()
    assert _files(rf) == {"Bin/loader/cainehud.vtm"}              # shared: untouched

    _deploy(game, mode)                                           # and back it comes
    assert (root / INI).read_text() == "Scale=2"
    (root / INI).write_text("Scale=3")                            # the plugin again
    _restore(game)
    assert (kept / INI).read_text() == "Scale=3"
    assert not (root / INI).exists()


@pytest.mark.parametrize("mode", MODES)
def test_profiles_sharing_mods_keep_their_own_settings(game, mode):
    root = game._game_path
    _deploy(game, mode, "default")
    _write(root / INI, "default's")
    _deploy(game, mode, "other")                  # restores default first
    assert not (root / INI).exists()
    _write(root / INI, "other's")
    _deploy(game, mode, "default")
    assert (root / INI).read_text() == "default's"
    _deploy(game, mode, "other")
    assert (root / INI).read_text() == "other's"
    _restore(game)
    assert not (root / INI).exists()


def test_a_file_the_plugin_deleted_is_forgotten(game):
    root = game._game_path
    _deploy(game, LinkMode.SYMLINK)
    _write(root / INI, "x")
    _restore(game)
    _deploy(game, LinkMode.SYMLINK)
    (root / INI).unlink()
    _restore(game)
    assert not (_kept(game) / INI).exists()
    _deploy(game, LinkMode.SYMLINK)
    assert not (root / INI).exists()
    _restore(game)


def test_a_restore_run_again_keeps_what_it_already_took_back(game, monkeypatch):
    import shutil

    from Games.base_game import BaseGame
    root = game._game_path
    _deploy(game, LinkMode.SYMLINK)
    _write(root / "Bin/loader/a.ini", "a1")
    _write(root / "Bin/loader/b.ini", "b1")
    _restore(game)
    _deploy(game, LinkMode.SYMLINK)
    (root / "Bin/loader/a.ini").write_text("a2")
    (root / "Bin/loader/b.ini").write_text("b2")

    real = shutil.move

    def second_fails(src, dst):         # a.ini is taken back, then b.ini fails
        if str(src).endswith("b.ini"):
            assert not (root / "Bin/loader/a.ini").exists()
            raise OSError("disk full")
        return real(src, dst)
    monkeypatch.setattr(shutil, "move", second_fails)
    with pytest.raises(OSError):
        game.restore()
    monkeypatch.setattr(shutil, "move", real)
    monkeypatch.setattr(BaseGame, "check_safe_to_change", lambda self: None)
    _restore(game)
    kept = _kept(game)
    assert (kept / "Bin/loader/a.ini").read_text() == "a2"
    assert (kept / "Bin/loader/b.ini").read_text() == "b2"
    assert not (root / "Bin/loader/a.ini").exists()
    assert not (root / "Bin/loader/b.ini").exists()


def test_a_copy_that_fails_half_way_leaves_nothing_behind(game, monkeypatch):
    import shutil
    root = game._game_path
    _write(_kept(game) / INI, "Scale=2")

    def half(src, dst, **_k):
        Path(dst).write_text("Sca")
        raise OSError("disk full")
    monkeypatch.setattr(shutil, "copy2", half)
    _deploy(game, LinkMode.SYMLINK)
    assert not (root / INI).exists()
    assert not any(p.name.endswith(".mosaic-part") for p in root.rglob("*"))
    monkeypatch.undo()
    _restore(game)
    assert (_kept(game) / INI).read_text() == "Scale=2"


def test_putting_back_overwrites_no_other_file(game):
    root = game._game_path
    _write(_kept(game) / INI, "Scale=2")
    other = _write(root / (INI + ".mosaic-part"), "someone else's")
    _deploy(game, LinkMode.SYMLINK)
    assert (root / INI).read_text() == "Scale=2"
    assert other.read_text() == "someone else's"
    assert [p.name for p in (root / "Bin/loader").iterdir()
            if "mosaic-part" in p.name] == [other.name]     # no temp file left
    _restore(game)


def test_a_name_at_the_length_limit_is_put_back(game):
    root = game._game_path
    long_rel = "Bin/loader/" + "n" * 251 + ".ini"           # 255 bytes
    _write(_kept(game) / long_rel, "kept")
    _deploy(game, LinkMode.SYMLINK)
    assert (root / long_rel).read_text() == "kept"
    _restore(game)


def test_an_unreadable_record_stops_the_restore(game, monkeypatch):
    root = game._game_path
    _deploy(game, LinkMode.SYMLINK)
    _write(root / INI, "x")
    _restore(game)
    _deploy(game, LinkMode.SYMLINK)
    record = game.get_profile_root() / "profiles/default/root_runtime_taken.txt"
    _write(record, "")
    real = Path.read_text

    def unreadable(self, *a, **k):
        if self == record:
            raise PermissionError("no")
        return real(self, *a, **k)
    monkeypatch.setattr(Path, "read_text", unreadable)
    (root / INI).unlink()
    with pytest.raises(PermissionError):
        game.restore()
    assert (_kept(game) / INI).read_text() == "x"


@pytest.mark.parametrize("mode", MODES)
def test_a_mods_own_file_wins_over_what_a_plugin_wrote(game, mode):
    root, rf = game._game_path, game.get_effective_root_folder_path()
    _write(_kept(game) / "Bin/loader/new.ini", "plugin's old")
    _write(rf / "Bin/loader/new.ini", "the mod's")
    _deploy(game, mode)
    assert (root / "Bin/loader/new.ini").read_text() == "the mod's"
    _restore(game)
    assert (rf / "Bin/loader/new.ini").read_text() == "the mod's"
    assert (_kept(game) / "Bin/loader/new.ini").read_text() == "plugin's old"


@pytest.mark.parametrize("mode", MODES)
def test_the_mods_own_files_are_not_taken_for_the_plugins(game, mode):
    rf = game.get_effective_root_folder_path()
    before = {p: (rf / p).read_bytes() for p in _files(rf)}
    _deploy(game, mode)
    _restore(game)
    assert {p: (rf / p).read_bytes() for p in _files(rf)} == before
    assert not _kept(game).exists()


# ---------------------------------------------------------------------------
# Clean Game Folder
# ---------------------------------------------------------------------------

VANILLA = {"vampire.exe", "bin/engine.dll", "docs/readme.txt",
           "vampire/pack000.vpk"}


@pytest.fixture
def dirty(game, monkeypatch):
    monkeypatch.setattr(depot_manifest, "installed_files",
                        lambda *_a: frozenset(VANILLA))
    root = game._game_path
    for rel in ("vampire.exe", "Bin/engine.dll", "Docs/readme.txt"):
        _write(root / rel, "vanilla")
    for rel in ("Bin/Loader/cainelight.ini", "Bin/Loader/blse/mods/loadorder.txt",
                "Bin/d3d9.dll", "weapon_wheel_py.py", "Vampire/cfg/config.cfg",
                "Mosaic_Other/save/a.sav", "Mosaic_default_Core/x.txt"):
        _write(root / rel, "left")
    return game


def test_clean_moves_what_isnt_part_of_the_game(dirty):
    root = dirty._game_path
    log: list[str] = []
    moved = dirty.clean_game_root_leftovers(log_fn=log.append)
    assert moved == 4, log
    assert _files(root) == {
        "vampire.exe", "Bin/engine.dll", "Docs/readme.txt", "Vampire/pack000.vpk",
        "Vampire/cfg/config.cfg", "Mosaic_Other/save/a.sav",
        "Mosaic_default_Core/x.txt"}
    assert not (root / "Bin/Loader").exists()
    assert (root / "Bin").is_dir() and (root / "Mosaic_Other").is_dir()
    (kept,) = (dirty.get_profile_root() / "game_folder_leftovers").iterdir()
    assert _files(kept) == {"Bin/Loader/cainelight.ini",
                            "Bin/Loader/blse/mods/loadorder.txt",
                            "Bin/d3d9.dll", "weapon_wheel_py.py"}
    assert (kept / "Bin/Loader/cainelight.ini").read_text() == "left"


def test_clean_leaves_a_classic_patch_install_alone(dirty):
    root = dirty._game_path
    _write(root / "Unofficial_Patch/cfg/autoexec.cfg", "patch")
    dirty.clean_game_root_leftovers()
    assert (root / "Unofficial_Patch/cfg/autoexec.cfg").is_file()
    assert (root / "Bin/Loader/cainelight.ini").is_file()
    assert not (root / "Bin/d3d9.dll").exists()


@pytest.mark.parametrize("root_mods", [True, False])
def test_clean_refuses_while_deployed(dirty, root_mods):
    if not root_mods:       # a deployment that leaves no root log
        dirty.get_effective_root_folder_path().joinpath(
            "Bin/loader/cainehud.vtm").unlink()
    _deploy(dirty, LinkMode.SYMLINK)
    before = _files(dirty._game_path)
    with pytest.raises(RuntimeError, match="Restore first"):
        dirty.clean_game_root_leftovers()
    assert _files(dirty._game_path) == before
    _restore(dirty)


def test_clean_without_a_manifest_changes_nothing(dirty, monkeypatch):
    monkeypatch.setattr(depot_manifest, "installed_files", lambda *_a: None)
    before = _files(dirty._game_path)
    assert dirty.clean_game_root_leftovers() == 0
    assert _files(dirty._game_path) == before


# ---------------------------------------------------------------------------
# Steam depot manifests
# ---------------------------------------------------------------------------

def _varint(n: int) -> bytes:
    out = b""
    while True:
        byte, n = n & 0x7F, n >> 7
        out += bytes([byte | (0x80 if n else 0)])
        if not n:
            return out


def _len_field(num: int, data: bytes) -> bytes:
    return _varint(num << 3 | 2) + _varint(len(data)) + data


def _manifest(entries: "list[tuple[str, int]]") -> bytes:
    payload = b"".join(
        _len_field(1, _len_field(1, name.encode()) + _varint(2 << 3) + _varint(7)
                   + _varint(3 << 3) + _varint(flags))
        for name, flags in entries)
    return (struct.pack("<II", 0x71F617D0, len(payload)) + payload
            + struct.pack("<II", 0x1F4812BE, 0))


def test_manifest_lists_files_not_folders():
    data = _manifest([("Bin", 64), ("Bin\\engine.dll", 0), ("vampire.exe", 0)])
    assert depot_manifest.manifest_files(data) == ["Bin/engine.dll", "vampire.exe"]


def _cut(data: bytes) -> bytes:
    return data[:len(data) - 12]        # the payload's end and what follows


@pytest.mark.parametrize("data", [
    b"", b"\x00" * 8, b"garbage-garbage",
    struct.pack("<II", 0x71F617D0, 500),                  # declared, not there
    _cut(_manifest([("Bin\\engine.dll", 0), ("vampire.exe", 0)])),
    _manifest([("Bin", 64)]),                             # folders only
])
def test_an_unreadable_or_partial_manifest_is_none(data):
    assert depot_manifest.manifest_files(data) is None


def test_clean_needs_the_games_own_exe_in_the_list(dirty, monkeypatch):
    monkeypatch.setattr(depot_manifest, "installed_files",
                        lambda *_a: frozenset({"bin/engine.dll"}))
    before = _files(dirty._game_path)
    assert dirty.clean_game_root_leftovers() == 0
    assert _files(dirty._game_path) == before


def test_every_installed_depot_must_be_found(tmp_path, monkeypatch):
    from Utils.steam import depot_versions
    cache = tmp_path / "depotcache"
    cache.mkdir()
    (cache / "2601_11.manifest").write_bytes(_manifest([("vampire.exe", 0)]))
    monkeypatch.setattr(depot_manifest, "_depotcache_dirs", lambda _g: [cache])
    monkeypatch.setattr(depot_versions, "read_installed_depots",
                        lambda *_a: {"2601": "11"})
    assert depot_manifest.installed_files(tmp_path, "2600") == {"vampire.exe"}
    monkeypatch.setattr(depot_versions, "read_installed_depots",
                        lambda *_a: {"2601": "11", "2602": "22"})
    assert depot_manifest.installed_files(tmp_path, "2600") is None
