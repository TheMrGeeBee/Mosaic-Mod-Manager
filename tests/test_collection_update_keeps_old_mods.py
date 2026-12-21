"""A collection update keeps every old mod until its replacement is installed.

It used to delete the changed, dropped, bundled and patched mods before the
first download, so a rate limit, a failed download, a pause or a cancel left
the user without them -- on a profile already marked as the new revision.

These run the real installer on real archives; only the download is faked.
"""
from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

import Utils.mods.mod_install as mi
from Nexus.nexus_api import NexusCollectionMod
from Nexus.nexus_download import DownloadResult
from Nexus.nexus_meta import read_meta
from Utils.collections import collection_install as ci
from Utils.collections.collection_diff import diff_collection
from Utils.collections.collection_update import build_update_plan
from Utils.mods.modlist import ModEntry, read_modlist, write_modlist
from Utils.plugins.plugins import PluginEntry, read_plugins, write_plugins

SLUG = "slug"


class _Game:
    name = "Test"
    game_id = "test"
    nexus_game_domain = "test"
    supports_bain = False
    plugin_extensions = [".esp"]
    plugins_use_star_prefix = True
    mod_required_top_level_folders: set = set()

    def __init__(self, profile: Path):
        self._profile = profile

    def set_active_profile_dir(self, _p):
        pass

    def load_paths(self):
        pass

    def get_effective_mod_staging_path(self):
        return self._profile / "mods"

    def get_effective_filemap_path(self):
        return self._profile / "filemap.txt"

    def get_deploy_active(self):
        return False

    def get_mod_data_path(self):
        return None

    def get_game_path(self):
        return None


