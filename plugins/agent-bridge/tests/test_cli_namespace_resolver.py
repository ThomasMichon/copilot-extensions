"""Tests for the #892 Increment 3 namespace-resolver process boundary.

``CliNamespaceResolver`` drives a namespace provider (e.g. agent-codespaces) over
a subprocess seam (`<binstub> namespace-list/-resolve/-target-repo/-ensure-ready`)
instead of importing its resolver in the bridge venv, falling back to an
in-process resolver on any *subprocess* failure while mapping a provider's
legitimate not-found (exit 3) / bad-state (exit 4) back to KeyError / ValueError.
List tests mock the owned command adapter; other methods retain their
``subprocess.run`` seam.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pytest

from agent_bridge.agent_registry import (
    CliNamespaceResolver,
    NamespaceAgentInfo,
    NamespaceResolver,
)
from agent_bridge.agent_registry_namespace import NamespaceListIncomplete
from agent_bridge.spawn_target import PluginRef
from agent_bridge.transport import SpawnTarget

_LIST_RUN = "agent_bridge.reader_command.OwnedReaderCommand.run"


class _Fallback(NamespaceResolver):
    """A recording in-process fallback resolver."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    @property
    def prefix(self) -> str:
        return "codespace"

    async def list(self) -> list[NamespaceAgentInfo]:
        self.calls.append("list")
        return [NamespaceAgentInfo(name="fallback-cs")]

    async def resolve(
        self, name: str, *, extra_plugins: Sequence[PluginRef] = (),
        repo: str | None = None, repo_remote: str | None = None,
    ) -> SpawnTarget:
        self.calls.append("resolve")
        return SpawnTarget(type="command", spawn_command=["fb"], user="fbuser")

    async def ensure_ready(self, name: str) -> None:
        self.calls.append("ensure_ready")

    async def target_repo(self, name: str) -> str | None:
        self.calls.append("target_repo")
        return "fb/repo"


def _cp(rc: int, out: str = "", err: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], rc, out, err)


def _which(_name: str) -> str:
    return "/usr/bin/agent-codespaces"


def _plugin(**fields: Any) -> PluginRef:
    """A duck-typed plugin reference (the resolver reads only its fields)."""
    return cast(PluginRef, SimpleNamespace(**fields))


# --- list ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_list_uses_cli() -> None:
    fb = _Fallback()
    payload = json.dumps([
        {"name": "cs-a", "display_name": "A", "state": "available"},
    ])
    with patch("shutil.which", _which), patch(_LIST_RUN, return_value=_cp(0, payload)):
        agents = await CliNamespaceResolver("codespace", "agent-codespaces", fb).list()
    assert [a.name for a in agents] == ["cs-a"]
    assert "list" not in fb.calls  # CLI path, no fallback


@pytest.mark.asyncio
async def test_list_threads_timeout_into_owned_command() -> None:
    # The first caller's execution bound reaches the owned native adapter,
    # rather than merely cancelling the thread's awaiter.
    fb = _Fallback()
    payload = json.dumps([{"name": "cs-a", "state": "available"}])
    with patch("shutil.which", _which), patch(
        _LIST_RUN, return_value=_cp(0, payload)
    ) as mock_run:
        await CliNamespaceResolver("codespace", "agent-codespaces", fb).list(
            timeout=3.5
        )
    assert mock_run.call_args.kwargs["timeout"] == 3.5


@pytest.mark.asyncio
async def test_list_timeout_expired_degrades_like_other_subprocess_failures() -> None:
    # The adapter retains stdlib direct-child execution deadline semantics.
    fb = _Fallback()
    with patch("shutil.which", _which), patch(
        _LIST_RUN,
        side_effect=subprocess.TimeoutExpired(cmd=["agent-codespaces"], timeout=3.5),
    ):
        agents = await CliNamespaceResolver(
            "codespace", "agent-codespaces", fb
        ).list(timeout=3.5)
    assert [a.name for a in agents] == ["fallback-cs"]
    assert fb.calls == ["list"]


