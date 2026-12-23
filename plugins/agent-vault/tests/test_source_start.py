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


def _write_test_registry(
    home: Path,
    repos: dict[str, dict[str, str]],
    *,
    projects: list[str],
) -> None:
    reg_dir = home / ".copilot-extensions" / "registry"
    reg_dir.mkdir(parents=True, exist_ok=True)
    lines = ["repos:"]
    for name, entry in repos.items():
        lines.append(f"  {name}:")
        for key, value in entry.items():
            lines.append(f"    {key}: {json.dumps(value)}")
    (reg_dir / "repos.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    proj_lines = ["projects:", *[f"  {name}: {{}}" for name in projects]]
    (reg_dir / "projects.yaml").write_text("\n".join(proj_lines) + "\n", encoding="utf-8")


@pytest.mark.parametrize("with_competing_repos", (False, True))
def test_source_start_succeeds_from_non_repo_slot_with_machine_default_vault(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    with_competing_repos: bool,
) -> None:
    from configuration_context import RepositoryContextRequired
    from agent_vault import cache_targets, config, configuration_scope, repo_discovery, service

    home = tmp_path / "isolated-home"
    root = home / ".copilot-extensions" / "apps" / "agent-vault"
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

    kpdb_path = tmp_path / "personal.kdbx"
    native = home / "config.json"
    native.write_text(
        json.dumps(
            {
                "enabled": True,
                "default_vault": "personal",
                "vaults": {
                    "personal": {"kpdb": str(kpdb_path)},
                    "alpha": {"kpdb": str(tmp_path / "alpha.kdbx")},
                    "beta": {"kpdb": str(tmp_path / "beta.kdbx")},
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("AGENT_VAULT_CONFIG", str(native))
    monkeypatch.setenv("COPILOT_EXTENSIONS_HOME", str(home / ".copilot-extensions"))
    for key in (
        "AGENT_VAULT",
        "KPDB",
        "VAULT_GROUP",
        "AGENT_RT_ROOT",
        "AGENT_WORKTREES_HOME",
        "AGENT_HOME",
        "AGENT_VAULT_NO_REPO_DISCOVERY",
        "AGENT_CONFIGURATION_CONTEXT",
        "COPILOT_EXTENSIONS_CONTEXT",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(configuration_scope, "_SERVICE_CONFIGURATION_ROOT", None)
    monkeypatch.setattr(configuration_scope, "_SERVICE_NATIVE_DEFAULT", False)
    monkeypatch.setattr(config, "_ext_config", lambda _cwd: {})
    monkeypatch.setattr(configuration, "runtime_enabled", _REAL_RUNTIME_ENABLED)

    if with_competing_repos:
        plat = repo_discovery.detect_platform()
        r1, r2 = tmp_path / "repos" / "r1", tmp_path / "repos" / "r2"
        for repo, vault in ((r1, "alpha"), (r2, "beta")):
            repo.mkdir(parents=True)
            (repo / ".agent-vault.json").write_text(
                json.dumps({"enabled": True, "vault": vault, "cache_entries": ["repo/only"]}),
                encoding="utf-8",
            )
        _write_test_registry(
            home,
            {
                "r1": {"class": "worktree", plat: str(r1)},
                "r2": {"class": "worktree", plat: str(r2)},
            },
            projects=["r1", "r2"],
        )

    # Simulate an installed Worktrees peer rejecting the non-repo version-slot CWD.
    def reject_non_repo(_root: Path, *, native_default: bool = False) -> dict[str, object] | None:
        raise RepositoryContextRequired()

    monkeypatch.setattr(configuration, "owner_report", reject_non_repo)
    monkeypatch.chdir(slot)

    assert configuration.runtime_activation() is True
    snapshot = configuration.service_configuration_snapshot()
    assert Path(snapshot["root"]).samefile(slot)

    spawned_args: list[list[str]] = []

    def fake_spawn(args: list[str]) -> None:
        # Exercise the real service_configuration_root() qualification inside spawn_service.
        resolved_root = configuration.service_configuration_root()
        assert Path(resolved_root).samefile(slot)
        spawned_args.append(args)

    def fake_ensure(*, timeout: float) -> bool:
        assert timeout == 300.0
        fake_spawn(["--foreground", "--persistent"])
        return True

    monkeypatch.setattr(service_generation, "ensure_selected", fake_ensure)
    assert cli.main(["__source-start"]) == 0
    assert spawned_args == [["--foreground", "--persistent"]]

    # Resident bound to the slot snapshot resolves machine default_vault without importing repo anchors.
    config.bind_service_configuration(snapshot["root"])
    try:
        ctx = config.resolve_context(strict=True)
        assert ctx.vault_name == "personal"
        assert ctx.kpdb == str(kpdb_path)
        assert cache_targets.configured()["cache_entries"] == []
        vault_svc = service.VaultService()
        vault_svc.initialize()
        assert vault_svc._default_kpdb is not None
        assert Path(vault_svc._default_kpdb).resolve() == kpdb_path.resolve()
    finally:
        monkeypatch.setattr(configuration_scope, "_SERVICE_CONFIGURATION_ROOT", None)


def test_source_start_succeeds_from_non_repo_slot_on_multi_repo_host_without_default_vault(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from configuration_context import RepositoryContextRequired
    from agent_vault import config, configuration_scope, repo_discovery, service

    home = tmp_path / "isolated-home"
    root = home / ".copilot-extensions" / "apps" / "agent-vault"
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

    alpha_kpdb = tmp_path / "alpha.kdbx"
    beta_kpdb = tmp_path / "beta.kdbx"
    native_doc: dict[str, object] = {
        "enabled": True,
        "vaults": {
            "alpha": {"kpdb": str(alpha_kpdb)},
            "beta": {"kpdb": str(beta_kpdb)},
        },
    }
    native = home / "config.json"
    native.write_text(json.dumps(native_doc), encoding="utf-8")

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("AGENT_VAULT_CONFIG", str(native))
    monkeypatch.setenv("COPILOT_EXTENSIONS_HOME", str(home / ".copilot-extensions"))
    monkeypatch.setenv("AGENT_VAULT_CACHE", "0")
    for key in (
        "AGENT_VAULT",
        "KPDB",
        "VAULT_GROUP",
        "AGENT_RT_ROOT",
        "AGENT_WORKTREES_HOME",
        "AGENT_HOME",
        "AGENT_VAULT_NO_REPO_DISCOVERY",
        "AGENT_CONFIGURATION_CONTEXT",
        "COPILOT_EXTENSIONS_CONTEXT",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(configuration_scope, "_SERVICE_CONFIGURATION_ROOT", None)
    monkeypatch.setattr(configuration_scope, "_SERVICE_NATIVE_DEFAULT", False)
    monkeypatch.setattr(config, "_ext_config", lambda _cwd: {})
    monkeypatch.setattr(configuration, "runtime_enabled", _REAL_RUNTIME_ENABLED)

    plat = repo_discovery.detect_platform()
    r1, r2 = tmp_path / "repos" / "r1", tmp_path / "repos" / "r2"
    r1.mkdir(parents=True)
    r2.mkdir(parents=True)
    (r1 / ".agent-vault.json").write_text(
        json.dumps({"enabled": True, "vault": "alpha", "group": "GroupA"}),
        encoding="utf-8",
    )
    (r2 / ".agent-vault.json").write_text(
        json.dumps({"enabled": True, "vault": "beta"}),
        encoding="utf-8",
    )
    _write_test_registry(
        home,
        {
            "r1": {"class": "worktree", plat: str(r1)},
            "r2": {"class": "worktree", plat: str(r2)},
        },
        projects=["r1", "r2"],
    )

    known_repos = {r1.resolve(), r2.resolve()}

    def reject_non_repo(target: Path, *, native_default: bool = False) -> dict[str, object] | None:
        if target.resolve() in known_repos:
            return None
        raise RepositoryContextRequired()

    monkeypatch.setattr(configuration, "owner_report", reject_non_repo)
    monkeypatch.chdir(slot)

    # 1. Machine enabled=true activates and qualifies neutral slot root without guessing any repo.
    assert configuration.runtime_activation() is True
    snapshot = configuration.service_configuration_snapshot()
    assert Path(snapshot["root"]).samefile(slot)
    monkeypatch.setattr(service_generation, "ensure_selected", lambda *, timeout: True)
    assert cli.main(["__source-start"]) == 0

    # 2. Neutral resident starts with _default_kpdb=None; unscoped credential resolution still
    #    fails closed, while lifecycle actions (stop/handoff-export) and explicit repo-scoped
    #    requests (including group=None from a group-less repo) succeed cleanly.
    config.bind_service_configuration(snapshot["root"])
    try:
        startup_ctx = configuration.resident_startup_context()
        assert startup_ctx.vault_name is None
        assert startup_ctx.kpdb is None
        assert startup_ctx.group is None
        vault_svc = service.VaultService()
        vault_svc.initialize()
        assert vault_svc._default_kpdb is None
        with pytest.raises(RepositoryContextRequired):
            config.resolve_context(strict=True)
        with pytest.raises(RepositoryContextRequired):
            vault_svc.handle_request({"action": "get", "entry": "unscoped"})

        # Explicit repo-scoped context still resolves exact ownership.
        ctx_r1 = config.resolve_context(str(r1), strict=True)
        assert ctx_r1.vault_name == "alpha" and ctx_r1.group == "GroupA"
        ctx_r2 = config.resolve_context(str(r2), strict=True)
        assert ctx_r2.vault_name == "beta" and ctx_r2.group is None

        # Group-less repository request (kpdb set, explicit group=None) succeeds on neutral daemon.
        vault_svc.cli.set_password(str(beta_kpdb), "fixture-pw")
        monkeypatch.setattr(vault_svc.cli, "get_entry", lambda _db, entry, _field: f"val:{entry}")
        monkeypatch.setattr(vault_svc.cli, "has_entry", lambda _db, entry: entry == "top-secret")
        get_resp = vault_svc.handle_request(
            {"action": "get", "kpdb": str(beta_kpdb), "group": None, "entry": "top-secret"}
        )
        assert get_resp["ok"] is True and get_resp["value"] == "val:top-secret"
        has_resp = vault_svc.handle_request(
            {"action": "has", "kpdb": str(beta_kpdb), "group": None, "entry": "top-secret"}
        )
        assert has_resp == {"ok": True, "exists": True}

        # Database-independent lifecycle actions work on neutral multi-repo resident.
        export_resp = vault_svc.handle_request({"action": "handoff-export"}, transport="tcp")
        assert export_resp["ok"] is False  # refused over TCP, never RepositoryContextRequired
        stop_resp = vault_svc.handle_request({"action": "stop"})
        assert stop_resp == {"ok": True}
        assert vault_svc._shutdown is True
    finally:
        monkeypatch.setattr(configuration_scope, "_SERVICE_CONFIGURATION_ROOT", None)

    # 3. Without machine enabled=true, ambiguous multi-repo stays fail-closed / inactive.
    native.write_text(json.dumps({"vaults": native_doc["vaults"]}), encoding="utf-8")
    assert configuration.runtime_activation() is False
    with pytest.raises(RepositoryContextRequired):
        configuration.service_configuration_root()

    # 4. Explicit machine enabled=false overrides all repo opt-ins.
    native.write_text(json.dumps({**native_doc, "enabled": False}), encoding="utf-8")
    assert configuration.runtime_activation() is False


def test_service_configuration_root_and_resident_startup_fail_closed_when_unconfigured_or_unowned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from configuration_context import RepositoryContextRequired
    from agent_vault import config, configuration_scope

    home = tmp_path / "home"
    neutral = tmp_path / "neutral"
    unowned = tmp_path / "unowned-repo"
    for directory in (home, neutral, unowned):
        directory.mkdir()
    native = home / "config.json"
    native.write_text(json.dumps({"vaults": {}}), encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("AGENT_VAULT_CONFIG", str(native))
    monkeypatch.setenv("AGENT_VAULT_NO_REPO_DISCOVERY", "1")
    for key in (
        "AGENT_VAULT",
        "KPDB",
        "AGENT_CONFIGURATION_CONTEXT",
        "COPILOT_EXTENSIONS_CONTEXT",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(configuration_scope, "_SERVICE_CONFIGURATION_ROOT", None)
    monkeypatch.setattr(configuration_scope, "_SERVICE_NATIVE_DEFAULT", False)
    monkeypatch.setattr(config, "_ext_config", lambda _cwd: {})

    def reject_non_repo(_root: Path, *, native_default: bool = False) -> dict[str, object] | None:
        raise RepositoryContextRequired()

    monkeypatch.setattr(configuration, "owner_report", reject_non_repo)

    # Unconfigured host with 0 opted-in repos and no machine selection fails closed.
    with pytest.raises(RepositoryContextRequired):
        configuration.service_configuration_root(str(neutral))
    with pytest.raises(RepositoryContextRequired):
        configuration.resident_startup_context(str(neutral))

    # Unowned .agent-vault.json at CWD fails closed even when machine default_vault is set.
    native.write_text(
        json.dumps(
            {
                "enabled": True,
                "default_vault": "personal",
                "vaults": {"personal": {"kpdb": str(tmp_path / "p.kdbx")}},
            }
        ),
        encoding="utf-8",
    )
    (unowned / ".agent-vault.json").write_text(json.dumps({"enabled": True}), encoding="utf-8")
    with pytest.raises(RepositoryContextRequired):
        configuration.service_configuration_root(str(unowned))
    with pytest.raises(RepositoryContextRequired):
        configuration.resident_startup_context(str(unowned))
