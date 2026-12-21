"""A collection update doesn't take back a mod the user updated by hand.

The update compared file ids only: a mod the user had put a newer file of in was
"not the revision's file", so the revision's older one was installed over it."""
from __future__ import annotations

import json
import zipfile

import pytest

from Nexus.nexus_api import NexusCollectionMod
from Nexus.nexus_meta import NexusModMeta, read_meta, write_meta
from Utils.collections import collection_install as ci
from Utils.collections.collection_diff import (
    _Installed,
    diff_collection,
    _title,
    find_user_versions,
)
from Utils.mods import mod_install as mi
from test_collection_update_keeps_old_mods import SLUG, World


def _manifest(*files):
    return {"mods": [{"source": {"modId": m, "fileId": f}} for m, f in files]}


def _mods(*files):
    return [NexusCollectionMod(mod_id=m, file_id=f) for m, f in files]


def _kept(old, new, *installed, **kw):
    found = find_user_versions(_manifest(*old), _mods(*new),
                               [_Installed(*i) for i in installed], SLUG, **kw)
    return {fid: mod.folder for fid, mod in found.items()}


@pytest.mark.parametrize("old, own, new, kept", [
    (10, 15, 10, True),         # same file as before: updating changes nothing
    (10, 15, 12, True),         # newer than before, still older than the user's
    (10, 15, 20, False),        # newer than the user's: a real update
    (10, 5, 10, True),          # the user went back a version on purpose
    (10, 5, 12, False),
    (10, 10, 12, False),        # the collection's own file
    (10, 12, 12, False),        # already there
])
def test_only_a_step_back_is_refused(old, own, new, kept):
    got = _kept([(1, old)], [(1, new)], ("Mod", 1, own, SLUG))
    assert got == ({new: "Mod"} if kept else {})


def test_a_file_the_collection_installed_is_not_the_users():
    """An unfinished update to revision 2, then going to another revision."""
    assert _kept([(1, 10)], [(1, 10)], ("Mod", 1, 15, SLUG, "2")) == {}


def test_other_mods_are_not_the_collections():
    old, new = [(1, 10)], [(1, 11)]
    assert _kept(old, new, ("Mod", 1, 15, "other")) == {}
    assert _kept(old, new, ("Mod", 2, 15, "")) == {}
    # The collection's file is still there: the user's is an addition.
    assert _kept(old, new, ("Mod", 1, 10, SLUG), ("Extra", 1, 15, "")) == {}
    assert _kept([], new, ("Mod", 1, 15, SLUG)) == {}           # no old manifest


def test_a_mod_that_lost_its_link_counts_only_on_a_page_with_one_file():
    assert _kept([(1, 10)], [(1, 10)], ("Mod", 1, 15, "")) == {10: "Mod"}
    assert _kept([(1, 10)], [(1, 10)], ("Mod", 1, 15, ""), untagged=False) == {}
    assert _kept([(1, 10), (1, 11)], [(1, 10), (1, 11)],
                 ("Main", 1, 15, ""), ("HD", 1, 11, SLUG)) == {}


def test_several_files_of_one_page():
    old = [(1, 10), (1, 11)]
    hd = ("HD", 1, 11, SLUG)
    main = ("Main", 1, 15, SLUG)
    assert _kept(old, old, main, hd) == {10: "Main"}
    # A third file is an addition, and still gets installed.
    assert _kept(old, [*old, (1, 14)], main, hd) == {10: "Main"}
    # Can't tell which of the two new files is Main's: both get installed.
    assert _kept(old, [(1, 12), (1, 13)], main, hd) == {}
    assert _kept(old, old, main, ("HD", 1, 16, SLUG)) == {10: "Main", 11: "HD"}


def _page(*files, mod_id=1):
    return [NexusCollectionMod(mod_id=mod_id, file_id=f, mod_name="Page", file_name=n,
                               version=n.split()[-1])
            for f, n in files]


