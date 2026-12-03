"""Native startup policy cannot be replaced by cwd or renew inherited passwords."""

from __future__ import annotations

import io
import json
import sys
import time
from argparse import Namespace
from pathlib import Path

import pytest

from agent_vault import config, cutover, extensions, service, service_generation, service_logging
from agent_vault.extensions import ExtensionRegistry


@pytest.fixture
def native_policy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    path = tmp_path / "native.json"
    monkeypatch.setenv(config.CONFIG_ENV, str(path))
    monkeypatch.delenv("VAULT_PASSWORD_TTL", raising=False)
    monkeypatch.setattr(service, "PASSWORD_TTL", 3600)
    monkeypatch.setattr(service_logging, "configure_logging", lambda *_a, **_kw: None)
    monkeypatch.setattr(service.VaultService, "initialize", lambda _self: None)
    registry = ExtensionRegistry()
    registry._loaded = True
    monkeypatch.setattr(extensions, "_REGISTRY", registry)
    return path


def prepare(*, handoff: bool = False) -> service.VaultService:
    return service._prepare_service(Namespace(
        verbose=False, persistent=True, handoff_stdin=handoff,
    ))


@pytest.mark.parametrize("windows", [False, True])
@pytest.mark.parametrize("foreign", [False, True])
def test_native_startup_policy_survives_cwd_and_remains_absolute(
    native_policy: Path, monkeypatch: pytest.MonkeyPatch, windows: bool, foreign: bool,
) -> None:
    monkeypatch.delenv(config.CONFIG_ENV)
    machine = native_policy.parent / "machine"
    monkeypatch.setattr(config, "IS_WINDOWS", windows)
    monkeypatch.setenv("APPDATA" if windows else "XDG_CONFIG_HOME", str(machine))
    path = config.default_config_path()
    path.parent.mkdir(parents=True)
    path.write_text('{"password_ttl_seconds":7200}', encoding="utf-8")
    cwd = native_policy.parent / ("foreign" if foreign else "neutral")
    cwd.mkdir()
    if foreign:
        (cwd / ".agent-vault.json").write_text(
            '{"password_ttl_seconds":0}', encoding="utf-8",
        )
    monkeypatch.chdir(cwd)
    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    vault = prepare()
    kpdb = str(native_policy.parent / "fixture.kdbx")
    monkeypatch.setattr(service, "resolve_kpdb", lambda **_kw: kpdb)
    vault._default_kpdb = kpdb
    vault.cli._cli_path = "synthetic-keepass"
    vault.cli.set_password(kpdb, "fixture-master")
    vault._password_set_at[kpdb] = clock[0]
    vault.cache[(kpdb, "fixture", "password")] = "fixture-value"
    path.write_text('{"password_ttl_seconds":86400}', encoding="utf-8")
    clock[0] += 3600
    status = vault.handle_request({"action": "ping"})
    assert status["daemon_persistent"] is True
    assert status["password_lifetime"]["remaining_seconds"] == 3600
    clock[0] += 3600
    assert vault.handle_request({"action": "ping"})["password_lifetime"]["state"] == "locked"
    assert not vault.cli.has_password(kpdb)
    assert vault.cache == {}
    assert vault.ttl_override == 0


def test_missing_native_policy_preserves_generic_default(native_policy: Path) -> None:
    assert prepare().password_ttl == 3600


