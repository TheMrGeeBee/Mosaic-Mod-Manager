"""Building a missing archive's files from an identical copy in another archive.

A modlist names one archive per file, by hash. When that archive can't be
had any more -- its download page now serves a newer release -- every file
built from it fails, even when the list's *other* archives hold the very
same bytes. Real case (Fashionista - Steam 3.0.2): 313 files come from
BLOODLINES_EXTREME_2.2.11.zip, which ModDB no longer serves, and all but one
of them are byte-identical in BLOODLINES_EXTREME_v2.2.12.zip, which the same
list also uses.

For each archive the install couldn't get, :func:`fill_missing_archives`
looks inside the list's *related* archives that are on disk (same download
page, same Nexus mod, or the same name apart from the version) and points
each of the missing archive's directives at a member with the hash it
needs: the file itself for a plain copy, the patch's source (``FromHash``)
for a patched file. Nothing unverified gets in: the hashes decide, and the
build still checks every file it writes. Real Wabbajack doesn't do this; it
stops on the missing archive.

Only direct members are matched (an ``ArchiveHashPath`` of two hops), and
texture transforms are left alone.
"""
from __future__ import annotations

import os
import re
import shutil
import zipfile
from pathlib import Path
from typing import Callable

from . import wabbajack_hash
from .wabbajack_manifest import (
    Archive,
    FromArchiveDirective,
    NexusState,
    PatchedFromArchiveDirective,
)

_CHUNK = 4 << 20
_VERSION = re.compile(r"v?\d+(?:[._-]\d+)*", re.IGNORECASE)


def _stem(name: str) -> str:
    """A name without its extension, version numbers and punctuation:
    ``BLOODLINES_EXTREME_2.2.11.zip`` and ``BLOODLINES_EXTREME_v2.2.12.zip``
    both give ``bloodlinesextreme``."""
    base = Path(name or "").stem
    base = _VERSION.sub("", base)
    return re.sub(r"[^a-z]", "", base.lower())


def _source_key(archive: Archive) -> "tuple | None":
    state = archive.state
    if isinstance(state, NexusState) and state.mod_id:
        return ("nexus", (state.game_name or "").lower(), int(state.mod_id))
    url = (getattr(state, "url", "") or "").split()
    return ("url", url[0]) if url else None


def related(missing: Archive, other: Archive) -> bool:
    """Whether ``other`` is worth looking inside for ``missing``'s files:
    the same download page or Nexus mod, or the same name but for the
    version."""
    if not other.hash or other.hash == missing.hash:
        return False
    key = _source_key(missing)
    if key is not None and key == _source_key(other):
        return True
    stem = _stem(missing.name)
    return len(stem) >= 4 and stem == _stem(other.name)


def _wanted_hash(directive) -> str:
    """The hash the member a directive reads must have."""
    if isinstance(directive, PatchedFromArchiveDirective):
        return str((directive.raw or {}).get("FromHash") or "")
    if isinstance(directive, FromArchiveDirective):
        return directive.hash
    return ""


def _hash_stream(fh) -> str:
    h = wabbajack_hash.StreamingHash()
    while chunk := fh.read(_CHUNK):
        h.update(chunk)
    return h.b64()


