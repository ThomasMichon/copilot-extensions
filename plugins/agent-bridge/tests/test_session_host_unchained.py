"""Value-free Session Host errors carry no exception chain.

``raise Error(...) from None`` only hides the handled exception: it stays on
``__context__``, where a ``JSONDecodeError`` keeps the whole decoded reply in
``doc``. Every value-free error ``session_host`` raises from an ``except``
block, or while its caller is handling another exception, carries neither
``__cause__`` nor ``__context__``. The same-host private IPC refusals, which
never decode a far-side reply, are listed separately below.
"""

from __future__ import annotations

import ast
import subprocess
import traceback
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from agent_bridge.session_host import codespace_transport, container_transport
from agent_bridge.session_host.host_inventory import HostInventoryError, strict_index_hosts
from agent_bridge.session_host.strict_json import StrictJsonError, strict_loads
from agent_bridge.session_host.unchained import raise_unchained

_REPLY = "REPLY-SENTINEL-9c1e"
_CALLER = "CALLER-SENTINEL-4b7d"
_SESSION_HOST = Path(container_transport.__file__).resolve().parent


def _assert_unchained(error: BaseException) -> None:
    assert error.__cause__ is None
    assert error.__context__ is None
    rendered = "".join(traceback.format_exception(error))
    assert _REPLY not in rendered and _CALLER not in rendered, rendered


def _raised(call: Callable[[], object], *, handling: bool) -> BaseException:
    """The exception ``call`` raises, optionally inside the caller's handler."""
    if handling:
        try:
            raise ValueError(_CALLER)
        except ValueError:
            try:
                call()
            except Exception as error:
                return error
    else:
        try:
            call()
        except Exception as error:
            return error
    raise AssertionError("nothing was raised")


async def _araised(call: Callable[[], Awaitable[object]], *, handling: bool) -> BaseException:
    if handling:
        try:
            raise ValueError(_CALLER)
        except ValueError:
            try:
                await call()
            except Exception as error:
                return error
    else:
        try:
            await call()
        except Exception as error:
            return error
    raise AssertionError("nothing was raised")


_INVALID_REPLIES = {
    "syntax": '{"state": "' + _REPLY,
    "duplicate-name": '{"state": "' + _REPLY + '", "state": "gone"}',
    "nan": '{"state": "' + _REPLY + '", "n": NaN}',
    "infinity": '{"state": "' + _REPLY + '", "n": -Infinity}',
    "overflow": '{"state": "' + _REPLY + '", "n": 1e999}',
    "nesting": "[" * 100_000 + '"' + _REPLY + '"',
}


@pytest.mark.parametrize("handling", [False, True], ids=["plain", "in-handler"])
@pytest.mark.parametrize("reply", list(_INVALID_REPLIES.values()), ids=list(_INVALID_REPLIES))
def test_strict_json_errors_carry_no_chain(reply: str, handling: bool) -> None:
    error = _raised(lambda: strict_loads(reply), handling=handling)

    assert type(error) is StrictJsonError
    _assert_unchained(error)


def test_raise_unchained_raises_the_given_error_without_the_handled_one() -> None:
    given = RuntimeError("value-free")
    error = _raised(lambda: raise_unchained(given), handling=True)

    assert error is given
    assert error.__suppress_context__
    _assert_unchained(error)


@pytest.mark.parametrize("handling", [False, True], ids=["plain", "in-handler"])
@pytest.mark.parametrize("wire", [
    b'{"version": 1, "hosts": {"' + _REPLY.encode() + b'"',
    b'{"version": 1, "hosts": {}, "hosts": {"' + _REPLY.encode() + b'": {}}}',
    b'{"version": 1, "hosts": {"' + _REPLY.encode() + b'": NaN}}',
    b'\xff' + _REPLY.encode(),
], ids=["syntax", "duplicate-name", "nan", "utf-8"])
def test_host_inventory_decode_errors_carry_no_chain(wire: bytes, handling: bool) -> None:
    error = _raised(lambda: strict_index_hosts(wire), handling=handling)

    assert type(error) is HostInventoryError
    _assert_unchained(error)


async def _provider_reply(*_args: Any, **_kwargs: Any) -> tuple[int, bytes, bytes]:
    return 0, b'{"container_id": "' + _REPLY.encode(), b""


