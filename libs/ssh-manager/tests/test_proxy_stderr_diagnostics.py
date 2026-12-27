"""Unit tests for bounded per-process proxy broker stderr diagnostics."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import cast

import pytest

from ssh_manager import proxy as ssh_proxy


class _FakeProcess:
    """Weak-referenceable stand-in for asyncio.subprocess.Process."""


def test_take_proxy_stderr_returns_bounded_tail_and_clears_entry() -> None:
    broker = ssh_proxy._ProxyBroker(["dummy"], None, redact_diagnostics=False)
    broker._stderr_tail.extend(b"A" * 5000 + b"proxy: auth failed")
    del broker._stderr_tail[:-4096]
    proc = cast(asyncio.subprocess.Process, _FakeProcess())
    ssh_proxy._PROCESS_BROKERS[proc] = broker

    first = ssh_proxy.take_proxy_stderr(proc)
    assert len(first) == 4096
    assert first.endswith(b"proxy: auth failed")
    assert ssh_proxy.take_proxy_stderr(proc) == b""


def test_proxy_broker_withholds_captured_stderr_when_redacted() -> None:
    broker = ssh_proxy._ProxyBroker(["dummy"], None, redact_diagnostics=True)
    broker._stderr_tail.extend(b"secret-output")
    assert broker.captured_stderr() == b""

    proc = cast(asyncio.subprocess.Process, _FakeProcess())
    ssh_proxy._PROCESS_BROKERS[proc] = broker
    assert ssh_proxy.take_proxy_stderr(proc) == b""


def test_take_proxy_stderr_ignores_unbrokered_or_non_weakref_objects() -> None:
    proc = cast(asyncio.subprocess.Process, _FakeProcess())
    assert ssh_proxy.take_proxy_stderr(proc) == b""
    non_weak = cast(asyncio.subprocess.Process, SimpleNamespace())
    assert ssh_proxy.take_proxy_stderr(non_weak) == b""


def test_proxy_broker_serve_records_stderr_and_respects_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run(redact: bool) -> bytes:
        broker = ssh_proxy._ProxyBroker(["dummy"], None, redact_diagnostics=redact)

        class _FakeChild:
            def __init__(self) -> None:
                self.returncode: int | None = None
                self.stdin = SimpleNamespace(
                    write=lambda _b: None,
                    drain=self._noop,
                    close=lambda: None,
                )
                self.stdout = asyncio.StreamReader()
                self.stdout.feed_eof()
                self.stderr = asyncio.StreamReader()
                self.stderr.feed_data(b"proxy: tunnel unavailable\n")
                self.stderr.feed_eof()

            async def _noop(self) -> None:
                return None

            async def wait(self) -> int:
                self.returncode = 1
                return 1

        child = _FakeChild()

        async def _spawn_child() -> tuple[object, None]:
            return child, None

        async def _retire_child(*_args: object, **_kwargs: object) -> None:
            return None

        monkeypatch.setattr(broker, "_spawn_child", _spawn_child)
        monkeypatch.setattr(broker, "_retire_child", _retire_child)

        reader = asyncio.StreamReader()
        reader.feed_data(broker.capability.encode("ascii"))
        reader.feed_eof()

        class _FakeWriter:
            def __init__(self) -> None:
                self.transport = SimpleNamespace(abort=lambda: None)

            def write(self, _data: bytes) -> None:
                return None

            async def drain(self) -> None:
                return None

            def close(self) -> None:
                return None

            async def wait_closed(self) -> None:
                return None

        await broker._serve(reader, cast(asyncio.StreamWriter, _FakeWriter()))
        return broker.captured_stderr()

    assert asyncio.run(_run(redact=False)) == b"proxy: tunnel unavailable\n"
    assert asyncio.run(_run(redact=True)) == b""


def test_nested_proxy_stderr_propagates_to_parent_and_respects_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run(redact: bool) -> bytes:
        parent = ssh_proxy._ProxyBroker(["outer"], None, redact_diagnostics=redact)
        child_broker = ssh_proxy._ProxyBroker(["inner"], None, redact_diagnostics=redact)
        child_broker._stderr_tail.extend(b"inner-proxy: Permission denied\n")

        class _NestedProc:
            def __init__(self) -> None:
                self.returncode: int | None = 255
                self.stdout = asyncio.StreamReader()
                self.stdout.feed_eof()
                self.stderr = asyncio.StreamReader()
                self.stderr.feed_eof()

            async def wait(self) -> int:
                return 255

        nested_proc = cast(asyncio.subprocess.Process, _NestedProc())
        ssh_proxy._PROCESS_BROKERS[nested_proc] = child_broker

        async def _noop_retire(*_args: object, **_kwargs: object) -> None:
            return None

        async def _noop_cleanup(*_args: object, **_kwargs: object) -> None:
            return None

        monkeypatch.setattr(parent, "_retire_child", _noop_retire)
        monkeypatch.setattr(ssh_proxy, "run_process_cleanup", _noop_cleanup)

        class _FakeWriter:
            def __init__(self) -> None:
                self.transport = SimpleNamespace(abort=lambda: None)

            def close(self) -> None:
                return None

            async def wait_closed(self) -> None:
                return None

        parent._stderr_tail.extend(b"Connection closed by UNKNOWN port 65535\n")
        await parent._cleanup_connection(
            nested_proc, [], cast(asyncio.StreamWriter, _FakeWriter()), None,
        )
        return parent.captured_stderr()

    unredacted = asyncio.run(_run(redact=False))
    assert b"inner-proxy: Permission denied" in unredacted
    assert unredacted.index(b"inner-proxy: Permission denied") < unredacted.index(
        b"Connection closed by UNKNOWN"
    )
    assert asyncio.run(_run(redact=True)) == b""


def test_proxy_broker_withholds_truncated_leading_credential_fragment() -> None:
    broker = ssh_proxy._ProxyBroker(["dummy"], None, redact_diagnostics=False)
    # Simulate >4 KiB single-line credential whose `token=` prefix was dropped.
    broker._stderr_tail.extend(b"S" * 4096)
    broker._stderr_truncated = True
    assert broker.captured_stderr() == b""

    # When a complete line follows the truncated fragment, only the complete line survives.
    broker2 = ssh_proxy._ProxyBroker(["dummy"], None, redact_diagnostics=False)
    broker2._stderr_tail.extend(b"TRUNCATED_CREDENTIAL_FRAGMENT\nproxy: tunnel closed\n")
    broker2._stderr_truncated = True
    assert broker2.captured_stderr() == b"proxy: tunnel closed\n"

    # Truncation during nested merge also strips any partial leading line.
    parent = ssh_proxy._ProxyBroker(["outer"], None, redact_diagnostics=False)
    parent._stderr_tail.extend(b"outer: clean line\n")
    parent._merge_nested_stderr(b"token=" + b"X" * 5000 + b"\ninner: root cause\n")
    captured = parent.captured_stderr()
    assert b"XXXX" not in captured
    assert b"inner: root cause" in captured
    assert b"outer: clean line" in captured
