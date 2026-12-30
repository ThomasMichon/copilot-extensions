"""The existing daemon samples owner-confirmed evidence, never attachment count."""

from __future__ import annotations

import importlib
from dataclasses import asdict, replace
import json
from pathlib import Path
import subprocess
import sys
from types import ModuleType
from typing import Any

import pytest
from agent_procutil import no_window_kwargs

from worktree_manager.mux_attached_clients import AttachedClientObserver
from worktree_manager.mux_mapping_registry import MuxMappingRegistry
from worktree_manager.restart_observer import HostEpoch, RestartObserver


NATIVE_ID = "00000000-0000-4000-8000-000000000001"


@pytest.fixture
def observer_module() -> ModuleType:
    return importlib.import_module("worktree_manager.restart_observer")


@pytest.fixture
def mapping(tmp_path: Path) -> MuxMappingRegistry:
    registry = MuxMappingRegistry(tmp_path / "mux-mapping.json")
    registry.register({
        "project": "example", "worktree_id": "worktree-one",
        "worktree_path": "/path/to/worktree-one", "mux_bin": "tmux",
        "mux_session": "wt-worktree-one", "session_incarnation": "mux:1:100",
        "mapping_revision": 1, "live": True, "attached_clients": 0,
    })
    return registry


def owner_result() -> dict[str, Any]:
    return {
        "schema": "native-hosting-evidence", "version": 1,
        "confirmed": True, "native_session_id": NATIVE_ID,
        "native_incarnation": "native:original", "owner_revision": 1,
        "binding_proof": "inuse-hold-v1",
        "session_incarnation": "mux:1:100",
        "worktree_id": "worktree-one", "worktree_path": "/path/to/worktree-one",
        "mux_session": "wt-worktree-one",
        "platform": "linux", "liveness": "live", "automatic_eligible": False,
    }


def source_bound_owner(
    *, ended_at: str | None = None, end_reason: str | None = None, **changes: Any,
) -> dict[str, Any]:
    return {
        **owner_result(),
        "activation_ordinal": 1, "source_identity": "native:original",
        "lifecycle_qualified": True, "lifecycle_capability": "source-bound-v1",
        "lifecycle": {
            "schema": "native-activation-evidence", "version": 1,
            "native_session_id": NATIVE_ID, "owner_revision": 1,
            "activations": [{
                "ordinal": 1, "source_identity": "native:original",
                "source_ambiguous": False, "ended_at": ended_at,
                "end_reason": end_reason, "end_source": "hook" if ended_at else None,
            }],
        },
        **changes,
    }


def _current(mapping: MuxMappingRegistry) -> dict[str, Any]:
    entry = mapping.get("example", "worktree-one")
    assert entry is not None
    return entry


def build_observer(module: ModuleType, tmp_path: Path, **kwargs: Any) -> Any:
    return module.RestartObserver(
        tmp_path, epoch=module.HostEpoch("linux", "environment-one", "boot-one"),
        **kwargs,
    )


def test_detached_live_session_is_checkpointed(
    tmp_path: Path, observer_module: ModuleType, mapping: MuxMappingRegistry,
) -> None:
    observer = build_observer(
        observer_module, tmp_path, owner_probe=lambda *_: owner_result(),
    )
    observer.observe(mapping, now=10.0)
    row = observer.journal.snapshot()[0]
    assert row["last_positive"]["native_session_id"] == NATIVE_ID
    assert row["last_positive"]["session_incarnation"] == "mux:1:100"
    assert row["automatic_eligible"] is False


def test_checkpoint_preserves_qualified_worktree_incarnation_and_head_revision(
    tmp_path: Path, observer_module: ModuleType, mapping: MuxMappingRegistry,
) -> None:
    owner = source_bound_owner(
        recovery_binding_capability="worktree-head-v1",
        worktree_incarnation="0123456789abcdef", head_revision=17,
    )
    observer = build_observer(observer_module, tmp_path, owner_probe=lambda *_: owner)
    observer.observe(mapping, now=10.0)
    evidence = observer.journal.snapshot()[0]["last_positive"]
    assert evidence["worktree_incarnation"] == "0123456789abcdef"
    assert evidence["head_revision"] == 17


def test_new_owner_binding_metadata_cannot_clear_cancelled_shutdown(
    tmp_path: Path, observer_module: ModuleType, mapping: MuxMappingRegistry,
) -> None:
    owner = source_bound_owner()
    observer = build_observer(observer_module, tmp_path, owner_probe=lambda *_: owner)
    observer.observe(mapping, now=10.0)
    observer.journal.shutdown_pending(
        "linux", "environment-one", "boot-one", notification_id="cancelled-one",
    )
    observer.journal.shutdown_cancelled(
        "linux", "environment-one", "boot-one", notification_id="cancelled-one",
    )
    owner.update(
        recovery_binding_capability="worktree-head-v1",
        worktree_incarnation="0123456789abcdef", head_revision=17,
    )
    observer.observe(mapping, now=73.0)
    row = observer.journal.snapshot()[0]
    assert row["last_positive"]["head_revision"] == 17
    assert row["detail"] == "shutdown-cancelled"


def test_failed_owner_probe_preserves_last_positive(
    tmp_path: Path, observer_module: ModuleType, mapping: MuxMappingRegistry,
) -> None:
    result = owner_result()
    observer = build_observer(observer_module, tmp_path, owner_probe=lambda *_: result)
    observer.observe(mapping, now=10.0)
    original = observer.journal.snapshot()[0]
    result.update(confirmed=False, liveness="unknown")
    observer.observe(mapping, now=280.0)
    assert observer.journal.snapshot()[0] == original
    assert observer.last_result["reason"] == "owner-unconfirmed"


