"""Installs a parsed Wabbajack modlist into a Mosaic profile.

Toolkit-neutral, modelled on ``Utils.collections.collection_install``: the Qt
layer passes a :class:`WabbajackInstallCallbacks` whose fields are plain
``Signal.emit``s and runs :func:`run_wabbajack_install` on a worker thread.
The two ``request_*`` callbacks block the worker while the UI asks the user
something, like Collections' ``resolve_fomod``.

Steps:

1. **Classify** every directive by destination (:func:`classify_directives`).
   ``mods/<Name>/...`` builds into Mosaic's staging folder ``<Name>``.
   ``profiles/<Profile>/...`` builds into a scratch folder for step 4 --
   only the chosen profile is used (see :func:`profile_choices`), and MO2's
   timestamped backups in it are skipped. ``TEMP_BSA_FILES/<TempID>/...`` builds into scratch as the input
   of a rebuilt BSA/BA2. Anything else (MO2's own files, a stock-game copy, ...) isn't
   placed and is listed in the report; how those map onto Mosaic is still
   open (the plan's "profile-file translation" risk).
2. **Download** every archive a placed directive reads from. Automatic
   sources run in parallel, smallest first; anything with no automatic
   downloader, or whose automatic download failed, is then offered to the
   user one at a time through ``request_manual_download``. Every archive is
   checked against ``Archive.hash`` before use.
3. **Build** each placed directive (:func:`wabbajack_directives.apply_directive`),
   packing ``CreateBSA`` archives last, from their already-built inputs.
4. **Profile**: the curator's ``modlist.txt`` (filtered to mods that were
   actually built) becomes the profile's -- and mods it doesn't list at all
   (another profile's variants) were never downloaded or built, and ``plugins.txt``/``loadorder.txt``
   are copied as-is. There's deliberately no LOOT sort: a Wabbajack load
   order is hand-tuned and reproducing it exactly is the point. The game's
   own INIs (Skyrim.ini, SkyrimPrefs.ini, ...) go into the profile's
   ``ini files`` folder, with MO2's ``__MO_Saves`` save path set back to the
   game's, and the profile is switched to its own INIs. Other profile files
   are kept in ``<profile>/wabbajack_profile_files`` and listed in the report
   rather than applied.
5. **Provenance**: the profile records which modlist it came from, each
   built mod's ``meta.ini`` gets a ``[Wabbajack]`` section, and the mod index
   is rebuilt so the app sees the new mods without a manual refresh.
"""
from __future__ import annotations

import configparser
import glob
import hashlib
import os
import re
import shutil
import tempfile
import threading
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from itertools import chain
from pathlib import Path
from stat import S_ISREG
from typing import TYPE_CHECKING, Callable, Sequence

from Utils.app_log import noop_log as _noop
from Utils.downloads.download_scheduler import order_by_size, run_smallest_first
from Utils.mods.mo2_separator_meta import scan_separator_colors, scan_separator_nesting
from Utils.mods.modlist import (
    ModEntry,
    mo2_to_natural_order,
    read_modlist,
    write_modlist,
)
from Utils.plugins.plugins import invalidate_plugins_cache
from Utils.profile.profile_state import (
    read_separator_colors,
    write_separator_colors,
    write_separator_nesting,
    write_wabbajack_modlist_info,
)

from . import wabbajack_file
from .downloaders import resolve_downloader
from .downloaders.game_file_source import fetch_game_file, game_file_originals
from .downloaders.nexus_source import download_nexus
from .wabbajack_directives import apply_directive
from .wabbajack_hash import (
    HASH_CACHE_NAME,
    cached_hash_file,
    carry_hash,
    flush_hash_cache,
    hashes_match,
)
from .wabbajack_manifest import (
    Archive,
    CreateBSADirective,
    Directive,
    FromArchiveDirective,
    GameFileSourceState,
    InlineFileDirective,
    ManualState,
    ModList,
    NexusState,
    PatchedFromArchiveDirective,
    RemappedInlineFileDirective,
    TransformedTextureDirective,
    mosaic_game_for,
)
from .wabbajack_texture import texture_matches
from .wabbajack_vfs import ArchiveIndex

if TYPE_CHECKING:
    from .wabbajack_update import ModChoices

PROFILE_FILES_DIR = "wabbajack_profile_files"
# A non-Nexus download is written as "<name>.download" and only replaces a
# cached "<name>" once it has the modlist's hash (_download_automatic).
STAGED_SUFFIX = ".download"
# Wabbajack builds the loose files that go into a rebuilt BSA/BA2 under
# TEMP_BSA_FILES/<TempID>/ before its CreateBSA directive packs them.
_BSA_TEMP_DIR = "temp_bsa_files"
_LOAD_ORDER_FILES = ("plugins.txt", "loadorder.txt")
# Folders a list ships next to mods/ for the user to copy into the game folder
# by hand, per its README -- installed as a root-folder mod of this name
# instead. Waters of Life's holds FOSE, updated Ogg Vorbis libraries and the
# Fallout Anniversary Patcher. Keyed by the folder name, lower-cased.
_MANUAL_ROOT_FOLDERS = {
    "__files requiring manual install": "Files Requiring Manual Install",
}
# Never installed from those folders: Proton brings its own DXVK, and a list's
# d3d9.dll in the game folder overrides it (Nuclear Sunset's Linux guide: "you
# will crash any time you leave an interior").
_PROTON_SUPPLIED = frozenset({"d3d9.dll", "dxvk.conf"})
# MO2 points the game's save folder at its own __MO_Saves\ when a profile keeps
# its own saves; without MO2 that folder doesn't exist and the saves vanish.
_MO2_SAVE_PATH = re.compile(
    r"(?im)^([ \t]*sLocalSavePath[ \t]*=[ \t]*)__MO_Saves[\\/]?[ \t]*(\r?)$")
# Games whose mods aren't laid out under Data/, so the Root Builder -> Data/
# relocation (Bethesda layout) must not run.
_NO_DATA_FOLDER_GAMES = frozenset({"Cyberpunk 2077",
                                   "Vampire: The Masquerade - Bloodlines"})
# Games where a Root Builder mod's Root/ folder holds two different
# destinations, so the mod has to be split (see split_root_builder_mods).
_SPLIT_ROOT_BUILDER_GAMES = frozenset({"Vampire: The Masquerade - Bloodlines"})
# Games whose MO2 plugin puts a mod's files deeper than Mosaic's handler
# does: the folder MO2 uses, relative to the one Mosaic deploys into. Dragon
# Age's MO2 data folder is packages/core/override; Mosaic deploys into the
# Dragon Age Documents folder (it also places AddIns/ and Offers/).
_MO2_DATA_SUBDIR = {"Dragon Age Origins": "packages/core/override"}
# Suffix for the sibling mod that carries a split mod's game-root files.
ROOT_MOD_SUFFIX = " - Root"
# Wabbajack keeps a private copy of the game under this folder so its own
# installs never touch the real one. Mosaic deploys over the real install, so
# the copy is skipped -- on the first VtMB list all 4620 of its files that came
# from a downloaded archive hashed identical to a clean install.
_STOCK_GAME_DIR = "StockGame"


@dataclass
class WabbajackInstallCallbacks:
    on_status: Callable[[str], None] = _noop
    on_log: Callable[[str], None] = _noop
    on_download_start: Callable[[str, str, int], None] = _noop    # hash, name, size
    on_download_progress: Callable[[str, int, int], None] = _noop  # hash, cur, total
    on_download_finish: Callable[[str, bool], None] = _noop        # hash, ok
    on_build_progress: Callable[[int, int], None] = _noop          # done, total
    # How many archives are being built at once, and why (wabbajack_workers).
    on_workers: Callable[[int, str], None] = _noop                 # count, reason
    # The last phase packs the mod archives (.bsa/.ba2), several at once:
    # how many are done, of how many, and the names of those being built
    # (one per line).
    on_packing: Callable[[int, int, str], None] = _noop            # done, total, names
    # Once known: how many archives (and bytes) this run actually needs --
    # fewer than the modlist's when resuming an install.
    on_archives_needed: Callable[[int, int], None] = _noop         # count, bytes
    # Blocking: ask the user to fetch an archive by hand (with why the
    # automatic download didn't work); returns its path, or None to skip it.
    # Unset means "can't ask" -- the archive just fails.
    request_manual_download: "Callable[[Archive, str], Path | None] | None" = None
    # Blocking: show the LoversLab login form; True once logged in.
    request_loverslab_login: "Callable[[], bool] | None" = None


@dataclass
class WabbajackInstallControl:
    cancel: threading.Event = field(default_factory=threading.Event)


@dataclass
class WabbajackInstallReport:
    installed_mods: "list[str]" = field(default_factory=list)
    failed_archives: "list[tuple[str, str]]" = field(default_factory=list)    # name, why
    failed_directives: "list[tuple[str, str]]" = field(default_factory=list)  # to, why
    unplaced_files: "list[str]" = field(default_factory=list)
    held_profile_files: "list[str]" = field(default_factory=list)
    # The game's own INIs, put into the profile's "ini files" folder.
    applied_profile_inis: "list[str]" = field(default_factory=list)
    # Mods only other profiles use: not downloaded or built.
    skipped_mods: "list[str]" = field(default_factory=list)
    # MO2 Root Builder mods converted to root-folder mods.
    root_builder_mods: "list[str]" = field(default_factory=list)
    # The modlist's MO2 profiles this run installed, one Mosaic profile each.
    profiles_used: "list[str]" = field(default_factory=list)
    cancelled: bool = False
    # The list's own game folder Mosaic built (or reused) for these profiles.
    stock_game: str = ""
    kept_choices: int = 0

    @property
    def profile_used(self) -> str:
        return self.profiles_used[0] if self.profiles_used else ""

    @property
    def ok(self) -> bool:
        return not (self.cancelled or self.failed_archives or self.failed_directives)


# ---------------------------------------------------------------------------
# Step 1: classify
# ---------------------------------------------------------------------------


@dataclass
class InstallPlan:
    mod_directives: "list[Directive]" = field(default_factory=list)      # to = <Name>/<rel>
    profile_directives: "list[Directive]" = field(default_factory=list)  # to = <Profile>/<rel>
    bsa_inputs: "list[Directive]" = field(default_factory=list)          # to = <TempID>/<rel>
    # The list's own game folder (Stock Game), when it's being built: to = <rel>.
    stock_directives: "list[Directive]" = field(default_factory=list)
    profile_names: "list[str]" = field(default_factory=list)
    unplaced: "list[str]" = field(default_factory=list)
    # Mods made from a list's game-folder files (_MANUAL_ROOT_FOLDERS):
    # installed as root-folder mods, enabled, whatever the profile lists.
    extra_root_mods: "list[str]" = field(default_factory=list)
    # Files those folders hold that Proton supplies itself (_PROTON_SUPPLIED).
    proton_skipped: "list[str]" = field(default_factory=list)

    @property
    def profile_name(self) -> str:
        return self.profile_names[0] if self.profile_names else ""

    def archive_hashes(self) -> "set[str]":
        return {d.archive_hash_path[0]
                for d in (self.mod_directives + self.profile_directives + self.bsa_inputs
                          + self.stock_directives)
                if isinstance(d, (FromArchiveDirective, PatchedFromArchiveDirective,
                                  TransformedTextureDirective))
                and d.archive_hash_path}


def archives_used(modlist: ModList, game, *, build_stock: bool = False) -> "set[str]":
    """Hashes of the archives an install of any of the modlist's profiles
    reads: those behind the directives it builds (``plan.archive_hashes``).

    Files outside mods/, the profiles and the game folder are never built
    (``plan.unplaced``), so their archives are never fetched. "Fashionista -
    Steam" keeps the overhauls' own installers in an MO2 ``Overhauls/``
    folder: 12 manual downloads, several GB, that the install doesn't use.
    *build_stock* says whether the list's own game folder is built as a game
    copy, as the install is told. Covers every profile (the user picks later),
    so it can name a few archives the chosen one skips, never too few."""
    from .wabbajack_stock_game import game_stock_dir, partial_stock_dirs
    choices = profile_choices(modlist)
    plan = classify_directives(
        modlist, choices or None,
        stock_dir=game_stock_dir(modlist, game) if build_stock else None,
        root_dirs=partial_stock_dirs(modlist, game))
    return plan.archive_hashes()


