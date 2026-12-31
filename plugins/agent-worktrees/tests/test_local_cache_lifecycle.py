"""Retained hook-worker and create/resume lifecycle regression coverage."""

import argparse
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Callable, cast

import pytest
import agent_worktrees.__main__ as m
from agent_worktrees import (
    activity,
    config as cfg,
    git_ops,
    local_cache_refresh as lcr,
    output,
    permissions,
    tracking,
    worktree_creation,
    worktree_identity,
)

if TYPE_CHECKING:
    from agent_worktrees import resolve_cli as resolve_cli_types


def _recording_queue(calls: list[str]) -> Callable[[str], lcr.RefreshResult]:
    def queue(repo_root: str) -> lcr.RefreshResult:
        calls.append(repo_root)
        return lcr.RefreshResult("queued")

    return queue

class TestSessionstartDiagnostic:
    """``sessionstart_diagnostic`` is the backup refresh ``__main__.py``'s
    ``_run_session_lifecycle`` calls before registration on ``sessionStart``; see
    ``test_hook_ipc.py`` for coverage of its wiring into that lifecycle."""

    def test_queues_without_waiting_for_renderer(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        import time

        calls: list[str] = []
        monkeypatch.setattr(lcr, "_queue_refresh", _recording_queue(calls))
        monkeypatch.setattr(
            lcr, "refresh_local_cache", lambda *a, **k: pytest.fail("hook must not render"),
        )

        diagnostic = lcr.sessionstart_diagnostic(str(tmp_path), deadline=time.time() + 200.0)

        assert calls == [str(tmp_path)]
        assert "[local-guidance] queued" in diagnostic

    def test_short_hook_budget_still_queues_without_rendering(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        import time

        calls: list[str] = []
        monkeypatch.setattr(lcr, "_queue_refresh", _recording_queue(calls))

        lcr.sessionstart_diagnostic(str(tmp_path), deadline=time.time() + 9.0)

        assert len(calls) == 1
        assert calls == [str(tmp_path)]

    def test_expired_deadline_never_spawns_worker(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        import time

        calls: list[str] = []
        monkeypatch.setattr(lcr, "_queue_refresh", _recording_queue(calls))

        lcr.sessionstart_diagnostic(str(tmp_path), deadline=time.time() - 1.0)

        assert calls == []

    def test_skips_when_budget_is_too_tight(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Too little deadline budget remaining skips the refresh
        entirely -- attempting it would only risk the shared lifecycle
        deadline for a call that could never complete in time anyway."""
        import time

        calls: list[str] = []
        monkeypatch.setattr(lcr, "_queue_refresh", _recording_queue(calls))

        lcr.sessionstart_diagnostic(str(tmp_path), deadline=time.time() + 0.5)

        assert calls == []

    def test_queues_with_no_deadline(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        calls: list[str] = []
        monkeypatch.setattr(lcr, "_queue_refresh", _recording_queue(calls))

        lcr.sessionstart_diagnostic(str(tmp_path), deadline=None)

        assert calls == [str(tmp_path)]

    def test_spawn_failure_is_not_reported_as_delivery(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def fail(cwd: str) -> None:
            raise OSError("spawn refused")

        monkeypatch.setattr(lcr, "_queue_refresh", fail)
        diagnostic = lcr.sessionstart_diagnostic(str(tmp_path), deadline=None)
        assert "[local-guidance] failed" in diagnostic
        assert "spawn refused" in diagnostic

    def test_worker_is_headless_survivable_and_reaped(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_worktrees import status_monitor_runtime, local_cache_worker
        from agent_worktrees import config as cfg

        (tmp_path / ".git").mkdir()
        runtime = tmp_path / "selected-runtime"
        monkeypatch.setattr(cfg, "install_dir", lambda: runtime)
        calls: list[Any] = []
        waits: list[bool] = []
        monkeypatch.setattr(lcr, "_worker_directory", lambda root: tmp_path / "worker")
        (tmp_path / "worker").mkdir()
        log_path = tmp_path / "worker" / "refresh.log"
        log_path.write_text("old result\n" * 100_000, encoding="utf-8")
        monkeypatch.setattr(status_monitor_runtime, "_daemon_cwd", lambda: str(tmp_path))
        monkeypatch.setattr(status_monitor_runtime, "_daemon_environment", lambda: {"HOME": str(tmp_path)})

        def daemon_kwargs(**kwargs: bool) -> dict[str, bool]:
            calls.append(kwargs)
            return {"start_new_session": True}

        def wait() -> int:
            waits.append(True)
            return 0

        def spawn(argv: list[str], **kwargs: object) -> SimpleNamespace:
            calls.append((argv, kwargs))
            return SimpleNamespace(pid=123, wait=wait)

        monkeypatch.setattr(local_cache_worker, "windowless_daemon_kwargs", daemon_kwargs)
        monkeypatch.setattr(subprocess, "Popen", spawn)
        monkeypatch.setattr(local_cache_worker, "_owner", lambda pid: {"pid": pid, "start_time": "fixture"})
        result = lcr._queue_refresh(str(tmp_path))
        assert result.status == "queued"
        assert "not yet delivered" in result.detail
        assert calls[0] == {"breakaway": True}
        argv, kwargs = calls[1]
        assert argv[:2] == [sys.executable, "-B"]
        assert not (runtime / "cache" / "python").exists()
        assert argv[2:6] == [
            "-m", "agent_worktrees.local_cache_worker",
            str(tmp_path.resolve()), str(tmp_path / "worker"),
        ]
        assert len(argv[6]) == 32
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["stdout"] == kwargs["stderr"] == subprocess.DEVNULL
        assert kwargs["start_new_session"]
        assert log_path.stat().st_size < local_cache_worker._MAX_LOG_BYTES
        assert "old result" not in log_path.read_text()
        deadline = time.monotonic() + 1
        while not waits and time.monotonic() < deadline:
            time.sleep(0.01)
        assert waits

    def test_reserved_dispatch_reports_unqueued_request_without_touching_log(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from single_instance_lease import SingleInstance

        monkeypatch.setattr(lcr, "_worker_directory", lambda root: tmp_path)
        log_path = tmp_path / "refresh.log"
        log_path.write_text("current worker result", encoding="utf-8")
        monkeypatch.setattr(
            subprocess, "Popen", lambda *a, **k: pytest.fail("worker already owns checkout"),
        )
        lease = SingleInstance(tmp_path, service="local-guidance")
        lease.acquire()
        try:
            result = lcr._queue_refresh(str(tmp_path))
        finally:
            lease.release()
        assert result.status == "failed"
        assert "dispatch reserved; request not queued" in result.detail
        assert log_path.read_text() == "current worker result"

    def test_git_worktree_removal_reclaims_worker_metadata(self, tmp_path: Path) -> None:
        anchor = tmp_path / "anchor"
        checkout = tmp_path / "checkout"
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        def git(*args: str) -> None:
            subprocess.run(
                ["git", *args], check=True, capture_output=True, creationflags=flags,
            )

        git("init", "--quiet", str(anchor))
        git(
            "-C", str(anchor), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "--quiet", "--allow-empty", "-m", "Fixture",
        )
        git("-C", str(anchor), "worktree", "add", "--quiet", "--detach", str(checkout), "HEAD")
        directory = lcr._worker_directory(checkout.resolve())
        assert directory.parent.parent == anchor / ".git" / "worktrees"
        directory.mkdir()
        (directory / "refresh.log").write_text("latest result", encoding="utf-8")
        git("-C", str(anchor), "worktree", "remove", str(checkout))
        assert not directory.exists()

    def test_only_one_worker_renders_a_repository(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        from single_instance_lease import SingleInstance

        monkeypatch.setattr(lcr, "_worker_directory", lambda root: tmp_path)
        monkeypatch.setattr(
            lcr, "refresh_local_cache", lambda *a, **k: pytest.fail("duplicate render"),
        )
        lease = SingleInstance(tmp_path, service="local-guidance")
        lease.acquire()
        try:
            assert lcr._run_refresh_worker(str(tmp_path)) == 0
        finally:
            lease.release()
        assert "another refresh worker" in capsys.readouterr().out

    @pytest.mark.parametrize("status,exit_code", [("ready", 0), ("timeout", 1), ("partial", 1)])
    def test_worker_records_its_real_outcome(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], status: lcr.RefreshStatus, exit_code: int) -> None:
        monkeypatch.setattr(lcr, "_worker_directory", lambda root: tmp_path)
        monkeypatch.setattr(lcr, "refresh_local_cache", lambda root, **kwargs: lcr.RefreshResult(status))
        assert lcr._run_refresh_worker(str(tmp_path)) == exit_code
        assert f"[local-guidance] {status}" in capsys.readouterr().out


class TestCreateWiring:
    def _harness_config(self, tmp_path: Path) -> cfg.Config:
        from agent_worktrees import config as cfg_mod

        anchor = tmp_path / "anchor"
        anchor.mkdir()
        return cfg_mod.Config(
            srcroot=str(tmp_path),
            machine="test",
            platform="linux",
            repo_name="demo-repo",
            repos={
                "demo-repo": cfg_mod.RepoConfig(
                    anchor=str(anchor),
                    worktree_root=str(tmp_path / "worktrees"),
                )
            },
        )

    @pytest.mark.parametrize("no_pair", [False, True])
    @pytest.mark.parametrize("deferred", [False, True])
    @pytest.mark.parametrize("recovery", [False, True])
    @pytest.mark.parametrize("pair_failure", [False, True])
    def test_create_refreshes_the_local_cache_for_the_new_worktree(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_pair: bool, deferred: bool, recovery: bool,
        pair_failure: bool,
    ) -> None:
        monkeypatch.setattr(cfg, "tracking_dir", lambda name=None: tmp_path / "tracking")
        monkeypatch.setattr(m.permissions, "clone_permissions", lambda *a: False)
        monkeypatch.setattr(m.permissions, "ensure_trusted_folder", lambda *a: False)
        monkeypatch.setattr(
            m.permissions, "ensure_extension_permission_approvals", lambda *a: False
        )
        monkeypatch.setattr(activity, "log_event", lambda *a, **k: None)
        monkeypatch.setattr(
            m, "_prepare_worktree_source", lambda *a, **k: SimpleNamespace(start_point="HEAD")
        )
        monkeypatch.setattr(
            git_ops, "create_worktree",
            lambda _anchor, wt_path, *a, **k: Path(wt_path).mkdir(parents=True, exist_ok=True),
        )
        from agent_worktrees.codename_config import CodenameConfig
        monkeypatch.setattr(
            cfg, "load_config",
            lambda project=None: SimpleNamespace(
                default_repo=SimpleNamespace(
                    codename=CodenameConfig(),
                    pr=SimpleNamespace(
                        enabled=False, source_attribution_configured=False,
                    ),
                )
            ),
        )

        calls: list[object] = []
        monkeypatch.setattr(m, "_paired_knowledge_allocation_preflight", lambda config: None)

        def carve(*a: object, **kw: object) -> dict[str, Any]:
            calls.append("pair")
            if pair_failure:
                raise OSError("pair allocation failed")
            return {}

        monkeypatch.setattr(m, "_carve_paired_knowledge", carve)
        def compose(*a: object, **kw: object) -> dict[str, str]:
            calls.append("compose")
            return {"action": "composed"}

        monkeypatch.setattr(m, "_stamp_and_compose_paired_knowledge", compose)
        monkeypatch.setattr(
            lcr, "refresh_local_cache", lambda repo_root, **k: calls.append(repo_root)
        )

        if pair_failure and not no_pair:
            with pytest.raises(worktree_creation.LaunchSeedStagingFailure, match="pair allocation failed"):
                worktree_creation._create_worktree_core(
                    self._harness_config(tmp_path), no_pair=no_pair,
                    defer_projections=deferred, recovery=recovery, creation_intent=lambda value: None,
                )
            assert calls == ["pair"]
            return

        result = worktree_creation._create_worktree_core(
            self._harness_config(tmp_path), no_pair=no_pair,
            defer_projections=deferred, recovery=recovery, creation_intent=lambda value: None,
        )

        assert calls == (
            ([] if no_pair else ["pair", "compose"])
            + ([] if deferred else [result["worktree"]["path"]])
        )


class TestResumeWiring:
    def _config(self, tmp_path: Path) -> cfg.Config:
        from agent_worktrees import config as cfg_mod

        anchor = tmp_path / "anchor"
        anchor.mkdir()
        return cfg_mod.Config(
            srcroot=str(tmp_path),
            machine="test",
            platform="windows",
            repo_name="demo-repo",
            auto_fast_forward=False,
            repos={
                "demo-repo": cfg_mod.RepoConfig(
                    anchor=str(anchor),
                    worktree_root=str(tmp_path / "worktrees"),
                )
            },
        )

    def test_first_launch_cannot_apply_to_bare_resume(self, capfd: pytest.CaptureFixture[str]) -> None:
        from agent_worktrees import resolve_cli
        import json

        assert resolve_cli._cmd_resolve(argparse.Namespace(
            first_launch=True, worktree_id="created-wt", bare_resume=True, json=True,
        )) == 2
        assert "existing local --worktree-id" in json.loads(capfd.readouterr().out)["error"]

    def _patched_resume(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sample_record: tracking.WorktreeRecord,
        *, dry_run: bool,
    ) -> tuple[tracking.WorktreeRecord, cfg.Config, argparse.Namespace, Path]:

        config = replace(self._config(tmp_path),
                         machine=sample_record.machine, platform=sample_record.platform)
        monkeypatch.setattr(cfg, "detect_platform", lambda: config.platform)
        monkeypatch.setattr(cfg, "load_project_config", lambda *_a, **_k: config)
        from agent_worktrees import config_authority

        monkeypatch.setattr(config_authority, "load_project_authority_config",
                            lambda *_a, **_k: config)
        registry = Path(config.default_repo.anchor) / ".agent-worktrees"
        registry.mkdir()
        (registry / "machines.yaml").write_text("machines: {}\n", encoding="utf-8")
        worktree_path = tmp_path / "worktrees" / "wt-1"
        worktree_path.mkdir(parents=True)
        record = replace(
            sample_record,
            worktree_id="wt-1",
            repo=config.repo_name,
            machine=config.machine,
            platform=config.platform,
            worktree_path=str(worktree_path),
            branch="worktree/wt-1",
            sessions=[],
            resume_count=0,
            last_resumed_at="",
            codename="test-record",
        )

        project = tmp_path / "project"
        ledger_dir = project / "worktrees"
        ledger_dir.mkdir(parents=True)
        monkeypatch.setattr(cfg, "project_dir", lambda *_a: project)
        monkeypatch.setattr(cfg, "tracking_dir", lambda *_a: ledger_dir)
        tracking.save_record(record, ledger_dir / f"{record.worktree_id}.yaml")
        monkeypatch.setattr(tracking, "load_record", lambda *_a, **_k: record)
        monkeypatch.setattr(tracking, "mark_resumed", lambda *_a, **_k: None)
        monkeypatch.setattr(tracking, "save_record", lambda *_a, **_k: None)
        monkeypatch.setattr(activity, "log_event", lambda *_a, **_k: None)
        monkeypatch.setattr(
            m, "_preflight_launch", lambda *_a, **_k: SimpleNamespace(error=None)
        )
        monkeypatch.setattr(
            m,
            "_launch_profile_selection",
            lambda *_a, **_k: SimpleNamespace(profile=None, assignment=None),
        )
        monkeypatch.setattr(m, "_reflect_assignment", lambda *_a, **_k: None)
        monkeypatch.setattr(m, "_build_launch_cmd", lambda *_a, **_k: ["copilot"])
        monkeypatch.setattr(m, "_repo_session_env", lambda *_a, **_k: {})
        monkeypatch.setattr(m, "_build_env", lambda *_a, **_k: {})
        monkeypatch.setattr(m, "_apply_assignment_env", lambda env, _s: env)
        monkeypatch.setattr(m, "_emit_parent_context_hint", lambda *_a, **_k: None)
        monkeypatch.setattr(m, "_emit_plan", lambda plan: None)
        from agent_worktrees import knowledge_plugins

        monkeypatch.setattr(knowledge_plugins, "compose_from_pair", lambda **kw: {"action": "no-op"})

        args = argparse.Namespace(
            worktree_id="wt-1", dry_run=dry_run, no_mux=False, no_resume=True,
            restore=False, json=True, bare_resume=False, no_fast_forward=True,
        )
        return record, config, args, worktree_path

    def _json_state(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: tracking.WorktreeRecord,
        config: cfg.Config, args: argparse.Namespace,
    ) -> "resolve_cli_types.ResolveCommandState":
        from agent_worktrees import resolve_cli

        monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda value: value)
        monkeypatch.setattr(resolve_cli, "_relocate_active_project_for_worktree", lambda value: False)
        monkeypatch.setattr(resolve_cli, "_resolve_profile", lambda *a: None)
        return cast("resolve_cli_types.ResolveCommandState", SimpleNamespace(
            use_base=False, use_new=False, worktree_id=record.worktree_id,
            requested_machine=None, args=args, load_config=lambda: config,
        ))

    @pytest.mark.parametrize("deferred", [False, True])
    def test_resume_preserves_existing_plugins_and_source(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sample_record: tracking.WorktreeRecord,
        deferred: bool,
    ) -> None:
        record, config, args, worktree_path = self._patched_resume(
            tmp_path, monkeypatch, sample_record, dry_run=False
        )
        calls: list[str | Path] = []
        args.defer_projections = deferred
        config = replace(config, auto_fast_forward=True)
        args.no_fast_forward = False
        from agent_worktrees import knowledge_plugins

        monkeypatch.setattr(knowledge_plugins, "compose_from_pair",
                            lambda **kwargs: pytest.fail("Resume must not recompose plugins"))
        monkeypatch.setattr(git_ops, "fast_forward_worktree",
                            lambda *args, **kwargs: pytest.fail("Resume must not sync source"))
        monkeypatch.setattr(
            lcr, "refresh_local_cache", lambda repo_root, **k: calls.append(repo_root)
        )
        plans: list[dict[str, Any]] = []
        monkeypatch.setattr(m, "_emit_plan", plans.append)
        m._resolve_resume(record, config, args)

        assert calls == []
        assert plans[-1]["env"]["WORKTREE_NO_PROVISION"] == "1"
        _, settings = permissions._read_config_jsonc(permissions._config_path())
        assert str(worktree_path.resolve()) in settings["trustedFolders"]

    def test_dry_run_resume_never_refreshes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sample_record: tracking.WorktreeRecord,
    ) -> None:
        record, config, args, _worktree_path = self._patched_resume(
            tmp_path, monkeypatch, sample_record, dry_run=True
        )
        calls: list[str | Path] = []
        monkeypatch.setattr(
            lcr, "refresh_local_cache", lambda repo_root, **k: calls.append(repo_root)
        )

        m._resolve_resume(record, config, args)

        assert calls == []
        assert not m.permissions._config_path().exists()

    @pytest.mark.parametrize("surface", ["json", "interactive"])
    @pytest.mark.parametrize("first_launch", [False, True])
    def test_relocated_first_launch_preserves_provisioning_without_an_environment_hint(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sample_record: tracking.WorktreeRecord,
        surface: str, first_launch: bool,
    ) -> None:
        from agent_worktrees import resolve_cli

        record, config, args, _ = self._patched_resume(
            tmp_path, monkeypatch, sample_record, dry_run=False,
        )
        args.first_launch = first_launch
        monkeypatch.setenv("WORKTREE_NO_PROVISION", "1")
        plans: list[dict[str, Any]] = []
        if surface == "json":
            monkeypatch.setattr(output, "_json_output", plans.append)
            assert resolve_cli._resolve_json_mode(
                self._json_state(tmp_path, monkeypatch, record, config, args),
            ) == 0
            environment = plans[-1]["launch"]["env"]
        else:
            monkeypatch.setattr(m, "_emit_plan", plans.append)
            assert m._resolve_resume(record, config, args) == 0
            environment = plans[-1]["env"]
        assert environment["WORKTREE_NO_PROVISION"] == ("0" if first_launch else "1")
        assert not any("FIRST_LAUNCH" in name for name in environment)

    @pytest.mark.parametrize("deferred", [False, True])
    @pytest.mark.parametrize("dry_run", [False, True])
    def test_json_resume_trust_is_independent_of_cache_deferral(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sample_record: tracking.WorktreeRecord,
        deferred: bool, dry_run: bool,
    ) -> None:
        from agent_worktrees import resolve_cli

        record, config, args, worktree_path = self._patched_resume(
            tmp_path, monkeypatch, sample_record, dry_run=dry_run,
        )
        args.defer_projections = deferred
        state = self._json_state(tmp_path, monkeypatch, record, config, args)
        calls: list[str | Path] = []

        def refresh(root: str | Path, **kwargs: object) -> None:
            _, settings = permissions._read_config_jsonc(permissions._config_path())
            assert str(worktree_path.resolve()) in settings["trustedFolders"]
            calls.append(root)

        monkeypatch.setattr(lcr, "refresh_local_cache", refresh)
        plans: list[dict[str, Any]] = []
        monkeypatch.setattr(output, "_json_output", plans.append)
        assert resolve_cli._resolve_json_mode(state) == 0
        assert calls == []
        assert plans[-1]["launch"]["env"]["WORKTREE_NO_PROVISION"] == "1"
        assert permissions._config_path().exists() is not dry_run

    def test_resume_trust_failure_is_explicit_and_precedes_cache(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sample_record: tracking.WorktreeRecord,
        capfd: pytest.CaptureFixture[str],
    ) -> None:
        record, config, args, _ = self._patched_resume(
            tmp_path, monkeypatch, sample_record, dry_run=False,
        )
        path = permissions._config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("malformed")
        monkeypatch.setattr(lcr, "prepare_for_launch", lambda *a, **k: pytest.fail("trust failed"))
        plans: list[dict[str, Any]] = []
        monkeypatch.setattr(m, "_emit_plan", plans.append)
        assert m._resolve_resume(record, config, args) == 3
        assert plans[-1]["action"] == "error"
        assert "folder trust" in plans[-1]["error"]
        assert path.read_text() == "malformed"

    @pytest.mark.parametrize("surface", ["json", "interactive"])
    @pytest.mark.parametrize("failure", [None, "malformed", "lock", "write"])
    def test_restore_requires_trust_before_reclaiming_the_existing_owner(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sample_record: tracking.WorktreeRecord,
        surface: str, failure: str | None,
    ) -> None:
        from agent_worktrees import config_authority, handoff_cli, resolve_cli

        record, config, args, worktree_path = self._patched_resume(
            tmp_path, monkeypatch, sample_record, dry_run=False,
        )
        args.restore = True
        path = permissions._config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        if failure == "malformed":
            path.write_text("malformed")
        elif failure == "lock":
            path.with_suffix(".lock").mkdir()
        elif failure == "write":
            def refuse_write(*args: object, **kwargs: object) -> None:
                raise OSError("fixture trust write refused")

            monkeypatch.setattr(permissions, "_atomic_json_write", refuse_write)
        calls: list[dict[str, object]] = []

        def restore(**kwargs: object) -> dict[str, bool]:
            assert failure is None, "trust failure reached destructive restore"
            _, settings = permissions._read_config_jsonc(path)
            assert str(worktree_path.resolve()) in settings["trustedFolders"]
            calls.append(kwargs)
            return {"ok": True, "requires_resume": True}

        monkeypatch.setattr(m, "_perform_remux", restore)
        if surface == "json":
            state = self._json_state(tmp_path, monkeypatch, record, config, args)
            assert (resolve_cli._resolve_json_mode(state) == 0) is (failure is None)
        else:
            monkeypatch.setattr(config_authority, "registration_record_config", lambda record: config)
            assert handoff_cli._restore_before_resume(record) is (failure is None)
        assert len(calls) == (1 if failure is None else 0)
