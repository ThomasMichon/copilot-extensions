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
import asyncio
import subprocess
import traceback
from collections import Counter
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, cast

import pytest

from agent_bridge.session_host import codespace_transport, container_transport
from agent_bridge.session_host.deferred_cleanup import DeferredCleanup
from agent_bridge.session_host.host_inventory import HostInventoryError, strict_index_hosts
from agent_bridge.session_host.spawner import CodeSpaceSpawner, RemoteTransport
from agent_bridge.session_host.ssh_destination import SshDestinationError, SshTransportError
from agent_bridge.session_host.ssh_probe import probe_host
from agent_bridge.session_host.ssh_transport import MeshSshTransport, SshRemoteError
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


_STATE = "/home/u/.agent-bridge/session-hosts/host-s1.json"


class _RaisingTransport:
    def __init__(self, error: Exception) -> None:
        self.error = error

    async def run(self, command: str, *, timeout: float = 0.0) -> tuple[int, str, str]:
        del command, timeout
        raise self.error


@pytest.mark.asyncio
@pytest.mark.parametrize("handling", [False, True], ids=["plain", "in-handler"])
async def test_probe_host_passes_the_transport_destination_error_without_a_chain(
    handling: bool,
) -> None:
    given = SshDestinationError("the mesh SSH far side was not verified")

    error = await _araised(
        lambda: probe_host(_RaisingTransport(given), _STATE, timeout=5),
        handling=handling,
    )

    assert error is given
    assert type(error) is SshDestinationError
    _assert_unchained(error)


class _FailedFutureTransport:
    """Fails the way a failed awaited future does: thrown into the task."""

    boundary = "codespace"

    async def run(self, command: str, **_kwargs: object) -> tuple[int, str, str]:
        del command
        return await asyncio.ensure_future(self._fail())

    @staticmethod
    async def _fail() -> tuple[int, str, str]:
        await asyncio.sleep(0)
        raise ConnectionError("far-side read dropped")


@pytest.mark.asyncio
@pytest.mark.parametrize("handling", [False, True], ids=["plain", "in-handler"])
async def test_recovery_failing_after_a_suspended_read_carries_no_chain(handling: bool) -> None:
    spawner = CodeSpaceSpawner(
        cast(RemoteTransport, _FailedFutureTransport()), remote_dir="/home/u/.cache/hosts",
    )

    error = await _araised(lambda: spawner.recover_record("s1"), handling=handling)

    assert type(error) is ConnectionError
    assert str(error) == "far-side read dropped"
    _assert_unchained(error)


async def _remote_error(_deadline: float) -> object:
    raise SshRemoteError("mesh Session Host bundle check reply is malformed")


async def _backend_error(_deadline: float) -> object:
    raise RuntimeError(_REPLY)


@pytest.mark.asyncio
@pytest.mark.parametrize("handling", [False, True], ids=["plain", "in-handler"])
@pytest.mark.parametrize(("body", "expected"), [
    (_remote_error, SshRemoteError),
    (_backend_error, SshTransportError),
], ids=["own-error", "normalized"])
async def test_mesh_transport_bounded_errors_carry_no_chain(
    body: Callable[[float], Awaitable[object]], expected: type[Exception], handling: bool,
) -> None:
    bounded_self: Any = type("Bounded", (), {"_cleanup": DeferredCleanup()})()

    error = await _araised(
        lambda: MeshSshTransport._bounded(bounded_self, "command", 5, body),
        handling=handling,
    )

    assert type(error) is expected
    _assert_unchained(error)


# Every remaining exception chain in ``session_host``, by module, function and
# the chained name. Each links a diagnostic wrapper to an error the bridge
# deliberately surfaces (a cancellation, a launch or transport failure, a
# local timeout), never to a decoder or parser error holding a far-side value.
_DELIBERATE_CHAINS = Counter({
    ("codespace_transport.py", "codespace_provider_call", "failure"): 1,
    ("codespace_transport.py", "codespace_launch_ownership", "failure"): 1,
    ("container_transport.py", "_run_provider", "exc"): 1,
    ("endpoints.py", "wait_for_relay_serving", "last_error"): 1,
    # The relay readiness probe's failure and the relay start failure, each
    # wrapped as a credential relay readiness error.
    ("spawner.py", "_spawn", "exc"): 2,
    ("spawner.py", "_require_remote_cleanup", "failure"): 1,
})
# A ``raise`` inside a handler that keeps the handled exception as context:
# here a local signal caught by the enclosing ``except Exception`` at once.
_IMPLICIT_CONTEXTS = Counter({
    ("codespace_transport.py", "codespace_launch_ownership", "RuntimeError"): 1,
})
# ``from None`` kept only on the same-host private IPC channel, which never
# decodes a far-side reply: a missing event loop, a local listener or routing
# failure, a local handshake frame and a native peer's receipt.
_SAME_HOST_SUPPRESSED = Counter({
    ("private_attachment.py", "__init__", "None"): 1,
    ("private_attachment.py", "_check_owner", "None"): 1,
    ("private_attachment.py", "_check", "None"): 1,
    # A routing lock timeout and a local authority failure.
    ("private_attachment.py", "execute", "None"): 2,
    ("private_attachment.py", "read_ticket", "None"): 1,
    ("private_receipt.py", "decode_host_receipt", "None"): 1,
})


