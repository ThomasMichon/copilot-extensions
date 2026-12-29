"""Keep typed launch prompts staged until setup invokes its Copilot backend."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path, PureWindowsPath
from typing import Any, cast
from uuid import uuid4

from agent_procutil import no_window_kwargs

from . import embody_resume, installer, launch_admission, launch_seed_state, sessions
from . import tracking, tracking_write
from . import launch_execution, launch_failure
from . import worktree_lifecycle
from .native_arguments import SETUP_VALUE_OPTIONS, VALUE_OPTIONS

BOUNDARY_MARKER = "# agent-worktrees:launch-seed-boundary-v1"
ATTEMPT_BOUNDARY_MARKER = "# agent-worktrees:launch-attempt-boundary-v1"
NATIVE_SETUP_MARKER = "# agent-worktrees:native-setup-owner-v1"


def _interactive_console() -> bool:
    if sys.stdin is None or not sys.stdin.isatty():
        return False
    if os.name == "nt":
        import ctypes

        # Windows NUL can report isatty() without an attached console.
        return bool(getattr(ctypes, "windll").kernel32.GetConsoleCP())
    return True


def _final_cold_error(record: tracking.WorktreeRecord) -> str | None:
    verdict = sessions.verify_worktree_active(record)
    if verdict is None or not verdict.probes_ok or not verdict.mux_probe_ok:
        return "Could not verify cold Copilot handoff; the seed remains staged."
    if verdict.live_session_ids or verdict.bare:
        return "A Copilot became live before handoff; the seed remains staged."
    if verdict.mux_live:
        own_pane = os.environ.get("TMUX_PANE") or os.environ.get("PSMUX_PANE")
        if not own_pane or sessions.mux_active_pane(record.worktree_id) != own_pane:
            return "Another mux became live before handoff; the seed remains staged."
        # The current setup may own a newly-created mux shell, but no bound
        # Copilot may already occupy this worktree.
        return None
    if verdict.active:
        return "The worktree became live before handoff; the seed remains staged."
    return None


def deferred_command(
    command: list[str], record_path: Path, *, seed_id: str | None = None,
    admission_only: bool = False, preserve_seed_id: str | None = None,
    native_resume_session: str | None = None,
    automatic_restore: bool = False,
    correlation: launch_execution.Correlation | None = None,
    prepare_native: bool = True,
    environment: dict[str, str] | None = None,
    mux: bool = False,
) -> list[str]:
    native = None
    if admission_only and prepare_native and native_resume_session is None and not automatic_restore:
        native = _headed_admission_command(
            command, record_path, preserve_seed_id=preserve_seed_id, correlation=correlation,
            environment=environment, mux=mux,
        )
    if native is None and prepare_native:
        native = _native_setup_command(
            command, record_path, seed_id=seed_id, admission_only=admission_only,
            preserve_seed_id=preserve_seed_id, native_resume_session=native_resume_session,
            automatic_restore=automatic_restore,
            correlation=correlation, environment=environment, mux=mux,
        )
    if native is not None:
        if os.name == "posix" and (environment or {}).get("BASH_ENV") == "":
            utility = shutil.which("env", path=os.defpath)
            if utility is None:
                raise RuntimeError("Native POSIX setup requires the standard env utility")
            return [utility, "BASH_ENV=", *native]
        return native
    if automatic_restore:
        raise ValueError("Automatic restoration requires native post-setup admission")
    prefix = [
        sys.executable, "-m", "agent_worktrees.launch_seed_exec",
        "--record", str(record_path),
    ]
    if seed_id:
        prefix += ["--seed-id", seed_id]
    if admission_only:
        prefix += ["--admission-only"]
    if preserve_seed_id:
        prefix += ["--preserve-seed-id", preserve_seed_id]
    if native_resume_session:
        prefix += ["--native-resume-session", native_resume_session]
    if automatic_restore:
        prefix += ["--automatic-restore"]
    if correlation:
        prefix += correlation.options()
    return [*prefix, "--", *command]


def _posix_environment_allows_native(environment: dict[str, str] | None, mux: bool) -> bool:
    if mux and "BASH_ENV" not in (environment or {}):
        return False
    return not (environment or {}).get("BASH_ENV", os.environ.get("BASH_ENV"))


def _headed_admission_command(
    command: list[str], record_path: Path, *, preserve_seed_id: str | None,
    correlation: launch_execution.Correlation | None,
    environment: dict[str, str] | None = None, mux: bool = False,
) -> list[str] | None:
    from . import session_shell
    from .manager_launch_cli import _worktree_manager_root

    if os.name == "nt" and os.environ.get("AGENT_WORKTREES_FINALIZE_STARTUP_MANIFEST") != "1":
        return None
    if os.name == "posix" and not _posix_environment_allows_native(environment, mux):
        return None
    index = _script_index(command)
    if index is None:
        return None
    wrapper = Path(command[index])
    canonical = installer.scripts_dir() / (
        "launch-command.ps1" if os.name == "nt" else "launch-command.sh"
    )
    delimiter = _wrapper_delimiter(command, index)
    if wrapper.resolve() != canonical.resolve() or delimiter is None:
        return None
    if os.name == "nt" and (
        index != 4 or {arg.casefold() for arg in command[1:3]} != {"-noprofile", "-nologo"}
        or session_shell.STARTUP_MANIFEST_MARKER not in wrapper.read_text(
            encoding="utf-8-sig",
        ).splitlines()
    ):
        return None
    inner = command[delimiter + 1:]
    if _headed_session(inner) is None:
        return None
    prepared = session_shell.prepare(
        record_path.absolute(), wrapper.absolute(),
        installation_roots=(installer.install_dir().absolute(), _worktree_manager_root().absolute()),
        attempt_id=correlation.attempt_id if correlation else None,
    )
    native = deferred_command(
        inner, record_path, admission_only=True, preserve_seed_id=preserve_seed_id,
        correlation=correlation, prepare_native=False,
    )
    return [*command[:index], str(prepared.wrapper), *command[index + 1:delimiter + 1], *native]


def native_setup_index(command: list[str]) -> int | None:
    """Recognize the typed native setup envelope, not arbitrary Copilot argv."""
    index = _script_index(command)
    if index is not None and Path(command[index]).name in {"launch-command.ps1", "launch-command.sh"}:
        delimiter = _wrapper_delimiter(command, index)
        if delimiter is not None:
            inner = native_setup_index(command[delimiter + 1:])
            return delimiter + 1 + inner if inner is not None else None
    if index is not None:
        name = Path(command[index]).name
        flags = command[index + 1:]
        if (
            name == "default-setup.ps1"
            and "-LaunchSeedPreparation" in flags and "-LaunchSeedNativeRoot" in flags
        ) or (
            name == "default-setup.sh"
            and "--launch-seed-preparation" in flags and "--launch-seed-native-root" in flags
        ):
            return index
    return None


def _wrapper_delimiter(command: list[str], index: int) -> int | None:
    delimiter = index + 1
    if command[delimiter:delimiter + 1] == ["--recovery"]:
        delimiter += 1
    return delimiter if command[delimiter:delimiter + 1] == ["--"] else None


def copied_setup_command(command: list[str], record_path: Path) -> list[str]:
    """Relocate canonical setup assets without changing the caller's admission or seed owner."""
    return _native_setup_command(
        command, record_path, seed_id=None, admission_only=False, preserve_seed_id=None,
        native_resume_session=None, correlation=None, copy_only=True,
    ) or command


