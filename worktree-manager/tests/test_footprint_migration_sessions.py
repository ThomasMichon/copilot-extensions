"""Hosted sessions across footprint migrate: discover, stop and relaunch.

Every call goes to a fake ``agent-worktrees`` launcher in an isolated HOME,
answered by a recorded host, so no real session or multiplexer is touched.
"""
from __future__ import annotations

import json
import os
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

    def capture(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float, log: Path,
    ) -> tuple[int, str]:
        index = next(i for i, arg in enumerate(argv) if Path(arg).stem == "agent-worktrees")
        arguments = list(argv[index + 1:])
        self.calls.append(arguments)
        self.environments.append(dict(env))
        project, verb = arguments[1], arguments[2]
        if verb == "list":
            reply: Any = self.rows.get(project, [])
        elif verb == "restart":
            reply = {"ok": True, "method": "graceful", "had_session": True}
        else:
            reply = {"ok": True, "created": True, "session": "wt-" + arguments[4]}
        key = (verb, arguments[3] if verb == "restart" else (arguments[4] if verb == "embody" else ""))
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


def test_relaunch_resumes_confirmed_sessions_and_seeds_the_invoker(home: Path) -> None:
    install_worktrees_launcher(home)
    host = Host()
    found = [
        HostedSession("demo", "a1", "/w/a1", "s1"),
        HostedSession("demo", "b2", "/w/b2", "s2"),
        HostedSession("demo", "c3", "/w/c3", "mine", invoker=True),
    ]

    relaunched, failed = sessions.relaunch(
        home, found, host.capture, home / "log", stopped=["a1", "c3"], prompt="read status",
    )

    assert failed == []
    assert [call[3:] for call in host.calls] == [
        ["--worktree-id", "a1", "--copilot-arg=--resume=s1", "--verify-timeout", "30", "--json"],
        # Its stop was not confirmed, so the conversation may still run: resume the head.
        ["--worktree-id", "b2", "--resume-head", "--verify-timeout", "30", "--json"],
        ["--worktree-id", "c3", "--copilot-arg=--resume=mine", "--verify-timeout", "30", "--json",
         "--seed", "read status"],
    ]
    assert [entry["resumed"] for entry in relaunched] == ["session", "head", "session"]


def test_a_failed_relaunch_names_the_manual_resume(home: Path) -> None:
    install_worktrees_launcher(home)
    host = Host()
    host.codes[("embody", "a1")] = 3
    host.codes[("embody", "b2")] = 3
    found = [HostedSession("demo", "a1", "/w/a1", "s1"), HostedSession("demo", "b2", "/w/b2", "s2")]

    relaunched, failed = sessions.relaunch(
        home, found, host.capture, home / "log", stopped=["a1"], prompt=None,
    )

    assert relaunched == []
    assert [entry["manual"] for entry in failed] == [
        "agent-worktrees --project demo embody --worktree-id a1 --copilot-arg=--resume=s1",
        "agent-worktrees --project demo embody --worktree-id b2 --resume-head",
    ]


def test_the_record_round_trips(tmp_path: Path) -> None:
    found = [HostedSession("demo", "a.1", "/w/a", None, invoker=True, observed=False)]

    sessions.write_record(tmp_path, found, errors=["x"], stopped=[{"worktreeId": "a.1"}])

    assert sessions.read_record(tmp_path) == found
    assert found[0].mux == "wt-a_1"
    value = json.loads(sessions.record_path(tmp_path).read_text(encoding="utf-8"))
    assert value["errors"] == ["x"] and value["stopped"] == [{"worktreeId": "a.1"}]
