"""Update check for Wabbajack lists installed from the Wabbajack gallery.

The gallery saves a list as <machineURL>.wabbajack and the profile records
that path and the list's version, so the gallery entry is found by file name
(the gallery's title "Fashionista" isn't the list's own name "Fashionista -
Steam") and the versions are compared.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from gui_qt.app_parts.app_updates import (
    _check_wabbajack_gallery_update,
    _wabbajack_gallery_info,
)
from Utils.profile.profile_state import write_wabbajack_modlist_info
from Utils.wabbajack.gallery_updates import gallery_entry_for, gallery_update, newer_version
from Utils.wabbajack.wabbajack_gallery import GalleryModlist

VTMB = "Vampire: The Masquerade - Bloodlines"
SOURCE = "/home/u/.config/MosaicModManager/wabbajack/modlists/Fashionista.wabbajack"
INFO = {"name": "Fashionista - Steam", "version": "2.5.0", "source_file": SOURCE}


def _entry(title, machine, version, game="vtmb"):
    return GalleryModlist(title=title, machine_url=machine, version=version, game=game)


GALLERY = [
    _entry("Fashionista RTX Mod", "FashionistaRTX", "0.1.2"),
    _entry("Fashionista - GOG", "FashionistaGOG", "1.45.0"),
    _entry("Fashionista", "Fashionista", "2.6.0"),
]


def test_entry_is_found_by_file_name_not_title():
    assert gallery_entry_for(INFO, GALLERY, VTMB).machine_url == "Fashionista"
    assert gallery_entry_for({**INFO, "source_file": "/x/Other.wabbajack"}, GALLERY) is None
    assert gallery_entry_for({"name": "Fashionista - Steam"}, GALLERY) is None
    assert gallery_entry_for(None, GALLERY) is None


def test_entry_for_another_game_is_skipped():
    other = [_entry("Fashionista", "Fashionista", "9.0", game="skyrimspecialedition")]
    assert gallery_entry_for(INFO, other, VTMB) is None


@pytest.mark.parametrize("installed, published, expected", [
    ("2.5.0", "2.6.0", True),
    ("2.5.0", "2.5.0", False),
    ("2.5.0", "2.5", False),          # trailing zeros don't count
    ("2.10.0", "2.9.0", False),       # numeric, not text
    ("2.5.0", "2.4.9", False),
    ("beta", "release", True),        # no numbers: only "differs"
    ("2.5.0", "", False),
    ("", "2.6.0", False),             # nothing recorded: can't tell
])
def test_newer_version(installed, published, expected):
    assert newer_version(installed, published) is expected


def test_gallery_update_reports_a_newer_version():
    assert gallery_update(INFO, GALLERY, VTMB) == {
        "name": "Fashionista - Steam", "title": "Fashionista",
        "installed": "2.5.0", "latest": "2.6.0"}
    same = [_entry("Fashionista", "Fashionista", "2.5.0")]
    assert gallery_update(INFO, same, VTMB) is None


def _game(profile_dir):
    return SimpleNamespace(name=VTMB, _active_profile_dir=profile_dir)


def test_only_gallery_profiles_are_checked(tmp_path):
    write_wabbajack_modlist_info(tmp_path, INFO)
    assert _wabbajack_gallery_info(_game(tmp_path))["version"] == "2.5.0"

    nexus = tmp_path / "nexus"
    nexus.mkdir()
    write_wabbajack_modlist_info(nexus, {**INFO, "source_file": "/x/nexus_d8yvch_rev25.wabbajack"})
    assert _wabbajack_gallery_info(_game(nexus)) is None      # Nexus check covers it

    plain = tmp_path / "plain"
    plain.mkdir()
    assert _wabbajack_gallery_info(_game(plain)) is None      # not a Wabbajack profile
    assert _wabbajack_gallery_info(_game(None)) is None


def test_check_reports_and_logs(tmp_path):
    logs = []
    out = _check_wabbajack_gallery_update(_game(tmp_path), INFO, logs.append,
                                          load_gallery=lambda: GALLERY)
    assert out["latest"] == "2.6.0" and out["installed"] == "2.5.0"
    assert "2.6.0 is in the gallery" in logs[-1]


def test_check_is_quiet_when_up_to_date_missing_or_failing(tmp_path):
    logs = []
    same = [_entry("Fashionista", "Fashionista", "2.5.0")]
    assert _check_wabbajack_gallery_update(_game(tmp_path), INFO, logs.append,
                                           load_gallery=lambda: same) is None
    assert "newest in the gallery" in logs[-1]
    assert _check_wabbajack_gallery_update(_game(tmp_path), INFO, logs.append,
                                           load_gallery=lambda: []) is None
    assert "not found in the gallery" in logs[-1]

    def boom():
        raise OSError("offline")
    assert _check_wabbajack_gallery_update(_game(tmp_path), INFO, logs.append,
                                           load_gallery=boom) is None
    assert "offline" in logs[-1]
