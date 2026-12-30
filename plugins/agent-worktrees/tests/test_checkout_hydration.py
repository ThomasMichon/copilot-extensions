"""Real-git round trips for manual checkout dehydration (Phase 3)."""

from __future__ import annotations

import argparse
import json
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import pytest
from machine_transport import detect_platform

from agent_worktrees import checkout_hydration as hydration
from agent_worktrees import checkout_hydration_catalog as catalog
from agent_worktrees import checkout_hydration_cli as cli
from agent_worktrees import config as cfg
from agent_worktrees import execution_spaces, git_ops, prune, procs, sessions, tracking

WT_ID = "fixture-win-20261121-100000-abcd"
_REAL_ADMISSION = execution_spaces.require_record_mutation
_REAL_LIVENESS = sessions.verify_worktree_active


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    base = tmp_path.resolve()
    monkeypatch.setattr(cfg, "_home", lambda: base / "home")
    records = base / "proj" / "worktrees"
    records.mkdir(parents=True)
    monkeypatch.setattr(cfg, "tracking_dir", lambda _repo=None: records)
    monkeypatch.setattr(cfg, "project_dir", lambda _project=None: records.parent)
    monkeypatch.setattr(
        sessions, "verify_worktree_active",
        lambda *_a, **_k: SimpleNamespace(probes_ok=True, active=False),
    )
    monkeypatch.setattr(procs, "checkout_retirement_blocker", lambda *_a, **_k: None)
    # Receiving-side admission needs a machine registry; refusal tests restore it.
    monkeypatch.setattr(execution_spaces, "require_record_mutation", lambda *_a, **_k: None)
    anchor = base / "anchor"
    anchor.mkdir()
    _git(anchor, "init", "-q", "-b", "main")
    _git(anchor, "config", "user.email", "t@example.invalid")
    _git(anchor, "config", "user.name", "t")
    (anchor / ".gitignore").write_text("build/\n.effort-agenda\n", encoding="utf-8")
    (anchor / "a.txt").write_text("a\n", encoding="utf-8")
    _git(anchor, "add", ".")
    _git(anchor, "commit", "-q", "-m", "init")
    root = base / "worktrees"
    root.mkdir()
    checkout = root / WT_ID
    branch = f"worktree/{WT_ID}"
    _git(anchor, "worktree", "add", "-q", "-b", branch, str(checkout))
    _git(checkout, "config", "user.email", "t@example.invalid")
    _git(checkout, "config", "user.name", "t")
    (checkout / "wip.txt").write_text("wip\n", encoding="utf-8")
    _git(checkout, "add", ".")
    _git(checkout, "commit", "-q", "-m", "wip")
    ledger = records / f"{WT_ID}.yaml"
    record = tracking.WorktreeRecord(
        worktree_id=WT_ID, branch=branch, worktree_path=str(checkout), repo="sample",
        machine="fixture", platform="windows", started_at="2026-11-21T10:00:00Z",
        last_resumed_at="2026-11-21T10:00:00Z", resume_count=0, title="t", status="active",
        completed_at=None,
    )
    tracking.save_record(record, ledger)
    config = SimpleNamespace(
        repo_name="sample",
        default_repo=SimpleNamespace(
            anchor=str(anchor), worktree_root=str(root), remote="origin", default_branch="main",
        ),
    )
    return SimpleNamespace(
        anchor=anchor, root=root, checkout=checkout, branch=branch, ledger=ledger, config=config,
        entry=catalog.entry_path(root, WT_ID), head=_git(checkout, "rev-parse", "HEAD"),
    )


def _registered(env: SimpleNamespace) -> bool:
    return str(env.checkout).replace("\\", "/").lower() in _git(env.anchor, "worktree", "list").replace(
        "\\", "/").lower()


def test_round_trip_preserves_branch_identity_and_removes_ignored_files(env: SimpleNamespace) -> None:
    (env.checkout / "build").mkdir()
    (env.checkout / "build" / "out.bin").write_text("artifact", encoding="utf-8")
    assert hydration.plan(WT_ID, env.config)["admissible"] is True

    result = hydration.dehydrate(WT_ID, env.config)

    assert result["state"] == "dehydrated" and result["head"] == env.head
    assert not env.checkout.exists() and not _registered(env)
    assert _git(env.anchor, "rev-parse", env.branch) == env.head
    entry = catalog.read_entry(env.entry)
    assert entry is not None and entry["stage"] == "dehydrated"
    assert entry["identity"]["checkout_path"] == str(env.checkout)
    assert entry["git"]["head"] == env.head
    record = tracking.load_record(env.ledger)
    assert record.status == "active" and catalog.is_dehydrated(record)
    assert git_ops.classify_worktree(str(env.checkout), env.branch, fetch=False).state == git_ops.WorktreeState.DEHYDRATED

    restored = hydration.rehydrate(WT_ID, env.config)

    assert restored["state"] == "hydrated" and restored["head"] == env.head
    assert _git(env.checkout, "symbolic-ref", "HEAD") == f"refs/heads/{env.branch}"
    assert (env.checkout / "wip.txt").read_text(encoding="utf-8") == "wip\n"
    assert not (env.checkout / "build").exists()
    assert not env.entry.exists()
    assert not catalog.is_dehydrated(tracking.load_record(env.ledger))


@pytest.mark.parametrize("form", ["untracked", "modified", "staged"])
def test_dirty_checkout_refuses_without_writing_catalog(env: SimpleNamespace, form: str) -> None:
    if form == "untracked":
        (env.checkout / "new.txt").write_text("x", encoding="utf-8")
    else:
        (env.checkout / "a.txt").write_text("changed\n", encoding="utf-8")
        if form == "staged":
            _git(env.checkout, "add", "a.txt")
    with pytest.raises(hydration.HydrationRefused) as caught:
        hydration.dehydrate(WT_ID, env.config)
    assert caught.value.code == "dirty-checkout"
    assert env.checkout.exists() and not env.entry.exists()


@pytest.mark.parametrize("form,code", [("detached", "detached-head"), ("switched", "branch-mismatch")])
def test_wrong_head_refuses(env: SimpleNamespace, form: str, code: str) -> None:
    if form == "detached":
        _git(env.checkout, "checkout", "-q", "--detach")
    else:
        _git(env.checkout, "checkout", "-q", "-b", "other")
    with pytest.raises(hydration.HydrationRefused) as caught:
        hydration.dehydrate(WT_ID, env.config)
    assert caught.value.code == code and env.checkout.exists() and not env.entry.exists()


def test_checkout_local_agenda_hold_refuses(env: SimpleNamespace) -> None:
    (env.checkout / ".effort-agenda").mkdir()
    with pytest.raises(hydration.HydrationRefused) as caught:
        hydration.dehydrate(WT_ID, env.config)
    assert caught.value.code == "retained-data" and env.checkout.exists()


@pytest.mark.parametrize(("probes_ok", "active", "mux_live", "code"), [
    (True, True, False, "live-session"),
    (True, False, True, "live-session"),
    (False, True, False, "live-session"),
    (False, False, True, "live-session"),
    (False, False, False, "probes-unavailable"),
])
def test_live_session_refuses(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    probes_ok: bool, active: bool, mux_live: bool, code: str,
) -> None:
    detail = "mux presence: test observation unavailable"
    monkeypatch.setattr(
        sessions, "verify_worktree_active",
        lambda *_a, **_k: SimpleNamespace(
            probes_ok=probes_ok, active=active, mux_live=mux_live,
            unavailable_observations=[f" {detail} ", "", "   ", None],
        ),
    )
    with pytest.raises(hydration.HydrationRefused) as caught:
        hydration.dehydrate(WT_ID, env.config)
    assert caught.value.code == code and _registered(env) and not env.entry.exists()
    if code == "probes-unavailable":
        assert detail in str(caught.value)
        assert caught.value.to_dict()["observations"] == [detail]
        monkeypatch.setattr(cfg, "load_config", lambda: env.config)
        args = argparse.Namespace(command="dehydrate", worktree_id=WT_ID, plan=False, capabilities=False, json=True)
        assert cli.cmd_hydration(args) == 1
        payload = json.loads(capsys.readouterr().out)
        assert payload["code"] == code and payload["complete"] is False
        assert detail in payload["error"] and payload["observations"] == [detail]
    else:
        assert "observations" not in caught.value.to_dict()


def test_unavailable_liveness_without_details_refuses(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        sessions, "verify_worktree_active",
        lambda *_a, **_k: SimpleNamespace(probes_ok=False, active=False),
    )
    with pytest.raises(hydration.HydrationRefused) as caught:
        hydration.plan(WT_ID, env.config)
    assert caught.value.code == "probes-unavailable"
    assert "liveness probes are unavailable" in str(caught.value)
    assert "observations" not in caught.value.to_dict()


