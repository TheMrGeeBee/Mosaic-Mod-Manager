"""Toolkit-neutral mod installation core (no Tk / no Qt).

A self-contained install pipeline the Qt UI calls: extract an archive, auto-strip
to a sensible mod root, copy into the game's staging folder, then update the mod
index (+ BSA index), modlist.txt and plugins.txt. FOMOD archives are installed
with their DEFAULT (recommended) selections — the interactive wizard is NOT run
here (deferred to a later Qt port); a plain non-FOMOD layout installs verbatim.

The heavy Tk-coupled `gui/install_mod.py` is the full-featured path (FOMOD/BAIN
wizards, replace dialogs, Nexus lookup). This module reuses the same neutral
`Utils.*` backend so behaviour matches for the common case.

Public API:
    install_archive(archive_path, game, profile_dir, *, log_fn, progress_fn,
                    preferred_name="") -> str | None   # installed mod name
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys as _sys
import tarfile
import tempfile
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Iterable, NamedTuple, Optional

from Utils.archive_tools import find_7z
from Utils.extract_budget import get_uncompressed_size
from Utils.file_hash import file_digest
from Utils.mods.modlist import SCRATCH_PREFIX

LogFn = Callable[[str], None]
ProgressFn = Callable[[int, int, Optional[str]], None]

# Sentinels returned by install_collection_archive when an interactive FOMOD/BAIN
# has no author selections and must be deferred to the end of a collection install
# (opened one-by-one in phase order). gui/install_mod.py imports these back so the
# Tk and Qt installers agree on the sentinel value.
FOMOD_DEFERRED = "__FOMOD_DEFERRED__"
BAIN_DEFERRED = "__BAIN_DEFERRED__"

# Serialises the per-profile "commit" writes (modindex.bin, modlist.txt,
# plugins.txt) — read-modify-write files that concurrent install workers
# (parallel batch installs, collection install consumers) would otherwise
# race, silently dropping entries.
_commit_lock = threading.Lock()


# ---- case-insensitive copy core (moved from gui/install_mod.py, shared) ------
# These resolve FOMOD/archive paths case-insensitively against the real (case-
# sensitive Linux) filesystem and dedup by destination — the accumulated fixes
# for "wrong files installed" / duplicate-cased folders. gui/install_mod.py
# imports them back so there is ONE implementation.
def _resolve_src_case(src_root: Path, src_rel: str,
                      _cache: "dict[Path, dict[str, str]] | None" = None) -> Path:
    """src_root / src_rel with each component resolved case-insensitively against
    what exists on disk (FOMOD XML is Windows-cased)."""
    if _cache is None:
        _cache = {}
    current = src_root
    for part in src_rel.replace("\\", "/").strip("/").split("/"):
        if not part:
            continue
        if current not in _cache:
            try:
                _cache[current] = {p.name.lower(): p.name
                                   for p in current.iterdir() if current.is_dir()}
            except OSError:
                _cache[current] = {}
        current = current / _cache[current].get(part.lower(), part)
    return current


def _resolve_dst_case(dest_root: Path, dst_rel: str,
                      _cache: "dict[Path, dict[str, str]] | None" = None) -> Path:
    """dest_root / dst_rel with each component resolved case-insensitively so a
    FOMOD install doesn't create duplicate folders differing only in case."""
    if _cache is None:
        _cache = {}
    current = dest_root
    for part in dst_rel.replace("\\", "/").split("/"):
        if not part:
            continue
        if current not in _cache:
            try:
                _cache[current] = {p.name.lower(): p.name
                                   for p in current.iterdir() if current.is_dir()}
            except OSError:
                _cache[current] = {}
        current = current / _cache[current].get(part.lower(), part)
    return current


def _link_or_copy(src, dst) -> None:
    """Hardlink src→dst when same-fs (near-instant, zero extra disk), else copy."""
    try:
        os.link(src, dst)
        return
    except OSError:
        try:
            shutil.copy2(src, dst)
        except FileNotFoundError:
            shutil.copy2(src, dst)


def _copytree_case_insensitive(src: Path, dst: Path) -> int:
    """Recursive copy resolving each dst component case-insensitively against
    disk (a case-aware shutil.copytree(dirs_exist_ok=True)). Returns file count.

    The case-insensitive sibling map for *dst* is read ONCE up front and updated
    in-place as we create children — NOT re-listed per entry. Re-listing on every
    entry made this O(N²) in a directory's file count (an ``iterdir`` per file ×
    N files): on a 22k-file mod folder (e.g. an OStim animation pack, which the
    FOMOD/BAIN path stages as a single folder entry) it took ~275 s instead of
    ~2 s and silently dominated collection-install time.
    """
    copied = 0
    dst.mkdir(parents=True, exist_ok=True)
    try:
        existing = {p.name.lower(): p.name for p in dst.iterdir()}
    except OSError:
        existing = {}
    for entry in os.scandir(src):
        child_name = existing.get(entry.name.lower(), entry.name)
        child_dst = dst / child_name
        if entry.is_dir(follow_symlinks=False):
            copied += _copytree_case_insensitive(Path(entry.path), child_dst)
        elif entry.is_file(follow_symlinks=False):
            child_dst.parent.mkdir(parents=True, exist_ok=True)
            if child_dst.is_dir():
                shutil.rmtree(child_dst)
            elif child_dst.exists():
                child_dst.chmod(0o644)
                child_dst.unlink()
            _link_or_copy(entry.path, child_dst)
            copied += 1
        # Remember what we just created so a later sibling that differs only in
        # case resolves against it without another directory listing.
        existing.setdefault(entry.name.lower(), child_name)
    return copied


def _copy_file_list(file_list, src_root: str, dest_root: Path, log_fn) -> None:
    """Copy each (src_rel, dst_rel, is_folder) from src_root → dest_root with
    case-insensitive resolution + destination dedup (later wins = FOMOD priority).
    Folders via the recursive copytree; files in parallel."""

    folder_copied = 0
    file_entries: list = []
    _src_cache: dict = {}
    _dst_cache: dict = {}
    src_root_path = Path(src_root)

    for src_rel, dst_rel, is_folder in file_list:
        if src_rel:
            # Always resolve the SOURCE case-insensitively. FOMOD XML paths are
            # Windows-cased, but the extracted archive may be lower/other-cased
            # on disk (e.g. CACO ships "Complete Alchemy & Cooking Overhaul.esp"
            # in the XML but "complete alchemy...esp" on disk). A raw case-
            # sensitive join here fails src.is_file() and silently drops the
            # file — even when src_rel == dst_rel (the parser's rule for a
            # <file destination="">), which is the common case for main files.
            src = _resolve_src_case(src_root_path, src_rel, _src_cache)
        else:
            src = src_root_path
        dst = (_resolve_dst_case(dest_root, dst_rel, _dst_cache)
               if dst_rel else dest_root / dst_rel)
        if is_folder:
            if not dst_rel:
                dst = dest_root
            if src.is_dir():
                folder_copied += _copytree_case_insensitive(src, dst)
                _dst_cache.pop(dst.parent, None)
        else:
            if not dst_rel:
                dst = dest_root / src.name
            elif dst_rel.endswith("/") or dst_rel.endswith("\\"):
                dst = _resolve_dst_case(dest_root, dst_rel.rstrip("/\\"), _dst_cache) / src.name
            if src.is_file():
                file_entries.append((src, dst))

    if file_entries:
        by_dst: dict = {}
        for src, dst in file_entries:
            by_dst[str(dst).lower()] = (src, dst)
        file_entries = list(by_dst.values())

    dirs_seen: set = set()
    for _, dst in file_entries:
        d = dst.parent
        if d not in dirs_seen:
            d.mkdir(parents=True, exist_ok=True)
            dirs_seen.add(d)

    def _copy_one(src_dst):
        src, dst = src_dst
        if dst.is_dir():
            shutil.rmtree(dst)
        elif dst.exists() or dst.is_symlink():
            try:
                dst.unlink()
            except PermissionError:
                dst.chmod(0o644)
                dst.unlink()
        _link_or_copy(src, dst)

    with ThreadPoolExecutor(max_workers=8) as pool:
        for _ in pool.map(_copy_one, file_entries, chunksize=256):
            pass
    copied = folder_copied + len(file_entries)
    log_fn(f"Copied {copied} item(s) to staging area.")


# ---- file-list staging pipeline (moved from gui/install_mod.py, shared) -------
# Builds a (src, dst, is_folder) list for a non-FOMOD archive and normalises it to
# the game's expected layout: strip prefixes → install-prefix → required-top-level
# check → auto-strip folders → auto-strip to a required file type → (else) ask for
# a prefix → post-strip. gui/install_mod.py imports these back so Tk + Qt run the
# SAME staging code (fixes "mod installed with wrong structure" e.g. CET).
def resolve_direct_files(extract_dir: str) -> list[tuple[str, str, bool]]:
    """Every file under *extract_dir* as a (src, dst, is_folder) tuple (src == dst,
    both relative to the root). A top-level ``fomod/`` folder is skipped (installer
    metadata, not game content)."""
    result: list[tuple[str, str, bool]] = []
    root = Path(extract_dir)
    for entry in root.rglob("*"):
        if entry.is_file():
            rel = str(entry.relative_to(root))
            first = rel.replace("\\", "/").split("/", 1)[0]
            if first.lower() == "fomod":
                continue
            result.append((rel, rel, False))
    return result


_ROOT_SIGNAL_INCIDENTAL_EXTS = {".txt", ".md", ".nfo"}
# Loose files that ship beside a root payload, often without an extension
# (Memory Limit Expansion: Bin/ + LICENSE + NOTICE). Matched on the name
# before any extension, so "LICENSE", "license.rtf" and "COPYING" all count.
_ROOT_SIGNAL_INCIDENTAL_NAMES = {
    "license", "licence", "notice", "copying", "readme", "authors",
    "credits", "changelog", "changes",
}


def _is_incidental_loose_file(name: str) -> bool:
    # A known name only with no extension or a documentation one: README.res
    # or LICENSE.dll is a payload file, not paperwork.
    # Also as _unwrap_level renames one on a name clash: "Outer_LICENSE",
    # "LICENSE (2).pdf".
    p = Path(name)
    suffix = p.suffix.lower()
    stem = re.sub(r" \(\d+\)$", "", p.stem.lower())
    return (suffix in _ROOT_SIGNAL_INCIDENTAL_EXTS
            or (suffix in _ROOT_SIGNAL_DOC_EXTS
                and (stem in _ROOT_SIGNAL_INCIDENTAL_NAMES
                     or stem.rsplit("_", 1)[-1] in _ROOT_SIGNAL_INCIDENTAL_NAMES)))


_ROOT_SIGNAL_DOC_EXTS = {"", ".txt", ".md", ".nfo", ".rtf", ".pdf", ".html", ".htm"}


class _RootExts(frozenset):
    """Lowercase game-root extensions (BaseGame.mod_root_loose_file_exts)
    plus the lowercase file names that never count as game-root files
    (``skip``, BaseGame.mod_root_loose_file_skip_names)."""
    skip: "frozenset[str]" = frozenset()

    def __new__(cls, exts=(), skip=()):
        obj = super().__new__(cls, (e.lower() for e in exts))
        obj.skip = frozenset(n.lower() for n in skip)
        return obj


def _as_root_exts(root_exts) -> _RootExts:
    """*root_exts* as a _RootExts (a plain set of extensions has no skip
    names)."""
    if isinstance(root_exts, _RootExts):
        return root_exts
    return _RootExts(root_exts or ())


def _game_root_exts(game) -> _RootExts:
    """The game's loose game-root file rule. Empty unless the game also has
    root signal dirs: every step that routes these files to the game root
    (root detection, the "- Root" split) is keyed on the signal dirs."""
    if not (getattr(game, "mod_root_folder_signal_dirs", None) or ()):
        return _RootExts()
    return _RootExts(getattr(game, "mod_root_loose_file_exts", None) or (),
                     getattr(game, "mod_root_loose_file_skip_names", None) or ())


def _is_loose_root_file(dst: str, root_exts: "set[str]") -> bool:
    """True for a top-level file whose extension marks it as a game-root file
    (BaseGame.mod_root_loose_file_exts, lowercase), e.g. VTMB's Vampire.exe,
    unless its name is one of the game's own data-folder files (the skip
    names of a _RootExts, e.g. VTMB's vampire.dll, which lives in dlls/)."""
    dst = dst.replace("\\", "/").strip("/")
    if not root_exts or "/" in dst or Path(dst).suffix.lower() not in root_exts:
        return False
    return Path(dst).name.lower() not in getattr(root_exts, "skip", ())


def detect_root_folder_signal(file_list: list[tuple[str, str, bool]],
                              signal_dirs: set[str],
                              root_exts: "set[str] | None" = None) -> bool:
    """True when every top-level path segment in *file_list* is one of
    *signal_dirs* (case-insensitive), a loose game-root file (*root_exts*,
    e.g. VTMB's Vampire.exe next to Bin/) or an incidental loose file
    (readme/license/...) — see BaseGame.mod_root_folder_signal_dirs. An
    archive containing anything else at the top level (a real Module folder,
    an unrelated top-level dir) is NOT a match, so this stays conservative."""
    if not signal_dirs or not file_list:
        return False
    signal_lower = {s.lower() for s in signal_dirs}
    exts = _as_root_exts(root_exts)
    saw_signal = False
    for _src, dst, _is_folder in file_list:
        dst = dst.replace("\\", "/")
        top = dst.split("/", 1)[0]
        if top.lower() in signal_lower or _is_loose_root_file(dst, exts):
            saw_signal = True
            continue
        if "/" not in dst and _is_incidental_loose_file(top):
            continue
        return False
    return saw_signal


def find_root_signal_dir(extract_dir: str, signal_dirs: "set[str]",
                         max_depth: int = 3,
                         root_exts: "set[str] | None" = None,
                         data_dirs: "set[str] | None" = None) -> "str | None":
    """The folder under *extract_dir* whose contents are a root-folder-only
    payload (see detect_root_folder_signal), or None.

    *extract_dir* itself is tried first. After that, single-folder wrappers are
    stepped through, e.g. CainePad 1.9.1 ships
    ``CainePad-1.9.1-loader/bin/loader/cainepad.vtm``. A wrapper that is itself
    a signal dir is never unwrapped: CET's lone ``bin/`` holds ``bin/x64``, and
    stripping it would lose the folder the payload needs. Nor is one of the
    game's data folders (*data_dirs*): VTMB's ``dlls/vampire.dll`` is the
    -game folder's own DLL, not a loose game-root file."""
    if not signal_dirs:
        return None
    signal_lower = {s.lower() for s in signal_dirs}
    no_unwrap = signal_lower | {d.lower() for d in (data_dirs or ())}
    current = extract_dir
    for _ in range(max_depth + 1):
        if detect_root_folder_signal(resolve_direct_files(current), signal_lower,
                                     root_exts):
            return current
        inner = unwrap_single_folder(current)
        if inner == current or Path(inner).name.lower() in no_unwrap:
            return None
        current = inner
    return None


# A loose plugin's own settings file, matched by name (cheat_menu.ini next to
# cheat_menu.vtm). Settings only: a same-named .dll or .exe may belong in the
# game root and is never moved.
_LOOSE_PLUGIN_SETTINGS_EXTS = {".ini", ".cfg", ".json", ".toml", ".txt"}


def loose_root_prefix(file_list: "list[tuple[str, str, bool]]",
                      loose_dests: "dict[str, str]") -> "str | None":
    """The root folder a loose-file payload belongs in, or None.

    A match is an archive of loose files only (no folders) holding at least
    one file whose extension is in *loose_dests*, where every other file is
    that plugin's own companion: its settings file under the same name
    (``cheat_menu.ini`` next to ``cheat_menu.vtm``) or an incidental readme /
    licence. The whole archive then goes to that extension's folder. VTMB
    Cheat Menu 0.8 ships just those two files, and the Loader reads both from
    ``bin/loader`` -- see BaseGame.mod_root_loose_file_dests.

    Anything else beside the plugin (a d3d9.dll, an .exe, even one named
    like the plugin) leaves the archive alone: such a file may belong in the
    game root itself, so moving it into the plugin's folder could break the
    mod."""
    if not loose_dests or not file_list:
        return None
    dests = {e.lower(): d for e, d in loose_dests.items()}
    names: "list[str]" = []
    for _src, dst, _is_folder in file_list:
        dst = dst.replace("\\", "/").strip("/")
        if "/" in dst:
            return None
        names.append(dst)
    found: "str | None" = None
    plugin_stems: "set[str]" = set()
    for name in names:
        dest = dests.get(Path(name).suffix.lower())
        if dest is None:
            continue
        if found is not None and dest != found:
            return None             # two plugin kinds, two homes: unclear
        found = dest
        plugin_stems.add(Path(name).stem.lower())
    if found is None:
        return None
    for name in names:
        if Path(name).suffix.lower() in dests:
            continue
        p = Path(name)
        if ((p.stem.lower() in plugin_stems
             and p.suffix.lower() in _LOOSE_PLUGIN_SETTINGS_EXTS)
                or _is_incidental_loose_file(name)):
            continue
        return None
    return found


def find_root_payload(extract_dir: str, game, max_depth: int = 3
                      ) -> "tuple[str, str] | None":
    """``(folder, prefix)`` when the archive under *extract_dir* is a
    root-folder payload: *folder* is where its files start (single-folder
    wrappers stepped through) and *prefix* is the root folder to put them
    under ("" when the files already carry it). None for a normal mod.

    Two shapes count: the game's root signal dirs making up the whole top
    level (find_root_signal_dir), or loose plugin files that belong in a
    known root folder (loose_root_prefix)."""
    signal_dirs = getattr(game, "mod_root_folder_signal_dirs", None) or set()
    root_exts = _game_root_exts(game)
    data_dirs = {d.lower() for d in
                 getattr(game, "mod_required_top_level_folders", None) or ()}
    found = find_root_signal_dir(extract_dir, signal_dirs, max_depth, root_exts,
                                 data_dirs)
    if found is not None:
        return found, ""
    loose_dests = getattr(game, "mod_root_loose_file_dests", None) or {}
    if not loose_dests:
        return None
    current = extract_dir
    for _ in range(max_depth + 1):
        prefix = loose_root_prefix(resolve_direct_files(current), loose_dests)
        if prefix is not None:
            return current, prefix.strip("/")
        # No data-folder stop here: a .vtm is only ever read from bin/loader,
        # so even python/hook.vtm + hook.ini is a Loader plugin in a wrapper.
        inner = unwrap_single_folder(current)
        if inner == current:
            return None
        current = inner
    return None


def _prefix_file_list(file_list: "list[tuple[str, str, bool]]",
                      prefix: str) -> "list[tuple[str, str, bool]]":
    """Put every destination of *file_list* under *prefix*."""
    if not prefix:
        return file_list
    return [(s, f"{prefix}/{d.replace(chr(92), '/').lstrip('/')}", f)
            for s, d, f in file_list]


def unwrap_single_folder(extract_dir: str) -> str:
    """If *extract_dir* has exactly one subdirectory and no files, return that
    subdirectory (archives wrapped in a single ModName/ folder)."""
    root = Path(extract_dir)
    try:
        entries = list(root.iterdir())
    except OSError:
        return extract_dir
    if len(entries) == 1 and entries[0].is_dir():
        return str(entries[0])
    return extract_dir


def apply_strip_prefixes_to_file_list(
    file_list: list[tuple[str, str, bool]],
    strip_prefixes: set[str],
) -> list[tuple[str, str, bool]]:
    """Strip leading path segments matching *strip_prefixes* (case-insensitive),
    repeatedly, until the first segment is not in the set."""
    if not strip_prefixes:
        return file_list
    strip_lower = {p.lower() for p in strip_prefixes}
    result: list[tuple[str, str, bool]] = []
    for src_rel, dst_rel, is_folder in file_list:
        had_trailing = dst_rel.endswith("/") or dst_rel.endswith("\\")
        d = dst_rel.replace("\\", "/").strip("/")
        while "/" in d:
            first, remainder = d.split("/", 1)
            if first.lower() in strip_lower:
                d = remainder
            else:
                break
        if had_trailing and d:
            d = d + "/"
        result.append((src_rel, d, is_folder))
    return result


def check_mod_top_level(file_list: list[tuple[str, str, bool]],
                        required: set[str]) -> bool:
    """True if at least one file's top-level folder matches a required name."""
    for _, dst_rel, _ in file_list:
        top = dst_rel.replace("\\", "/").split("/")[0].lower()
        if top in required:
            return True
    return False


def try_auto_strip_top_level(
    file_list: list[tuple[str, str, bool]],
    required: set[str],
    max_strip_depth: int = 20,
    protected_exts: "set[str] | None" = None,
    protected_names: "set[str] | None" = None,
) -> tuple[list[tuple[str, str, bool]], bool]:
    """Strip leading path segments until at least one file's top-level folder is in
    *required*. Returns (new_list, True) on success, else (original, False).

    Stripping DISCARDS every file shallower than the strip depth, so a depth is
    refused when it would drop real game content — a file whose extension is in
    *protected_exts* (the game's ``mod_required_file_types``), or a folder
    already named in *required*, or a file named in *protected_names*
    (lowercase; e.g. VTMB's own vampire.dll shipped loose beside a wrapped
    maps/ folder).

    Without that guard an archive holding both root-level content and a nested
    Data-shaped folder loses the root half silently. Observed on
    'Requiem - Dragonborn Patch', whose archive is::

        Fozars_Dragonborn_-_Requiem_Patch.esp            <- root
        Fozars_Dragonborn_-_Requiem_Patch.bsa            <- root
        Reqtificator/Data/ActorAssignmentRules_....conf  <- nested tool config

    Depth 1 dropped the .esp and .bsa and kept only the .conf, because
    ``Reqtificator/Data`` satisfied the required-folder check. The discarded
    plugin was a master for 24 other plugins, so the visible symptom was 24
    missing-master errors on mods that had themselves installed perfectly.

    Refusing the strip lets the caller fall through to its
    ``check_mod_top_level_file_types`` branch, which recognises the root .esp
    and installs the archive as-is — the correct outcome."""
    required_lower = {r.lower() for r in required}
    prot = {e.lower() for e in (protected_exts or ())}
    prot_names = {n.lower() for n in (protected_names or ())}
    if check_mod_top_level(file_list, required_lower):
        return (file_list, True)

    def _is_protected(parts: "list[str]") -> bool:
        """True when dropping this entry would lose recognised game content."""
        name = parts[-1].lower()
        if prot and any(name.endswith(e) for e in prot):
            return True
        if name in prot_names:
            return True
        return parts[0].lower() in required_lower

    for strip_depth in range(1, max_strip_depth + 1):
        new_list: list[tuple[str, str, bool]] = []
        has_required = False
        would_drop_content = False
        for src_rel, dst_rel, is_folder in file_list:
            parts = dst_rel.replace("\\", "/").strip("/").split("/")
            if len(parts) <= strip_depth:
                # This entry is shallower than the strip and would be discarded.
                if not is_folder and _is_protected(parts):
                    would_drop_content = True
                    break
                continue
            new_dst = "/".join(parts[strip_depth:])
            top = parts[strip_depth].lower()
            if top in required_lower:
                has_required = True
            new_list.append((src_rel, new_dst, is_folder))
        if would_drop_content:
            # Deeper strips discard strictly more, so nothing below can work.
            return (file_list, False)
        if has_required and new_list:
            return (new_list, True)
    return (file_list, False)


def check_mod_top_level_file_types(
    file_list: list[tuple[str, str, bool]],
    required_exts: set[str],
) -> bool:
    """True if at least one top-level file (no sub-folder) has a required ext."""
    exts_lower = {e.lower() for e in required_exts}
    for _, dst_rel, is_folder in file_list:
        if is_folder:
            continue
        dst_rel = dst_rel.replace("\\", "/").strip("/")
        if "/" not in dst_rel:
            ext = Path(dst_rel).suffix.lower()
            if ext in exts_lower:
                return True
    return False


