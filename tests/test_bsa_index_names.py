"""bsa_index.bin written before BA2 names were read as UTF-8: only the archives
it can be wrong about are read again, and older Mosaic can still use the file."""
import os
from concurrent.futures import ThreadPoolExecutor

import msgpack
import pytest

from Utils.archives import bsa_filemap as bf
from Utils.archives.ba2_writer import Ba2GeneralEntry, write_ba2_entries

EXTS = frozenset({".ba2", ".bsa"})


@pytest.fixture
def old_index(tmp_path):
    """A staging folder and an index of it as Mosaic 1.17.1 wrote it."""
    staging, index = tmp_path / "mods", tmp_path / "bsa_index.bin"
    src = tmp_path / "in.nif"
    src.write_bytes(b"x")
    mods = []
    for mod, name, stored in [("Accents", "meshes/caf\u00e9.nif", "meshes/caf\u00e3\u00a9.nif"),
                              ("Plain", "meshes/a.nif", "meshes/a.nif")]:
        ba2 = staging / mod / "x.ba2"
        ba2.parent.mkdir(parents=True)
        write_ba2_entries(ba2, [Ba2GeneralEntry(name, src, False)], archive_type="GNRL")
        mods.append([mod, [["x.ba2", os.stat(ba2).st_mtime, [stored]]]])
    index.write_bytes(msgpack.packb({"v": 1, "mods": mods}))
    return staging, index


def _paths(index):
    return {mod: archives[0][2] for mod, archives in bf.read_bsa_index(index).items()}


def test_an_old_index_is_brought_up_to_date(old_index):
    staging, index = old_index
    assert bf.bsa_index_outdated(index)
    log = []
    bf.rebuild_bsa_index(index, staging, EXTS, log_fn=log.append)
    assert _paths(index) == {"Accents": ["meshes/caf\u00e9.nif"], "Plain": ["meshes/a.nif"]}
    assert "parsed 1, reused 1" in log[0]
    assert not bf.bsa_index_outdated(index)
    assert msgpack.unpackb(index.read_bytes())["v"] == 1       # older Mosaic reads it

    bf.rebuild_bsa_index(index, staging, EXTS, log_fn=log.append)
    assert "parsed 0, reused 2" in log[1]


def test_changing_one_mod_does_not_hide_that_the_rest_is_old(old_index):
    staging, index = old_index
    bf.update_bsa_index(index, "Plain", staging / "Plain", EXTS)
    assert bf.bsa_index_outdated(index)
    bf.remove_from_bsa_index(index, "Plain")
    assert bf.bsa_index_outdated(index)
    bf.rebuild_bsa_index(index, staging, EXTS)
    assert _paths(index)["Accents"] == ["meshes/caf\u00e9.nif"]


def test_a_new_index_is_current_and_a_missing_one_is_not_outdated(old_index, tmp_path):
    staging, _index = old_index
    new = tmp_path / "new.bin"
    assert not bf.bsa_index_outdated(new)
    bf.update_bsa_index(new, "Accents", staging / "Accents", EXTS)
    assert not bf.bsa_index_outdated(new)


@pytest.mark.parametrize("hidden", [True, False])
def test_the_conflict_build_updates_it(old_index, monkeypatch, hidden):
    from types import SimpleNamespace

    from gui_qt.game_state import GameState
    from Utils import ui_config
    staging, index = old_index
    monkeypatch.setattr(ui_config, "load_hide_bsa_conflicts", lambda: hidden)
    state = SimpleNamespace(staging_dir=lambda: staging, modlist_path=lambda: None)
    log = []
    GameState._build_bsa_conflicts(state, SimpleNamespace(archive_extensions=EXTS), log.append)
    assert _paths(index)["Accents"] == ["meshes/caf\u00e9.nif"], log


