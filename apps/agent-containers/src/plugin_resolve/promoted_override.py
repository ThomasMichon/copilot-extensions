"""Fail-closed resolution of a machine-local promoted-footprint marketplace override.

Reads the per-machine promoted-footprint override (``COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT``
environment variable or ``~/.copilot-extensions/promoted-footprint-override.json``) and
validates that its active generation declares a complete materialized Copilot marketplace
(``marketplace_dir`` with ``marketplace.json`` and every declared plugin's ``plugin.json``).

Pure-stdlib and shared across ``agent-worktrees`` and ``agent-bridge`` via
``plugin_resolve``. Returns ``None`` when no override is configured; raises
:class:`PromotedOverrideError` fail-closed when an override is configured but invalid,
incomplete, linked, or points at a raw source footprint (``.changefiles``).
"""

from __future__ import annotations

from contextlib import contextmanager
import errno
import json
import os
import re
import stat
import sys
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from .promoted_lease import (
    PromotedLeaseError,
    active_promoted_footprint_lease,
    active_promoted_lease_root_best_effort,
)
from .settings import RepoPluginSettings, local_marketplace_path, read_committed_repo_settings

MARKETPLACE_NAME = "copilot-extensions"
OVERRIDE_ENV = "COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT"
OVERRIDE_DISABLE_ENV = "COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE"
OVERRIDE_FILE_NAME = "promoted-footprint-override.json"
OVERRIDE_SCHEMA = "copilot-extensions.promoted-footprint-override"
OVERRIDE_VERSION = 1
MAX_OVERRIDE_BYTES = 65536

LOCAL_MANIFEST_NAME = "promoted-footprint.json"
LOCAL_MANIFEST_SCHEMA = "copilot-extensions.promoted-footprint"
LOCAL_MANIFEST_VERSION = 1
PIPELINE_STATE_PATH = ".github/release-pipeline-state.json"
MAIN_MARKETPLACE_DIR_NAME = "main-marketplace"
INSTALL_FOOTPRINT_FILE = "install-footprint"
MAX_METADATA_BYTES = 1 << 20

_SHA40 = re.compile(r"[0-9a-f]{40}")
_MARKETPLACE_JSON_CANDIDATES = (
    ".github/plugin/marketplace.json",
    ".claude-plugin/marketplace.json",
)
_PLUGIN_JSON_CANDIDATES = (
    "plugin.json",
    ".github/plugin/plugin.json",
    ".claude-plugin/plugin.json",
)


class PromotedOverrideError(ValueError):
    """Raised when a configured promoted-footprint marketplace override fails validation."""


@dataclass(frozen=True)
class PromotedMarketplaceOverride:
    """Validated machine-local promoted marketplace target."""

    footprint_root: Path
    generation_root: Path
    marketplace_dir: Path
    source_commit: str
    generation_dir: str | None
    plugins: Mapping[str, Path]

    def marketplace_definition(self) -> dict[str, Any]:
        """Return the pure Copilot schema ``extraKnownMarketplaces`` value."""
        return {
            "source": {
                "source": "directory",
                "path": self.marketplace_dir.as_posix(),
            }
        }

    def plugin_dir(self, name: str) -> Path | None:
        """Return the validated plugin directory for ``name`` inside this marketplace."""
        candidate = self.plugins.get(name)
        if candidate is None:
            return None
        return candidate


def default_override_root() -> Path:
    """Return the default suite root storing per-machine promoted-footprint overrides."""
    return Path.home() / ".copilot-extensions"


def _ordinary(path: Path) -> None:
    if ".." in path.parts:
        raise PromotedOverrideError("Promoted-footprint override paths must not traverse parents")
    for candidate in reversed((path, *path.parents)):
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise PromotedOverrideError(
                f"Promoted-footprint override must not traverse linked paths: {candidate}"
            )


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise PromotedOverrideError(f"Duplicate JSON field in promoted-footprint metadata: {key}")
        result[key] = value
    return result


