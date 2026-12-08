"""Hosted Copilot sessions across a footprint migration.

A Copilot session hosted in a worktree's multiplexer session holds migrated
state, and its environment pins the footprint it was launched from
(``WORKTREE_MANAGER_ROOT``, ``WORKTREE_MANAGER_ENGINE_ARGV``,
``AGENT_CONFIGURATION_CONTEXT``). Quiesce lists them through ``agent-worktrees
list``, records them in the migration folder, and stops each one through
``agent-worktrees restart`` (the Picker's own Stop: a graceful quit, then the
multiplexer session ends). The recorded conversation is the one the worktree
hosted (the invoking session, or the single conversation a live session lock
named), not merely its durable head. Once maintenance is released, each whose
hosted conversation is its head is launched again through ``agent-worktrees
embody --resume-head --expect-head``, the resume that replays the conversation's
saved launch profile, refused unless the head is still that conversation; it
starts from whichever footprint the global launcher now selects. Any other is
left for the operator with the command that resumes it by id. The session that
started a detached migration is relaunched too, with a prompt to read the
migration status.

Everything goes through the global ``agent-worktrees`` launcher with the
footprint's pinned roots scrubbed, so the calls before the switch reach the
outgoing footprint and the relaunch reaches the selected one. A list or stop
runs as an owned process tree, so its timeout also ends the engine the
launcher wrapped; a relaunch starts a multiplexer session that must outlive it,
so its timeout leaves the launch uncertain instead. An owned tree whose end
cannot be confirmed even after a bounded cleanup retry keeps its exact process
custody for the life of this process and is reported unsettled: a stop still
running may end the session after it is relaunched, and a list still running may
write project state, so discovery stops the migration before anything is copied.
"""

from __future__ import annotations

import contextlib
import json
import subprocess
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Protocol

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
# An argument agent-worktrees does not know (argparse's usage exit).
_USAGE = 2
# Embody's stable refusal code when the worktree's head is no longer the expected one.
_HEAD_CHANGED = "head-changed"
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
    """One worktree's hosted Copilot session, as quiesce found it.

    ``session_id`` is the conversation the worktree hosted: the invoking session's
    own, or the one conversation a live session lock named; ``None`` when no
    single conversation could be identified. ``head`` is the worktree's durable
    head, the conversation ``embody --resume-head`` resumes. Only a session whose
    conversation is its head relaunches without the operator.
    """

    project: str
    worktree_id: str
    path: str
    session_id: str | None
    invoker: bool = False
    # False when the multiplexer could not be observed and its last known state was used.
    observed: bool = True
    head: str | None = None
    live: tuple[str, ...] = ()

    @property
    def mux(self) -> str:
        return "wt-" + self.worktree_id.replace(".", "_")

    @property
    def exact(self) -> bool:
        """Whether resuming the head resumes this session's own conversation."""
        return bool(self.session_id) and self.session_id == self.head

    def record(self) -> dict[str, Any]:
        return {
            "project": self.project, "worktreeId": self.worktree_id, "path": self.path,
            "sessionId": self.session_id, "mux": self.mux, "invoker": self.invoker,
            "observed": self.observed, "head": self.head, "liveSessionIds": list(self.live),
        }

    @classmethod
    def from_record(cls, value: Mapping[str, Any]) -> HostedSession:
        session, head = value.get("sessionId"), value.get("head")
        return cls(
            project=str(value["project"]), worktree_id=str(value["worktreeId"]),
            path=str(value.get("path") or ""),
            session_id=str(session) if session else None,
            invoker=bool(value.get("invoker")), observed=bool(value.get("observed", True)),
            head=str(head) if head else None, live=tuple(_strings(value.get("liveSessionIds"))),
        )

    def ambiguity(self) -> str | None:
        """Why resuming the head might not resume this session's conversation, if so."""
        if self.exact:
            return None
        if not self.session_id:
            held = (f"several conversations held live session locks ({', '.join(self.live)})"
                    if self.live else "no live session lock named its conversation")
            return f"the hosted conversation could not be identified: {held}"
        return (f"the hosted conversation {self.session_id} is not the worktree's head "
                f"({self.head or 'none'}), so a head resume would resume another one")

    def manual(self) -> str:
        """The command an operator runs to resume this session by hand.

        Its head with the launch profile saved for it, refused unless that head is
        still this conversation; by id when the head is another conversation.
        """
        if self.exact:
            return self._embody("--resume-head", f"--expect-head {self.session_id}")
        return self.by_id()

    def by_id(self) -> str:
        """Resume this session's own conversation once it is no longer the head.

        Embody replays a saved launch profile only for the head it resumes, so this
        one starts under whichever profile the worktree's policy selects. With no
        identified conversation, only the head can be named.
        """
        if not self.session_id:
            return self._embody("--resume-head")
        return self._embody(f"--copilot-arg=--resume={self.session_id}")

    def _embody(self, *resume: str) -> str:
        return " ".join([
            "agent-worktrees", "--project", self.project, "embody",
            "--worktree-id", self.worktree_id, *resume,
        ])


