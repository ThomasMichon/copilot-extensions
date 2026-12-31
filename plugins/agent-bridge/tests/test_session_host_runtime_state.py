"""Pinned runtime identity and the typed runtime-state proof (design section 8.1)."""

from __future__ import annotations

import json
import subprocess
from types import MethodType, SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pytest

import test_codespace_spawner as spawner_tests
from agent_bridge.session_host import runtime_state as rs
from agent_bridge.session_host import spawner as sp
from agent_bridge.session_host.codespace_transport import CodeSpaceTransport
from agent_bridge.session_host.container_transport import ContainerTransport
from agent_bridge.session_host_launch_custody import _SessionHostLaunchCustodyMixin

FULL_ID = "a1b2c3d4e5f6" + "0" * 52
OTHER_ID = "f" * 64
NAME = "example-web-1"
ALIAS = "agent-container-example-web-1-a1b2c3d4e5f6"
STARTED = "2026-01-01T00:00:00.123456789Z"
CONTAINER = {
    "kind": "container", "engine_id": "ENGINE:ONE", "container_id": FULL_ID,
    "started_at": STARTED, "pid_mode": "",
}
CODESPACE = {"kind": "codespace", "codespace_id": 4242, "owner_id": 77}


def _reply(**changes: Any) -> dict[str, Any]:
    reply = {
        "name": NAME, "state": "running", "running": True, "container_id": FULL_ID,
        "started_at": STARTED, "status": "running", "pid_mode": "",
        "engine_id": "ENGINE:ONE",
    }
    reply.update(changes)
    return {key: value for key, value in reply.items() if value is not _ABSENT}


_ABSENT = object()


@pytest.mark.parametrize(("changes", "kind"), [
    ({}, "running"),
    ({"status": "exited", "state": "exited", "running": False}, "stopped"),
    ({"status": "dead", "state": "dead", "running": False}, "stopped"),
    ({"started_at": "2026-02-02T00:00:00Z"}, "restarted"),
    ({"status": "exited", "running": False, "started_at": "2026-02-02T00:00:00Z"}, "restarted"),
    ({"status": "missing", "state": "missing", "running": False, "container_id": None,
      "started_at": None}, "removed"),
])
def test_container_proofs(changes: dict[str, Any], kind: str) -> None:
    state = rs.classify_container(_reply(**changes), CONTAINER)
    assert state.kind == kind
    assert state.is_proof is (kind in ("stopped", "removed", "restarted"))


@pytest.mark.parametrize("changes", [
    {"status": status, "running": False} for status in
    ("paused", "restarting", "created", "removing", "Exited", "")
] + [
    {"engine_id": "ENGINE:TWO"},                      # a different engine answered
    {"engine_id": _ABSENT},                           # an older provider
    {"engine_id": None},
    {"container_id": OTHER_ID},                       # another container answered
    {"container_id": FULL_ID[:12]},
    {"status": "missing", "container_id": FULL_ID},   # contradictory absence
    {"status": "missing", "container_id": None, "running": True},
    {"status": "missing", "container_id": _ABSENT, "running": False},
    {"status": "exited", "running": True},
    {"status": "running", "running": False},
    {"running": 1}, {"running": None},
    {"started_at": None}, {"started_at": ""}, {"started_at": 1.5},
    {"status": None}, {"status": _ABSENT},
])
def test_container_non_proofs_are_unknown(changes: dict[str, Any]) -> None:
    state = rs.classify_container(_reply(**changes), CONTAINER)
    assert state.kind == "unknown" and not state.is_proof


@pytest.mark.parametrize("reply", [None, [], "running", 1, True])
def test_a_container_reply_of_the_wrong_shape_is_unknown(reply: Any) -> None:
    assert rs.classify_container(reply, CONTAINER).kind == "unknown"


@pytest.mark.parametrize(("key", "value"), [
    ("kind", "codespace"), ("engine_id", ""), ("engine_id", None), ("engine_id", 1),
    ("engine_id", "two words"), ("container_id", FULL_ID[:12]),
    ("container_id", FULL_ID.upper()), ("container_id", None), ("started_at", ""),
    ("started_at", None), ("started_at", 0.0), ("pid_mode", None), ("pid_mode", False),
])
def test_an_invalid_pinned_container_identity_is_never_a_proof(key: str, value: Any) -> None:
    recorded = {**CONTAINER, key: value}
    stopped = _reply(status="exited", running=False)
    assert not rs.valid_container_identity(recorded)
    assert rs.classify_container(stopped, recorded).kind == "unknown"


