"""Bloodlines mods with ``Unofficial_Patch\\`` built in, while the game runs from
``Mosaic_<profile>/``: CaineLight wrote its 404 edited materials to a folder the
game doesn't read, and didn't find its own shaders."""
from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest
from test_vampire_bloodlines import _game, _module
from test_vtmb_patch import _fake_innoextract, _game_root

from Utils.deploy.deploy import LinkMode, RestoreRefusedError
from Utils.modding_tools import vtmb_patch, vtmb_patch_folder

HEAD = "// CaineLight: patched at game start\n"
WALL, NEW = "materials/brick/wall.vmt", "materials/ground/new.vmt"
RAIN = "particles/rainsplash_new.txt"
MODES = [LinkMode.SYMLINK, LinkMode.HARDLINK, LinkMode.COPY]


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


@pytest.fixture
def game(tmp_path):
    g = _game(tmp_path)
    mod = g.get_mod_staging_path() / "HD"
    filemap = g.get_effective_filemap_path()
    _write(filemap, "".join(f"{rel}\tHD\n" for rel in (WALL, RAIN, "shaders/a.vcs")))
    for rel in (WALL, RAIN, "shaders/a.vcs"):
        _write(mod / rel, "mod")
    return g


def _with_cainelight(g, *more):
    _write(g.get_effective_filemap_path().parent / "filemap_root.txt",
           "".join(f"{rel}\tCaineLight - Root\n" for rel in ("Bin/Loader/cainelight.vtm", *more)))


def _run_cainelight(root: Path):
    """What it does at a game start, writing in place (the worst case for links)."""
    patch = root / "Unofficial_Patch"
    kept = _write(patch / "materials_cainelight_original/brick/wall.vmt", "")
    kept.write_text((patch / WALL).read_text())
    (patch / WALL).write_text(HEAD + "mod")
    _write(patch / NEW, HEAD + "from the game's own packs")
    (patch / (RAIN + ".game")).write_text((patch / RAIN).read_text())
    (patch / RAIN).write_text("// CaineLight: the game's rain rings off")
    for name in ("done", "stamp"):
        _write(root / f"Bin/Loader/cainelight_materials_{name}.txt", "brick/wall")


def _files(folder: Path):
    return {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()}


@pytest.mark.parametrize("mode", MODES)
def test_the_folder_is_the_profiles_while_deployed(game, mode):
    root = game._game_path
    game.deploy(mode=mode)
    link = root / "Unofficial_Patch"
    assert os.readlink(link) == "Mosaic_default"
    assert (link / "shaders/a.vcs").read_text() == "mod"
    if mode != LinkMode.COPY:
        with pytest.raises(RuntimeError):       # refused without a restore
            game.deploy(mode=mode)
    assert os.readlink(link) == "Mosaic_default"
    game.restore()
    assert not os.path.lexists(link)


@pytest.mark.parametrize("mode", MODES)
def test_cainelights_edits_reach_the_game_but_not_the_mods(game, mode):
    root, mod = game._game_path, game.get_mod_staging_path() / "HD"
    _with_cainelight(game)
    for _ in range(2):
        game.deploy(mode=mode)
        assert (root / "Mosaic_default" / WALL).read_text() == "mod"
        _run_cainelight(root)
        assert (root / "Mosaic_default" / WALL).read_text() == HEAD + "mod"
        assert (root / "Mosaic_default" / NEW).is_file()
        game.restore()
        assert (mod / WALL).read_text() == (mod / RAIN).read_text() == "mod"
        assert not _files(game.get_effective_overwrite_path())      # nothing kept
        assert not _files(root / "Bin")                             # nor its lists


