"""Target serving activation must verify the expected HTTP protocol version."""

from __future__ import annotations

import json
from argparse import Namespace
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, Mock

import pytest
from zdd import cutover, diagnostics, process_exit, routing

import agent_bridge
from agent_bridge import config, serving_reconcile, venue_cli
from agent_bridge.protocol import HTTP_PROTOCOL_VERSION
from agent_bridge.serving_candidate import ServingCandidate, receipt_path


def _serving_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, version: str, protocol: Any,
) -> tuple[Path, dict[str, Any], dict[str, Any], MagicMock, Mock]:
    row: dict[str, Any] = {
        "bind": "127.0.0.1", "port": 9011, "pid": 1234, "generation": 7,
        "version": version, "process_start_time": "123456",
    }
    (tmp_path / "active.json").write_text(json.dumps({"active": row}), encoding="utf-8")
    (tmp_path / "auth.yaml").write_text("token: existing-fixture-credential\n", encoding="utf-8")
    health: dict[str, Any] = {
        "status": "ok", "service": "agent-bridge", "ready": True,
        "version": version, "draining": False,
        "slot": {"pid": row["pid"], "role": "active", "active": row.copy()},
    }
    if protocol is not ...:
        health["protocol_version"] = protocol
    core = Mock()
    core._service_health_on_port.return_value = health
    core._pid_is_agent_bridge.return_value = True
    monkeypatch.setattr(serving_reconcile, "_core", lambda: core)
    monkeypatch.setattr(diagnostics, "process_start_time", lambda _pid: "123456")
    reference = MagicMock(pid=row["pid"], start_time="123456")
    reference.__enter__.return_value = reference
    reference.close.return_value = None
    reference.__exit__.side_effect = lambda *_args: reference.close()
    reference.wait.return_value = False
    monkeypatch.setattr(process_exit, "open_process", Mock(return_value=reference))
    monkeypatch.setattr(config, "config_dir", lambda: tmp_path)
    monkeypatch.setattr(agent_bridge, "__version__", "1.2.3")
    return tmp_path, row, health, reference, core


@pytest.mark.parametrize("probe", [False, True])
@pytest.mark.parametrize(
    "protocol",
    [..., None, 0, -1, True, str(HTTP_PROTOCOL_VERSION), HTTP_PROTOCOL_VERSION - 1, HTTP_PROTOCOL_VERSION + 1],
)
def test_reconcile_rejects_current_version_with_mismatched_protocol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probe: bool, protocol: Any,
) -> None:
    _serving_fixture(tmp_path, monkeypatch, version="1.2.3", protocol=protocol)
    deploy = Mock(side_effect=AssertionError("mismatched current protocol must refuse, not deploy"))
    monkeypatch.setattr(venue_cli, "_cmd_deploy", deploy)
    with pytest.raises(SystemExit) as result:
        serving_reconcile.reconcile_serving(Namespace(
            force=False, recover=False, json=True, probe_serving=probe,
        ))
    assert result.value.code == 1
    deploy.assert_not_called()


@pytest.mark.parametrize("protocol", [..., None, HTTP_PROTOCOL_VERSION - 1])
def test_reconcile_still_admits_older_predecessor_with_protocol_skew(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, protocol: Any,
) -> None:
    _serving_fixture(tmp_path, monkeypatch, version="1.2.2", protocol=protocol)
    with pytest.raises(SystemExit) as result:
        serving_reconcile.reconcile_serving(Namespace(
            force=False, recover=False, json=True, probe_serving=True,
        ))
    assert result.value.code == 10


@pytest.mark.parametrize("protocol", [..., HTTP_PROTOCOL_VERSION - 1])
def test_required_predecessor_current_noop_rejects_wrong_protocol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, protocol: Any,
) -> None:
    _serving_fixture(tmp_path, monkeypatch, version="1.2.3", protocol=protocol)
    args = Namespace(require_live_predecessor=True, force=False, recover=False, reconcile_serving=False, json=True)
    with pytest.raises(serving_reconcile.ServingReconcileError, match="protocol"):
        venue_cli._cmd_deploy(args)


def test_post_cutover_convergence_rejects_mismatched_successor_protocol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, row, health, reference, core = _serving_fixture(
        tmp_path, monkeypatch, version="1.2.2", protocol=HTTP_PROTOCOL_VERSION - 1,
    )
    core._active_endpoint_is_forward.return_value = False
    monkeypatch.setattr(venue_cli, "_core", lambda: core)
    monkeypatch.setattr(config, "load_config", lambda: Namespace(bind="127.0.0.1", db_path=root / "bridge.db"))
    new_row = {**row, "version": "1.2.3", "generation": 8}

    def run_cutover(**_kwargs: Any) -> cutover.CutoverResult:
        (root / "active.json").write_text(json.dumps({"active": new_row}), encoding="utf-8")
        health["version"] = "1.2.3"
        health["protocol_version"] = HTTP_PROTOCOL_VERSION - 1
        health["slot"]["active"] = new_row.copy()
        reference.wait.return_value = False
        return cutover.CutoverResult(
            ok=True, new_port=9011, old_endpoint=routing.Endpoint.from_dict(row),
        )

    orchestrator = Mock()
    orchestrator.run.side_effect = run_cutover
    monkeypatch.setattr(cutover, "CutoverOrchestrator", Mock(return_value=orchestrator))
    recorded: list[dict[str, Any]] = []
    core._json_out.side_effect = recorded.append
    args = Namespace(
        force=False, recover=False, json=True, reconcile_serving=True,
        require_live_predecessor=False, health_timeout=1, drain_timeout=1,
    )
    with serving_reconcile.observe_serving(root) as observed, pytest.raises(SystemExit) as result:
        venue_cli._cmd_deploy(args, serving=observed)
    assert result.value.code == 1
    assert recorded and recorded[-1]["ok"] is False
    assert "protocol" in recorded[-1]["error"]


@pytest.mark.parametrize(
    "protocol",
    [..., None, 0, True, str(HTTP_PROTOCOL_VERSION), HTTP_PROTOCOL_VERSION - 1],
)
def test_serving_candidate_rejects_mismatched_protocol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, protocol: Any,
) -> None:
    health, client = Mock(), Mock()
    candidate = ServingCandidate(tmp_path, 9012, "1.2.3", health, lambda: client)
    reference = Mock(pid=2222, start_time="123456")
    reference.wait.return_value = False
    monkeypatch.setattr(process_exit, "open_process", Mock(return_value=reference))
    monkeypatch.setattr(diagnostics, "process_start_time", lambda _pid: "123456")
    receipt_path(tmp_path, candidate.launch_id).write_text(
        json.dumps({"launch_id": candidate.launch_id, "pid": 2222, "process_start_time": "123456"}),
        encoding="utf-8",
    )
    body: dict[str, Any] = {
        "status": "ok", "service": "agent-bridge", "version": "1.2.3", "ready": True,
        "slot": {"pid": 2222, "role": "unknown", "active": None},
    }
    if protocol is not ...:
        body["protocol_version"] = protocol
    with pytest.raises(serving_reconcile.ServingReconcileError):
        candidate.verify_health(body)
    # Identity-verified protocol-rejected workers must still shut down cleanly on rollback.
    health.return_value = body
    candidate.terminate()
    client.shutdown.assert_called_once()
    body["protocol_version"] = HTTP_PROTOCOL_VERSION
    candidate.verify_health(body)
