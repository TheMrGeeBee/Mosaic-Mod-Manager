"""Write a download beside its destination and put it in place only once
it is complete.

The downloaders used to open the destination itself, and their failure
cleanup deleted it. A cached archive of the same name -- a good one, kept
from an earlier run -- was then lost to any failed attempt, even a 404
before a byte arrived, without a trace. Now a failed or cancelled download
leaves only a ``.part`` it removes, and the cached copy is replaced (and the
replacement journalled, see ``Utils.cache_journal``) only by a finished one.
"""
from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path


def partial_path(dest: Path) -> Path:
    return dest.with_name(dest.name + ".part")


@contextmanager
def writing(dest: Path, reason: str = "Wabbajack: downloaded again over the cached copy"):
    """``with writing(dest) as fh:`` -- an open binary file for the download.
    On a clean exit it becomes ``dest``; on any exception (a cancel
    included) it is removed and ``dest`` is left as it was."""
    dest = Path(dest)
    part = partial_path(dest)
    try:
        with open(part, "wb") as fh:
            yield fh
    except BaseException:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    from Utils.cache_journal import changing
    with changing(dest, "overwritten", reason):
        os.replace(part, dest)