def test_a_restore_that_failed_is_finished_by_the_next(game, monkeypatch):
    root = game._game_path
    _with_cainelight(game)
    game.deploy(mode=LinkMode.SYMLINK)
    _run_cainelight(root)

    def core_fails(*_a, **_k):
        raise PermissionError(13, "no")
    with monkeypatch.context() as m:
        m.setattr(_module, "restore_data_core", core_fails)
        with pytest.raises(PermissionError):
            game.restore()
    assert (root / "Unofficial_Patch").is_symlink()
    game.restore()
    assert not os.path.lexists(root / "Unofficial_Patch")
    assert not _files(game.get_effective_overwrite_path()) and not _files(root / "Bin")


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read everything")
@pytest.mark.parametrize("mode", [0o000, 0o600, 0o300])     # nothing, list only, open only
@pytest.mark.parametrize("folder", ["", "save", "save/sub"])
def test_saves_survive_a_folder_that_cannot_be_read(game, folder, mode):
    root, overwrite = game._game_path, game.get_effective_overwrite_path()
    stored = {rel: _write(overwrite / rel, "old") for rel in ("save/a.sav", "save/sub/b.sav")}
    game.deploy(mode=LinkMode.SYMLINK)
    played = root / "Mosaic_default"
    for rel in (*stored, "save/new.sav"):
        _write(played / rel, "newer")
    before = (played / folder).stat().st_mode & 0o777
    (played / folder).chmod(mode)
    try:
        for again in (game.restore, lambda: game.deploy(mode=LinkMode.SYMLINK)):
            with pytest.raises(RuntimeError, match="Can't read"):
                again()
            assert all(p.read_text() == "old" for p in stored.values())
            assert os.path.lexists(root / "Unofficial_Patch")
    finally:
        (played / folder).chmod(before)
    game.restore()
    assert {rel: (overwrite / rel).read_text() for rel in (*stored, "save/new.sav")} == \
        dict.fromkeys((*stored, "save/new.sav"), "newer")


@pytest.mark.parametrize("gone", ["Mosaic_default", "Mosaic_default/save",
                                  "Mosaic_default/save/sub"])
@pytest.mark.parametrize("recreated", [False, True])
def test_saves_survive_a_deployed_folder_that_is_gone(game, tmp_path, gone, recreated):
    """After a reinstall of the game Overwrite has the only copies."""
    root, overwrite = game._game_path, game.get_effective_overwrite_path()
    saves = [_write(overwrite / rel, "mine") for rel in ("save/a.sav", "save/sub/b.sav")]
    game.deploy(mode=LinkMode.SYMLINK)
    (root / gone).rename(tmp_path / "gone")
    if recreated:
        (root / "Mosaic_default/save/sub").mkdir(parents=True)      # by the game itself
    game.restore()
    assert [p.read_text() for p in saves] == ["mine", "mine"]
    assert _files(overwrite / "save") == {"a.sav", "sub/b.sav"}     # no marker files
    game.deploy(mode=LinkMode.SYMLINK)
    assert (root / "Mosaic_default/save/a.sav").read_text() == "mine"


@pytest.mark.parametrize("how", ["a copy", "moved aside in an earlier deploy"])
def test_saves_survive_a_save_folder_put_back_from_elsewhere(game, tmp_path, how):
    """It has a marker too, but not this folder's from this deploy."""
    root, overwrite = game._game_path, game.get_effective_overwrite_path()
    save, aside = root / "Mosaic_default/save", tmp_path / "aside"
    _write(overwrite / "save/a.sav", "mine")
    game.deploy(mode=LinkMode.SYMLINK)
    (save / "a.sav").rename(tmp_path / "a.sav")
    if how == "a copy":
        shutil.copytree(save, aside)
        save.rename(tmp_path / "was")
    else:
        save.rename(aside)
        game.restore()
        game.deploy(mode=LinkMode.SYMLINK)
        save.rename(tmp_path / "was")
    aside.rename(save)
    assert (save / ".mm_deployed").is_file()
    game.restore()
    assert _files(overwrite / "save") == {"a.sav"}
    assert (overwrite / "save/a.sav").read_text() == "mine"


@pytest.mark.parametrize("mode", MODES)
def test_a_mods_own_file_named_like_the_marker_is_not_written(game, mode):
    overwrite, rel = game.get_effective_overwrite_path(), "save/.mm_deployed"
    theirs = _write(game.get_mod_staging_path() / "HD" / rel, "the mod's")
    with game.get_effective_filemap_path().open("a") as f:
        f.write(f"{rel}\tHD\n")
    _write(overwrite / "save/a.sav", "mine")
    for _ in range(2):
        game.deploy(mode=mode)
        assert theirs.read_text() == "the mod's"
        game.restore()
        assert theirs.read_text() == "the mod's"
    assert _files(overwrite / "save") == {"a.sav"}


