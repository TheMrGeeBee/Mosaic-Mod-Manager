"""
Toolkit-neutral executable launch logic for the play bar.

Ports the persistence + launch dispatch out of the Tk exe launcher
(gui/plugin_panel_exe_launcher.py, gui/dialogs.py, wizards/_proton_prefix.py)
so the Qt GUI can use it without importing tkinter. File formats and paths are
identical to the Tk app so settings are shared between both:

- <staging>.parent/Applications/custom_exes.json        — manual exe list
- ~/.config/MosaicModManager/games/<game>/exe_launch_mode.json
      exe_name → "auto"|"steam"|"heroic"|"none"
      "__deploy_before_launch" → bool (default True)
      "__proton_override_<exe>" → Proton dir name ('' = game default)
      "__launch_options_<exe>" → Steam-style launch options string
      "__hidden_auto_exes" → [exe names] hidden auto-detected framework exes
- exe_args.json (global, or per-profile for profile-specific-mods profiles)
      exe_name → argument string

Launch entry points (launch_game / launch_exe_via_proton) are synchronous and
must be called from a worker thread; they only report through log_fn.
"""

from __future__ import annotations

import glob
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time as _time
import uuid
from pathlib import Path

from Utils.app_log import noop_log as _noop_log
from Utils.config_paths import (
    get_exe_args_path,
    get_game_config_dir,
    get_game_config_path,
    get_profile_exe_args_path,
)
from Utils.wine_proton.protontricks import strip_appimage_env

# Moved to run_host_shim.py so steam_finder can use them without a circular
# import; re-exported because other modules import them from here.
from Utils.wine_proton.run_host_shim import (  # noqa: F401
    _apply_run_host_shim,
    _needs_run_host_shim,
    _run_host_shim_prefix,
)
from Utils.xdg import spawn_watched

_LAUNCH_MODE_FILE = "exe_launch_mode.json"
_CUSTOM_EXES_FILE = "custom_exes.json"

EXE_PICKER_FILTERS = [
    ("All files", ["*"]),
    ("Executables (*.exe, *.bat, *.jar)", ["*.exe", "*.bat", "*.jar"]),
]

# Java-runtime modes for .jar entries, persisted per-exe in exe_launch_mode.json.
JAR_RUNTIME_HOST = "host"      # run with the host's `java` (no Proton) — default
JAR_RUNTIME_PROTON = "proton"  # run a Windows Java inside the game's Proton prefix

# Execution-mode override for non-jar custom exes, persisted per-exe in
# exe_launch_mode.json (mirrors JAR_RUNTIME_*).
EXEC_MODE_AUTO = "auto"      # suffix-based auto-detect (default)
EXEC_MODE_NATIVE = "native"  # always run directly on the host, no Proton
EXEC_MODE_PROTON = "proton"  # always route through Proton


def is_jar(path) -> bool:
    return str(path).lower().endswith(".jar")


def _is_native_binary(exe_path: Path) -> bool:
    """True if *exe_path* isn't a Windows .exe/.bat and should run directly on
    the host instead of through Proton."""
    return exe_path.suffix.lower() not in (".exe", ".bat")


# ---------------------------------------------------------------------------
# Custom exe registry — per profile, stored in profile_state.json
#
# The list of manually-added / staging-scanned exes is scoped to the active
# profile (via the ``custom_exes`` key in profile_state.json) so a tool added
# under one profile doesn't leak into others. Existing users' entries in the
# legacy shared Applications/custom_exes.json are migrated on first load.
# ---------------------------------------------------------------------------

def _active_profile_dir(game) -> Path | None:
    return getattr(game, "_active_profile_dir", None) if game is not None else None


def _legacy_custom_exes_path(game) -> Path | None:
    """Old shared location: <staging>.parent/Applications/custom_exes.json."""
    if game is None or not hasattr(game, "get_mod_staging_path"):
        return None
    return game.get_mod_staging_path().parent / "Applications" / _CUSTOM_EXES_FILE


def _read_legacy_exes(game) -> list[Path]:
    p = _legacy_custom_exes_path(game)
    if p is None or not p.is_file():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return [Path(s) for s in data if Path(s).is_file()]
    except (OSError, ValueError):
        return []


def load_custom_exes(game) -> list[Path]:
    """Return this profile's saved custom exe Paths (entries that still exist).

    Reads the ``custom_exes`` key from the active profile's profile_state.json.
    When that key is absent, migrates any entries from the legacy shared
    Applications/custom_exes.json so upgrading users keep their exes on the
    profile that's active at upgrade time.
    """
    pdir = _active_profile_dir(game)
    if pdir is None:
        # No active profile (edge case): read the legacy shared list read-only.
        return _read_legacy_exes(game)
    from Utils.profile.profile_state import read_custom_exes, read_profile_state
    raw = read_custom_exes(pdir)
    if not raw and "custom_exes" not in read_profile_state(pdir):
        migrated = _read_legacy_exes(game)
        if migrated:
            save_custom_exes(game, migrated)
            return migrated
    return [Path(s) for s in raw if Path(s).is_file()]


def save_custom_exes(game, paths: list[Path]) -> bool:
    """Persist the custom exe list on the active profile. Returns False (nothing
    written) when the game has no active profile dir — the list lives in that
    profile's state file, so there's nowhere to put it."""
    pdir = _active_profile_dir(game)
    if pdir is None:
        return False
    from Utils.profile.profile_state import write_custom_exes
    write_custom_exes(pdir, [str(x) for x in paths])
    return True


def add_custom_exe(game, path: Path) -> bool:
    """Add *path* to the active profile's custom exes. False if it couldn't be saved."""
    existing = load_custom_exes(game)
    if path in existing:
        return True
    existing.append(path)
    return save_custom_exes(game, existing)


def remove_custom_exe(game, path: Path) -> None:
    existing = load_custom_exes(game)
    remaining = [p for p in existing if p != path]
    if len(remaining) != len(existing):
        save_custom_exes(game, remaining)


def load_shared_exes() -> list[Path]:
    """Custom exes shared across every game/profile (entries that still
    exist), not tied to one active profile. Stored in
    shared_custom_exes.json."""
    from Utils.config_paths import get_shared_custom_exes_path
    path = get_shared_custom_exes_path()
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    if not isinstance(data, list):
        return []
    return [Path(s) for s in data if Path(s).is_file()]


def save_shared_exes(paths: list[Path]) -> None:
    from Utils.config_paths import get_shared_custom_exes_path
    path = get_shared_custom_exes_path()
    path.write_text(json.dumps([str(p) for p in paths], indent=2),
                    encoding="utf-8")


def add_shared_exe(path: Path) -> None:
    existing = load_shared_exes()
    if path not in existing:
        existing.append(path)
        save_shared_exes(existing)


def remove_shared_exe(path: Path) -> None:
    existing = load_shared_exes()
    remaining = [p for p in existing if p != path]
    if len(remaining) != len(existing):
        save_shared_exes(remaining)


# Launchable file types picked up by the staging scan.
STAGING_EXE_SUFFIXES = (".exe", ".bat", ".jar")

# Directory names that mark a wine/Proton prefix. The Applications/ folder holds
# some tools alongside their own prefixes, which are full of Windows system exes
# (apphost.exe, arp.exe, …) — skip any path under one so the picker only shows
# the tools themselves, not their prefix internals.
_PREFIX_DIR_NAMES = frozenset({"pfx", "drive_c"})


def scan_staging_exes(game) -> list[Path]:
    """Return launchable files found under the game's staging area.

    Scans both the profile ``mods/`` folder (installed mod tools) and the
    sibling ``Applications/`` folder (wizard tools like xEdit / BodySlide /
    Script Merger) recursively for ``.exe`` / ``.bat`` / ``.jar`` files, while
    pruning wine/Proton prefix trees (``pfx`` / ``drive_c``) that would
    otherwise flood the list with Windows system exes. Results are
    de-duplicated by resolved path and sorted by name for a stable, searchable
    picker list. Returns ``[]`` when the game has no staging path or the
    folders can't be read.
    """
    if game is None or not hasattr(game, "get_mod_staging_path"):
        return []
    # Honour profile-specific mods: the active profile may keep its mods under
    # <profile>/mods/ instead of the shared mods/ folder. Applications/ always
    # lives next to profiles/ (shared), so anchor it off the shared staging path.
    shared = game.get_mod_staging_path()
    if hasattr(game, "get_effective_mod_staging_path"):
        active_mods = game.get_effective_mod_staging_path()
    else:
        active_mods = shared
    roots = [active_mods, shared, shared.parent / "Applications"]
    seen: set[Path] = set()
    found: list[Path] = []
    for root in roots:
        try:
            if not root.is_dir():
                continue
            for p in root.rglob("*"):
                if p.suffix.lower() not in STAGING_EXE_SUFFIXES:
                    continue
                # Skip anything inside a wine/Proton prefix.
                rel_parts = {part.lower() for part in p.relative_to(root).parts}
                if rel_parts & _PREFIX_DIR_NAMES:
                    continue
                if not p.is_file():
                    continue
                try:
                    key = p.resolve()
                except OSError:
                    key = p
                if key in seen:
                    continue
                seen.add(key)
                found.append(p)
        except OSError:
            continue
    found.sort(key=lambda p: (p.name.lower(), str(p).lower()))
    return found


def scan_game_folder_exes(game) -> list[Path]:
    """Return launchable files found under the game's install folder.

    Recursively scans the game root for ``.exe`` / ``.bat`` / ``.jar`` files —
    including files deployed there by mods — so tools that must run from the
    game folder (patchers, injectors, bundled utilities) can be added to the
    play-bar dropdown. Prunes wine/Proton prefix trees (isolated tool prefixes
    live in ``prefix_<Proton>/`` next to their exe) and skips the game's own
    resolved launch exe, which already is the Play entry. Same dedup/sort as
    scan_staging_exes. Returns ``[]`` when the game has no configured path.
    """
    if game is None or not hasattr(game, "get_game_path"):
        return []
    root = game.get_game_path()
    if root is None:
        return []
    root = Path(root)
    game_exe = resolve_game_exe(game)
    game_exe_key = str(game_exe).lower() if game_exe is not None else None
    seen: set[Path] = set()
    found: list[Path] = []
    try:
        if not root.is_dir():
            return []
        for p in root.rglob("*"):
            if p.suffix.lower() not in STAGING_EXE_SUFFIXES:
                continue
            rel_parts = {part.lower() for part in p.relative_to(root).parts}
            if rel_parts & _PREFIX_DIR_NAMES:
                continue
            if not p.is_file():
                continue
            if game_exe_key is not None and str(p).lower() == game_exe_key:
                continue
            try:
                key = p.resolve()
            except OSError:
                key = p
            if key in seen:
                continue
            seen.add(key)
            found.append(p)
    except OSError:
        pass
    found.sort(key=lambda p: (p.name.lower(), str(p).lower()))
    return found


def detect_framework_exes(game, framework_states: "dict | None" = None) -> list[Path]:
    """Framework launcher exes (script extenders) for the play-bar dropdown.

    Reads the game class's ``framework_launch_exes`` declaration and returns
    the entries actually present in the game root (case-insensitive walk) so
    the dropdown can list them without a manual "Add custom EXE". They launch
    through launch_exe_via_proton like any custom exe: game prefix + Steam
    app-id env for Steam installs, the Lutris/Heroic runner fallbacks
    otherwise, cwd = the exe's folder (the game root for root-level loaders).

    *framework_states* is an optional {label: STATE_*} map — the framework
    banner's detect_frameworks result. An entry whose state is
    STATE_NOT_DEPLOYED (staged in the modlist but not deployed yet) is
    included as its FUTURE game-root path even though the file isn't on disk:
    the Run button deploys first, which materialises it. Without the map only
    on-disk exes are returned.

    Skips entries the user hid from the dropdown (hide_auto_exe) and the
    game's own resolved launch exe — a present preferred_launch_exe (OBSE64)
    already IS the Play entry, so listing it again would duplicate it.

    Only Steam installs get these auto entries: the game path (profile-aware
    — per-profile pinned paths are already loaded into the game) must sit in
    a Steam library. Non-Steam installs (Lutris/Heroic/GOG) can still run a
    script extender by adding it as a custom exe.
    """
    if game is None:
        return []
    try:
        declared = getattr(game, "framework_launch_exes", None) or {}
    except Exception:
        declared = {}
    if not declared:
        return []
    game_path = game.get_game_path() if hasattr(game, "get_game_path") else None
    if game_path is None:
        return []
    if not game_is_steam_install(game):
        return []
    from Utils.wine_proton.framework_detect import STATE_NOT_DEPLOYED, resolve_file_ci
    hidden = load_hidden_auto_exes(game)
    game_exe = resolve_game_exe(game)
    out: list[Path] = []
    for label, rel in declared.items():
        exe = resolve_file_ci(Path(game_path), Path(rel))
        if exe is None:
            # Not in the game root — list it anyway when it's staged and a
            # deploy would put it there (Run deploys before launching).
            state = (framework_states or {}).get(label)
            if state != STATE_NOT_DEPLOYED:
                continue
            exe = Path(game_path) / rel
        if exe.name in hidden:
            continue
        if game_exe is not None and str(exe).lower() == str(game_exe).lower():
            continue
        if exe not in out:
            out.append(exe)
    return out


# ---------------------------------------------------------------------------
# exe_launch_mode.json — per-game launch settings
# ---------------------------------------------------------------------------

def _launch_mode_path(game) -> Path | None:
    if game is None:
        return None
    return get_game_config_dir(game.name) / _LAUNCH_MODE_FILE


