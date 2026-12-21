"""A game's main INI that doesn't exist yet starts from the game's own default.

Real case (2026-11-25): Fallout 3 had never been started, so there was no
Fallout.ini. Mosaic and a collection created one holding only their own keys
(the archive list, a few tweaks) -- no [Fonts], so the main menu was drawn
without any text, and none of the engine's other settings were there."""
from __future__ import annotations

from pathlib import Path

import pytest

from Games.Bethesda.bethesda_ini import _read_ini_key, _set_ini_key, default_ini
from Games.Bethesda.fallout_3_goty import Fallout3_GOTY
from Utils.collections.collection_ini_tweaks import apply_collection_ini_tweaks

DEFAULT = ("[General]\nsLanguage=ENGLISH\n[Fonts]\n"
           "sFontFile_1=Textures\\Fonts\\Glow_Monofonto_Large.fnt\n"
           "[Archive]\nSArchiveList=Fallout - Textures.bsa, Fallout - Meshes.bsa\n")


@pytest.fixture
def fo3(tmp_path, monkeypatch):
    game = Fallout3_GOTY()
    root = tmp_path / "Fallout 3 goty"
    (root / "Data").mkdir(parents=True)
    (root / "Fallout_default.ini").write_text(DEFAULT)
    mygames = tmp_path / "My Games" / "Fallout3"
    mygames.mkdir(parents=True)
    game._game_path = root
    monkeypatch.setattr(Fallout3_GOTY, "archive_invalidation", property(lambda s: True))
    monkeypatch.setattr(game, "_mygames_path", lambda: mygames)
    monkeypatch.setattr(game, "_mygames_paths", lambda: [mygames])
    monkeypatch.setattr(game, "_deployed_mod_bsas", lambda: ["Mod.bsa"])
    monkeypatch.setattr(game, "_tracked_mod_bsas", lambda: [])
    monkeypatch.setattr(game, "_save_tracked_mod_bsas", lambda names: None)
    monkeypatch.setattr(game, "_sync_archive_list_custom_ini", lambda *a: None)
    monkeypatch.setattr(game, "_write_dummy_bsa_file", lambda log: None)
    return game, root, mygames


def _font(path: Path):
    return _read_ini_key(path, "Fonts", "sFontFile_1")


def test_archive_invalidation_creates_the_main_ini_from_the_default(fo3):
    game, _, mygames = fo3
    game.apply_archive_invalidation(lambda m: None)
    main = mygames / "Fallout.ini"
    assert _font(main) == "Textures\\Fonts\\Glow_Monofonto_Large.fnt"
    assert _read_ini_key(main, "General", "sLanguage") == "ENGLISH"
    archives = _read_ini_key(main, "Archive", "SArchiveList")
    assert archives.startswith("Fallout - Invalidation.bsa, Fallout - Textures.bsa")
    assert archives.endswith("Mod.bsa")
    # the Prefs INI has no default; it isn't invented
    assert _font(mygames / "FalloutPrefs.ini") is None


def test_an_existing_main_ini_is_never_replaced(fo3):
    game, _, mygames = fo3
    (mygames / "FALLOUT.INI").write_text("[General]\nsLanguage=GERMAN\n")
    game.apply_archive_invalidation(lambda m: None)
    assert _read_ini_key(mygames / "FALLOUT.INI", "General", "sLanguage") == "GERMAN"
    assert sorted(p.name for p in mygames.iterdir()) == ["FALLOUT.INI", "FalloutPrefs.ini"]


def test_profile_inis_start_from_the_default_when_nothing_is_live(fo3, tmp_path):
    game, _, mygames = fo3
    game._profile_ini_files = True
    ini_dir = tmp_path / "profiles" / "Rebirth" / "ini files"
    game._profile_ini_dir = lambda profile: ini_dir
    game._symlink_profile_ini_files("Rebirth", lambda m: None)
    assert _font(ini_dir / "Fallout.ini") == "Textures\\Fonts\\Glow_Monofonto_Large.fnt"
    assert (mygames / "Fallout.ini").is_symlink()


