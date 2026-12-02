"""A mod's meta.ini written by Mosaic's (key-lowercasing) Nexus meta writer
and then restamped by a Wabbajack update must keep one modlist version key,
and a file that already has both spellings must stay readable."""
from pathlib import Path
from types import SimpleNamespace

from Nexus.nexus_meta import read_meta
from Utils.wabbajack.wabbajack_install import _stamp_mod_meta

_LOWERCASED = """[General]
gamename = vampirebloodlines
modid = 445

[Wabbajack]
modlist = Fashionista - Steam
modlistversion = 2.5.0
"""


def _keys(meta: Path) -> list[str]:
    return [line.split("=", 1)[0].strip() for line in meta.read_text().splitlines()
            if line.lower().startswith("modlist")]


def test_restamp_replaces_a_lowercased_version_key(tmp_path):
    meta = tmp_path / "meta.ini"
    meta.write_text(_LOWERCASED)
    _stamp_mod_meta(tmp_path, SimpleNamespace(name="Fashionista - Steam", version="3.0.1"))
    assert _keys(meta) == ["modlist", "modlistVersion"]
    assert "modlistVersion = 3.0.1" in meta.read_text()
    assert read_meta(meta).mod_id == 445


def test_a_file_with_both_spellings_is_readable_and_restamp_cleans_it(tmp_path):
    meta = tmp_path / "meta.ini"
    meta.write_text(_LOWERCASED + "modlistVersion = 3.0.1\n")
    assert read_meta(meta).mod_id == 445          # was: DuplicateOptionError
    _stamp_mod_meta(tmp_path, SimpleNamespace(name="Fashionista - Steam", version="3.0.2"))
    assert _keys(meta) == ["modlist", "modlistVersion"]
    assert "modlistVersion = 3.0.2" in meta.read_text()


def test_restamp_tolerates_a_default_section_and_a_latin1_file(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "meta.ini").write_text("[DEFAULT]\nmodlist = x\n\n[General]\nmodid = 1\n")
    (b / "meta.ini").write_bytes("[General]\ncomments = caf\xe9\n".encode("latin-1"))
    ml = SimpleNamespace(name="L", version="2")
    _stamp_mod_meta(a, ml)
    _stamp_mod_meta(b, ml, root_folder=True)      # a Root mod must still get its flag
    assert "modlistVersion = 2" in (a / "meta.ini").read_text()
    text = (b / "meta.ini").read_bytes().decode("latin-1")
    assert "comments = caf\xe9" in text and "rootFolder = true" in text
    assert "modlistVersion = 2" in text


def test_read_meta_reads_a_latin1_root_mod(tmp_path):
    meta = tmp_path / "meta.ini"
    meta.write_bytes("[General]\ncomments = caf\xe9\nrootFolder = true\nmodid = 7\n"
                     .encode("latin-1"))
    m = read_meta(meta)
    assert m.root_folder and m.mod_id == 7


def test_latin1_late_in_the_file_is_parsed_once(tmp_path):
    from Nexus.nexus_meta import _read_ini
    import configparser
    meta = tmp_path / "meta.ini"
    meta.write_bytes(("[General]\nmodid = 7\n" + "".join(f"k{i} = 1\n" for i in range(3000))
                      + "comments = caf\xe9\n").encode("latin-1"))
    cp = configparser.ConfigParser(strict=True)   # a second pass would raise here
    _read_ini(cp, str(meta))
    assert cp["General"]["modid"] == "7" and cp["General"]["comments"] == "caf\xe9"


def test_cr_only_meta_ini_is_read_line_by_line(tmp_path):
    meta = tmp_path / "meta.ini"
    meta.write_bytes(b"[General]\rmodid = 9\rrootFolder = true\r")
    m = read_meta(meta)
    assert m.mod_id == 9 and m.root_folder
