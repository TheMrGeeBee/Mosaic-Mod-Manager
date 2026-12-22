"""Tests for the explicit-entry archive writers (bsa_writer.write_bsa_entries,
ba2_writer.write_ba2_entries), checked through Mosaic's existing, separately
written extractors: what goes in must come back out byte-for-byte, under the
exact header values the caller asked for."""
from __future__ import annotations

import os
import struct

import pytest

from Utils.archives.ba2_extract import extract_ba2
from Utils.archives.ba2_writer import (
    Ba2Chunk,
    Ba2GeneralEntry,
    Ba2TextureEntry,
    Ba2WriteError,
    ba2_hash,
    write_ba2_entries,
)
from Utils.archives.bsa_extract import extract_bsa
from Utils.archives.bsa_file_reader import BsaFile
from Utils.archives.bsa_reader import read_bsa_file_list
from Utils.archives.bsa_writer import (
    BsaEntry,
    BsaWriteError,
    tes4_hash_file,
    write_bsa_entries,
)

COMPRESSED_DEFAULT = 0x4
EMBED_NAMES = 0x100
BASE_FLAGS = 0x1 | 0x2


def _files(tmp_path, contents: dict):
    out = {}
    for rel, data in contents.items():
        p = tmp_path / "src" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        out[rel] = p
    return out


CONTENTS = {
    "Meshes/Armor/cuirass.nif": b"NIF" * 2000,
    "textures/armor/cuirass.dds": os.urandom(3000),
    "sound/fx/hit.wav": os.urandom(1500),
}


# ---------------------------------------------------------------------------
# BSA
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("version", [104, 105])
@pytest.mark.parametrize("embed", [False, True])
def test_bsa_entries_round_trip_with_flipped_compression(tmp_path, version, embed):
    srcs = _files(tmp_path, CONTENTS)
    flags = BASE_FLAGS | COMPRESSED_DEFAULT | (EMBED_NAMES if embed else 0)
    # Archive default is compressed; the .wav is stored uncompressed (flipped).
    entries = [BsaEntry(rel, p, compress=not rel.endswith(".wav")) for rel, p in srcs.items()]
    bsa = tmp_path / "out.bsa"
    count, size = write_bsa_entries(bsa, entries, version=version, archive_flags=flags,
                                    file_flags=0x1A3)
    assert count == 3 and size == bsa.stat().st_size

    header = struct.unpack("<4sIIIIIIII", bsa.read_bytes()[:36])
    assert header[1] == version and header[3] == flags and header[8] == 0x1A3

    assert sorted(read_bsa_file_list(bsa)) == sorted(r.lower() for r in CONTENTS)
    out = tmp_path / "out"
    extract_bsa(bsa, out)
    for rel, data in CONTENTS.items():
        assert (out / rel.lower()).read_bytes() == data


def test_bsa_entries_uncompressed_default_with_one_compressed_file(tmp_path):
    srcs = _files(tmp_path, CONTENTS)
    entries = [BsaEntry(rel, p, compress=rel.endswith(".nif")) for rel, p in srcs.items()]
    bsa = tmp_path / "out.bsa"
    write_bsa_entries(bsa, entries, version=104, archive_flags=BASE_FLAGS, file_flags=0)
    out = tmp_path / "out"
    extract_bsa(bsa, out)
    for rel, data in CONTENTS.items():
        assert (out / rel.lower()).read_bytes() == data


def test_bsa_entries_v103_header_shares_v104_layout(tmp_path):
    srcs = _files(tmp_path, CONTENTS)
    bsa = tmp_path / "out.bsa"
    write_bsa_entries(bsa, [BsaEntry(r, p, False) for r, p in srcs.items()],
                      version=103, archive_flags=BASE_FLAGS, file_flags=0)
    assert struct.unpack("<I", bsa.read_bytes()[4:8])[0] == 103


@pytest.mark.parametrize("entries, match", [
    ([("root.txt", b"x")], "inside a folder"),
    ([("a/b.txt", b"x"), ("A\\B.TXT", b"y")], "duplicate"),
    ([], "no files"),
])
def test_bsa_entries_rejects_bad_input(tmp_path, entries, match):
    srcs = _files(tmp_path, {f"f{i}": d for i, (_, d) in enumerate(entries)})
    built = [BsaEntry(path, srcs[f"f{i}"], False) for i, (path, _) in enumerate(entries)]
    with pytest.raises(BsaWriteError, match=match):
        write_bsa_entries(tmp_path / "out.bsa", built, version=105,
                          archive_flags=BASE_FLAGS, file_flags=0)


