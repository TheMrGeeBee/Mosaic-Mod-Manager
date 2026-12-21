"""
collection_diff.py
Compute the reconciliation between an installed collection revision and a
newer (or older) revision the user has chosen, so we can update without a
full reinstall.

See /home/deck/.claude/plans/we-need-a-way-lexical-gray.md for the design.
Output buckets:

    to_remove   - installed mods to delete (were in old, not in new)
    to_update   - installed mods whose file_id changed between revisions
                  (remove old folder, then install new file_id)
    to_install  - new-manifest file_ids that are not currently installed
                  (includes the new file_ids from to_update)
    orphans     - installed mods tagged as belonging to this collection but
                  lacking mod_id/file_id (bundled or off-site carry-overs
                  the new manifest cannot match against)
    kept        - mods the user updated (or downgraded) by hand, which the new
                  revision would take back (see find_user_versions)

Mods the user installed manually (no `from_collection` tag AND file_id not in
the old manifest) are NEVER touched - matches Vortex's safety guarantee.
"""

from __future__ import annotations

import configparser
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, NamedTuple

from Nexus.nexus_meta import _read_ini


@dataclass
class CollectionDiff:
    to_remove: list[str] = field(default_factory=list)          # mod folder names
    to_update_old: list[str] = field(default_factory=list)      # mod folder names (old versions)
    to_update_new_fids: list[int] = field(default_factory=list) # new file_ids for to_update
    to_install_fids: list[int] = field(default_factory=list)    # new file_ids needing download
    orphans: list[str] = field(default_factory=list)            # mod folder names
    # The user's own versions that stay: new file_id -> what is installed instead
    kept: "dict[int, _Installed]" = field(default_factory=dict)
    # Those of mods the new revision doesn't have; they stay as well
    kept_dropped: "list[_Installed]" = field(default_factory=list)
    # Every folder holding a file the user installed, not the collection: never
    # patched, and noted as the user's (see is_users_file)
    users_own: list[str] = field(default_factory=list)

    @property
    def removals(self) -> list[str]:
        """Every mod folder that needs to be removed: obsoletes + updates + orphans."""
        # Preserve order while de-duplicating.
        seen: set[str] = set()
        out: list[str] = []
        for name in (*self.to_remove, *self.to_update_old, *self.orphans):
            if name in seen:
                continue
            seen.add(name)
            out.append(name)
        return out

    @property
    def download_fids(self) -> list[int]:
        """Every file_id that needs to be downloaded: new installs + updates."""
        seen: set[int] = set()
        out: list[int] = []
        for fid in (*self.to_install_fids, *self.to_update_new_fids):
            if fid <= 0 or fid in seen:
                continue
            seen.add(fid)
            out.append(fid)
        return out

    @property
    def is_empty(self) -> bool:
        return (
            not self.to_remove
            and not self.to_update_old
            and not self.to_install_fids
            and not self.orphans
        )


class _Installed(NamedTuple):
    folder: str
    mod_id: int
    file_id: int
    origin: str = ""        # slug of the collection it came with
    revision: str = ""      # set when the collection installed this very file
    version: str = ""
    kept_for: str = ""      # slug of the collection an update kept it for
    archive: str = ""       # the archive it was installed from
    replaces: int = 0       # the collection's file the user put it in place of, if noted


def _to_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _manifest_files(manifest: dict) -> "dict[int, int]":
    """``{file_id: mod_id}`` of the Nexus mods in a collection.json manifest."""
    out: "dict[int, int]" = {}
    mods = manifest.get("mods") if isinstance(manifest, dict) else None
    for entry in mods if isinstance(mods, list) else ():
        src = entry.get("source") if isinstance(entry, dict) else None
        if not isinstance(src, dict):
            continue
        fid = _to_int(src.get("fileId"))
        if fid > 0:
            out[fid] = _to_int(src.get("modId"))
    return out


def _read_installed_mods(
    staging_path: Path,
    installed_names_lower: set[str],
) -> "list[_Installed]":
    """Every folder whose lowercased name is in *installed_names_lower*. Missing
    meta.ini is treated as no ids and no origin."""
    out: "list[_Installed]" = []
    if not staging_path.is_dir():
        return out
    for mod_dir in sorted(staging_path.iterdir()):
        if not mod_dir.is_dir() or mod_dir.name.lower() not in installed_names_lower:
            continue
        cp = configparser.ConfigParser(strict=False, interpolation=None)
        try:
            _read_ini(cp, str(mod_dir / "meta.ini"))
        except (OSError, configparser.Error):
            cp = configparser.ConfigParser()

        def get(key, cp=cp):
            return (cp.get("General", key, fallback="") or "").strip()
        out.append(_Installed(
            mod_dir.name, _to_int(get("modid")), _to_int(get("fileid")),
            get("fromCollection"), get("fromCollectionRevision"), get("version"),
            get("keptForCollection"), get("installationfile"),
            _to_int(get("replacesCollectionFile"))))
    return out