def test_default_windows_observation_skips_unqualified_owner_probe(
    tmp_path: Path, observer_module: ModuleType, mapping: MuxMappingRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected_probe(*args: object, **kwargs: object) -> None:
        pytest.fail("Windows hosting proof is not qualified by the default owner")

    monkeypatch.setattr(observer_module.engine_client, "run_json", unexpected_probe)
    observer = RestartObserver(tmp_path, epoch=HostEpoch("windows", "env", "boot"))
    observer.observe(mapping, now=10.0)
    observer.observe(mapping, now=73.0)

    assert observer.last_result == {"applied": False, "reason": "native-hosting-unqualified"}
    assert observer.journal.snapshot() == []
    assert observer.startup_result == {"candidates": [], "automatic_eligible": False}


def test_default_linux_observation_still_queries_the_exact_owner(
    tmp_path: Path, observer_module: ModuleType, mapping: MuxMappingRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, list[str]]] = []

    def probe(project: str, args: list[str], **kwargs: object) -> dict[str, Any]:
        calls.append((project, args))
        return owner_result()

    monkeypatch.setattr(observer_module.engine_client, "run_json", probe)
    observer = build_observer(observer_module, tmp_path)
    observer.observe(mapping, now=10.0)

    assert calls == [("example", [
        "session-role", "--hosting-evidence", "--worktree-id", "worktree-one", "--json",
    ])]
    assert observer.journal.snapshot()[0]["last_positive"]["native_session_id"] == NATIVE_ID


def test_replacement_during_owner_probe_is_not_checkpointed(
    tmp_path: Path, observer_module: ModuleType, mapping: MuxMappingRegistry,
) -> None:
    def probe(*_: object) -> dict[str, Any]:
        current = _current(mapping)
        current.update(session_incarnation="mux:2:200", mapping_revision=2)
        mapping.register(current)
        return owner_result()

    observer = build_observer(observer_module, tmp_path, owner_probe=probe)
    observer.observe(mapping, now=10.0)
    assert observer.journal.snapshot() == []
    assert observer.last_result["reason"] == "mapping-changed"


def test_cadence_is_independent_of_publication(
    tmp_path: Path, observer_module: ModuleType, mapping: MuxMappingRegistry,
) -> None:
    seen: list[bool] = []

    def probe(*_: object) -> dict[str, Any]:
        seen.append(True)
        return owner_result()

    observer = build_observer(observer_module, tmp_path, owner_probe=probe)
    observer.observe(mapping, now=10.0)
    observer.observe(mapping, now=13.0)
    assert len(seen) == 1
    observer.observe(mapping, now=73.0)
    assert len(seen) == 2
    assert observer.journal.snapshot()[0]["last_positive"]["observation_sequence"] == 2


def test_reasonless_tombstone_cannot_erase_journal(
    tmp_path: Path, observer_module: ModuleType, mapping: MuxMappingRegistry,
) -> None:
    observer = build_observer(
        observer_module, tmp_path, owner_probe=lambda *_: owner_result(),
    )
    observer.observe(mapping, now=10.0)
    original = observer.journal.snapshot()[0]["last_positive"]
    mapping.remove("example", "worktree-one")
    observer.observe(mapping, now=280.0)
    assert observer.journal.snapshot()[0]["last_positive"] == original


def test_exact_lifecycle_closure_is_observed_after_mapping_tombstone(
    tmp_path: Path, observer_module: ModuleType, mapping: MuxMappingRegistry,
) -> None:
    result = source_bound_owner()
    calls: list[tuple[object, ...]] = []

    def probe(*args: object) -> dict[str, Any]:
        calls.append(args)
        return result

    observer = build_observer(observer_module, tmp_path, owner_probe=probe)
    observer.observe(mapping, now=10.0)
    original = observer.journal.snapshot()[0]["last_positive"]
    mapping.remove("example", "worktree-one")
    result = source_bound_owner(
        confirmed=False, ended_at="exit", end_reason="user_exit", liveness="dead",
    )
    observer.observe(mapping, now=280.0)
    row = observer.journal.snapshot()[0]
    assert row["last_positive"] == original
    assert row["disposition"] == "intentional"
    assert row["detail"] == "native-session-end"
    assert calls == [
        ("example", "worktree-one", None),
        ("example", "worktree-one", NATIVE_ID),
    ]
    assert row["automatic_eligible"] is False


@pytest.mark.parametrize("reason", ["complete", "error", "abort", "timeout", None])
def test_other_native_end_reasons_are_not_intentional(
    tmp_path: Path, observer_module: ModuleType, mapping: MuxMappingRegistry, reason: str | None,
) -> None:
    result = source_bound_owner()
    observer = build_observer(observer_module, tmp_path, owner_probe=lambda *_: result)
    observer.observe(mapping, now=10.0)
    result = source_bound_owner(confirmed=False, ended_at="end", end_reason=reason)
    observer.observe(mapping, now=280.0)
    assert observer.journal.snapshot()[0]["disposition"] == "unknown"