def test_uncovered_warm_server_refuses_dehydration(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:
    from agent_remote_driver import mux_inventory, mux_observation, mux_process_identity
    from agent_remote_driver import windows_mux_processes as native
    from agent_worktrees import reclaim

    monkeypatch.setattr(sessions, "verify_worktree_active", _REAL_LIVENESS)
    monkeypatch.setattr(cfg, "load_config", lambda: env.config)
    monkeypatch.setattr(procs, "checkout_retirement_blocker", lambda *_a, **_k: pytest.fail("checkout process probe"))
    monkeypatch.setattr(reclaim, "resolve_bound_copilots", lambda **_kw: [])
    monkeypatch.setattr(sessions, "platform", SimpleNamespace(system=lambda: "Windows"))
    root = tmp_path / "psmux"
    root.mkdir()
    monkeypatch.setenv("PSMUX_DATA_DIR", str(root.resolve()))
    monkeypatch.delenv("COPILOT_DRIVER_PSMUX_NAMESPACE", raising=False)
    processes = {101: "1001", 202: "2002", 303: "3003"}
    monkeypatch.setattr(native, "_processes", lambda: [(pid, "psmux.exe") for pid in processes])
    monkeypatch.setattr(mux_process_identity, "process_start_time", processes.get)
    commands = {
        101: "psmux.exe server -s wt-other",
        202: "psmux.exe server -s __warm__",
        303: r'"C:\Program Files\psmux.exe" server -s __warm__',
    }
    monkeypatch.setattr(mux_process_identity, "command_line", commands.__getitem__)
    for name, pid in (("wt-other", 101), ("__warm__", 202)):
        (root / f"{name}.pid").write_text(f"{pid}:{processes[pid]}", encoding="ascii")
        (root / f"{name}.port").write_text(str(10000 + pid), encoding="ascii")
        (root / f"{name}.key").write_text("a" * 16, encoding="ascii")
    registrations = {path.name: path.read_bytes() for path in root.iterdir()}

    def reply(port: int, _key: str, _deadline: float, query: bytes) -> str:
        name, clients, pid = {10101: ("wt-other", 1, 101), 10202: ("__warm__", 0, 202)}[port]
        identity = f"{name}:{clients}:{pid}"
        if query == mux_inventory._CLIENT_QUERY:
            return f"C\t{name}" if clients else ""
        return f"{identity}:$7:100" if query == mux_inventory._MEMBERSHIP_QUERY else identity

    monkeypatch.setattr(mux_inventory, "_reply", reply)
    monkeypatch.setattr(
        mux_observation, "_exchange",
        lambda *_a: "P\twt-other\t$7:100\t%2\t0\t1\tC:\\fixture\nC\twt-other\nI\twt-other\t$7:100\t%2\n",
    )
    other = replace(tracking.load_record(env.ledger), worktree_id="other")
    before = sessions.verify_worktree_active(other, strict=True)
    assert before.probes_ok and before.mux_live and before.mux_clients == 1
    parser = argparse.ArgumentParser()
    cli.add_parsers(parser.add_subparsers(dest="command", required=True))
    details = (
        "pid 303",
        "launched with 'server -s __warm__'",
        "another registered '__warm__' server is pid 202",
        "claimed session missing its registration",
        "inspect the process and its children",
    )
    for plan in (True, False):
        for as_json in (False, True):
            argv = ["dehydrate", WT_ID]
            if plan:
                argv.append("--plan")
            if as_json:
                argv.append("--json")
            assert cli.cmd_hydration(parser.parse_args(argv)) == 1
            output = capsys.readouterr()
            if as_json:
                payload = json.loads(output.out)
                assert payload["code"] == "probes-unavailable" and payload["complete"] is False
                assert all(detail in payload["error"] for detail in details)
                assert len(payload["observations"]) == 1
                assert all(detail in payload["observations"][0] for detail in details)
            else:
                assert "dehydrate refused (probes-unavailable)" in output.out
                assert all(detail in output.out for detail in details)
    assert _registered(env) and _git(env.checkout, "rev-parse", "HEAD") == env.head
    assert _git(env.checkout, "status", "--porcelain") == "" and not env.entry.exists()
    assert sessions.verify_worktree_active(other, strict=True) == before
    assert native.servers() == {101: "1001", 202: "2002", 303: "3003"}
    assert {path.name: path.read_bytes() for path in root.iterdir()} == registrations


def test_branch_survives_gc_while_dehydrated(env: SimpleNamespace) -> None:
    hydration.dehydrate(WT_ID, env.config)
    _git(env.anchor, "worktree", "prune")
    _git(env.anchor, "gc", "-q", "--prune=now")
    assert _git(env.anchor, "cat-file", "-t", env.head) == "commit"
    assert _git(env.anchor, "rev-parse", env.branch) == env.head
    assert hydration.rehydrate(WT_ID, env.config)["state"] == "hydrated"


def test_moved_branch_tip_is_a_conflict(env: SimpleNamespace) -> None:
    hydration.dehydrate(WT_ID, env.config)
    _git(env.anchor, "branch", "-f", env.branch, "main")
    with pytest.raises(hydration.HydrationRefused) as caught:
        hydration.rehydrate(WT_ID, env.config)
    assert caught.value.code == "branch-tip-conflict"
    assert not env.checkout.exists() and env.entry.exists()
    assert _git(env.anchor, "rev-parse", env.branch) != env.head


def test_occupied_destination_refuses(env: SimpleNamespace) -> None:
    hydration.dehydrate(WT_ID, env.config)
    env.checkout.mkdir()
    (env.checkout / "stray").write_text("x", encoding="utf-8")
    report = hydration.reconcile(WT_ID, env.config)
    assert report["state"] == "hold"
    with pytest.raises(hydration.HydrationRefused):
        hydration.rehydrate(WT_ID, env.config)
    assert (env.checkout / "stray").exists()


def _interrupt_before_remove(env: SimpleNamespace) -> None:
    """Leave the exact state a crash after the catalog write would leave."""
    snapshot = hydration._inspect(tracking.load_record(env.ledger), env.checkout, env.anchor)
    catalog.write_entry(env.entry, {
        "schema": catalog.SCHEMA, "schema_version": catalog.SCHEMA_VERSION, "operation_id": "op",
        "stage": catalog.STAGE_REMOVING, "prior_state": {},
        "identity": {
            "repo": "sample", "worktree_id": WT_ID, "checkout_path": str(env.checkout), "anchor": str(env.anchor),
        },
        "git": snapshot, "agency": {},
    })


def test_interrupted_dehydrate_with_checkout_present_rolls_back(env: SimpleNamespace) -> None:
    _interrupt_before_remove(env)
    assert git_ops.classify_worktree(str(env.checkout), env.branch, fetch=False).state != git_ops.WorktreeState.GONE
    report = hydration.reconcile(WT_ID, env.config)
    assert report["reconciled"] == "interrupted-dehydrate-rolled-back"
    assert env.checkout.exists() and not env.entry.exists()


def test_interrupted_dehydrate_after_removal_completes(env: SimpleNamespace) -> None:
    _interrupt_before_remove(env)
    _git(env.anchor, "worktree", "remove", str(env.checkout))
    report = hydration.reconcile(WT_ID, env.config)
    assert report["reconciled"] == "interrupted-dehydrate-completed"
    assert (catalog.read_entry(env.entry) or {})["stage"] == "dehydrated"


def test_interrupted_rehydrate_completes_without_removing_checkout(env: SimpleNamespace) -> None:
    hydration.dehydrate(WT_ID, env.config)
    entry = catalog.read_entry(env.entry) or {}
    entry["stage"] = catalog.STAGE_REHYDRATING
    catalog.write_entry(env.entry, entry)
    _git(env.anchor, "worktree", "add", "-q", str(env.checkout), env.branch)
    report = hydration.reconcile(WT_ID, env.config)
    assert report["reconciled"] == "interrupted-rehydrate-completed"
    assert env.checkout.exists() and not env.entry.exists()


def test_dehydrated_worktree_is_never_collectable(env: SimpleNamespace) -> None:
    from agent_worktrees import gc

    hydration.dehydrate(WT_ID, env.config)
    record = tracking.load_record(env.ledger)
    record.status = "finalized"
    info = git_ops.classify_worktree(str(env.checkout), env.branch, fetch=False)
    assert info.state == git_ops.WorktreeState.DEHYDRATED
    verdict = prune.assess(record, git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.GONE))
    assert verdict.safe is False and verdict.category == "dehydrated"
    disposition = prune.cleanup_disposition(record, info)
    assert disposition.cleanable is False and disposition.bucket == "dehydrated"
    assert env.entry.parent.is_dir()
    assert gc.find_orphans(env.config.default_repo, [str(env.anchor)], [str(env.checkout)]) == []
    managed = gc.classify_managed_worktree(
        worktree_id=WT_ID, kind="system", follow_up=False, status="finalized", git_state="dehydrated",
        has_live_mux=False, attached=False, has_live_session=False, idle_secs=1e9,
    )
    assert (managed.action, managed.reason) == ("skip", "dehydrated")


