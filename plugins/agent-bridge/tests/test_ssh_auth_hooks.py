"""SSH auth-hook planning, classic and hosted.

Forwards always ride the bridge's shared SSH connection. A hosted launch pins
the credential relay's remote port per session and computes its own env.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent_bridge.connect import ConnectError, ConnectStage, ConnectTracker
from agent_bridge.ssh_auth_hooks import Hosted, plan_auth_hooks, relay_port
from agent_bridge.transport import SpawnTarget, prepare_ssh_launch

_RELAY = {
    "name": "git-credential-relay", "local_port": 7001, "remote_port": 7001,
    "env": {"LC_GIT_CREDENTIAL_RELAY": "7001"},
}
_OTHER = {"name": "other", "local_port": 7100, "env": {"OTHER_PORT": "7100"}}


def _plan(hooks: list[dict[str, Any]], **kwargs: Any) -> Any:
    tracker = kwargs.pop("tracker", None) or ConnectTracker()
    kwargs.setdefault("port_alive", lambda _p: True)
    return plan_auth_hooks(hooks, host="mesh-host", tracker=tracker, **kwargs)


def _refused(hooks: list[dict[str, Any]], hosted: Hosted) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    with pytest.raises(ConnectError) as ei:
        _plan(hooks, hosted=hosted, tracker=ConnectTracker(lambda _e, d: events.append(d)))
    assert ei.value.stage is ConnectStage.TARGET_AUTH_ENV and not ei.value.retryable
    return events


def test_classic_plan_is_unchanged() -> None:
    plan = _plan([_RELAY, _OTHER], port_alive=lambda p: p == 7001)

    assert plan.forwards == ["-R 7001:127.0.0.1:7001"]
    assert plan.env == {"LC_GIT_CREDENTIAL_RELAY": "7001", "OTHER_PORT": "7100"}
    assert relay_port([_OTHER, _RELAY]) == 7001


def test_hosted_relay_forward_pins_the_remote_port_and_follows_the_live_local_one() -> None:
    live = {**_RELAY, "local_port": 7002, "remote_port": 7002,
            "env": {"LC_GIT_CREDENTIAL_RELAY": "7002"}}
    plan = _plan([live, _OTHER], hosted=Hosted({"KEEP": "x"}, relay_remote_port=7001))

    assert plan.forwards == ["-R 7001:127.0.0.1:7002", "-R 7100:127.0.0.1:7100"]
    assert plan.env == {"LC_GIT_CREDENTIAL_RELAY": "7001", "OTHER_PORT": "7100", "KEEP": "x"}


def test_a_legacy_persisted_relay_value_equal_to_the_pin_is_not_an_override() -> None:
    # Saved by a classic launch at port A, resumed hosted while the relay is at B.
    live = {**_RELAY, "local_port": 7002, "remote_port": 7002,
            "env": {"LC_GIT_CREDENTIAL_RELAY": "7002"}}
    plan = _plan([live], hosted=Hosted({"LC_GIT_CREDENTIAL_RELAY": "7001"},
                                       relay_remote_port=7001))

    assert plan.forwards == ["-R 7001:127.0.0.1:7002"]
    assert plan.env == {"LC_GIT_CREDENTIAL_RELAY": "7001"}


def test_an_explicit_relay_override_pointing_elsewhere_is_refused() -> None:
    events = _refused([_RELAY], Hosted({"LC_GIT_CREDENTIAL_RELAY": "9999"}))

    assert [e["status"] for e in events] == ["started", "failed"]


def test_only_keys_whose_hook_value_names_the_port_must_advertise_it() -> None:
    relay = {**_RELAY, "env": {"LC_GIT_CREDENTIAL_RELAY": "7001", "LIMIT": "5"}}
    # LIMIT naming the port in the explicit env does not stand in for the relay key.
    _refused([relay], Hosted({"LC_GIT_CREDENTIAL_RELAY": "9999", "LIMIT": "7001"}))

    plan = _plan([relay], hosted=Hosted({"LIMIT": "7001"}))
    assert plan.env == {"LC_GIT_CREDENTIAL_RELAY": "7001", "LIMIT": "7001"}


def test_windows_receivers_compare_env_keys_case_insensitively() -> None:
    same = _plan([_RELAY], hosted=Hosted({"lc_git_credential_relay": "7001"}, windows=True))
    assert same.env == {"lc_git_credential_relay": "7001"}

    _refused([_RELAY], Hosted({"lc_git_credential_relay": "9999"}, windows=True))
    posix = _plan([_RELAY], hosted=Hosted({"lc_git_credential_relay": "9999"}))
    assert posix.env == {"LC_GIT_CREDENTIAL_RELAY": "7001", "lc_git_credential_relay": "9999"}


def test_a_dead_hook_advertisement_is_left_out_of_the_hosted_env_only() -> None:
    explicit = {"OTHER_PORT": "7100", "KEEP": "x"}
    plan = _plan([_RELAY, _OTHER], hosted=Hosted(explicit),
                 port_alive=lambda p: p == 7001)

    assert plan.forwards == ["-R 7001:127.0.0.1:7001"]
    assert plan.env == {"LC_GIT_CREDENTIAL_RELAY": "7001", "KEEP": "x"}
    assert explicit == {"OTHER_PORT": "7100", "KEEP": "x"}


def test_a_live_hook_keeps_a_key_a_dead_hook_also_advertises() -> None:
    dead = {"name": "dead", "local_port": 7100, "env": {"SHARED": "7100"}}
    live = {"name": "live", "local_port": 7100, "remote_port": 7100,
            "env": {"SHARED": "7100"}}
    answers = iter([False, True])
    plan = _plan([dead, live], hosted=Hosted({}), port_alive=lambda _p: next(answers))

    assert plan.forwards == ["-R 7100:127.0.0.1:7100"]
    assert plan.env == {"SHARED": "7100"}


def test_a_live_hook_overridden_by_a_later_hook_or_the_target_is_refused() -> None:
    later = {"name": "later", "local_port": 7100, "env": {"LC_GIT_CREDENTIAL_RELAY": "7100"}}
    _refused([_RELAY, later], Hosted({}))
    _refused([_OTHER], Hosted({"OTHER_PORT": "7999"}))


def test_a_non_relay_hook_without_env_is_still_forwarded() -> None:
    plan = _plan([{"name": "bare", "local_port": 7200}], hosted=Hosted({}))

    assert plan.forwards == ["-R 7200:127.0.0.1:7200"]
    assert plan.env == {}


def test_an_invalid_relay_pin_is_rejected() -> None:
    with pytest.raises(ValueError):
        _plan([_RELAY], hosted=Hosted({}, relay_remote_port=70000))


@pytest.fixture
def connected(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    monkeypatch.setattr(
        "agent_bridge.hosting_policy.query_ssh_policy",
        AsyncMock(return_value={
            "version": 1, "allowed": True, "repository": "/w",
            "expose_agent": None, "sources": [], "denied_by": [],
        }),
    )
    monkeypatch.setattr("agent_bridge.transport.get_live_relay_port", lambda: 7002)
    monkeypatch.setattr("agent_bridge.transport._check_port_alive", lambda _p: True)
    manager = MagicMock()
    manager.ensure_connected = AsyncMock()
    return manager


def _target(**kwargs: Any) -> SpawnTarget:
    return SpawnTarget(
        type="ssh", host="mesh-host", project="proj", cwd="/w", explicit_cwd=True,
        auth_hooks=[dict(_RELAY)], env={"LC_GIT_CREDENTIAL_RELAY": "7001"}, **kwargs,
    )


@pytest.mark.asyncio
async def test_hosted_launch_forwards_ride_the_shared_connection(connected: MagicMock) -> None:
    target = _target()
    with patch("agent_bridge.transport.get_default_manager", return_value=connected):
        manager, remote_cmd, forwards = await prepare_ssh_launch(
            target, hosted=True, relay_remote_port=7001,
        )

    assert manager is connected
    assert forwards == ["-R 7001:127.0.0.1:7002"]
    assert connected.ensure_connected.await_args.kwargs["port_forwards"] == forwards
    assert "export LC_GIT_CREDENTIAL_RELAY=7001" in remote_cmd
    assert target.env == {"LC_GIT_CREDENTIAL_RELAY": "7001"}


@pytest.mark.asyncio
async def test_classic_launch_still_merges_the_live_relay_port(connected: MagicMock) -> None:
    target = _target()
    target.env = {}
    with patch("agent_bridge.transport.get_default_manager", return_value=connected):
        _, remote_cmd, forwards = await prepare_ssh_launch(target)

    assert forwards == ["-R 7002:127.0.0.1:7002"]
    assert "export LC_GIT_CREDENTIAL_RELAY=7002" in remote_cmd
    assert target.env == {"LC_GIT_CREDENTIAL_RELAY": "7002"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("value", "refused"), [("7002", False), ("9999", True)])
async def test_windows_hosted_launch_matches_differently_cased_overrides(
    connected: MagicMock, monkeypatch: pytest.MonkeyPatch, value: str, refused: bool,
) -> None:
    seen: list[dict[str, str]] = []

    def build(target: SpawnTarget, session_id: str = "") -> str:
        seen.append(dict(target.env))
        return "launch"

    monkeypatch.setattr("agent_bridge.transport._build_remote_cmd", build)
    target = _target(ssh_shell="pwsh")
    target.env = {"lc_git_credential_relay": value}
    with patch("agent_bridge.transport.get_default_manager", return_value=connected):
        if refused:
            with pytest.raises(ConnectError):
                await prepare_ssh_launch(target, hosted=True)
            connected.ensure_connected.assert_not_awaited()
            return
        await prepare_ssh_launch(target, hosted=True)

    assert seen == [{"lc_git_credential_relay": "7002"}]