def test_collection_tweaks_start_from_the_default_not_an_empty_file(fo3, tmp_path):
    _, root, mygames = fo3
    archive = tmp_path / "collection"
    (archive / "INI Tweaks").mkdir(parents=True)
    (archive / "INI Tweaks" / "FOV [Fallout].ini").write_text("[Display]\nfDefaultFOV=80\n")
    apply_collection_ini_tweaks(
        archive_root=archive, profile_dir=mygames, prefix_ini_dir=mygames,
        set_ini_key=_set_ini_key, read_ini_key=_read_ini_key,
        allowed_targets=["Fallout.ini", "FalloutPrefs.ini", "FalloutCustom.ini"],
        game_root=root)
    main = mygames / "Fallout.ini"
    assert _read_ini_key(main, "Display", "fDefaultFOV") == "80"
    assert _font(main) == "Textures\\Fonts\\Glow_Monofonto_Large.fnt"


def test_a_game_without_a_default_ini_gets_none(tmp_path):
    assert default_ini(tmp_path, "Fallout.ini") is None
    assert default_ini(None, "Fallout.ini") is None


@pytest.mark.parametrize("error", [MemoryError(), OSError("disk full")])
def test_a_tweak_that_fails_is_reported_and_leaves_no_empty_ini(fo3, tmp_path, monkeypatch, error):
    """The user's INI couldn't be copied: an empty one in its place would pass
    for the user's own on the next try."""
    from Utils.collections import collection_ini_tweaks as cit
    _, root, mygames = fo3
    (mygames / "Fallout.ini").write_text("[General]\nsLanguage=GERMAN\n")
    (mygames / "FalloutPrefs.ini").write_text("[Display]\niSize W=1920\n")
    archive, profile = tmp_path / "collection", tmp_path / "profile inis"
    (archive / "INI Tweaks").mkdir(parents=True)
    (archive / "INI Tweaks" / "A [Fallout].ini").write_text("[Display]\nfDefaultFOV=80\n")
    (archive / "INI Tweaks" / "B [FalloutPrefs].ini").write_text("[Display]\nbFull=1\n")
    real = cit.write_atomic

    def fails_once(path, data):
        if path.name == "Fallout.ini":
            raise error
        real(path, data)

    def apply():
        apply_collection_ini_tweaks(
            archive_root=archive, profile_dir=profile, prefix_ini_dir=mygames,
            set_ini_key=_set_ini_key, read_ini_key=_read_ini_key,
            allowed_targets=["Fallout.ini", "FalloutPrefs.ini"], game_root=root)
    with monkeypatch.context() as m:
        m.setattr(cit, "write_atomic", fails_once)
        with pytest.raises(type(error)):
            apply()
    assert [f.name for f in profile.iterdir()] == ["FalloutPrefs.ini"]
    assert _read_ini_key(profile / "FalloutPrefs.ini", "Display", "bFull") == "1"
    apply()
    assert _read_ini_key(profile / "Fallout.ini", "General", "sLanguage") == "GERMAN"
    assert _read_ini_key(profile / "Fallout.ini", "Display", "fDefaultFOV") == "80"


@pytest.mark.parametrize("where", ["_mygames_path", "_profile_ini_dir"])
def test_an_ini_folder_that_cannot_be_reached_is_reported(tmp_path, where):
    from Utils.collections.collection_install import _apply_collection_ini_tweaks
    tweaks = tmp_path / "INI Tweaks"
    tweaks.mkdir()

    class Game:
        name = "Fallout 3"
        profile_ini_files = True

        def _mygames_path(self, *, strict=False):
            return None

        def _profile_ini_dir(self, _profile):
            return tmp_path / "inis"

    def boom(*_a, **_k):
        raise MemoryError
    game = Game()
    setattr(game, where, boom)
    # Nothing to apply: the folders don't matter, so no reason to try again.
    _apply_collection_ini_tweaks(tmp_path, tmp_path / "profile", game, lambda m: None)
    (tweaks / "readme.txt").write_text("hi")
    (tweaks / "Tweaks [v2].ini").write_text("[A]\nb=1\n")       # not one of its INIs
    _apply_collection_ini_tweaks(tmp_path, tmp_path / "profile", game, lambda m: None)
    (tweaks / "A [Fallout].ini").write_text("[A]\nb=1\n")
    with pytest.raises(MemoryError):
        _apply_collection_ini_tweaks(tmp_path, tmp_path / "profile", game, lambda m: None)


