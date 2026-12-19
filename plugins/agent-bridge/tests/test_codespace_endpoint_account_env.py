"""Regression tests for dual-account CodeSpace GH_TOKEN pinning on persisted endpoints."""

from __future__ import annotations

import asyncio
import json
import subprocess
from types import SimpleNamespace
from typing import Any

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


def test_reap_far_side_host_attaches_codespace_process_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _calls, fake_run = _dual_account_gh_runner(codespace_name="demo-cs-reap")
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
        extra={"codespace": "demo-cs-reap", "repo": "org/repo"},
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
    assert seen_configs[0].process_env is not None
    assert seen_configs[0].process_env["GH_TOKEN"] == "tok-corp-999"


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
