"""Agent Machines explicit lifecycle adapters share one receipt-authorized engine."""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from .managed_command_fixture import prepared_python_inputs

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "cell_lifecycle.py"
spec = importlib.util.spec_from_file_location("machines_cell_lifecycle_test", SCRIPT)
assert spec and spec.loader
engine = importlib.util.module_from_spec(spec)
spec.loader.exec_module(engine)
ic = engine.ic


def write(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value) + "\n", encoding="utf-8")


def fixture(
    tmp_path: Path, *, name: str = "alpha", versions: tuple[str, ...] = ("1.0.0",),
) -> tuple[Path, argparse.Namespace]:
    payload_version = versions[0] if versions else "1.0.0"
    payload = tmp_path / name
    payload.mkdir(parents=True)
    (payload / "content").write_text("payload", encoding="utf-8")
    write(payload / "plugin.json", {"name": "agent-machines", "version": payload_version})
    stamped = ic.stamp_context(
        payload_root=payload, plugin_id="agent-machines", payload_version=payload_version, payload_origin="explicit",
        expected_namespace_generation=0, expected_install_generation=0,
        durable_home=tmp_path / "d", source_descriptor={"source": "github", "repo": f"example-org/{name}"},
        marketplace_key=name, environment={},
    )
    root = Path(stamped["pluginRoot"])
    for version in versions:
        snapshot = root / "snapshots" / version
        snapshot.mkdir(parents=True)
        (snapshot / "content").write_text("snapshot", encoding="utf-8")
        common = dict(context=stamped["installReceipt"], expected_marketplace_id=stamped["marketplaceId"],
                      expected_plugin_id="agent-machines", durable_home=tmp_path / "d",
                      snapshot_id=version, environment={})
        ic.stamp_snapshot_provenance(**common, expected_namespace_generation=stamped["namespaceGeneration"],
                                     expected_install_generation=stamped["generation"])
        ic.provision_runtime_slot(**common, runtime_version=version)
        slot = root / "versions" / version
        python = slot / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        python.parent.mkdir()
        python.write_text("synthetic interpreter", encoding="utf-8")
        (slot / "pyvenv.cfg").write_text("home = synthetic\n", encoding="utf-8")
        write(slot / ".install-complete.json", {
            "version": version, "completed_at": "2026-01-01T00:00:00Z", "pid": 0,
            "payload_hash": ic._snapshot_content_sha256(snapshot),
        })
        ic.complete_runtime_slot(**common, runtime_version=version,
                                 expected_payload_root=payload, expected_payload_version=payload_version)
    args = argparse.Namespace(
        action="cell-repair", context=stamped["installReceipt"], durable_home=str(tmp_path / "d"),
        expected_marketplace_id=stamped["marketplaceId"], expected_payload_root=str(payload),
        expected_payload_version=payload_version, snapshot_id=payload_version, runtime_version=payload_version,
        expected_namespace_generation=stamped["namespaceGeneration"], expected_install_generation=stamped["generation"],
        expected_activation_generation=None, expected_tombstone_activation_generation=None,
        expect_tombstone_absent=False,
        expected_current_version=None, expect_current_absent=True,
        expected_last_known_good_version=None, expect_last_known_good_absent=True,
    )
    return root, args


def select(args: argparse.Namespace, version: str | None = "1.0.0") -> None:
    args.expected_current_version = args.expected_last_known_good_version = version
    args.expect_current_absent = args.expect_last_known_good_absent = version is None


def legacy_state(profile: Path) -> tuple[Path, Path]:
    root = profile / ".agent-machines"
    root.mkdir(parents=True, exist_ok=True)
    (root / "legacy.txt").write_text("legacy state\n", encoding="utf-8")
    command = profile / ".local" / "bin" / "agent-machines"
    command.parent.mkdir(parents=True, exist_ok=True)
    command.write_text("legacy wrapper\n", encoding="utf-8")
    return root, command