class World:
    """A profile on revision 1: Alpha 1.0 (page 1), Beta (page 2, same name in
    both revisions), Gone (page 3, dropped by revision 2), Mine (the user's)."""

    def __init__(self, tmp_path: Path, monkeypatch):
        self.tmp = tmp_path
        self.cache = tmp_path / "cache"
        self.cache.mkdir()
        self.profile = tmp_path / "profile"
        self.staging = self.profile / "mods"
        self.staging.mkdir(parents=True)
        self.game = _Game(self.profile)
        self.logs: list[str] = []
        self.fail: set[int] = set()          # file ids whose download fails
        self.stop_at: "int | None" = None    # pause when this file is asked for
        self.control = ci.CollectionInstallControl()
        self.ended: list[str] = []
        self.asked: list[int] = []
        self.manifest_extra: list[dict] = []
        self.patches: dict = {}
        self.files = {11: {"a.esp": "alpha 2"}, 21: {"b.txt": "beta 2"},
                      41: {"d.txt": "delta"}}
        self.new = [("Alpha 2.0", 1, 11), ("Beta", 2, 21), ("Delta", 4, 41)]

        self.old_mod("Alpha 1.0", 1, 10, {"a.esp": "alpha 1"})
        self.old_mod("Beta", 2, 20, {"b.txt": "beta 1"})
        self.old_mod("Gone", 3, 30, {"g.txt": "gone"})
        self.old_mod("Mine", 9, 90, {"m.esp": "mine"}, slug="")
        self.write_list("Mine", "Alpha 1.0", "Beta", "Gone")
        self.bundle({})
        write_plugins(self.profile / "plugins.txt",
                      [PluginEntry(name="m.esp", enabled=True),
                       PluginEntry(name="a.esp", enabled=False)], star_prefix=True)
        self.old_manifest = {"mods": [], "marker": "revision 1"}
        (self.profile / "collection.json").write_text(json.dumps(self.old_manifest))

        monkeypatch.setattr(ci, "list_all_cache_dirs", lambda _n: [])
        monkeypatch.setattr(ci, "get_download_cache_dir_for_game", lambda _n: self.cache)
        monkeypatch.setattr(ci, "load_extra_download_locations", lambda: [])
        monkeypatch.setattr(ci, "is_default_downloads_disabled", lambda: True)
        monkeypatch.setattr(ci, "should_fallback_to_browser", lambda _r: False)
        monkeypatch.setattr(ci, "load_clear_archive_after_install", lambda: False)
        monkeypatch.setattr(ci, "download_with_retry", lambda fn, *_a: fn())
        monkeypatch.setattr(mi, "_add_plugins", lambda *a, **k: None)

    def write_list(self, *names):
        write_modlist(self.profile / "modlist.txt",
                      [ModEntry(name=n, enabled=True, locked=False) for n in names])

    def old_mod(self, name, mod_id, file_id, files, slug=SLUG, extra=""):
        folder = self.staging / name
        for rel, text in files.items():
            (folder / rel).parent.mkdir(parents=True, exist_ok=True)
            (folder / rel).write_text(text)
        (folder / "meta.ini").write_text(
            f"[General]\nmodid={mod_id}\nfileid={file_id}\n"
            + (f"fromCollection={slug}\n" if slug else "") + extra)

    def bundle(self, contents: dict):
        """The cached revision-2 collection archive, with these bundled mods."""
        import py7zr
        root = self.tmp / "colarchive"
        root.mkdir(exist_ok=True)
        (root / "collection.json").write_text(json.dumps({"mods": []}))
        for name, files in contents.items():
            for rel, text in files.items():
                (root / "bundled" / name / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / "bundled" / name / rel).write_text(text)
        with py7zr.SevenZipFile(self.cache / f"{SLUG}_rev2.7z", "w") as arc:
            arc.writeall(str(root), arcname="")

    def download_file(self, *, file_id, mod_id, cancel=None, **_k):
        self.asked.append(file_id)
        if file_id == self.stop_at:
            self.control.pause.set()
            self.control.stop.set()
            return DownloadResult(success=False, error="cancelled")
        if file_id in self.fail:
            return DownloadResult(success=False, error="rate limited", status_code=429)
        path = self.cache / f"file-{file_id}.zip"
        with zipfile.ZipFile(path, "w") as zf:
            for rel, text in self.files[file_id].items():
                zf.writestr(rel, text)
        return DownloadResult(success=True, file_path=path, file_name=path.name,
                              mod_id=mod_id, file_id=file_id)

    def update(self):
        """One "Update Collection" run: diff, plan, install."""
        self.asked.clear()
        self.control = ci.CollectionInstallControl()
        mods = [NexusCollectionMod(mod_id=m, file_id=f, mod_name=n, file_name=n,
                                   version=n.split()[-1])
                for n, m, f in self.new]
        snapshot = read_modlist(self.profile / "modlist.txt")
        diff = diff_collection(
            old_manifest=json.loads((self.profile / "collection.json").read_text()),
            new_mods=mods, staging_path=self.staging,
            installed_names_lower={e.name.lower() for e in snapshot if not e.is_separator},
            collection_slug=SLUG)
        plan = build_update_plan(diff, mods, snapshot, self.staging, SLUG)
        schema = {"marker": "revision 2", "mods": [
            {"name": n, "source": {"type": "nexus", "modId": m, "fileId": f},
             "patches": self.patches.get(n) or {}}
            for n, m, f in self.new] + self.manifest_extra}
        ci.run_collection_install(
            game=self.game, api=None, downloader=self, mods=mods,
            download_link_path="link", profile_dir=self.profile, old_profile_dir=None,
            collection_slug=SLUG, revision_number=2, collection_schema_cache=schema,
            update_context=plan, control=self.control,
            callbacks=ci.CollectionInstallCallbacks(
                on_log=self.logs.append,
                on_done=lambda *a: self.ended.append("done"),
                on_paused=lambda *a: self.ended.append("paused"),
                on_cancelled=lambda *a: self.ended.append("cancelled")))

    # -- what the profile looks like now
    def folders(self):
        return sorted(p.name for p in self.staging.iterdir())

    def text(self, rel):
        return (self.staging / rel).read_text()

    def names(self):
        return [e.name for e in read_modlist(self.profile / "modlist.txt")]

    def manifest(self):
        return json.loads((self.profile / "collection.json").read_text())["marker"]


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def test_a_finished_update_replaces_and_removes(world):
    world.update()
    assert world.ended == ["done"], world.logs
    assert world.control.update_complete is True
    assert world.folders() == ["Alpha 2.0", "Beta", "Delta", "Mine"]
    assert world.text("Beta/b.txt") == "beta 2"
    assert sorted(world.names()) == ["Alpha 2.0", "Beta", "Delta", "Mine"]
    assert world.manifest() == "revision 2"


def test_a_failed_download_keeps_the_old_version(world):
    world.fail = {11, 21}
    world.update()
    assert world.control.update_complete is False
    assert world.text("Alpha 1.0/a.esp") == "alpha 1"
    assert world.text("Beta/b.txt") == "beta 1"
    assert world.text("Delta/d.txt") == "delta"
    # Something is still to come, so the dropped mod stays too.
    assert (world.staging / "Gone").is_dir()
    assert set(world.names()) == {"Mine", "Alpha 1.0", "Beta", "Gone", "Delta"}
    assert world.manifest() == "revision 1"

    world.fail = set()
    world.update()
    assert sorted(world.asked) == [11, 21]              # only what was missing
    assert world.folders() == ["Alpha 2.0", "Beta", "Delta", "Mine"]
    assert world.manifest() == "revision 2"


