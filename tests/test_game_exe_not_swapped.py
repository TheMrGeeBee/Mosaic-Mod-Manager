"""A game without a launcher is started through its script extender without
renaming the game's exe: Starfield, Skyrim VR and Fallout 4 VR.

The launcher swap renamed the game itself to <game>.bak. vkd3d-proton picks its
Starfield settings by exe name, so Starfield stayed on a white screen; SKSE's
loader refuses to run under the name of the exe it looks for. Now the exe keeps
its name and Play starts the loader: through Steam when its Proton does that by
itself (GE-Proton and Proton-CachyOS, Starfield only), directly otherwise.
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from Games.Bethesda.fallout_4vr import Fallout_4VR
from Games.Bethesda.skyrim_se import SkyrimSE
from Games.Bethesda.skyrim_vr import SkyrimVR
from Games.Bethesda.starfield import Starfield
from Utils.deploy.deploy import _move_runtime_files, _write_deploy_snapshot
from Utils.exe_launch import exe_launch
from Utils.steam import launch_options
from Utils.wine_proton import steam_finder

GAME = b"REAL GAME EXECUTABLE" * 64
FIX = "mapping = {'1716740': ('Starfield.exe', 'sfse_loader.exe')}"     # GE's, shortened
LOADERS = {      # what each loader calls itself
    Starfield: b"sfse_loader", SkyrimVR: b"skse64_loader", Fallout_4VR: b"F4SEVR_LOADER"}


def _make(cls, tmp_path, monkeypatch):
    root = tmp_path / cls.__name__
    root.mkdir()
    g = object.__new__(cls)
    g._game_path = root
    g._prefix_path = tmp_path / "compatdata" / g.steam_id / "pfx"
    g._prefix_path.mkdir(parents=True)
    (g._prefix_path / "user.reg").write_text("")
    g._script_extender_swap = True          # what every existing setup has saved
    monkeypatch.setattr(g, "uses_game_copy", lambda: False)
    g.exe = root / g.exe_name
    g.bak = g.exe.with_suffix(".bak")
    g.loader = root / g._script_extender_exe
    g.new_loader = b"MZ new " + LOADERS[cls]
    g.old_loader = b"MZ old " + LOADERS[cls]
    g.exe.write_bytes(GAME)
    g.loader.write_bytes(g.new_loader)
    return g


@pytest.fixture(params=list(LOADERS), ids=lambda c: c.__name__)
def game(request, tmp_path, monkeypatch):
    return _make(request.param, tmp_path, monkeypatch)


@pytest.fixture
def starfield(tmp_path, monkeypatch):
    return _make(Starfield, tmp_path, monkeypatch)


def _swapped(g):
    """The state a deploy by an older Mosaic left behind."""
    g.exe.rename(g.bak)
    g.exe.write_bytes(g.new_loader)


def _sfse_ini(g, text):
    ini = g._game_path / "Data" / "SFSE" / "sfse.ini"
    ini.parent.mkdir(parents=True)
    ini.write_text(text, encoding="utf-8")
    return ini


def _ignore(_m):
    pass


HOOKS = ["swap_launcher", "pre_launch_repair", "_restore_launcher"]


# -- deploy, restore, launch ------------------------------------------------

def test_deploy_leaves_the_exe_alone_with_the_swap_on(game):
    game.swap_launcher(_ignore)
    assert game.exe.read_bytes() == GAME
    assert not game.bak.exists()
    assert not (game._game_path / "Data").exists()


@pytest.mark.parametrize("hook", HOOKS)
@pytest.mark.parametrize("deployed", ["same", "updated", "gone"])
def test_an_old_swap_is_undone(game, hook, deployed):
    """Also when the extender was updated or removed since: the exe is then a
    loader, but not the one in the game folder."""
    _swapped(game)
    if deployed != "same":
        game.exe.write_bytes(game.old_loader)
    if deployed == "gone":
        game.loader.rename(game._game_path.parent / "elsewhere.exe")
    getattr(game, hook)(_ignore)
    assert game.exe.read_bytes() == GAME
    assert not game.bak.exists()


@pytest.mark.parametrize("hook", HOOKS)
def test_a_missing_exe_comes_back(game, hook):
    game.exe.rename(game.bak)
    getattr(game, hook)(_ignore)
    assert game.exe.read_bytes() == GAME


@pytest.mark.parametrize("hook", HOOKS)
def test_an_updated_exe_is_not_replaced_by_the_old_backup(game, hook):
    """Steam updated the game while it was swapped: the .bak is the old build."""
    _swapped(game)
    game.exe.write_bytes(b"NEW BUILD" * 99)
    logs = []
    getattr(game, hook)(logs.append)
    assert game.exe.read_bytes() == b"NEW BUILD" * 99
    assert game.bak.read_bytes() == GAME
    assert any("kept it" in m for m in logs)


@pytest.mark.parametrize("hook", HOOKS)
def test_a_backup_that_is_a_loader_never_replaces_the_exe(game, hook):
    game.bak.write_bytes(game.old_loader)
    logs = []
    getattr(game, hook)(logs.append)
    assert game.exe.read_bytes() == GAME
    assert any("WARNING" in m for m in logs)


def test_restore_keeps_a_backup_it_left_alone_in_the_game_folder(game, tmp_path):
    """The swap came after the deploy snapshot, so the sweep for new files that
    ends a Restore took the kept .bak for one and moved it to Root_Folder/."""
    root, dest = game._game_path, tmp_path / "Root_Folder"
    snap = tmp_path / "snapshot.txt"
    _write_deploy_snapshot(root, snap, exclude_dirs={"Data"})
    _swapped(game)
    game.exe.write_bytes(b"NEW BUILD" * 99)
    (root / "new.log").write_bytes(b"made by the game")

    game._restore_launcher(_ignore)
    _move_runtime_files(root, snap, dest, exclude_dirs={"Data"},
                        restore_whitelist=game.restore_whitelist_matcher())
    assert game.bak.read_bytes() == GAME
    assert (dest / "new.log").is_file() and not (dest / game.bak.name).exists()


@pytest.mark.parametrize("hook", ["swap_launcher", "pre_launch_repair"])
@pytest.mark.parametrize("swapped", [True, False])
def test_sfse_is_pointed_back_at_the_exe(starfield, hook, swapped):
    ini = _sfse_ini(starfield, "[Loader]\nRuntimeName=Starfield.bak\n")
    if swapped:
        _swapped(starfield)
    getattr(starfield, hook)(_ignore)
    assert "RuntimeName=Starfield.exe" in ini.read_text()


def test_somebodys_own_sfse_ini_is_left_alone(starfield):
    ini = _sfse_ini(starfield, "[Debug]\nWriteMinidumps=1\n")
    starfield.swap_launcher(_ignore)
    assert ini.read_text() == "[Debug]\nWriteMinidumps=1\n"


def test_the_setting_is_hidden_exactly_where_the_exe_is_the_game():
    from Games.Bethesda.fallout_4 import Fallout_4
    for cls in LOADERS:
        assert not cls.has_launcher_to_swap, cls
    for cls in (SkyrimSE, Fallout_4):
        assert cls.has_launcher_to_swap, cls


# -- Play -------------------------------------------------------------------

@pytest.fixture
def play(game, tmp_path, monkeypatch):
    """play(mode, proton) -> how the game was started.
    proton: "ge" (has Starfield's fix), "valve", or None (Steam's is unknown)."""
    calls = []
    game.steam_options = ""
    monkeypatch.setattr(exe_launch, "effective_steam_id", lambda g: g.steam_id)
    monkeypatch.setattr(exe_launch, "heroic_app_names_for_launch", lambda _g: ["x"])
    monkeypatch.setattr(exe_launch, "lutris_slugs_for_launch", lambda _g: ["x"])
    monkeypatch.setattr(exe_launch, "launch_via_steam", lambda sid, _l: calls.append(("steam", sid)))
    monkeypatch.setattr(exe_launch, "launch_via_heroic", lambda *_a: calls.append("heroic") or True)
    monkeypatch.setattr(exe_launch, "launch_via_lutris", lambda *_a: calls.append("lutris") or True)
    monkeypatch.setattr(launch_options, "steam_launch_options", lambda _id: game.steam_options)

    def start(p, _g, _l=None, steam_options_app=None, play_settings_key=None,
              didnt_open=None):
        calls.append((p.name, steam_options_app, play_settings_key))
        if isinstance(run.starts, Exception):
            raise run.starts
        return run.starts
    monkeypatch.setattr(exe_launch, "launch_exe_via_proton", start)

    def run(mode="auto", proton="ge", steam_install=True, starts=True):
        run.starts = starts
        script = None
        if proton:
            script = tmp_path / proton / "proton"
            script.parent.mkdir(exist_ok=True)
            if proton == "ge":
                fixes = script.parent / "protonfixes" / "gamefixes-steam"
                fixes.mkdir(parents=True, exist_ok=True)
                (fixes / "1716740.py").write_text(FIX, encoding="utf-8")
        monkeypatch.setattr(steam_finder, "find_proton_for_game", lambda _id: script)
        monkeypatch.setattr(exe_launch, "load_launch_mode", lambda *_a: mode)
        monkeypatch.setattr(exe_launch, "game_is_steam_install", lambda _g: steam_install)
        monkeypatch.setattr(exe_launch, "game_is_heroic_install", lambda _g: not steam_install)
        calls.clear()
        run.log = []
        exe_launch.launch_game(game, log_fn=run.log.append)
        return calls
    return run


def _direct(game, steam=True):
    return [(game.loader.name, game.steam_id if steam else None, game.exe.name)]


@pytest.mark.parametrize("mode", ["auto", "steam"])
def test_steam_is_used_only_when_its_proton_starts_the_loader(play, game, mode):
    assert play(mode, "ge") == (
        [("steam", game.steam_id)] if isinstance(game, Starfield) else _direct(game))
    assert play(mode, "valve") == _direct(game)


@pytest.mark.parametrize("options, disabled", [
    ("PROTONFIXES_DISABLE=1 %command%", True), ("PROTONFIXES_DISABLE=0 %command%", False)])
def test_a_fix_turned_off_in_the_launch_options_doesnt_count(play, game, options, disabled):
    game.steam_options = options
    steam = isinstance(game, Starfield) and not disabled
    assert play("auto", "ge") == ([("steam", game.steam_id)] if steam else _direct(game))


def test_a_broken_fix_link_counts_as_no_fix(starfield, tmp_path, monkeypatch):
    fixes = tmp_path / "ge" / "protonfixes" / "gamefixes-steam"
    fixes.mkdir(parents=True)
    monkeypatch.setattr(steam_finder, "find_proton_for_game", lambda _id: tmp_path / "ge" / "proton")
    monkeypatch.setattr(launch_options, "steam_launch_options", lambda _id: None)
    (fixes / "22330.py").write_text(FIX, encoding="utf-8")
    link = fixes / "1716740.py"
    link.symlink_to(fixes / "22330.py")
    assert exe_launch._steam_starts_loader("1716740", starfield.loader)
    (fixes / "22330.py").rename(fixes / "moved.py")
    assert not exe_launch._steam_starts_loader("1716740", starfield.loader)


@pytest.mark.parametrize("mode", ["heroic", "lutris", "auto"])
def test_another_launcher_never_skips_the_loader(play, game, mode):
    assert play(mode, "ge", steam_install=False) == _direct(game, steam=False)


def test_an_unknown_proton_doesnt_skip_the_loader(play, game):
    assert play("auto", None) == _direct(game)


@pytest.mark.parametrize("starts", [False, OSError("no such file")])
@pytest.mark.parametrize("mode, steam_install, launcher", [
    ("auto", True, "steam"), ("steam", True, "steam"), ("auto", False, "heroic"),
    ("heroic", False, "heroic"), ("lutris", False, "lutris")])
def test_the_launcher_takes_over_when_the_loader_cant_be_started(
        play, game, starts, mode, steam_install, launcher):
    calls = play(mode, "valve", steam_install=steam_install, starts=starts)
    assert calls == [*_direct(game, steam=steam_install),
                     ("steam", game.steam_id) if launcher == "steam" else launcher]
    assert any("WITHOUT" in m for m in play.log)


def test_without_the_extender_the_game_goes_through_steam(play, game):
    game.loader.rename(game._game_path / "other.exe")
    assert play("auto", "valve") == [("steam", game.steam_id)]


def test_direct_mode_starts_the_loader(play, game):
    assert play("none", "ge") == _direct(game, steam=False)


def test_picking_the_loader_in_the_dropdown_starts_the_game(game):
    """It then gets Proton's full setup: "runinprefix" leaves DXVK/vkd3d out."""
    assert exe_launch._starts_the_game(game, game.loader)
    assert not exe_launch._starts_the_game(game, game._game_path / "xEdit.exe")
    skyrim = object.__new__(SkyrimSE)
    skyrim._game_path = game._game_path
    (game._game_path / "skse64_loader.exe").write_bytes(b"MZ")
    assert not exe_launch._starts_the_game(skyrim, game._game_path / "skse64_loader.exe")


