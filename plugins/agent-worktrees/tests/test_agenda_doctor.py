"""Targeted doctor admission never falls through to broad repair."""

from typing import Any

from contextlib import nullcontext
from dataclasses import dataclass
import argparse
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from machine_transport import LocalExecutionContext

from agent_worktrees import agenda_doctor as doctor, doctor_cli_parser
from agent_worktrees import maintenance_cli
from agent_worktrees import orphaned_owner_repair
from agent_worktrees import (
    config as cfg, finalize_lock as fin, git_ops, launch_admission, output,
    reclaim, record_reporting, sessions, tracking, worktree_data_store as data,
)

pytestmark = [pytest.mark.portfolio_tier("T3"), pytest.mark.effect("filesystem")]


def _efforts_helper() -> Path:
    return (
        Path(__file__).resolve().parents[2] / "efforts" / "skills"
        / "driving-effort-agendas" / "scripts" / "agenda_doctor.py"
    )


def arguments(*values: Any, agenda: bool = True) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    doctor_cli_parser.add_parser(parser.add_subparsers(dest="command"))
    prefix = ["doctor", "--agenda", "selected", "--json"] if agenda else ["doctor", "--json"]
    return parser.parse_args([*prefix, *values])


@pytest.fixture
def owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    checkout = tmp_path / "checkout"
    source = checkout / ".effort-agenda"
    source.mkdir(parents=True)
    record = SimpleNamespace(creation_nonce="fixture-incarnation", worktree_path=str(checkout))
    config = SimpleNamespace(
        repo_name="fixture", default_repo=SimpleNamespace(
            anchor=str(tmp_path), worktree_root=str(tmp_path / "worktrees"),
        ),
    )
    monkeypatch.setattr(cfg, "load_config", lambda: config)
    monkeypatch.setattr(cfg, "tracking_dir", lambda _project=None: tmp_path / "records")
    monkeypatch.setattr(doctor, "_record", lambda *args: record)
    monkeypatch.setattr(doctor, "_helper", lambda *args: tmp_path / "agenda_doctor.py")
    monkeypatch.setattr(data, "read_worktree_data", lambda *args: None)
    monkeypatch.setattr(output, "_json_output", lambda value: print(json.dumps(value)))
    return source