def try_auto_strip_for_file_types(
    file_list: list[tuple[str, str, bool]],
    required_exts: set[str],
    max_strip_depth: int = 20,
) -> tuple[list[tuple[str, str, bool]], bool]:
    """Strip leading segments until a top-level file has a required ext. Returns
    (new_list, True) on success, else (original, False)."""
    if check_mod_top_level_file_types(file_list, required_exts):
        return (file_list, True)
    exts_lower = {e.lower() for e in required_exts}
    for strip_depth in range(1, max_strip_depth + 1):
        new_list: list[tuple[str, str, bool]] = []
        has_required = False
        for src_rel, dst_rel, is_folder in file_list:
            parts = dst_rel.replace("\\", "/").strip("/").split("/")
            if len(parts) <= strip_depth:
                continue
            new_dst = "/".join(parts[strip_depth:])
            if not is_folder and len(parts) == strip_depth + 1:
                ext = Path(new_dst).suffix.lower()
                if ext in exts_lower:
                    has_required = True
            new_list.append((src_rel, new_dst, is_folder))
        if has_required and new_list:
            return (new_list, True)
    return (file_list, False)


def _shared_wrapper_depth(file_list: "list[tuple[str, str, bool]]") -> int:
    """How many leading folders every destination in *file_list* shares."""
    parts = [d.replace("\\", "/").strip("/").split("/")[:-1] for _s, d, _f in file_list]
    if not parts:
        return 0
    depth = 0
    for level in zip(*parts):
        if len({seg.lower() for seg in level}) != 1:
            break
        depth += 1
    return depth


def _norm_dst(d: str) -> str:
    return d.replace("\\", "/").strip("/")


def _is_incidental_entry(entry: "tuple[str, str, bool]") -> bool:
    """A readme / licence file, wherever it sits."""
    return not entry[2] and _is_incidental_loose_file(_norm_dst(entry[1]).split("/")[-1])


def _wrapper_path(file_list: "list[tuple[str, str, bool]]") -> "list[str]":
    """The folders every non-readme entry of *file_list* shares, outermost
    first. Readmes and licences don't count: one beside or between wrapper
    folders (readme.txt + Pack/..., Outer/README + Outer/Pack/...) must not
    hide the wrapper."""
    core = [e for e in file_list if not _is_incidental_entry(e)]
    depth = _shared_wrapper_depth(core)
    return _norm_dst(core[0][1]).split("/")[:depth] if core else []


_NAME_MAX_BYTES = 255


def _fit_name(stem: str, tail: str) -> str:
    """``stem + tail`` cut from the front of *stem* until it fits a file
    name (255 bytes). The end of *stem* is kept: for a renamed readme that
    is the readme's own name ("..._LICENSE"); *tail* is the " (2)" counter
    and the extension."""
    # os.fsencode: a Linux name may hold bytes that aren't UTF-8 (kept as
    # surrogate escapes); measure it as the file system stores it.
    while stem and len(os.fsencode(stem + tail)) > _NAME_MAX_BYTES:
        stem = stem[1:]
    return stem + tail


def _unwrap_level(file_list: "list[tuple[str, str, bool]]", depth: int
                  ) -> "list[tuple[str, str, bool]]":
    """*file_list* with *depth* wrapper folders (_wrapper_path) removed. A
    readme above that level moves to the top; when its name is taken
    (Outer/LICENSE.txt beside Outer/Pack/LICENSE.txt) its folders go in
    front of it (Outer_LICENSE.txt), so no file is lost."""
    out: "list[tuple[str, str, bool] | None]" = []
    lifted: "list[tuple[int, str, list[str], bool]]" = []
    taken: "set[str]" = set()
    for s_, d, f in file_list:
        parts = _norm_dst(d).split("/")
        if len(parts) > depth:
            dst = "/".join(parts[depth:])
            taken.add(dst.lower())
            out.append((s_, dst, f))
        else:
            lifted.append((len(out), s_, parts, f))
            out.append(None)
    # Deepest first, so a readme that was nearer the payload keeps its name.
    for i, s_, parts, f in sorted(lifted, key=lambda e: -len(e[2])):
        # The folders in front have their dots replaced ("Mod.v1/LICENSE" ->
        # "Mod_v1_LICENSE"), so the name keeps the licence's own extension
        # and still reads as paperwork (_is_incidental_loose_file).
        dst = parts[-1]
        if dst.lower() in taken and len(parts) > 1:
            own = Path(parts[-1])
            dst = _fit_name("_".join([q.replace(".", "_") for q in parts[:-1]]
                                     + [own.stem]), own.suffix)
        n = 2
        base = Path(dst)
        while dst.lower() in taken:
            dst = _fit_name(base.stem, f" ({n}){base.suffix}")
            n += 1
        taken.add(dst.lower())
        out[i] = (s_, dst, f)
    return out  # type: ignore[return-value]


def stage_file_list(game, extract_dir: str, *, is_root_install: bool = False,
                    mod_name: str = "", on_need_prefix=None,
                    log_fn: LogFn = lambda _m: None
                    ) -> list[tuple[str, str, bool]] | None:
    """Build + normalise the (src, dst, is_folder) list for a non-FOMOD mod under
    *extract_dir*, applying the game's structure rules EXACTLY like the Tk
    installer (gui/install_mod.py lines ~2454–2570):

      strip_prefixes → mod_install_prefix → required-top-level check →
      auto-strip folders → auto-strip to a required file type →
      (unrecognised, not install-as-is) on_need_prefix() → post-strip.

    *on_need_prefix(required, file_list, mod_name) -> str | None* supplies the
    prefix interactively (the toolkit shows a dialog); returning None cancels the
    install (this function returns None). With no callback, an unrecognised mod is
    installed as-is. Returns the final file_list (or None if cancelled)."""
    file_list = resolve_direct_files(extract_dir)
    if not file_list:
        # Nothing to stage: no layout to check, nothing to ask about. The
        # callers report it (finish_install: "nothing was staged"; the
        # multi-mod installer skips the part).
        return []

    strip_prefixes = getattr(game, "mod_folder_strip_prefixes", set())
    if strip_prefixes and not is_root_install:
        file_list = apply_strip_prefixes_to_file_list(file_list, strip_prefixes)

    required = getattr(game, "mod_required_top_level_folders", set())
    required_lower = {r.lower() for r in required}

    install_prefix = getattr(game, "mod_install_prefix", "")
    if install_prefix and not is_root_install:
        install_prefix = install_prefix.strip().strip("/").replace("\\", "/")
        prefix_parts = install_prefix.lower().split("/")
        new_file_list = []
        for s, d, f in file_list:
            d_parts = d.replace("\\", "/").split("/")
            d_parts_lower = [p.lower() for p in d_parts]
            if d_parts_lower[0] in required_lower:
                new_file_list.append((s, d, f))
                continue
            match_len = 0
            for i in range(len(prefix_parts), 0, -1):
                if d_parts_lower[:i] == prefix_parts[-i:]:
                    match_len = i
                    break
            missing = "/".join(install_prefix.split("/")[:len(prefix_parts) - match_len])
            if missing:
                new_file_list.append((s, f"{missing}/{d}", f))
            else:
                new_file_list.append((s, d, f))
        file_list = new_file_list
        log_fn(f"Auto-prefixed mod files under '{install_prefix}/' (where needed).")

    required_file_types = getattr(game, "mod_required_file_types", set())
    auto_strip = getattr(game, "mod_auto_strip_until_required", False)
    install_as_is = getattr(game, "mod_install_as_is_if_no_match", False)
    did_auto_strip = False
    if is_root_install:
        # A root-folder mod deploys into the game folder, not the mods folder:
        # the data-folder layout checks below (and their Set-Prefix prompt)
        # don't apply. E.g. a VTMB loader plugin ships bin/loader/x.vtm.
        required = required_file_types = set()

    # Game-root files (the root signal dirs, loose files with a root
    # extension) are not part of the data layout. Keep them out of the
    # auto-strip / prefix below and add them back unchanged: stripping a
    # wrapper to expose maps/ would DROP a top-level Vampire.exe (shallower
    # than the strip) and turn Bin/engine.dll into a loose engine.dll. The
    # caller sends them to "<mod> - Root".
    held_root: "list[tuple[str, str, bool]]" = []
    held_beside: "list[tuple[str, str, bool]]" = []
    root_exts = _game_root_exts(game)
    if not is_root_install:
        root_signal = {s.lower() for s in
                       getattr(game, "mod_root_folder_signal_dirs", None) or ()}
        if root_signal or root_exts:
            data_part, held = _split_root_files(file_list, root_signal, root_exts)
            if data_part and held:
                file_list, held_root = data_part, held
            elif root_exts:
                # Look under folders every file shares (Pack/Vampire.exe,
                # Pack/Bin/, Pack/Overhaul/maps/). Only for games with loose
                # root files (VTMB): a Bannerlord Module/bin/ must stay put.
                # A shared data folder (dlls/, maps/) or signal dir is not a
                # wrapper: stepping into dlls/ would make vampire.dll look
                # like a loose game-root DLL. A readme / licence beside the
                # wrapper (readme.txt + Pack/...) doesn't stop the search; it
                # is kept out of the strip below, at the mod's top.
                not_wrappers = required_lower | root_signal
                wrapper = _wrapper_path(file_list)
                for depth in range(1, len(wrapper) + 1):
                    if wrapper[depth - 1].lower() in not_wrappers:
                        break
                    unwrapped = _unwrap_level(file_list, depth)
                    data_part, held = _split_root_files(unwrapped, root_signal,
                                                        root_exts)
                    if data_part and held:
                        # Readmes at the top stay out of the strip below.
                        held_beside = [e for e in data_part if "/" not in e[1]
                                       and _is_incidental_entry(e)]
                        file_list = [e for e in data_part if e not in held_beside]
                        held_root = held
                        break

    if required and not check_mod_top_level(file_list, required):
        if auto_strip:
            file_list, did_auto_strip = try_auto_strip_top_level(
                file_list, required, protected_exts=required_file_types,
                protected_names=root_exts.skip)
            if did_auto_strip:
                log_fn("Auto-stripped top-level folder(s) so mod matches expected structure.")
        if not did_auto_strip and required_file_types:
            if check_mod_top_level_file_types(file_list, required_file_types):
                did_auto_strip = True
                log_fn("Mod contains recognised top-level file type(s) — skipping prefix check.")
            elif auto_strip:
                file_list, did_auto_strip = try_auto_strip_for_file_types(
                    file_list, required_file_types)
                if did_auto_strip:
                    log_fn("Auto-stripped top-level folder(s) to expose recognised file type(s).")
        if not did_auto_strip:
            placed = _place_with_game_files(game, file_list, log_fn)
            if placed is not None:
                file_list = placed
            elif install_as_is:
                log_fn("Mod structure unrecognised — installing as-is (no prefix applied).")
            else:
                prefix = on_need_prefix(required, file_list, mod_name) if on_need_prefix else None
                if prefix is None and on_need_prefix is not None:
                    log_fn("Install cancelled — mod structure not mapped.")
                    return None
                if prefix:
                    prefix = prefix.strip().strip("/").replace("\\", "/")
                    file_list = [(s, f"{prefix}/{d}", f) for s, d, f in file_list]
                    log_fn(f"Remapped mod files under '{prefix}/'.")
    elif (not required and required_file_types
          and not check_mod_top_level_file_types(file_list, required_file_types)):
        if auto_strip:
            file_list, did_auto_strip = try_auto_strip_for_file_types(
                file_list, required_file_types)
            if did_auto_strip:
                log_fn("Auto-stripped top-level folder(s) to expose recognised file type(s).")
        if not did_auto_strip:
            placed = _place_with_game_files(game, file_list, log_fn)
            if placed is not None:
                file_list = placed
            elif install_as_is:
                log_fn("Mod structure unrecognised — installing as-is (no prefix applied).")
            else:
                prefix = on_need_prefix(set(), file_list, mod_name) if on_need_prefix else None
                if prefix is None and on_need_prefix is not None:
                    log_fn("Install cancelled — mod structure not mapped.")
                    return None
                if prefix:
                    prefix = prefix.strip().strip("/").replace("\\", "/")
                    file_list = [(s, f"{prefix}/{d}", f) for s, d, f in file_list]
                    log_fn(f"Remapped mod files under '{prefix}/'.")

    post_strip_prefixes = getattr(game, "mod_folder_strip_prefixes_post", set())
    if post_strip_prefixes and not is_root_install:
        file_list = apply_strip_prefixes_to_file_list(file_list, post_strip_prefixes)

    return file_list + _free_names(held_beside, file_list + held_root) + held_root


_PAPERWORK_NAME = re.compile(
    r"read[ _-]?me|licen[cs]e|notice|copying|install|instruction|credit|"
    r"change[ _-]?log|changes|authors|guidance|technical[ _-]?notes|sha256sums",
    re.IGNORECASE)


def _place_with_game_files(game, file_list, log_fn):
    """place_by_known_files with this game's files; the new list, or None."""
    try:
        known = game.known_game_files() if hasattr(game, "known_game_files") \
            else frozenset()
    except Exception as exc:            # only a hint: ask as before
        log_fn(f"Could not read the game's own file list: {exc}")
        return None
    placed = place_by_known_files(file_list, known)
    if placed is None:
        return None
    file_list, place = placed
    log_fn(f"The mod replaces the game's own files in '{place}/': installed there.")
    return file_list


def place_by_known_files(file_list: "list[tuple[str, str, bool]]",
                         known: "frozenset[str]"
                         ) -> "tuple[list[tuple[str, str, bool]], str] | None":
    """Where a mod with no recognised folders belongs, from the game's own files.

    Each file is looked up in *known* (the game's data files, lowercased),
    with and without the folders every file shares (a wrapper such as
    MalkWhispers/), keeping as much of each path as still matches. Only when
    every file but the readmes replaces a game file, and all of them agree on
    one place, is the answer given: the file list
    moved there, and that place for the log. Anything less (a single new file,
    two possible places) returns None, and the user is asked as before."""
    if not known:
        return None
    by_name: "dict[str, list[str]]" = {}
    for path in known:
        by_name.setdefault(path.rsplit("/", 1)[-1], []).append(path)
    # Paperwork: a document named like one (readme, licence, install notes)
    # that the game has no file of that name of, at the mod's top (checked
    # below, once the place is known). Any other unknown file is content: a
    # new schemes/x.txt must not be taken for a readme, as the game's own sound
    # schemes are .txt files too.
    shared = _shared_wrapper_depth(file_list)

    def paperwork(d: str) -> bool:
        rel = Path(_norm_dst(d))
        return (rel.suffix.lower() in _ROOT_SIGNAL_DOC_EXTS
                and rel.name.lower() not in by_name
                and _PAPERWORK_NAME.search(rel.stem) is not None)
    core = [e for e in file_list if not e[2] and not paperwork(e[1])]
    if not core:
        return None
    found = None
    for depth in range(shared + 1):
        places = None
        for _s, d, _f in core:
            tail = "/".join(_norm_dst(d).split("/")[depth:]).lower()
            if not tail:
                return None
            here = {p[:-len(tail)].rstrip("/")
                    for p in by_name.get(tail.rsplit("/", 1)[-1], ())
                    if p == tail or p.endswith("/" + tail)}
            places = here if places is None else places & here
            if not places:
                break
        places = {p for p in places or () if p or depth}   # "" at depth 0: in place
        if len(places) > 1:
            return None                 # two places fit, and less below
        if places:
            found = (depth, places.pop())
            break                       # the longest match: folders and name
    if found is None:
        return None
    depth, place = found
    core_ids = {id(e) for e in core}
    for e in file_list:
        if id(e) not in core_ids and not e[2] \
                and len(_norm_dst(e[1]).split("/")[depth:]) > 1:
            return None     # "credits.txt" inside schemes/: content, and new
    # Paperwork above the content goes to the mod's top. One beside it (a
    # flat Mod/609.txt + Mod/credits.txt) could be content as well, and goes
    # with it: a readme there does no harm, a scheme at the top would be lost.
    top = min(len(_norm_dst(d).split("/")[depth:]) for _s, d, _f in core)
    moved, papers = [], []
    for e in file_list:
        s, d, f = e
        if id(e) in core_ids or f or len(_norm_dst(d).split("/")[depth:]) >= top:
            parts = _norm_dst(d).split("/")
            moved.append((s, "/".join(filter(None, [place] + parts[depth:])), f))
        else:                           # readmes stay at the mod's top
            papers.append((s, _norm_dst(d).rsplit("/", 1)[-1], f))
    out = moved + _free_names(papers, moved)
    if len({d.lower() for _s, d, _f in out}) != len(out):
        return None     # two files the game would see as one (609.txt, 609.TXT)
    return out, place


def _free_names(entries: "list[tuple[str, str, bool]]",
                others: "list[tuple[str, str, bool]]"
                ) -> "list[tuple[str, str, bool]]":
    """*entries* (top-level readmes held out of the strip), each renamed
    "name (2).ext", "name (3).ext"... when its destination is already taken
    by *others* (the final staged paths, and the top folders they imply) or
    an earlier entry, so the copy step never overwrites a file or a folder."""
    taken = set()
    for _s, d, _f in others:
        dst = _norm_dst(d).lower()
        taken.add(dst)
        taken.add(dst.split("/", 1)[0])
    out = []
    for s_, d, f in entries:
        dst = _norm_dst(d)
        base = Path(dst)
        n = 2
        while dst.lower() in taken:
            dst = _fit_name(base.stem, f" ({n}){base.suffix}")
            n += 1
        taken.add(dst.lower())
        out.append((s_, dst, f))
    return out


# ---------------------------------------------------------------- temp location
# Guards /tmp space accounting so parallel extractions (collection installs run
# several workers at once) don't all claim the same free space before any of
# them has started writing — Tk parity (gui/install_mod.py _tmp_space_reserved).
_tmp_space_lock = threading.Lock()
_tmp_space_reserved: int = 0   # bytes claimed by in-flight /tmp extractions


def _release_tmp_reservation(nbytes: int) -> None:
    global _tmp_space_reserved
    if nbytes:
        with _tmp_space_lock:
            _tmp_space_reserved = max(0, _tmp_space_reserved - nbytes)


def _is_disk_full_error(text: "str | None") -> bool:
    """True if *text* (tool stderr / exception text) reports out-of-space.

    Covers ENOSPC ("No space left") and the tmpfs size-cap case, which the
    kernel reports as EDQUOT — surfaced by 7z/tar as "Disk Quota Exceeded"."""
    if not text:
        return False
    low = text.lower()
    return any(s in low for s in (
        "disk quota exceeded", "quota exceeded",
        "no space left", "enospc", "edquot",
    ))


def _is_truncated_archive_error(text: "str | None") -> bool:
    """True if *text* (tool stderr / exception text) reports a truncated or
    incomplete archive — an interrupted download, not an extractor problem.

    Covers 7z ("Unexpected end of archive"), bsdtar on rar/tar ("Truncated
    input file: needed N bytes, only M available") and bsdtar's streaming zip
    reader, which hits the short deflate stream instead ("ZIP decompression
    failed (-5)")."""
    if not text:
        return False
    low = text.lower()
    return any(s in low for s in (
        "truncated", "unexpected end of archive",
        "unexpected end of file", "unexpected end of data",
        "unexpected eof", "premature end",
        "zip decompression failed",
    ))


def _is_small_fs(path: str, limit_gib: int = 8) -> bool:
    """True if *path*'s mount is small enough to be a tmpfs ramdisk (e.g. /tmp)."""
    try:
        st = os.statvfs(path)
        return st.f_blocks * st.f_frsize < limit_gib * 1024 ** 3
    except OSError:
        return False


_RAM_FS_TYPES = frozenset({"tmpfs", "ramfs"})
# Archives bigger than this never unpack into a RAM-backed /tmp, however much
# room it reports: a 16 GB tmpfs on a 32 GB machine "fits" a 6 GB mod while the
# RAM it lives in is already taken.
_RAM_EXTRACT_MAX = 2 * 1024 ** 3
# RAM that must stay available after a /tmp extraction.
_RAM_SPARE = 2 * 1024 ** 3


