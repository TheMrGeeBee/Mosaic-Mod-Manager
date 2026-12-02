"""Collect sources and package provenance for the AppImage and Flatpak builds."""
from __future__ import annotations

import argparse
import csv
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import tomllib
from concurrent.futures import ThreadPoolExecutor
from email.parser import BytesParser
from pathlib import Path
from urllib.parse import quote, urlsplit

ROOT = Path(__file__).resolve().parents[2]
FLATPAK = ROOT / "flatpak/io.github.TheMrGeeBee.MosaicModManager.yml"


def download(url: str, dest: Path, sha256: str | None = None) -> str:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as directory:
        pending = Path(directory) / dest.name
        subprocess.run(
            ["curl", "-fLsS", "--connect-timeout", "20", "--max-time", "300",
             "--retry", "4", "-o", pending, url],
            check=True,
        )
        with pending.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if sha256 is not None and digest != sha256:
            raise ValueError(f"{url}: expected SHA-256 {sha256}, got {digest}")
        pending.replace(dest)
    return digest


def archive_license(archive: Path, name: str, dest: Path) -> None:
    with tarfile.open(archive, "r:*") as upstream:
        member = next(
            item for item in upstream if item.isfile()
            and "/".join(item.name.removeprefix("./").split("/")[1:]) == name
        )
        with upstream.extractfile(member) as source:
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("wb") as target:
                shutil.copyfileobj(source, target)


def copy_tool_notices(archive: Path, dest: Path) -> None:
    with tarfile.open(archive, "r:*") as upstream:
        for item in upstream:
            parts = item.name.split("/")[1:]
            if not item.isfile() or not parts or ".." in parts:
                continue
            if parts[0] != "licenses" and not (
                len(parts) == 1 and parts[0].upper().startswith(("LICENSE", "COPYING", "NOTICE"))
            ):
                continue
            target = dest.joinpath(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with upstream.extractfile(item) as source, target.open("wb") as stream:
                shutil.copyfileobj(source, stream)


def collect_libloot_crates(archive: Path, output: Path, licenses: Path) -> None:
    with tarfile.open(archive, "r:gz") as source:
        lock = next(item for item in source if item.name.count("/") == 1
                    and item.name.endswith("/Cargo.lock"))
        with source.extractfile(lock) as stream:
            packages = tomllib.loads(stream.read().decode())["package"]

    def collect(package: dict) -> None:
        name, version = package["name"], package["version"]
        if package["source"] != "registry+https://github.com/rust-lang/crates.io-index":
            raise ValueError(f"No source archive rule for {name}: {package['source']}")
        crate = f"{name}-{version}.crate"
        path = output / crate
        url = f"https://static.crates.io/crates/{name}/{crate}"
        download(url, path, package["checksum"])
        copy_tool_notices(path, licenses / f"{name}-{version}")

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(collect, (package for package in packages if "source" in package)))


def find_assignment(text: str, variable: str) -> str:
    match = re.search(rf"^{re.escape(variable)}=['\"]?([^'\"\n ]+)['\"]?$", text, re.M)
    if not match:
        raise ValueError(f"Missing package assignment {variable}")
    return match[1]


def prepare(output: Path, licenses: Path, *, appimage: bool, flatpak: bool) -> None:
    common = output / "common"
    wine_dir = ROOT / "native/wine_ucrtbase"
    settings = (wine_dir / "source.env").read_text()
    wine_url = find_assignment(settings, "WINE_URL")
    download(wine_url, common / Path(urlsplit(wine_url).path).name,
             find_assignment(settings, "WINE_SHA256"))
    shutil.copytree(
        wine_dir, common / "wine_ucrtbase", dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__"),
    )

    revision = (ROOT / "src/LOOT/libloot.rev").read_text().strip()
    if not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError(f"Invalid libloot revision: {revision}")
    source = common / f"libloot-{revision}.tar.gz"
    download(f"https://codeload.github.com/loot/libloot/tar.gz/{revision}", source)
    archive_license(source, "LICENSE", licenses / "libloot/LICENSE")
    collect_libloot_crates(source, common / "libloot-crates", licenses / "libloot/dependencies")
    shutil.copy2(ROOT / "src/LOOT/rebuild_libloot.sh", common)
    shutil.copy2(ROOT / "src/LOOT/libloot.rev", common)

    if appimage:
        recipe = (ROOT / "src/appimage/PKGBUILD").read_text()
        binary_url = find_assignment(recipe, "_seven_zip_url")
        source_url = binary_url.replace("-linux-x64.tar.xz", "-src.tar.xz")
        download(
            source_url, output / "appimage" / Path(urlsplit(source_url).path).name,
            find_assignment(recipe, "_seven_zip_source_sha256"),
        )
        zenity = find_assignment(recipe, "_zenity_version")
        source = output / "appimage" / f"zenity-rs-{zenity}.tar.gz"
        download(f"https://codeload.github.com/QaidVoid/zenity-rs/tar.gz/refs/tags/{zenity}", source)
        archive_license(source, "LICENSE", licenses / "zenity-rs/LICENSE")

    if flatpak:
        from yaml import safe_load

        # The Flatpak recipe verifies these same bytes during its build.
        manifest = safe_load(FLATPAK.read_text())
        for module in manifest["modules"]:
            if not isinstance(module, dict) or module["name"] not in {
                "sevenzip", "unrar", "cabextract"
            }:
                continue
            spec, = module["sources"]
            url = spec["url"]
            dest = output / "flatpak" / Path(urlsplit(url).path).name
            mirrors = [url, *spec.get("mirror-urls", [])]
            for mirror in mirrors:
                try:
                    download(mirror, dest, spec["sha256"])
                    break
                except subprocess.CalledProcessError:
                    if mirror == mirrors[-1]:
                        raise


