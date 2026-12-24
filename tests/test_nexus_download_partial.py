"""A Nexus download survives a broken progress display, and one that does fail
leaves nothing behind.

Closing the Nexus tab while 8 files were downloading made the progress signal
raise, which failed the mirror for 7 of them. Their partial files stayed, so the
next mirror saved the archive as ``Name (1).zip``. (2026-12-24)"""
from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from Nexus import nexus_download  # noqa: E402
from Nexus.nexus_api import NexusDownloadLink  # noqa: E402
from Nexus.nexus_download import NexusDownloader  # noqa: E402

NAME = "Cool Mod-12345-1-0-1700000000.7z"
CHUNKS = [b"a" * 100, b"b" * 100, b"c" * 100]


class FakeAPI:
    def get_download_links(self, **kw):
        return [NexusDownloadLink(name=n, short_name=n, URI=f"https://example.invalid/{n}")
                for n in ("bad", "good")]


class FakeResponse:
    """Streams CHUNKS; the "bad" mirror drops the connection after two."""

    def __init__(self, url):
        self.bad = url.endswith("bad")
        self.headers = {"Content-Length": "300"}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def raise_for_status(self):
        pass

    def iter_content(self, _size):
        yield from CHUNKS[:2]
        if self.bad:
            raise ConnectionError("connection dropped")
        yield CHUNKS[2]


@pytest.fixture
def mirrors(monkeypatch):
    """Record the mirrors asked for; "bad" fails partway."""
    monkeypatch.setattr(nexus_download, "_in_flight", {})
    asked = []

    def get(url, **_kw):
        asked.append(url.rsplit("/", 1)[1])
        return FakeResponse(url)
    monkeypatch.setattr(nexus_download.requests, "get", get)
    return asked


def _download(dest, **kw):
    return NexusDownloader(FakeAPI(), download_dir=dest).download_file(
        game_domain="skyrimspecialedition", mod_id=12345, file_id=678,
        dest_dir=dest, known_file_name=NAME, **kw)


def _names(folder):
    return sorted(p.name for p in folder.iterdir())


def test_next_mirror_saves_under_the_real_name(tmp_path, mirrors):
    result = _download(tmp_path)

    assert mirrors == ["bad", "good"]
    assert result.success and result.file_path == tmp_path / NAME
    assert result.file_path.read_bytes() == b"".join(CHUNKS)
    assert _names(tmp_path) == [NAME, NAME + ".fileid"]


def test_nothing_left_when_every_mirror_fails(tmp_path, mirrors, monkeypatch):
    monkeypatch.setattr(FakeAPI, "get_download_links", lambda self, **kw: [
        NexusDownloadLink(name="bad", short_name="bad", URI="https://example.invalid/bad")])

    result = _download(tmp_path)

    assert not result.success and "connection dropped" in result.error
    assert _names(tmp_path) == []


def test_cancel_removes_the_sidecar_too(tmp_path, mirrors):
    cancel = threading.Event()

    result = _download(tmp_path, cancel=cancel, progress_cb=lambda d, t: cancel.set())

    assert not result.success and result.error == "Download cancelled"
    assert mirrors == ["bad"]           # a cancel doesn't try the next mirror
    assert _names(tmp_path) == []


def test_a_failed_download_leaves_other_files_alone(tmp_path, mirrors):
    """An archive of the same name that was there first is not this download's
    partial."""
    other = tmp_path / NAME
    other.write_bytes(b"other file")
    (tmp_path / (NAME + ".fileid")).write_text("999")

    result = _download(tmp_path)

    assert result.success and result.file_path != other
    assert other.read_bytes() == b"other file"
    assert (tmp_path / (NAME + ".fileid")).read_text() == "999"


def test_broken_progress_does_not_fail_the_download(tmp_path, mirrors, monkeypatch):
    monkeypatch.setattr(FakeAPI, "get_download_links", lambda self, **kw: [
        NexusDownloadLink(name="good", short_name="good", URI="https://example.invalid/good")])
    logged, seen = [], []
    monkeypatch.setattr(nexus_download, "app_log", logged.append)

    def progress(done, total):
        seen.append(done)
        raise TypeError("view is gone")

    result = _download(tmp_path, progress_cb=progress)

    assert result.success and mirrors == ["good"]
    assert result.file_path.read_bytes() == b"".join(CHUNKS)
    assert seen == [100, 200, 300]      # still tried: the error may pass
    assert sum("view is gone" in line for line in logged) == 1


