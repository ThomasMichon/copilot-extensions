"""Read and refresh a registered native origin without changing its authority."""
from __future__ import annotations

import contextlib
import copy
import errno
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from time import monotonic, sleep
from typing import Any, cast

from agent_procutil import no_window_kwargs, spawn_sync_in_kill_on_close_job
from agent_procutil.owned_process import OwnedCleanupError, _run_owned, run_caller_owned
from update_telemetry.human import current_operation
from plugin_resolve.execution import (
    GIT_REPOSITORY_SELECTORS,
    execution_environment,
    execution_executable,
    windows_batch_command,
)
from plugin_resolve.inventory import inventory_paths
from plugin_resolve.payload import plugin_manifest
from plugin_resolve.plugin_auth import plugin_management_environment, redact_plugin_credentials
from plugin_resolve.preparation import _failure
from plugin_resolve.reflection import identity
from plugin_resolve.registration import strict_json

from .engine_acquisition_budget import DEFAULT_TIMEOUT_S, TIMEOUT_ENV, acquisition_timeout

_WINDOWS = os.name == "nt"
_WIN_LOCK_OFFSET = 1 << 30
_ACQUISITION_TIMEOUT_S = DEFAULT_TIMEOUT_S
_SHARING_ATTEMPTS = 3
_SHARING_BACKOFF_S = 1.0
_SCRATCH_CLEANUP_ATTEMPTS = 5
_SCRATCH_CLEANUP_BACKOFF_S = 0.2
_SHARING_ERROR = re.compile(r"\b(?:WinError\s+|os\s+error\s+)(?:32|33)\b", re.IGNORECASE)
_REFUSAL = re.compile(
    r"\b(?:401|403|EACCES|EPERM|EINTEGRITY|unauthori[sz]ed|authentication|authorization|"
    r"policy|checksum|signature|certificate|hash)\b|permission denied|access is denied|"
    r"\b(?:WinError\s+|os\s+error\s+)5\b|\b(?:CERT|ERR_TLS|ERR_SSL)_",
    re.IGNORECASE,
)
_IDENTITY_FIELDS = ("sourceFingerprint", "marketplaceId", "pluginId", "source", "payloadRoot")
_NATIVE_EXEC = (
    "import json,os,sys;r=json.load(sys.stdin);os.chdir(r['cwd']);"
    "os.environ.clear();os.environ.update(r['environment']);os.execv(r['argv'][0],r['argv'])"
)


@dataclass(frozen=True)
class RegisteredOrigin:
    source: str
    copilot_home: Path
    payload: Path
    definition: dict[str, Any]
    provenance: dict[str, Any]


def _plain(path: Path) -> None:
    if not path.is_absolute() or path.is_symlink() or path.resolve() != path.absolute():
        raise ValueError("Registered origin path must be absolute and ordinary")


def _is_transient_cleanup_error(error: OSError) -> bool:
    if isinstance(error, PermissionError):
        return True
    return _WINDOWS and getattr(error, "winerror", None) in {5, 32, 33}


def _detach_scratch_finalizer(scratch: tempfile.TemporaryDirectory[str]) -> None:
    finalizer = getattr(scratch, "_finalizer", None)
    detach = getattr(finalizer, "detach", None)
    if callable(detach):
        detach()


def _cleanup_scratch(
    scratch: tempfile.TemporaryDirectory[str], *, active_error: bool,
) -> None:
    """Retry transient Windows sharing locks on temp cleanup without masking in-flight errors."""
    for attempt in range(_SCRATCH_CLEANUP_ATTEMPTS):
        try:
            scratch.cleanup()
            return
        except OSError as error:
            if not _is_transient_cleanup_error(error) or attempt == _SCRATCH_CLEANUP_ATTEMPTS - 1:
                if active_error:
                    _detach_scratch_finalizer(scratch)
                    return
                raise
            sleep(_SCRATCH_CLEANUP_BACKOFF_S)


def _error(operation: str, source: str, detail: str) -> RuntimeError:
    return _failure(
        operation, source, subprocess.CompletedProcess([], 1, "", detail),
    )