@pytest.mark.asyncio
async def test_list_falls_back_on_unparseable() -> None:
    fb = _Fallback()
    with patch("shutil.which", _which), patch(_LIST_RUN, return_value=_cp(0, "not json")):
        agents = await CliNamespaceResolver("codespace", "agent-codespaces", fb).list()
    assert [a.name for a in agents] == ["fallback-cs"]
    assert fb.calls == ["list"]


@pytest.mark.asyncio
async def test_list_falls_back_when_no_binstub() -> None:
    fb = _Fallback()
    with patch("shutil.which", return_value=None):
        agents = await CliNamespaceResolver("codespace", "agent-codespaces", fb).list()
    assert [a.name for a in agents] == ["fallback-cs"]


# --- resolve -------------------------------------------------------------

@pytest.mark.asyncio
async def test_resolve_builds_spawn_target_and_argv() -> None:
    fb = _Fallback()
    seen: dict[str, Any] = {}

    def _run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        seen["argv"] = argv
        return _cp(0, json.dumps({
            "type": "command", "spawn_command": ["provider", "x"], "user": "me",
        }))

    with patch("shutil.which", _which), patch("subprocess.run", side_effect=_run):
        t = await CliNamespaceResolver("codespace", "agent-codespaces", fb).resolve(
            "cs-a", extra_plugins=[_plugin(source="/p/one")], repo="o/r",
            repo_remote="https://x/r.git",
        )
    assert isinstance(t, SpawnTarget)
    assert t.spawn_command == ["provider", "x"] and t.user == "me"
    assert seen["argv"][:2] == ["/usr/bin/agent-codespaces", "namespace-resolve"]
    assert "--repo" in seen["argv"] and "o/r" in seen["argv"]
    assert "--repo-remote" in seen["argv"] and "https://x/r.git" in seen["argv"]
    assert "--stage-plugin" in seen["argv"] and "/p/one" in seen["argv"]
    assert "resolve" not in fb.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["codespace", "container"])
async def test_resolve_preserves_disabled_selection_in_provider_argv(prefix: str) -> None:
    seen: dict[str, Any] = {}

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen["argv"] = argv
        return _cp(0, json.dumps({"type": "command", "spawn_command": ["provider"]}))

    with patch("shutil.which", _which), patch("subprocess.run", side_effect=run):
        await CliNamespaceResolver(prefix, f"agent-{prefix}s", _Fallback()).resolve(
            "example", extra_plugins=[
                _plugin(source="sample@synthetic", enable=False),
                _plugin(source="/plain source=false", enable=True),
            ],
        )
    args = seen["argv"]
    i = args.index("--stage-plugin-disabled")
    assert args[i:i + 4] == [
        "--stage-plugin-disabled", "sample@synthetic", "--stage-plugin", "/plain source=false",
    ]


@pytest.mark.asyncio
async def test_resolve_carries_venue_metadata() -> None:
    """The provider-owned venue contract survives the process boundary."""
    fb = _Fallback()

    container = {
        "name": "sample-web-1",
        "workspace_folder": "/workspaces/sample-web",
        "security_profile": "trusted",
        "ssh": {"host_alias": "agent-container-sample-web-1"},
        "provider_command": ["python", "-m", "agent_containers"],
    }
    venue = {
        "schema_version": 1,
        "provider": "agent-containers",
        "kind": "container",
        "target_id": "container:sample-web-1",
        "scope": "provider-instance",
        "instance_id": "instance-123",
        "workspace_folder": "/workspaces/sample-web",
        "security_profile": "trusted",
        "ready": True,
        "posture_verified": False,
    }

    def _run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        return _cp(0, json.dumps({
            "type": "command",
            "spawn_command": ["c", "exec", "--stdio", "sample-web-1"],
            "user": "vscode",
            "workspace_folder": "/workspaces/sample-web",
            "security_profile": "trusted",
            "container": container,
            "venue": venue,
        }))

    with patch("shutil.which", _which), patch("subprocess.run", side_effect=_run):
        t = await CliNamespaceResolver("container", "agent-containers", fb).resolve(
            "sample-web-1",
        )
    assert t.venue == venue
    assert t.container == container


