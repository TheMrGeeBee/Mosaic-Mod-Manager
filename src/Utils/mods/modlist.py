"""
modlist.py
Read and write a MO2-compatible modlist.txt file.

Format (one mod per line):
  +ModName          — enabled mod
  -ModName          — disabled mod
  *ModName          — enabled, always-on (cannot be toggled)
  +Name_separator   — separator (MO2 sometimes writes these with +)
  -Name_separator   — separator (canonical form, written with - prefix)

Priority: line 0 (top) = highest priority, last line = priority 0.
Separators do not count toward priority numbering.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from pathlib import Path

from Utils.app_log import app_log
from Utils.atomic_write import write_atomic_text

_SEPARATOR_SUFFIX = "_separator"

# Guards read-modify-write cycles (prepend_mod, ensure_mod_preserving_position)
# against concurrent callers — e.g. a background install worker and a
# GUI-thread modlist save racing on the same file. Each reads the current
# entries, edits them in memory, then writes the result back; without a lock,
# two overlapping calls can both read the same pre-edit snapshot and the
# second write silently discards the first caller's change (reproduced under
# a concurrency stress test losing most of a batch of concurrent installs).
# Mirrors Utils/profile_state.py's _lock_for pattern. Keyed by resolved path
# so independent profiles' modlist.txt files serialize independently.
_modlist_locks: dict[Path, threading.Lock] = {}
_modlist_locks_guard = threading.Lock()


def _lock_for(modlist_path: Path) -> threading.Lock:
    resolved = modlist_path.resolve()
    with _modlist_locks_guard:
        lock = _modlist_locks.get(resolved)
        if lock is None:
            lock = threading.Lock()
            _modlist_locks[resolved] = lock
        return lock


@dataclass
class ModEntry:
    name: str
    enabled: bool        # + or *  (always True for separators)
    locked: bool         # * prefix — cannot be toggled
    is_separator: bool = field(default=False)

    @property
    def display_name(self) -> str:
        """Human-readable name: strip _separator suffix for separators."""
        if self.is_separator and self.name.endswith(_SEPARATOR_SUFFIX):
            return self.name[: -len(_SEPARATOR_SUFFIX)]
        return self.name

    @property
    def bundle_name(self) -> str | None:
        """Bundle group name if this entry is a bundle variant, else None.

        Bundle variants are stored as ``<bundle_name>__<variant_name>`` in
        modlist.txt.  The double-underscore is the delimiter.
        """
        if self.is_separator:
            return None
        if "__" in self.name:
            return self.name.split("__", 1)[0]
        return None

    @property
    def variant_name(self) -> str | None:
        """Variant name within bundle, or None if not a bundle variant."""
        if self.is_separator:
            return None
        if "__" in self.name:
            return self.name.split("__", 1)[1]
        return None


def _is_separator(name: str) -> bool:
    return name.endswith(_SEPARATOR_SUFFIX)


def read_modlist(modlist_path: Path) -> list[ModEntry]:
    """
    Parse modlist.txt and return entries in file order (index 0 = highest priority).
    Lines that are blank or don't start with +/-/* are skipped.
    """
    entries: list[ModEntry] = []
    if not modlist_path.is_file():
        return entries
    for line in modlist_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        prefix = line[0]
        name = line[1:]
        if not name:
            continue
        if prefix == "+":
            entries.append(ModEntry(name=name, enabled=True, locked=False,
                                    is_separator=_is_separator(name)))
        elif prefix == "-":
            if _is_separator(name):
                entries.append(ModEntry(name=name, enabled=True, locked=True,
                                        is_separator=True))
            else:
                entries.append(ModEntry(name=name, enabled=False, locked=False,
                                        is_separator=False))
        elif prefix == "*":
            entries.append(ModEntry(name=name, enabled=True,  locked=True,
                                    is_separator=False))
        # else: ignore unknown lines
    return entries


def mo2_to_natural_order(entries: list[ModEntry]) -> list[ModEntry]:
    """Re-anchor separators from MO2's convention to Mosaic's.

    Both tools write modlist.txt highest-priority-first, and both *display* a
    separator above the mods it heads -- but those mods have a **higher**
    priority than their separator, so in MO2's file they come **before** it.
    Mosaic's natural order is the other way round: a separator owns the run of
    mods that **follows** it (``modlist_sort.split_groups``,
    ``profile_export._separator_blocks``).

    Reading an MO2 file as if it were a Mosaic one therefore hands every group
    to the separator one heading further down the list -- on the real
    "Fashionista - Steam" list that put all four Unofficial Patches under
    ``##Antitribu`` and left ``##Unofficial Patch`` empty, with every other
    group shifted the same way.

    Only separators move; the mods keep their order, so no priority changes.
    Mods after the last separator are the one case this cannot represent: MO2
    leaves them ungrouped (lowest priority, top of the display) while Mosaic's
    ungrouped float sits at the *other* end of the list, so they are left
    where they are and fall into the last separator's group rather than being
    re-prioritised.
    """
    out: list[ModEntry] = []
    block: list[ModEntry] = []
    for e in entries:
        if e.is_separator:
            out.append(e)
            out.extend(block)
            block = []
        else:
            block.append(e)
    out.extend(block)
    return out


def write_modlist(modlist_path: Path, entries: list[ModEntry]) -> None:
    """
    Write entries back to modlist.txt.
    Creates parent directories if needed. Atomic (write-temp → rename) so a
    concurrent reader never observes a truncated/partial modlist.
    """
    lines = []
    for e in entries:
        if e.is_separator:
            prefix = "-"          # separators always written with -
        elif e.locked:
            prefix = "*"
        elif e.enabled:
            prefix = "+"
        else:
            prefix = "-"
        lines.append(f"{prefix}{e.name}")
    write_atomic_text(modlist_path,
                      "\n".join(lines) + ("\n" if lines else ""))


def prepend_mod(modlist_path: Path, mod_name: str, enabled: bool = True,
                preserve_existing_state: bool = False) -> None:
    """
    Add a new mod at the top of modlist.txt (highest priority).
    If an entry with the same name already exists it is moved to the top.

    When ``preserve_existing_state`` is True and an entry with the same name
    already exists, its current enabled/locked flags are kept (so reinstalling
    or updating a disabled mod does not silently re-enable it). ``enabled`` is
    only used for brand-new entries in that case.

    Matches case-insensitively (see ``ensure_mod_preserving_position``'s
    docstring for why) — otherwise an MO2-transferred entry with different
    casing than the real folder dodges both the lookup and the removal below,
    leaving an orphaned duplicate instead of being moved.
    """
    with _lock_for(modlist_path):
        entries = read_modlist(modlist_path)
        existing = next((e for e in entries
                         if e.name.casefold() == mod_name.casefold()), None)
        # Remove any existing entry with the same name
        entries = [e for e in entries
                  if e.name.casefold() != mod_name.casefold()]
        if preserve_existing_state and existing is not None:
            new_entry = ModEntry(name=mod_name, enabled=existing.enabled,
                                 locked=existing.locked)
        else:
            new_entry = ModEntry(name=mod_name, enabled=enabled, locked=False)
        entries.insert(0, new_entry)
        write_modlist(modlist_path, entries)


def ensure_mod_preserving_position(
    modlist_path: Path,
    mod_name: str,
    enabled: bool = True,
    preserve_existing_state: bool = True,
) -> None:
    """
    Ensure a mod exists in modlist.txt without changing its existing position.

    If an entry with the same name already exists, its order is preserved. When
    ``preserve_existing_state`` is True (the default for reinstalls/updates) the
    existing entry's enabled/locked flags are left untouched, so updating a
    disabled mod does not silently re-enable it. Otherwise the enabled flag is
    set to ``enabled``. If no entry exists, the mod is added at the top (highest
    priority), matching prepend_mod's behaviour for new mods.

    Matches the existing entry case-insensitively — an MO2-transferred
    modlist.txt can carry different casing than the real staging folder, and a
    case-sensitive match silently misses it: the mod appears to "move to the
    end" because a fresh top-priority entry gets inserted for the update while
    the original, differently-cased entry is orphaned at its old position with
    a name matching nothing real. The matched entry's name is normalised to
    *mod_name* so it stays byte-consistent with the real folder from here on.
    """
    with _lock_for(modlist_path):
        entries = read_modlist(modlist_path)
        for e in entries:
            if e.name.casefold() == mod_name.casefold():
                e.name = mod_name
                if not preserve_existing_state:
                    e.enabled = enabled
                write_modlist(modlist_path, entries)
                return

        # If not already present, add as a new top-priority entry.
        entries.insert(0, ModEntry(name=mod_name, enabled=enabled, locked=False))
        write_modlist(modlist_path, entries)


def insert_mod_after(modlist_path: Path, mod_name: str, anchor: str) -> None:
    """Add *mod_name* on the line right after *anchor* (the next-lower
    priority), with the anchor's enabled state; at the top, enabled, when the
    anchor isn't listed. An existing *mod_name* entry is left where it is.
    Used for a mod's "- Root" companion, which sits below it like the ones the
    Wabbajack installer creates. Names match case-insensitively."""
    with _lock_for(modlist_path):
        entries = read_modlist(modlist_path)
        if any(e.name.casefold() == mod_name.casefold() for e in entries):
            return
        idx = next((i for i, e in enumerate(entries)
                    if e.name.casefold() == anchor.casefold()), None)
        if idx is None:
            entries.insert(0, ModEntry(name=mod_name, enabled=True, locked=False))
        else:
            entries.insert(idx + 1, ModEntry(name=mod_name,
                                             enabled=entries[idx].enabled,
                                             locked=False))
        write_modlist(modlist_path, entries)


def replace_mod_entries(modlist_path: Path, old: str, new: str,
                        old_root: "str | None" = None,
                        new_root: "str | None" = None) -> None:
    """*new* takes *old*'s position and enabled state, and *old*'s entry goes.

    The same for their "- Root" companions, *old_root* and *new_root* (None when
    a mod has none). A *new_root* with no *old_root* entry to take over goes
    right after *new*, with its enabled state. Names match case-insensitively."""
    def key(name: "str | None") -> str:
        return (name or "").casefold()

    with _lock_for(modlist_path):
        entries = read_modlist(modlist_path)

        def find(name: "str | None") -> "ModEntry | None":
            return next((e for e in entries if name and not e.is_separator
                         and key(e.name) == key(name)), None)

        for old_name, new_name, beside in ((old, new, None), (old_root, new_root, new)):
            old_e, new_e = find(old_name), find(new_name)
            if new_e is not None:
                anchor = old_e or find(beside)
                if anchor is not None and anchor is not new_e:
                    entries.remove(new_e)
                    # by identity: equal entries are possible, the same one isn't
                    at = next(i for i, e in enumerate(entries) if e is anchor)
                    new_e.enabled = anchor.enabled
                    entries.insert(at if old_e is not None else at + 1, new_e)
            if old_e is not None and old_e is not new_e:
                entries[:] = [e for e in entries if e is not old_e]
        write_modlist(modlist_path, entries)


# Profile-root infrastructure folder names. If one of these turns up *inside*
# the mods/ staging folder it's almost always stray/test pollution (a mirror of
# the profile-root layout), never a real mod — so the sync must never adopt it
# into modlist.txt. Case-insensitive match.
_RESERVED_STAGING_NAMES = frozenset({
    "mods", "overwrite", "profiles", "backups",
    "root_folder", "applications",
})

# Scratch folders of an update (mod_install). They can be inside the staging
# folder, and one stays if the old mod in it couldn't be put back: never a mod.
# The old mod is at <scratch>/old/<its folder name>.
SCRATCH_PREFIX = ".mosaic-replace-"
_SCRATCH_NAME = re.compile(re.escape(SCRATCH_PREFIX) + r"[a-z0-9_]{8}")     # mkdtemp's


def is_scratch_folder(name: str) -> bool:
    return _SCRATCH_NAME.fullmatch(name) is not None


def _set_aside(mods_dir: Path) -> "set[str]":
    """Folder names of the mods an update has moved aside, or couldn't put back."""
    names: "set[str]" = set()
    for parent in (mods_dir, mods_dir.parent):
        try:
            scratch = [d for d in parent.iterdir() if is_scratch_folder(d.name)]
        except OSError:
            continue
        for d in scratch:
            try:
                names.update(old.name for old in (d / "old").iterdir())
            except OSError:         # nothing set aside in it, or just cleaned up
                continue
    return names