class ProfileChoiceRequired(ValueError):
    """The modlist ships several MO2 profiles and none was chosen."""


def _norm_to(d) -> "list[str]":
    """``To`` split into path parts, with empty parts dropped (``a\\\\b``,
    ``/a``). An empty part would otherwise make the joined path absolute
    and escape the destination folder."""
    return [p for p in (getattr(d, "to", "") or "").replace("\\", "/").split("/") if p]


def _unsafe(parts: "list[str]") -> bool:
    return any(p in (".", "..") for p in parts)


def profile_choices(modlist: ModList) -> "list[str]":
    """The modlist's MO2 profiles a user can install, sorted. A profile
    folder counts if it has a ``modlist.txt``; when none does, every
    profile folder counts. More than one means the user must choose (e.g.
    Horizon's "Horizon - GOG" and "Horizon - Steam" differ in mods and
    plugins), so :func:`classify_directives` never picks on its own."""
    folders: "dict[str, bool]" = {}
    for d in modlist.directives:
        parts = _norm_to(d)
        if len(parts) >= 3 and parts[0].lower() == "profiles":
            has = folders.get(parts[1], False)
            folders[parts[1]] = has or (len(parts) == 3 and parts[2].lower() == "modlist.txt")
    with_modlist = sorted(n for n, has in folders.items() if has)
    return with_modlist or sorted(folders)


# MO2 keeps timestamped copies like loadorder.txt.2025_12_17_21_16_42 in
# profile folders; they're history, not part of the setup.
_PROFILE_BACKUP_RE = re.compile(r"\.\d{4}_\d{2}_\d{2}_\d{2}_\d{2}_\d{2}$")


def classify_directives(modlist: ModList,
                        profiles: "str | Sequence[str] | None" = None, *,
                        stock_dir: "str | None" = None,
                        root_dirs: "dict[str, str] | None" = None) -> InstallPlan:
    """Split the modlist's directives by where they land (see module doc).
    Wabbajack writes ``To`` with Windows separators; they're normalised.
    ``profiles`` names the MO2 profile(s) to install -- one name, or several
    when the modlist ships variants the user wants side by side (the VtMB
    list "Fashionista - Steam" has 17 that share one pool of 405 mods). It
    may be omitted only when :func:`profile_choices` offers at most one,
    otherwise :class:`ProfileChoiceRequired` is raised. A kept profile
    directive's ``to`` starts with its profile name, so one run can build
    several profiles' files into separate scratch folders.

    ``stock_dir`` names the list's own game folder (see
    ``wabbajack_stock_game.stock_game_dir``) when it is to be built as a game
    copy; its directives then go to ``stock_directives`` instead of
    ``unplaced``. ``root_dirs`` maps more top-level folders holding game-folder
    files (see ``wabbajack_stock_game.partial_stock_dir``) to the name of the
    root-folder mod they become, like ``_MANUAL_ROOT_FOLDERS``."""
    choices = profile_choices(modlist)
    if profiles is None:
        if len(choices) > 1:
            raise ProfileChoiceRequired(
                f"choose one of the modlist's profiles: {', '.join(choices)}")
        wanted = [choices[0]] if choices else []
    else:
        wanted = [profiles] if isinstance(profiles, str) else list(profiles)
        unknown = [p for p in wanted if p not in choices]
        if unknown:
            raise ValueError(f"{unknown[0]!r} isn't one of the modlist's profiles")

    plan = InstallPlan(profile_names=wanted)
    keep = set(wanted)
    stock = stock_dir.lower() if stock_dir else None
    root_folders = {**_MANUAL_ROOT_FOLDERS,
                    **{k.lower(): v for k, v in (root_dirs or {}).items()}}
    for d in modlist.directives:
        parts = _norm_to(d)
        to = "/".join(parts)
        head = parts[0].lower() if parts else ""
        if _unsafe(parts):
            plan.unplaced.append(to)  # never built: it would leave its folder
        elif head == "mods" and len(parts) >= 3:
            plan.mod_directives.append(replace(d, to="/".join(parts[1:])))
        elif (head == "profiles" and len(parts) >= 3 and parts[1] in keep
              and not _PROFILE_BACKUP_RE.search(parts[-1])):
            plan.profile_directives.append(replace(d, to="/".join(parts[1:])))
        elif head == _BSA_TEMP_DIR and len(parts) >= 3:
            plan.bsa_inputs.append(replace(d, to="/".join(parts[1:])))
        elif stock is not None and head == stock and len(parts) >= 2:
            plan.stock_directives.append(replace(d, to="/".join(parts[1:])))
        elif (head in root_folders and len(parts) == 2
              and parts[1].lower() in _PROTON_SUPPLIED):
            plan.unplaced.append(to)
            plan.proton_skipped.append(to)
        elif head in root_folders and len(parts) >= 2:
            name = root_folders[head]
            plan.mod_directives.append(replace(d, to=f"{name}/" + "/".join(parts[1:])))
            if name not in plan.extra_root_mods:
                plan.extra_root_mods.append(name)
        else:
            plan.unplaced.append(to)
    return plan


def _is_separator_folder(name: str) -> bool:
    """True for an MO2 ``mods/<Name>_separator`` folder -- a heading's
    ``meta.ini``, not a mod."""
    return name.lower().endswith("_separator")


def limit_to_profile_mods(plan: InstallPlan, listed: "set[str]") -> "list[str]":
    """Keep only the mods the chosen profile's ``modlist.txt`` lists
    (enabled or disabled), dropping every other ``mods/<Name>`` directive and
    the ``TEMP_BSA_FILES`` inputs that only their archives used -- so their
    archives aren't downloaded either. A list with GOG and Steam profiles
    ships both stores' variants of some mods (Horizon: two Unofficial
    Fallout 4 Patch builds providing the same plugin); only the chosen
    profile's belong in the install. Names match case-insensitively.
    Returns the skipped mod names, sorted, not counting MO2 separator
    folders (``*_separator``): *listed* carries those too (see
    ``_profile_mod_names``) because their ``meta.ini`` holds the separator's
    colour, and an unlisted one belongs to another profile, so neither kind
    is a mod the user asked for and left out."""
    wanted = {n.lower() for n in listed} | {n.lower() for n in plan.extra_root_mods}
    kept, skipped = [], set()
    for d in plan.mod_directives:
        mod = d.to.split("/", 1)[0]
        if mod.lower() in wanted:
            kept.append(d)
        elif not _is_separator_folder(mod):
            # Another profile's separator folder: dropped like its mods, but
            # not reported as skipped, since it isn't a mod.
            skipped.add(mod)
    plan.mod_directives = kept
    temp_ids = {d.temp_id.lower() for d in kept + plan.stock_directives
                if isinstance(d, CreateBSADirective)}
    plan.bsa_inputs = [d for d in plan.bsa_inputs
                       if d.to.split("/", 1)[0].lower() in temp_ids]
    return sorted(skipped)


def apply_root_builder_layout(plan: InstallPlan, *,
                              data_folder: "bool | str" = True) -> "list[str]":
    """Convert MO2 Root Builder mods into Mosaic root-folder mods.

    Root Builder puts files that belong in the game's install folder under
    ``<Mod>/Root/`` (real case, Horizon 1.4.4: F4SE's ``f4se_loader.exe``
    and DLLs, a launcher ``.bat``, a downgrader). Mosaic's equivalent is a
    whole-mod ``rootFolder=true`` flag (deployed verbatim from the game root),
    so in such a mod ``Root/x`` becomes ``x`` and every other file moves
    under ``Data/`` (``meta.ini`` stays put; a path already under ``Data/``
    is kept). Returns the converted mod names, sorted; the caller flags
    them in ``meta.ini``. ``data_folder`` names that folder -- ``True`` is
    ``Data`` -- for a game whose mods deploy into a subfolder of the game
    (Stardew's ``Mods``); ``False`` (games whose mods deploy to the game
    folder itself, like Cyberpunk 2077) means only ``Root/x`` -> ``x`` happens
    and other files stay put."""
    data_dir = "Data" if data_folder is True else (data_folder or "")
    by_mod: "dict[str, list[str]]" = {}
    for d in plan.mod_directives:
        mod, _, rest = d.to.partition("/")
        by_mod.setdefault(mod, []).append(rest)
    root_mods = {mod for mod, rests in by_mod.items()
                 if any(r.split("/", 1)[0].lower() == "root" and "/" in r for r in rests)}
    if not root_mods:
        return []

    def relocate(to: str) -> str:
        mod, _, rest = to.partition("/")
        if mod not in root_mods:
            return to
        head, _, tail = rest.partition("/")
        if head.lower() == "root" and tail:
            return f"{mod}/{tail}"
        if (not data_dir or rest.lower() == "meta.ini"
                or rest.lower().startswith(data_dir.lower() + "/")):
            return to
        return f"{mod}/{data_dir}/{rest}"

    plan.mod_directives = [replace(d, to=relocate(d.to)) for d in plan.mod_directives]
    return sorted(root_mods)


def split_root_builder_mods(plan: InstallPlan, *, overlay_dirs: "set[str]"
                           ) -> "tuple[list[str], list[str], int]":
    """Split Root Builder mods whose ``Root/`` folder holds two destinations.

    Vampire: The Masquerade - Bloodlines is the case this exists for. Its
    Root Builder mods put ``Root/Vampire/x`` -- files that patch the game's
    vanilla data folder -- next to ``Root/Bin/…``, ``Root/Loader.exe`` and
    ReShade payloads, which really do belong in the install root.

    ``overlay_dirs`` is the handler's ``mod_folder_strip_prefixes``: those
    prefixes are its own declaration of "this folder means the game's data",
    so ``Root/<one of them>/x`` folds into the mod as ``x``. Mosaic never
    writes the vanilla folder, and a profile's ``-game`` folder overlays it on
    the engine's search path, so the files still reach the game. Where the mod
    already ships its own ``x`` that copy wins and the overlay one is dropped
    -- what the engine does too, the data folder beating the vanilla folder.
    325 of this modlist's 676 such pairs genuinely differ, so the choice
    matters, and dropping is what keeps the two from racing to the same
    staged path.

    The rest of ``Root/`` moves to a sibling mod ``"<Mod> - Root"``, because
    Mosaic's ``rootFolder`` flag is per mod (``filemap.py`` routes a flagged
    mod's whole tree into the separate game-root namespace, unstripped) and a
    mod cannot be both. Leaving those files in the parent would strand them in
    the ``-game`` folder, where the Loader and ReShade are never read.

    Returns ``(root_mods, parents, dropped)``: the generated root mods, the
    mod each one was split off (same order), and how many overlay files the
    mod's own copy displaced.
    """
    own: "dict[str, set[str]]" = {}
    for d in plan.mod_directives:
        mod, _, rest = d.to.partition("/")
        if rest.split("/", 1)[0].lower() != "root":
            own.setdefault(mod, set()).add(rest.lower())

    overlay = {d.lower() for d in overlay_dirs}
    kept: "list[Directive]" = []
    parent_of: "dict[str, str]" = {}
    dropped = 0
    for d in plan.mod_directives:
        mod, _, rest = d.to.partition("/")
        head, _, tail = rest.partition("/")
        if head.lower() != "root" or not tail:
            kept.append(d)
            continue
        sub, _, inner = tail.partition("/")
        if sub.lower() in overlay and inner:
            if inner.lower() in own.get(mod, ()):
                dropped += 1
                continue
            kept.append(replace(d, to=f"{mod}/{inner}"))
        else:
            root = mod + ROOT_MOD_SUFFIX
            parent_of[root] = mod
            kept.append(replace(d, to=f"{root}/{tail}"))
    plan.mod_directives = kept
    roots = sorted(parent_of)
    return roots, [parent_of[r] for r in roots], dropped


@dataclass
class RootBuilderLayout:
    kind: str                       # "split" | "no_data" | "data"
    converted: "list[str]"          # split: the generated root mods; else the converted mods
    root_parents: "dict[str, str]"  # split only: root mod -> the mod it came from
    folded: int = 0                 # split only: overlay files the mod's own copy replaced


