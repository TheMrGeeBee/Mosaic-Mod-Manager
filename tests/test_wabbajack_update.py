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
from dataclasses import replace

import pytest

from test_wabbajack_install_pipeline import FakeGame, _build, _fake_http, _from_archive, _inline

from Utils.mods.modlist import ModEntry, read_modlist, write_modlist
from Utils.profile.profile_backup import create_backup, restore_backup
from Utils.profile.profile_state import WABBAJACK_LIST_MODLIST, write_wabbajack_modlist_info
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


@pytest.mark.parametrize(("old", "mine", "new", "expected", "count"), [
    (False, True, False, True, 1),
    (True, False, True, False, 1),
    (False, True, True, True, 0),  # Both changed; only the curator's state counts.
    (True, True, False, False, 0),
    (None, None, True, True, 0),  # New mod.
    (None, False, True, True, 0),  # Name was in the live profile only.
    (True, None, True, True, 0),
])
def test_three_way_states(old, mine, new, expected, count):
    choices = wu.ModChoices(
        {} if old is None else {"mod": old, "mod - root": old},
        {} if mine is None else {"mod": mine, "mod - root": not mine})
    separator = ModEntry("Group_separator", True, True, is_separator=True)
    entries = [separator, ModEntry("Mod", new, new), ModEntry("Mod - Root", new, new)]
    merged, kept = wu.merge_mod_choices(entries, choices, {"Mod - Root": "Mod"})
    assert merged[0] is separator
    assert [entry.enabled for entry in merged[1:]] == [expected, expected]
    assert all(not entry.locked for entry in merged[1:] if not entry.enabled)
    assert [entry.name for entry in kept] == ["Mod"] * count


def _choice_list(path, version, rows, curated_hash=""):
    files = [
        ("mods/Optional/payload", b"optional"),
        ("mods/Optional/Root/Bin/root.dll", b"root"),
        ("mods/Switch/payload", b"switch"),
        ("mods/OtherProfile/payload", b"unused"),
        ("profiles/Main/modlist.txt", rows),
        ("profiles/Other/modlist.txt", b"+OtherProfile\n"),
    ]
    manifest = {
        "Name": "Choices", "Version": version, "GameType": "VtMB",
        "Directives": [{**_inline(dest, str(i), size=len(data)),
                        **({"Hash": curated_hash} if dest == "profiles/Main/modlist.txt" else {})}
                       for i, (dest, data) in enumerate(files)],
    }
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("modlist", json.dumps(manifest))
        for i, (_dest, data) in enumerate(files):
            archive.writestr(str(i), data)
    return parse_modlist(manifest)


def _states(path):
    return {entry.name: entry.enabled for entry in read_modlist(path) if not entry.is_separator}


def test_update_records_curator_states_and_backup_restores_baseline(tmp_path, monkeypatch):
    old = tmp_path / "list.wabbajack"
    first = _choice_list(old, "1.0", b"-Optional\n-Switch\n+NotBuilt\n-Group_separator\n")
    report, staging, profile = _install(tmp_path, monkeypatch, old, first, None, profile_name="Main")
    assert report.ok
    baseline = profile / WABBAJACK_LIST_MODLIST
    live = profile / "modlist.txt"
    assert baseline.read_bytes() == live.read_bytes()
    assert _states(baseline) == {"Optional": False, "Optional - Root": False, "Switch": False}
    old_baseline = baseline.read_bytes()
    entries = [replace(entry, enabled=True) if entry.name.startswith("Optional") else entry
               for entry in read_modlist(live)]
    write_modlist(live, entries)
    backup = create_backup(profile, manual=True)
    assert (backup / WABBAJACK_LIST_MODLIST).read_bytes() == old_baseline

    # The gallery replaces the old source at the same path.
    second = _choice_list(old, "2.0", b"-Optional\n+Switch\n-Group_separator\n")
    log = []
    prep = wu.prepare_update(second, old, FakeGame(staging), [(profile, "Main")], staging,
                             list_name="Choices", old_version="1.0", log=log.append)
    report, *_ = _install(tmp_path, monkeypatch, old, second, None, profile_name="Main",
                          resume=True, kept_entries=prep.kept, keep_mods=prep.keep_mods,
                          mod_choices=prep.choices,
                          callbacks=wi.WabbajackInstallCallbacks(on_log=log.append))
    assert report.ok and report.kept_choices == 1
    assert _states(baseline) == {"Optional": False, "Optional - Root": False, "Switch": True}
    assert _states(live) == {"Optional": True, "Optional - Root": True, "Switch": True}
    assert "Wabbajack: kept 1 user enable/disable choice(s)" in log
    assert "Wabbajack:   Test: Optional (enabled)" in log
    assert "Kept 1 of your mod enable/disable choices." in wu.update_summary(
        prep, "1.0", "2.0", report.kept_choices)

    restore_backup(profile, backup)
    assert baseline.read_bytes() == old_baseline
    assert _states(live) == {"Optional": True, "Optional - Root": True, "Switch": False}
    assert wu.backfill_list_modlist(profile, FakeGame(staging), pytest.fail)


