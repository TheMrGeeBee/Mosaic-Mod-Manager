"""Compare the old and rebuilt DLLs in independent ParallaxR Proton overlays."""
from __future__ import annotations

import argparse
import math
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
OLD_COMMIT = "eb060b2eb75a66159b873c0535e1a63d84a9859c"
COMPLEX_MATH = "cabs carg ccos cexp cimag clog cpow cproj creal csin csqrt".split()
FUNCTIONS = [name + suffix for name in COMPLEX_MATH for suffix in ("", "f", "l")]
FUNCTIONS += ["_Cbuild", "_FCbuild", "_LCbuild", "_FCmulcc", "_FCmulcr"]
EXPORT = re.compile(r"^\s*\[\s*\d+\]\s+\+base\[\s*(\d+)\]\s+[\da-f]+\s+(\w+)\s*$", re.M)
ORDINAL = re.compile(r"^\s*\[\s*\d+\]\s+\+base\[\s*(\d+)\].* (?:Export|Forwarder) RVA", re.M)


def exports(dll: Path) -> tuple[dict[str, int], set[int]]:
    table = subprocess.check_output(["objdump", "-p", dll], text=True)
    names = {name: int(ordinal) for ordinal, name in EXPORT.findall(table)}
    if not names:
        raise ValueError(f"No named exports in {dll}")
    return names, set(map(int, ORDINAL.findall(table)))


def check_exports(old: Path, new: Path) -> None:
    old_exports, old_ordinals = exports(old)
    new_exports, new_ordinals = exports(new)
    missing = (old_exports.keys() | set(FUNCTIONS)) - new_exports.keys()
    moved = {
        name for name in old_exports.keys() & new_exports.keys()
        if old_exports[name] != new_exports[name]
    }
    if missing or moved or old_ordinals - new_ordinals:
        raise ValueError(
            f"Missing exports {sorted(missing)}, moved exports {sorted(moved)}, "
            f"missing ordinals {sorted(old_ordinals - new_ordinals)}"
        )
    print(f"Preserved {len(old_exports)} named exports and their ordinals.")


def run_overlay(
    temp: Path, proton: Path, dll: Path, program: Path, *, allow_stubs: bool = False
) -> dict[str, tuple[float, ...] | None]:
    sys.path.insert(0, str(REPO / "src"))
    from wrappers.parallaxr import _build_wine_overlay, _wine_overlay_loader

    temp.mkdir()
    (temp / "prefix").mkdir()
    with patch("wrappers.parallaxr.get_wine_prefixes_dir", return_value=temp):
        overlay = _build_wine_overlay(proton, dll)
    wine_name = "wine64" if (proton / "bin/wine64").is_file() else "wine"
    wine = _wine_overlay_loader(overlay, wine_name)
    env = {
        **os.environ,
        "WINEPREFIX": str(temp / "prefix"),
        "WINEDLLPATH": f"{overlay}/lib/vkd3d:{overlay}/lib/wine",
        "WINEDEBUG": os.environ.get("WINEDEBUG", "-all"),
        "WINEDLLOVERRIDES": "mscoree,mshtml,winemenubuilder.exe=",
        "XDG_CACHE_HOME": str(temp / "cache"),
    }
    server = overlay / "bin/wineserver"
    results = {}
    try:
        subprocess.run([server, "-p"], env=env, check=True, timeout=30)
        subprocess.run(
            [wine, "wineboot", "--init"], env=env, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, check=True, timeout=60,
        )
        for name in FUNCTIONS:
            # Wine services may inherit stdout and outlive the test process.
            with tempfile.TemporaryFile(mode="w+t", dir=temp) as log:
                run = subprocess.run(
                    [wine, program, name], env=env, stdout=log,
                    stderr=subprocess.STDOUT, timeout=60,
                )
                log.seek(0)
                output = log.read()
            if allow_stubs and run.returncode == 10 and "STUB" in output.splitlines():
                results[name] = None
                continue
            value = next((line for line in output.splitlines() if line.startswith("VALUE ")), "")
            if run.returncode not in ({0, 1} if allow_stubs else {0}) or not value:
                raise RuntimeError(f"{name} exited {run.returncode}\n{output}")
            results[name] = tuple(map(float, value.split()[1:]))
    finally:
        subprocess.run([server, "-k"], env=env, check=False, timeout=30)
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("proton", type=Path, help="Proton directory (or its files/ directory)")
    parser.add_argument("--old", type=Path, help="Old DLL. Defaults to the copy in Git history.")
    parser.add_argument("--new", type=Path, default=REPO / "src/wrappers/ucrtbase.dll")
    args = parser.parse_args()
    proton = args.proton.resolve()
    if (proton / "files").is_dir():
        proton /= "files"

    with tempfile.TemporaryDirectory(prefix="mosaic-ucrtbase-test-") as directory:
        temp = Path(directory)
        old = args.old.resolve() if args.old else temp / "old.dll"
        new = args.new.resolve()
        if not args.old:
            with old.open("wb") as stream:
                subprocess.run(
                    ["git", "-C", REPO, "show", f"{OLD_COMMIT}:src/wrappers/ucrtbase.dll"],
                    check=True, stdout=stream,
                )
        check_exports(old, new)

        program = temp / "complex.exe"
        subprocess.run(
            ["x86_64-w64-mingw32-gcc", "-std=c11", "-O2", HERE / "test_complex.c", "-o", program],
            check=True,
        )
        original = run_overlay(temp / "old", proton, old, program, allow_stubs=True)
        rebuilt = run_overlay(temp / "new", proton, new, program)
        for name in FUNCTIONS:
            before, after = original[name], rebuilt[name]
            print(f"{name:<9} old={before if before is not None else 'Wine stub'} new={after}")
            tolerance = 1e-6 if name.endswith("f") or name.startswith("_FC") else 1e-12
            if before is not None and not all(
                math.isclose(x, y, rel_tol=tolerance, abs_tol=tolerance)
                for x, y in zip(before, after, strict=True)
            ):
                if name == "cimag" and before == (3.0, 0.0) and after == (4.0, 0.0):
                    print("cimag: the historical DLL returned the real component")
                else:
                    raise ValueError(f"{name}: rebuilt DLL disagrees with the original")


if __name__ == "__main__":
    main()
