"""Vampire: The Masquerade - Bloodlines — Unofficial Patch installer extraction.

The Unofficial Patch (Nexus ``vampirebloodlines`` mod 80, an Inno Setup
``VTMBup*.exe``, ~600 MB) is a whole game-root payload: the ``Unofficial_Patch/``
mod folder and ``Patch_Extras/``, the Advanced EXE Loader (``Loader.exe``,
``Bin/loader/``), the patched ``Vampire.exe`` (the only file with the 4 GB
Large-Address-Aware flag — Steam's own ``vampire.exe`` is a 25 KB stub without
it), and also replacement ``Bin/*.dll`` and 109 files inside the vanilla
``Vampire/`` folder.

Run under Wine, the official installer replaces Steam's ``vampire.exe`` with the
patched one. ``innoextract`` only unpacks files, so this module does that one
step itself: Steam's stock exe is replaced by the patched one (nobody plays
modded Bloodlines on the stock exe, so no backup is kept — Steam's "Verify
integrity" restores it if ever wanted). The vanilla ``Vampire/`` folder and
``Bin/*.dll`` are never written. Pure logic — no Qt — so it can be tested
against the real installer.

The installer has two variants: *Basic* is always installed, *Plus* adds files
and replaces some of Basic's (see :func:`plan_variant`).

It can also be installed as a mod (:func:`extract_as_mod`): the same files, laid
out as a mod archive. The installer can't be staged as it is. Its ``Vampire/``
and ``Unofficial_Patch/`` trees would both deploy into the -game folder and share
104 paths, so ``Vampire/``'s 26 KB ``vamputil.py`` could replace the patch's
195 KB one.
"""

from __future__ import annotations

import os
import re
import shutil
import struct
import subprocess
import tempfile
from pathlib import Path

from Utils.file_hash import file_digest
from Utils.modding_tools import vtmb_patch_folder
from Utils.path_utils import find_child_ci

NEXUS_DOMAIN = "vampirebloodlines"
NEXUS_MOD_ID = 80
NEXUS_URL = f"https://www.nexusmods.com/{NEXUS_DOMAIN}/mods/{NEXUS_MOD_ID}?tab=files"

# Installer filenames are "VTMBup120.6.exe" (author) or
# "VTMBup120.6 80 12.0 <date> <hash>.exe" (Nexus).
INSTALLER_PREFIX = "vtmbup"

_APP = "app"                      # the installer's {app} directory
# Game-root-relative paths copied into the game folder as-is. Anything else —
# notably Vampire/ and Bin/*.dll — is deliberately left alone.
ALLOWED = ("Unofficial_Patch", "Patch_Extras", "Loader.exe", "Bin/loader")
PATCHED_EXE_IN_INSTALLER = "Vampire.exe"     # handled by install_exe(), not copied
_VANILLA = "vampire"
_PATCH_DIR = "Unofficial_Patch"
VARIANTS = ("plus", "basic")      # the first one is the default
# innoextract --collisions=rename-all: "stats.txt#plus", "comfort_1.wav$1"
_MEMBER_RE = re.compile(r"^(?P<base>.+?)(?:#(?P<component>[^#$]+))?(?:\$(?P<n>\d+))?$")
_LAA = 0x20                       # IMAGE_FILE_LARGE_ADDRESS_AWARE


class PatchError(Exception):
    """User-facing failure."""


def find_innoextract() -> str | None:
    return shutil.which("innoextract")


def is_installer(path: Path) -> bool:
    """True for a ``VTMBup*.exe`` file name."""
    name = path.name.lower()
    return name.startswith(INSTALLER_PREFIX) and name.endswith(".exe")


def find_installer(directories, mod_id: int = NEXUS_MOD_ID) -> Path | None:
    """Newest ``VTMBup*.exe`` in *directories* (Mosaic's cache, Downloads)."""
    best: tuple[float, Path] | None = None
    for d in directories:
        try:
            entries = list(Path(d).iterdir())
        except OSError:
            continue
        for p in entries:
            if not (p.is_file() and is_installer(p)):
                continue
            try:
                mtime = p.stat().st_mtime
            except OSError:
                continue
            if best is None or mtime > best[0]:
                best = (mtime, p)
    return best[1] if best else None


