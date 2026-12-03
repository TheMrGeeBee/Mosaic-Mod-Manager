"""The download-cache journal (Utils.cache_journal): Mosaic's own removals
are journalled with a reason once they really happened, and an archive that
leaves the cache any other way is caught by the next audit."""
from __future__ import annotations

import shutil
import threading

import pytest
import requests

from Utils import cache_journal as cj


@pytest.fixture
def cache(tmp_path, monkeypatch):
    root = tmp_path / "download_cache"
    (root / "Vampire").mkdir(parents=True)
    logs = tmp_path / "logs"
    logs.mkdir()
    monkeypatch.setattr(cj, "_cache_root", lambda: root)
    monkeypatch.setattr(cj, "_logs_dir", lambda: logs)
    monkeypatch.setattr(cj, "_inventory_path", lambda: tmp_path / cj.INVENTORY_NAME)
    return root


def _journal(cache):
    path = cache.parent / "logs" / cj.JOURNAL_NAME
    return path.read_text(encoding="utf-8").splitlines() if path.is_file() else []


def _archive(cache, name, data=b"x" * 10):
    path = cache / "Vampire" / name
    path.write_bytes(data)
    return path


def test_only_archives_are_tracked(cache):
    _archive(cache, "BE_2.2.11.zip")
    _archive(cache, "BE_2.2.11.zip.fileid")
    _archive(cache, "BE_2.2.11.zip.meta")
    (cache / "Vampire" / "mosaic_bundle_1").mkdir()
    (cache / "Vampire" / "mosaic_bundle_1" / "inner.7z").write_bytes(b"temp")
    assert set(cj.snapshot(cache)) == {"Vampire/BE_2.2.11.zip"}


def test_a_file_that_vanishes_with_no_record_is_reported(cache):
    gone = _archive(cache, "BLOODLINES_EXTREME_2.2.11.zip")
    _archive(cache, "kept.7z")
    assert cj.audit() == []                         # first look: nothing to compare
    gone.unlink()
    lines = cj.audit("test")
    assert len(lines) == 1
    assert lines[0].startswith("VANISHED  Vampire/BLOODLINES_EXTREME_2.2.11.zip")
    assert "no Mosaic record of removing it" in lines[0] and "[test]" in lines[0]
    assert any("VANISHED" in line for line in _journal(cache))
    assert cj.audit() == []                         # reported once


def test_a_removal_is_journaled_and_not_reported_again(cache):
    path = _archive(cache, "old.zip", b"y" * 2048)
    cj.audit()
    logged = []
    with cj.changing(path, "removed", "Downloads: Remove Selected", log=logged.append):
        path.unlink()
    journal = _journal(cache)
    assert len(journal) == 1
    assert "REMOVED  Vampire/old.zip  (2.0 KB)  -- Downloads: Remove Selected" in journal[0]
    assert logged == ["Download cache: removed old.zip (Downloads: Remove Selected)"]
    assert cj.audit() == []


def test_a_failed_removal_is_not_journaled_and_stays_tracked(cache):
    """The journal must not claim a removal that didn't happen, and the file
    must stay on the list so a later removal by something else is caught."""
    path = _archive(cache, "BE_v2.2.12.zip")
    cj.audit()
    with pytest.raises(PermissionError):
        with cj.changing(path, "removed", "Downloads: Remove Selected"):
            raise PermissionError("read-only")
    assert _journal(cache) == []
    path.unlink()                                   # then something else deletes it
    (line,) = cj.audit()
    assert line.startswith("VANISHED  Vampire/BE_v2.2.12.zip")


def test_an_overwrite_is_journaled_only_when_it_finished(cache):
    path = _archive(cache, "list.wabbajack")
    with pytest.raises(OSError):
        with cj.changing(path, "overwritten", "x"):
            raise OSError("disk full")
    assert _journal(cache) == []
    with cj.changing(path, "overwritten", "downloaded again"):
        path.write_bytes(b"new")
    (line,) = _journal(cache)
    assert line.split("]  ", 1)[1].startswith("OVERWRITTEN  Vampire/list.wabbajack")


def test_a_size_change_with_no_record_is_reported(cache):
    path = _archive(cache, "list.wabbajack", b"a" * 100)
    cj.audit()
    path.write_bytes(b"b" * 50)
    (line,) = cj.audit()
    assert line.startswith("CHANGED  Vampire/list.wabbajack")