def test_everything_failing_changes_nothing(world):
    world.fail = {11, 21, 41}
    write_modlist(world.profile / "modlist.txt", [
        ModEntry(name=n, enabled=n != "Mine", locked=False)
        for n in ("Mine", "Alpha 1.0", "Beta", "Gone")])
    before, order = world.folders(), read_modlist(world.profile / "modlist.txt")
    world.update()
    assert world.folders() == before
    assert read_modlist(world.profile / "modlist.txt") == order
    assert world.manifest() == "revision 1"


@pytest.mark.parametrize("cancel", [False, True])
def test_a_stopped_update_keeps_the_rest_and_can_be_run_again(world, cancel):
    world.stop_at = 11
    if cancel:
        real = world.download_file

        def stop(**kw):
            if kw["file_id"] == world.stop_at:
                world.control.cancel.set()
            return real(**kw)
        world.download_file = stop
    write_modlist(world.profile / "modlist.txt", [
        ModEntry(name=n, enabled=n != "Mine", locked=False)
        for n in ("Mine", "Alpha 1.0", "Beta", "Gone")])
    world.update()
    assert world.ended == ["cancelled" if cancel else "paused"]
    assert world.text("Alpha 1.0/a.esp") == "alpha 1"
    assert world.text("Beta/b.txt") in ("beta 1", "beta 2")
    assert (world.staging / "Gone").is_dir()
    assert world.manifest() == "revision 1"
    entries = {e.name: e.enabled for e in read_modlist(world.profile / "modlist.txt")}
    assert {"Mine", "Alpha 1.0", "Beta", "Gone"} <= set(entries)
    assert entries["Mine"] is False                     # the user's choice stays

    world.stop_at = None
    world.ended.clear()
    world.update()
    assert world.ended == ["done"]
    assert world.folders() == ["Alpha 2.0", "Beta", "Delta", "Mine"]
    assert world.manifest() == "revision 2"


def test_a_file_gone_from_nexus_does_not_hold_the_update_open(world, monkeypatch):
    world.fail = {11}
    monkeypatch.setattr(ci, "should_fallback_to_browser", lambda _r: True)
    monkeypatch.setattr(ci, "is_mod_removed", lambda *_a: True)
    world.update()
    assert world.control.update_complete is True
    assert world.folders() == ["Alpha 1.0", "Beta", "Delta", "Mine"]
    assert world.manifest() == "revision 2"


def test_two_files_of_one_page_go_only_when_both_new_ones_are_in(world):
    world.old_mod("Alpha HD 1.0", 1, 12, {"hd.txt": "hd 1"})
    world.write_list("Mine", "Alpha 1.0", "Alpha HD 1.0", "Beta", "Gone")
    world.new.append(("Alpha HD 2.0", 1, 13))
    world.files[13] = {"hd.txt": "hd 2"}
    world.fail = {13}
    world.update()
    assert world.text("Alpha HD 1.0/hd.txt") == "hd 1"
    world.fail = set()
    world.update()
    assert world.folders() == ["Alpha 2.0", "Alpha HD 2.0", "Beta", "Delta", "Mine"]


def test_the_root_half_goes_with_its_mod(world):
    root = world.staging / "Gone - Root"
    root.mkdir()
    (root / "meta.ini").write_text("[General]\nrootFolder=true\n")
    (root / "x.dll").write_text("x")
    world.write_list("Mine", "Alpha 1.0", "Beta", "Gone", "Gone - Root")
    world.fail = {41}
    world.update()
    assert root.is_dir()
    world.fail = set()
    world.update()
    assert world.folders() == ["Alpha 2.0", "Beta", "Delta", "Mine"]
    assert "Gone - Root" not in world.names()


def test_a_patched_mod_is_installed_again_but_never_lost(world):
    world.old_mod("Delta", 4, 41, {"d.txt": "patched"}, extra="fromCollectionPatched=true\n")
    world.write_list("Mine", "Alpha 1.0", "Beta", "Gone", "Delta")
    world.fail = {41}
    world.update()
    assert world.text("Delta/d.txt") == "patched"
    world.fail = set()
    world.update()
    assert world.text("Delta/d.txt") == "delta"


BUNDLED = "fromCollectionBundled=true\n"


def _with_bundles(world):
    world.old_mod("Tweaks", 0, 0, {"t.txt": "old"}, extra="installationfile=Tweaks\n" + BUNDLED)
    world.old_mod("Dropped", 0, 0, {"x.txt": "old"}, extra="installationfile=Dropped\n" + BUNDLED)
    world.write_list("Mine", "Tweaks", "Dropped", "Alpha 1.0", "Beta", "Gone")