def _open_log(path: Path) -> BinaryIO:
    path.parent.mkdir(parents=True, exist_ok=True)
    return path.open("ab")


class _Log:
    """One call's diagnostic log, best effort.

    A log that cannot be opened, written, flushed or closed is dropped: the log
    never decides a call's result or whether its process custody is kept.
    """

    def __init__(self, path: Path) -> None:
        self._stream: BinaryIO | None = None
        with contextlib.suppress(OSError, ValueError):
            self._stream = _open_log(path)

    def write(self, text: str) -> None:
        if self._stream is not None:
            with contextlib.suppress(OSError, ValueError):
                self._stream.write(text.encode("utf-8", errors="replace"))
                self._stream.flush()

    def sink(self) -> BinaryIO | int:
        """Standard error for a child process: this log while it is usable, else nowhere."""
        if self._stream is not None:
            with contextlib.suppress(OSError, ValueError):
                self._stream.flush()
                self._stream.fileno()
                return self._stream
        return subprocess.DEVNULL

    def close(self) -> None:
        if self._stream is not None:
            with contextlib.suppress(OSError, ValueError):
                self._stream.close()


def run_captured(
    argv: Sequence[str], env: Mapping[str, str], timeout: float, log: Path, *,
    durable: bool = False,
) -> tuple[int, str]:
    """Run one ``agent-worktrees`` call headless: its exit code and standard output.

    The command line and its standard error are appended to ``log`` when it can
    be written. Unless ``durable``, the call runs as an owned process tree that a
    timeout ends whole.
    """
    diagnostics = _Log(log)
    try:
        diagnostics.write(f"$ {' '.join(argv)}\n")
        if durable:
            return _run_durable(argv, env, timeout, diagnostics)
        return _run_owned(argv, env, timeout, diagnostics)
    finally:
        diagnostics.close()


def _run_owned(
    argv: Sequence[str], env: Mapping[str, str], timeout: float, log: _Log,
) -> tuple[int, str]:
    from agent_procutil.owned_process import OwnedCleanupError, run_installation_owned

    try:
        completed = run_installation_owned(
            list(argv), timeout=timeout, max_stdout_bytes=_MAX_OUTPUT,
            max_stderr_bytes=_MAX_OUTPUT, env=dict(env),
        )
    except OwnedCleanupError as error:
        return _settle(error, log)
    except subprocess.TimeoutExpired:
        log.write(f"timed out after {timeout:.0f}s; its process tree was ended\n")
        return _TIMED_OUT, ""
    except (OSError, RuntimeError) as error:
        log.write(f"{type(error).__name__}: {error}\n")
        return _UNLAUNCHABLE, ""
    except (subprocess.SubprocessError, ValueError) as error:
        log.write(f"{type(error).__name__}: {error}\n")
        return 1, ""
    log.write(str(completed.stderr or ""))
    return completed.returncode, str(completed.stdout or "")


def _settle(error: Any, log: _Log) -> tuple[int, str]:
    """An owned call whose process tree could not be confirmed ended: retry its cleanup.

    Its output is lost either way. Settled, the call failed with an unknown
    outcome. Unsettled, its tree may still act (a stop may yet end the session it
    was asked to), so its custody is kept and the call reports ``_UNSETTLED``.
    """
    log.write(f"its process tree could not be confirmed ended: {_diagnostics(error)}\n")
    try:
        error.retry_cleanup(deadline=time.monotonic() + CLEANUP_RETRY_S)
    except Exception as failure:  # noqa: BLE001 - its custody is kept whatever the cause
        _held.append(error)
        log.write(f"retrying its cleanup failed: {type(failure).__name__}: {failure}\n")
        return _UNSETTLED, ""
    log.write("its process tree ended on a cleanup retry; its outcome is unknown\n")
    return 1, ""


def _diagnostics(error: Any) -> str:
    try:
        return json.dumps(error.diagnostics.public_fields(), sort_keys=True, default=str)
    except Exception:  # noqa: BLE001 - a diagnostic never decides the call's custody
        return "unavailable"