def test_paths_outside_the_cache_sidecars_and_missing_files_are_ignored(cache, tmp_path):
    outside = tmp_path / "Downloads" / "a.zip"
    outside.parent.mkdir()
    outside.write_bytes(b"z")
    cj.note(outside, "overwritten", "x")
    cj.note(_archive(cache, "a.zip.fileid"), "overwritten", "x")
    cj.note(cache / "Vampire" / "missing.zip", "overwritten", "x")
    assert _journal(cache) == []


def test_a_moved_cache_root_is_not_reported_as_everything_vanishing(cache, tmp_path, monkeypatch):
    _archive(cache, "a.zip")
    cj.audit()
    other = tmp_path / "elsewhere"
    other.mkdir()
    monkeypatch.setattr(cj, "_cache_root", lambda: other)
    assert cj.audit() == []


def test_the_journal_rolls_over(cache, monkeypatch):
    monkeypatch.setattr(cj, "_MAX_JOURNAL", 100)
    for i in range(10):
        cj.note(_archive(cache, f"f{i}.zip"), "overwritten", "a reason long enough to fill it")
    logs = cache.parent / "logs"
    assert (logs / (cj.JOURNAL_NAME + ".old")).is_file()
    assert len(_journal(cache)) < 10


def test_clearing_a_folder_journals_every_archive_that_went(cache):
    _archive(cache, "a.zip")
    _archive(cache, "b.7z")
    _archive(cache, "b.7z.fileid")
    with cj.changing_folder(cache / "Vampire", "removed", "Cache Manager: Clear"):
        shutil.rmtree(cache / "Vampire")
    journal = _journal(cache)
    assert len(journal) == 2 and all("Cache Manager: Clear" in line for line in journal)


def test_delete_archive_and_sidecar_journals_its_reason(cache):
    from Nexus.nexus_download import delete_archive_and_sidecar
    path = _archive(cache, "mod-1-2.7z")
    delete_archive_and_sidecar(path, "installed, archive no longer needed")
    assert not path.exists()
    (line,) = _journal(cache)
    assert "REMOVED  Vampire/mod-1-2.7z" in line and "no longer needed" in line


@pytest.mark.parametrize("fail_at", ["request", "midway", "cancel"])
def test_a_failed_wabbajack_download_keeps_the_cached_copy(cache, monkeypatch, fail_at):
    """A failed download -- even a 404 before any byte -- used to delete the
    cached archive of the same name. Now it only ever writes a .part."""
    from Utils.wabbajack.downloaders import loverslab_source as ll
    from Utils.wabbajack.wabbajack_manifest import LoversLabState
    dest = _archive(cache, "good.7z", b"the good cached copy")
    cancel = threading.Event()

    class Resp:
        headers = {"Content-Type": "application/octet-stream", "Content-Length": "10"}
        url = "https://www.loverslab.com/files/file/1"
        text = ""

        def raise_for_status(self):
            if fail_at == "request":
                raise requests.HTTPError("404 Client Error")

        def iter_content(self, _n):
            yield b"new bytes "
            if fail_at == "midway":
                raise requests.ConnectionError("reset")
            if fail_at == "cancel":
                cancel.set()
                yield b"more"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def close(self):
            pass

    class Session:
        def __init__(self):
            self.cookies = requests.cookies.RequestsCookieJar()
            self.headers = {}

        def get(self, *a, **kw):
            return Resp()

        def close(self):
            pass

    monkeypatch.setattr(ll.requests, "Session", Session)
    result = ll.download_loverslab(LoversLabState(url=Resp.url), dest, cancel=cancel,
                                   cookies={"a": "b"})
    assert not result.success
    assert dest.read_bytes() == b"the good cached copy"
    assert not (dest.parent / "good.7z.part").exists()
    assert _journal(cache) == []


def _wj_download(cache, monkeypatch, served: bytes, wanted: bytes, name="mod.7z"):
    from Utils.wabbajack import wabbajack_install as wi
    from Utils.wabbajack.downloaders.http_source import WabbajackDownloadResult
    from Utils.wabbajack.downloaders.partial import writing
    from Utils.wabbajack.wabbajack_hash import hash_bytes
    from Utils.wabbajack.wabbajack_manifest import Archive, HttpState

    def downloader(state, path, *, progress_cb=None, cancel=None):
        with writing(path) as fh:
            fh.write(served)
        return WabbajackDownloadResult(success=True, file_path=path)
    monkeypatch.setattr(wi, "resolve_downloader", lambda state: downloader)
    archive = Archive(hash=hash_bytes(wanted), name=name, size=len(wanted),
                      state=HttpState(url="https://example.invalid/" + name))
    return wi._download_automatic(
        archive, cache / "Vampire", nexus_downloader=None, game_root=None,
        cb=wi.WabbajackInstallCallbacks(), cancel=threading.Event())