@pytest.mark.parametrize("recorded", [
    None, [], {}, {**CONTAINER, "extra": 1},
    {k: v for k, v in CONTAINER.items() if k != "pid_mode"},
])
def test_an_incomplete_pinned_container_identity_is_never_a_proof(recorded: Any) -> None:
    assert rs.classify_container(_reply(status="exited", running=False), recorded).kind == "unknown"


def test_container_identity_pins_a_running_full_reply() -> None:
    assert rs.container_identity(_reply(), NAME, "a1b2c3d4e5f6") == CONTAINER
    assert rs.container_identity(_reply(), NAME, None) == CONTAINER


@pytest.mark.parametrize(("reply", "name", "prefix"), [
    (_reply(), "example-web-2", None),
    (_reply(), NAME, "ffffffffffff"),
    (_reply(running=False), NAME, None),
    (_reply(status="paused"), NAME, None),
    (_reply(engine_id=_ABSENT), NAME, None),       # an older provider
    (_reply(container_id=FULL_ID[:12]), NAME, None),
    (_reply(pid_mode=None), NAME, None),
    (_reply(started_at=None), NAME, None),
    (None, NAME, None),
    ([], NAME, None),
])
def test_container_identity_pins_nothing_from_an_incomplete_reply(
    reply: Any, name: str, prefix: str | None,
) -> None:
    assert rs.container_identity(reply, name, prefix) == {}


@pytest.mark.parametrize(("state", "kind"), [
    ("Available", "running"), ("Shutdown", "stopped"), ("Archived", "stopped"),
    ("Deleted", "removed"),
])
def test_codespace_proofs(state: str, kind: str) -> None:
    reply = {"id": 4242, "state": state, "owner": 77}
    assert rs.classify_codespace(reply, CODESPACE).kind == kind


@pytest.mark.parametrize("reply", [
    {"id": 4242, "state": state, "owner": 77} for state in (
        "ShuttingDown", "Rebuilding", "Unavailable", "Failed", "Moved", "Starting",
        "Provisioning", "Queued", "shutdown", "",
    )
] + [
    None, [], {"id": 4242, "owner": 77}, {"id": 4242, "state": None, "owner": 77},
    {"id": 4243, "state": "Shutdown", "owner": 77},     # a different CodeSpace
    {"id": 4242, "state": "Shutdown", "owner": 78},     # a different account
    {"id": "4242", "state": "Shutdown", "owner": 77},
    {"id": 4242.0, "state": "Shutdown", "owner": 77},
    {"id": 4242, "state": "Shutdown", "owner": None},
    {"id": 4242, "state": "Shutdown"},
])
def test_codespace_non_proofs_are_unknown(reply: Any) -> None:
    assert rs.classify_codespace(reply, CODESPACE).kind == "unknown"


@pytest.mark.parametrize("recorded", [
    None, {}, {**CODESPACE, "codespace_id": True}, {**CODESPACE, "codespace_id": 4242.0},
    {**CODESPACE, "codespace_id": 0}, {**CODESPACE, "owner_id": None},
    {**CODESPACE, "owner_id": -1}, {**CODESPACE, "kind": "container"},
    {**CODESPACE, "extra": 1},
])
def test_an_invalid_pinned_codespace_identity_is_never_a_proof(recorded: Any) -> None:
    reply = {"id": 4242, "state": "Shutdown", "owner": 77}
    assert rs.classify_codespace(reply, recorded).kind == "unknown"


@pytest.mark.parametrize(("reply", "expected"), [
    ({"id": 4242, "state": "Available", "owner": 77}, CODESPACE),
    ({"id": 4242, "state": "Shutdown", "owner": 77}, {}),
    ({"id": True, "state": "Available", "owner": 77}, {}),
    ({"id": 4242, "state": "Available", "owner": 77.0}, {}),
    ({"id": 4242, "state": "Available"}, {}),
    (None, {}),
])
def test_codespace_identity(reply: Any, expected: dict[str, Any]) -> None:
    assert rs.codespace_identity(reply) == expected


