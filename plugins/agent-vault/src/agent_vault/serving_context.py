"""Admission checks for the process that will own the local Vault endpoint."""

from __future__ import annotations

from collections.abc import Mapping
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import subprocess
import sys
from xml.etree import ElementTree

from agent_procutil import no_window_kwargs
from agent_procutil.footprint import APPS_DIRNAME, SUITE_DIRNAME

from . import config
from .cache import cache_enabled_state, configured_cache_dir, get_cache
from .cache_protection import inspect, inspect_scoped_primary


class ServingContextError(RuntimeError):
    def __init__(self, code: str, reason: str) -> None:
        super().__init__(reason)
        self.code = code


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


def _unix_directory(path: Path, label: str, uid: int, *, shared_socket_parent: bool = False) -> None:
    if ".." in path.parts:
        raise ServingContextError(
            "context_mismatch", f"Unix Vault {label} must not contain parent-directory components",
        )
    try:
        path = path.absolute()
        resolved = path.resolve()
        system_tmp = (
            shared_socket_parent and sys.platform == "darwin"
            and path == Path("/tmp") and resolved == Path("/private/tmp")
        )
        if resolved != path and not system_tmp:
            raise ValueError
        path = resolved
        while True:
            try:
                info = path.lstat()
                break
            except FileNotFoundError:
                path = path.parent
        if stat.S_ISDIR(info.st_mode):
            if info.st_uid == uid and not info.st_mode & 0o022:
                return
            if shared_socket_parent and info.st_uid == 0 and info.st_mode & stat.S_ISVTX:
                return
    except (OSError, RuntimeError, ValueError):
        pass
    raise ServingContextError(
        "context_mismatch", f"Unix Vault {label} must be an unredirected directory owned by the serving user",
    )


def _unix_owner() -> None:
    if sys.platform == "win32":
        raise ServingContextError("context_mismatch", "Unix Vault ownership cannot be checked on Windows")
    uid = os.geteuid()
    if os.getuid() != uid:
        raise ServingContextError("context_mismatch", "Unix Vault requires matching real and effective users")
    _unix_directory(config.home_dir(), "runtime root", uid)
    _unix_directory(config.run_dir(), "rendezvous directory", uid)
    socket = Path(config.SOCKET_PATH)
    _unix_directory(socket.absolute().parent, "socket parent", uid, shared_socket_parent=True)
    try:
        info = socket.lstat()
    except FileNotFoundError:
        return
    except OSError:
        raise ServingContextError("context_mismatch", "Unix Vault socket ownership could not be verified") from None
    if not (stat.S_ISSOCK(info.st_mode) and info.st_uid == uid):
        raise ServingContextError("context_mismatch", "Unix Vault socket belongs to another owner or is not a socket")


def _native_context() -> str:
    if config.IS_WINDOWS:
        try:
            interactive = _windows_interactive()
        except OSError:
            raise ServingContextError(
                "context_mismatch", "Windows Vault could not verify its interactive logon and desktop",
            ) from None
        if not interactive:
            raise ServingContextError(
                "context_mismatch",
                "Windows Vault requires the signed-in user's interactive desktop for protected cache access; "
                "Session 0, S4U and other noninteractive launches cannot own the Vault",
            )
        return "windows-interactive"
    _unix_owner()
    return "unix-user"


def verify() -> dict[str, str]:
    """Prove launch custody without unlocking, writing or falling back to a replica."""
    enabled = cache_enabled_state()
    if enabled is None:
        raise ServingContextError("cache_policy_unknown", "Protected cache policy could not be read")
    context = _native_context()
    try:
        primary = inspect(get_cache())["primary"] if enabled else "disabled"
    except (OSError, RuntimeError, ValueError, ImportError):
        primary = "unreadable"
    if primary not in {"readable", "empty", "disabled"} or (enabled and primary == "disabled"):
        raise ServingContextError(
            "cache_primary_unreadable",
            "Vault cannot read the configured primary protected cache in this launch context; "
            "existing cache data was not changed",
        )
    return {"state": "verified", "context": context, "primary_at_start": primary}


def verify_scoped_primary(
    *, expected_context: str, expected_scope: tuple[str, str],
) -> tuple[str, tuple[str, str]]:
    """Read the selected primary in the current native context and identify its scope."""
    context = _native_context()
    if context != expected_context:
        raise ServingContextError("context_mismatch", "Vault preparation context does not match")
    cache = get_cache()
    root = cache._root_dir
    if not root.is_absolute() or configured_cache_dir() != root:
        raise ServingContextError("cache_context_changed", "Vault preparation cache changed")
    scope = inspect_scoped_primary(cache, expected_scope=expected_scope)
    if configured_cache_dir() != root:
        raise ServingContextError("cache_context_changed", "Vault preparation cache changed")
    if scope is None:
        raise ServingContextError(
            "cache_primary_unreadable", "Vault cannot prove its selected primary protected cache",
        )
    return context, scope


