"""The Wabbajack build's worker count: fixed, light, or found while it runs.

Measured on 120 real LoreRim archives (2026-11-25): Auto went 2 -> 5, found
5 no faster than 4, settled at 4, and built the sample 2.5x faster than one
worker (1,235 vs 486 files/s)."""
from __future__ import annotations

import threading

import pytest

from Utils.ui_config import load_extraction_settings, save_install_workers
from Utils.wabbajack import wabbajack_install as wi
from Utils.wabbajack.wabbajack_workers import WINDOW_S, WorkerController, parse_mode

GB = 1 << 30
PLENTY = (64 * GB, 64 * GB)


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def _ctl(mode="auto", cpus=16, memory=PLENTY, disk=lambda p: 500 * GB):
    clock = Clock()
    c = WorkerController(mode, cpus=cpus, disk_paths=["/staging"],
                         memory=lambda: memory, disk_free=disk, clock=clock)
    return c, clock


def _window(c, clock, mb_per_s):
    c.record(int(mb_per_s * (1 << 20) * WINDOW_S))
    clock.t += WINDOW_S
    c.tick()


def test_modes_from_the_setting():
    assert parse_mode("auto") == ("auto", 0)
    assert parse_mode("LIGHT") == ("light", 0)
    assert parse_mode("6") == ("fixed", 6)
    assert parse_mode("0") == ("auto", 0)
    assert parse_mode("nonsense") == ("auto", 0)
    assert parse_mode(None) == ("auto", 0)


def test_auto_adds_workers_while_it_helps_then_keeps_the_fastest():
    c, clock = _ctl()
    assert c.limit == 2
    speed = {2: 100, 3: 150, 4: 190, 5: 185}          # 5 is no faster than 4
    for _ in range(4):
        _window(c, clock, speed[c.limit])
    assert c.limit == 4 and c.reason == "fastest found"


def test_auto_tries_again_after_holding():
    c, clock = _ctl()
    speed = {2: 100, 3: 150, 4: 190, 5: 185, 6: 300}  # the archive mix changed
    for _ in range(4):
        _window(c, clock, speed[c.limit])
    for _ in range(6):                                 # hold the best a while
        _window(c, clock, speed[c.limit])
    assert c.limit == 5 and c.reason == "trying one more"
    _window(c, clock, 260)                             # 5 is better now
    assert c.limit == 6


def test_a_slow_disk_stays_low():
    c, clock = _ctl()
    for _ in range(3):
        _window(c, clock, {2: 80, 3: 60}[c.limit])     # more workers fight over the disk
    assert c.limit == 2


def test_low_memory_takes_workers_away_whatever_the_mode():
    c, clock = _ctl("6", memory=(GB, 32 * GB))
    assert c.limit == 6
    _window(c, clock, 100)
    _window(c, clock, 100)
    assert c.limit == 4 and c.reason == "memory"


def test_a_nearly_full_drive_drops_to_one_worker():
    c, clock = _ctl(disk=lambda p: GB)
    _window(c, clock, 100)
    assert c.limit == 1 and c.reason == "disk space"


def test_light_uses_at_most_a_quarter_of_the_cores_at_low_priority():
    c, _ = _ctl("light", cpus=16)
    assert c.max_limit == 4 and c.low_priority
    assert _ctl("light", cpus=2)[0].max_limit == 1


def test_fixed_stays_put():
    c, clock = _ctl("3")
    for mb in (100, 300, 50):
        _window(c, clock, mb)
    assert c.limit == 3


def test_batches_run_in_parallel_up_to_the_limit():
    c, _ = _ctl("3")
    running, peak, lock = [0], [0], threading.Lock()
    release = threading.Event()
    done = []

    def work(root, batch):
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        release.wait(2)
        with lock:
            running[0] -= 1
            done.append(root)

    class CB:
        def on_workers(self, n, r):
            pass

    threading.Timer(0.3, release.set).start()
    batches = [(f"a{i}", [i]) for i in range(7)]
    wi._run_batches(batches, work, c, type("I", (), {"concurrency": 1})(),
                    threading.Event(), CB(), lambda m: None)
    assert sorted(done) == sorted(r for r, _ in batches)
    assert peak[0] == 3


