"""Toolkit-neutral automatic (premium) Nexus collection install (no Tk / no Qt).

A faithful port of ``gui/collections_dialog.py:_run_install`` — the premium
download→install pipeline — with the Tk widget calls replaced by a callback
interface and the Tk-only ``install_mod_from_archive`` replaced by the neutral
``Utils.mods.mod_install.install_collection_archive``. The heavy backend
(``fomod_installer``/``bain_installer``/``nexus_download``/``collection_reset``/
``nexus_meta``/``loot_sorter``) is reused verbatim.

Load order is driven by ``collection.json`` from the collection archive: the
``mods`` array (via ``_resolve_collection_priorities``) defines install order,
the ``plugins`` array defines plugins.txt order. Both are written after all mods
install.

The caller (Qt) constructs :class:`CollectionInstallCallbacks` (each a single
``Signal.emit`` marshaling to a UI-thread slot) + :class:`CollectionInstallControl`
(cancel/pause/stop Events) and runs :func:`run_collection_install` on a daemon
thread. Interactive FOMOD/BAIN mods with no author selections are DEFERRED to the
end and resolved one-by-one via ``callbacks.resolve_fomod`` / ``resolve_bain``.

v1 wires the NEW-profile path (the primary flow). Append/update reconcile helpers
are ported but not yet wired (see ``overwrite_existing`` / ``update_context``).
"""

from __future__ import annotations

import configparser as _cp
import configparser as _cpi
import importlib.util
import itertools as _itertools
import json
import os as _os_col
import queue as _queue
import re
import re as _re
import shutil
import shutil as _shutil
import shutil as _shutil_skip
import sys
import tempfile as _tf
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from Nexus.manual_download_watch import (
    DOWNLOAD_RETRY_DELAYS,  # noqa: F401 -- re-exported for callers and tests
    download_with_retry,
    is_mod_removed,
    should_fallback_to_browser,
    start_manual_install,
)
from Nexus.nexus_download import (
    DownloadResult,
    _find_cached_archive,
    _get_downloads_dir,
    delete_archive_and_sidecar,
)
from Nexus.nexus_meta import _read_ini, build_meta_from_download
from Utils.app_log import noop_log as _noop
from Utils.atomic_write import write_atomic_text
from Utils.collections import collection_update as _cu
from Utils.collections.collection_diff import user_versions
from Utils.collections.collection_reset import (
    _apply_collection_groups,
    _resolve_collection_priorities,
)
from Utils.config_paths import get_download_cache_dir_for_game, list_all_cache_dirs
from Utils.downloads import archive_claims
from Utils.downloads.download_locations import (
    is_default_downloads_disabled,
    load_extra_download_locations,
)
from Utils.downloads.download_scheduler import order_by_size, run_smallest_first
from Utils.extract_budget import ExtractionMemoryBudget, get_uncompressed_size
from Utils.file_hash import md5_matches
from Utils.mods.mod_install import (
    BAIN_DEFERRED,
    FOMOD_DEFERRED,
    install_collection_archive,
)
from Utils.mods.modlist import ModEntry, read_modlist, write_modlist
from Utils.plugins.plugins import PluginEntry, write_loadorder, write_plugins
from Utils.ui_config import (
    load_clear_archive_after_install,
    load_collection_settings,
    load_keep_fomod_archives,
)
from Utils.xdg import open_url as _open_browser_url


# ---------------------------------------------------------------------------
# Pure map helpers moved verbatim from gui/collections_dialog.py (imported back
# there to keep ONE implementation). No Tk.
# ---------------------------------------------------------------------------
def _build_collision_suffix_map(
    schema_mods: "list[dict]",
    schema_file_id_to_logical: "dict[int, str]",
    schema_pos_to_name: "dict[int, str]",
    schema_file_id_to_pos: "dict[int, int]",
) -> "dict[int, str]":
    """Return file_id → suffix to append when multiple collection entries from
    different mod pages would otherwise install into the same folder. Returns ""
    for non-colliding entries; the suffix string for colliders."""
    base_to_fids: dict[str, list[int]] = {}
    fid_to_base: dict[int, str] = {}
    fid_to_mod_id: dict[int, int] = {}
    for sm in schema_mods:
        src = sm.get("source") or {}
        fid = src.get("fileId")
        if fid is None:
            continue
        fid = int(fid)
        logical = schema_file_id_to_logical.get(fid, "") or ""
        schema_name = schema_pos_to_name.get(
            schema_file_id_to_pos.get(fid, -1), "") or ""
        base = (logical or schema_name or sm.get("name") or "").strip()
        if not base:
            continue
        fid_to_base[fid] = base
        mid = src.get("modId")
        if mid:
            fid_to_mod_id[fid] = int(mid)
        base_to_fids.setdefault(base.lower(), []).append(fid)

    result: dict[int, str] = {}
    for fid, base in fid_to_base.items():
        # Distinct files only: the same file listed twice (e.g. one FOMOD with two
        # choice sets) is one install, not a collision.
        siblings = list(dict.fromkeys(base_to_fids.get(base.lower(), [])))
        if len(siblings) <= 1:
            result[fid] = ""
            continue
        sibling_mod_ids = {fid_to_mod_id.get(s) for s in siblings}
        sibling_mod_ids.discard(None)
        if len(sibling_mod_ids) <= 1:
            # Several files of ONE mod page under one name (main + HD, variants,
            # patches). They used to share a folder, so each install replaced the
            # one before it and only the last file survived (OAAB_Data's HD
            # textures wiped its .esm: "missing master"). Number them in manifest
            # order; the first keeps the plain name so existing installs match.
            n = siblings.index(fid) + 1
            result[fid] = "" if n == 1 else f" ({n})"
            continue
        mod_id = fid_to_mod_id.get(fid)
        result[fid] = f" ({mod_id})" if mod_id else ""
    return result


def deploys_at_data_root(rel_path: str, strip_prefixes: "set[str]") -> bool:
    """True when *rel_path* (a file's path relative to its mod folder) lands at
    the TOP LEVEL of the game's data dir once deployed.

    A Bethesda engine only loads plugins sitting directly in Data/. Plenty of
    mods ship a spare copy of their plugins in a subfolder — "here are the
    patches for mods you might also have" — e.g. ``Better Ship Part Flips/
    Optional/BSPF-USU-Patch.esm``. Those deploy to ``Data/Optional/`` and are
    inert, so registering them as plugins gives the user phantom rows, phantom
    "missing master" warnings for mods they never installed, and phantom
    entries for LOOT to sort. Worse, enough of them trip the plugin panel's
    mass-miss guard (``_PRUNE_MAX``), which then refuses to prune ANY stale
    entry, so they persist for the life of the profile. Observed on Starfield
    Revisited Rev67: 18 such plugins from three mods, 12 of them reporting a
    master that collection never included.

    A leading strip-prefix segment is removed first (``game.mod_folder_strip_
    prefixes``, e.g. Bethesda's ``Data``), because the filemap builder strips it
    too — ``Customizable Item Sorter/Data/Item Sorter.esm`` really does deploy to
    the root. Mirrors ``plugin_state._filemap_deployed_plugins``, which already
    applies this rule ("top-level plugins only (matches deploy layout)") to the
    finished filemap.
    """
    parts = [seg for seg in rel_path.replace("\\", "/").split("/") if seg]
    if len(parts) > 1 and parts[0].lower() in {p.lower() for p in (strip_prefixes or ())}:
        parts = parts[1:]
    return len(parts) == 1


def choose_recorded_choices(blocks, config):
    """Pick which recorded ``choices`` block to replay when a collection lists
    one file several times.

    *blocks* is what ``CollectionSchemaIndex.fomod_raw_by_file_id`` holds -- a
    list, since the same Nexus file can appear more than once with different
    picks. A single dict (or None) is accepted and returned as-is, so callers
    that have only one block need no special case.

    The entries are indistinguishable until the FOMOD is downloaded and parsed,
    so the choice is made here, against the real ``ModuleConfig.xml``: the first
    block whose picks actually resolve to files wins. A FOMOD's "keep it stock"
    options legitimately ship no files, so a configuration made entirely of
    them installs nothing -- correct for that entry, useless as the one entry
    chosen on the user's behalf. Falls back to the first block when none of
    them resolve to files, which keeps the "the author chose nothing" result
    intact rather than inventing a pick.
    """
    if not isinstance(blocks, list):
        return blocks
    if not blocks:
        return None
    if len(blocks) == 1 or config is None:
        return blocks[0]
    from Utils.collections.collection_fomod_audit import resolve_recorded_choices
    from Utils.installers.fomod_installer import resolve_files
    for block in blocks:
        try:
            selections, _findings = resolve_recorded_choices(config, block)
            if resolve_files(config, selections):
                return block
        except Exception:          # a malformed block must not sink the install
            continue
    return blocks[0]


def _fomod_choices_from_collection(choices: dict) -> "dict[str, dict[str, list[str]]]":
    """Convert a collection.json FOMOD ``choices`` block to the saved_selections
    format ``{str(step_idx): {group: [plugins]}}`` that ``resolve_files`` expects.

    One implementation, in ``collection_fomod_audit``, shared with the installer's
    apply-time resolution and the CLI auditor. It keeps a group the author left
    empty as an explicit ``[]`` rather than dropping it: ``_selected_in_group``
    treats an explicit empty entry as "the author chose nothing here" and an
    ABSENT group as "fall back to the cross-step group-name map", so dropping it
    let another step's same-named group bleed in.
    """
    from Utils.collections.collection_fomod_audit import convert_choices
    return convert_choices(choices)


# ---------------------------------------------------------------------------
# Collection manifest index — every read-only lookup derived from collection.json
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class CollectionSchemaIndex:
    """Read-only lookups derived once from ``collection.json``.

    Built by :func:`_build_schema_index` before the download/install pipeline
    starts and never mutated afterwards, so it is safe to share unsynchronised
    across the download and install worker threads.

    ``file_id_to_pos`` is the REVERSED priority rank (0 = top of the modlist),
    resolved via ``_resolve_collection_priorities``. ``file_id_to_arrayidx`` is
    the plain ``mods``-array index — manual mode prompts in the order the author
    listed the mods, which is NOT the same order."""
    mods: "list[dict]"
    file_id_to_pos: "dict[int, int]"
    file_id_to_arrayidx: "dict[int, int]"
    file_id_to_logical: "dict[int, str]"
    file_id_to_mod_id: "dict[int, int]"
    file_id_to_install_type: "dict[int, str]"
    file_id_to_category: "dict[int, str]"
    file_id_to_phase: "dict[int, int]"
    file_id_to_size: "dict[int, int]"
    file_id_to_md5: "dict[int, str]"
    file_id_to_domain: "dict[int, str]"
    file_id_to_suffix: "dict[int, str]"
    pos_to_name: "dict[int, str]"
    fomod_by_file_id: "dict[int, dict]"
    # fileId -> EVERY raw manifest ``choices`` block recorded for it, kept
    # alongside the converted selections so the installer can resolve the
    # author's picks against the ModuleConfig.xml it actually downloaded and
    # report any that don't match.
    #
    # A list, not one block: a collection may list the same Nexus file more
    # than once with different picks -- "Compatibility 2.5 MAX" rev 13 ships
    # void_Mazda_MX-5_tuning_parts twice, differing only in body colour, and
    # only the manifest ``tag`` tells the two apart. Keyed by fileId alone the
    # second silently replaced the first, and when the survivor was the
    # all-defaults configuration (which that FOMOD answers with no files at
    # all) the mod staged nothing and was dropped as a Mosaic fault, while the
    # entry that does install a file was never tried.
    fomod_raw_by_file_id: "dict[int, list[dict]]"
    bain_by_file_id: "dict[int, dict]"
    # fileId -> [{"path","md5"}, …]. Vortex records a FOMOD author's install
    # EITHER as replayable ``choices`` OR as ``hashes`` — the resulting file
    # set — and the two never appear together. Without this the hashes-only
    # mods fall through to the wizard and the user has to guess the author's
    # options (Skyland AIO, Lux, SMIM, XP32 … all land here).
    file_id_to_hashes: "dict[int, list[dict]]"


def _build_schema_index(collection_schema: dict) -> CollectionSchemaIndex:
    """Derive every per-file_id lookup the install pipeline needs from
    ``collection.json``.

    Pure: no I/O, no network, no game/API access — the whole thing is a fold
    over ``collection_schema["mods"]``."""
    schema_mods: list[dict] = collection_schema.get("mods", [])
    schema_file_id_to_pos: dict[int, int] = _resolve_collection_priorities(collection_schema)
    schema_pos_to_name: dict[int, str] = {}
    schema_file_id_to_logical: dict[int, str] = {}
    schema_file_id_to_mod_id: dict[int, int] = {}
    schema_file_id_to_install_type: dict[int, str] = {}
    schema_file_id_to_category: dict[int, str] = {}
    schema_file_id_to_phase: dict[int, int] = {}
    # source.fileSize / source.md5 / mods[].domainName — the GraphQL mod list
    # omits these for cross-domain entries (e.g. a Skyrim SE mod referenced by
    # an Enderal SE collection), so manual mode matches against the manifest
    # values first (Tk parity: collections_dialog.py schema_file_id_to_size/…).
    schema_file_id_to_size: dict[int, int] = {}
    schema_file_id_to_md5: dict[int, str] = {}
    schema_file_id_to_domain: dict[int, str] = {}
    # mods-array index (collection.json install order). NOT the same as
    # schema_file_id_to_pos, which is the REVERSED priority rank (0 = top of
    # modlist) — manual mode prompts in the order the author listed the mods.
    schema_file_id_to_arrayidx: dict[int, int] = {}
    fomod_by_file_id: dict[int, dict] = {}
    fomod_raw_by_file_id: dict[int, list[dict]] = {}
    bain_by_file_id: dict[int, dict] = {}
    file_id_to_hashes: dict[int, list[dict]] = {}
    _raw_logical: dict[int, str] = {}
    _raw_name: dict[int, str] = {}
    for schema_mod in schema_mods:
        src = schema_mod.get("source") or {}
        fid = src.get("fileId")
        if fid is not None:
            fid = int(fid)
            _raw_logical[fid] = src.get("logicalFilename") or ""
            _raw_name[fid] = schema_mod.get("name") or ""
    _logical_counts: dict[str, int] = {}
    for raw in _raw_logical.values():
        if raw:
            _logical_counts[raw] = _logical_counts.get(raw, 0) + 1

    for pos, schema_mod in enumerate(schema_mods):
        src = schema_mod.get("source") or {}
        fid = src.get("fileId")
        if fid is not None:
            fid = int(fid)
            topo_pos = schema_file_id_to_pos.get(fid, pos)
            schema_pos_to_name[topo_pos] = schema_mod.get("name") or ""
            raw_logical = _raw_logical.get(fid, "")
            schema_name = _raw_name.get(fid, "")
            if raw_logical and _logical_counts.get(raw_logical, 0) > 1:
                logical = schema_name or raw_logical
            else:
                logical = raw_logical or schema_name
            schema_file_id_to_logical[fid] = logical
            mid = src.get("modId")
            if mid:
                schema_file_id_to_mod_id[fid] = int(mid)
            _sz = src.get("fileSize")
            if _sz:
                try:
                    schema_file_id_to_size[fid] = int(_sz)
                except (TypeError, ValueError):
                    pass
            _md5_v = (src.get("md5") or "").strip().lower()
            if _md5_v:
                schema_file_id_to_md5[fid] = _md5_v
            _dom = (schema_mod.get("domainName") or "").strip()
            if _dom:
                schema_file_id_to_domain[fid] = _dom
            schema_file_id_to_arrayidx[fid] = pos
            _details = schema_mod.get("details") or {}
            _det_type = (_details.get("type") or "").strip()
            if _det_type:
                schema_file_id_to_install_type[fid] = _det_type
            _det_cat = (_details.get("category") or "").strip()
            if _det_cat:
                schema_file_id_to_category[fid] = _det_cat
            try:
                schema_file_id_to_phase[fid] = int(schema_mod.get("phase") or 0)
            except (TypeError, ValueError):
                schema_file_id_to_phase[fid] = 0
            choices = schema_mod.get("choices") or {}
            # .get, not []: a manifest carrying the type but no "selections" key
            # would otherwise raise KeyError straight out of this index build,
            # which is called unwrapped — aborting the ENTIRE collection install
            # over one malformed entry instead of just that mod.
            if choices.get("type") == "fomod":
                fomod_by_file_id[fid] = _fomod_choices_from_collection(choices)
                # The raw block too: at apply time the FOMOD is parsed, so the
                # author's picks can be matched against the options this
                # download actually has (and ``idx`` can rescue a renamed one).
                # Append: see CollectionSchemaIndex.fomod_raw_by_file_id for
                # why one fileId can carry several recorded configurations.
                _seen = fomod_raw_by_file_id.setdefault(fid, [])
                if choices not in _seen:
                    _seen.append(choices)
            elif choices.get("type") == "fomod_selections":
                fomod_by_file_id[fid] = choices.get("selections") or {}
            elif choices.get("type") == "bain_selections":
                bain_by_file_id[fid] = choices.get("selections") or {}
            # Only entries carrying BOTH a path and an md5 are usable; a
            # partial list would resolve to a partial install.
            _hs = [h for h in (schema_mod.get("hashes") or [])
                   if isinstance(h, dict) and h.get("path") and h.get("md5")]
            if _hs:
                file_id_to_hashes[fid] = _hs

    schema_file_id_to_suffix: dict[int, str] = _build_collision_suffix_map(
        schema_mods, schema_file_id_to_logical, schema_pos_to_name,
        schema_file_id_to_pos)

    return CollectionSchemaIndex(
        mods=schema_mods,
        file_id_to_pos=schema_file_id_to_pos,
        file_id_to_arrayidx=schema_file_id_to_arrayidx,
        file_id_to_logical=schema_file_id_to_logical,
        file_id_to_mod_id=schema_file_id_to_mod_id,
        file_id_to_install_type=schema_file_id_to_install_type,
        file_id_to_category=schema_file_id_to_category,
        file_id_to_phase=schema_file_id_to_phase,
        file_id_to_size=schema_file_id_to_size,
        file_id_to_md5=schema_file_id_to_md5,
        file_id_to_domain=schema_file_id_to_domain,
        file_id_to_suffix=schema_file_id_to_suffix,
        pos_to_name=schema_pos_to_name,
        fomod_by_file_id=fomod_by_file_id,
        fomod_raw_by_file_id=fomod_raw_by_file_id,
        bain_by_file_id=bain_by_file_id,
        file_id_to_hashes=file_id_to_hashes,
    )


# ---------------------------------------------------------------------------
# Pure per-mod lookups over a CollectionSchemaIndex. Hoisted out of
# run_collection_install() — each takes the index explicitly instead of
# closing over ~15 separate map locals.
# ---------------------------------------------------------------------------
def _with_root_companions(install_order: "list[tuple[float, str]]",
                          staging: Path) -> "list[tuple[float, str]]":
    """``install_order`` with each mod's ``"<mod> - Root"`` folder (a Root
    Folder mod, made by a mixed archive's install) right after it: half a
    step down, so it sorts below its mod and above the next one."""
    from Utils.mods.mod_install import _ROOT_COMPANION_SUFFIX, _root_companion_folder
    listed = {folder.lower() for _, folder in install_order}
    out = []
    for key, folder in install_order:
        out.append((key, folder))
        if folder.endswith(_ROOT_COMPANION_SUFFIX):
            continue
        companion = _root_companion_folder(staging, folder)
        if companion is not None and companion.name.lower() not in listed:
            out.append((key + 0.5, companion.name))
            listed.add(companion.name.lower())
    return out


def _sync_root_companions(modlist_path: Path, install_order, log) -> None:
    """Put every ``"<mod> - Root"`` in ``install_order`` right below its mod
    in modlist.txt, with the mod's enabled state: the two halves of one
    archive are one mod (the collection's disabled states only name the mod)."""
    from Utils.mods.mod_install import _ROOT_COMPANION_SUFFIX
    names = {f.lower() for _, f in install_order}
    entries = read_modlist(modlist_path)
    by_name = {e.name.lower(): e for e in entries}
    moved = 0
    for _, folder in install_order:
        if not folder.endswith(_ROOT_COMPANION_SUFFIX):
            continue
        parent_name = folder[:-len(_ROOT_COMPANION_SUFFIX)].lower()
        comp, parent = by_name.get(folder.lower()), by_name.get(parent_name)
        if comp is None or parent is None or parent_name not in names:
            continue
        entries.remove(comp)
        comp.enabled = parent.enabled
        entries.insert(entries.index(parent) + 1, comp)
        moved += 1
    if moved:
        write_modlist(modlist_path, entries)
        log(f"Collection install: placed {moved} Root folder(s) below their mods")


def _schema_sort_key(idx: CollectionSchemaIndex, m) -> int:
    """Collection-defined install order; unlisted mods sort last."""
    return idx.file_id_to_pos.get(m.file_id, len(idx.mods))


def _match_existing(idx: CollectionSchemaIndex, already_by_ids: dict,
                    already_by_fid: dict, mod) -> str:
    """Folder name of an already-installed copy of *mod*, or ""."""
    _mid = idx.file_id_to_mod_id.get(mod.file_id, 0) or getattr(mod, "mod_id", 0) or 0
    if _mid > 0 and (_mid, mod.file_id) in already_by_ids:
        return already_by_ids[(_mid, mod.file_id)]
    return already_by_fid.get(mod.file_id, "")


def _name_candidates(idx: CollectionSchemaIndex, mod) -> "list[str]":
    """Candidate install-folder names for *mod*, best first."""
    from Utils.mods.mod_name_utils import _suggest_mod_names
    logical = idx.file_id_to_logical.get(mod.file_id, "") or ""
    schema_name = idx.pos_to_name.get(
        idx.file_id_to_pos.get(mod.file_id, -1), "") or ""
    candidates: list[str] = []
    name_sources = (logical, schema_name) if (logical or schema_name) \
        else (mod.mod_name or "",)
    for raw in name_sources:
        if raw:
            for s in _suggest_mod_names(raw):
                if s and s not in candidates:
                    candidates.append(s)
    return candidates