_TARGET = {"name": "example-1", "provider_command": ["provider"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("handling", [False, True], ids=["plain", "in-handler"])
@pytest.mark.parametrize("call", [
    lambda: container_transport.prepare_container_session_host(dict(_TARGET), None),
    lambda: container_transport.container_state(dict(_TARGET)),
    lambda: container_transport.recreate_container_for_parity(
        dict(_TARGET), expected_container_id="a1b2c3d4e5f6", timeout=1,
    ),
    lambda: container_transport.ContainerTransport(
        "example-1", {"host_alias": "agent-container-example-1"},
        state_command=["provider", "session-host-state", "example-1"],
    ).is_running(),
], ids=["prepare", "state", "recreate", "is-running"])
async def test_container_provider_json_errors_carry_no_chain(
    monkeypatch: pytest.MonkeyPatch, call: Callable[[], Awaitable[object]], handling: bool,
) -> None:
    monkeypatch.setattr(container_transport, "_run_provider", _provider_reply)

    error = await _araised(call, handling=handling)

    assert type(error) is RuntimeError
    assert "invalid" in str(error)
    _assert_unchained(error)


def _gh_invalid_json(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], 0, '{"name": "' + _REPLY, "")


def _gh_missing(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
    raise OSError(_REPLY)


def _gh_timed_out(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
    # A timed-out lookup keeps whatever it had read on ``output``.
    raise subprocess.TimeoutExpired("gh", 30, output=_REPLY.encode())


@pytest.mark.asyncio
@pytest.mark.parametrize("handling", [False, True], ids=["plain", "in-handler"])
@pytest.mark.parametrize(("run", "message"), [
    (_gh_invalid_json, "invalid JSON"),
    (_gh_missing, "lookup failed"),
    (_gh_timed_out, "lookup failed"),
], ids=["invalid-json", "missing-gh", "timed-out"])
async def test_codespace_availability_errors_carry_no_chain(
    monkeypatch: pytest.MonkeyPatch,
    run: Callable[..., subprocess.CompletedProcess[str]],
    message: str,
    handling: bool,
) -> None:
    monkeypatch.setenv("GH_TOKEN", "ambient-token")
    monkeypatch.setattr(subprocess, "run", run)

    error = await _araised(
        lambda: codespace_transport.CodeSpaceTransport("example-target").is_running(),
        handling=handling,
    )

    assert type(error) is RuntimeError
    assert message in str(error)
    assert error.__cause__ is None
    if handling:
        # The lookup runs in a worker thread; re-raising its error in an
        # awaiting handler attaches only that caller's own exception.
        assert type(error.__context__) is ValueError
        assert str(error.__context__) == _CALLER
        assert error.__context__.__context__ is None
    else:
        assert error.__context__ is None
    assert _REPLY not in "".join(traceback.format_exception(error))


# Every remaining exception chain in ``session_host``, by module, function and
# the chained name. Each links a diagnostic wrapper to an error the bridge
# deliberately surfaces (a cancellation, a launch or transport failure, a
# local timeout), never to a decoder or parser error holding a far-side value.
_DELIBERATE_CHAINS = {
    ("codespace_transport.py", "codespace_provider_call", "failure"),
    ("codespace_transport.py", "codespace_launch_ownership", "failure"),
    ("container_transport.py", "_run_provider", "exc"),
    ("endpoints.py", "wait_for_relay_serving", "last_error"),
    ("spawner.py", "_spawn", "exc"),
    ("spawner.py", "_require_remote_cleanup", "failure"),
}
# A ``raise`` inside a handler that keeps the handled exception as context:
# here a local signal caught by the enclosing ``except Exception`` at once.
_IMPLICIT_CONTEXTS = {
    ("codespace_transport.py", "codespace_launch_ownership", "RuntimeError"),
}
# ``from None`` kept only on the same-host private IPC channel, which never
# decodes a far-side reply: a missing event loop, a local listener or routing
# failure, a local handshake frame and a native peer's receipt.
_SAME_HOST_SUPPRESSED = {
    ("private_attachment.py", "__init__", "None"),
    ("private_attachment.py", "_check_owner", "None"),
    ("private_attachment.py", "_check", "None"),
    ("private_attachment.py", "execute", "None"),
    ("private_attachment.py", "read_ticket", "None"),
    ("private_receipt.py", "decode_host_receipt", "None"),
}


def _raises_in_handlers() -> tuple[set[tuple[str, str, str]], set[tuple[str, str, str]]]:
    chains: set[tuple[str, str, str]] = set()
    implicit: set[tuple[str, str, str]] = set()
    for path in sorted(_SESSION_HOST.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))

        def visit(node: ast.AST, function: str, in_handler: bool, name: str = path.name) -> None:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    visit(child, child.name, False)
                    continue
                if isinstance(child, ast.Lambda):
                    visit(child, function, False)
                    continue
                if isinstance(child, ast.Raise) and child.exc is not None:
                    if child.cause is not None:
                        chains.add((name, function, ast.unparse(child.cause)))
                    elif in_handler:
                        target = child.exc.func if isinstance(child.exc, ast.Call) else child.exc
                        implicit.add((name, function, ast.unparse(target)))
                visit(child, function, in_handler or isinstance(child, ast.ExceptHandler))

        visit(tree, "<module>", False)
    return chains, implicit


def test_session_host_raises_no_new_exception_chains() -> None:
    """``from None`` keeps the handled error on ``__context__``, and any other
    chain or ``raise`` in a handler attaches one: each needs a reason here."""
    chains, implicit = _raises_in_handlers()

    assert {chain for chain in chains if chain[2] == "None"} == _SAME_HOST_SUPPRESSED
    assert chains - _SAME_HOST_SUPPRESSED == _DELIBERATE_CHAINS
    assert implicit == _IMPLICIT_CONTEXTS