# -- the settings a direct start uses ---------------------------------------

@pytest.fixture
def direct(game, tmp_path, monkeypatch):
    """direct(play=, steam=) -> (command, env) of a start of the loader."""
    script = tmp_path / "valve" / "proton"
    script.parent.mkdir()
    started = []
    monkeypatch.setattr(exe_launch, "_launch_mode_path", lambda _g: tmp_path / "mode.json")
    monkeypatch.setattr(exe_launch, "get_exe_args_path", lambda: tmp_path / "args.json")
    monkeypatch.setattr(exe_launch, "effective_steam_id", lambda g: g.steam_id)
    monkeypatch.setattr(steam_finder, "find_proton_for_game", lambda _id: script)
    monkeypatch.setattr(steam_finder, "find_steam_root_for_proton_script", lambda _s: tmp_path)
    monkeypatch.setattr(steam_finder, "proton_run_command",
                        lambda _s, verb, exe, env=None: [verb, exe])
    monkeypatch.setattr(exe_launch, "spawn_process_watched",
                        lambda cmd, env=None, **_kw: started.append((cmd, env)) or True)

    def run(play=True, steam=None):
        monkeypatch.setattr(launch_options, "steam_launch_options", lambda _id: steam)
        started.clear()
        run.ok = exe_launch.launch_exe_via_proton(
            game.loader, game, steam_options_app=game.steam_id if play else None,
            play_settings_key=game.exe.name if play else None)
        return started[0] if started else None
    return run