# A bare ``raise`` in a handler that can catch an ``Exception`` passes that
# error on as it is. An error retrieved from a task or an awaited call inside
# the caller's own ``except`` has picked up the caller's exception as
# ``__context__``, so a boundary that promises value-free errors with no chain
# re-raises through :func:`raise_unchained` instead. Each remaining pass-through
# is either not such a boundary or feeds one.
_BARE_RERAISES = Counter({
    # The provider's own failure, surfaced as itself (see its deliberate chain).
    ("codespace_transport.py", "codespace_provider_call", "Exception"): 1,
    # Already chained deliberately to the failure that left cleanup pending.
    ("codespace_transport.py", "codespace_launch_ownership", "RemoteSpawnCleanupPendingError"): 1,
    # Re-raises only the cancellation; a timeout becomes a deliberate chain.
    ("container_transport.py", "_run_provider",
     "(TimeoutError, asyncio.TimeoutError, asyncio.CancelledError)"): 1,
    # A fail-closed probe surfaces its transport failure for the deliberate
    # ``last_error`` chain in ``wait_for_relay_serving``.
    ("endpoints.py", "probe", "Exception"): 1,
    # Local filesystem and lock errors, never a far-side reply.
    ("host_index.py", "provision_root", "FileExistsError"): 1,
    ("host_index.py", "_locked_index", "AlreadyRunningError"): 1,
    # Same-host private IPC refusal (see ``_SAME_HOST_SUPPRESSED``).
    ("private_receipt.py", "decode_host_receipt", "PrivateIPCError"): 1,
    # Kept from normalization only; ``probe_host``, its one caller, unchains it.
    ("ssh_probe.py", "_probe_host", "SshDestinationError"): 1,
    # The unchaining re-raise itself.
    ("unchained.py", "raise_unchained", "Exception"): 1,
})
_RERAISES_ONLY_BASE = {"BaseException", "asyncio.CancelledError"}


# Occurrences per (module, function, chained name): two sites sharing a key
# count twice, so a new ``raise`` beside an allowed one changes the result.
_Found = Counter[tuple[str, str, str]]
# ``ast.TryStar`` (``except*``) exists from Python 3.11.
_TRY_NODES: tuple[type[ast.AST], ...] = tuple(
    getattr(ast, kind) for kind in ("Try", "TryStar") if hasattr(ast, kind)
)


def _caught(clause: ast.ExceptHandler) -> str:
    return ast.unparse(clause.type) if clause.type is not None else "BaseException"


def _scan(tree: ast.AST, name: str) -> tuple[_Found, _Found, _Found]:
    """Every ``raise`` in ``tree`` while an error is being handled: explicit
    chains, implicit contexts and bare re-raises, by function."""
    chains: _Found = Counter()
    implicit: _Found = Counter()
    bare: _Found = Counter()

    def visit(node: ast.AST, function: str, handler: str | None) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                visit(child, child.name, None)
                continue
            if isinstance(child, ast.Lambda):
                visit(child, function, None)
                continue
            if isinstance(child, ast.Raise) and child.exc is None:
                if handler is not None and handler not in _RERAISES_ONLY_BASE:
                    bare[name, function, handler] += 1
            elif isinstance(child, ast.Raise) and child.exc is not None:
                if child.cause is not None:
                    chains[name, function, ast.unparse(child.cause)] += 1
                elif handler is not None:
                    target = child.exc.func if isinstance(child.exc, ast.Call) else child.exc
                    implicit[name, function, ast.unparse(target)] += 1
            if isinstance(child, ast.ExceptHandler):
                visit(child, function, _caught(child))
            elif isinstance(child, _TRY_NODES):
                # ``try`` and ``try``/``except*`` share these fields. A
                # ``finally`` body runs while the ``try`` body's error is in
                # flight, which a ``raise`` there takes as context.
                statement = cast("ast.Try", child)
                for block, active in (
                    (statement.body, handler), (statement.orelse, handler),
                    (statement.finalbody, handler or "finally"),
                ):
                    visit(ast.Module(body=block, type_ignores=[]), function, active)
                for clause in statement.handlers:
                    visit(clause, function, _caught(clause))
            else:
                visit(child, function, handler)

    visit(tree, "<module>", None)
    return chains, implicit, bare


