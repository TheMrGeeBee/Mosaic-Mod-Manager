"""The Bloodlines Unofficial Patch installer (VTMBup….exe) as a mod, and its
Plus / Basic variants.

Real case (VTMBup120.15): "could not extract the archive", as no generic
extractor reads Inno Setup. Unpacking it whole is no fix: its Vampire/ and
Unofficial_Patch/ trees both deploy into the -game folder and share 104 paths.
innoextract also marks only the files BOTH variants ship (stats.txt#basic /
#plus); ~360 files only Plus has come out unmarked, so Basic needs the
installer's own header.
"""
from __future__ import annotations

import importlib.util
import lzma
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import stat
import struct
import threading
import zlib
from pathlib import Path

import pytest

import Utils.mods.mod_install as mi
from Utils.modding_tools import inno_components as ic
from Utils.modding_tools import vtmb_patch as v
from test_vtmb_patch import _game_root, _pe

# (file as innoextract --collisions=rename-all names it, component)
_FILES = [
    ("Unofficial_Patch/gameinfo.txt", "basic"),
    ("Unofficial_Patch/python/vamputil.py", "basic"),
    ("Unofficial_Patch/vdata/system/stats.txt#basic", "basic"),
    ("Unofficial_Patch/vdata/system/stats.txt#plus", "plus"),
    ("Unofficial_Patch/models/copcar.mdl#basic", "basic"),
    ("Unofficial_Patch/models/CopCar.mdl#plus", "plus"),
    ("Unofficial_Patch/particles/plus_only.txt", "plus"),
    ("Unofficial_Patch/sound/comfort_1.wav$0", "basic"),
    ("Unofficial_Patch/sound/comfort_1.wav$1", "basic"),
    ("Patch_Extras/Player Mods/readme.txt", "extras"),
    ("Bin/loader/loader.ini", "basic"),
    ("Bin/loader/vtmb-tweaks.ini", "plus"),
    ("Bin/engine.dll", "basic"),
    ("Vampire/python/vamputil.py", "basic"),
    ("Vampire.exe", "basic"),
]


def _string(text: str, encoding: str) -> bytes:
    raw = text.encode(encoding)
    return struct.pack("<I", len(raw)) + raw


def _inno_header(files, encoding="cp1252", *, corrupt=False) -> bytes:
    """An installer's header block: signature, CRC'd size, LZMA1 in 4 KB chunks."""
    body = _string("{app}\\save\\", encoding) + _string("", encoding) * 8  # a folder
    for name, component in files:
        dest = "{app}\\" + name.partition("#")[0].partition("$")[0].replace("/", "\\")
        body += _string("", encoding)                       # source
        for s in (dest, "", "", component, "", "", "", "", ""):
            body += _string(s, encoding)
        body += b"\0" * 45                                  # the entry's numbers
    filters = [{"id": lzma.FILTER_LZMA1, "dict_size": 1 << 16, "lc": 3, "lp": 0, "pb": 2}]
    packed = (bytes([2 * 45 + 3]) + struct.pack("<I", 1 << 16)
              + lzma.compress(body, lzma.FORMAT_RAW, filters=filters))
    chunks = b""
    for i in range(0, len(packed), 4096):
        chunk = packed[i:i + 4096]
        chunks += struct.pack("<I", zlib.crc32(chunk) ^ corrupt) + chunk
    size = struct.pack("<IB", len(chunks), 1)
    return (b"Inno Setup Setup Data (5.5.7)".ljust(64, b"\0")
            + struct.pack("<I", zlib.crc32(size)) + size + chunks)


