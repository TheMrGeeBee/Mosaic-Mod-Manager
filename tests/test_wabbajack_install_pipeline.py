"""End-to-end tests for Utils.wabbajack.wabbajack_install against a fully
synthetic modlist: a real .wabbajack zip, real archives on disk, the real
VFS / directive engine / profile writing -- only the network is faked, by
swapping the downloader the dispatcher hands back."""
from __future__ import annotations

import json
import shutil
import threading
import zipfile

import pytest

from Utils.mods.modlist import read_modlist
from Utils.profile.profile_state import read_wabbajack_modlist_info
from Utils.wabbajack import wabbajack_install as wi
from Utils.wabbajack.downloaders.http_source import WabbajackDownloadResult
from Utils.wabbajack.wabbajack_directives import path_substitutions
from Utils.wabbajack.wabbajack_hash import hash_file
from Utils.wabbajack.wabbajack_manifest import parse_modlist


class FakeGame:
    def __init__(self, staging):
        self.staging = staging

    def set_active_profile_dir(self, path):
        self.profile = path

    def load_paths(self):
        pass

    def get_effective_mod_staging_path(self):
        return self.staging

    def get_mod_staging_path_for_profile(self, path):
        return self.staging


def _inline(to, data_id, kind="InlineFile", size=1):
    return {"$type": f"{kind}, Wabbajack.Lib", "To": to, "Hash": "", "Size": size,
            "SourceDataID": data_id}


def _from_archive(to, archive_hash, member, file_hash, size=1):
    return {"$type": "FromArchive, Wabbajack.Lib", "To": to, "Hash": file_hash, "Size": size,
            "ArchiveHashPath": [archive_hash, member]}


def _build(tmp_path, *, archive_state="HttpDownloader", extra=None):
    """A source archive on 'the internet' plus a .wabbajack referencing it."""
    src = tmp_path / "internet" / "ModA.zip"
    src.parent.mkdir()
    with zipfile.ZipFile(src, "w") as zf:
        zf.writestr("plugin.esp", b"ESP BYTES")
        zf.writestr("textures/a.dds", b"DDS BYTES")
    a_hash = hash_file(src)

    from Utils.wabbajack.wabbajack_hash import hash_bytes
    inline = {
        "cfg": b'{"setting": 1}',
        "mo2-modlist": b"+ModB\n+ModA\n*DLC: Dawnguard\n+NotBuilt\n+ModC\n+DLC\n",
        "plugins": b"*ModA.esp\n",
        "loadorder": b"Skyrim.esm\nModA.esp\n",
        "ini": b"sPath={--||GAME_PATH_MAGIC_BACK||--}\\Data\n",
        "mo2ini": b"[General]\n",
        "other": b"*Other.esp\n",
    }
    modlist = {
        "Name": "Test List", "Author": "Curator", "Version": "1.2", "GameType": "SkyrimSpecialEdition",
        "Archives": [{"Hash": a_hash, "Name": "ModA.zip", "Size": src.stat().st_size,
                      "State": {"$type": f"{archive_state}, Wabbajack.Lib",
                                "Url": "https://example.com/ModA.zip"}}],
        "Directives": [
            *(extra(a_hash) if extra else []),
            _from_archive("mods\\ModA\\ModA.esp", a_hash, "plugin.esp", hash_bytes(b"ESP BYTES"), size=9),
            _from_archive("mods\\ModA\\textures\\a.dds", a_hash, "textures/a.dds",
                          hash_bytes(b"DDS BYTES"), size=9),
            _inline("mods\\ModB\\config.json", "cfg", size=14),
            _inline("profiles\\Main\\modlist.txt", "mo2-modlist"),
            _inline("profiles\\Main\\plugins.txt", "plugins"),
            _inline("profiles\\Main\\loadorder.txt", "loadorder"),
            _inline("profiles\\Main\\Skyrim.ini", "ini", kind="RemappedInlineFile"),
            _inline("ModOrganizer.ini", "mo2ini"),
            _inline("profiles\\Other\\plugins.txt", "other"),
        ],
    }
    wj = tmp_path / "list.wabbajack"
    with zipfile.ZipFile(wj, "w") as zf:
        zf.writestr("modlist", json.dumps(modlist))
        for k, v in inline.items():
            zf.writestr(k, v)
    return wj, parse_modlist(modlist), src


def _fake_http(src, calls=None):
    def download(state, dest, *, progress_cb=None, cancel=None):
        if calls is not None:
            calls.append(state.url)
        shutil.copyfile(src, dest)
        return WabbajackDownloadResult(success=True, file_path=dest)
    return download


def _run(tmp_path, wj, modlist, monkeypatch, *, downloader, callbacks=None, control=None,
         resume=False, reuse_sources=()):
    monkeypatch.setattr(wi, "resolve_downloader", lambda state: downloader)
    rebuilt = []
    monkeypatch.setattr(wi, "_rebuild_index", lambda game, profile_dir, log: rebuilt.append(1))
    staging = tmp_path / "staging" / "mods"
    profile = tmp_path / "staging" / "profiles" / "Test"
    profile.mkdir(parents=True, exist_ok=True)
    report = wi.run_wabbajack_install(
        wabbajack_path=wj, modlist=modlist, game=FakeGame(staging), profile_dir=profile,
        download_dir=tmp_path / "downloads",
        substitutions=path_substitutions(game_path="Z:\\Games\\Skyrim"),
        callbacks=callbacks, control=control, resume=resume, reuse_sources=reuse_sources)
    return report, staging, profile, rebuilt


# ---------------------------------------------------------------------------
# classify_directives
# ---------------------------------------------------------------------------

def test_classify_normalises_separators_and_picks_profile_with_modlist(tmp_path):
    _, modlist, _ = _build(tmp_path)
    plan = wi.classify_directives(modlist)
    assert sorted(d.to for d in plan.mod_directives) == [
        "ModA/ModA.esp", "ModA/textures/a.dds", "ModB/config.json"]
    assert plan.profile_names == ["Main"]
    # The profile segment is kept, so one run can build several profiles.
    assert sorted(d.to for d in plan.profile_directives) == [
        "Main/Skyrim.ini", "Main/loadorder.txt", "Main/modlist.txt", "Main/plugins.txt"]
    assert sorted(plan.unplaced) == ["ModOrganizer.ini", "profiles/Other/plugins.txt"]
    assert len(plan.archive_hashes()) == 1


# ---------------------------------------------------------------------------
# full install
# ---------------------------------------------------------------------------

def test_full_install_builds_mods_profile_and_provenance(tmp_path, monkeypatch):
    wj, modlist, src = _build(tmp_path)
    report, staging, profile, rebuilt = _run(
        tmp_path, wj, modlist, monkeypatch, downloader=_fake_http(src))

    assert report.ok, (report.failed_archives, report.failed_directives)
    assert report.installed_mods == ["ModA", "ModB"]
    assert (staging / "ModA" / "ModA.esp").read_bytes() == b"ESP BYTES"
    assert (staging / "ModA" / "textures" / "a.dds").read_bytes() == b"DDS BYTES"
    assert (staging / "ModB" / "config.json").read_bytes() == b'{"setting": 1}'

    # Curator's order kept; unmanaged DLC and never-built mods dropped.
    assert [e.name for e in read_modlist(profile / "modlist.txt")] == ["ModB", "ModA"]
    assert (profile / "plugins.txt").read_bytes() == b"*ModA.esp\n"
    assert (profile / "loadorder.txt").read_bytes() == b"Skyrim.esm\nModA.esp\n"

    # Other profile files are kept aside (with paths substituted), not applied.
    held = profile / wi.PROFILE_FILES_DIR / "Skyrim.ini"
    assert held.read_bytes() == b"sPath=Z:\\Games\\Skyrim\\Data\n"
    assert report.held_profile_files == ["Skyrim.ini"]
    assert sorted(report.unplaced_files) == ["ModOrganizer.ini", "profiles/Other/plugins.txt"]

    assert "modlist = Test List" in (staging / "ModA" / "meta.ini").read_text()
    assert read_wabbajack_modlist_info(profile)["name"] == "Test List"
    assert not (profile / ".wabbajack_work").exists()
    assert rebuilt == [1]


def test_cached_archive_is_reused_without_downloading(tmp_path, monkeypatch):
    wj, modlist, src = _build(tmp_path)
    (tmp_path / "downloads").mkdir()
    shutil.copyfile(src, tmp_path / "downloads" / "ModA.zip")
    calls = []
    report, *_ = _run(tmp_path, wj, modlist, monkeypatch, downloader=_fake_http(src, calls))
    assert report.ok
    assert calls == []