@pytest.mark.asyncio
async def test_resolve_builds_legacy_venue_metadata() -> None:
    """Older providers still get the original workspace/profile venue shape."""
    fb = _Fallback()

    def _run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        return _cp(0, json.dumps({
            "type": "command",
            "spawn_command": ["c", "exec", "--stdio", "legacy-1"],
            "workspace_folder": "/workspaces/legacy",
            "security_profile": "trusted",
        }))

    with patch("shutil.which", _which), patch("subprocess.run", side_effect=_run):
        target = await CliNamespaceResolver(
            "container", "agent-containers", fb
        ).resolve("legacy-1")

    assert target.venue == {
        "workspace_folder": "/workspaces/legacy",
        "security_profile": "trusted",
    }


@pytest.mark.asyncio
async def test_resolve_rejects_conflicting_venue_workspace() -> None:
    fb = _Fallback()

    def _run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        return _cp(0, json.dumps({
            "type": "command",
            "spawn_command": ["provider", "exec"],
            "workspace_folder": "/workspaces/safe",
            "security_profile": "restricted",
            "venue": {
                "workspace_folder": "/",
                "security_profile": "restricted",
            },
        }))

    with patch("shutil.which", _which), patch("subprocess.run", side_effect=_run):
        with pytest.raises(RuntimeError, match="conflicting workspace_folder"):
            await CliNamespaceResolver(
                "container", "agent-containers", fb
            ).resolve("restricted-1")
    assert "resolve" not in fb.calls


@pytest.mark.asyncio
async def test_resolve_security_conflict_fails_closed() -> None:
    fb = _Fallback()

    def _run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        return _cp(0, json.dumps({
            "type": "command",
            "spawn_command": ["provider", "exec"],
            "workspace_folder": "/workspaces/repo",
            "security_profile": "restricted",
            "venue": {
                "workspace_folder": "/workspaces/repo",
                "security_profile": "trusted",
                "ready": True,
            },
        }))

    with patch("shutil.which", _which), patch("subprocess.run", side_effect=_run):
        target = await CliNamespaceResolver(
            "container", "agent-containers", fb
        ).resolve("restricted-1")

    assert target.venue is not None
    assert target.venue["security_profile"] == "restricted"
    assert target.venue["ready"] is False


@pytest.mark.asyncio
async def test_resolve_rejects_malformed_venue_without_fallback() -> None:
    fb = _Fallback()

    def _run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        return _cp(0, json.dumps({
            "type": "command",
            "spawn_command": ["provider", "exec"],
            "security_profile": "restricted",
            "venue": ["not", "an", "object"],
        }))

    with patch("shutil.which", _which), patch("subprocess.run", side_effect=_run):
        with pytest.raises(RuntimeError, match="non-object venue"):
            await CliNamespaceResolver(
                "container", "agent-containers", fb
            ).resolve("restricted-1")
    assert "resolve" not in fb.calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("target_type", "spawn_command", "message"),
    [
        ("local", ["copilot"], "unsupported target type"),
        ("ssh", ["ssh", "host"], "unsupported target type"),
        ("command", [], "invalid spawn_command"),
        ("command", "provider exec", "invalid spawn_command"),
        ("command", ["provider", ""], "invalid spawn_command"),
        ("command", ["provider\x00exec"], "invalid spawn_command"),
    ],
)
async def test_resolve_rejects_invalid_provider_target_shape(
    target_type: str, spawn_command: Any, message: str,
) -> None:
    fb = _Fallback()

    def _run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        return _cp(0, json.dumps({
            "type": target_type,
            "spawn_command": spawn_command,
            "venue": {
                "security_profile": "restricted",
                "ready": False,
            },
        }))

    with patch("shutil.which", _which), patch("subprocess.run", side_effect=_run):
        with pytest.raises(RuntimeError, match=message):
            await CliNamespaceResolver(
                "container", "agent-containers", fb
            ).resolve("restricted-1")
    assert "resolve" not in fb.calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("venue", "message"),
    [
        ({"workspace_folder": 7}, "venue.workspace_folder"),
        ({"security_profile": ["restricted"]}, "venue.security_profile"),
        ({"ready": "yes"}, "venue.ready"),
        ({"posture_verified": 1}, "venue.posture_verified"),
        ({"schema_version": 0}, "venue.schema_version"),
        ({"instance_id": 42}, "venue.instance_id"),
        ({"capabilities": {"host_credentials": "no"}}, "venue.capabilities"),
    ],
)
async def test_resolve_rejects_invalid_known_venue_fields(
    venue: dict[str, Any], message: str,
) -> None:
    fb = _Fallback()

    def _run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        return _cp(0, json.dumps({
            "type": "command",
            "spawn_command": ["provider", "exec"],
            "venue": venue,
        }))

    with patch("shutil.which", _which), patch("subprocess.run", side_effect=_run):
        with pytest.raises(RuntimeError, match=message):
            await CliNamespaceResolver(
                "container", "agent-containers", fb
            ).resolve("restricted-1")
    assert "resolve" not in fb.calls


