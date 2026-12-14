"""Focused tests for the global:pr-reviewer registrar core (pr_reviewer_loops)."""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_dispatch.producers import emitter as emitter_mod
from agent_dispatch.producers import emitter_relevance
from agent_dispatch.producers import evaluator as evaluator_mod
from agent_dispatch.registrar import RegistrarError
from agent_dispatch.registrar_recipes import resolve_extends
from agent_dispatch.reviewer_loops import expand_reviewer_loop


def _sample_declaration(**overrides: object) -> dict:
    doc: dict = {
        "name": "repo-charter-review",
        "extends": "global:pr-reviewer",
        "repo": "forge.example/owner/project",
        "task_label": "repo-charter-review",
        "pr_service": {
            "target": "project",
            "reviewer": "bot-reviewer",
            "provider": "gitea",
            "endpoint": "https://forge.example",
            "expected_repo": "owner/project",
            "account": "bot-reviewer",
            "max_age_seconds": 1800,
            "interval_seconds": 30,
            "steer_retained": True,
        },
        "pool": {
            "name": "repo-charter-reviewers",
            "concurrency": 2,
            "body": {
                "agent": "custom-dispatch-reviewer",
                "charter": "custom-plugin:custom-dispatch-reviewer",
            },
        },
        "filters": {"permit": {"machine": ["worker-host"]}},
        "owner": "owner",
        "description": "Charter-backed PR reviewer subscribed to agent-pull-requests.",
    }
    doc.update(overrides)
    return doc


def test_global_pr_reviewer_expands_into_valid_emitter_evaluator_and_charter_pool(
    tmp_path: Path,
) -> None:
    resolved = resolve_extends(_sample_declaration(), base_dir=tmp_path)
    expanded = expand_reviewer_loop(resolved)
    assert len(expanded) == 3

    by_kind = {decl.kind: decl for decl in expanded}
    assert set(by_kind) == {"emitter", "evaluator", "supervised-lane"}

    # 1. Emitter spec validates cleanly under producers.emitter and emitter_relevance.
    em_spec = by_kind["emitter"].spec
    emitter_mod.validate_spec(em_spec)
    emitter_relevance.validate_config(em_spec)
    assert em_spec["command"][:3] == ["agent-pull-requests", "master", "emit-reviewer"]
    assert "--target" in em_spec["command"] and "project" in em_spec["command"]
    assert "--reviewer" in em_spec["command"] and "bot-reviewer" in em_spec["command"]
    assert "--provider" in em_spec["command"] and "gitea" in em_spec["command"]
    assert "--dispatch-repo" in em_spec["command"] and "forge.example/owner/project" in em_spec["command"]
    assert "--steer-retained" in em_spec["command"]
    assert "--check-retained" in em_spec["relevance"]["command"]
    assert "{change_ref}" in em_spec["side_load"]["command"]
    assert em_spec["require_verification"] is True

    # 2. Evaluator spec loads as a real trusted ScriptEvaluator.
    ev_spec = by_kind["evaluator"].spec
    ev_ref = ev_spec["evaluator_ref"]
    assert ev_ref == em_spec["evaluator_ref"]
    loaded_eval = evaluator_mod.load_evaluator(ev_spec["evaluator_spec"], evaluator_ref=ev_ref)
    assert isinstance(loaded_eval, evaluator_mod.ScriptEvaluator)
    assert list(loaded_eval.argv[:3]) == ["agent-pull-requests", "master", "evaluate-reviewer"]

    # 3. Pool preserves repo's custom charter overlay and headless reviewer labels.
    pool = by_kind["supervised-lane"]
    assert pool.name == "repo-charter-reviewers"
    assert pool.concurrency == 2
    assert pool.body.type == "headless"
    assert pool.body.agent == "custom-dispatch-reviewer"
    assert pool.body.charter == "custom-plugin:custom-dispatch-reviewer"
    assert "repo-charter-review" in pool.body.disposable_cli_labels
    assert "repo-charter-review" in pool.body.idle_nudge_exempt_labels
    assert "repo-charter-review" in pool.body.steering_disallowed_labels


def test_pr_service_explicit_dispatch_command_and_no_steer(tmp_path: Path) -> None:
    doc = _sample_declaration()
    doc["pr_service"]["steer_retained"] = False
    resolved = resolve_extends(doc, base_dir=tmp_path)
    em_spec = {d.kind: d for d in expand_reviewer_loop(resolved)}["emitter"].spec
    assert "--steer-retained" not in em_spec["command"]
    assert "--dispatch-command" not in em_spec["command"]

    doc2 = _sample_declaration()
    doc2["pr_service"]["dispatch_command"] = "/usr/local/bin/agent-dispatch"
    resolved2 = resolve_extends(doc2, base_dir=tmp_path)
    em_spec2 = {d.kind: d for d in expand_reviewer_loop(resolved2)}["emitter"].spec
    assert "--dispatch-command" in em_spec2["command"]
    assert "/usr/local/bin/agent-dispatch" in em_spec2["command"]
    assert "--steer-retained" not in em_spec2["command"]


@pytest.mark.parametrize(
    ("mutate", "match"),
    [
        (lambda d: d["pr_service"].update({"bogus": 1}), "unknown key"),
        (lambda d: d["pr_service"].update({"provider": "svn"}), "expected 'github' or 'gitea'"),
        (lambda d: d["pr_service"].update({"endpoint": "http://insecure.example"}), "https://"),
        (lambda d: d["pr_service"].pop("target"), "pr_service.target"),
        (lambda d: d.update({"emitter": {"command": ["/bin/true"]}}), "cannot combine pr_service"),
    ],
)
def test_pr_service_validation_rejects_malformed_declarations(
    tmp_path: Path, mutate: object, match: str,
) -> None:
    doc = _sample_declaration()
    assert callable(mutate)
    mutate(doc)
    resolved = resolve_extends(doc, base_dir=tmp_path)
    with pytest.raises(RegistrarError, match=match):
        expand_reviewer_loop(resolved)