def _native_setup_command(
    command: list[str], record_path: Path, *, seed_id: str | None,
    admission_only: bool, preserve_seed_id: str | None, native_resume_session: str | None,
    automatic_restore: bool = False,
    correlation: launch_execution.Correlation | None,
    copy_only: bool = False,
    environment: dict[str, str] | None = None,
    mux: bool = False,
) -> list[str] | None:
    if not command:
        return None
    posix = os.name == "posix" and Path(command[0]).name == "bash"
    if not posix and (os.name != "nt" or PureWindowsPath(command[0]).stem.casefold() != "pwsh"):
        return None
    from .process_launcher import _normalized_setup_index

    outer = _script_index(command)
    suffix = ".sh" if posix else ".ps1"
    wrapper = installer.scripts_dir() / ("launch-command" + suffix)
    if outer is not None and Path(command[outer]).resolve() == wrapper.resolve():
        delimiter = _wrapper_delimiter(command, outer)
        if delimiter is None:
            return None
        inner = _native_setup_command(
            command[delimiter + 1:], record_path, seed_id=seed_id, admission_only=admission_only,
            preserve_seed_id=preserve_seed_id, native_resume_session=native_resume_session,
            automatic_restore=automatic_restore,
            correlation=correlation, copy_only=copy_only,
            environment=environment,
            mux=mux,
        )
        if inner is None:
            return None
        copied_setup = Path(inner[cast(int, _script_index(inner))])
        return [
            *command[:outer], str(copied_setup.with_name("launch-command" + suffix)),
            *command[outer + 1:delimiter + 1], *inner,
        ]
    index = _normalized_setup_index(command)
    if index is None or Path(command[index]).name != "default-setup" + suffix:
        return None
    script = Path(command[index])
    if not script.is_file() or NATIVE_SETUP_MARKER not in script.read_text(
        encoding="utf-8-sig",
    ).splitlines():
        return None
    from . import session_shell
    from .manager_launch_cli import _worktree_manager_root

    value: str | None
    if posix and not copy_only:
        from .launch_seed_contract import supports_posix_setup

        if not _posix_environment_allows_native(environment, mux):
            return None
        try:
            for value in (str(record_path), *command):
                value.encode("utf-8")
        except UnicodeError:
            return None
        # Arbitrary sourced shell exits/traps retain the legacy setup owner.
        option = index + 1
        while option < len(command) and command[option] != "--":
            if command[option] == "--env-script":
                return None
            takes_value = command[option] in (
                VALUE_OPTIONS | SETUP_VALUE_OPTIONS | {"-C", "--execution-directory"}
            )
            option += 2 if takes_value else 1
        if not supports_posix_setup(
            installer.install_dir(), **({"admission_only": True} if admission_only else {}),
        ):
            return None
    elif not copy_only:
        from .manager_launch_cli import _usable_worktree_manager_launcher_dir

        launch_dir = _usable_worktree_manager_launcher_dir()
        peer = launch_dir / "pane-wrapper.ps1" if launch_dir else None
        if peer is None or not peer.is_file() or session_shell.NATIVE_CONSOLE_MARKER not in peer.read_text(
            encoding="utf-8-sig",
        ).splitlines():
            return None

    prepared = session_shell.prepare(
        record_path.absolute(), script.absolute(),
        installation_roots=(installer.install_dir().absolute(), _worktree_manager_root().absolute()),
        attempt_id=correlation.attempt_id if correlation else None,
    )
    if copy_only:
        return [*command[:index], str(prepared.wrapper), *command[index + 1:]]
    flags = [
        "-LaunchSeedPreparation", "admission" if admission_only else "seed",
        "-LaunchSeedNativeRoot", str(installer.install_dir()),
        "-LaunchSeedRecord", str(record_path),
    ]
    for name, value in (
        ("LaunchSeedId", seed_id), ("LaunchSeedPreserveId", preserve_seed_id),
        ("LaunchNativeResumeSession", native_resume_session),
    ):
        if value is not None:
            flags += ["-" + name, value]
    if correlation:
        for name, value in (
            ("LaunchAttemptId", correlation.attempt_id),
            ("LaunchResolutionId", correlation.resolution_id),
            ("LaunchParentId", correlation.parent_id),
        ):
            if value is not None:
                flags += ["-" + name, value]
    if posix:
        names = {
            "-LaunchSeedPreparation": "--launch-seed-preparation",
            "-LaunchSeedNativeRoot": "--launch-seed-native-root",
            "-LaunchSeedRecord": "--launch-seed-record",
            "-LaunchSeedId": "--launch-seed-id",
            "-LaunchSeedPreserveId": "--launch-seed-preserve-id",
            "-LaunchNativeResumeSession": "--launch-native-resume-session",
            "-LaunchAttemptId": "--launch-attempt-id",
            "-LaunchResolutionId": "--launch-resolution-id",
            "-LaunchParentId": "--launch-parent-id",
        }
        flags = [names.get(value, value) if i % 2 == 0 else value for i, value in enumerate(flags)]
    if automatic_restore:
        flags.append("--launch-automatic-restore" if posix else "-LaunchAutomaticRestore")
    return [*command[:index], str(prepared.wrapper), *flags, *command[index + 1:]]


