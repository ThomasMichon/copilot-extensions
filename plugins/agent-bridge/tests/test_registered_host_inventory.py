"""Standalone Hosts are observations, never new controllers or native identities."""

from __future__ import annotations

import json
import importlib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast

import pytest

from agent_bridge.session_host import registered_inventory as inventory

pytestmark = pytest.mark.contract("agent_bridge.session_host.registered_inventory")


@pytest.fixture(params=("agent_bridge", "agent_remote_driver"), autouse=True)
def inventory_module(request: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(
        globals(), "inventory",
        importlib.import_module(request.param + ".session_host.registered_inventory"),
    )


@pytest.fixture
def host(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, inventory_module: None,
) -> Any:
    record = {
        "service": "agent-bridge-session-host",
        "state": "running", "birth": "native-birth", "artifact_count": "0",
        "purpose": "production", "process_identity_state": "matching",
        "pid": "123", "runtime_root": str(tmp_path), "instance_id": "original-instance",
    }
    state = {
        "state": "running", "host_pid": 123, "host_instance_id": "original-instance",
        "host_process_start_time": "original-birth", "cwd": str(tmp_path),
        "session_id": None, "control_nonce": "must-not-export", "port": 1234,
    }
    path = tmp_path / "host-original.json"
    path.write_text(json.dumps(state), encoding="utf-8")
    calls = []

    def inspect(root: Path | None, **kwargs: Any) -> list[dict[str, str]]:
        calls.append({"service": kwargs.get("service")})
        assert kwargs.get("cache") is not None
        selected = kwargs.get("service")
        keep = kwargs.get("keep")
        assert callable(keep)
        selected_record = selected is None or record["service"] == selected
        return [record] if selected_record and keep(record) else []

    monkeypatch.setattr(inventory, "observe_instances", inspect)
    monkeypatch.setattr(inventory, "process_start_time", lambda pid: "original-birth")
    return record, state, path, calls


def test_unbound_host_has_original_instance_handle_without_native_identity_or_secrets(host: Any) -> None:
    _, _, _, calls = host
    targets, source = inventory.registered_hosts()
    assert source["availability"] == "available"
    assert len(targets) == 1
    assert targets[0]["handle"] == "host-instance:original-instance"
    registration = targets[0]["registration"]
    assert registration["session_id"] is None
    assert registration["controller"] == "original_owner"
    assert "must-not-export" not in json.dumps(targets)
    assert calls == [{"service": None}]


def test_injected_observer_keeps_its_original_call_contract(host: Any) -> None:
    if inventory.__name__.startswith("agent_bridge."):
        pytest.skip("Observer injection belongs to Core, not the compatibility wrapper")
    record, _, _, _ = host

    def observer(root: Path | None, *, service: str | None) -> list[dict[str, str]]:
        assert service is None
        return [record]

    targets, source = cast(Any, inventory).registered_hosts(observer=observer)
    assert source["availability"] == "available"
    assert targets[0]["handle"] == "host-instance:original-instance"


def test_observer_type_error_does_not_repeat_the_observation(host: Any) -> None:
    if inventory.__name__.startswith("agent_bridge."):
        pytest.skip("Observer injection belongs to Core, not the compatibility wrapper")
    calls = []

    def observer(root: Path | None, **kwargs: Any) -> list[dict[str, str]]:
        calls.append(root)
        raise TypeError("observer failure")

    targets, source = cast(Any, inventory).registered_hosts(observer=observer)
    assert targets == []
    assert source["availability"] == "unavailable"
    assert len(calls) == 1


@pytest.mark.parametrize("service", ["agent-driver-headed-backend", "receiver-owned-launch"])
@pytest.mark.parametrize("has_locator", [False, True])
def test_host_locator_retains_original_process_registration(
    host: Any, service: str, has_locator: bool,
) -> None:
    record, state, path, calls = host
    record["service"] = service
    runtime = path.parent / "original-provider"
    runtime.mkdir()
    record["runtime_root"] = str(runtime)
    state["session_id"] = "actual-native"
    if has_locator:
        record["observation_session_host_state_path"] = str(path)
    path.write_text(json.dumps(state), encoding="utf-8")

    targets, source = inventory.registered_hosts()
    if not has_locator and service == "agent-driver-headed-backend":
        assert source["availability"] == "unavailable"
        assert targets[0]["handle"] == "host-instance:original-instance"
    else:
        assert source["availability"] == "available"
        assert len(targets) == int(has_locator)
    if has_locator:
        assert targets[0]["handle"] == "actual-native"
        assert targets[0]["registration"]["instance_id"] == "original-instance"
    assert record["service"] == service
    assert calls == [{"service": None}]


@pytest.mark.parametrize("identity", ["dead", "reused", "unknown"])
def test_dead_reused_or_unknown_process_cannot_be_a_live_host(host: Any, identity: str) -> None:
    record, _, _, _ = host
    record["process_identity_state"] = identity
    targets, source = inventory.registered_hosts()
    assert targets == []
    assert source["availability"] == ("unavailable" if identity == "unknown" else "available")


@pytest.mark.parametrize("birth", ["original-birth", "reused-birth", None])
def test_legacy_host_requires_matching_native_birth(host: Any, birth: str | None) -> None:
    _, state, path, _ = host
    state.pop("host_instance_id")
    state["host_process_start_time"] = birth
    state["session_id"] = "actual-native"
    path.write_text(json.dumps(state), encoding="utf-8")
    targets, source = inventory.registered_hosts()
    if birth == "original-birth":
        assert targets[0]["handle"] == "actual-native"
        assert source["availability"] == "available"
    else:
        assert targets[0]["registration"]["session_id"] is None
        assert source["availability"] == "unavailable"


def test_disposable_or_corrupt_state_never_becomes_a_production_host(host: Any) -> None:
    record, _, path, _ = host
    record["purpose"] = "unattended-test"
    assert inventory.registered_hosts()[0] == []
    record["purpose"] = "production"
    path.write_text("{", encoding="utf-8")
    targets, source = inventory.registered_hosts()
    assert targets[0]["registration"]["session_id"] is None
    assert source["availability"] == "unavailable"


def test_instance_bound_state_without_optional_birth_retains_observed_birth(host: Any) -> None:
    _, state, path, _ = host
    state.pop("host_process_start_time")
    path.write_text(json.dumps(state), encoding="utf-8")
    targets, source = inventory.registered_hosts()
    assert source["availability"] == "available"
    assert targets[0]["registration"]["host_process_start_time"] == "original-birth"


def test_direct_state_locator_outside_runtime_root_uses_attributed_file_without_cleanup_claim(
    host: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_procutil import _daemon_instance_store as store
    from agent_procutil._daemon_instance_records import ProcessIdentity
    from agent_procutil.daemon_instances import DaemonInstanceReceipt
    from agent_procutil.daemon_observation import publish_file_observation

    record, state, old_path, _ = host
    runtime = tmp_path / "source-code"
    runtime.mkdir()
    private = tmp_path / "private-state"
    private.mkdir()
    state["session_id"] = "actual-native"
    state_path = private / "caller-selected.data"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    old_path.unlink()
    record["runtime_root"] = str(runtime)

    @contextmanager
    def locked(receipt: Any, **kwargs: Any) -> Iterator[Path]:
        yield tmp_path / "fixture.instance"

    def write(path: Path, value: dict[str, str]) -> None:
        record.clear()
        record.update(value)

    monkeypatch.setattr(store, "_locked", locked)
    monkeypatch.setattr(store, "_read", lambda path: dict(record))
    monkeypatch.setattr(store, "_write", write)
    monkeypatch.setattr(
        ProcessIdentity, "current", classmethod(lambda cls: ProcessIdentity(123, "native-birth")),
    )
    publish_file_observation(
        DaemonInstanceReceipt("a" * 32, tmp_path / "registry"), "session_host_state", state_path,
    )
    assert record["runtime_root"] == str(runtime) and record["artifact_count"] == "0"
    assert record["observation_session_host_state_path"] == str(state_path.resolve())
    targets, source = inventory.registered_hosts()
    assert source["availability"] == "available"
    assert targets[0]["handle"] == "actual-native"


def test_running_host_without_metadata_remains_unbound_and_finished_process_is_not_listed(host: Any) -> None:
    record, _, path, _ = host
    path.unlink()
    targets, source = inventory.registered_hosts()
    assert targets[0]["handle"] == "host-instance:original-instance"
    assert targets[0]["registration"]["session_id"] is None
    assert source["availability"] == "unavailable"
    record["state"] = "finished"
    assert inventory.registered_hosts()[0] == []


def test_wrong_state_instance_cannot_be_adopted_through_matching_process_birth(host: Any) -> None:
    _, state, path, _ = host
    state["host_instance_id"] = "other-incarnation"
    state["session_id"] = "wrong-native"
    path.write_text(json.dumps(state), encoding="utf-8")
    targets, source = inventory.registered_hosts()
    assert targets[0]["registration"]["session_id"] is None
    assert targets[0]["handle"] == "host-instance:original-instance"
    assert source["availability"] == "unavailable"


@pytest.mark.parametrize("damage", ["none", "nonce", "port", "instance"])
def test_core_private_endpoint_requires_same_live_identity_and_valid_capability(host: Any, damage: str) -> None:
    if not hasattr(inventory, "registered_host_endpoints"):
        pytest.skip("Private endpoint selection belongs to Core, not the compatibility wrapper")
    _, state, path, _ = host
    state.update(session_id="actual-native", nonce="private-capability-" + "x" * 32)
    if damage == "nonce":
        state["nonce"] = "\u00e9" * 32
    elif damage == "port":
        state["port"] = True
    elif damage == "instance":
        state["host_instance_id"] = "another-owner"
    path.write_text(json.dumps(state), encoding="utf-8")
    endpoints, source = inventory.registered_host_endpoints()
    if damage == "none":
        assert len(endpoints) == 1
        assert (endpoints[0].session_id, endpoints[0].port) == ("actual-native", 1234)
        assert state["nonce"] not in repr(endpoints)
        assert source["availability"] == "available"
    else:
        assert endpoints == [] and source["availability"] == "unavailable"


@pytest.mark.parametrize("host_state", ["control_unavailable", "native_starting"])
def test_headed_live_states_report_available_and_preserve_identity(
    host: Any, host_state: str,
) -> None:
    record, state, path, _ = host
    record["service"] = "agent-driver-headed-backend"
    record["observation_session_host_state_path"] = str(path)
    state.update(state=host_state, session_id="headed-native", mode="headed")
    path.write_text(json.dumps(state), encoding="utf-8")

    targets, source = inventory.registered_hosts()
    assert source == {"availability": "available", "reason": None}
    assert len(targets) == 1
    assert targets[0]["handle"] == "headed-native"
    assert targets[0]["registration"]["cwd"] == str(path.parent)
    if hasattr(inventory, "registered_host_endpoints"):
        endpoints, endpoint_source = inventory.registered_host_endpoints()
        assert endpoints == []
        assert endpoint_source == {"availability": "available", "reason": None}


@pytest.mark.parametrize("matching_ticks", [True, False])
def test_v2_session_host_observes_v2_registration_hint(
    host: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, matching_ticks: bool,
) -> None:
    record, _, path, _ = host
    path.unlink()
    record["source_member"] = "agent_remote_driver/session_host/launch_v2_host.py"
    hint_dir = tmp_path / "v2" / "v2-session"
    hint_dir.mkdir(parents=True)
    hint = hint_dir / ("a" * 32 + ".json")
    hint.write_text(json.dumps({
        "contract": "copilot-driver.host-registration",
        "version": 2,
        "session_id": "v2-session",
        "launch_id": "a" * 32,
        "port": 4321,
        "host_pid": 123,
        "host_start_ticks": 987654,
        "host_sid": 123,
        "boot_id": "fixture-boot",
    }), encoding="utf-8")
    monkeypatch.setattr(inventory, "process_start_time", lambda _pid: "987654" if matching_ticks else "111111")
    import agent_remote_driver.session_host.registered_inventory as core_inv

    monkeypatch.setattr(core_inv, "_v2_registration_files", lambda: [hint])
    targets, source = inventory.registered_hosts()
    if matching_ticks:
        assert source == {"availability": "available", "reason": None}
        assert len(targets) == 1
        assert targets[0]["handle"] == "v2-session"
        assert targets[0]["registration"]["session_id"] == "v2-session"
    else:
        assert source["availability"] == "unavailable"
        assert targets[0]["registration"]["session_id"] is None


def test_v2_hint_cache_avoids_rereading_unchanged_hints_across_repeated_reads(
    host: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import agent_remote_driver.session_host.registered_inventory as core_inv

    record, _, path, _ = host
    path.unlink()
    record["source_member"] = "agent_remote_driver/session_host/launch_v2_host.py"
    v2_root = tmp_path / "v2-cache-root"
    hint_dir = v2_root / "v2-session"
    hint_dir.mkdir(parents=True)
    hint = hint_dir / ("b" * 32 + ".json")
    hint.write_text(json.dumps({
        "contract": "copilot-driver.host-registration",
        "version": 2,
        "session_id": "v2-session",
        "launch_id": "b" * 32,
        "port": 4321,
        "host_pid": 123,
        "host_start_ticks": 987654,
        "host_sid": 123,
        "boot_id": "fixture-boot",
    }), encoding="utf-8")
    core_inv._V2_HINTS.clear()
    monkeypatch.setattr(inventory, "process_start_time", lambda _pid: "987654")
    monkeypatch.setattr(core_inv, "_v2_registration_files", lambda: core_inv._V2_HINTS.list_files(v2_root))

    open_calls = 0
    real_open = Path.open

    def counting_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        nonlocal open_calls
        if self == hint:
            open_calls += 1
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", counting_open)
    for _ in range(3):
        targets, source = inventory.registered_hosts()
        assert source == {"availability": "available", "reason": None}
        assert [t["handle"] for t in targets] == ["v2-session"]
    assert open_calls == 1


def test_obsolete_or_malformed_v2_hints_do_not_poison_valid_live_host_observation(
    host: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import agent_remote_driver.session_host.registered_inventory as core_inv

    record, _, path, _ = host
    path.unlink()
    record["source_member"] = "agent_remote_driver/session_host/launch_v2_host.py"
    v2_root = tmp_path / "v2-mixed"
    bad_dir = v2_root / "stale-session"
    good_dir = v2_root / "live-session"
    bad_dir.mkdir(parents=True)
    good_dir.mkdir(parents=True)
    (bad_dir / ("0" * 32 + ".json")).write_text("{corrupt", encoding="utf-8")
    (bad_dir / ("1" * 32 + ".json")).write_text(json.dumps({
        "contract": "copilot-driver.host-registration",
        "version": 2,
        "session_id": "obsolete-session",
        "launch_id": "1" * 32,
        "port": 4320,
        "host_pid": 123,
        "host_start_ticks": 111111,
    }), encoding="utf-8")
    (good_dir / ("2" * 32 + ".json")).write_text(json.dumps({
        "contract": "copilot-driver.host-registration",
        "version": 2,
        "session_id": "live-v2-session",
        "launch_id": "2" * 32,
        "port": 4321,
        "host_pid": 123,
        "host_start_ticks": 987654,
    }), encoding="utf-8")
    core_inv._V2_HINTS.clear()
    monkeypatch.setattr(inventory, "process_start_time", lambda _pid: "987654")
    monkeypatch.setattr(core_inv, "_v2_registration_files", lambda: core_inv._V2_HINTS.list_files(v2_root))

    targets, source = inventory.registered_hosts()
    assert source == {"availability": "available", "reason": None}
    assert len(targets) == 1
    assert targets[0]["handle"] == "live-v2-session"


def test_v2_stale_earlier_boot_hint_first_is_rejected_for_current_boot_host(
    host: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import agent_remote_driver.session_host.registered_inventory as core_inv

    record, _, path, _ = host
    path.unlink()
    record["source_member"] = "agent_remote_driver/session_host/launch_v2_host.py"
    record["birth"] = "linux:current-boot:4026531836:987654"
    stale_hint = tmp_path / "00-stale.json"
    current_hint = tmp_path / "99-current.json"
    stale_hint.write_text(json.dumps({
        "contract": "copilot-driver.host-registration",
        "version": 2,
        "session_id": "stale-old-boot",
        "launch_id": "a" * 32,
        "port": 4320,
        "host_pid": 123,
        "host_start_ticks": 987654,
        "boot_id": "previous-boot",
    }), encoding="utf-8")
    current_hint.write_text(json.dumps({
        "contract": "copilot-driver.host-registration",
        "version": 2,
        "session_id": "current-boot-session",
        "launch_id": "b" * 32,
        "port": 4321,
        "host_pid": 123,
        "host_start_ticks": 987654,
        "boot_id": "current-boot",
    }), encoding="utf-8")
    core_inv._V2_HINTS.clear()
    monkeypatch.setattr(inventory, "process_start_time", lambda _pid: "987654")
    monkeypatch.setattr(core_inv, "_v2_registration_files", lambda: [stale_hint, current_hint])

    targets, source = inventory.registered_hosts()
    assert source == {"availability": "available", "reason": None}
    assert [t["handle"] for t in targets] == ["current-boot-session"]

    # Locator path also rejects a stale-boot v2 hint.
    record["observation_session_host_state_path"] = str(stale_hint)
    targets_loc, source_loc = inventory.registered_hosts()
    assert source_loc["availability"] == "unavailable"
    assert targets_loc[0]["registration"]["session_id"] is None


@pytest.mark.parametrize(
    "state,identity,availability,reason",
    [
        ("bound", "dead", "available", None),
        ("bound", "reused", "available", None),
        ("bound", "matching", "unavailable", "host_metadata_unconfirmed"),
        ("bound", "unknown", "unavailable", "host_metadata_unconfirmed"),
        ("reserved", "unknown", "unavailable", "host_metadata_unconfirmed"),
        ("reserved", "dead", "unavailable", "host_metadata_unconfirmed"),
    ],
)
def test_non_running_host_record_ignores_dead_or_reused_bound_process_and_fails_closed_otherwise(
    host: Any,
    state: str,
    identity: str,
    availability: str,
    reason: str | None,
) -> None:
    record, _, _, _ = host
    record["state"] = state
    record["process_identity_state"] = identity
    targets, source = inventory.registered_hosts()
    assert targets == []
    assert source == {"availability": availability, "reason": reason}


def test_v2_warm_reads_skip_historical_directory_scans_beyond_cache_capacity(
    host: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import agent_remote_driver.session_host.registered_inventory as core_inv

    record, _, path, _ = host
    path.unlink()
    record["source_member"] = "agent_remote_driver/session_host/launch_v2_host.py"
    v2_root = tmp_path / "v2-many"
    # Create more historical session dirs than cache capacity to verify no thrashing.
    for index in range(10):
        old_dir = v2_root / f"historical-{index:02d}"
        old_dir.mkdir(parents=True)
        (old_dir / (f"{index:032x}.json")).write_text("{}", encoding="utf-8")
    live_dir = v2_root / "live-host"
    live_dir.mkdir(parents=True)
    (live_dir / ("f" * 32 + ".json")).write_text(json.dumps({
        "contract": "copilot-driver.host-registration",
        "version": 2,
        "session_id": "live-indexed-v2",
        "launch_id": "f" * 32,
        "port": 4321,
        "host_pid": 123,
        "host_start_ticks": 987654,
        "boot_id": "fixture-boot",
    }), encoding="utf-8")

    small_cache = core_inv._V2HintCache(max_entries=4)
    monkeypatch.setattr(core_inv, "_V2_HINTS", small_cache)
    monkeypatch.setattr(inventory, "process_start_time", lambda _pid: "987654")
    scan_calls = 0

    def counting_files() -> list[Path]:
        nonlocal scan_calls
        scan_calls += 1
        return small_cache.list_files(v2_root)

    monkeypatch.setattr(core_inv, "_v2_registration_files", counting_files)

    # First cold read scans once and indexes the live PID.
    targets, source = inventory.registered_hosts()
    assert source == {"availability": "available", "reason": None}
    assert [t["handle"] for t in targets] == ["live-indexed-v2"]
    assert scan_calls == 1

    # Warm repeated reads hit the live-PID index directly with ZERO directory scans.
    for _ in range(5):
        targets, source = inventory.registered_hosts()
        assert source == {"availability": "available", "reason": None}
        assert [t["handle"] for t in targets] == ["live-indexed-v2"]
    assert scan_calls == 1


@pytest.mark.parametrize("headed_first", [True, False])
def test_dual_headed_backend_and_session_host_records_for_same_pid_do_not_clobber(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, inventory_module: None, headed_first: bool,
) -> None:
    """A Windows headed process admitting both headed-backend and session-host produces one attributed target."""
    state_path = tmp_path / "host-headed.json"
    state_path.write_text(json.dumps({
        "state": "running",
        "host_pid": 456,
        "host_instance_id": "session-host-inst",
        "host_process_start_time": "birth-456",
        "cwd": str(tmp_path),
        "session_id": "sid-headed-456",
        "port": 43210,
        "nonce": "a" * 32,
    }), encoding="utf-8")
    headed_record = {
        "service": "agent-driver-headed-backend",
        "state": "running", "birth": "native-birth", "artifact_count": "0",
        "purpose": "production", "process_identity_state": "matching",
        "pid": "456", "runtime_root": str(tmp_path), "instance_id": "headed-backend-inst",
    }
    session_record = {
        "service": "agent-bridge-session-host",
        "state": "running", "birth": "native-birth", "artifact_count": "1",
        "purpose": "production", "process_identity_state": "matching",
        "pid": "456", "runtime_root": str(tmp_path), "instance_id": "session-host-inst",
        "observation_session_host_state_path": str(state_path),
    }
    records = [headed_record, session_record] if headed_first else [session_record, headed_record]

    monkeypatch.setattr(inventory, "observe_instances", lambda _r, **_kw: list(records))
    monkeypatch.setattr(inventory, "process_start_time", lambda _pid: "birth-456")

    targets, source = inventory.registered_hosts()
    assert source == {"availability": "available", "reason": None}
    assert len(targets) == 1
    assert targets[0]["handle"] == "sid-headed-456"
    assert targets[0]["registration"]["session_id"] == "sid-headed-456"
    assert targets[0]["registration"]["instance_id"] == "session-host-inst"
    assert targets[0]["registration"]["cwd"] == str(tmp_path)
