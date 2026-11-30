"""Slot construction argv and the managed interpreter selection of the
``versioned-python-tool`` manager: the installer engine's managed-only venv form
(Windows: ``New-SignedVenv``) and its exact-patch probe and preparation.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from .managed_python_tool_model import (
    Blocked,
    CHILD_TIMEOUT_S,
    ENGINE_QUERY_TIMEOUT_S,
    ENGINE_SCRIPT,
    ToolError,
    ToolSpec,
    _MINOR_REQUEST,
)
from . import managed_python_tool_env as _env


def _ps_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _engine_argv(spec: ToolSpec, body: str) -> list[str]:
    """A child that dot-sources the installer engine and runs ``body``, as the installer does.

    The policy is bypassed for this process only (``-ExecutionPolicy Bypass``, as the installer
    driver starts its PowerShell), so a Restricted machine or user policy cannot stop it; native
    stderr is not an error (``Continue``, so 5.1 does not turn uv's progress into a terminating
    NativeCommandError before the engine's own fallbacks run), and the exit code is the result.
    """
    host = _env._on_path("pwsh") or _env._on_path("powershell")
    if not host:
        raise ToolError("PowerShell (pwsh or powershell) was not found on PATH; it runs the installer engine")
    engine = (spec.scripts or _env._scripts_dir()) / ENGINE_SCRIPT
    script = (
        "$ErrorActionPreference = 'Continue'\n"
        # The engine's progress helpers, as other callers of the engine define them.
        "function Write-Step([string]$Message) { [Console]::Error.WriteLine($Message) }\n"
        "function Write-Ok([string]$Message) { [Console]::Error.WriteLine($Message) }\n"
        "function Write-Warn([string]$Message) { [Console]::Error.WriteLine($Message) }\n"
        f". {_ps_literal(str(engine))}\n"
        f"{body}\n"
    )
    # The script stays last: it is the one argument -Command takes.
    return [host, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script]


def _venv_argv(spec: ToolSpec, uv: str, slot: Path, request: str) -> list[str]:
    """The slot's construction child: the installer engine's own managed-only venv form.

    Windows runs the engine's ``New-SignedVenv`` (a signed uv-managed base when one is prepared,
    else ``uv venv --managed-python`` with its resilient retries and its exact-patch retry when
    RedirectionGuard refuses the X.Y request, ``os error 448``). Elsewhere it is the same
    ``uv venv <dir> --managed-python --python <request>`` form the engine uses. Either way the
    base is a uv-managed interpreter for the project's request, never a default or system one.
    """
    if not _env._windows():
        return [uv, "venv", str(slot), "--managed-python", "--python", request]
    python = slot / "Scripts" / "python.exe"
    return _engine_argv(spec, (
        "$ok = $false\n"
        f"try {{ if (New-SignedVenv -VenvDir {_ps_literal(str(slot))} -VenvPython {_ps_literal(str(python))} "
        f"-PythonVersion {_ps_literal(request)} -UvCommand {_ps_literal(uv)} -RequireSignedBase $true "
        "-AllowExisting $false -WithoutPip) { $ok = $true } }\n"
        "catch { [Console]::Error.WriteLine(\"New-SignedVenv failed: $_\") }\n"
        "if ($ok) { exit 0 } else { [Console]::Error.WriteLine('New-SignedVenv failed'); exit 1 }"
    ))


def _exact_patch(spec: ToolSpec, uv: str, request: str) -> str | None:
    """The engine's exact managed patch for an ``X.Y`` request (``Resolve-UvManagedPatchVersion``).

    It is what ``New-SignedVenv`` retries with when RedirectionGuard refuses the X.Y path; asking
    it once up front makes build, slot, admission and launch all use that same selection.
    """
    argv = _engine_argv(spec, (
        f"$v = Resolve-UvManagedPatchVersion -PythonVersion {_ps_literal(request)} -UvCommand {_ps_literal(uv)}\n"
        "if ($v) { [Console]::Out.WriteLine($v) }\n"
        "exit 0"
    ))
    try:
        result = _env.run_caller_owned(
            argv, timeout=ENGINE_QUERY_TIMEOUT_S, input_text="",
            max_stdout_bytes=65536, max_stderr_bytes=65536, env=_env._child_env(),
        )
    except subprocess.TimeoutExpired as exc:
        raise Blocked(
            f"the installer engine did not resolve the managed Python patch for '{request}' within "
            f"{ENGINE_QUERY_TIMEOUT_S:g}s; nothing was changed. Rerun agent-machines restore"
        ) from exc
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError):
        return None
    lines = [line.strip() for line in str(result.stdout or "").splitlines() if line.strip()]
    if result.returncode != 0 or len(lines) != 1 or not re.fullmatch(r"\d+\.\d+\.\d+", lines[0]):
        return None
    return lines[0]


def _prepare_python(uv: str, request: str) -> None:
    """Prepare the managed Python, in the installer bootstrap's own form (bootstrap-uv)."""
    try:
        result = _env.run_caller_owned(
            [uv, "python", "install", "--no-bin", "--no-registry", request],
            timeout=CHILD_TIMEOUT_S, input_text="",
            max_stdout_bytes=65536, max_stderr_bytes=65536, env=_env._child_env(),
        )
    except subprocess.TimeoutExpired as exc:
        raise Blocked(f"`uv python install {request}` did not finish within {CHILD_TIMEOUT_S:g}s") from exc
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as exc:
        raise ToolError(f"cannot prepare a uv-managed Python for '{request}': {exc}") from exc
    if result.returncode != 0:
        raise ToolError(
            f"`uv python install --no-bin --no-registry {request}` failed ({result.returncode}): "
            f"{str(result.stderr or '').strip()[-400:]}"
        )


def _unpinned(requested: str, selected: str) -> bool:
    """Whether the read-only probe left a Windows ``X.Y`` request unpinned (nothing prepared yet)."""
    minor = requested.removeprefix("cpython@")
    return _env._windows() and bool(_MINOR_REQUEST.fullmatch(minor)) and selected == requested


def _selection(spec: ToolSpec, uv: str, request: str, *, prepare: bool) -> str:
    """The one managed selection used end to end: on Windows an ``X.Y`` request is pinned to the
    engine's exact patch (preparing it first, as restore does, when none is prepared yet);
    otherwise the request itself. Without ``prepare`` it is a read-only probe that keeps the
    request when nothing is prepared; reconcile prepares only under the install lock."""
    minor = request.removeprefix("cpython@")
    if not _env._windows() or not _MINOR_REQUEST.fullmatch(minor):
        return request
    exact = _exact_patch(spec, uv, minor)
    if exact is None and prepare:
        _prepare_python(uv, minor)
        exact = _exact_patch(spec, uv, minor)
    if exact is not None:
        return exact
    if not prepare:
        return request
    raise ToolError(
        f"no prepared uv-managed Python matches '{request}' after preparing it; run "
        f"`uv python install {minor}`, then rerun agent-machines restore"
    )
