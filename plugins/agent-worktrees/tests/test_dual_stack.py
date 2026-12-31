"""Tests for dual-stack Happy Eyeballs connect and live ADO compatibility fixes."""

from __future__ import annotations

import errno
import select as stdlib_select
import socket
import threading
import time as stdlib_time
from typing import Any, cast

import pytest

from agent_worktrees.providers import azure_review_permissions, azure_thread_resolution, dual_stack
from agent_worktrees.providers.azure_observation_reads import (
    _DeadlineHTTPSConnection,
    _ReadDeadlineExpired,
)


def test_interleave_addrinfo_alternates_families_preserving_first_preference() -> None:
    v6_a = (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 443, 0, 0))
    v6_b = (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::2", 443, 0, 0))
    v4_a = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))
    assert dual_stack.interleave_addrinfo([v6_a, v6_b, v4_a]) == [v6_a, v4_a, v6_b]
    assert dual_stack.interleave_addrinfo([v4_a, v6_a, v6_b]) == [v4_a, v6_a, v6_b]


def test_connect_dual_stack_falls_back_when_ipv6_hangs(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unrouted IPv6 candidate that never becomes writable falls back to IPv4."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    accepted: list[socket.socket] = []

    def accept_once() -> None:
        conn, _ = listener.accept()
        accepted.append(conn)

    thread = threading.Thread(target=accept_once, daemon=True)
    thread.start()

    closed_fakes: list[bool] = []

    class _BlackholeSocket:
        def setblocking(self, _flag: bool) -> None:
            pass

        def connect_ex(self, _sa: object) -> int:
            return errno.EINPROGRESS

        def fileno(self) -> int:
            return -1

        def close(self) -> None:
            closed_fakes.append(True)

    real_socket_cls = socket.socket

    def fake_socket(
        af: int, socktype: int, proto: int = 0, fileno: int | None = None,
    ) -> Any:
        if fileno is None and af == socket.AF_INET6:
            return _BlackholeSocket()
        return real_socket_cls(af, socktype, proto, fileno=fileno)

    def fake_getaddrinfo(
        _host: str, _port: int, _af: int, _st: int,
    ) -> list[tuple[Any, ...]]:
        return [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:db8::1", port, 0, 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port)),
        ]

    real_select = stdlib_select.select

    def fake_select(
        rlist: list[Any], wlist: list[Any], xlist: list[Any], timeout: float | None,
    ) -> tuple[list[Any], list[Any], list[Any]]:
        real_w = [s for s in wlist if isinstance(s, real_socket_cls)]
        if not real_w:
            if timeout:
                stdlib_time.sleep(min(timeout, 0.02))
            return [], [], []
        return real_select(rlist, real_w, real_w, timeout)

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(socket, "socket", fake_socket)
    monkeypatch.setattr(stdlib_select, "select", fake_select)

    try:
        sock = dual_stack.connect_dual_stack(
            ("dev.azure.com", port), timeout=5.0, stagger=0.02,
        )
        try:
            assert sock.family == socket.AF_INET
            assert sock.gettimeout() == 5.0
            assert closed_fakes == [True]
        finally:
            sock.close()
    finally:
        thread.join(timeout=2)
        for conn in accepted:
            conn.close()
        listener.close()


def test_connect_dual_stack_single_family_resolves_once_and_reuses_addrinfo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    accepted: list[socket.socket] = []

    def accept_once() -> None:
        conn, _ = listener.accept()
        accepted.append(conn)

    thread = threading.Thread(target=accept_once, daemon=True)
    thread.start()

    lookups: list[tuple[str, int]] = []

    def fake_getaddrinfo(
        host: str, target_port: int, _af: int, _st: int,
    ) -> list[tuple[Any, ...]]:
        lookups.append((host, target_port))
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    try:
        sock = dual_stack.connect_dual_stack(("example.test", port), timeout=3.5)
        try:
            assert sock.family == socket.AF_INET
            assert sock.gettimeout() == 3.5
            assert lookups == [("example.test", port)]
        finally:
            sock.close()
    finally:
        thread.join(timeout=2)
        for conn in accepted:
            conn.close()
        listener.close()


def test_connect_dual_stack_aborts_without_dial_when_dns_exhausts_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [100.0]
    dialed: list[object] = []

    def fake_clock() -> float:
        return now[0]

    def slow_getaddrinfo(
        _host: str, _port: int, _af: int, _st: int,
    ) -> list[tuple[Any, ...]]:
        now[0] += 6.0
        return [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 443, 0, 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443)),
        ]

    def fail_socket(*args: Any, **kwargs: Any) -> Any:
        dialed.append((args, kwargs))
        raise AssertionError("socket must not be created after DNS exhausts budget")

    monkeypatch.setattr(socket, "getaddrinfo", slow_getaddrinfo)
    monkeypatch.setattr(socket, "socket", fail_socket)

    with pytest.raises(TimeoutError):
        dual_stack.connect_dual_stack(("dev.azure.com", 443), timeout=5.0, clock=fake_clock)
    assert dialed == []