@pytest.mark.parametrize("note", ["", SLUG])
def test_names_tell_which_file_of_a_page_the_users_stands_in_for(note):
    def kept(old, new, *own):
        mine = [_Installed(n, 1, f, SLUG, kept_for=note, archive=f"{n}-1-{f}.zip")
                for n, f in own]
        return {fid: m.folder for fid, m in find_user_versions(
            _manifest(*old), _page(*new), mine, SLUG).items()}
    files = (12, "HD Textures 1.0"), (13, "Main File 1.0")
    old = [(1, 10)] if not note else [(2, 20)]          # noted: the page was dropped
    assert kept(old, files, ("Main File", 15)) == {13: "Main File"}
    assert kept(old, files, ("HD Textures", 15)) == {12: "HD Textures"}
    # One of them is newer: only the user's own counterpart decides.
    files = (12, "HD Textures 1.0"), (19, "Main File 3.0")
    assert kept(old, files, ("Main File", 15)) == {}
    assert kept(old, files, ("HD Textures", 15)) == {12: "HD Textures"}
    # More of the user's than the revision asks for.
    assert kept(old, files[:1], ("Main File", 15), ("HD Textures", 16)) == {12: "HD Textures"}


def test_a_missing_add_on_is_not_taken_for_the_file_the_user_replaced():
    """The add-on (11) had failed to install, and is unchanged; the main file isn't."""
    main = _Installed("Cool Mod", 1, 15, SLUG, archive="Cool Mod-1-15.zip")
    got = find_user_versions(_manifest((1, 10), (1, 11)),           # no names at all
                             _page((12, "Cool Mod 1.2"), (11, "Cool Mod HD Add-on")),
                             [main], SLUG)
    assert got == {12: main}


@pytest.mark.parametrize("dropped", [True, False])
def test_a_new_add_on_is_not_taken_for_the_file_the_user_replaced(dropped):
    """Its name is closer to the user's folder; but the main file is still asked
    for, unchanged, and that is the one the user's took over from."""
    main = _Installed("Cool Mod", 1, 15, SLUG, archive="Cool Mod-1-15.zip",
                      replaces=10 if dropped else 0)    # (else it is the only one gone)
    entries = [(10, "Main File")] + [(11, "Optional ESP")] * dropped     # 11 never got in
    old = {"mods": [{"name": "Cool Mod", "source": {
        "modId": 1, "fileId": f, "logicalFilename": n}} for f, n in entries]}
    got = find_user_versions(
        old, _page((10, "Main File"), (14, "Cool Mod Patch")), [main], SLUG)
    assert got == {10: main}


@pytest.mark.parametrize("replaced, kept", [(11, 12), (10, 10)])
def test_the_noted_file_beats_names_and_order(replaced, kept):
    """Main (11 -> 12) was updated by hand; the add-on (10), uploaded first, had
    failed to install. Nothing but the note tells the two apart."""
    mine = _Installed("Cool Mod", 1, 15, SLUG, archive="Cool Mod-1-15.zip",
                      replaces=replaced)
    old = {"mods": [{"name": "Cool Mod", "source": {"modId": 1, "fileId": f}}
                    for f in (10, 11)]}
    got = find_user_versions(old, _page((10, "Cool Mod"), (12, "Cool Mod")), [mine], SLUG)
    assert got == {kept: mine}


@pytest.mark.parametrize("new", [
    [(14, "Cool Mod Patch")],                               # Main was dropped
    [(12, "Something Else"), (14, "Cool Mod Patch")],       # or renamed: not clear
    [(14, "HD Add-on 2.0")],                                # the add-on's next version
])
def test_a_file_the_users_does_not_clearly_stand_in_for_is_installed(new):
    main = _Installed("Cool Mod", 1, 15, SLUG, archive="Cool Mod-1-15.zip", replaces=11)
    old = {"mods": [{"name": "Cool Mod", "source": {
        "modId": 1, "fileId": f, "logicalFilename": n}}
        for f, n in ((10, "HD Add-on"), (11, "Cool Mod"))]}
    assert find_user_versions(old, _page(*new), [main], SLUG) == {}


@pytest.mark.parametrize("fid", [14, 19])       # older and newer than the user's
@pytest.mark.parametrize("name, same", [
    ("Cool Mod Textures 2.1b", True), ("CoolMod_Textures v3", True),
    ("Cool Mod Textures Patch", False), ("Cool Mod", False),
    ("Cool Mod Textures 4K", False)])
def test_a_page_with_one_file_goes_by_its_title_too(fid, name, same):
    """The page's only file was dropped for an add-on, or has a new version."""
    mine = _Installed("Cool Mod", 1, 15, SLUG, archive="Cool Mod Textures-1-2-0-1700.zip")
    old = {"mods": [{"name": "Cool Mod", "source": {
        "modId": 1, "fileId": 10, "logicalFilename": "Cool Mod Textures"}}]}
    newer: dict = {}
    got = find_user_versions(old, _page((fid, name)), [mine], SLUG, newer=newer)
    assert got == ({14: mine} if same and fid == 14 else {})
    assert newer == ({15: 19} if same and fid == 19 else {})


