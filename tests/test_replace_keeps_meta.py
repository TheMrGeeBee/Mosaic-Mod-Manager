"""A Replace keeps what the old meta.ini says about the mod.

The new install used to start a fresh meta.ini, so an update dropped the
``[Wabbajack]`` stamp (a list update then no longer counted the mod as the
list's, and rebuilt the list's older version over the user's update), the
collection link, notes and other tools' sections. Now it starts from the old
file, minus the keys about the old archive (FOMOD/BAIN, xEdit edits, the
collection's bundled/patched copy, the [Bundle] spec).
"""
from __future__ import annotations

import configparser
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

import Utils.mods.mod_install as mi
from Nexus.nexus_meta import NexusModMeta, read_meta
from Utils.wabbajack.wabbajack_update import stamped_mods

NAME = "Tremere Replacement - Sunshine (OC) - Female"
LIST = "Fashionista - Steam"
DATA_DIRS = {"materials", "models", "python", "sound"}

OLD_META = (
    "[General]\n"
    "gameName=vampirebloodlines\nmodid=374\nfileid=10\nversion=1.4\n"
    "installationFile=Tremere 1.4.zip\nnotes=my own note\n"
    "fromCollection=my-collection\nfromCollectionPatched=true\n"
    "FOMOD=true\nfomodPendingDeps=a.esp\nxeditModifiedPlugins=x.esp\n"
    "endorsed=true\n\n"
    "[Wabbajack]\nmodlist = " + LIST + "\nmodlistVersion = 2.5.0\n\n"
    "[Bundle]\nspec = {}\n\n"
    "[OtherTool]\nkey = value\n"
)


@pytest.fixture
def quiet(monkeypatch):
    for name in ("_update_indexes", "_add_to_modlist", "_add_plugins",
                 "_check_nexus_flags_after_install"):
        monkeypatch.setattr(mi, name, lambda *a, **k: None)


def _old_install(staging: Path) -> None:
    (staging / NAME / "models").mkdir(parents=True)
    (staging / NAME / "models" / "old.mdl").write_text("1.4")
    (staging / NAME / "meta.ini").write_text(OLD_META)


def _check_carried(meta_ini: Path) -> None:
    cp = configparser.ConfigParser(interpolation=None)
    cp.read(meta_ini, encoding="utf-8")
    assert cp.get("Wabbajack", "modlist") == LIST
    assert cp.get("OtherTool", "key") == "value"
    assert cp.get("General", "notes") == "my own note"
    assert not cp.has_section("Bundle")
    for key in ("fomod", "fomodpendingdeps", "xeditmodifiedplugins",
                "fromcollectionpatched"):
        assert not cp.has_option("General", key), key
    meta = read_meta(meta_ini)
    assert meta.version == "1.5"
    assert meta.from_collection == "my-collection"
    assert meta.endorsed is True
    assert stamped_mods(meta_ini.parent.parent, LIST) == {NAME}


def test_an_update_keeps_the_old_meta(tmp_path, quiet):
    staging = tmp_path / "mods"
    _old_install(staging)
    extract = tmp_path / "extract"
    (extract / "models").mkdir(parents=True)
    (extract / "models" / "new.mdl").write_text("1.5")
    game = SimpleNamespace(get_effective_mod_staging_path=lambda: staging,
                           mod_required_top_level_folders=DATA_DIRS,
                           game_id="vampire_bloodlines")
    meta = NexusModMeta(mod_id=374, file_id=11, version="1.5",
                        game_domain="vampirebloodlines")
    p = mi.PreparedInstall(Path("Tremere 1.5.zip"), game, tmp_path / "profile",
                           NAME, extract, extract, None, None, prebuilt_meta=meta)

    assert mi.finish_install(p, None, log_fn=lambda _m: None,
                             on_exists=lambda n, c: "replace") == NAME

    assert (staging / NAME / "models" / "new.mdl").is_file()
    assert not (staging / NAME / "models" / "old.mdl").exists()
    _check_carried(staging / NAME / "meta.ini")


class _Game:
    supports_bain = False
    plugin_extensions = None
    mod_required_top_level_folders = DATA_DIRS
    mod_auto_strip_until_required = True
    game_id = "vampire_bloodlines"

    def __init__(self, staging: Path):
        self._staging = staging

    def get_effective_mod_staging_path(self):
        return self._staging


