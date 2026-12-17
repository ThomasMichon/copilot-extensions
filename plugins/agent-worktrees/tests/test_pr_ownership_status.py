"""Ordinary ownership navigation stays bounded, recorded and read-only."""

from __future__ import annotations

import argparse
from dataclasses import replace
import json
from pathlib import Path
from typing import Any

import pytest
from machine_transport import LocalExecutionContext

from agent_worktrees import allocation_link_discovery, config as cfg
from agent_worktrees import execution_spaces, git_ops, output, pr_ops, pr_ownership_status as status
from agent_worktrees import pr_state_cli, pr_sweep, pr_sweep_cli, providers, session_projection
from agent_worktrees import record_reporting, repos, tracking, worktree_identity
from agent_worktrees.providers.github import GitHubProvider
from agent_worktrees.providers.gitea import GiteaProvider
from agent_worktrees.pr_ownership import OwnershipSnapshot


def _record(project: str, identity: str, *sessions: tracking.SessionEntry) -> tracking.WorktreeRecord:
    return tracking.WorktreeRecord(
        worktree_id=identity, repo=project, machine="worker", platform="linux",
        branch=f"worktree/{identity}", worktree_path=f"/example/{identity}",
        started_at="", last_resumed_at="", resume_count=0, title=None,
        status="active", completed_at=None, sessions=list(sessions),
    )


@pytest.fixture
def selected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> tuple[cfg.Config, Path, Path]:
    config = cfg.Config(
        srcroot=str(tmp_path), machine="worker", platform="linux", repo_name="source",
        repos={"source": cfg.RepoConfig(
            anchor=str(tmp_path), worktree_root=str(tmp_path / "checkouts"),
            pr=cfg.PRConfig(provider="github", api_base="https://github.com"),
        )},
    )
    source_path = tmp_path / "source" / "worktrees" / "source-wt.yaml"
    parent_path = tmp_path / "control" / "worktrees" / "parent.yaml"
    source_path.parent.mkdir(parents=True)
    parent_path.parent.mkdir(parents=True)
    reporter = LocalExecutionContext("worker", "worker", "linux", "worker", None)
    monkeypatch.setattr(record_reporting, "local_context", lambda *_args: reporter)
    parent = _record(
        "control", "parent",
        tracking.SessionEntry("old", "", state="handed-off", successor="current"),
        tracking.SessionEntry("current", ""),
    )
    source = _record("source", "source-wt")
    source.parent_session = "origin"
    source.owner_ref = "worker/control/claim-recipient#holder"
    source.controllers = [
        tracking.ControllerRelation(
            kind="worktree", source="explicit", relation_revision=1, created_at="",
            controller_ref="worker/control/parent#old",
        ),
    ]
    source.prs = [
        tracking.PRRecord(state="open", provider="github", repo="example/widgets", number=7,
                          url="https://github.com/example/widgets/pull/7"),
        tracking.PRRecord(state="open", provider="gitea", repo="example/widgets", number=7,
                          url="https://forge.example/example/widgets/pulls/7"),
        tracking.PRRecord(state="merged", provider="github", repo="example/widgets", number=6,
                          url="https://github.com/example/widgets/pull/6"),
        tracking.PRRecord(state="creating", branch="pr/pending"),
    ]
    tracking.save_record(parent, parent_path)
    tracking.save_record(source, source_path)
    monkeypatch.setattr(cfg, "tracking_dir", lambda: source_path.parent)
    monkeypatch.setattr(cfg, "project_dir", lambda project: tmp_path / project)
    monkeypatch.setattr(cfg, "load_config", lambda _path=None: config)
    monkeypatch.setattr(repos, "list_repos", lambda **_kwargs: [
        repos.RepoEntry(name="source", remote="https://github.com/example/widgets"),
    ])
    monkeypatch.setattr(execution_spaces, "require_owner_identity",
                        lambda machine, _config: machine == "worker")
    monkeypatch.setattr(worktree_identity, "_infer_worktree_id", lambda value, _config: value)
    monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda value: value)

    def forbidden(*_args: object, **_kwargs: object) -> Any:
        pytest.fail("ordinary ownership status performed a census, mutation, provider or session-tree read")

    for module, name in [
        (allocation_link_discovery, "registered_projects"), (pr_sweep, "collect_local"),
        (pr_sweep, "provider_inventory"), (providers, "resolve_token"),
        (providers, "account_token_for_slug"), (providers, "actor_viewer_permission"),
        (GitHubProvider, "list_open_pull_records"),
        (GiteaProvider, "list_open_pull_records"), (GiteaProvider, "_curl"),
        (git_ops, "git"),
        (cfg, "load_project_config"),
        (session_projection, "read"), (session_projection, "is_restored"),
        (execution_spaces, "resolve_owner_record_path"),
        (execution_spaces, "require_record_mutation"),
    ]:
        monkeypatch.setattr(module, name, forbidden)
    return config, source_path, parent_path


