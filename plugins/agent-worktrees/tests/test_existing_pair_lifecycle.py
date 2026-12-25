"""Existing-task recovery and pair-scoped removal through native consumers."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import sys
import threading
import time
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast

import pytest
import yaml
import test_creation_tail_repair as fixture_source

from agent_worktrees import cleanup_gc_cli, cleanup_reap, context_cli, gc, git_ops
from agent_worktrees import config as cfg
from agent_worktrees import launch_admission, launch_seed_state, paired_cleanup, paired_cleanup_state, procs
from agent_worktrees import sessions, tracking, worktree_creation, worktree_lifecycle
from agent_worktrees import reap_cli

_creation_anchor_seed = fixture_source._creation_anchor_seed
_native_verify_worktree_active = sessions.verify_worktree_active
_native_scan_sessions_fast = sessions.scan_sessions_fast


@pytest.fixture
def existing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _creation_anchor_seed: Path,
) -> SimpleNamespace:
    build = cast(Callable[..., SimpleNamespace], fixture_source._creation_fixture)
    fixture = build(tmp_path, monkeypatch, anchor_seed=_creation_anchor_seed)
    for anchor in fixture.anchors.values():
        exclude = anchor / ".git" / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with exclude.open("a", encoding="utf-8") as stream:
            stream.write("\n.github/copilot/settings.local.json\n")
    launch_seed_state.take(fixture.record.yaml_path, seed_id=fixture.seed.seed_id)
    monkeypatch.setattr(sessions, "verify_worktree_active", lambda record, **kw: sessions.LiveVerdict())
    monkeypatch.setattr(sessions, "_list_mux_sessions", lambda: set())
    monkeypatch.setattr(sessions, "scan_sessions_fast", lambda records: sessions.SessionContext())
    monkeypatch.setattr(procs, "processes_with_cwd_under", lambda *args, **kwargs: [])
    return fixture


def _recover(
    fixture: SimpleNamespace, *, apply: bool = True, adopt_retained_head: str | None = None,
) -> tuple[int, dict[str, Any]]:
    from agent_worktrees import output

    with output.capture_json_output() as stream:
        code = context_cli.cmd_knowledge_dispatch([
            "repair-pair", "--worktree-id", fixture.record.worktree_id, "--json",
            *(["--apply", "--creation-nonce", fixture.record.creation_nonce] if apply else []),
            *(["--adopt-retained-head", adopt_retained_head] if adopt_retained_head else []),
        ])
    return code, json.loads(stream.getvalue())


def _pair(fixture: SimpleNamespace) -> tuple[tracking.WorktreeRecord, tracking.WorktreeRecord]:
    code, report = _recover(fixture)
    assert code == 0, json.dumps(report)
    parent = tracking.load_record(fixture.record.yaml_path)
    child = tracking.find_paired_record(parent)
    assert child is not None
    return parent, child


def _finalized_pair(fixture: SimpleNamespace) -> tuple[tracking.WorktreeRecord, tracking.WorktreeRecord]:
    parent, child = _pair(fixture)
    # Explicitly dispose only the synthetic overlay produced by this fixture.
    (Path(parent.worktree_path) / ".github" / "copilot" / "settings.local.json").unlink()
    for member in (parent, child):
        assert git_ops.is_clean(cwd=member.worktree_path), git_ops.get_dirty_files(member.worktree_path)
    for anchor in fixture.anchors.values():
        git_ops.git("fetch", "origin", "main", cwd=anchor)
    child.status = "finalized"
    tracking.save_record(child)
    assert parent.pair_ref is not None
    tracking.settle_resource_claim(parent, parent.pair_ref)
    tracking.release_resource_claim(parent, parent.pair_ref)
    parent = tracking.load_record(parent.yaml_path)
    parent.status = "finalized"
    tracking.save_record(parent)
    return parent, child


def _joint_cli(
    parent: tracking.WorktreeRecord, capsys: pytest.CaptureFixture[str],
) -> tuple[int, dict[str, Any]]:
    from agent_worktrees import output

    parser = argparse.ArgumentParser()
    cleanup_gc_cli.add_parsers(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["cleanup", "--worktree-id", parent.worktree_id, "--paired", "--json"])
    with output.capture_json_output() as stream:
        code = cleanup_gc_cli._cleanup_one(args)
    capsys.readouterr()
    return code, json.loads(stream.getvalue())


def _ignored_cache(fixture: SimpleNamespace, record: tracking.WorktreeRecord) -> Path:
    with (fixture.anchors[record.repo] / ".git" / "info" / "exclude").open("a") as stream:
        stream.write("\nfixture-cache.bin\n")
    cache = Path(record.worktree_path) / "fixture-cache.bin"
    cache.write_bytes(b"disposable controlled-fixture cache")
    git_ops.git("check-ignore", "--quiet", cache.name, cwd=record.worktree_path)
    return cache


@pytest.mark.parametrize("option", ["--reconcile-prs", "--force", "--automatic"])
def test_joint_cleanup_rejects_unsupported_effect_options_before_admission(
    monkeypatch: pytest.MonkeyPatch, option: str,
) -> None:
    from agent_worktrees import output

    parser = argparse.ArgumentParser()
    cleanup_gc_cli.add_parsers(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["cleanup", "--worktree-id", "fixture", "--paired", "--json", option])
    monkeypatch.setattr(
        paired_cleanup, "reap_pair",
        lambda *args, **kwargs: pytest.fail("unsupported option reached joint effect admission"),
    )
    with output.capture_json_output() as stream:
        code = cleanup_gc_cli.cmd_cleanup(args)
    assert code == 2 and option in json.loads(stream.getvalue())["error"]


@pytest.mark.parametrize("seed_state", ["consumed", "absent"])
def test_live_existing_harness_recovers_without_new_and_replays(
    existing: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, seed_state: str,
) -> None:
    seed_path = launch_seed_state.state_path(existing.record.yaml_path)
    if seed_state == "absent":
        seed_path.unlink()
    before_seed = seed_path.read_bytes() if seed_path.exists() else None
    before_record = existing.record.yaml_path.read_bytes()
    monkeypatch.setattr(
        sessions, "verify_worktree_active",
        lambda record, **kw: sessions.LiveVerdict(active=record.repo == "harness"),
    )
    code, report = _recover(existing, apply=False)
    assert code == 0 and report["action"] == "allocate" and not report["applied"]
    assert existing.record.yaml_path.read_bytes() == before_record
    parent, child = _pair(existing)
    nonce = child.creation_nonce
    code, report = _recover(existing)
    assert code == 0 and report["action"] == "compose"
    assert tracking.load_record(child.yaml_path).creation_nonce == nonce
    sibling = tracking.find_paired_record(parent)
    assert sibling is not None and sibling.worktree_path == child.worktree_path
    assert (seed_path.read_bytes() if seed_path.exists() else None) == before_seed


def test_lost_checkout_restores_original_retained_branch(existing: SimpleNamespace) -> None:
    parent, child = _pair(existing)
    target = Path(child.worktree_path)
    (target / "retained.txt").write_text("retained branch content", encoding="utf-8")
    git_ops.git("add", "retained.txt", cwd=target)
    git_ops.git(
        "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "-m", "retained", cwd=target,
    )
    original = git_ops.git("rev-parse", "HEAD", cwd=target).stdout.strip()
    shutil.rmtree(target)
    code, report = _recover(existing)
    assert code == 0, json.dumps(report)
    assert report["action"] == "restore-retained-branch"
    assert (target / "retained.txt").read_text(encoding="utf-8") == "retained branch content"
    assert git_ops.git("rev-parse", "HEAD", cwd=target).stdout.strip() == original
    assert tracking.load_record(child.yaml_path).creation_nonce == child.creation_nonce
    sibling = tracking.find_paired_record(parent)
    assert sibling is not None and sibling.worktree_path == str(target)


def test_missing_promised_blob_cannot_fetch_under_pair_publication(
    existing: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    parent, child = _pair(existing)
    target, anchor = Path(child.worktree_path), existing.anchors["knowledge"]
    (target / "promised.txt").write_text("private fixture snapshot\n", encoding="utf-8")
    git_ops.git("add", "promised.txt", cwd=target)
    git_ops.git(
        "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "-m", "promised fixture", cwd=target,
    )
    head = git_ops.git("rev-parse", "HEAD", cwd=target).stdout.strip()
    blob = git_ops.git("rev-parse", "HEAD:promised.txt", cwd=target).stdout.strip()
    git_ops.git("worktree", "remove", str(target), cwd=anchor)
    object_path = anchor / ".git" / "objects" / blob[:2] / blob[2:]
    object_path.chmod(0o600)
    object_path.unlink()
    remote = tmp_path / "empty-promisor.git"
    git_ops.git("init", "--bare", "--template=", str(remote), cwd=anchor)
    git_ops.git("remote", "add", "fixture-promisor", str(remote), cwd=anchor)
    git_ops.git("config", "remote.fixture-promisor.promisor", "true", cwd=anchor)
    git_ops.git("config", "remote.fixture-promisor.partialclonefilter", "blob:none", cwd=anchor)
    control, observed = tmp_path / "control.trace", tmp_path / "recovery.trace"
    with monkeypatch.context() as environment:
        environment.setenv("GIT_TRACE", str(control))
        environment.delenv("GIT_NO_LAZY_FETCH", raising=False)
        result = git_ops.git("cat-file", "-p", blob, cwd=anchor, check=False, timeout=15, kill_tree=True)
    assert result.returncode != 0
    assert " fetch " in control.read_text(encoding="utf-8")
    before = (parent.yaml_path.read_bytes(), child.yaml_path.read_bytes())
    with monkeypatch.context() as environment:
        environment.setenv("GIT_TRACE", str(observed))
        environment.delenv("GIT_NO_LAZY_FETCH", raising=False)
        code, report = _recover(existing)
    trace = observed.read_text(encoding="utf-8")
    assert code == 1 and not report["applied"] and report["error"], json.dumps(report)
    assert "worktree add" in trace and " fetch " not in trace
    assert (parent.yaml_path.read_bytes(), child.yaml_path.read_bytes()) == before
    assert git_ops.git("rev-parse", child.branch, cwd=anchor).stdout.strip() == head


@pytest.mark.parametrize("conflict", [
    "none", "head-changed", "registered", "claim", "lost-branch-claim",
    "lost-branch-legacy-claim", "lost-branch-old-binding-claim",
])
def test_unrecorded_retained_branch_requires_exact_explicit_adoption(
    existing: SimpleNamespace, conflict: str,
) -> None:
    record = existing.record
    target = existing.roots["knowledge"] / f"{record.worktree_id}-k"
    branch = f"worktree/{record.worktree_id}-k"
    anchor = existing.anchors["knowledge"]
    git_ops.create_worktree(anchor, str(target), branch, "HEAD")
    (target / "retained.txt").write_text("retained unpublished work", encoding="utf-8")
    git_ops.git("add", "retained.txt", cwd=target)
    git_ops.git(
        "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "-m", "retained work", cwd=target,
    )
    head = git_ops.git("rev-parse", "HEAD", cwd=target).stdout.strip()
    git_ops.git("worktree", "remove", str(target), cwd=anchor)
    child_path = cfg.tracking_dir("knowledge") / f"{record.worktree_id}-k.yaml"
    assert not child_path.exists() and not target.exists()
    before = record.yaml_path.read_bytes()
    code, report = _recover(existing, apply=False)
    assert code == 0 and report["action"] == "adopt-retained-branch"
    assert report["retained_head"] == head
    assert record.yaml_path.read_bytes() == before and not child_path.exists()
    code, report = _recover(existing)
    assert code == 1 and "--adopt-retained-head" in report["error"]
    foreign = anchor.parent / "other-checkout"
    if conflict == "head-changed":
        git_ops.git("update-ref", f"refs/heads/{branch}", "HEAD", head, cwd=anchor)
    elif conflict == "registered":
        git_ops.git("worktree", "add", str(foreign), branch, cwd=anchor)
    elif conflict == "claim" or conflict.startswith("lost-branch-"):
        current = tracking.load_record(record.yaml_path)
        claim_ref = (
            f"{record.worktree_id}-k" if conflict == "lost-branch-legacy-claim"
            else f"{current.execution_machine}/previous-knowledge/{record.worktree_id}-k"
            if conflict == "lost-branch-old-binding-claim"
            else f"{current.execution_machine}/knowledge/{record.worktree_id}-k"
        )
        current.resources.append(tracking.ResourceClaim(
            kind="worktree", ref=claim_ref,
            state="active", created_at=tracking._now_iso(), note="Retained ownership history",
        ))
        tracking.save_record(current)
        before = record.yaml_path.read_bytes()
        if conflict.startswith("lost-branch-"):
            git_ops.git("branch", "-D", branch, cwd=anchor)
    code, report = _recover(existing, adopt_retained_head=head)
    if conflict != "none":
        assert code == 1 and report["error"], json.dumps(report)
        assert not child_path.exists() and not target.exists()
        assert record.yaml_path.read_bytes() == before
        if conflict == "registered":
            assert git_ops.git("rev-parse", "HEAD", cwd=foreign).stdout.strip() == head
        return
    assert code == 0 and report["applied"], json.dumps(report)
    child = tracking.load_record(child_path)
    assert git_ops.git("rev-parse", "HEAD", cwd=target).stdout.strip() == head
    assert (target / "retained.txt").read_text(encoding="utf-8") == "retained unpublished work"
    parent = tracking.load_record(record.yaml_path)
    assert parent.creation_nonce == record.creation_nonce
    assert child.pair_ref == f"{parent.execution_machine}/harness/{parent.worktree_id}"
    assert tracking.find_paired_record(parent) == child


def test_recorded_companion_branch_occupied_elsewhere_is_preserved(
    existing: SimpleNamespace,
) -> None:
    parent, child = _pair(existing)
    foreign = existing.anchors["knowledge"].parent / "retained-other-checkout"
    git_ops.git("worktree", "move", child.worktree_path, str(foreign), cwd=existing.anchors["knowledge"])
    data = foreign / "unfinished.txt"
    data.write_bytes(b"unfinished retained companion work")
    before = (parent.yaml_path.read_bytes(), child.yaml_path.read_bytes())
    code, report = _recover(existing)
    assert code == 1 and "another checkout" in report["error"], json.dumps(report)
    assert not Path(child.worktree_path).exists()
    assert data.read_bytes() == b"unfinished retained companion work"
    assert (parent.yaml_path.read_bytes(), child.yaml_path.read_bytes()) == before


def test_unrecorded_branch_adoption_preserves_native_dehydration_history(
    existing: SimpleNamespace,
) -> None:
    from agent_worktrees import checkout_hydration, checkout_hydration_catalog

    parent = existing.record
    identity = f"{parent.worktree_id}-k"
    target = existing.roots["knowledge"] / identity
    branch = f"worktree/{identity}"
    anchor = existing.anchors["knowledge"]
    git_ops.create_worktree(anchor, str(target), branch, "HEAD")
    child = tracking.create_new_record(
        identity, branch, str(target), "knowledge", parent.machine, parent.platform,
        cfg.tracking_dir("knowledge"),
    )
    head = git_ops.git("rev-parse", "HEAD", cwd=target).stdout.strip()
    result = checkout_hydration.dehydrate(identity, existing.configs["knowledge"])
    assert result["complete"] and not target.exists()
    catalog = checkout_hydration_catalog.entry_for_checkout(target)
    before = catalog.read_bytes()
    child.yaml_path.unlink()
    code, report = _recover(existing, adopt_retained_head=head)
    assert code == 1 and "native hydration recovery owner" in report["error"]
    assert catalog.read_bytes() == before and not child.yaml_path.exists()
    assert not target.exists()
    assert git_ops.git("rev-parse", branch, cwd=anchor).stdout.strip() == head


@pytest.mark.parametrize("harness_kind", ["session", "bridge"])
@pytest.mark.parametrize("retained_resume", [False, True])
def test_running_native_launch_keeps_admission_while_recovering_pair(
    existing: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path, harness_kind: str, retained_resume: bool,
) -> None:
    from agent_worktrees import launch_seed_exec, locks, session_liveness

    session_id = "00000000-0000-4000-8000-000000000001"
    native_root = tmp_path / "native"
    directory = native_root / session_id
    directory.mkdir(parents=True)
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: native_root)
    monkeypatch.setattr(sessions, "verify_worktree_active", _native_verify_worktree_active)
    monkeypatch.setattr(sessions, "mux_status_many", lambda *args, **kwargs: {})
    monkeypatch.setattr(sessions, "has_mux_session", lambda *args, **kwargs: False)
    launch_seed_state.state_path(existing.record.yaml_path).unlink()
    record = tracking.load_record(existing.record.yaml_path)
    record.kind = cast("tracking.WorktreeKind", harness_kind)
    if harness_kind == "bridge":
        record.origin = "delegate"
    record.sessions = [tracking.SessionEntry(session_id, record.started_at)]
    record.head_session = session_id
    tracking.save_record(record)
    existing.record = tracking.load_record(existing.record.yaml_path)
    monkeypatch.chdir(record.worktree_path)
    (directory / "workspace.yaml").write_text(
        json.dumps({"cwd": record.worktree_path}), encoding="utf-8",
    )
    executable = Path(sys.executable)
    if os.name == "nt":
        executable = tmp_path / "copilot.exe"
        shutil.copyfile(getattr(sys, "_base_executable", sys.executable), executable)
        monkeypatch.setenv("PYTHONHOME", sys.base_prefix)
    ready, stop = tmp_path / "ready", tmp_path / "stop"
    script = (
        "import os,sys,time; from pathlib import Path; "
        "root,ready,stop=map(Path,sys.argv[1:4]); "
        "(root/('inuse.%s.lock'%os.getpid())).touch(); "
        "ready.write_text(str(os.getpid())); "
        "deadline=time.monotonic()+60\n"
        "while not stop.exists() and time.monotonic()<deadline: time.sleep(.02)\n"
    )
    outcomes: list[int] = []
    failures: list[BaseException] = []

    def launch() -> None:
        try:
            outcomes.append(launch_seed_exec.launch(
                record.yaml_path,
                [str(executable), "-c", script, str(directory), str(ready), str(stop), "copilot"],
                admission_only=True,
                native_resume_session=session_id if retained_resume else None,
            ))
        except BaseException as exc:
            failures.append(exc)

    worker = threading.Thread(target=launch)
    worker.start()
    try:
        deadline = time.monotonic() + 15
        while not ready.exists() and worker.is_alive() and time.monotonic() < deadline:
            time.sleep(.02)
        assert ready.exists(), (outcomes, failures)
        pid = int(ready.read_text())
        birth = locks.process_start_time(pid)
        assert birth and session_liveness.copilot_pid_state(pid) is True
        before = tracking.load_record(record.yaml_path)
        assert _native_verify_worktree_active(before, strict=True).live_session_ids == [session_id]
        with pytest.raises(launch_admission.LaunchAdmissionBusy):
            with launch_admission.guard(record.yaml_path):
                pytest.fail("native lifetime admission was released before backend exit")
        parent, child = _pair(existing)
        assert Path(child.worktree_path).is_dir()
        assert parent.sessions == before.sessions and parent.head_session == before.head_session
        assert worker.is_alive() and locks.process_start_time(pid) == birth
        with pytest.raises(launch_admission.LaunchAdmissionBusy):
            with launch_admission.guard(record.yaml_path):
                pytest.fail("pair recovery released the native owner's lease")
    finally:
        stop.touch()
        worker.join(65)
    assert not worker.is_alive() and not failures and outcomes == [0]
    with launch_admission.guard(record.yaml_path):
        pass


@pytest.mark.parametrize("retain_receipt", [True, False])
def test_missing_companion_uses_original_allocation_after_receiver_root_changes(
    existing: SimpleNamespace, retain_receipt: bool,
) -> None:
    _, child = _pair(existing)
    original = git_ops.git("rev-parse", "HEAD", cwd=child.worktree_path).stdout.strip()
    shutil.rmtree(child.worktree_path)
    receiving = existing.configs["knowledge"]
    future = existing.anchors["knowledge"].parent / "future-knowledge-root"
    existing.configs["knowledge"] = replace(receiving, repos={
        "knowledge": replace(receiving.default_repo, worktree_root=str(future)),
    })
    if not retain_receipt:
        existing.record.yaml_path.with_suffix(".paired-allocation.json").unlink()
    code, report = _recover(existing)
    assert (code == 0) == retain_receipt, json.dumps(report)
    if retain_receipt:
        assert git_ops.git("rev-parse", "HEAD", cwd=child.worktree_path).stdout.strip() == original
    else:
        assert not Path(child.worktree_path).exists()
    assert not (future / child.worktree_id).exists()


@pytest.mark.parametrize("operation", ["recover", "cleanup"])
def test_pair_operations_exclude_inherited_foreign_git_identity(
    existing: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], operation: str,
) -> None:
    parent, child = _pair(existing) if operation == "recover" else _finalized_pair(existing)
    original = git_ops.git("rev-parse", "HEAD", cwd=child.worktree_path).stdout.strip()
    foreign = existing.anchors["harness"].parent / "foreign"
    foreign.mkdir()
    git_ops.git("init", "--template=", "-b", "main", cwd=foreign)
    git_ops.git(
        "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "foreign", cwd=foreign,
    )
    git_ops.git("checkout", "-b", parent.branch, cwd=foreign)
    git_ops.git("branch", child.branch, cwd=foreign)
    foreign_tip = git_ops.git("rev-parse", "HEAD", cwd=foreign).stdout.strip()
    if operation == "recover":
        shutil.rmtree(child.worktree_path)
    with monkeypatch.context() as environment:
        environment.setenv("GIT_DIR", str(foreign / ".git"))
        environment.setenv("GIT_WORK_TREE", str(foreign))
        code, report = _recover(existing) if operation == "recover" else _joint_cli(parent, capsys)
    assert code == 0, json.dumps(report)
    if operation == "recover":
        assert git_ops.git("rev-parse", "HEAD", cwd=child.worktree_path).stdout.strip() == original
    else:
        assert not Path(parent.worktree_path).exists() and not Path(child.worktree_path).exists()
    assert git_ops.git("rev-parse", child.branch, cwd=foreign).stdout.strip() == foreign_tip


def test_late_binding_reserves_the_receivers_current_allocation_root(existing: SimpleNamespace) -> None:
    receiving = existing.configs["knowledge"]
    target_root = existing.anchors["knowledge"].parent / "independent-knowledge-root"
    existing.configs["knowledge"] = replace(receiving, repos={
        "knowledge": replace(receiving.default_repo, worktree_root=str(target_root)),
    })
    _, child = _pair(existing)
    assert Path(child.worktree_path).parent == target_root
    assert existing.record.yaml_path.with_suffix(".paired-allocation.json").is_file()


def test_partial_pair_publication_reuses_original_child(
    existing: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = worktree_creation._stamp_and_compose_paired_knowledge
    monkeypatch.setattr(
        worktree_creation, "_stamp_and_compose_paired_knowledge",
        lambda *a, **kw: (_ for _ in ()).throw(OSError("fixture stamp failure")),
    )
    code, report = _recover(existing)
    assert code == 1 and "stamp failure" in report["error"]
    children = list(cfg.tracking_dir("knowledge").glob("*.yaml"))
    assert len(children) == 1
    original_child = tracking.load_record(children[0])
    monkeypatch.setattr(worktree_creation, "_stamp_and_compose_paired_knowledge", original)
    monkeypatch.setattr(
        worktree_creation, "_carve_paired_knowledge",
        lambda *a, **kw: pytest.fail("allocated over retained companion"),
    )
    _, child = _pair(existing)
    assert child.creation_nonce == original_child.creation_nonce


def test_source_preparation_does_not_hold_either_tracking_record(
    existing: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepare = worktree_creation._prepare_worktree_source
    observed: list[str] = []

    def unlocked_prepare(
        anchor: str | Path, *, remote: str, default_branch: str,
        fast_forward_anchor: bool, label: str,
    ) -> git_ops.WorktreeBaseResult:
        paths = (
            existing.record.yaml_path,
            cfg.tracking_dir("knowledge") / f"{existing.record.worktree_id}-k.yaml",
        )
        for path in paths:
            def probe() -> None:
                try:
                    with tracking._RecordLock(path, timeout=0.1, require_sidecar=True):
                        observed.append("available")
                except TimeoutError:
                    observed.append("blocked")
            peer = threading.Thread(target=probe)
            peer.start()
            peer.join(2)
            assert not peer.is_alive()
        return prepare(
            anchor, remote=remote, default_branch=default_branch,
            fast_forward_anchor=fast_forward_anchor, label=label,
        )

    monkeypatch.setattr(worktree_creation, "_prepare_worktree_source", unlocked_prepare)
    _pair(existing)
    assert observed == ["available", "available"]


@pytest.mark.parametrize("kind", ["dirty", "missing-record", "live", "unknown", "lost-branch"])
def test_retained_companion_conflicts_preserve_evidence(
    existing: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    _, child = _pair(existing)
    target = Path(child.worktree_path)
    if kind == "dirty":
        (target / "private.txt").write_text("retain", encoding="utf-8")
    elif kind == "missing-record":
        child.yaml_path.unlink()
    elif kind in {"live", "unknown"}:
        monkeypatch.setattr(
            sessions, "verify_worktree_active",
            lambda record, **kw: sessions.LiveVerdict(active=kind == "live", probes_ok=kind != "unknown"),
        )
    else:
        git_ops.git("worktree", "remove", "--force", str(target), cwd=existing.anchors["knowledge"])
        git_ops.delete_branch(child.branch, cwd=existing.anchors["knowledge"], force=True)
    before = existing.record.yaml_path.read_bytes()
    code, report = _recover(existing)
    assert code == 1 and report["error"] and not report["applied"]
    assert existing.record.yaml_path.read_bytes() == before
    if kind == "dirty":
        assert (target / "private.txt").read_text(encoding="utf-8") == "retain"


@pytest.mark.parametrize("lease", [launch_admission.guard, worktree_lifecycle.guard])
def test_restore_obeys_native_launch_and_lifecycle_admission(
    existing: SimpleNamespace, lease: Callable[[Path], AbstractContextManager[None]],
) -> None:
    with lease(existing.record.yaml_path):
        code, report = _recover(existing)
    assert code == 1 and report["error"]
    assert not (existing.roots["knowledge"] / f"{existing.record.worktree_id}-k").exists()


def test_companion_only_cleanup_and_orphan_gc_refuse(existing: SimpleNamespace) -> None:
    parent, child = _finalized_pair(existing)
    cache = _ignored_cache(existing, child)
    before = cache.read_bytes()
    info = git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.COMPLETED)
    failures, warnings = cleanup_reap.reap_worktree(
        child, info, existing.configs["knowledge"].default_repo, child.yaml_path.parent,
    )
    assert failures and "admitted together" in warnings[0]
    assert not gc.remove_tree(Path(child.worktree_path))[0]
    assert Path(parent.worktree_path).is_dir() and Path(child.worktree_path).is_dir()
    assert child.yaml_path.exists() and cache.read_bytes() == before


def test_companion_dehydration_cannot_bypass_joint_cleanup(
    existing: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import checkout_hydration

    parent, child = _pair(existing)
    monkeypatch.setattr(
        sessions, "verify_worktree_active",
        lambda record, **kwargs: sessions.LiveVerdict(active=record.repo == parent.repo),
    )
    before = (parent.yaml_path.read_bytes(), child.yaml_path.read_bytes())
    with pytest.raises(checkout_hydration.HydrationRefused) as refused:
        checkout_hydration.dehydrate(child.worktree_id, existing.configs["knowledge"])
    assert refused.value.code == "paired-cleanup-required"
    assert Path(parent.worktree_path).is_dir() and Path(child.worktree_path).is_dir()
    assert (parent.yaml_path.read_bytes(), child.yaml_path.read_bytes()) == before


@pytest.mark.parametrize("signal", ["mux", "lock", "unknown", "process"])
def test_finalized_live_harness_vetoes_joint_removal(
    existing: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], signal: str,
) -> None:
    parent, child = _finalized_pair(existing)
    cache = _ignored_cache(existing, child)
    before = cache.read_bytes()
    if signal == "process":
        monkeypatch.setattr(procs, "checkout_retirement_blocker", lambda path: "fixture process uses checkout")
    else:
        monkeypatch.setattr(
            sessions, "verify_worktree_active",
            lambda record, **kw: sessions.LiveVerdict(
                active=record.repo == "harness" and signal != "unknown",
                mux_live=signal == "mux", live_session_ids=["fixture"] if signal == "lock" else [],
                probes_ok=signal != "unknown",
            ),
        )
    code, report = _joint_cli(parent, capsys)
    assert code == 1 and not report["removed"]
    if signal == "process":
        expected_reason = "fixture process"
    elif signal == "unknown":
        expected_reason = "bound-session liveness is unconfirmed (not observed active)"
    else:
        expected_reason = "active execution observed"
    assert expected_reason in report["reason"], json.dumps(report)
    if signal == "unknown":
        assert report.get("bucket") == "liveness-unknown", json.dumps(report)
        assert "became active" not in report["reason"], json.dumps(report)
        assert f"list --worktree-id {parent.worktree_id} --refresh --json" in report["reason"]
        assert f"worktree-status-bundle --worktree {parent.worktree_id} --force-refresh --json" in report["reason"]
        assert f"cleanup --worktree-id {parent.worktree_id} --paired" in report["reason"]
    elif signal in {"mux", "lock"}:
        assert report.get("bucket") == "active", json.dumps(report)
    assert Path(parent.worktree_path).exists() and Path(child.worktree_path).exists()
    assert cache.read_bytes() == before
    assert not paired_cleanup.journal_path(parent).exists()


def test_joint_cleanup_unconfirmed_bound_liveness_distinguishes_unknown_from_active(
    existing: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:
    from agent_worktrees import session_liveness

    parent, child = _finalized_pair(existing)
    sid = "11111111-1111-4111-8111-111111111101"
    state_dir = tmp_path / "session-state"
    entry = state_dir / sid
    entry.mkdir(parents=True)
    (entry / "inuse.999999.lock").touch()
    (entry / "workspace.yaml").write_text(
        json.dumps({"cwd": parent.worktree_path}), encoding="utf-8",
    )
    parent.sessions = [tracking.SessionEntry(session_id=sid, started_at="")]
    parent.mux_live = False
    parent.bound_live = None
    tracking.save_record(parent, parent.yaml_path)

    monkeypatch.setattr(sessions, "scan_sessions_fast", _native_scan_sessions_fast)
    monkeypatch.setattr(sessions, "verify_worktree_active", _native_verify_worktree_active)
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: state_dir)
    monkeypatch.setattr(sessions, "_list_mux_sessions", lambda: {})
    monkeypatch.setattr(sessions, "mux_status_many", lambda ids, **_k: {i: sessions.MuxInfo() for i in ids})
    monkeypatch.setattr(session_liveness, "lock_pid_state", lambda *_a, **_k: None)

    code, report = _joint_cli(parent, capsys)
    assert code == 1 and not report["removed"], json.dumps(report)
    assert report.get("bucket") == "liveness-unknown", json.dumps(report)
    assert "became active" not in report["reason"], json.dumps(report)
    assert "bound-session liveness is unconfirmed (not observed active)" in report["reason"]
    assert "Registered session process observation is unavailable" in report["reason"]
    assert f"list --worktree-id {parent.worktree_id} --refresh --json" in report["reason"]
    assert f"worktree-status-bundle --worktree {parent.worktree_id} --force-refresh --json" in report["reason"]
    assert f"cleanup --worktree-id {parent.worktree_id} --paired" in report["reason"]
    assert Path(parent.worktree_path).exists() and Path(child.worktree_path).exists()
    assert not paired_cleanup.journal_path(parent).exists()

    # Once liveness observation succeeds and confirms inactivity, retry removes both.
    monkeypatch.setattr(session_liveness, "lock_pid_state", lambda *_a, **_k: False)
    code, report = _joint_cli(parent, capsys)
    assert code == 0 and report["removed"], json.dumps(report)
    assert not Path(parent.worktree_path).exists() and not Path(child.worktree_path).exists()


def test_joint_cleanup_admits_both_members_and_removes_together(
    existing: SimpleNamespace, capsys: pytest.CaptureFixture[str],
) -> None:
    parent, child = _finalized_pair(existing)
    cache = _ignored_cache(existing, child)
    code, report = _joint_cli(parent, capsys)
    assert code == 0, json.dumps(report)
    assert report["removed"]
    assert not Path(parent.worktree_path).exists() and not Path(child.worktree_path).exists()
    assert not cache.exists()
    assert json.loads(paired_cleanup.journal_path(parent).read_text(encoding="utf-8"))["phase"] == "completed"
    for member in (parent, child):
        retained = tracking.load_record(member.yaml_path)
        assert retained.reaped_at and retained.creation_nonce == member.creation_nonce
        assert not reap_cli._needs_session_cleanup(retained)
    assert paired_cleanup.completed_path(parent).is_file()


def test_bridge_kind_harness_recovers_pair_and_reserves_location_while_system_refuses(
    existing: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import paired_allocation_location, state_root

    bridge_rec = tracking.load_record(existing.record.yaml_path)
    bridge_rec.kind = "bridge"
    bridge_rec.origin = "delegate"
    tracking.save_record(bridge_rec)
    existing.record = tracking.load_record(existing.record.yaml_path)

    paired_allocation_location.reserve(
        existing.configs["harness"],
        existing.record.worktree_id,
        existing.record.creation_nonce,
        kind="bridge",
    )
    assert paired_allocation_location._path(
        existing.configs["harness"].repo_name, existing.record.worktree_id,
    ).exists()

    code, dry = _recover(existing, apply=False)
    assert code == 0 and dry["action"] == "allocate" and not dry["applied"], json.dumps(dry)

    parent, child = _pair(existing)
    assert parent.kind == "bridge"
    assert child.pair_role == "knowledge"
    pair = state_root.resolve_pair(existing.configs["harness"], cwd=parent.worktree_path)
    assert pair.paired and pair.sibling is not None and pair.sibling.worktree_id == child.worktree_id

    sys_rec = tracking.load_record(existing.record.yaml_path)
    sys_rec.kind = "system"
    tracking.save_record(sys_rec)
    existing.record = tracking.load_record(existing.record.yaml_path)
    code, err_report = _recover(existing, apply=False)
    assert code == 1 and "active managed harness" in str(err_report["error"])


def test_interrupted_joint_cleanup_preserves_records_and_can_retry(
    existing: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    parent, child = _finalized_pair(existing)
    remove = git_ops.remove_worktree

    def fail_second(anchor: str | Path, path: str) -> bool:
        if path == child.worktree_path:
            raise OSError("fixture second-half failure")
        return remove(anchor, path)

    monkeypatch.setattr(git_ops, "remove_worktree", fail_second)
    code, report = _joint_cli(parent, capsys)
    assert code == 1 and not report["removed"]
    assert report.get("partial_removal") is True
    assert paired_cleanup._admitted.get() == frozenset()
    assert paired_cleanup_state.retained.get() is None
    assert parent.yaml_path.exists() and child.yaml_path.exists()
    assert paired_cleanup.journal_path(parent).exists(), json.dumps(report)
    assert not Path(parent.worktree_path).exists(), json.dumps(report)
    assert Path(child.worktree_path).exists()
    assert reap_cli._needs_session_cleanup(tracking.load_record(parent.yaml_path))
    monkeypatch.setattr(git_ops, "remove_worktree", remove)
    code, report = _joint_cli(parent, capsys)
    assert code == 0, json.dumps(report)


def test_joint_cleanup_resets_context_vars_when_absent_probe_raises_oserror(
    existing: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    parent, child = _finalized_pair(existing)
    remove = git_ops.remove_worktree
    real_absent = paired_cleanup_state.absent
    failed_once = {"hit": False}

    def fail_second(anchor: str | Path, path: str) -> bool:
        if path == child.worktree_path:
            failed_once["hit"] = True
            raise OSError("fixture companion failure")
        return bool(remove(anchor, path))

    def flaky_absent(path: str) -> bool:
        if failed_once["hit"] and path == parent.worktree_path:
            raise PermissionError("fixture lstat denial")
        return bool(real_absent(path))

    monkeypatch.setattr(git_ops, "remove_worktree", fail_second)
    monkeypatch.setattr(paired_cleanup, "_absent", flaky_absent)
    code, report = _joint_cli(parent, capsys)
    assert code == 1 and not report["removed"]
    assert report.get("partial_removal") is True
    assert paired_cleanup._admitted.get() == frozenset()
    assert paired_cleanup_state.retained.get() is None


@pytest.mark.parametrize("moved", ["harness", "knowledge"])
def test_joint_cleanup_receipt_preserves_old_root_authority_through_retry(
    existing: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], moved: str,
) -> None:
    parent, child = _finalized_pair(existing)
    receiving = existing.configs[moved]
    future = existing.anchors[moved].parent / f"future-{moved}-root"
    existing.configs[moved] = replace(receiving, repos={
        moved: replace(receiving.default_repo, worktree_root=str(future)),
    })
    remove = git_ops.remove_worktree

    def fail_second(anchor: str | Path, path: str) -> bool:
        if path == child.worktree_path:
            raise OSError("fixture second-half interruption")
        return remove(anchor, path)

    monkeypatch.setattr(git_ops, "remove_worktree", fail_second)
    code, report = _joint_cli(parent, capsys)
    assert code == 1 and not Path(parent.worktree_path).exists(), json.dumps(report)
    assert paired_cleanup.journal_path(parent).is_file()
    assert Path(child.worktree_path).is_dir()
    monkeypatch.setattr(git_ops, "remove_worktree", remove)
    code, report = _joint_cli(parent, capsys)
    assert code == 0 and report["removed"], json.dumps(report)
    assert not Path(child.worktree_path).exists()
    assert not (future / (parent.worktree_id if moved == "harness" else child.worktree_id)).exists()


def test_completed_pair_history_does_not_authorize_another_branch_removal(
    existing: SimpleNamespace, capsys: pytest.CaptureFixture[str],
) -> None:
    parent, child = _finalized_pair(existing)
    code, report = _joint_cli(parent, capsys)
    assert code == 0 and report["removed"], json.dumps(report)
    anchor = existing.anchors["knowledge"]
    git_ops.git(
        "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "retained later work", cwd=anchor,
    )
    git_ops.git("branch", child.branch, "HEAD", cwd=anchor)
    tip = git_ops.git("rev-parse", child.branch, cwd=anchor).stdout.strip()
    code, report = _joint_cli(parent, capsys)
    assert code == 0 and report["already_retired"] and not report["removed"], json.dumps(report)
    assert git_ops.git("rev-parse", child.branch, cwd=anchor).stdout.strip() == tip


def test_partial_cleanup_refuses_new_work_on_a_removed_members_branch(
    existing: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    parent, child = _finalized_pair(existing)
    remove = git_ops.remove_worktree

    def fail_second(anchor: str | Path, path: str) -> bool:
        if path == child.worktree_path:
            raise OSError("fixture second-half interruption")
        return remove(anchor, path)

    monkeypatch.setattr(git_ops, "remove_worktree", fail_second)
    code, report = _joint_cli(parent, capsys)
    assert code == 1 and not Path(parent.worktree_path).exists(), json.dumps(report)
    before = paired_cleanup.journal_path(parent).read_bytes()
    anchor = existing.anchors["harness"]
    git_ops.git(
        "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "retained interrupted work", cwd=anchor,
    )
    git_ops.git("branch", parent.branch, "HEAD", cwd=anchor)
    tip = git_ops.git("rev-parse", parent.branch, cwd=anchor).stdout.strip()
    monkeypatch.setattr(git_ops, "remove_worktree", remove)
    code, report = _joint_cli(parent, capsys)
    assert code == 1 and "branch changed" in report["reason"], json.dumps(report)
    assert Path(child.worktree_path).is_dir()
    assert git_ops.git("rev-parse", parent.branch, cwd=anchor).stdout.strip() == tip
    assert paired_cleanup.journal_path(parent).read_bytes() == before


def test_joint_cleanup_refuses_a_receipt_with_another_git_family(
    existing: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    parent, child = _finalized_pair(existing)
    remove = git_ops.remove_worktree

    def fail_second(anchor: str | Path, path: str) -> bool:
        if path == child.worktree_path:
            raise OSError("fixture second-half interruption")
        return remove(anchor, path)

    monkeypatch.setattr(git_ops, "remove_worktree", fail_second)
    code, report = _joint_cli(parent, capsys)
    assert code == 1 and not Path(parent.worktree_path).exists(), json.dumps(report)
    path = paired_cleanup.journal_path(parent)
    corrupted = json.loads(path.read_text(encoding="utf-8"))
    corrupted["families"][0]["identity"][1] += 1
    path.write_text(json.dumps(corrupted), encoding="utf-8")
    monkeypatch.setattr(git_ops, "remove_worktree", remove)
    code, report = _joint_cli(parent, capsys)
    assert code == 1 and not report["removed"]
    assert Path(child.worktree_path).is_dir() and child.yaml_path.is_file()
    assert json.loads(path.read_text(encoding="utf-8")) == corrupted


def test_joint_removal_holds_both_record_fences(
    existing: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    parent, child = _finalized_pair(existing)
    remove = git_ops.remove_worktree
    observed = []

    def remove_under_fence(anchor: str | Path, path: str) -> bool:
        for member in (parent, child):
            def attempt_write() -> None:
                try:
                    with tracking._RecordLock(member.yaml_path, timeout=0.05, require_sidecar=True):
                        observed.append("unfenced")
                except TimeoutError:
                    observed.append("fenced")
            peer = threading.Thread(target=attempt_write)
            peer.start()
            peer.join(2)
            assert not peer.is_alive()
        return remove(anchor, path)

    monkeypatch.setattr(git_ops, "remove_worktree", remove_under_fence)
    code, report = _joint_cli(parent, capsys)
    assert code == 0, json.dumps(report)
    assert observed == ["fenced"] * 4


def test_companion_ignored_history_is_admitted_before_either_removal(
    existing: SimpleNamespace, capsys: pytest.CaptureFixture[str],
) -> None:
    parent, child = _finalized_pair(existing)
    with (existing.anchors["knowledge"] / ".git" / "info" / "exclude").open("a") as stream:
        stream.write("\n.effort-agenda/\n")
    retained = Path(child.worktree_path) / ".effort-agenda" / "lane" / "retained.bin"
    retained.parent.mkdir(parents=True)
    retained.write_bytes(b"retain this fixture evidence")
    code, report = _joint_cli(parent, capsys)
    assert code == 1 and ".effort-agenda" in report["reason"], json.dumps(report)
    assert Path(parent.worktree_path).exists() and Path(child.worktree_path).exists()
    assert retained.read_bytes() == b"retain this fixture evidence"
    assert not paired_cleanup.journal_path(parent).exists()


@pytest.mark.parametrize("legacy_owner", [False, True])
def test_missing_parent_without_joint_receipt_does_not_authorize_child_removal(
    existing: SimpleNamespace, capsys: pytest.CaptureFixture[str], legacy_owner: bool,
) -> None:
    parent, child = _finalized_pair(existing)
    if legacy_owner:
        document = yaml.safe_load(child.yaml_path.read_text(encoding="utf-8"))
        document.pop("owner_ref", None)
        document.pop("receiving_allocation", None)
        child.yaml_path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    shutil.rmtree(parent.worktree_path)
    code, report = _joint_cli(parent, capsys)
    assert code == 1 and not report["removed"]
    assert "existing validated joint-cleanup receipt" in report["reason"]
    assert Path(child.worktree_path).exists() and child.yaml_path.exists()


def test_missing_companion_without_receipt_preserves_unmerged_branch(
    existing: SimpleNamespace, capsys: pytest.CaptureFixture[str],
) -> None:
    parent, child = _finalized_pair(existing)
    target, anchor = Path(child.worktree_path), existing.anchors["knowledge"]
    (target / "unfinished.txt").write_bytes(b"unfinished retained companion commits")
    git_ops.git("add", "unfinished.txt", cwd=target)
    git_ops.git(
        "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "-m", "unfinished fixture", cwd=target,
    )
    head = git_ops.git("rev-parse", "HEAD", cwd=target).stdout.strip()
    assert not git_ops.is_branch_merged(child.branch, "origin/main", cwd=anchor)
    shutil.rmtree(target)
    before = (parent.yaml_path.read_bytes(), child.yaml_path.read_bytes())
    code, report = _joint_cli(parent, capsys)
    assert code == 1 and not report["removed"]
    assert "existing validated joint-cleanup receipt" in report["reason"]
    assert Path(parent.worktree_path).is_dir() and not target.exists()
    assert not paired_cleanup.journal_path(parent).exists()
    assert (parent.yaml_path.read_bytes(), child.yaml_path.read_bytes()) == before
    assert git_ops.git("rev-parse", child.branch, cwd=anchor).stdout.strip() == head


@pytest.mark.parametrize("barrier", ["before-removal", "before-completion"])
def test_record_history_barriers_preserve_retryable_joint_cleanup(
    existing: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], barrier: str,
) -> None:
    from agent_worktrees import checkout_durability

    parent, child = _finalized_pair(existing)
    native_flush: Callable[[Iterable[Path]], None] = checkout_durability.files
    blocked = True

    def checked_flush(paths: Iterable[Path]) -> None:
        selected = tuple(paths)
        terminal = all(tracking.load_record(path).reaped_at for path in selected)
        if blocked and (
            barrier == "before-removal" and not terminal
            or barrier == "before-completion" and terminal
        ):
            raise OSError("fixture record durability barrier failed")
        native_flush(selected)

    monkeypatch.setattr(checkout_durability, "files", checked_flush)
    code, report = _joint_cli(parent, capsys)
    assert code == 1 and not report["ok"] and "record durability barrier" in report["reason"]
    journal = paired_cleanup.journal_path(parent)
    if barrier == "before-removal":
        assert not report["removed"] and not journal.exists()
        assert Path(parent.worktree_path).is_dir() and Path(child.worktree_path).is_dir()
    else:
        assert report["removed"] and not Path(parent.worktree_path).exists()
        assert not Path(child.worktree_path).exists()
        assert json.loads(journal.read_text(encoding="utf-8")).get("phase") != "completed"
        assert parent.yaml_path.exists() and child.yaml_path.exists()
    blocked = False
    code, report = _joint_cli(tracking.load_record(parent.yaml_path), capsys)
    assert code == 0 and report["ok"], json.dumps(report)
    assert json.loads(journal.read_text(encoding="utf-8"))["phase"] == "completed"


@pytest.mark.parametrize("missing_nonce", ["harness", "knowledge", "both"])
def test_legacy_pair_incarnations_are_backfilled_before_joint_cleanup(
    existing: SimpleNamespace, capsys: pytest.CaptureFixture[str], missing_nonce: str,
) -> None:
    parent, child = _finalized_pair(existing)
    for member in (parent, child):
        document = yaml.safe_load(member.yaml_path.read_text(encoding="utf-8"))
        document.pop("owner_ref", None)
        document.pop("receiving_allocation", None)
        if missing_nonce in {member.repo, "both"}:
            document.pop("creation_nonce", None)
        member.yaml_path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    if missing_nonce in {"harness", "both"}:
        parent.yaml_path.with_suffix(".paired-allocation.json").unlink(missing_ok=True)
    code, report = _joint_cli(tracking.load_record(parent.yaml_path), capsys)
    assert code == 0 and report["removed"], json.dumps(report)
    receipt = json.loads(paired_cleanup.journal_path(parent).read_text(encoding="utf-8"))
    for member, identity in zip((parent, child), receipt["members"]):
        retained = tracking.load_record(member.yaml_path)
        assert retained.creation_nonce and retained.creation_nonce == identity["creation_nonce"]
        assert retained.pair_id == member.pair_id and retained.pair_ref == member.pair_ref


@pytest.mark.parametrize("barrier_failure", [False, True])
def test_joint_journal_is_durable_before_either_removal(
    existing: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], barrier_failure: bool,
) -> None:
    from agent_worktrees import checkout_durability

    parent, child = _finalized_pair(existing)
    journal = paired_cleanup.journal_path(parent)
    fsync, publish, directory, remove = (
        os.fsync, checkout_durability.replace, checkout_durability.directory, git_ops.remove_worktree,
    )
    flushed: set[tuple[int, int]] = set()
    published: list[Path] = []

    def observed_sync(descriptor: int) -> None:
        fsync(descriptor)
        info = os.fstat(descriptor)
        flushed.add((info.st_dev, info.st_ino))

    def observed_publish(source: Path, target: Path, *, existing: bool = True) -> None:
        if target == journal:
            info = source.stat()
            assert (info.st_dev, info.st_ino) in flushed
            published.append(target)
        publish(source, target, existing=existing)

    def observed_directory(path: Path) -> None:
        if barrier_failure and path == journal.parent:
            raise OSError("fixture journal directory barrier failed")
        directory(path)

    def observed_remove(anchor: str | Path, path: str) -> bool:
        assert published and journal.is_file()
        return remove(anchor, path)

    monkeypatch.setattr(os, "fsync", observed_sync)
    monkeypatch.setattr(checkout_durability, "replace", observed_publish)
    monkeypatch.setattr(checkout_durability, "directory", observed_directory)
    monkeypatch.setattr(git_ops, "remove_worktree", observed_remove)
    code, report = _joint_cli(parent, capsys)
    if barrier_failure:
        assert code == 1 and not report["removed"] and "directory barrier" in report["reason"]
        assert Path(parent.worktree_path).exists() and Path(child.worktree_path).exists()
    else:
        assert code == 0 and report["removed"], json.dumps(report)
        assert not Path(parent.worktree_path).exists() and not Path(child.worktree_path).exists()


@pytest.mark.parametrize("lease", [launch_admission.guard, worktree_lifecycle.guard])
def test_joint_cleanup_cannot_race_harness_launch(
    existing: SimpleNamespace, lease: Callable[[Path], AbstractContextManager[None]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    parent, child = _finalized_pair(existing)
    with lease(parent.yaml_path):
        code, report = _joint_cli(parent, capsys)
    assert code == 1 and not report["removed"]
    assert "busy" in report["reason"].lower() or "lock" in report["reason"].lower()
    assert Path(parent.worktree_path).exists() and Path(child.worktree_path).exists()


def test_new_companion_obligation_at_joint_admission_preserves_both(
    existing: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    parent, child = _finalized_pair(existing)
    original = cleanup_gc_cli._revalidate_cleanup_safety

    def race(worktree_id: str, **kwargs: Any) -> cleanup_gc_cli.RevalidationResult:
        if worktree_id == child.worktree_id:
            current = tracking.load_record(child.yaml_path)
            current.follow_up = True
            tracking.save_record(current)
        return original(worktree_id, **kwargs)

    monkeypatch.setattr(cleanup_gc_cli, "_revalidate_cleanup_safety", race)
    code, report = _joint_cli(parent, capsys)
    assert code == 1 and not report["removed"]
    assert "follow" in report["reason"].lower()
    assert Path(parent.worktree_path).exists() and Path(child.worktree_path).exists()