def test_resume_keeps_built_files_and_fetches_only_what_is_missing(tmp_path, monkeypatch):
    wj, modlist, src = _build(tmp_path)
    _run(tmp_path, wj, modlist, monkeypatch, downloader=_fake_http(src))
    shutil.rmtree(tmp_path / "downloads")

    def needed(callbacks_log):
        return wi.WabbajackInstallCallbacks(
            on_archives_needed=lambda n, b: callbacks_log.append((n, b)))

    # Nothing missing: no download, no archive needed, mods still reported.
    calls, seen = [], []
    report, staging, profile, _ = _run(
        tmp_path, wj, modlist, monkeypatch, downloader=_fake_http(src, calls),
        callbacks=needed(seen), resume=True)
    assert report.ok and calls == [] and seen == [(0, 0)]
    assert report.installed_mods == ["ModA", "ModB"]

    # One file lost (and one truncated): only the archive behind it is fetched.
    (staging / "ModA" / "ModA.esp").unlink()
    (staging / "ModA" / "textures" / "a.dds").write_bytes(b"DD")
    calls, seen = [], []
    report, staging, profile, _ = _run(
        tmp_path, wj, modlist, monkeypatch, downloader=_fake_http(src, calls),
        callbacks=needed(seen), resume=True)
    assert report.ok and len(calls) == 1 and seen[0][0] == 1
    assert (staging / "ModA" / "ModA.esp").read_bytes() == b"ESP BYTES"
    assert (staging / "ModA" / "textures" / "a.dds").read_bytes() == b"DDS BYTES"


@pytest.mark.parametrize("from_backup", [False, True])
def test_resume_copies_matching_files_from_old_mods(tmp_path, monkeypatch, from_backup):
    wj, modlist, src = _build(tmp_path)
    staging = tmp_path / "staging" / "mods"
    backup = tmp_path / "backup"
    old = (backup if from_backup else staging) / "Old Mod"
    old.mkdir(parents=True)
    plugin = old / "moda.ESP"
    texture = old / "renamed.dds"
    plugin.write_bytes(b"ESP BYTES")
    texture.write_bytes(b"DDS BYTES")
    # A same-name mismatch must not hide a matching file under another name.
    (old / "a.dds").write_bytes(b"OLD BYTES")
    calls, log = [], []
    report, *_ = _run(
        tmp_path, wj, modlist, monkeypatch, downloader=_fake_http(src, calls),
        callbacks=wi.WabbajackInstallCallbacks(on_log=log.append),
        resume=True, reuse_sources=(backup,) if from_backup else ())

    assert report.ok and report.installed_mods == ["ModA", "ModB"]
    assert calls == []
    assert (staging / "ModA" / "ModA.esp").read_bytes() == plugin.read_bytes() == b"ESP BYTES"
    assert (staging / "ModA" / "textures" / "a.dds").read_bytes() == texture.read_bytes() == b"DDS BYTES"
    assert "Wabbajack: reused 2 local file(s), saving 1 archive(s)" in log
    assert not list(old.glob(".mosaic_hashes.json"))


def test_resume_estimates_reuse_but_downloads_on_hash_mismatch(tmp_path, monkeypatch):
    wj, modlist, src = _build(tmp_path)
    staging = tmp_path / "staging" / "mods"
    old = staging / "Old Mod"
    old.mkdir(parents=True)
    plugin = old / "moda.ESP"
    plugin.write_bytes(b"OLD BYTES")
    game = FakeGame(staging)
    targets = {"Main": tmp_path / "profile"}
    expected = {modlist.archives[0].hash}
    assert wi.resume_archives_used(modlist, game, wj, targets) == expected

    (old / "A.DDS").write_bytes(b"DDS BYTES")
    assert wi.resume_archives_used(modlist, game, wj, targets) == set()
    assert wi.archives_used(modlist, game) == expected

    calls = []
    report, *_ = _run(tmp_path, wj, modlist, monkeypatch, downloader=_fake_http(src, calls),
                      resume=True)
    assert report.ok and len(calls) == 1
    assert plugin.read_bytes() == b"OLD BYTES"
    assert (staging / "ModA" / "ModA.esp").read_bytes() == b"ESP BYTES"


def test_hash_mismatch_falls_back_to_manual_download(tmp_path, monkeypatch):
    wj, modlist, src = _build(tmp_path)

    def corrupt(state, dest, **kw):
        dest.write_bytes(b"truncated")
        return WabbajackDownloadResult(success=True, file_path=dest)

    asked = []

    def manual(archive, why):
        asked.append((archive.name, why))
        return src  # the user picks the real file

    report, staging, *_ = _run(
        tmp_path, wj, modlist, monkeypatch, downloader=corrupt,
        callbacks=wi.WabbajackInstallCallbacks(request_manual_download=manual))
    assert asked == [("ModA.zip", "downloaded file doesn't match the modlist's hash")]
    assert report.ok
    assert (staging / "ModA" / "ModA.esp").is_file()


def test_unavailable_archive_fails_its_files_but_not_the_rest(tmp_path, monkeypatch):
    wj, modlist, _ = _build(tmp_path)
    report, staging, profile, _ = _run(
        tmp_path, wj, modlist, monkeypatch,
        downloader=lambda state, dest, **kw: WabbajackDownloadResult(success=False, error="404"),
        callbacks=wi.WabbajackInstallCallbacks(request_manual_download=lambda a, why: None))
    assert not report.ok
    assert report.failed_archives == [("ModA.zip", "404")]
    assert {to for to, _ in report.failed_directives} == {"ModA/ModA.esp", "ModA/textures/a.dds"}
    assert report.installed_mods == ["ModB"]
    assert [e.name for e in read_modlist(profile / "modlist.txt")] == ["ModB"]


def test_loverslab_login_requested_then_retried(tmp_path, monkeypatch):
    wj, modlist, src = _build(tmp_path, archive_state="LoversLabDownloader")
    attempts = []

    def needs_login_first(state, dest, **kw):
        attempts.append(1)
        if len(attempts) == 1:
            return WabbajackDownloadResult(success=False, error="log in", needs_auth=True)
        shutil.copyfile(src, dest)
        return WabbajackDownloadResult(success=True, file_path=dest)

    logins = []
    report, *_ = _run(
        tmp_path, wj, modlist, monkeypatch, downloader=needs_login_first,
        callbacks=wi.WabbajackInstallCallbacks(
            request_loverslab_login=lambda: logins.append(1) or True))
    assert report.ok
    assert logins == [1]
    assert len(attempts) == 2


def test_cancel_before_start_returns_cancelled(tmp_path, monkeypatch):
    wj, modlist, src = _build(tmp_path)
    control = wi.WabbajackInstallControl(cancel=threading.Event())
    control.cancel.set()
    report, staging, *_ = _run(
        tmp_path, wj, modlist, monkeypatch, downloader=_fake_http(src), control=control)
    assert report.cancelled
    assert not (staging / "ModA").exists()


def test_install_rebuilds_bsa_from_temp_files(tmp_path, monkeypatch):
    """CreateBSA listed *before* its inputs still runs after them; the
    rebuilt archive's hash differs from the curator's (different
    compressor), which is logged, not a failure."""
    from Utils.archives.bsa_extract import extract_bsa
    from Utils.wabbajack.wabbajack_hash import hash_bytes

    def extra(a_hash):
        return [
            {"$type": "CreateBSA, Wabbajack.Lib", "To": "mods\\ModC\\ModC.bsa",
             "Hash": "curator-archive-hash==", "Size": 1, "TempID": "abc123",
             "State": {"$type": "BSAState, Compression.BSA", "Magic": "BSA\u0000",
                       "Version": 105, "ArchiveFlags": 0x7, "FileFlags": 0x3},
             "FileStates": [
                 {"$type": "BSAFileState, Compression.BSA", "Path": "meshes\\x.nif",
                  "Index": 0, "FlipCompression": False},
                 {"$type": "BSAFileState, Compression.BSA", "Path": "textures\\y.dds",
                  "Index": 1, "FlipCompression": True}]},
            _from_archive("TEMP_BSA_FILES\\abc123\\meshes\\x.nif", a_hash, "plugin.esp",
                          hash_bytes(b"ESP BYTES")),
            _from_archive("TEMP_BSA_FILES\\abc123\\textures\\y.dds", a_hash,
                          "textures/a.dds", hash_bytes(b"DDS BYTES")),
        ]

    wj, modlist, src = _build(tmp_path, extra=extra)
    logs = []
    report, staging, profile, _ = _run(
        tmp_path, wj, modlist, monkeypatch, downloader=_fake_http(src),
        callbacks=wi.WabbajackInstallCallbacks(on_log=logs.append))

    assert report.ok, (report.failed_archives, report.failed_directives)
    assert report.installed_mods == ["ModA", "ModB", "ModC"]
    assert not any("TEMP_BSA_FILES" in u for u in report.unplaced_files)
    extract_bsa(staging / "ModC" / "ModC.bsa", tmp_path / "out")
    assert (tmp_path / "out" / "meshes" / "x.nif").read_bytes() == b"ESP BYTES"
    assert (tmp_path / "out" / "textures" / "y.dds").read_bytes() == b"DDS BYTES"
    assert any("isn't byte-identical" in line for line in logs)
    assert not (profile / ".wabbajack_work").exists()


