"""BsaFile: single-file reads from a BSA, checked against the project's own
BSA writer (v104 zlib and v105 LZ4) so no game files are needed."""
from __future__ import annotations

import os

import pytest

from Utils.archives.bsa_file_reader import BsaFile, BsaReadError
from Utils.archives.bsa_writer import write_bsa

FILES = {
    "meshes/armor/iron/m/cuirass_0.nif": b"NIF" * 5000,          # compressible
    "meshes/armor/iron/m/helmet.nif": os.urandom(300),
    "textures/armor/iron/iron_d.dds": b"DDS " + os.urandom(2000),
    "meshes/top.nif": b"x",
}


def _pack(tmp_path, version, compress=True):
    src = tmp_path / "src"
    for rel, data in FILES.items():
        p = src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    out = tmp_path / "t.bsa"
    write_bsa(out, src, version=version, compress=compress)
    return out


@pytest.mark.parametrize("version", [104, 105])
@pytest.mark.parametrize("compress", [True, False])
def test_reads_every_file_back(tmp_path, version, compress):
    with BsaFile(_pack(tmp_path, version, compress)) as bsa:
        assert bsa.version == version
        assert sorted(bsa.paths()) == sorted(FILES)
        for rel, data in FILES.items():
            assert bsa.read(rel) == data


def test_lookup_is_case_and_slash_insensitive(tmp_path):
    with BsaFile(_pack(tmp_path, 105)) as bsa:
        assert "Meshes\\Armor\\Iron\\M\\Cuirass_0.NIF" in bsa
        assert bsa.read("MESHES/top.nif") == b"x"
        assert "meshes/nope.nif" not in bsa


def test_missing_file_and_bad_archives(tmp_path):
    with BsaFile(_pack(tmp_path, 105)) as bsa:
        with pytest.raises(BsaReadError):
            bsa.read("meshes/nope.nif")
    junk = tmp_path / "junk.bsa"
    junk.write_bytes(b"NOTABSA" + b"\0" * 100)
    with pytest.raises(BsaReadError):
        BsaFile(junk)
    with pytest.raises(BsaReadError):
        BsaFile(tmp_path / "missing.bsa")
    cut = tmp_path / "cut.bsa"
    cut.write_bytes(_pack(tmp_path, 105).read_bytes()[:50])
    with pytest.raises(BsaReadError):
        BsaFile(cut)


@pytest.mark.parametrize("version", [104, 105])
@pytest.mark.parametrize("compress", [True, False])
def test_read_head_returns_only_the_first_bytes(tmp_path, version, compress):
    with BsaFile(_pack(tmp_path, version, compress)) as bsa:
        rel = "meshes/armor/iron/m/cuirass_0.nif"
        assert bsa.read_head(rel, 16) == FILES[rel][:16]
        assert bsa.read_head("meshes/top.nif", 128) == b"x"          # shorter than n
        assert bsa.read_head(rel, 10**6) == FILES[rel]               # longer than the file
        with pytest.raises(BsaReadError):
            bsa.read_head("meshes/nope.nif")


# -- BA2 (Fallout 4+) ------------------------------------------------------------------
BA2_FILES = {
    "meshes/armor/vault/vaultsuit_0.nif": b"NIF" * 5000,   # compressible
    "meshes/armor/vault/helmet.nif": os.urandom(300),
    "meshes/top.nif": b"x",
}


def _pack_ba2_gnrl(tmp_path, compress=True):
    from Utils.archives.ba2_writer import write_ba2
    src = tmp_path / "src_gnrl"
    for rel, data in BA2_FILES.items():
        p = src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    out = tmp_path / "t - Main.ba2"
    write_ba2(out, src, compress=compress)
    return out


@pytest.mark.parametrize("compress", [True, False])
def test_ba2_gnrl_reads_every_file_back(tmp_path, compress):
    with BsaFile(_pack_ba2_gnrl(tmp_path, compress)) as ba2:
        assert ba2._kind == "ba2" and ba2._ba2_type == "GNRL"
        assert sorted(ba2.paths()) == sorted(BA2_FILES)
        for rel, data in BA2_FILES.items():
            assert ba2.read(rel) == data
            assert ba2.read_head(rel, 10) == data[:10]


def test_ba2_lookup_is_case_and_slash_insensitive(tmp_path):
    with BsaFile(_pack_ba2_gnrl(tmp_path)) as ba2:
        assert "Meshes\\Armor\\Vault\\VaultSuit_0.NIF" in ba2
        assert ba2.read("MESHES/top.nif") == b"x"
        assert "meshes/nope.nif" not in ba2
        with pytest.raises(BsaReadError):
            ba2.read("meshes/nope.nif")


