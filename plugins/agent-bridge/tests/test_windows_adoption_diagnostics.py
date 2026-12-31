"""Focused tests for Bridge relaunch-selection and adoption diagnostics (#6389 Windows slice)."""

from __future__ import annotations

import json
from argparse import Namespace
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, Mock

import pytest
from zdd import diagnostics, process_exit

import agent_bridge
from agent_bridge import adoption_diagnostics as diag
from agent_bridge import serving_reconcile as reconcile
from agent_bridge import venue_cli
from agent_bridge.daemon_skew import evaluate_serving_identity, status_json_payload
from agent_bridge.install_paths import CONFIG_DIR_ENV, INSTALL_DIR_ENV
from agent_bridge.protocol import HTTP_PROTOCOL_MIN_SUPPORTED, HTTP_PROTOCOL_VERSION


class _FakeWinreg:
    HKEY_CURRENT_USER = 1
    KEY_READ = 1
    REG_SZ = 1
    REG_BINARY = 3

    def __init__(self) -> None:
        self.keys: dict[str, dict[str, tuple[Any, int]]] = {}

    class _Handle:
        def __init__(self, store: dict[str, tuple[Any, int]]) -> None:
            self.store = store

        def __enter__(self) -> _FakeWinreg._Handle:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    def OpenKey(self, _hive: int, path: str, _res: int, _access: int) -> _FakeWinreg._Handle:
        if path not in self.keys:
            raise FileNotFoundError(path)
        return self._Handle(self.keys[path])

    def EnumValue(self, handle: _FakeWinreg._Handle, index: int) -> tuple[str, Any, int]:
        items = list(handle.store.items())
        if index >= len(items):
            raise OSError("no more values")
        name, (data, kind) = items[index]
        return name, data, kind