def test_cancel_stops_new_batches():
    c, _ = _ctl("1")
    cancel = threading.Event()
    done = []

    def work(root, batch):
        done.append(root)
        cancel.set()

    class CB:
        def on_workers(self, n, r):
            pass

    wi._run_batches([("a", [1]), ("b", [2]), ("c", [3])], work, c,
                    type("I", (), {"concurrency": 1})(), cancel, CB(), lambda m: None)
    assert done == ["a"]


def test_the_setting_is_saved_and_read(tmp_path, monkeypatch):
    import Utils.ui_config as uc
    monkeypatch.setattr(uc, "get_ui_config_path", lambda: tmp_path / "ui.ini")
    assert load_extraction_settings()["install_workers"] == "auto"
    save_install_workers("light")
    assert load_extraction_settings()["install_workers"] == "light"
    save_install_workers("4")
    assert load_extraction_settings()["install_workers"] == "4"


def test_archives_are_packed_several_at_once_biggest_first():
    """The last phase used to pack one .bsa/.ba2 at a time: 50 of LoreRim
    Ultra's 68 minutes (2026-11-25), and most of a Starfield texture list."""
    from Utils.wabbajack.wabbajack_manifest import CreateBSADirective

    c, _ = _ctl("3")
    running, peak, lock = [0], [0], threading.Lock()
    release = threading.Event()
    started, reports = [], []

    def build_one(directive, dest_root):
        with lock:
            started.append(directive.to)
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        release.wait(2)
        with lock:
            running[0] -= 1

    class CB:
        def on_workers(self, n, r):
            pass

        def on_packing(self, done, total, names):
            reports.append((done, total, names))

    sizes = [10, 500, 30, 400, 20, 300, 1]
    packing = [(CreateBSADirective(to=f"Mod {i}/A{i}, x.ba2", size=s), None)
               for i, s in enumerate(sizes)]
    threading.Timer(0.3, release.set).start()
    wi._pack_archives(packing, build_one, c, type("I", (), {"concurrency": 1})(),
                      threading.Event(), CB(), lambda m: None)

    assert peak[0] == 3
    assert started[:3] == ["Mod 1/A1, x.ba2", "Mod 3/A3, x.ba2", "Mod 5/A5, x.ba2"]
    assert sorted(started) == sorted(d.to for d, _ in packing)
    assert reports[-1] == (7, 7, "")
    # Names stay whole even with a comma in them; one per line.
    assert any(r[2].split("\n") == ["A1, x.ba2", "A3, x.ba2", "A5, x.ba2"] for r in reports)


def test_a_failing_archive_build_stops_the_packing_and_is_raised():
    from Utils.wabbajack.wabbajack_manifest import CreateBSADirective
    import pytest

    c, _ = _ctl("1")
    built = []

    def build_one(directive, dest_root):
        built.append(directive.to)
        raise RuntimeError("disk gone")

    class CB:
        def on_workers(self, n, r):
            pass

        def on_packing(self, done, total, names):
            pass

    packing = [(CreateBSADirective(to=f"M/{i}.bsa", size=i), None) for i in range(3)]
    with pytest.raises(RuntimeError, match="disk gone"):
        wi._pack_archives(packing, build_one, c, type("I", (), {"concurrency": 1})(),
                          threading.Event(), CB(), lambda m: None)
    assert built == ["M/2.bsa"]


def test_packing_starts_low_again_and_checks_memory_before_each_start():
    """The files phase may end on 6 workers; packing big archives must not
    start 6 of them before the next 8-second memory check."""
    from Utils.wabbajack.wabbajack_manifest import CreateBSADirective

    low = [False]
    c = WorkerController("auto", cpus=16, disk_paths=[],
                         memory=lambda: (GB if low[0] else 64 * GB, 64 * GB),
                         disk_free=lambda p: 500 * GB, clock=Clock())
    c.limit = 6
    peak, running, lock = [0], [0], threading.Lock()
    release = threading.Event()

    def build_one(directive, dest_root):
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
            low[0] = True               # memory runs short once the first one starts
        release.wait(2)
        with lock:
            running[0] -= 1

    class CB:
        def on_workers(self, n, r):
            pass

        def on_packing(self, done, total, names):
            pass

    packing = [(CreateBSADirective(to=f"M/{i}.ba2", size=i), None) for i in range(5)]
    threading.Timer(0.3, release.set).start()
    wi._pack_archives(packing, build_one, c, type("I", (), {"concurrency": 1})(),
                      threading.Event(), CB(), lambda m: None)
    assert peak[0] == 1 and c.reason == "memory"


