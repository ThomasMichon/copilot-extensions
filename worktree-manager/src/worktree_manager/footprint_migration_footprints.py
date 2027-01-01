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

                    try:
                        main_marketplace.sync_main_marketplace(
                            resolved, suite_root=home / ".copilot-extensions", deadline=deadline,
                        )
                    except main_marketplace.MirrorSyncDeferredError as exc:
                        print(f"[footprint-migration] warning: main-marketplace mirror sync deferred: {exc}", file=sys.stderr)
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


def _parse_overlay_refresh_json(log: Path, offset: int) -> dict[str, Any] | None:
    """Extract the JSON report emitted by ``refresh-promoted-overlays --json`` from ``log``."""
    try:
        with log.open("rb") as stream:
            stream.seek(max(0, offset))
            chunk = stream.read(1 << 20).decode("utf-8", errors="replace")
    except OSError:
        return None
    for line in reversed(chunk.splitlines()):
        text = line.strip()
        if not text.startswith("{"):
            continue
        try:
            parsed = json.loads(text)
        except ValueError:
            continue
        if isinstance(parsed, dict) and ("user_global_marketplace" in parsed or "override_active" in parsed):
            return parsed
    return None


def format_user_marketplace_deferral_note(user_mp: Any) -> str | None:
    """Format an actionable migration note when user-global marketplace refresh was deferred."""
    if not isinstance(user_mp, dict):
        return None
    action = user_mp.get("action")
    if action == "skipped_incompatible_installed_plugins":
        names = ", ".join(str(p) for p in user_mp.get("incompatible_plugins") or ())
        is_mirror = user_mp.get("incompatible_source") == "mirror"
        src_label = "incompatible mirror plugins" if is_mirror else "incompatible cached plugins"
        default_rem = (
            "refresh main-marketplace from a compatible promoted release (e.g. 'worktree-manager update') "
            "and run 'agent-worktrees refresh-promoted-overlays --include-user-settings'"
            if is_mirror
            else "update incompatible cached plugins and run 'agent-worktrees refresh-promoted-overlays --include-user-settings --json'"
        )
        remediation = str(user_mp.get("remediation") or default_rem)
        detail = f" ({src_label}: {names})" if names else ""
        return f"user-global marketplace refresh deferred{detail}; {remediation}"
    if action == "skipped_mismatched_mirror_repo":
        remediation = str(
            user_mp.get("remediation")
            or "sync main-marketplace from this profile's upstream and run 'agent-worktrees refresh-promoted-overlays --include-user-settings'"
        )
        return f"user-global marketplace refresh deferred (mirror repository mismatch); {remediation}"
    if action == "deferred_timeout_budget_exhausted":
        remediation = str(
            user_mp.get("remediation")
            or "run 'agent-worktrees refresh-promoted-overlays --no-anchors --no-worktrees --no-trust --include-user-settings --json'"
        )
        return f"user-global marketplace refresh deferred (post-migration refresh timeout budget exhausted); {remediation}"
    return None


def refresh_promoted_overlays(
    home: Path,
    side: str,
    log: Path,
    *,
    timeout: float = SERVICE_TIMEOUT_S,
) -> dict[str, Any]:
    """Run ``agent-worktrees refresh-promoted-overlays --json`` on ``side`` after migration."""
    from ._promoted_user_settings_rollback import (
        UserSettingsRollbackError,
        resolve_pinned_launcher_with_capability,
        rollback_user_global_marketplace_serialized,
        user_ledger_path,
    )

    launcher, pin_root = services.side_launcher(home, "agent-worktrees", side)
    report: dict[str, Any]
    if launcher is None or not launcher.is_file():
        report = {"status": "skipped", "reason": "launcher-missing", "side": side}
    else:
        env = services.side_environment(
            services.scrubbed_environment(), home, "agent-worktrees", side, pin_root=pin_root,
        )
        args = ["refresh-promoted-overlays", "--json"]
        exec_launcher = launcher
        user_settings_opted_in = False
        if side == "new":
            exec_launcher, supports_user = resolve_pinned_launcher_with_capability(
                launcher, home=home, side=side, env=env,
            )
            user_settings_opted_in = supports_user
        deadline = time.monotonic() + max(0.0, timeout)
        try:
            code = run_logged(
                services.launcher_argv(exec_launcher, args),
                env,
                max(0.0, deadline - time.monotonic()),
                log,
            )
            report = {
                "status": "ok" if code == 0 else "partial",
                "exit_code": code,
                "side": side,
            }
            if side == "new" and user_settings_opted_in:
                # Run user-global reconciliation in its own profile-only call so large
                # checkout sweeps cannot push the user outcome past the 1 MiB log cap,
                # sharing one monotonic deadline across both calls.
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    report["user_global_marketplace"] = {
                        "action": "deferred_timeout_budget_exhausted",
                        "changed": False,
                        "remediation": (
                            "run 'agent-worktrees refresh-promoted-overlays --no-anchors "
                            "--no-worktrees --no-trust --include-user-settings --json'"
                        ),
                    }
                    if report["status"] == "ok":
                        report["status"] = "deferred"
                    report.setdefault("reason", "user-settings-refresh-budget-exhausted")
                else:
                    user_args = [
                        "refresh-promoted-overlays", "--no-anchors", "--no-worktrees",
                        "--no-trust", "--include-user-settings", "--json",
                    ]
                    user_log_offset = log.stat().st_size if log.is_file() else 0
                    user_code = run_logged(
                        services.launcher_argv(exec_launcher, user_args),
                        env,
                        remaining,
                        log,
                    )
                    if user_code != 0:
                        report["status"] = "partial"
                        report["user_exit_code"] = user_code
                    parsed_out = _parse_overlay_refresh_json(log, user_log_offset)
                    user_mp = (
                        parsed_out.get("user_global_marketplace")
                        if isinstance(parsed_out, dict)
                        else None
                    )
                    if isinstance(user_mp, dict):
                        report["user_global_marketplace"] = user_mp
                        if code == 0 and user_code == 0 and user_mp.get("action") in {
                            "skipped_incompatible_installed_plugins",
                            "skipped_mismatched_mirror_repo",
                        }:
                            report["status"] = "deferred"
                    elif user_code == 0:
                        if isinstance(parsed_out, dict) and env.get("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE") == "1":
                            report["user_global_marketplace"] = {
                                "action": "skipped_disabled",
                                "changed": False,
                            }
                        else:
                            report["status"] = "partial"
                            report["reason"] = "unreadable-user-settings-report"
        except OSError as exc:
            report = {"status": "partial", "error": str(exc), "side": side}

    # A retained pre-change legacy slot predates promoted-user-marketplace.json,
    # so restore any remaining user-global marketplace records directly on rollback.
    if side == "legacy" and os.path.lexists(user_ledger_path(home / ".copilot-extensions")):
        try:
            user_rollback = rollback_user_global_marketplace_serialized(home)
        except (UserSettingsRollbackError, OSError) as exc:
            user_rollback = {"status": "error", "results": [], "errors": [{"error": str(exc)}]}
        report["user_global_rollback"] = user_rollback
        if user_rollback.get("status") not in {"ok", "unchanged"}:
            report["status"] = "partial"
        with contextlib.suppress(OSError):
            log.parent.mkdir(parents=True, exist_ok=True)
            with log.open("ab") as stream:
                stream.write(
                    f"-> user-global rollback: {json.dumps(user_rollback, sort_keys=True)}\n".encode(
                        "utf-8", errors="replace",
                    )
                )
    return report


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