def layout_root_builder_mods(plan: InstallPlan, modlist: ModList, game) -> RootBuilderLayout:
    """Lay the plan's MO2 Root Builder mods out the way Mosaic installs them,
    for the modlist's game. Shared by the install and the install check, which
    must agree on where every file went."""
    target_game = mosaic_game_for(modlist.game_type)
    if target_game in _SPLIT_ROOT_BUILDER_GAMES:
        # Root/ holds two destinations here, so the mods are split in two.
        overlay_dirs = set(getattr(game, "mod_folder_strip_prefixes", None) or ())
        roots, parents, folded = split_root_builder_mods(plan, overlay_dirs=overlay_dirs)
        return RootBuilderLayout("split", roots, dict(zip(roots, parents)), folded)
    _prefix_mo2_data_subdir(plan, target_game)
    data_dir = "" if target_game in _NO_DATA_FOLDER_GAMES else _mod_data_subdir(game)
    if not data_dir:
        # Everything deploys to the game folder already, so these mods need no
        # root-folder flag; only their Root/ files must move up a level.
        return RootBuilderLayout("no_data", apply_root_builder_layout(plan, data_folder=False), {})
    return RootBuilderLayout("data", apply_root_builder_layout(plan, data_folder=data_dir), {})


def _mod_data_subdir(game) -> str:
    """The folder, relative to the game folder, Mosaic deploys this game's
    mods into ("Data" for Bethesda games, "Mods" for Stardew); "" when that is
    the game folder itself or lies outside it (a Documents folder). A Root
    Builder mod's other files go under it. Defaults to "Data"."""
    try:
        data, root = game.get_mod_data_path(), game.get_game_path()
    except Exception:
        return "Data"
    if data is None or root is None:
        return "Data"
    try:
        rel = Path(data).resolve().relative_to(Path(root).resolve())
    except ValueError:
        return ""                       # outside the game folder
    return rel.as_posix() if str(rel) != "." else ""


def _prefix_mo2_data_subdir(plan: InstallPlan, target_game: "str | None") -> None:
    """Move every mod file under the game's ``_MO2_DATA_SUBDIR`` folder, so it
    lands where MO2 would have put it. ``meta.ini`` stays put."""
    sub = _MO2_DATA_SUBDIR.get(target_game or "")
    if not sub:
        return

    def moved(to: str) -> str:
        mod, _, rest = to.partition("/")
        if (mod in plan.extra_root_mods or rest.lower() == "meta.ini"
                or rest.lower().startswith(sub.lower() + "/")):
            return to
        return f"{mod}/{sub}/{rest}"

    plan.mod_directives = [replace(d, to=moved(d.to)) for d in plan.mod_directives]


def _profile_mod_names(plan: InstallPlan, wabbajack_path) -> "set[str] | None":
    """The union of the chosen profiles' ``modlist.txt`` entry names, read
    straight from the ``.wabbajack`` before anything is downloaded. ``None``
    when none of them ships an inline ``modlist.txt`` (nothing to filter by);
    a profile that is missing one simply contributes nothing.

    Separator entries are included on purpose. MO2 keeps a separator's colour
    and nesting in ``mods/<Name>_separator/meta.ini``, so leaving them out of
    the filter drops those directives and the install lands with every
    separator uncoloured -- which is exactly what the first real VtMB run
    produced. They are inline files of a few hundred bytes, so keeping them
    costs no download."""
    entries = [d for d in plan.profile_directives
               if Path(d.to).name.lower() == "modlist.txt"
               and isinstance(d, (InlineFileDirective, RemappedInlineFileDirective))]
    if not entries:
        return None
    names: "set[str]" = set()
    found = False
    with tempfile.TemporaryDirectory() as td:
        for i, entry in enumerate(entries):
            dest = Path(td) / f"modlist{i}.txt"
            if not wabbajack_file.extract_inline_file(wabbajack_path, entry.source_data_id, dest):
                continue
            found = True
            names |= {e.name for e in read_modlist(dest)}
    return names if found else None


_ARCHIVE_MAGICS = (b"BSA\x00", b"BTDX")
REUSING_MOD_FILES = "Reusing installed mod files."


def _already_built(directive: Directive, staging: Path) -> bool:
    """True if a previous run already produced this mod file. Plain files
    must match the directive's size (an interrupted write is shorter); a
    rebuilt BSA/BA2 isn't byte-identical, so it only has to look like one
    (archives are written to a ``.part`` file and renamed, so a file under
    the final name was completed)."""
    dest = staging / directive.to
    try:
        if isinstance(directive, CreateBSADirective):
            if not dest.is_file():
                return False
            with open(dest, "rb") as fh:
                return fh.read(4) in _ARCHIVE_MAGICS
        if isinstance(directive, TransformedTextureDirective):
            return dest.is_file() and texture_matches(dest, directive)
        if isinstance(directive, (FromArchiveDirective, PatchedFromArchiveDirective,
                                  InlineFileDirective)):
            return dest.is_file() and dest.stat().st_size == directive.size
    except OSError:
        pass
    return False


def prebuilt_mod_count(modlist: ModList, staging: Path) -> "tuple[int, int]":
    """``(already_present, total)`` mod folders this modlist would build.

    Cheap on purpose — a directory-existence test per mod, no hashing — so the
    UI can decide whether to offer a resume before an install starts. It
    answers "is there anything here worth reusing", not "is it all intact";
    :func:`drop_built_directives` still checks each file's size, and a resume
    rebuilds whatever doesn't match.
    """
    names: "set[str]" = set()
    for d in modlist.directives:
        parts = _norm_to(d)
        if len(parts) >= 3 and parts[0].lower() == "mods":
            names.add(parts[1])
    if not names or not staging.is_dir():
        return 0, len(names)
    return sum(1 for n in names if (staging / n).is_dir()), len(names)


def drop_built_directives(plan: InstallPlan, staging: Path) -> "list[Directive]":
    """Remove from ``plan`` the mod files (and rebuilt archives) that already
    exist in ``staging`` and return them. The loose files that only fed a
    rebuilt archive are dropped with it: they are never needed again."""
    return _drop_from_plan(plan, [d for d in plan.mod_directives if _already_built(d, staging)])


def _reuse_key(directive: Directive) -> "tuple[int, str] | None":
    if (isinstance(directive, (FromArchiveDirective, PatchedFromArchiveDirective))
            and directive.hash.strip()):
        return directive.size, directive.to.rsplit("/", 1)[-1].casefold()
    return None


def _local_files(sources: Sequence[Path], *, names: "set[str] | None" = None,
                 cancel: "threading.Event | None" = None):
    """Scan each source tree once, without following symlinks inside it."""
    pending = list(dict.fromkeys(Path(source).resolve() for source in sources))
    while pending:
        try:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    if cancel is not None and cancel.is_set():
                        return
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(entry.path)
                            continue
                        name = entry.name.casefold()
                        if names is not None and name not in names:
                            continue
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if S_ISREG(info.st_mode):
                        yield (info.st_size, name), entry.path
        except OSError:
            continue


def _copy_verified_mod_file(source: str, dest: Path, size: int, expected: str,
                            cancel: threading.Event) -> bool:
    from Utils.game_copy import _clone_file

    try:
        before = os.stat(source, follow_symlinks=False)
        if (not S_ISREG(before.st_mode) or before.st_size != size
                or not hashes_match(expected, cached_hash_file(source, persist=False))
                or cancel.is_set()):
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=dest.parent, suffix=".part", delete=False) as fh:
            tmp = Path(fh.name)
        try:
            _clone_file(source, tmp, allow_copy=True)
            after = os.stat(source, follow_symlinks=False)
            if (cancel.is_set() or not os.path.samestat(before, after)
                    or before.st_mtime_ns != after.st_mtime_ns
                    or before.st_ctime_ns != after.st_ctime_ns):
                return False
            tmp.replace(dest)
        finally:
            tmp.unlink(missing_ok=True)
    except OSError:
        return False
    return True


def _reuse_mod_files(missing: "list[tuple[Directive, tuple[int, str]]]", staging: Path,
                     sources: Sequence[Path], cb: WabbajackInstallCallbacks,
                     cancel: threading.Event) -> "list[Directive]":
    if not missing or cancel.is_set():
        return []
    cb.on_status(REUSING_MOD_FILES)
    sizes = {size for _, (size, _) in missing}
    by_size = {size: defaultdict(list) for size in sizes}
    for (size, name), path in _local_files(sources, cancel=cancel):
        if size in by_size:
            by_size[size][name].append(path)

    # Only scan the rest of a size bucket when name matches aren't enough.
    # Remember what that scan finds, so many misses of the same size don't
    # repeatedly walk the same bucket.
    remaining = {}
    by_hash = defaultdict(dict)

    def reuse(size, name, expected, dest):
        def copy(path):
            return not cancel.is_set() and _copy_verified_mod_file(
                path, dest, size, expected, cancel)

        names = by_size[size]
        if any(copy(path) for path in names.get(name, ())):
            return True
        matches = by_hash[size]
        known = matches.get(expected)
        if known is not None:
            if copy(known):
                return True
            matches.pop(expected)
        if size not in remaining:
            remaining[size] = chain.from_iterable(names.values())
        for path in remaining[size]:
            if cancel.is_set():
                break
            try:
                digest = cached_hash_file(path, persist=False).strip()
            except OSError:
                continue
            if hashes_match(expected, digest):
                if copy(path):
                    matches[expected] = path
                    return True
            else:
                matches.setdefault(digest, path)
        return False

    reused = []
    total = len(missing)
    root = staging.resolve()
    cb.on_build_progress(0, total)
    for done, (directive, (size, name)) in enumerate(missing, 1):
        if cancel.is_set():
            break
        dest = root / directive.to
        if (dest.resolve().is_relative_to(root)
                and reuse(size, name, directive.hash.strip(), dest)):
            reused.append(directive)
        if done % 500 == 0 or done == total:
            cb.on_build_progress(done, total)
    return reused


def resume_archives_used(modlist: ModList, game, wabbajack_path, targets: "dict[str, Path]",
                         *, stock_game_dest: "Path | None" = None) -> "set[str]":
    """Estimate a repair or update's archives without hashing candidate files."""
    from .wabbajack_stock_game import game_stock_dir, partial_stock_dirs

    groups: dict[Path, list[str]] = {}
    for mo2, profile_dir in targets.items():
        staging = game.get_mod_staging_path_for_profile(profile_dir).resolve()
        groups.setdefault(staging, []).append(mo2)

    stock_dir = game_stock_dir(modlist, game) if stock_game_dest is not None else None
    root_dirs = partial_stock_dirs(modlist, game)
    plans = []
    keys = set()
    for staging, profiles in groups.items():
        plan = classify_directives(modlist, None if profiles == [""] else profiles,
                                   stock_dir=stock_dir, root_dirs=root_dirs)
        profile_mods = _profile_mod_names(plan, wabbajack_path)
        if profile_mods is not None:
            limit_to_profile_mods(plan, profile_mods)
        layout_root_builder_mods(plan, modlist, game)
        if plan.stock_directives and _stock_game_already_built(stock_game_dest, modlist):
            plan.stock_directives = []
        drop_built_directives(plan, staging)
        reusable = [(d, key) for d in plan.mod_directives if (key := _reuse_key(d)) is not None]
        keys.update(key for _, key in reusable)
        plans.append((plan, reusable))

    found = set()
    if keys:
        names = {name for _, name in keys}
        for key, _ in _local_files(list(groups), names=names):
            if key in keys:
                found.add(key)
                if found == keys:
                    break

    needed: set[str] = set()
    for plan, reusable in plans:
        _drop_from_plan(plan, [d for d, key in reusable if key in found])
        needed.update(plan.archive_hashes())
    return needed


def _stock_game_already_built(dest: "Path | None", modlist: ModList) -> bool:
    from Utils import game_copy as gc

    from .wabbajack_stock_game import copy_label

    existing = gc.read_marker(dest)
    return existing is not None and existing.build == copy_label(modlist)


def drop_kept_mods(plan: InstallPlan, mods: "set[str]") -> "list[Directive]":
    """Remove from ``plan`` every file of ``mods`` (an update keeps them as
    the user has them, see ``wabbajack_update``) and return them."""
    keep = {m.lower() for m in mods}
    return _drop_from_plan(plan, [d for d in plan.mod_directives
                                  if d.to.split("/", 1)[0].lower() in keep])


