"""Footprint acquisition, setup, and headless runner helpers for ``footprint migrate``."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from . import footprint_migration_lifecycle as lifecycle
from . import footprint_migration_preflight as preflight_mod
from . import footprint_migration_processes as processes
from . import footprint_migration_services as services
from . import footprint_migration_state as states

# Preparation accepts at most two hours; activation and setup share the rest.
STAGE_DEADLINE_S = 7000.0
SERVICE_TIMEOUT_S = 300.0
_TIMED_OUT, _UNLAUNCHABLE = 124, 127

Runner = Callable[[Sequence[str], Mapping[str, str], float, Path], int]
Retire = Callable[[Path], dict[str, Any]]
Monitor = Callable[[Sequence[Path], Sequence[processes.ProcessInfo], float], list[dict[str, Any]]]


class StepFailed(RuntimeError):
    """A step that kept going past failures: every failure, and what it did do."""

    def __init__(self, failures: list[str], partial: dict[str, Any]) -> None:
        super().__init__("; ".join(failures))
        self.failures = failures
        self.partial = partial


def _failure(error: BaseException) -> str:
    return f"{type(error).__name__}: {error}"


@dataclass(frozen=True)
class AppPlan:
    """One application a footprint stages, with the global commands it publishes."""

    name: str
    version: str
    commands: tuple[str, ...]


class Footprints(Protocol):
    """Footprint production and application setup."""

    def preflight(self, home: Path, prepared: bool) -> list[dict[str, Any]]:
        """Refusals for missing tools; must not change anything."""

    def produce(
        self, home: Path, output: Path, deadline: float, *,
        running_apps: Sequence[str] = (),
    ) -> Path:
        """Prepare a complete footprint under ``output`` and return its directory."""

    def plan(self, footprint: Path, apps_root: Path, selected: tuple[str, ...]) -> list[AppPlan]:
        """The ordered applications for ``selected`` (all when empty), with dependencies."""

    def install(
        self, footprint: Path, apps_root: Path, names: tuple[str, ...], *, stage: bool,
        deadline: float, log: Path | None = None,
    ) -> None:
        """Stage, or stage and activate, exactly the named applications.

        Setup output goes to ``log`` (when given), never this process's stdout.
        """


class RealFootprints:
    """Acquisition, preparation and setup through the Manager's own entry points."""

    def __init__(self, repo: str | None = None, ref: str | None = None) -> None:
        self.repo = repo
        self.ref = ref

    def preflight(self, home: Path, prepared: bool) -> list[dict[str, Any]]:
        from . import promoted_footprint

        refusals: list[dict[str, Any]] = []
        if shutil.which("pwsh" if os.name == "nt" else "sh") is None:
            refusals.append({"step": "switch", "reason": "setup-shell-unavailable"})
        if prepared:
            return refusals
        override_kind: str | None = None
        try:
            override = promoted_footprint.resolve_promoted_footprint_override(
                root=home / ".copilot-extensions",
            )
            if override is not None:
                override_kind = str(override[1]["kind"])
        except promoted_footprint.PromotedFootprintError as error:
            refusals.append({
                "step": "stage", "reason": "stage-promoted-footprint-override-invalid",
                "detail": str(error),
            })
            override_kind = "invalid"
        if override_kind not in {"local-promotion", "invalid"} and shutil.which("git") is None:
            refusals.append({"step": "stage", "reason": "stage-git-unavailable"})
        tool: Path | None = None
        try:
            from .runtime_source_prepare import preparer

            tool = preparer()
        except Exception as error:  # noqa: BLE001 - any failure means no producer
            refusals.append({"step": "stage", "reason": "stage-preparer-unavailable", "detail": str(error)})
        if tool is not None and override_kind not in {"local-promotion", "invalid"}:
            refusals += preflight_mod.producer_preflight_refusals(tool)
        return refusals

    def produce(
        self, home: Path, output: Path, deadline: float, *,
        running_apps: Sequence[str] = (),
    ) -> Path:
        from . import promoted_footprint, source_config, update_auth
        from .runtime_application_update import _acquisition_root, _selection
        from .runtime_source import acquire
        from .runtime_source_config import RuntimeSource
        from .runtime_source_prepare import (
            prepare_footprint, prepare_local_footprint, preparer,
            resolve_leased_promoted_override,
        )

        from . import footprint_migration_receivers as _receivers

        output.parent.mkdir(parents=True, exist_ok=True)
        apps = _receivers.footprint_applications(home)
        extras = lifecycle.footprint_extras(home, apps, running_apps=running_apps) or None
        tool = preparer()
        with resolve_leased_promoted_override(
            tool, root=home / ".copilot-extensions", deadline=deadline,
        ) as leased_override:
            if leased_override is not None and leased_override[1]["kind"] == "local-promotion":
                _folder, metadata, leased_target = leased_override
                commit = metadata["manifest"]["source_commit"]
                if extras:
                    return prepare_local_footprint(
                        tool, leased_target, output, commit=commit, deadline=deadline,
                        applications=apps, extras=extras,
                    )
                return prepare_local_footprint(
                    tool, leased_target, output, commit=commit, deadline=deadline, applications=apps,
                )
            if leased_override is not None:
                folder, metadata, _target = leased_override
                selection = RuntimeSource("exact", repo=str(folder), ref=metadata["commit"])
            else:
                manager = home / ".worktree-manager"
                repo = self.repo or source_config.resolved_repo(manager)
                selection = _selection(
                    source_config.absolute_local_source(repo), self.ref or source_config.resolved_ref(manager),
                )
            environment = update_auth.environment(selection.repo, cwd=output.parent)
            with _acquisition_root(output.parent, disposable=True) as root, acquire(
                selection, root=root, environment=environment, deadline=deadline, compact=True,
            ) as resolved:
                promoted_footprint.validate_promoted_commit(
                    resolved.checkout, resolved.commit, deadline=deadline,
                )
                if (
                    leased_override is None
                    and os.environ.get(promoted_footprint.OVERRIDE_DISABLE_ENV) != "1"
                ):
                    from . import main_marketplace

                    main_marketplace.sync_main_marketplace(
                        resolved, suite_root=home / ".copilot-extensions", deadline=deadline,
                    )
                return prepare_footprint(
                    tool, resolved, output, deadline=deadline, environment=environment,
                    applications=apps, extras=extras,
                )

    def plan(self, footprint: Path, apps_root: Path, selected: tuple[str, ...]) -> list[AppPlan]:
        from . import application_footprints

        return [
            AppPlan(app.name, app.version, tuple(json.loads(app.declaration).get("commands", ())))
            for app in application_footprints.plan(footprint, apps_root, selected=selected)
        ]

    def install(
        self, footprint: Path, apps_root: Path, names: tuple[str, ...], *, stage: bool,
        deadline: float, log: Path | None = None,
    ) -> None:
        from . import application_footprints

        if not names:
            return  # an empty selection plans every application, SSH carriers included
        applications = application_footprints.plan(footprint, apps_root, selected=names)
        # Setup inherits this environment; a root pinned by the hosting session
        # would route the incoming applications back to the outgoing footprint.
        saved = dict(os.environ)
        os.environ.clear()
        os.environ.update(services.scrubbed_environment(saved))
        # Each deferral reaches only its own application's activation setup.
        activation = None if stage else lifecycle.ACTIVATION_DEFERRALS
        try:
            with _output_to(log):
                application_footprints.install(
                    applications, stage=stage, deadline=deadline, activation=activation,
                )
        finally:
            os.environ.clear()
            os.environ.update(saved)


