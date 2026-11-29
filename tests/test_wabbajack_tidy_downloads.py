"""After a Wabbajack install's downloads, the list's manual archives are in
the download cache, not in the user's Downloads folder.

Downloads is a temporary place Mosaic watches. The install already moved
the manual archives it read into the cache, but left two kinds behind
(Fashionista - Steam, 2026-11-29): a second copy of BLOODLINES_EXTREME_2.2.11
the cache already had, and twelve overhaul installers (about 10 GB) the old
preflight asked for although the install never reads them.
"""
from __future__ import annotations

import threading

import Utils.wabbajack.wabbajack_install as wi
from Utils.wabbajack.wabbajack_hash import hash_file
from Utils.wabbajack.wabbajack_manifest import Archive, ManualState, ModList, NexusState


def _archive(tmp_path, name, data, state=None):
    src = tmp_path / "src" / name
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(data)
    return Archive(hash=hash_file(src), name=name, size=len(data),
                   state=state or ManualState(url="https://example.org"))


def _dirs(tmp_path):
    downloads, cache = tmp_path / "Downloads", tmp_path / "cache"
    downloads.mkdir()
    cache.mkdir()
    return downloads, cache


def test_moves_an_unused_installer_into_the_cache(tmp_path):
    downloads, cache = _dirs(tmp_path)
    a = _archive(tmp_path, "Barabbahs_Addon_7.9.9b.exe", b"installer")
    (downloads / "Barabbahs_Addon_7.9.9b.exe").write_bytes(b"installer")
    logs = []
    assert wi.tidy_download_folders(ModList(archives=[a]), cache, [downloads],
                                    logs.append) == 1
    assert (cache / "Barabbahs_Addon_7.9.9b.exe").read_bytes() == b"installer"
    assert not (downloads / "Barabbahs_Addon_7.9.9b.exe").exists()


def test_removes_a_second_copy_the_cache_already_has(tmp_path):
    downloads, cache = _dirs(tmp_path)
    a = _archive(tmp_path, "BLOODLINES_EXTREME_2.2.11.zip", b"extreme")
    (cache / "BLOODLINES_EXTREME_2.2.11.zip").write_bytes(b"extreme")
    (downloads / "BLOODLINES_EXTREME_2.2.11 (1).zip").write_bytes(b"extreme")
    logs = []
    assert wi.tidy_download_folders(ModList(archives=[a]), cache, [downloads],
                                    logs.append) == 1
    assert not (downloads / "BLOODLINES_EXTREME_2.2.11 (1).zip").exists()
    assert (cache / "BLOODLINES_EXTREME_2.2.11.zip").read_bytes() == b"extreme"
    assert any("already has the same file" in m for m in logs)


def test_leaves_everything_else_alone(tmp_path):
    downloads, cache = _dirs(tmp_path)
    a = _archive(tmp_path, "Mod.zip", b"the archive")
    nexus = _archive(tmp_path, "Nexus.7z", b"nexus file", state=NexusState())
    (downloads / "invoice.pdf").write_bytes(b"the archivX")        # same size, other bytes
    (downloads / "Nexus.7z").write_bytes(b"nexus file")             # not a manual archive
    (downloads / "Mod.zip.part").write_bytes(b"the archive")        # unfinished download
    assert wi.tidy_download_folders(ModList(archives=[a, nexus]), cache, [downloads],
                                    lambda m: None) == 0
    # Nothing added either: no .mosaic_hashes.json in Downloads.
    assert sorted(p.name for p in downloads.iterdir()) == \
        ["Mod.zip.part", "Nexus.7z", "invoice.pdf"]
    assert list(cache.iterdir()) == []


def test_a_different_file_under_the_cached_name_is_kept_beside_it(tmp_path):
    downloads, cache = _dirs(tmp_path)
    a = _archive(tmp_path, "Mod.zip", b"right bytes")
    (cache / "Mod.zip").write_bytes(b"other bytes")                 # damaged / other version
    (downloads / "Mod.zip").write_bytes(b"right bytes")
    wi.tidy_download_folders(ModList(archives=[a]), cache, [downloads], lambda m: None)
    assert not (downloads / "Mod.zip").exists()
    assert (cache / "Mod.zip").read_bytes() == b"other bytes"
    moved = [p for p in cache.iterdir() if p.name.endswith("_Mod.zip")]
    assert len(moved) == 1 and moved[0].read_bytes() == b"right bytes"


def test_the_cache_folder_itself_is_never_tidied(tmp_path):
    _downloads, cache = _dirs(tmp_path)
    a = _archive(tmp_path, "Mod.zip", b"data")
    (cache / "Mod.zip").write_bytes(b"data")
    assert wi.tidy_download_folders(ModList(archives=[a]), cache, [cache],
                                    lambda m: None) == 0
    assert (cache / "Mod.zip").is_file()


def test_stops_when_cancelled(tmp_path):
    downloads, cache = _dirs(tmp_path)
    a = _archive(tmp_path, "Mod.zip", b"data")
    (downloads / "Mod.zip").write_bytes(b"data")
    stop = threading.Event()
    stop.set()
    assert wi.tidy_download_folders(ModList(archives=[a]), cache, [downloads],
                                    lambda m: None, cancel=stop) == 0
    assert (downloads / "Mod.zip").is_file()
