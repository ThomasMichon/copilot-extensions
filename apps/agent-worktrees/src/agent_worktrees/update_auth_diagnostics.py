"""Closed, credential-free diagnostics for failed Git credential fills."""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from .update_auth import Runner, Source

CallerContext = Literal["interactive", "noninteractive_session0", "posix", "unknown"]
_IS_WINDOWS = sys.platform == "win32"
VAULT_MARKER = "ce-update-auth-vault: "
ROUTE_MARKER = "ce-update-auth-route: "
_VAULT_FIELDS = {
    "owner_reachability": frozenset({
        "reachable", "unreachable", "access_denied", "not_accepting_work", "session_refused", "timeout",
    }),
    "protected_cache": frozenset({
        "readable", "empty", "unreadable", "disabled", "policy_unavailable", "unverified", "unknown",
    }),
    "reason": frozenset({
        "owner_unreachable", "protected_cache_unavailable", "helper_timeout", "host_not_allowed",
        "helper_empty",
    }),
}
_ROUTE_FIELDS = {"reason": frozenset({"helper_timeout"})}
_HELPERS = {
    "agent-vault": "agent-vault", "manager": "gcm", "manager-core": "gcm", "gcm": "gcm",
    "gh": "gh", "store": "store", "cache": "cache", "wincred": "wincred",
    "osxkeychain": "osxkeychain", "libsecret": "libsecret",
}
_PROVIDER_REASONS = {
    "timeout": "provider_timeout", "mismatch": "account_mismatch",
    "unavailable": "provider_unavailable", "denied": "provider_denied",
}
_DEFAULT_PORTS = {"http": 80, "https": 443}
_HELPER_CONFIG_REGEXP = r"^credential\.(.+\.)?helper$"


def _windows_interactive() -> bool:
    if sys.platform != "win32":
        raise OSError("Windows desktop inspection is not available")

    import ctypes as ct
    from ctypes import wintypes as wt

    kernel = ct.WinDLL("kernel32", use_last_error=True)
    user = ct.WinDLL("user32", use_last_error=True)
    security = ct.WinDLL("advapi32", use_last_error=True)
    kernel.ProcessIdToSessionId.argtypes = [wt.DWORD, ct.POINTER(wt.DWORD)]
    kernel.ProcessIdToSessionId.restype = wt.BOOL
    user.GetProcessWindowStation.argtypes = []
    user.GetProcessWindowStation.restype = wt.HANDLE
    user.GetUserObjectInformationW.argtypes = [
        wt.HANDLE, ct.c_int, wt.LPVOID, wt.DWORD, ct.POINTER(wt.DWORD),
    ]
    user.GetUserObjectInformationW.restype = wt.BOOL
    security.CreateWellKnownSid.argtypes = [ct.c_int, wt.LPVOID, wt.LPVOID, ct.POINTER(wt.DWORD)]
    security.CreateWellKnownSid.restype = wt.BOOL
    security.CheckTokenMembership.argtypes = [wt.HANDLE, wt.LPVOID, ct.POINTER(wt.BOOL)]
    security.CheckTokenMembership.restype = wt.BOOL

    session = wt.DWORD()
    if not kernel.ProcessIdToSessionId(os.getpid(), ct.byref(session)):
        raise ct.WinError(ct.get_last_error())
    if session.value == 0:
        return False
    station = user.GetProcessWindowStation()
    station_name = ct.create_unicode_buffer(256)
    size = wt.DWORD()
    if not station or not user.GetUserObjectInformationW(
        station, 2, station_name, ct.sizeof(station_name), ct.byref(size),  # UOI_NAME
    ):
        raise ct.WinError(ct.get_last_error())
    sid = ct.create_string_buffer(68)  # SECURITY_MAX_SID_SIZE
    size.value = ct.sizeof(sid)
    interactive = wt.BOOL()
    if not security.CreateWellKnownSid(11, None, sid, ct.byref(size)):  # WinInteractiveSid
        raise ct.WinError(ct.get_last_error())
    if not security.CheckTokenMembership(None, sid, ct.byref(interactive)):
        raise ct.WinError(ct.get_last_error())
    return bool(interactive.value and station_name.value.casefold() == "winsta0")


