"""A Replace install must not touch the existing mod folder until the new
files are fully staged.

Real-world trigger (v1.16.0, VTMB): updating CaineCam from an archive whose top
level is ``bin/`` logged "Replacing existing mod folder", deleted the old
folder, and only THEN showed the "no recognised top-level folders" dialog
(on_need_prefix fires mid-staging). Pressing Cancel left the mod gone.
"""
from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

import Utils.mods.mod_install as mi


@pytest.fixture
def no_commit(monkeypatch):
    """Skip everything after the staging/swap step (meta, indexes, modlist)."""
    for name in ("_write_install_meta", "_update_indexes", "_add_to_modlist",
                 "_add_plugins", "_check_nexus_flags_after_install"):
        monkeypatch.setattr(mi, name, lambda *a, **k: None)


def _setup(tmp_path: Path, on_need_prefix):
    game_dir = tmp_path / "game"
    staging = game_dir / "mods"
    old = staging / "CaineCam"
    (old / "bin" / "loader").mkdir(parents=True)
    (old / "meta.ini").write_text("[General]\nversion=1.6.0\n")
    (old / "bin" / "loader" / "cainecam.vtm").write_text("old")

    extract = tmp_path / "extract"
    (extract / "bin" / "loader").mkdir(parents=True)
    (extract / "bin" / "loader" / "cainecam.vtm").write_text("new")

    game = SimpleNamespace(
        get_effective_mod_staging_path=lambda: staging,
        mod_required_top_level_folders={"dlg", "materials"},
    )
    p = mi.PreparedInstall(Path("CaineCam 436 1.7.0.zip"), game,
                           tmp_path / "profile", "CaineCam", extract, extract,
                           None, None, on_need_prefix=on_need_prefix)
    return game_dir, staging, old, p


def _no_swap_leftovers(game_dir: Path, staging: Path) -> bool:
    return not any(d.name.startswith(".mosaic-replace-")
                   for parent in (game_dir, staging) for d in parent.iterdir())


@pytest.mark.parametrize("silent", [True, False])
def test_cancel_at_prefix_prompt_keeps_old_folder(tmp_path, no_commit, silent):
    seen = {}

    def on_need_prefix(required, file_list, mod_name):
        # The old folder must still be there while the user is asked.
        seen["old_present"] = (old / "meta.ini").is_file()
        return None  # Cancel

    game_dir, staging, old, p = _setup(tmp_path, on_need_prefix)
    on_exists = None if silent else (lambda name, conflict: "replace")
    assert mi.finish_install(p, None, log_fn=lambda _m: None,
                             on_exists=on_exists) is None

    assert seen["old_present"] is True
    assert (old / "meta.ini").read_text() == "[General]\nversion=1.6.0\n"
    assert (old / "bin" / "loader" / "cainecam.vtm").read_text() == "old"
    assert _no_swap_leftovers(game_dir, staging)


def test_confirmed_replace_swaps_in_new_files(tmp_path, no_commit):
    game_dir, staging, old, p = _setup(tmp_path, lambda *a: "")  # install as-is
    assert mi.finish_install(p, None, log_fn=lambda _m: None,
                             on_exists=lambda name, conflict: "replace") == "CaineCam"

    assert (old / "bin" / "loader" / "cainecam.vtm").read_text() == "new"
    # The old meta.ini is carried over (then updated by _write_install_meta,
    # stubbed here), so its stamps and notes survive the update.
    assert "version = 1.6.0" in (old / "meta.ini").read_text()
    assert _no_swap_leftovers(game_dir, staging)


def test_swap_failure_puts_old_folder_back(tmp_path, monkeypatch):
    staging = tmp_path / "mods"
    old = staging / "Mod"
    old.mkdir(parents=True)
    (old / "a.txt").write_text("old")
    swap = mi._make_swap_dir(staging)
    new = swap / "new"
    new.mkdir()
    (new / "a.txt").write_text("new")

    _failing_rename(monkeypatch, lambda src, dst: "disk on fire" if src.name == "new" else "")

    with pytest.raises(OSError):
        mi._swap_in_staged(old, new, staging / "Mod", swap)
    assert (old / "a.txt").read_text() == "old"
    assert not swap.exists()