def _read_launch_mode_data(game) -> dict:
    p = _launch_mode_path(game)
    if p is None or not p.is_file():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_launch_mode_key(game, key: str, value) -> None:
    """Set (or, when value is falsy-and-poppable, remove) one key."""
    p = _launch_mode_path(game)
    if p is None:
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    data = _read_launch_mode_data(game)
    if value is None:
        data.pop(key, None)
    else:
        data[key] = value
    p.write_text(json.dumps(data, indent=2), encoding="utf-8")


def load_launch_mode(game, exe_name: str) -> str:
    """Saved launch mode for exe_name: 'auto' | 'steam' | 'heroic' |
    'lutris' | 'none'."""
    return _read_launch_mode_data(game).get(exe_name, "auto")


def save_launch_mode(game, exe_name: str, mode: str) -> None:
    _write_launch_mode_key(game, exe_name, mode)


def load_hidden_auto_exes(game) -> set[str]:
    """Exe basenames the user hid from the auto-detected dropdown entries."""
    val = _read_launch_mode_data(game).get("__hidden_auto_exes", [])
    return {str(n) for n in val} if isinstance(val, list) else set()


def hide_auto_exe(game, exe_name: str) -> None:
    """Hide an auto-detected framework exe from the play-bar dropdown."""
    hidden = load_hidden_auto_exes(game)
    hidden.add(exe_name)
    _write_launch_mode_key(game, "__hidden_auto_exes", sorted(hidden))


def load_deploy_before_launch(game) -> bool:
    return bool(_read_launch_mode_data(game).get("__deploy_before_launch", True))


def save_deploy_before_launch(game, enabled: bool) -> None:
    _write_launch_mode_key(game, "__deploy_before_launch", bool(enabled))


def load_proton_override(game, exe_name: str) -> str | None:
    """Saved Proton override name, '' for game default, None if never saved."""
    data = _read_launch_mode_data(game)
    return data.get(f"__proton_override_{exe_name}")


def save_proton_override(game, exe_name: str, proton_name: str) -> None:
    _write_launch_mode_key(game, f"__proton_override_{exe_name}",
                           proton_name if proton_name else None)


def load_launch_options(game, exe_name: str) -> str:
    return _read_launch_mode_data(game).get(f"__launch_options_{exe_name}", "")


def save_launch_options(game, exe_name: str, options: str) -> None:
    _write_launch_mode_key(game, f"__launch_options_{exe_name}",
                           options if options else None)


def load_deploy_on_run(game, exe_name: str) -> bool:
    """Whether to deploy the modlist before running this exe (default False)."""
    return bool(_read_launch_mode_data(game).get(f"__deploy_on_run_{exe_name}",
                                                 False))


def save_deploy_on_run(game, exe_name: str, enabled: bool) -> None:
    _write_launch_mode_key(game, f"__deploy_on_run_{exe_name}",
                           True if enabled else None)


def load_jar_runtime(game, exe_name: str) -> str:
    """Saved Java runtime for a .jar entry: 'host' (default) or 'proton'."""
    val = _read_launch_mode_data(game).get(f"__jar_runtime_{exe_name}")
    return val if val == JAR_RUNTIME_PROTON else JAR_RUNTIME_HOST


def save_jar_runtime(game, exe_name: str, runtime: str) -> None:
    _write_launch_mode_key(
        game, f"__jar_runtime_{exe_name}",
        runtime if runtime == JAR_RUNTIME_PROTON else None)


def load_exec_mode(game, exe_name: str) -> str:
    """Saved execution mode for a non-jar custom exe: 'auto' (default),
    'native', or 'proton'."""
    val = _read_launch_mode_data(game).get(f"__exec_mode_{exe_name}")
    return val if val in (EXEC_MODE_NATIVE, EXEC_MODE_PROTON) else EXEC_MODE_AUTO


def save_exec_mode(game, exe_name: str, mode: str) -> None:
    _write_launch_mode_key(
        game, f"__exec_mode_{exe_name}",
        mode if mode in (EXEC_MODE_NATIVE, EXEC_MODE_PROTON) else None)


# ---------------------------------------------------------------------------
# exe_args.json — per-exe launch arguments
# ---------------------------------------------------------------------------

def exe_args_file(game) -> Path:
    """The exe_args.json to use for *game*'s active profile.

    Profiles with the profile_specific_mods flag store args inside the profile
    dir so each profile can have independent tool output paths; everything
    else shares the global file.
    """
    try:
        active_dir = getattr(game, "_active_profile_dir", None)
        if active_dir is not None:
            from Utils.profile.profile_state import profile_uses_specific_mods
            if profile_uses_specific_mods(Path(active_dir)):
                return get_profile_exe_args_path(Path(active_dir))
    except Exception:
        pass
    return get_exe_args_path()


def load_exe_args(game, exe_name: str) -> str:
    """Saved args for an exe, profile-local file first, then the global file."""
    try:
        profile_file = exe_args_file(game)
        if profile_file.is_file():
            data = json.loads(profile_file.read_text(encoding="utf-8"))
            if exe_name in data:
                return data[exe_name]
    except (OSError, ValueError):
        pass
    try:
        data = json.loads(get_exe_args_path().read_text(encoding="utf-8"))
        return data.get(exe_name, "")
    except (OSError, ValueError):
        return ""


def save_exe_args(game, exe_name: str, args_str: str) -> None:
    p = exe_args_file(game)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data[exe_name] = args_str
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Launch options parser (Steam-style)
# ---------------------------------------------------------------------------

_ENV_VAR_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*=')


def split_preserving_backslash(s: str) -> list:
    """shlex.split but without treating ``\\`` as an escape character.

    Steam-style options for a Windows target contain paths like
    ``C:\\java8\\bin\\java.exe``; the default POSIX shlex would strip the
    backslashes (turning it into ``C:java8binjava.exe``). We keep whitespace
    splitting and quotes but disable escapes so Windows paths survive.
    """
    lex = shlex.shlex(s, posix=True)
    lex.whitespace_split = True
    lex.escape = ""  # don't treat backslash as an escape char
    try:
        return list(lex)
    except ValueError:
        return s.split()


def parse_launch_options(opts: str, command: list,
                         split_fn=shlex.split) -> tuple[dict, list]:
    """Parse Steam-style launch options into (env_vars, final_command).

    Tokens matching KEY=VALUE are extracted as environment variables.
    If ``%command%`` is present it is replaced by the actual *command* list
    (wrappers before it are prepended; tokens after it are appended).
    If ``%command%`` is absent the remaining tokens are appended as a suffix.

    *split_fn* tokenises each side; pass ``split_preserving_backslash`` when the
    options carry Windows paths (jar launches) so backslashes aren't eaten.
    """
    opts = (opts or "").strip()
    if not opts:
        return {}, list(command)

    env_vars: dict = {}

    if "%command%" in opts:
        idx = opts.index("%command%")
        prefix_str = opts[:idx]
        suffix_str = opts[idx + len("%command%"):]

        try:
            prefix_tokens = split_fn(prefix_str)
        except ValueError:
            prefix_tokens = prefix_str.split()
        try:
            suffix_tokens = split_fn(suffix_str)
        except ValueError:
            suffix_tokens = suffix_str.split()

        wrappers: list = []
        for token in prefix_tokens:
            if _ENV_VAR_RE.match(token):
                k, v = token.split("=", 1)
                env_vars[k] = v
            else:
                wrappers.append(token)

        suffix: list = []
        for token in suffix_tokens:
            if _ENV_VAR_RE.match(token):
                k, v = token.split("=", 1)
                env_vars[k] = v
            else:
                suffix.append(token)

        return env_vars, wrappers + list(command) + suffix
    else:
        try:
            tokens = split_fn(opts)
        except ValueError:
            tokens = opts.split()

        suffix = []
        for token in tokens:
            if _ENV_VAR_RE.match(token):
                k, v = token.split("=", 1)
                env_vars[k] = v
            else:
                suffix.append(token)

        return env_vars, list(command) + suffix


# ---------------------------------------------------------------------------
# Game exe resolution + install detection
# ---------------------------------------------------------------------------

def resolve_game_exe(game) -> Path | None:
    """Resolve the game's launch exe on disk.

    exe_name / exe_name_alts against game_path, recursive fallback for bare
    names (UE5 games keep the exe in Binaries/Win64/); a present
    preferred_launch_exe (e.g. a script extender) wins.
    """
    if game is None:
        return None
    game_path = game.get_game_path() if hasattr(game, "get_game_path") else None
    if game_path is None:
        return None
    exe_name = getattr(game, "exe_name", None)
    exe_name_alts = list(getattr(game, "exe_name_alts", []) or [])
    candidates_rel = [n for n in [exe_name, *exe_name_alts] if n]

    found_exe: Path | None = None
    for rel in candidates_rel:
        candidate = game_path / rel
        if candidate.is_file():
            found_exe = candidate
            break
    if found_exe is None:
        try:
            for rel in candidates_rel:
                bare = Path(rel).name
                for hit in game_path.rglob(bare):
                    if hit.is_file():
                        found_exe = hit
                        break
                if found_exe is not None:
                    break
        except OSError:
            pass

    preferred_rel = getattr(game, "preferred_launch_exe", "")
    if preferred_rel:
        preferred = game_path / preferred_rel
        if preferred.is_file():
            return preferred
    return found_exe


def game_exe_key(game) -> str:
    """The exe filename used to key the game's launch settings.

    Matches Tk, which keys exe_launch_mode.json by the resolved dropdown
    entry's filename (the preferred launch exe when present). Falls back to
    the configured exe_name when nothing resolves on disk.
    """
    resolved = resolve_game_exe(game)
    if resolved is not None:
        return resolved.name
    preferred_rel = getattr(game, "preferred_launch_exe", "")
    if preferred_rel:
        return Path(preferred_rel).name
    exe_name = getattr(game, "exe_name", None)
    return Path(exe_name).name if exe_name else ""


def _is_within(path: Path, root: Path) -> bool:
    try:
        return Path(path).resolve().is_relative_to(Path(root).resolve())
    except (OSError, ValueError):
        return False


def exe_settings_key(game, exe_path: Path) -> str:
    """The key an exe's own settings (Proton version, launch options, args,
    execution mode, ...) are saved under.

    The exe's file name, as it always was -- except for an exe outside the
    game folder that has the same name as one of the game's own exes (a custom
    exe pointing at Steam's copy of SkyrimSELauncher.exe while the profile
    runs on a game copy, say). Keyed by name alone, its settings would also be
    the game's, so Play would pick up its Proton version; it's keyed by its
    full path instead.
    """
    exe_path = Path(exe_path)
    name = exe_path.name
    try:
        root = game.get_game_path() if hasattr(game, "get_game_path") else None
    except Exception:
        root = None
    if root is None or _is_within(exe_path, root):
        return name
    lower = name.lower()
    game_names = {game_exe_key(game).lower()}
    try:
        game_names.update(p.name.lower() for p in Path(root).iterdir())
    except OSError:
        pass
    if lower in game_names:
        return f"{name}@{exe_path}"
    return name


def _in_steam_library(path: Path) -> bool:
    """True for a path inside a Steam library's steamapps/common (an install
    Steam owns and may verify, update or wipe)."""
    parts = [p.lower() for p in Path(path).parts]
    return any(parts[i] == "common" and parts[i - 1] == "steamapps"
               for i in range(1, len(parts)))


def isolated_prefix_dir(exe_path: Path, proton_dir_name: str) -> Path:
    """Where an exe's own Proton prefix (a per-exe Proton override) lives.

    Next to the exe, as it always was -- unless the exe is inside a Steam
    install: a Wine prefix doesn't belong in a folder Steam owns, so those go
    to Mosaic's wine_prefixes/ folder, named after the exe and its folder.
    """
    exe_path = Path(exe_path)
    if not _in_steam_library(exe_path):
        return exe_path.parent / f"prefix_{proton_dir_name}"
    import hashlib

    from Utils.config_paths import get_wine_prefixes_dir
    tag = hashlib.sha1(str(exe_path.parent).encode("utf-8")).hexdigest()[:8]
    return get_wine_prefixes_dir() / f"{exe_path.stem}-{tag}_{proton_dir_name}"


def effective_steam_id(game) -> str:
    from Utils.wine_proton.steam_finder import game_steam_id
    return game_steam_id(game)


def game_is_steam_install(game) -> bool:
    """True if the game folder lives inside a Steam library (steamapps/common)."""
    game_path = game.get_game_path() if hasattr(game, "get_game_path") else None
    if game_path is None:
        return False
    from Utils.wine_proton.steam_finder import find_steam_libraries
    try:
        resolved = game_path.resolve()
        for lib in find_steam_libraries():
            if resolved.is_relative_to(lib.resolve()):
                return True
    except Exception:
        pass
    return False


def heroic_app_names_for_launch(game) -> list:
    """Heroic app names for launch — detected by scanning Heroic's
    installed.json for the game's exe, plus legacy handler/paths.json values."""
    names: list[str] = []
    from Utils.wine_proton.heroic_finder import find_heroic_app_name_by_exe
    exe_names = [getattr(game, "exe_name", None)]
    exe_names += list(getattr(game, "exe_name_alts", []) or [])
    for exe in [e for e in exe_names if e]:
        try:
            found = find_heroic_app_name_by_exe(exe)
        except Exception:
            found = None
        if found and found not in names:
            names.append(found)

    names.extend(n for n in (getattr(game, "heroic_app_names", []) or []) if n not in names)

    if not names and hasattr(game, "name"):
        try:
            paths_file = get_game_config_path(game.name)
            if paths_file.is_file():
                data = json.loads(paths_file.read_text(encoding="utf-8"))
                saved = data.get("heroic_app_name", "").strip()
                if saved:
                    names = [saved]
        except (OSError, json.JSONDecodeError):
            pass
    return names


def game_is_heroic_install(game) -> bool:
    app_names = heroic_app_names_for_launch(game)
    if not app_names:
        return False
    from Utils.wine_proton.heroic_finder import find_heroic_launch_info
    try:
        return find_heroic_launch_info(app_names) is not None
    except Exception:
        return False