def test_packing_holds_an_archive_back_when_the_drive_cant_fit_it():
    from Utils.wabbajack.wabbajack_manifest import CreateBSADirective
    from Utils.wabbajack.wabbajack_workers import MIN_FREE_DISK_BYTES

    # Room for one 3 GB archive above the floor, not two.
    c = WorkerController("4", cpus=16, disk_paths=["/staging"], memory=lambda: PLENTY,
                         disk_free=lambda p: MIN_FREE_DISK_BYTES + 4 * GB, clock=Clock())
    peak, running, lock = [0], [0], threading.Lock()

    def build_one(directive, dest_root):
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        threading.Event().wait(0.05)
        with lock:
            running[0] -= 1

    class CB:
        def on_workers(self, n, r):
            pass

        def on_packing(self, done, total, names):
            pass

    packing = [(CreateBSADirective(to=f"M/{i}.ba2", size=3 * GB), None) for i in range(3)]
    wi._pack_archives(packing, build_one, c, type("I", (), {"concurrency": 1})(),
                      threading.Event(), CB(), lambda m: None)
    assert peak[0] == 1


def test_packing_reserves_memory_for_each_archive_before_it_allocates(tmp_path):
    """Two archives whose biggest files need more memory together than there
    is: the second waits, though memory reads as plenty when it is checked."""
    from Utils.wabbajack.wabbajack_manifest import CreateBSADirective
    from Utils.wabbajack.wabbajack_workers import MIN_FREE_RAM_BYTES

    def archive(i, big):
        temp = f"t{i}"
        (tmp_path / temp / "textures").mkdir(parents=True)
        with open(tmp_path / temp / "textures" / "big.dds", "wb") as fh:
            fh.truncate(big)                                    # sparse: no real data
        return CreateBSADirective(to=f"M/{i}.ba2", temp_id=temp, size=1,
                                  raw={"FileStates": [{"Path": "textures\\big.dds", "Index": 0}]})

    # 4 GB above the floor; each archive's 1 GB file needs about 3 GB.
    c = WorkerController("4", cpus=16, disk_paths=[], clock=Clock(),
                         memory=lambda: (MIN_FREE_RAM_BYTES + 4 * GB, 4 * GB),
                         disk_free=lambda p: 500 * GB)
    peak, running, lock = [0], [0], threading.Lock()

    def build_one(directive, dest_root):
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        threading.Event().wait(0.05)
        with lock:
            running[0] -= 1

    class CB:
        def on_workers(self, n, r):
            pass

        def on_packing(self, done, total, names):
            pass

    packing = [(archive(i, GB), None) for i in range(3)]
    wi._pack_archives(packing, build_one, c, type("I", (), {"concurrency": 1})(),
                      threading.Event(), CB(), lambda m: None, bsa_root=tmp_path)
    assert peak[0] == 1


def _writers(tmp_path):
    import os

    from Utils.archives.ba2_writer import (
        Ba2Chunk, Ba2GeneralEntry, Ba2TextureEntry, write_ba2_entries)
    from Utils.archives.bsa_writer import BsaEntry, write_bsa_entries

    n = 8 << 20
    blob = tmp_path / "big.bin"
    blob.write_bytes(os.urandom(n))           # incompressible: the worst case
    dds = tmp_path / "big.dds"
    head = bytearray(148)
    head[:4], head[84:88] = b"DDS ", b"DX10"
    dds.write_bytes(bytes(head) + os.urandom(n))
    out = tmp_path / "out"

    def tex():
        return [Ba2TextureEntry("t/big.dds", dds, height=2048, width=1024, num_mips=1,
                                dxgi_format=71, chunks=(Ba2Chunk(n, 0, 0, True),))]
    return n, {
        "BSA zlib": lambda: write_bsa_entries(out, [BsaEntry("a/big.bin", blob, True)],
                                              version=104, archive_flags=0x107, file_flags=0),
        "BSA LZ4": lambda: write_bsa_entries(out, [BsaEntry("a/big.bin", blob, True)],
                                             version=105, archive_flags=0x107, file_flags=0),
        "BA2 GNRL zlib": lambda: write_ba2_entries(
            out, [Ba2GeneralEntry("a/big.bin", blob, True)], archive_type="GNRL"),
        "BA2 GNRL LZ4": lambda: write_ba2_entries(
            out, [Ba2GeneralEntry("a/big.bin", blob, True)], archive_type="GNRL",
            version=3, compression=3),
        "BA2 DX10 zlib": lambda: write_ba2_entries(out, tex(), archive_type="DX10"),
        "BA2 DX10 LZ4": lambda: write_ba2_entries(out, tex(), archive_type="DX10",
                                                  version=3, compression=3),
    }


