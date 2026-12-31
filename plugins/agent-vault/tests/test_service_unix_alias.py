"""Fixed-alias custody survives primary endpoint changes."""

from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent_vault import config
from agent_vault import service_generation as generation
from agent_vault import service_unix_alias as alias


@pytest.fixture
def owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> alias.UnixAlias:
    monkeypatch.setattr(alias, "installation_id", lambda: "fixture")
    monkeypatch.setattr(alias, "socket_identity", lambda _: (1, 2))
    monkeypatch.setattr(alias, "birth_identity", lambda _: "native-birth")
    monkeypatch.setattr(os, "getuid", lambda: 10, raising=False)
    monkeypatch.setattr(os, "O_NOFOLLOW", getattr(os, "O_NOFOLLOW", 0), raising=False)
    monkeypatch.setattr(os, "O_NONBLOCK", getattr(os, "O_NONBLOCK", 0), raising=False)
    observed = os.fstat
    monkeypatch.setattr(os, "fstat", lambda fd: SimpleNamespace(
        st_mode=stat.S_IFREG | 0o600, st_uid=10, st_size=observed(fd).st_size,
    ))
    result = alias.UnixAlias(tmp_path, str(tmp_path / "fixed.sock"))
    result.publish()
    return result


@pytest.mark.parametrize("state", ("dead", "reused", "matching", "unknown"))
def test_alias_owner_is_independent_of_primary_generation(
    owner: alias.UnixAlias, monkeypatch: pytest.MonkeyPatch, state: str,
) -> None:
    calls: list[tuple[int, str]] = []

    def fake_identity_state(pid: int, birth: str) -> str:
        calls.append((pid, birth))
        return state

    monkeypatch.setattr(alias, "identity_state", fake_identity_state)
    assert owner.dead_identity() == ((1, 2) if state in {"dead", "reused"} else None)
    assert calls == [(os.getpid(), "native-birth")]


def test_first_fixed_bind_creates_its_absent_run_directory(owner: alias.UnixAlias) -> None:
    root = owner.record.parent / "absent-run"
    first = alias.UnixAlias(root, owner.path)
    assert not root.exists()
    first.publish()
    record = first.read()
    assert record is not None and record["pid"] == os.getpid()


