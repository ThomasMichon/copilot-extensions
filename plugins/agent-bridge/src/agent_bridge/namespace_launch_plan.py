"""Replay a provider runtime gate's final launch for periodic namespace reads.

Every roster sweep reads each CLI provider's ``namespace-list``. Through a
payload binstub, each read re-ran the provider's runtime gate: installation
context status and validation, runtime-slot selection and uv admission, about
150 short shell/awk/Python processes, before exec'ing the same Python runtime
with the same arguments. Those admission steps consumed most of each read's
I/O and process launches although their inputs rarely change.

A gate that declares ``# Launch-plan contract: v1`` prints that final launch
(argv, cwd and environment) plus the installation-context checks it ran when
asked through ``COPILOT_EXTENSIONS_LAUNCH_PLAN=v1``. The bridge replays the
launch only after two consecutive gate passes reported the same plan while a
fingerprint of every admission input stayed unchanged: those check results
re-evaluated in process with the provider's own installation-context module,
the payload's gate files, the runtime-slot markers, the selected interpreter,
uv and the bridge's environment. Any difference, error or unreadable input
sends the read back through the gate. Replayed reads skip only the gate's own
boot-trace records. Windows and non-payload commands always use the gate, as
do reads while ``BASH_ENV`` is set (every gate run sources that script),
without ``HOME`` (the checks' default durable home) or from inside the payload
(the binstub then picks a working directory by which fallbacks exist).
Eligibility checks and planning work run in one owned worker bounded by the
read deadline; ``accepts()`` itself touches no files. Reads the planner
declines then run with the caller's unchanged execution timeout.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from types import ModuleType
from typing import Any, Protocol, TypeGuard, TypeVar

from agent_procutil import no_window_flags

log = logging.getLogger("agent-bridge")

PLAN_CONTRACT = "copilot-extensions.launch-plan/v1"
PLAN_REQUEST = "COPILOT_EXTENSIONS_LAUNCH_PLAN"
GATE_MARKER = b"# Launch-plan contract: v1"
# Gates source this copy, beside the payload in a source checkout, when
# their own scripts/native_capture.sh is absent.
_FALLBACK_CAPTURE = "../../libs/agent-procutil/src/agent_procutil/native_capture.sh"

_T = TypeVar("_T")

_STATUS_FLAGS = {
    "--payload-root": "payload_root",
    "--plugin-id": "plugin_id",
    "--legacy-root": "legacy_root",
    "--context": "context",
    "--durable-home": "durable_home",
}
_VALIDATE_FLAGS = {
    "--context": "context",
    "--durable-home": "durable_home",
    "--expected-plugin-id": "expected_plugin_id",
    "--expected-payload-root": "expected_payload_root",
}


class ObservedRun(Protocol):
    def __call__(
        self,
        cmd: list[str],
        *,
        timeout: float,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
    ) -> Awaitable[subprocess.CompletedProcess[str]]: ...


@dataclass(frozen=True)
class LaunchPlan:
    runtime_root: str
    checks: tuple[tuple[str, ...], ...]
    argv: tuple[str, ...]
    cwd: str
    environment: tuple[tuple[str, str], ...]


def _strings(value: object) -> TypeGuard[list[str]]:
    return isinstance(value, list) and bool(value) and all(isinstance(item, str) for item in value)


def parse_launch_plan(stdout: str) -> LaunchPlan | None:
    """Return the plan a contract gate printed, or ``None`` for any other output."""
    try:
        data = json.loads(stdout)
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("contract") != PLAN_CONTRACT:
        return None
    root, checks, argv = data.get("runtimeRoot"), data.get("checks"), data.get("argv")
    cwd, environment = data.get("cwd"), data.get("environment")
    if not (
        isinstance(root, str) and os.path.isabs(root)
        and isinstance(cwd, str) and os.path.isabs(cwd)
        and _strings(argv) and os.path.isabs(argv[0])
        and isinstance(checks, list) and checks and all(_strings(check) for check in checks)
        and isinstance(environment, dict)
        and all(isinstance(k, str) and isinstance(v, str) for k, v in environment.items())
    ):
        return None
    return LaunchPlan(
        root,
        tuple(tuple(check) for check in checks),
        tuple(argv),
        cwd,
        tuple(sorted(environment.items())),
    )


def _parse_check(check: Sequence[str]) -> tuple[str, dict[str, str]] | None:
    flags = {"status": _STATUS_FLAGS, "validate": _VALIDATE_FLAGS}.get(check[0])
    options = check[1:]
    if flags is None or len(options) % 2:
        return None
    values: dict[str, str] = {}
    for flag, value in zip(options[::2], options[1::2], strict=True):
        key = flags.get(flag)
        if key is None or key in values:
            return None
        values[key] = value
    if check[0] == "status":
        if "legacy_root" not in values:
            return None
        # The shell defaults this to $HOME; the module would use the account profile.
        values.setdefault("durable_home", f"{os.environ['HOME']}/.copilot-extensions")
    if check[0] == "validate" and not {"context", "durable_home"} <= values.keys():
        return None
    return check[0], values


def _stat(path: str | Path | None, *, follow: bool = True) -> tuple[int, ...] | None:
    if path is None:
        return None
    try:
        return _signature(os.stat(path, follow_symlinks=follow))
    except OSError:
        return None


def _listing(directory: Path) -> tuple[Any, ...] | None:
    """Return the entries' lstat signatures, or ``None`` when the directory is absent.

    Symlinked entries also carry their target's signature, because the gate's
    file tests follow links. Any other failure raises: a directory that can be
    searched but not listed would otherwise hide gate edits behind a constant
    signature, so the fingerprint must become unavailable instead.
    """
    try:
        entries = os.scandir(directory)
    except (FileNotFoundError, NotADirectoryError):
        return None
    with entries:
        return tuple(sorted(_entry(entry.name, entry.path) for entry in entries))


def _entry(name: str, path: str) -> tuple[Any, ...]:
    own = os.stat(path, follow_symlinks=False)
    target = _stat(path) if stat.S_ISLNK(own.st_mode) else None
    return name, _signature(own), target


def _signature(value: os.stat_result) -> tuple[int, ...]:
    return (value.st_dev, value.st_ino, value.st_mode, value.st_size, value.st_mtime_ns)


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None


def _within_payload(payload: Path) -> bool:
    """Whether the binstub would move this caller out of its payload first.

    That move depends on which fallback directories exist, which the
    fingerprint does not cover, so such callers keep reading through the gate.
    """
    try:
        locations = {os.getcwd(), os.environ.get("PWD") or ""}
    except OSError:
        return True
    roots = {str(payload), os.path.realpath(payload)}
    return any(
        location and f"{location.rstrip('/')}/".startswith(f"{root.rstrip('/')}/")
        for location in locations
        for root in roots
    )


class NamespaceLaunchPlanner:
    """Per-provider launch-plan cache for ``namespace-list`` reads."""

    def __init__(self) -> None:
        self._command: tuple[str, ...] | None = None
        self._payload: Path | None = None
        self._plan: LaunchPlan | None = None
        self._fingerprint: str | None = None
        self._replayable = False
        self._module_lock = threading.Lock()
        self._module: tuple[tuple[Any, ...] | None, ModuleType] | None = None
        self._worker: asyncio.Future[Any] | None = None

    def accepts(self, command: Sequence[str], arguments: Sequence[str]) -> bool:
        """Whether this read is shaped like a payload binstub list read.

        Only arguments, environment and path shape are checked here, on the
        caller's event loop; ``run()`` checks the payload within the deadline.
        """
        if os.name != "posix" or list(arguments) != ["namespace-list"] or len(command) != 1:
            return False
        if os.environ.get("BASH_ENV"):
            # Every gate run sources this script; its contents are not fingerprinted.
            return False
        if not os.environ.get("HOME"):
            # The gate's checks default to $HOME; without it shell and module disagree.
            return False
        if tuple(command) != self._command:
            self._command = tuple(command)
            self._reset()
            shim = Path(command[0])
            binstub = shim.is_absolute() and shim.parent.name == "bin"
            self._payload = shim.parent.parent if binstub else None
        return self._payload is not None

    def _reset(self) -> None:
        self._plan, self._fingerprint, self._replayable = None, None, False

    async def run(
        self, cmd: list[str], observed_run: ObservedRun, *, timeout: float,
    ) -> subprocess.CompletedProcess[str]:
        deadline = time.monotonic() + timeout
        worker = self._worker
        if worker is not None and not worker.done():
            # Planning work that outlived an earlier read stays owned; read
            # through the gate instead of stacking another worker behind it.
            return await observed_run(cmd, timeout=timeout)
        plan, recorded, replayable = self._plan, self._fingerprint, self._replayable

        async def bounded(call: Callable[[], _T]) -> _T:
            return await self._bounded(call, cmd, timeout, deadline)

        eligible, before = await bounded(partial(self._prepare, plan))
        if not eligible:
            # Reads the planner declines keep the caller's execution timeout,
            # as they had without it; a stalled check times out instead.
            return await observed_run(cmd, timeout=timeout)
        if replayable and plan is not None and before is not None and before == recorded:
            return await self._launch(plan, cmd, observed_run, deadline)
        planned = await bounded(partial(self._request_plan, cmd, deadline))
        if planned is None:
            self._reset()
            return await observed_run(cmd, timeout=timeout)
        fresh = parse_launch_plan(planned.stdout) if planned.returncode == 0 else None
        if fresh is None:
            self._reset()
            return planned
        after = await bounded(partial(self._fingerprint_for, fresh))
        self._replayable = before is not None and before == after and plan == fresh
        self._plan, self._fingerprint = fresh, after
        return await self._launch(fresh, cmd, observed_run, deadline)

    async def _bounded(
        self, call: Callable[[], _T], cmd: list[str], timeout: float, deadline: float,
    ) -> _T:
        """Run ``call`` in one owned worker thread, bounded by the read deadline.

        Eligibility checks, fingerprints and plan requests read payload files
        that can stall; a worker that outlives the deadline stays owned until
        it finishes.
        """
        worker: asyncio.Future[_T] = asyncio.ensure_future(asyncio.to_thread(call))
        self._worker = worker
        try:
            return await asyncio.wait_for(
                asyncio.shield(worker), max(0.0, deadline - time.monotonic()),
            )
        except (TimeoutError, asyncio.TimeoutError):
            log.debug("Namespace launch planning outlived the read deadline")
            raise subprocess.TimeoutExpired(cmd, timeout) from None

    async def _launch(
        self, plan: LaunchPlan, cmd: list[str], observed_run: ObservedRun, deadline: float,
    ) -> subprocess.CompletedProcess[str]:
        try:
            return await observed_run(
                list(plan.argv),
                timeout=max(0.0, deadline - time.monotonic()),
                env=dict(plan.environment),
                cwd=plan.cwd,
            )
        except OSError:
            log.debug("Namespace launch plan could not start; using the gate", exc_info=True)
            self._reset()
        return await observed_run(cmd, timeout=max(0.0, deadline - time.monotonic()))

    def _request_plan(
        self, cmd: list[str], deadline: float,
    ) -> subprocess.CompletedProcess[str] | None:
        payload = self._payload
        try:
            gate = None if payload is None else payload / "scripts/runtime-gate.sh"
            if gate is None or GATE_MARKER not in gate.read_bytes():
                return None
        except OSError:
            return None
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=max(0.0, deadline - time.monotonic()),
            env={**os.environ, PLAN_REQUEST: "v1"},
            creationflags=no_window_flags(),
        )

    def _prepare(self, plan: LaunchPlan | None) -> tuple[bool, str | None]:
        """Whether the payload offers plans to this caller, and ``plan``'s fingerprint."""
        payload = self._payload
        try:
            if payload is None or not (payload / "plugin.json").is_file():
                return False, None
        except OSError:
            return False, None
        if _within_payload(payload):
            return False, None
        return True, None if plan is None else self._fingerprint_for(plan)

    def _fingerprint_for(self, plan: LaunchPlan) -> str | None:
        try:
            return self._compute_fingerprint(plan)
        except Exception:
            log.debug("Namespace launch plan fingerprint unavailable", exc_info=True)
            return None

    def _compute_fingerprint(self, plan: LaunchPlan) -> str | None:
        payload, command = self._payload, self._command
        if payload is None or command is None:
            return None
        digest = hashlib.sha256()

        def add(*parts: object) -> None:
            digest.update(repr(parts).encode("utf-8", "surrogateescape"))

        add(sorted(os.environ.items()), os.getcwd(), plan)
        add(_stat(command[0]), _stat(command[0], follow=False), _stat(payload / "plugin.json"))
        scripts = payload / "scripts"
        for directory in (
            payload / "bin",
            scripts,
            scripts / "installation-context",
            scripts / "_bootstrap_python",
        ):
            add(str(directory), _stat(directory, follow=False), _listing(directory))
        # The binstub hands the gate its physical payload root, not ``payload``.
        gate_root = Path(os.path.realpath(Path(command[0]).parent)).parent
        add(_stat(gate_root / _FALLBACK_CAPTURE))
        module = self._context_module(scripts / "installation-context")
        legacy_roots: list[Path] = []
        for check in plan.checks:
            parsed = _parse_check(check)
            if parsed is None:
                return None
            if parsed[0] == "status" and "legacy_root" in parsed[1]:
                legacy_roots.append(Path(parsed[1]["legacy_root"]))
            outcome = _evaluate_check(module, *parsed)
            if outcome is None:
                return None
            add(check, outcome)
        root = Path(plan.runtime_root)
        # resolve-runtime.{ps1,sh} can redirect legacy ~/.<app> roots to
        # ~/.copilot-extensions/apps/<app> when install-footprint == "new" and
        # the candidate app's current-version exists; include both inputs.
        profile_text = os.environ.get("HOME") or os.environ.get("USERPROFILE") or ""
        if profile_text:
            profile = Path(os.path.normpath(profile_text))
            suite = profile / ".copilot-extensions"
            selector = suite / "install-footprint"
            add(str(selector), _stat(selector, follow=False), _read(selector))
            apps_dir = suite / "apps"
            seen_candidates: set[Path] = set()
            for candidate_root in (root, *legacy_roots):
                normalized = Path(os.path.normpath(str(candidate_root)))
                leaf = normalized.name
                if normalized.parent == profile and leaf.startswith(".") and len(leaf) > 1:
                    app_root = apps_dir / leaf[1:]
                    if app_root not in seen_candidates:
                        seen_candidates.add(app_root)
                        marker = app_root / "current-version"
                        add(str(marker), _stat(marker, follow=False), _read(marker))
        version = (_read(root / "current-version") or "").strip()
        slot = root / "versions" / version
        interpreter = Path(plan.argv[0])
        if not version or "/" in version or slot not in interpreter.parents:
            return None
        add(version, _read(root / "last-known-good"), _stat(root / "versions"))
        add(_read(slot / ".install-complete.json"), _stat(slot / ".install-complete.json"))
        add(
            _stat(slot / ".venv", follow=False),
            _stat(slot / "pyvenv.cfg"),
            _stat(slot / ".venv/pyvenv.cfg"),
        )
        # The gate takes the first executable of these, so a candidate ahead of
        # the cached interpreter becoming executable must change the plan.
        for environment in (slot / ".venv", slot):
            for name in ("bin/python", "Scripts/python.exe"):
                candidate = environment / name
                add(
                    str(candidate),
                    _stat(candidate, follow=False),
                    _stat(candidate),
                    os.access(candidate, os.X_OK),
                )
        real = os.path.realpath(interpreter)
        add(_stat(interpreter, follow=False), real, _stat(real))
        uv = shutil.which("uv", path=dict(plan.environment).get("PATH", os.defpath))
        add(uv, _stat(uv))
        return digest.hexdigest()

    def _context_module(self, directory: Path) -> ModuleType:
        signature = _listing(directory)
        with self._module_lock:
            if self._module is not None and self._module[0] == signature and signature is not None:
                return self._module[1]
            name = f"_agent_bridge_launch_plan_ic_{id(self)}"
            path = directory / "installation_context.py"
            # Compiled in memory: an import loader would cache bytecode inside the
            # provider's payload snapshot, changing the hash its receipts validate.
            code = compile(path.read_bytes(), str(path), "exec", dont_inherit=True)
            module = ModuleType(name)
            module.__file__ = str(path)
            sys.modules[name] = module
            try:
                exec(code, module.__dict__)  # noqa: S102 - the provider's own helper module.
            except BaseException:
                sys.modules.pop(name, None)
                raise
            self._module = (signature, module)
            return module


def _evaluate_check(module: ModuleType, action: str, values: dict[str, str]) -> str | None:
    """Re-evaluate one gate check read-only; errors make the plan non-replayable."""
    try:
        if action == "status":
            result = module.resolve_installation_mode(**values)
        else:
            arguments = dict(values)
            context, durable_home = arguments.pop("context"), arguments.pop("durable_home")
            result = module.validate_context_receipt(context, durable_home, **arguments)
    except Exception:
        log.debug("Namespace launch plan check %s unavailable", action, exc_info=True)
        return None
    return json.dumps(result, sort_keys=True, default=str)

