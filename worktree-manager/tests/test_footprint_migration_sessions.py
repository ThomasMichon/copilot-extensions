"""Hosted sessions across footprint migrate: discover, stop and relaunch.

Every call goes to a fake ``agent-worktrees`` launcher in an isolated HOME,
answered by a recorded host, so no real session or multiplexer is touched.
"""
from __future__ import annotations

import io
import json
import os
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from _footprint_migration_fixtures import isolate_home, write

from worktree_manager import footprint_migration_services as services
from worktree_manager import footprint_migration_sessions as sessions
from worktree_manager.footprint_migration_sessions import HostedSession


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return isolate_home(tmp_path, monkeypatch)


def install_worktrees_launcher(home: Path) -> Path:
    name = "agent-worktrees.cmd" if os.name == "nt" else "agent-worktrees"
    return write(services.bin_dir(home) / name, "fake\n")


class Host:
    """Answers ``agent-worktrees`` calls from a table of listed rows and exit codes."""

    def __init__(self, rows: Mapping[str, Any] | None = None) -> None:
        self.rows = dict(rows or {})
        self.calls: list[list[str]] = []
        self.environments: list[dict[str, str]] = []
        self.codes: dict[tuple[str, str], int] = {}
        self.replies: dict[tuple[str, str], Any] = {}
        self.durable: list[bool] = []
        # Each worktree's head when embody resolves it; embody refuses another
        # ``--expect-head`` as agent-worktrees does.
        self.heads: dict[str, str | None] = {}

    def capture(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float, log: Path, *,
        durable: bool = False,
    ) -> tuple[int, str]:
        index = next(i for i, arg in enumerate(argv) if Path(arg).stem == "agent-worktrees")
        arguments = list(argv[index + 1:])
        self.calls.append(arguments)
        self.durable.append(durable)
        self.environments.append(dict(env))
        project, verb = arguments[1], arguments[2]
        key = (verb, arguments[3] if verb == "restart" else (arguments[4] if verb != "list" else ""))
        code = 0
        if verb == "list":
            reply: Any = self.rows.get(project, [])
        elif verb == "restart":
            reply = {"ok": True, "method": "graceful", "had_session": True}
        else:
            head = self.heads.get(arguments[4])
            expected = arguments[arguments.index("--expect-head") + 1]
            reply = {"ok": True, "created": True, "session": "wt-" + arguments[4],
                     "resume_session": head}
            if expected != head:
                code, reply = 3, {"ok": False, "code": "head-changed", "error": (
                    f"embody would resume head session {head}, not the expected head "
                    f"{expected}; nothing was started")}
        reply = self.replies.get(key, reply)
        return self.codes.get(key, code), json.dumps(reply)


def row(worktree: str, **fields: Any) -> dict[str, Any]:
    return {"id": worktree, "path": f"/w/{worktree}", **fields}


def exact(worktree: str, session: str, **fields: Any) -> HostedSession:
    """A session whose hosted conversation is its worktree's head."""
    return HostedSession("demo", worktree, f"/w/{worktree}", session, head=session, **fields)


def test_discover_records_the_hosted_conversation_with_the_invoker_last(home: Path) -> None:
    install_worktrees_launcher(home)
    host = Host({
        "demo": {"worktrees": [
            row("a1", mux_session="wt-a1", last_session_id="mine", live_session_ids=["mine"]),
            row("b2", mux_session="wt-b2", last_session_id="old", live_session_ids=["live-b2"]),
            row("c3", mux_session=None, last_session_id="idle"),
            row("d4", mux_session=None, mux_observation_unavailable=True,
                mux_last_known={"present": True}, live_session_ids=["live-d4"]),
            row("f6", mux_session="wt-f6", last_session_id="h6", live_session_ids=["x6", "y6"]),
        ]},
        "other": [row("e5", mux_session="wt-e5", last_session_id="live-e5",
                      live_session_ids=["live-e5"])],
    })

    found, errors = sessions.discover(home, ["demo", "other", "demo"], "mine", host.capture,
                                      home / "sessions.log")

    assert errors == []
    # The running conversation is recorded, not the durable head: b2's head is one
    # conversation while it hosts another, and f6 hosts more than one.
    assert [(s.worktree_id, s.session_id, s.head, s.invoker, s.observed, s.exact)
            for s in found] == [
        ("b2", "live-b2", "old", False, True, False),
        ("d4", "live-d4", None, False, False, False),
        ("f6", None, "h6", False, True, False),
        ("e5", "live-e5", "live-e5", False, True, True),
        ("a1", "mine", "mine", True, True, True),
    ]
    assert found[2].live == ("x6", "y6")
    assert [call[:3] for call in host.calls] == [
        ["--project", "demo", "list"], ["--project", "other", "list"],
    ]
    # The relaunch must not inherit this session's identity or pinned roots.
    assert all("COPILOT_AGENT_SESSION_ID" not in env for env in host.environments)


