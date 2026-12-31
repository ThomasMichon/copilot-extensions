from __future__ import annotations

import argparse
import os
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NoReturn, cast

import pytest
from agent_dispatch.source_start import prepare_scheduled_launchers as prepare_owner_launchers


@pytest.fixture(autouse=True)
def isolated_windows_scheduling(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_dispatch import installation_policy, source_start

    monkeypatch.setattr(installation_policy, "windows_policy", lambda *_, **__: {
        "windows_scheduled_task": "preserve", "start_coordinator": True,
        "start_supervisor": True, "primary_start_supervisor": True,
    })
    # Most tests isolate readiness planning; launcher publication has its own test.
    monkeypatch.setattr(source_start, "prepare_scheduled_launchers", lambda *_, **__: None)


def _sources(
    monkeypatch: pytest.MonkeyPatch, *, declarations: Iterable[Any] = (),
    complete: bool = True,
) -> None:
    from agent_dispatch import pool_source_snapshot, remote_dispatch

    def read_declarations(_root: Path) -> pool_source_snapshot.DeclarationRead:
        return pool_source_snapshot.DeclarationRead(
            tuple(declarations), complete, "" if complete else "unconfirmed",
        )

    def is_peer_machine(_machine: str) -> bool:
        return False

    monkeypatch.setattr(pool_source_snapshot, "read_supervisor_declarations", read_declarations)
    monkeypatch.setattr(remote_dispatch, "is_peer_machine", is_peer_machine)


@pytest.mark.parametrize("values", [
    {"AGENT_DISPATCH_SUPERVISE_MODE": "serve",
     "AGENT_DISPATCH_SUPERVISE_EXTRA_ARGS": "--no-declared --env primary --interval .2"},
    {"AGENT_DISPATCH_SUPERVISE_LABELS": "fixture",
     "AGENT_DISPATCH_SUPERVISE_EXTRA_ARGS": "--no-reactive --headless-agent worker --max-active-processes 3"},
])
def test_profile_preflight_uses_the_same_supervisor_grammar(values: dict[str, str]) -> None:
    from agent_dispatch import __main__ as cli
    from agent_dispatch.supervise_registration_cli import build_profile_parser
    from agent_dispatch.supervisor_lane_status import profile_arguments

    argv = profile_arguments(values)
    expected = vars(cli.build_parser().parse_args(argv))
    parsed = vars(build_profile_parser().parse_args(argv))
    assert parsed == {key: expected[key] for key in parsed}


def test_source_start_early_entry_retains_task_worker_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    from agent_dispatch import early_cli, source_start

    for key in tuple(os.environ):
        if key.startswith("AGENT_DISPATCH_TASK_"):
            monkeypatch.delenv(key)
    calls: list[bool] = []

    def command(args: argparse.Namespace) -> int:
        calls.append(args.json)
        return 71

    monkeypatch.setattr(source_start, "command", command)
    assert early_cli.dispatch(["__source-start", "--json"]) == 71
    assert calls == [True]
    monkeypatch.setenv("AGENT_DISPATCH_TASK_ID", "fixture")
    assert early_cli.dispatch(["__source-start", "--json"]) is None
    assert calls == [True]


def test_source_candidate_early_entry_retains_native_handler_and_task_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    from agent_dispatch import early_cli, supervise_cli
    from agent_dispatch.supervise_registration_cli import parse_supervisor_arguments

    for key in tuple(os.environ):
        if key.startswith("AGENT_DISPATCH_TASK_"):
            monkeypatch.delenv(key)
    calls: list[str | None] = []

    def supervise(args: argparse.Namespace) -> int:
        calls.append(args.source_candidate)
        return 71

    monkeypatch.setattr(supervise_cli, "_cmd_supervise", supervise)
    arguments = ["supervise", "serve", "--source-candidate", "fixture", "--env", "primary"]
    assert early_cli.dispatch(arguments) == 71
    assert calls == ["fixture"]
    parsed = parse_supervisor_arguments(["--local", *arguments])
    assert parsed.local and parsed.env == "primary" and parsed.source_candidate == "fixture"
    monkeypatch.setenv("AGENT_DISPATCH_TASK_ID", "fixture")
    assert early_cli.dispatch(arguments) is None
    assert calls == ["fixture"]


def _command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> Callable[[], int]:
    from agent_dispatch import coordinator_cli, source_start

    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)

    def reject_cutover(*_args: Any, **_kwargs: Any) -> NoReturn:
        pytest.fail("supervisor preflight must precede coordinator mutation")

    monkeypatch.setattr(coordinator_cli, "_cmd_cutover", reject_cutover)
    return lambda: source_start.command(argparse.Namespace(json=True))


@pytest.mark.parametrize("denied", [True, False])
def test_source_start_refuses_mixed_token_before_launcher_or_cutover(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    denied: bool,
) -> None:
    from agent_dispatch import config, installation_policy, source_start
    from agent_dispatch import windows_coordinator_owner as owner
    from zdd import routing

    command = _command(monkeypatch, tmp_path)
    monkeypatch.setattr(config, "routing_dir", lambda: tmp_path)
    monkeypatch.setattr(installation_policy, "windows_policy", lambda *a, **k: {
        "start_coordinator": True, "windows_scheduled_task": "enabled",
    })
    monkeypatch.setattr(source_start, "prepare_scheduled_launchers", lambda *_a, **_kw: (
        pytest.fail("token refusal must precede launcher changes")
    ))
    monkeypatch.setattr(owner, "is_windows", lambda: True)
    route = routing.Endpoint("127.0.0.1", 9847, 42, process_start_time="100")
    monkeypatch.setattr(routing, "read_table", lambda *_a, **_kw: {"active": route.to_dict()})

    def observe(pid: int, birth: str) -> bool:
        assert (pid, birth) == (42, "100")
        if denied:
            raise PermissionError("access denied")
        return False

    monkeypatch.setattr(owner, "_same_process_token", observe)
    assert command() == 3
    captured = capsys.readouterr()
    assert "token-context refusal" in captured.err
    assert "existing update owner" in captured.err
    assert '"ok": false' in captured.out