def _read_ordinary_json(path: Path, *, label: str, max_bytes: int = MAX_METADATA_BYTES) -> dict[str, Any]:
    _ordinary(path)
    try:
        info = path.stat(follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            raise PromotedOverrideError(f"{label} must be an ordinary regular file: {path}")
        if info.st_size > max_bytes:
            raise PromotedOverrideError(f"{label} exceeds its {max_bytes}-byte budget: {path}")
        with path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(opened.st_mode)
                or (info.st_dev, info.st_ino) != (opened.st_dev, opened.st_ino)
            ):
                raise PromotedOverrideError(f"{label} changed during validation: {path}")
            content = stream.read(max_bytes + 1)
    except FileNotFoundError as exc:
        raise PromotedOverrideError(f"Missing {label}: {path}") from exc
    if len(content) > max_bytes:
        raise PromotedOverrideError(f"{label} exceeds its {max_bytes}-byte budget: {path}")
    try:
        parsed = json.loads(content.decode("utf-8"), object_pairs_hook=_unique_pairs)
    except (UnicodeError, ValueError) as exc:
        raise PromotedOverrideError(f"Invalid {label}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise PromotedOverrideError(f"{label} must be a JSON object")
    return parsed


def _parse_path(raw: str | Path, *, source: str) -> Path:
    text = str(raw) if isinstance(raw, Path) else raw
    if (
        not isinstance(text, str)
        or not text
        or text != text.strip()
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in text)
    ):
        raise PromotedOverrideError(
            f"{source} promoted-footprint override must be a nonempty path without control characters"
        )
    candidate = Path(text).expanduser()
    if not candidate.is_absolute():
        raise PromotedOverrideError(
            f"{source} promoted-footprint override must resolve to an absolute path: {text!r}"
        )
    _ordinary(candidate)
    return candidate


def _validate_relative_path(value: Any, *, field: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or value.startswith(("/", "\\"))
        or "\\" in value
        or ":" in value
        or PurePosixPath(value).is_absolute()
        or PureWindowsPath(value).is_absolute()
        or bool(PureWindowsPath(value).drive)
        or not PurePosixPath(value).parts
        or any(part in {".", ".."} for part in PurePosixPath(value).parts)
    ):
        raise PromotedOverrideError(f"Promoted-footprint manifest has an invalid {field}")
    return value


def _validate_marketplace_dir(marketplace_path: Path, *, content_root: Path) -> dict[str, Path]:
    _ordinary(marketplace_path)
    resolved_market = marketplace_path.resolve()
    if not marketplace_path.is_dir() or not resolved_market.is_relative_to(content_root.resolve()):
        raise PromotedOverrideError(
            f"Promoted-footprint marketplace directory is missing or outside footprint: {marketplace_path}"
        )
    if os.path.lexists(marketplace_path / ".changefiles"):
        raise PromotedOverrideError(
            f"Promoted-footprint marketplace directory unexpectedly contains .changefiles: {marketplace_path}"
        )
    manifest_file = next(
        (
            marketplace_path / rel
            for rel in _MARKETPLACE_JSON_CANDIDATES
            if os.path.lexists(marketplace_path / rel)
        ),
        None,
    )
    if manifest_file is None:
        raise PromotedOverrideError(
            f"Promoted-footprint marketplace directory is missing marketplace.json: {marketplace_path}"
        )
    parsed = _read_ordinary_json(manifest_file, label="marketplace.json")
    raw_plugins = parsed.get("plugins")
    if not isinstance(raw_plugins, list) or not raw_plugins:
        raise PromotedOverrideError(
            f"Promoted-footprint marketplace.json must declare a non-empty plugins list: {manifest_file}"
        )
    plugins: dict[str, Path] = {}
    for index, entry in enumerate(raw_plugins):
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("name"), str)
            or not entry["name"].strip()
        ):
            raise PromotedOverrideError(
                f"Promoted-footprint marketplace.json plugins[{index}] is malformed: {manifest_file}"
            )
        name = entry["name"]
        if name in plugins:
            raise PromotedOverrideError(
                f"Promoted-footprint marketplace.json declares duplicate plugin {name!r}"
            )
        raw_source = entry.get("source")
        if (
            not isinstance(raw_source, str)
            or not raw_source
            or raw_source != raw_source.strip()
            or raw_source.startswith(("/", "\\"))
            or "\\" in raw_source
            or ":" in raw_source
        ):
            raise PromotedOverrideError(
                f"Promoted-footprint marketplace.json plugin {name!r} lacks a valid relative source"
            )
        source_rel = PurePosixPath(raw_source)
        parts = tuple(part for part in source_rel.parts if part != ".")
        if source_rel.is_absolute() or any(part == ".." for part in source_rel.parts) or not parts:
            raise PromotedOverrideError(
                f"Promoted-footprint marketplace.json plugin {name!r} escapes marketplace root"
            )
        pdir = marketplace_path.joinpath(*parts)
        _ordinary(pdir)
        resolved_pdir = pdir.resolve()
        if not pdir.is_dir() or not resolved_pdir.is_relative_to(resolved_market):
            raise PromotedOverrideError(
                f"Promoted-footprint marketplace is missing plugin directory for {name!r}: {pdir}"
            )
        has_pj = False
        for rel in _PLUGIN_JSON_CANDIDATES:
            pj = pdir / rel
            if os.path.lexists(pj):
                _ordinary(pj)
                if pj.is_file():
                    has_pj = True
                    break
        if not has_pj:
            raise PromotedOverrideError(
                f"Promoted-footprint marketplace plugin {name!r} is missing plugin.json: {pdir}"
            )
        plugins[name] = resolved_pdir
    return plugins