def is_users_file(mod: _Installed, old_fids, new_fids, slug: str) -> bool:
    """Whether the user installed the file in *mod*, a mod with this collection's
    link or none: an earlier update noted so, or it is a file the old revision
    doesn't have and the collection didn't mark as its own."""
    if mod.origin not in ("", slug):
        return False
    if mod.kept_for == slug:
        return True
    if mod.mod_id <= 0 or mod.file_id <= 0 or mod.revision or not old_fids \
            or mod.file_id in old_fids:
        return False
    return bool(mod.origin) or mod.file_id in new_fids


# Versions of the games themselves (Skyrim SE/VR 1.4.15, 1.5.97, 1.6.1170, 1.7.104;
# Fallout 4 1.10.163; Starfield 1.14.70). Authors give a file made for one that
# very version, so two of them are variants, not an older and a newer file.
_GAME_VERSION = re.compile(
    r"(?<!\d)1 (\d{1,2} x|4 15|5 (39|50|53|62|73|80|97)|6 \d{3,4}|7 \d{2,3}|9 32|1[0-9] \d{2,3})(?!\d)")
# After one of these words a number is what the file is for, not its version.
_MADE_FOR = re.compile(r"\b(for|runtime|game|requires?|needs?|with)\b")


def _plain(text: str) -> str:
    """*text* in lower case, with one space for any punctuation: "1_6-1170"."""
    return re.sub(r"[\W_]+", " ", text.lower()).strip()


def _title(name: str, version: str = "", nexus_tail: str = "") -> str:
    """*name* without case, punctuation and the file's own *version*: two versions
    of one file have the same, a mod and its patch don't. No other number is left
    out, whatever it looks like ("Part 2", "Textures 2048", "for 1.6.1170"), nor a
    version that is one plain number, unless written "v2". A game's version is
    always part of the title, also when only *version* has it, or *nexus_tail*
    (what Nexus puts after the name of an archive); all of them, if several."""
    name, version = _plain(name), _plain(version)
    if not name:
        return ""
    game_versions = {found[0] for text in (version, _plain(nexus_tail))
                     for found in _GAME_VERSION.finditer(text)}
    if game_versions:
        name = " ".join([name, *sorted(
            v for v in game_versions if f" {v} " not in f" {name} ")])
    else:
        number = re.sub(r"^v(er(sion)?)? ?(?=\d)", "", version)
        if number[:1].isdigit():
            prefix = r"(v(er(sion)?)? ?)" + ("?" if " " in number else "")
            found = re.search(rf"(?<![a-z0-9])(?<!\d ){prefix}{number}(?![a-z0-9]| \d)", name)
            if found and not _MADE_FOR.search(name[:found.start()]):
                name = _plain(name[:found.start()] + " " + name[found.end():])
    return re.sub(r"(?<!\d) | (?!\d)", "", name)        # "1 2" isn't "12"


def _namesake(title: str, files: "dict[int, str]") -> int:
    """The one of *files* (id -> title) with *title*, 0 when none or several do."""
    found = [fid for fid, other in files.items() if title and other == title]
    return found[0] if len(found) == 1 else 0


def _own_title(mod: _Installed) -> str:
    """The title of *mod*'s file, from its archive's name (without the ids and date
    Nexus puts after it). The folder is often named after the mod page, so it only
    counts without one."""
    archive = re.sub(r"\.(zip|7z|rar)$", "", mod.archive.lower())
    # Left whole when it isn't clear where the name ends (the id is in it too).
    tail = ""
    if len(re.findall(rf"(?<=-){mod.mod_id}(?=-)", archive)) == 1:
        archive, _id, tail = archive.partition(f"-{mod.mod_id}-")
    return _title(archive, mod.version, tail) or _title(mod.folder, mod.version)


def _known_elsewhere(mod: _Installed, lost: "set[int]") -> bool:
    """Whether *mod* is noted as not standing in for any of *lost*: those are
    missing for another reason, such as a failed download."""
    return bool(mod.replaces or mod.kept_for) and mod.replaces not in lost \
        and mod.file_id not in lost


def _file_replaced(mod: _Installed, lost: "set[int]", others: int,
                   old_titles: "dict[int, str]") -> int:
    """Which of the page's *lost* files (in the old revision, not installed) the
    user's *mod* took the place of; 0 when that isn't clear. *others*: how many
    more of the user's files the page has."""
    if mod.file_id in lost:             # noted, and the old revision had that very file
        return mod.file_id
    if mod.replaces in lost:            # noted when the user replaced it
        return mod.replaces
    if len(lost) == 1 and not others and not _known_elsewhere(mod, lost):
        return next(iter(lost))
    return _namesake(_own_title(mod), {f: old_titles.get(f, "") for f in lost})


