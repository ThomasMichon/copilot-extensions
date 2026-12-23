from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from agent_worktrees import __main__ as cli
from agent_worktrees import (
    app_footprint, project_state, registry_paths, repos, session_projection, sessions, tracking,
)


@pytest.mark.parametrize(
    "evidence",
    [
        "direct", "same_repo_anchor", "own_parent_session", "missing", "stale", "ambiguous",
        "restored", "delegated", "unregistered", "re_registered", "legacy", "legacy_owner",
        "legacy_parent", "missing_repo", "invalid_origin", "unknown_controller", "inaccessible",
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
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(tmp_path / "context.json"))
    monkeypatch.setattr(registry_paths, "registry_root", lambda legacy_root=None: tmp_path)
    monkeypatch.setattr(
        registry_paths, "installation_context",
        lambda: {"cellRoot": str(tmp_path / "cell"), "marketplaceId": "example-marketplace"},
    )
    project_tracking = project_state.ensure_project_state("example") / "worktrees"
    project_tracking.mkdir()

    path = project_tracking / "wt-a.yaml"
    data = {
        "worktree_id": "wt-a", "branch": "worktree/wt-a", "repo": "example",
        "worktree_path": str(tmp_path / "checkout"), "status": "active",
        "sessions": [{"session_id": "session-a", "started_at": "2026-01-01T00:00:00"}],
    }
    record = tracking.parse_record_data(data, path=path)
    if evidence != "missing":
        assert session_projection.sync_bound(record, "session-a") == "written"
    if evidence == "missing_repo":
        del data["repo"]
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
    elif evidence == "same_repo_anchor":
        data["owner_ref"] = "test/example/@anchor"
    elif evidence == "own_parent_session":
        data["parent_session"] = "session-a"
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
