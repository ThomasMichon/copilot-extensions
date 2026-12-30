"""Ordinary cutover can preserve a releasing obligation without concluding it."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import httpx
import pytest
from zdd import routing
from zdd.cutover import CutoverOrchestrator

from agent_dispatch import __version__
from agent_dispatch.client import DispatchClient
from agent_dispatch.client_errors import DispatchError
from agent_dispatch.publication_lease import ordinary_coordinated_routing
from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_common import Task

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux queue inode control")

_TOKEN = "isolated-cutover-fixture"
_SERVE = """
import sys
from agent_dispatch.config import Config
from agent_dispatch.server import serve
serve(
    Config(host="127.0.0.1", port=int(sys.argv[1]), db_path=sys.argv[2], token=sys.argv[3]),
    passive=sys.argv[4] == "passive",
)
"""
_OBLIGATION = (
    "key", "task_id", "attempt", "state", "session_handle", "worktree",
    "worktree_ownership", "release_requested", "release_disposition",
    "exclusive_key", "exclusive_released", "conclusion_state",
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _client(url: str) -> DispatchClient:
    return DispatchClient(url, token=_TOKEN, timeout=1, transport=httpx.HTTPTransport(trust_env=False))


def _responsive(host: str, port: int) -> bool:
    try:
        with _client(f"http://{host}:{port}") as client:
            return client.health().get("status") == "ok"
    except (DispatchError, httpx.TransportError, OSError):
        return False


def _stop_owned(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def _holds_queue(process: subprocess.Popen[bytes], database: Path, identity: os.stat_result) -> bool:
    for entry in (Path("/proc") / str(process.pid) / "fd").iterdir():
        try:
            if os.readlink(entry) == str(database) and os.path.samestat(entry.stat(), identity):
                return True
        except FileNotFoundError:
            continue
    return False


def _obligation(route: routing.Endpoint, key: str) -> dict[str, Any]:
    with _client(route.base_url) as client:
        row = client.get_reservation(key)
    return {field: row[field] for field in _OBLIGATION}


def test_ordinary_cutover_preserves_still_releasing_reservation_on_same_queue(tmp_path: Path) -> None:
    home, install, routes = (tmp_path / name for name in ("home", "install", "routing"))
    for path in (home, install, routes):
        path.mkdir()
    (install / "current-version").write_text(__version__ + "\n", encoding="utf-8")
    database = install / "tasks.db"
    queue = TaskQueue(database)
    try:
        task = queue.create(
            "isolated cutover task", repo="example.invalid/fixture/queue", exclusive_key="fixture-exclusive",
        )
        assert isinstance(task, Task)
        reservation, acquired = queue.reserve_spawn(task.id)
        assert acquired
        queue.record_spawn_worktree(
            reservation.key, "fixture-created", ownership="created", creating_host="fixture-host",
            driver="agent-dispatch",
        )
        releasing = queue.request_spawn_release(reservation.key, detail="unsettled fixture")
        assert releasing.state == "releasing" and not releasing.exclusive_released
    finally:
        queue.close()
    identity = database.stat()
    clean_env = {key: os.environ[key] for key in ("PATH", "PYTHONPATH", "LANG") if key in os.environ}
    clean_env.update({
        "HOME": str(home), "XDG_STATE_HOME": str(home / "state"), "XDG_CONFIG_HOME": str(home / "config"),
        "AGENT_DISPATCH_INSTALL_DIR": str(install), "AGENT_DISPATCH_ROUTING_DIR": str(routes),
        "AGENT_DISPATCH_RUN_DIR": str(install / "run"), "COPILOT_EXTENSIONS_TEST_CONTAINED": "1",
    })
    with ExitStack() as stack:
        def launch(port: int, role: str) -> subprocess.Popen[bytes]:
            log = stack.enter_context((tmp_path / f"{role}.log").open("wb"))
            process = subprocess.Popen(
                [sys.executable, "-c", _SERVE, str(port), str(database), _TOKEN, role],
                cwd=install, env={**clean_env, "AGENT_DISPATCH_PORT": str(port)},
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            )
            stack.callback(_stop_owned, process)
            return process

        old_port = _free_port()
        old = launch(old_port, "active")
        deadline = time.monotonic() + 8
        while not _responsive("127.0.0.1", old_port):
            assert old.poll() is None and time.monotonic() < deadline, (
                tmp_path / "active.log"
            ).read_text(encoding="utf-8")
            time.sleep(.025)
        predecessor = routing.read_active_endpoint(routes)
        assert predecessor is not None and predecessor.pid == old.pid
        assert _holds_queue(old, database, identity)
        before = _obligation(predecessor, reservation.key)
        candidates: list[subprocess.Popen[bytes]] = []

        def spawn_passive(port: int) -> subprocess.Popen[bytes]:
            candidate = launch(port, "passive")
            candidates.append(candidate)
            return candidate

        result = CutoverOrchestrator(
            routes, bind="127.0.0.1", version=__version__, service="agent-dispatch",
            spawn_passive=spawn_passive, health_check=_responsive, make_client=_client,
            pick_free_port=_free_port,
            routing_mod=ordinary_coordinated_routing(routing, install, __version__),
        ).run(health_timeout=8, drain_timeout=5, poll=.05, force=False)
        assert result.ok, result.to_dict()
        assert old.wait(timeout=5) == 0
        (successor,) = candidates
        active = routing.read_active_endpoint(routes)
        assert active is not None and active.pid == successor.pid
        assert _holds_queue(successor, database, identity)
        after = _obligation(active, reservation.key)
        assert after == before
        assert after["state"] == "releasing" and after["exclusive_released"] is False