def test_a_missing_file_is_not_what_a_noted_mod_stands_in_for():
    """The user's main file is kept though the revision dropped it; the add-on
    (11) failed to download."""
    mine = _Installed("Cool Mod", 1, 15, SLUG, archive="Cool Mod-1-15.zip",
                      kept_for=SLUG, replaces=10)
    old = {"mods": [{"source": {"modId": 1, "fileId": 11, "logicalFilename": "Add-on"}}]}
    assert find_user_versions(old, _page((11, "Add-on")), [mine], SLUG) == {}


@pytest.mark.parametrize("name, version, other, other_version, same", [
    ("Textures 1.0", "1.0", "Textures 1.4b", "1.4b", True),
    ("Textures v1", "1", "textures_v2", "v2", True),
    ("Textures", "1.0", "Textures version 1.4", "1.4", True),
    ("SkyUI_5_2_SE", "5.2", "SkyUI 5.1 SE", "5.1", True),
    ("Textures 1.0", "", "Textures 1.4", "", False),             # versions unknown
    ("Plugin for 1.5.97", "2.0", "Plugin for 1.6.1170", "2.0", False),
    ("Plugin for 1.6.1170", "1.6", "Plugin for 1.6.640", "1.6", False),
    ("Plugin for 1.5.97", "1.5.97", "Plugin for 1.6.1170", "1.6.1170", False),
    ("Plugin 1_5_97", "1.5.97.0", "Plugin 1.6.640", "1.6.640", False),
    ("Plugin", "1.5.97", "Plugin", "1.6.1170", False),
    ("Plugin", "1.6.1170", "Plugin 1.6.1170", "1.6.1170", True),
    ("Plugin for 2.21", "2.21", "Plugin for 2.3", "2.3", False),  # any other game
    ("Plugin 1.6.2", "1.6.2", "Plugin 1.7.0", "1.7.0", True),     # the mod's own
    ("Plugin", "1.5.97-1.6.1170", "Plugin", "1.5.97", False),     # for both, for one
    ("Plugin 1.5.97", "1.5.97, 1.6.1170", "Plugin 1.5.97", "1.5.97", False),
    ("Plugin 1.6.x", "1.6.x", "Plugin 1.5.x", "1.5.x", False),
    ("Preset 1.5", "1.0", "Preset 2.5", "1.0", False),
    ("Textures 2048", "1.0", "Textures 4096", "1.0", False),
    ("Textures 2K", "1.0", "Textures 4K", "1.0", False),
    ("Part 1", "1", "Part 2", "2", False),
    ("Part 1", "1.0", "Part 2", "2.0", False),
    ("Preset 1 2", "", "Preset 12", "", False),
    ("Mod Final", "Final", "Mod", "1.0", False),                 # not a number
    ("Mod", "", "Mod 2", "", False),
])
def test_only_a_version_number_is_left_out_of_a_title(
        name, version, other, other_version, same):
    assert (_title(name, version) == _title(other, other_version)) is same


@pytest.mark.parametrize("name, stands_for", [
    ("Textures 2048", 12), ("Textures 4096", 13), ("Textures 1024", 0)])
def test_numbered_variants_are_different_files(name, stands_for):
    mine = _Installed("Textures", 374, 15, SLUG, kept_for=SLUG, version="1.5",
                      archive=f"{name}-374-1-5-1700000000.zip")
    got = find_user_versions(
        _manifest((2, 20)), _page((12, "Textures 2048"), (13, "Textures 4096"), mod_id=374),
        [mine], SLUG)
    assert got == ({stands_for: mine} if stands_for else {})


@pytest.mark.parametrize("fid", [14, 19])
def test_a_plugin_for_another_game_version_is_not_the_users(fid):
    """The page had one file, for 1.6.1170, and now has one for 1.5.97."""
    mine = _Installed("Plugin", 1, 15, SLUG, version="1.6.1170",
                      archive="Plugin AE-1-1-6-1170-1700000000.zip")
    old = {"mods": [{"name": "Plugin", "version": "1.6.640", "source": {
        "modId": 1, "fileId": 10, "logicalFilename": "Plugin AE"}}]}
    new = [NexusCollectionMod(mod_id=1, file_id=fid, file_name="Plugin AE", version="1.5.97")]
    newer: dict = {}
    assert find_user_versions(old, new, [mine], SLUG, newer=newer) == {} == newer


