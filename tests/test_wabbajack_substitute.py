"""A missing archive's files are built from identical files in a related
archive of the same list (Utils.wabbajack.wabbajack_substitute).

Real case: Fashionista - Steam 3.0.2 builds 313 files from
BLOODLINES_EXTREME_2.2.11.zip, which its ModDB link no longer serves; all
but one are byte-identical in BLOODLINES_EXTREME_v2.2.12.zip, which the same
list also uses and the user has."""
from __future__ import annotations

import json
import tarfile
import threading
import zipfile

from Utils.wabbajack import wabbajack_install as wi
from Utils.wabbajack import wabbajack_substitute as ws
from Utils.wabbajack.downloaders.http_source import WabbajackDownloadResult
from Utils.wabbajack.wabbajack_hash import hash_bytes, hash_file
from Utils.wabbajack.wabbajack_manifest import (
    Archive,
    FromArchiveDirective,
    ManualState,
    NexusState,
    PatchedFromArchiveDirective,
    parse_modlist,
)

URL = "https://www.moddb.com/downloads/start/132997"


def _archive(name, h="h", url=URL, state=None):
    return Archive(hash=h, name=name, size=1, state=state or ManualState(url=url))


def test_related_by_page_nexus_mod_or_versionless_name():
    old = _archive("BLOODLINES_EXTREME_2.2.11.zip", "old")
    assert ws.related(old, _archive("BLOODLINES_EXTREME_v2.2.12.zip", "new"))
    assert ws.related(old, _archive("whatever.7z", "x"))                     # same page
    assert ws.related(old, _archive("BLOODLINES_EXTREME_v2.2.12.zip", "n", url="https://a/b"))
    assert not ws.related(old, _archive("Other Mod 1.0.zip", "o", url="https://a/b"))
    assert not ws.related(old, old)
    nexus = lambda h, mod: _archive(f"file{h}.7z", h, state=NexusState(  # noqa: E731
        game_name="vampirebloodlines", mod_id=mod))
    assert ws.related(nexus("a", 5), nexus("b", 5))
    assert not ws.related(nexus("a", 5), nexus("b", 6))


def test_member_hashes_of_a_zip_and_of_an_extracted_archive(tmp_path):
    z = tmp_path / "a.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("dir/one.txt", b"one")
        zf.writestr("two.txt", b"two")
    assert ws.member_hashes(z, tmp_path / "s", print) == {
        hash_bytes(b"one"): "dir/one.txt", hash_bytes(b"two"): "two.txt"}

    t = tmp_path / "b.tar"
    (tmp_path / "src" / "dir").mkdir(parents=True)
    (tmp_path / "src" / "dir" / "one.txt").write_bytes(b"one")
    with tarfile.open(t, "w") as tf:
        tf.add(tmp_path / "src" / "dir", arcname="dir")
    scratch = tmp_path / "s"
    assert ws.member_hashes(t, scratch, print) == {hash_bytes(b"one"): "dir/one.txt"}
    assert not any(scratch.iterdir())                   # the extract is cleaned up


def test_fill_points_plain_and_patched_files_at_the_other_archive(tmp_path):
    new = tmp_path / "BLOODLINES_EXTREME_v2.2.12.zip"
    with zipfile.ZipFile(new, "w") as zf:
        zf.writestr("x_HUNTER optional/info.txt", b"same")
        zf.writestr("x__SOUNDTRACKS optional/sm_medical_1.txt", b"patch source")
    old_a = _archive("BLOODLINES_EXTREME_2.2.11.zip", "OLD")
    new_a = _archive(new.name, "NEW")
    plain = FromArchiveDirective(to="mods/H/info.txt", hash=hash_bytes(b"same"),
                                 archive_hash_path=["OLD", "x_HUNTER optional\\info.txt"])
    patched = PatchedFromArchiveDirective(
        to="mods/B/sm_medical_1.txt", hash="patched-result",
        archive_hash_path=["OLD", "x__SOUNDTRACKS optional\\sm_medical_1.txt"],
        raw={"FromHash": hash_bytes(b"patch source")})
    changed = FromArchiveDirective(to="mods/N/vamputil.py", hash=hash_bytes(b"2.2.11 only"),
                                   archive_hash_path=["OLD", "vamputil.py"])
    logs = []
    added = ws.fill_missing_archives(
        [plain, patched, changed], [old_a, new_a], have={}, locate=lambda a: new
        if a.hash == "NEW" else None, scratch=tmp_path / "s", log=logs.append)
    assert added == {"NEW": new}
    assert plain.archive_hash_path == ["NEW", "x_HUNTER optional/info.txt"]
    assert patched.archive_hash_path == ["NEW", "x__SOUNDTRACKS optional/sm_medical_1.txt"]
    assert changed.archive_hash_path == ["OLD", "vamputil.py"]
    assert any("2 of the 3 file(s)" in m for m in logs)
    assert any("mods/N/vamputil.py" in m for m in logs)