def _manifest_titles(manifest: dict) -> "dict[int, str]":
    """``{file_id: the file's title}`` for a collection.json manifest."""
    return {_to_int(e["source"].get("fileId")):
            _title(str(e["source"].get("logicalFilename") or e.get("name") or ""),
                   str(e.get("version") or ""))
            for e in (manifest.get("mods") if isinstance(manifest, dict) else None) or ()
            if isinstance(e, dict) and isinstance(e.get("source"), dict)}


def find_user_versions(old_manifest: dict, new_mods: Iterable,
                       installed: "list[_Installed]", slug: str, *,
                       untagged: bool = True,
                       newer: "dict[int, int] | None" = None) -> "dict[int, _Installed]":
    """The mods the user put another version of in place of the collection's, and
    which stay: ``{file id the revision asks for: the user's mod}``.

    A mod is the user's version when its file is in neither revision and the
    collection didn't install that file itself (an unfinished update to a third
    revision did). It stays unless the new revision asks for a different file
    than before that is newer than the user's: installing that one takes nothing
    back. (Nexus numbers files in upload order.)

    Only a clear match counts, the same file or one with the same title: a page
    can drop its main file and get an add-on, and skipping a file the user has
    nothing for would leave the collection incomplete. One that is
    installed after all goes next to the user's, never over it.

    *newer* collects the user's files the revision has a newer one for:
    ``{the user's file id: the revision's}``.

    *untagged*: also take a mod without a collection link, on a page the
    collection has one file of, when that file is gone. Mosaic dropped the link
    on an update until 2026-12. One that an earlier update kept (``kept_for``)
    always counts, whatever files the old revision had."""
    old = _manifest_files(old_manifest)
    old_titles = _manifest_titles(old_manifest)
    new_mods = [m for m in new_mods if _to_int(getattr(m, "file_id", 0)) > 0]
    new = {_to_int(m.file_id): _to_int(getattr(m, "mod_id", 0)) for m in new_mods}
    new_titles = {_to_int(m.file_id): _title(
                     str(getattr(m, "file_name", "") or getattr(m, "mod_name", "") or ""),
                     str(getattr(m, "version", "") or ""))
                 for m in new_mods}
    noted = {m.file_id for m in installed
             if m.kept_for == slug and m.origin in ("", slug)}
    here = {m.file_id for m in installed} - noted
    old_pages = Counter(old.values())
    gone: "dict[int, list[int]]" = {}
    for fid, mod_id in old.items():
        if fid not in here:
            gone.setdefault(mod_id, []).append(fid)
    pages: "dict[int, dict[int, _Installed]]" = {}      # one per file: not its Root half
    for mod in installed:
        if mod.mod_id <= 0 or mod.file_id <= 0 or mod.file_id in new:
            continue
        if mod.file_id not in noted:
            if not old or mod.file_id in old:
                continue
            if mod.origin:
                if mod.origin != slug or mod.revision:
                    continue
            elif not untagged or old_pages[mod.mod_id] != 1 or mod.mod_id not in gone:
                continue
        pages.setdefault(mod.mod_id, {}).setdefault(mod.file_id, mod)
    out: "dict[int, _Installed]" = {}
    for mod_id, mine in pages.items():
        lost = set(gone.get(mod_id, ()))
        asked = {f for f, m in new.items() if m == mod_id}
        page_old = {f for f, m in old.items() if m == mod_id}
        wanted = asked - here
        if len(mine) == len(lost) and lost <= wanted \
                and not any(_known_elsewhere(mod, lost) for mod in mine.values()):
            # Every file the user's could have replaced is still asked for.
            out.update(zip(sorted(lost), (mine[own] for own in sorted(mine))))
            continue
        fresh = {f: new_titles[f] for f in wanted if f not in old}
        for own, mod in sorted(mine.items()):
            was = _file_replaced(mod, lost, len(mine) - 1, old_titles)
            if was in wanted:
                fid = was
            else:
                # The user's own title decides: they may have put a patch, or a file
                # for another game version, where the collection's main file was.
                fid = _namesake(_own_title(mod), fresh)
                if fid and fresh[fid] in {
                        old_titles.get(f, "") for f in page_old - asked - {was}}:
                    fid = 0             # may be the next version of another file
                if not fid and len(asked) == len(fresh) == len(mine) == 1 \
                        and len(page_old) <= 1 and not any(fresh.values()):
                    fid = next(iter(fresh))     # nameless, but the page's only file
            if not fid or fid in out:
                continue
            if fid in old or fid < own:
                out[fid] = mod
            elif newer is not None:
                newer[own] = fid
    return out