@pytest.mark.parametrize("listed", [False, True])
def test_bundled_mods_come_from_the_new_archive(world, listed):
    _with_bundles(world)
    world.bundle({"Tweaks": {"t.txt": "new"}})
    if listed:
        world.manifest_extra = [{"name": "Tweaks", "source": {
            "type": "bundle", "fileExpression": "Tweaks"}}]
    world.update()
    assert world.text("Tweaks/t.txt") == "new"
    assert world.folders() == ["Alpha 2.0", "Beta", "Delta", "Mine", "Tweaks"]
    assert sorted(world.names()) == world.folders()


def test_bundled_mods_stay_when_the_archive_is_unreadable(world, monkeypatch):
    _with_bundles(world)
    world.bundle({"Tweaks": {"t.txt": "new"}})
    with monkeypatch.context() as m:
        m.setattr(ci, "_ensure_collection_archive_extracted", lambda *a, **k: None)
        world.update()
    assert world.text("Tweaks/t.txt") == "old"
    assert world.text("Dropped/x.txt") == "old"
    assert {"Tweaks", "Dropped"} <= set(world.names())
    _still_open_then_finishes(world)


def _still_open_then_finishes(world):
    assert world.ended == ["done"]
    assert world.control.update_complete is False
    assert world.manifest() == "revision 1"
    world.update()
    assert world.control.update_complete is True
    assert world.asked == []                            # the mods themselves were in
    assert world.text("Tweaks/t.txt") == "new"
    assert "Dropped" not in world.folders()
    assert "Gone" not in world.folders() and "Gone" not in world.names()
    assert world.manifest() == "revision 2"


@pytest.mark.parametrize("step", ["_place_bundled_folder", "_apply_collection_binary_patches",
                                  "_apply_collection_ini_tweaks"])
@pytest.mark.parametrize("error", [OSError("disk full"), MemoryError()])
def test_a_failed_bundled_step_keeps_the_update_open(world, monkeypatch, step, error):
    _with_bundles(world)
    world.bundle({"Tweaks": {"t.txt": "new"}})

    def boom(*_a, **_k):
        raise error
    with monkeypatch.context() as m:
        m.setattr(ci, step, boom)
        world.update()
    assert (world.staging / "Dropped").is_dir()
    assert (world.staging / "Gone").is_dir()            # dropped by the new revision
    assert "Gone" in world.names()
    _still_open_then_finishes(world)


@pytest.mark.parametrize("step", ["_apply_collection_binary_patches",
                                  "_apply_collection_ini_tweaks"])
def test_malformed_collection_data_does_not_hold_the_update_open(world, monkeypatch, step):
    def boom(*_a, **_k):
        raise ValueError("malformed")
    monkeypatch.setattr(ci, step, boom)
    world.update()
    assert world.control.update_complete is True
    assert "Gone" not in world.folders()


@pytest.mark.parametrize("meminfo, total", [
    ("MemTotal: 100 kB\nMemFree: 5 kB\nSwapTotal: 50 kB\n", 150 * 1024),
    ("nothing useful", 1 << 40), (None, 1 << 40)])
def test_total_memory_counts_swap(monkeypatch, meminfo, total):
    from Utils.collections import collection_patches as cp

    def read(*_a, **_k):
        if meminfo is None:
            raise OSError
        return meminfo
    monkeypatch.setattr(cp.Path, "read_text", read)
    assert cp._total_memory() == total


@pytest.mark.parametrize("problem", ["disk full", "low memory", "other version", "malformed",
                                     "corrupt data", "corrupt size", "cut short"])
def test_only_a_patch_worth_retrying_keeps_the_update_open(world, monkeypatch, problem):
    fails = problem in ("disk full", "low memory")
    import zlib

    from Utils.collections import collection_patches as cp
    bsdiff4 = pytest.importorskip("bsdiff4")
    world.bundle({})
    diff = world.tmp / "colarchive" / "patches" / "Delta" / "d.txt.diff"
    diff.parent.mkdir(parents=True)
    good = bsdiff4.diff(b"delta", b"delta patched")
    diff.write_bytes({
        "malformed": b"not a patch",
        "corrupt data": good[:32] + bytes(len(good) - 32),      # bz2: an OSError
        "corrupt size": good[:24] + b"\xff" * 6 + b"\x7f\x00" + good[32:],
        "cut short": good[:-20]}.get(problem, good))
    world.bundle({})
    crc = zlib.crc32(b"another version" if problem == "other version"
                     else b"delta") & 0xFFFFFFFF
    world.patches = {"Delta": {"d.txt": f"{crc:08X}"}}

    def boom(*_a, **_k):
        raise OSError("disk full")
    with monkeypatch.context() as m:
        if problem == "disk full":
            m.setattr(cp, "write_atomic", boom)
        elif problem == "low memory":
            def no_memory(*_a):
                raise MemoryError
            m.setattr(cp.bsdiff4, "patch", no_memory)
        world.update()
    if not fails:                                       # the same on every try
        assert world.control.update_complete is True
        assert world.text("Delta/d.txt") == "delta"
        return
    assert world.control.update_complete is False
    assert "Gone" in world.folders() and "Gone" in world.names()
    assert world.manifest() == "revision 1"
    world.update()
    assert world.control.update_complete is True
    assert world.text("Delta/d.txt") == "delta patched"
    assert "Gone" not in world.folders()


