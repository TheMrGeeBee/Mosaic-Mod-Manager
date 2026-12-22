"""``Unofficial_Patch/`` for Bloodlines mods that have that name built in.

The game runs from the profile's own folder, ``Mosaic_<profile>/``. Several Loader
plugins (CaineLight, CaineWorld, the VTMB Phone...) look in ``Unofficial_Patch/``
whatever folder the game runs from: CaineLight checks for its shaders there, and
writes its edited copies of some 400 material files there, where the game never
reads them.

With the patch installed as a mod that folder has no other use, so while a profile
is deployed it is a link to the profile's folder. A real one, which the Unofficial
Patch wizard installs as a layer under the mods, is left alone.

CaineLight then edits files the deploy placed, which can be links to the mods' own
files. So it gets private copies, and its edits are taken out again on Restore: it
makes them anew at every start, and saved in Overwrite they would outlive it.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

from Utils.path_utils import find_child_ci

PATCH_DIR = "Unofficial_Patch"
MOD_DIR_PREFIX = "Mosaic_"

_MARKER = b"// CaineLight:"                     # how each file it wrote starts
_ORIGINALS = "materials_cainelight_original"    # where it keeps what it replaced
_RAIN = "rainsplash_new.txt"                    # in particles/: replaced too, by an option
_LAMP = "models/scenery/furniture/lightc"       # in materials/: it switches files here
_RECORDS = ("cainelight_materials_done.txt", "cainelight_materials_stamp.txt")


def _raise(exc: OSError) -> None:
    raise exc


def _is_link_to_profile(path: Path) -> bool:
    try:
        return path.is_symlink() and Path(os.readlink(path)).name.startswith(MOD_DIR_PREFIX)
    except OSError:
        return False


def is_link(game_root: Path) -> bool:
    """Whether ``Unofficial_Patch`` is the link made here, not an installed patch."""
    return _is_link_to_profile(game_root / PATCH_DIR)


def remove_link(game_root: Path) -> "Path | None":
    """Remove that link. Returns the profile's folder it led to, None without one."""
    if not is_link(game_root):
        return None
    link = game_root / PATCH_DIR
    target = game_root / Path(os.readlink(link)).name
    link.unlink()
    return target


def _by_cainelight(path: Path) -> bool:
    """A real file CaineLight wrote (not one a mod ships, linked here)."""
    try:
        if path.is_symlink() or not path.is_file():
            return False
        with path.open("rb") as f:
            return f.read(len(_MARKER)) == _MARKER
    except OSError:
        return False


def _forget_records(game_root: Path) -> None:
    """CaineLight's lists of what it has edited, once those edits are gone."""
    folder: "Path | None" = game_root
    for part in ("Bin", "loader"):
        folder = find_child_ci(folder, part) if folder is not None else None
    for name in _RECORDS if folder is not None else ():
        path = folder / name
        if path.is_file() and not path.is_symlink():
            path.unlink()


def clear_leftover(game_root: Path, log) -> None:
    """Remove an ``Unofficial_Patch/`` that only has what CaineLight wrote in it
    while there was no such folder (and links to a profile's folder). With
    anything else in it, it stays."""
    folder = game_root / PATCH_DIR
    if folder.is_symlink() or not folder.is_dir():
        return
    ours: "list[Path]" = []
    folders = [folder]
    for dirpath, dirs, files in os.walk(folder, onerror=_raise):
        here = Path(dirpath)
        for name in [*files, *dirs]:
            path = here / name
            if path.is_symlink():
                # (…/Unofficial_Patch/shaders -> ../Mosaic_<profile>/shaders)
                if not any(p.startswith(MOD_DIR_PREFIX) for p in Path(os.readlink(path)).parts):
                    return
                ours.append(path)
            elif path.is_dir():
                folders.append(path)
            elif _by_cainelight(path):
                ours.append(path)
            else:
                return
    for path in ours:
        path.unlink()
    for path in reversed(folders):      # each after the ones in it
        path.rmdir()
    _forget_records(game_root)
    if ours:
        log(f"  Removed {len(ours)} file(s) CaineLight had left in {PATCH_DIR}/ "
            "(it makes them again).")


def make_link(game_root: Path, mod_dir: Path, log) -> bool:
    """Link ``Unofficial_Patch`` to *mod_dir*, unless there is such a folder."""
    if find_child_ci(game_root, PATCH_DIR) is not None \
            or os.path.lexists(game_root / PATCH_DIR):
        return False
    try:
        os.symlink(mod_dir.name, game_root / PATCH_DIR, target_is_directory=True)
    except OSError as exc:
        log(f"  WARN: could not link {PATCH_DIR} to {mod_dir.name}: {exc}")
        return False
    log(f"  Linked {PATCH_DIR} to {mod_dir.name}/ for mods that look there.")
    return True