def _read_override_file(path: Path) -> Path | None:
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise PromotedOverrideError(f"Cannot inspect {OVERRIDE_FILE_NAME} at {path}: {exc}") from exc
    parsed = _read_ordinary_json(path, label=OVERRIDE_FILE_NAME, max_bytes=MAX_OVERRIDE_BYTES)
    if (
        parsed.get("schema") != OVERRIDE_SCHEMA
        or type(parsed.get("version")) is not int
        or parsed["version"] != OVERRIDE_VERSION
    ):
        raise PromotedOverrideError(f"Unsupported {OVERRIDE_FILE_NAME} schema or version")
    raw_path = parsed.get("path")
    if not isinstance(raw_path, str):
        raise PromotedOverrideError(f"{OVERRIDE_FILE_NAME} requires a string path field")
    return _parse_path(raw_path, source=OVERRIDE_FILE_NAME)


def _validate_footprint(directory: Path) -> PromotedMarketplaceOverride:
    _ordinary(directory)
    try:
        info = directory.lstat()
    except FileNotFoundError as exc:
        raise PromotedOverrideError(f"Promoted-footprint folder does not exist: {directory}") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise PromotedOverrideError(f"Promoted-footprint path is not a directory: {directory}")
    if os.path.lexists(directory / ".changefiles"):
        raise PromotedOverrideError(
            f"Directory {directory} is a raw source footprint (.changefiles present); "
            "only promoted footprints are valid marketplace overrides"
        )
    if os.path.lexists(directory / ".local-promotion-in-progress.json"):
        raise PromotedOverrideError(
            f"Local promoted-footprint publication in {directory} was interrupted mid-mirror; re-run promotion"
        )
    resolved_root = directory.resolve()
    local_manifest_path = directory / LOCAL_MANIFEST_NAME
    if os.path.lexists(local_manifest_path):
        manifest = _read_ordinary_json(local_manifest_path, label=LOCAL_MANIFEST_NAME)
        if (
            manifest.get("schema") != LOCAL_MANIFEST_SCHEMA
            or type(manifest.get("version")) is not int
            or manifest["version"] != LOCAL_MANIFEST_VERSION
            or manifest.get("kind") != "local-promotion"
        ):
            raise PromotedOverrideError(
                f"Unsupported promoted-footprint manifest in {directory}"
            )
        source_commit = manifest.get("source_commit")
        source_tree = manifest.get("source_tree")
        if (
            not isinstance(source_commit, str)
            or _SHA40.fullmatch(source_commit) is None
            or not isinstance(source_tree, str)
            or _SHA40.fullmatch(source_tree) is None
        ):
            raise PromotedOverrideError(
                f"Promoted-footprint manifest requires valid 40-char source_commit and source_tree: {directory}"
            )
        content_root = directory
        generation_dir = manifest.get("generation_dir")
        if generation_dir is not None:
            _validate_relative_path(generation_dir, field="generation_dir")
            gen_path = directory / generation_dir
            _ordinary(gen_path)
            if (
                not gen_path.is_dir()
                or not gen_path.resolve().is_relative_to(resolved_root)
                or gen_path.resolve() == resolved_root
            ):
                raise PromotedOverrideError(
                    f"Promoted-footprint generation directory is missing or outside footprint: {gen_path}"
                )
            if os.path.lexists(gen_path / ".changefiles"):
                raise PromotedOverrideError(
                    f"Generation directory {gen_path} is a raw source footprint (.changefiles present)"
                )
            content_root = gen_path
        marketplace_rel = manifest.get("marketplace_dir")
        if marketplace_rel is None:
            raise PromotedOverrideError(
                f"Local promoted-footprint folder {directory} lacks a materialized marketplace_dir"
            )
        _validate_relative_path(marketplace_rel, field="marketplace_dir")
        marketplace_path = directory / marketplace_rel
        if generation_dir is not None and marketplace_path.resolve() == resolved_root:
            raise PromotedOverrideError(
                f"Promoted-footprint marketplace_dir must name a subdirectory inside footprint: {marketplace_path}"
            )
        plugins = _validate_marketplace_dir(marketplace_path, content_root=directory)
        selected_marketplace = marketplace_path.resolve()
        persistent_rel = manifest.get("persistent_marketplace_dir")
        if persistent_rel is not None:
            _validate_relative_path(persistent_rel, field="persistent_marketplace_dir")
            persistent_path = directory / persistent_rel
            if persistent_path.resolve() == resolved_root:
                raise PromotedOverrideError(
                    "Promoted-footprint persistent_marketplace_dir must name a subdirectory inside footprint: "
                    f"{persistent_path}"
                )
            plugins = _validate_marketplace_dir(persistent_path, content_root=directory)
            selected_marketplace = persistent_path.resolve()
        elif generation_dir is not None and selected_marketplace != (directory / "marketplace").resolve():
            # Prefer a commit-bound constant <root>/marketplace directory when present alongside
            # a legacy generation-scoped manifest so readers always converge on the constant target.
            constant_market = directory / "marketplace"
            constant_receipt = directory / "marketplace-manifest.json"
            if os.path.lexists(constant_market) and os.path.lexists(constant_receipt):
                try:
                    receipt = _read_ordinary_json(constant_receipt, label="marketplace-manifest.json")
                    if (
                        receipt.get("source_commit") == source_commit
                        and receipt.get("source_tree") == source_tree
                    ):
                        plugins = _validate_marketplace_dir(constant_market, content_root=directory)
                        selected_marketplace = constant_market.resolve()
                except PromotedOverrideError:
                    pass
        return PromotedMarketplaceOverride(
            footprint_root=resolved_root,
            generation_root=content_root.resolve(),
            marketplace_dir=selected_marketplace,
            source_commit=source_commit,
            generation_dir=generation_dir,
            plugins=plugins,
        )

    pipeline_path = directory / PIPELINE_STATE_PATH
    if os.path.lexists(pipeline_path):
        state = _read_ordinary_json(pipeline_path, label=PIPELINE_STATE_PATH)
        last = state.get("last_promotion")
        dev_head = last.get("dev_head") if isinstance(last, dict) else None
        if not isinstance(dev_head, str) or _SHA40.fullmatch(dev_head) is None:
            raise PromotedOverrideError(
                f"Promoted checkout {directory} lacks valid release-pipeline promotion provenance"
            )
        plugins = _validate_marketplace_dir(directory, content_root=directory)
        return PromotedMarketplaceOverride(
            footprint_root=resolved_root,
            generation_root=resolved_root,
            marketplace_dir=resolved_root,
            source_commit=dev_head,
            generation_dir=None,
            plugins=plugins,
        )

    raise PromotedOverrideError(
        f"Directory {directory} is not a valid promoted footprint "
        f"(missing {LOCAL_MANIFEST_NAME} or {PIPELINE_STATE_PATH})"
    )