@contextlib.contextmanager
def _output_to(log: Path | None) -> Iterator[None]:
    """Route printed setup records and output into ``log``: stdout carries one result."""
    if log is None:
        yield
        return
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8", errors="replace", newline="\n") as stream, \
            contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
        yield


def refresh_promoted_overlays(
    home: Path,
    side: str,
    log: Path,
    *,
    timeout: float = SERVICE_TIMEOUT_S,
) -> dict[str, Any]:
    """Run ``agent-worktrees refresh-promoted-overlays --json`` on ``side`` after migration."""
    launcher, pin_root = services.side_launcher(home, "agent-worktrees", side)
    if launcher is None or not launcher.is_file():
        return {"status": "skipped", "reason": "launcher-missing", "side": side}
    env = services.side_environment(
        services.scrubbed_environment(), home, "agent-worktrees", side, pin_root=pin_root,
    )
    code = run_logged(
        services.launcher_argv(launcher, ("refresh-promoted-overlays", "--json")),
        env,
        timeout,
        log,
    )
    return {
        "status": "ok" if code == 0 else "partial",
        "exit_code": code,
        "side": side,
    }


def run_logged(
    argv: Sequence[str], env: Mapping[str, str], timeout: float, log: Path, *,
    may_detach: bool = False,
) -> int:
    """Run one lifecycle verb headless, appending its output and exit code to ``log``."""
    from agent_procutil.owned_process import OwnedCleanupError, run_installation_owned

    from . import footprint_migration_command

    log.parent.mkdir(parents=True, exist_ok=True)
    def log_line(line: str) -> None:
        with log.open("ab") as stream:
            stream.write((line + "\n").encode("utf-8", errors="replace"))

    log_line(f"$ {' '.join(argv)}")
    captured = None
    if not may_detach:
        descriptor, name = tempfile.mkstemp(prefix=".lifecycle-output-", dir=log.parent)
        os.close(descriptor)
        captured = Path(name)
    settled = True
    try:
        completed = run_installation_owned(
            [sys.executable, "-I", "-S", "-B", footprint_migration_command.__file__,
             "retain" if captured is not None else "append", str(captured or log), *argv],
            env=dict(env), timeout=timeout, max_stdout_bytes=65536, max_stderr_bytes=65536,
        )
        result = completed.returncode
        if result == 0 and os.name == "posix":
            # Child output goes only to the journal; stdout here belongs to the wrapper.
            prefix, _, frame = (completed.stdout or "").strip().partition(":")
            if prefix == "lifecycle-signal" and frame.isascii() and frame.isdecimal() and len(frame) <= 3 and 0 < int(frame) < 256:
                result = -int(frame)
        notice = f"-> exit {result}"
    except subprocess.TimeoutExpired:
        result, notice = _TIMED_OUT, f"-> timeout ({timeout}s); owned command settled, exit {_TIMED_OUT}"
    except OwnedCleanupError as error:
        try:
            error.retry_cleanup(deadline=time.monotonic() + 2.0)
        except Exception as retry:
            settled = False
            with contextlib.suppress(OSError):
                log_line(f"-> owned command settlement unconfirmed; retained output: {(captured or log).name}")
            raise error from retry
        result, notice = _UNLAUNCHABLE, "-> owned command settled on cleanup retry; command result unavailable"
    except OSError as error:
        result, notice = _UNLAUNCHABLE, f"{type(error).__name__}: {error}\n-> exit {_UNLAUNCHABLE}"
    finally:
        if settled and captured is not None:
            try:
                with captured.open("rb") as source, log.open("ab") as target:
                    data = source.read(footprint_migration_command.OUTPUT_BYTES + 1)
                    target.write(data[:footprint_migration_command.OUTPUT_BYTES])
                    if len(data) > footprint_migration_command.OUTPUT_BYTES:
                        target.write(b"\n-> lifecycle output truncated\n")
            finally:
                with contextlib.suppress(OSError):
                    captured.unlink()
    log_line(notice)
    return result


def retire_other(root: Path) -> dict[str, Any]:
    """Retire the Manager daemon of the footprint other than ``root``'s."""
    from .mux_footprint_handoff import retire_outgoing

    return retire_outgoing(root)


def installed_apps(home: Path) -> list[str]:
    """Legacy applications with a selected version, never the SSH carriers."""
    return [
        app for app in states.APPLICATIONS
        if app not in states.SSH_CARRIERS and app not in states.SHARED_ROOTS
        and (home / f".{app}" / "current-version").is_file()
    ]


def footprint_applications(home: Path) -> tuple[str, ...]:
    """The applications a produced footprint must publish for this profile.

    The Manager and every installed legacy application. A companion sharing its host's
    root declares the host's root environment, which one footprint cannot plan twice,
    so the host alone carries that root's state.
    """
    return tuple(dict.fromkeys(["worktree-manager", *installed_apps(home)]))
