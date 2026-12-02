"""DDS conversion and the archive-to-profile path for transformed textures."""
from __future__ import annotations

import io
import json
import os
import struct
import zipfile
from pathlib import Path

import pytest
from PIL import Image
from test_wabbajack_install_pipeline import FakeGame, _inline

from Utils.archives.ba2_writer import Ba2Chunk, Ba2TextureEntry, write_ba2_entries
from Utils.archives.bsa_extract import extract_bsa
from Utils.archives.bsa_writer import BsaEntry, write_bsa_entries
from Utils.wabbajack import wabbajack_install as wi
from Utils.wabbajack import wabbajack_verify as wv
from Utils.wabbajack.wabbajack_dds import wabbajack_dds_header
from Utils.wabbajack.wabbajack_directives import apply_directive
from Utils.wabbajack.wabbajack_file import read_modlist
from Utils.wabbajack.wabbajack_hash import hash_bytes, hash_file
from Utils.wabbajack.wabbajack_manifest import parse_directive
from Utils.wabbajack.wabbajack_preflight import check_directives
from Utils.wabbajack.wabbajack_texture import texture_matches, transform_texture
from Utils.wabbajack.wabbajack_vfs import ArchiveIndex


def _texture(to, chain, fmt, dimensions, mips, size):
    width, height = dimensions
    return {"$type": "TransformedTexture", "To": to, "ArchiveHashPath": chain,
            "Hash": hash_bytes(b"curator's texture"), "Size": size,
            "ImageState": {"Format": fmt, "Width": width, "Height": height, "MipLevels": mips}}


@pytest.mark.parametrize("fmt,dxgi,fourcc,header_size", [
    ("BC3_UNORM", 77, b"DXT5", 128),
    ("BC3_UNORM", 77, b"DX10", 148),
    ("BC7_UNORM", 98, b"DX10", 148),
])
def test_decode_resize_encode_dds_mips(tmp_path, fmt, dxgi, fourcc, header_size):
    source, dest = tmp_path / "source.dds", tmp_path / "result.dds"
    # Descending grayscale/alpha exercises BC7's shortened first index.
    image = Image.new("RGBA", (16, 8))
    image.putdata([(v, v, v, v if dxgi == 98 else 255)
                   for _ in range(8) for v in range(248, 7, -16)])
    image.save(source, pixel_format="DXT5")
    levels = [(7, 5, 64), (3, 2, 16), (1, 1, 16)]
    directive = parse_directive(_texture(
        "result.dds", [], fmt, (7, 5), 3, header_size + 96))

    transform_texture(source, dest, directive)

    data = dest.read_bytes()
    assert data[:4] == b"DDS "
    assert data[84:88] == fourcc
    assert struct.unpack_from("<3I", data, 12) == (5, 7, 64)
    assert struct.unpack_from("<I", data, 28) == (3,)
    assert struct.unpack_from("<I", data, 108) == (0x401008,)
    if fourcc == b"DX10":
        assert struct.unpack_from("<5I", data, 128) == (dxgi, 3, 0, 1, 0)
    assert len(data) == directive.size
    assert texture_matches(dest, directive)

    offset = header_size
    with Image.open(source) as decoded:
        expected = decoded.convert("RGBA")
    for w, h, size in levels:
        expected = Image.merge("RGBA", tuple(
            channel.resize((w, h), Image.Resampling.BICUBIC) for channel in expected.split()))
        header = wabbajack_dds_header(width=w, height=h, mip_count=1, dxgi_format=dxgi)
        with Image.open(io.BytesIO(header + data[offset:offset + size])) as mip:
            assert mip.size == (w, h)
            for x in range(w):
                assert mip.getpixel((x, 0)) == pytest.approx(expected.getpixel((x, 0)), abs=32)
        offset += size


@pytest.mark.parametrize("source_mips,expected_mips", [(1, 4), (2, 2)])
def test_zero_mip_count_follows_source_or_builds_full_chain(tmp_path, source_mips, expected_mips):
    base, source, dest = [tmp_path / name for name in ("base.dds", "source.dds", "out.dds")]
    Image.new("RGBA", (8, 8), (41, 90, 177, 255)).save(base, pixel_format="DXT5")
    transform_texture(base, source, parse_directive(
        _texture("source.dds", [], "BC3_UNORM", (8, 8), source_mips, 0)))
    directive = parse_directive(_texture("out.dds", [], "BC3_UNORM", (8, 8), 0, 0))
    transform_texture(source, dest, directive)
    assert struct.unpack_from("<I", dest.read_bytes(), 28) == (expected_mips,)
    assert texture_matches(dest, directive)


def test_bad_dds_leaves_no_output(tmp_path):
    source = tmp_path / "source.dds"
    source.write_bytes(b"broken")
    index = ArchiveIndex(tmp_path / "scratch")
    index.add_archive("source", source)
    directive = parse_directive(_texture("out.dds", ["source"], "BC7_UNORM", (4, 4), 1, 164))
    result = apply_directive(directive, dest_root=tmp_path, wabbajack_path="unused",
                             archive_index=index)
    assert not result.success and "invalid DDS header" in result.error
    assert not (tmp_path / "out.dds").exists()