def is_allowed(rel: str) -> bool:
    """True for a game-root-relative path inside the copy allow-list.

    Case-insensitive; never true for anything under the vanilla ``Vampire/`` or
    for the exe itself (that goes through ``install_exe``).
    """
    parts = [p for p in rel.replace("\\", "/").split("/") if p]
    if not parts or ".." in parts or parts[0].lower() == _VANILLA:
        return False
    low = "/".join(parts).lower()
    for allowed in ALLOWED:
        a = allowed.lower()
        if low == a or low.startswith(a + "/"):
            return True
    return False


# ---------------------------------------------------------------------------
# Patch version
# ---------------------------------------------------------------------------
# The patch shows its own version in the in-game Options screen; it comes from
# resource/gameui_english.txt:  "GameUI_Patch"  "Unofficial Patch 12.0".
# Steam installs keep the patch in Unofficial_Patch/; a prepatched GOG install
# may carry it elsewhere, so the vanilla Vampire/ folder is checked too.
_VERSION_FILE = ("resource", "gameui_english.txt")
_VERSION_DIRS = ("Unofficial_Patch", "Vampire")
# A mod can replace that file with its own (Bloodlines Extreme shows its own name
# there). The patch's gameinfo.txt then tells: the game has none, and a mod built
# on the patch has its own title in it. As it could be a copy, the maps the patch
# adds to the game must be there too (whoever's version of them; its vampire.dll
# is no proof, being the same as the game's).
_GAMEINFO = "gameinfo.txt"
_ADDED_MAPS = ("hw_chateau_1", "hw_warrens_2b", "la_bradbury_1", "la_library_1",
               "la_malkavian_3b", "sm_coffee_1", "sm_smoke_1")
_GAMEINFO_TITLE_RE = re.compile(r'^\s*"?Title"?\s+"Unofficial Patch"\s*$',
                                re.IGNORECASE | re.MULTILINE)
_GAMEINFO_HINT_RE = re.compile(r'^\s*"?Hint"?\s+"([^"]*)"', re.IGNORECASE | re.MULTILINE)
_PATCH_KEY_RE = re.compile(r'"GameUI_Patch"\s+"([^"]*)"', re.IGNORECASE)
_VERSION_RE = re.compile(r"Unofficial Patch\s+v?(\d+(?:\.\d+)*)", re.IGNORECASE)


def _decode(raw: bytes) -> str:
    """Source ``.txt`` resources are UTF-16 (BOM) as often as UTF-8."""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", errors="replace")
    return raw.decode("utf-8-sig", errors="replace")


def parse_version(text: str) -> str | None:
    """The version number from a ``GameUI_Patch`` line or a free-form title."""
    m = _PATCH_KEY_RE.search(text)
    m = _VERSION_RE.search(m.group(1) if m else text)
    return m.group(1) if m else None


def version_tuple(version: str | None) -> tuple[int, ...]:
    try:
        return tuple(int(x) for x in (version or "").split("."))
    except ValueError:
        return ()


_INSTALLER_NAME_RE = re.compile(r"^vtmbup(\d{3,})(?:\.\d+)?(?:rc[\d.]+)?\b", re.IGNORECASE)


def version_from_installer_name(name: str) -> str | None:
    """The patch version an installer file name stands for: ``VTMBup115rc9.1.exe``
    is 11.5 (release candidate 9.1), ``VTMBup120.6 …exe`` is 12.0 (build 6) — the
    last digit of the leading number is the minor version."""
    m = _INSTALLER_NAME_RE.match((name or "").strip())
    if not m:
        return None
    digits = m.group(1)
    return f"{int(digits[:-1])}.{digits[-1]}"


def installed_version_satisfies(game_root: Path, wanted: str | None) -> bool:
    """True when the installed patch is the *wanted* version or newer. Compared on
    major.minor only: a release candidate of the installed version counts as met."""
    installed = read_installed_version(game_root)
    if not installed or not wanted:
        return False
    return version_tuple(installed[0])[:2] >= version_tuple(wanted)[:2]


