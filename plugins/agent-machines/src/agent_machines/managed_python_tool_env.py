"""Environment seams of the ``versioned-python-tool`` manager: platform, payload helpers,
owned children, uv queries and slot admission.

Other modules look these up as ``managed_python_tool_env.<name>`` at call time, so a
test replaces a seam once, here, for every caller.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import cast

# The prepared-only UV boundary (reused, not restated): its interpreter-selection variables are
# cleared for every construction child, the launchers' lookup and the tool itself, and its
# resolver admits a slot's interpreter exactly as the launcher does on every start.
from agent_procutil.managed_python import _SELECTION_ENV
from agent_procutil.managed_python import resolve_runtime_python as _resolve_runtime_python
from agent_procutil.owned_process import run_caller_owned as run_caller_owned

from .managed_python_tool_model import (
    Blocked,
    CHILD_TIMEOUT_S,
    ChildFailed,
    Custody,
    FIND_ARGS,
    PAYLOAD_ROOT_ENV,
    ToolError,
    UV_QUERY_TIMEOUT_S,
    _REQUIRED_HELPERS,
)


# --------------------------------------------------------------------------- #
# Environment seams (tests replace these)
# --------------------------------------------------------------------------- #
def _windows() -> bool:
    return os.name == "nt"


_modules: dict[str, ModuleType] = {}


def _scripts_dir(home: Path | None = None) -> Path:
    """The payload's ``scripts`` directory holding the runtime helpers.

    Deployed, ``agent_machines`` is installed in a runtime environment that is separate from the
    payload, so the helpers are found through (1) the payload the plugin's own launchers export
    (``AGENT_MACHINES_PAYLOAD_ROOT``), (2) the install record the PATH binstub uses to find its
    payload (``<home>/.agent-machines/payload-dir``; the binstub runs the runtime without the
    variable) and only then (3) the package's own source tree (a checkout, an editable install).
    A directory counts only if it holds every helper.
    """
    candidates: list[Path] = []
    declared = os.environ.get(PAYLOAD_ROOT_ENV)
    if declared and Path(declared).is_absolute():
        candidates.append(Path(declared) / "scripts")
    if home is not None:
        try:
            recorded = (home / ".agent-machines" / "payload-dir").read_text(encoding="utf-8").strip()
        except OSError:
            recorded = ""
        if recorded and Path(recorded).is_absolute():
            candidates.append(Path(recorded) / "scripts")
    candidates.append(Path(__file__).resolve().parents[2] / "scripts")
    for scripts in candidates:
        if all((scripts / name).is_file() for name in _REQUIRED_HELPERS):
            return scripts
    raise ToolError(
        "the agent-machines runtime helpers (scripts/versioned_runtime.py and its family) were not "
        f"found; looked in {', '.join(str(path) for path in candidates)}. Run through the "
        f"agent-machines launcher, or set {PAYLOAD_ROOT_ENV} to the agent-machines payload directory"
    )


def _load_file_module(name: str, path: Path) -> ModuleType:
    if name not in _modules:
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:
            raise ToolError(f"runtime helper is unavailable: {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(name, None)
            raise
        _modules[name] = module
    return _modules[name]


def _load_runtime(scripts: Path | None = None) -> ModuleType:
    return _load_file_module(
        "_agent_machines_tool_runtime", (scripts or _scripts_dir()) / "versioned_runtime.py",
    )


def _owned_module(scripts: Path | None = None) -> ModuleType:
    return _load_file_module(
        "_agent_machines_tool_owned_process", (scripts or _scripts_dir()) / "installer_engine_process.py",
    )


def _procutil() -> ModuleType | None:
    if not _windows():
        return None
    import agent_procutil

    return agent_procutil


def _output(stdout: str | bytes | None, stderr: str | bytes | None) -> str:
    def text(data: str | bytes | None) -> str:
        if data is None:
            return ""
        return data.decode("utf-8", errors="replace") if isinstance(data, bytes) else data

    return f"--- stdout ---\n{text(stdout).rstrip()}\n--- stderr ---\n{text(stderr).rstrip()}"


def _child_env() -> dict[str, str]:
    """The environment of every construction child: interpreter selection removed.

    The same variables the prepared-only UV boundary strips, so ``--managed-python --python
    <request>`` is the only selection input (operator settings such as ``UV_PYTHON_INSTALL_DIR``
    stay).
    """
    return {key: value for key, value in os.environ.items() if key.upper() not in _SELECTION_ENV}


def _run_child(
    argv: list[str], *, cwd: Path, timeout: float, custody: Custody,
) -> subprocess.CompletedProcess[str]:
    """Run one child under ``run_owned``; settled failures become ``ChildFailed``.

    Anything else it raises (a stop-API or teardown error) is deliberately not
    translated: the caller treats it as an unconfirmed process tree.
    """
    owned = _owned_module(Path(cast(str, custody.runtime.__file__)).parent)  # the helpers already in use
    command = subprocess.list2cmdline(argv)
    try:
        return cast(subprocess.CompletedProcess[str], owned.run_owned(
            argv, cwd=cwd, env=_child_env(), timeout=timeout, procutil=_procutil(),
            construction_fd=custody.descriptor, runtime_root=custody.root,
            runtime_version=custody.generation, runtime_path=Path(cast(str, custody.runtime.__file__)),
        ))
    except subprocess.CalledProcessError as exc:
        raise ChildFailed(f"`{command}` exited {exc.returncode}\n{_output(exc.stdout, exc.stderr)}") from exc
    except owned.ChildTimeoutExpired as exc:
        raise ChildFailed(
            f"`{command}` timed out after {timeout:g}s; its process tree is confirmed stopped\n"
            f"{_output(exc.stdout, exc.stderr)}"
        ) from exc
    except owned.ChildLaunchError as exc:
        raise ChildFailed(f"`{command}` could not start: {exc}") from exc


def _child(argv: list[str], *, cwd: Path, custody: Custody) -> subprocess.CompletedProcess[str]:
    result = _run_child(argv, cwd=cwd, timeout=CHILD_TIMEOUT_S, custody=custody)
    if result.returncode != 0:
        raise ChildFailed(
            f"`{subprocess.list2cmdline(argv)}` exited {result.returncode}\n"
            f"{_output(result.stdout, result.stderr)}"
        )
    return result


def _uv_query(uv: str, args: list[str]) -> str | None:
    """One read-only uv query under the prepared-only environment, or ``None``.

    The answer counts only when uv exits 0 *and* prints exactly one non-empty line: the same
    acceptance rule the launchers apply, so reconcile and launch never disagree about it.
    """
    env = _child_env()
    env.update({"UV_NO_CONFIG": "1", "UV_OFFLINE": "1"})  # as the shared resolver runs uv
    try:
        result = run_caller_owned(
            [uv, *args], timeout=UV_QUERY_TIMEOUT_S, input_text="",
            max_stdout_bytes=65536, max_stderr_bytes=65536, env=env,
        )
    except subprocess.TimeoutExpired as exc:
        raise _uv_timeout(uv, args) from exc
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError):
        return None
    lines = [line for line in str(result.stdout or "").splitlines() if line.strip()]
    if result.returncode != 0 or len(lines) != 1:
        return None
    return lines[0].strip()


def _uv_timeout(uv: str, args: list[str]) -> Blocked:
    """A uv query that did not answer: the machine is busy or uv is stuck, not the slot broken.

    ``run_caller_owned`` has already stopped the query; nothing is rebuilt or selected on it.
    """
    return Blocked(
        f"`{subprocess.list2cmdline([uv, *args])}` did not answer within {UV_QUERY_TIMEOUT_S:g}s, so "
        "whether the installed tool is runnable is unknown; nothing was changed. Rerun agent-machines "
        "restore when uv responds"
    )


def _on_path(name: str) -> str | None:
    """``name`` from the PATH entries only, in PATH order, with PATHEXT on Windows; else ``None``.

    Never the working directory: relative and drive-relative entries are skipped and each
    candidate is a full path (``shutil.which`` with a bare name searches the working directory
    first on Windows under Python 3.11). Forward-slash entries (``C:/tools``, ``//server/share``)
    are absolute on Windows. The cmd and sh launchers resolve uv by the same rule.
    """
    windows = _windows()
    exts = [""]
    if windows:
        exts = [ext for ext in (os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD").split(";") if ext]
    for entry in os.get_exec_path():
        directory = Path(entry) if entry else None
        if directory is None or not directory.is_absolute():
            continue
        for ext in exts:
            candidate = directory / (name + ext)
            if candidate.is_file() and (windows or os.access(candidate, os.X_OK)):
                return str(candidate)
    return None


def _find_managed(uv: str, request: str) -> Path | None:
    """The prepared uv-managed interpreter the launchers find for ``request`` (never a download)."""
    found = _uv_query(uv, [*FIND_ARGS, request])
    if not found or not Path(found).is_absolute() or not Path(found).is_file():
        return None
    return Path(found)


def _managed_dir(uv: str) -> Path | None:
    """uv's managed-Python directory (``uv python dir``, honoring ``UV_PYTHON_INSTALL_DIR``)."""
    found = _uv_query(uv, ["python", "dir"])
    return Path(found) if found and Path(found).is_absolute() else None


def _canonical(path: Path) -> str:
    return os.path.normcase(os.path.realpath(path))


def _slot_python(slot: Path) -> Path:
    return slot / ("Scripts" if _windows() else "bin") / ("python.exe" if _windows() else "python")


def _slot_home(slot: Path) -> Path | None:
    try:
        lines = (slot / "pyvenv.cfg").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError, ValueError):
        return None
    for line in lines:
        key, separator, value = line.partition("=")
        if separator and key.strip().lower() == "home" and value.strip():
            return Path(value.strip())
    return None


def _slot_admitted(slot: Path, uv: str) -> bool:
    """Whether a slot rests on a prepared uv-managed Python and its interpreter is admitted.

    Its base (``pyvenv.cfg`` ``home``) must exist under uv's managed directory, and the slot's own
    interpreter must pass the shared prepared-only resolver, which is the check the launcher runs
    on every start. A slot that fails is rebuilt (never selected), so what a launch reports as
    broken is what reconcile repairs.
    """
    home = _slot_home(slot)
    managed = _managed_dir(uv)
    python = _slot_python(slot)
    if home is None or managed is None or not home.is_dir() or not python.is_file():
        return False
    base, root = _canonical(home), _canonical(managed)
    try:
        if os.path.commonpath([base, root]) != root:
            return False
    except ValueError:  # another drive
        return False
    try:
        _resolve_runtime_python(str(python), uv=uv)
    except subprocess.TimeoutExpired as exc:  # unknown, not broken: never rebuild on a stuck uv
        raise _uv_timeout(uv, ["python", "find", str(python)]) from exc
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return False
    return True