def _drop_from_plan(plan: InstallPlan, built: "list[Directive]") -> "list[Directive]":
    if not built:
        return []
    gone = {id(d) for d in built}
    plan.mod_directives = [d for d in plan.mod_directives if id(d) not in gone]
    done_temp = {d.temp_id.lower() for d in built if isinstance(d, CreateBSADirective)}
    pending_temp = {d.temp_id.lower() for d in plan.mod_directives + plan.stock_directives
                    if isinstance(d, CreateBSADirective)}
    plan.bsa_inputs = [d for d in plan.bsa_inputs
                       if d.to.split("/", 1)[0].lower() not in done_temp - pending_temp]
    return built


# ---------------------------------------------------------------------------
# Step 2: downloads
# ---------------------------------------------------------------------------


def _verified(path: "Path | None", archive: Archive, *, persist: bool = True,
              on_checking: Callable[[Path], None] | None = None,
              strict: bool = False) -> bool:
    # cached_hash_file: a download already checked on an earlier run isn't
    # read again unless it changed (size or modification time). persist=False
    # for a file outside the download cache (see cached_hash_file).
    # A file removed or made unreadable while it's checked (the cache is
    # shared with other downloads and the user) simply doesn't match.
    # strict: False only for a regular file whose hash was read and differs;
    # anything that stops the check (a stat error, which Path.is_file()
    # would swallow, a missing file, not a regular file) raises OSError.
    try:
        if path is None:
            if strict:
                raise FileNotFoundError("no file")
            return False
        if strict:
            import stat as _stat
            if not _stat.S_ISREG(os.stat(path).st_mode):
                raise IsADirectoryError(f"not a regular file: {path}")
        elif not path.is_file():
            return False
        # strict decides a deletion: never on a remembered hash (a file
        # replaced with the same size and time would keep the old one).
        return hashes_match(archive.hash, cached_hash_file(
            path, persist=persist, on_checking=on_checking, fresh=strict))
    except OSError:
        if strict:      # the caller must tell "unreadable" from "wrong file"
            raise
        return False


def _in_folder(path: Path, folder: Path) -> bool:
    """Whether *path* sits directly in *folder*: the hash cache is only
    written there (the download cache), never in the user's Downloads."""
    try:
        return path.parent.resolve() == Path(folder).resolve()
    except OSError:
        return False


def _download_name(archive: Archive) -> str:
    """The archive's file name with any directory part removed, so a
    crafted ``Name`` can't place the download outside the download folder."""
    name = Path((archive.name or "").replace("\\", "/")).name
    return name if name not in ("", ".", "..") else archive.hash.replace("/", "_")


def _cache_by_size(download_dir: Path) -> "dict[int, list[Path]]":
    """The download cache's files by size, for :func:`_cached`'s fallback.
    Hidden files (the hash cache) and partial downloads are left out."""
    by_size: "dict[int, list[Path]]" = {}
    try:
        with os.scandir(download_dir) as it:
            for entry in it:
                if entry.name.startswith(".") or entry.name.endswith(".part"):
                    continue
                if entry.is_file():
                    by_size.setdefault(entry.stat().st_size, []).append(Path(entry.path))
    except OSError:
        pass
    return by_size


def _cached(archive: Archive, download_dir: Path,
            by_size: "dict[int, list[Path]] | None" = None, *,
            on_checking: Callable[[Path], None] | None = None) -> "Path | None":
    # Deliberately not gated on ``archive.name``: a nameless archive is
    # downloaded under its hash by _download_name, so requiring a name here
    # meant those few never counted as cached and were re-fetched every run.
    # _download_name already sanitises the path, and _verified hashes the
    # file, so the name itself guards nothing.
    candidate = download_dir / _download_name(archive)
    try:
        if (candidate.is_file()
                and (not archive.size or candidate.stat().st_size == archive.size)
                and _verified(candidate, archive, on_checking=on_checking)):
            return candidate
    except OSError:
        pass                # removed between the checks: not cached
    # Where _claim_cache_name files a download whose plain name was taken
    # (<hash>_<name>, <hash>_<n>_<name>, <hash>_<random id>_<name>): found by
    # name, so archives the modlist gives no size for are found too.
    prefix = archive.hash.replace("/", "_")
    try:
        own = sorted(p for p in download_dir.glob(f"{glob.escape(prefix)}_*")
                     if p.name.endswith("_" + candidate.name) and p.is_file())
    except OSError:
        own = []
    for other in own:
        try:
            if ((not archive.size or other.stat().st_size == archive.size)
                    and _verified(other, archive, on_checking=on_checking)):
                return other
        except OSError:
            continue        # gone (or unreadable) since the listing
    # The same archive under another name: Mosaic's own Nexus downloads are
    # named "<name> <mod id> <version> <date> <key>" (Fashionista: the 2 GB
    # "NPCs Improved 165 27 2026-06-18T03-22Z kxJn5Xgp.rar" the list calls
    # NPCs_Improved_27_kxJn5Xgp.rar). *by_size* (:func:`_cache_by_size`)
    # gives the files of the right size; the hash decides. Game files are
    # read from the game folder, never the cache.
    if by_size is None or not archive.size or isinstance(archive.state, GameFileSourceState):
        return None
    for other in by_size.get(int(archive.size), ()):
        if other.name != candidate.name and _verified(other, archive, on_checking=on_checking):
            return other
    return None


def _adopt_into_cache(path: Path, archive: Archive, download_dir: Path, log) -> Path:
    """Move an already-verified manual download into the game's download
    cache and return its new path (or the original, if it can't be moved).

    A browser download lands in the user's Downloads folder, where nothing
    keeps it: the next run has to re-hash every candidate there to find it
    again (slow -- a modlist can need 77 of them), and emptying Downloads
    loses archives the modlist still needs. Moving it under the name
    :func:`_download_name` expects means :func:`_cached` finds it directly on
    the next run, with no hashing at all.

    The caller must have verified *path* against ``archive`` first: only a
    complete, hash-matching file is moved, so a half-finished download is
    never taken out of the user's Downloads folder.
    """
    try:
        if path.parent.resolve() == download_dir.resolve():
            return path                      # already cached
    except OSError:
        return path
    dest = download_dir / _download_name(archive)
    try:
        download_dir.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            # Something already holds the name. If it is this archive the
            # cache is fine as it stands; if not, keep both rather than
            # overwriting a file another archive may be using.
            if _verified(dest, archive):
                log(f"Wabbajack: {dest.name} is already in the download cache")
                return dest
            dest = download_dir / f"{archive.hash.replace('/', '_')}_{dest.name}"
        shutil.move(str(path), str(dest))
    except OSError as exc:
        # Never fail an install over this: the verified original still works.
        log(f"Wabbajack: couldn't move {path.name} into the download cache ({exc}); "
            "using it where it is")
        return path
    if not dest.is_file() or (archive.size and dest.stat().st_size != archive.size):
        log(f"Wabbajack: {path.name} didn't survive the move into the download cache; "
            "using it where it is")
        return path if path.is_file() else dest
    log(f"Wabbajack: moved {dest.name} into the download cache")
    carry_hash(path, dest)     # its hash was just checked: don't read it again
    return dest


@dataclass
class DownloadStatus:
    """What an install of a modlist still has to download (see
    :func:`download_status`)."""
    archives: int = 0        # archives the install reads
    game_files: int = 0      # of those, copied from the game's own files
    cached: int = 0          # already in the download cache
    cached_bytes: int = 0
    to_fetch: int = 0        # still to download
    to_fetch_bytes: int = 0


def download_status(modlist: ModList, used: "set[str] | None",
                    cache_dir: "str | Path | None") -> DownloadStatus:
    """Count the archives an install reads (*used*, see :func:`archives_used`;
    None = every archive in the list): those copied from the game's own files,
    those already in *cache_dir* and those still to download. An archive
    counts as downloaded when the cache holds a file of the right size under
    the name the install stores it as (:func:`_download_name`) or, like
    :func:`_cached`'s fallback, under another name; the install still checks
    its hash. One directory listing, no hashing, so it
    is cheap enough for a screen that opens."""
    sizes: "dict[str, int]" = {}
    if cache_dir:
        try:
            with os.scandir(cache_dir) as it:
                for entry in it:
                    if entry.is_file():
                        sizes[entry.name] = entry.stat().st_size
        except OSError:
            pass
    other_sizes = {n for name, n in sizes.items()
                   if not name.startswith(".") and not name.endswith(".part")}
    status = DownloadStatus()
    for a in modlist.archives:
        if used is not None and a.hash not in used:
            continue
        status.archives += 1
        if isinstance(a.state, GameFileSourceState):
            status.game_files += 1
        elif a.size and (sizes.get(_download_name(a)) == a.size
                         or a.size in other_sizes):
            # The second test mirrors _cached's fallback: the same archive
            # under another name (the install checks the hash).
            status.cached += 1
            status.cached_bytes += a.size
        else:
            status.to_fetch += 1
            status.to_fetch_bytes += a.size or 0
    return status


def tidy_download_folders(modlist: ModList, download_dir: Path,
                          folders: "list[Path]", log, *,
                          cancel: "threading.Event | None" = None) -> int:
    """Move the list's manual archives out of the user's download folders
    into the download cache; returns how many files it handled.

    Downloads is a temporary place Mosaic watches; a finished download
    belongs in the cache. The install already moves the archives it reads as
    it finds them (:func:`_adopt_into_cache`). This catches the rest: a
    second copy of an archive the cache already holds (downloaded again when
    the preflight missed the cached one), and archives the install doesn't
    read (the preflight used to ask for the overhaul installers Fashionista
    keeps beside its mods). Only a file whose size and hash match one of the
    list's manual archives is touched: a byte-identical copy of the cached
    file is deleted, anything else is moved in."""
    wanted: "dict[int, list[Archive]]" = {}
    for a in modlist.archives:
        if isinstance(a.state, ManualState) and a.hash and a.size:
            wanted.setdefault(int(a.size), []).append(a)
    if not wanted:
        return 0
    try:
        cache_key = Path(download_dir).resolve()
    except OSError:
        return 0
    handled = 0
    for folder in folders:
        try:
            if Path(folder).resolve() == cache_key:
                continue
            entries = sorted(Path(folder).iterdir())
        except OSError:
            continue
        for path in entries:
            if cancel is not None and cancel.is_set():
                return handled
            if path.name.startswith(".") or path.name.endswith(".part"):
                continue
            try:
                if not path.is_file():
                    continue
                candidates = wanted.get(path.stat().st_size)
                if not candidates:
                    continue
                digest = cached_hash_file(path, persist=False)
            except OSError:
                continue
            archive = next((a for a in candidates if hashes_match(a.hash, digest)), None)
            if archive is None:
                continue
            dest = Path(download_dir) / _download_name(archive)
            if dest.is_file() and _verified(dest, archive):
                try:
                    path.unlink()
                except OSError as exc:
                    log(f"Wabbajack: couldn't remove {path} ({exc}); the download "
                        "cache already has the same file")
                    continue
                log(f"Wabbajack: removed {path}: the download cache already has "
                    "the same file")
            else:
                _adopt_into_cache(path, archive, Path(download_dir), log)
            handled += 1
        # Earlier versions kept a hash cache in the download folders too; its
        # hashes were used above, and Mosaic no longer writes one there.
        stale = Path(folder) / HASH_CACHE_NAME
        if stale.is_file():
            try:
                stale.unlink()
                log(f"Wabbajack: removed Mosaic's old {stale}")
            except OSError:
                pass
    return handled