def test_a_pause_during_the_bundled_step_removes_nothing_yet(world, monkeypatch):
    _with_bundles(world)
    world.bundle({"Tweaks": {"t.txt": "new"}})
    real = ci._run_step3b

    def paused(*a, **k):
        world.control.pause.set()
        world.control.stop.set()
        return real(*a, **k)
    with monkeypatch.context() as m:
        m.setattr(ci, "_run_step3b", paused)
        world.update()
    assert world.ended == ["paused"]
    assert {"Gone", "Dropped"} <= set(world.folders()) & set(world.names())
    assert world.manifest() == "revision 1"
    world.ended.clear()
    world.update()
    assert world.ended == ["done"]
    assert not {"Gone", "Dropped"} & set(world.folders())
    assert world.manifest() == "revision 2"


def test_a_listed_bundled_mod_missing_from_the_archive_is_kept(world):
    _with_bundles(world)
    world.bundle({"my_tweaks": {"t.txt": "new"}})       # only the case differs
    world.manifest_extra = [
        {"name": n, "source": {"type": "bundle", "fileExpression": n}}
        for n in ("My_Tweaks", "Dropped")]
    world.update()
    assert world.control.missing_bundled == ["Dropped"]
    assert world.control.update_complete is False
    assert world.text("Dropped/x.txt") == "old" and "Dropped" in world.names()
    assert world.text("Gone/g.txt") == "gone" and "Gone" in world.names()
    assert world.manifest() == "revision 1"


def _bundle_entry(name, expr=None):
    return {"name": name, "source": {"type": "bundle", "fileExpression": expr or name}}


@pytest.mark.parametrize("shipped, listed", [
    # Titles that only differ in punctuation.
    ("Tweaks", [("Tweaks", "Tweaks"), ("Tweaks!", "Tweaks!")]),
    # One title, two files: the fallback to the title must not pass one off as both.
    ("Tweaks", [("Tweaks", "Tweaks"), ("Tweaks", "Tweaks HD")]),
    ("Tweaks", [("Tweaks", "Tweaks HD"), ("Tweaks", "Tweaks")]),
])
def test_one_folder_does_not_stand_in_for_two_bundled_mods(world, shipped, listed):
    other = next(expr for _n, expr in listed if expr != shipped)
    for name in ("Tweaks", other):
        world.old_mod(name, 0, 0, {"t.txt": f"old {name}"},
                      extra=f"installationfile={name}\n" + BUNDLED)
    world.write_list("Mine", "Tweaks", other, "Alpha 1.0", "Beta", "Gone")
    world.bundle({shipped: {"t.txt": "new"}})
    world.manifest_extra = [_bundle_entry(*e) for e in listed]
    world.update()
    assert world.text("Tweaks/t.txt") == "new"
    assert world.text(f"{other}/t.txt") == f"old {other}"
    assert len(world.control.missing_bundled) == 1
    assert world.control.update_complete is False
    assert world.manifest() == "revision 1"


@pytest.mark.parametrize("in_archive", ["Nice Title", "file-v1"])
@pytest.mark.parametrize("old_meta", [False, True])
def test_a_bundled_mod_is_installed_once_by_the_two_steps(world, in_archive, old_meta):
    """Its archive folder may carry the title instead of the manifest's name."""
    world.bundle({in_archive: {"t.txt": "new"}})
    world.manifest_extra = [_bundle_entry("Nice Title", "file-v1")]
    want = ["Alpha 2.0", "Beta", "Delta", "Mine", "Nice_Title"]
    world.update()
    assert world.folders() == want
    for again in ("update", "continue"):
        if old_meta:            # Mosaic used to record the manifest's name
            meta = world.staging / "Nice_Title" / "meta.ini"
            meta.write_text(meta.read_text().replace(
                f"installationfile = {in_archive}", "installationfile = file-v1"))
        if again == "continue":
            real = ci.run_collection_install
            with pytest.MonkeyPatch.context() as m:
                m.setattr(ci, "run_collection_install",
                          lambda **kw: real(**{**kw, "update_context": None}))
                world.update()
        else:
            world.update()
        assert world.folders() == want
        # (Continue puts the user's own mods under a separator.)
        assert sorted(n for n in world.names() if not n.endswith("_separator")) == want
        assert world.text("Nice_Title/t.txt") == "new"


