"""The local-disposition command has no caller-side mutation fallback."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
import threading
from types import SimpleNamespace
from typing import Any

import pytest

from agent_worktrees import config as cfg
from agent_worktrees import __main__ as cli
from agent_worktrees import pr_creation_disposition as owner
from agent_worktrees import pr_creation_reconcile, resident_push, status_monitor_runtime, tracking, tracking_write

pytestmark = pytest.mark.contract("agent_worktrees.pr_publish.publication_state")


@pytest.fixture
def packet(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setattr(status_monitor_runtime, "_status_monitor_enabled", lambda: False)
    return {
        "schema": owner.SCHEMA, "version": owner.VERSION, "project": "fixture",
        "config_path": None, "worktree_id": "worktree-fixture", "actor": "caller-fixture",
        "confirmation": {
            "creation_id": "attempt-fixture", "expected_revision": 1,
            "expected_head": "a" * 40, "merged_pr": None, "reason": "Retain unknown",
            "confirm": True,
        },
    }


@pytest.fixture
def endpoint(packet: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    server = tracking_write.start_server(tracking_write.compute)
    server.start()
    try:
        fields = tracking_write.rendezvous_fields(server)
        monkeypatch.setattr(owner, "_read_owner", lambda: fields)
        yield fields
    finally:
        server.close()


def _config(project: str = "fixture") -> cfg.Config:
    return cfg.Config(srcroot="", machine="fixture", platform="windows", repo_name=project)


def _request(packet: dict[str, Any]) -> dict[str, Any]:
    return owner.request(packet["worktree_id"], _config(packet["project"]), **packet["confirmation"])


@pytest.mark.parametrize("route", ["missing", "old-verb", "old-completion"])
def test_missing_or_incompatible_owner_never_mutates_locally(
    packet: dict[str, Any], monkeypatch: pytest.MonkeyPatch, route: str,
) -> None:
    fields = None if route == "missing" else {
        "tracking_write_endpoint": "127.0.0.1:49152", "tracking_write_token": "fixture",
        "tracking_write_verbs": [] if route == "old-verb" else [owner.VERB],
    }
    monkeypatch.setattr(owner, "_read_owner", lambda: fields)
    monkeypatch.setattr(tracking_write, "run_direct", lambda *a, **k: pytest.fail("caller writer ran"))
    monkeypatch.setattr(pr_creation_reconcile, "reconcile", lambda *a, **k: pytest.fail("retirement ran"))
    monkeypatch.setattr(
        tracking_write, "_send_tracking_write_request", lambda *a, **k: pytest.fail("incompatible request sent"),
    )
    result = _request(packet)
    assert not result["success"]
    assert result["error_code"] == "resident_operation_unavailable"
    assert result["request_outcome"] == "not-accepted"


@pytest.mark.parametrize("replacement", [
    {"version": True}, {"extra": True}, {"project": "../other"}, {"worktree_id": "../other"},
    {"confirmation": {"confirm": True}}, {"config_path": "relative.yaml"}, {"actor": ""},
])
def test_receiver_refuses_malformed_requests_before_domain_work(
    packet: dict[str, Any], monkeypatch: pytest.MonkeyPatch, replacement: dict[str, Any],
) -> None:
    monkeypatch.setattr(cfg, "load_config", lambda *a, **k: pytest.fail("malformed request loaded config"))
    result = owner.apply({**packet, **replacement})
    assert not result["success"] and result["request_outcome"] == "refused"


def test_receiver_config_mismatch_refuses_before_domain_work(
    packet: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cfg, "load_config", lambda *a, **k: _config("other"))
    monkeypatch.setattr(pr_creation_reconcile, "reconcile", lambda *a, **k: pytest.fail("wrong project ran"))
    result = owner.apply(packet)
    assert not result["success"] and result["request_outcome"] == "refused"


def test_receiver_exception_after_domain_entry_retains_uncertainty(
    packet: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cfg, "load_config", lambda *a, **k: _config())

    def failed(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise OSError("Receipt reply unavailable")

    monkeypatch.setattr(pr_creation_reconcile, "reconcile", failed)
    result = owner.apply(packet)
    assert not result["success"] and result["request_outcome"] == "unknown"
    assert result["reconciliation_pending"]


@pytest.mark.parametrize("found", [True, False])
def test_implicit_cli_selects_existing_record_without_caller_adoption(
    packet: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str], found: bool,
) -> None:
    import json
    from agent_worktrees import pr_state_cli, worktree_identity

    anchor = tmp_path / "anchor"
    config = replace(
        _config(), repos={"fixture": cfg.RepoConfig(anchor=str(anchor), worktree_root=str(tmp_path))},
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cfg, "load_config", lambda *a, **k: config)
    monkeypatch.setattr(worktree_identity, "_infer_worktree_id", lambda *a: pytest.fail("adopting lookup ran"))
    monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda wid: wid)
    monkeypatch.setattr(owner, "_read_owner", lambda: None)
    reads: list[tuple[Path, str, Path | None]] = []

    def existing(cwd: Path, *, project: str, anchor: Path | None) -> Any:
        reads.append((cwd, project, anchor))
        return SimpleNamespace(worktree_id=packet["worktree_id"]) if found else None

    monkeypatch.setattr(worktree_identity, "tracked_invocation_record", existing)
    args = cli.build_parser().parse_args([
        "pr-abandon", "--reconcile-creation", "attempt", "--reason", "Retain unknown", "--json",
    ])
    assert pr_state_cli.cmd_pr_abandon(args) == 1
    result = json.loads(capfd.readouterr().out)
    assert not result.get("success")
    assert reads == [(tmp_path, "fixture", anchor)]
    if found:
        assert result["error_code"] == "resident_operation_unavailable"


def test_resident_scopes_projects_and_forwards_caller_without_changing_process_context(
    packet: dict[str, Any], endpoint: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered, release = threading.Event(), threading.Event()
    calls: list[tuple[str, str | None, str | None, int]] = []
    notifications: list[str | None] = []
    original = cfg.active_project()
    caller_thread = threading.get_ident()
    monkeypatch.setattr(cfg, "load_config", lambda path, *, project: _config(project))
    monkeypatch.setattr(tracking, "load_record", lambda path: SimpleNamespace(worktree_path="fixture-checkout"))
    monkeypatch.setattr(resident_push, "notify", notifications.append)
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "actual-caller")

    def reconcile(wid: str, config: cfg.Config, **confirmation: Any) -> dict[str, Any]:
        calls.append((config.repo_name, cfg.active_project(), confirmation.get("actor"), threading.get_ident()))
        if config.repo_name == "first":
            entered.set()
            assert release.wait(5)
        return {"success": True, "publication_outcome": "unknown", "worktree_id": wid}

    monkeypatch.setattr(pr_creation_reconcile, "reconcile", reconcile)
    with ThreadPoolExecutor(max_workers=1) as callers:
        first = callers.submit(_request, {**packet, "project": "first"})
        try:
            assert entered.wait(5)
            second = _request({**packet, "project": "second"})
            assert second["success"]
            assert cfg.active_project() == original
        finally:
            release.set()
        assert first.result(timeout=5)["success"]
    assert [(project, active, actor) for project, active, actor, _thread in calls] == [
        ("first", "first", "actual-caller"), ("second", "second", "actual-caller"),
    ]
    assert all(thread != caller_thread for _project, _active, _actor, thread in calls)
    assert notifications == ["fixture-checkout", "fixture-checkout"]


def test_lost_reply_does_not_cancel_or_replay_accepted_owner(
    packet: dict[str, Any], endpoint: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered, release, completed = threading.Event(), threading.Event(), threading.Event()
    calls: list[bool] = []
    monkeypatch.setattr(cfg, "load_config", lambda path, *, project: _config(project))
    monkeypatch.setattr(tracking, "load_record", lambda path: SimpleNamespace(worktree_path="fixture-checkout"))
    monkeypatch.setattr(resident_push, "notify", lambda path: completed.set())
    monkeypatch.setattr(tracking_write, "run_direct", lambda *a, **k: pytest.fail("accepted write replayed"))
    send = tracking_write._send_tracking_write_request

    def lose_reply(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return send(*args, **{**kwargs, "request_deadline_s": 0.05})

    def reconcile(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append(True)
        entered.set()
        assert release.wait(5)
        return {"success": True, "publication_outcome": "unknown"}

    monkeypatch.setattr(tracking_write, "_send_tracking_write_request", lose_reply)
    monkeypatch.setattr(pr_creation_reconcile, "reconcile", reconcile)
    try:
        result = _request(packet)
        assert entered.is_set() and not completed.is_set()
        assert not result["success"] and result["request_outcome"] == "unknown"
        assert result["reconciliation_pending"]
        assert tracking_write.has_inflight_write()
    finally:
        release.set()
    assert completed.wait(5)
    assert calls == [True]