def lutris_slugs_for_launch(game) -> list:
    """Lutris slugs for launch — detected by matching the game's exe against
    Lutris's installed games, plus the saved paths.json value (written when
    the game was configured via Lutris detection)."""
    from Utils.wine_proton.lutris_finder import find_lutris_slugs_by_exes
    exe_names = [getattr(game, "exe_name", None)]
    exe_names += list(getattr(game, "exe_name_alts", []) or [])
    try:
        # One pass over Lutris's DB + YAML for all names — per-name lookups
        # re-scanned everything once per alt on every Play click.
        slugs = find_lutris_slugs_by_exes([e for e in exe_names if e])
    except Exception:
        slugs = []

    if not slugs and hasattr(game, "name"):
        try:
            paths_file = get_game_config_path(game.name)
            if paths_file.is_file():
                data = json.loads(paths_file.read_text(encoding="utf-8"))
                saved = data.get("lutris_slug", "").strip()
                if saved:
                    slugs = [saved]
        except (OSError, json.JSONDecodeError):
            pass
    return slugs


def game_is_lutris_install(game) -> bool:
    slugs = lutris_slugs_for_launch(game)
    if not slugs:
        return False
    from Utils.wine_proton.lutris_finder import find_lutris_launch_info
    try:
        return find_lutris_launch_info(slugs) is not None
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Steam / Heroic / Lutris launch
# ---------------------------------------------------------------------------

# Play's direct start of a loader: an error exit this soon means that a launch
# wrapper or Proton failed, not that the game was played and crashed.
_EARLY_EXIT_SECS = 5.0


def spawn_process_watched(cmd: list, *, env: "dict | None" = None,
                          cwd=None, label: str, log_fn=_noop_log,
                          early_exit_secs: float = 0) -> bool:
    """Popen *cmd* detached and watch its exit so failures aren't silent.

    The old ``Popen(..., stdout=DEVNULL, stderr=DEVNULL)`` pattern made a
    Proton/game process that died instantly (bad prefix, missing runtime,
    umu error) indistinguishable from a successful launch — the log ended at
    "launching …" and the Play button looked like it did nothing.

    stderr goes to an unlinked temp *file* (not a pipe: a pipe would EPIPE the
    game if our app exits first, and a full pipe buffer could block it); a
    daemon thread waits for the exit and logs the code plus a stderr tail.
    The exit line also fires on a normal quit hours later — that's fine, it
    confirms the lifecycle in the session log.

    Returns whether the process was started. With *early_exit_secs* it waits that
    long, and one that exits with an error in that time counts as not started.
    """

    errfile = None
    try:
        errfile = tempfile.TemporaryFile()
    except Exception:
        pass
    try:
        proc = subprocess.Popen(
            cmd,
            env=env,
            cwd=str(cwd) if cwd is not None else None,
            stdout=subprocess.DEVNULL,
            stderr=errfile if errfile is not None else subprocess.DEVNULL,
        )
    except Exception as e:
        if errfile is not None:
            errfile.close()
        log_fn(f"{label} error: {e}")
        return False
    log_fn(f"{label}: started (pid {proc.pid})")

    failed = threading.Event()
    exited = threading.Event()

    def _report(rc: int) -> None:
        tail = ""
        if errfile is not None:
            try:
                errfile.seek(0, os.SEEK_END)
                size = errfile.tell()
                errfile.seek(max(0, size - 4096))
                tail = errfile.read().decode(errors="replace").strip()
            except Exception:
                tail = ""
            finally:
                try:
                    errfile.close()
                except Exception:
                    pass
        if rc == 0:
            log_fn(f"{label}: exited cleanly (rc=0)")
            return
        log_fn(f"{label}: exited with code {rc}")
        for line in tail.splitlines()[-8:]:
            if line.strip():
                log_fn(f"{label}:   {line}")

    def _watch() -> None:
        rc = proc.wait()
        if rc != 0:
            failed.set()
        try:
            _report(rc)
        finally:
            exited.set()        # after the log, which then has the reason

    threading.Thread(target=_watch, daemon=True).start()
    if early_exit_secs:
        exited.wait(early_exit_secs)
    return not failed.is_set()


# In the environment of everything a direct start runs, with an id of its own.
_LAUNCH_ID_VAR = "MOSAIC_LAUNCH_ID"


# Prints the processes with $1 in their environment, then "hidden <process>" for
# each of the user's own whose environment can't be read (a program with file
# capabilities, as gamescope often has), and "checked" if every step worked.
_LAUNCH_SCAN = r'''
me=$(id -u) || exit 1
grep -lsF -- "$1" /proc/[0-9]*/environ
[ $? -le 2 ] || exit 1
own=$(grep -lsE "^Uid:[[:space:]]+$me[[:space:]]" /proc/[0-9]*/status)
[ -n "$own" ] || exit 1
for p in $own; do
    p=${p%/status}
    { true < "$p/environ"; } 2>/dev/null || { [ -e "$p" ] && echo "hidden $p"; }
done
echo checked
'''


