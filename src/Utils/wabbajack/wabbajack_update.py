"""Update installed Wabbajack profiles to a newer version of their list.

An update is a Repair with the new list (``run_wabbajack_install(resume=True)``
into the same profiles), prepared so that the Repair's "keep what's already
built" is safe and what the new version dropped doesn't linger:

1. every mod file the new version builds is checked against its hash
   (``wabbajack_verify``); a file that differs is moved aside, so the Repair
   builds the new one. A rebuilt BSA/BA2 is never byte-identical, so the
   install records each archive's directive hash (:data:`BUILT_ARCHIVES`)
   and an archive is kept only when that hash is unchanged;
2. files and whole mods the old version built but the new one doesn't are
   moved aside. Only mods stamped with this list's name (``meta.ini``
   ``[Wabbajack] modlist``) are touched: a mod the user added is never moved;
3. each profile's own mods -- in ``modlist.txt`` but not built by the list --
   are remembered and put back where they were once the new ``modlist.txt``
   is written (:func:`merge_kept_entries`);
4. a list mod the user updated themselves to a newer version than the new
   list ships (its ``meta.ini`` version) is kept as it is, with its
   ``<name> - Root`` companion (:func:`user_updated_mods`). Real case
   (Fashionista - Steam 2.5.0, 2026-11-29): CaineWorld 1.7.3 over the list's
   1.7.0 fixed a crash; an update must not put the old one back.

Nothing is deleted. What's moved aside goes to :data:`BACKUP_DIR` beside the
mods folder, keeping its path, so a file the user changed can be recovered;
the summary says where it is.
"""
from __future__ import annotations

import configparser
import hashlib
import io
import json
import re
import shutil
import tempfile
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path

from Nexus.nexus_meta import _read_ini
from Utils.mods.modlist import ModEntry, read_modlist, write_modlist
from Utils.profile.profile_state import (
    WABBAJACK_LIST_MODLIST,
    read_wabbajack_modlist_info,
    write_wabbajack_modlist_info,
)

from .wabbajack_hash import carry_hash
from .wabbajack_manifest import CreateBSADirective, ModList

BACKUP_DIR = "wabbajack_update_backup"
BUILT_ARCHIVES = ".wabbajack_archives.json"
_LIST_MODLIST_HASH = "list_modlist_sha256"
# Which modlist.txt of the source the install used, by the sha256 of its
# raw payload in the .wabbajack (not the manifest's hash: Wabbajack can
# rewrite the file and keep the old one): a backfill only trusts a source at
# the recorded path that still carries that file, not a re-published build
# with the same version.
CURATED_MODLIST_ID = "curated_modlist_sha256"


@dataclass
class ModChoices:
    old: dict[str, bool]
    mine: dict[str, bool]


@dataclass
class UpdatePrep:
    replaced: int = 0                      # files that differ from the new version
    dropped_files: int = 0                 # files the new version no longer has
    dropped_mods: "list[str]" = field(default_factory=list)
    # {mod: (installed version, the new list's version)}: kept as they are.
    user_updated: "dict[str, tuple[str, str]]" = field(default_factory=dict)
    keep_mods: "set[str]" = field(default_factory=set)   # those plus their Root companions
    backup: "Path | None" = None           # where they were moved, if anywhere
    kept: "dict[Path, list[tuple[ModEntry, str | None]]]" = field(default_factory=dict)
    choices: dict[Path, ModChoices] = field(default_factory=dict)
    cancelled: bool = False

    @property
    def moved(self) -> int:
        return self.replaced + self.dropped_files + len(self.dropped_mods)


# -- built-archive record -------------------------------------------------------

