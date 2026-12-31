"""Layered related-repo plugin selection for container, SSH and local Dev Box workers."""

from __future__ import annotations

import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from agent_bridge import related_plugins as rp
from agent_bridge.transport import PluginRef

_real_read_layered_related = rp._read_layered_related

_SELECTED = {"source": "dev-locally@synthetic", "enable": True}
_LAYERED_ROWS: list[dict[str, Any]] = [
    {"name": "other", "locus": {"container": {"repo": "elsewhere"}},
     "plugins": [{"source": "other@synthetic", "enable": True}]},
    {"name": "product", "locus": {"container": {"repo": "example-org/product-venue"}},
     "provenance": {"layer": "machine"},
     "plugins": [_SELECTED, {"source": "product-harness@synthetic", "enable": True}]},
]
_LEGACY = "related:\n  product:\n    plugins:\n      - { source: legacy@synthetic }\n"


def _write_related(anchor: Path, body: str) -> None:
    folder = anchor / ".agent-worktrees"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "related.yaml").write_text(body, encoding="utf-8")


def _serve(monkeypatch: pytest.MonkeyPatch, views: dict[Path, list[dict[str, Any]] | None]) -> list[Path]:
    seen: list[Path] = []

    def read(anchor: Path) -> list[dict[str, Any]] | None:
        seen.append(anchor)
        return views.get(anchor)

    monkeypatch.setattr(rp, "_read_layered_related", read)
    return seen


def test_layered_view_supplies_plugins_when_checkout_declares_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_related(tmp_path, "related: {}\n")
    seen = _serve(monkeypatch, {tmp_path: _LAYERED_ROWS})
    for repo in ("product", "EXAMPLE-ORG/product-venue"):
        assert rp.declared_related_plugins(repo, [tmp_path]) == [PluginRef("dev-locally@synthetic")]
    assert seen == [tmp_path, tmp_path]


def test_layered_selection_outranks_legacy_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_related(tmp_path, _LEGACY)
    _serve(monkeypatch, {tmp_path: _LAYERED_ROWS})
    assert rp.declared_related_plugins("product", [tmp_path]) == [PluginRef("dev-locally@synthetic")]


def test_empty_layered_selection_is_authoritative(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    _write_related(first, _LEGACY)
    _serve(monkeypatch, {first: [{"name": "product", "plugins": []}], second: _LAYERED_ROWS})
    assert rp.declared_related_plugins("product", [first, second]) == []


def test_unmatched_layered_view_continues_to_next_anchor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    _write_related(first, _LEGACY)
    seen = _serve(monkeypatch, {first: [{"name": "unrelated", "plugins": []}], second: _LAYERED_ROWS})
    assert rp.declared_related_plugins("product", [first, second]) == [PluginRef("dev-locally@synthetic")]
    assert seen == [first, second]


def test_unmatched_layered_views_defer_to_external_topology_documents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No view names the repo, so an external ``machines_yaml`` document still decides."""
    anchor, external = tmp_path / "anchor", tmp_path / "external"
    _write_related(anchor, "related: {}\n")
    _write_related(external, _LEGACY)
    _serve(monkeypatch, {anchor: [{"name": "unrelated", "plugins": []}]})
    monkeypatch.setattr(rp, "_topologies", lambda: [(anchor, [external])])
    monkeypatch.setattr(rp, "_plugin_roots", lambda scope: [])
    assert rp.declared_related_plugins("product", [anchor]) == [PluginRef("legacy@synthetic")]


def test_unmatched_layered_view_keeps_anchor_omission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A view that supersedes the anchor's legacy file and omits the repo is not revived."""
    _write_related(tmp_path, _LEGACY)
    _serve(monkeypatch, {tmp_path: [{"name": "unrelated", "plugins": []}]})
    monkeypatch.setattr(rp, "_topologies", lambda: [(tmp_path, [])])
    monkeypatch.setattr(rp, "_plugin_roots", lambda scope: [])
    assert rp.declared_related_plugins("product", [tmp_path]) == []


@pytest.mark.parametrize("rows", [None, [], [{"name": "product", "locus": {}}]])
def test_legacy_file_used_per_anchor_without_layered_plugins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]] | None,
) -> None:
    """No owner, an empty view, or an owner that predates the ``plugins`` field."""
    _write_related(tmp_path, _LEGACY)
    _serve(monkeypatch, {tmp_path: rows})
    assert rp.declared_related_plugins("product", [tmp_path]) == [PluginRef("legacy@synthetic")]