def _run_meanwhile(monkeypatch, scanning, meanwhile):
    """Run *meanwhile* while *scanning* (a call that scans "Plain") is at it."""
    import threading
    scan, started, go_on = bf._scan_mod_bsas, threading.Event(), threading.Event()
    first = [True]

    def slow_scan(mod_name, *args):
        if mod_name == "Plain" and first:
            first.clear()
            result = scan(mod_name, *args)
            started.set()
            assert go_on.wait(10)
            return result
        return scan(mod_name, *args)

    monkeypatch.setattr(bf, "_scan_mod_bsas", slow_scan)
    slow = threading.Thread(target=scanning)
    other = threading.Thread(target=meanwhile)
    slow.start()
    assert started.wait(10)
    other.start()
    other.join(5)
    waited = other.is_alive()
    go_on.set()
    slow.join(10)
    other.join(10)
    assert not slow.is_alive() and not other.is_alive()
    assert not waited, "had to wait for the other's scan"


def test_an_install_does_not_bring_old_names_back(old_index, monkeypatch):
    """The install loaded the old index, a rebuild wrote the new one, and the
    install then wrote the old names back, marked as current."""
    staging, index = old_index
    _run_meanwhile(monkeypatch,
                   lambda: bf.update_bsa_index(index, "Plain", staging / "Plain", EXTS),
                   lambda: bf.rebuild_bsa_index(index, staging, EXTS))
    assert not bf.bsa_index_outdated(index)
    assert _paths(index) == {"Accents": ["meshes/caf\u00e9.nif"], "Plain": ["meshes/a.nif"]}


def test_a_rebuild_keeps_what_changed_during_its_scan(old_index, monkeypatch):
    """A mod installed and one removed while the rebuild scans. Removing runs
    on the UI thread, so it must not wait for the scan either."""
    staging, index = old_index

    def install_and_remove():
        (staging / "New").mkdir()
        (staging / "New" / "x.ba2").write_bytes((staging / "Accents" / "x.ba2").read_bytes())
        bf.update_bsa_index(index, "New", staging / "New", EXTS)
        (staging / "Plain").rename(staging.parent / "gone")
        bf.remove_from_bsa_index(index, "Plain")

    _run_meanwhile(monkeypatch, lambda: bf.rebuild_bsa_index(index, staging, EXTS),
                   install_and_remove)
    assert not bf.bsa_index_outdated(index)
    assert _paths(index) == {"Accents": ["meshes/caf\u00e9.nif"], "New": ["meshes/caf\u00e9.nif"]}


def test_nothing_is_scanned_while_the_index_is_locked(old_index, monkeypatch):
    """Removing a mod waits for the lock on the UI thread; also after a change
    during the scan, a rebuild must not look at the mods again while it holds it."""
    staging, index = old_index
    scan, scanned = bf._scan_mod_bsas, []

    def checked_scan(mod_name, *args):
        assert not bf._index_change_lock.locked()
        if mod_name == "Plain" and "New" not in scanned:
            bf.update_bsa_index(index, "New", staging / "Accents", EXTS)
        scanned.append(mod_name)
        return scan(mod_name, *args)

    monkeypatch.setattr(bf, "_scan_mod_bsas", checked_scan)
    with ThreadPoolExecutor(max_workers=1) as one_at_a_time:
        monkeypatch.setattr(bf, "_POOL", one_at_a_time)
        bf.rebuild_bsa_index(index, staging, EXTS)
    assert sorted(scanned) == ["Accents", "New", "Plain"]
    assert sorted(_paths(index)) == ["Accents", "New", "Plain"]
    assert bf._scanning == []


def test_a_mod_installed_while_a_damaged_index_is_rebuilt_is_kept(old_index, monkeypatch):
    staging, index = old_index
    index.write_bytes(b"damaged")
    _run_meanwhile(monkeypatch, lambda: bf.rebuild_bsa_index(index, staging, EXTS),
                   lambda: bf.update_bsa_index(index, "New", staging / "Accents", EXTS))
    assert sorted(_paths(index)) == ["Accents", "New", "Plain"]


