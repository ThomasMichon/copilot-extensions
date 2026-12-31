"""The selected coordinator handles staging before touching its task queue."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
from argparse import Namespace
from inspect import unwrap
from pathlib import Path
from unittest.mock import Mock

import pytest
from zdd.native_passive import RetryReadback, SelectedService
from zdd.native_passive_runtime import emit_contract, probe_runtime
from zdd.native_passive_unit import NativePreparationError, PreparationReason

from agent_dispatch import __version__, config, coordinator_cli, native_passive_start, source_start
from agent_dispatch.install_paths import native_systemd_suffix

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux selected-unit entry")


@pytest.mark.parametrize("case", ["prepared", "refused", "native-retry", "retired"])
def test_staged_dispatch_unit_never_constructs_ordinary_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str,
) -> None:
    root = tmp_path / "MiXeDRoot"
    root.mkdir()
    (root / ".native-passive").mkdir(mode=0o700)
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    monkeypatch.setattr(native_passive_start, "install_dir", lambda: root)
    monkeypatch.setattr(config, "routing_dir", lambda: root)
    monkeypatch.setattr(
        native_passive_start, "_retained_target",
        lambda candidate: (candidate, f"agent-dispatch-{native_systemd_suffix(candidate)}.service"),
    )
    prepare = Mock(
        return_value=(
            RetryReadback("fixture", "exact-route-and-process-retained", "released", True)
            if case == "native-retry" else case != "retired"
        ),
        side_effect=NativePreparationError(
            "fixture refusal", reason=PreparationReason.NATIVE_INVOCATION,
        ) if case == "refused" else None,
    )
    monkeypatch.setattr(native_passive_start, "serve_requested_preparation", prepare)
    serve = Mock(side_effect=AssertionError("preparation must never open the queue"))
    monkeypatch.setattr("agent_dispatch.server.serve", serve)
    serve_entry = unwrap(coordinator_cli._cmd_serve)
    if case in ("refused", "retired"):
        with pytest.raises(SystemExit) as result:
            serve_entry(Namespace())
        assert result.value.code == 78
    else:
        assert serve_entry(Namespace()) == 0
    if case != "prepared":
        report = json.loads(capsys.readouterr().err)
        assert report["ready"] is False
        assert report["state"] == (
            "native-retry-reconciled" if case == "native-retry" else "preparation-unconfirmed"
        )
        if case == "refused":
            assert report["reason"] == "native-invocation-mismatch"
    serve.assert_not_called()
    expected_suffix = hashlib.sha256(os.fsencode(root).lower()).hexdigest()[:12]
    prepare.assert_called_once_with(SelectedService(
        root, root, f"agent-dispatch-{expected_suffix}.service",
        __version__,
    ))


def test_no_staging_does_not_read_selected_native_definition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(native_passive_start, "install_dir", lambda: tmp_path)
    read = Mock(side_effect=AssertionError("ordinary startup must not need a native observer"))
    monkeypatch.setattr(native_passive_start, "require_selected_preparation", read)
    assert native_passive_start.run_if_pending() is False
    with pytest.raises(SystemExit) as result:
        native_passive_start.run_if_pending(retained_only=True)
    assert result.value.code == 78
    read.assert_not_called()


@pytest.mark.parametrize("release", ["1.2.3", "1.2.4-dev1"])
def test_complete_released_selection_matches_probe_and_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], release: str,
) -> None:
    root = tmp_path / "application"
    slot = root / "versions" / release
    prefix = slot / ".venv"
    prefix.mkdir(parents=True)
    source = prefix / "source_start.py"
    source.touch()
    helper = slot / ".runtime-bootstrap/versioned_runtime.py"
    helper.parent.mkdir()
    helper.write_text(
        "def is_complete(root, version):\n"
        "    return (root / 'versions' / version / 'complete.fixture').is_file()\n",
        encoding="utf-8",
    )
    (root / "current-version").write_text(release + "\n", encoding="utf-8")
    (slot / "complete.fixture").touch()
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(sys, "argv", ["preparation", "--contract"])
    monkeypatch.setattr(source_start, "__file__", str(source))
    monkeypatch.setattr(source_start, "__version__", release)
    monkeypatch.setattr(source_start, "install_dir", lambda: root)
    monkeypatch.setattr(native_passive_start, "__version__", release)
    monkeypatch.setattr(native_passive_start, "install_dir", lambda: root)
    monkeypatch.setattr(config, "routing_dir", lambda: root)
    emit_contract("agent-dispatch", release, native_passive_start._selected_target)
    report = json.loads(capsys.readouterr().out)
    assert report["root"] == str(root) and report["generation"] == release

    (root / ".native-passive").mkdir(mode=0o700)
    (root / "current-version").write_text("1.2.1\n", encoding="ascii")
    prepare = Mock(return_value=True)
    monkeypatch.setattr(native_passive_start, "serve_requested_preparation", prepare)
    assert native_passive_start.run_if_pending()
    prepare.assert_called_once_with(SelectedService(root, root, report["unit"], release))

    with pytest.raises(SystemExit) as result:
        emit_contract("agent-dispatch", release, native_passive_start._selected_target)
    assert result.value.code == 2 and capsys.readouterr().out == ""


def test_unselected_executable_does_not_advertise_the_preparation_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(tmp_path))
    executable = tmp_path / "bin/python"
    executable.parent.mkdir()
    shutil.copyfile(sys.executable, executable)
    executable.chmod(0o700)
    shutil.copyfile(Path(sys.prefix) / "pyvenv.cfg", tmp_path / "pyvenv.cfg")
    (tmp_path / "lib").symlink_to(Path(sys.prefix) / "lib", target_is_directory=True)
    with pytest.raises(NativePreparationError, match="preparation support"):
        probe_runtime(executable, "agent-dispatch.service", __version__, tmp_path, 3)
