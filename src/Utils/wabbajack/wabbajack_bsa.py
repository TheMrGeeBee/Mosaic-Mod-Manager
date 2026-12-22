"""Builds the BSA/BA2 archive a Wabbajack ``CreateBSA`` directive describes.

Wabbajack records the curator's original archive instead of shipping it:
the directive's ``State`` carries the header (BSA version, archive and file
flags; or BA2 version, type and name-table flag) and ``FileStates`` lists
every file inside it with its per-file settings (a BSA file's
``FlipCompression``; a BA2 file's flags, hashes and compression, or a
texture's dimensions, format and chunk layout). The loose files themselves
are produced by earlier directives into ``TEMP_BSA_FILES/<TempID>/``; this
module packs them back up with :func:`bsa_writer.write_bsa_entries` /
:func:`ba2_writer.write_ba2_entries`.

The result has the same structure and contents as the original, but is
generally not byte-identical: Wabbajack compresses with .NET libraries whose
zlib/LZ4 output differs from Python's. The install pipeline therefore checks
each input as it builds it. This includes DDS layout checks for transformed
textures, whose encoded bytes can also differ from the original's.

Field names follow Wabbajack's serialised ``BSAState``/``BSAFileState`` and
``BA2State``/``BA2FileEntryState``/``BA2DX10EntryState`` models; like the
rest of this package they haven't been checked against a real modlist from
this sandbox. Starfield's BA2 versions 2 and 3 (zlib or LZ4) are; Morrowind
(TES3) BSAs and PS4 (GNMF) BA2s aren't -- :func:`support_problem` names them
so preflight can refuse the modlist up front.
"""
from __future__ import annotations

from pathlib import Path

from Utils.archives.ba2_writer import (
    Ba2Chunk,
    Ba2GeneralEntry,
    Ba2TextureEntry,
    Ba2WriteError,
    write_ba2_entries,
)
from Utils.archives.bsa_writer import BsaEntry, BsaWriteError, write_bsa_entries

from .wabbajack_manifest import CreateBSADirective

_BSA_VERSIONS = (103, 104, 105)
_BA2_VERSIONS = (1, 7, 8, 2, 3)
_BA2_COMPRESSION = {0: 0, 3: 3, "zlib": 0, "lz4": 3}
_BA2_TYPES = {0: "GNRL", 1: "DX10", 2: "GNMF", "GNRL": "GNRL", "DX10": "DX10", "GNMF": "GNMF"}


class ArchiveBuildError(Exception):
    """The archive couldn't be built; the message is safe to show."""


def _kind(d: dict) -> str:
    """Bare lowercase ``$type`` name: ``"BSAState, Compression.BSA"`` -> ``"bsastate"``."""
    return str(d.get("$type", "")).split(",", 1)[0].split(".")[-1].strip().lower()


def _state(directive: CreateBSADirective) -> dict:
    state = directive.raw.get("State")
    return state if isinstance(state, dict) else {}


def _ba2_type(state: dict) -> str:
    raw = state.get("Type", 0)
    return _BA2_TYPES.get(raw if isinstance(raw, int) else str(raw).upper(), str(raw))


def _ba2_compression(state: dict) -> "int | None":
    raw = state.get("Compression", 0)
    return _BA2_COMPRESSION.get(raw if isinstance(raw, int) else str(raw).lower())


def support_problem(directive: CreateBSADirective) -> "str | None":
    """Why this archive can't be built, or ``None`` if it can."""
    state = _state(directive)
    kind = _kind(state)
    if kind == "bsastate":
        version = int(state.get("Version") or 0)
        return None if version in _BSA_VERSIONS else f"BSA version {version}"
    if kind == "ba2state":
        version, ba2_type = int(state.get("Version") or 0), _ba2_type(state)
        if ba2_type not in ("GNRL", "DX10"):
            return f"{ba2_type} BA2 (console format)"
        if version not in _BA2_VERSIONS:
            return f"BA2 version {version}"
        if version == 3 and _ba2_compression(state) is None:
            return f"BA2 compression {state.get('Compression')!r}"
        return None
    if kind == "tes3state":
        return "Morrowind-format BSA"
    return f"unknown archive format ({state.get('$type') or 'no type'})"


def _file_states(directive: CreateBSADirective) -> "list[dict]":
    """The archive's file entries in order. Anything that isn't a list of
    entries fails the archive: skipping an entry would build it a file short
    and still report it built."""
    raw = directive.raw.get("FileStates")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ArchiveBuildError("the archive's file list isn't a list")
    bad = sum(1 for s in raw if not isinstance(s, dict))
    if bad:
        raise ArchiveBuildError(f"{bad} of the archive's file entries aren't entries")
    return sorted(raw, key=lambda s: int(s.get("Index") or 0))


def _source(temp_root: Path, directive: CreateBSADirective, fs: dict) -> "tuple[str, Path]":
    rel = str(fs.get("Path") or "").replace("\\", "/").strip("/")
    if not rel:
        raise ArchiveBuildError("an archive entry has no path")
    src = temp_root / directive.temp_id / rel
    if not src.is_file():
        raise ArchiveBuildError(f"missing file for the archive: {rel}")
    return rel, src