def _script_index(command: list[str]) -> int | None:
    if not command:
        return None
    if len(command) > 1 and Path(command[0]).name == "env" and command[1] == "BASH_ENV=":
        inner = _script_index(command[2:])
        return inner + 2 if inner is not None else None
    host = Path(command[0]).name.lower()
    if host in {"bash", "bash.exe"}:
        return 1 if len(command) > 1 and not command[1].startswith("-") else None
    if host in {"pwsh", "pwsh.exe", "powershell", "powershell.exe"}:
        return next(
            (i + 1 for i, arg in enumerate(command[:-1]) if arg.lower() == "-file"),
            None,
        )
    return None


def _invocation_command(
    record_path: Path, seed_id: str, command: list[str],
    correlation: launch_execution.Correlation | None = None,
) -> list[str]:
    return [
        sys.executable, "-I", "-m", "agent_worktrees.launch_seed_exec",
        "--invoke", "--record", str(record_path), "--seed-id", seed_id,
        *(correlation.options() if correlation else []), "--", *command,
    ]


def _setup_command(
    record_path: Path, seed_id: str, command: list[str],
    correlation: launch_execution.Correlation | None = None,
    *, native_only: bool = False, environment: dict[str, str] | None = None,
) -> list[str] | None:
    index = _script_index(command)
    if index is not None:
        script = Path(command[index])
        own_scripts = {
            installer.scripts_dir(),
            Path(__file__).resolve().parents[2] / "scripts",
        }
        if any(script.resolve() == (root / script.name).resolve() for root in own_scripts):
            if script.name in {"launch-command.ps1", "launch-command.sh"}:
                delimiter = next(
                    (i for i in range(index + 1, len(command)) if command[i] == "--"),
                    None,
                )
                if delimiter is None:
                    return None
                inner = _setup_command(
                    record_path, seed_id, command[delimiter + 1:], correlation,
                    native_only=native_only, environment=environment,
                )
                return [*command[:delimiter + 1], *inner] if inner is not None else None
        markers = script.read_text(encoding="utf-8-sig").splitlines() if script.is_file() else []
        if BOUNDARY_MARKER in markers:
            if native_only and script.name in {"default-setup.ps1", "default-setup.sh"}:
                options = {}
                position = index + 1
                setup_values = SETUP_VALUE_OPTIONS | {
                    "-nativeargumentsjson", "-executiondirectory", "--execution-directory",
                }
                while position < len(command):
                    argument = command[position]
                    flag = argument.casefold()
                    if argument == "--":
                        break
                    if flag in setup_values:
                        if position + 1 >= len(command):
                            return None
                        options[flag] = command[position + 1]
                        position += 2
                    elif argument in VALUE_OPTIONS or argument == "-C":
                        position += 2
                    else:
                        position += 1
                path = {**os.environ, **(environment or {})}.get("PATH", "")
                for flag in ("-sessionpath", "--session-path"):
                    if flag in options:
                        path = options[flag] + os.pathsep + path
                override = options.get("-copilotpath") or options.get("--copilot-path")
                if options.get("-envscript") or options.get("--env-script"):
                    return None
                backend = override or "copilot"
                if (
                    PureWindowsPath(backend).stem.casefold() == "gh"
                    or not ((override and Path(backend).is_file()) or shutil.which(backend, path=path))
                ):
                    return None
            if correlation and ATTEMPT_BOUNDARY_MARKER not in markers:
                return None
            flags = (
                ["-LaunchSeedRecord", str(record_path), "-LaunchSeedId", seed_id,
                 "-LaunchSeedRuntimePython", sys.executable]
                if script.suffix.lower() == ".ps1"
                else ["--launch-seed-record", str(record_path), "--launch-seed-id", seed_id,
                      "--launch-seed-runtime-python", Path(sys.executable).as_posix()]
            )
            if correlation:
                for name, value in (
                    ("LaunchAttemptId", correlation.attempt_id),
                    ("LaunchResolutionId", correlation.resolution_id),
                    ("LaunchParentId", correlation.parent_id),
                ):
                    if value is not None:
                        flags += [("-" + name) if script.suffix.lower() == ".ps1" else {
                            "LaunchAttemptId": "--launch-attempt-id",
                            "LaunchResolutionId": "--launch-resolution-id",
                            "LaunchParentId": "--launch-parent-id",
                        }[name], value]
            return [*command[:index + 1], *flags, *command[index + 1:]]
        return None
    host = Path(command[0]).name.lower() if command else ""
    if native_only and host in {"gh", "gh.exe"}:
        return None
    if host in {"copilot", "copilot.exe", "copilot.cmd"} or (
        host in {"gh", "gh.exe"} and command[1:2] == ["copilot"]
    ):
        return _invocation_command(record_path, seed_id, command, correlation)
    return None