@pytest.mark.parametrize("sep", [" ", "_", "-", ": ", " (", " v", "_v", " version ", " game v",
                                 " - "])
@pytest.mark.parametrize("dot", [".", "_", "-", ","])
@pytest.mark.parametrize("tail", ["", "-beta", "a", ")", ".0"])
def test_what_a_file_is_for_counts_however_it_is_written(sep, dot, tail):
    def title(number, word="for"):
        number = number.replace(".", dot) + tail
        return _title(f"Plugin {word}{sep}{number}", number)
    assert title("2.21") != title("2.3")
    assert title("1.5.97") != title("1.6.1170")
    assert title("1.5.97", word="") != title("1.6.1170", word="")
    # Only in the version, and with something before it.
    for before in "", "v", "AE ":
        assert _title("Plugin", before + "1.5.97".replace(".", dot) + tail) \
            != _title("Plugin", before + "1.6.1170".replace(".", dot) + tail)


@pytest.mark.parametrize("archive, same", [
    ("Plugin-374-1-6-1170-1700000000.zip", False), ("Plugin-374-1-4-1700000000.zip", True),
    # The mod's id is in the title too: "Plugin" alone isn't its name.
    ("Plugin-374-Patch-374-1-4-1700000000.zip", False)])
def test_the_archives_name_tells_the_game_version_when_meta_ini_has_none(archive, same):
    mine = _Installed("Plugin", 374, 15, SLUG, archive=archive, kept_for=SLUG)
    new = [NexusCollectionMod(mod_id=374, file_id=12, file_name="Plugin", version="1.3")]
    assert find_user_versions(_manifest((2, 20)), new, [mine], SLUG) \
        == ({12: mine} if same else {})


@pytest.mark.parametrize("fid", [14, 19])
@pytest.mark.parametrize("own, same", [("1.5.97", False), ("1.6.1170", True)])
def test_the_users_copy_must_be_for_the_same_game_version_too(own, same, fid):
    """The old file and its next version are for 1.6.1170."""
    mine = _Installed("Plugin", 374, 15, SLUG, version="3.0", replaces=10,
                      archive=f"Plugin {own}-374-3-0-1700000000.zip")
    old = {"mods": [{"name": "Plugin", "version": "2.0", "source": {
        "modId": 374, "fileId": 10, "logicalFilename": "Plugin 1.6.1170"}}]}
    new = [NexusCollectionMod(mod_id=374, file_id=fid, file_name="Plugin 1.6.1170",
                              version="2.1")]
    newer: dict = {}
    got = find_user_versions(old, new, [mine], SLUG, newer=newer)
    assert got == ({14: mine} if same and fid == 14 else {})
    assert newer == ({15: 19} if same and fid == 19 else {})


@pytest.mark.parametrize("fid", [14, 19])
@pytest.mark.parametrize("archive", [
    "Plugin-374-Patch-374-1-4-1700000000.zip", "Plugin Patch-374-1-4-1700000000.zip"])
def test_a_patch_in_the_main_files_place_is_not_its_next_version(archive, fid):
    mine = _Installed("Plugin", 374, 15, SLUG, version="1.4", archive=archive, replaces=10)
    old = {"mods": [{"name": "Plugin", "version": "2.0", "source": {
        "modId": 374, "fileId": 10, "logicalFilename": "Plugin"}}]}
    newer: dict = {}
    assert find_user_versions(old, _page((fid, "Plugin 2.1"), mod_id=374), [mine], SLUG,
                              newer=newer) == {} == newer


def test_a_folder_named_after_the_page_doesnt_make_an_add_on_the_main_file():
    addon = _Installed("Cool Mod", 1, 15, SLUG, archive="HD Add-on-1-15.7z", kept_for=SLUG)
    assert find_user_versions(_manifest((2, 20)),
                              _page((12, "Cool Mod"), (13, "Patch")), [addon], SLUG) == {}


def test_the_archive_says_more_than_a_folder_named_after_the_page():
    addon = _Installed("Cool Mod", 1, 15, SLUG, archive="HD Add-on-1-15.7z", kept_for=SLUG)
    got = find_user_versions(_manifest((2, 20)),
                             _page((12, "Cool Mod"), (13, "HD Add-on")), [addon], SLUG)
    assert got == {13: addon}