def test_connect_dual_stack_aborts_fallback_dial_after_deadline_expires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [100.0]
    dialed: list[int] = []

    class _FailingSocket:
        def setblocking(self, _flag: bool) -> None:
            pass

        def connect_ex(self, _sa: object) -> int:
            return errno.EINPROGRESS

        def getsockopt(self, _level: int, _opt: int) -> int:
            return errno.ECONNREFUSED

        def close(self) -> None:
            pass

    def fake_clock() -> float:
        return now[0]

    def fake_getaddrinfo(
        _host: str, _port: int, _af: int, _st: int,
    ) -> list[tuple[Any, ...]]:
        return [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 443, 0, 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443)),
        ]

    def fake_socket(af: int, _socktype: int, _proto: int = 0) -> Any:
        dialed.append(af)
        if len(dialed) > 1:
            raise AssertionError("fallback candidate must not be dialed after deadline expires")
        return _FailingSocket()

    def fake_select(
        _r: list[Any], w: list[Any], _x: list[Any], _timeout: float | None,
    ) -> tuple[list[Any], list[Any], list[Any]]:
        now[0] = 105.0
        return [], list(w), []

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(socket, "socket", fake_socket)
    monkeypatch.setattr(stdlib_select, "select", fake_select)

    with pytest.raises(TimeoutError):
        dual_stack.connect_dual_stack(("dev.azure.com", 443), timeout=5.0, clock=fake_clock)
    assert dialed == [socket.AF_INET6]


def test_connect_dual_stack_rejects_late_writable_socket_after_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [100.0]
    closed: list[bool] = []

    class _LateSuccessSocket:
        def setblocking(self, _flag: bool) -> None:
            pass

        def connect_ex(self, _sa: object) -> int:
            return errno.EINPROGRESS

        def getsockopt(self, _level: int, _opt: int) -> int:
            return 0

        def close(self) -> None:
            closed.append(True)

    def fake_clock() -> float:
        return now[0]

    def fake_getaddrinfo(
        _host: str, _port: int, _af: int, _st: int,
    ) -> list[tuple[Any, ...]]:
        return [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 443, 0, 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443)),
        ]

    def fake_select(
        _r: list[Any], w: list[Any], _x: list[Any], _timeout: float | None,
    ) -> tuple[list[Any], list[Any], list[Any]]:
        now[0] += 6.0
        return [], list(w), []

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(socket, "socket", lambda *_a, **_k: _LateSuccessSocket())
    monkeypatch.setattr(stdlib_select, "select", fake_select)

    with pytest.raises(TimeoutError):
        dual_stack.connect_dual_stack(("dev.azure.com", 443), timeout=5.0, clock=fake_clock)
    assert closed == [True]