def pypi_sources(root: Path, output: Path, *, vendor_only: bool) -> None:
    metadata = sorted(root.rglob("*.dist-info/METADATA"))
    if vendor_only:
        metadata = [path for path in metadata if "_vendor" in path.parts]
    if not metadata:
        raise ValueError(f"No bundled Python distribution metadata found in {root}")

    packages = {}
    for path in metadata:
        info = BytesParser().parsebytes(path.read_bytes(), headersonly=True)
        name, version = info["Name"], info["Version"]
        if not name or not version:
            raise ValueError(f"Missing package name or version in {path}")
        if not vendor_only and name.lower().startswith(("pyside6", "shiboken6")):
            # The BaseApp commit identifies these independently of PyPI.
            continue
        license_text = info["License-Expression"] or info["License"] or ""
        packages[(name, version)] = " ".join(license_text.split())

    def collect(package: tuple[str, str]) -> tuple[str, ...]:
        name, version = package
        project = f"https://pypi.org/pypi/{quote(name, safe='')}/{quote(version, safe='')}/json"
        with tempfile.TemporaryDirectory() as directory:
            details = Path(directory) / "pypi.json"
            download(project, details)
            release = json.loads(details.read_bytes())
        source = next((file for file in release["urls"] if file["packagetype"] == "sdist"), None)
        if source is None:
            raise ValueError(f"No PyPI source distribution for {name} {version}")
        checksum = source["digests"]["sha256"]
        filename = Path(source["filename"]).name
        download(source["url"], output / "python" / filename, checksum)
        return name, version, packages[package], source["url"], checksum

    with (output / "python-sources.tsv").open("w", newline="") as stream:
        index = csv.writer(stream, delimiter="\t")
        index.writerow(("package", "version", "license", "source", "sha256"))
        with ThreadPoolExecutor(max_workers=8) as pool:
            index.writerows(pool.map(collect, sorted(packages)))


def package_fields(path: Path) -> dict[str, list[str]]:
    return {
        lines[0].strip("%"): lines[1:]
        for block in path.read_text().split("\n\n")
        if (lines := block.splitlines())
    }


