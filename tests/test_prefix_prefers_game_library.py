"""A game's Proton prefix lives in the SAME Steam library as the game. The finder
used to check the default ~/.local/share/Steam first and only then other
libraries, so a stale prefix left there by an earlier install location shadowed
the real one - "Gate To Sovngarde" launched with the wrong prefix (no vcredist, no
real d3dcompiler_47) and Mosaic kept silently reverting the user's fix.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from Utils.wine_proton import steam_finder as sf

APP = "489830"


def _prefix(steam_root: Path) -> Path:
    pfx = steam_root / "steamapps" / "compatdata" / APP / "pfx"
    pfx.mkdir(parents=True)
    return pfx


@pytest.fixture
def libs(tmp_path, monkeypatch):
    default = tmp_path / "default_steam"
    custom = tmp_path / "games"            # a second library, like ~/games/steamapps
    (default / "steamapps").mkdir(parents=True)
    (custom / "steamapps" / "common" / "Skyrim Special Edition").mkdir(parents=True)
    monkeypatch.setattr(sf, "_STEAM_CANDIDATES", [default])
    return default, custom


def test_library_steamapps_for():
    assert sf.library_steamapps_for("/mnt/g/steamapps/common/Game") == Path("/mnt/g/steamapps")
    assert sf.library_steamapps_for(Path("/mnt/g/SteamLibrary/steamapps/common/Game/Sub")) == \
        Path("/mnt/g/SteamLibrary/steamapps")
    assert sf.library_steamapps_for("/games/GOG/Skyrim") is None
    assert sf.library_steamapps_for("/x/common/Game") is None       # 'common' not under steamapps
    assert sf.library_steamapps_for(None) is None and sf.library_steamapps_for("") is None


def test_the_games_own_library_wins_over_a_stale_default_prefix(libs):
    default, custom = libs
    stale, real = _prefix(default), _prefix(custom)
    game = custom / "steamapps" / "common" / "Skyrim Special Edition"
    assert sf.find_prefix(APP, game) == real != stale


def test_without_a_game_path_the_old_order_is_unchanged(libs):
    default, custom = libs
    stale, _real = _prefix(default), _prefix(custom)
    assert sf.find_prefix(APP) == stale


def test_falls_back_when_the_games_library_has_no_prefix_yet(libs):
    default, custom = libs
    only_default = _prefix(default)
    game = custom / "steamapps" / "common" / "Skyrim Special Edition"
    assert sf.find_prefix(APP, game) == only_default


def test_a_game_outside_any_steam_library_uses_the_old_search(libs, tmp_path):
    default, _custom = libs
    stale = _prefix(default)
    assert sf.find_prefix(APP, tmp_path / "GOG" / "Skyrim") == stale


def test_a_symlinked_library_path_still_matches(libs, tmp_path):
    default, custom = libs
    _prefix(default)
    real = _prefix(custom)
    link = tmp_path / "Games"                # like ~/Games -> games/_Games
    link.symlink_to(custom)
    found = sf.find_prefix(APP, link / "steamapps" / "common" / "Skyrim Special Edition")
    assert found is not None and found.resolve() == real.resolve()      # same directory, spelled via the link


def test_no_prefix_anywhere(libs):
    assert sf.find_prefix(APP, libs[1] / "steamapps" / "common" / "Skyrim Special Edition") is None
    assert sf.find_prefix("") is None


def _configured_game(tmp_path, game_path, prefix):
    from Games.base_game import BaseGame

    class TestGame(BaseGame):
        name = "Skyrim Special Edition"
        game_id = "test_prefix_game"
        exe_name = "SkyrimSE.exe"
        steam_id = APP

        @property
        def _paths_file(self):
            return tmp_path / "paths.json"

        def get_mod_data_path(self):
            return None

    (tmp_path / "paths.json").write_text(
        json.dumps({"game_path": str(game_path), "prefix_path": str(prefix)}),
        encoding="utf-8",
    )
    return TestGame()


@pytest.mark.parametrize("configured", ["stale", "correct", "symlink", "non-steam",
                                        "game-copy", "no-local-prefix", "deleted"])
def test_deploy_warns_only_for_stale_saved_steam_prefix(configured, libs, tmp_path):
    from Utils.deploy.deploy_pipeline import _warn_steam_prefix_mismatch
    from Utils.deploy.deploy_warning import DeployWarning
    from Utils.profile.profile_state import merge_profile_settings

    default, custom = libs
    install = custom / "steamapps" / "common" / "Skyrim Special Edition"
    stale = default / "steamapps" / "compatdata" / APP / "pfx"
    if configured != "deleted":
        _prefix(default)
    expected = None if configured == "no-local-prefix" else _prefix(custom)
    saved = stale
    if configured == "correct":
        saved = expected
    elif configured == "symlink":
        stale.rmdir()
        stale.symlink_to(expected, target_is_directory=True)
    elif configured == "non-steam":
        saved = tmp_path / "wine-prefix"
        saved.mkdir()

    game = _configured_game(tmp_path, install, saved)
    if configured == "game-copy":
        copy = tmp_path / "Stock Game"
        copy.mkdir()
        profile = tmp_path / "profiles" / "Modded"
        profile.mkdir(parents=True)
        merge_profile_settings(profile, {"game_path": str(copy)})
        game.set_active_profile_dir(profile)
        assert game.load_paths()
        assert game.get_game_path() == copy

    if configured == "deleted":
        assert game.get_prefix_path() == expected
        assert json.loads(game._paths_file.read_text())["prefix_path"] == str(stale)

    log = []
    _warn_steam_prefix_mismatch(game, log_fn=log.append)
    if configured in {"stale", "game-copy", "deleted"}:
        assert game.pop_deploy_warnings() == [
            DeployWarning("steam_prefix_mismatch", (game.name, str(saved), str(expected)))
        ]
        assert any(str(saved) in line for line in log)
        assert any(str(expected) in line for line in log)
    else:
        assert game.pop_deploy_warnings() == []
        assert log == []


@pytest.mark.parametrize("override", [None, "", "stale"])
def test_switch_to_library_prefix_updates_the_source(override, libs, tmp_path):
    from Utils.profile.profile_state import merge_profile_settings, read_profile_settings

    default, custom = libs
    install = custom / "steamapps" / "common" / "Skyrim Special Edition"
    expected = _prefix(custom)
    stale = _prefix(default)
    global_prefix = tmp_path / "global-prefix" if override else stale
    game = _configured_game(tmp_path, install, global_prefix)
    global_settings = game._read_global_paths()
    global_settings["other_setting"] = "preserved"
    game._paths_file.write_text(json.dumps(global_settings), encoding="utf-8")
    profile_dir = tmp_path / "profiles" / "Modded"
    profile_dir.mkdir(parents=True)
    profile_settings = {"profile_specific_mods": True}
    if override is not None:
        profile_settings["prefix_path"] = str(stale) if override else override
    merge_profile_settings(profile_dir, profile_settings)
    game.set_active_profile_dir(profile_dir)
    assert game.load_paths()
    assert game.steam_prefix_mismatch() == (stale, expected)

    assert game.switch_to_library_prefix(expected)

    assert game.get_prefix_path() == expected
    assert game.steam_prefix_mismatch() is None
    if override:
        profile_settings["prefix_path"] = str(expected)
    else:
        global_settings["prefix_path"] = str(expected)
    assert game._read_global_paths() == global_settings
    assert read_profile_settings(profile_dir) == profile_settings


@pytest.mark.parametrize("response", ["switch", "keep", "busy", "changed", "different-result"])
def test_prefix_switch_from_deploy_result(response, monkeypatch):
    from Utils.deploy.deploy_warning import DeployWarning
    from gui_qt.app_parts.app_deploy import MainWindow
    from gui_qt.overlays.confirm_overlay import ConfirmOverlay

    stale, expected = Path("/old/pfx"), Path("/new/pfx")
    game = Mock(name="game")
    game.name = "Skyrim"
    game.auto_deploy = False
    game.steam_prefix_mismatch.return_value = (stale, expected)
    warning = DeployWarning("steam_prefix_mismatch", (game.name, str(stale), str(expected)))
    window = Mock(
        _gs=SimpleNamespace(game=game, profile="Modded", reassert_active_profile=Mock()),
        _progress_popup=None,
        _pending_install_batches=[],
        _staged_finish_queue=[],
        _deploy_rerun_pending=False,
        _post_deploy_action=None,
        _deploy_done_hooks=[],
        _install_running=False,
        _col_install_running=False,
        _staged_finish_running=False,
    )
    window.tr.side_effect = lambda text: text
    window._format_deploy_warning.side_effect = lambda w: MainWindow._format_deploy_warning(window, w)
    window._offer_library_prefix_switch.side_effect = (
        lambda *args: MainWindow._offer_library_prefix_switch(window, *args)
    )
    show = Mock()
    monkeypatch.setattr(ConfirmOverlay, "show_over", show)

    deploy_game = Mock() if response == "different-result" else game
    MainWindow._on_op_done(window, "deploy", True, [warning, warning], (deploy_game, "Modded"))

    if response == "different-result":
        show.assert_not_called()
    else:
        show.assert_called_once()
        _, _, body, on_done = show.call_args.args
        assert all(arg in body for arg in warning.args)
        if response == "busy":
            window._deploy_running = True
        elif response == "changed":
            window._gs.game = Mock()
        on_done(response != "keep")

    if response == "switch":
        game.switch_to_library_prefix.assert_called_once_with(expected)
        window._start_deploy.assert_called_once_with(game, "Modded")
    else:
        game.switch_to_library_prefix.assert_not_called()
        window._start_deploy.assert_not_called()
