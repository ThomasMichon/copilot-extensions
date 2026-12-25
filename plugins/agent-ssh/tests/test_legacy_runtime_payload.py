"""The ordinary explicit installer binds the payload used by the bare shim."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from time import perf_counter_ns
from unittest.mock import Mock

import pytest
from agent_procutil import no_window_kwargs
import materialize_main as mm

from agent_ssh import legacy_payload
from test_install_snapshot import _isolated_install_env, _source_version
from test_installer_fallback import _release_payload


def _preview_args(root: Path) -> tuple[list[str], Path, Path]:
    registry = root / "registry.json"
    registry.write_text(json.dumps({
        "transport": "direct", "machines": [{
            "name": "preview-example", "hostname": "preview.example.test",
            "port": 22, "user": "example", "identity_file": "~/.ssh/example-id",
        }],
    }), encoding="utf-8")
    config = root / "ssh_config"
    config_d = root / "config.d"
    config.write_text(f'Include "{config_d.as_posix()}/*"\n', encoding="utf-8")
    return [
        "refresh-mesh", "--direct-registry", str(registry), "--dry-run",
        "--ssh-config", str(config), "--config-d", str(config_d),
    ], config, config_d


def _invoke(command: list[str], env: dict[str, str], *, timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command, env=env, capture_output=True, text=True, timeout=timeout, check=False,
        **no_window_kwargs(),
    )


def _fixture_payload(root: Path, version: str) -> Path:
    payload = root / "source"
    (payload / "transports/direct").mkdir(parents=True)
    (payload / "plugin.json").write_text(json.dumps({"name": "agent-ssh", "version": version}))
    (payload / "transports/direct/module.yaml").write_text("name: direct\n")
    return payload


def test_legacy_binding_is_slot_local_and_reuses_identical_published_payload(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    prefix = runtime / "versions" / "1.2.3"
    prefix.mkdir(parents=True)
    other_slot = runtime / "versions" / "1.2.4"
    other_slot.mkdir()
    payload = _fixture_payload(tmp_path, prefix.name)

    legacy_payload.publish(runtime, prefix, payload)
    installed = legacy_payload.resolve(runtime, prefix)
    assert installed is not None
    identity = installed.stat().st_ino
    legacy_payload.publish(runtime, prefix, payload)
    assert installed.stat().st_ino == identity
    assert legacy_payload.resolve(runtime, other_slot) is None

    (installed / "transports/direct/module.yaml").write_text("name: changed\n")
    with pytest.raises(RuntimeError, match="does not match"):
        legacy_payload.resolve(runtime, prefix)


def test_mismatched_payload_does_not_publish_a_binding(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    prefix = runtime / "versions" / "1.2.3"
    prefix.mkdir(parents=True)
    payload = _fixture_payload(tmp_path, "1.2.4")
    with pytest.raises(ValueError, match="does not match the selected runtime"):
        legacy_payload.publish(runtime, prefix, payload)
    assert legacy_payload.resolve(runtime, prefix) is None


def test_module_resolution_reuses_verification_but_rejects_changed_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record_property: Callable[[str, object], None],
) -> None:
    runtime = tmp_path / "custom-installation"
    prefix = runtime / "versions" / "2.3.4"
    prefix.mkdir(parents=True)
    legacy_payload.publish(runtime, prefix, _fixture_payload(tmp_path, prefix.name))
    digest = Mock(wraps=sha256)
    monkeypatch.setattr(legacy_payload, "sha256", digest)

    def forbid_tree_scan(*_args: object, **_kwargs: object) -> str:
        pytest.fail("module lookups must not scan the transport tree")

    monkeypatch.setattr(legacy_payload._payload_io(), "_snapshot_content_sha256", forbid_tree_scan)
    start = perf_counter_ns()
    module = legacy_payload.resolve_module(prefix, "direct")
    record_property("cold_lookup_us", (perf_counter_ns() - start) // 1_000)
    assert module is not None
    start = perf_counter_ns()
    for _ in range(24):
        assert legacy_payload.resolve_module(prefix, "direct") == module
    record_property("warm_lookup_mean_us", (perf_counter_ns() - start) // 24_000)
    assert digest.call_count == 1

    module.write_text("name: changed\n")
    with pytest.raises(RuntimeError, match="does not match"):
        legacy_payload.resolve_module(prefix, "direct")
    assert digest.call_count == 2


def _native_shell() -> tuple[list[str], str]:
    if os.name == "nt":
        pwsh = shutil.which("pwsh")
        if pwsh is None:
            pytest.skip("native PowerShell is unavailable")
        return [pwsh, "-NoLogo", "-NoProfile", "-NonInteractive", "-File"], ".ps1"
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("native Bash is unavailable")
    return [bash], ".sh"


def _packaged_payload(root: Path) -> Path:
    payload = _release_payload(root)
    plugin = Path(__file__).resolve().parents[1]
    log = mm.materialize_payload_invocation_into(
        source_consumer_dir=plugin, dest_consumer_dir=payload, canonical_root=plugin.parents[1],
    )
    assert not any(entry.startswith("SKIP") for entry in log), log
    return payload


@pytest.mark.guard
def test_packaged_stamp_materializes_vendored_native_support(tmp_path: Path) -> None:
    command, extension = _native_shell()
    payload = _packaged_payload(tmp_path)
    home = tmp_path / "home"
    runtime = home / ".agent-ssh"
    helper = payload / "libs/agent-procutil/src/agent_procutil/native_owned.sh"
    assert helper.is_file()
    assert not (payload / "scripts/native_owned.sh").exists()
    result = _invoke([
        *command, str(payload / "scripts" / f"install{extension}"), "stamp",
    ], _isolated_install_env(home), timeout=80)
    assert result.returncode == 0, result.stdout + result.stderr
    snapshot = Path((runtime / "payload-dir").read_text(encoding="utf-8-sig").strip())
    assert (snapshot / "scripts/native_owned.sh").read_bytes() == helper.read_bytes()
    assert (runtime / "stamped-version").read_text(encoding="utf-8-sig").strip() == _source_version()
    assert not (runtime / "current-version").exists()


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv is required")
@pytest.mark.timeout(200)
@pytest.mark.portfolio_tier("T3")
@pytest.mark.effect("network")
@pytest.mark.effect("filesystem")
@pytest.mark.effect("process")
@pytest.mark.parametrize("custom_root", (False, True), ids=("default", "custom"))
def test_explicit_legacy_update_enables_no_provision_bare_direct_preview(
    tmp_path: Path, custom_root: bool,
) -> None:
    command, extension = _native_shell()
    payload = _packaged_payload(tmp_path)
    home = tmp_path / "home"
    env = _isolated_install_env(home)
    for key in ("AGENT_SSH_PAYLOAD_ROOT", "COPILOT_PLUGIN_ROOT", "COPILOT_EXTENSIONS_CONTEXT"):
        env.pop(key, None)
    runtime = home / ("custom runtime" if custom_root else ".agent-ssh")
    install_dir = "-InstallDir" if os.name == "nt" else "--install-dir"
    result = _invoke([
        *command, str(payload / "scripts" / f"install{extension}"), "update", install_dir, str(runtime),
    ], env, timeout=140)
    assert result.returncode == 0, result.stdout + result.stderr
    env.pop("AGENT_SSH_HOME")
    env.update(AGENT_SSH_NO_SELFPROVISION="1", PYTHONDONTWRITEBYTECODE="1")
    suffix = ".ps1" if os.name == "nt" else ""
    bare = home / ".local" / "bin" / f"agent-ssh{suffix}"
    args, config, config_d = _preview_args(tmp_path)
    registry = Path(args[2])
    before = config.read_bytes(), registry.read_bytes()
    def assert_preview(launcher: Path) -> None:
        run = _invoke([*command, str(launcher), *args], env, timeout=15)
        assert run.returncode == 0, run.stdout + run.stderr
        assert json.loads(run.stdout)["steps"][0]["aliases"] == ["preview-example"]
        assert (config.read_bytes(), registry.read_bytes()) == before
        assert not config_d.exists()

    if not custom_root:
        assert_preview(payload / "bin" / f"agent-ssh{suffix}")
    assert_preview(bare)
    payload.rename(tmp_path / "retained-source")
    assert_preview(bare)
    assert not (runtime / "payload-dir").exists()
