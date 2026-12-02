# Wine ucrtbase for ParallaxR

Build the x86-64 DLL from the pinned Wine source with `bash native/wine_ucrtbase/build.sh`.
The build needs a C compiler, MinGW-w64, Bison, Flex, GNU Make, and patch.
Pass the Wine tarball as the first argument to build from a local copy.
The script writes the DLL and upstream license notices to `src/wrappers/`.

Run the export and behavior check with an installed Proton. The test
cross-compiles a Windows program and runs it against both DLLs using Mosaic's
overlay in separate temporary prefixes.

```bash
python3 native/wine_ucrtbase/test_complex.py \
    ~/.local/share/Steam/compatibilitytools.d/GE-Proton11-12-x86_64
```

By default the old DLL comes from its original commit in Git. For a source
archive without Git history, pass `--old /path/to/old/ucrtbase.dll`. The test
expects working implementations from the new DLL and reports where the old
DLL raised Wine's unimplemented-function exception.
