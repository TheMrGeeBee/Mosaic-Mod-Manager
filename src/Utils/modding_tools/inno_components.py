"""Which components an Inno Setup installer's files belong to.

``innoextract`` marks a file's component only when two components ship the same
path (``stats.txt#basic`` / ``stats.txt#plus``). A file only ONE component has
is extracted without any mark, so the component can't be told from its output.
The installer's own header records it for every file; this reads just that.

The header is a CRC-checked, LZMA1-compressed block after the "Inno Setup Setup
Data" signature. Each file entry in it holds its strings in a fixed order --
source, destination, font name, assembly name, components, ... -- each as a
32-bit byte length and the text. Destinations inside the game folder start with
``{app}\\``, so the entries are found by that instead of decoding every record
type (their layout changes between Inno versions). Tested on the Inno 5.5.7
headers of VTMBup115.84 to VTMBup120.15.
"""

from __future__ import annotations

import lzma
import mmap
import re
import struct
import zlib
from pathlib import Path
from typing import Iterator

_SIGNATURE = b"Inno Setup Setup Data ("
_SIGNATURE_LEN = 64
_CHUNK = 4096
_APP = "{app}\\"
_MAX_STRING = 4000        # bytes; a longer "length" means we aren't at a string
_ENCODINGS = ("cp1252", "utf-16-le")      # ANSI installers, Unicode installers


def _header_at(data, offset: int) -> "bytes | None":
    """The decompressed header whose signature is at *offset*, or None."""
    pos = offset + _SIGNATURE_LEN
    try:
        crc, size, compressed = struct.unpack_from("<IIB", data, pos)
        if zlib.crc32(data[pos + 4:pos + 9]) != crc:
            return None
        raw = data[pos + 9:pos + 9 + size]
        out = bytearray()
        for at in range(0, len(raw), 4 + _CHUNK):
            chunk = raw[at + 4:at + 4 + _CHUNK]
            if zlib.crc32(chunk) != struct.unpack_from("<I", raw, at)[0]:
                return None
            out += chunk
        if not compressed:
            return bytes(out)
        props, dict_size = struct.unpack_from("<BI", out)
        decoder = lzma.LZMADecompressor(lzma.FORMAT_RAW, filters=[{
            "id": lzma.FILTER_LZMA1, "dict_size": max(dict_size, 4096),
            "lc": props % 9, "lp": props // 9 % 5, "pb": props // 45}])
        return decoder.decompress(bytes(out[5:]))
    except (struct.error, lzma.LZMAError, ValueError):
        return None


def _headers(installer: Path) -> "Iterator[bytes]":
    """Every readable header: an installer can carry other installers inside."""
    with open(installer, "rb") as f, \
            mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
        at = data.find(_SIGNATURE)
        while at >= 0:
            header = _header_at(data, at)
            if header is not None:
                yield header
            at = data.find(_SIGNATURE, at + 1)


def _string_at(header: bytes, pos: int, encoding: str) -> "tuple[str, int]":
    if pos < 0:
        raise ValueError("not a string")
    size, = struct.unpack_from("<I", header, pos)
    end = pos + 4 + size
    if size > _MAX_STRING or end > len(header):
        raise ValueError("not a string")
    return header[pos + 4:end].decode(encoding), end


def _parse(header: bytes) -> "dict[str, set[str]]":
    found: "dict[str, set[str]]" = {}
    for encoding in _ENCODINGS:
        for m in re.finditer(re.escape(_APP.encode(encoding)), header):
            try:
                dest, pos = _string_at(header, m.start() - 4, encoding)
                _font, pos = _string_at(header, pos, encoding)
                _assembly, pos = _string_at(header, pos, encoding)
                components, pos = _string_at(header, pos, encoding)
            except (struct.error, ValueError):
                continue
            if dest.endswith("\\"):         # a folder entry
                continue
            rel = dest[len(_APP):].replace("\\", "/").lower()
            found.setdefault(rel, set()).add(components.strip().lower())
        if found:
            break
    return found


def file_components(installer: Path, marker: str) -> "dict[str, set[str]]":
    """``{path below {app}, lowercase with "/": component expressions}``.

    An empty expression means the file is always installed. *marker* is a
    top-level folder the wanted header must have files in, to skip the header
    of an installer packed inside this one. Empty when nothing was readable.
    """
    prefix = marker.lower() + "/"
    try:
        for header in _headers(installer):
            found = _parse(header)
            if any(rel.startswith(prefix) for rel in found):
                return found
    except (OSError, ValueError):       # ValueError: mmap of an empty file
        pass
    return {}