def test_no_marker_in_a_folder_that_is_a_link(tmp_path):
    (tmp_path / "mod").mkdir()
    (tmp_path / "Mosaic_a").mkdir()
    (tmp_path / "Mosaic_a/save").symlink_to(tmp_path / "mod")
    _module.VampireBloodlines._mark_folder(
        tmp_path / "Mosaic_a", tmp_path / "Mosaic_a/save", "x")
    assert not _files(tmp_path / "mod")


@pytest.mark.parametrize("linked", ["", "save", "save/sub"])
def test_restore_changes_nothing_through_a_linked_save_folder(game, tmp_path, linked):
    """The save folder was replaced by a link to one with a marker of its own."""
    root, overwrite = game._game_path, game.get_effective_overwrite_path()
    rel = f"{linked or 'save'}/a.sav"
    _write(overwrite / rel, "mine")
    game.deploy(mode=LinkMode.SYMLINK)
    folder, elsewhere = root / "Mosaic_default" / linked, tmp_path / "elsewhere"
    folder.rename(elsewhere)
    saves = elsewhere / "save" if not linked else elsewhere
    (saves / "a.sav").rename(tmp_path / "a.sav")
    folder.symlink_to(elsewhere)
    game._drop_deleted_saved_state(root / "Mosaic_default", overwrite,
                                   game._active_profile_dir, print)
    assert (saves / ".mm_deployed").is_file()
    assert (overwrite / rel).read_text() == "mine"


@pytest.mark.parametrize("name", ["Mosaic_default", "Mosaic_default_Core"])
@pytest.mark.parametrize("step", ["restore", "deploy"])
def test_nothing_is_changed_through_a_linked_profile_folder(game, tmp_path, name, step):
    root, overwrite = game._game_path, game.get_effective_overwrite_path()
    _write(overwrite / "save/a.sav", "mine")
    _with_cainelight(game)
    game.deploy(mode=LinkMode.SYMLINK)
    _run_cainelight(root)
    if step == "deploy" and name == "Mosaic_default":
        (root / "Mosaic_default_Core").rename(tmp_path / "core")    # as if not deployed
    elsewhere = tmp_path / "elsewhere"
    (root / name).rename(elsewhere)
    (root / name).symlink_to(elsewhere)
    _write(elsewhere / "own.txt", "own")

    def state():
        return {p: (os.readlink(p) if p.is_symlink() else p.read_bytes())
                for top in (elsewhere, overwrite, root) for p in top.rglob("*")
                if p.is_symlink() or p.is_file()}
    before = state()
    with pytest.raises(RuntimeError, match="is a link to"):
        getattr(game, step)()
    assert state() == before


@pytest.mark.parametrize("linked", ["default", "other"])
@pytest.mark.parametrize("target", ["default", "other"])
def test_a_refused_restore_stops_the_whole_deploy(game, tmp_path, monkeypatch, linked, target):
    """Also what the deploy does around it: the files in the game root stay."""
    from Utils.deploy import deploy_pipeline as dp
    root = game._game_path
    monkeypatch.setattr(game, "load_paths", lambda: True)
    monkeypatch.setattr(game, "save_last_deployed_profile", lambda *_a, **_k: None)
    monkeypatch.setattr(game, "get_last_deployed_profile", lambda: "default")
    _write(game.get_profile_root() / "profiles/other/modlist.txt", "")
    _write(game.get_effective_root_folder_path() / "Bin/loader/a.vtm", "plugin")
    log = []

    def deploy(profile):
        return dp.run_deploy_pipeline(game, profile, log_fn=log.append, do_backup=False)
    assert deploy("default"), log
    assert (root / "Bin/loader/a.vtm").exists()

    folder, elsewhere = root / f"Mosaic_{linked}", tmp_path / "elsewhere"
    if folder.exists():
        folder.rename(elsewhere)
    _write(elsewhere / "save/own.sav", "own")
    folder.symlink_to(elsewhere)
    before = _files(root), _files(elsewhere)
    ok = deploy(target)
    if linked == "other" and target == "default":
        assert ok, log              # not part of this deploy
    else:
        assert not ok and any("is a link to" in line for line in log)
        assert (_files(root), _files(elsewhere)) == before
    assert (root / "Bin/loader/a.vtm").exists()
    assert (elsewhere / "save/own.sav").read_text() == "own"
    assert game._active_profile_dir.name == target