def _is_ram_backed(path: str) -> bool:
    """True if *path* lives on a tmpfs/ramfs mount (read from /proc/mounts)."""
    try:
        real = os.path.realpath(path)
        best, fstype = "", ""
        with open("/proc/mounts", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 3:
                    continue
                mnt = parts[1].replace("\\040", " ")
                if (real == mnt or real.startswith(mnt.rstrip("/") + "/")) \
                        and len(mnt) >= len(best):
                    best, fstype = mnt, parts[2]
        return fstype in _RAM_FS_TYPES
    except OSError:
        return _is_small_fs(path)


def _tmp_fits(need: int, headroom: int, reserved: int, tmp: str) -> "tuple[bool, str]":
    """Whether an extraction of *need* bytes may go into *tmp*, and why not."""
    if need + headroom + reserved >= _free_bytes(tmp):
        return False, "/tmp too small"
    if _is_ram_backed(tmp):
        if need > _RAM_EXTRACT_MAX:
            return False, "/tmp is in RAM and the mod is large"
        from Utils.extract_budget import _get_available_memory_bytes
        if need + reserved + _RAM_SPARE > _get_available_memory_bytes():
            return False, "/tmp is in RAM and not enough RAM is free"
    return True, ""


def _free_bytes(path: str) -> int:
    try:
        st = os.statvfs(path)
        return st.f_frsize * st.f_bavail
    except OSError:
        return 0


def _choose_extract_parent(archive_path: str, staging_root: Path,
                           log_fn: LogFn) -> "tuple[Path | None, int]":
    """Pick a temp-dir PARENT that can hold the extraction. Default /tmp is a
    RAM-backed tmpfs (Steam Deck: roughly half of RAM) — if the archive won't
    fit there with headroom, extract NEXT TO the staging folder (real disk)
    instead. This mirrors the Tk app's reroute logic — without it large mods
    fail with 'No space left on device'.

    Returns ``(parent, tmp_reserved_bytes)``: *parent* None = use /tmp, in
    which case *tmp_reserved_bytes* has been claimed from the shared /tmp
    reservation pool so concurrent extractions don't jointly overflow it —
    release it with :func:`_release_tmp_reservation` once the extract dir is
    deleted."""
    global _tmp_space_reserved
    # Real metadata size where available (`7z l` probe / zip headers), 15×
    # fallback otherwise — a compressed-size multiple alone undershoots extreme
    # texture packs (a 120 MB .7z that unpacks to 3.6 GB is 30×).
    need = get_uncompressed_size(archive_path)
    headroom = 512 * 1024 * 1024
    tmp = tempfile.gettempdir()
    with _tmp_space_lock:
        fits, why = _tmp_fits(need, headroom, _tmp_space_reserved, tmp)
        if fits:
            _tmp_space_reserved += need
            return None, need   # /tmp has room — claimed
    # /tmp too small, or RAM-backed and the mod too big for it → use the
    # staging filesystem (real disk).
    disk_parent = staging_root.parent if staging_root else None
    if disk_parent is not None:
        try:
            disk_parent.mkdir(parents=True, exist_ok=True)
            if need + headroom < _free_bytes(str(disk_parent)):
                log_fn(f"Extracting to disk ({disk_parent}) — {why} for "
                       f"~{need // (1024 * 1024)} MB.")
                return disk_parent, 0
            log_fn(f"Warning: extract target {disk_parent} may also be low on "
                   "space.")
            return disk_parent, 0
        except OSError:
            pass
    return None, 0


def _log_extract_location(extract_dir: Path, log_fn: LogFn) -> None:
    """Record where the archive unpacks and how much room is there, so
    disk-full failures are diagnosable from the log (Tk parity)."""
    try:
        free_gb = _free_bytes(str(extract_dir)) / (1024 ** 3)
        loc = "ramdisk" if _is_ram_backed(str(extract_dir)) else "disk"
        log_fn(f"Extracting to {extract_dir} ({loc}, {free_gb:.1f} GB free)")
    except OSError:
        log_fn(f"Extracting to {extract_dir}")


# ---------------------------------------------------------------- extraction
def _debackslash_extracted_tree(extract_dir: str, log_fn: LogFn) -> int:
    """Repair an extraction that kept Windows backslash path separators.

    Some ZIPs (commonly packed by PowerShell's ``Compress-Archive``, or Nexus
    mods zipped on Windows) store member names with ``\\`` separators, which
    violates the ZIP spec. Native extractors (7z/bsdtar) and Python's
    ``zipfile`` then create *flat* files whose names literally contain
    backslashes — e.g. a single file called ``r6\\scripts\\foo.reds`` — instead
    of a nested folder tree. Downstream staging resolves paths with forward
    slashes, so those flat entries never match and the mod stages 0 files
    ("nothing staged"). This sweep relocates every backslash-named entry to its
    proper nested location. Returns the number of entries moved. Idempotent and
    cheap when no backslash names exist (the common case).

    Faithful port of ``gui/install_mod.py:_debackslash_extracted_tree``.
    """
    root = Path(extract_dir)
    # Collect first so we don't mutate the tree mid-walk. Deepest paths first so
    # files move before we try to clean up their (now-empty) flat parents.
    try:
        offenders = [p for p in root.rglob("*") if "\\" in p.name]
    except OSError:
        return 0
    if not offenders:
        return 0
    moved = 0
    for entry in sorted(offenders, key=lambda p: len(str(p)), reverse=True):
        if not entry.exists():
            continue
        rel = str(entry.relative_to(root)).replace("\\", "/")
        target = root / rel
        if target == entry:
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if entry.is_dir():
                # A backslash-named directory: merge its contents, then drop it.
                target.mkdir(parents=True, exist_ok=True)
                for child in entry.iterdir():
                    dest = target / child.name
                    if not dest.exists():
                        shutil.move(str(child), str(dest))
                try:
                    entry.rmdir()
                except OSError:
                    pass
            else:
                if target.exists():
                    target.unlink()
                shutil.move(str(entry), str(target))
                moved += 1
        except OSError:
            continue
    if moved and log_fn is not None:
        log_fn(f"Normalised {moved} Windows backslash path(s) from archive.")
    return moved


def _fix_nonutf8_names_extracted_tree(extract_dir: str, log_fn: LogFn) -> int:
    """Repair extracted file/dir names that are not valid UTF-8.

    Archives packed on Windows without the UTF-8 name flag store member names in
    a legacy code page (CP437/CP1252). Extractors write those bytes verbatim, so
    a file meant to be ``himinbjörg.mp3`` lands on disk as the raw byte
    ``0x94`` — not valid UTF-8. The OS surfaces such names surrogate-escaped
    (``\\udc94``), which (a) crashed logging that embedded them and (b) makes
    filemap.rebuild_mod_index SKIP THE WHOLE MOD (its _is_utf8_safe check), so
    the mod silently contributes no files / plugins / conflicts.

    This sweep renames every non-UTF-8 entry to a valid UTF-8 name by decoding
    the raw bytes with a legacy code page (CP1252 first — the dominant Windows
    source; the resulting character may not be the visually-intended one, but
    the file becomes addressable and the mod works). Deepest-first so a renamed
    parent dir doesn't invalidate child paths. Returns entries renamed.
    Idempotent; cheap when all names are already UTF-8 (the common case).
    Thin wrapper over the neutral filemap.repair_nonutf8_names so the extract
    path and the Refresh (heal-on-disk) path share one implementation.
    """
    from Utils.filemap import repair_nonutf8_names
    return repair_nonutf8_names(extract_dir, log_fn=log_fn)


def _ensure_owner_access(root: str) -> None:
    """Make every extracted dir owner-rwx and file owner-rw (best effort)."""
    def _fix(path: str, add: int) -> None:
        try:
            mode = os.lstat(path).st_mode
            if not stat.S_ISLNK(mode) and (mode & add) != add:
                os.chmod(path, mode | add)
        except OSError:
            pass

    _fix(root, 0o700)
    for cur, dirs, files in os.walk(root):
        for d in dirs:
            _fix(os.path.join(cur, d), 0o700)
        for f in files:
            _fix(os.path.join(cur, f), 0o600)


def _extract_archive(archive_path: str, dest_dir: str, log_fn: LogFn,
                     cancel=None, error_sink: "list[str] | None" = None,
                     progress_cb: "Callable[[int], None] | None" = None,
                     concurrent_workers: int = 1) -> bool:
    """Extract *archive_path* into *dest_dir*. Native 7z → bsdtar → py7zr →
    Python zipfile/tarfile, mirroring gui.install_mod's fallback chain. After a
    successful native/zip extraction, backslash-named members are normalised
    into a real tree (see _debackslash_extracted_tree).

    *cancel* — optional ``threading.Event``; when set, the running native
    extractor (7z/bsdtar) is terminated and this returns False so the caller can
    clean up the partial extract dir (used by the collection-install pause).

    *error_sink* — optional list; each extractor's failure text is appended so
    the caller can classify the overall failure (e.g. disk-full → retry on a
    bigger filesystem).

    *progress_cb* — optional ``cb(percent)`` with real extraction progress.
    Only the 7z (``-bsp1``) and zipfile paths report; the rare fallbacks
    (bsdtar/py7zr/tarfile) never fire it, leaving the caller's indeterminate
    bar in place.

    *concurrent_workers* — how many extractions the caller may be running at
    once (1 for a plain single-mod install). When the "Extraction CPU
    threads" setting is "All", 7z's ``-mmt=on`` would otherwise let EVERY
    concurrent extraction claim every core; this divides the core count
    across them instead so N concurrent extractions don't each try to claim
    the whole machine."""
    ext = Path(archive_path).suffix.lower()

    def _note(err) -> None:
        if error_sink is not None:
            error_sink.append(str(err))

    # tar.* and plain .tar → tarfile directly.
    if ext in (".tar", ".gz", ".bz2", ".xz", ".tgz") or \
            archive_path.lower().endswith((".tar.gz", ".tar.bz2", ".tar.xz")):
        try:
            with tarfile.open(archive_path, "r:*") as tf:
                tf.extractall(dest_dir, filter="data")
            log_fn("Extracted with tarfile.")
            return True
        except Exception as exc:
            _note(exc)
            log_fn(f"tarfile failed ({exc}).")
            # fall through to the generic extractors

    def _ok() -> bool:
        # Some archives store Unix modes without owner read/write; 7z restores
        # them verbatim and the later copy into the profile fails with EACCES.
        _ensure_owner_access(dest_dir)
        # Native extractors (7z/bsdtar) and Python zipfile reproduce Windows
        # backslash member names as literal flat filenames; repair them into a
        # real tree so staging can resolve the paths (fixes "nothing staged").
        _debackslash_extracted_tree(dest_dir, log_fn)
        # Repair non-UTF-8 (legacy code page) names so the mod isn't skipped by
        # the index (rebuild_mod_index drops any mod with a non-UTF-8 filename).
        _fix_nonutf8_names_extracted_tree(dest_dir, log_fn)
        return True

    def _cancelled() -> bool:
        return cancel is not None and cancel.is_set()

    if _cancelled():
        return False

    # Extraction resource limits (Settings ▸ Downloads & Collections). Read per
    # archive so a settings change applies to the next extraction without a
    # restart — the INI parse is trivial next to the extractor spawn it gates.
    try:
        from Utils.ui_config import load_extraction_settings
        _limits = load_extraction_settings()
    except Exception:
        _limits = {}
    _threads = int(_limits.get("cpu_threads", 0) or 0)
    _low_prio = bool(_limits.get("low_priority", False))
    if _threads > 0:
        _mmt = f"-mmt={_threads}"          # explicit user choice — never overridden
    elif concurrent_workers > 1:
        # "All" threads × N concurrent extractions would let each one claim
        # every core at once — divide fairly instead of oversubscribing.
        _mmt = f"-mmt={max(1, (os.cpu_count() or 1) // concurrent_workers)}"
    else:
        _mmt = "-mmt=on"

    _7z = find_7z()
    if _7z:
        rc, err, killed = _run_extractor_cancellable(
            [_7z, "x", archive_path, f"-o{dest_dir}", "-y", _mmt, "-bsp1"],
            cancel, progress_cb=progress_cb, low_priority=_low_prio)
        if killed:
            log_fn("Extraction cancelled (7z terminated).")
            return False
        if rc == 0:
            log_fn("Extracted with 7z.")
            return _ok()
        _note(err)
        log_fn(f"7z failed ({err.strip()}), trying bsdtar…")
    if _cancelled():
        return False
    if shutil.which("bsdtar"):
        rc, err, killed = _run_extractor_cancellable(
            ["bsdtar", "-xf", archive_path, "-C", dest_dir], cancel,
            low_priority=_low_prio)
        if killed:
            log_fn("Extraction cancelled (bsdtar terminated).")
            return False
        if rc == 0 and any(os.scandir(dest_dir)):
            log_fn("Extracted with bsdtar.")
            return _ok()
        _note(err)
        log_fn(f"bsdtar failed ({err.strip()}), trying py7zr…")
    if _cancelled():
        return False
    try:
        import py7zr
        with py7zr.SevenZipFile(archive_path, "r") as z:
            z.extractall(dest_dir)
        log_fn("Extracted with py7zr.")
        return _ok()
    except Exception as exc:
        _note(exc)
        log_fn(f"py7zr failed ({exc}), trying zipfile…")
    if _cancelled():
        return False
    try:
        with zipfile.ZipFile(archive_path, "r") as z:
            infos = z.infolist()
            total = sum(i.file_size for i in infos) or 1
            done = 0
            last_pct = -1
            for info in infos:
                if _cancelled():
                    log_fn("Extraction cancelled (zipfile).")
                    return False
                z.extract(info, dest_dir)
                done += info.file_size
                if progress_cb is not None:
                    pct = min(100, int(done * 100 / total))
                    if pct != last_pct:
                        last_pct = pct
                        progress_cb(pct)
        log_fn("Extracted with zipfile.")
        return _ok()
    except Exception as exc:
        _note(exc)
        log_fn(f"zipfile failed ({exc}).")
    return False


def _run_extractor_cancellable(cmd: list, cancel,
                               progress_cb=None,
                               low_priority=False) -> "tuple[int, str, bool]":
    """Run *cmd* (7z/bsdtar), polling *cancel* so a pause/cancel kills the
    extractor promptly instead of waiting for it to finish. Returns
    ``(returncode, stderr, killed)`` — *killed* is True if we terminated it on a
    cancel request. When *cancel* is None this behaves like a blocking run.

    *progress_cb* — optional ``cb(percent)``; when given, stdout is kept (7z is
    invoked with ``-bsp1``) and scanned for percent updates. 7z redraws its
    progress line in place with backspaces rather than newlines, so the scan is
    a regex over raw chunks, not line reads. Both pipes are drained on
    background threads — waiting for the process first and reading after would
    deadlock once a pipe buffer fills.

    *low_priority* — run the extractor at low CPU and disk priority so it
    yields to foreground applications. CPU niceness is set post-spawn with
    ``os.setpriority`` (a ``preexec_fn`` is unsafe in this heavily-threaded
    process); disk priority via an ``ionice`` prefix when available — ionice
    exec()s the target without forking, so the PID (and thus terminate/renice)
    still reaches the extractor itself."""
    if low_priority and shutil.which("ionice"):
        # best-effort class 2 (lowest level) rather than idle class 3, which
        # can starve the extraction outright under sustained foreground I/O
        cmd = ["ionice", "-c2", "-n7"] + list(cmd)
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE if progress_cb is not None else subprocess.DEVNULL,
        stderr=subprocess.PIPE)
    if low_priority:
        try:
            os.setpriority(os.PRIO_PROCESS, proc.pid, 19)
        except (OSError, AttributeError):
            pass
    err_parts: "list[bytes]" = []

    def _drain_stderr():
        err_parts.append(proc.stderr.read() or b"")

    def _scan_stdout():
        # 7z prints "47%", innoextract "47.3%".
        pct_re = re.compile(rb"(\d{1,3})(?:\.\d+)?%")
        last = -1
        tail = b""
        while True:
            chunk = proc.stdout.read1(4096)
            if not chunk:
                break
            hits = pct_re.findall(tail + chunk)
            # keep a few trailing bytes so a percent split across chunks
            # ("4" | "7%") still matches next round
            tail = chunk[-8:]
            if hits:
                pct = min(100, int(hits[-1]))
                if pct != last:
                    last = pct
                    try:
                        progress_cb(pct)
                    except Exception:
                        pass

    readers = [threading.Thread(target=_drain_stderr, daemon=True)]
    if progress_cb is not None:
        readers.append(threading.Thread(target=_scan_stdout, daemon=True))
    for t in readers:
        t.start()

    killed = False
    while True:
        try:
            proc.wait(timeout=0.25 if cancel is not None else None)
            break
        except subprocess.TimeoutExpired:
            if cancel.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        pass
                killed = True
                break
    for t in readers:
        t.join(timeout=5)
    err = b"".join(err_parts).decode("utf-8", "replace")
    return (proc.returncode if proc.returncode is not None else -1, err, killed)


# ---------------------------------------------------------------- root detection
def _single_root_unwrap(extract_dir: Path) -> Path:
    """If the archive extracted into a single wrapper folder (and nothing else),
    descend ONE level — matches Tk's `unwrap_single_folder`. Must NOT loop down a
    chain: e.g. CET ships everything under `bin/x64/`, and descending the whole
    `bin`→`x64` chain would strip the required `bin/` structure (then the mod
    installs to the wrong place / triggers the prefix dialog)."""
    try:
        children = [c for c in extract_dir.iterdir() if c.name not in (".", "..")]
    except OSError:
        return extract_dir
    if len(children) == 1 and children[0].is_dir():
        return children[0]
    return extract_dir


def _find_fomod_archive(extract_dir: Path) -> Path | None:
    """Return the path to a `.fomod` file inside *extract_dir* if the archive
    is just a wrapper around one (optionally peeling a single top-level
    folder). A `.fomod` is itself a renamed 7z/zip — Nexus packages older
    Fallout/Oblivion mods this way and they need a second extraction pass
    before FOMOD detection can find `fomod/ModuleConfig.xml` (Tk parity)."""
    root = _single_root_unwrap(extract_dir)
    try:
        entries = list(root.iterdir())
    except OSError:
        return None
    fomods = [p for p in entries if p.is_file() and p.suffix.lower() == ".fomod"]
    if len(fomods) == 1:
        siblings = [p for p in entries if p != fomods[0]]
        if all(s.is_file() and s.suffix.lower() in
               (".txt", ".md", ".rtf", ".jpg", ".png", ".pdf") for s in siblings):
            return fomods[0]
    return None


# ------------------------------------------------------------ prepare / finish
class PreparedInstall:
    """An extracted-but-not-yet-staged archive. `extract_dir` lives until
    `cleanup()` (so an interactive FOMOD wizard can read images + the config and
    then call `finish_install`). When `fomod_base`/`fomod_config` are set the
    caller should run the wizard; otherwise it's a plain install."""
    def __init__(self, archive: Path, game, profile_dir: Path, mod_name: str,
                 extract_dir: Path, src_root: Path,
                 fomod_base: Path | None, fomod_config, prebuilt_meta=None,
                 on_need_prefix=None, on_files_dropped=None):
        self.archive = archive
        self.game = game
        self.profile_dir = profile_dir
        self.mod_name = mod_name
        self.extract_dir = extract_dir
        self.src_root = src_root
        self.fomod_base = fomod_base
        self.fomod_config = fomod_config
        # Optional NexusModMeta supplied by the caller (e.g. the Nexus browser,
        # which knows the real mod_id/file_id) — written verbatim instead of
        # parsing the (sometimes wrong) archive filename.
        self.prebuilt_meta = prebuilt_meta
        # Optional callback on_need_prefix(required, file_list, mod_name) -> str|None
        # invoked when a non-FOMOD mod's structure doesn't match the game and
        # auto-strip fails — the toolkit shows the Set-Prefix dialog. None = the
        # neutral default (install as-is).
        self.on_need_prefix = on_need_prefix
        # Optional callback on_files_dropped(mod_name, files) -> "keep" |
        # "replace" | "cancel", asked when replacing a Wabbajack-built mod
        # would delete files the new archive doesn't contain (a list author
        # may have built the mod from several archives). None = replace.
        self.on_files_dropped = on_files_dropped
        # BAIN complex-package detection (mutually exclusive with FOMOD — a
        # non-FOMOD archive is probed for a BAIN sub-package layout at prepare
        # time so the caller can show the picker before finish_install stages it).
        # bain_subpkgs is a list[BainSubPackage] (or None); bain_root is the
        # single-folder-unwrapped extract dir the sub-package paths are relative
        # to. readme_text / saved_bain_selections feed the picker.
        self.bain_subpkgs = None
        self.bain_root = None
        self.readme_text = None
        self.saved_bain_selections = None
        # FOMOD wizard context (set at prepare time when a FOMOD is detected):
        # saved selections from the previous install of this mod (global config
        # JSON, restores + green-highlights prior choices — Tk parity) and the
        # (installed, active, loose) file sets its conditions evaluate against.
        self.saved_fomod_selections = None
        self.fomod_context = (set(), set(), set())
        # RE / Fluffy bundle detection (games with mod_supports_bundles, probed
        # at prepare time when the archive is neither FOMOD nor BAIN): the
        # grouped BundleLayout + the single-folder-unwrapped dir its variant
        # paths live under. multi_mods is the sibling shape — every top-level
        # folder has a modinfo.ini but there's no bundle grouping, so each
        # folder installs as its own independent mod.
        self.bundle_layout = None
        self.bundle_root = None
        self.multi_mods = None
        # Set by finish_install when the user chose to Replace an existing mod:
        # keep its modlist position + carry its endorsed flag, per-requirement
        # ignore list, and root-folder-install flag onto the new install.
        self._preserve_position = False
        self._preserved_endorsed = False
        self._preserved_ignored_reqs = ""
        self._preserved_root_folder = False
        # Bytes claimed from the shared /tmp reservation pool while extract_dir
        # lives there (0 when extracted to disk) — released by cleanup().
        self._tmp_reserved = 0

    def is_fomod(self) -> bool:
        return self.fomod_base is not None and self.fomod_config is not None

    def fomod_has_steps(self) -> bool:
        """True when the FOMOD config has at least one install step (i.e. the
        wizard has something to show). A config with only requiredInstallFiles /
        conditionalFileInstalls and no <installSteps> installs headlessly — the
        wizard would open on an empty step list and crash."""
        return self.is_fomod() and bool(
            getattr(self.fomod_config, "steps", None))

    def is_bain(self) -> bool:
        return bool(self.bain_subpkgs)

    def is_bundle(self) -> bool:
        return self.bundle_layout is not None

    def is_multi_mod(self) -> bool:
        return bool(self.multi_mods)

    def cleanup(self):
        shutil.rmtree(self.extract_dir, ignore_errors=True)
        _release_tmp_reservation(self._tmp_reserved)
        self._tmp_reserved = 0


