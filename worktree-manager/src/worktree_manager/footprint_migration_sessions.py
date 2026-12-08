"""Hosted Copilot sessions across a footprint migration.

A Copilot session hosted in a worktree's multiplexer session holds migrated
state, and its environment pins the footprint it was launched from
(``WORKTREE_MANAGER_ROOT``, ``WORKTREE_MANAGER_ENGINE_ARGV``,
``AGENT_CONFIGURATION_CONTEXT``). Quiesce lists them through ``agent-worktrees
list``, records them in the migration folder, and stops each one through
``agent-worktrees restart`` (the Picker's own Stop: a graceful quit, then the
multiplexer session ends). Once maintenance is released, each is launched again
through ``agent-worktrees embody --resume-head``, the resume that replays the
conversation's saved launch profile, once a dry run shows that head is the same
Copilot session; it starts from whichever footprint the global launcher now
selects. The session that started a detached migration is relaunched too, with
a prompt to read the migration status.

Everything goes through the global ``agent-worktrees`` launcher with the
footprint's pinned roots scrubbed, so the calls before the switch reach the
outgoing footprint and the relaunch reaches the selected one. A list, stop or
dry run runs as an owned process tree, so its timeout also ends the engine the
launcher wrapped; a relaunch starts a multiplexer session that must outlive it,
so its timeout leaves the launch uncertain instead. An owned tree whose end
cannot be confirmed even after a bounded cleanup retry keeps its exact process
custody for the life of this process and is reported unsettled: a stop still
running may end the session after it is relaunched.
"""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from . import footprint_migration_services as services
from .footprint_migration_copy import write_json_private

SCHEMA = "copilot-extensions.footprint-migration-sessions"
LIST_TIMEOUT_S = 120.0
SETTLE_TIMEOUT_S = 60
STOP_TIMEOUT_S = SETTLE_TIMEOUT_S + 60.0
VERIFY_TIMEOUT_S = 30
RELAUNCH_TIMEOUT_S = VERIFY_TIMEOUT_S + 150.0
CLEANUP_RETRY_S = 10.0
_TIMED_OUT, _UNSETTLED, _UNLAUNCHABLE = 124, 125, 127
_MAX_OUTPUT = 16 * 1024 * 1024
# Owned calls whose process tree could not be confirmed ended: their exact native
# custody, kept for the life of this process rather than dropped to collection.
_held: list[Any] = []
# A relaunched session must not inherit the invoking session's identity or its
# permission to write a footprint that is no longer selected.
_SESSION_VARIABLES = ("COPILOT_AGENT_SESSION_ID", "COPILOT_EXTENSIONS_ALLOW_STALE_FOOTPRINT")



class Capture(Protocol):
    """Runs one ``agent-worktrees`` call: its exit code and standard output.

    ``durable`` marks a call that starts processes which must outlive it.
    """

    def __call__(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float, log: Path, *,
        durable: bool = False,
    ) -> tuple[int, str]: ...


@dataclass(frozen=True)
class HostedSession:
    """One worktree's hosted Copilot session, as quiesce found it."""

    project: str
    worktree_id: str
    path: str
    session_id: str | None
    invoker: bool = False
    # False when the multiplexer could not be observed and its last known state was used.
    observed: bool = True

    @property
    def mux(self) -> str:
        return "wt-" + self.worktree_id.replace(".", "_")

    def record(self) -> dict[str, Any]:
        return {
            "project": self.project, "worktreeId": self.worktree_id, "path": self.path,
            "sessionId": self.session_id, "mux": self.mux, "invoker": self.invoker,
            "observed": self.observed,
        }

    @classmethod
    def from_record(cls, value: Mapping[str, Any]) -> HostedSession:
        session = value.get("sessionId")
        return cls(
            project=str(value["project"]), worktree_id=str(value["worktreeId"]),
            path=str(value.get("path") or ""),
            session_id=str(session) if session else None,
            invoker=bool(value.get("invoker")), observed=bool(value.get("observed", True)),
        )

    def manual(self) -> str:
        """The command an operator runs to resume this session by hand: its head,
        with the launch profile saved for that conversation."""
        return self._embody("--resume-head")

    def by_id(self) -> str:
        """Resume this session's own conversation once it is no longer the head.

        Embody replays a saved launch profile only for the head it resumes, so this
        one starts under whichever profile the worktree's policy selects.
        """
        if not self.session_id:
            return self.manual()
        return self._embody(f"--copilot-arg=--resume={self.session_id}")

    def _embody(self, resume: str) -> str:
        return " ".join([
            "agent-worktrees", "--project", self.project, "embody",
            "--worktree-id", self.worktree_id, resume,
        ])