@pytest.mark.parametrize("count", [256, 257])
def test_retained_lifecycle_budget_accepts_latest_high_ordinal_exit(
    tmp_path: Path, observer_module: ModuleType, mapping: MuxMappingRegistry, count: int,
) -> None:
    result = source_bound_owner()
    ordinal = 1000
    result["activation_ordinal"] = ordinal
    result["owner_revision"] = ordinal
    result["lifecycle"]["owner_revision"] = ordinal
    result["lifecycle"]["activations"] = [{
        "ordinal": index, "source_identity": f"native:old-{index}",
        "source_ambiguous": False, "ended_at": "old-exit",
        "end_reason": "user_exit", "end_source": "hook",
    } for index in range(ordinal - count + 1, ordinal)]
    latest = {
        "ordinal": ordinal, "source_identity": "native:original",
        "source_ambiguous": False, "ended_at": None,
        "end_reason": None, "end_source": None,
    }
    result["lifecycle"]["activations"].append(latest)
    observer = build_observer(observer_module, tmp_path, owner_probe=lambda *_: result)
    observer.observe(mapping, now=10.0)
    before = observer.journal.snapshot()[0]
    observer.observe(mapping, now=130.0)
    if count == 256:
        assert observer.journal.snapshot()[0]["last_positive"]["observation_sequence"] == 2
    else:
        assert observer.journal.snapshot()[0] == before
        assert observer.last_result["reason"] == "evidence-unavailable"
    latest.update(ended_at="exit", end_reason="user_exit", end_source="hook")
    result["confirmed"] = False
    observer.observe(mapping, now=280.0)
    row = observer.journal.snapshot()[0]
    if count == 256:
        assert row["disposition"] == "intentional"
        assert row["last_positive"]["activation_ordinal"] == ordinal
    else:
        assert row == before
        assert "activation budget" in observer.last_result["error"]


@pytest.mark.parametrize("change", [
    {"ordinal": 2}, {"source_identity": "native:other"}, {"source_ambiguous": True},
    {"source_ambiguous": None},
])
def test_uncorroborated_lifecycle_cannot_retire_last_positive(
    tmp_path: Path, observer_module: ModuleType, mapping: MuxMappingRegistry, change: dict[str, Any],
) -> None:
    result = source_bound_owner()
    observer = build_observer(observer_module, tmp_path, owner_probe=lambda *_: result)
    observer.observe(mapping, now=10.0)
    before = observer.journal.snapshot()[0]
    result = source_bound_owner(confirmed=False, ended_at="end", end_reason="user_exit")
    result["lifecycle"]["activations"][0].update(change)
    observer.observe(mapping, now=280.0)
    assert observer.journal.snapshot()[0] == before


@pytest.mark.parametrize("change", [
    {"end_reason": ["user_exit"]}, {"end_source": ["hook"]},
    {"end_source": "hook\nunsafe"}, {"ended_at": []},
])
def test_invalid_end_metadata_is_reported_not_applied(
    tmp_path: Path, observer_module: ModuleType, mapping: MuxMappingRegistry, change: dict[str, Any],
) -> None:
    result = source_bound_owner()
    observer = build_observer(observer_module, tmp_path, owner_probe=lambda *_: result)
    observer.observe(mapping, now=10.0)
    before = observer.journal.snapshot()[0]
    result = source_bound_owner(confirmed=False, ended_at="end", end_reason="user_exit")
    result["lifecycle"]["activations"][0].update(change)
    observer.observe(mapping, now=280.0)
    assert observer.journal.snapshot()[0] == before
    assert observer.last_result["reason"] == "evidence-unavailable"
    assert "Invalid native lifecycle" in observer.last_result["error"]


def test_delayed_old_end_cannot_retire_same_uuid_replacement(
    tmp_path: Path, observer_module: ModuleType, mapping: MuxMappingRegistry,
) -> None:
    result = source_bound_owner()
    observer = build_observer(observer_module, tmp_path, owner_probe=lambda *_: result)
    observer.observe(mapping, now=10.0)
    result = source_bound_owner(
        native_incarnation="native:replacement", owner_revision=2,
        activation_ordinal=2, source_identity="native:replacement",
    )
    result["lifecycle"]["owner_revision"] = 2
    result["lifecycle"]["activations"].append({
        "ordinal": 2, "source_identity": "native:replacement",
        "source_ambiguous": False, "ended_at": None, "end_reason": None, "end_source": None,
    })
    observer.observe(mapping, now=280.0)
    result["lifecycle"]["activations"][0].update(
        ended_at="old-exit", end_reason="user_exit", end_source="hook",
    )
    observer.observe(mapping, now=580.0)
    row = observer.journal.snapshot()[0]
    assert row["disposition"] == "live"
    assert row["last_positive"]["activation_ordinal"] == 2
    assert row["last_positive"]["source_identity"] == "native:replacement"


def test_shutdown_notification_racing_native_end_wins_inside_journal_transaction(
    tmp_path: Path, observer_module: ModuleType, mapping: MuxMappingRegistry,
) -> None:
    result = source_bound_owner()
    observer = build_observer(observer_module, tmp_path, owner_probe=lambda *_: result)
    observer.observe(mapping, now=10.0)

    def probe(*_: object) -> dict[str, Any]:
        observer.journal.shutdown_pending(
            "linux", "environment-one", "boot-one", notification_id="shutdown-one",
        )
        return source_bound_owner(
            confirmed=False, ended_at="exit", end_reason="user_exit",
        )

    observer.owner_probe = probe
    observer.observe(mapping, now=280.0)
    row = observer.journal.snapshot()[0]
    assert row["disposition"] == "shutdown-interrupted"
    assert row["notification_id"] == "shutdown-one"


