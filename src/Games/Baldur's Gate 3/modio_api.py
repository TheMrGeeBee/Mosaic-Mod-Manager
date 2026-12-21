"""
modio_api.py  (Baldur's Gate 3)

Minimal read-only client for the public mod.io REST API.  Used by BG3
update-checking, which only needs the per-mod file list and profile URL, and
by Quick Update, which also needs a specific file's download URL.
Requests route through ``resolve_ca_bundle()`` with a small session cache.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import requests

from Utils.app_log import app_log
from Utils.ca_bundle import resolve_ca_bundle

# mod.io retired api.mod.io in favour of per-game subdomains (enforced since
# 2025-01-01 — a bare api.mod.io call now returns 401 error_ref 11001,
# "deprecated api.mod.io domain", confirmed live 2026-08-29). The game
# subdomain needs the NUMERIC game id (name-id paths like /games/@baldursgate3
# still resolve fine underneath it — confirmed live — so _GAME stays as-is).
_GAME_ID = 6715
_API_ROOT = f"https://g-{_GAME_ID}.modapi.io/v1"
_GAME = "@baldursgate3"

# Cache mod_id -> (timestamp, list[ModioFile]) for the session.
_FILES_CACHE: dict[int, tuple[float, "list[ModioFile]"]] = {}
_CACHE_TTL = 600.0  # seconds


@dataclass
class ModioFile:
    """One released modfile from the mod.io files endpoint."""

    file_id: int = 0
    version: str = ""
    date_added: int = 0
    filesize: int = 0
    filesize_uncompressed: int = 0
    filename: str = ""
    md5: str = ""
    changelog: str = ""
    # The file's pre-signed direct-download URL (mod.io's "download" object) —
    # only present on a single-file fetch (get_file), not the bulk files list,
    # and expires at download_expires (unix timestamp).
    binary_url: str = ""
    download_expires: int = 0

    @classmethod
    def from_json(cls, d: dict) -> "ModioFile":
        dl = d.get("download") or {}
        return cls(
            file_id=int(d.get("id") or 0),
            version=str(d.get("version") or ""),
            date_added=int(d.get("date_added") or 0),
            filesize=int(d.get("filesize") or 0),
            filesize_uncompressed=int(d.get("filesize_uncompressed") or 0),
            filename=str(d.get("filename") or ""),
            md5=str((d.get("filehash") or {}).get("md5") or "").lower(),
            changelog=str(d.get("changelog") or ""),
            binary_url=str(dl.get("binary_url") or ""),
            download_expires=int(dl.get("date_expires") or 0),
        )


@dataclass
class ModioModSummary:
    """A mod's live file + page URL, from the batched mods endpoint."""

    mod_id: int = 0
    name: str = ""
    profile_url: str = ""
    latest_file_id: int = 0
    latest_version: str = ""
    latest_date_added: int = 0

    @classmethod
    def from_json(cls, d: dict) -> "ModioModSummary":
        mf = d.get("modfile") or {}
        return cls(
            mod_id=int(d.get("id") or 0),
            name=str(d.get("name") or ""),
            profile_url=str(d.get("profile_url") or ""),
            latest_file_id=int(mf.get("id") or 0),
            latest_version=str(mf.get("version") or ""),
            latest_date_added=int(mf.get("date_added") or 0),
        )


