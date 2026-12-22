"""
vampire_bloodlines.py
Game handler for Vampire: The Masquerade - Bloodlines.

Source-engine mod folders:
  Mods never touch the vanilla ``Vampire/`` folder. Each Mosaic profile
  deploys into its own sibling folder, ``Mosaic_<profile>/``, which the game
  loads with ``Vampire.exe -game Mosaic_<profile>`` (mod folder names must
  contain no spaces). ``-game`` is provided by the Bloodlines Advanced EXE
  Loader (``Loader.exe`` + ``Bin/loader``), bundled with the Unofficial Patch.

Layering (lowest → highest priority):
  Vampire/            vanilla, never written
  Unofficial_Patch/   base patch layer, populated by the Unofficial Patch wizard;
                      without one, a link to Mosaic_<profile>/ while deployed, for
                      mods that look there (Utils/modding_tools/vtmb_patch_folder.py)
  Mosaic_<profile>/   staged mods deployed on top of the patch layer

Launching:
  Play runs ``steam -applaunch 2600 -game Mosaic_<profile>`` (steam://rungameid
  drops arguments). Steam's own ``vampire.exe`` is a 25 KB stub without the 4 GB
  flag; the Unofficial Patch wizard replaces it with the patched Advanced EXE, as
  the official installer does under Wine. Deploy warns while it is unpatched.

Scripts under python/ are plain .py files run by the game's embedded Python 2.1
interpreter; Mosaic only links or copies them and never byte-compiles anything.
"""

import json
import os
import re
import shutil
import tempfile
import time
import uuid
from pathlib import Path

from Games.base_game import BaseGame, WizardTool
from Utils.deploy.deploy import (
    _DEPLOY_MARKER_NAME,
    CustomRule,
    LinkMode,
    RestoreRefusedError,
    cleanup_custom_deploy_dirs,
    deploy_core,
    deploy_custom_rules,
    deploy_filemap,
    expand_separator_deploy_paths,
    load_per_mod_strip_prefixes,
    load_separator_deploy_paths,
    move_to_core,
    restore_custom_rules,
    restore_data_core,
)
from Utils.deploy.deploy_warning import DeployWarning
from Utils.file_hash import file_digest
from Utils.modding_tools import vtmb_patch_folder
from Utils.modding_tools.vtmb_patch_folder import MOD_DIR_PREFIX as _MOD_DIR_PREFIX
from Utils.modding_tools.vtmb_patch_folder import PATCH_DIR as _PATCH_DIR
from Utils.mods.modlist import read_modlist
from Utils.path_utils import find_child_ci

# Files the game rewrites at runtime. They must be real per-profile copies: a link
# into the patch layer or a mod's staged folder would let the engine write straight
# through it into the shared layer (it did, overwriting the HD overhaul's own
# textures). Once rescued to Overwrite on Restore they are redeployed from there,
# so they survive the Restore + Deploy of every Play.
#   * cfg/config.cfg — the game's own settings.
#   * the hacking-terminal files — the player's name is written into them at load.
#   * the outputs of the Unofficial Patch's "Vampire hunter switch" (python/
#     vamputil.py copies "<file> - hunter/vampire" variants over these base files
#     according to the character's clan); the list is every copyfile() destination
#     in patch 12.0.
_MUTABLE_PATCH_FILES = (
    "cfg/config.cfg",
    "vdata/hackterminals/*.txt",
    "materials/hud/disciplines/bloodheal.tth",
    "materials/hud/disciplines/bloodheal.ttz",
    "materials/hud/disciplines/bloodheal_base.tth",
    "materials/hud/disciplines/bloodheal_base.ttz",
    "materials/hud/new_ui/bloodbar.vmt",
    "materials/hud/new_ui/bloodbar/bloodbar.vmt",
    "materials/hud/new_ui/bloodbarbottom.vmt",
    "materials/hud/new_ui/bloodbarfill.vmt",
    "materials/hud/new_ui/blooduseglow.vmt",
    "materials/hud/new_ui/blooduseiconglow.vmt",
    "materials/interface/charactermaintenance/cm_topbar.tth",
    "materials/interface/charactermaintenance/cm_topbar.ttz",
    "scripts/kb_act.lst",
    "sound/interface/infobar/need_more_blood.wav",
    "vdata/items/item_a_body_armor.txt",
    "vdata/items/item_a_hvy_cloth.txt",
    "vdata/items/item_a_hvy_leather.txt",
    "vdata/items/item_a_lt_leather.txt",
    "vdata/signs/death.txt",
    "vdata/system/credits.txt",
    "vdata/system/stats.txt",
    "vdata/system/strings.txt",
    "vdata/system/traiteffects000.txt",
)
_PRIVATE_MANIFEST = "private_copies.json"     # in the profile dir; rel -> sha1 at copy time
_STATE_MANIFEST = "saved_state.json"          # in the profile dir; rels the deploy placed
_ROOT_RUNTIME_DIR = "root_runtime"            # in the profile dir; what Loader plugins wrote
_ROOT_RUNTIME_LOG = "root_runtime_placed.txt"  # in the profile dir; "<game rel>\t<rel>"
_ROOT_RUNTIME_TAKEN = "root_runtime_taken.txt"  # in the profile dir; lines of the above moved back
# Folders of per-profile game state (saves, per-map HL1-3 state). Restore moves
# them to Overwrite; because the filemap is not rebuilt between that Restore and
# the next Deploy, they are copied back from Overwrite on every deploy.
_STATE_DIRS = ("save",)

_STEAM_ID = "2600"
_VANILLA_DIR = "Vampire"


def _mod_dir_name(profile: str) -> str:
    """Return the ``-game`` folder name for a profile (no spaces allowed)."""
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", profile or "default").strip("_")
    return _MOD_DIR_PREFIX + (safe or "default")