@pytest.fixture
def tool(tmp_path, monkeypatch) -> str:
    """A fake innoextract that writes _FILES, honouring -d and -I."""
    exe = tmp_path / "patched-exe.bin"
    exe.write_bytes(_pe(True, b"advanced"))
    names = " ".join(f"'app/{n}'" for n, _c in _FILES)
    script = tmp_path / "innoextract"
    script.write_text(f"""#!/bin/sh
dest=""; incs=""
while [ $# -gt 0 ]; do
  case "$1" in -d) dest="$2"; shift;; -I) incs="$incs $2"; shift;; esac
  shift
done
for p in {names}; do
  for i in $incs; do
    case "$p" in "$i"|"$i"/*)
      mkdir -p "$dest/$(dirname "$p")"
      if [ "$p" = app/Vampire.exe ]; then cp '{exe}' "$dest/$p"
      else printf '%s' "$p" > "$dest/$p"; fi;;
    esac
  done
done
echo "[====>   ] 50.3%  4 KiB/s"
""")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setattr(v, "find_innoextract", lambda: str(script))
    return str(script)


@pytest.fixture
def installer(tmp_path) -> Path:
    p = tmp_path / "VTMBup120.15 80 12.0.15 2026-11-30T09-35Z DqeUNfUE.exe"
    p.write_bytes(b"MZ" + _inno_header(_FILES))
    return p


def _tree(root: Path) -> "set[str]":
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


_COMMON = {"gameinfo.txt", "python/vamputil.py", "vdata/system/stats.txt",
           "sound/comfort_1.wav"}
_MOD = {
    "plus": _COMMON | {"models/CopCar.mdl", "particles/plus_only.txt"},
    "basic": _COMMON | {"models/copcar.mdl"},
}
_ROOT = {
    "plus": {"Vampire.exe", "Bin/loader/loader.ini", "Bin/loader/vtmb-tweaks.ini"},
    "basic": {"Vampire.exe", "Bin/loader/loader.ini"},
}


# --------------------------------------------------------------- the header
@pytest.mark.parametrize("encoding", ["cp1252", "utf-16-le"])
def test_file_components(tmp_path, encoding):
    p = tmp_path / "a.exe"
    p.write_bytes(b"MZ junk" + _inno_header(_FILES, encoding))
    found = ic.file_components(p, "Unofficial_Patch")
    assert found["unofficial_patch/particles/plus_only.txt"] == {"plus"}
    assert found["unofficial_patch/vdata/system/stats.txt"] == {"basic", "plus"}
    assert found["unofficial_patch/python/vamputil.py"] == {"basic"}
    assert not any(k.endswith("/") for k in found)


def test_file_components_skips_a_header_of_another_installer(tmp_path):
    """VTMBup carries another installer (Inno 5.5.6) before or after its own."""
    p = tmp_path / "a.exe"
    p.write_bytes(_inno_header([("readme.txt", "")]) + b"--" + _inno_header(_FILES))
    assert "unofficial_patch/gameinfo.txt" in ic.file_components(p, "Unofficial_Patch")


@pytest.mark.parametrize("content", [
    b"", b"not an installer", b"Inno Setup Setup Data (5.5.7)",
    _inno_header(_FILES, corrupt=True)])
def test_file_components_of_an_unreadable_header(tmp_path, content):
    p = tmp_path / "a.exe"
    p.write_bytes(content)
    assert ic.file_components(p, "Unofficial_Patch") == {}


# ----------------------------------------------------------- unpacking as a mod
@pytest.mark.parametrize("variant", v.VARIANTS)
def test_extract_as_mod_has_one_variant_and_no_vanilla_files(
        tmp_path, tool, installer, variant):
    dest = tmp_path / "out"
    dest.mkdir()
    percents: "list[int]" = []
    assert v.extract_as_mod(installer, dest, variant, progress_fn=percents.append)
    assert _tree(dest) == _MOD[variant] | _ROOT[variant]
    assert (dest / "vdata/system/stats.txt").read_text().endswith("#" + variant)
    assert (dest / "python/vamputil.py").read_text() == \
        "app/Unofficial_Patch/python/vamputil.py"
    assert percents == [50]           # "50.3%", not the "3%" after the dot


