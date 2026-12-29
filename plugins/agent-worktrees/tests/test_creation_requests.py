"""Caller creation identity is independent of transport and attempt identity."""

from concurrent.futures import ThreadPoolExecutor
from collections.abc import Callable
import json
import os
import sqlite3
from pathlib import Path
import subprocess
import sys
from threading import Event
import time
from types import SimpleNamespace
from typing import Any, NoReturn, cast

import pytest
from agent_procutil import no_window_kwargs
from machine_transport import detect_platform

from agent_worktrees import creation_requests as requests
from agent_worktrees import config as cfg, git_ops, tracking, worktree_creation
from agent_worktrees.codename_config import CodenameConfig

Reserve = Callable[[dict[str, Any]], None]
Allocator = Callable[[Reserve], dict[str, Any]]
Allocation = tuple[cfg.Config, dict[str, Any], Allocator, list[dict[str, str]], Path]


@pytest.fixture
def allocation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Allocation:
    records = tmp_path / "state" / "worktrees"
    records.mkdir(parents=True)
    monkeypatch.setattr(cfg, "tracking_dir", lambda _name=None: records)
    config = cfg.Config(
        srcroot=str(tmp_path), machine="test", platform=detect_platform(), repo_name="worker",
    )
    facts: dict[str, Any] = {"project": "worker", "anchor": str(tmp_path / "anchor")}
    calls: list[dict[str, str]] = []

    def allocate(reserve: Reserve) -> dict[str, Any]:
        worktree = {
            "id": f"generated-{len(calls)}", "repo": "worker",
            "path": str(tmp_path / f"checkout-{len(calls)}"),
            "branch": f"worktree/generated-{len(calls)}",
        }
        reserve(worktree)
        calls.append(worktree)
        Path(worktree["path"]).mkdir()
        (records / f"{worktree['id']}.yaml").write_text(json.dumps({
            "worktree_id": worktree["id"], "repo": worktree["repo"],
            "worktree_path": worktree["path"], "branch": worktree["branch"],
            "status": "active", "creation_nonce": f"nonce-{worktree['id']}",
        }))
        return {"worktree": worktree}

    return config, facts, allocate, calls, records


@pytest.mark.guard
def test_completed_creation_replays_original_generated_identity(allocation: Allocation) -> None:
    config, facts, allocate, calls, _ = allocation
    first = requests.create(config, "logical:1", facts, allocate)
    second = requests.create(config, "logical:1", facts, allocate)
    assert first["worktree"] == second["worktree"]
    assert first["worktree"]["id"] != "logical:1"
    assert second["creation"]["replayed"] is True
    assert len(calls) == 1
    replacement = requests.create(config, "logical:2", facts, allocate)
    assert replacement["worktree"]["id"] != first["worktree"]["id"]
    assert len(calls) == 2


def test_creation_insert_tolerates_additive_journal_columns(allocation: Allocation) -> None:
    config, facts, allocate, calls, records = allocation
    journal = records.parent / "workspace-creation.sqlite3"
    with sqlite3.connect(journal) as connection:
        connection.execute(
            "CREATE TABLE creations ("
            "key_digest TEXT PRIMARY KEY, version INTEGER NOT NULL, facts TEXT NOT NULL, "
            "status TEXT NOT NULL, worktree TEXT, owner_pid INTEGER, owner_birth TEXT)"
        )

    created = requests.create(config, "logical:additive-schema", facts, allocate)

    assert created["creation"]["status"] == "complete"
    assert len(calls) == 1
    with sqlite3.connect(journal) as connection:
        assert connection.execute(
            "SELECT owner_pid, owner_birth FROM creations"
        ).fetchone() == (None, None)


@pytest.mark.guard
def test_distinct_creation_key_preserves_finalized_predecessor_and_replays_replacement(
    allocation: Allocation,
) -> None:
    config, facts, allocate, calls, records = allocation
    first = requests.create(config, "logical:1", facts, allocate)
    path = records / f"{first['worktree']['id']}.yaml"
    record = tracking.load_record(path)
    record.status = "finalized"
    tracking.save_record(record, path)
    with pytest.raises(requests.CreationRequestFailure) as caught:
        requests.create(config, "logical:1", facts, allocate)
    assert caught.value.status == "terminal" and len(calls) == 1
    replacement = requests.create(config, "logical:2", facts, allocate)
    replay = requests.create(config, "logical:2", facts, allocate)
    assert replacement["worktree"] == replay["worktree"] != first["worktree"]
    assert replay["creation"]["replayed"] is True and len(calls) == 2
    assert tracking.load_record(path).status == "finalized"
    assert Path(first["worktree"]["path"]).is_dir()


@pytest.mark.guard
def test_concurrent_creation_reports_pending_without_another_effect(allocation: Allocation) -> None:
    config, facts, allocate, calls, _ = allocation
    entered, finish = Event(), Event()

    def slow(reserve: Reserve) -> dict[str, Any]:
        entered.set()
        assert finish.wait(5)
        return allocate(reserve)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(requests.create, config, "logical", facts, slow)
        assert entered.wait(5)
        try:
            with pytest.raises(requests.CreationRequestFailure) as caught:
                requests.create(config, "logical", facts, allocate)
            assert caught.value.status == "pending"
            assert calls == []
        finally:
            finish.set()
        assert future.result()["creation"]["status"] == "complete"
    assert len(calls) == 1


@pytest.mark.guard
def test_interrupted_effect_preserves_original_recovery_identity(allocation: Allocation) -> None:
    config, facts, allocate, calls, _ = allocation

    def interrupted(reserve: Reserve) -> NoReturn:
        allocate(reserve)
        raise OSError("lost allocation completion")

    with pytest.raises(OSError, match="lost allocation"):
        requests.create(config, "logical", facts, interrupted)
    with pytest.raises(requests.CreationRequestFailure) as caught:
        requests.create(config, "logical", facts, allocate)
    assert caught.value.status == "pending"
    assert caught.value.worktree == calls[0]
    assert caught.value.payload()["creation"]["repeat_new"] is False
    assert len(calls) == 1

@pytest.mark.parametrize("failure", [RuntimeError, ValueError, OSError])
@pytest.mark.guard
def test_refused_pre_effect_creation_can_retry_only_the_same_facts(
    allocation: Allocation, failure: type[Exception],
) -> None:
    config, facts, allocate, calls, _ = allocation

    def refused(_reserve: Reserve) -> NoReturn:
        raise failure("pre-effect validation refused")

    with pytest.raises(failure, match="pre-effect validation"):
        requests.create(config, "logical", facts, refused)
    assert calls == []
    with pytest.raises(requests.CreationRequestFailure) as changed:
        requests.create(config, "logical", {**facts, "anchor": "different"}, allocate)
    assert changed.value.status == "conflict"
    assert calls == []
    result = requests.create(config, "logical", facts, allocate)
    replay = requests.create(config, "logical", facts, allocate)
    assert result["worktree"] == replay["worktree"]
    assert len(calls) == 1

@pytest.mark.guard
def test_failure_after_allocation_reservation_never_resets_the_key(allocation: Allocation) -> None:
    config, facts, allocate, calls, _ = allocation
    original = {"id": "original", "repo": "worker", "path": "original-path", "branch": "worktree/original"}

    def failed(reserve: Reserve) -> NoReturn:
        reserve(original)
        raise RuntimeError("after the effects boundary")

    with pytest.raises(RuntimeError, match="effects boundary"):
        requests.create(config, "logical", facts, failed)
    with pytest.raises(requests.CreationRequestFailure) as pending:
        requests.create(config, "logical", facts, allocate)
    assert pending.value.status == "pending" and pending.value.worktree == original
    assert calls == []


@pytest.mark.guard
def test_changed_facts_conflict_before_allocating(allocation: Allocation) -> None:
    config, facts, allocate, calls, _ = allocation
    requests.create(config, "logical", facts, allocate)
    with pytest.raises(requests.CreationRequestFailure) as caught:
        requests.create(config, "logical", {**facts, "anchor": "different"}, allocate)
    assert caught.value.status == "conflict"
    assert len(calls) == 1


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("caller", ["caller-a", "caller-b", None])
def test_bridge_replay_retains_caller_facts_and_refuses_unrecorded_legacy_caller(
    allocation: Allocation, legacy: bool, caller: str | None,
) -> None:
    config, facts, allocate, calls, records = allocation
    facts = {**facts, "kind": "bridge", "caller_worktree": "caller-a"}

    def bridge(reserve: Reserve) -> dict[str, Any]:
        result = allocate(reserve)
        path = records / f"{result['worktree']['id']}.yaml"
        record = json.loads(path.read_text())
        record["caller_worktree"] = "caller-a"
        path.write_text(json.dumps(record))
        return result

    first = requests.create(config, "logical", facts, bridge)
    if legacy:
        old = {key: value for key, value in facts.items() if key != "caller_worktree"}
        with sqlite3.connect(records.parent / "workspace-creation.sqlite3") as connection:
            connection.execute(
                "UPDATE creations SET facts=?", (json.dumps(old, sort_keys=True, separators=(",", ":")),),
            )
    current = {key: value for key, value in facts.items() if key != "caller_worktree"}
    if caller is not None:
        current["caller_worktree"] = caller
    if caller == "caller-a" and not legacy:
        assert requests.create(config, "logical", current, bridge)["worktree"] == first["worktree"]
    else:
        with pytest.raises(requests.CreationRequestFailure) as caught:
            requests.create(config, "logical", current, bridge)
        assert caught.value.status == "conflict"
    assert len(calls) == 1


def test_legacy_bridge_journal_without_caller_remains_replayable(allocation: Allocation) -> None:
    config, facts, allocate, calls, _ = allocation
    facts = {**facts, "kind": "bridge"}
    first = requests.create(config, "logical", facts, allocate)
    assert requests.create(config, "logical", facts, allocate)["worktree"] == first["worktree"]
    assert len(calls) == 1


