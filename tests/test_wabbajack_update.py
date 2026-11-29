"""Updating an installed Wabbajack profile to a newer version of its list.

The update is a Repair with the new list into the same profile, prepared so
the Repair's "keep what's built" is safe: a file the new version changed is
moved aside even when its size is the same, files and mods the new version
dropped are moved aside, and mods the user added stay in the profile's
modlist where they were. Nothing is deleted.
"""
from __future__ import annotations

import json
import shutil
import zipfile

from test_wabbajack_install_pipeline import FakeGame, _build, _fake_http, _from_archive, _inline

from Utils.mods.modlist import ModEntry, read_modlist, write_modlist
from Utils.wabbajack import wabbajack_install as wi
from Utils.wabbajack import wabbajack_update as wu
from Utils.wabbajack.wabbajack_directives import path_substitutions
from Utils.wabbajack.downloaders.http_source import WabbajackDownloadResult
from Utils.wabbajack.wabbajack_hash import hash_bytes, hash_file
from Utils.wabbajack.wabbajack_manifest import parse_modlist


def _build_v2(tmp_path, moda_version=None):
    """Version 1.3 of _build's "Test List": ModA.esp changed (same size),
    a.dds unchanged, ModB dropped, ModD new. ``moda_version``: the list
    ships a meta.ini for ModA with that version."""
    src = tmp_path / "internet" / "ModA-2.zip"
    with zipfile.ZipFile(src, "w") as zf:
        zf.writestr("plugin.esp", b"ESP BYTEZ")
        zf.writestr("textures/a.dds", b"DDS BYTES")
    a_hash = hash_file(src)
    inline = {"d": b"NEW", "mo2-modlist": b"+ModD\n+ModA\n"}
    meta = []
    if moda_version:
        inline["meta-a"] = f"[General]\nversion={moda_version}\n".encode()
        meta = [_inline("mods\\ModA\\meta.ini", "meta-a", size=len(inline["meta-a"]))]
    modlist = {
        "Name": "Test List", "Author": "Curator", "Version": "1.3",
        "GameType": "SkyrimSpecialEdition",
        "Archives": [{"Hash": a_hash, "Name": "ModA-2.zip", "Size": src.stat().st_size,
                      "State": {"$type": "HttpDownloader, Wabbajack.Lib",
                                "Url": "https://example.com/ModA-2.zip"}}],
        "Directives": [
            _from_archive("mods\\ModA\\ModA.esp", a_hash, "plugin.esp",
                          hash_bytes(b"ESP BYTEZ"), size=9),
            _from_archive("mods\\ModA\\textures\\a.dds", a_hash, "textures/a.dds",
                          hash_bytes(b"DDS BYTES"), size=9),
            _inline("mods\\ModD\\d.txt", "d", size=3),
            *meta,
            _inline("profiles\\Main\\modlist.txt", "mo2-modlist"),
        ],
    }
    wj = tmp_path / "list-1.3.wabbajack"
    with zipfile.ZipFile(wj, "w") as zf:
        zf.writestr("modlist", json.dumps(modlist))
        for k, v in inline.items():
            zf.writestr(k, v)
    return wj, parse_modlist(modlist), src


def _by_url(sources):
    def download(state, dest, *, progress_cb=None, cancel=None):
        shutil.copyfile(sources[state.url.rsplit("/", 1)[-1]], dest)
        return WabbajackDownloadResult(success=True, file_path=dest)
    return download


def _install(tmp_path, monkeypatch, wj, modlist, downloader, **kw):
    monkeypatch.setattr(wi, "resolve_downloader", lambda state: downloader)
    monkeypatch.setattr(wi, "_rebuild_index", lambda *a: None)
    staging = tmp_path / "staging" / "mods"
    profile = tmp_path / "staging" / "profiles" / "Test"
    profile.mkdir(parents=True, exist_ok=True)
    report = wi.run_wabbajack_install(
        wabbajack_path=wj, modlist=modlist, game=FakeGame(staging), profile_dir=profile,
        download_dir=tmp_path / "downloads",
        substitutions=path_substitutions(game_path="Z:\\Games\\Skyrim"), **kw)
    return report, staging, profile