def _verified_owner(response: Mapping[str, object], contexts: tuple[str, ...]) -> bool:
    check = response.get("serving_context")
    return (
        isinstance(check, dict) and check.get("state") == "verified"
        and check.get("context") in contexts
        and check.get("primary_at_start") in ("readable", "empty", "disabled")
    )


def verified_windows_owner(response: Mapping[str, object]) -> bool:
    return _verified_owner(response, ("windows-interactive",))


def verified_local_owner(response: Mapping[str, object], *, is_windows: bool) -> bool:
    return _verified_owner(response, ("windows-interactive",) if is_windows else ("unix-user",))


def unverified_provider(
    response: Mapping[str, object], *, is_windows: bool,
    host_owned_selection: bool = False, delegated_core: bool = False,
) -> bool:
    if host_owned_selection or (is_windows and not delegated_core):
        return not verified_windows_owner(response)
    if is_windows:
        return not _verified_owner(response, ("windows-interactive", "unix-user"))
    return False


def _task_executable(command: str) -> str:
    path = PureWindowsPath(command)
    name = path.name.casefold()
    if name not in {"conhost.exe", "powershell.exe", "pwsh.exe"}:
        return ""
    if command.casefold() == name:
        return name
    windows = os.environ.get("SystemRoot")
    if windows and name in {"conhost.exe", "powershell.exe"}:
        system = PureWindowsPath(windows) / "System32"
        expected = (
            system / name if name == "conhost.exe"
            else system / "WindowsPowerShell" / "v1.0" / name
        )
        return name if path == expected else ""
    programs = os.environ.get("ProgramFiles")
    if programs and name == "pwsh.exe":
        base = PureWindowsPath(programs) / "PowerShell"
        if path.parent.parent == base and path.parent.name in {"7", "7-preview"}:
            return name
    return ""


def _task_installation_root(task: str) -> PureWindowsPath:
    selected = PureWindowsPath(config.home_dir())
    profile = PureWindowsPath(os.environ.get("USERPROFILE") or Path.home())
    if task.casefold() == "agentvault" and selected == profile / SUITE_DIRNAME / APPS_DIRNAME / "agent-vault":
        # The default task is registered at the original root; its script follows the runtime selector.
        return profile / ".agent-vault"  # footprint-path: allow stable Windows task registration
    return selected


def _owned_task_action(definition: ElementTree.Element, task: str) -> bool:
    actions = definition.findall("./{*}Actions")
    if len(actions) != 1 or len(actions[0]) != 1:
        return False
    action = actions[0].find("{*}Exec")
    if action is None or any(len(action.findall(f"{{*}}{field}")) > 1 for field in (
        "Command", "Arguments", "WorkingDirectory",
    )):
        return False
    root = _task_installation_root(task)
    if not root.is_absolute() or ".." in root.parts or any(char in str(root) for char in '%"'):
        return False
    working_directory = action.findtext("{*}WorkingDirectory", "")
    if working_directory and PureWindowsPath(working_directory) != root:
        return False
    executor = _task_executable(action.findtext("{*}Command", ""))
    arguments = action.findtext("{*}Arguments", "")
    if executor == "conhost.exe":
        wrapper = re.fullmatch(r'\s*--headless\s+(?:"([^"]+)"|([^\s"]+))\s+(.+)', arguments, re.I)
        if wrapper is None:
            return False
        executor = _task_executable(wrapper[1] or wrapper[2])
        arguments = wrapper[3]
    if executor not in {"powershell.exe", "pwsh.exe"}:
        return False
    launcher = re.escape(str(root / "service.ps1"))
    operand = f'"{launcher}"'
    if not any(char.isspace() for char in str(root)):
        operand += f"|{launcher}"
    # Match the installer's shell options and its sole, terminal -File argument.
    options = r"(?:(?:-NoProfile|-NonInteractive|-NoLogo)\s+|-ExecutionPolicy\s+Bypass\s+|-WindowStyle\s+Hidden\s+)*"
    return re.fullmatch(rf"\s*{options}-File\s+(?:{operand})\s*", arguments, re.I) is not None


