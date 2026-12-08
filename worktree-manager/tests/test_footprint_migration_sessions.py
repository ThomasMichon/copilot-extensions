"""Hosted sessions across footprint migrate: discover, stop and relaunch.

Every call goes to a fake ``agent-worktrees`` launcher in an isolated HOME,
answered by a recorded host, so no real session or multiplexer is touched.
"""
from __future__ import annotations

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
        # The head each worktree's ``embody --dry-run`` reports.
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
        if verb == "list":
            reply: Any = self.rows.get(project, [])
        elif verb == "restart":
            reply = {"ok": True, "method": "graceful", "had_session": True}
        elif "--dry-run" in arguments:
            verb = "preview"
            reply = {"ok": True, "dry_run": True, "would": "create",
                     "resume_session": self.heads.get(arguments[4])}
        else:
            reply = {"ok": True, "created": True, "session": "wt-" + arguments[4],
                     "resume_session": self.heads.get(arguments[4])}
        key = (verb, arguments[3] if verb == "restart" else (arguments[4] if verb != "list" else ""))
        reply = self.replies.get(key, reply)
        return self.codes.get(key, 0), json.dumps(reply)


def row(worktree: str, **fields: Any) -> dict[str, Any]:
    return {"id": worktree, "path": f"/w/{worktree}", **fields}


def test_discover_records_hosted_sessions_with_the_invoker_last(home: Path) -> None:
    install_worktrees_launcher(home)
    host = Host({
        "demo": {"worktrees": [
            row("a1", mux_session="wt-a1", last_session_id="mine", live_session_ids=["mine"]),
            row("b2", mux_session="wt-b2", last_session_id="old", live_session_ids=["live-b2"]),
            row("c3", mux_session=None, last_session_id="idle"),
            row("d4", mux_session=None, mux_observation_unavailable=True,
                mux_last_known={"present": True}, live_session_ids=["live-d4"]),
        ]},
        "other": [row("e5", mux_session="wt-e5", live_session_ids=["live-e5"])],
    })

    found, errors = sessions.discover(home, ["demo", "other", "demo"], "mine", host.capture,
                                      home / "sessions.log")

    assert errors == []
    assert [(s.worktree_id, s.session_id, s.invoker, s.observed) for s in found] == [
        ("b2", "old", False, True), ("d4", "live-d4", False, False),
        ("e5", "live-e5", False, True), ("a1", "mine", True, True),
    ]
    assert [call[:3] for call in host.calls] == [
        ["--project", "demo", "list"], ["--project", "other", "list"],
    ]
    # The relaunch must not inherit this session's identity or pinned roots.
    assert all("COPILOT_AGENT_SESSION_ID" not in env for env in host.environments)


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
    found = [HostedSession("demo", "a1", "/w/a1", "s1"), HostedSession("demo", "b2", "/w/b2", "s2")]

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
    found = [HostedSession("demo", "a1", "/w/a1", "s1"), HostedSession("demo", "b2", "/w/b2", "s2")]

    results, failures = sessions.stop(home, found, host.capture, home / "log")

    assert failures == []
    assert [(entry["worktreeId"], entry["ok"], entry["confirmed"]) for entry in results] == [
        ("a1", True, False), ("b2", True, True),
    ]
    # A stop is run as an owned process tree, never as a durable launch.
    assert host.durable == [False, False]


def test_relaunch_resumes_each_head_once_a_dry_run_shows_it_is_the_recorded_one(
    home: Path,
) -> None:
    install_worktrees_launcher(home)
    host = Host()
    host.heads.update(a1="s1", c3="mine")
    found = [
        HostedSession("demo", "a1", "/w/a1", "s1"),
        HostedSession("demo", "b2", "/w/b2", "s2"),
        HostedSession("demo", "c3", "/w/c3", "mine", invoker=True),
    ]

    relaunched, failed = sessions.relaunch(
        home, found, host.capture, home / "log", stopped=["a1", "c3"], prompt="read status",
    )

    assert failed == []
    preview = ["--resume-head", "--dry-run", "--json"]
    assert [call[3:] for call in host.calls] == [
        ["--worktree-id", "a1", *preview],
        ["--worktree-id", "a1", "--resume-head", "--verify-timeout", "30", "--json"],
        # Its stop was not confirmed, so the conversation may still run: embody refuses
        # the head while it does, and no dry run is needed.
        ["--worktree-id", "b2", "--resume-head", "--verify-timeout", "30", "--json"],
        ["--worktree-id", "c3", *preview],
        ["--worktree-id", "c3", "--resume-head", "--verify-timeout", "30", "--json",
         "--seed", "read status"],
    ]
    assert [entry["resumed"] for entry in relaunched] == ["session", "head", "session"]
    assert [entry["resumedSession"] for entry in relaunched] == ["s1", None, "mine"]
    # A dry run is an owned call; a relaunch starts a multiplexer session that must
    # outlive the call.
    assert host.durable == [False, True, True, False, True]