def caller_context() -> CallerContext:
    if not _IS_WINDOWS:
        return "posix"
    try:
        return "interactive" if _windows_interactive() else "noninteractive_session0"
    except OSError:
        return "unknown"


def classify_helper(raw: str) -> str:
    command = raw.strip().removeprefix("!").lstrip()
    match = re.match(r"""(?:"([^"]+)"|'([^']+)'|([^\s;&|]+))""", command)
    if not match:
        return "custom"
    executable = next(value for value in match.groups() if value is not None)
    name = re.split(r"[/\\]", executable)[-1].casefold()
    name = re.sub(r"\.(?:exe|cmd|bat|ps1)$", "", name)
    direct = _HELPERS.get(name.removeprefix("git-credential-"))
    if direct is not None:
        return direct
    lower = command.casefold()
    if re.search(r"(?:^|[\s/\\'\"])agent[-_]vault(?:\.(?:exe|cmd|bat|ps1))?(?:\s|$|['\"])", lower) and "git-credential" in lower:
        return "agent-vault"
    if re.search(r"(?:^|[\s/\\'\"])git-credential-manager(?:-core)?(?:\.(?:exe|cmd|bat|ps1))?(?:\s|$|['\"])", lower):
        return "gcm"
    if re.search(r"(?:^|[\s/\\'\"])gh(?:\.(?:exe|cmd|bat|ps1))?\s+auth\s+git-credential\b", lower):
        return "gh"
    return "custom"


def _split_hostport(hostport: str) -> tuple[str, int | None] | None:
    if not hostport:
        return "", None
    if hostport.startswith("["):
        end = hostport.find("]")
        if end < 0:
            return None
        host = hostport[1:end].casefold()
        rest = hostport[end + 1:]
        if not rest:
            return host, None
        if not rest.startswith(":") or not rest[1:].isdigit():
            return None
        return host, int(rest[1:])
    if ":" in hostport:
        host, port = hostport.rsplit(":", 1)
        if not port.isdigit():
            return None
        return host.casefold(), int(port)
    return hostport.casefold(), None


def _matches_credential_pattern(
    pattern: str, url: str, expected_account: str | None,
) -> bool:
    if not pattern:
        return False
    target = urlsplit(url)
    target_scheme = target.scheme.casefold()
    target_netloc = target.netloc.rsplit("@", 1)[-1].casefold()
    if "://" not in pattern:
        return pattern.casefold() == target_netloc
    scheme, rest = pattern.split("://", 1)
    if scheme.casefold() != target_scheme:
        return False
    if not rest:
        return True
    authority, _, raw_path = rest.partition("/")
    target_user = target.username or expected_account
    if "@" in authority:
        pat_user, hostport = authority.rsplit("@", 1)
        pat_user = pat_user.partition(":")[0]
        if not target_user or pat_user != target_user:
            return False
    else:
        hostport = authority
    parsed_host = _split_hostport(hostport)
    if parsed_host is None:
        return False
    pat_host, pat_port = parsed_host
    if pat_host:
        target_host = (target.hostname or "").casefold()
        pat_labels = pat_host.split(".")
        target_labels = target_host.split(".")
        if len(pat_labels) != len(target_labels) or not all(
            part == "*" or part == actual for part, actual in zip(pat_labels, target_labels)
        ):
            return False
        default_port = _DEFAULT_PORTS.get(target_scheme)
        target_port = default_port if target.port is None else target.port
        effective_port = default_port if pat_port is None else pat_port
        if effective_port != target_port:
            return False
    elif pat_port is not None:
        return False
    pat_path = raw_path.strip("/")
    if pat_path:
        target_path = target.path.strip("/")
        if target_path != pat_path and not target_path.startswith(pat_path + "/"):
            return False
    return True


def _parse_credential_entries(stdout: str) -> list[tuple[str, str]] | None:
    if not stdout:
        return []
    entries: list[tuple[str, str]] = []
    for record in stdout.removesuffix("\0").split("\0"):
        key, sep, value = record.partition("\n")
        lower = key.casefold()
        if not (
            lower == "credential.helper"
            or (lower.startswith("credential.") and lower.endswith(".helper"))
        ):
            return None
        if sep:
            entries.append((key, value))
    return entries