def member_hashes(path: Path, scratch: Path, log: Callable[[str], None],
                  cancel=None) -> "dict[str, str]":
    """``{Wabbajack hash: member path}`` for every file in the archive at
    ``path``. A zip is read in place; anything else is extracted into
    ``scratch`` with Mosaic's regular extractor, hashed, and removed."""
    found: "dict[str, str]" = {}
    if path.suffix.lower() == ".zip":
        try:
            with zipfile.ZipFile(path) as zf:
                for info in zf.infolist():
                    if cancel is not None and cancel.is_set():
                        return found
                    if info.is_dir():
                        continue
                    try:
                        with zf.open(info) as fh:
                            found.setdefault(_hash_stream(fh), info.filename)
                    except NotImplementedError:
                        raise       # a compression zipfile can't read: extract instead
                    except Exception:
                        # Encrypted, damaged (CRC, zlib, truncated): this member
                        # can't stand in for anything, the others still can.
                        continue
            return found
        except (zipfile.BadZipFile, NotImplementedError, OSError):
            found.clear()       # an unusual zip: extract it like the others
    from Utils.mods.mod_install import _extract_archive
    dest = scratch / path.name
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True, exist_ok=True)
    try:
        try:
            if not _extract_archive(str(path), str(dest), log, cancel=cancel):
                return found
        except Exception as exc:
            log(f"Wabbajack: couldn't look inside {path.name}: {exc}")
            return found
        for root, _dirs, names in os.walk(dest):
            for name in names:
                if cancel is not None and cancel.is_set():
                    return found
                full = Path(root) / name
                try:
                    with open(full, "rb") as fh:
                        digest = _hash_stream(fh)
                except OSError:
                    continue
                found.setdefault(digest, full.relative_to(dest).as_posix())
        return found
    finally:
        shutil.rmtree(dest, ignore_errors=True)


def fill_missing_archives(directives, archives: "list[Archive]",
                          have: "dict[str, Path]",
                          locate: Callable[[Archive], "Path | None"],
                          scratch: Path, log: Callable[[str], None],
                          cancel=None) -> "dict[str, Path]":
    """Point the directives of archives missing from ``have`` (``{hash:
    path}``, what the install got) at identical members of related archives.

    ``locate`` finds a related archive the install didn't need on disk (the
    download cache). Rewrites ``archive_hash_path`` in place and returns the
    archives it now reads that weren't in ``have``, for the caller to
    register. The rewrites are applied only once every archive has been
    looked at: if this raises, no directive has changed."""
    by_hash = {a.hash: a for a in archives if a.hash}
    waiting: "dict[str, list]" = {}
    for d in directives:
        chain = getattr(d, "archive_hash_path", None)
        if (chain and len(chain) == 2 and chain[0] not in have
                and chain[0] in by_hash and _wanted_hash(d)):
            waiting.setdefault(chain[0], []).append(d)
    added: "dict[str, Path]" = {}
    rewrites: "list[tuple[object, list[str]]]" = []
    outcome: "list[str]" = []
    hashed: "dict[str, dict[str, str]]" = {}
    for missing_hash, todo in waiting.items():
        missing = by_hash[missing_hash]
        filled: "dict[str, int]" = {}
        for other in archives:
            if not todo or (cancel is not None and cancel.is_set()):
                break
            if not related(missing, other):
                continue
            path = have.get(other.hash) or added.get(other.hash) or locate(other)
            if path is None:
                continue
            if other.hash not in hashed:
                log(f"Wabbajack: looking in {other.name} for the files of {missing.name}")
                hashed[other.hash] = member_hashes(Path(path), scratch, log, cancel)
            members = hashed[other.hash]
            still = []
            for d in todo:
                member = members.get(_wanted_hash(d))
                if member is None:
                    still.append(d)
                    continue
                rewrites.append((d, [other.hash, member]))
                filled[other.name] = filled.get(other.name, 0) + 1
                if other.hash not in have:
                    added[other.hash] = Path(path)
            todo[:] = still
        total = sum(filled.values()) + len(todo)
        for name, n in filled.items():
            outcome.append(f"Wabbajack: {missing.name} couldn't be downloaded; {n} of the "
                           f"{total} file(s) it provides are built from identical files "
                           f"in {name}")
        if todo and filled:
            outcome.append(f"Wabbajack: {len(todo)} file(s) from {missing.name} have no "
                           f"identical copy in the modlist's other archives, "
                           f"e.g. {todo[0].to}")
    for d, chain in rewrites:
        d.archive_hash_path = chain
    # Said only now: until the rewrites are applied, none of it is true. And
    # nothing may raise past this point, or the caller would treat the
    # applied rewrites as never made and not register ``added``.
    for line in outcome:
        try:
            log(line)
        except Exception:
            pass
    return added
