"""The Source unit renderer and entry point use only the selected named lane."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_dispatch import (
    action_controls,
    early_cli,
    install_paths,
    source_start,
    supervise_cli,
    supervisor_native_lifecycle,
)
from agent_dispatch import (
    source_systemd_supervisor as native,
)
from agent_dispatch import (
    supervisor_lane_status as lane,
)

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux systemd registration")


@pytest.fixture
def selected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    suite = tmp_path / ".copilot-extensions"
    root = suite / "apps" / "agent-dispatch"
    path = root / "supervisors" / "alpha.env"
    path.parent.mkdir(parents=True)
    path.write_text('AGENT_DISPATCH_SUPERVISE_LABELS="ingest,curate"\n', encoding="utf-8")
    (suite / "install-footprint").write_text("new\n", encoding="ascii")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(source_start, "require_selected_source", lambda: root)
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(root))
    monkeypatch.setattr(sys, "argv", ["agent-dispatch"])
    return root, path


def test_render_then_start_named_lane_without_loading_peers(
    selected: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, profile = selected
    (profile.parent / "unrelated.env").write_text("not valid or selected\n", encoding="utf-8")
    with profile.open("a", encoding="utf-8") as stream:
        stream.write('SYNTHETIC_LITERAL="$HOME-testing"\n')
    calls: list[tuple[list[str], str, str, str, str]] = []

    def launch(args: argparse.Namespace) -> int:
        import os

        calls.append((
            args.label, os.environ[lane.PROFILE_ENV], os.environ[lane.GENERATION_ENV],
            os.environ["AGENT_DISPATCH_SUPERVISOR_SYSTEMD_UNIT"],
            os.environ["SYNTHETIC_LITERAL"],
        ))
        return 0

    monkeypatch.setattr(supervise_cli, "_cmd_supervise", launch)
    monkeypatch.setattr(
        action_controls, "action_decision",
        lambda *a, **kw: SimpleNamespace(inhibited=False, error=None),
    )
    monkeypatch.setattr(install_paths, "coordinator_config_identity", lambda *a, **kw: "approved")
    monkeypatch.setattr(
        supervisor_native_lifecycle, "native_restart_unit",
        lambda: native._scoped_names(root, "alpha")[1],
    )
    from agent_dispatch.__main__ import main

    assert main([native.COMMAND, "render", "alpha"]) == 0
    body = capsys.readouterr().out
    assert f"WorkingDirectory={root}" in body
    assert f"agent-dispatch {native.COMMAND} run alpha" in body
    assert "ingest" not in body and "curate" not in body and "EnvironmentFile=" not in body
    assert not calls

    (root.parent.parent / "maintenance.json").write_text(json.dumps({
        "version": 1, "status": "complete", "ownerSessionId": "fixture",
        "startedAt": "2026-01-01T00:00:00Z", "summary": "fixture",
    }), encoding="utf-8")
    assert early_cli.dispatch([native.COMMAND, "run", "alpha"]) == 0
    assert calls == [(
        ["ingest", "curate"], str(profile), hashlib.sha256(profile.read_bytes()).hexdigest(),
        native._scoped_names(root, "alpha")[1], "$HOME-testing",
    )]
    def superseded(_args: argparse.Namespace) -> int:
        assert lane.RESTART_NATIVE_LANE.get()
        raise lane.LaneSuperseded()

    monkeypatch.setattr(supervise_cli, "_cmd_supervise", superseded)
    assert early_cli.dispatch([native.COMMAND, "run", "alpha"]) == 75
    assert not lane.RESTART_NATIVE_LANE.get()
    monkeypatch.setattr(supervisor_native_lifecycle, "native_restart_unit", lambda: None)
    assert early_cli.dispatch([native.COMMAND, "run", "alpha"]) == 78
    assert len(calls) == 1


@pytest.mark.parametrize("fence", ["maintenance", "maintenance.json", "footprint-migration/fence"])
def test_boot_stays_inert_while_migration_or_maintenance_holds(
    selected: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, fence: str,
) -> None:
    root, _ = selected
    marker = root.parent.parent / fence
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    monkeypatch.setattr(supervise_cli, "_cmd_supervise", lambda _: pytest.fail("must not start"))
    assert early_cli.dispatch([native.COMMAND, "run", "alpha"]) == 78


def test_refuses_duplicate_master_custody_and_unselected_footprint(
    selected: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, _ = selected
    monkeypatch.setattr(supervise_cli, "_cmd_supervise", lambda _: pytest.fail("must not start"))
    (root / "supervisor.env").write_text("AGENT_DISPATCH_SUPERVISE_MODE=serve\n", encoding="utf-8")
    assert early_cli.dispatch([native.COMMAND, "render", "alpha"]) == 78
    (root.parent.parent / "install-footprint").write_text("legacy\n", encoding="ascii")
    assert early_cli.dispatch([native.COMMAND, "run", "alpha"]) == 78