@pytest.mark.parametrize("unreadable", ["profile", "mygames", "game"])
def test_an_ini_that_cannot_be_looked_up_is_not_taken_for_missing(
        fo3, tmp_path, monkeypatch, unreadable):
    _, root, mygames = fo3
    archive, profile = tmp_path / "collection", tmp_path / "profile inis"
    (archive / "INI Tweaks").mkdir(parents=True)
    (archive / "INI Tweaks" / "A [Fallout].ini").write_text("[Display]\nfDefaultFOV=80\n")
    profile.mkdir()
    if unreadable != "game":
        (mygames / "Fallout.ini").write_text("[General]\nsLanguage=GERMAN\n")
    broken = {"profile": profile, "mygames": mygames, "game": Path(root)}[unreadable]
    real = Path.iterdir

    def iterdir(self):
        if self == broken:
            raise OSError(5, "Input/output error")
        return real(self)

    def apply():
        apply_collection_ini_tweaks(
            archive_root=archive, profile_dir=profile, prefix_ini_dir=mygames,
            set_ini_key=_set_ini_key, read_ini_key=_read_ini_key,
            allowed_targets=["Fallout.ini"], game_root=root)
    with monkeypatch.context() as m:
        m.setattr(Path, "iterdir", iterdir)
        with pytest.raises(OSError):
            apply()
    assert list(profile.iterdir()) == []
    apply()
    assert _read_ini_key(profile / "Fallout.ini", "Display", "fDefaultFOV") == "80"
    if unreadable == "game":
        assert _font(profile / "Fallout.ini") == "Textures\\Fonts\\Glow_Monofonto_Large.fnt"
    else:
        assert _read_ini_key(profile / "Fallout.ini", "General", "sLanguage") == "GERMAN"


@pytest.mark.parametrize("unreadable", ["Fallout3", "Fallout3 GOG"])
@pytest.mark.parametrize("other_exists", [True, False])
def test_a_my_games_folder_that_cannot_be_looked_up_never_gives_the_other_one(
        tmp_path, monkeypatch, unreadable, other_exists):
    """A GOG game's folder failing to answer made the tweaks go to the Steam
    build's, or the other way round."""
    import os

    from Utils.collections.collection_install import _apply_collection_ini_tweaks
    game = Fallout3_GOTY()                      # its own folder lookup, not fo3's
    game._prefix_path = tmp_path / "pfx"
    game._game_path = None
    mygames = game._prefix_path / game._MYGAMES_DOCS / game._MYGAMES_SUBPATH
    gog = game._prefix_path / game._MYGAMES_DOCS / game._MYGAMES_SUBPATH_GOG
    assert (mygames.name, gog.name) == ("Fallout3", "Fallout3 GOG")
    broken, other = (mygames, gog) if unreadable == "Fallout3" else (gog, mygames)
    if other_exists:
        other.mkdir(parents=True)
    broken.mkdir(parents=True)
    archive = tmp_path / "collection"
    (archive / "INI Tweaks").mkdir(parents=True)
    (archive / "INI Tweaks" / "A [Fallout].ini").write_text("[Display]\nfDefaultFOV=80\n")
    real = os.stat

    def stat(path, *a, **k):
        if Path(os.fspath(path)) == broken:
            raise OSError(5, "Input/output error")
        return real(path, *a, **k)
    with monkeypatch.context() as m:
        m.setattr(os, "stat", stat)
        with pytest.raises(OSError):
            _apply_collection_ini_tweaks(archive, tmp_path / "profile", game, lambda m: None)
    assert not list(mygames.parent.rglob("Fallout.ini"))
    _apply_collection_ini_tweaks(archive, tmp_path / "profile", game, lambda m: None)
    (ini,) = mygames.parent.rglob("Fallout.ini")
    assert ini.parent == game._mygames_path()
    assert _read_ini_key(ini, "Display", "fDefaultFOV") == "80"