def adapter(
    style: str, args: argparse.Namespace, *, omit: tuple[str, ...] = (),
    env: dict[str, str] | None = None, powershell_host: str | None = None,
) -> subprocess.CompletedProcess[str]:
    uv, _, store = prepared_python_inputs("cpython@3.11.18", running_store=True)
    env = dict(os.environ if env is None else env)
    env.update(UV_PYTHON_INSTALL_DIR=str(store), UV_OFFLINE="1", UV_PYTHON_DOWNLOADS="never")
    env["PATH"] = os.pathsep.join((str(uv.parent), env.get("PATH", "")))
    host = powershell_host or shutil.which("pwsh") or shutil.which("powershell")
    if style == "powershell":
        assert host is not None
        command = [host, "-NoProfile", "-File", str(SCRIPT.with_name("init.ps1")), "-Action", args.action]
    else:
        command = ["bash", str(SCRIPT.with_name("init.sh")), args.action]
    for key, value in vars(args).items():
        if key == "action" or key in omit or value is None or value is False:
            continue
        name = "--" + key.replace("_", "-") if style == "bash" else "-" + "".join(p.capitalize() for p in key.split("_"))
        command.append(name)
        if value is not True:
            command.append(str(value))
    return subprocess.run(
        command, text=True, encoding="utf-8", capture_output=True, timeout=30, env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


STYLES = (["bash"] if os.name != "nt" and shutil.which("bash") else []) + (
    ["powershell"] if shutil.which("pwsh") or shutil.which("powershell") else []
)


OUTPUT_STYLES = ([pytest.param("bash", None, id="bash")] if "bash" in STYLES else []) + [
    pytest.param("powershell", host, id=name)
    for name in ("pwsh", "powershell.exe")
    if (name == "pwsh" or os.name == "nt") and (host := shutil.which(name))
]


@pytest.mark.parametrize(("style", "host"), OUTPUT_STYLES)
@pytest.mark.parametrize("requested", [False, True])
def test_native_adapter_retains_plain_json_with_requested_output(
    tmp_path: Path, style: str, host: str | None, requested: bool,
) -> None:
    root, args = fixture(tmp_path / "context caf\u00e9")
    env = dict(os.environ)
    env.pop("COPILOT_EXTENSIONS_HUMAN_UTF8", None)
    if requested:
        env["COPILOT_EXTENSIONS_HUMAN_UTF8"] = "1"
    result = adapter(style, args, env=env, powershell_host=host)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["schema"] == "copilot-extensions.agent-machines-lifecycle"
    assert report["reason"] == "cell-repaired"
    assert report["context"] == str(root / "install.json")
    assert result.stdout == json.dumps(report, separators=(",", ":")) + "\n"
    assert result.stderr == ""


@pytest.mark.parametrize("style", STYLES)
@pytest.mark.parametrize("transition", ["repair", "healthy", "uninstall", "replay"])
def test_adapters_repair_uninstall_preserve_isolate_replay(
    tmp_path: Path, style: str, transition: str,
) -> None:
    # Replay starts from the empty owned state verified by the uninstall case.
    versions = () if transition == "replay" else ("1.0.0", "2.0.0")
    root, args = fixture(tmp_path, versions=versions)
    if transition == "replay":
        for name in ("versions", "snapshots"):
            (root / name).mkdir()
    peer, _ = fixture(tmp_path, name="beta")
    immutable = {p: p.read_bytes() for p in root.rglob("*.json")}
    state = root / "state" / "inventory.json"
    write(state, {"keep": True})
    peer_before = {p: p.read_bytes() for p in peer.rglob("*") if p.is_file()}
    if transition in {"healthy", "uninstall"}:
        assert engine.lifecycle(args)["reason"] == "cell-repaired"
        select(args)
    if transition == "uninstall":
        for name in ("run", "logs", "cache", "launchers"):
            write(root / name / "derived.json", {"generated": True})
    if transition in {"uninstall", "replay"}:
        args.action = "cell-uninstall"
    result = adapter(style, args)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    if transition in {"repair", "healthy"}:
        assert report["reason"] == (
            "cell-repaired" if transition == "repair" else "cell-repair-healthy"
        ), report
        assert all(p.read_bytes() == content for p, content in immutable.items())
    else:
        if transition == "uninstall":
            assert report["reason"] == "cell-uninstalled", report
            assert report["removed"][:2] == ["current-version", "last-known-good"]
        else:
            assert report["status"] == "preserved", report
        assert not list((root / "versions").iterdir())
        assert not list((root / "snapshots").iterdir())
    assert state.read_text().strip() == '{"keep": true}'
    assert all(p.read_bytes() == content for p, content in peer_before.items())
    assert (root / "install.json").read_bytes() == immutable[root / "install.json"]


@pytest.mark.parametrize("style", STYLES)
def test_ambient_context_cannot_authorize_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, style: str,
) -> None:
    root, args = fixture(tmp_path)
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", args.context)
    for action in ("cell-repair", "cell-uninstall"):
        args.action = action
        result = adapter(style, args, omit=("context",))
        assert result.returncode != 0
    assert not (root / "deploy-manifest.json").exists()