def test_pack_memory_factor_covers_every_writer(tmp_path):
    """Packing reserves _PACK_MEMORY_FACTOR x an archive's biggest file before
    starting it; no writer may use more than that for one file."""
    import tracemalloc

    n, writers = _writers(tmp_path)
    for label, write in writers.items():
        tracemalloc.start()
        try:
            write()
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert peak < wi._pack_memory(n, 1), f"{label}: {peak / n:.2f}x"
        assert peak < wi._PACK_MEMORY_FACTOR * n, f"{label}: {peak / n:.2f}x"


def test_pack_memory_covers_many_small_files(tmp_path):
    """Tiny files: the compressor's state and the archive's per-file tables
    are what count, not 4x the biggest file."""
    import os
    import tracemalloc

    from Utils.archives.ba2_writer import Ba2GeneralEntry, write_ba2_entries
    from Utils.archives.bsa_writer import BsaEntry, write_bsa_entries

    files = []
    for i in range(3000):
        p = tmp_path / "in" / "meshes" / "some" / "longish" / "folder" / f"file_{i:06d}.nif"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(os.urandom(256))
        files.append((f"meshes/some/longish/folder/file_{i:06d}.nif", p))
    writers = {
        "BSA zlib": lambda: write_bsa_entries(
            tmp_path / "o.bsa", [BsaEntry(r, p, True) for r, p in files],
            version=104, archive_flags=0x107, file_flags=0),
        "BSA LZ4": lambda: write_bsa_entries(
            tmp_path / "o.bsa", [BsaEntry(r, p, True) for r, p in files],
            version=105, archive_flags=0x107, file_flags=0),
        "BA2 zlib": lambda: write_ba2_entries(
            tmp_path / "o.ba2", [Ba2GeneralEntry(r, p, True) for r, p in files],
            archive_type="GNRL"),
        "BA2 LZ4": lambda: write_ba2_entries(
            tmp_path / "o.ba2", [Ba2GeneralEntry(r, p, True) for r, p in files],
            archive_type="GNRL", version=3, compression=3),
    }
    budget = wi._pack_memory(256, len(files))
    for label, write in writers.items():
        tracemalloc.start()
        try:
            write()
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert peak < budget, f"{label}: {peak} of {budget}"


def test_pack_memory_covers_texture_chunks(tmp_path):
    """A texture's record holds one entry per chunk (265 bytes measured): a
    cube map has one per face and mip, so 48 is no stretch, and the per-file
    share alone doesn't cover that."""
    import os
    import tracemalloc

    from Utils.wabbajack.wabbajack_bsa import build_archive, input_sizes
    from Utils.wabbajack.wabbajack_manifest import parse_directive

    head = bytearray(148)
    head[:4], head[84:88] = b"DDS ", b"DX10"
    states = []
    for i in range(2000):
        p = tmp_path / "t1" / "textures" / "some" / "longish" / f"tex_{i:06d}.dds"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(bytes(head) + os.urandom(16 * 48))
        states.append({
            "$type": "BA2DX10Entry", "Index": i,
            "Path": f"textures\\some\\longish\\tex_{i:06d}.dds",
            "Height": 4, "Width": 4, "NumMips": 8, "PixelFormat": 71, "ChunkHdrLen": 24,
            "TileMode": 8, "IsCubeMap": 0,
            "Chunks": [{"FullSz": 16, "StartMip": c % 8, "EndMip": c % 8, "Compressed": True}
                       for c in range(48)]})
    for version, compression in ((1, 0), (3, 3)):
        d = parse_directive({
            "$type": "CreateBSA", "To": "x.ba2", "TempID": "t1", "Hash": "0", "Size": 0,
            "State": {"$type": "BA2State, Compression.BSA", "Version": version, "Type": 1,
                      "HasNameTable": True, "Compression": compression},
            "FileStates": states})
        sizes = input_sizes(d, tmp_path)
        assert sizes == (148 + 16 * 48, 2000, 96000)
        tracemalloc.start()
        try:
            build_archive(d, tmp_path, tmp_path / "out.ba2")
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert peak < wi._pack_memory(*sizes), f"v{version}: {peak} of {wi._pack_memory(*sizes)}"