def test_discover_stops_on_a_list_that_may_still_run(home: Path) -> None:
    install_worktrees_launcher(home)
    host = Host({"demo": [row("a1", mux_session="wt-a1")]})
    # The list's process tree could not be confirmed ended: it may still write state.
    host.codes[("list", "")] = 125
    host.replies[("list", "")] = None

    with pytest.raises(sessions.ListUnsettled, match="--project demo list' could not be"):
        sessions.discover(home, ["demo", "other"], None, host.capture, home / "log")

    assert len(host.calls) == 1


def test_discover_reports_a_project_it_cannot_list(home: Path) -> None:
    install_worktrees_launcher(home)
    host = Host({"good": [row("a1", mux_session="wt-a1")]})
    host.codes[("list", "")] = 2

    found, errors = sessions.discover(home, ["bad"], None, host.capture, home / "log")

    assert found == []
    assert errors == ["bad: list exited 2"]


def test_discover_without_a_launcher_reports_it(home: Path) -> None:
    host = Host()

    found, errors = sessions.discover(home, ["demo"], None, host.capture, home / "log")

    assert (found, errors) == ([], ["no global agent-worktrees launcher"])
    assert host.calls == []


def test_stop_uses_the_pickers_graceful_stop_and_reports_failures(home: Path) -> None:
    install_worktrees_launcher(home)
    host = Host()
    host.codes[("restart", "b2")] = 1
    host.replies[("restart", "b2")] = {"ok": False, "error": "pane would not quit"}
    found = [exact("a1", "s1"), exact("b2", "s2")]

    results, failures = sessions.stop(home, found, host.capture, home / "log")

    assert host.calls == [
        ["--project", "demo", "restart", "a1", "--json", "--settle-timeout", "60"],
        ["--project", "demo", "restart", "b2", "--json", "--settle-timeout", "60"],
    ]
    assert [(entry["worktreeId"], entry["ok"]) for entry in results] == [("a1", True), ("b2", False)]
    assert results[0]["method"] == "graceful"
    assert failures == ["b2: pane would not quit"]


def test_a_stop_that_found_no_session_is_not_confirmed(home: Path) -> None:
    install_worktrees_launcher(home)
    host = Host()
    # restart answers ok when there was nothing to stop, as when the multiplexer is gone.
    host.replies[("restart", "a1")] = {"ok": True, "method": "none", "had_session": False}
    found = [exact("a1", "s1"), exact("b2", "s2")]

    results, failures = sessions.stop(home, found, host.capture, home / "log")

    assert failures == []
    assert [(entry["worktreeId"], entry["ok"], entry["confirmed"]) for entry in results] == [
        ("a1", True, False), ("b2", True, True),
    ]
    # A stop is run as an owned process tree, never as a durable launch.
    assert host.durable == [False, False]


def test_relaunch_resumes_each_head_only_while_it_is_the_hosted_conversation(
    home: Path,
) -> None:
    install_worktrees_launcher(home)
    host = Host()
    host.heads.update(a1="s1", b2="s2", c3="mine")
    found = [exact("a1", "s1"), exact("b2", "s2"), exact("c3", "mine", invoker=True)]

    relaunched, failed = sessions.relaunch(
        home, found, host.capture, home / "log", stopped=["a1", "c3"], prompt="read status",
    )

    assert failed == []
    launch = ["--verify-timeout", "30", "--json"]
    # Embody checks the expected head under its launch admission, and refuses a
    # head still running elsewhere, as b2's may after a stop that was not confirmed.
    assert [call[3:] for call in host.calls] == [
        ["--worktree-id", "a1", "--resume-head", "--expect-head", "s1", *launch],
        ["--worktree-id", "b2", "--resume-head", "--expect-head", "s2", *launch],
        ["--worktree-id", "c3", "--resume-head", "--expect-head", "mine", *launch,
         "--seed", "read status"],
    ]
    assert [entry["stopConfirmed"] for entry in relaunched] == [True, False, True]
    assert [entry["resumedSession"] for entry in relaunched] == ["s1", "s2", "mine"]
    # A relaunch starts a multiplexer session that must outlive the call.
    assert host.durable == [True, True, True]


