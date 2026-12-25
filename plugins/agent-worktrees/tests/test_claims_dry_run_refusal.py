"""``--dry-run`` is honored only by ``claims settle --reclaim``; elsewhere it is refused."""

from __future__ import annotations

import json

import pytest

from agent_worktrees import __main__ as m
from agent_worktrees import claims_cli


@pytest.mark.parametrize("argv", [
    ("release", "some-ref"),
    ("settle", "cache"),
    ("sweep",),
    ("cleanup",),
])
def test_dry_run_is_refused_before_any_operation_runs(
    argv: tuple[str, ...], capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    def mutated(*_args: object, **_kwargs: object) -> int:
        raise AssertionError("a claims operation ran despite an unsupported --dry-run")

    for name in ("_claims_release", "_claims_settle", "_claims_sweep", "_claims_cleanup"):
        if hasattr(claims_cli, name):
            monkeypatch.setattr(claims_cli, name, mutated)
    args = m.build_parser().parse_args(["claims", *argv, "--dry-run", "--json"])
    assert m.cmd_claims(args) == 2
    error = json.loads(capfd.readouterr().out)["error"]
    assert f"claims {argv[0]}: --dry-run is supported only by" in error
