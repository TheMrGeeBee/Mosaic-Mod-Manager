"""A root payload shipped with extensionless LICENSE / NOTICE files is still
recognised as a Root Folder mod (Memory Limit Expansion for Bloodlines)."""
import pytest

from Utils.mods.mod_install import detect_root_folder_signal


def _files(*paths):
    return [(p, p, False) for p in paths]


MLE = ("Bin/loader/memory_expansion.ini", "Bin/loader/memory_expansion.vtm",
       "Bin/shaderapiempty.dll")


@pytest.mark.parametrize("extra", [
    (), ("LICENSE", "NOTICE"), ("COPYING",), ("README",), ("license.rtf",),
    ("readme.txt", "CHANGELOG.md"), ("Credits.nfo",),
])
def test_a_bin_payload_with_incidental_files_is_root(extra):
    assert detect_root_folder_signal(_files(*MLE, *extra), {"bin"})


@pytest.mark.parametrize("extra", [
    ("d3d9.dll",),              # a real loose file: not incidental
    ("README.res",),            # a known name with a payload extension
    ("LICENSE.dll",),
    ("python/foo.py",),         # a data folder next to Bin/
    ("LICENSE/notes.txt",),     # a folder that happens to be named LICENSE
])
def test_anything_else_at_the_top_keeps_it_from_being_root(extra):
    assert not detect_root_folder_signal(_files(*MLE, *extra), {"bin"})


def test_incidental_files_alone_are_not_root():
    assert not detect_root_folder_signal(_files("LICENSE", "NOTICE"), {"bin"})
