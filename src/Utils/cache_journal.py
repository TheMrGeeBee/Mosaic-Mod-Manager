"""A permanent record of archives leaving the download cache.

Archives have gone missing from the cache with no trace (2026-11: a whole
batch, BLOODLINES_EXTREME_2.2.11.zip among them, sometime between 29 Nov and
2 Dec). Session logs say nothing, and several code paths delete or overwrite
cache files without logging. So:

* Mosaic's own code wraps each delete, move or overwrite of a cached
  archive in :func:`changing` (or calls :func:`note` for an overwrite that
  is certain): one journal line with the file, its size and why, written
  only once the change really happened.
* :func:`audit` compares the cache with a list of what was there last time
  (``download_cache_inventory.json``). An archive that disappeared or
  changed without a :func:`note` gets a line saying so and the window it
  happened in: something outside Mosaic did it (or a Mosaic path that
  doesn't note yet).

The journal is ``logs/download-cache-journal.log``: unlike a session log it
covers every session, so a loss noticed days later can still be traced. It
rolls over to ``.old`` at 2 MB.

Only archives are tracked, not the sidecar files beside them (``.fileid``,
``.meta``, ``.json`` ...) or Mosaic's temporary folders.
"""
from __future__ import annotations

import json
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

JOURNAL_NAME = "download-cache-journal.log"
INVENTORY_NAME = "download_cache_inventory.json"
_MAX_JOURNAL = 2 * 1024 * 1024
_MAX_DEPTH = 3          # root / game / file, and one folder below (e.g. wabbajack/)

# Not archives: sidecars, metadata and caches that live beside them.
_SKIP_SUFFIXES = {".fileid", ".meta", ".json", ".body", ".etag", ".modhold",
                  ".part", ".tmp", ".txt", ".download"}
_SKIP_DIR_PREFIXES = ("mosaic_", ".")
_SKIP_DIRS = {"gallery"}

_lock = threading.Lock()


def _logs_dir() -> Path:
    from Utils.config_paths import get_logs_dir
    return get_logs_dir()


def _inventory_path() -> Path:
    from Utils.config_paths import get_config_dir
    return get_config_dir() / INVENTORY_NAME


def _cache_root() -> Path:
    from Utils.config_paths import get_download_cache_dir
    return get_download_cache_dir()


def _tracked(path: Path) -> bool:
    return path.suffix.lower() not in _SKIP_SUFFIXES and not path.name.startswith(".")


def _rel(path: Path, root: Path) -> "str | None":
    try:
        return Path(os.path.abspath(path)).relative_to(os.path.abspath(root)).as_posix()
    except ValueError:
        return None