def test_a_restore_that_refuses_after_the_check_stops_the_deploy_too(game, monkeypatch):
    from Utils.deploy import deploy_pipeline as dp
    monkeypatch.setattr(game, "load_paths", lambda: True)
    monkeypatch.setattr(game, "get_last_deployed_profile", lambda: "default")
    monkeypatch.setattr(dp, "restore_root_folder", lambda *_a, **_k: pytest.fail("went on"))
    monkeypatch.setattr(game, "deploy", lambda **_k: pytest.fail("went on"))

    def refuse(**_k):
        raise RestoreRefusedError("not now")
    monkeypatch.setattr(game, "restore", refuse)
    game.get_effective_root_folder_path().mkdir(parents=True, exist_ok=True)
    log = []
    assert not dp.run_deploy_pipeline(game, "default", log_fn=log.append, do_backup=False)
    assert "not now" in log[-1] and "went on" not in log[-1]


def test_a_wizard_does_not_unpack_over_a_deployment_it_could_not_restore(game, tmp_path):
    import zipfile

    from Utils.wizard_support.wizard_archives import install_archive_payload
    root = game._game_path
    (tmp_path / "elsewhere").mkdir()
    (root / "Mosaic_default").symlink_to(tmp_path / "elsewhere")
    archive = tmp_path / "a.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("Bin/new.dll", "x")
    with pytest.raises(RuntimeError, match="is a link to"):
        install_archive_payload(game, archive, "game", mod_fallback_name="a")
    assert not (root / "Bin/new.dll").exists() and archive.is_file()


def test_cainelights_edits_in_a_linked_profile_folder_are_not_ours(tmp_path):
    edit = _write(tmp_path / "elsewhere/materials/a.vmt", HEAD)
    folder = tmp_path / "Mosaic_a"
    folder.symlink_to(tmp_path / "elsewhere")
    assert not vtmb_patch_folder.make_editable(folder, print)
    done = _write(tmp_path / "Bin/loader/cainelight_materials_done.txt", "a")
    assert vtmb_patch_folder.take_out_edits(tmp_path, folder, print) == 0
    assert edit.read_text() == HEAD and done.is_file()


def test_a_game_folder_behind_a_link_works_as_usual(game, tmp_path):
    real, overwrite = game._game_path, game.get_effective_overwrite_path()
    game._game_path = tmp_path / "games"
    game._game_path.symlink_to(real)
    kept, dropped = (_write(overwrite / f"save/{n}.sav", "x") for n in "ab")
    game.deploy(mode=LinkMode.SYMLINK)
    assert (real / "Unofficial_Patch").is_symlink()
    (real / "Mosaic_default/save/b.sav").rename(tmp_path / "b.sav")
    game.restore()
    assert kept.is_file() and not dropped.exists()
    assert _files(overwrite / "save") == {"a.sav"}


def test_a_save_the_game_deleted_is_still_forgotten(game, tmp_path):
    root, overwrite = game._game_path, game.get_effective_overwrite_path()
    kept, dropped = (_write(overwrite / f"save/{n}.sav", "x") for n in "ab")
    game.deploy(mode=LinkMode.SYMLINK)
    (root / "Mosaic_default/save/b.sav").rename(tmp_path / "b.sav")
    game.restore()
    assert kept.is_file() and not dropped.exists()


def test_a_material_the_user_put_in_the_game_folder_is_saved_as_it_was(game):
    root = game._game_path
    _with_cainelight(game)
    game.deploy(mode=LinkMode.SYMLINK)
    own = "materials/own.vmt"
    _write(root / "Unofficial_Patch/materials_cainelight_original/own.vmt", "mine")
    _write(root / "Unofficial_Patch" / own, HEAD + "mine")
    game.restore()
    assert (game.get_effective_overwrite_path() / own).read_text() == "mine"


