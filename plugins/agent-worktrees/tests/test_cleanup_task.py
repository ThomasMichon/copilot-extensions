"""Task-kind orphan journal reconciliation tests (wait-generation vs spawn reservations)."""

from __future__ import annotations

import argparse
from contextlib import nullcontext
import json
from pathlib import Path
import types
from typing import Any

import pytest

import agent_worktrees.__main__ as cli
from agent_worktrees import activity, claim_providers, cleanup, cleanup_task, config as cfg, orphan_receiving, tracking

TASK_A = "a" * 32
TASK_B = "b" * 32
TASK_C = "c" * 32


def _seed_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, project: str = "sample") -> None:
    monkeypatch.setattr(cfg, "project_dir", lambda name=None: tmp_path / f".{name or project}")
    (tmp_path / f".{project}").mkdir(parents=True, exist_ok=True)


def _config(machine: str = "host-a", project: str = "sample") -> Any:
    return types.SimpleNamespace(machine=machine, repo_name=project)


def _dispatch_provider(namespace: str, *flags: str, plugin: str = "agent-dispatch@marketplace") -> claim_providers.ClaimProviderManifest:
    return claim_providers.ClaimProviderManifest(
        namespace=namespace,
        plugin=plugin,
        plugin_root="/plugins/agent-dispatch",
        status_command=("agent-dispatch", *flags),
        no_self_provision_env="AGENT_DISPATCH_NO_SELFPROVISION",
    )


def _waiter_snapshot(
    task_id: str,
    generation: int,
    *,
    released: bool,
    waiter_exists: bool = True,
    waiter_state: str | None = "retired",
    task_exists: bool = True,
    task_state: str | None = "completed",
    authority_configured: bool = True,
    resume_worktree: str | None = "wt-src",
    host: str | None = "host-a",
    unsettled_wakes: bool = False,
    replay_unsettled: bool = False,
    reason: str = "waiter-released",
) -> dict[str, Any]:
    return {
        "available": True,
        "exists": task_exists and authority_configured,
        "waiter_claim_status": {
            "schema": "dispatch-waiter-claim-status",
            "version": 1,
            "task_id": task_id,
            "generation": generation,
            "authority_configured": authority_configured,
            "task_exists": task_exists,
            "task_state": task_state,
            "waiter_exists": waiter_exists,
            "waiter_state": waiter_state,
            "resume_worktree": resume_worktree,
            "host": host,
            "unsettled_wakes": unsettled_wakes,
            "replay_unsettled": replay_unsettled,
            "released": released,
            "reason": reason,
        },
    }