def record_arch(root: Path, output: Path, license_dir: Path) -> None:
    host_paths = set()
    shared_libraries = set()
    for path in root.rglob("*"):
        if not (path.is_file() or path.is_symlink()):
            continue
        relative = path.relative_to(root)
        if relative.parts[0] in ("bin", "lib", "lib64", "share"):
            host_paths.add(f"usr/{relative}")
        if relative.parts[:2] == ("shared", "bin"):
            host_paths.add(f"usr/bin/{path.name}")
        if relative.parts[0] == "lib" and ".so" in path.name:
            # quick-sharun flattens libraries and renames some symlink targets.
            shared_libraries.add(path.name)
    database = Path(subprocess.check_output(["pacman-conf", "DBPath"], text=True).strip())
    pkgforge_repo = "pkgforge-dev/archlinux-pkgs-debloated"
    pkgforge_url = f"https://github.com/{pkgforge_repo}"
    pkgforge_revision = output / "pkgforge-revision.txt"
    if pkgforge_revision.is_file() and (refs := pkgforge_revision.read_text().splitlines()):
        # ls-remote prints the peeled commit last for an annotated tag.
        revision = refs[-1].split()[0]
        pkgforge_url += f"/tree/{revision}"
        download(f"https://codeload.github.com/{pkgforge_repo}/tar.gz/{revision}",
                 output / f"pkgforge-recipes-{revision}.tar.gz")
    with (output / "pacman-Q.txt").open("w") as stream:
        subprocess.run(["pacman", "-Q"], stdout=stream, check=True)

    with (output / "arch-package-sources.tsv").open("w", newline="") as stream:
        index = csv.writer(stream, delimiter="\t")
        index.writerow(("package", "version", "base", "license", "packager", "packaging source"))
        for entry in sorted((database / "local").iterdir()):
            if not (entry / "files").is_file():
                continue
            files = set(package_fields(entry / "files").get("FILES", []))
            owns_library = any(
                path.startswith("usr/lib/") and path.rsplit("/", 1)[-1] in shared_libraries
                for path in files
            )
            if not (files & host_paths or owns_library):
                continue
            pkg = package_fields(entry / "desc")
            name, = pkg["NAME"]
            version, = pkg["VERSION"]
            base, = pkg.get("BASE", [name])
            packager = " ".join(pkg.get("PACKAGER", []))
            if name == "mosaic-mod-manager":
                continue
            if (
                "pkgforge" in packager.lower()
                or base.endswith(("-mini", "-nano"))
                or (pkgforge_revision.is_file() and base in {"icu", "libxml2", "mesa", "qt6-base"})
            ):
                recipe = pkgforge_url
            else:
                tag = quote(version.replace(":", "-", 1).replace("~", "."), safe="")
                recipe = f"https://gitlab.archlinux.org/archlinux/packaging/packages/{base}/-/tree/{tag}"
            index.writerow((name, version, base, " ".join(pkg.get("LICENSE", [])), packager, recipe))
            notices = Path("/usr/share/licenses") / name
            if notices.is_dir():
                shutil.copytree(notices, license_dir / "Arch" / name, dirs_exist_ok=True)


def record_appimage_tools(output: Path, licenses: Path) -> None:
    executable = shutil.which("quick-sharun")
    if not executable:
        raise ValueError("quick-sharun is required to identify the AppImage runtime sources")
    script = Path(executable)
    shutil.copy2(script, output / "quick-sharun.sh")
    link = re.compile(
        r"^(SHARUN_LINK|APPIMAGETOOL_LINK|CROSS_LIBC_DLOPEN_LINK)=\$\{\w+:-"
        r"(https://github\.com/([^/]+/([^/]+))/releases/download/([^/]+)/[^}]+)\}",
        re.M,
    )
    inputs = link.findall(script.read_text())
    if not {"SHARUN_LINK", "APPIMAGETOOL_LINK"} <= {row[0] for row in inputs}:
        raise ValueError(f"{script} does not expose the expected runtime release pins")
    with (output / "appimage-tools.tsv").open("w", newline="") as stream:
        index = csv.writer(stream, delimiter="\t")
        index.writerow(("tool", "tag", "binary", "source", "sha256"))
        for variable, default, repo, name, tag in inputs:
            binary = default.replace("$APPIMAGE_ARCH", "x86_64")
            override = os.environ.get(variable)
            if override and override != binary:
                raise ValueError(f"{variable} overrides the recorded release: {override}")
            url = f"https://codeload.github.com/{repo}/tar.gz/refs/tags/{tag}"
            archive = output / "tools" / f"{name}-{tag}.tar.gz"
            checksum = download(url, archive)
            copy_tool_notices(archive, licenses / name)
            index.writerow((name, tag, binary, url, checksum))
            if name == "appimagetool":
                index.writerow(record_uruntime(archive, output, licenses))


def record_uruntime(archive: Path, output: Path, licenses: Path) -> tuple[str, ...]:
    # appimagetool's pinned runtime is embedded in the final AppImage.
    with tarfile.open(archive, "r:gz") as source:
        pins = next(item for item in source if item.name.endswith("/src/pinned.rs"))
        with source.extractfile(pins) as stream:
            config = stream.read().decode()
    runtime = re.search(
        r'URUNTIME_URL_TEMPLATE: &str =\s*"'
        r'(https://github\.com/(VHSgunzo/uruntime)/releases/download/([^/]+)/[^"]+)"',
        config,
    )
    if not runtime:
        raise ValueError(f"{archive} does not identify its embedded uruntime")
    binary, repo, tag = runtime.groups()
    binary = binary.replace("{arch}", "x86_64")
    if (override := os.environ.get("URUNTIME_LINK")) and override != binary:
        raise ValueError(f"URUNTIME_LINK overrides the recorded release: {override}")
    url = f"https://codeload.github.com/{repo}/tar.gz/refs/tags/{tag}"
    source_archive = output / "tools" / f"uruntime-{tag}.tar.gz"
    checksum = download(url, source_archive)
    copy_tool_notices(source_archive, licenses / "uruntime")
    return "uruntime", tag, binary, url, checksum