# ---------------------------------------------------------------------------
# Real-modlist shapes (Horizon 1.4.4 profiles; A Dragonborn's Fate game files)
# ---------------------------------------------------------------------------

def _horizon_like():
    def inline(to, data_id="x"):
        return {"$type": "InlineFile, Wabbajack.Lib", "To": to, "SourceDataID": data_id}
    return parse_modlist({"GameType": "Fallout4", "Directives": [
        inline("profiles\\Horizon - GOG\\modlist.txt"),
        inline("profiles\\Horizon - GOG\\plugins.txt"),
        inline("profiles\\Horizon - Steam\\modlist.txt"),
        inline("profiles\\Horizon - Steam\\plugins.txt"),
        inline("profiles\\Horizon - Steam\\loadorder.txt"),
        inline("profiles\\Horizon - Steam\\loadorder.txt.2025_12_17_21_16_42"),
        inline("mods\\Horizon\\Horizon.esp"),
        inline("ModOrganizer.exe"),
        inline("dlls\\qt.dll"),
    ]})


def test_profile_choices_lists_every_profile_with_a_modlist():
    assert wi.profile_choices(_horizon_like()) == ["Horizon - GOG", "Horizon - Steam"]


def test_classify_refuses_to_guess_between_profiles():
    import pytest
    with pytest.raises(wi.ProfileChoiceRequired):
        wi.classify_directives(_horizon_like())
    with pytest.raises(ValueError):
        wi.classify_directives(_horizon_like(), "Horizon - Epic")


def test_classify_uses_only_the_chosen_profile_and_skips_backups():
    plan = wi.classify_directives(_horizon_like(), "Horizon - Steam")
    assert plan.profile_names == ["Horizon - Steam"]
    assert sorted(d.to for d in plan.profile_directives) == [
        "Horizon - Steam/loadorder.txt", "Horizon - Steam/modlist.txt",
        "Horizon - Steam/plugins.txt"]
    assert sorted(plan.unplaced) == [
        "ModOrganizer.exe", "dlls/qt.dll",
        "profiles/Horizon - GOG/modlist.txt", "profiles/Horizon - GOG/plugins.txt",
        "profiles/Horizon - Steam/loadorder.txt.2025_12_17_21_16_42"]


@pytest.mark.parametrize("root_deployed", [False, True])
def test_install_takes_an_original_game_file_in_place(tmp_path, monkeypatch, root_deployed):
    from Utils.wabbajack.wabbajack_hash import hash_bytes
    game_root = tmp_path / "game"
    (game_root / "data").mkdir(parents=True)
    master = game_root / "data" / "dawnguard.esm"
    master.write_bytes(b"DAWNGUARD MASTER")
    m_hash = hash_bytes(b"DAWNGUARD MASTER")

    def extra(_a_hash):
        return [{"$type": "FromArchive, Wabbajack.Lib", "To": "mods\\DLC\\Dawnguard.esm",
                 "Hash": m_hash, "Size": 16, "ArchiveHashPath": [m_hash]}]

    wj, modlist, src = _build(tmp_path, extra=extra)
    modlist.archives.append(parse_modlist({"Archives": [{
        "Hash": m_hash, "Name": "Data_Dawnguard.esm", "Size": 16,
        "State": {"$type": "GameFileSourceDownloader, Wabbajack.Lib",
                  "Game": "SkyrimSpecialEdition", "GameFile": "Data\\Dawnguard.esm",
                  "GameVersion": "1.6.1170.0", "Hash": m_hash}}]}).archives[0])

    class GameWithRoot(FakeGame):
        def get_game_path(self):
            return game_root

        def get_profile_root(self):
            return staging.parent

    monkeypatch.setattr(wi, "resolve_downloader", lambda state: _fake_http(src))
    monkeypatch.setattr(wi, "_rebuild_index", lambda *a: None)
    staging = tmp_path / "staging" / "mods"
    profile = tmp_path / "staging" / "profiles" / "T"
    profile.mkdir(parents=True)
    if root_deployed:
        deployed = profile.with_name("Deployed")
        original = deployed / "Root_Backup" / "data" / "dawnguard.esm"
        original.parent.mkdir(parents=True)
        master.rename(original)
        replacement = tmp_path / "modded.esm"
        replacement.write_bytes(b"ROOT MOD")
        master.symlink_to(replacement)
        (deployed / "root_folder_deployed.txt").write_text("data/dawnguard.esm\n")
    else:
        original = master
    report = wi.run_wabbajack_install(
        wabbajack_path=wj, modlist=modlist, game=GameWithRoot(staging), profile_dir=profile,
        download_dir=tmp_path / "downloads")

    assert report.ok, (report.failed_archives, report.failed_directives)
    assert (staging / "DLC" / "Dawnguard.esm").read_bytes() == b"DAWNGUARD MASTER"
    assert original.read_bytes() == b"DAWNGUARD MASTER"
    assert not (tmp_path / "downloads" / "Data_Dawnguard.esm").exists()  # never copied there


def test_classify_never_places_paths_that_leave_their_folder():
    def inline(to):
        return {"$type": "InlineFile, Wabbajack.Lib", "To": to, "SourceDataID": "x"}
    plan = wi.classify_directives(parse_modlist({"Directives": [
        inline("mods\\\\Doubled\\\\file.esp"),   # empty parts are dropped, not absolute
        inline("mods\\..\\..\\escape.txt"),
        inline("mods\\A\\..\\..\\..\\escape.txt"),
        inline("profiles\\P\\..\\..\\x.txt"),
    ]}))
    assert [d.to for d in plan.mod_directives] == ["Doubled/file.esp"]
    assert len(plan.unplaced) == 3 and all(".." in u for u in plan.unplaced)


def test_apply_directive_refuses_to_write_outside_dest_root(tmp_path):
    from Utils.wabbajack import wabbajack_manifest as wm
    from Utils.wabbajack.wabbajack_directives import apply_directive
    from Utils.wabbajack.wabbajack_vfs import ArchiveIndex
    wj = tmp_path / "x.wabbajack"
    with zipfile.ZipFile(wj, "w") as zf:
        zf.writestr("modlist", "{}")
        zf.writestr("d1", b"payload")
    for to in ("../escape.txt", "/abs/escape.txt"):
        result = apply_directive(
            wm.InlineFileDirective(to=to, source_data_id="d1"), dest_root=tmp_path / "root",
            wabbajack_path=wj, archive_index=ArchiveIndex(tmp_path / "s"))
        assert not result.success and "outside" in result.error
    assert not (tmp_path / "escape.txt").exists()


def test_download_name_strips_directories():
    from Utils.wabbajack.wabbajack_manifest import Archive
    assert wi._download_name(Archive(name="..\\..\\evil.7z", hash="h")) == "evil.7z"
    assert wi._download_name(Archive(name="../../etc/x.7z", hash="h")) == "x.7z"
    assert wi._download_name(Archive(name="..", hash="ab/c=")) == "ab_c="
    assert wi._download_name(Archive(name="Mod 1.0.7z", hash="h")) == "Mod 1.0.7z"


