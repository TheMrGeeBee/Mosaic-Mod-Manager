"""The Wabbajack import page's header counts what the install reads and what
is left to download.

It showed the whole list's totals ("1043 archives, 66.7 GB to download" for
Fashionista - Steam) even with the downloads cached, counting 744 game-file
entries that are never downloaded and 12 installers the install never uses.
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from gui_qt.wabbajack.wabbajack_import_view import download_summary, source_breakdown
from Utils.wabbajack.wabbajack_install import download_status
from Utils.wabbajack.wabbajack_manifest import (
    Archive,
    GameFileSourceState,
    ManualState,
    ModList,
    NexusState,
)


def _list() -> ModList:
    return ModList(name="L", archives=[
        Archive(hash="A", name="Cached.7z", size=100, state=NexusState()),
        Archive(hash="B", name="Wrong size.7z", size=200, state=NexusState()),
        Archive(hash="C", name="Missing.rar", size=300, state=ManualState()),
        Archive(hash="D", name="vampire.exe", size=50, state=GameFileSourceState()),
        Archive(hash="E", name="Overhauls installer.exe", size=9000, state=ManualState()),
    ])


def _cache(tmp_path):
    (tmp_path / "Cached.7z").write_bytes(b"x" * 100)
    (tmp_path / "Wrong size.7z").write_bytes(b"x" * 10)
    return tmp_path


def test_download_status_counts_only_used_archives(tmp_path):
    st = download_status(_list(), {"A", "B", "C", "D"}, _cache(tmp_path))
    assert (st.archives, st.game_files) == (4, 1)
    assert (st.cached, st.cached_bytes) == (1, 100)
    assert (st.to_fetch, st.to_fetch_bytes) == (2, 500)


def test_download_status_without_used_or_cache_counts_everything():
    st = download_status(_list(), None, None)
    assert (st.archives, st.cached, st.to_fetch, st.game_files) == (5, 0, 4, 1)


def test_header_and_breakdown(tmp_path):
    used = {"A", "B", "C", "D"}
    line = download_summary(_list(), used, _cache(tmp_path))
    assert line.startswith("4 archives · 2 to download (")
    assert "1 already downloaded (" in line
    assert "1 from the game's own files" in line
    assert source_breakdown(_list(), used) == \
        "Nexus Mods: 2 · Manual download: 1 · Game files: 1"


def test_header_when_everything_is_downloaded(tmp_path):
    line = download_summary(_list(), {"A", "D"}, _cache(tmp_path))
    assert "nothing to download" in line