def test_no_link_unless_every_material_could_be_copied(game, monkeypatch):
    root, mod = game._game_path, game.get_mod_staging_path() / "HD"
    _with_cainelight(game)
    copy = vtmb_patch_folder.shutil.copy2

    def fails(src, dst):
        if Path(src).name == "wall.vmt":
            raise OSError("no")
        return copy(src, dst)
    monkeypatch.setattr(vtmb_patch_folder.shutil, "copy2", fails)
    lines = []
    game.deploy(log_fn=lines.append, mode=LinkMode.SYMLINK)
    assert not os.path.lexists(root / "Unofficial_Patch")
    assert (root / "Mosaic_default" / WALL).resolve() == (mod / WALL).resolve()
    assert any("not linked" in line for line in lines)
    assert not list(root.rglob(".mm-private-*"))


def test_the_copies_are_made_before_the_link(game, monkeypatch):
    _with_cainelight(game)
    make = vtmb_patch_folder.make_link

    def make_link(root, mod_dir, log):
        assert not (mod_dir / WALL).is_symlink() and not (mod_dir / RAIN).is_symlink()
        return make(root, mod_dir, log)
    monkeypatch.setattr(vtmb_patch_folder, "make_link", make_link)
    game.deploy(mode=LinkMode.SYMLINK)
    assert (game._game_path / "Unofficial_Patch").is_symlink()


def test_a_linked_folder_of_materials_cannot_be_made_private(tmp_path):
    _write(tmp_path / "mod/a.vmt", "mod")
    (tmp_path / "Mosaic_a/Materials").mkdir(parents=True)
    (tmp_path / "Mosaic_a/Materials/x").symlink_to(tmp_path / "mod")
    assert not vtmb_patch_folder.make_editable(tmp_path / "Mosaic_a", print)


def test_materials_in_another_case(tmp_path):
    mod, folder = _write(tmp_path / "mod/a.vmt", "mod"), tmp_path / "Mosaic_a"
    (folder / "Materials").mkdir(parents=True)
    edited = folder / "Materials/A.VMT"
    edited.symlink_to(mod)
    assert vtmb_patch_folder.make_editable(folder, print)
    edited.write_text(HEAD)
    assert mod.read_text() == "mod"
    assert vtmb_patch_folder.take_out_edits(tmp_path, folder, print) == 1


WRITTEN = ["materials/a.vmt", "materials/a.vmt.tmp", "materials/a.vmt.off",
           "materials/models/scenery/furniture/lightc/bulb.tth", "particles/rainsplash_new.txt",
           "particles/rainsplash_new.txt.game", "particles/rainsplash_new.txt.tmp",
           "materials_cainelight_original/a.vmt", "materials_cainelight_original/a/b.txt"]


@pytest.mark.parametrize("rel", WRITTEN)
def test_folders_that_differ_only_in_case_are_all_made_private(tmp_path, rel):
    """Which of them the game opens is up to Wine."""
    folder, name = tmp_path / "Mosaic_a", rel.split("/", 1)[1]
    links = []
    for top in (rel.split("/")[0], rel.split("/")[0].title(), rel.split("/")[0].upper()):
        mod = _write(tmp_path / f"mod-{top}" / name, "mod")
        for case in (name, name.upper()):
            links.append(folder / top / case)
            links[-1].parent.mkdir(parents=True, exist_ok=True)
            links[-1].symlink_to(mod)
    assert vtmb_patch_folder.make_editable(folder, print)
    assert not any(p.is_symlink() for p in links)
    assert sorted(p for p in folder.rglob("*") if p.is_file()) == sorted(links)
    for p in links:
        p.write_text(HEAD)
    vtmb_patch_folder.take_out_edits(tmp_path, folder, print)
    assert {p.read_text() for p in tmp_path.glob("mod-*/**/*") if p.is_file()} == {"mod"}