class VampireBloodlines(BaseGame):

    # -----------------------------------------------------------------------
    # Identity
    # -----------------------------------------------------------------------

    @property
    def name(self) -> str:
        return "Vampire: The Masquerade - Bloodlines"

    @property
    def game_id(self) -> str:
        return "vampire_bloodlines"

    @property
    def exe_name(self) -> str:
        # Steam installs it lowercase; Linux paths are case-sensitive.
        return "vampire.exe"

    @property
    def exe_name_alts(self) -> list[str]:
        return ["Vampire.exe"]

    @property
    def steam_id(self) -> str:
        return _STEAM_ID

    @property
    def nexus_game_domain(self) -> str:
        return "vampirebloodlines"

    reshade_dll = 'd3d9.dll'

    reshade_arch = 32

    # -----------------------------------------------------------------------
    # Mod archive layout
    # -----------------------------------------------------------------------

    @property
    def mod_folder_strip_prefixes(self) -> set[str]:
        # Pre-Loader mods ship a renamed copy of the vanilla "Vampire" tree.
        return {"vampire", _PATCH_DIR.lower()}

    def known_game_files(self) -> "frozenset[str]":
        """Everything in Vampire/: its packs' contents and its loose files.
        Read once per change of those packs (about 0.05 s for the 71,000)."""
        if self._game_path is None:
            return frozenset()
        vanilla = self._game_path / _VANILLA_DIR
        try:
            stamp = (str(vanilla), tuple(sorted(
                (p.name, p.stat().st_size, p.stat().st_mtime_ns)
                for p in vanilla.iterdir() if p.suffix.lower() == ".vpk")))
        except OSError:
            return frozenset()
        cached = getattr(self, "_known_files_cache", None)
        if cached is None or cached[0] != stamp:
            from Utils.modding_tools.vtmb_vpk import game_files
            cached = (stamp, game_files(vanilla))
            self._known_files_cache = cached
        return cached[1]

    @property
    def mod_required_top_level_folders(self) -> set[str]:
        return {
            "cfg", "cl_dlls", "dlg", "dlls", "maps", "materials", "media",
            "models", "particles", "python", "resource", "scripts", "sound",
            "textures", "vdata",
        }

    mod_auto_strip_until_required = True

    @property
    def mod_root_folder_signal_dirs(self) -> set[str]:
        # Bin/ only exists in the install root (the Loader reads its plugins
        # from Bin/loader); the vanilla "Vampire" data tree has none. An archive
        # whose top level is bin/ (CaineWorld, CainePad, other Loader plugins)
        # is a root-folder payload.
        return {"bin"}

    @property
    def mod_root_loose_file_exts(self) -> set[str]:
        # Overhauls ship a patched Vampire.exe / Loader.exe beside maps/ and
        # materials/; the HD Overhaul ships d3d9.dll, dxgi.dll... The -game
        # folder never holds a loose .exe or .dll (its DLLs live in cl_dlls/
        # and dlls/), so at an archive's top level these are game-root files
        # -- except the game's own DLLs (mod_root_loose_file_skip_names).
        return {".exe", ".dll"}

    @property
    def mod_root_loose_file_skip_names(self) -> set[str]:
        # The game's own DLLs, which a patch may ship loose: the -game
        # folder's (dlls/vampire.dll, cl_dlls/client.dll + gameui.dll) and
        # the engine's in Bin/. In the game root they would be ignored, so
        # such an archive gets the Set-Prefix prompt instead.
        return {
            "vampire.dll", "client.dll", "gameui.dll",
            "binkw32.dll", "engine.dll", "filesystem_stdio.dll", "launcher.dll",
            "materialsystem.dll", "mss32.dll", "mss32a.dll", "msvcirt.dll",
            "msvcp60.dll", "msvcrt.dll", "shaderapidx9.dll",
            "shaderapiempty.dll", "stdshader_dbg.dll", "stdshader_dx6.dll",
            "stdshader_dx7.dll", "stdshader_dx8.dll", "stdshader_dx9.dll",
            "studiorender.dll", "tier0.dll", "vampire_python21.dll",
            "vaudio_miles.dll", "vgui2.dll", "vguimatsurface.dll",
            "voice_miles.dll", "vphysics.dll", "vstdlib.dll", "zlib1.dll",
        }

    @property
    def mod_root_loose_file_dests(self) -> dict[str, str]:
        # A Loader plugin shipped as bare files (VTMB Cheat Menu 0.8:
        # cheat_menu.vtm + cheat_menu.ini). The Loader reads both from
        # Bin/loader; the .vtm routing rule below would move only the .vtm.
        return {".vtm": "bin/loader"}

    def _routing_rules(self, profile: str | None = None) -> list[CustomRule]:
        return [
            # Loader plug-ins are read from <game root>/Bin/loader, not from the
            # -game folder; they need the Unofficial Patch's Loader.
            CustomRule(dest="Bin/loader", extensions=[".vtm"], flatten=True,
                       root_install=True),
            # A loose .res (UI scheme, e.g. trackerscheme.res) belongs in resource/.
            CustomRule(dest=f"{self.get_mod_dir_name(profile)}/resource",
                       extensions=[".res"], loose_only=True, flatten=True),
        ]

    @property
    def custom_routing_rules(self) -> list[CustomRule]:
        return self._routing_rules()

    supports_bain = True

    def installer_variants(self, archive: Path) -> "tuple[str, ...]":
        """The Unofficial Patch (VTMBup….exe) installed as a mod instead of
        through the wizard, e.g. to keep a patch version per profile."""
        from Utils.modding_tools.vtmb_patch import VARIANTS, is_installer
        return tuple(v.capitalize() for v in VARIANTS) if is_installer(archive) else ()

    def extract_installer(self, archive: Path, dest: Path, variant: str, *,
                          log_fn, progress_cb=None, cancel=None,
                          error_sink: "list[str] | None" = None) -> bool:
        from Utils.modding_tools.vtmb_patch import PatchError, extract_as_mod
        try:
            return extract_as_mod(archive, dest, variant.lower(), log_fn=log_fn,
                                  progress_fn=progress_cb, cancel=cancel)
        except (PatchError, OSError) as exc:
            if error_sink is not None:
                error_sink.append(str(exc))
            return False

    @property
    def conflict_ignore_filenames(self) -> set[str]:
        # The Unofficial Patch locks config.cfg on purpose; mods must not fight over it.
        return {"config.cfg"}

    @property
    def excluded_loose_filenames(self) -> set[str]:
        # Readmes and licences that mods leave loose at their top: nothing reads
        # them there, and with names many mods share (LICENSE, README.md) they
        # only showed up as conflicts. Documents only (text, Markdown, HTML, or
        # the usual names without an extension): anything else a mod puts there
        # (gameinfo.txt, pack*.vpk, Vampire.exe, a picture, a .dll) still deploys.
        names = ("*readme*", "*license*", "*licence*", "notice", "*changelog*",
                 "*credits*", "install", "installation*", "instructions",
                 "*references", "technical_notes", "sha256sums")
        return ({n + ext for n in names for ext in (".txt", ".md", ".html")}
                | {"license", "licence", "notice", "readme", "copying"})

    # -----------------------------------------------------------------------
    # Paths
    # -----------------------------------------------------------------------

    def _active_profile_name(self) -> str:
        pdir = self._active_profile_dir
        return pdir.name if pdir is not None else "default"

    def get_mod_dir_name(self, profile: str | None = None) -> str:
        return _mod_dir_name(profile or self._active_profile_name())

    def get_patch_path(self) -> Path | None:
        """The Unofficial Patch base layer (sibling of Vampire/)."""
        if self._game_path is None:
            return None
        return self._game_path / _PATCH_DIR

    def get_mod_data_path(self) -> Path | None:
        """Deploy target: the active profile's own -game folder."""
        if self._game_path is None:
            return None
        return self._game_path / self.get_mod_dir_name()

    # -----------------------------------------------------------------------
    # Files the game root mods write
    # -----------------------------------------------------------------------

    def runtime_snapshot_exclude_dirs(self) -> set[str] | None:
        """Everything but what the root mods write into (Bin/, new folders and
        the root itself). Loader plugins write their .ini, logs and caches into
        Bin/loader; without the snapshot these stayed in the game folder after
        Restore and every profile read the last one's settings. The -game
        folders (Restore rescues their files itself), Vampire/ (never written
        to) and Docs/ stay out."""
        if self._game_path is None:
            return None
        out = {_VANILLA_DIR.lower(), "docs", _PATCH_DIR.lower()}
        try:
            with os.scandir(self._game_path) as it:
                for e in it:
                    low = e.name.lower()
                    if (e.is_dir(follow_symlinks=False)
                            and (low.startswith(_MOD_DIR_PREFIX.lower())
                                 or low.endswith("_core"))):
                        out.add(low)
        except OSError:
            pass
        return out

    def root_restore_protect_dirs(self) -> set[str]:
        # The default follows runtime_snapshot_exclude_dirs; no root mod file
        # here has a vanilla copy kept by another restore.
        return set()

    def _root_mod_rels(self) -> "set[str]":
        """Lowercased game-root paths the root mods ship (they win over a file
        a plugin once wrote there)."""
        out: set[str] = set()
        fm_root = self.get_effective_filemap_path().parent / "filemap_root.txt"
        try:
            with fm_root.open(encoding="utf-8") as f:
                out |= {line.split("\t", 1)[0].replace("\\", "/").lower()
                        for line in f if "\t" in line}
        except OSError:
            pass
        rf = self.get_effective_root_folder_path()
        if rf.is_dir():
            out |= {p.relative_to(rf).as_posix().lower()
                    for p in rf.rglob("*") if p.is_file()}
        return out

    def _place_root_runtime(self, profile_dir: Path, log) -> int:
        """Copy back what the Loader plugins wrote during this profile's last
        run (root_runtime/ in the profile), before the root mods land. In the
        profile, not in Root_Folder/: profiles without their own mods share
        that one, and would share these settings with it. Copies, so Restore
        takes back whatever the plugin made of them."""
        src_root = profile_dir / _ROOT_RUNTIME_DIR
        if self._game_path is None or not src_root.is_dir():
            return 0
        from Utils.deploy.deploy_shared import _resolve_root_path
        taken = self._root_mod_rels()
        rels = sorted(p.relative_to(src_root).as_posix() for p in src_root.rglob("*")
                      if p.is_file() and not p.is_symlink())
        log_path = profile_dir / _ROOT_RUNTIME_LOG
        if not log_path.exists():
            # Left by a Restore that finished all but its last step; this
            # deploy starts a new record. (With a record still there, a Restore
            # didn't finish: both are kept, and this one is added to.)
            (profile_dir / _ROOT_RUNTIME_TAKEN).unlink(missing_ok=True)
        placed: list[str] = []
        cache: dict = {}
        # Each line after its copy landed (a line for a copy that never landed
        # would read, at Restore, as a file the plugin deleted), as it goes: a
        # deploy cut short still has them taken back.
        with log_path.open("a", encoding="utf-8") as record:
            for rel in rels:
                if rel.lower() in taken:
                    continue
                dst = _resolve_root_path(self._game_path, Path(rel), cache)
                if os.path.lexists(dst):
                    continue
                # Under another name first: a copy that fails half-way must not
                # leave a partial file the snapshot would take for the game's.
                # (A new name of its own, made here, so no file is overwritten;
                # short, so a name near the length limit still has room.)
                part = None
                try:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    fd, tmp = tempfile.mkstemp(prefix=".mosaic-part-", dir=dst.parent)
                    os.close(fd)
                    part = Path(tmp)
                    shutil.copy2(src_root / rel, part)
                    os.replace(part, dst)
                except OSError as exc:
                    if part is not None:
                        part.unlink(missing_ok=True)
                    log(f"  WARN: could not put back {rel}: {exc}")
                    continue
                line = dst.relative_to(self._game_path).as_posix() + "\t" + rel
                placed.append(line)
                record.write(line + "\n")
                record.flush()
        if placed:
            log(f"  Put back {len(placed)} file(s) the game root mods wrote last time.")
        return len(placed)

    def _take_back_root_runtime(self, profile_dir: Path, log) -> int:
        """Move what the Loader plugins have in the game root into the
        profile's root_runtime/: the files the deploy put back (as the plugin
        left them; one it deleted is forgotten) and those new since deploy."""
        from Utils.deploy.deploy import _FILEMAP_SNAPSHOT_NAME, _move_runtime_files
        if self._game_path is None:
            return 0
        dest = profile_dir / _ROOT_RUNTIME_DIR
        log_path = profile_dir / _ROOT_RUNTIME_LOG
        # Each file is noted here before it is moved, so a Restore that stopped
        # half-way and is run again tells a file it already took back (noted,
        # gone from the game root) from one the plugin deleted (not noted).
        taken_path = profile_dir / _ROOT_RUNTIME_TAKEN
        moved = 0
        if log_path.is_file():
            try:
                taken = set(taken_path.read_text(encoding="utf-8").splitlines())
            except FileNotFoundError:
                taken = set()
            # Any other read error propagates: guessing "nothing taken" would
            # forget the saved copies of files already moved back.
            with taken_path.open("a", encoding="utf-8") as noted:
                for line in log_path.read_text(encoding="utf-8").splitlines():
                    game_rel, _tab, rel = line.partition("\t")
                    if not rel:
                        continue
                    src, kept = self._game_path / game_rel, dest / rel
                    if src.is_symlink() or (src.is_file() and src.stat().st_nlink > 1):
                        continue                # a mod's own file took the path
                    if not src.is_file():
                        if line not in taken:
                            kept.unlink(missing_ok=True)    # the plugin deleted it
                        continue
                    if line not in taken:
                        noted.write(line + "\n")
                        noted.flush()
                        os.fsync(noted.fileno())
                    kept.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(src), str(kept))
                    moved += 1
            log_path.unlink()
        taken_path.unlink(missing_ok=True)
        snap = self.get_effective_filemap_path().parent / _FILEMAP_SNAPSHOT_NAME
        if snap.is_file():
            moved += _move_runtime_files(self._game_path, snap, dest, log_fn=log,
                                         exclude_dirs=self.runtime_snapshot_exclude_dirs())
            snap.unlink()
        if moved:
            log(f"  Kept {moved} file(s) the game root mods wrote → {_ROOT_RUNTIME_DIR}/.")
        return moved

    def _root_deploy_logs(self) -> "list[Path]":
        """Root-folder deploy logs still in place: a Restore hasn't run."""
        root = self.get_profile_root()
        logs = [root / "root_folder_deployed.txt"]
        try:
            logs += [p / "root_folder_deployed.txt"
                     for p in (root / "profiles").iterdir() if p.is_dir()]
        except OSError:
            pass
        return [p for p in logs if p.is_file()]

    def clean_game_root_leftovers(self, log_fn=None) -> int:
        """Move what isn't part of the Steam install out of the game root.

        The game ships no Bin/loader: everything in it, and every other file
        the Steam depot manifests don't list, came from mods or was written by
        them. Moved (not deleted) to ``game_folder_leftovers/<time>/`` in the
        staging folder, since a tuned .ini may be among them. Vampire/, the
        -game folders and a classic Unofficial_Patch/ install are left alone;
        with a classic install its Loader in Bin/loader is too.

        Returns the number of files moved; 0 when the manifests can't be read
        (not a Steam install). Raises RuntimeError while root files are
        deployed.
        """
        _log = log_fn or (lambda _: None)
        if self._game_path is None:
            return 0
        # Before anything is touched, the caller's link sweep of the profile
        # folder included: a deployment without root mods leaves no root log.
        if (self.get_deploy_active() or self._root_deploy_logs()
                or vtmb_patch_folder.is_link(self._game_path)):
            raise RuntimeError(
                "Mods are deployed to the game folder. Restore first, then "
                "clean the game folder.")
        from Utils.steam.depot_manifest import installed_files
        vanilla = installed_files(self._game_path, self.steam_id)
        if vanilla is not None and self.exe_name.lower() not in vanilla:
            vanilla = None      # not this game's list, or not all of it
        if vanilla is None:
            _log("Clean: no Steam depot manifest found for this install — "
                 "game folder leftovers not checked.")
            return 0
        vanilla_dirs = {"/".join(p.split("/")[:i])
                        for p in vanilla for i in range(1, p.count("/") + 1)}
        patch = self._game_path / _PATCH_DIR
        classic_patch = patch.is_dir() and not patch.is_symlink()
        prefix = _MOD_DIR_PREFIX.lower()

        def left_alone(rel_dir: str) -> bool:
            low = rel_dir.lower()
            top = low.split("/", 1)[0]
            if (top == _VANILLA_DIR.lower() or top.startswith(prefix)
                    or top.endswith("_core")):
                return True
            return classic_patch and (
                top == _PATCH_DIR.lower()
                or low == "bin/loader" or low.startswith("bin/loader/"))

        dest_root = (self.get_profile_root() / "game_folder_leftovers"
                     / time.strftime("%Y-%m-%d_%H-%M-%S"))
        moved = 0
        root_str = str(self._game_path)
        for dirpath, dirnames, filenames in os.walk(root_str, topdown=True):
            rel_dir = os.path.relpath(dirpath, root_str).replace("\\", "/")
            rel_dir = "" if rel_dir == "." else rel_dir
            dirnames[:] = [
                d for d in dirnames
                if not left_alone(f"{rel_dir}/{d}".lstrip("/"))
                and not os.path.islink(os.path.join(dirpath, d))]
            for f in filenames:
                rel = f"{rel_dir}/{f}".lstrip("/")
                if rel.lower() in vanilla:
                    continue
                dst = dest_root / rel
                try:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(os.path.join(dirpath, f), str(dst))
                except OSError as exc:
                    _log(f"  Could not move {rel}: {exc}")
                    continue
                moved += 1
        # Folders the moves emptied, deepest first; never one the game ships.
        for dirpath, _dirnames, _files in os.walk(root_str, topdown=False):
            rel_dir = os.path.relpath(dirpath, root_str).replace("\\", "/")
            if (rel_dir == "." or rel_dir.lower() in vanilla_dirs
                    or left_alone(rel_dir) or os.path.islink(dirpath)):
                continue
            try:
                os.rmdir(dirpath)
            except OSError:
                pass
        if moved:
            _log(f"Clean: moved {moved} file(s) that aren't part of the game "
                 f"to {dest_root}")
        return moved

    # -----------------------------------------------------------------------
    # Launch
    # -----------------------------------------------------------------------

    @property
    def frameworks(self) -> dict[str, str]:
        """The Unofficial Patch, so Nexus requirements naming it count as met and
        the framework banner reports it. It is a base layer installed by the
        wizard (or prepatched, e.g. GOG), not a Mosaic mod, so detection is by
        its version file — in Unofficial_Patch/, the vanilla
        Vampire/ folder, or the active profile's own -game folder, whichever
        holds it.

        The -game folder matters for a Wabbajack modlist: those ship the patch
        as an ordinary mod and deploy it there instead of installing the
        wizard's Unofficial_Patch/ layer, so without it a fully installed
        modlist still reported the patch as present but not deployed."""
        from Utils.modding_tools.vtmb_patch import read_installed_version
        folder = _PATCH_DIR
        if self._game_path is not None:
            extra: "tuple[str, ...]" = ()
            try:
                mod_dir = self.get_mod_dir_name()
                if mod_dir:
                    extra = (mod_dir,)
            except Exception:
                pass
            found = read_installed_version(self._game_path, extra)
            if found:
                folder = found[1]
        return {"Unofficial Patch": f"{folder}/resource/gameui_english.txt"}

    def offsite_mod_satisfied(self, name: str) -> bool:
        """A collection that lists the Unofficial Patch installer (VTMBup…exe) as an
        off-site download doesn't need it when this patch or a newer one is already
        installed — the patch is a base layer, not a mod, and collections often pin
        an older one."""
        from Utils.modding_tools.vtmb_patch import (
            installed_version_satisfies,
            version_from_installer_name,
        )
        wanted = version_from_installer_name(name)
        return (wanted is not None and self._game_path is not None
                and installed_version_satisfies(self._game_path, wanted))

    @property
    def framework_launch_exes(self) -> dict[str, str]:
        # The Loader's own picker lists every mod folder in the game directory
        # (Vanilla, Unofficial_Patch, Mosaic_<profile>, total conversions such
        # as The Final Nights Reborn) and starts the chosen one. No -game here.
        return {"VTMB Loader": "Loader.exe"}

    def get_launch_command(self) -> "list[str] | None":
        """Steam with ``-game`` (steam://rungameid drops args)."""
        cmd = ["steam", "-applaunch", _STEAM_ID, "-game", self.get_mod_dir_name()]
        if Path("/.flatpak-info").exists() and shutil.which("flatpak-spawn"):
            return ["flatpak-spawn", "--host", *cmd]
        return cmd

    # -----------------------------------------------------------------------
    # Wizards
    # -----------------------------------------------------------------------

    @property
    def wizard_tools(self) -> list[WizardTool]:
        return self._base_wizard_tools() + [
            WizardTool(
                id="install_unofficial_patch",
                label="Install Unofficial Patch",
                description=(
                    "Download the Unofficial Patch (Nexus mod 80) and unpack "
                    "Unofficial_Patch/, the Loader and the 4 GB-patched "
                    "Vampire.exe. Never touches Vampire/ or Steam's exe."
                ),
                dialog_class_path="wizards.vtmb_patch.VtmbPatchWizard",
            ),
        ]

    # -----------------------------------------------------------------------
    # Deployment
    # -----------------------------------------------------------------------

    def _check_target(self, target: Path) -> None:
        """Hard guard: never write into the vanilla Vampire/ folder, nor through a
        link in the place of the profile's folder (or of its backup): Mosaic makes
        those itself, and a Restore clears them."""
        if self._game_path is None:
            raise RuntimeError("Game path is not configured.")
        vanilla = (self._game_path / _VANILLA_DIR).resolve()
        resolved = target.resolve()
        if resolved == vanilla or vanilla in resolved.parents:
            raise RestoreRefusedError(
                f"Refusing to deploy into the vanilla {_VANILLA_DIR}/ folder: {target}"
            )
        for folder in (target, target.with_name(target.name + "_Core")):
            if folder.is_symlink():
                raise RestoreRefusedError(
                    f"{folder} is a link to {os.readlink(folder)}. Nothing was changed. "
                    "Move the link out of the game folder and try again."
                )

    @staticmethod
    def _check_readable(mod_dir: Path) -> None:
        """Refuse to go on when part of the profile's folder can't be read: a save
        that can't be seen would count as one the game deleted, or be cleared
        without being saved to Overwrite."""
        def stop(exc: OSError) -> None:
            if not isinstance(exc, FileNotFoundError):
                raise RestoreRefusedError(
                    f"Can't read {exc.filename or mod_dir} ({exc.strerror or exc}). "
                    "Nothing was changed, as your saves could be in there.") from exc
        for dirpath, _dirs, _files in os.walk(mod_dir, onerror=stop):
            # Listing a folder isn't enough to see what its files are.
            if not os.access(dirpath, os.X_OK):
                stop(PermissionError(13, "no permission to open it", dirpath))

    @staticmethod
    def _mutable_rels(*layers: "Path | None") -> list[str]:
        """Paths (relative to a layer root) matching _MUTABLE_PATCH_FILES in any of
        *layers* — the patch layer, the saved copies in Overwrite, the profile folder."""
        out: set[str] = set()
        for root in layers:
            if root is None or not root.is_dir():
                continue
            for pattern in _MUTABLE_PATCH_FILES:
                if any(c in pattern for c in "*?["):
                    out.update(p.relative_to(root).as_posix()
                               for p in root.glob(pattern) if p.is_file())
                elif (root / pattern).is_file():
                    out.add(pattern)
        return sorted(out)

    @staticmethod
    def _sha1(path: Path) -> str:
        return file_digest(path, "sha1")

    @staticmethod
    def _load_manifest(profile_dir: "Path | None") -> dict:
        try:
            return json.loads((profile_dir / _PRIVATE_MANIFEST).read_text("utf-8"))
        except (OSError, ValueError, AttributeError, TypeError):
            return {}

    @staticmethod
    def _save_manifest(profile_dir: "Path | None", data: dict) -> None:
        # Never create the folder: a Restore for a profile that was removed
        # (still the last-deployed one) would bring it back as an empty profile.
        if profile_dir is None:
            return
        try:
            if not profile_dir.is_dir():     # may raise (e.g. PermissionError) on 3.12
                return
            (profile_dir / _PRIVATE_MANIFEST).write_text(json.dumps(data, indent=0), "utf-8")
        except OSError:
            pass

    @staticmethod
    def _read_state_manifest(profile_dir: "Path | None") -> "tuple[list[str], str]":
        """The saves the last deploy placed, and that deploy's own code ("" from
        a version that had none)."""
        try:
            data = json.loads((profile_dir / _STATE_MANIFEST).read_text("utf-8"))
        except (OSError, ValueError, AttributeError, TypeError):
            return [], ""
        rels, code = (data.get("saves"), data.get("code")) if isinstance(data, dict) \
            else (data, "")
        return ([str(r) for r in rels] if isinstance(rels, list) else [],
                code if isinstance(code, str) else "")

    @staticmethod
    def _load_state_manifest(profile_dir: "Path | None") -> "list[str]":
        return VampireBloodlines._read_state_manifest(profile_dir)[0]

    @staticmethod
    def _folder_mark(folder: Path, code: str) -> str:
        """What the marker in a folder of saves says: only true for this folder (not
        for a copy of it) and for this deploy (not when it was put back later)."""
        st = os.stat(folder)
        return f"{code} {st.st_dev} {st.st_ino}"

    @staticmethod
    def _is_own_folder(mod_dir: Path, folder: Path) -> bool:
        """False when *folder*, in *mod_dir*, is reached through a link (*mod_dir*
        itself can be one): it is somewhere else then, in a mod say, and nothing
        there is ours to change. The game's folder may be behind a link."""
        inside = Path(os.path.realpath(mod_dir.parent)) / folder.relative_to(mod_dir.parent)
        return Path(os.path.realpath(folder)) == inside

    @staticmethod
    def _mark_folder(mod_dir: Path, folder: Path, code: str) -> None:
        """Put the marker in a folder of saves; see _drop_deleted_saved_state."""
        if not VampireBloodlines._is_own_folder(mod_dir, folder):
            return
        # A new file in its place, never written through: a mod can ship one of
        # that name, which is then a link to the mod's own.
        fd, tmp = tempfile.mkstemp(prefix=_DEPLOY_MARKER_NAME, dir=folder)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(VampireBloodlines._folder_mark(folder, code))
        os.replace(tmp, folder / _DEPLOY_MARKER_NAME)

    @staticmethod
    def _save_state_manifest(profile_dir: "Path | None", rels: "list[str]",
                             code: str = "") -> None:
        if profile_dir is None:
            return
        try:
            if not profile_dir.is_dir():     # see _save_manifest
                return
            (profile_dir / _STATE_MANIFEST).write_text(
                json.dumps({"code": code, "saves": sorted(set(rels))}, indent=0), "utf-8")
        except OSError:
            pass

    @staticmethod
    def _drop_unchanged_private_copies(mod_dir: Path, profile_dir: "Path | None", log) -> int:
        """Before Restore: delete private copies still identical to what they were
        when made, so only real changes are rescued to Overwrite (an unchanged copy
        saved there would later shadow an updated patch or mod file)."""
        manifest = VampireBloodlines._load_manifest(profile_dir)
        dropped = 0
        for rel, original in manifest.items():
            dest = mod_dir / rel
            try:
                # Only a real file of this folder's own: one reached through a
                # folder that is a link, or a hard link, belongs to a mod.
                if (dest.is_file() and not dest.is_symlink()
                        and dest.stat().st_nlink == 1
                        and VampireBloodlines._is_own_folder(mod_dir, dest.parent)
                        and VampireBloodlines._sha1(dest) == original):
                    dest.unlink()
                    dropped += 1
            except OSError as exc:
                log(f"  WARN: could not check {rel}: {exc}")
        return dropped

    @staticmethod
    def _materialize_mutable_files(mod_dir: Path, patch_dir: Path,
                                   overwrite_dir: "Path | None",
                                   profile_dir: "Path | None", log) -> int:
        """Give runtime-written files a private, real copy in the profile folder,
        so the engine never writes into a shared layer (the patch or a mod).

        The copy comes from the user's rescued copy in Overwrite when there is
        one (Restore moves runtime files there, but the filemap is not
        necessarily rebuilt before the next deploy, so it can't be relied on to
        redeploy them); otherwise from whatever the deploy linked there — the
        patch default or a mod that overrides it (e.g. the HD overhaul). That also
        covers a file nothing ships at all (a pristine patch has no
        cfg/config.cfg): the game creates it, Restore saves it, and it comes back.
        A file already placed from Overwrite is left alone.
        """
        done = from_saved = 0
        manifest: dict[str, str] = {}
        overwrite_real = Path(os.path.realpath(overwrite_dir)) if overwrite_dir else None
        # The profile folder itself is a source too: a mod may ship one of these
        # files even when the patch doesn't.
        for rel in VampireBloodlines._mutable_rels(patch_dir, overwrite_dir, mod_dir):
            dest = mod_dir / rel
            saved = overwrite_dir / rel if overwrite_dir is not None else None
            has_saved = saved is not None and saved.is_file()
            try:
                linked = dest.is_symlink() or (dest.is_file() and dest.stat().st_nlink > 1)
                if dest.is_symlink() or dest.exists():
                    if not linked:
                        continue                          # already a private real file
                    target = Path(os.path.realpath(dest))
                    if overwrite_real is not None and overwrite_real in target.parents:
                        continue                          # placed from Overwrite: that IS the saved copy
                    if not target.is_file():
                        continue
                    src = saved if has_saved else target
                elif has_saved:
                    src = saved
                else:
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                tmp = dest.with_name(dest.name + ".mm-private")
                shutil.copy2(src, tmp)
                os.chmod(tmp, 0o644)
                os.replace(tmp, dest)                     # replaces a symlink itself, not its target
                manifest[rel] = VampireBloodlines._sha1(dest)
                done += 1
                from_saved += src == saved
            except OSError as exc:
                log(f"  WARN: could not make {rel} a private copy: {exc}")
        VampireBloodlines._save_manifest(profile_dir, manifest)
        if done:
            log(f"  Made {done} runtime-written file(s) private to this profile "
                f"({from_saved} from your saved copy, {done - from_saved} from the layer below).")
        return done

    @staticmethod
    def _links_into(path: Path, folder: Path) -> bool:
        """True if *path* is a link (or hardlink) resolving inside *folder*.

        Used to tell a save the deploy linked back out of the profile's own
        overwrite folder from one a mod supplies.
        """
        try:
            if not (path.is_symlink() or
                    (path.is_file() and path.stat().st_nlink > 1)):
                return False
            return folder in Path(os.path.realpath(path)).parents
        except OSError:
            return False

    @staticmethod
    def _place_saved_state(mod_dir: Path, overwrite_dir: "Path | None",
                           profile_dir: "Path | None", log) -> int:
        """Bring saves back from Overwrite after a Restore, as real files.

        Copies (never replaces) every file under overwrite/<state dir> that the
        deploy hasn't already placed. A file the filemap placed from Overwrite
        is already there and is skipped; a real file or the patch's own
        placeholder is never replaced.

        These used to be symlinks into Overwrite, and that broke deletion both
        ways. Source clears ``save/*.HL?`` when you start a new game: the engine
        logged ``Unable to remove …\\save\\sp_theatre.HL3`` and, whichever end
        the unlink actually reached, Overwrite kept its copy -- so the next
        deploy linked the dead level-transition state straight back in. A real
        file is deleted like any other, and :meth:`_drop_deleted_saved_state`
        carries that deletion back to Overwrite on the next Restore.

        The rels placed are recorded so that Restore can tell "the game deleted
        this" from "the game never touched it" -- without the record, a save the
        player never loaded would be indistinguishable from one the engine
        cleared.
        """
        if overwrite_dir is None:
            return 0
        done = 0
        placed: "list[str]" = []
        try:
            overwrite_real = Path(os.path.realpath(overwrite_dir))
        except OSError:
            overwrite_real = overwrite_dir
        for folder in _STATE_DIRS:
            root = overwrite_dir / folder
            if not root.is_dir():
                continue
            for dirpath, _dirs, files in os.walk(root):
                for fn in files:
                    if fn == _DEPLOY_MARKER_NAME:
                        continue
                    src = Path(dirpath) / fn
                    rel = src.relative_to(overwrite_dir).as_posix()
                    dest = mod_dir / rel
                    try:
                        if dest.is_symlink() or dest.exists():
                            # The main deploy gets here first: the filemap
                            # lists these as [Overwrite] (save/autosave.sav ->
                            # [Overwrite]), so they are already linked back
                            # into the overwrite folder. Writing through such
                            # a link works; DELETING it does not reach the
                            # real file, which is exactly what starting a new
                            # game has to do. Replace it with a real copy.
                            # A link to a mod's own file (the patch ships
                            # save/Vampire-999.sav) is left alone -- that is
                            # not the player's state and must not be copied
                            # into their overwrite folder on the way back.
                            if not VampireBloodlines._links_into(dest, overwrite_real):
                                placed.append(rel)
                                continue
                            source = Path(os.path.realpath(dest))
                            if not source.is_file():
                                placed.append(rel)
                                continue
                        else:
                            source = src
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        tmp = dest.with_name(dest.name + ".mm-state")
                        shutil.copy2(source, tmp)
                        os.chmod(tmp, 0o644)
                        os.replace(tmp, dest)   # replaces the link, not its target
                        placed.append(rel)
                        done += 1
                    except OSError as exc:
                        log(f"  WARN: could not restore {dest.name}: {exc}")
        code = uuid.uuid4().hex
        for folder in {(mod_dir / rel).parent for rel in placed}:
            try:                        # see _drop_deleted_saved_state
                VampireBloodlines._mark_folder(mod_dir, folder, code)
            except OSError as exc:
                log(f"  WARN: could not mark {folder}: {exc}")
        VampireBloodlines._save_state_manifest(profile_dir, placed, code)
        if done:
            log(f"  Restored {done} saved game file(s) from Overwrite.")
        return done

    @staticmethod
    def _drop_deleted_saved_state(mod_dir: Path, overwrite_dir: "Path | None",
                                  profile_dir: "Path | None", log) -> int:
        """Before Restore: forget the saves the game deleted while it ran.

        A file this profile's last deploy placed into ``<-game>/save/`` and that
        is no longer there was removed by the engine -- starting a new game
        clears the level-transition set. Overwrite still holds the copy the
        deploy came from, so without this it would be placed again on the next
        deploy and the player would carry dead state from run to run.

        Only paths the deploy itself placed are considered, so a save Overwrite
        holds for any other reason is never touched. And only when its folder is
        still the one the deploy put it in, which the marker in there tells: the
        game deletes files, not folders. Without that folder (the game reinstalled,
        say), or with a new one made since, Overwrite has the only copies.
        """
        if overwrite_dir is None:
            return 0
        dropped = 0
        rels, code = VampireBloodlines._read_state_manifest(profile_dir)
        markers = {(mod_dir / rel).with_name(_DEPLOY_MARKER_NAME) for rel in rels}
        markers = {m for m in markers if m.is_file()
                   and VampireBloodlines._is_own_folder(mod_dir, m.parent)}
        same = set()
        for marker in markers if code else ():
            try:
                if marker.read_text("utf-8") == \
                        VampireBloodlines._folder_mark(marker.parent, code):
                    same.add(marker)
            except (OSError, ValueError):
                pass
        for rel in rels:
            if (mod_dir / rel).with_name(_DEPLOY_MARKER_NAME) not in same:
                continue
            saved = overwrite_dir / rel
            try:
                try:
                    os.stat(mod_dir / rel)
                    continue                  # still there (or untouched)
                except FileNotFoundError:
                    pass                      # (any other error: not known to be gone)
                if saved.is_file():
                    saved.unlink()
                    dropped += 1
            except OSError as exc:
                log(f"  WARN: could not drop deleted save {rel}: {exc}")
        if dropped:
            log(f"  Dropped {dropped} saved game file(s) the game deleted.")
        VampireBloodlines._save_state_manifest(profile_dir, [])
        for marker in markers:          # or they would be saved to Overwrite too
            try:
                marker.unlink()
            except OSError as exc:
                log(f"  WARN: could not remove {marker}: {exc}")
        return dropped

    def deploy(self, log_fn=None, mode: LinkMode = LinkMode.HARDLINK,
               profile: str = "default", progress_fn=None) -> None:
        """Deploy staged mods into <game root>/Mosaic_<profile>/.

        Workflow:
          1. Move any existing contents of the profile folder → <folder>_Core/
          2. Transfer mod files listed in filemap.txt into the profile folder
          3. Fill gaps with Unofficial_Patch/ files (the patch base layer);
             without that layer, link the folder to the profile's
        Vampire/ is never written to.
        """
        _log = log_fn or (lambda _: None)

        if self._game_path is None:
            raise RuntimeError("Game path is not configured.")

        mod_dir = self._game_path / self.get_mod_dir_name(profile)
        self._check_target(mod_dir)
        self._check_readable(mod_dir)
        filemap = self.get_effective_filemap_path()
        staging = self.get_effective_mod_staging_path()

        if not filemap.is_file():
            raise RuntimeError(
                f"filemap.txt not found: {filemap}\n"
                "Run 'Build Filemap' before deploying."
            )

        _log(f"Step 1: Moving {mod_dir.name}/ → {mod_dir.name}_Core/ ...")
        move_to_core(mod_dir, log_fn=_log)
        mod_dir.mkdir(parents=True, exist_ok=True)
        # (Not before: that refuses while a deployment is still in place.)
        vtmb_patch_folder.remove_link(self._game_path)
        try:
            vtmb_patch_folder.clear_leftover(self._game_path, _log)
        except OSError as exc:
            _log(f"  WARN: could not clear {_PATCH_DIR}/: {exc}")

        _log(f"Step 2: Transferring mod files into {mod_dir.name}/ ({mode.name}) ...")
        profile_dir = self.get_profile_root() / "profiles" / profile
        per_mod_strip = load_per_mod_strip_prefixes(profile_dir)
        custom_exclude = deploy_custom_rules(
            filemap, self._game_path, staging,
            rules=self._routing_rules(profile),
            mode=mode,
            strip_prefixes=self.mod_folder_strip_prefixes,
            per_mod_strip_prefixes=per_mod_strip,
            log_fn=_log,
            progress_fn=progress_fn,
        )
        _sep_deploy = load_separator_deploy_paths(profile_dir)
        _sep_entries = read_modlist(profile_dir / "modlist.txt") if _sep_deploy else []
        per_mod_deploy = expand_separator_deploy_paths(_sep_deploy, _sep_entries) or None
        linked_mod, placed = deploy_filemap(
            filemap, mod_dir, staging,
            mode=mode,
            strip_prefixes=self.mod_folder_strip_prefixes,
            per_mod_strip_prefixes=per_mod_strip,
            per_mod_deploy_dirs=per_mod_deploy,
            exclude=custom_exclude or None,
            log_fn=_log,
            progress_fn=progress_fn,
            core_dir=mod_dir.parent / (mod_dir.name + "_Core"),
        )
        _log(f"  Transferred {linked_mod} mod file(s).")
        # A routed loose .res overrides the patch's copy of resource/<name>.
        placed |= {
            f"resource/{Path(r).name}".lower()
            for r in custom_exclude if r.lower().endswith(".res") and "/" not in r
        }

        patch_dir = self.get_patch_path()
        linked_patch = 0
        if patch_dir is not None and patch_dir.is_dir():
            _log(f"Step 3: Filling gaps with {_PATCH_DIR}/ files ...")
            # Patch files are always linked (never copied) so restore can tell
            # them apart from runtime-created files.
            patch_mode = LinkMode.SYMLINK if mode == LinkMode.COPY else mode
            linked_patch = deploy_core(mod_dir, placed, core_dir=patch_dir,
                                       mode=patch_mode, log_fn=_log)
            _log(f"  Transferred {linked_patch} patch file(s).")
        else:
            _log(f"Step 3: {_PATCH_DIR}/ not found — skipping base patch layer.")
        self._materialize_mutable_files(
            mod_dir, self._game_path / _PATCH_DIR, self.get_effective_overwrite_path(),
            profile_dir, _log)
        self._place_saved_state(mod_dir, self.get_effective_overwrite_path(),
                                profile_dir, _log)

        self._link_patch_folder(mod_dir, profile_dir, _log)
        self._place_root_runtime(profile_dir, _log)
        # So Restore can tell what the Loader plugins wrote into the game root
        # (the deploy pipeline writes it once the root mods have landed).
        self.snapshot_root_for_runtime_capture(log_fn=_log)

        _log(
            f"Deploy complete. {linked_mod} mod + {linked_patch} patch "
            f"= {linked_mod + linked_patch} file(s) in {mod_dir.name}/."
        )

    def _link_patch_folder(self, mod_dir: Path, profile_dir: Path, log) -> None:
        """Without a patch layer, make Unofficial_Patch/ this profile's folder."""
        # What goes to the game's own folder is only placed after deploy() returns.
        filemap = self.get_effective_filemap_path()

        def listed(path: Path) -> "set[str]":
            try:
                text = path.read_text(encoding="utf-8", errors="surrogateescape")
            except OSError:
                return set()
            return {line.split("\t", 1)[0].lower() for line in text.splitlines()}

        root_files = listed(filemap.parent / "filemap_root.txt")
        root_folder = self.get_effective_root_folder_path()
        if any(f.startswith(_PATCH_DIR.lower() + "/") for f in root_files) \
                or find_child_ci(root_folder, _PATCH_DIR) is not None:
            log(f"  {_PATCH_DIR}/ comes from a mod: not linked to {mod_dir.name}/.")
            return

        def has_cainelight(folder: "Path | None") -> bool:
            for part in ("Bin", "loader", "cainelight.vtm"):
                folder = find_child_ci(folder, part) if folder is not None else None
            return folder is not None

        if (self._game_path / _PATCH_DIR).is_dir():
            return                          # a patch layer
        # The copies first: with the link in place a running game could already
        # write through it. (A separator can also send a mod to the game's folder.)
        cainelight = (any(f.endswith("cainelight.vtm") for f in root_files | listed(filemap))
                      or has_cainelight(root_folder) or has_cainelight(self._game_path))
        if not cainelight:
            vtmb_patch_folder.make_link(self._game_path, mod_dir, log)
            return
        made: "list[Path]" = []
        try:
            ok = vtmb_patch_folder.make_editable(mod_dir, log, made)
        finally:
            # Restore drops them again while unchanged (CaineLight's edits are
            # taken out first), as it does the runtime-written ones.
            self._remember_private_copies(mod_dir, profile_dir, made)
        if ok:
            vtmb_patch_folder.make_link(self._game_path, mod_dir, log)

    @staticmethod
    def _remember_private_copies(mod_dir: Path, profile_dir: Path,
                                 made: "list[Path]") -> None:
        if not made:
            return
        manifest = VampireBloodlines._load_manifest(profile_dir)
        for path in made:
            try:
                manifest[path.relative_to(mod_dir).as_posix()] = VampireBloodlines._sha1(path)
            except OSError:
                pass        # gone already: nothing for Restore to drop
        VampireBloodlines._save_manifest(profile_dir, manifest)

    def _queue_exe_warnings(self) -> None:
        """Warn about a stock exe / missing Loader, judged as the game will run.

        Called from pop_deploy_warnings, i.e. after the whole pipeline: a modlist
        can ship its own patched vampire.exe / Loader.exe as root-flagged mods,
        and those are only placed after deploy() returns."""
        from Utils.modding_tools.vtmb_patch import find_game_exe, is_large_address_aware
        game_exe = find_game_exe(self._game_path)
        if game_exe is not None and not is_large_address_aware(game_exe):
            self.add_deploy_warning(DeployWarning("bloodlines_stock_exe", (game_exe.name,)))
        if not (self._game_path / "Loader.exe").is_file() and \
                not (self._game_path / "Bin" / "loader").is_dir():
            self.add_deploy_warning(DeployWarning("bloodlines_missing_loader", ()))

    def pop_deploy_warnings(self) -> list[str | DeployWarning]:
        if self._game_path is not None:
            self._queue_exe_warnings()
        return super().pop_deploy_warnings()

    def check_safe_to_change(self) -> None:
        if self._game_path is not None:
            mod_dir = self._game_path / self.get_mod_dir_name()
            self._check_target(mod_dir)
            self._check_readable(mod_dir)

    def restore(self, log_fn=None, progress_fn=None) -> None:
        """Clear the profile folder (runtime files are rescued to overwrite/)."""
        _log = log_fn or (lambda _: None)

        if self._game_path is None:
            raise RuntimeError("Game path is not configured.")

        self.check_safe_to_change()
        mod_dir = self._game_path / self.get_mod_dir_name()

        # First, while the root mods are still in place: what the Loader
        # plugins wrote (their .ini, logs, caches) goes to this profile's own
        # root_runtime/ and comes back with its next deploy, instead of staying
        # in the game folder for every profile.
        if self._active_profile_dir is not None:
            self._take_back_root_runtime(self._active_profile_dir, _log)

        _profile_dir = self._active_profile_dir
        _entries = read_modlist(_profile_dir / "modlist.txt") if _profile_dir else []
        cleanup_custom_deploy_dirs(_profile_dir, _entries, log_fn=_log)

        restore_custom_rules(self.get_effective_filemap_path(), self._game_path,
                             rules=self.custom_routing_rules, log_fn=_log)
        # The link itself goes last: when this fails half-way, the next Restore
        # still sees that there can be edits to take out.
        if vtmb_patch_folder.is_link(self._game_path):
            vtmb_patch_folder.take_out_edits(self._game_path, mod_dir, _log)
        self._drop_unchanged_private_copies(mod_dir, self._active_profile_dir, _log)
        # Before the sweep below rescues what survived: a save the deploy placed
        # and the game has since deleted must go from Overwrite too, or the next
        # deploy puts it straight back.
        self._drop_deleted_saved_state(mod_dir, self.get_effective_overwrite_path(),
                                       self._active_profile_dir, _log)

        _log(f"Restore: clearing {mod_dir.name}/ ...")
        restored = restore_data_core(
            mod_dir, overwrite_dir=self.get_effective_overwrite_path(),
            staging_root=self.get_effective_mod_staging_path(),
            strip_prefixes=self.mod_folder_strip_prefixes,
            # Saves are the player's, not a mod's. Several mods ship a
            # save/autosave.sav of their own, which without this makes the
            # player's save look like a mod file and get dropped here.
            runtime_dirs=set(_STATE_DIRS),
            log_fn=_log,
        )
        if restored > 0:
            _log(f"  Restored {restored} file(s).")
        vtmb_patch_folder.remove_link(self._game_path)

        _log("Restore complete.")