def run_captured(
    argv: Sequence[str], env: Mapping[str, str], timeout: float, log: Path, *,
    durable: bool = False,
) -> tuple[int, str]:
    """Run one ``agent-worktrees`` call headless: its exit code and standard output.

    The command line and its standard error are appended to ``log``. Unless
    ``durable``, the call runs as an owned process tree that a timeout ends whole.
    """
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("ab") as stream:
        stream.write(f"$ {' '.join(argv)}\n".encode())
        stream.flush()
        if durable:
            return _run_durable(argv, env, timeout, stream)
        return _run_owned(argv, env, timeout, stream)


def _run_owned(
    argv: Sequence[str], env: Mapping[str, str], timeout: float, stream: Any,
) -> tuple[int, str]:
    from agent_procutil.owned_process import OwnedCleanupError, run_installation_owned

    try:
        completed = run_installation_owned(
            list(argv), timeout=timeout, max_stdout_bytes=_MAX_OUTPUT,
            max_stderr_bytes=_MAX_OUTPUT, env=dict(env),
        )
    except OwnedCleanupError as error:
        return _settle(error, stream)
    except subprocess.TimeoutExpired:
        stream.write(f"timed out after {timeout:.0f}s; its process tree was ended\n".encode())
        return _TIMED_OUT, ""
    except (OSError, RuntimeError) as error:
        stream.write(f"{type(error).__name__}: {error}\n".encode())
        return _UNLAUNCHABLE, ""
    except (subprocess.SubprocessError, ValueError) as error:
        stream.write(f"{type(error).__name__}: {error}\n".encode())
        return 1, ""
    stream.write(str(completed.stderr or "").encode())
    return completed.returncode, str(completed.stdout or "")


def _settle(error: Any, stream: Any) -> tuple[int, str]:
    """An owned call whose process tree could not be confirmed ended: retry its cleanup.

    Its output is lost either way. Settled, the call failed with an unknown
    outcome. Unsettled, its tree may still act (a stop may yet end the session it
    was asked to), so its custody is kept and the call reports ``_UNSETTLED``.
    """
    fields = json.dumps(error.diagnostics.public_fields(), sort_keys=True)
    stream.write(f"its process tree could not be confirmed ended: {fields}\n".encode())
    try:
        error.retry_cleanup(deadline=time.monotonic() + CLEANUP_RETRY_S)
    except Exception as failure:  # noqa: BLE001 - its custody is kept whatever the cause
        _held.append(error)
        stream.write(f"retrying its cleanup failed: {type(failure).__name__}: {failure}\n".encode())
        return _UNSETTLED, ""
    stream.write(b"its process tree ended on a cleanup retry; its outcome is unknown\n")
    return 1, ""


def _run_durable(
    argv: Sequence[str], env: Mapping[str, str], timeout: float, stream: Any,
) -> tuple[int, str]:
    import agent_procutil

    try:
        completed = subprocess.run(
            list(argv), env=dict(env), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=stream, timeout=timeout, check=False, **agent_procutil.no_window_kwargs(),
        )
    except subprocess.TimeoutExpired:
        stream.write(f"timed out after {timeout:.0f}s; the launch may still complete\n".encode())
        return _TIMED_OUT, ""
    except OSError as error:
        stream.write(f"{type(error).__name__}: {error}\n".encode())
        return _UNLAUNCHABLE, ""
    return completed.returncode, completed.stdout.decode("utf-8", errors="replace")


def _environment() -> dict[str, str]:
    env = services.scrubbed_environment()
    for name in _SESSION_VARIABLES:
        env.pop(name, None)
    return env


def _call(
    home: Path, arguments: Sequence[str], capture: Capture, timeout: float, log: Path, *,
    durable: bool = False,
) -> tuple[int, Any]:
    """One launcher call; the parsed JSON it printed, or ``None``."""
    path = services.launcher(home, "agent-worktrees")
    if path is None:
        raise RuntimeError("no global agent-worktrees launcher")
    code, output = capture(
        services.launcher_argv(path, arguments), _environment(), timeout, log, durable=durable,
    )
    try:
        return code, json.loads(output)
    except ValueError:
        return code, None


def _strings(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if isinstance(item, str) and item]


def _hosted(row: Mapping[str, Any]) -> tuple[bool, bool]:
    """``(hosted, observed)`` for one ``list --mux-details`` row."""
    if row.get("mux_session"):
        return True, True
    known = row.get("mux_last_known")
    if row.get("mux_observation_unavailable") and isinstance(known, dict) and known.get("present"):
        return True, False
    return False, True


