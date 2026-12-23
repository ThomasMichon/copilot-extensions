from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_worktrees import __main__ as cli
from agent_worktrees import project_state, repos, session_projection, sessions, tracking


@pytest.mark.parametrize(
    "evidence",
    ["direct", "missing", "stale", "ambiguous", "restored", "delegated", "unregistered"],
)
def test_session_binding_telemetry_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, monkeypatch_config: None,
    capfd: pytest.CaptureFixture[str], evidence: str,
) -> None:
    session_root = tmp_path / "session-state"
    session_dir = session_root / "session-a"
    session_dir.mkdir(parents=True)
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: session_root)

    record = tracking.WorktreeRecord(
        worktree_id="wt-a", branch="worktree/wt-a", worktree_path=str(tmp_path / "checkout"),
        repo="example", machine="test", platform="windows", started_at="2026-01-01T00:00:00",
        last_resumed_at="2026-01-01T00:00:00", resume_count=0, title=None, status="active",
        completed_at=None, sessions=[tracking.SessionEntry("session-a", "2026-01-01T00:00:00")],
        caller_worktree="parent-wt" if evidence == "delegated" else None,
    )
    project_tracking = tmp_path / ".example" / "worktrees"
    project_tracking.mkdir(parents=True)
    tracking.save_record(record, project_tracking / "wt-a.yaml")
    if evidence != "missing":
        assert session_projection.sync_bound(record, "session-a") == "written"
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

    registry = tmp_path / "repos.yaml"
    remote = "https://git.example.test/projects/example.git"
    if evidence != "unregistered":
        registry.write_text(f"repos:\n  example:\n    remote: {remote}\n", encoding="utf-8")
    monkeypatch.setattr(repos, "_repos_yaml_path", lambda: registry)
    monkeypatch.chdir(tmp_path)

    assert cli.main(["session-binding", "--session-id", "session-a", "--telemetry-origin"]) == 0
    result = json.loads(capfd.readouterr().out)
    assert result["schema"] == "agent-worktrees.telemetry-origin.v1"
    if evidence == "direct":
        assert result["state"] == "direct"
        assert result["origin"] == {
            "repository_id": project_state.canonical_repository_id("example", remote=remote),
            "worktree_id": "wt-a",
        }
    else:
        assert result["state"] == "unknown"
        assert result["origin"] is None