def test_swap_dir_lives_outside_the_staging_root(tmp_path):
    staging = tmp_path / "mods"
    staging.mkdir()
    swap = mi._make_swap_dir(staging)
    try:
        assert swap.parent == tmp_path
        assert os.stat(swap).st_dev == os.stat(staging).st_dev
    finally:
        swap.rmdir()


def _staged(tmp_path):
    """(staging root, installed mod, staged update, scratch folder)"""
    staging = tmp_path / "mods"
    old = staging / "Mod"
    old.mkdir(parents=True)
    (old / "a.txt").write_text("old")
    swap = mi._make_swap_dir(staging)
    (swap / "new").mkdir()
    (swap / "new" / "a.txt").write_text("new")
    return staging, old, swap / "new", swap


def _failing_rename(monkeypatch, fails):
    """os.rename that fails where fails(src, dst) names an error."""
    real = os.rename

    def rename(src, dst, *a, **kw):
        why = fails(Path(src), Path(dst))
        if why:
            raise OSError(18, why, str(src))
        return real(src, dst, *a, **kw)
    monkeypatch.setattr(os, "rename", rename)


def _other_filesystem(swap):
    """Nothing can be renamed out of or into the scratch folder next to the
    staging root, as when the staging root is a mount of its own."""
    return lambda src, dst: "Invalid cross-device link" if (
        (swap in src.parents) != (swap in dst.parents)) else ""


def test_swap_across_filesystems(tmp_path, monkeypatch):
    staging, old, new, swap = _staged(tmp_path)
    _failing_rename(monkeypatch, _other_filesystem(swap))
    mi._swap_in_staged(old, new, old, swap)
    assert (old / "a.txt").read_text() == "new"
    assert _no_swap_leftovers(tmp_path, staging)


def test_a_failed_copy_to_the_other_filesystem_leaves_the_old_folder(tmp_path, monkeypatch):
    staging, old, new, swap = _staged(tmp_path)
    _failing_rename(monkeypatch, _other_filesystem(swap))

    def disk_full(_src, dst, *_a, **_k):
        assert (old / "a.txt").read_text() == "old"     # not touched yet
        Path(dst).mkdir()
        (Path(dst) / "half.txt").write_text("")
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(mi.shutil, "move", disk_full)
    with pytest.raises(OSError, match="No space left"):
        mi._swap_in_staged(old, new, old, swap)
    assert [f.name for f in old.iterdir()] == ["a.txt"]
    assert (old / "a.txt").read_text() == "old"
    assert _no_swap_leftovers(tmp_path, staging)


def test_a_folder_that_cant_be_moved_is_left_alone(tmp_path, monkeypatch):
    staging, old, new, swap = _staged(tmp_path)
    _failing_rename(monkeypatch, lambda src, dst: "Device or resource busy"
                    if src == old else "")
    with pytest.raises(OSError, match="busy") as err:
        mi._swap_in_staged(old, new, old, swap)
    assert not isinstance(err.value, mi._OldFolderKept)
    assert (old / "a.txt").read_text() == "old"
    assert _no_swap_leftovers(tmp_path, staging)


@pytest.mark.parametrize("cross", [False, True])
def test_an_old_folder_that_cant_be_put_back_is_kept(tmp_path, monkeypatch, cross):
    staging, old, new, swap = _staged(tmp_path)
    other = _other_filesystem(swap)
    _failing_rename(monkeypatch, lambda src, dst: "Input/output error"
                    if dst == old else other(src, dst) if cross else "")
    real_move = mi.shutil.move

    def move(src, dst, *a, **kw):
        if Path(dst) == old:
            raise OSError(5, "Input/output error")
        return real_move(src, dst, *a, **kw)
    monkeypatch.setattr(mi.shutil, "move", move)
    with pytest.raises(mi._OldFolderKept) as err:
        mi._swap_in_staged(old, new, old, swap)
    kept = [*tmp_path.glob(".mosaic-replace-*/old/Mod"), *staging.glob(".mosaic-replace-*/old/Mod")]
    assert len(kept) == 1 and str(kept[0]) in str(err.value) and str(old) in str(err.value)
    assert (kept[0] / "a.txt").read_text() == "old"


def test_a_folder_in_the_way_is_not_touched(tmp_path):
    """The name differs in case only, and something has the new one already."""
    staging, old, new, swap = _staged(tmp_path)
    other = staging / "MOD"
    other.mkdir()
    (other / "b.txt").write_text("someone else's")
    with pytest.raises(OSError, match="in the way"):
        mi._swap_in_staged(old, new, other, swap)
    assert [f.name for f in other.iterdir()] == ["b.txt"]
    assert (old / "a.txt").read_text() == "old"
    assert _no_swap_leftovers(tmp_path, staging)