def test_size_estimate_never_raises_on_a_malformed_archive_entry(tmp_path):
    """The estimate runs in the scheduler, before the build: a bad entry must
    reach build_archive, which fails that one archive, not stop the install."""
    from Utils.wabbajack.wabbajack_bsa import ArchiveBuildError, build_archive, input_sizes
    from Utils.wabbajack.wabbajack_manifest import parse_directive

    (tmp_path / "t1").mkdir()
    (tmp_path / "t1" / "a.dds").write_bytes(b"x" * 10)
    d = parse_directive({
        "$type": "CreateBSA", "To": "x.ba2", "TempID": "t1", "Hash": "0", "Size": 0,
        "State": {"$type": "BA2State, Compression.BSA", "Version": 1, "Type": 1},
        "FileStates": [{"Index": "first", "Path": "a.dds", "Chunks": 5},
                       {"Index": 1, "Path": "b\x00.dds", "Chunks": {"x": 1}},
                       "not a dict", {"Index": 2, "Path": None,
                                      "Chunks": [{"FullSz": 1}, {"FullSz": 2}]}]})
    assert input_sizes(d, tmp_path) == (10, 3, 2)
    d.raw["FileStates"] = "garbage"
    assert input_sizes(d, tmp_path) == (0, 0, 0)
    d.raw["FileStates"] = [{"Path": "a.dds"}]
    d.temp_id = 5                                   # TempID as a number
    assert input_sizes(d, tmp_path) == (0, 1, 0)
    d.raw = None
    assert input_sizes(d, tmp_path) == (0, 0, 0)
    d.raw, d.temp_id, d.size = {"FileStates": []}, "t1", "big"   # Size that isn't a number

    reports = []

    def build_one(directive, dest_root):
        try:
            build_archive(directive, tmp_path, tmp_path / "out.ba2")
        except ArchiveBuildError as exc:            # nothing else may come out
            reports.append(str(exc))

    class CB:
        def on_workers(self, n, r):
            pass

        def on_packing(self, done, total, names):
            pass

    c, _ = _ctl("2")
    wi._pack_archives([(d, None)], build_one, c, type("I", (), {"concurrency": 1})(),
                      threading.Event(), CB(), lambda m: None, bsa_root=tmp_path)
    assert len(reports) == 1


@pytest.mark.parametrize("file_state", [
    {"Index": "first", "Path": "a.dds"},
    {"Index": 0, "Path": "a.dds", "Chunks": 5},
    {"Index": 0, "Path": "a.dds", "Height": "tall", "Chunks": [{"FullSz": 1}]},
    {"Index": 0, "Path": "a.dds", "Chunks": [{"FullSz": "x"}]},
    {"Index": 0, "Path": "a.dds", "Chunks": ["not a chunk"]},
])
def test_a_malformed_archive_description_fails_that_archive_only(tmp_path, file_state):
    _expect_failed_archive(tmp_path, [file_state])


@pytest.mark.parametrize("file_states", [
    [{"Index": 0, "Path": "a.dds", "Chunks": [{"FullSz": 200}]}, "not an entry"],
    [{"Index": 0, "Path": "a.dds", "Chunks": [{"FullSz": 200}]}, None],
    {"0": {"Index": 0, "Path": "a.dds"}},
    "garbage",
])
def test_a_file_list_with_non_entries_fails_instead_of_building_short(tmp_path, file_states):
    """Skipping what isn't an entry would build the archive a file short and
    still report it built."""
    _expect_failed_archive(tmp_path, file_states)


def _expect_failed_archive(tmp_path, file_states):
    from Utils.wabbajack.wabbajack_bsa import ArchiveBuildError, build_archive
    from Utils.wabbajack.wabbajack_manifest import parse_directive

    (tmp_path / "t1").mkdir()
    (tmp_path / "t1" / "a.dds").write_bytes(b"DDS " + bytes(200))
    d = parse_directive({
        "$type": "CreateBSA", "To": "x.ba2", "TempID": "t1", "Hash": "0", "Size": 0,
        "State": {"$type": "BA2State, Compression.BSA", "Version": 1, "Type": 1},
        "FileStates": file_states})
    with pytest.raises(ArchiveBuildError):
        build_archive(d, tmp_path, tmp_path / "out.ba2")
    assert not (tmp_path / "out.ba2").exists()