def supports_seed_command(
    command: list[str], record_path: Path, *, environment: dict[str, str] | None = None,
) -> bool:
    """Recognize the existing finite setup/direct-backend contract without effects."""
    try:
        return _setup_command(
            record_path, "preview", command, native_only=True, environment=environment,
        ) is not None
    except UnicodeDecodeError:
        logging.getLogger(__name__).info(
            "Native startup does not support this setup encoding; retaining terminal fallback",
        )
        return False


def launch(
    record_path: Path, command: list[str], *, invoke: bool = False, seed_id: str | None = None,
    admission_only: bool = False, preserve_seed_id: str | None = None,
    native_resume_session: str | None = None,
    automatic_restore: bool = False,
    correlation: launch_execution.Correlation | None = None,
) -> int:
    if (invoke or admission_only) and _headed_session(command) is not None and correlation is None:
        correlation = launch_execution.Correlation(uuid4().hex, uuid4().hex)
    def work(execution: launch_execution.Execution | None = None) -> int:
        return _admitted_launch(
            record_path, command, invoke=invoke, seed_id=seed_id, admission_only=admission_only,
            preserve_seed_id=preserve_seed_id, native_resume_session=native_resume_session,
            automatic_restore=automatic_restore, execution=execution,
        )
    return launch_execution.run(record_path, correlation, work) if correlation else work()


def _headed_session(command: list[str]) -> str | None:
    if not command or Path(command[0]).name.lower() not in {"copilot", "copilot.exe"}:
        return None
    selected = []
    index = 1
    while index < len(command):
        name, separator, value = command[index].partition("=")
        if name == "--":
            break
        if name in {
            "--acp", "--stdio", "-p", "--prompt", "--connect", "--ahp", "--continue",
            "--environment-host", "--environment-compute-id", "--help", "-h", "--version", "-v",
        }:
            return None
        if name in {"--session-id", "--resume"}:
            if not separator:
                index += 1
                if index == len(command) or command[index].startswith("-"):
                    return None
                value = command[index]
            selected.append(value)
        elif not separator and (name in VALUE_OPTIONS or name == "-C"):
            index += 1
        index += 1
    return selected[0] if len(selected) == 1 and selected[0] else None


