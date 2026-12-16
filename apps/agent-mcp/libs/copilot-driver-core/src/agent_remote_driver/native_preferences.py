"""Provider-first native receipt reader and dormant direct-child binding."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

CONTRACT = "native-preference-v1"
MAX_BYTES = 4096
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_START = re.compile(r"[0-9]{1,32}\Z")
_FIELDS = frozenset({"model", "reasoning_effort", "context"})
_AUTHORITY = frozenset({"kind", "platform", "mode", "digest", "target", "start", "space"})
_TOP = frozenset({
    "version", "child_pid", "status", "reason", "values", "sources",
    "provider_selected", "authority",
})
_DISALLOWED_EXTENSIONS = frozenset({
    ".bat", ".cmd", ".ps1", ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh",
    ".com", ".sh", ".bash", ".zsh",
})
_DISALLOWED_EXECUTABLES = frozenset({
    "cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe",
    "wsl", "wsl.exe", "bash", "bash.exe", "sh", "sh.exe", "zsh", "dash", "fish",
    "cscript.exe", "wscript.exe",
})
_WINDOWS_HOME_VARS = ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH")
_POSIX_HOME_VARS = ("HOME",)
_WINDOWS_CANONICAL_VARS = frozenset({
    *_WINDOWS_HOME_VARS,
    "COPILOT_HOME",
    "COPILOT_MODEL",
    "COPILOT_OFFLINE",
    "COPILOT_PROVIDER_BASE_URL",
})
_WAIT_TIMEOUT = 0x00000102


@dataclass(frozen=True)
class NativePreferenceDeclaration:
    """Receiver-owned same-user direct native launch declaration."""

    platform: str
    space: str
    user: str
    executable: str
    mode: str = "defaults"


@dataclass(frozen=True)
class NativeLaunchSnapshot:
    """Pre-spawn validated image, workspace, target digest, and normalized env."""

    declared_image: Path
    workspace: Path
    declared_id: tuple[str, str]
    target_digest: str
    normalized_env: dict[str, str] | None


def _clean_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped or len(stripped) > 256 or any(ord(ch) < 32 for ch in stripped):
        return None
    return stripped


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _path_hash(path: str | os.PathLike[str]) -> str:
    return _sha256_text(str(Path(path).resolve()))


def _current_platform() -> str:
    if sys.platform == "win32":
        return "windows"
    if sys.platform.startswith("linux"):
        return "linux"
    raise ValueError("native preference authority requires Windows or Linux")


def _check_direct_image(raw: str) -> Path:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("native preference executable must be an absolute path")
    candidate = Path(raw)
    if not candidate.is_absolute():
        raise ValueError("native preference executable must be an absolute path")
    resolved = candidate.resolve()
    if not resolved.is_file():
        raise ValueError("native preference executable does not exist as a regular file")
    for path in (candidate, resolved):
        name = path.name.casefold()
        suffix = path.suffix.casefold()
        if suffix in _DISALLOWED_EXTENSIONS or name in _DISALLOWED_EXECUTABLES:
            raise ValueError("native preference authority refuses shell, batch, or carrier launchers")
    try:
        with resolved.open("rb") as handle:
            magic = handle.read(2)
    except OSError as exc:
        raise ValueError("native preference executable cannot be inspected") from exc
    if magic == b"#!":
        raise ValueError("native preference authority refuses shebang script wrappers")
    return resolved


def validate_declaration(declaration: NativePreferenceDeclaration) -> Path:
    """Validate a receiver-owned native declaration against the current OS."""
    if not isinstance(declaration, NativePreferenceDeclaration):
        raise ValueError("native preference declaration is invalid")
    expected_platform = _current_platform()
    if declaration.platform != expected_platform:
        raise ValueError("native preference declaration platform does not match executing OS")
    if declaration.mode not in ("defaults", "selection"):
        raise ValueError("unsupported native preference authority mode")
    if _clean_text(declaration.space) is None or _clean_text(declaration.user) is None:
        raise ValueError("native preference declaration requires non-empty space and user")
    return _check_direct_image(declaration.executable)


def _target_digest_for_resolved(declaration: NativePreferenceDeclaration, resolved: Path) -> str:
    payload = {
        "platform": declaration.platform,
        "space": declaration.space.strip(),
        "user": declaration.user.strip(),
        "executable": str(resolved),
    }
    return _sha256_text(json.dumps(payload, sort_keys=True, separators=(",", ":")))


def native_target_digest(declaration: NativePreferenceDeclaration) -> str:
    """Deterministic digest binding platform, execution space, user, and resolved image."""
    return _target_digest_for_resolved(declaration, validate_declaration(declaration))


def _normalize_windows_env(env: dict[str, str] | None) -> dict[str, str] | None:
    if env is None:
        return None
    seen: dict[str, str] = {}
    normalized: dict[str, str] = {}
    for key, value in env.items():
        folded = key.upper()
        if folded in seen:
            raise ValueError(f"native preference launch refuses case-colliding env keys: {key}")
        seen[folded] = key
        canonical = folded if folded in _WINDOWS_CANONICAL_VARS else key
        normalized[canonical] = value
    return normalized


def _effective_copilot_home(env: dict[str, str] | None, *, platform: str) -> Path:
    if platform == "windows":
        ambient = {key.upper(): value for key, value in os.environ.items()}
        overlay = {key.upper(): value for key, value in (env or {}).items()}
        override = {**ambient, **overlay}.get("COPILOT_HOME", "").strip()
    else:
        effective = {**os.environ, **(env or {})}
        override = effective.get("COPILOT_HOME", "").strip()
    if override and os.path.isabs(override):
        return Path(override)
    return Path.home() / ".copilot"


def _file_identity(path: Path) -> tuple[str, str]:
    from agent_procutil._daemon_instance_identity import path_identity

    return path_identity(path)


def validate_native_launch(
    declaration: NativePreferenceDeclaration,
    argv: list[str],
    env: dict[str, str] | None,
    cwd: str | None,
) -> NativeLaunchSnapshot:
    """Fail closed before process creation and capture the pre-spawn snapshot."""
    declared_image = validate_declaration(declaration)
    if not isinstance(argv, list) or not argv or not isinstance(argv[0], str):
        raise ValueError("native preference launch requires a direct command argv")
    launch_image = _check_direct_image(argv[0])
    declared_id = _file_identity(declared_image)
    if _file_identity(launch_image) != declared_id:
        raise ValueError("native preference launch executable does not match declared image")
    if not isinstance(cwd, str) or not cwd.strip():
        raise ValueError("native preference launch requires an explicit workspace directory")
    workspace = Path(cwd)
    if not workspace.is_absolute() or not workspace.is_dir():
        raise ValueError("native preference launch workspace must be an existing absolute directory")
    if declaration.platform == "windows":
        normalized_env = _normalize_windows_env(env)
        ambient = {key.upper(): value for key, value in os.environ.items()}
        provided = normalized_env or {}
        if any(key in provided and provided[key] != ambient.get(key) for key in _WINDOWS_HOME_VARS):
            raise ValueError("native preference launch refuses caller home environment overrides")
    else:
        normalized_env = dict(env) if env is not None else None
        provided = normalized_env or {}
        if any(key in provided and provided[key] != os.environ.get(key) for key in _POSIX_HOME_VARS):
            raise ValueError("native preference launch refuses caller home environment overrides")
    return NativeLaunchSnapshot(
        declared_image=declared_image,
        workspace=workspace.resolve(),
        declared_id=declared_id,
        target_digest=_target_digest_for_resolved(declaration, declared_image),
        normalized_env=normalized_env,
    )


def _windows_token_sid_and_account(process_handle: int) -> tuple[str, set[str]]:
    if sys.platform != "win32":
        raise RuntimeError("Windows token inspection requires win32")
    import ctypes
    from ctypes import wintypes

    class _SidAndAttributes(ctypes.Structure):
        _fields_ = [("sid", ctypes.c_void_p), ("attributes", wintypes.DWORD)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    advapi.OpenProcessToken.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi.OpenProcessToken.restype = wintypes.BOOL
    advapi.GetTokenInformation.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi.GetTokenInformation.restype = wintypes.BOOL
    advapi.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    advapi.ConvertSidToStringSidW.restype = wintypes.BOOL
    advapi.LookupAccountSidW.argtypes = [
        wintypes.LPCWSTR, ctypes.c_void_p, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
        wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
    ]
    advapi.LookupAccountSidW.restype = wintypes.BOOL

    token = wintypes.HANDLE()
    if not advapi.OpenProcessToken(process_handle, 8, ctypes.byref(token)):
        raise ValueError("native preference Windows process token is unavailable")
    try:
        needed = wintypes.DWORD()
        if advapi.GetTokenInformation(token, 1, None, 0, ctypes.byref(needed)):
            raise ValueError("native preference Windows token sizing failed")
        if ctypes.get_last_error() != 122 or not 0 < needed.value <= 65536:
            raise ValueError("native preference Windows token user info is unavailable")
        buf = ctypes.create_string_buffer(needed.value)
        if not advapi.GetTokenInformation(token, 1, buf, needed, ctypes.byref(needed)):
            raise ValueError("native preference Windows token user read failed")
        sid_ptr = ctypes.cast(buf, ctypes.POINTER(_SidAndAttributes)).contents.sid
        sid_text_ptr = ctypes.c_void_p()
        if not advapi.ConvertSidToStringSidW(sid_ptr, ctypes.byref(sid_text_ptr)):
            raise ValueError("native preference Windows SID conversion failed")
        try:
            sid_text = ctypes.wstring_at(sid_text_ptr)
        finally:
            kernel.LocalFree(sid_text_ptr)
        aliases: set[str] = {sid_text.casefold()}
        name_len = wintypes.DWORD(256)
        domain_len = wintypes.DWORD(256)
        use = wintypes.DWORD()
        name_buf = ctypes.create_unicode_buffer(name_len.value)
        domain_buf = ctypes.create_unicode_buffer(domain_len.value)
        if advapi.LookupAccountSidW(
            None, sid_ptr, name_buf, ctypes.byref(name_len),
            domain_buf, ctypes.byref(domain_len), ctypes.byref(use),
        ):
            account = name_buf.value.strip()
            domain = domain_buf.value.strip()
            if account:
                aliases.add(account.casefold())
                if domain:
                    aliases.add(f"{domain}\\{account}".casefold())
        return sid_text, aliases
    finally:
        kernel.CloseHandle(token)


def _windows_child_facts(handle: int, pid: int) -> tuple[str, str, str, set[str], str]:
    if sys.platform != "win32":
        raise RuntimeError("Windows process inspection requires win32")
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.argtypes = []
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.GetProcessId.argtypes = [wintypes.HANDLE]
    kernel.GetProcessId.restype = wintypes.DWORD
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.GetProcessTimes.argtypes = [
        wintypes.HANDLE, *[ctypes.POINTER(wintypes.FILETIME)] * 4,
    ]
    kernel.GetProcessTimes.restype = wintypes.BOOL
    kernel.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
    ]
    kernel.QueryFullProcessImageNameW.restype = wintypes.BOOL

    if kernel.GetProcessId(handle) != pid:
        raise ValueError("native preference Windows handle PID mismatch")
    if kernel.WaitForSingleObject(handle, 0) != _WAIT_TIMEOUT:
        raise ValueError("native preference Windows child exited before attestation")
    times = [wintypes.FILETIME() for _ in range(4)]
    if not kernel.GetProcessTimes(handle, *(ctypes.byref(item) for item in times)):
        raise ValueError("native preference Windows creation identity is unavailable")
    start = str((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime)
    size = wintypes.DWORD(32768)
    image_buf = ctypes.create_unicode_buffer(size.value)
    if not kernel.QueryFullProcessImageNameW(handle, 0, image_buf, ctypes.byref(size)):
        raise ValueError("native preference Windows child image identity is unavailable")
    host_sid, _ = _windows_token_sid_and_account(int(kernel.GetCurrentProcess()))
    child_sid, child_aliases = _windows_token_sid_and_account(handle)
    return start, image_buf.value, child_sid, child_aliases, host_sid


def _observe_windows_child(
    child: Any,
    declaration: NativePreferenceDeclaration,
    declared_id: tuple[str, str],
    env: dict[str, str] | None,
    workspace: Path,
) -> tuple[str, dict[str, Any]]:
    from .session_host.host_custody import _creation_handle

    pid = getattr(child, "pid", None)
    if type(pid) is not int or pid <= 0:
        raise ValueError("native preference child lacks a valid PID")
    handle = _creation_handle(child)
    if handle is None:
        raise ValueError("native preference Windows child lacks a held creation handle")
    start, image, child_sid, child_aliases, host_sid = _windows_child_facts(int(handle), pid)
    if child_sid != host_sid:
        raise ValueError("native preference Windows child principal does not match Host user")
    if declaration.user.strip().casefold() not in child_aliases:
        raise ValueError("native preference Windows child principal does not match declared user")
    if _file_identity(Path(image)) != declared_id:
        raise ValueError("native preference Windows child image does not match declared executable")
    space = {
        "user": _sha256_text(child_sid),
        "home": _path_hash(Path.home()),
        "settings": _path_hash(_effective_copilot_home(env, platform="windows")),
        "cwd": _path_hash(workspace),
    }
    return start, space


def _linux_child_facts(pid: int) -> tuple[str, tuple[int, ...], str, Path]:
    from .preference_attestation import namespace_context

    stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="surrogateescape")
    tail = stat_text.rsplit(")", 1)[1].split()
    if tail[0] == "Z":
        raise ValueError("native preference Linux child exited before attestation")
    start = tail[19]
    status_text = Path(f"/proc/{pid}/status").read_text(encoding="ascii", errors="surrogateescape")
    uid_values: tuple[int, ...] | None = None
    for line in status_text.splitlines():
        if line.startswith("Uid:"):
            uid_values = tuple(int(part) for part in line.split()[1:5])
            break
    if uid_values is None or len(uid_values) != 4:
        raise ValueError("native preference Linux child UID identity is unavailable")
    parts = [Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()]
    for name in ("mnt", "pid", "user"):
        info = Path(f"/proc/{pid}/ns/{name}").stat()
        parts.append(f"{name}:{info.st_dev}:{info.st_ino}")
    child_ns = _sha256_text("|".join(parts))
    if child_ns != namespace_context()["namespace"]:
        raise ValueError("native preference Linux child namespace does not match Host space")
    exe_path = Path(f"/proc/{pid}/exe")
    return start, uid_values, child_ns, exe_path


def _observe_linux_child(
    child: Any,
    declaration: NativePreferenceDeclaration,
    declared_id: tuple[str, str],
    env: dict[str, str] | None,
    workspace: Path,
) -> tuple[str, dict[str, Any]]:
    from .preference_attestation import user_uid
    from .session_host.host_custody import _is_unreaped_child

    pid = getattr(child, "pid", None)
    if (
        type(pid) is not int or pid <= 0
        or getattr(child, "returncode", None) is not None
        or not _is_unreaped_child(pid)
    ):
        raise ValueError("native preference Linux child is not an owned unreaped child")
    expected_uid = user_uid(declaration.user.strip())
    geteuid = getattr(os, "geteuid", None)
    if not callable(geteuid):
        raise ValueError("native preference Linux UID check unavailable")
    host_uid = int(geteuid())
    if host_uid != expected_uid:
        raise ValueError("native preference Linux declared user does not match Host UID")
    start, uid_values, child_ns, exe_path = _linux_child_facts(pid)
    if any(uid != host_uid for uid in uid_values):
        raise ValueError("native preference Linux child UID does not match Host UID")
    if _file_identity(exe_path) != declared_id:
        raise ValueError("native preference Linux child executable does not match declared image")
    # Reconfirm unreaped ownership after all PID-based /proc and file-ID reads
    # so a concurrent child-watcher reap + PID reuse cannot be attested.
    if getattr(child, "returncode", None) is not None or not _is_unreaped_child(pid):
        raise ValueError("native preference Linux child ownership ended during observation")
    space = {
        "uid": host_uid,
        "namespace": child_ns,
        "home": _path_hash(Path.home()),
        "settings": _path_hash(_effective_copilot_home(env, platform="linux")),
        "cwd": _path_hash(workspace),
    }
    return start, space


def build_native_receipt(
    child: Any,
    declaration: NativePreferenceDeclaration,
    argv: list[str],
    env: dict[str, str] | None,
    cwd: str | None,
    *,
    snapshot: NativeLaunchSnapshot | None = None,
) -> dict[str, Any]:
    """Bind a real held direct child and seal a validated v3 preference receipt.

    Dormant provider foundation: not yet wired into Session Host HELLO or
    --support-json until receiving/retained-launch declaration ownership lands.
    """
    from .preference_attestation import component_digest
    from .session_preferences import execution_settings

    bound = snapshot if snapshot is not None else validate_native_launch(declaration, argv, env, cwd)
    effective_env = bound.normalized_env
    if declaration.platform == "windows":
        start, space = _observe_windows_child(
            child, declaration, bound.declared_id, effective_env, bound.workspace,
        )
    else:
        start, space = _observe_linux_child(
            child, declaration, bound.declared_id, effective_env, bound.workspace,
        )
    pid = int(child.pid)
    candidate = execution_settings(argv, effective_env, pid)
    authority = {
        "kind": CONTRACT,
        "platform": declaration.platform,
        "mode": declaration.mode,
        "digest": component_digest(),
        "target": bound.target_digest,
        "start": start,
        "space": space,
    }
    receipt: dict[str, Any] = {
        "version": 3,
        "child_pid": pid,
        "status": candidate["status"],
        "values": candidate["values"],
        "sources": candidate["sources"],
        "authority": authority,
    }
    if "reason" in candidate:
        receipt["reason"] = candidate["reason"]
    if candidate.get("provider_selected") is True:
        receipt["provider_selected"] = True
    encoded = json.dumps(receipt, separators=(",", ":")).encode("utf-8")
    validated = read_native_receipt(encoded, child_pid=pid, expected_authority=authority)
    if validated is None:
        raise ValueError("native target preference receipt failed verification")
    return validated


async def spawn_native_direct(
    declaration: NativePreferenceDeclaration,
    argv: list[str],
    cwd: str | None,
    env: dict[str, str] | None,
    spawn: Callable[[list[str], str | None, dict[str, str] | None], Awaitable[Any]],
) -> tuple[Any, dict[str, Any]]:
    """Create a declared direct child and reap only this child on any refusal."""
    snapshot = validate_native_launch(declaration, argv, env, cwd)
    spawn_argv = [str(snapshot.declared_image), *argv[1:]]
    spawn_cwd = str(snapshot.workspace)
    child: Any = None
    try:
        child = await spawn(spawn_argv, spawn_cwd, snapshot.normalized_env)
        receipt = build_native_receipt(
            child, declaration, spawn_argv, snapshot.normalized_env, spawn_cwd, snapshot=snapshot,
        )
        return child, receipt
    except BaseException:
        if child is not None:
            from .session_host.child_io import finish_stderr_capture
            from .session_host.host_custody import reap_child

            await reap_child(child, terminate_grace=5)
            await finish_stderr_capture(child)
        raise


def _hash(value: Any) -> bool:
    return isinstance(value, str) and _HASH.fullmatch(value) is not None


def _authority(value: Any) -> bool:
    if not isinstance(value, dict) or set(value) != _AUTHORITY:
        return False
    if (
        value["kind"] != CONTRACT or value["platform"] not in ("windows", "linux")
        or value["mode"] not in ("defaults", "selection")
        or not all(_hash(value[key]) for key in ("digest", "target"))
        or not isinstance(value["start"], str) or not _START.fullmatch(value["start"])
    ):
        return False
    space = value["space"]
    hashes = {"home", "settings", "cwd"}
    identity = {"user"} if value["platform"] == "windows" else {"uid", "namespace"}
    if not isinstance(space, dict) or set(space) != hashes | identity:
        return False
    if value["platform"] == "linux":
        if type(space["uid"]) is not int or not 0 <= space["uid"] <= 2**32 - 1:
            return False
        hashes.add("namespace")
    else:
        hashes.add("user")
    return all(_hash(space[key]) for key in hashes)


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate native receipt field")
        result[key] = value
    return result


def read_native_receipt(
    payload: bytes, *, child_pid: int, expected_authority: dict[str, Any],
) -> dict[str, Any] | None:
    """Compare bounded wire data with evidence supplied by the owning launch.

    The caller must obtain expected_authority from its retained native launch
    and held child, never from this payload. Parsing alone is not attestation.
    Existing HELLO readers deliberately do not call this until adapters exist.
    """
    if (
        not isinstance(payload, bytes) or not 0 < len(payload) <= MAX_BYTES
        or type(child_pid) is not int or child_pid <= 0
        or not _authority(expected_authority)
    ):
        return None
    try:
        receipt = json.loads(payload, object_pairs_hook=_object)
    except (ValueError, UnicodeError, RecursionError):
        return None
    if not isinstance(receipt, dict) or set(receipt) - _TOP:
        return None
    if (
        type(receipt.get("version")) is not int or receipt["version"] != 3
        or type(receipt.get("child_pid")) is not int or receipt["child_pid"] != child_pid
        or receipt.get("status") not in ("resolved", "missing", "error")
        or not _authority(receipt.get("authority"))
        or receipt["authority"] != expected_authority
        or type(receipt.get("provider_selected", False)) is not bool
    ):
        return None
    reason = receipt.get("reason")
    if "reason" in receipt and (
        not isinstance(reason, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,127}", reason)
    ):
        return None
    values, sources = receipt.get("values"), receipt.get("sources")
    if (
        not isinstance(values, dict) or not isinstance(sources, dict)
        or set(values) - _FIELDS or set(values) != set(sources)
        or any(not isinstance(v, str) or not v.strip() for v in values.values())
        or any(v not in ("target-settings", "launch-profile") for v in sources.values())
    ):
        return None
    if expected_authority["mode"] == "defaults":
        explicit = receipt.get("provider_selected") is True or sources.get("model") == "launch-profile"
        if not explicit and (
            receipt["status"] != "resolved"
            or not values.get("model") or not values.get("reasoning_effort")
        ):
            return None
    return receipt