def test_play_uses_the_settings_saved_for_the_game(direct, game):
    exe_launch.save_exe_args(game, game.exe.name, "-game")
    exe_launch.save_launch_options(game, game.exe.name, "WHO=game %command%")
    cmd, env = direct()
    assert cmd == ["run", str(game.loader), "-game"]
    assert env["WHO"] == "game"
    # The dropdown entry has settings of its own.
    cmd, env = direct(play=False)
    assert cmd == ["run", str(game.loader)]
    assert "WHO" not in env


def test_launch_options_loader_then_steam_then_game(direct, game):
    exe_launch.save_launch_options(game, game.exe.name, "WHO=game %command%")
    assert direct(steam="WHO=steam %command%")[1]["WHO"] == "steam"
    exe_launch.save_launch_options(game, game.loader.name, "WHO=loader %command%")
    exe_launch.save_exe_args(game, game.exe.name, "-game")
    exe_launch.save_exe_args(game, game.loader.name, "-loader")
    cmd, env = direct(steam="WHO=steam %command%")
    assert env["WHO"] == "loader"
    assert cmd == ["run", str(game.loader), "-loader"]


def test_a_direct_start_reports_whether_it_started(direct, game, tmp_path, monkeypatch):
    assert direct() and direct.ok is True
    exe_launch.save_exe_args(game, game.loader.name, 'an "open quote')
    assert direct() is None and direct.ok is False
    exe_launch.save_exe_args(game, game.loader.name, "")
    exe_launch.save_proton_override(game, game.loader.name, "Proton that was removed")
    monkeypatch.setattr(steam_finder, "find_any_installed_proton", lambda *_a: None)
    monkeypatch.setattr(steam_finder, "list_installed_proton", lambda: [])
    assert direct() is None and direct.ok is False
    exe_launch.save_proton_override(game, game.loader.name, "")
    monkeypatch.setattr(steam_finder, "find_proton_for_game", lambda _id: None)
    assert direct() is None and direct.ok is False
    game._prefix_path = tmp_path / "never started"
    assert direct() is None and direct.ok is False