def read_installed_version(game_root: Path,
                           extra_dirs: "tuple[str, ...] | list[str]" = (),
                           ) -> "tuple[str, str] | None":
    """(version, folder it was found in) of the installed patch, or None.

    ``extra_dirs`` are searched first. A Wabbajack modlist carries its own
    copy of the patch inside the profile's ``-game`` folder rather than
    installing the wizard's ``Unofficial_Patch/`` layer, so the caller passes
    that folder to have it recognised as installed.

    If a mod replaced the file that has the version, the patch's gameinfo.txt
    counts, together with the maps the patch adds.
    """
    for folder in (*extra_dirs, *_VERSION_DIRS):
        node = find_child_ci(game_root, folder)
        for part in _VERSION_FILE:
            node = find_child_ci(node, part) if node is not None else None
        if node is None or not os.path.isfile(node):
            continue
        try:
            text = _decode(node.read_bytes())
        except OSError:
            continue
        version = parse_version(text) or _gameinfo_version(find_child_ci(game_root, folder))
        if version:
            return version, folder
    return None


def _gameinfo_version(folder: Path) -> str | None:
    info, maps = find_child_ci(folder, _GAMEINFO), find_child_ci(folder, "maps")
    if info is None or maps is None:
        return None
    try:
        wanted = {f"{name}.bsp" for name in _ADDED_MAPS}
        # isfile() follows links: one whose mod folder is gone doesn't count.
        # Path.is_file() raises for an unreadable target before Python 3.14.
        have = {p.name.lower() for p in maps.iterdir()
                if p.name.lower() in wanted and os.path.isfile(p)}
        if have != wanted:
            return None
        text = _decode(info.read_bytes())
    except OSError:
        return None
    hint = _GAMEINFO_HINT_RE.search(text)
    return parse_version(hint.group(1)) if hint and _GAMEINFO_TITLE_RE.search(text) else None


def installer_version(installer: Path, tool: str | None = None) -> str | None:
    """The patch version an installer carries, from its own title line."""
    tool = tool or find_innoextract()
    if tool is None or not installer.is_file():
        return None
    try:
        proc = subprocess.Popen([tool, "--list", str(installer)],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True, errors="replace")
    except OSError:
        return None
    try:
        first = proc.stdout.readline() if proc.stdout else ""   # Listing "<name> <ver>"
    finally:
        proc.kill()
        proc.wait()
    return parse_version(first)


# ---------------------------------------------------------------------------
# The game exe
# ---------------------------------------------------------------------------

def is_large_address_aware(exe: Path) -> bool:
    """True if the PE at *exe* has the 4 GB (Large Address Aware) flag."""
    try:
        with open(exe, "rb") as f:
            head = f.read(4096)
        if head[:2] != b"MZ":
            return False
        pe = struct.unpack_from("<I", head, 0x3C)[0]
        if head[pe:pe + 4] != b"PE\0\0":
            return False
        return bool(struct.unpack_from("<H", head, pe + 4 + 18)[0] & _LAA)
    except (OSError, struct.error):
        return False


def find_game_exe(game_root: Path) -> Path | None:
    """The game's own exe: Steam installs ``vampire.exe`` (lowercase)."""
    try:
        names = os.listdir(game_root)
    except OSError:
        return None
    for n in sorted(names, key=lambda x: (x != "vampire.exe", x)):
        if n.lower() == "vampire.exe" and (game_root / n).is_file():
            return game_root / n
    return None


def _sha1(p: Path) -> str:
    return file_digest(p, "sha1")


def install_exe(patched: Path, game_root: Path, log_fn=None) -> str:
    """Make the game exe the patched one, as the official installer does.

    Returns "patched" (replaced Steam's stock exe), "updated" (already patched,
    a different build written) or "unchanged".
    """
    log = log_fn or (lambda _m: None)
    exe = find_game_exe(game_root)
    if exe is None:
        raise PatchError("vampire.exe was not found in the game folder.")
    if not is_large_address_aware(patched):
        raise PatchError("The installer's Vampire.exe isn't the 4 GB build — "
                         "refusing to install it.")
    was_patched = is_large_address_aware(exe)
    if was_patched and _sha1(exe) == _sha1(patched):
        return "unchanged"
    tmp = exe.with_name(exe.name + ".mosaic-new")
    shutil.copy2(patched, tmp)
    os.chmod(tmp, 0o755)
    os.replace(tmp, exe)             # same name/case as Steam's exe
    log(f"Installed the 4 GB-patched exe as {exe.name}.")
    return "updated" if was_patched else "patched"