def _download_automatic(archive: Archive, download_dir: Path, *, nexus_downloader,
                        game_root, originals=None, cb: WabbajackInstallCallbacks,
                        cancel: threading.Event) -> "tuple[Path | None, str]":
    """``(verified path, "")`` or ``(None, why)``. Never asks the user
    anything except the LoversLab login (one retry after a successful one)."""
    def progress(cur, total):
        cb.on_download_progress(archive.hash, cur, total or archive.size)

    state = archive.state
    if isinstance(state, GameFileSourceState):
        # Used in place and already hash-checked; never unlinked below.
        result = fetch_game_file(state, game_root, archive.hash, originals)
        return (result.file_path, "") if result.success else (None, result.error)
    if isinstance(state, NexusState):
        if nexus_downloader is None:
            return None, "not logged in to Nexus Mods"
        def fetch():
            return download_nexus(state, nexus_downloader, download_dir,
                                  progress_cb=progress, cancel=cancel,
                                  log=cb.on_log)
    else:
        fn = resolve_downloader(state)
        if fn is None:
            return None, "no automatic download for this source"
        # Downloaded beside the cached name and checked there: only a file
        # with the modlist's hash may replace a cached archive of that name.
        dest = download_dir / _download_name(archive)
        # One staging name per attempt: two workers fetching archives with the
        # same file name must not write over each other's checked download.
        import uuid
        staged = dest.with_name(f"{dest.name}.{uuid.uuid4().hex[:12]}{STAGED_SUFFIX}")

        def fetch():
            return fn(state, staged, progress_cb=progress, cancel=cancel)

    result = fetch()
    if (not result.success and result.needs_auth and not cancel.is_set()
            and cb.request_loverslab_login is not None and cb.request_loverslab_login()):
        result = fetch()
    if not result.success:
        return None, result.error
    # A staged download's random name isn't kept in the folder's hash file;
    # the hash carries over to the name it is filed under.
    try:
        matches = _verified(result.file_path, archive,
                            persist=isinstance(state, NexusState), strict=True)
    except OSError as exc:
        # Couldn't read it to check: no evidence it's the wrong file, so a
        # Nexus download (already filed in the cache) is kept. Only our own
        # staging copy goes.
        if not isinstance(state, NexusState):
            _discard(staged, cb.on_log)
        return None, f"couldn't read the download to check its hash: {exc}"
    if not matches:
        from Utils.cache_journal import changing
        try:
            with changing(result.file_path, "removed",
                          f"Wabbajack: download of {archive.name} doesn't match the "
                          f"modlist's hash"):
                result.file_path.unlink(missing_ok=True)
        except OSError as exc:
            cb.on_log(f"Wabbajack: couldn't remove the mismatching download "
                      f"{result.file_path.name}: {exc}")
        return None, "downloaded file doesn't match the modlist's hash"
    if isinstance(state, NexusState):
        return result.file_path, ""
    try:
        return _claim_cache_name(staged, dest, archive, cb.on_log), ""
    except OSError as exc:
        _discard(staged, cb.on_log)
        return None, f"couldn't put the download in the download cache: {exc}"


def _discard(staged: Path, log) -> None:
    """Remove a staging copy (never a cached archive); a failure is logged,
    not raised, so the archive is still reported and offered manually."""
    try:
        staged.unlink(missing_ok=True)
    except OSError as exc:
        log(f"Wabbajack: couldn't remove the temporary download {staged.name}: {exc}")


class _NoAtomicClaim(Exception):
    """No way here to claim a file name without risking a replace."""


def _rename_noreplace(src: Path, dst: Path) -> "bool | None":
    """Rename *src* to *dst* atomically unless *dst* exists: True if moved,
    False if *dst* exists, None if the system or filesystem can't do it."""
    import ctypes
    import ctypes.util
    import errno
    try:
        libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)
        renameat2 = libc.renameat2
    except (OSError, AttributeError):
        return None
    at_fdcwd, rename_noreplace = -100, 1
    if renameat2(at_fdcwd, os.fsencode(src), at_fdcwd, os.fsencode(dst),
                 rename_noreplace) == 0:
        return True
    err = ctypes.get_errno()
    if err == errno.EEXIST:
        return False
    if err in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP):
        return None
    raise OSError(err, os.strerror(err), str(dst))


def _claim_cache_name(staged: Path, dest: Path, archive: Archive, log) -> Path:
    """Put the checked download *staged* into the cache without replacing
    anything there: under *dest* if that name is free (claimed atomically,
    so two workers can't both take it), else under ``<hash>_<name>``, as
    :func:`_adopt_into_cache` does. A file already holding the name may be
    another archive of the list with the same file name; :func:`_cached`
    still finds this one by size and hash. Every claim is atomic and never
    replaces a file: a taken slot that isn't this archive moves on to the
    next name (``<hash>_2_<name>``, ...)."""
    from .wabbajack_hash import carry_hash

    def claim(target: Path) -> bool:
        """Move *staged* to *target* if no file holds that name."""
        try:
            os.link(staged, target)                     # fails if it exists
        except FileExistsError:
            return False
        except OSError:
            # No hard links here (some filesystems): an atomic rename that
            # refuses to replace (Linux renameat2 RENAME_NOREPLACE).
            moved = _rename_noreplace(staged, target)
            if moved is None:
                raise _NoAtomicClaim
            if not moved:
                return False
            carry_hash(staged, target)
            return True
        carry_hash(staged, target)
        staged.unlink(missing_ok=True)
        return True

    prefix = archive.hash.replace("/", "_")
    slots = [dest, dest.with_name(f"{prefix}_{dest.name}")]
    slots += [dest.with_name(f"{prefix}_{n}_{dest.name}") for n in range(2, 100)]
    for i, target in enumerate(slots):
        try:
            claimed = claim(target)
        except _NoAtomicClaim:
            # Neither hard links nor a no-replace rename here: no name anyone
            # else might write can be claimed safely, so file it under a name
            # only this download can have (a random id). _cached still finds
            # it by size and hash.
            import uuid
            unique = dest.with_name(f"{prefix}_{uuid.uuid4().hex[:12]}_{dest.name}")
            os.replace(staged, unique)
            carry_hash(staged, unique)
            log(f"Wabbajack: keeping this download as {unique.name} (this filesystem "
                f"can't claim {dest.name} without risking another download)")
            return unique
        if claimed:
            if i:
                log(f"Wabbajack: {dest.name} in the download cache is a different file; "
                    f"keeping this download as {target.name}")
            return target
        if _verified(target, archive):
            staged.unlink(missing_ok=True)   # an identical copy got there first
            return target
    staged.unlink(missing_ok=True)
    raise OSError(f"no free name for {dest.name} in the download cache")


def _download_all(archives: "list[Archive]", download_dir: Path, *, nexus_downloader,
                  game_root, originals=None, max_workers: int, cb: WabbajackInstallCallbacks, cancel: threading.Event,
                  report: WabbajackInstallReport,
                  manual_folders: "list[Path] | None" = None,
                  pre_resolved: "dict[str, Path] | None" = None) -> "dict[str, Path]":
    have: "dict[str, Path]" = {}
    need_manual: "list[tuple[Archive, str]]" = []
    lock = threading.Lock()
    by_size = _cache_by_size(download_dir)   # for archives cached under another name

    def work(archive: Archive) -> None:
        if cancel.is_set():
            return
        # Reported for cache hits too, so progress counts every archive.
        cb.on_download_start(archive.hash, archive.name, archive.size)
        path = _cached(archive, download_dir, by_size)
        why = ""
        if path is None:
            path, why = _download_automatic(
                archive, download_dir, nexus_downloader=nexus_downloader,
                game_root=game_root, originals=originals, cb=cb, cancel=cancel)
        cb.on_download_finish(archive.hash, path is not None)
        with lock:
            if path is not None:
                have[archive.hash] = path
            elif not cancel.is_set():
                need_manual.append((archive, why))

    run_smallest_first(order_by_size(archives, size_key=lambda a: a.size),
                       work, max_workers, stop=cancel)

    # A file from the user's own game install can't be downloaded: if it's
    # missing or a different version there's nothing to ask for (real case:
    # 35 prompts for 1.11.221 game files on another game version).
    game_files = [(a, why) for a, why in need_manual if isinstance(a.state, GameFileSourceState)]
    for archive, why in game_files:
        report.failed_archives.append((archive.name, why))
    if game_files:
        cb.on_log(f"Wabbajack: {len(game_files)} file(s) from your game folder don't match "
                  "the modlist; it needs a different game version")
    need_manual = [(a, why) for a, why in need_manual
                   if not isinstance(a.state, GameFileSourceState)]

    # Files the user already downloaded in their browser (a LoversLab or
    # MediaFire page, say) are picked up from their download folders first.
    if need_manual:
        from .manual_downloads import download_folders, find_downloaded
        folders = download_folders() if manual_folders is None else manual_folders
        known = pre_resolved or {}
        still: "list[tuple[Archive, str]]" = []
        for archive, why in need_manual:
            if cancel.is_set():
                still.append((archive, why))
                continue
            # The preflight queue already located and hashed this one, so take
            # its answer instead of re-hashing every candidate in the download
            # folders -- but re-verify, since the file may have been moved or
            # replaced between preflight and here.
            found = known.get(archive.hash)
            if found is not None:
                found = Path(found)
                found = found if _verified(
                    found, archive, persist=_in_folder(found, download_dir)) else None
            if found is None:
                found = find_downloaded(archive, folders)
            if found is not None:
                cb.on_log(f"Wabbajack: using {found} for {archive.name} (found in your downloads)")
                have[archive.hash] = _adopt_into_cache(found, archive, download_dir, cb.on_log)
                # work() already reported this one as finished-unsuccessfully,
                # since it has no automatic downloader. Report the real outcome
                # so its bytes reach the progress total; the overlay counts
                # archives per hash, so this doesn't double-count the archive.
                cb.on_download_start(archive.hash, archive.name, archive.size)
                cb.on_download_finish(archive.hash, True)
            else:
                still.append((archive, why))
        need_manual = still

    # Manual fallbacks run one at a time: each one blocks on the user.
    for archive, why in need_manual:
        if cancel.is_set():
            break
        path = None
        if cb.request_manual_download is not None:
            cb.on_log(f"Wabbajack: {archive.name} needs a manual download ({why})")
            path = cb.request_manual_download(archive, why)
        if path is not None and _verified(
                Path(path), archive, persist=_in_folder(Path(path), download_dir)):
            have[archive.hash] = _adopt_into_cache(
                Path(path), archive, download_dir, cb.on_log)
            # As above: re-report so a hand-downloaded archive's bytes count.
            cb.on_download_start(archive.hash, archive.name, archive.size)
            cb.on_download_finish(archive.hash, True)
        else:
            report.failed_archives.append(
                (archive.name, why if path is None else
                 "the chosen file doesn't match the modlist's hash"))
    return have


# ---------------------------------------------------------------------------
# Steps 4-5: profile + provenance
# ---------------------------------------------------------------------------


def _install_workers_setting() -> str:
    """Settings > Extraction > Install workers: "auto", "light" or a count."""
    try:
        from Utils.ui_config import load_extraction_settings
        return str(load_extraction_settings().get("install_workers", "auto"))
    except Exception:
        return "auto"


def _run_batches(batches, work, controller, index, cancel, cb, log, *,
                 may_start=None) -> None:
    """Run ``work(root, batch)`` for every batch, at most ``controller.limit``
    at a time, re-reading the limit as the build goes. Memory and disk are
    checked before each start; ``may_start(root, batch, force)`` can hold
    the next batch back while others run (``force`` when none is running: it
    then starts whatever the answer). A worker that raises
    stops new batches and re-raises once the running ones have finished."""
    from collections import deque
    from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

    pending = deque(batches)
    running: set = set()
    shown = None
    with ThreadPoolExecutor(max_workers=controller.max_limit,
                            thread_name_prefix="wabbajack-build") as pool:
        try:
            while pending or running:
                if (controller.limit, controller.reason) != shown:
                    shown = (controller.limit, controller.reason)
                    log(f"Wabbajack: building {controller.limit} archive(s) at once "
                        f"({controller.reason})")
                    cb.on_workers(controller.limit, controller.reason)
                while pending and not cancel.is_set():
                    controller.guard_now()
                    if len(running) >= controller.limit:
                        break
                    root, batch = pending[0]
                    if may_start is not None and not may_start(root, batch, not running):
                        break
                    pending.popleft()
                    running.add(pool.submit(work, root, batch))
                index.concurrency = max(1, controller.limit)
                if not running:
                    break
                finished, _ = wait(running, timeout=1.0, return_when=FIRST_COMPLETED)
                for f in finished:
                    running.discard(f)
                    f.result()
                controller.tick()
        except BaseException:
            pending.clear()
            raise


# Memory one archive build holds per byte of its biggest input file. Measured
# on an incompressible file (2026-12-22): 3.2x for zlib (the file, plus the
# compressor's output blocks and their joined copy), 3.0x for LZ4 (a
# worst-case buffer, then the shrunk result); Starfield's raw LZ4 blocks can't
# be streamed to get under that. test_pack_memory_factor_covers_every_writer
# keeps the writers inside this. On top of that, whatever the file sizes: the
# compressor's state (0.5 MB measured) and the archive's tables, which grow
# with its file count (2.1 KB a file measured for a BSA's folder and name
# tables, 0.5 KB for a BA2) and, in a texture BA2, with its mip chunks (265
# bytes a chunk measured) -- test_pack_memory_covers_many_small_files and
# test_pack_memory_covers_texture_chunks.
_PACK_MEMORY_FACTOR = 4
_PACK_MEMORY_FIXED = 1 << 20
_PACK_MEMORY_PER_FILE = 4 << 10
_PACK_MEMORY_PER_CHUNK = 512