def test_empty_legacy_selection_is_authoritative(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    _write_related(first, "related:\n  product:\n    plugins: []\n")
    _serve(monkeypatch, {second: _LAYERED_ROWS})
    assert rp.declared_related_plugins("product", [first, second]) == []


@pytest.mark.parametrize(("legacy", "rows"), [
    ("related: {}\n", _LAYERED_ROWS),
    ("related: {}\n", [{"name": "product", "plugins": []}]),
    (_LEGACY, None),
])
def test_later_anchors_not_queried_after_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy: str, rows: list[dict[str, Any]] | None,
) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    _write_related(first, legacy)
    seen = _serve(monkeypatch, {first: rows, second: _LAYERED_ROWS})
    rp.declared_related_plugins("product", [first, second])
    assert seen == [first]


def _fake_owner(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, body: str) -> None:
    script = tmp_path / "fake_owner.py"
    script.write_text(body, encoding="utf-8")
    monkeypatch.setattr(
        "agent_bridge.session_lifecycle_cli._agent_worktrees_launch_prefix",
        lambda: [sys.executable, str(script)],
    )


def test_layered_reader_invokes_owner_related_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_owner(monkeypatch, tmp_path, (
        "import json, sys\n"
        "print(json.dumps({'related': [{'name': 'argv', 'plugins': sys.argv[1:]}, 'junk']}))\n"
    ))
    assert _real_read_layered_related(tmp_path) == [
        {"name": "argv", "plugins": ["related", "list", "--json", "--repo", str(tmp_path)]},
    ]


@pytest.mark.parametrize("body", [
    "import sys\nsys.exit(3)\n",
    "print('not json')\n",
    "print('{\"related\": {}}')\n",
])
def test_layered_reader_fails_safe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    _fake_owner(monkeypatch, tmp_path, body)
    assert _real_read_layered_related(tmp_path) is None


def test_layered_reader_without_owner_returns_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent_bridge.session_lifecycle_cli._agent_worktrees_launch_prefix", lambda: None)
    assert _real_read_layered_related(tmp_path) is None


def test_layered_reader_timeout_bounds_descendants_holding_pipes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_owner(monkeypatch, tmp_path, (
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "time.sleep(60)\n"
    ))
    monkeypatch.setattr(rp, "_LAYERED_TIMEOUT_SECONDS", 2)
    started = time.monotonic()
    assert _real_read_layered_related(tmp_path) is None
    assert time.monotonic() - started < 30


# --- Venue wiring -------------------------------------------------------------


def _capture_plan(monkeypatch: pytest.MonkeyPatch) -> list[list[dict[str, Any]]]:
    observed: list[list[dict[str, Any]]] = []

    def build(specs: list[dict[str, Any]], roots: list[Path], **_kwargs: Any) -> dict[str, Any]:
        observed.append(specs)
        return {"plugins": specs}

    monkeypatch.setattr("agent_bridge.venue_plugins.build_plan", build)
    monkeypatch.setattr("agent_bridge.venue_plugins.requires_repository_binding", lambda *_a: False)
    monkeypatch.setattr("agent_bridge.related_plugins.control_plane_anchors", lambda: [])
    return observed


def _controller(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, related: str) -> Path:
    root = tmp_path / "controller"
    _write_related(root, related)
    _serve(monkeypatch, {root: _LAYERED_ROWS})
    return root


@pytest.mark.asyncio
async def test_container_stages_layered_plugins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_bridge.venue_plugins import prepare_venue_plugins

    root = _controller(tmp_path, monkeypatch, "related: {}\n")
    observed = _capture_plan(monkeypatch)
    monkeypatch.setattr("agent_bridge.venue_plugins.build_prepare_script", lambda *_a: "PREPARE")
    transport = SimpleNamespace(boundary="container", run=AsyncMock(return_value=(0, "__VENUE_PLUGINS__{}", "")))
    await prepare_venue_plugins(
        {"name": "example", "repo": "product"}, transport, "/selected", controller_cwd=str(root),
    )
    assert observed == [[_SELECTED]]


