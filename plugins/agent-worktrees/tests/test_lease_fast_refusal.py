"""Fast-path local refusal and minimal config loading for lease and readiness CLI.

Regression coverage for ThomasMichon/copilot-extensions#3342:
- ``agent-worktrees lease acquire`` on an unbound external-state project refuses
  locally without loading the full CLI command surface, control-plane PR maps,
  knowledge preference overlays, or constructing ``GitLeaseStore``.
- ``coordination-readiness`` and ``get lease-origin`` avoid foreign-repo PR
  overlays, knowledge preference overlays, duplicate config loads, and
  unnecessary worktree-inference git calls.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import agent_worktrees.__main__ as main_mod
from agent_worktrees import (
    config as cfg,
    context_cli,
    coordination_readiness_cli,
    identity_read_entry,
    lease_cli,
    lease_config,
)


def _stateless_config(*, knowledge_repo: str = "") -> SimpleNamespace:
    repo = SimpleNamespace(
        anchor="/tmp/stateless-harness",
        remote="origin",
        worktree_root="/tmp/stateless-harness.worktrees",
        stateless=True,
        requires_external_state_root=True,
        pr=SimpleNamespace(enabled=False, required=False, provider=""),
    )
    return SimpleNamespace(
        repo_name="stateless-harness",
        knowledge_repo=knowledge_repo,
        default_repo=repo,
        repos={"stateless-harness": repo},
        srcroot="/tmp",
        machine="test-host",
        platform="linux",
    )


def test_lease_acquire_unbound_refuses_without_full_cluster_pr_map_or_store(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[dict[str, Any]] = []

    def fail_cluster() -> None:
        raise AssertionError("lease dispatch must not load the full command cluster")

    def fail_store(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("unbound lease acquire must refuse before GitLeaseStore")

    def fake_load_config(
        path: Path | None = None,
        *,
        include_control_plane_related_pr: bool = True,
        include_knowledge_preferences: bool = True,
        project: str | None = None,
        strict_inrepo_config: bool = False,
    ) -> Any:
        calls.append({
            "include_control_plane_related_pr": include_control_plane_related_pr,
            "include_knowledge_preferences": include_knowledge_preferences,
        })
        return _stateless_config(knowledge_repo="")

    monkeypatch.setattr(main_mod, "_ensure_cluster_loaded", fail_cluster)
    monkeypatch.setattr(lease_cli, "GitLeaseStore", fail_store)
    monkeypatch.setattr(cfg, "load_config", fake_load_config)
    monkeypatch.setattr(cfg, "active_project", lambda: "stateless-harness")
    monkeypatch.delenv(lease_config.ORIGIN_ENV, raising=False)
    monkeypatch.setattr(main_mod, "_resolve_active_project", lambda _p: ("stateless-harness", None))

    rc = main_mod.main([
        "lease", "acquire", "codespace", "cs-1", "--holder", "host/stateless-harness/wt-1",
    ])

    assert rc == 5
    err = json.loads(capsys.readouterr().err)
    assert err["code"] == "knowledge_binding_required"
    assert calls == [{
        "include_control_plane_related_pr": False,
        "include_knowledge_preferences": False,
    }]


def test_coordination_readiness_skips_pr_map_and_knowledge_preferences(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[dict[str, Any]] = []

    def fake_load_config(
        path: Path | None = None,
        *,
        include_control_plane_related_pr: bool = True,
        include_knowledge_preferences: bool = True,
        project: str | None = None,
        strict_inrepo_config: bool = False,
    ) -> Any:
        calls.append({
            "include_control_plane_related_pr": include_control_plane_related_pr,
            "include_knowledge_preferences": include_knowledge_preferences,
        })
        return _stateless_config(knowledge_repo="")

    monkeypatch.setattr(cfg, "load_config", fake_load_config)

    rc = coordination_readiness_cli.dispatch([])

    assert rc == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["ready"] is False
    assert payload["code"] == "knowledge_binding_required"
    assert calls == [{
        "include_control_plane_related_pr": False,
        "include_knowledge_preferences": False,
    }]


def test_cmd_get_lease_origin_skips_worktree_inference_and_knowledge_prefs(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    load_calls: list[dict[str, Any]] = []

    def fake_load_config(
        path: Path | None = None,
        *,
        include_control_plane_related_pr: bool = True,
        include_knowledge_preferences: bool = True,
        project: str | None = None,
        strict_inrepo_config: bool = False,
    ) -> Any:
        load_calls.append({
            "include_control_plane_related_pr": include_control_plane_related_pr,
            "include_knowledge_preferences": include_knowledge_preferences,
        })
        return _stateless_config(knowledge_repo="")

    def fail_infer(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("get lease-origin must not run worktree inference")

    monkeypatch.setattr(cfg, "load_config", fake_load_config)
    monkeypatch.setattr(main_mod, "_infer_worktree_id_from_cwd", fail_infer)
    monkeypatch.setenv(lease_config.ORIGIN_ENV, "https://example.invalid/state.git")

    rc = context_cli.cmd_get(SimpleNamespace(key="lease-origin", session_id=None))  # type: ignore[arg-type]

    assert rc == 0
    assert capsys.readouterr().out.strip() == "https://example.invalid/state.git"
    assert load_calls == [{
        "include_control_plane_related_pr": False,
        "include_knowledge_preferences": False,
    }]


def test_identity_read_entry_get_lease_origin_reuses_cached_minimal_config(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    knowledge = tmp_path / "knowledge"
    knowledge.mkdir()
    uncached_calls: list[dict[str, Any]] = []

    def fake_uncached(
        path: Path | None = None,
        *,
        include_control_plane_related_pr: bool = True,
        include_knowledge_preferences: bool = True,
        project: str | None = None,
        strict_inrepo_config: bool = False,
    ) -> Any:
        uncached_calls.append({
            "include_control_plane_related_pr": include_control_plane_related_pr,
            "include_knowledge_preferences": include_knowledge_preferences,
        })
        return _stateless_config(knowledge_repo="knowledge")

    monkeypatch.setattr(cfg, "_load_config_uncached", fake_uncached)
    monkeypatch.setattr(cfg, "active_project", lambda: "stateless-harness")
    monkeypatch.setattr(
        identity_read_entry, "_resolve_project_lightweight", lambda _p: ("stateless-harness", None),
    )
    monkeypatch.delenv(lease_config.ORIGIN_ENV, raising=False)
    monkeypatch.setattr(
        "agent_worktrees.repos.resolve_path",
        lambda name: str(knowledge) if name == "knowledge" else None,
    )
    monkeypatch.setattr(
        "agent_worktrees.git_ops._remote_url",
        lambda remote, *, cwd: "https://example.invalid/knowledge.git" if remote == "origin" else None,
    )

    rc = identity_read_entry._run_get("lease-origin", "stateless-harness", None)

    assert rc == 0
    assert capsys.readouterr().out.strip() == "https://example.invalid/knowledge.git"
    assert uncached_calls == [{
        "include_control_plane_related_pr": False,
        "include_knowledge_preferences": False,
    }]