def test_the_root_half_goes_with_its_mod():
    assert _kept([(1, 10)], [(1, 10)], ("Mod", 1, 15, SLUG),
                 ("Mod - Root", 1, 15, SLUG)) == {10: "Mod"}


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.old_manifest.update(_manifest((1, 10), (2, 20), (3, 30)))
    (w.profile / "collection.json").write_text(json.dumps(w.old_manifest))
    return w


def _by_hand(world, name="Alpha 1.0", mod_id=1, file_id=15, **kw):
    (world.staging / name / "a.esp").write_text("the user's")
    extra = "version=1.0\n" + kw.pop("extra", "")
    world.old_mod(name, mod_id, file_id, {}, extra=extra, **kw)


@pytest.mark.parametrize("slug", [SLUG, ""])
def test_the_users_version_survives_an_update(world, slug):
    _by_hand(world, slug=slug)
    world.update()
    assert world.control.update_complete is True, world.logs
    assert 11 not in world.asked
    assert world.text("Alpha 1.0/a.esp") == "the user's"
    assert "Alpha 2.0" not in world.folders()
    assert [n for n in world.names() if n in ("Mine", "Alpha 1.0")] == ["Mine", "Alpha 1.0"]
    assert world.text("Beta/b.txt") == "beta 2"
    assert world.manifest() == "revision 2"


def test_it_stays_through_the_next_update_until_the_collection_is_newer(world):
    _by_hand(world)
    world.update()
    schema = {**_manifest((1, 11), (2, 21), (4, 41)), "marker": "revision 2"}
    (world.profile / "collection.json").write_text(json.dumps(schema))
    world.update()
    assert world.text("Alpha 1.0/a.esp") == "the user's"
    world.files[19] = {"a.esp": "alpha 3"}
    world.new[0] = ("Alpha 3.0", 1, 19)
    world.update()
    assert "Alpha 1.0" not in world.folders()
    assert world.text("Alpha 3.0/a.esp") == "alpha 3"


def test_the_collection_marks_what_it_installs(world):
    world.update()
    meta = read_meta(world.staging / "Alpha 2.0" / "meta.ini")
    assert (meta.from_collection, meta.from_collection_revision) == (SLUG, "2")


def test_the_users_version_gets_no_patches(world, monkeypatch):
    _by_hand(world, name="Beta", mod_id=2, file_id=25)
    seen = {}

    def patches(**kw):
        seen["folder"] = kw["mod_folder_for"]({"name": "Beta", "source": {"fileId": 21}})
        from Utils.collections.collection_patches import PatchResult
        return PatchResult()
    monkeypatch.setattr("Utils.collections.collection_patches.apply_collection_patches",
                        patches)
    world.update()
    assert seen == {"folder": None}


def _install_again(world, revision, *files):
    schema = {"mods": [{"name": n, "source": {"type": "nexus", "modId": m, "fileId": f}}
                       for n, m, f in files]}
    (world.profile / "collection.json").write_text(json.dumps(schema))
    world.asked.clear()
    ci.run_collection_install(
        game=world.game, api=None, downloader=world,
        mods=[NexusCollectionMod(mod_id=m, file_id=f, mod_name=n) for n, m, f in files],
        download_link_path="", profile_dir=world.profile, old_profile_dir=None,
        collection_slug=SLUG, revision_number=revision, collection_schema_cache=schema,
        control=ci.CollectionInstallControl(),
        callbacks=ci.CollectionInstallCallbacks(on_log=world.logs.append))


def test_resuming_an_install_keeps_it_too(world):
    _by_hand(world)
    _install_again(world, 1, ("Alpha", 1, 10))
    assert world.asked == [], world.logs
    assert world.text("Alpha 1.0/a.esp") == "the user's"


def test_repeating_the_install_after_an_update_kept_an_unlinked_mod(world):
    """Mosaic had dropped the collection link; the update notes that it stays."""
    _by_hand(world, slug="", extra="notes=mine\n")
    world.update()
    meta = (world.staging / "Alpha 1.0" / "meta.ini").read_text()
    assert f"keptforcollection = {SLUG}" in meta and "notes = mine" in meta
    noted = read_meta(world.staging / "Alpha 1.0" / "meta.ini")
    assert not noted.from_collection and noted.replaces_collection_file == 11
    _install_again(world, 2, *world.new)
    assert world.asked == [], world.logs
    assert world.text("Alpha 1.0/a.esp") == "the user's"
    assert "Alpha 2.0" not in world.folders()