def test_a_session_that_is_not_its_head_is_left_for_the_operator(home: Path) -> None:
    install_worktrees_launcher(home)
    host = Host()
    host.heads.update(a1="old", a2="h2", a3=None)
    found = [
        # a1 hosted s1 while its head was another conversation; a2 hosted several;
        # a3's conversation was not named by any live session lock.
        HostedSession("demo", "a1", "/w/a1", "s1", head="old", live=("s1",)),
        HostedSession("demo", "a2", "/w/a2", None, head="h2", live=("x", "y")),
        HostedSession("demo", "a3", "/w/a3", None),
    ]

    relaunched, failed = sessions.relaunch(
        home, found, host.capture, home / "log", stopped=["a1", "a2", "a3"], prompt=None,
    )

    assert relaunched == [] and host.calls == []
    assert [(entry["worktreeId"], entry["manual"]) for entry in failed] == [
        ("a1", "agent-worktrees --project demo embody --worktree-id a1 --copilot-arg=--resume=s1"),
        ("a2", "agent-worktrees --project demo embody --worktree-id a2 --resume-head"),
        ("a3", "agent-worktrees --project demo embody --worktree-id a3 --resume-head"),
    ]
    assert "the hosted conversation s1 is not the worktree's head (old)" in failed[0]["error"]
    assert "several conversations held live session locks (x, y)" in failed[1]["error"]
    assert "no live session lock named its conversation" in failed[2]["error"]


def test_a_head_that_advanced_before_the_launch_resumes_by_id(home: Path) -> None:
    install_worktrees_launcher(home)
    host = Host()
    # Maintenance was released: another session advanced a1's head before embody ran.
    host.heads["a1"] = "newer"
    found = [exact("a1", "s1", invoker=True)]

    relaunched, failed = sessions.relaunch(
        home, found, host.capture, home / "log", stopped=["a1"], prompt="read status",
    )

    assert relaunched == []
    assert "not the expected head s1" in failed[0]["error"]
    # Resuming that conversation by id skips the launch profile saved for it.
    assert failed[0]["manual"] == (
        "agent-worktrees --project demo embody --worktree-id a1 --copilot-arg=--resume=s1"
    )


@pytest.mark.parametrize("refusal", [
    # A conversation with a saved launch profile: the head advanced after embody selected it.
    "Head changed after profile selection; refresh before resuming in a different context",
    "Head changed during startup preparation; inspect staged text before retrying",
])
def test_every_head_change_refusal_resumes_by_id(home: Path, refusal: str) -> None:
    install_worktrees_launcher(home)
    host = Host()
    host.heads["a1"] = "s1"
    host.codes[("embody", "a1")] = 3
    host.replies[("embody", "a1")] = {"error": refusal, "code": "head-changed"}
    found = [exact("a1", "s1")]

    relaunched, failed = sessions.relaunch(
        home, found, host.capture, home / "log", stopped=["a1"], prompt=None,
    )

    assert relaunched == []
    assert failed[0]["error"] == refusal
    # Repeating --expect-head s1 would keep refusing: the head is no longer s1.
    assert failed[0]["manual"] == (
        "agent-worktrees --project demo embody --worktree-id a1 --copilot-arg=--resume=s1"
    )


