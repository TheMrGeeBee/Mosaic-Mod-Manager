"""Checks that run before a Wabbajack modlist install starts -- before any
profile is created or anything is downloaded -- so a modlist that can't be
installed is refused up front instead of half-installing.

Pure logic: the app gathers the inputs and shows the result. Results use
``collection_preflight``'s ``Check`` record so the existing preflight overlay
can display them unchanged.

Blocking: a game Mosaic can't install Wabbajack modlists for (or a modlist
for a different game than the active one), directives Mosaic can't build
yet, archives from download sources it doesn't recognise, and clearly
insufficient disk space. Everything else that may need the user (manual
downloads, Nexus without Premium, LoversLab without a login) is a warning.
"""
from __future__ import annotations

import re
import shutil
from collections import Counter
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

from Utils.collections.collection_preflight import Check, check_disk_space

from .downloaders.game_file_source import resolve_game_file
from .wabbajack_bsa import support_problem
from .wabbajack_manifest import (
    CreateBSADirective,
    GameFileSourceState,
    LoversLabState,
    ManualState,
    ModList,
    NexusState,
    TransformedTextureDirective,
    UnknownDirective,
    UnknownState,
    mosaic_game_for,
    mosaic_games_for,
)
from .wabbajack_texture import supports_texture_format

FIX_LOVERSLAB_LOGIN = "loverslab-login"
FIX_MANUAL_DOWNLOADS = "manual-downloads"

def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _archives_come(n: int) -> str:
    return f"{_plural(n, 'archive')} {'comes' if n == 1 else 'come'}"


def _plural_label(n: int, label: str) -> str:
    """``"2 unrecognised steps (X)"``: pluralise the noun before any
    parenthesised detail."""
    noun, sep, detail = label.partition(" (")
    return f"{_plural(n, noun)}{sep}{detail}"


def check_game(modlist: ModList, active_game_name: str) -> "list[Check]":
    target = mosaic_game_for(modlist.game_type)
    if target is None:
        return [Check("game", False, "Game not supported yet",
                      f"This modlist is for {modlist.game_type or 'an unknown game'}, and "
                      "Mosaic can't install Wabbajack modlists for that game yet.")]
    games = mosaic_games_for(modlist.game_type)
    if active_game_name not in games:
        which = " or ".join(games)
        return [Check("game", False, "Modlist is for a different game",
                      f"This modlist is for {which}. Switch to {target} in Mosaic, "
                      "then import it again.")]
    return [Check("game", True, f"Modlist is for {active_game_name}")]


def check_directives(modlist: ModList) -> "list[Check]":
    counts: Counter = Counter()
    for d in modlist.directives:
        if isinstance(d, UnknownDirective):
            counts[f"unrecognised step ({d.type_name.split(',')[0] or 'no type'})"] += 1
        elif isinstance(d, CreateBSADirective):
            problem = support_problem(d)
            if problem is not None:
                counts[f"unbuildable archive ({problem})"] += 1
        elif isinstance(d, TransformedTextureDirective) and not supports_texture_format(d):
            fmt = d.image_state.get("Format")
            label = f"converted texture ({fmt})" if isinstance(fmt, str) and fmt else "converted texture"
            counts[label] += 1
    if not counts:
        return [Check("directives", True, "Mosaic can build every file in this modlist")]
    parts = "; ".join(_plural_label(n, label) for label, n in counts.most_common())
    return [Check("directives", False, "Modlist needs features Mosaic can't install yet",
                  f"{parts}. Installing it now would leave the setup incomplete.")]


def check_inno_tool(modlist: ModList,
                    which: "Callable[[str], str | None] | None" = None) -> "list[Check]":
    """Inno Setup installers (``.exe`` archives used as containers) are
    extracted with ``innoextract``; without it those files can't be built.

    Blocking, like any other file Mosaic can't build: the install otherwise
    runs to completion and silently leaves them out. Real case: VtMB's
    Fashionista sources 524 files -- 109 of them patched ``.bsp`` maps -- from
    the Unofficial Patch's Inno installer.
    """
    which = which or shutil.which
    exe_hashes = {a.hash for a in modlist.archives
                  if a.name.lower().endswith(".exe") and a.hash}
    if not exe_hashes:
        return []
    used: "set[str]" = set()
    n = 0
    for d in modlist.directives:
        path = getattr(d, "archive_hash_path", None) or []
        if len(path) >= 2 and path[0] in exe_hashes:
            used.add(path[0])
            n += 1
    if not used:
        return []
    names = sorted(a.name for a in modlist.archives if a.hash in used)
    if which("innoextract") is not None:
        return [Check("inno", True, "innoextract is available for this modlist's "
                                    "installer archives")]
    return [Check(
        "inno", False, "innoextract is needed to install this modlist",
        f"{_plural(n, 'file')} come from inside "
        f"{_plural_label(len(names), 'installer')} ({', '.join(names[:3])}"
        f"{', …' if len(names) > 3 else ''}). Install innoextract "
        "(Debian/Ubuntu: apt install innoextract, Arch: pacman -S innoextract, "
        "Fedora: dnf install innoextract), then try again.")]