@pytest.fixture
def canonical_worktree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    root = tmp_path.resolve()
    anchor = root / "anchor"
    checkout = root / "checkouts" / "selected"
    anchor.mkdir()
    git_ops.git("init", cwd=anchor)
    git_ops.git("-c", "user.name=Example", "-c", "user.email=example@example.invalid",
                "commit", "--allow-empty", "-m", "fixture", cwd=anchor, no_hooks=True)
    git_ops.git("worktree", "add", "-b", "worktree/selected", str(checkout), cwd=anchor)
    platform = cfg.detect_platform()
    config = cfg.Config(
        srcroot=str(root), machine="sample-host", platform=platform, repo_name="sample",
        repos={"sample": cfg.RepoConfig(anchor=str(anchor), worktree_root=str(checkout.parent))},
    )
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(cfg, "_home", lambda: root)
    monkeypatch.setattr(cfg, "_ACTIVE_PROJECT", "other-project")
    monkeypatch.setattr(cfg, "load_config", lambda: config)
    monkeypatch.setattr(cfg.socket, "gethostname", lambda: "sample-host")
    monkeypatch.setattr(output, "_json_output", lambda value: print(json.dumps(value)))

    ledger = cfg.tracking_dir(config.repo_name) / "selected.yaml"
    ledger.parent.mkdir(parents=True)
    (ledger.parent.parent / "config.yaml").write_text(yaml.safe_dump({
        "repos": {config.repo_name: {"anchor": str(anchor)}},
    }), encoding="utf-8")
    record = tracking.parse_record_data({
        "repo": config.repo_name,
        "worktree_id": "selected",
        "creation_nonce": "sample-incarnation",
        "worktree_path": str(checkout),
        "branch": "worktree/selected",
        "status": "active",
        "sessions": [{"session_id": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"}],
    }, path=ledger)
    tracking.save_record(record, ledger)
    assert "platform" not in yaml.safe_load(ledger.read_text(encoding="utf-8"))
    monkeypatch.setattr(sessions, "mux_status_many", lambda _ids, *, strict: {})

    def stopped(*, worktree_id: str, worktree_path: str, session_ids: list[str],
                strict: bool) -> list[dict[str, Any]]:
        assert strict and worktree_id == record.worktree_id
        assert worktree_path == str(checkout) and session_ids
        return []

    monkeypatch.setattr(reclaim, "resolve_bound_copilots", stopped)
    return ledger, checkout


def test_report_admits_current_writer_without_mutation(
    canonical_worktree: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ledger, checkout = canonical_worktree
    source = checkout / ".effort-agenda"
    source.mkdir()
    before = source.stat().st_mtime_ns
    ledger_before = ledger.read_bytes()
    monkeypatch.setattr(doctor, "_helper", lambda _root: _efforts_helper())
    monkeypatch.setattr(launch_admission, "guard", lambda *args: pytest.fail("report locked"))

    assert doctor.targeted_doctor(arguments()) == 0, capsys.readouterr().out
    result = json.loads(capsys.readouterr().out)
    assert result["agenda"]["state"] == "legacy-local"
    assert result["placement"] is None
    assert not (ledger.parent / "selected").exists()
    assert not (ledger.parent.parent / "worktree-state").exists()
    assert not list(source.iterdir()) and source.stat().st_mtime_ns == before
    assert ledger.read_bytes() == ledger_before


def test_report_admits_legacy_local_hostname_when_alias_differs(
    canonical_worktree: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ledger, checkout = canonical_worktree
    (checkout / ".effort-agenda").mkdir()
    mapping = yaml.safe_load(ledger.read_text(encoding="utf-8"))
    mapping["machine"] = "sample-host"
    mapping["platform"] = cfg.detect_platform()
    ledger.write_text(yaml.safe_dump(mapping), encoding="utf-8")
    aliased = LocalExecutionContext(
        hostname="sample-host",
        machine="sample-alias",
        environment=cfg.detect_platform(),
        execution_machine="sample-alias",
    )
    monkeypatch.setattr(record_reporting, "current_context", lambda _project: aliased)
    monkeypatch.setattr(doctor, "_helper", lambda _root: _efforts_helper())
    assert doctor.targeted_doctor(arguments()) == 0
    assert json.loads(capsys.readouterr().out)["agenda"]["state"] == "legacy-local"


@pytest.mark.parametrize("changed", [False, True])
def test_fix_rechecks_canonical_incarnation_under_admission_lock(
    canonical_worktree: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], changed: bool,
) -> None:
    ledger, checkout = canonical_worktree
    calls: list[str] = []

    def invoke(_script: Path, values: list[str]) -> dict[str, Any]:
        calls.append(values[0])
        if values == ["info"]:
            if changed:
                mapping = yaml.safe_load(ledger.read_text(encoding="utf-8"))
                mapping["creation_nonce"] = "replacement-incarnation"
                ledger.write_text(yaml.safe_dump(mapping), encoding="utf-8")
            return {"capabilities": ["agenda-placement-doctor-v1"]}
        return {"state": "external-correct"}

    monkeypatch.setattr(doctor, "_helper", lambda _root: _efforts_helper())
    monkeypatch.setattr(doctor, "_invoke", invoke)
    assert doctor.targeted_doctor(arguments(
        "--fix", "--agenda-export-home", str(checkout.parent / "export"),
        "--agenda-lane", "main", "--agenda-store-id", "a" * 32,
        "--agenda-expected-revision", "3", "--agenda-operation-id", "fixture-move",
    )) == int(changed)
    result = json.loads(capsys.readouterr().out)
    if changed:
        assert "identity changed" in result["error"] and calls == ["info"]
    else:
        assert result["agenda"]["state"] == "external-correct" and calls == ["info", "repair"]


@pytest.mark.parametrize(("changes", "error"), [
    ({"platform": "foreign-platform"}, "different execution platform"),
    ({"machine": "foreign-machine"}, "different execution machine"),
    ({"worktree_path": "foreign-checkout"}, "exact local canonical"),
    ({"worktree_path": "foreign-checkout", "checkout_managed": False}, "exact local canonical"),
    ({"owner_ref": "foreign-machine/foreign-project/parent"}, "no proven local creator"),
    ({"owner_ref": "parent"}, "requires an exact qualified worktree reference"),
    ({"repo": "foreign-project"}, "canonical repository does not match"),
    ({"worktree_id": "other"}, "canonical worktree ID does not match"),
    (None, "exact local canonical"),
])
def test_refuses_missing_or_foreign_canonical_record_before_helper(
    canonical_worktree: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], changes: dict[str, Any] | None, error: str,
) -> None:
    ledger, checkout = canonical_worktree
    if changes is None:
        ledger.unlink()
    else:
        mapping = yaml.safe_load(ledger.read_text(encoding="utf-8"))
        mapping.update(changes)
        if "worktree_path" in changes:
            mapping["worktree_path"] = str(checkout.parent.parent / changes["worktree_path"])
            Path(mapping["worktree_path"]).mkdir()
        ledger.write_text(yaml.safe_dump(mapping), encoding="utf-8")
    monkeypatch.setattr(doctor, "_helper", lambda _root: pytest.fail("unproven record reached helper"))
    assert doctor.targeted_doctor(arguments()) == 1
    assert error in json.loads(capsys.readouterr().out)["error"]


def test_symlinked_ledger_refuses_before_helper(
    canonical_worktree: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ledger, _ = canonical_worktree
    target = ledger.with_suffix(".original")
    ledger.rename(target)
    try:
        ledger.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"File symlinks are unavailable: {exc}")
    monkeypatch.setattr(doctor, "_helper", lambda _root: pytest.fail("aliased ledger reached helper"))
    assert doctor.targeted_doctor(arguments()) == 1
    assert "filesystem alias" in json.loads(capsys.readouterr().out)["error"]


@pytest.mark.parametrize("defect", ["invalid", "unavailable", "foreign"])
def test_refuses_unproven_reporting_context_before_helper(
    canonical_worktree: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], defect: str,
) -> None:
    def context(_project: str) -> LocalExecutionContext:
        if defect == "invalid":
            raise yaml.YAMLError("invalid machine registry")
        if defect == "unavailable":
            return record_reporting.UnavailableReportingContext(
                hostname="sample-host",
                machine="sample-host",
                environment=cfg.detect_platform(),
                execution_machine="sample-host",
            )
        return LocalExecutionContext(
            hostname="foreign-host",
            machine="foreign-host",
            environment=cfg.detect_platform(),
            execution_machine="foreign-host",
        )

    monkeypatch.setattr(record_reporting, "current_context", context)
    monkeypatch.setattr(doctor, "_helper", lambda _root: pytest.fail("unproven identity reached helper"))
    assert doctor.targeted_doctor(arguments()) == 1
    assert "reporting context" in json.loads(capsys.readouterr().out)["error"]


def test_report_negotiates_actual_owner_without_mutation(owner: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    calls = []
    def invoke(script: Any, values: Any) -> Any:
        calls.append(values)
        if values == ["info"]:
            return {"capabilities": ["agenda-placement-doctor-v1"]}
        return {"state": "legacy-local", "store_id": "a" * 32, "revision": 3}
    monkeypatch.setattr(doctor, "_invoke", invoke)
    monkeypatch.setattr(launch_admission, "guard", lambda *args: pytest.fail("report locked"))
    assert doctor.targeted_doctor(arguments()) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["agenda"]["state"] == "legacy-local"
    assert [value[0] for value in calls] == ["info", "inspect"]
    assert owner.is_dir() and not list(owner.iterdir())


@pytest.mark.parametrize("status", [0, 1])
@pytest.mark.parametrize("scope", ["agenda", "orphaned-owner"])
def test_targeted_scope_status_never_falls_through_to_broad_maintenance(
    owner: Path, monkeypatch: pytest.MonkeyPatch, status: int, scope: str,
) -> None:
    monkeypatch.setattr(doctor, "targeted_doctor", lambda args: status)
    monkeypatch.setattr(orphaned_owner_repair, "targeted_doctor", lambda args: status)
    monkeypatch.setattr(cfg, "project_name", lambda: pytest.fail("targeted scope fell through"))
    selected = (
        arguments() if scope == "agenda"
        else arguments("--repair-orphaned-owner", "child", agenda=False)
    )
    assert maintenance_cli.cmd_doctor(selected) == status


@pytest.mark.parametrize("state", ["external-correct", "external-missing", "external-corrupt"])
def test_report_inspects_exact_published_external_store(owner: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], state: str) -> None:
    @dataclass
    class Placement:
        state_home: str
        store_id: str

    @dataclass
    class Inventory:
        placements: tuple[Placement, ...]

    home = str(owner.parent.parent / "external")
    monkeypatch.setattr(data, "read_worktree_data", lambda *args: Inventory((
        Placement(home, "a" * 32),
    )))
    calls = []

    def invoke(script: Any, values: Any) -> Any:
        calls.append(values)
        if values == ["info"]:
            return {"capabilities": ["agenda-placement-doctor-v1"]}
        return {"state": state if values[0] == "inspect-external" else "absent"}

    monkeypatch.setattr(doctor, "_invoke", invoke)
    assert doctor.targeted_doctor(arguments()) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["agenda"]["state"] == state
    assert result["external"] == [{"state": state}]
    assert calls[-1] == [
        "inspect-external", "--source-home", home, "--worktree", "selected",
        "--store-id", "a" * 32,
    ]


@pytest.mark.parametrize("option", [
    "--repair-record", "--repair-creation", "--recovery-report", "--repair-orphaned-owner",
])
def test_mixed_scopes_refuse_before_selecting_domain(owner: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], option: str) -> None:
    monkeypatch.setattr(doctor, "_helper", lambda *args: pytest.fail("mixed scope selected owner"))
    assert doctor.targeted_doctor(arguments(option, "other")) == 1
    assert "another repair scope" in json.loads(capsys.readouterr().out)["error"]