def test_unknown_supervisor_source_preflight_preserves_coordinator(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _sources(monkeypatch, complete=False)
    command = _command(monkeypatch, tmp_path)
    with pytest.raises(RuntimeError, match="declaration source is unconfirmed"):
        command()


def test_foreign_supervisor_preflight_preserves_coordinator(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_dispatch import remote_dispatch

    _sources(monkeypatch, declarations=[object()])
    (tmp_path / "supervisor.env").write_text(
        "AGENT_DISPATCH_SUPERVISE_MODE=serve\nAGENT_DISPATCH_SUPERVISE_MACHINE=foreign-fixture\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(remote_dispatch, "is_peer_machine", lambda _: True)
    command = _command(monkeypatch, tmp_path)
    with pytest.raises(RuntimeError, match="foreign supervisor"):
        command()


def test_classic_child_profile_preflight_cannot_silently_disable_work(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_dispatch import source_start

    _sources(monkeypatch)
    profiles = tmp_path / "supervisors"
    profiles.mkdir()
    (profiles / "fixture.env").write_text("AGENT_DISPATCH_SUPERVISE_LABELS=fixture\n", encoding="utf-8")
    plan = source_start.supervisor_plan(tmp_path)
    assert isinstance(plan, source_start.ClassicStartupPlan)
    assert len(plan.profiles) == 1
    assert plan.profiles[0][0] == profiles / "fixture.env"
    assert plan.profiles[0][1][:2] == ["supervise", "--all-repos"]
    assert "--label" in plan.profiles[0][1]


@pytest.mark.parametrize("legacy", [False, True])
def test_master_preflight_preserves_actual_modern_and_legacy_source_selection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, legacy: bool,
) -> None:
    from agent_dispatch import source_start

    _sources(monkeypatch, declarations=[object()])
    (tmp_path / "supervisor.env").write_text(
        "AGENT_DISPATCH_SUPERVISE_MODE=serve\n"
        "AGENT_DISPATCH_SUPERVISE_MACHINE=fixture-host\n"
        "AGENT_DISPATCH_SUPERVISE_INTERVAL=2.5\n"
        + ("AGENT_DISPATCH_SUPERVISE_LABELS=fixture\n" if legacy else ""),
        encoding="utf-8",
    )
    plan = source_start.supervisor_plan(tmp_path)
    assert isinstance(plan, source_start.SupervisorStartupPlan)
    assert plan.args.legacy_env is legacy
    assert plan.args.interval == 2.5
    assert plan.machine == "fixture-host"


def test_primary_source_profile_captures_supported_extra_scope_and_discovery_intent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_dispatch import pool_source_snapshot, source_start

    _sources(monkeypatch)
    monkeypatch.setattr(pool_source_snapshot, "read_supervisor_declarations", lambda _: (
        pytest.fail("explicit --no-declared must not read modern declarations")
    ))
    (tmp_path / "supervisor.env").write_text(
        "AGENT_DISPATCH_SUPERVISE_MODE=serve\n"
        "AGENT_DISPATCH_SUPERVISE_MACHINE=fixture-host\n"
        "AGENT_DISPATCH_SUPERVISE_EXTRA_ARGS=--no-declared --env primary-fixture\n",
    )
    plan = source_start.supervisor_plan(tmp_path)
    assert isinstance(plan, source_start.SupervisorStartupPlan)
    assert plan.args.no_declared is True and plan.args.legacy_env is False
    assert (plan.machine, plan.env) == ("fixture-host", "primary-fixture")
    assert plan.scope == "supervisor:fixture-host:primary-fixture"
    assert plan.argv[-3:] == ("--no-declared", "--env", "primary-fixture")


@pytest.mark.parametrize("extra", [
    "--unknown-fixture", "--once", "--no-single-instance",
    "--source-candidate fixture", "--interval not-a-number",
])
def test_primary_source_profile_rejects_unsupported_or_nonresident_extras_before_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: str,
) -> None:
    _sources(monkeypatch)
    (tmp_path / "supervisor.env").write_text(
        "AGENT_DISPATCH_SUPERVISE_MODE=serve\nAGENT_DISPATCH_SUPERVISE_EXTRA_ARGS=" + extra + "\n",
    )
    with pytest.raises(ValueError, match="profile arguments|resident admitted role"):
        _command(monkeypatch, tmp_path)()


@pytest.mark.parametrize("interval", ["0", "-1", "nan", "inf"])
def test_invalid_supervisor_interval_preflight_refuses_before_mutation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, interval: str,
) -> None:
    _sources(monkeypatch, declarations=[object()])
    (tmp_path / "supervisor.env").write_text(
        f"AGENT_DISPATCH_SUPERVISE_MODE=serve\nAGENT_DISPATCH_SUPERVISE_INTERVAL={interval}\n",
        encoding="utf-8",
    )
    command = _command(monkeypatch, tmp_path)
    with pytest.raises(ValueError, match="interval"):
        command()


def test_startup_uses_one_captured_supervisor_plan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_dispatch import coordinator_cli, source_start

    calls: list[str | tuple[str, object]] = []
    plan = object()

    def require_source() -> Path:
        return tmp_path

    def supervisor_plan(_root: Path) -> object:
        calls.append("preflight")
        return plan

    def cutover(*_args: Any, **_kwargs: Any) -> int:
        calls.append("coordinator")
        return 0

    def ensure_supervisor(_root: Path, **options: Any) -> dict[str, object]:
        calls.append(("supervisor", options["plan"]))
        return {"status": "ready"}

    monkeypatch.setattr(source_start, "require_selected_source", require_source)
    monkeypatch.setattr(source_start, "supervisor_plan", supervisor_plan)
    monkeypatch.setattr(coordinator_cli, "_cmd_cutover", cutover)
    monkeypatch.setattr(source_start, "ensure_supervisor", ensure_supervisor)
    assert source_start.command(argparse.Namespace(json=True)) == 0
    assert calls == ["preflight", "coordinator", ("supervisor", plan)]


def test_a_footprint_switch_defers_supervisors_until_it_commits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_dispatch import coordinator_cli, source_start

    calls: list[str] = []
    inherited: list[str | None] = []

    def cutover(*_args: Any, **kwargs: Any) -> int:
        calls.append("coordinator")
        inherited.append(kwargs["source_environment"].get(source_start.DEFER_SUPERVISOR_ENV))
        inherited.append(os.environ.get(source_start.DEFER_SUPERVISOR_ENV))
        return 0

    monkeypatch.setenv(source_start.DEFER_SUPERVISOR_ENV, "1")
    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.setattr(source_start, "supervisor_plan", lambda *_a, **_k: calls.append("preflight"))
    monkeypatch.setattr(coordinator_cli, "_cmd_cutover", cutover)
    monkeypatch.setattr(source_start, "ensure_supervisor", lambda *_a, **_k: calls.append("supervisor"))

    assert source_start.command(argparse.Namespace(json=True)) == 0
    assert calls == ["coordinator"]
    # The coordinator outlives activation: it must not carry the deferral.
    assert inherited == [None, None]


@pytest.mark.parametrize("kind", ["primary-read", "primary-directory", "profiles-file", "profiles-list", "profile-read", "profile-malformed"])
def test_supervisor_intent_io_failure_refuses_before_coordinator_mutation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str,
) -> None:
    _sources(monkeypatch)
    primary = tmp_path / "supervisor.env"
    profiles = tmp_path / "supervisors"
    if kind == "primary-directory":
        primary.mkdir()
    else:
        primary.write_text("AGENT_DISPATCH_SUPERVISE_MODE=serve\n", encoding="utf-8")
    if kind == "profiles-file":
        profiles.write_text("not a profile directory", encoding="utf-8")
    else:
        profiles.mkdir()
    if kind in {"profile-read", "profile-malformed"}:
        primary.write_text(
            "AGENT_DISPATCH_SUPERVISE_MODE=serve\nAGENT_DISPATCH_SUPERVISE_LABELS=known\n",
            encoding="utf-8",
        )
        (profiles / "fixture.env").write_text("unsupported-line\n", encoding="utf-8")
    original_read, original_bytes, original_iterdir = Path.read_text, Path.read_bytes, Path.iterdir

    def read(path: Path, *args: Any, **kwargs: Any) -> str:
        if (kind == "primary-read" and path == primary) or (
            kind == "profile-read" and path == profiles / "fixture.env"
        ):
            raise PermissionError("fixture configuration read denied")
        return original_read(path, *args, **kwargs)

    def iterdir(path: Path) -> Iterator[Path]:
        if kind == "profiles-list" and path == profiles:
            raise PermissionError("fixture profile enumeration denied")
        return original_iterdir(path)

    def read_bytes(path: Path) -> bytes:
        if kind == "primary-read" and path == primary:
            raise PermissionError("fixture configuration read denied")
        return original_bytes(path)

    monkeypatch.setattr(Path, "read_text", read)
    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    monkeypatch.setattr(Path, "iterdir", iterdir)
    from agent_dispatch.registrar import RegistrarError

    with pytest.raises((OSError, RegistrarError)):
        _command(monkeypatch, tmp_path)()


