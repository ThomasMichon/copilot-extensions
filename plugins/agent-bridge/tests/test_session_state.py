"""Tests for the single session-state write point (``session_state.publish``)."""

from __future__ import annotations

import ast
import asyncio
import logging
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_bridge import session_state
from agent_bridge.db import Database
from agent_bridge.session_manager import SessionManager
from agent_bridge.session_state import STRICT_ENV, hydrating, install_write_check, publish
from agent_bridge.session_status import SessionStatus

SRC = Path(session_state.__file__).parent
FIELDS = {"status", "client", "_prompt_task"}
# Same-named attributes of objects that are not sessions.
NOT_SESSION = {
    ("acp_client.py", "existing.status"),  # a ToolCallRecord update
}


def _strings(node: ast.AST | None, constants: dict[str, set[str]]) -> set[str] | None:
    """The strings ``node`` can name, or ``None`` when they can't be determined."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, ast.Name):
        return constants.get(node.id)
    if isinstance(node, (ast.Tuple, ast.List)):
        values = [_strings(item, constants) for item in node.elts]
        if any(value is None for value in values):
            return None
        return set().union(*(value for value in values if value is not None))
    return None


def _setattr_names(
    call: ast.Call, loops: dict[str, ast.AST], constants: dict[str, set[str]],
) -> set[str] | None:
    """The attribute names a ``setattr`` call can write, or ``None`` if unknown."""
    name = call.args[1]
    if isinstance(name, ast.Name) and name.id not in constants and name.id in loops:
        return _strings(loops[name.id], constants)
    return _strings(name, constants)


def _direct_writes() -> list[str]:
    found: list[str] = []

    def visit(node: ast.AST, path: Path, function: str | None, loops: dict[str, ast.AST],
              constants: dict[str, set[str]]) -> None:
        name = path.relative_to(SRC).as_posix()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        if isinstance(node, (ast.For, ast.AsyncFor)) and isinstance(node.target, ast.Name):
            loops = {**loops, node.target.id: node.iter}
        if (
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id == "setattr" and len(node.args) == 3
        ):
            names = _setattr_names(node, loops, constants)
            if names is None or names & FIELDS:
                found.append(f"{name}:{node.lineno}: {ast.unparse(node)}")
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                for item in ast.walk(target):
                    if not (
                        isinstance(item, ast.Attribute) and item.attr in FIELDS
                        and isinstance(item.ctx, ast.Store)
                    ):
                        continue
                    own_init = (
                        function == "__init__" and isinstance(item.value, ast.Name)
                        and item.value.id == "self"
                    )
                    if not own_init and (name, ast.unparse(item)) not in NOT_SESSION:
                        found.append(f"{name}:{node.lineno}: {ast.unparse(item)}")
        for child in ast.iter_child_nodes(node):
            visit(child, path, function, loops, constants)

    for path in sorted(SRC.rglob("*.py")):
        if path.name != "session_state.py":
            tree = ast.parse(path.read_text(encoding="utf-8"))
            constants: dict[str, set[str]] = {}
            for statement in tree.body:  # module-level string and string-tuple constants
                if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
                    target = statement.targets[0]
                    values = _strings(statement.value, constants)
                    if isinstance(target, ast.Name) and values is not None:
                        constants[target.id] = values
            visit(tree, path, None, {}, constants)
    return found


def test_session_fields_are_written_only_through_publish() -> None:
    assert _direct_writes() == [], (
        "Write a session's status, client or _prompt_task with session_state.publish()"
    )


@pytest.fixture
def check() -> Iterator[list[object]]:
    seen: list[object] = []
    previous = install_write_check(lambda session: seen.append(session))
    try:
        yield seen
    finally:
        install_write_check(previous)


def test_publish_sets_only_the_given_fields(check: list[object]) -> None:
    session = SimpleNamespace(status="idle", client="old", _prompt_task="task")
    publish(session, status="stopped", client=None)
    assert (session.status, session.client, session._prompt_task) == ("stopped", None, "task")
    publish(session, prompt_task=None)
    assert session._prompt_task is None
    assert check == [session, session]


def test_publish_needs_a_field() -> None:
    with pytest.raises(TypeError):
        publish(SimpleNamespace())


def test_install_write_check_returns_the_previous_check() -> None:
    def first(session: object) -> None:
        return None

    def second(session: object) -> None:
        return None

    original = install_write_check(first)
    try:
        assert install_write_check(second) is first
    finally:
        assert install_write_check(original) is second


def test_default_check_flags_writes_off_the_loop_once(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(STRICT_ENV, raising=False)
    monkeypatch.setattr(session_state, "_warned", set())
    caplog.set_level(logging.WARNING, logger="agent-bridge")
    session = SimpleNamespace(status="idle")

    for status in ("running", "stopped"):
        publish(session, status=status)

    assert session.status == "stopped"
    flagged = [r.getMessage() for r in caplog.records if "session state written" in r.getMessage()]
    assert len(flagged) == 1
    assert "outside an event loop thread" in flagged[0]
    assert __file__ in flagged[0]


def test_default_check_allows_writes_on_the_loop(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(STRICT_ENV, "1")
    caplog.set_level(logging.WARNING, logger="agent-bridge")
    session = SimpleNamespace(status="idle")

    async def write() -> None:
        publish(session, status="running")

    asyncio.run(write())

    assert session.status == "running"
    assert not [r for r in caplog.records if "session state written" in r.getMessage()]


def test_strict_mode_raises_before_writing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(STRICT_ENV, "1")
    previous = install_write_check(lambda session: "outside the session owner")
    session = SimpleNamespace(status="idle", client="client")
    try:
        with pytest.raises(RuntimeError, match="outside the session owner"):
            publish(session, status="stopped", client=None)
    finally:
        install_write_check(previous)
    assert (session.status, session.client) == ("idle", "client")


def test_hydrating_exempts_writes_only_inside_its_context(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(STRICT_ENV, "1")
    session = SimpleNamespace(status="running")

    with hydrating():
        publish(session, status="stopped")

    assert session.status == "stopped"
    with pytest.raises(RuntimeError, match="outside an event loop thread"):
        publish(session, status="idle")


def test_hydrating_covers_a_worker_thread_but_not_the_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(STRICT_ENV, "1")
    previous = install_write_check(lambda session: "outside the session owner")
    session = SimpleNamespace(status="running")

    def load() -> None:
        with hydrating():
            publish(session, status="stopped")

    async def main() -> None:
        await asyncio.to_thread(load)
        publish(session, status="idle")

    try:
        with pytest.raises(RuntimeError, match="outside the session owner"):
            asyncio.run(main())
    finally:
        install_write_check(previous)
    assert session.status == "stopped"


def test_manager_construction_without_a_loop_hydrates_in_strict_mode(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(STRICT_ENV, "1")
    tmp_db.create_session("s1", "test", None, ".", "local", "running", time.time())

    session = SessionManager(tmp_db).get_session("s1")

    assert session is not None and session.status == SessionStatus.STOPPED