def prepare_archive(archive_path: str, game, profile_dir: Path, *,
                    log_fn: LogFn, progress_fn: Optional[ProgressFn] = None,
                    preferred_name: str = "", prebuilt_meta=None,
                    on_need_prefix=None, on_variant_choice=None, cancel=None,
                    concurrent_workers: int = 1,
                    on_files_dropped=None,
                    on_installer_variant=None) -> PreparedInstall | None:
    """Extract *archive_path* to a kept temp dir and detect FOMOD. The caller
    either runs the wizard (is_fomod) then `finish_install(prepared, selections)`,
    or just calls `finish_install(prepared, None)` for a plain/default install.
    Returns None on failure (and cleans up).

    *cancel* — optional ``threading.Event``; when set the extraction is aborted
    and the partial temp dir removed (returns None).

    *on_variant_choice* — optional ``(existing_name, new_name) -> str``
    callback, consulted when this file would otherwise silently merge into an
    already-installed mod with the same Nexus mod_id (see
    ``_existing_install_for_same_mod``). There is no reliable local signal
    that distinguishes a genuine hotfix/version-bump update (should merge)
    from an unrelated alternate file on the same mod page — e.g. a "Male"
    and "Female" variant of the same mod, both MAIN category, both then
    silently coerced into ONE folder even though they are different content
    (real report). Return "replace" to merge as before, "cancel" to abort,
    or anything else (typically "rename:<name>") to keep *new_name* — or a
    caller-supplied override — as its own separate install. None (the
    default, used by every non-interactive caller) preserves the old
    always-merge behaviour.

    *concurrent_workers* — see ``_extract_archive``; passed straight through.

    *on_installer_variant* — optional ``(mod_name, variants) -> str | None``
    callback, consulted for an installer .exe the game unpacks itself
    (``BaseGame.installer_variants``) when it has more than one variant.
    Return one of *variants*, or None to cancel the install. Without a callback
    the first (default) variant is installed."""
    archive = Path(archive_path)
    if not archive.is_file():
        log_fn(f"Install: archive not found: {archive_path}")
        return None
    staging_root = game.get_effective_mod_staging_path()
    if staging_root is None:
        log_fn("Install: no staging folder configured.")
        return None
    # Name the mod folder. Priority:
    #   1. preferred_name  — the caller forces it (Nexus browser, collections).
    #   2. prebuilt_meta   — the caller already resolved the Nexus file → use its
    #                        per-file display name if it has one.
    #   3. Nexus MD5/filename lookup — when logged in, name the folder after the
    #                        file's Nexus display name (e.g. "Engine Fixes - Main
    #                        File") and reuse the resolved meta as prebuilt_meta so
    #                        finish_install doesn't look it up a second time.
    #   4. _clean_mod_name — strip the archive stem (offline / not on Nexus).
    if preferred_name:
        # A forced name (collections use the author's mod title) must be as
        # Wine-addressable as every other route's: an unsanitised "C.O.I.N."
        # became a folder Mosaic later renamed to "C.O.I.N" on a refresh, leaving
        # the deployed symlinks dangling (141 missing files, the start plugin
        # among them, on Gate To Sovngarde). The collection installer takes the
        # folder name from this function's return value, so it stays consistent.
        try:
            from Utils.mods.mod_name_utils import sanitize_mod_folder_name
            mod_name = sanitize_mod_folder_name(preferred_name) or preferred_name
        except Exception:
            mod_name = preferred_name
    else:
        nexus_name = _nexus_file_display_name(prebuilt_meta, game)
        if not nexus_name:
            # Not supplied by the caller — try a live lookup ourselves. Reuse the
            # resolved meta downstream so the MD5 hash isn't recomputed later.
            resolved = _resolve_nexus_meta_for_naming(archive, game, log_fn)
            if resolved is not None:
                if prebuilt_meta is None:
                    prebuilt_meta = resolved
                nexus_name = _nexus_file_display_name(resolved, game)

        # A MAIN/UPDATE file for a mod that's ALREADY installed (e.g. a hotfix
        # downloaded via "Mod Manager Download" for a mod you already have)
        # would otherwise get its own per-file label here (e.g. "CET 1.37.1 -
        # Scripting fixes") and land in a brand-new folder alongside the
        # existing one ("Cyber Engine Tweaks") — a silent duplicate, not an
        # update: finish_install's collision check only ever sees the NEW
        # name, so it never recognizes this as the same mod, never prompts
        # Replace, and the existing entry's modlist position is untouched
        # while a second copy appears wherever new mods land. Nexus itself
        # categorizes each file (MAIN/UPDATE/OPTIONAL/OLD_VERSION/...), so
        # only auto-merge those two categories — an OPTIONAL file (e.g. "HD
        # Textures" alongside "Main File") is legitimately meant to coexist
        # as its own separate mod, not replace the existing install.
        existing_name = _existing_install_for_same_mod(staging_root, prebuilt_meta)
        if existing_name and existing_name != nexus_name:
            new_name = nexus_name or archive.stem
            if on_variant_choice is not None:
                choice = on_variant_choice(existing_name, new_name) or "cancel"
                if choice == "cancel":
                    log_fn("Install cancelled.")
                    return None
                if choice == "replace":
                    log_fn(f"'{new_name}' is a MAIN/UPDATE file for "
                           f"already-installed mod '{existing_name}' — "
                           f"merging into the existing install.")
                    nexus_name = existing_name
                elif choice.startswith("rename:"):
                    nexus_name = choice[len("rename:"):].strip() or new_name
                    log_fn(f"'{new_name}' kept as a separate install "
                           f"('{nexus_name}') from '{existing_name}'.")
                # else: keep nexus_name as new_name — installs separately.
            else:
                log_fn(f"'{new_name}' is a MAIN/UPDATE file for "
                       f"already-installed mod '{existing_name}' — naming "
                       f"the folder after the existing install instead.")
                nexus_name = existing_name

        mod_name = nexus_name or _clean_mod_name(archive.stem, game)
        if nexus_name:
            log_fn(f"Naming mod folder from Nexus: '{mod_name}'.")

    def _p(done, total, phase=None):
        if progress_fn is not None:
            progress_fn(done, total, phase)

    # An installer .exe the game knows how to unpack (VTMB's Unofficial Patch).
    variants = game.installer_variants(archive) \
        if hasattr(game, "installer_variants") else ()
    variant = variants[0] if variants else None
    if len(variants) > 1:
        if on_installer_variant is not None:
            variant = on_installer_variant(mod_name, list(variants))
            if variant not in variants:
                log_fn("Install cancelled.")
                return None
        else:
            log_fn(f"Installing the default variant: {variant}.")

    _p(0, 0, "Extracting")

    def _extract_progress(pct: int) -> None:
        # Real percent from 7z/zipfile; the fallback extractors never call this,
        # so the (0, 0) indeterminate bar above stays for them.
        _p(pct, 100, "Extracting")

    # Pick a temp parent big enough — /tmp is a RAM-backed tmpfs on the Deck, so
    # a large mod must extract to the staging disk instead (Tk parity).
    parent, tmp_reserved = _choose_extract_parent(str(archive),
                                                  Path(staging_root), log_fn)
    extract_dir = Path(tempfile.mkdtemp(prefix="mm_install_",
                                        dir=str(parent) if parent else None))
    _log_extract_location(extract_dir, log_fn)
    extract_errors: list[str] = []

    def _extract_to(dest: Path) -> bool:
        if variant is not None:
            return game.extract_installer(
                archive, dest, variant, log_fn=log_fn, cancel=cancel,
                error_sink=extract_errors, progress_cb=_extract_progress)
        return _extract_archive(str(archive), str(dest), log_fn,
                                cancel=cancel, error_sink=extract_errors,
                                progress_cb=_extract_progress,
                                concurrent_workers=concurrent_workers)

    extracted = _extract_to(extract_dir)
    if not extracted and (cancel is None or not cancel.is_set()):
        # The size estimate can undershoot (a solid .7z with no `7z` binary to
        # probe falls back to 15× compressed — extreme texture packs reach 30×),
        # so the pre-check can pass and the extraction still fill a small
        # RAM-backed /tmp. Retry ONCE on the staging disk — Tk parity
        # (gui/install_mod.py's disk-full reroute).
        disk_parent = Path(staging_root).parent
        if (any(_is_disk_full_error(e) for e in extract_errors)
                and _is_small_fs(str(extract_dir))
                and not _is_small_fs(str(disk_parent))):
            log_fn("Extraction filled the temp ramdisk — retrying on disk…")
            try:
                disk_parent.mkdir(parents=True, exist_ok=True)
                new_dir = Path(tempfile.mkdtemp(prefix="mm_install_",
                                                dir=str(disk_parent)))
            except OSError:
                new_dir = None
            if new_dir is not None:
                shutil.rmtree(extract_dir, ignore_errors=True)
                _release_tmp_reservation(tmp_reserved)
                tmp_reserved = 0
                extract_dir = new_dir
                _log_extract_location(extract_dir, log_fn)
                extracted = _extract_to(extract_dir)
    if not extracted:
        if cancel is not None and cancel.is_set():
            log_fn("Install: extraction cancelled — removing temp files.")
        elif any(_is_truncated_archive_error(e) for e in extract_errors):
            try:
                size_gb = archive.stat().st_size / (1024 ** 3)
                got = f" (file on disk is {size_gb:.2f} GB)"
            except OSError:
                got = ""
            log_fn(f"Install failed: the archive appears incomplete or "
                   f"truncated{got} — the download was likely interrupted. "
                   f"Re-download {archive.name} and try again.")
        elif variant is not None and extract_errors:
            log_fn(f"Install failed: {extract_errors[-1]}")
        else:
            log_fn("Install failed: could not extract the archive.")
        shutil.rmtree(extract_dir, ignore_errors=True)
        _release_tmp_reservation(tmp_reserved)
        return None

    # A `.fomod`-wrapper archive needs a second extraction pass before FOMOD
    # detection can find fomod/ModuleConfig.xml (Tk parity).
    fomod_wrapper = _find_fomod_archive(extract_dir)
    if fomod_wrapper is not None:
        log_fn(f"Archive contains a .fomod wrapper — extracting {fomod_wrapper.name}…")
        inner_dir = Path(tempfile.mkdtemp(prefix="mm_install_",
                                          dir=str(extract_dir.parent)))
        _p(0, 0, "Extracting")   # back to indeterminate for the second pass
        if _extract_archive(str(fomod_wrapper), str(inner_dir), log_fn,
                            cancel=cancel, progress_cb=_extract_progress,
                            concurrent_workers=concurrent_workers):
            shutil.rmtree(extract_dir, ignore_errors=True)
            extract_dir = inner_dir
        else:
            if cancel is not None and cancel.is_set():
                log_fn("Install: extraction cancelled — removing temp files.")
            else:
                log_fn("Install failed: could not extract the inner .fomod archive.")
            shutil.rmtree(inner_dir, ignore_errors=True)
            shutil.rmtree(extract_dir, ignore_errors=True)
            _release_tmp_reservation(tmp_reserved)
            return None

    src_root = _single_root_unwrap(extract_dir)
    # Shared Tk detection: case-insensitive fomod/moduleconfig.xml lookup with
    # wrapper-peel + bounded BFS. (Rebuilding the config path with a lowercase
    # "fomod" broke uppercase FOMOD/ dirs on case-sensitive filesystems and
    # misrouted such archives to the BAIN probe.)
    from Utils.installers.fomod_parser import (
        detect_fomod,
        detect_scripted_fomod,
        parse_module_config,
    )
    fomod_base: Path | None = None
    config = None
    fomod_result = detect_fomod(str(extract_dir))
    if fomod_result is not None:
        mod_root, config_path = fomod_result
        try:
            config = parse_module_config(config_path)
            fomod_base = Path(mod_root)
        except Exception as exc:
            log_fn(f"FOMOD parse failed ({exc}); will install verbatim.")
    elif detect_scripted_fomod(str(extract_dir)):
        log_fn("WARNING: This is a scripted (C#) FOMOD installer, which this "
               "manager cannot run. All files will be installed without "
               "showing any install options. If you need to choose optional "
               "components, look for an XML-based or manually-packaged "
               "version of this mod on Nexus.")
    prepared = PreparedInstall(archive, game, profile_dir, mod_name,
                               extract_dir, src_root, fomod_base, config,
                               prebuilt_meta=prebuilt_meta,
                               on_need_prefix=on_need_prefix,
                               on_files_dropped=on_files_dropped)
    prepared._tmp_reserved = tmp_reserved
    # A FOMOD was found but its ModuleConfig.xml would not parse: it installs
    # verbatim and must NOT be probed as a BAIN package instead (the collection
    # installer's BAIN branch checks this — see install_collection_archive).
    prepared.fomod_parse_failed = fomod_result is not None and config is None
    if fomod_base is not None:
        prepared.saved_fomod_selections = _read_saved_fomod_selections(
            game, mod_name, log_fn, profile_dir=profile_dir)
        try:
            prepared.fomod_context = _collection_plugin_context(game, profile_dir)
        except Exception:
            pass

    # BAIN is mutually exclusive with FOMOD (Tk parity): only probe an archive
    # with no FOMOD installer at all (a detected-but-unparseable FOMOD installs
    # verbatim, it must not fall into the BAIN picker). Detect a complex BAIN
    # layout so the caller can show the picker.
    if fomod_result is None and getattr(game, "supports_bain", True):
        try:
            from Utils.installers.bain_installer import (
                bain_unwrap_single_folder,
                detect_bain,
            )
            bain_root = bain_unwrap_single_folder(str(extract_dir))
            subpkgs = detect_bain(
                bain_root, extra_exts=getattr(game, "plugin_extensions", None))
        except Exception as exc:
            log_fn(f"BAIN detection failed ({exc}); will install verbatim.")
            subpkgs = None
            bain_root = str(extract_dir)
        if subpkgs:
            # Fill the per-package file sets here (worker thread) — the Qt
            # picker's win/lose recolour needs them and must not walk the
            # disk on the GUI thread.
            from Utils.installers.bain_installer import scan_subpackage_files
            scan_subpackage_files(subpkgs)
            prepared.bain_subpkgs = subpkgs
            prepared.bain_root = bain_root
            prepared.readme_text = _read_bain_readme(bain_root)
            prepared.saved_bain_selections = _read_saved_bain_selections(
                game, mod_name, log_fn, profile_dir=profile_dir)
            log_fn(f"BAIN package detected — {len(subpkgs)} sub-package(s).")

    # RE / Fluffy bundle & multi-mod probe (Tk parity: gui/install_mod.py chain
    # FOMOD → BAIN → bundle → multi-mod → plain). Only for games that opt in via
    # mod_supports_bundles; the two shapes are mutually exclusive by definition
    # (detect_multi_mod rules itself out when any modinfo.ini carries
    # nameasbundle/AddonFor).
    if (fomod_result is None and not prepared.bain_subpkgs
            and getattr(game, "mod_supports_bundles", False)):
        try:
            from Utils.profile.re_bundle import detect_multi_mod, detect_re_bundle
            bundle_root = unwrap_single_folder(str(extract_dir))
            layout = detect_re_bundle(bundle_root)
            if layout is not None:
                prepared.bundle_layout = layout
                prepared.bundle_root = bundle_root
                log_fn(f"Bundle detected: '{layout.bundle_name}' — "
                       f"{len(layout.groups)} group(s), "
                       f"{layout.variant_count} option(s).")
            else:
                multi = detect_multi_mod(bundle_root)
                if multi:
                    prepared.multi_mods = multi
                    prepared.bundle_root = bundle_root
                    log_fn(f"Multi-mod archive detected: {len(multi)} mod(s).")
        except Exception as exc:
            log_fn(f"Bundle detection failed ({exc}); will install verbatim.")
    return prepared


def _find_existing_mod_folder(staging_root: Path, mod_name: str) -> Path | None:
    """Case-insensitive lookup of an existing mod folder under *staging_root*.

    A plain ``(staging_root / mod_name).exists()`` misses an already-installed
    folder whose name differs only in case (e.g. Nexus file-display-name
    casing drifting between an author's file uploads) — on a case-sensitive
    filesystem that makes a genuine update look like a brand-new install: the
    Replace/Rename/Cancel prompt never fires, and the mod falls through to
    ``prepend_mod`` instead of ``ensure_mod_preserving_position``, silently
    losing its modlist position (the same class of bug already fixed
    case-insensitively on the modlist.txt side — see
    ``modlist.ensure_mod_preserving_position``'s docstring). Returns the
    matching folder's actual path, or None if no folder matches.
    """
    target = mod_name.casefold()
    try:
        for child in staging_root.iterdir():
            if child.is_dir() and child.name.casefold() == target:
                return child
    except OSError:
        pass
    return None


# Suffix of the sibling mod a Wabbajack/MO2 Root Builder install splits a mod's
# game-root files into. Same value as wabbajack_install.ROOT_MOD_SUFFIX; not
# imported from there, which would load the whole Wabbajack installer (and its
# downloaders) into every mod install.
_ROOT_COMPANION_SUFFIX = " - Root"


def _root_companion_folder(staging_root: Path, mod_name: str) -> "Path | None":
    """The ``"<mod_name> - Root"`` folder next to *mod_name*, when one exists and
    its meta.ini flags it as a Root Folder mod; else None."""
    folder = _find_existing_mod_folder(staging_root,
                                       mod_name + _ROOT_COMPANION_SUFFIX)
    if folder is None:
        return None
    try:
        from Nexus.nexus_meta import read_meta
        if read_meta(folder / "meta.ini").root_folder:
            return folder
    except Exception:
        pass
    return None


_WABBAJACK_SECTION_RE = re.compile(r"^\s*\[wabbajack\]\s*$", re.IGNORECASE | re.MULTILINE)


def _is_wabbajack_mod(folder: Path) -> bool:
    """True when *folder*'s meta.ini has the ``[Wabbajack]`` section the
    Wabbajack installer stamps on every mod it builds."""
    try:
        text = (folder / "meta.ini").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return bool(_WABBAJACK_SECTION_RE.search(text))


def _files_missing_from(old_root: Path, new_root: Path, *,
                        also: "Path | None" = None) -> "list[str]":
    """Files under *old_root* (relative, ``/``-separated, sorted) with no
    counterpart under *new_root* (or under *also*), compared
    case-insensitively. meta.ini is skipped: the install writes it."""
    have = set()
    for root in (new_root, also):
        if root is None:
            continue
        for dirpath, _dirs, files in os.walk(root):
            rel_dir = os.path.relpath(dirpath, root)
            for f in files:
                have.add(os.path.normpath(os.path.join(rel_dir, f))
                         .replace(os.sep, "/").lower())
    missing = []
    for dirpath, _dirs, files in os.walk(old_root):
        rel_dir = os.path.relpath(dirpath, old_root)
        for f in files:
            rel = os.path.normpath(os.path.join(rel_dir, f)).replace(os.sep, "/")
            if rel.lower() != "meta.ini" and rel.lower() not in have:
                missing.append(rel)
    return sorted(missing, key=str.lower)


def _carry_files_over(old_root: Path, new_root: Path, rels: "list[str]") -> None:
    """Hardlink (or copy) *rels* from *old_root* into *new_root*, joining any
    folder the new files already use under another casing."""
    for rel in rels:
        # No listing cache: folders created for earlier files must be seen.
        dst = _resolve_dst_case(new_root, rel)
        dst.parent.mkdir(parents=True, exist_ok=True)
        _link_or_copy(old_root / rel, dst)


def _split_root_files(file_list: "list[tuple[str, str, bool]]",
                      signal_dirs: "set[str]",
                      root_exts: "set[str] | None" = None
                      ) -> "tuple[list[tuple[str, str, bool]], list[tuple[str, str, bool]]]":
    """Split a staged (src, dst, is_folder) list into (data, root): entries
    whose destination's top folder is one of *signal_dirs* (lowercase), and
    top-level files with an extension in *root_exts* (lowercase; VTMB's
    patched Vampire.exe, the HD Overhaul's d3d9.dll), go to root, unchanged."""
    exts = _as_root_exts(root_exts)
    data, root = [], []
    for entry in file_list:
        top = entry[1].replace("\\", "/").split("/", 1)[0].lower()
        is_root = top in signal_dirs or _is_loose_root_file(entry[1], exts)
        (root if is_root else data).append(entry)
    return data, root


def _tops_are_data(tops: "Iterable[tuple[str, bool]]", game) -> bool:
    """True when the top-level entries *tops* (name, is_folder) are only the
    game's data folders (BaseGame.mod_required_top_level_folders), besides
    meta.ini and readmes, with at least one data folder."""
    required = {r.lower() for r in
                getattr(game, "mod_required_top_level_folders", None) or ()}
    if not required:
        return False
    saw_data = False
    for name, is_folder in tops:
        if is_folder:
            if name.lower() not in required:
                return False
            saw_data = True
        elif name.lower() != "meta.ini" and not _is_incidental_loose_file(name):
            return False
    return saw_data


def _is_data_layout(mod_dir: Path, game) -> bool:
    """True when *mod_dir* holds only the game's data folders (_tops_are_data)."""
    try:
        return _tops_are_data(((e.name, e.is_dir()) for e in mod_dir.iterdir()), game)
    except OSError:
        return False


def _file_list_is_data_layout(file_list: "list[tuple[str, str, bool]]", game) -> bool:
    """_tops_are_data for a staged (src, dst, is_folder) list."""
    tops: "dict[str, bool]" = {}
    for _s, dst, is_folder in file_list:
        parts = dst.replace("\\", "/").strip("/").split("/")
        if parts == [""]:
            continue
        tops[parts[0]] = tops.get(parts[0], False) or len(parts) > 1 or is_folder
    return _tops_are_data(tops.items(), game)


def _root_beside_data(file_list: "list[tuple[str, str, bool]]", game) -> bool:
    """True when *file_list* is game-root files beside a plain data layout
    (VTMB: Vampire.exe or bin/ next to maps/): an archive that belongs split
    into "<mod>" and "<mod> - Root", never whole in one of them."""
    signal = {s.lower() for s in
              getattr(game, "mod_root_folder_signal_dirs", None) or ()}
    if not signal:
        return False
    exts = _game_root_exts(game)
    # Also inside folders every file shares (Pack/bin/ + Pack/materials/; a
    # root install keeps them), but never inside a data or signal folder.
    not_wrappers = signal | {r.lower() for r in
                             getattr(game, "mod_required_top_level_folders", None) or ()}

    wrapper = _wrapper_path(file_list)
    for depth in range(0, len(wrapper) + 1):
        if depth and wrapper[depth - 1].lower() in not_wrappers:
            break
        data, root = _split_root_files(_unwrap_level(file_list, depth), signal, exts)
        if root and _file_list_is_data_layout(data, game):
            return True
    return False


def _is_root_companion_name(name: str) -> bool:
    """True for a "<mod> - Root" folder name, in any letter case (the mods
    folder is looked up case-insensitively)."""
    return name.lower().endswith(_ROOT_COMPANION_SUFFIX.lower())


def _companion_gets_data_msg(mod_name: str) -> str:
    base = mod_name[:-len(_ROOT_COMPANION_SUFFIX)]
    return (f"'{mod_name}' not installed: the archive also holds data "
            f"folders, which would deploy to the game root from this Root "
            f"Folder mod. Install it as '{base}' instead; that splits it "
            f"between '{base}' and its '{_ROOT_COMPANION_SUFFIX.strip()}' "
            f"folder. Any previous version was kept.")


class _RootPart(NamedTuple):
    """A mod's staged "- Root" folder: *old* is the one it replaces, if any."""
    folder: Path
    old: "Path | None"
    old_id: "tuple[int, int] | None"
    swap_dir: Path


def _stage_root_companion(game, staging_root: Path, mod_name: str,
                          staged: "list[tuple[str, str, bool]]", src_root: str,
                          log_fn: LogFn, *, keep_split: bool = False,
                          scratch: "list[Path]") -> "tuple[_RootPart | None, list[tuple[str, str, bool]]]":
    """Collection install of a plain archive: stage its files under the game's
    root signal dirs for ``"<mod_name> - Root"`` (a Root Folder mod), in a new
    scratch folder that is added to *scratch*, and return ``(that part, the
    rest of staged)``; ``(None, staged)`` when
    there is nothing to split or a same-named folder that isn't a Root Folder
    mod is in the way (the archive then installs whole, as before).

    A collection reinstalls silently, so an existing ``- Root`` folder gets
    its files replaced; its meta.ini is kept."""
    signal_dirs = {s.lower() for s in
                   getattr(game, "mod_root_folder_signal_dirs", None) or ()}
    if not signal_dirs or mod_name.endswith(_ROOT_COMPANION_SUFFIX):
        return None, staged
    data, root = _split_root_files(
        staged, signal_dirs, _game_root_exts(game))
    # keep_split: the mod is already "<mod>" + "<mod> - Root", so even an
    # archive that is all root files refreshes the "- Root" folder.
    if not root or (not data and not keep_split):
        return None, staged
    old = companion = _root_companion_folder(staging_root, mod_name)
    old_id = _folder_id(old)
    old_meta = None
    if companion is None:
        if _find_existing_mod_folder(staging_root,
                                     mod_name + _ROOT_COMPANION_SUFFIX) is not None:
            log_fn(f"'{mod_name}': a folder named '{mod_name}{_ROOT_COMPANION_SUFFIX}' "
                   f"that isn't a Root Folder mod is in the way; installing the "
                   f"archive whole.")
            return None, staged
        companion = staging_root / (mod_name + _ROOT_COMPANION_SUFFIX)
    else:
        try:
            old_meta = (companion / "meta.ini").read_bytes()
        except OSError:
            old_meta = None
    swap_dir = _make_swap_dir(staging_root)
    scratch.append(swap_dir)
    new = swap_dir / "new"
    new.mkdir()
    _copy_file_list(root, src_root, new, log_fn)
    if old_meta is not None:
        (new / "meta.ini").write_bytes(old_meta)
    else:
        (new / "meta.ini").write_text("[General]\nrootFolder=true\n", encoding="utf-8")
    log_fn(f"'{mod_name}': {len(root)} game-root file(s) go to "
           f"'{companion.name}' (a Root Folder mod).")
    return _RootPart(companion, old, old_id, swap_dir), data


def _drop_scratch(folders: "Iterable[Path | None]") -> None:
    """Delete these scratch folders, except one an old mod folder had to stay in
    (:class:`_OldFolderKept`)."""
    for folder in folders:
        if folder is not None and not any(folder.glob("old/*")):
            shutil.rmtree(folder, ignore_errors=True)


def _make_swap_dir(staging_root: Path) -> Path:
    """Hidden scratch folder for an install: the new files are staged in
    ``<swap>/new``, away from the mods, until :func:`_swapped_in`.

    Created next to the staging root, or inside it (scans skip it there, see
    modlist.is_scratch_folder) if its parent isn't writable or is on another
    filesystem: putting the files in place is then a rename, not a copy."""
    last_exc: "OSError | None" = None
    for parent in (staging_root.parent, staging_root):
        try:
            if os.stat(parent).st_dev != os.stat(staging_root).st_dev:
                continue
            return Path(tempfile.mkdtemp(prefix=SCRATCH_PREFIX, dir=parent))
        except OSError as exc:
            last_exc = exc
    assert last_exc is not None
    raise last_exc


# Held while folders are put in place, or back: a folder an install has just
# placed, and may take out again, can't be replaced by another one meanwhile.
# Reentrant for a mod and its "- Root" folder.
_place_lock = threading.RLock()


class _OldFolderKept(OSError):
    """A swap failed and the old mod folder couldn't be put back either. The
    message says where it is kept."""


class _NewFolderLeft(OSError):
    """An install failed and its new folder couldn't be taken out again. The
    message says which."""


_UNKNOWN_FOLDER = (0, 0)


def _folder_id(folder: "Path | None") -> "tuple[int, int] | None":
    """Tells a folder from another one that has its name later on. None only for
    no folder; one that can't be read is _UNKNOWN_FOLDER, the same as no other."""
    if folder is None:
        return None
    try:
        st = os.stat(folder)
    except OSError:
        return _UNKNOWN_FOLDER
    return st.st_dev, st.st_ino


def _move_into_place(src: Path, dst: Path) -> None:
    """Rename *src* to *dst*, all at once; never onto or into another folder."""
    if os.path.lexists(dst):        # a rename would replace an empty one
        raise FileExistsError(17, "a folder with that name is in the way", str(dst))
    os.rename(src, dst)


def _swap_in_staged(old_root: "Path | None", new_root: Path, final_root: Path,
                    swap_dir: Path, *, old_id: "tuple[int, int] | None" = None) -> None:
    """:func:`_swapped_in` with nothing else depending on it."""
    with _swapped_in(old_root, new_root, final_root, swap_dir, old_id=old_id):
        pass


@contextlib.contextmanager
def _swapped_in(old_root: "Path | None", new_root: Path, final_root: Path, swap_dir: Path,
                *, old_id: "tuple[int, int] | None" = None):
    """Put the fully staged *new_root* at *final_root*, in place of *old_root*
    (the same folder, possibly in different casing; None for a new mod), then
    run the block: whatever must succeed together with this. The old folder is
    only deleted after that. On a failure, the block's too, the new folder is
    taken out again and the old one put back, or they were never moved.
    If the old one can't be put back it stays in its scratch folder and
    :class:`_OldFolderKept` says where. *swap_dir* is removed otherwise.

    Only scratch folders are ever deleted: another install may have made a mod
    folder of any name meanwhile. For the same reason *old_id* is the
    :func:`_folder_id` of *old_root* from before the new files were staged: if
    it is another folder now (the mod was updated meanwhile), that one stays
    and this install fails."""
    home = swap_dir                     # the scratch folder everything moves through
    scratch = [home]
    parked: "Path | None" = None        # where the old folder is, while moved aside
    swapped = False

    def begin() -> None:
        nonlocal parked, swapped
        if old_root is None:
            _move_into_place(new_root, final_root)
            swapped = True
        else:
            if old_id is not None and (old_id == _UNKNOWN_FOLDER
                                       or _folder_id(old_root) != old_id):
                raise FileExistsError(17, "another install replaced or removed it meanwhile",
                                      str(old_root))
            (home / "old").mkdir()
            os.rename(old_root, home / "old" / old_root.name)
            parked = home / "old" / old_root.name

    _place_lock.acquire()
    try:
        try:
            begin()
        except FileExistsError:
            raise
        except OSError:
            # swap_dir may be on another filesystem: use a scratch folder next
            # to the mod. The new files are copied there first: that can fail,
            # or take long.
            home = Path(tempfile.mkdtemp(prefix=SCRATCH_PREFIX, dir=final_root.parent))
            scratch.append(home)
            shutil.move(str(new_root), str(home / "new"))
            new_root = home / "new"
            begin()
        if not swapped:
            _move_into_place(new_root, final_root)
            swapped = True
        yield
        parked, swapped = None, False
    except BaseException as exc:
        try:
            if swapped:
                os.rename(final_root, home / "undone")
            if parked is not None:
                _move_into_place(parked, old_root)
        except OSError as back:
            why = back.strerror or back
            if parked is None:
                raise _NewFolderLeft(
                    f"{exc}; couldn't take '{final_root.name}' out again either "
                    f"({why}) -- delete {final_root}") from exc
            scratch.remove(home)
            raise _OldFolderKept(
                f"{exc}; couldn't put '{old_root.name}' back either ({why}). It is "
                f"kept at {parked} -- move it back to {old_root}") from exc
        raise
    finally:
        _place_lock.release()
        for folder in scratch:
            shutil.rmtree(folder, ignore_errors=True)