def assess(game_root: Path) -> dict:
    """What the game folder already has."""
    patch = game_root / "Unofficial_Patch"
    loader_ok = ((game_root / "Loader.exe").is_file()
                 and (game_root / "Bin" / "loader").is_dir())
    exe = find_game_exe(game_root)
    installed = read_installed_version(game_root)
    return {
        "game_found": (game_root / "Vampire").is_dir(),
        "patch_version": installed[0] if installed else None,
        "patch_version_in": installed[1] if installed else None,
        "patch_installed": (not vtmb_patch_folder.is_link(game_root)
                            and patch.is_dir() and any(patch.iterdir())),
        "loader_present": loader_ok,
        "exe_found": exe is not None,
        "exe_patched": exe is not None and is_large_address_aware(exe),
    }


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------

def _require_tool(tool: "str | None") -> str:
    tool = tool or find_innoextract()
    if tool is None:
        raise PatchError(
            "innoextract is required to unpack the patch installer but wasn't "
            "found. Install it (e.g. `sudo pacman -S innoextract`, "
            "`sudo apt install innoextract`) and try again.")
    return tool


def _extract(installer: Path, out: Path, tool: str, members, *,
             progress_fn=None, cancel=None) -> bool:
    """Unpack *members* (paths below ``{app}``) into *out*, every variant of a
    file under its own name. False when cancelled."""
    from Utils.mods.mod_install import _run_extractor_cancellable
    from Utils.ui_config import load_extraction_settings
    cmd = [tool, "--exclude-temp", "--collisions=rename-all", "--silent",
           "--color=0", "--progress=1", "-d", str(out)]
    for m in members:
        cmd += ["-I", f"{_APP}/{m}"]
    cmd.append(str(installer))
    try:
        low_priority = bool(load_extraction_settings().get("low_priority", False))
    except Exception:
        low_priority = False
    try:
        rc, err, killed = _run_extractor_cancellable(
            cmd, cancel, progress_cb=progress_fn, low_priority=low_priority)
    except OSError as exc:
        raise PatchError(f"Could not run innoextract ({tool}): {exc}") from exc
    if killed:
        return False
    if rc != 0:
        tail = [ln.strip() for ln in err.splitlines() if ln.strip()][-3:]
        raise PatchError("innoextract failed: " + (" | ".join(tail) or f"exit {rc}"))
    if not (out / _APP / _PATCH_DIR).is_dir():
        raise PatchError("This installer doesn't contain Unofficial_Patch/ — "
                         "is it the Bloodlines Unofficial Patch (VTMBup*.exe)?")
    return True


def plan_variant(src_root: Path, installer: Path, variant: str,
                 ) -> "tuple[dict[str, Path], dict[str, Path]]":
    """``(kept, dropped)`` for *variant*: ``{path below {app}: unpacked file}``.

    Plus keeps everything except Basic's version of a file both have. Basic also
    drops the ~360 files only Plus has; innoextract doesn't mark those, so they
    come from the installer's header (``inno_components``).

    16 car models are spelled differently in the two variants (``copcar.mdl``,
    ``CopCar.mdl``): separate files on Linux, one file to the game. The other
    variant's spelling is in *dropped*.
    """
    if variant not in VARIANTS:
        raise PatchError(f"Unknown patch variant: {variant}")
    components: "dict[str, set[str]]" = {}
    if variant == "basic":
        from Utils.modding_tools.inno_components import file_components
        components = file_components(installer, _PATCH_DIR)
        if {"plus"} not in components.values():
            raise PatchError("Couldn't read which files of this installer belong "
                             "to the Basic patch. Choose Plus instead.")
    kept: "dict[str, tuple[int, Path]]" = {}
    dropped: "dict[str, Path]" = {}
    for dirpath, _dirs, files in os.walk(src_root):
        for fn in files:
            src = Path(dirpath) / fn
            m = _MEMBER_RE.match(fn)
            component = m["component"]
            rel = (Path(dirpath) / m["base"]).relative_to(src_root).as_posix()
            if component is not None and component not in VARIANTS:
                raise PatchError(f"This installer has a variant Mosaic doesn't "
                                 f"know: {component} ({rel})")
            wanted = component in (None, variant)
            if component is None and variant == "basic":
                owners = components.get(rel.lower())
                if owners is None:
                    raise PatchError("Couldn't tell whether this file belongs to "
                                     f"the Basic patch: {rel}")
                wanted = owners != {"plus"}
            if not wanted:
                dropped[rel] = src
                continue
            # "$0", "$1": the same file listed twice; the last one installs.
            n = int(m["n"] or 0)
            if rel not in kept or n >= kept[rel][0]:
                kept[rel] = (n, src)
    return ({rel: src for rel, (_n, src) in kept.items()},
            {rel: src for rel, src in dropped.items() if rel not in kept})