def _pack_memory(largest: int, files: int, chunks: int = 0) -> int:
    """Memory to reserve for building one archive."""
    return (_PACK_MEMORY_FACTOR * largest + _PACK_MEMORY_FIXED
            + _PACK_MEMORY_PER_FILE * files + _PACK_MEMORY_PER_CHUNK * chunks)


def _pack_archives(packing, build_one, controller, index, cancel, cb, log,
                   bsa_root=None) -> None:
    """Pack the mod archives through :func:`_run_batches`, biggest first, and
    report how many are done and which are being built. An archive starts
    only when the drive has room for it and memory for its biggest file next
    to those already being built (one always runs)."""
    from .wabbajack_bsa import input_sizes
    lock = threading.Lock()
    building: "dict[int, str]" = {}     # start order -> name
    done = [0]
    started = [0]
    total = len(packing)

    def report() -> None:
        names = "\n".join(building[k] for k in sorted(building))
        cb.on_packing(done[0], total, names)

    def pack(_root: str, batch: list) -> None:
        for directive, dest_root in batch:
            if cancel.is_set():
                return
            with lock:
                key = started[0] = started[0] + 1
                building[key] = Path(directive.to).name
                report()
            try:
                build_one(directive, dest_root)
            finally:
                with lock:
                    building.pop(key, None)
                    done[0] += 1
                    report()

    def size(directive) -> int:
        # Scheduling only: never let an odd value stop the packing.
        try:
            return max(0, int(getattr(directive, "size", 0) or 0))
        except (TypeError, ValueError):
            return 0

    in_flight: "dict[int, tuple[int, int]]" = {}   # id(directive) -> (disk, memory)

    def may_start(_root: str, batch: list, force: bool) -> bool:
        # Counted here, as it is let through, so the next check already sees
        # it -- before its build has written or allocated anything.
        directive = batch[0][0]
        disk = size(directive)
        memory = (_pack_memory(*input_sizes(directive, bsa_root))
                  if bsa_root is not None else 0)
        disk_room, memory_room = controller.disk_room(), controller.memory_room()
        with lock:
            if not force:
                if disk_room is not None and disk_room < sum(d for d, _ in in_flight.values()) + disk:
                    return False
                if memory_room < sum(m for _, m in in_flight.values()) + memory:
                    return False
            in_flight[id(directive)] = (disk, memory)
        return True

    def tracked(root: str, batch: list) -> None:
        try:
            pack(root, batch)
        finally:
            with lock:
                in_flight.pop(id(batch[0][0]), None)

    # The files phase found its count on other work; the biggest archives
    # come first here, so start low again and let Auto climb.
    controller.restart()
    jobs = sorted(packing, key=lambda job: -size(job[0]))
    _run_batches([("", [job]) for job in jobs], tracked, controller, index, cancel, cb, log,
                 may_start=may_start)


def _packing_kinds(packing) -> str:
    """'BSA', 'BA2' or 'BSA/BA2': which archive formats the last phase packs."""
    kinds = sorted({Path(d.to).suffix.lstrip(".").upper() or "BSA" for d, _ in packing})
    return "/".join(kinds)


def _root_archive(directive) -> str:
    """The downloaded archive a directive reads from, or "" for one that
    reads none (inline files, archives being packed)."""
    chain = getattr(directive, "archive_hash_path", None)
    return chain[0] if chain else ""


def curated_profile_entries(curated: Path, built_mods: set[str],
                            root_parents: dict[str, str],
                            enabled_extra: set[str]) -> list[ModEntry]:
    """Make Mosaic's curator rows from the MO2 list and the built mod names."""
    entries: "list[ModEntry]" = []
    has_curated = curated.is_file()
    if has_curated:
        # MO2 files a separator *after* the mods it heads; Mosaic puts it
        # before them. Copying the curated list verbatim shifts every group
        # one heading down, so re-anchor before anything else touches it.
        entries = [e for e in mo2_to_natural_order(read_modlist(curated))
                   if e.is_separator or e.name in built_mods]
    # A mod split by split_root_builder_mods isn't in the curated modlist, so
    # it goes straight below its parent and inherits the parent's state --
    # the two halves are one mod and must be enabled or disabled together.
    children: "dict[str, list[str]]" = {}
    for child, parent in root_parents.items():
        if child in built_mods:
            children.setdefault(parent, []).append(child)
    if children:
        placed: "list[ModEntry]" = []
        for e in entries:
            placed.append(e)
            for child in sorted(children.pop(e.name, ())):
                placed.append(ModEntry(name=child, enabled=e.enabled, locked=e.locked))
        entries = placed
    listed = {e.name for e in entries}
    # Without a curated modlist every built mod is part of the setup; with
    # one, a built mod it doesn't list (not expected after
    # limit_to_profile_mods) is added disabled, as MO2 would show it.
    entries += [ModEntry(name=n,
                         enabled=(not has_curated or root_parents.get(n, n) in enabled_extra),
                         locked=False)
                for n in sorted(built_mods - listed)]
    return entries


def _write_profile(profile_dir: Path, scratch: Path, built_mods: "set[str]",
                   report: WabbajackInstallReport, log,
                   root_parents: "dict[str, str] | None" = None,
                   staging: "Path | None" = None,
                   ini_targets: "list[str] | None" = None,
                   ini_subdir: "str | None" = None,
                   enabled_extra: "set[str] | None" = None,
                   kept: "list | None" = None,
                   choices: "ModChoices | None" = None,
                   version: "str | None" = None
                   ) -> tuple[dict[str, str], list[ModEntry]]:
    from .wabbajack_update import (
        merge_kept_entries,
        merge_mod_choices,
        record_list_modlist,
    )

    entries = curated_profile_entries(scratch / "modlist.txt", built_mods,
                                      root_parents or {}, enabled_extra or set())
    baseline = entries
    unbuilt: "list" = []
    if choices is not None:
        # A list mod this run couldn't build is missing from ``entries``. Its
        # old curator row stays in the baseline and the user's row stays in
        # modlist.txt (where it was), so a retry that builds it still tells
        # the user's choice from the list's.
        from .wabbajack_update import WABBAJACK_LIST_MODLIST
        have = {e.name.lower() for e in entries}
        listed = {e.name.lower() for e in read_modlist(scratch / "modlist.txt")
                  if not e.is_separator}
        parents = root_parents or {}

        def missed(e: ModEntry) -> bool:
            return (not e.is_separator and e.name.lower() not in have
                    and (e.name.lower() in listed
                         or parents.get(e.name, "").lower() in listed))
        baseline = entries + [e for e in read_modlist(profile_dir / WABBAJACK_LIST_MODLIST)
                              if missed(e)]
        own = {k[0].name.lower() for k in kept or ()}
        prev = None
        for e in read_modlist(profile_dir / "modlist.txt"):
            if missed(e) and e.name.lower() not in own:
                unbuilt.append((e, prev))
            prev = e.name
    from Utils.profile.profile_state import read_wabbajack_modlist_info

    from .wabbajack_update import WABBAJACK_LIST_MODLIST, _has_list_modlist
    info = read_wabbajack_modlist_info(profile_dir) or {}
    # Only a baseline bound to this install (its recorded hash) counts: a
    # stale one would make a separator the curator dropped look like the user's.
    old_rows = (read_modlist(profile_dir / WABBAJACK_LIST_MODLIST)
                if _has_list_modlist(profile_dir, info) else [])
    same_version = version is not None and info.get("version") == version
    # kept is None only on a fresh install; [] is an Update or Repair of a
    # profile without mods of the user's own. Without the old baseline an
    # Update can't tell the user's separators from ones the new version
    # dropped, so then only a Repair (same version: every curator separator
    # is in this run's rows) puts them back.
    if (choices is not None or kept is not None) and (old_rows or same_version):
        # Separators the user made go back too (their own mods hang under
        # them): rows in modlist.txt the list never had, as the old baseline
        # (when there is one) and this run's rows both say.
        curator = {e.name.lower() for e in entries}
        curator |= {e.name.lower() for e in old_rows}
        placed = {k[0].name.lower() for k in [*(kept or ()), *unbuilt]}
        prev = None
        for e in read_modlist(profile_dir / "modlist.txt"):
            if (e.is_separator and e.name.lower() not in curator
                    and e.name.lower() not in placed):
                unbuilt.append((e, prev))
            prev = e.name
    provenance = record_list_modlist(profile_dir, baseline)
    kept_choices = []
    if choices is not None:
        entries, kept_choices = merge_mod_choices(entries, choices, root_parents or {})
    if kept or unbuilt:
        # The profile's own mods, and list mods this run couldn't build, go
        # back where they were.
        # One pass in modlist.txt's order: a row whose neighbour above is
        # put back later would otherwise drop to the bottom.
        order = {e.name.lower(): i for i, e in
                 enumerate(read_modlist(profile_dir / "modlist.txt"))}
        back = sorted([*(kept or ()), *unbuilt],
                      key=lambda k: order.get(k[0].name.lower(), len(order)))
        entries = merge_kept_entries(entries, back)
    write_modlist(profile_dir / "modlist.txt", entries)

    # MO2 keeps a separator's colour in mods/<Name>_separator/meta.ini, which
    # reaches staging like any other mod directive (3 path parts). Mosaic keeps
    # colour in profile_state instead, so without this the imported list is
    # uncoloured and the curator's grouping is invisible.
    if staging is not None:
        try:
            colors = scan_separator_colors(staging)
        except Exception as exc:                       # never fail an install over cosmetics
            log(f"Wabbajack: could not read separator colours: {exc}")
            colors = {}
        if colors:
            merged = dict(read_separator_colors(profile_dir))
            merged.update(colors)
            write_separator_colors(profile_dir, merged)
            log(f"Wabbajack: imported {len(colors)} separator colour(s)")
        # Mosaic has no nesting, so this is stored and not shown: it exists so
        # that writing the profile back out doesn't flatten the curator's
        # grouping. Same reasoning as the colours -- never fail over it.
        try:
            nesting = scan_separator_nesting(staging)
        except Exception as exc:
            log(f"Wabbajack: could not read separator nesting: {exc}")
            nesting = {}
        if nesting:
            write_separator_nesting(profile_dir, nesting)
            log(f"Wabbajack: kept nesting for {len(nesting)} separator(s)")

    for name in _LOAD_ORDER_FILES:
        src = scratch / name
        if src.is_file():
            shutil.copyfile(src, profile_dir / name)
            invalidate_plugins_cache(profile_dir / name)

    if ini_targets and ini_subdir:
        applied = _apply_profile_inis(scratch, profile_dir / ini_subdir, ini_targets, log)
        if applied:
            from Utils.profile.profile_state import merge_profile_settings
            merge_profile_settings(profile_dir, {"profile_ini_files": True})
            for name in applied:
                if name not in report.applied_profile_inis:
                    report.applied_profile_inis.append(name)

    held = [p for p in scratch.rglob("*") if p.is_file()
            and p.relative_to(scratch).as_posix().lower() not in ("modlist.txt", *_LOAD_ORDER_FILES)]
    if held:
        dest = profile_dir / PROFILE_FILES_DIR
        for p in held:
            rel = p.relative_to(scratch)
            (dest / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(p), str(dest / rel))
            report.held_profile_files.append(rel.as_posix())
        log(f"Wabbajack: kept {len(held)} profile file(s) in {dest} (not applied)")
    return provenance, kept_choices


def _profile_ini_targets(game) -> "tuple[list[str] | None, str | None]":
    """The game's own INI names and the profile subfolder they go in, for a
    game that keeps per-profile INIs; (None, None) otherwise."""
    subdir = getattr(game, "_PROFILE_INI_SUBDIR", None)
    if not subdir or not hasattr(game, "set_profile_ini_files"):
        return None, None
    from Utils.collections.collection_ini_tweaks import GAME_INI_TARGETS
    targets = GAME_INI_TARGETS.get(getattr(game, "name", "") or "")
    return (list(targets), subdir) if targets else (None, None)