@pytest.mark.asyncio
async def test_resolve_carries_structured_codespace_metadata() -> None:
    fb = _Fallback()
    metadata = {
        "name": "cs-a",
        "repo": "org/repo",
        "acp_command": "cd /workspaces/repo && copilot --acp --stdio",
        "workspace_folder": "/workspaces/repo",
    }

    def _run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        return _cp(0, json.dumps({
            "type": "command",
            "spawn_command": ["agent-codespaces", "ssh", "cs-a", "--stdio"],
            "user": "vscode",
            "codespace": metadata,
        }))

    with patch("shutil.which", _which), patch("subprocess.run", side_effect=_run):
        target = await CliNamespaceResolver(
            "codespace", "agent-codespaces", fb
        ).resolve("cs-a")

    assert target.codespace == metadata


@pytest.mark.asyncio
@pytest.mark.parametrize("spawn_command", [
    ["ssh", "x"], ["sudo", "-A", "ssh", "x"], ["agent-codespaces", "ssh", "--stdio", "cs-a"],
])
async def test_resolve_refuses_an_ssh_client_command_outside_a_codespace(
    spawn_command: list[str],
) -> None:
    """An SSH client never becomes a local command target (see ssh_command_guard)."""
    fb = _Fallback()

    def _run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        return _cp(0, json.dumps({"type": "command", "spawn_command": spawn_command}))

    with patch("shutil.which", _which), patch("subprocess.run", side_effect=_run):
        with pytest.raises(ValueError, match="runs an SSH client"):
            await CliNamespaceResolver("codespace", "agent-codespaces", fb).resolve("cs-a")
    assert "resolve" not in fb.calls


@pytest.mark.asyncio
async def test_resolve_venue_none_when_absent() -> None:
    """A spec without workspace_folder/security_profile leaves venue None."""
    fb = _Fallback()

    def _run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        return _cp(0, json.dumps(
            {"type": "command", "spawn_command": ["provider", "x"], "user": "me"}))

    with patch("shutil.which", _which), patch("subprocess.run", side_effect=_run):
        t = await CliNamespaceResolver("codespace", "agent-codespaces", fb).resolve("cs-a")
    assert t.venue is None


@pytest.mark.asyncio
async def test_resolve_worktree_type_delegates_transport_to_bridge() -> None:
    """A provider (e.g. agent-dispatch's `dispatch:` namespace, #3389) names
    *which* worktree to resume rather than building a raw spawn_command --
    agent-bridge's own worktree transport resolution builds the rest."""
    fb = _Fallback()

    def _run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        return _cp(0, json.dumps({
            "type": "worktree",
            "worktree_id": "wt-42",
            "venue": {"provider": "agent-dispatch", "target_id": "task-1"},
        }))

    with patch("shutil.which", _which), patch("subprocess.run", side_effect=_run):
        t = await CliNamespaceResolver("dispatch", "agent-dispatch", fb).resolve(
            "task-1",
        )
    assert t.type == "local"
    assert t.worktree_id == "wt-42"
    assert t.spawn_command is None
    assert t.venue == {"provider": "agent-dispatch", "target_id": "task-1"}
    assert "resolve" not in fb.calls


@pytest.mark.asyncio
async def test_resolve_worktree_type_with_host_becomes_ssh_target() -> None:
    fb = _Fallback()

    def _run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        return _cp(0, json.dumps({
            "type": "worktree", "worktree_id": "wt-7", "host": "ember",
        }))

    with patch("shutil.which", _which), patch("subprocess.run", side_effect=_run):
        t = await CliNamespaceResolver("dispatch", "agent-dispatch", fb).resolve(
            "task-2",
        )
    assert t.type == "ssh"
    assert t.host == "ember"
    assert t.worktree_id == "wt-7"


