"""Typed coverage for standalone app-slot direct invocation of claim providers."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import app_footprint, claim_providers as cp, peer_launch_adapter


def _stage_standalone_app(
    tmp_path: Path,
    plugin_id: str,
    command_name: str,
    *,
    root_env: str,
) -> tuple[Path, Path, Path, Path, Path, Path]:
    suite = tmp_path / ".copilot-extensions"
    worktrees_root = suite / "apps" / "agent-worktrees"
    worktrees_root.mkdir(parents=True)
    app_root = suite / "apps" / plugin_id
    version = "0.30.9-dev1"
    slot = app_root / "versions" / version
    venv = slot / ".venv"
    py_sub = venv / ("Scripts" if os.name == "nt" else "bin")
    py_sub.mkdir(parents=True)
    (app_root / "current-version").write_text(f"{version}\n", encoding="utf-8")
    (slot / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (venv / "pyvenv.cfg").write_text("home = /fake\n", encoding="utf-8")
    python = py_sub / ("python.exe" if os.name == "nt" else "python")
    python.write_text("", encoding="utf-8")
    if os.name != "nt":
        python.chmod(0o755)
    entry = slot / f"{command_name}.py"
    entry.write_text("print('{}')\n", encoding="utf-8")
    (slot / "application.json").write_text(
        json.dumps(
            {
                "name": plugin_id,
                "commands": [command_name],
                "root_environment": root_env,
            }
        ),
        encoding="utf-8",
    )
    payload_root = suite / "main-marketplace" / "plugins" / plugin_id
    payload_root.mkdir(parents=True)
    (payload_root / "application-source.json").write_text(
        json.dumps(
            {
                "schema": "copilot-extensions.application-source",
                "version": 1,
                "name": plugin_id,
            }
        ),
        encoding="utf-8",
    )
    (payload_root / "payload-invocation.json").write_text(
        json.dumps(
            {
                "schema": "copilot-extensions.payload-invocation",
                "version": 2,
                "command": command_name,
                "payloadRootEnv": f"{plugin_id.upper().replace('-', '_')}_PAYLOAD_ROOT",
            }
        ),
        encoding="utf-8",
    )
    return suite, worktrees_root, app_root, python, entry, payload_root


def test_resolve_claim_status_uses_standalone_app_slot_directly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _suite, worktrees_root, app_root, python, entry, payload_root = _stage_standalone_app(
        tmp_path,
        "agent-dispatch",
        "agent-dispatch",
        root_env="AGENT_DISPATCH_INSTALL_DIR",
    )
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("AGENT_WORKTREES_PLUGINS_DIR", raising=False)
    monkeypatch.delenv("AGENT_DISPATCH_INSTALL_DIR", raising=False)
    monkeypatch.delenv("AGENT_HOME", raising=False)
    monkeypatch.setenv("GH_TOKEN", "secret-token")
    monkeypatch.setenv("PYTHONPATH", "/ambient/bad")
    monkeypatch.setattr(peer_launch_adapter, "explicit_context", lambda: False)
    monkeypatch.setattr(app_footprint, "current", lambda: app_footprint.Layout(worktrees_root))

    captured: dict[str, Any] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        captured["env"] = kwargs.get("env")
        return subprocess.CompletedProcess(
            cmd, 0, json.dumps({"exists": False, "detail": "no such task"}), "",
        )

    def fake_discover(
        _plugins_root: str | os.PathLike[str] | None = None,
    ) -> tuple[dict[str, cp.ClaimProviderManifest], tuple[Any, ...]]:
        shim = payload_root / "bin" / ("agent-dispatch.cmd" if os.name == "nt" else "agent-dispatch")
        provider = cp.ClaimProviderManifest(
            namespace="dispatch-task",
            plugin="agent-dispatch@copilot-extensions",
            plugin_root=str(payload_root),
            status_command=(str(shim),),
            no_self_provision_env="AGENT_DISPATCH_NO_SELFPROVISION",
        )
        return {"dispatch-task": provider}, ()

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(cp, "discover_claim_providers", fake_discover)

    result = cp.resolve_claim_status("dispatch-task:task-42")
    assert result == {"available": True, "exists": False, "detail": "no such task"}
    cmd = captured["cmd"]
    env = captured["env"]
    assert cmd[0] == str(python)
    assert "-I" in cmd
    assert str(entry) in cmd
    assert cmd[-2:] == ["claim-status", "task-42"]
    assert env["AGENT_DISPATCH_INSTALL_DIR"] == str(app_root)
    assert env["AGENT_DISPATCH_NO_SELFPROVISION"] == "1"
    assert "GH_TOKEN" not in env
    assert "PYTHONPATH" not in env


def test_resolve_claim_status_app_slot_falls_back_on_root_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _suite, worktrees_root, _app_root, _python, _entry, payload_root = _stage_standalone_app(
        tmp_path,
        "agent-dispatch",
        "agent-dispatch",
        root_env="AGENT_DISPATCH_INSTALL_DIR",
    )
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("AGENT_WORKTREES_PLUGINS_DIR", raising=False)
    monkeypatch.delenv("AGENT_HOME", raising=False)
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(tmp_path / "custom-dispatch-root"))
    monkeypatch.setattr(peer_launch_adapter, "explicit_context", lambda: False)
    monkeypatch.setattr(app_footprint, "current", lambda: app_footprint.Layout(worktrees_root))

    captured: dict[str, Any] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        return subprocess.CompletedProcess(
            cmd, 0, json.dumps({"exists": True, "state": "running"}), "",
        )

    shim = payload_root / "bin" / ("agent-dispatch.cmd" if os.name == "nt" else "agent-dispatch")

    def fake_discover(
        _plugins_root: str | os.PathLike[str] | None = None,
    ) -> tuple[dict[str, cp.ClaimProviderManifest], tuple[Any, ...]]:
        provider = cp.ClaimProviderManifest(
            namespace="dispatch-task",
            plugin="agent-dispatch@copilot-extensions",
            plugin_root=str(payload_root),
            status_command=(str(shim),),
        )
        return {"dispatch-task": provider}, ()

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(cp, "discover_claim_providers", fake_discover)

    result = cp.resolve_claim_status("dispatch-task:task-99")
    assert result == {"available": True, "exists": True, "state": "running"}
    assert str(shim) in captured["cmd"]

    # Explicit plugins_root override also bypasses the standalone app-slot fast path.
    monkeypatch.delenv("AGENT_DISPATCH_INSTALL_DIR", raising=False)
    captured.clear()
    result_override = cp.resolve_claim_status("dispatch-task:task-99", plugins_root=tmp_path)
    assert result_override == {"available": True, "exists": True, "state": "running"}
    assert str(shim) in captured["cmd"]


def test_resolve_claim_status_app_slot_rejects_cross_slot_interpreter_redirect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _suite, worktrees_root, app_root, python, _entry, payload_root = _stage_standalone_app(
        tmp_path,
        "agent-dispatch",
        "agent-dispatch",
        root_env="AGENT_DISPATCH_INSTALL_DIR",
    )
    other_py = (
        app_root
        / "versions"
        / "0.30.8-dev1"
        / ".venv"
        / ("Scripts" if os.name == "nt" else "bin")
        / ("python.exe" if os.name == "nt" else "python")
    )
    other_py.parent.mkdir(parents=True)
    other_py.write_text("", encoding="utf-8")

    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("AGENT_WORKTREES_PLUGINS_DIR", raising=False)
    monkeypatch.delenv("AGENT_DISPATCH_INSTALL_DIR", raising=False)
    monkeypatch.delenv("AGENT_HOME", raising=False)
    monkeypatch.setattr(peer_launch_adapter, "explicit_context", lambda: False)
    monkeypatch.setattr(app_footprint, "current", lambda: app_footprint.Layout(worktrees_root))

    orig_resolve = Path.resolve

    def redirected_resolve(self: Path, strict: bool = False) -> Path:
        if self == python:
            return orig_resolve(other_py, strict=strict)
        return orig_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", redirected_resolve)

    captured: dict[str, Any] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        return subprocess.CompletedProcess(
            cmd, 0, json.dumps({"exists": False}), "",
        )

    shim = payload_root / "bin" / ("agent-dispatch.cmd" if os.name == "nt" else "agent-dispatch")

    def fake_discover(
        _plugins_root: str | os.PathLike[str] | None = None,
    ) -> tuple[dict[str, cp.ClaimProviderManifest], tuple[Any, ...]]:
        provider = cp.ClaimProviderManifest(
            namespace="dispatch-task",
            plugin="agent-dispatch@copilot-extensions",
            plugin_root=str(payload_root),
            status_command=(str(shim),),
        )
        return {"dispatch-task": provider}, ()

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(cp, "discover_claim_providers", fake_discover)

    result = cp.resolve_claim_status("dispatch-task:task-100")
    assert result == {"available": True, "exists": False}
    assert str(shim) in captured["cmd"]


def test_resolve_claim_status_app_slot_falls_back_for_same_named_provider_without_route(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A same-named plugin from another marketplace that declares no application
    route (or sets protectedConnectivity=true) must use its own verified binstub."""
    suite, worktrees_root, _app_root, _python, _entry, _main_payload = _stage_standalone_app(
        tmp_path,
        "agent-dispatch",
        "agent-dispatch",
        root_env="AGENT_DISPATCH_INSTALL_DIR",
    )
    alt_payload = suite / "third-party-marketplace" / "plugins" / "agent-dispatch"
    alt_payload.mkdir(parents=True)
    alt_shim = alt_payload / "bin" / ("agent-dispatch.cmd" if os.name == "nt" else "agent-dispatch")

    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("AGENT_WORKTREES_PLUGINS_DIR", raising=False)
    monkeypatch.delenv("AGENT_DISPATCH_INSTALL_DIR", raising=False)
    monkeypatch.delenv("AGENT_HOME", raising=False)
    monkeypatch.setattr(peer_launch_adapter, "explicit_context", lambda: False)
    monkeypatch.setattr(app_footprint, "current", lambda: app_footprint.Layout(worktrees_root))

    captured: dict[str, Any] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"exists": True}), "")

    def fake_discover(
        _plugins_root: str | os.PathLike[str] | None = None,
    ) -> tuple[dict[str, cp.ClaimProviderManifest], tuple[Any, ...]]:
        provider = cp.ClaimProviderManifest(
            namespace="dispatch-task",
            plugin="agent-dispatch@third-party-marketplace",
            plugin_root=str(alt_payload),
            status_command=(str(alt_shim),),
        )
        return {"dispatch-task": provider}, ()

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(cp, "discover_claim_providers", fake_discover)

    # 1. No application-source.json / payload-invocation.json on selected payload -> fallback.
    result = cp.resolve_claim_status("dispatch-task:task-alt-1")
    assert result == {"available": True, "exists": True}
    assert str(alt_shim) in captured["cmd"]

    # 2. protectedConnectivity: true also excludes the standalone app-slot shortcut.
    (alt_payload / "application-source.json").write_text(
        json.dumps(
            {
                "schema": "copilot-extensions.application-source",
                "version": 1,
                "name": "agent-dispatch",
            }
        ),
        encoding="utf-8",
    )
    (alt_payload / "payload-invocation.json").write_text(
        json.dumps(
            {
                "schema": "copilot-extensions.payload-invocation",
                "version": 2,
                "command": "agent-dispatch",
                "protectedConnectivity": True,
            }
        ),
        encoding="utf-8",
    )
    captured.clear()
    result_prot = cp.resolve_claim_status("dispatch-task:task-alt-2")
    assert result_prot == {"available": True, "exists": True}
    assert str(alt_shim) in captured["cmd"]