def test_a_kept_unlinked_mod_is_never_removed_with_the_collection(world):
    from Utils.collections.installed_collections import resolve_owned_mod_names
    _by_hand(world, slug="")
    world.update()
    (world.profile / "collection.json").write_text(
        json.dumps(_manifest((1, 11), (2, 21), (4, 41))))
    owned = resolve_owned_mod_names(world.game, world.profile, {
        "slug": SLUG, "manifest": _manifest((1, 11), (2, 21), (4, 41))})
    assert "Alpha 1.0" not in owned and "Beta" in owned
    world.new = world.new[1:]                       # the next revision drops it
    world.update()
    assert world.control.update_complete is True
    assert world.text("Alpha 1.0/a.esp") == "the user's"
    assert "Alpha 1.0" in world.names()


def test_a_kept_unlinked_mod_stays_the_users_when_a_revision_lists_its_file(world):
    from Utils.collections.collection_patches import _tag_mod_as_patched
    from Utils.collections.installed_collections import resolve_owned_mod_names
    _by_hand(world, slug="")
    world.update()

    def on_revision(*files):
        (world.profile / "collection.json").write_text(json.dumps(_manifest(*files)))
    on_revision((1, 11), (2, 21), (4, 41))
    world.new[0] = ("Alpha", 1, 15)                 # the user's very file
    world.update()
    assert world.asked == []
    _tag_mod_as_patched(world.staging / "Alpha 1.0", SLUG, "2")
    assert not read_meta(world.staging / "Alpha 1.0" / "meta.ini").from_collection
    on_revision((1, 15), (2, 21), (4, 41))
    assert "Alpha 1.0" not in resolve_owned_mod_names(world.game, world.profile, {
        "slug": SLUG, "manifest": _manifest((1, 15), (2, 21))})
    world.new = world.new[1:]                       # and the one after drops it
    world.update()
    assert world.control.update_complete is True
    assert world.text("Alpha 1.0/a.esp") == "the user's"
    assert "Alpha 1.0" in world.names()


@pytest.mark.parametrize("noted", [True, False])
@pytest.mark.parametrize("slug, mark, patched", [
    (SLUG, "", False), ("", "", False),             # installed by the user
    (SLUG, "fromCollectionRevision=1\n", True)])    # by the collection
def test_the_users_file_is_not_patched_when_a_revision_lists_it(
        world, slug, mark, patched, noted):
    import zlib
    bsdiff4 = pytest.importorskip("bsdiff4")
    _by_hand(world, slug=slug, extra=mark)
    if noted and not patched:
        world.update()
    diff = world.tmp / "colarchive" / "patches" / "Alpha 1.0" / "a.esp.diff"
    diff.parent.mkdir(parents=True)
    diff.write_bytes(bsdiff4.diff(b"the user's", b"patched"))
    world.bundle({})
    crc = zlib.crc32(b"the user's") & 0xFFFFFFFF
    world.patches = {"Alpha 1.0": {"a.esp": f"{crc:08X}"}}
    world.new[0] = ("Alpha 1.0", 1, 15)
    world.update()
    assert world.control.update_complete is True, world.logs
    assert world.text("Alpha 1.0/a.esp") == ("patched" if patched else "the user's")


def test_a_linked_mod_the_user_updated_stays_when_a_revision_drops_it(world):
    _by_hand(world)
    world.new = world.new[1:]
    for revision in ((2, 21), (4, 41)), ((2, 21),):
        world.update()
        assert world.control.update_complete is True
        assert world.text("Alpha 1.0/a.esp") == "the user's"
        assert "Alpha 1.0" in world.names() and "Gone" not in world.folders()
        # The mod's page isn't in the manifest any more: the note still tells.
        (world.profile / "collection.json").write_text(json.dumps(_manifest(*revision)))


@pytest.mark.parametrize("slug", [SLUG, ""])
def test_a_revision_going_back_from_the_users_file_does_not_take_it_back(world, slug):
    _by_hand(world, slug=slug)
    for old, new in (None, 15), (15, 12), (12, 12):
        if old:
            (world.profile / "collection.json").write_text(
                json.dumps(_manifest((1, old), (2, 21), (4, 41))))
        world.new[0] = ("Alpha", 1, new)
        world.update()
        assert world.control.update_complete is True
        assert 12 not in world.asked
        assert world.text("Alpha 1.0/a.esp") == "the user's"
        assert "Alpha" not in world.folders()