def _files(cache):
    return sorted(p.name for p in (cache / "Vampire").iterdir() if not p.name.startswith("."))


@pytest.mark.parametrize("right", [False, True])
def test_a_download_never_replaces_a_cached_file(cache, monkeypatch, right):
    """A complete download with the wrong bytes used to replace the cached
    archive and then be deleted by the hash check. Now a download is checked
    first and, when the name is taken by another file, kept beside it."""
    good = b"what the modlist wants"
    dest = _archive(cache, "mod.7z", b"an older copy")
    path, why = _wj_download(cache, monkeypatch, good if right else b"other build", good)
    assert dest.read_bytes() == b"an older copy"
    assert _journal(cache) == []
    if right:
        assert why == "" and path.name.endswith("_mod.7z") and path.read_bytes() == good
        assert _files(cache) == sorted(["mod.7z", path.name])
    else:
        assert path is None and "hash" in why
        assert _files(cache) == ["mod.7z"]


def test_a_download_takes_its_name_when_it_is_free(cache, monkeypatch):
    path, why = _wj_download(cache, monkeypatch, b"fresh", b"fresh")
    assert why == "" and path == cache / "Vampire" / "mod.7z"
    assert path.read_bytes() == b"fresh" and _files(cache) == ["mod.7z"]


def test_two_archives_with_one_file_name_both_stay_cached(cache, monkeypatch):
    first, _ = _wj_download(cache, monkeypatch, b"texture pack A", b"texture pack A")
    second, _ = _wj_download(cache, monkeypatch, b"texture pack B", b"texture pack B")
    assert first.read_bytes() == b"texture pack A"
    assert second.read_bytes() == b"texture pack B"
    assert first != second and len(_files(cache)) == 2


@pytest.mark.parametrize("hard_links", [True, False])
def test_both_taken_slots_are_kept_and_the_next_name_is_used(cache, monkeypatch, hard_links):
    """Neither the plain name nor <hash>_<name> is ever replaced, with or
    without hard links."""
    import os

    from Utils.wabbajack.wabbajack_hash import hash_bytes
    if not hard_links:
        def no_link(*a, **kw):
            raise OSError(95, "Operation not supported")
        monkeypatch.setattr(os, "link", no_link)
    good = b"the archive"
    prefix = hash_bytes(good).replace("/", "_")
    plain = _archive(cache, "mod.7z", b"another archive")
    hashed = _archive(cache, f"{prefix}_mod.7z", b"something else")
    path, why = _wj_download(cache, monkeypatch, good, good)
    assert why == "" and path.name == f"{prefix}_2_mod.7z" and path.read_bytes() == good
    assert plain.read_bytes() == b"another archive"
    assert hashed.read_bytes() == b"something else"
    assert _journal(cache) == []
    assert not any(p.name.endswith((".download", ".part")) for p in (cache / "Vampire").iterdir())


def test_without_hard_links_a_free_name_is_still_claimed(cache, monkeypatch):
    import os

    def no_link(*a, **kw):
        raise OSError(95, "Operation not supported")
    monkeypatch.setattr(os, "link", no_link)
    path, why = _wj_download(cache, monkeypatch, b"fresh", b"fresh")
    assert why == "" and path == cache / "Vampire" / "mod.7z" and path.read_bytes() == b"fresh"
    assert _files(cache) == ["mod.7z"]


def _no_hard_links(monkeypatch):
    import os

    def no_link(*a, **kw):
        raise OSError(95, "Operation not supported")
    monkeypatch.setattr(os, "link", no_link)


def test_a_failed_move_leaves_nothing_behind(cache, monkeypatch):
    from Utils.wabbajack import wabbajack_install as wi
    _no_hard_links(monkeypatch)

    def failing(src, dst):
        raise OSError(5, "I/O error")
    monkeypatch.setattr(wi, "_rename_noreplace", failing)
    path, why = _wj_download(cache, monkeypatch, b"fresh", b"fresh")
    assert path is None and "download cache" in why
    assert _files(cache) == []                      # no mod.7z, no .download