@pytest.mark.parametrize("source_type", ["nested_bsa", "nested_dx10_ba2", "game_bsa"])
def test_install_and_verify_transformed_textures(tmp_path, monkeypatch, source_type):
    game_root = tmp_path / "game"
    data_dir = game_root / "Data"
    data_dir.mkdir(parents=True)
    source = tmp_path / "source.dds"
    Image.new("RGBA", (8, 8), (41, 90, 177, 255)).save(source, pixel_format="DXT5")
    member = "textures/original.dds"
    if source_type == "nested_dx10_ba2":
        bethesda = data_dir / "Textures.ba2"
        entry = Ba2TextureEntry(
            member, source, height=8, width=8, num_mips=1, dxgi_format=77,
            chunks=(Ba2Chunk(64, 0, 0, True),), unk8=0, chunk_header_len=24)
        write_ba2_entries(bethesda, [entry], archive_type="DX10")
    else:
        bethesda = data_dir / "Textures.bsa"
        write_bsa_entries(bethesda, [BsaEntry(member, source, True)],
                          version=105, archive_flags=7, file_flags=2)
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    if source_type == "game_bsa":
        archive, hops = bethesda, [member]
        state = {"$type": "GameFileSourceDownloader", "Game": "SkyrimSpecialEdition",
                 "GameFile": r"Data\Textures.bsa"}
    else:
        archive, hops = downloads / "Source.zip", [bethesda.name, member]
        with zipfile.ZipFile(archive, "w") as zf:
            zf.write(bethesda, bethesda.name)
        state = {"$type": "ManualDownloader"}
    archive_hash = hash_file(archive)
    state["Hash"] = archive_hash
    chain = [archive_hash, *hops]
    loose = _texture(r"mods\ModA\converted.dds", chain, "BC7_UNORM", (5, 4), 3, 212)
    packed = _texture(r"TEMP_BSA_FILES\t\textures\packed.dds", chain, "BC3_UNORM", (4, 4), 1, 144)
    build = {"$type": "CreateBSA", "To": r"mods\ModA\generated.bsa", "TempID": "t",
             "Hash": hash_bytes(b"curator's BSA"), "Size": 999,
             "State": {"$type": "BSAState", "Version": 105, "ArchiveFlags": 7, "FileFlags": 2},
             "FileStates": [{"Path": r"textures\packed.dds", "Index": 0}]}
    wj = tmp_path / "list.wabbajack"
    with zipfile.ZipFile(wj, "w") as zf:
        zf.writestr("modlist", json.dumps({
            "GameType": "SkyrimSpecialEdition",
            "Archives": [{"Hash": archive_hash, "Name": archive.name,
                          "Size": archive.stat().st_size, "State": state}],
            "Directives": [build, loose, packed, _inline(r"profiles\Main\modlist.txt", "profile")],
        }))
        zf.writestr("profile", "+ModA\n")
    modlist = read_modlist(wj)
    staging, profile = tmp_path / "staging", tmp_path / "profile"

    class Game(FakeGame):
        def get_steam_install_path(self):
            return game_root

    game = Game(staging)
    monkeypatch.setattr(wi, "_rebuild_index", lambda *_: None)
    assert wi.archives_used(modlist, game) == {archive_hash}

    def install(*, resume=False):
        result = wi.run_wabbajack_install(
            wabbajack_path=wj, modlist=modlist, game=game, profile_dir=profile,
            download_dir=downloads, resume=resume)
        assert result.ok, (result.failed_archives, result.failed_directives)

    install()
    texture_path = staging / "ModA" / "converted.dds"
    assert texture_matches(texture_path, parse_directive(loose))
    assert hash_file(texture_path) != loose["Hash"]
    built_bsa = staging / "ModA" / "generated.bsa"
    assert hash_file(built_bsa) != build["Hash"]
    extract_bsa(built_bsa, tmp_path / "out")
    assert texture_matches(tmp_path / "out/textures/packed.dds", parse_directive(packed))
    assert hash_file(archive) == archive_hash

    def verify(*, hash_files=True):
        return wv.verify_install(modlist, wj, game, [(profile, "Main")], staging,
                                 hash_files=hash_files)

    assert verify().problems == []
    installed = texture_path.read_bytes()
    # Corrupt the format without changing the file size. The quick check
    # should reject the header and repair should rebuild it.
    texture_path.write_bytes(installed[:128] + struct.pack("<I", 99) + installed[132:])
    (problem,) = verify(hash_files=False).repairable
    assert problem.path == "ModA/converted.dds" and problem.reason == wv.CHANGED
    install(resume=True)
    assert texture_path.read_bytes() == installed
    assert verify().ok

    # A subsequent resume can skip both outputs with no source available.
    archive.rename(archive.with_suffix(".unavailable"))
    install(resume=True)
    assert verify().ok


def test_local_keizaal_passes_directives_preflight():
    configured = os.environ.get("MOSAIC_TEST_KEIZAAL")
    if not configured:
        pytest.skip("set MOSAIC_TEST_KEIZAAL to opt in to reading a local modlist")
    path = Path(configured).expanduser()
    if not path.is_file():
        pytest.skip("local Keizaal modlist is absent")
    modlist = read_modlist(path)
    assert modlist.name == "Keizaal"
    (check,) = check_directives(modlist)
    assert check.ok, check.detail