@pytest.mark.parametrize("change", ("installation", "path", "birth", "pid", "identity", "oversize", "json"))
def test_untrusted_or_replaced_alias_record_cannot_authorize_unlink(
    owner: alias.UnixAlias, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    payload = json.loads(owner.record.read_text())
    if change == "identity":
        monkeypatch.setattr(alias, "socket_identity", lambda _: (3, 4))
    elif change == "oversize":
        owner.record.write_text(" " * 4097)
    elif change == "json":
        owner.record.write_text("{")
    else:
        payload[change] = {"installation": "foreign", "path": "foreign", "birth": "", "pid": True}[change]
        owner.record.write_text(json.dumps(payload))

    def unexpected(*_: object) -> str:
        pytest.fail("Invalid alias custody reached the native owner probe")

    monkeypatch.setattr(alias, "identity_state", unexpected)
    assert owner.dead_identity() is None


@pytest.mark.parametrize("mode,uid", (
    (stat.S_IFLNK | 0o600, 10), (stat.S_IFREG | 0o644, 10),
    (stat.S_IFREG | 0o600, 11),
))
def test_alias_record_requires_a_private_regular_file(
    owner: alias.UnixAlias, monkeypatch: pytest.MonkeyPatch, mode: int, uid: int,
) -> None:
    monkeypatch.setattr(os, "fstat", lambda _: SimpleNamespace(
        st_mode=mode, st_uid=uid, st_size=100,
    ))
    assert owner.read() is None


def test_legacy_fixed_primary_capture_survives_exit_but_not_socket_replacement(
    owner: alias.UnixAlias, monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner.record.unlink()
    owner.capture_previous(123)
    monkeypatch.setattr(alias, "identity_state", lambda pid, birth: (
        "dead" if (pid, birth) == (123, "native-birth") else "matching"
    ))
    assert owner.dead_identity() == (1, 2)
    owner.record.write_text("{")
    assert owner.dead_identity() is None
    owner.record.unlink()
    monkeypatch.setattr(alias, "socket_identity", lambda _: (3, 4))
    assert owner.dead_identity() is None


def test_old_cleanup_preserves_a_replaced_alias_and_current_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_vault import service

    monkeypatch.setattr(service, "run_dir", lambda: tmp_path)
    monkeypatch.setattr(generation, "home_dir", lambda: tmp_path)
    events: list[str] = []
    controller = generation.ServiceGeneration(cast(Any, SimpleNamespace()), cast(Any, SimpleNamespace()), [], [])
    controller.owned_sockets = {"old.sock": (1, 2), "fixed.sock": (3, 4)}
    monkeypatch.setattr(generation, "socket_identity", lambda path: (
        (1, 2) if path == "old.sock" else (5, 6)
    ))
    monkeypatch.setattr(service, "PID_FILE", str(tmp_path / "pid"))
    (tmp_path / "pid").write_text("123")
    monkeypatch.setattr(service, "clear_endpoint", lambda _: events.append("clear-own-endpoint"))
    monkeypatch.setattr(os, "unlink", lambda path: events.append(str(path)))
    controller.cleanup()
    assert events == ["clear-own-endpoint", "old.sock"]
    assert (tmp_path / "pid").read_text() == "123"


@pytest.mark.parametrize("foreign", ("none", "pid", "birth"))
def test_fixed_alias_cleanup_checks_owner_even_when_socket_inode_is_reused(
    owner: alias.UnixAlias, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, foreign: str,
) -> None:
    from agent_vault import service

    if foreign != "none":
        payload = json.loads(owner.record.read_text())
        payload[foreign] = os.getpid() + 1 if foreign == "pid" else "different-native-birth"
        owner.record.write_text(json.dumps(payload))
    monkeypatch.setattr(service, "run_dir", lambda: tmp_path)
    monkeypatch.setattr(service, "PID_FILE", str(tmp_path / "absent.pid"))
    monkeypatch.setattr(service, "SOCKET_PATH", owner.path)
    monkeypatch.setattr(service, "clear_endpoint", lambda _: None)
    monkeypatch.setattr(generation, "home_dir", lambda: tmp_path)
    monkeypatch.setattr(generation, "socket_identity", lambda _: (1, 2))
    controller = generation.ServiceGeneration(cast(Any, SimpleNamespace()), cast(Any, SimpleNamespace()), [], [])
    controller.unix_alias = owner
    controller.owned_sockets = {owner.path: (1, 2)}
    unlinked: list[str] = []
    monkeypatch.setattr(os, "unlink", lambda path: unlinked.append(str(path)))
    controller.cleanup()
    assert (owner.path in unlinked) is (foreign == "none")


@pytest.mark.parametrize("current", (False, True))
def test_alias_publication_rechecks_selection_under_the_publication_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, current: bool,
) -> None:
    from agent_vault import service

    monkeypatch.setattr(service, "run_dir", lambda: tmp_path)
    monkeypatch.setattr(generation, "home_dir", lambda: tmp_path)
    controller = generation.ServiceGeneration(cast(Any, SimpleNamespace()), cast(Any, SimpleNamespace()), [], [])
    monkeypatch.setattr(generation, "selected", lambda: current)
    monkeypatch.setattr(generation, "read_endpoint", lambda _: SimpleNamespace(
        pid=os.getpid(), installation_id=config.installation_id(),
    ))
    events: list[str] = []

    async def bind() -> None:
        events.append("bind")

    monkeypatch.setattr(controller, "_bind_legacy_aliases", bind)
    assert asyncio.run(controller._legacy_aliases()) is current
    assert events == (["bind"] if current else [])


def test_partial_restoration_retries_pipe_alias_without_static_tcp_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_vault import service

    monkeypatch.setattr(service, "run_dir", lambda: tmp_path)
    monkeypatch.setattr(generation, "home_dir", lambda: tmp_path)
    monkeypatch.setattr(service, "PIPE_PATH", "fixed.pipe")
    monkeypatch.setattr(service, "pipe_absent", lambda _: True)
    monkeypatch.setattr(generation, "selected", lambda: True)
    monkeypatch.setattr(generation, "read_endpoint", lambda _: SimpleNamespace(
        pid=os.getpid(), installation_id=config.installation_id(),
    ))
    controller = generation.ServiceGeneration(
        cast(Any, SimpleNamespace()),
        cast(Any, SimpleNamespace(callback=lambda _: object())),
        [],
        [],
    )
    controller.pipe = "suffixed.pipe"
    controller.port, controller.requested_port = 123, 0
    calls = {"pipe": 0, "tcp": 0}

    async def pipe(*_: object) -> list[object]:
        calls["pipe"] += 1
        return [] if calls["pipe"] == 1 else [object()]

    async def tcp(_port: int) -> None:
        calls["tcp"] += 1
        pytest.fail("legacy alias restoration must never bind a static TCP port")

    monkeypatch.setattr(service, "start_pipe_server", pipe)
    monkeypatch.setattr(controller, "_tcp", tcp)
    assert not asyncio.run(controller._legacy_aliases())
    assert asyncio.run(controller._legacy_aliases())
    assert calls == {"pipe": 2, "tcp": 0}


@pytest.mark.parametrize("available,error,expected", (
    (True, 0, False), (False, 2, True), (False, 5, False),
    (False, 121, False), (False, 231, False),
))
def test_named_pipe_absence_requires_native_not_found(
    monkeypatch: pytest.MonkeyPatch, available: bool, error: int, expected: bool,
) -> None:
    from agent_vault import winpipe

    monkeypatch.setattr(winpipe, "IS_WINDOWS", True)
    monkeypatch.setattr(winpipe, "_kernel32", lambda: SimpleNamespace(
        WaitNamedPipeW=lambda path, timeout: available,
        GetLastError=lambda: error,
    ))
    assert winpipe.pipe_absent("fixture.pipe") is expected


def test_writer_admission_waits_for_serialized_pid_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_vault import service
    from single_instance_lease import AlreadyRunningError

    monkeypatch.setattr(service, "run_dir", lambda: tmp_path)
    monkeypatch.setattr(generation, "home_dir", lambda: tmp_path)
    monkeypatch.setattr(generation, "selected", lambda: True)
    monkeypatch.setattr(generation, "read_endpoint", lambda _: SimpleNamespace(
        pid=os.getpid(), installation_id=config.installation_id(),
    ))
    state = {"blocked": True, "held": False}
    events: list[str] = []

    class Publication:
        def acquire(self) -> None:
            if state["blocked"]:
                raise AlreadyRunningError(tmp_path / "publication.lock", 123)
            state["held"] = True

        def release(self) -> None:
            state["held"] = False

    vault = SimpleNamespace(_runtime_can_work=False)
    controller = generation.ServiceGeneration(cast(Any, vault), cast(Any, SimpleNamespace()), [], [])
    controller.publication = cast(Any, Publication())
    controller.has_writer = True

    def publish() -> None:
        assert state["held"] and not vault._runtime_can_work
        events.append("pid")

    monkeypatch.setattr(controller, "_write_pid", publish)
    monkeypatch.setattr(service, "resolve_context", lambda: SimpleNamespace(
        kpdb=None, group=None, vault_name=None,
    ))
    monkeypatch.setattr(service, "get_registry", lambda: SimpleNamespace(
        run_startup=lambda *_: events.append("startup"),
    ))
    asyncio.run(controller.tick())
    assert not vault._runtime_can_work and not controller.hooks_started and not events
    state["blocked"] = False
    asyncio.run(controller.tick())
    assert vault._runtime_can_work and controller.hooks_started
    assert events == ["pid", "startup"]