def _apply_profile_inis(scratch: Path, ini_dir: Path, targets: "list[str]",
                        log) -> "list[str]":
    """Move the game's own INIs from an MO2 profile into the profile's
    ``ini files`` folder, named as the game names them (MO2 lower-cases them;
    the deploy step links them into My Games by name). ``__MO_Saves`` is set
    back to the game's ``Saves\\``. Returns the names applied."""
    from Games.Bethesda.bethesda_ini import mark_installed_inis

    wanted = {t.lower(): t for t in targets}
    applied: "list[str]" = []
    for src in sorted(scratch.iterdir()):
        name = wanted.get(src.name.lower())
        if name is None or not src.is_file():
            continue
        # latin-1 maps every byte, so the file comes back byte for byte
        text = src.read_bytes().decode("latin-1")
        text, fixed = _MO2_SAVE_PATH.subn(lambda m: f"{m.group(1)}Saves\\{m.group(2)}", text)
        ini_dir.mkdir(parents=True, exist_ok=True)
        (ini_dir / name).write_bytes(text.encode("latin-1"))
        src.unlink()
        applied.append(name)
        if fixed:
            log(f"Wabbajack: {name}: save folder set back from MO2's __MO_Saves to Saves")
    if applied:
        mark_installed_inis(ini_dir, applied)
        log(f"Wabbajack: applied the modlist's {', '.join(applied)} as the profile's own INIs")
    return applied


def _stamp_mod_meta(mod_dir: Path, modlist: ModList, *, root_folder: bool = False) -> None:
    """Record the modlist in ``meta.ini``; ``root_folder`` also sets MO2's
    ``[General] rootFolder=true`` (read by ``Nexus.nexus_meta``), which
    deploys the mod from the game root."""
    meta = mod_dir / "meta.ini"
    cp = configparser.ConfigParser(interpolation=None, strict=False)
    cp.optionxform = str  # MO2 keys are case-sensitive
    # MO2 can leave a meta.ini that isn't UTF-8; read and write it back in
    # its own encoding rather than skip it (a Root mod needs rootFolder set).
    encoding = "utf-8"
    if meta.is_file():
        try:
            meta.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            encoding = "latin-1"
        try:
            cp.read(meta, encoding=encoding)
        except configparser.Error:
            return  # don't clobber a meta.ini we can't parse
    if not cp.has_section("Wabbajack"):
        cp.add_section("Wabbajack")
    # Mosaic's Nexus meta writer lowercases every key (modlistversion); drop
    # those copies so the file doesn't end up with the key twice. (remove_option
    # leaves a [DEFAULT] key alone instead of raising.)
    for key in [k for k in cp.options("Wabbajack") if k.lower() in ("modlist", "modlistversion")]:
        cp.remove_option("Wabbajack", key)
    cp["Wabbajack"]["modlist"] = modlist.name
    cp["Wabbajack"]["modlistVersion"] = modlist.version
    if root_folder:
        if not cp.has_section("General"):
            cp.add_section("General")
        cp["General"]["rootFolder"] = "true"
    with open(meta, "w", encoding=encoding) as fh:
        cp.write(fh)


