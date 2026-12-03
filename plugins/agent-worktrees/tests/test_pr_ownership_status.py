"""Ordinary ownership navigation stays bounded, recorded and read-only."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest
from machine_transport import LocalExecutionContext

from agent_worktrees import allocation_link_discovery, config as cfg
from agent_worktrees import execution_spaces, output, pr_ops, pr_ownership_status as status
from agent_worktrees import pr_state_cli, pr_sweep, pr_sweep_cli, providers, session_projection
from agent_worktrees import record_reporting, tracking, worktree_identity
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
    monkeypatch.setattr(execution_spaces, "require_owner_identity",
                        lambda machine, _config: machine == "worker")
    monkeypatch.setattr(worktree_identity, "_infer_worktree_id", lambda value, _config: value)
    monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda value: value)

    def forbidden(*_args: object, **_kwargs: object) -> Any:
        pytest.fail("ordinary ownership status performed a census, mutation, provider or session-tree read")

    for module, name in [
        (allocation_link_discovery, "registered_projects"), (pr_sweep, "collect_local"),
        (pr_sweep, "provider_inventory"), (providers, "get_provider"),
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
    assert result["status"] == "ok"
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
    assert result["refresh_commands"] == [["pr-sweep", "example/widgets", "--json"]]
    assert {path: path.read_bytes() for path in before} == before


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
        assert "Explicit full observation: pr-sweep example/widgets --json" in out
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
