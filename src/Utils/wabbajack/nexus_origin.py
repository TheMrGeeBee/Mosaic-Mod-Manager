"""Where a Wabbajack profile's modlist came from on Nexus Mods.

Nexus lists Wabbajack modlists among its collections; one installed from there
(``MainWindow._install_wabbajack_collection``) records the collection's slug,
revision and game domain in the profile's ``wabbajack_modlist`` info, so the
update check can ask Nexus whether a newer revision is out. Profiles installed
before that was recorded are recognised by the file the list was installed
from, which is named ``nexus_<slug>_rev<N>.wabbajack``.
"""

from __future__ import annotations

import re
from pathlib import Path

_FILE_RE = re.compile(r"^nexus_(?P<slug>[A-Za-z0-9]+)_rev(?P<rev>\d+)\.wabbajack$")


def nexus_modlist_path(folder: "str | Path", slug: str, revision: "int | None") -> Path:
    return Path(folder) / f"nexus_{slug}_rev{revision or 'latest'}.wabbajack"


def nexus_origin(info: "dict | None") -> "dict | None":
    """``{"slug", "revision", "domain"}`` for a profile's ``wabbajack_modlist``
    info (``profile_state.read_wabbajack_modlist_info``), or None when the
    list didn't come from Nexus. ``domain`` is "" when only the file name
    told (the caller falls back to the game's Nexus domain)."""
    if not info:
        return None
    slug, rev = info.get("nexus_slug"), info.get("nexus_revision")
    if slug and rev:
        try:
            return {"slug": str(slug), "revision": int(rev),
                    "domain": str(info.get("nexus_domain") or "")}
        except (TypeError, ValueError):
            pass
    m = _FILE_RE.match(Path(str(info.get("source_file") or "")).name)
    if m:
        return {"slug": m["slug"], "revision": int(m["rev"]), "domain": ""}
    return None


def record_nexus_origin(profile_dir: "str | Path", slug: str, revision: int,
                        domain: str) -> None:
    """Add the Nexus collection the list was installed from to the profile's
    ``wabbajack_modlist`` info (written by the install)."""
    from Utils.profile.profile_state import (
        read_wabbajack_modlist_info,
        write_wabbajack_modlist_info,
    )
    info = dict(read_wabbajack_modlist_info(Path(profile_dir)) or {})
    info.update({"nexus_slug": slug, "nexus_revision": int(revision),
                 "nexus_domain": domain})
    write_wabbajack_modlist_info(Path(profile_dir), info)


def newer_revision(origin: "dict | None", latest: "int | None") -> bool:
    """Whether Nexus has a revision newer than the installed one."""
    return bool(origin and latest and int(latest) > int(origin["revision"]))