def _installed_with_own_mod(tmp_path, monkeypatch):
    wj, modlist, src = _build(tmp_path)
    report, staging, profile = _install(tmp_path, monkeypatch, wj, modlist, _fake_http(src))
    assert report.ok
    # The user adds a mod of their own, right below ModB, and a file to ModA.
    (staging / "MyMod").mkdir()
    (staging / "MyMod" / "my.esp").write_bytes(b"MINE")
    (staging / "ModA" / "extra.txt").write_bytes(b"user file")
    entries = read_modlist(profile / "modlist.txt")
    at = [e.name for e in entries].index("ModB") + 1
    entries.insert(at, ModEntry(name="MyMod", enabled=True, locked=False))
    write_modlist(profile / "modlist.txt", entries)
    return src, staging, profile


def test_update_rebuilds_changed_files_and_moves_dropped_ones_aside(tmp_path, monkeypatch):
    src1, staging, profile = _installed_with_own_mod(tmp_path, monkeypatch)
    wj2, modlist2, src2 = _build_v2(tmp_path)
    game = FakeGame(staging)

    prep = wu.prepare_update(modlist2, wj2, game, [(profile, "Main")], staging,
                             list_name="Test List", old_version="1.2")
    assert prep.replaced == 1                       # ModA.esp: same size, new contents
    assert prep.dropped_mods == ["ModB"]
    assert prep.dropped_files == 1                  # the file the user put in ModA
    backup = staging.parent / wu.BACKUP_DIR / "Test List 1.2"
    assert prep.backup == backup
    assert (backup / "ModA" / "ModA.esp").read_bytes() == b"ESP BYTES"
    assert (backup / "ModB" / "config.json").is_file()
    assert (backup / "ModA" / "extra.txt").read_bytes() == b"user file"
    assert (staging / "ModA" / "textures" / "a.dds").is_file()   # unchanged: kept
    assert (staging / "MyMod" / "my.esp").is_file()              # never touched

    report, *_ = _install(tmp_path, monkeypatch, wj2, modlist2,
                          _by_url({"ModA-2.zip": src2}), resume=True, kept_entries=prep.kept)
    assert report.ok
    assert (staging / "ModA" / "ModA.esp").read_bytes() == b"ESP BYTEZ"
    assert (staging / "ModD" / "d.txt").read_bytes() == b"NEW"
    names = [e.name for e in read_modlist(profile / "modlist.txt")]
    assert "ModB" not in names and "MyMod" in names
    # ModB is gone, so MyMod, which followed it, goes to the end.
    assert names[-1] == "MyMod"
    assert "1.3" in wu.update_summary(prep, "1.2", "1.3")


def test_own_mods_go_back_after_the_entry_they_followed():
    new = [ModEntry("A", True, False), ModEntry("B", True, False)]
    kept = [(ModEntry("Mine", False, False), "A"),
            (ModEntry("Mine2", True, False), "Mine"),
            (ModEntry("Top", True, False), None),
            (ModEntry("B", True, False), "A")]          # the list builds it now
    out = wu.merge_kept_entries(new, kept)
    assert [e.name for e in out] == ["Top", "A", "Mine", "Mine2", "B"]
    assert out[2].enabled is False                      # its state is kept


def test_kept_entries_skip_the_lists_mods_and_separators(tmp_path):
    write_modlist(tmp_path / "modlist.txt", [
        ModEntry("Group_separator", True, False, is_separator=True),
        ModEntry("ListMod", True, False), ModEntry("Mine", True, False)])
    kept = wu.kept_entries(tmp_path, {"ListMod"})
    assert [(e.name, after) for e, after in kept] == [("Mine", "ListMod")]


def test_only_mods_stamped_with_the_list_count_as_its_own(tmp_path):
    for name, stamp in (("A", "Test List"), ("B", "Other List"), ("C", None)):
        (tmp_path / name).mkdir()
        if stamp:
            (tmp_path / name / "meta.ini").write_text(f"[Wabbajack]\nmodlist={stamp}\n")
    assert wu.stamped_mods(tmp_path, "Test List") == {"A"}