@pytest.mark.asyncio
@pytest.mark.parametrize("host", [None, "receiver"])
async def test_resolve_worktree_preserves_execution_project(host: str | None) -> None:
    fb = _Fallback()
    payload = {
        "type": "worktree", "worktree_id": "workspace",
        "project": "execution-project", "host": host,
    }
    with patch("shutil.which", _which), patch(
        "subprocess.run", return_value=_cp(0, json.dumps(payload)),
    ):
        target = await CliNamespaceResolver("dispatch", "agent-dispatch", fb).resolve("task")
    assert target.project == "execution-project"
    assert target.worktree_id == "workspace"
    assert target.cwd is None
    assert target.explicit_cwd is False
    assert target.type == ("ssh" if host else "local")
    assert fb.calls == []


@pytest.mark.asyncio
async def test_worktree_project_crosses_native_provider_boundary(tmp_path: Path) -> None:
    payload = {
        "type": "worktree", "worktree_id": "workspace", "project": "execution-project",
    }
    provider = tmp_path / "provider.py"
    provider.write_text(
        f"import json\nprint(json.dumps({payload!r}))\n", encoding="utf-8",
    )
    target = await CliNamespaceResolver(
        "dispatch", "synthetic-provider", command=[sys.executable, str(provider)],
    ).resolve("task")
    assert target.project == "execution-project"
    assert target.worktree_id == "workspace"
    assert target.cwd is None and not target.explicit_cwd


@pytest.mark.asyncio
async def test_resolve_session_type_carries_venue_unspawnable() -> None:
    """A provider with no spawnable target at all (e.g. agent-dispatch's
    `dispatch:` namespace resolving a completed headless task, #3389
    extension) -- only a durable session reference for read-only
    resolve-by-any-origin-reference lookup, never a worktree/spawn_command."""
    fb = _Fallback()

    def _run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        return _cp(0, json.dumps({
            "type": "session",
            "venue": {
                "provider": "agent-dispatch",
                "target_id": "task-9",
                "task": {"status": "completed", "owner_session_id": "s-1"},
                "attachments": [],
            },
        }))

    with patch("shutil.which", _which), patch("subprocess.run", side_effect=_run):
        t = await CliNamespaceResolver("dispatch", "agent-dispatch", fb).resolve(
            "task-9",
        )
    assert t.type == "session"
    assert t.worktree_id is None
    assert t.spawn_command is None
    assert t.venue is not None
    assert t.venue["task"]["owner_session_id"] == "s-1"
    assert "resolve" not in fb.calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ({"type": "worktree"}, "invalid worktree_id"),
        ({"type": "worktree", "worktree_id": ""}, "invalid worktree_id"),
        ({"type": "worktree", "worktree_id": "  "}, "invalid worktree_id"),
        ({"type": "worktree", "worktree_id": "wt-1", "host": ""}, "invalid host"),
        ({"type": "worktree", "worktree_id": "wt-1", "project": ""}, "invalid project"),
        ({"type": "worktree", "worktree_id": "wt-1", "project": " "}, "invalid project"),
        ({"type": "worktree", "worktree_id": "wt-1", "project": True}, "invalid project"),
        ({"type": "worktree", "worktree_id": "wt-1", "project": []}, "invalid project"),
    ],
)
async def test_resolve_worktree_type_rejects_invalid_shape(
    payload: dict[str, Any], message: str,
) -> None:
    fb = _Fallback()

    def _run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        return _cp(0, json.dumps(payload))

    with patch("shutil.which", _which), patch("subprocess.run", side_effect=_run):
        with pytest.raises(RuntimeError, match=message):
            await CliNamespaceResolver("dispatch", "agent-dispatch", fb).resolve(
                "task-1",
            )
    assert "resolve" not in fb.calls


@pytest.mark.asyncio
async def test_resolve_not_found_maps_to_keyerror() -> None:
    fb = _Fallback()
    with patch("shutil.which", _which), patch("subprocess.run", return_value=_cp(3, "", "no such cs")):
        with pytest.raises(KeyError):
            await CliNamespaceResolver("codespace", "agent-codespaces", fb).resolve("nope")
    assert "resolve" not in fb.calls  # authoritative outcome, not a fallback