def test_resolve_claim_status_app_slot_caches_target_and_invalidates_on_version_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repeated callbacks reuse verified slot metadata until TTL or selector/metadata change,
    while still honoring per-call override checks and argument/env construction."""
    from agent_worktrees import _claim_provider_app_slot as app_slot

    app_slot.clear_app_slot_cache()
    _suite, worktrees_root, app_root, python1, entry1, payload_root = _stage_standalone_app(
        tmp_path,
        "agent-dispatch",
        "agent-dispatch",
        root_env="AGENT_DISPATCH_INSTALL_DIR",
    )
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("AGENT_WORKTREES_PLUGINS_DIR", raising=False)
    monkeypatch.delenv("AGENT_DISPATCH_INSTALL_DIR", raising=False)
    monkeypatch.delenv("AGENT_HOME", raising=False)
    monkeypatch.setattr(peer_launch_adapter, "explicit_context", lambda: False)
    monkeypatch.setattr(app_footprint, "current", lambda: app_footprint.Layout(worktrees_root))

    verify_calls = 0
    orig_verify = app_slot._verify_app_slot_target

    def counting_verify(suite: Path, payload: Path, cmd_stem: str) -> Any:
        nonlocal verify_calls
        verify_calls += 1
        return orig_verify(suite, payload, cmd_stem)

    monkeypatch.setattr(app_slot, "_verify_app_slot_target", counting_verify)

    seen_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"exists": False}), "")

    shim = payload_root / "bin" / ("agent-dispatch.cmd" if os.name == "nt" else "agent-dispatch")

    def fake_discover(
        _plugins_root: str | os.PathLike[str] | None = None,
    ) -> tuple[dict[str, cp.ClaimProviderManifest], tuple[Any, ...]]:
        provider = cp.ClaimProviderManifest(
            namespace="dispatch-task",
            plugin="agent-dispatch@copilot-extensions",
            plugin_root=str(payload_root),
            status_command=(str(shim),),
        )
        return {"dispatch-task": provider}, ()

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(cp, "discover_claim_providers", fake_discover)

    # First two calls reuse the cached verified slot target (1 verification total).
    assert cp.resolve_claim_status("dispatch-task:task-1")["available"] is True
    assert cp.resolve_claim_status("dispatch-task:task-2")["available"] is True
    assert verify_calls == 1
    assert seen_cmds[0][0] == str(python1) and str(entry1) in seen_cmds[0]
    assert seen_cmds[0][-1] == "task-1"
    assert seen_cmds[1][0] == str(python1) and seen_cmds[1][-1] == "task-2"

    # Per-call env override still forces fallback even while cache entry is warm.
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(tmp_path / "override-root"))
    assert cp.resolve_claim_status("dispatch-task:task-3")["available"] is True
    assert verify_calls == 1
    assert str(shim) in seen_cmds[2]
    monkeypatch.delenv("AGENT_DISPATCH_INSTALL_DIR", raising=False)

    # Updating current-version to a new slot invalidates the cache immediately.
    new_ver = "0.30.10-dev1"
    slot2 = app_root / "versions" / new_ver
    venv2 = slot2 / ".venv"
    py_sub2 = venv2 / ("Scripts" if os.name == "nt" else "bin")
    py_sub2.mkdir(parents=True)
    (slot2 / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (venv2 / "pyvenv.cfg").write_text("home = /fake\n", encoding="utf-8")
    python2 = py_sub2 / ("python.exe" if os.name == "nt" else "python")
    python2.write_text("", encoding="utf-8")
    if os.name != "nt":
        python2.chmod(0o755)
    entry2 = slot2 / "agent-dispatch.py"
    entry2.write_text("print('{}')\n", encoding="utf-8")
    (slot2 / "application.json").write_text(
        json.dumps(
            {
                "name": "agent-dispatch",
                "commands": ["agent-dispatch"],
                "root_environment": "AGENT_DISPATCH_INSTALL_DIR",
            }
        ),
        encoding="utf-8",
    )
    cv_path = app_root / "current-version"
    cv_path.write_text(f"{new_ver}\n", encoding="utf-8")
    st = cv_path.stat()
    os.utime(cv_path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))

    assert cp.resolve_claim_status("dispatch-task:task-4")["available"] is True
    assert verify_calls == 2
    assert seen_cmds[3][0] == str(python2) and str(entry2) in seen_cmds[3]


def test_resolve_claim_status_app_slot_does_not_cache_stale_snapshot_on_concurrent_switch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If current-version changes after verification reads it, the stale snapshot must
    not be cached under the new selector's fingerprint."""
    from agent_worktrees import _claim_provider_app_slot as app_slot

    app_slot.clear_app_slot_cache()
    _suite, worktrees_root, app_root, _python1, _entry1, payload_root = _stage_standalone_app(
        tmp_path,
        "agent-dispatch",
        "agent-dispatch",
        root_env="AGENT_DISPATCH_INSTALL_DIR",
    )
    new_ver = "0.30.11-dev1"
    slot2 = app_root / "versions" / new_ver
    venv2 = slot2 / ".venv"
    py_sub2 = venv2 / ("Scripts" if os.name == "nt" else "bin")
    py_sub2.mkdir(parents=True)
    (slot2 / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (venv2 / "pyvenv.cfg").write_text("home = /fake\n", encoding="utf-8")
    python2 = py_sub2 / ("python.exe" if os.name == "nt" else "python")
    python2.write_text("", encoding="utf-8")
    if os.name != "nt":
        python2.chmod(0o755)
    entry2 = slot2 / "agent-dispatch.py"
    entry2.write_text("print('{}')\n", encoding="utf-8")
    (slot2 / "application.json").write_text(
        json.dumps(
            {
                "name": "agent-dispatch",
                "commands": ["agent-dispatch"],
                "root_environment": "AGENT_DISPATCH_INSTALL_DIR",
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("AGENT_WORKTREES_PLUGINS_DIR", raising=False)
    monkeypatch.delenv("AGENT_DISPATCH_INSTALL_DIR", raising=False)
    monkeypatch.delenv("AGENT_HOME", raising=False)
    monkeypatch.setattr(peer_launch_adapter, "explicit_context", lambda: False)
    monkeypatch.setattr(app_footprint, "current", lambda: app_footprint.Layout(worktrees_root))

    switched = {"done": False}
    orig_verify = app_slot._verify_app_slot_target

    def switching_verify(suite: Path, payload: Path, cmd_stem: str) -> Any:
        result = orig_verify(suite, payload, cmd_stem)
        if not switched["done"]:
            switched["done"] = True
            cv_path = app_root / "current-version"
            cv_path.write_text(f"{new_ver}\n", encoding="utf-8")
            st = cv_path.stat()
            os.utime(cv_path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
        return result

    monkeypatch.setattr(app_slot, "_verify_app_slot_target", switching_verify)

    seen_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"exists": False}), "")

    shim = payload_root / "bin" / ("agent-dispatch.cmd" if os.name == "nt" else "agent-dispatch")

    def fake_discover(
        _plugins_root: str | os.PathLike[str] | None = None,
    ) -> tuple[dict[str, cp.ClaimProviderManifest], tuple[Any, ...]]:
        provider = cp.ClaimProviderManifest(
            namespace="dispatch-task",
            plugin="agent-dispatch@copilot-extensions",
            plugin_root=str(payload_root),
            status_command=(str(shim),),
        )
        return {"dispatch-task": provider}, ()

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(cp, "discover_claim_providers", fake_discover)

    # First call sees the switch mid-verification -> must not cache stale v1 under v2's sig.
    assert cp.resolve_claim_status("dispatch-task:task-race-1")["available"] is True
    # Second call immediately resolves and invokes v2.
    assert cp.resolve_claim_status("dispatch-task:task-race-2")["available"] is True
    assert seen_cmds[1][0] == str(python2) and str(entry2) in seen_cmds[1]