def _old_bundle(world, folder, title, expr):
    world.old_mod(folder, 0, 0, {"t.txt": f"old {folder}"},
                  extra=f"modname={title}\ninstallationfile={expr}\n" + BUNDLED)
    world.write_list("Mine", *[p.name for p in world.staging.iterdir() if p.name != "Mine"])


def test_a_renamed_archive_folder_updates_the_mod_in_place(world):
    _old_bundle(world, "Tweaks", "Tweaks", "tweaks-v1")
    world.bundle({"tweaks-v2": {"t.txt": "new"}})
    world.manifest_extra = [_bundle_entry("Tweaks", "tweaks-v2")]
    world.update()
    assert world.control.update_complete is True
    assert world.text("Tweaks/t.txt") == "new"
    assert "Tweaks (2)" not in world.folders()


@pytest.mark.parametrize("new_expr", ["v1", "v2"])
@pytest.mark.parametrize("listed", [True, False])
@pytest.mark.parametrize("in_archive", [True, False])
def test_an_old_copy_the_profile_does_not_list_is_not_the_new_one(
        world, new_expr, listed, in_archive):
    """Another profile's, with a shared mods folder: not to be used or touched."""
    _old_bundle(world, "Tweaks", "Tweaks", "v1")
    world.write_list("Mine", "Alpha 1.0", "Beta", "Gone")
    world.bundle({new_expr if listed else "Tweaks": {"t.txt": "new"}} if in_archive else {})
    if listed:
        world.manifest_extra = [_bundle_entry("Tweaks", new_expr)]
    world.update()
    assert world.text("Tweaks/t.txt") == "old Tweaks"
    assert "Tweaks" not in world.names()
    assert world.control.missing_bundled == (["Tweaks"] if listed and not in_archive else [])
    if in_archive:
        assert world.text("Tweaks (2)/t.txt") == "new"
        assert "Tweaks (2)" in world.names()


def test_a_copy_left_by_a_run_that_crashed_is_used(world):
    world.bundle({"v2": {"t.txt": "new"}})
    world.manifest_extra = [_bundle_entry("Tweaks", "v2")]
    before = world.names()
    world.fail = {41}
    world.update()
    world.write_list(*before)                           # crashed before writing the list
    world.fail = set()
    world.update()
    assert world.control.update_complete is True
    assert [f for f in world.folders() if f.startswith("Tweaks")] == ["Tweaks"]
    assert "Tweaks" in world.names()


def test_two_old_mods_with_one_title_are_not_mixed_up(world):
    _old_bundle(world, "Tweaks", "Tweaks", "a-v1")
    _old_bundle(world, "Tweaks (2)", "Tweaks", "b-v1")
    world.bundle({"b-v2": {"t.txt": "new b"}})
    world.manifest_extra = [_bundle_entry("Tweaks", "b-v2")]
    world.fail = {41}                                   # keeps the update open
    world.update()
    assert world.text("Tweaks/t.txt") == "old Tweaks"
    assert world.text("Tweaks (2)/t.txt") == "old Tweaks (2)"
    assert world.text("Tweaks (3)/t.txt") == "new b"
    world.fail = set()
    world.update()                                      # complete: the old ones go
    assert world.control.update_complete is True
    assert [f for f in world.folders() if f.startswith("Tweaks")] == ["Tweaks (3)"]
    assert world.text("Tweaks (3)/t.txt") == "new b"


@pytest.mark.parametrize("old_expr, shipped, listed", [
    # The title is another mod's archive folder, and that mod failed to install.
    ("v1", "Tweaks", [("Tweaks", "v1"), ("Other", "Tweaks")]),
    ("v0", "Tweaks", [("Tweaks", "v1"), ("Other", "Tweaks")]),
    # Two mods share the title; which one the old copy was can't be told.
    ("v0", "v2", [("Tweaks", "v1"), ("Tweaks", "v2")]),
    # Only the cleaned-up name is the same.
    ("v0", "Tweaks!", [("Tweaks", "v1"), ("Tweaks!", "Tweaks!")]),
    ("v0", "Tweaks!", [("Tweaks", "v1")]),
])
@pytest.mark.parametrize("first_step_fails", [False, True])
def test_an_old_bundled_mod_without_a_replacement_is_never_overwritten(
        world, monkeypatch, old_expr, shipped, listed, first_step_fails):
    _old_bundle(world, "Tweaks", "Tweaks", old_expr)
    world.bundle({shipped: {"t.txt": "new"}})
    world.manifest_extra = [_bundle_entry(*e) for e in listed]
    if first_step_fails:
        real, calls = ci._place_bundled_folder, []

        def flaky(*a):
            calls.append(a)
            if len(calls) == 1:
                raise OSError("busy")
            real(*a)
        monkeypatch.setattr(ci, "_place_bundled_folder", flaky)
    world.update()
    assert world.text("Tweaks/t.txt") == "old Tweaks"
    assert "Tweaks" in world.names()