def test_selected_controller_and_all_prs_reuse_one_snapshot(
    selected: tuple[cfg.Config, Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, source_path, parent_path = selected
    before = {path: path.read_bytes() for path in (source_path, parent_path)}
    original_load = tracking.load_record
    reads: list[Path] = []

    def load(path: Path) -> tracking.WorktreeRecord:
        reads.append(path)
        return original_load(path)

    monkeypatch.setattr(tracking, "load_record", load)
    original_observe = OwnershipSnapshot.observe

    def observe(self: OwnershipSnapshot, record: tracking.WorktreeRecord) -> dict[str, object]:
        def late_read(*_args: object, **_kwargs: object) -> Any:
            pytest.fail("projection reopened a record")
        monkeypatch.setattr(tracking, "load_record", late_read)
        return original_observe(self, record)

    monkeypatch.setattr(OwnershipSnapshot, "observe", observe)
    result = status.read_status("source-wt", config)
    assert result["status"] == "partial"
    assert reads == [source_path, parent_path]
    assert result["source"]["project"] == "source"
    binding = result["binding"]
    assert binding["bound_session_id"] is None
    assert binding["origin_session_id"] == "origin"
    assert binding["claim_owner_ref"] == "worker/control/claim-recipient#holder"
    assert binding["controllers"][0]["terminal_session_id"] == "current"
    assert binding["controllers"][0]["binding_status"] == "current"
    assert binding["liveness"] == "not-observed"
    assert {row["authority"] for row in result["open_prs"]} == {"github.com", "forge.example"}
    assert [row["state"] for row in result["other_prs"]] == ["merged", "creating"]
    assert result["refresh_commands"] == [["--project", "source", "pr-sweep", "example/widgets", "--json"]]
    routes = {route["authority"]: route for route in result["refresh_routes"] if route["authority"]}
    assert routes["github.com"]["status"] == "configured"
    assert routes["forge.example"]["status"] == "unavailable"
    assert routes["forge.example"]["configured_authority"] == "github.com"
    assert routes["forge.example"]["command"] is None
    assert {path: path.read_bytes() for path in before} == before


@pytest.mark.parametrize("provider", ["github", "gitea"])
def test_refresh_routes_share_registry_and_keep_authorities_distinct(
    selected: tuple[cfg.Config, Path, Path], monkeypatch: pytest.MonkeyPatch,
    provider: str,
) -> None:
    config, source_path, _parent_path = selected
    config = replace(config, repos={"source": replace(
        config.default_repo, pr=cfg.PRConfig(provider=provider, api_base="https://forge.example"),
    )})
    source = tracking.load_record(source_path)
    source.prs[1].provider = provider
    tracking.save_record(source, source_path)
    registry_reads: list[bool] = []

    def entries(*, strict: bool = False) -> list[repos.RepoEntry]:
        registry_reads.append(strict)
        return [repos.RepoEntry(name="source", remote="https://forge.example/example/widgets")]

    monkeypatch.setattr(repos, "list_repos", entries)
    result = status.read_status("source-wt", config)
    routes = {route["authority"]: route for route in result["refresh_routes"] if route["authority"]}
    assert routes["forge.example"]["status"] == "configured"
    assert routes["forge.example"]["command"] == [
        "--project", "source", "pr-sweep", "example/widgets", "--json",
    ]
    assert routes["github.com"]["status"] == "unavailable"
    assert routes["github.com"]["command"] is None
    assert registry_reads == [True]
    assert len(result["open_prs"]) == 2


def test_gitea_path_prefixed_refresh_route_and_unsupported_provider_error(
    selected: tuple[cfg.Config, Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, source_path, _parent_path = selected
    gitea_config = replace(config, repos={"source": replace(
        config.default_repo,
        pr=cfg.PRConfig(provider="gitea", api_base="https://forge.example/gitea"),
    )})
    source = tracking.load_record(source_path)
    source.prs = [tracking.PRRecord(
        state="open", provider="gitea", repo="example/widgets", number=9,
        url="https://forge.example/gitea/example/widgets/pulls/9",
    )]
    source_path.unlink()
    tracking.save_record(source, source_path)
    monkeypatch.setattr(repos, "list_repos", lambda **_kwargs: [
        repos.RepoEntry(name="source", remote="https://forge.example/gitea/example/widgets.git"),
    ])
    result = status.read_status("source-wt", gitea_config)
    assert result["refresh_routes"][0]["status"] == "configured"
    assert result["refresh_routes"][0]["authority"] == "forge.example/gitea"
    assert result["refresh_commands"] == [
        ["--project", "source", "pr-sweep", "example/widgets", "--json"],
    ]

    # Azure DevOps still does not implement repository PR inventories.
    ado_config = replace(config, repos={"source": replace(
        config.default_repo,
        pr=cfg.PRConfig(provider="azure-devops", api_base="https://dev.azure.com/org"),
    )})
    source.prs = [tracking.PRRecord(
        state="open", provider="azure-devops", repo="project/widgets", number=4,
        url="https://dev.azure.com/org/project/_git/widgets/pullrequest/4",
    )]
    source_path.unlink()
    tracking.save_record(source, source_path)
    monkeypatch.setattr(repos, "list_repos", lambda **_kwargs: [
        repos.RepoEntry(name="source", remote="https://dev.azure.com/org/project/_git/widgets"),
    ])
    ado_result = status.read_status("source-wt", ado_config)
    assert ado_result["refresh_routes"][0]["status"] == "unavailable"
    assert "does not support repository PR inventories" in ado_result["refresh_routes"][0]["error"]


def test_mixed_case_registration_preserves_executable_target_spelling(
    selected: tuple[cfg.Config, Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, source_path, _parent_path = selected
    source = tracking.load_record(source_path)
    source.prs = [source.prs[0]]
    source.prs[0].repo = "Example/Widgets"
    source.prs[0].url = "https://github.com/Example/Widgets/pull/7"
    source_path.unlink()
    tracking.save_record(source, source_path)
    monkeypatch.setattr(repos, "list_repos", lambda **_kwargs: [
        repos.RepoEntry(name="source", remote="https://github.com/Example/Widgets.git"),
    ])
    result = status.read_status("source-wt", config)
    assert result["status"] == "ok"
    assert result["refresh_routes"][0]["repo"] == "example/widgets"
    assert result["refresh_commands"] == [["--project", "source", "pr-sweep", "Example/Widgets", "--json"]]


@pytest.mark.parametrize("explicit_target", [False, True])
def test_explicit_config_never_advertises_default_forge_route(
    selected: tuple[cfg.Config, Path, Path], monkeypatch: pytest.MonkeyPatch,
    explicit_target: bool,
) -> None:
    config, source_path, _parent_path = selected
    override = replace(config.default_repo, pr=cfg.PRConfig(
        provider="github", api_base="https://forge.example", repository="Example/Widgets",
    ))
    selected_config = replace(
        config, repos={"source": override},
        explicit_pr_target=override if explicit_target else None,
    )
    loaded: list[Path | None] = []

    def load(path: Path | None = None) -> cfg.Config:
        loaded.append(path)
        return selected_config if path else config

    monkeypatch.setattr(cfg, "load_config", load)
    source = tracking.load_record(source_path)
    source.prs = [tracking.PRRecord(
        state="open", provider="github", repo="Example/Widgets", number=7,
        url="https://forge.example/Example/Widgets/pull/7",
    )]
    source_path.unlink()
    tracking.save_record(source, source_path)
    args = argparse.Namespace(
        worktree_id="source-wt", config="override.yaml", json=True, no_live=True,
    )
    with output.capture_json_output() as captured:
        assert pr_state_cli.cmd_pr_status(args) == 0
    ownership = json.loads(captured.getvalue())["ownership"]
    assert loaded == [Path("override.yaml")]
    assert ownership["status"] == "partial"
    assert ownership["refresh_commands"] == []
    assert ownership["refresh_routes"][0]["authority"] == "forge.example"
    assert "explicitly selected PR configuration" in ownership["refresh_routes"][0]["error"]
    if explicit_target:
        direct = status.read_status("source-wt", selected_config)
        assert direct["refresh_commands"] == []
        assert "explicitly selected PR configuration" in direct["refresh_routes"][0]["error"]


def test_foreign_and_case_ambiguous_routes_do_not_load_configs(
    selected: tuple[cfg.Config, Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, source_path, _parent_path = selected
    source = tracking.load_record(source_path)
    source.prs = [source.prs[0], *[
        tracking.PRRecord(state="open", provider="github", repo=f"Example/Foreign{number}",
                          number=7, url=f"https://github.com/Example/Foreign{number}/pull/7")
        for number in range(3)
    ]]
    source_path.unlink()
    tracking.save_record(source, source_path)
    monkeypatch.setattr(repos, "list_repos", lambda **_kwargs: [
        repos.RepoEntry(name="source", remote="https://github.com/Example/Widgets"),
        repos.RepoEntry(name="duplicate", remote="https://github.com/example/widgets"),
        *[repos.RepoEntry(name=f"foreign{number}", remote=f"https://github.com/Example/Foreign{number}")
          for number in range(3)],
    ])
    result = status.read_status("source-wt", config)
    assert result["refresh_commands"] == []
    assert len(result["open_prs"]) == 4
    routes = {route["repo"]: route for route in result["refresh_routes"]}
    assert routes["example/widgets"]["error"] == "Ambiguous registered PR repository"
    assert all("Foreign project qualification is deferred" in routes[f"example/foreign{number}"]["error"]
               for number in range(3))


def test_refresh_rejects_conflicting_provider_type(
    selected: tuple[cfg.Config, Path, Path],
) -> None:
    config, _source_path, _parent_path = selected
    config = replace(config, repos={"source": replace(
        config.default_repo, pr=cfg.PRConfig(provider="github", api_base="https://forge.example"),
    )})
    result = status.read_status("source-wt", config)
    assert result["refresh_commands"] == []
    route = next(route for route in result["refresh_routes"] if route["authority"] == "forge.example")
    assert route["error"] == "Configured provider type does not match this association"


def test_unavailable_registry_does_not_advertise_unverified_refresh(
    selected: tuple[cfg.Config, Path, Path], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def unreadable(**_kwargs: object) -> list[repos.RepoEntry]:
        raise OSError("registry unreadable")

    monkeypatch.setattr(repos, "list_repos", unreadable)
    result = status.read_status("source-wt", selected[0])
    assert result["refresh_commands"] == []
    assert result["status"] == "partial" and len(result["open_prs"]) == 2
    assert all(route["status"] == "unavailable" for route in result["refresh_routes"])
    status.emit_status(result)
    rendered = capsys.readouterr().out
    assert "Refresh unavailable for github.com/example/widgets: Repository registry unavailable" in rendered
    assert "Refresh unavailable for forge.example/example/widgets: Repository registry unavailable" in rendered
    assert "Explicit full observation:" not in rendered


@pytest.mark.parametrize("kind", ["foreign", "session-only", "missing", "missing-session"])
def test_partial_or_stale_evidence_never_becomes_live_owner(
    selected: tuple[cfg.Config, Path, Path], kind: str,
) -> None:
    config, source_path, _parent_path = selected
    source = tracking.load_record(source_path)
    relation = source.controllers[0]
    source.controllers = [relation]
    if kind == "foreign":
        relation.controller_ref = "other/control/parent#old"
    elif kind == "session-only":
        relation.controller_ref = None
        relation.controller_session_id = "current"
    elif kind == "missing":
        relation.controller_ref = "worker/control/missing#old"
    else:
        relation.controller_ref = "worker/control/parent#absent"
    tracking.save_record(source, source_path)
    result = status.read_status("source-wt", config)
    assert result["status"] == "partial"
    assert result["binding"]["controllers"][0]["binding_status"] == "unavailable"
    assert result["liveness"] == "not-observed"
    assert len(result["open_prs"]) == 2


def test_missing_record_is_unknown_not_empty(selected: tuple[cfg.Config, Path, Path]) -> None:
    result = status.read_status("missing", selected[0])
    assert result["status"] == "unavailable"
    assert result["open_prs"] is None and result["binding"] is None
    assert result["errors"]


def test_stale_controller_is_not_promoted_to_current(
    selected: tuple[cfg.Config, Path, Path],
) -> None:
    config, _source_path, parent_path = selected
    parent = tracking.load_record(parent_path)
    assert parent.sessions is not None
    parent.sessions.append(tracking.SessionEntry("newer-head", ""))
    tracking.save_record(parent, parent_path)
    finding = status.read_status("source-wt", config)["binding"]["controllers"][0]
    assert finding["terminal_session_id"] == "current"
    assert finding["bound_session_id"] == "newer-head"
    assert finding["binding_status"] == "stale"


@pytest.mark.parametrize("as_json", [True, False])
def test_ordinary_offline_cli_keeps_active_fields_and_exposes_all_open_prs(
    selected: tuple[cfg.Config, Path, Path], capsys: pytest.CaptureFixture[str],
    as_json: bool,
) -> None:
    args = argparse.Namespace(
        worktree_id="source-wt", config=None, json=as_json, no_live=True, all=False,
        threads=False, resolve_threads=False,
    )
    with output.capture_json_output() as captured:
        assert pr_state_cli.cmd_pr_status(args) == 0
    out = capsys.readouterr().out
    if as_json:
        result = json.loads(captured.getvalue())
        assert result["has_pr"] is True
        assert "prs" not in result
        assert result["branch"] == "pr/pending"
        assert len(result["ownership"]["open_prs"]) == 2
        assert result["ownership"]["binding"]["controllers"][0]["terminal_session_id"] == "current"
    else:
        assert "Recorded open PRs (2)" in out
        assert "Controller: worker/control/parent#old [current; resolved]" in out
        assert "Explicit full observation: --project source pr-sweep example/widgets --json" in out
        assert "Unpublished/unknown-state associations: 1" in out


def test_status_is_captured_after_existing_reconciliation(
    selected: tuple[cfg.Config, Path, Path], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _config, source_path, _parent_path = selected

    def reconcile(_worktree_id: str, **_kwargs: object) -> dict[str, Any]:
        record = tracking.load_record(source_path)
        record.prs[0].state = "merged"
        tracking.save_record(record, source_path)
        return {"has_pr": True, "state": "merged", "number": 7}

    monkeypatch.setattr(pr_ops, "pr_status", reconcile)
    args = argparse.Namespace(worktree_id="source-wt", config=None, json=True, no_live=True)
    with output.capture_json_output() as captured:
        assert pr_state_cli.cmd_pr_status(args) == 0
    result = json.loads(captured.getvalue())
    assert result["state"] == "merged"
    assert len(result["ownership"]["open_prs"]) == 1


@pytest.mark.parametrize("as_json", [True, False])
@pytest.mark.parametrize("failure", ["error", "live_error"])
def test_observation_failure_preserves_recorded_ownership(
    selected: tuple[cfg.Config, Path, Path], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], as_json: bool, failure: str,
) -> None:
    monkeypatch.setattr(pr_ops, "pr_status", lambda *_args, **_kwargs: {
        "has_pr": True, failure: "provider unavailable",
    })
    args = argparse.Namespace(
        worktree_id="source-wt", config=None, json=as_json, no_live=True,
        all=False, threads=False, resolve_threads=False,
    )
    with output.capture_json_output() as captured:
        assert pr_state_cli.cmd_pr_status(args) == 1
    rendered = capsys.readouterr()
    if as_json:
        result = json.loads(captured.getvalue())
        assert result[failure] == "provider unavailable"
        assert len(result["ownership"]["open_prs"]) == 2
    else:
        assert "provider unavailable" in rendered.out
        assert "Recorded open PRs (2)" in rendered.out
        assert "Controller: worker/control/parent#old [current; resolved]" in rendered.out
        assert "Refresh unavailable for forge.example/example/widgets:" in rendered.out


def test_shared_human_evidence_preserves_opaque_legacy_and_control_boundaries(
    selected: tuple[cfg.Config, Path, Path], capsys: pytest.CaptureFixture[str],
) -> None:
    result = status.read_status("source-wt", selected[0])
    binding = result["binding"]
    binding["origin_session_id"] = "origin\x1b[2J\rspoof\u202e"
    binding["controller_metadata_opaque"] = True
    status.emit_binding(binding)
    status.emit_binding(None)
    status.emit_binding({"version": 99})
    status.emit_binding({
        "version": 1, "liveness": "not-observed", "head_revision": 0,
        "controller_metadata_opaque": False, "controllers": [],
    })
    rendered = capsys.readouterr().out
    assert "origin\\x1b[2J\\rspoof\\u202e" in rendered
    assert "\x1b" not in rendered and "\r" not in rendered and "\u202e" not in rendered
    assert "metadata: incomplete" in rendered and "not reported" in rendered
    assert "unsupported or invalid" in rendered
    assert "Recorded head: (none recorded) [unknown]" in rendered
    assert json.loads(json.dumps(binding))["origin_session_id"] == "origin\x1b[2J\rspoof\u202e"
    inventory = pr_sweep.join_inventory("example/widgets", {
        "complete": True, "status": "ok", "authority": "github.com", "checked_utc": "",
        "prs": [{"number": 7, "url": "https://github.com/example/widgets/pull/7",
                 "head_sha": "", "title": "", "author": "",
                 "created_at": "2026-01-01T00:00:00Z"}],
    }, [{
        "cell": "worker/linux", "status": "ok", "checked_utc": "",
        "observation": {"errors": [], "claims": [{
            "project": "source", "worktree_id": "source-wt", "path": ["source-wt"],
            "repo": "example/widgets", "authority": "github.com", "number": 7,
            "url": "https://github.com/example/widgets/pull/7", "checked_utc": "",
            "evidence": "tracked-candidate", "ownership": binding,
        }]},
    }])
    pr_sweep_cli.emit_human(inventory)
    assert "Controller: worker/control/parent#old [current; resolved]" in capsys.readouterr().out