def user_versions(profile_dir: Path, staging_path: Path, new_mods: Iterable,
                  slug: str) -> "dict[int, str]":
    """``{file id: folder}`` of find_user_versions for a run that isn't an update
    (resuming or repeating an install), from the profile as it is now. Only mods
    linked to the collection, or kept by an earlier update: on a half-done
    install, the user having another file of the page doesn't mean it replaces
    the one still to come."""
    from Utils.mods.modlist import read_modlist
    manifest, modlist = profile_dir / "collection.json", profile_dir / "modlist.txt"
    if not manifest.is_file() or not modlist.is_file():
        return {}
    listed = {e.name.lower() for e in read_modlist(modlist) if not e.is_separator}
    found = find_user_versions(
        json.loads(manifest.read_text(encoding="utf-8")), new_mods,
        _read_installed_mods(staging_path, listed), slug, untagged=False)
    return {fid: mod.folder for fid, mod in found.items()}


def diff_collection(
    *,
    old_manifest: dict,
    new_mods: Iterable,          # iterable of NexusCollectionMod
    staging_path: Path,
    installed_names_lower: set[str],
    collection_slug: str,
) -> CollectionDiff:
    """Reconcile an installed collection against a new revision.

    ``old_manifest`` is the cached ``<profile>/collection.json`` dict (may be
    empty if unavailable - then the fallback classifier can't rescue legacy
    un-tagged mods).

    ``new_mods`` is the new revision's mod list from ``get_collection_detail``.

    ``staging_path`` is where per-mod folders + meta.ini live.

    ``installed_names_lower`` is the set of lowercased mod folder names that are
    currently listed in the profile's modlist.txt.
    """
    new_mods = list(new_mods)
    old_fids = set(_manifest_files(old_manifest))
    new_fids_to_mod: dict[int, object] = {}
    for m in new_mods:
        fid = getattr(m, "file_id", 0) or 0
        if fid > 0:
            new_fids_to_mod[fid] = m
    new_fids = set(new_fids_to_mod.keys())

    installed = _read_installed_mods(staging_path, installed_names_lower)

    diff = CollectionDiff()
    newer: "dict[int, int]" = {}
    diff.kept = find_user_versions(old_manifest, new_mods, installed, collection_slug,
                                   newer=newer)
    kept_fids = {mod.file_id for mod in diff.kept.values()}
    own_fids = {mod.file_id for mod in installed
                if is_users_file(mod, old_fids, new_fids, collection_slug)}

    collection_owned_folders: set[str] = set()
    by_folder = {mod.folder: mod for mod in installed}

    for folder, mod_id, file_id, origin, _rev, _version, kept_for, *_ in installed:
        is_owned_by_slug = bool(origin) and origin == collection_slug
        # (An earlier update noted a kept one as the user's own: it stays that,
        # also once a revision asks for the very file.)
        fallback_owned = (
            not origin and not kept_for and file_id > 0 and file_id in old_fids
        )
        if not (is_owned_by_slug or fallback_owned):
            continue
        collection_owned_folders.add(folder)

        if mod_id <= 0 or file_id <= 0:
            diff.orphans.append(folder)
            continue

    for folder, mod_id, file_id, origin, *_ in installed:
        if folder not in collection_owned_folders or file_id in kept_fids:
            continue
        if mod_id <= 0 or file_id <= 0:
            continue
        if file_id in new_fids:
            continue
        matched_new_fid = newer.get(file_id)
        # (The user's own file only gives way to its clear successor.)
        for nfid, nmod in new_fids_to_mod.items() if file_id not in own_fids else ():
            if getattr(nmod, "mod_id", 0) == mod_id and nfid not in diff.kept:
                matched_new_fid = nfid
                break
        if matched_new_fid is not None:
            diff.to_update_old.append(folder)
            diff.to_update_new_fids.append(matched_new_fid)
        elif file_id in own_fids:
            diff.kept_dropped.append(by_folder[folder])
        else:
            diff.to_remove.append(folder)

    replaced = set(diff.to_update_old)
    diff.users_own = [
        mod.folder for mod in installed
        if mod.file_id in own_fids | kept_fids and mod.origin in ("", collection_slug)
        and mod.folder not in replaced]
    installed_fids = {mod.file_id for mod in installed if mod.file_id > 0}
    update_new_set = set(diff.to_update_new_fids)
    for fid in new_fids:
        if fid in installed_fids or fid in diff.kept:
            continue
        if fid in update_new_set:
            continue
        diff.to_install_fids.append(fid)

    return diff