def _size_text(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"


def _write(lines: "list[str]") -> None:
    """Append ``lines`` to the journal (caller holds ``_lock``)."""
    if not lines:
        return
    path = _logs_dir() / JOURNAL_NAME
    try:
        if path.is_file() and path.stat().st_size > _MAX_JOURNAL:
            os.replace(path, path.with_name(path.name + ".old"))
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(path, "a", encoding="utf-8") as fh:
            for line in lines:
                fh.write(f"[{stamp}]  {line}\n")
    except OSError:
        pass


def _load_inventory() -> dict:
    try:
        data = json.loads(_inventory_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_inventory(data: dict) -> None:
    path = _inventory_path()
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _describe(path: Path) -> "tuple[str, int] | None":
    """``(path relative to the cache, size)`` of a tracked cached archive,
    else None (outside the cache, a sidecar, missing)."""
    try:
        rel = _rel(path, _cache_root())
        if rel is None or not _tracked(path) or not path.is_file():
            return None
        return rel, path.stat().st_size
    except Exception:
        return None


def _record(path: Path, info: "tuple[str, int]", action: str, reason: str, log) -> None:
    try:
        rel, size = info
        line = f"{action.upper()}  {rel}  ({_size_text(size)})  -- {reason}"
        with _lock:
            _write([line])
            inventory = _load_inventory()
            files = inventory.get("files")
            if isinstance(files, dict) and files.pop(rel, None) is not None:
                _save_inventory(inventory)
        if log is not None:
            log(f"Download cache: {action} {path.name} ({reason})")
    except Exception:
        pass


def note(path: "str | Path", action: str, reason: str, *, log=None) -> None:
    """Record at once that the cached file *path* is being *action*-ed
    (``overwritten``) because of *reason*: for a change already certain to
    happen, like opening it for writing. For a removal or a move, which
    can fail, use :func:`changing`. A no-op for a path outside the download
    cache, a sidecar or a missing file. Never raises."""
    path = Path(path)
    info = _describe(path)
    if info is not None:
        _record(path, info, action, reason, log)


@contextmanager
def changing(path: "str | Path", action: str, reason: str, *, log=None):
    """``with changing(path, "removed", reason): <delete or move it>`` --
    the journal line is written only for what actually happened: a removal
    or move once *path* is gone, an ``overwritten`` once the block finished
    without an error. A failed attempt leaves no line, and the next
    :func:`audit` still tracks the file."""
    path = Path(path)
    info = _describe(path)
    ok = False
    _begin([info])
    try:
        yield
        ok = True
    finally:
        try:
            if info is not None:
                done = ok if action == "overwritten" else not path.exists()
                if done:
                    _record(path, info, action, reason, log)
        finally:
            _end([info])


@contextmanager
def changing_folder(folder: "str | Path", action: str, reason: str, *, log=None):
    """:func:`changing` for every tracked archive under *folder* (a whole
    game's cache being cleared): each one that is gone afterwards is
    recorded."""
    try:
        before = [(p, _describe(p)) for p in _scan(Path(folder), depth=_MAX_DEPTH)]
    except Exception:
        before = []
    _begin([info for _p, info in before])
    try:
        yield
    finally:
        try:
            for path, info in before:
                if info is not None and not path.exists():
                    _record(path, info, action, reason, log)
        finally:
            _end([info for _p, info in before])


@contextmanager
def open_for_overwrite(path: "str | Path", reason: str, *, log=None):
    """``open(path, "wb")``, journalling the overwrite of a cached archive
    once the open (which empties it) has succeeded."""
    path = Path(path)
    info = _describe(path)
    _begin([info])          # in flight for the whole write: no audit calls it CHANGED
    try:
        with open(path, "wb") as fh:
            if info is not None:
                _record(path, info, "overwritten", reason, log)
            yield fh
    finally:
        _end([info])


# Files a changing() block is working on: an audit in between the change and
# its journal line must not call them vanished.
_inflight: "dict[str, int]" = {}


def _begin(infos) -> None:
    with _lock:
        for info in infos:
            if info is not None:
                _inflight[info[0]] = _inflight.get(info[0], 0) + 1


def _end(infos) -> None:
    with _lock:
        for info in infos:
            if info is not None:
                left = _inflight.get(info[0], 1) - 1
                if left > 0:
                    _inflight[info[0]] = left
                else:
                    _inflight.pop(info[0], None)


def _scan(folder: Path, depth: int):
    try:
        entries = list(os.scandir(folder))
    except OSError:
        return
    for entry in entries:
        try:
            if entry.is_dir(follow_symlinks=False):
                if depth > 1 and not entry.name.startswith(_SKIP_DIR_PREFIXES) \
                        and entry.name not in _SKIP_DIRS:
                    yield from _scan(Path(entry.path), depth - 1)
            elif entry.is_file(follow_symlinks=False) and _tracked(Path(entry.name)):
                yield Path(entry.path)
        except OSError:
            continue


def snapshot(root: "Path | None" = None) -> "dict[str, list[int]]":
    """``{relative path: [size, mtime_ns]}`` of the archives in the cache."""
    root = Path(root) if root is not None else _cache_root()
    out: "dict[str, list[int]]" = {}
    for path in _scan(root, depth=_MAX_DEPTH):
        try:
            st = path.stat()
        except OSError:
            continue
        rel = _rel(path, root)
        if rel is not None:
            out[rel] = [st.st_size, st.st_mtime_ns]
    return out


def audit(when: str = "", *, log=None) -> "list[str]":
    """Compare the cache with the last list of its archives, journal what
    vanished or changed without a :func:`note`, and save the new list.
    Returns the journal lines written. Never raises."""
    try:
        root = _cache_root()
        # Scanned under the lock: a removal journalled between the scan and
        # the save would otherwise be put back on the list by the stale scan
        # and reported as vanished next time.
        with _lock:
            current = snapshot(root)
            inventory = _load_inventory()
            before = inventory.get("files")
            same_root = inventory.get("root") == os.path.abspath(root)
            since = inventory.get("time")
            lines: "list[str]" = []
            if isinstance(before, dict) and same_root:
                window = (f"between {time.strftime('%Y-%m-%d %H:%M', time.localtime(since))}"
                          f" and now" if isinstance(since, (int, float)) else "since last check")
                tag = f" [{when}]" if when else ""
                for rel, (size, _mtime) in sorted(before.items()):
                    if rel in _inflight:
                        continue        # journalled by its changing() block
                    if rel not in current:
                        lines.append(f"VANISHED  {rel}  ({_size_text(size)})  -- no Mosaic "
                                     f"record of removing it, {window}{tag}")
                    elif current[rel][0] != size:
                        lines.append(f"CHANGED  {rel}  ({_size_text(size)} -> "
                                     f"{_size_text(current[rel][0])})  -- no Mosaic record "
                                     f"of changing it, {window}{tag}")
            # A file Mosaic is changing right now is listed as it was before
            # (or not at all), never mid-change: its block journals the outcome.
            for rel in _inflight:
                if isinstance(before, dict) and rel in before:
                    current[rel] = before[rel]
                else:
                    current.pop(rel, None)
            _write(lines)
            _save_inventory({"root": os.path.abspath(root), "time": time.time(),
                             "files": current})
        if log is not None and lines:
            log(f"Download cache: {len(lines)} archive(s) disappeared or changed with no "
                f"record of Mosaic doing it; see {_logs_dir() / JOURNAL_NAME}")
        return lines
    except Exception:
        return []