def sync_modlist_with_mods_folder(modlist_path: Path, mods_dir: Path) -> None:
    """Sync modlist_path against mods_dir:

      - Prepend any mod folders not yet in modlist as disabled entries.
      - Remove any non-separator entries whose folder no longer exists, unless
        an update has it set aside (the entry's place and state would be lost).

    Skips MO2 separator dummy folders (_separator suffix) and profile-root
    infrastructure folder names (see _RESERVED_STAGING_NAMES), and an update's
    scratch folders. Creates modlist_path if it does not exist. Pure pathlib — no GUI toolkit — so both
    the Tk and Qt Refresh paths can call it (the Tk add-game dialog re-imports
    it from here).
    """
    if not mods_dir.is_dir():
        if not modlist_path.exists():
            modlist_path.touch()
        return

    # Normalise mod folder names that Windows/Wine path resolution would mangle
    # (leading/trailing whitespace, trailing dots, reserved characters). Such a
    # folder desyncs from the modlist: read_modlist strips whitespace from the
    # line, and the folder name is unaddressable to Wine tools, but the
    # index/filemap read the raw folder name — so build_filemap's
    # index.get(name) misses and the mod drops out of filemap.txt entirely (no
    # conflicts, no Data-tab rows, no plugins). Rename each such folder to the
    # SAME sanitized name the installer uses (sanitize_mod_folder_name), at the
    # source, so the folder, the index, and every downstream reader agree. Skip
    # when a folder with the sanitized name already exists (a distinct mod) to
    # avoid clobbering it, and skip the "Mod"/DOS-name fallbacks (never rename a
    # folder to a generic placeholder).
    try:
        from Utils.mods.mod_name_utils import sanitize_mod_folder_name
    except Exception:
        sanitize_mod_folder_name = None
    # old folder name -> sanitized name, for mods actually renamed below. Used
    # to patch existing modlist.txt lines in place (see the parse loop further
    # down) so a rename doesn't look like "old mod deleted, new mod appeared"
    # — that would silently drop the enabled bit and load-order position, and
    # append a disabled duplicate instead.
    renamed: dict[str, str] = {}
    if sanitize_mod_folder_name is not None:
        try:
            for d in list(mods_dir.iterdir()):
                if (not d.is_dir() or d.name.endswith("_separator")
                        or is_scratch_folder(d.name)):
                    continue
                clean = sanitize_mod_folder_name(d.name)
                # No change, or the sanitizer bailed to its placeholder fallback
                # (empty/reserved → "Mod"): leave the folder alone.
                if clean == d.name or clean == "Mod":
                    continue
                target = mods_dir / clean
                if target.exists():
                    app_log(f"Modlist sync: mod folder {d.name!r} needs "
                            f"normalising but {clean!r} already exists — NOT "
                            f"renamed (rename one manually; the malformed copy "
                            f"will not deploy).")
                    continue
                try:
                    d.rename(target)
                    renamed[d.name] = clean
                    app_log(f"Modlist sync: renamed mod folder {d.name!r} → "
                            f"{clean!r} (the original name would desync the "
                            f"modlist/index and is unreachable to Wine tools).")
                except OSError as exc:
                    app_log(f"Modlist sync: could not rename {d.name!r} → "
                            f"{clean!r}: {exc}")
        except OSError:
            pass

    with _lock_for(modlist_path):       # an install may be adding its row
        _sync_rows(modlist_path, mods_dir, renamed)