def _name_fallback_folder(idx: CollectionSchemaIndex, mod,
                          staging_lower_map: "dict[str, str]",
                          staging_folder_fid: "dict[str, int]") -> str:
    """Existing staging folder matched to *mod* by name alone, or "".

    Skips a folder whose meta.ini records a different file of THIS collection: with
    same-named files of one mod page (main + HD) the plain name belongs to the first
    file, and claiming it for the others would mark them installed when they are not."""
    for candidate in _name_candidates(idx, mod):
        folder = staging_lower_map.get(candidate.lower())
        if not folder:
            continue
        owner = staging_folder_fid.get(folder.lower(), 0)
        if owner and owner != mod.file_id and owner in idx.file_id_to_pos:
            continue
        return folder
    return ""


def _preferred_name(idx: CollectionSchemaIndex, mod) -> str:
    """Install-folder name for *mod*, plus any collision suffix."""
    logical = idx.file_id_to_logical.get(mod.file_id, "") or ""
    schema_name = idx.pos_to_name.get(
        idx.file_id_to_pos.get(mod.file_id, -1), "") or ""
    pref = logical or schema_name or mod.mod_name or ""
    return pref + idx.file_id_to_suffix.get(mod.file_id, "")


def _resolve_existing_folder(idx: CollectionSchemaIndex, mod, already_by_ids: dict,
                             already_by_fid: dict, staging_lower_map: "dict[str, str]",
                             staging_folder_fid: "dict[str, int]") -> str:
    """The staging folder already holding *mod*, or "" if it still needs installing."""
    folder = _match_existing(idx, already_by_ids, already_by_fid, mod)
    if folder:
        # A same-named sibling (number 2, 3, ...) matched by its file id to the PLAIN
        # name was installed under the old scheme, where every file of the page shared
        # that one folder and the last install won. Its content is gone from there, and
        # its own numbered folder does not exist yet: install it again.
        suffix = idx.file_id_to_suffix.get(mod.file_id, "")
        if suffix and folder.lower() == _preferred_name(idx, mod)[:-len(suffix)].lower():
            return ""
        return folder
    return _name_fallback_folder(idx, mod, staging_lower_map, staging_folder_fid)


def _users_folders(staging: Path, user_versions: "dict[int, str]",
                   replaced: "set[str]") -> "set[str]":
    """The folders holding the user's own versions, but those the update replaces."""
    own = set(user_versions.values())
    if staging.is_dir():
        own |= {p.name for p in staging.iterdir() if p.is_dir() and _cu.is_users_own(p)}
    return own - replaced


def _keep_off_users_mods(idx: CollectionSchemaIndex, to_download: list, staging: Path,
                         own: "set[str]", log) -> None:
    """Number the folder of every mod that would otherwise be installed over one
    of *own*, the user's own versions."""
    own_lower = {name.lower() for name in own}
    if not own_lower:
        return
    taken = {p.name.lower() for p in staging.iterdir()}
    for mod in to_download:
        names = [*_name_candidates(idx, mod), _preferred_name(idx, mod)]
        if not own_lower & {n.lower() for n in names}:
            continue
        n = 2
        while any(f"{name} ({n})".lower() in taken for name in names):
            n += 1
        idx.file_id_to_suffix[mod.file_id] = f" ({n})"
        taken |= {f"{name} ({n})".lower() for name in names}
        log(f"Collection install: '{mod.mod_name}' goes in a folder of its own, "
            f"numbered ({n}): the name is taken by your own mod")


def _manual_domain(idx: CollectionSchemaIndex, game_domain: str, mod) -> str:
    """Nexus domain for *mod*, honouring cross-domain manifest entries."""
    return ((getattr(mod, "domain_name", "") or "").strip()
            or idx.file_id_to_domain.get(mod.file_id, "")
            or game_domain)


def _manual_url(idx: CollectionSchemaIndex, game_domain: str, mod) -> str:
    """Nexus files-tab URL for *mod* (manual mode "Open Download Page")."""
    # Prefer collection.json's source.modId + domainName for cross-domain
    # entries so "Open Download Page" lands on the mod's real Nexus page.
    _mid = idx.file_id_to_mod_id.get(mod.file_id, 0) or mod.mod_id
    return (f"https://www.nexusmods.com/{_manual_domain(idx, game_domain, mod)}"
            f"/mods/{_mid}?tab=files&file_id={mod.file_id}")


def _build_prebuilt_meta(idx: CollectionSchemaIndex, slug: str, mod,
                         effective_domain: str, revision: str = ""):
    """meta.ini contents to write alongside *mod* once installed, or None."""
    try:
        _effective_mod_id = idx.file_id_to_mod_id.get(mod.file_id, 0) or mod.mod_id
        pmeta = build_meta_from_download(
            game_domain=effective_domain, mod_id=_effective_mod_id,
            file_id=mod.file_id, archive_name=mod.file_name or "",
            from_collection=slug)
        pmeta.from_collection_revision = revision
        pmeta.nexus_name = mod.mod_name or ""
        pmeta.author = mod.mod_author or ""
        pmeta.uploaded_by = mod.uploaded_by or ""
        pmeta.version = mod.version or ""
        if getattr(mod, "category_id", 0):
            pmeta.category_id = mod.category_id
        if getattr(mod, "category_name", ""):
            pmeta.category_name = mod.category_name
        # Manifest category name (details.category) — the only source, as
        # the GraphQL mod list omits categories. Applied when the mod
        # object itself carries none.
        _schema_cat = idx.file_id_to_category.get(mod.file_id, "")
        if _schema_cat and not pmeta.category_name:
            pmeta.category_name = _schema_cat
        if idx.file_id_to_install_type.get(mod.file_id, "").lower() == "dinput":
            pmeta.root_folder = True
        return pmeta
    except Exception:
        return None


def _fetch_extra_meta(api, game_domain: str, idx: CollectionSchemaIndex,
                      extra_meta: dict, ready: threading.Event, log) -> None:
    """Background batched GraphQL fetch of category + endorsement.

    Runs concurrently with the whole download/install pipeline and never gates
    the critical path; Step 5 waits on *ready* before reconciling."""
    try:
        unique_mids = sorted(set(idx.file_id_to_mod_id.values()))
        if unique_mids:
            result = api.graphql_mod_update_info_batch(
                [(game_domain, mid) for mid in unique_mids])
            extra_meta.update(result)
    except Exception as exc:
        log(f"Collection install: background metadata fetch failed: {exc}")
    finally:
        ready.set()


# ---------------------------------------------------------------------------
# Shared pipeline state
# ---------------------------------------------------------------------------
@dataclass
class _PipelineState:
    """Mutable state shared by the download producers and the install consumers.

    Bundled into one object so the pipeline stages can be passed what they need
    without either closing over ~17 separate locals or growing a 20-argument
    signature. ``dl_done`` / ``dl_bytes_done`` / ``total_bytes`` are here for a
    second reason: as plain locals they needed ``nonlocal`` to be rebound from a
    nested function, which is what kept the download/install stages trapped
    inside ``run_collection_install``. As attributes they rebind across a
    function boundary like the other fields mutate.

    LOCK DISCIPLINE — unchanged from when these were locals, and load-bearing:

    * ``dl_lock`` guards ``dl_done``, ``dl_bytes_done``, ``total_bytes``,
      ``dl_results``, ``per_mod_prev`` and ``dl_last_emit``.
    * ``install_lock`` guards ``install_counters``, ``install_results``,
      ``fomod_deferred``, ``bain_deferred``, ``archive_use_count``,
      ``external_archive_paths``, ``mod_outcomes`` and ``fomod_outcomes``.
    * ``iq_seq_lock`` guards only the install-queue sequence counter.

    ``mod_outcomes`` is also written unlocked during the single-threaded
    prescan, before any worker thread exists; every write once the pipeline is
    running holds ``install_lock``.

    Read a field under the same lock that guards writing it. Nothing here is
    safe to touch unsynchronised once the workers have started."""
    # --- rebound scalars (were nonlocal) ---
    dl_done: int = 0
    dl_bytes_done: int = 0
    total_bytes: int = 0
    cache_hit_done: int = 0   # of dl_done, how many were already-cached (dl_lock)
    # --- locks ---
    dl_lock: threading.Lock = field(default_factory=threading.Lock)
    install_lock: threading.Lock = field(default_factory=threading.Lock)
    iq_seq_lock: threading.Lock = field(default_factory=threading.Lock)
    # --- download bookkeeping (dl_lock) ---
    dl_results: "dict[int, tuple]" = field(default_factory=dict)
    per_mod_prev: "dict[int, int]" = field(default_factory=dict)
    dl_last_emit: "dict[int, float]" = field(default_factory=dict)
    agg_state: dict = field(default_factory=dict)
    # --- install bookkeeping (install_lock) ---
    install_counters: dict = field(
        default_factory=lambda: {"installed": 0, "skipped": 0, "done": 0})
    install_results: "dict[int, str]" = field(default_factory=dict)
    fomod_deferred: list = field(default_factory=list)
    bain_deferred: list = field(default_factory=list)
    archive_use_count: "dict[str, int]" = field(default_factory=dict)
    external_archive_paths: "set[str]" = field(default_factory=set)
    mod_outcomes: "dict[int, dict]" = field(default_factory=dict)
    # display name -> how its FOMOD was answered (author_choices | author_hashes
    # | defaults | wizard), for the end-of-install FOMOD summary. Keyed on the
    # name rather than the fileId so off-site mods, which have none, are counted
    # too — and the name is what the summary prints anyway. (install_lock)
    fomod_outcomes: "dict[str, str]" = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Callback / control interface (the Qt caller wires each to a Signal.emit).
# ---------------------------------------------------------------------------


@dataclass
class CollectionInstallCallbacks:
    on_status: Callable[[str], None] = _noop            # status line text
    on_progress: Callable[["float | None"], None] = _noop  # 0..1 or None=hide
    on_agg_download: Callable[[int, int, float], None] = _noop  # bytes cur,total,MB/s
    on_display_total: Callable[[int], None] = _noop     # true collection size (bytes)
    on_cache_progress: Callable[[int, int], None] = _noop  # cache_hit_done, dl_done — lets the UI tell "already cached" from "downloading"
    # RED — active downloads
    on_dl_mod_start: Callable[[int, str, int], None] = _noop   # file_id,name,size
    on_dl_mod_update: Callable[[int, int, int], None] = _noop  # file_id,cur,tot
    on_dl_mod_finish: Callable[[int], None] = _noop            # file_id
    # GREEN — extracting/queued
    on_extract_queue: Callable[[int, str], None] = _noop       # file_id,name
    on_extract_add: Callable[[int, str], None] = _noop
    on_extract_update: Callable[[int, int, int], None] = _noop  # file_id,cur,tot (tot 0 = busy)
    on_extract_remove: Callable[[int], None] = _noop
    on_row_installed: Callable[[int], None] = _noop            # file_id landed
    # manual (non-premium) mode — current-mod card payload dict
    on_manual_mod: Callable[[dict], None] = _noop
    # logging / lifecycle
    on_log: Callable[[str], None] = _noop
    on_done: Callable[[int, int, int, str], None] = _noop      # installed,skipped,total,profile
    on_paused: Callable[[int, str], None] = _noop              # installed,profile
    on_cancelled: Callable[[object], None] = _noop             # profile_dir (Path)
    # interactive resolvers (BLOCK the worker; caller marshals a wizard)
    resolve_fomod: "Callable | None" = None   # (config, base, name, inst, act, loose, saved) -> dict|None
    resolve_bain: "Callable | None" = None     # (subpkgs, root, name) -> {"selected":[...]}|None


def _remove_archive(path: Path, reason: str) -> bool:
    """Delete an archive this install is done with, unless one of the user's own
    installs needs it."""
    return archive_claims.remove_unclaimed(
        path, lambda: delete_archive_and_sidecar(path, reason))


@dataclass
class CollectionInstallControl:
    cancel: threading.Event = field(default_factory=threading.Event)
    pause: threading.Event = field(default_factory=threading.Event)
    stop: threading.Event = field(default_factory=threading.Event)  # set by BOTH pause & cancel
    # manual mode — user actions from the overlay: a str path (Select File…)
    # or None (Skip, honored for optional mods only). Mirrors Tk's
    # _manual_file_queue.
    manual_queue: _queue.Queue = field(default_factory=_queue.Queue)
    # Off-site (source.type "browse"/"direct") mods the manifest lists that
    # STILL need a manual download after this run — populated by
    # run_collection_install once it has checked the download cache for each
    # one (see _try_offsite_from_cache). The caller reads this instead of
    # blindly showing every off-site entry from the manifest, so a mod the
    # user already downloaded by hand (and that got auto-installed from
    # cache) doesn't get reported as still missing.
    unresolved_offsite: "list[tuple[str, str]]" = field(default_factory=list)
    # Mods that did NOT end up in the profile after a clean finish, as
    # ``build_install_report`` failure dicts (name, mod_id, file_id, status,
    # detail). Read by the app to show a dialog instead of a log-only line.
    failed_mods: "list[dict]" = field(default_factory=list)
    # Post-install warnings about the finished profile (e.g. SKSE64 built for a
    # different game runtime than the installed exe) — see collection_audit.
    audit_warnings: "list[str]" = field(default_factory=list)
    # Update runs only: False when the run stopped early or a download can
    # still be retried -- the profile then keeps its old revision, and running
    # the update again picks up what is left.
    update_complete: "bool | None" = None
    # Bundled mods the manifest lists but the collection archive doesn't contain.
    missing_bundled: "list[str]" = field(default_factory=list)
    # The archives this run downloaded: all that a cancel may clear from the cache.
    own_archives: "set[str]" = field(default_factory=set)


def _audit_profile(game, profile_dir, modlist_path, staging_path, log_fn=_noop) -> "list[str]":
    """Post-install warnings about the finished profile (never raises)."""
    warnings: list[str] = []
    try:
        from Utils.modding_tools import skyrim_runtime as _sr
        if str(getattr(game, "steam_id", "")) == str(_sr.STEAM_APP_ID) and staging_path is not None:
            from Utils.collections import collection_audit as _au
            from Utils.mods.modlist import read_modlist
            enabled = [e.name for e in read_modlist(Path(modlist_path))
                       if e.enabled and not e.is_separator]
            found = _au.find_skse_runtimes(
                staging_path, enabled, [Path(profile_dir) / "Root_Folder"])
            text = _au.check_skse_runtime(_sr.read_runtime_version(game.get_game_path()), found)
            if text:
                warnings.append(text)
    except Exception as exc:                                  # noqa: BLE001 — an audit must never break an install
        log_fn(f"Collection install: profile audit skipped: {exc}")
    return warnings


INSTALL_REPORT_NAME = "install_report.json"

# Plain-language reasons for the outcome statuses the pipeline records.
_STATUS_TEXT = {
    "download_failed": "download failed",
    "mod_removed": "removed from Nexus — the collection needs updating by its author",
    "install_failed": "install failed",
    # Not necessarily a fault: a FOMOD's "keep it stock" options ship no files,
    # so a configuration made entirely of them installs nothing by design. The
    # old wording blamed Mosaic outright and sent a real investigation down the
    # wrong path. Say what happened and leave the cause open.
    "stage_empty": "its installer produced no files from the recorded choices — either "
                   "those choices select nothing to install, or Mosaic could not apply "
                   "them (not a download problem)",
    "deferred": "waiting on a FOMOD/BAIN choice that never completed",
    "unknown": "did not finish installing",
}
# Statuses where simply running the install again can succeed. Everything else is
# deterministic: it will fail the same way until something is fixed.
_RETRYABLE_STATUSES = frozenset({"download_failed"})
# For these the recorded detail is diagnostic noise (e.g. "archive=<file name>"),
# so the plain-language text is shown instead of it.
_PLAIN_ONLY_STATUSES = frozenset({"stage_empty", "deferred", "unknown"})


def build_fomod_summary(fomod_outcomes: "dict[str, str]") -> dict:
    """Group ``{mod name: outcome}`` into the end-of-install FOMOD summary.

    This is the answer to "did the installer follow the collection's FOMOD
    settings?" — a question the log could not answer before, because every
    FOMOD logged the same line whether the author had recorded its choices or
    not. ``unspecified`` is the list that matters: mods the collection recorded
    nothing for, which were installed with the FOMOD's own defaults.
    """
    counts = {"author_choices": 0, "author_hashes": 0, "defaults": 0, "wizard": 0}
    unspecified: list[str] = []
    answered: list[str] = []
    for name, outcome in fomod_outcomes.items():
        if outcome in counts:
            counts[outcome] += 1
        if outcome == "defaults":
            unspecified.append(name)
        elif outcome == "wizard":
            answered.append(name)
    return {"counts": counts, "total": len(fomod_outcomes),
            "unspecified": sorted(unspecified), "answered_by_user": sorted(answered)}


def log_fomod_summary(summary: dict, log) -> None:
    """Write *summary* to the install log. No-op when the collection had no
    FOMODs at all, so a collection of plain archives stays quiet."""
    if not summary.get("total"):
        return
    c = summary["counts"]
    log(f"Collection FOMOD summary: {c['author_choices']} used the author's "
        f"recorded choices, {c['author_hashes']} used a recorded file manifest, "
        f"{c['defaults']} had no recorded choices and used the FOMOD's own "
        f"defaults, {c['wizard']} asked you.")
    if summary["unspecified"]:
        log("  The collection left these mods' FOMOD options unspecified — "
            "defaults were applied, review them if a mod looks wrong:")
        for _n in summary["unspecified"]:
            log(f"    • {_n}")


def find_missing_mods(ordered_mods, install_results: "dict[int, str]",
                      mod_outcomes: "dict[int, dict]", staging) -> list:
    """Manifest mods that did not end up staged, as ``(name, mod_id, file_id,
    status, detail)`` tuples (the shape :func:`build_install_report` takes).

    A mod counts as staged when its folder exists under *staging*. That folder is
    in *install_results* for mods installed in this run, but a mod an earlier run
    already installed is only recorded as status ``existing`` with its folder as the
    detail; without that fallback every resumed or repeated install reported all
    of its earlier mods as "did not install" (87 false failures after a collection
    install that had been resumed after crashes)."""
    missing: list = []
    for mod in ordered_mods:
        fid = getattr(mod, "file_id", 0) or 0
        if not fid:
            continue
        oc = mod_outcomes.get(fid, {})
        folder = install_results.get(fid)
        if not folder and oc.get("status") == "existing":
            folder = oc.get("detail")
        staged_ok = bool(folder) and (staging is not None
                                      and (Path(staging) / folder).is_dir())
        if staged_ok:
            continue
        if oc.get("status") == "skipped_manual":
            continue  # user chose to skip an optional mod
        missing.append((getattr(mod, "mod_name", "") or f"file {fid}",
                        getattr(mod, "mod_id", 0) or 0, fid,
                        oc.get("status", "unknown"), oc.get("detail", "")))
    return missing


def build_install_report(missing, *, total: int, slug: str = "",
                         revision: "int | None" = None,
                         fomod: "dict | None" = None) -> dict:
    """The end-of-install report: which mods are not in the profile and why.

    *missing* is the audit's list of ``(name, mod_id, file_id, status, detail)``.
    *fomod* is :func:`build_fomod_summary`'s output, carried so the profile's
    ``install_report.json`` records which mods the collection didn't specify.
    """
    failed = []
    for name, mod_id, file_id, status, detail in missing:
        status = str(status)
        plain = _STATUS_TEXT.get(status, status)
        failed.append({
            "name": str(name), "mod_id": int(mod_id or 0), "file_id": int(file_id or 0),
            "status": status,
            "reason": plain if status in _PLAIN_ONLY_STATUSES else (str(detail).strip() or plain),
            "retryable": status in _RETRYABLE_STATUSES,
        })
    return {"collection": slug, "revision": revision, "total": int(total),
            "failed_count": len(failed), "failed": failed, "warnings": [],
            "fomod": fomod or {}}


def write_install_report(profile_dir: "Path | None", report: dict) -> "Path | None":
    """Save *report* as ``install_report.json`` in the profile (atomically);
    returns the path, or None if it couldn't be written. A clean install removes
    a stale report from an earlier run."""
    if profile_dir is None or not Path(profile_dir).is_dir():
        return None
    target = Path(profile_dir) / INSTALL_REPORT_NAME
    try:
        if not report.get("failed") and not report.get("warnings"):
            target.unlink(missing_ok=True)
            return None
        write_atomic_text(target, json.dumps(report, indent=2))
        return target
    except OSError:
        return None