def _horizon_two_store_list(tmp_path):
    """Horizon 1.4.4's real shape: GOG and Steam profiles, each listing a
    store-specific Unofficial Patch build the other doesn't, both shipping
    the same plugin. The GOG build comes from its own archive, so skipping
    it must also skip that download; the Steam profile's CC patch is packed
    into a BSA from TEMP_BSA_FILES, the GOG one's BSA too."""
    from Utils.wabbajack.wabbajack_hash import hash_bytes
    gog_zip = tmp_path / "internet" / "UFO4P-GOG.zip"
    gog_zip.parent.mkdir(parents=True)
    with zipfile.ZipFile(gog_zip, "w") as zf:
        zf.writestr("Unofficial Fallout 4 Patch.esp", b"GOG ESP")
    g_hash = hash_file(gog_zip)

    def inline(to, data_id):
        return {"$type": "InlineFile, Wabbajack.Lib", "To": to, "SourceDataID": data_id}

    def bsa(to, temp_id):
        return {"$type": "CreateBSA, Wabbajack.Lib", "To": to, "TempID": temp_id,
                "State": {"$type": "BSAState, Compression.BSA", "Version": 104,
                          "ArchiveFlags": 3, "FileFlags": 0},
                "FileStates": [{"Path": "meshes\\\\a.nif", "Index": 0}]}

    payload = {
        "steam-mods": b"+Horizon\n+Unofficial Fallout 4 Patch\n+Horizon NextGen CC Patch\n",
        "gog-mods": b"+Horizon\n+Unofficial Fallout 4 Patch - GOG\n"
                    b"+Graygarden CTD Fix - Unofficial UFO4P Patch\n",
        "steam-plugins": b"*unofficial fallout 4 patch.esp\n*Z_Horizon_Patch_CC_NextGen.esp\n",
        "gog-plugins": b"*Unofficial Fallout 4 Patch.esp\n",
        "esp": b"ESP", "nif": b"NIF",
    }
    modlist = {
        "Name": "Horizon", "GameType": "Fallout4",
        "Archives": [{"Hash": g_hash, "Name": "UFO4P-GOG.zip", "Size": gog_zip.stat().st_size,
                      "State": {"$type": "HttpDownloader, Wabbajack.Lib", "Url": "https://x/gog"}}],
        "Directives": [
            inline("profiles\\Horizon - Steam\\modlist.txt", "steam-mods"),
            inline("profiles\\Horizon - Steam\\plugins.txt", "steam-plugins"),
            inline("profiles\\Horizon - GOG\\modlist.txt", "gog-mods"),
            inline("profiles\\Horizon - GOG\\plugins.txt", "gog-plugins"),
            inline("mods\\Horizon\\Horizon.esp", "esp"),
            inline("mods\\Unofficial Fallout 4 Patch\\Unofficial Fallout 4 Patch.esp", "esp"),
            {"$type": "FromArchive, Wabbajack.Lib",
             "To": "mods\\Unofficial Fallout 4 Patch - GOG\\Unofficial Fallout 4 Patch.esp",
             "Hash": hash_bytes(b"GOG ESP"), "ArchiveHashPath": [g_hash, "Unofficial Fallout 4 Patch.esp"]},
            inline("mods\\Graygarden CTD Fix - Unofficial UFO4P Patch\\fix.esp", "esp"),
            bsa("mods\\Horizon NextGen CC Patch\\CC - Main.ba2".replace("ba2", "bsa"), "steam-cc"),
            inline("TEMP_BSA_FILES\\steam-cc\\meshes\\a.nif", "nif"),
            bsa("mods\\Unofficial Fallout 4 Patch - GOG\\GOG - Main.bsa", "gog-bsa"),
            inline("TEMP_BSA_FILES\\gog-bsa\\meshes\\a.nif", "nif"),
        ],
    }
    wj = tmp_path / "Horizon.wabbajack"
    with zipfile.ZipFile(wj, "w") as zf:
        zf.writestr("modlist", json.dumps(modlist))
        for k, v in payload.items():
            zf.writestr(k, v)
    return wj, parse_modlist(modlist), gog_zip


def _install_horizon(tmp_path, monkeypatch, profile):
    wj, modlist, gog_zip = _horizon_two_store_list(tmp_path)
    fetched = []
    monkeypatch.setattr(wi, "resolve_downloader", lambda state: _fake_http(gog_zip, fetched))
    monkeypatch.setattr(wi, "_rebuild_index", lambda *a: None)
    staging = tmp_path / "staging" / "mods"
    profile_dir = tmp_path / "staging" / "profiles" / "H"
    profile_dir.mkdir(parents=True)
    report = wi.run_wabbajack_install(
        wabbajack_path=wj, modlist=modlist, game=FakeGame(staging), profile_dir=profile_dir,
        download_dir=tmp_path / "downloads", profile_name=profile)
    return report, staging, profile_dir, fetched


def test_steam_profile_skips_gog_only_mods_and_their_downloads(tmp_path, monkeypatch):
    report, staging, profile_dir, fetched = _install_horizon(tmp_path, monkeypatch,
                                                             "Horizon - Steam")
    assert report.ok, (report.failed_archives, report.failed_directives)
    assert report.installed_mods == ["Horizon", "Horizon NextGen CC Patch",
                                     "Unofficial Fallout 4 Patch"]
    assert report.skipped_mods == ["Graygarden CTD Fix - Unofficial UFO4P Patch",
                                   "Unofficial Fallout 4 Patch - GOG"]
    assert fetched == []  # the GOG-only archive is never downloaded
    assert not (staging / "Unofficial Fallout 4 Patch - GOG").exists()
    assert [(e.name, e.enabled) for e in read_modlist(profile_dir / "modlist.txt")] == [
        ("Horizon", True), ("Unofficial Fallout 4 Patch", True),
        ("Horizon NextGen CC Patch", True)]
    assert (staging / "Horizon NextGen CC Patch" / "CC - Main.bsa").is_file()


def test_gog_profile_skips_steam_only_mods(tmp_path, monkeypatch):
    report, staging, profile_dir, fetched = _install_horizon(tmp_path, monkeypatch,
                                                             "Horizon - GOG")
    assert report.ok, (report.failed_archives, report.failed_directives)
    assert report.skipped_mods == ["Horizon NextGen CC Patch", "Unofficial Fallout 4 Patch"]
    assert fetched == ["https://x/gog"]
    names = [e.name for e in read_modlist(profile_dir / "modlist.txt")]
    assert names == ["Horizon", "Unofficial Fallout 4 Patch - GOG",
                     "Graygarden CTD Fix - Unofficial UFO4P Patch"]
    assert (staging / "Unofficial Fallout 4 Patch - GOG" / "GOG - Main.bsa").is_file()
    assert not (staging / "Horizon NextGen CC Patch").exists()


def test_limit_to_profile_mods_matches_case_insensitively():
    plan = wi.classify_directives(parse_modlist({"Directives": [
        {"$type": "InlineFile, Wabbajack.Lib", "To": "mods\\SkyUI\\a.esp", "SourceDataID": "x"},
        {"$type": "InlineFile, Wabbajack.Lib", "To": "mods\\Other\\b.esp", "SourceDataID": "x"},
    ]}))
    assert wi.limit_to_profile_mods(plan, {"skyui"}) == ["Other"]
    assert [d.to for d in plan.mod_directives] == ["SkyUI/a.esp"]


def test_separator_folders_are_not_reported_as_skipped_mods():
    def inline(to):
        return {"$type": "InlineFile, Wabbajack.Lib", "To": to, "SourceDataID": "x"}
    plan = wi.classify_directives(parse_modlist({"Directives": [
        inline("mods\\Horizon\\a.esp"),
        inline("mods\\Unofficial Fallout 4 Patch - GOG\\b.esp"),
        inline("mods\\Gameplay_separator\\meta.ini"),
        inline("mods\\UI_SEPARATOR\\meta.ini"),
    ]}))
    assert wi.limit_to_profile_mods(plan, {"Horizon"}) == ["Unofficial Fallout 4 Patch - GOG"]
    assert [d.to for d in plan.mod_directives] == ["Horizon/a.esp"]


# ---------------------------------------------------------------------------
# Shapes from the first real install (Horizon 1.4.4, 2026-10-07)
# ---------------------------------------------------------------------------

