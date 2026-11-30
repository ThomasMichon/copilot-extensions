import os
from pathlib import Path

import pytest
from single_instance_lease import AlreadyRunningError, SingleInstance

from agent_pull_requests.watch_custody import require_absent_writer


def test_native_writer_absence_is_not_inferred_from_missing_route(tmp_path: Path) -> None:
    lease = SingleInstance(tmp_path, service="agent-pull-requests-watch")
    lease.acquire()
    try:
        with pytest.raises(AlreadyRunningError):
            require_absent_writer(tmp_path)
    finally:
        lease.release()
    require_absent_writer(tmp_path)


def test_unreadable_state_is_not_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "state"
    original = Path.lstat

    def denied(self: Path) -> os.stat_result:
        if self == path:
            raise PermissionError("fixture state inaccessible")
        return original(self)

    monkeypatch.setattr(Path, "lstat", denied)
    with pytest.raises(PermissionError, match="fixture state inaccessible"):
        require_absent_writer(path)
