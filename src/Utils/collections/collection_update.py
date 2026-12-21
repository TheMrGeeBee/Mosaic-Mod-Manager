"""What a collection update replaces, and when the old mods may go.

An update used to delete every changed mod before the first download, so a rate
limit, a failed download or a cancel left the user without them. Now the old
folders stay in the staging folder until the run has settled which of them were
replaced:

* a changed mod (``replace``) goes once every file the new revision takes from
  its mod page is installed; one installed under the same folder name was
  already swapped in place by ``install_collection_archive``;
* a mod the new revision doesn't have (``obsolete``, ``bundled``) goes only when
  the update is complete: not stopped, no download left to retry, and the
  collection's bundled mods and patches in.

The profile keeps its old revision and manifest until the update is complete,
so running the update again picks up what is left.
"""

from __future__ import annotations

import configparser
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from Nexus.nexus_meta import _read_ini
from Utils.collections.collection_diff import CollectionDiff
from Utils.mods.modlist import ModEntry

# Outcomes a new run of the same update can't change, so they don't keep the
# update open: the file is gone from Nexus, its recorded choices install
# nothing, or the user skipped it.
_SETTLED_FAILURES = frozenset({"mod_removed", "stage_empty", "skipped_manual"})


@dataclass
class UpdatePlan:
    snapshot: "list[ModEntry]" = field(default_factory=list)     # modlist before the update
    replace: "dict[str, set[int]]" = field(default_factory=dict)  # folder -> its new file ids
    obsolete: "set[str]" = field(default_factory=set)
    bundled: "set[str]" = field(default_factory=set)
    # Mods the user has their own version of: the file the new revision asks for
    # -> the folder that stays instead.
    kept: "dict[int, str]" = field(default_factory=dict)
    users_own: "list[str]" = field(default_factory=list)    # these, and any other

    @property
    def folders(self) -> "list[str]":
        """Every folder the update replaces or removes."""
        return sorted({*self.replace, *self.obsolete, *self.bundled})


def _general(folder: Path) -> "configparser.SectionProxy | dict":
    cp = configparser.ConfigParser(strict=False, interpolation=None)
    try:
        _read_ini(cp, str(folder / "meta.ini"))
        return cp["General"] if cp.has_section("General") else {}
    except (OSError, configparser.Error):
        return {}


def _flag(general, key: str) -> bool:
    return str(general.get(key, "") or "").strip().lower() in ("1", "true", "yes", "on")


def companion_of(staging: Path, folder: str) -> "str | None":
    """The ``"<folder> - Root"`` half of *folder*, when it has one."""
    from Utils.mods.mod_install import _root_companion_folder
    found = _root_companion_folder(staging, folder)
    return found.name if found is not None else None


def with_companions(staging: Path, folders: Iterable[str]) -> "list[str]":
    out: "list[str]" = []
    for name in folders:
        for one in (name, companion_of(staging, name)):
            if one and one not in out:
                out.append(one)
    return out


def _is_half_of_a_mod(staging: Path, folder: str) -> bool:
    """True for a "<mod> - Root" folder whose mod is there: the two go together."""
    from Utils.mods.mod_install import _ROOT_COMPANION_SUFFIX
    if not folder.endswith(_ROOT_COMPANION_SUFFIX):
        return False
    parent = folder[:-len(_ROOT_COMPANION_SUFFIX)]
    return (staging / parent).is_dir() and companion_of(staging, parent) == folder