# ---------------------------------------------------------------------------
# Cancel cleanup (neutral body of _do_cancel_cleanup; the Tk topbar tail is the
# caller's job).
# ---------------------------------------------------------------------------
def cleanup_cancelled_install(game, profile_dir: "Path | None", *,
                              delete_profile: bool = True,
                              archives: Iterable[str] = (), log_fn=_noop) -> None:
    """Restore any deployed files, optionally delete the collection profile
    dir, and delete *archives*, those the install downloaded, from the cache.

    ``delete_profile`` must be True ONLY when the cancelled install created
    the profile itself (a fresh new-profile install). Continue/append/resume/
    update installs target a pre-existing profile — deleting it would destroy
    the user's mods and settings (GH#278).

    Nothing else in the cache is touched: a mod being downloaded or updated by
    hand meanwhile has its archive there too."""
    if profile_dir is not None and Path(profile_dir).is_dir() and game is not None \
            and getattr(game, "is_configured", lambda: True)():
        # Whatever profile the user was actually on before this install — put it
        # back at the end. Leaving the game with no active profile makes
        # get_effective_mod_staging_path() fall back to the SHARED mods/ folder,
        # which for a profile_specific_mods profile is empty, so every later
        # meta.ini read finds nothing (this is what blanked the modlist's Flags
        # column after a Check Updates).
        caller_profile_dir = getattr(game, "_active_profile_dir", None)
        try:
            game.set_active_profile_dir(Path(profile_dir))
            game.load_paths()
            if hasattr(game, "restore"):
                game.restore()
        except Exception as exc:
            log_fn(f"Cancel: restore failed: {exc}")
        try:
            from Utils.deploy.deploy import restore_root_folder
            root_folder_dir = game.get_effective_root_folder_path()
            game_root = game.get_game_path()
            if root_folder_dir.is_dir() and game_root:
                restore_root_folder(
                    root_folder_dir, game_root,
                    data_deploy_dirs=game.root_restore_protect_dirs()
                    if hasattr(game, "root_restore_protect_dirs") else None,
                )
        except Exception as exc:
            log_fn(f"Cancel: restore_root_folder failed: {exc}")
        try:
            # Only restore a profile that will still exist once this function
            # returns — the collection's own dir is rmtree'd below when
            # delete_profile is set, and pointing the game at a deleted folder
            # would be worse than pointing it at nothing.
            restore_to = caller_profile_dir
            if restore_to is not None and (
                    Path(restore_to) == Path(profile_dir)
                    or not Path(restore_to).is_dir()):
                restore_to = None
            game.set_active_profile_dir(restore_to)
            game.load_paths()
        except Exception:
            pass
    if profile_dir is not None and Path(profile_dir).is_dir():
        if delete_profile:
            try:
                shutil.rmtree(str(profile_dir))
                log_fn(f"Cancel: deleted profile dir {profile_dir}")
            except Exception as exc:
                log_fn(f"Cancel: failed to delete profile dir: {exc}")
        else:
            log_fn(f"Cancel: kept pre-existing profile dir {profile_dir}")
    if archives:
        try:
            from Modhold.modhold_download import (
                delete_archive_and_sidecar as _delete_modhold,
            )
            cache = get_download_cache_dir_for_game(getattr(game, "name", "") or "").resolve()
            removed = 0
            for path in map(Path, archives):
                # (Never one the user keeps elsewhere, such as in ~/Downloads.)
                if not path.is_file() or cache not in path.resolve().parents:
                    continue
                if not _remove_archive(path, "collection install cancelled, "
                                             '"Clear archive after install" on'):
                    log_fn(f"Cancel: kept {path.name} — another install needs it")
                    continue
                if not path.exists():
                    _delete_modhold(path)               # its sidecar
                    removed += 1
            log_fn(f"Cancel: removed {removed} archive(s) this install had downloaded")
        except Exception as exc:
            log_fn(f"Cancel: failed to remove downloaded archives: {exc}")


def verify_download_md5(result, expected_md5: str, redownload=None,
                        log_fn=_noop, label: str = ""):
    """Check a freshly downloaded archive against the collection's md5.

    Returns *result* unchanged when it matches, or when there is nothing to
    check (no md5 in the manifest, a failed result, a cache hit that was already
    matched by md5/sidecar). On a mismatch the bad archive is deleted and, if
    *redownload* is given, fetched once more; a second mismatch (or a failed
    re-download) returns a failed DownloadResult that says so. Without this a
    truncated or corrupted archive installs silently and shows up later as a
    missing file or a broken plugin.
    """
    expected = (expected_md5 or "").strip().lower()
    if (not expected or result is None or not result.success
            or not result.file_path or result.from_cache):
        return result
    if md5_matches(Path(result.file_path), expected):
        return result
    log_fn(f"Collection install: '{label}' downloaded archive failed its md5 check "
           f"({Path(result.file_path).name}) — deleting it"
           + (" and downloading again" if redownload else ""))
    delete_archive_and_sidecar(Path(result.file_path), "collection: failed its md5 check")
    retry = redownload() if redownload is not None else None
    if (retry is not None and retry.success and retry.file_path
            and md5_matches(Path(retry.file_path), expected)):
        log_fn(f"Collection install: '{label}' re-downloaded and verified.")
        return retry
    if retry is not None and retry.success and retry.file_path:
        delete_archive_and_sidecar(Path(retry.file_path), "collection: retry failed its md5 check")
    return DownloadResult(
        success=False, game_domain=result.game_domain, mod_id=result.mod_id,
        file_id=result.file_id, status_code=429,     # 429: a browser fallback would not help
        error="The downloaded file failed its checksum twice (corrupt or truncated "
              "download). Try this mod again later.")