def test_primary_plan_binds_the_bytes_actually_parsed_not_a_racing_second_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib
    from agent_dispatch import registrar_discovery, source_start

    _sources(monkeypatch)
    primary = tmp_path / "supervisor.env"
    content = b"AGENT_DISPATCH_SUPERVISE_MODE=serve\nAGENT_DISPATCH_SUPERVISE_INTERVAL=5\n"
    primary.write_bytes(content)
    original = registrar_discovery._parse_env_file

    def racing_read(path: Path, **options: Any) -> dict[str, Any]:
        if path != primary:
            return original(path, **options)
        path.write_bytes(content.replace(b"=5", b"=9"))
        try:
            return original(path, **options)
        finally:
            path.write_bytes(content)

    monkeypatch.setattr(registrar_discovery, "_parse_env_file", racing_read)
    plan = source_start.supervisor_plan(tmp_path)
    assert isinstance(plan, source_start.SupervisorStartupPlan)
    assert plan.args.interval == 5
    assert plan.profile == primary
    assert plan.profile_generation == hashlib.sha256(content).hexdigest()


@pytest.mark.parametrize("change", ["changed", "missing", "unreadable"])
def test_captured_primary_binding_refuses_drift_before_candidate_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    from agent_dispatch import source_start, supervisor_source

    _sources(monkeypatch)
    primary = tmp_path / "supervisor.env"
    primary.write_text("AGENT_DISPATCH_SUPERVISE_MODE=serve\n")
    plan = source_start.supervisor_plan(tmp_path)
    assert isinstance(plan, source_start.SupervisorStartupPlan)
    if change == "changed":
        primary.write_text(primary.read_text() + "# later generation\n")
    elif change == "missing":
        primary.unlink()
    else:
        original = Path.read_bytes

        def denied(path: Path) -> bytes:
            if path == primary:
                raise PermissionError("fixture binding read refused")
            return original(path)

        monkeypatch.setattr(Path, "read_bytes", denied)
    monkeypatch.setattr(supervisor_source, "spawn_candidate", lambda *_args, **_kwargs: pytest.fail("stale binding startup"))
    with pytest.raises((OSError, ValueError), match="binding|refused|cannot find|No such file"):
        source_start.ensure_supervisor(tmp_path, plan=plan)