def finish_install(prepared: "PreparedInstall", fomod_selections, *,
                   log_fn: LogFn, progress_fn: Optional[ProgressFn] = None,
                   on_exists=None, bain_selections=None) -> str | None:
    """Stage the prepared archive. *fomod_selections* is the wizard's
    {step_idx: {group: [plugins]}} dict (or None → FOMOD defaults / plain copy).
    *bain_selections* is the BAIN picker's ``{"selected": [name, ...]}`` dict for
    a BAIN package (or None → its default "00"-prefixed sub-packages).
    Always cleans up the extract dir. Returns the installed mod name (None on
    cancel).

    *on_exists* — optional callback invoked when the destination mod folder
    already exists: ``on_exists(mod_name, conflict) -> str`` returning one of
    ``"replace"`` (wipe + reinstall, keep modlist position + endorsed flag),
    ``"rename:<newname>"`` (install as a NEW mod), or ``"cancel"``. *conflict* is
    True on a re-prompt when a chosen rename target is itself taken. When
    *on_exists* is None the existing folder is silently replaced (collection /
    quick-update path)."""
    p = prepared
    staging_root = Path(p.game.get_effective_mod_staging_path())
    staging_root.mkdir(parents=True, exist_ok=True)
    dest_root = (_find_existing_mod_folder(staging_root, p.mod_name)
                or staging_root / p.mod_name)

    def _pp(done, total, phase=None):
        if progress_fn is not None:
            progress_fn(done, total, phase)

    # Multi-mod archives install several independent mods — route them to their
    # own loop (the single-mod exists-prompt below is keyed on the archive name,
    # which never becomes a mod folder for this shape).
    if p.is_multi_mod():
        return _install_multi_mod(p, log_fn, _pp)

    # Reinstall/update of an RE bundle: carry the user's saved option selection
    # (and order) onto the freshly detected spec before the folder is wiped —
    # captured only on replace, a rename installs as a NEW mod (Tk parity).
    old_bundle_spec = None

    # The existing folder a Replace will swap out. It stays untouched until the
    # new files are fully staged (into a scratch folder, see _make_swap_dir):
    # staging can still be cancelled — the Set-Prefix dialog for an archive
    # with no recognised top-level folders fires mid-staging — and a cancel or
    # failure must leave the old install exactly as it was.
    replacing: "Path | None" = None

    # Existing same-named folder: ask the caller what to do (replace / rename /
    # cancel), or — with no callback — silently replace (collection installs).
    if dest_root.exists():
        if on_exists is None:
            # Silent replace is still a replace: keep the mod's modlist slot and
            # carry its endorsed flag + per-requirement ignore list, exactly like
            # the interactive Replace path (Tk parity: overwrote_existing →
            # was_existing_mod → ensure_mod_preserving_position).
            try:
                from Nexus.nexus_meta import read_meta
                _old = read_meta(dest_root / "meta.ini")
                p._preserved_endorsed = bool(_old.endorsed)
                p._preserved_ignored_reqs = \
                    getattr(_old, "ignored_requirements", "") or ""
                p._preserved_root_folder = bool(getattr(_old, "root_folder", False))
            except Exception:
                p._preserved_endorsed = False
            if p.is_bundle():
                old_bundle_spec = _read_old_bundle_spec(dest_root)
            log_fn(f"Replacing existing mod folder: {p.mod_name}")
            replacing = dest_root
            # Recreate under the new (canonical) casing, not whatever casing
            # the old on-disk folder happened to have — dest_root may have
            # resolved to a case-insensitive match above.
            dest_root = staging_root / p.mod_name
            p._preserve_position = True
        else:
            conflict = False
            while dest_root.exists():
                action = on_exists(p.mod_name, conflict)
                if action == "cancel" or not action:
                    log_fn(f"Install cancelled — '{p.mod_name}' already exists.")
                    p.cleanup()
                    return None
                if action == "replace":
                    # Carry the old install's endorsed flag + per-requirement
                    # ignore list onto the new one.
                    try:
                        from Nexus.nexus_meta import read_meta
                        _old = read_meta(dest_root / "meta.ini")
                        p._preserved_endorsed = bool(_old.endorsed)
                        p._preserved_ignored_reqs = \
                            getattr(_old, "ignored_requirements", "") or ""
                        p._preserved_root_folder = bool(getattr(_old, "root_folder", False))
                    except Exception:
                        p._preserved_endorsed = False
                    if p.is_bundle():
                        old_bundle_spec = _read_old_bundle_spec(dest_root)
                    log_fn(f"Replacing existing mod folder: {p.mod_name}")
                    replacing = dest_root
                    # Recreate under the new (canonical) casing — see the
                    # matching comment in the silent-replace branch above.
                    dest_root = staging_root / p.mod_name
                    p._preserve_position = True
                    break
                if action.startswith("rename:"):
                    new_name = action.split(":", 1)[1].strip()
                    if not new_name or new_name == p.mod_name:
                        conflict = True
                        continue
                    p.mod_name = new_name
                    dest_root = (_find_existing_mod_folder(staging_root, p.mod_name)
                                or staging_root / p.mod_name)
                    # Loop: if the new name is ALSO taken, re-prompt (conflict).
                    conflict = dest_root.exists()
                    # rename installs as a NEW mod (no position preserve).
                    continue
                # Unknown action → treat as cancel (safe default).
                p.cleanup()
                return None

    # Plain (non-FOMOD/BAIN/bundle) archive: is this a root-folder install?
    # is_root_install mirrors Tk: it's THIS mod's root_folder meta flag
    # (default False), NOT a game flag — or an archive whose whole top level is
    # one of the game's root signal dirs. Stage from the RAW extract dir (like
    # Tk's direct-install path), NOT the single-folder-unwrapped src_root: e.g.
    # CET ships everything under bin/x64/, and staging from an unwrapped root
    # would have stripped the required bin/ folder.
    is_plain = not (p.is_fomod() or p.is_bain() or p.is_bundle())
    is_root = False
    root_prefix = ""
    stage_root = str(p.extract_dir)
    signal_dirs = {s.lower() for s in
                   getattr(p.game, "mod_root_folder_signal_dirs", None) or ()}
    if is_plain:
        is_root = bool(getattr(p.prebuilt_meta, "root_folder", False)
                       if p.prebuilt_meta is not None else False)
        if is_root:
            # Already flagged root (e.g. a collection manifest): loose plugin
            # files still need their folder (VTMB Cheat Menu 0.8).
            payload = find_root_payload(stage_root, p.game)
            if payload is not None and payload[1]:
                stage_root, root_prefix = payload
                log_fn(f"Loose plugin file(s) — placing them under "
                       f"'{root_prefix}/'.")
        else:
            payload = find_root_payload(stage_root, p.game)
            if payload is not None:
                is_root = True
                root_dir, root_prefix = payload
                if root_dir != stage_root:
                    log_fn(f"Unwrapped '{Path(root_dir).relative_to(stage_root).as_posix()}/' "
                           f"from the archive.")
                    stage_root = root_dir
                if root_prefix:
                    log_fn(f"Loose plugin file(s) — placing them under "
                           f"'{root_prefix}/' as a Root Folder mod.")
                else:
                    log_fn("Detected a root-folder-only archive structure — "
                           "installing as a Root Folder mod.")

    # Updating a mod that a Wabbajack/MO2 Root Builder install split in two
    # ("<mod>" with the Nexus meta + "<mod> - Root" with the game-root files):
    # a root-layout archive replaces the "- Root" folder's files, and the new
    # version is recorded in "<mod>"'s meta.ini. "<mod>" keeps its files.
    meta_root: "Path | None" = None
    if replacing is not None and is_plain and is_root:
        companion = _root_companion_folder(staging_root, p.mod_name)
        if companion is not None:
            log_fn(f"Root-layout update — replacing the files in "
                   f"'{companion.name}'; '{replacing.name}' keeps its files "
                   f"and gets the new version.")
            meta_root = replacing
            replacing = dest_root = companion
    if is_root and meta_root is None:
        p._preserved_root_folder = True

    # A mixed archive (root signal dirs next to data folders, e.g. CaineLight's
    # bin/loader + materials/ + shaders/): its files under the signal dirs go
    # to the "<mod> - Root" folder (a Root Folder mod), the rest to "<mod>".
    # An existing "- Root" folder gets its files replaced; otherwise one is
    # created (companion_is_new). Decided after staging (split_companion is
    # only the candidate); root_swap holds the staged root files.
    split_companion: "Path | None" = None
    companion_is_new = False
    split_blocked = False
    root_swap: "Path | None" = None
    if (is_plain and not is_root and signal_dirs
            and not _is_root_companion_name(p.mod_name)):
        split_companion = _root_companion_folder(staging_root, p.mod_name)
        companion_name = p.mod_name + _ROOT_COMPANION_SUFFIX
        if split_companion is None and \
                _find_existing_mod_folder(staging_root, companion_name) is None:
            split_companion = staging_root / companion_name
            companion_is_new = True
        # else: a same-named folder that isn't a Root Folder mod; leave the
        # archive whole rather than mix files into it.
        split_blocked = split_companion is None

    # Build the install in a scratch folder; dest_root goes back to final_root
    # once it's in place.
    replacing_id = _folder_id(replacing)
    companion_id = _folder_id(split_companion)
    final_root = dest_root
    swap_dir = _make_swap_dir(staging_root)
    dest_root = swap_dir / "new"

    cancelled = False
    bain_selected: "list[str] | None" = None
    try:
        if p.is_fomod():
            # Persist the wizard's choices (restored + highlighted next time).
            # None = headless defaults install → nothing to remember (Tk parity).
            if fomod_selections is not None:
                _persist_fomod_selection(p.game, p.mod_name, fomod_selections,
                                         profile_dir=p.profile_dir)
            ok = _install_fomod(p.fomod_base, p.fomod_config, dest_root,
                                fomod_selections, log_fn, _pp,
                                context=p.fomod_context)
            if not ok:
                log_fn("FOMOD resolve failed — installing all files verbatim.")
                _copy_tree(p.src_root, dest_root, log_fn, _pp)
        elif p.is_bain():
            # BAIN: merge the selected sub-packages (later ones override earlier),
            # with paths relative to the unwrapped bain_root — mirroring the
            # collection install path.
            from Utils.installers.bain_installer import resolve_bain_files
            if bain_selections is not None and isinstance(
                    bain_selections.get("selected"), list):
                bain_selected = list(bain_selections["selected"])
            else:
                bain_selected = [pkg.name for pkg in p.bain_subpkgs
                                 if pkg.default_selected]
                log_fn("BAIN: using default sub-package selection.")
            file_list = resolve_bain_files(p.bain_subpkgs, set(bain_selected))
            log_fn(f"BAIN: {len(bain_selected)} sub-package(s), "
                   f"{len(file_list)} file(s) to install.")
            dest_root.mkdir(parents=True, exist_ok=True)
            _copy_file_list(file_list, p.bain_root, dest_root, log_fn)
        elif p.is_bundle():
            # RE / Fluffy bundle: installs as ONE normal mod. The original
            # option folders are tucked into a hidden <mod>/.mm_bundle/ library
            # (skipped by the file scanner); the selected options are
            # materialised (hardlinked) onto the mod root. The structure +
            # selection live in meta.ini's [Bundle] section; the Bundle Options
            # tab re-materialises on change. Downstream (scan/filemap/deploy/
            # update) sees a normal mod.
            from Utils.profile.re_bundle import (
                BUNDLE_LIB_DIR,
                layout_to_spec,
                materialize_selection,
                merge_bundle_spec,
                write_bundle_spec,
            )
            layout = p.bundle_layout
            spec = layout_to_spec(layout)
            log_fn(f"Installing bundle '{layout.bundle_name}' as one mod "
                   f"'{p.mod_name}'.")
            if old_bundle_spec is not None:
                spec = merge_bundle_spec(spec, old_bundle_spec)
                log_fn("Bundle: preserved existing option selection across "
                       "reinstall/update.")
            # Stash every extracted top-level folder under <mod>/.mm_bundle/.
            lib_dir = dest_root / BUNDLE_LIB_DIR
            lib_dir.mkdir(parents=True, exist_ok=True)
            for child in sorted(Path(p.bundle_root).iterdir()):
                if child.is_dir():
                    _copy_file_list(resolve_direct_files(str(child)),
                                    str(child), lib_dir / child.name, log_fn)
            # Persist the spec + materialise the selection. _write_install_meta
            # below preserves the [Bundle] section (write_meta keeps foreign
            # sections intact).
            write_bundle_spec(dest_root / "meta.ini", spec)
            materialize_selection(dest_root, spec)
            log_fn(f"Bundle: {len(spec.selected_folders())} of "
                   f"{layout.variant_count} option(s) active.")
        else:
            # Non-FOMOD: build + normalise the file list to the game's expected
            # structure (strip/required-top-level/auto-strip/prefix), EXACTLY like
            # the Tk installer, then copy. This is what makes e.g. CET land under
            # bin/x64 instead of installing verbatim. is_root / stage_root were
            # worked out before the Replace setup above.
            file_list = stage_file_list(
                p.game, stage_root, is_root_install=is_root,
                mod_name=p.mod_name, on_need_prefix=p.on_need_prefix, log_fn=log_fn)
            if file_list is None:
                cancelled = True
            else:
                file_list = _prefix_file_list(file_list, root_prefix)
                if ((getattr(p, "_preserved_root_folder", False) or is_root)
                        and _is_root_companion_name(p.mod_name)
                        and _root_beside_data(file_list, p.game)):
                    # The "- Root" half given the whole mixed archive.
                    log_fn(f"Install stopped: "
                           f"{_companion_gets_data_msg(p.mod_name)}")
                    cancelled = True
                elif (split_blocked
                        and getattr(p, "_preserved_root_folder", False)):
                    # A Root Folder mod being replaced by game-root files
                    # beside data folders, with its "- Root" name taken:
                    # kept whole, either half would deploy to the wrong place.
                    if _root_beside_data(file_list, p.game):
                        log_fn(f"Install stopped: '{p.mod_name}' has game-root "
                               f"files that need the '{p.mod_name}"
                               f"{_ROOT_COMPANION_SUFFIX}' folder, and a folder "
                               f"of that name that isn't a Root Folder mod is "
                               f"in the way. Rename or remove it, then "
                               f"reinstall.")
                        cancelled = True
            if file_list is not None and not cancelled:
                root_list: "list[tuple[str, str, bool]]" = []
                if split_companion is not None:
                    file_list, root_list = _split_root_files(
                        file_list, signal_dirs,
                        _game_root_exts(p.game))
                dest_root.mkdir(parents=True, exist_ok=True)
                _copy_file_list(file_list, stage_root, dest_root, log_fn)
                if root_list:
                    root_swap = _make_swap_dir(staging_root)
                    (root_swap / "new").mkdir()
                    _copy_file_list(root_list, stage_root, root_swap / "new", log_fn)
    except BaseException:
        for d in (swap_dir, root_swap):
            if d is not None:
                shutil.rmtree(d, ignore_errors=True)
        raise
    finally:
        p.cleanup()

    if cancelled:
        shutil.rmtree(swap_dir, ignore_errors=True)
        if replacing is not None:
            log_fn(f"The existing '{replacing.name}' folder was left as it was.")
        return None

    if not dest_root.is_dir() or not any(dest_root.iterdir()):
        log_fn(f"Install failed: nothing was staged for '{p.mod_name}'.")
        if root_swap is not None:
            shutil.rmtree(root_swap, ignore_errors=True)
        shutil.rmtree(swap_dir, ignore_errors=True)
        if replacing is not None:
            log_fn(f"The existing '{replacing.name}' folder was left as it was.")
        return None

    # Replacing a Wabbajack-built mod: the list author may have built it from
    # several archives (or patched it), so the new archive can lack files the
    # mod has now. Ask before they're deleted. (The .wabbajack can't tell:
    # its compiler credits byte-identical files to whichever archive matched.)
    if replacing is not None:
        # (old folder, its staged replacement, staged files elsewhere that
        # still count as kept: the root files moving to a new "- Root" folder)
        moved = root_swap / "new" if root_swap is not None and companion_is_new else None
        pairs = [(replacing, dest_root, moved)]
        if root_swap is not None and split_companion is not None and not companion_is_new:
            pairs.append((split_companion, root_swap / "new", None))
        pairs = [pr for pr in pairs if _is_wabbajack_mod(pr[0])]
        missing = {old: _files_missing_from(old, new, also=also)
                   for old, new, also in pairs}
        listed = [f"{old.name}/{rel}" for old, rels in missing.items() for rel in rels]
        if listed:
            cb = getattr(p, "on_files_dropped", None)
            choice = (cb(p.mod_name, listed) if cb is not None else "replace") \
                or "cancel"
            if choice == "cancel":
                for d in (swap_dir, root_swap):
                    if d is not None:
                        shutil.rmtree(d, ignore_errors=True)
                log_fn(f"Install cancelled — '{p.mod_name}' has {len(listed)} "
                       f"file(s) the new archive doesn't contain; left as it was.")
                return None
            if choice == "keep":
                for old, new, _also in pairs:
                    _carry_files_over(old, new, missing[old])
                log_fn(f"Kept {len(listed)} file(s) the new archive doesn't "
                       f"contain (Wabbajack-built mod).")
            else:
                log_fn(f"Removing {len(listed)} file(s) the new archive doesn't "
                       f"contain (Wabbajack-built mod).")

    carried_collection = ""
    if replacing is not None:
        old_meta = replacing / "meta.ini"
        if meta_root is not None:
            # The "- Root" folder's meta.ini (rootFolder=true) isn't in the
            # archive; "<mod>"'s own is updated in place below.
            if old_meta.is_file() and not (dest_root / "meta.ini").exists():
                shutil.copy2(old_meta, dest_root / "meta.ini")
            try:
                from Nexus.nexus_meta import read_meta
                carried_collection = read_meta(meta_root / "meta.ini").from_collection or ""
            except Exception:
                carried_collection = ""
        else:
            carried_collection = _seed_meta_from(old_meta, dest_root)

    # Put the new files in place. A mixed archive's two folders ("<mod>" and
    # "- Root", see split_companion above) change together or not at all: one
    # on the old version and one on the new could break the game.
    root_updated = split_companion if root_swap is not None else None
    try:
        with _swapped_in(replacing, dest_root, final_root, swap_dir, old_id=replacing_id):
            if root_updated is not None:
                root_new = root_swap / "new"
                if companion_is_new:
                    (root_new / "meta.ini").write_text("[General]\nrootFolder=true\n",
                                                       encoding="utf-8")
                elif (root_updated / "meta.ini").is_file():
                    shutil.copy2(root_updated / "meta.ini", root_new / "meta.ini")
                _swap_in_staged(None if companion_is_new else root_updated,
                                root_new, root_updated, root_swap, old_id=companion_id)
    except OSError as exc:
        log_fn(f"Install failed: couldn't put the new files in place for "
               f"'{p.mod_name}' ({exc})."
               + ("" if isinstance(exc, (_OldFolderKept, _NewFolderLeft))
                  else " The previous version was left as it was."
                  if replacing is not None or not companion_is_new and root_updated is not None
                  else " Nothing was installed."))
        return None
    finally:
        _drop_scratch([root_swap])
    dest_root = final_root
    if root_updated is not None:
        log_fn(f"Game-root files installed as '{root_updated.name}' (a Root Folder mod)."
               if companion_is_new else
               f"Game-root files replaced in '{root_updated.name}'.")

    # For FOMOD installs, record the fileDependency plugins on options the user
    # did NOT select — the modlist flags a rerun if any of them appears in the
    # load order later. Computed against {} for headless-defaults installs
    # (fomod_selections is None), where no options are explicitly selected.
    fomod_pending_deps = ""
    fomod_active_deps = ""
    if p.is_fomod() and p.fomod_config is not None:
        try:
            from Utils.installers.fomod_installer import (
                collect_selected_dep_plugins,
                collect_unselected_dep_plugins,
            )
            sel = fomod_selections or {}
            fomod_pending_deps = ";".join(
                collect_unselected_dep_plugins(p.fomod_config, sel))
            fomod_active_deps = ";".join(
                collect_selected_dep_plugins(p.fomod_config, sel))
        except Exception as exc:
            log_fn(f"FOMOD dep scan skipped ({exc}).")

    # A Root Folder flag carried over from the replaced install, while the new
    # archive staged as a plain data layout (VTMB: dlls/vampire.dll, mapped
    # through the Set-Prefix prompt): deployed to the game root, those files
    # would sit where the game never reads them. An earlier version wrongly
    # took such a loose game DLL for a Root Folder mod.
    if (getattr(p, "_preserved_root_folder", False) and is_plain and not is_root
            and meta_root is None and signal_dirs
            and _is_data_layout(dest_root, p.game)):
        p._preserved_root_folder = False
        log_fn(f"'{p.mod_name}' now holds only data folders — no longer a "
               f"Root Folder mod.")
    if meta_root is not None:
        others = [c.name for c in meta_root.iterdir() if c.name != "meta.ini"]
        if others:
            log_fn(f"'{meta_root.name}' still holds {len(others)} other "
                   f"item(s) from the previous install; left in place.")
    _write_install_meta(meta_root or dest_root, p.archive, p.game, log_fn,
                        prebuilt_meta=getattr(p, "prebuilt_meta", None),
                        endorsed=getattr(p, "_preserved_endorsed", False),
                        ignored_reqs=getattr(p, "_preserved_ignored_reqs", ""),
                        root_folder=getattr(p, "_preserved_root_folder", False),
                        is_fomod=p.is_fomod(),
                        is_bain=bain_selected is not None,
                        fomod_pending_deps=fomod_pending_deps,
                        fomod_active_deps=fomod_active_deps,
                        from_collection=carried_collection)
    # Persist the BAIN sub-package selection (global + profile) so a re-install
    # restores the user's choices (Tk parity).
    if bain_selected is not None:
        _persist_bain_selection(p.game, p.mod_name, {"selected": bain_selected},
                                profile_dir=p.profile_dir)
    _pp(0, 0, "Indexing")
    with _commit_lock:
        # dest_root is the "- Root" companion on a root-layout update (its own
        # modlist entry; only its files changed).
        _update_indexes(p.game, p.profile_dir, dest_root.name, dest_root, log_fn)
        if root_updated is not None:
            _update_indexes(p.game, p.profile_dir, root_updated.name,
                            root_updated, log_fn)
        _add_to_modlist(p.profile_dir, p.mod_name, log_fn,
                        preserve_position=getattr(p, "_preserve_position", False))
        if companion_is_new and root_updated is not None:
            try:
                from Utils.mods.modlist import insert_mod_after
                insert_mod_after(p.profile_dir / "modlist.txt",
                                 root_updated.name, p.mod_name)
            except Exception as exc:
                log_fn(f"modlist update failed for '{root_updated.name}' ({exc}).")
        _add_plugins(p.game, p.profile_dir, dest_root, log_fn)
    # Stamp missing-requirements + endorsed flags now (one GraphQL call, no
    # rate-limit cost) so the modlist flags appear immediately without pressing
    # "Check updates".
    _check_nexus_flags_after_install(p.game, p.mod_name, log_fn)
    log_fn(f"Installed '{p.mod_name}'.")
    return p.mod_name