@dataclass
class ModioModDetail:
    """Full detail for one mod, from the single-mod endpoint."""

    mod_id: int = 0
    name: str = ""
    profile_url: str = ""
    uploader: str = ""
    tags: "list[str]" = None
    # The mod's live/public release — distinct from the full upload history
    # returned by the files endpoint, which also includes hidden/test builds
    # (e.g. cross-platform test samples) that were never made the official
    # release. This is what "latest version" should mean.
    latest_file_id: int = 0
    latest_version: str = ""
    latest_date_added: int = 0

    def __post_init__(self):
        if self.tags is None:
            self.tags = []

    @classmethod
    def from_json(cls, d: dict) -> "ModioModDetail":
        submitter = d.get("submitted_by") or {}
        tags = [str(t.get("name") or "") for t in (d.get("tags") or [])]
        mf = d.get("modfile") or {}
        return cls(
            mod_id=int(d.get("id") or 0),
            name=str(d.get("name") or ""),
            profile_url=str(d.get("profile_url") or ""),
            uploader=str(submitter.get("username") or ""),
            tags=[t for t in tags if t],
            latest_file_id=int(mf.get("id") or 0),
            latest_version=str(mf.get("version") or ""),
            latest_date_added=int(mf.get("date_added") or 0),
        )


class ModioAPIError(Exception):
    """Raised on a failed mod.io API request (network or HTTP error)."""


class ModioModNotFoundError(ModioAPIError):
    """Raised when mod.io confirms *mod_id* has no mod under this game.

    Distinct from a transient 403 (throttle) — mod.io's own error_ref 15024
    ("The mod ID you have included in your request could not be found")
    means the id will never resolve, so callers can cache this negatively
    instead of retrying it on every future check. This happens for BG3 paks
    whose ``PublishHandle`` is a leftover/placeholder value that was never
    actually published to mod.io, not just genuine mod.io mods.
    """


def _mod_not_found(resp) -> bool:
    """True if *resp* is mod.io's "mod ID could not be found" error_ref 15024."""
    if resp.status_code not in (403, 404):
        return False
    try:
        err = resp.json().get("error") or {}
    except ValueError:
        return False
    return err.get("error_ref") == 15024


