"""Checkout dehydration recovery and branch reservation round trips."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_worktrees import checkout_hydration as hydration
from agent_worktrees import checkout_hydration_catalog as catalog
from agent_worktrees import config as cfg
from agent_worktrees import git_ops, tracking
from test_checkout_hydration import (
    WT_ID, _assert_worktree_config, _git, _registered, _write_worktree_config, env as env,
)


def _failing_remove(monkeypatch: pytest.MonkeyPatch, before: object = None) -> None:
    real = hydration._git

    def fake(
        cwd: Path, *args: str, check: bool = True, timeout: float = 60,
    ) -> subprocess.CompletedProcess[str]:
        if args[:2] == ("worktree", "remove"):
            if callable(before):
                before()
            return subprocess.CompletedProcess(["git", *args], 128, "", "fatal: simulated failure")
        return real(cwd, *args, check=check, timeout=timeout)

    monkeypatch.setattr(hydration, "_git", fake)


def test_failed_removal_with_partial_checkout_keeps_the_catalog(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with monkeypatch.context() as patch:
        _failing_remove(patch, before=lambda: (env.checkout / "wip.txt").unlink())
        with pytest.raises(hydration.HydrationRefused) as caught:
            hydration.dehydrate(WT_ID, env.config)
    assert caught.value.code == "remove-failed"
    assert caught.value.details["report"]["state"] == "hold" and env.entry.exists()
    assert (catalog.read_entry(env.entry) or {})["stage"] == catalog.STAGE_REMOVING
    assert hydration.reconcile(WT_ID, env.config)["state"] == "hold" and env.entry.exists()


def test_failed_removal_of_intact_checkout_rolls_back(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _failing_remove(monkeypatch)
    with pytest.raises(hydration.HydrationRefused) as caught:
        hydration.dehydrate(WT_ID, env.config)
    assert caught.value.code == "remove-failed"
    assert caught.value.details["report"]["reconciled"] == "interrupted-dehydrate-rolled-back"
    assert env.checkout.exists() and not env.entry.exists()


def test_ledger_branch_stays_held_when_catalog_disagrees(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: env.config)
    hydration.dehydrate(WT_ID, env.config)
    entry = catalog.read_entry(env.entry) or {}
    entry["git"]["branch"] = "other"
    catalog.write_entry(env.entry, entry)
    _git(env.anchor, "branch", "other", env.head)
    assert catalog.dehydrated_branch_holder(env.anchor, env.branch, env.config) == WT_ID
    assert git_ops.delete_branch(env.branch, cwd=env.anchor, force=True) is False
    assert git_ops.force_branch(env.branch, "main", cwd=env.anchor, config=env.config) is not None
    assert _git(env.anchor, "rev-parse", env.branch) == env.head


def _with_pr_head(env: SimpleNamespace, branch: str) -> None:
    record = tracking.load_record(env.ledger)
    record.prs = [tracking.PRRecord(state="open", branch=branch, head_sha=env.head)]
    tracking.save_record(record, env.ledger)
    _git(env.anchor, "branch", branch, env.head)


def test_dehydrated_pr_head_branch_is_reserved(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import finalize, pr_rewrite

    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: env.config)
    _with_pr_head(env, "feature/pr-x")
    hydration.dehydrate(WT_ID, env.config)
    refused = git_ops.force_branch("feature/pr-x", "main", cwd=env.anchor, config=env.config)
    assert refused is not None and WT_ID in refused
    assert git_ops.force_branch("feature/pr-x", "main", cwd=env.anchor) is not None  # default config lookup
    assert git_ops.delete_branch("feature/pr-x", cwd=env.anchor, force=True) is False
    assert _git(env.anchor, "rev-parse", "feature/pr-x") == env.head
    # Every snapshot-publication site routes its local-head write through force_branch.
    import inspect

    from agent_worktrees import pr_ops
    for module in (pr_ops, finalize, pr_rewrite):
        source = inspect.getsource(module)
        assert '"branch", "-f"' not in source and "force_branch(" in source
    hydration.rehydrate(WT_ID, env.config)
    assert git_ops.force_branch("feature/pr-x", "main", cwd=env.anchor, config=env.config) is None


def test_root_change_plus_lost_tracking_uses_the_root_registry(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_worktrees import claimant

    env.config.machine = "fixture"
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: env.config)
    monkeypatch.setattr(claimant, "_claimant_is_local", lambda *_a: True)
    monkeypatch.setattr(claimant, "_record_execution_conflicts", lambda *_a: False)
    hydration.dehydrate(WT_ID, env.config)
    assert catalog.registered_roots("sample") == [env.root]
    moved = tmp_path / "new-root"
    moved.mkdir()
    env.config.default_repo.worktree_root = str(moved)
    env.ledger.unlink()

    report = hydration.recover(env.config)
    assert [(r["catalog"], r["verdict"]) for r in report["entries"]] == [(str(env.entry), "reconstructable")]
    assert catalog.dehydrated_branch_holder(env.anchor, env.branch, env.config) == WT_ID
    assert git_ops.delete_branch(env.branch, cwd=env.anchor, force=True) is False
    assert git_ops.force_branch(env.branch, "main", cwd=env.anchor, config=env.config) is not None
    assert claimant.local_claimant_alive(f"fixture/sample/{WT_ID}") is True
    assert _git(env.anchor, "rev-parse", env.branch) == env.head


def test_corrupt_root_registry_holds_every_branch(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: env.config)
    hydration.dehydrate(WT_ID, env.config)
    _git(env.anchor, "branch", "unrelated", env.head)
    (env.root.parent / "proj" / catalog.ROOTS_FILENAME).write_text("{oops", encoding="utf-8")
    assert git_ops.delete_branch("unrelated", cwd=env.anchor, force=True) is False
    assert any(item["verdict"] == "hold" for item in hydration.recover(env.config)["entries"])


def test_claimant_resolves_the_target_projects_own_catalog(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import claimant

    env.config.machine = "fixture"
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: env.config)
    monkeypatch.setattr(claimant, "_claimant_is_local", lambda *_a: True)
    monkeypatch.setattr(claimant, "_record_execution_conflicts", lambda *_a: False)
    hydration.dehydrate(WT_ID, env.config)
    env.ledger.unlink()
    adopted = SimpleNamespace(default_repo=SimpleNamespace(worktree_root=str(env.root), anchor=str(env.anchor)))
    monkeypatch.setattr(cfg, "load_project_config", lambda *_a, **_k: adopted)
    assert catalog.project_entry_state("adopted", WT_ID, env.config) == catalog.ENTRY_PRESENT
    assert claimant.local_claimant_alive(f"fixture/adopted/{WT_ID}") is True
    assert catalog.project_entry_state("adopted", "missing-id", env.config) == catalog.ENTRY_ABSENT

    def unresolvable(*_a: object, **_k: object) -> object:
        raise RuntimeError("project config unavailable")

    monkeypatch.setattr(cfg, "load_project_config", unresolvable)
    # The root registry is written before any entry, so it alone still answers.
    assert catalog.project_entry_state("adopted", WT_ID, env.config) == catalog.ENTRY_PRESENT
    assert catalog.project_entry_state("adopted", "missing-id", env.config) == catalog.ENTRY_ABSENT
    (cfg.project_dir("adopted") / catalog.ROOTS_FILENAME).write_text("{not json", encoding="utf-8")
    assert catalog.project_entry_state("adopted", "missing-id", env.config) == catalog.ENTRY_UNKNOWN
    assert claimant.local_claimant_alive("fixture/adopted/missing-id") is None


def _feature_sync_fixture(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: env.config)
    monkeypatch.setattr(tracking, "resolve_worktree_path", lambda *_a: str(env.anchor))
    _with_pr_head(env, "feature/shared")
    _git(env.anchor, "branch", "-f", "feature/shared", "main")
    _git(env.anchor, "update-ref", "refs/remotes/origin/feature/shared", env.head)


def test_dehydration_during_feature_fetch_wins(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import git_collab

    _feature_sync_fixture(env, monkeypatch)
    main_tip = _git(env.anchor, "rev-parse", "main")
    monkeypatch.setattr(git_ops, "fetch", lambda *_a, **_k: hydration.dehydrate(WT_ID, env.config))
    assert git_collab.manage_feature_branch("other", env.config, "shared", sync=True) is False
    assert env.entry.exists() and _git(env.anchor, "rev-parse", "feature/shared") == main_tip


def test_branch_writes_wait_for_an_in_flight_dehydration(env: SimpleNamespace) -> None:
    import threading

    done: list[object] = []
    with catalog.reservation_lock(env.anchor):
        worker = threading.Thread(target=lambda: done.append(hydration.dehydrate(WT_ID, env.config)))
        worker.start()
        worker.join(1.5)
        assert worker.is_alive() and not env.entry.exists() and env.checkout.exists()
    worker.join(60)
    assert done and env.entry.exists() and not env.checkout.exists()


def test_agenda_created_while_waiting_for_the_reservation_refuses(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = catalog.reservation_lock

    @contextmanager
    def slow(cwd: str | Path) -> Iterator[None]:
        (env.checkout / ".effort-agenda").mkdir()  # ignored, so status stays clean
        with real(cwd):
            yield

    monkeypatch.setattr(catalog, "reservation_lock", slow)
    with pytest.raises(hydration.HydrationRefused) as caught:
        hydration.dehydrate(WT_ID, env.config)
    assert caught.value.code == "retained-data"
    assert (env.checkout / ".effort-agenda").is_dir() and _registered(env) and not env.entry.exists()


def test_common_dir_probe_ignores_an_inherited_git_dir(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-q")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    common = catalog._common_dir(env.anchor)
    assert common is not None and Path(common).resolve() == (env.anchor / ".git").resolve()


def test_config_load_failure_refuses_branch_mutation(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _git(env.anchor, "branch", "unrelated", env.head)

    def broken(*_a: object, **_k: object) -> object:
        raise RuntimeError("config unavailable")

    monkeypatch.setattr(cfg, "load_config", broken)
    with pytest.raises(catalog.CatalogError):
        catalog.dehydrated_branch_holder(env.anchor, "unrelated")
    assert git_ops.delete_branch("unrelated", cwd=env.anchor, force=True) is False
    refused = git_ops.force_branch("unrelated", "main", cwd=env.anchor)
    assert refused is not None and "cannot verify" in refused
    assert _git(env.anchor, "rev-parse", "unrelated") == env.head


def test_foreign_anchor_keeps_the_receiving_reservation(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_worktrees import git_collab

    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: env.config)
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    _git(foreign, "init", "-q")
    hydration.dehydrate(WT_ID, env.config)
    entry = catalog.read_entry(env.entry) or {}
    entry["identity"]["anchor"] = str(foreign)
    entry["git"]["branch"] = "feature/shared"
    catalog.write_entry(env.entry, entry)
    _git(env.anchor, "branch", "feature/shared", env.head)
    for branch in (env.branch, "feature/shared"):
        assert catalog.dehydrated_branch_holder(env.anchor, branch, env.config) == WT_ID
        assert git_ops.delete_branch(branch, cwd=env.anchor, force=True) is False
        assert git_ops.force_branch(branch, "main", cwd=env.anchor, config=env.config) is not None
        assert _git(env.anchor, "rev-parse", branch) == env.head
    monkeypatch.setattr(tracking, "resolve_worktree_path", lambda *_a: str(env.anchor))
    assert git_collab.manage_feature_branch("other", env.config, "shared") is False
    assert _git(env.anchor, "rev-parse", "feature/shared") == env.head


def _config_file(checkout: Path) -> Path:
    return Path(_git(checkout, "rev-parse", "--path-format=absolute", "--git-path", "config.worktree"))


def test_retry_after_interrupted_catalog_retirement_keeps_newer_config(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_worktree_config(env)
    hydration.dehydrate(WT_ID, env.config)

    def boom(*_a: object) -> None:
        raise RuntimeError("crash before catalog retirement")

    with monkeypatch.context() as patch:
        patch.setattr(catalog, "delete_entry", boom)
        with pytest.raises(RuntimeError):
            hydration.rehydrate(WT_ID, env.config)
    entry = catalog.read_entry(env.entry) or {}
    assert entry["config_restored"] is True and (env.checkout / "wip.txt").exists()
    _git(env.checkout, "config", "--worktree", "core.newer", "kept")
    assert hydration.reconcile(WT_ID, env.config)["state"] == "hydrated"
    assert _git(env.checkout, "config", "--worktree", "core.newer") == "kept"
    assert not env.entry.exists()


def test_populated_checkout_with_differing_config_is_a_conflict(env: SimpleNamespace) -> None:
    _write_worktree_config(env)
    hydration.dehydrate(WT_ID, env.config)
    entry = catalog.read_entry(env.entry) or {}
    entry["stage"] = catalog.STAGE_REHYDRATING
    catalog.write_entry(env.entry, entry)
    _git(env.anchor, "worktree", "add", "-q", str(env.checkout), env.branch)
    _config_file(env.checkout).write_text("[core]\n\tnewer = kept\n", encoding="utf-8")
    report = hydration.reconcile(WT_ID, env.config)
    assert report["state"] == "hold" and "worktree-config-conflict" in report["reason"]
    assert _git(env.checkout, "config", "--worktree", "core.newer") == "kept" and env.entry.exists()


def test_files_without_index_keep_config_untouched(env: SimpleNamespace) -> None:
    _write_worktree_config(env)
    hydration.dehydrate(WT_ID, env.config)
    entry = catalog.read_entry(env.entry) or {}
    entry["stage"] = catalog.STAGE_REHYDRATING
    catalog.write_entry(env.entry, entry)
    _git(env.anchor, "worktree", "add", "-q", "--no-checkout", str(env.checkout), env.branch)
    (env.checkout / "a.txt").write_bytes(b"a\n")
    report = hydration.reconcile(WT_ID, env.config)
    assert report["state"] == "hold" and "rehydrate-partial" in report["reason"]
    assert not _config_file(env.checkout).exists()
    assert "config_restored" not in (catalog.read_entry(env.entry) or {})


def test_create_pr_reservation_refusal_stays_retryable(pr_repo: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from dataclasses import replace

    from agent_worktrees import pr_ops

    config, wid, wt, _remote = pr_repo
    config = replace(config, repos={config.repo_name: replace(
        config.default_repo, pr=replace(
            config.default_repo.pr, head_scheme="snapshot", api_base="https://example.com/gitea",
        ),
    )})
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: config)
    real = git_ops.force_branch
    calls: list[str] = []

    def reserved(name: str, target: str, *, cwd: str | Path, config: object = None) -> str | None:
        calls.append(name)
        if len(calls) == 1:
            return f"{name} is retained by dehydrated worktree fixture; rehydrate it first."
        return real(name, target, cwd=cwd, config=config)

    monkeypatch.setattr(git_ops, "force_branch", reserved)
    refused = pr_ops.create_pr(wid, config, title="Example contribution", open_pr=False)
    assert not refused["success"] and "rehydrate it first" in refused["error"]
    record = tracking.load_record(cfg.tracking_dir() / f"{wid}.yaml")
    assert not (record.pr and record.pr.creation and record.pr.creation.get("phase") == "publishing")
    result = pr_ops.create_pr(wid, config, title="Example contribution", open_pr=False)
    assert result["success"], result
    assert result["head_sha"] == git_ops.git("rev-parse", "HEAD", cwd=wt).stdout.strip()


def test_reverted_rehydrate_clears_the_config_marker(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_worktree_config(env)
    hydration.dehydrate(WT_ID, env.config)

    def boom(*_a: object) -> None:
        raise RuntimeError("crash before catalog retirement")

    with monkeypatch.context() as patch:
        patch.setattr(catalog, "delete_entry", boom)
        with pytest.raises(RuntimeError):
            hydration.rehydrate(WT_ID, env.config)
    assert (catalog.read_entry(env.entry) or {})["config_restored"] is True
    _git(env.anchor, "worktree", "remove", str(env.checkout))
    assert hydration.reconcile(WT_ID, env.config)["state"] == "dehydrated"
    assert "config_restored" not in (catalog.read_entry(env.entry) or {})
    assert hydration.rehydrate(WT_ID, env.config)["state"] == "hydrated"
    _assert_worktree_config(env)


def test_guarded_branch_writes_ignore_an_inherited_git_dir(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: env.config)
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-q", "-b", "main")
    _git(other, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "o")
    for repo in (env.anchor, other):
        _git(repo, "branch", "doomed", "HEAD")
        _git(repo, "branch", "moved", "HEAD")
    other_tip = _git(other, "rev-parse", "HEAD")
    with monkeypatch.context() as patch:
        patch.setenv("GIT_DIR", str(other / ".git"))
        assert git_ops.delete_branch("doomed", cwd=env.anchor, force=True) is True
        assert git_ops.force_branch("moved", env.head, cwd=env.anchor, config=env.config) is None
    assert "doomed" not in _git(env.anchor, "branch", "--list", "doomed")
    assert _git(env.anchor, "rev-parse", "moved") == env.head
    assert _git(other, "rev-parse", "doomed") == other_tip == _git(other, "rev-parse", "moved")


@pytest.mark.parametrize("key", ["http.https://example.invalid/.extraHeader", "credential.helper"])
def test_credential_config_refuses_without_values(env: SimpleNamespace, key: str) -> None:
    secret = "AUTHORIZATION: bearer s3cr3t-value"
    _git(env.anchor, "config", "extensions.worktreeConfig", "true")
    _git(env.checkout, "config", "--worktree", key, secret)
    with pytest.raises(hydration.HydrationRefused) as caught:
        hydration.dehydrate(WT_ID, env.config)
    report = caught.value.to_dict()
    assert caught.value.code == "credential-config"
    assert [k.lower() for k in report["keys"]] == [key.lower()]
    assert "s3cr3t" not in json.dumps(report) and "s3cr3t" not in str(caught.value)
    assert env.checkout.exists() and _registered(env) and not env.entry.exists()


def test_credential_config_added_before_removal_refuses(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    _git(env.anchor, "config", "extensions.worktreeConfig", "true")
    real = catalog.register_root

    def register(repo: str, root: Any) -> None:
        real(repo, root)
        _git(env.checkout, "config", "--worktree", "gitlab.accessToken", "s3cr3t-value")

    monkeypatch.setattr(catalog, "register_root", register)
    with pytest.raises(hydration.HydrationRefused) as caught:
        hydration.dehydrate(WT_ID, env.config)
    assert caught.value.code == "credential-config" and caught.value.to_dict()["keys"] == ["gitlab.accesstoken"]
    assert env.checkout.exists() and _registered(env) and not env.entry.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_catalog_and_registry_are_owner_only(env: SimpleNamespace) -> None:
    hydration.dehydrate(WT_ID, env.config)
    assert env.entry.stat().st_mode & 0o777 == 0o600
    assert env.entry.parent.stat().st_mode & 0o777 == 0o700
    assert catalog._roots_file("sample").stat().st_mode & 0o777 == 0o600


def test_dehydrate_predeletes_readonly_ignored_artifacts_before_git_remove(env: SimpleNamespace) -> None:
    ignored = env.checkout / "build" / "nested" / "report.json"
    ignored.parent.mkdir(parents=True)
    ignored.write_text('{"ok": true}\n', encoding="utf-8")
    os.chmod(ignored, 0o444)
    result = hydration.dehydrate(WT_ID, env.config)
    assert result["state"] == catalog.STATE_DEHYDRATED
    assert not env.checkout.exists()
    assert not _registered(env)


def test_is_dehydrated_empty_catalog_fast_path_and_entry_detection(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import display_observation_memo

    record = tracking.load_record(env.ledger)
    resolved_paths: list[str] = []
    orig_key = catalog._key

    def counting_key(path: str | os.PathLike[str]) -> str:
        resolved_paths.append(str(path))
        return orig_key(path)

    # Inside display_scope, an empty/absent .dehydrated catalog returns False without resolving checkout keys.
    monkeypatch.setattr(catalog, "_key", counting_key)
    with display_observation_memo.display_scope({}):
        assert catalog.is_dehydrated(record) is False
        assert catalog.is_dehydrated_checkout(record.worktree_path) is False
    assert all(p.endswith(".dehydrated") for p in resolved_paths)

    # Outside display_scope, a present direct entry returns True without revalidating catalog_index.
    hydration.dehydrate(WT_ID, env.config)
    monkeypatch.setattr(
        catalog, "catalog_index",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("direct entry fast path should skip catalog_index")),
    )
    assert catalog.is_dehydrated(record) is True

    # Inside display_scope, an unreadable catalog directory still conservatively returns True.
    monkeypatch.setattr(catalog, "catalog_index", lambda *_a, **_k: catalog.CatalogIndex(directory_unreadable=True))
    with display_observation_memo.display_scope({}):
        assert catalog.is_dehydrated(record) is True
        assert catalog.is_dehydrated_checkout(record.worktree_path) is True