def test_the_log_says_where_the_old_folder_is(tmp_path, no_commit, monkeypatch):
    _game_dir, _staging, _old, p = _setup(tmp_path, lambda *a: "")

    def kept(*_a, **_k):
        raise mi._OldFolderKept("It is kept at /somewhere")
    monkeypatch.setattr(mi, "_swapped_in", kept)
    log: "list[str]" = []
    assert mi.finish_install(p, None, log_fn=log.append) is None
    assert "/somewhere" in log[-1] and "left as it was" not in log[-1]


def test_a_kept_folder_is_not_a_mod(tmp_path, monkeypatch):
    """The old folder had to stay inside the staging root: no scan takes it for
    a mod, and a refresh leaves it where the log says it is."""
    from Utils.archives import bsa_filemap
    from Utils.filemap import read_mod_index, rebuild_mod_index
    from Utils.mods import modlist
    staging = tmp_path / "mods"
    kept = staging / f"{modlist.SCRATCH_PREFIX}ab_12xyz" / "old" / "Old" / "a.txt"
    for f in kept, staging / "Mod" / "b.txt":
        f.parent.mkdir(parents=True)
        f.write_text("x")
    ml = tmp_path / "modlist.txt"
    ml.write_text(f"+Mod\n-{kept.parents[2].name}\n")
    modlist.sync_modlist_with_mods_folder(ml, staging)
    assert ml.read_text() == "+Mod\n"
    assert kept.is_file()

    rebuild_mod_index(tmp_path / "modindex.bin", staging)
    assert not [n for n in read_mod_index(tmp_path / "modindex.bin") if n.startswith(".")]
    scanned = []
    monkeypatch.setattr(bsa_filemap, "_scan_mod_bsas",
                        lambda name, *a: scanned.append(name) or (name, [], 0))
    bsa_filemap.rebuild_bsa_index(tmp_path / "bsa.bin", staging, frozenset({".bsa"}))
    assert scanned == ["Mod"]


@pytest.mark.parametrize("inside", [False, True])
def test_a_refresh_keeps_the_row_of_a_mod_set_aside(tmp_path, inside):
    from Utils.mods.modlist import SCRATCH_PREFIX, sync_modlist_with_mods_folder
    staging = tmp_path / "mods"
    for name in "A", "C", f"{SCRATCH_PREFIX}like mod":
        (staging / name).mkdir(parents=True)
    aside = (staging if inside else tmp_path) / f"{SCRATCH_PREFIX}ab_12xyz" / "old" / "B"
    aside.mkdir(parents=True)
    ml = tmp_path / "modlist.txt"
    rows = f"+A\n+B\n+C\n+{SCRATCH_PREFIX}like mod\n"
    ml.write_text(rows + "+Gone\n")
    sync_modlist_with_mods_folder(ml, staging)
    assert ml.read_text() == rows
    aside.rename(staging / "B")             # put back by hand: as it was
    sync_modlist_with_mods_folder(ml, staging)
    assert ml.read_text() == rows


def test_a_mod_with_a_kept_folder_keeps_its_row(tmp_path, monkeypatch):
    """The same through the real swap, not a hand-made folder."""
    from Utils.mods.modlist import sync_modlist_with_mods_folder
    staging, old, new, swap = _staged(tmp_path)
    _failing_rename(monkeypatch, lambda src, dst: "Input/output error" if dst == old else "")
    with pytest.raises(mi._OldFolderKept):
        mi._swap_in_staged(old, swap / "missing", old, swap)
    monkeypatch.undo()
    ml = tmp_path / "modlist.txt"
    ml.write_text("+Mod\n")
    sync_modlist_with_mods_folder(ml, staging)
    assert ml.read_text() == "+Mod\n"