def test_nothing_happens_when_no_archive_is_missing(tmp_path):
    d = FromArchiveDirective(to="a", hash="x", archive_hash_path=["OLD", "a"])
    looked = []
    assert ws.fill_missing_archives([d], [_archive("a.zip", "OLD")], {"OLD": tmp_path},
                                    lambda a: looked.append(a), tmp_path, print) == {}
    assert looked == [] and d.archive_hash_path == ["OLD", "a"]


def _install_fashionista_shape(tmp_path, monkeypatch, logs):
    """Install a list shaped like Fashionista 3.0.2: the old Bloodlines
    Extreme archive can't be had, the new one is in the download cache."""
    monkeypatch.setattr(wi, "_rebuild_index", lambda game, profile_dir, log: None)
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    new = downloads / "BLOODLINES_EXTREME_v2.2.12.zip"
    with zipfile.ZipFile(new, "w") as zf:
        zf.writestr("x_HUNTER optional/info.txt", b"same in both")
        zf.writestr("vamputil.py", b"changed in 2.2.12")
        zf.writestr("BE_2.2.12_manual.pdf", b"new only")
    new_hash = hash_file(new)
    old_hash = hash_bytes(b"the 2.2.11 zip nobody can download")
    state = {"$type": "ManualDownloader, Wabbajack.Lib", "Url": URL}
    modlist = {
        "Name": "Fashionista - Steam", "Version": "3.0.2", "GameType": "SkyrimSpecialEdition",
        "Archives": [
            {"Hash": old_hash, "Name": "BLOODLINES_EXTREME_2.2.11.zip", "Size": 1406475111,
             "State": state},
            {"Hash": new_hash, "Name": new.name, "Size": new.stat().st_size, "State": state}],
        "Directives": [
            {"$type": "FromArchive, Wabbajack.Lib", "To": "mods\\x_HUNTER\\info.txt",
             "Hash": hash_bytes(b"same in both"), "Size": 12,
             "ArchiveHashPath": [old_hash, "x_HUNTER optional\\info.txt"]},
            {"$type": "FromArchive, Wabbajack.Lib", "To": "mods\\x_NOSFERATU\\vamputil.py",
             "Hash": hash_bytes(b"as in 2.2.11"), "Size": 12,
             "ArchiveHashPath": [old_hash, "vamputil.py"]},
            {"$type": "FromArchive, Wabbajack.Lib", "To": "mods\\BE\\manual.pdf",
             "Hash": hash_bytes(b"new only"), "Size": 8,
             "ArchiveHashPath": [new_hash, "BE_2.2.12_manual.pdf"]},
            {"$type": "InlineFile, Wabbajack.Lib", "To": "profiles\\Main\\modlist.txt",
             "Hash": "", "Size": 1, "SourceDataID": "ml"},
        ],
    }
    wj = tmp_path / "list.wabbajack"
    with zipfile.ZipFile(wj, "w") as zf:
        zf.writestr("modlist", json.dumps(modlist))
        zf.writestr("ml", b"+x_HUNTER\n+x_NOSFERATU\n+BE\n")
    monkeypatch.setattr(wi, "resolve_downloader", lambda state: None)
    from tests.test_wabbajack_install_pipeline import FakeGame
    staging = tmp_path / "staging" / "mods"
    profile = tmp_path / "staging" / "profiles" / "Fashionista"
    profile.mkdir(parents=True)
    return wi.run_wabbajack_install(
        wabbajack_path=wj, modlist=parse_modlist(modlist), game=FakeGame(staging),
        profile_dir=profile, download_dir=downloads, manual_folders=[],
        callbacks=wi.WabbajackInstallCallbacks(
            on_log=logs.append, request_manual_download=lambda a, why: None),
        control=wi.WabbajackInstallControl(cancel=threading.Event()))


