"""Wabbajack lists hosted among Nexus collections install with the Wabbajack
installer, not the collection pipeline.

Nexus lists Wabbajack modlists among its collections. Their revision's
``collectionSchema.version`` is "wabbajack" and ``downloadLink`` serves the
``.wabbajack`` file (checked on "Fashionista - Steam", d8yvch rev 25). The
collection pipeline found no collection.json in it, fell back to the GraphQL
mod list and installed the mods one by one: every VTMB BAIN package (Vampire /
Unofficial_Patch) asked, and the list's own per-file choices were never used.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

import Nexus.nexus_api as nx
from gui_qt.app_parts.app_collections import MainWindow


class _Resp:
    def __init__(self, payload=None, chunks=(), status=200):
        self._payload, self._chunks, self.status_code = payload, chunks, status
        self.ok = status < 400
        self.headers = {}

    def json(self):
        return self._payload

    def raise_for_status(self):
        if not self.ok:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def iter_content(self, chunk_size=0):
        yield from self._chunks

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.mark.parametrize("version, expected", [
    ("wabbajack", True), ("Wabbajack ", True), ("1.0", False), ("", False), (None, False)])
def test_is_wabbajack_schema(version, expected):
    assert nx.is_wabbajack_schema(version) is expected


def _detail_payload(schema_version):
    return {"data": {"collection": {
        "name": "Fashionista - Steam", "slug": "d8yvch", "totalDownloads": 1,
        "endorsements": 2, "tileImage": None,
        "revisions": [{"revisionNumber": 25, "revisionStatus": "published"}],
        "latestPublishedRevision": {
            "revisionNumber": 25, "modCount": 281, "totalSize": 10,
            "assetsSizeBytes": 0,
            "downloadLink": "/v2/collections/424570/revisions/856768/download_link",
            "collectionSchema": {"version": schema_version} if schema_version else None,
            "modFiles": []}}}}


@pytest.mark.parametrize("version, expected", [("wabbajack", "wabbajack"), (None, "")])
def test_collection_detail_reports_the_schema(monkeypatch, version, expected):
    sent = {}

    def fake_post(url, json=None, **_k):
        sent["query"] = json["query"]
        return _Resp(_detail_payload(version))

    monkeypatch.setattr(nx.requests, "post", fake_post)
    name, _size, _count, _mods, dl, _revs, card = \
        nx.NexusAPI("k").get_collection_detail("d8yvch", "vampirebloodlines")
    assert "collectionSchema { version }" in sent["query"]
    assert name == "Fashionista - Steam"
    assert dl.endswith("/download_link")
    assert card["schema"] == expected


def test_download_collection_file_saves_the_file(monkeypatch, tmp_path):
    def fake_get(url, **_k):
        if url.startswith("https://api.nexusmods.com"):
            return _Resp({"download_links": [{"URI": "https://cdn.example/a"}]})
        return _Resp(chunks=[b"PK\x03\x04", b"rest"])

    monkeypatch.setattr(requests, "get", fake_get)
    dest = tmp_path / "modlists" / "nexus_d8yvch_rev25.wabbajack"
    assert nx.NexusAPI("k").download_collection_file("/v2/x/download_link", dest) == dest
    assert dest.read_bytes() == b"PK\x03\x04rest"
    assert not dest.with_name(dest.name + ".part").exists()


def test_download_collection_file_failure_leaves_nothing(monkeypatch, tmp_path):
    def fake_get(url, **_k):
        if url.startswith("https://api.nexusmods.com"):
            return _Resp({"download_links": [{"URI": "https://cdn.example/a"}]})
        return _Resp(status=401)

    monkeypatch.setattr(requests, "get", fake_get)
    dest = tmp_path / "nexus_x_rev1.wabbajack"
    assert nx.NexusAPI("k").download_collection_file("/v2/x/download_link", dest) is None
    assert list(tmp_path.iterdir()) == []


# ---- GUI routing -------------------------------------------------------------

def _window(tmp_path, monkeypatch, api):
    monkeypatch.setattr("Utils.config_paths.get_config_dir", lambda: tmp_path)
    opened, notes, origins = [], [], []
    w = SimpleNamespace(
        _col_install_running=False, _staged_finish_running=False,
        _staged_finish_queue=[],
        _gs=SimpleNamespace(game=SimpleNamespace(is_configured=lambda: True,
                                                 nexus_game_domain="vampirebloodlines")),
        _ensure_nexus_api=lambda: api,
        _notify=lambda msg, level="info": notes.append((level, msg)),
        tr=lambda s: s,
        _wabbajack_controller=lambda: SimpleNamespace(
            open_file=lambda path, nexus=None: (opened.append(path), origins.append(nexus))),
        _col_finished=SimpleNamespace(emit=lambda kind, payload:
                                      MainWindow._on_col_finished(w, kind, payload)),
    )
    w._install_wabbajack_collection = \
        lambda *a: MainWindow._install_wabbajack_collection(w, *a)
    w.origins = origins
    return w, opened, notes


def _detail(is_wabbajack=True, rev=25):
    return SimpleNamespace(is_wabbajack=is_wabbajack, _revision_number=rev,
                           download_link_path="/v2/collections/1/revisions/2/download_link",
                           install_mods=lambda skipped: pytest.fail("collection pipeline ran"))


class _ImmediateThread:
    def __init__(self, target=None, **_k):
        self._target = target

    def start(self):
        self._target()


def test_install_hands_a_wabbajack_list_to_the_wabbajack_installer(tmp_path, monkeypatch):
    got = {}

    def download(dl_path, dest):
        got["dl"] = dl_path
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_bytes(b"PK")
        return Path(dest)

    api = SimpleNamespace(download_collection_file=download)
    w, opened, _notes = _window(tmp_path, monkeypatch, api)
    monkeypatch.setattr("gui_qt.app_parts.app_collections.threading.Thread", _ImmediateThread)
    collection = SimpleNamespace(slug="d8yvch", name="Fashionista - Steam")

    MainWindow._install_collection(w, collection, _detail(), set(), set())

    dest = tmp_path / "wabbajack" / "modlists" / "nexus_d8yvch_rev25.wabbajack"
    assert got["dl"].endswith("/download_link")
    assert opened == [dest]
    # The origin rides along so the installed profiles can record it.
    assert w.origins == [{"slug": "d8yvch", "revision": 25, "domain": "vampirebloodlines"}]
    assert w._col_install_running is False


def test_an_earlier_download_of_the_revision_is_reused(tmp_path, monkeypatch):
    api = SimpleNamespace(download_collection_file=lambda *a: pytest.fail("downloaded again"))
    w, opened, _notes = _window(tmp_path, monkeypatch, api)
    dest = tmp_path / "wabbajack" / "modlists" / "nexus_d8yvch_rev25.wabbajack"
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"PK")

    MainWindow._install_collection(w, SimpleNamespace(slug="d8yvch", name="F"),
                                   _detail(), set(), set())
    assert opened == [dest]


def test_a_failed_download_is_reported(tmp_path, monkeypatch):
    api = SimpleNamespace(download_collection_file=lambda *a: None)
    w, opened, notes = _window(tmp_path, monkeypatch, api)
    monkeypatch.setattr("gui_qt.app_parts.app_collections.threading.Thread", _ImmediateThread)

    MainWindow._install_collection(w, SimpleNamespace(slug="d8yvch", name="F"),
                                   _detail(), set(), set())
    assert opened == []
    assert notes[-1][0] == "error"