def test_ba2_dx10_textures_reassemble_into_valid_dds(tmp_path):
    from Utils.archives._ba2_writer_selftest import _make_synthetic_dds
    from Utils.archives.ba2_writer import write_ba2_textures
    from Utils.dds_info import read_dds_info

    src = tmp_path / "src_dx10"
    single = _make_synthetic_dds(64, 64, mip_count=1, dxgi_format=71)     # BC1
    multi = _make_synthetic_dds(128, 128, mip_count=4, dxgi_format=98)    # BC7
    (src / "textures/armor").mkdir(parents=True)
    (src / "textures/armor/vaultsuit_d.dds").write_bytes(single)
    (src / "textures/armor/vaultsuit_n.dds").write_bytes(multi)
    out = tmp_path / "t - Textures.ba2"
    write_ba2_textures(out, src)

    with BsaFile(out) as ba2:
        assert ba2._ba2_type == "DX10"
        assert sorted(ba2.paths()) == ["textures/armor/vaultsuit_d.dds",
                                       "textures/armor/vaultsuit_n.dds"]
        got_single = ba2.read("textures/armor/vaultsuit_d.dds")
        got_multi = ba2.read("textures/armor/vaultsuit_n.dds")
        # Reassembly is byte-for-byte only from the synthesised header onward;
        # what actually matters to a caller is that it re-parses correctly.
        p1, p2 = tmp_path / "s.dds", tmp_path / "m.dds"
        p1.write_bytes(got_single)
        p2.write_bytes(got_multi)
        i1, i2 = read_dds_info(p1), read_dds_info(p2)
        assert (i1.width, i1.height, i1.mip_count) == (64, 64, 1)
        assert (i2.width, i2.height, i2.mip_count) == (128, 128, 4)
        # read_head on a DX10 record still returns a prefix of the same bytes.
        assert ba2.read_head("textures/armor/vaultsuit_d.dds", 16) == got_single[:16]


def test_ba2_bad_archives(tmp_path):
    junk = tmp_path / "junk.ba2"
    junk.write_bytes(b"NOTABA2" + b"\0" * 100)
    with pytest.raises(BsaReadError):
        BsaFile(junk)
    cut = tmp_path / "cut.ba2"
    cut.write_bytes(_pack_ba2_gnrl(tmp_path).read_bytes()[:30])
    with pytest.raises(BsaReadError):
        BsaFile(cut)


# -- names that aren't ASCII ----------------------------------------------------
# Written with ASCII stand-ins of the same length, then patched to raw bytes:
# neither format says how its names are encoded.

def _pack_raw_names(tmp_path, kind: str, names):
    """An archive whose files are called meshes/<raw bytes>; {name: data}, or
    (name, data) pairs to use a name twice."""
    from Utils.archives.ba2_writer import write_ba2
    src = tmp_path / "raw"
    (src / "meshes").mkdir(parents=True)
    stand_ins = {}
    for i, (raw, data) in enumerate(names.items() if isinstance(names, dict) else names):
        stand_in = f"{i}".rjust(len(raw), "q")
        stand_ins[stand_in.encode()] = raw
        (src / "meshes" / stand_in).write_bytes(data)
    out = tmp_path / f"raw.{kind}"
    if kind == "ba2":
        write_ba2(out, src, compress=False)
    else:
        write_bsa(out, src, version=105, compress=False)
    packed = out.read_bytes()
    for stand_in, raw in stand_ins.items():
        assert packed.count(stand_in) == 1
        packed = packed.replace(stand_in, raw)
    out.write_bytes(packed)
    return out


def test_modlist_names_spell_a_ba2_as_utf8(tmp_path):
    # Star Wars Genesis 8.8.5 lists the first one with U+FFFD for the dash.
    archive = _pack_raw_names(tmp_path, "ba2", {
        b"cloak_poncho_f \x97 backup.nif": b"dash",
        "caf\u00c9_utf8.nif".encode(): b"utf8",
    })
    with BsaFile(archive, modlist_names=True) as ba2:
        assert ba2.read("Meshes\\cloak_poncho_f \ufffd backup.nif") == b"dash"
        assert ba2.read("Meshes\\caf\u00c9_utf8.nif") == b"utf8"
        assert len(ba2.paths()) == 2


def test_modlist_names_spell_a_bsa_as_windows_1252(tmp_path):
    # LoreRim, 'Nature of the Wild Lands.bsa': UTF-8 in the archive, shown as
    # Windows-1252 text in the modlist; 0x8F, undefined there, stays U+008F.
    raw = "pine_summer \u2014 \u043a\u043e\u043f\u0438\u044f.nif".encode()
    listed = ("pine_summer \xe2\u20ac\u201d "
              "\xd0\xba\xd0\xbe\xd0\xbf\xd0\xb8\xd1\x8f.nif")
    with BsaFile(_pack_raw_names(tmp_path, "bsa", {raw: b"tree"}),
                 modlist_names=True) as bsa:
        assert bsa.read(f"meshes\\{listed}") == b"tree"