def test_missing_optional_supervisor_configuration_is_absent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_dispatch import source_start

    _sources(monkeypatch)
    assert source_start.supervisor_plan(tmp_path) is None


@pytest.mark.parametrize("coordinator,supervisor", [(False, False), (True, False), (False, True), (True, True)])
def test_scheduling_absence_does_not_disable_independent_source_readiness(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, coordinator: bool, supervisor: bool,
) -> None:
    from agent_dispatch import coordinator_cli, installation_policy, source_start

    calls: list[str] = []
    pending_options: list[bool] = []

    def require_source() -> Path:
        return tmp_path

    def windows_policy(*_args: Any, **_options: Any) -> dict[str, object]:
        return {
            "windows_scheduled_task": "absent", "start_coordinator": coordinator,
            "start_supervisor": supervisor, "primary_start_supervisor": supervisor,
        }

    def supervisor_plan(_root: Path) -> str:
        return "captured"

    def cutover(*_args: Any, **_kwargs: Any) -> int:
        calls.append("coordinator")
        return 0

    monkeypatch.setattr(source_start, "require_selected_source", require_source)
    monkeypatch.setattr(installation_policy, "windows_policy", windows_policy)
    monkeypatch.setattr(source_start, "supervisor_plan", supervisor_plan)
    monkeypatch.setattr(coordinator_cli, "_cmd_cutover", cutover)

    def ensure_supervisor(
        _root: Path, *, plan: str, pending_on_timeout: bool = False,
    ) -> dict[str, object]:
        assert plan == "captured"
        pending_options.append(pending_on_timeout)
        calls.append("supervisor")
        return {"status": "ready"}

    monkeypatch.setattr(source_start, "ensure_supervisor", ensure_supervisor)
    assert source_start.command(argparse.Namespace(json=True)) == 0
    assert calls == (["coordinator"] if coordinator else []) + (["supervisor"] if supervisor else [])
    assert pending_options == ([True] if supervisor else [])


def test_explicit_native_scheduling_prepares_only_missing_owner_launchers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_dispatch import source_start

    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    custom = tmp_path / "serve-service.ps1"
    custom.write_text("# existing custom launcher\n")
    prepare_owner_launchers(tmp_path)
    prepare_owner_launchers(tmp_path)
    assert custom.read_text() == "# existing custom launcher\n"
    supervisor = (tmp_path / "supervise-service.ps1").read_text()
    assert "__source-start" in supervisor
    assert "current-version" in supervisor
    assert "last-known-good" not in supervisor
    assert "Start-ScheduledTask" not in supervisor
    assert "Register-ScheduledTask" not in supervisor


def test_native_classic_startup_retains_independent_disabled_profile_intent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_dispatch import coordinator_cli, installation_policy, source_start, supervisor_lane_status

    _sources(monkeypatch)
    (tmp_path / "supervisor.env").write_text("AGENT_DISPATCH_SUPERVISE_LABELS=primary\n")
    profiles = tmp_path / "supervisors"
    profiles.mkdir()
    (profiles / "child.env").write_text(
        "AGENT_DISPATCH_SUPERVISE_LABELS=child\nAGENT_DISPATCH_SUPERVISE_EXTRA_ARGS=--no-reactive\n",
    )
    coordinator_calls: list[str] = []
    supervisor_calls: list[tuple[str, list[str], str]] = []
    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.setattr(installation_policy, "windows_policy", lambda *_, **options: {
        "windows_scheduled_task": "preserve", "start_coordinator": True,
        "primary_start_supervisor": False,
        "start_supervisor": (
            options.get("observe_supervisor") is False
            or options.get("supervisor_profile") == "child"
        ),
    })
    def cutover(*_args: Any, **_kwargs: Any) -> int:
        coordinator_calls.append("coordinator")
        return 0

    monkeypatch.setattr(coordinator_cli, "_cmd_cutover", cutover)

    def ensure(
        _root: Path, profile: Path, arguments: list[str], **options: Any,
    ) -> dict[str, object]:
        generation = options.get("generation")
        assert isinstance(generation, str)
        supervisor_calls.append((profile.name, arguments, generation))
        return {"status": "ready"}

    monkeypatch.setattr(supervisor_lane_status, "ensure", ensure)
    assert source_start.command(argparse.Namespace(json=True)) == 0
    assert coordinator_calls == ["coordinator"]
    assert len(supervisor_calls) == 1
    profile_name, arguments, generation = supervisor_calls[0]
    assert profile_name == "child.env"
    assert "--no-reactive" in arguments
    assert arguments[0] == "supervise"
    assert arguments[1] != "serve"
    assert len(generation) == 64


def test_native_classic_extra_flags_cannot_bypass_the_environment_label_gate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_dispatch import source_start

    _sources(monkeypatch)
    (tmp_path / "supervisor.env").write_text(
        "AGENT_DISPATCH_SUPERVISE_LABELS= , , \n"
        "AGENT_DISPATCH_SUPERVISE_EXTRA_ARGS=--label extra-only\n",
    )
    plan = source_start.supervisor_plan(tmp_path)
    assert isinstance(plan, source_start.ClassicStartupPlan)
    assert plan.profiles == ()


