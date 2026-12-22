"""Random access to single files inside a Bethesda BSA (v103 / v104 / v105) or BA2
(Fallout 4 / FO4 VR / Fallout 76).

``extract_bsa``/``extract_ba2`` unpack a whole archive; the asset viewers only
ever want one mesh or texture at a time, out of archives holding tens of
thousands of files. ``BsaFile`` reads the table of contents once (dispatching
on the archive's magic bytes) and then decompresses individual files on
demand, whichever format the archive turns out to be.

BSA v103 (Oblivion, and older Fallout 3/NV mods packed with Oblivion-era
tools -- Niv's Spice of Life, JIP Companions Command and Control) and v104
(Skyrim LE, Fallout 3/NV) store files zlib-compressed and share one layout;
only v104 can embed file names in the data (flag 0x100 means something else in
v103). v105 (Skyrim SE) uses LZ4 frames. BA2 (Fallout 4, and Starfield's versions 2/3 with LZ4) has two record shapes —
GNRL (general files, zlib) and DX10 (textures, one zlib chunk per mip,
reassembled into a standalone .dds by _read_dx10). Paths are lowercase with
forward slashes in both formats.
"""

from __future__ import annotations

import struct
import threading
import zlib
from pathlib import Path

import lz4.frame

from Utils.archives.ba2_extract import (
    BA2_ZLIB,
    Ba2ExtractError,
    _make_dds_header,
    inflate_ba2,
    read_ba2_extra_header,
)
from Utils.archives.bsa_reader import decode_ba2_names

_AF_HAS_DIR_NAMES = 0x1
_AF_HAS_FILE_NAMES = 0x2
_AF_COMPRESSED_DEF = 0x4
_AF_EMBED_FILE_NAMES = 0x100
_FILE_COMPRESS_INVERT = 0x40000000
_FILE_SIZE_MASK = 0x3FFFFFFF


# Windows-1252 where it differs from Latin-1 (0x80-0x9F). The five bytes it
# leaves undefined stay as they are, as .NET decodes them.
_CP1252 = {b: bytes([b]).decode("cp1252") for b in range(0x80, 0xA0)
           if b not in (0x81, 0x8D, 0x8F, 0x90, 0x9D)}


# What dx10_info returns of a texture's record.
_DX10_INFO = ("height", "width", "num_mips", "dxgi_format", "is_cubemap")


class BsaReadError(Exception):
    """The archive is unreadable or the requested file isn't in it."""