@pytest.mark.asyncio
async def test_resolve_bad_state_maps_to_valueerror() -> None:
    fb = _Fallback()
    with patch("shutil.which", _which), patch("subprocess.run", return_value=_cp(4, "", "is Failed")):
        with pytest.raises(ValueError):
            await CliNamespaceResolver("codespace", "agent-codespaces", fb).resolve("cs-a")


@pytest.mark.asyncio
async def test_resolve_falls_back_on_other_nonzero() -> None:
    fb = _Fallback()
    with patch("shutil.which", _which), patch("subprocess.run", return_value=_cp(1, "", "crash")):
        t = await CliNamespaceResolver("codespace", "agent-codespaces", fb).resolve("cs-a")
    assert t.spawn_command == ["fb"]
    assert fb.calls == ["resolve"]


# --- ensure_ready / target_repo ------------------------------------------

@pytest.mark.asyncio
async def test_ensure_ready_ok_and_not_ready() -> None:
    fb = _Fallback()
    with patch("shutil.which", _which), patch("subprocess.run", return_value=_cp(0)):
        await CliNamespaceResolver("codespace", "agent-codespaces", fb).ensure_ready("cs-a")
    with patch("shutil.which", _which), patch("subprocess.run", return_value=_cp(1, "", "not reachable")):
        with pytest.raises(RuntimeError):
            await CliNamespaceResolver("codespace", "agent-codespaces", fb).ensure_ready("cs-a")


@pytest.mark.asyncio
async def test_target_repo_cli_and_fallback() -> None:
    fb = _Fallback()
    with patch("shutil.which", _which), patch("subprocess.run", return_value=_cp(0, "owner/name\n")):
        assert await CliNamespaceResolver("codespace", "agent-codespaces", fb).target_repo("cs") == "owner/name"
    with patch("shutil.which", _which), patch("subprocess.run", return_value=_cp(0, "  \n")):
        assert await CliNamespaceResolver("codespace", "agent-codespaces", fb).target_repo("cs") is None


@pytest.mark.asyncio
async def test_no_fallback_list_degrades_to_empty_when_cli_absent() -> None:
    # A missing provider binstub with no in-process fallback (e.g. the
    # ``codespace:`` namespace inside the elevated sub-daemon, which cannot see
    # the agent-codespaces binstub) must NOT raise from list() -- it means "no
    # dynamic agents from this provider". Degrade to empty so agent enumeration
    # stays clean (previously this produced a scary RuntimeError traceback on
    # every list).
    r = CliNamespaceResolver("codespace", "agent-codespaces", fallback=None)
    with patch("shutil.which", return_value=None):
        assert await r.list() == []


@pytest.mark.asyncio
async def test_no_fallback_resolve_still_raises_when_cli_absent() -> None:
    # resolve/ensure_ready stay strict: you cannot spawn what you cannot
    # resolve, so the degraded-list path must not soften these.
    r = CliNamespaceResolver("codespace", "agent-codespaces", fallback=None)
    with patch("shutil.which", return_value=None):
        with pytest.raises(RuntimeError):
            await r.resolve("cs-a")
        with pytest.raises(RuntimeError):
            await r.ensure_ready("cs-a")


# --- list(): genuine provider failure (vs. legitimate absence) -----------
#
# A found binstub whose namespace-list genuinely
# fails (timeout, non-zero exit, unparseable output) with no in-process
# fallback must NOT degrade to [] like the "not installed" case above --
# that would let AgentResolver.list_agents_async() treat a partial/failed
# scan as an authoritative empty roster and silently drop real agents from
# a --subscribe diff with no ``removed`` frame at all.

@pytest.mark.asyncio
async def test_no_fallback_list_raises_incomplete_on_timeout() -> None:
    r = CliNamespaceResolver("codespace", "agent-codespaces", fallback=None)
    with patch("shutil.which", _which), patch(
        _LIST_RUN,
        side_effect=subprocess.TimeoutExpired(cmd=["agent-codespaces"], timeout=3.5),
    ):
        with pytest.raises(NamespaceListIncomplete):
            await r.list(timeout=3.5)