def build_update_plan(diff: CollectionDiff, new_mods: Iterable, snapshot: "list[ModEntry]",
                      staging: Path, slug: str) -> UpdatePlan:
    """The plan for applying *diff*. Bundled and patched mods of this collection
    are always reinstalled: their contents or patches may have changed."""
    plan = UpdatePlan(snapshot=list(snapshot),
                      kept={fid: mod.folder for fid, mod in diff.kept.items()},
                      users_own=list(diff.users_own))
    keep = {*plan.kept.values(), *plan.users_own}
    page_fids: "dict[int, set[int]]" = {}
    for mod in new_mods:
        fid, mid = getattr(mod, "file_id", 0) or 0, getattr(mod, "mod_id", 0) or 0
        if fid > 0 and mid > 0:
            page_fids.setdefault(mid, set()).add(fid)
    listed = {e.name.lower() for e in snapshot if not e.is_separator}
    changed = dict(zip(diff.to_update_old, diff.to_update_new_fids))
    gone = {*diff.to_remove, *diff.orphans}
    slug_lower = (slug or "").strip().lower()
    if not staging.is_dir():
        return plan
    for path in sorted(staging.iterdir()):
        name = path.name
        if name in keep or name.lower() not in listed or not path.is_dir() \
                or _is_half_of_a_mod(staging, name):
            continue
        general = _general(path)
        ours = bool(slug_lower) and \
            str(general.get("fromCollection", "") or "").strip().lower() == slug_lower
        if ours and _flag(general, "fromCollectionBundled"):
            plan.bundled.add(name)
        elif name in changed:
            mid = str(general.get("modid", "") or "").strip()
            plan.replace[name] = {changed[name]} | \
                (page_fids.get(int(mid), set()) if mid.isdigit() else set())
        elif name in gone:
            plan.obsolete.add(name)
        elif ours and _flag(general, "fromCollectionPatched"):
            fid = str(general.get("fileid", "") or "").strip()
            if fid.isdigit() and int(fid) > 0:
                plan.replace[name] = {int(fid)}
    return plan


def note_kept(staging: Path, plan: UpdatePlan, slug: str) -> "list[str]":
    """Note on the user's own versions which collection they stand in for. Later
    runs can't always tell: a revision may ask for the very file, or drop the mod.
    Says nothing about ownership (the collection link does), and goes when the
    collection installs its own copy there. Also which file of the new revision
    each stands in for. Returns those it couldn't note."""
    from Nexus.nexus_meta import read_meta, write_meta
    failed = []
    stands_for = {folder: fid for fid, folder in plan.kept.items()}
    for name in plan.users_own:
        path = staging / name / "meta.ini"
        try:
            meta = read_meta(path)
            fid = stands_for.get(name) or meta.replaces_collection_file
            if slug and (meta.kept_for_collection, meta.replaces_collection_file) \
                    != (slug, fid):
                meta.kept_for_collection = slug
                meta.replaces_collection_file = fid
                write_meta(path, meta)
        except (OSError, configparser.Error):
            failed.append(name)
    return failed


def is_users_own(folder: Path) -> bool:
    """True for a mod note_kept marked."""
    return bool(str(_general(folder).get("keptForCollection", "") or "").strip())


def is_complete(ordered_mods: Iterable, installed_fids, outcomes: "dict[int, dict]") -> bool:
    """True when nothing the new revision needs is left that a retry could get."""
    for mod in ordered_mods:
        fid = getattr(mod, "file_id", 0) or 0
        if fid and fid not in installed_fids \
                and outcomes.get(fid, {}).get("status") not in _SETTLED_FAILURES:
            return False
    return True


def _written(staging: Path, folder: str, written: "set[str]") -> bool:
    """True when this run wrote *folder* itself (its old content is gone)."""
    if folder in written:
        return True
    for name in written:            # the same folder in another case (casefold mounts)
        if name.lower() == folder.lower():
            try:
                return os.path.samefile(staging / name, staging / folder)
            except OSError:
                return False
    return False


def plain_name(name: str) -> str:
    """*name* without case, spaces and punctuation, to compare titles and folders."""
    return "".join(c for c in name.lower() if c.isalnum())


def bundled_names(folder: Path, slug: str, listed: bool) -> "tuple[set[str], str]":
    """The names a bundled mod of collection *slug* in *folder* goes by, and its
    folder name in the collection archive ("" if unknown). No names for any other
    mod: a folder of the same name from Nexus, an off-site mod or another
    collection isn't it. One without any origin counts when the profile lists it
    (bundled mods installed by hand, or before they were marked)."""
    general = _general(folder)

    def get(key):
        return str(general.get(key, "") or "").strip()
    origin = get("fromCollection").lower()
    if _flag(general, "fromCollectionBundled"):
        if origin != (slug or "").strip().lower():
            return set(), ""
    elif not listed or origin or get("fileid") not in ("", "0"):
        return set(), ""
    expr = get("installationfile")
    return {n for n in (folder.name, get("modname"), expr) if n}, expr


