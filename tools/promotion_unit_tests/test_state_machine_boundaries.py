"""Promotion-gated structural boundary tests for ``agent-bridge`` and ``agent-dispatch`` ``core_v2``.

Tests every rule in ``tools/state_machine_boundaries.py`` against minimal synthetic
repository trees (both valid and violating) AND verifies the live candidate tree
passes with zero violations so regressions cannot promote from ``dev`` to ``main``.
"""
from __future__ import annotations

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

from state_machine_boundaries import (  # noqa: E402
    BRIDGE_CORE_V2,
    DISPATCH_CORE_V2,
    check,
)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _seed_valid_repo(root: Path) -> None:
    _write(
        root / BRIDGE_CORE_V2 / "actor.py",
        "class SessionActor:\n    def reset(self) -> None:\n        self._state = 'idle'\n",
    )
    _write(
        root / BRIDGE_CORE_V2 / "actor_lifecycle.py",
        "def mark_stopped(actor) -> None:\n    actor._state = 'stopped'\n",
    )
    _write(
        root / BRIDGE_CORE_V2 / "facade.py",
        "def status(actor) -> str:\n    return actor.snapshot().state\n",
    )
    _write(
        root / DISPATCH_CORE_V2 / "store.py",
        'SQL = "UPDATE tasks SET status = \'claimed\' WHERE id = ?"\n',
    )
    _write(
        root / DISPATCH_CORE_V2 / "bridge_adapter.py",
        (
            "class HttpKeyedBridgeClient:\n"
            "    def park_session(self, sid: str, *, dedup_key: str, if_quiescent: bool = False) -> None:\n"
            "        q = 'force=false&reap_host=true&if_quiescent=true' if if_quiescent else 'force=false&reap_host=true'\n"
            "        url = f'/api/v1/sessions/{sid}/stop?{q}'\n"
            "        return None\n"
        ),
    )
    _write(
        root / DISPATCH_CORE_V2 / "supervisor_rounds.py",
        (
            "from .models import BridgeSessionBusyError\n"
            "def park_idle(client, sid: str) -> str:\n"
            "    try:\n"
            "        client.park_session(sid, dedup_key='k', if_quiescent=True)\n"
            "    except BridgeSessionBusyError:\n"
            "        return 'restored'\n"
            "    return 'parked'\n"
        ),
    )


def test_real_repository_tree_satisfies_all_state_machine_boundaries() -> None:
    assert check(ROOT) == []


def test_synthetic_valid_tree_passes_cleanly(tmp_path: Path) -> None:
    _seed_valid_repo(tmp_path)
    assert check(tmp_path) == []


def test_bridge_state_assignment_outside_actor_modules_fails(tmp_path: Path) -> None:
    _seed_valid_repo(tmp_path)
    _write(
        tmp_path / BRIDGE_CORE_V2 / "facade.py",
        "def force_idle(actor) -> None:\n    actor._state = 'idle'\n",
    )
    violations = check(tmp_path)
    assert any("[bridge-state-owner]" in v and "facade.py" in v for v in violations)


def test_dispatch_raw_sql_status_update_outside_store_modules_fails(tmp_path: Path) -> None:
    _seed_valid_repo(tmp_path)
    _write(
        tmp_path / DISPATCH_CORE_V2 / "schema.py",
        'SQL = "UPDATE tasks SET round_started_at = ? WHERE status = \'started\'"\n',
    )
    assert check(tmp_path) == []
    _write(
        tmp_path / DISPATCH_CORE_V2 / "supervisor.py",
        'def hack(conn, tid: str) -> None:\n    conn.execute("UPDATE tasks SET updated_at = ?, status = \'started\' WHERE id = ?", (0, tid))\n',
    )
    violations = check(tmp_path)
    assert any("[dispatch-status-owner]" in v and "supervisor.py" in v for v in violations)


def test_park_session_with_force_true_or_missing_if_quiescent_fails(tmp_path: Path) -> None:
    _seed_valid_repo(tmp_path)
    _write(
        tmp_path / DISPATCH_CORE_V2 / "bridge_adapter.py",
        (
            "class HttpKeyedBridgeClient:\n"
            "    def park_session(self, sid: str, *, dedup_key: str, if_quiescent: bool = False) -> None:\n"
            "        url = f'/api/v1/sessions/{sid}/stop?force=true'\n"
            "        return None\n"
        ),
    )
    violations = check(tmp_path)
    assert any("[quiescent-park-contract]" in v and "force=true" in v for v in violations)
    assert any("[quiescent-park-contract]" in v and "if_quiescent=true" in v for v in violations)


def test_supervisor_rounds_missing_if_quiescent_or_busy_error_handler_fails(tmp_path: Path) -> None:
    _seed_valid_repo(tmp_path)
    _write(
        tmp_path / DISPATCH_CORE_V2 / "supervisor_rounds.py",
        "def park_idle(client, sid: str) -> None:\n    client.park_session(sid, dedup_key='k')\n",
    )
    violations = check(tmp_path)
    assert any("[quiescent-park-contract]" in v and "if_quiescent" in v for v in violations)
    assert any("[quiescent-park-contract]" in v and "BridgeSessionBusyError" in v for v in violations)


def test_retired_legacy_custody_imports_in_core_v2_fail(tmp_path: Path) -> None:
    _seed_valid_repo(tmp_path)
    _write(
        tmp_path / DISPATCH_CORE_V2 / "admission.py",
        "from ..spawn_reservation_machine import ReservationMachine\n",
    )
    _write(
        tmp_path / BRIDGE_CORE_V2 / "reconciler.py",
        "import agent_bridge.bridge_native_settlement\n",
    )
    violations = check(tmp_path)
    assert any("[no-retired-custody-imports]" in v and "spawn_reservation_machine" in v for v in violations)
    assert any("[no-retired-custody-imports]" in v and "bridge_native_settlement" in v for v in violations)


def test_cross_plugin_direct_imports_between_bridge_and_dispatch_core_v2_fail(tmp_path: Path) -> None:
    _seed_valid_repo(tmp_path)
    _write(
        tmp_path / DISPATCH_CORE_V2 / "supervisor.py",
        "from agent_bridge.core_v2.actor import SessionActor\n",
    )
    _write(
        tmp_path / BRIDGE_CORE_V2 / "engine.py",
        "import agent_dispatch.core_v2.store\n",
    )
    violations = check(tmp_path)
    assert any("[cross-plugin-isolation]" in v and "agent_bridge" in v for v in violations)
    assert any("[cross-plugin-isolation]" in v and "agent_dispatch" in v for v in violations)
