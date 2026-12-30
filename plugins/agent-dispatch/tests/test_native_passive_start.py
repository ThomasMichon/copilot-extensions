"""The selected coordinator handles staging before touching its task queue."""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
from argparse import Namespace
from inspect import unwrap
from pathlib import Path
from unittest.mock import Mock

import pytest
from zdd.native_passive import SelectedService
from zdd.native_passive_runtime import probe_runtime
from zdd.native_passive_unit import NativePreparationError

from agent_dispatch import __version__, config, coordinator_cli, native_passive_start

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux selected-unit entry")


@pytest.mark.parametrize("refusal", [False, True])
def test_staged_dispatch_unit_never_constructs_ordinary_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusal: bool,
) -> None:
    root = tmp_path / "MiXeDRoot"
    root.mkdir()
    (root / ".native-passive").mkdir(mode=0o700)
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    monkeypatch.setattr(native_passive_start, "install_dir", lambda: root)
    monkeypatch.setattr(config, "routing_dir", lambda: root)
    monkeypatch.setattr(native_passive_start, "require_selected_generation", lambda: root)
    prepare = Mock(
        return_value=True, side_effect=NativePreparationError("fixture refusal") if refusal else None,
    )
    monkeypatch.setattr(native_passive_start, "serve_requested_preparation", prepare)
    serve = Mock(side_effect=AssertionError("preparation must never open the queue"))
    monkeypatch.setattr("agent_dispatch.server.serve", serve)
    serve_entry = unwrap(coordinator_cli._cmd_serve)
    if refusal:
        with pytest.raises(SystemExit) as result:
            serve_entry(Namespace())
        assert result.value.code == 78
    else:
        assert serve_entry(Namespace()) == 0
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
    monkeypatch.setattr(native_passive_start, "require_selected_generation", read)
    assert native_passive_start.run_if_pending() is False
    read.assert_not_called()


def test_selected_executable_advertises_the_preparation_contract(tmp_path: Path) -> None:
    executable = tmp_path / "bin/python"
    executable.parent.mkdir()
    shutil.copyfile(sys.executable, executable)
    executable.chmod(0o700)
    shutil.copyfile(Path(sys.prefix) / "pyvenv.cfg", tmp_path / "pyvenv.cfg")
    (tmp_path / "lib").symlink_to(Path(sys.prefix) / "lib", target_is_directory=True)
    assert probe_runtime(executable, "agent-dispatch.service", __version__, 3).executable == executable