def test_read_codespace_pins_the_given_account_without_fallback() -> None:
    seen: list[tuple[list[str], Any]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append((argv, kwargs["env"]))
        return subprocess.CompletedProcess(argv, 0, '{"id":4242,"state":"Shutdown","owner":77}', "")

    with patch("agent_bridge.session_host.runtime_state.subprocess.run", run):
        assert rs.read_codespace("cs/odd name", {"GH_TOKEN": "pinned"}) == {
            "id": 4242, "state": "Shutdown", "owner": 77,
        }
    [(argv, env)] = seen
    assert argv[:3] == ["gh", "api", "/user/codespaces/cs%2Fodd%20name"]
    assert env == {"GH_TOKEN": "pinned"}


@pytest.mark.parametrize("outcome", [
    subprocess.CompletedProcess([], 1, "", "gh: Not Found (HTTP 404)"),
    subprocess.CompletedProcess([], 0, "not json", ""),
    OSError("gh missing"),
    subprocess.TimeoutExpired("gh", 30),
])
def test_read_codespace_failure_is_none_and_asks_once(
    outcome: subprocess.CompletedProcess[str] | BaseException,
) -> None:
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    with patch("agent_bridge.session_host.runtime_state.subprocess.run", run):
        assert rs.read_codespace("cs-foo", None) is None
    assert len(calls) == 1


@pytest.mark.parametrize("name", ["", " cs-foo", "cs-foo\n"])
def test_read_codespace_requires_an_exact_name(name: str) -> None:
    with patch("agent_bridge.session_host.runtime_state.subprocess.run", side_effect=AssertionError("no query")):
        assert rs.read_codespace(name, None) is None


def _container(monkeypatch: pytest.MonkeyPatch, outcome: tuple[int, bytes, bytes] | BaseException) -> tuple[
    ContainerTransport, list[list[str]],
]:
    seen: list[list[str]] = []

    async def provider(command: list[str], *, timeout: float) -> tuple[int, bytes, bytes]:
        seen.append(command)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(
        "agent_bridge.session_host.container_transport._run_provider", provider,
    )
    transport = ContainerTransport(
        NAME, {"host_alias": ALIAS},
        state_command=["agent-containers", "session-host-state", NAME],
    )
    return transport, seen


@pytest.mark.asyncio
async def test_container_runtime_state_queries_the_pinned_full_id(monkeypatch: pytest.MonkeyPatch) -> None:
    reply = _reply(status="exited", running=False, state="exited")
    transport, seen = _container(monkeypatch, (0, json.dumps(reply).encode(), b""))
    assert (await transport.runtime_state(CONTAINER)).kind == "stopped"
    assert seen == [["agent-containers", "session-host-state", NAME,
                     "--expected-container-id", FULL_ID]]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [
    (2, b"", b"error: unrecognized arguments: --expected-container-id"),  # older provider
    (1, b"", b"the container engine changed during the state query"),
    (0, b"not json", b""),
    (0, b"\xff", b""),
    RuntimeError("provider unavailable"),
    OSError("provider missing"),
])
async def test_container_runtime_state_failure_is_unknown(
    monkeypatch: pytest.MonkeyPatch, outcome: tuple[int, bytes, bytes] | BaseException,
) -> None:
    transport, _seen = _container(monkeypatch, outcome)
    assert (await transport.runtime_state(CONTAINER)).kind == "unknown"


@pytest.mark.asyncio
async def test_container_runtime_state_never_queries_an_invalid_record(monkeypatch: pytest.MonkeyPatch) -> None:
    transport, seen = _container(monkeypatch, (0, b"{}", b""))
    assert (await transport.runtime_state({**CONTAINER, "container_id": "abc"})).kind == "unknown"
    assert seen == []


@pytest.mark.asyncio
async def test_container_runtime_identity_reads_the_unpinned_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    transport, seen = _container(monkeypatch, (0, json.dumps(_reply()).encode(), b""))
    assert await transport.runtime_identity() == CONTAINER
    assert seen == [["agent-containers", "session-host-state", NAME]]


@pytest.mark.asyncio
async def test_an_older_bridge_still_reads_the_extended_reply_as_running(monkeypatch: pytest.MonkeyPatch) -> None:
    # ``is_running`` is the older bridge's unchanged reader: name, running is
    # True, and the alias's 12-hex prefix of the now-full container id.
    transport, _seen = _container(monkeypatch, (0, json.dumps(_reply()).encode(), b""))
    assert await transport.is_running() is True