def install_archive(archive_path: str, game, profile_dir: Path, *,
                    log_fn: LogFn, progress_fn: Optional[ProgressFn] = None,
                    preferred_name: str = "") -> str | None:
    """Non-interactive install (FOMOD → default selections). Convenience wrapper
    over prepare_archive + finish_install."""
    prepared = prepare_archive(archive_path, game, profile_dir, log_fn=log_fn,
                               progress_fn=progress_fn, preferred_name=preferred_name)
    if prepared is None:
        return None
    return finish_install(prepared, None, log_fn=log_fn, progress_fn=progress_fn)


# ---------------------------------------------------------- collection installs
def _collection_plugin_context(game, profile_dir: "Path | None"
                               ) -> "tuple[set[str], set[str], set[str]]":
    """Build the (installed_files, active_files, loose_files) sets a collection
    FOMOD needs to evaluate its conditions — a tkinter-free port of the set-up
    block in ``gui/install_mod.py`` (~1747-1794). Reads plugins.txt/loadorder.txt/
    filemap.txt next to the profile, then seeds vanilla/DLC plugins (loaded
    implicitly by the engine, so never in plugins.txt)."""
    installed_files: set[str] = set()
    active_files: set[str] = set()
    loose_files: set[str] = set()
    if profile_dir is not None:
        try:
            from Utils.plugins.plugins import read_loadorder, read_plugins
            # Respect the game's plugins.txt convention: star-prefix games mark
            # enabled plugins with a leading "*" (bare = disabled); no-star games
            # list only enabled plugins (all listed = active). Using the default
            # star_prefix=True on a no-star game would mark EVERY plugin disabled,
            # leaving active_files empty so FOMOD `state="Active"` deps never match
            # → conditional patch options never auto-select.
            star = bool(getattr(game, "plugins_use_star_prefix", True))
            for entry in read_plugins(profile_dir / "plugins.txt", star_prefix=star):
                installed_files.add(entry.name.lower())
                if entry.enabled:
                    active_files.add(entry.name.lower())
            for name in read_loadorder(profile_dir / "loadorder.txt"):
                installed_files.add(name.lower())
        except Exception:
            pass
        # <fileDependency> nodes can reference arbitrary asset paths; MO2 checks
        # the whole virtual tree, so mirror the filemap's relative paths.
        try:
            with open(profile_dir / "filemap.txt", "r", encoding="utf-8") as fmf:
                for line in fmf:
                    rel = line.split("\t", 1)[0].strip()
                    if rel:
                        loose_files.add(rel.replace("\\", "/").lower())
        except OSError:
            pass
    if game is not None:
        try:
            from Utils.exe_launch.game_helpers import _vanilla_plugins_for_game
            for vname_lower in _vanilla_plugins_for_game(game).keys():
                installed_files.add(vname_lower)
                active_files.add(vname_lower)
        except Exception:
            pass
    return installed_files, active_files, loose_files


def _resolve_files_from_hashes(root, hashes, log_fn
                               ) -> "list[tuple[str, str, bool]] | None":
    """Reproduce a collection author's FOMOD install from the manifest's
    ``hashes`` list instead of replaying option selections.

    Vortex records an author's FOMOD install EITHER as replayable ``choices``
    OR as ``hashes`` — ``[{"path", "md5"}]``, the exact file set the author's
    install produced. Only ``choices`` was ever read, so hashes-only FOMODs
    fell through to the wizard and the user had to guess the author's options.

    ``path`` is the DESTINATION path; the archive holds the SOURCE path (a
    FOMOD renames on install — e.g. ``Patches/Vigil Enforcer/X.esp`` installs
    as ``X.esp``), so matching keys on md5, never on path.

    Returns a ``(source_rel, dest_rel, is_folder)`` file_list relative to
    *root*, matching ``resolve_files``' shape so staging is unchanged — or
    None if ANY entry is unresolvable. All-or-nothing on purpose: staging a
    subset would silently produce a broken mod, which is worse than prompting.
    """

    files: "list[str]" = []
    for dirpath, _dirs, names in os.walk(root):
        for n in names:
            files.append(os.path.join(dirpath, n))
    if not files:
        return None

    by_rel = {os.path.relpath(f, root).replace(os.sep, "/").lower(): f
              for f in files}
    by_base: "dict[str, list[str]]" = {}
    for f in files:
        by_base.setdefault(os.path.basename(f).lower(), []).append(f)

    md5_cache: "dict[str, str]" = {}
    def _md5(path: str) -> str:
        got = md5_cache.get(path)
        if got is None:
            try:
                got = file_digest(path, "md5")
            except OSError:
                got = ""
            md5_cache[path] = got
        return got

    by_md5 = None            # built lazily; the full scan is the last resort
    out: "list[tuple[str, str, bool]]" = []
    for entry in hashes:
        want = (entry.get("md5") or "").strip().lower()
        dest = (entry.get("path") or "").replace("\\", "/").lstrip("/")
        if not want or not dest:
            log_fn("Collection FOMOD: manifest hash entry missing path/md5 — "
                   "falling back to the installer.")
            return None
        # 1) the destination path also exists verbatim in the archive
        cand = by_rel.get(dest.lower())
        if cand is not None and _md5(cand) == want:
            out.append((os.path.relpath(cand, root), dest.replace("/", os.sep), False))
            continue
        # 2) same basename somewhere in the tree (the FOMOD-rename case)
        hit = None
        for cand in by_base.get(os.path.basename(dest).lower(), ()):
            if _md5(cand) == want:
                hit = cand
                break
        # 3) full md5 scan — handles a rename that also changed the basename
        if hit is None:
            if by_md5 is None:
                by_md5 = {}
                for f in files:
                    by_md5.setdefault(_md5(f), f)
            hit = by_md5.get(want)
        if hit is None:
            log_fn(f"Collection FOMOD: no file matching the author's manifest "
                   f"for '{dest}' — falling back to the installer.")
            return None
        out.append((os.path.relpath(hit, root), dest.replace("/", os.sep), False))
    return out


def _archive_lists_fomod_config(archive_path: str) -> bool:
    """Best-effort probe: True when the archive LISTING (no extraction) shows a
    fomod/ModuleConfig.xml. Lets a collection install defer an interactive FOMOD
    immediately instead of paying a full extract that is thrown away and redone
    in the deferred phase. Conservative on any doubt: unreadable listings and
    ``.fomod`` wrapper archives (installer nested inside an inner archive)
    return False and the normal extract-then-detect path decides. A listed but
    unparseable ModuleConfig.xml means the mod defers and installs verbatim in
    the deferred phase instead of verbatim immediately — same outcome, later."""
    target = "fomod/moduleconfig.xml"

    def _hit(name: str) -> bool:
        # Backslash-zip members (Windows Compress-Archive) use literal "\".
        n = name.replace("\\", "/").lower()
        return n == target or n.endswith("/" + target)

    if archive_path.lower().endswith(".zip"):
        try:
            with zipfile.ZipFile(archive_path, "r") as zf:
                return any(_hit(n) for n in zf.namelist())
        except Exception:
            return False
    _7z = find_7z()
    if _7z:
        try:
            res = subprocess.run(
                [_7z, "l", "-slt", archive_path],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, timeout=30)
            if res.returncode != 0:
                return False
            for line in res.stdout.splitlines():
                if line.startswith("Path = ") and _hit(line[7:].strip()):
                    return True
        except Exception:
            pass
        return False
    if archive_path.lower().endswith(".7z"):
        # No 7z binary (extraction falls back to bsdtar/py7zr) — list via py7zr.
        try:
            import py7zr
            with py7zr.SevenZipFile(archive_path, "r") as z:
                return any(_hit(n) for n in z.getnames())
        except Exception:
            return False
    return False


def install_collection_archive(
        archive_path: str, game, profile_dir: Path, *,
        log_fn: LogFn, progress_fn: Optional[ProgressFn] = None,
        preferred_name: str = "",
        prebuilt_meta=None,
        fomod_auto_selections: "dict | None" = None,
        fomod_auto_hashes: "list[dict] | None" = None,
        fomod_auto_choices: "dict | list[dict] | None" = None,
        fomod_no_choice_action: str = "wizard",
        bain_auto_selections: "dict | None" = None,
        overwrite_existing: "bool | None" = None,
        skip_index_update: bool = True,
        defer_interactive_fomod: bool = False,
        defer_interactive_bain: bool = False,
        resolve_fomod=None,
        resolve_bain=None,
        on_installed=None,
        cancel=None,
        concurrent_workers: int = 1) -> "str | None":
    """Install ONE collection mod from a downloaded archive — the tkinter-free
    equivalent of ``gui/install_mod.py:install_mod_from_archive`` for the paths a
    collection install exercises (FOMOD with author selections or deferred, BAIN,
    dinput/root_folder, plain). Reuses the shared neutral staging/meta/modlist
    helpers in this module.

    Returns the installed folder name, or the ``FOMOD_DEFERRED`` / ``BAIN_DEFERRED``
    sentinel when an interactive installer has no author selections and
    ``defer_interactive_*`` is set (the orchestrator processes those at the end,
    one-by-one, passing ``resolve_fomod`` / ``resolve_bain`` to show the wizard),
    or ``None`` on failure / user-cancel.

    *fomod_auto_choices* — the raw collection-manifest ``choices`` block for this
    mod, or every block recorded for it when the collection lists the same file
    more than once (see ``CollectionSchemaIndex.fomod_raw_by_file_id``); the one
    to replay is picked here, where the FOMOD has been parsed and an entry that
    resolves to no files can be told from one that installs something. When given it supersedes *fomod_auto_selections*: the names are resolved
    against the FOMOD we actually downloaded (``idx`` rescues a renamed option)
    and every pick that still doesn't resolve is logged instead of dropped
    silently. *fomod_auto_selections* remains the pre-extract, config-free view
    the caller uses to decide whether the author recorded anything at all.

    *fomod_no_choice_action* — what to do with an interactive FOMOD the author
    recorded nothing for: ``"wizard"`` asks the user (single-mod parity),
    ``"defaults"`` installs the FOMOD's own default/recommended options. A
    collection install passes ``"defaults"`` so it runs unattended; the mods that
    took that path are named in the end-of-install summary.

    resolve_fomod(config, fomod_base, mod_name, installed, active, loose,
                  saved_selections) -> dict|None
    resolve_bain(subpackages, mod_root, mod_name) -> {"selected":[...]}|None
        (return None to cancel that mod). ``on_installed(is_fomod: bool)`` fires
        after a successful stage so the orchestrator's archive-keep logic works.

    *concurrent_workers* — how many of these can be running at once (the
    orchestrator's "Max extractions" setting); passed through to
    ``prepare_archive``/``_extract_archive`` so "All" CPU threads gets
    divided fairly instead of every concurrent extraction claiming every
    core.
    """
    archive = Path(archive_path)
    if not archive.is_file():
        log_fn(f"Collection install: archive not found: {archive_path}")
        return None
    staging_root = game.get_effective_mod_staging_path()
    if staging_root is None:
        log_fn("Collection install: no staging folder configured.")
        return None
    staging_root = Path(staging_root)

    # Interactive FOMODs get deferred to the end of the collection install.
    # When the archive LISTING already shows fomod/ModuleConfig.xml, defer NOW —
    # skipping the full extract that would be discarded and repeated in the
    # deferred phase (double extraction of every interactive FOMOD; minutes of
    # 7z time on big texture packs). Listing misses fall through to the normal
    # extract-then-detect defer below.
    if (defer_interactive_fomod and fomod_auto_selections is None
            and not fomod_auto_hashes
            and _archive_lists_fomod_config(str(archive))):
        log_fn("FOMOD installer detected (archive listing) — deferring until "
               "dependencies are installed.")
        return FOMOD_DEFERRED

    # Extract + FOMOD-detect via the shared prepare step (kept temp dir).
    prepared = prepare_archive(
        str(archive), game, profile_dir, log_fn=log_fn, progress_fn=progress_fn,
        preferred_name=preferred_name, prebuilt_meta=prebuilt_meta, cancel=cancel,
        concurrent_workers=concurrent_workers)
    if prepared is None:
        return None

    def _pp(done, total, phase=None):
        if progress_fn is not None:
            progress_fn(done, total, phase)

    # RE / Fluffy multi-mod archive: several independent mods from one archive
    # (Tk parity: install_mod_from_archive ran this branch for collection
    # installs too). _install_multi_mod stages/meta/indexes/modlists each mod
    # and cleans up the extract dir itself.
    if prepared.is_multi_mod():
        name = _install_multi_mod(prepared, log_fn, _pp)
        if name is not None:
            _fire_on_installed(on_installed, False)
        return name

    is_fomod_install = False
    # How this mod's FOMOD was answered, for the collection's end-of-install
    # summary: author_choices | author_hashes | defaults | wizard | "".
    fomod_outcome = ""
    fomod_pending_deps = ""   # unselected-option fileDependency plugins (FOMOD)
    fomod_active_deps = ""    # selected-option fileDependency plugins (FOMOD)
    file_list: "list[tuple[str, str, bool]] | None" = None
    stage_src_root = str(prepared.extract_dir)   # copier's src root
    cancelled = False
    scratch: "list[Path]" = []

    try:
        # ---- FOMOD --------------------------------------------------------
        if prepared.is_fomod():
            config = prepared.fomod_config
            fomod_base = prepared.fomod_base
            # resolve_files returns paths relative to the FOMOD BASE (the folder
            # containing fomod/ModuleConfig.xml), NOT the raw extract dir. When
            # the archive wraps the FOMOD in a top-level folder (e.g. "WTNC
            # Config/fomod/…"), fomod_base != extract_dir, so the copier must
            # stage from fomod_base or every source path is off by the wrapper
            # prefix → 0 files staged. (This is what _install_fomod does for the
            # manual path; the collection path previously left stage_src_root as
            # extract_dir, silently dropping nested-FOMOD collection mods.)
            stage_src_root = str(fomod_base)
            installed_files, active_files, loose_files = _collection_plugin_context(
                game, profile_dir)
            cross_mod_dep = False
            try:
                from Utils.installers.fomod_installer import (
                    check_module_dependencies,
                    fomod_has_cross_mod_dependency,
                    resolve_files,
                )
                ok, msg = check_module_dependencies(
                    config, installed_files, active_files, loose_files)
                if not ok:
                    log_fn("WARNING: this mod's <moduleDependencies> gate is not "
                           "satisfied — it may not work until these are met:")
                    for line in (msg or "").splitlines():
                        log_fn(f"  {line}")
                cross_mod_dep = fomod_has_cross_mod_dependency(config)
            except Exception:
                resolve_files = None  # type: ignore

            # A FOMOD with no <installSteps> has nothing for the user to choose
            # (only requiredInstallFiles / conditionalFileInstalls) — never open
            # the wizard (it crashes on an empty step list) and no need to defer;
            # install defaults inline.
            has_steps = bool(getattr(config, "steps", None))

            # Defer even an author-scripted FOMOD (fomod_auto_selections given)
            # when its own step visibility / conditionalFileInstalls depend on a
            # FILE from another mod (cross_mod_dep) — not just its own flags.
            # Auto-selected FOMODs otherwise skip the "wait for dependencies"
            # defer entirely and install inline, concurrently with the rest of
            # the collection; for a patch-style FOMOD whose branching checks a
            # sibling mod's plugin, that races the sibling's own install and can
            # silently resolve as if that plugin were absent, dropping a patch
            # the author actually selected. A FOMOD with no such cross-mod gate
            # is fully self-contained (its own flags only) and stays on the fast
            # immediate path regardless of install order.
            # A hashed file set is exact, so it clears the "no author
            # selections" defer — but NOT the cross-mod one: that file set was
            # captured with the sibling mod present, so it still has to wait.
            if defer_interactive_fomod and has_steps and (
                    (fomod_auto_selections is None and not fomod_auto_hashes)
                    or cross_mod_dep):
                reason = ("no author selections recorded" if fomod_auto_selections is None
                          else "the author's choices depend on another mod's plugin "
                               "being installed first")
                log_fn(f"FOMOD installer detected — deferring until dependencies "
                       f"are installed ({reason}).")
                prepared.cleanup()
                return FOMOD_DEFERRED

            # The author recorded a file set rather than replayable choices:
            # reproduce it directly and skip option resolution entirely. Falls
            # back to the normal paths (returning None) if anything is
            # unresolvable, so a partial match never becomes a partial install.
            hash_file_list = None
            if fomod_auto_selections is None and fomod_auto_hashes:
                hash_file_list = _resolve_files_from_hashes(
                    fomod_base, fomod_auto_hashes, log_fn)

            if hash_file_list is not None:
                log_fn("FOMOD installer detected — applying collection author's "
                       f"recorded file manifest ({len(hash_file_list)} file(s)).")
                final_selections = None      # nothing replayable to persist
                fomod_outcome = "author_hashes"
            elif fomod_auto_selections is not None:
                # With the raw manifest block in hand, resolve the author's picks
                # against the FOMOD we actually downloaded and report anything
                # that doesn't line up. Without it (saved sidecar, Tk callers)
                # replay the selections as given.
                if fomod_auto_choices is not None:
                    from Utils.collections.collection_fomod_audit import (
                        resolve_recorded_choices,
                    )
                    from Utils.collections.collection_install import (
                        choose_recorded_choices,
                    )
                    _choices = choose_recorded_choices(fomod_auto_choices, config)
                    final_selections, _findings = resolve_recorded_choices(
                        config, _choices)
                else:
                    final_selections, _findings = fomod_auto_selections, []
                _picks = sum(len(v) for g in final_selections.values()
                             for v in g.values())
                log_fn("FOMOD installer detected — applying collection author's "
                       f"choices automatically ({len(final_selections)} step(s), "
                       f"{_picks} pick(s)).")
                for _f in _findings:
                    log_fn(f"  {'WARNING: ' if _f.is_warning else ''}{_f}")
                fomod_outcome = "author_choices"
            elif fomod_no_choice_action == "defaults" and has_steps:
                # Collection install: the manifest records nothing for this mod,
                # so there is no author intent to follow and nothing to ask the
                # user that the FOMOD can't answer itself. Install its own
                # defaults and name the mod in the end-of-install summary.
                log_fn("FOMOD installer detected — the collection recorded no "
                       "choices for this mod; using its default/recommended "
                       "options.")
                final_selections = None
                fomod_outcome = "defaults"
            elif resolve_fomod is not None and has_steps:
                log_fn("FOMOD installer detected — opening wizard...")
                fomod_outcome = "wizard"
                saved_sel = _read_saved_fomod_selections(
                    game, prepared.mod_name, log_fn,
                    profile_dir=prepared.profile_dir)
                final_selections = resolve_fomod(
                    config, fomod_base, prepared.mod_name,
                    installed_files, active_files, loose_files, saved_sel)
                if final_selections is None:
                    log_fn("FOMOD install cancelled.")
                    cancelled = True
                else:
                    # Interactive wizard result → also remember it globally for
                    # the next install of this mod (Tk parity; the profile
                    # mirror is written below for every non-cancelled path).
                    _persist_fomod_selection(game, prepared.mod_name,
                                             final_selections, profile=False,
                                             profile_dir=prepared.profile_dir)
            else:
                # No auto-selections and no resolver → FOMOD defaults (parity with
                # the non-interactive single-mod fallback). Also where a stepless
                # FOMOD lands: nothing to choose, so nothing to ask or record.
                log_fn("FOMOD installer detected — using default/recommended options.")
                final_selections = None
                fomod_outcome = "defaults"

            if not cancelled:
                _write_profile_fomod_selection(game, prepared.mod_name,
                                               final_selections,
                                               prepared.profile_dir)
                try:
                    if hash_file_list is not None:
                        file_list = hash_file_list
                    elif final_selections is None:
                        file_list = _default_fomod_file_list(
                            config, installed_files, active_files, loose_files, log_fn)
                    else:
                        file_list = resolve_files(
                            config, final_selections, installed_files,
                            active_files, loose_files)
                    is_fomod_install = True
                    log_fn(f"FOMOD complete — {len(file_list or [])} file(s) to install.")
                    try:
                        from Utils.installers.fomod_installer import (
                            collect_selected_dep_plugins,
                            collect_unselected_dep_plugins,
                        )
                        _sel = final_selections or {}
                        fomod_pending_deps = ";".join(
                            collect_unselected_dep_plugins(config, _sel))
                        fomod_active_deps = ";".join(
                            collect_selected_dep_plugins(config, _sel))
                    except Exception as exc:
                        log_fn(f"FOMOD dep scan skipped ({exc}).")
                except Exception as exc:
                    log_fn(f"FOMOD resolve failed ({exc}) — installing verbatim.")
                    file_list = None
                    is_fomod_install = False

        # ---- BAIN ---------------------------------------------------------
        elif (getattr(game, "supports_bain", True)
              and not getattr(prepared, "fomod_parse_failed", False)):
            # (Not for a FOMOD whose config failed to parse: prepare_archive
            # keeps BAIN mutually exclusive with FOMOD, and this branch used to
            # ignore that, sending such an archive to the BAIN picker.)
            from Utils.installers.bain_installer import (
                bain_unwrap_single_folder,
                detect_bain,
                resolve_bain_files,
            )
            bain_root = bain_unwrap_single_folder(str(prepared.extract_dir))
            bain_subpkgs = detect_bain(
                bain_root, extra_exts=getattr(game, "plugin_extensions", None))
            if bain_subpkgs:
                stage_src_root = bain_root
                default_names = [p.name for p in bain_subpkgs if p.default_selected]
                log_fn(f"BAIN package detected — {len(bain_subpkgs)} sub-package(s).")
                if bain_auto_selections is None and defer_interactive_bain:
                    log_fn("BAIN installer detected — deferring until other mods "
                           "are installed.")
                    prepared.cleanup()
                    return BAIN_DEFERRED
                if bain_auto_selections is not None:
                    selected = bain_auto_selections.get("selected", [])
                    log_fn("BAIN: applying exported selection automatically.")
                elif resolve_bain is not None:
                    # Worker thread: fill the per-package file sets before the
                    # picker shows (its recolour must not walk the disk on the
                    # GUI thread).
                    from Utils.installers.bain_installer import scan_subpackage_files
                    scan_subpackage_files(bain_subpkgs)
                    result = resolve_bain(bain_subpkgs, bain_root, prepared.mod_name)
                    if result is None:
                        log_fn("BAIN install cancelled.")
                        cancelled = True
                        selected = []
                    else:
                        selected = result.get("selected", [])
                else:
                    selected = default_names
                    log_fn("BAIN: non-interactive install — using default selection.")
                if not cancelled:
                    _write_profile_bain_selection(
                        game, prepared.mod_name, {"selected": selected},
                        prepared.profile_dir)
                    file_list = resolve_bain_files(bain_subpkgs, set(selected))
                    log_fn(f"BAIN complete — {len(selected)} sub-package(s), "
                           f"{len(file_list)} file(s) to install.")

        if cancelled:
            return None

        # ---- stage --------------------------------------------------------
        dest_root = staging_root / prepared.mod_name
        root_part: "_RootPart | None" = None
        _preserved_endorsed = False
        _preserved_root_folder = False
        old_bundle_spec = None
        replacing: "Path | None" = None
        if dest_root.exists():
            # Collections pre-disambiguate folder names, so a collision means a
            # genuine replace: silent when overwrite_existing is True/None.
            try:
                from Nexus.nexus_meta import read_meta
                _old_meta = read_meta(dest_root / "meta.ini")
                _preserved_endorsed = bool(_old_meta.endorsed)
                _preserved_root_folder = bool(getattr(_old_meta, "root_folder", False))
            except Exception:
                _preserved_endorsed = False
            if prepared.is_bundle():
                old_bundle_spec = _read_old_bundle_spec(dest_root)
            log_fn(f"Replacing existing mod folder: {prepared.mod_name}")
            replacing = dest_root
        replacing_id = _folder_id(replacing)
        # Built in a scratch folder; the installed mod stays until it's done.
        staging_root.mkdir(parents=True, exist_ok=True)
        final_root = dest_root
        swap_dir = _make_swap_dir(staging_root)
        scratch.append(swap_dir)
        dest_root = swap_dir / "new"

        if file_list is not None:
            # FOMOD / BAIN produced an explicit src→dst list.
            dest_root.mkdir(parents=True, exist_ok=True)
            _copy_file_list(file_list, stage_src_root, dest_root, log_fn)
        elif prepared.is_bundle():
            # RE / Fluffy bundle: installs as ONE normal mod, same as
            # finish_install — option folders stashed in <mod>/.mm_bundle/,
            # selection materialised onto the mod root, spec in meta.ini's
            # [Bundle] section (preserved by _write_install_meta below).
            from Utils.profile.re_bundle import (
                BUNDLE_LIB_DIR,
                layout_to_spec,
                materialize_selection,
                merge_bundle_spec,
                write_bundle_spec,
            )
            layout = prepared.bundle_layout
            spec = layout_to_spec(layout)
            log_fn(f"Installing bundle '{layout.bundle_name}' as one mod "
                   f"'{prepared.mod_name}'.")
            if old_bundle_spec is not None:
                spec = merge_bundle_spec(spec, old_bundle_spec)
                log_fn("Bundle: preserved existing option selection across "
                       "reinstall/update.")
            lib_dir = dest_root / BUNDLE_LIB_DIR
            lib_dir.mkdir(parents=True, exist_ok=True)
            for child in sorted(Path(prepared.bundle_root).iterdir()):
                if child.is_dir():
                    _copy_file_list(resolve_direct_files(str(child)),
                                    str(child), lib_dir / child.name, log_fn)
            write_bundle_spec(dest_root / "meta.ini", spec)
            materialize_selection(dest_root, spec)
            log_fn(f"Bundle: {len(spec.selected_folders())} of "
                   f"{layout.variant_count} option(s) active.")
        else:
            # Plain (non-FOMOD/BAIN) mod: normalise structure like the Tk direct
            # path. dinput mods (prebuilt_meta.root_folder) install verbatim.
            is_root = bool(getattr(prebuilt_meta, "root_folder", False))
            keep_split = False
            _root_prefix = ""
            if is_root:
                # Flagged root by the manifest (an exported collection marks
                # Root Folder mods "dinput"): the files still need their
                # folder when they ship loose (VTMB Cheat Menu 0.8).
                _payload = find_root_payload(stage_src_root, game)
                if _payload is not None and _payload[1]:
                    stage_src_root, _root_prefix = _payload
                    log_fn(f"'{prepared.mod_name}': loose plugin file(s) — "
                           f"placing them under '{_root_prefix}/'.")
            else:
                _payload = find_root_payload(stage_src_root, game)
                if _payload is not None:
                    is_root = True
                    _root_dir, _root_prefix = _payload
                    if _root_prefix:
                        log_fn(f"'{prepared.mod_name}': loose plugin file(s) — "
                               f"placing them under '{_root_prefix}/'.")
                    if _root_dir != stage_src_root:
                        log_fn(f"'{prepared.mod_name}': unwrapped "
                               f"'{Path(_root_dir).relative_to(stage_src_root).as_posix()}/' "
                               f"from the archive.")
                        stage_src_root = _root_dir
                    # Installed before as "<mod>" + "<mod> - Root": keep that
                    # shape (the companion's files are replaced below), so the
                    # old "- Root" folder isn't left deploying stale copies.
                    keep_split = (not _preserved_root_folder and _root_companion_folder(
                        staging_root, prepared.mod_name) is not None)
                    if keep_split:
                        log_fn(f"'{prepared.mod_name}': root-folder-only archive; "
                               f"updating its existing "
                               f"'{prepared.mod_name}{_ROOT_COMPANION_SUFFIX}' folder.")
                    else:
                        log_fn(f"'{prepared.mod_name}': detected a root-folder-only "
                               f"archive structure — installing as a Root Folder "
                               f"mod (collection manifest didn't flag it).")
            _preserved_root_folder = _preserved_root_folder or (is_root and not keep_split)
            staged = stage_file_list(
                game, stage_src_root, is_root_install=is_root,
                mod_name=prepared.mod_name, on_need_prefix=None, log_fn=log_fn)
            if staged is not None:
                staged = _prefix_file_list(staged, _root_prefix)
            if staged is None:
                # stage_file_list only returns None when a prefix was required
                # but no resolver was supplied — for a collection mod that means
                # the structure wasn't recognised. Log the extract contents so a
                # live re-run pinpoints why (the "missing mods" investigation).
                try:
                    _preview = []
                    for _r, _ds, _fs in os.walk(stage_src_root):
                        for _f in _fs:
                            _preview.append(os.path.relpath(
                                os.path.join(_r, _f), stage_src_root))
                            if len(_preview) >= 12:
                                break
                        if len(_preview) >= 12:
                            break
                    log_fn(f"Collection install: '{prepared.mod_name}' — "
                           f"stage_file_list returned None (structure not "
                           f"recognised). Extract root={stage_src_root}; "
                           f"first files: {_preview}")
                except Exception:
                    pass
                cancelled = True
            else:
                # A mixed archive (VTMB: bin/loader next to materials/): its
                # files under the game's root signal dirs go to "<mod> - Root",
                # a Root Folder mod, like finish_install's fresh installs. Not
                # for a mod installed whole as a Root Folder mod before.
                # A flag carried over from the replaced install, while the
                # new archive is game-root files beside a plain data layout
                # (Vampire.exe + maps/): split it like a fresh install, or
                # maps/ would deploy to the game root.
                # The flag is only dropped once the split happened: when a
                # folder in the way keeps the archive whole, it stays a Root
                # Folder mod.
                # The "- Root" half given the whole mixed archive (also when
                # the manifest marks it a Root Folder mod, "dinput"): its data
                # folders would deploy to the game root.
                _try_split = False
                if (_preserved_root_folder or is_root) \
                        and _is_root_companion_name(prepared.mod_name) \
                        and _root_beside_data(staged, game):
                    log_fn(f"Collection install: "
                           f"{_companion_gets_data_msg(prepared.mod_name)}")
                    cancelled = True
                elif _preserved_root_folder and not is_root \
                        and _root_beside_data(staged, game):
                    _try_split = True
                if not cancelled and (not _preserved_root_folder or _try_split):
                    root_part, staged = _stage_root_companion(
                        game, staging_root, prepared.mod_name, staged,
                        stage_src_root, log_fn, keep_split=keep_split,
                        scratch=scratch)
                    if _try_split and root_part is not None:
                        _preserved_root_folder = False
                        log_fn(f"'{prepared.mod_name}': game-root files beside "
                               f"data folders — split into "
                               f"'{root_part.folder.name}' instead of keeping it "
                               f"a Root Folder mod.")
                    elif _try_split and _root_companion_folder(
                            staging_root, prepared.mod_name) is None and \
                            _find_existing_mod_folder(
                                staging_root, prepared.mod_name
                                + _ROOT_COMPANION_SUFFIX) is not None:
                        # A folder in the way: kept whole, either half would
                        # deploy to the wrong place.
                        log_fn(f"Collection install: '{prepared.mod_name}' not "
                               f"reinstalled — its game-root files need the "
                               f"'{prepared.mod_name}{_ROOT_COMPANION_SUFFIX}' "
                               f"folder, and a folder of that name that isn't a "
                               f"Root Folder mod is in the way. Rename or remove "
                               f"it, then reinstall. The previous version was "
                               f"kept.")
                        cancelled = True
            if not cancelled:
                dest_root.mkdir(parents=True, exist_ok=True)
                if not staged:
                    log_fn(f"Collection install: '{prepared.mod_name}' — "
                           f"stage_file_list produced an EMPTY file list "
                           f"(0 files to copy).")
                _copy_file_list(staged, stage_src_root, dest_root, log_fn)
                # As in finish_install: a Root Folder flag carried over from
                # the replaced install doesn't fit a plain data layout.
                if (_preserved_root_folder and not is_root
                        and getattr(game, "mod_root_folder_signal_dirs", None)
                        and _is_data_layout(dest_root, game)):
                    _preserved_root_folder = False
                    log_fn(f"'{prepared.mod_name}' now holds only data "
                           f"folders — no longer a Root Folder mod.")
    except BaseException:
        _drop_scratch(scratch)
        raise
    finally:
        prepared.cleanup()

    if cancelled:
        _drop_scratch(scratch)
        return None
    # With a "- Root" folder, "<mod>" may hold no files of its own: it still
    # keeps the mod's meta.ini (as finish_install's root-layout update does).
    if root_part is None and (not dest_root.is_dir() or not any(dest_root.iterdir())):
        log_fn(f"Collection install: nothing staged for '{prepared.mod_name}' "
               f"(file_list={'explicit' if file_list is not None else 'auto'}).")
        _drop_scratch(scratch)
        return None
    # Put the new files in place, both folders or none (see finish_install).
    carried_collection = ""
    try:
        if replacing is not None:
            carried_collection = _seed_meta_from(replacing / "meta.ini", dest_root)
        with _swapped_in(replacing, dest_root, final_root, swap_dir, old_id=replacing_id):
            if root_part is not None:
                _swap_in_staged(root_part.old, root_part.swap_dir / "new",
                                root_part.folder, root_part.swap_dir,
                                old_id=root_part.old_id)
    finally:
        _drop_scratch(scratch)
    dest_root = final_root
    root_companion = root_part.folder if root_part is not None else None

    _write_install_meta(dest_root, archive, game, log_fn,
                        prebuilt_meta=prebuilt_meta, endorsed=_preserved_endorsed,
                        root_folder=_preserved_root_folder,
                        is_fomod=is_fomod_install,
                        fomod_pending_deps=fomod_pending_deps,
                        fomod_active_deps=fomod_active_deps,
                        from_collection=carried_collection)
    with _commit_lock:
        if not skip_index_update:
            _pp(0, 0, "Indexing")
            _update_indexes(game, profile_dir, prepared.mod_name, dest_root, log_fn)
        _add_to_modlist(profile_dir, prepared.mod_name, log_fn, preserve_position=False)
        if root_companion is not None:
            try:
                from Utils.mods.modlist import insert_mod_after
                insert_mod_after(profile_dir / "modlist.txt",
                                 root_companion.name, prepared.mod_name)
            except Exception as exc:
                log_fn(f"modlist update failed for '{root_companion.name}' ({exc}).")
        _add_plugins(game, profile_dir, dest_root, log_fn)
    log_fn(f"Installed '{prepared.mod_name}'.")
    _fire_on_installed(on_installed, is_fomod_install, fomod_outcome)
    return prepared.mod_name