def test_cli_reports_structured_refusal(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
                                        capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(cfg, "load_config", lambda: env.config)
    (env.checkout / "new.txt").write_text("x", encoding="utf-8")
    args = SimpleNamespace(command="dehydrate", worktree_id=WT_ID, plan=False, capabilities=False, json=True)
    assert cli.cmd_hydration(args) == 1  # type: ignore[arg-type]
    payload = json.loads(capsys.readouterr().out)
    assert payload["code"] == "dirty-checkout" and payload["complete"] is False


def test_lost_tracking_recovers_a_held_record_until_released(env: SimpleNamespace) -> None:
    hydration.dehydrate(WT_ID, env.config)
    env.ledger.unlink()
    report = hydration.recover(env.config)
    assert [r["verdict"] for r in report["entries"]] == ["reconstructable"]
    assert not env.ledger.exists()
    applied = hydration.recover(env.config, apply=True)
    assert applied["entries"][0]["applied"] is True
    rebuilt = tracking.load_record(env.ledger)
    assert rebuilt.status == "complete" and catalog.is_dehydrated(rebuilt)
    assert (catalog.read_entry(env.entry) or {})["recovery_hold"]["reason"] == "relationships-unreconciled"
    with pytest.raises(hydration.HydrationRefused) as caught:
        hydration.rehydrate(WT_ID, env.config)
    assert caught.value.code == "recovery-hold" and env.entry.exists() and not env.checkout.exists()

    assert hydration.release_recovery_hold(WT_ID, env.config)["released"] is True
    assert hydration.rehydrate(WT_ID, env.config)["state"] == "hydrated"
    assert not env.entry.exists()


def test_recover_rechecks_ledger_absence_under_the_lock(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    hydration.dehydrate(WT_ID, env.config)
    original = env.ledger.read_bytes()
    env.ledger.unlink()
    locked = hydration._locked

    @contextmanager
    def racing(ledger: Path, root: Path) -> Iterator[None]:
        ledger.write_bytes(original)  # another owner recreated the ledger first
        with locked(ledger, root):
            yield

    monkeypatch.setattr(hydration, "_locked", racing)
    item = hydration.recover(env.config, apply=True)["entries"][0]
    assert item["verdict"] == "tracked" and item["applied"] is False
    assert env.ledger.read_bytes() == original
    assert "recovery_hold" not in (catalog.read_entry(env.entry) or {})


def test_contradictory_catalog_is_a_hold(env: SimpleNamespace) -> None:
    hydration.dehydrate(WT_ID, env.config)
    env.ledger.unlink()
    _git(env.anchor, "branch", "-f", env.branch, "main")
    report = hydration.recover(env.config, apply=True)
    assert [r["verdict"] for r in report["entries"]] == ["hold"] and not env.ledger.exists()


@pytest.mark.parametrize("field,value", [
    ("creation_nonce", "other-incarnation"), ("repo", "other"), ("anchor", "elsewhere"),
    ("checkout_path", "elsewhere"),
])
def test_catalog_identity_mismatch_is_a_hold(env: SimpleNamespace, field: str, value: str) -> None:
    hydration.dehydrate(WT_ID, env.config)
    entry = catalog.read_entry(env.entry) or {}
    entry["identity"][field] = str(env.checkout.parent / value) if field == "checkout_path" else value
    catalog.write_entry(env.entry, entry)
    assert hydration.reconcile(WT_ID, env.config)["state"] == "hold"
    with pytest.raises(hydration.HydrationRefused) as caught:
        hydration.rehydrate(WT_ID, env.config)
    assert caught.value.code == "hold" and not env.checkout.exists() and env.entry.exists()


def test_catalog_survives_a_worktree_root_change(env: SimpleNamespace, tmp_path: Path) -> None:
    hydration.dehydrate(WT_ID, env.config)
    moved = tmp_path / "new-root"
    moved.mkdir()
    env.config.default_repo.worktree_root = str(moved)
    assert hydration.reconcile(WT_ID, env.config)["state"] == "dehydrated"
    assert hydration.rehydrate(WT_ID, env.config)["state"] == "hydrated"
    assert env.checkout.exists() and not env.entry.exists()


_WORKTREE_CONFIG = (
    "[commit]\n\tgpgSign\n[core]\n\tbare = false\n\tsymlinks = \n"
    '[remote "origin"]\n\tfetch = +refs/heads/a:refs/remotes/origin/a\n'
    "\tfetch = +refs/heads/b:refs/remotes/origin/b\n"
)


def _write_worktree_config(env: SimpleNamespace) -> Path:
    _git(env.anchor, "config", "extensions.worktreeConfig", "true")
    path = Path(_git(env.checkout, "rev-parse", "--path-format=absolute", "--git-path", "config.worktree"))
    path.write_text(_WORKTREE_CONFIG, encoding="utf-8")
    return path


def _assert_worktree_config(env: SimpleNamespace) -> None:
    path = Path(_git(env.checkout, "rev-parse", "--path-format=absolute", "--git-path", "config.worktree"))
    assert path.read_text(encoding="utf-8") == _WORKTREE_CONFIG
    assert _git(env.checkout, "config", "--worktree", "--bool", "commit.gpgSign") == "true"
    assert _git(env.checkout, "config", "--worktree", "core.symlinks") == ""
    assert _git(env.checkout, "config", "--worktree", "--get-all", "remote.origin.fetch").splitlines() == [
        "+refs/heads/a:refs/remotes/origin/a", "+refs/heads/b:refs/remotes/origin/b",
    ]


def test_per_worktree_config_round_trips_exactly(env: SimpleNamespace) -> None:
    _write_worktree_config(env)
    hydration.dehydrate(WT_ID, env.config)
    entries = (catalog.read_entry(env.entry) or {})["git"]["worktree_config"]["entries"]
    assert ["commit.gpgsign", None] in entries and ["core.symlinks", ""] in entries
    hydration.rehydrate(WT_ID, env.config)
    _assert_worktree_config(env)


def test_interrupted_rehydrate_restores_per_worktree_config(env: SimpleNamespace) -> None:
    _write_worktree_config(env)
    hydration.dehydrate(WT_ID, env.config)
    entry = catalog.read_entry(env.entry) or {}
    entry["stage"] = catalog.STAGE_REHYDRATING
    catalog.write_entry(env.entry, entry)
    _git(env.anchor, "worktree", "add", "-q", str(env.checkout), env.branch)
    assert hydration.reconcile(WT_ID, env.config)["reconciled"] == "interrupted-rehydrate-completed"
    _assert_worktree_config(env)
    assert hydration.reconcile(WT_ID, env.config)["state"] == "hydrated"


def test_dehydrated_owner_keeps_its_claims(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import claimant, sweep

    env.config.machine = "fixture"
    monkeypatch.setattr(cfg, "load_config", lambda: env.config)
    monkeypatch.setattr(claimant, "_claimant_is_local", lambda *_a: True)
    monkeypatch.setattr(claimant, "_record_execution_conflicts", lambda *_a: False)
    ref = f"fixture/sample/{WT_ID}"
    hydration.dehydrate(WT_ID, env.config)

    assert claimant.local_claimant_alive(ref) is True  # outbound claims stay held
    assert sweep.gone_of(ref) is False
    env.ledger.unlink()  # a catalog-only recovery candidate is held too
    assert claimant.local_claimant_alive(ref) is True
    env.entry.unlink()
    assert claimant.local_claimant_alive(ref) is False


def test_dehydrated_child_is_not_a_settled_claim(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import sweep

    hydration.dehydrate(WT_ID, env.config)
    child = tracking.load_record(env.ledger)
    monkeypatch.setattr(sweep, "load_claim_child_record", lambda *_a: (child, True))
    monkeypatch.setattr(sweep, "child_branch_merged", lambda *_a: True)
    claim = SimpleNamespace(kind="worktree", ref=f"fixture/sample/{WT_ID}")
    assert sweep.safe_of(claim, env.config) is None  # type: ignore[arg-type]


def test_retained_branch_refuses_managed_moves_and_deletion(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import git_collab

    monkeypatch.setattr(cfg, "load_config", lambda: env.config)
    hydration.dehydrate(WT_ID, env.config)
    assert git_ops.delete_branch(env.branch, cwd=env.anchor, force=True) is False
    assert _git(env.anchor, "rev-parse", env.branch) == env.head

    entry = catalog.read_entry(env.entry) or {}
    entry["git"]["branch"] = "feature/shared"
    catalog.write_entry(env.entry, entry)
    _git(env.anchor, "branch", "feature/shared", env.head)
    monkeypatch.setattr(tracking, "resolve_worktree_path", lambda *_a: str(env.anchor))
    assert git_collab.manage_feature_branch("other", env.config, "shared") is False
    assert git_collab.merge_to_feature("other", env.config, "shared") is False
    assert _git(env.anchor, "rev-parse", "feature/shared") == env.head


def test_finalize_abandon_refuses_before_publishing(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_worktrees import claim_handoffs, execution_spaces, finalize, finalize_obligations, tracking_claims

    hydration.dehydrate(WT_ID, env.config)
    env.config.machine = "fixture"
    monkeypatch.setattr(claim_handoffs, "active_bundle_ids_for_source", lambda *_a: [])
    published: list[object] = []

    def publish(*a: object, **_k: object) -> bool:
        published.append(a)
        return True

    monkeypatch.setattr(execution_spaces, "require_record_mutation", lambda *_a: None)
    monkeypatch.setattr(tracking, "resolve_worktree_path", lambda *_a: str(env.checkout))
    monkeypatch.setattr(finalize_obligations, "assert_obligations_settled",
                        publish)
    monkeypatch.setattr(tracking_claims, "rehome_abandoned_obligations", publish)
    ok = finalize.validate_and_finalize(
        WT_ID, env.config, abandon=True, handoff_to="fixture/sample/successor",
    )
    assert ok is False and published == []
    assert "is dehydrated" in capsys.readouterr().out
    assert tracking.load_record(env.ledger).status == "active" and env.entry.exists()


def test_first_catalog_write_syncs_the_worktree_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import checkout_durability

    synced: list[Path] = []
    monkeypatch.setattr(checkout_durability, "directory", lambda path: synced.append(Path(path)))
    root = tmp_path / "root"
    root.mkdir()
    catalog.write_entry(catalog.entry_path(root, WT_ID), {
        "schema": catalog.SCHEMA, "schema_version": catalog.SCHEMA_VERSION, "operation_id": "op",
        "stage": catalog.STAGE_REMOVING, "prior_state": {},
        "identity": {"repo": "sample", "worktree_id": WT_ID, "checkout_path": str(root / WT_ID)},
        "git": {"branch": "b", "head": "0" * 40}, "agency": {},
    })
    assert synced[0] == root and catalog.catalog_dir(root) in synced


def test_non_string_stage_is_a_catalog_error() -> None:
    with pytest.raises(catalog.CatalogError):
        catalog.validate({
            "schema": catalog.SCHEMA, "schema_version": catalog.SCHEMA_VERSION, "operation_id": "op",
            "stage": ["dehydrated"], "identity": {"worktree_id": WT_ID, "checkout_path": "x"},
            "git": {"branch": "b", "head": "0" * 40},
        })


# --- second review: hidden index flags, admission, materialization, reservations, index cache ---


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_hidden_index_flags_refuse(env: SimpleNamespace, flag: str) -> None:
    _git(env.checkout, "update-index", flag, "wip.txt")
    (env.checkout / "wip.txt").write_bytes(b"hidden edit\n")
    assert _git(env.checkout, "status", "--porcelain") == ""  # git itself hides the edit
    with pytest.raises(hydration.HydrationRefused) as caught:
        hydration.dehydrate(WT_ID, env.config)
    assert caught.value.code == "hidden-index-flags" and "wip.txt" in caught.value.details["entries"]
    assert (env.checkout / "wip.txt").read_bytes() == b"hidden edit\n" and not env.entry.exists()


def _refuse(*_a: object, **_k: object) -> None:
    raise execution_spaces.ExecutionSpaceError("owned record has an unqualified owner reference")


@pytest.mark.parametrize("operation", ["plan", "dehydrate", "rehydrate", "reconcile", "release_recovery_hold"])
def test_mutation_admission_refuses_before_any_change(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, operation: str,
) -> None:
    if operation not in ("plan", "dehydrate"):
        hydration.dehydrate(WT_ID, env.config)
    before = env.entry.read_bytes() if env.entry.exists() else None
    monkeypatch.setattr(execution_spaces, "require_record_mutation", _refuse)
    with pytest.raises(hydration.HydrationRefused) as caught:
        getattr(hydration, operation)(WT_ID, env.config)
    assert caught.value.code == "mutation-refused"
    assert (env.entry.read_bytes() if env.entry.exists() else None) == before
    assert env.checkout.exists() is (operation in ("plan", "dehydrate"))


def test_plan_uses_read_only_mutation_admission_and_matches_apply_refusal(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_worktrees import retained_checkout

    seen: list[bool] = []

    def spy_admission(record: object, config: object, *, recover_receiving: bool = True) -> None:
        seen.append(recover_receiving)
        _REAL_ADMISSION(record, config, recover_receiving=recover_receiving)

    record = tracking.load_record(env.ledger)
    record.platform = detect_platform()
    record.status = "finalized"
    record.owner_ref = "fixture-host/other-project/parent-0001#session-1"
    tracking.save_record(record, env.ledger)
    monkeypatch.setattr(retained_checkout, "is_local", lambda *_a, **_k: True)
    monkeypatch.setattr(retained_checkout, "resolve_owner", lambda *_a, **_k: None)
    monkeypatch.setattr(execution_spaces, "require_record_mutation", spy_admission)
    monkeypatch.setattr(cfg, "load_config", lambda: env.config)

    with pytest.raises(hydration.HydrationRefused) as plan_caught:
        hydration.plan(WT_ID, env.config)
    assert plan_caught.value.code == "mutation-refused"
    assert "original receiving allocation or proven local parent" in str(plan_caught.value)
    assert seen == [False]
    assert env.checkout.exists() and not env.entry.exists()

    rc = cli.cmd_hydration(
        argparse.Namespace(command="dehydrate", worktree_id=WT_ID, plan=True, json=True, capabilities=False),
    )
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["code"] == "mutation-refused"
    assert payload["complete"] is False
    assert seen == [False, False]

    with pytest.raises(hydration.HydrationRefused) as apply_caught:
        hydration.dehydrate(WT_ID, env.config)
    assert apply_caught.value.code == "mutation-refused"
    assert seen == [False, False, True]


def test_plan_refuses_when_entry_lease_is_pending(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import checkout_hydration_auto as auto

    monkeypatch.setattr(auto, "entry_lease_pending", lambda _ledger: True)
    with pytest.raises(hydration.HydrationRefused) as caught:
        hydration.plan(WT_ID, env.config)
    assert caught.value.code == "entry-pending"
    assert env.checkout.exists() and not env.entry.exists()


def test_foreign_platform_record_is_refused_by_real_admission(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_load = hydration._load

    def foreign(ledger: Path) -> object:
        record = real_load(ledger)
        other = "linux" if detect_platform() != "linux" else "windows"
        record.platform = other
        record._reporting_context = SimpleNamespace(environment=other)
        return record

    monkeypatch.setattr(hydration, "_load", foreign)
    monkeypatch.setattr(execution_spaces, "require_record_mutation", _REAL_ADMISSION)
    with pytest.raises(hydration.HydrationRefused) as caught:
        hydration.dehydrate(WT_ID, env.config)
    assert caught.value.code == "mutation-refused" and "platform" in str(caught.value)
    assert env.checkout.exists() and not env.entry.exists()


def test_recover_applies_admission_before_rebuilding(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    hydration.dehydrate(WT_ID, env.config)
    env.ledger.unlink()
    monkeypatch.setattr(execution_spaces, "require_record_mutation", _refuse)
    item = hydration.recover(env.config, apply=True)["entries"][0]
    assert item["verdict"] == "hold" and item["applied"] is False
    assert not env.ledger.exists() and "recovery_hold" not in (catalog.read_entry(env.entry) or {})


def _crlf_fixture(env: SimpleNamespace) -> None:
    """Repo config keeps LF; the per-worktree config asks for CRLF on checkout."""
    _git(env.anchor, "config", "core.autocrlf", "false")
    (env.checkout / "lf.txt").write_bytes(b"one\ntwo\n")
    _git(env.checkout, "add", "lf.txt")
    _git(env.checkout, "commit", "-q", "-m", "lf")
    _git(env.anchor, "config", "extensions.worktreeConfig", "true")
    _git(env.checkout, "config", "--worktree", "core.autocrlf", "true")
    assert _git(env.checkout, "status", "--porcelain") == ""


def test_worktree_config_applies_before_files_materialize(env: SimpleNamespace) -> None:
    _crlf_fixture(env)
    hydration.dehydrate(WT_ID, env.config)
    hydration.rehydrate(WT_ID, env.config)
    assert (env.checkout / "lf.txt").read_bytes() == b"one\r\ntwo\r\n"
    assert _git(env.checkout, "status", "--porcelain") == "" and not env.entry.exists()


def _can_symlink(tmp: Path) -> bool:
    try:
        (tmp / "probe-link").symlink_to(tmp / "probe-target")
    except (OSError, NotImplementedError):
        return False
    (tmp / "probe-link").unlink()
    return True


def test_worktree_symlink_override_applies_on_rehydrate(env: SimpleNamespace, tmp_path: Path) -> None:
    if not _can_symlink(tmp_path):
        pytest.skip("platform cannot create symlinks")
    _git(env.anchor, "config", "core.symlinks", "true")
    _git(env.anchor, "config", "extensions.worktreeConfig", "true")
    _git(env.checkout, "config", "--worktree", "core.symlinks", "false")
    blob = subprocess.run(
        ["git", "hash-object", "-w", "--stdin"], cwd=env.checkout, input="a.txt", check=True,
        capture_output=True, text=True,
    ).stdout.strip()
    _git(env.checkout, "update-index", "--add", "--cacheinfo", f"120000,{blob},link")
    _git(env.checkout, "commit", "-q", "-m", "link")
    _git(env.checkout, "checkout", "--", "link")
    assert not (env.checkout / "link").is_symlink()
    hydration.dehydrate(WT_ID, env.config)
    hydration.rehydrate(WT_ID, env.config)
    link = env.checkout / "link"
    assert not link.is_symlink() and link.read_bytes() == b"a.txt"


@pytest.mark.parametrize("crash", ["_restore_worktree_config", "_materialize"])
def test_interrupted_no_checkout_rehydrate_is_completed_by_reconcile(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, crash: str,
) -> None:
    _crlf_fixture(env)
    hydration.dehydrate(WT_ID, env.config)

    def boom(*_a: object) -> None:
        raise RuntimeError("crash")

    with monkeypatch.context() as patch:
        patch.setattr(hydration, crash, boom)
        with pytest.raises(RuntimeError):
            hydration.rehydrate(WT_ID, env.config)
    assert [p.name for p in env.checkout.iterdir()] == [".git"] and env.entry.exists()
    assert (catalog.read_entry(env.entry) or {})["stage"] == catalog.STAGE_REHYDRATING
    report = hydration.reconcile(WT_ID, env.config)
    assert report["reconciled"] == "interrupted-rehydrate-completed"
    assert (env.checkout / "lf.txt").read_bytes() == b"one\r\ntwo\r\n"
    assert (env.checkout / "wip.txt").exists() and not env.entry.exists()


def test_unpopulated_checkout_with_stray_files_is_a_hold(env: SimpleNamespace) -> None:
    hydration.dehydrate(WT_ID, env.config)
    entry = catalog.read_entry(env.entry) or {}
    entry["stage"] = catalog.STAGE_REHYDRATING
    catalog.write_entry(env.entry, entry)
    _git(env.anchor, "worktree", "add", "-q", "--no-checkout", str(env.checkout), env.branch)
    (env.checkout / "a.txt").write_bytes(b"partial")
    assert hydration.reconcile(WT_ID, env.config)["state"] == "hold"
    assert env.entry.exists() and (env.checkout / "a.txt").read_bytes() == b"partial"


def test_partially_removed_checkout_is_not_rolled_back(env: SimpleNamespace) -> None:
    _interrupt_before_remove(env)
    (env.checkout / "wip.txt").unlink()  # removal stopped part-way
    assert hydration.reconcile(WT_ID, env.config)["state"] == "hold" and env.entry.exists()


def test_root_change_keeps_branch_reservation(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_worktrees import git_collab

    monkeypatch.setattr(cfg, "load_config", lambda: env.config)
    hydration.dehydrate(WT_ID, env.config)
    moved = tmp_path / "new-root"
    moved.mkdir()
    env.config.default_repo.worktree_root = str(moved)
    assert git_ops.delete_branch(env.branch, cwd=env.anchor, force=True) is False

    entry = catalog.read_entry(env.entry) or {}
    entry["git"]["branch"] = "feature/shared"
    catalog.write_entry(env.entry, entry)
    _git(env.anchor, "branch", "feature/shared", env.head)
    monkeypatch.setattr(tracking, "resolve_worktree_path", lambda *_a: str(env.anchor))
    assert git_collab.manage_feature_branch("other", env.config, "shared") is False
    assert _git(env.anchor, "rev-parse", "feature/shared") == env.head
    entry["git"]["branch"] = env.branch
    catalog.write_entry(env.entry, entry)
    assert hydration.rehydrate(WT_ID, env.config)["state"] == "hydrated"


def test_corrupt_entry_fails_closed_at_branch_mutation(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cfg, "load_config", lambda: env.config)
    hydration.dehydrate(WT_ID, env.config)
    _git(env.anchor, "branch", "unrelated", env.head)
    _git(env.anchor, "branch", "unrelated2", env.head)
    env.entry.write_bytes(b"{not json")
    # The ledger still names the retained branch, so only that branch is held.
    assert git_ops.delete_branch(env.branch, cwd=env.anchor, force=True) is False
    assert git_ops.delete_branch("unrelated", cwd=env.anchor, force=True) is True
    env.ledger.unlink()  # unknown reservation: every branch of the repository is held
    assert catalog.dehydrated_branch_holder(env.anchor, "unrelated2", env.config) is not None
    assert git_ops.delete_branch("unrelated2", cwd=env.anchor, force=True) is False
    assert _git(env.anchor, "rev-parse", env.branch) == env.head


def test_unreadable_entry_and_directory_fail_closed(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    hydration.dehydrate(WT_ID, env.config)
    env.ledger.unlink()

    def unreadable(_path: Path) -> dict[str, object] | None:
        raise catalog.CatalogError("dehydration catalog entry is unreadable: denied")

    with monkeypatch.context() as patch:
        patch.setattr(catalog, "read_entry", unreadable)
        assert catalog.dehydrated_branch_holder(env.anchor, "anything", env.config) is not None
        assert catalog.is_dehydrated_checkout(env.checkout)

    def denied(_directory: Path) -> object:
        raise PermissionError("denied")

    monkeypatch.setattr(catalog, "_signature", denied)
    assert catalog.dehydrated_branch_holder(env.anchor, "anything", env.config) is not None
    assert catalog.is_dehydrated_checkout(env.root / "some-other-worktree")


def test_observation_batches_parse_the_catalog_once(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    hydration.dehydrate(WT_ID, env.config)
    reads: list[Path] = []
    real = catalog.read_entry

    def counting(path: Path) -> dict[str, object] | None:
        reads.append(path)
        return real(path)

    monkeypatch.setattr(catalog, "read_entry", counting)
    others = [SimpleNamespace(worktree_id=f"other-{i}", worktree_path=str(env.root / f"other-{i}")) for i in range(20)]
    for _ in range(3):
        assert not any(catalog.is_dehydrated(record) for record in others)
    assert len(reads) == 1
    entry = real(env.entry) or {}
    entry["dehydrated_at"] = "changed"
    catalog.write_entry(env.entry, entry)
    assert catalog.is_dehydrated_checkout(env.checkout) and len(reads) == 2
    catalog.delete_entry(env.entry)
    assert not catalog.is_dehydrated_checkout(env.checkout)

def _real_admission_config(env: SimpleNamespace, root: Path) -> cfg.Config:
    return cfg.Config(
        srcroot=str(env.anchor.parent), machine="fixture", platform=detect_platform(),
        repo_name="sample",
        repos={"sample": cfg.RepoConfig(anchor=str(env.anchor), worktree_root=str(root))},
    )


def test_root_change_round_trip_passes_real_admission(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_worktrees import legacy_wsl_record_locality

    record = tracking.load_record(env.ledger)
    record.platform = detect_platform()
    tracking.save_record(record, env.ledger)
    monkeypatch.setattr(execution_spaces, "require_record_mutation", _REAL_ADMISSION)
    original = _real_admission_config(env, env.root)
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: original)
    monkeypatch.setattr(cfg, "load_project_config", lambda *_a, **_k: original)
    hydration.dehydrate(WT_ID, original)

    moved = tmp_path / "new-root"
    moved.mkdir()
    changed = _real_admission_config(env, moved)
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: changed)
    monkeypatch.setattr(cfg, "load_project_config", lambda *_a, **_k: changed)
    assert legacy_wsl_record_locality.record_namespace_matches(tracking.load_record(env.ledger), changed)

    assert hydration.reconcile(WT_ID, changed)["state"] == "dehydrated"
    restored = hydration.rehydrate(WT_ID, changed)
    assert restored["state"] == "hydrated" and restored["head"] == env.head
    assert (env.checkout / "wip.txt").read_text(encoding="utf-8") == "wip\n"
    assert not env.entry.exists()


@pytest.mark.parametrize("field", ["creation_nonce", "branch", "anchor", "checkout_path", "repo"])
def test_mismatched_placement_evidence_is_refused_by_real_admission(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, field: str,
) -> None:
    from agent_worktrees import legacy_wsl_record_locality

    record = tracking.load_record(env.ledger)
    record.platform = detect_platform()
    tracking.save_record(record, env.ledger)
    hydration.dehydrate(WT_ID, env.config)
    entry = catalog.read_entry(env.entry) or {}
    section = entry["git"] if field == "branch" else entry["identity"]
    section[field] = str(tmp_path / "foreign") if field in ("anchor", "checkout_path") else "foreign"
    catalog.write_entry(env.entry, entry)
    moved = tmp_path / "new-root"
    moved.mkdir()
    changed = _real_admission_config(env, moved)
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: changed)
    monkeypatch.setattr(cfg, "load_project_config", lambda *_a, **_k: changed)
    monkeypatch.setattr(execution_spaces, "require_record_mutation", _REAL_ADMISSION)
    assert not legacy_wsl_record_locality.record_namespace_matches(tracking.load_record(env.ledger), changed)
    before = env.entry.read_bytes()
    with pytest.raises(hydration.HydrationRefused) as caught:
        hydration.rehydrate(WT_ID, changed)
    assert caught.value.code == "mutation-refused"
    assert env.entry.read_bytes() == before and not env.checkout.exists()

def test_sequencer_state_refuses(env: SimpleNamespace) -> None:
    for name in ("x.txt", "y.txt"):
        _git(env.anchor, "checkout", "-q", "-b", f"pick-{name}", "main")
        (env.anchor / name).write_text("theirs\n", encoding="utf-8")
        _git(env.anchor, "add", name)
        _git(env.anchor, "commit", "-q", "-m", name)
    _git(env.anchor, "checkout", "-q", "main")
    (env.checkout / "x.txt").write_text("ours\n", encoding="utf-8")
    _git(env.checkout, "add", "x.txt")
    _git(env.checkout, "commit", "-q", "-m", "ours")
    subprocess.run(["git", "cherry-pick", "pick-x.txt", "pick-y.txt"], cwd=env.checkout, capture_output=True)
    (env.checkout / "x.txt").write_text("ours\n", encoding="utf-8")
    _git(env.checkout, "add", "x.txt")
    _git(env.checkout, "-c", "core.editor=true", "commit", "-q", "--allow-empty", "--no-edit")
    sequencer = Path(_git(env.checkout, "rev-parse", "--path-format=absolute", "--git-path", "sequencer"))
    assert sequencer.exists() and _git(env.checkout, "status", "--porcelain") == ""
    with pytest.raises(hydration.HydrationRefused) as caught:
        hydration.dehydrate(WT_ID, env.config)
    assert caught.value.code == "operation-in-progress" and env.checkout.exists() and not env.entry.exists()


@pytest.mark.parametrize("corrupt", [
    "config-not-dict", "config-bad-base64", "config-bad-entries", "config-bad-entry-shape",
    "head", "branch", "relative-checkout", "operation-id", "prior-state",
])
def test_malformed_snapshot_is_a_hold_not_a_traceback(env: SimpleNamespace, corrupt: str) -> None:
    hydration.dehydrate(WT_ID, env.config)
    entry = catalog.read_entry(env.entry) or {}
    git, identity = entry["git"], entry["identity"]
    good_config = {"file_b64": "", "entries": []}
    mutation: dict[str, Callable[[], None]] = {
        "config-not-dict": lambda: git.update(worktree_config=["x"]),
        "config-bad-base64": lambda: git.update(worktree_config={**good_config, "file_b64": "!!notbase64"}),
        "config-bad-entries": lambda: git.update(worktree_config={**good_config, "entries": "core.x"}),
        "config-bad-entry-shape": lambda: git.update(worktree_config={**good_config, "entries": [["", 1]]}),
        "head": lambda: git.update(head="HEAD~1"),
        "branch": lambda: git.update(branch="-x"),
        "relative-checkout": lambda: identity.update(checkout_path="relative/path"),
        "operation-id": lambda: entry.update(operation_id=5),
        "prior-state": lambda: entry.update(prior_state="x"),
    }
    mutation[corrupt]()
    with pytest.raises(catalog.CatalogError):
        catalog.validate(entry)
    env.entry.write_text(json.dumps(entry), encoding="utf-8")
    assert hydration.reconcile(WT_ID, env.config)["state"] == "hold"
    with pytest.raises(hydration.HydrationRefused) as caught:
        hydration.rehydrate(WT_ID, env.config)
    assert caught.value.code == "hold" and not env.checkout.exists() and env.entry.exists()


def _setup_paired_knowledge(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> SimpleNamespace:
    from agent_worktrees import checkout_hydration_auto as auto

    k_anchor = tmp_path / "k-anchor"
    k_anchor.mkdir()
    _git(k_anchor, "init", "-q", "-b", "main")
    _git(k_anchor, "config", "user.email", "test@example.com")
    _git(k_anchor, "config", "user.name", "Test")
    (k_anchor / "README.md").write_text("knowledge\n", encoding="utf-8")
    _git(k_anchor, "add", "README.md")
    _git(k_anchor, "commit", "-q", "-m", "init")
    k_root = tmp_path / "k-worktrees"
    k_root.mkdir()
    k_id = f"{WT_ID}-k"
    k_checkout = k_root / k_id
    k_branch = f"worktree/{k_id}"
    _git(k_anchor, "worktree", "add", "-q", "-b", k_branch, str(k_checkout), "main")
    h_config = _real_admission_config(env, env.root)
    k_config = cfg.Config(
        srcroot=str(tmp_path),
        machine="fixture",
        platform=detect_platform(),
        repo_name="knowledge",
        repos={"knowledge": cfg.RepoConfig(anchor=str(k_anchor), worktree_root=str(k_root))},
    )
    k_project = tmp_path / "k-project"
    k_tracking = k_project / "worktrees"
    k_tracking.mkdir(parents=True)
    k_ledger = k_tracking / f"{k_id}.yaml"
    h_rec = tracking.load_record(env.ledger)
    machine = h_rec.execution_machine or "fixture"
    h_rec.platform = detect_platform()
    h_rec.pair_id = WT_ID
    h_rec.pair_role = "harness"
    h_rec.pair_kind = "worktree"
    # Historical machine label on pair_ref verifies machine-rename locality via local_pair_subjects.
    h_rec.pair_ref = f"legacy-host/knowledge/{k_id}"
    h_rec.machine = machine
    tracking.save_record(h_rec, env.ledger)
    k_rec = tracking.WorktreeRecord(
        worktree_id=k_id,
        repo="knowledge",
        branch=k_branch,
        worktree_path=str(k_checkout),
        machine=machine,
        platform=detect_platform(),
        started_at=h_rec.started_at,
        last_resumed_at=h_rec.last_resumed_at,
        resume_count=0,
        title="knowledge sibling",
        status="active",
        completed_at=None,
        creation_nonce="k-nonce-1",
        pair_id=WT_ID,
        pair_role="knowledge",
        pair_kind="worktree",
        pair_ref=f"legacy-host/sample/{WT_ID}",
    )
    tracking.save_record(k_rec, k_ledger)

    orig_tracking_dir = cfg.tracking_dir
    orig_project_dir = cfg.project_dir
    monkeypatch.setattr(
        cfg,
        "tracking_dir",
        lambda repo_name=None: k_tracking if repo_name == "knowledge" else orig_tracking_dir(repo_name),
    )
    monkeypatch.setattr(
        cfg,
        "project_dir",
        lambda repo_name=None: k_project if repo_name == "knowledge" else orig_project_dir(repo_name),
    )
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: h_config)
    monkeypatch.setattr(
        cfg,
        "load_project_config",
        lambda project, **_k: k_config if project == "knowledge" else h_config,
    )
    monkeypatch.setattr(
        execution_spaces,
        "project_record_config",
        lambda rec, **_k: k_config if rec.repo == "knowledge" else h_config,
    )
    policy_modes = {"sample": auto.MODE_MANUAL, "knowledge": auto.MODE_MANUAL}
    monkeypatch.setattr(auto, "policy_mode", lambda repo_name=None: policy_modes[repo_name or "sample"])
    return SimpleNamespace(
        k_id=k_id, k_checkout=k_checkout, k_ledger=k_ledger, k_config=k_config, h_config=h_config,
        h_rec=h_rec, machine=machine, policy_modes=policy_modes,
    )


def test_paired_dehydrate_plan_enforces_policy_and_serializers_export_pair_ref(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Provider serializers emit pair_ref, capabilities advertise paired hydration, and
    --plan enforces --automatic and --paired admission checks read-only."""
    import argparse

    from agent_worktrees import __main__ as main_mod
    from agent_worktrees import checkout_hydration_auto as auto
    from agent_worktrees import creation_reconcile

    pair = _setup_paired_knowledge(env, monkeypatch, tmp_path)
    proj_dict = creation_reconcile._worktree_projection(pair.h_rec)
    list_dict = main_mod._worktree_to_dict(pair.h_rec)
    assert proj_dict["pair_ref"] == f"legacy-host/knowledge/{pair.k_id}" and proj_dict["machine"] == pair.machine
    assert list_dict["pair_ref"] == f"legacy-host/knowledge/{pair.k_id}" and list_dict["machine"] == pair.machine

    parser = argparse.ArgumentParser()
    cli.add_parsers(parser.add_subparsers(dest="command", required=True))

    assert cli.cmd_hydration(parser.parse_args(["dehydrate", "--capabilities", "--json"])) == 0
    caps = json.loads(capsys.readouterr().out)
    assert caps["automatic_paired_dehydrate"] is True and caps["paired_rehydrate"] is True

    # --plan enforces --automatic on both harness and companion projects.
    assert cli.cmd_hydration(parser.parse_args(["dehydrate", WT_ID, "--automatic", "--paired", "--plan", "--json"])) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "policy-manual"
    pair.policy_modes["sample"] = auto.MODE_AUTOMATIC
    assert cli.cmd_hydration(parser.parse_args(["dehydrate", WT_ID, "--automatic", "--paired", "--plan", "--json"])) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "policy-manual"

    # --plan refuses dirty companion without modifying either checkout.
    pair.policy_modes["knowledge"] = auto.MODE_AUTOMATIC
    (pair.k_checkout / "dirty.txt").write_text("untracked\n", encoding="utf-8")
    assert cli.cmd_hydration(parser.parse_args(["dehydrate", WT_ID, "--automatic", "--paired", "--plan", "--json"])) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "dirty-checkout"
    assert env.checkout.exists() and pair.k_checkout.exists()
    (pair.k_checkout / "dirty.txt").unlink()

    assert cli.cmd_hydration(parser.parse_args(["dehydrate", WT_ID, "--automatic", "--paired", "--plan", "--json"])) == 0
    plan_out = json.loads(capsys.readouterr().out)
    assert plan_out["admissible"] is True and plan_out["paired"]["admissible"] is True
    assert env.checkout.exists() and pair.k_checkout.exists()


def test_paired_dehydrate_locks_both_members_retries_idempotently_and_rehydrates_paired(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Paired dehydration holds both members' guards across companion removal, retries
    partial/already-dehydrated pairs idempotently, and restores pairs via rehydrate --paired."""
    import argparse
    import contextlib
    from typing import Any

    from agent_worktrees import checkout_hydration_auto as auto
    from agent_worktrees import launch_admission, worktree_lifecycle

    pair = _setup_paired_knowledge(env, monkeypatch, tmp_path)
    pair.policy_modes["sample"] = auto.MODE_AUTOMATIC
    pair.policy_modes["knowledge"] = auto.MODE_AUTOMATIC

    parser = argparse.ArgumentParser()
    cli.add_parsers(parser.add_subparsers(dest="command", required=True))

    active_lifecycle: set[Path] = set()
    active_admission: set[Path] = set()
    observed_during_companion: list[tuple[bool, bool]] = []
    real_lc = worktree_lifecycle.guard
    real_la = launch_admission.guard
    real_dehydrate_locked = hydration._dehydrate_locked

    @contextlib.contextmanager
    def _spy_lc(ledger: Path) -> Iterator[None]:
        active_lifecycle.add(ledger.resolve())
        try:
            with real_lc(ledger):
                yield
        finally:
            active_lifecycle.discard(ledger.resolve())

    @contextlib.contextmanager
    def _spy_la(ledger: Path) -> Iterator[None]:
        active_admission.add(ledger.resolve())
        try:
            with real_la(ledger):
                yield
        finally:
            active_admission.discard(ledger.resolve())

    fail_harness_once = [True]

    def _spy_dehydrate(wt_id: str, config: Any, **kw: Any) -> dict[str, Any]:
        if wt_id == pair.k_id:
            observed_during_companion.append((
                env.ledger.resolve() in active_lifecycle,
                env.ledger.resolve() in active_admission,
            ))
        if wt_id == WT_ID and fail_harness_once[0]:
            fail_harness_once[0] = False
            raise hydration.HydrationRefused("remove-failed", "simulated interruption")
        return real_dehydrate_locked(wt_id, config, **kw)

    monkeypatch.setattr(worktree_lifecycle, "guard", _spy_lc)
    monkeypatch.setattr(launch_admission, "guard", _spy_la)
    monkeypatch.setattr(hydration, "_dehydrate_locked", _spy_dehydrate)

    # Partial completion: companion removed while harness guards held; harness removal interrupted.
    assert cli.cmd_hydration(parser.parse_args(["dehydrate", WT_ID, "--automatic", "--paired", "--json"])) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "remove-failed"
    assert not pair.k_checkout.exists() and env.checkout.exists()
    assert observed_during_companion == [(True, True)]

    # Retry succeeds even though companion is already dehydrated.
    assert cli.cmd_hydration(parser.parse_args(["dehydrate", WT_ID, "--automatic", "--paired", "--json"])) == 0
    retry_out = json.loads(capsys.readouterr().out)
    assert retry_out["complete"] is True and retry_out["paired"]["already"] is True
    assert not env.checkout.exists() and not pair.k_checkout.exists()

    # Repeated call and --plan on already-dehydrated pair both succeed idempotently.
    assert cli.cmd_hydration(parser.parse_args(["dehydrate", WT_ID, "--automatic", "--paired", "--plan", "--json"])) == 0
    plan_dehyd = json.loads(capsys.readouterr().out)
    assert plan_dehyd["already"] is True and plan_dehyd["paired"]["already"] is True
    assert cli.cmd_hydration(parser.parse_args(["dehydrate", WT_ID, "--automatic", "--paired", "--json"])) == 0
    repeat_out = json.loads(capsys.readouterr().out)
    assert repeat_out["already"] is True and repeat_out["paired"]["already"] is True


def test_rehydrate_paired_restores_both_members_and_prepares_pair(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """`rehydrate <harness> --paired --json` restores both checkouts and runs pair preparation."""
    import argparse

    from agent_worktrees import checkout_hydration_auto as auto

    pair = _setup_paired_knowledge(env, monkeypatch, tmp_path)
    pair.policy_modes["sample"] = auto.MODE_AUTOMATIC
    pair.policy_modes["knowledge"] = auto.MODE_AUTOMATIC
    parser = argparse.ArgumentParser()
    cli.add_parsers(parser.add_subparsers(dest="command", required=True))

    assert cli.cmd_hydration(parser.parse_args(["dehydrate", WT_ID, "--automatic", "--paired", "--json"])) == 0
    capsys.readouterr()
    assert not env.checkout.exists() and not pair.k_checkout.exists()

    prepared_calls: list[str] = []
    monkeypatch.setattr(auto, "_prepare_pair", lambda rec, _cfg: prepared_calls.append(rec.worktree_id))
    assert cli.cmd_hydration(parser.parse_args(["rehydrate", WT_ID, "--paired", "--json"])) == 0
    reh_out = json.loads(capsys.readouterr().out)
    assert reh_out["complete"] is True and reh_out["paired"] is True
    assert env.checkout.exists() and pair.k_checkout.exists()
    assert prepared_calls == [WT_ID]


@pytest.mark.parametrize("paired", [False, True])
def test_completed_entry_during_automatic_cli_dehydrate_supersedes_it(
    env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    paired: bool,
) -> None:
    """An entry that finishes and releases its lease before catalog publication supersedes
    both unpaired and paired `dehydrate --automatic` CLI calls."""
    import argparse
    from typing import Any

    from agent_worktrees import checkout_hydration_auto as auto

    if paired:
        pair = _setup_paired_knowledge(env, monkeypatch, tmp_path)
        pair.policy_modes["sample"] = auto.MODE_AUTOMATIC
        pair.policy_modes["knowledge"] = auto.MODE_AUTOMATIC
    else:
        monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: env.config)
        monkeypatch.setattr(auto, "policy_mode", lambda *_a, **_k: auto.MODE_AUTOMATIC)

    real_write = catalog.write_entry
    entered_once = [False]

    def _enter_then_write(path: Path, data: dict[str, Any]) -> None:
        if data.get("stage") == catalog.STAGE_REMOVING and not entered_once[0]:
            entered_once[0] = True
            # Entry finishes, withdraws the candidate generation, and releases its lease!
            assert auto.entry_refusal(tracking.load_record(env.ledger), env.config) is None
            assert not auto.entry_lease_pending(env.ledger)
        real_write(path, data)

    monkeypatch.setattr(catalog, "write_entry", _enter_then_write)
    parser = argparse.ArgumentParser()
    cli.add_parsers(parser.add_subparsers(dest="command", required=True))
    argv = ["dehydrate", WT_ID, "--automatic", "--json"]
    if paired:
        argv.insert(3, "--paired")
    assert cli.cmd_hydration(parser.parse_args(argv)) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["code"] == "superseded"
    assert env.checkout.exists() and not env.entry.exists()
    if paired:
        assert pair.k_checkout.exists()


def test_direct_automatic_marker_is_invisible_to_pending_scan_and_cleans_up_on_partial_arm(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Direct CLI automatic generation markers never enter pending scans and clean up on partial arm failure."""
    import argparse
    from typing import Any

    from agent_worktrees import checkout_hydration_auto as auto

    pair = _setup_paired_knowledge(env, monkeypatch, tmp_path)
    pair.policy_modes["sample"] = auto.MODE_AUTOMATIC
    pair.policy_modes["knowledge"] = auto.MODE_AUTOMATIC
    # Make companion dirty so paired dehydrate refuses; a concurrent pending scan must NOT
    # see the direct generation marker or dehydrate the harness alone!
    (pair.k_checkout / "dirty.txt").write_text("untracked\n", encoding="utf-8")

    real_arm = auto.arm_automatic_generation
    arm_calls: list[Path] = []

    def _spy_arm(ledger: Path, **kw: Any) -> tuple[Path, str]:
        res = real_arm(ledger, **kw)
        arm_calls.append(res[0])
        if len(arm_calls) == 1:
            # Concurrent pending scan while direct marker is armed must see zero candidates!
            assert auto._candidates(pair.h_config) == []
            assert auto.run_pending(pair.h_config)["candidates"] == []
            assert env.checkout.exists()
        elif len(arm_calls) == 2:
            # Simulate failure arming the second marker: first marker MUST be cleaned up!
            raise hydration.HydrationRefused("busy", "simulated second arm failure")
        return res

    monkeypatch.setattr(auto, "arm_automatic_generation", _spy_arm)
    parser = argparse.ArgumentParser()
    cli.add_parsers(parser.add_subparsers(dest="command", required=True))
    assert cli.cmd_hydration(parser.parse_args(["dehydrate", WT_ID, "--automatic", "--paired", "--json"])) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "busy"
    assert len(arm_calls) == 2
    assert not arm_calls[0].exists() and env.checkout.exists() and pair.k_checkout.exists()


@pytest.mark.parametrize("paired", [False, True])
def test_entry_completion_before_automatic_marker_publication_supersedes_it(
    env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    paired: bool,
) -> None:
    """An entry that finishes before marker publication (with its lease already released)
    supersedes automatic CLI dehydration until a subsequent exit parks a new generation."""
    import argparse

    from agent_worktrees import checkout_hydration_auto as auto

    if paired:
        pair = _setup_paired_knowledge(env, monkeypatch, tmp_path)
        pair.policy_modes["sample"] = auto.MODE_AUTOMATIC
        pair.policy_modes["knowledge"] = auto.MODE_AUTOMATIC
    else:
        monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: env.config)
        monkeypatch.setattr(auto, "policy_mode", lambda *_a, **_k: auto.MODE_AUTOMATIC)

    parser = argparse.ArgumentParser()
    cli.add_parsers(parser.add_subparsers(dest="command", required=True))
    argv = ["dehydrate", WT_ID, "--automatic", "--json"]
    if paired:
        argv.insert(3, "--paired")

    # 1. Entry runs and COMPLETES (releasing its lease) BEFORE `dehydrate --automatic` starts.
    prior_gen = auto.current_entry_generation(env.ledger)
    assert auto.entry_refusal(tracking.load_record(env.ledger), env.config) is None
    assert not auto.entry_lease_pending(env.ledger)
    assert auto.current_entry_generation(env.ledger) != prior_gen

    # Both --plan and execution MUST refuse with `superseded` and keep checkouts intact.
    assert cli.cmd_hydration(parser.parse_args([*argv, "--plan"])) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "superseded"
    assert cli.cmd_hydration(parser.parse_args(argv)) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "superseded"
    assert env.checkout.exists() and not env.entry.exists()
    if paired:
        assert pair.k_checkout.exists()

    # 2. Even if the entry window expires, binding to the pre-entry generation still refuses!
    entry_file = auto._state_dir(env.ledger) / auto.ENTRY_STATE
    entry_data = json.loads(entry_file.read_text(encoding="utf-8"))
    entry_data["at"] = float(entry_data["at"]) - (auto.ENTRY_LEASE_TTL + 60.0)
    entry_file.write_text(json.dumps(entry_data), encoding="utf-8")
    with pytest.raises(hydration.HydrationRefused) as exc_info:
        auto.arm_automatic_generation(env.ledger, expected_generation=prior_gen)
    assert exc_info.value.code == "superseded"

    # 3. Once the launched session exits (`note_exit`), the parked generation allows dehydration.
    assert auto.note_exit(tracking.load_record(env.ledger), env.config) is True
    if paired:
        assert auto.note_exit(tracking.load_record(pair.k_ledger), pair.k_config) is True
    assert cli.cmd_hydration(parser.parse_args(argv)) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["complete"] is True and not env.checkout.exists()
    if paired:
        assert out["paired"]["complete"] is True and not pair.k_checkout.exists()


def test_paired_dehydrate_refuses_broken_pair_ref_and_rehydrate_verifies_checkout_exists(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Unresolved declared pairs never fall through to single-worktree dehydration, and
    rehydrate --paired refuses when a checkout is missing without a catalog entry."""
    import argparse
    import shutil

    from agent_worktrees import checkout_hydration_auto as auto

    pair = _setup_paired_knowledge(env, monkeypatch, tmp_path)
    pair.policy_modes["sample"] = auto.MODE_AUTOMATIC
    pair.policy_modes["knowledge"] = auto.MODE_AUTOMATIC
    parser = argparse.ArgumentParser()
    cli.add_parsers(parser.add_subparsers(dest="command", required=True))

    # 1. Missing companion checkout without any catalog entry -> rehydrate --paired MUST refuse!
    shutil.rmtree(pair.k_checkout)
    assert cli.cmd_hydration(parser.parse_args(["rehydrate", WT_ID, "--paired", "--json"])) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "missing-checkout"
    pair.k_checkout.mkdir()

    # Missing primary checkout without any catalog entry -> rehydrate --paired MUST refuse!
    shutil.rmtree(env.checkout)
    assert cli.cmd_hydration(parser.parse_args(["rehydrate", WT_ID, "--paired", "--json"])) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "missing-checkout"
    env.checkout.mkdir()

    # 2. Declared worktree pair with missing/malformed pair_ref refuses both --plan and execution!
    raw_yaml = "\n".join(
        line for line in env.ledger.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("pair_ref:")
    ) + "\n"
    env.ledger.write_text(raw_yaml, encoding="utf-8")
    assert cli.cmd_hydration(parser.parse_args(["dehydrate", WT_ID, "--automatic", "--paired", "--plan", "--json"])) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "pair-mismatch"
    assert cli.cmd_hydration(parser.parse_args(["dehydrate", WT_ID, "--automatic", "--paired", "--json"])) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "pair-mismatch"
    assert env.checkout.exists()
