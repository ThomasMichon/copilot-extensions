"""Scoped, native-parity resolution of ``AGENT_DISPATCH_CONTROL_TOKEN_COMMAND`` from ``service.env``."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import os
from pathlib import Path
import re
import shlex
import stat
import sys

INSTALL_DIR_ENV = "AGENT_DISPATCH_INSTALL_DIR"
CONTROL_TOKEN_COMMAND_ENV = "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND"
CONTROL_TOKEN_COMMAND_INSTALL_ROOT_ENV = "_AGENT_DISPATCH_CONTROL_COMMAND_INSTALL_ROOT"
FORWARDED_CONTROL_COMMAND_SAFEGUARDS = (
    "verified_coordinator_peer",
    "strip_helper_control_env",
)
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


def resolve_control_command_occurrences(
    raw_bytes: bytes,
    base_env: Mapping[str, str],
    root: Path,
    *,
    windows: bool,
    strict: bool,
    preserve_legacy_posix: bool = False,
) -> list[str | None]:
    """Compute file-order resolved values for each ``AGENT_DISPATCH_CONTROL_TOKEN_COMMAND`` line.

    Returns one entry per declaration in file order; an invalid/over-limit
    declaration yields ``None`` (or raises ``ValueError`` when ``strict=True``)
    so callers clear any earlier command instead of leaving a stale one active.
    """
    encoding = "utf-8-sig" if windows else "utf-8"
    try:
        text = raw_bytes.decode(encoding, errors="strict" if strict else "replace")
    except UnicodeDecodeError:
        if strict:
            raise
        return []
    lines = text.splitlines()
    posix_multiline_or_cont = (not windows) and any(
        line.rstrip().endswith("\\") for line in lines
    )
    win_cmd_env = {k.upper(): v for k, v in base_env.items()} if windows else {}
    if windows:
        win_cmd_env[INSTALL_DIR_ENV] = str(root)
    overflowed_keys: set[str] = set()
    results: list[str | None] = []
    posix_poisoned = posix_multiline_or_cont
    for line in lines:
        s = line.strip()
        if not s or s.startswith("#") or (not windows and s.startswith(";")) or "=" not in s:
            continue
        key, value = s.split("=", 1)
        clean_key = key.strip()
        norm_key = clean_key.upper() if windows else clean_key
        raw_value = value.strip()
        if not windows and _has_unclosed_systemd_quote(raw_value):
            posix_poisoned = True
        if norm_key == CONTROL_TOKEN_COMMAND_ENV:
            if windows:
                refs_overflow = any(
                    m.group(1).upper() in overflowed_keys
                    for m in _WINDOWS_PERCENT_ENV_REFERENCE.finditer(raw_value)
                )
                expanded = None if refs_overflow else _expand_windows_percent_bounded(
                    raw_value, win_cmd_env, max_len=_MAX_EXPANDED_VALUE_LEN,
                )
                if expanded is None:
                    if strict:
                        raise ValueError("control-token command exceeds expansion bounds in service.env")
                    win_cmd_env.pop(norm_key, None)
                    overflowed_keys.add(norm_key)
                    results.append(None)
                else:
                    overflowed_keys.discard(norm_key)
                    if expanded == "":
                        win_cmd_env.pop(norm_key, None)
                    else:
                        win_cmd_env[norm_key] = expanded
                    results.append(expanded)
            else:
                parsed = None if posix_poisoned else _parse_systemd_env_value(raw_value)
                if (
                    parsed is None
                    and preserve_legacy_posix
                    and not posix_poisoned
                    and len(raw_value) <= _MAX_EXPANDED_VALUE_LEN
                ):
                    try:
                        argv = shlex.split(raw_value)
                    except ValueError:
                        argv = []
                    if argv and argv[0].strip():
                        parsed = raw_value
                if parsed is None:
                    if strict:
                        raise ValueError("unsupported control-token command quoting in service.env")
                    results.append(None)
                else:
                    results.append(parsed)
        elif windows:
            refs_overflow = any(
                m.group(1).upper() in overflowed_keys
                for m in _WINDOWS_PERCENT_ENV_REFERENCE.finditer(raw_value)
            )
            win_val = None if refs_overflow else _expand_windows_percent_bounded(
                raw_value, win_cmd_env, max_len=_MAX_EXPANDED_VALUE_LEN,
            )
            if win_val is None:
                win_cmd_env.pop(norm_key, None)
                overflowed_keys.add(norm_key)
            elif win_val == "":
                overflowed_keys.discard(norm_key)
                win_cmd_env.pop(norm_key, None)
            else:
                overflowed_keys.discard(norm_key)
                win_cmd_env[norm_key] = win_val
    return results


def _stat_stamp(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return (info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode), info.st_size, info.st_mtime_ns)


def _ordinary_regular_file(info: os.stat_result) -> bool:
    return (
        stat.S_ISREG(info.st_mode)
        and not stat.S_ISLNK(info.st_mode)
        and not (getattr(info, "st_file_attributes", 0) & 0x400)
    )


def windows_handle_owner_trusted(fd: int) -> bool:
    """Verify an opened Windows file handle is owned by the current token and has no untrusted write ACEs."""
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
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        advapi.GetSecurityInfo.restype = wintypes.DWORD
        advapi.GetAclInformation.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.c_int,
        ]
        advapi.GetAclInformation.restype = wintypes.BOOL
        advapi.GetAce.argtypes = [
            ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
        ]
        advapi.GetAce.restype = wintypes.BOOL
        owner, acl, descriptor = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
        # SE_FILE_OBJECT = 1; OWNER_SECURITY_INFORMATION (1) | DACL_SECURITY_INFORMATION (4) = 5
        error = advapi.GetSecurityInfo(
            wintypes.HANDLE(handle),
            1,
            5,
            ctypes.byref(owner),
            None,
            ctypes.byref(acl),
            None,
            ctypes.byref(descriptor),
        )
        if error:
            return False
        try:
            current_sids = set(_daemon_instance_owner._current_sids(os.getpid()))
            owner_sid = _daemon_instance_owner._sid_text(owner)
            if not owner_sid or owner_sid not in current_sids or not acl:
                return False
            trusted_writers = current_sids | {"S-1-5-18", "S-1-5-32-544", "S-1-3-4"}
            info = (wintypes.DWORD * 3)()
            if not advapi.GetAclInformation(acl, info, ctypes.sizeof(info), 2):
                return False
            write_mask = 0x500D0156
            for idx in range(info[0]):
                ace = ctypes.c_void_p()
                if not advapi.GetAce(acl, idx, ctypes.byref(ace)) or ace.value is None:
                    return False
                header = ctypes.string_at(ace, 8)
                kind = header[0]
                if kind in (1, 2, 17):  # Deny, audit, integrity.
                    continue
                if kind != 0:
                    return False
                mask = int.from_bytes(header[4:8], "little")
                if mask & write_mask and _daemon_instance_owner._sid_text(ace.value + 8) not in trusted_writers:
                    return False
            return True
        finally:
            kernel.LocalFree(descriptor)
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
                or (
                    getuid is not None
                    and (
                        actual.st_uid != getuid()
                        or bool(actual.st_mode & (stat.S_IWGRP | stat.S_IWOTH))
                    )
                )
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


_MAX_RUNTIME_PROBE_BYTES = 256 * 1024
_SAFE_INTERPRETER_FLAGS = frozenset({"-u", "-B", "-P"})


def _is_physical_dir(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return (
        stat.S_ISDIR(info.st_mode)
        and not stat.S_ISLNK(info.st_mode)
        and not (getattr(info, "st_file_attributes", 0) & 0x400)
    )


def _read_physical_source(path: Path) -> str | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    if not _ordinary_regular_file(info) or info.st_size > _MAX_RUNTIME_PROBE_BYTES:
        return None
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if len(raw) > _MAX_RUNTIME_PROBE_BYTES:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _slot_site_packages_dir(prefix: Path, bin_name: str) -> Path | None:
    if not _is_physical_dir(prefix):
        return None
    if bin_name.lower() == "scripts":
        lib_dir = prefix / "Lib"
        site_dir = lib_dir / "site-packages"
        return site_dir if (_is_physical_dir(lib_dir) and _is_physical_dir(site_dir)) else None
    if bin_name == "bin":
        for lib_name in ("lib", "lib64"):
            lib_dir = prefix / lib_name
            if not _is_physical_dir(lib_dir):
                continue
            try:
                matches = [
                    d / "site-packages"
                    for d in lib_dir.iterdir()
                    if d.name.startswith("python")
                    and _is_physical_dir(d)
                    and _is_physical_dir(d / "site-packages")
                ]
            except OSError:
                return None
            if matches:
                return matches[0] if len(matches) == 1 else None
    return None


def child_runtime_supports_forwarded_control_command(
    cmd: Sequence[str], *, env: Mapping[str, str] | None = None,
) -> bool:
    """True only when ``cmd`` runs an ``agent_dispatch`` runtime supporting both forwarding safeguards.

    During a mixed-version rollback, a newer supervisor can launch an older
    emitter slot whose package ignores ``_AGENT_DISPATCH_CONTROL_COMMAND_INSTALL_ROOT``
    and does not strip ``AGENT_DISPATCH_CONTROL_TOKEN_COMMAND`` from helper
    subprocesses. Fail closed unless the target interpreter is this exact
    runtime or its own physical ``site-packages/agent_dispatch`` carries both
    safeguard implementations.
    """
    tokens = list(cmd)
    if not tokens or not isinstance(tokens[0], str) or not tokens[0].strip():
        return False
    idx = 1
    while idx < len(tokens) and tokens[idx] != "-m":
        tok = tokens[idx]
        if tok == "-X":
            if idx + 1 >= len(tokens):
                return False
            idx += 2
            continue
        if tok in _SAFE_INTERPRETER_FLAGS:
            idx += 1
            continue
        return False
    if idx + 1 >= len(tokens) or tokens[idx] != "-m" or tokens[idx + 1] != "agent_dispatch":
        return False
    exe = tokens[0].strip()
    if os.path.sep not in exe and (not os.path.altsep or os.path.altsep not in exe):
        return False
    # Compare unfollowed normalized paths: two distinct POSIX venvs can symlink to
    # the same base Python binary, so .resolve() would conflate distinct slots.
    exe_abs = os.path.abspath(exe)
    exe_path = Path(exe_abs)
    exe_norm = os.path.normcase(exe_abs)
    if exe_norm == os.path.normcase(os.path.abspath(sys.executable)):
        return True
    bin_name = exe_path.parent.name
    prefix_path = exe_path.parent.parent
    if (
        os.path.normcase(str(prefix_path)) == os.path.normcase(os.path.abspath(sys.prefix))
        and bin_name.lower() in {"scripts", "bin"}
        and exe_path.name.lower() in {"python", "python3", "python.exe", "pythonw.exe"}
    ):
        return True
    source_env = os.environ if env is None else env
    is_win = os.name == "nt"
    for key, val in source_env.items():
        norm_key = key.upper() if is_win else key
        if norm_key in {"PYTHONPATH", "PYTHONHOME"} and str(val).strip():
            return False
    try:
        if not exe_path.is_file():
            return False
    except OSError:
        return False
    site_dir = _slot_site_packages_dir(prefix_path, bin_name)
    if site_dir is None:
        return False
    pkg_dir = site_dir / "agent_dispatch"
    if not _is_physical_dir(pkg_dir):
        return False
    env_src = _read_physical_source(pkg_dir / "emitter_control_env.py")
    client_src = _read_physical_source(pkg_dir / "client_control.py")
    if env_src is None or client_src is None:
        return False
    required_env = (
        "FORWARDED_CONTROL_COMMAND_SAFEGUARDS",
        *FORWARDED_CONTROL_COMMAND_SAFEGUARDS,
        CONTROL_TOKEN_COMMAND_INSTALL_ROOT_ENV,
        "def strip_control_credential_env(",
    )
    required_client = (
        "CONTROL_TOKEN_COMMAND_INSTALL_ROOT_ENV",
        "def _verify_established_peer(",
    )
    return all(m in env_src for m in required_env) and all(m in client_src for m in required_client)