def test_bsa_entries_rejects_unsupported_version(tmp_path):
    with pytest.raises(BsaWriteError, match="unsupported BSA version"):
        write_bsa_entries(tmp_path / "out.bsa", [], version=100, archive_flags=0, file_flags=0)


# ---------------------------------------------------------------------------
# BA2 GNRL
# ---------------------------------------------------------------------------

def test_ba2_general_round_trip_with_version_and_flags(tmp_path):
    srcs = _files(tmp_path, CONTENTS)
    entries = [Ba2GeneralEntry(rel, p, compress=not rel.endswith(".wav"), flags=0x00100100)
               for rel, p in srcs.items()]
    ba2 = tmp_path / "out.ba2"
    count, _size = write_ba2_entries(ba2, entries, archive_type="GNRL", version=8)
    assert count == 3
    magic, version, kind, n, name_off = struct.unpack("<4sI4sIQ", ba2.read_bytes()[:24])
    assert (magic, version, kind, n) == (b"BTDX", 8, b"GNRL", 3) and name_off > 0

    first = struct.unpack("<I4sIIQIII", ba2.read_bytes()[24:60])
    assert first[0] == ba2_hash("cuirass") and first[2] == ba2_hash("meshes\\armor")
    assert first[1] == b"nif\x00"

    out = tmp_path / "out"
    extract_ba2(ba2, out)
    for rel, data in CONTENTS.items():
        assert (out / rel.lower()).read_bytes() == data


def test_ba2_general_uses_given_hashes_and_can_omit_name_table(tmp_path):
    srcs = _files(tmp_path, {"a/b.txt": b"hello"})
    ba2 = tmp_path / "out.ba2"
    write_ba2_entries(ba2, [Ba2GeneralEntry("a/b.txt", srcs["a/b.txt"], False,
                                            name_hash=111, dir_hash=222, ext="txt")],
                      archive_type="GNRL", name_table=False)
    data = ba2.read_bytes()
    assert struct.unpack("<Q", data[16:24])[0] == 0
    rec = struct.unpack("<I4sIIQIII", data[24:60])
    assert (rec[0], rec[2]) == (111, 222)
    assert data[rec[4]:rec[4] + 5] == b"hello"


def test_ba2_rejects_unknown_versions(tmp_path):
    with pytest.raises(Ba2WriteError, match="unsupported BA2 version"):
        write_ba2_entries(tmp_path / "x.ba2", [], archive_type="GNRL", version=4)


def test_ba2_lz4_needs_version_3(tmp_path):
    srcs = _files(tmp_path, {"a/b.txt": b"x"})
    with pytest.raises(Ba2WriteError, match="unsupported compression"):
        write_ba2_entries(tmp_path / "x.ba2", [Ba2GeneralEntry("a/b.txt", srcs["a/b.txt"], True)],
                          archive_type="GNRL", version=2, compression=3)


@pytest.mark.parametrize("version, compression, header_len", [(2, 0, 32), (3, 0, 36), (3, 3, 36)])
def test_ba2_starfield_general_round_trip(tmp_path, version, compression, header_len):
    contents = {"strings/a_en.strings": b"S" * 4000, "meshes/b.nif": os.urandom(700)}
    srcs = _files(tmp_path, contents)
    entries = [Ba2GeneralEntry(rel, srcs[rel], compress=True) for rel in contents]
    ba2 = tmp_path / "out.ba2"
    write_ba2_entries(ba2, entries, archive_type="GNRL", version=version,
                      compression=compression)

    data = ba2.read_bytes()
    assert struct.unpack("<I", data[4:8])[0] == version
    assert struct.unpack("<II", data[24:32]) == (1, 0)
    if version == 3:
        assert struct.unpack("<I", data[32:36])[0] == compression
    rec = struct.unpack("<I4sIIQIII", data[header_len:header_len + 36])
    assert rec[4] >= header_len + 36 * len(entries) and 0 < rec[5] < rec[6]

    out = tmp_path / "out"
    extract_ba2(ba2, out)
    for rel, raw in contents.items():
        assert (out / rel).read_bytes() == raw
    with BsaFile(ba2) as bsa:
        assert bsa.read("meshes/b.nif") == contents["meshes/b.nif"]