def _is_loverslab_url(url: str) -> bool:
    host = (urlparse(url or "").hostname or "").lower()
    return host == "loverslab.com" or host.endswith(".loverslab.com")


def check_sources(modlist: ModList, *, nexus_premium: bool,
                  loverslab_logged_in: bool,
                  manual_resolved: int = 0,
                  manual_skipped: int = 0,
                  used: "set[str] | None" = None) -> "list[Check]":
    """``manual_resolved`` is how many manual archives are already sitting in
    the user's download folders -- counted by the queue pane, which hashes
    incrementally, not here: hashing 77 archives inline would stall the
    preflight screen every time it re-runs.

    ``manual_skipped`` is how many the user explicitly gave up on. Outstanding
    manual archives block the install, so a skip has to count as an answer or
    one dead download page would block it for good.

    ``used`` (``wabbajack_install.archives_used``) limits the counts to the
    archives the install reads; None counts every archive in the list."""
    archives = [a for a in modlist.archives if used is None or a.hash in used]
    by_kind: Counter = Counter(type(a.state) for a in archives)
    checks: "list[Check]" = []
    if by_kind[UnknownState]:
        names = sorted({a.state.type_name.split(",")[0] for a in archives
                        if isinstance(a.state, UnknownState)})
        checks.append(Check(
            "sources", False, "Some downloads come from sources Mosaic doesn't recognise",
            f"{_plural(by_kind[UnknownState], 'archive')} ({', '.join(names)})."))
    if by_kind[ManualState]:
        total = by_kind[ManualState]
        done = max(0, min(int(manual_resolved), total))
        skipped = max(0, min(int(manual_skipped), total - done))
        if done >= total:
            checks.append(Check(
                "manual", True, "Every file that needs a browser is downloaded",
                f"{_plural(total, 'archive')} had to come from a web page; all of "
                "them are in your downloads."))
        else:
            # Blocking on purpose. These used to be a warning, so an install
            # could start with archives outstanding and then fall back to
            # asking for them one at a time, mid-install -- after the queue
            # below had said it was handling them. Being re-asked made
            # cancelling look like the sensible answer, which threw away the
            # whole run. The queue is right here; finish it first.
            detail = (f"{done} of {_plural(total, 'archive')} downloaded. The rest "
                      "can only be fetched from a web page: open each one, download "
                      "it in your browser, and Mosaic picks it up from your "
                      "downloads. Files already there are used straight away.")
            if skipped:
                detail += (f" {skipped} skipped -- the mods that need those files "
                           "will be missing files, but the install can go ahead.")
            checks.append(Check(
                "manual", False, "Some files must be downloaded in your browser",
                detail,
                # A skip is the user saying they can't get that one, so it
                # stops blocking once nothing is left unanswered.
                blocking=(done + skipped) < total,
                fix=FIX_MANUAL_DOWNLOADS))
    if by_kind[NexusState] and not nexus_premium:
        checks.append(Check(
            "nexus-premium", False, "Nexus downloads need Premium to run automatically",
            f"{_archives_come(by_kind[NexusState])} from Nexus Mods. Without "
            "Nexus Premium each one needs a click on the Nexus website.",
            blocking=False))
    ll = by_kind[LoversLabState] + sum(
        1 for a in archives
        if isinstance(a.state, ManualState) and _is_loverslab_url(a.state.url))
    if ll and not loverslab_logged_in:
        checks.append(Check(
            "loverslab", False, "LoversLab files",
            f"{_archives_come(ll)} from LoversLab. You can download them in your "
            "browser during the install, or log in to LoversLab here so Mosaic "
            "can try them automatically.",
            blocking=False, fix=FIX_LOVERSLAB_LOGIN))
    if not checks:
        checks.append(Check("sources", True, "Mosaic can download every archive"))
    return checks