def _mod_folders(mods_dir: Path) -> "set[str]":
    return {
        d.name for d in mods_dir.iterdir()
        if d.is_dir()
        and not d.name.endswith("_separator")
        and not is_scratch_folder(d.name)
        and d.name.lower() not in _RESERVED_STAGING_NAMES
    }


def _sync_rows(modlist_path: Path, mods_dir: Path, renamed: "dict[str, str]") -> None:
    # An update moves the old folder aside and the new one in, maybe right now:
    # whenever that is, the mod is seen in one of these. A row goes only if its
    # mod is in none of them.
    before = _mod_folders(mods_dir)
    set_aside = {n.casefold() for n in _set_aside(mods_dir)}
    on_disk = _mod_folders(mods_dir)
    by_fold: "dict[str, list[str]]" = {}
    for folder in on_disk:
        by_fold.setdefault(folder.casefold(), []).append(folder)

    # Parse existing modlist lines, dropping entries whose folder is gone.
    existing_lines: list[str] = []
    existing_names: set[str] = set()
    dropped: list[str] = []
    if modlist_path.exists():
        lines = modlist_path.read_text(encoding="utf-8").splitlines()
        listed = {line.strip()[1:] for line in lines}
        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue
            if stripped[0] in ("+", "-", "*"):
                name = stripped[1:]
                # Follow a rename from the normalising pass above so it reads
                # as "same mod, new name" rather than "deleted, then a new
                # disabled duplicate appeared" — preserves the enabled bit
                # (the +/-/* prefix) and the line's load-order position.
                if name in renamed:
                    name = renamed[name]
                    stripped = stripped[0] + name
                # The same for a folder that now differs in case only (an update
                # installs under the new archive's casing).
                same = by_fold.get(name.casefold(), [])
                if (name not in on_disk and len(same) == 1 and same[0] not in listed
                        and same[0] not in existing_names):
                    name = same[0]
                    stripped = stripped[0] + name
                # Keep separators always; only keep mods that exist on disk.
                if (name.endswith("_separator") or name in on_disk or name in before
                        or (name.casefold() in set_aside and not same)):
                    existing_lines.append(stripped)
                    existing_names.add(name)
                else:
                    dropped.append(name)
            else:
                existing_lines.append(stripped)

    # Safety: dropping an entry also loses its enabled bit — unrecoverable. A
    # few missing folders is a real manual delete; MOST of the modlist missing
    # from mods_dir means mods_dir itself resolved to the wrong folder (e.g.
    # the shared mods/ while a profile-specific-mods profile is active,
    # because a background worker left game._active_profile_dir stale). Never
    # rewrite the modlist from a view of the wrong staging folder.
    existing_mod_count = len(dropped) + sum(
        1 for l in existing_lines
        if l[0] in ("+", "-", "*") and not l[1:].endswith("_separator"))
    if len(dropped) >= 5 and len(dropped) * 2 >= existing_mod_count:
        app_log(f"Modlist sync ABORTED: {len(dropped)} of {existing_mod_count} "
                f"mod entr(y/ies) have no folder under '{mods_dir}' — staging "
                f"path desync suspected; modlist.txt left untouched.")
        return

    new_mods = sorted(on_disk - existing_names)
    new_lines = [f"-{name}" for name in new_mods]

    if new_mods or dropped:
        _added_names = (f" +[{', '.join(new_mods[:5])}"
                        + ("…]" if len(new_mods) > 5 else "]")) if new_mods else ""
        _dropped_names = (f" -[{', '.join(dropped[:5])}"
                          + ("…]" if len(dropped) > 5 else "]")) if dropped else ""
        app_log(f"Modlist sync: +{len(new_mods)} added (disabled), "
                f"-{len(dropped)} removed{_added_names}{_dropped_names}")

    all_lines = new_lines + existing_lines
    write_atomic_text(modlist_path,
                      "\n".join(all_lines) + ("\n" if all_lines else ""))