@pytest.mark.parametrize("style", STYLES)
def test_lifecycle_requires_matching_plugin_maintenance_token(
    tmp_path: Path, style: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, args = fixture(tmp_path)
    profile = tmp_path / "profile"
    profile.mkdir()
    # This receipt fixture represents a native profile, not the runner's guest identity.
    monkeypatch.setattr(engine.ic, "_is_wsl_guest", lambda: False)
    entered = engine.ic.enter_maintenance(
        scope="plugin",
        owner="test-owner",
        reason="upgrade",
        expected_duration_seconds=300,
        durable_home=args.durable_home,
        context=args.context,
        expected_marketplace_id=args.expected_marketplace_id,
        expected_plugin_id="agent-machines",
        environment={},
        os_profile=profile,
        platform="windows" if os.name == "nt" else "posix",
        wsl_distro=None,
    )

    result = adapter(style, args)
    assert result.returncode != 0
    assert "--maintenance-token" in result.stderr

    args.maintenance_token = "wrong-token"
    wrong = adapter(style, args)
    assert wrong.returncode != 0
    assert "does not match" in wrong.stderr

    args.maintenance_token = entered["token"]
    allowed = adapter(style, args)
    assert allowed.returncode == 0, allowed.stderr
    assert json.loads(allowed.stdout)["reason"] == "cell-repaired"
    assert root.joinpath("maintenance").exists()


@pytest.mark.parametrize("style", STYLES)
def test_legacy_attribution_adapters_publish_tombstone_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, style: str,
) -> None:
    if os.name != "nt":
        pytest.skip("subprocess adapter attribution uses the real POSIX profile; direct governance tests cover POSIX")
    root, args = fixture(tmp_path)
    profile = tmp_path / "profile"
    profile.mkdir()
    legacy, command = legacy_state(profile)
    env = os.environ.copy()
    env.update({"HOME": str(profile), "USERPROFILE": str(profile)})
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    args.action = "cell-attribute-legacy"
    args.maintenance_token = None

    first = adapter(style, args, env=env)
    assert first.returncode == 0, first.stderr
    first_payload = json.loads(first.stdout)
    assert first_payload["reason"] == "legacy-attributed"
    assert first_payload["tombstoneChanged"] is True
    assert first_payload["activationChanged"] is True
    assert {item["identity"] for item in first_payload["attributedItems"]} == {
        ".agent-machines",
        ".local/bin/agent-machines",
    }
    tombstone = legacy / ".installation-ownership.json"
    activation = root / "installation-activation.json"
    assert tombstone.exists()
    assert activation.exists()
    preserved_tombstone = tombstone.read_bytes()
    preserved_activation = activation.read_bytes()

    second = adapter(style, args, env=env)
    assert second.returncode == 0, second.stderr
    second_payload = json.loads(second.stdout)
    assert second_payload["reason"] == "already-attributed"
    assert second_payload["tombstoneChanged"] is False
    assert second_payload["activationChanged"] is False
    assert tombstone.read_bytes() == preserved_tombstone
    assert activation.read_bytes() == preserved_activation
    assert command.read_text(encoding="utf-8") == "legacy wrapper\n"


@pytest.mark.parametrize("style", STYLES)
def test_deactivate_adapters_roll_back_attribution_and_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, style: str,
) -> None:
    if os.name != "nt":
        pytest.skip("subprocess adapter deactivation uses the real POSIX profile; direct governance tests cover POSIX")
    root, args = fixture(tmp_path)
    profile = tmp_path / "profile"
    profile.mkdir()
    legacy, _command = legacy_state(profile)
    env = os.environ.copy()
    env.update({"HOME": str(profile), "USERPROFILE": str(profile)})
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    args.action = "cell-attribute-legacy"

    attributed = adapter(style, args, env=env)
    assert attributed.returncode == 0, attributed.stderr
    activation_generation = json.loads(attributed.stdout)["activationGeneration"]

    args.action = "cell-deactivate"
    args.expected_activation_generation = activation_generation
    args.expected_tombstone_activation_generation = activation_generation
    args.expect_tombstone_absent = False
    first = adapter(style, args, env=env)
    assert first.returncode == 0, first.stderr
    first_payload = json.loads(first.stdout)
    assert first_payload["reason"] == "legacy-attribution-rolled-back"
    assert first_payload["recordChanged"] is True
    assert not (legacy / ".installation-ownership.json").exists()
    activation = json.loads((root / "installation-activation.json").read_text(encoding="utf-8"))
    assert activation["mode"] == "legacy"
    assert activation["state"] == "deactivated"

    second = adapter(style, args, env=env)
    assert second.returncode == 0, second.stderr
    assert json.loads(second.stdout)["reason"] == "already-rolled-back"