def test_modlist_names_never_return_another_file(tmp_path):
    # Read as Latin-1, the second file is called what the modlist calls the first.
    archive = _pack_raw_names(tmp_path, "ba2", {
        "caf\u00e9.nif".encode(): b"utf8", b"caf\xe9.nif": b"latin1"})
    with BsaFile(archive, modlist_names=True) as ba2:
        assert ba2.read("meshes/caf\u00e9.nif") == b"utf8"
        assert ba2.read("meshes/caf\ufffd.nif") == b"latin1"


def test_modlist_names_two_files_share_find_neither(tmp_path):
    archive = _pack_raw_names(tmp_path, "ba2", {
        b"cloak \x95 one.nif": b"a", b"cloak \x96 one.nif": b"b",
        b"cloak \x97 one.nif": b"c", b"plain.nif": b"d"})
    with BsaFile(archive, modlist_names=True) as ba2:
        assert "meshes/cloak \ufffd one.nif" not in ba2
        with pytest.raises(BsaReadError):
            ba2.read("meshes/cloak \ufffd one.nif")
        assert ba2.read("meshes/plain.nif") == b"d"


@pytest.mark.parametrize("kind", ["ba2", "bsa"])
def test_names_stay_latin_1_for_everyone_else(tmp_path, kind):
    with BsaFile(_pack_raw_names(tmp_path, kind, {b"a \x97 b.nif": b"x"})) as bsa:
        assert bsa.paths() == ["meshes/a \x97 b.nif"]
        assert bsa.read(bsa.paths()[0]) == b"x"


@pytest.mark.parametrize("kind", ["ba2", "bsa"])
def test_modlist_names_that_differ_in_case_need_the_exact_one(tmp_path, kind):
    archive = _pack_raw_names(tmp_path, kind, {
        b"Cloak.nif": b"upper", b"cloak.nif": b"lower", b"Plain.nif": b"p"})
    with BsaFile(archive, modlist_names=True) as bsa:
        assert bsa.read("meshes\\Cloak.nif") == b"upper"
        assert bsa.read("meshes\\cloak.nif") == b"lower"
        assert "meshes\\CLOAK.nif" not in bsa           # could be either
        assert bsa.read("Meshes\\PLAIN.nif") == b"p"    # only one: any case
        assert sorted(bsa.paths()) == ["meshes/Cloak.nif", "meshes/cloak.nif",
                                       "meshes/plain.nif"]


@pytest.mark.parametrize("kind", ["ba2", "bsa"])
def test_a_name_listed_twice_is_found_only_if_both_hold_the_same(tmp_path, kind):
    archive = _pack_raw_names(tmp_path, kind, [
        (b"twice.nif", b"same"), (b"twice.nif", b"same"),
        (b"clash.nif", b"one"), (b"clash.nif", b"two")])
    with BsaFile(archive, modlist_names=True) as bsa:
        assert bsa.read("meshes\\Twice.nif") == b"same"
        assert "meshes\\clash.nif" not in bsa
        with pytest.raises(BsaReadError):
            bsa.read("meshes\\clash.nif")
        assert bsa.paths() == ["meshes/clash.nif", "meshes/twice.nif"]


@pytest.mark.parametrize("field, value", [
    ("num_mips", 0), ("is_cubemap", 1), ("height", 8), ("width", 8), ("dxgi_format", 72)])
def test_a_texture_listed_twice_must_match_in_every_header_field(tmp_path, field, value):
    """The same pixels aren't enough: the Wabbajack install builds the DDS
    header from the record. read() writes 0 and 1 mips the same."""
    from Utils.archives.ba2_writer import Ba2Chunk, Ba2TextureEntry, write_ba2_entries

    src = tmp_path / "t.dds"
    src.write_bytes(b"DDS " + bytes(144 - 64) + b"DX10" + bytes(60) + b"p" * 16)

    def entry(**changed):
        fields = {"height": 4, "width": 4, "num_mips": 1, "dxgi_format": 71,
                  "is_cubemap": 0, "tile_mode": 8, **changed}
        return Ba2TextureEntry("t/a.dds", src, chunks=(Ba2Chunk(16, 0, 0, False),), **fields)

    out = tmp_path / "t.ba2"
    write_ba2_entries(out, [entry(), entry()], archive_type="DX10")
    with BsaFile(out, modlist_names=True) as ba2:
        assert ba2.dx10_info("t/a.dds")["num_mips"] == 1
    write_ba2_entries(out, [entry(), entry(**{field: value})], archive_type="DX10")
    with BsaFile(out, modlist_names=True) as ba2:
        assert "t/a.dds" not in ba2 and ba2.dx10_info("t/a.dds") is None