def _read_user_settings(path: Path) -> dict[str, Any]:
    """Read a user settings file with installation-context's bounded, duplicate-rejecting parser."""
    ic = _bundled_ic()
    if not os.path.lexists(path):
        return {}
    if not path.is_file() or ic._lj(path) or not ic._ochain(path):
        raise ValueError(f"User settings '{path}' unreadable.")
    t1 = ic._ALLOW_JSON_BANNER.set(True)
    t2 = ic._MAX_JSON_BYTES.set(ic._MAX_SET_B)
    try:
        value = ic.read_json(path)
    except (OSError, ValueError, RuntimeError) as exc:
        raise ValueError(str(exc)) from exc
    finally:
        ic._ALLOW_JSON_BANNER.reset(t1)
        ic._MAX_JSON_BYTES.reset(t2)
    if not isinstance(value, dict):
        raise ValueError(f"Expected JSON object: {path}")
    for key in ("enabledPlugins", "extraKnownMarketplaces"):
        if any(k != key and k.lower() == key.lower() for k in value):
            raise ValueError(f"Case-conflicting {key} key in {path}")
        if key in value and not isinstance(value[key], dict):
            raise ValueError(f"{key} must be an object in {path}")
    if any(not isinstance(enabled, bool) for enabled in value.get("enabledPlugins", {}).values()):
        raise ValueError(f"enabledPlugins values must be booleans in {path}")
    mps = value.get("extraKnownMarketplaces", {})
    seen_mps: dict[str, str] = {}
    for key in mps:
        folded = key.casefold()
        if folded in seen_mps and seen_mps[folded] != key:
            raise ValueError(f"Case-conflicting marketplace key {key!r} in {path}")
        seen_mps[folded] = key
    return value


def _registrations(home: Path) -> dict[str, Any]:
    _plain(home)
    registrations: dict[str, Any] = {}
    for name in ("settings.json", "settings.local.json"):
        path = home / name
        _plain(path)
        registrations.update(_read_user_settings(path).get(
            "extraKnownMarketplaces", {},
        ))
    return registrations


def _profile_suite_root(environment: Mapping[str, str] | None) -> Path:
    env = os.environ if environment is None else environment
    home_text = (env.get("USERPROFILE") or env.get("HOME")) if _WINDOWS else env.get("HOME")
    return (Path(home_text) if home_text else Path.home()) / ".copilot-extensions"


def _bundled_ic() -> Any:
    from . import _installation_context

    return _installation_context


def _standing_main_target(
    home: Path, marketplace: str, descriptor: Mapping[str, Any],
    *, environment: Mapping[str, str] | None = None, allow_missing: bool = False,
) -> tuple[Path, Path] | None:
    raw = descriptor.get("path")
    if (
        marketplace != "copilot-extensions" or set(descriptor) != {"source", "path"}
        or descriptor.get("source") not in ("directory", "local") or not isinstance(raw, str) or not raw.strip()
    ):
        return None
    sr, ic = _profile_suite_root(environment), _bundled_ic()
    mp = sr / "main-marketplace"
    dec = Path(raw)
    if ".." in dec.parts:
        return None
    dec_full = dec if dec.is_absolute() else home / dec
    if not ic._snew(sr) or not ic._ochain(mp) or not ic._ochain(dec_full):
        return None
    if os.path.lexists(mp):
        if not mp.is_dir():
            return None
        try:
            return (sr, mp.resolve()) if dec_full.resolve() == mp.resolve() else None
        except OSError:
            return None
    if not allow_missing:
        return None
    try:
        resolved_mp = ic.canonical_path(mp, must_exist=False)
        resolved_dec = ic.canonical_path(dec_full, must_exist=False)
        return (sr, resolved_mp) if ic.paths_equal(resolved_dec, resolved_mp) else None
    except (OSError, ValueError):
        return None


def _interrupted_main_marketplace_logical_source(
    primitive: Any, home: Path, marketplace: str, descriptor: Mapping[str, Any],
    *, environment: Mapping[str, str] | None = None,
) -> Any | None:
    target = _standing_main_target(
        home, marketplace, descriptor, environment=environment, allow_missing=True,
    )
    if target is None:
        return None
    sr, mp = target
    try:
        local_mps = _read_user_settings(home / "settings.local.json").get("extraKnownMarketplaces", {})
        if isinstance(local_mps, dict) and marketplace in local_mps:
            return None
        user_mps = _read_user_settings(home / "settings.json").get("extraKnownMarketplaces", {})
        live_entry = user_mps.get(marketplace) if isinstance(user_mps, dict) else None
        if not (isinstance(live_entry, dict) and set(live_entry) == {"source"} and live_entry.get("source") == dict(descriptor)):
            return None
    except (OSError, ValueError):
        return None
    ic = _bundled_ic()
    try:
        logical = ic._logical_standing_main_source(mp, ic.canonical_path(home / "settings.json"), sr, home)
    except (OSError, ValueError, RuntimeError):
        return None
    if logical is None:
        return None
    if not hasattr(primitive, "_logical_standing_main_source"):
        raise ValueError("Supplied source SDK cannot preserve standing main-marketplace logical binding")
    return logical if (os.path.lexists(mp / ".local-promotion-in-progress.json") or not os.path.lexists(mp)) else None