def _scan_launch(launch_id: str, log_fn=_noop_log) -> "tuple[set[str], set[str]] | None":
    """(processes of the launch, the user's processes that can't be told), or
    None when that couldn't be checked."""
    from Utils.xdg import host_env
    host = (["flatpak-spawn", "--host"]
            if Path("/.flatpak-info").exists() and shutil.which("flatpak-spawn") else [])
    try:
        done = subprocess.run(
            [*host, "sh", "-c", _LAUNCH_SCAN, "sh", f"{_LAUNCH_ID_VAR}={launch_id}"],
            env=host_env(), capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        log_fn(f"Run EXE: couldn't check for a running game: {exc}")
        return None
    lines = done.stdout.splitlines()
    if done.returncode != 0 or not lines or lines[-1] != "checked":
        log_fn("Run EXE: couldn't check for a running game.")
        return None
    hidden = {ln for ln in lines if ln.startswith("hidden ")}
    return set(lines[:-1]) - hidden, hidden


def _launch_left_running(launch_id: str, before: "tuple[set[str], set[str]] | None",
                         log_fn=_noop_log) -> bool:
    """After a direct start failed early: True when part of it still runs, say a
    game that a launch wrapper put in the background, so it must not be started
    a second time. Whatever is on its way out gets a few seconds to finish.

    Found by the id in its environment, which survives the wrapper's exit, a new
    session and Steam's container. A process that can't be told counts when it
    wasn't there *before* the start. True as well when nothing can be checked."""
    if before is None:
        return True
    deadline = _time.monotonic() + _EARLY_EXIT_SECS
    while True:
        now = _scan_launch(launch_id, log_fn)
        if now is None:
            return True
        if not now[0] and not now[1] - before[1]:
            return False
        if _time.monotonic() >= deadline:
            return True
        _time.sleep(0.25)


def launch_via_steam(steam_id: str, log_fn=_noop_log) -> None:
    """Launch through Steam (steam://rungameid) so the Steam API initialises.

    Inside a Flatpak sandbox the runtime has no `steam` binary and its own
    xdg-open can't resolve steam:// URLs, so we must forward to the host via
    ``flatpak-spawn --host``. A bare ``subprocess.Popen`` of that command
    "succeeds" (it finds flatpak-spawn) even when the *host* side fails —
    wrong host CWD, missing binary — which is why the Play button silently
    did nothing. ``spawn_watched`` fixes the CWD, watches the real exit code,
    and chains to the next candidate on failure.
    """
    log_fn(f"Play: launching via Steam (app {steam_id}) ...")
    url = f"steam://rungameid/{steam_id}"
    in_flatpak = Path("/.flatpak-info").exists()
    # Ordered candidates, each falling through to the next on non-zero exit.
    # Host xdg-open goes first: it routes steam:// to whichever Steam the user
    # actually has (native *or* Flatpak com.valvesoftware.Steam), whereas a
    # bare `steam` binary only exists for native installs.
    if in_flatpak and shutil.which("flatpak-spawn"):
        candidates = [
            ["flatpak-spawn", "--host", "xdg-open", url],
            ["flatpak-spawn", "--host", "steam", url],
            ["xdg-open", url],
        ]
    else:
        candidates = [
            ["xdg-open", url],
            ["steam", url],
        ]

    def _try(idx: int) -> None:
        if idx >= len(candidates):
            log_fn("Play error: could not reach Steam (no working launcher).")
            return
        spawn_watched(
            candidates[idx],
            f"Play steam://{steam_id}",
            log_fn,
            on_fail=lambda: _try(idx + 1),
            log_success=True,
        )

    _try(0)


def launch_via_heroic(heroic_app_names: list, log_fn=_noop_log) -> bool:
    """Launch through Heroic (heroic://launch). Returns False if the game
    isn't in a Heroic library (caller may fall through to Proton).

    Same chain-on-failure pattern as launch_via_steam: xdg-open only works
    when a heroic:// scheme handler is registered on the host, which AppImage
    Heroic installs don't do — fall through to invoking the Heroic flatpak /
    binary directly with the URL as argument (Heroic accepts it via its
    protocol Exec line)."""
    from Utils.wine_proton.heroic_finder import find_heroic_launch_info
    info = find_heroic_launch_info(heroic_app_names)
    if info is None:
        log_fn("Play: game not found in Heroic library.")
        return False
    store, app_name = info
    url = f"heroic://launch/{store}/{app_name}"
    log_fn(f"Play: launching via Heroic ({store}/{app_name}) ...")

    in_flatpak = Path("/.flatpak-info").exists()
    host = (["flatpak-spawn", "--host"]
            if in_flatpak and shutil.which("flatpak-spawn") else [])
    candidates = [
        [*host, "xdg-open", url],
        [*host, "flatpak", "run", "com.heroicgameslauncher.hgl", url],
        [*host, "heroic", url],
    ]

    def _try(idx: int) -> None:
        if idx >= len(candidates):
            log_fn("Play error: could not reach Heroic (no working launcher).")
            return
        spawn_watched(
            candidates[idx],
            f"Play heroic://{store}/{app_name}",
            log_fn,
            on_fail=lambda: _try(idx + 1),
            log_success=True,
        )

    _try(0)
    return True


def launch_via_lutris(slugs: list, log_fn=_noop_log) -> bool:
    """Launch through Lutris (lutris:rungame/<slug>). Returns False if the
    game isn't in a Lutris library (caller may fall through to Proton).

    Lutris runs the game itself — its configured runner, env and runtime —
    so this works for both flavors of Lutris install. Flatpak Lutris is
    invoked with ``flatpak run``; from inside our own sandbox everything is
    forwarded to the host via ``flatpak-spawn --host`` (same chain-on-failure
    pattern as launch_via_steam)."""
    from Utils.wine_proton.lutris_finder import find_lutris_launch_info
    try:
        info = find_lutris_launch_info(slugs)
    except Exception:
        info = None
    if info is None:
        log_fn("Play: game not found in Lutris library.")
        return False
    slug, lutris_is_flatpak = info
    url = f"lutris:rungame/{slug}"
    log_fn(f"Play: launching via Lutris ({slug}"
           f"{', flatpak' if lutris_is_flatpak else ''}) ...")

    in_flatpak = Path("/.flatpak-info").exists()
    host = (["flatpak-spawn", "--host"]
            if in_flatpak and shutil.which("flatpak-spawn") else [])
    if lutris_is_flatpak:
        # Most direct for the flatpak; xdg-open as a backstop (routes the
        # lutris: URL to whichever Lutris registered the scheme handler).
        candidates = [
            [*host, "flatpak", "run", "net.lutris.Lutris", url],
            [*host, "xdg-open", url],
        ]
    else:
        # Native and AppImage installs both register the ``lutris:`` URL
        # scheme with the desktop, so xdg-open reaches them without a
        # ``lutris`` binary on PATH (AppImage installs have none). The bare
        # ``lutris`` command is only a fallback for the rare setup where the
        # scheme isn't registered but the binary is installed.
        candidates = [
            [*host, "xdg-open", url],
            [*host, "lutris", url],
        ]
        # AppImage installs aren't launchable by command or reachable via the
        # lutris: scheme (which may be registered to a *different* Lutris, e.g.
        # a co-installed Flatpak). When the user has pointed us at the AppImage
        # file, run it directly with the URL first so the request reaches the
        # instance that actually owns the game — and so Play can start Lutris
        # when it isn't already open.
        from Utils.ui_config import load_lutris_appimage_path
        appimage = load_lutris_appimage_path()
        if appimage and Path(appimage).is_file():
            candidates.insert(0, [*host, appimage, url])

    def _try(idx: int) -> None:
        if idx >= len(candidates):
            log_fn("Play error: could not reach Lutris (no working launcher).")
            return
        spawn_watched(
            candidates[idx],
            f"Play lutris:{slug}",
            log_fn,
            on_fail=lambda: _try(idx + 1),
            log_success=True,
        )

    _try(0)
    return True


# ---------------------------------------------------------------------------
# Bethesda tool-prefix setup (ported from wizards/_proton_prefix.py, which
# imports customtkinter and therefore can't be reused from Qt)
# ---------------------------------------------------------------------------

def link_plugins_txt(game, pfx: Path, log_fn=_noop_log) -> None:
    """Symlink the deployed profile's plugins.txt into a tool prefix.

    No-op for games without the Bethesda plugins.txt machinery.
    """
    if not hasattr(game, "_symlink_plugins_txt"):
        return
    profile = ""
    try:
        profile = game.get_last_deployed_profile() or ""
    except Exception:
        pass
    try:
        game._symlink_plugins_txt(profile or "default", log_fn, prefix_root=pfx)
    except Exception as exc:
        log_fn(f"plugins.txt link failed: {exc}")


def link_mygames(game, pfx: Path, log_fn=_noop_log) -> None:
    """Symlink the game prefix's My Games/<Game> dir into a tool prefix.

    Gives tools that read the game INIs (xEdit needs Skyrim.ini or it exits
    with a fatal error) the same files the game itself uses.
    """
    game_pfx = game.get_prefix_path() if hasattr(game, "get_prefix_path") else None
    docs = getattr(game, "_MYGAMES_DOCS", None)
    sub = getattr(game, "_MYGAMES_SUBPATH", None)
    if game_pfx is None or docs is None or sub is None:
        return
    src = game_pfx / docs / sub
    if not src.is_dir():
        log_fn(f"game-prefix My Games folder not found ({src}) — skipping link.")
        return
    dst = pfx / docs / sub
    if dst.is_symlink() or dst.exists():
        return
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.symlink_to(src, target_is_directory=True)
        log_fn(f"linked My Games → {dst}")
    except OSError as exc:
        log_fn(f"My Games link failed: {exc}")


_DOCUMENTS_REL = Path("drive_c/users/steamuser/Documents")


def link_game_documents(game, pfx: Path, subpath, log_fn=_noop_log) -> None:
    """Link the game prefix's Documents/<subpath> folder into a tool prefix.

    Some tools (e.g. Witcher 3 Script Merger) put a FileSystemWatcher on the
    game's user-documents folder (Documents\\The Witcher 3, where the mod
    load order lives) and crash on construction if it doesn't exist.  A fresh
    isolated/shared tool prefix has no such folder, so we symlink the game
    prefix's real one in (keeping the load order in sync).  If the game prefix
    doesn't have it either, create an empty directory so the watcher is happy.
    """
    sub = Path(subpath)
    dst = pfx / _DOCUMENTS_REL / sub
    if dst.is_symlink() or dst.exists():
        return
    game_pfx = game.get_prefix_path() if hasattr(game, "get_prefix_path") else None
    src = (Path(game_pfx) / "pfx" / _DOCUMENTS_REL / sub
           if game_pfx is not None else None)
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src is not None and src.is_dir():
            dst.symlink_to(src, target_is_directory=True)
            log_fn(f"linked Documents/{sub} → {dst}")
        else:
            dst.mkdir(parents=True, exist_ok=True)
            log_fn(f"created empty Documents/{sub} in tool prefix "
                   "(game prefix copy not found).")
    except OSError as exc:
        log_fn(f"Documents/{sub} link failed: {exc}")


def enable_show_dotfiles(proton_script: Path, env: dict,
                         log_fn=_noop_log) -> None:
    """Set Wine's ``ShowDotFiles=Y`` in the prefix behind *proton_script*/*env*.

    Enables browsing of Unix dot-dirs (e.g. under Z:) from Wine file dialogs so
    tools can reach mod-manager data. Idempotent — ``reg add /f`` overwrites any
    existing value — so it's safe to call on every prefix resolution, not just
    on first creation; that also repairs prefixes made before this behaviour.
    """
    from Utils.wine_proton.steam_finder import proton_run_command
    try:
        subprocess.run(
            # runinprefix: no steam.exe shim, so the write doesn't flash the
            # game as "Running" in Steam (prefix already exists by this point).
            proton_run_command(proton_script, "runinprefix", "reg", "add",
                               r"HKCU\Software\Wine", "/v", "ShowDotFiles",
                               "/t", "REG_SZ", "/d", "Y", "/f", env=env),
            env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=30,
        )
    except Exception as exc:
        log_fn(f"ShowDotFiles: could not enable ({exc}).")


def get_tool_prefix_env(
    exe_path: Path, proton_name: str, prefix_dir: Path | None = None,
    steam_id: str | None = None,
) -> tuple[Path, Path, dict] | None:
    """Resolve (proton_script, prefix_dir, env) for a tool's isolated prefix.

    proton_name is the display name from the dropdown (e.g. "Proton 10.0").
    Returns None if the Proton version can't be found. The prefix directory is
    created if missing; wineboot initialises it when brand new (synchronous,
    up to 60s — call from a worker thread).

    *steam_id* is accepted for call-site symmetry but intentionally NOT used to
    set SteamAppId — see the app-context note below (the tool env pins app 0 so
    Steam Input doesn't apply the game's controller profile to the tool).
    """
    from Utils.wine_proton.steam_finder import (
        find_any_installed_proton,
        find_steam_root_for_proton_script,
        proton_run_command,
    )
    proton_script = find_any_installed_proton(proton_name)
    if proton_script is None:
        return None

    steam_root = find_steam_root_for_proton_script(proton_script)
    if steam_root is None:
        return None

    if prefix_dir is None:
        prefix_dir = isolated_prefix_dir(exe_path, proton_script.parent.name)
    is_new = not (prefix_dir / "pfx").is_dir()
    prefix_dir.mkdir(parents=True, exist_ok=True)

    env = strip_appimage_env(os.environ.copy())
    env["STEAM_COMPAT_DATA_PATH"] = str(prefix_dir)
    env["STEAM_COMPAT_CLIENT_INSTALL_PATH"] = str(steam_root)
    # App *context* of 0 (not the game's AppId): lsteamclient asserts when it
    # attaches with no app context at all, so it needs *some* value — but the
    # real game AppId also makes Steam Input bind the game's controller profile
    # to the tool (mouse-less, no on-screen keyboard, trackpad-as-mouse gone),
    # even though "runinprefix" keeps the game from showing as Running. Tools in
    # an isolated prefix don't need SteamAPI_Init to see the *game*, so app 0
    # keeps lsteamclient happy while leaving the desktop/OSK input profile in
    # place. The game's own launch path still sets the real AppId (where the
    # profile swap is wanted).
    env.setdefault("SteamAppId", "0")
    env.setdefault("SteamGameId", "0")

    if is_new:
        try:
            subprocess.run(
                # Must stay on the "run" verb: it's what triggers Proton's
                # full prefix setup (dist files, DLL overrides, tracked_files)
                # on a brand-new prefix — "runinprefix" deliberately skips it.
                proton_run_command(proton_script, "run", "wineboot", "--init",
                                   env=env),
                env=env,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=60,
            )
        except Exception:
            pass

    # Enable "Show dotfiles" so tools can browse Unix dot-dirs under Z:.
    # Applied on every resolution (idempotent) — always ensures the property is
    # set, and repairs prefixes created before this behaviour existed.
    enable_show_dotfiles(proton_script, env)

    return proton_script, prefix_dir, env


def prepare_tool_prefix(exe_path: Path, proton_name: str, game,
                        log_fn=_noop_log) -> tuple[Path, Path, dict] | None:
    """get_tool_prefix_env + the Bethesda registry/plugins.txt/My Games setup.

    Mirrors Tk's ExeConfigPanel._get_selected_tool_env. Synchronous (wineboot
    on first use) — call from a worker thread.
    """
    result = get_tool_prefix_env(
        exe_path, proton_name, steam_id=effective_steam_id(game),
    )
    if result is None:
        log_fn(f"Prefix tools: could not find Proton '{proton_name}'.")
        return None
    proton_script, prefix_dir, env = result
    if getattr(game, "synthesis_registry_name", None):
        from Utils.wine_proton.bethesda_registry import maybe_register_for_game
        maybe_register_for_game(
            prefix_dir=prefix_dir,
            proton_script=proton_script,
            env=env,
            game=game,
            log_fn=log_fn,
        )
    pfx = prefix_dir / "pfx"
    link_plugins_txt(game, pfx, lambda m: log_fn(f"Prefix tools: {m}"))
    link_mygames(game, pfx, lambda m: log_fn(f"Prefix tools: {m}"))
    return result


# ---------------------------------------------------------------------------
# Wizard-tool prefix placement (ported from wizards/_proton_prefix.py; file
# formats identical so choices are shared with the Tk wizards)
# ---------------------------------------------------------------------------

# Prefix-placement modes persisted per-exe alongside the Proton override.
PREFIX_MODE_ISOLATED = "isolated"  # prefix_<Proton>/ next to the exe (default)
PREFIX_MODE_SHARED = "shared"      # wine_prefixes/shared_<Proton>/, one per Proton
PREFIX_MODE_GAME = "game"          # reuse the game's own prefix

_LAUNCH_ENV_FILE = "launch_env.json"
_LAUNCH_ARGS_FILE = "launch_args.json"
_ENV_VAR_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*=')


def shared_prefix_dir(proton_dir_name: str) -> Path:
    """Return the shared tool prefix dir for a Proton version (one per version).

    Lives under the app config ``wine_prefixes/`` folder so it is shared by
    every wizard tool that opts into the shared prefix and survives Clear Cache.
    """
    from Utils.config_paths import get_wine_prefixes_dir
    return get_wine_prefixes_dir() / f"shared_{proton_dir_name}"


def load_prefix_mode(game, exe_name: str) -> str:
    """Return the saved prefix-placement mode for exe_name (isolated default)."""
    val = _read_launch_mode_data(game).get(f"__prefix_mode_{exe_name}")
    return val if val in (PREFIX_MODE_SHARED, PREFIX_MODE_GAME) else PREFIX_MODE_ISOLATED


def save_prefix_mode(game, exe_name: str, mode: str) -> None:
    """Persist the prefix-placement mode for exe_name (isolated = remove key)."""
    _write_launch_mode_key(
        game, f"__prefix_mode_{exe_name}",
        mode if mode in (PREFIX_MODE_SHARED, PREFIX_MODE_GAME) else None)


def load_skip_proton_step(game, exe_name: str) -> bool:
    """Whether the wizard's "Choose Proton Version" step should continue by itself
    with the saved configuration ("Always use this configuration"). Off by default."""
    return bool(_read_launch_mode_data(game).get(f"__skip_proton_step_{exe_name}", False))


def save_skip_proton_step(game, exe_name: str, enabled: bool) -> None:
    """Persist the "always use this configuration" choice (off = remove key)."""
    _write_launch_mode_key(game, f"__skip_proton_step_{exe_name}", True if enabled else None)


def load_winetricks_style(game, exe_name: str) -> bool:
    """Whether exe_name should launch via plain Wine (winetricks-style)
    instead of the proton script. Off by default; opt-in per tool."""
    return bool(_read_launch_mode_data(game).get(
        f"__winetricks_style_{exe_name}", False))


def save_winetricks_style(game, exe_name: str, enabled: bool) -> None:
    """Persist the winetricks-style launch choice (off = remove key)."""
    _write_launch_mode_key(game, f"__winetricks_style_{exe_name}",
                           True if enabled else None)


def load_tool_launch_env(exe: Path | None) -> str:
    """Return the saved env-var string for this exe ('' if none)."""
    if exe is None:
        return ""
    p = exe.parent / _LAUNCH_ENV_FILE
    try:
        return json.loads(p.read_text(encoding="utf-8")).get(exe.name) or ""
    except (OSError, ValueError):
        return ""


def save_tool_launch_env(exe: Path | None, text: str) -> None:
    """Persist the env-var string in launch_env.json next to the exe."""
    if exe is None:
        return
    p = exe.parent / _LAUNCH_ENV_FILE
    try:
        data = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
    except (OSError, ValueError):
        data = {}
    if text:
        data[exe.name] = text
    else:
        data.pop(exe.name, None)
    try:
        if data:
            p.write_text(json.dumps(data, indent=2), encoding="utf-8")
        elif p.is_file():
            p.unlink()
    except OSError:
        pass


def load_tool_launch_args(exe: Path | None) -> str:
    """Return the saved extra launch-args string for this exe ('' if none)."""
    if exe is None:
        return ""
    p = exe.parent / _LAUNCH_ARGS_FILE
    try:
        return json.loads(p.read_text(encoding="utf-8")).get(exe.name) or ""
    except (OSError, ValueError):
        return ""


def save_tool_launch_args(exe: Path | None, text: str) -> None:
    """Persist the extra launch-args string in launch_args.json next to the exe."""
    if exe is None:
        return
    p = exe.parent / _LAUNCH_ARGS_FILE
    try:
        data = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
    except (OSError, ValueError):
        data = {}
    if text:
        data[exe.name] = text
    else:
        data.pop(exe.name, None)
    try:
        if data:
            p.write_text(json.dumps(data, indent=2), encoding="utf-8")
        elif p.is_file():
            p.unlink()
    except OSError:
        pass


def parse_launch_args(text: str) -> list:
    """Split a launch-args string into a list of tokens (shell-quoting aware)."""
    text = (text or "").strip()
    if not text:
        return []
    try:
        return shlex.split(text)
    except ValueError:
        return text.split()


def parse_env_overrides(text: str) -> dict:
    """Parse a space-separated KEY=VALUE string into a dict (bad tokens skipped)."""
    text = (text or "").strip()
    if not text:
        return {}
    try:
        tokens = shlex.split(text)
    except ValueError:
        tokens = text.split()
    out: dict = {}
    for token in tokens:
        if _ENV_VAR_RE.match(token):
            k, v = token.split("=", 1)
            out[k] = v
    return out


def game_running_in_prefix(compat_data: "str | Path", proc_root: "str | Path" = "/proc") -> bool:
    """True if a game launched through Steam/Proton is running in *compat_data*.

    Recognised by the two ways a game reaches a prefix: Steam's ``reaper
    SteamLaunch AppId=<id>`` wrapper (the compat folder is named after the app id)
    and ``proton waitforexitandrun`` with ``STEAM_COMPAT_DATA_PATH`` set to it.
    Wizard tools use ``runinprefix`` and are deliberately not matched.
    """
    compat = Path(compat_data)
    steam_marker = f"AppId={compat.name}".encode()
    try:
        pids = [p for p in Path(proc_root).iterdir() if p.name.isdigit()]
    except OSError:
        return False
    for pid in pids:
        try:
            cmd = (pid / "cmdline").read_bytes()
        except OSError:
            continue
        if b"SteamLaunch" in cmd and steam_marker in cmd:
            return True
        if b"waitforexitandrun" in cmd:
            try:
                env = (pid / "environ").read_bytes().split(b"\0")
            except OSError:
                continue
            if f"STEAM_COMPAT_DATA_PATH={compat}".encode() in env:
                return True
    return False


def shutdown_prefix_wineserver(proton_script: Path, compat_data: Path,
                               log_fn=None) -> None:
    """Kill leftover wine processes still attached to a tool prefix.

    Proton sidecars (xalia.exe, services.exe, explorer.exe) can keep the
    prefix's wineserver alive indefinitely after the tool itself closes;
    they outlive the app and linger until the desktop session ends.

    Never when the game itself is running in this prefix: ``wineserver -k`` takes
    every process in it down, so closing BethINI 19 seconds after pressing Play
    killed the game that was still starting (2026-09-26, Gate To Sovngarde).
    """
    try:
        if game_running_in_prefix(compat_data):
            if log_fn is not None:
                log_fn("the game is running in this prefix — leaving its wineserver alone")
            return
    except Exception:
        pass
    try:
        script = Path(proton_script)
        if script.name in ("wine", "wine64"):
            # Lutris wine binary: wineserver sits next to wine.
            bin_dir = script.parent if (script.parent / "wineserver").is_file() else None
        else:
            proton_dir = script.parent
            bin_dir = next(
                (proton_dir / d / "bin" for d in ("files", "dist")
                 if (proton_dir / d / "bin" / "wineserver").is_file()),
                None,
            )
        if bin_dir is None:
            return
        env = strip_appimage_env(os.environ.copy())
        pfx = Path(compat_data) / "pfx"
        env["WINEPREFIX"] = str(pfx if pfx.exists() else Path(compat_data))
        env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
        cmd = _apply_run_host_shim(
            [str(bin_dir / "wineserver"), "-k"], pfx,
            "wineserver shutdown", log_fn or _noop_log,
        )
        subprocess.run(
            cmd,
            env=env, timeout=15,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        if log_fn is not None:
            log_fn("tool prefix wineserver shut down")
    except Exception:
        pass


def get_game_prefix_env(game, log_fn=_noop_log, *,
                        allow_runner_fallback: bool = False):
    """Resolve (proton_script, compat_data, env) for the game's OWN prefix.

    Reuses the existing game prefix (already initialised by the game), so no
    wineboot is run. Picks the Proton version Steam assigns to the game;
    with *allow_runner_fallback* it falls back to the prefix's recorded
    runner / any installed Proton when there is no Steam mapping (Heroic and
    GOG installs — mirrors the Tk downgrade/Morrowind wizards' resolver).
    Returns None on failure (after logging why).
    """
    from Utils.wine_proton.steam_finder import (
        find_proton_for_game,
        find_steam_root_for_proton_script,
    )
    pfx = game.get_prefix_path() if hasattr(game, "get_prefix_path") else None
    if pfx is None or not Path(pfx).is_dir():
        log_fn("game prefix not found — deploy/launch the game once, or pick "
               "a different prefix option.")
        return None

    # Classic lutris-wine prefixes run tools with the Lutris runner's own
    # wine binary (proton_run_command handles the wine-binary form); the
    # prefix root doubles as the compat-data path.
    from Utils.wine_proton.proton_tools import _resolve_lutris_wine_env
    wine_bin, wenv = _resolve_lutris_wine_env(Path(pfx), log_fn)
    if wine_bin is not None:
        return wine_bin, Path(pfx), wenv

    from Utils.wine_proton.proton_prefix import resolve_compat_data
    steam_id = effective_steam_id(game)
    proton_script = find_proton_for_game(steam_id) if steam_id else None
    if proton_script is None and allow_runner_fallback:
        from Utils.wine_proton.proton_prefix import read_prefix_runner
        from Utils.wine_proton.steam_finder import find_any_installed_proton
        preferred_runner = read_prefix_runner(resolve_compat_data(Path(pfx)))
        if not preferred_runner:
            # Fresh Lutris umu prefixes record the runner in the game yml
            # rather than config_info.
            try:
                from Utils.wine_proton.lutris_finder import (
                    find_lutris_proton_name_for_prefix,
                )
                preferred_runner = find_lutris_proton_name_for_prefix(Path(pfx)) or ""
            except Exception:
                preferred_runner = ""
        proton_script = find_any_installed_proton(preferred_runner)
        if proton_script is not None:
            log_fn(f"using fallback Proton tool {proton_script.parent.name} "
                   "(no per-game Steam mapping found).")
    if proton_script is None:
        log_fn("could not resolve the game's Proton version — pick a "
               "different prefix option.")
        return None
    steam_root = find_steam_root_for_proton_script(proton_script)
    if steam_root is None:
        return None
    # Steam layout: compat data is the pfx's parent; Heroic/Lutris layouts:
    # the prefix root itself.
    compat_data = resolve_compat_data(Path(pfx))
    env = strip_appimage_env(os.environ.copy())
    env["STEAM_COMPAT_DATA_PATH"] = str(compat_data)
    env["STEAM_COMPAT_CLIENT_INSTALL_PATH"] = str(steam_root)
    if steam_id:
        env.setdefault("SteamAppId", str(steam_id))
        env.setdefault("SteamGameId", str(steam_id))
    return proton_script, compat_data, env


def force_xwayland_env(env: dict, log_fn=_noop_log) -> dict:
    """Blank WAYLAND_DISPLAY in *env* so Wine falls back to winex11/XWayland.

    Wine's native Wayland driver (winewayland.drv) has no on-screen surface for
    embedded child GL windows: it renders them into an offscreen buffer whose
    blit-back to visible pixels is broken on some compositor/Nvidia setups. The
    symptom is a blank/black 3D preview pane in wizard tools like BodySlide and
    Outfit Studio while the top-level window renders fine (traced as
    ``client_surface_update_offscreen ... offscreen 1`` on the preview HWND).

    With no WAYLAND_DISPLAY socket in the environment, winewayland.drv bails and
    Wine uses winex11 through XWayland, where child-window compositing works.
    This keeps the user in their Wayland desktop session — no X11 login needed —
    and is version-agnostic (works regardless of whether PROTON_ENABLE_WAYLAND
    was set). No-op when the host isn't a Wayland session.
    """
    if not env.get("WAYLAND_DISPLAY"):
        return env
    env["WAYLAND_DISPLAY"] = ""
    log_fn("forcing XWayland for tool preview (blanking WAYLAND_DISPLAY)")
    return env


def resolve_tool_prefix(exe: Path, game, proton_name: str, prefix_mode: str,
                        log_fn=_noop_log, *,
                        isolated_prefix_dir: "Path | None" = None):
    """Resolve (proton_script, compat_data, env) for a wizard tool's prefix.

    Honours the chosen placement mode:
      * isolated — creates/initialises prefix_<ProtonName>/ next to the exe,
                   or *isolated_prefix_dir* when given (tools whose exe sits
                   somewhere a prefix shouldn't go, e.g. Creation Kit in the
                   game root, relocate it)
      * shared   — creates/initialises wine_prefixes/shared_<ProtonName>/
      * game     — reuses the game's own prefix (no init)
    Saved per-exe env-var overrides (launch_env.json) are merged into env.
    First use of an isolated/shared prefix runs a synchronous wineboot —
    only call from a worker thread. Returns None on failure.

    Port of the Tk ProtonPrefixStepMixin._get_tool_env (note the different
    tuple order: compat_data before env, matching get_tool_prefix_env).
    """
    if prefix_mode == PREFIX_MODE_GAME:
        result = get_game_prefix_env(game, log_fn=log_fn)
    else:
        target = isolated_prefix_dir
        if prefix_mode == PREFIX_MODE_SHARED:
            from Utils.wine_proton.steam_finder import find_any_installed_proton
            proton_script = find_any_installed_proton(proton_name)
            if proton_script is None:
                log_fn(f"could not find Proton '{proton_name}'.")
                return None
            target = shared_prefix_dir(proton_script.parent.name)
        result = get_tool_prefix_env(
            exe, proton_name, prefix_dir=target,
            steam_id=effective_steam_id(game),
        )
    if result is None:
        return None
    proton_script, compat_data, env = result
    # Force XWayland for the tool's embedded 3D preview (BodySlide/Outfit Studio
    # etc). Applied before saved overrides so a user who explicitly wants native
    # Wayland can re-add WAYLAND_DISPLAY via launch_env.json.
    force_xwayland_env(env, log_fn)
    extra = parse_env_overrides(load_tool_launch_env(exe))
    if extra:
        env.update(extra)
        log_fn("applying saved env vars: "
               + " ".join(f"{k}={v}" for k, v in extra.items()))
    # Marker consumed by run_tool_logged: launch this tool winetricks-style
    # (plain wine, no proton session — see run_tool_winetricks_style). Set
    # here so every wizard honours the Proton-step checkbox without each
    # run call having to look the setting up itself.
    if load_winetricks_style(game, exe.name):
        env["AMM_WINETRICKS_STYLE"] = "1"
    return proton_script, compat_data, env


def _wine_process_alive(exe_name: str) -> bool:
    """True if some process's argv[0] ends with *exe_name* (case-insensitive).

    Wine-hosted GUI exes show up with their whole wine-style path as argv[0]
    (e.g. ``Z:\\...\\WitcherScriptMerger.exe``) in a process distinct from the
    ``proton runinprefix`` launcher chain that spawned it — see
    :func:`run_tool_logged`. Matches only argv[0]'s suffix, not the full
    cmdline blob, so an unrelated process that merely *mentions* the name
    (a shell history line, an editor argument, this very diagnostic) can't
    false-positive.
    """
    needle = exe_name.lower()
    for cmdline_path in glob.glob("/proc/[0-9]*/cmdline"):
        try:
            with open(cmdline_path, "rb") as f:
                data = f.read()
        except OSError:
            continue
        argv0 = data.split(b"\x00", 1)[0].decode("utf-8", "replace")
        if argv0.lower().endswith(needle):
            return True
    return False


# A launcher that detaches from a still-open tool (some .NET/WinForms apps drop
# their inherited stdout pipe once the window is up) does so within seconds of
# starting. One that ran longer than this ended because the tool was closed.
_TOOL_DETACH_WINDOW_S = 15.0


class ToolPresenceWatcher:
    """Watches, while a tool's launcher runs, whether the tool's real .exe ever
    appears. If it was seen running and is gone when the launcher exits, the user
    simply closed it — no grace period needed (a launcher that quit after 7 s
    used to cost a fixed 20 s wait, 2026-09-26)."""

    def __init__(self, exe_name: str, alive_fn=None, interval: float = 0.5):
        self._name = exe_name
        self._alive = alive_fn or _wine_process_alive
        self._interval = interval
        self.seen = False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="tool-presence")
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set() and not self.seen:
            try:
                if self._alive(self._name):
                    self.seen = True
                    return
            except Exception:
                pass
            self._stop.wait(self._interval)

    def stop(self) -> bool:
        """Stop watching; True if the tool was seen running."""
        self._stop.set()
        self._thread.join(1.0)
        return self.seen


def await_real_tool_exit(exe_name: str, label: str, log_fn, launched_at: float, *,
                         alive_fn=None, sleep_fn=None, clock=None,
                         detach_window_s: float = _TOOL_DETACH_WINDOW_S,
                         grace_polls: int = 80,
                         seen_during_run: bool = False) -> None:
    """After the launcher chain exits, wait until the real tool is gone.

    The tracked process is the launcher, not necessarily the GUI. If it exited
    *quickly* (within *detach_window_s* of starting) the tool may have detached
    and still be open, and its process can take a moment to show up in /proc — so
    grace-poll (~20 s) before concluding it never spawned one. If the launcher ran
    for longer, it ended because the user closed the tool: one immediate check is
    enough. A fixed 20 s wait in that normal case left the wizard sitting on its
    "Done" page for 19 s after BethINI had closed, and the cleanup that follows
    (wineserver -k, modlist refresh) then hit whatever the user had started in the
    meantime — Play, on 2026-09-26.
    """
    alive = alive_fn or _wine_process_alive
    sleep = sleep_fn or _time.sleep
    elapsed = (clock or _time.monotonic)() - launched_at
    # Seen running while the launcher ran, or the launcher lived long: one check is
    # enough (if it is still open we wait below). Only a tool never seen, whose
    # launcher exited quickly, gets the grace period for a late-appearing process.
    polls = 1 if (seen_during_run or elapsed >= detach_window_s) else grace_polls
    seen_alive = False
    for i in range(polls):
        if alive(exe_name):
            seen_alive = True
            break
        if i < polls - 1:
            sleep(0.25)
    if seen_alive:
        log_fn(f"{label}: launcher exited but the tool is still running — "
               "waiting for the real window to close.")
        while alive(exe_name):
            sleep(1)


def run_tool_logged(
    proton_script: Path,
    exe: Path,
    env: dict,
    log_fn=_noop_log,
    *,
    extra_args: "list[str] | None" = None,
    cwd: "Path | None" = None,
    label: str | None = None,
    winedebug: str = "+err,+warn,fixme-all",
) -> int:
    """Launch *exe* through Proton and stream its output to *log_fn*.

    Replaces the old ``Popen(..., stdout=DEVNULL, stderr=DEVNULL)`` pattern the
    wizard tools all used, which silently swallowed crash traces (e.g.
    WitcherScriptMerger dying instantly with no visible cause). We now:

      * force ``WINEDEBUG`` (unless the caller already set one in *env*) so
        Wine-side load failures are emitted, and
      * merge the tool's stdout+stderr and pump it line-by-line to *log_fn*.

    Blocks until the process exits (call from a worker thread) and returns the
    exit code. *proton_script* and *env* come from ``resolve_tool_prefix``;
    *extra_args* are appended after the exe (e.g. xEdit's data-path flag).
    """
    from Utils.wine_proton.steam_finder import proton_run_command

    label = label or exe.name

    # Winetricks-style launch chosen on the Proton step (marker set by
    # resolve_tool_prefix): bypass the proton script entirely and run the
    # tool the way winetricks does. The prefix location travels in env.
    if env.get("AMM_WINETRICKS_STYLE") == "1":
        prefix = env.get("STEAM_COMPAT_DATA_PATH") or env.get("WINEPREFIX")
        if prefix:
            return run_tool_winetricks_style(
                proton_script, exe, Path(prefix), log_fn=log_fn,
                extra_args=extra_args, cwd=cwd, label=label)
        log_fn(f"{label}: winetricks-style launch requested but no prefix "
               "path in env — falling back to Proton.")

    # Only set WINEDEBUG when the caller hasn't chosen its own channels
    # (BodySlide sets +wgl,+opengl for its GL trace and must win).
    env.setdefault("WINEDEBUG", winedebug)

    # "runinprefix" (not "run"): the run verb boots Proton's steam.exe shim,
    # which attaches to the Steam client and shows the game as "Running" in
    # Steam for the whole tool session (and aborts when no client is
    # reachable). The shim's other services don't apply here: the prefix was
    # already created/updated by get_tool_prefix_env's wineboot step, and every
    # caller converts its path arguments to wine paths itself.
    cmd = proton_run_command(proton_script, "runinprefix", str(exe), env=env)
    if extra_args:
        cmd = cmd + list(extra_args)
    compat_data = env.get("STEAM_COMPAT_DATA_PATH")
    cmd = _apply_run_host_shim(
        cmd, Path(compat_data) / "pfx" if compat_data else None, label, log_fn)

    try:
        proc = subprocess.Popen(
            cmd,
            env=env,
            cwd=str(cwd) if cwd is not None else str(exe.parent),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=1,
            universal_newlines=True,
        )
    except OSError as exc:
        log_fn(f"{label}: failed to launch — {exc}")
        raise

    launched_at = _time.monotonic()
    watcher = ToolPresenceWatcher(exe.name)
    assert proc.stdout is not None
    for line in proc.stdout:
        line = line.rstrip("\n")
        if line:
            log_fn(f"{label}: {line}")
    rc = proc.wait()
    seen_running = watcher.stop()
    if rc != 0:
        log_fn(f"{label}: exited with code {rc}")

    # The tracked process above is the launcher chain, not necessarily the
    # real GUI: some .NET/WinForms apps under wine detach from their
    # inherited stdout pipe once their window is up, so the launcher's
    # stdout EOFs and proc.wait() returns while the actual tool is still
    # open (observed with WitcherScriptMerger's "Fresh & Automated Edition"
    # build). Callers run wineserver -k / restore-on-close right after this
    # returns, which would tear down a still-open session — so poll for the
    # real exe to actually be gone first. No timeout on the "still open"
    # wait: a wizard tool can legitimately stay open for a long user
    # session. But the real process can take a moment to actually appear in
    # /proc after the launcher exits, so a single immediate check races and
    # can miss it (observed: the checked-once version still hit the bug) —
    # grace-poll for a few seconds before concluding it never spawned one.
    await_real_tool_exit(exe.name, label, log_fn, launched_at,
                         seen_during_run=seen_running)
    return rc


def run_tool_winetricks_style(
    proton_script: Path,
    exe: Path,
    compat_data: Path,
    log_fn=_noop_log,
    *,
    extra_args: "list[str] | None" = None,
    extra_env: "dict | None" = None,
    cwd: "Path | None" = None,
    label: str | None = None,
) -> int:
    """Launch *exe* exactly the way winetricks' "Run an arbitrary executable"
    does: plain ``wine start.exe`` against WINEPREFIX, no ``proton`` script.

    Rationale (Steam Deck): the Proton session env carries the bridge to the
    running Steam client (STEAM_COMPAT_CLIENT_INSTALL_PATH + lsteamclient), and
    some users report Steam Input still swapping to the game's controller
    profile — locking the trackpad/OSK out of the tool's UI — even with
    SteamAppId neutralised. Running an exe from the winetricks GUI never has
    that problem, because winetricks knows nothing of Steam: it inherits the
    desktop environment, sets WINEPREFIX, and calls the raw wine binary. This
    helper mirrors that launch byte-for-byte (env from ``os.environ`` + \
WINEPREFIX + Proton's bin on PATH, ``wine start.exe <exe>``), with only two
    deviations: ``/wait`` so the wizard flow can block until the tool exits,
    and ``/unix`` in place of winetricks' winepath round-trip.

    The prefix itself must already exist (still created/updated through the
    proton script — only the tool launch goes bare). Saved per-exe env-var
    overrides (launch_env.json) are merged like the Proton path does;
    *extra_env* is applied last, a value of ``None`` removes the variable.
    Blocking — call from a worker thread. Returns the exit code.
    """
    label = label or exe.name
    script = Path(proton_script)
    if script.name in ("wine", "wine64"):
        # Lutris/Heroic classic-wine prefix: the runner's wine IS the script.
        wine_bin = script
    else:
        wine_bin = next(
            (script.parent / d / "bin" / "wine" for d in ("files", "dist")
             if (script.parent / d / "bin" / "wine").is_file()),
            None,
        )
    if wine_bin is None:
        from Utils.wine_proton.protontricks import _get_proton_bin
        found = _get_proton_bin()
        wine_bin = Path(found) / "wine" if found else None
    if wine_bin is None or not wine_bin.is_file():
        log_fn(f"{label}: no bare wine binary found for {script.parent.name}.")
        return 1
    bin_dir = wine_bin.parent

    pfx = Path(compat_data) / "pfx"
    env = strip_appimage_env(os.environ.copy())
    env["WINEPREFIX"] = str(pfx if pfx.is_dir() else Path(compat_data))
    env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
    saved = parse_env_overrides(load_tool_launch_env(exe))
    if saved:
        env.update(saved)
        log_fn(f"{label}: applying saved env vars: "
               + " ".join(f"{k}={v}" for k, v in saved.items()))
    for k, v in (extra_env or {}).items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = v

    cmd = [str(wine_bin), "start.exe", "/wait", "/unix", str(exe)]
    if extra_args:
        cmd = cmd + list(extra_args)
    cmd = _apply_run_host_shim(cmd, Path(env["WINEPREFIX"]), label, log_fn)
    log_fn(f"{label}: launching with plain Wine (winetricks-style): "
           f"{' '.join(cmd)}")
    try:
        proc = subprocess.Popen(
            cmd,
            env=env,
            cwd=str(cwd) if cwd is not None else str(exe.parent),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=1,
            universal_newlines=True,
        )
    except OSError as exc:
        log_fn(f"{label}: failed to launch — {exc}")
        raise

    launched_at = _time.monotonic()
    watcher = ToolPresenceWatcher(exe.name)
    assert proc.stdout is not None
    for line in proc.stdout:
        line = line.rstrip("\n")
        if line:
            log_fn(f"{label}: {line}")
    rc = proc.wait()
    seen_running = watcher.stop()
    if rc != 0:
        log_fn(f"{label}: exited with code {rc}")

    # The tracked process above is the launcher chain, not necessarily the
    # real GUI: some .NET/WinForms apps under wine detach from their
    # inherited stdout pipe once their window is up, so the launcher's
    # stdout EOFs and proc.wait() returns while the actual tool is still
    # open (observed with WitcherScriptMerger's "Fresh & Automated Edition"
    # build). Callers run wineserver -k / restore-on-close right after this
    # returns, which would tear down a still-open session — so poll for the
    # real exe to actually be gone first. No timeout on the "still open"
    # wait: a wizard tool can legitimately stay open for a long user
    # session. But the real process can take a moment to actually appear in
    # /proc after the launcher exits, so a single immediate check races and
    # can miss it (observed: the checked-once version still hit the bug) —
    # grace-poll for a few seconds before concluding it never spawned one.
    await_real_tool_exit(exe.name, label, log_fn, launched_at,
                         seen_during_run=seen_running)
    return rc


def launch_winetricks_in_prefix(wineprefix: Path, log_fn=_noop_log) -> None:
    """Launch the winetricks GUI against *wineprefix* (a .../pfx dir),
    downloading winetricks/cabextract on demand."""
    from Utils.wine_proton.protontricks import (
        _bundled_winetricks,
        _get_proton_bin,
        cabextract_installed,
        install_cabextract,
        install_winetricks,
        winetricks_installed,
    )

    if not wineprefix.is_dir():
        log_fn("Prefix tools: no Wine prefix is available — cannot launch winetricks.")
        return
    if not winetricks_installed():
        log_fn("Prefix tools: winetricks not found — downloading …")
        if not install_winetricks(log_fn=lambda m: log_fn(f"Prefix tools: {m}")):
            return
    if not cabextract_installed():
        log_fn("Prefix tools: cabextract not found — downloading a portable copy …")
        if not install_cabextract(log_fn=lambda m: log_fn(f"Prefix tools: {m}")):
            return

    wt = _bundled_winetricks()
    env = strip_appimage_env(os.environ.copy())
    env["WINEPREFIX"] = str(wineprefix)
    path_prefix = str(wt.parent)
    from Utils.wine_proton.protontricks import wine_bin_dir_for_prefix
    proton_bin = wine_bin_dir_for_prefix(wineprefix, env) or _get_proton_bin()
    if proton_bin:
        path_prefix = proton_bin + os.pathsep + path_prefix
    env["PATH"] = path_prefix + os.pathsep + env.get("PATH", "")

    log_fn(f"Prefix tools: launching winetricks GUI against {wineprefix.parent.name} …")
    try:
        subprocess.Popen(
            [str(wt), "--gui"], env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except Exception as e:
        log_fn(f"Prefix tools error: {e}")


def launch_wine_tool_in_prefix(proton_script: Path, prefix_dir: Path, env: dict,
                               tool: str, log_fn=_noop_log) -> bool:
    """Launch a bundled wine tool (``winecfg`` / ``regedit``) inside an isolated
    tool prefix. Returns False if the launch failed.

    *proton_script*/*env* come from ``get_tool_prefix_env`` (env already carries
    STEAM_COMPAT_DATA_PATH); *prefix_dir* is that same isolated prefix. Mirrors
    proton_tools.wine_tool_command: uses Proton's ``runinprefix`` verb (running
    the raw ``files/bin/wine`` binary core-dumps on modern GE-Proton) and, inside
    our own Flatpak sandbox, forwards the launch to the host.
    """
    from Utils.wine_proton.proton_tools import _host_forward
    from Utils.wine_proton.steam_finder import proton_run_command

    env["WINEPREFIX"] = str(prefix_dir / "pfx")
    cmd = proton_run_command(proton_script, "runinprefix", tool, env=env)
    cmd = _host_forward(cmd, env, lambda m: log_fn(f"Prefix tools: {m}"))
    log_fn(f"Prefix tools: launching {tool} …")
    try:
        subprocess.Popen(cmd, env=env,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except Exception as e:
        log_fn(f"Prefix tools error: {e}")
        return False


# ---------------------------------------------------------------------------
# Launch entry points
# ---------------------------------------------------------------------------

def _script_extender_launch_exe(game) -> "Path | None":
    """The script extender loader Play has to start the game through, for a game
    that has no launcher to swap for it (Starfield, the VR games). None for
    every other."""
    return getattr(game, "script_extender_launch_exe", lambda: None)()


def _steam_starts_loader(steam_id: str, loader: Path) -> bool:
    """True when starting the game through Steam also starts *loader*.

    GE-Proton and Proton-CachyOS carry per-game fixes (protonfixes) that run the
    script extender in place of the game when it is in the game folder, unless
    the launch options turn them off. Valve's own Proton has none."""
    from Utils.steam.launch_options import steam_launch_options
    from Utils.wine_proton.steam_finder import find_proton_for_game
    proton = find_proton_for_game(steam_id)
    if proton is None:
        return False
    fix = proton.parent / "protonfixes" / "gamefixes-steam" / f"{steam_id}.py"
    try:
        if loader.name.lower() not in fix.read_text(encoding="utf-8", errors="replace").lower():
            return False
    except OSError:
        return False
    try:
        env, _ = parse_launch_options(steam_launch_options(steam_id) or "", [])
    except Exception:                                   # unreadable: assume the default
        env = {}
    return env.get("PROTONFIXES_DISABLE", "0") == "0"


def _start_loader(game, loader: Path, log_fn, steam_app: "str | None",
                  didnt_open=None) -> bool:
    """Play: start the game through its script extender loader, without a
    launcher. False when nothing was started; the log then has the reason."""
    try:
        return launch_exe_via_proton(loader, game, log_fn, steam_options_app=steam_app,
                                     play_settings_key=game_exe_key(game),
                                     didnt_open=didnt_open)
    except Exception as exc:
        log_fn(f"Run EXE: couldn't start {loader.name}: {exc!r}")
        return False


def launch_game(game, log_fn=_noop_log, didnt_open=None) -> None:
    """Launch the game itself: native command / Steam / Heroic / Proton,
    honouring the saved launch mode. Call from a worker thread.

    *didnt_open*: asks the user whether the game failed to open, when a start
    failed but may have left it running. Without it such a game isn't started
    again."""
    from Utils.xdg import host_env
    native_cmd = getattr(game, "get_launch_command", lambda: None)()
    if native_cmd is not None:
        log_fn(f"Play: launching natively: {' '.join(native_cmd)}")
        spawn_process_watched(native_cmd, env=host_env(),
                              label="Play (native)", log_fn=log_fn)
        return

    mode = load_launch_mode(game, game_exe_key(game))
    steam_id = effective_steam_id(game)
    heroic_app_names = heroic_app_names_for_launch(game)
    is_steam = game_is_steam_install(game)

    # One routing-trace line so a user's session log shows WHY a launch route
    # was chosen or skipped — "the Play button does nothing" reports are
    # undiagnosable without it.
    pkg = ("flatpak" if Path("/.flatpak-info").exists()
           else "appimage" if os.environ.get("APPIMAGE") else "host")
    log_fn(f"Play: routing — mode={mode}, steam_id={steam_id or 'none'}, "
           f"steam_library_install={is_steam}, "
           f"heroic={','.join(heroic_app_names) if heroic_app_names else 'none'}, "
           f"pkg={pkg}")

    # A game copy (a "Stock Game" folder) must be launched from its own exe:
    # Steam, Heroic and Lutris always start the install THEY know about.
    uses_copy = getattr(game, "uses_game_copy", lambda: False)()
    # Steam's launch options for the game still apply when Mosaic starts the
    # copy itself, wherever Steam would otherwise have been the launcher.
    steam_opts_app = None
    if uses_copy and steam_id:
        if mode == "steam":
            steam_opts_app = steam_id
        elif mode not in ("heroic", "lutris", "none"):        # auto: Steam if it owns it
            from Utils.wine_proton.steam_finder import library_steamapps_for
            steam_install = getattr(game, "get_steam_install_path", lambda: None)()
            if library_steamapps_for(steam_install) is not None:
                steam_opts_app = steam_id
    if uses_copy:
        if mode in ("steam", "heroic", "lutris"):
            log_fn(f"Play: launch mode is {mode}, but this profile runs on its own game "
                   f"copy ({game.get_game_path()}); {mode} would start its own install "
                   "instead, so the exe is launched directly.")
        mode = "none"

    # A launcher starts the game without its loader, except where Steam's Proton
    # swaps it in itself. So a deployed loader is started directly, and the
    # launcher is only used when that didn't start anything.
    loader = _script_extender_launch_exe(game)
    if loader is not None:
        via_steam = bool(steam_id) and (mode == "steam" or (mode == "auto" and is_steam))
        if via_steam and _steam_starts_loader(steam_id, loader):
            log_fn(f"Play: Steam's Proton starts {loader.name} by itself.")
        else:
            log_fn(f"Play: launching {loader.name} directly, so the game starts with it.")
            if _start_loader(game, loader, log_fn, steam_id if via_steam else steam_opts_app,
                             didnt_open):
                return
            log_fn(f"Play: WARNING: {loader.name} could not be started (see above). "
                   "The game starts WITHOUT it.")

    if mode == "steam":
        if steam_id:
            launch_via_steam(steam_id, log_fn)
        else:
            log_fn("Play: launch mode is Steam but game has no Steam ID.")
        return

    if mode == "heroic":
        if heroic_app_names:
            launch_via_heroic(heroic_app_names, log_fn)
        else:
            log_fn("Play: launch mode is Heroic but game has no Heroic app name.")
        return

    if mode == "lutris":
        slugs = lutris_slugs_for_launch(game)
        if slugs:
            launch_via_lutris(slugs, log_fn)
        else:
            log_fn("Play: launch mode is Lutris but the game was not found in Lutris.")
        return

    if mode != "none":  # "auto"
        if steam_id and is_steam:
            launch_via_steam(steam_id, log_fn)
            return
        if heroic_app_names and game_is_heroic_install(game):
            if launch_via_heroic(heroic_app_names, log_fn):
                return
        # Lutris last among launchers (computed lazily — the scan reads
        # Lutris's sqlite DB + yml configs).
        lutris_slugs = lutris_slugs_for_launch(game)
        if lutris_slugs:
            if launch_via_lutris(lutris_slugs, log_fn):
                return
        log_fn("Play: no Steam/Heroic/Lutris route matched — launching the "
               "game executable directly.")

    exe_path = resolve_game_exe(game)
    if exe_path is None:
        log_fn("Play: could not find the game's executable on disk.")
        return

    # Native Linux binary (no .exe/.bat suffix): run directly instead of
    # routing through Proton, which would fail on an ELF executable.
    if _is_native_binary(exe_path):
        log_fn(f"Play: launching native binary: {exe_path}")
        spawn_process_watched([str(exe_path)], env=host_env(),
                              cwd=exe_path.parent,
                              label="Play (native)", log_fn=log_fn)
        return

    launch_exe_via_proton(exe_path, game, log_fn, steam_options_app=steam_opts_app)


def _steam_options_for_copy(app_id: str, mosaic_opts: str, log_fn) -> str:
    """The launch options for a game started in place of Steam: the ones
    set in Steam for the game, as Steam would have used them. Mosaic's own
    value for the exe only applies when Steam's config can't be read -- in
    Steam launch mode it isn't even shown, so it mustn't win silently."""
    from Utils.steam.launch_options import steam_launch_options
    try:
        opts = steam_launch_options(app_id)
    except Exception as exc:  # never block a launch on reading Steam's config
        log_fn(f"Run EXE: couldn't read Steam's launch options ({exc}).")
        opts = None
    if opts is None:
        if mosaic_opts:
            log_fn(f"Run EXE: no Steam launch options found for app {app_id}; "
                   f"using Mosaic's: {mosaic_opts}")
        return mosaic_opts
    log_fn(f"Run EXE: launch options from Steam for app {app_id}: {opts or '(none)'}")
    return opts


def _runs_from_game_copy(game, exe_path: Path) -> bool:
    """True when *exe_path* is inside the game copy the active profile runs on
    (the game exe, or a script-extender loader that starts it)."""
    try:
        if not getattr(game, "uses_game_copy", lambda: False)():
            return False
        root = game.get_game_path()
        return root is not None and Path(exe_path).resolve().is_relative_to(Path(root).resolve())
    except Exception:
        return False


def _starts_the_game(game, exe_path: Path) -> bool:
    """True when *exe_path* is the loader Play uses for the game, from Play or
    picked in the dropdown."""
    loader = _script_extender_launch_exe(game)
    return loader is not None and Path(exe_path) == loader


def launch_exe_via_proton(exe_path: Path, game, log_fn=_noop_log, *,
                          steam_options_app: "str | None" = None,
                          play_settings_key: "str | None" = None,
                          didnt_open=None) -> bool:
    """Standard Proton launch path for .exe files. Call from a worker thread.
    Returns whether a process was started; if not, the log says why.

    *play_settings_key*: Play starts *exe_path*, a script extender loader, for
    the game saved under this key. Settings the loader has none of its own for
    come from there, and the loader's own launch options win over Steam's.
    *didnt_open*: see launch_game.

    Uses the game's prefix by default; a saved per-exe Proton override runs in
    an isolated prefix_<Proton>/ next to the exe (with Bethesda registry /
    plugins.txt / My Games setup mirrored from the wizard prefixes).

    Non-Steam prefixes (Lutris, Heroic, hand-made): classic lutris-wine
    prefixes run with the runner's own wine binary; Proton-managed ones run
    through umu-run (as Lutris and modern Heroic do) so the launch never
    attaches to the Steam client — no Steam ownership needed, no "running"
    status in Steam, and the Steam Linux Runtime container is used (fixes
    missing audio vs a raw `proton run`).
    """
    from Utils.wine_proton.proton_prefix import read_prefix_runner, resolve_compat_data
    from Utils.wine_proton.steam_finder import (
        find_any_installed_proton,
        find_proton_for_game,
        find_steam_root_for_proton_script,
        list_installed_proton,
        proton_run_command,
    )

    settings_key = exe_settings_key(game, exe_path)

    def _saved(load) -> str:
        return (load(game, settings_key)
                or (load(game, play_settings_key) if play_settings_key else "") or "")

    proton_override_name = _saved(load_proton_override)
    lutris_env_extra = None  # set for classic lutris-wine prefixes only
    umu_bin = None  # set for Lutris umu/Proton prefixes when umu-run exists
    if proton_override_name:
        # Try exact match first, then prefix match ("Proton 10" → "Proton 10.0")
        proton_script = find_any_installed_proton(proton_override_name)
        if proton_script is None:
            override_lower = proton_override_name.lower()
            for candidate in list_installed_proton():
                if candidate.parent.name.lower().startswith(override_lower):
                    proton_script = candidate
                    break
        if proton_script is None:
            log_fn(f"Run EXE: Proton override '{proton_override_name}' not found.")
            return False
        # Dedicated prefix, isolated from the game prefix
        compat_data = isolated_prefix_dir(exe_path, proton_script.parent.name)
        compat_data.mkdir(parents=True, exist_ok=True)
        log_fn(f"Run EXE: using {proton_script.parent.name} with isolated prefix.")
    else:
        prefix_path = (
            game.get_prefix_path()
            if hasattr(game, "get_prefix_path") else None
        )
        if prefix_path is None or not prefix_path.is_dir():
            log_fn("Run EXE: Proton prefix not configured for this game.")
            return False

        compat_data = resolve_compat_data(prefix_path)

        proton_script = None
        lutris_is_prefix = False
        try:
            from Utils.wine_proton.lutris_finder import (
                find_lutris_proton_name_for_prefix,
                find_lutris_wine_for_prefix,
                is_lutris_prefix,
                lutris_wine_env,
            )
            lutris_is_prefix = is_lutris_prefix(prefix_path)
            if lutris_is_prefix:
                # Classic lutris-wine prefix: launch with the Lutris runner's
                # own wine binary (umu/Proton-made ones use Proton below).
                wine_bin = find_lutris_wine_for_prefix(prefix_path)
                if wine_bin is not None:
                    proton_script = wine_bin
                    lutris_env_extra = lutris_wine_env(wine_bin, prefix_path)
                    log_fn(f"Run EXE: Lutris prefix — using Lutris wine "
                           f"runner {wine_bin.parent.parent.name}.")
        except Exception:
            lutris_is_prefix = False

        steam_id = effective_steam_id(game)
        if proton_script is None:
            proton_script = find_proton_for_game(steam_id) if steam_id else None
        if proton_script is None and lutris_is_prefix:
            # Fresh Lutris prefixes have no config_info yet — the runner is
            # recorded in the game's Lutris yml instead.
            lutris_runner = find_lutris_proton_name_for_prefix(prefix_path)
            if lutris_runner:
                proton_script = find_any_installed_proton(lutris_runner)
                if proton_script is not None:
                    log_fn(f"Run EXE: using Lutris-configured Proton "
                           f"{proton_script.parent.name}.")
        if proton_script is None:
            # Heroic records the game's runner in its GamesConfig — using it
            # keeps tool launches on the same Proton Heroic itself uses.
            try:
                from Utils.wine_proton.heroic_finder import (
                    find_heroic_proton_for_prefix,
                )
                proton_script = find_heroic_proton_for_prefix(prefix_path)
            except Exception:
                proton_script = None
            if proton_script is not None:
                log_fn(f"Run EXE: using Heroic-configured Proton "
                       f"{proton_script.parent.name}.")
        if proton_script is None:
            # Use the same Proton version the prefix was built with.
            preferred_runner = read_prefix_runner(compat_data)
            proton_script = find_any_installed_proton(preferred_runner)
            if proton_script is None:
                if steam_id:
                    log_fn(
                        f"Run EXE: could not find Proton version for app {steam_id}, "
                        "and no installed Proton tool was found."
                    )
                else:
                    log_fn("Run EXE: no Steam ID and no installed Proton tool was found.")
                return False
            log_fn(
                f"Run EXE: using fallback Proton tool {proton_script.parent.name} "
                "(no per-game Steam mapping found)."
            )

        # Steam-managed prefixes always live at steamapps/compatdata/<appid>;
        # anything else (Lutris, Heroic, hand-made) is a non-Steam prefix.
        steam_managed = compat_data.parent.name.lower() == "compatdata"
        if lutris_env_extra is None and (lutris_is_prefix or not steam_managed):
            # Non-Steam Proton prefix: launch through umu-run, the same
            # launcher Lutris (and modern Heroic) use. Raw `proton run`
            # attaches to the Steam client (SteamAppId + client install
            # path), so the game shows as "running" in Steam, needs to be
            # owned there, and runs outside the Steam Linux Runtime container
            # (broken audio on some setups). umu runs Proton inside the
            # container with no Steam client attach at all.
            from Utils.wine_proton.lutris_finder import find_umu_run
            umu_bin = find_umu_run()
            if umu_bin is None:
                log_fn("Run EXE: umu-run not found — falling back to Proton "
                       "without the Steam Linux Runtime container.")

    env = strip_appimage_env(os.environ.copy())
    if lutris_env_extra is not None:
        # Bare wine invocation: WINEPREFIX + runner libs; no Steam client or
        # compat-data plumbing applies.
        env.update(lutris_env_extra)
    elif umu_bin is not None:
        # umu derives its own compat plumbing from WINEPREFIX + PROTONPATH;
        # deliberately no STEAM_COMPAT_* / SteamAppId here — that's what
        # makes the launch independent of the Steam client. Proton resolves
        # the actual prefix as $WINEPREFIX/pfx (umu adds a pfx → . self-link
        # when absent), so WINEPREFIX is the compat-data root — except for
        # Lutris-shaped prefixes (drive_c at the prefix path itself; for a
        # bare hand-made prefix resolve_compat_data returns the parent,
        # which would be a different prefix).
        env["WINEPREFIX"] = str(prefix_path if lutris_is_prefix
                                else compat_data)
        env["PROTONPATH"] = str(proton_script.parent)
        env.setdefault("GAMEID", "umu-default")
    else:
        steam_root = find_steam_root_for_proton_script(proton_script)
        if steam_root is None:
            log_fn("Run EXE: could not determine Steam root for the selected Proton tool.")
            return False
        env["STEAM_COMPAT_DATA_PATH"] = str(compat_data)
        env["STEAM_COMPAT_CLIENT_INSTALL_PATH"] = str(steam_root)
        # Proton expects these to locate the game install and per-game shader/
        # compat caches; without them GE-Proton falls back to app ID 0.
        game_path = game.get_game_path() if hasattr(game, "get_game_path") else None
        if game_path and not proton_override_name:
            env["STEAM_COMPAT_INSTALL_PATH"] = str(game_path)
        if not proton_override_name:
            steam_id = effective_steam_id(game)
            if steam_id:
                env.setdefault("SteamAppId", steam_id)
                env.setdefault("SteamGameId", steam_id)

    if proton_override_name:
        # Bethesda games: mirror the wizard-prefix setup so tools in the
        # isolated prefix see the game path (registry), the deployed
        # plugins.txt and the game's My Games INIs. All no-ops otherwise.
        if getattr(game, "synthesis_registry_name", None):
            from Utils.wine_proton.bethesda_registry import maybe_register_for_game
            maybe_register_for_game(
                prefix_dir=compat_data,
                proton_script=proton_script,
                env=env,
                game=game,
                log_fn=log_fn,
            )
        pfx = compat_data / "pfx"
        link_plugins_txt(game, pfx, lambda m: log_fn(f"Run EXE: {m}"))
        link_mygames(game, pfx, lambda m: log_fn(f"Run EXE: {m}"))

    try:
        extra_args = shlex.split(_saved(load_exe_args))
    except ValueError as e:
        log_fn(f"Run EXE: invalid arguments — {e}")
        return False

    runner_name = (proton_script.parent.parent.name
                   if lutris_env_extra is not None else proton_script.parent.name)
    if umu_bin is not None:
        runner_name = f"{runner_name} (umu)"
    log_fn(f"Run EXE: launching {exe_path.name} via {runner_name} ...")

    # Apply launch-option env vars before building the command: when the
    # command gets wrapped in flatpak-spawn --host, proton_run_command
    # forwards the env diff via --env= flags, so env must be final here.
    launch_opts = _saved(load_launch_options)
    if steam_options_app and not (
            play_settings_key and load_launch_options(game, settings_key)):
        launch_opts = _steam_options_for_copy(steam_options_app, launch_opts, log_fn)
    env_updates, _ = parse_launch_options(launch_opts, [])
    if env_updates:
        env.update(env_updates)

    launch_id = uuid.uuid4().hex if play_settings_key else ""
    if launch_id:
        env[_LAUNCH_ID_VAR] = launch_id

    if umu_bin is not None:
        from Utils.wine_proton.lutris_finder import umu_run_command
        base_cmd = umu_run_command(umu_bin, str(exe_path), env=env) + extra_args
    else:
        # "runinprefix" skips Proton's steam.exe shim, so launching a tool
        # doesn't register the game as "Running" with Steam — that
        # registration also makes Steam Input swap the desktop profile
        # (trackpad mouse) for the game's mouse-less profile on Steam Deck,
        # locking the user out of the tool's UI. Script extenders still work:
        # the game's own SteamAPI_Init attaches via the SteamAppId env vars
        # when the game actually starts, which is the right moment for the
        # input-profile switch. A never-booted prefix (fresh per-exe override
        # prefix) still needs "run" — it performs Proton's initial prefix
        # setup, and its env carries no SteamAppId so nothing registers with
        # Steam anyway.
        #
        # A game run from its own game copy (a "Stock Game" folder) is the game
        # itself, launched the way Steam would: "runinprefix" also skips
        # Proton's session setup, including the DXVK/VKD3D DLL overrides, so
        # the game would render through WineD3D (slow, often broken).
        # The same goes for a loader that is how the game is started.
        game_copy = (not proton_override_name and _runs_from_game_copy(game, exe_path))
        full_setup = game_copy or _starts_the_game(game, exe_path)
        verb = ("run" if full_setup
                or not (compat_data / "pfx" / "user.reg").is_file()
                else "runinprefix")
        if full_setup:
            log_fn(f"Run EXE: {'game copy' if game_copy else 'this starts the game'}, "
                   "so it's started with Proton's full setup (DXVK/VKD3D), as Steam would.")
        base_cmd = proton_run_command(proton_script, verb, str(exe_path),
                                      env=env) + extra_args
    if not launch_opts:
        final_cmd = base_cmd
    else:
        _, final_cmd = parse_launch_options(launch_opts, base_cmd)

    log_fn(f"Run EXE:   cmd: {' '.join(final_cmd)}")
    _env_keys = (
        "WINE_D3D_CONFIG", "PROTON_USE_WINED3D", "WINEDLLOVERRIDES",
        "STEAM_COMPAT_DATA_PATH", "WINEDEBUG", "DXVK_HUD", "PROTON_LOG",
        "WINEPREFIX", "PROTONPATH", "GAMEID",
    )
    _env_summary = " ".join(
        f"{k}={env.get(k)}" for k in _env_keys if env.get(k) is not None
    )
    if _env_summary:
        log_fn(f"Run EXE:   env: {_env_summary}")

    before = _scan_launch(launch_id, log_fn) if launch_id else None
    started = spawn_process_watched(final_cmd, env=env, cwd=exe_path.parent,
                                    label=f"Run EXE {exe_path.name}", log_fn=log_fn,
                                    early_exit_secs=_EARLY_EXIT_SECS if launch_id else 0)
    if not started and launch_id and _launch_left_running(launch_id, before, log_fn):
        # Nobody but the user can tell now. A wrong guess means two games, or none.
        log_fn("Run EXE: part of this launch may still be running.")
        if didnt_open is None or not didnt_open():
            log_fn("Run EXE: the game isn't started a second time.")
            return True
        log_fn("Run EXE: the game didn't open, says the user.")
    return started


def launch_custom_exe(exe_path: Path, game, log_fn=_noop_log) -> None:
    """Launch a non-jar custom tool exe, honouring its saved execution-mode
    override (auto / native / proton). Call from a worker thread.

    'auto' uses the same suffix-based detection as launch_game (a bare/no-
    extension Linux binary runs natively; .exe/.bat go through Proton).
    'native' and 'proton' force one path regardless of suffix, for exes that
    don't follow that convention (e.g. an extensionless native tool the user
    renamed, or a .exe that's actually a wrapper script).
    """
    settings_key = exe_settings_key(game, exe_path)
    mode = load_exec_mode(game, settings_key)
    if mode == EXEC_MODE_NATIVE or (mode == EXEC_MODE_AUTO and _is_native_binary(exe_path)):
        from Utils.xdg import host_env
        try:
            extra_args = shlex.split(load_exe_args(game, settings_key))
        except ValueError as e:
            log_fn(f"Run EXE: invalid arguments — {e}")
            return
        env = host_env()
        base_cmd = [str(exe_path)] + extra_args
        launch_opts = load_launch_options(game, settings_key)
        if launch_opts:
            env_updates, final_cmd = parse_launch_options(launch_opts, base_cmd)
            if env_updates:
                env.update(env_updates)
        else:
            final_cmd = base_cmd
        log_fn(f"Run EXE: launching native binary: {exe_path}")
        spawn_process_watched(final_cmd, env=env, cwd=exe_path.parent,
                              label=f"Run EXE (native) {exe_path.name}",
                              log_fn=log_fn)
        return
    launch_exe_via_proton(exe_path, game, log_fn)


def resolve_jar_prefix_env(jar_path: Path, game, log_fn=_noop_log):
    """Resolve (proton_script, compat_data, env) for running a .jar under Proton.

    Follows the same rule as regular exes (launch_exe_via_proton): with no
    Proton override the game's own prefix is used; with an override an isolated
    ``prefix_<Proton>/`` is created next to the jar. Returns None on failure
    (after logging why). First use of an isolated prefix runs wineboot — call
    from a worker thread.
    """
    from Utils.wine_proton.steam_finder import (
        find_any_installed_proton,
        list_installed_proton,
    )
    override = load_proton_override(game, exe_settings_key(game, jar_path))
    if not override:
        # Game prefix (no wineboot; already initialised by the game).
        return get_game_prefix_env(
            game, log_fn=lambda m: log_fn(f"Run JAR: {m}"),
            allow_runner_fallback=True)

    # Specific Proton → isolated prefix_<Proton>/ next to the jar.
    proton_script = find_any_installed_proton(override)
    if proton_script is None:
        override_lower = override.lower()
        for candidate in list_installed_proton():
            if candidate.parent.name.lower().startswith(override_lower):
                proton_script = candidate
                break
    if proton_script is None:
        log_fn(f"Run JAR: Proton override '{override}' not found.")
        return None
    prefix_dir = isolated_prefix_dir(jar_path, proton_script.parent.name)
    result = get_tool_prefix_env(
        jar_path, override, prefix_dir=prefix_dir,
        steam_id=effective_steam_id(game))
    return result


def launch_jar(jar_path: Path, game, log_fn=_noop_log) -> None:
    """Launch a .jar via a user-supplied Java command. Call from a worker thread.

    Java runtimes can't be run through ``proton run <jar>``, so the actual
    command comes from the exe's Launch Options / Launch arguments, which the
    user fills in themselves. ``%command%`` is substituted with the jar's path
    so a typical invocation looks like ``java -jar %command%``.

    Two runtime modes (per-exe, saved in exe_launch_mode.json):
      * host   — the jar path is the native Unix path and the command runs
                 directly on the host (its `java`); no Proton.
      * proton — the jar path is the prefix's Z: Wine path and the whole
                 command is wrapped in ``proton run`` so a Windows Java inside
                 a Proton prefix runs it. Which prefix follows the exe's Proton
                 override: none → the game's prefix; a specific version → an
                 isolated ``prefix_<Proton>/`` next to the jar.
    """
    settings_key = exe_settings_key(game, jar_path)
    runtime = load_jar_runtime(game, settings_key)
    launch_opts = load_launch_options(game, settings_key)
    args_str = load_exe_args(game, settings_key)

    if runtime == JAR_RUNTIME_PROTON:
        result = resolve_jar_prefix_env(jar_path, game, log_fn=log_fn)
        if result is None:
            return
        from Utils.wine_proton.steam_finder import proton_run_command
        from Utils.wine_proton.wine_paths import to_wine_path
        proton_script, compat_data, env = result
        jar_token = to_wine_path(jar_path)
        # Windows target: keep backslashes in paths and any file arguments the
        # user added.
        extra_args = split_preserving_backslash(args_str)
        # Always launch the bundled Windows Java on the jar; the user doesn't
        # have to type a command. We reference java.exe by its in-prefix C:
        # path (C:\java8\bin\java.exe) rather than a Z: path — a Z: path into
        # the prefix's own drive (and one with spaces, e.g. "Proton -
        # Experimental") is what made the launch fail.
        from Utils.wine_proton.jre_prefix import JAVA_EXE_WIN, java_exe_in_prefix
        java_native = java_exe_in_prefix(compat_data)
        if not java_native.is_file():
            log_fn("Run JAR: no Java in this prefix — click 'Install Java into "
                   "prefix' in the exe settings first (it installs into the "
                   "prefix the Proton version selects).")
            return
        jvm_cmd = [JAVA_EXE_WIN, "-jar", jar_token]
        # Launch Options are appended as extra flags. Steam-style %command% is
        # still honoured (it stands for the whole java command) for power users;
        # otherwise env vars are extracted and the rest appended after the jar.
        if launch_opts:
            env_updates, jvm_cmd = parse_launch_options(
                launch_opts, jvm_cmd, split_fn=split_preserving_backslash)
            if env_updates:
                env.update(env_updates)
        final_cmd = proton_run_command(
            proton_script, "run", *jvm_cmd, env=env) + extra_args
    else:  # host
        env = strip_appimage_env(os.environ.copy())
        jar_token = str(jar_path)
        try:
            extra_args = shlex.split(args_str)
        except ValueError as e:
            log_fn(f"Run JAR: invalid arguments — {e}")
            return
        opts_for_cmd = launch_opts or "java -jar %command%"
        env_updates, host_cmd = parse_launch_options(opts_for_cmd, [jar_token])
        if env_updates:
            env.update(env_updates)
        if not host_cmd:
            log_fn("Run JAR: launch options produced no command — add e.g. "
                   "'java -jar %command%' in Launch Options.")
            return
        # Fail loudly when the launcher (java) isn't installed — otherwise the
        # process errors out invisibly and nothing opens.
        launcher = host_cmd[0]
        if os.sep not in launcher and shutil.which(launcher) is None:
            in_flatpak = Path("/.flatpak-info").exists()
            if in_flatpak and shutil.which("flatpak-spawn"):
                # The host may have java even if the sandbox doesn't — try it.
                host_cmd = ["flatpak-spawn", "--host", *host_cmd]
                log_fn(f"Run JAR: '{launcher}' not in sandbox — forwarding to host.")
            else:
                log_fn(f"Run JAR error: '{launcher}' not found. Install a Java "
                       "runtime (e.g. `sudo pacman -S jre-openjdk` / your "
                       "distro's JRE) or set the full path in Launch Options.")
                return
        final_cmd = host_cmd + extra_args

    log_fn(f"Run JAR: launching {jar_path.name} ({runtime}) ...")
    log_fn(f"Run JAR:   cmd: {' '.join(final_cmd)}")
    try:
        proc = subprocess.Popen(
            final_cmd,
            env=env,
            cwd=str(jar_path.parent),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=1,
            universal_newlines=True,
        )
    except Exception as e:
        log_fn(f"Run JAR error: {e}")
        return

    # Stream the launcher's output to the log so failures (missing java.exe in
    # the prefix, a jar that crashes on start) are visible instead of silent.
    def _pump():
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.rstrip("\n")
            if line:
                log_fn(f"Run JAR: {line}")
        rc = proc.wait()
        if rc != 0:
            log_fn(f"Run JAR: {jar_path.name} exited with code {rc}")

    threading.Thread(target=_pump, daemon=True).start()