def test_archives_are_kept_only_when_recorded_unchanged(tmp_path):
    from Utils.wabbajack.wabbajack_manifest import CreateBSADirective
    (tmp_path / "Mod").mkdir()
    (tmp_path / "Mod" / "a.bsa").write_bytes(b"BSA\x00x")
    wu.record_built_archives(tmp_path, [CreateBSADirective(to="Mod/a.bsa", hash="h1"),
                                        CreateBSADirective(to="Mod/missing.bsa", hash="h2")])
    assert wu.read_built_archives(tmp_path) == {"mod/a.bsa": "h1"}


def test_cancel_moves_nothing(tmp_path, monkeypatch):
    import threading
    _, staging, profile = _installed_with_own_mod(tmp_path, monkeypatch)
    wj2, modlist2, _ = _build_v2(tmp_path)
    cancel = threading.Event()
    cancel.set()
    prep = wu.prepare_update(modlist2, wj2, FakeGame(staging), [(profile, "Main")], staging,
                             list_name="Test List", old_version="1.2", cancel=cancel)
    assert prep.cancelled and prep.moved == 0
    assert (staging / "ModB").is_dir()


def test_a_mod_the_user_updated_past_the_list_is_kept(tmp_path, monkeypatch):
    """Fashionista - Steam 2.5.0 ships CaineWorld 1.2.1; the user's 1.7.3
    fixed a crash. An update whose list still ships an older one keeps the
    user's, and its "- Root" companion with it."""
    _, staging, profile = _installed_with_own_mod(tmp_path, monkeypatch)
    meta = staging / "ModA" / "meta.ini"
    meta.write_text(meta.read_text() + "\n[General]\nversion=2.0\n")
    (staging / "ModA - Root").mkdir()
    (staging / "ModA - Root" / "root.dll").write_bytes(b"ROOT")
    (staging / "ModA - Root" / "meta.ini").write_text("[Wabbajack]\nmodlist=Test List\n")
    wj2, modlist2, src2 = _build_v2(tmp_path, moda_version="1.0.0.0")

    prep = wu.prepare_update(modlist2, wj2, FakeGame(staging), [(profile, "Main")], staging,
                             list_name="Test List", old_version="1.2")
    assert prep.user_updated == {"ModA": ("2.0", "1.0.0.0")}
    assert prep.keep_mods == {"ModA", "ModA - Root"}
    assert prep.replaced == 0                           # ModA.esp left alone
    assert (staging / "ModA" / "extra.txt").is_file()
    assert (staging / "ModA - Root" / "root.dll").is_file()
    assert "ModA" in wu.update_summary(prep, "1.2", "1.3")

    report, *_ = _install(tmp_path, monkeypatch, wj2, modlist2,
                          _by_url({"ModA-2.zip": src2}), resume=True,
                          kept_entries=prep.kept, keep_mods=prep.keep_mods)
    assert report.ok
    assert (staging / "ModA" / "ModA.esp").read_bytes() == b"ESP BYTES"   # the user's
    assert "version=2.0" in (staging / "ModA" / "meta.ini").read_text().replace(" ", "")
    assert "ModA" in [e.name for e in read_modlist(profile / "modlist.txt")]


def test_a_newer_list_version_replaces_the_users_update(tmp_path, monkeypatch):
    _, staging, profile = _installed_with_own_mod(tmp_path, monkeypatch)
    meta = staging / "ModA" / "meta.ini"
    meta.write_text(meta.read_text() + "\n[General]\nversion=2.0\n")
    wj2, modlist2, _ = _build_v2(tmp_path, moda_version="2.1")
    prep = wu.prepare_update(modlist2, wj2, FakeGame(staging), [(profile, "Main")], staging,
                             list_name="Test List", old_version="1.2")
    assert prep.user_updated == {} and prep.replaced == 1
