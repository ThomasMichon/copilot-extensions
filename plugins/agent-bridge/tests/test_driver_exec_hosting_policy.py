"""Driver-exec container members answer the portable receiving-policy check (#13366)."""

from __future__ import annotations

import json
import os
import sys
import sysconfig
import venv
from pathlib import Path
from typing import Any

import pytest
from repository_policy import AgentHostingError

from agent_bridge.provider_hosting import query_provider_policy
from agent_bridge.transport import SpawnTarget

INSTANCE = "0123456789ab"
PROVIDER = ["/payload/bin/agent-containers"]
INSTALLATION_ENV = (
    "AGENT_CONTAINERS_HOME", "AGENT_CONTAINERS_STATE_DIR",
    "AGENT_CONTAINERS_CONFIG", "AGENT_CONTAINERS_DRIVERS_DIR",
    "AGENT_CONTAINERS_PAYLOAD_ROOT", "COPILOT_EXTENSIONS_CONTEXT",
)
ALLOWED = {
    "version": 1, "allowed": True, "repository": "/workspaces/example",
    "expose_agent": None, "sources": [], "denied_by": [],
}


def _target(**venue: Any) -> SpawnTarget:
    # The venue agent-containers resolves for a driver-exec member: no container block.
    return SpawnTarget(
        type="command", user="vscode", cwd=".",
        spawn_command=[*PROVIDER, "exec", "--stdio", "example-1"],
        venue={
            "provider": "agent-containers", "target_id": "container:example-1",
            "instance_id": INSTANCE, "fleet": "example", "driver": "example-driver",
            "workspace_folder": "/workspaces/example", "transport": "driver-exec",
            "capabilities": {"session_host": False}, "provider_command": PROVIDER,
            **venue,
        },
    )


Call = tuple[list[str], dict[str, Any]]


def _fake_provider(
    monkeypatch: pytest.MonkeyPatch, calls: list[Call], exec_result: tuple[int, bytes, bytes],
    refresh: tuple[int, bytes, bytes] = (1, b"", b"no binding"),
) -> None:
    async def run(argv: list[str], **kwargs: Any) -> tuple[int, bytes, bytes]:
        if argv[1:2] == ["namespace-resolve"]:
            assert argv == [*PROVIDER, "namespace-resolve", "example-1", "--driver-exec-only"]
            return refresh
        calls.append((argv, kwargs))
        assert argv[:4] == [*PROVIDER, "runtime-proxy", "--fleet", "example"]
        if argv[4] == "inspect":
            assert argv[5:] == [INSTANCE]
            return 0, json.dumps([{"Id": INSTANCE, "State": {"Running": True}}]).encode(), b""
        return exec_result

    monkeypatch.setattr("agent_bridge.session_host.container_transport._run_provider", run)


