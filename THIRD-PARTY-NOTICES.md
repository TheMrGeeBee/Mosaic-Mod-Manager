# Third-party notices

The packages include the following components under their upstream terms.
The release's source download identifies the exact build inputs for each
target, including package versions, source locations, and build recipes.
See [ATTRIBUTION.md](ATTRIBUTION.md) for material incorporated into Mosaic.

| Component | Package and version | License | Upstream source and modifications |
| --- | --- | --- | --- |
| libloot | Both packages, 0.29.8, pinned in `src/LOOT/libloot.rev` | GPL-3.0-or-later | [libloot](https://github.com/loot/libloot), built without Mosaic patches |
| Wine ucrtbase | Both packages, Wine 11.0 | LGPL-2.1-or-later, with the included musl notices | [Wine 11.0](https://dl.winehq.org/wine/source/11.0/wine-11.0.tar.xz), with Mosaic's [complex math patch](native/wine_ucrtbase/complex.patch) for ParallaxR. Build with `bash native/wine_ucrtbase/build.sh`. |
| 7-Zip | AppImage 26.00, Flatpak 25.01 | LGPL-2.1-or-later, with the upstream unRAR restriction on the affected code | [7-Zip](https://github.com/ip7z/7zip/releases), no Mosaic patches |
| UnRAR | Flatpak 7.1.9 | UnRAR license | [RARLAB source](https://www.rarlab.com/rar_add.htm), no Mosaic patches |
| cabextract | Flatpak 1.11 | GPL-2.0-or-later | [cabextract](https://www.cabextract.org.uk/), no Mosaic patches |
| zenity-rs | AppImage v0.3.3 | MIT | [zenity-rs](https://github.com/QaidVoid/zenity-rs/tree/v0.3.3), upstream binary |
| Qt, PySide6 and Shiboken | Arch packages in the AppImage, PySide BaseApp and KDE runtime in Flatpak | LGPL-3.0 and upstream component-specific terms | [Qt](https://code.qt.io/cgit/), [Qt for Python](https://code.qt.io/cgit/pyside/pyside-setup.git/), [PySide BaseApp](https://github.com/flathub/io.qt.PySide.BaseApp). No Mosaic patches. |
| Python | Arch Python in the AppImage, KDE runtime in Flatpak | PSF and bundled component terms | [CPython](https://github.com/python/cpython), no Mosaic patches |
| Mesa (mesa-mini) | AppImage, build-time Arch package | MIT and upstream component-specific terms | [Mesa](https://gitlab.freedesktop.org/mesa/mesa), using the package distributor's build |
| libarchive (bsdtar) | AppImage, build-time Arch package | BSD-2-Clause and upstream component-specific terms | [libarchive](https://github.com/libarchive/libarchive), no Mosaic patches |
| xdelta3 | AppImage, build-time package | See the Arch package's recorded license | [xdelta](https://github.com/jmacd/xdelta), no Mosaic patches |
| sharun and AppImage runtime | AppImage, versions selected by quick-sharun | See the upstream notices | [Anylinux-sharun](https://github.com/pkgforge-dev/Anylinux-sharun), [uruntime](https://github.com/VHSgunzo/uruntime), [pkgforge appimagetool and runtime inputs](https://github.com/pkgforge-dev/appimagetool) |
| Python dependencies | Both packages, resolved versions in the build source inventory | See the installed distribution metadata for each dependency | [PyPI](https://pypi.org/), no Mosaic source patches |

Flatpak runtimes and extensions installed separately are provided through
[Flathub](https://flathub.org/). Their source and license information is
available from the respective runtime or extension project.

The matching `sources-*.tar.gz` archive includes Mosaic's source, the
released Wine and libloot sources, target-specific upstream archives and
packaging records. The AppImage inventory records the matching Arch
package recipes and pkgforge changes. The Flatpak inventory records the
runtime and BaseApp commits used by the build. `SHA256SUMS` covers the
files in the archive.
