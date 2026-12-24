"""Regression tests ensuring ``copilot --dry-run`` cannot enter live stop or attach paths."""

from __future__ import annotations

import argparse
import json
from types import SimpleNamespace
from typing import Any

import pytest
from agent_codespaces import __main__ as cli
from agent_codespaces import connection_owner as owner
from agent_codespaces import copilot_detach, copilot_stop, copilot_venue
from agent_codespaces.config import CodespacesConfig


def _forbidden(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError(f"mutating or live seam must not be called: args={args!r}, kwargs={kwargs!r}")


def _install_forbidden_seams(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_gh_binary_available", lambda: True)
    monkeypatch.setattr(cli, "_ssh_session", _forbidden)
    monkeypatch.setattr(cli, "_interactive_ssh", _forbidden)
    monkeypatch.setattr(copilot_detach, "_codespace", _forbidden)
    monkeypatch.setattr(copilot_detach, "plan_for", _forbidden)
    monkeypatch.setattr("agent_codespaces.config.load_merged_config", _forbidden)
    monkeypatch.setattr(copilot_venue, "claim_or_exit_code", _forbidden)
    monkeypatch.setattr(owner, "get_hold", _forbidden)
    monkeypatch.setattr(owner, "list_holds", _forbidden)
    monkeypatch.setattr(owner, "release", _forbidden)
    monkeypatch.setattr("agent_codespaces.hosting_policy.require_codespace_hosting", _forbidden)
    monkeypatch.setattr("venue_copilot.live_session_for", _forbidden)
    monkeypatch.setattr("venue_copilot.release_cli_mode", _forbidden)
    monkeypatch.setattr("venue_copilot.deregister_live_session", _forbidden)


@pytest.mark.parametrize("gh_available", [True, False])
@pytest.mark.parametrize(
    "argv",
    [
        ["copilot", "cs-1", "--stop", "--keep-claim", "--dry-run"],
        ["copilot", "cs-1", "--dry-run", "--stop", "--keep-claim"],
        ["copilot", "cs-1", "--stop", "--dry-run"],
        ["copilot", "cs-1", "--dry-run"],
    ],
)
def test_cli_copilot_dry_run_without_detach_fails_before_gh_and_side_effects(
    gh_available: bool,
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _install_forbidden_seams(monkeypatch)
    monkeypatch.setattr(cli, "_gh_binary_available", lambda: gh_available)
    monkeypatch.setattr(cli, "_balk_missing_gh", _forbidden)
    with pytest.raises(SystemExit) as exc_info:
        cli.main(argv)
    captured = capsys.readouterr()
    assert exc_info.value.code == 2
    assert "--dry-run requires --detach" in captured.err
    assert captured.out == ""


@pytest.mark.parametrize("stop_flag", [True, False])
def test_cmd_copilot_direct_rejects_dry_run_without_detach_before_side_effects(
    stop_flag: bool,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _install_forbidden_seams(monkeypatch)
    args = argparse.Namespace(
        name="cs-1",
        worktree_id=None,
        effort="task-1",
        stop=stop_flag,
        detach=False,
        keep_claim=stop_flag,
        dry_run=True,
    )
    rc = copilot_venue.cmd_copilot(args, interactive_ssh=_forbidden, ssh_session=_forbidden)
    captured = capsys.readouterr()
    assert rc == 2
    assert "[FAIL] --dry-run requires --detach" in captured.err
    assert captured.out == ""


@pytest.mark.parametrize("keep_claim", [False, True])
def test_cmd_stop_direct_rejects_dry_run_before_side_effects(
    keep_claim: bool,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _install_forbidden_seams(monkeypatch)
    args = argparse.Namespace(
        name="cs-1",
        worktree_id=None,
        effort="task-1",
        stop=True,
        detach=False,
        keep_claim=keep_claim,
        dry_run=True,
    )
    rc = copilot_detach.cmd_stop(args, ssh_session=_forbidden)
    captured = capsys.readouterr()
    assert rc == 2
    assert "[FAIL] --dry-run is not supported with --stop" in captured.err
    assert captured.out == ""

    rc_direct = copilot_stop.cmd_stop(args, ssh_session=_forbidden)
    captured_direct = capsys.readouterr()
    assert rc_direct == 2
    assert "[FAIL] --dry-run is not supported with --stop" in captured_direct.err
    assert captured_direct.out == ""


@pytest.mark.parametrize("keep_claim", [False, True])
def test_cli_copilot_stop_without_dry_run_preserves_authorized_stop(
    keep_claim: bool,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ssh_calls: list[bool] = []
    owner_releases: list[tuple[str, str]] = []
    cli_releases: list[str] = []
    deregistered: list[str] = []

    def fake_ssh(
        ns: argparse.Namespace,
        *,
        result_sink: Any = None,
        settle_on_disconnect: bool = True,
    ) -> int:
        del ns
        ssh_calls.append(settle_on_disconnect)
        if result_sink is not None:
            return int(result_sink(SimpleNamespace(exit_code=0, stdout="STOPPED\n", stderr="")))
        return 0

    monkeypatch.setattr(cli, "_gh_binary_available", lambda: True)
    monkeypatch.setattr(cli, "_ssh_session", fake_ssh)
    monkeypatch.setattr(copilot_detach, "_codespace", lambda name: SimpleNamespace(name=name, state="Available"))
    monkeypatch.setattr("agent_codespaces.config.load_merged_config", lambda: CodespacesConfig())
    monkeypatch.setattr(owner, "get_hold", lambda name: None)
    monkeypatch.setattr(owner, "release", lambda name, tenant: owner_releases.append((name, tenant)))
    monkeypatch.setattr(
        "venue_copilot.live_session_for",
        lambda scope_id: {"session_id": "sid-1", "venue": {"target": "cs-1"}},
    )
    def fake_deregister(session_id: str) -> bool:
        deregistered.append(session_id)
        return True

    monkeypatch.setattr("venue_copilot.release_cli_mode", lambda scope_id: cli_releases.append(scope_id))
    monkeypatch.setattr("venue_copilot.deregister_live_session", fake_deregister)

    argv = ["copilot", "cs-1", "--stop", *(["--keep-claim"] if keep_claim else [])]
    rc = cli.main(argv)
    captured = capsys.readouterr()
    assert rc == 0
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert payload["stopped"] is True
    assert payload["deregistered"] == "sid-1"
    assert ssh_calls == [not keep_claim]
    assert len(owner_releases) == 1
    assert len(cli_releases) == 1
    assert deregistered == ["sid-1"]


@pytest.mark.parametrize(
    "argv",
    [
        ["copilot", "cs-1", "--detach", "--dry-run"],
        ["copilot", "cs-1", "--dry-run", "--detach"],
    ],
)
def test_cli_copilot_detach_dry_run_still_routes_to_cmd_detach(
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routed: list[tuple[bool, bool]] = []

    def fake_detach(args: argparse.Namespace, *, ssh_session: Any) -> int:
        del ssh_session
        routed.append((bool(args.detach), bool(args.dry_run)))
        return 0

    monkeypatch.setattr(cli, "_gh_binary_available", lambda: True)
    monkeypatch.setattr(copilot_detach, "cmd_detach", fake_detach)
    rc = cli.main(argv)
    assert rc == 0
    assert routed == [(True, True)]
