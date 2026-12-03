"""Tests for Utils.wabbajack.manual_downloads: finding a hand-downloaded
archive by size and hash."""
from __future__ import annotations

from Utils.wabbajack import manual_downloads as md
from Utils.wabbajack.wabbajack_hash import hash_bytes


def test_finder_matches_size_and_hash_and_skips_partials(tmp_path):
    data = b"real archive"
    (tmp_path / "wrong.zip").write_bytes(b"x" * len(data))
    (tmp_path / "real.zip.crdownload").write_bytes(data)
    finder = md.DownloadFinder(len(data), hash_bytes(data), [tmp_path])
    assert finder.find() is None
    (tmp_path / "real.zip").write_bytes(data)
    assert finder.find() == tmp_path / "real.zip"


def test_finder_hashes_each_unchanged_candidate_once(tmp_path, monkeypatch):
    data = b"real archive"
    (tmp_path / "wrong.zip").write_bytes(b"x" * len(data))
    calls = []
    real = md.hash_file
    monkeypatch.setattr(md, "hash_file", lambda p: calls.append(p) or real(p))
    finder = md.DownloadFinder(len(data), hash_bytes(data), [tmp_path])
    finder.find()
    finder.find()
    assert calls == [tmp_path / "wrong.zip"]


def test_finder_ignores_missing_folders_and_unknown_hashes(tmp_path):
    assert md.DownloadFinder(5, "abc", [tmp_path / "nope"]).find() is None
    assert md.DownloadFinder(5, "", [tmp_path]).find() is None


def test_download_folders_watches_downloads_even_when_hidden_in_mosaic(tmp_path, monkeypatch):
    """Real setup: the default folder was disabled in Mosaic's Downloads
    panel, yet the browser still saves there."""
    import importlib
    from Utils.downloads import download_locations as dl
    real = importlib.reload(md).download_folders     # undo conftest's stub
    monkeypatch.setattr(dl, "get_default_downloads_dir", lambda: tmp_path)
    monkeypatch.setattr(dl, "is_default_downloads_disabled", lambda: True)
    monkeypatch.setattr(dl, "load_extra_download_locations", lambda: [str(tmp_path / "missing")])
    assert real() == [tmp_path]


def _archive(data: bytes, name: str):
    from Utils.wabbajack.wabbajack_manifest import Archive, ManualState
    return Archive(hash=hash_bytes(data), name=name, size=len(data),
                   state=ManualState(url="https://www.moddb.com/downloads/start/132997"))


def test_check_picked_file_accepts_the_right_file(tmp_path):
    data = b"BLOODLINES_EXTREME 2.2.11"
    f = tmp_path / "BLOODLINES_EXTREME_2.2.11.zip"
    f.write_bytes(data)
    check = md.check_picked_file(_archive(data, f.name), f)
    assert check.ok and check.size == len(data) and check.other is None


def test_check_picked_file_names_the_other_archive_it_is(tmp_path):
    """Real case: Fashionista - Steam 3.0.2 needs BLOODLINES_EXTREME 2.2.11
    and v2.2.12, both from one ModDB link that now only serves v2.2.12."""
    old, new = b"extreme two-two-eleven", b"extreme two-two-twelve!"
    wanted, have = _archive(old, "BLOODLINES_EXTREME_2.2.11.zip"), \
        _archive(new, "BLOODLINES_EXTREME_v2.2.12.zip")
    f = tmp_path / "BLOODLINES_EXTREME_v2.2.12.zip"
    f.write_bytes(new)
    check = md.check_picked_file(wanted, f, [wanted, have])
    assert not check.ok and check.other is have and check.size == len(new)


def test_check_picked_file_trusts_the_hash_over_a_wrong_recorded_size(tmp_path):
    """The install accepts a file whose hash matches whatever size the list
    records, so the picker must too."""
    from Utils.wabbajack.wabbajack_manifest import Archive, ManualState
    data = b"the exact file"
    f = tmp_path / "exact.zip"
    f.write_bytes(data)
    archive = Archive(hash=hash_bytes(data), name="exact.zip", size=len(data) + 7,
                      state=ManualState(url="https://example.invalid"))
    assert md.check_picked_file(archive, f).ok


def test_check_picked_file_names_another_version_of_another_size(tmp_path):
    new = b"a newer release, longer"
    wanted, other = _archive(b"old", "old.zip"), _archive(new, "new.zip")
    f = tmp_path / "new.zip"
    f.write_bytes(new)
    check = md.check_picked_file(wanted, f, [wanted, other])
    assert not check.ok and check.other is other and check.size == len(new)


def test_the_install_reuses_the_pickers_hash(tmp_path, monkeypatch):
    """A 1.3 GB pick is read once: the install's own check of the same,
    unchanged file takes the digest the picker already worked out."""
    from Utils.wabbajack import wabbajack_hash
    from Utils.wabbajack.wabbajack_install import _verified
    data = b"picked by hand"
    f = tmp_path / "Downloads" / "picked.zip"
    f.parent.mkdir()
    f.write_bytes(data)
    archive = _archive(data, "picked.zip")
    reads = []
    real = wabbajack_hash.hash_file
    monkeypatch.setattr(wabbajack_hash, "hash_file", lambda p: reads.append(p) or real(p))
    assert md.check_picked_file(archive, f).ok
    assert _verified(f, archive, persist=False)
    assert reads == [f]
    assert not (f.parent / wabbajack_hash.HASH_CACHE_NAME).exists()


def test_check_picked_file_same_size_other_contents(tmp_path):
    f = tmp_path / "damaged.zip"
    f.write_bytes(b"xxxx")
    check = md.check_picked_file(_archive(b"good", "good.zip"), f)
    assert not check.ok and check.other is None and check.size == 4