# ---------------------------------------------------------------------------
# BA2 DX10
# ---------------------------------------------------------------------------

def _dds(path, pixels: bytes, fourcc: bytes):
    header = bytearray(128)
    header[:4] = b"DDS "
    header[84:88] = fourcc
    extra = bytes(20) if fourcc == b"DX10" else b""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(header) + extra + pixels)


@pytest.mark.parametrize("fourcc", [b"DX10", b"DXT1"])
def test_ba2_dx10_chunks_round_trip(tmp_path, fourcc):
    mip0, mip1 = os.urandom(2048), os.urandom(512)
    src = tmp_path / "src" / "tex.dds"
    _dds(src, mip0 + mip1, fourcc)
    entry = Ba2TextureEntry(
        "Textures/Armor/Tex.dds", src, height=32, width=32, num_mips=2, dxgi_format=71,
        chunks=(Ba2Chunk(len(mip0), 0, 0, True), Ba2Chunk(len(mip1), 1, 1, False)))
    ba2 = tmp_path / "out.ba2"
    write_ba2_entries(ba2, [entry], archive_type="DX10", version=1)

    rec = struct.unpack("<I4sIBBHHHBBH", ba2.read_bytes()[24:48])
    assert rec[4] == 2 and (rec[6], rec[7], rec[8], rec[9], rec[10]) == (32, 32, 2, 71, 2048)

    out = tmp_path / "out"
    extract_ba2(ba2, out)
    rebuilt = (out / "textures/armor/tex.dds").read_bytes()
    assert rebuilt[148:] == mip0 + mip1  # extractor synthesises a 148-byte DX10 header


@pytest.mark.parametrize("version, compression", [(2, 0), (3, 3)])
def test_ba2_starfield_dx10_round_trip(tmp_path, version, compression):
    mip0, mip1 = b"\x11" * 2048 + os.urandom(64), os.urandom(512)
    src = tmp_path / "src" / "tex.dds"
    _dds(src, mip0 + mip1, b"DX10")
    entry = Ba2TextureEntry(
        "Textures/Tex.dds", src, height=32, width=32, num_mips=2, dxgi_format=80,
        chunks=(Ba2Chunk(len(mip0), 0, 0, True), Ba2Chunk(len(mip1), 1, 1, False)),
        tile_mode=8, is_cubemap=0)
    ba2 = tmp_path / "out.ba2"
    write_ba2_entries(ba2, [entry], archive_type="DX10", version=version,
                      compression=compression)

    start = 32 if version == 2 else 36
    rec = ba2.read_bytes()[start:start + 24]
    assert rec[22:24] == b"\x00\x08"  # cube map flag, then tile mode -- as in vanilla Starfield
    out = tmp_path / "out"
    extract_ba2(ba2, out)
    assert (out / "textures/tex.dds").read_bytes()[148:] == mip0 + mip1
    with BsaFile(ba2) as bsa:
        assert bsa.read("textures/tex.dds")[148:] == mip0 + mip1


def test_ba2_dx10_cubemap_byte_goes_first(tmp_path):
    src = tmp_path / "src" / "tex.dds"
    _dds(src, os.urandom(96), b"DX10")
    entry = Ba2TextureEntry("t/sky.dds", src, height=4, width=4, num_mips=1, dxgi_format=71,
                            chunks=(Ba2Chunk(96, 0, 0, False),), tile_mode=8, is_cubemap=1)
    ba2 = tmp_path / "out.ba2"
    write_ba2_entries(ba2, [entry], archive_type="DX10", version=8)
    assert ba2.read_bytes()[24 + 22:24 + 24] == b"\x01\x08"


def test_ba2_dx10_rejects_chunk_layout_mismatch(tmp_path):
    src = tmp_path / "src" / "tex.dds"
    _dds(src, os.urandom(100), b"DX10")
    entry = Ba2TextureEntry("t/tex.dds", src, height=4, width=4, num_mips=1, dxgi_format=71,
                            chunks=(Ba2Chunk(64, 0, 0, False),))
    with pytest.raises(Ba2WriteError, match="chunk layout"):
        write_ba2_entries(tmp_path / "out.ba2", [entry], archive_type="DX10")