@pytest.mark.parametrize("rel", WRITTEN)
def test_nothing_is_taken_out_of_a_linked_folder(tmp_path, rel):
    """A mod's own file can start the way CaineLight's do."""
    folder, name = rel.split("/", 1)
    mod = _write(tmp_path / "mod" / name, HEAD)
    (tmp_path / "Mosaic_a").mkdir()
    (tmp_path / "Mosaic_a" / folder).symlink_to(tmp_path / "mod")
    assert not vtmb_patch_folder.make_editable(tmp_path / "Mosaic_a", print)
    vtmb_patch_folder.take_out_edits(tmp_path, tmp_path / "Mosaic_a", print)
    assert mod.read_text() == HEAD


@pytest.mark.parametrize("top", ["materials", "particles", "materials_cainelight_original"])
@pytest.mark.parametrize("sub", ["", "/sub"])
def test_no_link_when_a_folder_cannot_be_read(game, monkeypatch, top, sub):
    root = game._game_path
    _with_cainelight(game)
    rel = f"{top}{sub}/a.vmt"
    _write(game.get_mod_staging_path() / "HD" / rel, "mod")
    with game.get_effective_filemap_path().open("a") as f:
        f.write(f"{rel}\tHD\n")
    scandir = os.scandir

    def fails(path="."):
        if str(path) == str(root / "Mosaic_default" / (top + sub)):
            raise PermissionError(13, "no", str(path))
        return scandir(path)
    make, lines = vtmb_patch_folder.make_editable, []

    def make_editable(*args):
        with monkeypatch.context() as m:
            m.setattr(os, "scandir", fails)
            return make(*args)
    monkeypatch.setattr(vtmb_patch_folder, "make_editable", make_editable)
    game.deploy(log_fn=lines.append, mode=LinkMode.SYMLINK)
    assert not os.path.lexists(root / "Unofficial_Patch")
    assert any("not linked" in line for line in lines)


def test_restore_goes_on_past_a_folder_that_cannot_be_read(tmp_path, monkeypatch):
    folder = tmp_path / "Mosaic_a"
    edit = _write(folder / "materials/a.vmt", HEAD)
    _write(folder / "materials/sub/b.vmt", HEAD)
    done = _write(tmp_path / "Bin/loader/cainelight_materials_done.txt", "a")
    scandir, lines = os.scandir, []

    def fails(path="."):
        if str(path).endswith("/sub"):
            raise PermissionError(13, "no", str(path))
        return scandir(path)
    monkeypatch.setattr(os, "scandir", fails)
    assert vtmb_patch_folder.take_out_edits(tmp_path, folder, lines.append) == 1
    assert not edit.exists() and done.exists() and any("WARN" in line for line in lines)


def test_materials_stay_links_without_cainelight(game):
    game.deploy(mode=LinkMode.SYMLINK)
    assert (game._game_path / "Mosaic_default" / WALL).is_symlink()


def test_an_installed_patch_is_left_alone(game):
    root = game._game_path
    _with_cainelight(game)
    own = _write(root / "Unofficial_Patch/materials/own.vmt", "patch")
    edit = _write(root / "Unofficial_Patch" / NEW, HEAD)
    done = _write(root / "Bin/Loader/cainelight_materials_done.txt", "ground/new")
    game.deploy(mode=LinkMode.SYMLINK)
    game.restore()
    assert not (root / "Unofficial_Patch").is_symlink()
    assert own.is_file() and edit.is_file() and done.is_file()


def test_a_folder_with_only_cainelights_files_is_replaced(game):
    root = game._game_path
    _write(root / "Unofficial_Patch" / NEW, HEAD)
    (root / "Unofficial_Patch/shaders").symlink_to("../Mosaic_default/shaders")
    done = _write(root / "Bin/Loader/cainelight_materials_done.txt", "ground/new")
    game.deploy(mode=LinkMode.SYMLINK)
    assert (root / "Unofficial_Patch").is_symlink() and not done.exists()
    assert (root / "Mosaic_default/shaders/a.vcs").is_file()