def _fire_on_installed(cb, is_fomod: bool, fomod_outcome: str = "") -> None:
    """Call *cb* with as many of ``(is_fomod, fomod_outcome)`` as it accepts —
    ``cb()``, ``cb(is_fomod)`` or ``cb(is_fomod, fomod_outcome)`` (parity with
    Tk's ``_fire_on_installed``, whose callbacks took no arguments)."""
    if cb is None:
        return
    try:
        import inspect
        params = inspect.signature(cb).parameters
        if len(params) >= 2:
            cb(is_fomod, fomod_outcome)
        elif params:
            cb(is_fomod)
        else:
            cb()
    except (TypeError, ValueError):
        try:
            cb()
        except Exception:
            pass
    except Exception:
        pass


def _default_fomod_file_list(config, installed_files, active_files, loose_files,
                             log_fn: LogFn) -> "list[tuple[str, str, bool]]":
    """Resolve a FOMOD's file list using its default/recommended selections
    (threading flag state through steps), passing the collection context sets.

    Skips steps the accumulated flags make invisible, the same way
    ``resolve_files`` does: a step the user would never have seen must not feed
    its defaults' conditionFlags into the state the later steps are judged
    against. A FOMOD that branches on "which mod manager?" has a full parallel
    set of steps for the branch nobody took, and letting both run set
    contradictory flags.
    """
    from Utils.installers.fomod_installer import (
        evaluate_dependency,
        get_default_selections,
        resolve_files,
        update_flags,
    )
    selections: dict = {}
    flag_state: dict = {}
    for i, step in enumerate(getattr(config, "steps", []) or []):
        if step.visible_condition is not None and not evaluate_dependency(
                step.visible_condition, flag_state, installed_files, active_files,
                version_pass=True, loose_files=loose_files):
            continue
        # All three context sets, not just installed_files: a plugin whose
        # <dependencyType> is gated on an ACTIVE plugin otherwise resolves as if
        # nothing in the profile were active, so Required/Recommended options
        # silently fall back to plain Optional and the defaults come out wrong.
        sels = get_default_selections(step, flag_state, installed_files,
                                      active_files, loose_files)
        selections[str(i)] = sels
        flag_state = update_flags(step, sels, flag_state)
    return resolve_files(config, selections, installed_files, active_files, loose_files)


def _write_profile_fomod_selection(game, mod_name: str, selections,
                                   profile_dir=None) -> None:
    """Mirror FOMOD selections into ``<profile>/fomod/<mod>.json`` (Tk parity —
    profile-scoped, never the global config, so collection choices don't clobber
    the user's manual selections). No-op when selections is None (defaults).

    *profile_dir* — the target profile captured at prepare time. Prefer it over
    the live ``game._active_profile_dir``: the game object is shared across the
    UI + background workers, so a concurrent deploy / collection install can swap
    (or null) ``_active_profile_dir`` between the install being queued and this
    mirror write running, which otherwise lands the sidecar in the wrong profile
    (or nowhere)."""
    if selections is None:
        return
    pdir = profile_dir if profile_dir is not None \
        else getattr(game, "_active_profile_dir", None)
    if not pdir:
        return
    try:
        pfomod = Path(pdir) / "fomod"
        pfomod.mkdir(parents=True, exist_ok=True)
        with open(pfomod / f"{mod_name}.json", "w", encoding="utf-8") as f:
            json.dump(selections, f, indent=2)
    except OSError:
        pass


def _write_profile_bain_selection(game, mod_name: str, result,
                                  profile_dir=None) -> None:
    """Mirror BAIN selection into ``<profile>/bain/<mod>.json`` (Tk parity).

    *profile_dir* — captured target profile; preferred over the shared, mutable
    ``game._active_profile_dir`` (see _write_profile_fomod_selection)."""
    pdir = profile_dir if profile_dir is not None \
        else getattr(game, "_active_profile_dir", None)
    if not pdir:
        return
    try:
        pbain = Path(pdir) / "bain"
        pbain.mkdir(parents=True, exist_ok=True)
        with open(pbain / f"{mod_name}.json", "w", encoding="utf-8") as f:
            json.dump(result, f, indent=2)
    except OSError:
        pass


def _read_bain_readme(bain_root: str) -> "str | None":
    """Return the text of a package readme at *bain_root* (``package.txt`` or
    ``readme.txt``, case-insensitive) — shown alongside the BAIN picker. A Wrye
    Bash installer *script* (``wizard.txt``) is deliberately NOT treated as a
    readme (Tk parity)."""
    try:
        root_files = {e.name.lower(): e.path
                      for e in os.scandir(bain_root) if e.is_file()}
    except OSError:
        return None
    for rn in ("package.txt", "readme.txt"):
        rp = root_files.get(rn)
        if rp:
            try:
                return Path(rp).read_text(encoding="utf-8", errors="replace")
            except OSError:
                return None
    return None