def _editable(mod_dir: Path, unreadable=_raise,
              ) -> "tuple[list[tuple[Path, Path | None]], list[Path]]":
    """The files CaineLight may write, and the folders among them that are links
    (nothing in those is listed: it belongs to a mod). Each file comes with the
    place where CaineLight keeps its original, or None if it is such an original
    itself, or a temporary file: a mod can ship those too.

    Every material counts: which ones it edits is in its lists and its settings.
    So do names in any case, and all of those that differ only in case: which one
    the game opens is up to Wine.

    *unreadable* gets the OSError of a folder that can't be read (os.walk would
    pass over it in silence)."""
    files: "list[tuple[Path, Path | None]]" = []
    linked: "list[Path]" = []
    if mod_dir.is_symlink():
        return files, [mod_dir]
    try:
        tops = list(mod_dir.iterdir())
    except FileNotFoundError:
        tops = []
    except OSError as exc:
        unreadable(exc)
        tops = []
    for top in tops:
        kind = top.name.lower()
        if kind not in ("materials", "particles", _ORIGINALS):
            continue
        if top.is_symlink():
            linked.append(top)
            continue
        for dirpath, dirs, names in os.walk(top, onerror=unreadable):    # (not into links)
            here = Path(dirpath)
            linked += [here / d for d in dirs if (here / d).is_symlink()]
            for name in names:
                path, low = here / name, name.lower()
                if kind == _ORIGINALS:
                    files.append((path, None))
                elif kind == "particles":
                    if low == _RAIN:
                        files.append((path, path.with_name(name + ".game")))
                    elif low.startswith(_RAIN):
                        files.append((path, None))
                elif low.endswith(".vmt"):
                    files.append((path, mod_dir / _ORIGINALS / path.relative_to(top)))
                elif ".vmt." in low or here.relative_to(top).as_posix().lower() == _LAMP:
                    files.append((path, None))
    return files, linked


def make_editable(mod_dir: Path, log, made: "list[Path] | None" = None) -> bool:
    """Replace the links among the files CaineLight may edit by copies. False when
    that isn't possible for all of them: it could then write into a mod's file.

    Each copy made goes into *made*, also when a later one fails: Restore has to
    tell them from files the game wrote. A copy of a mod that is gone by then
    matches no mod, and would be saved to Overwrite, to shadow that file for good."""
    done = 0
    try:
        files, linked = _editable(mod_dir)
        if linked:
            raise OSError(f"{linked[0]} is a link")
        for path, _original in files:
            if not (path.is_symlink() or path.stat().st_nlink > 1):
                continue
            if path.is_symlink() and not path.exists():
                raise OSError(f"{path} leads nowhere")
            fd, tmp = tempfile.mkstemp(prefix=".mm-private-", dir=path.parent)
            os.close(fd)                # (a new file: never one that is there as a link)
            try:
                shutil.copy2(path, tmp)
                os.chmod(tmp, 0o644)
                os.replace(tmp, path)   # replaces a symlink itself, not its target
            except OSError:
                Path(tmp).unlink(missing_ok=True)
                raise
            done += 1
            if made is not None:
                made.append(path)
    except OSError as exc:
        log(f"  WARN: {PATCH_DIR} is not linked to {mod_dir.name}/, as CaineLight "
            f"could edit your mods' own files there: {exc}")
        return False
    if done:
        log(f"  Made {done} file(s) CaineLight may edit private to this profile.")
    return True


def take_out_edits(game_root: Path, mod_dir: Path, log) -> int:
    """Undo CaineLight's edits in *mod_dir*: the files it replaced go back, the
    ones it added are removed."""
    edits = done = 0
    skipped: "list[OSError]" = []
    files, linked = _editable(mod_dir, skipped.append)
    for exc in skipped:
        log(f"  WARN: could not look for CaineLight's edits: {exc}")
    for path, original in files:
        if original is None or not _by_cainelight(path):
            continue
        edits += 1
        try:
            if os.path.lexists(original):
                os.replace(original, path)
            else:
                path.unlink()
            done += 1
        except OSError as exc:
            log(f"  WARN: could not take out CaineLight's edit of {path.name}: {exc}")
    if done == edits and not skipped and not linked:
        try:
            _forget_records(game_root)
        except OSError as exc:
            log(f"  WARN: could not remove CaineLight's list of edits: {exc}")
    if done:
        log(f"  Took out {done} edited file(s) CaineLight makes again at the next start.")
    return done