class _GameFolderSwap:
    """Moves files in and out of the game folder so that a failure half-way can
    be undone: whatever a file replaces is kept in *aside* until then."""

    def __init__(self, game_root: Path, aside: Path):
        self._root = game_root
        self._aside = aside
        # (path in the game folder, where its old file went or None), in order
        self._done: "list[tuple[Path, Path | None]]" = []
        self._new_dirs: "list[Path]" = []

    def _make_parents(self, path: Path) -> None:
        missing = []
        folder = path.parent
        while not folder.exists():
            missing.append(folder)
            folder = folder.parent
        for folder in reversed(missing):
            folder.mkdir()
            self._new_dirs.append(folder)

    def take_out(self, rel: str, to: "Path | None" = None) -> None:
        old = self._root / rel
        dest = (to or self._aside) / rel
        self._make_parents(dest)
        os.replace(old, dest)
        self._done.append((old, dest))

    def put(self, src: Path, rel: str) -> None:
        dest = self._root / rel
        if dest.is_dir() and not dest.is_symlink():
            # Never replaced: everything in it would go with the old files.
            raise PatchError(f"A folder is in the way of the patch's file {rel}. "
                             f"Move it out of the game folder and try again.")
        if os.path.lexists(dest):
            self.take_out(rel)
        self._make_parents(dest)
        os.replace(src, dest)
        self._done.append((dest, None))

    def undo(self) -> None:
        while self._done:
            path, old = self._done[-1]
            if old is None:
                path.unlink(missing_ok=True)
            else:
                os.replace(old, path)
            self._done.pop()
        for folder in reversed(self._new_dirs):
            try:
                folder.rmdir()          # only removes an empty folder
            except OSError:
                pass
        self._new_dirs.clear()


def _backup_dir(game_root: Path) -> Path:
    """A folder name not in use yet, for files the user may have edited."""
    n = 1
    while True:
        path = game_root / (f"{_PATCH_DIR}_backup" + (f"_{n}" if n > 1 else ""))
        if not os.path.lexists(path):
            return path
        n += 1


def _take_out_other_variant(dropped: "dict[str, Path]", game_root: Path,
                            swap: _GameFolderSwap, log) -> None:
    """Take out the other variant's files left by an earlier install, which would
    otherwise stay mixed in with the chosen one. One that isn't this installer's
    own (edited, or from another patch version) is kept in a backup folder."""
    backup = _backup_dir(game_root)
    removed = backed_up = 0
    for rel, src in dropped.items():
        old = game_root / rel
        if not is_allowed(rel) or not old.is_file():
            continue
        if _sha1(old) == _sha1(src):
            swap.take_out(rel)
            removed += 1
        elif rel.startswith(_PATCH_DIR + "/"):
            swap.take_out(rel, backup)
            backed_up += 1
        else:
            # Bin/loader/ also holds other mods' plugins and their settings.
            log(f"Left {rel} in place: it differs from this installer's file.")
    if removed:
        log(f"Removing {removed} file(s) of the other patch variant.")
    if backed_up:
        log(f"Moving {backed_up} changed file(s) of the other patch variant to "
            f"{backup.name}/.")