def _raises_in_handlers() -> tuple[_Found, _Found, _Found]:
    chains: _Found = Counter()
    implicit: _Found = Counter()
    bare: _Found = Counter()
    for path in sorted(_SESSION_HOST.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        found = _scan(tree, path.name)
        chains.update(found[0])
        implicit.update(found[1])
        bare.update(found[2])
    return chains, implicit, bare


_GUARD_PROBE = """
def in_handler():
    try:
        pass
    except Exception:
        raise ValueError("x")


def in_finally():
    try:
        pass
    finally:
        raise TypeError("z")


def in_a_try_inside_a_handler():
    try:
        pass
    except OSError:
        try:
            pass
        except KeyError:
            pass
        else:
            raise LookupError("w")
        finally:
            raise KeyError("y")


def suppressed():
    try:
        pass
    except Exception:
        raise ValueError("v") from None


def rethrown():
    try:
        pass
    except Exception:
        raise


def outside():
    raise RuntimeError("free")


def deferred():
    try:
        pass
    except Exception:
        def later():
            raise IndexError("later")


def twice(exc):
    try:
        pass
    except OSError:
        raise ValueError("first") from exc
    try:
        pass
    except OSError:
        raise ValueError("second") from exc
    try:
        pass
    except Exception:
        raise
    try:
        pass
    except Exception:
        raise
    try:
        pass
    except Exception:
        raise RuntimeError("a")
    try:
        pass
    except Exception:
        raise RuntimeError("b")
"""


def test_the_guard_sees_every_raise_while_an_error_is_handled() -> None:
    chains, implicit, bare = _scan(ast.parse(_GUARD_PROBE), "probe")

    assert implicit == Counter({
        ("probe", "in_handler", "ValueError"): 1,
        ("probe", "in_finally", "TypeError"): 1,
        ("probe", "in_a_try_inside_a_handler", "LookupError"): 1,
        ("probe", "in_a_try_inside_a_handler", "KeyError"): 1,
        # Two sites with one key count twice, so a second is never hidden.
        ("probe", "twice", "RuntimeError"): 2,
    })
    assert chains == Counter({("probe", "suppressed", "None"): 1, ("probe", "twice", "exc"): 2})
    assert bare == Counter({("probe", "rethrown", "Exception"): 1, ("probe", "twice", "Exception"): 2})


def test_session_host_raises_no_new_exception_chains() -> None:
    """``from None`` keeps the handled error on ``__context__``, and any other
    chain or ``raise`` in a handler attaches one: each needs a reason here."""
    chains, implicit, _bare = _raises_in_handlers()

    assert chains == _SAME_HOST_SUPPRESSED + _DELIBERATE_CHAINS
    assert implicit == _IMPLICIT_CONTEXTS


def test_session_host_passes_no_new_errors_through_bare() -> None:
    """A bare re-raise keeps whatever chain the error picked up on retrieval."""
    _chains, _implicit, bare = _raises_in_handlers()

    assert bare == _BARE_RERAISES


# Functions whose whole body is guarded: every failure, including one a later
# branch adds, leaves through ``raise_unchained`` with no chain, even when the
# function is awaited inside its caller's ``except`` (startup recovery is). An
# async boundary first yields once: a failure a failed awaited future delivers
# arrives through a throw into the task, and CPython chains every awaiting
# frame's handled exception onto whatever unwinds back through that throw.
_VALUE_FREE_BOUNDARIES = {
    ("spawner.py", "recover_record"),
    ("ssh_probe.py", "parse_probe_output"),
    ("ssh_probe.py", "probe_host"),
}


def _is_value_free_boundary(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    body = [
        statement for statement in function.body
        if not (isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant))
    ]
    guarded = body[0] if body else None
    exit_lines = ["raise_unchained(failure)"]
    if isinstance(function, ast.AsyncFunctionDef):
        exit_lines.insert(0, "await asyncio.sleep(0)")
    if len(body) != 1 + len(exit_lines) or not isinstance(guarded, ast.Try):
        return False
    handlers = guarded.handlers
    return (
        isinstance(guarded.body[-1], ast.Return)
        and not guarded.orelse and not guarded.finalbody and len(handlers) == 1
        and handlers[0].name is not None
        and [ast.unparse(line) for line in handlers[0].body] == [f"failure = {handlers[0].name}"]
        and [ast.unparse(line) for line in body[1:]] == exit_lines
    )


def test_value_free_boundaries_unchain_every_failure() -> None:
    boundaries = {
        (path.name, node.name)
        for path in sorted(_SESSION_HOST.glob("*.py"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and _is_value_free_boundary(node)
    }

    assert boundaries == _VALUE_FREE_BOUNDARIES