def effective_helpers(
    src: Source, env: Mapping[str, str], runner: Runner, fallback_chain: Sequence[str],
    *, expected_account: str | None = None,
) -> tuple[str, ...]:
    values: Sequence[str] = fallback_chain
    try:
        query = runner(
            ["git", "config", "--null", "--get-regexp", _HELPER_CONFIG_REGEXP],
            cwd=src.cwd, env=env,
        )
    except (AssertionError, NotImplementedError):
        pass
    else:
        if query.status == 0 and not query.timed_out and not query.truncated:
            entries = _parse_credential_entries(query.stdout)
            if entries is not None:
                matched: list[str] = []
                for key, value in entries:
                    if key.casefold() == "credential.helper":
                        matched.append(value)
                    else:
                        pattern = key[len("credential."):-len(".helper")]
                        if _matches_credential_pattern(pattern, src.url, expected_account):
                            matched.append(value)
                values = matched
    helpers: list[str] = []
    for value in values:
        if value == "":
            helpers.clear()
        else:
            helpers.append(classify_helper(value))
    return tuple(dict.fromkeys(helpers))


def _selected_helper(
    helpers: Sequence[str], *, vault: Mapping[str, str] | None,
    has_credentials: bool, timed_out: bool, route_timed_out: bool,
) -> str:
    if not helpers:
        return "none"
    if len(helpers) == 1:
        return helpers[0]
    if has_credentials or vault is None:
        return "unknown"
    if timed_out or route_timed_out:
        return "agent-vault" if vault["reason"] == "helper_timeout" else "unknown"
    return "agent-vault" if vault["reason"] != "helper_empty" else "unknown"


def _validated_marker(line: str, prefix: str, fields: Mapping[str, frozenset[str]]) -> dict[str, str] | None:
    if not line.startswith(prefix):
        return None

    def unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
        data = dict(pairs)
        if len(pairs) != len(data):
            raise ValueError("duplicate marker field")
        return data

    try:
        data = json.loads(line[len(prefix):], object_pairs_hook=unique_keys)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or data.keys() != fields.keys():
        return None
    validated: dict[str, str] = {}
    for key, allowed in fields.items():
        value = data[key]
        if not isinstance(value, str) or value not in allowed:
            return None
        validated[key] = value
    return validated


def parse_stderr_diagnostics(stderr: str) -> tuple[dict[str, str] | None, dict[str, str] | None]:
    vault: dict[str, str] | None = None
    route: dict[str, str] | None = None
    for line in stderr.split("\n"):
        marker = _validated_marker(line, VAULT_MARKER, _VAULT_FIELDS)
        # Preserve evidence of a timeout even when another vault invocation follows.
        if marker is not None and (vault is None or vault["reason"] != "helper_timeout"):
            vault = marker
        route = _validated_marker(line, ROUTE_MARKER, _ROUTE_FIELDS) or route
    return vault, route


def build_fill_diagnostics(
    src: Source, env: Mapping[str, str], runner: Runner, fallback_chain: Sequence[str], *,
    stderr: str, timed_out: bool, has_credentials: bool, provider_status: str,
    expected_account: str | None = None,
) -> dict[str, object]:
    helpers = effective_helpers(
        src, env, runner, fallback_chain, expected_account=expected_account,
    )
    vault, route = parse_stderr_diagnostics(stderr)
    owner = cache = "unknown" if "agent-vault" in helpers else "not_applicable"
    if vault is not None:
        owner, cache = vault["owner_reachability"], vault["protected_cache"]
    if has_credentials:
        reason = _PROVIDER_REASONS.get(provider_status, "provider_unavailable")
    elif timed_out or route is not None or (vault is not None and vault["reason"] == "helper_timeout"):
        reason = "helper_timeout"
    elif vault is not None:
        reason = vault["reason"]
    else:
        reason = "helper_empty" if helpers else "no_helper_selected"
    return {
        "caller_context": caller_context(),
        "helpers": list(helpers),
        "helper_selected": _selected_helper(
            helpers, vault=vault, has_credentials=has_credentials,
            timed_out=timed_out, route_timed_out=route is not None,
        ),
        "owner_reachability": owner,
        "protected_cache": cache,
        "reason": reason,
    }