def test_an_install_does_not_bring_a_removed_mod_back(old_index, monkeypatch):
    """The install had scanned the mod, which was then removed, and only then
    did the install write its archives to the index."""
    staging, index = old_index

    def remove():
        (staging / "Plain").rename(staging.parent / "gone")
        bf.remove_from_bsa_index(index, "Plain")

    _run_meanwhile(monkeypatch,
                   lambda: bf.update_bsa_index(index, "Plain", staging / "Plain", EXTS), remove)
    assert sorted(_paths(index)) == ["Accents"]


def test_the_install_that_began_last_wins(old_index, monkeypatch):
    staging, index = old_index

    def change_it():
        (staging / "Plain" / "x.ba2").write_bytes((staging / "Accents" / "x.ba2").read_bytes())
        os.utime(staging / "Plain" / "x.ba2", (1, 1))
        bf.update_bsa_index(index, "Plain", staging / "Plain", EXTS)

    _run_meanwhile(monkeypatch,
                   lambda: bf.update_bsa_index(index, "Plain", staging / "Plain", EXTS), change_it)
    assert _paths(index)["Plain"] == ["meshes/caf\u00e9.nif"]


def test_a_mod_can_be_installed_again_after_it_was_removed(old_index):
    staging, index = old_index
    bf.rebuild_bsa_index(index, staging, EXTS)
    bf.remove_from_bsa_index(index, ["Plain"])
    assert sorted(_paths(index)) == ["Accents"]
    bf.update_bsa_index(index, "Plain", staging / "Plain", EXTS)
    assert sorted(_paths(index)) == ["Accents", "Plain"]


@pytest.mark.parametrize("install_ends", ["after", "during"])
def test_a_rebuild_does_not_beat_a_reinstall(old_index, monkeypatch, install_ends):
    """Reinstalled with other contents but the same mtime: the rebuild took the
    old entry over from the index, and beat the install that began before it."""
    staging, index = old_index
    bf.rebuild_bsa_index(index, staging, EXTS)
    ba2 = staging / "Plain" / "x.ba2"
    mtime = os.stat(ba2)
    ba2.write_bytes((staging / "Accents" / "x.ba2").read_bytes())
    os.utime(ba2, ns=(mtime.st_atime_ns, mtime.st_mtime_ns))

    def install():
        bf.update_bsa_index(index, "Plain", staging / "Plain", EXTS)

    def rebuild():
        bf.rebuild_bsa_index(index, staging, EXTS)

    if install_ends == "after":
        _run_meanwhile(monkeypatch, install, rebuild)
    else:                                   # the install ends while the rebuild scans
        import threading
        scan, in_install, rebuilding = bf._scan_mod_bsas, threading.Event(), threading.Event()
        installed = threading.Event()

        def ordered_scan(mod_name, *args):
            if threading.current_thread() is installer:
                in_install.set()
                assert rebuilding.wait(10)
            else:
                rebuilding.set()
                assert installed.wait(10)
            return scan(mod_name, *args)

        monkeypatch.setattr(bf, "_scan_mod_bsas", ordered_scan)
        installer = threading.Thread(target=lambda: (install(), installed.set()))
        rebuilder = threading.Thread(target=rebuild)
        installer.start()
        assert in_install.wait(10)
        rebuilder.start()
        installer.join(10)
        rebuilder.join(10)
        assert not installer.is_alive() and not rebuilder.is_alive()
    assert _paths(index)["Plain"] == ["meshes/caf\u00e9.nif"]
    assert bf._scanning == []


def test_a_rebuild_that_could_not_read_a_mod_does_not_beat_its_install(old_index, monkeypatch):
    staging, index = old_index
    scan = bf._scan_mod_bsas

    def rebuild():
        monkeypatch.setattr(bf, "_scan_mod_bsas", lambda mod, *args: (mod, [], 0))
        bf.rebuild_bsa_index(index, staging, EXTS)
        monkeypatch.setattr(bf, "_scan_mod_bsas", scan)

    _run_meanwhile(monkeypatch,
                   lambda: bf.update_bsa_index(index, "Plain", staging / "Plain", EXTS), rebuild)
    assert _paths(index) == {"Plain": ["meshes/a.nif"]}


