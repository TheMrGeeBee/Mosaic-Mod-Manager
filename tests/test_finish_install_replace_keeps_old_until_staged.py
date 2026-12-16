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

    def boom(*_a, **_k):
        raise OSError("disk on fire")
    monkeypatch.setattr(mi.shutil, "move", boom)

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