@pytest.mark.parametrize("terminal", ["finalized", "archived", "missing"])
def test_terminal_key_never_allocates_replacement(allocation: Allocation, terminal: str) -> None:
    config, facts, allocate, calls, records = allocation
    result = requests.create(config, "logical", facts, allocate)
    path = records / f"{result['worktree']['id']}.yaml"
    if terminal == "missing":
        path.unlink()
    else:
        record = json.loads(path.read_text())
        record["status"] = terminal
        path.write_text(json.dumps(record))
    with pytest.raises(requests.CreationRequestFailure) as caught:
        requests.create(config, "logical", facts, allocate)
    assert caught.value.status == "terminal"
    assert len(calls) == 1


def test_terminal_history_survives_reappearance_of_original_record(allocation: Allocation) -> None:
    config, facts, allocate, calls, records = allocation
    result = requests.create(config, "logical", facts, allocate)
    path = records / f"{result['worktree']['id']}.yaml"
    original = path.read_bytes()
    path.unlink()
    with pytest.raises(requests.CreationRequestFailure, match="no longer tracked"):
        requests.create(config, "logical", facts, allocate)
    path.write_bytes(original)
    with pytest.raises(requests.CreationRequestFailure) as caught:
        requests.create(config, "logical", facts, allocate)
    assert caught.value.status == "terminal"
    assert len(calls) == 1


def test_owner_record_drift_refuses_replay(allocation: Allocation) -> None:
    config, facts, allocate, calls, records = allocation
    result = requests.create(config, "logical", facts, allocate)
    path = records / f"{result['worktree']['id']}.yaml"
    record = json.loads(path.read_text())
    record["repo"] = "other"
    path.write_text(json.dumps(record))
    with pytest.raises(requests.CreationRequestFailure) as caught:
        requests.create(config, "logical", facts, allocate)
    assert caught.value.status == "conflict"
    assert len(calls) == 1


def test_reused_record_identity_does_not_revive_terminal_creation(allocation: Allocation) -> None:
    config, facts, allocate, calls, records = allocation
    result = requests.create(config, "logical", facts, allocate)
    path = records / f"{result['worktree']['id']}.yaml"
    record = json.loads(path.read_text())
    record["creation_nonce"] = "replacement-creation"
    path.write_text(json.dumps(record))
    with pytest.raises(requests.CreationRequestFailure) as caught:
        requests.create(config, "logical", facts, allocate)
    assert caught.value.status == "conflict"
    assert len(calls) == 1


def test_attempt_changes_do_not_change_allocation_facts(tmp_path: Path) -> None:
    config = cfg.Config(
        srcroot=str(tmp_path), machine="test", platform=detect_platform(), repo_name="worker",
        repos={"worker": cfg.RepoConfig(
            anchor=str(tmp_path), worktree_root=str(tmp_path / "worktrees"),
            remote="origin", default_branch="main",
        )},
    )
    options: dict[str, Any] = dict(
        kind="session", interface="acp", origin="delegate", owner=None, owner_ref=None,
        name=None, bound_agent="worker", no_pair=True, pending_seed=None,
        dispatch_attempt={"task_id": "task", "attempt": 1, "reservation_key": "first"},
    )
    first = requests.allocation_facts(config, **options)
    options["dispatch_attempt"] = {
        "task_id": "task", "attempt": 2, "reservation_key": "second",
    }
    assert requests.allocation_facts(config, **options) == first
    options["owner_ref"] = "machine/controller/worktree#session-1"
    original_owner = requests.allocation_facts(config, **options)
    options["owner_ref"] = "machine/controller/worktree#session-2"
    assert requests.allocation_facts(config, **options) == original_owner


@pytest.mark.parametrize("key", ["", " ", "x" * 1025])
def test_invalid_key_has_no_allocation_effect(allocation: Allocation, key: str) -> None:
    config, facts, allocate, calls, _ = allocation
    with pytest.raises(requests.CreationRequestFailure) as caught:
        requests.create(config, key, facts, allocate)
    assert caught.value.status == "invalid"
    assert calls == []


def test_core_keyed_creation_replays_without_running_create_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_worktree_creation_seed import (
        _create_config, _stub_create_worktree_core_internals,
    )

    config = _create_config(tmp_path)
    records = cfg.project_dir(config.repo_name) / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda _name=None: records)
    _stub_create_worktree_core_internals(monkeypatch, tmp_path, config)
    created: list[str] = []

    def create(_anchor: str, path: str, *_args: str) -> None:
        created.append(path)
        Path(path).mkdir()

    monkeypatch.setattr(git_ops, "create_worktree", create)
    first = worktree_creation._create_worktree_core(config, creation_key="caller", no_pair=True)
    second = worktree_creation._create_worktree_core(config, creation_key="caller", no_pair=True)
    assert first["worktree"] == second["worktree"]
    assert len(created) == len(tracking.list_records(records)) == 1

@pytest.mark.guard
def test_core_profile_refusal_does_not_reserve_a_phantom_allocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlite3
    import agent_worktrees.__main__ as main
    from test_worktree_creation_seed import _create_config, _stub_create_worktree_core_internals

    config = _create_config(tmp_path)
    records = cfg.project_dir(config.repo_name) / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda _name=None: records)
    _stub_create_worktree_core_internals(monkeypatch, tmp_path, config)
    created: list[str] = []

    def create(_anchor: str, path: str, *_args: str) -> None:
        created.append(path)
        Path(path).mkdir()

    monkeypatch.setattr(git_ops, "create_worktree", create)

    def invalid_profile(_config: cfg.Config) -> None:
        raise RuntimeError("invalid profile")

    monkeypatch.setattr(main, "_validate_profile_assignment_config", invalid_profile)
    with pytest.raises(RuntimeError, match="invalid profile"):
        worktree_creation._create_worktree_core(config, creation_key="caller", no_pair=True)
    with sqlite3.connect(records.parent / "workspace-creation.sqlite3") as db:
        assert db.execute("SELECT status,worktree FROM creations").fetchall() == [("refused", None)]
    assert created == [] and tracking.list_records(records) == []
    monkeypatch.setattr(main, "_validate_profile_assignment_config", lambda _config: None)
    first = worktree_creation._create_worktree_core(config, creation_key="caller", no_pair=True)
    second = worktree_creation._create_worktree_core(config, creation_key="caller", no_pair=True)
    assert first["worktree"] == second["worktree"]
    assert len(created) == len(tracking.list_records(records)) == 1

@pytest.mark.guard
def test_core_codename_policy_refusal_does_not_reserve_a_phantom_allocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlite3
    from dataclasses import replace
    from agent_worktrees import codename_tracking
    from test_worktree_creation_seed import _create_config, _stub_create_worktree_core_internals

    config = _create_config(tmp_path)
    records = cfg.project_dir(config.repo_name) / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda _name=None: records)
    _stub_create_worktree_core_internals(monkeypatch, tmp_path, config)
    config = replace(config, repos={
        config.repo_name: replace(
            config.default_repo,
            pr=replace(config.default_repo.pr, enabled=True, source_attribution_configured=False),
            codename=CodenameConfig(
                wordlist_path=str(tmp_path / "custom-wordlist.json"), wordlist_path_configured=True,
            ),
        ),
    })
    monkeypatch.setattr(cfg, "load_config", lambda *a, **k: config)
    created: list[str] = []

    def create(_anchor: str, path: str, *_args: str) -> None:
        created.append(path)
        Path(path).mkdir()

    monkeypatch.setattr(git_ops, "create_worktree", create)
    with pytest.raises(codename_tracking.CodenameAttributionPolicyError):
        worktree_creation._create_worktree_core(config, creation_key="caller", no_pair=True)
    with sqlite3.connect(records.parent / "workspace-creation.sqlite3") as db:
        assert db.execute("SELECT status,worktree FROM creations").fetchall() == [("refused", None)]
    assert created == [] and tracking.list_records(records) == []
    config = replace(config, repos={
        config.repo_name: replace(config.default_repo, codename=CodenameConfig()),
    })
    first = worktree_creation._create_worktree_core(config, creation_key="caller", no_pair=True)
    second = worktree_creation._create_worktree_core(config, creation_key="caller", no_pair=True)
    assert first["worktree"] == second["worktree"]
    assert len(created) == len(tracking.list_records(records)) == 1


def test_cli_creation_key_and_pending_response(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    import agent_worktrees.__main__ as main
    from agent_worktrees import worktree_ops_cli

    args = main.build_parser().parse_args(["create", "--creation-key", "logical", "--json", "--no-owner"])
    captured: dict[str, Any] = {}
    monkeypatch.setattr(cfg, "load_config", lambda: SimpleNamespace())

    def pending(_config: cfg.Config, **options: Any) -> None:
        captured.update(options)
        raise requests.CreationRequestFailure(
            "pending", "reconcile original", {"id": "original", "repo": "worker"},
        )

    monkeypatch.setattr(main, "_create_worktree_core", pending)
    assert worktree_ops_cli.cmd_create(args) == 3
    assert captured["creation_key"] == "logical"
    response = json.loads(capfd.readouterr().out)
    assert response["creation"]["version"] == 1
    assert response["creation"]["status"] == "pending"
    assert response["worktree"]["id"] == "original"


@pytest.mark.skipif(
    os.environ.get("AGENT_WORKTREES_CREATION_NATIVE") != "1",
    reason="opt-in native fresh-owner creation boundary",
)
@pytest.mark.timeout(120)
@pytest.mark.parametrize("refusal", ["profile", "codename"])
def test_native_pre_effect_refusal_then_same_key_repair(tmp_path: Path, refusal: str) -> None:
    import sqlite3

    anchor = tmp_path / "anchor"
    anchor.mkdir()
    for arguments in (
        ["init", "-q", "--initial-branch=main"],
        ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
         "commit", "--allow-empty", "-qm", "fixture"],
        ["remote", "add", "origin", str(anchor)],
    ):
        subprocess.run(["git", "-C", str(anchor), *arguments], check=True,
                       capture_output=True, text=True, timeout=15, **no_window_kwargs())
    argv = [
        sys.executable, str(Path(__file__).with_name("workspace_owner_fixture.py")), str(tmp_path),
        "create", "--system", "--name", "fixture", "--no-owner", "--no-pair",
        "--creation-key", "logical:1", "--json",
    ]
    refused = subprocess.run(
        argv, capture_output=True, text=True, timeout=40,
        env={**os.environ, f"FIXTURE_REFUSE_{refusal.upper()}": "1"}, **no_window_kwargs(),
    )
    assert refused.returncode == 1, refused.stdout
    assert ("fixture profile refused" if refusal == "profile" else "custom codename") in refused.stdout
    with sqlite3.connect(tmp_path / "state" / "workspace-creation.sqlite3") as db:
        assert db.execute("SELECT status,worktree FROM creations").fetchall() == [("refused", None)]
    assert not (tmp_path / "worktrees").exists() or not list((tmp_path / "worktrees").iterdir())
    first = subprocess.run(argv, capture_output=True, text=True, timeout=40, **no_window_kwargs())
    assert first.returncode == 0, first.stderr
    replay = subprocess.run(argv, capture_output=True, text=True, timeout=40, **no_window_kwargs())
    assert replay.returncode == 0, replay.stderr
    assert json.loads(first.stdout)["worktree"] == json.loads(replay.stdout)["worktree"]
    assert len(tracking.list_records(tmp_path / "state" / "worktrees")) == 1