def test_connect_dual_stack_single_family_falls_back_after_early_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [100.0]
    attempted: list[object] = []

    class _MockSock:
        def __init__(self) -> None:
            self.timeout: float | None = None
            self.closed = False

        def settimeout(self, value: float | None) -> None:
            self.timeout = value

        def setblocking(self, _flag: bool) -> None:
            pass

        def connect(self, sa: object) -> None:
            attempted.append(sa)
            if len(attempted) == 1:
                now[0] += 1.0
                raise TimeoutError("early kernel ETIMEDOUT")

        def close(self) -> None:
            self.closed = True

    def fake_clock() -> float:
        return now[0]

    def fake_getaddrinfo(
        _host: str, _port: int, _af: int, _st: int,
    ) -> list[tuple[Any, ...]]:
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.2", 443)),
        ]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(socket, "socket", lambda *_a, **_k: _MockSock())

    sock = dual_stack.connect_dual_stack(("example.test", 443), timeout=5.0, clock=fake_clock)
    assert attempted == [("192.0.2.1", 443), ("192.0.2.2", 443)]
    assert cast(_MockSock, sock).timeout == 5.0


def test_deadline_https_connection_rejects_expired_budget_before_dial() -> None:
    conn = _DeadlineHTTPSConnection("dev.azure.com", deadline=10.0, clock=lambda: 10.5)
    with pytest.raises(_ReadDeadlineExpired):
        conn._create_connection(("dev.azure.com", 443), 20.0, None)


def test_review_permissions_accepts_ado_empty_guid_action_namespace() -> None:
    ns_id = "2e9eb7ed-3c0a-47d4-87c1-0ffdd275fd87"
    empty_guid = "00000000-0000-0000-0000-000000000000"
    project_id = "903f643a-235e-4677-a255-0493a789e68e"
    repo_id = "46da01e8-af8b-4857-a822-3489c6025943"
    calls: list[str] = []

    def read_json(url: str) -> dict[str, Any]:
        calls.append(url)
        if "/securitynamespaces" in url:
            return {
                "count": 1,
                "value": [{
                    "name": "Git Repositories",
                    "namespaceId": ns_id,
                    "separatorValue": "/",
                    "structureValue": 1,
                    "useTokenTranslator": True,
                    "readPermission": 2,
                    "actions": [
                        {"name": "GenericRead", "bit": 2, "namespaceId": empty_guid},
                        {"name": "PullRequestContribute", "bit": 16384, "namespaceId": empty_guid},
                    ],
                }],
            }
        return {"count": 2, "value": [True, True]}

    azure_review_permissions.require_review_permissions(
        read_json,
        scope={
            "endpoint": "https://dev.azure.com/example",
            "project_id": project_id,
            "repository_id": repo_id,
            "number": 1,
        },
        pr={
            "pullRequestId": 1,
            "targetRefName": "refs/heads/main",
            "repository": {"id": repo_id, "project": {"id": project_id}},
        },
    )
    assert len(calls) == 3


def test_thread_resolution_content_normalizes_patch_users_liked_omission() -> None:
    get_row: dict[str, Any] = {
        "id": 3,
        "status": "active",
        "lastUpdatedDate": "2026-12-11T07:00:00Z",
        "comments": [{"id": 1, "content": "note", "usersLiked": []}],
    }
    patch_omitted: dict[str, Any] = {
        "id": 3,
        "status": "closed",
        "lastUpdatedDate": "2026-12-11T07:01:00Z",
        "comments": [{"id": 1, "content": "note"}],
    }
    patch_null: dict[str, Any] = {
        "id": 3,
        "status": "closed",
        "lastUpdatedDate": "2026-12-11T07:01:00Z",
        "comments": [{"id": 1, "content": "note", "usersLiked": None}],
    }
    patch_edited: dict[str, Any] = {
        "id": 3,
        "status": "closed",
        "lastUpdatedDate": "2026-12-11T07:01:00Z",
        "comments": [{"id": 1, "content": "edited"}],
    }
    assert azure_thread_resolution._content(get_row) == azure_thread_resolution._content(patch_omitted)
    assert azure_thread_resolution._content(get_row) == azure_thread_resolution._content(patch_null)
    assert azure_thread_resolution._content(get_row) != azure_thread_resolution._content(patch_edited)