def _game_files_mosaic_builds_from(modlist: ModList,
                                   stock_dir: "str | None" = None) -> "set[str]":
    """Hashes of game-file archives that feed files Mosaic actually installs
    (``mods/`` and ``profiles/``). Real case (Wasteland Genesis AE): all 21
    game files that differed on the user's install only fed the list's
    ``Game Root\\`` folder (the curator's own game files copied over the game,
    which Mosaic skips), so they must not block."""
    used: "set[str]" = set()
    tops = {"mods", "profiles"} | ({stock_dir.lower()} if stock_dir else set())
    for d in modlist.directives:
        ahp = getattr(d, "archive_hash_path", None) or []
        top = (getattr(d, "to", "") or "").replace("\\", "/").split("/", 1)[0].lower()
        if ahp and top in tops:
            used.add(ahp[0])
    return used


_EXTENDER_DLL_RE = re.compile(r"(?:skse64|f4se)_(\d+)_(\d+)_(\d+)\.dll$", re.IGNORECASE)


def _extender_runtime(modlist: ModList) -> "str | None":
    """The game version the modlist's script extender is built for, from its
    ``skse64_1_6_1170.dll``-style file under ``mods\\``; ``None`` unless
    there is exactly one such version. Real case (LoreRim, 2026-10-19): the
    game files come from 1.7.104.0 but the list's own "Stock Game" patches the
    exe back to 1.6.1170, which Mosaic doesn't build -- the SKSE loader then
    refuses to start on the 1.7.104.0 exe."""
    found: "set[str]" = set()
    for d in modlist.directives:
        parts = (getattr(d, "to", "") or "").replace("\\", "/").split("/")
        if len(parts) >= 3 and parts[0].lower() == "mods":
            m = _EXTENDER_DLL_RE.search(parts[-1])
            if m:
                found.add(".".join(m.groups()))
    return found.pop() if len(found) == 1 else None


def check_game_version(modlist: ModList, game_root: "str | Path | None", *,
                       stock_game_dest: "str | Path | None" = None) -> "list[Check]":
    """A warning (never a block) when the game's exe reports a different
    version than the game files the modlist was built from: Mosaic can still
    build it, but its plugins may need that version to run. Switch with
    Wizard ▸ Game version (Steam).

    With ``stock_game_dest`` Mosaic builds the list's own game folder, patched
    exe included, as a game copy there, so the Steam install's exe version no
    longer matters."""
    if stock_game_dest is not None:
        runs_on = _extender_runtime(modlist)
        return [Check("game-runtime", True, "Mosaic builds the modlist's own game copy",
                      "The modlist ships its own game folder"
                      + (f" ({runs_on})" if runs_on else "")
                      + f", the way MO2 runs it. Mosaic builds it at {stock_game_dest} and the "
                      "profiles run on it. Your Steam install isn't changed.")]
    if not game_root:
        return []
    exes = [a for a in modlist.archives if isinstance(a.state, GameFileSourceState)
            and a.state.game_version and "/" not in a.state.game_file.replace("\\", "/")
            and a.state.game_file.lower().endswith(".exe")]
    if not exes:
        return []
    from Utils.wizard_support.pe_version import format_version, read_file_version
    target = exes[0].state.game_version
    path = resolve_game_file(game_root, exes[0].state.game_file)
    version = read_file_version(path) if path is not None else None
    if version is None:
        return []
    have = format_version(version)
    if have == target:
        runs_on = _extender_runtime(modlist)
        if runs_on and not f"{have}.".startswith(f"{runs_on}."):
            return [Check(
                "game-runtime", False, f"The game exe must be switched to {runs_on}",
                f"Your game files are version {have}, which is what this modlist's game "
                f"files (DLC, Creation Club) were taken from. But its script extender is "
                f"built for {runs_on}, and the modlist's own game copy patches the exe back "
                f"to that version, which Mosaic doesn't build. Switch the exe to {runs_on} "
                "with Wizard \u25b8 Skyrim Runtime before launching -- point it at a "
                "runtime-swap mod's archive and it patches the exe, leaving your game "
                "files as they are. Don't verify the game's files in Steam afterwards "
                "(that restores the newer exe).",
                blocking=False)]
        return [Check("game-runtime", True, f"Your game is version {have}, as the modlist expects")]
    runs_on = _extender_runtime(modlist)
    if runs_on and f"{have}.".startswith(f"{runs_on}."):
        return [Check("game-runtime", True, f"Your game exe is version {have}, as the "
                      "modlist's script extender expects")]
    return [Check("game-runtime", False, "Different game version",
                  f"This modlist was built for game version {target}; yours is {have}. Mosaic "
                  "can install it, but its mods may need that version to run. Switch first "
                  "with Wizard ▸ Game version (Steam) if one is available for it.",
                  blocking=False)]