@pytest.mark.skipif(
    os.environ.get("AGENT_WORKTREES_CREATION_NATIVE") != "1",
    reason="opt-in native fresh-owner creation boundary",
)
@pytest.mark.timeout(120)
def test_native_fresh_owner_cli_replay_survives_process_restart(tmp_path: Path) -> None:
    """Real parser/handler, Git allocation, tracking, and durable key journal."""
    anchor = tmp_path / "anchor"
    anchor.mkdir()

    def git(*args: str) -> str:
        result: subprocess.CompletedProcess[str] = subprocess.run(
            ["git", "-C", str(anchor), *args], check=True,
            capture_output=True, text=True, timeout=15, **no_window_kwargs(),
        )
        return result.stdout

    git("init", "-q", "--initial-branch=main")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--allow-empty", "-qm", "fixture")
    git("remote", "add", "origin", str(anchor))
    driver = Path(__file__).with_name("workspace_owner_fixture.py")
    argv = [
        sys.executable, str(driver), str(tmp_path),
        "create", "--system", "--name", "fixture", "--no-owner", "--no-pair",
        "--creation-key", "logical:1", "--json",
    ]
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")

    def invoke(expected_exit: int = 0) -> dict[str, Any]:
        result = subprocess.run(
            argv,
            capture_output=True, text=True, env=env, timeout=40,
            **no_window_kwargs(),
        )
        assert result.returncode == expected_exit, result.stderr
        return cast(dict[str, Any], json.loads(result.stdout))

    leader = subprocess.Popen(
        argv,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env={**env, "FIXTURE_PAUSE_CREATION": "1"}, **no_window_kwargs(),
    )
    try:
        deadline = time.monotonic() + 15
        while not (tmp_path / "creating").exists():
            assert leader.poll() is None, "creation leader exited before the intent gate"
            assert time.monotonic() < deadline, "creation leader did not reach the intent gate"
            time.sleep(0.05)
        pending = invoke(expected_exit=3)
        assert pending["creation"]["status"] == "pending"
        assert pending["worktree"]["repo"] == "fixture"
        assert not Path(pending["worktree"]["path"]).exists()
    finally:
        (tmp_path / "release").write_text("continue")
        try:
            stdout, stderr = leader.communicate(timeout=40)
        except subprocess.TimeoutExpired:
            leader.kill()
            leader.communicate(timeout=5)
            raise
    assert leader.returncode == 0, stderr
    first, replay = json.loads(stdout), invoke()
    assert first["worktree"]["id"] == pending["worktree"]["id"]
    assert first["worktree"] == replay["worktree"]
    assert replay["creation"]["replayed"] is True
    assert len(list((tmp_path / "worktrees").iterdir())) == 1
    assert len(list((tmp_path / "state" / "worktrees").glob("*.yaml"))) == 1
    assert len(git("for-each-ref", "--format=%(refname)", "refs/heads/worktree").splitlines()) == 1
    record = tracking.load_record(
        tmp_path / "state" / "worktrees" / f"{first['worktree']['id']}.yaml",
    )
    assert record.repo == "fixture"
    assert record.sessions == []


@pytest.mark.guard
def test_reconcile_pending_recovers_durable_interrupted_creation_without_reallocating(
    allocation: Allocation,
) -> None:
    """Interrupted creation whose checkout & tracking YAML exist reconciles to complete with original identity."""
    config, facts, allocate, calls, _ = allocation

    def reserve_with_nonce(reserve: Reserve) -> Callable[[dict[str, Any]], None]:
        def _wrap(wt: dict[str, Any]) -> None:
            reserve({**wt, "creation_nonce": f"nonce-{wt['id']}"})
        return _wrap

    def interrupted_after_record(reserve: Reserve) -> NoReturn:
        allocate(reserve_with_nonce(reserve))
        raise OSError("caller timed out before completion commit")

    with pytest.raises(OSError, match="timed out"):
        requests.create(config, "logical:interrupted", facts, interrupted_after_record)
    assert len(calls) == 1

    # Ordinary create still reports pending (preserving existing contract).
    with pytest.raises(requests.CreationRequestFailure) as pending_exc:
        requests.create(config, "logical:interrupted", facts, allocate)
    assert pending_exc.value.status == "pending"
    assert pending_exc.value.worktree is not None and pending_exc.value.worktree["id"] == calls[0]["id"]

    # Explicit owner-native reconcile promotes the exact original allocation to complete without reallocating.
    reconciled = requests.reconcile_pending(config, "logical:interrupted", facts)
    assert {k: reconciled["worktree"][k] for k in calls[0]} == calls[0]
    assert reconciled["creation"]["status"] == "complete"
    assert reconciled["creation"]["replayed"] is True
    assert reconciled["creation"]["reconciled"] is True
    assert len(calls) == 1

    # Subsequent ordinary create replays the now-complete journal entry cleanly.
    replayed = requests.create(config, "logical:interrupted", facts, allocate)
    assert replayed["worktree"] == reconciled["worktree"]
    assert replayed["creation"]["replayed"] is True
    assert len(calls) == 1


@pytest.mark.guard
def test_reconcile_pending_refuses_live_creator_preserves_uncertainty_and_detects_terminal(
    allocation: Allocation,
) -> None:
    """reconcile_pending never takes over a live creator, never infers terminal from absent paths,
    and transitions authoritatively finalized records to terminal with nested receipt preservation."""
    config, facts, allocate, calls, records = allocation
    entered, release = Event(), Event()

    def live_creator(reserve: Reserve) -> dict[str, Any]:
        out = allocate(reserve)
        entered.set()
        assert release.wait(5)
        return out

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(requests.create, config, "logical:live", facts, live_creator)
        assert entered.wait(5)
        try:
            with pytest.raises(requests.CreationRequestFailure) as live_exc:
                requests.reconcile_pending(config, "logical:live", facts)
            assert live_exc.value.status == "pending"
        finally:
            release.set()
        assert fut.result()["creation"]["status"] == "complete"
    assert len(calls) == 1

    # Interrupted before reserving identity -> explicit pending uncertainty (never terminal or reallocated).
    def crash_before_reserve(_reserve: Reserve) -> NoReturn:
        raise BaseException("simulated kill before reserve")

    with pytest.raises(BaseException, match="simulated kill"):
        requests.create(config, "logical:no-id", facts, crash_before_reserve)
    with pytest.raises(requests.CreationRequestFailure) as no_id_exc:
        requests.reconcile_pending(config, "logical:no-id", facts)
    assert no_id_exc.value.status == "pending"
    assert no_id_exc.value.worktree is None

    # Interrupted after reserving identity (with nonce) but before tracking YAML exists -> pending uncertainty.
    def crash_before_record(reserve: Reserve) -> NoReturn:
        reserve({
            "id": "no-yaml-1",
            "repo": "worker",
            "path": str(records.parent / "missing-checkout"),
            "branch": "worktree/no-yaml-1",
            "creation_nonce": "nonce-no-yaml-1",
        })
        raise BaseException("simulated kill before yaml")

    with pytest.raises(BaseException, match="simulated kill"):
        requests.create(config, "logical:no-yaml", facts, crash_before_record)
    with pytest.raises(requests.CreationRequestFailure) as no_yaml_exc:
        requests.reconcile_pending(config, "logical:no-yaml", facts)
    assert no_yaml_exc.value.status == "pending"
    assert no_yaml_exc.value.worktree is not None and no_yaml_exc.value.worktree["id"] == "no-yaml-1"

    # Interrupted after record written (with nonce), then authoritatively finalized -> terminal with nested receipt.
    def interrupt_then_finalize(reserve: Reserve) -> NoReturn:
        allocate(lambda wt: reserve({**wt, "creation_nonce": f"nonce-{wt['id']}"}))
        raise OSError("lost completion")

    with pytest.raises(OSError, match="lost completion"):
        requests.create(config, "logical:term", facts, interrupt_then_finalize)
    term_wt = calls[-1]
    term_path = records / f"{term_wt['id']}.yaml"
    term_rec = tracking.load_record(term_path)
    term_rec.status = "finalized"
    tracking.save_record(term_rec, term_path)
    with pytest.raises(requests.CreationRequestFailure) as term_exc:
        requests.reconcile_pending(config, "logical:term", facts)
    assert term_exc.value.status == "terminal"
    assert term_exc.value.worktree is not None
    assert {k: term_exc.value.worktree[k] for k in term_wt} == term_wt

    # Repeated terminal responses via BOTH create() and reconcile_pending() preserve the worktree ID!
    repeat_calls: tuple[Callable[[], dict[str, Any]], ...] = (
        lambda: requests.create(config, "logical:term", facts, allocate),
        lambda: requests.reconcile_pending(config, "logical:term", facts),
    )
    for fn in repeat_calls:
        with pytest.raises(requests.CreationRequestFailure) as repeat_exc:
            fn()
        assert repeat_exc.value.status == "terminal"
        assert repeat_exc.value.worktree == term_exc.value.worktree

    # Changed facts -> conflict; unknown key -> not_found.
    with pytest.raises(requests.CreationRequestFailure) as conflict_exc:
        requests.reconcile_pending(config, "logical:no-yaml", {**facts, "extra": "changed"})
    assert conflict_exc.value.status == "conflict"
    with pytest.raises(requests.CreationRequestFailure) as missing_exc:
        requests.reconcile_pending(config, "logical:never-existed", facts)
    assert missing_exc.value.status == "not_found"


