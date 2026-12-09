"""Prepared startup must not substitute incumbent health or source imports."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

from agent_procutil import no_window_kwargs
from agent_vault import cli, configuration, launch, service_generation, source_start
from configuration_layers import ConfigurationError
import pytest

Application = tuple[Path, Path, Path, Path]
_REAL_RUNTIME_ENABLED = configuration.runtime_enabled


@pytest.fixture
def application(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Application:
    root = tmp_path / "vault"
    slot = root / "versions" / "1.0.0+source.example.profile.example"
    prefix = slot / ".venv"
    package = prefix / "site-packages" / "agent_vault" / "source_start.py"
    package.parent.mkdir(parents=True)
    package.write_text("", encoding="utf-8")
    helper = slot / ".runtime-bootstrap" / "versioned_runtime.py"
    helper.parent.mkdir()
    helper.write_text(
        "def is_complete(root, generation):\n"
        "    return (root / 'versions' / generation / 'fixture-complete').is_file()\n",
        encoding="utf-8",
    )
    (slot / "fixture-complete").touch()
    (root / "current-version").write_text(slot.name + "\n", encoding="utf-8")
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(source_start, "__file__", str(package))
    monkeypatch.setenv("AGENT_VAULT_HOME", str(root))
    _neutral_native(tmp_path, monkeypatch, {})
    monkeypatch.setattr(configuration, "runtime_enabled", lambda _cwd=None: True)
    monkeypatch.setattr(cli, "ensure_service", lambda: pytest.fail("ordinary ensure is not currentness"))
    monkeypatch.setattr(cli, "send_command", lambda *_a: pytest.fail("ordinary ping is not currentness"))
    return root, slot, prefix, helper


@pytest.mark.parametrize("ready", (False, True))
def test_cli_dispatches_prepared_start_to_selected_generation(
    application: Application, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], ready: bool,
) -> None:
    calls: list[float] = []

    def ensure(*, timeout: float) -> bool:
        calls.append(timeout)
        return ready

    monkeypatch.setattr(service_generation, "ensure_selected", ensure)
    assert cli.main(["__source-start"]) == (0 if ready else 1)
    assert calls == [300.0]
    if not ready:
        assert "not ready for credential work" in capsys.readouterr().err


@pytest.mark.parametrize("unconfigured", ("disabled", "no-repository"))
def test_unconfigured_application_activates_without_starting(
    application: Application, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], unconfigured: str,
) -> None:
    from configuration_context import RepositoryContextRequired

    def resolved(_cwd: str | None = None) -> bool:
        if unconfigured == "no-repository":
            raise RepositoryContextRequired()
        return False

    monkeypatch.setattr(configuration, "runtime_enabled", resolved)
    monkeypatch.setattr(service_generation, "ensure_selected", lambda **_: pytest.fail("inactive startup"))
    monkeypatch.setattr(launch, "spawn_service", lambda *_: pytest.fail("inactive launch"))
    assert cli.main(["__source-start"]) == 0
    captured = capsys.readouterr()
    assert "stays inactive" in captured.out
    assert captured.err == ""


@pytest.mark.parametrize("failure", (
    ConfigurationError("delivered configuration has no matching qualified owner"),
    configuration._peer_launch.ContextRefused("legacy owner has installation-cell ownership"),
))
def test_unresolved_configuration_fails_activation_loudly(
    application: Application, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], failure: Exception,
) -> None:
    def unresolved(_cwd: str | None = None) -> bool:
        raise failure

    monkeypatch.setattr(configuration, "runtime_enabled", unresolved)
    monkeypatch.setattr(service_generation, "ensure_selected", lambda **_: pytest.fail("unresolved startup"))
    assert cli.main(["__source-start"]) == 3
    err = capsys.readouterr().err
    assert "could not be resolved" in err and str(failure) in err
    assert "inactive" not in err


def _completion_gated(peer: Path) -> Path | None:
    """The canonical tiers in miniature: a selector counts only for a completed slot."""
    for name in ("current-version", "last-known-good"):
        marker = peer / name
        if marker.is_file():
            slot = peer / "versions" / marker.read_text(encoding="utf-8").strip()
            if (slot / "complete").is_file():
                return slot / "python"
    return None


def _neutral_native(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, document: object) -> Path:
    native = tmp_path / "native.json"
    native.write_text(json.dumps(document), encoding="utf-8")
    monkeypatch.setenv("AGENT_VAULT_CONFIG", str(native))
    for key in ("AGENT_CONFIGURATION_CONTEXT", "COPILOT_EXTENSIONS_CONTEXT", "AGENT_VAULT_PINNED_CONTEXT"):
        monkeypatch.delenv(key, raising=False)
    neutral = tmp_path / "neutral"
    neutral.mkdir(exist_ok=True)
    monkeypatch.chdir(neutral)
    return native


def _footprint_vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    apps = tmp_path / "suite" / "apps"
    (apps / "agent-vault").mkdir(parents=True)
    monkeypatch.setenv("AGENT_RT_ROOT", str(apps / "agent-vault"))
    monkeypatch.setattr(configuration, "_owner_runtime_resolver", lambda _root: _completion_gated)
    _neutral_native(tmp_path, monkeypatch, {})
    return apps / "agent-worktrees"


def test_activation_waits_for_its_owner_to_select_a_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = _footprint_vault(tmp_path, monkeypatch)
    (owner / "versions" / "2.0.0").mkdir(parents=True)
    (owner / "versions" / "2.0.0" / "complete").touch()
    monkeypatch.setattr(configuration, "runtime_enabled", lambda _cwd=None: True)
    elapsed = [0.0]

    def sleep(seconds: float) -> None:
        elapsed[0] += seconds
        if elapsed[0] >= 2:
            (owner / "current-version").write_text("2.0.0\n", encoding="utf-8")

    assert configuration.runtime_activation(
        owner_wait=10, sleep=sleep, clock=lambda: elapsed[0],
    ) is True
    assert elapsed[0] == 2.0


@pytest.mark.parametrize("selection", ("none", "incomplete-current"))
def test_activation_fails_when_its_installed_owner_never_selects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selection: str,
) -> None:
    owner = _footprint_vault(tmp_path, monkeypatch)
    (owner / "versions" / "2.0.0").mkdir(parents=True)
    if selection == "incomplete-current":
        (owner / "current-version").write_text("2.0.0\n", encoding="utf-8")
    monkeypatch.setattr(configuration, "runtime_enabled", lambda _cwd=None: pytest.fail("raced owner"))
    elapsed = [0.0]
    with pytest.raises(configuration.ActivationUnresolved, match="selected no runtime"):
        configuration.runtime_activation(
            owner_wait=3, sleep=lambda s: elapsed.__setitem__(0, elapsed[0] + s),
            clock=lambda: elapsed[0],
        )


def test_activation_accepts_an_owner_selected_through_last_known_good(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = _footprint_vault(tmp_path, monkeypatch)
    (owner / "versions" / "2.0.0").mkdir(parents=True)
    (owner / "versions" / "2.0.0" / "complete").touch()
    (owner / "last-known-good").write_text("2.0.0\n", encoding="utf-8")
    monkeypatch.setattr(configuration, "runtime_enabled", lambda _cwd=None: True)
    assert configuration.runtime_activation(
        owner_wait=10, sleep=lambda _s: pytest.fail("a completed fallback is a usable runtime"),
    ) is True


def test_native_default_activation_never_waits_on_an_unselected_worktrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_vault import configuration_scope

    owner = _footprint_vault(tmp_path, monkeypatch)
    (owner / "versions" / "2.0.0").mkdir(parents=True)
    base = tmp_path / "default"
    base.mkdir()
    (base / ".agent-vault.json").write_text(json.dumps({"enabled": False}), encoding="utf-8")
    _neutral_native(tmp_path, monkeypatch, {"default_configuration_root": str(base)})
    monkeypatch.setattr(configuration_scope, "_SERVICE_CONFIGURATION_ROOT", None)
    monkeypatch.setattr(configuration_scope, "_SERVICE_NATIVE_DEFAULT", False)
    monkeypatch.setattr(
        configuration, "_owner_runtime_resolver",
        lambda _root: pytest.fail("a native default owner is independent of Worktrees"),
    )
    assert configuration.runtime_activation(
        owner_wait=10, sleep=lambda _s: pytest.fail("native default waited on Worktrees"),
    ) is False


@pytest.mark.parametrize(
    ("document", "diagnostic"),
    (("{not json", "native.json"), (json.dumps({"enabled": "yes"}), "enabled must be a boolean")),
)
def test_invalid_native_configuration_fails_activation_with_its_diagnostic(
    application: Application, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], document: str, diagnostic: str,
) -> None:
    from agent_vault import configuration_scope

    native = _neutral_native(tmp_path, monkeypatch, {})
    native.write_text(document, encoding="utf-8")
    monkeypatch.setattr(configuration_scope, "_SERVICE_CONFIGURATION_ROOT", None)
    monkeypatch.setattr(configuration_scope, "_SERVICE_NATIVE_DEFAULT", False)
    monkeypatch.setattr(configuration, "runtime_enabled", _REAL_RUNTIME_ENABLED)
    monkeypatch.setattr(service_generation, "ensure_selected", lambda **_: pytest.fail("invalid startup"))
    assert cli.main(["__source-start"]) == 3
    err = capsys.readouterr().err
    assert "could not be resolved" in err and diagnostic in err
    assert "startup failed" not in err


@pytest.mark.parametrize("owner_state", ("absent", "state-only"))
def test_activation_without_an_installed_owner_resolves_immediately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner_state: str,
) -> None:
    owner = _footprint_vault(tmp_path, monkeypatch)
    if owner_state == "state-only":
        (owner / "registry").mkdir(parents=True)
    monkeypatch.setattr(configuration, "runtime_enabled", lambda _cwd=None: False)
    assert configuration.runtime_activation(
        owner_wait=0, sleep=lambda _s: pytest.fail("no owner to wait for"),
    ) is False


def test_client_only_application_preserves_selection_without_service_or_activation(
    application: Application, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, slot, _prefix, _helper = application
    before = (root / "current-version").read_bytes()
    monkeypatch.setattr(
        configuration, "runtime_enabled", lambda: pytest.fail("client-only activation"),
    )
    monkeypatch.setattr(
        service_generation, "ensure_selected", lambda: pytest.fail("client-only service"),
    )
    assert cli.main(["__source-start", "--no-service"]) == 0
    assert (root / "current-version").read_bytes() == before
    assert (slot / "fixture-complete").is_file()
    assert not (root / "run").exists()


@pytest.mark.parametrize("arguments", ([], ["--no-service"]))
@pytest.mark.parametrize("failure", ("source", "root", "selection", "incomplete", "helper"))
def test_unqualified_application_never_ensures(
    application: Application, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], failure: str, arguments: list[str],
) -> None:
    root, slot, prefix, helper = application
    if failure == "source":
        monkeypatch.setattr(source_start, "__file__", str(Path(__file__)))
    elif failure == "root":
        other = root.parent / "other"
        other.mkdir()
        monkeypatch.setenv("AGENT_VAULT_HOME", str(other))
    elif failure == "selection":
        (root / "current-version").write_text("another-build\n", encoding="utf-8")
    elif failure == "incomplete":
        (slot / "fixture-complete").unlink()
    else:
        helper.write_text("pass\n", encoding="utf-8")
    monkeypatch.setattr(service_generation, "ensure_selected", lambda: pytest.fail("unqualified startup"))
    assert cli.main(["__source-start", *arguments]) == 1
    assert "application startup failed" in capsys.readouterr().err


def test_reselection_during_ensure_is_not_success(
    application: Application, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    root, _slot, _prefix, _helper = application

    def ensure(*, timeout: float) -> bool:
        assert timeout == 300.0
        (root / "current-version").write_text("another-build\n", encoding="utf-8")
        return True

    monkeypatch.setattr(service_generation, "ensure_selected", ensure)
    assert cli.main(["__source-start"]) == 1
    assert "application startup failed" in capsys.readouterr().err


@pytest.mark.parametrize("arguments", ([], ["--no-service"]))
def test_callback_rejects_unknown_arguments_before_dispatch(
    application: Application, monkeypatch: pytest.MonkeyPatch, arguments: list[str],
) -> None:
    monkeypatch.setattr(service_generation, "ensure_selected", lambda: pytest.fail("invalid arguments"))
    with pytest.raises(SystemExit) as error:
        cli.main(["__source-start", *arguments, "--unexpected"])
    assert error.value.code == 2


def test_existing_generation_ensure_does_not_accept_incumbent_health(
    application: Application, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_vault import service

    root, slot, prefix, _helper = application
    monkeypatch.setattr(service_generation, "PROCESS_SLOT", slot)
    monkeypatch.setattr(service_generation, "PROCESS_GENERATION", slot.name)
    monkeypatch.setattr(service, "run_dir", lambda: root / "run")
    monkeypatch.setattr(service_generation, "read_endpoint", lambda _: object())
    elapsed = [0.0]
    monkeypatch.setattr(
        service_generation, "time",
        SimpleNamespace(
            monotonic=lambda: elapsed[0],
            sleep=lambda interval: elapsed.__setitem__(0, elapsed[0] + max(interval, 30.0)),
        ),
    )
    monkeypatch.setattr(service_generation, "endpoint_health", lambda _: {
        "ok": True, "pid": 42, "generation_protocol": 1,
        "runtime_generation": slot.name if elapsed[0] >= 120 else "incumbent",
        "accepting_work": True,
    })
    calls: list[list[str]] = []
    monkeypatch.setattr(launch, "spawn_service", lambda args: calls.append(args))
    assert cli.main(["__source-start"]) == 0
    assert elapsed[0] >= 120.0
    assert calls == [["--foreground", "--persistent"]]


@pytest.mark.parametrize("arguments", ([], ["--no-service"]))
def test_actual_cli_rejects_source_callback_without_starting(
    tmp_path: Path, arguments: list[str],
) -> None:
    paths = [path for path in sys.path if path]
    code = (
        f"import sys; sys.path[:0]={json.dumps(paths)}\n"
        "from agent_vault import launch\n"
        "def forbidden(*args, **kwargs):\n"
        "    raise AssertionError('source callback attempted a service launch')\n"
        "launch.spawn_service=forbidden\n"
        "from agent_vault.__main__ import main\n"
        "raise SystemExit(main())\n"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", code, "__source-start", *arguments],
        cwd=tmp_path, env={**os.environ, "AGENT_VAULT_HOME": str(tmp_path / "unused")},
        capture_output=True, text=True, timeout=30, **no_window_kwargs(),
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "application startup failed" in result.stderr
    assert "invalid choice" not in result.stderr
    assert not (tmp_path / "unused").exists()