def test_source_start_isolates_supervisor_from_coordinator_service_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_dispatch import coordinator_cli, source_start

    _sources(monkeypatch, declarations=[object()])
    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    for var in (
        "AGENT_DISPATCH_SHARED_URL",
        "AGENT_DISPATCH_FEDERATION_ROLE",
        "AGENT_DISPATCH_POOL_PUBLICATION",
        "AGENT_DISPATCH_CORE_V2",
        "AGENT_DISPATCH_WEBHOOK_GITHUB_SECRET_COMMAND",
    ):
        monkeypatch.delenv(var, raising=False)

    (tmp_path / "service.env").write_text(
        "AGENT_DISPATCH_HOST=127.0.0.1\n"
        "AGENT_DISPATCH_TOKEN=shared-bearer\n"
        f"AGENT_DISPATCH_DB={tmp_path / 'custom.db'}\n"
        "AGENT_DISPATCH_FEDERATION_ROLE=standby\n"
        "AGENT_DISPATCH_SHARED_URL=https://hub.example/agent-dispatch\n"
        "AGENT_DISPATCH_POOL_PUBLICATION=1\n",
        encoding="utf-8",
    )
    (tmp_path / "supervisor.env").write_text(
        "AGENT_DISPATCH_SUPERVISE_MODE=serve\n"
        "AGENT_DISPATCH_CORE_V2=1\n"
        "AGENT_DISPATCH_WEBHOOK_GITHUB_SECRET_COMMAND=echo hook-secret\n",
        encoding="utf-8",
    )

    observed: dict[str, dict[str, str | None]] = {}

    def cutover(_args: Any, **kwargs: Any) -> int:
        src_env = kwargs["source_environment"]
        observed["coordinator"] = {
            "shared_url": os.environ.get("AGENT_DISPATCH_SHARED_URL"),
            "pool_pub": os.environ.get("AGENT_DISPATCH_POOL_PUBLICATION"),
            "src_shared_url": src_env.get("AGENT_DISPATCH_SHARED_URL"),
        }
        return 0

    def ensure(_root: Path, **kwargs: Any) -> dict[str, object]:
        observed["supervisor"] = {
            "shared_url": os.environ.get("AGENT_DISPATCH_SHARED_URL"),
            "fed_role": os.environ.get("AGENT_DISPATCH_FEDERATION_ROLE"),
            "pool_pub": os.environ.get("AGENT_DISPATCH_POOL_PUBLICATION"),
            "token": os.environ.get("AGENT_DISPATCH_TOKEN"),
            "db": os.environ.get("AGENT_DISPATCH_DB"),
            "core_v2": os.environ.get("AGENT_DISPATCH_CORE_V2"),
            "webhook_cmd": os.environ.get("AGENT_DISPATCH_WEBHOOK_GITHUB_SECRET_COMMAND"),
        }
        return {"status": "ready"}

    monkeypatch.setattr(coordinator_cli, "_cmd_cutover", cutover)
    monkeypatch.setattr(source_start, "ensure_supervisor", ensure)

    assert source_start.command(argparse.Namespace(json=True)) == 0
    assert observed["coordinator"] == {
        "shared_url": "https://hub.example/agent-dispatch",
        "pool_pub": "1",
        "src_shared_url": "https://hub.example/agent-dispatch",
    }
    assert observed["supervisor"] == {
        "shared_url": None,
        "fed_role": None,
        "pool_pub": None,
        "token": "shared-bearer",
        "db": str(tmp_path / "custom.db"),
        "core_v2": "1",
        "webhook_cmd": "echo hook-secret",
    }


def test_disabled_primary_classic_profiles_use_own_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_dispatch import coordinator_cli, installation_policy, source_start, supervisor_lane_status

    _sources(monkeypatch)
    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.setattr(installation_policy, "windows_policy", lambda *_, **__: {
        "windows_scheduled_task": "preserve", "start_coordinator": True,
        "start_supervisor": True, "primary_start_supervisor": False,
    })
    monkeypatch.delenv("AGENT_DISPATCH_CORE_V2", raising=False)
    monkeypatch.delenv("AGENT_DISPATCH_TOKEN", raising=False)
    (tmp_path / "service.env").write_text("AGENT_DISPATCH_TOKEN=svc-tok\n", encoding="utf-8")
    (tmp_path / "supervisor.env").write_text(
        "AGENT_DISPATCH_SUPERVISE_LABELS=primary\nAGENT_DISPATCH_CORE_V2=0\n", encoding="utf-8",
    )
    profiles = tmp_path / "supervisors"
    profiles.mkdir()
    (profiles / "child.env").write_text(
        "AGENT_DISPATCH_SUPERVISE_LABELS=child\nAGENT_DISPATCH_CORE_V2=1\n", encoding="utf-8",
    )
    seen: list[tuple[str, str | None, str | None]] = []
    monkeypatch.setattr(coordinator_cli, "_cmd_cutover", lambda *_a, **_kw: 0)

    def fake_ensure(_root: Path, profile: Path, _args: list[str], **_opts: Any) -> dict[str, object]:
        seen.append((profile.name, os.environ.get("AGENT_DISPATCH_CORE_V2"), os.environ.get("AGENT_DISPATCH_TOKEN")))
        return {"status": "ready"}

    monkeypatch.setattr(supervisor_lane_status, "ensure", fake_ensure)
    assert source_start.command(argparse.Namespace(json=True)) == 0
    assert seen == [("child.env", "1", "svc-tok")]


def test_supervisor_plan_resolves_nondefault_env_from_supervisor_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_dispatch import source_start

    _sources(monkeypatch, declarations=[object()])
    monkeypatch.delenv("AGENT_DISPATCH_ENV", raising=False)
    (tmp_path / "supervisor.env").write_text(
        "AGENT_DISPATCH_SUPERVISE_MODE=serve\nAGENT_DISPATCH_ENV=staging\n", encoding="utf-8",
    )
    plan = source_start.supervisor_plan(tmp_path)
    assert isinstance(plan, source_start.SupervisorStartupPlan)
    assert plan.env == "staging"


