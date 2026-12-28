"""Reconcile and roll back work from a pre-switch process in disposable profiles."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from _footprint_migration_fixtures import FakeSteps, isolate_home, journal, legacy_profile, run, write

from worktree_manager import footprint_disposition_history_report as history_report
from worktree_manager import footprint_follow as follow
from worktree_manager import footprint_migration as migration
from worktree_manager import footprint_migration_hosted as hosted
from worktree_manager import footprint_migration_processes as processes
from worktree_manager import footprint_migration_state as states
from worktree_manager import footprint_reconciliation as reconciliation
from worktree_manager import footprint_reconciliation_custody as custody
from worktree_manager.atomic_no_replace import move_no_replace


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("WSL_DISTRO_NAME", "Synthetic-Footprint-Test")
    monkeypatch.setattr(custody, "_scope", lambda _home: {"domain": "fixture-process-domain"})
    target = isolate_home(tmp_path, monkeypatch)
    legacy_profile(target)
    return target


def _paths(home: Path) -> tuple[Path, Path, Path]:
    return (
        home / ".demo", home / ".copilot-extensions" / "repos" / "demo",
        Path("worktrees") / "launch-attempts" / ("a" * 32) / ("b" * 32 + ".json"),
    )


def _preview(home: Path) -> dict[str, Any]:
    return reconciliation.reconcile(home, None, None, enumerator=list)


@pytest.mark.skipif(sys.platform not in {"linux", "win32"}, reason="native process birth evidence")
def test_pre_switch_writer_reconciles_then_rolls_back_without_losing_conflicts(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    legacy, selected, relative_attempt = _paths(home)
    track, conflict = Path("worktrees/track.yaml"), Path("worktrees/conflict.yaml")
    write(legacy / track, "initial tracking\n")
    write(legacy / conflict, "initial conflict candidate\n")
    program = (
        "import pathlib, sys\n"
        "sys.stdin.read()\n"
        "old = pathlib.Path(sys.argv[1])\n"
        "(old / sys.argv[2]).write_text('legacy edit\\n', encoding='utf-8')\n"
        "(old / sys.argv[3]).write_text('legacy conflict\\n', encoding='utf-8')\n"
        "attempt = old / sys.argv[4]\n"
        "attempt.parent.mkdir(parents=True, exist_ok=True)\n"
        "attempt.write_text('{}\\n', encoding='utf-8')\n"
    )
    with subprocess.Popen(
        [sys.executable, "-c", program, str(legacy), str(track), str(conflict), str(relative_attempt)],
        stdin=subprocess.PIPE, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as writer:
        # A synthetic hosted launcher classification, with a real process crossing apply.
        mux_path = str(home / ".agent-worktrees" / "psmux" / "psmux.exe")
        mux = processes.ProcessInfo(35037, None, mux_path, mux_path, started=1002)
        monkeypatch.setattr(hosted.HostedSessionCache, "matcher", lambda *_: lambda p: p.pid in (writer.pid, mux.pid))
        observed = processes.ProcessInfo(
            writer.pid, None, sys.executable, f'python "{legacy / "worktrees" / "launcher.py"}"',
            started=processes.start_ticks(writer.pid),
        )
        try:
            forward = run(migration.apply, home, FakeSteps(home), enumerator=lambda: [observed, mux])
            assert forward["outcome"] == "applied", forward
            assert [owner["pid"] for owner in journal(forward)["reconciliationCustody"]["writers"]] == [writer.pid]
            write(legacy / track, "edit while writer is still running\n")
            assert _preview(home)["reason"] == "legacy-writers-may-still-run"
            writer.communicate(input="", timeout=15)
            assert writer.returncode == 0
        finally:
            if writer.poll() is None:
                writer.terminate()
                writer.communicate(timeout=15)

    write(selected / conflict, "selected conflict\n")
    assert migration.main(["reconcile"]) == 0
    before = json.loads(capsys.readouterr().out)
    by_name = {Path(item["legacy"]).name: item["state"] for item in before["findings"]}
    assert by_name["track.yaml"] == "legacy-only"
    assert by_name["conflict.yaml"] == "both-changed"
    assert by_name[relative_attempt.name] == "legacy-created"
    fixed = reconciliation.reconcile(home, before["fingerprint"], "fixture", enumerator=list)
    assert fixed["outcome"] == "reconciled", fixed
    assert fixed["applied"] == 2
    assert (legacy / track).read_bytes() == (selected / track).read_bytes()
    assert (legacy / relative_attempt).read_bytes() == (selected / relative_attempt).read_bytes()
    assert (selected / conflict).read_text("utf-8") == "selected conflict\n"
    assert (legacy / conflict).read_text("utf-8") == "legacy conflict\n"
    receipt = json.loads(Path(fixed["receipt"]).read_text("utf-8"))
    assert receipt["state"] == "completed" and len(receipt["applied"]) == 2
    upgraded = journal(forward)
    assert upgraded["schema"] == states.RECONCILED_JOURNAL_SCHEMA and upgraded["version"] == 2
    preimages = list(Path(fixed["receipt"]).parent.glob("preimage-*"))
    assert len(preimages) == 1 and preimages[0].read_text("utf-8") == "initial tracking\n"
    assert _preview(home)["reason"] == "no-uncontested-late-writes"

    write(legacy / track, "changed on legacy again\n")
    write(selected / track, "changed on selected again\n")
    result = run(migration.rollback, home, FakeSteps(home))
    assert result["outcome"] == "rolled-back", result
    recorded = journal(result)
    assert recorded["lateWriteConflicts"] == [str(legacy / track)]
    entry = next(row for row in recorded["entries"] if row["target"] == str(legacy / track))
    displaced = entry["displaced"][0]["movedTo"]
    assert Path(displaced).read_text("utf-8") == "changed on legacy again\n"
    assert (legacy / track).read_text("utf-8") == "changed on selected again\n"
    assert (legacy / relative_attempt).read_text("utf-8") == "{}\n"


def test_unchanged_reconciled_creation_remains_owned_on_reapply(home: Path) -> None:
    legacy, selected, relative_attempt = _paths(home)
    forward = run(migration.apply, home, FakeSteps(home))
    assert forward["outcome"] == "applied", forward
    content = '{"state": "late"}\n'
    write(legacy / relative_attempt, content)
    before = _preview(home)
    fixed = reconciliation.reconcile(home, before["fingerprint"], "fixture", enumerator=list)
    assert fixed["outcome"] == "reconciled", fixed
    assert (selected / relative_attempt).read_text("utf-8") == content

    rollback = run(migration.rollback, home, FakeSteps(home))
    assert rollback["outcome"] == "rolled-back", rollback
    assert all(row["source"] != str(selected / relative_attempt) for row in journal(rollback)["entries"])
    planned = run(migration.plan, home, FakeSteps(home))
    assert planned["ready"], planned["refusals"]
    reapplied = run(migration.apply, home, FakeSteps(home))
    assert reapplied["outcome"] == "applied", reapplied
    assert (selected / relative_attempt).read_text("utf-8") == content


def test_disposition_history_is_observed_but_not_authorized_for_reconciliation(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy, selected, _ = _paths(home)
    track = Path("worktrees/example.yaml")
    history = Path("worktrees/build.example-linux-20261227-230000-abcd.history.jsonl")
    unseen = Path("worktrees/new-history.history.jsonl")
    write(legacy / track, "initial tracking\n")
    write(legacy / history, '{"summary":"original"}\n')
    applied = run(migration.apply, home, FakeSteps(home))
    assert applied["outcome"] == "applied", applied
    write(legacy / track, "late tracking\n")
    write(legacy / history, '{"summary":"old side change"}\n')
    write(legacy / unseen, '{"summary":"not journaled"}\n')

    before = _preview(home)
    assert before["ready"], before
    assert before["dispositionHistory"] == {
        "mode": "report-only", "partial": False,
        "findings": [{
            "legacy": str(legacy / history), "selected": str(selected / history),
            "state": "legacy-only",
        }],
    }
    write(selected / history, '{"summary":"new side change"}\n')
    after = _preview(home)
    assert after["dispositionHistory"]["findings"][0]["state"] == "both-changed"
    assert before["fingerprint"] == after["fingerprint"]
    assert all(Path(row["legacy"]).suffix != ".jsonl" for row in after["findings"])

    def unexpected_history_observation(*args: Any, **kwargs: Any) -> None:
        pytest.fail("confirmation must not read report-only history")

    monkeypatch.setattr(history_report, "inspect", unexpected_history_observation)
    fixed = reconciliation.reconcile(home, before["fingerprint"], "fixture", enumerator=list)
    assert fixed["outcome"] == "reconciled" and fixed["applied"] == 1, fixed
    assert (selected / track).read_text("utf-8") == "late tracking\n"
    assert (legacy / history).read_text("utf-8") == '{"summary":"old side change"}\n'
    assert (selected / history).read_text("utf-8") == '{"summary":"new side change"}\n'
    assert not (selected / unseen).exists()
    assert str(legacy / history) not in journal(applied).get("reconciled", {})


def test_confirm_refuses_a_replaced_selection_preimage(home: Path) -> None:
    legacy, selected, _ = _paths(home)
    rel = Path("worktrees/track.yaml")
    write(legacy / rel, "initial\n")
    applied = run(migration.apply, home, FakeSteps(home))
    assert applied["outcome"] == "applied", applied
    write(legacy / rel, "legacy edit\n")
    old = _preview(home)
    assert old["ready"], old
    replacement = write(selected / "temporary", "initial\n")
    replacement.replace(selected / rel)
    outcome = reconciliation.reconcile(home, old["fingerprint"], "fixture", enumerator=list)
    assert outcome["outcome"] == "refused" and outcome["reason"] == "reconciliation-changed"
    assert (selected / rel).read_text("utf-8") == "initial\n"


def test_rollback_restores_an_apply_digest_restored_after_reconciliation(home: Path) -> None:
    legacy, selected, _ = _paths(home)
    relative = Path("worktrees/track.yaml")
    write(legacy / relative, "original\n")
    applied = run(migration.apply, home, FakeSteps(home))
    assert applied["outcome"] == "applied", applied
    write(legacy / relative, "reconciled\n")
    before = _preview(home)
    fixed = reconciliation.reconcile(home, before["fingerprint"], "fixture", enumerator=list)
    assert fixed["outcome"] == "reconciled", fixed
    write(selected / relative, "original\n")
    rollback = run(migration.rollback, home, FakeSteps(home))
    assert rollback["outcome"] == "rolled-back", rollback
    assert (legacy / relative).read_text("utf-8") == "original\n"


@pytest.mark.parametrize("legacy_change", ("edited", "deleted"))
def test_rollback_restores_unchanged_selected_pair_and_preserves_late_legacy_conflict(
    home: Path, legacy_change: str,
) -> None:
    legacy, selected, _ = _paths(home)
    relative = Path("worktrees/track.yaml")
    write(legacy / relative, "original\n")
    applied = run(migration.apply, home, FakeSteps(home))
    assert applied["outcome"] == "applied", applied
    write(legacy / relative, "reconciled\n")
    before = _preview(home)
    fixed = reconciliation.reconcile(home, before["fingerprint"], "fixture", enumerator=list)
    assert fixed["outcome"] == "reconciled", fixed
    if legacy_change == "deleted":
        (legacy / relative).unlink()
    else:
        write(legacy / relative, "later legacy edit\n")
    assert (selected / relative).read_text("utf-8") == "reconciled\n"
    rollback = run(migration.rollback, home, FakeSteps(home))
    assert rollback["outcome"] == "rolled-back", rollback
    assert (legacy / relative).read_text("utf-8") == "reconciled\n"
    disposition = journal(rollback)
    if legacy_change == "edited":
        assert disposition["lateWriteConflicts"] == [str(legacy / relative)]
        row = next(item for item in disposition["entries"] if item["target"] == str(legacy / relative))
        assert Path(row["displaced"][0]["movedTo"]).read_text("utf-8") == "later legacy edit\n"
    else:
        assert "lateWriteConflicts" not in disposition


def test_census_checks_routing_identified_writers_but_not_native_mux_hosts(home: Path) -> None:
    legacy, _, _ = _paths(home)
    relative = Path("worktrees/track.yaml")
    write(legacy / relative, "original\n")
    applied = run(migration.apply, home, FakeSteps(home))
    assert applied["outcome"] == "applied", applied
    write(legacy / relative, "late update\n")
    root = home / ".agent-worktrees"
    monitor = processes.ProcessInfo(
        35036, None, sys.executable, f'"{sys.executable}" -m agent_worktrees status-monitor', started=1001,
    )
    mux = processes.ProcessInfo(35037, None, str(root / "psmux" / "psmux.exe"), None, started=1002)
    write(root / "status-monitor-routing" / "active.json", json.dumps({
        "active": {"bind": "127.0.0.1", "port": 52989, "pid": 35036, "process_start_time": "1001"},
    }))
    with_monitor = reconciliation.reconcile(home, None, None, enumerator=lambda: [mux, monitor])
    assert with_monitor["reason"] == "writers-still-running"
    assert [row["pid"] for row in with_monitor["writers"]] == [monitor.pid]
    with_mux_only = reconciliation.reconcile(home, None, None, enumerator=lambda: [mux])
    assert with_mux_only["ready"], with_mux_only


def test_new_record_publication_does_not_replace_an_incumbent(tmp_path: Path) -> None:
    staged = write(tmp_path / "staged", "prepared bytes\n")
    target = write(tmp_path / "target", "incumbent bytes\n")
    with pytest.raises(FileExistsError):
        move_no_replace(staged, target)
    assert target.read_text("utf-8") == "incumbent bytes\n"
    assert staged.read_text("utf-8") == "prepared bytes\n"


def test_known_prepublication_change_does_not_leave_a_pending_hold(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy, selected, _ = _paths(home)
    relative = Path("worktrees/track.yaml")
    write(legacy / relative, "original\n")
    applied = run(migration.apply, home, FakeSteps(home))
    assert applied["outcome"] == "applied", applied
    write(legacy / relative, "late update\n")
    before = _preview(home)
    renew = follow.renew_fence

    def intervene(*args: Any, **kwargs: Any) -> Any:
        write(selected / relative, "independent edit\n")
        return renew(*args, **kwargs)

    monkeypatch.setattr(follow, "renew_fence", intervene)
    fixed = reconciliation.reconcile(home, before["fingerprint"], "fixture", enumerator=list)
    assert fixed["outcome"] == "failed"
    assert (selected / relative).read_text("utf-8") == "independent edit\n"
    assert "pendingReconciliation" not in journal(applied)
    assert "pending" not in json.loads(Path(fixed["receipt"]).read_text("utf-8"))
    assert _preview(home)["reason"] == "no-uncontested-late-writes"


def test_new_destination_collision_does_not_leave_a_pending_hold(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy, selected, relative = _paths(home)
    applied = run(migration.apply, home, FakeSteps(home))
    assert applied["outcome"] == "applied", applied
    write(legacy / relative, "late update\n")
    before = _preview(home)

    def collide(staged: Path, destination: Path) -> None:
        write(destination, "independent creation\n")
        move_no_replace(staged, destination)

    monkeypatch.setattr(reconciliation, "move_no_replace", collide)
    result = reconciliation.reconcile(home, before["fingerprint"], "fixture", enumerator=list)
    assert result["outcome"] == "failed"
    assert (selected / relative).read_text("utf-8") == "independent creation\n"
    assert "pendingReconciliation" not in journal(applied)
    assert "pending" not in json.loads(Path(result["receipt"]).read_text("utf-8"))
    assert run(migration.rollback, home, FakeSteps(home))["outcome"] == "rolled-back"


def test_settlement_ignores_new_edits_to_already_indexed_exchanges(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy, selected, _ = _paths(home)
    first, second = Path("worktrees/a.yaml"), Path("worktrees/b.yaml")
    for relative in (first, second):
        write(legacy / relative, "original\n")
    applied = run(migration.apply, home, FakeSteps(home))
    assert applied["outcome"] == "applied", applied
    for relative in (first, second):
        write(legacy / relative, "reconciled\n")
    before = _preview(home)
    publish = reconciliation._publish

    def partial(*args: Any) -> None:
        publish(*args)
        if args[0].selected == selected / second:
            raise OSError("fixture: second publication could not be verified")

    monkeypatch.setattr(reconciliation, "_publish", partial)
    result = reconciliation.reconcile(home, before["fingerprint"], "fixture", enumerator=list)
    assert result["outcome"] == "failed" and result["applied"] == 1
    with pytest.raises(follow.FenceRefused, match="reconciliation holds writers"):
        follow.admit(home, timeout=0)
    first_baseline = journal(applied)["reconciled"][str(legacy / first)]
    write(selected / first, "newer selected edit\n")
    unsettled = _preview(home)
    settled = reconciliation.reconcile(
        home, unsettled["settlementFingerprint"], "fixture", enumerator=list, settle=True,
    )
    assert settled["outcome"] == "settled" and settled["confirmed"] == 1
    assert journal(applied)["reconciled"][str(legacy / first)] == first_baseline
    assert run(migration.rollback, home, FakeSteps(home))["outcome"] == "rolled-back"
    assert (legacy / first).read_text("utf-8") == "newer selected edit\n"
    assert (legacy / second).read_text("utf-8") == "reconciled\n"


def test_settlement_proves_old_cohort_gone_after_a_same_profile_reboot(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy, selected, relative = _paths(home)
    old_boot, new_boot = "00000000-0000-0000-0000-000000000001", "00000000-0000-0000-0000-000000000002"
    scope = {"domain": "fixture-profile", "boot": old_boot, "pidNamespace": "4026531836"}
    monkeypatch.setattr(custody, "_scope", lambda _home: scope.copy())
    applied = run(migration.apply, home, FakeSteps(home))
    assert applied["outcome"] == "applied", applied
    captured = journal(applied)
    captured["reconciliationCustody"]["writers"] = [{"pid": 42, "birth": f"linux:{old_boot}:4026531836:19"}]
    states.write_journal(home, captured)
    monkeypatch.setattr(custody, "identity_state", lambda _pid, _birth: "dead")
    write(legacy / relative, "late update\n")
    before = _preview(home)
    publish = reconciliation._publish

    def unconfirmed(*args: Any) -> None:
        publish(*args)
        raise OSError("fixture: write completed, readback unavailable")

    monkeypatch.setattr(reconciliation, "_publish", unconfirmed)
    result = reconciliation.reconcile(home, before["fingerprint"], "fixture", enumerator=list)
    assert result["outcome"] == "failed" and follow.reconciliation_held(home)

    scope["pidNamespace"] = "4026532555"
    assert _preview(home)["reason"] == "legacy-writer-custody-unproved"
    scope.update(boot=new_boot, domain="different-profile")
    assert _preview(home)["reason"] == "legacy-writer-custody-unproved"
    scope["domain"] = "fixture-profile"

    def cannot_compare_old_pids(*_args: Any) -> Any:
        pytest.fail("the old boot's PIDs must not be probed in the new kernel")

    monkeypatch.setattr(custody, "identity_state", cannot_compare_old_pids)
    live = processes.ProcessInfo(42, None, sys.executable, f'python "{legacy / "writer.py"}"', started=19)
    blocked = reconciliation.reconcile(home, None, None, enumerator=lambda: [live])
    assert blocked["reason"] == "writers-still-running"
    preview = _preview(home)
    settled = reconciliation.reconcile(
        home, preview["settlementFingerprint"], "fixture", enumerator=list, settle=True,
    )
    assert settled["outcome"] == "settled" and settled["confirmed"] == 1
    assert (selected / relative).read_text("utf-8") == "late update\n"
    assert not follow.reconciliation_held(home)
    assert run(migration.rollback, home, FakeSteps(home))["outcome"] == "rolled-back"


@pytest.mark.parametrize("new_record", (False, True), ids=("existing-record", "new-record"))
def test_unconfirmed_write_blocks_reconciliation_and_rollback(
    home: Path, monkeypatch: pytest.MonkeyPatch, new_record: bool,
) -> None:
    legacy, selected, _ = _paths(home)
    rel = Path("worktrees/track.yaml")
    if not new_record:
        write(legacy / rel, "initial\n")
    applied = run(migration.apply, home, FakeSteps(home))
    assert applied["outcome"] == "applied", applied
    write(legacy / rel, "legacy edit\n")
    before = _preview(home)
    publish = reconciliation._publish

    def unconfirmed(*args: Any) -> None:
        publish(*args)
        assert (selected / rel).stat().st_nlink == 1
        raise OSError("fixture: write completed, readback unavailable")

    monkeypatch.setattr(reconciliation, "_publish", unconfirmed)
    outcome = reconciliation.reconcile(home, before["fingerprint"], "fixture", enumerator=list)
    assert outcome["outcome"] == "failed"
    assert (selected / rel).read_text("utf-8") == "legacy edit\n"
    assert not follow.fence_active(home) and follow.reconciliation_held(home)
    with pytest.raises(follow.FenceRefused, match="reconciliation holds writers"):
        follow.admit(home, timeout=0)
    hold = follow.reconciliation_hold_path(home)
    binding = hold.read_bytes()
    hold.write_bytes(b"unrelated hold\n")
    assert "admission hold does not match" in _preview(home)["settlementError"]
    hold.write_bytes(binding)
    assert _preview(home)["reason"] == "reconciliation-unsettled"
    steps = FakeSteps(home)
    rollback = run(migration.rollback, home, steps)
    assert rollback["outcome"] == "refused"
    assert any(item["reason"] == "reconciliation-unsettled" for item in rollback["refusals"])
    assert "quiesce" not in steps.calls
    if new_record:
        (legacy / rel).unlink()
    write(selected / rel, "unrelated replacement\n")
    ambiguous = _preview(home)
    assert "settlementFingerprint" not in ambiguous and "settlementError" in ambiguous
    write(selected / rel, "legacy edit\n")
    unsettled = _preview(home)
    settled = reconciliation.reconcile(
        home, unsettled["settlementFingerprint"], "fixture", enumerator=list, settle=True,
    )
    assert settled["outcome"] == "settled" and settled["confirmed"] == 1
    follow.admit(home, timeout=0)
    assert (selected / rel).read_text("utf-8") == "legacy edit\n"
    assert run(migration.rollback, home, FakeSteps(home))["outcome"] == "rolled-back"
