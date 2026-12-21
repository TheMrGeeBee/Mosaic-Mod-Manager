"""Mods with no recognised folders, placed by the game's own files."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest
from test_vampire_bloodlines import _game

from Utils.modding_tools.vtmb_vpk import game_files, vpk_names
from Utils.mods.mod_install import place_by_known_files, stage_file_list

KNOWN = frozenset({
    "sound/music/licenced/05. chiasm - isolated.mp3",
    "sound/schemes/alley.txt", "sound/schemes/609.txt", "sound/schemes/tutorial.txt",
    "materials/models/a/skin.vmt", "materials/models/b/skin.vmt",
    "python/alley.txt",
})


def _files(*paths):
    return [(p, p, False) for p in paths]


def _dsts(placed):
    return sorted(d for _s, d, _f in placed[0])


def test_a_single_replacement_inside_a_wrapper():
    placed = place_by_known_files(_files(
        "Blade/05. chiasm - isolated.mp3", "Blade/installation.txt"), KNOWN)
    assert placed[1] == "sound/music/licenced"
    # Beside the music, so it goes with it: it could be content too.
    assert _dsts(placed) == ["sound/music/licenced/05. chiasm - isolated.mp3",
                             "sound/music/licenced/installation.txt"]


def test_folders_are_matched_with_the_name():
    # alley.txt alone would also fit python/; schemes/alley.txt fits one place.
    placed = place_by_known_files(_files(
        "MalkWhispers/Readme.txt", "MalkWhispers/schemes/alley.txt",
        "MalkWhispers/schemes/609.txt"), KNOWN)
    assert placed[1] == "sound"
    assert _dsts(placed) == ["Readme.txt",
                             "sound/schemes/609.txt", "sound/schemes/alley.txt"]


@pytest.mark.parametrize("files", [
    ["Pack/new_song.mp3"],                                  # nothing to match
    ["Pack/05. chiasm - isolated.mp3", "Pack/new.mp3"],     # one of them new
    ["Pack/skin.vmt"],                                      # two places fit
    ["Pack/alley.txt"],                                     # two places fit
    ["Pack/schemes/alley.txt", "Pack/05. chiasm - isolated.mp3"],   # disagree
    ["readme.txt"],                                         # only paperwork
    ["Pack/schemes/alley.txt", "Pack/schemes/new_map.txt"],  # a new scheme
    ["Pack/readme.txt", "Pack/schemes/alley.txt", "Pack/schemes/new.txt"],
    ["Pack/schemes/alley.txt", "Pack/schemes/credits.txt"],  # a new scheme
    ["Pack/readme.txt", "Pack/schemes/alley.txt", "Pack/schemes/install_room.txt"],
    ["W/schemes/alley.txt", "W/docs/readme.txt"],           # not at the top
    ["Mod/609.txt", "Mod/609.TXT"],                         # one name to the game
    ["Mod/schemes/609.txt", "Mod/Schemes/609.txt"],
])
def test_anything_less_than_certain_is_asked(files):
    assert place_by_known_files(_files(*files), KNOWN) is None


def test_a_readme_named_like_a_moved_file_is_not_lost():
    placed = place_by_known_files(_files(
        "W/schemes/alley.txt", "W/schemes.txt", "W/readme.txt"), KNOWN)
    assert placed is None       # schemes.txt: not paperwork by its name
    placed = place_by_known_files(_files(
        "W/schemes/alley.txt", "W/README", "W/readme.txt"), KNOWN)
    assert _dsts(placed) == ["README", "readme.txt", "sound/schemes/alley.txt"]


def test_a_file_named_like_a_readme_beside_the_content_stays_with_it():
    placed = place_by_known_files(_files("Mod/609.txt", "Mod/credits.txt"), KNOWN)
    assert _dsts(placed) == ["sound/schemes/609.txt", "sound/schemes/credits.txt"]


def test_nothing_known_nothing_placed():
    assert place_by_known_files(_files("a/05. chiasm - isolated.mp3"), frozenset()) is None


def _pack(path: Path, names, flag=0):
    body, table = b"", b""
    for n in names:
        raw = n.encode("latin-1")
        table += struct.pack("<I", len(raw)) + raw + struct.pack("<II", len(body), 3)
        body += b"abc"
    path.write_bytes(body + table + struct.pack("<IIB", len(names), len(body), flag))


def test_the_packs_and_loose_files_are_read(tmp_path):
    van = tmp_path / "Vampire"
    (van / "sound/music").mkdir(parents=True)
    (van / "sound/music/a.mp3").write_bytes(b"x")
    _pack(van / "pack000.vpk", ["sound/Schemes/Alley.txt", "python\\x.py"])
    _pack(van / "pack010.vpk", ["save", "cfg"], flag=1)     # folders only
    (van / "pack100.vpk").write_bytes(b"\0" * 9)            # empty
    (van / "pack101.vpk").write_bytes(b"not a pack")
    assert vpk_names(van / "pack000.vpk") == ["sound/schemes/alley.txt", "python/x.py"]
    assert game_files(van) == {"sound/schemes/alley.txt", "python/x.py",
                               "sound/music/a.mp3"}


def test_a_damaged_pack_gives_nothing(tmp_path):
    p = tmp_path / "pack000.vpk"
    p.write_bytes(b"\xff" * 20 + struct.pack("<IIB", 50, 0, 0))
    assert vpk_names(p) == []


def test_vtmb_installs_it_there_without_asking(tmp_path):
    g = _game(tmp_path)
    _pack(g._game_path / "Vampire/pack000.vpk",
          ["sound/schemes/alley.txt", "sound/schemes/609.txt"])
    extract = tmp_path / "x/MalkWhispers"
    for rel in ("Readme.txt", "schemes/alley.txt", "schemes/609.txt"):
        (extract / rel).parent.mkdir(parents=True, exist_ok=True)
        (extract / rel).write_text("x")
    log = []

    def ask(*_a):
        pytest.fail("asked")
    out = stage_file_list(g, str(tmp_path / "x"), mod_name="MalkWhispers",
                          on_need_prefix=ask, log_fn=log.append)
    assert sorted(d for _s, d, _f in out) == [
        "Readme.txt", "sound/schemes/609.txt", "sound/schemes/alley.txt"]
    assert any("'sound/'" in line for line in log)


def test_vtmb_still_asks_for_a_new_file(tmp_path):
    g = _game(tmp_path)
    _pack(g._game_path / "Vampire/pack000.vpk", ["sound/schemes/alley.txt"])
    (tmp_path / "x/Pack").mkdir(parents=True)
    (tmp_path / "x/Pack/brand_new.mp3").write_text("x")
    asked = []
    out = stage_file_list(g, str(tmp_path / "x"), mod_name="P",
                          on_need_prefix=lambda *a: asked.append(a) or "sound/music",
                          log_fn=print)
    assert asked and [d for _s, d, _f in out] == ["sound/music/Pack/brand_new.mp3"]