class BundleFolders:
    """Which staging folder each bundled mod of a collection goes in. Never a
    folder that holds something else: the mod's own one, or a new name.

    *replace* names the folders an update installs again, *listed* the
    (lowercase) mods of the profile, *exprs* the archive folders of all the
    bundled mods, *listed_exprs* those the manifest names (some may be missing
    from the archive), *unclear_titles* the titles that don't tell which mod an
    old folder belongs to. *revision* is the one being updated to, None outside
    an update: then a folder the profile doesn't list (another profile's, or a
    leftover) only counts when it is from that revision.

    An old folder is only replaced by its own mod: the same archive folder, or,
    when that was renamed, the same title if no other mod has it. Its replacement may be missing from
    the archive, and then it has to stay."""

    def __init__(self, staging: Path, slug: str, *, listed, replace, exprs,
                 listed_exprs=(), unclear_titles=(),
                 revision: "int | None" = None):
        self._replace = set(replace)
        self._exprs = set(exprs)
        self._listed_exprs = self._exprs | set(listed_exprs)
        self._unclear = set(unclear_titles)
        self._on_disk: "set[str]" = set()
        self._ours: "dict[str, tuple[set[str], str]]" = {}
        for path in sorted(staging.iterdir()) if staging.is_dir() else ():
            self._on_disk.add(path.name.lower())
            if path.is_dir():
                in_profile = path.name.lower() in listed
                names, expr = bundled_names(path, slug, in_profile)
                if names and (revision is None or in_profile or path.name in self._replace
                              or str(_general(path).get("fromCollectionRevision", "") or "")
                              .strip() == str(revision)):
                    self._ours[path.name] = (names, expr)
        # Title -> the old folders with it. Counted before any is picked: two
        # old mods with one title stay ambiguous after the first is replaced.
        self._old_titles: "dict[str, list[str]]" = {}
        for folder in self._ours:
            if folder in self._replace:
                title = str(_general(staging / folder).get("modname", "") or "").strip()
                self._old_titles.setdefault(title, []).append(folder)

    def pick(self, name: str, expr: str, clean: str,
             listed_as: str = "") -> "tuple[str, bool]":
        """(folder name, already installed) for the mod titled *name* in the
        archive folder *expr*; *clean* is the name for a new folder.
        *listed_as* is the manifest's name for the archive folder, which older
        versions of Mosaic recorded instead of *expr*."""
        own_exprs = {e.casefold() for e in (expr, listed_as) if e}

        def first(fits, *, old: bool) -> "str | None":
            return next((f for f, (names, e) in self._ours.items()
                         if (f in self._replace) == old and fits(f, names, e)), None)

        def same_folder(_f, _names, e):
            return e.casefold() in own_exprs

        own = (first(same_folder, old=False) or first(same_folder, old=True)
               # Installed already: nothing is written, so a title or the cleaned
               # name will do, unless it is known to be another bundled mod's.
               or first(lambda _f, names, e: names & {name, expr}
                        and e not in self._exprs, old=False)
               or first(lambda _f, names, e: clean in names
                        and e not in self._listed_exprs, old=False)
               or first(lambda f, _names, e: e not in self._listed_exprs
                        and name not in self._unclear
                        and self._old_titles.get(name) == [f], old=True))
        if own is not None:
            del self._ours[own]                 # one folder, one mod
            return own, own not in self._replace
        folder, n = clean, 2
        while folder.lower() in self._on_disk:
            folder, n = f"{clean} ({n})", n + 1
        self._on_disk.add(folder.lower())
        return folder, False


def replaced_folders(plan: UpdatePlan, staging: Path, written: "set[str]",
                     installed_fids) -> "list[str]":
    """The old folders whose replacements are in, each with its "- Root" half.
    *written* is every folder this run installed or matched to a mod of the new
    revision."""
    out = [name for name, fids in plan.replace.items()
           if not _written(staging, name, written) and fids <= set(installed_fids)]
    return [n for n in with_companions(staging, out) if not _written(staging, n, written)]


def dropped_folders(plan: UpdatePlan, staging: Path, written: "set[str]",
                    unresolved: Iterable[str] = ()) -> "list[str]":
    """The folders of mods the new revision doesn't have, to remove once the
    update is complete. *unresolved*: the off-site mods the user still has to
    fetch by hand; their installed copies stay."""
    waiting = {plain_name(n) for n in unresolved if n}
    out = sorted(plan.bundled)
    for name in sorted(plan.obsolete):
        title = str(_general(staging / name).get("nexusname", "") or "")
        if not waiting & {plain_name(name), plain_name(title)}:
            out.append(name)
    return [n for n in with_companions(staging, out)
            if not _written(staging, n, written)]
