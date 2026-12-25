"""Contract tests for the built-in source-grounded backlog-triager recipe."""

from __future__ import annotations

from agent_dispatch.registrar_recipes import GLOBAL_RECIPES
from agent_dispatch.worker_identities import load_worker_identity


def test_backlog_triager_identity_and_recipe_require_source_grounding() -> None:
    identity = load_worker_identity("backlog-triager")
    assert identity.name == "backlog-triager"
    assert "live repository state" in identity.rules
    assert "already-promoted" in identity.rules
    assert "scope creep" in identity.rules
    assert "fix-ready" in identity.rules
    assert "evidence gap" in identity.rules

    recipe = GLOBAL_RECIPES["backlog-triager"]
    task_contract = recipe["task_contract"]
    assert isinstance(task_contract, dict)
    prompt = task_contract["prompt"]
    done_criteria = task_contract["done_criteria"]
    assert isinstance(prompt, str)
    assert isinstance(done_criteria, str)
    assert "fix-ready brief" in prompt
    assert "already-promoted" in prompt
    assert "evidence gap" in prompt
    assert "fix-ready brief" in done_criteria
