"""Mosaic keeps its hash cache (.mosaic_hashes.json) in the download cache,
never in the user's Downloads folder.

Downloads is a temporary folder Mosaic only watches. Checking a manual
download found there used to write .mosaic_hashes.json next to it, and the
file stayed behind after the archives were moved out.
"""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import Utils.wabbajack.wabbajack_hash as wh
import Utils.wabbajack.wabbajack_install as wi
from Utils.wabbajack.wabbajack_manifest import Archive, ManualState, ModList


def _archive(tmp_path, name, data):
    src = tmp_path / "src" / name
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(data)
    return Archive(hash=wh.hash_file(src), name=name, size=len(data),
                   state=ManualState(url="https://example.org"))


def _dirs(tmp_path):
    downloads, cache = tmp_path / "Downloads", tmp_path / "cache"
    downloads.mkdir()
    cache.mkdir()
    return downloads, cache


def test_persist_false_writes_nothing_but_remembers_for_the_run(tmp_path, monkeypatch):
    f = tmp_path / "Downloads" / "a.zip"
    f.parent.mkdir()
    f.write_bytes(b"abc")
    first = wh.cached_hash_file(f, persist=False)
    wh.flush_hash_cache()
    assert not (f.parent / wh.HASH_CACHE_NAME).exists()
    monkeypatch.setattr(wh, "hash_file", lambda p: (_ for _ in ()).throw(AssertionError("re-read")))
    assert wh.cached_hash_file(f, persist=False) == first


def test_tidy_leaves_no_hash_file_in_downloads_and_carries_the_hash(tmp_path, monkeypatch):
    downloads, cache = _dirs(tmp_path)
    a = _archive(tmp_path, "Clan_Quest_UPgraded_6.exe", b"installer bytes")
    (downloads / a.name).write_bytes(b"installer bytes")
    # An old hash file from before the fix: its hashes are used, then it goes.
    (downloads / wh.HASH_CACHE_NAME).write_text("{}")
    logs = []
    assert wi.tidy_download_folders(ModList(archives=[a]), cache, [downloads], logs.append) == 1
    wh.flush_hash_cache()

    assert sorted(p.name for p in downloads.iterdir()) == []
    assert any("removed Mosaic's old" in m for m in logs)
    remembered = json.loads((cache / wh.HASH_CACHE_NAME).read_text())
    assert remembered[a.name][2] == a.hash
    # The moved file isn't read again: the carried hash answers.
    monkeypatch.setattr(wh, "hash_file", lambda p: (_ for _ in ()).throw(AssertionError("re-read")))
    assert wi._cached(a, cache) == cache / a.name


def test_install_check_of_a_found_download_writes_nothing_there(tmp_path):
    downloads, cache = _dirs(tmp_path)
    a = _archive(tmp_path, "BLOODLINES_EXTREME_2.2.11.zip", b"extreme")
    (downloads / a.name).write_bytes(b"extreme")
    cb = SimpleNamespace(on_download_start=lambda *x: None, on_download_finish=lambda *x: None,
                         on_log=lambda *x: None, request_manual_download=None)
    have = wi._download_all([a], cache, nexus_downloader=None, game_root=None,
                            max_workers=1, cb=cb, cancel=threading.Event(),
                            report=wi.WabbajackInstallReport(), manual_folders=[downloads],
                            pre_resolved={a.hash: downloads / a.name})
    wh.flush_hash_cache()
    assert have == {a.hash: cache / a.name}
    assert list(downloads.iterdir()) == []
    assert json.loads((cache / wh.HASH_CACHE_NAME).read_text())[a.name][2] == a.hash