def test_a_head_that_is_not_the_recorded_session_is_not_relaunched(home: Path) -> None:
    install_worktrees_launcher(home)
    host = Host()
    # a1's head moved to another conversation, a2 has none, a3's dry run fails, and
    # a4 is already live again, so embody would report it rather than launch.
    host.heads.update(a1="newer", a2=None)
    host.codes[("preview", "a3")] = 2
    host.replies[("preview", "a3")] = {"ok": False, "error": "record not found"}
    host.replies[("preview", "a4")] = {"ok": True, "dry_run": True, "would": "resume",
                                       "resume_session": None}
    found = [HostedSession("demo", name, f"/w/{name}", "s" + name[-1])
             for name in ("a1", "a2", "a3", "a4")]

    relaunched, failed = sessions.relaunch(
        home, found, host.capture, home / "log", stopped=["a1", "a2", "a3", "a4"], prompt=None,
    )

    assert [call[4] for call in host.calls if "--dry-run" not in call] == ["a4"]
    assert [entry["worktreeId"] for entry in relaunched] == ["a4"]
    assert [(entry["worktreeId"], entry["manual"]) for entry in failed] == [
        # Resuming that conversation by id skips the launch profile saved for it.
        ("a1", "agent-worktrees --project demo embody --worktree-id a1 --copilot-arg=--resume=s1"),
        ("a2", "agent-worktrees --project demo embody --worktree-id a2 --copilot-arg=--resume=s2"),
        ("a3", "agent-worktrees --project demo embody --worktree-id a3 --resume-head"),
    ]
    assert "would resume conversation newer, not the recorded s1" in failed[0]["error"]
    assert "would resume a fresh conversation, not the recorded s2" in failed[1]["error"]
    assert failed[2]["error"] == "embody --dry-run: record not found"


def test_a_failed_relaunch_names_the_manual_resume(home: Path) -> None:
    install_worktrees_launcher(home)
    host = Host()
    host.heads["a1"] = "s1"
    host.codes[("embody", "a1")] = 3
    host.codes[("embody", "b2")] = 3
    found = [HostedSession("demo", "a1", "/w/a1", "s1"), HostedSession("demo", "b2", "/w/b2", "s2")]

    relaunched, failed = sessions.relaunch(
        home, found, host.capture, home / "log", stopped=["a1"], prompt=None,
    )

    assert relaunched == []
    assert [entry["manual"] for entry in failed] == [
        "agent-worktrees --project demo embody --worktree-id a1 --resume-head",
        "agent-worktrees --project demo embody --worktree-id b2 --resume-head",
    ]


def test_a_relaunch_that_times_out_is_reported_as_uncertain(home: Path) -> None:
    install_worktrees_launcher(home)
    host = Host()
    host.heads["a1"] = "s1"
    host.codes[("embody", "a1")] = 124
    found = [HostedSession("demo", "a1", "/w/a1", "s1")]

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
    found = [HostedSession("demo", "a.1", "/w/a", None, invoker=True, observed=False)]

    sessions.write_record(tmp_path, found, errors=["x"], stopped=[{"worktreeId": "a.1"}])

    assert sessions.read_record(tmp_path) == found
    assert found[0].mux == "wt-a_1"
    value = json.loads(sessions.record_path(tmp_path).read_text(encoding="utf-8"))
    assert value["errors"] == ["x"] and value["stopped"] == [{"worktreeId": "a.1"}]