def test_an_unlisted_bundled_mod_does_not_replace_a_listed_missing_one(world):
    world.old_mod("Tweaks", 0, 0, {"t.txt": "old"}, extra="installationfile=Tweaks\n" + BUNDLED)
    world.write_list("Mine", "Tweaks", "Alpha 1.0", "Beta", "Gone")
    world.bundle({"Tweaks!": {"t.txt": "another mod"}})
    world.manifest_extra = [_bundle_entry("Tweaks")]
    world.update()
    assert world.text("Tweaks/t.txt") == "old"
    assert world.text("Tweaks (2)/t.txt") == "another mod"
    # A similar name is no proof that it is the listed mod.
    assert world.control.missing_bundled == ["Tweaks"]
    assert world.control.update_complete is False
    assert world.manifest() == "revision 1"


def test_one_archive_folder_counts_for_one_listed_mod(world):
    world.bundle({"Tweaks": {"t.txt": "new"}})          # found by title, for one of them
    world.manifest_extra = [_bundle_entry("Tweaks", "v1"), _bundle_entry("Tweaks", "v2")]
    world.update()
    assert world.control.missing_bundled == ["Tweaks"]
    assert world.control.update_complete is False


def test_a_mod_listed_twice_is_not_missing_when_its_copy_failed(world, monkeypatch):
    world.bundle({"Tweaks": {"t.txt": "new"}})
    world.manifest_extra = [_bundle_entry("Tweaks"), _bundle_entry("Tweaks")]

    def boom(*_a):
        raise OSError("disk full")
    with monkeypatch.context() as m:
        m.setattr(ci, "_place_bundled_folder", boom)
        world.update()
    assert world.control.missing_bundled == []
    assert world.control.update_complete is False
    world.update()
    assert world.control.update_complete is True


def test_an_unreadable_archive_in_the_first_step_keeps_the_update_open(world, monkeypatch):
    world.bundle({"Tweaks": {"t.txt": "new"}})
    world.manifest_extra = [_bundle_entry("Tweaks")]

    def boom(*_a, **_k):
        raise OSError("disk full")
    with monkeypatch.context() as m:
        m.setattr(ci, "_install_bundled_assets", boom)
        world.update()
    assert world.control.update_complete is False
    world.update()
    assert world.control.update_complete is True
    assert world.text("Tweaks/t.txt") == "new"


def test_two_bundled_mods_with_one_cleaned_name_both_install(world):
    world.bundle({"Tweaks": {"t.txt": "one"}, "Tweaks!": {"t.txt": "two"}})
    world.manifest_extra = [_bundle_entry("Tweaks"), _bundle_entry("Tweaks!"),
                            _bundle_entry("Tweaks")]    # and one listed twice
    world.update()
    assert world.control.missing_bundled == []
    assert world.control.update_complete is True
    assert (world.text("Tweaks/t.txt"), world.text("Tweaks (2)/t.txt")) == ("one", "two")
    assert {"Tweaks", "Tweaks (2)"} <= set(world.names())


def test_a_nexus_mod_does_not_stand_in_for_a_bundled_one(world):
    world.manifest_extra = [_bundle_entry("Delta")]     # Delta (page 4) is installed too
    world.update()
    assert world.control.missing_bundled == ["Delta"]