@pytest.mark.guard
def test_create_lock_interleaving_never_leaves_unrecoverable_pending_row(
    allocation: Allocation,
) -> None:
    """Acquiring creator lease before committing pending prevents reconciler-first interleaving
    from stranding a ('pending', NULL) row."""
    import hashlib

    config, facts, allocate, calls, records = allocation
    key = "logical:interleave"
    digest = hashlib.sha256(key.encode()).hexdigest()
    entered, release = Event(), Event()

    def hold_lease() -> None:
        with requests._key_lock(records, digest) as held:
            assert held.acquired
            entered.set()
            assert release.wait(5)

    # Hold the creator lease on another thread (simulating a reconciler taking _key_lock first).
    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(hold_lease)
        assert entered.wait(5)
        try:
            with pytest.raises(requests.CreationRequestFailure) as caught:
                requests.create(config, key, facts, allocate)
            assert caught.value.status == "pending"
        finally:
            release.set()
        fut.result()
    assert calls == []
    # No orphaned ('pending', NULL) row was committed while the lease was unavailable!
    assert requests.inspect(config, key) is None

    # Once the lease is free, create allocates normally on the same key.
    created = requests.create(config, key, facts, allocate)
    assert created["creation"]["status"] == "complete"
    assert len(calls) == 1


@pytest.mark.guard
def test_reconcile_pending_refuses_legacy_unleased_missing_nonce_and_replaced_records(
    allocation: Allocation,
) -> None:
    """Old-creator/new-reconciler direction, missing-nonce reservations, and replaced (even finalized)
    records must never be falsely promoted or marked terminal."""
    import hashlib

    config, facts, allocate, calls, records = allocation
    encoded_facts = json.dumps(facts, sort_keys=True, separators=(",", ":"))
    journal = records.parent / "workspace-creation.sqlite3"

    # 1. Old creator (no creation_leases row) -> free lock does NOT prove inactivity -> stays pending!
    old_wt = {
        "id": "legacy-wt-1", "repo": "worker",
        "path": str(records.parent / "legacy-checkout-1"),
        "branch": "worktree/legacy-wt-1", "creation_nonce": "nonce-legacy-1",
    }
    Path(old_wt["path"]).mkdir()
    (records / "legacy-wt-1.yaml").write_text(json.dumps({
        "worktree_id": "legacy-wt-1", "repo": "worker", "worktree_path": old_wt["path"],
        "branch": old_wt["branch"], "status": "active", "creation_nonce": "nonce-legacy-1",
    }))
    conn = requests._connection(journal)
    try:
        with conn:
            conn.execute(
                "INSERT INTO creations (key_digest, version, facts, status, worktree) VALUES (?, 1, ?, 'pending', ?)",
                (hashlib.sha256(b"logical:old-creator").hexdigest(), encoded_facts, json.dumps(old_wt)),
            )
    finally:
        conn.close()
    with pytest.raises(requests.CreationRequestFailure) as legacy_exc:
        requests.reconcile_pending(config, "logical:old-creator", facts)
    assert legacy_exc.value.status == "pending"

    # 2. Missing creation_nonce in pending reservation -> stays pending (never adopts record)!
    def interrupt_no_nonce(reserve: Reserve) -> NoReturn:
        allocate(reserve)  # allocation fixture omits creation_nonce from reserved dict
        raise OSError("lost before complete")

    with pytest.raises(OSError):
        requests.create(config, "logical:no-nonce", facts, interrupt_no_nonce)
    with pytest.raises(requests.CreationRequestFailure) as no_nonce_exc:
        requests.reconcile_pending(config, "logical:no-nonce", facts)
    assert no_nonce_exc.value.status == "pending"

    # 3. Replaced record (even if finalized!) -> conflict, NEVER terminal!
    def interrupt_with_nonce(reserve: Reserve) -> NoReturn:
        allocate(lambda wt: reserve({**wt, "creation_nonce": f"nonce-{wt['id']}"}))
        raise OSError("lost before complete")

    with pytest.raises(OSError):
        requests.create(config, "logical:replaced-finalized", facts, interrupt_with_nonce)
    rep_wt = calls[-1]
    rep_path = records / f"{rep_wt['id']}.yaml"
    rep_data = json.loads(rep_path.read_text())
    rep_data["creation_nonce"] = "different-replacement-nonce"
    rep_data["status"] = "finalized"
    rep_path.write_text(json.dumps(rep_data))
    with pytest.raises(requests.CreationRequestFailure) as rep_exc:
        requests.reconcile_pending(config, "logical:replaced-finalized", facts)
    assert rep_exc.value.status == "conflict"

    # 4. Identity mismatch (changed branch/path) on a finalized record -> conflict, NEVER terminal!
    with pytest.raises(OSError):
        requests.create(config, "logical:mismatched-finalized", facts, interrupt_with_nonce)
    mis_wt = calls[-1]
    mis_path = records / f"{mis_wt['id']}.yaml"
    mis_data = json.loads(mis_path.read_text())
    mis_data["branch"] = "worktree/other-branch"
    mis_data["status"] = "finalized"
    mis_path.write_text(json.dumps(mis_data))
    with pytest.raises(requests.CreationRequestFailure) as mis_exc:
        requests.reconcile_pending(config, "logical:mismatched-finalized", facts)
    assert mis_exc.value.status == "conflict"


