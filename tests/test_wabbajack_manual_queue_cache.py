"""The Wabbajack preflight counts manual archives the way the install does.

Real case (Fashionista - Steam 2.5.0, reinstalled from its Nexus collection):
the preflight asked for all 83 manual archives again, though the earlier
install had them.

* An install moves each manual archive it finds into the game's download
  cache (``_adopt_into_cache``), but the preflight's queue only watched the
  Downloads folders, so 71 looked missing. It now checks the cache first,
  with the install's own test (``_cached``).
* The other 12 are the overhauls' installers, which the list keeps in an MO2
  ``Overhauls/`` folder. The install never builds that folder, so it never
  fetches them, but the preflight still demanded them. It now counts only
  the archives the install reads (``archives_used``).
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from Utils.wabbajack.manual_downloads import MultiDownloadFinder
from Utils.wabbajack.wabbajack_hash import hash_file
from Utils.wabbajack.wabbajack_install import archives_used
from Utils.wabbajack.wabbajack_manifest import (
    Archive,
    FromArchiveDirective,
    ManualState,
    ModList,
    NexusState,
)
from Utils.wabbajack.wabbajack_preflight import check_sources


def _archive(tmp_path: Path, name: str, data: bytes, state=None) -> Archive:
    src = tmp_path / "src" / name
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(data)
    return Archive(hash=hash_file(src), name=name, size=len(data),
                   state=state or ManualState(url="https://example.org"))


def test_finder_counts_archives_already_in_the_download_cache(tmp_path):
    cached = _archive(tmp_path, "BLOODLINES_EXTREME_2.2.11.zip", b"in the cache")
    elsewhere = _archive(tmp_path, "NewPCMod.1.rar", b"in Downloads")
    missing = _archive(tmp_path, "War_Games.exe", b"nowhere")
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / cached.name).write_bytes(b"in the cache")
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    (downloads / "renamed by the browser.rar").write_bytes(b"in Downloads")

    finder = MultiDownloadFinder([cached, elsewhere, missing], [downloads],
                                 cache_dir=cache)
    hits = finder.find_any()

    assert hits == {cached.hash: cache / cached.name,
                    elsewhere.hash: downloads / "renamed by the browser.rar"}
    assert [a.name for a in finder.pending()] == ["War_Games.exe"]
    assert (cache / ".mosaic_hashes.json").is_file()  # the hash is kept


def test_a_wrong_file_under_the_right_name_doesnt_count(tmp_path):
    archive = _archive(tmp_path, "Mod.zip", b"the real thing")
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "Mod.zip").write_bytes(b"something else")  # same size, other bytes
    finder = MultiDownloadFinder([archive], [], cache_dir=cache)
    assert finder.find_any() == {}
    assert finder.pending() == [archive]


def test_without_a_cache_dir_only_the_folders_are_watched(tmp_path):
    archive = _archive(tmp_path, "Mod.zip", b"data")
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "Mod.zip").write_bytes(b"data")
    assert MultiDownloadFinder([archive], []).find_any() == {}


def _list_with_overhaul_installer() -> ModList:
    used = Archive(hash="AAAA", name="Mod.7z", size=1, state=ManualState())
    installer = Archive(hash="BBBB", name="Barabbahs_Addon_7.9.9b.exe", size=2,
                        state=ManualState())
    nexus = Archive(hash="CCCC", name="Other.7z", size=3, state=NexusState())
    return ModList(name="L", archives=[used, installer, nexus], directives=[
        FromArchiveDirective(to="mods\\Mod\\materials\\a.vmt", archive_hash_path=["AAAA", "a.vmt"]),
        FromArchiveDirective(to="mods\\Other\\b.vmt", archive_hash_path=["CCCC", "b.vmt"]),
        FromArchiveDirective(to="Overhauls\\Barabbahs_Addon_7.9.9b.exe",
                             archive_hash_path=["BBBB"]),
    ])


def test_archives_used_leaves_out_files_the_install_never_builds():
    assert archives_used(_list_with_overhaul_installer(), SimpleNamespace()) == {"AAAA", "CCCC"}


def test_preflight_asks_only_for_manual_archives_the_install_reads():
    ml = _list_with_overhaul_installer()
    used = archives_used(ml, SimpleNamespace())
    checks = check_sources(ml, nexus_premium=True, loverslab_logged_in=False,
                           manual_resolved=1, used=used)
    manual = next(c for c in checks if c.key == "manual")
    assert manual.ok
    # Without the filter the unused installer still blocks the install.
    before = next(c for c in check_sources(ml, nexus_premium=True,
                                           loverslab_logged_in=False,
                                           manual_resolved=1) if c.key == "manual")
    assert not before.ok and before.blocking


def test_recheck_cache_finds_an_archive_the_install_moved_there(tmp_path):
    """The cache is read once, but an install that ran in between (the queue
    stopped, then resumed after a cancel or failure) moved the manual archives
    it found out of Downloads and into the cache. ``recheck_cache`` looks again."""
    archive = _archive(tmp_path, "BLOODLINES_EXTREME_2.2.11.zip", b"moved by the install")
    cache = tmp_path / "cache"
    cache.mkdir()
    downloads = tmp_path / "Downloads"
    downloads.mkdir()

    finder = MultiDownloadFinder([archive], [downloads], cache_dir=cache)
    assert finder.find_any() == {}

    # The install adopts the download into the cache under the archive's name.
    (cache / archive.name).write_bytes(b"moved by the install")
    assert finder.find_any() == {}          # the cache is not read again...

    finder.recheck_cache()
    assert finder.find_any() == {archive.hash: cache / archive.name}   # ...until re-armed
    assert finder.pending() == []