def test_an_agent_worktrees_without_expect_head_resumes_by_id(home: Path) -> None:
    install_worktrees_launcher(home)
    host = Host()
    host.heads["a1"] = "s1"
    # An older agent-worktrees rejects the option as a usage error, printing no JSON.
    host.codes[("embody", "a1")] = 2
    host.replies[("embody", "a1")] = None
    found = [exact("a1", "s1")]

    relaunched, failed = sessions.relaunch(
        home, found, host.capture, home / "log", stopped=["a1"], prompt=None,
    )

    assert relaunched == []
    assert "may not support --expect-head, so the head was not resumed" in failed[0]["error"]
    assert failed[0]["manual"] == (
        "agent-worktrees --project demo embody --worktree-id a1 --copilot-arg=--resume=s1"
    )


def test_a_failed_relaunch_names_the_manual_resume(home: Path) -> None:
    install_worktrees_launcher(home)
    host = Host()
    host.heads.update(a1="s1", b2="s2")
    host.codes[("embody", "a1")] = 3
    host.codes[("embody", "b2")] = 3
    found = [exact("a1", "s1"), exact("b2", "s2")]

    relaunched, failed = sessions.relaunch(
        home, found, host.capture, home / "log", stopped=["a1"], prompt=None,
    )

    assert relaunched == []
    assert [entry["manual"] for entry in failed] == [
        "agent-worktrees --project demo embody --worktree-id a1 --resume-head --expect-head s1",
        "agent-worktrees --project demo embody --worktree-id b2 --resume-head --expect-head s2",
    ]


def test_a_relaunch_that_times_out_is_reported_as_uncertain(home: Path) -> None:
    install_worktrees_launcher(home)
    host = Host()
    host.heads["a1"] = "s1"
    host.codes[("embody", "a1")] = 124
    found = [exact("a1", "s1")]

    relaunched, failed = sessions.relaunch(
        home, found, host.capture, home / "log", stopped=["a1"], prompt=None,
    )

    assert relaunched == []
    assert failed[0]["uncertain"] is True
    assert "may still complete" in failed[0]["error"]
    assert "agent-worktrees --project demo list" in failed[0]["error"]


def test_a_stop_whose_end_is_unconfirmed_is_reported_unsettled(home: Path) -> None:
    install_worktrees_launcher(home)
    host = Host()
    host.codes[("restart", "a1")] = 125
    host.replies[("restart", "a1")] = None
    found = [HostedSession("demo", "a1", "/w/a1", "s1"), HostedSession("demo", "b2", "/w/b2", "s2")]

    results, failures = sessions.stop(home, found, host.capture, home / "log")

    assert [(entry["worktreeId"], entry.get("unsettled")) for entry in results] == [
        ("a1", True), ("b2", None),
    ]
    assert failures == [
        "a1: 'agent-worktrees --project demo restart a1' could not be confirmed ended "
        "and may still stop it",
    ]
    steps = [{"step": "quiesce", "result": {"sessions": {"unsettled": ["a1"]}}}]
    assert sessions.unsettled(steps) == ["a1"]


@pytest.mark.parametrize("settles", [True, False])
def test_an_owned_call_retries_cleanup_and_keeps_custody_it_cannot_settle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settles: bool,
) -> None:
    from agent_procutil import owned_process

    retries: list[float] = []

    def failing(*_args: Any, **_kwargs: Any) -> Any:
        raise owned_process.OwnedCleanupError(
            None, cleanup_retry=retries.append if settles else None,
        )

    monkeypatch.setattr(owned_process, "run_installation_owned", failing)
    monkeypatch.setattr(sessions, "_held", [])
    log = tmp_path / "calls.log"

    code, output = sessions.run_captured(["agent-worktrees"], {}, 5.0, log)

    logged = log.read_text(encoding="utf-8")
    assert "could not be confirmed ended" in logged
    if settles:
        # Its tree ended on the retry, but whether it acted first is unknown.
        assert (code, output, sessions._held) == (1, "", [])
        assert len(retries) == 1 and "outcome is unknown" in logged
    else:
        # Its exact custody is kept for this process's life, never dropped.
        assert (code, output) == (125, "")
        assert len(sessions._held) == 1
        assert isinstance(sessions._held[0], owned_process.OwnedCleanupError)
        assert "retrying its cleanup failed" in logged