def _make_windows_new_bridge_root(
    tmp_path: Path,
    version: str = "0.25.25-dev1",
    *,
    register_run: bool = True,
    approved_bytes: bytes | None = None,
    write_logon: bool = True,
) -> tuple[Path, _FakeWinreg]:
    suite = tmp_path / ".copilot-extensions"
    root = suite / "apps" / "agent-bridge"
    slot = root / "versions" / version
    py = slot / ".venv" / "Scripts" / "python.exe"
    py.parent.mkdir(parents=True, exist_ok=True)
    py.write_bytes(b"fake-python")
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    (root / "current-version").write_text(version + "\n", encoding="utf-8")
    (root / "last-known-good").write_text(version + "\n", encoding="utf-8")
    (slot / ".install-complete.json").write_text(
        json.dumps({"version": version, "completed_at": "2026-12-30T00:00:00Z", "pid": 1}),
        encoding="utf-8",
    )
    (slot / "install-success.json").write_text(
        json.dumps({"state": "installed", "version": version}, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    script = root / "logon.ps1"
    if write_logon:
        script.write_bytes(diag._CANONICAL_WINDOWS_BRIDGE_LOGON_BYTES)
    reg = _FakeWinreg()
    if register_run:
        cmd = (
            "conhost.exe --headless powershell.exe -NoProfile -ExecutionPolicy Bypass "
            f'-WindowStyle Hidden -File "{script}"'
        )
        reg.keys[diag._RUN_KEY] = {diag._BRIDGE_RUN_NAME: (cmd, _FakeWinreg.REG_SZ)}
    if approved_bytes is not None:
        reg.keys[diag._APPROVED_KEY] = {
            diag._BRIDGE_RUN_NAME.upper(): (approved_bytes, _FakeWinreg.REG_BINARY),
        }
    return root, reg


def _mock_live_predecessor(
    root: Path, monkeypatch: pytest.MonkeyPatch, *, running_version: str,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "bind": "127.0.0.1", "port": 9011, "pid": 1234, "generation": 126,
        "version": running_version, "process_start_time": "123456",
    }
    (root / "active.json").write_text(json.dumps({"active": row}), encoding="utf-8")
    health: dict[str, Any] = {
        "status": "ok", "service": "agent-bridge", "ready": True,
        "version": running_version, "protocol_version": HTTP_PROTOCOL_VERSION,
        "draining": False,
        "slot": {"pid": row["pid"], "role": "active", "active": row.copy()},
    }
    core = Mock()
    core._service_health_on_port.return_value = health
    core._pid_is_agent_bridge.return_value = True
    core._json_out.side_effect = lambda obj: print(json.dumps(obj))
    monkeypatch.setattr(reconcile, "_core", lambda: core)
    monkeypatch.setattr(diagnostics, "process_start_time", lambda _pid: "123456")
    reference = MagicMock(pid=row["pid"], start_time="123456")
    reference.__enter__.return_value = reference
    reference.__exit__.return_value = None
    reference.wait.return_value = False
    monkeypatch.setattr(process_exit, "open_process", Mock(return_value=reference))
    return row


def test_relaunch_selection_windows_new_footprint_distinguishes_registry_states(
    tmp_path: Path,
) -> None:
    root, reg = _make_windows_new_bridge_root(tmp_path)
    info = diag.inspect_relaunch_selection(
        root, is_local=True, platform_name="win32", registry=reg, enforce_length_limit=False,
    )
    assert info["status"] == "configured"
    assert info["install_valid"] is True
    assert info["selected_version"] == "0.25.25-dev1"
    assert info["slot"]["install_success_matches"] is True
    assert info["launcher"]["enabled"] is True
    assert info["launcher"]["task_scheduler_inspected"] is False
    assert info["launcher"]["legacy_task_policy"] == "superseded-when-disabled"

    # Case-insensitive StartupApproved disabled entry reports disabled-by-operator,
    # keeping install_valid distinct from adoption eligibility.
    root_dis, reg_dis = _make_windows_new_bridge_root(
        tmp_path / "dis", approved_bytes=b"\x03" + b"\x00" * 11,
    )
    dis_info = diag.inspect_relaunch_selection(
        root_dis, is_local=True, platform_name="win32", registry=reg_dis,
        enforce_length_limit=False,
    )
    assert dis_info["status"] == "disabled-by-operator"
    assert dis_info["install_valid"] is True
    assert dis_info["launcher"]["enabled"] is False
    dis_adopt = diag.evaluate_adoption(
        relaunch=dis_info, live_state="serving", live_version="0.25.24-dev1",
    )
    assert dis_adopt["state"] == "unknown"
    assert dis_adopt["reason"] == "relaunch_launcher_disabled"

    # Malformed StartupApproved entry fails closed (install_valid=None, status=unknown).
    root_bad, reg_bad = _make_windows_new_bridge_root(
        tmp_path / "bad", approved_bytes=b"\x04\x00",
    )
    bad_info = diag.inspect_relaunch_selection(
        root_bad, is_local=True, platform_name="win32", registry=reg_bad,
        enforce_length_limit=False,
    )
    assert bad_info["status"] == "unknown"
    assert bad_info["install_valid"] is None

    # Missing install-success.json receipt on apps/agent-bridge cannot affirm install_valid.
    root_norec, reg_norec = _make_windows_new_bridge_root(tmp_path / "norec")
    (root_norec / "versions" / "0.25.25-dev1" / "install-success.json").unlink()
    norec_info = diag.inspect_relaunch_selection(
        root_norec, is_local=True, platform_name="win32", registry=reg_norec,
        enforce_length_limit=False,
    )
    assert norec_info["status"] == "install-receipt-missing"
    assert norec_info["install_valid"] is False
    norec_adopt = diag.evaluate_adoption(
        relaunch=norec_info, live_state="serving", live_version="0.25.24-dev1",
    )
    assert norec_adopt["state"] == "unknown"

    # Malformed install-footprint (lone CR) is rejected byte-for-byte.
    root_cr, reg_cr = _make_windows_new_bridge_root(tmp_path / "cr")
    (root_cr.parent.parent / "install-footprint").write_bytes(b"new\r")
    cr_info = diag.inspect_relaunch_selection(
        root_cr, is_local=True, platform_name="win32", registry=reg_cr,
        enforce_length_limit=False,
    )
    assert cr_info["launcher"]["footprint_selector"] == "invalid"
    assert cr_info["status"] == "footprint-not-new"
    assert cr_info["install_valid"] is False

    # Missing Run entry reports launcher-missing and install_valid=False.
    root_miss, reg_miss = _make_windows_new_bridge_root(tmp_path / "miss", register_run=False)
    miss_info = diag.inspect_relaunch_selection(
        root_miss, is_local=True, platform_name="win32", registry=reg_miss,
        enforce_length_limit=False,
    )
    assert miss_info["status"] == "launcher-missing"
    assert miss_info["install_valid"] is False

    # A no-op script carrying the marker and command strings in comments must be rejected.
    root_noop, reg_noop = _make_windows_new_bridge_root(tmp_path / "noop")
    (root_noop / "logon.ps1").write_bytes(
        b"# copilot-extensions-new-footprint-logon: 1\n"
        b"# 'agent_bridge' '__source-start'\n"
        b"exit 0\n"
    )
    noop_info = diag.inspect_relaunch_selection(
        root_noop, is_local=True, platform_name="win32", registry=reg_noop,
        enforce_length_limit=False,
    )
    assert noop_info["launcher"]["script_state"] == "content-mismatch"
    assert noop_info["status"] == "script-invalid"
    assert noop_info["install_valid"] is False
    noop_adopt = diag.evaluate_adoption(
        relaunch=noop_info, live_state="serving", live_version="0.25.24-dev1",
    )
    assert noop_adopt["state"] == "unknown"

    # A Run command exceeding Windows' 260 UTF-16 code-unit limit is rejected.
    deep_base = tmp_path / ("a" * 60) / ("b" * 60) / ("c" * 60)
    root_long, reg_long = _make_windows_new_bridge_root(deep_base)
    long_info = diag.inspect_relaunch_selection(
        root_long, is_local=True, platform_name="win32", registry=reg_long,
        enforce_length_limit=True,
    )
    assert long_info["launcher"]["command_length_exceeded"] is True
    assert long_info["launcher"]["matches_expected_command"] is False
    assert long_info["status"] == "launcher-mismatch"
    assert long_info["install_valid"] is False

    # Windows app-footprint logon.ps1 only resolves versions/<version>, never short slots (~s-...).
    root_short, reg_short = _make_windows_new_bridge_root(tmp_path / "short")
    short_dir = root_short / "versions" / "~s-1234567890abcdef"
    (root_short / "versions" / "0.25.25-dev1").rename(short_dir)
    short_info = diag.inspect_relaunch_selection(
        root_short, is_local=True, platform_name="win32", registry=reg_short,
        enforce_length_limit=False,
    )
    assert short_info["status"] == "slot-unusable"
    assert short_info["install_valid"] is False


def test_probe_adoption_reports_valid_install_with_serving_predecessor_as_deferred(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    root, reg = _make_windows_new_bridge_root(tmp_path, version="0.25.25-dev1")
    _mock_live_predecessor(root, monkeypatch, running_version="0.25.24-dev1")
    monkeypatch.setenv(INSTALL_DIR_ENV, str(root))
    monkeypatch.setenv(CONFIG_DIR_ENV, str(root))
    monkeypatch.setattr(agent_bridge, "__version__", "0.25.25-dev1")
    monkeypatch.setattr(
        diag, "inspect_relaunch_selection",
        lambda **kw: _orig_inspect(
            root, is_local=True, platform_name="win32", registry=reg, enforce_length_limit=False,
        ),
    )
    deploy = Mock(side_effect=AssertionError("read-only adoption probe must not deploy"))
    monkeypatch.setattr(venue_cli, "_cmd_deploy", deploy)

    with pytest.raises(SystemExit) as result:
        reconcile.reconcile_serving(Namespace(
            force=False, recover=False, json=True, probe_serving=True, probe_adoption=True,
        ))
    assert result.value.code == 10
    deploy.assert_not_called()
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["serving_reconcile"] == "older"
    assert payload["relaunch_selection"]["status"] == "configured"
    assert payload["relaunch_selection"]["install_valid"] is True
    assert payload["live_serving"] == {
        "state": "serving", "version": "0.25.24-dev1", "pid": 1234,
        "generation": 126, "protocol_version": HTTP_PROTOCOL_VERSION,
    }
    assert payload["adoption"]["state"] == "deferred"
    assert payload["adoption"]["reason"] == "predecessor_still_serving"
    assert payload["adoption"]["install_valid"] is True
    # Running from the test checkout (not inside the selected slot) routes through worktree-manager.
    assert payload["adoption"]["owner_action"] == "worktree-manager update"


_orig_inspect = diag.inspect_relaunch_selection


def test_probe_adoption_compares_against_selected_target_not_incidental_cli_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    root, reg = _make_windows_new_bridge_root(tmp_path, version="0.25.25-dev1")
    _mock_live_predecessor(root, monkeypatch, running_version="0.25.24-dev1")
    monkeypatch.setenv(INSTALL_DIR_ENV, str(root))
    monkeypatch.setenv(CONFIG_DIR_ENV, str(root))
    # Even when an older CLI (__version__ < serving < selected) executes the probe,
    # adoption compares live serving against the verified installed selected slot (0.25.25-dev1)
    # and routes recovery through worktree-manager update rather than the stale CLI.
    monkeypatch.setattr(agent_bridge, "__version__", "0.24.0-dev1")
    monkeypatch.setattr(
        diag, "inspect_relaunch_selection",
        lambda **kw: _orig_inspect(
            root, is_local=True, platform_name="win32", registry=reg, enforce_length_limit=False,
        ),
    )

    with pytest.raises(SystemExit) as result:
        reconcile.reconcile_serving(Namespace(
            force=False, recover=False, json=True, probe_serving=True, probe_adoption=True,
        ))
    assert result.value.code == 10
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["serving_reconcile"] == "older"
    assert payload["adoption"]["state"] == "deferred"
    assert payload["adoption"]["reason"] == "predecessor_still_serving"
    assert payload["adoption"]["owner_action"] == "worktree-manager update"


def test_probe_adoption_handles_standalone_profile_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    profile_ver = "0.25.25-dev1.profile.aaaaaaaaaaaaaaaa"
    root, reg = _make_windows_new_bridge_root(tmp_path, version=profile_ver)
    _mock_live_predecessor(root, monkeypatch, running_version="0.25.24-dev1")
    monkeypatch.setenv(INSTALL_DIR_ENV, str(root))
    monkeypatch.setenv(CONFIG_DIR_ENV, str(root))
    monkeypatch.setattr(agent_bridge, "__version__", "0.25.25-dev1")
    monkeypatch.setattr(
        diag, "inspect_relaunch_selection",
        lambda **kw: _orig_inspect(
            root, is_local=True, platform_name="win32", registry=reg, enforce_length_limit=False,
        ),
    )

    # Older serving daemon against standalone profile target -> deferred (exit 10).
    with pytest.raises(SystemExit) as result:
        reconcile.reconcile_serving(Namespace(
            force=False, recover=False, json=True, probe_serving=True, probe_adoption=True,
        ))
    assert result.value.code == 10
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["serving_reconcile"] == "older"
    assert payload["adoption"]["state"] == "deferred"

    # Bare same-version serving against standalone profile target -> profile_unconfirmed (unknown).
    _mock_live_predecessor(root, monkeypatch, running_version="0.25.25-dev1")
    with pytest.raises(SystemExit) as bare_res:
        reconcile.reconcile_serving(Namespace(
            force=False, recover=False, json=True, probe_serving=True, probe_adoption=True,
        ))
    assert bare_res.value.code == 1
    bare_payload = json.loads(capsys.readouterr().out)
    assert bare_payload["ok"] is False
    assert bare_payload["adoption"]["state"] == "unknown"
    assert bare_payload["adoption"]["reason"] == "serving_profile_unconfirmed"


def test_legacy_installation_accepts_usable_lkg_fallback(tmp_path: Path) -> None:
    root = tmp_path / ".agent-bridge"
    lkg = root / "versions" / "0.25.24-dev1"
    py = lkg / ".venv" / "Scripts" / "python.exe"
    py.parent.mkdir(parents=True)
    py.write_bytes(b"fake-python")
    (lkg / ".install-complete.json").write_text(
        json.dumps({"version": "0.25.24-dev1", "completed_at": "2026-12-30T00:00:00Z", "pid": 1}),
        encoding="utf-8",
    )
    (root / "current-version").write_text("0.25.25-dev1\n", encoding="utf-8")
    (root / "last-known-good").write_text("0.25.24-dev1\n", encoding="utf-8")
    info = diag.inspect_relaunch_selection(root, is_local=True, platform_name="win32")
    assert info["effective_selector"] == "last-known-good"
    assert info["selected_version"] == "0.25.24-dev1"
    assert info["status"] == "slot-selected"
    assert info["install_valid"] is True
    adopt = diag.evaluate_adoption(relaunch=info, live_state="serving", live_version="0.25.24-dev1")
    assert adopt["state"] == "current"


@pytest.mark.parametrize(("route_body", "expected_state"), [
    (None, "inactive"),
    ('{"active":{"port":9011,"forwarded":true}}', "forwarded"),
])
def test_probe_adoption_distinguishes_inactive_and_forwarded_without_creating_dirs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    route_body: str | None,
    expected_state: str,
) -> None:
    root, reg = _make_windows_new_bridge_root(tmp_path, version="0.25.25-dev1")
    cfg = tmp_path / "missing-config-dir" if route_body is None else root
    if route_body is not None:
        (root / "active.json").write_text(route_body, encoding="utf-8")
    core = Mock()
    core._json_out.side_effect = lambda obj: print(json.dumps(obj))
    monkeypatch.setattr(reconcile, "_core", lambda: core)
    monkeypatch.setenv(INSTALL_DIR_ENV, str(root))
    monkeypatch.setenv(CONFIG_DIR_ENV, str(cfg))
    monkeypatch.setattr(
        diag, "inspect_relaunch_selection",
        lambda **kw: _orig_inspect(
            root, is_local=True, platform_name="win32", registry=reg, enforce_length_limit=False,
        ),
    )

    with pytest.raises(SystemExit) as result:
        reconcile.reconcile_serving(Namespace(
            force=False, recover=False, json=True, probe_serving=True, probe_adoption=True,
        ))
    assert result.value.code == 0
    if route_body is None:
        assert not cfg.exists()
    payload = json.loads(capsys.readouterr().out)
    assert payload["serving_reconcile"] == "inactive-or-forwarded"
    assert payload["live_serving"]["state"] == expected_state
    assert payload["adoption"]["state"] == expected_state
    assert payload["relaunch_selection"]["install_valid"] is True


def test_probe_adoption_preserves_relaunch_selection_on_retained_breadcrumb_and_newer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    root, reg = _make_windows_new_bridge_root(tmp_path, version="0.25.25-dev1")
    (root / "cutover.json").write_text(json.dumps({"phase": "switching"}), encoding="utf-8")
    core = Mock()
    core._json_out.side_effect = lambda obj: print(json.dumps(obj))
    monkeypatch.setattr(reconcile, "_core", lambda: core)
    monkeypatch.setenv(INSTALL_DIR_ENV, str(root))
    monkeypatch.setenv(CONFIG_DIR_ENV, str(root))
    monkeypatch.setattr(
        diag, "inspect_relaunch_selection",
        lambda **kw: _orig_inspect(
            root, is_local=True, platform_name="win32", registry=reg, enforce_length_limit=False,
        ),
    )

    with pytest.raises(SystemExit) as result:
        reconcile.reconcile_serving(Namespace(
            force=False, recover=False, json=True, probe_serving=True, probe_adoption=True,
        ))
    assert result.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["relaunch_selection"]["install_valid"] is True
    assert payload["live_serving"]["state"] == "unknown"
    assert payload["adoption"]["state"] == "unknown"
    assert payload["adoption"]["reason"] == "retained_cutover_evidence"
    assert payload["adoption"]["owner_action"] == "agent-bridge deploy --recover"

    # Serving newer than selected keeps live_serving.state="serving" and adoption.state="unknown".
    (root / "cutover.json").unlink()
    _mock_live_predecessor(root, monkeypatch, running_version="0.26.0-dev1")
    monkeypatch.setattr(agent_bridge, "__version__", "0.25.25-dev1")
    with pytest.raises(SystemExit) as newer_result:
        reconcile.reconcile_serving(Namespace(
            force=False, recover=False, json=True, probe_serving=True, probe_adoption=True,
        ))
    assert newer_result.value.code == 1
    newer_payload = json.loads(capsys.readouterr().out)
    assert newer_payload["live_serving"]["state"] == "serving"
    assert newer_payload["live_serving"]["version"] == "0.26.0-dev1"
    assert newer_payload["adoption"]["state"] == "unknown"
    assert newer_payload["adoption"]["reason"] == "serving_newer_than_selected"


def test_probe_adoption_cannot_enter_mutating_deploy() -> None:
    from agent_bridge.__main__ import build_parser

    args = build_parser().parse_args(["deploy", "--reconcile-serving", "--probe-adoption"])
    with pytest.raises(ValueError, match="read-only"):
        venue_cli._cmd_deploy(args)


def test_status_serving_identity_exposes_distinct_relaunch_and_adoption_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, reg = _make_windows_new_bridge_root(tmp_path, version="0.25.25-dev1")
    monkeypatch.setattr(
        diag, "inspect_relaunch_selection",
        lambda **kw: _orig_inspect(
            root, is_local=kw.get("is_local", True), platform_name="win32", registry=reg,
            enforce_length_limit=False,
        ),
    )
    # Predecessor still serving -> deferred adoption, install_valid=True, health preserved verbatim.
    health = {
        "service": "agent-bridge",
        "version": "0.25.24-dev1",
        "protocol_version": HTTP_PROTOCOL_VERSION,
        "min_protocol_version": HTTP_PROTOCOL_MIN_SUPPORTED,
        "ready": True,
        "slot": {"role": "active", "active": {"version": "0.25.24-dev1"}},
    }
    doc = status_json_payload(
        health, base="http://127.0.0.1:9280", client_version="0.25.25-dev1", install_root=root,
    )
    identity = doc.pop("serving_identity")
    assert doc == health
    assert identity["relaunch_selection"]["install_valid"] is True
    assert identity["adoption"]["state"] == "deferred"
    assert identity["adoption"]["reason"] == "predecessor_still_serving"

    # Passive, unready, draining, or missing-slot responders must stay unknown even when
    # health.version matches the installed selected slot.
    for extra_health, expected_reason in (
        ({"ready": True, "draining": False, "slot": {"role": "passive", "active": {"version": "0.25.25-dev1"}}}, "routed_active_unverified"),
        ({"ready": False, "draining": False, "slot": {"role": "active", "active": {"version": "0.25.25-dev1"}}}, "serving_not_ready"),
        ({"ready": True, "draining": True, "slot": {"role": "active", "active": {"version": "0.25.25-dev1"}}}, "serving_draining"),
        ({"ready": True, "draining": False}, "routed_active_unverified"),
    ):
        outcome = evaluate_serving_identity(
            {
                "version": "0.25.25-dev1",
                "protocol_version": HTTP_PROTOCOL_VERSION,
                "min_protocol_version": HTTP_PROTOCOL_MIN_SUPPORTED,
                **extra_health,
            },
            base="http://127.0.0.1:9280",
            client_version="0.25.25-dev1",
            install_root=root,
        )
        assert outcome["adoption"]["state"] == "unknown"
        assert outcome["adoption"]["reason"] == expected_reason


def test_posix_slot_accepts_symlinked_interpreter(tmp_path: Path) -> None:
    root = tmp_path / ".agent-bridge"
    slot = root / "versions" / "0.25.25-dev1"
    bin_dir = slot / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    target = tmp_path / "base-python"
    target.write_bytes(b"fake-python")
    link = bin_dir / "python"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks unavailable on this Windows host without Developer Mode")
    (root / "current-version").write_text("0.25.25-dev1\n", encoding="utf-8")
    (slot / ".install-complete.json").write_text(
        json.dumps({"version": "0.25.25-dev1", "completed_at": "2026-12-30T00:00:00Z", "pid": 1}),
        encoding="utf-8",
    )
    info = diag.inspect_relaunch_selection(root, is_local=True, platform_name="linux")
    assert info["status"] == "slot-selected"
    assert info["install_valid"] is True
