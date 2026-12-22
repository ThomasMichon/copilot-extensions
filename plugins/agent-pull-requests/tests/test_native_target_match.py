"""Provider-scoped native target qualification and expected-target registration."""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests import __main__ as cli
from agent_pull_requests.watch_contract import Baseline, PRSnapshot
from agent_pull_requests.watch_daemon import WatchDaemon
from agent_pull_requests.watch_notification import ACKNOWLEDGED_NOTIFICATIONS
from agent_pull_requests.watch_provider import (
    NATIVE_SNAPSHOTS,
    NATIVE_TARGET_MATCH,
    decode_snapshot,
    qualify_native_target,
    target_id,
)
from agent_pull_requests.watch_registry import WatchKey, WatchRegistry
from agent_pull_requests.watch_writer import WatchWriter

_REPO = "Project Name/repo"
_ORG = "https://dev.azure.com/org"
_OTHER_ORG = "https://dev.azure.com/other"


def _snapshot(
    api_base: str | None, observed: str | None = None, revision: str = "f",
) -> PRSnapshot:
    observation: dict[str, Any] = {
        "schema": "agent-worktrees.pr-observation", "version": 1, "provider": "azure-devops",
        "repo": _REPO, "number": 7, "head_sha": "head", "complete": True, "errors": [],
        "votes": [], "approval_events": [], "discussions": [], "policies": [], "gates": [],
        "fingerprints": dict.fromkeys(
            ("votes", "approvals", "discussions", "policies", "gates"), revision,
        ),
    }
    if observed is not None:
        observation["api_base"] = observed
    data: dict[str, Any] = {
        "schema": "agent-worktrees.pr-snapshot", "version": 1, "provider": "azure-devops",
        "repo": _REPO, "pr": 7, "pr_state": "open", "merged": False, "head_sha": "head",
        "base_ref": "main", "mergeable": True, "checks_state": "pending", "title": "title",
        "draft": False, "observation": observation,
    }
    if api_base is not None:
        data["api_base"] = api_base
    return decode_snapshot(data, _REPO, 7)


def _expected(api_base: str) -> str:
    identity = ["azure-devops", api_base, _REPO, 7]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def _target(command: Path, expected: str) -> list[str]:
    return ["--repo", _REPO, "--number", "7", "--worktrees-command", str(command),
            "--expected-target-id", expected]


def _payload(command: Path) -> dict[str, Any]:
    return {"repo": _REPO, "number": 7, "worktrees_command": str(command),
            "expected_target_id": _expected(_ORG)}


def _subscribe(command: Path, expected: str) -> list[str]:
    return ["subscribe", *_target(command, expected), "--subscriber-id", "owner",
            "--acknowledged-notifications", "--notify-context", "legacy",
            "--notify-argv", "callback"]


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict[str, Any]]:
    code = cli.main(["watch", *argv, "--json"])
    result: dict[str, Any] = json.loads(capsys.readouterr().out)
    return code, result


@pytest.fixture
def command(tmp_path: Path) -> Path:
    path = tmp_path / "worktrees"
    path.touch()
    return path


@pytest.fixture
def endpoint() -> list[str | None]:
    """The endpoint the resident owner currently reads; tests reassign it."""
    return [_ORG]


@pytest.fixture
def daemon(
    endpoint: list[str | None], monkeypatch: pytest.MonkeyPatch,
) -> Iterator[WatchDaemon]:
    owner = WatchDaemon(
        fetch=lambda *_: PRSnapshot(), native_fetch=lambda *_: _snapshot(endpoint[0]),
    )
    monkeypatch.setattr(owner, "_ensure_poller", lambda *_: None)
    yield owner
    owner.close()