def test_inferred_end_after_cancel_cannot_make_delayed_user_exit_intentional(
    tmp_path: Path, observer_module: ModuleType, mapping: MuxMappingRegistry,
) -> None:
    result = source_bound_owner()
    observer = build_observer(observer_module, tmp_path, owner_probe=lambda *_: result)
    observer.observe(mapping, now=10.0)
    observer.journal.shutdown_pending(
        "linux", "environment-one", "boot-one", notification_id="one",
    )
    observer.journal.shutdown_cancelled(
        "linux", "environment-one", "boot-one", notification_id="one",
    )
    result = source_bound_owner(confirmed=False, ended_at="inferred")
    result["lifecycle"]["activations"][0]["end_source"] = "inferred:next-start"
    observer.observe(mapping, now=130.0)
    result = source_bound_owner(confirmed=False, ended_at="exit", end_reason="user_exit")
    observer.observe(mapping, now=280.0)
    assert observer.journal.snapshot()[0]["disposition"] == "unknown"
    assert observer.journal.snapshot()[0]["detail"] == "native-end-after-cancel-unconfirmed"


def test_closed_unmapped_history_does_not_dilute_live_polling(
    tmp_path: Path, observer_module: ModuleType, mapping: MuxMappingRegistry,
) -> None:
    calls: list[tuple[object, ...]] = []
    def probe(*args: object) -> dict[str, Any]:
        calls.append(args)
        return owner_result()

    observer = build_observer(observer_module, tmp_path, owner_probe=probe)
    observer.observe(mapping, now=10.0)
    original = observer.journal.snapshot()[0]
    evidence = observer_module.PositiveEvidence(**original["last_positive"])
    for index in range(32):
        closed = replace(
            evidence, worktree_id=f"closed-{index:03d}",
            worktree_path=f"/path/to/closed-{index:03d}",
        )
        observer.journal.observe(closed)
        observer.journal.record_exit(closed, reason="intentional", detail="operator-stop")
    for now in (70.0, 130.0, 190.0):
        observer.observe(mapping, now=now)
    assert [args[1] for args in calls] == ["worktree-one"] * 4
    rows = observer.journal.snapshot()
    assert len(rows) == 33
    assert sum(row["disposition"] == "intentional" for row in rows) == 32
    assert rows[-1]["last_positive"]["observation_sequence"] == 4


def test_closed_subject_is_polled_when_a_live_mapping_returns(
    tmp_path: Path, observer_module: ModuleType, mapping: MuxMappingRegistry,
) -> None:
    result = owner_result()
    calls: list[tuple[object, ...]] = []
    def probe(*args: object) -> dict[str, Any]:
        calls.append(args)
        return result

    observer = build_observer(observer_module, tmp_path, owner_probe=probe)
    observer.observe(mapping, now=10.0)
    evidence = observer_module.PositiveEvidence(**observer.journal.snapshot()[0]["last_positive"])
    observer.journal.record_exit(evidence, reason="intentional", detail="operator-stop")
    entry = _current(mapping)
    mapping.remove("example", "worktree-one")
    observer.observe(mapping, now=70.0)
    assert len(calls) == 1
    entry["mapping_revision"] = _current(mapping)["mapping_revision"] + 1
    assert mapping.register(entry)["applied"]
    result = {**owner_result(), "native_incarnation": "native:replacement", "owner_revision": 2}
    observer.observe(mapping, now=130.0)
    assert len(calls) == 2
    row = observer.journal.snapshot()[0]
    assert row["disposition"] == "live"
    assert row["last_positive"]["native_incarnation"] == "native:replacement"


@pytest.mark.parametrize("reason", ["complete", "error", "abort", "timeout"])
def test_consumed_unknown_hook_end_history_does_not_dilute_live_polling(
    tmp_path: Path, observer_module: ModuleType, mapping: MuxMappingRegistry, reason: str | None,
) -> None:
    calls: list[tuple[object, ...]] = []
    def probe(*args: object) -> dict[str, Any]:
        calls.append(args)
        return source_bound_owner()

    observer = build_observer(observer_module, tmp_path, owner_probe=probe)
    observer.observe(mapping, now=10.0)
    evidence = observer_module.PositiveEvidence(**observer.journal.snapshot()[0]["last_positive"])
    for index in range(32):
        ended = replace(
            evidence, worktree_id=f"ended-{index:03d}",
            worktree_path=f"/path/to/ended-{index:03d}",
        )
        observer.journal.observe(ended)
        row = {"last_positive": asdict(ended)}
        assert observer._lifecycle_exit(source_bound_owner(
            confirmed=False, ended_at="end", end_reason=reason,
        ), row)["applied"]
    for now in (70.0, 130.0, 190.0):
        observer.observe(mapping, now=now)
    assert [args[1] for args in calls] == ["worktree-one"] * 4
    rows = observer.journal.snapshot()
    assert len(rows) == 33
    assert sum(row["disposition"] == "unknown" for row in rows) == 32
    assert sum(row["end_consumed"] for row in rows) == 32