def test_legacy_attribution_refuses_without_legacy_lock_or_install_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _root, args = fixture(tmp_path)
    profile = tmp_path / "profile"
    profile.mkdir()
    legacy_state(profile)
    monkeypatch.setattr(
        engine.ic,
        "_current_environment",
        lambda **_kwargs: (
            {
                "platform": "windows" if os.name == "nt" else "posix",
                "homeRealPath": str(profile.resolve()),
                "wslDistro": None,
            },
            profile.resolve(),
        ),
    )
    monkeypatch.setenv("HOME", str(profile))
    monkeypatch.setenv("USERPROFILE", str(profile))
    args.action = "cell-attribute-legacy"

    @contextmanager
    def failing_lock(_path: Path) -> Iterator[None]:
        raise ic.InstallationContextError("legacy lock remained busy")
        yield

    monkeypatch.setattr(engine, "provisioning_lock", failing_lock)
    with pytest.raises(ic.InstallationContextError, match="legacy lock remained busy"):
        engine.lifecycle(args)

    monkeypatch.undo()
    monkeypatch.setattr(
        engine.ic,
        "_current_environment",
        lambda **_kwargs: (
            {
                "platform": "windows" if os.name == "nt" else "posix",
                "homeRealPath": str(profile.resolve()),
                "wslDistro": None,
            },
            profile.resolve(),
        ),
    )
    monkeypatch.setenv("HOME", str(profile))
    monkeypatch.setenv("USERPROFILE", str(profile))
    legacy_state(profile)
    original_acquire = ic._DirectoryLock.acquire

    def fail_install(self: Any) -> None:
        if self.kind == "install":
            raise ic.InstallationContextError("Installation lock remained busy.")
        original_acquire(self)

    monkeypatch.setattr(ic._DirectoryLock, "acquire", fail_install)
    with pytest.raises(ic.InstallationContextError, match="remained busy"):
        engine.lifecycle(args)


def test_deactivate_requires_matching_plugin_maintenance_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, args = fixture(tmp_path)
    profile = tmp_path / "profile"
    profile.mkdir()
    legacy_state(profile)
    monkeypatch.setattr(
        engine.ic,
        "_current_environment",
        lambda **_kwargs: (
            {
                "platform": "windows" if os.name == "nt" else "posix",
                "homeRealPath": str(profile.resolve()),
                "wslDistro": None,
            },
            profile.resolve(),
        ),
    )
    monkeypatch.setenv("HOME", str(profile))
    monkeypatch.setenv("USERPROFILE", str(profile))
    args.action = "cell-attribute-legacy"
    attributed = engine.lifecycle(args)

    token = engine.ic.enter_maintenance(
        scope="plugin",
        owner="test-owner",
        reason="rollback",
        expected_duration_seconds=300,
        durable_home=args.durable_home,
        context=args.context,
        expected_marketplace_id=args.expected_marketplace_id,
        expected_plugin_id="agent-machines",
        environment={},
        os_profile=profile,
        platform="windows" if os.name == "nt" else "posix",
        wsl_distro=None,
    )["token"]

    args.action = "cell-deactivate"
    args.expected_activation_generation = attributed["activationGeneration"]
    args.expected_tombstone_activation_generation = attributed["activationGeneration"]
    args.expect_tombstone_absent = False
    args.maintenance_token = None
    with pytest.raises(ic.InstallationContextError, match="--maintenance-token"):
        engine.lifecycle(args)

    args.maintenance_token = "wrong-token"
    with pytest.raises(ic.InstallationContextError, match="does not match"):
        engine.lifecycle(args)

    args.maintenance_token = token
    result = engine.lifecycle(args)
    assert result["reason"] == "legacy-attribution-rolled-back"
    assert root.joinpath("maintenance").exists()