def test_repair_keeps_the_users_choices_and_own_mods(tmp_path, monkeypatch):
    """"Check this profile's files" ends in a Repair, which rewrites
    modlist.txt like an Update does: the user's enables and their own mods
    must survive it (Fashionista Plus lost 39 of them on 2026-12-03)."""
    src = tmp_path / "list.wabbajack"
    ml = _choice_list(src, "1.0", b"-Optional\n+Switch\n-Group_separator\n")
    report, staging, profile = _install(tmp_path, monkeypatch, src, ml, None,
                                        profile_name="Main")
    assert report.ok
    live = profile / "modlist.txt"
    entries = [replace(e, enabled=not e.enabled) if e.name in ("Optional", "Optional - Root",
                                                                "Switch") else e
               for e in read_modlist(live)]
    write_modlist(live, [*entries, ModEntry("My Own Mod", True, False)])

    choices, kept, _ = wu.capture_user_choices([profile], FakeGame(staging), staging,
                                               "Choices", pytest.fail)
    report, *_ = _install(tmp_path, monkeypatch, src, ml, None, profile_name="Main",
                          resume=True, kept_entries=kept, mod_choices=choices)
    assert report.ok and report.kept_choices == 2
    assert _states(live) == {"Optional": True, "Optional - Root": True, "Switch": False,
                             "My Own Mod": True}


def test_a_users_separator_survives_without_own_mods_or_baseline(tmp_path, monkeypatch):
    """No mods of the user's own and no curator baseline to compare with:
    their separator must still come back."""
    src = tmp_path / "list.wabbajack"
    ml = _choice_list(src, "1.0", b"-Optional\n+Switch\n-Group_separator\n")
    report, staging, profile = _install(tmp_path, monkeypatch, src, ml, None,
                                        profile_name="Main")
    live = profile / "modlist.txt"
    rows = read_modlist(live)
    at = [e.name for e in rows].index("Switch")
    rows.insert(at, ModEntry("Favourites_separator", True, False, is_separator=True))
    write_modlist(live, rows)
    report, *_ = _install(tmp_path, monkeypatch, src, ml, None, profile_name="Main",
                          resume=True, kept_entries={profile: []}, mod_choices=None)
    assert report.ok
    assert [e.name for e in read_modlist(live)] == [e.name for e in rows]


@pytest.mark.parametrize("baseline", ["missing", "stale"])
def test_an_update_without_baseline_drops_a_separator_the_new_version_dropped(
        tmp_path, monkeypatch, baseline):
    """With no baseline to tell them apart (none, or one that isn't this
    install's), a separator the old version had and the new one doesn't
    must not be kept as if the user had made it."""
    src = tmp_path / "list.wabbajack"
    first = _choice_list(src, "1.0", b"-Optional\n+Switch\n-Old_separator\n")
    report, staging, profile = _install(tmp_path, monkeypatch, src, first, None,
                                        profile_name="Main")
    live = profile / "modlist.txt"
    assert "Old_separator" in [e.name for e in read_modlist(live)]
    if baseline == "missing":
        (profile / WABBAJACK_LIST_MODLIST).unlink()
    else:       # e.g. left behind by another version: no Old_separator in it
        write_modlist(profile / WABBAJACK_LIST_MODLIST, [ModEntry("Switch", True, False)])
    second = _choice_list(src, "2.0", b"-Optional\n+Switch\n-New_separator\n")
    report, *_ = _install(tmp_path, monkeypatch, src, second, None, profile_name="Main",
                          resume=True, kept_entries={profile: []}, mod_choices=None)
    names = [e.name for e in read_modlist(live)]
    assert report.ok and "New_separator" in names and "Old_separator" not in names


