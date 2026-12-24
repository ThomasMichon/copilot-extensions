"""Tests for the Worktree Manager ``mux-status-v1`` wire client."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from agent_procutil import no_window_kwargs
from work_coalescing_singleton import CoalescingServer, client as wcs_client
from zdd import routing

from agent_worktrees import config, control_plane_providers, mux_status_link
from test_manager_provider_card import write_application_binstub

_Manifest = control_plane_providers._ControlPlaneProviderManifest
_Ensure = Callable[[_Manifest, Path], bool]


@pytest.fixture(autouse=True)
def isolated_start_attempts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Ensure:
    original = mux_status_link._invoke_manager_ensure
    monkeypatch.setenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDERS_DIR", str(tmp_path / "providers"))
    monkeypatch.delenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", raising=False)
    monkeypatch.setattr(mux_status_link, "_startup_after", {}, raising=False)
    monkeypatch.setattr(mux_status_link, "_serving_selection", None)
    monkeypatch.setattr(mux_status_link, "_invoke_manager_ensure",
                        lambda *args: pytest.fail("test must stub any Manager lifecycle command"),
                        raising=False)
    return original


def _selected_provider(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> tuple[Path, tuple[str, ...]]:
    registry = tmp_path / "providers"
    registry.mkdir()
    root = tmp_path / "selected-manager"
    root.mkdir()
    command = (str(tmp_path / "declared-manager.exe"),)
    (registry / "worktree-manager.json").write_text(json.dumps({
        "schema_version": 1, "provider": "worktree-manager",
        "command": list(command), "provider_root": str(root), "minimum_version": "0.1.0",
    }), encoding="utf-8")
    monkeypatch.setenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDERS_DIR", str(registry))
    monkeypatch.setenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", "worktree-manager")
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(root))
    return root, command


def _connected_payload(path: Path) -> dict[str, Any]:
    return dict(project="project", worktree_id="one", worktree_path=str(path),
                mux_session="wt-one", session_incarnation="$1:100",
                mux_bin="psmux", attached_clients=1)


@pytest.mark.parametrize("binding", [
    "unset", "explicit", "legacy-default", "app-explicit", "app-canary", "app-offline", "legacy-dotdot", "legacy-extended",
])
def test_stale_app_card_cannot_route_status_or_discovery_to_an_unselected_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, binding: str,
) -> None:
    stale, _ = _selected_provider(monkeypatch, tmp_path)
    layout = tmp_path / "layout-manager"
    monkeypatch.setattr(control_plane_providers, "_manager_application_root", lambda: layout)
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    name = "worktree-manager.cmd" if os.name == "nt" else "worktree-manager"
    stub = tmp_path / ".local" / "bin" / name
    write_application_binstub(stub, layout, monkeypatch)
    card_path = tmp_path / "providers" / "worktree-manager.json"
    card = json.loads(card_path.read_text(encoding="utf-8"))
    card["command"] = [str(stub)]
    card_path.write_text(json.dumps(card), encoding="utf-8")
    if binding == "explicit":
        root = tmp_path / "explicit-manager"
        monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(root))
    else:
        root = layout
        if binding.startswith("legacy-"):
            stale = tmp_path / ".worktree-manager"
        elif binding.startswith("app-"):
            stale = tmp_path / ".copilot-extensions" / "apps" / "old-manager"
            if binding == "app-canary":
                write_application_binstub(stub, stale, monkeypatch)
        if binding == "unset":
            monkeypatch.delenv("WORKTREE_MANAGER_ROOT")
        else:
            stale.mkdir(parents=True)
            override = str(stale)
            if binding == "legacy-dotdot":
                override = str(stale / ".." / stale.name)
            if binding == "legacy-extended":
                if os.name != "nt":
                    pytest.skip("Windows extended path syntax")
                override = "\\\\?\\" + override
            monkeypatch.setenv("WORKTREE_MANAGER_ROOT", override)
    root.mkdir()
    for candidate, port in [(stale, 10001), (root, 10002)]:
        if binding == "app-offline" and candidate == stale:
            continue
        mux_status_link.lock_path(candidate).write_text(json.dumps({
            "manager_mux_endpoint": f"127.0.0.1:{port}",
            "manager_mux_token": f"test-{port}",
        }), encoding="utf-8")
    seen: list[tuple[str, int, str]] = []

    def request(host: str, port: int, token: str, *, kind: str, **kwargs: Any) -> dict[str, bool]:
        seen.append((kind, port, token))
        return {"applied": True}

    monkeypatch.setattr(wcs_client, "subscribe", lambda *args, **kwargs: None)
    monkeypatch.setattr(wcs_client, "release", lambda *args, **kwargs: None)
    monkeypatch.setattr(wcs_client, "request", request)
    discovery = mux_status_link.push_discovery_via_daemon(_connected_payload(tmp_path))
    status = mux_status_link.push_status_via_daemon(dict(
        project="project", worktree_id="one", values={"@aw_seg": "status"},
        rendered_at="2026-10-22T12:00:00Z",
    ))
    if binding == "app-offline":
        assert discovery == status == {"applied": False, "reason": "daemon-unavailable"}
        assert not seen
        return
    assert discovery == status == {"applied": True}
    port = 10001 if binding.startswith("app-") else 10002
    assert seen == [("mux-discover-v1", port, f"test-{port}"), ("mux-status-v1", port, f"test-{port}")]


@pytest.mark.parametrize("alternate", [False, True])
def test_discovery_refuses_an_invalid_root_or_an_alternate_provider(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, alternate: bool,
) -> None:
    root, command = _selected_provider(monkeypatch, tmp_path)
    if alternate:
        (tmp_path / "providers" / "alternate.json").write_text(json.dumps({
            "schema_version": 1, "provider": "alternate", "command": list(command),
            "provider_root": str(root), "minimum_version": "0.1.0",
        }), encoding="utf-8")
        monkeypatch.setenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", "alternate")
        reason = "selected-provider-does-not-own-manager-mux"
    else:
        monkeypatch.setenv("WORKTREE_MANAGER_ROOT", "relative-manager-root")
        reason = "selected-manager-identity-unavailable"
    monkeypatch.setattr(
        mux_status_link, "_manager_endpoint",
        lambda *args: pytest.fail("invalid selection must not reach an endpoint"),
    )
    assert mux_status_link.push_discovery_via_daemon(_connected_payload(tmp_path)) == {
        "applied": False, "reason": reason,
    }


def test_endpoint_from_rendezvous_rejects_missing_or_malformed_fields() -> None:
    assert mux_status_link.endpoint_from_rendezvous(None) is None
    assert mux_status_link.endpoint_from_rendezvous({}) is None
    assert (
        mux_status_link.endpoint_from_rendezvous(
            {"manager_mux_endpoint": "bad", "manager_mux_token": "token"}
        )
        is None
    )
    assert (
        mux_status_link.endpoint_from_rendezvous(
            {"manager_mux_endpoint": "127.0.0.1:99999", "manager_mux_token": "token"}
        )
        is None
    )


def test_legacy_manager_cannot_start_with_another_installations_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _selected_provider(monkeypatch, tmp_path)
    monkeypatch.setattr(control_plane_providers, "_manager_application_root", lambda: None)
    override = tmp_path / "other-installation"
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(override))
    assert mux_status_link.push_discovery_via_daemon(_connected_payload(tmp_path)) == {
        "applied": False, "reason": "selected-manager-root-conflict",
    }


def test_status_and_discovery_share_the_legacy_root_conflict_in_one_scan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    registered, _ = _selected_provider(monkeypatch, tmp_path)
    monkeypatch.setattr(control_plane_providers, "_manager_application_root", lambda: None)
    monkeypatch.delenv("WORKTREE_MANAGER_ROOT")
    default = tmp_path / "default"
    monkeypatch.setattr(mux_status_link, "_default_root", lambda: default)
    calls: list[Path] = []
    real_selection = mux_status_link._selected_manager

    def select(root: Path) -> tuple[_Manifest | None, str]:
        calls.append(root)
        return real_selection(root)

    monkeypatch.setattr(mux_status_link, "_selected_manager", select)
    monkeypatch.setattr(mux_status_link, "_manager_endpoint", lambda *args: pytest.fail("misrouted"))
    expected = {"applied": False, "reason": "selected-manager-root-conflict"}
    with mux_status_link.manager_mux_scan():
        assert mux_status_link.push_discovery_via_daemon(_connected_payload(tmp_path)) == expected
        assert mux_status_link.push_status_via_daemon({}) == expected
    assert calls == [default]
    monkeypatch.setattr(mux_status_link, "_default_root", lambda: registered)
    with mux_status_link.manager_mux_scan():
        assert mux_status_link._mux_selection()[2] == ""
    assert calls == [default, registered]


def test_cached_legacy_registration_cannot_start_after_it_disappears(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    root, _ = _selected_provider(monkeypatch, tmp_path)
    monkeypatch.setattr(control_plane_providers, "_application_layout_selected", lambda: False)
    monkeypatch.setattr(mux_status_link, "_default_root", lambda: root)
    monkeypatch.setattr(mux_status_link, "_endpoint_available", lambda _root: False)
    with mux_status_link.manager_mux_scan():
        assert mux_status_link._mux_selection()[1] is not None
        (tmp_path / "providers" / "worktree-manager.json").unlink()
        result = mux_status_link.push_discovery_via_daemon(_connected_payload(tmp_path))
    assert result is not None and result.get("applied") is False
    assert "not registered" in result["reason"]


@pytest.mark.parametrize("event", ["expiry", "registry-edit", "startup"])
def test_serving_application_memo_rechecks_changes_and_never_admits_startup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, event: str,
) -> None:
    root, _ = _selected_provider(monkeypatch, tmp_path)
    card = tmp_path / "providers" / "worktree-manager.json"
    original = control_plane_providers._parse_control_plane_provider_manifest(
        json.loads(card.read_bytes()), source_path=str(card), selected_root=root,
    )
    manifest = replace(original, layout_bound=True)
    calls: list[Path] = []
    now = [100.0]
    monkeypatch.setattr(control_plane_providers, "_manager_application_root", lambda: root)
    monkeypatch.setattr(mux_status_link, "_now", lambda: now[0])

    def select(path: Path) -> tuple[_Manifest | None, str]:
        calls.append(path)
        if event == "startup" and len(calls) > 1:
            return replace(manifest, binding_unavailable=True), ""
        return manifest, ""

    monkeypatch.setattr(mux_status_link, "_selected_manager", select)
    for _ in range(2):
        with mux_status_link.manager_mux_scan():
            assert mux_status_link._mux_selection() == (root, manifest, "")
    assert calls == [root]
    if event == "expiry":
        now[0] += mux_status_link._SERVING_SELECTION_TTL
    elif event == "registry-edit":
        card.write_bytes(card.read_bytes() + b"\n")
    else:
        monkeypatch.setattr(mux_status_link, "_endpoint_available", lambda _root: False)
        with mux_status_link.manager_mux_scan():
            assert mux_status_link.push_discovery_via_daemon(_connected_payload(tmp_path)) == {
                "applied": False, "reason": "selected-manager-binding-changed",
            }
        assert calls == [root, root]
        return
    with mux_status_link.manager_mux_scan():
        assert mux_status_link._mux_selection() == (root, manifest, "")
    assert calls == [root, root]


def test_discovery_distinguishes_optional_absence_from_unavailable_manager(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(tmp_path))
    assert mux_status_link.push_discovery_via_daemon({"mux_session": "wt-one"}) is None
    mux_status_link.lock_path().write_text("{}", encoding="utf-8")
    assert mux_status_link.push_discovery_via_daemon({"mux_session": "wt-one"}) == {
        "applied": False, "reason": "daemon-unavailable",
    }


def test_missing_card_does_not_authorize_standalone_discovery_for_an_installed_manager(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(tmp_path))
    (tmp_path / "current-version").write_text("1.0.0\n", encoding="utf-8")
    assert mux_status_link.push_discovery_via_daemon(_connected_payload(tmp_path)) == {
        "applied": False, "reason": "selected-manager-registration-unavailable",
    }


@pytest.mark.parametrize("explicit", [False, True])
def test_discovery_uses_existing_authenticated_endpoint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, explicit: bool,
) -> None:
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(tmp_path))
    if explicit:
        monkeypatch.setenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", "worktree-manager")
    monkeypatch.setattr(control_plane_providers, "_application_layout_selected", lambda: False)
    seen: list[tuple[str, dict[str, Any]]] = []
    def incumbent(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        seen.append((kind, payload))
        return {"applied": False, "reason": "incumbent"}

    server = CoalescingServer(incumbent, linger_seconds=1, subscriber_ttl=3)
    server.start()
    rendezvous = server.rendezvous()
    mux_status_link.lock_path().write_text(json.dumps({
        "manager_mux_endpoint": rendezvous["endpoint"],
        "manager_mux_token": rendezvous["token"],
    }), encoding="utf-8")
    payload = {"mux_session": "wt-one", "session_incarnation": "$1:100"}
    try:
        assert mux_status_link.push_discovery_via_daemon(payload) == {
            "applied": False, "reason": "incumbent",
        }
        assert seen == [("mux-discover-v1", payload)]
        assert server.subscriber_count() == 0
    finally:
        server.close()


@pytest.mark.parametrize("card_state", ["stale-binstub", "missing", "malformed"])
def test_stale_application_binstub_cannot_block_a_serving_manager(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, card_state: str,
) -> None:
    root, _ = _selected_provider(monkeypatch, tmp_path)
    monkeypatch.setattr(control_plane_providers, "_manager_application_root", lambda: root)
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    (root / "current-version").write_text("1.0.0\n", encoding="utf-8")
    card = tmp_path / "providers" / "worktree-manager.json"
    if card_state == "missing":
        card.unlink()
    elif card_state == "malformed":
        card.write_text("{", encoding="utf-8")
    payload = _connected_payload(tmp_path)
    assert mux_status_link.push_discovery_via_daemon(payload) == {
        "applied": False, "reason": (
            "daemon-unavailable" if card_state == "stale-binstub" else "selected-manager-registration-unavailable"
        ),
    }
    server = CoalescingServer(lambda kind, payload: {"applied": True}, linger_seconds=1, subscriber_ttl=3)
    server.start()
    try:
        rendezvous = server.rendezvous()
        mux_status_link.lock_path(root).write_text(json.dumps({
            "manager_mux_endpoint": rendezvous["endpoint"],
            "manager_mux_token": rendezvous["token"],
        }), encoding="utf-8")
        assert mux_status_link.push_discovery_via_daemon(payload) == {"applied": True}
        assert mux_status_link.push_status_via_daemon({
            **payload, "rendered_at": "2026-10-22T12:00:00Z", "values": {"@aw_ctx": "status"},
        }) == {"applied": True}
    finally:
        server.close()


def test_old_manager_unsupported_discovery_is_visibly_deferred(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    from types import SimpleNamespace
    from agent_worktrees import __main__ as monitor
    from agent_worktrees import status_monitor_discovery as discovery

    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(tmp_path))
    monkeypatch.setattr(discovery, "_retry_after", {}, raising=False)
    monkeypatch.setattr(discovery, "_tracked_worktrees", lambda: [
        ("project", SimpleNamespace(worktree_id="one", worktree_path=str(tmp_path))),
    ])
    monkeypatch.setattr(discovery, "_session_path_matches", lambda *args: True)
    monkeypatch.setattr(discovery, "_register_standalone",
                        lambda *args: pytest.fail("unsupported Manager must not authorize fallback"))
    monkeypatch.setattr(monitor, "_monitor_registry_dir", lambda: tmp_path / "empty-registry")
    monkeypatch.setattr(monitor, "_monitor_list_sessions",
                        lambda mux: {"wt-one": (1, "$1:100")})
    monkeypatch.setattr(config, "active_project", lambda: None)
    monkeypatch.setattr(monitor, "_monitor_mux_set",
                        lambda *args: pytest.fail("unsupported Manager must not paint directly"))

    def old_manager(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        raise ValueError(f"mux_daemon does not serve kind={kind!r}")

    server = CoalescingServer(old_manager, linger_seconds=1, subscriber_ttl=3)
    server.start()
    rendezvous = server.rendezvous()
    mux_status_link.lock_path().write_text(json.dumps({
        "manager_mux_endpoint": rendezvous["endpoint"],
        "manager_mux_token": rendezvous["token"],
    }), encoding="utf-8")
    try:
        assert monitor._monitor_sweep("mux", "token", "prefix", set()) == 0
        assert any("deferred" in record.message for record in caplog.records)
        assert server.subscriber_count() == 0
    finally:
        server.close()


@pytest.mark.parametrize("stale_token", [False, True])
def test_selected_dormant_manager_starts_at_the_installation_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stale_token: bool,
) -> None:
    root, command = _selected_provider(monkeypatch, tmp_path)
    if stale_token:
        (root / "mux-daemon.token").write_text("old-token", encoding="utf-8")
    seen: list[str] = []
    def compute(kind: str, payload: dict[str, Any]) -> dict[str, bool]:
        seen.append(kind)
        return {"applied": True}

    server = CoalescingServer(compute, linger_seconds=1, subscriber_ttl=3)
    server.start()
    attempts: list[tuple[tuple[str, ...], Path]] = []

    def ensure(manifest: _Manifest, selected_root: Path) -> bool:
        attempts.append((manifest.command, selected_root))
        rendezvous = server.rendezvous()
        (root / "mux-daemon.lock").write_text(json.dumps({
            "manager_mux_endpoint": rendezvous["endpoint"],
            "manager_mux_token": rendezvous["token"],
        }), encoding="utf-8")
        return True

    monkeypatch.setattr(mux_status_link, "_invoke_manager_ensure", ensure)
    try:
        payload = _connected_payload(tmp_path)
        result = mux_status_link.push_discovery_via_daemon(payload)
        assert result is not None and result["applied"]
        assert attempts == [(command, root)]
        assert mux_status_link.push_status_via_daemon(dict(
            project="project", worktree_id="one", values={"@aw_seg": "status"},
            rendered_at="2026-10-22T12:00:00Z",
        ))["applied"]
        assert seen == ["mux-discover-v1", "mux-status-v1"]
    finally:
        server.close()


def test_unavailable_selected_start_is_shared_and_completion_bounded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _selected_provider(monkeypatch, tmp_path)
    now = [100.0]
    monkeypatch.setattr(mux_status_link, "_now", lambda: now[0], raising=False)
    attempts: list[float] = []

    def failed_start(*args: object) -> bool:
        attempts.append(now[0])
        now[0] += 5.0
        return False

    monkeypatch.setattr(mux_status_link, "_invoke_manager_ensure", failed_start)
    payload = _connected_payload(tmp_path)
    result = mux_status_link.push_discovery_via_daemon(payload)
    assert result is not None and not result["applied"]
    now[0] = 124.0
    result = mux_status_link.push_discovery_via_daemon(dict(
        payload, worktree_id="two", mux_session="wt-two",
    ))
    assert result is not None and not result["applied"]
    assert attempts == [100.0]
    now[0] = 125.0
    result = mux_status_link.push_discovery_via_daemon(payload)
    assert result is not None and not result["applied"]
    assert attempts == [100.0, 125.0]


def test_selected_start_requires_positive_connected_demand(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _selected_provider(monkeypatch, tmp_path)
    assert mux_status_link.push_discovery_via_daemon(
        dict(_connected_payload(tmp_path), attached_clients=0),
    ) == {"applied": False, "reason": "no-attributable-connected-demand"}


def test_reachable_old_selected_peer_is_not_restarted_for_unsupported_kind(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    root, _ = _selected_provider(monkeypatch, tmp_path)

    def old_peer(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        raise ValueError(f"mux_daemon does not serve kind={kind!r}")

    server = CoalescingServer(old_peer, linger_seconds=1, subscriber_ttl=3)
    server.start()
    rendezvous = server.rendezvous()
    (root / "mux-daemon.lock").write_text(json.dumps({
        "manager_mux_endpoint": rendezvous["endpoint"],
        "manager_mux_token": rendezvous["token"],
    }), encoding="utf-8")
    try:
        result = mux_status_link.push_discovery_via_daemon(_connected_payload(tmp_path))
        assert result is not None and not result.get("applied")
        assert result.get("reason")
    finally:
        server.close()


def test_ensure_uses_declared_invocation_root_and_bounded_headless_custody(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, isolated_start_attempts: _Ensure,
) -> None:
    import subprocess
    from types import SimpleNamespace

    monkeypatch.setattr(sys, "platform", "win32")
    root, command = _selected_provider(monkeypatch, tmp_path)
    manifest, diagnostic = mux_status_link._selected_manager(root)
    assert manifest is not None and not diagnostic
    events: list[tuple[str, float | None]] = []
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def wait(timeout: float) -> int:
        events.append(("wait", timeout))
        return 0

    def spawn(argv: list[str], **kwargs: Any) -> tuple[SimpleNamespace, SimpleNamespace]:
        calls.append((argv, kwargs))
        return SimpleNamespace(wait=wait), SimpleNamespace(close=lambda: events.append(("close", None)))

    monkeypatch.setattr(mux_status_link, "spawn_sync_in_kill_on_close_job", spawn)
    assert isolated_start_attempts(manifest, root)
    argv, kwargs = calls[0]
    assert argv == [*command, "mux-daemon", "ensure"]
    assert kwargs["cwd"] == str(root)
    assert kwargs["env"]["WORKTREE_MANAGER_ROOT"] == str(root)
    from agent_worktrees import manager_launch_cli

    engine = json.loads(kwargs["env"]["WORKTREE_MANAGER_ENGINE_ARGV"])
    fresh = manager_launch_cli._agent_worktrees_launch_command(None)
    assert engine == fresh == [
        sys.executable, "-B", "-m", "agent_worktrees"
    ]
    assert kwargs["require_job"] is True
    assert kwargs["stdin"] == kwargs["stdout"] == kwargs["stderr"] == subprocess.DEVNULL
    for field, value in no_window_kwargs().items():
        assert kwargs[field] == value
    assert events == [("wait", 10.0), ("close", None), ("wait", 5.0)]


def test_ensure_timeout_closes_owned_job_and_retains_startup_backoff(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, isolated_start_attempts: _Ensure,
) -> None:
    import subprocess
    from types import SimpleNamespace

    monkeypatch.setattr(sys, "platform", "win32")
    root, _ = _selected_provider(monkeypatch, tmp_path)
    manifest, _ = mux_status_link._selected_manager(root)
    assert manifest is not None
    events: list[float | str] = []

    def wait(timeout: float) -> int:
        events.append(timeout)
        if timeout == 10.0:
            raise subprocess.TimeoutExpired("declared-manager", timeout)
        return 0

    monkeypatch.setattr(mux_status_link, "spawn_sync_in_kill_on_close_job", lambda *a, **kw: (
        SimpleNamespace(wait=wait), SimpleNamespace(close=lambda: events.append("closed")),
    ))
    monkeypatch.setattr(mux_status_link, "_invoke_manager_ensure", isolated_start_attempts)
    assert mux_status_link._ensure_selected_manager(manifest, root)["reason"] == "manager-startup-failed"
    assert events == [10.0, "closed", 5.0]
    assert mux_status_link._ensure_selected_manager(manifest, root)["reason"] == "manager-startup-deferred"


def test_selected_provider_cannot_turn_startup_into_a_path_lookup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _selected_provider(monkeypatch, tmp_path)
    path = tmp_path / "providers" / "worktree-manager.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["command"] = ["worktree-manager"]
    path.write_text(json.dumps(document), encoding="utf-8")
    result = mux_status_link.push_discovery_via_daemon(_connected_payload(tmp_path))
    assert result == {"applied": False, "reason": "selected-manager-identity-unavailable"}


def test_posix_ensure_timeout_retires_its_owned_group_before_reaping(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, isolated_start_attempts: _Ensure,
) -> None:
    import subprocess
    from types import SimpleNamespace

    root, _ = _selected_provider(monkeypatch, tmp_path)
    manifest, _ = mux_status_link._selected_manager(root)
    assert manifest is not None
    monkeypatch.setattr(sys, "platform", "linux")
    events: list[tuple[str, float]] = []
    calls: list[dict[str, Any]] = []

    def wait(timeout: float) -> int:
        events.append(("wait", timeout))
        return 0

    proc = SimpleNamespace(wait=wait, poll=lambda: None, pid=12345)
    def spawn(argv: list[str], **kwargs: Any) -> tuple[SimpleNamespace, None]:
        calls.append(kwargs)
        return proc, None

    monkeypatch.setattr(mux_status_link, "spawn_sync_in_kill_on_close_job", spawn)

    def observe(*args: object, timeout: float, **kwargs: object) -> None:
        events.append(("observe", timeout))
        raise subprocess.TimeoutExpired("declared-manager", timeout)

    monkeypatch.setattr(mux_status_link, "owned_process", SimpleNamespace(
        _require_posix_execution_support=lambda: None,
        _communicate_unreaped=observe,
        _retire_posix_group=lambda process: events.append(("kill-group", process.pid)),
    ))
    with pytest.raises(subprocess.TimeoutExpired):
        isolated_start_attempts(manifest, root)
    assert calls[0]["start_new_session"] is True
    assert events == [("observe", 10.0), ("kill-group", 12345), ("wait", 5.0)]


def test_posix_timeout_boundary_keeps_exited_leader_pinned_until_descendants_retire(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, isolated_start_attempts: _Ensure,
) -> None:
    import subprocess
    from types import SimpleNamespace

    root, _ = _selected_provider(monkeypatch, tmp_path)
    manifest, _ = mux_status_link._selected_manager(root)
    assert manifest is not None
    monkeypatch.setattr(sys, "platform", "linux")
    events: list[str] = []
    descendants = [True]

    class Process:
        pid = 12345
        returncode: int | None = None

        def wait(self, timeout: float) -> int:
            if timeout == 10:
                raise subprocess.TimeoutExpired("declared-manager", timeout)
            events.append("reap")
            self.returncode = 0
            return 0

        def poll(self) -> int:
            events.append("poll-reaped")
            self.returncode = 0
            return 0

    process = Process()
    monkeypatch.setattr(mux_status_link, "spawn_sync_in_kill_on_close_job",
                        lambda *a, **kw: (process, None))

    def observe(*args: object, **kwargs: object) -> None:
        events.append("timeout-after-leader-exit")
        raise subprocess.TimeoutExpired("declared-manager", 10)

    def retire(proc: Process) -> None:
        assert proc.returncode is None, "the original leader identity must still be pinned"
        descendants[0] = False
        events.append("retire")

    monkeypatch.setattr(mux_status_link, "owned_process", SimpleNamespace(
        _require_posix_execution_support=lambda: None,
        _communicate_unreaped=observe,
        _retire_posix_group=retire,
    ), raising=False)
    with pytest.raises(subprocess.TimeoutExpired):
        isolated_start_attempts(manifest, root)
    assert not descendants[0]
    assert "poll-reaped" not in events
    assert events.index("retire") < events.index("reap")


def test_push_status_via_daemon_forwards_exact_rendered_values_and_releases_client(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(tmp_path))
    observed: list[tuple[str, dict[str, Any], int]] = []

    def _compute(kind: str, payload: dict[str, Any]) -> dict[str, bool]:
        observed.append((kind, payload, server.subscriber_count()))
        return {"applied": True}

    server = CoalescingServer(_compute, linger_seconds=5.0, subscriber_ttl=30.0)
    server.start()
    try:
        rv = server.rendezvous()
        result = mux_status_link.push_status_via_daemon(
            {
                "project": "proj",
                "worktree_id": "wt-1",
                "values": {"@aw_ctx": "CTX", "@aw_seg": "SEG"},
                "rendered_at": "2026-09-26T12:00:00Z",
                "monitor_generation": "prefix:token",
            },
            lock_data={
                "manager_mux_endpoint": rv["endpoint"],
                "manager_mux_token": rv["token"],
            },
        )
    finally:
        server.close()

    assert result == {"applied": True}
    assert observed == [
        (
            mux_status_link.KIND,
            {
                "project": "proj",
                "worktree_id": "wt-1",
                "values": {"@aw_ctx": "CTX", "@aw_seg": "SEG"},
                "rendered_at": "2026-09-26T12:00:00Z",
                "monitor_generation": "prefix:token",
            },
            1,
        )
    ]
    assert server.subscriber_count() == 0


def test_push_status_via_daemon_reports_daemon_unavailable_when_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(tmp_path))
    result = mux_status_link.push_status_via_daemon(
        {
            "project": "proj",
            "worktree_id": "wt-1",
            "values": {"@aw_seg": "SEG"},
            "rendered_at": "2026-09-26T12:00:00Z",
            "monitor_generation": "prefix:token",
        },
        lock_data=None,
    )
    assert result == {"applied": False, "reason": "daemon-unavailable"}


def test_push_status_via_daemon_prefers_routed_endpoint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    token = "stable-token"
    observed: list[tuple[str, dict[str, Any]]] = []

    def _compute(kind: str, payload: dict[str, Any]) -> dict[str, bool]:
        observed.append((kind, payload))
        return {"applied": True}

    server = CoalescingServer(
        _compute,
        linger_seconds=5.0,
        subscriber_ttl=30.0,
        token=token,
    )
    server.start()
    try:
        monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(tmp_path))
        mux_status_link.control_token_path().write_text(token + "\n", encoding="utf-8")
        rv = server.rendezvous()
        host, _, port_s = str(rv["endpoint"]).partition(":")
        routing.publish_active(
            mux_status_link.routing_dir(),
            bind=host,
            port=int(port_s),
            pid=4321,
            version="test",
        )
        result = mux_status_link.push_status_via_daemon(
            {
                "project": "proj",
                "worktree_id": "wt-1",
                "values": {"@aw_ctx": "CTX"},
                "rendered_at": "2026-09-26T12:00:00Z",
                "monitor_generation": "prefix:token",
            },
            lock_data={
                "manager_mux_endpoint": "127.0.0.1:1",
                "manager_mux_token": "wrong-token",
            },
        )
    finally:
        server.close()

    assert result == {"applied": True}
    assert observed == [
        (
            mux_status_link.KIND,
            {
                "project": "proj",
                "worktree_id": "wt-1",
                "values": {"@aw_ctx": "CTX"},
                "rendered_at": "2026-09-26T12:00:00Z",
                "monitor_generation": "prefix:token",
            },
        )
    ]


def test_push_status_via_daemon_falls_back_to_lock_when_routed_token_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    token = "lock-token"
    observed: list[tuple[str, dict[str, Any]]] = []

    def _compute(kind: str, payload: dict[str, Any]) -> dict[str, bool]:
        observed.append((kind, payload))
        return {"applied": True}

    server = CoalescingServer(
        _compute,
        linger_seconds=5.0,
        subscriber_ttl=30.0,
        token=token,
    )
    server.start()
    try:
        monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(tmp_path))
        rv = server.rendezvous()
        host, _, port_s = str(rv["endpoint"]).partition(":")
        routing.publish_active(
            mux_status_link.routing_dir(),
            bind=host,
            port=int(port_s),
            pid=4321,
            version="test",
        )
        result = mux_status_link.push_status_via_daemon(
            {
                "project": "proj",
                "worktree_id": "wt-1",
                "values": {"@aw_ctx": "CTX"},
                "rendered_at": "2026-09-26T12:00:00Z",
                "monitor_generation": "prefix:token",
            },
            lock_data={
                "manager_mux_endpoint": rv["endpoint"],
                "manager_mux_token": token,
            },
        )
    finally:
        server.close()

    assert result == {"applied": True}
    assert len(observed) == 1