def read_built_archives(staging: Path) -> "dict[str, str]":
    """``{to (lowercase): directive hash}`` of the BSA/BA2 archives the
    install built into ``staging``."""
    try:
        data = json.loads((Path(staging) / BUILT_ARCHIVES).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(k).lower(): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def record_built_archives(staging: Path, directives) -> None:
    """Remember the directive hash of every archive in ``directives`` that
    now exists in ``staging`` (merged with what's already recorded)."""
    staging = Path(staging)
    found = {d.to.lower(): d.hash for d in directives
             if isinstance(d, CreateBSADirective) and d.hash and (staging / d.to).is_file()}
    if not found:
        return
    merged = read_built_archives(staging)
    merged.update(found)
    (staging / BUILT_ARCHIVES).write_text(json.dumps(merged, sort_keys=True), encoding="utf-8")


# -- which mods the list built ----------------------------------------------------

def stamped_mods(staging: Path, list_name: str) -> "set[str]":
    """Mod folders in ``staging`` the install stamped as this list's."""
    out: "set[str]" = set()
    try:
        folders = [p for p in Path(staging).iterdir() if p.is_dir()]
    except OSError:
        return out
    for mod in folders:
        meta = mod / "meta.ini"
        if not meta.is_file():
            continue
        cp = configparser.ConfigParser(interpolation=None, strict=False)
        cp.optionxform = str
        try:
            # UTF-8 (BOM too) or Latin-1: MO2 can leave a meta.ini that isn't
            # UTF-8, and its mod is still the list's.
            _read_ini(cp, str(meta))
        except configparser.Error:
            continue
        if cp.get("Wabbajack", "modlist", fallback=None) == list_name:
            out.add(mod.name)
    return out


def kept_entries(profile_dir: Path, list_mods: "set[str]") -> "list[tuple[ModEntry, str | None]]":
    """The profile's own mods -- ``modlist.txt`` entries the list didn't
    build -- each with the entry it followed, so it can go back there."""
    built = {n.lower() for n in list_mods}
    out, prev = [], None
    for e in read_modlist(Path(profile_dir) / "modlist.txt"):
        if not e.is_separator and e.name.lower() not in built:
            out.append((e, prev))
        prev = e.name
    return out


def merge_kept_entries(entries: "list[ModEntry]",
                       kept: "list[tuple[ModEntry, str | None]]") -> "list[ModEntry]":
    """``entries`` (the new version's modlist) with ``kept`` put back after
    the entry each followed; when that one is gone, at the end. One the new
    list builds itself isn't added twice."""
    out = list(entries)
    names = {e.name.lower() for e in out}
    for entry, after in kept:
        if entry.name.lower() in names:
            continue
        at = next((i + 1 for i, e in enumerate(out)
                   if after is not None and e.name.lower() == after.lower()), None)
        if at is None and after is None:
            at = 0
        out.insert(len(out) if at is None else at, entry)
        names.add(entry.name.lower())
    return out


def _mod_states(entries: list[ModEntry]) -> dict[str, bool]:
    return {entry.name.lower(): entry.enabled for entry in entries if not entry.is_separator}


def record_list_modlist(profile_dir: Path, entries: list[ModEntry]) -> dict[str, str]:
    """Write the curator's rows and return the provenance field that binds them
    to this install. An older backup can restore provenance without this file."""
    path = profile_dir / WABBAJACK_LIST_MODLIST
    write_modlist(path, entries)
    return {_LIST_MODLIST_HASH: hashlib.sha256(path.read_bytes()).hexdigest()}


def _has_list_modlist(profile_dir: Path, info: dict) -> bool:
    path = profile_dir / WABBAJACK_LIST_MODLIST
    expected = info.get(_LIST_MODLIST_HASH)
    return bool(expected and path.is_file()
                and hashlib.sha256(path.read_bytes()).hexdigest() == expected)


def merge_mod_choices(entries: list[ModEntry], choices: ModChoices,
                      root_parents: dict[str, str]) -> tuple[list[ModEntry], list[ModEntry]]:
    """Keep the user's change only when the curator kept the old state."""
    kept = {}
    for entry in entries:
        key = entry.name.lower()
        if entry.is_separator or entry.name in root_parents:
            continue
        old, mine = choices.old.get(key), choices.mine.get(key)
        if old is not None and mine is not None and mine != old and entry.enabled == old:
            kept[entry.name] = replace(entry, enabled=mine, locked=entry.locked and mine)

    merged = []
    for entry in entries:
        parent = kept.get(root_parents.get(entry.name))
        if parent is not None and not entry.is_separator:
            entry = replace(entry, enabled=parent.enabled, locked=parent.locked)
        merged.append(kept.get(entry.name, entry))
    return merged, list(kept.values())


def _source_stamp(path: Path) -> tuple[Path, int, int, int]:
    stat = path.stat()
    return path, stat.st_ino, stat.st_size, stat.st_mtime_ns


def backfill_list_modlist(profile_dir: Path, game, log, *, info: dict | None = None,
                         manifests: dict[tuple[Path, int, int, int], ModList] | None = None
                         ) -> bool:
    """Recover a missing baseline only from the source for the installed version."""
    from . import wabbajack_file
    from .wabbajack_install import (
        _is_separator_folder,
        classify_directives,
        curated_profile_entries,
        layout_root_builder_mods,
        limit_to_profile_mods,
    )
    from .wabbajack_manifest import InlineFileDirective, RemappedInlineFileDirective
    from .wabbajack_stock_game import partial_stock_dirs

    try:
        info = info if info is not None else read_wabbajack_modlist_info(profile_dir) or {}
        if _has_list_modlist(profile_dir, info):
            return True
        source = Path(info.get("source_file") or "")
        version = info.get("version")
        if not version or not source.is_file():
            return False
        source = source.resolve()
        before = _source_stamp(source)
        modlist = manifests.get(before) if manifests is not None else None
        if modlist is None:
            modlist = wabbajack_file.read_modlist(source)
            if manifests is not None:
                manifests[before] = modlist
        if modlist.version != version:
            log(f"Wabbajack: couldn't backfill {profile_dir.name}: source version "
                f"{modlist.version} differs from installed version {version}")
            return False
        plan = classify_directives(modlist, info.get("mo2_profile") or None,
                                   root_dirs=partial_stock_dirs(modlist, game))
        directive = next((d for d in plan.profile_directives
                          if d.to == f"{plan.profile_name}/modlist.txt"
                          and isinstance(d, (InlineFileDirective, RemappedInlineFileDirective))),
                         None)
        if directive is None:
            return False
        with tempfile.TemporaryDirectory() as tmp:
            curated = Path(tmp) / "modlist.txt"
            if not wabbajack_file.extract_inline_file(source, directive.source_data_id, curated):
                return False
            digest = hashlib.sha256(curated.read_bytes()).hexdigest()
            expected = info.get(CURATED_MODLIST_ID)
            if expected and digest != expected:
                log(f"Wabbajack: couldn't backfill {profile_dir.name}: the modlist at "
                    f"{source} isn't the one it was installed from")
                return False
            limit_to_profile_mods(plan, {e.name for e in read_modlist(curated)})
            layout = layout_root_builder_mods(plan, modlist, game)
            names = {d.to.split("/", 1)[0] for d in plan.mod_directives}
            entries = curated_profile_entries(
                curated, {n for n in names if not _is_separator_folder(n)},
                layout.root_parents, set(plan.extra_root_mods))
        if before != _source_stamp(source):
            log(f"Wabbajack: couldn't backfill {profile_dir.name}: source changed while reading")
            return False
        fields = record_list_modlist(profile_dir, entries)
        fields[CURATED_MODLIST_ID] = digest
        write_wabbajack_modlist_info(profile_dir, {**info, **fields})
        log(f"Wabbajack: backfilled list mod states for {profile_dir.name} ({version})")
        return True
    except Exception as exc:
        log(f"Wabbajack: couldn't backfill {profile_dir.name}: {exc}")
        return False


def backfill_profiles_using_source(destination: Path, game, log) -> None:
    """Save baselines for profiles pointing into the gallery's shared cache."""
    from Utils.exe_launch.game_helpers import _GAMES

    try:
        if not destination.is_file():
            return
        destination = destination.resolve()
    except (OSError, RuntimeError) as exc:
        log(f"Wabbajack: couldn't locate baselines before downloading {destination}: {exc}")
        return
    games = list(_GAMES.values())
    if game is not None and game not in games:
        games.append(game)
    manifests = {}
    for handler in games:
        try:
            profiles = Path(handler.get_profile_root()) / "profiles"
            if not profiles.is_dir():
                continue
            for profile in profiles.iterdir():
                # Wabbajack provenance has always lived in profile_state.json.
                if not (profile / "profile_state.json").is_file():
                    continue
                try:
                    info = read_wabbajack_modlist_info(profile) or {}
                    source = info.get("source_file")
                    if source and Path(source).resolve() == destination:
                        backfill_list_modlist(profile, handler, log, info=info, manifests=manifests)
                except Exception as exc:
                    log(f"Wabbajack: couldn't check the list source for {profile.name}: {exc}")
        except Exception as exc:
            log(f"Wabbajack: couldn't check profiles for {getattr(handler, 'name', '')}: {exc}")


# -- mods the user updated -----------------------------------------------------------

ROOT_SUFFIX = " - Root"


def _meta_version(data: bytes) -> str:
    """``[General] version`` of a meta.ini's bytes. Decoded as UTF-8 (a BOM
    dropped) or Latin-1, like _read_ini: a BOM left in would hide the
    [General] section, and a user-updated mod would look unversioned."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("latin-1")
    cp = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        # newline=None: universal newlines (CRLF and CR-only files too), as
        # reading the file as text gave.
        cp.read_file(io.StringIO(text, newline=None))
    except configparser.Error:
        return ""
    return (cp.get("General", "version", fallback="") or "").strip()


def list_mod_versions(modlist: ModList, wabbajack_path) -> "dict[str, str]":
    """``{mod (lowercase): version}`` from the ``meta.ini`` files the list
    ships (inline files in the ``.wabbajack``)."""
    import zipfile

    from .wabbajack_manifest import InlineFileDirective
    wanted: "dict[str, str]" = {}
    for d in modlist.directives:
        parts = d.to.replace("\\", "/").split("/")
        if (isinstance(d, InlineFileDirective) and len(parts) == 3
                and parts[0].lower() == "mods" and parts[2].lower() == "meta.ini"):
            wanted[parts[1].lower()] = d.source_data_id
    out: "dict[str, str]" = {}
    try:
        with zipfile.ZipFile(wabbajack_path) as zf:
            names = set(zf.namelist())
            for mod, data_id in wanted.items():
                name = next((n for n in (data_id, data_id.lstrip("/")) if n in names), None)
                if name is None:
                    continue
                version = _meta_version(zf.read(name))
                if version:
                    out[mod] = version
    except (OSError, zipfile.BadZipFile):
        return {}
    return out


def user_updated_mods(staging: Path, list_mods: "set[str]",
                      listed: "dict[str, str]") -> "dict[str, tuple[str, str]]":
    """List mods whose installed version is newer than the one ``listed``
    (the new list's): ``{mod: (installed, listed)}``."""
    from .gallery_updates import newer_version
    out: "dict[str, tuple[str, str]]" = {}
    for mod in list_mods:
        want = listed.get(mod.lower())
        if not want:
            continue
        try:
            have = _meta_version((Path(staging) / mod / "meta.ini").read_bytes())
        except OSError:
            continue
        if have and newer_version(want, have):
            out[mod] = (have, want)
    return out


# -- preparing the mods folder ------------------------------------------------------

def backup_dir_for(staging: Path, list_name: str, old_version: str) -> Path:
    label = re.sub(r"[^\w.\- ]+", "_", f"{list_name} {old_version}".strip()) or "update"
    return Path(staging).parent / BACKUP_DIR / label


def _move_aside(path: Path, staging: Path, backup: Path, log) -> bool:
    try:
        rel = path.relative_to(staging)
        dest = backup / rel
        old = path.parent.resolve() / path.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            if dest.is_dir():
                shutil.rmtree(dest)
            else:
                dest.unlink()
        shutil.move(str(path), str(dest))
        carry_hash(old, dest.parent.resolve() / dest.name, persist=False)
        return True
    except (OSError, ValueError) as exc:
        log(f"Wabbajack update: couldn't move {path} aside: {exc}")
        return False


def capture_user_choices(profiles, game, staging: Path, list_name: str, log, *,
                         manifests: "dict | None" = None
                         ) -> "tuple[dict[Path, ModChoices], dict[Path, list], set[str]]":
    """What the user made of each profile in ``profiles`` (profile dirs) since
    the list installed it, read before an Update or a Repair rewrites
    ``modlist.txt``: ``(choices, kept, list_mods)`` -- their enable/disable
    changes against the curator's baseline, the mods they added themselves,
    and the mod folders the list built."""
    choices: "dict[Path, ModChoices]" = {}
    manifests = {} if manifests is None else manifests
    for profile_dir in profiles:
        profile_dir = Path(profile_dir)
        if backfill_list_modlist(profile_dir, game, log, manifests=manifests):
            choices[profile_dir] = ModChoices(
                _mod_states(read_modlist(profile_dir / WABBAJACK_LIST_MODLIST)),
                _mod_states(read_modlist(profile_dir / "modlist.txt")))
        else:
            log(f"Wabbajack: couldn't compare your enable/disable choices for "
                f"{profile_dir.name}; using the list's states")
    list_mods = stamped_mods(staging, list_name)
    kept = {Path(p): kept_entries(Path(p), list_mods) for p in profiles}
    return choices, kept, list_mods


def prepare_update(modlist: ModList, wabbajack_path, game,
                   profiles: "list[tuple[Path, str | None]]", staging: Path, *,
                   list_name: str, old_version: str, log=lambda _m: None,
                   progress=None, cancel: "threading.Event | None" = None,
                   workers: int = 4) -> UpdatePrep:
    """Get ``staging`` -- shared by ``profiles``, ``(profile dir, MO2
    profile)`` pairs installed from ``list_name`` ``old_version`` -- ready
    for a Repair with ``modlist`` (see the module doc)."""
    from .wabbajack_verify import MISSING, _Finder, installed_directives, verify_install

    staging = Path(staging)
    prep = UpdatePrep()
    prep.choices, prep.kept, list_mods = capture_user_choices(
        [p for p, _mo2 in profiles], game, staging, list_name, log)
    prep.user_updated = user_updated_mods(staging, list_mods,
                                          list_mod_versions(modlist, wabbajack_path))
    by_lower = {m.lower(): m for m in list_mods}
    for mod in prep.user_updated:
        prep.keep_mods.add(mod)
        companion = by_lower.get(f"{mod}{ROOT_SUFFIX}".lower())
        if companion:
            prep.keep_mods.add(companion)
    keep = {m.lower() for m in prep.keep_mods}
    for mod, (have, want) in sorted(prep.user_updated.items()):
        log(f"Wabbajack update: keeping {mod} {have}: newer than the list's {want}")

    report = verify_install(modlist, wabbajack_path, game, profiles, staging.resolve(),
                            hash_files=True, progress=progress, cancel=cancel,
                            workers=workers, cache_hashes=True)
    if report.cancelled:
        prep.cancelled = True
        return prep

    directives = []
    seen: "set[str]" = set()
    for profile_dir, mo2 in profiles:
        for d in installed_directives(modlist, wabbajack_path, game, profile_dir, mo2):
            if d.to.lower() not in seen:
                seen.add(d.to.lower())
                directives.append(d)
    wanted_mods = {d.to.split("/", 1)[0].lower() for d in directives}

    backup = backup_dir_for(staging, list_name, old_version)
    finder = _Finder(staging)
    changed = {p.path.lower() for p in report.problems if p.reason != MISSING}
    recorded = read_built_archives(staging)
    unrecorded = 0
    for d in directives:
        if isinstance(d, CreateBSADirective) and d.to.lower() not in changed:
            if finder.find(d.to) is None:
                continue
            old = recorded.get(d.to.lower())
            if old is None:
                unrecorded += 1
            if old != d.hash:
                changed.add(d.to.lower())
    if unrecorded:
        log(f"Wabbajack update: {unrecorded} BSA/BA2 archive(s) predate the record of "
            "what they were built from; rebuilding them")

    for d in directives:
        if d.to.split("/", 1)[0].lower() in keep:
            continue
        if d.to.lower() in changed:
            path = finder.find(d.to)
            if path is not None and _move_aside(path, staging, backup, log):
                prep.replaced += 1

    for mod in sorted(list_mods):
        if mod.lower() in keep:
            continue
        mod_dir = staging / mod
        if mod.lower() not in wanted_mods:
            if _move_aside(mod_dir, staging, backup, log):
                prep.dropped_mods.append(mod)
            continue
        for path in sorted(p for p in mod_dir.rglob("*") if p.is_file()):
            rel = path.relative_to(staging).as_posix()
            if path.name.lower() == "meta.ini" and path.parent == mod_dir:
                continue
            if rel.lower() not in seen and _move_aside(path, staging, backup, log):
                prep.dropped_files += 1

    if prep.moved:
        prep.backup = backup
        log(f"Wabbajack update: {prep.replaced} changed file(s), {prep.dropped_files} "
            f"file(s) and {len(prep.dropped_mods)} mod(s) the new version no longer has "
            f"were moved to {backup}")
        for mod in prep.dropped_mods:
            log(f"Wabbajack update:   mod no longer in the list: {mod}")
    return prep


def update_summary(prep: "UpdatePrep | None", old_version: str, new_version: str,
                   kept_choices: int = 0) -> str:
    if prep is None:
        return ""
    text = f"Updated from {old_version or '?'} to {new_version or '?'}."
    kept = sum(len(v) for v in prep.kept.values())
    if kept:
        text += f" {kept} mod(s) you added were kept in place."
    if prep.user_updated:
        text += (f" {len(prep.user_updated)} mod(s) you updated past the list's version "
                 "were kept: " + ", ".join(sorted(prep.user_updated)) + ".")
    if kept_choices:
        from PySide6.QtCore import QCoreApplication

        text += " " + QCoreApplication.translate(
            "WabbajackUpdate", "Kept %n of your mod enable/disable choices.", None, kept_choices)
    if prep.backup is not None:
        text += (f" {prep.moved} replaced or removed item(s) were moved to {prep.backup}; "
                 "delete that folder once the update works.")
    return text