def _shared_lock_op(fd: int, *, unlock: bool) -> bool:
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes
        import msvcrt

        class _Overlapped(ctypes.Structure):
            _fields_ = [
                ("Internal", ctypes.c_void_p), ("InternalHigh", ctypes.c_void_p),
                ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD),
                ("hEvent", wintypes.HANDLE),
            ]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        ov = _Overlapped(Offset=_WIN_LOCK_OFFSET, OffsetHigh=0, hEvent=None)
        if unlock:
            kernel.UnlockFileEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_Overlapped)]
            kernel.UnlockFileEx.restype = wintypes.BOOL
            return bool(kernel.UnlockFileEx(msvcrt.get_osfhandle(fd), 0, 1, 0, ctypes.byref(ov)))
        kernel.LockFileEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_Overlapped)]
        kernel.LockFileEx.restype = wintypes.BOOL
        if kernel.LockFileEx(msvcrt.get_osfhandle(fd), 0x1, 0, 1, 0, ctypes.byref(ov)):
            return True
        err = ctypes.get_last_error()
        if err in {33, 5}:
            return False
        raise ctypes.WinError(err)
    import fcntl

    if unlock:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return True
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return True
    except OSError as exc:
        if exc.errno in {errno.EACCES, errno.EAGAIN}:
            return False
        raise


@contextlib.contextmanager
def _hold_main_marketplace_read_lease(mp_dir: Path, *, timeout: float = 30.0) -> Iterator[Path]:
    """Hold the shared reader lock on ``.main-marketplace.rw.lock`` while validating/consuming the mirror."""
    target = Path(mp_dir).absolute()
    _plain(target)
    lock_path = target.parent / f".{target.name}.rw.lock"
    _plain(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    acquired = False
    deadline = monotonic() + max(0.0, timeout)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"main-marketplace read lease is not a regular file: {lock_path}")
        while not _shared_lock_op(fd, unlock=False):
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Timed out waiting for main-marketplace read lease: {lock_path}")
            sleep(min(0.05, remaining))
        acquired = True
        yield target
    finally:
        if acquired:
            with contextlib.suppress(OSError):
                _shared_lock_op(fd, unlock=True)
        os.close(fd)


def _verified_standing_mirror_payload(
    primitive: Any, origin: RegisteredOrigin, plugin: str, marketplace: str,
    *, environment: Mapping[str, str] | None = None,
) -> Path | None:
    """Return the catalog-selected payload inside a verified standing ``main-marketplace`` mirror."""
    _ = primitive
    if marketplace != "copilot-extensions":
        return None
    src_def = origin.definition.get("source") if isinstance(origin.definition, dict) else None
    if not isinstance(src_def, dict) or src_def.get("source") not in ("directory", "local"):
        return None
    raw_path = src_def.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    raw_mp = Path(raw_path)
    mp_dir = raw_mp if raw_mp.is_absolute() else origin.copilot_home / raw_mp
    suite_root = _profile_suite_root(environment)
    ic = _bundled_ic()
    if not ic._snew(suite_root):
        return None
    expected_mp = suite_root / "main-marketplace"
    if not ic._ochain(expected_mp) or not expected_mp.is_dir():
        return None
    resolved_mp = mp_dir.resolve()
    if resolved_mp != expected_mp.resolve():
        return None
    if os.path.lexists(resolved_mp / ".changefiles") or os.path.lexists(resolved_mp / ".local-promotion-in-progress.json"):
        return None
    if not ic._valid_pipeline_root(resolved_mp):
        return None
    manifest_path = resolved_mp / ".github" / "plugin" / "marketplace.json"
    if not manifest_path.is_file() or manifest_path.is_symlink():
        return None
    catalog = json.loads(manifest_path.read_text(encoding="utf-8"))
    plugins = catalog.get("plugins") if isinstance(catalog, dict) else None
    if not isinstance(plugins, list):
        return None
    rel_source: str | None = None
    for item in plugins:
        if isinstance(item, dict) and item.get("name") == plugin and isinstance(item.get("source"), str):
            rel_source = item["source"].strip()
            break
    if not rel_source or Path(rel_source).is_absolute() or ".." in Path(rel_source).parts:
        return None
    mp_payload = (resolved_mp / rel_source).resolve(strict=True)
    if not mp_payload.is_relative_to(resolved_mp):
        raise ValueError("Mirror catalog plugin path escapes main-marketplace")
    _plain(mp_payload)
    _plain(mp_payload / "plugin.json")
    manifest = plugin_manifest(mp_payload)
    if (
        manifest.get("name") != plugin
        or manifest.get("marketplace", marketplace) != marketplace
        or not isinstance(manifest.get("version"), str) or not manifest["version"].strip()
    ):
        raise ValueError("Verified mirror produced no valid requested plugin manifest")
    installer = mp_payload / "scripts" / ("install.ps1" if _WINDOWS else "install.sh")
    _plain(installer)
    if not installer.is_file():
        raise ValueError("Verified mirror produced no ordinary native installer")
    return mp_payload