@pytest.fixture(autouse=True)
def allow_receiving_custody(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(orphan_receiving, "claim_guard", lambda *_a, **_kw: nullcontext(True))


def test_cleanup_task_wait_generation_reconciles_released_and_is_idempotent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    _seed_project(tmp_path, monkeypatch)
    config = _config()
    monkeypatch.setattr(cfg, "load_config", lambda: config)
    tracking.rehome_abandoned_obligations(
        [
            tracking.ResourceClaim(kind="task", ref=f"{TASK_A}:1", state="released"),
            tracking.ResourceClaim(kind="task", ref=f"{TASK_B}:2", state="released"),
        ],
        source_worktree="wt-src",
        config=config,
        project="sample",
    )
    providers = {
        "dispatch-local-task": _dispatch_provider("dispatch-local-task", "--local"),
        "dispatch-central-task": _dispatch_provider("dispatch-central-task", "--shared"),
    }
    monkeypatch.setattr(claim_providers, "discover_claim_providers", lambda *_a, **_kw: (providers, ()))

    def fake_status(
        ref: str,
        *,
        waiter_generation: int | None = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        ns, _, tid = ref.partition(":")
        assert waiter_generation is not None
        if ns == "dispatch-central-task":
            return _waiter_snapshot(
                tid,
                waiter_generation,
                released=False,
                authority_configured=False,
                task_exists=False,
                waiter_exists=False,
                waiter_state=None,
                task_state=None,
                resume_worktree=None,
                host=None,
                reason="authority-not-configured",
            )
        return _waiter_snapshot(tid, waiter_generation, released=True)

    monkeypatch.setattr(claim_providers, "resolve_claim_status", fake_status)

    # Dry-run preview reports reclaimed without modifying the orphan journal.
    rc = cli.cmd_claims(argparse.Namespace(target=["cleanup"], apply=False, json=True))
    assert rc == 0
    preview = json.loads(capfd.readouterr().out)
    assert preview["applied"] is False
    assert preview["count"] == 2
    assert preview["reclaimed"] == 2
    assert all(row["status"] == "reclaimed" for row in preview["results"])
    assert len(tracking.load_orphaned_obligations("sample")) == 2

    # Apply retires both entries and records audit events.
    events: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(activity, "log_event", lambda *a, **kw: events.append((a, kw)))
    rc = cli.cmd_claims(argparse.Namespace(target=["cleanup"], apply=True, json=True))
    assert rc == 0
    applied = json.loads(capfd.readouterr().out)
    assert applied["applied"] is True
    assert applied["reclaimed"] == 2
    assert tracking.load_orphaned_obligations("sample") == []
    assert len(events) == 2

    # Repeat reconciliation is idempotent: zero errors, zero extra audit events.
    rc = cli.cmd_claims(argparse.Namespace(target=["cleanup"], apply=True, json=True))
    assert rc == 0
    second = json.loads(capfd.readouterr().out)
    assert second["count"] == 0
    assert second["reclaimed"] == 0
    assert len(events) == 2


@pytest.mark.parametrize("spawn_ref", [
    f"dispatch-task:{TASK_A}:1",
    f"dispatch-local-task:{TASK_A}:2",
    f"dispatch-central-task:{TASK_A}:3",
    f"dispatch-local-task:l1.{TASK_A}.1",
])
def test_spawn_reservations_and_relationships_distinguished_and_preserved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    spawn_ref: str,
) -> None:
    _seed_project(tmp_path, monkeypatch)
    config = _config()
    tracking.rehome_abandoned_obligations(
        [tracking.ResourceClaim(kind="task", ref=spawn_ref, state="released")],
        source_worktree="wt-src",
        config=config,
        project="sample",
    )
    monkeypatch.setattr(
        claim_providers,
        "resolve_claim_status",
        lambda *_a, **_kw: pytest.fail("spawn reservations must not be queried as wait-generation records"),
    )
    rows = cleanup.cleanup_orphanage(config, apply=True, project="sample")
    assert len(rows) == 1
    assert rows[0]["status"] == "unsupported"
    assert [e["ref"] for e in tracking.load_orphaned_obligations("sample")] == [spawn_ref]


@pytest.mark.parametrize("bad_ref", [
    "",
    "not-a-task",
    f"{TASK_A}:0",
    f"{TASK_A}:01",
    f"{TASK_A}:-1",
    f"{TASK_A}:abc",
    f"{TASK_A}:1:2",
    f" {TASK_A}:1",
    f"{TASK_A}:1\n",
    f"cref1:pr::{TASK_A}:1",
    f"cref1:task:nonempty:{TASK_A}:1",
    "other-ns:1234",
])
def test_malformed_task_refs_preserved_without_backend_query(
    monkeypatch: pytest.MonkeyPatch,
    bad_ref: str,
) -> None:
    monkeypatch.setattr(
        claim_providers,
        "resolve_claim_status",
        lambda *_a, **_kw: pytest.fail("malformed task ref must never invoke provider"),
    )
    res = cleanup_task.reclaim_task(
        bad_ref, _config(), apply=True, source_worktree="wt-src", project="sample",
    )
    assert res.status == "failed"


def test_canonical_task_waiter_ref_unwraps_and_removes_original_journal_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_project(tmp_path, monkeypatch)
    config = _config()
    raw_ref = f"cref1:task::{TASK_A}:1"
    tracking.rehome_abandoned_obligations(
        [tracking.ResourceClaim(kind="task", ref=raw_ref, state="released")],
        source_worktree="wt-src",
        config=config,
        project="sample",
    )
    providers = {
        "dispatch-local-task": _dispatch_provider("dispatch-local-task", "--local"),
        "dispatch-central-task": _dispatch_provider("dispatch-central-task", "--shared"),
    }
    monkeypatch.setattr(claim_providers, "discover_claim_providers", lambda *_a, **_kw: (providers, ()))

    def fake_canonical(ref: str, *, waiter_generation: int | None = None, **_kw: Any) -> dict[str, Any]:
        if ref.startswith("dispatch-central-task:"):
            return _waiter_snapshot(
                TASK_A,
                int(waiter_generation or 0),
                released=False,
                authority_configured=False,
                task_exists=False,
                waiter_exists=False,
                waiter_state=None,
                task_state=None,
                resume_worktree=None,
                host=None,
                reason="authority-not-configured",
            )
        return _waiter_snapshot(
            TASK_A, int(waiter_generation or 0), released=True, resume_worktree="host-a/sample/wt-src",
        )

    monkeypatch.setattr(claim_providers, "resolve_claim_status", fake_canonical)
    rows = cleanup.cleanup_orphanage(config, apply=True, project="sample")
    assert rows[0]["status"] == "reclaimed"
    assert rows[0]["ref"] == raw_ref
    assert tracking.load_orphaned_obligations("sample") == []


@pytest.mark.parametrize("case,snapshot_kwargs,expected_status", [
    ("active-waiter", {"released": False, "waiter_state": "active", "reason": "waiter-active"}, "skipped"),
    ("preparing-waiter", {"released": False, "waiter_state": "preparing", "reason": "waiter-active"}, "skipped"),
    ("unsettled-wake", {"released": False, "waiter_state": "retired", "unsettled_wakes": True, "reason": "waiter-wake-unsettled"}, "skipped"),
    ("replay-unsettled", {"released": False, "waiter_state": "retired", "replay_unsettled": True, "reason": "waiter-replay-unsettled"}, "skipped"),
    ("suspended-abort", {"released": False, "waiter_state": "retired", "task_state": "suspended", "reason": "task-still-suspended-without-settlement"}, "skipped"),
    ("missing-generation", {"released": False, "waiter_exists": False, "waiter_state": None, "reason": "waiter-generation-not-found"}, "skipped"),
    ("missing-task", {"released": False, "task_exists": False, "waiter_exists": False, "waiter_state": None, "task_state": None, "reason": "task-not-found"}, "skipped"),
    ("wrong-worktree", {"released": True, "resume_worktree": "other-worktree"}, "skipped"),
    ("cross-host-qualified", {"released": True, "host": "host-b", "resume_worktree": "host-b/sample/wt-src"}, "skipped"),
    ("cross-host-bare", {"released": True, "host": "host-b", "resume_worktree": "wt-src"}, "skipped"),
    ("cross-host-path-only", {"released": True, "host": "host-a", "resume_worktree": "host-b/sample/wt-src"}, "skipped"),
    ("hostless-bare", {"released": True, "host": None, "resume_worktree": "wt-src"}, "skipped"),
])
def test_live_unknown_unsettled_and_mismatched_waiter_entries_preserved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    snapshot_kwargs: dict[str, Any],
    expected_status: str,
) -> None:
    _seed_project(tmp_path, monkeypatch)
    config = _config()
    ref = f"{TASK_A}:1"
    tracking.rehome_abandoned_obligations(
        [tracking.ResourceClaim(kind="task", ref=ref, state="released")],
        source_worktree="wt-src",
        config=config,
        project="sample",
    )
    providers = {
        "dispatch-local-task": _dispatch_provider("dispatch-local-task", "--local"),
        "dispatch-central-task": _dispatch_provider("dispatch-central-task", "--shared"),
    }
    monkeypatch.setattr(claim_providers, "discover_claim_providers", lambda *_a, **_kw: (providers, ()))

    def fake_probe(target: str, *, waiter_generation: int | None = None, **_kw: Any) -> dict[str, Any]:
        if target.startswith("dispatch-central-task:"):
            return _waiter_snapshot(
                TASK_A,
                int(waiter_generation or 0),
                released=False,
                authority_configured=False,
                task_exists=False,
                waiter_exists=False,
                waiter_state=None,
                task_state=None,
                resume_worktree=None,
                host=None,
                reason="authority-not-configured",
            )
        return _waiter_snapshot(TASK_A, int(waiter_generation or 0), **snapshot_kwargs)

    monkeypatch.setattr(claim_providers, "resolve_claim_status", fake_probe)
    rows = cleanup.cleanup_orphanage(config, apply=True, project="sample")
    assert rows[0]["status"] == expected_status, f"case={case}: {rows}"
    assert [e["ref"] for e in tracking.load_orphaned_obligations("sample")] == [ref]