def test_deactivate_refuses_without_legacy_lock_or_install_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _root, args = fixture(tmp_path)
    profile = tmp_path / "profile"
    profile.mkdir()
    legacy_state(profile)
    monkeypatch.setattr(
        engine.ic,
        "_current_environment",
        lambda **_kwargs: (
            {
                "platform": "windows" if os.name == "nt" else "posix",
                "homeRealPath": str(profile.resolve()),
                "wslDistro": None,
            },
            profile.resolve(),
        ),
    )
    monkeypatch.setenv("HOME", str(profile))
    monkeypatch.setenv("USERPROFILE", str(profile))
    args.action = "cell-attribute-legacy"
    attributed = engine.lifecycle(args)
    args.action = "cell-deactivate"
    args.expected_activation_generation = attributed["activationGeneration"]
    args.expected_tombstone_activation_generation = attributed["activationGeneration"]
    args.expect_tombstone_absent = False

    @contextmanager
    def failing_lock(_path: Path) -> Iterator[None]:
        raise ic.InstallationContextError("legacy lock remained busy")
        yield

    monkeypatch.setattr(engine, "provisioning_lock", failing_lock)
    with pytest.raises(ic.InstallationContextError, match="legacy lock remained busy"):
        engine.lifecycle(args)

    monkeypatch.undo()
    monkeypatch.setattr(
        engine.ic,
        "_current_environment",
        lambda **_kwargs: (
            {
                "platform": "windows" if os.name == "nt" else "posix",
                "homeRealPath": str(profile.resolve()),
                "wslDistro": None,
            },
            profile.resolve(),
        ),
    )
    monkeypatch.setenv("HOME", str(profile))
    monkeypatch.setenv("USERPROFILE", str(profile))
    original_acquire = ic._DirectoryLock.acquire

    def fail_install(self: Any) -> None:
        if self.kind == "install":
            raise ic.InstallationContextError("Installation lock remained busy.")
        original_acquire(self)

    monkeypatch.setattr(ic._DirectoryLock, "acquire", fail_install)
    with pytest.raises(ic.InstallationContextError, match="remained busy"):
        engine.lifecycle(args)


def test_retire_legacy_global_binstub_requires_health_then_replays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, args = fixture(tmp_path)
    profile = tmp_path / "profile"
    profile.mkdir()
    legacy, command = legacy_state(profile)
    monkeypatch.setattr(
        engine.ic,
        "_current_environment",
        lambda **_kwargs: (
            {
                "platform": "windows" if os.name == "nt" else "posix",
                "homeRealPath": str(profile.resolve()),
                "wslDistro": None,
            },
            profile.resolve(),
        ),
    )
    monkeypatch.setenv("HOME", str(profile))
    monkeypatch.setenv("USERPROFILE", str(profile))

    args.action = "cell-attribute-legacy"
    attributed = engine.lifecycle(args)

    args.action = "cell-retire-legacy"
    args.expected_activation_generation = attributed["activationGeneration"]
    blocked = engine.lifecycle(args)
    assert blocked["status"] == "preserved"
    assert blocked["reason"] == "runtime-selection-mismatch"
    assert command.exists()

    args.action = "cell-repair"
    repaired = engine.lifecycle(args)
    assert repaired["reason"] == "cell-repaired"

    args.action = "cell-retire-legacy"
    retired = engine.lifecycle(args)
    assert retired["status"] == "ready"
    assert retired["reason"] == "legacy-compatibility-retired"
    assert retired["health"]["status"] == "ready"
    assert not command.exists()
    assert legacy.exists()
    record = Path(retired["record"])
    payload = json.loads(record.read_text(encoding="utf-8"))
    assert payload["target"]["id"] == "global-binstubs"
    assert any(item["disposition"] == "removed" for item in payload["result"]["items"])

    replay = engine.lifecycle(args)
    assert replay["status"] == "ready"
    assert replay["reason"] == "already-retired"
    assert record.exists()