class BsaFile:
    """An open BSA or BA2 with its file table loaded.

        with BsaFile(path) as bsa:
            for p in bsa.paths(): ...
            data = bsa.read("meshes/armor/iron/m/cuirass_0.nif")

    Archives don't say how their names are encoded; a BSA's are taken as
    Latin-1, a BA2's as decode_ba2_names reads them.
    With *modlist_names* they are spelled as a Wabbajack modlist spells them:
    a BA2's as UTF-8 with U+FFFD for what isn't, a BSA's as Windows-1252. Seen
    in Star Wars Genesis 8.8.5 (byte 0x97 in a BA2 name is U+FFFD there) and
    LoreRim (UTF-8 names in a BSA appear as Windows-1252 text).
    """

    def __init__(self, path: "Path | str", *, modlist_names: bool = False):
        self.path = Path(path)
        self._f = None
        self._files: dict[str, tuple[int, int]] = {}   # BSA only
        self._records: dict[str, dict] = {}             # BA2 only
        self._modlist_names = modlist_names
        # modlist_names only: table key -> (exact spelling, record) of every
        # file with that key; after loading, only the keys several files share,
        # which are then not in the table (see _find).
        self._shared: "dict[str, list[tuple]]" = {}
        self._lock = threading.Lock()      # one shared file handle → serialise reads
        self.version = 0
        self._flags = 0
        self._kind = ""                     # "bsa" or "ba2", set by _load_toc
        self._ba2_type = ""                 # "GNRL" or "DX10", BA2 only
        self._ba2_method = 0                # BA2 compression: 0 zlib, 3 LZ4 (v3)
        try:
            self._f = self.path.open("rb")
            self._load_toc()
        except (OSError, struct.error) as exc:
            self.close()
            raise BsaReadError(f"cannot read {self.path.name}: {exc}") from exc
        except BsaReadError:
            self.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        if self._f is not None:
            self._f.close()
            self._f = None

    # -- table of contents ------------------------------------------------------
    def _load_toc(self):
        f = self._f
        magic = f.read(4)
        if magic == b"BSA\x00":
            self._kind = "bsa"
            self._load_toc_bsa()
        elif magic == b"BTDX":
            self._kind = "ba2"
            self._load_toc_ba2()
        else:
            raise BsaReadError(f"{self.path.name} is not a BSA or BA2 archive")
        self._shared = {k: v for k, v in self._shared.items() if len(v) > 1}
        for key in self._shared:
            del (self._files if self._kind == "bsa" else self._records)[key]

    def _load_toc_bsa(self):
        f = self._f
        (self.version, folder_off, self._flags, folder_count, file_count,
         _folder_names_len, file_names_len, _file_flags) = struct.unpack("<8I", f.read(32))
        if self.version not in (103, 104, 105):
            raise BsaReadError(f"unsupported BSA version {self.version}")
        if not (self._flags & _AF_HAS_DIR_NAMES and self._flags & _AF_HAS_FILE_NAMES):
            raise BsaReadError("archive has no folder/file names")
        f.seek(folder_off)
        rec = 24 if self.version == 105 else 16
        raw = f.read(rec * folder_count)
        counts = [struct.unpack_from("<QI", raw, i * rec)[1] for i in range(folder_count)]
        folders: list[bytes] = []
        specs: list[tuple[int, int]] = []
        for c in counts:
            n = f.read(1)[0]
            folders.append(f.read(n).rstrip(b"\0"))
            for _ in range(c):
                _h, size, off = struct.unpack("<QII", f.read(16))
                specs.append((size, off))
        names = f.read(file_names_len).split(b"\0")
        if len(names) < file_count:
            raise BsaReadError("file-name block is shorter than the file count")
        i = 0
        for folder, c in zip(folders, counts):
            for _ in range(c):
                self._add(self._files, folder + b"/" + names[i] if folder else names[i],
                          specs[i])
                i += 1

    def _load_toc_ba2(self):
        """Same record layout as ba2_extract._extract, minus the writing —
        see that module for the authoritative field-by-field reference
        (verified against real vanilla FO4 archives)."""
        f = self._f
        rest = f.read(20)
        if len(rest) < 20:
            raise BsaReadError(f"{self.path.name}: truncated BA2 header")
        self.version, type_tag, file_count, name_table_offset = struct.unpack("<I4sIQ", rest)
        if type_tag not in (b"GNRL", b"DX10"):
            raise BsaReadError(f"{self.path.name}: unsupported BA2 type {type_tag!r}")
        self._ba2_type = type_tag.decode("ascii")
        try:
            self._ba2_method = read_ba2_extra_header(f, self.version)
        except Ba2ExtractError as exc:
            raise BsaReadError(f"{self.path.name}: {exc}") from exc

        records: list[dict] = []
        if self._ba2_type == "GNRL":
            for _ in range(file_count):
                buf = f.read(36)
                if len(buf) < 36:
                    raise BsaReadError(f"{self.path.name}: truncated GNRL record")
                (_name_hash, _ext, _dir_hash, _flags, data_offset,
                 packed_size, unpacked_size, _end_marker) = struct.unpack("<I4sIIQIII", buf)
                records.append({"data_offset": data_offset, "packed_size": packed_size,
                                "unpacked_size": unpacked_size})
        else:  # DX10
            for _ in range(file_count):
                hdr = f.read(24)
                if len(hdr) < 24:
                    raise BsaReadError(f"{self.path.name}: truncated DX10 record header")
                (_name_hash, _ext, _dir_hash, _unk1, num_chunks, _chunk_size,
                 height, width, num_mips, dxgi_format,
                 _unk16) = struct.unpack("<I4sIBBHHHBBH", hdr)
                chunks = []
                for _c in range(num_chunks):
                    cb = f.read(24)
                    if len(cb) < 24:
                        raise BsaReadError(f"{self.path.name}: truncated DX10 chunk header")
                    (data_offset, packed_size, unpacked_size,
                     _start_mip, _end_mip, _end_marker) = struct.unpack("<QIIHHI", cb)
                    chunks.append({"data_offset": data_offset, "packed_size": packed_size,
                                   "unpacked_size": unpacked_size})
                records.append({"height": height, "width": width, "num_mips": num_mips,
                                "dxgi_format": dxgi_format, "is_cubemap": bool(_unk16 & 0xFF),
                                "chunks": chunks})

        f.seek(name_table_offset)
        names: list[bytes] = []
        for _ in range(file_count):
            ln_raw = f.read(2)
            if len(ln_raw) < 2:
                raise BsaReadError(f"{self.path.name}: truncated BA2 name table")
            ln = struct.unpack("<H", ln_raw)[0]
            nb = f.read(ln)
            if len(nb) < ln:
                raise BsaReadError(f"{self.path.name}: truncated BA2 name entry")
            names.append(nb)
        if len(names) != len(records):
            raise BsaReadError(f"{self.path.name}: name/record count mismatch")
        if not self._modlist_names:
            self._records.update(zip(decode_ba2_names(names), records))
            return
        for nb, rec in zip(names, records):
            self._add(self._records, nb, rec)

    def _add(self, table: dict, raw: bytes, spec) -> None:
        """Enter the file called *raw* in the name table."""
        if not self._modlist_names:
            table[raw.decode("latin-1").replace("\\", "/").lower()] = spec
            return
        name = (raw.decode("utf-8", "replace") if self._kind == "ba2"
                else raw.decode("latin-1").translate(_CP1252))
        exact = self._slashed(name)
        table[exact.lower()] = spec
        self._shared.setdefault(exact.lower(), []).append((exact, spec))

    # -- access -------------------------------------------------------------------
    def paths(self) -> list[str]:
        return list(self._files if self._kind == "bsa" else self._records) + sorted(
            {exact for files in self._shared.values() for exact, _spec in files})

    def __contains__(self, path: str) -> bool:
        return self._find(path) is not None

    @staticmethod
    def _slashed(path: str) -> str:
        return path.replace("\\", "/").lstrip("/")

    def _find(self, path: str):
        """The table's record for *path*, or None.

        Several files can share a table key: the same name twice, or names
        that differ only in case or in bytes a modlist can't show. Then those
        spelled exactly like *path* are meant, else any of them -- and if
        those don't all hold the same data, there is no telling which one, so
        none is returned."""
        exact = self._slashed(path)
        table = self._files if self._kind == "bsa" else self._records
        found = table.get(exact.lower())
        if found is not None:
            return found
        files = self._shared.get(exact.lower(), ())
        specs = [spec for name, spec in files if name == exact] or [s for _name, s in files]
        if not specs:
            return None
        if len(specs) > 1:
            first = self._contents(path, specs[0])
            if any(self._contents(path, spec) != first for spec in specs[1:]):
                return None
        return specs[0]

    def _contents(self, path: str, spec) -> tuple:
        """All a caller can get for *spec*, to compare two files by."""
        if self._kind == "bsa":
            return (self._read_bsa(path, spec, None),)
        # The texture fields too: callers build their own DDS header from them,
        # and read()'s header doesn't show every difference (0 or 1 mips).
        return self._read_ba2(path, spec, None), [spec.get(k) for k in _DX10_INFO]

    def read(self, path: str) -> bytes:
        """The decompressed bytes of *path*. Raises BsaReadError if absent/corrupt."""
        return self._read(path, None)

    def dx10_info(self, path: str) -> "dict | None":
        """Height, width, mip count, DXGI format and cubemap flag of a texture
        in a DX10 BA2 (``None`` for anything else) -- what a caller needs to
        write a different DDS header than :meth:`read` does."""
        if self._kind != "ba2" or self._ba2_type != "DX10":
            return None
        rec = self._find(path)
        if rec is None:
            return None
        return {k: rec[k] for k in _DX10_INFO}

    def read_head(self, path: str, n: int = 128) -> bytes:
        """The first *n* decompressed bytes of *path* — for sniffing a file's
        type without decompressing all of it."""
        return self._read(path, n)

    def _read(self, path: str, limit: "int | None") -> bytes:
        spec = self._find(path)
        if spec is None:
            raise BsaReadError(f"{path} is not in {self.path.name}")
        if self._kind == "ba2":
            return self._read_ba2(path, spec, limit)
        return self._read_bsa(path, spec, limit)

    def _read_bsa(self, path: str, spec: "tuple[int, int]", limit: "int | None") -> bytes:
        size_field, offset = spec
        size = size_field & _FILE_SIZE_MASK
        compressed = bool(self._flags & _AF_COMPRESSED_DEF) ^ bool(
            size_field & _FILE_COMPRESS_INVERT)
        try:
            with self._lock:
                self._f.seek(offset)
                block = self._f.read(size)
            if len(block) < size:
                raise BsaReadError(f"short read for {path}")
            if self._flags & _AF_EMBED_FILE_NAMES and self.version >= 104 and block:
                block = block[1 + block[0]:]
            if not compressed:
                return block if limit is None else block[:limit]
            body = block[4:]                          # 4-byte original-size prefix
            if self.version == 105:
                if limit is None:
                    return lz4.frame.decompress(body)
                return lz4.frame.LZ4FrameDecompressor().decompress(body, max_length=limit)
            if limit is None:
                return zlib.decompress(body)
            return zlib.decompressobj().decompress(body, limit)
        except (OSError, zlib.error, RuntimeError, ValueError) as exc:
            raise BsaReadError(f"cannot decompress {path}: {exc}") from exc

    def _read_ba2(self, path: str, rec: dict, limit: "int | None") -> bytes:
        try:
            with self._lock:
                if self._ba2_type == "GNRL":
                    data = self._read_ba2_gnrl(rec, limit)
                else:
                    data = self._read_ba2_dx10(rec, limit)
        except (OSError, zlib.error, ValueError, Ba2ExtractError) as exc:
            raise BsaReadError(f"cannot decompress {path}: {exc}") from exc
        return data

    def _read_ba2_gnrl(self, rec: dict, limit: "int | None") -> bytes:
        f = self._f
        f.seek(rec["data_offset"])
        if rec["packed_size"] == 0:
            n = rec["unpacked_size"] if limit is None else min(limit, rec["unpacked_size"])
            return f.read(n)
        body = f.read(rec["packed_size"])
        if self._ba2_method != BA2_ZLIB:
            data = inflate_ba2(body, rec["unpacked_size"], self._ba2_method)
            return data if limit is None else data[:limit]
        if limit is None:
            return zlib.decompress(body)
        return zlib.decompressobj().decompress(body, limit)

    def _read_ba2_dx10(self, rec: dict, limit: "int | None") -> bytes:
        """DDS reassembly always needs every mip chunk (the header alone can't
        be sliced out) — *limit* only trims the final buffer, same as
        read_head() does for any other whole-file BSA read."""
        f = self._f
        payload_parts: list[bytes] = []
        first_chunk_unpacked = 0
        for i, chunk in enumerate(rec["chunks"]):
            f.seek(chunk["data_offset"])
            if chunk["packed_size"] == 0:
                data = f.read(chunk["unpacked_size"])
            else:
                data = inflate_ba2(f.read(chunk["packed_size"]), chunk["unpacked_size"],
                                   self._ba2_method)
            if i == 0:
                first_chunk_unpacked = len(data)
            payload_parts.append(data)
        header = _make_dds_header(
            height=rec["height"], width=rec["width"],
            mip_count=max(rec["num_mips"], 1), dxgi_format=rec["dxgi_format"],
            pitch_or_linear_size=first_chunk_unpacked)
        whole = header + b"".join(payload_parts)
        return whole if limit is None else whole[:limit]
