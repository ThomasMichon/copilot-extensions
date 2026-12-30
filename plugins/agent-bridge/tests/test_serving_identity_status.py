"""Synthetic fixture tests for explicit serving vs installed selected identity (#16372)."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import agent_bridge
from agent_bridge import __main__ as m
from agent_bridge import bridge_listing_cli
from agent_bridge.bridge_fleet_inventory import fleet_inventory
from agent_bridge.daemon_skew import evaluate_serving_identity, status_json_payload
from agent_bridge.install_paths import INSTALL_DIR_ENV
from agent_bridge.protocol import HTTP_PROTOCOL_MIN_SUPPORTED, HTTP_PROTOCOL_VERSION
from agent_bridge.remote_errors import RemoteBridgeError

CATALOG_V1 = "0.21.0.dev1"
CATALOG_V2 = "0.22.0.dev1"
SOURCE_V1 = f"{CATALOG_V1}+source.{'a' * 40}.{'1' * 16}"
SOURCE_PROFILE_V1 = f"{CATALOG_V1}+source.{'a' * 40}.{'1' * 16}.profile.{'c' * 16}"
SOURCE_PROFILE_V1_SHA1 = f"{CATALOG_V1}+source.{'0' * 39}1.{'0' * 15}2.profile.{'d' * 16}"
SOURCE_PROFILE_V1_SHA256 = f"{CATALOG_V1}+source.{'0' * 63}1.{'0' * 15}2.profile.{'d' * 16}"
STANDALONE_PROFILE_V1 = f"{CATALOG_V1}.profile.{'e' * 16}"
REPAIRED_STANDALONE_PROFILE_V1 = f"{STANDALONE_PROFILE_V1}.repair.{'f' * 32}"
REPAIR_V1 = f"{CATALOG_V1}+repair.{'b' * 32}"


def _write_usable_slot(root: Path, logical_version: str) -> None:
    rel_py = Path("Scripts", "python.exe") if os.name == "nt" else Path("bin", "python")
    slot = root / "versions" / logical_version
    (slot / ".venv" / rel_py).parent.mkdir(parents=True, exist_ok=True)
    (slot / ".venv" / rel_py).touch()
    (slot / ".install-complete.json").write_text(
        json.dumps({"version": logical_version}), encoding="utf-8",
    )


def _health(
    version: str | None = CATALOG_V1,
    *,
    protocol_version: int | None = HTTP_PROTOCOL_VERSION,
    min_protocol_version: int | None = HTTP_PROTOCOL_MIN_SUPPORTED,
    slot_active_version: str | None = None,
    slot_role: str | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"status": "ok", "service": "agent-bridge", "ready": True}
    if version is not None:
        body["version"] = version
    if protocol_version is not None:
        body["protocol_version"] = protocol_version
    if min_protocol_version is not None:
        body["min_protocol_version"] = min_protocol_version
    if slot_active_version is not None or slot_role is not None:
        body["slot"] = {
            "pid": 1234,
            "role": slot_role or "active",
            "active": {"version": slot_active_version} if slot_active_version is not None else None,
            "previous": None,
        }
    return body


def _status_args(*, as_json: bool = False, probe: bool = False) -> argparse.Namespace:
    return argparse.Namespace(
        json=as_json,
        session_id=None,
        full=False,
        recovery_operation=None,
        worktree_writer=False,
        _service_status_probe=probe,
    )


def test_known_match_catalog_and_source_profile_builds_yield_no_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    for version, expected_label in (
        (CATALOG_V1, "unqualified"),
        (SOURCE_PROFILE_V1, "source_profile"),
    ):
        root = tmp_path / expected_label
        _write_usable_slot(root, version)
        (root / "current-version").write_text(version, encoding="utf-8")

        class _Client:
            _base = "http://127.0.0.1:54321"
            _forwarded_endpoint = None

            def health(self) -> dict[str, Any]:
                return _health(version, slot_active_version=version)

        monkeypatch.setenv(INSTALL_DIR_ENV, str(root))
        monkeypatch.setattr(agent_bridge, "__version__", version)
        monkeypatch.setattr(m, "_get_client", lambda **_kw: _Client())

        m._cmd_status(_status_args(as_json=True))
        payload = json.loads(capsys.readouterr().out)
        identity = payload["serving_identity"]
        assert identity["schema"] == "agent-bridge.serving-identity"
        assert identity["version"] == 1
        assert identity["verdict"] == "match"
        assert identity["reasons"] == []
        assert identity["serving"]["version"] == version
        assert identity["serving"]["build_label"] == expected_label
        assert identity["selected"]["version"] == version
        assert identity["selected"]["build_label"] == expected_label
        assert identity["selected"]["source"] == "current-version"
        assert identity["comparisons"]["selected"]["status"] == "match"
        assert identity["return_path"] is None

        m._cmd_status(_status_args(as_json=False))
        text = capsys.readouterr().out
        assert "[OK] agent-bridge is running" in text
        assert f"Serving:  {version}" in text
        assert f"Selected: {version}" in text
        assert "[match]" in text
        assert "[WARN]" not in text


def test_known_match_survives_synthetic_incomparable_client_version(tmp_path: Path) -> None:
    _write_usable_slot(tmp_path, CATALOG_V1)
    (tmp_path / "current-version").write_text(CATALOG_V1, encoding="utf-8")
    identity = evaluate_serving_identity(
        _health(CATALOG_V1, slot_active_version=CATALOG_V1),
        base="http://127.0.0.1:54321",
        client_version="0.0.synthetic",
        install_root=tmp_path,
    )
    assert identity["comparisons"]["selected"]["status"] == "match"
    assert identity["comparisons"]["client"]["status"] == "unknown"
    assert identity["verdict"] == "match"
    assert identity["return_path"] is None


def test_known_mismatch_source_profile_serving_vs_catalog_selected_reports_return_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    _write_usable_slot(tmp_path, CATALOG_V2)
    (tmp_path / "current-version").write_text(CATALOG_V2, encoding="utf-8")

    class _Client:
        _base = "http://127.0.0.1:54321"
        _forwarded_endpoint = None

        def health(self) -> dict[str, Any]:
            return _health(SOURCE_PROFILE_V1, slot_active_version=SOURCE_PROFILE_V1)

    monkeypatch.setenv(INSTALL_DIR_ENV, str(tmp_path))
    monkeypatch.setattr(agent_bridge, "__version__", CATALOG_V2)
    monkeypatch.setattr(m, "_get_client", lambda **_kw: _Client())

    m._cmd_status(_status_args(as_json=True))
    payload = json.loads(capsys.readouterr().out)
    identity = payload["serving_identity"]
    assert identity["verdict"] == "mismatch"
    assert identity["serving"]["version"] == SOURCE_PROFILE_V1
    assert identity["serving"]["build_label"] == "source_profile"
    assert identity["selected"]["version"] == CATALOG_V2
    assert identity["selected"]["build_label"] == "unqualified"
    assert "serving_older_than_selected" in identity["reasons"]
    assert identity["return_path"] is not None
    assert "worktree-manager update" in identity["return_path"]["summary"]

    m._cmd_status(_status_args(as_json=False))
    text = capsys.readouterr().out
    assert SOURCE_PROFILE_V1 in text
    assert CATALOG_V2 in text
    assert "[mismatch" in text
    assert "[WARN] Daemon version skew:" in text
    assert "worktree-manager update" in text


def test_same_package_source_vs_catalog_and_opaque_hash_zeroes_are_mismatches(
    tmp_path: Path,
) -> None:
    _write_usable_slot(tmp_path, CATALOG_V1)
    (tmp_path / "current-version").write_text(CATALOG_V1, encoding="utf-8")
    source_vs_catalog = evaluate_serving_identity(
        _health(SOURCE_PROFILE_V1),
        base="http://127.0.0.1:54321",
        client_version=CATALOG_V1,
        install_root=tmp_path,
    )
    assert source_vs_catalog["verdict"] == "mismatch"
    assert source_vs_catalog["comparisons"]["selected"]["relation"] == "different_build"
    assert "serving_source_build_differs_from_selected" in source_vs_catalog["reasons"]

    # Distinct hex strings (40-char SHA-1 vs 64-char SHA-256) that normalize to
    # the same integer under PEP 440 numeric parsing must NOT match.
    root2 = tmp_path / "zeroes"
    _write_usable_slot(root2, SOURCE_PROFILE_V1_SHA256)
    (root2 / "current-version").write_text(SOURCE_PROFILE_V1_SHA256, encoding="utf-8")
    hash_diff = evaluate_serving_identity(
        _health(SOURCE_PROFILE_V1_SHA1),
        base="http://127.0.0.1:54321",
        client_version=SOURCE_PROFILE_V1_SHA256,
        install_root=root2,
    )
    assert hash_diff["verdict"] == "mismatch"
    assert hash_diff["comparisons"]["selected"]["relation"] == "different_build"


def test_routed_active_slot_mismatch_and_passive_candidate_distinction(tmp_path: Path) -> None:
    # Active/unknown responder whose running version differs from slot.active.version.
    active_diff = evaluate_serving_identity(
        _health(SOURCE_V1, slot_active_version=CATALOG_V1, slot_role="active"),
        base="http://127.0.0.1:54321",
        client_version=CATALOG_V1,
        install_root=tmp_path,
    )
    assert active_diff["verdict"] == "mismatch"
    assert active_diff["comparisons"]["routed_active"]["status"] == "mismatch"
    assert "serving_differs_from_routed_active_slot" in active_diff["reasons"]

    # Passive responder must NEVER recommend another restart — even when
    # slot.active matches serving or is unavailable, or when selected/client
    # have already moved to the newer build.
    _write_usable_slot(tmp_path, CATALOG_V2)
    (tmp_path / "current-version").write_text(CATALOG_V2, encoding="utf-8")
    slot_dir = tmp_path / "versions" / CATALOG_V2
    for routed_ver, expect_routed_reason in (
        (CATALOG_V2, True),
        (CATALOG_V1, False),
        (None, False),
    ):
        passive_diff = evaluate_serving_identity(
            _health(CATALOG_V1, slot_active_version=routed_ver, slot_role="passive"),
            base="http://127.0.0.1:54321",
            client_version=CATALOG_V2,
            install_root=tmp_path,
            cli_prefix=slot_dir / ".venv",
            cli_module_path=slot_dir / ".venv" / "lib" / "agent_bridge" / "daemon_skew.py",
        )
        assert passive_diff["verdict"] == "mismatch"
        if expect_routed_reason:
            assert "serving_passive_differs_from_routed_active_slot" in passive_diff["reasons"]
        assert passive_diff["return_path"] is not None
        assert passive_diff["return_path"]["command"] is None
        assert "service restart" not in (passive_diff["return_path"].get("summary") or "")
        assert "service status" in (passive_diff["return_path"].get("summary") or "")


def test_cli_skew_stays_separate_from_deployment_verdict(tmp_path: Path) -> None:
    # 1. Exact serving == selected source-profile match stays verdict="match"
    # even when invoked from a different catalog CLI binary.
    matched_root = tmp_path / "matched"
    _write_usable_slot(matched_root, SOURCE_PROFILE_V1)
    (matched_root / "current-version").write_text(SOURCE_PROFILE_V1, encoding="utf-8")
    matched = evaluate_serving_identity(
        _health(SOURCE_PROFILE_V1, slot_active_version=SOURCE_PROFILE_V1),
        base="http://127.0.0.1:54321",
        client_version=CATALOG_V1,
        install_root=matched_root,
    )
    assert matched["verdict"] == "match"
    assert matched["comparisons"]["selected"]["status"] == "match"
    assert matched["comparisons"]["client"]["status"] == "mismatch"
    assert matched["return_path"] is None

    # 2. Unavailable local selection stays verdict="unknown" even when the CLI
    # differs from the serving source-profile daemon, and never recommends restart
    # in either JSON or text output.
    empty_root = tmp_path / "empty"
    empty_root.mkdir()
    unknown_sel = evaluate_serving_identity(
        _health(SOURCE_PROFILE_V1, slot_active_version=SOURCE_PROFILE_V1),
        base="http://127.0.0.1:54321",
        client_version=CATALOG_V1,
        install_root=empty_root,
    )
    assert unknown_sel["verdict"] == "unknown"
    assert unknown_sel["comparisons"]["selected"]["status"] == "unknown"
    assert unknown_sel["comparisons"]["client"]["status"] == "mismatch"
    assert unknown_sel["return_path"] is None

    from agent_bridge.daemon_skew import format_status_skew_warning

    warn_text = format_status_skew_warning(
        _health(SOURCE_PROFILE_V1, slot_active_version=SOURCE_PROFILE_V1),
        base="http://127.0.0.1:54321",
        client_version=CATALOG_V1,
        install_root=empty_root,
    )
    assert warn_text is not None
    assert "worktree-manager update" in warn_text
    assert "agent-bridge service restart" not in warn_text


def test_orphaned_current_version_without_backing_slot_is_unknown(tmp_path: Path) -> None:
    # No versions/ directory at all -> marker alone cannot prove a match.
    (tmp_path / "current-version").write_text(CATALOG_V1, encoding="utf-8")
    identity = evaluate_serving_identity(
        _health(CATALOG_V1, slot_active_version=CATALOG_V1),
        base="http://127.0.0.1:54321",
        client_version=CATALOG_V1,
        install_root=tmp_path,
    )
    assert identity["verdict"] == "unknown"
    assert identity["selected"]["version"] is None
    assert identity["selected"]["source"] == "unusable"
    assert "selected_slot_unusable" in identity["reasons"]


def test_unverified_cli_return_path_uses_owner_update_not_unsafe_restart(tmp_path: Path) -> None:
    _write_usable_slot(tmp_path, CATALOG_V2)
    (tmp_path / "current-version").write_text(CATALOG_V2, encoding="utf-8")
    slot_dir = tmp_path / "versions" / CATALOG_V2

    # 1. Executing CLI is on an older version -> owner update, never restart.
    older_cli = evaluate_serving_identity(
        _health(SOURCE_PROFILE_V1),
        base="http://127.0.0.1:54321",
        client_version=SOURCE_PROFILE_V1,
        install_root=tmp_path,
    )
    assert older_cli["verdict"] == "mismatch"
    assert older_cli["return_path"] is not None
    assert older_cli["return_path"]["owner"] == "worktree-manager"
    assert older_cli["return_path"]["command"] == "worktree-manager update"

    # 2. Same-version foreign venv or editable checkout (even with AGENT_BRIDGE_INSTALL_DIR
    # pointing at tmp_path) -> must NOT recommend `service restart`.
    foreign_venv = tmp_path / "foreign-venv"
    foreign_checkout = tmp_path / "checkout" / "agent_bridge" / "daemon_skew.py"
    foreign_cli = evaluate_serving_identity(
        _health(SOURCE_PROFILE_V1),
        base="http://127.0.0.1:54321",
        client_version=CATALOG_V2,
        install_root=tmp_path,
        cli_prefix=foreign_venv,
        cli_module_path=foreign_checkout,
    )
    assert foreign_cli["verdict"] == "mismatch"
    assert foreign_cli["return_path"] is not None
    assert foreign_cli["return_path"]["owner"] == "worktree-manager"
    assert foreign_cli["return_path"]["command"] == "worktree-manager update"
    assert "service restart" not in foreign_cli["return_path"]["summary"]

    # 3. Same-version CLI verified inside the selected slot -> may recommend `service restart`.
    verified_cli = evaluate_serving_identity(
        _health(SOURCE_PROFILE_V1),
        base="http://127.0.0.1:54321",
        client_version=CATALOG_V2,
        install_root=tmp_path,
        cli_prefix=slot_dir / ".venv",
        cli_module_path=slot_dir / ".venv" / "lib" / "agent_bridge" / "daemon_skew.py",
    )
    assert verified_cli["verdict"] == "mismatch"
    assert verified_cli["return_path"] is not None
    assert verified_cli["return_path"]["owner"] == "agent-bridge"
    assert verified_cli["return_path"]["command"] == "agent-bridge service restart"


def test_unknown_cases_never_mistake_source_profile_label_for_deployment_proof(
    tmp_path: Path,
) -> None:
    # 1. Source-profile label with unavailable local selection (empty root / no current-version).
    no_selection = evaluate_serving_identity(
        _health(SOURCE_PROFILE_V1, slot_active_version=SOURCE_PROFILE_V1),
        base="http://127.0.0.1:54321",
        client_version=SOURCE_PROFILE_V1,
        install_root=tmp_path,
    )
    assert no_selection["verdict"] == "unknown"
    assert no_selection["serving"]["build_label"] == "source_profile"
    assert no_selection["selected"]["version"] is None
    assert "selected_slot_unavailable" in no_selection["reasons"]
    assert no_selection["return_path"] is None

    # 2. Forwarded / remote source-profile daemon: local selected slot does not apply.
    _write_usable_slot(tmp_path, CATALOG_V2)
    (tmp_path / "current-version").write_text(CATALOG_V2, encoding="utf-8")
    forwarded = evaluate_serving_identity(
        _health(SOURCE_PROFILE_V1),
        base="http://127.0.0.1:54321",
        forwarded=True,
        client_version=SOURCE_PROFILE_V1,
        install_root=tmp_path,
    )
    assert forwarded["verdict"] == "unknown"
    assert forwarded["selected"]["source"] == "unavailable_non_local"
    assert "selected_slot_unavailable_non_local" in forwarded["reasons"]

    # 3. Missing serving version & missing protocol version -> unknown (never compatible).
    missing_serving = evaluate_serving_identity(
        {"service": "agent-bridge", "ready": True},
        base="http://127.0.0.1:54321",
        client_version=CATALOG_V1,
        install_root=tmp_path,
    )
    assert missing_serving["verdict"] == "unknown"
    assert "serving_version_missing" in missing_serving["reasons"]
    assert missing_serving["comparisons"]["protocol"]["status"] == "unknown"

    # 4. Two identical unparseable strings remain incomparable -> unknown.
    unparseable_root = tmp_path / "unparseable"
    _write_usable_slot(unparseable_root, "custom-dev-build")
    (unparseable_root / "current-version").write_text("custom-dev-build", encoding="utf-8")
    unparseable = evaluate_serving_identity(
        _health("custom-dev-build"),
        base="http://127.0.0.1:54321",
        client_version="custom-dev-build",
        install_root=unparseable_root,
    )
    assert unparseable["verdict"] == "unknown"
    assert unparseable["comparisons"]["selected"]["relation"] == "incomparable"

    # 5. Unusable current-version under versions/ with no usable LKG -> unknown.
    broken_root = tmp_path / "broken"
    (broken_root / "versions" / CATALOG_V2).mkdir(parents=True)
    (broken_root / "current-version").write_text(CATALOG_V2, encoding="utf-8")
    unusable = evaluate_serving_identity(
        _health(CATALOG_V1),
        base="http://127.0.0.1:54321",
        client_version=CATALOG_V1,
        install_root=broken_root,
    )
    assert unusable["verdict"] == "unknown"
    assert unusable["selected"]["version"] is None
    assert unusable["selected"]["source"] == "unusable"
    assert "selected_slot_unusable" in unusable["reasons"]

    # 6. Standalone profiled slot (plain or repaired) selected while /health
    # reports only bare package version -> unknown (`serving_profile_unconfirmed`).
    for subdir, slot_ver in (
        ("profiled", STANDALONE_PROFILE_V1),
        ("repaired-profiled", REPAIRED_STANDALONE_PROFILE_V1),
    ):
        profile_root = tmp_path / subdir
        _write_usable_slot(profile_root, slot_ver)
        (profile_root / "current-version").write_text(slot_ver, encoding="utf-8")
        bare_vs_profile = evaluate_serving_identity(
            _health(CATALOG_V1),
            base="http://127.0.0.1:54321",
            client_version=CATALOG_V1,
            install_root=profile_root,
        )
        assert bare_vs_profile["verdict"] == "unknown"
        assert bare_vs_profile["selected"]["build_label"] == "profile"
        assert "serving_profile_unconfirmed" in bare_vs_profile["reasons"]
        assert bare_vs_profile["return_path"] is None


def test_json_service_status_emits_single_valid_json_document_and_overrides_health_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    _write_usable_slot(tmp_path, CATALOG_V1)
    (tmp_path / "current-version").write_text(CATALOG_V1, encoding="utf-8")
    ensure_calls: list[bool] = []

    class _Client:
        _base = "http://127.0.0.1:54321"
        _forwarded_endpoint = None

        def health(self) -> dict[str, Any]:
            body = _health(CATALOG_V1)
            body["serving_identity"] = {"spoofed": True}
            return body

    def _fake_get_client(**kwargs: Any) -> _Client:
        ensure_calls.append(bool(kwargs.get("ensure", True)))
        return _Client()

    monkeypatch.setenv(INSTALL_DIR_ENV, str(tmp_path))
    monkeypatch.setattr(agent_bridge, "__version__", CATALOG_V1)
    monkeypatch.setattr(m, "_get_client", _fake_get_client)
    monkeypatch.setattr(m, "_service_pid", lambda: 4242)
    monkeypatch.setattr(m, "_service_port", lambda: 54321)
    monkeypatch.setattr(m, "_print_reconcile_status", lambda: print("SHOULD NOT PRINT"))

    m.main(["--json", "service", "status"])
    raw = capsys.readouterr().out
    doc = json.loads(raw)
    assert ensure_calls == [False]
    assert doc["serving_identity"]["verdict"] == "match"
    assert "spoofed" not in doc["serving_identity"]
    assert "PID:" not in raw
    assert "SHOULD NOT PRINT" not in raw

    # Direct status_json_payload helper never mutates caller's dict.
    original = _health(CATALOG_V1)
    enriched = status_json_payload(original, base="http://127.0.0.1:54321", install_root=tmp_path)
    assert "serving_identity" not in original
    assert enriched["serving_identity"]["verdict"] == "match"


@pytest.mark.asyncio
async def test_fleet_view_reports_per_peer_version_and_capability_mismatch_in_json_and_text(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    async def remote(host: str) -> dict[str, Any]:
        if host == "legacy-op-host":
            raise RemoteBridgeError(501, "unsupported_operation", "older carrier")
        if host == "legacy-proto-host":
            raise RemoteBridgeError(
                426,
                "unsupported_version",
                "older bridge",
                details={"required_version": 20, "hosting_version": 12},
            )
        if host == "no-activity-host":
            return {
                "version": 1,
                "identity_version": 2,
                "host": host,
                "complete": True,
                "sources": {"live": {"availability": "available"}},
                "bridges": [],
            }
        return {
            "version": 1,
            "identity_version": 2,
            "activity_version": 1,
            "activity_complete": True,
            "host": host,
            "complete": True,
            "sources": {"live": {"availability": "available"}},
            "bridges": [],
        }

    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                resolver=SimpleNamespace(_local_machine=None),
                remote_operations=SimpleNamespace(bridge_inventory=remote),
            )
        )
    )
    active_report = await fleet_inventory(
        request,
        ["healthy-host", "legacy-op-host", "legacy-proto-host", "no-activity-host"],
        active=True,
        coverage=True,
    )
    assert active_report["unreachable_hosts"] == {}
    hosts = active_report["sources"]["hosts"]
    assert hosts["legacy-op-host"]["peer_mismatch"] == {
        "kind": "version_or_capability",
        "reason": "unsupported_operation",
    }
    assert hosts["legacy-proto-host"]["peer_mismatch"] == {
        "kind": "version_or_capability",
        "reason": "unsupported_version",
        "required_version": 20,
        "hosting_version": 12,
    }
    assert hosts["no-activity-host"]["peer_mismatch"] == {
        "kind": "capability",
        "missing_capabilities": ["bridge_activity"],
    }
    assert "peer_mismatch" not in hosts["healthy-host"]

    # Non-active listing must NOT warn about missing bridge_activity.
    plain_report = await fleet_inventory(
        request, ["healthy-host", "no-activity-host"], active=False, coverage=True,
    )
    assert "peer_mismatch" not in plain_report["sources"]["hosts"]["no-activity-host"]

    # CLI rendering prints explicit per-peer mismatch warnings to stderr.
    class _FakeClient:
        def list_bridges(self, **_kw: Any) -> dict[str, Any]:
            return active_report

    monkeypatch.setattr(m, "_get_client", lambda **_kw: _FakeClient())
    bridge_listing_cli.command(
        argparse.Namespace(
            json=False,
            all_projects=True,
            project=None,
            machine=None,
            namespace=None,
            status=None,
            live=False,
            active=True,
            fleet=True,
            hosts=None,
            excluded_hosts=None,
            archived=False,
            worktree_id=None,
        )
    )
    err = capsys.readouterr().err
    assert "legacy-op-host" in err and "unsupported_operation" in err
    assert "legacy-proto-host" in err and "unsupported_version" in err and "12" in err and "20" in err
    assert "no-activity-host" in err and "bridge_activity" in err
    assert "healthy-host" not in err


@pytest.mark.asyncio
async def test_fleet_view_preserves_http_426_refusal_through_real_read_observation() -> None:
    from agent_bridge.client import BridgeClient
    from agent_bridge.remote_observation import read_observation

    old_client = BridgeClient("http://127.0.0.1:54321", "tok")
    old_client._request = lambda method, path, *a, **k: {  # type: ignore[method-assign]
        "version": "0.9.59-dev1",
        "protocol_version": HTTP_PROTOCOL_VERSION,
        "min_protocol_version": 1,
        "capabilities": {},
    }

    async def remote(host: str) -> dict[str, Any]:
        return await read_observation("bridge.inventory", {}, lambda: old_client)

    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                resolver=SimpleNamespace(_local_machine=None),
                remote_operations=SimpleNamespace(bridge_inventory=remote),
            )
        )
    )
    result = await fleet_inventory(request, ["old-daemon-host"], coverage=True)
    assert result["unreachable_hosts"] == {}
    host_info = result["sources"]["hosts"]["old-daemon-host"]
    assert host_info["reason"] == "unsupported_version"
    assert host_info["peer_mismatch"] == {
        "kind": "version_or_capability",
        "reason": "unsupported_version",
    }