def install_patch(installer: Path, game_root: Path, tool: str | None = None,
                  *, variant: str = VARIANTS[0], log_fn=None, progress_fn=None) -> int:
    """Extract the allow-listed parts of *installer* into *game_root* and make
    the game exe the patched one.

    Returns the number of files written (the exe counts as one when it was
    installed or updated). Existing patch files are replaced (this is also the
    update path); ``Vampire/`` is never touched. When it fails half-way, the
    earlier files are put back. *progress_fn* gets ``(percent, 100)``.
    """
    log = log_fn or (lambda _m: None)
    tool = _require_tool(tool)
    if not installer.is_file():
        raise PatchError("Installer not found.")
    if not (game_root / "Vampire").is_dir():
        raise PatchError(
            "The game folder has no Vampire/ directory — check the game path.")
    if find_game_exe(game_root) is None:
        raise PatchError("vampire.exe was not found in the game folder — "
                         "check the game path.")

    log(f"Extracting the {variant.capitalize()} patch…")
    # Stage inside the game folder so the final moves are same-filesystem renames.
    stage = Path(tempfile.mkdtemp(prefix=".mosaic-vtmb-", dir=game_root))
    keep_stage = False
    try:
        _extract(installer, stage, tool, (*ALLOWED, PATCHED_EXE_IN_INSTALLER),
                 progress_fn=(lambda pct: progress_fn(pct, 100)) if progress_fn else None)
        kept, dropped = plan_variant(stage / _APP, installer, variant)
        patched = kept.pop(PATCHED_EXE_IN_INSTALLER, None)
        if patched is None:
            raise PatchError("This installer doesn't contain the patched Vampire.exe.")
        swap = _GameFolderSwap(game_root, stage / "replaced")
        # Not into the deployed profile, where it leads without an installed patch.
        linked_to = vtmb_patch_folder.remove_link(game_root)
        try:
            _take_out_other_variant(dropped, game_root, swap, log)
            written = 0
            for rel, src in kept.items():
                if not is_allowed(rel):          # belt and braces
                    continue
                swap.put(src, rel)
                written += 1
            if install_exe(patched, game_root, log) != "unchanged":
                written += 1
        except BaseException as exc:
            try:
                swap.undo()
            except OSError as undo_exc:
                keep_stage = True        # it holds the files not put back
                raise PatchError(
                    f"The install failed ({exc}) and the earlier patch couldn't be "
                    f"put back completely ({undo_exc}). The remaining files are in "
                    f"{stage / 'replaced'}.") from exc
            if linked_to is not None:
                vtmb_patch_folder.make_link(game_root, linked_to, log)
            log("The install failed; the game folder is back as it was.")
            raise
        log(f"Wrote {written} file(s) into the game folder.")
    finally:
        if not keep_stage:
            shutil.rmtree(stage, ignore_errors=True)
    if progress_fn:
        progress_fn(100, 100)
    return written


def extract_as_mod(installer: Path, dest: Path, variant: str = VARIANTS[0],
                   tool: str | None = None, *, log_fn=None, progress_fn=None,
                   cancel=None) -> bool:
    """Unpack *installer* into *dest* laid out as a mod archive: the contents of
    ``Unofficial_Patch/`` at the top, beside ``Vampire.exe`` and ``Bin/loader/``
    (which the mod installer moves to the mod's "- Root" folder).

    ``Vampire/`` and ``Bin/*.dll`` stay out, as in :func:`install_patch`, and so
    do the tools and walkthroughs in ``Patch_Extras/``: a mod's files all deploy
    into the -game folder. Returns False when *cancel* was set. *progress_fn*
    gets a percent.
    """
    log = log_fn or (lambda _m: None)
    tool = _require_tool(tool)
    members = [a for a in ALLOWED if a != "Patch_Extras"]
    log(f"Extracting the {variant.capitalize()} patch…")
    if not _extract(installer, dest, tool, (*members, PATCHED_EXE_IN_INSTALLER),
                    progress_fn=progress_fn, cancel=cancel):
        return False
    src_root = dest / _APP
    kept, _dropped = plan_variant(src_root, installer, variant)
    if PATCHED_EXE_IN_INSTALLER not in kept:
        raise PatchError("This installer doesn't contain the patched Vampire.exe.")
    for rel, src in kept.items():
        target = dest / rel.removeprefix(_PATCH_DIR + "/")
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(src, target)
    shutil.rmtree(src_root)          # the other variant's files
    return True
