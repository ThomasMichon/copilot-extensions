"""Full-definition recognition uses inert renderers and fixture-owned files."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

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
        tier: str, *, home: Path, machine: str | None = None, legacy: bool = False,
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


def put_units(home: Path, body: str) -> tuple[Path, Path]:
    directory = Tasks._linux_unit_dir(home)
    directory.mkdir(parents=True)
    service = directory / "example-update.service"
    timer = directory / "example-update.timer"
    service.write_bytes(body.encode("utf-8"))
    timer.write_bytes(Tasks.render_linux_timer_unit("sweep").encode("utf-8"))
    return service, timer


@pytest.mark.parametrize("foreign", ["service", "timer"])
def test_existing_proof_recognition_uses_captured_bytes_not_a_later_generation(
    tmp_path: Path, foreign: str,
) -> None:
    body = Tasks.render_linux_service_unit("sweep", home=tmp_path)
    service, timer = put_units(tmp_path, body)
    path = service if foreign == "service" else timer
    expected = path.read_bytes()
    path.write_bytes(b"foreign captured definition")
    proof = retirement.LinuxUnitProof.capture((service, timer))
    path.write_bytes(expected)
    with pytest.raises(retirement.RetirementRefused, match="exact owned body"):
        retirement._inspect_linux_definition_proof(
            "self", Tasks, "sweep", proof, directory=service.parent, home=tmp_path,
        )
    assert path.read_bytes() == expected


def test_existing_proof_recognition_does_not_capture_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = Tasks.render_linux_service_unit("sweep", home=tmp_path)
    service, timer = put_units(tmp_path, body)
    proof = retirement.LinuxUnitProof.capture((service, timer))

    def forbidden(*args: object) -> retirement.LinuxUnitProof:
        raise AssertionError("existing proof must not be recaptured")

    monkeypatch.setattr(retirement.LinuxUnitProof, "capture", forbidden)
    assert retirement._inspect_linux_definition_proof(
        "self", Tasks, "sweep", proof, directory=service.parent, home=tmp_path,
    ) == (True, service.parent, body)
    assert not proof.mutated


@pytest.mark.parametrize("shape", ["missing_service", "missing_timer", "extra"])
def test_existing_proof_must_address_exactly_the_tier_pair(tmp_path: Path, shape: str) -> None:
    directory = Tasks._linux_unit_dir(tmp_path)
    paths: tuple[Path, ...] = (directory / "example-update.service", directory / "example-update.timer")
    if shape == "missing_service":
        paths = paths[1:]
    elif shape == "missing_timer":
        paths = paths[:1]
    else:
        unrelated = tmp_path / "unrelated"
        unrelated.write_bytes(b"not a tier file")
        paths = (*paths, unrelated)
    proof = retirement.LinuxUnitProof.capture(paths)
    with pytest.raises(retirement.RetirementRefused, match="exactly.*service.*timer"):
        retirement._inspect_linux_definition_proof(
            "self", Tasks, "sweep", proof, directory=directory, home=tmp_path,
        )


@pytest.mark.parametrize("refusal", ["body", "scope"])
def test_existing_proof_refusal_preserves_prior_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusal: str,
) -> None:
    body = Tasks.render_linux_service_unit("sweep", home=tmp_path)
    service, timer = put_units(tmp_path, body)
    proof = retirement.LinuxUnitProof.capture((service, timer))
    replacement = "foreign replacement" if refusal == "body" else body
    proof.write(service, replacement)
    if refusal == "scope":
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "different"))
    with pytest.raises(retirement.RetirementPartialMutation) as caught:
        retirement._inspect_linux_definition_proof(
            "self", Tasks, "sweep", proof, directory=service.parent, home=tmp_path,
        )
    assert caught.value.changed
    assert service.read_bytes() == replacement.encode()


@pytest.mark.parametrize("mutated", [False, True])
def test_unsupported_tier_retains_existing_proof_effect_status(tmp_path: Path, mutated: bool) -> None:
    body = Tasks.render_linux_service_unit("sweep", home=tmp_path)
    service, timer = put_units(tmp_path, body)
    proof = retirement.LinuxUnitProof.capture((service, timer))
    if mutated:
        proof.write(service, body)
    error = retirement.RetirementPartialMutation if mutated else retirement.RetirementRefused
    with pytest.raises(error, match="unsupported.*tier"):
        retirement._inspect_linux_definition_proof(
            "self", Tasks, "unsupported", proof, directory=service.parent, home=tmp_path,
        )


def test_standalone_inspection_refuses_an_unsupported_tier_without_creating_state(tmp_path: Path) -> None:
    with pytest.raises(retirement.RetirementRefused, match="unsupported.*tier"):
        retirement.inspect_linux_definition("self", Tasks, "unsupported", home=tmp_path)
    assert list(tmp_path.iterdir()) == []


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


@pytest.mark.parametrize("index", range(6))
def test_all_historical_fleet_bodies(tmp_path: Path, index: int) -> None:
    body = sorted(historical_linux_bodies(Tasks, home=tmp_path))[index]
    put_units(tmp_path, body)
    assert retirement.inspect_linux_definition("fleet", Tasks, "sweep", home=tmp_path)[2] == body


def test_direct_auto_still_requires_a_complete_owned_service(tmp_path: Path) -> None:
    body = next(
        body for body in historical_linux_bodies(Tasks, home=tmp_path)
        if body.endswith('"update" "--auto"\n')
    )
    service, _ = put_units(tmp_path, body + "ExecStartPost=/foreign\n")
    before = service.read_bytes()
    with pytest.raises(retirement.RetirementRefused, match="exact owned body"):
        retirement.inspect_linux_definition("fleet", Tasks, "sweep", home=tmp_path)
    assert service.read_bytes() == before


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


@pytest.mark.parametrize("stored_machine,allowed", [("box-1", True), (None, True), ("other-box", False)])
@pytest.mark.parametrize("environment", [True, False])
def test_linux_opt_out_allows_legacy_unscoped_but_rejects_other_machine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stored_machine: str | None,
    allowed: bool,
    environment: bool,
) -> None:
    monkeypatch.setattr(self_update_tasks, "sys", SimpleNamespace(platform="linux"))
    body = self_update_tasks.render_linux_service_unit("sweep", home=tmp_path, machine=stored_machine)
    if not environment:
        body = "".join(
            line for line in body.splitlines(keepends=True) if not line.startswith("Environment=")
        )
    directory = self_update_tasks._linux_unit_dir(tmp_path)
    directory.mkdir(parents=True)
    self_update_tasks._linux_service_unit_path("sweep", tmp_path).write_bytes(body.encode("utf-8"))
    self_update_tasks._linux_timer_unit_path("sweep", tmp_path).write_bytes(
        self_update_tasks.render_linux_timer_unit("sweep").encode("utf-8"),
    )
    if allowed:
        assert retirement.inspect_linux_definition(
            "self", self_update_tasks, "sweep", home=tmp_path, machine="box-1", allow_unscoped=True,
        ) == (True, directory, body)
    else:
        with pytest.raises(retirement.RetirementRefused, match="exact owned body"):
            retirement.inspect_linux_definition(
                "self", self_update_tasks, "sweep", home=tmp_path, machine="box-1",
                allow_unscoped=True,
            )
