"""Windows recognition uses complete synthetic snapshots and inert production renderers."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_machines import fleet_update_tasks, self_update_tasks
from agent_machines import scheduler_retirement as retirement
from agent_machines import windows_scheduler_identity as win_identity
from agent_machines.fleet_update_state import TIER_SPECS as FLEET_TIERS
from agent_machines.legacy_fleet_definitions import historical_windows_arguments
from agent_machines.self_update_state import TIER_SPECS as SELF_TIERS


HOME = Path("C:/Users/Example User")


@pytest.fixture(autouse=True)
def windows_renderers(monkeypatch: pytest.MonkeyPatch) -> None:
    platform = SimpleNamespace(platform="win32")
    monkeypatch.setattr(self_update_tasks, "sys", platform)
    monkeypatch.setattr(fleet_update_tasks, "sys", platform)


def payload(
    kind: str, tier: str, *, machine: str | None = None, home: Path = HOME,
) -> dict[str, Any]:
    tasks = self_update_tasks if kind == "self" else fleet_update_tasks
    spec = (SELF_TIERS if kind == "self" else FLEET_TIERS)[tier]
    arguments = (
        self_update_tasks.task_action_arguments(tier, home=home, machine=machine)
        if kind == "self"
        else fleet_update_tasks.task_action_arguments(tier, home=home)
    )
    return {
        "present": True, "enabled": True, "state": "Ready",
        "task_name": spec.task_name, "task_path": "\\", "action_count": 1, "trigger_count": 1,
        "run_level": "Limited", "logon_type": "Interactive",
        "description": tasks.task_description(tier), "execute": "conhost.exe",
        "arguments": arguments, "working_directory": tasks.task_working_directory(home),
        "trigger_kind": spec.schedule_kind, "trigger_value": spec.schedule_value,
        "user_id": r"EXAMPLE\User",
        "repetition_seconds": 315360000 if spec.schedule_kind == "hourly" else 0,
        "start_boundary": (
            "2026-01-02T00:05:00" if spec.schedule_kind == "hourly"
            else f"2026-01-02T0{3 if kind == 'self' else 4}:00:00"
        ),
        "execution_limit_seconds": 0,
        "disallow_start_if_on_batteries": False,
        "stop_if_going_on_batteries": False,
        "start_when_available": True,
        "end_boundary": "",
        "random_delay_seconds": 0,
    }


def owned(
    kind: str, tier: str, evidence: dict[str, Any], *,
    machine: str | None = None, home: Path = HOME,
) -> bool:
    tasks = self_update_tasks if kind == "self" else fleet_update_tasks
    spec = (SELF_TIERS if kind == "self" else FLEET_TIERS)[tier]
    snapshot = retirement.windows_task_snapshot(SimpleNamespace, spec.task_name, evidence)
    return retirement.windows_definition_owned(
        kind, tasks, snapshot, tier, home=home, machine=machine, expected_user=r"EXAMPLE\User",
    )


def admit(
    kind: str, tier: str, evidence: dict[str, Any], home: Path, *,
    machine: str | None = None, expected_user: str | None = r"EXAMPLE\User",
) -> None:
    tasks = self_update_tasks if kind == "self" else fleet_update_tasks
    snapshot = retirement.windows_task_snapshot(
        SimpleNamespace, tasks.TIER_SPECS[tier].task_name, evidence,
    )
    retirement.require_windows_retirement(
        kind, snapshot, tier, home=home, machine=machine, expected_user=expected_user,
    )


@pytest.mark.parametrize(("kind", "tier"), [("self", "sweep"), ("self", "watchdog"), ("fleet", "sweep")])
@pytest.mark.parametrize(("state", "enabled"), [("Ready", True), ("Disabled", False)])
def test_retirement_admits_known_inactive_definitions_without_creating_state(
    tmp_path: Path, kind: str, tier: str, state: str, enabled: bool,
) -> None:
    evidence = payload(kind, tier, home=tmp_path)
    evidence.update(state=state, enabled=enabled)
    admit(kind, tier, evidence, tmp_path)
    assert not (tmp_path / ".agent-machines").exists()


@pytest.mark.parametrize(("kind", "tier"), [("self", "unknown"), ("fleet", "watchdog")])
@pytest.mark.parametrize("present", [False, True])
def test_unsupported_windows_tiers_do_not_match_or_admit(
    tmp_path: Path, kind: str, tier: str, present: bool,
) -> None:
    tasks = self_update_tasks if kind == "self" else fleet_update_tasks
    snapshot = SimpleNamespace(present=present)
    with pytest.raises(retirement.RetirementRefused, match="tier"):
        retirement.require_windows_retirement(kind, snapshot, tier, home=tmp_path)
    assert not retirement.windows_definition_owned(kind, tasks, snapshot, tier, home=tmp_path)
    assert not (tmp_path / ".agent-machines").exists()


def test_absent_retirement_needs_no_guessed_definition_or_identity(tmp_path: Path) -> None:
    admit("self", "sweep", {
        "present": False, "task_name": SELF_TIERS["sweep"].task_name, "task_path": "\\",
    }, tmp_path, expected_user=None)
    assert not (tmp_path / ".agent-machines").exists()


@pytest.mark.parametrize("present", [False, True])
@pytest.mark.parametrize("kind", ["self", "fleet"])
def test_live_record_blocks_retirement_even_if_task_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, present: bool, kind: str,
) -> None:
    from agent_machines import fleet_update_state, self_update_state

    state = fleet_update_state if kind == "fleet" else self_update_state
    lock = state.lock_path("sweep", tmp_path)
    lock.parent.mkdir(parents=True)
    contents = b'{"pid": 42}'
    lock.write_bytes(contents)
    monkeypatch.setattr(retirement, "_recorded_pid_alive", lambda pid: True)
    evidence = payload(kind, "sweep", home=tmp_path)
    evidence["present"] = present
    with pytest.raises(retirement.RetirementBusy, match="lock is active"):
        admit(kind, "sweep", evidence, tmp_path)
    assert lock.read_bytes() == contents


@pytest.mark.parametrize("present", [False, True])
def test_unknown_lock_state_is_not_retirement_admission(
    tmp_path: Path, present: bool,
) -> None:
    from agent_machines import self_update_state

    lock = self_update_state.lock_path("sweep", tmp_path)
    lock.parent.mkdir(parents=True)
    lock.write_bytes(b'{"pid": true}')
    evidence = payload("self", "sweep", home=tmp_path)
    evidence["present"] = present
    with pytest.raises(retirement.RetirementRefused, match="lock owner cannot be verified"):
        admit("self", "sweep", evidence, tmp_path)
    assert lock.read_bytes() == b'{"pid": true}'


@pytest.mark.parametrize("state", ["Running", "Queued"])
def test_known_inflight_task_is_busy(tmp_path: Path, state: str) -> None:
    evidence = payload("self", "sweep", home=tmp_path)
    evidence["state"] = state
    with pytest.raises(retirement.RetirementBusy, match=state):
        admit("self", "sweep", evidence, tmp_path)


@pytest.mark.parametrize(("field", "value"), [
    ("state", "Unknown"), ("state", None), ("enabled", None), ("enabled", 0),
])
def test_unknown_activity_or_enablement_refuses_retirement(
    tmp_path: Path, field: str, value: Any,
) -> None:
    evidence = payload("self", "sweep", home=tmp_path)
    evidence[field] = value
    with pytest.raises(retirement.RetirementRefused, match="inactivity"):
        admit("self", "sweep", evidence, tmp_path)


@pytest.mark.parametrize("expected_user", [None, r"EXAMPLE\AnotherUser"])
def test_retirement_forwards_independently_trusted_principal(
    tmp_path: Path, expected_user: str | None,
) -> None:
    evidence = payload("self", "sweep", home=tmp_path)
    with pytest.raises(retirement.RetirementRefused, match="exact owned"):
        admit("self", "sweep", evidence, tmp_path, expected_user=expected_user)


def test_retirement_forwards_explicit_case_sensitive_machine_selector(tmp_path: Path) -> None:
    evidence = payload("self", "sweep", home=tmp_path, machine="Example-A")
    admit("self", "sweep", evidence, tmp_path, machine="Example-A")
    with pytest.raises(retirement.RetirementRefused, match="exact owned"):
        admit("self", "sweep", evidence, tmp_path, machine="example-a")


@pytest.mark.parametrize(("field", "value"), [
    ("arguments", "--headless foreign-command"), ("random_delay_seconds", 10),
])
def test_retirement_retains_full_definition_checks(
    tmp_path: Path, field: str, value: Any,
) -> None:
    evidence = payload("self", "sweep", home=tmp_path)
    evidence[field] = value
    with pytest.raises(retirement.RetirementRefused, match="exact owned"):
        admit("self", "sweep", evidence, tmp_path)


@pytest.mark.parametrize("presence", [None, 0, "false"])
def test_direct_retirement_cannot_coerce_unknown_presence(
    tmp_path: Path, presence: Any,
) -> None:
    with pytest.raises(retirement.RetirementRefused, match="presence"):
        retirement.require_windows_retirement(
            "self", SimpleNamespace(present=presence), "sweep", home=tmp_path,
        )


def test_direct_retirement_refuses_incomplete_definition(tmp_path: Path) -> None:
    with pytest.raises(retirement.RetirementRefused, match="incomplete"):
        retirement.require_windows_retirement(
            "self", SimpleNamespace(
                present=True, task_name=SELF_TIERS["sweep"].task_name, task_path="\\",
            ),
            "sweep", home=tmp_path,
        )


@pytest.mark.parametrize("present", [False, True])
def test_unavailable_snapshot_cannot_admit_retirement(tmp_path: Path, present: bool) -> None:
    snapshot = SimpleNamespace(present=present, unavailable=True)
    with pytest.raises(retirement.RetirementRefused, match="availability"):
        retirement.require_windows_retirement(
            "self", snapshot, "sweep", home=tmp_path,
        )


@pytest.mark.parametrize("present", [False, True])
@pytest.mark.parametrize("unavailable", [True, None, 0, "false", False])
def test_query_adapter_cannot_discard_unavailable_evidence(
    tmp_path: Path, present: bool, unavailable: Any,
) -> None:
    evidence = payload("self", "sweep", home=tmp_path)
    evidence.update(present=present, unavailable=unavailable)
    if unavailable is False:
        admit("self", "sweep", evidence, tmp_path)
    else:
        with pytest.raises(retirement.RetirementRefused, match="availability"):
            admit("self", "sweep", evidence, tmp_path)


@pytest.mark.parametrize(("field", "value"), [
    ("action_count", True), ("action_count", 1.0),
    ("trigger_count", True), ("trigger_count", 1.0),
    ("trigger_value", True), ("trigger_value", 1.0),
    ("repetition_seconds", False), ("repetition_seconds", 0.0),
    ("execution_limit_seconds", False), ("execution_limit_seconds", 0.0),
    ("random_delay_seconds", False), ("random_delay_seconds", 0.0),
])
def test_direct_numeric_evidence_cannot_bypass_adapter_validation(
    tmp_path: Path, field: str, value: Any,
) -> None:
    snapshot = retirement.windows_task_snapshot(
        SimpleNamespace, SELF_TIERS["sweep"].task_name, payload("self", "sweep", home=tmp_path),
    )
    setattr(snapshot, field, value)
    with pytest.raises(retirement.RetirementRefused, match="exact owned"):
        retirement.require_windows_retirement(
            "self", snapshot, "sweep", home=tmp_path,
            expected_user=r"EXAMPLE\User",
        )
    assert not retirement.windows_definition_owned(
        "self", self_update_tasks, snapshot, "sweep", home=tmp_path, expected_user=r"EXAMPLE\User",
    )


@pytest.mark.parametrize("present", [False, True])
def test_retirement_kind_selects_the_matching_windows_task_provider(
    tmp_path: Path, present: bool,
) -> None:
    snapshot = retirement.windows_task_snapshot(
        SimpleNamespace, SELF_TIERS["sweep"].task_name,
        {**payload("self", "sweep", home=tmp_path), "present": present},
    )
    with pytest.raises(retirement.RetirementRefused, match="exact owned|addressed"):
        retirement.require_windows_retirement(
            "fleet", snapshot, "sweep", home=tmp_path, expected_user=r"EXAMPLE\User",
        )
    assert not retirement.windows_definition_owned(
        "fleet", fleet_update_tasks, snapshot, "sweep", home=tmp_path, expected_user=r"EXAMPLE\User",
    )


@pytest.mark.parametrize("queried_name", [None, "foreign-task", SELF_TIERS["watchdog"].task_name])
def test_absent_retirement_still_requires_the_addressed_tier_name(
    tmp_path: Path, queried_name: str | None,
) -> None:
    snapshot = SimpleNamespace(present=False, task_name=queried_name, task_path="\\")
    with pytest.raises(retirement.RetirementRefused, match="addressed"):
        retirement.require_windows_retirement("self", snapshot, "sweep", home=tmp_path)


@pytest.mark.parametrize("queried_path", [None, "", "\\Other\\"])
def test_absent_retirement_requires_the_addressed_root_task_scope(
    tmp_path: Path, queried_path: str | None,
) -> None:
    snapshot = retirement.windows_task_snapshot(
        SimpleNamespace, SELF_TIERS["sweep"].task_name,
        {"present": False, "task_name": SELF_TIERS["sweep"].task_name, "task_path": queried_path},
    )
    with pytest.raises(retirement.RetirementRefused, match="addressed.*path"):
        retirement.require_windows_retirement("self", snapshot, "sweep", home=tmp_path)
    assert not retirement.windows_definition_owned(
        "self", self_update_tasks, snapshot, "sweep", home=tmp_path,
    )


def test_windows_retirement_rechecks_lock_after_definition_inspection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_machines import self_update_state

    owned = retirement.windows_definition_owned
    lock = self_update_state.lock_path("sweep", tmp_path)
    monkeypatch.setattr(retirement, "_recorded_pid_alive", lambda pid: True)

    def checked(*args: Any, **kwargs: Any) -> bool:
        result = owned(*args, **kwargs)
        lock.parent.mkdir(parents=True)
        lock.write_bytes(b'{"pid": 42}')
        return result

    monkeypatch.setattr(retirement, "windows_definition_owned", checked)
    with pytest.raises(retirement.RetirementBusy, match="lock is active"):
        admit("self", "sweep", payload("self", "sweep", home=tmp_path), tmp_path)


def test_absent_windows_task_still_rechecks_a_new_lock_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_machines import self_update_state

    check = retirement._require_idle_tier_lock
    lock = self_update_state.lock_path("sweep", tmp_path)
    first = True
    monkeypatch.setattr(retirement, "_recorded_pid_alive", lambda pid: True)

    def checked(kind: str, tier: str, home: Path | None) -> None:
        nonlocal first
        check(kind, tier, home)
        if first:
            first = False
            lock.parent.mkdir(parents=True)
            lock.write_bytes(b'{"pid": 42}')

    monkeypatch.setattr(retirement, "_require_idle_tier_lock", checked)
    with pytest.raises(retirement.RetirementBusy, match="lock is active"):
        admit("self", "sweep", {
            "present": False, "task_name": SELF_TIERS["sweep"].task_name, "task_path": "\\",
        }, tmp_path, expected_user=None)
    assert lock.read_bytes() == b'{"pid": 42}'


@pytest.mark.parametrize(("kind", "tier"), [("self", "sweep"), ("self", "watchdog"), ("fleet", "sweep")])
def test_current_complete_definition(kind: str, tier: str) -> None:
    evidence = payload(kind, tier)
    assert owned(kind, tier, evidence)
    evidence["execute"] = "CONHOST.EXE"
    evidence["arguments"] = evidence["arguments"].replace("Users", "USERS")
    evidence["working_directory"] = evidence["working_directory"].upper().replace("/", "\\")
    assert owned(kind, tier, evidence)


@pytest.mark.parametrize("index", [0, 1, 2])
def test_supported_historical_fleet_definitions(index: int) -> None:
    evidence = payload("fleet", "sweep")
    evidence["arguments"] = historical_windows_arguments(fleet_update_tasks, home=HOME)[index]
    assert owned("fleet", "sweep", evidence)
    with pytest.raises(retirement.RetirementRefused, match="task name"):
        owned("self", "sweep", evidence)


def test_direct_auto_ownership_survives_a_changed_renderer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evidence = payload("fleet", "sweep")
    evidence["arguments"] = (
        r'--headless cmd.exe /c "C:\Users\Example User\.local\bin\worktree-manager.cmd" update --auto'
    )
    monkeypatch.setattr(
        fleet_update_tasks, "task_action_arguments",
        lambda tier, *, home: (
            r'--headless cmd.exe /c "C:\Users\Example User\.local\bin\agent-machines.cmd" '
            "fleet-update run --tier sweep"
        ),
    )
    assert owned("fleet", "sweep", evidence)
    evidence["user_id"] = r"EXAMPLE\AnotherUser"
    assert not owned("fleet", "sweep", evidence)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("task_path", "\\Other\\"), ("action_count", 2), ("trigger_count", 0),
        ("run_level", "Highest"), ("logon_type", "Password"),
        ("description", "foreign"), ("execute", r"C:\foreign\conhost.exe"),
        ("arguments", "--headless foreign-command"),
        ("working_directory", r"C:\other"), ("trigger_kind", "weekly"), ("trigger_value", 2),
    ],
)
@pytest.mark.parametrize("kind", ["self", "fleet"])
def test_foreign_full_definition_does_not_match(kind: str, field: str, value: Any) -> None:
    evidence = payload(kind, "sweep")
    evidence[field] = value
    assert not owned(kind, "sweep", evidence)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("action_count", True), ("trigger_count", "1"), ("trigger_value", True),
        ("description", 1), ("execute", []), ("arguments", None), ("task_path", None),
        ("working_directory", False),
    ],
)
def test_malformed_query_fields_are_not_coerced(field: str, value: Any) -> None:
    evidence = payload("self", "sweep")
    evidence[field] = value
    snapshot = retirement.windows_task_snapshot(SimpleNamespace, SELF_TIERS["sweep"].task_name, evidence)
    assert getattr(snapshot, field) is None
    assert not owned("self", "sweep", evidence)


@pytest.mark.parametrize("presence", [None, 0, 1, "false"])
def test_presence_requires_boolean_evidence(presence: Any) -> None:
    with pytest.raises(retirement.RetirementRefused, match="presence evidence"):
        owned("self", "sweep", {"present": presence})


def test_absent_task_and_incomplete_present_evidence() -> None:
    assert owned("self", "sweep", {
        "present": False, "task_name": SELF_TIERS["sweep"].task_name, "task_path": "\\",
    })
    assert not owned("self", "sweep", {"present": True, "task_name": SELF_TIERS["sweep"].task_name})


@pytest.mark.parametrize("present", [False, True])
@pytest.mark.parametrize("expected_name", ["foreign-task", FLEET_TIERS["sweep"].task_name])
def test_query_identity_must_match_the_addressed_tier(present: bool, expected_name: str) -> None:
    evidence = payload("self", "sweep")
    evidence["present"] = present
    with pytest.raises(retirement.RetirementRefused, match="task name"):
        retirement.windows_task_snapshot(SimpleNamespace, expected_name, evidence)


@pytest.mark.parametrize("present", [False, True])
@pytest.mark.parametrize("name", [
    "missing", None, "", 42, False, "foreign-task", SELF_TIERS["watchdog"].task_name,
])
def test_query_requires_raw_task_name_evidence(present: bool, name: Any) -> None:
    evidence = payload("self", "sweep")
    evidence.update(present=present, task_name=name)
    if name == "missing":
        del evidence["task_name"]
    with pytest.raises(retirement.RetirementRefused, match="task name"):
        retirement.windows_task_snapshot(SimpleNamespace, SELF_TIERS["sweep"].task_name, evidence)


@pytest.mark.parametrize("padding", ["leading", "trailing"])
def test_working_directory_does_not_ignore_surrounding_whitespace(padding: str) -> None:
    evidence = payload("self", "sweep")
    directory = evidence["working_directory"]
    evidence["working_directory"] = " " + directory if padding == "leading" else directory + " "
    assert not owned("self", "sweep", evidence)


@pytest.mark.parametrize(
    "field", ["action_count", "trigger_count", "run_level", "task_path", "user_id", "repetition_seconds"],
)
def test_missing_definition_evidence_does_not_match(field: str) -> None:
    evidence = payload("fleet", "sweep")
    del evidence[field]
    assert not owned("fleet", "sweep", evidence)


@pytest.mark.parametrize(
    "machine",
    ["Example-Node", "Node With Spaces", "Node\tOne", "n\u00f8de", 'Node"One',
     "Node\\One", "Node With Spaces\\", 'Node\\" With Spaces\\'],
)
def test_inferred_and_explicit_machine_preserve_renderer_quoting(machine: str) -> None:
    evidence = payload("self", "sweep", machine=machine)
    assert owned("self", "sweep", evidence)
    assert owned("self", "sweep", evidence, machine=machine)
    assert not owned("self", "sweep", evidence, machine="Other")


def test_explicit_machine_is_case_sensitive() -> None:
    evidence = payload("self", "sweep", machine="Example-Node")
    assert not owned("self", "sweep", evidence, machine="example-node")


def test_nonbreaking_space_in_home_keeps_machine_inference() -> None:
    home = Path("C:/Users/Example\u00a0User")
    evidence = payload("self", "sweep", home=home, machine="Example-Node")
    assert owned("self", "sweep", evidence, home=home)
    evidence["arguments"] = evidence["arguments"].replace("Users", "USERS")
    assert owned("self", "sweep", evidence, home=home, machine="Example-Node")


@pytest.mark.parametrize("kind", ["self", "fleet"])
@pytest.mark.parametrize("user_id", [r"EXAMPLE\User", r"example\user", r"OTHER\User", None, 1])
def test_principal_evidence_must_match_expected_identity(kind: str, user_id: Any) -> None:
    evidence = payload(kind, "sweep")
    evidence["user_id"] = user_id
    assert owned(kind, "sweep", evidence) is (
        isinstance(user_id, str) and user_id.casefold() == r"example\user"
    )


@pytest.mark.parametrize("seconds", [None, 300, "315360000", True, 315360000])
def test_watchdog_repetition_evidence_must_match_renderer(seconds: Any) -> None:
    evidence = payload("self", "watchdog")
    evidence["repetition_seconds"] = seconds
    assert owned("self", "watchdog", evidence) is (type(seconds) is int and seconds == 315360000)


@pytest.mark.parametrize("expected_user", [None, "", "S-1-5-21-1-2-3-1001"])
def test_expected_principal_is_supplied_independently(expected_user: str | None) -> None:
    evidence = payload("self", "sweep")
    evidence["user_id"] = "S-1-5-21-1-2-3-1001"
    snapshot = retirement.windows_task_snapshot(SimpleNamespace, SELF_TIERS["sweep"].task_name, evidence)
    assert retirement.windows_definition_owned(
        "self", self_update_tasks, snapshot, "sweep", home=HOME, expected_user=expected_user,
    ) is (expected_user == evidence["user_id"])


def test_daily_definition_does_not_accept_a_repetition_duration() -> None:
    evidence = payload("fleet", "sweep")
    evidence["repetition_seconds"] = 300
    assert not owned("fleet", "sweep", evidence)


@pytest.mark.parametrize(("kind", "tier"), [("self", "sweep"), ("fleet", "sweep"), ("self", "watchdog")])
@pytest.mark.parametrize(
    "boundary", ["changed", "different-date", "missing", "malformed", "offset", "fraction", "subsecond"],
)
def test_start_boundary_retains_rendered_local_time(kind: str, tier: str, boundary: str) -> None:
    evidence = payload(kind, tier)
    if boundary == "changed":
        evidence["start_boundary"] = "2026-01-02T12:00:00"
    elif boundary == "different-date":
        evidence["start_boundary"] = evidence["start_boundary"].replace("2026-01-02", "2030-07-08")
    elif boundary == "missing":
        evidence.pop("start_boundary")
    elif boundary == "offset":
        evidence["start_boundary"] += "Z"
    elif boundary in {"fraction", "subsecond"}:
        evidence["start_boundary"] += ".0000000" if boundary == "fraction" else ".0000001"
    else:
        evidence["start_boundary"] = evidence["start_boundary"].replace("01-02", "99-99")
    assert owned(kind, tier, evidence) is (boundary in {"different-date", "fraction"})


@pytest.mark.parametrize("kind", ["self", "fleet"])
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("execution_limit_seconds", 60), ("disallow_start_if_on_batteries", True),
        ("stop_if_going_on_batteries", True), ("start_when_available", False),
        ("execution_limit_seconds", None), ("disallow_start_if_on_batteries", None),
        ("stop_if_going_on_batteries", None), ("start_when_available", None),
    ],
)
def test_renderer_execution_settings_are_required(kind: str, field: str, value: Any) -> None:
    evidence = payload(kind, "sweep")
    if value is None:
        evidence.pop(field)
    else:
        evidence[field] = value
    assert not owned(kind, "sweep", evidence)


@pytest.mark.parametrize(("kind", "tier"), [("self", "sweep"), ("fleet", "sweep"), ("self", "watchdog")])
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("end_boundary", None), ("end_boundary", "2020-01-02T03:00:00"),
        ("end_boundary", "invalid"), ("random_delay_seconds", None),
        ("random_delay_seconds", 1), ("random_delay_seconds", 60), ("random_delay_seconds", False),
    ],
)
def test_trigger_expiry_and_random_delay_must_be_observed_defaults(
    kind: str, tier: str, field: str, value: Any,
) -> None:
    evidence = payload(kind, tier)
    if value is None:
        evidence.pop(field)
    else:
        evidence[field] = value
    assert not owned(kind, tier, evidence)


@pytest.mark.parametrize(
    "change",
    ["self-update", "run", "--tier", "sweep", "--machine"],
)
def test_command_arguments_are_case_sensitive(change: str) -> None:
    evidence = payload("self", "sweep", machine="Example-Node")
    evidence["arguments"] = evidence["arguments"].replace(change, change.upper())
    assert not owned("self", "sweep", evidence)


@pytest.mark.parametrize("change", ["update", "--automatic-trigger", "legacy-agent-machines"])
def test_historical_marker_and_command_are_case_sensitive(change: str) -> None:
    evidence = payload("fleet", "sweep")
    arguments = historical_windows_arguments(fleet_update_tasks, home=HOME)[1]
    evidence["arguments"] = arguments.replace(change, change.upper())
    assert not owned("fleet", "sweep", evidence)


@pytest.mark.parametrize(
    "suffix",
    [" --extra", " && foreign-command", ' --machine "unterminated', " --machine Other"],
)
def test_extra_action_tokens_do_not_match(suffix: str) -> None:
    evidence = payload("self", "sweep", machine="Example-Node")
    evidence["arguments"] += suffix
    assert not owned("self", "sweep", evidence)


@pytest.mark.parametrize("state", ["Running", "Queued", "Disabled", "Unknown"])
def test_definition_match_is_not_an_inactivity_proof(state: str) -> None:
    evidence = payload("self", "sweep")
    evidence.update(state=state, enabled=False)
    assert owned("self", "sweep", evidence)


def test_selector_like_home_is_not_a_machine_argument() -> None:
    home = Path("C:/Users/Example --machine Home")
    evidence = payload("self", "sweep")
    evidence["arguments"] = self_update_tasks.task_action_arguments("sweep", home=home)
    evidence["working_directory"] = self_update_tasks.task_working_directory(home)
    snapshot = retirement.windows_task_snapshot(
        SimpleNamespace, SELF_TIERS["sweep"].task_name, evidence,
    )
    assert retirement.windows_definition_owned(
        "self", self_update_tasks, snapshot, "sweep", home=home, expected_user=r"EXAMPLE\User",
    )


@pytest.mark.parametrize("kind", ["self", "fleet"])
@pytest.mark.parametrize(
    ("user_id", "observed_computer", "expected"),
    [
        ("User", "EXAMPLE", True),
        ("user", "example", True),
        ("USER", "EXAMPLE", True),
        ("User", "WORKSTATION", False),
        ("User", None, False),
        ("AnotherUser", "EXAMPLE", False),
        (" User ", "EXAMPLE", False),
        ("user@example.com", "EXAMPLE", False),
        ("S-1-5-21-1-2-3-1001", "EXAMPLE", False),
        ("S-1-5-18", "EXAMPLE", False),
        (r"OTHER\User", "EXAMPLE", False),
    ],
)
def test_unqualified_local_principal_matches_verified_local_authority_only(
    kind: str, user_id: str, observed_computer: str | None, expected: bool,
) -> None:
    evidence = payload(kind, "sweep")
    evidence["user_id"] = user_id
    if observed_computer is not None:
        evidence["observed_computer"] = observed_computer
    assert owned(kind, "sweep", evidence) is expected


def test_unqualified_local_account_starting_with_s_hyphen_is_accepted_and_domain_collision_rejected() -> None:
    evidence = payload("self", "sweep")
    evidence["user_id"] = "s-build"
    evidence["observed_computer"] = "WORKSTATION"
    snapshot = retirement.windows_task_snapshot(
        SimpleNamespace, SELF_TIERS["sweep"].task_name, evidence,
    )
    assert retirement.windows_definition_owned(
        "self", self_update_tasks, snapshot, "sweep",
        home=HOME, expected_user=r"WORKSTATION\s-build",
    ) is True
    assert retirement.windows_definition_owned(
        "self", self_update_tasks, snapshot, "sweep",
        home=HOME, expected_user=r"CORP\s-build",
    ) is False


@pytest.mark.parametrize("kind", ["self", "fleet"])
@pytest.mark.parametrize(
    ("user_id", "expected_user", "observed_user", "observed_user_sid", "principal_sid", "expected"),
    [
        # Domain and Entra ID accounts whose CIM Principal.UserId reads back bare, verified by SID.
        ("alice", r"CORP\alice", r"CORP\alice", "S-1-12-1-100-200-300-400", "S-1-12-1-100-200-300-400", True),
        ("ALICE", r"CORP\alice", r"corp\alice", "s-1-5-21-10-20-30-1001", "S-1-5-21-10-20-30-1001", True),
        ("user", r"AzureAD\user", r"AzureAD\user", "S-1-12-1-1-2-3-4", "S-1-12-1-1-2-3-4", True),
        # Local/domain same-name collision is rejected when SIDs differ.
        ("s-build", r"CORP\s-build", r"CORP\s-build", "S-1-5-21-999-2-3-1001", "S-1-5-21-111-2-3-1001", False),
        # Mismatched account name rejected even if SIDs match.
        ("other", r"CORP\alice", r"CORP\alice", "S-1-12-1-100-200-300-400", "S-1-12-1-100-200-300-400", False),
        # Qualified foreign authority, UPN, and whitespace-padded forms remain rejected.
        (r"OTHER\alice", r"CORP\alice", r"CORP\alice", "S-1-12-1-100-200-300-400", "S-1-12-1-100-200-300-400", False),
        ("alice@example.com", r"CORP\alice", r"CORP\alice", "S-1-12-1-100-200-300-400", "S-1-12-1-100-200-300-400", False),
        (" alice ", r"CORP\alice", r"CORP\alice", "S-1-12-1-100-200-300-400", "S-1-12-1-100-200-300-400", False),
        # Contradictory SID rejects even an exact username match.
        (r"CORP\alice", r"CORP\alice", r"CORP\alice", "S-1-5-21-1-2-3-1001", "S-1-5-21-1-2-3-1002", False),
        # Missing observed SID fails closed when principal SID is present.
        ("alice", r"CORP\alice", r"CORP\alice", None, "S-1-12-1-100-200-300-400", False),
        # Unqualified domain account without SID evidence remains rejected.
        ("alice", r"CORP\alice", r"CORP\alice", "S-1-12-1-100-200-300-400", None, False),
        # CIM returning the matching SID directly is accepted only when observed_user binds to expected_user.
        ("S-1-12-1-100-200-300-400", r"CORP\alice", r"CORP\alice", "S-1-12-1-100-200-300-400", "S-1-12-1-100-200-300-400", True),
        ("S-1-12-1-100-200-300-999", r"CORP\alice", r"CORP\alice", "S-1-12-1-100-200-300-400", "S-1-12-1-100-200-300-400", False),
        # Independently supplied expected_user must never be bypassed by an unrelated observed_user/SID.
        ("alice", r"OTHER\alice", r"CORP\alice", "S-1-12-1-100-200-300-400", "S-1-12-1-100-200-300-400", False),
        ("alice", r"CORP\alice", None, "S-1-12-1-100-200-300-400", "S-1-12-1-100-200-300-400", False),
        ("S-1-12-1-100-200-300-400", r"CORP\bob", r"CORP\alice", "S-1-12-1-100-200-300-400", "S-1-12-1-100-200-300-400", False),
        ("S-1-12-1-100-200-300-400", "S-1-5-21-999-999-999-1001", r"CORP\alice", "S-1-12-1-100-200-300-400", "S-1-12-1-100-200-300-400", False),
    ],
)
def test_domain_and_sid_verified_principal_matching(
    kind: str,
    user_id: str,
    expected_user: str,
    observed_user: str | None,
    observed_user_sid: str | None,
    principal_sid: str | None,
    expected: bool,
) -> None:
    tasks = self_update_tasks if kind == "self" else fleet_update_tasks
    spec = (SELF_TIERS if kind == "self" else FLEET_TIERS)["sweep"]
    evidence = payload(kind, "sweep")
    evidence["user_id"] = user_id
    evidence["observed_computer"] = "WORKSTATION"
    if observed_user is not None:
        evidence["observed_user"] = observed_user
    if observed_user_sid is not None:
        evidence["observed_user_sid"] = observed_user_sid
    if principal_sid is not None:
        evidence["principal_sid"] = principal_sid
    snapshot = retirement.windows_task_snapshot(SimpleNamespace, spec.task_name, evidence)
    assert retirement.windows_definition_owned(
        kind, tasks, snapshot, "sweep", home=HOME, expected_user=expected_user,
    ) is expected


@pytest.mark.parametrize(("kind", "tier"), [("self", "sweep"), ("fleet", "sweep"), ("self", "watchdog")])
@pytest.mark.parametrize(
    ("boundary", "local_offset_hours", "expected"),
    [
        # UTC-8 host: 03:00/04:00/00:05 local stored as UTC (+00:00), local (-08:00), or other offset.
        ("local-as-utc", -8, True),
        ("local-as-local", -8, True),
        ("local-as-plus-0530", -8, True),
        ("local-as-fraction-minus-0700", -8, True),
        # UTC+05:30 host: 03:00/04:00/00:05 local stored as UTC (+00:00).
        ("local-as-utc", 5.5, True),
        # Wrong local wall-clock instant (03:00+00:00 on a UTC-8 host fires at 19:00 local).
        ("wrong-local-hour-utc", -8, False),
        # Rejected formats: Z suffix, out-of-range offsets, invalid minutes, nonzero subseconds.
        ("z-suffix", -8, False),
        ("plus-1430", -8, False),
        ("minus-1500", -8, False),
        ("plus-0860", -8, False),
        ("nonzero-subsecond", -8, False),
    ],
)
def test_start_boundary_accepts_windows_local_numeric_offset_only(
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    tier: str,
    boundary: str,
    local_offset_hours: float,
    expected: bool,
) -> None:
    local_tz = timezone(timedelta(hours=local_offset_hours))
    monkeypatch.setattr(win_identity, "_to_local_datetime", lambda dt: dt.astimezone(local_tz))
    evidence = payload(kind, tier)
    hour, minute = (0, 5) if tier == "watchdog" else (3 if kind == "self" else 4, 0)
    local_dt = datetime(2026, 1, 2, hour, minute, 0, tzinfo=local_tz)
    if boundary == "local-as-utc":
        evidence["start_boundary"] = local_dt.astimezone(timezone.utc).isoformat()
    elif boundary == "local-as-local":
        evidence["start_boundary"] = local_dt.isoformat()
    elif boundary == "local-as-plus-0530":
        evidence["start_boundary"] = local_dt.astimezone(timezone(timedelta(hours=5, minutes=30))).isoformat()
    elif boundary == "local-as-fraction-minus-0700":
        rendered = local_dt.astimezone(timezone(timedelta(hours=-7))).isoformat()
        evidence["start_boundary"] = rendered[:-6] + ".0000000" + rendered[-6:]
    elif boundary == "wrong-local-hour-utc":
        evidence["start_boundary"] = f"2026-01-02T{hour:02d}:{minute:02d}:00+00:00"
    elif boundary == "z-suffix":
        evidence["start_boundary"] = local_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    elif boundary == "plus-1430":
        evidence["start_boundary"] = evidence["start_boundary"] + "+14:30"
    elif boundary == "minus-1500":
        evidence["start_boundary"] = evidence["start_boundary"] + "-15:00"
    elif boundary == "plus-0860":
        evidence["start_boundary"] = evidence["start_boundary"] + "+08:60"
    elif boundary == "nonzero-subsecond":
        rendered = local_dt.astimezone(timezone.utc).isoformat()
        evidence["start_boundary"] = rendered[:-6] + ".0000001" + rendered[-6:]
    assert owned(kind, tier, evidence) is expected


@pytest.mark.parametrize("policy_logon", ["interactive", "s4u"])
@pytest.mark.parametrize("task_logon", ["Interactive", "S4U"])
def test_self_update_task_definition_matches_unqualified_user_and_offset_across_logon_modes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, policy_logon: str, task_logon: str,
) -> None:
    from agent_machines.windows_task_policy import write_windows_task_policy

    monkeypatch.setattr(
        win_identity,
        "_to_local_datetime",
        lambda dt: dt.astimezone(timezone(timedelta(hours=-8))),
    )
    if policy_logon == "s4u":
        write_windows_task_policy("s4u", tmp_path / ".copilot-extensions" / "windows-task-policy.json")
    evidence = payload("self", "sweep", home=tmp_path, machine="example-node")
    evidence.update(
        user_id="User",
        observed_computer="EXAMPLE",
        logon_type=task_logon,
        start_boundary="2026-12-07T03:00:00-08:00",
    )
    snapshot = retirement.windows_task_snapshot(
        self_update_tasks.ScheduledTaskSnapshot,
        SELF_TIERS["sweep"].task_name,
        evidence,
    )
    snapshot.observed_user = r"EXAMPLE\User"
    assert retirement.windows_definition_owned(
        "self", self_update_tasks, snapshot, "sweep",
        home=tmp_path, machine="example-node", expected_user=snapshot.observed_user,
    ) is True
    expected_match = (task_logon.casefold() == policy_logon.casefold())
    assert self_update_tasks.task_definition_matches(
        snapshot, "sweep", home=tmp_path, machine="example-node",
    ) is expected_match