def verified_standing_mirror_payload_for_origin(
    primitive: Any, origin: RegisteredOrigin, *, environment: Mapping[str, str] | None = None,
) -> Path | None:
    """Return the verified in-place standing mirror payload for ``origin`` without invoking acquisition."""
    plugin, marketplace = identity(origin.source)
    src_def = origin.definition.get("source") if isinstance(origin.definition, dict) else None
    if (
        marketplace != "copilot-extensions"
        or not isinstance(src_def, dict)
        or src_def.get("source") not in ("directory", "local")
        or not isinstance(src_def.get("path"), str)
    ):
        return None
    raw_mp = Path(src_def["path"])
    mp_dir = raw_mp if raw_mp.is_absolute() else origin.copilot_home / raw_mp
    expected_mp = _profile_suite_root(environment) / "main-marketplace"
    if (
        os.path.normcase(os.path.normpath(os.path.abspath(str(mp_dir))))
        != os.path.normcase(os.path.normpath(os.path.abspath(str(expected_mp))))
        or not expected_mp.is_dir()
        or expected_mp.is_symlink()
    ):
        return None
    try:
        with _hold_main_marketplace_read_lease(expected_mp, timeout=5.0):
            return _verified_standing_mirror_payload(
                primitive, origin, plugin, marketplace, environment=environment,
            )
    except (OSError, TimeoutError, ValueError):
        return None