def _opt_int(fs: dict, key: str) -> "int | None":
    value = fs.get(key)
    return None if value is None else int(value)


def input_sizes(directive: CreateBSADirective,
                temp_root: Path) -> "tuple[int, int, int]":
    """``(biggest file, file count, texture chunk count)`` of what goes into
    the archive (a file not there yet counts as 0 bytes). The writers hold one
    file at a time and a small table entry per file and per chunk, so memory
    use follows these, not the archive's size.

    Only an estimate for scheduling, so it never raises: whatever it can't
    read counts as nothing, and :func:`build_archive` reports the problem."""
    try:
        return _input_sizes(directive, temp_root)
    except Exception:
        return 0, 0, 0


def _input_sizes(directive: CreateBSADirective,
                 temp_root: Path) -> "tuple[int, int, int]":
    raw = directive.raw.get("FileStates") if isinstance(directive.raw, dict) else None
    states = [fs for fs in raw if isinstance(fs, dict)] if isinstance(raw, list) else []
    chunks = sum(len(fs["Chunks"]) for fs in states if isinstance(fs.get("Chunks"), list))
    temp_id = directive.temp_id
    base = Path(temp_root) / temp_id if isinstance(temp_id, str) and temp_id else None
    largest = 0
    if base is None:
        return 0, len(states), chunks
    for fs in states:
        rel = str(fs.get("Path") or "").replace("\\", "/").strip("/")
        if not rel:
            continue
        try:
            largest = max(largest, (base / rel).stat().st_size)
        except (OSError, ValueError):
            pass
    return largest, len(states), chunks


def build_archive(directive: CreateBSADirective, temp_root: Path, dest: Path) -> None:
    """Pack ``temp_root/<TempID>/`` into ``dest`` as the directive's
    ``State``/``FileStates`` describe. Raises :class:`ArchiveBuildError`,
    also for a malformed description (a non-number Index or size, Chunks
    that aren't a list, ...): that fails this archive, not the install."""
    try:
        _build_archive(directive, temp_root, dest)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
        raise ArchiveBuildError(
            f"the modlist's description of this archive is malformed ({exc})") from exc


def _build_archive(directive: CreateBSADirective, temp_root: Path, dest: Path) -> None:
    problem = support_problem(directive)
    if problem is not None:
        raise ArchiveBuildError(f"can't build a {problem}")
    if not directive.temp_id:
        raise ArchiveBuildError("the directive has no TempID")
    state = _state(directive)
    file_states = _file_states(directive)
    dest.parent.mkdir(parents=True, exist_ok=True)

    try:
        if _kind(state) == "bsastate":
            archive_flags = int(state.get("ArchiveFlags") or 0)
            default_compress = bool(archive_flags & 0x4)
            entries = []
            for fs in file_states:
                rel, src = _source(temp_root, directive, fs)
                entries.append(BsaEntry(rel, src, default_compress != bool(fs.get("FlipCompression"))))
            write_bsa_entries(dest, entries, version=int(state["Version"]),
                              archive_flags=archive_flags,
                              file_flags=int(state.get("FileFlags") or 0))
            return

        ba2_type = _ba2_type(state)
        entries = []
        for fs in file_states:
            rel, src = _source(temp_root, directive, fs)
            if ba2_type == "GNRL":
                entries.append(Ba2GeneralEntry(
                    rel, src, compress=bool(fs.get("Compressed")),
                    flags=int(fs.get("Flags", 0x00100100) or 0),
                    name_hash=_opt_int(fs, "NameHash"), dir_hash=_opt_int(fs, "DirHash"),
                    ext=fs.get("Extension")))
            else:
                chunks = tuple(
                    Ba2Chunk(int(c.get("FullSz") or 0), int(c.get("StartMip") or 0),
                             int(c.get("EndMip") or 0), bool(c.get("Compressed")))
                    for c in (fs.get("Chunks") or []))
                entries.append(Ba2TextureEntry(
                    rel, src, height=int(fs.get("Height") or 0), width=int(fs.get("Width") or 0),
                    num_mips=int(fs.get("NumMips") or 0),
                    dxgi_format=int(fs.get("PixelFormat") or 0), chunks=chunks,
                    unk8=int(fs.get("Unk8") or 0),
                    chunk_header_len=int(fs.get("ChunkHdrLen") or 24),
                    # Newer modlists split the record's last two bytes into
                    # IsCubeMap and TileMode (8); older ones had one u16 (2048).
                    tile_mode=int(fs.get("TileMode", 2048) or 0),
                    is_cubemap=_opt_int(fs, "IsCubeMap"),
                    name_hash=_opt_int(fs, "NameHash"), dir_hash=_opt_int(fs, "DirHash")))
        version = int(state.get("Version") or 1)
        write_ba2_entries(dest, entries, archive_type=ba2_type,
                          version=version,
                          name_table=bool(state.get("HasNameTable", True)),
                          unknown1=int(state.get("Unknown1", 1) or 0),
                          unknown2=int(state.get("Unknown2", 0) or 0),
                          compression=(_ba2_compression(state) or 0) if version == 3 else 0)
    except (BsaWriteError, Ba2WriteError) as exc:
        raise ArchiveBuildError(str(exc)) from exc