def test_busy_or_unknown_writer_refuses_before_domain_calls(owner: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def busy(*args: Any) -> Any:
        raise ValueError("fixture liveness unknown")
    monkeypatch.setattr(doctor, "_record", busy)
    monkeypatch.setattr(doctor, "_helper", lambda *args: pytest.fail("busy writer selected owner"))
    assert doctor.targeted_doctor(arguments("--fix")) == 1
    assert "liveness unknown" in json.loads(capsys.readouterr().out)["error"]


def test_fix_requires_exact_recovery_selection_and_holds_admission(owner: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    calls: list[list[str]] = []
    admitted: list[str] = []
    def invoke(script: Any, values: Any) -> Any:
        calls.append(values)
        if values == ["info"]:
            return {"capabilities": ["agenda-placement-doctor-v1"]}
        assert admitted == ["lifecycle", "launch"]
        return {"state": "external-correct", "source_retired": True}
    monkeypatch.setattr(doctor, "_invoke", invoke)
    def lifecycle(*args: Any, **kwargs: Any) -> Any:
        admitted.append("lifecycle")
        return nullcontext()

    def launch(*args: Any) -> Any:
        admitted.append("launch")
        return nullcontext()

    monkeypatch.setattr(fin, "FinalizeLock", lifecycle)
    monkeypatch.setattr(launch_admission, "guard", launch)
    assert doctor.targeted_doctor(arguments("--fix")) == 1
    assert "requires export home" in json.loads(capsys.readouterr().out)["error"]
    assert admitted == []
    assert doctor.targeted_doctor(arguments(
        "--fix", "--agenda-export-home", str(owner.parent.parent / "export"),
        "--agenda-lane", "main", "--agenda-store-id", "a" * 32,
        "--agenda-expected-revision", "3", "--agenda-operation-id", "fixture-move",
    )) == 0
    assert json.loads(capsys.readouterr().out)["agenda"]["source_retired"]
    assert calls[-1][0] == "repair"


def test_real_selected_helper_can_negotiate_over_isolated_python() -> None:
    assert doctor._invoke(_efforts_helper(), ["info"])["capabilities"] == ["agenda-placement-doctor-v1"]


@pytest.mark.parametrize("active,probes_ok,mux_ok", [
    (True, True, True), (False, False, True), (False, True, False),
])
def test_record_admission_requires_strict_cold_local_evidence(
    canonical_worktree: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], active: bool, probes_ok: bool, mux_ok: bool,
) -> None:
    def observe(selected: tracking.WorktreeRecord, *, strict: bool) -> sessions.LiveVerdict:
        assert selected.yaml_path == canonical_worktree[0] and strict
        return sessions.LiveVerdict(active=active, probes_ok=probes_ok, mux_probe_ok=mux_ok)

    monkeypatch.setattr(sessions, "verify_worktree_active", observe)
    monkeypatch.setattr(doctor, "_helper", lambda _root: pytest.fail("busy record reached helper"))
    assert doctor.targeted_doctor(arguments()) == 1
    assert "confirmed stopped" in json.loads(capsys.readouterr().out)["error"]