@pytest.fixture
def boots(daemon: WatchDaemon, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, bool]]:
    """Route CLI watch requests to ``daemon``, recording whether each may boot an owner."""
    calls: list[tuple[str, bool]] = []

    def request(kind: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        calls.append((kind, bool(kwargs.get("boot", True))))
        return daemon.compute(kind, payload)

    monkeypatch.setattr(cli, "_watch_request", request)
    return calls


def test_qualify_target_compares_the_owner_read_without_booting(
    command: Path, endpoint: list[str | None], daemon: WatchDaemon,
    boots: list[tuple[str, bool]], capsys: pytest.CaptureFixture[str],
) -> None:
    argv = ["qualify-target", *_target(command, _expected(_ORG))]
    assert _run(capsys, *argv) == (0, {
        "matched": True, "target_id": _expected(_ORG), "protocol": NATIVE_TARGET_MATCH,
    })
    assert boots == [("health", False), ("qualify_target", False)]
    endpoint[0] = _OTHER_ORG
    code, refused = _run(capsys, *argv)
    assert code == 1 and refused["matched"] is False
    assert refused["target_id"] == _expected(_OTHER_ORG)
    assert "does not match" in refused["error"]
    assert daemon.status()["registrations"] == []


@pytest.mark.parametrize("api_base", ["", None])
def test_qualify_target_rejects_a_read_without_an_endpoint(
    command: Path, endpoint: list[str | None], boots: list[tuple[str, bool]],
    capsys: pytest.CaptureFixture[str], api_base: str | None,
) -> None:
    endpoint[0] = api_base
    assert _run(capsys, "qualify-target", *_target(command, _expected(""))) == (1, {
        "matched": False, "error": "native ADO observation capability is unavailable",
    })


def test_qualify_target_rejects_a_conflicting_existing_binding(
    command: Path, endpoint: list[str | None], daemon: WatchDaemon,
    boots: list[tuple[str, bool]], capsys: pytest.CaptureFixture[str],
) -> None:
    assert _run(capsys, *_subscribe(command, _expected(_ORG)))[0] == 0
    endpoint[0] = _OTHER_ORG
    assert _run(capsys, "qualify-target", *_target(command, _expected(_OTHER_ORG))) == (1, {
        "matched": False, "target_id": _expected(_OTHER_ORG), "protocol": NATIVE_TARGET_MATCH,
        "error": "native target changed; cancel the prior binding explicitly",
    })
    assert len(daemon.status()["registrations"]) == 1


def test_subscribe_enforces_the_expected_target(
    command: Path, daemon: WatchDaemon, boots: list[tuple[str, bool]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, refused = _run(capsys, *_subscribe(command, _expected(_OTHER_ORG)))
    assert code == 1 and "does not match" in refused["error"]
    assert daemon.status()["registrations"] == []
    code, registered = _run(capsys, *_subscribe(command, _expected(_ORG)))
    assert code == 0 and registered["target_id"] == _expected(_ORG)
    assert len(daemon.status()["registrations"]) == 1


@pytest.mark.parametrize("action", ["qualify-target", "subscribe"])
def test_older_watch_owner_is_refused(
    command: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    action: str,
) -> None:
    requests: list[str] = []

    def older(kind: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        requests.append(kind)
        return {"capabilities": [ACKNOWLEDGED_NOTIFICATIONS, NATIVE_SNAPSHOTS]}

    monkeypatch.setattr(cli, "_watch_request", older)
    argv = (
        _subscribe(command, _expected(_ORG)) if action == "subscribe"
        else ["qualify-target", *_target(command, _expected(_ORG))]
    )
    code, refused = _run(capsys, *argv)
    assert code == 1 and "native_target_match/v1" in refused["error"]
    assert requests == ["health"]


@pytest.mark.parametrize("api_base,observed,bound", [
    ("", _ORG, ""),
    (f" {_ORG}/ ", None, f" {_ORG}/ "),
])
def test_retained_pre_upgrade_target_keeps_observing(
    command: Path, api_base: str, observed: str | None, bound: str,
) -> None:
    # ``bound`` is the endpoint saved registrations hashed before qualification existed.
    snap = _snapshot(api_base, observed=observed)
    assert target_id(snap) == _expected(bound)
    reg = WatchRegistry()
    key = WatchKey(_REPO, 7, str(command))
    reg.register(
        key, "owner", until=("threads_changed",), notify={"argv": ["callback"]},
        acknowledged=True, continuous=True, target_id=_expected(bound),
        baseline=Baseline.from_snapshot(snap),
    )
    retained = WatchRegistry()
    retained.restore_state(reg.snapshot_state(), strict=True)
    changed = _snapshot(api_base, observed=observed, revision="g")
    assert retained.target_matches(key, target_id(changed))
    assert len(retained.apply_snapshot(key, changed)) == 1


def test_qualify_target_reads_the_endpoint_that_target_id_binds(command: Path) -> None:
    # A present top-level ``api_base`` wins even when empty; only an absent one falls back.
    assert qualify_native_target(
        _payload(command), lambda *_: _snapshot("", observed=_ORG),
    ) == {"matched": False, "error": "native ADO observation capability is unavailable"}
    assert qualify_native_target(
        _payload(command), lambda *_: _snapshot(None, observed=f"{_ORG}/"),
    ) == {"matched": True, "target_id": _expected(_ORG), "protocol": NATIVE_TARGET_MATCH}


def test_quiesce_drains_an_admitted_qualification(command: Path) -> None:
    entered, release, quiesced = threading.Event(), threading.Event(), threading.Event()
    reads: list[int] = []
    results: list[dict[str, Any]] = []

    def slow_fetch(repo: str, number: int, worktrees_command: str) -> PRSnapshot:
        reads.append(number)
        entered.set()
        assert release.wait(5)
        return _snapshot(_ORG)

    owner = WatchDaemon(fetch=lambda *_: PRSnapshot(), native_fetch=slow_fetch)

    def quiesce() -> None:
        owner.quiesce(timeout=5)
        quiesced.set()

    qualifying = threading.Thread(
        target=lambda: results.append(owner.compute("qualify_target", _payload(command))),
    )
    draining = threading.Thread(target=quiesce)
    try:
        qualifying.start()
        assert entered.wait(5)
        draining.start()
        assert not quiesced.wait(0.2)
        release.set()
        assert quiesced.wait(5)
        qualifying.join(5)
        assert [result["matched"] for result in results] == [True]
        assert owner.compute("qualify_target", _payload(command)) == {
            "error": "watch owner is not accepting mutations", "retryable": True,
        }
        assert reads == [7]
    finally:
        release.set()
        owner.close()


def test_writer_refuses_qualification_until_read_ready(command: Path, tmp_path: Path) -> None:
    writer = WatchWriter(
        root=tmp_path, authorize=lambda _: None, fetch=lambda *_: PRSnapshot(),
        native_fetch=lambda *_: pytest.fail("no native read before read_ready"),
    )
    try:
        assert not writer.read_ready
        assert writer.compute("qualify_target", _payload(command)) == {
            "error": "watch writer is not read-ready", "retryable": True,
        }
    finally:
        writer.close(timeout=3)