def _session(project: str, row: Mapping[str, Any], owner: str | None) -> HostedSession | None:
    hosted, observed = _hosted(row)
    worktree = row.get("id")
    if not hosted or not isinstance(worktree, str) or not worktree:
        return None
    live = _strings(row.get("live_session_ids"))
    last = row.get("last_session_id")
    last = last if isinstance(last, str) and last else None
    invoker = bool(owner) and (owner == last or owner in live)
    session = owner if invoker else (last or (live[0] if live else None))
    return HostedSession(
        project=project, worktree_id=worktree, path=str(row.get("path") or ""),
        session_id=session, invoker=invoker, observed=observed,
    )


def discover(
    home: Path, projects: Iterable[str], owner: str | None, capture: Capture, log: Path,
) -> tuple[list[HostedSession], list[str]]:
    """Every hosted session of ``projects``, and the projects that could not be listed.

    A project that cannot be listed is reported, not fatal: its sessions still
    hold migrated state, so the drain waits for them.
    """
    found: dict[str, HostedSession] = {}
    errors: list[str] = []
    for project in dict.fromkeys(projects):
        arguments = ["--project", project, "list", "--json", "--mux-details"]
        try:
            code, value = _call(home, arguments, capture, LIST_TIMEOUT_S, log)
        except RuntimeError as error:
            return [], [str(error)]
        rows = value.get("worktrees") if isinstance(value, dict) else value
        if code != 0 or not isinstance(rows, list):
            errors.append(f"{project}: list exited {code}")
            continue
        for row in rows:
            if isinstance(row, dict) and (session := _session(project, row, owner)) is not None:
                found.setdefault(session.worktree_id, session)
    # The invoking session goes last, so the other sessions stop while it watches.
    return sorted(found.values(), key=lambda session: session.invoker), errors