def _install_real_shapes(tmp_path, monkeypatch):
    """F4SE as Horizon ships it: a 7z whose members sit under
    ``f4se_0_06_23/`` (forward slashes in the archive, backslashes in the
    modlist), installed through Root Builder (``Root/`` + ``Scripts/``); a
    Root-only launcher mod; a Better Console-style Octodiff patch from an
    empty source file; and a profile modlist.txt whose recorded hash is
    stale, as Wabbajack ships it."""
    import hashlib
    import io
    import struct

    import py7zr

    from Utils.wabbajack.wabbajack_hash import hash_bytes

    loader, dll, pex, mem = b"LOADER EXE", b"F4SE DLL", b"PEX", b"MEM DATA " * 50
    f4se = tmp_path / "internet" / "F4SE.7z"
    f4se.parent.mkdir()
    with py7zr.SevenZipFile(f4se, "w") as arc:
        for name, data in {"f4se_0_06_23/f4se_loader.exe": loader,
                           "f4se_0_06_23/f4se_1_10_163.dll": dll,
                           "f4se_0_06_23/Data/Scripts/Math.pex": pex,
                           "Data/F4SE/Plugins/BetterConsole.mem": b""}.items():
            arc.writef(io.BytesIO(data), name)
    a_hash = hash_file(f4se)
    patch = (b"OCTODELTA\x01\x04SHA1" + struct.pack("<i", 20) + hashlib.sha1(mem).digest()
             + b">>>" + b"\x80" + struct.pack("<q", len(mem)) + mem)
    curated = b"-Overview_separator\r\n+Game Launcher\r\n+F4SE\r\n+Better Console\r\n"

    def fa(to, member, data):
        return {"$type": "FromArchive, Wabbajack.Lib", "To": to, "Hash": hash_bytes(data),
                "Size": len(data), "ArchiveHashPath": [a_hash, member]}

    modlist = {
        "Name": "Real Shapes", "Version": "1.0", "GameType": "Fallout4",
        "Archives": [{"Hash": a_hash, "Name": "F4SE.7z", "Size": f4se.stat().st_size,
                      "State": {"$type": "HttpDownloader, Wabbajack.Lib", "Url": "https://x/f4se"}}],
        "Directives": [
            fa("mods\\F4SE\\Root\\f4se_loader.exe", "f4se_0_06_23\\f4se_loader.exe", loader),
            fa("mods\\F4SE\\Root\\f4se_1_10_163.dll", "F4SE_0_06_23\\F4SE_1_10_163.DLL", dll),
            fa("mods\\F4SE\\Scripts\\Math.pex", "f4se_0_06_23\\Data\\Scripts\\Math.pex", pex),
            _inline("mods\\F4SE\\meta.ini", "meta"),
            _inline("mods\\Game Launcher\\Root\\game_launcher.bat", "bat"),
            {"$type": "PatchedFromArchive, Wabbajack.Lib",
             "To": "mods\\Better Console\\F4SE\\Plugins\\BetterConsole.mem",
             "Hash": hash_bytes(mem), "Size": len(mem), "FromHash": hash_bytes(b""),
             "PatchID": "patch", "ArchiveHashPath": [a_hash, "Data\\F4SE\\Plugins\\BetterConsole.mem"]},
            {"$type": "InlineFile, Wabbajack.Lib", "To": "profiles\\Main\\modlist.txt",
             "Hash": "9nrn5IAiGug=", "Size": 1238, "SourceDataID": "curated"},
        ],
    }
    wj = tmp_path / "list.wabbajack"
    with zipfile.ZipFile(wj, "w") as zf:
        zf.writestr("modlist", json.dumps(modlist))
        zf.writestr("meta", b"[General]\nversion=0.6.23\n")
        zf.writestr("bat", b"start f4se_loader.exe\r\n")
        zf.writestr("patch", patch)
        zf.writestr("curated", curated)
    monkeypatch.setattr(wi, "resolve_downloader", lambda state: _fake_http(f4se))
    monkeypatch.setattr(wi, "_rebuild_index", lambda *a: None)
    staging = tmp_path / "staging" / "mods"
    profile_dir = tmp_path / "staging" / "profiles" / "P"
    profile_dir.mkdir(parents=True)
    report = wi.run_wabbajack_install(
        wabbajack_path=wj, modlist=parse_modlist(modlist), game=FakeGame(staging),
        profile_dir=profile_dir, download_dir=tmp_path / "downloads")
    return report, staging, profile_dir, mem


def test_real_shapes_install_cleanly(tmp_path, monkeypatch):
    report, staging, profile_dir, mem = _install_real_shapes(tmp_path, monkeypatch)
    assert report.ok, (report.failed_archives, report.failed_directives)
    assert (staging / "Better Console" / "F4SE" / "Plugins" / "BetterConsole.mem").read_bytes() == mem
    # The curated modlist.txt is used despite its stale recorded hash.
    assert [e.name for e in read_modlist(profile_dir / "modlist.txt")] == [
        "Overview_separator", "Game Launcher", "F4SE", "Better Console"]


def test_root_builder_mods_become_root_folder_mods(tmp_path, monkeypatch):
    import configparser

    from Nexus.nexus_meta import read_meta
    report, staging, _, _ = _install_real_shapes(tmp_path, monkeypatch)
    assert report.root_builder_mods == ["F4SE", "Game Launcher"]
    f4se = staging / "F4SE"
    assert (f4se / "f4se_loader.exe").read_bytes() == b"LOADER EXE"
    assert (f4se / "f4se_1_10_163.dll").is_file()
    assert (f4se / "Data" / "Scripts" / "Math.pex").is_file()
    assert not (f4se / "Root").exists() and not (f4se / "Scripts").exists()
    assert (staging / "Game Launcher" / "game_launcher.bat").is_file()
    assert read_meta(f4se / "meta.ini").root_folder
    assert read_meta(staging / "Game Launcher" / "meta.ini").root_folder
    cp = configparser.ConfigParser(interpolation=None)
    cp.read(f4se / "meta.ini")
    assert cp["General"]["version"] == "0.6.23"  # the curator's meta.ini is kept
    # A mod without Root/ is left alone.
    assert (staging / "Better Console" / "F4SE" / "Plugins" / "BetterConsole.mem").is_file()
    assert not read_meta(staging / "Better Console" / "meta.ini").root_folder


def test_root_builder_layout_for_cyberpunk_hoists_root_without_data(tmp_path, monkeypatch):
    monkeypatch.setattr(wi, "mosaic_game_for", lambda game_type: "Cyberpunk 2077")
    from Nexus.nexus_meta import read_meta
    report, staging, _, _ = _install_real_shapes(tmp_path, monkeypatch)
    f4se = staging / "F4SE"
    # Root/ files move up a level (real case: Cyberpunk's RED4ext/root/red4ext/RED4ext.dll
    # was deployed as root/red4ext/... and the game never saw it) ...
    assert (f4se / "f4se_loader.exe").read_bytes() == b"LOADER EXE"
    assert not (f4se / "Root").exists()
    # ... but nothing goes under Data/, and no root-folder flag is needed.
    assert (f4se / "Scripts" / "Math.pex").is_file() and not (f4se / "Data").exists()
    assert report.root_builder_mods == []
    assert not read_meta(f4se / "meta.ini").root_folder


def test_failed_file_is_not_left_in_staging(tmp_path, monkeypatch):
    """A directive that fails its hash check must not leave the wrong bytes
    where a deploy would pick them up (real case: a 0-byte BetterConsole.mem
    after the patch couldn't be applied)."""
    from Utils.wabbajack.wabbajack_hash import hash_bytes

    def extra(a_hash):
        return [_from_archive("mods\\ModA\\wrong.esp", a_hash, "plugin.esp",
                              hash_bytes(b"something else"))]
    wj, modlist, src = _build(tmp_path, extra=extra)
    report, staging, _, _ = _run(tmp_path, wj, modlist, monkeypatch, downloader=_fake_http(src))
    assert [to for to, _ in report.failed_directives] == ["ModA/wrong.esp"]
    assert not (staging / "ModA" / "wrong.esp").exists()
    assert (staging / "ModA" / "ModA.esp").is_file()


def test_manual_archive_already_in_downloads_is_used_without_asking(tmp_path, monkeypatch):
    """Real lists ship LoversLab/MediaFire files as manual downloads; one the
    user already downloaded in their browser is found by size + hash, past a
    same-size wrong file and a browser's in-progress file."""
    from Utils.wabbajack import manual_downloads
    wj, modlist, src = _build(tmp_path)
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    size = src.stat().st_size
    (downloads / "decoy.zip").write_bytes(b"x" * size)
    (downloads / "ModA (1).zip.crdownload").write_bytes(src.read_bytes())
    shutil.copyfile(src, downloads / "ModA (1).zip")
    monkeypatch.setattr(manual_downloads, "download_folders", lambda: [downloads])
    asked = []
    report, staging, *_ = _run(
        tmp_path, wj, modlist, monkeypatch,
        downloader=lambda state, dest, **kw: WabbajackDownloadResult(success=False, error="manual"),
        callbacks=wi.WabbajackInstallCallbacks(
            request_manual_download=lambda a, why: asked.append(a.name)))
    assert asked == []
    assert report.ok, (report.failed_archives, report.failed_directives)
    assert (staging / "ModA" / "ModA.esp").is_file()


def test_mismatched_game_file_fails_without_a_download_prompt(tmp_path, monkeypatch):
    """A game-install file that differs (another game version) has nothing to
    download: it's reported, never turned into a 'Download needed' prompt."""
    from Utils.wabbajack.wabbajack_hash import hash_bytes
    game = tmp_path / "game"
    (game / "Data").mkdir(parents=True)
    (game / "Data" / "DLCCoast.esm").write_bytes(b"your version")
    gf_hash = hash_bytes(b"the curator's version")
    modlist = {
        "Name": "L", "GameType": "Fallout4",
        "Archives": [{"Hash": gf_hash, "Name": "Data_DLCCoast.esm", "Size": 21,
                      "State": {"$type": "GameFileSourceDownloader, Wabbajack.Lib",
                                "Game": "Fallout4", "GameFile": "Data\\DLCCoast.esm",
                                "GameVersion": "1.11.221.0", "Hash": gf_hash}}],
        "Directives": [_from_archive("mods\\M\\DLCCoast.esm", gf_hash, "", gf_hash)],
    }
    modlist["Directives"][0]["ArchiveHashPath"] = [gf_hash]
    wj = tmp_path / "l.wabbajack"
    with zipfile.ZipFile(wj, "w") as zf:
        zf.writestr("modlist", json.dumps(modlist))

    class Game(FakeGame):
        def get_game_path(self):
            return game

    monkeypatch.setattr(wi, "_rebuild_index", lambda *a: None)
    asked = []
    staging = tmp_path / "staging" / "mods"
    profile = tmp_path / "staging" / "profiles" / "P"
    profile.mkdir(parents=True)
    report = wi.run_wabbajack_install(
        wabbajack_path=wj, modlist=parse_modlist(modlist), game=Game(staging),
        profile_dir=profile, download_dir=tmp_path / "dl",
        callbacks=wi.WabbajackInstallCallbacks(
            request_manual_download=lambda a, why: asked.append(a.name)))
    assert asked == []
    assert [n for n, _ in report.failed_archives] == ["Data_DLCCoast.esm"]
    assert "1.11.221.0" in report.failed_archives[0][1]


