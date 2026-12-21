"""Archives a mod install of the user's own still needs (toolkit-neutral).

A collection install deletes the archives it is done with, and a cancel those it
downloaded. A mod being installed or updated by hand at the same time can use the
very same file from the cache, so whatever is fetched or queued for such an
install is claimed here first, and a collection install only deletes archives
through :func:`remove_unclaimed`. A claim lasts until Mosaic deletes the archive
for another reason, or closes.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Callable

_lock = threading.RLock()       # (remove may release)
_claimed: "set[Path]" = set()


def claim(path: "Path | str") -> bool:
    """Keep *path* from collection installs. False when it is already gone."""
    path = Path(path).resolve()
    with _lock:
        _claimed.add(path)
        return path.is_file()


def release(path: "Path | str") -> None:
    with _lock:
        _claimed.discard(Path(path).resolve())


def remove_unclaimed(path: "Path | str", remove: "Callable[[], None]") -> bool:
    """Call *remove* unless *path* is claimed; it can't be claimed meanwhile."""
    path = Path(path).resolve()
    with _lock:
        if path in _claimed:
            return False
        remove()
        return True