def test_waiter_generation_refuses_legacy_only_dispatch_task_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    providers = {"dispatch-task": _dispatch_provider("dispatch-task")}
    monkeypatch.setattr(claim_providers, "discover_claim_providers", lambda *_a, **_kw: (providers, ()))
    monkeypatch.setattr(
        claim_providers,
        "resolve_claim_status",
        lambda *_a, **_kw: pytest.fail("legacy dispatch-task provider must not be used for wait-generation cleanup"),
    )
    res = cleanup_task.reclaim_task(
        f"{TASK_A}:1", _config(), apply=True, source_worktree="wt-src", project="sample",
    )
    assert res.status == "failed"

    res_plain = cleanup_task.reclaim_task(
        f"dispatch-task:{TASK_A}", _config(), apply=True, source_worktree="wt-src", project="sample",
    )
    assert res_plain.status == "failed"

    res_bare = cleanup_task.reclaim_task(
        TASK_A, _config(), apply=True, source_worktree="wt-src", project="sample",
    )
    assert res_bare.status == "failed"


def test_unavailable_backend_and_dual_authority_outage_preserve_entry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_project(tmp_path, monkeypatch)
    config = _config()
    ref = f"{TASK_A}:1"
    tracking.rehome_abandoned_obligations(
        [tracking.ResourceClaim(kind="task", ref=ref, state="released")],
        source_worktree="wt-src",
        config=config,
        project="sample",
    )
    providers = {
        "dispatch-local-task": _dispatch_provider("dispatch-local-task", "--local"),
        "dispatch-central-task": _dispatch_provider("dispatch-central-task", "--shared"),
    }
    monkeypatch.setattr(claim_providers, "discover_claim_providers", lambda *_a, **_kw: (providers, ()))

    # Local confirms released, but configured central authority is unreachable -> fail closed!
    def one_down(target: str, *, waiter_generation: int | None = None, **_kw: Any) -> dict[str, Any]:
        if target.startswith("dispatch-central-task:"):
            return {"available": False, "reason": "coordinator unreachable"}
        return _waiter_snapshot(TASK_A, int(waiter_generation or 0), released=True)

    monkeypatch.setattr(claim_providers, "resolve_claim_status", one_down)
    rows = cleanup.cleanup_orphanage(config, apply=True, project="sample")
    assert rows[0]["status"] == "failed"
    assert [e["ref"] for e in tracking.load_orphaned_obligations("sample")] == [ref]

    # Central-only host (local positively unconfigured, central confirms released) -> reclaimed!
    def central_only(target: str, *, waiter_generation: int | None = None, **_kw: Any) -> dict[str, Any]:
        if target.startswith("dispatch-local-task:"):
            return _waiter_snapshot(
                TASK_A,
                int(waiter_generation or 0),
                released=False,
                authority_configured=False,
                task_exists=False,
                waiter_exists=False,
                waiter_state=None,
                task_state=None,
                resume_worktree=None,
                host=None,
                reason="authority-not-configured",
            )
        return _waiter_snapshot(
            TASK_A, int(waiter_generation or 0), released=True, resume_worktree="host-a/wt-src",
        )

    monkeypatch.setattr(claim_providers, "resolve_claim_status", central_only)
    rows_ok = cleanup.cleanup_orphanage(config, apply=True, project="sample")
    assert rows_ok[0]["status"] == "reclaimed"
    assert tracking.load_orphaned_obligations("sample") == []