def test_ba2_rejects_mixed_entry_kinds(tmp_path):
    srcs = _files(tmp_path, {"a/b.txt": b"x"})
    with pytest.raises(Ba2WriteError, match="must all be"):
        write_ba2_entries(tmp_path / "out.ba2", [Ba2GeneralEntry("a/b.txt", srcs["a/b.txt"], False)],
                          archive_type="DX10")


def test_ba2_lz4_short_block_is_an_error_not_a_short_file(tmp_path):
    from Utils.archives.ba2_extract import Ba2ExtractError
    from Utils.archives.bsa_file_reader import BsaReadError

    srcs = _files(tmp_path, {"a/b.txt": b"x" * 5000})
    ba2 = tmp_path / "out.ba2"
    write_ba2_entries(ba2, [Ba2GeneralEntry("a/b.txt", srcs["a/b.txt"], True)],
                      archive_type="GNRL", version=3, compression=3)
    data = bytearray(ba2.read_bytes())
    rec = 36
    unpacked = struct.unpack_from("<I", data, rec + 28)[0]
    struct.pack_into("<I", data, rec + 28, unpacked + 100)  # claim more than the block holds
    ba2.write_bytes(bytes(data))

    with pytest.raises(Ba2ExtractError, match="incomplete"):
        extract_ba2(ba2, tmp_path / "out")
    with BsaFile(ba2) as bsa, pytest.raises(BsaReadError, match="incomplete"):
        bsa.read("a/b.txt")


# ---------------------------------------------------------------------------
# Names that aren't ASCII: rebuilt from the modlist's spelling, they must come
# out as the bytes the original archive had.
# ---------------------------------------------------------------------------

_CYRILLIC = "meshes\\trees\\pine_summer \u2014 \u043a\u043e\u043f\u0438\u044f.nif".encode()


@pytest.mark.parametrize("version, flags", [(104, BASE_FLAGS | EMBED_NAMES), (105, BASE_FLAGS)])
@pytest.mark.parametrize("raw", [
    _CYRILLIC,                                # LoreRim, 'Nature of the Wild Lands.bsa'
    b"meshes\\all\\" + bytes(range(0x80, 0x100)) + b".nif",
    b"meshes\\\xc9\xd0\x8f folder\\a.nif",
])
def test_bsa_names_keep_every_byte(tmp_path, raw, version, flags):
    # A BSA's name as a modlist spells it: Windows-1252, undefined bytes as they are.
    listed = "".join(bytes([b]).decode("cp1252") if b not in (0x81, 0x8d, 0x8f, 0x90, 0x9d)
                     else chr(b) for b in raw)
    src = tmp_path / "in.nif"
    src.write_bytes(b"tree")
    bsa = tmp_path / "out.bsa"
    write_bsa_entries(bsa, [BsaEntry(listed, src, False)], version=version,
                      archive_flags=flags, file_flags=0)

    data = bsa.read_bytes()
    folder, _, name = raw.rpartition(b"\\")
    assert bytes([len(folder) + 1]) + folder + b"\0" in data
    assert name + b"\0" in data
    assert (bytes([len(raw)]) + raw + b"tree" in data) == bool(flags & EMBED_NAMES)
    with BsaFile(bsa, modlist_names=True) as archive:
        assert archive.read(listed) == b"tree"


def test_bsa_names_are_lowercased_in_ascii_only(tmp_path):
    src = tmp_path / "in.nif"
    src.write_bytes(b"x")
    bsa = tmp_path / "out.bsa"
    write_bsa_entries(bsa, [BsaEntry("Meshes\\ABC \xd0.NIF", src, False)], version=105,
                      archive_flags=BASE_FLAGS, file_flags=0)
    data = bsa.read_bytes()
    assert b"meshes\0" in data and b"abc \xd0.nif\0" in data


@pytest.mark.parametrize("raw", [_CYRILLIC, b"Meshes\\Caf\xc3\x89.nif"])
def test_ba2_names_are_stored_as_the_utf8_they_were_read_as(tmp_path, raw):
    src = tmp_path / "in.nif"
    src.write_bytes(b"tree")
    ba2 = tmp_path / "out.ba2"
    write_ba2_entries(ba2, [Ba2GeneralEntry(raw.decode(), src, False)], archive_type="GNRL")
    assert ba2.read_bytes().endswith(struct.pack("<H", len(raw)) + raw)
    with BsaFile(ba2, modlist_names=True) as archive:
        assert archive.read(raw.decode()) == b"tree"


