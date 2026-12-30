"""Host-side PSMux admission and the classification of creation outcomes."""

from collections.abc import Callable, Sequence
import os
from pathlib import Path

import pytest

from agent_remote_driver import mux_creation, worktree_mux_request
from agent_remote_driver.mux_observation import observe_psmux
from worktree_manager import mux_daemon, mux_host_creation

_DATA_DIR = r"C:\runtime\psmux"


def _request(
    session: str = "wt-example", *, data_dir: str = _DATA_DIR, extra: Sequence[str] = (),
) -> dict[str, object]:
    return {"session": session, "data_dir": data_dir, "argv": [
        "new-session", "-d", "-s", session, "-c", r"C:\worktree", *extra,
        "pwsh.exe", "-NoProfile", "-NoLogo", "-File", r"'C:\runtime\pane-launch.ps1'",
        "-Manifest", r"'C:\runtime\pane-args\aw-pane-abc012ab.json'",
    ]}


def test_host_creation_does_not_dispatch_without_an_active_resident(tmp_path: Path) -> None:
    registry = mux_daemon.MuxMappingRegistry(tmp_path / "mappings.json")
    runtime = mux_daemon.MuxDaemonRuntime(tmp_path / "mappings.json", root=tmp_path, passive=True)
    dispatch = mux_daemon.build_compute(registry, runtime=runtime)
    result = dispatch(worktree_mux_request.KIND, {})
    assert result == {"contract": worktree_mux_request.KIND, "status": "rejected"}


def test_host_request_accepts_full_worktree_id_and_can_observe_it(tmp_path: Path) -> None:
    session = "wt-" + "a" * 200
    assert worktree_mux_request.parse(_request(session))[0] == session
    assert observe_psmux(session, data_dir=tmp_path, _inventory=dict).status == "absent"
    with pytest.raises(ValueError):
        worktree_mux_request.parse(_request(session + "a"))
    assert observe_psmux(session + "a", data_dir=tmp_path, _inventory=dict).status == "unsupported"


@pytest.mark.parametrize(("phase", "status"), [
    ("before", "rejected"), ("after", "unknown"), ("competing-session", "joined"),
])
def test_host_result_preserves_the_creation_boundary(
    phase: str, status: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mux_host_creation, "supported", lambda: True)
    monkeypatch.setattr(mux_host_creation, "Path", lambda _: tmp_path)
    monkeypatch.setattr(mux_host_creation, "worktree_launch_data_dir", lambda: os.path.normcase(_DATA_DIR))

    def create(*args: object, prepare: Callable[[], tuple[()]], **kwargs: object) -> None:
        if phase == "before":
            raise RuntimeError("before dispatch")
        if phase == "after":
            prepare()
            raise mux_creation.CreationUncertain("after dispatch")

    monkeypatch.setattr(mux_creation, "run_or_join", create)
    assert mux_host_creation.create(_request()) == {
        "contract": worktree_mux_request.KIND, "status": status,
    }


def test_host_rejects_a_different_registry_before_checking_for_a_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mux_host_creation, "supported", lambda: True)
    monkeypatch.setattr(mux_host_creation, "worktree_launch_data_dir", lambda: r"C:\resident\psmux")
    monkeypatch.setattr(mux_creation, "run_or_join", lambda *a, **k: pytest.fail("Different scope"))

    assert mux_host_creation.create(_request(data_dir=r"C:\caller\psmux")) == {
        "contract": worktree_mux_request.KIND,
        "status": "rejected",
        "reason": "psmux-data-scope-mismatch",
    }


@pytest.mark.parametrize("extra", [
    ["-e", "SSH_CONNECTION=stale"],
    ["-t", "another-session"],
    ["pwsh.exe", "-Command", "Write-Output invalid"],
])
def test_host_request_rejects_non_worktree_launch_arguments(extra: list[str]) -> None:
    with pytest.raises(ValueError):
        worktree_mux_request.parse(_request(extra=extra))
