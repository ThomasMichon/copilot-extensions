"""Explicit native process proof; not an installed-consumer or durability claim."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
import contextlib
import importlib.util
import json
import os
from pathlib import Path
import sys
from typing import Any, cast

import pytest
from agent_procutil._daemon_instance_identity import birth_identity, identity_state
from agent_procutil.daemon_instances import InstanceCleanupResult, daemon_test_lifecycle, inspect_instances

from agent_mcp.ipc import request_via_socket
from agent_mcp.serve import flip_data_handle

_spec = importlib.util.spec_from_file_location(
    "generation_native_fixture", Path(__file__).with_name("generation_native_fixture.py"),
)
if _spec is None or _spec.loader is None:
    raise RuntimeError("The native generation fixture is unavailable")
fixture = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fixture)


@contextlib.asynccontextmanager
async def _handover_teardown(
    clients: list[asyncio.subprocess.Process], handles: list[Path],
    processes: list[asyncio.subprocess.Process], *, timeout: float = 10,
) -> AsyncIterator[None]:
    failures: list[tuple[str, BaseException]] = []

    async def collect(stage: str, operations: Sequence[Awaitable[object]]) -> None:
        results = await asyncio.gather(
            *(asyncio.wait_for(operation, timeout) for operation in operations),
            return_exceptions=True,
        )
        failures.extend((stage, result) for result in results if isinstance(result, BaseException))

    async def drain_output(stream: asyncio.StreamReader | None) -> None:
        if stream is not None:
            while await stream.read(16_384):
                pass

    async def reap(process: asyncio.subprocess.Process) -> None:
        results = await asyncio.gather(
            drain_output(process.stdout), drain_output(process.stderr), process.wait(),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result

    async def shutdown(handle: Path) -> None:
        with contextlib.suppress(OSError):
            await fixture.shutdown(handle)

    async def cleanup() -> None:
        for process in clients:
            if process.stdin is not None:
                try:
                    process.stdin.close()
                except OSError as error:
                    failures.append(("client stdin close", error))
        await collect("client exit", [reap(process) for process in clients])
        await collect("backend shutdown", [shutdown(handle) for handle in handles])
        await collect("backend exit", [reap(process) for process in processes if process not in clients])

    try:
        yield
    except BaseException as primary:
        await cleanup()
        add_note = getattr(primary, "add_note", None)
        if callable(add_note):
            for stage, error in failures:
                add_note(f"Native handover teardown also failed at {stage}: {type(error).__name__}")
        raise
    else:
        await cleanup()
        if failures:
            stage, error = failures[0]
            raise AssertionError(f"Native handover teardown failed at {stage}") from error


@pytest.mark.parametrize("primary_failure", [True, False])
async def test_handover_teardown_drains_pipes_and_preserves_the_first_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, primary_failure: bool,
) -> None:
    calls: list[str] = []

    class Actor:
        stdin = None

        def __init__(self, name: str, *, stalled: bool = False) -> None:
            self.name = name
            self.stalled = stalled
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()
            for pipe in (self.stdout, self.stderr):
                pipe.feed_data(b"fixture")
                pipe.feed_eof()

        async def wait(self) -> int:
            calls.append(self.name)
            while not self.stdout.at_eof() or not self.stderr.at_eof():
                await asyncio.sleep(0)
            if self.stalled:
                raise TimeoutError
            return 0

    async def shutdown(handle: Path) -> None:
        calls.append(handle.name)

    monkeypatch.setattr(fixture, "shutdown", shutdown)
    client, backend = Actor("client-wait", stalled=True), Actor("backend-wait")
    original = AssertionError("original conduit assertion")
    with pytest.raises(AssertionError) as failure:
        async with _handover_teardown(
            [cast(asyncio.subprocess.Process, client)], [tmp_path / "backend-shutdown"],
            [cast(asyncio.subprocess.Process, actor) for actor in (client, backend)], timeout=1,
        ):
            if primary_failure:
                raise original
    assert calls == ["client-wait", "backend-shutdown", "backend-wait"]
    assert client.stdout.at_eof() and client.stderr.at_eof()
    assert backend.stdout.at_eof() and backend.stderr.at_eof()
    if primary_failure:
        assert failure.value is original
        assert getattr(original, "__notes__", []) == [
            "Native handover teardown also failed at client exit: TimeoutError",
        ]
    else:
        assert "client exit" in str(failure.value)
        assert isinstance(failure.value.__cause__, TimeoutError)


@pytest.fixture
def tmp_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("h")


@pytest.mark.timeout(180)
@pytest.mark.parametrize("keeper_start", [
    "explicit", "launcher", "receiver",
    pytest.param(
        "optional", marks=pytest.mark.skipif(
            not sys.platform.startswith("linux"), reason="optional receiver requires Linux",
        ),
    ),
])
async def test_native_slots_reattach_original_conduit_without_reinitializing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    record_testsuite_property: Callable[[str, object], None], keeper_start: str,
) -> None:
    monkeypatch.setenv("UV_OFFLINE", "1")
    cache = Path(os.environ["COPILOT_EXTENSIONS_TEST_VENV_ROOT"]) / ".uv-cache"
    monkeypatch.setenv("UV_CACHE_DIR", str(cache))
    home = tmp_path / "home"
    home.mkdir()
    actor = tmp_path / "actor.py"
    actor.write_text(fixture.ACTOR, encoding="utf-8")
    upstream = tmp_path / "upstream.py"
    upstream.write_text(fixture.UPSTREAM, encoding="utf-8")
    config = home / "bridge.json"
    config.write_text(json.dumps({
        "server": {"type": "stdio", "command": [sys.executable, str(upstream)]},
        "auth": {"kind": "none"},
    }), encoding="utf-8")
    # The keeper adds a custody-v1 directory inside the runner's temp path.
    fixed = home / "mcp.sock"
    keeper = fixed.parent / "custody-v1" / fixed.name
    processes: list[asyncio.subprocess.Process] = []
    clients: list[asyncio.subprocess.Process] = []
    handles: list[Path] = []
    upstreams: list[tuple[int, str]] = []
    caller_identities: list[tuple[int, str]] = []
    launch_traces: dict[asyncio.subprocess.Process, str] = {}
    owner_receipts: dict[asyncio.subprocess.Process, Path] = {}
    backend_traces: dict[int, str] = {}
    cleanup: list[InstanceCleanupResult] = []
    with contextlib.ExitStack() as retained:
        root, slots = fixture.build_runtimes(tmp_path, retained)
        with daemon_test_lifecycle(
            owner="native-mcp-handover", registry_root=tmp_path / "instances",
            cleanup_results=cleanup,
        ) as lifetime:
            environment = dict(
                os.environ, **lifetime, HOME=str(home), USERPROFILE=str(home),
                AGENT_MCP_HOME=str(home), AGENT_MCP_SERVE_SOCKET=str(fixed),
                AGENT_MCP_INSTALL_DIR=str(root),
            )
            for key in ("PYTHONPATH", "AGENT_MCP_CONTROL_TOKEN", "VIRTUAL_ENV"):
                environment.pop(key, None)

            async def start(label: str, role: str, handle: Path) -> asyncio.subprocess.Process:
                trace = f"{label}:{role}:{len(processes)}"
                receipt = home / f"{label}-{role}-{len(processes)}.owner.json"
                traced = {
                    **environment, "COPILOT_EXTENSIONS_BOOT_TRACE": "1",
                    "COPILOT_EXTENSIONS_BOOT_TRACE_PLUGIN": "agent-mcp",
                    "COPILOT_EXTENSIONS_BOOT_TRACE_SHIM_START_MS": trace,
                }
                process: asyncio.subprocess.Process = await fixture.spawn(
                    slots[label][1], actor, role, root, handle, fixed, config, traced, home,
                    owner_receipt=receipt if role in {
                        "conduit-optional", "conduit-receiver",
                    } else None,
                )
                processes.append(process)
                launch_traces[process] = trace
                owner_receipts[process] = receipt
                return process

            async def backend(
                label: str, suffix: str = "",
            ) -> tuple[asyncio.subprocess.Process, Path, int]:
                (root / "current-version").write_text(slots[label][0], encoding="utf-8")
                handle = fixed.parent / f"{label}{suffix}.sock"
                process = await start(label, "backend", handle)
                handles.append(handle)
                reply: dict[str, Any] = await fixture.eventually(
                    lambda: request_via_socket(handle, {"op": "ping"}),
                )
                assert reply["version"] == slots[label][0]
                assert reply["runtime_root"] == str(root)
                assert reply["custody_backend"]
                backend_traces[reply["pid"]] = launch_traces[process]
                flip_data_handle(handle, legacy_path=fixed)
                return process, handle, reply["pid"]

            async def client(label: str) -> tuple[asyncio.subprocess.Process, dict[str, Any]]:
                role = {
                    "explicit": "conduit", "launcher": "conduit-launcher",
                    "optional": "conduit-optional", "receiver": "conduit-receiver",
                }[keeper_start]
                process = await start(label, role, fixed)
                clients.append(process)
                if keeper_start in {"optional", "receiver"}:
                    async def owner_record() -> dict[str, Any]:
                        record: dict[str, Any] = json.loads(
                            owner_receipts[process].read_text(encoding="utf-8"),
                        )
                        return record
                    owner = await fixture.eventually(owner_record)
                    # Windows venv Python may interpose a forwarding process.
                    if os.name != "nt":
                        assert owner["owner_pid"] == process.pid
                    assert owner["owner_birth"] == birth_identity(owner["owner_pid"])
                    assert owner["conduit_pid"] != owner["owner_pid"]
                    caller_identities.extend([
                        (owner["owner_pid"], owner["owner_birth"]),
                        (owner["conduit_pid"], owner["conduit_birth"]),
                    ])
                await fixture.send(process, {
                    "jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {"protocolVersion": "2025-06-18"},
                })
                reply = await fixture.receive(process)
                result = reply["result"]
                upstreams.append((result["pid"], birth_identity(result["pid"])))
                return process, result

            def physical(result: dict[str, Any], label: str, pid: int) -> None:
                assert result["pipeline_code"] == label
                assert result["backend_pid"] == pid
                assert Path(result["backend_prefix"]).resolve() == slots[label][1].resolve()
                assert Path(result["backend_module"]).resolve().is_relative_to(
                    slots[label][1].resolve(),
                )
                assert result["backend_trace"] == backend_traces[pid]
                assert result["upstream_trace"] != result["backend_trace"]

            def instances() -> set[str]:
                return {
                    row["pid"] for row in inspect_instances(tmp_path / "instances")
                    if row["state"] == "running"
                }

            async with _handover_teardown(clients, handles, processes):
                old, old_handle, old_pid = await backend("old")
                old_birth = birth_identity(old_pid)
                await fixture.check_owner_capabilities(
                    slots["old"], root, environment, home, selected=True,
                )
                await fixture.check_owner_capabilities(
                    slots["new"], root, environment, home, selected=False,
                )
                if keeper_start == "explicit":
                    await start("old", "keeper", keeper)
                    await fixture.eventually(lambda: request_via_socket(keeper, {"op": "ping"}))
                held, initialization = await client("old")
                physical(initialization, "old", old_pid)
                assert len(instances()) == 2
                keepers = [
                    row for row in inspect_instances(tmp_path / "instances")
                    if row["state"] == "running" and row["service"] == "agent-mcp-custody"
                ]
                assert len(keepers) == 1
                keeper_pid, keeper_birth = int(keepers[0]["pid"]), keepers[0]["birth"]
                if keeper_start in {"launcher", "optional", "receiver"}:
                    assert Path(keepers[0]["source"]).is_relative_to(slots["old"][1])
                await fixture.send(held, {
                    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": "mutate", "arguments": {}},
                })
                assert (await fixture.receive(held))["method"] == "notifications/progress"
                assert (await fixture.receive(held))["id"] == "server-approval"
                incoming, new_handle, new_pid = await backend("new")
                assert old_pid != new_pid
                await fixture.check_owner_capabilities(
                    slots["new"], root, environment, home, selected=True,
                )
                await fixture.check_owner_capabilities(
                    slots["old"], root, environment, home, selected=False,
                )
                fresh, fresh_initialization = await client("new")
                physical(fresh_initialization, "new", new_pid)
                assert fresh_initialization["pid"] != initialization["pid"]
                assert len(instances()) == 3
                keeper_status = await request_via_socket(keeper, {"op": "ping"})
                assert keeper_status is not None and keeper_status["attached"] == 2
                await fixture.send(held, {
                    "jsonrpc": "2.0", "method": "notifications/cancelled",
                    "params": {"requestId": 2},
                })
                await fixture.send(held, {"jsonrpc": "2.0", "id": "server-approval", "result": {}})
                mutation = await fixture.receive(held)
                assert mutation["id"] == 2
                physical(mutation["result"], "old", old_pid)
                assert mutation["result"]["mutations"] == 1
                assert (await fixture.receive(held))["method"] == "notifications/tools/list_changed"
                sequence = 10

                async def inspect(process: asyncio.subprocess.Process = held) -> dict[str, Any]:
                    nonlocal sequence
                    sequence += 1
                    await fixture.send(process, {
                        "jsonrpc": "2.0", "id": sequence, "method": "tools/call",
                        "params": {"name": "inspect", "arguments": {}},
                    })
                    result: dict[str, Any] = (await fixture.receive(process))["result"]
                    return result

                adopted = await fixture.eventually(
                    inspect, lambda value: value["pipeline_code"] == "new",
                )
                physical(adopted, "new", new_pid)
                assert adopted["pid"] == initialization["pid"]
                assert adopted["upstream_trace"] == initialization["upstream_trace"]
                assert adopted["initialized"] == adopted["mutations"] == 1
                assert adopted["cancelled"] is True
                await fixture.shutdown(old_handle)
                await asyncio.wait_for(old.wait(), 10)
                assert old.returncode == 0
                assert identity_state(old_pid, old_birth) == "dead"
                physical(await inspect(), "new", new_pid)
                assert held.returncode is None and fresh.returncode is None
                assert identity_state(keeper_pid, keeper_birth) == "matching"
                assert incoming.returncode is None
                rollback, rollback_handle, rollback_pid = await backend("old")
                await fixture.check_owner_capabilities(
                    slots["old"], root, environment, home, selected=True,
                )
                await fixture.check_owner_capabilities(
                    slots["new"], root, environment, home, selected=False,
                )
                rolled_back = await fixture.eventually(
                    inspect, lambda value: value["pipeline_code"] == "old",
                )
                physical(rolled_back, "old", rollback_pid)
                assert rolled_back["pid"] == initialization["pid"]
                assert rolled_back["upstream_trace"] == initialization["upstream_trace"]
                assert rolled_back["initialized"] == rolled_back["mutations"] == 1
                reply = await fixture.eventually(
                    lambda: inspect(fresh), lambda value: value["pipeline_code"] == "old",
                )
                physical(reply, "old", rollback_pid)
                assert reply["pid"] == fresh_initialization["pid"] and reply["initialized"] == 1
                assert reply["upstream_trace"] == fresh_initialization["upstream_trace"]
                assert rollback.returncode is None and len(instances()) == 3
                await fixture.shutdown(new_handle)
                await asyncio.wait_for(incoming.wait(), 10)
                assert incoming.returncode == 0
                replacement, _, replacement_pid = await backend("old", "-replacement")
                assert replacement_pid != rollback_pid and len(instances()) == 3
                for process, initial in ((held, initialization), (fresh, fresh_initialization)):
                    result = await fixture.eventually(
                        lambda: inspect(process),
                        lambda value: value["backend_pid"] == replacement_pid,
                    )
                    physical(result, "old", replacement_pid)
                    assert result["pid"] == initial["pid"] and result["initialized"] == 1
                    assert result["upstream_trace"] == initial["upstream_trace"]
                await fixture.shutdown(rollback_handle)
                await asyncio.wait_for(rollback.wait(), 10)
                assert rollback.returncode == 0
                physical(await inspect(), "old", replacement_pid)
                assert replacement.returncode is None
                assert identity_state(keeper_pid, keeper_birth) == "matching"
                assert all(
                    identity_state(pid, birth) == "matching"
                    for pid, birth in caller_identities
                )
                record_testsuite_property("platform", sys.platform)
                record_testsuite_property("physical_generations_" + keeper_start, json.dumps({
                    label: generation for label, (generation, _) in slots.items()
                }))
                record_testsuite_property("shared_instances_peak", 3)
                record_testsuite_property("launch_traces_varied", True)
                for process in clients:
                    assert process.stdin is not None
                    process.stdin.close()
                for process, initial in ((held, initialization), (fresh, fresh_initialization)):
                    final = await fixture.receive(process)
                    assert final["method"] == "notifications/upstream-eof"
                    assert final["params"]["pid"] == initial["pid"]
                    assert final["params"]["initialized"] == 1
                    assert process.stdout is not None
                    assert await asyncio.wait_for(process.stdout.read(), 10) == b""
        assert cleanup and all(result.status in {"settled", "missing"} for result in cleanup)
        assert identity_state(keeper_pid, keeper_birth) == "dead"
        assert all(identity_state(pid, birth) == "dead" for pid, birth in upstreams)
        assert all(identity_state(pid, birth) == "dead" for pid, birth in caller_identities)