@pytest.mark.asyncio
async def test_no_fallback_list_raises_incomplete_on_nonzero_exit() -> None:
    r = CliNamespaceResolver("codespace", "agent-codespaces", fallback=None)
    with patch("shutil.which", _which), patch(
        _LIST_RUN, return_value=_cp(1, "", "boom")
    ):
        with pytest.raises(NamespaceListIncomplete):
            await r.list()


@pytest.mark.asyncio
async def test_no_fallback_list_raises_incomplete_on_unparseable_output() -> None:
    r = CliNamespaceResolver("codespace", "agent-codespaces", fallback=None)
    with patch("shutil.which", _which), patch(
        _LIST_RUN, return_value=_cp(0, "not json")
    ):
        with pytest.raises(NamespaceListIncomplete):
            await r.list()


@pytest.mark.asyncio
async def test_with_fallback_list_still_falls_back_on_genuine_failure() -> None:
    # A fallback resolver, when present, still covers a genuine failure --
    # only the no-fallback case must raise instead of silently degrading.
    fb = _Fallback()
    r = CliNamespaceResolver("codespace", "agent-codespaces", fallback=fb)
    with patch("shutil.which", _which), patch(
        _LIST_RUN, return_value=_cp(1, "", "boom")
    ):
        agents = await r.list()
    assert [a.name for a in agents] == ["fallback-cs"]
    assert fb.calls == ["list"]


# --- restricted (container) variant + signature-aware fallback (#892 Inc 3b) ---

import inspect  # noqa: E402

from agent_bridge.agent_registry import RestrictedCliNamespaceResolver  # noqa: E402