def _launch_headed(
    record_path: Path, prepared: PreparedLaunch, execution: launch_execution.Execution,
    session_id: str, *, admission_only: bool = False, preserve_seed_id: str | None = None,
) -> int:
    subject = execution.subject
    correlation = launch_execution.Correlation(
        cast(str, subject["attempt_id"]), cast(str, subject["resolution_id"]),
        cast(str | None, subject["parent_id"]),
    )

    planned_status = getattr(execution, "planned_status", None)

    def admit() -> None:
        launch_seed_native.admit(
            record_path, correlation, cast(str, subject["operation_id"]), planned_status=planned_status,
        )

    def spawned(pid: int, birth: str) -> None:
        launch_seed_native.spawned(
            record_path, correlation, cast(str, subject["operation_id"]),
            pid=pid, process_start_time=birth,
        )

    attempt = record_path.parent / "launch-attempts" / cast(str, subject["attempt_id"]) / cast(str, subject["operation_id"])
    try:
        from agent_remote_driver.headed.caller import execute
        from . import launch_seed_native

        def run(check: Callable[[], None]) -> tuple[int, bool]:
            return execute(
                prepared.argv, session_id=session_id, attempt_directory=attempt,
                state_file=attempt / "headed.json", cwd=os.getcwd(),
                environment=prepared.environment or os.environ.copy(),
                admit=check, spawned=spawned, interactive=_interactive_console(),
            )
        if admission_only:
            with launch_seed_native.admission(
                record_path, correlation, cast(str, subject["operation_id"]), admission_only=True,
                preserve_seed_id=preserve_seed_id, require_cold_stop=False,
                planned_status=planned_status,
            ) as check:
                code, certain = run(check)
        else:
            code, certain = run(admit)
    except OSError as exc:
        restored = launch_seed_state.restore(record_path, prepared.receipt) if prepared.receipt else None
        return launch_failure.refuse(
            record_path, "headed-coordinator-start-failed",
            f"Could not start headed coordinator: {exc}; seed restoration: {restored}",
            execution=execution, error=exc,
        )
    except (ValueError, RuntimeError, ImportError, subprocess.SubprocessError) as exc:
        launch_failure.observe(
            record_path, "headed-execution-unconfirmed-handoff-retained", execution=execution, error=exc,
        )
        if isinstance(exc, ValueError):
            raise
        raise ValueError("Headed execution is unconfirmed; the original handoff is retained") from exc
    execution.process_exit_code = code
    execution.failed = execution.failed or not certain
    if not certain:
        launch_failure.observe(record_path, "headed-native-receipt-unconfirmed", execution=execution)
        print(
            "Headed native receipt is unconfirmed; the original handoff was not replayed or restored.",
            file=sys.stderr,
        )
    return code if code or certain else 3


def _admitted_launch(
    record_path: Path, command: list[str], *, invoke: bool, seed_id: str | None,
    admission_only: bool, preserve_seed_id: str | None, native_resume_session: str | None,
    automatic_restore: bool = False,
    execution: launch_execution.Execution | None,
) -> int:
    if not _valid_request(
        record_path, invoke=invoke, seed_id=seed_id, admission_only=admission_only,
        preserve_seed_id=preserve_seed_id, native_resume_session=native_resume_session,
    ):
        launch_failure.observe(record_path, "backend-request-refused", execution=execution, exit_code=3)
        return 3
    if admission_only and (native_resume_session is not None or _headed_session(command) is None):
        with launch_admission.guard(record_path):
            return _launch(
                record_path, command, invoke=invoke, seed_id=seed_id, admission_only=True,
                preserve_seed_id=preserve_seed_id,
                native_resume_session=native_resume_session,
                automatic_restore=automatic_restore,
                execution=execution,
            )
    return _launch(
        record_path, command, invoke=invoke, seed_id=seed_id, admission_only=admission_only,
        preserve_seed_id=preserve_seed_id, native_resume_session=native_resume_session,
        automatic_restore=automatic_restore, execution=execution,
    )


def _valid_request(
    record_path: Path, *, invoke: bool, seed_id: str | None,
    admission_only: bool = False, preserve_seed_id: str | None = None,
    native_resume_session: str | None = None,
) -> bool:
    from . import agent_policy

    try:
        agent_policy.require_record(record_path)
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return False
    if (preserve_seed_id and not admission_only) or (admission_only and (seed_id or invoke)):
        raise ValueError("Admission-only launch cannot claim a prompt")
    if native_resume_session and not admission_only:
        raise ValueError("Native resume requires owner-held admission-only execution")
    return True


@dataclass(frozen=True)
class PreparedLaunch:
    argv: list[str]
    receipt: dict[str, Any] | None
    environment: dict[str, str] | None
    setup_seed_id: str | None = None