def test_update_prep_wont_rebuild_the_baseline_from_a_republished_list(tmp_path, monkeypatch):
    """The source path now holds another build with the same version (a
    re-published list, its modlist.txt without Old_separator). Rebuilding
    the baseline from it would make Old_separator look like the user's."""
    src = tmp_path / "list.wabbajack"
    first = _choice_list(src, "1.0", b"-Optional\n+Switch\n-Old_separator\n",
                         curated_hash="AAAAAAAAAAA=")
    report, staging, profile = _install(tmp_path, monkeypatch, src, first, None,
                                        profile_name="Main")
    live = profile / "modlist.txt"
    write_modlist(profile / WABBAJACK_LIST_MODLIST, [ModEntry("Switch", True, False)])  # stale
    # Same data id and the same recorded hash: only the bytes differ, as
    # Wabbajack can leave a rewritten modlist.txt's hash as it was.
    _choice_list(src, "1.0", b"-Optional\n+Switch\n", curated_hash="AAAAAAAAAAA=")
    new = tmp_path / "new.wabbajack"
    second = _choice_list(new, "2.0", b"-Optional\n+Switch\n-New_separator\n")
    log = []
    prep = wu.prepare_update(second, new, FakeGame(staging), [(profile, "Main")], staging,
                             list_name="Choices", old_version="1.0", log=log.append)
    assert any("isn't the one it was installed from" in m for m in log)
    report, *_ = _install(tmp_path, monkeypatch, new, second, None, profile_name="Main",
                          resume=True, kept_entries=prep.kept, mod_choices=prep.choices)
    names = [e.name for e in read_modlist(live)]
    assert report.ok and "New_separator" in names and "Old_separator" not in names


@pytest.mark.parametrize("leftover", [False, True])
def test_a_partial_repair_keeps_the_choice_for_a_mod_it_couldnt_build(
        tmp_path, monkeypatch, leftover):
    """A Repair that fails to build a whole mod mustn't drop it from the
    curator baseline or from modlist.txt: the retry that builds it must
    still keep the user's choice for it. *leftover*: the mod's folder is
    still there with only its meta.ini, so it counts as the list's."""
    import shutil as _sh

    from Utils.wabbajack.wabbajack_directives import DirectiveResult
    src = tmp_path / "list.wabbajack"
    ml = _choice_list(src, "1.0", b"-Optional\n+Switch\n-Group_separator\n")
    report, staging, profile = _install(tmp_path, monkeypatch, src, ml, None,
                                        profile_name="Main")
    live = profile / "modlist.txt"
    # The user moves Switch to the top, turns it off and puts a mod of their
    # own right below it.
    rest = [e for e in read_modlist(live) if e.name != "Switch"]
    mine = [ModEntry("Switch", False, False), ModEntry("My Own Mod", True, False),
            ModEntry("My Stuff_separator", True, False, is_separator=True),
            ModEntry("My Other Mod", True, False), *rest]
    write_modlist(live, mine)
    _sh.move(str(staging / "Switch"), str(tmp_path / "gone"))     # the whole mod is gone
    if leftover:
        (staging / "Switch").mkdir()
        _sh.copy2(tmp_path / "gone" / "meta.ini", staging / "Switch" / "meta.ini")

    real = wi.apply_directive
    monkeypatch.setattr(wi, "apply_directive", lambda d, **kw: (
        DirectiveResult(False, error="simulated") if d.to.startswith("Switch/")
        else real(d, **kw)))
    choices, kept, _ = wu.capture_user_choices([profile], FakeGame(staging), staging,
                                               "Choices", pytest.fail)
    _install(tmp_path, monkeypatch, src, ml, None, profile_name="Main", resume=True,
             kept_entries=kept, mod_choices=choices)
    assert "switch" in {e.name.lower() for e in read_modlist(profile / WABBAJACK_LIST_MODLIST)}
    assert _states(live)["Switch"] is False
    assert [e.name for e in read_modlist(live)] == [e.name for e in mine]   # same priority

    monkeypatch.setattr(wi, "apply_directive", real)
    choices, kept, _ = wu.capture_user_choices([profile], FakeGame(staging), staging,
                                               "Choices", pytest.fail)
    report, *_ = _install(tmp_path, monkeypatch, src, ml, None, profile_name="Main",
                          resume=True, kept_entries=kept, mod_choices=choices)
    assert report.ok and _states(live)["Switch"] is False