def test_basic_is_refused_when_the_components_are_unreadable(tmp_path, tool, installer):
    """Without them Basic would silently keep the files only Plus has."""
    installer.write_bytes(b"MZ no header")
    for variant in v.VARIANTS:
        (tmp_path / variant).mkdir()
    with pytest.raises(v.PatchError, match="Basic"):
        v.extract_as_mod(installer, tmp_path / "basic", "basic")
    assert v.extract_as_mod(installer, tmp_path / "plus", "plus")


def test_basic_is_refused_when_a_file_is_not_in_the_header(tmp_path, tool, installer):
    installer.write_bytes(_inno_header(
        [f for f in _FILES if "gameinfo" not in f[0]]))
    (tmp_path / "out").mkdir()
    with pytest.raises(v.PatchError, match="gameinfo.txt"):
        v.extract_as_mod(installer, tmp_path / "out", "basic")


def test_an_unknown_variant_in_the_installer_is_refused(tmp_path, installer):
    src = tmp_path / "app" / "Unofficial_Patch"
    src.mkdir(parents=True)
    (src / "a.txt#deluxe").write_text("x")
    with pytest.raises(v.PatchError, match="deluxe"):
        v.plan_variant(tmp_path / "app", installer, "plus")


# ---------------------------------------------------------------- the wizard
def test_install_patch_basic_removes_an_earlier_plus(tmp_path, tool, installer):
    root = _game_root(tmp_path)
    v.install_patch(installer, root)                       # Plus is the default
    patch = root / "Unofficial_Patch"
    assert _tree(patch) == _MOD["plus"]
    assert (root / "Bin/loader/vtmb-tweaks.ini").is_file()
    v.install_patch(installer, root, variant="basic")
    assert _tree(patch) == _MOD["basic"]
    assert not (root / "Bin/loader/vtmb-tweaks.ini").exists()
    v.install_patch(installer, root, variant="plus")
    assert _tree(patch) == _MOD["plus"]


def test_switching_variant_keeps_an_edited_loader_file(tmp_path, tool, installer):
    root = _game_root(tmp_path)
    v.install_patch(installer, root)
    ini = root / "Bin/loader/vtmb-tweaks.ini"
    ini.write_text("my settings")
    v.install_patch(installer, root, variant="basic")
    assert ini.read_text() == "my settings"


def test_switching_variant_backs_up_an_edited_patch_file(tmp_path, tool, installer):
    """Plus-only and edited: it can't stay in a Basic patch, nor be lost."""
    root = _game_root(tmp_path)
    for n, folder in enumerate(("Unofficial_Patch_backup", "Unofficial_Patch_backup_2")):
        v.install_patch(installer, root)
        edited = root / "Unofficial_Patch/particles/plus_only.txt"
        edited.write_text(f"my edit {n}")
        v.install_patch(installer, root, variant="basic")
        assert _tree(root / "Unofficial_Patch") == _MOD["basic"]
        backup = root / folder
        assert _tree(backup) == {"Unofficial_Patch/particles/plus_only.txt"}
        assert (backup / "Unofficial_Patch/particles/plus_only.txt").read_text() \
            == f"my edit {n}"


def _contents(root: Path) -> "dict[str, bytes | None]":
    """Every file's bytes, and every folder (None), so a leftover shows."""
    return {p.relative_to(root).as_posix(): p.read_bytes() if p.is_file() else None
            for p in root.rglob("*")}


@pytest.mark.parametrize("fail_at", ["first file", "later file", "exe"])
def test_a_switch_that_fails_half_way_is_undone(
        tmp_path, tool, installer, monkeypatch, fail_at):
    root = _game_root(tmp_path)
    v.install_patch(installer, root)
    (root / "Unofficial_Patch/particles/plus_only.txt").write_text("my edit")
    (root / "Unofficial_Patch/vdata/system/stats.txt").write_text("also edited")
    before = _contents(root)

    def disk_full(*_a, **_k):
        raise OSError(28, "No space left on device")
    if fail_at == "exe":
        monkeypatch.setattr(v, "install_exe", disk_full)
    else:
        real, calls = v._GameFolderSwap.put, []

        def put(self, src, rel):
            calls.append(rel)
            if len(calls) == (1 if fail_at == "first file" else 4):
                disk_full()
            real(self, src, rel)
        monkeypatch.setattr(v._GameFolderSwap, "put", put)
    with pytest.raises(OSError, match="No space"):
        v.install_patch(installer, root, variant="basic")
    assert _contents(root) == before


