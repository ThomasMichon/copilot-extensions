from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from agent_worktrees import __main__ as cli
from agent_worktrees import (
    app_footprint, config, config_authority, execution_spaces, project_state, registry_paths,
    repos, session_projection, sessions, tracking, tracking_controller_relations,
)


@pytest.mark.parametrize(
    "evidence",
    [
        "direct", "same_repo_anchor", "remote_anchor", "invalid_machine", "own_parent_session",
        "missing", "stale", "ambiguous", "rebuilt", "restored", "delegated", "unregistered",
        "re_registered", "legacy", "legacy_owner", "legacy_parent", "missing_repo",
        "missing_branch", "invalid_origin", "unknown_controller", "inaccessible",
        "invalid_session_state", "duplicate_session",
    ],
)
def test_session_binding_telemetry_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, monkeypatch_config: None,
    capfd: pytest.CaptureFixture[str], evidence: str,
) -> None:
    session_root = tmp_path / "session-state"
    session_dir = session_root / "session-a"
    session_dir.mkdir(parents=True)
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: session_root)

    registry = tmp_path / "repos.yaml"
    remote = "https://git.example.test/projects/example.git"
    registry.write_text(f"repos:\n  example:\n    remote: {remote}\n", encoding="utf-8")
    monkeypatch.setattr(repos, "_repos_yaml_path", lambda: registry)
    monkeypatch.setattr(app_footprint, "current", lambda: None)
    base_config = config.load_project_config("example")
    monkeypatch.setattr(execution_spaces, "_hostname", lambda: "reported-host")
    monkeypatch.setattr(execution_spaces, "registry_for_config", lambda config: {})
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(tmp_path / "context.json"))
    monkeypatch.setattr(registry_paths, "registry_root", lambda legacy_root=None: tmp_path)
    monkeypatch.setattr(
        registry_paths, "installation_context",
        lambda: {"cellRoot": str(tmp_path / "cell"), "marketplaceId": "example-marketplace"},
    )
    project_tracking = project_state.ensure_project_state("example") / "worktrees"
    project_tracking.mkdir()

    def authority_config(name: str, *, path: Path) -> config.Config:
        assert name == "example" and path == project_tracking.parent / "config.yaml"
        binding = " " if evidence == "invalid_machine" else "configured"
        return replace(base_config, configured_machine=binding)

    monkeypatch.setattr(config_authority, "load_project_authority_config", authority_config)

    path = project_tracking / "wt-a.yaml"
    session = {"session_id": "session-a", "started_at": "2026-01-01T00:00:00"}
    data: dict[str, object] = {
        "worktree_id": "wt-a", "branch": "worktree/wt-a", "repo": "example",
        "worktree_path": str(tmp_path / "checkout"), "status": "active",
        "sessions": [session],
    }
    record = tracking.parse_record_data(data, path=path)
    if evidence != "missing":
        assert session_projection.sync_bound(
            record, "session-a", initial_registration=evidence != "rebuilt",
        ) == "written"
    if evidence == "missing_repo":
        del data["repo"]
    elif evidence == "missing_branch":
        del data["branch"]
    elif evidence == "invalid_origin":
        data["origin"] = "unrecognized"
    elif evidence == "unknown_controller":
        data["controllers"] = [{"kind": "unrecognized"}]
    elif evidence == "legacy_owner":
        data["owner_ref"] = "test/other/parent-wt"
    elif evidence == "legacy_parent":
        data["parent_session"] = "another-session"
    elif evidence == "delegated":
        data["caller_worktree"] = "parent-wt"
    elif evidence in {"same_repo_anchor", "remote_anchor", "invalid_machine"}:
        machine = "reported-host" if evidence == "remote_anchor" else "configured"
        owner_ref = f"{machine}/example/@anchor"
        data["owner_ref"] = owner_ref
        relations, revision = tracking_controller_relations._derive_initial_controller_relations(
            machine=machine, project="example", owner_ref=owner_ref, caller_worktree=None,
            parent_session=None, created_at="2026-01-01T00:00:00",
        )
        data["controllers"] = [
            tracking_controller_relations.controller_relation_to_dict(relation)
            for relation in relations
        ]
        data["controller_revision"] = revision
    elif evidence == "own_parent_session":
        data["parent_session"] = "session-a"
    elif evidence == "invalid_session_state":
        session["state"] = "unrecognized"
    elif evidence == "duplicate_session":
        data["sessions"] = [session, session]
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    if evidence in {"stale", "ambiguous"}:
        sidecar = session_dir / session_projection.SIDECAR_NAME
        projection = json.loads(sidecar.read_text(encoding="utf-8"))
        if evidence == "stale":
            projection["relations"][0]["is_head"] = False
        else:
            projection["relations"].append({**projection["relations"][0], "project": "other"})
        sidecar.write_text(json.dumps(projection), encoding="utf-8")
    if evidence == "restored":
        (session_dir / "rescued-origin.json").write_text("{}", encoding="utf-8")

    if evidence == "unregistered":
        registry.unlink()
    elif evidence == "re_registered":
        registry.write_text(
            "repos:\n  example:\n    remote: https://git.example.test/other.git\n",
            encoding="utf-8",
        )
        project_state.ensure_project_state("example")
    elif evidence == "legacy":
        monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT")
    elif evidence == "inaccessible":
        def inaccessible() -> Path:
            raise PermissionError("session-state not readable")

        monkeypatch.setattr(sessions, "_session_state_dir", inaccessible)
    monkeypatch.chdir(tmp_path)

    assert cli.main(["session-binding", "--session-id", "session-a", "--telemetry-origin"]) == 0
    result = json.loads(capfd.readouterr().out)
    assert result["schema"] == "agent-worktrees.telemetry-origin.v1"
    if evidence in {"direct", "same_repo_anchor", "own_parent_session"}:
        assert result["state"] == "direct"
        assert result["origin"] == {
            "repository_id": project_state.canonical_repository_id("example", remote=remote),
            "worktree_id": "wt-a",
        }
    else:
        assert result["state"] == "unknown"
        assert result["origin"] is None