def test_the_no_replace_rename_never_replaces(tmp_path):
    from Utils.wabbajack.wabbajack_install import _rename_noreplace
    src, dst = tmp_path / "new", tmp_path / "taken"
    src.write_bytes(b"new")
    dst.write_bytes(b"someone else's archive")
    result = _rename_noreplace(src, dst)
    if result is None:
        pytest.skip("renameat2 RENAME_NOREPLACE not available here")
    assert result is False and dst.read_bytes() == b"someone else's archive"
    free = tmp_path / "free"
    assert _rename_noreplace(src, free) is True and free.read_bytes() == b"new"


def test_without_link_or_no_replace_rename_a_unique_name_is_used(cache, monkeypatch):
    from Utils.wabbajack import wabbajack_install as wi
    _no_hard_links(monkeypatch)
    monkeypatch.setattr(wi, "_rename_noreplace", lambda src, dst: None)
    path, why = _wj_download(cache, monkeypatch, b"fresh", b"fresh")
    assert why == "" and path.name.endswith("_mod.7z") and path.read_bytes() == b"fresh"
    assert not (cache / "Vampire" / "mod.7z").exists()     # the shared name is never written
    assert _files(cache) == [path.name]


def test_an_audit_during_a_removal_does_not_call_it_vanished(cache):
    path = _archive(cache, "busy.zip")
    cj.audit()
    with cj.changing(path, "removed", "Downloads: Remove Selected"):
        path.unlink()
        assert cj.audit() == []                     # mid-removal: not "vanished"
    assert any("REMOVED  Vampire/busy.zip" in line for line in _journal(cache))
    assert not any("VANISHED" in line for line in _journal(cache))
    assert cj.audit() == []


def test_an_audit_during_an_overwrite_does_not_call_it_changed(cache):
    path = _archive(cache, "rev3.7z", b"x" * 100)
    cj.audit()
    with cj.open_for_overwrite(path, "Nexus: collection archive downloaded again") as fh:
        fh.write(b"half")
        assert cj.audit() == []                     # mid-write: not "changed"
    journal = _journal(cache)
    assert len(journal) == 1 and "OVERWRITTEN  Vampire/rev3.7z" in journal[0]
    assert cj.audit() == []


def test_each_wabbajack_download_attempt_gets_its_own_staging_file(cache, monkeypatch):
    """Two workers fetching archives with the same file name must not share
    the file one of them has already checked."""
    from Utils.wabbajack import wabbajack_install as wi
    from Utils.wabbajack.downloaders.http_source import WabbajackDownloadResult
    from Utils.wabbajack.wabbajack_manifest import Archive, HttpState
    paths = []

    def downloader(state, path, *, progress_cb=None, cancel=None):
        paths.append(path)
        return WabbajackDownloadResult(success=False, error="offline")
    monkeypatch.setattr(wi, "resolve_downloader", lambda state: downloader)
    for h in ("AAAAAAAAAAA=", "BBBBBBBBBBB="):
        archive = Archive(hash=h, name="Textures.7z", size=1,
                          state=HttpState(url="https://example.invalid/t.7z"))
        wi._download_automatic(archive, cache / "Vampire", nexus_downloader=None,
                               game_root=None, cb=wi.WabbajackInstallCallbacks(),
                               cancel=threading.Event())
    assert len(set(paths)) == 2
    assert all(p.name.startswith("Textures.7z.") and p.suffix == wi.STAGED_SUFFIX
               for p in paths)


def test_an_overwrite_whose_open_fails_is_not_journaled(cache):
    path = _archive(cache, "rev3.7z")
    path.chmod(0o444)
    try:
        with pytest.raises(PermissionError):
            with cj.open_for_overwrite(path, "Nexus: collection archive downloaded again"):
                pass
    finally:
        path.chmod(0o644)
    assert _journal(cache) == []
    with cj.open_for_overwrite(path, "Nexus: collection archive downloaded again") as fh:
        fh.write(b"new")
    (line,) = _journal(cache)
    assert "OVERWRITTEN  Vampire/rev3.7z  (10 B)" in line


def test_a_finished_wabbajack_download_replaces_the_cached_copy(cache):
    from Utils.wabbajack.downloaders.partial import writing
    dest = _archive(cache, "good.7z", b"old")
    with writing(dest) as fh:
        fh.write(b"new")
    assert dest.read_bytes() == b"new"
    (line,) = _journal(cache)
    assert "OVERWRITTEN  Vampire/good.7z" in line