def write_page(path: Path, title: str, content: str) -> None:
    heading = html.escape(title)
    path.write_text(
        f'<!doctype html>\n<html lang="en"><meta charset="utf-8">\n'
        f'<title>{heading}</title>\n<h1>{heading}</h1>\n{content}\n</html>\n'
    )


def publish_pages_source(root: Path, archive: Path) -> None:
    run = f'{os.environ["GITHUB_RUN_ID"]}-{os.environ["GITHUB_RUN_ATTEMPT"]}'
    repo = os.environ["GITHUB_REPOSITORY"]
    commit = os.environ["GITHUB_SHA"]
    ref = os.environ["GITHUB_REF"]
    tag = os.environ["GITHUB_REF_NAME"]
    label = tag if ref.startswith("refs/tags/") else commit
    directory = root / run
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "label.txt").write_text(label)
    mosaic = f"https://github.com/{repo}/archive/{commit}.tar.gz"
    links = [f'<li><a href="{mosaic}">Mosaic source</a></li>']

    if os.environ.get("GITHUB_EVENT_NAME") == "push" and ref.startswith("refs/tags/v"):
        url = f"https://github.com/{repo}/releases/download/{quote(tag, safe='')}/{archive.name}"
        links.append(f'<li><a href="{url}">Matching bundled sources</a></li>')
    else:
        # A rehearsal build can have no GitHub release. Keep its actual
        # sources on Pages. Git cannot accept individual files over 100 MiB.
        max_part = 90 * 1024 * 1024
        if archive.stat().st_size <= max_part:
            shutil.copy2(archive, directory)
            links.append(f'<li><a href="{archive.name}">Matching bundled sources</a></li>')
        else:
            with archive.open("rb") as stream:
                for number, chunk in enumerate(iter(lambda: stream.read(max_part), b""), 1):
                    part = f"{archive.name}.part{number:03}"
                    (directory / part).write_bytes(chunk)
                    links.append(f'<li><a href="{part}">Source archive part {number}</a></li>')
            links.append(
                f"<li>Join the downloaded parts with <code>cat {archive.name}.part* "
                f"&gt; {archive.name}</code>.</li>"
            )
    write_page(directory / "index.html", f"Mosaic sources for {label}",
               "<ul>\n" + "\n".join(links) + "\n</ul>")
    all_offers = []
    for path in sorted(root.glob("*/label.txt"), key=lambda path: path.parent.name, reverse=True):
        all_offers.append(
            f'<li><a href="{path.parent.name}/">{html.escape(path.read_text())}</a></li>'
        )
    write_page(root / "index.html", "Mosaic Flatpak sources",
               "<ul>\n" + "\n".join(all_offers) + "\n</ul>")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    prep = subparsers.add_parser("prepare")
    prep.add_argument("output", type=Path)
    prep.add_argument("licenses", type=Path)
    prep.add_argument("--appimage", action="store_true")
    prep.add_argument("--flatpak", action="store_true")
    pages = subparsers.add_parser("pages")
    pages.add_argument("output", type=Path)
    pages.add_argument("archive", type=Path)
    for target in ("appimage", "flatpak"):
        capture = subparsers.add_parser(target)
        capture.add_argument("payload", type=Path)
        capture.add_argument("output", type=Path)
        if target == "appimage":
            capture.add_argument("licenses", type=Path)

    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    if args.command == "prepare":
        prepare(args.output, args.licenses, appimage=args.appimage, flatpak=args.flatpak)
    elif args.command == "pages":
        publish_pages_source(args.output, args.archive)
    else:
        pypi_sources(args.payload, args.output, vendor_only=args.command == "appimage")
        if args.command == "appimage":
            record_arch(args.payload, args.output, args.licenses)
            record_appimage_tools(args.output, args.licenses)
        else:
            for manifest in (FLATPAK, FLATPAK.with_name("pypi-dependencies.yaml")):
                shutil.copy2(manifest, args.output)


if __name__ == "__main__":
    main()