_SEEDED = [{"source": "legacy@synthetic", "enable": True}, {"source": "stale@synthetic", "enable": True}]


@pytest.mark.asyncio
@pytest.mark.parametrize(("plugins", "expected"), [
    ([], []),
    ([{"source": "legacy@synthetic", "enable": False}], [[{"source": "legacy@synthetic", "enable": False}]]),
])
async def test_container_layered_selection_replaces_seeded_related_plugins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    plugins: list[dict[str, Any]], expected: list[list[dict[str, Any]]],
) -> None:
    """Namespace metadata seeds committed-file selections; a layered view replaces them."""
    from agent_bridge.venue_plugins import venue_plugin_plan

    root = tmp_path / "controller"
    _write_related(root, _LEGACY)
    _serve(monkeypatch, {root: [{"name": "product", "plugins": plugins}]})
    observed = _capture_plan(monkeypatch)
    await venue_plugin_plan(
        {"name": "example", "repo": "product", "related_plugins": _SEEDED},
        controller_cwd=str(root), layered_related=True,
    )
    assert observed == expected


@pytest.mark.asyncio
async def test_container_keeps_seeded_related_plugins_without_layered_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.venue_plugins import venue_plugin_plan

    root = tmp_path / "controller"
    _write_related(root, _LEGACY)
    _serve(monkeypatch, {})
    observed = _capture_plan(monkeypatch)
    await venue_plugin_plan(
        {"name": "example", "repo": "product", "related_plugins": _SEEDED},
        controller_cwd=str(root), layered_related=True,
    )
    assert observed == [_SEEDED]


@pytest.mark.asyncio
async def test_local_devbox_stages_layered_plugins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_bridge.venue_plugins import local_plugin_request

    root = _controller(tmp_path, monkeypatch, "related: {}\n")
    observed = _capture_plan(monkeypatch)
    monkeypatch.setattr(
        "agent_bridge.privileged_plugins.controller_source", lambda _target: (True, str(root)),
    )
    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)
    request = await local_plugin_request(SimpleNamespace(venue={}, project="product"), str(checkout), {})
    assert observed == [[_SELECTED]]
    assert request is not None and request["repo"] == str(checkout.resolve())


@pytest.mark.asyncio
async def test_ssh_stages_layered_plugins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_bridge import ssh_plugin_preparation
    from agent_bridge.spawn_target import SpawnTarget

    root = _controller(tmp_path, monkeypatch, "related: {}\n")
    observed = _capture_plan(monkeypatch)
    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)

    async def fake_run_python(_manager: Any, _target: Any, program: str, **_kw: Any) -> str:
        import json

        resolved = str(checkout.resolve())
        if "__VENUE_CHECKOUT__" in program:
            return "__VENUE_CHECKOUT__" + json.dumps({
                "requested_cwd": str(checkout),
                "cwd": resolved,
                "applicable": True,
                "repository_root": resolved,
            }) + "\n"
        return (
            "__VENUE_PLUGINS__{}\n"
            + "__VENUE_PLUGIN_CONTEXT__"
            + json.dumps({
                "version": 1,
                "cwd": resolved,
                "repository_root": resolved,
                "plugins": [],
                "logical_payloads": {},
            })
            + "\n"
        )

    monkeypatch.setattr(ssh_plugin_preparation, "_run_python", fake_run_python)
    monkeypatch.setattr(ssh_plugin_preparation, "build_prepare_python", lambda *_a, **_kw: "PREPARE")
    monkeypatch.setattr(
        "agent_bridge.venue_plugins.resolve_controller_cwd",
        AsyncMock(return_value=str(root)),
    )
    target = SpawnTarget(type="ssh", host="synthetic-host", cwd=str(checkout), project="product")
    assert await ssh_plugin_preparation.prepare_ssh_plugins(target, cast("Any", SimpleNamespace()), environment={}) == []
    assert observed == [[_SELECTED]]