def test_source_start_derives_coordinator_identity_from_captured_snapshot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_dispatch import config, coordinator_cli, install_paths, source_start

    _sources(monkeypatch, declarations=[object()])
    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.delenv("AGENT_DISPATCH_HOST", raising=False)
    monkeypatch.delenv("AGENT_DISPATCH_POOL_PUBLICATION", raising=False)

    svc = tmp_path / "service.env"
    svc.write_text(
        "AGENT_DISPATCH_HOST=127.0.0.1\nAGENT_DISPATCH_POOL_PUBLICATION=0\n",
        encoding="utf-8",
    )
    (tmp_path / "supervisor.env").write_text("AGENT_DISPATCH_SUPERVISE_MODE=serve\n", encoding="utf-8")

    real_capture = install_paths.capture_service_environment
    snapshot_ids: dict[str, str] = {}

    def capture_then_mutate(root: Path) -> dict[str, str]:
        first = real_capture(root)
        with install_paths.temporary_environment(first):
            snapshot_ids["first"] = source_start.config_identity(config.load_config(), base_dir=root)
        svc.write_text(
            "AGENT_DISPATCH_HOST=127.0.0.2\nAGENT_DISPATCH_POOL_PUBLICATION=1\n",
            encoding="utf-8",
        )
        return first

    monkeypatch.setattr(install_paths, "capture_service_environment", capture_then_mutate)
    monkeypatch.setattr(coordinator_cli, "_cmd_cutover", lambda *_a, **_kw: 0)

    def fake_ensure(_root: Path, **_kwargs: Any) -> dict[str, object]:
        snapshot_ids["supervisor"] = os.environ.get(install_paths.COORDINATOR_CONFIG_IDENTITY_ENV, "")
        return {"status": "ready"}

    monkeypatch.setattr(source_start, "ensure_supervisor", fake_ensure)

    assert source_start.command(argparse.Namespace(json=True)) == 0
    assert snapshot_ids["supervisor"] == snapshot_ids["first"]


def test_successor_handoff_refreshes_changed_coordinator_config_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_dispatch import config, install_paths, source_start, supervisor_source
    from tests.test_supervisor_source import VERSION, _incumbent

    _sources(monkeypatch, declarations=[object()])
    for var in (
        "AGENT_DISPATCH_HOST", "AGENT_DISPATCH_DB", "AGENT_DISPATCH_TOKEN",
        "AGENT_DISPATCH_POOL_PUBLICATION", "AGENT_DISPATCH_SHARED_URL",
        install_paths.COORDINATOR_CONFIG_IDENTITY_ENV,
        install_paths.SUPERVISOR_PRE_OVERLAY_ENV,
        install_paths.SUPERVISOR_PROFILE_SOURCE_ENV,
    ):
        monkeypatch.delenv(var, raising=False)

    monkeypatch.setenv(install_paths.COORDINATOR_CONFIG_IDENTITY_ENV, "stale-old-identity")
    monkeypatch.setenv("AGENT_DISPATCH_DB", str(tmp_path / "old.db"))

    (tmp_path / "service.env").write_text(
        "AGENT_DISPATCH_HOST=127.0.0.2\n"
        f"AGENT_DISPATCH_DB={tmp_path / 'new.db'}\n"
        "AGENT_DISPATCH_TOKEN=new-token\n"
        "AGENT_DISPATCH_POOL_PUBLICATION=1\n"
        "AGENT_DISPATCH_SHARED_URL=https://hub.example/agent-dispatch\n",
        encoding="utf-8",
    )
    expected_env = install_paths.capture_service_environment(tmp_path)
    with install_paths.temporary_environment(expected_env):
        expected_id = source_start.config_identity(config.load_config(), base_dir=tmp_path)

    daemon, *_ = cast(Any, _incumbent)(tmp_path, monkeypatch)
    captured_spawn: dict[str, Any] = {}

    def fake_spawn(_py: Any, _argv: Any, **kwargs: Any) -> Any:
        captured_spawn.update(kwargs)
        return SimpleNamespace(pid=999, poll=lambda: None, instance_receipt=object())

    monkeypatch.setattr(supervisor_source, "spawn_candidate", fake_spawn)
    monkeypatch.setattr(supervisor_source, "read_prepared", lambda *_a, **_k: None)

    assert supervisor_source.advance_handoff(daemon, tmp_path, VERSION, tmp_path / "py") is False
    child_env = captured_spawn["env"]
    assert child_env[install_paths.COORDINATOR_CONFIG_IDENTITY_ENV] == expected_id
    assert child_env["AGENT_DISPATCH_DB"] == str(tmp_path / "new.db")
    assert child_env["AGENT_DISPATCH_TOKEN"] == "new-token"
    assert "AGENT_DISPATCH_POOL_PUBLICATION" not in child_env
    assert "AGENT_DISPATCH_SHARED_URL" not in child_env