def _default_main_marketplace_candidate(config_root: Path) -> Path | None:
    """Return ``<config_root>/main-marketplace`` when ``install-footprint`` is ``new`` and it exists."""
    selector = config_root / INSTALL_FOOTPRINT_FILE
    try:
        info = selector.lstat()
    except OSError:
        return None
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISREG(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & 0x400
        or info.st_size > 32
    ):
        return None
    try:
        value = selector.read_bytes().decode("utf-8").strip().lower()
    except (OSError, UnicodeError):
        return None
    if value != "new":
        return None
    candidate = config_root / MAIN_MARKETPLACE_DIR_NAME
    if not os.path.lexists(candidate):
        return None
    return candidate


def configured_promoted_footprint_root(
    *,
    explicit: str | Path | None = None,
    root: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path | None:
    """Best-effort, FIFO-safe extraction of the configured footprint root without validating its contents."""
    raw: str | None = None
    if explicit is not None:
        raw = str(explicit)
    else:
        environ = os.environ if env is None else env
        raw_env = environ.get(OVERRIDE_ENV)
        if raw_env is not None and raw_env != "":
            raw = raw_env
        elif environ.get(OVERRIDE_DISABLE_ENV) == "1":
            return None
        else:
            config_root = default_override_root() if root is None else Path(root)
            leased_root = active_promoted_lease_root_best_effort(config_root)
            if leased_root is not None:
                return leased_root
            cfg_file = config_root / OVERRIDE_FILE_NAME
            try:
                info = cfg_file.lstat()
            except OSError:
                main_mp = _default_main_marketplace_candidate(config_root)
                return main_mp.resolve(strict=False) if main_mp is not None else None
            if (
                stat.S_ISLNK(info.st_mode)
                or not stat.S_ISREG(info.st_mode)
                or info.st_size > MAX_OVERRIDE_BYTES
            ):
                return None
            try:
                with cfg_file.open("rb") as stream:
                    opened = os.fstat(stream.fileno())
                    if (
                        not stat.S_ISREG(opened.st_mode)
                        or (info.st_dev, info.st_ino) != (opened.st_dev, opened.st_ino)
                    ):
                        return None
                    raw_bytes = stream.read(MAX_OVERRIDE_BYTES + 1)
                if len(raw_bytes) > MAX_OVERRIDE_BYTES:
                    return None
                parsed = json.loads(raw_bytes.decode("utf-8"))
            except (OSError, UnicodeError, ValueError):
                return None
            if not isinstance(parsed, dict) or not isinstance(parsed.get("path"), str):
                return None
            raw = parsed["path"]
    if not raw or not raw.strip():
        return None
    try:
        candidate = Path(raw.strip()).expanduser()
        return candidate.resolve(strict=False) if candidate.is_absolute() else None
    except OSError:
        return None


def is_host_promoted_overlay(
    marketplace: str,
    repo_dir: str | Path,
    settings: RepoPluginSettings,
    *,
    env: Mapping[str, str] | None = None,
    root: Path | None = None,
) -> bool:
    """True when ``marketplace`` is a host-local promoted-footprint overlay in ``settings.local.json``.

    Returns ``False`` if ``marketplace`` is not ``copilot-extensions``, if the
    path is inside ``repo_dir``, if it traverses symlinks/reparse points, if the
    repo's committed ``settings.json`` already declares an external local path,
    or if the path does not lie inside this host's configured promoted-footprint
    root (including Manager-owned ``main-marketplace`` when ``install-footprint``
    is ``new``).
    """
    if marketplace != MARKETPLACE_NAME:
        return False
    local = local_marketplace_path(marketplace, settings, repo_dir=repo_dir)
    if local is None:
        return False
    try:
        _ordinary(local)
        resolved_local = local.resolve(strict=False)
        resolved_repo = Path(repo_dir).resolve(strict=False)
    except (PromotedOverrideError, OSError):
        return False
    if resolved_local.is_relative_to(resolved_repo):
        return False
    committed = read_committed_repo_settings(repo_dir)
    committed_local = local_marketplace_path(marketplace, committed, repo_dir=repo_dir)
    if committed_local is not None:
        try:
            if not committed_local.resolve(strict=False).is_relative_to(resolved_repo):
                return False
        except OSError:
            return False
    allowed_roots: list[Path] = []
    configured = configured_promoted_footprint_root(root=root, env=env)
    if configured is not None:
        allowed_roots.append(configured)
    environ = os.environ if env is None else env
    if environ.get(OVERRIDE_DISABLE_ENV) != "1" and not environ.get(OVERRIDE_ENV):
        config_root = default_override_root() if root is None else Path(root)
        main_mp = _default_main_marketplace_candidate(config_root)
        if main_mp is not None:
            try:
                allowed_roots.append(main_mp.resolve(strict=False))
            except OSError:
                pass
    for allowed in allowed_roots:
        try:
            if resolved_local.is_relative_to(allowed.resolve(strict=False)):
                return True
        except OSError:
            continue
    return False


def _resolve_override_candidate(
    *,
    explicit: str | Path | None = None,
    root: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path | None:
    if explicit is not None:
        return _parse_path(explicit, source="--promoted-footprint")
    environ = os.environ if env is None else env
    raw_env = environ.get(OVERRIDE_ENV)
    if raw_env is not None and raw_env != "":
        return _parse_path(raw_env, source=OVERRIDE_ENV)
    if environ.get(OVERRIDE_DISABLE_ENV) == "1":
        return None
    config_root = default_override_root() if root is None else Path(root)
    try:
        lease = active_promoted_footprint_lease(config_root)
    except PromotedLeaseError as exc:
        raise PromotedOverrideError(str(exc)) from exc
    if lease is not None:
        return lease.path
    from_file = _read_override_file(config_root / OVERRIDE_FILE_NAME)
    if from_file is not None:
        return from_file
    return _default_main_marketplace_candidate(config_root)


def resolve_promoted_marketplace_override(
    *,
    explicit: str | Path | None = None,
    root: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> PromotedMarketplaceOverride | None:
    """Resolve and validate the machine-local promoted-footprint marketplace override.

    Precedence: ``explicit`` > ``COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT`` env var >
    active unexpired ``<root>/promoted-footprint-lease.json`` >
    ``<root>/promoted-footprint-override.json`` (default ``~/.copilot-extensions``).
    Returns ``None`` when no override is configured; raises :class:`PromotedOverrideError`
    fail-closed on any malformed, missing, linked, raw-source, or marketplace-less target.
    """
    candidate = _resolve_override_candidate(explicit=explicit, root=root, env=env)
    if candidate is None:
        return None
    try:
        return _validate_footprint(candidate)
    except OSError as exc:
        raise PromotedOverrideError(f"Cannot read promoted-footprint override {candidate}: {exc}") from exc


_WIN_LOCK_OFFSET = 1 << 30


def _try_shared_lock(fd: int) -> bool:
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes
        import msvcrt

        class _Overlapped(ctypes.Structure):
            _fields_ = [
                ("Internal", ctypes.c_void_p),
                ("InternalHigh", ctypes.c_void_p),
                ("Offset", wintypes.DWORD),
                ("OffsetHigh", wintypes.DWORD),
                ("hEvent", wintypes.HANDLE),
            ]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.LockFileEx.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
            wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_Overlapped),
        ]
        kernel.LockFileEx.restype = wintypes.BOOL
        overlapped = _Overlapped(Offset=_WIN_LOCK_OFFSET, OffsetHigh=0, hEvent=None)
        if kernel.LockFileEx(msvcrt.get_osfhandle(fd), 0x1, 0, 1, 0, ctypes.byref(overlapped)):
            return True
        last_error = ctypes.get_last_error()
        if last_error in {33, 5}:
            return False
        raise ctypes.WinError(last_error)
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return True
    except OSError as exc:
        if exc.errno in {errno.EACCES, errno.EAGAIN}:
            return False
        raise


def _unlock_shared_lock(fd: int) -> None:
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes
        import msvcrt

        class _Overlapped(ctypes.Structure):
            _fields_ = [
                ("Internal", ctypes.c_void_p),
                ("InternalHigh", ctypes.c_void_p),
                ("Offset", wintypes.DWORD),
                ("OffsetHigh", wintypes.DWORD),
                ("hEvent", wintypes.HANDLE),
            ]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.UnlockFileEx.argtypes = [
            wintypes.HANDLE, wintypes.DWORD,
            wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_Overlapped),
        ]
        kernel.UnlockFileEx.restype = wintypes.BOOL
        overlapped = _Overlapped(Offset=_WIN_LOCK_OFFSET, OffsetHigh=0, hEvent=None)
        kernel.UnlockFileEx(msvcrt.get_osfhandle(fd), 0, 1, 0, ctypes.byref(overlapped))
        return
    import fcntl

    fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def hold_promoted_footprint_read_lease(
    footprint_root: Path, *, timeout: float = 30.0,
) -> Iterator[Path]:
    """Hold the shared reader lock on ``<parent>/.<name>.rw.lock`` while consuming ``footprint_root``."""
    target = Path(footprint_root).absolute()
    _ordinary(target)
    lock_path = target.parent / f".{target.name}.rw.lock"
    _ordinary(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, 0o600)
    acquired = False
    deadline = time.monotonic() + max(0.0, timeout)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise PromotedOverrideError(f"Promoted-footprint read lease is not a regular file: {lock_path}")
        while True:
            if _try_shared_lock(fd):
                acquired = True
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise PromotedOverrideError(f"Timed out waiting for promoted-footprint read lease: {lock_path}")
            time.sleep(min(0.05, remaining))
        yield target
    finally:
        if acquired:
            try:
                _unlock_shared_lock(fd)
            except OSError:
                pass
        os.close(fd)