def _load_bg3_modio(stem: str):
    """Load a Games/Baldur's Gate 3/<stem>.py module by file path (the folder
    name has a space, so it isn't importable by dotted path). Cached in
    sys.modules under f"{stem}_bg3" — the same key every other caller of this
    same pattern uses (gui_qt/app.py, create_collection_view.py, …), so this
    shares that cache rather than loading a second copy. Duplicated here
    rather than imported, same reasoning as create_collection_view.py's own
    copy: avoids pulling a Qt-adjacent module into this toolkit-neutral one."""
    mod_name = f"{stem}_bg3"
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return cached
    bg3_dir = Path(__file__).resolve().parent.parent.parent / "Games" / "Baldur's Gate 3"
    spec = importlib.util.spec_from_file_location(mod_name, str(bg3_dir / f"{stem}.py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


_MODIO_BROWSE_RE = re.compile(r"^https?://mod\.io/g/([^/]+)/m/([^/?#]+)", re.I)


def _resolve_modio_browse_url(url: str, game_domain: str, log_fn=_noop) -> str:
    """A "browse"-type off-site source whose URL is a mod.io mod page can
    actually be auto-installed: the real Nexus Collection schema has no
    mod.io source type, so Mosaic's own exporter downgrades a mod.io row to
    "browse" with its page URL (collection_export.py) — but that page's slug
    is enough to resolve the mod through mod.io's own read-only API and fetch
    its live file directly, the same way Quick Update does, instead of
    leaving it for the user to download by hand.

    Returns the file's real, pre-signed binary_url on success, or "" (falls
    back to the normal manual-download path, same as any other browse entry)
    on anything unresolved — no API key configured, network failure, mod not
    found, or a non-BG3 game (mod.io support in this codebase is BG3-only).
    Never raises: a mod.io hiccup here must not break the rest of the
    collection install.
    """
    if game_domain != "baldursgate3":
        return ""
    m = _MODIO_BROWSE_RE.match(url or "")
    if not m:
        return ""
    slug = m.group(2)
    try:
        api_key = _load_bg3_modio("modio_key").load_modio_key()
        if not api_key:
            return ""
        modio_api = _load_bg3_modio("modio_api")
        api = modio_api.ModioAPI(api_key)
        summary = api.get_mod_by_slug(slug)
        if summary is None or not summary.mod_id or not summary.latest_file_id:
            return ""
        file = api.get_file(summary.mod_id, summary.latest_file_id)
        return file.binary_url if file else ""
    except Exception as exc:
        log_fn(f"mod.io off-site resolution failed for '{slug}': {exc}")
        return ""


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------
def run_collection_install(
        *, game, api, downloader, mods: list, download_link_path: str,
        profile_dir: Path, old_profile_dir: "Path | None",
        collection_slug: str, revision_number: "int | None" = None,
        collection_total_size: int = 0,
        collection_schema_cache: "dict | None" = None,
        overwrite_existing: "bool | None" = None,
        skipped_fids: "set[int] | None" = None,
        skipped_mods: "list | None" = None,
        skip_existing: bool = False,
        with_bundled: bool = True,
        update_context: "_cu.UpdatePlan | None" = None,
        manual_mode: bool = False,
        append_card_info: "dict | None" = None,
        callbacks: "CollectionInstallCallbacks | None" = None,
        control: "CollectionInstallControl | None" = None) -> None:
    """Download then install every mod in *mods* in collection-defined order.

    Faithful port of ``CollectionsDialog._run_install`` — see module docstring.
    ``overwrite_existing``: None=new-profile install (the wired v1 path); a bool
    selects the append path (ported but not yet exercised by the Qt caller).
    ``append_card_info``: display fields for the collection (NexusCollection as
    a dict) — on append runs the manifest is recorded to
    ``<profile>/installed_collections/<slug>.json`` (instead of clobbering the
    profile's primary ``collection.json``) so the Collections browser can list
    and cleanly remove appended collections. Written up-front, so a cancelled
    or paused append still leaves the record and Remove cleans up the partial
    install.
    ``update_context``: when set (a collection UPDATE — continue semantics, so
    ``overwrite_existing`` stays None), the mods the plan names are installed
    again even though a copy exists, and the old copies are removed only once
    their replacements are in (see ``Utils.collections.collection_update``).
    The Step-3 modlist write uses the order-preserving
    ``_reconcile_update_modlist`` (snapshot + schema-neighbour insertion, run
    BEFORE Step 3b like Tk) instead of the new-profile write, and the final
    reconciliation is skipped.
    ``manual_mode``: non-premium install (port of Tk ``_run_manual_install``):
    the download producer is replaced by a sequential per-mod prompt
    (``callbacks.on_manual_mod``) + download-folder poll; the user downloads
    each archive in a browser (or picks it / skips via ``control.manual_queue``)
    and the same install consumers take it from there.
    """
    cb = callbacks or CollectionInstallCallbacks()
    ctl = control or CollectionInstallControl()
    log = cb.on_log
    game_domain = (getattr(game, "nexus_game_domain", None)
                   or getattr(game, "game_id", "") or "")

    _slug = collection_slug or ""
    _rev_str = str(int(revision_number)) if revision_number is not None else ""
    _set_status = cb.on_status
    _set_progress = cb.on_progress

    game.set_active_profile_dir(profile_dir)
    game.load_paths()
    modlist_path = profile_dir / "modlist.txt"
    plugins_path = profile_dir / "plugins.txt"
    staging_path = game.get_effective_mod_staging_path()
    installed = 0
    skipped = 0
    total = len(mods)

    _is_append_run = overwrite_existing is not None
    _append_pre_existing: "set[str]" = set()
    if _is_append_run and modlist_path.is_file():
        try:
            _append_pre_existing = {
                e.name.lower() for e in read_modlist(modlist_path)
                if not e.is_separator
            }
        except Exception:
            _append_pre_existing = set()

    # ------------------------------------------------------------------
    # Step 1: fetch/parse collection.json for authoritative order
    # ------------------------------------------------------------------
    collection_schema: dict = {}
    if collection_schema_cache:
        collection_schema = collection_schema_cache
        log("Collection install: reusing cached collection.json")
    if download_link_path and not collection_schema:
        _set_status("Downloading collection manifest…")
        try:
            # Cache-first (reads/keeps <slug>_rev<rev>.7z in the download cache)
            # — the detail view usually cached it already, so a flaky CDN at
            # install time doesn't cost us the manifest.
            from Utils.collections.collection_manifest import load_collection_manifest
            collection_schema = load_collection_manifest(
                api, getattr(game, "name", "") or "", _slug, revision_number,
                download_link_path, log_fn=log)
            log(f"Collection install: parsed collection.json "
                f"({len(collection_schema.get('mods', []))} mod entries, "
                f"{len(collection_schema.get('plugins', []))} plugins)")
        except Exception as exc:
            log(f"Collection install: could not download collection.json: {exc}")
    if not collection_schema and update_context is not None:
        # The saved manifest is the OLD revision's: replacing mods from it would
        # lose their recorded FOMOD choices. Nothing has been touched yet.
        raise RuntimeError("the new revision's manifest could not be downloaded; "
                           "no mod was changed")
    if not collection_schema and not _is_append_run:
        # Last resort (continue/update runs): the profile's saved manifest from
        # the original install. Never on append — that file belongs to the
        # profile's primary collection, not the one being appended.
        _saved = profile_dir / "collection.json"
        if _saved.is_file():
            try:
                collection_schema = json.loads(_saved.read_text(encoding="utf-8"))
                log("Collection install: using the profile's saved collection.json")
            except Exception:
                collection_schema = {}
    if not collection_schema:
        log("WARNING: collection manifest unavailable — install order falls "
            "back to GraphQL and FOMOD/BAIN choices canNOT be auto-applied "
            "(installers will prompt at the end)")

    # Mods the user has their own version of: file the collection asks for -> folder.
    # (Before the profile's manifest is replaced: that tells which these are.)
    _user_versions: "dict[int, str]" = {}
    if update_context is not None:
        _user_versions = update_context.kept
        for _name in _cu.note_kept(Path(staging_path), update_context, _slug):
            log(f"Collection update: couldn't note in '{_name}' that it is kept")
    elif not _is_append_run:
        try:
            _user_versions = user_versions(profile_dir, Path(staging_path), mods, _slug)
        except Exception as exc:
            log(f"Collection install: couldn't check for mods updated by hand: {exc}")

    if _is_append_run:
        # Append: record under installed_collections/ — do NOT clobber the
        # profile's primary collection.json (the update path diffs against it).
        from Utils.collections.installed_collections import record_appended_collection
        record_appended_collection(
            profile_dir, slug=_slug, revision=revision_number,
            card=append_card_info or {}, manifest=collection_schema or {},
            log_fn=log)
    elif collection_schema and update_context is None:
        # (An update saves it once complete: until then the old one still
        # describes the profile, and the next update run compares against it.)
        _save_profile_manifest(profile_dir, collection_schema, log)

    # Every read-only lookup derived from collection.json, built once and
    # then shared unsynchronised across the download/install workers.
    idx = _build_schema_index(collection_schema)
    _extra_meta: "dict[int, object]" = {}
    _extra_meta_ready = threading.Event()

    threading.Thread(target=_fetch_extra_meta, daemon=True,
                     args=(api, game_domain, idx, _extra_meta,
                           _extra_meta_ready, log),
                     name="col-extra-meta").start()

    ordered_mods = sorted(mods, key=lambda m: _schema_sort_key(idx, m))

    # ------------------------------------------------------------------
    # Step 2 pre-scan staging for already-installed mods
    # ------------------------------------------------------------------
    already_installed_by_ids: dict[tuple[int, int], str] = {}
    already_installed_by_fid: dict[int, str] = {}
    staging_lower_map: dict[str, str] = {}
    # folder name (lower) -> file_id recorded in its meta.ini (0 if none). Used to
    # guard name-fallback removal of unticked optionals: a folder that carries a
    # DIFFERENT mod's file_id must never be removed just because its name matches
    # the cleaned-up title of a skipped optional (e.g. "X - AE" cleans to "X").
    staging_folder_fid: dict[str, int] = {}

    _profile_mod_names: set[str] = set()
    if modlist_path.is_file():
        try:
            for entry in read_modlist(modlist_path):
                _profile_mod_names.add(entry.name.lower())
        except Exception:
            pass

    # An update installs these again: their folders don't count as installed.
    _stale: "set[str]" = set(update_context.folders) if update_context else set()

    if staging_path.exists():
        for mod_dir in staging_path.iterdir():
            if not mod_dir.is_dir() or mod_dir.name in _stale:
                continue
            if mod_dir.name.lower() in _profile_mod_names:
                staging_lower_map[mod_dir.name.lower()] = mod_dir.name
            meta_ini = mod_dir / "meta.ini"
            if not meta_ini.is_file():
                continue
            try:
                _parser = _cp.ConfigParser(strict=False, interpolation=None)
                _read_ini(_parser, str(meta_ini))
                fid_str = _parser.get("General", "fileid", fallback="").strip()
                mid_str = _parser.get("General", "modid", fallback="").strip()
                if fid_str and fid_str != "0":
                    if skip_existing and mod_dir.name.lower() not in _profile_mod_names:
                        continue
                    _fid = int(fid_str)
                    _mid = int(mid_str) if mid_str.isdigit() else 0
                    staging_folder_fid[mod_dir.name.lower()] = _fid
                    if _mid > 0:
                        already_installed_by_ids[(_mid, _fid)] = mod_dir.name
                    else:
                        already_installed_by_fid[_fid] = mod_dir.name
            except Exception:
                pass

    # Remove staging folders for unticked optional mods
    if skipped_fids and skipped_mods:
        _removed_folders: list[str] = []
        for mod in skipped_mods:
            if not mod.file_id or mod.file_id not in skipped_fids:
                continue
            # Exact (mod_id, file_id) / file_id match is always safe.
            folder_name = _match_existing(
                idx, already_installed_by_ids, already_installed_by_fid, mod)
            if not folder_name:
                # Name fallback: only for legacy installs with no id match. A
                # cleaned title ("HSMarkarth - The Warrens - AE" → "HSMarkarth -
                # The Warrens") can collide with a DIFFERENT mod's folder, so
                # never remove a folder that carries another mod's file_id —
                # removing an optional must never take out another mod.
                for candidate in _name_candidates(idx, mod):
                    key = candidate.lower()
                    if key not in staging_lower_map:
                        continue
                    cand_folder = staging_lower_map[key]
                    _cand_fid = staging_folder_fid.get(cand_folder.lower(), 0)
                    if _cand_fid and _cand_fid != mod.file_id:
                        log(f"Collection install: NOT removing '{cand_folder}' as "
                            f"the unticked optional '{mod.mod_name}' "
                            f"(file_id={mod.file_id}) — folder belongs to "
                            f"file_id={_cand_fid}")
                        continue
                    folder_name = cand_folder
                    break
            if folder_name and _cu.is_users_own(Path(staging_path) / folder_name):
                log(f"Collection install: NOT removing '{folder_name}' as the unticked "
                    f"optional '{mod.mod_name}': it is your own mod")
                folder_name = ""
            if folder_name:
                skip_dir = staging_path / folder_name
                if skip_dir.is_dir():
                    log(f"Collection install: removing unticked optional mod "
                        f"'{folder_name}' (file_id={mod.file_id})")
                    try:
                        _shutil_skip.rmtree(skip_dir)
                        _removed_folders.append(folder_name)
                    except Exception as exc:
                        log(f"Collection install: failed to remove '{folder_name}': {exc}")
        if _removed_folders and modlist_path.is_file():
            try:
                _removed_set = set(_removed_folders)
                entries = [e for e in read_modlist(modlist_path)
                           if e.name not in _removed_set]
                write_modlist(modlist_path, entries)
            except Exception:
                pass

    install_order: list[tuple[int, str]] = []
    to_download: list = []

    # Per-mod outcome tracker for the end-of-install verification summary. Maps
    # file_id -> {name, status, detail}. Every mod that should end up staged is
    # recorded so we can loudly report any that silently fell out of the pipeline
    # (the "N mods missing" bug). status ∈ existing/queued/installed/deferred/
    # download_failed/stage_empty/error/no_file_id.
    state = _PipelineState()

    def _record_outcome(mod, status, detail=""):
        fid = getattr(mod, "file_id", 0) or 0
        state.mod_outcomes[fid] = {"name": getattr(mod, "mod_name", "") or "",
                              "mod_id": getattr(mod, "mod_id", 0) or 0,
                              "status": status, "detail": detail}

    # Bundle-source entries ship inside the collection archive and have no Nexus
    # file ID — Step 2c installs + counts them (or, for local .mosaic imports,
    # the post-install bundle extraction does). Counting them "skipped" here
    # reported perfectly-installed bundled mods as skipped in the final summary.
    _schema_bundle_names = {
        (m.get("name") or "").strip().lower() for m in idx.mods
        if ((m.get("source") or {}).get("type") or "").lower() == "bundle"
        or (m.get("source") or {}).get("bundle") is True}

    # Classify: already-installed (skip) vs needs downloading
    # (A user's own version never counts as a collection mod by its name alone.)
    _own_folders = _users_folders(Path(staging_path), _user_versions, _stale)
    _by_name = {low: name for low, name in staging_lower_map.items()
                if name not in _own_folders}
    for mod in ordered_mods:
        if not mod.file_id:
            if (getattr(mod, "source_type", "") == "bundle"
                    or (mod.mod_name or "").strip().lower() in _schema_bundle_names):
                _record_outcome(mod, "bundled")
                continue
            log(f"Collection install: skipping '{mod.mod_name}' — no file ID")
            _record_outcome(mod, "no_file_id")
            skipped += 1
            continue
        existing_folder: str = _user_versions.get(mod.file_id, "")
        if existing_folder and (Path(staging_path) / existing_folder).is_dir():
            log(f"Collection install: keeping your own version of '{mod.mod_name}' "
                f"('{existing_folder}') instead of the collection's "
                f"(file_id={mod.file_id})")
        else:
            existing_folder = _resolve_existing_folder(
                idx, mod, already_installed_by_ids, already_installed_by_fid,
                _by_name, staging_folder_fid)
            if existing_folder:
                log(f"Collection install: '{mod.mod_name}' already installed as "
                    f"'{existing_folder}' — skipping")
        if existing_folder:
            _record_outcome(mod, "existing", existing_folder)
            if not skip_existing:
                install_order.append((_schema_sort_key(idx, mod), existing_folder))
            installed += 1
        else:
            _record_outcome(mod, "queued")
            to_download.append(mod)

    _keep_off_users_mods(idx, to_download, Path(staging_path), _own_folders, log)

    # Mods classified as already-present/skipped BEFORE the pipeline. Status
    # and progress always count the whole collection — "Downloaded X/546" —
    # never just the to-download subset (Tk parity: _pre_done + count / total).
    _pre_done = installed + skipped

    _plugins_before: "tuple[list, list] | None" = None
    if update_context is not None:
        if _stale:
            # Before anything is replaced: a deployed file is recognised as the
            # mod's by comparing it with the copy in staging.
            from Utils.mods.mod_remove import undeploy_mods
            undeploy_mods(game, profile_dir,
                          _cu.with_companions(staging_path, sorted(_stale)), log_fn=log)
        _plugins_before = _read_plugin_lists(game, profile_dir)

    # ------------------------------------------------------------------
    # Step 2 pipeline: download + install concurrently (producer/consumer).
    # ------------------------------------------------------------------
    _col_cfg = load_collection_settings()
    _DL_WORKERS = _col_cfg["max_concurrent"]
    _INSTALL_WORKERS = _col_cfg.get("max_extract_workers", 4)
    # Archive-clear settings, read ONCE — _maybe_delete_archive used to re-parse
    # the settings INI per mod while holding state.install_lock, serialising the
    # install consumers on file I/O for nothing (settings don't change mid-run).
    _col_force_clear_cfg = bool(_col_cfg.get("clear_archive_after_install", False))
    _clear_after_install_cfg = load_clear_archive_after_install()
    _keep_fomod_archives_cfg = load_keep_fomod_archives()

    def _scan_dirs(include_all: bool = False) -> "list[Path]":
        """Folders checked for an already-downloaded archive: game cache dirs,
        #plus (when the premium check_download_locations setting allows it, or
        #always in manual mode) the system Downloads dir + extra locations."""
        dirs: list[Path] = list(list_all_cache_dirs(getattr(game, "name", "") or ""))
        seen: set = {p.resolve() for p in dirs}
        if include_all or _col_cfg.get("check_download_locations", True):
            if not is_default_downloads_disabled():
                _sys_dl = _get_downloads_dir()
                if _sys_dl.resolve() not in seen and _sys_dl.is_dir():
                    dirs.append(_sys_dl)
                    seen.add(_sys_dl.resolve())
            for _xl in load_extra_download_locations():
                _xp = Path(_xl).expanduser().resolve()
                if _xp not in seen and Path(_xl).is_dir():
                    dirs.append(Path(_xl).expanduser())
                    seen.add(_xp)
        return dirs
    # Decouple downloads from installs: size the hand-off queue so all download
    # workers can deposit a finished archive without blocking even when every
    # install worker is busy extracting. Downloaded archives live on disk; queue
    # items are cheap (mod, result) tuples, and _mem_budget still caps concurrent
    # extraction — so a generous queue lets the 8 download slots stay saturated
    # (matching Tk's observed behaviour) instead of stalling in bursts. Was
    # max(_INSTALL_WORKERS + 1, 5), which blocked producers once installs (slow
    # per-archive 7z spawns for many tiny mods) fell behind.
    _PIPELINE_QUEUE_SIZE = max(_DL_WORKERS + _INSTALL_WORKERS + 8, 32)
    _DONE_SENTINEL = None
    _COL_TIMING = bool(_os_col.environ.get("MM_COL_TIMING"))

    _dl_total = len(to_download)

    _to_download_fids = {getattr(m, "file_id", None) for m in to_download}
    state.total_bytes = sum(getattr(m, "size_bytes", 0) or 0 for m in ordered_mods)
    # The real collection size (installed/uncompressed = totalSize + assetsSizeBytes,
    # from get_collection_detail) is what the detail header shows and what the user
    # expects to see. The download bar tracks compressed archive bytes (state.total_bytes),
    # which is much smaller, so surface the true size separately for the label.
    if collection_total_size > 0:
        cb.on_display_total(int(collection_total_size))
    state.dl_bytes_done = sum(
        getattr(m, "size_bytes", 0) or 0 for m in ordered_mods
        if getattr(m, "file_id", None) not in _to_download_fids)

    # Aggregate-download speed state (replaces the Tk after()-timer poll).
    import time as _time_mod
    state.agg_state = {"prev_bytes": 0, "prev_time": _time_mod.monotonic(),
                       "speed": 0.0, "last_emit": 0.0}
    # Progress-emit throttle: NexusDownloader calls progress_cb per read (~every
    # few KB). Emitting a Signal per chunk (×N concurrent downloads) floods the Qt
    # event loop and the X server's shared-memory backing store → the desktop can
    # freeze (xcb_shm_create_segment failures). Cap emissions to ~10/sec each, as
    # the Tk version did via a 200ms after()-timer poll.
    _EMIT_INTERVAL = 0.1

    _col_cancel = ctl.cancel
    _col_pause = ctl.pause
    _col_stop = ctl.stop
    _dl_finished = threading.Event()

    _mem_budget = ExtractionMemoryBudget(max_workers=_INSTALL_WORKERS)
    state.install_results.update(already_installed_by_fid)
    state.install_results.update(
        {fid: folder for (_mid, fid), folder in already_installed_by_ids.items()})

    # Priority hand-off queue: when several downloaded archives are waiting, the
    # install consumers always take the SMALLEST first so one big archive can't
    # back up a pile of quick installs behind it. Items are
    # ``(priority, seq, payload)``; priority = archive size in bytes (smallest
    # first), seq is a monotonic tiebreaker so the payload tuples are never
    # compared. DONE sentinels use +inf priority so they sort AFTER all real
    # work — a consumer never exits while a smaller item is still queued.
    _install_queue: _queue.PriorityQueue = _queue.PriorityQueue(
        maxsize=_PIPELINE_QUEUE_SIZE)
    _iq_seq = _itertools.count()

    def _iq_next_seq() -> int:
        with state.iq_seq_lock:
            return next(_iq_seq)

    def _enqueue_install(mod, result, domain) -> None:
        """Put a downloaded (mod, result, domain) onto the priority install queue,
        keyed on archive size (smallest installs first)."""
        size = 0
        try:
            if result is not None and getattr(result, "file_path", None):
                size = Path(result.file_path).stat().st_size
        except OSError:
            size = 0
        if not size:
            size = getattr(mod, "size_bytes", 0) or 0
        _install_queue.put((size, _iq_next_seq(), (mod, result, domain)))

    def _enqueue_done() -> None:
        """Put a DONE sentinel that sorts after every real item (+inf priority)."""
        _install_queue.put((float("inf"), _iq_next_seq(), _DONE_SENTINEL))

    def _agg_push(force: bool = False):
        now = _time_mod.monotonic()
        # Throttle emissions to ~10/sec (speed is still averaged over 0.5s).
        if not force and now - state.agg_state["last_emit"] < _EMIT_INTERVAL:
            return
        state.agg_state["last_emit"] = now
        with state.dl_lock:
            agg = state.dl_bytes_done
            total = state.total_bytes
            dl_done = state.dl_done
            cache_hit_done = state.cache_hit_done
        dt = now - state.agg_state["prev_time"]
        if dt >= 0.5:
            state.agg_state["speed"] = (agg - state.agg_state["prev_bytes"]) / dt
            state.agg_state["prev_bytes"] = agg
            state.agg_state["prev_time"] = now
        cb.on_agg_download(agg, total, state.agg_state["speed"] / (1024 * 1024))
        cb.on_cache_progress(cache_hit_done, dl_done)

    # ---- download producer -------------------------------------------
    def _download_one(mod):
        # Cross-domain entries (e.g. a "site" utility or another game's mod) are
        # only identified by the manifest's per-file domainName; asking Nexus
        # for them under the collection's own game 404s as "No Mod Found".
        mod_domain = _manual_domain(idx, game_domain, mod)
        # Expected archive size for cache validation / partial-download detection.
        # The GraphQL mod list omits size_bytes for cross-domain entries (e.g. a
        # Skyrim SE mod referenced by an imported/Enderal collection), so fall
        # back to the manifest's source.fileSize like the manual path does. Without
        # this, expected_size_bytes=0 disables the 95%-truncation check and a
        # partially-downloaded archive gets extracted (and fails) instead of being
        # redownloaded.
        _exp_size = (idx.file_id_to_size.get(mod.file_id, 0)
                     or getattr(mod, "size_bytes", 0) or 0)
        if _col_stop.is_set():
            with state.dl_lock:
                state.dl_done += 1
            _enqueue_install(mod, None, mod_domain)
            return

        def _progress_cb(cur, tot, _fid=mod.file_id, _mod=mod):
            with state.dl_lock:
                prev = state.per_mod_prev.get(_fid, 0)
                delta = max(cur - prev, 0)
                state.per_mod_prev[_fid] = cur
                state.dl_bytes_done += delta
                is_first = prev == 0 and cur > 0
                # A mod's declared size is often unknown (0) or an estimate; the
                # real content-length (`tot`) or bytes seen so far may exceed it.
                # Grow the aggregate denominator so the download bar stays within
                # 0–100% instead of pegging early / overshooting.
                _declared = getattr(_mod, "size_bytes", 0) or 0
                _real = max(tot if tot and tot > 0 else 0, cur)
                if _real > _declared:
                    state.total_bytes += _real - _declared
                    _mod.size_bytes = _real
            if is_first:
                cb.on_dl_mod_start(_fid, _mod.mod_name or _mod.file_name or "",
                                   getattr(_mod, "size_bytes", 0) or 0)
            # Throttle per-mod bar updates to ~10/sec per file (always emit the
            # final 100% so the bar never sticks short).
            _now = _time_mod.monotonic()
            _complete = tot > 0 and cur >= tot
            if is_first or _complete or _now - state.dl_last_emit.get(_fid, 0.0) >= _EMIT_INTERVAL:
                state.dl_last_emit[_fid] = _now
                cb.on_dl_mod_update(_fid, cur, tot)
            _agg_push(force=is_first)

        result = None
        effective_domain = mod_domain

        # Check system downloads + custom locations before downloading.
        for _ext_dir in _scan_dirs():
            _ext_found, _ext_complete = _find_cached_archive(
                _ext_dir, mod.file_name or mod.mod_name or "",
                _exp_size, mod.mod_id, mod.file_id,
                expected_md5=(idx.file_id_to_md5.get(mod.file_id, "")
                              or (getattr(mod, "md5", "") or "").strip().lower()))
            if _ext_found and _ext_complete:
                log(f"Collection install: '{mod.mod_name}' found in {_ext_dir} — "
                    "using local copy, skipping download")
                result = DownloadResult(
                    success=True, file_path=_ext_found, file_name=_ext_found.name,
                    bytes_downloaded=_ext_found.stat().st_size, game_domain=mod_domain,
                    mod_id=mod.mod_id, file_id=mod.file_id, from_cache=True)
                with state.install_lock:
                    state.external_archive_paths.add(str(_ext_found))
                break

        try:
            if result is None:
                result = download_with_retry(
                    lambda: downloader.download_file(
                        game_domain=mod_domain, mod_id=mod.mod_id, file_id=mod.file_id,
                        progress_cb=_progress_cb, cancel=_col_stop,
                        known_file_name=mod.file_name or "",
                        expected_size_bytes=_exp_size,
                        dest_dir=get_download_cache_dir_for_game(getattr(game, "name", "") or "")),
                    _col_stop, log, mod.mod_name or mod.file_name or "")
        except Exception as exc:
            import traceback as _tb
            log(f"Collection install: download exception for '{mod.mod_name}' "
                f"(mod_id={mod.mod_id}, file_id={mod.file_id}): {exc}\n{_tb.format_exc()}")

        # The download API can refuse a file it considers not currently
        # API-distributable (archived/old-version — collections routinely pin
        # exactly these) even though the plain website still serves it. Fall
        # back to the same browser + Downloads-folder watch used elsewhere
        # (Change Version, the Nexus browser tab) — this only blocks the one
        # download-worker thread handling this mod, not the whole batch.
        if (result is not None and not result.success
                and not _col_stop.is_set()
                and should_fallback_to_browser(result)
                and is_mod_removed(result, api, mod_domain, mod.mod_id)):
            result.mod_removed = True
            result.error = (f"removed from Nexus — mod {mod.mod_id} no longer "
                            "exists, so the collection references a file that "
                            "can't be downloaded")
            log(f"Collection install: '{mod.mod_name}' (mod {mod.mod_id}) has "
                "been removed from Nexus — skipping the browser download. The "
                "collection needs updating by its author.")
        elif (result is not None and not result.success
                and not _col_stop.is_set()
                and should_fallback_to_browser(result)):
            log(f"Collection install: '{mod.mod_name}' file appears "
                f"archived/unavailable via the download API — opening "
                f"browser for a manual download (up to 15 min)…")

            class _FileStub:
                pass
            _stub = _FileStub()
            _stub.file_id = mod.file_id
            _stub.file_name = mod.file_name or ""
            _stub.name = mod.mod_name or ""
            _stub.size_in_bytes = _exp_size
            _stub.size_kb = 0

            _mf_event = threading.Event()
            _mf_found: dict = {}

            def _mf_archive(path, _meta, _file):
                # Meta is discarded — the collection installer builds its own
                # meta from the schema/manifest (_build_prebuilt_meta),
                # independent of how the archive was obtained.
                _mf_found["path"] = path
                _mf_event.set()

            def _mf_timeout():
                _mf_event.set()

            watcher, _already = start_manual_install(
                api=None, game_domain=mod_domain, mod_id=mod.mod_id,
                files=[_stub], open_url_fn=_open_browser_url, log_fn=log,
                log_label=mod.mod_name or mod.file_name or "",
                on_archive=_mf_archive, on_progress=_progress_cb,
                on_timeout=_mf_timeout)
            while not _mf_event.wait(timeout=1.0):
                if _col_stop.is_set():
                    watcher.stop()
                    break
            _found_path = _mf_found.get("path")
            if _found_path is not None:
                try:
                    _found_size = Path(_found_path).stat().st_size
                except OSError:
                    _found_size = 0
                result = DownloadResult(
                    success=True, file_path=Path(_found_path),
                    file_name=Path(_found_path).name,
                    bytes_downloaded=_found_size, game_domain=mod_domain,
                    mod_id=mod.mod_id, file_id=mod.file_id)
                log(f"Collection install: '{mod.mod_name}' — manual browser "
                    f"download completed, continuing install.")

        # A freshly downloaded archive must match the collection's md5 (cache
        # hits were matched by sidecar/md5 already). One re-download on mismatch.
        result = verify_download_md5(
            result,
            (idx.file_id_to_md5.get(mod.file_id, "")
             or (getattr(mod, "md5", "") or "")),
            redownload=lambda: downloader.download_file(
                game_domain=mod_domain, mod_id=mod.mod_id, file_id=mod.file_id,
                progress_cb=_progress_cb, cancel=_col_stop,
                known_file_name=mod.file_name or "", expected_size_bytes=_exp_size,
                dest_dir=get_download_cache_dir_for_game(getattr(game, "name", "") or "")),
            log_fn=log, label=mod.mod_name or mod.file_name or "")

        mod_size = getattr(mod, "size_bytes", 0) or 0
        if mod_size > 0 and state.per_mod_prev.get(mod.file_id, 0) == 0:
            _progress_cb(mod_size, mod_size)

        with state.dl_lock:
            state.dl_done += 1
            if result and result.from_cache:
                state.cache_hit_done += 1
            state.dl_results[mod.file_id] = (result, effective_domain)
            done = state.dl_done
        with state.install_lock:
            if result and result.success and result.file_path:
                _akey = str(result.file_path)
                state.archive_use_count[_akey] = state.archive_use_count.get(_akey, 0) + 1
                if not result.from_cache:
                    ctl.own_archives.add(_akey)
            _inst_done = state.install_counters["done"]
        _set_status(f"Downloaded {_pre_done + done}/{total}, "
                    f"installed {_pre_done + _inst_done}/{total}…")
        cb.on_dl_mod_finish(mod.file_id)
        if result and result.success and result.file_path:
            cb.on_extract_queue(mod.file_id, mod.mod_name or mod.file_name or "")
        # The install queue is bounded; if it ever fills (installs falling far
        # behind downloads) this put() blocks the download worker so it can't
        # start the next download. The queue is now sized generously so that
        # shouldn't happen, but MM_COL_TIMING=1 logs any block >0.05s to confirm.
        if _COL_TIMING:
            _t_put = _time_mod.monotonic()
            _enqueue_install(mod, result, effective_domain)
            _blocked = _time_mod.monotonic() - _t_put
            if _blocked > 0.05:
                log(f"[timing] download worker blocked {_blocked:.2f}s on install "
                    f"queue for '{mod.mod_name}' (queue full — install is the "
                    f"bottleneck)")
        else:
            _enqueue_install(mod, result, effective_domain)

    # ---- install consumer --------------------------------------------
    def _install_one(mod, result, effective_domain):
        if _col_stop.is_set():
            with state.install_lock:
                state.install_counters["skipped"] += 1
                state.install_counters["done"] += 1
            cb.on_extract_remove(mod.file_id)
            return
        if result is None or not result.success or not result.file_path:
            if result is None:
                _reason = "no result (exception during download)"
            elif not result.success:
                _reason = (result.error or "unknown error").strip() or "unknown error"
                if not result.file_path:
                    _reason += " (no file_path)"
            else:
                _reason = "success but no file_path"
            log(f"Collection install: download failed for '{mod.mod_name}' "
                f"(mod_id={mod.mod_id}, file_id={mod.file_id}): {_reason}")
            with state.install_lock:
                _record_outcome(
                    mod, "mod_removed" if getattr(result, "mod_removed", False)
                    else "download_failed", _reason)
                state.install_counters["skipped"] += 1
                state.install_counters["done"] += 1
            cb.on_extract_remove(mod.file_id)
            return

        archive_path = str(result.file_path)
        auto_fomod = idx.fomod_by_file_id.get(mod.file_id)
        auto_choices = idx.fomod_raw_by_file_id.get(mod.file_id)
        auto_bain = idx.bain_by_file_id.get(mod.file_id)
        # Only consulted when the author recorded no replayable choices — see
        # CollectionSchemaIndex.file_id_to_hashes.
        auto_hashes = idx.file_id_to_hashes.get(mod.file_id)
        _pmeta = _build_prebuilt_meta(idx, _slug, mod, effective_domain, _rev_str)
        _preferred = _preferred_name(idx, mod)

        _extract_est = get_uncompressed_size(archive_path)
        _mem_budget.acquire(_extract_est)
        _fomod_flag = {"value": False}

        def _capture_fomod(is_fomod=False, fomod_outcome=""):
            _fomod_flag["value"] = is_fomod
            if fomod_outcome:
                with state.install_lock:
                    state.fomod_outcomes[_preferred or (mod.mod_name or "")] = \
                        fomod_outcome

        cb.on_extract_add(mod.file_id, _preferred or (mod.mod_name or mod.file_name or ""))
        try:
            folder_name = install_collection_archive(
                archive_path, game, profile_dir, log_fn=log,
                progress_fn=lambda d, t, p=None, _f=mod.file_id:
                    cb.on_extract_update(_f, int(d), int(t)),
                fomod_auto_selections=auto_fomod, bain_auto_selections=auto_bain,
                fomod_auto_hashes=auto_hashes, fomod_auto_choices=auto_choices,
                # Unattended: a FOMOD the manifest records nothing for has no
                # author intent to follow, so install what the FOMOD itself
                # defaults to instead of stopping the whole collection on a
                # wizard. The end-of-install summary names every mod that took
                # this path so they can be reviewed.
                fomod_no_choice_action="defaults",
                prebuilt_meta=_pmeta, preferred_name=_preferred,
                skip_index_update=True, overwrite_existing=overwrite_existing,
                # Always True here, not (auto_fomod is None): this caller always
                # supports deferring to the second pass, and install_collection_
                # archive itself now also defers an author-scripted FOMOD (auto_fomod
                # given) whose steps depend on a sibling mod's plugin file
                # (fomod_has_cross_mod_dependency) — gating this on auto_fomod being
                # None would suppress that check for every FOMOD that HAS recorded
                # choices, i.e. exactly the case it exists to catch.
                defer_interactive_fomod=True,
                defer_interactive_bain=(auto_bain is None),
                resolve_fomod=cb.resolve_fomod, resolve_bain=cb.resolve_bain,
                on_installed=_capture_fomod, cancel=_col_stop,
                # Live count, not the configured ceiling — divides CPU threads
                # only as hard as the pipeline is ACTUALLY saturated right now,
                # instead of always assuming worst-case peak concurrency.
                concurrent_workers=_mem_budget.active_count())
        finally:
            _mem_budget.release(_extract_est)
            cb.on_extract_remove(mod.file_id)
        _installed_was_fomod = _fomod_flag["value"]

        if folder_name == FOMOD_DEFERRED:
            with state.install_lock:
                state.fomod_deferred.append((mod, result, effective_domain))
                _record_outcome(mod, "deferred", "fomod")
                state.install_counters["done"] += 1
            return
        if folder_name == BAIN_DEFERRED:
            with state.install_lock:
                state.bain_deferred.append((mod, result, effective_domain))
                _record_outcome(mod, "deferred", "bain")
                state.install_counters["done"] += 1
            return

        # Paused/cancelled mid-extraction: the temp files are already removed by
        # prepare_archive; KEEP the downloaded archive so resume can reuse it, and
        # skip the "produced NO staged files — dropped" warning (that's for a real
        # structural failure, not a user pause).
        if not folder_name and _col_stop.is_set():
            with state.install_lock:
                _record_outcome(mod, "cancelled", "paused mid-extraction")
                state.install_counters["skipped"] += 1
                state.install_counters["done"] += 1
            return

        with state.install_lock:
            if folder_name:
                state.install_results[mod.file_id] = folder_name
                _record_outcome(mod, "installed", folder_name)
                state.install_counters["installed"] += 1
            else:
                # install_collection_archive returned falsy — the mod extracted
                # but nothing was staged (structure not recognised / all files
                # filtered out). This is the silent-drop path behind "N mods
                # missing"; log it prominently for the end-of-install summary.
                log(f"Collection install: '{mod.mod_name}' produced NO staged "
                    f"files (mod_id={mod.mod_id}, file_id={mod.file_id}, "
                    f"archive={Path(archive_path).name}) — dropped.")
                _record_outcome(mod, "stage_empty",
                                f"archive={Path(archive_path).name}")
                state.install_counters["skipped"] += 1
            state.install_counters["done"] += 1
            done_so_far = state.install_counters["done"]
            _maybe_delete_archive(archive_path, _installed_was_fomod)

        with state.dl_lock:
            dl_done_now = state.dl_done
        _set_status(f"Downloaded {_pre_done + dl_done_now}/{total}, "
                    f"installed {_pre_done + done_so_far}/{total}…")
        _set_progress((_pre_done + done_so_far) / total if total else 1.0)
        if mod.file_id and folder_name:
            cb.on_row_installed(mod.file_id)

    def _maybe_delete_archive(archive_path: str, was_fomod: bool) -> None:
        """Decrement archive use-count; delete at zero honoring settings. Caller
        must hold state.install_lock."""
        if archive_path not in state.archive_use_count:
            return
        state.archive_use_count[archive_path] -= 1
        _keep_for_fomod = (not _col_force_clear_cfg and was_fomod
                           and _keep_fomod_archives_cfg)
        _should_clear = _col_force_clear_cfg or (
            _clear_after_install_cfg and not _keep_for_fomod)
        if manual_mode:
            # Tk manual parity: always delete after a successful install unless
            # it was a FOMOD and the user keeps FOMOD archives (the user just
            # downloaded it by hand — leaving it behind clutters ~/Downloads).
            _should_clear = not (was_fomod and _keep_fomod_archives_cfg)
        if (state.archive_use_count[archive_path] == 0 and _should_clear
                and archive_path not in state.external_archive_paths):
            try:
                _remove_archive(Path(archive_path),
                                "collection: installed, archive no longer needed")
            except Exception as _del_exc:
                log(f"Collection install: could not remove archive '{archive_path}': {_del_exc}")

    def _install_consumer():
        while True:
            _prio, _seq, payload = _install_queue.get()
            if payload is _DONE_SENTINEL:
                _install_queue.task_done()
                break
            mod, result, effective_domain = payload
            try:
                _install_one(mod, result, effective_domain)
            except Exception as exc:
                import traceback as _tbx
                log(f"Collection install: unexpected error installing "
                    f"'{mod.mod_name}' (mod_id={getattr(mod,'mod_id',0)}, "
                    f"file_id={getattr(mod,'file_id',0)}): {exc}\n{_tbx.format_exc()}")
                with state.install_lock:
                    _record_outcome(mod, "error", str(exc))
                    state.install_counters["skipped"] += 1
                    state.install_counters["done"] += 1
            finally:
                _install_queue.task_done()

    def _write_preliminary_plugins_txt(label: str) -> None:
        try:
            import os as _os
            # The game's own list, not a hardcoded one (BG3 and friends differ).
            _plugin_exts = tuple(
                e.lower() for e in (getattr(game, "plugin_extensions", None) or ())
            ) or (".esm", ".esl", ".esp")
            _strip = set(getattr(game, "mod_folder_strip_prefixes", None) or ())
            _strip |= set(getattr(game, "mod_folder_strip_prefixes_post", None) or ())
            _pre_plugins: list = []
            _seen_plugins: set = set()
            _skipped_nested = 0
            _pre_staging = game.get_effective_mod_staging_path()
            with state.install_lock:
                _pre_results = dict(state.install_results)
            for _fid, _fname in _pre_results.items():
                _mod_dir = _pre_staging / _fname
                if not _mod_dir.is_dir():
                    continue
                for _root, _dirs, _files in _os.walk(str(_mod_dir)):
                    for _fn in _files:
                        if not _fn.lower().endswith(_plugin_exts):
                            continue
                        # Only plugins that actually land in the data dir's top
                        # level — a subfolder copy never loads, so listing it
                        # here is a phantom entry the panel can never clear.
                        _rel = _os.path.relpath(_os.path.join(_root, _fn),
                                                str(_mod_dir))
                        if not deploys_at_data_root(_rel, _strip):
                            _skipped_nested += 1
                            continue
                        _pname_low = _fn.lower()
                        if _pname_low not in _seen_plugins:
                            _seen_plugins.add(_pname_low)
                            _pre_plugins.append(PluginEntry(name=_fn, enabled=True))
            if _pre_plugins:
                _star_pre = getattr(game, "plugins_use_star_prefix", True)
                write_plugins(profile_dir / "plugins.txt", _pre_plugins, star_prefix=_star_pre)
                write_loadorder(profile_dir / "loadorder.txt", _pre_plugins)
                log(f"Collection install: wrote preliminary plugins.txt "
                    f"({len(_pre_plugins)} plugin(s)) — {label}."
                    + (f" Skipped {_skipped_nested} plugin(s) in mod subfolders "
                       f"(they deploy below the data root and never load)."
                       if _skipped_nested else ""))
        except Exception as _pre_exc:
            log(f"Collection install: preliminary plugins.txt skipped — {_pre_exc}")

    # ---- manual (non-premium) producer --------------------------------
    # Port of Tk _run_manual_install's sequential prompt+poll loop; the
    # install side is the shared consumer pipeline above.
    def _wait_for_manual_file(mod) -> "Path | None":
        """Poll download folders until the mod's archive appears, or the user
        picks a file / skips (optional mods only) / pauses / cancels."""
        scan_dirs = _scan_dirs(include_all=True)
        _eff_mod_id = idx.file_id_to_mod_id.get(mod.file_id, 0) or mod.mod_id
        _exp_size = (idx.file_id_to_size.get(mod.file_id, 0)
                     or getattr(mod, "size_bytes", 0) or 0)
        _exp_md5 = (idx.file_id_to_md5.get(mod.file_id, "")
                    or (getattr(mod, "md5", "") or "").strip().lower())
        while not _col_stop.is_set():
            try:
                item = ctl.manual_queue.get_nowait()
                if item is None:
                    if getattr(mod, "optional", False):
                        return None  # skip
                else:
                    p = Path(item)
                    if p.is_file():
                        return p
            except _queue.Empty:
                pass
            for folder in scan_dirs:
                if not folder.is_dir():
                    continue
                found, is_complete = _find_cached_archive(
                    folder, mod.file_name or mod.mod_name or "",
                    _exp_size, _eff_mod_id, mod.file_id,
                    expected_md5=_exp_md5)
                if found and is_complete:
                    return found
            _col_stop.wait(2.0)
        return None  # paused / cancelled

    def _manual_produce(mods_seq: list) -> None:
        _current_phase: "int | None" = None
        for i, mod in enumerate(mods_seq):
            mod_domain = _manual_domain(idx, game_domain, mod)
            if _col_stop.is_set():
                with state.dl_lock:
                    state.dl_done += 1
                _enqueue_install(mod, None, mod_domain)
                continue

            _this_phase = idx.file_id_to_phase.get(mod.file_id, 0)
            if _current_phase is not None and _this_phase != _current_phase:
                # All earlier-phase installs must land before a later-phase
                # FOMOD reads plugins.txt (Tk _write_phase_plugins_txt parity).
                _install_queue.join()
                _write_preliminary_plugins_txt(
                    f"phase {_current_phase} → {_this_phase}")
            _current_phase = _this_phase

            cb.on_manual_mod({
                "idx": _pre_done + i + 1,
                "total": total,
                "n_manual": len(mods_seq),
                "installed_base": installed,
                "name": mod.mod_name or f"Mod {mod.mod_id}",
                "size": (idx.file_id_to_size.get(mod.file_id, 0)
                         or getattr(mod, "size_bytes", 0) or 0),
                "file_name": mod.file_name or "",
                "optional": bool(getattr(mod, "optional", False)),
                "url": _manual_url(idx, game_domain, mod),
                "upcoming": [(m.mod_name or f"Mod {m.mod_id}",
                              _manual_url(idx, game_domain, m))
                             for m in mods_seq[i + 1:i + 5]],
            })

            archive = _wait_for_manual_file(mod)
            if _col_stop.is_set():
                with state.dl_lock:
                    state.dl_done += 1
                _enqueue_install(mod, None, mod_domain)
                continue
            if archive is None:
                log(f"Manual install: skipped '{mod.mod_name}'")
                with state.install_lock:
                    _record_outcome(mod, "skipped_manual")
                    state.install_counters["skipped"] += 1
                    state.install_counters["done"] += 1
                with state.dl_lock:
                    state.dl_done += 1
                continue

            result = DownloadResult(
                success=True, file_path=archive, file_name=archive.name,
                bytes_downloaded=archive.stat().st_size,
                game_domain=mod_domain, mod_id=mod.mod_id, file_id=mod.file_id)
            with state.dl_lock:
                state.dl_done += 1
            with state.install_lock:
                # Counted but NOT marked external → deleted after install
                # (Tk manual parity; see _maybe_delete_archive).
                _akey = str(archive)
                state.archive_use_count[_akey] = state.archive_use_count.get(_akey, 0) + 1
            cb.on_extract_queue(mod.file_id, mod.mod_name or mod.file_name or "")
            _enqueue_install(mod, result, mod_domain)

    # ---- off-site mods (source.type "browse"/"direct") ----------------
    # These have no Nexus modId/fileId, so they never entered `mods`/
    # `to_download` — the collection detail view routes them straight to the
    # "off-site mods" panel for a manual download. But a user who already
    # downloaded one by hand (e.g. on a previous install attempt) has it
    # sitting in the same download cache/extra locations every Nexus mod is
    # checked against — nothing was ever looking there for these, so a
    # re-install kept re-prompting for a file that was already on disk.
    # "browse" entries (a webpage, not a direct file link) still can't be
    # resolved automatically; "direct" ones carry a real URL plus fileSize/
    # md5 the manifest already gives us, which is exactly what
    # _find_cached_archive needs.
    #
    # Runs BEFORE the main download/install pipeline, not after: any
    # already-installed FOMOD/BAIN whose step visibility or conditional files
    # depend on this content (fomod_has_cross_mod_dependency) needs it staged
    # first, same reasoning as deferring those to the end wouldn't help here —
    # this has to be staged before anything else even starts, not slotted in
    # afterward. Positioning matters too: install_order entries sort by their
    # first element against idx.file_id_to_pos, which — per
    # _resolve_collection_priorities/_topo_sort_collection — treats mods[-1]
    # (end of the manifest's mods array) as position 0 (top of modlist.txt,
    # highest priority). An off-site entry has no fileId to look up a real
    # pos for, so its own array index has to be reversed the same way
    # (len(idx.mods) - 1 - index) or it sorts backwards — an index near
    # the START of the array would otherwise land near the TOP (highest
    # priority) instead of near the bottom where mods[low index] actually
    # belong.
    if not _col_stop.is_set():
        _offsite_unresolved: "list[tuple[str, str]]" = []
        _offsite_dirs = _scan_dirs(include_all=True)

        def _mk_offsite_fomod_recorder(name: str):
            def _rec(is_fomod=False, fomod_outcome=""):
                if fomod_outcome:
                    with state.install_lock:
                        state.fomod_outcomes[name] = fomod_outcome
            return _rec
        for _oi, _osmod in enumerate(idx.mods):
            _osrc = _osmod.get("source") or {}
            _ostype = (_osrc.get("type") or "").lower()
            if _ostype not in ("browse", "direct"):
                continue
            _osname = _osmod.get("name") or ""
            _osurl = _osrc.get("url") or _osrc.get("fileUrl") or ""
            _os_ok = getattr(game, "offsite_mod_satisfied", None)
            if callable(_os_ok) and _os_ok(_osname):
                log(f"Off-site mod '{_osname}' not needed — the game setup already "
                    f"provides it (same or newer version installed).")
                continue
            if _ostype == "browse" and _osurl:
                _omodio_url = _resolve_modio_browse_url(_osurl, game_domain, log)
                if _omodio_url:
                    log(f"Off-site mod '{_osname}' is a mod.io page — "
                        f"resolved its live file, fetching automatically.")
                    _osurl = _omodio_url
                    _ostype = "direct"
            if _ostype != "direct" or not _osurl:
                if _osurl:
                    _offsite_unresolved.append((_osname, _osurl))
                continue
            _osize = int(_osrc.get("fileSize") or 0)
            _omd5 = (_osrc.get("md5") or "").strip().lower()
            _found: "Path | None" = None
            for _odir in _offsite_dirs:
                _cand, _complete = _find_cached_archive(
                    _odir, _osname, _osize, expected_md5=_omd5)
                if _cand is not None and _complete:
                    _found = _cand
                    break
            if _found is None:
                # Not cached anywhere — the manifest gives us a real,
                # already-resolved URL for a "direct" entry (unlike "browse",
                # which is just a webpage), so fetch it ourselves rather than
                # making the user do it by hand. Saved into the game's own
                # download cache dir so a future re-install (or another
                # collection needing the same file) gets the cache hit above
                # instead of downloading it again.
                log(f"Off-site mod not cached — downloading directly: "
                    f"{_osname} ({_osurl})")
                _odest_dir = get_download_cache_dir_for_game(
                    getattr(game, "name", "") or "")
                _odest_dir.mkdir(parents=True, exist_ok=True)
                _odl_result = downloader.download_direct_url(
                    url=_osurl, file_name=_osname, dest_dir=_odest_dir,
                    cancel=_col_stop)
                if not _odl_result.success or not _odl_result.file_path:
                    log(f"Off-site mod download failed for '{_osname}': "
                        f"{_odl_result.error or 'unknown error'}")
                    _offsite_unresolved.append((_osname, _osurl))
                    continue
                _dl_path = Path(_odl_result.file_path)
                if not _odl_result.from_cache:
                    ctl.own_archives.add(str(_dl_path))
                # Verify it's actually the version the collection author
                # tested against — a "direct" URL can drift (a maintainer
                # replacing a GitHub release asset in place, a redirect
                # target changing) without the manifest ever knowing, and
                # installing a silently-different file is worse than not
                # installing anything.
                _size_ok = (_osize <= 0
                           or abs(_dl_path.stat().st_size - _osize) / max(_osize, 1) <= 0.01)
                _md5_ok = md5_matches(_dl_path, _omd5)
                if not (_size_ok and _md5_ok):
                    log(f"Off-site mod '{_osname}' downloaded but doesn't "
                        f"match the collection's expected file (size/md5 "
                        f"mismatch) — leaving for manual install.")
                    try:
                        from Utils.cache_journal import changing
                        with changing(_dl_path, "removed",
                                      f"collection: off-site download of {_osname} "
                                      f"failed its size/md5 check"):
                            _dl_path.unlink(missing_ok=True)
                    except Exception:
                        pass
                    _offsite_unresolved.append((_osname, _osurl))
                    continue
                _found = _dl_path
            log(f"Off-site mod ready — installing automatically before the "
                f"rest of the collection: {_osname} ({_found})")
            try:
                _opmeta = build_meta_from_download(
                    game_domain=game_domain, mod_id=0, file_id=0,
                    archive_name=_found.name, from_collection=_slug)
                _opmeta.nexus_name = _osname
                # Off-site entries carry no fileId, so none of the fileId-keyed
                # maps can reach them — but the manifest entry is right here, so
                # read the author's recording straight off it. Without this an
                # off-site FOMOD was the one kind that always fell through to the
                # wizard even when the collection had recorded every pick.
                _ochoices = _osmod.get("choices") or {}
                _ofomod = (_fomod_choices_from_collection(_ochoices)
                           if _ochoices.get("type") == "fomod" else None)
                _oraw = _ochoices if _ochoices.get("type") == "fomod" else None
                _ohashes = [h for h in (_osmod.get("hashes") or [])
                            if isinstance(h, dict) and h.get("path") and h.get("md5")]
                _ofolder = install_collection_archive(
                    str(_found), game, profile_dir, log_fn=log,
                    fomod_auto_selections=_ofomod,
                    fomod_auto_hashes=_ohashes or None,
                    fomod_auto_choices=_oraw,
                    fomod_no_choice_action="defaults",
                    prebuilt_meta=_opmeta, preferred_name=_osname,
                    skip_index_update=True, overwrite_existing=overwrite_existing,
                    defer_interactive_fomod=True, defer_interactive_bain=True,
                    resolve_fomod=cb.resolve_fomod, resolve_bain=cb.resolve_bain,
                    on_installed=_mk_offsite_fomod_recorder(_osname),
                    cancel=_col_stop)
            except Exception as _oexc:
                log(f"Off-site mod install failed for '{_osname}': {_oexc}")
                _ofolder = None
            if _ofolder and _ofolder not in (FOMOD_DEFERRED, BAIN_DEFERRED):
                installed += 1
                install_order.append((len(idx.mods) - 1 - _oi, _ofolder))
            else:
                # Deferred (rare for a plain patch archive) or failed — still
                # needs a look, so don't silently drop it from the reminder.
                _offsite_unresolved.append((_osname, _osurl))
        ctl.unresolved_offsite = _offsite_unresolved

    # ---- launch pipeline ---------------------------------------------
    if to_download:
        if manual_mode:
            _set_status(f"Waiting for manual downloads — {_dl_total} mod(s)…")
        else:
            _set_status(f"Downloading & installing {_dl_total} mod(s)…")
        _set_progress(_pre_done / total if total else 0.0)
        if not manual_mode:
            # Download strictly smallest→largest: all workers pull from the head
            # of the size-sorted list, so quick mods land first and the big
            # archives come last. Deliberate Qt change — Tk honoured the
            # `download_order` setting (default "largest" = largest-first); Qt
            # ignores that legacy key and always goes smallest-first. (Was a
            # double-ended scheduler that dedicated one worker to the
            # largest-remaining mods.)
            _to_download_sorted = order_by_size(to_download)
            if state.total_bytes > 0:
                cb.on_agg_download(state.dl_bytes_done, state.total_bytes, 0.0)

        # Each download fetches its own signed CDN link lazily inside
        # download_file (exactly one get_download_links call per mod actually
        # downloaded — cached mods cost nothing).

        _consumer_threads: list[threading.Thread] = []
        for _ci in range(_INSTALL_WORKERS):
            t = threading.Thread(target=_install_consumer, daemon=True,
                                 name=f"col-install-{_ci}")
            t.start()
            _consumer_threads.append(t)

        if manual_mode:
            # Prompt order: phase first, then the author's mods-array order
            # within a phase — the order a human reads the collection page.
            to_download.sort(
                key=lambda m: (idx.file_id_to_phase.get(m.file_id, 0),
                               idx.file_id_to_arrayidx.get(
                                   m.file_id, len(idx.mods))))
            _manual_produce(to_download)
        else:
            run_smallest_first(_to_download_sorted, _download_one, _DL_WORKERS,
                               stop=_col_stop)

        _dl_finished.set()
        if not manual_mode:
            cb.on_agg_download(state.total_bytes, state.total_bytes, 0.0)
        for _ in range(_INSTALL_WORKERS):
            _enqueue_done()
        for t in _consumer_threads:
            t.join()

        _process_deferred(
            state.bain_deferred, state.fomod_deferred, game, profile_dir, api,
            idx.mods, idx.file_id_to_phase, idx.file_id_to_pos,
            idx.file_id_to_mod_id, idx.file_id_to_install_type,
            idx.file_id_to_category,
            idx.file_id_to_logical, idx.pos_to_name, idx.file_id_to_suffix,
            idx.fomod_by_file_id, idx.bain_by_file_id, state.install_results,
            state.install_counters, state.install_lock, state.archive_use_count,
            state.external_archive_paths, _col_stop, _slug, overwrite_existing,
            _write_preliminary_plugins_txt, _maybe_delete_archive, cb, log, _set_status,
            file_id_to_hashes=idx.file_id_to_hashes,
            fomod_raw_by_file_id=idx.fomod_raw_by_file_id,
            fomod_outcomes=state.fomod_outcomes, revision=_rev_str)

    installed += state.install_counters["installed"]
    skipped += state.install_counters["skipped"]

    # rebuild mod index once for all newly installed mods.
    # NB: use the *canonical* game attrs (mod_folder_strip_prefixes /
    # mod_install_extensions) + per-mod strip prefixes + root-flag set — the
    # same params deploy_pipeline's rescan/build_filemap uses. Reading the
    # non-existent strip_prefixes / install_extensions attrs would return None
    # → an UNSTRIPPED index (Bethesda appends index as "Data/…"), so appended
    # mods deploy double-nested / with wrong conflicts until a manual Refresh.
    #
    # The index MUST land where build_filemap / the conflict rebuild reads it:
    # next to the EFFECTIVE filemap (get_effective_filemap_path().parent), NOT
    # profile_dir. For a normal (shared-mods) append target those two differ —
    # the shared game root vs <profile_dir> — so writing to profile_dir left the
    # appended mods invisible to the reload (no root flags, no conflicts, no
    # plugins) until Refresh. Only profile-specific-mods profiles (fresh
    # collection installs) coincide, which masked the bug. Mirrors
    # mod_install._update_indexes.
    if state.install_counters["installed"] > 0:
        try:
            log("Updating mod index…")
            from Nexus.nexus_meta import collect_root_flagged_mods
            from Utils.deploy.deploy import load_per_mod_strip_prefixes
            from Utils.filemap import rebuild_mod_index
            _staging = game.get_effective_mod_staging_path()
            try:
                _index_dir = game.get_effective_filemap_path().parent
            except Exception:
                _index_dir = profile_dir
            try:
                _rf_mods = collect_root_flagged_mods(modlist_path, _staging, log_fn=log)
            except Exception:
                _rf_mods = set()
            rebuild_mod_index(
                _index_dir / "modindex.bin", _staging,
                strip_prefixes=set(getattr(game, "mod_folder_strip_prefixes", None) or ()) or None,
                per_mod_strip_prefixes=load_per_mod_strip_prefixes(profile_dir),
                allowed_extensions=set(getattr(game, "mod_install_extensions", None) or ()) or None,
                root_folder_mods=set(_rf_mods or ()) or None,
                normalize_folder_case=getattr(game, "normalize_folder_case", True))
        except Exception as _idx_exc:
            log(f"Mod index rebuild skipped: {_idx_exc}")

    # build install_order from parallel results
    for mod in to_download:
        sort_key = _schema_sort_key(idx, mod)
        folder = (state.install_results.get(mod.file_id)
                  or idx.pos_to_name.get(sort_key) or mod.mod_name)
        if mod.file_id in state.install_results:
            install_order.append((sort_key, folder))
    # A mixed archive's "<mod> - Root" folder sits right below its mod.
    install_order[:] = _with_root_companions(install_order, Path(staging_path))

    # Step 2c: bundled assets from the collection archive
    _bundles_done = False
    if with_bundled and not (update_context is not None and _col_stop.is_set()):
        try:
            _n_bundled, _n_bundle_skipped = _install_bundled_assets(
                game, api, profile_dir, staging_path, collection_schema,
                idx.mods, download_link_path, revision_number,
                collection_slug, staging_lower_map, install_order, log, _set_status,
                stale=_stale if update_context is not None else None,
                missing=ctl.missing_bundled)
            _bundles_done = True
            installed += _n_bundled
            skipped += _n_bundle_skipped
        except Exception as exc:
            log(f"Collection install: error processing bundled assets: {exc}")

    # Step 3: write modlist.txt.
    #   * update_context set → order-preserving update reconcile. Runs HERE,
    #     BEFORE Step 3b (Tk parity) — Step 3b prepends bundled folders straight
    #     into modlist.txt, so reconciling after it would wipe any bundled
    #     folder that has no schema entry (not in the snapshot or install_order).
    #   * new-profile path → fresh write.
    #   * append path → append reconcile.
    if update_context is not None:
        # A stopped run gets this too: what it replaced is final, the rest keeps
        # its old copy.
        _update_stopped = _col_stop.is_set()
        _in_place = set(state.install_results) | {
            fid for fid, oc in state.mod_outcomes.items() if oc["status"] == "existing"}
        ctl.update_complete = not _update_stopped and _cu.is_complete(
            ordered_mods, _in_place, state.mod_outcomes)
        _finish_update_removals(
            game, profile_dir, staging_path, update_context, install_order,
            _in_place, _plugins_before, log, stopped=_update_stopped)
    elif overwrite_existing is None and not _col_pause.is_set():
        _write_new_profile_modlist(profile_dir, modlist_path, install_order, log)
    elif _is_append_run and not _col_pause.is_set():
        install_order.sort(key=lambda x: x[0])
        _append_reconcile_modlist(modlist_path, install_order, _append_pre_existing, log)

    # Step 3b: bundled folders + binary patches + INI tweaks (before LOOT).
    _shipped: "list[str] | None" = None
    _written = {f for _, f in install_order}
    if with_bundled and not _col_pause.is_set() and overwrite_existing is None:
        try:
            _shipped = _run_step3b(
                game, api, profile_dir, staging_path, collection_schema,
                download_link_path, collection_slug, revision_number,
                state.install_results, log,
                stale=_stale - _written if update_context is not None else None,
                user_versions=_user_versions)
        except Exception as exc:
            log(f"Collection install: Step 3b failed: {exc}")
            _shipped = None
    if update_context is not None and ctl.update_complete:
        if _col_stop.is_set() or (with_bundled and (
                _shipped is None or not _bundles_done or ctl.missing_bundled)):
            # Stopped just now, or the bundled mods or patches aren't all in: keep
            # the update open, or nothing would offer to install them again.
            ctl.update_complete = False
        else:
            _finish_complete_update(
                game, profile_dir, staging_path, update_context,
                _written | set(_shipped or ()), log,
                unresolved=[n for n, _url in ctl.unresolved_offsite])
            # Before Step 3c: some games take their load order from it.
            _save_profile_manifest(profile_dir, collection_schema, log)

    # Step 3c: build filemap.txt BEFORE the LOOT sort in Step 4.
    #   LOOT resolves each plugin to the copy of its *winning* enabled mod via
    #   filemap.txt (LOOT/loot_sorter._read_filemap_winners) so it reads the
    #   correct header (masters/ESL flags) — the same file that would deploy.
    #   Without a fresh filemap it falls back to an arbitrary staging tree walk
    #   and can sort against the wrong copy, producing an order that differs
    #   from a post-deploy manual sort. The profile's active dir is already
    #   pointed at profile_dir (set at Step 0), so this builds for the right
    #   staging/modlist. New-profile/continue/update runs only (LOOT is gated
    #   on overwrite_existing is None in _write_collection_plugins).
    if (not _col_pause.is_set() and overwrite_existing is None
            and getattr(game, "loot_sort_enabled", False) and _loot_available()):
        try:
            from Utils.deploy.deploy_pipeline import _build_filemap_for_game
            _build_filemap_for_game(game, profile_dir.name, log_fn=log)
        except Exception as exc:
            log(f"Collection install: filemap rebuild before LOOT failed: {exc}")

    # Step 4: write plugins.txt / loadorder.txt from collection.json
    if not _col_pause.is_set():
        _write_collection_plugins(
            game, profile_dir, plugins_path, collection_schema,
            overwrite_existing, _is_append_run, log, _set_status)

    # Final reconciliation — new-profile path only. Update runs were already
    # reconciled at Step 3 (order-preserving), append runs by
    # _append_reconcile_modlist; re-sorting here would shove the user's
    # existing mods around (Tk parity: skipped for update + append).
    if (install_order and modlist_path.is_file() and not _col_pause.is_set()
            and overwrite_existing is None and update_context is None):
        try:
            _folder_to_key: dict[str, int] = {folder: key for key, folder in install_order}
            _existing = read_modlist(modlist_path)
            _known = [e for e in _existing if e.name in _folder_to_key]
            _unknown = [e for e in _existing if e.name not in _folder_to_key]
            for e in _known:
                e.enabled = True
            for e in _unknown:
                if not e.is_separator:
                    e.enabled = True
            _known.sort(key=lambda e: _folder_to_key[e.name])
            _reconciled = _known + _unknown
            write_modlist(modlist_path, _reconciled)
            log(f"Collection install: reconciled modlist.txt "
                f"({len(_known)} ordered, {len(_unknown)} trailing)")
        except Exception as exc:
            log(f"Collection install: reconcile modlist failed: {exc}")

    # Share-code extras — must run AFTER the reconcile passes above (the final
    # reconcile force-enables every entry and would shove freshly-inserted
    # separators, which have no install_order key, to the bottom).
    if modlist_path.is_file() and not _col_pause.is_set():
        try:
            _apply_schema_disabled_mods(
                modlist_path, collection_schema, idx.file_id_to_pos,
                install_order, log)
        except Exception as exc:
            log(f"Collection install: apply disabled states failed: {exc}")
        try:
            _apply_schema_locked_mods(
                modlist_path, collection_schema, idx.file_id_to_pos,
                install_order, profile_dir, log)
        except Exception as exc:
            log(f"Collection install: apply mod locks failed: {exc}")
        try:
            _apply_manifest_separators(
                profile_dir, modlist_path, collection_schema, log)
        except Exception as exc:
            log(f"Collection install: apply separators failed: {exc}")
        try:
            _sync_root_companions(modlist_path, install_order, log)
        except Exception as exc:
            log(f"Collection install: placing Root folders failed: {exc}")

    # Restore the original profile dir
    try:
        game.set_active_profile_dir(old_profile_dir)
        game.load_paths()
    except Exception:
        pass

    # End-of-install verification: every non-optional manifest mod SHOULD have
    # ended up staged. Loudly report any that didn't (the "N mods missing" bug),
    # with the recorded reason per mod, so a failure is visible + diagnosable
    # instead of silently swallowed. Only meaningful on a clean finish (a paused
    # / cancelled run legitimately leaves mods un-installed).
    if not _col_cancel.is_set() and not _col_pause.is_set():
        try:
            # Reuse the staging path actually used during THIS install
            # (captured near the top of the function), not a fresh
            # game.get_effective_mod_staging_path() call — the active profile
            # was already restored to old_profile_dir a few lines above, so a
            # fresh call here resolves the PREVIOUS profile's staging dir
            # (or the shared one) instead of where these mods actually landed.
            # That mismatch made every successfully-installed mod look
            # "missing" (real bug hit 2026-09-13: 283/283 mods genuinely
            # installed and deployed fine, but this check reported 280 of
            # them as failed, each already correctly recorded as
            # status="installed" in mod_outcomes — the check just looked in
            # the wrong directory).
            _final_staging = staging_path
            _missing = find_missing_mods(
                ordered_mods, state.install_results, state.mod_outcomes, _final_staging)
            with state.install_lock:
                _fomod_summary = build_fomod_summary(dict(state.fomod_outcomes))
            log_fomod_summary(_fomod_summary, log)
            _report = build_install_report(
                _missing, total=len([m for m in ordered_mods if getattr(m, "file_id", 0)]),
                slug=collection_slug, revision=revision_number,
                fomod=_fomod_summary)
            _report["warnings"] = _audit_profile(game, profile_dir, modlist_path,
                                                  _final_staging, log)
            write_install_report(profile_dir, _report)
            if control is not None:
                control.failed_mods = list(_report["failed"])
                control.audit_warnings = list(_report["warnings"])
            if _missing:
                log(f"⚠ Collection install: {len(_missing)} mod(s) did NOT install "
                    f"and are missing from the profile:")
                for _nm, _mid, _fid, _st, _dt in _missing:
                    log(f"    • {_nm} (mod_id={_mid}, file_id={_fid}) — "
                        f"{_st}{(': ' + _dt) if _dt else ''}")
                _set_status(f"Done, but {len(_missing)} mod(s) failed to install "
                            "— see log.")
        except Exception as _ver_exc:
            log(f"Collection install: verification summary failed: {_ver_exc}")

    # Step 5: reconcile category + endorsement for every installed mod. Never
    # touches anything if the install was cancelled/paused — same guard as the
    # verification block above, so this can't race with cleanup_cancelled_install
    # deleting the profile dir.
    if not _col_cancel.is_set() and not _col_pause.is_set() and state.install_results:
        try:
            _extra_meta_ready.wait(timeout=30.0)
            if _extra_meta:
                from Nexus.nexus_meta import read_meta, write_meta
                # The staging path captured for THIS install, not a fresh
                # game.get_effective_mod_staging_path() — same reason as the
                # verification block above, which already carries this fix. The
                # active profile has been restored to old_profile_dir by now, so
                # a fresh call resolves the PREVIOUS profile's mods dir and this
                # pass backfills the wrong profile: observed 2026-10-28
                # installing a second Starfield collection while another profile
                # was active, which wrote Odyssey's category/endorsement into 112
                # of Starfield Revisited's mods (every folder name the two
                # collections share) and reconciled none of the mods actually
                # just installed.
                _staging_for_backfill = staging_path
                _updated = 0
                for fid, folder in state.install_results.items():
                    mid = idx.file_id_to_mod_id.get(fid, 0)
                    extra = _extra_meta.get(mid)
                    if extra is None:
                        continue
                    meta_path = _staging_for_backfill / folder / "meta.ini"
                    if not meta_path.is_file():
                        continue
                    try:
                        m = read_meta(meta_path)
                        changed = False
                        if extra.category_id and m.category_id != extra.category_id:
                            m.category_id = extra.category_id
                            m.category_name = extra.category_name
                            changed = True
                        if (extra.viewer_endorsed is not None
                                and m.endorsed != extra.viewer_endorsed):
                            m.endorsed = extra.viewer_endorsed
                            changed = True
                        if changed:
                            write_meta(meta_path, m)
                            _updated += 1
                    except Exception:
                        continue
                log(f"Collection install: reconciled category/endorsement for "
                    f"{_updated} mod(s).")
        except Exception as exc:
            log(f"Collection install: metadata reconciliation failed: {exc}")

    # Terminal handling
    if _col_cancel.is_set():
        cb.on_cancelled(profile_dir)
        return
    if _col_pause.is_set():
        try:
            from Utils.profile.profile_state import write_collection_install_paused
            write_collection_install_paused(profile_dir, True)
        except Exception:
            pass
        cb.on_paused(installed, str(profile_dir.name))
        return

    if update_context is not None and not ctl.update_complete:
        log("Collection update: not complete — the profile stays on its old "
            "revision; run the update again to get the rest.")

    cb.on_done(installed, skipped, total, str(profile_dir.name))


# ---------------------------------------------------------------------------
# Deferred BAIN/FOMOD (extracted from _run_install 3508-3735 for readability).
# ---------------------------------------------------------------------------
def _process_deferred(
        _bain_deferred, _fomod_deferred, game, profile_dir, api,
        schema_mods, schema_file_id_to_phase, schema_file_id_to_pos,
        schema_file_id_to_mod_id, schema_file_id_to_install_type,
        schema_file_id_to_category,
        schema_file_id_to_logical, schema_pos_to_name, schema_file_id_to_suffix,
        fomod_by_file_id, bain_by_file_id, _install_results,
        _install_counters, _install_lock, _archive_use_count,
        _external_archive_paths, _col_stop, _slug, overwrite_existing,
        _write_preliminary_plugins_txt, _maybe_delete_archive, cb, log, _set_status,
        *, file_id_to_hashes=None, fomod_raw_by_file_id=None,
        fomod_outcomes=None, revision: str = ""):
    from Nexus.nexus_meta import build_meta_from_download

    def _mk_meta_and_name(mod, domain):
        try:
            _mid = schema_file_id_to_mod_id.get(mod.file_id, 0) or mod.mod_id
            pmeta = build_meta_from_download(
                game_domain=domain, mod_id=_mid, file_id=mod.file_id,
                archive_name=mod.file_name or "", from_collection=_slug)
            pmeta.from_collection_revision = revision
            pmeta.nexus_name = mod.mod_name or ""
            pmeta.author = mod.mod_author or ""
            pmeta.uploaded_by = mod.uploaded_by or ""
            pmeta.version = mod.version or ""
            if getattr(mod, "category_id", 0):
                pmeta.category_id = mod.category_id
            if getattr(mod, "category_name", ""):
                pmeta.category_name = mod.category_name
            _schema_cat = schema_file_id_to_category.get(mod.file_id, "")
            if _schema_cat and not pmeta.category_name:
                pmeta.category_name = _schema_cat
            if schema_file_id_to_install_type.get(mod.file_id, "").lower() == "dinput":
                pmeta.root_folder = True
        except Exception:
            pmeta = None
        logical = schema_file_id_to_logical.get(mod.file_id, "") or ""
        schema_name = schema_pos_to_name.get(
            schema_file_id_to_pos.get(mod.file_id, -1), "") or ""
        pref = (logical or schema_name or mod.mod_name or "") \
            + schema_file_id_to_suffix.get(mod.file_id, "")
        return pmeta, pref

    def _mk_fomod_recorder(name: str):
        """``on_installed`` callback that files this mod's FOMOD outcome under
        *name* for the end-of-install summary. The deferred pass is where the
        mods with no recorded choices end up, so leaving it out would omit
        exactly the ones worth naming."""
        def _rec(is_fomod=False, fomod_outcome=""):
            if fomod_outcome and fomod_outcomes is not None:
                with _install_lock:
                    fomod_outcomes[name] = fomod_outcome
        return _rec

    def _record(mod, folder):
        with _install_lock:
            if folder:
                _install_results[mod.file_id] = folder
                _install_counters["installed"] += 1
            else:
                log(f"Collection install: deferred mod '{mod.mod_name}' produced "
                    f"NO staged files (mod_id={getattr(mod,'mod_id',0)}, "
                    f"file_id={mod.file_id}) — dropped.")
                _install_counters["skipped"] += 1
        if folder and mod.file_id:
            cb.on_row_installed(mod.file_id)

    # Deferred BAIN first (before FOMODs).
    if _bain_deferred and not _col_stop.is_set():
        _bain_deferred.sort(key=lambda t: (
            schema_file_id_to_phase.get(t[0].file_id, 0),
            schema_file_id_to_pos.get(t[0].file_id, len(schema_mods))))
        log(f"Installing {len(_bain_deferred)} deferred BAIN mod(s)…")
        _set_status(f"Installing {len(_bain_deferred)} deferred BAIN mod(s)…")
        for _mod, _result, _domain in _bain_deferred:
            if _col_stop.is_set():
                break
            _archive = str(_result.file_path)
            _pmeta, _pref = _mk_meta_and_name(_mod, _domain)
            cb.on_extract_add(_mod.file_id, _pref or (_mod.mod_name or ""))
            try:
                _folder = install_collection_archive(
                    _archive, game, profile_dir, log_fn=log,
                    progress_fn=lambda d, t, p=None, _f=_mod.file_id:
                        cb.on_extract_update(_f, int(d), int(t)),
                    bain_auto_selections=bain_by_file_id.get(_mod.file_id),
                    prebuilt_meta=_pmeta, preferred_name=_pref,
                    skip_index_update=True, overwrite_existing=overwrite_existing,
                    resolve_bain=cb.resolve_bain, cancel=_col_stop)
            except Exception as _exc:
                log(f"Collection install: failed to install deferred BAIN "
                    f"'{_mod.mod_name}': {_exc}")
                _folder = None
            finally:
                cb.on_extract_remove(_mod.file_id)
            _record(_mod, _folder)
            with _install_lock:
                _maybe_delete_archive(_archive, True)

    # Deferred FOMODs — write prelim plugins.txt first, then per-phase.
    if _fomod_deferred and not _col_stop.is_set():
        _write_preliminary_plugins_txt("pre-FOMOD")
        _fomod_deferred.sort(key=lambda t: (
            schema_file_id_to_phase.get(t[0].file_id, 0),
            schema_file_id_to_pos.get(t[0].file_id, len(schema_mods))))
        _phase_counts: dict[int, int] = {}
        for _t in _fomod_deferred:
            _ph = schema_file_id_to_phase.get(_t[0].file_id, 0)
            _phase_counts[_ph] = _phase_counts.get(_ph, 0) + 1
        _phase_summary = ", ".join(
            f"phase {p}: {_phase_counts[p]}" for p in sorted(_phase_counts))
        log(f"Installing {len(_fomod_deferred)} deferred FOMOD mod(s) ({_phase_summary})…")
        _set_status(f"Installing {len(_fomod_deferred)} deferred FOMOD mod(s)…")
        _current_phase = None
        for _mod, _result, _domain in _fomod_deferred:
            if _col_stop.is_set():
                break
            _this_phase = schema_file_id_to_phase.get(_mod.file_id, 0)
            if _current_phase is not None and _this_phase != _current_phase:
                _write_preliminary_plugins_txt(f"phase {_current_phase} → {_this_phase}")
            _current_phase = _this_phase
            _archive = str(_result.file_path)
            _pmeta, _pref = _mk_meta_and_name(_mod, _domain)
            cb.on_extract_add(_mod.file_id, _pref or (_mod.mod_name or ""))
            try:
                _folder = install_collection_archive(
                    _archive, game, profile_dir, log_fn=log,
                    progress_fn=lambda d, t, p=None, _f=_mod.file_id:
                        cb.on_extract_update(_f, int(d), int(t)),
                    fomod_auto_selections=fomod_by_file_id.get(_mod.file_id),
                    # A hashes-only FOMOD still lands here when it has a
                    # cross-mod dependency — deferring it is correct, but
                    # without this it would then open the wizard despite the
                    # author having recorded the exact file set.
                    fomod_auto_hashes=(file_id_to_hashes or {}).get(_mod.file_id),
                    fomod_auto_choices=(fomod_raw_by_file_id or {}).get(_mod.file_id),
                    fomod_no_choice_action="defaults",
                    bain_auto_selections=bain_by_file_id.get(_mod.file_id),
                    prebuilt_meta=_pmeta, preferred_name=_pref,
                    skip_index_update=True, overwrite_existing=overwrite_existing,
                    resolve_fomod=cb.resolve_fomod, resolve_bain=cb.resolve_bain,
                    on_installed=_mk_fomod_recorder(_pref or (_mod.mod_name or "")),
                    cancel=_col_stop)
            except Exception as _exc:
                log(f"Collection install: failed to install deferred FOMOD "
                    f"'{_mod.mod_name}': {_exc}")
                _folder = None
            finally:
                cb.on_extract_remove(_mod.file_id)
            _record(_mod, _folder)
            with _install_lock:
                _maybe_delete_archive(_archive, True)


# ---------------------------------------------------------------------------
# modlist / plugins writers (new-profile path, extracted for readability).
# ---------------------------------------------------------------------------
def _write_new_profile_modlist(profile_dir, modlist_path, install_order, log):
    install_order.sort(key=lambda x: x[0])
    try:
        _pre_existing = read_modlist(modlist_path) if modlist_path.is_file() else []
    except Exception:
        _pre_existing = []
    _ord_names_lower = {folder.lower() for _, folder in install_order}
    _preserved = [e for e in _pre_existing
                  if not e.is_separator and e.name.lower() not in _ord_names_lower]
    modlist_entries = [ModEntry(name=folder, enabled=True, locked=False)
                       for _, folder in install_order]
    if not modlist_entries:
        return
    try:
        _candidates: dict[str, list] = {}
        _order: list = []
        for me in modlist_entries:
            _order.append(me)
            if "__" in me.name:
                bname = me.name.split("__", 1)[0]
                _candidates.setdefault(bname, []).append(me)
        _bundle_map = {k: v for k, v in _candidates.items() if len(v) >= 2}
        _bundle_members = {id(e) for vs in _bundle_map.values() for e in vs}
        _non_bundle = [e for e in _order if id(e) not in _bundle_members]
        final_entries: list = list(_non_bundle)
        for bname, variants in _bundle_map.items():
            final_entries.append(
                ModEntry(name=f"{bname}_separator", enabled=True, locked=True, is_separator=True))
            for v in variants:
                v.locked = False
                v.enabled = True
                final_entries.append(v)
        user_sep_name = "User_Installed_separator"
        if _preserved:
            final_entries.append(
                ModEntry(name=user_sep_name, enabled=True, locked=True, is_separator=True))
            final_entries.extend(_preserved)
        write_modlist(modlist_path, final_entries)
        if _bundle_map or _preserved:
            from Utils.profile.profile_state import (
                read_separator_locks,
                write_separator_locks,
            )
            _locks = read_separator_locks(profile_dir)
            for bname in _bundle_map:
                _locks[f"{bname}_separator"] = True
            if _preserved:
                _locks[user_sep_name] = True
            write_separator_locks(profile_dir, _locks)
        log(f"Collection install: wrote modlist.txt with {len(final_entries)} entries")
    except Exception as exc:
        log(f"Collection install: failed to write modlist.txt: {exc}")


def _apply_schema_disabled_mods(modlist_path, collection_schema,
                                schema_file_id_to_pos, install_order, log):
    """Mark mods the manifest carries as ``enabled: false`` disabled in
    modlist.txt (share-code exports include the source profile's disabled mods
    so the recipient gets the same modlist, not an everything-on one). The mod
    is resolved to its staged folder via its priority key in ``install_order``
    (covers renamed/suffixed folders), falling back to a name match."""
    schema_mods: list[dict] = collection_schema.get("mods", [])
    key_to_folder: dict[int, str] = {key: folder for key, folder in install_order}
    targets: set[str] = set()
    for m in schema_mods:
        if m.get("enabled") is not False:
            continue
        folder = ""
        fid = (m.get("source") or {}).get("fileId")
        if fid is not None:
            try:
                folder = key_to_folder.get(
                    schema_file_id_to_pos.get(int(fid), -1), "")
            except (TypeError, ValueError):
                folder = ""
        if not folder:
            folder = m.get("name") or ""
        if folder:
            targets.add(folder.lower())
    if not targets:
        return
    entries = read_modlist(modlist_path)
    changed = 0
    for e in entries:
        if (not e.is_separator and not e.locked and e.enabled
                and e.name.lower() in targets):
            e.enabled = False
            changed += 1
    if changed:
        write_modlist(modlist_path, entries)
        log(f"Collection install: disabled {changed} mod(s) "
            f"(manifest enabled=false).")


def _apply_schema_locked_mods(modlist_path, collection_schema,
                              schema_file_id_to_pos, install_order,
                              profile_dir, log):
    """Reorder-lock the mods the manifest carries as ``locked: true`` (share-
    code exports include the source profile's per-mod reorder locks — see
    ``profile_export.load_rows`` — so the recipient understands why those
    mods won't reorder). Resolution mirrors ``_apply_schema_disabled_mods``
    (install_order key, falling back to a name match). Unlike enabled/
    disabled, the lock isn't a modlist.txt prefix — it's written into the
    target profile's ``mod_locks`` (Utils.profile.profile_state), same as a manual
    Lock mod would."""
    schema_mods: list[dict] = collection_schema.get("mods", [])
    key_to_folder: dict[int, str] = {key: folder for key, folder in install_order}
    targets: set[str] = set()
    for m in schema_mods:
        if not m.get("locked"):
            continue
        folder = ""
        fid = (m.get("source") or {}).get("fileId")
        if fid is not None:
            try:
                folder = key_to_folder.get(
                    schema_file_id_to_pos.get(int(fid), -1), "")
            except (TypeError, ValueError):
                folder = ""
        if not folder:
            folder = m.get("name") or ""
        if folder:
            targets.add(folder.lower())
    if not targets:
        return
    entries = read_modlist(modlist_path)
    locked_names = [e.name for e in entries
                   if not e.is_separator and e.name.lower() in targets]
    if not locked_names:
        return
    try:
        from Utils.profile.profile_state import read_mod_locks, write_mod_locks
        locks = read_mod_locks(profile_dir)
        for name in locked_names:
            locks[name] = True
        write_mod_locks(profile_dir, locks)
        log(f"Collection install: reorder-locked {len(locked_names)} mod(s) "
            f"(manifest locked=true).")
    except Exception as exc:
        log(f"Collection install: apply mod locks failed: {exc}")


def _apply_manifest_separators(profile_dir, modlist_path, collection_schema, log):
    """Re-insert the source modlist's separators from the manifest's
    ``modlistSeparators`` block (share-code exports; see
    ``profile_export._separator_blocks``). Each separator lands above its first
    member mod present in modlist.txt; separators whose name already exists
    (append / update re-runs) or whose members all fell out are skipped.
    Colors / locks are written to the profile's separator state for the
    separators actually inserted."""
    seps: list[dict] = collection_schema.get("modlistSeparators") or []
    if not seps:
        return
    entries = read_modlist(modlist_path)
    existing = {e.name.lower() for e in entries}
    colors: dict[str, str] = {}
    locks: dict[str, bool] = {}
    added = 0
    for sep in seps:
        name = (sep.get("name") or "").strip()
        if not name:
            continue
        if not name.endswith("_separator"):
            name += "_separator"
        if name.lower() in existing:
            continue
        members = {str(m).lower() for m in (sep.get("mods") or [])}
        idx = next((i for i, e in enumerate(entries)
                    if not e.is_separator and e.name.lower() in members), None)
        if idx is None:
            continue
        entries.insert(idx, ModEntry(name=name, enabled=True, locked=True,
                                     is_separator=True))
        existing.add(name.lower())
        added += 1
        if sep.get("color"):
            colors[name] = str(sep["color"])
        if sep.get("locked"):
            # separator_colors is keyed by the internal (`..._separator`) name
            # but separator_locks is keyed by the DISPLAY name (see
            # ModlistModel.is_sep_locked/toggle_sep_lock) — writing under the
            # internal name here means the UI never reads it back as locked.
            display_name = name[:-len("_separator")] if name.endswith("_separator") else name
            locks[display_name] = True
    if not added:
        return
    write_modlist(modlist_path, entries)
    try:
        from Utils.profile.profile_state import (
            read_separator_colors,
            read_separator_locks,
            write_separator_colors,
            write_separator_locks,
        )
        if colors:
            merged_c = read_separator_colors(profile_dir)
            merged_c.update(colors)
            write_separator_colors(profile_dir, merged_c)
        if locks:
            merged_l = read_separator_locks(profile_dir)
            merged_l.update(locks)
            write_separator_locks(profile_dir, merged_l)
    except Exception as exc:
        log(f"Collection install: separator colors/locks skipped: {exc}")
    log(f"Collection install: inserted {added} separator(s) from manifest.")


def _write_collection_plugins(game, profile_dir, plugins_path, collection_schema,
                              overwrite_existing, _is_append_run, log, _set_status):
    from Utils.exe_launch.game_helpers import _vanilla_plugins_for_game
    schema_plugins: list[dict] = collection_schema.get("plugins", [])
    if schema_plugins and overwrite_existing is None:
        try:
            # Some collection.json manifests list the same plugin name more than
            # once in the ``plugins`` array (seen with GTS's 137 duplicate
            # entries — same .esp referenced from more than one mod record).
            # Dedup by lowercase name, keeping the first occurrence: without
            # this, LOOT-less hosts (LOOT sort failing/unavailable falls back
            # to this flat list verbatim) write plugins.txt/loadorder.txt with
            # the same plugin repeated 2-3x, which is what actually broke those
            # files — not a missing/off-site mod, which this filter already
            # drops separately via the "missing" pass below.
            _seen_names: set = set()
            author_entries: list = []
            for p in schema_plugins:
                _pname = p.get("name", "")
                if not _pname or _pname.lower() in _seen_names:
                    continue
                _seen_names.add(_pname.lower())
                author_entries.append(
                    PluginEntry(name=_pname, enabled=p.get("enabled", True)))
            author_lower = {e.name.lower() for e in author_entries}
            vanilla_map = _vanilla_plugins_for_game(game)
            plugins_include_vanilla = getattr(game, "plugins_include_vanilla", False)
            # The full vanilla set (base + DLC + .ccc-listed CC content) stays out
            # of plugins.txt: the engine force-loads it before reading the file and
            # strips any such entries on launch. MO2/Vortex/LOOT exclude it too.
            # ...except vanilla content the engine does NOT force-load
            # (Starfield Creations): unlisted, the game simply ignores it.
            try:
                _listed = {n.lower() for n in game.plugins_txt_listed_vanilla()}
            except Exception:
                _listed = set()
            vanilla_lower = (set() if plugins_include_vanilla
                             else set(vanilla_map.keys()) - _listed)
            deployed = _filemap_deployed_plugins(game, profile_dir)
            # Drop manifest plugins whose file was never installed. A collection's
            # ``plugins`` array covers ALL its mods including optional ones the
            # user skipped (e.g. GTS's 119 Anniversary-Edition patch mods), and
            # Vortex only lists plugins that exist on disk — writing the array
            # verbatim leaves phantom plugins.txt entries that inflate the
            # regular-slot count and that the panel's prune refuses to bulk-remove
            # (> _PRUNE_MAX). Keep = deployed per the filemap / vanilla+CC /
            # on disk at a staged-mod root, overwrite or Data. Skip the filter
            # when both scans come back empty (no filemap AND wrong/empty staging
            # path) — a miss means nothing then.
            on_disk = _on_disk_plugin_names(game)
            if deployed or on_disk:
                kept: list[PluginEntry] = []
                missing: list[str] = []
                for e in author_entries:
                    low = e.name.lower()
                    if low in deployed or low in vanilla_map or low in on_disk:
                        kept.append(e)
                    else:
                        missing.append(e.name)
                if missing:
                    author_entries = kept
                    author_lower = {e.name.lower() for e in author_entries}
                    log(f"Collection install: skipped {len(missing)} manifest "
                        f"plugin(s) with no installed file (skipped optional "
                        f"mods): {', '.join(missing[:8])}"
                        f"{', …' if len(missing) > 8 else ''}")
            # Recover plugins staged by the collection's mods but absent from the
            # manifest's ``plugins`` array (FOMOD-conditional / unlisted plugins).
            # These are read from the filemap built in Step 3c so the LOOT sort
            # covers the SAME set as a later manual sort — otherwise they're
            # dropped and the manual sort re-inserts them (the "400+ moved" bug).
            for low, orig in deployed.items():
                if low in author_lower or low in vanilla_map:
                    continue
                author_entries.append(PluginEntry(name=orig, enabled=True))
                author_lower.add(low)
            _apply_collection_groups(profile_dir, collection_schema, log)
            final_entries: list[PluginEntry] = []
            loot_enabled = getattr(game, "loot_sort_enabled", False)
            if loot_enabled and _loot_available():
                try:
                    _set_status("Running LOOT sort to apply collection load order…")
                    from LOOT.loot_sorter import sort_plugins as _loot_sort
                    _ext_order = {".esm": 0, ".esp": 1, ".esl": 2}
                    vanilla_prepend = [
                        PluginEntry(name=orig, enabled=True)
                        for low, orig in sorted(
                            vanilla_map.items(),
                            key=lambda kv: (_ext_order.get(Path(kv[0]).suffix, 9), kv[0]))
                        if low not in author_lower]
                    all_entries = vanilla_prepend + author_entries
                    name_to_enabled = {e.name: e.enabled for e in all_entries}
                    loot_result = _loot_sort(
                        plugin_names=[e.name for e in all_entries],
                        enabled_set={e.name for e in all_entries if e.enabled},
                        game_name=game.name, game_path=game.get_game_path(),
                        staging_root=game.get_effective_mod_staging_path(), log_fn=log,
                        game_type_attr=getattr(game, "loot_game_type", ""),
                        game_id=getattr(game, "game_id", ""),
                        masterlist_url=getattr(game, "loot_masterlist_url", ""),
                        masterlist_repo=getattr(game, "loot_masterlist_repo", ""),
                        game_data_dir=(game.get_vanilla_plugins_path()
                                       if hasattr(game, "get_vanilla_plugins_path") else None),
                        userlist_path=profile_dir / "userlist.yaml")
                    final_entries = [
                        PluginEntry(name=n, enabled=name_to_enabled.get(n, True))
                        for n in loot_result.sorted_names]
                    log(f"Collection install: LOOT sort produced {len(final_entries)} plugin(s).")
                except Exception as loot_exc:
                    log(f"Collection install: LOOT sort failed — {loot_exc}; "
                        "falling back to flat list.")
            if not final_entries:
                _ext_order = {".esm": 0, ".esp": 1, ".esl": 2}
                vanilla_prefix = [
                    PluginEntry(name=orig, enabled=True)
                    for low, orig in sorted(
                        vanilla_map.items(),
                        key=lambda kv: (_ext_order.get(Path(kv[0]).suffix, 9), kv[0]))
                    if low not in author_lower]
                final_entries = vanilla_prefix + author_entries
            star_prefix = getattr(game, "plugins_use_star_prefix", True)
            write_plugins(plugins_path,
                          [e for e in final_entries if e.name.lower() not in vanilla_lower],
                          star_prefix=star_prefix)
            write_loadorder(plugins_path.parent / "loadorder.txt", final_entries)
            log(f"Collection install: wrote plugins.txt ({len(final_entries)} plugin(s)).")
        except Exception as exc:
            log(f"Collection install: failed to write plugins.txt: {exc}")
    elif schema_plugins and _is_append_run:
        try:
            _apply_collection_groups(profile_dir, collection_schema, log)
        except Exception as exc:
            log(f"Collection append: failed to write userlist.yaml rules: {exc}")


def _loot_available() -> bool:
    try:
        from LOOT.loot_sorter import is_available
        return bool(is_available())
    except Exception:
        return False


def _filemap_deployed_plugins(game, profile_dir) -> "dict[str, str]":
    """Top-level plugin names the freshly-built filemap.txt deploys, keyed
    {lower: original_name}. Port of gui_qt.plugin.plugin_state._filemap_deployed_plugins
    (kept here so the neutral install layer doesn't import the Qt module).

    A collection's manifest ``plugins`` array doesn't always list every plugin
    that its mods actually ship (FOMOD-conditional plugins, plugins bundled in a
    mod but omitted from the author's list). Those show up in the panel/manual
    sort via this same filemap recovery, so the install-time LOOT sort must feed
    them in too — otherwise they're dropped from plugins.txt and a later manual
    sort re-inserts them, reporting hundreds of "moved" plugins.
    """
    staging = (game.get_effective_mod_staging_path()
               if hasattr(game, "get_effective_mod_staging_path") else None)
    if staging is None:
        return {}
    fm = staging.parent / "filemap.txt"
    if not fm.is_file():
        return {}
    exts = tuple(e.lower() for e in (getattr(game, "plugin_extensions", []) or [])) \
        or (".esp", ".esm", ".esl")
    found: "dict[str, str]" = {}
    try:
        # surrogateescape: filemap.txt paths derive from on-disk filenames that
        # may contain non-UTF-8 bytes (decoded to surrogate code points); a
        # plain utf-8 read would crash on them.
        for line in fm.read_text(encoding="utf-8",
                                 errors="surrogateescape").splitlines():
            if "\t" not in line:
                continue
            rel_path = line.split("\t", 1)[0].replace("\\", "/")
            if "/" in rel_path:
                continue   # top-level plugins only (matches deploy layout)
            low = rel_path.lower()
            if low.endswith(exts):
                found.setdefault(low, rel_path)
    except OSError:
        pass
    return found


def _on_disk_plugin_names(game) -> "set[str]":
    """Lowercase filenames of plugin files present on disk outside the filemap:
    each staged mod's root, overwrite/ (+ overwrite/Data) and the game Data dir
    (+ its _Core swap-deploy variant). Complements _filemap_deployed_plugins as
    evidence that a manifest-listed plugin was actually installed — the filemap
    is only rebuilt at Step 3c when LOOT is enabled, so it can be missing or
    stale here. Mod roots only (no recursion): a plugin nested deeper that still
    deploys top-level always appears in a fresh filemap, and load_plugins'
    deployed-plugin recovery re-adds any such miss on the next reload."""
    exts = tuple(e.lower() for e in (getattr(game, "plugin_extensions", []) or ())) \
        or (".esp", ".esm", ".esl")
    found: "set[str]" = set()

    def _scan_flat(d: Path) -> None:
        try:
            for entry in d.iterdir():
                if entry.is_file() and entry.name.lower().endswith(exts):
                    found.add(entry.name.lower())
        except OSError:
            pass

    staging = (game.get_effective_mod_staging_path()
               if hasattr(game, "get_effective_mod_staging_path") else None)
    if staging is not None and staging.is_dir():
        try:
            for mod_dir in staging.iterdir():
                if mod_dir.is_dir():
                    _scan_flat(mod_dir)
        except OSError:
            pass
        overwrite_dir = staging.parent / "overwrite"
        _scan_flat(overwrite_dir)
        _scan_flat(overwrite_dir / "Data")
    data_dir = (game.get_vanilla_plugins_path()
                if hasattr(game, "get_vanilla_plugins_path") else None)
    if data_dir is not None:
        _scan_flat(data_dir)
        _scan_flat(data_dir.parent / (data_dir.name + "_Core"))
    return found


# ---------------------------------------------------------------------------
# Bundled assets (Step 2c). Ported from _run_install 3771-3888.
# ---------------------------------------------------------------------------
def _install_bundled_assets(game, api, profile_dir, staging_path, collection_schema,
                            schema_mods, download_link_path, revision_number,
                            collection_slug, staging_lower_map, install_order, log,
                            _set_status, stale: "set[str] | None" = None,
                            missing: "list[str] | None" = None) -> "tuple[int, int]":
    """Returns ``(installed, skipped)`` — skipped counts bundled assets missing
    from the archive or that failed to copy (Tk counted these in the final
    "(N skipped)" summary). ``stale``: folders an update replaces, which don't
    count as already installed; None outside an update. ``missing`` collects the
    names of the mods that aren't in the archive."""
    bundle_schema_mods = [
        m for m in schema_mods
        if (m.get("source") or {}).get("type", "").lower() == "bundle"]
    if not (bundle_schema_mods and download_link_path):
        return 0, 0
    installed = 0
    skipped = 0
    _scratch_root = get_download_cache_dir_for_game(getattr(game, "name", "") or "")
    bundle_extract_dir = _tf.mkdtemp(prefix="mosaic_bundle_", dir=str(_scratch_root))
    try:
        _slug = (collection_slug or "").strip()
        _rev = int(revision_number) if revision_number is not None else "x"
        _cached_archive = _scratch_root / f"{_slug}_rev{_rev}.7z"
        cj_full: dict = {}
        if _slug and _cached_archive.is_file():
            _set_status(f"Extracting cached collection archive for "
                        f"{len(bundle_schema_mods)} bundled mod(s)…")
            log(f"Collection install: reusing cached archive {_cached_archive}")
            try:
                import py7zr as _py7zr_local
                with _py7zr_local.SevenZipFile(str(_cached_archive), mode="r") as arc:
                    arc.extractall(path=bundle_extract_dir)
                _cj_path = Path(bundle_extract_dir) / "collection.json"
                if _cj_path.is_file():
                    cj_full = json.loads(_cj_path.read_text(encoding="utf-8"))
            except Exception as exc:
                log(f"Collection install: cached archive extract failed ({exc}) — re-downloading")
                cj_full = {}
        if not cj_full:
            _set_status(f"Downloading collection archive for "
                        f"{len(bundle_schema_mods)} bundled mod(s)…")
            cj_full = api.get_collection_archive_full(
                download_link_path, bundle_extract_dir,
                keep_archive_at=str(_cached_archive) if _slug else None)
        if not cj_full:
            raise RuntimeError("the collection archive could not be read")
        _exprs = _bundled_exprs(bundle_schema_mods)
        _done: "set[tuple[str, str]]" = set()       # (name, folder in archive)
        _folders = _cu.BundleFolders(
            staging_path, _slug, listed=set(staging_lower_map),
            replace=stale or (), exprs=_exprs,
            unclear_titles=_shared_titles(bundle_schema_mods),
            revision=revision_number if stale is not None else None)
        # By casefolded name: the author's Windows doesn't tell case apart.
        _bundled_root = Path(bundle_extract_dir) / "bundled"
        _in_archive = {p.name.casefold(): p for p in _bundled_root.iterdir()
                       if p.is_dir()} if _bundled_root.is_dir() else {}
        _expr_keys = {e.casefold() for e in _exprs}
        _claimed: "set[Path]" = set()               # one archive folder, one mod
        for bm in bundle_schema_mods:
            bm_name = bm.get("name") or ""
            src = bm.get("source") or {}
            file_expr = src.get("fileExpression") or bm_name
            if (bm_name, file_expr) in _done:       # the same mod listed twice
                installed += 1
                continue
            bundle_subdir = _in_archive.get(file_expr.casefold())
            # (Not another entry's own folder: that would pass its files
            # off as this mod.)
            if bundle_subdir is None and bm_name.casefold() not in _expr_keys:
                bundle_subdir = _in_archive.get(bm_name.casefold())
            if bundle_subdir is None or bundle_subdir in _claimed:
                log(f"Collection install: bundled asset '{bm_name}' not found in archive")
                skipped += 1
                if missing is not None and bm_name not in missing:
                    missing.append(bm_name)
                continue
            _claimed.add(bundle_subdir)
            _done.add((bm_name, file_expr))
            mod_name_clean = re.sub(r"[^\w\s\-]", "", bm_name).strip().replace(" ", "_") or file_expr
            mod_name_clean, _existing = _folders.pick(
                bm_name, bundle_subdir.name, mod_name_clean, listed_as=file_expr)
            if _existing:
                log(f"Collection install: bundled '{bm_name}' already installed "
                    f"as '{mod_name_clean}' — skipping")
                install_order.append((-1, mod_name_clean))
                installed += 1
                continue
            _set_status(f"Installing bundled asset: {bm_name}…")
            try:
                dest = staging_path / mod_name_clean
                # The archive folder it really came from (the title, when the
                # manifest's name isn't there): Step 3b goes by that.
                general = {
                    "modname": bm_name, "installationfile": bundle_subdir.name,
                    "fromCollection": _slug, "fromCollectionBundled": "true"}
                if revision_number is not None:
                    general["fromCollectionRevision"] = str(int(revision_number))
                _place_bundled_folder(bundle_subdir, dest, general, log)
                install_order.append((-1, mod_name_clean))
                installed += 1
                log(f"Collection install: installed bundled asset "
                    f"'{bm_name}' → '{mod_name_clean}'")
            except Exception as exc:
                log(f"Collection install: failed to install bundled asset '{bm_name}': {exc}")
                skipped += 1
    finally:
        try:
            _shutil.rmtree(bundle_extract_dir, ignore_errors=True)
        except Exception:
            pass
    return installed, skipped


def _bundled_exprs(schema_mods) -> "set[str]":
    """The archive folders the manifest's bundled mods are listed under."""
    out = set()
    for m in schema_mods:
        src = m.get("source") or {}
        if (src.get("type") or "").lower() == "bundle":
            out.add(src.get("fileExpression") or m.get("name") or "")
    return out - {""}


def _shared_titles(schema_mods) -> "set[str]":
    """Titles that more than one of the bundled mods has."""
    entries = {(m.get("name") or "", (m.get("source") or {}).get("fileExpression") or "")
               for m in schema_mods}
    titles = [t for t, _expr in entries]
    return {t for t in titles if titles.count(t) > 1}


def _place_bundled_folder(src: Path, dest: Path, general: "dict[str, str]", log) -> None:
    """Install a bundled mod as *dest*, with its meta.ini. A folder already there
    (the old version, see ``BundleFolders``) is replaced once the copy is done."""
    from Utils.mods.mod_install import (
        _drop_scratch,
        _folder_id,
        _make_swap_dir,
        _swap_in_staged,
    )
    old = dest if dest.exists() else None
    old_id = _folder_id(old)
    swap_dir = _make_swap_dir(dest.parent)
    try:
        new = swap_dir / "new"
        _shutil.copytree(str(src), str(new))
        cp = _cpi.ConfigParser(interpolation=None)
        cp["General"] = general
        with open(new / "meta.ini", "w", encoding="utf-8") as mf:
            cp.write(mf)
        _swap_in_staged(old, new, dest, swap_dir, old_id=old_id)
    finally:
        _drop_scratch([swap_dir])


# ---------------------------------------------------------------------------
# Step 3b: bundled folders + binary patches + INI tweaks from the cached archive.
# Ported from _install_bundled_from_extracted / _apply_collection_binary_patches
# / _apply_collection_ini_tweaks (+ _ensure_collection_archive_extracted).
# ---------------------------------------------------------------------------
def _ensure_collection_archive_extracted(game, api, collection_slug,
                                         revision_number, download_link_path, log):
    """Return a dir with the extracted collection archive (cached .7z preferred),
    or None. Caller rmtree's the returned dir."""
    slug = (collection_slug or "").strip()
    rev = int(revision_number) if revision_number is not None else "x"
    if not slug:
        return None
    cache_dir = get_download_cache_dir_for_game(getattr(game, "name", "") or "")
    archive_path = cache_dir / f"{slug}_rev{rev}.7z"
    if not archive_path.is_file():
        if not download_link_path:
            log(f"Collection archive: not at {archive_path} and no link — skipping")
            return None
        log(f"Collection archive: not cached, downloading to {archive_path}")
        _fetch_dir = Path(_tf.mkdtemp(prefix="mosaic_bundle_fetch_", dir=str(cache_dir)))
        try:
            cj = api.get_collection_archive_full(
                download_link_path, str(_fetch_dir), keep_archive_at=str(archive_path))
            if not cj or not archive_path.is_file():
                log("Collection archive: fallback download failed")
                return None
        finally:
            _shutil.rmtree(_fetch_dir, ignore_errors=True)
    extract_dir = Path(_tf.mkdtemp(prefix="mosaic_archive_extract_", dir=str(cache_dir)))
    try:
        import py7zr
        with py7zr.SevenZipFile(str(archive_path), mode="r") as arc:
            arc.extractall(path=str(extract_dir))
    except Exception as exc:
        log(f"Collection archive: failed to extract {archive_path}: {exc}")
        _shutil.rmtree(extract_dir, ignore_errors=True)
        return None
    return extract_dir


def _install_bundled_from_extracted(archive_root, modlist_path, staging_path,
                                    collection_slug, revision_number, log,
                                    stale: "set[str] | None" = None,
                                    schema_mods=()) -> "list[str]":
    """Install the archive's bundled folders that aren't installed yet (or are
    *stale*: an update replaces them; None outside one). Returns the installed folder of each."""
    slug = (collection_slug or "").strip()
    rev_str = str(int(revision_number)) if revision_number is not None else ""
    bundled_root = archive_root / "bundled"
    if not bundled_root.is_dir():
        return []
    bundle_folders = [p for p in sorted(bundled_root.iterdir()) if p.is_dir()]
    if not bundle_folders:
        return []
    log(f"Collection bundled-cache: installing {len(bundle_folders)} bundled folder(s)")
    try:
        listed = {e.name.lower() for e in read_modlist(modlist_path)} \
            if modlist_path.is_file() else set()
    except Exception:
        listed = set()
    folders = _cu.BundleFolders(staging_path, slug, listed=listed, replace=stale or (),
                                exprs={p.name for p in bundle_folders},
                                listed_exprs=_bundled_exprs(schema_mods),
                                # Step 2c did the listed ones: what still has such
                                # a title is an old copy it had no replacement for.
                                unclear_titles={m.get("name") or "" for m in schema_mods},
                                revision=revision_number if stale is not None else None)
    new_mod_names: list[str] = []
    for src_folder in bundle_folders:
        raw_name = src_folder.name
        clean = _re.sub(r"[^\w\s\-]", "", raw_name).strip().replace(" ", "_") or raw_name
        clean, existing_folder = folders.pick(raw_name, raw_name, clean)
        if existing_folder:
            new_mod_names.append(clean)
            continue
        dest = staging_path / clean
        general = {"modname": raw_name, "installationfile": raw_name,
                   "fromCollection": slug, "fromCollectionBundled": "true"}
        if rev_str:
            general["fromCollectionRevision"] = rev_str
        _place_bundled_folder(src_folder, dest, general, log)
        new_mod_names.append(clean)
        log(f"Collection bundled-cache: installed '{raw_name}' → '{clean}'")
    if new_mod_names and modlist_path.is_file():
        try:
            existing = read_modlist(modlist_path)
            existing_lower = {e.name.lower() for e in existing}
            prepend = [ModEntry(name=n, enabled=True, locked=False)
                       for n in new_mod_names if n.lower() not in existing_lower]
            if prepend:
                write_modlist(modlist_path, prepend + existing)
                log(f"Collection bundled-cache: prepended {len(prepend)} bundled mod(s)")
        except Exception as exc:
            log(f"Collection bundled-cache: modlist update failed: {exc}")
    return new_mod_names


def _apply_collection_binary_patches(archive_root, collection_schema, staging_path,
                                     install_results, collection_slug,
                                     revision_number, log, user_versions=()) -> int:
    """Returns how many patches failed in a way another try can fix. Not counted: a
    malformed patch, one made for another version of the file, or one the archive
    lacks -- those stay that way."""
    from Utils.collections.collection_patches import apply_collection_patches
    staging_lower = ({p.name.lower(): p.name for p in staging_path.iterdir() if p.is_dir()}
                     if staging_path.exists() else {})

    def _folder_for(schema_entry):
        folder = _installed_folder(schema_entry)
        if folder and _cu.is_users_own(staging_path / folder):
            log(f"Collection patches: '{folder}' not patched: it is your own mod")
            return None
        return folder

    def _installed_folder(schema_entry):
        src = schema_entry.get("source") or {}
        fid = src.get("fileId")
        if fid is not None:
            if int(fid) in user_versions:
                log(f"Collection patches: '{schema_entry.get('name')}' not patched: "
                    "you have your own version of it")
                return None
            folder = install_results.get(int(fid))
            if folder:
                return folder
        schema_name = schema_entry.get("name") or ""
        if schema_name:
            return staging_lower.get(schema_name.lower())
        return None

    slug = (collection_slug or "").strip()
    rev_str = str(int(revision_number)) if revision_number is not None else None
    result = apply_collection_patches(
        archive_root=archive_root, collection_schema=collection_schema,
        staging_path=staging_path, mod_folder_for=_folder_for, log_fn=log,
        collection_slug=slug, collection_revision=rev_str)
    if (result.applied or result.crc_mismatch or result.missing_diff
            or result.missing_target or result.failed):
        log(f"Collection patches: applied={result.applied}, "
            f"crc_mismatch={result.crc_mismatch}, missing_diff={result.missing_diff}, "
            f"missing_target={result.missing_target}, failed={result.failed}")
    return result.retryable


def _apply_collection_ini_tweaks(archive_root, profile_dir, game, log):
    from Utils.collections.collection_ini_tweaks import (
        GAME_INI_TARGETS,
        apply_collection_ini_tweaks,
        has_usable_tweaks,
    )
    try:
        from Games.Bethesda.bethesda_ini import (
            _read_ini_key,
            _set_ini_key,
        )
    except (OSError, MemoryError):
        raise                               # may work next time: the caller retries
    except Exception as exc:
        log(f"Collection INI tweaks: INI helpers unavailable ({exc}) — skipped")
        return
    game_name = getattr(game, "name", "") or ""
    allowed_targets = GAME_INI_TARGETS.get(game_name)
    # Before the INI folders are looked up: with nothing to apply, a problem
    # there is no reason to keep an update open.
    if not has_usable_tweaks(archive_root, allowed_targets):
        log("Collection INI tweaks: none for this game")
        return
    prefix_ini_dir = None
    get_mygames = getattr(game, "_mygames_path", None)
    if callable(get_mygames):
        try:
            prefix_ini_dir = get_mygames(strict=True)
        except (OSError, MemoryError):
            raise
        except Exception:
            prefix_ini_dir = None

    if getattr(game, "profile_ini_files", False):
        # Already opted into per-profile INI files (Settings > Configure
        # Game) — apply to this profile's own managed copy, same as always;
        # the deploy-time symlink step links it into the prefix.
        ini_target_dir = profile_dir
        profile_name = profile_dir.name
        get_ini_dir = getattr(game, "_profile_ini_dir", None)
        if callable(get_ini_dir):
            try:
                ini_target_dir = get_ini_dir(profile_name)
                ini_target_dir.mkdir(parents=True, exist_ok=True)
            except (OSError, MemoryError):
                raise
            except Exception as exc:
                log(f"Collection INI tweaks: could not resolve profile 'ini files' "
                    f"folder ({exc}) — using profile root")
                ini_target_dir = profile_dir
    elif prefix_ini_dir is not None:
        # Not using per-profile INI files — apply straight to the one live
        # INI every profile already shares. Whether to manage INIs per
        # profile is the user's call (Settings), not something a collection
        # should flip on as a side effect of shipping an INI Tweaks folder.
        ini_target_dir = prefix_ini_dir
    else:
        log("Collection INI tweaks: prefix path not available — skipped")
        return

    result = apply_collection_ini_tweaks(
        archive_root=archive_root, profile_dir=ini_target_dir,
        prefix_ini_dir=prefix_ini_dir, set_ini_key=_set_ini_key,
        read_ini_key=_read_ini_key, log_fn=log, allowed_targets=allowed_targets,
        game_root=(game.get_game_path() if hasattr(game, "get_game_path") else None))
    if result.files_processed or result.skipped:
        log(f"Collection INI tweaks: files={result.files_processed}, "
            f"added={result.keys_added}, changed={result.keys_changed}, "
            f"unchanged={result.keys_unchanged}, skipped={result.skipped}")


def _run_step3b(game, api, profile_dir, staging_path, collection_schema,
                download_link_path, collection_slug, revision_number,
                install_results, log,
                stale: "set[str] | None" = None, user_versions=()) -> "list[str] | None":
    """Install bundled folders + apply binary patches + INI tweaks from the cached
    collection archive. Runs after modlist is written, before LOOT. Returns the
    folders of the archive's bundled mods, None when any part failed and is worth
    another try (or the archive couldn't be read)."""
    archive_root = _ensure_collection_archive_extracted(
        game, api, collection_slug, revision_number, download_link_path or "", log)
    if archive_root is None:
        return None
    modlist_path = profile_dir / "modlist.txt"
    shipped: "list[str] | None" = None
    try:
        try:
            shipped = _install_bundled_from_extracted(
                archive_root, modlist_path, staging_path, collection_slug,
                revision_number, log, stale, collection_schema.get("mods") or ())
        except Exception as exc:
            log(f"Collection install: bundled step failed: {exc}")
        try:
            failed = _apply_collection_binary_patches(
                archive_root, collection_schema, staging_path, install_results,
                collection_slug, revision_number, log, user_versions)
            if failed:
                shipped = None
        except Exception as exc:
            log(f"Collection install: patches step failed: {exc}")
            if isinstance(exc, (OSError, MemoryError)):
                shipped = None
        try:
            _apply_collection_ini_tweaks(archive_root, profile_dir, game, log)
        except Exception as exc:
            log(f"Collection install: INI tweaks step failed: {exc}")
            if isinstance(exc, (OSError, MemoryError)):
                shipped = None
    finally:
        _shutil.rmtree(archive_root, ignore_errors=True)
    return shipped


# ---------------------------------------------------------------------------
# Append reconcile (ported; used only on the append path — not yet wired by Qt).
# ---------------------------------------------------------------------------
def _append_reconcile_modlist(modlist_path, install_order, pre_existing, log):
    """Re-apply the collection's load order but only reposition mods newly
    installed by this run; every pre-existing mod keeps its position + state.
    Ported from CollectionsDialog._append_reconcile_modlist."""
    try:
        existing = read_modlist(modlist_path) if modlist_path.is_file() else []
    except Exception:
        existing = []
    _ord = [(k, f) for k, f in install_order]
    _new_names = {f for _, f in _ord if f.lower() not in pre_existing}
    # Keep pre-existing entries where they are; drop the freshly-installed ones
    # so we can reinsert them in collection order.
    kept = [e for e in existing if e.name not in _new_names]
    new_entries = [ModEntry(name=f, enabled=True, locked=False)
                   for _, f in sorted(_ord, key=lambda x: x[0])
                   if f in _new_names]
    # Insert the new mods at the top (highest priority) preserving kept order.
    write_modlist(modlist_path, new_entries + kept)
    log(f"Collection append: placed {len(new_entries)} new mod(s), "
        f"preserved {len(kept)} existing entrie(s)")


def _save_profile_manifest(profile_dir: Path, collection_schema: dict, log) -> None:
    try:
        write_atomic_text(profile_dir / "collection.json",
                          json.dumps(collection_schema, indent=2))
        log(f"Collection install: saved manifest to {profile_dir / 'collection.json'}")
    except Exception as exc:
        log(f"Collection install: could not save manifest: {exc}")


def _read_plugin_lists(game, profile_dir: Path) -> "tuple[list, list]":
    """The profile's plugins.txt entries and loadorder.txt names."""
    from Utils.plugins.plugins import read_loadorder, read_plugins
    try:
        return (read_plugins(profile_dir / "plugins.txt",
                             star_prefix=getattr(game, "plugins_use_star_prefix", True)),
                read_loadorder(profile_dir / "loadorder.txt"))
    except Exception:
        return [], []


def _restore_plugin_lists(game, profile_dir: Path, before: "tuple[list, list]") -> None:
    """Put back the plugins this run dropped from plugins.txt / loadorder.txt (a
    deferred FOMOD gets a list of the collection's own plugins only), in their
    old order; what the run added follows."""
    now_plugins, now_order = _read_plugin_lists(game, profile_dir)
    old_plugins, old_order = before
    if old_plugins:
        had = {e.name.lower() for e in old_plugins}
        write_plugins(profile_dir / "plugins.txt",
                      old_plugins + [e for e in now_plugins if e.name.lower() not in had],
                      star_prefix=getattr(game, "plugins_use_star_prefix", True))
    if old_order:
        had = {n.lower() for n in old_order}
        write_loadorder(profile_dir / "loadorder.txt",
                        [PluginEntry(name=n, enabled=True) for n in
                         old_order + [n for n in now_order if n.lower() not in had]])


def _plugin_names_in(game, staging_path: Path, folders) -> "set[str]":
    exts = {e.lower() for e in (getattr(game, "plugin_extensions", None) or ())}
    out: "set[str]" = set()
    for name in folders if exts else ():
        folder = staging_path / name
        if folder.is_dir():
            out |= {f.name.lower() for f in folder.iterdir() if f.suffix.lower() in exts}
    return out


def _finish_update_removals(game, profile_dir, staging_path, plan, install_order,
                            installed_fids, plugins_before, log, *,
                            stopped: bool) -> None:
    """Remove the old mods whose replacements are in and write the modlist; every
    other old mod keeps its folder and its place."""
    from Utils.mods.mod_remove import remove_mods
    written = {f for _, f in install_order}
    if plugins_before is not None:
        try:
            _restore_plugin_lists(game, profile_dir, plugins_before)
        except Exception as exc:
            log(f"Collection update: restoring plugins.txt failed: {exc}")
    going = _cu.replaced_folders(plan, staging_path, written, installed_fids)
    if going:
        log(f"Collection update: removing {len(going)} old mod folder(s): "
            f"{', '.join(going)}")
        remove_mods(game, profile_dir, going, log_fn=log,
                    keep_plugins=_plugin_names_in(game, staging_path, written))
    kept = [n for n in plan.replace if n not in written and n not in going]
    if kept:
        log(f"Collection update: kept the installed version of {len(kept)} mod(s) whose "
            f"new version isn't in: {', '.join(kept)}")
    moved = {n.lower() for n in (*going, *(n for n in plan.folders if n in written))}
    snapshot = [e for e in plan.snapshot if e.is_separator or e.name.lower() not in moved]
    try:
        install_order.sort(key=lambda x: x[0])
        modlist_path = profile_dir / "modlist.txt"
        if modlist_path.is_file():
            _reconcile_update_modlist(modlist_path, install_order, snapshot, log)
            if stopped:
                _sync_root_companions(modlist_path, install_order, log)
    except Exception as exc:
        log(f"Collection update: reconcile modlist failed: {exc}")


def _finish_complete_update(game, profile_dir, staging_path, plan, present, log, *,
                            unresolved=()) -> None:
    """What waits until everything the new revision needs is in: remove the mods
    it doesn't have, and enable the rest (a finished update never leaves a mod
    disabled)."""
    from Utils.mods.mod_remove import remove_mods
    going = _cu.dropped_folders(plan, staging_path, present, unresolved)
    if going:
        log(f"Collection update: removing {len(going)} mod folder(s) the new revision "
            f"doesn't have: {', '.join(going)}")
        remove_mods(game, profile_dir, going, log_fn=log,
                    keep_plugins=_plugin_names_in(game, staging_path, present))
    modlist_path = profile_dir / "modlist.txt"
    if modlist_path.is_file():
        entries = [e for e in read_modlist(modlist_path)
                   if e.is_separator or e.name not in going]
        for e in entries:
            if not e.is_separator:
                e.enabled = True
        write_modlist(modlist_path, entries)


def _reconcile_update_modlist(modlist_path, install_order, snapshot, log):
    """Rebuild modlist.txt after a collection UPDATE install.

    Preserves separators and the user's existing load order for mods that are
    still in the new revision. New mods (installed during this run that weren't
    in the pre-update snapshot) are inserted relative to their schema-defined
    neighbours; mods with no schema position go at the top of the list.

    ``install_order`` is the sorted list of ``(schema_pos, folder_name)`` pairs
    the installer produced. ``snapshot`` is the modlist from before the update
    minus the mods it removed or replaced. Port of
    ``CollectionsDialog._reconcile_update_modlist``."""

    # Existing snapshot folder names (non-separator) — the mods staying put.
    snapshot_folder_lower: set[str] = {
        e.name.lower() for e in snapshot if not e.is_separator
    }

    # Partition install_order into "already in snapshot" (no-op, order preserved)
    # vs "new" (need insertion).
    new_folders: "list[tuple[int, str]]" = [
        (pos, folder) for pos, folder in install_order
        if folder.lower() not in snapshot_folder_lower
    ]

    # Split new folders by whether they have a defined schema position.
    unplaced: "list[str]" = []
    placeable: "list[tuple[int, str]]" = []
    for pos, folder in new_folders:
        if pos < 0:
            unplaced.append(folder)
        else:
            placeable.append((pos, folder))
    placeable.sort(key=lambda x: x[0])

    result: list = list(snapshot)  # copy
    sorted_io = sorted(install_order, key=lambda x: x[0])

    def _find_result_index(folder_lower: str) -> int:
        for i, e in enumerate(result):
            if not e.is_separator and e.name.lower() == folder_lower:
                return i
        return -1

    for pos, folder in placeable:
        # Right neighbour: first folder in sorted_io with pos > this pos that is
        # currently present in result (and not this same folder).
        insert_idx = None
        for npos, nfolder in sorted_io:
            if npos <= pos or nfolder == folder:
                continue
            idx = _find_result_index(nfolder.lower())
            if idx >= 0:
                insert_idx = idx
                break
        if insert_idx is None:
            # Left neighbour: last folder with pos < this pos in result.
            left_candidates = [
                (npos, nfolder) for npos, nfolder in sorted_io
                if npos < pos and nfolder != folder
            ]
            for npos, nfolder in sorted(left_candidates, key=lambda x: -x[0]):
                idx = _find_result_index(nfolder.lower())
                if idx >= 0:
                    insert_idx = idx + 1
                    break
        if insert_idx is None:
            insert_idx = 0
        result.insert(insert_idx, ModEntry(name=folder, enabled=True, locked=False))

    # Unplaced (no schema position) go at the very top.
    for folder in reversed(unplaced):
        result.insert(0, ModEntry(name=folder, enabled=True, locked=False))

    write_modlist(modlist_path, result)
    log(f"Collection update: reconciled modlist.txt "
        f"({len(snapshot)} preserved, {len(placeable)} inserted, "
        f"{len(unplaced)} unplaced at top)")