@pytest.mark.parametrize("listed", [True, False])
def test_bundled_mods_never_land_on_another_mod(world, listed):
    """*listed*: in the manifest (Step 2c), or only in the archive (Step 3b)."""
    # Not in this profile's modlist: a leftover, or another profile's.
    world.old_mod("Loose", 0, 0, {"l.txt": "not yours"}, slug="")
    # A bundled mod of another collection.
    world.old_mod("Shared", 0, 0, {"s.txt": "other"}, slug="other",
                  extra="installationfile=Shared\n" + BUNDLED)
    world.write_list("Mine", "Shared", "Alpha 1.0", "Beta", "Gone")
    names = ["Delta", "Mine", "Loose", "Shared", "Twin", "Twin!"]
    world.bundle({n: {"t.txt": f"bundled {n}"} for n in names})
    if listed:
        world.manifest_extra = [_bundle_entry(n) for n in names]
    for _run in range(2):                               # the second changes nothing
        world.update()
        assert world.control.update_complete is True
        assert world.text("Delta/d.txt") == "delta"     # from Nexus, in this same run
        assert world.text("Mine/m.esp") == "mine"
        assert world.text("Loose/l.txt") == "not yours"
        assert world.text("Shared/s.txt") == "other"
        for n in ("Delta", "Mine", "Loose", "Shared"):
            assert world.text(f"{n} (2)/t.txt") == f"bundled {n}"
        assert world.text("Twin/t.txt") == "bundled Twin"
        assert world.text("Twin (2)/t.txt") == "bundled Twin!"
        assert world.folders() == sorted(
            ["Alpha 2.0", "Beta", "Delta", "Mine", "Loose", "Shared", "Twin", "Twin (2)"]
            + [f"{n} (2)" for n in ("Delta", "Mine", "Loose", "Shared")])
        assert len(world.names()) == len(set(world.names())) == 11   # all but Loose


def test_a_failed_bundle_copy_puts_the_old_one_back(tmp_path, monkeypatch):
    src, dest = tmp_path / "src", tmp_path / "mods" / "Tweaks"
    src.mkdir()
    dest.mkdir(parents=True)
    (dest / "t.txt").write_text("old")

    def boom(_src, target):
        Path(target).mkdir()
        raise OSError("disk full")
    monkeypatch.setattr(ci._shutil, "copytree", boom)
    with pytest.raises(OSError, match="disk full"):
        ci._place_bundled_folder(src, dest, {"modname": "Tweaks"}, lambda _m: None)
    assert (dest / "t.txt").read_text() == "old"
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []


def test_a_bundled_mod_never_replaces_a_folder_made_meanwhile(tmp_path, monkeypatch):
    src, dest = tmp_path / "src", tmp_path / "mods" / "Tweaks"
    src.mkdir()
    dest.parent.mkdir()
    real = ci._shutil.copytree

    def copytree(*a, **k):
        real(*a, **k)
        dest.mkdir()
        (dest / "theirs.txt").write_text("theirs")
    monkeypatch.setattr(ci._shutil, "copytree", copytree)
    with pytest.raises(OSError, match="in the way"):
        ci._place_bundled_folder(src, dest, {"modname": "Tweaks"}, lambda _m: None)
    assert [p.name for p in dest.iterdir()] == ["theirs.txt"]
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []


def test_an_offsite_mod_the_user_must_fetch_keeps_its_old_copy(world):
    world.old_mod("ENB Pack", 0, 0, {"e.txt": "old"})
    world.old_mod("Old Offsite", 0, 0, {"o.txt": "old"})
    world.write_list("Mine", "Alpha 1.0", "Beta", "Gone", "ENB Pack", "Old Offsite")
    world.manifest_extra = [{"name": "ENB-Pack", "source": {
        "type": "browse", "url": "https://example.invalid/enb"}}]
    world.update()
    assert world.control.update_complete is True
    assert "ENB Pack" in world.folders() and "ENB Pack" in world.names()
    assert "Old Offsite" not in world.folders()


def test_without_the_new_manifest_nothing_is_touched(world, monkeypatch):
    before = world.folders()
    real = ci.run_collection_install

    def no_schema(**kw):
        kw.update(collection_schema_cache=None, download_link_path="")
        real(**kw)
    monkeypatch.setattr(ci, "run_collection_install", no_schema)
    with pytest.raises(RuntimeError, match="no mod was changed"):
        world.update()
    assert world.folders() == before and world.asked == []
    assert world.manifest() == "revision 1"


def test_plugins_stay_listed_after_a_partial_update(world):
    world.fail = {21}
    world.update()
    listed = {e.name: e.enabled for e in read_plugins(world.profile / "plugins.txt")}
    # a.esp moved from Alpha 1.0 to Alpha 2.0: still listed, still off.
    assert listed == {"m.esp": True, "a.esp": False}
    assert read_meta(world.staging / "Alpha 2.0" / "meta.ini").file_id == 11


def test_a_latin1_meta_still_belongs_to_the_collection(world):
    (world.staging / "Gone" / "meta.ini").write_bytes(
        f"[General]\ncomments=caf\xe9\nmodid=3\nfileid=30\nfromCollection={SLUG}\n".encode("latin-1"))
    world.update()
    assert "Gone" not in world.folders()