_TERMINAL_STATUSES = frozenset({"finalizing", "complete", "completed", "finalized", "archived"})
_RESUMABLE_STATUSES = frozenset({"complete", "completed", "finalized"})


def _resolution_planned_status_path(
    record_path: Path, attempt_id: str, resolution_id: str,
) -> Path:
    from . import launch_attempt

    return launch_attempt._path(
        record_path.parent, attempt_id, resolution_id,
    ).with_name(f"{launch_attempt.identity(resolution_id)}.planned-status.json")


def retain_resolution_planned_status(
    record_path: Path, attempt_id: str, resolution_id: str, status: str,
) -> None:
    from . import launch_attempt

    path = _resolution_planned_status_path(record_path, attempt_id, resolution_id)
    launch_attempt._mkdir(path.parent)
    launch_attempt._write(path, {"version": 1, "status": status})


def read_resolution_planned_status(
    record_path: Path, attempt_id: str, resolution_id: str,
) -> str | None:
    try:
        path = _resolution_planned_status_path(record_path, attempt_id, resolution_id)
        with path.open("rb") as stream:
            raw = stream.read(1025)
        value = json.loads(raw) if len(raw) <= 1024 else None
    except (OSError, ValueError):
        return None
    if (
        not isinstance(value, dict) or set(value) != {"version", "status"}
        or value["version"] != 1 or not isinstance(value["status"], str)
    ):
        return None
    return value["status"]


def native_resume_correlation(
    record_path: Path, record: tracking.WorktreeRecord, args: argparse.Namespace,
) -> launch_execution.Correlation | None:
    """Snapshot resolve-time status for non-preview native resume launches."""
    if not getattr(args, "native_resume_session", None) or getattr(args, "dry_run", False):
        return None
    if getattr(args, "require_launch_attempt", False):
        from . import launch_attempt

        active = launch_attempt.active_resolution()
        if active is not None:
            retain_resolution_planned_status(record_path, active[0], active[1], record.status)
        return None
    correlation = launch_execution.Correlation(uuid4().hex, uuid4().hex)
    retain_resolution_planned_status(
        record_path, correlation.attempt_id, correlation.resolution_id, record.status,
    )
    return correlation


def _native_status_refused(record: tracking.WorktreeRecord, planned_status: str | None) -> bool:
    status = record.status
    if status not in _TERMINAL_STATUSES:
        return False
    if getattr(record, "kind", None) in tracking.MANAGED_KINDS:
        return True
    return not (planned_status == status and status in _RESUMABLE_STATUSES)