def test_posix_resident_preserves_relative_native_selector(
    native_policy: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    launch_dir = native_policy.parent
    daemon_dir = launch_dir / "daemon"
    daemon_dir.mkdir()
    native_policy.write_text('{"password_ttl_seconds":7200}', encoding="utf-8")
    (daemon_dir / native_policy.name).write_text('{"password_ttl_seconds":0}', encoding="utf-8")
    monkeypatch.chdir(launch_dir)
    monkeypatch.setenv(config.CONFIG_ENV, native_policy.name)
    monkeypatch.setattr(sys, "argv", ["agent_vault.service"])
    monkeypatch.setattr(service, "IS_WINDOWS", False)
    monkeypatch.setattr(service_generation, "generation_running", lambda: False)

    def detach() -> bool:
        monkeypatch.chdir(daemon_dir)
        native_policy.write_text('{"password_ttl_seconds":false}', encoding="utf-8")
        return True

    ttls: list[int] = []

    def run(
        args: Namespace, *, handoff_payload: dict[str, object] | None, handoff_consumed: bool,
        password_ttl: int,
    ) -> None:
        assert Path.cwd().resolve() == daemon_dir.resolve()
        vault = service._prepare_service(
            args, handoff_payload=handoff_payload, handoff_consumed=handoff_consumed,
            password_ttl=password_ttl,
        )
        ttls.append(vault.password_ttl)

    monkeypatch.setattr(service, "daemonize_unix", detach)
    monkeypatch.setattr(service, "_run_resident", run)
    service.main()
    assert ttls == [7200]


@pytest.mark.parametrize("windows", [False, True])
@pytest.mark.parametrize("foreground", [False, True])
@pytest.mark.parametrize("document", ['{"password_ttl_seconds":false}', "{"])
def test_main_refuses_invalid_policy_before_handoff_or_detachment(
    native_policy: Path, monkeypatch: pytest.MonkeyPatch,
    windows: bool, foreground: bool, document: str,
) -> None:
    native_policy.write_text(document, encoding="utf-8")
    argv = ["agent_vault.service", "--handoff-stdin"]
    if foreground:
        argv.append("--foreground")
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(service, "IS_WINDOWS", windows)
    monkeypatch.setattr(service_generation, "generation_running", lambda: False)

    def unexpected(*_a: object, **_kw: object) -> None:
        pytest.fail("invalid native policy consumed handoff or entered startup")

    monkeypatch.setattr(cutover, "consume_pending_handoff", unexpected)
    monkeypatch.setattr(service, "daemonize_unix", unexpected)
    monkeypatch.setattr(service, "daemonize_windows", unexpected)
    monkeypatch.setattr(service, "_run_resident", unexpected)
    with pytest.raises((ValueError, RuntimeError), match="password_ttl_seconds|configuration"):
        service.main()


@pytest.mark.parametrize("override", ["-1", "0", "17"])
def test_startup_environment_without_native_policy_keeps_override(
    native_policy: Path, monkeypatch: pytest.MonkeyPatch, override: str,
) -> None:
    # Mirrors an override present before import, so the module fallback already matches it.
    monkeypatch.setenv("VAULT_PASSWORD_TTL", override)
    monkeypatch.setattr(service, "PASSWORD_TTL", int(override))
    assert prepare().password_ttl == int(override)


@pytest.mark.parametrize("override", ["17", "0", "-1"])
def test_explicit_environment_wins_over_native_policy(
    native_policy: Path, monkeypatch: pytest.MonkeyPatch, override: str,
) -> None:
    native_policy.write_text('{"password_ttl_seconds":7200}', encoding="utf-8")
    monkeypatch.setenv("VAULT_PASSWORD_TTL", override)
    assert prepare().password_ttl == int(override)


@pytest.mark.parametrize("value", [True, False, None, "7200", -1, 1.5])
@pytest.mark.parametrize("override", [None, "17"])
def test_invalid_native_policy_refuses_before_initialization_or_handoff(
    native_policy: Path, monkeypatch: pytest.MonkeyPatch,
    value: object, override: str | None,
) -> None:
    native_policy.write_text(json.dumps({"password_ttl_seconds": value}), encoding="utf-8")
    if override is not None:
        monkeypatch.setenv("VAULT_PASSWORD_TTL", override)

    def unexpected(*_a: object, **_kw: object) -> None:
        pytest.fail("invalid native policy entered service initialization or handoff")

    monkeypatch.setattr(service.VaultService, "initialize", unexpected)
    monkeypatch.setattr(cutover, "consume_pending_handoff", unexpected)
    with pytest.raises(ValueError, match="password_ttl_seconds must be a nonnegative integer"):
        prepare(handoff=True)


@pytest.mark.parametrize("document", ["{", "[]", "null"])
def test_malformed_native_file_refuses_startup(native_policy: Path, document: str) -> None:
    native_policy.write_text(document, encoding="utf-8")
    with pytest.raises(RuntimeError, match="configuration"):
        prepare()


@pytest.mark.parametrize("override", ["", "invalid", "1.5"])
def test_invalid_environment_refuses_startup(
    native_policy: Path, monkeypatch: pytest.MonkeyPatch, override: str,
) -> None:
    monkeypatch.setenv("VAULT_PASSWORD_TTL", override)
    with pytest.raises(ValueError, match="VAULT_PASSWORD_TTL must be an integer"):
        prepare()


@pytest.mark.parametrize("ttl", [0, 900])
def test_native_successor_policy_cannot_extend_inherited_password_deadline(
    native_policy: Path, monkeypatch: pytest.MonkeyPatch, ttl: int,
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    native_policy.write_text('{"password_ttl_seconds":120}', encoding="utf-8")
    predecessor = prepare()
    kpdb = str(native_policy.parent / "fixture.kdbx")
    predecessor.cli.set_password(kpdb, "fixture-master")
    predecessor._password_set_at[kpdb] = clock[0]
    clock[0] += 60
    payload = cutover.build_auth_state(predecessor)
    native_policy.write_text(json.dumps({"password_ttl_seconds": ttl}), encoding="utf-8")
    successor = prepare()
    assert successor._password_expiration(kpdb, 1000.0) == (None if ttl == 0 else 1900.0)
    assert cutover.apply_auth_state(successor, payload) == 1
    assert successor._password_expiration(kpdb, 1000.0) == 1120.0
    clock[0] = 1121.0
    successor._check_password_ttl()
    assert not successor.cli.has_password(kpdb)


@pytest.mark.parametrize("ttl", [0, 900])
@pytest.mark.parametrize("drop_deadline", [False, True])
def test_native_policy_on_restart_preserves_deadline_or_leaves_vault_locked(
    native_policy: Path, monkeypatch: pytest.MonkeyPatch, ttl: int, drop_deadline: bool,
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    native_policy.write_text('{"password_ttl_seconds":120}', encoding="utf-8")
    predecessor = prepare()
    kpdb = str(native_policy.parent / "fixture.kdbx")
    predecessor.cli.set_password(kpdb, "fixture-master")
    predecessor._password_set_at[kpdb] = clock[0]
    clock[0] += 60
    payload = cutover.build_handoff_payload(predecessor)
    if drop_deadline:
        payload.pop("password_expires_at", None)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    monkeypatch.delenv("AGENT_VAULT_HANDOFF_JSON", raising=False)
    native_policy.write_text(json.dumps({"password_ttl_seconds": ttl}), encoding="utf-8")

    successor = prepare(handoff=True)
    assert successor.password_ttl == ttl
    assert successor.cli.has_password(kpdb) is not drop_deadline
    if not drop_deadline:
        assert successor._password_expiration(kpdb, 1000.0) == 1120.0
        clock[0] = 1120.0
        successor._check_password_ttl()
        assert not successor.cli.has_password(kpdb)