@pytest.mark.asyncio
async def test_codespace_runtime_state_reads_through_the_pinned_account(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, Any]] = []

    def read(name: str, env: Any, *, timeout: float = 30.0) -> dict[str, Any]:
        seen.append((name, env))
        return {"id": 4242, "state": "Shutdown", "owner": 77}

    monkeypatch.setattr("agent_bridge.session_host.codespace_transport.read_codespace", read)
    transport = CodeSpaceTransport.__new__(CodeSpaceTransport)
    transport._name = "cs-foo"
    transport._source = cast(Any, SimpleNamespace(_gh_env={"GH_TOKEN": "pinned"}))
    assert await transport.runtime_identity() == {}  # not Available: nothing to pin
    assert (await transport.runtime_state(CODESPACE)).kind == "stopped"
    assert (await transport.runtime_state({**CODESPACE, "owner_id": True})).kind == "unknown"
    assert seen == [("cs-foo", {"GH_TOKEN": "pinned"})] * 2


class _IdentityTransport(spawner_tests._FakeTransport):
    def __init__(self, identities: list[Any]) -> None:
        super().__init__({"pid": 111, "child_pid": 222, "port": 51000})
        self.identities = list(identities)
        self.reads: list[str] = []

    async def run(self, command: Any, *, timeout: Any = 60.0) -> Any:
        if "setsid nohup" in command:
            self.reads.append("launch")
        return await super().run(command, timeout=timeout)

    async def runtime_identity(self) -> Any:
        self.reads.append("identity")
        value = self.identities.pop(0)
        if isinstance(value, BaseException):
            raise value
        return value


async def _spawn(monkeypatch: pytest.MonkeyPatch, transport: Any) -> Any:
    spawner_tests._patch_common(monkeypatch)
    return await sp.CodeSpaceSpawner(transport, ready_timeout=5).spawn(
        ["copilot", "--acp", "--stdio"], session_id="sess1",
    )


@pytest.mark.asyncio
async def test_the_spawner_pins_an_identity_read_around_the_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    transport = _IdentityTransport([dict(CODESPACE), dict(CODESPACE)])
    spawned = await _spawn(monkeypatch, transport)
    assert spawned.runtime_identity == CODESPACE
    assert transport.reads == ["identity", "launch", "identity"]


@pytest.mark.asyncio
@pytest.mark.parametrize("identities", [
    [dict(CODESPACE), {**CODESPACE, "codespace_id": 4243}],  # the venue changed
    [dict(CODESPACE), {}],
    [{}, dict(CODESPACE)],
    [dict(CODESPACE), RuntimeError("read failed")],
    [RuntimeError("read failed"), dict(CODESPACE)],
    [["not", "a", "dict"], ["not", "a", "dict"]],
])
async def test_the_spawner_pins_nothing_unless_both_reads_agree(
    monkeypatch: pytest.MonkeyPatch, identities: list[Any],
) -> None:
    spawned = await _spawn(monkeypatch, _IdentityTransport(identities))
    assert spawned.runtime_identity == {}


@pytest.mark.asyncio
async def test_a_transport_without_runtime_identity_pins_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    spawned = await _spawn(monkeypatch, spawner_tests._FakeTransport(
        {"pid": 111, "child_pid": 222, "port": 51000},
    ))
    assert spawned.runtime_identity == {}


class _Index:
    def __init__(self) -> None:
        self.records: list[Any] = []

    def register(self, record: Any) -> None:
        self.records.append(record)


def _spawned(identity: Any) -> SimpleNamespace:
    return SimpleNamespace(
        local_port=49555, host_pid=111, child_pid=222, protocol_version=1,
        state_file="/home/vscode/state.json", nonce="n", boundary="codespace",
        endpoint={"kind": "codespace"}, runtime_identity=identity,
    )


@pytest.mark.parametrize(("identity", "recorded"), [
    (CODESPACE, CODESPACE), ({}, None), (None, None), (["x"], None),
])
def test_the_launch_record_carries_the_pinned_identity(
    identity: Any, recorded: dict[str, Any] | None,
) -> None:
    index = _Index()
    owner = SimpleNamespace(_host_index=index, _generation_id="g")
    owner._host_record = MethodType(_SessionHostLaunchCustodyMixin._host_record, owner)
    record = _SessionHostLaunchCustodyMixin._register_host_launch(
        cast(_SessionHostLaunchCustodyMixin, owner), _spawned(identity), "sess1",
    )
    assert index.records == [record]
    assert record.extra.get("runtime_identity") == recorded
    if recorded is not None:
        assert record.extra["runtime_identity"] is not identity
