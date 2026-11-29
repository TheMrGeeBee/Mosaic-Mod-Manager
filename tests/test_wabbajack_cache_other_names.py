"""A Wabbajack install uses an archive already in the download cache under
another name instead of downloading it again.

Mosaic's own Nexus downloads are named "<name> <mod id> <version> <date>
<key>". Fashionista - Steam asks for NPCs_Improved_27_kxJn5Xgp.rar, which sat
in the cache as "NPCs Improved 165 27 2026-06-18T03-22Z kxJn5Xgp.rar" (2 GB),
and was downloaded again because the install only looked under the list's
name. Four smaller posters/phone archives likewise.
"""
from __future__ import annotations

import threading
from types import SimpleNamespace

import Utils.wabbajack.wabbajack_install as wi
from Utils.wabbajack.wabbajack_hash import hash_file
from Utils.wabbajack.wabbajack_manifest import (
    Archive,
    GameFileSourceState,
    ModList,
    NexusState,
)


def _archive(tmp_path, name, data, state=None):
    src = tmp_path / "src" / name
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(data)
    return Archive(hash=hash_file(src), name=name, size=len(data),
                   state=state or NexusState())


def _cache(tmp_path, files):
    cache = tmp_path / "cache"
    cache.mkdir()
    for name, data in files.items():
        (cache / name).write_bytes(data)
    return cache


def test_finds_the_archive_under_mosaics_nexus_name(tmp_path):
    a = _archive(tmp_path, "NPCs_Improved_27_kxJn5Xgp.rar", b"npcs improved")
    cache = _cache(tmp_path, {"NPCs Improved 165 27 2026-06-18T03-22Z kxJn5Xgp.rar": b"npcs improved"})
    found = wi._cached(a, cache, wi._cache_by_size(cache))
    assert found == cache / "NPCs Improved 165 27 2026-06-18T03-22Z kxJn5Xgp.rar"


def test_same_size_other_bytes_is_not_taken(tmp_path):
    a = _archive(tmp_path, "Mod.rar", b"the right bytes")
    cache = _cache(tmp_path, {"Mod 1 1 2026 key.rar": b"the WRONG bytes"})
    assert wi._cached(a, cache, wi._cache_by_size(cache)) is None


def test_without_the_size_index_only_the_exact_name_counts(tmp_path):
    a = _archive(tmp_path, "Mod.rar", b"data")
    cache = _cache(tmp_path, {"Mod 1 1 2026 key.rar": b"data"})
    assert wi._cached(a, cache) is None


def test_game_files_never_come_from_the_cache_under_another_name(tmp_path):
    a = _archive(tmp_path, "vampire.exe", b"exe", state=GameFileSourceState())
    cache = _cache(tmp_path, {"something.exe": b"exe"})
    assert wi._cached(a, cache, wi._cache_by_size(cache)) is None


def test_download_all_uses_it_instead_of_downloading(tmp_path, monkeypatch):
    a = _archive(tmp_path, "Posters 2D.rar", b"posters")
    cache = _cache(tmp_path, {"Posters 2D 405 1 2026-06-14T05-14Z P36Lz9jm.rar": b"posters"})
    monkeypatch.setattr(wi, "_download_automatic",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("downloaded")))
    cb = SimpleNamespace(on_download_start=lambda *a: None,
                         on_download_finish=lambda *a: None, on_log=lambda *a: None)
    have = wi._download_all([a], cache, nexus_downloader=None, game_root=None,
                            max_workers=1, cb=cb, cancel=threading.Event(),
                            report=wi.WabbajackInstallReport())
    assert have == {a.hash: cache / "Posters 2D 405 1 2026-06-14T05-14Z P36Lz9jm.rar"}


def test_header_counts_it_as_downloaded(tmp_path):
    a = _archive(tmp_path, "Posters 2D.rar", b"posters")
    cache = _cache(tmp_path, {"Posters 2D 405 1 2026-06-14T05-14Z P36Lz9jm.rar": b"posters"})
    st = wi.download_status(ModList(archives=[a]), None, cache)
    assert (st.cached, st.to_fetch) == (1, 0)