@pytest.mark.parametrize("variant", v.VARIANTS)
def test_a_folder_in_the_way_of_a_file_is_never_removed(
        tmp_path, tool, installer, variant):
    root = _game_root(tmp_path)
    blocker = root / "Unofficial_Patch/vdata/system/stats.txt"
    blocker.mkdir(parents=True)
    (blocker / "mine.txt").write_text("keep me")
    before = _contents(root)
    with pytest.raises(v.PatchError, match="stats.txt"):
        v.install_patch(installer, root, variant=variant)
    assert _contents(root) == before


def test_a_rollback_leaves_no_empty_folders(tmp_path, tool, installer):
    """An edited Plus file goes to a new backup folder before the collision."""
    root = _game_root(tmp_path)
    v.install_patch(installer, root)
    (root / "Unofficial_Patch/particles/plus_only.txt").write_text("my edit")
    stats = root / "Unofficial_Patch/vdata/system/stats.txt"
    stats.rename(tmp_path / "stats.txt")
    stats.mkdir()
    before = _contents(root)
    with pytest.raises(v.PatchError, match="stats.txt"):
        v.install_patch(installer, root, variant="basic")
    assert _contents(root) == before


def test_files_that_cannot_be_put_back_are_not_deleted(
        tmp_path, tool, installer, monkeypatch):
    root = _game_root(tmp_path)
    v.install_patch(installer, root)

    def fail(*_a, **_k):
        raise OSError("read-only")
    monkeypatch.setattr(v, "install_exe", fail)
    monkeypatch.setattr(v._GameFolderSwap, "undo", fail)
    with pytest.raises(v.PatchError, match="remaining files are in"):
        v.install_patch(installer, root, variant="basic")
    kept, = root.glob(".mosaic-vtmb-*/replaced")
    assert "Unofficial_Patch/particles/plus_only.txt" in _tree(kept)


def test_a_failed_basic_leaves_the_installed_patch_alone(tmp_path, tool, installer):
    root = _game_root(tmp_path)
    v.install_patch(installer, root)
    before = _tree(root)
    installer.write_bytes(b"MZ no header")
    with pytest.raises(v.PatchError):
        v.install_patch(installer, root, variant="basic")
    assert _tree(root) == before


# ------------------------------------------------- the normal mod install path
def _handler():
    src = Path(mi.__file__).parents[2] / "Games" / \
        "Vampire The Masquerade - Bloodlines" / "vampire_bloodlines.py"
    spec = importlib.util.spec_from_file_location("_vtmb_handler", src)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.VampireBloodlines


@pytest.fixture
def game(tmp_path, monkeypatch):
    for name in ("_update_indexes", "_add_to_modlist", "_add_plugins",
                 "_check_nexus_flags_after_install", "_write_install_meta"):
        monkeypatch.setattr(mi, name, lambda *a, **k: None)
    g = _handler()()
    monkeypatch.setattr(type(g), "get_effective_mod_staging_path",
                        lambda self: tmp_path / "mods")
    return g


def _prepare(game, installer, tmp_path, log=None, **kw):
    def _no_prompt(*_a):
        raise AssertionError("the Set-Prefix prompt must not fire")
    return mi.prepare_archive(
        str(installer), game, tmp_path / "profile",
        log_fn=(log.append if log is not None else lambda _m: None),
        preferred_name="Unofficial Patch", on_need_prefix=_no_prompt, **kw)


