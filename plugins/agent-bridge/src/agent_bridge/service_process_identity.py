"""Recognize daemon entrypoints, not module names buried in other arguments."""

from __future__ import annotations

import ctypes
import ntpath
import posixpath
import re
import sys


WINDOWS_WATCHDOG_START_CODE = (
    "import os,sys,time;"
    "time.sleep(float(sys.argv[1]));"
    "import runpy;"
    "sys.argv=['agent_bridge',*sys.argv[2:]];"
    "runpy.run_module('agent_bridge',run_name='__main__',alter_sys=True)"
)


def _basename(value: str) -> str:
    return ntpath.basename(value).lower() if sys.platform == "win32" else posixpath.basename(value)


def _absolute(value: str) -> bool:
    if sys.platform == "win32":
        return bool(ntpath.splitdrive(value)[0]) and ntpath.isabs(value)
    return posixpath.isabs(value)


def _starts_daemon(arguments: list[str]) -> bool:
    for argument in arguments:
        if argument != "--json":
            return argument == "start"
    return False


def bridge_daemon_argv(arguments: list[str]) -> bool:
    """Match supported module, evidence-archive and installed console launches."""
    if not arguments:
        return False
    scripts = {"agent-bridge", "agent-bridge.exe", "agent-bridge-script.py"}
    if _basename(arguments[0]) in scripts:
        return _starts_daemon(arguments[1:])
    if not re.fullmatch(r"pythonw?(?:\d+(?:\.\d+)*)?(?:\.exe)?", _basename(arguments[0])):
        return False
    index = 1
    while index < len(arguments):
        option = arguments[index]
        if option == "-m":
            return (
                arguments[index + 1:index + 2] == ["agent_bridge"]
                and _starts_daemon(arguments[index + 2:])
            )
        if option == "-c":
            bootstrap: str | None
            try:
                from agent_procutil._daemon_instance_child import _BOOTSTRAP
                bootstrap = _BOOTSTRAP
            except ImportError:
                bootstrap = None
            if (
                bootstrap is not None
                and arguments[index + 1:index + 2] == [bootstrap]
                and arguments[index + 2:index + 3]
            ):
                helper = arguments[index + 2]
                return _absolute(helper) and bridge_daemon_argv([arguments[0], *arguments[index + 3:]])
            return (
                sys.platform == "win32"
                and arguments[index + 1:index + 2] == [WINDOWS_WATCHDOG_START_CODE]
                and _starts_daemon(arguments[index + 3:])
            )
        if option == "--":
            index += 1
            break
        if option in ("-W", "-X", "--check-hash-based-pycs"):
            index += 2
        elif re.fullmatch(r"-[bBdEiIOPqsSuvx]+", option) or option.startswith(("-W", "-X")):
            index += 1
        elif option.startswith("-"):
            return False
        else:
            break
    if (
        index < len(arguments)
        and _absolute(arguments[index])
        and _basename(arguments[index]) == "runtime_launcher.py"
    ):
        rest = arguments[index + 1:]
        if rest[:1] == ["--gui-runtime"]:
            rest = rest[1:]
        if (
            rest[:1] == ["--runtime-identity"]
            and len(rest) >= 2
            and re.fullmatch(r"[0-9a-f]{32}:[0-9a-f]{64}", rest[1])
        ):
            rest = rest[2:]
        return rest[:2] == ["-m", "agent_bridge"] and _starts_daemon(rest[2:])
    if (
        index < len(arguments)
        and _absolute(arguments[index])
        and _basename(arguments[index]) == "command-errors.pyz"
        and arguments[index + 1:index + 6] == [
            "run", "agent-bridge", "agent-bridge-runtime", "agent_bridge", "--",
        ]
    ):
        return _starts_daemon(arguments[index + 6:])
    return (
        index + 1 < len(arguments)
        and _basename(arguments[index]) in scripts
        and _starts_daemon(arguments[index + 1:])
    )


def split_windows_command(command: str) -> list[str]:
    """Split an OS-reported Windows command line with native quoting rules."""
    if sys.platform != "win32":
        raise OSError("Native Windows command-line splitting is unavailable")
    shell = ctypes.WinDLL("shell32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    shell.CommandLineToArgvW.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
    shell.CommandLineToArgvW.restype = ctypes.POINTER(ctypes.c_wchar_p)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    count = ctypes.c_int()
    arguments = shell.CommandLineToArgvW(command, ctypes.byref(count))
    if not arguments:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return [arguments[index] for index in range(count.value)]
    finally:
        kernel.LocalFree(arguments)