@pytest.mark.parametrize("new_name", ["Mod", "MOD"])
@pytest.mark.parametrize("start", range(5))
@pytest.mark.parametrize("length", range(5))
def test_a_refresh_during_an_update_keeps_the_row(tmp_path, monkeypatch, start, length,
                                                  new_name):
    """A refresh looks at the folders a few times; the swap starts before look
    *start* and ends *length* looks later. "MOD": the update changes the case."""
    from Utils.mods import modlist
    staging = tmp_path / "mods"
    old = staging / "Mod"
    old.mkdir(parents=True)
    aside = tmp_path / f"{modlist.SCRATCH_PREFIX}ab_12xyz" / "old" / "Mod"
    looks = 0

    def step():
        nonlocal looks
        if looks == start:
            aside.parent.mkdir(parents=True)
            old.rename(aside)
        if looks == start + length:
            (staging / new_name).mkdir()
            aside.parents[1].rename(tmp_path / "discarded")
        looks += 1

    def stepping(real):
        def look(*a):
            step()
            return real(*a)
        return look
    monkeypatch.setattr(modlist, "_mod_folders", stepping(modlist._mod_folders))
    monkeypatch.setattr(modlist, "_set_aside", stepping(modlist._set_aside))
    ml = tmp_path / "modlist.txt"
    ml.write_text("+A_separator\n+Mod\n+B_separator\n")
    modlist.sync_modlist_with_mods_folder(ml, staging)
    while looks <= start + length:
        step()
    modlist.ensure_mod_preserving_position(ml, new_name)        # the install's own step
    modlist.sync_modlist_with_mods_folder(ml, staging)
    rows = ml.read_text().splitlines()
    assert [r for r in rows if "separator" not in r] == [f"+{new_name}"], rows
    assert rows[1] == f"+{new_name}"


def test_a_scratch_folder_that_vanishes_does_not_hide_the_others(tmp_path, monkeypatch):
    """Another update finishes, and cleans up, while the folders are looked at."""
    from Utils.mods import modlist
    staging = tmp_path / "mods"
    staging.mkdir()
    for i in range(3):
        (tmp_path / f"{modlist.SCRATCH_PREFIX}ab_1234{i}" / "old" / f"Mod{i}").mkdir(parents=True)
    real = Path.iterdir
    for gone in range(3):
        def iterdir(self, gone=gone):
            if self.name == "old" and self.parent.name.endswith(str(gone)):
                raise FileNotFoundError(2, "No such file or directory", str(self))
            return real(self)
        monkeypatch.setattr(Path, "iterdir", iterdir)
        assert modlist._set_aside(staging) == {f"Mod{i}" for i in range(3) if i != gone}


def test_a_refresh_waits_for_an_install_writing_the_list(tmp_path):
    import threading

    from Utils.mods import modlist
    (tmp_path / "mods" / "New").mkdir(parents=True)
    ml = tmp_path / "modlist.txt"
    ml.write_text("")
    with modlist._lock_for(ml):
        t = threading.Thread(target=modlist.sync_modlist_with_mods_folder,
                             args=(ml, tmp_path / "mods"))
        t.start()
        t.join(0.2)
        assert t.is_alive()
        ml.write_text("+New\n")
    t.join(5)
    assert ml.read_text() == "+New\n"


def _several_mods(tmp_path, monkeypatch):
    """An archive holding mods One and Two, both installed already."""
    game_dir, staging, _old, p = _setup(tmp_path, lambda *a: "")
    monkeypatch.setattr(mi, "stage_file_list", lambda *a, **k: [("a.txt", "a.txt", False)])
    p.multi_mods = []
    for name in "One", "Two":
        (staging / name).mkdir()
        (staging / name / "a.txt").write_text("old")
        src = p.extract_dir / name
        src.mkdir()
        (src / "a.txt").write_text("new")
        p.multi_mods.append((name, str(src)))
    return game_dir, staging, p


def test_an_archive_with_several_mods_replaces_each(tmp_path, no_commit, monkeypatch):
    game_dir, staging, p = _several_mods(tmp_path, monkeypatch)
    assert mi.finish_install(p, None, log_fn=lambda _m: None) == "One"
    assert [(staging / n / "a.txt").read_text() for n in ("One", "Two")] == ["new", "new"]
    assert _no_swap_leftovers(game_dir, staging)


