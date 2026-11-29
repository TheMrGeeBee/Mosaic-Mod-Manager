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