@pytest.mark.parametrize("slug", [SLUG, ""])
@pytest.mark.parametrize("pinned, kept", [(12, True), (19, False)])
def test_a_dropped_mod_that_comes_back_older_does_not_replace_the_users(
        world, slug, pinned, kept):
    _by_hand(world, slug=slug)
    world.update()                                  # kept, and noted
    rest = world.new[1:]
    manifests = _manifest((1, 11), (2, 21), (4, 41)), _manifest((2, 21), (4, 41))
    for manifest, new in zip(manifests, (rest, [("Alpha", 1, pinned), *rest])):
        (world.profile / "collection.json").write_text(json.dumps(manifest))
        world.new = new
        world.files[pinned] = {"a.esp": "the collection's"}
        world.update()
        assert world.control.update_complete is True
    assert (pinned not in world.asked) is kept
    assert ("Alpha" not in world.folders()) is kept
    # A newer one replaces a linked mod, and goes next to one without a link.
    assert ("Alpha 1.0" in world.folders()) is (kept or not slug)
    if "Alpha 1.0" in world.folders():
        assert world.text("Alpha 1.0/a.esp") == "the user's"


@pytest.mark.parametrize("slug", [SLUG, ""])
def test_a_page_that_comes_back_with_two_older_files(world, slug):
    _by_hand(world, slug=slug)
    world.update()                                  # kept, and noted
    rest = world.new[1:]
    (world.profile / "collection.json").write_text(
        json.dumps(_manifest((2, 21), (4, 41))))
    world.new = [("Alpha 1.0", 1, 12), ("Alpha Extra", 1, 13), *rest]
    world.files.update({12: {"a.esp": "older"}, 13: {"x.txt": "extra"}})
    world.update()
    assert world.control.update_complete is True
    assert world.asked == [13]
    assert world.text("Alpha 1.0/a.esp") == "the user's"
    assert world.text("Alpha Extra/x.txt") == "extra"


def test_what_is_installed_after_all_never_goes_over_the_users(world):
    _by_hand(world, name="Beta", mod_id=2, file_id=25, slug="")
    world.update()                                  # kept, and noted
    schema = _manifest((1, 11), (2, 21), (4, 41))
    (world.profile / "collection.json").write_text(json.dumps(schema))
    world.files[29] = {"b.txt": "beta 3"}
    world.new[1] = ("Beta", 2, 29)                  # newer, but the user's isn't linked
    world.update()
    assert world.control.update_complete is True
    assert world.text("Beta/a.esp") == "the user's"
    assert world.text("Beta (2)/b.txt") == "beta 3"
    assert {"Beta", "Beta (2)"} <= set(world.names())
    world.update()
    assert world.asked == []


@pytest.mark.parametrize("name, replaced", [("Alpha Patch", False), ("Alpha", True)])
def test_a_newer_file_replaces_the_users_only_when_it_is_the_same_one(
        world, name, replaced):
    old = _manifest((1, 10), (1, 9), (2, 20), (3, 30))
    for entry, title in zip(old["mods"], ("Alpha", "Alpha HD Textures")):
        entry["source"]["logicalFilename"] = title
    (world.profile / "collection.json").write_text(json.dumps(old))
    _by_hand(world, extra="installationfile=Alpha-1-15.zip\nreplacesCollectionFile=10\n")
    world.files[19] = {"p.txt": "newer"}
    world.new[0] = (name, 1, 19)
    world.update()
    assert world.control.update_complete is True
    assert world.text(f"{name}/p.txt") == "newer"
    assert ("Alpha 1.0" not in world.folders()) is replaced


def test_a_collections_own_copy_clears_the_note(world):
    _by_hand(world)
    world.update()
    assert read_meta(world.staging / "Alpha 1.0" / "meta.ini").kept_for_collection == SLUG
    schema = _manifest((1, 11), (2, 21), (4, 41))
    (world.profile / "collection.json").write_text(json.dumps(schema))
    world.files[19] = {"a.esp": "alpha 3"}
    world.new[0] = ("Alpha 1.0", 1, 19)             # newer, and the same folder
    world.update()
    assert world.text("Alpha 1.0/a.esp") == "alpha 3"
    assert read_meta(world.staging / "Alpha 1.0" / "meta.ini").kept_for_collection == ""