def test_an_archive_with_several_mods_keeps_one_it_cant_stage(tmp_path, no_commit, monkeypatch):
    game_dir, staging, p = _several_mods(tmp_path, monkeypatch)
    real = mi._copy_file_list

    def copy(files, src, *a, **k):
        if Path(src).name == "Two":
            raise OSError(28, "No space left on device")
        return real(files, src, *a, **k)
    monkeypatch.setattr(mi, "_copy_file_list", copy)
    with pytest.raises(OSError, match="No space left"):
        mi.finish_install(p, None, log_fn=lambda _m: None)
    assert [(staging / n / "a.txt").read_text() for n in ("One", "Two")] == ["new", "old"]
    assert _no_swap_leftovers(game_dir, staging)


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("several", [False, True])
def test_a_new_mod_never_touches_one_another_install_made(tmp_path, no_commit, monkeypatch,
                                                          several, fails):
    """Both install "Fresh" at once; the other one is done first."""
    game_dir, staging, p = _several_mods(tmp_path, monkeypatch)
    p.mod_name = "Fresh"
    p.multi_mods = [("Fresh", p.multi_mods[0][1])] if several else None
    fresh = staging / "Fresh"
    real = mi._copy_file_list

    def copy(*a, **k):
        assert not fresh.exists()           # nothing half done among the mods
        real(*a, **k)
        fresh.mkdir()
        (fresh / "theirs.txt").write_text("theirs")
        if fails:
            raise OSError(28, "No space left on device")
    monkeypatch.setattr(mi, "_copy_file_list", copy)
    try:
        assert mi.finish_install(p, None, log_fn=lambda _m: None) is None
    except OSError as exc:
        assert ("No space left" if fails else "in the way") in str(exc)
    assert [f.name for f in fresh.iterdir()] == ["theirs.txt"]
    assert _no_swap_leftovers(game_dir, staging)


def test_a_new_mod_across_filesystems(tmp_path, monkeypatch):
    staging, _old, new, swap = _staged(tmp_path)
    _failing_rename(monkeypatch, _other_filesystem(swap))
    mi._swap_in_staged(None, new, staging / "Fresh", swap)
    assert (staging / "Fresh" / "a.txt").read_text() == "new"
    assert _no_swap_leftovers(tmp_path, staging)


def test_the_scratch_folder_is_on_the_mods_own_filesystem(tmp_path, monkeypatch):
    staging = tmp_path / "mods"
    staging.mkdir()
    real = os.stat
    monkeypatch.setattr(mi.os, "stat", lambda path, *a, **k: SimpleNamespace(st_dev=1)
                        if path == tmp_path else real(path, *a, **k))
    swap = mi._make_swap_dir(staging)
    monkeypatch.undo()
    assert swap.parent == staging


@pytest.mark.parametrize("several", [False, True])
def test_a_mod_another_install_updated_meanwhile_is_kept(tmp_path, no_commit, monkeypatch,
                                                         several):
    game_dir, staging, p = _several_mods(tmp_path, monkeypatch)
    if not several:
        p.multi_mods, p.mod_name = None, "One"
        (p.extract_dir / "a.txt").write_text("new")
    real, done = mi._copy_file_list, []

    def copy(*a, **k):
        real(*a, **k)
        if not done:
            done.append(1)
            swap = mi._make_swap_dir(staging)
            (swap / "new").mkdir()
            (swap / "new" / "theirs.txt").write_text("theirs")
            mi._swap_in_staged(staging / "One", swap / "new", staging / "One", swap)
    monkeypatch.setattr(mi, "_copy_file_list", copy)
    log: "list[str]" = []
    try:
        assert mi.finish_install(p, None, log_fn=log.append) is None
    except OSError as exc:
        log.append(str(exc))
    assert "meanwhile" in log[-1]
    assert [f.name for f in (staging / "One").iterdir()] == ["theirs.txt"]
    assert _no_swap_leftovers(game_dir, staging)


@pytest.mark.parametrize("unreadable", ["before", "at the swap", "both"])
def test_a_folder_that_cant_be_identified_is_not_replaced(tmp_path, monkeypatch, unreadable):
    staging, old, new, swap = _staged(tmp_path)
    real = os.stat
    failing = False

    def stat(path, *a, **k):
        if failing and path == old:
            raise OSError(5, "Input/output error", str(path))
        return real(path, *a, **k)
    monkeypatch.setattr(mi.os, "stat", stat)
    failing = unreadable != "at the swap"
    old_id = mi._folder_id(old)
    failing = unreadable != "before"
    with pytest.raises(OSError, match="meanwhile"):
        mi._swap_in_staged(old, new, old, swap, old_id=old_id)
    failing = False
    assert (old / "a.txt").read_text() == "old"
    assert _no_swap_leftovers(tmp_path, staging)