@pytest.mark.parametrize("rel", ["materials/mine.vmt", "materials_cainelight_original/mine.vmt"])
def test_a_folder_with_anything_else_stays_whole(game, rel):
    root = game._game_path
    edit = _write(root / "Unofficial_Patch" / NEW, HEAD)
    mine = _write(root / "Unofficial_Patch" / rel, "mine")
    game.deploy(mode=LinkMode.SYMLINK)
    assert edit.is_file() and mine.read_text() == "mine"
    assert not (root / "Unofficial_Patch").is_symlink()


def test_a_folder_that_cannot_be_read_whole_stays_whole(tmp_path, monkeypatch):
    edit = _write(tmp_path / "Unofficial_Patch" / NEW, HEAD)
    (tmp_path / "Unofficial_Patch/other").mkdir()
    scandir = os.scandir

    def fails(path="."):
        if str(path).endswith("/other"):
            raise PermissionError(13, "no", str(path))
        return scandir(path)
    monkeypatch.setattr(os, "scandir", fails)
    with pytest.raises(PermissionError):
        vtmb_patch_folder.clear_leftover(tmp_path, print)
    assert edit.is_file()


def test_no_link_when_a_mod_brings_the_folder(game):
    """It is placed after this deploy, and would end up in the profile's folder."""
    _with_cainelight(game, "Unofficial_Patch/maps/a.bsp")
    game.deploy(mode=LinkMode.SYMLINK)
    assert not os.path.lexists(game._game_path / "Unofficial_Patch")


@pytest.mark.parametrize("fails", [False, True])
def test_the_patch_wizard_doesnt_install_into_the_deployed_profile(
        tmp_path, monkeypatch, fails):
    root, installer = _game_root(tmp_path), tmp_path / "VTMBup120.exe"
    installer.write_text("x")
    (root / "Mosaic_default").mkdir()
    assert vtmb_patch_folder.make_link(root, root / "Mosaic_default", print)
    _write(root / "Mosaic_default/a.txt", "x")
    assert not vtmb_patch.assess(root)["patch_installed"]
    if fails:
        def no(*_a):
            raise OSError("no")
        monkeypatch.setattr(vtmb_patch, "install_exe", no)
        with pytest.raises(OSError):
            vtmb_patch.install_patch(installer, root, _fake_innoextract(tmp_path))
    else:
        vtmb_patch.install_patch(installer, root, _fake_innoextract(tmp_path))
    assert _files(root / "Mosaic_default") == {"a.txt"}
    assert (root / "Unofficial_Patch").is_symlink() is fails
    assert (root / "Unofficial_Patch").is_dir()


@pytest.mark.parametrize("edited", [True, False])
def test_copies_of_a_mod_removed_while_deployed_are_not_kept(game, tmp_path, edited):
    # A copy CaineLight may edit, of a mod taken out of the profile before the
    # Restore, matched no mod any more and went to Overwrite, where it shadowed
    # that file in every later deploy (Jack's head from a texture pack the
    # profile no longer had).
    root, staging = game._game_path, game.get_mod_staging_path()
    _with_cainelight(game)
    game.deploy(mode=LinkMode.SYMLINK)
    assert not (root / "Mosaic_default" / WALL).is_symlink()       # a private copy
    if edited:
        _run_cainelight(root)
    (staging / "HD").rename(tmp_path / "HD elsewhere")
    game.get_effective_filemap_path().write_text("")
    game.restore()
    assert not _files(game.get_effective_overwrite_path())


@pytest.mark.parametrize("how", ["folder link", "hard link"])
def test_restore_drops_no_copy_that_is_a_mods_file(game, tmp_path, how):
    # A recorded copy whose place has become a mod's file since: left alone.
    root, staging = game._game_path, game.get_mod_staging_path()
    _with_cainelight(game)
    game.deploy(mode=LinkMode.SYMLINK)
    folder = root / "Mosaic_default/materials/brick"
    own = _write(staging / "Other/brick/wall.vmt", "mod")
    folder.rename(tmp_path / "brick before")
    if how == "folder link":
        folder.symlink_to(own.parent, target_is_directory=True)
    else:
        folder.mkdir()
        os.link(own, folder / "wall.vmt")
    game.restore()
    assert own.read_text() == "mod"