def test_registry_duplicate_indeterminate_or_wrong_publisher_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dropin_registry import Finding

    config = _config()
    good = {
        "dispatch-local-task": _dispatch_provider("dispatch-local-task", "--local"),
        "dispatch-central-task": _dispatch_provider("dispatch-central-task", "--shared"),
    }
    monkeypatch.setattr(
        claim_providers,
        "resolve_claim_status",
        lambda *_a, **_kw: pytest.fail("untrusted or ambiguous registry must fail before callback"),
    )

    # 1. Duplicate declaration on a Dispatch namespace -> failed.
    dup = Finding(
        registry="claim-providers",
        entry="/other/dispatch-local-task.json",
        status="inactive",
        reason="duplicate",
        target="dispatch-local-task",
    )
    monkeypatch.setattr(claim_providers, "discover_claim_providers", lambda *_a, **_kw: (good, (dup,)))
    res = cleanup_task.reclaim_task(
        f"{TASK_A}:1", config, apply=True, source_worktree="wt-src", project="sample",
    )
    assert res.status == "failed"

    # 2. Wrong publisher plugin for dispatch-local-task -> failed.
    spoofed = {
        **good,
        "dispatch-local-task": _dispatch_provider(
            "dispatch-local-task", "--local", plugin="other-plugin@marketplace",
        ),
    }
    monkeypatch.setattr(claim_providers, "discover_claim_providers", lambda *_a, **_kw: (spoofed, ()))
    res2 = cleanup_task.reclaim_task(
        f"{TASK_A}:1", config, apply=True, source_worktree="wt-src", project="sample",
    )
    assert res2.status == "failed"

    # 3. Missing expected --local flag on dispatch-local-task -> failed.
    wrong_flag = {
        **good,
        "dispatch-local-task": _dispatch_provider("dispatch-local-task"),
    }
    monkeypatch.setattr(claim_providers, "discover_claim_providers", lambda *_a, **_kw: (wrong_flag, ()))
    res3 = cleanup_task.reclaim_task(
        f"{TASK_A}:1", config, apply=True, source_worktree="wt-src", project="sample",
    )
    assert res3.status == "failed"

    # 4. Source-scoped indeterminate finding for agent-dispatch fails closed
    # even if another marketplace provides dispatch providers.
    dispatch_indeterminate = Finding(
        registry="claim-providers",
        entry="agent-dispatch@other-marketplace",
        status="indeterminate",
        reason="entry-indeterminate",
        target="agent-dispatch@other-marketplace",
        owner="agent-dispatch@other-marketplace",
    )
    monkeypatch.setattr(
        claim_providers,
        "discover_claim_providers",
        lambda *_a, **_kw: (good, (dispatch_indeterminate,)),
    )
    res4 = cleanup_task.reclaim_task(
        f"{TASK_A}:1", config, apply=True, source_worktree="wt-src", project="sample",
    )
    assert res4.status == "failed"

    # 5. Source-scoped indeterminate finding for an unrelated plugin does NOT
    # block verified agent-dispatch providers.
    unrelated_indeterminate = Finding(
        registry="claim-providers",
        entry="efforts@copilot-extensions",
        status="indeterminate",
        reason="entry-indeterminate",
        target="efforts@copilot-extensions",
        owner="efforts@copilot-extensions",
    )
    monkeypatch.setattr(
        claim_providers,
        "discover_claim_providers",
        lambda *_a, **_kw: (good, (unrelated_indeterminate,)),
    )
    verified, err = cleanup_task._verified_dispatch_providers()
    assert err is None
    assert verified is not None
    assert set(verified) == {"dispatch-local-task", "dispatch-central-task"}