def test_install_builds_a_missing_archives_files_from_the_newer_one(tmp_path, monkeypatch):
    """End to end: every file but the one that really changed is built."""
    logs = []
    report = _install_fashionista_shape(tmp_path, monkeypatch, logs)
    staging = tmp_path / "staging" / "mods"
    assert (staging / "x_HUNTER" / "info.txt").read_bytes() == b"same in both"
    assert (staging / "BE" / "manual.pdf").read_bytes() == b"new only"
    assert not (staging / "x_NOSFERATU" / "vamputil.py").exists()
    assert [to for to, _ in report.failed_directives] == ["x_NOSFERATU/vamputil.py"]
    assert any("1 of the 2 file(s) it provides are built from identical files in "
               "BLOODLINES_EXTREME_v2.2.12.zip" in m for m in logs)


def test_a_damaged_member_is_skipped_not_fatal(tmp_path):
    """A member failing its CRC can't stand in for anything; the rest of the
    archive still can, and nothing is raised into the install."""
    z = tmp_path / "a.zip"
    with zipfile.ZipFile(z, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("bad.txt", b"BROKENBROKEN")
        zf.writestr("good.txt", b"good")
    data = z.read_bytes()
    z.write_bytes(data.replace(b"BROKENBROKEN", b"XXXXXXXXXXXX", 1))   # CRC now wrong
    assert ws.member_hashes(z, tmp_path / "s", print) == {hash_bytes(b"good"): "good.txt"}


def test_a_failing_fallback_does_not_stop_the_install(tmp_path, monkeypatch):
    def boom(*a, **kw):
        raise RuntimeError("unreadable archive")
    monkeypatch.setattr(ws, "fill_missing_archives", boom)
    logs = []
    report = _install_fashionista_shape(tmp_path, monkeypatch, logs)
    assert any("couldn't look for the missing archives' files" in m for m in logs)
    assert (tmp_path / "staging" / "mods" / "BE" / "manual.pdf").is_file()
    assert sorted(to for to, _ in report.failed_directives) == [
        "x_HUNTER/info.txt", "x_NOSFERATU/vamputil.py"]


def test_an_error_partway_through_changes_no_directive(tmp_path):
    """Two missing archives: the first is filled, looking inside the second's
    stand-in fails. The install then registers nothing, so no directive may
    point at an archive it didn't register."""
    first = tmp_path / "ModA_v2.zip"
    with zipfile.ZipFile(first, "w") as zf:
        zf.writestr("a.txt", b"a")
    archives = [_archive("ModA_v1.zip", "A1", url="https://a"),
                _archive("ModA_v2.zip", "A2", url="https://a"),
                _archive("ModB_v1.zip", "B1", url="https://b"),
                _archive("ModB_v2.zip", "B2", url="https://b")]
    da = FromArchiveDirective(to="a", hash=hash_bytes(b"a"), archive_hash_path=["A1", "a.txt"])
    db = FromArchiveDirective(to="b", hash=hash_bytes(b"b"), archive_hash_path=["B1", "b.txt"])

    def locate(a):
        if a.hash == "A2":
            return first
        if a.hash == "B2":
            raise OSError("disk went away")
        return None
    import pytest
    logs = []
    with pytest.raises(OSError):
        ws.fill_missing_archives([da, db], archives, {}, locate, tmp_path / "s", logs.append)
    assert not any("are built from identical files" in m for m in logs)
    assert da.archive_hash_path == ["A1", "a.txt"]
    assert db.archive_hash_path == ["B1", "b.txt"]


def test_a_failing_log_after_the_rewrites_still_returns_what_to_register(tmp_path):
    new = tmp_path / "ModA_v2.zip"
    with zipfile.ZipFile(new, "w") as zf:
        zf.writestr("a.txt", b"a")
    archives = [_archive("ModA_v1.zip", "A1", url="https://a"),
                _archive("ModA_v2.zip", "A2", url="https://a")]
    d = FromArchiveDirective(to="a", hash=hash_bytes(b"a"), archive_hash_path=["A1", "a.txt"])

    def log(msg):
        if "are built from identical files" in msg:
            raise RuntimeError("log sink closed")
    added = ws.fill_missing_archives([d], archives, {}, lambda a: new if a.hash == "A2" else None,
                                     tmp_path / "s", log)
    assert added == {"A2": new} and d.archive_hash_path == ["A2", "a.txt"]
