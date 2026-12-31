"""Pair summaries cannot turn failed receiving composition into completion."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest

from agent_worktrees.creation_pair_completion import complete_created_pair
from agent_worktrees import receiving_creation_recovery

if TYPE_CHECKING:
    from agent_worktrees.config import Config
    from agent_worktrees.tracking import WorktreeRecord

# These paths never read the configuration; the receiving-journal check is stubbed.
_NO_CONFIG = cast("Config", None)


@pytest.mark.parametrize("action", ["no-op", "retired", "error"])
def test_pair_error_never_completes_receiving_creation(
    monkeypatch: pytest.MonkeyPatch, action: str,
) -> None:
    record = cast("WorktreeRecord", SimpleNamespace(
        kind="session", worktree_id="original", platform="linux", machine_identity=None,
        worktree_path="/synthetic/child", receiving_allocation_present=True,
    ))
    monkeypatch.setattr(receiving_creation_recovery, "requires_pair", lambda *a: False)
    with pytest.raises(RuntimeError, match="pairing remains incomplete"):
        complete_created_pair(
            _NO_CONFIG, record, timestamp="20261026-123456", suffix="abcd", no_pair=False,
            carve=lambda *a, **k: {"pair_id": "original"},
            stamp=lambda *a, **k: {"action": action, "pair_error": "invalid live pair"},
        )


@pytest.mark.parametrize("no_pair", [False, True])
def test_original_required_pair_cannot_complete_from_none_callbacks(
    monkeypatch: pytest.MonkeyPatch, no_pair: bool,
) -> None:
    record = cast("WorktreeRecord", SimpleNamespace(
        kind="session", worktree_id="original", platform="linux", machine_identity=None,
        worktree_path="/synthetic/child", receiving_allocation_present=True,
    ))
    monkeypatch.setattr(receiving_creation_recovery, "requires_pair", lambda *a: True)
    with pytest.raises(RuntimeError, match="pairing remains incomplete"):
        complete_created_pair(
            _NO_CONFIG, record, timestamp="20261026-123456", suffix="abcd", no_pair=no_pair,
            carve=lambda *a, **k: None, stamp=lambda *a, **k: None,
        )


def test_intentional_nonreceiving_no_pair_does_not_consult_receiving_journal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = cast("WorktreeRecord", SimpleNamespace(kind="session", receiving_allocation_present=False))
    monkeypatch.setattr(
        receiving_creation_recovery, "requires_pair",
        lambda *a: pytest.fail("ordinary creation must not inspect a receiving journal"),
    )
    assert complete_created_pair(
        _NO_CONFIG, record, timestamp="20261026-123456", suffix="abcd", no_pair=True,
        carve=lambda *a, **k: pytest.fail("intentional no-pair must not carve"),
        stamp=lambda *a, **k: pytest.fail("intentional no-pair must not stamp"),
    )


def test_bridge_kind_carves_and_stamps_paired_knowledge_while_system_skips() -> None:
    calls: list[str] = []

    def carve(*_args: object, **_kwargs: object) -> dict[str, object]:
        calls.append("carve")
        return {"pair_id": "bridge-wt"}

    def stamp(*_args: object, **_kwargs: object) -> dict[str, object]:
        calls.append("stamp")
        return {"action": "composed"}

    bridge_record = cast("WorktreeRecord", SimpleNamespace(
        kind="bridge", worktree_id="bridge-wt", platform="linux", machine_identity=None,
        worktree_path="/synthetic/bridge", receiving_allocation_present=False,
    ))
    assert complete_created_pair(
        _NO_CONFIG, bridge_record, timestamp="20261026-123456", suffix="abcd", no_pair=False,
        carve=carve,
        stamp=stamp,
    )
    assert calls == ["carve", "stamp"]

    system_record = cast("WorktreeRecord", SimpleNamespace(
        kind="system", worktree_id="sys-wt", platform="linux", machine_identity=None,
        worktree_path="/synthetic/sys", receiving_allocation_present=False,
    ))
    assert complete_created_pair(
        _NO_CONFIG, system_record, timestamp="20261026-123456", suffix="abcd", no_pair=False,
        carve=lambda *a, **k: pytest.fail("system worktree must not carve a knowledge pair"),
        stamp=lambda *a, **k: pytest.fail("system worktree must not stamp a knowledge pair"),
    )


def test_complete_created_pair_propagates_delegate_origin_and_dispatch_attempt() -> None:
    from agent_worktrees.tracking import DispatchAttempt

    seen_kwargs: dict[str, object] = {}

    def carve(*_args: object, **kwargs: object) -> dict[str, object]:
        seen_kwargs.update(kwargs)
        return {"pair_id": "disp-wt"}

    attempt = DispatchAttempt(
        task_id="task-42",
        reservation_key="dispatch:task-42:attempt:1",
        attempt=1,
        driver="core-v2",
        supervisor="declared:repo:example:review-workers",
        creator_machine="host-a",
    )
    record = cast("WorktreeRecord", SimpleNamespace(
        kind="session", worktree_id="disp-wt", platform="linux", machine_identity=None,
        worktree_path="/synthetic/disp", receiving_allocation_present=False,
        origin="delegate", interface="acp", dispatch_attempt=attempt,
    ))
    assert complete_created_pair(
        _NO_CONFIG, record, timestamp="20261026-123456", suffix="abcd", no_pair=False,
        carve=carve,
        stamp=lambda *a, **k: {"action": "composed"},
    )
    assert seen_kwargs["origin"] == "delegate"
    assert seen_kwargs["interface"] == "acp"
    assert seen_kwargs["dispatch_attempt"] == attempt


def test_worktree_to_dict_exports_pair_ref_and_automatic_dehydrate_enforces_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import __main__ as main_mod
    from agent_worktrees import checkout_hydration as hydration
    from agent_worktrees import checkout_hydration_auto as auto_hydration
    from agent_worktrees import checkout_hydration_cli as hydration_cli
    from agent_worktrees import tracking

    rec = tracking.WorktreeRecord(
        worktree_id="wt-h",
        branch="worktree/wt-h",
        worktree_path="/tmp/wt-h",
        repo="harness-repo",
        machine="host-a",
        platform="linux",
        started_at="2026-12-30T00:00:00",
        last_resumed_at="2026-12-30T00:00:00",
        resume_count=0,
        title="Pair test",
        status="active",
        completed_at=None,
        pair_id="wt-h",
        pair_role="harness",
        pair_ref="host-a/knowledge-repo/wt-h-k",
        pair_kind="worktree",
    )
    rendered = main_mod._worktree_to_dict(rec)
    assert rendered["pair_ref"] == "host-a/knowledge-repo/wt-h-k"
    assert rendered["pair_role"] == "harness"
    assert rendered["pair_kind"] == "worktree"

    monkeypatch.setattr(auto_hydration, "policy_mode", lambda _repo: auto_hydration.MODE_MANUAL)
    with pytest.raises(hydration.HydrationRefused) as exc_info:
        hydration_cli._run_dehydrate(
            "wt-h",
            SimpleNamespace(repo_name="harness-repo"),
            automatic=True,
            paired=True,
        )
    assert exc_info.value.code == "policy-manual"


def test_legacy_pending_bridge_receiving_allocation_recovers_original_child_after_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import config as cfg, creation_requests, execution_spaces, owned_worktree as allocation, tracking, worktree_creation
    from agent_worktrees import receiving_allocation as receiving
    from agent_worktrees.worktree_allocation_receiver import receive
    from test_worktree_creation_seed import _create_config, _stub_create_worktree_core_internals

    config = _create_config(tmp_path)
    records = cfg.project_dir(config.repo_name) / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda name=None: records)
    monkeypatch.setattr(cfg, "load_project_config", lambda *a, **k: config)
    _stub_create_worktree_core_internals(monkeypatch, tmp_path, config)
    context = execution_spaces.current_execution_context(config)
    admission = receiving.ReceivingAllocation.from_fields({
        "origin": "remote/parent/origin", "request_id": "legacy-bridge", "token": "b" * 32,
        "target": {
            "machine": context.execution_machine, "project": config.repo_name,
            "options": {"kind": "bridge", "no_pair": False},
        },
    })
    payload: dict[str, object] = {
        "schema": allocation.SCHEMA,
        "version": allocation.VERSION,
        **admission.to_fields(),
        "identity": None,
    }
    original_create = tracking.create_new_record

    def interrupt_after_first_save(*args: object, **kwargs: object) -> tracking.WorktreeRecord:
        original_create(*args, **kwargs)  # type: ignore[arg-type]
        raise RuntimeError("simulated interruption before receiving completion")

    monkeypatch.setattr(tracking, "create_new_record", interrupt_after_first_save)
    with pytest.raises(RuntimeError, match="simulated interruption"):
        receive("create", payload, config)
    monkeypatch.setattr(tracking, "create_new_record", original_create)

    # Simulate a pre-upgrade pending journal where bridge allocations wrote pairing=None.
    row = creation_requests.inspect(config, admission.key)
    assert row is not None and row["status"] == "pending"
    saved_wt = dict(row["worktree"])
    saved_recovery = dict(saved_wt["receiving_recovery"])
    saved_recovery["pairing"] = None
    saved_wt["receiving_recovery"] = saved_recovery
    receiving_creation_recovery._update_pending(config, admission, row, saved_wt, complete=False)

    child = tracking.load_record(next(records.glob("*.yaml")))
    assert child.kind == "bridge"
    assert receiving_creation_recovery.requires_pair(child, config) is False

    monkeypatch.setattr(
        worktree_creation._core(), "_carve_paired_knowledge",
        lambda *a, **k: pytest.fail("legacy unpaired bridge recovery must not carve a new pair"),
    )
    recovered = receive("inspect", payload, config)
    assert recovered["status"] == "allocated"
    assert recovered["identity"] == receiving.record_identity(child).to_dict()


def test_ordinary_carve_failure_raises_instead_of_returning_unpaired_success() -> None:
    record = cast("WorktreeRecord", SimpleNamespace(
        kind="session", worktree_id="ordinary-wt", platform="windows", machine_identity=None,
        worktree_path="/synthetic/ordinary", receiving_allocation_present=False,
    ))
    with pytest.raises(
        RuntimeError,
        match=r"paired-knowledge carve failed: git worktree add failed.*knowledge repair-pair --worktree-id ordinary-wt",
    ):
        complete_created_pair(
            _NO_CONFIG, record, timestamp="20261226-123456", suffix="abcd", no_pair=False,
            carve=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("git worktree add failed")),
            stamp=lambda *a, **k: pytest.fail("stamp must not run after a failed carve"),
        )


def test_create_json_fails_explicitly_on_carve_error_preserves_and_recovers_original_allocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import argparse
    import json
    from collections.abc import Callable
    import test_creation_tail_repair as fixture_source
    from agent_worktrees import (
        activity, config as cfg, context_cli, creation_tail_repair as repair, git_longpaths,
        git_ops, launch_seed_state, local_cache_refresh, output, permissions, procs,
        promoted_footprint_overlay, sessions, state_root, tracking, worktree_creation,
        worktree_ops_cli,
    )

    global_cfg = tmp_path / "global.gitconfig"
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    # Build a real Git harness + knowledge fixture without any pre-existing seed.
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    git_ops.git("init", "--template=", "-b", "main", cwd=seed_dir)
    git_ops.git(
        "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "fixture",
        cwd=seed_dir,
    )
    build_fixture = cast(Callable[..., SimpleNamespace], fixture_source._creation_fixture)
    fixture = build_fixture(tmp_path, monkeypatch, anchor_seed=seed_dir)
    for anchor in fixture.anchors.values():
        exclude = anchor / ".git" / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with exclude.open("a", encoding="utf-8") as stream:
            stream.write("\n.github/copilot/settings.local.json\n")
    # Remove the fixture's pre-created record so we test fresh `cmd_create --json` end-to-end.
    fixture.record.yaml_path.unlink()
    seed_file = launch_seed_state.state_path(fixture.record.yaml_path)
    if seed_file.exists():
        seed_file.unlink()
    monkeypatch.setattr(sessions, "verify_worktree_active", lambda record, **kw: sessions.LiveVerdict())
    monkeypatch.setattr(sessions, "_list_mux_sessions", lambda: set())
    monkeypatch.setattr(sessions, "scan_sessions_fast", lambda records: sessions.SessionContext())
    monkeypatch.setattr(procs, "processes_with_cwd_under", lambda *a, **kw: [])
    monkeypatch.setattr(permissions, "clone_permissions", lambda *a, **kw: False)
    monkeypatch.setattr(permissions, "ensure_trusted_folder", lambda *a, **kw: True)
    monkeypatch.setattr(permissions, "ensure_extension_permission_approvals", lambda *a, **kw: True)
    monkeypatch.setattr(promoted_footprint_overlay, "sync_checkout_overlay", lambda *a, **kw: {})
    monkeypatch.setattr(local_cache_refresh, "prepare_tool_roster", lambda *a, **kw: None)
    monkeypatch.setattr(activity, "log_event", lambda *a, **kw: None)
    monkeypatch.setattr(repair, "_prepare_permissions", lambda *a, **kw: None)
    monkeypatch.setattr(
        cfg, "tracking_dir",
        lambda name=None: cfg.project_dir(name or "harness") / "worktrees",
    )

    monkeypatch.delenv("AGENT_WORKTREES_NO_PAIR", raising=False)
    real_carve = worktree_creation._carve_paired_knowledge

    def failing_carve(*args: object, **kwargs: object) -> dict[str, object] | None:
        raise git_ops.GitError(
            ["git", "worktree", "add"], 128,
            "fatal: Could not reset index file to revision 'HEAD'",
        )

    monkeypatch.setattr(worktree_creation._core(), "_carve_paired_knowledge", failing_carve)

    def _create_args() -> argparse.Namespace:
        return argparse.Namespace(
            json=True, system=False, no_owner=True, owner_ref=None, no_pair=False,
            seed=None, creation_key=None, machine=None, repo=None, creation_request_id=None,
            interface=None, origin=None, caller_worktree=None, bound_agent=None,
            sparse_paths=None, sparse_mode=None, kind=None, bridge=False,
        )

    with output.capture_json_output() as stream:
        rc = worktree_ops_cli.cmd_create(_create_args())
    failure_payload = json.loads(stream.getvalue())

    assert rc == 3
    assert failure_payload["created"] is True
    assert failure_payload["recovery"]["repeat_new"] is False
    assert "Could not reset index file" in failure_payload["error"]
    assert "knowledge repair-pair" in failure_payload["error"]

    wid = failure_payload["worktree"]["id"]
    retained = tracking.load_record(cfg.tracking_dir("harness") / f"{wid}.yaml")
    assert retained.worktree_id == wid
    assert retained.creation_nonce
    before_pair = state_root.resolve_pair(fixture.configs["harness"], cwd=retained.worktree_path)
    assert before_pair.paired is False

    # Restore real carve and recover the EXACT original allocation via `knowledge repair-pair`.
    monkeypatch.setattr(worktree_creation._core(), "_carve_paired_knowledge", real_carve)
    knowledge_anchor = fixture.anchors["knowledge"]

    def _local_longpaths() -> str:
        return git_ops.git(
            "config", "--local", "--get", "core.longpaths",
            cwd=knowledge_anchor, check=False, isolated_repository=True,
        ).stdout.strip()

    assert _local_longpaths() == ""

    with output.capture_json_output() as inspect_stream:
        inspect_rc = context_cli.cmd_knowledge_dispatch([
            "repair-pair", "--worktree-id", wid, "--json",
        ])
    inspect_report = json.loads(inspect_stream.getvalue())
    assert inspect_rc == 0
    assert inspect_report["action"] == "allocate"
    assert inspect_report["creation_nonce"] == retained.creation_nonce
    assert _local_longpaths() == ""

    # Prove `repair-pair --apply` configures repo-local core.longpaths=true before record
    # locks while keeping global Git configuration untouched.
    monkeypatch.setattr(git_longpaths, "applies", lambda: True)
    lock_order: list[str] = []
    real_ensure = git_longpaths.ensure_repository
    real_lock_enter = tracking._RecordLock.__enter__

    def tracked_ensure(repository: str | Path) -> str:
        lock_order.append("ensure_repository")
        return real_ensure(repository)

    def tracked_lock_enter(self: tracking._RecordLock) -> tracking._RecordLock:
        lock_order.append("record_lock")
        return real_lock_enter(self)

    monkeypatch.setattr(git_longpaths, "ensure_repository", tracked_ensure)
    monkeypatch.setattr(tracking._RecordLock, "__enter__", tracked_lock_enter)

    with output.capture_json_output() as apply_stream:
        apply_rc = context_cli.cmd_knowledge_dispatch([
            "repair-pair", "--worktree-id", wid, "--apply",
            "--creation-nonce", retained.creation_nonce, "--json",
        ])
    apply_report = json.loads(apply_stream.getvalue())
    assert apply_rc == 0, json.dumps(apply_report)
    assert apply_report["applied"] is True
    assert _local_longpaths() == "true"
    assert not global_cfg.exists() or "longpaths" not in global_cfg.read_text(encoding="utf-8")
    assert "ensure_repository" in lock_order and "record_lock" in lock_order
    assert lock_order.index("ensure_repository") < lock_order.index("record_lock")

    recovered_record = tracking.load_record(retained.yaml_path)
    assert recovered_record.creation_nonce == retained.creation_nonce
    assert recovered_record.worktree_path == retained.worktree_path
    after_pair = state_root.resolve_pair(fixture.configs["harness"], cwd=recovered_record.worktree_path)
    assert after_pair.paired is True
    assert after_pair.sibling is not None and after_pair.sibling.worktree_id == f"{wid}-k"

    # Confirm a normal paired creation without failure still reports exit 0 and paired=True.
    with output.capture_json_output() as ok_stream:
        ok_rc = worktree_ops_cli.cmd_create(_create_args())
    ok_payload = json.loads(ok_stream.getvalue())
    assert ok_rc == 0
    ok_wid = ok_payload["worktree"]["id"]
    ok_record = tracking.load_record(cfg.tracking_dir("harness") / f"{ok_wid}.yaml")
    ok_pair = state_root.resolve_pair(fixture.configs["harness"], cwd=ok_record.worktree_path)
    assert ok_pair.paired is True
    assert ok_pair.sibling is not None and ok_pair.sibling.worktree_id == f"{ok_wid}-k"