@pytest.mark.asyncio
async def test_venue_declaration_runs_portable_check_without_guest_worktrees(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Call] = []
    _fake_provider(monkeypatch, calls, (0, json.dumps(ALLOWED).encode(), b""))

    result = await query_provider_policy(
        _target(portable_receiving_policy={"version": 1}), operation="launch",
    )

    assert result["allowed"] is True
    assert [argv[4] for argv, _ in calls] == ["inspect", "exec"]
    argv, kwargs = calls[1]
    assert argv[4:11] == ["exec", "-i", "-u", "vscode", INSTANCE, "bash", "-lc"]
    assert "cd -- /workspaces/example" in argv[-1] and "python3 -I -S" in argv[-1]
    assert kwargs["input_bytes"]
    assert not any(
        "command -v agent-worktrees" in " ".join(argv) or "agent-policy check" in " ".join(argv)
        for argv, _ in calls
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("required_seconds", [65, 75])
async def test_slow_driver_policy_resolution_keeps_a_finite_deadline(
    monkeypatch: pytest.MonkeyPatch, required_seconds: int,
) -> None:
    calls: list[str] = []
    target = _target(portable_receiving_policy={"version": 1})
    target.user = None

    async def run(argv: list[str], *, timeout: float, **kwargs: Any) -> tuple[int, bytes, bytes]:
        if "--driver-exec-only" in argv:
            calls.append("legacy-refresh")
            return 2, b"", b"unrecognized argument"
        operation = "inspect" if "inspect" in argv else (
            "namespace-resolve" if "namespace-resolve" in argv else "exec"
        )
        calls.append(operation)
        if required_seconds > timeout:
            raise RuntimeError(f"provider command timed out after {timeout:.0f}s")
        if operation == "inspect":
            result: Any = [{"Id": INSTANCE, "State": {"Running": True}}]
        elif operation == "namespace-resolve":
            result = {
                "venue": {"instance_id": INSTANCE},
                "user": "vscode", "workspace_folder": "/workspaces/example",
            }
        else:
            result = ALLOWED
        return 0, json.dumps(result).encode(), b""

    monkeypatch.setattr("agent_bridge.session_host.container_transport._run_provider", run)
    if required_seconds == 75:
        with pytest.raises(AgentHostingError, match="provider command timed out"):
            await query_provider_policy(target, operation="launch")
        assert calls == ["legacy-refresh", "inspect"]
    else:
        result = await query_provider_policy(target, operation="launch")
        assert result["allowed"] is True
        assert calls == ["legacy-refresh", "inspect", "namespace-resolve", "exec"]


@pytest.mark.asyncio
async def test_undeclared_driver_venue_keeps_legacy_guest_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Call] = []
    _fake_provider(monkeypatch, calls, (1, b"", b""))

    with pytest.raises(AgentHostingError, match="no portable receiving handoff"):
        await query_provider_policy(_target(), operation="launch")
    argv, kwargs = calls[-1]
    assert "agent-policy check" in argv[-1] and "input_bytes" not in kwargs


def _refreshed_spec(*, bound: bool = True, **venue: Any) -> bytes:
    refreshed: dict[str, Any] = {
        "target_id": "container:example-1", "fleet": "example", "driver": "example-driver",
        "instance_id": INSTANCE,
    }
    if bound:
        refreshed["runtime_proxy"] = {
            "version": 1, "execution_runtime": "driver:example-driver/example@fixture",
            "provider_environment": dict.fromkeys(INSTALLATION_ENV),
            "provider_command": [sys.executable, "-m", "agent_containers"],
        }
    refreshed.update(venue)
    return json.dumps({"user": "vscode", "workspace_folder": "/workspaces/example",
                       "venue": refreshed}).encode()


@pytest.mark.asyncio
@pytest.mark.parametrize("refresh", [
    (1, b"", b"unavailable"),
    (0, b"not json", b""),
    (0, _refreshed_spec(bound=False), b""),
    (0, _refreshed_spec(bound=False, instance_id=INSTANCE + "0"), b""),
], ids=["failed", "malformed", "unbound", "unbound-other-instance"])
async def test_legacy_driver_venue_keeps_bare_id_path_without_a_binding(
    monkeypatch: pytest.MonkeyPatch, refresh: tuple[int, bytes, bytes],
) -> None:
    calls: list[Call] = []
    _fake_provider(monkeypatch, calls, (0, json.dumps(ALLOWED).encode(), b""), refresh)

    result = await query_provider_policy(
        _target(portable_receiving_policy={"version": 1}), operation="launch",
    )

    assert result["allowed"] is True
    assert [argv[1:5] for argv, _ in calls] == [
        ["runtime-proxy", "--fleet", "example", "inspect"],
        ["runtime-proxy", "--fleet", "example", "exec"],
    ]


LABELS = {"agent-containers.fleet": "example", "agent-containers.driver": "example-driver"}