class FailingLog(io.BytesIO):
    """A call log that fails as ``failure`` names once its command line is written."""

    def __init__(self, failure: str) -> None:
        super().__init__()
        self.failure = failure
        self.writes = 0

    def write(self, data: Any, /) -> int:
        self.writes += 1
        if self.failure == "write" and self.writes > 1:
            raise OSError("no space left on device")
        return super().write(data)

    def flush(self) -> None:
        if self.failure == "write" and self.writes > 1:
            raise OSError("no space left on device")

    def close(self) -> None:
        if self.failure == "close":
            self.failure = ""
            raise OSError("the log's volume went away")
        super().close()


@pytest.mark.parametrize("failure", ["open", "write", "close"])
def test_a_failing_log_never_drops_the_custody_of_an_unsettled_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    from agent_procutil import owned_process

    def failing(*_args: Any, **_kwargs: Any) -> Any:
        raise owned_process.OwnedCleanupError(None, cleanup_retry=None)

    log = tmp_path / "calls.log"
    original = Path.open

    def opening(path: Path, *args: Any, **kwargs: Any) -> Any:
        if path != log:
            return original(path, *args, **kwargs)
        if failure == "open":
            raise OSError("permission denied")
        return FailingLog(failure)

    monkeypatch.setattr(owned_process, "run_installation_owned", failing)
    monkeypatch.setattr(sessions, "_held", [])
    monkeypatch.setattr(Path, "open", opening)

    code, output = sessions.run_captured(["agent-worktrees"], {}, 5.0, log)

    # The call may still act, so it is reported unsettled and its custody kept.
    assert (code, output) == (125, "")
    assert len(sessions._held) == 1


@pytest.mark.parametrize("durable", [False, True])
def test_a_call_with_an_unusable_log_still_returns_its_output(
    tmp_path: Path, durable: bool,
) -> None:
    log = tmp_path / "calls.log"
    log.mkdir()
    script = "import sys; print('{\"ok\": true}'); sys.stderr.write('warned\\n'); sys.exit(3)"

    code, output = sessions.run_captured(
        [sys.executable, "-c", script], dict(os.environ), 60.0, log, durable=durable,
    )

    assert code == 3
    assert json.loads(output) == {"ok": True}


def test_a_timed_out_call_ends_its_whole_process_tree(tmp_path: Path) -> None:
    started, late = tmp_path / "started", tmp_path / "late"
    grandchild = (
        f"import pathlib, time; pathlib.Path({str(started)!r}).write_text('x'); "
        f"time.sleep(4); pathlib.Path({str(late)!r}).write_text('x')"
    )
    wrapper = (
        f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {grandchild!r}]); "
        "time.sleep(60)"
    )
    log = tmp_path / "calls.log"
    began = time.monotonic()

    code, output = sessions.run_captured([sys.executable, "-c", wrapper], dict(os.environ), 2.0, log)

    assert (code, output) == (124, "")
    assert "timed out" in log.read_text(encoding="utf-8")
    time.sleep(max(0.0, began + 7.0 - time.monotonic()))
    # The engine the launcher wrapped stopped with it, not just the wrapper.
    assert started.exists()
    assert not late.exists()


@pytest.mark.parametrize("durable", [False, True])
def test_a_call_returns_its_output_and_logs_its_errors(tmp_path: Path, durable: bool) -> None:
    log = tmp_path / "calls.log"
    script = "import sys; print('{\"ok\": true}'); sys.stderr.write('warned\\n'); sys.exit(3)"

    code, output = sessions.run_captured(
        [sys.executable, "-c", script], dict(os.environ), 60.0, log, durable=durable,
    )

    assert code == 3
    assert json.loads(output) == {"ok": True}
    assert "warned" in log.read_text(encoding="utf-8")


def test_the_record_round_trips(tmp_path: Path) -> None:
    found = [
        HostedSession("demo", "a.1", "/w/a", None, invoker=True, observed=False),
        HostedSession("demo", "b2", "/w/b", "s2", head="h2", live=("s2",)),
    ]

    sessions.write_record(tmp_path, found, errors=["x"], stopped=[{"worktreeId": "a.1"}])

    assert sessions.read_record(tmp_path) == found
    assert found[0].mux == "wt-a_1"
    value = json.loads(sessions.record_path(tmp_path).read_text(encoding="utf-8"))
    assert value["errors"] == ["x"] and value["stopped"] == [{"worktreeId": "a.1"}]