def _prepare(
    record_path: Path, command: list[str], *, invoke: bool, seed_id: str | None,
    admission_only: bool = False, preserve_seed_id: str | None = None,
    native_resume_session: str | None = None,
    automatic_restore: bool = False,
    execution: launch_execution.Execution | None = None,
    planned_status: str | None = None,
    fast_admission: bool = False,
    own_pane: str | None = None,
) -> PreparedLaunch | int:
    try:
        record = tracking.load_record(record_path)
    except (OSError, ValueError) as exc:
        return launch_failure.refuse(
            record_path, "worktree-read-failed", f"Could not read launch-prompt worktree: {exc}",
            execution=execution, error=exc,
        )
    from . import agent_policy
    from .retained_native_resume import require_record as require_retained_native
    from repository_policy import AgentHostingError

    try:
        agent_policy.require(record.worktree_path)
        require_retained_native(record, native_resume_session)
    except (AgentHostingError, ValueError) as exc:
        return launch_failure.refuse(
            record_path, "backend-policy-refused", str(exc), execution=execution, error=exc,
        )
    current = (
        launch_seed_state.peek(record_path, read_only=True) if admission_only
        else launch_seed_state.peek(record_path)
    )
    if native_resume_session:
        from . import fast_launch_guard, psmux_restore_store
        from .session_liveness import session_liveness

        effective_planned = planned_status
        if effective_planned is None and execution is not None:
            effective_planned = read_resolution_planned_status(
                record_path,
                cast(str, execution.subject["attempt_id"]),
                cast(str, execution.subject["resolution_id"]),
            )
        if fast_admission:
            if (
                (automatic_restore and psmux_restore_store.automatic_restore_refused(record, native_resume_session))
                or _native_status_refused(record, effective_planned)
            ):
                return launch_failure.refuse(
                    record_path, "native-head-changed-or-unverified",
                    "Native head changed, is live, or has unconfirmed liveness.", execution=execution,
                )
            try:
                fast_launch_guard.check_fast_cold_admission(
                    record,
                    planned_status=effective_planned,
                    native_resume_session=native_resume_session,
                    own_pane=own_pane,
                    require_cold_stop=True,
                )
            except fast_launch_guard.FastLaunchRefusal as exc:
                return launch_failure.refuse(
                    record_path, "native-resume-cold-check-refused", exc.message, execution=execution,
                )
        else:
            if (
                record.resolved_head_session != native_resume_session
                or record.pending_handoffs
                or (automatic_restore and psmux_restore_store.automatic_restore_refused(record, native_resume_session))
                or getattr(record, "execution_leg_opaque", False)
                or getattr(record, "session_backend_opaque", False)
                or _native_status_refused(record, effective_planned)
                or psmux_restore_store.other_mux_live(record.worktree_id)
                or session_liveness(native_resume_session) != "dead"
            ):
                return launch_failure.refuse(
                    record_path, "native-head-changed-or-unverified",
                    "Native head changed, is live, or has unconfirmed liveness.", execution=execution,
                )
            cold_error = _final_cold_error(record)
            if cold_error:
                return launch_failure.refuse(
                    record_path, "native-resume-cold-check-refused", cold_error, execution=execution,
                )
    if admission_only:
        if (
            record.pending_seed
            or (preserve_seed_id and (current is None or current.seed_id != preserve_seed_id))
            or (not preserve_seed_id and current is not None)
        ):
            return launch_failure.refuse(
                record_path, "launch-intent-changed",
                "Launch intent changed after planning; refresh and retry.", execution=execution,
            )
        current = None
    if record.pending_seed:
        current = launch_seed_state.stage(record_path)
    if seed_id and (current is None or current.seed_id != seed_id):
        return launch_failure.refuse(
            record_path, "staged-seed-missing-or-superseded",
            "Staged launch prompt is missing or superseded; refresh and retry.", execution=execution,
        )
    if current is not None and current.handoff_id:
        return launch_failure.refuse(
            record_path, "previous-seed-handoff-unconfirmed",
            "A previous launch-prompt handoff is in progress or unconfirmed; "
            "the seed is retained, but will not be submitted twice.",
            execution=execution,
        )
    receipt = None
    argv: list[str] | None = command
    if invoke and current is not None:
        if Path(command[0]).name.lower() in {"gh", "gh.exe"} and command[1:2] == ["copilot"]:
            return launch_failure.refuse(
                record_path, "intermediary-backend-refused",
                "Launch prompt remains staged: gh copilot is an intermediary, "
                "not a confirmed Copilot startup boundary. Configure a direct "
                "Copilot executable before retrying.",
                execution=execution,
            )
        if fast_admission:
            from . import fast_launch_guard

            try:
                fast_launch_guard.check_fast_cold_admission(
                    record,
                    planned_status=planned_status,
                    own_pane=own_pane,
                    require_cold_stop=True,
                )
            except fast_launch_guard.FastLaunchRefusal as exc:
                return launch_failure.refuse(
                    record_path, "seeded-cold-check-refused", exc.message, execution=execution,
                )
        else:
            cold_error = _final_cold_error(record)
            if cold_error:
                return launch_failure.refuse(
                    record_path, "seeded-cold-check-refused", cold_error, execution=execution,
                )
        receipt = launch_seed_state.take(record_path, seed_id=current.seed_id)
        if receipt["seed"] is None:
            return launch_failure.refuse(
                record_path, "seed-already-handed-off-or-superseded",
                "Launch prompt was already handed off or superseded; refresh and retry.",
                execution=execution,
            )
        seed = receipt["seed"]["text"]
        argv = embody_resume.with_seed(command, seed)
        if execution:
            execution.observed(
                "seed-claimed", seed_id=current.seed_id, handoff_id=receipt["seed"]["handoff_id"],
            )
    elif current is not None:
        argv = _setup_command(
            record_path, current.seed_id, command, execution.child() if execution else None,
        )
        if argv is None:
            return launch_failure.refuse(
                record_path, "setup-boundary-unsupported",
                "Launch prompt remains staged: this launcher must adopt "
                "the required launch-seed/attempt invocation boundary or use normalized setup.",
                execution=execution,
            )
    child_environment = execution.environment(invoke=invoke) if execution else None
    if child_environment is None and launch_execution.NATIVE_HINT_ENV in os.environ:
        child_environment = os.environ.copy()
        child_environment.pop(launch_execution.NATIVE_HINT_ENV)
    from .retained_native_resume import ENVIRONMENT_KEY

    if ENVIRONMENT_KEY in os.environ or ENVIRONMENT_KEY in (child_environment or {}):
        child_environment = dict(child_environment if child_environment is not None else os.environ)
        child_environment.pop(ENVIRONMENT_KEY, None)
    return PreparedLaunch(
        cast(list[str], argv), receipt, child_environment, current.seed_id if current is not None and not invoke else None,
    )