def test_consumed_unknown_subject_returns_to_rotation_with_live_mapping(
    tmp_path: Path, observer_module: ModuleType, mapping: MuxMappingRegistry,
) -> None:
    result = source_bound_owner()
    calls: list[tuple[object, ...]] = []
    def probe(*args: object) -> dict[str, Any]:
        calls.append(args)
        return result

    observer = build_observer(observer_module, tmp_path, owner_probe=probe)
    observer.observe(mapping, now=10.0)
    observer._lifecycle_exit(
        source_bound_owner(confirmed=False, ended_at="end", end_reason="error"),
        observer.journal.snapshot()[0],
    )
    entry = _current(mapping)
    mapping.remove("example", "worktree-one")
    observer.observe(mapping, now=70.0)
    assert len(calls) == 1
    entry["mapping_revision"] = _current(mapping)["mapping_revision"] + 1
    assert mapping.register(entry)["applied"]
    result = source_bound_owner()
    result["native_incarnation"] = "native:replacement"
    result["source_identity"] = "native:replacement"
    result["activation_ordinal"] = 2
    result["owner_revision"] = 2
    result["lifecycle"]["activations"] = []
    result["lifecycle"]["owner_revision"] = 2
    observer.observe(mapping, now=130.0)
    assert len(calls) == 2
    row = observer.journal.snapshot()[0]
    assert row["disposition"] == "live"
    assert row["end_consumed"] is False


def test_inferred_end_still_gets_later_hook_corroboration(
    tmp_path: Path, observer_module: ModuleType, mapping: MuxMappingRegistry,
) -> None:
    result = source_bound_owner()
    calls: list[tuple[object, ...]] = []
    def probe(*args: object) -> dict[str, Any]:
        calls.append(args)
        return result

    observer = build_observer(observer_module, tmp_path, owner_probe=probe)
    observer.observe(mapping, now=10.0)
    mapping.remove("example", "worktree-one")
    result = source_bound_owner(confirmed=False, ended_at="inferred")
    result["lifecycle"]["activations"][0]["end_source"] = "inferred:next-start"
    observer.observe(mapping, now=70.0)
    assert observer.journal.snapshot()[0]["disposition"] == "unknown"
    assert observer.journal.snapshot()[0]["end_consumed"] is False
    result = source_bound_owner(confirmed=False, ended_at="end", end_reason="user_exit")
    observer.observe(mapping, now=130.0)
    assert len(calls) == 3
    assert observer.journal.snapshot()[0]["disposition"] == "intentional"


def test_owner_live_mux_incarnation_must_match_registry(
    tmp_path: Path, observer_module: ModuleType, mapping: MuxMappingRegistry,
) -> None:
    observer = build_observer(
        observer_module, tmp_path,
        owner_probe=lambda *_: {**owner_result(), "session_incarnation": "mux:replacement:200"},
    )
    observer.observe(mapping, now=10.0)
    assert observer.journal.snapshot() == []
    assert observer.last_result["applied"] is False


@pytest.mark.parametrize("change", [
    {"native_session_id": "not-a-uuid"},
    {"platform": "windows"},
    {"worktree_id": "other"},
    {"worktree_path": "/other/path"},
    {"mux_session": "other-mux"},
    {"schema": "other"},
    {"version": 2},
    {"version": True},
    {"native_incarnation": ""},
    {"owner_revision": True},
    {"binding_proof": None},
    {"binding_proof": "pid-name-only"},
    {"liveness": "unknown"},
])
def test_malformed_or_foreign_owner_evidence_is_visible(
    tmp_path: Path, observer_module: ModuleType, mapping: MuxMappingRegistry, change: dict[str, Any],
) -> None:
    observer = build_observer(
        observer_module, tmp_path, owner_probe=lambda *_: {**owner_result(), **change},
    )
    observer.observe(mapping, now=10.0)
    assert observer.journal.snapshot() == []
    assert observer.last_result["applied"] is False


def test_read_only_startup_keeps_previous_boot_evidence(
    tmp_path: Path, observer_module: ModuleType, mapping: MuxMappingRegistry,
) -> None:
    first = build_observer(
        observer_module, tmp_path, owner_probe=lambda *_: owner_result(),
    )
    first.observe(mapping, now=10.0)
    second = observer_module.RestartObserver(
        tmp_path, epoch=observer_module.HostEpoch("linux", "environment-one", "boot-two"),
        owner_probe=lambda *_: pytest.fail("startup inspection must not launch or probe"),
    )
    result = second.startup()
    assert result["candidates"][0]["reason"] == "previous-boot-unconfirmed"
    assert second.journal.snapshot()[0]["last_positive"]["boot_id"] == "boot-one"


def test_existing_runtime_owns_observer_not_a_second_worker(
    tmp_path: Path, observer_module: ModuleType,
) -> None:
    from worktree_manager.mux_daemon import MuxDaemonRuntime

    runtime = MuxDaemonRuntime(tmp_path / "mux-mapping.json", root=tmp_path)
    assert isinstance(runtime.recovery_observer, observer_module.RestartObserver)
    assert runtime.recovery_observer.journal.path.is_relative_to(tmp_path)