def test_spawning_reports_whether_it_started(tmp_path):
    spawn = exe_launch.spawn_process_watched
    assert spawn(["true"], label="t") is True
    assert spawn([str(tmp_path / "missing")], label="t") is False
    # A clean exit is a loader that did its job; one still running is the game.
    assert spawn(["true"], label="t", early_exit_secs=20) is True
    assert spawn(["sleep", "2"], label="t", early_exit_secs=0.2) is True
    assert spawn(["false"], label="t", early_exit_secs=20) is False


@pytest.fixture
def real_play(starfield, tmp_path, monkeypatch):
    """real_play(launch options, what Proton runs, the user's answer to "did it
    fail to open?") -> did Steam take over? run.asked counts the questions. With real processes; only the Proton command itself is a stand-in."""
    g, steam = starfield, []
    monkeypatch.setattr(exe_launch, "_launch_mode_path", lambda _g: tmp_path / "mode.json")
    monkeypatch.setattr(exe_launch, "get_exe_args_path", lambda: tmp_path / "args.json")
    monkeypatch.setattr(exe_launch, "effective_steam_id", lambda g: g.steam_id)
    monkeypatch.setattr(exe_launch, "heroic_app_names_for_launch", lambda _g: [])
    monkeypatch.setattr(exe_launch, "game_is_steam_install", lambda _g: True)
    monkeypatch.setattr(exe_launch, "launch_via_steam", lambda sid, _l: steam.append(sid))
    monkeypatch.setattr(steam_finder, "find_proton_for_game", lambda _id: tmp_path / "p" / "proton")
    monkeypatch.setattr(steam_finder, "find_steam_root_for_proton_script", lambda _s: tmp_path)

    def run(options, proton, answer=None):
        run.asked = 0

        def didnt_open():
            run.asked += 1
            return answer
        monkeypatch.setattr(launch_options, "steam_launch_options", lambda _id: options)
        monkeypatch.setattr(steam_finder, "proton_run_command", lambda *_a, **_kw: ["sh", "-c", proton])
        steam.clear()
        run.log = []
        exe_launch.launch_game(g, log_fn=run.log.append,
                               didnt_open=None if answer is None else didnt_open)
        return bool(steam)
    return run