@pytest.mark.parametrize("style", STYLES)
def test_retire_legacy_binstub_adapters_publish_record_and_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, style: str,
) -> None:
    if os.name != "nt":
        pytest.skip("subprocess adapter retirement uses the real POSIX profile; direct governance tests cover POSIX")
    _root, args = fixture(tmp_path)
    profile = tmp_path / "profile"
    profile.mkdir()
    legacy, command = legacy_state(profile)
    env = os.environ.copy()
    env.update({"HOME": str(profile), "USERPROFILE": str(profile)})
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)

    args.action = "cell-attribute-legacy"
    attributed = adapter(style, args, env=env)
    assert attributed.returncode == 0, attributed.stderr
    args.expected_activation_generation = json.loads(attributed.stdout)["activationGeneration"]

    args.action = "cell-repair"
    repaired = adapter(style, args, env=env)
    assert repaired.returncode == 0, repaired.stderr
    assert json.loads(repaired.stdout)["reason"] == "cell-repaired"

    args.action = "cell-retire-legacy"
    first = adapter(style, args, env=env)
    assert first.returncode == 0, first.stderr
    first_payload = json.loads(first.stdout)
    assert first_payload["reason"] == "legacy-compatibility-retired"
    assert first_payload["recordChanged"] is True
    assert first_payload["health"]["status"] == "ready"
    assert not command.exists()
    assert legacy.exists()

    second = adapter(style, args, env=env)
    assert second.returncode == 0, second.stderr
    second_payload = json.loads(second.stdout)
    assert second_payload["reason"] == "already-retired"
    assert second_payload["recordChanged"] is False
    assert Path(second_payload["record"]).exists()


@pytest.mark.parametrize("case", ["missing-completion", "bad-completion", "missing-snapshot", "changed-payload", "foreign-marketplace", "linked-manifest"])
def test_repair_refuses_missing_or_foreign_immutable_evidence(tmp_path: Path, case: str) -> None:
    root, args = fixture(tmp_path)
    completion = root / "versions" / "1.0.0" / ".runtime-slot-completion.json"
    before = completion.read_bytes()
    if case == "missing-completion":
        completion.unlink()
    elif case == "bad-completion":
        completion.write_text("{}", encoding="utf-8")
    elif case == "missing-snapshot":
        (root / "snapshots" / "1.0.0" / "content").unlink()
    elif case == "changed-payload":
        args.expected_payload_version = "foreign"
    elif case == "foreign-marketplace":
        args.expected_marketplace_id = "foreign--0123456789abcdef"
    else:
        try:
            (root / "deploy-manifest.json").symlink_to(completion)
        except OSError:
            pytest.skip("symlink creation unavailable")
    with pytest.raises((ic.InstallationContextError, OSError)):
        engine.lifecycle(args)
    assert not (root / "current-version").exists()
    if case not in {"missing-completion", "bad-completion"}:
        assert completion.read_bytes() == before


@pytest.mark.parametrize("marker", ["current", "lkg", "generation"])
def test_generation_and_selection_cas_refuse_without_mutation(tmp_path: Path, marker: str) -> None:
    root, args = fixture(tmp_path)
    if marker == "generation":
        args.expected_install_generation += 1
    else:
        (root / ("current-version" if marker == "current" else "last-known-good")).write_text("2.0.0\n", encoding="utf-8")
    for action in ("cell-repair", "cell-uninstall"):
        args.action = action
        result = engine.lifecycle(args)
        assert result["status"] == "revalidation-required"
        assert not result["changed"]
    assert (root / "versions" / "1.0.0").is_dir()


@pytest.mark.parametrize("case", ["unowned-slot", "foreign-snapshot", "unknown-artifact", "linked-cache", "live", "foreign-manifest", "invalid-manifest", "foreign-selection", "malformed-source"])
def test_uninstall_preflight_preserves_selection_on_ambiguity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    root, args = fixture(tmp_path)
    engine.lifecycle(args)
    select(args)
    if case == "unowned-slot":
        (root / "versions" / "2.0.0").mkdir()
    elif case == "foreign-snapshot":
        write(root / "snapshots" / "1.0.0" / "snapshot-provenance.json", {})
    elif case == "unknown-artifact":
        (root / "unknown").write_text("preserve", encoding="utf-8")
    elif case == "linked-cache":
        try:
            (root / "cache").symlink_to(tmp_path, target_is_directory=True)
        except OSError:
            pytest.skip("symlink creation unavailable")
    elif case == "live":
        monkeypatch.setattr(engine.vr, "_versions_with_live_process", lambda root: {"1.0.0"})
    elif case == "invalid-manifest":
        (root / "deploy-manifest.json").write_text("{", encoding="utf-8")
    else:
        manifest = json.loads((root / "deploy-manifest.json").read_bytes())
        if case == "foreign-selection":
            manifest["runtime"]["selectedBy"]["version"] = "foreign"
        elif case == "malformed-source":
            manifest["source"]["kind"] = []
        else:
            manifest["installation"]["pluginId"] = "foreign"
        write(root / "deploy-manifest.json", manifest)
    args.action = "cell-uninstall"
    with pytest.raises((ic.InstallationContextError, OSError)):
        engine.lifecycle(args)
    assert (root / "current-version").read_text().strip() == "1.0.0"
    assert (root / "versions" / "1.0.0").is_dir()