def _refreshing_provider(
    monkeypatch: pytest.MonkeyPatch, refresh: bytes, refresh_seconds: float = 0,
) -> list[tuple[list[str], float]]:
    """Answer named resolution after ``refresh_seconds`` and the bound proxy at once."""
    from agent_bridge.session_host import container_transport

    calls: list[tuple[list[str], float]] = []

    async def run(argv: list[str], *, timeout: float, **kwargs: Any) -> tuple[int, bytes, bytes]:
        calls.append((argv, timeout))
        if argv == [*PROVIDER, "namespace-resolve", "example-1", "--driver-exec-only"]:
            if refresh_seconds > timeout:
                raise RuntimeError(f"provider command timed out after {timeout:.0f}s")
            return 0, refresh, b""
        assert argv[:9] == [
            sys.executable, "-m", "agent_containers", "runtime-proxy", "--fleet", "example",
            "--member", "example-1", "--expected-runtime",
        ]
        if argv[10] == "inspect":
            return 0, json.dumps([{
                "Id": INSTANCE, "Name": "/example-1", "State": {"Running": True},
                "Config": {"Labels": LABELS},
            }]).encode(), b""
        return 0, json.dumps(ALLOWED).encode(), b""

    monkeypatch.setattr(container_transport, "_run_provider", run)
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refresh_seconds", [0, 60, 55 + 20, 30 + 55 + 10 + 25],
    ids=["prompt", "driver-deadline", "inspect-and-capabilities", "inventory-and-capabilities"],
)
async def test_legacy_driver_venue_uses_refreshed_binding_for_named_member(
    monkeypatch: pytest.MonkeyPatch, refresh_seconds: float,
) -> None:
    calls = _refreshing_provider(monkeypatch, _refreshed_spec(), refresh_seconds)
    target = _target(portable_receiving_policy={"version": 1})

    assert (await query_provider_policy(target, operation="launch"))["allowed"] is True
    assert [argv[10] if len(argv) > 10 else argv[1] for argv, _ in calls] == [
        "namespace-resolve", "inspect", "exec",
    ]
    assert calls[1][0][-1] == INSTANCE
    assert target.venue is not None and "runtime_proxy" not in target.venue  # not persisted


@pytest.mark.asyncio
@pytest.mark.parametrize(("refresh", "refresh_seconds", "error"), [
    (_refreshed_spec(), 201, "timed out after 200s"),
    (_refreshed_spec(instance_id=INSTANCE + "0"), 0, "no longer matches"),
    (_refreshed_spec(fleet="other"), 0, "no longer matches"),
    (_refreshed_spec(driver="other-driver"), 0, "no longer matches"),
    (_refreshed_spec(target_id="container:example-2"), 0, "no longer matches"),
    (_refreshed_spec(runtime_proxy={"version": 2}), 0, "Invalid or unsupported bound"),
], ids=["timeout", "instance", "fleet", "driver", "target", "invalid-binding"])
async def test_legacy_driver_venue_refresh_fails_closed(
    monkeypatch: pytest.MonkeyPatch, refresh: bytes, refresh_seconds: float, error: str,
) -> None:
    calls = _refreshing_provider(monkeypatch, refresh, refresh_seconds)

    with pytest.raises((AgentHostingError, RuntimeError), match=error):
        await query_provider_policy(
            _target(portable_receiving_policy={"version": 1}), operation="launch",
        )
    # Neither the stale bare ID nor the mismatched binding reaches inspect or exec.
    assert [argv[1] for argv, _ in calls] == ["namespace-resolve"]


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["ssh", None], ids=["ssh", "legacy-unspecified"])
async def test_legacy_ssh_venue_does_not_resolve_or_prepare_ssh(
    monkeypatch: pytest.MonkeyPatch, transport: str | None,
) -> None:
    from agent_bridge.session_host import container_transport

    calls: list[Call] = []
    _fake_provider(monkeypatch, calls, (0, json.dumps(ALLOWED).encode(), b""))
    legacy_run = container_transport._run_provider

    async def run(argv: list[str], **kwargs: Any) -> tuple[int, bytes, bytes]:
        assert "namespace-resolve" not in argv, "policy query must not prepare SSH"
        return await legacy_run(argv, **kwargs)

    monkeypatch.setattr(container_transport, "_run_provider", run)
    target = _target(transport=transport)
    target.container = {
        "name": "example-1", "instance_id": INSTANCE, "provider_command": PROVIDER,
        "workspace_folder": "/workspaces/example", "portable_receiving_policy": {"version": 1},
    }

    assert (await query_provider_policy(target, operation="launch"))["allowed"]
    assert [argv[4] for argv, _ in calls] == ["inspect", "exec"]