@pytest.mark.guard
def test_reconcile_pending_requires_pair_and_seed_completion_before_promotion(
    allocation: Allocation, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Interrupted creation before companion pairing or --seed staging stays pending until proven."""
    import hashlib
    from agent_worktrees import launch_seed_state, state_root

    config, base_facts, allocate, calls, records = allocation

    # 1. Required pairing interrupted after create_new_record() before _complete_created_pair() -> pending!
    pair_facts = {**base_facts, "kind": "session", "no_pair": False}

    def interrupt_before_pair(reserve: Reserve) -> NoReturn:
        allocate(lambda wt: reserve({**wt, "creation_nonce": f"nonce-{wt['id']}"}))
        raise OSError("interrupted before pairing")

    monkeypatch.setattr(
        state_root,
        "resolve_state_root",
        lambda _cfg: state_root.StateRoot(
            path=str(records.parent / "knowledge-anchor"),
            source="knowledge_repo",
            repo="knowledge",
            stateless=True,
            requires_external=True,
            bound=True,
        ),
    )
    with pytest.raises(OSError):
        requests.create(config, "logical:pair-gap", pair_facts, interrupt_before_pair)
    with pytest.raises(requests.CreationRequestFailure) as pair_exc:
        requests.reconcile_pending(config, "logical:pair-gap", pair_facts)
    assert pair_exc.value.status == "pending"
    assert "paired companion" in str(pair_exc.value)

    # Restore non-external state root for seed test.
    monkeypatch.setattr(
        state_root,
        "resolve_state_root",
        lambda _cfg: state_root.StateRoot(
            path=str(records.parent), source="launch_repo", repo="worker",
            stateless=False, requires_external=False, bound=True,
        ),
    )

    # 2. Requested --seed interrupted after create_new_record() before launch_seed_state.stage() -> pending!
    seed_text = "start review task"
    seed_facts = {
        **base_facts,
        "kind": "session",
        "no_pair": True,
        "seed_sha256": hashlib.sha256(seed_text.encode()).hexdigest(),
        "pending_seed_id": "seed-123",
    }
    with pytest.raises(OSError):
        requests.create(config, "logical:seed-gap", seed_facts, interrupt_before_pair)
    seed_wt = calls[-1]
    seed_record_path = records / f"{seed_wt['id']}.yaml"
    with pytest.raises(requests.CreationRequestFailure) as seed_exc:
        requests.reconcile_pending(config, "logical:seed-gap", seed_facts)
    assert seed_exc.value.status == "pending"
    assert "launch seed" in str(seed_exc.value)

    # Once matching seed is durably staged, reconcile_pending promotes cleanly!
    launch_seed_state._write(
        seed_record_path,
        launch_seed_state.LaunchSeed(seed_id="seed-123", kind="new", text=seed_text, revision=1),
    )
    reconciled = requests.reconcile_pending(config, "logical:seed-gap", seed_facts)
    assert {k: reconciled["worktree"][k] for k in seed_wt} == seed_wt
    assert reconciled["creation"]["reconciled"] is True


@pytest.mark.guard
def test_cli_reconcile_pending_requires_key_forwards_local_repo_rejects_remote_and_advertises_capabilities(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:
    """Verify CLI guardrails: no-key refusal with zero effects, local --repo forwarding,
    remote --machine rejection before effects, and --capabilities advertisement."""
    import agent_worktrees.__main__ as main
    from agent_worktrees import create_destination, execution_spaces, worktree_ops_cli

    called: list[Any] = []

    def _record_core(*a: Any, **kw: Any) -> dict[str, Any]:
        called.append((a, kw))
        return {}

    monkeypatch.setattr(main, "_create_worktree_core", _record_core)

    # 1. create --no-owner --reconcile-pending (missing --creation-key) refuses BEFORE routing/effects!
    args_no_key = main.build_parser().parse_args(["create", "--no-owner", "--reconcile-pending", "--json"])
    assert worktree_ops_cli.cmd_create(args_no_key) == 1
    out = json.loads(capfd.readouterr().out)
    assert out["creation"]["status"] == "invalid"
    assert called == []

    # Direct _create_worktree_core(..., reconcile_pending=True) without creation_key also refuses before effects!
    config = cfg.Config(srcroot=str(tmp_path), machine="test", platform=detect_platform(), repo_name="worker")
    with pytest.raises(requests.CreationRequestFailure) as core_exc:
        worktree_creation._create_worktree_core(config, reconcile_pending=True)
    assert core_exc.value.status == "invalid"

    # 2. create --capabilities advertises reconcile_pending support without side effects.
    args_cap = main.build_parser().parse_args(["create", "--capabilities"])
    assert worktree_ops_cli.cmd_create(args_cap) == 0
    cap_out = json.loads(capfd.readouterr().out)
    assert cap_out["schema"] == "agent-worktrees.create-capabilities.v1"
    assert cap_out["reconcile_pending"] is True
    assert called == []

    # 3. Local --repo forwards reconcile_pending=True through create_destination.create()!
    local_received: dict[str, Any] = {}
    monkeypatch.setattr(
        create_destination, "_origin",
        lambda _cwd, _owner, **_kw: ("worker", config, None),
    )
    monkeypatch.setattr(
        create_destination, "_target",
        lambda _cfg, _mach, proj: {"machine": "local-box", "project": proj},
    )
    monkeypatch.setattr(
        execution_spaces, "current_execution_context",
        lambda _cfg: SimpleNamespace(execution_machine="local-box"),
    )
    monkeypatch.setattr(cfg, "load_config", lambda *a, **kw: config)
    monkeypatch.setattr(cfg, "set_active_project", lambda _p: None)
    args_local_repo = main.build_parser().parse_args([
        "create", "--repo", "worker", "--no-owner",
        "--creation-key", "logical:local-repo", "--reconcile-pending", "--json",
    ])

    def _capture_local(_cfg: Any, **kw: Any) -> dict[str, Any]:
        local_received.update(kw)
        return {"worktree": {"id": "wt-1"}}

    create_destination.create(
        args_local_repo, owner_ref=None, dispatch_attempt=None, invocation_cwd=tmp_path,
        create_local=_capture_local,
    )
    assert local_received["reconcile_pending"] is True
    assert local_received["creation_key"] == "logical:local-repo"

    # 4. Remote --machine with --reconcile-pending rejects with unsupported BEFORE any remote/origin effects!
    remote_effects: list[str] = []

    def _record_remote(*_a: Any, **_kw: Any) -> dict[str, Any]:
        remote_effects.append("remote_create")
        return {}

    def _record_local(*_a: Any, **_kw: Any) -> dict[str, Any]:
        remote_effects.append("local_create")
        return {}

    monkeypatch.setattr(
        create_destination, "_target",
        lambda _cfg, _mach, proj: {"machine": "remote-box", "project": proj},
    )
    monkeypatch.setattr(create_destination, "_remote_create", _record_remote)
    args_remote = main.build_parser().parse_args([
        "create", "--machine", "remote-box", "--repo", "worker",
        "--creation-key", "logical:remote-rec", "--reconcile-pending", "--json",
    ])
    with pytest.raises(requests.CreationRequestFailure) as remote_exc:
        create_destination.create(
            args_remote, owner_ref=None, dispatch_attempt=None, invocation_cwd=tmp_path,
            create_local=_record_local,
        )
    assert remote_exc.value.status == "unsupported"
    assert remote_effects == []


@pytest.mark.guard
def test_reconcile_pending_verifies_owner_finalizing_mutation_authority_txn_and_reread(
    allocation: Allocation, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers transferred owner_ref, finalizing allocation/companion, mutation-authority validation
    alongside validate_replay, non-blocking verification outside SQLite txn, and pending on vanished reread."""
    from agent_worktrees import paired_claims, repos as repos_mod, state_root

    config, base_facts, allocate, calls, records = allocation

    def interrupt_with_nonce(reserve: Reserve) -> NoReturn:
        allocate(lambda wt: reserve({**wt, "creation_nonce": f"nonce-{wt['id']}"}))
        raise OSError("lost before complete")

    # 1. Transferred owner_ref -> conflict (even when record is finalized)!
    owned_facts = {**base_facts, "owner_ref": "machine/controller/parent-a"}
    with pytest.raises(OSError):
        requests.create(config, "logical:owner-xfer", owned_facts, interrupt_with_nonce)
    wt_xfer = calls[-1]
    xfer_path = records / f"{wt_xfer['id']}.yaml"
    xfer_data = json.loads(xfer_path.read_text())
    xfer_data["owner_ref"] = "machine/controller/parent-b"
    xfer_data["status"] = "finalized"
    xfer_path.write_text(json.dumps(xfer_data))
    with pytest.raises(requests.CreationRequestFailure) as xfer_exc:
        requests.reconcile_pending(config, "logical:owner-xfer", owned_facts)
    assert xfer_exc.value.status == "conflict"

    # 2. Finalizing allocation -> stays pending (never promoted)!
    with pytest.raises(OSError):
        requests.create(config, "logical:finalizing", base_facts, interrupt_with_nonce)
    wt_fin = calls[-1]
    fin_path = records / f"{wt_fin['id']}.yaml"
    fin_data = json.loads(fin_path.read_text())
    fin_data["status"] = "finalizing"
    fin_path.write_text(json.dumps(fin_data))
    with pytest.raises(requests.CreationRequestFailure) as fin_exc:
        requests.reconcile_pending(config, "logical:finalizing", base_facts)
    assert fin_exc.value.status == "pending"

    # 2b. Companion in finalizing -> stays pending!
    pair_facts = {**base_facts, "kind": "session", "no_pair": False}
    with pytest.raises(OSError):
        requests.create(config, "logical:fin-companion", pair_facts, interrupt_with_nonce)
    wt_pair = calls[-1]
    pair_path = records / f"{wt_pair['id']}.yaml"
    pair_data = json.loads(pair_path.read_text())
    pair_data.update({
        "pair_id": "pair-1", "pair_role": "harness",
        "pair_ref": "test/knowledge/comp-k", "pair_kind": "worktree",
    })
    pair_path.write_text(json.dumps(pair_data))
    monkeypatch.setattr(
        state_root,
        "resolve_state_root",
        lambda _cfg: state_root.StateRoot(
            path=str(records.parent / "k-anchor"), source="knowledge_repo",
            repo="knowledge", stateless=True, requires_external=True, bound=True,
        ),
    )
    monkeypatch.setattr(
        repos_mod, "find_repo", lambda _name: SimpleNamespace(repo_class="knowledge"),
    )
    monkeypatch.setattr(
        paired_claims, "reciprocal_sibling",
        lambda _rec: SimpleNamespace(status="finalizing"),
    )
    with pytest.raises(requests.CreationRequestFailure) as comp_exc:
        requests.reconcile_pending(config, "logical:fin-companion", pair_facts)
    assert comp_exc.value.status == "pending"

    # 3. validate_record (mutation authority) runs EVEN when validate_replay is also provided!
    no_pair_facts = {**base_facts, "no_pair": True}
    with pytest.raises(OSError):
        requests.create(config, "logical:mut-auth", no_pair_facts, interrupt_with_nonce)
    mutation_checked: list[str] = []

    def _reject_mutation(rec: tracking.WorktreeRecord) -> None:
        mutation_checked.append(rec.worktree_id)
        raise RuntimeError("mutation authority refused")

    with pytest.raises(RuntimeError, match="mutation authority refused"):
        requests.reconcile_pending(
            config,
            "logical:mut-auth",
            no_pair_facts,
            validate_record=_reject_mutation,
            validate_replay=lambda _rec, _rcpt: None,
        )
    assert len(mutation_checked) == 1
    assert requests.inspect(config, "logical:mut-auth")["status"] == "pending"  # type: ignore[index]

    # 4. Pairing verification runs OUTSIDE SQLite writer transaction so unrelated keys never block!
    monkeypatch.setattr(
        state_root,
        "resolve_state_root",
        lambda _cfg: state_root.StateRoot(
            path=str(records.parent), source="launch_repo",
            repo="worker", stateless=False, requires_external=False, bound=True,
        ),
    )
    with pytest.raises(OSError):
        requests.create(config, "logical:slow-pair", pair_facts, interrupt_with_nonce)
    # Remove the retained pairing row so _verify_pending_pair_ready exercises live state_root resolution.
    with sqlite3.connect(records.parent / "workspace-creation.sqlite3") as db:
        db.execute("DELETE FROM creation_pairing_intents")
    entered_pair, release_pair = Event(), Event()

    def _slow_state_root(_cfg: cfg.Config) -> state_root.StateRoot:
        entered_pair.set()
        assert release_pair.wait(5)
        return state_root.StateRoot(
            path=str(records.parent), source="launch_repo",
            repo="worker", stateless=False, requires_external=False, bound=True,
        )

    monkeypatch.setattr(state_root, "resolve_state_root", _slow_state_root)
    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(requests.reconcile_pending, config, "logical:slow-pair", pair_facts)
        assert entered_pair.wait(5)
        try:
            # While reconcile_pending is paused inside pairing check, an unrelated key writes cleanly!
            unrelated = requests.create(config, "logical:unrelated-fast", no_pair_facts, allocate)
            assert unrelated["creation"]["status"] == "complete"
        finally:
            release_pair.set()
        reconciled_slow = fut.result()
        assert reconciled_slow["creation"]["reconciled"] is True

    # 5. Unverified reread where ledger disappears mid-reconcile -> stays pending (NEVER terminal)!
    with pytest.raises(OSError):
        requests.create(config, "logical:vanish-reread", no_pair_facts, interrupt_with_nonce)
    wt_vanish = calls[-1]
    vanish_path = records / f"{wt_vanish['id']}.yaml"
    orig_verify_seed = requests._verify_pending_seed_ready

    def _delete_before_reread(
        rec_path: Path, orig_f: dict[str, Any], res_wt: dict[str, Any],
    ) -> None:
        orig_verify_seed(rec_path, orig_f, res_wt)
        if rec_path == vanish_path and rec_path.exists():
            rec_path.unlink()

    monkeypatch.setattr(requests, "_verify_pending_seed_ready", _delete_before_reread)
    with pytest.raises(requests.CreationRequestFailure) as vanish_exc:
        requests.reconcile_pending(config, "logical:vanish-reread", no_pair_facts)
    assert vanish_exc.value.status == "pending"
    assert requests.inspect(config, "logical:vanish-reread")["status"] == "pending"  # type: ignore[index]
    monkeypatch.setattr(requests, "_verify_pending_seed_ready", orig_verify_seed)

    # 6. Terminal transition also enforces validate_record (mutation authority) before marking terminal!
    with pytest.raises(OSError):
        requests.create(config, "logical:term-mut-auth", no_pair_facts, interrupt_with_nonce)
    wt_tm = calls[-1]
    tm_path = records / f"{wt_tm['id']}.yaml"
    tm_data = json.loads(tm_path.read_text())
    tm_data["status"] = "finalized"
    tm_path.write_text(json.dumps(tm_data))
    with pytest.raises(RuntimeError, match="mutation authority refused"):
        requests.reconcile_pending(
            config, "logical:term-mut-auth", no_pair_facts,
            validate_record=_reject_mutation,
            validate_replay=lambda _rec, _rcpt: None,
        )
    assert requests.inspect(config, "logical:term-mut-auth")["status"] == "pending"  # type: ignore[index]

    # 7. Interleaving: record flips to finalizing between fresh check and _owner_record() -> pending!
    with pytest.raises(OSError):
        requests.create(config, "logical:fin-race", no_pair_facts, interrupt_with_nonce)
    wt_race = calls[-1]
    race_path = records / f"{wt_race['id']}.yaml"
    orig_owner_record = requests._owner_record

    def _flip_to_finalizing_on_owner_read(
        wt: dict[str, Any], recs: Path, proj: str,
    ) -> tracking.WorktreeRecord:
        if wt.get("id") == wt_race["id"]:
            d = json.loads(race_path.read_text())
            d["status"] = "finalizing"
            race_path.write_text(json.dumps(d))
        return orig_owner_record(wt, recs, proj)

    monkeypatch.setattr(requests, "_owner_record", _flip_to_finalizing_on_owner_read)
    with pytest.raises(requests.CreationRequestFailure) as race_exc:
        requests.reconcile_pending(config, "logical:fin-race", no_pair_facts)
    assert race_exc.value.status == "pending"
    assert requests.inspect(config, "logical:fin-race")["status"] == "pending"  # type: ignore[index]
    monkeypatch.setattr(requests, "_owner_record", orig_owner_record)

    # 8. Busy creator lease with mismatched facts -> conflict (NOT pending)!
    entered_busy, release_busy = Event(), Event()

    def _busy_creator(reserve: Reserve) -> dict[str, Any]:
        out = allocate(lambda wt: reserve({**wt, "creation_nonce": f"nonce-{wt['id']}"}))
        entered_busy.set()
        assert release_busy.wait(5)
        return out

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut_busy = pool.submit(requests.create, config, "logical:busy-conflict", no_pair_facts, _busy_creator)
        assert entered_busy.wait(5)
        try:
            with pytest.raises(requests.CreationRequestFailure) as busy_conf:
                requests.reconcile_pending(
                    config, "logical:busy-conflict", {**no_pair_facts, "anchor": "different"},
                )
            assert busy_conf.value.status == "conflict"
        finally:
            release_busy.set()
        assert fut_busy.result()["creation"]["status"] == "complete"

    # 9. Completed-key replay runs outside SQLite writer transaction so unrelated keys never block!
    entered_rep, release_rep = Event(), Event()

    def _slow_replay_validator(_rec: tracking.WorktreeRecord) -> None:
        entered_rep.set()
        assert release_rep.wait(5)

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut_rep = pool.submit(
            requests.reconcile_pending, config, "logical:busy-conflict", no_pair_facts,
            validate_record=_slow_replay_validator,
        )
        assert entered_rep.wait(5)
        try:
            other = requests.create(config, "logical:unrelated-during-replay", no_pair_facts, allocate)
            assert other["creation"]["status"] == "complete"
        finally:
            release_rep.set()
        assert fut_rep.result()["creation"]["replayed"] is True

    # 10. Anchor-kind pairing intent persists across binding drift (removing external binding later
    #     must NOT allow promoting an incomplete anchor-paired allocation)!
    anchor_path = records.parent / "anchor-knowledge"
    monkeypatch.setattr(
        state_root,
        "resolve_state_root",
        lambda _cfg: state_root.StateRoot(
            path=str(anchor_path), source="knowledge_repo",
            repo="anchor-repo", stateless=True, requires_external=True, bound=True,
        ),
    )
    monkeypatch.setattr(
        repos_mod, "find_repo", lambda _name: SimpleNamespace(repo_class="reference"),
    )
    with pytest.raises(OSError):
        requests.create(config, "logical:anchor-drift", pair_facts, interrupt_with_nonce)
    wt_anchor = calls[-1]
    anchor_rec_path = records / f"{wt_anchor['id']}.yaml"

    # Binding is later removed (self-hosted, requires_external=False)!
    monkeypatch.setattr(
        state_root,
        "resolve_state_root",
        lambda _cfg: state_root.StateRoot(
            path=str(records.parent), source="launch_repo",
            repo="worker", stateless=False, requires_external=False, bound=True,
        ),
    )
    with pytest.raises(requests.CreationRequestFailure) as drift_exc:
        requests.reconcile_pending(config, "logical:anchor-drift", pair_facts)
    assert drift_exc.value.status == "pending"

    # Wrong anchor destination still stays pending!
    adata = json.loads(anchor_rec_path.read_text())
    adata.update({
        "pair_id": "pair-a", "pair_role": "harness", "pair_kind": "anchor",
        "pair_ref": "test/other-repo/anchor-knowledge",
    })
    anchor_rec_path.write_text(json.dumps(adata))
    with pytest.raises(requests.CreationRequestFailure) as wrong_dest_exc:
        requests.reconcile_pending(config, "logical:anchor-drift", pair_facts)
    assert wrong_dest_exc.value.status == "pending"

    # Exact retained anchor destination promotes cleanly even after binding drift!
    adata["pair_ref"] = "test/anchor-repo/anchor-knowledge"
    anchor_rec_path.write_text(json.dumps(adata))
    reconciled_anchor = requests.reconcile_pending(config, "logical:anchor-drift", pair_facts)
    assert reconciled_anchor["creation"]["reconciled"] is True

    # 11. Late finalization serialized under _RecordLock: finalization marks status='finalizing'
    #     after validate_record returns and before Phase 3 publishes -> stays pending!
    with pytest.raises(OSError):
        requests.create(config, "logical:late-fin-lock", no_pair_facts, interrupt_with_nonce)
    wt_lf = calls[-1]
    lf_path = records / f"{wt_lf['id']}.yaml"
    entered_val, fin_done = Event(), Event()

    def _pause_in_validate(_rec: tracking.WorktreeRecord) -> None:
        entered_val.set()
        assert fin_done.wait(5)

    def _finalize_under_record_lock() -> None:
        assert entered_val.wait(5)
        with tracking._RecordLock(lf_path, require_sidecar=True):
            d = json.loads(lf_path.read_text())
            d["status"] = "finalizing"
            lf_path.write_text(json.dumps(d))
        fin_done.set()

    with ThreadPoolExecutor(max_workers=1) as pool:
        fin_fut = pool.submit(_finalize_under_record_lock)
        with pytest.raises(requests.CreationRequestFailure) as lf_exc:
            requests.reconcile_pending(
                config, "logical:late-fin-lock", no_pair_facts,
                validate_record=_pause_in_validate,
            )
        fin_fut.result()
    assert lf_exc.value.status == "pending"
    assert requests.inspect(config, "logical:late-fin-lock")["status"] == "pending"  # type: ignore[index]


@pytest.mark.guard
def test_reconcile_completed_identity_first_inverse_drift_machine_projection_and_cli_entrypoint(
    allocation: Allocation, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:
    """Covers completed-receipt identity-first verification (missing/replaced never terminalize),
    inverse binding drift honoring retained required:false, machine-identity fields in reconciled
    worktree output for `run` claim settlement, and unrouted real CLI main() entrypoint."""
    import agent_worktrees.__main__ as main
    from agent_worktrees import state_root, worktree_ops_cli

    config, base_facts, allocate, calls, records = allocation
    no_pair_facts = {**base_facts, "kind": "session", "no_pair": True}

    # 1. Completed receipt: missing checkout OR missing record stays pending (NEVER terminalizes!),
    #    and a replaced finalized record raises conflict (NEVER terminalizes)!
    created = requests.create(config, "logical:comp-missing-dir", no_pair_facts, allocate)
    Path(created["worktree"]["path"]).rmdir()
    with pytest.raises(requests.CreationRequestFailure) as dir_exc:
        requests.reconcile_pending(config, "logical:comp-missing-dir", no_pair_facts)
    assert dir_exc.value.status == "pending"
    assert requests.inspect(config, "logical:comp-missing-dir")["status"] == "complete"  # type: ignore[index]

    created2 = requests.create(config, "logical:comp-replaced-fin", no_pair_facts, allocate)
    rep_path = records / f"{created2['worktree']['id']}.yaml"
    rep_data = json.loads(rep_path.read_text())
    rep_data["creation_nonce"] = "replacement-nonce"
    rep_data["status"] = "finalized"
    rep_path.write_text(json.dumps(rep_data))
    with pytest.raises(requests.CreationRequestFailure) as rep_exc:
        requests.reconcile_pending(config, "logical:comp-replaced-fin", no_pair_facts)
    assert rep_exc.value.status == "conflict"
    assert requests.inspect(config, "logical:comp-replaced-fin")["status"] == "complete"  # type: ignore[index]

    created3 = requests.create(config, "logical:comp-missing-rec", no_pair_facts, allocate)
    (records / f"{created3['worktree']['id']}.yaml").unlink()
    with pytest.raises(requests.CreationRequestFailure) as mrec_exc:
        requests.reconcile_pending(config, "logical:comp-missing-rec", no_pair_facts)
    assert mrec_exc.value.status == "pending"
    assert requests.inspect(config, "logical:comp-missing-rec")["status"] == "complete"  # type: ignore[index]

    # 2. Inverse binding drift: created when requires_external=False (retaining required:false),
    #    then external knowledge binding added before reconciliation -> still promotes cleanly!
    pair_opt_facts = {**base_facts, "kind": "session", "no_pair": False}
    monkeypatch.setattr(
        state_root,
        "resolve_state_root",
        lambda _cfg: state_root.StateRoot(
            path=str(records.parent), source="launch_repo",
            repo="worker", stateless=False, requires_external=False, bound=True,
        ),
    )

    def interrupt_with_machine(reserve: Reserve) -> NoReturn:
        wt = {
            "id": f"mach-{len(calls)}", "repo": "worker",
            "path": str(records.parent / f"mach-co-{len(calls)}"),
            "branch": f"worktree/mach-{len(calls)}",
        }
        reserve({**wt, "creation_nonce": f"nonce-{wt['id']}"})
        calls.append(wt)
        Path(wt["path"]).mkdir()
        (records / f"{wt['id']}.yaml").write_text(json.dumps({
            "worktree_id": wt["id"], "repo": wt["repo"],
            "worktree_path": wt["path"], "branch": wt["branch"],
            "status": "active", "creation_nonce": f"nonce-{wt['id']}",
            "machine": "host-box", "platform": "windows",
            "machine_identity_version": 1, "environment": "windows",
            "execution_machine": "host-box-win",
        }))
        raise OSError("lost before complete")

    with pytest.raises(OSError):
        requests.create(config, "logical:inverse-drift", pair_opt_facts, interrupt_with_machine)

    # Now add external state-root binding AFTER creation!
    monkeypatch.setattr(
        state_root,
        "resolve_state_root",
        lambda _cfg: state_root.StateRoot(
            path=str(records.parent / "new-knowledge"), source="knowledge_repo",
            repo="knowledge", stateless=True, requires_external=True, bound=True,
        ),
    )
    reconciled_inv = requests.reconcile_pending(config, "logical:inverse-drift", pair_opt_facts)
    assert reconciled_inv["creation"]["reconciled"] is True

    # 3. Reconciled output carries machine identity fields so `run` settles its resource claim!
    inv_record = tracking.load_record(records / f"{reconciled_inv['worktree']['id']}.yaml")
    assert reconciled_inv["worktree"]["machine"] == inv_record.machine
    assert reconciled_inv["worktree"]["execution_machine"] == inv_record.execution_machine
    claim = worktree_ops_cli._claim_from_run_output(json.dumps(reconciled_inv))
    assert claim is not None
    assert claim.kind == "worktree"
    assert claim.ref == f"{inv_record.execution_machine}/worker/{inv_record.worktree_id}"

    # 4. Real CLI entrypoint main() from an unrouted directory (no registered project) emits
    #    creation.status == 'invalid' and exits 1 BEFORE project routing!
    unrouted_dir = tmp_path / "unrouted-cwd"
    unrouted_dir.mkdir()
    monkeypatch.chdir(unrouted_dir)
    monkeypatch.setattr(main, "_resolve_active_project", lambda _p=None: (None, None))
    rc = main.main(["create", "--no-owner", "--reconcile-pending", "--json"])
    assert rc == 1
    cli_out = json.loads(capfd.readouterr().out)
    assert cli_out["creation"]["status"] == "invalid"

    # 5. Ordinary create() replay: replaced finalized record raises conflict (NEVER terminal!),
    #    missing checkout sets lifecycle_verified=False, verified finalized sets lifecycle_verified=True,
    #    and replay/pending retries invoke resolve_state_root 0 times!
    resolve_calls = 0

    def _counting_state_root(_cfg: cfg.Config) -> state_root.StateRoot:
        nonlocal resolve_calls
        resolve_calls += 1
        return state_root.StateRoot(
            path=str(records.parent), source="launch_repo",
            repo="worker", stateless=False, requires_external=False, bound=True,
        )

    monkeypatch.setattr(state_root, "resolve_state_root", _counting_state_root)
    c_fresh = requests.create(config, "logical:ord-replay", pair_opt_facts, allocate)
    assert resolve_calls == 1
    # Completed replay does NOT re-capture live pairing state!
    requests.create(config, "logical:ord-replay", pair_opt_facts, allocate)
    assert resolve_calls == 1

    # Replaced finalized record in ordinary create() replay raises conflict (NOT terminal)!
    ord_path = records / f"{c_fresh['worktree']['id']}.yaml"
    ord_data = json.loads(ord_path.read_text())
    ord_data["creation_nonce"] = "replaced-nonce"
    ord_data["status"] = "finalized"
    ord_path.write_text(json.dumps(ord_data))
    with pytest.raises(requests.CreationRequestFailure) as ord_conf:
        requests.create(config, "logical:ord-replay", pair_opt_facts, allocate)
    assert ord_conf.value.status == "conflict"
    assert requests.inspect(config, "logical:ord-replay")["status"] == "complete"  # type: ignore[index]

    # Missing checkout in ordinary create() replay marks lifecycle_verified=False!
    c_miss = requests.create(config, "logical:ord-miss-dir", no_pair_facts, allocate)
    Path(c_miss["worktree"]["path"]).rmdir()
    with pytest.raises(requests.CreationRequestFailure) as ord_miss:
        requests.create(config, "logical:ord-miss-dir", no_pair_facts, allocate)
    assert ord_miss.value.status == "terminal"
    assert ord_miss.value.payload()["creation"]["lifecycle_verified"] is False

    # Verified finalized record with matching nonce marks lifecycle_verified=True!
    c_fin = requests.create(config, "logical:ord-fin", no_pair_facts, allocate)
    fin_p = records / f"{c_fin['worktree']['id']}.yaml"
    fin_d = json.loads(fin_p.read_text())
    fin_d["status"] = "finalized"
    fin_p.write_text(json.dumps(fin_d))
    with pytest.raises(requests.CreationRequestFailure) as ord_fin:
        requests.create(config, "logical:ord-fin", no_pair_facts, allocate)
    assert ord_fin.value.status == "terminal"
    assert ord_fin.value.payload()["creation"]["lifecycle_verified"] is True

    # 6. Companion checkout directory missing while active reciprocal companion YAML exists -> pending!
    from agent_worktrees import paired_claims, repos as repos_mod

    monkeypatch.setattr(
        state_root,
        "resolve_state_root",
        lambda _cfg: state_root.StateRoot(
            path=str(records.parent / "k-anchor"), source="knowledge_repo",
            repo="knowledge", stateless=True, requires_external=True, bound=True,
        ),
    )
    monkeypatch.setattr(repos_mod, "find_repo", lambda _name: SimpleNamespace(repo_class="knowledge"))
    with pytest.raises(OSError):
        requests.create(config, "logical:missing-sib-dir", pair_opt_facts, interrupt_with_machine)
    sib_wt = calls[-1]
    sib_rec_path = records / f"{sib_wt['id']}.yaml"
    sdata = json.loads(sib_rec_path.read_text())
    sdata.update({
        "pair_id": "pair-sib", "pair_role": "harness",
        "pair_ref": "test/knowledge/comp-k", "pair_kind": "worktree",
    })
    sib_rec_path.write_text(json.dumps(sdata))
    missing_comp_dir = records.parent / "nonexistent-companion-checkout"
    monkeypatch.setattr(
        paired_claims,
        "reciprocal_sibling",
        lambda _rec: SimpleNamespace(
            status="active", repo="knowledge", worktree_path=str(missing_comp_dir),
        ),
    )
    with pytest.raises(requests.CreationRequestFailure) as sib_dir_exc:
        requests.reconcile_pending(config, "logical:missing-sib-dir", pair_opt_facts)
    assert sib_dir_exc.value.status == "pending"
    assert "companion checkout directory is missing" in str(sib_dir_exc.value)

    # 7. Completed --no-owner allocation that later gains an owner and is finalized -> conflict (NOT terminal)!
    unowned_facts = {**no_pair_facts, "owner_ref": None}
    c_unowned = requests.create(config, "logical:unowned-gain-owner", unowned_facts, allocate)
    u_path = records / f"{c_unowned['worktree']['id']}.yaml"
    u_data = json.loads(u_path.read_text())
    u_data["owner_ref"] = "machine/controller/new-owner"
    u_data["status"] = "finalized"
    u_path.write_text(json.dumps(u_data))
    with pytest.raises(requests.CreationRequestFailure) as u_conf:
        requests.create(config, "logical:unowned-gain-owner", unowned_facts, allocate)
    assert u_conf.value.status == "conflict"
    assert requests.inspect(config, "logical:unowned-gain-owner")["status"] == "complete"  # type: ignore[index]

    # 8. Tool roster readiness: when copilot_plugin_profile is configured and prepare_tool_roster fails,
    #    reconciliation stays pending rather than publishing complete with unfinished roster prep!
    from dataclasses import replace
    from agent_worktrees import local_cache_refresh

    profile_config = replace(
        config,
        repos={
            config.repo_name: cfg.RepoConfig(
                anchor=str(tmp_path / "no-git-anchor"),
                worktree_root=str(tmp_path / "worktrees"),
                copilot_plugin_profile="strict-tools",
            )
        },
    )
    with pytest.raises(OSError):
        requests.create(profile_config, "logical:roster-gap", no_pair_facts, interrupt_with_machine)
    roster_should_fail = {"fail": True}
    roster_calls: list[str] = []

    def _stub_prepare_roster(repo_root: str | Path, *, config: cfg.Config | None = None, **_kw: Any) -> None:
        _ = config
        roster_calls.append(str(repo_root))
        if roster_should_fail["fail"]:
            raise local_cache_refresh.ToolRosterAdmissionError("tool roster interrupted")

    monkeypatch.setattr(local_cache_refresh, "prepare_tool_roster", _stub_prepare_roster)
    with pytest.raises(requests.CreationRequestFailure) as roster_exc:
        requests.reconcile_pending(profile_config, "logical:roster-gap", no_pair_facts)
    assert roster_exc.value.status == "pending"
    assert "tool roster preparation is incomplete" in str(roster_exc.value)
    assert len(roster_calls) == 1
    roster_should_fail["fail"] = False
    rec_roster = requests.reconcile_pending(profile_config, "logical:roster-gap", no_pair_facts)
    assert rec_roster["creation"]["reconciled"] is True
    assert len(roster_calls) == 2

    # 9. Git checkout family verification on BOTH pending AND completed reconciliation:
    #    empty directory or unrelated Git repo replacing the checkout raises conflict!
    import shutil

    real_anchor = tmp_path / "real-anchor"
    real_anchor.mkdir()
    for git_args in (
        ["init", "-q", "--initial-branch=main"],
        ["-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "--allow-empty", "-qm", "init"],
    ):
        subprocess.run(
            ["git", "-C", str(real_anchor), *git_args], check=True,
            capture_output=True, text=True, timeout=15, **no_window_kwargs(),
        )
    git_cfg = replace(
        config,
        repos={
            config.repo_name: cfg.RepoConfig(
                anchor=str(real_anchor),
                worktree_root=str(tmp_path / "git-worktrees"),
            )
        },
    )
    git_facts = {**no_pair_facts, "anchor": str(real_anchor)}
    wt_real_dir = tmp_path / "git-worktrees" / "git-wt-1"
    wt_real_dir.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "-C", str(real_anchor), "worktree", "add", "-q", "-b", "worktree/git-wt-1", str(wt_real_dir)],
        check=True, capture_output=True, text=True, timeout=15, **no_window_kwargs(),
    )

    def _alloc_real_git(reserve: Reserve) -> NoReturn:
        wt = {
            "id": "git-wt-1", "repo": "worker",
            "path": str(wt_real_dir), "branch": "worktree/git-wt-1",
        }
        reserve({**wt, "creation_nonce": "nonce-git-wt-1"})
        (records / "git-wt-1.yaml").write_text(json.dumps({
            "worktree_id": "git-wt-1", "repo": "worker",
            "worktree_path": str(wt_real_dir), "branch": "worktree/git-wt-1",
            "status": "active", "creation_nonce": "nonce-git-wt-1",
        }))
        raise OSError("interrupted after git worktree add")

    with pytest.raises(OSError):
        requests.create(git_cfg, "logical:git-family", git_facts, _alloc_real_git)

    # Replace registered checkout with an empty directory -> pending reconciliation refuses with conflict!
    backup_dir = tmp_path / "git-wt-1-backup"
    wt_real_dir.rename(backup_dir)
    wt_real_dir.mkdir()
    with pytest.raises(requests.CreationRequestFailure) as empty_exc:
        requests.reconcile_pending(git_cfg, "logical:git-family", git_facts)
    assert empty_exc.value.status == "conflict"

    # Replace with an unrelated Git repository -> pending reconciliation refuses with conflict!
    subprocess.run(
        ["git", "-C", str(wt_real_dir), "init", "-q", "--initial-branch=main"],
        check=True, capture_output=True, text=True, timeout=15, **no_window_kwargs(),
    )
    with pytest.raises(requests.CreationRequestFailure) as foreign_exc:
        requests.reconcile_pending(git_cfg, "logical:git-family", git_facts)
    assert foreign_exc.value.status == "conflict"

    # Restore real registered worktree -> pending reconciliation succeeds!
    shutil.rmtree(wt_real_dir)
    backup_dir.rename(wt_real_dir)
    rec_git = requests.reconcile_pending(git_cfg, "logical:git-family", git_facts)
    assert rec_git["creation"]["reconciled"] is True

    # Completed-row reconciliation ALSO rejects an unrelated Git repo replacing the checkout!
    wt_real_dir.rename(backup_dir)
    wt_real_dir.mkdir()
    subprocess.run(
        ["git", "-C", str(wt_real_dir), "init", "-q", "--initial-branch=main"],
        check=True, capture_output=True, text=True, timeout=15, **no_window_kwargs(),
    )
    with pytest.raises(requests.CreationRequestFailure) as comp_foreign_exc:
        requests.reconcile_pending(git_cfg, "logical:git-family", git_facts)
    assert comp_foreign_exc.value.status == "conflict"

    # 10. Direct bare anchor layout (HEAD + objects at root, no .git child) ALSO verifies checkout family!
    bare_anchor = tmp_path / "bare-anchor.git"
    subprocess.run(
        ["git", "clone", "--bare", "-q", str(real_anchor), str(bare_anchor)],
        check=True, capture_output=True, text=True, timeout=15, **no_window_kwargs(),
    )
    assert not (bare_anchor / ".git").exists() and (bare_anchor / "HEAD").is_file()
    bare_cfg = replace(
        config,
        repos={
            config.repo_name: cfg.RepoConfig(
                anchor=str(bare_anchor),
                worktree_root=str(tmp_path / "bare-worktrees"),
            )
        },
    )
    bare_facts = {**no_pair_facts, "anchor": str(bare_anchor)}
    bare_wt_dir = tmp_path / "bare-worktrees" / "bare-wt-1"
    bare_wt_dir.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "--git-dir", str(bare_anchor), "worktree", "add", "-q", "-b", "worktree/bare-wt-1", str(bare_wt_dir), "main"],
        check=True, capture_output=True, text=True, timeout=15, **no_window_kwargs(),
    )

    def _alloc_bare_git(reserve: Reserve) -> NoReturn:
        wt = {
            "id": "bare-wt-1", "repo": "worker",
            "path": str(bare_wt_dir), "branch": "worktree/bare-wt-1",
        }
        reserve({**wt, "creation_nonce": "nonce-bare-wt-1"})
        (records / "bare-wt-1.yaml").write_text(json.dumps({
            "worktree_id": "bare-wt-1", "repo": "worker",
            "worktree_path": str(bare_wt_dir), "branch": "worktree/bare-wt-1",
            "status": "active", "creation_nonce": "nonce-bare-wt-1",
        }))
        raise OSError("interrupted after bare git worktree add")

    with pytest.raises(OSError):
        requests.create(bare_cfg, "logical:bare-git-family", bare_facts, _alloc_bare_git)

    bare_backup = tmp_path / "bare-wt-1-backup"
    bare_wt_dir.rename(bare_backup)
    bare_wt_dir.mkdir()
    with pytest.raises(requests.CreationRequestFailure) as bare_empty_exc:
        requests.reconcile_pending(bare_cfg, "logical:bare-git-family", bare_facts)
    assert bare_empty_exc.value.status == "conflict"

    shutil.rmtree(bare_wt_dir)
    bare_backup.rename(bare_wt_dir)
    rec_bare = requests.reconcile_pending(bare_cfg, "logical:bare-git-family", bare_facts)
    assert rec_bare["creation"]["reconciled"] is True