def test_uninstall_revalidates_before_each_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, args = fixture(tmp_path)
    engine.lifecycle(args)
    select(args)
    args.action = "cell-uninstall"
    original = Path.unlink

    def drift(path: Path, *a: Any, **kw: Any) -> None:
        result = original(path, *a, **kw)
        if path == root / "current-version":
            document = json.loads((root / "install.json").read_bytes())
            document["generation"] += 1
            write(root / "install.json", document)
        return result

    monkeypatch.setattr(Path, "unlink", drift)
    result = engine.lifecycle(args)
    assert result["status"] == "revalidation-required"
    assert (root / "last-known-good").exists()
    assert (root / "versions" / "1.0.0").is_dir()


def test_repair_recreates_invalid_derived_manifest_only(tmp_path: Path) -> None:
    root, args = fixture(tmp_path)
    (root / "deploy-manifest.json").write_text("{", encoding="utf-8")
    state = root / "state" / "config"
    state.parent.mkdir()
    state.write_text("preserve", encoding="utf-8")
    assert engine.lifecycle(args)["reason"] == "cell-repaired"
    assert state.read_text() == "preserve"
    assert not (root / "launchers").exists()


def test_uninstall_preserves_external_hardlinks_and_removes_all_owned_slots(tmp_path: Path) -> None:
    root, args = fixture(tmp_path, versions=("1.0.0", "2.0.0"))
    cache = tmp_path / "external-cache"
    cache.write_bytes(b"shared package bytes")
    for version in ("1.0.0", "2.0.0"):
        os.link(cache, root / "versions" / version / "shared-package")
    engine.lifecycle(args)
    select(args)
    args.action = "cell-uninstall"
    result = engine.lifecycle(args)
    assert result["reason"] == "cell-uninstalled"
    assert not list((root / "versions").iterdir())
    assert cache.read_bytes() == b"shared package bytes"


@pytest.mark.skipif(not (shutil.which("pwsh") or shutil.which("powershell")), reason="PowerShell unavailable")
def test_uninstall_accepts_actual_powershell_installer_manifest(tmp_path: Path) -> None:
    root, args = fixture(tmp_path)
    engine.lifecycle(args)
    select(args)
    source = SCRIPT.with_name("init.ps1").read_text(encoding="utf-8")
    body = source.split("function Write-CellDeployManifest {", 1)[1].split("\nfunction Get-CellSnapshotOwnerText", 1)[0]
    def quote(value: str | Path) -> str:
        return "'" + str(value).replace("'", "''") + "'"
    harness = tmp_path / "manifest.ps1"
    harness.write_text(
        "$SourceRuntimeIdentity = $null\nfunction Assert-SourceRuntimeIdentity {}\n"
        "function Write-CellDeployManifest {" + body + "\n"
        "Write-CellDeployManifest "
        f"-PluginRoot {quote(root)} -SourcePluginDir {quote(args.expected_payload_root)} "
        f"-SourceVersion '1.0.0' -RuntimeSlot {quote(root / 'versions' / '1.0.0')} "
        f"-RuntimeVersion '1.0.0' -ContextPath {quote(args.context)} "
        f"-MarketplaceId {quote(args.expected_marketplace_id)}\n",
        encoding="utf-8",
    )
    host = shutil.which("pwsh") or shutil.which("powershell")
    assert host is not None
    produced = subprocess.run([host, "-NoProfile", "-File", str(harness)],
                              capture_output=True, text=True, timeout=30)
    assert produced.returncode == 0, produced.stderr
    args.action = "cell-uninstall"
    assert engine.lifecycle(args)["reason"] == "cell-uninstalled"