@contextmanager
def resolve_leased_promoted_marketplace_override(
    *,
    explicit: str | Path | None = None,
    root: Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float = 30.0,
) -> Iterator[PromotedMarketplaceOverride | None]:
    """Lock the selected promoted footprint, recheck selection, and yield the validated override.

    Retries if lease expiry/release/acquisition changes the selected root between discovery
    and lock acquisition so readers never validate or consume an unlocked footprint.
    """
    from contextlib import ExitStack

    with ExitStack() as stack:
        selected: Path | None = None
        for _attempt in range(3):
            candidate = _resolve_override_candidate(explicit=explicit, root=root, env=env)
            if candidate is None:
                yield None
                return
            attempt_stack = ExitStack()
            try:
                attempt_stack.enter_context(
                    hold_promoted_footprint_read_lease(candidate, timeout=timeout)
                )
                rechecked = _resolve_override_candidate(explicit=explicit, root=root, env=env)
                if rechecked is None:
                    attempt_stack.close()
                    yield None
                    return
                if rechecked.resolve(strict=False) == candidate.resolve(strict=False):
                    stack.enter_context(attempt_stack)
                    selected = candidate
                    break
                attempt_stack.close()
            except Exception:
                attempt_stack.close()
                raise
        if selected is None:
            raise PromotedOverrideError(
                "Promoted-footprint override target kept changing during read-lease acquisition"
            )
        try:
            yield _validate_footprint(selected)
        except OSError as exc:
            raise PromotedOverrideError(f"Cannot read promoted-footprint override {selected}: {exc}") from exc
