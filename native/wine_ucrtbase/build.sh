#!/usr/bin/env bash
# Build the Wine DLL used by the ParallaxR overlay. An existing Wine tarball
# can be passed as the first argument for a local or offline build.
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo_dir="$(cd "$script_dir/../.." && pwd)"
output_dir="$(realpath -m "${WINE_OUTPUT_DIR:-$repo_dir/src/wrappers}")"
source "$script_dir/source.env"

build_dir="$(mktemp -d)"
trap 'rm -rf "$build_dir"' EXIT

archive="${1:-$build_dir/wine-$WINE_VERSION.tar.xz}"
archive="$(realpath -m "$archive")"
if [ "$#" -eq 0 ]; then
    curl --fail --location --retry 3 "$WINE_URL" -o "$archive"
fi
printf '%s  %s\n' "$WINE_SHA256" "$archive" | sha256sum --check

tar -xf "$archive" -C "$build_dir"
source_dir="$build_dir/wine-$WINE_VERSION"
patch --batch --forward -d "$source_dir" -p1 < "$script_dir/complex.patch"

mkdir "$build_dir/build"
cd "$build_dir/build"
"$source_dir/configure" --enable-archs=x86_64 --disable-tests \
    --without-x --without-wayland --without-vulkan --without-freetype

target=dlls/ucrtbase/x86_64-windows/ucrtbase.dll
make -j"${WINE_BUILD_JOBS:-$(nproc)}" "$target"
x86_64-w64-mingw32-strip --strip-debug "$target"
install -Dm644 "$target" "$output_dir/ucrtbase.dll"
install -Dm644 "$source_dir/COPYING.LIB" "$output_dir/wine-COPYING.LIB"
install -Dm644 "$source_dir/libs/musl/COPYRIGHT" "$output_dir/wine-musl-COPYRIGHT"