# ---------------------------------------------------------------------------
# Shapes from the first VtMB list (Fashionista - Steam 2.4.8.1, 2026-10-31)
# ---------------------------------------------------------------------------

def _install_vtmb_shapes(tmp_path, monkeypatch, *, profile="Fashionista"):
    """How VtMB's Root Builder mods are laid out: ``Root/Vampire/`` patches
    the game's vanilla data folder while the rest of ``Root/`` (the Loader,
    its Bin/loader plug-ins, ReShade) belongs in the install root -- and the
    mod ships its own copy of some of the ``Root/Vampire/`` paths."""
    from Utils.wabbajack.wabbajack_hash import hash_bytes

    files = {
        "materials/wall.vtf": b"VTF",
        "maps/graphs/hw.ain": b"THE MOD'S OWN GRAPH",
        "Root/Vampire/maps/graphs/hw.ain": b"THE VANILLA PATCH GRAPH",
        "Root/Vampire/python/vamputil.py": b"PY",
        "Root/Bin/loader/protean.vtm": b"VTM",
        "Root/Loader.exe": b"LOADER",
    }
    src = tmp_path / "internet" / "UP.zip"
    src.parent.mkdir()
    with zipfile.ZipFile(src, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    a_hash = hash_file(src)

    def fa(mod, rel):
        data = files[rel]
        return {"$type": "FromArchive, Wabbajack.Lib",
                "To": f"mods\\{mod}\\" + rel.replace("/", "\\"),
                "Hash": hash_bytes(data), "Size": len(data),
                "ArchiveHashPath": [a_hash, rel]}

    curated = b"-Scenery_separator\r\n+Unofficial Patch Plus\r\n-Skins Only\r\n"
    modlist = {
        "Name": "Fashion", "Version": "2.4.8.1", "GameType": "VtMB",
        "Archives": [{"Hash": a_hash, "Name": "UP.zip", "Size": src.stat().st_size,
                      "State": {"$type": "HttpDownloader, Wabbajack.Lib", "Url": "https://x/up"}}],
        "Directives": [fa("Unofficial Patch Plus", rel) for rel in files]
                      + [fa("Skins Only", "Root/Vampire/python/vamputil.py"),
                         {"$type": "InlineFile, Wabbajack.Lib",
                          "To": f"profiles\\{profile}\\modlist.txt",
                          "Hash": "", "Size": len(curated), "SourceDataID": "curated"}],
    }
    wj = tmp_path / "list.wabbajack"
    with zipfile.ZipFile(wj, "w") as zf:
        zf.writestr("modlist", json.dumps(modlist))
        zf.writestr("curated", curated)
    monkeypatch.setattr(wi, "resolve_downloader", lambda state: _fake_http(src))
    monkeypatch.setattr(wi, "_rebuild_index", lambda *a: None)
    staging = tmp_path / "staging" / "mods"
    profile_dir = tmp_path / "staging" / "profiles" / "P"
    profile_dir.mkdir(parents=True)
    game = FakeGame(staging)
    # What the real handler declares; the split reads it to tell the two
    # halves of a Root/ folder apart.
    game.mod_folder_strip_prefixes = {"vampire", "unofficial_patch"}
    report = wi.run_wabbajack_install(
        wabbajack_path=wj, modlist=parse_modlist(modlist), game=game,
        profile_dir=profile_dir, download_dir=tmp_path / "downloads")
    return report, staging, profile_dir


def test_vtmb_root_builder_mod_is_split_in_two(tmp_path, monkeypatch):
    from Nexus.nexus_meta import read_meta
    report, staging, _ = _install_vtmb_shapes(tmp_path, monkeypatch)
    assert report.ok, (report.failed_archives, report.failed_directives)
    up, root = staging / "Unofficial Patch Plus", staging / "Unofficial Patch Plus - Root"
    # The game-root half is its own mod, flagged so deploy sends it to the root.
    assert report.root_builder_mods == ["Unofficial Patch Plus - Root"]
    assert (root / "Bin" / "loader" / "protean.vtm").read_bytes() == b"VTM"
    assert (root / "Loader.exe").read_bytes() == b"LOADER"
    assert read_meta(root / "meta.ini").root_folder
    # The mod keeps its own files, is not root-flagged, and has no Root/ left.
    assert (up / "materials" / "wall.vtf").is_file()
    assert not (up / "Root").exists() and not (up / "Vampire").exists()
    assert not read_meta(up / "meta.ini").root_folder


def test_vtmb_vanilla_overlay_folds_into_the_mod_and_loses_to_its_own_copy(
        tmp_path, monkeypatch):
    """Root/Vampire/ patches the vanilla folder, which Mosaic never writes --
    the profile's -game folder overlays it instead. Where the mod ships the
    same path itself, that copy is the one the engine loads."""
    _, staging, _ = _install_vtmb_shapes(tmp_path, monkeypatch)
    up = staging / "Unofficial Patch Plus"
    assert (up / "python" / "vamputil.py").read_bytes() == b"PY"      # hoisted
    assert (up / "maps" / "graphs" / "hw.ain").read_bytes() == b"THE MOD'S OWN GRAPH"


def test_vtmb_mod_with_only_vanilla_overlay_gets_no_root_sibling(tmp_path, monkeypatch):
    _, staging, _ = _install_vtmb_shapes(tmp_path, monkeypatch)
    assert (staging / "Skins Only" / "python" / "vamputil.py").is_file()
    assert not (staging / "Skins Only - Root").exists()


def test_vtmb_root_sibling_follows_its_parent_in_the_modlist(tmp_path, monkeypatch):
    """The two halves are one mod, so the generated sibling sits next to its
    parent and shares its enabled state rather than being appended disabled."""
    _, _, profile_dir = _install_vtmb_shapes(tmp_path, monkeypatch)
    entries = [(e.name, e.enabled) for e in read_modlist(profile_dir / "modlist.txt")]
    assert entries == [("Scenery_separator", True),
                       ("Unofficial Patch Plus", True),
                       ("Unofficial Patch Plus - Root", True),
                       ("Skins Only", False)]


# ---------------------------------------------------------------------------
# Several of the modlist's profiles from one run
# ---------------------------------------------------------------------------

def _two_profile_list(tmp_path, monkeypatch):
    """A modlist whose two MO2 profiles share a mod pool and enable
    different subsets -- the shape every VtMB list has (Fashionista - Steam
    ships 17 profiles over 405 mods)."""
    from Utils.wabbajack.wabbajack_hash import hash_bytes

    src = tmp_path / "internet" / "Pool.zip"
    src.parent.mkdir()
    blobs = {"a.esp": b"A", "b.esp": b"B", "c.esp": b"C"}
    with zipfile.ZipFile(src, "w") as zf:
        for name, data in blobs.items():
            zf.writestr(name, data)
    a_hash = hash_file(src)

    def fa(mod, member):
        data = blobs[member]
        return {"$type": "FromArchive, Wabbajack.Lib", "To": f"mods\\{mod}\\{member}",
                "Hash": hash_bytes(data), "Size": len(data),
                "ArchiveHashPath": [a_hash, member]}

    lists = {"Light": b"+ModA\r\n-ModB\r\n-ModC\r\n", "Heavy": b"-ModA\r\n+ModB\r\n+ModC\r\n"}
    modlist = {
        "Name": "Twin", "Version": "1.0", "GameType": "Fallout4",
        "Archives": [{"Hash": a_hash, "Name": "Pool.zip", "Size": src.stat().st_size,
                      "State": {"$type": "HttpDownloader, Wabbajack.Lib", "Url": "https://x/p"}}],
        "Directives": [fa("ModA", "a.esp"), fa("ModB", "b.esp"), fa("ModC", "c.esp")]
                      + [{"$type": "InlineFile, Wabbajack.Lib",
                          "To": f"profiles\\{prof}\\modlist.txt", "Hash": "",
                          "Size": len(body), "SourceDataID": f"ml-{prof}"}
                         for prof, body in lists.items()],
    }
    wj = tmp_path / "list.wabbajack"
    with zipfile.ZipFile(wj, "w") as zf:
        zf.writestr("modlist", json.dumps(modlist))
        for prof, body in lists.items():
            zf.writestr(f"ml-{prof}", body)
    monkeypatch.setattr(wi, "resolve_downloader", lambda state: _fake_http(src))
    monkeypatch.setattr(wi, "_rebuild_index", lambda *a: None)
    return wj, parse_modlist(modlist)


def test_one_run_writes_every_selected_profile_from_one_staged_pool(tmp_path, monkeypatch):
    wj, modlist = _two_profile_list(tmp_path, monkeypatch)
    staging = tmp_path / "staging" / "mods"
    dirs = {}
    for prof in ("Light", "Heavy"):
        d = tmp_path / "staging" / "profiles" / prof
        d.mkdir(parents=True)
        dirs[prof] = d
    report = wi.run_wabbajack_install(
        wabbajack_path=wj, modlist=modlist, game=FakeGame(staging),
        profile_dirs=dirs, download_dir=tmp_path / "downloads")

    assert report.ok, (report.failed_archives, report.failed_directives)
    assert report.profiles_used == ["Light", "Heavy"]
    # Built once, into the one staging folder both profiles point at.
    assert report.installed_mods == ["ModA", "ModB", "ModC"]
    assert sorted(p.name for p in staging.iterdir()) == ["ModA", "ModB", "ModC"]
    # ... and each profile keeps its own enabled set.
    assert [(e.name, e.enabled) for e in read_modlist(dirs["Light"] / "modlist.txt")] == [
        ("ModA", True), ("ModB", False), ("ModC", False)]
    assert [(e.name, e.enabled) for e in read_modlist(dirs["Heavy"] / "modlist.txt")] == [
        ("ModA", False), ("ModB", True), ("ModC", True)]


def test_every_profile_records_which_mo2_profile_it_came_from(tmp_path, monkeypatch):
    """Repair has to tell two profiles of the same modlist apart."""
    wj, modlist = _two_profile_list(tmp_path, monkeypatch)
    dirs = {}
    for prof in ("Light", "Heavy"):
        d = tmp_path / "staging" / "profiles" / prof
        d.mkdir(parents=True)
        dirs[prof] = d
    wi.run_wabbajack_install(
        wabbajack_path=wj, modlist=modlist, game=FakeGame(tmp_path / "staging" / "mods"),
        profile_dirs=dirs, download_dir=tmp_path / "downloads")
    for prof, d in dirs.items():
        info = read_wabbajack_modlist_info(d)
        assert info["name"] == "Twin" and info["mo2_profile"] == prof


def test_selecting_one_profile_ignores_the_others(tmp_path, monkeypatch):
    wj, modlist = _two_profile_list(tmp_path, monkeypatch)
    d = tmp_path / "staging" / "profiles" / "Only"
    d.mkdir(parents=True)
    report = wi.run_wabbajack_install(
        wabbajack_path=wj, modlist=modlist, game=FakeGame(tmp_path / "staging" / "mods"),
        profile_dirs={"Light": d}, download_dir=tmp_path / "downloads")
    assert report.profiles_used == ["Light"]
    assert [e.name for e in read_modlist(d / "modlist.txt")] == ["ModA", "ModB", "ModC"]
    assert not (d / "wabbajack_profile_files").exists()


def test_manual_archive_found_in_downloads_is_reported_as_a_successful_download(tmp_path):
    """An archive with no automatic downloader is reported finished-unsuccessfully
    by the automatic pass; once the find-in-downloads stage resolves it, the
    real outcome must be reported too, or its bytes never reach the progress
    total.

    Regression, real case: "Fashionista - Steam" sat at "275 of 275 archives
    (54.6 GB of 57.2 GB)" for the whole build -- the 2.53 GiB shortfall was
    exactly the 71 ModDB archives, all of which were resolved from the user's
    Downloads folder without ever being counted.
    """
    from Utils.wabbajack.wabbajack_hash import hash_file
    from Utils.wabbajack.wabbajack_manifest import Archive, ManualState

    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    payload = downloads / "by-hand.7z"
    payload.write_bytes(b"manual archive payload")

    archive = Archive(hash=hash_file(payload), name="by-hand.7z",
                      size=payload.stat().st_size,
                      state=ManualState(url="https://www.moddb.com/downloads/start/1"))

    finishes: "list[tuple[str, bool]]" = []
    starts: "list[tuple[str, str, int]]" = []
    cb = wi.WabbajackInstallCallbacks(
        on_download_start=lambda h, n, s: starts.append((h, n, s)),
        on_download_finish=lambda h, ok: finishes.append((h, ok)))

    have = wi._download_all(
        [archive], tmp_path / "cache", nexus_downloader=None, game_root=tmp_path / "game",
        max_workers=1, cb=cb, cancel=threading.Event(),
        report=wi.WabbajackInstallReport(), manual_folders=[downloads])

    # Moved into the download cache, so the next run is a straight cache hit
    # instead of re-hashing every candidate in the user's Downloads folder.
    assert have[archive.hash] == tmp_path / "cache" / "by-hand.7z"
    assert not payload.exists()
    assert finishes == [(archive.hash, False), (archive.hash, True)], (
        "the automatic pass reports failure, the find-in-downloads stage must "
        f"then report success; got {finishes}")
    assert starts[-1] == (archive.hash, archive.name, archive.size)


# ---------------------------------------------------------------------------
# Manual downloads move into the game's download cache
# ---------------------------------------------------------------------------

def _manual_archive(path):
    """An ``Archive`` whose only source is a web page, matching *path*."""
    from Utils.wabbajack.wabbajack_manifest import Archive, ManualState
    return Archive(hash=hash_file(path), name=path.name,
                   size=path.stat().st_size,
                   state=ManualState(url="https://example.invalid/page"))


def _run_download_all(archives, cache, *, folders, pre_resolved=None, log=None):
    return wi._download_all(
        archives, cache, nexus_downloader=None, game_root=None,
        max_workers=1, cb=wi.WabbajackInstallCallbacks(
            on_log=(log.append if log is not None else (lambda _m: None))),
        cancel=threading.Event(), report=wi.WabbajackInstallReport(),
        manual_folders=folders, pre_resolved=pre_resolved)


def test_a_found_manual_archive_is_moved_out_of_downloads(tmp_path):
    """Browser downloads land in ~/Downloads, where nothing keeps them: the
    next run re-hashes every candidate there to find them again, and emptying
    the folder loses archives the modlist still needs."""
    downloads, cache = tmp_path / "Downloads", tmp_path / "cache"
    downloads.mkdir()
    payload = downloads / "Manual One.rar"
    payload.write_bytes(b"x" * 4096)
    archive = _manual_archive(payload)

    have = _run_download_all([archive], cache, folders=[downloads])

    assert have[archive.hash] == cache / "Manual One.rar"
    assert (cache / "Manual One.rar").read_bytes() == b"x" * 4096
    assert not payload.exists(), "the original must not be left behind as a duplicate"


def test_a_moved_archive_is_a_cache_hit_next_run(tmp_path):
    """The point of moving it: the second run must not touch the download
    folders at all."""
    downloads, cache = tmp_path / "Downloads", tmp_path / "cache"
    downloads.mkdir()
    payload = downloads / "Manual One.rar"
    payload.write_bytes(b"y" * 2048)
    archive = _manual_archive(payload)

    _run_download_all([archive], cache, folders=[downloads])
    # No download folders at all the second time round.
    have = _run_download_all([archive], cache, folders=[])

    assert have[archive.hash] == cache / "Manual One.rar"


def test_a_half_finished_download_is_never_moved(tmp_path):
    """Verify before moving: a partial file must stay where the browser is
    still writing it."""
    downloads, cache = tmp_path / "Downloads", tmp_path / "cache"
    downloads.mkdir()
    full = downloads / "Manual One.rar"
    full.write_bytes(b"z" * 4096)
    archive = _manual_archive(full)
    full.write_bytes(b"z" * 2048)          # same name, now truncated

    have = _run_download_all([archive], cache, folders=[downloads])

    assert archive.hash not in have
    assert full.exists() and full.stat().st_size == 2048


def test_an_archive_already_in_the_cache_is_left_alone(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    payload = cache / "Manual One.rar"
    payload.write_bytes(b"w" * 512)
    archive = _manual_archive(payload)

    have = _run_download_all([archive], cache, folders=[cache])

    assert have[archive.hash] == payload and payload.exists()


def test_a_name_collision_keeps_both_files(tmp_path):
    """Another archive already holds the name. Overwriting it would corrupt a
    file this or another modlist still needs."""
    downloads, cache = tmp_path / "Downloads", tmp_path / "cache"
    downloads.mkdir()
    cache.mkdir()
    squatter = cache / "Manual One.rar"
    squatter.write_bytes(b"not the same file")
    payload = downloads / "Manual One.rar"
    payload.write_bytes(b"q" * 1024)
    archive = _manual_archive(payload)

    have = _run_download_all([archive], cache, folders=[downloads])

    assert squatter.read_bytes() == b"not the same file"
    assert have[archive.hash].read_bytes() == b"q" * 1024
    assert have[archive.hash].parent == cache


def test_an_unmovable_archive_still_installs(tmp_path):
    """Never fail an install over the move: the verified original works."""
    downloads, cache = tmp_path / "Downloads", tmp_path / "cache"
    downloads.mkdir()
    payload = downloads / "Manual One.rar"
    payload.write_bytes(b"v" * 256)
    archive = _manual_archive(payload)
    cache.write_bytes(b"")                 # a file where the cache dir should be

    log: "list[str]" = []
    have = _run_download_all([archive], cache, folders=[downloads], log=log)

    assert have[archive.hash] == payload
    assert any("using it where it is" in m for m in log)


def test_the_preflight_queues_findings_skip_the_rescan(tmp_path):
    """The queue pane already hashed these; re-hashing every candidate in the
    download folders to find them again is the slow part the user sees."""
    downloads, cache = tmp_path / "Downloads", tmp_path / "cache"
    downloads.mkdir()
    payload = downloads / "Manual One.rar"
    payload.write_bytes(b"p" * 8192)
    archive = _manual_archive(payload)

    have = _run_download_all([archive], cache, folders=[],  # nothing to scan
                             pre_resolved={archive.hash: payload})

    assert have[archive.hash] == cache / "Manual One.rar"
    assert not payload.exists()


def test_a_stale_preflight_finding_falls_back_to_the_scan(tmp_path):
    """The file may have been moved or replaced between preflight and the
    install, so each handed-over path is re-verified."""
    downloads, cache = tmp_path / "Downloads", tmp_path / "cache"
    downloads.mkdir()
    payload = downloads / "Manual One.rar"
    payload.write_bytes(b"s" * 1000)
    archive = _manual_archive(payload)
    stale = tmp_path / "gone.rar"

    have = _run_download_all([archive], cache, folders=[downloads],
                             pre_resolved={archive.hash: stale})

    assert have[archive.hash] == cache / "Manual One.rar"


# ---------------------------------------------------------------------------
# MO2 separators: where they sit in the list, and the colour they carry
# ---------------------------------------------------------------------------

def _separator_meta(color: str, *, nest: int | None = None,
                    max_size: int | None = None) -> bytes:
    """A separator's meta.ini as MO2 writes it, colour variant and all."""
    from Utils.mods.mo2_separator_meta import encode_color_variant
    out = ["[General]", "modid=0", f"color={encode_color_variant(color)}"]
    if nest is not None or max_size is not None:
        out.append("[Plugins]")
        if max_size is not None:
            out.append(f"Sub-Separator\\maxSize={max_size}")
        if nest is not None:
            out.append(f"Sub-Separator\\nest={nest}")
    return ("\r\n".join(out) + "\r\n").encode("utf-8")


def _install_with_separators(tmp_path, monkeypatch):
    """A list shaped like the real "Fashionista - Steam" one: mods written
    *above* the separator that heads them, each separator carrying its colour
    in ``mods/<Name>_separator/meta.ini``."""
    from Utils.wabbajack.wabbajack_hash import hash_bytes

    # MO2 order: a group's mods come before its heading.
    curated = (b"+Unofficial Patch Plus\r\n-##Unofficial Patch_separator\r\n"
               b"-#Overhauls_separator\r\n"
               b"+Art Texture Pack\r\n-Bx Textures\r\n-#Graphics Base_separator\r\n")
    inline = {
        "curated": curated,
        "up": b"PATCH",
        "art": b"ART",
        "bx": b"BX",
        "sep-up": _separator_meta("#FF55FF", nest=2, max_size=1),
        "sep-ov": _separator_meta("#2255FF"),
        "sep-gfx": _separator_meta("#55FF55", nest=1, max_size=2),
    }
    modlist = {
        "Name": "Fashion", "Version": "2.4.9.3", "GameType": "VtMB",
        "Archives": [],
        "Directives": [
            _inline("mods\\Unofficial Patch Plus\\up.txt", "up", size=5),
            _inline("mods\\Art Texture Pack\\art.txt", "art", size=3),
            _inline("mods\\Bx Textures\\bx.txt", "bx", size=2),
            _inline("mods\\##Unofficial Patch_separator\\meta.ini", "sep-up",
                    size=len(inline["sep-up"])),
            _inline("mods\\#Overhauls_separator\\meta.ini", "sep-ov",
                    size=len(inline["sep-ov"])),
            _inline("mods\\#Graphics Base_separator\\meta.ini", "sep-gfx",
                    size=len(inline["sep-gfx"])),
            # Another profile's separator: dropped with that profile's mods.
            _inline("mods\\##GOG Only_separator\\meta.ini", "sep-ov",
                    size=len(inline["sep-ov"])),
            _inline("profiles\\Fashionista\\modlist.txt", "curated",
                    size=len(curated)),
        ],
    }
    wj = tmp_path / "list.wabbajack"
    with zipfile.ZipFile(wj, "w") as zf:
        zf.writestr("modlist", json.dumps(modlist))
        for name, data in inline.items():
            zf.writestr(name, data)
    monkeypatch.setattr(wi, "_rebuild_index", lambda *a: None)
    staging = tmp_path / "staging" / "mods"
    profile_dir = tmp_path / "staging" / "profiles" / "P"
    profile_dir.mkdir(parents=True)
    report = wi.run_wabbajack_install(
        wabbajack_path=wj, modlist=parse_modlist(modlist), game=FakeGame(staging),
        profile_dir=profile_dir, download_dir=tmp_path / "downloads")
    assert report.ok, (report.failed_archives, report.failed_directives)
    return report, staging, profile_dir


def test_each_group_lands_under_its_own_separator(tmp_path, monkeypatch):
    """MO2 writes a separator below the mods it heads and Mosaic reads it as
    heading the mods below it, so copying the curated list verbatim shifted
    every group one heading down on the first real VtMB install."""
    _, _, profile_dir = _install_with_separators(tmp_path, monkeypatch)
    assert [e.name for e in read_modlist(profile_dir / "modlist.txt")] == [
        "##Unofficial Patch_separator", "Unofficial Patch Plus",
        "#Overhauls_separator",
        "#Graphics Base_separator", "Art Texture Pack", "Bx Textures"]


def test_the_curated_enabled_state_survives_the_re_anchoring(tmp_path, monkeypatch):
    _, _, profile_dir = _install_with_separators(tmp_path, monkeypatch)
    entries = {e.name: e.enabled
               for e in read_modlist(profile_dir / "modlist.txt")}
    assert entries["Art Texture Pack"] is True
    assert entries["Bx Textures"] is False


def test_separator_colours_and_nesting_reach_the_profile(tmp_path, monkeypatch):
    """The colour lives in mods/<Name>_separator/meta.ini. The profile filter
    used to drop those directives, so the list installed uncoloured."""
    from Utils.profile.profile_state import (read_separator_colors,
                                             read_separator_nesting)
    _, _, profile_dir = _install_with_separators(tmp_path, monkeypatch)
    assert read_separator_colors(profile_dir) == {
        "##Unofficial Patch_separator": "#FF55FF",
        "#Overhauls_separator": "#2255FF",
        "#Graphics Base_separator": "#55FF55"}
    assert read_separator_nesting(profile_dir) == {
        "##Unofficial Patch_separator": {"nest": 2, "max_size": 1},
        "#Graphics Base_separator": {"nest": 1, "max_size": 2}}


def test_a_separator_folder_is_not_counted_or_stamped_as_a_mod(tmp_path, monkeypatch):
    """It holds nothing but the heading's meta.ini. Stamping it would rewrite
    MO2's own file, and counting it would inflate the installed-mod total by
    one per heading (81 of them on the real list)."""
    report, staging, _ = _install_with_separators(tmp_path, monkeypatch)
    assert report.installed_mods == [
        "Art Texture Pack", "Bx Textures", "Unofficial Patch Plus"]
    meta = (staging / "#Graphics Base_separator" / "meta.ini").read_text(encoding="utf-8")
    assert "Wabbajack" not in meta and "color=" in meta


def test_another_profiles_separator_is_left_out(tmp_path, monkeypatch):
    """Dropped like that profile's mods -- and not reported as a skipped mod,
    because it isn't one."""
    report, staging, _ = _install_with_separators(tmp_path, monkeypatch)
    assert not (staging / "##GOG Only_separator").exists()
    assert report.skipped_mods == []