def _read_saved_fomod_selections(game, mod_name: str, log_fn: LogFn,
                                 profile_dir=None) -> "dict | None":
    """Load a previously-saved FOMOD selection for *mod_name* so the wizard
    restores + highlights the user's last choices (Tk parity).

    Reads the global per-game config first; when that's absent, falls back to
    the profile-scoped copy (``<profile>/fomod/<mod>.json``) so selections still
    restore for mods installed only under a profile.

    *profile_dir* — captured target profile; preferred over the shared, mutable
    ``game._active_profile_dir`` (see _write_profile_fomod_selection)."""
    game_name = getattr(game, "name", "")
    if not game_name:
        return None
    from Utils.config_paths import get_fomod_selections_path
    candidates = [get_fomod_selections_path(game_name, mod_name)]
    pdir = profile_dir if profile_dir is not None \
        else getattr(game, "_active_profile_dir", None)
    if pdir:
        candidates.append(Path(pdir) / "fomod" / f"{mod_name}.json")
    for sel_path in candidates:
        try:
            if sel_path.is_file():
                with open(sel_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                log_fn("Restored previous FOMOD selections.")
                return data
        except (OSError, ValueError):
            continue
    return None


def _persist_fomod_selection(game, mod_name: str, selections,
                             profile: bool = True, profile_dir=None) -> None:
    """Write the wizard's selections to the global per-game JSON (restored on
    the next install of this mod) and optionally mirror them into the profile
    (Tk parity: interactive installs write both; the collection orchestrator
    mirrors to the profile itself, so it passes profile=False).

    *profile_dir* — captured target profile for the mirror (see
    _write_profile_fomod_selection); falls back to the live active profile."""
    if selections is None:
        return
    game_name = getattr(game, "name", "")
    if game_name:
        try:
            from Utils.config_paths import get_fomod_selections_path
            sel_path = get_fomod_selections_path(game_name, mod_name)
            with open(sel_path, "w", encoding="utf-8") as f:
                json.dump(selections, f, indent=2)
        except OSError:
            pass
    if profile:
        _write_profile_fomod_selection(game, mod_name, selections, profile_dir)


def _read_saved_bain_selections(game, mod_name: str, log_fn: LogFn,
                                profile_dir=None) -> "dict | None":
    """Load a previously-saved BAIN selection for *mod_name* so the picker
    restores the user's last choices (Tk parity).

    Reads the global per-game config first; when that's absent, falls back to
    the profile-scoped copy (``<profile>/bain/<mod>.json``) so selections still
    restore for mods installed only under a profile.

    *profile_dir* — captured target profile; preferred over the shared, mutable
    ``game._active_profile_dir`` (see _write_profile_fomod_selection)."""
    game_name = getattr(game, "name", "")
    if not game_name:
        return None
    from Utils.config_paths import get_bain_selections_path
    candidates = [get_bain_selections_path(game_name, mod_name)]
    pdir = profile_dir if profile_dir is not None \
        else getattr(game, "_active_profile_dir", None)
    if pdir:
        candidates.append(Path(pdir) / "bain" / f"{mod_name}.json")
    for sel_path in candidates:
        try:
            if sel_path.is_file():
                with open(sel_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                log_fn("Restored previous BAIN selections.")
                return data
        except (OSError, ValueError):
            continue
    return None


def _persist_bain_selection(game, mod_name: str, result, profile_dir=None) -> None:
    """Persist a BAIN selection to BOTH the global config
    (``get_bain_selections_path``) and the profile (``<profile>/bain/<mod>.json``),
    matching the Tk installer.

    *profile_dir* — captured target profile for the mirror (see
    _write_profile_fomod_selection); falls back to the live active profile."""
    _write_profile_bain_selection(game, mod_name, result, profile_dir)
    game_name = getattr(game, "name", "")
    if not game_name:
        return
    try:
        from Utils.config_paths import get_bain_selections_path
        sel_path = get_bain_selections_path(game_name, mod_name)
        sel_path.parent.mkdir(parents=True, exist_ok=True)
        with open(sel_path, "w", encoding="utf-8") as f:
            json.dump(result, f, indent=2)
    except OSError:
        pass


# ---------------------------------------------------------------- helpers
def _nexus_domain_for(game) -> str:
    """The Nexus API domain for *game* (e.g. "skyrimspecialedition")."""
    return getattr(game, "nexus_game_domain", None) or getattr(game, "game_id", "") or ""


def _nexus_file_display_name(meta, game) -> str:
    """The sanitized per-file Nexus display name from *meta*, or "" if absent.

    Uses ``file_details.name`` (NexusModMeta.nexus_file_name, e.g. "Engine Fixes
    - Main File") — the label shown against the download on the mod's Files tab —
    to name the staging folder. Sanitized to a valid folder name; returns "" so
    the caller falls back to the archive-stem name when the meta has no file name.
    """
    if meta is None:
        return ""
    raw = (getattr(meta, "nexus_file_name", "") or "").strip()
    if not raw:
        return ""
    try:
        from Utils.mods.mod_name_utils import sanitize_mod_folder_name
        cleaned = sanitize_mod_folder_name(raw) or raw
    except Exception:
        import re
        cleaned = re.sub(r'[<>:"/\\|?*]', "_", raw).rstrip(". ")
    return cleaned.strip()


def _resolve_nexus_meta_for_naming(archive: Path, game, log_fn: LogFn):
    """Look up *archive* on Nexus (filename → MD5) so its folder can be named
    after the file's Nexus display name. Returns a NexusModMeta or None.

    Requires the user to be logged in (a live API) — offline / not-logged-in
    returns None and the caller falls back to the stripped archive stem. Failures
    are swallowed: naming from the archive name is always an acceptable fallback.
    """
    try:
        api = _build_nexus_api()
        if api is None:
            return None
        domain = _nexus_domain_for(game)
        if not domain:
            return None
        from Nexus.nexus_meta import resolve_nexus_meta_for_archive
        return resolve_nexus_meta_for_archive(archive, domain, api=api, log_fn=log_fn)
    except Exception as exc:
        log_fn(f"Nexus name lookup skipped ({exc}).")
        return None


def _existing_install_for_same_mod(staging_root, meta) -> str | None:
    """If *meta* is a MAIN/UPDATE file for a Nexus mod that's already
    installed under a (possibly differently-named) existing folder, return
    that folder's name — so the caller can name a new install after it
    instead of this file's own per-file label, collapsing what would
    otherwise become a second, separate folder for the same Nexus mod into
    an update of the existing one.

    OPTIONAL/MISCELLANEOUS/OLD_VERSION files are left alone (returns None):
    those are meant to install as their own entry alongside the main one,
    not replace it — Nexus's own file categories are the signal for which is
    which, since there's no other reliable way to distinguish "a hotfix for
    the mod I have" from "an alternate variant I want side-by-side."
    """
    if meta is None:
        return None
    mod_id = getattr(meta, "mod_id", 0) or 0
    if mod_id <= 0:
        return None
    if getattr(meta, "file_category", "") not in ("MAIN", "UPDATE"):
        return None
    try:
        from Nexus.nexus_meta import scan_installed_mods
        for installed in scan_installed_mods(Path(staging_root)):
            if installed.mod_id == mod_id:
                return installed.mod_name
    except Exception:
        pass
    return None


def _clean_mod_name(stem: str, game) -> str:
    """Best-effort folder name from the archive stem.

    Uses the same derivation as the Tk installer: ``_suggest_mod_names(stem)[0]``
    — the *least-destructive* candidate, which strips only the Nexus id/version
    tail (and the new underscore ``_<version>_<slug>`` tail / mod.io UUID tail)
    while preserving the actual title, including meaningful parentheses and
    edition tags (``(SE)``, ``(CP)``, ``(Black)`` …).  ``_strip_title_metadata``
    is deliberately NOT used here: it aggressively removes those and was demoted
    from the Tk default because it silently destroyed real titles.
    """
    name = stem
    try:
        from Utils.mods.mod_name_utils import (
            _suggest_mod_names,
            sanitize_mod_folder_name,
        )
        suggestions = _suggest_mod_names(stem)
        name = (suggestions[0] if suggestions else stem) or stem
        name = sanitize_mod_folder_name(name) or name
    except Exception:
        # mod_name_utils may pull Tk transitively — fall back to a basic clean.
        import re
        name = re.sub(r"-\d+-.*$", "", stem).strip() or stem
        name = re.sub(r'[<>:"/\\|?*]', "_", name).rstrip(". ")
    return name or stem


def _copy_tree(src_root: Path, dest_root: Path, log_fn: LogFn, _p) -> None:
    files = [p for p in src_root.rglob("*") if p.is_file()]
    total = len(files)
    dest_root.mkdir(parents=True, exist_ok=True)
    for i, f in enumerate(files, 1):
        rel = f.relative_to(src_root)
        # Skip installer-only fomod/ metadata in a plain copy.
        if rel.parts and rel.parts[0].lower() == "fomod":
            continue
        target = dest_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, target)
        if i % 25 == 0 or i == total:
            _p(i, total, "Copying files")


def _install_fomod(fomod_base: Path, config, dest_root: Path,
                   selections, log_fn: LogFn, _p,
                   context: "tuple[set, set, set] | None" = None) -> bool:
    """Stage a FOMOD's files. *selections* is the wizard's
    {step_idx_str: {group_name: [plugin_names]}} dict; None → the FOMOD's own
    default selections. *context* is the (installed, active, loose) file sets
    its conditions evaluate against. Uses the neutral `resolve_files` to map
    src→dst and apply requiredInstallFiles + conditional installs. Returns
    False on failure (caller falls back to verbatim copy)."""
    try:
        from Utils.installers.fomod_installer import (
            get_default_selections,
            resolve_files,
            update_flags,
        )
    except Exception as exc:
        log_fn(f"FOMOD installer unavailable ({exc}).")
        return False
    installed, active, loose = context or (set(), set(), set())

    if not selections:
        # Build default selections per step, threading flag state through.
        selections = {}
        flag_state: dict = {}
        for i, step in enumerate(getattr(config, "steps", []) or []):
            sels = get_default_selections(step, flag_state, installed,
                                          active, loose)
            selections[str(i)] = sels
            flag_state = update_flags(step, sels, flag_state)
        log_fn("FOMOD: using default/recommended options.")

    try:
        # [(src_rel, dst_rel, is_folder)]
        files = resolve_files(config, selections, installed, active, loose)
    except Exception as exc:
        log_fn(f"FOMOD resolve_files failed ({exc}).")
        return False
    if not files:
        return False

    _p(0, 0, "Installing FOMOD files")
    # Use the SHARED, proven copier (case-insensitive resolution + dst dedup +
    # priority "later wins"). fomod_base is the src root; resolve_files already
    # produced the src→dst mapping.
    _copy_file_list(files, str(fomod_base), dest_root, log_fn)
    return any(dest_root.iterdir())


def _read_old_bundle_spec(dest_root: Path):
    """The [Bundle] spec of an existing install about to be replaced (or None)."""
    try:
        from Utils.profile.re_bundle import read_bundle_spec
        return read_bundle_spec(dest_root / "meta.ini")
    except Exception:
        return None


def _install_multi_mod(p: "PreparedInstall", log_fn: LogFn, _pp) -> str | None:
    """Install a multi-mod archive: each top-level folder (all carrying a
    modinfo.ini, no bundle grouping) becomes its own independent mod with its
    own meta/index/modlist row (Tk parity). Existing same-named folders are
    silently replaced, once their new files are staged. Returns the first
    installed name (None if nothing staged)."""
    staging_root = Path(p.game.get_effective_mod_staging_path())
    staging_root.mkdir(parents=True, exist_ok=True)
    installed: list[str] = []
    try:
        for m_name, m_path in p.multi_mods:
            file_list = stage_file_list(p.game, m_path, mod_name=m_name,
                                        log_fn=log_fn)
            if not file_list:
                log_fn(f"  '{m_name}': nothing to install — skipped.")
                continue
            m_dest = staging_root / m_name
            replacing = m_dest if m_dest.exists() else None
            replacing_id = _folder_id(replacing)
            if replacing is not None:
                log_fn(f"Replacing existing mod folder: {m_name}")
            swap_dir = _make_swap_dir(staging_root)
            try:
                (swap_dir / "new").mkdir()
                _copy_file_list(file_list, m_path, swap_dir / "new", log_fn)
            except BaseException:
                shutil.rmtree(swap_dir, ignore_errors=True)
                raise
            _swap_in_staged(replacing, swap_dir / "new", m_dest, swap_dir,
                            old_id=replacing_id)
            _write_install_meta(m_dest, p.archive, p.game, log_fn,
                                prebuilt_meta=getattr(p, "prebuilt_meta", None))
            with _commit_lock:
                _update_indexes(p.game, p.profile_dir, m_name, m_dest, log_fn)
                _add_to_modlist(p.profile_dir, m_name, log_fn)
                _add_plugins(p.game, p.profile_dir, m_dest, log_fn)
            log_fn(f"  Installed '{m_name}' → {m_dest}")
            installed.append(m_name)
    finally:
        p.cleanup()
    if not installed:
        log_fn(f"Install failed: nothing was staged for '{p.mod_name}'.")
        return None
    _check_nexus_flags_after_install(p.game, installed, log_fn)
    log_fn(f"Installed {len(installed)} mod(s) from archive.")
    return installed[0]


def _build_nexus_api():
    """Build a shared NexusAPI from saved OAuth tokens, or None if not logged
    in. Neutral (no GUI dependency) so the install worker can reverse-look-up
    metadata by MD5 without the API being threaded down from the app. Mirrors
    what the Qt app's _ensure_nexus_api() does at startup."""
    try:
        from Nexus.nexus_api import NexusAPI
        from Nexus.nexus_oauth import load_oauth_tokens
        tokens = load_oauth_tokens()
        if tokens is None:
            return None
        return NexusAPI.from_oauth(tokens)
    except Exception:
        return None


def _clear_meta_key(meta_path: Path, ini_key: str) -> None:
    """Remove a single key from a meta.ini's [General] section, if present.
    Used to clear FOMOD pending-deps on a rerun that leaves nothing pending
    (write_meta deliberately never writes empty values for that key)."""
    try:
        import configparser
        if not meta_path.is_file():
            return
        cp = configparser.ConfigParser()
        cp.read(str(meta_path), encoding="utf-8")
        if cp.has_option("General", ini_key):
            cp.remove_option("General", ini_key)
            with open(meta_path, "w", encoding="utf-8") as f:
                cp.write(f)
    except Exception:
        pass


# Keys and sections of a replaced install's meta.ini that describe its old
# archive, not the mod: dropped when the new install starts from that file.
_STALE_META_KEYS = (
    "FOMOD", "BAIN", "fomodPendingDeps", "fomodActiveDeps",   # how it was installed
    "xeditModifiedPlugins",     # the edited plugins are replaced by the update
    "fromCollectionBundled", "fromCollectionPatched",  # no longer the collection's copy
    "fromCollectionRevision",
)
_STALE_META_SECTIONS = ("Bundle",)


def _seed_meta_from(old_meta: Path, dest_dir: Path) -> str:
    """Carry a replaced install's meta.ini into the new one, so what isn't
    about the archive survives the update: the ``[Wabbajack]`` stamp a list
    update relies on (a mod that lost it is rebuilt as the list's older
    version), notes, other tools' sections. Keys about the old archive
    (_STALE_META_KEYS) are dropped. A meta.ini the new install already has
    (a bundle's [Bundle] spec, one shipped in the archive) is merged into,
    its own keys winning; _write_install_meta then writes the new version
    over the rest.

    Returns the replaced install's collection link (``fromCollection``, ""
    for none), for _write_install_meta: it is taken from the replaced mod
    only, never from a meta.ini that came with the new files."""
    import configparser

    from Nexus.nexus_meta import _read_ini      # UTF-8 (BOM too) or Latin-1, as MO2 writes
    if not old_meta.is_file():
        return ""
    old = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        _read_ini(old, str(old_meta))
    except configparser.Error:
        return ""
    from_collection = old.get("General", "fromCollection", fallback="").strip()
    dest = dest_dir / "meta.ini"
    new = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        _read_ini(new, str(dest))
    except configparser.Error:
        return from_collection       # leave a meta.ini we can't parse alone
    stale_keys = {k.lower() for k in _STALE_META_KEYS}
    for section in old.sections():
        if section in _STALE_META_SECTIONS:
            continue
        if not new.has_section(section):
            new.add_section(section)
        for key, value in old.items(section, raw=True):
            if section == "General" and (key.lower() in stale_keys
                                         or key.lower() == "fromcollection"):
                continue
            if not new.has_option(section, key):
                new.set(section, key, value)
    try:
        with open(dest, "w", encoding="utf-8") as f:
            new.write(f)
    except OSError:
        pass
    return from_collection


def _write_install_meta(dest_root: Path, archive: Path, game, log_fn: LogFn,
                        prebuilt_meta=None, endorsed: bool = False,
                        ignored_reqs: str = "",
                        root_folder: bool = False,
                        is_fomod: bool = False,
                        is_bain: bool = False,
                        fomod_pending_deps: str = "",
                        fomod_active_deps: str = "",
                        from_collection: str = "") -> None:
    """*from_collection*: the replaced install's collection link
    (_seed_meta_from), kept when the new metadata names none."""
    try:
        from datetime import datetime

        from Nexus.nexus_meta import (
            NexusModMeta,
            resolve_nexus_meta_for_archive,
            write_meta,
        )
        meta_path = dest_root / "meta.ini"
        meta = None
        domain = getattr(game, "nexus_game_domain", None) or getattr(game, "game_id", "")
        if prebuilt_meta is not None:
            # The caller (Nexus browser) knows the real mod_id/file_id — use it
            # verbatim instead of parsing the archive filename, which can be
            # wrong for mods whose name/version embeds digits.
            meta = prebuilt_meta
        else:
            try:
                # Pass a live API so resolve_nexus_meta_for_archive can do the
                # MD5 reverse lookup (its Strategy 2 is skipped when api=None) —
                # this is what the Tk installer did and the Qt port dropped.
                api = _build_nexus_api()
                meta = resolve_nexus_meta_for_archive(
                    archive, domain, api=api, log_fn=log_fn)
            except Exception:
                meta = None
        if meta is None:
            meta = NexusModMeta()
        # Keep the collection link of the install being replaced: write_meta
        # would otherwise blank it, and the collection would no longer count
        # the mod as its own. Only ever the replaced mod's (never a link a
        # meta.ini in the new archive claims): collection removal goes by it.
        # Installed by a collection, not by the user (before the link is carried
        # over: *meta* can be *prebuilt_meta* itself).
        by_collection = bool(getattr(meta, "from_collection", ""))
        if from_collection and not by_collection:
            meta.from_collection = from_collection
            # The user's own file in place of the collection's: note which one, for
            # its next update (meta.ini still holds the replaced install's ids).
            from Nexus.nexus_meta import read_meta
            before = read_meta(meta_path)
            if (before.file_id and before.file_id != getattr(meta, "file_id", 0)
                    and not before.replaces_collection_file):
                meta.replaces_collection_file = before.file_id
        # Always stamp the local install fields.
        meta.installation_file = archive.name
        try:
            meta.file_size = archive.stat().st_size
        except OSError:
            pass
        if not getattr(meta, "installed", ""):
            meta.installed = datetime.now().isoformat(timespec="seconds")
        # Carry the endorsed flag from a replaced install (Tk parity).
        if endorsed:
            meta.endorsed = True
        # Carry the per-requirement ignore list from a replaced install so
        # ignored requirements survive a reinstall/update.
        if ignored_reqs and not getattr(meta, "ignored_requirements", ""):
            meta.ignored_requirements = ignored_reqs
        # Carry a manually-set Root Folder install flag from a replaced install
        # (Change Version / Reinstall Mod) — otherwise it silently reverts to
        # the default on every update, undoing the user's toggle each time.
        if root_folder:
            meta.root_folder = True
        # Stamp the FOMOD / BAIN install-method flags so the modlist FOMOD/BAIN
        # filters (and is_fomod / is_bain sets) pick them up (Tk parity).
        if is_fomod:
            meta.is_fomod = True
            # Record fileDependency plugins from UNSELECTED FOMOD options so the
            # modlist can flag a rerun if one appears in the load order later
            # (pending), and from SELECTED options so it can flag when one is
            # REMOVED (active). An empty value on a FOMOD (re)install means
            # "nothing" — but write_meta skips empty values to protect the keys
            # from unrelated callers, so empty results are cleared explicitly.
            if fomod_pending_deps:
                meta.fomod_pending_deps = fomod_pending_deps
            if fomod_active_deps:
                meta.fomod_active_deps = fomod_active_deps
        if is_bain:
            meta.is_bain = True
        write_meta(meta_path, meta)
        if not getattr(meta, "from_collection_revision", ""):
            # Not a collection's install: this is the user's own version now, also
            # when the old meta.ini was updated in place.
            _clear_meta_key(meta_path, "fromCollectionRevision")
        if by_collection:
            # A collection's own copy now, whatever was here before.
            _clear_meta_key(meta_path, "keptForCollection")
            _clear_meta_key(meta_path, "replacesCollectionFile")
        # A Modhold install knows its own ids, so the caller rides a ModholdMeta
        # on the prebuilt meta (``modhold_info``) instead of the archive being
        # sniffed for a Nexus id.
        modhold_info = getattr(prebuilt_meta, "modhold_info", None)
        if modhold_info is not None:
            from Modhold.modhold_meta import write_modhold_meta
            write_modhold_meta(meta_path, modhold_info)
        if is_fomod and not fomod_pending_deps:
            _clear_meta_key(meta_path, "fomodPendingDeps")
        if is_fomod and not fomod_active_deps:
            _clear_meta_key(meta_path, "fomodActiveDeps")
        # mod.io mods ship no Nexus-compatible meta file, so a Nexus miss is
        # our only signal to try mod.io identification — BG3-only, and a
        # no-op without a configured mod.io API key.
        if (prebuilt_meta is None and not getattr(meta, "mod_id", 0)
                and getattr(game, "game_id", "") == "baldurs_gate_3"):
            _try_resolve_modio(meta_path, dest_root, archive, log_fn)
    except Exception as exc:
        log_fn(f"meta.ini write skipped ({exc}).")


def _load_bg3_sibling(stem: str):
    """Load a ``Games/Baldur's Gate 3/<stem>.py`` module by file path.

    The folder name has a space, so it isn't importable by dotted path.
    Cached in ``sys.modules`` under ``f"{stem}_bg3"``, mirroring the same
    loader duplicated in ``modio_meta.py`` and ``gui_qt/app.py``.
    """
    mod_name = f"{stem}_bg3"
    cached = _sys.modules.get(mod_name)
    if cached is not None:
        return cached
    bg3_dir = Path(__file__).resolve().parent.parent.parent / "Games" / "Baldur's Gate 3"
    spec = importlib.util.spec_from_file_location(mod_name, str(bg3_dir / f"{stem}.py"))
    module = importlib.util.module_from_spec(spec)
    _sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


def _try_resolve_modio(meta_path: Path, dest_root: Path, archive: Path, log_fn: LogFn) -> None:
    """Identify a BG3 mod.io mod and stamp its meta.ini, if possible.

    Silent no-op without a configured mod.io API key or if the pak carries
    no mod.io PublishHandle — never raises, mirrors the enclosing Nexus
    resolution's failure handling.
    """
    try:
        modio_key = _load_bg3_sibling("modio_key")
        api_key = modio_key.load_modio_key()
        if not api_key:
            return
        modio_meta = _load_bg3_sibling("modio_meta")
        modio_api = _load_bg3_sibling("modio_api")
        try:
            meta = modio_meta.resolve_modio_meta(archive, dest_root, api_key, log_fn)
        except modio_api.ModioModNotFoundError:
            # PublishHandle is present but confirmed absent from mod.io (e.g.
            # a leftover/placeholder value) — mark it so future "Check for
            # Updates" runs don't keep re-querying an id that'll never exist.
            mod_id, _name, _pak = modio_meta.read_publish_handle_from_staging(dest_root)
            if mod_id > 0:
                modio_meta.mark_not_found(meta_path, mod_id)
            return
        if meta is not None and meta.mod_id > 0:
            # resolve_modio_meta() always builds a brand-new ModioMeta, so
            # liked/ignore_update/ignored_version come back at dataclass
            # defaults — round-trip them from whatever's already on disk
            # (a reinstall/update over an existing mod.io mod) instead of
            # letting write_modio_meta's unconditional write wipe them. Same
            # pattern as gui_qt/app.py's _stamp_modio_meta, which otherwise
            # runs too late to prevent this: it reads meta.ini only after
            # this call has already overwritten it.
            try:
                current = modio_meta.read_modio_meta(meta_path)
                meta.liked = current.liked
                meta.ignore_update = current.ignore_update
                meta.ignored_version = current.ignored_version
            except Exception:
                pass
            modio_meta.write_modio_meta(meta_path, meta)
    except Exception as exc:
        log_fn(f"mod.io meta resolution skipped ({exc}).")


def _check_nexus_flags_after_install(game, mod_names, log_fn: LogFn) -> None:
    """Stamp the freshly installed mod(s)' missing requirements + endorsed flag.

    Both come from a SINGLE Nexus GraphQL v2 request (``modRequirements`` +
    ``viewerEndorsed``) via ``graphql_mod_update_info_batch``, which does NOT
    consume the REST hourly rate limit — so this runs on every install at zero
    rate-limit cost. Results are written to each mod's ``missingRequirements``
    and ``endorsed`` meta.ini fields, the same fields the "Check updates" flow
    populates and the modlist UI already reads, so the warning/★ flags appear
    immediately without the user pressing Check updates.

    *mod_names* is a single folder name or an iterable of them — multi-mod
    archives pass every installed name at once so the staging scan and the
    GraphQL request happen once per archive, not once per mod.

    Best-effort: offline / not-logged-in / any failure is swallowed — this must
    never break or delay a successful install.
    """
    try:
        names = {mod_names} if isinstance(mod_names, str) else set(mod_names)
        if not names:
            return
        api = _build_nexus_api()
        if api is None:
            return
        domain = _nexus_domain_for(game)
        if not domain:
            return
        try:
            staging_root = Path(game.get_effective_mod_staging_path())
        except Exception:
            return
        from Nexus.nexus_meta import read_meta, scan_installed_mods, write_meta
        from Nexus.nexus_requirements import check_requirements_from_gql

        all_installed = scan_installed_mods(staging_root)
        # The mods we just installed must have a Nexus mod_id to have flags.
        these_mods = [m for m in all_installed
                      if m.mod_name in names and m.mod_id > 0]
        if not these_mods:
            return

        # One GraphQL request for just these mods — fetches modRequirements AND
        # viewerEndorsed (rate-limit-free). The batch helper parses both.
        gql_info = api.graphql_mod_update_info_batch(
            [(domain, m.mod_id) for m in these_mods])
        if not gql_info:
            return

        # Reuse the update flow's data-driven checker: it cross-references the
        # requirements against ALL installed mod ids (so already-installed
        # dependencies aren't flagged), applies the external-tool/alternative
        # filters, and stamps missingRequirements into meta.ini.
        check_requirements_from_gql(
            gql_info,
            all_installed,
            game_domain=domain,
            staging_root=staging_root,
            progress_cb=log_fn,
            save_results=True,
            enabled_only=names,
            api=api,
        )

        # Endorsement: viewerEndorsed is None when unauthenticated/unknown — only
        # touch the flag when the API returned a definite True/False.
        for m in these_mods:
            info = gql_info.get(m.mod_id)
            ven = getattr(info, "viewer_endorsed", None) if info is not None else None
            if ven is None:
                continue
            meta_path = staging_root / m.mod_name / "meta.ini"
            if meta_path.is_file():
                meta = read_meta(meta_path)
                if meta.endorsed != bool(ven):
                    meta.endorsed = bool(ven)
                    write_meta(meta_path, meta)
    except Exception as exc:
        log_fn(f"Nexus flag check after install skipped ({exc}).")


def _update_indexes(game, profile_dir: Path, mod_name: str, dest_root: Path,
                    log_fn: LogFn) -> None:
    try:
        from Utils.deploy.deploy import load_per_mod_strip_prefixes
        from Utils.filemap import rescan_mods_in_index
        # The index MUST live where build_filemap reads it — next to the
        # effective filemap (= staging.parent / game root), NOT the profile dir.
        # Writing it to the profile dir leaves a fresh install invisible to the
        # filemap rebuild → no conflicts detected (the bug this fixes).
        try:
            index_dir = game.get_effective_filemap_path().parent
        except Exception:
            index_dir = profile_dir
        index_path = index_dir / "modindex.bin"
        staging_root = Path(dest_root).parent
        # Reuse rescan_mods_in_index (shares logic with rebuild_mod_index, the
        # Refresh path) so the single-mod entry is written with EXACTLY the same
        # strip-prefix / extension / per-mod / root-folder rules a full Refresh
        # applies. The canonical game attributes are mod_folder_strip_prefixes /
        # mod_install_extensions — the older strip_prefixes / install_extensions
        # names don't exist on the game classes (getattr → None), which wrote an
        # UNSTRIPPED entry (e.g. Bethesda "Data/…" kept), inconsistent with a
        # Refresh → deploy double-nested paths / wrong conflicts until Refresh.
        # A root-flagged mod (e.g. SKSE) must NOT be stripped — read the flag
        # from the just-written meta.ini (the modlist isn't updated yet here).
        root_mods = None
        try:
            from Nexus.nexus_meta import read_meta
            if read_meta(Path(dest_root) / "meta.ini").root_folder:
                root_mods = {mod_name}
        except Exception:
            root_mods = None
        rescan_mods_in_index(
            index_path, staging_root, [mod_name],
            strip_prefixes=set(getattr(game, "mod_folder_strip_prefixes", None) or ()) or None,
            per_mod_strip_prefixes=load_per_mod_strip_prefixes(profile_dir),
            allowed_extensions=set(getattr(game, "mod_install_extensions", None) or ()) or None,
            normalize_folder_case=getattr(game, "normalize_folder_case", True),
            root_folder_mods=root_mods,
            log_fn=log_fn,
        )
        archive_exts = frozenset(getattr(game, "archive_extensions", frozenset()) or frozenset())
        if archive_exts:
            from Utils.archives.bsa_filemap import update_bsa_index
            update_bsa_index(index_dir / "bsa_index.bin", mod_name, dest_root, archive_exts)
    except Exception as exc:
        log_fn(f"index update skipped ({exc}) — next rebuild will rescan.")


def _add_to_modlist(profile_dir: Path, mod_name: str, log_fn: LogFn,
                    preserve_position: bool = False) -> None:
    # The user-configurable default state for a freshly installed mod (Downloads
    # tab option). Collection installs never route through here, so they are
    # unaffected. Only applies to brand-new entries — reinstalls/updates keep
    # their existing state via preserve_existing_state below.
    try:
        from Utils.ui_config import load_install_mods_disabled
        default_enabled = not load_install_mods_disabled()
    except Exception:
        default_enabled = True
    modlist_path = profile_dir / "modlist.txt"
    try:
        if preserve_position:
            # Replacing an existing mod — keep its load-order position and its
            # existing enabled/disabled state (a reinstall/update must not
            # silently re-enable a disabled mod).
            from Utils.mods.modlist import ensure_mod_preserving_position
            ensure_mod_preserving_position(
                modlist_path, mod_name, enabled=default_enabled,
                preserve_existing_state=True)
        else:
            # New mods land at the top with the configured default state; but if
            # this name already exists (reinstall without position-preservation)
            # keep its current state.
            from Utils.mods.modlist import prepend_mod
            prepend_mod(modlist_path, mod_name,
                        enabled=default_enabled, preserve_existing_state=True)
    except Exception as exc:
        log_fn(f"modlist update failed for '{mod_name}' in "
               f"{modlist_path} ({exc}).")
        return
    # Diagnostic verification (temporary): prepend_mod/ensure_mod_preserving_
    # position reported success with no exception, but confirm the entry is
    # actually readable back from disk — a mismatch here means the write
    # landed somewhere other than what _reload_modlist reads, or was
    # immediately overwritten by another writer.
    try:
        from Utils.mods.modlist import read_modlist
        names = {e.name for e in read_modlist(modlist_path)}
        if mod_name not in names:
            log_fn(f"modlist update: wrote '{mod_name}' to {modlist_path} "
                   f"but it's NOT there on read-back ({len(names)} entries).")
        else:
            log_fn(f"modlist update: '{mod_name}' confirmed in "
                   f"{modlist_path} ({len(names)} entries).")
    except Exception as exc:
        log_fn(f"modlist update: read-back verification failed ({exc}).")


def _add_plugins(game, profile_dir: Path, dest_root: Path, log_fn: LogFn) -> None:
    exts = [e.lower() for e in (getattr(game, "plugin_extensions", []) or [])]
    if not exts:
        return
    try:
        from Utils.plugins.plugins import append_plugin
        star = getattr(game, "plugins_use_star_prefix", True)
        plugins_path = profile_dir / "plugins.txt"
        # Besides the mod root, scan the top level of the game's data subfolder
        # ('Data Files/' for Morrowind): plugins there still deploy to the top
        # of the data dir — the filemap strips the prefix for normal mods, and
        # root-flagged mods deploy '<subfolder>/x.esp' verbatim into it. Gated
        # on the subfolder being a declared strip prefix so a folder that would
        # deploy NESTED (never loadable) isn't scanned.
        scan_dirs = [dest_root]
        try:
            from Utils.exe_launch.game_helpers import game_data_subpath
            sub = game_data_subpath(game)
            strips = {s.lower() for s in
                      (getattr(game, "mod_folder_strip_prefixes", None) or ())}
            if sub and "/" not in sub and sub.lower() in strips:
                scan_dirs.extend(d for d in dest_root.iterdir()
                                 if d.is_dir() and d.name.lower() == sub.lower())
        except Exception:
            pass
        for scan_dir in scan_dirs:
            for entry in sorted(scan_dir.iterdir()):
                if entry.is_file() and entry.suffix.lower() in exts:
                    append_plugin(plugins_path, entry.name, enabled=True,
                                  star_prefix=star)
    except Exception as exc:
        log_fn(f"plugins update skipped ({exc}).")