@pytest.mark.parametrize("finished", [True, False])
def test_a_failed_download_keeps_another_downloads_file(tmp_path, mirrors, monkeypatch, finished):
    """This download's partial was deleted (by hand, say) and another download
    took over the name. Failing now must not delete the other's file."""
    monkeypatch.setattr(FakeAPI, "get_download_links", lambda self, **kw: [
        NexusDownloadLink(name="bad", short_name="bad", URI="https://example.invalid/bad")])
    dest = tmp_path / NAME
    others = []

    def take_over(done, total):
        if others:
            return
        nexus_download.delete_archive_and_sidecar(dest)
        path, fh = nexus_download._create_archive(dest, 678)
        assert path == dest
        fh.write(b"the other download")
        fh.flush()
        if finished:
            fh.close()
        others.append(fh)

    result = _download(tmp_path, progress_cb=take_over)

    assert others and not result.success
    assert dest.read_bytes() == b"the other download"
    assert _names(tmp_path) == [NAME, NAME + ".fileid"]
    others[0].close()


def test_downloads_of_one_name_never_share_a_file(tmp_path):
    barrier, made = threading.Barrier(8), []

    def create():
        barrier.wait()
        made.append(nexus_download._create_archive(tmp_path / NAME, 678))
    threads = [threading.Thread(target=create) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for _path, fh in made:
        fh.close()

    assert len({path for path, _fh in made}) == 8


def _only_good(monkeypatch):
    monkeypatch.setattr(FakeAPI, "get_download_links", lambda self, **kw: [
        NexusDownloadLink(name="good", short_name="good", URI="https://example.invalid/good")])


@pytest.mark.parametrize("size", [300, 0])      # 0: Nexus gave no size
def test_same_file_twice_at_once(tmp_path, mirrors, monkeypatch, size):
    """The second download used to delete the first one's file as a leftover
    partial, and both ended up with one path."""
    _only_good(monkeypatch)
    second = []

    def progress(done, total):
        if not second:
            second.append(None)
            second[0] = _download(tmp_path, expected_size_bytes=size)

    first = _download(tmp_path, expected_size_bytes=size, progress_cb=progress)

    assert first.success and second[0].success and not second[0].from_cache
    assert first.file_path == tmp_path / NAME != second[0].file_path
    for result in (first, second[0]):
        assert result.file_path.read_bytes() == b"".join(CHUNKS)
        assert nexus_download._read_sidecar_file_id(result.file_path) == 678
    assert not nexus_download._in_flight


def test_leftover_replaced_since_the_lookup_is_kept(tmp_path, mirrors, monkeypatch):
    """Another download can finish between finding a partial and deleting it."""
    _only_good(monkeypatch)
    archive = tmp_path / NAME
    archive.write_bytes(b"a" * 100)
    (tmp_path / (NAME + ".fileid")).write_text("678")
    real, lookups = nexus_download._find_cached_archive, []

    def lookup(*args, **kw):
        found = real(*args, **kw)
        if not lookups:
            archive.write_bytes(b"d" * 300)     # finished by the other one
        lookups.append(found)
        return found
    monkeypatch.setattr(nexus_download, "_find_cached_archive", lookup)

    result = _download(tmp_path, expected_size_bytes=300)

    assert lookups[0] == (archive, False)
    assert result.from_cache and result.file_path == archive
    assert archive.read_bytes() == b"d" * 300 and mirrors == []


def test_real_leftover_is_still_replaced(tmp_path, mirrors, monkeypatch):
    _only_good(monkeypatch)
    (tmp_path / NAME).write_bytes(b"a" * 100)
    (tmp_path / (NAME + ".fileid")).write_text("678")

    result = _download(tmp_path, expected_size_bytes=300)

    assert result.file_path == tmp_path / NAME
    assert result.file_path.read_bytes() == b"".join(CHUNKS)
    assert _names(tmp_path) == [NAME, NAME + ".fileid"]


def test_failed_download_is_no_longer_in_flight(tmp_path, mirrors):
    _download(tmp_path)         # "bad" fails, "good" succeeds
    assert not nexus_download._in_flight


def test_failed_download_leaves_a_newer_one_in_flight(tmp_path, mirrors, monkeypatch):
    """The name is free as soon as the failed download's partial is deleted. A
    download that takes it before the failed one signs off stays protected."""
    monkeypatch.setattr(FakeAPI, "get_download_links", lambda self, **kw: [
        NexusDownloadLink(name="bad", short_name="bad", URI="https://example.invalid/bad")])
    real, newer = nexus_download._delete_partial, []

    def delete_then_reuse(dest, fh, reason):
        real(dest, fh, reason)
        newer.append(nexus_download._create_archive(dest, 678))
    monkeypatch.setattr(nexus_download, "_delete_partial", delete_then_reuse)

    result = _download(tmp_path, expected_size_bytes=300)

    (path, fh), = newer
    with fh:
        assert not result.success and path == tmp_path / NAME
        lookup = (tmp_path, NAME, 300, 12345, 678)
        assert nexus_download._find_cached_archive(*lookup) == (None, False)
    nexus_download._finish_archive(path, fh)
    assert nexus_download._find_cached_archive(*lookup) == (path, False)


def test_partial_already_gone(tmp_path):
    path, fh = nexus_download._create_archive(tmp_path / NAME, 678)
    with fh:
        path.unlink()
        nexus_download._delete_partial(path, fh, "test")
    assert _names(tmp_path) == []