def test_layered_selection_matches_registered_remote_and_refuses_ambiguous(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = tmp_path / "repos.yaml"
    registry.write_text(
        "repos:\n  product:\n    remote: https://github.com/example/project.git\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(rp, "_REPOS_YAML", registry)
    _write_related(tmp_path, "related: {}\n")
    seen = _serve(monkeypatch, {tmp_path: _LAYERED_ROWS})

    assert rp.declared_related_plugins(
        "example/project", [tmp_path], match_registered_remote=True,
    ) == [PluginRef("dev-locally@synthetic")]
    assert seen == [tmp_path]

    registry.write_text(
        "repos:\n  first:\n    remote: https://github.com/example/project.git\n"
        "  second:\n    remote: git@github.com:example/project.git\n",
        encoding="utf-8",
    )
    seen.clear()
    with pytest.raises(RuntimeError, match="multiple registered projects"):
        rp.declared_related_plugins("example/project", [tmp_path], match_registered_remote=True)
    assert seen == []


@pytest.mark.parametrize(("prefix", "expected_layered"), [
    ("container", True),
    ("ssh", True),
    ("codespace", False),
])
def test_cli_mode_uses_layered_plugins_for_container_and_ssh_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prefix: str, expected_layered: bool,
) -> None:
    from agent_bridge import cli_mode_provider

    root = tmp_path / "controller"
    (root / ".git").mkdir(parents=True)
    _write_related(root, _LEGACY)
    monkeypatch.chdir(root)
    monkeypatch.setattr("agent_bridge.local_cache_refresh._checkout_root", lambda _p: root)
    monkeypatch.setattr(rp, "control_plane_anchors", lambda: [])
    queried = _serve(monkeypatch, {root: _LAYERED_ROWS})
    registry = tmp_path / "repos.yaml"
    registry.write_text(
        "repos:\n  product:\n    remote: https://github.com/example/project.git\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(rp, "_REPOS_YAML", registry)
    monkeypatch.setattr("agent_bridge.cli_mode_provider.shutil.which", lambda name: f"/bin/{name}")

    calls: list[list[str]] = []

    def run(argv: list[str], **_kw: Any) -> SimpleNamespace:
        calls.append(argv)
        if argv[1] == "namespace-target-repo":
            repo = "example/project" if prefix == "ssh" else "product"
            return SimpleNamespace(returncode=0, stdout=repo)
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr("agent_bridge.cli_mode_provider.subprocess.run", run)
    with pytest.raises(SystemExit) as result:
        cli_mode_provider._cmd_create_cli(f"{prefix}:example", None, None)
    assert result.value.code == 0
    launch = calls[1]
    if expected_layered:
        assert queried == [root]
        assert "--stage-plugin" in launch and "dev-locally@synthetic" in launch
        assert "legacy@synthetic" not in launch
    else:
        assert queried == []
        assert "--stage-plugin" in launch and "legacy@synthetic" in launch
        assert "dev-locally@synthetic" not in launch


@pytest.mark.asyncio
async def test_codespace_plan_keeps_committed_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.venue_plugins import prepare_venue_plugins

    root = _controller(tmp_path, monkeypatch, _LEGACY)
    observed = _capture_plan(monkeypatch)
    queried = _serve(monkeypatch, {root: _LAYERED_ROWS})
    legacy = {"source": "legacy@synthetic", "enable": True}
    provider = AsyncMock(return_value=(0, '{"plugins": []}', ""))
    monkeypatch.setattr("agent_bridge.session_host.container_transport._run_provider", provider)
    monkeypatch.setattr("agent_bridge.transport._reresolve_stale_interpreter", lambda argv: argv)
    monkeypatch.setattr("agent_bridge.venue_plugins.build_prepare_script", lambda *_a: "PREPARE")
    transport = SimpleNamespace(
        boundary="codespace", run=AsyncMock(return_value=(0, "__VENUE_PLUGINS__{}", "")),
    )
    await prepare_venue_plugins(
        {"name": "example", "repo": "product", "provider_command": ["provider"]},
        transport, "/selected", controller_cwd=str(root),
    )
    assert queried == []
    assert observed == [[legacy]]
