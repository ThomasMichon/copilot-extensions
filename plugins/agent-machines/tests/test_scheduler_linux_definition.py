"""Full-definition recognition uses inert renderers and fixture-owned files."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_machines import scheduler_retirement as retirement
from agent_machines import self_update_tasks
from agent_machines.legacy_fleet_definitions import historical_linux_bodies


@dataclass(frozen=True)
class Tier:
    task_name: str = "example-update"


class Tasks:
    TIER_SPECS = {"sweep": Tier()}
    sys = SimpleNamespace(platform="linux")

    @staticmethod
    def _linux_unit_dir(home: Path) -> Path:
        return home / ".config" / "systemd" / "user"

    @staticmethod
    def _systemd_quote(value: str) -> str:
        return f'"{value}"'

    @staticmethod
    def render_linux_service_unit(
        tier: str, *, home: Path, machine: str | None = None,
    ) -> str:
        selector = f" --machine {machine}" if machine is not None else ""
        return (
            f"[Unit]\nDescription=example {tier}\n\n[Service]\nType=oneshot\n"
            f"WorkingDirectory={home}\nEnvironment=PATH=/example/bin\n"
            f"ExecStart=/example/update {tier}{selector}\n"
        )

    @staticmethod
    def render_linux_timer_unit(tier: str) -> str:
        return f"[Unit]\nDescription=example {tier}\n\n[Timer]\nOnCalendar=daily\n"


@pytest.fixture(autouse=True)
def isolated_xdg(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)


@pytest.fixture(autouse=True)
def admission_provider(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], Any]:
    original = retirement._retirement_tasks
    monkeypatch.setattr(retirement, "_retirement_tasks", lambda kind: Tasks)
    return original


@pytest.fixture(autouse=True)
def manager_account(monkeypatch: pytest.MonkeyPatch) -> Callable[[Path], None]:
    original = retirement._require_linux_account
    monkeypatch.setattr(retirement, "_require_linux_account", lambda home: None)
    return original


def put_units(home: Path, body: str) -> tuple[Path, Path]:
    directory = Tasks._linux_unit_dir(home)
    directory.mkdir(parents=True)
    service = directory / "example-update.service"
    timer = directory / "example-update.timer"
    service.write_bytes(body.encode("utf-8"))
    timer.write_bytes(Tasks.render_linux_timer_unit("sweep").encode("utf-8"))
    return service, timer


@dataclass
class AdmissionOutcome:
    argv: list[str]
    returncode: int
    stdout: str
    stderr: str = ""

    @property
    def output(self) -> str:
        return self.stdout + self.stderr


class AdmissionRunner:
    def __init__(
        self, home: Path, *,
        service: dict[str, str] | None = None,
        timer: dict[str, str] | None = None,
        after_query: Callable[[str], None] | None = None,
        manager_output: str | None = None,
        loaded: bool = True,
    ) -> None:
        self.home = home
        self.service = service or {}
        self.timer = timer or {}
        self.after_query = after_query
        self.manager_output = manager_output
        self.loaded = loaded
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], *, timeout: int = 300) -> AdmissionOutcome:
        assert timeout == 30
        if argv[0] == "busctl":
            assert argv == [
                "busctl", "--user", "--json=short", "--no-pager", "--timeout=25",
                "--auto-start=no", "--allow-interactive-authorization=no", "call",
                "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
                "org.freedesktop.DBus.Properties", "Get", "ss",
                "org.freedesktop.systemd1.Manager", "UnitPath",
            ]
            self.calls.append(argv)
            output = (
                json.dumps({"type": "v", "data": [
                    {"type": "as", "data": [str(Tasks._linux_unit_dir(self.home))]},
                ]})
                if self.manager_output is None else self.manager_output
            )
            return AdmissionOutcome(argv, 0, output)
        assert argv[:3] == ["systemctl", "--user", "show"]
        unit = argv[3]
        timer = unit.endswith(".timer")
        path = Tasks._linux_unit_dir(self.home) / unit
        present = path.exists() and self.loaded
        values = {
            "LoadState": "loaded" if present else "not-found",
            "ActiveState": "active" if present and timer else "inactive",
            "SubState": "waiting" if present and timer else "dead",
            "Job": "0", "FragmentPath": str(path) if present else "", "DropInPaths": "",
            "NeedDaemonReload": "no",
        }
        if not timer:
            values.update(MainPID="0", ControlPID="0", ControlGroup="")
        values.update(self.timer if timer else self.service)
        assert argv[4:] == [f"--property={key}" for key in values]
        self.calls.append(argv)
        if self.after_query is not None:
            self.after_query(unit)
        return AdmissionOutcome(argv, 0, "\n".join(f"{key}={value}" for key, value in values.items()))


@pytest.mark.parametrize("kind", ["self", "fleet"])
@pytest.mark.parametrize("present", ["neither", "service", "timer", "both"])
def test_retirement_admits_unloaded_exact_or_absent_definitions(
    tmp_path: Path, kind: str, present: str,
) -> None:
    body = Tasks.render_linux_service_unit("sweep", home=tmp_path)
    service, timer = put_units(tmp_path, body)
    if present in {"neither", "timer"}:
        service.unlink()
    if present in {"neither", "service"}:
        timer.unlink()
    runner = AdmissionRunner(tmp_path, loaded=False)
    proof = retirement.require_linux_retirement(kind, "sweep", home=tmp_path, runner=runner)
    proof.verify()
    assert not proof.mutated
    assert len(runner.calls) == 3
    assert proof.files[service].contents == (body.encode() if service.exists() else None)
    assert proof.files[timer].contents == (
        Tasks.render_linux_timer_unit("sweep").encode() if timer.exists() else None
    )


def test_absent_retirement_creates_nothing(tmp_path: Path) -> None:
    proof = retirement.require_linux_retirement(
        "self", "sweep", home=tmp_path, runner=AdmissionRunner(tmp_path),
    )
    assert not proof.mutated
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("foreign", ["body", "machine"])
def test_retirement_recognizes_definitions_before_scheduler_queries(
    tmp_path: Path, foreign: str,
) -> None:
    body = Tasks.render_linux_service_unit("sweep", home=tmp_path, machine="example-node")
    if foreign == "body":
        body = body.replace("Description=example", "Description=foreign")
    put_units(tmp_path, body)
    runner = AdmissionRunner(tmp_path)
    with pytest.raises(retirement.RetirementRefused, match="exact owned body"):
        retirement.require_linux_retirement(
            "self", "sweep", home=tmp_path, runner=runner,
            machine="other-node" if foreign == "machine" else None,
        )
    assert runner.calls == []


def test_failed_loaded_units_still_need_effective_definition_ownership(tmp_path: Path) -> None:
    put_units(tmp_path, Tasks.render_linux_service_unit("sweep", home=tmp_path))
    failed = {"ActiveState": "failed", "SubState": "failed"}
    with pytest.raises(retirement.RetirementRefused, match="effective loaded"):
        retirement.require_linux_retirement(
            "self", "sweep", home=tmp_path,
            runner=AdmissionRunner(tmp_path, service=failed, timer=failed),
        )


@pytest.mark.parametrize("changes", [
    {"Job": "1"}, {"MainPID": "42"}, {"ControlPID": "43"},
    {"ControlGroup": "/user.slice/example-update.service"},
    {"ActiveState": "active", "SubState": "running"},
])
def test_retirement_preserves_inflight_service(
    tmp_path: Path, changes: dict[str, str],
) -> None:
    put_units(tmp_path, Tasks.render_linux_service_unit("sweep", home=tmp_path))
    with pytest.raises(retirement.RetirementBusy, match="service.*active/queued"):
        retirement.require_linux_retirement(
            "self", "sweep", home=tmp_path, runner=AdmissionRunner(tmp_path, service=changes),
        )


@pytest.mark.parametrize("changes", [
    {"Job": "1"}, {"ActiveState": "activating"}, {"SubState": "elapsed"},
])
def test_retirement_preserves_pending_timer_dispatch(
    tmp_path: Path, changes: dict[str, str],
) -> None:
    put_units(tmp_path, Tasks.render_linux_service_unit("sweep", home=tmp_path))
    with pytest.raises(retirement.RetirementBusy, match="timer.*pending dispatch"):
        retirement.require_linux_retirement(
            "self", "sweep", home=tmp_path, runner=AdmissionRunner(tmp_path, timer=changes),
        )


@pytest.mark.parametrize("suffix", ["service", "timer"])
@pytest.mark.parametrize("changes", [
    {"FragmentPath": "/fixture/foreign.service"}, {"DropInPaths": "/fixture/override.conf"},
])
def test_loaded_unit_requires_the_exact_captured_fragment_without_dropins(
    tmp_path: Path, suffix: str, changes: dict[str, str],
) -> None:
    put_units(tmp_path, Tasks.render_linux_service_unit("sweep", home=tmp_path))
    runner = AdmissionRunner(
        tmp_path, service=changes if suffix == "service" else None,
        timer=changes if suffix == "timer" else None,
    )
    with pytest.raises(retirement.RetirementRefused, match=f"loaded {suffix} ownership"):
        retirement.require_linux_retirement("self", "sweep", home=tmp_path, runner=runner)


def test_loaded_unit_with_no_captured_file_is_not_owned(tmp_path: Path) -> None:
    directory = Tasks._linux_unit_dir(tmp_path)
    runner = AdmissionRunner(tmp_path, service={
        "LoadState": "loaded", "FragmentPath": str(directory / "example-update.service"),
    })
    with pytest.raises(retirement.RetirementRefused, match="loaded service ownership"):
        retirement.require_linux_retirement("self", "sweep", home=tmp_path, runner=runner)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("suffix", ["service", "timer"])
@pytest.mark.parametrize("reload", ["yes", "", "unknown"])
def test_retirement_requires_explicit_current_loaded_definitions(
    tmp_path: Path, suffix: str, reload: str,
) -> None:
    put_units(tmp_path, Tasks.render_linux_service_unit("sweep", home=tmp_path))
    changes = {"NeedDaemonReload": reload}
    runner = AdmissionRunner(
        tmp_path, service=changes if suffix == "service" else None,
        timer=changes if suffix == "timer" else None,
    )
    with pytest.raises(retirement.RetirementRefused):
        retirement.require_linux_retirement("self", "sweep", home=tmp_path, runner=runner)


@pytest.mark.parametrize("paths", ["", "/foreign/units", "relative/units"])
def test_retirement_requires_the_manager_to_search_the_selected_directory(
    tmp_path: Path, paths: str,
) -> None:
    put_units(tmp_path, Tasks.render_linux_service_unit("sweep", home=tmp_path))
    with pytest.raises(retirement.RetirementRefused, match="manager.*scope"):
        retirement.require_linux_retirement(
            "self", "sweep", home=tmp_path, runner=AdmissionRunner(tmp_path, manager_output=json.dumps({
                "type": "v", "data": [{"type": "as", "data": [paths] if paths else []}],
            })),
        )


@pytest.mark.parametrize("suffix", ["service", "timer"])
def test_retirement_refuses_unproven_effective_loaded_definitions(
    tmp_path: Path, suffix: str,
) -> None:
    paths = put_units(tmp_path, Tasks.render_linux_service_unit("sweep", home=tmp_path))
    os.utime(paths[1 if suffix == "timer" else 0], (1, 1))
    with pytest.raises(retirement.RetirementRefused, match="effective loaded"):
        retirement.require_linux_retirement(
            "self", "sweep", home=tmp_path, runner=AdmissionRunner(tmp_path),
        )


def test_manager_search_scope_keeps_spaces_in_unrelated_entries(tmp_path: Path) -> None:
    output = json.dumps({
        "type": "v", "data": [{
            "type": "as",
            "data": ["/fixture/other directory", str(Tasks._linux_unit_dir(tmp_path))],
        }],
    })
    proof = retirement.require_linux_retirement(
        "self", "sweep", home=tmp_path, runner=AdmissionRunner(tmp_path, manager_output=output),
    )
    assert not proof.mutated


def test_manager_search_scope_preserves_the_selected_directory_with_spaces(tmp_path: Path) -> None:
    home = tmp_path / "home with spaces"
    home.mkdir()
    proof = retirement.require_linux_retirement(
        "self", "sweep", home=home, runner=AdmissionRunner(home),
    )
    assert not proof.mutated
    assert list(home.iterdir()) == []


@pytest.mark.parametrize("reply", [
    {"type": "s", "data": "/fixture/units"},
    {"type": "v", "data": [{"type": "s", "data": ["/fixture/units"]}]},
    {"type": "v", "data": [{"type": "as", "data": [1]}]},
])
def test_manager_search_scope_requires_a_typed_string_array(
    tmp_path: Path, reply: dict[str, Any],
) -> None:
    with pytest.raises(retirement.RetirementRefused, match="manager.*scope"):
        retirement.require_linux_retirement(
            "self", "sweep", home=tmp_path,
            runner=AdmissionRunner(tmp_path, manager_output=json.dumps(reply)),
        )


@pytest.mark.parametrize("error", [
    FileNotFoundError("fixture busctl unavailable"), subprocess.TimeoutExpired("busctl", 1),
])
def test_unavailable_typed_scope_reader_refuses_without_a_fallback(
    tmp_path: Path, error: Exception,
) -> None:
    def unavailable(argv: list[str], *, timeout: int = 300) -> AdmissionOutcome:
        assert argv[0] == "busctl" and timeout == 30
        raise error

    with pytest.raises(retirement.RetirementRefused, match="manager.*scope.*unavailable"):
        retirement.require_linux_retirement("self", "sweep", home=tmp_path, runner=unavailable)


@pytest.mark.parametrize("case", ["ok", "effective", "owner", "runtime", "bus", "unit_path", "platform"])
def test_native_manager_account_scope_refuses_foreign_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
    manager_account: Callable[[Path], None],
) -> None:
    uid = tmp_path.stat().st_uid
    environment = {
        "runtime": {"XDG_RUNTIME_DIR": "/foreign/runtime"},
        "bus": {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/foreign/bus"},
        "unit_path": {"SYSTEMD_UNIT_PATH": "/foreign/units"},
    }.get(case, {})
    monkeypatch.setattr(retirement, "sys", SimpleNamespace(platform="darwin" if case == "platform" else "linux"))
    monkeypatch.setattr(retirement, "os", SimpleNamespace(
        getuid=lambda: uid + (case == "owner"),
        geteuid=lambda: uid + (case in {"owner", "effective"}),
        environ=environment,
    ))
    if case == "ok":
        manager_account(tmp_path)
    else:
        with pytest.raises(retirement.RetirementRefused, match="manager.*(scope|account)"):
            manager_account(tmp_path)


@pytest.mark.parametrize("queried", ["service", "timer"])
@pytest.mark.parametrize("changed", ["service", "timer"])
def test_retirement_keeps_original_proof_across_scheduler_queries(
    tmp_path: Path, queried: str, changed: str,
) -> None:
    paths = put_units(tmp_path, Tasks.render_linux_service_unit("sweep", home=tmp_path))

    def replace(unit: str) -> None:
        if unit.endswith("." + queried):
            paths[1 if changed == "timer" else 0].write_bytes(b"foreign replacement")

    with pytest.raises(retirement.RetirementRefused, match="changed"):
        retirement.require_linux_retirement(
            "self", "sweep", home=tmp_path,
            runner=AdmissionRunner(tmp_path, after_query=replace),
        )


def test_retirement_rechecks_directory_after_the_last_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    put_units(tmp_path, Tasks.render_linux_service_unit("sweep", home=tmp_path))

    def change_root(unit: str) -> None:
        if unit.endswith(".timer"):
            monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "other"))

    with pytest.raises(retirement.RetirementRefused, match="XDG_CONFIG_HOME"):
        retirement.require_linux_retirement(
            "self", "sweep", home=tmp_path,
            runner=AdmissionRunner(tmp_path, after_query=change_root),
        )


@pytest.mark.parametrize("kind", ["self", "fleet"])
def test_retirement_live_lock_prevents_scheduler_queries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    from agent_machines import fleet_update_state, self_update_state

    state = fleet_update_state if kind == "fleet" else self_update_state
    lock = state.lock_path("sweep", tmp_path)
    lock.parent.mkdir(parents=True)
    lock.write_bytes(b'{"pid": 42}')
    monkeypatch.setattr(retirement, "_recorded_pid_alive", lambda pid: True)
    runner = AdmissionRunner(tmp_path)
    with pytest.raises(retirement.RetirementBusy, match="lock is active"):
        retirement.require_linux_retirement(kind, "sweep", home=tmp_path, runner=runner)
    assert runner.calls == []
    assert lock.read_bytes() == b'{"pid": 42}'


def test_retirement_returns_proof_that_still_detects_later_changes(tmp_path: Path) -> None:
    service, _ = put_units(tmp_path, Tasks.render_linux_service_unit("sweep", home=tmp_path))
    proof = retirement.require_linux_retirement(
        "self", "sweep", home=tmp_path, runner=AdmissionRunner(tmp_path, loaded=False),
    )
    service.write_bytes(b"later foreign service")
    with pytest.raises(retirement.RetirementRefused, match="changed"):
        proof.verify()


def test_retirement_does_not_recognize_a_different_directory_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    owned_body = Tasks.render_linux_service_unit("sweep", home=tmp_path)
    service, _ = put_units(tmp_path, owned_body.replace("Description=example", "Description=foreign"))
    directory = service.parent
    alternate, saved = tmp_path / "alternate", tmp_path / "saved"
    alternate.mkdir()
    (alternate / service.name).write_text(owned_body)
    (alternate / "example-update.timer").write_text(Tasks.render_linux_timer_unit("sweep"))
    inspect = retirement.inspect_linux_definition

    def swapped(*args: Any, **kwargs: Any) -> tuple[bool, Path, str]:
        directory.rename(saved)
        alternate.rename(directory)
        try:
            return inspect(*args, **kwargs)
        finally:
            directory.rename(alternate)
            saved.rename(directory)

    monkeypatch.setattr(retirement, "inspect_linux_definition", swapped)
    runner = AdmissionRunner(tmp_path)
    with pytest.raises(retirement.RetirementRefused, match="exact owned body"):
        retirement.require_linux_retirement("self", "sweep", home=tmp_path, runner=runner)
    assert runner.calls == []


@pytest.mark.parametrize("kind", ["self", "fleet"])
@pytest.mark.parametrize("queried", ["service", "timer"])
def test_retirement_rechecks_a_lock_created_during_a_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, queried: str,
) -> None:
    from agent_machines import fleet_update_state, self_update_state

    put_units(tmp_path, Tasks.render_linux_service_unit("sweep", home=tmp_path))
    state = fleet_update_state if kind == "fleet" else self_update_state
    lock = state.lock_path("sweep", tmp_path)
    monkeypatch.setattr(retirement, "_recorded_pid_alive", lambda pid: True)

    def start_update(unit: str) -> None:
        if unit.endswith("." + queried):
            lock.parent.mkdir(parents=True, exist_ok=True)
            lock.write_bytes(b'{"pid": 42}')

    with pytest.raises(retirement.RetirementBusy, match="lock is active"):
        retirement.require_linux_retirement(
            kind, "sweep", home=tmp_path,
            runner=AdmissionRunner(tmp_path, after_query=start_update),
        )
    assert lock.read_bytes() == b'{"pid": 42}'


@pytest.mark.parametrize("kind", ["self", "fleet"])
def test_retirement_selects_unit_and_lock_family_from_kind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str,
    admission_provider: Callable[[str], Any],
) -> None:
    from agent_machines import fleet_update_state, self_update_state

    monkeypatch.setattr(retirement, "_retirement_tasks", admission_provider)
    tasks = admission_provider("fleet" if kind == "self" else "self")
    unit = tasks.TIER_SPECS["sweep"].task_name
    directory = tasks._linux_unit_dir(tmp_path)
    directory.mkdir(parents=True)
    (directory / f"{unit}.service").write_text(
        tasks.render_linux_service_unit("sweep", home=tmp_path),
    )
    (directory / f"{unit}.timer").write_text(tasks.render_linux_timer_unit("sweep"))
    state = fleet_update_state if kind == "self" else self_update_state
    lock = state.lock_path("sweep", tmp_path)
    lock.parent.mkdir(parents=True)
    lock.write_bytes(b'{"pid": 42}')
    monkeypatch.setattr(retirement, "_recorded_pid_alive", lambda pid: True)
    proof = retirement.require_linux_retirement(
        kind, "sweep", home=tmp_path, runner=AdmissionRunner(tmp_path),
    )
    selected = admission_provider(kind).TIER_SPECS["sweep"].task_name
    assert set(proof.files) == {directory / f"{selected}.{suffix}" for suffix in ("service", "timer")}
    assert all(snapshot.contents is None for snapshot in proof.files.values())
    assert lock.read_bytes() == b'{"pid": 42}'
    assert (directory / f"{unit}.service").exists()


@pytest.mark.parametrize("kind", ["self", "fleet"])
@pytest.mark.parametrize("present", ["neither", "service", "timer", "both"])
def test_current_and_partial_definitions(
    tmp_path: Path, kind: str, present: str,
) -> None:
    body = Tasks.render_linux_service_unit("sweep", home=tmp_path)
    service, timer = put_units(tmp_path, body)
    if present in {"neither", "timer"}:
        service.unlink()
    if present in {"neither", "service"}:
        timer.unlink()
    assert retirement.inspect_linux_definition(kind, Tasks, "sweep", home=tmp_path) == (
        present != "neither", service.parent,
        body if present in {"service", "both"} else "",
    )


def test_absent_definition_creates_nothing(tmp_path: Path) -> None:
    assert retirement.inspect_linux_definition("fleet", Tasks, "sweep", home=tmp_path) == (
        False, Tasks._linux_unit_dir(tmp_path), "",
    )
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("index", range(4))
def test_all_historical_fleet_bodies(tmp_path: Path, index: int) -> None:
    body = sorted(historical_linux_bodies(Tasks, home=tmp_path))[index]
    put_units(tmp_path, body)
    assert retirement.inspect_linux_definition("fleet", Tasks, "sweep", home=tmp_path)[2] == body


def test_self_without_environment_and_inferred_machine(tmp_path: Path) -> None:
    body = Tasks.render_linux_service_unit("sweep", home=tmp_path, machine="example-node:1")
    body = body.replace("Environment=PATH=/example/bin\n", "")
    put_units(tmp_path, body)
    assert retirement.inspect_linux_definition("self", Tasks, "sweep", home=tmp_path)[2] == body
    with pytest.raises(retirement.RetirementRefused, match="exact owned body"):
        retirement.inspect_linux_definition("self", Tasks, "sweep", home=tmp_path, machine="other")


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("Description=example", "Description=foreign"),
        ("Type=oneshot", "Type=simple"),
        ("WorkingDirectory=", "WorkingDirectory=/foreign"),
        ("PATH=/example/bin", "PATH=/foreign/bin"),
        ("ExecStart=", "ExecStart=/foreign "),
        ("[Service]", "[Service]\nExecStartPost=/foreign"),
        ("\n", "\r\n"),
    ],
)
def test_same_action_is_not_full_definition_ownership(
    tmp_path: Path, old: str, new: str,
) -> None:
    body = Tasks.render_linux_service_unit("sweep", home=tmp_path).replace(old, new)
    service, _ = put_units(tmp_path, body)
    with pytest.raises(retirement.RetirementRefused, match="exact owned body"):
        retirement.inspect_linux_definition("fleet", Tasks, "sweep", home=tmp_path)
    assert service.read_bytes() == body.encode("utf-8")


def test_foreign_timer_refuses_even_with_exact_service(tmp_path: Path) -> None:
    body = Tasks.render_linux_service_unit("sweep", home=tmp_path)
    _, timer = put_units(tmp_path, body)
    timer.write_bytes(b"[Timer]\nOnCalendar=hourly\n")
    with pytest.raises(retirement.RetirementRefused, match="exact owned body"):
        retirement.inspect_linux_definition("fleet", Tasks, "sweep", home=tmp_path)


@pytest.mark.parametrize("configured", ["relative", "different", "same"])
def test_xdg_directory_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, configured: str,
) -> None:
    root = {"relative": "relative", "different": str(tmp_path / "xdg"),
            "same": str(tmp_path / ".config")}[configured]
    monkeypatch.setenv("XDG_CONFIG_HOME", root)
    if configured == "same":
        assert retirement.inspect_linux_definition("fleet", Tasks, "sweep", home=tmp_path)[0] is False
    else:
        with pytest.raises(retirement.RetirementRefused, match="XDG_CONFIG_HOME"):
            retirement.inspect_linux_definition("fleet", Tasks, "sweep", home=tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_definition_reads_guarded_bytes_not_unchecked_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = Tasks.render_linux_service_unit("sweep", home=tmp_path)
    put_units(tmp_path, body)

    def unchecked_read(*args: object, **kwargs: object) -> str:
        raise AssertionError("definition inspection must use guarded snapshots")

    monkeypatch.setattr(Path, "read_text", unchecked_read)
    assert retirement.inspect_linux_definition("fleet", Tasks, "sweep", home=tmp_path)[2] == body


def test_invalid_utf8_refuses_without_replacement(tmp_path: Path) -> None:
    service, _ = put_units(tmp_path, "")
    service.write_bytes(b"\xff")
    with pytest.raises(retirement.RetirementRefused, match="not UTF-8"):
        retirement.inspect_linux_definition("fleet", Tasks, "sweep", home=tmp_path)
    assert service.read_bytes() == b"\xff"


@pytest.mark.parametrize("change", ["service", "timer", "directory"])
def test_definition_changes_during_rendering_refuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    body = Tasks.render_linux_service_unit("sweep", home=tmp_path)
    service, timer = put_units(tmp_path, body)

    def renderer(tier: str, *, home: Path) -> str:
        if change == "directory":
            monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "new-config"))
        else:
            (service if change == "service" else timer).write_bytes(b"changed")
        return body

    monkeypatch.setattr(Tasks, "render_linux_service_unit", renderer)
    with pytest.raises(retirement.RetirementRefused, match="changed|XDG_CONFIG_HOME"):
        retirement.inspect_linux_definition("fleet", Tasks, "sweep", home=tmp_path)


@pytest.mark.parametrize(
    ("machine", "home_name"),
    [
        ("_example-node", ""), ("n\u0153ud-1", ""), ("Example Node", ""),
        ('Example "Node"', ""), ("example\\node", ""), ("example'node", ""),
        (None, "example --machine wrong"), ("actual-node", "example --machine wrong"),
    ],
)
@pytest.mark.parametrize("environment", [True, False])
def test_native_renderer_selector_inference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, machine: str | None,
    home_name: str, environment: bool,
) -> None:
    monkeypatch.setattr(self_update_tasks, "sys", SimpleNamespace(platform="linux"))
    home = tmp_path / home_name if home_name else tmp_path
    body = self_update_tasks.render_linux_service_unit("sweep", home=home, machine=machine)
    if not environment:
        body = "".join(
            line for line in body.splitlines(keepends=True) if not line.startswith("Environment=")
        )
    directory = self_update_tasks._linux_unit_dir(home)
    directory.mkdir(parents=True)
    self_update_tasks._linux_service_unit_path("sweep", home).write_bytes(body.encode("utf-8"))
    self_update_tasks._linux_timer_unit_path("sweep", home).write_bytes(
        self_update_tasks.render_linux_timer_unit("sweep").encode("utf-8"),
    )
    assert retirement.inspect_linux_definition(
        "self", self_update_tasks, "sweep", home=home,
    ) == (True, directory, body)
    with pytest.raises(retirement.RetirementRefused, match="exact owned body"):
        retirement.inspect_linux_definition(
            "self", self_update_tasks, "sweep", home=home, machine="other",
        )