def test_a_wrapper_that_fails_before_proton_hands_over_to_steam(real_play, tmp_path):
    ran = tmp_path / "proton-ran"
    assert not real_play("%command%", f"touch '{ran}'")
    assert ran.exists()
    assert real_play("sh -c 'echo broken >&2; exit 3' %command%", "true")
    # The reason is in the log before the warning that says "see above".
    said = "\n".join(real_play.log)
    assert 0 < said.index("exited with code 3") < said.index("broken\n") < said.index("WITHOUT")


# A wrapper that puts the game in the background, then fails.
BACKGROUND = """sh -c '"$@" & exit 3' sh %command%"""
OWN_SESSION = """sh -c 'setsid "$@" & exit 3' sh %command%"""


@pytest.mark.parametrize("wrapper", [BACKGROUND, OWN_SESSION])
def test_a_game_left_running_is_not_started_twice(real_play, monkeypatch, wrapper):
    monkeypatch.setattr(exe_launch, "_EARLY_EXIT_SECS", 0.5)
    assert not real_play(wrapper, "sleep 3")
    assert any("second time" in m for m in real_play.log)
    assert not any("WITHOUT" in m for m in real_play.log)
    assert not real_play(wrapper, "sleep 3", answer=False) and real_play.asked == 1
    # The user sees that nothing opened: then it isn't left at that.
    assert real_play(wrapper, "sleep 3", answer=True) and real_play.asked == 1


def test_leftovers_that_finish_dont_block_the_hand_over(real_play):
    assert real_play(BACKGROUND, "sleep 0.5", answer=False) and real_play.asked == 0