def test_an_older_rebuild_does_not_overwrite_a_newer_one(old_index, monkeypatch):
    """Files changed by hand, and Refresh again while the first still scans."""
    staging, index = old_index

    def rebuild():
        bf.rebuild_bsa_index(index, staging, EXTS)

    def change_and_rebuild():
        (staging / "Plain").rename(staging / "Renamed")
        rebuild()
        bf.remove_from_bsa_index(index, "Accents")      # after the newer rebuild

    _run_meanwhile(monkeypatch, rebuild, change_and_rebuild)
    assert _paths(index) == {"Renamed": ["meshes/a.nif"]}
    rebuild()                                           # the next one counts again
    assert sorted(_paths(index)) == ["Accents", "Renamed"]


@pytest.mark.parametrize("hidden", [True, False])
def test_refresh_finds_archives_changed_by_hand(old_index, monkeypatch, hidden):
    """Refresh re-read the loose files only: an archive put into a mod by hand
    never got into the index, and a deleted one stayed (StoryWealth: 33 missing)."""
    from types import SimpleNamespace

    from gui_qt.game_state import GameState
    from Utils import ui_config
    staging, index = old_index
    bf.rebuild_bsa_index(index, staging, EXTS)
    monkeypatch.setattr(ui_config, "load_hide_bsa_conflicts", lambda: hidden)
    state = SimpleNamespace(staging_dir=lambda: staging, modlist_path=lambda: None)
    game = SimpleNamespace(archive_extensions=EXTS)
    (staging / "Plain" / "x.ba2").rename(staging / "Accents" / "y.ba2")

    GameState._build_bsa_conflicts(state, game, print)
    assert sorted(_paths(index)) == ["Accents", "Plain"]            # not on every build
    GameState._build_bsa_conflicts(state, game, print, rescan_index=True)
    assert {a[0] for a in bf.read_bsa_index(index)["Accents"]} == {"x.ba2", "y.ba2"}
    assert "Plain" not in bf.read_bsa_index(index)


def test_refresh_reaches_the_archive_index(monkeypatch):
    from types import SimpleNamespace

    from gui_qt.game_state import GameState
    from Utils.deploy import deploy_pipeline
    monkeypatch.setattr(deploy_pipeline, "_build_filemap_for_game",
                        lambda *a, **k: (0, {}, {}, {}))
    seen = []

    class Stop(Exception):
        pass

    def build_bsa(_game, _log, rescan_index=False):
        seen.append(rescan_index)
        raise Stop

    state = SimpleNamespace(game=object(), profile="p", _build_bsa_conflicts=build_bsa)
    for rescan in (True, False):
        with pytest.raises(Stop):
            GameState.build_conflicts(state, rescan_index=rescan)
    assert seen == [True, False]


@pytest.mark.parametrize("hidden", [True, False])
def test_refresh_makes_a_missing_index(old_index, tmp_path, monkeypatch, hidden):
    from types import SimpleNamespace

    from gui_qt.game_state import GameState
    from Utils import ui_config
    staging, index = old_index
    index.rename(tmp_path / "away.bin")
    monkeypatch.setattr(ui_config, "load_hide_bsa_conflicts", lambda: hidden)
    state = SimpleNamespace(staging_dir=lambda: staging, modlist_path=lambda: None)
    game = SimpleNamespace(archive_extensions=EXTS)
    GameState._build_bsa_conflicts(state, game, print)
    assert not index.exists()
    GameState._build_bsa_conflicts(state, game, print, rescan_index=True)
    assert sorted(_paths(index)) == ["Accents", "Plain"]