@pytest.mark.parametrize("choice", ["Plus", "Basic"])
def test_installs_as_a_mod_and_a_root_folder_mod(
        tmp_path, tool, installer, game, choice):
    asked = []
    p = _prepare(game, installer, tmp_path, on_installer_variant=lambda name, variants:
                 (asked.append((name, variants)), choice)[1])
    assert asked == [("Unofficial Patch", ["Plus", "Basic"])]
    assert mi.finish_install(p, None, log_fn=lambda _m: None) == "Unofficial Patch"
    mods = tmp_path / "mods"
    assert _tree(mods / "Unofficial Patch") == _MOD[choice.lower()]
    assert _tree(mods / "Unofficial Patch - Root") - {"meta.ini"} == _ROOT[choice.lower()]


def test_no_callback_installs_plus(tmp_path, tool, installer, game):
    p = _prepare(game, installer, tmp_path)
    assert (p.extract_dir / "particles/plus_only.txt").is_file()
    p.cleanup()


def test_cancelling_the_choice_extracts_nothing(tmp_path, installer, game, monkeypatch):
    monkeypatch.setattr(v, "_extract", lambda *a, **k: pytest.fail("extracted"))
    assert _prepare(game, installer, tmp_path,
                    on_installer_variant=lambda *a: None) is None


def test_missing_innoextract_is_named_in_the_log(tmp_path, installer, game, monkeypatch):
    monkeypatch.setattr(v, "find_innoextract", lambda: None)
    log: "list[str]" = []
    assert _prepare(game, installer, tmp_path, log) is None
    assert any("Install failed" in m and "innoextract" in m for m in log)


def test_cancel_during_extraction(tmp_path, tool, installer, game):
    ev = threading.Event()
    script = Path(tool)
    script.write_text("#!/bin/sh\nexec sleep 30\n")
    threading.Timer(0.3, ev.set).start()
    log: "list[str]" = []
    assert _prepare(game, installer, tmp_path, log, cancel=ev) is None
    assert any("cancelled" in m for m in log)


def test_other_archives_are_not_installers(game):
    assert game.installer_variants(Path("CainePad 1.9.1.zip")) == ()
    assert game.installer_variants(Path("Loader.exe")) == ()


# ------------------------------------------------------------------------ UI
@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication
    yield QApplication.instance() or QApplication([])


@pytest.fixture
def host(qapp):
    import shiboken6
    from PySide6.QtWidgets import QMainWindow
    h = QMainWindow()
    h.resize(800, 600)
    h.show()
    qapp.processEvents()
    yield h
    h.close()
    qapp.processEvents()
    if shiboken6.isValid(h):
        shiboken6.delete(h)
    qapp.processEvents()


@pytest.mark.parametrize("label, result", [
    ("Plus", "Plus"), ("Basic", "Basic"), ("Cancel", None)])
def test_overlay_reports_the_choice(qapp, host, label, result):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QPushButton

    from gui_qt.overlays.installer_variant_overlay import InstallerVariantOverlay
    results = []
    ov = InstallerVariantOverlay(host, "Unofficial Patch", ["Plus", "Basic"],
                                 results.append)
    qapp.processEvents()
    buttons = {b.text(): b for b in ov.findChildren(QPushButton)}
    assert buttons["Plus"].objectName() == "PrimaryButton"
    QTest.mouseClick(buttons[label], Qt.LeftButton)
    qapp.processEvents()
    assert results == [result]


@pytest.mark.parametrize("index, variant", [(None, "plus"), (1, "basic")])
def test_the_wizard_installs_the_chosen_variant(
        qapp, host, tmp_path, tool, installer, index, variant):
    from test_vtmb_patch_view import FakeGame, _wait_until
    from wizards_qt import vtmb_patch_view as vv
    root = _game_root(tmp_path)
    view = vv.VtmbPatchView(FakeGame(root))
    host.setCentralWidget(view)
    if index is not None:
        view._variant_box.setCurrentIndex(index)
    view._archive_path = installer
    view._goto(vv._PG_APPLY)
    _wait_until(qapp, lambda: view._done_btn.isEnabled())
    assert _tree(root / "Unofficial_Patch") == _MOD[variant]