@pytest.mark.parametrize("own", [True, False])
def test_unticking_an_optional_never_removes_a_kept_unlinked_mod(world, own):
    _by_hand(world, slug="" if own else SLUG)
    if own:
        world.update()                              # notes it as the user's
    optional = NexusCollectionMod(mod_id=1, file_id=15, mod_name="Alpha", optional=True)
    ci.run_collection_install(
        game=world.game, api=None, downloader=world, mods=[],
        download_link_path="", profile_dir=world.profile, old_profile_dir=None,
        collection_slug=SLUG, revision_number=2, collection_schema_cache={"mods": []},
        skipped_fids={15}, skipped_mods=[optional], control=ci.CollectionInstallControl(),
        callbacks=ci.CollectionInstallCallbacks(on_log=world.logs.append))
    assert (world.staging / "Alpha 1.0").is_dir() is own


@pytest.mark.parametrize("install", ["hand", "collection"])
def test_a_real_replace_notes_which_file_it_took_the_place_of(world, install):
    archive = world.tmp / "Alpha-1-15.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("a.esp", "newer")
    meta = NexusModMeta(mod_id=1, file_id=15,
                        from_collection=SLUG if install == "collection" else "")
    assert mi.install_collection_archive(
        str(archive), world.game, world.profile, log_fn=world.logs.append,
        preferred_name="Alpha 1.0", prebuilt_meta=meta) == "Alpha 1.0"
    got = read_meta(world.staging / "Alpha 1.0" / "meta.ini")
    assert (got.file_id, got.from_collection) == (15, SLUG)
    assert got.replaces_collection_file == (10 if install == "hand" else 0)


def test_an_install_by_hand_drops_the_mark(tmp_path):
    """Also where the old meta.ini is updated in place (a Root Folder update)."""
    folder = tmp_path / "Mod"
    folder.mkdir()
    write_meta(folder / "meta.ini", NexusModMeta(
        mod_id=1, file_id=10, from_collection=SLUG, from_collection_revision="2"))
    archive = tmp_path / "mod.zip"
    archive.write_bytes(b"x")
    mi._write_install_meta(folder, archive, object(), lambda m: None,
                           prebuilt_meta=NexusModMeta(mod_id=1, file_id=15),
                           from_collection=SLUG)
    meta = read_meta(folder / "meta.ini")
    assert (meta.file_id, meta.from_collection, meta.from_collection_revision) \
        == (15, SLUG, "")
    assert meta.replaces_collection_file == 10
    # Updated by hand once more: still in place of the collection's file.
    write_meta(folder / "meta.ini", NexusModMeta(
        mod_id=1, file_id=15, from_collection=SLUG, kept_for_collection=SLUG))
    mi._write_install_meta(folder, archive, object(), lambda m: None,
                           prebuilt_meta=NexusModMeta(mod_id=1, file_id=17),
                           from_collection=SLUG)
    meta = read_meta(folder / "meta.ini")
    assert (meta.replaces_collection_file, meta.kept_for_collection) == (10, SLUG)
    # The collection's own copy again.
    mi._write_install_meta(folder, archive, object(), lambda m: None,
                           prebuilt_meta=NexusModMeta(mod_id=1, file_id=19,
                                                      from_collection=SLUG))
    meta = read_meta(folder / "meta.ini")
    assert (meta.replaces_collection_file, meta.kept_for_collection) == (0, "")
    # Writing other fields later doesn't lose the mark.
    write_meta(folder / "meta.ini", NexusModMeta(from_collection_revision="3"))
    write_meta(folder / "meta.ini", NexusModMeta(endorsed=True))
    assert read_meta(folder / "meta.ini").from_collection_revision == "3"


def test_the_confirmation_lists_it_as_kept(world):
    _by_hand(world, extra="version=1.5\n")
    diff = diff_collection(
        old_manifest=world.old_manifest, new_mods=_mods((1, 11), (2, 21), (4, 41)),
        staging_path=world.staging, installed_names_lower={n.lower() for n in world.names()},
        collection_slug=SLUG)
    assert {f: (m.folder, m.version) for f, m in diff.kept.items()} == {
        11: ("Alpha 1.0", "1.5")}
    assert diff.to_update_old == ["Beta"] and diff.to_remove == ["Gone"]
    assert diff.to_install_fids == [41]