def test_plain_terminal_dispatch_task_reconciles_and_live_preserved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_project(tmp_path, monkeypatch)
    config = _config()
    done_ref = f"dispatch-local-task:{TASK_A}"
    live_ref = f"dispatch-local-task:{TASK_B}"
    tracking.rehome_abandoned_obligations(
        [
            tracking.ResourceClaim(kind="task", ref=done_ref, state="released"),
            tracking.ResourceClaim(kind="task", ref=live_ref, state="released"),
        ],
        source_worktree="wt-src",
        config=config,
        project="sample",
    )
    providers = {
        "dispatch-local-task": _dispatch_provider("dispatch-local-task", "--local"),
        "dispatch-central-task": _dispatch_provider("dispatch-central-task", "--shared"),
    }
    monkeypatch.setattr(claim_providers, "discover_claim_providers", lambda *_a, **_kw: (providers, ()))

    def fake_plain(target: str, **_kw: Any) -> dict[str, Any]:
        if target == done_ref:
            return {"available": True, "exists": True, "state": "completed"}
        return {"available": True, "exists": True, "state": "started"}

    monkeypatch.setattr(claim_providers, "resolve_claim_status", fake_plain)
    rows = cleanup.cleanup_orphanage(config, apply=True, project="sample")
    by_ref = {row["ref"]: row["status"] for row in rows}
    assert by_ref == {done_ref: "reclaimed", live_ref: "skipped"}
    assert [e["ref"] for e in tracking.load_orphaned_obligations("sample")] == [live_ref]


def test_resolve_claim_status_passes_waiter_generation_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _dispatch_provider("dispatch-local-task", "--local")
    captured: dict[str, Any] = {}

    def fake_run(
        prov: Any,
        *,
        callback_args: tuple[str, ...],
        legacy_command: tuple[str, ...],
        timeout: float,
        cwd: str | None = None,
        kind: str = "status",
        failure: dict[str, Any] | None = None,
    ) -> Any:
        captured["callback_args"] = callback_args
        captured["legacy_command"] = legacy_command
        return types.SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"exists": True, "waiter_claim_status": {"released": True}}),
            stderr="",
        )

    monkeypatch.setattr(claim_providers, "_run_provider_process", fake_run)
    res = claim_providers.resolve_claim_status(
        f"dispatch-local-task:{TASK_A}",
        waiter_generation=3,
        providers={"dispatch-local-task": provider},
    )
    assert res["available"] is True
    assert captured["callback_args"] == ("claim-status", TASK_A, "--waiter-generation", "3")
    assert captured["legacy_command"][-4:] == ("claim-status", TASK_A, "--waiter-generation", "3")

    invalid = claim_providers.resolve_claim_status(
        f"dispatch-local-task:{TASK_A}",
        waiter_generation=0,
        providers={"dispatch-local-task": provider},
    )
    assert invalid["available"] is False
    combined = claim_providers.resolve_claim_status(
        f"dispatch-local-task:{TASK_A}",
        native_restart_policy=True,
        waiter_generation=1,
        providers={"dispatch-local-task": provider},
    )
    assert combined["available"] is False

