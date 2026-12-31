"""Regression tests for wrapper isolation parity and embody mux-observation diagnostics."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import venv
from typing import Any

import pytest

from agent_remote_driver import mux_inventory, mux_observation
from agent_remote_driver.mux_observation_types import Observation, ObservationUnavailable
from agent_worktrees import embody_receipt, output, psmux_observation
from agent_worktrees.mux_list_result import MuxObservationUnavailable
from agent_worktrees.sessions import MuxInfo

PLUGIN = Path(__file__).resolve().parents[1]


def test_observe_psmux_many_retries_transient_inventory_unavailability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PSMUX_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("COPILOT_DRIVER_PSMUX_NAMESPACE", raising=False)
    attempts = 0

    def flaky_registrations(*, timeout: float = 5, data_dir: Path | None = None) -> dict[str, tuple[str, int]]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ObservationUnavailable("Native mux identity changed during observation")
        return {}

    monkeypatch.setattr(mux_inventory, "observe_registrations", flaky_registrations)
    observed = mux_observation.observe_psmux_many(["wt-fixture"], timeout=1.0)
    assert attempts == 2
    assert observed["wt-fixture"].status == "absent"
    assert mux_observation.last_inventory_error() == ""


def test_session_status_propagates_underlying_inventory_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PSMUX_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("COPILOT_DRIVER_PSMUX_NAMESPACE", raising=False)
    detail = "A live mux server is missing its registration: pid 4242"

    def persistent_failure(*, timeout: float = 5, data_dir: Path | None = None) -> dict[str, tuple[str, int]]:
        raise ObservationUnavailable(detail)

    monkeypatch.setattr(mux_inventory, "observe_registrations", persistent_failure)
    with pytest.raises(MuxObservationUnavailable) as exc_info:
        psmux_observation.session_status(["alpha"], strict=False, timeout=0.5)

    message = str(exc_info.value)
    assert message.startswith("Native mux presence observation is unavailable (")
    assert "alpha=native-query-unavailable: " + detail in message


def test_session_status_clears_stale_reasons_for_custom_display_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    psmux_observation._LAST_UNKNOWN_REASONS.set({"stale": "old-reason"})
    monkeypatch.setattr(
        psmux_observation,
        "display_status",
        lambda worktree_ids, *, timeout=5: {wt_id: MuxInfo(observed=False) for wt_id in worktree_ids},
    )
    with pytest.raises(MuxObservationUnavailable) as exc_info:
        psmux_observation.session_status(["beta"], strict=False, timeout=0.5)

    message = str(exc_info.value)
    assert message == "Native mux presence observation is unavailable (beta)"
    assert "old-reason" not in message


def test_session_status_includes_other_namespace_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        mux_observation,
        "observe_psmux_many",
        lambda names, *, timeout=1.0: {
            name: Observation("unknown", "other-namespace") for name in names
        },
    )
    monkeypatch.setattr(mux_observation, "last_inventory_errors", lambda: {})
    with pytest.raises(MuxObservationUnavailable) as exc_info:
        psmux_observation.session_status(["gamma"], strict=False, timeout=0.5)

    assert "gamma=other-namespace" in str(exc_info.value)


def test_observe_psmux_many_caps_retry_timeouts_to_settlement_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PSMUX_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("COPILOT_DRIVER_PSMUX_NAMESPACE", raising=False)
    seen_timeouts: list[float] = []

    def failing_registrations(*, timeout: float = 5, data_dir: Path | None = None) -> dict[str, tuple[str, int]]:
        seen_timeouts.append(timeout)
        raise ObservationUnavailable(f"attempt-{len(seen_timeouts)}-failed")

    monkeypatch.setattr(mux_inventory, "observe_registrations", failing_registrations)
    observed = mux_observation.observe_psmux_many(["wt-alpha"], timeout=1.0)
    assert observed["wt-alpha"].status == "unknown"
    assert len(seen_timeouts) >= 2
    assert seen_timeouts[0] > 0.5
    assert all(value <= 0.3 for value in seen_timeouts[1:])
    assert mux_observation.last_inventory_errors() == {"wt-alpha": f"attempt-{len(seen_timeouts)}-failed"}


def test_session_status_attributes_inventory_error_only_to_rows_that_consulted_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PSMUX_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("COPILOT_DRIVER_PSMUX_NAMESPACE", raising=False)
    # 'badkey' has a rendezvous port with a malformed/missing key, so it fails
    # independently without consulting host inventory; 'missing' consults inventory.
    (tmp_path / "wt-badkey.port").write_text("12345", encoding="ascii")
    (tmp_path / "wt-badkey.key").write_text("bad\nkey", encoding="ascii")

    detail = "A live mux server is missing its registration: pid 7777"
    monkeypatch.setattr(
        mux_inventory,
        "observe_registrations",
        lambda *, timeout=5, data_dir=None: (_ for _ in ()).throw(ObservationUnavailable(detail)),
    )
    with pytest.raises(MuxObservationUnavailable) as exc_info:
        psmux_observation.session_status(["badkey", "missing"], strict=False, timeout=0.5)

    message = str(exc_info.value)
    assert "badkey=native-query-unavailable;" in message
    assert f"missing=native-query-unavailable: {detail}" in message
    assert message.count(detail) == 1


def test_embody_receipt_returns_structured_json_error_on_mux_unavailable() -> None:
    args = argparse.Namespace(wait_session_timeout=0.0, anchor=False)

    def failing_op(_target: dict[str, Any]) -> int:
        raise MuxObservationUnavailable(
            "Native mux presence observation is unavailable (wt-1=native-query-unavailable: pid 99)"
        )

    with output.capture_json_output() as captured:
        rc = embody_receipt.run(args, failing_op)
    assert rc == 1
    payload = json.loads(captured.getvalue())
    assert payload["ok"] is False
    assert payload["launch_action"] == "not-started"
    assert payload["state"] == "not-started"
    assert "Native mux presence observation is unavailable" in payload["error"]
    assert "pid 99" in payload["error"]
    assert payload["embody_receipt"]["schema"] == "agent-worktrees.embody"


def test_wrapper_binstubs_isolate_resolved_runtime_with_utf8() -> None:
    ps1 = (PLUGIN / "bin" / "agent-worktrees.ps1").read_text(encoding="utf-8")
    sh = (PLUGIN / "bin" / "agent-worktrees").read_text(encoding="utf-8")
    assert ps1.count("@('-I', '-X', 'utf8') + $_cache + @('-m', 'agent_worktrees')") == 2
    assert 'exec "$AW_PY" -I -X utf8 -B -m agent_worktrees "$@"' in sh
    assert 'exec "$AW_PY" -I -X utf8 -X "' in sh


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell wrapper parity check")
def test_windows_wrapper_ignores_cwd_shadow_modules(tmp_path: Path) -> None:
    from agent_procutil import no_window_kwargs

    shell = shutil.which("pwsh") or shutil.which("powershell.exe")
    assert shell is not None
    home = tmp_path / "home"
    root = home / ".agent-worktrees"
    slot = root / "versions" / "1.0.0"
    venv.EnvBuilder(with_pip=False).create(slot)
    python = slot / "Scripts" / "python.exe"
    site_packages = slot / "Lib" / "site-packages"
    pkg = site_packages / "agent_worktrees"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__main__.py").write_text(
        "import json, sys, agent_remote_driver\n"
        "print(json.dumps({'driver': agent_remote_driver.ORIGIN, 'utf8': bool(sys.flags.utf8_mode), "
        "'isolated': bool(sys.flags.isolated)}))\n",
        encoding="utf-8",
    )
    driver_pkg = site_packages / "agent_remote_driver"
    driver_pkg.mkdir(parents=True, exist_ok=True)
    (driver_pkg / "__init__.py").write_text("ORIGIN = 'runtime-slot'\n", encoding="utf-8")

    # Place a hostile shadow module in the caller's working directory.
    caller_cwd = tmp_path / "caller-cwd"
    caller_cwd.mkdir()
    (caller_cwd / "agent_remote_driver.py").write_text("ORIGIN = 'cwd-shadow'\n", encoding="utf-8")

    local_bin = home / ".local" / "bin"
    shutil.copytree(PLUGIN / "bin", local_bin)
    resolver = root / "bin"
    resolver.mkdir(parents=True, exist_ok=True)
    escaped_py = str(python).replace("'", "''")
    (resolver / "resolve-runtime.ps1").write_text(f"$AwPy = '{escaped_py}'\n", encoding="utf-8")

    env = {
        key: value for key, value in os.environ.items()
        if key.upper() not in {"PYTHONPATH", "PYTHONHOME", "PYTHONUTF8", "VIRTUAL_ENV"}
    }
    env.update(HOME=str(home), USERPROFILE=str(home))
    result = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-File", str(local_bin / "agent-worktrees.ps1")],
        cwd=caller_cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr
    observed = json.loads(result.stdout)
    assert observed == {"driver": "runtime-slot", "utf8": True, "isolated": True}
