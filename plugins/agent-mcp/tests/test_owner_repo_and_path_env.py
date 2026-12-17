"""Tests for owner-repo tracking, per-repo adapter duplication, hoisted vault scope, and sanitized PATH propagation."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

from agent_mcp import config, incoming, materialize, path_env, repository_bridges, serve
from agent_mcp.auth.injectors import CommandInjector


def test_sanitize_inherited_path_filters_relative_workspace_and_writable_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "repo-workspace"
    ws_bin = workspace / "bin"
    ws_bin.mkdir(parents=True)

    # Create a trusted directory outside the temp tree if possible, else stub
    # _broadly_writable_roots so we test our exact filter behavior deterministically.
    trusted_a = tmp_path / "trusted-tools-a"
    trusted_b = tmp_path / "trusted-tools-b"
    writable_dir = tmp_path / "public-temp"
    for directory in (trusted_a, trusted_b, writable_dir):
        directory.mkdir()

    monkeypatch.setattr(path_env, "_broadly_writable_roots", lambda: [str(writable_dir)])

    raw = os.pathsep.join([
        "",
        ".",
        "./relative/bin",
        str(workspace),
        str(ws_bin),
        str(writable_dir),
        str(writable_dir / "nested"),
        str(trusted_a),
        str(trusted_b),
        str(trusted_a),  # duplicate
    ])
    sanitized = path_env.sanitize_inherited_path(raw, workspace_roots=(workspace,))
    assert sanitized == os.pathsep.join([str(trusted_a), str(trusted_b)])

    if sys.platform != "win32":
        world_writable = tmp_path / "world-writable"
        world_writable.mkdir()
        world_writable.chmod(0o777)
        try:
            mode = world_writable.stat().st_mode
            if mode & stat.S_IWOTH:
                res = path_env.sanitize_inherited_path(
                    os.pathsep.join([str(world_writable), str(trusted_a)]),
                )
                assert res == str(trusted_a)
        finally:
            world_writable.chmod(0o755)


def test_sanitize_excludes_real_system_temp_dir() -> None:
    real_temp = tempfile.gettempdir()
    assert path_env.sanitize_inherited_path(real_temp) == ""


def test_owner_repo_tracking_and_per_repo_adapter_duplication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mcp_home = tmp_path / "agent-mcp-home"
    (mcp_home / "bridges").mkdir(parents=True)
    monkeypatch.setenv("AGENT_MCP_HOME", str(mcp_home))

    repo_a = tmp_path / "repo-alpha"
    repo_b = tmp_path / "repo-beta"
    bridge_a = repo_a / ".copilot-extensions" / "agent-mcp" / "agents" / "gitea.mcp.yaml"
    bridge_b = repo_b / ".copilot-extensions" / "agent-mcp" / "agents" / "gitea.mcp.yaml"
    hoisted = mcp_home / "bridges" / "gitea.yaml"
    for path in (bridge_a, bridge_b, hoisted):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("server:\n  type: http\n  url: https://example.invalid/mcp\n", encoding="utf-8")

    cfg_a = config.parse_config(
        {"server": {"type": "http", "url": "https://a.example.invalid/mcp"}},
        name="gitea",
        source_path=bridge_a,
    )
    cfg_b = config.parse_config(
        {"server": {"type": "http", "url": "https://b.example.invalid/mcp"}},
        name="gitea",
        source_path=bridge_b,
    )
    cfg_hoisted = config.parse_config(
        {"server": {"type": "http", "url": "https://global.example.invalid/mcp"}},
        name="gitea",
        source_path=hoisted,
    )

    assert cfg_a.owner_repo == "repo-alpha"
    assert cfg_a.owner_repo_root == repo_a.resolve()
    assert cfg_b.owner_repo == "repo-beta"
    assert cfg_b.owner_repo_root == repo_b.resolve()
    assert cfg_hoisted.owner_repo is None
    assert cfg_hoisted.owner_repo_root is None

    # Per-repo discovery duplicates same-named bridges across distinct repos without collision.
    discovered = repository_bridges.discover_repository_bridges([repo_a, repo_b])
    assert [(owner, name) for owner, name, _ in discovered] == [
        ("repo-alpha", "gitea"),
        ("repo-beta", "gitea"),
    ]
    assert materialize.server_name_for(cfg_a, per_repo=True) == "repo-alpha--gitea"
    assert materialize.server_name_for(cfg_b, per_repo=True) == "repo-beta--gitea"
    assert materialize.server_name_for(cfg_hoisted, per_repo=True) == "gitea"

    # Invalid owner_repo with path separators is rejected fail-closed.
    with pytest.raises(config.ConfigError, match="owner_repo"):
        config.parse_config(
            {"owner_repo": "../escape", "server": {"type": "http", "url": "https://x.invalid"}},
        )


def test_command_injector_propagates_sanitized_path_and_binds_repo_vs_hoisted_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mcp_home = tmp_path / "mcp-home"
    mcp_home.mkdir()
    monkeypatch.setenv("AGENT_MCP_HOME", str(mcp_home))

    repo_a = tmp_path / "repo-a"
    repo_a.mkdir()
    conflicting_repo = tmp_path / "conflicting-cwd-repo"
    conflicting_repo.mkdir()
    trusted_bin = tmp_path / "copilot-launch-tools"
    trusted_bin.mkdir()
    monkeypatch.setattr(path_env, "_broadly_writable_roots", lambda: [])
    monkeypatch.chdir(conflicting_repo)

    captured: list[dict[str, Any]] = []

    class _FakeProc:
        returncode = 0

        async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:
            return b"fake-secret-token\n", b""

    async def fake_exec(*argv: str, **kwargs: Any) -> _FakeProc:
        captured.append({"argv": list(argv), "env": dict(kwargs["env"]), "cwd": kwargs["cwd"]})
        return _FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    spec = config.AuthSpec(kind="command", command=["agent-vault", "get", "Entry"], parse="raw")

    # 1. Machine-hoisted bridge (owner_repo=None) launched inside conflicting_repo:
    #    sets AGENT_VAULT_REPO_INDEPENDENT=1, drops conflicting_repo from PATH, preserves
    #    sanitized inherited PATH, and runs from AGENT_MCP_HOME instead of conflicting_repo.
    hoisted_inj = CommandInjector(
        spec,
        owner_repo=None,
        owner_repo_root=None,
        inherited_path=os.pathsep.join([".", str(conflicting_repo), str(trusted_bin)]),
    )
    assert asyncio.run(hoisted_inj.acquire_secret()) == "fake-secret-token"
    hoisted_call = captured[-1]
    assert hoisted_call["env"][path_env.REPO_INDEPENDENT_VAULT_ENV] == "1"
    assert str(trusted_bin) in hoisted_call["env"]["PATH"].split(os.pathsep)
    assert str(conflicting_repo) not in hoisted_call["env"]["PATH"].split(os.pathsep)
    assert "." not in hoisted_call["env"]["PATH"].split(os.pathsep)
    assert Path(hoisted_call["cwd"]).resolve() == mcp_home.resolve()

    # 2. Repo-originated bridge (owner_repo="repo-a"):
    #    unsets AGENT_VAULT_REPO_INDEPENDENT and runs with cwd=repo_a so repo context wins.
    monkeypatch.setenv(path_env.REPO_INDEPENDENT_VAULT_ENV, "1")
    repo_inj = CommandInjector(
        spec,
        owner_repo="repo-a",
        owner_repo_root=repo_a,
        inherited_path=os.pathsep.join([str(repo_a), str(trusted_bin)]),
    )
    assert asyncio.run(repo_inj.acquire_secret()) == "fake-secret-token"
    repo_call = captured[-1]
    assert path_env.REPO_INDEPENDENT_VAULT_ENV not in repo_call["env"]
    assert Path(repo_call["cwd"]).resolve() == repo_a.resolve()
    assert str(trusted_bin) in repo_call["env"]["PATH"].split(os.pathsep)
    assert str(repo_a) not in repo_call["env"]["PATH"].split(os.pathsep)


def test_serve_dispatch_re_sanitizes_caller_path_and_isolates_per_repo_pool_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_a = tmp_path / "repo-a"
    repo_b = tmp_path / "repo-b"
    bridge_a = repo_a / ".copilot-extensions" / "agent-mcp" / "agents" / "shared.mcp.yaml"
    bridge_b = repo_b / ".copilot-extensions" / "agent-mcp" / "agents" / "shared.mcp.yaml"
    trusted_bin = tmp_path / "trusted-copilot-bin"
    trusted_bin.mkdir()
    for path in (bridge_a, bridge_b):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("server:\n  type: http\n  url: https://example.invalid/mcp\n", encoding="utf-8")

    monkeypatch.setattr(path_env, "_broadly_writable_roots", lambda: [])
    monkeypatch.setattr(incoming, "launch_generation", lambda: None)

    seen_calls: list[tuple[str, config.BridgeConfig]] = []

    class _FakePool:
        size = 0

        async def call(self, key: str, cfg: config.BridgeConfig, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
            seen_calls.append((key, cfg))
            return {"content": [{"type": "text", "text": json.dumps({"owner": cfg.owner_repo, "path": cfg.inherited_path})}]}

    server = serve.Server(tmp_path / "serve.sock", pool=_FakePool(), enable_lease=False)  # type: ignore[arg-type]

    async def _run() -> list[dict[str, Any]]:
        req_a = {
            "op": "call",
            "bridge": str(bridge_a),
            "tool": "ping",
            "arguments": {},
            "configuration_context": {"version": 1, "root": str(repo_a), "bridge": str(bridge_a)},
            "caller_path": os.pathsep.join([".", str(repo_a), str(trusted_bin)]),
        }
        req_b = {
            "op": "call",
            "bridge": str(bridge_b),
            "tool": "ping",
            "arguments": {},
            "configuration_context": {"version": 1, "root": str(repo_b), "bridge": str(bridge_b)},
            "caller_path": os.pathsep.join([str(repo_b), str(trusted_bin)]),
        }
        return [await server._dispatch(req_a), await server._dispatch(req_b)]

    replies = asyncio.run(_run())
    assert all(reply["ok"] for reply in replies)
    assert len(seen_calls) == 2
    assert seen_calls[0][0] != seen_calls[1][0]
    assert seen_calls[0][1].owner_repo == "repo-a"
    assert seen_calls[1][1].owner_repo == "repo-b"
    assert seen_calls[0][1].inherited_path == str(trusted_bin)
    assert seen_calls[1][1].inherited_path == str(trusted_bin)


def test_review_hardening_nested_git_root_fallback_path_cache_isolation_and_write_farm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Nested launch inside <repo>/sub/dir excludes sibling <repo>/bin via .git root discovery.
    repo = tmp_path / "enclosing-repo"
    (repo / ".git").mkdir(parents=True)
    repo_bin = repo / "bin"
    nested_cwd = repo / "src" / "pkg"
    trusted = tmp_path / "trusted-bin"
    for directory in (repo_bin, nested_cwd, trusted):
        directory.mkdir(parents=True)
    monkeypatch.setattr(path_env, "_broadly_writable_roots", lambda: [])
    sanitized = path_env.sanitize_inherited_path(
        os.pathsep.join([str(repo_bin), str(trusted)]),
        workspace_roots=(nested_cwd,),
    )
    assert sanitized == str(trusted)

    # 2. When every PATH entry is rejected, build_child_env replaces PATH with trusted fallback.
    env = path_env.build_child_env({"PATH": os.pathsep.join([".", "./bin"])})
    assert env["PATH"] == path_env._trusted_fallback_path()
    assert "." not in env["PATH"].split(os.pathsep)

    # 3. Shared command-token cache keys are isolated per owner_repo/root.
    spec = config.AuthSpec(
        kind="command",
        command=["agent-vault", "get", "Shared/Token"],
        parse="raw",
        cache=config.CacheSpec(scope="shared"),
    )
    inj_a = CommandInjector(spec, owner_repo="repo-a", owner_repo_root=tmp_path / "a")
    inj_b = CommandInjector(spec, owner_repo="repo-b", owner_repo_root=tmp_path / "b")
    assert inj_a._cache_key() != inj_b._cache_key()

    # 4. Missing owner_repo_root fails closed; hoisted bridge creates default_home if absent.
    with pytest.raises(RuntimeError, match="unavailable"):
        path_env.resolve_execution_cwd("repo-a", tmp_path / "nonexistent", tmp_path / "home")
    hoisted_home = tmp_path / "fresh-hoisted-home"
    assert not hoisted_home.exists()
    resolved_hoisted = path_env.resolve_execution_cwd(None, None, hoisted_home)
    assert Path(resolved_hoisted) == hoisted_home
    assert hoisted_home.is_dir()

    # 5. write_farm records owner_repo and owner_repo_root in manifest.json.
    dest = tmp_path / "mat" / "repo-a--gitea"
    plan = [materialize.MaterializedTool(stub="ping", tool_name="ping", definition={"name": "ping"})]
    materialize.write_farm(
        dest,
        plan,
        server="repo-a--gitea",
        bridge_ref="/repo-a/.copilot-extensions/agent-mcp/agents/gitea.mcp.yaml",
        version="1.0.0",
        owner_repo="repo-a",
        owner_repo_root=str(repo),
    )
    manifest = json.loads((dest / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["owner_repo"] == "repo-a"
    assert manifest["owner_repo_root"] == str(repo)

    # 6. write_farm refuses to overwrite an adapter owned by a different repo root with same basename.
    other_repo = tmp_path / "org-b" / "enclosing-repo"
    other_repo.mkdir(parents=True)
    with pytest.raises(ValueError, match="refusing to overwrite materialized adapter"):
        materialize.write_farm(
            dest,
            plan,
            server="repo-a--gitea",
            bridge_ref="/org-b/enclosing-repo/gitea.mcp.yaml",
            version="1.0.0",
            owner_repo="repo-a",
            owner_repo_root=str(other_repo),
        )

    # 7. Explicit auth.cache.key is still isolated per owner_repo/root.
    assert inj_a._shared_cache_key("fixed-key") != inj_b._shared_cache_key("fixed-key")

    # 8. _exec._which with explicit sanitized PATH ignores a conflicting CWD executable on Windows.
    from agent_mcp import _exec

    if sys.platform == "win32":
        cwd_dir = tmp_path / "cwd-hijack"
        cwd_dir.mkdir()
        (cwd_dir / "fake-tool.cmd").write_text("@echo evil\n", encoding="utf-8")
        (trusted / "fake-tool.cmd").write_text("@echo trusted\n", encoding="utf-8")
        monkeypatch.chdir(cwd_dir)
        found = _exec._which("fake-tool", path=str(trusted))
        assert found is not None
        assert Path(found).resolve() == (trusted / "fake-tool.cmd").resolve()
