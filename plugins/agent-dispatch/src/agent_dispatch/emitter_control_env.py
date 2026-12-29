"""Scoped, native-parity resolution of ``AGENT_DISPATCH_CONTROL_TOKEN_COMMAND`` from ``service.env``."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import os
from pathlib import Path
import re
import shlex
import stat
import sys

INSTALL_DIR_ENV = "AGENT_DISPATCH_INSTALL_DIR"
CONTROL_TOKEN_COMMAND_ENV = "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND"
CONTROL_TOKEN_COMMAND_INSTALL_ROOT_ENV = "_AGENT_DISPATCH_CONTROL_COMMAND_INSTALL_ROOT"
CONTROL_CREDENTIAL_ENV_KEYS = frozenset({
    "AGENT_DISPATCH_CONTROL_TOKEN",
    "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND",
    "AGENT_DISPATCH_SHARED_CONTROL_TOKEN",
    "AGENT_DISPATCH_SHARED_CONTROL_TOKEN_COMMAND",
    CONTROL_TOKEN_COMMAND_INSTALL_ROOT_ENV,
})
_MAX_SERVICE_ENV_BYTES = 64 * 1024
_MAX_EXPANDED_VALUE_LEN = 8 * 1024
_MAX_TOTAL_EXPANDED_BYTES = 64 * 1024
_ENV_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_WINDOWS_PERCENT_ENV_REFERENCE = re.compile(r"%([^%]+)%")
_DISALLOWED_COMMAND_EXPANSION_KEYS = frozenset({
    "AGENT_DISPATCH_TOKEN",
    "AGENT_DISPATCH_TOKEN_COMMAND",
    "AGENT_DISPATCH_CONTROL_TOKEN",
    "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND",
    "AGENT_DISPATCH_SHARED_TOKEN",
    "AGENT_DISPATCH_SHARED_TOKEN_COMMAND",
    "AGENT_DISPATCH_SHARED_CONTROL_TOKEN",
    "AGENT_DISPATCH_SHARED_CONTROL_TOKEN_COMMAND",
    "AGENT_DISPATCH_PRODUCER_CAPABILITY",
    "AGENT_DISPATCH_PRODUCER_CAPABILITY_COMMAND",
})
_DISALLOWED_CREDENTIAL_REF_RE = re.compile(
    r"(?:\$\{?|%)(?:"
    + "|".join(sorted(_DISALLOWED_COMMAND_EXPANSION_KEYS, key=len, reverse=True))
    + r")(?:[}%]|(?![A-Za-z0-9_]))",
    re.IGNORECASE,
)


def strip_control_credential_env(
    env: Mapping[str, str], *, windows: bool | None = None,
) -> dict[str, str]:
    """Return a copy of ``env`` with Dispatch control-bearer variables removed."""
    is_win = (os.name == "nt") if windows is None else windows
    if is_win:
        return {k: v for k, v in env.items() if k.upper() not in CONTROL_CREDENTIAL_ENV_KEYS}
    return {k: v for k, v in env.items() if k not in CONTROL_CREDENTIAL_ENV_KEYS}


def _has_unclosed_systemd_quote(value: str) -> bool:
    """True when a POSIX assignment opens a quote that does not close on the same physical line."""
    if not value or value[0] not in ("'", '"'):
        return False
    if value[0] == "'":
        return len(value) < 2 or "'" not in value[1:]
    idx = 1
    end = len(value)
    while idx < end:
        ch = value[idx]
        if ch == "\\":
            if idx + 1 >= end:
                return True
            idx += 2
            continue
        if ch == '"':
            return False
        idx += 1
    return True


def _parse_service_env_assignments(
    raw_bytes: bytes, *, windows: bool, strict: bool = True,
) -> list[tuple[str, str]] | None:
    encoding = "utf-8-sig" if windows else "utf-8"
    try:
        text = raw_bytes.decode(encoding, errors="strict" if strict else "replace")
    except UnicodeDecodeError:
        return None
    lines = text.splitlines()
    if strict and not windows and any(line.rstrip().endswith("\\") for line in lines):
        return None
    assignments: list[tuple[str, str]] = []
    for line in lines:
        s = line.strip()
        if not s or s.startswith("#") or (not windows and s.startswith(";")):
            continue
        if "=" not in s:
            if strict:
                return None
            continue
        key, value = s.split("=", 1)
        clean_key = key.strip()
        if strict and _ENV_KEY_RE.fullmatch(clean_key) is None:
            return None
        val = value.strip()
        if not windows and _has_unclosed_systemd_quote(val):
            return None
        assignments.append((clean_key.upper() if windows else clean_key, val))
    return assignments


def _parse_systemd_env_value(raw_value: str) -> str | None:
    """Parse one systemd ``EnvironmentFile=`` value (no variable expansion; strict unquoting)."""
    if not raw_value:
        return ""
    if raw_value[0] == "'":
        if len(raw_value) < 2 or raw_value[-1] != "'" or "'" in raw_value[1:-1]:
            return None
        return raw_value[1:-1]
    if raw_value[0] == '"':
        out: list[str] = []
        idx = 1
        end = len(raw_value)
        while idx < end:
            ch = raw_value[idx]
            if ch == "\\":
                if idx + 1 >= end:
                    return None
                nxt = raw_value[idx + 1]
                if nxt in ('"', "\\", "$", "`"):
                    out.append(nxt)
                else:
                    out.append("\\" + nxt)
                idx += 2
            elif ch == '"':
                return "".join(out) if idx == end - 1 else None
            else:
                out.append(ch)
                idx += 1
        return None
    out = []
    idx = 0
    end = len(raw_value)
    while idx < end:
        ch = raw_value[idx]
        if ch == "\\":
            if idx + 1 >= end:
                return None
            out.append(raw_value[idx + 1])
            idx += 2
        else:
            out.append(ch)
            idx += 1
    return "".join(out)


def _expand_windows_percent_bounded(
    value: str, env: Mapping[str, str], *, max_len: int,
) -> str | None:
    """Expand ``%VAR%`` references identically to .NET ``ExpandEnvironmentVariables``."""
    parts: list[str] = []
    pos = 0
    total_len = 0
    for match in _WINDOWS_PERCENT_ENV_REFERENCE.finditer(value):
        start, end = match.span()
        if start > pos:
            chunk = value[pos:start]
            total_len += len(chunk)
            if total_len > max_len:
                return None
            parts.append(chunk)
        token = match.group(0)
        replacement = env.get(match.group(1).upper(), token)
        total_len += len(replacement)
        if total_len > max_len:
            return None
        parts.append(replacement)
        pos = end
    if pos < len(value):
        tail = value[pos:]
        total_len += len(tail)
        if total_len > max_len:
            return None
        parts.append(tail)
    return "".join(parts)


def _utf8_byte_length(text: str) -> int | None:
    try:
        return len(text.encode("utf-8"))
    except UnicodeEncodeError:
        return None


def _expand_windows_command_assignments(
    items: list[tuple[str, str]],
    target_idx: int,
    *,
    base_env: Mapping[str, str],
    root: Path,
    reject_credentials: bool,
) -> str | None:
    needed_keys: set[str] = {CONTROL_TOKEN_COMMAND_ENV}
    needed_indices: list[int] = []
    for idx in range(target_idx, -1, -1):
        norm_key, raw_value = items[idx]
        if norm_key not in needed_keys:
            continue
        needed_keys.discard(norm_key)
        if reject_credentials and _DISALLOWED_CREDENTIAL_REF_RE.search(raw_value):
            return None
        needed_indices.append(idx)
        for match in _WINDOWS_PERCENT_ENV_REFERENCE.finditer(raw_value):
            ref = match.group(1).upper()
            if reject_credentials and ref in _DISALLOWED_COMMAND_EXPANSION_KEYS:
                return None
            needed_keys.add(ref)
    needed_indices.reverse()
    scratch = {
        k.upper(): v
        for k, v in base_env.items()
        if not reject_credentials or k.upper() not in _DISALLOWED_COMMAND_EXPANSION_KEYS
    }
    scratch[INSTALL_DIR_ENV] = str(root)
    total_expanded_bytes = 0
    expanded: str | None = None
    for idx in needed_indices:
        norm_key, raw_value = items[idx]
        val = _expand_windows_percent_bounded(
            raw_value, scratch, max_len=_MAX_EXPANDED_VALUE_LEN,
        )
        if val is None:
            return None
        encoded_len = _utf8_byte_length(val)
        if encoded_len is None:
            return None
        total_expanded_bytes += encoded_len
        if total_expanded_bytes > _MAX_TOTAL_EXPANDED_BYTES:
            return None
        if val == "":
            scratch.pop(norm_key, None)
        else:
            scratch[norm_key] = val
        if idx == target_idx:
            expanded = val
    return expanded


def apply_ordered_service_env(
    env: dict[str, str],
    raw_bytes: bytes,
    root: Path,
    *,
    windows: bool,
    strict: bool,
    expand_ordinary: Callable[[str, dict[str, str]], str],
) -> None:
    """Overlay ``service.env`` in exact file order so repeated command declarations work natively."""
    items = _parse_service_env_assignments(raw_bytes, windows=windows, strict=strict)
    if items is None:
        if strict:
            raise ValueError("invalid service.env declaration")
        return
    win_cmd_env = {k.upper(): v for k, v in env.items()} if windows else {}
    if windows:
        win_cmd_env[INSTALL_DIR_ENV] = str(root)
    for norm_key, raw_value in items:
        if norm_key == CONTROL_TOKEN_COMMAND_ENV:
            if windows:
                expanded = _expand_windows_percent_bounded(
                    raw_value, win_cmd_env, max_len=_MAX_EXPANDED_VALUE_LEN,
                )
                if expanded is None:
                    if strict:
                        raise ValueError("control-token command exceeds expansion bounds in service.env")
                    continue
                env[norm_key] = expanded
                if expanded == "":
                    win_cmd_env.pop(norm_key, None)
                else:
                    win_cmd_env[norm_key] = expanded
            else:
                parsed = _parse_systemd_env_value(raw_value)
                if parsed is None:
                    if strict:
                        raise ValueError("unsupported control-token command quoting in service.env")
                    continue
                env[norm_key] = parsed
            continue
        env[norm_key] = expand_ordinary(raw_value, env)
        if windows:
            win_val = _expand_windows_percent_bounded(
                raw_value, win_cmd_env, max_len=_MAX_EXPANDED_VALUE_LEN,
            )
            if win_val == "":
                win_cmd_env.pop(norm_key, None)
            elif win_val is not None:
                win_cmd_env[norm_key] = win_val


def _stat_stamp(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return (info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode), info.st_size, info.st_mtime_ns)


def _ordinary_regular_file(info: os.stat_result) -> bool:
    return (
        stat.S_ISREG(info.st_mode)
        and not stat.S_ISLNK(info.st_mode)
        and not (getattr(info, "st_file_attributes", 0) & 0x400)
    )


def windows_handle_owner_trusted(fd: int) -> bool:
    """Verify an opened Windows file handle is owned by the current process token."""
    if sys.platform != "win32":
        return True
    import ctypes
    from ctypes import wintypes
    import msvcrt
    from agent_procutil import _daemon_instance_owner

    try:
        handle = msvcrt.get_osfhandle(fd)
        advapi, kernel = _daemon_instance_owner._apis()
        advapi.GetSecurityInfo.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            wintypes.DWORD,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        advapi.GetSecurityInfo.restype = wintypes.DWORD
        owner, descriptor = ctypes.c_void_p(), ctypes.c_void_p()
        error = advapi.GetSecurityInfo(
            wintypes.HANDLE(handle),
            1,
            1,
            ctypes.byref(owner),
            None,
            None,
            None,
            ctypes.byref(descriptor),
        )
        if error:
            return False
        try:
            owner_sid = _daemon_instance_owner._sid_text(owner)
        finally:
            kernel.LocalFree(descriptor)
        return bool(owner_sid) and owner_sid in _daemon_instance_owner._current_sids(os.getpid())
    except (OSError, ValueError):
        return False


def _read_trusted_service_env_bytes(
    env_file: Path, *, owner_check: Callable[[int], bool],
) -> bytes | None:
    try:
        before = env_file.lstat()
    except OSError:
        return None
    if not _ordinary_regular_file(before) or before.st_size > _MAX_SERVICE_ENV_BYTES:
        return None
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    getuid = getattr(os, "getuid", None)
    try:
        fd = os.open(env_file, flags)
    except OSError:
        return None
    try:
        stream = os.fdopen(fd, "rb")
    except OSError:
        os.close(fd)
        return None
    try:
        with stream:
            actual = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(actual.st_mode)
                or actual.st_size > _MAX_SERVICE_ENV_BYTES
                or _stat_stamp(before) != _stat_stamp(actual)
                or (getuid is not None and actual.st_uid != getuid())
                or not owner_check(stream.fileno())
            ):
                return None
            raw = stream.read(_MAX_SERVICE_ENV_BYTES + 1)
            after = os.fstat(stream.fileno())
    except OSError:
        return None
    if (
        len(raw) > _MAX_SERVICE_ENV_BYTES
        or _stat_stamp(actual) != _stat_stamp(after)
        or actual.st_ctime_ns != after.st_ctime_ns
    ):
        return None
    try:
        named_after = env_file.lstat()
    except OSError:
        return None
    if (
        not _ordinary_regular_file(named_after)
        or _stat_stamp(before) != _stat_stamp(named_after)
        or before.st_ctime_ns != named_after.st_ctime_ns
    ):
        return None
    return raw


def resolve_emitter_control_token_command(
    root: Path,
    *,
    base_env: Mapping[str, str] | None = None,
    windows: bool | None = None,
    owner_check: Callable[[int], bool] | None = None,
) -> str | None:
    """Read and validate ONLY ``AGENT_DISPATCH_CONTROL_TOKEN_COMMAND`` from ``<root>/service.env``."""
    env_file = root / "service.env"
    raw_bytes = _read_trusted_service_env_bytes(
        env_file, owner_check=owner_check or windows_handle_owner_trusted,
    )
    if raw_bytes is None:
        return None
    is_win = (os.name == "nt") if windows is None else windows
    items = _parse_service_env_assignments(raw_bytes, windows=is_win, strict=True)
    if items is None:
        return None
    target_idx = -1
    for idx, (norm_key, _value) in enumerate(items):
        if norm_key == CONTROL_TOKEN_COMMAND_ENV:
            target_idx = idx
    if target_idx < 0:
        return None
    expanded: str | None = None
    if is_win:
        source = os.environ if base_env is None else base_env
        expanded = _expand_windows_command_assignments(
            items, target_idx, base_env=source, root=root, reject_credentials=True,
        )
    else:
        raw_target = items[target_idx][1]
        if _DISALLOWED_CREDENTIAL_REF_RE.search(raw_target):
            return None
        parsed = _parse_systemd_env_value(raw_target)
        if parsed is None or _DISALLOWED_CREDENTIAL_REF_RE.search(parsed):
            return None
        if len(parsed) > _MAX_EXPANDED_VALUE_LEN:
            return None
        encoded_len = _utf8_byte_length(parsed)
        if encoded_len is None or encoded_len > _MAX_TOTAL_EXPANDED_BYTES:
            return None
        expanded = parsed
    if not isinstance(expanded, str):
        return None
    cleaned = expanded.strip()
    if not cleaned or any(ch in cleaned for ch in ("\r", "\n", "\0")):
        return None
    try:
        argv = shlex.split(cleaned)
    except ValueError:
        return None
    return cleaned if (argv and argv[0].strip()) else None