def test_live_profile_handoff_applies_non_cli_supervisor_env_edit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_dispatch import (
        install_paths, source_start, supervisor_lane_status, supervisor_profile, supervisor_source,
    )
    from tests.test_supervisor_source import VERSION, _incumbent

    _sources(monkeypatch, declarations=[object()])
    monkeypatch.delenv("AGENT_DISPATCH_CORE_V2", raising=False)
    monkeypatch.delenv("AGENT_DISPATCH_EXTRA_FLAG", raising=False)

    profile = tmp_path / "supervisor.env"
    profile.write_text(
        "AGENT_DISPATCH_SUPERVISE_MODE=serve\n"
        "AGENT_DISPATCH_CORE_V2=0\n"
        "AGENT_DISPATCH_EXTRA_FLAG=remove-me\n",
        encoding="utf-8",
    )
    initial_plan = source_start.supervisor_plan(tmp_path)
    assert isinstance(initial_plan, source_start.SupervisorStartupPlan)

    incumbent_env = install_paths.capture_supervisor_environment(
        tmp_path, profile_values=initial_plan.profile_values,
    )
    monkeypatch.setattr(os, "environ", dict(incumbent_env))

    daemon, *_ = cast(Any, _incumbent)(tmp_path, monkeypatch)
    daemon.machine = initial_plan.machine
    daemon.env = initial_plan.env
    daemon._self_update_stale_target = lambda _r, _v: None
    binding = supervisor_profile.MasterProfile(
        profile, initial_plan.profile_generation, list(initial_plan.argv),
        source_primary=True, profile_values=initial_plan.profile_values,
    )
    binding.configure(daemon)

    # Edit only non-CLI env vars in supervisor.env (toggle CORE_V2 and drop EXTRA_FLAG).
    profile.write_text(
        "AGENT_DISPATCH_SUPERVISE_MODE=serve\n"
        "AGENT_DISPATCH_CORE_V2=1\n",
        encoding="utf-8",
    )
    slot_py = tmp_path / "versions" / VERSION / ".venv" / "bin" / "python"
    slot_py.parent.mkdir(parents=True, exist_ok=True)
    slot_py.write_text("", encoding="utf-8")
    monkeypatch.setattr("agent_dispatch.self_update.read_current_version", lambda _r: VERSION)
    monkeypatch.setattr("agent_dispatch.self_update.slot_python", lambda _r, _v: str(slot_py))

    selected = daemon._self_update_stale_target(tmp_path, VERSION)
    assert selected == str(slot_py)

    captured_spawn: dict[str, Any] = {}

    def fake_spawn(_py: Any, _argv: Any, **kwargs: Any) -> Any:
        captured_spawn.update(kwargs)
        return SimpleNamespace(pid=1001, poll=lambda: None, instance_receipt=object())

    monkeypatch.setattr(supervisor_source, "spawn_candidate", fake_spawn)
    monkeypatch.setattr(supervisor_source, "read_prepared", lambda *_a, **_k: None)

    assert supervisor_source.advance_handoff(daemon, tmp_path, VERSION, selected) is False
    child_env = captured_spawn["env"]
    assert child_env["AGENT_DISPATCH_CORE_V2"] == "1"
    assert "AGENT_DISPATCH_EXTRA_FLAG" not in child_env
    assert captured_spawn["profile_binding"][supervisor_lane_status.GENERATION_ENV] == binding.next_generation

    # Editing AGENT_DISPATCH_ENV without explicit --env must fail the live-scope guard.
    profile.write_text(
        "AGENT_DISPATCH_SUPERVISE_MODE=serve\n"
        "AGENT_DISPATCH_ENV=staging\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="cannot change its machine or environment"):
        daemon._self_update_stale_target(tmp_path, VERSION)


def test_successor_handoff_preserves_inherited_path_clears_deleted_pins_and_declaration_profile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_dispatch import config, install_paths, source_start, supervisor_source
    from tests.test_supervisor_source import VERSION, _incumbent

    _sources(monkeypatch, declarations=[object()])
    for var in (
        "AGENT_DISPATCH_DB", "AGENT_DISPATCH_TOKEN", "AGENT_DISPATCH_ENV",
        install_paths.COORDINATOR_CONFIG_IDENTITY_ENV,
        install_paths.SUPERVISOR_PRE_OVERLAY_ENV,
        install_paths.SUPERVISOR_PROFILE_SOURCE_ENV,
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("PATH", "/usr/bin")

    (tmp_path / "service.env").write_text(
        f"AGENT_DISPATCH_DB={tmp_path / 'pinned.db'}\n"
        "AGENT_DISPATCH_TOKEN=pinned-token\n",
        encoding="utf-8",
    )
    (tmp_path / "supervisor.env").write_text(
        "AGENT_DISPATCH_ENV=staging\n"
        "PATH=/opt/tools:$PATH\n",
        encoding="utf-8",
    )
    svc_v1 = install_paths.capture_service_environment(tmp_path)
    incumbent_env = install_paths.capture_supervisor_environment(
        tmp_path,
        profile_values={"AGENT_DISPATCH_ENV": "staging", "PATH": "/opt/tools:$PATH"},
        service_env=svc_v1,
        coordinator_identity="old-id",
    )
    assert incumbent_env["PATH"] == "/opt/tools:/usr/bin"
    monkeypatch.setattr(os, "environ", dict(incumbent_env))

    # Delete service.env pins (coordinator returns to default tasks.db, no token).
    (tmp_path / "service.env").write_text("AGENT_DISPATCH_HOST=127.0.0.1\n", encoding="utf-8")
    expected_id = source_start.config_identity(
        config.Config(host="127.0.0.1", db_path=str(tmp_path / "tasks.db")),
        base_dir=tmp_path,
    )

    # Unbound declaration-driven primary (no MasterProfile) hands off.
    daemon, *_ = cast(Any, _incumbent)(tmp_path, monkeypatch)
    daemon._master_profile = None
    captured_spawn: dict[str, Any] = {}

    def fake_spawn(_py: Any, _argv: Any, **kwargs: Any) -> Any:
        captured_spawn.update(kwargs)
        return SimpleNamespace(pid=1002, poll=lambda: None, instance_receipt=object())

    monkeypatch.setattr(supervisor_source, "spawn_candidate", fake_spawn)
    monkeypatch.setattr(supervisor_source, "read_prepared", lambda *_a, **_k: None)

    assert supervisor_source.advance_handoff(daemon, tmp_path, VERSION, tmp_path / "py") is False
    child_env = captured_spawn["env"]
    assert child_env["PATH"] == "/opt/tools:/usr/bin"
    assert child_env["AGENT_DISPATCH_ENV"] == "staging"
    assert "AGENT_DISPATCH_DB" not in child_env
    assert "AGENT_DISPATCH_TOKEN" not in child_env
    assert child_env[install_paths.COORDINATOR_CONFIG_IDENTITY_ENV] == expected_id


def test_legacy_leaked_service_env_scrubbed_on_bootstrap_and_successor_handoff(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_dispatch import config, install_paths, source_start

    (tmp_path / "service.env").write_text(
        "AGENT_DISPATCH_HOST=127.0.0.1\n"
        "AGENT_DISPATCH_TOKEN=shared-tok\n"
        "AGENT_DISPATCH_FEDERATION_ROLE=standby\n"
        "AGENT_DISPATCH_SHARED_URL=https://hub.example/agent-dispatch\n"
        "AGENT_DISPATCH_POOL_PUBLICATION=1\n"
        "AGENT_DISPATCH_CORE_V2=1\n",
        encoding="utf-8",
    )
    (tmp_path / "supervisor.env").write_text(
        "AGENT_DISPATCH_SUPERVISE_MODE=serve\n"
        "AGENT_DISPATCH_CORE_V2=1\n",
        encoding="utf-8",
    )

    leaked = {
        "AGENT_DISPATCH_HOST": "127.0.0.1",
        "AGENT_DISPATCH_TOKEN": "shared-tok",
        "AGENT_DISPATCH_FEDERATION_ROLE": "standby",
        "AGENT_DISPATCH_SHARED_URL": "https://hub.example/agent-dispatch",
        "AGENT_DISPATCH_POOL_PUBLICATION": "1",
        "AGENT_DISPATCH_CORE_V2": "1",
    }

    # 1. Successor handoff from an unmarked (pre-isolation) incumbent scrubs leaked keys.
    handoff_env = install_paths.successor_supervisor_environment(
        tmp_path,
        load_config_fn=config.load_config,
        config_identity_fn=source_start.config_identity,
        profile_values={"AGENT_DISPATCH_SUPERVISE_MODE": "serve", "AGENT_DISPATCH_CORE_V2": "1"},
        base=leaked,
    )
    assert "AGENT_DISPATCH_SHARED_URL" not in handoff_env
    assert "AGENT_DISPATCH_FEDERATION_ROLE" not in handoff_env
    assert "AGENT_DISPATCH_POOL_PUBLICATION" not in handoff_env
    assert handoff_env["AGENT_DISPATCH_TOKEN"] == "shared-tok"
    assert handoff_env["AGENT_DISPATCH_CORE_V2"] == "1"
    assert handoff_env[install_paths.SUPERVISOR_ISOLATED_ENV] == "1"

    # 2. Candidate bootstrap scrubs leaked keys and refreshes cached pool_publication_enabled.
    monkeypatch.setattr(os, "environ", dict(leaked))
    fake_daemon = SimpleNamespace(_master_profile=None, pool_publication_enabled=True)
    install_paths.scrub_legacy_bootstrap_environment(fake_daemon, tmp_path)
    assert "AGENT_DISPATCH_SHARED_URL" not in os.environ
    assert "AGENT_DISPATCH_FEDERATION_ROLE" not in os.environ
    assert "AGENT_DISPATCH_POOL_PUBLICATION" not in os.environ
    assert "AGENT_DISPATCH_HOST" not in os.environ
    assert fake_daemon.pool_publication_enabled is False
    assert os.environ["AGENT_DISPATCH_TOKEN"] == "shared-tok"
    assert os.environ["AGENT_DISPATCH_CORE_V2"] == "1"
    assert os.environ[install_paths.SUPERVISOR_ISOLATED_ENV] == "1"

    # Once marked isolated, a deliberate operator override matching service.env is preserved.
    isolated_env = dict(os.environ)
    isolated_env["AGENT_DISPATCH_SHARED_URL"] = "https://hub.example/agent-dispatch"
    assert install_paths.scrub_leaked_coordinator_env(isolated_env, tmp_path) == []
    assert isolated_env["AGENT_DISPATCH_SHARED_URL"] == "https://hub.example/agent-dispatch"


def test_coordinator_config_identity_preserves_inherited_host_and_ignores_profile_pool_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_dispatch import config, install_paths, source_start

    monkeypatch.setenv("AGENT_DISPATCH_HOST", "127.0.0.2")
    monkeypatch.delenv("AGENT_DISPATCH_POOL_PUBLICATION", raising=False)
    monkeypatch.delenv(install_paths.COORDINATOR_CONFIG_IDENTITY_ENV, raising=False)
    (tmp_path / "service.env").write_text(
        "AGENT_DISPATCH_SHARED_URL=https://hub.example/agent-dispatch\n", encoding="utf-8",
    )
    base = dict(os.environ)
    coord_id = install_paths.coordinator_config_identity(
        tmp_path, load_config_fn=config.load_config, config_identity_fn=source_start.config_identity, base=base,
    )
    expected = source_start.config_identity(
        config.Config(
            host="127.0.0.2",
            port=config.DEFAULT_PORT,
            db_path=str(tmp_path / "tasks.db"),
            pool_publication_enabled=False,
        ),
        base_dir=tmp_path,
    )
    assert coord_id == expected

    # Named master profile setting AGENT_DISPATCH_POOL_PUBLICATION=1 and repeating HOST still preserves coord_id.
    child_env = install_paths.capture_supervisor_environment(
        tmp_path,
        profile_values={"AGENT_DISPATCH_HOST": "127.0.0.2", "AGENT_DISPATCH_POOL_PUBLICATION": "1"},
        profile_name="master.env",
        base=base,
        coordinator_identity=coord_id,
    )
    with install_paths.temporary_environment(child_env):
        assert install_paths.coordinator_config_identity(
            tmp_path, load_config_fn=config.load_config, config_identity_fn=source_start.config_identity,
        ) == expected
