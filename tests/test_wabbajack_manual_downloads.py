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


def test_check_picked_file_skips_hashing_a_file_of_another_size(tmp_path, monkeypatch):
    from Utils.wabbajack import wabbajack_hash
    f = tmp_path / "newer.zip"
    f.write_bytes(b"a newer release")
    monkeypatch.setattr(wabbajack_hash, "hash_file",
                        lambda p: (_ for _ in ()).throw(AssertionError("hashed")))
    check = md.check_picked_file(_archive(b"old", "old.zip"), f)
    assert not check.ok and check.other is None and check.size == len(b"a newer release")


def test_check_picked_file_same_size_other_contents(tmp_path):
    f = tmp_path / "damaged.zip"
    f.write_bytes(b"xxxx")
    check = md.check_picked_file(_archive(b"good", "good.zip"), f)
    assert not check.ok and check.other is None and check.size == 4
