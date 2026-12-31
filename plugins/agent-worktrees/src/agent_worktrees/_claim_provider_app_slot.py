"""Direct standalone app-slot invocation helper for claim-provider callbacks."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
import re
import stat
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from . import app_footprint
from .claim_kinds_registry import PLUGINS_ROOT_ENV

if TYPE_CHECKING:
    from .claim_providers import ClaimProviderManifest

_PAYLOAD_INVOCATION_SCHEMA = "copilot-extensions.payload-invocation"
_APPLICATION_SOURCE_SCHEMA = "copilot-extensions.application-source"
_APP_SLOT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_APP_SLOT_VERSION_RE = re.compile(r"^[0-9][0-9A-Za-z._+-]*\Z")
_APP_SLOT_ROOT_ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]*\Z")
_SLOT_CACHE_TTL_S = 30.0
_SLOT_CACHE_MAX_ENTRIES = 64


_FileSig = tuple[int, int, int] | None


@dataclass(frozen=True)
class _VerifiedAppSlotTarget:
    app_root: Path
    slot_dir: Path
    python: Path
    entry_script: Path
    root_env: str | None
    payload_root_env: str | None
    pycache_args: tuple[str, ...]
    cv_sig: _FileSig
    app_json_sig: _FileSig
    python_sig: _FileSig
    entry_sig: _FileSig


@dataclass(frozen=True)
class _CachedSlotEntry:
    expires_at: float
    inv_sig: _FileSig
    src_sig: _FileSig
    cv_sig: _FileSig
    app_json_sig: _FileSig
    python_sig: _FileSig
    entry_sig: _FileSig
    target: _VerifiedAppSlotTarget | None


_SLOT_CACHE_LOCK = threading.Lock()
_SLOT_TARGET_CACHE: dict[tuple[str, str, str], _CachedSlotEntry] = {}


def clear_app_slot_cache() -> None:
    """Clear the verified standalone app-slot target cache."""
    with _SLOT_CACHE_LOCK:
        _SLOT_TARGET_CACHE.clear()
_APP_SLOT_ENV_SCRUB = (
    "UV_PROJECT",
    "UV_PROJECT_ENVIRONMENT",
    "UV_NO_SYNC",
    "UV_NO_PROJECT",
    "UV_WORKING_DIR",
    "UV_FROZEN",
    "UV_NO_CACHE",
    "UV_LINK_MODE",
    "PYTHONPATH",
    "PYTHONHOME",
    "VIRTUAL_ENV",
    "PYTHONPYCACHEPREFIX",
    "__PYVENV_LAUNCHER__",
    "UV_PYTHON",
    "UV_PYTHON_PREFERENCE",
    "UV_MANAGED_PYTHON",
    "UV_NO_MANAGED_PYTHON",
)


def _is_reparse(info: os.stat_result) -> bool:
    return bool(
        getattr(info, "st_file_attributes", 0) & 0x400 or getattr(info, "st_reparse_tag", 0)
    )


def _is_ordinary_path(path: Path, *, directory: bool) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    return expected(info.st_mode) and not stat.S_ISLNK(info.st_mode) and not _is_reparse(info)


def _ordinary_file_sig(path: Path) -> _FileSig:
    try:
        info = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode) or _is_reparse(info):
        return None
    return (info.st_mtime_ns, info.st_size, info.st_ino)


def _same_trimmed_path(left: str, right: str) -> bool:
    a = left.rstrip("\\/")
    b = right.rstrip("\\/")
    return a.casefold() == b.casefold() if os.name == "nt" else a == b


def _load_payload_application_route(
    payload_root: Path,
    cmd_stem: str,
) -> tuple[str, str | None] | None:
    """Verify the selected payload itself declares an application route for ``cmd_stem``.

    Mirrors ``libs/payload-invocation/generate.py`` and ``template_rendering.py``:
    a same-named plugin from another marketplace that ships no application-source
    declaration, sets ``protectedConnectivity: true``, or declares a different
    command must never be redirected to ``<suite>/apps/<name>``.
    """
    if not _is_ordinary_path(payload_root, directory=True):
        return None
    inv_path = payload_root / "payload-invocation.json"
    src_path = payload_root / "application-source.json"
    if not _is_ordinary_path(inv_path, directory=False) or not _is_ordinary_path(src_path, directory=False):
        return None
    try:
        canonical_payload = payload_root.resolve(strict=True)
        canonical_inv = inv_path.resolve(strict=True)
        canonical_src = src_path.resolve(strict=True)
        canonical_inv.relative_to(canonical_payload)
        canonical_src.relative_to(canonical_payload)
        inv = json.loads(canonical_inv.read_text(encoding="utf-8-sig"))
        src = json.loads(canonical_src.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, json.JSONDecodeError, UnicodeDecodeError):
        return None

    if not isinstance(inv, dict) or inv.get("schema") != _PAYLOAD_INVOCATION_SCHEMA:
        return None
    if inv.get("protectedConnectivity") is True:
        return None
    if inv.get("command") != cmd_stem:
        return None
    payload_root_env = inv.get("payloadRootEnv")
    if payload_root_env is not None and (
        not isinstance(payload_root_env, str) or not _APP_SLOT_ROOT_ENV_RE.match(payload_root_env)
    ):
        return None

    if (
        not isinstance(src, dict)
        or src.get("schema") != _APPLICATION_SOURCE_SCHEMA
        or isinstance(src.get("version"), bool)
        or src.get("version") != 1
    ):
        return None
    app_name = src.get("name")
    if not isinstance(app_name, str) or not _APP_SLOT_NAME_RE.match(app_name) or app_name.endswith("."):
        return None
    return app_name, payload_root_env


def _verify_app_slot_target(
    suite: Path,
    payload_root: Path,
    cmd_stem: str,
) -> _VerifiedAppSlotTarget | None:
    route = _load_payload_application_route(payload_root, cmd_stem)
    if route is None:
        return None
    app_name, payload_root_env = route

    apps_dir = suite / "apps"
    app_root = apps_dir / app_name
    if not _is_ordinary_path(apps_dir, directory=True) or not _is_ordinary_path(app_root, directory=True):
        return None

    try:
        payload_resolved = payload_root.resolve(strict=True)
        apps_resolved = apps_dir.resolve(strict=True)
        if payload_resolved.is_relative_to(apps_resolved):
            return None
    except OSError:
        return None

    version_file = app_root / "current-version"
    cv_sig = _ordinary_file_sig(version_file)
    if cv_sig is None:
        return None
    try:
        version = version_file.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeDecodeError):
        return None
    if not _APP_SLOT_VERSION_RE.match(version) or version.endswith("."):
        return None

    versions_dir = app_root / "versions"
    slot_dir = versions_dir / version
    venv_dir = slot_dir / ".venv"
    if (
        not _is_ordinary_path(versions_dir, directory=True)
        or not _is_ordinary_path(slot_dir, directory=True)
        or not _is_ordinary_path(venv_dir, directory=True)
    ):
        return None

    app_json_path = slot_dir / "application.json"
    uv_lock_path = slot_dir / "uv.lock"
    pyvenv_cfg_path = venv_dir / "pyvenv.cfg"
    entry_script = slot_dir / f"{cmd_stem}.py"
    app_json_sig = _ordinary_file_sig(app_json_path)
    entry_sig = _ordinary_file_sig(entry_script)
    if (
        app_json_sig is None
        or entry_sig is None
        or not _is_ordinary_path(uv_lock_path, directory=False)
        or not _is_ordinary_path(pyvenv_cfg_path, directory=False)
    ):
        return None

    python: Path | None = None
    python_sig: _FileSig = None
    for sub in ("Scripts/python.exe", "bin/python") if os.name == "nt" else ("bin/python", "Scripts/python.exe"):
        candidate = venv_dir / sub
        cand_sig = _ordinary_file_sig(candidate)
        if (
            _is_ordinary_path(candidate.parent, directory=True)
            and cand_sig is not None
            and (os.name == "nt" or os.access(candidate, os.X_OK))
        ):
            python = candidate
            python_sig = cand_sig
            break
    if python is None or python_sig is None:
        return None
    if os.name == "nt" and len(str(python)) >= 250:
        return None

    try:
        canonical_root = app_root.resolve(strict=True)
        canonical_slot = slot_dir.resolve(strict=True)
        canonical_venv = venv_dir.resolve(strict=True)
        canonical_python = python.resolve(strict=True)
        canonical_entry = entry_script.resolve(strict=True)
        canonical_app_json = app_json_path.resolve(strict=True)
        canonical_slot.relative_to(canonical_root)
        canonical_venv.relative_to(canonical_slot)
        canonical_python.relative_to(canonical_venv)
        canonical_entry.relative_to(canonical_slot)
        canonical_app_json.relative_to(canonical_slot)
        meta = json.loads(canonical_app_json.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, json.JSONDecodeError, UnicodeDecodeError):
        return None

    if not isinstance(meta, dict) or meta.get("name") != app_name:
        return None
    commands = meta.get("commands")
    if not isinstance(commands, list) or cmd_stem not in commands:
        return None
    root_env = meta.get("root_environment")
    if root_env is not None and (
        not isinstance(root_env, str) or not _APP_SLOT_ROOT_ENV_RE.match(root_env)
    ):
        return None

    cache_dir = app_root / "cache" / "python" / version
    cache_str = str(cache_dir)
    if os.name == "nt" and not cache_str.startswith("\\\\?\\"):
        cache_str = (
            "\\\\?\\UNC\\" + cache_str[2:] if cache_str.startswith("\\\\") else "\\\\?\\" + cache_str
        )
    pycache_args = ("-X", f"pycache_prefix={cache_str}")

    return _VerifiedAppSlotTarget(
        app_root=app_root,
        slot_dir=slot_dir,
        python=python,
        entry_script=entry_script,
        root_env=root_env,
        payload_root_env=payload_root_env,
        pycache_args=pycache_args,
        cv_sig=cv_sig,
        app_json_sig=app_json_sig,
        python_sig=python_sig,
        entry_sig=entry_sig,
    )


def _cached_app_slot_target(
    suite: Path,
    payload_root: Path,
    cmd_stem: str,
) -> _VerifiedAppSlotTarget | None:
    cache_key = (str(suite), str(payload_root), cmd_stem)
    inv_path = payload_root / "payload-invocation.json"
    src_path = payload_root / "application-source.json"
    inv_sig = _ordinary_file_sig(inv_path)
    src_sig = _ordinary_file_sig(src_path)
    now = time.monotonic()

    with _SLOT_CACHE_LOCK:
        cached = _SLOT_TARGET_CACHE.get(cache_key)
    if (
        cached is not None
        and now < cached.expires_at
        and cached.inv_sig == inv_sig
        and cached.src_sig == src_sig
    ):
        if cached.target is None:
            return None
        target = cached.target
        if (
            _ordinary_file_sig(target.app_root / "current-version") == cached.cv_sig
            and _ordinary_file_sig(target.slot_dir / "application.json") == cached.app_json_sig
            and _ordinary_file_sig(target.python) == cached.python_sig
            and _ordinary_file_sig(target.entry_script) == cached.entry_sig
        ):
            return target

    verified = _verify_app_slot_target(suite, payload_root, cmd_stem)
    # Refuse to cache an inconsistent snapshot if selector/manifests changed mid-verification,
    # or a transient negative miss while payload manifests are present (e.g. mid-install).
    if _ordinary_file_sig(inv_path) != inv_sig or _ordinary_file_sig(src_path) != src_sig:
        return verified
    if verified is None and inv_sig is not None and src_sig is not None:
        return None
    if verified is not None and (
        _ordinary_file_sig(verified.app_root / "current-version") != verified.cv_sig
        or _ordinary_file_sig(verified.slot_dir / "application.json") != verified.app_json_sig
        or _ordinary_file_sig(verified.python) != verified.python_sig
        or _ordinary_file_sig(verified.entry_script) != verified.entry_sig
    ):
        return verified

    entry = _CachedSlotEntry(
        expires_at=time.monotonic() + _SLOT_CACHE_TTL_S,
        inv_sig=inv_sig,
        src_sig=src_sig,
        cv_sig=verified.cv_sig if verified is not None else None,
        app_json_sig=verified.app_json_sig if verified is not None else None,
        python_sig=verified.python_sig if verified is not None else None,
        entry_sig=verified.entry_sig if verified is not None else None,
        target=verified,
    )
    with _SLOT_CACHE_LOCK:
        if len(_SLOT_TARGET_CACHE) >= _SLOT_CACHE_MAX_ENTRIES and cache_key not in _SLOT_TARGET_CACHE:
            _SLOT_TARGET_CACHE.pop(next(iter(_SLOT_TARGET_CACHE)), None)
        _SLOT_TARGET_CACHE[cache_key] = entry
    return verified


def resolve_app_slot_launch(
    provider: ClaimProviderManifest,
    command: tuple[str, ...],
    callback_args: tuple[str, ...],
    *,
    plugin_id: str,
    cmd_name: str,
    peer_env_fn: Callable[[], dict[str, str] | None],
) -> tuple[tuple[str, ...], dict[str, str]] | None:
    """Resolve a claim provider's standalone app-slot Python invocation directly.

    Mirrors the app-route fast path in generated payload shims when both
    agent-worktrees and the contributing plugin are running from the standalone
    ``<suite>/apps/<plugin>`` footprint, bypassing the Windows
    ``cmd -> where pwsh -> pwsh -> .ps1 -> .ps1 -> python`` shell chain.
    Returns ``None`` on any mismatch, override, or non-ordinary path so the
    caller cleanly falls back to the verified payload binstub.
    """
    if not provider.allow_app_slot or os.environ.get(PLUGINS_ROOT_ENV):
        return None
    try:
        app = app_footprint.current()
    except (OSError, ValueError):
        return None
    if app is None:
        return None

    home_raw = os.environ.get("USERPROFILE" if os.name == "nt" else "HOME", "")
    agent_home = os.environ.get("AGENT_HOME", "")
    if agent_home and (not home_raw or not _same_trimmed_path(agent_home, home_raw)):
        return None

    suite = app.suite
    try:
        if (suite / "marketplaces").exists() or (suite / "marketplaces").is_symlink():
            return None
    except OSError:
        return None

    if not _APP_SLOT_NAME_RE.match(plugin_id) or plugin_id.endswith("."):
        return None
    if os.name == "nt" and cmd_name.casefold().endswith(".cmd"):
        cmd_stem = cmd_name[:-4]
    else:
        cmd_stem = cmd_name
    if not _APP_SLOT_NAME_RE.match(cmd_stem) or cmd_stem.endswith("."):
        return None

    if not provider.plugin_root:
        return None
    target = _cached_app_slot_target(suite, Path(provider.plugin_root), cmd_stem)
    if target is None:
        return None

    if target.root_env is not None:
        existing_root = os.environ.get(target.root_env, "")
        if existing_root and not _same_trimmed_path(existing_root, str(target.app_root)):
            return None

    base_env = peer_env_fn()
    env = dict(os.environ) if base_env is None else base_env
    for key in _APP_SLOT_ENV_SCRUB:
        env.pop(key, None)
    if target.payload_root_env:
        env.pop(target.payload_root_env, None)
    env["PYTHONUTF8"] = "1"
    if target.root_env:
        env[target.root_env] = str(target.app_root)
    if provider.no_self_provision_env is not None:
        env[provider.no_self_provision_env] = "1"

    argv = (
        str(target.python),
        "-I",
        "-X",
        "utf8",
        *target.pycache_args,
        str(target.entry_script),
        *command[1:],
        *callback_args,
    )
    return argv, env