def _provenance(
    primitive: Any, home: Path, plugin: str, marketplace: str, definition: Any,
    *, environment: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    identity(f"{plugin}@{marketplace}")
    if not isinstance(definition, dict) or not isinstance(definition.get("source"), dict):
        raise ValueError("Registered source has no acquisition definition")
    descriptor = definition["source"]
    if any(key in descriptor for key in ("canonical", "record", "fingerprint", "sha256", "kind")):
        raise ValueError("Native registration contains receipt-only identity fields")
    kind = descriptor.get("source")
    field = {
        "github": "repo", "git": "url", "url": "url", "directory": "path", "local": "path",
    }.get(kind)
    if field is None or not isinstance(descriptor.get(field), str) or not descriptor[field].strip():
        raise ValueError("Registered source has no supported native acquisition location")
    normalized = (
        _interrupted_main_marketplace_logical_source(
            primitive, home, marketplace, descriptor, environment=environment,
        )
        or primitive._get_declarations(marketplace, home, None, environment)[-1]["source"]
    )
    resolved = primitive.source_identity(normalized, marketplace)
    payload = home / "installed-plugins" / marketplace / plugin
    _plain(payload)
    return {
        "source": {key: resolved[key] for key in ("kind", "canonical", "ref", "record")},
        "sourceFingerprint": resolved["fingerprint"], "marketplaceId": resolved["marketplaceId"],
        "pluginId": plugin, "payloadRoot": str(payload),
        "locator": {"kind": "installed", "copilotHome": str(home), "marketplaceKey": marketplace},
    }


def _ledger(home: Path, source: str, payload: Path) -> dict[str, Any] | None:
    _plain(home / "config.json")
    entries = strict_json(home / "config.json", jsonc_header=True).get("installedPlugins", [])
    if not isinstance(entries, list):
        raise ValueError("Native installed plugin ledger must be an array")
    wanted_plugin, wanted_marketplace = identity(source)
    matches = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("Native installed plugin ledger entry is malformed")
        name, marketplace = entry.get("name"), entry.get("marketplace")
        if not isinstance(name, str) or not isinstance(marketplace, str):
            raise ValueError("Native installed plugin ledger identity is malformed")
        identity(f"{name}@{marketplace}")
        if (name, marketplace) != (wanted_plugin, wanted_marketplace):
            continue
        location = entry.get("cache_path")
        if location is not None and (
            not isinstance(location, str) or Path(location) != payload
        ):
            raise ValueError("Native ledger names another payload root")
        matches.append(entry)
    if len(matches) > 1:
        raise ValueError("Native installed plugin ledger identity is ambiguous")
    return matches[0] if matches else None


def _potential_identity(
    primitive: Any, home: Path, marketplace: str, definition: Any,
    *, environment: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    """Identify candidates only; this never admits incomplete native authority."""
    descriptor = definition.get("source") if isinstance(definition, dict) else None
    if not isinstance(descriptor, dict):
        return None
    kind = descriptor.get("source")
    if kind not in ("github", "git", "url", "directory", "local"):
        return None
    if kind in ("directory", "local") and isinstance(descriptor.get("path"), str):
        # Preserve the logical upstream identity of verified Manager-owned
        # main-marketplace stamps (including interrupted promotions backed by the
        # rollback ledger) while keeping definition as the local acquisition path.
        if marketplace == "copilot-extensions":
            interrupted = _interrupted_main_marketplace_logical_source(
                primitive, home, marketplace, descriptor, environment=environment,
            )
            if interrupted is not None:
                return cast(dict[str, Any] | None, primitive.source_identity(interrupted, marketplace))
            try:
                decls = primitive._get_declarations(marketplace, home, None, environment)
                if decls:
                    return cast(
                        dict[str, Any] | None,
                        primitive.source_identity(decls[-1]["source"], marketplace),
                    )
            except (OSError, ValueError):
                pass
        # Missing unrelated directories must not block another owner. Use the
        # SDK's receipt normalization only to compare identity; strict admission
        # below still requires the real selected directory and native definition.
        path = Path(descriptor["path"])
        path = primitive.canonical_path(
            path if path.is_absolute() else home / path, must_exist=False,
        )
        descriptor = {
            "kind": "directory", "canonical": "directory:" + str(path),
            "ref": descriptor.get("ref", ""),
        }
        normalized = primitive.normalize_source(descriptor, from_receipt=True)
    else:
        normalized = primitive.normalize_source(descriptor, home)
    return cast(dict[str, Any] | None, primitive.source_identity(normalized, marketplace))


def select_registered_origin(
    primitive: Any, *, copilot_home: Path, plugin_id: str, source_fingerprint: str | None,
    marketplace_id: str | None = None, payload_hint: Path | None = None,
    environment: Mapping[str, str] | None = None,
) -> RegisteredOrigin:
    """Select from actual registered definitions even when payload bytes are absent."""
    home = Path(copilot_home)
    try:
        identity(f"{plugin_id}@validation")
        if source_fingerprint is None and payload_hint is None:
            raise ValueError("Origin selection requires a captured identity or attributable payload")
        if payload_hint is not None:
            _plain(Path(payload_hint))
        candidates = []
        invalid = []
        for marketplace, definition in _registrations(home).items():
            if not isinstance(marketplace, str):
                raise ValueError("Native marketplace identity is malformed")
            if payload_hint is not None and (
                home / "installed-plugins" / marketplace / plugin_id != payload_hint
            ):
                continue
            if marketplace_id is not None and not marketplace_id.startswith(
                primitive._slug(marketplace) + "--"
            ):
                continue
            fenced = payload_hint is not None or marketplace_id is not None
            try:
                potential = _potential_identity(
                    primitive, home, marketplace, definition, environment=environment,
                )
            except (OSError, ValueError) as error:
                if fenced:
                    _provenance(
                        primitive, home, plugin_id, marketplace, definition,
                        environment=environment,
                    )
                invalid.append(str(error))
                continue
            if potential is None:
                if fenced:
                    _provenance(
                        primitive, home, plugin_id, marketplace, definition,
                        environment=environment,
                    )
                continue
            if source_fingerprint is not None and potential["fingerprint"] != source_fingerprint:
                continue
            if marketplace_id is not None and potential["marketplaceId"] != marketplace_id:
                continue
            provenance = _provenance(
                primitive, home, plugin_id, marketplace, definition, environment=environment,
            )
            payload = Path(provenance["payloadRoot"])
            source = f"{plugin_id}@{marketplace}"
            _ledger(home, source, payload)
            candidates.append(RegisteredOrigin(
                source, home, payload, copy.deepcopy(definition), copy.deepcopy(provenance),
            ))
        if len(candidates) != 1:
            detail = "; ".join(invalid) if not candidates else ""
            raise ValueError("Registered source is missing, foreign, or ambiguous. " + detail)
        return candidates[0]
    except (OSError, ValueError) as error:
        raise _error("Registered origin selection", plugin_id, str(error)) from error


def _native_acquisition(
    argv: list[str], environment: dict[str, str], cwd: Path, *,
    timeout: float = _ACQUISITION_TIMEOUT_S,
) -> subprocess.CompletedProcess[str]:
    """Bound output and keep native descendants in caller-owned containment."""
    if not _WINDOWS:
        command = [sys.executable, "-I", "-S", "-B", "-c", _NATIVE_EXEC]
        request = json.dumps({"argv": argv, "environment": environment, "cwd": str(cwd)})
        if sys.platform.startswith("linux"):
            result = run_caller_owned(
                command, timeout=timeout, input_text=request,
                max_stdout_bytes=65536, max_stderr_bytes=65536,
            )
        else:
            # The portable owner pins its session/group leader with WNOWAIT;
            # Linux additionally observes caller lifetime and the retired group.
            result = _run_owned(
                command, timeout=timeout, input_text=request, capture_limits=(65536, 65536),
            )
        return subprocess.CompletedProcess(
            argv, result.returncode, result.stdout[:8192], result.stderr[:8192],
        )
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        job = None
        if _WINDOWS:
            process, job = spawn_sync_in_kill_on_close_job(
                argv, require_job=True, allow_breakaway=False,
                env=environment, cwd=cwd, stdin=subprocess.DEVNULL,
                stdout=stdout, stderr=stderr, **no_window_kwargs(),
            )
        else:
            process = subprocess.Popen(
                argv, env=environment, cwd=cwd, stdin=subprocess.DEVNULL,
                stdout=stdout, stderr=stderr, **no_window_kwargs(),
            )
        timeout_error = None
        try:
            try:
                rc = process.wait(timeout=timeout)
            except (subprocess.TimeoutExpired, KeyboardInterrupt) as error:
                if job is None:
                    process.kill()
                    process.wait()
                if isinstance(error, KeyboardInterrupt):
                    raise
                timeout_error = error
        finally:
            if job is not None:
                try:
                    job.terminate_and_wait(5)
                    job.close()
                    process.wait()
                except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                    raise OwnedCleanupError(process, job) from error
        try:
            stdout.seek(0)
            stderr.seek(0)
            captured = (
                stdout.read(8192).decode("utf-8", "replace"),
                stderr.read(8192).decode("utf-8", "replace"),
            )
        except (OSError, ValueError):
            if timeout_error is not None:
                raise timeout_error
            raise
        if timeout_error is not None:
            timeout_error.output = cast(Any, captured[0])
            timeout_error.stderr = cast(Any, captured[1])
            raise timeout_error
        return subprocess.CompletedProcess(argv, rc, *captured)


def _sharing_failure(result: subprocess.CompletedProcess[str]) -> bool:
    detail = result.stdout + "\n" + result.stderr
    # A capped diagnostic cannot prove that no refusal followed the captured text.
    return bool(
        _WINDOWS and result.returncode == 1
        and len(result.stdout.encode("utf-8")) < 8192
        and len(result.stderr.encode("utf-8")) < 8192
        and _SHARING_ERROR.search(detail)
        and not _REFUSAL.search(detail)
    )


def refresh_registered_origin(
    primitive: Any, origin: RegisteredOrigin, *, environment: dict[str, str],
    copilot_command: tuple[str, ...] = ("copilot",),
    lease_stack: contextlib.ExitStack | None = None,
) -> dict[str, Any]:
    """Rehydrate at the unchanged registered path, then verify actual provenance."""
    plugin, marketplace = identity(origin.source)

    def revalidate() -> RegisteredOrigin:
        selected = select_registered_origin(
            primitive, copilot_home=origin.copilot_home, plugin_id=plugin,
            source_fingerprint=origin.provenance["sourceFingerprint"],
            marketplace_id=origin.provenance["marketplaceId"], payload_hint=origin.payload,
            environment=environment,
        )
        if selected.source != origin.source or selected.definition != origin.definition or any(
            selected.provenance[key] != origin.provenance[key] for key in _IDENTITY_FIELDS
        ):
            raise ValueError("Registered source definition or identity changed")
        return selected

    child = dict(environment)
    try:
        timeout = acquisition_timeout(environment)
        deadline = monotonic() + timeout
        revalidate()
        src_def = origin.definition.get("source") if isinstance(origin.definition, dict) else None
        if isinstance(src_def, dict) and src_def.get("source") in ("directory", "local") and isinstance(src_def.get("path"), str):
            raw_mp = Path(src_def["path"])
            mp_dir = raw_mp if raw_mp.is_absolute() else origin.copilot_home / raw_mp
            expected_mp = _profile_suite_root(environment) / "main-marketplace"
            is_standing_target = (
                marketplace == "copilot-extensions"
                and os.path.normcase(os.path.normpath(os.path.abspath(str(mp_dir))))
                == os.path.normcase(os.path.normpath(os.path.abspath(str(expected_mp))))
                and expected_mp.is_dir()
                and not expected_mp.is_symlink()
            )
            if is_standing_target:
                local_lease = contextlib.ExitStack()
                try:
                    local_lease.enter_context(
                        _hold_main_marketplace_read_lease(
                            expected_mp, timeout=max(0.0, deadline - monotonic()),
                        )
                    )
                    if os.path.lexists(mp_dir / ".local-promotion-in-progress.json"):
                        raise ValueError(
                            "Local marketplace mirror promotion is interrupted (.local-promotion-in-progress.json); "
                            "re-run 'worktree-manager update' to heal the mirror before acquiring"
                        )
                    mirror_payload = _verified_standing_mirror_payload(
                        primitive, origin, plugin, marketplace, environment=environment,
                    )
                    if mirror_payload is not None:
                        if lease_stack is not None:
                            lease_stack.push(local_lease.pop_all())
                        # Directory marketplaces load in place without populating installed-plugins cache;
                        # preserve the incumbent ownership path in payloadRoot and pass the leased mirror
                        # payload separately in artifactRoot for installer execution.
                        return {**copy.deepcopy(origin.provenance), "artifactRoot": str(mirror_payload)}
                finally:
                    local_lease.close()
            elif os.path.lexists(mp_dir / ".local-promotion-in-progress.json"):
                raise ValueError(
                    "Local marketplace mirror promotion is interrupted (.local-promotion-in-progress.json); "
                    "re-run 'worktree-manager update' to heal the mirror before acquiring"
                )
            elif (
                not os.path.lexists(expected_mp)
                and _interrupted_main_marketplace_logical_source(
                    primitive, origin.copilot_home, marketplace, src_def, environment=environment,
                ) is not None
            ):
                raise ValueError(
                    "Local marketplace mirror directory is missing; "
                    "re-run 'worktree-manager update' to rebuild the mirror before acquiring"
                )
        registrations = copy.deepcopy(_registrations(origin.copilot_home))
        verb = "update" if _ledger(origin.copilot_home, origin.source, origin.payload) else "install"
        if not copilot_command or any(not isinstance(arg, str) or not arg for arg in copilot_command):
            raise ValueError("Native Copilot command must be nonempty")
        invocation_cwd = Path.cwd()
        child = execution_environment({
            key: value for key, value in environment.items() if key not in GIT_REPOSITORY_SELECTORS
        }, invocation_cwd)
        child = plugin_management_environment(
            origin.definition, child, invocation_cwd, timeout=deadline - monotonic(),
        )
        child["COPILOT_HOME"] = str(origin.copilot_home)
        child["COPILOT_AUTO_UPDATE"] = "false"
        actual_home, _cache = inventory_paths(invocation_cwd, child)
        if actual_home != origin.copilot_home:
            raise ValueError("Native inventory home differs from selected origin")
        argv = list(copilot_command)
        if copilot_command == ("copilot",):
            argv[0] = child.get("COPILOT_PATH") or "copilot"
        argv[0] = execution_executable(argv[0], child, invocation_cwd)
        if _WINDOWS and argv[0].lower().endswith((".cmd", ".bat")):
            argv = windows_batch_command(argv, child)
            argv[0] = execution_executable(argv[0], child, invocation_cwd)
        argv.extend(["plugin", verb, origin.source])
        scratch = tempfile.TemporaryDirectory(prefix="engine-origin-")
        retained = False
        failed = False
        try:
            for attempt in range(_SHARING_ATTEMPTS):
                if attempt:
                    revalidate()
                    if _registrations(origin.copilot_home) != registrations:
                        raise ValueError("Native acquisition changed marketplace registrations")
                    if _ledger(origin.copilot_home, origin.source, origin.payload) is None:
                        raise ValueError("Native update ledger changed before retry")
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(argv, timeout)
                try:
                    result = _native_acquisition(
                        argv, child, Path(scratch.name), timeout=remaining,
                    )
                except OwnedCleanupError as error:
                    retained = True
                    _detach_scratch_finalizer(scratch)
                    setattr(error, "neutral_directory", Path(scratch.name))
                    raise
                except RuntimeError as error:
                    raise _error(
                        "Native acquisition containment", origin.source, str(error),
                    ) from error
                if (
                    verb != "update" or not _sharing_failure(result)
                    or attempt == _SHARING_ATTEMPTS - 1
                    or deadline - monotonic() <= _SHARING_BACKOFF_S
                ):
                    break
                message = (
                    "Native payload refresh hit transient Windows sharing contention; "
                    f"retrying attempt {attempt + 2}/{_SHARING_ATTEMPTS} "
                    "within the original acquisition budget"
                )
                operation = current_operation()
                if operation is not None:
                    operation.progress(message, state="warning")
                else:
                    print(message, file=sys.stderr)
                sleep(_SHARING_BACKOFF_S)
        except BaseException:
            failed = True
            raise
        finally:
            if not retained:
                _cleanup_scratch(scratch, active_error=failed)
        if result.returncode:
            raise _failure("Native origin acquisition", origin.source, result, environment=child)
        revalidate()
        if _registrations(origin.copilot_home) != registrations:
            raise ValueError("Native acquisition changed marketplace registrations")
        entry = _ledger(origin.copilot_home, origin.source, origin.payload)
        if entry is None:
            raise ValueError("Native acquisition did not register the requested plugin")
        _plain(origin.payload / "plugin.json")
        manifest = plugin_manifest(origin.payload)
        if (
            manifest.get("name") != plugin
            or manifest.get("marketplace", marketplace) != marketplace
            or not isinstance(manifest.get("version"), str) or not manifest["version"].strip()
        ):
            raise ValueError("Native acquisition produced no valid requested plugin manifest")
        if entry.get("version") is not None and entry["version"] != manifest["version"]:
            raise ValueError("Native ledger and materialized plugin versions differ")
        installer = origin.payload / "scripts" / ("install.ps1" if _WINDOWS else "install.sh")
        _plain(installer)
        if not installer.is_file():
            raise ValueError("Native acquisition produced no ordinary native installer")
        query = dict(environment)
        query.pop("COPILOT_PLUGIN_ROOT", None)
        actual = primitive.resolve_payload_source(
            payload_root=origin.payload, plugin_id=plugin,
            copilot_home=origin.copilot_home, environment=query,
        )
        if any(actual[key] != origin.provenance[key] for key in _IDENTITY_FIELDS):
            raise ValueError("Acquired payload provenance differs from selected origin")
        return cast(dict[str, Any], actual)
    except subprocess.TimeoutExpired as error:
        if isinstance(error.output, (str, bytes)):
            error.output = cast(Any, redact_plugin_credentials(error.output, child))
        if isinstance(error.stderr, (str, bytes)):
            error.stderr = cast(Any, redact_plugin_credentials(error.stderr, child))
        detail = (
            f"Native acquisition timed out after {error.timeout:g} seconds "
            f"(set {TIMEOUT_ENV} up to 3600 to extend the budget)"
        )
        diagnostics = [str(_error("Registered origin refresh", origin.source, detail))]
        for channel, value in (("stdout", error.stdout), ("stderr", error.stderr)):
            if isinstance(value, bytes):
                text = value.decode("utf-8", "replace")
            elif isinstance(value, str):
                text = value
            else:
                text = ""
            if text:
                diagnostic = _failure(
                    channel, origin.source,
                    subprocess.CompletedProcess([], 1, "", text),
                    environment=child,
                )
                diagnostics.append(str(diagnostic)[:190])
        raise RuntimeError("\n".join(diagnostics)) from error
    except (OSError, ValueError) as error:
        raise _error("Registered origin refresh", origin.source, str(error)) from error