def _task_user_sid(account: str) -> str:
    if re.fullmatch(r"S-\d+(?:-\d+)+", account, re.ASCII | re.I):
        return account.upper()
    if sys.platform != "win32":
        raise OSError("Windows account lookup is not available")

    import ctypes as ct
    from ctypes import wintypes as wt

    security = ct.WinDLL("advapi32", use_last_error=True)
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    lookup = security.LookupAccountNameW
    lookup.argtypes = [
        wt.LPCWSTR, wt.LPCWSTR, wt.LPVOID, ct.POINTER(wt.DWORD),
        wt.LPWSTR, ct.POINTER(wt.DWORD), ct.POINTER(wt.DWORD),
    ]
    lookup.restype = wt.BOOL
    security.ConvertSidToStringSidW.argtypes = [wt.LPVOID, ct.POINTER(ct.c_void_p)]
    security.ConvertSidToStringSidW.restype = wt.BOOL
    kernel.LocalFree.argtypes = [ct.c_void_p]
    kernel.LocalFree.restype = ct.c_void_p

    sid_size, domain_size, kind = wt.DWORD(), wt.DWORD(), wt.DWORD()
    lookup(None, account, None, ct.byref(sid_size), None, ct.byref(domain_size), ct.byref(kind))
    if ct.get_last_error() != 122 or not 0 < sid_size.value <= 68 or domain_size.value > 32768:
        raise OSError("Could not size the registered Vault task account")
    sid = ct.create_string_buffer(sid_size.value)
    domain = ct.create_unicode_buffer(domain_size.value)
    if not lookup(
        None, account, sid, ct.byref(sid_size), domain, ct.byref(domain_size), ct.byref(kind),
    ):
        raise ct.WinError(ct.get_last_error())
    text = ct.c_void_p()
    if not security.ConvertSidToStringSidW(sid, ct.byref(text)):
        raise ct.WinError(ct.get_last_error())
    try:
        return ct.wstring_at(text)
    finally:
        kernel.LocalFree(text)


def _current_user_sid() -> str:
    from zdd.private_windows_native import native

    return native().current_sid()


def _owned_task_principal(principal: ElementTree.Element) -> bool:
    users = principal.findall("{*}UserId")
    if len(users) != 1 or not users[0].text or principal.find("{*}GroupId") is not None:
        return False
    try:
        owner = _current_user_sid()
        return bool(owner) and _task_user_sid(users[0].text) == owner
    except (OSError, RuntimeError, ValueError):
        return False


def use_interactive_task(error: ServingContextError) -> bool:
    """Request the existing owner, never grant admission to the calling logon."""
    if not config.IS_WINDOWS or error.code != "context_mismatch":
        return False
    task = os.environ.get(config.TASK_NAME_ENV) or "AgentVault"
    if not re.fullmatch(r"AgentVault(?:-[A-Za-z0-9._-]+)?", task):
        raise ServingContextError(error.code, f"{error}; configured AgentVault task name is invalid")
    try:
        query = subprocess.run(
            ["schtasks.exe", "/Query", "/TN", task, "/XML"], capture_output=True, timeout=10,
            **no_window_kwargs(),
        )
        if query.returncode != 0 or len(query.stdout) > 65536:
            raise ValueError
        definition = ElementTree.fromstring(query.stdout)
        principal = definition.findall("./{*}Principals/{*}Principal")
        if (
            len(principal) != 1
            or principal[0].findtext("{*}LogonType") != "InteractiveToken"
            or principal[0].findtext("{*}RunLevel", "LeastPrivilege") != "LeastPrivilege"
            or definition.findtext("./{*}Settings/{*}Enabled", "true") != "true"
        ):
            raise ValueError
    except (OSError, ValueError, ElementTree.ParseError, subprocess.SubprocessError):
        raise ServingContextError(
            error.code, f"{error}; no enabled, limited interactive AgentVault task could be verified",
        ) from None
    if definition.findtext("./{*}Settings/{*}MultipleInstancesPolicy") != "Parallel":
        raise ServingContextError(
            error.code, f"{error}; the AgentVault task cannot start a successor while its predecessor "
            "is running. Update the managed task or start from the interactive desktop",
        )
    if not _owned_task_action(definition, task):
        raise ServingContextError(
            error.code, f"{error}; the registered AgentVault task does not exclusively launch "
            "this installation's managed service.ps1",
        )
    if not _owned_task_principal(principal[0]):
        raise ServingContextError(
            error.code, f"{error}; the registered AgentVault task does not verify as the current "
            "Vault user's account",
        )
    try:
        result = subprocess.run(
            ["schtasks.exe", "/Run", "/TN", task], capture_output=True, timeout=10,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        result = None
    if result is None or result.returncode != 0:
        raise ServingContextError(
            error.code, f"{error}; the registered interactive AgentVault task did not accept the start request",
        )
    return True
