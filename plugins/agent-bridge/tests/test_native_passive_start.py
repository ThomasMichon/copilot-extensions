"""The selected Bridge start handles staging before any application writer."""

from __future__ import annotations

import json
import shutil
import sys
from argparse import Namespace
from pathlib import Path
from unittest.mock import Mock

import pytest
from zdd.native_passive import RetryReadback, SelectedService
from zdd.native_passive_runtime import emit_contract, probe_runtime
from zdd.native_passive_unit import NativePreparationError, PreparationReason

from agent_bridge import __version__, native_passive_start, service_start_cli
from agent_bridge.install_paths import systemd_unit_name

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux selected-unit entry")


@pytest.mark.parametrize("case", ["prepared", "refused", "native-retry", "retired"])
def test_staged_bridge_unit_never_constructs_ordinary_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str,
) -> None:
    (tmp_path / ".native-passive").mkdir(mode=0o700)
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    monkeypatch.setattr(native_passive_start, "install_dir", lambda: tmp_path)
    monkeypatch.setattr(native_passive_start, "effective_config_dir", lambda: tmp_path)
    monkeypatch.setattr(
        native_passive_start, "_retained_target", lambda root: (root, systemd_unit_name(root)),
    )
    prepare = Mock(
        return_value=(
            RetryReadback("fixture", "exact-route-and-process-retained", "released", True)
            if case == "native-retry" else case != "retired"
        ),
        side_effect=NativePreparationError(
            "fixture refusal", reason=PreparationReason.REQUEST_DEADLINE,
        ) if case == "refused" else None,
    )
    monkeypatch.setattr(native_passive_start, "serve_requested_preparation", prepare)
    create_app = Mock(side_effect=AssertionError("preparation must never open the application"))
    monkeypatch.setattr("agent_bridge.app.create_app", create_app)
    if case in ("refused", "retired"):
        with pytest.raises(SystemExit) as result:
            service_start_cli._run_start(Namespace())
        assert result.value.code == 78
    else:
        service_start_cli._run_start(Namespace())
    if case != "prepared":
        report = json.loads(capsys.readouterr().err)
        assert report["ready"] is False
        assert report["state"] == (
            "native-retry-reconciled" if case == "native-retry" else "preparation-unconfirmed"
        )
        if case == "refused":
            assert report["reason"] == "request-deadline-unavailable"
    create_app.assert_not_called()
    prepare.assert_called_once_with(SelectedService(
        tmp_path, tmp_path, systemd_unit_name(tmp_path), __version__,
    ))


def test_no_staging_does_not_read_selected_native_definition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(native_passive_start, "install_dir", lambda: tmp_path)
    read = Mock(side_effect=AssertionError("ordinary startup must not need a native observer"))
    monkeypatch.setattr(native_passive_start, "_selected_launcher", read)
    assert native_passive_start.run_if_pending() is False
    with pytest.raises(SystemExit) as result:
        native_passive_start.run_if_pending(retained_only=True)
    assert result.value.code == 78
    read.assert_not_called()


def test_retained_bridge_restart_uses_its_physical_slot_after_selection_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    install = tmp_path / "versions" / __version__ / ".venv"
    install.mkdir(parents=True)
    (tmp_path / "current-version").write_text("0.0.1\n", encoding="ascii")
    (tmp_path / ".native-passive").mkdir(mode=0o700)
    monkeypatch.setattr(sys, "prefix", str(install))
    monkeypatch.setattr(native_passive_start, "install_dir", lambda: tmp_path)
    monkeypatch.setattr(native_passive_start, "effective_config_dir", lambda: tmp_path)
    current = Mock(side_effect=ValueError("not the current generation"))
    monkeypatch.setattr(native_passive_start, "_selected_launcher", current)
    prepare = Mock(return_value=True)
    monkeypatch.setattr(native_passive_start, "serve_requested_preparation", prepare)
    assert native_passive_start.run_if_pending()
    current.assert_not_called()
    prepare.assert_called_once_with(SelectedService(tmp_path, tmp_path, systemd_unit_name(tmp_path), __version__))


def test_capability_report_is_bound_to_the_same_selected_bridge_definition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "argv", ["preparation", "--contract"])
    monkeypatch.setattr(native_passive_start, "install_dir", lambda: tmp_path)
    monkeypatch.setattr(native_passive_start, "effective_config_dir", lambda: tmp_path)
    monkeypatch.setattr(
        native_passive_start, "_selected_launcher", lambda _home: (tmp_path, tmp_path / "bridge"),
    )
    emit_contract("agent-bridge", __version__, native_passive_start._selected_target)
    report = json.loads(capsys.readouterr().out)
    assert report == {
        "schema": "zdd.native-passive-preparation", "version": 1, "service": "agent-bridge",
        "generation": __version__, "root": str(tmp_path), "unit": systemd_unit_name(tmp_path),
    }
    monkeypatch.setattr(sys, "argv", ["preparation", "--rolling-contract"])
    emit_contract("agent-bridge", __version__, native_passive_start._selected_target)
    assert json.loads(capsys.readouterr().out) == {**report, "version": 2, "retained_launcher": 1}
    monkeypatch.setattr(native_passive_start, "effective_config_dir", lambda: tmp_path / "other")
    with pytest.raises(SystemExit) as result:
        emit_contract("agent-bridge", __version__, native_passive_start._selected_target)
    assert result.value.code == 2 and capsys.readouterr().out == ""


def test_unselected_executable_does_not_advertise_the_preparation_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_BRIDGE_INSTALL_DIR", str(tmp_path))
    executable = tmp_path / "bin/python"
    executable.parent.mkdir()
    shutil.copyfile(sys.executable, executable)
    executable.chmod(0o700)
    shutil.copyfile(Path(sys.prefix) / "pyvenv.cfg", tmp_path / "pyvenv.cfg")
    (tmp_path / "lib").symlink_to(Path(sys.prefix) / "lib", target_is_directory=True)
    with pytest.raises(NativePreparationError, match="preparation support"):
        probe_runtime(executable, "agent-bridge.service", __version__, tmp_path, 3)