class ModioAPI:
    """Read-only mod.io client.  Requires a public read-only API key."""

    def __init__(self, api_key: str, timeout: float = 30.0):
        if not api_key:
            raise ValueError("mod.io API key is required")
        self._api_key = api_key.strip()
        self._timeout = timeout
        self._session = requests.Session()
        self._session.verify = resolve_ca_bundle() or True
        self._session.headers.update({
            "Accept": "application/json",
            "User-Agent": "MosaicModManager",
        })

    def _get(self, url: str, params: dict, *, retries: int = 3):
        """GET with retry on 429 (honouring ``retry-after``) and transient 403.

        Under bulk checking mod.io occasionally throttles with 429 or returns a
        spurious 403; both clear on retry, so we back off rather than fail the
        mod.  A confirmed "mod ID could not be found" 403 (error_ref 15024) is
        never transient — it's returned immediately without retrying, so a pak
        with a bogus/leftover ``PublishHandle`` doesn't burn ~7s of backoff on
        every single check.  Returns the final ``requests.Response`` (caller
        checks status).
        """
        delay = 1.0
        for attempt in range(retries + 1):
            resp = self._session.get(url, params=params, timeout=self._timeout)
            if resp.status_code == 403 and _mod_not_found(resp):
                return resp
            if resp.status_code in (429, 403) and attempt < retries:
                wait = delay
                if resp.status_code == 429:
                    try:
                        wait = max(wait, float(resp.headers.get("retry-after", 0)))
                    except (TypeError, ValueError):
                        pass
                time.sleep(min(wait, 10.0))
                delay *= 2
                continue
            return resp

    def get_mod_files(self, mod_id: int, *, use_cache: bool = True) -> "list[ModioFile]":
        """Return all released files for *mod_id*, newest first.

        Raises :class:`ModioAPIError` on network/HTTP failure.
        """
        if mod_id <= 0:
            raise ValueError("mod_id must be a positive integer")

        if use_cache:
            cached = _FILES_CACHE.get(mod_id)
            if cached and (time.time() - cached[0]) < _CACHE_TTL:
                return cached[1]

        url = f"{_API_ROOT}/games/{_GAME}/mods/{mod_id}/files"
        params = {
            "api_key": self._api_key,
            "_sort": "-date_added",
            "_limit": 100,
        }
        try:
            resp = self._get(url, params)
        except requests.RequestException as e:
            raise ModioAPIError(f"network error: {e}") from e

        if resp.status_code == 401:
            raise ModioAPIError("invalid or missing mod.io API key (HTTP 401)")
        if resp.status_code in (403, 404):
            if _mod_not_found(resp):
                raise ModioModNotFoundError(
                    f"mod {mod_id} does not exist on mod.io (confirmed)")
            raise ModioAPIError(f"mod {mod_id} not found on mod.io (HTTP {resp.status_code})")
        if resp.status_code != 200:
            raise ModioAPIError(f"HTTP {resp.status_code}: {resp.text[:200]}")

        try:
            data = resp.json().get("data", [])
        except ValueError as e:
            raise ModioAPIError(f"invalid JSON response: {e}") from e

        files = [ModioFile.from_json(d) for d in data]
        # mod.io already sorts -date_added, but guard against API drift.
        files.sort(key=lambda f: f.date_added, reverse=True)
        _FILES_CACHE[mod_id] = (time.time(), files)
        return files

    def get_mods_latest_batch(self, mod_ids: "list[int]") -> "dict[int, ModioModSummary]":
        """Fetch the live file + page URL for many mods in one request.

        Uses the ``id-in`` filter on the mods endpoint (which embeds the live
        ``modfile``), so N mods cost one HTTP call instead of N.  Splits into
        pages of 100.  Raises :class:`ModioAPIError` on failure.
        """
        ids = sorted({i for i in mod_ids if i > 0})
        out: dict[int, ModioModSummary] = {}
        for start in range(0, len(ids), 100):
            chunk = ids[start:start + 100]
            url = f"{_API_ROOT}/games/{_GAME}/mods"
            params = {
                "api_key": self._api_key,
                "id-in": ",".join(str(i) for i in chunk),
                "_limit": 100,
            }
            try:
                resp = self._get(url, params)
            except requests.RequestException as e:
                raise ModioAPIError(f"network error: {e}") from e
            if resp.status_code == 401:
                raise ModioAPIError("invalid or missing mod.io API key (HTTP 401)")
            if resp.status_code != 200:
                raise ModioAPIError(f"HTTP {resp.status_code}: {resp.text[:200]}")
            try:
                data = resp.json().get("data", [])
            except ValueError as e:
                raise ModioAPIError(f"invalid JSON response: {e}") from e
            for d in data:
                s = ModioModSummary.from_json(d)
                if s.mod_id:
                    out[s.mod_id] = s
        return out

    def get_mod_by_slug(self, name_id: str) -> "ModioModSummary | None":
        """Resolve a mod page's slug (the ``.../m/<slug>`` part of its
        profile_url — the only identifier a "browse"-type Collection source
        carries, since the real schema has no numeric mod.io id field) to its
        mod + live file. Returns None if not found or on any error — callers
        already have a manual-download fallback for this."""
        name_id = (name_id or "").strip().lower()
        if not name_id:
            return None
        url = f"{_API_ROOT}/games/{_GAME}/mods"
        params = {"api_key": self._api_key, "name_id": name_id, "_limit": 1}
        try:
            resp = self._get(url, params)
            if resp.status_code != 200:
                return None
            data = resp.json().get("data", [])
        except (requests.RequestException, ValueError) as e:
            app_log(f"mod.io: slug lookup failed for '{name_id}': {e}")
            return None
        if not data:
            return None
        s = ModioModSummary.from_json(data[0])
        return s if s.mod_id else None

    def get_mod_profile_url(self, mod_id: int) -> str:
        """Return the mod's public mod.io page URL (its ``profile_url``).

        The page is slug-based (e.g. .../m/ancient-mega-pack-rel); the numeric
        id does NOT resolve client-side, so we must fetch the real URL.
        Returns "" on failure.
        """
        if mod_id <= 0:
            return ""
        url = f"{_API_ROOT}/games/{_GAME}/mods/{mod_id}"
        try:
            resp = self._get(url, {"api_key": self._api_key})
            if resp.status_code != 200:
                return ""
            return str(resp.json().get("profile_url") or "")
        except (requests.RequestException, ValueError) as e:
            app_log(f"mod.io: profile_url lookup failed for {mod_id}: {e}")
            return ""

    def get_mod_detail(self, mod_id: int) -> "ModioModDetail | None":
        """Return full detail (name, profile URL, uploader, tags) for *mod_id*.

        Returns None on failure — same fetch as :meth:`get_mod_profile_url`
        but keeps the rest of the mod object instead of discarding it.
        """
        if mod_id <= 0:
            return None
        url = f"{_API_ROOT}/games/{_GAME}/mods/{mod_id}"
        try:
            resp = self._get(url, {"api_key": self._api_key})
            if resp.status_code != 200:
                return None
            return ModioModDetail.from_json(resp.json())
        except (requests.RequestException, ValueError) as e:
            app_log(f"mod.io: mod detail lookup failed for {mod_id}: {e}")
            return None

    def get_file(self, mod_id: int, file_id: int) -> "ModioFile | None":
        """Return full detail for one released file, including its pre-signed
        ``binary_url`` (the bulk files list omits the download object).

        Returns None on failure.
        """
        if mod_id <= 0 or file_id <= 0:
            return None
        url = f"{_API_ROOT}/games/{_GAME}/mods/{mod_id}/files/{file_id}"
        try:
            resp = self._get(url, {"api_key": self._api_key})
            if resp.status_code != 200:
                return None
            return ModioFile.from_json(resp.json())
        except (requests.RequestException, ValueError) as e:
            app_log(f"mod.io: file lookup failed for {mod_id}/{file_id}: {e}")
            return None

    def download_file(self, file: "ModioFile", dest_dir: Path,
                      progress_cb: "Optional[Callable[[int, int], None]]" = None) -> Path:
        """Stream *file*'s ``binary_url`` to *dest_dir* / ``file.filename``.

        The URL is pre-signed (no api_key needed on the GET itself). Writes to
        a ``.part`` temp file first so a failed/interrupted download never
        leaves a truncated file at the final name. Returns the written path;
        raises :class:`ModioAPIError` on failure.
        """
        if not file.binary_url:
            raise ModioAPIError("file has no download URL")
        filename = file.filename or f"modio_file_{file.file_id}.zip"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_path = dest_dir / filename
        tmp_path = dest_path.with_name(dest_path.name + ".part")
        try:
            with self._session.get(file.binary_url, stream=True,
                                   timeout=self._timeout) as resp:
                if resp.status_code != 200:
                    raise ModioAPIError(
                        f"download failed for '{filename}': HTTP {resp.status_code}")
                total = int(resp.headers.get("content-length") or file.filesize or 0)
                written = 0
                with open(tmp_path, "wb") as f:
                    for chunk in resp.iter_content(chunk_size=1 << 16):
                        if not chunk:
                            continue
                        f.write(chunk)
                        written += len(chunk)
                        if progress_cb is not None:
                            progress_cb(written, total)
        except requests.RequestException as e:
            tmp_path.unlink(missing_ok=True)
            raise ModioAPIError(f"network error downloading '{filename}': {e}") from e
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        from Utils.cache_journal import changing as _changing
        with _changing(dest_path, "overwritten", "mod.io: same file name downloaded again"):
            tmp_path.replace(dest_path)
        from Utils.downloads import archive_claims
        archive_claims.claim(dest_path)     # a collection install must not delete it
        return dest_path

    def test_key(self) -> bool:
        """Lightweight key validation: a cheap games query that needs auth.

        Returns True if the key is accepted, False otherwise.  Never raises.
        """
        url = f"{_API_ROOT}/games/{_GAME}"
        try:
            resp = self._session.get(url, params={"api_key": self._api_key},
                                     timeout=self._timeout)
        except requests.RequestException as e:
            app_log(f"mod.io key test network error: {e}")
            return False
        return resp.status_code == 200

    # -- Personal rating ("Like") — needs a user OAuth token, not the ------
    # -- app's own read-only API key (see modio_oauth.py). ------------------

    def rate_mod(self, mod_id: int, rating: int, access_token: str) -> dict:
        """Set the logged-in user's rating on *mod_id* (1 = like, -1 =
        dislike, 0 = clear). Requires a mod.io OAuth access token — the
        read-only api_key cannot write. Raises :class:`ModioAPIError` on
        failure — mod.io's own message is usually specific (e.g. "You have
        already submitted a negative rating for this mod", "This game is
        not currently accepting downvotes against mods" — the latter
        confirmed live for Baldur's Gate 3: dislikes are rejected outright
        with error_ref 19300, unrelated to any account-linking status —
        Larian-account linking was tested live and does NOT gate rating at
        the API level, only some mod.io *website* UI affordances).

        The 200/201 response here is the only reliable success signal —
        confirmed live that GET /me/ratings can return stale data
        immediately after a successful write, so callers should NOT treat a
        follow-up read as verification.
        """
        if mod_id <= 0:
            raise ValueError("mod_id must be a positive integer")
        if not access_token:
            raise ModioAPIError("mod.io login required (no access token)")
        url = f"{_API_ROOT}/games/{_GAME}/mods/{mod_id}/ratings"
        try:
            resp = self._session.post(
                url,
                headers={"Authorization": f"Bearer {access_token}"},
                data={"rating": rating},
                timeout=self._timeout,
            )
        except requests.RequestException as e:
            raise ModioAPIError(f"network error: {e}") from e
        if resp.status_code == 401:
            raise ModioAPIError("mod.io login expired — please log in again (HTTP 401)")
        if resp.status_code not in (200, 201):
            raise ModioAPIError(f"HTTP {resp.status_code}: {resp.text[:200]}")
        try:
            body = resp.json()
        except ValueError:
            body = {}
        app_log(f"mod.io: rate_mod({mod_id}, {rating}) -> HTTP {resp.status_code}: {body}")
        return body

    def get_my_ratings(self, access_token: str) -> "dict[int, int]":
        """Return {mod_id: rating} for every mod the logged-in user has
        rated, across all of mod.io (not just this game) — mirrors Nexus's
        get_endorsements() batch-sync pattern. Raises :class:`ModioAPIError`
        on failure.
        """
        if not access_token:
            raise ModioAPIError("mod.io login required (no access token)")
        out: "dict[int, int]" = {}
        url = f"{_API_ROOT}/me/ratings"
        params = {"_limit": 100, "_offset": 0}
        while True:
            try:
                resp = self._session.get(
                    url,
                    headers={"Authorization": f"Bearer {access_token}"},
                    params=params,
                    timeout=self._timeout,
                )
            except requests.RequestException as e:
                raise ModioAPIError(f"network error: {e}") from e
            if resp.status_code == 401:
                raise ModioAPIError("mod.io login expired — please log in again (HTTP 401)")
            if resp.status_code != 200:
                raise ModioAPIError(f"HTTP {resp.status_code}: {resp.text[:200]}")
            try:
                body = resp.json()
            except ValueError as e:
                raise ModioAPIError(f"invalid JSON response: {e}") from e
            data = body.get("data", [])
            for d in data:
                mid = int((d.get("mod") or {}).get("id") or d.get("mod_id") or 0)
                rating = int(d.get("rating") or 0)
                if mid:
                    out[mid] = rating
            if len(data) < params["_limit"]:
                break
            params["_offset"] += params["_limit"]
        return out