@pytest.mark.asyncio
async def test_legacy_provider_parser_rejects_refresh_flag_before_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.session_host import container_transport

    real_run = container_transport._run_provider
    calls: list[Call] = []
    _fake_provider(monkeypatch, calls, (0, json.dumps(ALLOWED).encode(), b""))
    legacy_run = container_transport._run_provider
    parser = (
        "import argparse; p=argparse.ArgumentParser(); "
        "s=p.add_subparsers(dest='command'); n=s.add_parser('namespace-resolve'); "
        "n.add_argument('name'); p.parse_args()"
    )

    async def run(argv: list[str], **kwargs: Any) -> tuple[int, bytes, bytes]:
        if argv[1:2] == ["namespace-resolve"]:
            result = await real_run([sys.executable, "-c", parser, *argv[1:]], **kwargs)
            assert result[0] == 2 and b"--driver-exec-only" in result[2]
            return result
        return await legacy_run(argv, **kwargs)

    monkeypatch.setattr(container_transport, "_run_provider", run)
    assert (await query_provider_policy(
        _target(portable_receiving_policy={"version": 1}), operation="launch",
    ))["allowed"]
    assert [argv[4] for argv, _ in calls] == ["inspect", "exec"]


@pytest.mark.asyncio
@pytest.mark.parametrize("override", [True, False], ids=["explicit-selectors", "default-selectors"])
async def test_bound_hosting_reaches_real_proxy_without_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, override: bool,
) -> None:
    from agent_bridge import hosting_policy
    from agent_bridge.session_host import container_transport

    root = Path(__file__).resolve().parents[2] / "agent-containers"
    # This fixture supplies Bridge's marketplace identity without installing a cell.
    monkeypatch.setattr(hosting_policy, "marketplace_id", lambda: "bridge-fixture")
    slot = tmp_path / "provider-slot"
    venv.EnvBuilder(with_pip=False).create(slot)
    site = Path(sysconfig.get_path("purelib", vars={"base": str(slot), "platbase": str(slot)}))
    dependencies = sysconfig.get_path("purelib")
    (site / "provider-fixture.pth").write_text(
        f"{root / 'src'}\n{root.parents[1] / 'libs' / 'session-liveness-probe' / 'src'}\n"
        f"import site; site.addsitedir({dependencies!r})\n",
        encoding="utf-8",
    )
    python = slot / "Scripts" / "python.exe" if os.name == "nt" else slot / "bin" / "python"
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.delenv("PYTHONHOME", raising=False)
    monkeypatch.setenv("PATH", "")  # no host Docker or guest tools
    monkeypatch.chdir(tmp_path)
    provider_home = tmp_path / "provider"
    drivers = tmp_path / "explicit-drivers" if override else provider_home / "drivers.d"
    config = tmp_path / "explicit-config.yaml" if override else provider_home / "containers.yaml"
    provider_home.mkdir()
    drivers.mkdir(parents=True)
    monkeypatch.setenv("AGENT_CONTAINERS_HOME", str(provider_home))
    monkeypatch.setenv("AGENT_CONTAINERS_STATE_DIR", str(tmp_path / "provider-state"))
    monkeypatch.setenv("AGENT_CONTAINERS_PAYLOAD_ROOT", str(root))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    if override:
        monkeypatch.setenv("AGENT_CONTAINERS_CONFIG", str(config))
        monkeypatch.setenv("AGENT_CONTAINERS_DRIVERS_DIR", str(drivers))
    else:
        monkeypatch.delenv("AGENT_CONTAINERS_CONFIG", raising=False)
        monkeypatch.delenv("AGENT_CONTAINERS_DRIVERS_DIR", raising=False)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    state_path = runtime / "state.json"
    slow = tmp_path / "slow"
    for driver, options in [
        # A slow inventory, as on a multi-member fleet: named hosting must never list.
        ("example-driver", ["--root", str(runtime), "--delay", "list", "60"]),
        ("slow-driver", ["--root", str(slow), "--delay", "list", "60"]),
    ]:
        (drivers / f"{driver}.json").write_text(json.dumps({
            "schema_version": 1, "name": driver,
            "command": [sys.executable, str(root / "tests" / "fake_runtime_driver.py"), *options],
        }))
    config.write_text(json.dumps({"fleets": {
        "example": {"driver": "example-driver", "workspace_folder": "/workspaces/example",
                    "relay_enabled": False},
        "slow": {"driver": "slow-driver", "relay_enabled": False},
    }}))
    monkeypatch.setenv("FAKE_DRIVER_ROOT", str(runtime))
    monkeypatch.setenv("FAKE_DRIVER_EXEC_STDOUT", json.dumps(ALLOWED))
    state_path.write_text(json.dumps({"members": {
        f"example-{index}": {"id": f"{index:012x}", "state": "running",
                             "fleet": "example", "instance": f"example-{index}"}
        for index in range(1, 4)
    }, "calls": []}))

    provider = [str(python), "-m", "agent_containers"]
    run = container_transport._run_provider
    rc, out, err = await run([*provider, "namespace-resolve", "example-1"], timeout=30)
    assert rc == 0, err.decode()
    spec = json.loads(out)
    venue = {**spec["venue"], "provider_command": provider}
    binding = venue["runtime_proxy"]
    target = _target(**venue)
    assert target.venue is not None
    target.venue.pop("runtime_proxy")  # a venue stored before the binding existed
    before = len(json.loads(state_path.read_text())["calls"])
    assert (await query_provider_policy(target, operation="launch"))["allowed"]
    state = json.loads(state_path.read_text())
    # Named re-resolution, then the bound proxy: no fleet inventory.
    assert [call["verb"] for call in state["calls"][before:]] == [
        "inspect", "capabilities", "inspect", "exec"]
    assert "runtime_proxy" not in target.venue

    target.venue["runtime_proxy"] = binding
    assert binding["provider_environment"] == {key: os.environ.get(key) for key in INSTALLATION_ENV}
    for key in INSTALLATION_ENV:
        monkeypatch.setenv(key, str(tmp_path / f"bridge-{key.lower()}"))
    other_src = tmp_path / "other-checkout"
    (other_src / "agent_containers").mkdir(parents=True)
    (other_src / "agent_containers" / "__init__.py").write_text(
        '"""Unrelated fixture package without a CLI."""\n', encoding="utf-8",
    )
    monkeypatch.setenv("PYTHONPATH", str(other_src))
    monkeypatch.setenv("PYTHONHOME", str(tmp_path / "bridge-python-home"))
    before = len(state["calls"])
    assert (await query_provider_policy(target, operation="launch"))["allowed"]
    state = json.loads(state_path.read_text())
    calls = state["calls"][before:]
    assert [call["verb"] for call in calls] == ["inspect", "exec"]
    assert all(call["request"]["name"] == "example-1" and
               call["request"]["id"] == "000000000001" for call in calls)
    assert not slow.exists()
    assert os.environ["AGENT_CONTAINERS_HOME"] != str(provider_home)

    target.venue["runtime_proxy"] = {
        **binding, "provider_environment": {**binding["provider_environment"], "PYTHONPATH": "foreign"},
    }
    with pytest.raises(AgentHostingError, match="Invalid bound runtime proxy installation environment"):
        await query_provider_policy(target, operation="launch")
    assert json.loads(state_path.read_text())["calls"] == state["calls"]
    target.venue["runtime_proxy"] = binding

    async def replace_after_inspect(argv: list[str], **kwargs: Any) -> tuple[int, bytes, bytes]:
        result = await run(argv, **kwargs)
        if "inspect" in argv:
            state = json.loads(state_path.read_text())
            state["members"]["example-1"]["id"] = "000000000004"
            state_path.write_text(json.dumps(state))
        return result

    monkeypatch.setattr(container_transport, "_run_provider", replace_after_inspect)
    with pytest.raises(AgentHostingError):
        await query_provider_policy(target, operation="launch")
    assert not slow.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("wrong", ["Id", "Name", "fleet", "driver"])
