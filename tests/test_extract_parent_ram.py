"""Where a mod archive unpacks: /tmp when it fits, the staging disk otherwise --
and never a large mod into a RAM-backed /tmp just because the tmpfs reports
room (a 16 GB tmpfs on a 32 GB machine "fit" a 6 GB mod while RAM was full)."""
from __future__ import annotations

import pytest

from Utils.mods import mod_install as mi

GiB = 1024 ** 3


@pytest.fixture
def fake_env(monkeypatch, tmp_path):
    state = {"ram_backed": True, "tmp_free": 14 * GiB, "disk_free": 500 * GiB,
             "mem_avail": 20 * GiB, "need": 1 * GiB}
    tmp = "/fake-tmp"
    monkeypatch.setattr(mi.tempfile, "gettempdir", lambda: tmp)
    monkeypatch.setattr(mi, "get_uncompressed_size", lambda _p: state["need"])
    monkeypatch.setattr(mi, "_is_ram_backed", lambda p: state["ram_backed"])
    monkeypatch.setattr(mi, "_free_bytes",
                        lambda p: state["tmp_free"] if p == tmp else state["disk_free"])
    from Utils import extract_budget
    monkeypatch.setattr(extract_budget, "_get_available_memory_bytes",
                        lambda: state["mem_avail"])
    monkeypatch.setattr(mi, "_tmp_space_reserved", 0)
    staging = tmp_path / "Game" / "mods"
    staging.mkdir(parents=True)
    logs: list[str] = []

    def choose():
        parent, reserved = mi._choose_extract_parent("x.7z", staging, logs.append)
        if parent is None:
            mi._release_tmp_reservation(reserved)
        return parent
    return state, choose, staging, logs


def test_small_mod_uses_ram_tmp(fake_env):
    state, choose, _, _ = fake_env
    assert choose() is None


def test_large_mod_goes_to_disk_even_when_tmpfs_has_room(fake_env):
    state, choose, staging, logs = fake_env
    state["need"] = 6 * GiB            # the LE3 Community Patch case
    assert choose() == staging.parent
    assert "in RAM" in logs[-1]


def test_mod_goes_to_disk_when_ram_is_short(fake_env):
    state, choose, staging, logs = fake_env
    state["need"] = int(1.5 * GiB)
    state["mem_avail"] = 3 * GiB       # 1.5 GB + 2 GB spare doesn't fit
    assert choose() == staging.parent
    assert "not enough RAM" in logs[-1]


def test_disk_backed_tmp_takes_large_mods(fake_env):
    state, choose, _, _ = fake_env
    state["ram_backed"] = False
    state["need"] = 6 * GiB
    state["mem_avail"] = 1 * GiB       # RAM doesn't matter for a real disk
    assert choose() is None


def test_tmp_too_small_still_goes_to_disk(fake_env):
    state, choose, staging, logs = fake_env
    state["tmp_free"] = 1 * GiB
    assert choose() == staging.parent
    assert "too small" in logs[-1]


def test_ram_backed_detection_reads_proc_mounts(monkeypatch, tmp_path):
    mounts = tmp_path / "mounts"
    mounts.write_text(
        "/dev/nvme0n1p2 / btrfs rw 0 0\n"
        "tmpfs /tmp tmpfs rw 0 0\n"
        "/dev/sda1 /tmp/disk\\040mount ext4 rw 0 0\n")
    real_open = open

    def fake_open(path, *a, **k):
        return real_open(mounts if path == "/proc/mounts" else path, *a, **k)
    monkeypatch.setattr("builtins.open", fake_open)
    monkeypatch.setattr(mi.os.path, "realpath", lambda p: p)
    assert mi._is_ram_backed("/tmp")
    assert mi._is_ram_backed("/tmp/mm_install_x")
    assert not mi._is_ram_backed("/tmp/disk mount/x")    # longest mount wins
    assert not mi._is_ram_backed("/home/me")
    assert not mi._is_ram_backed("/tmpfoo")              # not under /tmp
