"""Short-circuiting L2 acquire when preflight already rejected coordination.

Regression coverage for ThomasMichon/copilot-extensions#3342:
when a caller already has a rejected ``PreflightResult`` (for example, an
unbound stateless project), ``coordination.acquire()`` returns ``rejected``
directly without spawning ``agent-worktrees lease acquire``.
"""

from __future__ import annotations

from typing import Any

import pytest

from agent_codespaces import coordination

_REAL_ACQUIRE = coordination.acquire


@pytest.mark.parametrize("released_only", [False, True])
def test_acquire_short_circuits_rejected_preflight_without_subprocess(
    monkeypatch: pytest.MonkeyPatch,
    released_only: bool,
) -> None:
    def fail_run(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("acquire must not spawn agent-worktrees after rejected preflight")

    monkeypatch.setattr(coordination, "acquire", _REAL_ACQUIRE)
    monkeypatch.setattr(coordination, "_run", fail_run)
    rejected = coordination.PreflightResult(
        "rejected",
        code="knowledge_binding_required",
        detail="bind a knowledge repository first",
    )

    result = coordination.acquire(
        "cs-demo",
        "host/proj/wt-1",
        released_only=released_only,
        preflight_result=rejected,
    )

    assert result.status == "rejected"
    assert result.rejected is True
    assert "knowledge_binding_required" in result.detail
    assert "bind a knowledge repository first" in result.detail