def test_startup_inspection_precedes_status_server(
    tmp_path: Path, observer_module: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worktree_manager import mux_daemon

    events: list[str] = []
    original = mux_daemon.start_server
    monkeypatch.setattr(observer_module, "native_epoch", lambda: observer_module.HostEpoch(
        "linux", "environment-one", "boot-one",
    ))
    startup = RestartObserver.startup

    def inspect(self: RestartObserver, **kwargs: Any) -> dict[str, Any]:
        events.append("inspect")
        return startup(self, **kwargs)

    def start(*args: Any, **kwargs: Any) -> Any:
        assert events == ["inspect"]
        events.append("server")
        return original(*args, **kwargs)

    monkeypatch.setattr(observer_module.RestartObserver, "startup", inspect)
    monkeypatch.setattr(mux_daemon, "start_server", start)
    monkeypatch.setattr(mux_daemon, "_status_monitor_lock_path", lambda: None)
    assert mux_daemon.run_daemon_foreground(
        tmp_path, max_iterations=1, poll_interval_s=0,
    ) == 0
    assert events == ["inspect", "server"]


def test_unqualified_epoch_preserves_visible_stored_evidence(
    tmp_path: Path, observer_module: ModuleType, mapping: MuxMappingRegistry, monkeypatch: pytest.MonkeyPatch,
) -> None:
    observer = build_observer(
        observer_module, tmp_path, owner_probe=lambda *_: owner_result(),
    )
    observer.observe(mapping, now=10.0)

    def unavailable() -> None:
        raise observer_module.RecoveryEvidenceError("unsupported epoch")

    monkeypatch.setattr(observer_module, "native_epoch", unavailable)
    fresh = observer_module.RestartObserver(tmp_path)
    report = fresh.startup()
    assert report["blocker"] == "unsupported epoch"
    assert report["candidates"][0]["reason"] == "epoch-unconfirmed"
    assert report["candidates"][0]["last_positive"]["native_session_id"] == NATIVE_ID


@pytest.mark.parametrize("platform", ["darwin", "freebsd14"])
def test_native_epoch_refuses_unqualified_platforms(
    observer_module: ModuleType, monkeypatch: pytest.MonkeyPatch, platform: str,
) -> None:
    monkeypatch.setattr(observer_module.sys, "platform", platform)
    with pytest.raises(observer_module.RecoveryEvidenceError, match="not qualified"):
        observer_module.native_epoch()


def test_native_epoch_qualifies_windows_machine_guid_and_monotonic_boot_id(
    observer_module: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    guid = "584ADA9E-0D37-4168-A388-D75E86FA46F5"
    values: dict[tuple[str, str], tuple[Any, int]] = {
        (observer_module._WINDOWS_CRYPTO_KEY, "MachineGuid"): (guid, observer_module._REG_SZ),
        (observer_module._WINDOWS_PREFETCH_KEY, "BootId"): (75, observer_module._REG_DWORD),
    }

    def fake_read(subkey: str, value_name: str) -> tuple[Any, int]:
        key = (subkey, value_name)
        if key not in values:
            raise FileNotFoundError(key)
        return values[key]

    monkeypatch.setattr(observer_module.sys, "platform", "win32")
    monkeypatch.setattr(observer_module, "detect_platform", lambda: "windows")
    monkeypatch.setattr(observer_module, "_windows_registry_key_exists", lambda _subkey: False)
    monkeypatch.setattr(observer_module, "_read_windows_registry_value", fake_read)

    epoch = observer_module.native_epoch()
    assert epoch == observer_module.HostEpoch("windows", guid.lower(), "win-boot-id:75")


@pytest.mark.parametrize(
    ("container_subkey", "container_value"),
    [
        (r"SYSTEM\CurrentControlSet\Services\cexecsvc", False),
        (r"SYSTEM\CurrentControlSet\Control\ContainerType", False),
        (None, True),
    ],
)
def test_native_epoch_refuses_windows_containers(
    observer_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    container_subkey: str | None,
    container_value: bool,
) -> None:
    def fake_read(subkey: str, value_name: str) -> tuple[Any, int]:
        if container_value and subkey == observer_module._WINDOWS_CONTROL_KEY and value_name == "ContainerType":
            return (1, observer_module._REG_DWORD)
        raise FileNotFoundError((subkey, value_name))

    monkeypatch.setattr(observer_module.sys, "platform", "win32")
    monkeypatch.setattr(observer_module, "detect_platform", lambda: "windows")
    monkeypatch.setattr(
        observer_module,
        "_windows_registry_key_exists",
        lambda subkey: subkey == container_subkey,
    )
    monkeypatch.setattr(observer_module, "_read_windows_registry_value", fake_read)

    with pytest.raises(observer_module.RecoveryEvidenceError, match="Container"):
        observer_module.native_epoch()


def test_native_epoch_windows_fails_closed_on_missing_or_invalid_boot_id_and_detects_reboot(
    tmp_path: Path, observer_module: ModuleType, mapping: MuxMappingRegistry, monkeypatch: pytest.MonkeyPatch,
) -> None:
    guid = "584ada9e-0d37-4168-a388-d75e86fa46f5"
    monkeypatch.setattr(observer_module.sys, "platform", "win32")
    monkeypatch.setattr(observer_module, "detect_platform", lambda: "windows")
    monkeypatch.setattr(observer_module, "_windows_registry_key_exists", lambda _subkey: False)

    # Missing BootId falls back to kernel boot timestamp, and fails closed if that also fails.
    def missing_boot(subkey: str, value_name: str) -> tuple[Any, int]:
        if value_name == "MachineGuid":
            return (guid, observer_module._REG_SZ)
        raise FileNotFoundError((subkey, value_name))

    monkeypatch.setattr(observer_module, "_read_windows_registry_value", missing_boot)
    monkeypatch.setattr(observer_module, "_read_windows_boot_time", lambda: 134414622995000000)
    fallback_epoch = observer_module.native_epoch()
    assert fallback_epoch == observer_module.HostEpoch("windows", guid, "win-boot-time:134414622995000000")

    def fail_boot_time() -> int:
        raise OSError("NtQuerySystemInformation unavailable")

    monkeypatch.setattr(observer_module, "_read_windows_boot_time", fail_boot_time)
    with pytest.raises(observer_module.RecoveryEvidenceError, match="unavailable"):
        observer_module.native_epoch()

    # Backward clock adjustment (negative / wrapped 64-bit BootTimeBias) must stay positive and stable.
    assert observer_module._unbiased_windows_boot_time(134414622995000000, -5_000_000) == 134414623000000000
    assert (
        observer_module._unbiased_windows_boot_time(134414622995000000, (1 << 64) - 5_000_000)
        == 134414623000000000
    )

    # Non-canonical MachineGuid forms (braced, unhyphenated, whitespace) must fail closed.
    for bad_guid in (
        "{" + guid + "}",
        guid.replace("-", ""),
        f" {guid} ",
        f"urn:uuid:{guid}",
    ):
        def bad_guid_read(subkey: str, value_name: str, *, _g: str = bad_guid) -> tuple[Any, int]:
            if value_name == "MachineGuid":
                return (_g, observer_module._REG_SZ)
            if value_name == "BootId":
                return (75, observer_module._REG_DWORD)
            raise FileNotFoundError((subkey, value_name))

        monkeypatch.setattr(observer_module, "_read_windows_registry_value", bad_guid_read)
        with pytest.raises(observer_module.RecoveryEvidenceError, match="unavailable"):
            observer_module.native_epoch()

    # Non-positive or wrong-typed BootId must also fail closed.
    def bad_boot(subkey: str, value_name: str) -> tuple[Any, int]:
        if value_name == "MachineGuid":
            return (guid, observer_module._REG_SZ)
        if value_name == "BootId":
            return (0, observer_module._REG_DWORD)
        raise FileNotFoundError((subkey, value_name))

    monkeypatch.setattr(observer_module, "_read_windows_registry_value", bad_boot)
    with pytest.raises(observer_module.RecoveryEvidenceError, match="unavailable"):
        observer_module.native_epoch()

    # Verify RestartObserver classifies previous Windows boot as previous-boot-unconfirmed after BootId increment.
    obs_before = observer_module.RestartObserver(
        tmp_path,
        epoch=observer_module.HostEpoch("windows", guid, "win-boot-id:74"),
        owner_probe=lambda *_: {**owner_result(), "platform": "windows"},
    )
    obs_before.observe(mapping, now=10.0)

    def boot_75(subkey: str, value_name: str) -> tuple[Any, int]:
        if value_name == "MachineGuid":
            return (guid, observer_module._REG_SZ)
        if value_name == "BootId":
            return (75, observer_module._REG_DWORD)
        raise FileNotFoundError((subkey, value_name))

    monkeypatch.setattr(observer_module, "_read_windows_registry_value", boot_75)
    obs_after = observer_module.RestartObserver(tmp_path)
    report = obs_after.startup()
    assert report["automatic_eligible"] is False
    assert len(report["candidates"]) == 1
    assert report["candidates"][0]["reason"] == "previous-boot-unconfirmed"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows live registry check")
def test_native_epoch_windows_live_host_reads_canonical_guid_and_boot_id(
    observer_module: ModuleType,
) -> None:
    epoch = observer_module.native_epoch()
    assert epoch.platform == "windows"
    assert len(epoch.environment_id) == 36
    assert epoch.boot_id.startswith(("win-boot-id:", "win-boot-time:"))
    assert int(epoch.boot_id.split(":", 1)[1]) > 0
    assert observer_module._read_windows_boot_time() > 0


def test_read_windows_boot_time_decodes_struct_bias_and_errors(
    observer_module: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ctypes
    from types import SimpleNamespace

    state: dict[str, int] = {"status": 0, "boot": 134414623000000000, "bias": 0}

    def fake_nt_query(info_class: int, buf_ptr: Any, buf_len: int, ret_len_ptr: Any) -> int:
        assert info_class == 3
        assert buf_len == 48
        # Populate SYSTEM_TIMEOFDAY_INFORMATION fields (BootTime@0, BootTimeBias@32) via raw bytes.
        raw = bytearray(buf_len)
        raw[0:8] = int(state["boot"]).to_bytes(8, "little", signed=True)
        raw[32:40] = int(state["bias"]).to_bytes(8, "little", signed=True)
        ctypes.memmove(buf_ptr, (ctypes.c_char * buf_len).from_buffer(raw), buf_len)
        return state["status"]

    fake_windll = SimpleNamespace(ntdll=SimpleNamespace(NtQuerySystemInformation=fake_nt_query))
    monkeypatch.setattr(observer_module.sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "windll", fake_windll, raising=False)

    base_ts = observer_module._read_windows_boot_time()
    assert base_ts == 134414623000000000

    # Paired forward and backward clock adjustments must yield the identical unbiased boot timestamp.
    state["boot"] = 134414623005000000
    state["bias"] = 5_000_000
    assert observer_module._read_windows_boot_time() == base_ts
    state["boot"] = 134414622995000000
    state["bias"] = -5_000_000
    assert observer_module._read_windows_boot_time() == base_ts

    # Non-positive compensated timestamp must raise ValueError.
    state["boot"] = 100
    state["bias"] = 200
    with pytest.raises(ValueError, match="boot timestamp"):
        observer_module._read_windows_boot_time()

    # Nonzero NTSTATUS must raise OSError.
    state["status"] = -1073741823
    with pytest.raises(OSError, match="NTSTATUS"):
        observer_module._read_windows_boot_time()


@pytest.mark.parametrize("platform", ["linux", "wsl"])
def test_native_epoch_uses_native_boot_and_distro_init(
    observer_module: ModuleType, monkeypatch: pytest.MonkeyPatch, platform: str,
) -> None:
    boot = "00000000-0000-4000-8000-000000000099"
    files = {
        "/proc/1/cgroup": "",
        "/proc/sys/kernel/random/boot_id": boot + "\n",
        "/etc/machine-id": "a" * 32 + "\n",
        "/proc/1/stat": "1 (init process) " + " ".join(["S", *(["0"] * 18), "321"]),
    }

    class NativePath:
        def __init__(self, value: str) -> None:
            self.value = value

        def exists(self) -> bool:
            return False

        def read_text(self, **_kwargs: Any) -> str:
            return files[self.value]

    monkeypatch.setattr(observer_module.sys, "platform", "linux")
    monkeypatch.setattr(observer_module, "Path", NativePath)
    monkeypatch.setattr(observer_module, "detect_platform", lambda: platform)
    epoch = observer_module.native_epoch()
    assert epoch.environment_id == "a" * 32
    assert epoch.platform == platform
    assert epoch.boot_id == (boot + ":321" if platform == "wsl" else boot)


def test_active_daemon_recovers_hot_journal_before_sampling(
    tmp_path: Path, observer_module: ModuleType, mapping: MuxMappingRegistry, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from worktree_manager import mux_daemon, self_install
    from worktree_manager.__main__ import main

    first = build_observer(
        observer_module, tmp_path, owner_probe=lambda *_: owner_result(),
    )
    first.observe(mapping, now=10.0)
    committed = first.journal.snapshot()[0]["last_positive"]
    crash = subprocess.run(
        [
            sys.executable, "-c",
            "import os,sqlite3,sys\n"
            "connection=sqlite3.connect(sys.argv[1])\n"
            "connection.execute('PRAGMA journal_mode=DELETE')\n"
            "connection.execute('PRAGMA synchronous=FULL')\n"
            "connection.execute('PRAGMA cache_size=1')\n"
            "connection.execute('PRAGMA cache_spill=ON')\n"
            "connection.execute('BEGIN IMMEDIATE')\n"
            "connection.execute('UPDATE journal SET payload=?', ('x'*65536,))\n"
            "for number in range(8):\n"
            " connection.execute('INSERT INTO journal(project,worktree_id,payload) "
            "VALUES (?,?,?)', ('uncommitted',str(number),'x'*65536))\n"
            "os._exit(23)\n",
            str(first.journal.path),
        ],
        capture_output=True, text=True, timeout=10, **no_window_kwargs(),
    )
    assert crash.returncode == 23, crash.stderr
    hot = first.journal.path.with_name(first.journal.path.name + "-journal")
    assert hot.is_file()
    readonly = build_observer(observer_module, tmp_path).startup()
    assert readonly.get("blocker")
    assert hot.is_file()
    before_report = (first.journal.path.read_bytes(), hot.read_bytes())
    monkeypatch.setattr(self_install, "default_root", lambda: tmp_path)
    assert main(["mux-daemon", "recovery-evidence"]) == 1
    assert "readonly" in json.loads(capsys.readouterr().out)["blocker"].lower()
    assert (first.journal.path.read_bytes(), hot.read_bytes()) == before_report

    observed: list[RestartObserver] = []

    class CapturingObserver(RestartObserver):
        def __init__(self, root: Path) -> None:
            super().__init__(
                root, epoch=HostEpoch("linux", "environment-one", "boot-one"),
                owner_probe=lambda *_: owner_result(),
            )
            observed.append(self)

    monkeypatch.setattr(mux_daemon, "RestartObserver", CapturingObserver)
    monkeypatch.setattr(mux_daemon, "_status_monitor_lock_path", lambda: None)
    monkeypatch.setattr(AttachedClientObserver, "observe", lambda *_: None)
    assert mux_daemon.run_daemon_foreground(
        tmp_path, passive=True, max_iterations=1, poll_interval_s=0,
    ) == 0
    assert observed[0].startup_result == {"candidates": [], "automatic_eligible": False}
    assert (first.journal.path.read_bytes(), hot.read_bytes()) == before_report
    assert mux_daemon.run_daemon_foreground(
        tmp_path, max_iterations=1, poll_interval_s=0,
    ) == 0
    assert not observed[1].startup_result.get("blocker")
    assert observed[1].startup_result["candidates"][0]["last_positive"] == committed
    latest = observed[1].journal.snapshot()
    assert len(latest) == 1
    assert latest[0]["last_positive"]["native_session_id"] == NATIVE_ID
    assert latest[0]["last_positive"]["observation_sequence"] == 2


def test_authorized_storage_recovery_is_retained_across_startup_retry(
    tmp_path: Path, observer_module: ModuleType, mapping: MuxMappingRegistry, monkeypatch: pytest.MonkeyPatch,
) -> None:
    observer = build_observer(
        observer_module, tmp_path, owner_probe=lambda *_: owner_result(),
    )
    snapshot = observer.journal.snapshot
    attempts: list[bool] = []

    def interrupted(*, recover_existing: bool = False) -> list[dict[str, Any]]:
        attempts.append(recover_existing)
        if len(attempts) == 1:
            raise observer_module.RecoveryEvidenceError("temporarily unavailable")
        rows: list[dict[str, Any]] = snapshot(recover_existing=recover_existing)
        return rows

    monkeypatch.setattr(observer.journal, "snapshot", interrupted)
    assert observer.startup(recover_existing=True).get("blocker")
    observer.observe(mapping, now=10.0)
    assert attempts[:2] == [True, True]
    assert observer.last_result["applied"] is True
