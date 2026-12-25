"""Optional inventory parser compatibility and actual contained child ownership."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, cast
from collections.abc import Callable

import pytest

from agent_worktrees import pr_credential_command, pr_inventory_cli
from agent_worktrees.providers import github_inventory as inventory
from agent_worktrees.providers.github_inventory_query import query
from test_github_inventory_query import envelope, transport
from test_github_snapshot_batch_boundary import config_file
from test_pr_observation_credentials import Source


@pytest.mark.parametrize("endpoint", ["https://github.com", "https://api.github.com"])
def test_real_cli_and_credential_child_emit_compact_inventory_from_neutral_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    endpoint: str,
) -> None:
    from agent_worktrees import __main__ as main, config
    from agent_worktrees.providers.base import run_cli

    selected = config_file(tmp_path, endpoint=endpoint)
    material = {
        "schema": "fleet-manager.forge-credential", "version": 1, "token": "synthetic-child",
        "expires_at": time.time() + 30,
        "forge": {"provider": "github", "api_base": "https://api.github.com",
                  "repository": "owner/repository", "permission": "observe", "authentication": "bearer"},
    }
    response = "HTTP/1.1 200 OK\r\n\r\n" + json.dumps(envelope([7]))
    child = tmp_path / "query_child.py"
    child.write_text(
        "import json, sys\n"
        "lines = sys.stdin.read().splitlines()\n"
        "header = json.loads(lines[0].partition(' = ')[2])\n"
        "assert header.endswith('synthetic-child')\n"
        "value = json.loads(json.loads(lines[1].partition(' = ')[2]))\n"
        "assert value['variables'] == {'owner': 'owner', 'name': 'repository', 'first': 1, 'after': None}\n"
        "assert value['query'].startswith('\\nquery PRInventory(')\n"
        "assert 'synthetic-child' not in repr(sys.argv)\n"
        "sys.stdout.write(" + repr(response) + ")\n", encoding="utf-8",
    )
    calls = []

    def invoke(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert argv[0] == "curl" and argv[argv.index("-X") + 1] == "POST"
        calls.append(argv)
        return run_cli([sys.executable, str(child)], **kwargs)

    monkeypatch.setattr(inventory, "run_cli", invoke)
    monkeypatch.chdir(tmp_path)
    config.set_active_project(None)
    monkeypatch.setattr(main, "_ensure_cluster_loaded", lambda: pytest.fail("inventory loaded lifecycle"))
    monkeypatch.setattr(main, "_resolve_active_project", lambda *_: pytest.fail("inventory resolved a project"))
    assert main.main([
        "pr-watch", "inventory", "owner/repository", "--config", str(selected),
        "--query-profile", "compact-v1", "--max-pulls", "1",
        "--credential-command", json.dumps([
            sys.executable, "-c", "print(" + repr(json.dumps(material)) + ")",
        ]), "--json",
    ]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["schema"] == "agent-worktrees.pr-inventory-query" and result["version"] == 1
    assert result["outcome"] == "complete" and result["numbers"] == [7]
    assert len(calls) == result["credential_acquisitions"] == 1
    assert "synthetic-child" not in json.dumps(result)


def test_passive_capability_addition_and_legacy_result(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_worktrees.providers import observation_inventory

    monkeypatch.setattr(pr_credential_command, "run_caller_owned",
                        lambda *_a, **_kw: pytest.fail("passive discovery acquired credentials"))
    assert pr_inventory_cli.dispatch(["--contract", "--json"]) == 0
    declaration = json.loads(capsys.readouterr().out)
    assert declaration["protocol"] == "agent-worktrees.pr-inventory/v1"
    assert declaration["providers"] == ["github", "gitea"] and declaration["effects"] == "none"
    feature = declaration["inventory_query"]
    assert feature["protocol"] == "agent-worktrees.pr-inventory-query/v1"
    assert feature["option"] == "--query-profile" and feature["profiles"] == ["compact-v1"]
    assert feature["caller_backoff_persistence_required"] is True
    assert feature["maximum_page_size"] == 50 and feature["rest_default"] == "unchanged"
    monkeypatch.setattr(pr_credential_command, "command_source", lambda *_a, **_kw: Source())
    calls = []

    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "[]", "")

    monkeypatch.setattr(observation_inventory, "run_cli", run)
    assert pr_inventory_cli.dispatch([
        "owner/repository", "--config", str(config_file(tmp_path, endpoint="https://github.com")),
        "--credential-command", json.dumps([sys.executable]), "--json",
    ]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "schema": "agent-worktrees.pr-inventory", "version": 1, "provider": "github",
        "api_base": "https://github.com", "repo": "owner/repository", "outcome": "complete",
        "numbers": [], "pages": 1, "error": "", "max_pages": 4, "max_pulls": 200,
    }
    assert len(calls) == 1 and calls[0][0] == "gh"


@pytest.mark.parametrize("defect", [
    "unknown", "abbreviation", "profile", "enterprise", "provider", "account",
    "pages", "pulls", "size", "seconds", "contract",
])
def test_bad_optional_selection_refuses_before_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, defect: str,
) -> None:
    selected = config_file(
        tmp_path, provider="gitea" if defect == "provider" else "github",
        endpoint="https://enterprise.example/api/v3" if defect == "enterprise" else "https://api.github.com",
    )
    monkeypatch.setattr(pr_credential_command, "command_source",
                        lambda *_a, **_kw: pytest.fail("invalid selection reached credentials"))
    argv = [
        "owner/repository", "--config", str(selected), "--query-profile", "compact-v1",
        "--credential-command", json.dumps([sys.executable]), "--json",
    ]
    if defect == "unknown":
        argv.extend(["--query", "mutation {}"])
    elif defect == "abbreviation":
        argv[argv.index("--query-profile")] = "--query-prof"
    elif defect == "profile":
        argv[argv.index("compact-v1")] = "unknown"
    elif defect == "account":
        argv.extend(["--expected-account", "reviewer"])
    elif defect in ("pages", "pulls", "size", "seconds"):
        flag = {"pages": "--max-pages", "pulls": "--max-pulls", "size": "--page-size", "seconds": "--seconds"}[defect]
        argv.extend([flag, "0"])
    elif defect == "contract":
        argv = ["--contract", "--query-profile", "compact-v1", "--json"]
    assert pr_inventory_cli.dispatch(argv) == 2


@pytest.mark.parametrize("at", ["credential", "query"])
def test_unknown_cleanup_propagates_without_fabricated_inventory(
    monkeypatch: pytest.MonkeyPatch, at: str,
) -> None:
    from agent_procutil.owned_process import OwnedCleanupError

    def fail(*_args: Any, **_kwargs: Any) -> Any:
        raise OwnedCleanupError(None)

    monkeypatch.setattr(inventory, "run_cli", fail)
    with pytest.raises(OwnedCleanupError):
        inventory.inventory("owner/repository", credential_source=fail if at == "credential" else Source())


@pytest.mark.parametrize("expired_before_send", [False, True])
def test_expiry_never_publishes_late_members(
    monkeypatch: pytest.MonkeyPatch, expired_before_send: bool,
) -> None:
    material = replace(Source()(), expires_at=int(time.time()) + 10)

    def expired() -> dict[str, Any]:
        monkeypatch.setattr(time, "time", lambda: material.expires_at + 1)
        return envelope([7])

    calls = transport(monkeypatch, [expired])
    if expired_before_send:
        expired()
    result = inventory.inventory("owner/repository", credential_source=lambda: material)
    assert result["outcome"] == "unavailable" and result["numbers"] == []
    assert len(calls) == (0 if expired_before_send else 1)


def test_whole_operation_deadline_preserves_accepted_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: clock)

    def late() -> dict[str, Any]:
        nonlocal clock
        clock += 2
        return envelope([8], total=2)

    calls = transport(monkeypatch, [envelope([7], total=2, after="next"), late])
    result = inventory.inventory("owner/repository", credential_source=Source(), deadline=clock + 1)
    assert result["outcome"] == "partial" and result["numbers"] == [7] and len(calls) == 2
    assert result["error"] == "operation-budget-exhausted"


@pytest.mark.parametrize("after", [True, "", "line\nbreak", "x" * 1025])
def test_query_refuses_invalid_cursor_and_arbitrary_documents(after: Any) -> None:
    with pytest.raises(ValueError):
        query("owner/repository", 50, after)
    with pytest.raises(TypeError):
        cast(Callable[..., object], inventory.inventory)(
            "owner/repository", credential_source=Source(), query="mutation {}",
        )
    assert query("owner/repository", 1)["query"] == query("other/project", 50)["query"]