def check_game_files(modlist: ModList, game_root: "str | Path | None",
                     originals: "list[Path] | None" = None, *,
                     stock_dir: "str | None" = None) -> "list[Check]":
    """Game files that files Mosaic installs are built from must be there and
    be the build the modlist was made from (sizes compared here, instantly;
    hashes during the install). Real case (2026-10-08): Wasteland Genesis AE,
    built from 1.11.221 game files -- a mismatch must show before a 168 GB
    download, not after. Game files that only feed parts Mosaic skips (e.g.
    ``Game Root\\``) are left out, unless Mosaic builds that folder as a game
    copy (``stock_dir``)."""
    used = _game_files_mosaic_builds_from(modlist, stock_dir)
    wanted = [a for a in modlist.archives
              if isinstance(a.state, GameFileSourceState) and a.hash in used]
    if not wanted or not game_root:
        return []
    missing, differ = [], []
    for a in wanted:
        path = resolve_game_file(game_root, a.state.game_file, originals)
        if path is None:
            missing.append(a)
            continue
        try:
            if a.size and path.stat().st_size != a.size:
                differ.append(a)
        except OSError:
            missing.append(a)
    if not missing and not differ:
        return [Check("game-files", True, "Game files the modlist uses are present")]

    def names(archives):
        shown = ", ".join(a.state.game_file for a in archives[:5])
        return shown + (f" and {len(archives) - 5} more" if len(archives) > 5 else "")

    versions = sorted({a.state.game_version for a in missing + differ if a.state.game_version})
    built = (f"This modlist was built from game version {', '.join(versions)}. "
             if versions else "")
    checks = []
    if differ:
        checks.append(Check(
            "game-version", False, "Your game version doesn't match this modlist",
            f"{built}{len(differ)} of the {len(wanted)} game files it builds from are different "
            f"in your game folder ({names(differ)}). Switch the game to that version (Wizard ▸ "
            "Game version (Steam)), or choose a modlist made for yours."))
    if missing:
        checks.append(Check(
            "game-files", False, "Files missing from your game folder",
            f"{names(missing)}. Install the DLC or Creation Club content they come "
            f"from.{(' ' + built.strip()) if built and not differ else ''}"))
    return checks


def run_preflight(modlist: ModList, *, active_game_name: str,
                  staging_root: "str | Path | None", cache_dir: "str | Path | None",
                  nexus_premium: bool, loverslab_logged_in: bool,
                  manual_resolved: int = 0, manual_skipped: int = 0,
                  used: "set[str] | None" = None,
                  game_root: "str | Path | None" = None,
                  originals: "list[Path] | None" = None,
                  free_fn: "Callable[[Path], int] | None" = None,
                  stock_dir: "str | None" = None,
                  stock_game_dest: "str | Path | None" = None) -> "list[Check]":
    """Every preflight check for ``modlist``, in display order. ``stock_dir``
    and ``stock_game_dest``: the list's own game folder and where Mosaic builds
    it as a game copy (None when it isn't built)."""
    building = stock_game_dest is not None
    return [
        *check_game(modlist, active_game_name),
        *check_game_files(modlist, game_root, originals,
                          stock_dir=stock_dir if building else None),
        *check_game_version(modlist, game_root, stock_game_dest=stock_game_dest),
        *check_directives(modlist),
        *check_inno_tool(modlist),
        *check_sources(modlist, nexus_premium=nexus_premium,
                       loverslab_logged_in=loverslab_logged_in,
                       manual_resolved=manual_resolved,
                       manual_skipped=manual_skipped, used=used),
        *check_disk_space(staging_root, cache_dir, modlist.total_install_size,
                          modlist.total_archive_size, free_fn=free_fn, noun="modlist"),
    ]
