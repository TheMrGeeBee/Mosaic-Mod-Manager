"""Migrate name-keyed per-mod state when a mod is renamed.

Tkinter-free port of the disk-backed half of gui/modlist_panel.py
`_migrate_mod_name_state` (6618-6690): strip prefixes, disabled plugins,
excluded mod files and mod notes are all keyed by mod name in the profile's
state files — a rename must re-key them or the settings silently detach from
the mod. (modindex.bin migration lives in Utils.filemap.rename_in_mod_index;
the in-memory renderer sets are Tk-only and rebuilt on reload in Qt.)
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from Utils.profile.profile_state import (
    read_disabled_plugins,
    read_excluded_mod_files,
    read_mod_locks,
    read_mod_notes,
    read_mod_strip_prefixes,
    write_disabled_plugins,
    write_excluded_mod_files,
    write_mod_locks,
    write_mod_notes,
    write_mod_strip_prefixes,
)


def rename_mod_folders(staging_root: Path, renames: "list[tuple[str, str]]",
                       replacing: "Sequence[str]" = ()) -> "Path | None":
    """Rename mod folders, all or none, setting the *replacing* ones aside first.
    Nothing is deleted: returns the folder the replaced ones are in now, under
    their own names (None without any); :func:`drop_aside` is for afterwards.

    Raises OSError with every folder back under its old name. If one couldn't be
    put back, the message says where it is."""
    from Utils.mods.mod_install import _make_swap_dir, _move_into_place, _place_lock
    with _place_lock:
        aside = None
        if replacing:
            aside = _make_swap_dir(staging_root) / "old"
            aside.mkdir()
        moves = [(staging_root / name, aside / name) for name in replacing]
        moves += [(staging_root / old, staging_root / new) for old, new in renames]
        done: "list[tuple[Path, Path]]" = []
        try:
            for src, dst in moves:
                _move_into_place(src, dst)
                done.append((src, dst))
        except OSError as exc:
            stuck = []
            for src, dst in reversed(done):
                try:
                    _move_into_place(dst, src)
                except OSError:
                    stuck.append(f"'{src.name}' is now at {dst}")
            drop_aside(aside)
            if stuck:
                raise OSError(f"{exc}; {'; '.join(stuck)}") from exc
            raise
        return aside


def drop_aside(aside: "Path | None") -> bool:
    """Remove the scratch folder of :func:`rename_mod_folders`, only when empty.
    False when something is still in it."""
    if aside is not None:
        try:
            aside.rmdir()
            aside.parent.rmdir()
        except OSError:
            return False
    return True


def migrate_mod_state(profile_dir: Path | None, old_name: str,
                      new_name: str, log_fn=None) -> None:
    """Re-key every disk-backed per-mod setting from *old_name* to *new_name*.
    Settings absent for the old name are left untouched."""
    log = log_fn or (lambda m: None)
    if profile_dir is None or not old_name or not new_name:
        return
    for reader, writer, label in (
            (read_mod_strip_prefixes, write_mod_strip_prefixes, "strip prefixes"),
            (read_disabled_plugins, write_disabled_plugins, "disabled plugins"),
            (read_excluded_mod_files, write_excluded_mod_files, "excluded files"),
            (read_mod_notes, write_mod_notes, "mod notes"),
            (read_mod_locks, write_mod_locks, "mod lock state")):
        try:
            data = reader(profile_dir)
            if old_name in data:
                data[new_name] = data.pop(old_name)
                writer(profile_dir, data)
        except Exception as exc:
            log(f"Rename: failed to migrate {label}: {exc}")
