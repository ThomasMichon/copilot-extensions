"""Direct-writer update authority enforcement for source-recovery requests."""

from __future__ import annotations

from pathlib import Path
import sys

import pytest

from update_driver import (
    RequestSpec,
    StateError,
    TrustedRunner,
    change_authority,
    core,
    status,
)


def _runner(area: Path) -> TrustedRunner:
    return TrustedRunner((sys.executable, "-c", "pass"), str(area))


@pytest.mark.parametrize("mode", ["unconfigured", "standalone", "project"])
def test_source_recovery_uses_direct_writer_authority(tmp_path: Path, mode: str) -> None:
    root = tmp_path / "state"
    if mode != "unconfigured":
        change_authority(
            mode, project="example" if mode == "project" else "", root=root,
            timeout=1, verify_capabilities=lambda _deadline: True,
        )
    spec = RequestSpec("source-recovery", ("install", "a" * 40, "b" * 40))

    def execute(transaction: core.Transaction) -> int:
        assert transaction.request.spec.authority == ("standalone" if mode == "standalone" else "")
        return 0

    if mode == "project":
        with pytest.raises(
            StateError, match="direct installation is disabled by project update authority",
        ) as refusal:
            core.run_explicit(
                spec, runner=_runner(tmp_path), root=root,
                executor=lambda _transaction: pytest.fail("project authority allowed a direct write"),
            )
        assert not hasattr(refusal.value, "request_id")
        assert status(root=root) == ()
    else:
        result = core.run_explicit(spec, runner=_runner(tmp_path), root=root, executor=execute)
        assert result.state == "completed" and result.exit_code == 0
    with core._database(root) as db:
        assert not core._has_fence(db, root)