@pytest.mark.parametrize("name, stored", [
    # As stored in Skyrim SE's own archives.
    ("extravagantrobe02m_0.nif", 0xff4884526514df30),
    ("vivecmaskm_1.nif", 0x2a637433760cdf31),
    ("highordinatorhelmetm_1.nif", 0x3fe3abcb6816df31),
    ("dlc2mq05__0003c745_1\xa0.fuz", 0x948228c0641531a0),
])
def test_bsa_file_hashes_match_the_games_own(name, stored):
    """The game finds a file by this hash. Mosaic's differed for a .nif whose
    second-to-last character is "_": every _0/_1 armour and body mesh."""
    assert tes4_hash_file(name) == stored


def test_a_rebuilt_ba2_reads_back_under_its_own_names_everywhere(tmp_path):
    """The unpacker, the single-file reader and the file list (conflicts) all
    took BA2 names as Latin-1: "é" in a UTF-8 name came out as "Ã©"."""
    names = ["meshes/caf\u00e9.nif", "meshes/\u2014 \u043a\u043e\u043f\u0438\u044f.nif",
             "meshes/plain.nif"]
    srcs = _files(tmp_path, {n: n.encode() for n in names})
    ba2 = tmp_path / "out.ba2"
    write_ba2_entries(ba2, [Ba2GeneralEntry(n, srcs[n], True) for n in names],
                      archive_type="GNRL")

    extract_ba2(ba2, tmp_path / "out")
    assert read_bsa_file_list(ba2) == names
    with BsaFile(ba2) as archive:
        assert archive.paths() == names
        for n in names:
            assert (tmp_path / "out" / n).read_bytes() == archive.read(n) == n.encode()


def test_a_single_byte_ba2_name_is_still_latin_1(tmp_path):
    # Fallout 4's own: 'Sound\\Voice\\Fallout4.esm\\RobotMrHandy\\Mar\xeda_F.fuz'.
    srcs = _files(tmp_path, {"sound/marQa_f.fuz": b"voice"})
    ba2 = tmp_path / "out.ba2"
    write_ba2_entries(ba2, [Ba2GeneralEntry("sound/marQa_f.fuz", srcs["sound/marQa_f.fuz"],
                                            False)], archive_type="GNRL")
    ba2.write_bytes(ba2.read_bytes().replace(b"marQa", b"mar\xeda"))
    extract_ba2(ba2, tmp_path / "out")
    assert read_bsa_file_list(ba2) == ["sound/mar\xeda_f.fuz"]
    with BsaFile(ba2) as archive:
        assert archive.read("sound/mar\xeda_f.fuz") == b"voice"
    assert (tmp_path / "out" / "sound/mar\xeda_f.fuz").read_bytes() == b"voice"


@pytest.mark.parametrize("first, second", [
    (b"mar\xed", "mar\u00ed".encode()),         # one is UTF-8, the other can't be
    ("\u00c9".encode(), "\u00e9".encode()),     # differ only in case, and only as UTF-8
])
def test_two_files_in_a_ba2_never_become_one(tmp_path, first, second):
    stand_ins = {b"Q" * len(first): first, b"W" * len(second): second}
    names = [f"sound/{s.decode()}.fuz" for s in stand_ins]
    srcs = _files(tmp_path, {n: n.encode() for n in names})
    ba2 = tmp_path / "out.ba2"
    write_ba2_entries(ba2, [Ba2GeneralEntry(n, srcs[n], True) for n in names],
                      archive_type="GNRL")
    data = ba2.read_bytes()
    for stand_in, raw in stand_ins.items():
        data = data.replace(b"sound\\" + stand_in, b"sound\\" + raw)
    ba2.write_bytes(data)

    listed = read_bsa_file_list(ba2)
    assert len(set(listed)) == 2
    extract_ba2(ba2, tmp_path / "out")
    with BsaFile(ba2) as archive:
        assert archive.paths() == listed
        for name, content in zip(listed, names):
            assert (tmp_path / "out" / name).read_bytes() == archive.read(name) == content.encode()
