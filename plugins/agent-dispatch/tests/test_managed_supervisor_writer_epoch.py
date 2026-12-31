"""Verify the exact packaged master-to-child writer epoch selection."""

from __future__ import annotations

import argparse
import sys
from typing import Any, cast

import pytest

from agent_dispatch import supervise_cli, supervisor_registration
from agent_dispatch.core_v2.lane_runner import can_run_local_headless_lane_v2
from agent_dispatch.supervise_registration_cli import register_supervise_commands
from agent_dispatch.supervisor_registration import ProcHandle, SelectedEpochLauncher, build_command


class RecordingLauncher:
    def __init__(self) -> None:
        self.launched: list[tuple[str, list[str]]] = []

    def launch(self, reg: dict[str, Any], cmd: list[str]) -> ProcHandle:
        self.launched.append((reg["id"], cmd))
        return cast(ProcHandle, object())


def _arguments(*tokens: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--local", action="store_true")
    parser.add_argument("--shared", action="store_true")
    register_supervise_commands(parser.add_subparsers(), handler=lambda _: 0)
    return parser.parse_args(list(tokens))


def _lane(registration: str = "declared:fixture:reviews", **changes: Any) -> dict[str, Any]:
    return {
        "id": registration, "kind": "supervised-lane", "machine": "fixture",
        "env": "default", "spec": {"all_repos": True, "labels": ["review"]}, **changes,
    }


def test_owner_selection_preserves_the_registered_lane_identity_and_siblings() -> None:
    actual = RecordingLauncher()
    registered, sibling = _lane(), _lane("declared:fixture:unselected")
    launcher = SelectedEpochLauncher(actual, [f"{registered['id']}=17"], machine="fixture", env="default")
    ordinary = build_command(registered, python="PY", target_args=("--local",))
    sibling_command = build_command(sibling, python="PY", target_args=("--local",))
    launcher.launch(registered, ordinary)
    launcher.launch(sibling, sibling_command)
    assert actual.launched == [
        (registered["id"], [*ordinary, "--writer-epoch", "17"]),
        (sibling["id"], sibling_command),
    ]
    assert "--writer-epoch" not in ordinary
    args = _arguments(*actual.launched[0][1][3:])
    assert args.supervisor_id == registered["id"] and args.registration_machine == "fixture"
    assert args.registration_env == "default" and args.writer_epoch == 17
    assert can_run_local_headless_lane_v2(args, environ={}, managed_scope=("fixture", "default"))


@pytest.mark.parametrize("wrong_scope", [{"machine": "other"}, {"env": "other"}, {"kind": "placed-supervised-lane"}])
def test_selected_registration_refuses_a_mismatched_target(wrong_scope: dict[str, str]) -> None:
    actual = RecordingLauncher()
    reg = _lane(**wrong_scope)
    launcher = SelectedEpochLauncher(actual, [f"{reg['id']}=17"], machine="fixture", env="default")
    with pytest.raises(OSError, match="exact registered local lane"):
        launcher.launch(reg, ["PY", "-m", "agent_dispatch", "--local", "supervise"])
    assert not actual.launched


@pytest.mark.parametrize("selections", [["a=1", "a=2"], ["a=0"], ["a=+2"], ["a"], ["a=2 "]])
def test_invalid_or_duplicate_master_selection_is_refused(selections: list[str]) -> None:
    with pytest.raises(ValueError, match="unique REGISTRATION=GENERATION"):
        SelectedEpochLauncher(RecordingLauncher(), selections, machine="fixture", env="default")


@pytest.mark.skipif(sys.platform != "linux", reason="Linux local epoch selection")
def test_packaged_master_supplies_owner_selected_launcher(monkeypatch: pytest.MonkeyPatch) -> None:
    import contextlib
    from agent_dispatch import identity, procutil, supervisor_daemon

    actual = RecordingLauncher()
    reg = _lane()
    captured: list[list[str]] = []

    class FixtureMaster:
        def __init__(self, _client: object, machine: str, env: str, **kwargs: Any) -> None:
            assert (machine, env) == ("fixture", "default")
            self.launcher = kwargs["launcher"]
            self.target_args = kwargs["target_args"]

        def serve(self, **_kwargs: Any) -> int:
            cmd = build_command(reg, python="PY", target_args=self.target_args)
            self.launcher.launch(reg, cmd)
            captured.extend(argv for _, argv in actual.launched)
            return 0

    monkeypatch.setattr(procutil, "relocate_off_payload", lambda: None)
    monkeypatch.setattr(identity, "resolve_machine", lambda: "fixture")
    monkeypatch.setattr(supervise_cli, "_registration_scope", lambda _: ("fixture", "default"))
    monkeypatch.setattr(supervise_cli, "_client", lambda *_, **__: contextlib.nullcontext(object()))
    monkeypatch.setattr(supervise_cli, "configure_file_logging", lambda _: None)
    monkeypatch.setattr(supervisor_registration, "SubprocessLauncher", lambda: actual)
    monkeypatch.setattr(supervisor_daemon, "SupervisorDaemon", FixtureMaster)
    args = _arguments(
        "--local", "supervise", "serve", "--no-declared", "--once",
        "--lane-writer-epoch", f"{reg['id']}=17",
    )
    assert supervise_cli._cmd_supervise_serve(args) == 0
    assert len(captured) == 1 and captured[0][-2:] == ["--writer-epoch", "17"]