def _launch(
    record_path: Path, command: list[str], *, invoke: bool, seed_id: str | None,
    admission_only: bool = False, preserve_seed_id: str | None = None,
    native_resume_session: str | None = None,
    automatic_restore: bool = False,
    execution: launch_execution.Execution | None = None,
) -> int:
    started_at = time.time()
    # Head writers use this record lock, not the independent launch lease.
    with (
        worktree_lifecycle.guard(record_path)
        if admission_only and (native_resume_session is not None or _headed_session(command) is None)
        else nullcontext()
    ), (
        tracking._RecordLock(record_path, require_sidecar=True)
        if native_resume_session is not None else nullcontext()
    ):
        prepared = _prepare(
            record_path, command, invoke=invoke, seed_id=seed_id, admission_only=admission_only,
            preserve_seed_id=preserve_seed_id, native_resume_session=native_resume_session,
            automatic_restore=automatic_restore, execution=execution,
        )
        if isinstance(prepared, int):
            return prepared
        headed_session = _headed_session(prepared.argv) if (
            invoke or admission_only and native_resume_session is None
        ) else None
        if headed_session is not None:
            if execution is None:
                raise ValueError("Headed execution requires the original launch attempt")
            return _launch_headed(
                record_path, prepared, execution, headed_session,
                admission_only=admission_only, preserve_seed_id=preserve_seed_id,
            )
        argv, receipt, child_environment = prepared.argv, prepared.receipt, prepared.environment
        try:
            from .session_shell import startup_command

            argv = startup_command(argv, record_path=record_path)
            if os.name != "nt" and not invoke and not admission_only and execution is None:
                if child_environment is not None:
                    os.execvpe(argv[0], argv, child_environment)
                os.execvp(argv[0], argv)
            # A real interactive child inherits this console; non-interactive
            # consumers must not allocate a new one.
            process = subprocess.Popen(
                argv, stdout=sys.stdout, stderr=sys.stderr,
                **cast(dict[str, Any], {"env": child_environment} if child_environment is not None else {}),
                **({} if _interactive_console() else no_window_kwargs()),
            )
        except (OSError, ValueError) as exc:
            from .sessions_pane_args import _cleanup_startup_command

            _cleanup_startup_command(argv)
            restored = launch_seed_state.restore(record_path, receipt) if receipt else None
            return launch_failure.refuse(
                record_path, "backend-start-failed",
                f"Could not start Copilot command: {exc}; seed restoration: {restored}",
                execution=execution, error=exc,
            )
    cleanup_failed = False
    if not automatic_restore:
        from . import psmux_restore_store

        try:
            proj = tracking.load_record(record_path).repo
        except Exception:
            proj = None
        psmux_restore_store.clear_explicit_stop_if_before(
            record_path.stem, before_ts=started_at, project=proj,
        )
    if execution:
        execution.spawned(process.pid, invoke=invoke)
    if receipt:
        try:
            launch_seed_state.finish(record_path, receipt)
        except (ValueError, OSError, TimeoutError, tracking_write.AmbiguousWriteOutcome, tracking_write.ResidentRecoveryHeld, KeyboardInterrupt) as exc:
            cleanup_failed = True
            launch_failure.observe(record_path, "seed-cleanup-unconfirmed", execution=execution, error=exc)
            print(
                f"Copilot started, but staged-seed cleanup is unconfirmed: {exc}. "
                "The retained handoff will not be automatically resubmitted.",
                file=sys.stderr,
            )
    # The terminal delivers control signals to the backend too. Let it decide
    # whether Ctrl+C cancels a turn or ends the session; keep owning its wait.
    while True:
        try:
            result = process.wait()
            if execution:
                execution.process_exit_code = result
            return result if result or not cleanup_failed else 3
        except KeyboardInterrupt:
            continue


@tracking_write.foreground_completion()
def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--record", type=Path, required=True)
    parser.add_argument("--invoke", action="store_true")
    parser.add_argument("--seed-id", default=None)
    parser.add_argument("--admission-only", action="store_true")
    parser.add_argument("--preserve-seed-id", default=None)
    parser.add_argument("--native-resume-session", default=None)
    parser.add_argument("--automatic-restore", action="store_true")
    parser.add_argument("--launch-attempt-id", default=None)
    parser.add_argument("--launch-resolution-id", default=None)
    parser.add_argument("--launch-parent-id", default=None)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("a launch command is required")
    correlation = None
    try:
        correlation = (
            launch_execution.Correlation(
                args.launch_attempt_id, args.launch_resolution_id, args.launch_parent_id,
            )
            if any((args.launch_attempt_id, args.launch_resolution_id, args.launch_parent_id))
            else None
        )
        return launch(
            args.record, command, invoke=args.invoke, seed_id=args.seed_id,
            admission_only=args.admission_only,
            preserve_seed_id=args.preserve_seed_id,
            native_resume_session=args.native_resume_session,
            automatic_restore=args.automatic_restore,
            correlation=correlation,
        )
    except (ValueError, OSError, TimeoutError, tracking_write.AmbiguousWriteOutcome, tracking_write.ResidentRecoveryHeld) as exc:
        return launch_failure.refuse(
            args.record, "seed-handoff-failed", f"Could not hand off staged launch prompt: {exc}",
            error=exc, correlation=correlation,
        )


if __name__ == "__main__":
    raise SystemExit(main())