async def test_bound_hosting_refuses_mismatched_response_before_exec(
    monkeypatch: pytest.MonkeyPatch, wrong: str,
) -> None:
    from agent_bridge.session_host import container_transport

    labels = {"agent-containers.fleet": "example", "agent-containers.driver": "example-driver"}
    actual = {
        "Id": INSTANCE, "Name": "/example-1", "State": {"Running": True},
        "Config": {"Labels": labels},
    }
    if wrong == "Id":
        actual["Id"] = INSTANCE + "0"  # not a Docker ID prefix match
    elif wrong == "Name":
        actual["Name"] = "/example-2"
    else:
        labels[f"agent-containers.{wrong}"] = "other"

    async def run(argv: list[str], **kwargs: Any) -> tuple[int, bytes, bytes]:
        assert argv[-2:] == ["inspect", INSTANCE]
        return 0, json.dumps([actual]).encode(), b""

    monkeypatch.setattr(container_transport, "_run_provider", run)
    with pytest.raises(AgentHostingError, match="Cannot establish"):
        await query_provider_policy(_target(runtime_proxy={
            "version": 1, "execution_runtime": "driver:example-driver/example@fixture",
            "provider_environment": dict.fromkeys(INSTALLATION_ENV),
            "provider_command": [sys.executable, "-m", "agent_containers"],
        }), operation="launch")