@pytest.mark.parametrize("unique", [False, True])
def test_a_sizeless_archive_filed_under_another_name_is_found_again(cache, monkeypatch, unique):
    """Without a size in the modlist, only names find it: the next run must not
    download it again."""
    from Utils.wabbajack import wabbajack_install as wi
    from Utils.wabbajack.wabbajack_hash import hash_bytes
    from Utils.wabbajack.wabbajack_manifest import Archive, HttpState
    if unique:
        _no_hard_links(monkeypatch)
        monkeypatch.setattr(wi, "_rename_noreplace", lambda src, dst: None)
    else:
        _archive(cache, "mod.7z", b"another archive")
    path, why = _wj_download(cache, monkeypatch, b"fresh", b"fresh")
    assert why == "" and path.name != "mod.7z"
    archive = Archive(hash=hash_bytes(b"fresh"), name="mod.7z", size=0,
                      state=HttpState(url="https://example.invalid/mod.7z"))
    assert wi._cached(archive, cache / "Vampire", by_size={}) == path


def test_a_cache_file_vanishing_mid_lookup_is_just_not_cached(cache, monkeypatch):
    from pathlib import Path

    from Utils.wabbajack import wabbajack_install as wi
    from Utils.wabbajack.wabbajack_hash import hash_bytes
    from Utils.wabbajack.wabbajack_manifest import Archive, HttpState
    prefix = hash_bytes(b"x").replace("/", "_")
    _archive(cache, "mod.7z", b"x")
    _archive(cache, f"{prefix}_mod.7z", b"x")
    real_stat = Path.stat

    def gone(self, *a, **kw):
        if self.name.endswith("mod.7z") and not kw and not a:
            raise FileNotFoundError(self)
        return real_stat(self, *a, **kw)
    monkeypatch.setattr(Path, "stat", gone)
    archive = Archive(hash=hash_bytes(b"x"), name="mod.7z", size=1,
                      state=HttpState(url="https://example.invalid/mod.7z"))
    assert wi._cached(archive, cache / "Vampire", by_size={}) is None


def test_a_size_match_vanishing_mid_check_moves_on_to_the_next(cache, monkeypatch):
    from Utils.wabbajack import wabbajack_install as wi
    from Utils.wabbajack.wabbajack_hash import hash_bytes
    from Utils.wabbajack.wabbajack_manifest import Archive, HttpState
    gone = _archive(cache, "first other name.7z", b"x")
    keep = _archive(cache, "second other name.7z", b"x")
    real = wi.cached_hash_file

    def hashing(path, **kw):
        if path == gone:
            raise FileNotFoundError(path)
        return real(path, **kw)
    monkeypatch.setattr(wi, "cached_hash_file", hashing)
    archive = Archive(hash=hash_bytes(b"x"), name="mod.7z", size=1,
                      state=HttpState(url="https://example.invalid/mod.7z"))
    assert wi._cached(archive, cache / "Vampire", by_size={1: [gone, keep]}) == keep


@pytest.mark.parametrize("nexus", [False, True])
def test_a_download_that_cant_be_read_for_its_hash_check_is_not_deleted(
        cache, monkeypatch, nexus):
    """An unreadable file is no evidence it's the wrong one: a finished Nexus
    download stays in the cache; only a staging copy is cleared."""
    from Utils.wabbajack import wabbajack_install as wi
    from Utils.wabbajack.downloaders.http_source import WabbajackDownloadResult
    from Utils.wabbajack.wabbajack_manifest import Archive, HttpState, NexusState
    done = _archive(cache, "Mod 12 1.0 key.7z", b"finished")

    def unreadable(path, **kw):
        raise PermissionError(13, "Permission denied", str(path))
    monkeypatch.setattr(wi, "cached_hash_file", unreadable)
    if nexus:
        monkeypatch.setattr(wi, "download_nexus", lambda *a, **kw: WabbajackDownloadResult(
            success=True, file_path=done))
        state = NexusState()
    else:
        def downloader(st, path, *, progress_cb=None, cancel=None):
            path.write_bytes(b"finished")
            return WabbajackDownloadResult(success=True, file_path=path)
        monkeypatch.setattr(wi, "resolve_downloader", lambda st: downloader)
        state = HttpState(url="https://example.invalid/mod.7z")
    archive = Archive(hash="AAAAAAAAAAA=", name="mod.7z", size=8, state=state)
    path, why = wi._download_automatic(
        archive, cache / "Vampire", nexus_downloader=object(), game_root=None,
        cb=wi.WabbajackInstallCallbacks(), cancel=threading.Event())
    assert path is None and "couldn't read" in why
    assert done.read_bytes() == b"finished"
    assert _journal(cache) == []
    assert not any(p.name.endswith(".download") for p in (cache / "Vampire").iterdir())


