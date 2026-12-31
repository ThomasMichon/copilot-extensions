"""Forced isolated runtime repair must reconcile a missing same-version command."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_worktrees import __main__ as core
from agent_worktrees import reconcile, update_cli, update_options, update_runtime, update_runtime_plan

pytestmark = pytest.mark.usefixtures("payload_subprocess_double")


@pytest.mark.parametrize("kind", ["module", "registered"])
def test_same_version_missing_ssh_binstub_reaches_only_its_installer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    engine, peer = tmp_path / "agent-worktrees", tmp_path / "agent-ssh"
    for payload in (engine, peer):
        (payload / "scripts").mkdir(parents=True)
        (payload / "scripts/install.sh").write_text("exit 0\n", encoding="utf-8")
        (payload / "plugin.json").write_text(json.dumps({
            "name": payload.name, "version": "2", "runtimeScope": "universal",
        }), encoding="utf-8")
    calls: list[list[str]] = []
    planned: list[str] = []
    if kind == "module":
        (engine / "modules.json").write_text(
            json.dumps({"modules": [{"name": peer.name}]}), encoding="utf-8",
        )
    target = update_runtime._RegisteredPluginTarget(
        context=engine.parent, activation=update_runtime._PluginActivation.ACTIVE,
    )
    monkeypatch.setattr(core, "_registered_plugin_targets", lambda: {peer.name: target})
    monkeypatch.setattr(core, "_resolve_copilot", lambda: "copilot")
    monkeypatch.setattr(core, "_find_installed_plugin_dir", lambda: engine)
    monkeypatch.setattr(core, "_invocation_update_context", lambda: tmp_path)
    monkeypatch.setattr("agent_worktrees.config.detect_platform", lambda: "linux")
    monkeypatch.setattr(reconcile, "core_installed_payload_dir", lambda name: peer)
    monkeypatch.setattr(reconcile, "runtime_deployed_version", lambda *args, **kwargs: "2")
    monkeypatch.setattr(update_runtime, "_machine_gate_blocks", lambda *args: False)
    monkeypatch.setattr(update_runtime_plan, "_runtime_footprint_current", lambda step: True)

    def environment(name: str, payload: Path) -> tuple[dict[str, str], Path]:
        planned.append(name)
        return {"PLAN_TARGET": name}, payload

    monkeypatch.setattr(reconcile, "runtime_installer_environment", environment)
    binstub = peer / "bin" / "agent-ssh"
    assert not binstub.exists()

    def install(*args: Any, **kwargs: Any) -> SimpleNamespace:
        assert kwargs["cwd"] == peer
        binstub.parent.mkdir()
        binstub.write_text("fixture command\n", encoding="utf-8")
        calls.append(["runtime", peer.name])
        return SimpleNamespace(status="OK")

    monkeypatch.setattr(update_runtime, "_run_human_installer", install)
    parser = argparse.ArgumentParser()
    update_options.add_update_options(parser)
    flags = [
        "--phase", "runtimes", "--plugin", peer.name, "--auto", "--no-manager",
    ]
    # --no-manager belongs to the outer update parser.
    parser.add_argument("--no-manager", action="store_true")
    ordinary = parser.parse_args(flags)
    update_options.validate_auth_flags(ordinary)
    assert update_cli._update_in_plugin_steps(ordinary) == 0
    assert not binstub.exists() and not calls
    planned.clear()

    forced = parser.parse_args([*flags, "--force-runtime", peer.name])
    update_options.validate_auth_flags(forced)
    assert update_cli._update_in_plugin_steps(forced) == 0
    assert binstub.read_text(encoding="utf-8") == "fixture command\n"
    assert calls == [["runtime", peer.name]]
    assert planned == [peer.name]