@pytest.mark.asyncio
@pytest.mark.parametrize("declared", [True, False])
async def test_spawn_hands_exec_wrapper_its_bound_receiving_context(
    monkeypatch: pytest.MonkeyPatch, declared: bool,
) -> None:
    from agent_bridge import hosting_policy, transport

    seen: dict[str, str] = {}

    async def admitted(target: SpawnTarget, **kwargs: Any) -> None:
        return None

    async def spawn(*argv: str, env: dict[str, str], **kwargs: Any) -> object:
        seen.update(env)
        raise OSError("stop before a real child")

    monkeypatch.setattr(hosting_policy, "require_target_hosting", admitted)
    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)
    monkeypatch.setattr("agent_bridge.portable_policy.selected_context", lambda: "bound-context")
    monkeypatch.setenv(transport._CONTAINERS_POLICY_CONTEXT_ENV, "inherited")
    target = _target(**({"portable_receiving_policy": {"version": 1}} if declared else {}))

    with pytest.raises(OSError, match="stop before"):
        await transport.spawn_raw(target)

    assert seen.get(transport._CONTAINERS_POLICY_CONTEXT_ENV) == ("bound-context" if declared else None)


@pytest.mark.asyncio
async def test_driver_exec_evaluates_python_free_shell_snapshot_for_root_and_subdir(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import base64

    from agent_bridge import hosting_policy
    from repository_policy import AgentHostingDenied
    from repository_policy.receiving_snapshot import SNAPSHOT_HEADER

    monkeypatch.setattr(hosting_policy, "marketplace_id", lambda: "selected")

    def _snap(root: str, files: list[tuple[str, bytes]]) -> bytes:
        lines = [
            SNAPSHOT_HEADER,
            "ENC base64",
            "ROOT_BEGIN",
            base64.b64encode(root.encode()).decode("ascii"),
            "ROOT_END",
        ]
        for rel, data in files:
            lines.extend([
                f"FILE_BEGIN {rel}",
                base64.b64encode(data).decode("ascii"),
                f"FILE_END {rel}",
            ])
        lines.append("END")
        return ("\n".join(lines) + "\n").encode("ascii")

    # 1. Allowed snapshot from contained --subdir resolves checkout root cleanly.
    calls: list[Call] = []
    _fake_provider(monkeypatch, calls, (0, _snap("/workspaces/example", []), b""))
    target = _target(portable_receiving_policy={"version": 1})
    target.subdir = "apps/sample"
    res = await query_provider_policy(target, operation="launch")
    assert res["allowed"] is True
    assert res["repository"] == "/workspaces/example"
    assert SNAPSHOT_HEADER in calls[1][0][-1]

    # 2. Denied overlay in snapshot refuses fail-closed.
    calls_deny: list[Call] = []
    _fake_provider(
        monkeypatch,
        calls_deny,
        (
            0,
            _snap(
                "/workspaces/example",
                [
                    (".copilot-extensions/agent-worktrees/config.yaml", b"expose_agent: true\n"),
                    (
                        ".copilot-extensions/agent-worktrees/marketplaces/selected/config.yaml",
                        b"expose_agent: false\n",
                    ),
                ],
            ),
            b"",
        ),
    )
    with pytest.raises(AgentHostingDenied, match="marketplaces/selected/config.yaml"):
        await query_provider_policy(_target(portable_receiving_policy={"version": 1}), operation="launch")

    # 3. Late failure after emitting base file never leaks encoded base content in diagnostics.
    secret_encoded = base64.b64encode(b"expose_agent: true\n# SECRET_BRIDGE_LINE\n").decode("ascii")
    partial = "\n".join([
        SNAPSHOT_HEADER,
        "ENC base64",
        "ROOT_BEGIN",
        base64.b64encode(b"/workspaces/example").decode("ascii"),
        "ROOT_END",
        "FILE_BEGIN .copilot-extensions/agent-worktrees/config.yaml",
        secret_encoded,
        "FILE_END .copilot-extensions/agent-worktrees/config.yaml",
        "ERR symlink_unsupported .copilot-extensions/agent-worktrees/marketplaces/selected/config.yaml",
    ]).encode("ascii")
    calls_fail: list[Call] = []
    _fake_provider(monkeypatch, calls_fail, (3, partial, b""))
    with pytest.raises(AgentHostingError, match="symlink_unsupported") as exc_fail:
        await query_provider_policy(_target(portable_receiving_policy={"version": 1}), operation="launch")
    assert secret_encoded not in str(exc_fail.value)
    assert SNAPSHOT_HEADER not in str(exc_fail.value)


@pytest.mark.asyncio
async def test_container_policy_logs_stage_timing_and_propagates_cancellation(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import asyncio

    calls: list[Call] = []
    _fake_provider(monkeypatch, calls, (0, json.dumps(ALLOWED).encode(), b""))
    with caplog.at_level("INFO", logger="agent-bridge"):
        res = await query_provider_policy(
            _target(portable_receiving_policy={"version": 1}), operation="launch",
        )
    assert res["allowed"] is True
    assert any(
        "Container hosting preflight timing:" in rec.message
        and "result=ok" in rec.message
        and "inspect=" in rec.message
        and "policy_prepare=" in rec.message
        and "policy_exec=" in rec.message
        for rec in caplog.records
    )

    # Cancellation during policy_prepare logs stage=policy_prepare accurately.
    prep_entered = asyncio.Event()

    async def _cancel_in_to_thread(*_a: Any, **_kw: Any) -> Any:
        prep_entered.set()
        await asyncio.Future()
        raise AssertionError("unreachable")

    monkeypatch.setattr("agent_bridge.provider_hosting.asyncio.to_thread", _cancel_in_to_thread)
    caplog.clear()
    with caplog.at_level("INFO", logger="agent-bridge"):
        prep_task = asyncio.create_task(
            query_provider_policy(
                _target(portable_receiving_policy={"version": 1}), operation="launch",
            )
        )
        await asyncio.wait_for(prep_entered.wait(), timeout=5.0)
        prep_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await prep_task
    assert any(
        "Container hosting preflight timing:" in rec.message
        and "result=cancelled" in rec.message
        and "stage=policy_prepare" in rec.message
        for rec in caplog.records
    )

    entered = asyncio.Event()

    async def _slow_run(argv: list[str], **_kw: Any) -> tuple[int, bytes, bytes]:
        if argv[1:2] == ["namespace-resolve"]:
            return 1, b"", b"no binding"
        entered.set()
        await asyncio.Future()
        raise AssertionError("unreachable")

    monkeypatch.setattr("agent_bridge.session_host.container_transport._run_provider", _slow_run)
    caplog.clear()
    with caplog.at_level("INFO", logger="agent-bridge"):
        task = asyncio.create_task(
            query_provider_policy(
                _target(portable_receiving_policy={"version": 1}), operation="launch",
            )
        )
        await asyncio.wait_for(entered.wait(), timeout=5.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert any(
        "Container hosting preflight timing:" in rec.message
        and "result=cancelled" in rec.message
        and "stage=inspect" in rec.message
        for rec in caplog.records
    )