@pytest.mark.parametrize("source_version", ["1.0", "2.0"])
def test_prepare_update_backfills_only_from_the_installed_version(
        tmp_path, monkeypatch, source_version):
    old = tmp_path / "old.wabbajack"
    new = tmp_path / "new.wabbajack"
    rows = b"-Optional\n-Switch\n+NotBuilt\n-Group_separator\n"
    _choice_list(old, source_version, rows)
    second = _choice_list(new, "2.0", rows)
    profile = tmp_path / "staging" / "profiles" / "Test"
    staging = tmp_path / "staging" / "mods"
    staging.mkdir(parents=True)
    live = profile / "modlist.txt"
    write_modlist(live, [ModEntry("Optional", True, False)])
    write_wabbajack_modlist_info(profile, {"name": "Choices", "version": "1.0",
                                           "mo2_profile": "Main", "source_file": str(old)})
    log = []
    prep = wu.prepare_update(second, new, FakeGame(staging), [(profile, "Main")], staging,
                             list_name="Choices", old_version="1.0", log=log.append)
    matching = source_version == "1.0"
    baseline = profile / WABBAJACK_LIST_MODLIST
    assert baseline.is_file() == matching
    if matching:
        assert _states(baseline) == {"Optional": False, "Optional - Root": False, "Switch": False}
    else:
        assert any("couldn't compare your enable/disable choices" in line for line in log)

    report, *_ = _install(tmp_path, monkeypatch, new, second, None, profile_name="Main",
                          resume=True, kept_entries=prep.kept, mod_choices=prep.choices)
    assert report.ok
    assert _states(live) == {"Optional": matching, "Optional - Root": matching, "Switch": False}


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "latin-1"])
def test_stamped_mods_reads_meta_ini_in_any_mo2_encoding(tmp_path, encoding):
    # MO2 can leave a Latin-1 meta.ini; its mod is still the list's, or an
    # update would move it aside as if the user had added it.
    mod = tmp_path / "Mod"
    mod.mkdir()
    (mod / "meta.ini").write_bytes(
        "[General]\nnotes=Café crème\n\n[Wabbajack]\nmodlist = Fashionista - Steam\n"
        .encode(encoding))
    (tmp_path / "Other").mkdir()
    (tmp_path / "Other" / "meta.ini").write_text("[General]\nversion=1\n")
    assert wu.stamped_mods(tmp_path, "Fashionista - Steam") == {"Mod"}


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "latin-1"])
def test_a_user_updated_mod_is_found_in_any_mo2_encoding(tmp_path, encoding):
    # A BOM used to hide [General]: the version read as empty, and the
    # user's newer version would have been replaced by the list's.
    mod = tmp_path / "CaineWorld"
    mod.mkdir()
    (mod / "meta.ini").write_bytes(
        "[General]\nversion=1.7.3\nnotes=Café\n\n[Wabbajack]\nmodlist = L\n"
        .encode(encoding))
    assert wu.user_updated_mods(tmp_path, {"CaineWorld"}, {"caineworld": "1.7.0"}) \
        == {"CaineWorld": ("1.7.3", "1.7.0")}
    for nl in ("\n", "\r\n", "\r"):                     # CR-only files too
        text = f"[General]{nl}version=2.0{nl}"
        assert wu._meta_version(text.encode(encoding)) == "2.0", repr(nl)