def stop(
    home: Path, sessions: Sequence[HostedSession], capture: Capture, log: Path,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Stop each session gracefully: per-session results and the failures.

    A session that does not stop is left for the drain, which stops the
    migration before anything is copied while it still runs. A stop is
    ``confirmed`` only when restart found the session and ended it; one that
    found nothing to stop is not a failure, but the recorded conversation may
    still run elsewhere, so its relaunch resumes the head without checking it is
    that conversation (embody refuses the head while it still runs).
    """
    results: list[dict[str, Any]] = []
    failures: list[str] = []
    for session in sessions:
        arguments = [
            "--project", session.project, "restart", session.worktree_id, "--json",
            "--settle-timeout", str(SETTLE_TIMEOUT_S),
        ]
        entry: dict[str, Any] = {"worktreeId": session.worktree_id, "sessionId": session.session_id}
        try:
            code, value = _call(home, arguments, capture, STOP_TIMEOUT_S, log)
        except RuntimeError as error:
            code, value = _UNLAUNCHABLE, {"error": str(error)}
        payload = value if isinstance(value, dict) else {}
        entry.update({"ok": code == 0 and bool(payload.get("ok")),
                      "method": payload.get("method"), "hadSession": payload.get("had_session")})
        entry["confirmed"] = entry["ok"] and payload.get("had_session") is True
        if not entry["ok"]:
            entry["error"] = str(payload.get("error") or f"restart exited {code}")
            if code == _UNSETTLED:
                # Its stop may still end this session, even once it is relaunched.
                entry["unsettled"] = True
                entry["error"] = (
                    f"'agent-worktrees --project {session.project} restart "
                    f"{session.worktree_id}' could not be confirmed ended and may still stop it"
                )
            failures.append(f"{session.worktree_id}: {entry['error']}")
        results.append(entry)
    return results, failures


def unsettled(steps: Iterable[Mapping[str, Any]]) -> list[str]:
    """The worktrees whose stop a quiesce step could not confirm ended."""
    return [
        str(worktree) for step in steps
        if step.get("step") == "quiesce" and isinstance(result := step.get("result"), dict)
        and isinstance(hosted := result.get("sessions"), dict)
        for worktree in hosted.get("unsettled", ())
    ]


def seed(migration_id: str, outcome: str) -> str:
    """The next turn of the session that started the migration."""
    return (
        f"Footprint migration {migration_id} finished ({outcome}). Run 'worktree-manager "
        "footprint migrate --status' to read its receipt, then continue."
    )


def _preview(
    home: Path, session: HostedSession, capture: Capture, log: Path,
) -> tuple[str, str] | None:
    """Whether embody's head resume would resume ``session``'s own conversation.

    ``None`` when it would (or the worktree is already live again); otherwise why
    not and the command that resumes it by hand. A dry run starts nothing and
    allocates no launch profile.
    """
    arguments = [
        "--project", session.project, "embody", "--worktree-id", session.worktree_id,
        "--resume-head", "--dry-run", "--json",
    ]
    try:
        code, value = _call(home, arguments, capture, LIST_TIMEOUT_S, log)
    except RuntimeError as error:
        return str(error), session.manual()
    payload = value if isinstance(value, dict) else {}
    if code != 0 or payload.get("ok") is not True:
        return f"embody --dry-run: {payload.get('error') or f'exited {code}'}", session.manual()
    head = payload.get("resume_session")
    if payload.get("would") == "resume" or head == session.session_id:
        return None
    other = f"conversation {head}" if isinstance(head, str) and head else "a fresh conversation"
    return (
        f"embody would resume {other}, not the recorded {session.session_id}; resuming "
        "that by id skips the launch profile saved for it", session.by_id(),
    )


def relaunch(
    home: Path, sessions: Sequence[HostedSession], capture: Capture, log: Path, *,
    stopped: Iterable[str], prompt: str | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Relaunch each session through the selected footprint: ``(relaunched, failed)``.

    Each resumes its worktree's head, the resume that replays the launch profile
    saved for that conversation. A session confirmed stopped is relaunched only
    once a dry run shows that head is its recorded conversation; one whose stop
    was not confirmed resumes its head, which embody refuses while that
    conversation still runs elsewhere. ``prompt`` is the invoker's next turn.
    """
    confirmed = set(stopped)
    relaunched: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    for session in sessions:
        exact = session.worktree_id in confirmed and bool(session.session_id)
        entry: dict[str, Any] = {"worktreeId": session.worktree_id, "sessionId": session.session_id,
                                 "resumed": "session" if exact else "head"}
        refused = _preview(home, session, capture, log) if exact else None
        if refused is not None:
            entry.update(error=refused[0], manual=refused[1])
            failed.append(entry)
            continue
        arguments = [
            "--project", session.project, "embody", "--worktree-id", session.worktree_id,
            "--resume-head", "--verify-timeout", str(VERIFY_TIMEOUT_S), "--json",
        ]
        if session.invoker and prompt:
            arguments += ["--seed", prompt]
        try:
            code, value = _call(home, arguments, capture, RELAUNCH_TIMEOUT_S, log, durable=True)
        except RuntimeError as error:
            code, value = _UNLAUNCHABLE, {"error": str(error)}
        payload = value if isinstance(value, dict) else {}
        if code == 0 and payload.get("ok", True) is not False and value is not None:
            entry.update({"created": payload.get("created"), "session": payload.get("session"),
                          "resumedSession": payload.get("resume_session")})
            relaunched.append(entry)
            continue
        reason = str(payload.get("error") or f"embody exited {code}")
        if code == _TIMED_OUT:
            # The launch runs on past the launcher, so it may yet bring the session up.
            entry.update(uncertain=True, project=session.project)
            reason = (
                f"embody did not answer within {RELAUNCH_TIMEOUT_S:.0f}s and may still "
                f"complete: check 'agent-worktrees --project {session.project} list' "
                "before resuming by hand"
            )
        entry.update({"error": reason, "manual": session.manual()})
        failed.append(entry)
    return relaunched, failed


def manual_resumes(steps: Iterable[Mapping[str, Any]]) -> list[str]:
    """The resume command for every session a quiesce step recorded, in stop order."""
    commands: list[str] = []
    for step in steps:
        result = step.get("result")
        hosted = result.get("sessions") if isinstance(result, dict) else None
        if step.get("step") != "quiesce" or not isinstance(hosted, dict):
            continue
        commands += [
            HostedSession.from_record(record).manual()
            for record in hosted.get("found", ()) if isinstance(record, dict)
        ]
    return commands


def record_path(folder: Path) -> Path:
    return folder / "sessions.json"


def write_record(
    folder: Path, sessions: Sequence[HostedSession], *, errors: Sequence[str] = (),
    stopped: Sequence[Mapping[str, Any]] = (),
) -> None:
    write_json_private(record_path(folder), {
        "schema": SCHEMA, "version": 1, "sessions": [session.record() for session in sessions],
        "errors": list(errors), "stopped": [dict(entry) for entry in stopped],
    })


def read_record(folder: Path) -> list[HostedSession]:
    try:
        value = json.loads(record_path(folder).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    entries = value.get("sessions") if isinstance(value, dict) else None
    if not isinstance(entries, list):
        return []
    return [HostedSession.from_record(entry) for entry in entries if isinstance(entry, dict)]