def _rebuild_index(game, profile_dirs: "Path | list[Path]", log) -> None:
    """Same index rebuild the Collection installer runs after installing
    (collection_install.py, "Updating mod index").

    With several profiles sharing one staging folder the index is identical
    for all of them -- it is a function of staging, the strip prefixes and
    the root-flagged set -- so it is built once and copied. ``copy2`` keeps
    the mtime the index's own validity check is keyed on."""
    dirs = [Path(profile_dirs)] if isinstance(profile_dirs, (str, Path)) else list(profile_dirs)
    if not dirs:
        return
    profile_dir = dirs[0]
    try:
        from Nexus.nexus_meta import collect_root_flagged_mods
        from Utils.deploy.deploy import load_per_mod_strip_prefixes
        from Utils.filemap import rebuild_mod_index
        staging = game.get_effective_mod_staging_path()
        try:
            index_dir = game.get_effective_filemap_path().parent
        except Exception:
            index_dir = profile_dir
        rf_mods: "set[str]" = set()
        for d in dirs:
            try:
                rf_mods |= set(collect_root_flagged_mods(
                    d / "modlist.txt", staging, log_fn=log) or ())
            except Exception:
                pass
        rebuild_mod_index(
            index_dir / "modindex.bin", staging,
            strip_prefixes=set(getattr(game, "mod_folder_strip_prefixes", None) or ()) or None,
            per_mod_strip_prefixes=load_per_mod_strip_prefixes(profile_dir),
            allowed_extensions=set(getattr(game, "mod_install_extensions", None) or ()) or None,
            root_folder_mods=set(rf_mods or ()) or None,
            normalize_folder_case=getattr(game, "normalize_folder_case", True))
        built = index_dir / "modindex.bin"
        for d in dirs[1:]:
            if d != index_dir and built.is_file():
                shutil.copy2(built, d / "modindex.bin")
    except Exception as exc:
        log(f"Wabbajack: mod index rebuild skipped: {exc}")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _install_stock_game(work: Path, dest: Path, modlist: ModList, game,
                        report: WabbajackInstallReport, log) -> None:
    """Move the finished game folder into place as a game copy."""
    from Utils import game_copy as gc

    from .wabbajack_stock_game import copy_label
    info = gc.CopyInfo(
        game=getattr(game, "name", ""), build=copy_label(modlist),
        version=gc._exe_version(work, gc.version_exe(game)),
        source=f"Wabbajack modlist {modlist.name} {modlist.version}".strip(),
        method="wabbajack",
        created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    try:
        gc.install_built_copy(work, dest, info)
    except (gc.GameCopyError, OSError) as exc:
        report.failed_directives.append((str(dest), str(exc)))
        log(f"Wabbajack: couldn't install the modlist's game copy: {exc}")
        return
    report.stock_game = str(dest)
    log(f"Wabbajack: the modlist's game copy is ready at {dest}"
        + (f" (game version {info.version})" if info.version else ""))


def run_wabbajack_install(*, wabbajack_path: "str | Path", modlist: ModList, game,
                          profile_dir: "Path | None" = None,
                          download_dir: Path, nexus_downloader=None,
                          profile_name: "str | None" = None,
                          profile_dirs: "dict[str, Path] | None" = None,
                          substitutions: "dict[str, str] | None" = None,
                          max_downloads: int = 3,
                          callbacks: "WabbajackInstallCallbacks | None" = None,
                          control: "WabbajackInstallControl | None" = None,
                          manual_folders: "list[Path] | None" = None,
                          manual_resolved: "dict[str, Path] | None" = None,
                          resume: bool = False,
                          reuse_sources: Sequence[Path] = (),
                          stock_game_dest: "Path | None" = None,
                          kept_entries: "dict[Path, list] | None" = None,
                          keep_mods: "set[str] | None" = None,
                          mod_choices: "dict[Path, ModChoices] | None" = None,
                          ) -> WabbajackInstallReport:
    """Install ``modlist`` into one or more Mosaic profiles (see the module doc).

    Either pass ``profile_dir`` with ``profile_name`` -- the MO2 profile to
    install, required when :func:`profile_choices` offers more than one -- or
    ``profile_dirs``, an ordered ``{MO2 profile: Mosaic profile dir}`` map that
    installs several of the modlist's profiles in one run. The mods are
    downloaded and built once into the shared staging folder and each profile
    gets its own ``modlist.txt``; the caller is what makes them share, by
    pointing every profile's ``mods`` at one folder (see
    ``profile_state.link_shared_mods``).

    ``substitutions`` comes from ``wabbajack_directives.path_substitutions``.
    ``manual_resolved`` is ``{archive hash: path}`` for manual archives the
    preflight queue already found, so the install doesn't re-hash the download
    folders looking for them again. Each one is re-verified before use.

    ``resume`` installs into a profile that already holds an earlier run:
    already built files are kept and missing files can be copied from staging
    or from additional ``reuse_sources`` such as the update backup.

    ``kept_entries`` (an update, see ``wabbajack_update``): ``{profile dir:
    [(entry, the entry it followed)]}``, the profile's own mods, put back into
    its new ``modlist.txt``. ``keep_mods``: mods the update leaves exactly as
    they are (the user updated them past the list's version); they stay in
    the profile like any mod the list built.
    ``mod_choices`` holds the old curator and user states for each update target.

    ``stock_game_dest``: build the list's own game folder (its ``Stock Game``)
    there as a game copy and make every installed profile use it (see
    ``wabbajack_stock_game``). ``None`` skips that folder, as before."""
    cb = callbacks or WabbajackInstallCallbacks()
    cancel = (control or WabbajackInstallControl()).cancel
    log = cb.on_log
    report = WabbajackInstallReport()
    download_dir = Path(download_dir)
    download_dir.mkdir(parents=True, exist_ok=True)
    if not profile_dirs and profile_dir is None:
        raise ValueError("pass profile_dir or profile_dirs")

    cb.on_status("Reading modlist…")
    pairs = (list(profile_dirs.items()) if profile_dirs
             else [(profile_name or "", Path(profile_dir))])
    # A single unnamed target means "whatever profile this list has" -- a
    # modlist with no profiles folder, or one the caller didn't name.
    unnamed = len(pairs) == 1 and not pairs[0][0]
    from .wabbajack_stock_game import game_stock_dir, partial_stock_dirs
    stock_dir = game_stock_dir(modlist, game)
    plan = classify_directives(modlist, None if unnamed else [k for k, _ in pairs],
                               stock_dir=stock_dir if stock_game_dest is not None else None,
                               root_dirs=partial_stock_dirs(modlist, game))
    # MO2 profile -> the Mosaic profile that gets its modlist.txt.
    targets: "dict[str, Path]" = ({plan.profile_name: Path(pairs[0][1])} if unnamed
                                  else {k: Path(v) for k, v in pairs})
    profile_dir = next(iter(targets.values()))

    game.set_active_profile_dir(profile_dir)
    game.load_paths()
    staging = Path(game.get_effective_mod_staging_path())
    # Game-file archives are read from the Steam install, never from a game copy
    # (a "Stock Game" folder the list may itself be building).
    game_root = (game.get_steam_install_path() if hasattr(game, "get_steam_install_path")
                 else game.get_game_path() if hasattr(game, "get_game_path") else None)

    report.unplaced_files = list(plan.unplaced)
    report.profiles_used = list(plan.profile_names)
    if plan.unplaced:
        groups = Counter(u.split("/", 1)[0] if "/" in u else "(top level)"
                         for u in plan.unplaced)
        log(f"Wabbajack: {len(plan.unplaced)} file(s) outside mods/ and the chosen "
            "profile are not installed: "
            + ", ".join(f"{name} ({n})" for name, n in groups.most_common()))
        if stock_dir and groups.get(stock_dir):
            log(f"Wabbajack: {stock_dir}/ is the modlist's own copy of the game "
                "files; Mosaic deploys over your real install instead, so those are "
                "skipped on purpose")
    profile_mods = _profile_mod_names(plan, wabbajack_path)
    if profile_mods is not None:
        report.skipped_mods = limit_to_profile_mods(plan, profile_mods)
        if report.skipped_mods:
            log(f"Wabbajack: skipping {len(report.skipped_mods)} mod(s) the "
                f"{plan.profile_name!r} profile doesn't use: {', '.join(report.skipped_mods)}")
    layout = layout_root_builder_mods(plan, modlist, game)
    root_parents = layout.root_parents
    if layout.kind == "split":
        report.root_builder_mods = layout.converted
        for name in layout.converted:
            log(f"Wabbajack: {root_parents[name]} uses Root Builder; its game-root files "
                f"are installed as {name!r}, a root-folder mod")
        if layout.folded:
            log(f"Wabbajack: {layout.folded} Root/ file(s) the mod also ships itself were "
                "dropped; the mod's own copy is the one the game loads")
    elif layout.kind == "no_data":
        for name in layout.converted:
            log(f"Wabbajack: {name} uses Root Builder; moved its Root/ files to the mod's top level")
    else:
        report.root_builder_mods = layout.converted
        for name in layout.converted:
            log(f"Wabbajack: {name} uses Root Builder; installing it as a root-folder mod "
                "(Root/ files go to the game folder, the rest to Data/)")
    for name in plan.extra_root_mods:
        if name not in report.root_builder_mods:
            report.root_builder_mods = [*report.root_builder_mods, name]
        log(f"Wabbajack: the list's files for the game folder are installed as "
            f"{name!r}, a root-folder mod")
    if plan.proton_skipped:
        log(f"Wabbajack: not installing {', '.join(plan.proton_skipped)} -- "
            "Proton brings its own DXVK")

    stock_reused = False
    if plan.stock_directives:
        if _stock_game_already_built(stock_game_dest, modlist):
            # Built by an earlier run of this list version: keep it.
            stock_reused = True
            plan.stock_directives = []
            log(f"Wabbajack: the modlist's game copy is already built at {stock_game_dest}")
        else:
            log(f"Wabbajack: building the modlist's own game folder ({stock_dir}/, "
                f"{len(plan.stock_directives)} file(s)) as a game copy at {stock_game_dest}; "
                "your Steam install is not changed")

    kept_mods = drop_kept_mods(plan, keep_mods) if keep_mods else []
    if kept_mods:
        log(f"Wabbajack: leaving {len(keep_mods)} mod(s) you updated as they are")
    prebuilt, reused = [], []
    if resume:
        missing = []
        for directive in plan.mod_directives:
            if cancel.is_set():
                break
            if _already_built(directive, staging):
                prebuilt.append(directive)
            elif (key := _reuse_key(directive)) is not None:
                missing.append((directive, key))
        reused = _reuse_mod_files(missing, staging, (staging, *reuse_sources), cb, cancel)
        _drop_from_plan(plan, prebuilt + reused)
    if prebuilt:
        log(f"Wabbajack: {len(prebuilt)} file(s) are already built; keeping them")
    needed = plan.archive_hashes()
    if resume:
        saved = {d.archive_hash_path[0] for d in reused if d.archive_hash_path} - needed
        log(f"Wabbajack: reused {len(reused)} local file(s), saving {len(saved)} archive(s)")
        if cancel.is_set():
            report.cancelled = True
            return report
    archives = [a for a in modlist.archives if a.hash in needed]
    cb.on_archives_needed(len(archives), sum(a.size for a in archives))
    cb.on_status(f"Downloading {len(archives)} archive(s)…")
    have = _download_all(archives, download_dir, nexus_downloader=nexus_downloader,
                         game_root=game_root,
                         originals=game_file_originals(game, game_root),
                         max_workers=max_downloads, cb=cb, cancel=cancel, report=report,
                         manual_folders=manual_folders, pre_resolved=manual_resolved)
    if not cancel.is_set():
        from .manual_downloads import download_folders
        tidy_download_folders(
            modlist, download_dir,
            download_folders() if manual_folders is None else manual_folders,
            cb.on_log, cancel=cancel)
    flush_hash_cache()
    if cancel.is_set():
        report.cancelled = True
        return report

    work_root = profile_dir / ".wabbajack_work"
    profile_scratch = work_root / "profile"
    index = ArchiveIndex(work_root / "vfs")
    for h, path in have.items():
        index.add_archive(h, path)

    bsa_root = work_root / "bsa"
    stock_work = None
    if plan.stock_directives:
        from Utils import game_copy as gc
        stock_work = gc.partial_dir(stock_game_dest)
        shutil.rmtree(stock_work, ignore_errors=True)      # a stale, interrupted attempt
        stock_work.mkdir(parents=True)
    # Archives are packed last, once every file that goes into them exists.
    archives = [d for d in plan.mod_directives if isinstance(d, CreateBSADirective)]
    stock_archives = [d for d in plan.stock_directives if isinstance(d, CreateBSADirective)]
    files = ([(d, staging) for d in plan.mod_directives if not isinstance(d, CreateBSADirective)]
             + [(d, stock_work) for d in plan.stock_directives
                if not isinstance(d, CreateBSADirective)]
             + [(d, profile_scratch) for d in plan.profile_directives]
             + [(d, bsa_root) for d in plan.bsa_inputs])
    # An archive that couldn't be had: build what it can from identical files
    # in a related archive of the list (wabbajack_substitute).
    if any(a.hash not in have for a in modlist.archives if a.hash in needed):
        from .wabbajack_substitute import fill_missing_archives
        by_size: "dict[int, list[Path]] | None" = None

        def locate(archive: Archive) -> "Path | None":
            nonlocal by_size
            if by_size is None:
                by_size = _cache_by_size(download_dir)
            return _cached(archive, download_dir, by_size)

        try:
            filled = fill_missing_archives(
                [d for d, _ in files], modlist.archives, have, locate,
                work_root / "substitute", log, cancel)
        except Exception as exc:
            # Only a fallback: its files fail as they would have without it.
            log(f"Wabbajack: couldn't look for the missing archives' files "
                f"elsewhere: {exc}")
            filled = {}
        for h, path in filled.items():
            have[h] = path
            index.add_archive(h, path)
        flush_hash_cache()
    # Downloaded archives are built in parallel, each by one worker: every file
    # from one archive is built together, its 7z/rar extracts only the members
    # the install uses, and its scratch files are deleted once its last file is
    # in place. How many run at once is up to the Install workers setting
    # (wabbajack_workers). Directives that read no archive go in batches, first;
    # archives are packed last, once every file that goes into them exists --
    # also several at once, biggest first: each reads its own TEMP_BSA_FILES
    # folder and writes its own .part file.
    index.plan(getattr(d, "archive_hash_path", None) for d, _ in files)
    by_root: "dict[str, list]" = {}
    loose: list = []
    for job in files:
        root = _root_archive(job[0])
        (by_root.setdefault(root, []) if root else loose).append(job)
    # Biggest archives first, so no long one is left running alone at the end.
    batches = ([("", loose[i:i + 500]) for i in range(0, len(loose), 500)]
               + sorted(by_root.items(),
                        key=lambda kv: -sum(getattr(d, "size", 0) or 0 for d, _ in kv[1])))
    packing = ([(d, staging) for d in archives]
               + [(d, stock_work) for d in stock_archives])
    total = len(files) + len(packing)
    from .wabbajack_workers import WorkerController
    controller = WorkerController(_install_workers_setting(), disk_paths=(staging, work_root))
    index.low_priority = controller.low_priority
    stock_failed = 0
    built_mods: "set[str]" = {n for n in (d.to.split("/", 1)[0]
                                         for d in prebuilt + reused + kept_mods)
                              if not _is_separator_folder(n) and (staging / n).is_dir()}
    state_lock = threading.Lock()
    finished = [0]
    cb.on_status("Building files…")

    def build_one(directive, dest_root) -> None:
        nonlocal stock_failed
        # Wabbajack rewrites a profile's modlist.txt when it compiles the
        # list but keeps the original file's Size/Hash (real case: both
        # Horizon 1.4.4 profiles, while all 51 other inline files match),
        # so that one file can't be hash-checked.
        stale_hash = (dest_root is profile_scratch
                      and Path(directive.to).name.lower() == "modlist.txt")
        result = apply_directive(directive, dest_root=dest_root,
                                 wabbajack_path=wabbajack_path, archive_index=index,
                                 substitutions=substitutions, bsa_temp_root=bsa_root,
                                 verify_hash=not stale_hash)
        with state_lock:
            if result.note:
                log(f"Wabbajack: {result.note}")
            if result.success:
                if dest_root is staging:
                    name = directive.to.split("/", 1)[0]
                    # A separator folder holds nothing but the meta.ini that
                    # carries its colour. It is a heading, not a mod: keeping
                    # it out of built_mods keeps it out of installed_mods and
                    # stops _stamp_mod_meta rewriting MO2's own file.
                    if not _is_separator_folder(name):
                        built_mods.add(name)
            else:
                to = (f"{stock_dir}/{directive.to}" if dest_root is stock_work
                      else directive.to)
                report.failed_directives.append((to, result.error))
                if dest_root is stock_work:
                    stock_failed += 1
            finished[0] += 1
            n = finished[0]
        if result.success:
            controller.record(getattr(directive, "size", 0) or 0)
        cb.on_build_progress(n, total)

    def build_batch(root: str, batch: list) -> None:
        for directive, dest_root in batch:
            if cancel.is_set():
                return
            build_one(directive, dest_root)
        if root:
            index.release(root)

    try:
        _run_batches(batches, build_batch, controller, index, cancel, cb, log)
        if packing and not cancel.is_set():
            cb.on_status(f"Building {_packing_kinds(packing)} archives…")
            _pack_archives(packing, build_one, controller, index, cancel, cb, log,
                           bsa_root=bsa_root)
        if cancel.is_set():
            report.cancelled = True
            return report

        if stock_work is not None:
            if stock_failed:
                log(f"Wabbajack: {stock_failed} file(s) of the modlist's game folder failed, "
                    "so its game copy wasn't installed")
            else:
                _install_stock_game(stock_work, Path(stock_game_dest), modlist, game,
                                    report, log)
        elif stock_reused:
            report.stock_game = str(stock_game_dest)
        if report.stock_game:
            from Utils.profile.profile_state import merge_profile_settings
            for dest in targets.values():
                merge_profile_settings(dest, {"game_path": report.stock_game})
            log(f"Wabbajack: {len(targets)} profile(s) will run on the game copy at "
                f"{report.stock_game}")

        cb.on_status("Writing profile…" if len(targets) == 1
                     else f"Writing {len(targets)} profiles…")
        ini_targets, ini_subdir = _profile_ini_targets(game)
        provenance = {}
        kept_choices = []
        for mo2_profile, dest in targets.items():
            fields, choices = _write_profile(
                dest, profile_scratch / mo2_profile, built_mods, report, log,
                root_parents=root_parents, staging=staging,
                ini_targets=ini_targets, ini_subdir=ini_subdir,
                enabled_extra=set(plan.extra_root_mods),
                kept=(kept_entries or {}).get(dest), choices=(mod_choices or {}).get(dest),
                version=modlist.version)
            # Fingerprint the very bytes this profile was built from. Only a
            # plain inline file is the raw payload a later backfill reads; a
            # remapped one isn't, so it gets no fingerprint.
            curated = next((d for d in plan.profile_directives
                            if d.to == f"{mo2_profile}/modlist.txt"), None)
            built = profile_scratch / mo2_profile / "modlist.txt"
            if type(curated) is InlineFileDirective and built.is_file():
                from .wabbajack_update import CURATED_MODLIST_ID
                fields[CURATED_MODLIST_ID] = hashlib.sha256(built.read_bytes()).hexdigest()
            provenance[dest] = fields
            kept_choices.extend((dest.name, entry) for entry in choices)
        if mod_choices is not None:
            report.kept_choices = len(kept_choices)
            log(f"Wabbajack: kept {report.kept_choices} user enable/disable choice(s)")
            for profile, entry in kept_choices:
                state = "enabled" if entry.enabled else "disabled"
                log(f"Wabbajack:   {profile}: {entry.name} ({state})")
    finally:
        index.close()
        wabbajack_file.close_open_containers()
        shutil.rmtree(work_root, ignore_errors=True)
        if stock_work is not None:
            shutil.rmtree(stock_work, ignore_errors=True)   # gone if it was installed

    report.installed_mods = sorted(built_mods)
    try:
        # What each BSA/BA2 was built from, so an update can tell whether
        # the new version changed it (a rebuilt archive never matches the hash).
        from .wabbajack_update import record_built_archives
        record_built_archives(staging, archives + prebuilt)
    except OSError as exc:
        log(f"Wabbajack: couldn't record the built archives: {exc}")
    for name in report.installed_mods:
        try:
            _stamp_mod_meta(staging / name, modlist,
                            root_folder=name in report.root_builder_mods)
        except OSError as exc:
            log(f"Wabbajack: couldn't stamp {name}/meta.ini: {exc}")
    for mo2_profile, dest in targets.items():
        # mo2_profile is what makes Repair work when one modlist produced
        # several Mosaic profiles: without it they're indistinguishable.
        write_wabbajack_modlist_info(dest, {
            "name": modlist.name, "author": modlist.author, "version": modlist.version,
            "game_type": modlist.game_type, "source_file": str(wabbajack_path),
            "mo2_profile": mo2_profile,
            # When the files were built: the file check calls a later change
            # the game's doing, not damage (see wabbajack_verify).
            "installed_at": time.time(),
            **provenance[dest],
        })
    _rebuild_index(game, list(targets.values()), log)
    cb.on_status("Done")
    return report