class _NarrowFallback(NamespaceResolver):
    """A fallback whose resolve(name) takes NO cross-repo/plugin kwargs."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    @property
    def prefix(self) -> str:
        return "container"

    async def list(self) -> list[NamespaceAgentInfo]:
        self.calls.append("list")
        return [NamespaceAgentInfo(name="fb-ctr")]

    async def resolve(self, name: str) -> SpawnTarget:  # type: ignore[override]
        self.calls.append("resolve")
        return SpawnTarget(type="command", spawn_command=["fb"], user=None)


def test_restricted_resolve_signature_hides_cross_repo() -> None:
    # agent-bridge introspects resolver.resolve to decide cross-repo support.
    restricted = inspect.signature(RestrictedCliNamespaceResolver.resolve)
    assert "repo" not in restricted.parameters
    assert "extra_plugins" not in restricted.parameters
    full = inspect.signature(CliNamespaceResolver.resolve)
    assert "repo" in full.parameters and "extra_plugins" in full.parameters


@pytest.mark.asyncio
async def test_restricted_resolve_uses_cli_name_only() -> None:
    fb = _NarrowFallback()
    seen: dict[str, Any] = {}

    def _run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        seen["argv"] = argv
        return _cp(0, json.dumps({"type": "command", "spawn_command": ["docker", "x"], "user": "u"}))

    with patch("shutil.which", _which), patch("subprocess.run", side_effect=_run):
        t = await RestrictedCliNamespaceResolver("container", "agent-containers", fb).resolve("ctr-1")
    assert t.spawn_command == ["docker", "x"]
    # name-only argv -- no cross-repo/plugin flags leak to a container provider.
    assert seen["argv"] == ["/usr/bin/agent-codespaces", "namespace-resolve", "ctr-1"]


@pytest.mark.asyncio
async def test_signature_aware_fallback_drops_unsupported_kwargs() -> None:
    # The core 3b fix: falling back to a NARROW resolver must not TypeError on
    # repo/extra_plugins -- they are dropped to match the fallback's signature.
    fb = _NarrowFallback()
    with patch("shutil.which", _which), patch("subprocess.run", return_value=_cp(1, "", "crash")):
        t = await CliNamespaceResolver("container", "agent-containers", fb)._resolve_impl(
            "ctr-1", repo="o/r", repo_remote="https://x", extra_plugins=[_plugin(source="/p")],
        )
    assert t.spawn_command == ["fb"]
    assert fb.calls == ["resolve"]


# --- list() caching (perf hardening: namespace-list is a slow, often
# network-bound subprocess -- e.g. agent-codespaces enumerating CodeSpaces
# across mapped GitHub accounts measured 4-10s in production) ---------------

@pytest.mark.asyncio
async def test_list_is_cached_within_ttl() -> None:
    fb = _Fallback()
    payload = json.dumps([{"name": "cs-a", "state": "available"}])
    calls = 0

    def _run(_argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        return _cp(0, payload)

    resolver = CliNamespaceResolver("codespace", "agent-codespaces", fb)
    with patch("shutil.which", _which), patch(_LIST_RUN, side_effect=_run):
        first = await resolver.list()
        second = await resolver.list()
    assert [a.name for a in first] == ["cs-a"]
    assert second == first
    assert calls == 1  # second call served from the in-memory cache


@pytest.mark.asyncio
async def test_list_cache_disabled_via_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_NAMESPACE_LIST_TTL", "0")
    fb = _Fallback()
    payload = json.dumps([{"name": "cs-a", "state": "available"}])
    calls = 0

    def _run(_argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        return _cp(0, payload)

    resolver = CliNamespaceResolver("codespace", "agent-codespaces", fb)
    with patch("shutil.which", _which), patch(_LIST_RUN, side_effect=_run):
        await resolver.list()
        await resolver.list()
    assert calls == 2  # TTL=0 (off) re-queries every call


@pytest.mark.asyncio
async def test_list_cache_expires_after_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_NAMESPACE_LIST_TTL", "5")
    fb = _Fallback()
    payload = json.dumps([{"name": "cs-a", "state": "available"}])
    calls = 0

    def _run(_argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        return _cp(0, payload)

    fake_now = [1000.0]
    resolver = CliNamespaceResolver("codespace", "agent-codespaces", fb)
    with (
        patch("shutil.which", _which),
        patch(_LIST_RUN, side_effect=_run),
        patch("time.monotonic", side_effect=lambda: fake_now[0]),
    ):
        await resolver.list()
        fake_now[0] += 6  # past the 5s TTL
        await resolver.list()
    assert calls == 2


@pytest.mark.asyncio
async def test_invalidate_list_cache_forces_requery() -> None:
    fb = _Fallback()
    payload = json.dumps([{"name": "cs-a", "state": "available"}])
    calls = 0

    def _run(_argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        return _cp(0, payload)

    resolver = CliNamespaceResolver("codespace", "agent-codespaces", fb)
    with patch("shutil.which", _which), patch(_LIST_RUN, side_effect=_run):
        await resolver.list()
        resolver.invalidate_list_cache()
        await resolver.list()
    assert calls == 2


@pytest.mark.asyncio
async def test_successful_resolve_invalidates_list_cache() -> None:
    fb = _Fallback()
    list_payload = json.dumps([{"name": "cs-a", "state": "available"}])
    resolve_payload = json.dumps(
        {"type": "command", "spawn_command": ["provider", "x"], "user": "me"}
    )

    def _run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if argv[1] == "namespace-list":
            return _cp(0, list_payload)
        return _cp(0, resolve_payload)

    resolver = CliNamespaceResolver("codespace", "agent-codespaces", fb)
    with (
        patch("shutil.which", _which), patch("subprocess.run", side_effect=_run),
        patch(_LIST_RUN, side_effect=_run),
    ):
        await resolver.list()
        assert resolver._list_cache is not None
        await resolver.resolve("cs-a")
        assert resolver._list_cache is None  # invalidated by the successful resolve


@pytest.mark.asyncio
async def test_successful_ensure_ready_invalidates_list_cache() -> None:
    fb = _Fallback()
    list_payload = json.dumps([{"name": "cs-a", "state": "available"}])

    def _run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if argv[1] == "namespace-list":
            return _cp(0, list_payload)
        return _cp(0)

    resolver = CliNamespaceResolver("codespace", "agent-codespaces", fb)
    with (
        patch("shutil.which", _which), patch("subprocess.run", side_effect=_run),
        patch(_LIST_RUN, side_effect=_run),
    ):
        await resolver.list()
        assert resolver._list_cache is not None
        await resolver.ensure_ready("cs-a")
        assert resolver._list_cache is None