def _run_durable(
    argv: Sequence[str], env: Mapping[str, str], timeout: float, log: _Log,
) -> tuple[int, str]:
    import agent_procutil

    try:
        completed = subprocess.run(
            list(argv), env=dict(env), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=log.sink(), timeout=timeout, check=False, **agent_procutil.no_window_kwargs(),
        )
    except subprocess.TimeoutExpired:
        log.write(f"timed out after {timeout:.0f}s; the launch may still complete\n")
        return _TIMED_OUT, ""
    except OSError as error:
        log.write(f"{type(error).__name__}: {error}\n")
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
    # The running conversation, not the durable head: a worktree whose head is one
    # conversation can host another, and resuming the head would not bring it back.
    invoker = bool(owner) and (owner in live or (owner == last and not live))
    session = owner if invoker else (live[0] if len(live) == 1 else None)
    return HostedSession(
        project=project, worktree_id=worktree, path=str(row.get("path") or ""),
        session_id=session, invoker=invoker, observed=observed, head=last, live=tuple(live),
    )


class ListUnsettled(RuntimeError):
    """A list whose process tree could not be confirmed ended: it may still write state."""


def discover(
    home: Path, projects: Iterable[str], owner: str | None, capture: Capture, log: Path,
) -> tuple[list[HostedSession], list[str]]:
    """Every hosted session of ``projects``, and the projects that could not be listed.

    A project that cannot be listed is reported, not fatal: its sessions still
    hold migrated state, so the drain waits for them. A list that may still run
    raises ``ListUnsettled``: it can write project state, and the drain does not
    wait for this process's own descendants.
    """
    found: dict[str, HostedSession] = {}
    errors: list[str] = []
    for project in dict.fromkeys(projects):
        arguments = ["--project", project, "list", "--json", "--mux-details"]
        try:
            code, value = _call(home, arguments, capture, LIST_TIMEOUT_S, log)
        except RuntimeError as error:
            return [], [str(error)]
        if code == _UNSETTLED:
            raise ListUnsettled(
                f"'agent-worktrees --project {project} list' could not be confirmed ended "
                "and may still write project state"
            )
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
    still run elsewhere, and embody refuses to resume a head while it does.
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


def relaunch(
    home: Path, sessions: Sequence[HostedSession], capture: Capture, log: Path, *,
    stopped: Iterable[str], prompt: str | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Relaunch each session through the selected footprint: ``(relaunched, failed)``.

    Only a session whose hosted conversation was its worktree's head relaunches:
    it resumes that head, the resume that replays the launch profile saved for the
    conversation, with ``--expect-head`` so embody starts nothing unless the head
    is still that conversation, checked again under its launch admission (the head
    can advance once maintenance is released). Embody also refuses a head still
    running elsewhere, as after a stop that was not confirmed. Any other session is
    left for the operator with the command that resumes its own conversation.
    ``prompt`` is the invoker's next turn.
    """
    confirmed = set(stopped)
    relaunched: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    for session in sessions:
        entry: dict[str, Any] = {"worktreeId": session.worktree_id, "sessionId": session.session_id,
                                 "stopConfirmed": session.worktree_id in confirmed}
        ambiguity = session.ambiguity()
        if ambiguity is not None or not session.session_id:
            entry.update(error=f"not relaunched: {ambiguity}", manual=session.manual())
            failed.append(entry)
            continue
        arguments = [
            "--project", session.project, "embody", "--worktree-id", session.worktree_id,
            "--resume-head", "--expect-head", session.session_id,
            "--verify-timeout", str(VERIFY_TIMEOUT_S), "--json",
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
        manual = session.manual()
        if code == _TIMED_OUT:
            # The launch runs on past the launcher, so it may yet bring the session up.
            entry.update(uncertain=True, project=session.project)
            reason = (
                f"embody did not answer within {RELAUNCH_TIMEOUT_S:.0f}s and may still "
                f"complete: check 'agent-worktrees --project {session.project} list' "
                "before resuming by hand"
            )
        elif payload.get("code") == _HEAD_CHANGED:
            # The head advanced: resuming it would resume another conversation.
            manual = session.by_id()
        elif code == _USAGE and value is None:
            # An agent-worktrees without --expect-head cannot resume the head exactly.
            reason = (f"{reason}: the selected agent-worktrees may not support --expect-head, "
                      "so the head was not resumed")
            manual = session.by_id()
        entry.update({"error": reason, "manual": manual})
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
