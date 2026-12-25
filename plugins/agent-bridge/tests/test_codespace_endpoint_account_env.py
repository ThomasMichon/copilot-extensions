"""Regression tests for dual-account CodeSpace GH_TOKEN pinning on persisted endpoints."""

from __future__ import annotations

import asyncio
import json
import subprocess
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from ssh_manager import SSHConfig

from agent_bridge.session_host import codespace_transport as cs_mod
from agent_bridge.session_host import endpoints as ep_mod
from agent_bridge.session_host import remote_reap


def _cp(rc: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["gh"], rc, stdout=stdout, stderr=stderr)


@pytest.fixture(autouse=True)
def _clean_cache() -> Any:
    cs_mod.clear_codespace_gh_env_cache()
    yield
    cs_mod.clear_codespace_gh_env_cache()


def _dual_account_gh_runner(
    *,
    codespace_name: str,
    owning_login: str = "corp_user",
    owning_token: str = "tok-corp-999",
    state: str = "Available",
) -> tuple[list[tuple[list[str], dict[str, str]]], Any]:
    calls: list[tuple[list[str], dict[str, str]]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        env = dict(kwargs.get("env") or {})
        calls.append((list(cmd), env))
        if cmd[:2] == ["gh", "api"] and f"/user/codespaces/{codespace_name}" in cmd[2]:
            if env.get("GH_TOKEN") == owning_token:
                return _cp(
                    0,
                    json.dumps({"name": codespace_name, "state": state, "owner": owning_login}),
                )
            return _cp(1, "", "gh: Not Found (HTTP 404)")
        if cmd[:3] == ["gh", "auth", "status"]:
            out = (
                "github.com\n"
                "  Logged in to github.com account personal_user (keyring)\n"
                "  - Active account: true\n"
                f"  Logged in to github.com account {owning_login} (keyring)\n"
                "  - Active account: false\n"
            )
            return _cp(0, out, "")
        if cmd[:3] == ["gh", "auth", "token"]:
            user = cmd[cmd.index("--user") + 1]
            if user == owning_login:
                return _cp(0, owning_token + "\n", "")
            return _cp(0, "tok-personal-111\n", "")
        raise AssertionError(f"unexpected subprocess command: {cmd!r}")

    return calls, fake_run


def test_codespace_transport_records_gh_account_and_populates_endpoint_extra(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _calls, fake_run = _dual_account_gh_runner(codespace_name="demo-cs-1")
    monkeypatch.setattr(subprocess, "run", fake_run)

    transport = cs_mod.CodeSpaceTransport("demo-cs-1", "org/repo")
    assert asyncio.run(transport.is_running()) is True
    assert transport.endpoint_extra() == {
        "codespace": "demo-cs-1",
        "repo": "org/repo",
        "gh_account": "corp_user",
    }
    assert transport._source.gh_env is not None
    assert transport._source.gh_env["GH_TOKEN"] == "tok-corp-999"


def test_prewarm_pins_process_env_for_persisted_endpoints_with_and_without_gh_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, fake_run = _dual_account_gh_runner(codespace_name="demo-cs-2")
    monkeypatch.setenv("GH_TOKEN", "tok-ambient-wrong")
    monkeypatch.setattr(subprocess, "run", fake_run)

    base_cfg = SSHConfig(
        host_alias="cs.demo-cs-2",
        user="vscode",
        config_file="/tmp/demo-cs-2.config",
        proxy_command="gh cs ssh -c demo-cs-2 --stdio",
    )
    # 1. Endpoint carrying explicit gh_account mints directly without gh auth status.
    ep_with_acct = ep_mod.endpoint_from_ssh_config(
        base_cfg,
        51000,
        49555,
        kind="codespace",
        reverse_forwards=["9857:127.0.0.1:9857"],
        extra={"codespace": "demo-cs-2", "repo": "org/repo", "gh_account": "corp_user"},
    )
    asyncio.run(ep_mod.prewarm_codespace_endpoint_env(ep_with_acct))
    fwd = ep_mod.forward_from_endpoint(ep_with_acct)
    assert fwd._config.process_env is not None
    assert fwd._config.process_env["GH_TOKEN"] == "tok-corp-999"
    relays = ep_mod.relay_forwards_from_endpoint(ep_with_acct)
    assert len(relays) == 1
    assert relays[0]._config.process_env is not None
    assert relays[0]._config.process_env["GH_TOKEN"] == "tok-corp-999"
    assert not any(cmd[:3] == ["gh", "auth", "status"] for cmd, _ in calls)

    # 2. Legacy persisted endpoint without gh_account discovers the owning account cleanly.
    cs_mod.clear_codespace_gh_env_cache()
    calls.clear()
    ep_legacy = ep_mod.endpoint_from_ssh_config(
        base_cfg,
        51000,
        49555,
        kind="codespace",
        reverse_forwards=["9857:127.0.0.1:9857"],
        extra={"codespace": "demo-cs-2", "repo": "org/repo"},
    )
    asyncio.run(ep_mod.prewarm_codespace_endpoint_env(ep_legacy))
    relays_legacy = ep_mod.relay_forwards_from_endpoint(ep_legacy)
    assert relays_legacy[0]._config.process_env is not None
    assert relays_legacy[0]._config.process_env["GH_TOKEN"] == "tok-corp-999"
    assert any(cmd[:3] == ["gh", "auth", "status"] for cmd, _ in calls)


def test_explicit_gh_account_fails_closed_when_token_mint_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "auth", "token"]:
            return _cp(1, "", "account not logged in")
        raise AssertionError(f"must not fall back to other gh calls: {cmd!r}")

    monkeypatch.setenv("GH_TOKEN", "tok-ambient-wrong")
    monkeypatch.setattr(subprocess, "run", fake_run)

    acct, env = cs_mod.resolve_codespace_gh_env("demo-cs-3", account="missing_user")
    assert acct is None
    assert env is None


@pytest.mark.parametrize("route", ["keyring", "ambient", "legacy"])
def test_reap_far_side_host_uses_verified_codespace_access(
    monkeypatch: pytest.MonkeyPatch, route: str,
) -> None:
    if route == "keyring":
        _calls, fake_run = _dual_account_gh_runner(codespace_name="demo-cs-reap")
    else:
        def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            assert route == "ambient"
            if cmd[:2] == ["gh", "api"]:
                assert cmd[2] == "/user/codespaces/demo-cs-reap"
                return _cp(0, json.dumps({
                    "name": "demo-cs-reap", "state": "Available", "owner": "corp_user",
                }))
            assert cmd[:3] == ["gh", "auth", "token"]
            return _cp(1, "", "no keyring entry")

    monkeypatch.setattr(subprocess, "run", fake_run)

    seen_configs: list[SSHConfig] = []

    from agent_bridge.session_host.remote_stop import STOP_MARKER

    class _FakeSSHProc:
        returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            payload = json.dumps({"state": "gone", "reason": "host exited", "authority": "retired"})
            return f"{STOP_MARKER}{payload}\n".encode("utf-8"), b""

    async def fake_create_ssh(*_args: str, config: SSHConfig, **_kwargs: Any) -> _FakeSSHProc:
        seen_configs.append(config)
        return _FakeSSHProc()

    monkeypatch.setattr(remote_reap, "create_ssh_subprocess", fake_create_ssh)
    ep = ep_mod.endpoint_from_ssh_config(
        SSHConfig(host_alias="cs.demo-cs-reap", user="vscode", config_file="/tmp/reap.cfg"),
        51000,
        49555,
        kind="codespace",
        extra=None if route == "legacy" else {"codespace": "demo-cs-reap", "repo": "org/repo"},
    )
    rec = SimpleNamespace(
        session_id="sess-1",
        nonce="nonce-1",
        state_file="/tmp/agent-bridge/sess-1.state",
        boundary="codespace",
        host_pid=101,
        child_pid=102,
    )
    assert asyncio.run(remote_reap.reap_far_side_host(rec, ep)) is True
    assert len(seen_configs) == 1
    env = seen_configs[0].process_env
    if route == "keyring":
        assert env is not None
        assert env["GH_TOKEN"] == "tok-corp-999"
    else:
        assert env is None


@pytest.mark.parametrize(
    "identity",
    [
        {"codespace": "demo-cs-unverified"},
        {"codespace": None},
        {"codespace": ""},
        {"codespace": " demo-cs-unverified"},
        {"gh_account": "corp_user"},
    ],
)
def test_reap_far_side_host_refuses_unverified_codespace_identity(
    monkeypatch: pytest.MonkeyPatch, identity: dict[str, str | None],
) -> None:
    def failed_lookup(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["gh", "api"]:
            return _cp(1, "", "gh: Not Found (HTTP 404)")
        assert cmd[:3] == ["gh", "auth", "status"]
        return _cp(1, "", "no keyring accounts")

    lookup = Mock(side_effect=failed_lookup)
    ssh = AsyncMock(side_effect=AssertionError("unverified account must not reach SSH"))
    monkeypatch.setattr(subprocess, "run", lookup)
    monkeypatch.setattr(remote_reap, "create_ssh_subprocess", ssh)
    ep = ep_mod.endpoint_from_ssh_config(
        SSHConfig(host_alias="cs.demo-cs-unverified"),
        51000,
        49555,
        kind="codespace",
        extra=dict(identity),
    )
    rec = SimpleNamespace(
        session_id="sess-unverified",
        nonce="nonce-unverified",
        state_file="/tmp/agent-bridge/sess-unverified.state",
        boundary="codespace",
        host_pid=101,
        child_pid=102,
    )
    assert asyncio.run(remote_reap.reap_far_side_host(rec, ep)) is False
    ssh.assert_not_awaited()
    if identity == {"codespace": "demo-cs-unverified"}:
        assert lookup.call_count == 2
    else:
        lookup.assert_not_called()


def test_codespace_reconnect_gate_refreshes_shared_env_in_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _calls, fake_run = _dual_account_gh_runner(
        codespace_name="demo-cs-refresh", owning_token="tok-corp-rotated",
    )
    monkeypatch.setattr(subprocess, "run", fake_run)

    shared_env: dict[str, str] = {"GH_TOKEN": "tok-corp-old", "PATH": "/usr/bin"}
    ep = {
        "kind": "codespace",
        "codespace": "demo-cs-refresh",
        "repo": "org/repo",
        "gh_account": "corp_user",
    }
    gate = ep_mod.codespace_reconnect_gate(ep, shared_env=shared_env)
    assert gate is not None

    async def _run_gate() -> bool:
        return await gate()

    assert asyncio.run(_run_gate()) is True
    assert shared_env["GH_TOKEN"] == "tok-corp-rotated"


def test_explicit_gh_account_refuses_reconnect_forward_probe_and_reap_when_mint_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "auth", "token"]:
            return _cp(1, "", "not logged in")
        raise AssertionError(f"must not fall back to ambient/discovery gh calls: {cmd!r}")

    monkeypatch.setenv("GH_TOKEN", "tok-ambient-wrong")
    monkeypatch.setattr(subprocess, "run", fake_run)

    # 1. Reconnect gate transport raises rather than querying under ambient credentials.
    transport = cs_mod.CodeSpaceTransport("demo-cs-fail", "org/repo", gh_account="missing_user")
    with pytest.raises(RuntimeError, match="configured account"):
        asyncio.run(transport.reconnect_allowed())

    ep = ep_mod.endpoint_from_ssh_config(
        SSHConfig(host_alias="cs.demo-cs-fail", user="vscode", config_file="/tmp/fail.cfg"),
        51000,
        49555,
        kind="codespace",
        reverse_forwards=["9857:127.0.0.1:9857"],
        extra={"codespace": "demo-cs-fail", "repo": "org/repo", "gh_account": "missing_user"},
    )
    # 2. Prewarm and forward/relay builders fail closed.
    with pytest.raises(ep_mod.CodespaceAccountCredentialError):
        asyncio.run(ep_mod.prewarm_codespace_endpoint_env(ep))
    with pytest.raises(ep_mod.CodespaceAccountCredentialError):
        ep_mod.forward_from_endpoint(ep)
    with pytest.raises(ep_mod.CodespaceAccountCredentialError):
        ep_mod.relay_forwards_from_endpoint(ep)

    # 3. Far-side reap returns unconfirmed False without spawning ambient SSH.
    async def no_ssh(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("must not spawn SSH when explicit gh_account mint fails")

    monkeypatch.setattr(remote_reap, "create_ssh_subprocess", no_ssh)
    monkeypatch.setattr(ep_mod, "create_ssh_subprocess", no_ssh)
    rec = SimpleNamespace(
        session_id="sess-fail",
        nonce="nonce-fail",
        state_file="/tmp/agent-bridge/sess-fail.state",
        boundary="codespace",
        host_pid=101,
        child_pid=102,
    )
    assert asyncio.run(remote_reap.reap_far_side_host(rec, ep)) is False

    # 4. Serving probe refuses ambient SSH (raises under fail_open=False, returns True under fail_open=True).
    strict_probe = ep_mod.endpoint_serving_probe_factory(ep, fail_open=False)(9857)
    lenient_probe = ep_mod.endpoint_serving_probe_factory(ep, fail_open=True)(9857)

    async def _run_strict() -> bool:
        return await strict_probe()

    async def _run_lenient() -> bool:
        return await lenient_probe()

    with pytest.raises(ep_mod.CodespaceAccountCredentialError):
        asyncio.run(_run_strict())
    assert asyncio.run(_run_lenient()) is True


def test_same_reconnect_gate_and_probe_factory_pick_up_rotated_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    active_token = ["tok-corp-v1"]

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        env = dict(kwargs.get("env") or {})
        if cmd[:3] == ["gh", "auth", "token"]:
            return _cp(0, active_token[0] + "\n", "")
        if cmd[:2] == ["gh", "api"] and "/user/codespaces/demo-cs-rot" in cmd[2]:
            if env.get("GH_TOKEN") == active_token[0]:
                return _cp(
                    0,
                    json.dumps({"name": "demo-cs-rot", "state": "Available", "owner": "corp_user"}),
                )
            return _cp(1, "", "gh: Unauthorized (HTTP 401)")
        raise AssertionError(f"unexpected subprocess command: {cmd!r}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    shared_env: dict[str, str] = {"GH_TOKEN": "tok-stale", "PATH": "/usr/bin"}
    ep = ep_mod.endpoint_from_ssh_config(
        SSHConfig(host_alias="cs.demo-cs-rot", user="vscode", config_file="/tmp/rot.cfg"),
        51000,
        49555,
        kind="codespace",
        reverse_forwards=["9857:127.0.0.1:9857"],
        extra={"codespace": "demo-cs-rot", "repo": "org/repo", "gh_account": "corp_user"},
    )
    gate = ep_mod.codespace_reconnect_gate(ep, shared_env=shared_env)
    assert gate is not None

    seen_probe_tokens: list[str] = []

    class _OkProbeProc:
        returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"OK\n", b""

    async def fake_probe_ssh(*_a: Any, config: SSHConfig, **_k: Any) -> _OkProbeProc:
        assert config.process_env is not None
        seen_probe_tokens.append(str(config.process_env["GH_TOKEN"]))
        return _OkProbeProc()

    monkeypatch.setattr(ep_mod, "create_ssh_subprocess", fake_probe_ssh)
    probe = ep_mod.endpoint_serving_probe_factory(ep, fail_open=False)(9857)

    async def _run_cycle() -> None:
        assert await gate() is True
        assert shared_env["GH_TOKEN"] == "tok-corp-v1"
        assert await probe() is True

        # Rotate token mid-TTL: old token now gets HTTP 401, gh auth token returns v2.
        active_token[0] = "tok-corp-v2"
        assert await gate() is True
        assert shared_env["GH_TOKEN"] == "tok-corp-v2"
        # Probe factory resolves dynamically from refreshed cache without stale snapshot.
        assert await probe() is True

    asyncio.run(_run_cycle())
    assert seen_probe_tokens == ["tok-corp-v1", "tok-corp-v2"]


def test_runtime_identity_and_state_fail_closed_when_explicit_account_mint_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "auth", "token"]:
            return _cp(1, "", "not logged in")
        raise AssertionError(f"must not fall back to ambient gh calls: {cmd!r}")

    def no_read_codespace(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("must not call read_codespace under ambient credentials")

    monkeypatch.setenv("GH_TOKEN", "tok-ambient-wrong")
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(cs_mod, "read_codespace", no_read_codespace)

    transport = cs_mod.CodeSpaceTransport("demo-cs-id", "org/repo", gh_account="missing_user")
    assert asyncio.run(transport.runtime_identity()) == {}
    recorded = {"kind": "codespace", "codespace_id": 123, "owner_id": 456}
    state = asyncio.run(transport.runtime_state(recorded))
    assert state.kind == "unknown"


def test_live_transport_relay_config_refreshes_in_place_across_rotation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
) -> None:
    from ssh_manager import CodespaceConfigSource

    active_token = ["tok-live-v1"]

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        env = dict(kwargs.get("env") or {})
        if cmd[:3] == ["gh", "auth", "token"]:
            return _cp(0, active_token[0] + "\n", "")
        if cmd[:2] == ["gh", "api"] and "/user/codespaces/demo-cs-live" in cmd[2]:
            if env.get("GH_TOKEN") == active_token[0]:
                return _cp(
                    0,
                    json.dumps({"name": "demo-cs-live", "state": "Available", "owner": "corp_user"}),
                )
            return _cp(1, "", "gh: Unauthorized (HTTP 401)")
        if cmd[:4] == ["gh", "codespace", "ssh", "--config"]:
            return _cp(0, "Host cs.demo-cs-live\n  User vscode\n  ProxyCommand gh cs ssh --stdio\n")
        raise AssertionError(f"unexpected subprocess command: {cmd!r}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    source = CodespaceConfigSource("demo-cs-live", config_dir=tmp_path)
    transport = cs_mod.CodeSpaceTransport("demo-cs-live", "org/repo", gh_account="corp_user", source=source)

    async def _run() -> None:
        await transport.ensure_gh_env()
        relays = ep_mod.relay_forwards_from_ssh_config(
            transport.ssh_config(),
            ["9857:127.0.0.1:9857"],
            reconnect_gate=transport.reconnect_allowed,
        )
        assert relays[0]._config.process_env is not None
        assert relays[0]._config.process_env["GH_TOKEN"] == "tok-live-v1"

        active_token[0] = "tok-live-v2"
        assert await transport.reconnect_allowed() is True
        # Retained relay supervisor's process_env was mutated in place with the rotated token.
        assert relays[0]._config.process_env["GH_TOKEN"] == "tok-live-v2"

    asyncio.run(_run())


def test_inherited_and_caller_supplied_tokens_without_keyring_survive_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ssh_manager import CodespaceConfigSource

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        env = dict(kwargs.get("env") or {})
        if cmd[:3] == ["gh", "auth", "token"]:
            return _cp(1, "", "no keyring entry")
        if cmd[:2] == ["gh", "api"] and "/user/codespaces/demo-cs-env" in cmd[2]:
            if env.get("GH_TOKEN") in {"tok-inherited", "tok-caller"}:
                return _cp(
                    0,
                    json.dumps({"name": "demo-cs-env", "state": "Available", "owner": "ci_bot"}),
                )
            return _cp(1, "", "gh: Unauthorized (HTTP 401)")
        raise AssertionError(f"unexpected subprocess command: {cmd!r}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    # 1. Inherited GH_TOKEN with no keyring entry must stay usable across repeated checks.
    monkeypatch.setenv("GH_TOKEN", "tok-inherited")
    inherited = cs_mod.CodeSpaceTransport("demo-cs-env", "org/repo")
    assert asyncio.run(inherited.is_running()) is True
    assert "gh_account" not in inherited.endpoint_extra()
    inherited._gh_env_expires_at = 0.0
    assert asyncio.run(inherited.is_running()) is True

    # 2. Caller-supplied source gh_env must remain authoritative after expiry.
    monkeypatch.delenv("GH_TOKEN", raising=False)
    caller_src = CodespaceConfigSource("demo-cs-env", gh_env={"GH_TOKEN": "tok-caller"})
    caller_transport = cs_mod.CodeSpaceTransport("demo-cs-env", "org/repo", source=caller_src)
    assert asyncio.run(caller_transport.is_running()) is True
    caller_transport._gh_env_expires_at = 0.0
    assert asyncio.run(caller_transport.is_running()) is True


def test_refresh_forward_endpoint_env_updates_existing_forward_after_rotation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    active_token = ["tok-fwd-v1"]

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "auth", "token"]:
            return _cp(0, active_token[0] + "\n", "")
        raise AssertionError(f"unexpected subprocess command: {cmd!r}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    ep = ep_mod.endpoint_from_ssh_config(
        SSHConfig(host_alias="cs.demo-cs-fwd", user="vscode", config_file="/tmp/fwd.cfg"),
        51000,
        49555,
        kind="codespace",
        extra={"codespace": "demo-cs-fwd", "repo": "org/repo", "gh_account": "corp_user"},
    )
    asyncio.run(ep_mod.prewarm_codespace_endpoint_env(ep))
    fwd = ep_mod.forward_from_endpoint(ep)
    assert fwd._config.process_env is not None
    assert fwd._config.process_env["GH_TOKEN"] == "tok-fwd-v1"

    active_token[0] = "tok-fwd-v2"
    asyncio.run(ep_mod.refresh_forward_endpoint_env(fwd, ep))
    assert fwd._config.process_env["GH_TOKEN"] == "tok-fwd-v2"