def test_a_collection_reinstall_keeps_the_old_meta(tmp_path, quiet):
    staging = tmp_path / "mods"
    _old_install(staging)
    archive = tmp_path / "Tremere 1.5.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("models/new.mdl", "1.5")
    (tmp_path / "profile").mkdir()
    meta = NexusModMeta(mod_name=NAME, mod_id=374, file_id=11, version="1.5")

    assert mi.install_collection_archive(
        str(archive), _Game(staging), tmp_path / "profile",
        log_fn=lambda _m: None, preferred_name=NAME, prebuilt_meta=meta) == NAME

    assert not (staging / NAME / "models" / "old.mdl").exists()
    _check_carried(staging / NAME / "meta.ini")


def test_a_fresh_install_has_nothing_to_carry(tmp_path):
    dest = tmp_path / "new"
    dest.mkdir()
    mi._seed_meta_from(tmp_path / "missing" / "meta.ini", dest)
    assert not (dest / "meta.ini").exists()


def test_a_meta_ini_the_new_install_wrote_is_merged_into(tmp_path):
    # A bundle writes its [Bundle] spec first; one can come in the archive.
    (tmp_path / "old").mkdir()
    (tmp_path / "old" / "meta.ini").write_text(OLD_META)
    dest = tmp_path / "new"
    dest.mkdir()
    (dest / "meta.ini").write_text("[General]\nversion=9\n\n[Bundle]\nspec = {\"new\": 1}\n")
    got = mi._seed_meta_from(tmp_path / "old" / "meta.ini", dest)
    assert got == "my-collection"
    cp = configparser.ConfigParser(interpolation=None)
    cp.read(dest / "meta.ini", encoding="utf-8")
    assert cp.get("General", "version") == "9"            # the new one wins
    assert cp.get("Bundle", "spec") == '{"new": 1}'       # not the old spec
    assert cp.get("Wabbajack", "modlist") == LIST
    assert cp.get("General", "notes") == "my own note"
    assert not cp.has_option("General", "fromcollection")  # passed on, not copied


def test_an_archive_cannot_claim_a_collection(tmp_path, quiet):
    # A fresh install whose archive ships a meta.ini naming a collection: the
    # mod is not that collection's (collection removal goes by the link).
    staging = tmp_path / "mods"
    staging.mkdir()
    extract = tmp_path / "extract"
    (extract / "models").mkdir(parents=True)
    (extract / "models" / "new.mdl").write_text("1.5")
    (extract / "meta.ini").write_text(
        "[General]\nfromCollection=someone-elses\nnotes=from the archive\n")
    game = SimpleNamespace(get_effective_mod_staging_path=lambda: staging,
                           mod_required_top_level_folders=DATA_DIRS,
                           game_id="vampire_bloodlines")
    meta = NexusModMeta(mod_id=374, file_id=11, version="1.5")
    p = mi.PreparedInstall(Path("Tremere 1.5.zip"), game, tmp_path / "profile",
                           NAME, extract, extract, None, None, prebuilt_meta=meta)

    assert mi.finish_install(p, None, log_fn=lambda _m: None) == NAME

    meta_ini = staging / NAME / "meta.ini"
    assert "from the archive" in meta_ini.read_text()     # it was the archive's
    assert read_meta(meta_ini).from_collection == ""


def test_percent_signs_survive(tmp_path):
    (tmp_path / "old").mkdir()
    (tmp_path / "old" / "meta.ini").write_text("[General]\nnotes=100% done\n")
    dest = tmp_path / "new"
    dest.mkdir()
    mi._seed_meta_from(tmp_path / "old" / "meta.ini", dest)
    assert "notes = 100% done" in (dest / "meta.ini").read_text()


@pytest.mark.parametrize("old_enc,new_enc", [
    ("utf-8", "latin-1"), ("latin-1", "utf-8"), ("utf-8-sig", "utf-8-sig")])
def test_encodings_mo2_leaves_are_merged(tmp_path, old_enc, new_enc):
    (tmp_path / "old").mkdir()
    (tmp_path / "old" / "meta.ini").write_bytes(
        (OLD_META.replace("my own note", "café") ).encode(old_enc))
    dest = tmp_path / "new"
    dest.mkdir()
    (dest / "meta.ini").write_bytes("[General]\nversion=9\nauthor=Ångström\n".encode(new_enc))
    assert mi._seed_meta_from(tmp_path / "old" / "meta.ini", dest) == "my-collection"
    meta = read_meta(dest / "meta.ini")
    assert meta.version == "9" and meta.author == "Ångström"
    text = (dest / "meta.ini").read_text(encoding="utf-8")
    assert "café" in text
    assert "new" in stamped_mods(tmp_path, LIST)       # written as UTF-8