@pytest.mark.parametrize("scan", ["exit 1", "true", "grep-is-missing x; [ $? -le 2 ] || exit 1; echo checked"])
def test_no_second_start_when_it_cant_be_checked(real_play, monkeypatch, scan):
    monkeypatch.setattr(exe_launch, "_LAUNCH_SCAN", scan)
    assert not real_play("sh -c 'exit 3' %command%", "true")
    assert not real_play("sh -c 'exit 3' %command%", "true", answer=False)
    assert real_play("sh -c 'exit 3' %command%", "true", answer=True)


def test_no_second_start_when_the_check_cant_run(real_play, monkeypatch):
    def broken(*_a, **_kw):
        raise OSError("no sh")
    monkeypatch.setattr(exe_launch.subprocess, "run", broken)
    assert not real_play("sh -c 'exit 3' %command%", "true")


# A process that hides its environment, as one with file capabilities does.
HIDE = ("import ctypes, sys, time; ctypes.CDLL(None).prctl(4, 0, 0, 0, 0); "
        "open(sys.argv[1], 'w').close(); time.sleep(float(sys.argv[2]))")


def _hidden(ready, secs):
    proc = subprocess.Popen([sys.executable, "-c", HIDE, str(ready), str(secs)])
    while not ready.exists():
        time.sleep(0.01)
    return proc


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every environment")
def test_a_process_that_hides_its_environment_may_be_the_game(tmp_path, monkeypatch):
    monkeypatch.setattr(exe_launch, "_EARLY_EXIT_SECS", 0.3)
    older = _hidden(tmp_path / "older", 20)
    try:
        before = exe_launch._scan_launch("an-id")
        assert f"hidden /proc/{older.pid}" in before[1]
        # The one that was there already doesn't count, a new one does.
        monkeypatch.setattr(exe_launch, "_scan_launch", lambda *_a: before)
        assert not exe_launch._launch_left_running("an-id", before)
        monkeypatch.undo()
        monkeypatch.setattr(exe_launch, "_EARLY_EXIT_SECS", 0.3)
        newer = _hidden(tmp_path / "newer", 20)
        try:
            assert exe_launch._launch_left_running("an-id", before)
        finally:
            newer.kill()
            newer.wait()
    finally:
        older.kill()
        older.wait()


@pytest.mark.parametrize("answer", [True, False])
def test_play_asks_on_the_ui_thread_and_waits(monkeypatch, answer):
    from gui_qt.app import MainWindow
    from gui_qt.overlays.confirm_overlay import ConfirmOverlay
    shown = []

    def show_over(_host, title, body, on_done, **_kw):
        shown.append((title, body))
        threading.Timer(0.05, on_done, [answer]).start()
    monkeypatch.setattr(ConfirmOverlay, "show_over", show_over)
    win = SimpleNamespace(tr=lambda s: s)
    win._didnt_open_ask = SimpleNamespace(emit=lambda p: MainWindow._on_didnt_open_ask(win, p))
    assert MainWindow._ask_didnt_open(win, "Starfield") is answer
    assert shown[0][0] == "Did Starfield open?"


@pytest.mark.parametrize("keys, starts_again", [
    (["Key_Return"], False), (["Key_Escape"], False), (["Key_Tab", "Key_Return"], True)])
def test_a_stray_enter_doesnt_start_a_second_copy(monkeypatch, keys, starts_again):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QWidget

    from gui_qt.app import MainWindow
    from gui_qt.overlays.confirm_overlay import ConfirmOverlay
    app = QApplication.instance() or QApplication([])
    host, made = QWidget(), []
    host.resize(800, 500)
    host.show()
    host.activateWindow()
    monkeypatch.setattr(ConfirmOverlay, "show_over",
                        lambda _h, *a, **kw: made.append(ConfirmOverlay(host, *a, **kw)))
    payload = {"game": "Starfield", "result": None, "event": threading.Event()}
    MainWindow._on_didnt_open_ask(SimpleNamespace(tr=lambda s: s), payload)
    app.processEvents()
    for key in keys:
        QTest.keyClick(made[0].focusWidget() or made[0], getattr(Qt.Key, key))
    app.processEvents()
    assert payload["event"].is_set() and payload["result"] is starts_again
    host.close()
