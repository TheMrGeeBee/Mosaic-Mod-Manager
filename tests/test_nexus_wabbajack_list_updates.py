"""Update check for Wabbajack lists installed from Nexus collections.

A profile installed from a Wabbajack list on Nexus collections records the
collection's slug and revision; Check Updates asks Nexus for the newest
revision, and the collection page offers it. Profiles installed before the
origin was recorded are recognised by the downloaded file's name,
nexus_<slug>_rev<N>.wabbajack (Fashionista - Steam: nexus_d8yvch_rev25).
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

import Nexus.nexus_api as nx
from gui_qt.app_parts.app_updates import _check_wabbajack_list_update
from gui_qt.wabbajack.wabbajack_controller import WabbajackController
from Utils.profile.profile_state import (
    read_wabbajack_modlist_info,
    write_wabbajack_modlist_info,
)
from Utils.wabbajack.nexus_origin import newer_revision, nexus_origin, record_nexus_origin

SOURCE = "/home/u/.config/MosaicModManager/wabbajack/modlists/nexus_d8yvch_rev25.wabbajack"


@pytest.mark.parametrize("info, expected", [
    ({"nexus_slug": "d8yvch", "nexus_revision": 26, "nexus_domain": "vampirebloodlines",
      "source_file": SOURCE},
     {"slug": "d8yvch", "revision": 26, "domain": "vampirebloodlines"}),
    ({"source_file": SOURCE}, {"slug": "d8yvch", "revision": 25, "domain": ""}),
    ({"source_file": "/x/Fashionista.wabbajack"}, None),   # from the Wabbajack gallery
    (None, None),
])
def test_nexus_origin(info, expected):
    assert nexus_origin(info) == expected


def test_newer_revision():
    origin = {"slug": "d8yvch", "revision": 25, "domain": ""}
    assert newer_revision(origin, 26) is True
    assert newer_revision(origin, 25) is False
    assert newer_revision(origin, None) is False
    assert newer_revision(None, 26) is False


def test_record_keeps_what_the_install_wrote(tmp_path):
    write_wabbajack_modlist_info(tmp_path, {"name": "Fashionista - Steam",
                                            "version": "2.5.0", "source_file": SOURCE})
    record_nexus_origin(tmp_path, "d8yvch", 25, "vampirebloodlines")
    info = read_wabbajack_modlist_info(tmp_path)
    assert info["name"] == "Fashionista - Steam" and info["source_file"] == SOURCE
    assert (info["nexus_slug"], info["nexus_revision"], info["nexus_domain"]) == \
        ("d8yvch", 25, "vampirebloodlines")


def test_latest_revision_query(monkeypatch):
    sent = {}

    class R:
        ok = True

        def raise_for_status(self):
            pass

        def json(self):
            return {"data": {"collection": {"latestPublishedRevision": {"revisionNumber": 26}}}}

    def post(url, json=None, **k):
        sent.update(json["variables"])
        return R()

    monkeypatch.setattr(nx.requests, "post", post)
    assert nx.NexusAPI("k").get_collection_latest_revision("d8yvch", "vampirebloodlines") == 26
    assert sent == {"slug": "d8yvch", "domain": "vampirebloodlines"}


@pytest.mark.parametrize("data, fails", [
    ({"data": {"collection": None}}, False),
    ({"errors": [{"message": "Service unavailable"}]}, True),
])
def test_latest_release_distinguishes_missing_collection_from_error(monkeypatch, data, fails):
    response = SimpleNamespace(raise_for_status=lambda: None, json=lambda: data)
    monkeypatch.setattr(nx.requests, "post", lambda *a, **k: response)
    api = nx.NexusAPI("k")
    if fails:
        with pytest.raises(RuntimeError, match="Service unavailable"):
            api.get_collection_latest_release("d8yvch", "vampirebloodlines")
    else:
        assert api.get_collection_latest_release("d8yvch", "vampirebloodlines") is None


def _game(profile_dir):
    return SimpleNamespace(_active_profile_dir=profile_dir)


def test_check_reports_a_newer_revision(tmp_path):
    write_wabbajack_modlist_info(tmp_path, {"name": "Fashionista - Steam", "source_file": SOURCE})
    asked = {}

    def latest(slug, domain):
        asked.update(slug=slug, domain=domain)
        return 26

    api = SimpleNamespace(get_collection_latest_revision=latest)
    logs = []
    out = _check_wabbajack_list_update(api, _game(tmp_path), "vampirebloodlines", logs.append)
    assert out == {"name": "Fashionista - Steam", "slug": "d8yvch", "installed": 25, "latest": 26}
    assert asked == {"slug": "d8yvch", "domain": "vampirebloodlines"}  # game domain as fallback


def test_check_is_quiet_when_up_to_date_or_not_from_nexus(tmp_path):
    api = SimpleNamespace(get_collection_latest_revision=lambda s, d: 25)
    write_wabbajack_modlist_info(tmp_path, {"name": "F", "source_file": SOURCE})
    assert _check_wabbajack_list_update(api, _game(tmp_path), "d", lambda m: None) is None
    other = tmp_path / "other"
    other.mkdir()
    write_wabbajack_modlist_info(other, {"name": "F", "source_file": "/x/F.wabbajack"})
    api2 = SimpleNamespace(get_collection_latest_revision=lambda s, d: pytest.fail("asked"))
    assert _check_wabbajack_list_update(api2, _game(other), "d", lambda m: None) is None


def test_install_records_the_origin_on_every_profile(tmp_path):
    dirs = []
    for name in ("Fashionista", "HD_Overhaul"):
        d = tmp_path / name
        d.mkdir()
        write_wabbajack_modlist_info(d, {"name": "Fashionista - Steam"})
        dirs.append(d)
    ctl = SimpleNamespace(_nexus_origin={"slug": "d8yvch", "revision": 25,
                                         "domain": "vampirebloodlines"},
                          _profile_dirs=dirs, _win=SimpleNamespace(_append_log=print))
    WabbajackController._record_nexus_origin(ctl)
    for d in dirs:
        assert nexus_origin(read_wabbajack_modlist_info(d))["revision"] == 25


def test_an_origin_only_applies_to_the_file_it_came_with():
    """open_file(path, nexus=...) then _on_parsed for that path keeps it; a
    different file opened instead (the gallery, the file picker) gets none,
    and the origin is used once."""
    take = WabbajackController._take_nexus_origin
    ctl = SimpleNamespace(_pending_nexus=(Path("/a/nexus_x_rev1.wabbajack"), {"slug": "x"}))
    assert take(ctl, "/a/nexus_x_rev1.wabbajack") == {"slug": "x"}
    assert take(ctl, "/a/nexus_x_rev1.wabbajack") is None
    ctl._pending_nexus = (Path("/a/nexus_x_rev1.wabbajack"), {"slug": "x"})
    assert take(ctl, "/b/Other.wabbajack") is None