@pytest.mark.parametrize("err", [5, 13])            # EIO, EACCES
def test_a_stat_error_on_a_finished_nexus_download_does_not_delete_it(
        cache, monkeypatch, err):
    """Path.is_file() swallows these on Python 3.14; the strict check must not."""
    import os

    from Utils.wabbajack import wabbajack_install as wi
    from Utils.wabbajack.downloaders.http_source import WabbajackDownloadResult
    from Utils.wabbajack.wabbajack_manifest import Archive, NexusState
    done = _archive(cache, "Mod 12 1.0 key.7z", b"finished")
    real_stat = os.stat

    def failing_stat(p, *a, **kw):
        if os.fspath(p) == os.fspath(done):
            raise OSError(err, os.strerror(err), os.fspath(p))
        return real_stat(p, *a, **kw)
    monkeypatch.setattr(wi, "download_nexus", lambda *a, **kw: WabbajackDownloadResult(
        success=True, file_path=done))
    monkeypatch.setattr(os, "stat", failing_stat)
    archive = Archive(hash="AAAAAAAAAAA=", name="mod.7z", size=8, state=NexusState())
    path, why = wi._download_automatic(
        archive, cache / "Vampire", nexus_downloader=object(), game_root=None,
        cb=wi.WabbajackInstallCallbacks(), cancel=threading.Event())
    monkeypatch.undo()
    assert path is None and "couldn't read" in why
    assert done.read_bytes() == b"finished"
    assert _journal(cache) == []


def test_a_failing_staging_cleanup_does_not_stop_the_worker(cache, monkeypatch):
    from pathlib import Path

    from Utils.wabbajack import wabbajack_install as wi
    from Utils.wabbajack.downloaders.http_source import WabbajackDownloadResult
    from Utils.wabbajack.wabbajack_manifest import Archive, HttpState

    def downloader(st, path, *, progress_cb=None, cancel=None):
        path.write_bytes(b"finished")
        return WabbajackDownloadResult(success=True, file_path=path)

    def unreadable(path, **kw):
        raise PermissionError(13, "Permission denied", str(path))
    real_unlink = Path.unlink

    def read_only(self, *a, **kw):
        if self.name.endswith(".download"):
            raise OSError(30, "Read-only file system", str(self))
        return real_unlink(self, *a, **kw)
    monkeypatch.setattr(wi, "resolve_downloader", lambda st: downloader)
    monkeypatch.setattr(wi, "cached_hash_file", unreadable)
    monkeypatch.setattr(Path, "unlink", read_only)
    logged = []
    cb = wi.WabbajackInstallCallbacks(on_log=logged.append)
    archive = Archive(hash="AAAAAAAAAAA=", name="mod.7z", size=8,
                      state=HttpState(url="https://example.invalid/mod.7z"))
    path, why = wi._download_automatic(
        archive, cache / "Vampire", nexus_downloader=None, game_root=None,
        cb=cb, cancel=threading.Event())
    assert path is None and "couldn't read" in why
    assert any("temporary download" in line for line in logged)


def test_a_stale_remembered_hash_never_gets_a_nexus_download_deleted(cache, monkeypatch):
    """The folder's hash file says 'wrong archive' for this name, size and
    time, but the file now holds the right bytes: it must be read fresh."""
    import os

    from Utils.wabbajack import wabbajack_hash as wh
    from Utils.wabbajack import wabbajack_install as wi
    from Utils.wabbajack.downloaders.http_source import WabbajackDownloadResult
    from Utils.wabbajack.wabbajack_hash import hash_bytes
    from Utils.wabbajack.wabbajack_manifest import Archive, NexusState
    done = _archive(cache, "Mod 12 1.0 key.7z", b"finished")
    st = os.stat(done)
    with wh._hash_cache_lock:
        wh._load_cache(done.parent)[done.name] = [st.st_size, st.st_mtime_ns,
                                                  hash_bytes(b"the old archive")]
    monkeypatch.setattr(wi, "download_nexus", lambda *a, **kw: WabbajackDownloadResult(
        success=True, file_path=done))
    archive = Archive(hash=hash_bytes(b"finished"), name="mod.7z", size=8, state=NexusState())
    path, why = wi._download_automatic(
        archive, cache / "Vampire", nexus_downloader=object(), game_root=None,
        cb=wi.WabbajackInstallCallbacks(), cancel=threading.Event())
    assert path == done and why == ""
    assert done.read_bytes() == b"finished" and _journal(cache) == []