@pytest.mark.skipif(
    os.environ.get("AGENT_WORKTREES_CREATION_NATIVE") != "1",
    reason="opt-in native cross-process creator-lease boundary",
)
@pytest.mark.timeout(120)
def test_native_two_process_reconcile_pending_refuses_live_creator_then_recovers_interrupted(
    tmp_path: Path,
) -> None:
    """Two-process boundary test: Process 2 refuses --reconcile-pending while Process 1 holds the
    real OS creator lease over a durable checkout + YAML, then reconciles cleanly preserving the
    original worktree ID and creation nonce after Process 1 is hard-killed."""
    anchor = tmp_path / "anchor"
    anchor.mkdir()
    for arguments in (
        ["init", "-q", "--initial-branch=main"],
        ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
         "commit", "--allow-empty", "-qm", "fixture"],
        ["remote", "add", "origin", str(anchor)],
    ):
        subprocess.run(
            ["git", "-C", str(anchor), *arguments], check=True,
            capture_output=True, text=True, timeout=15, **no_window_kwargs(),
        )
    driver = Path(__file__).with_name("workspace_owner_fixture.py")
    base_argv = [
        sys.executable, str(driver), str(tmp_path),
        "create", "--system", "--name", "fixture", "--no-owner", "--no-pair",
        "--creation-key", "logical:two-proc", "--json",
    ]
    reconcile_argv = [*base_argv, "--reconcile-pending"]
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")

    leader = subprocess.Popen(
        base_argv,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env={**env, "FIXTURE_PAUSE_AFTER_RECORD": "1"}, **no_window_kwargs(),
    )
    try:
        deadline = time.monotonic() + 20
        while not (tmp_path / "recorded").exists():
            assert leader.poll() is None, "creator exited before recording durable allocation"
            assert time.monotonic() < deadline, "creator did not reach post-record pause"
            time.sleep(0.05)
        recorded = json.loads((tmp_path / "recorded").read_text(encoding="utf-8"))

        # While Process 1 holds the OS lease, Process 2 MUST refuse reconciliation with exit 3 (pending)!
        busy = subprocess.run(
            reconcile_argv, capture_output=True, text=True, env=env, timeout=40, **no_window_kwargs(),
        )
        assert busy.returncode == 3, busy.stderr
        busy_payload = json.loads(busy.stdout)
        assert busy_payload["creation"]["status"] == "pending"
    finally:
        (tmp_path / "interrupt").write_text("kill")
        try:
            leader.communicate(timeout=20)
        except subprocess.TimeoutExpired:
            leader.kill()
            leader.communicate(timeout=5)
            raise
    assert leader.returncode == 99

    # After Process 1 exits without committing complete, Process 2 reconciles the exact original allocation!
    recovered = subprocess.run(
        reconcile_argv, capture_output=True, text=True, env=env, timeout=40, **no_window_kwargs(),
    )
    assert recovered.returncode == 0, recovered.stderr
    rec_payload = json.loads(recovered.stdout)
    assert rec_payload["creation"]["status"] == "complete"
    assert rec_payload["creation"]["replayed"] is True
    assert rec_payload["creation"]["reconciled"] is True
    assert rec_payload["worktree"]["id"] == recorded["id"]
    record = tracking.load_record(tmp_path / "state" / "worktrees" / f"{recorded['id']}.yaml")
    assert record.creation_nonce == recorded["nonce"]
    assert len(list((tmp_path / "worktrees").iterdir())) == 1
    assert len(list((tmp_path / "state" / "worktrees").glob("*.yaml"))) == 1
