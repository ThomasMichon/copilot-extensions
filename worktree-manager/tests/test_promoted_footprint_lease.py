"""Focused regression tests for worktree-leased promoted-footprint resolution in worktree-manager."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import pytest

from worktree_manager import promoted_footprint as pf
from worktree_manager._promoted_footprint_lease import (
    LEASE_FILE_NAME,
    LEASE_SCHEMA,
    LEASE_VERSION,
)


def _make_local_footprint(root: Path, *, commit: str) -> Path:
    gen = root / "generations" / "gen-1"
    (gen / "apps" / "agent-worktrees").mkdir(parents=True)
    (gen / "wheels").mkdir(parents=True)
    mp = gen / "marketplace"
    (mp / ".github" / "plugin").mkdir(parents=True)
    (mp / "plugins" / "agent-worktrees").mkdir(parents=True)
    (mp / "plugins" / "agent-worktrees" / "plugin.json").write_text(
        json.dumps({"name": "agent-worktrees"}), encoding="utf-8",
    )
    (mp / ".github" / "plugin" / "marketplace.json").write_text(
        json.dumps({
            "name": "copilot-extensions",
            "plugins": [{"name": "agent-worktrees", "source": "./plugins/agent-worktrees"}],
        }),
        encoding="utf-8",
    )
    (root / pf.LOCAL_MANIFEST_NAME).write_text(
        json.dumps({
            "schema": pf.LOCAL_MANIFEST_SCHEMA,
            "version": pf.LOCAL_MANIFEST_VERSION,
            "kind": "local-promotion",
            "source_commit": commit,
            "source_tree": "b" * 40,
            "apps": ["agent-worktrees"],
            "generation_dir": "generations/gen-1",
            "wheels_dir": "generations/gen-1/wheels",
            "marketplace_dir": "generations/gen-1/marketplace",
        }),
        encoding="utf-8",
    )
    (gen / pf.LOCAL_MANIFEST_NAME).write_text(
        json.dumps({
            "schema": pf.LOCAL_MANIFEST_SCHEMA,
            "version": pf.LOCAL_MANIFEST_VERSION,
            "kind": "local-promotion",
            "source_commit": commit,
            "source_tree": "b" * 40,
            "apps": ["agent-worktrees"],
            "wheels_dir": "wheels",
            "marketplace_dir": "marketplace",
        }),
        encoding="utf-8",
    )
    return root


def _fmt(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_resolve_promoted_footprint_override_honors_active_lease_and_ignores_expired(tmp_path: Path) -> None:
    cfg_root = tmp_path / "suite"
    cfg_root.mkdir()
    standing = _make_local_footprint(tmp_path / "standing", commit="1" * 40)
    leased = _make_local_footprint(tmp_path / "leased", commit="2" * 40)
    explicit_fp = _make_local_footprint(tmp_path / "explicit", commit="3" * 40)

    (cfg_root / pf.OVERRIDE_FILE_NAME).write_text(
        json.dumps({"schema": pf.OVERRIDE_SCHEMA, "version": pf.OVERRIDE_VERSION, "path": str(standing)}),
        encoding="utf-8",
    )

    now = datetime.now(timezone.utc)
    (cfg_root / LEASE_FILE_NAME).write_text(
        json.dumps({
            "schema": LEASE_SCHEMA,
            "version": LEASE_VERSION,
            "lease_id": "lease001",
            "path": str(leased),
            "owner_ref": "host/repo/wt-a",
            "worktree_id": "wt-a",
            "acquired_at": _fmt(now - timedelta(minutes=5)),
            "expires_at": _fmt(now + timedelta(hours=2)),
        }),
        encoding="utf-8",
    )

    resolved = pf.resolve_promoted_footprint_override(root=cfg_root, env={})
    assert resolved is not None
    assert resolved[0] == leased
    assert resolved[1]["manifest"]["source_commit"] == "2" * 40

    # Explicit & env still outrank lease.
    resolved_exp = pf.resolve_promoted_footprint_override(explicit=explicit_fp, root=cfg_root, env={})
    assert resolved_exp is not None and resolved_exp[0] == explicit_fp
    resolved_env = pf.resolve_promoted_footprint_override(root=cfg_root, env={pf.OVERRIDE_ENV: str(explicit_fp)})
    assert resolved_env is not None and resolved_env[0] == explicit_fp

    # Expired lease falls back to standing override, then None if standing is removed.
    (cfg_root / LEASE_FILE_NAME).write_text(
        json.dumps({
            "schema": LEASE_SCHEMA,
            "version": LEASE_VERSION,
            "lease_id": "lease001",
            "path": str(leased),
            "owner_ref": "host/repo/wt-a",
            "worktree_id": "wt-a",
            "acquired_at": _fmt(now - timedelta(hours=3)),
            "expires_at": _fmt(now - timedelta(minutes=1)),
        }),
        encoding="utf-8",
    )
    fallback = pf.resolve_promoted_footprint_override(root=cfg_root, env={})
    assert fallback is not None and fallback[0] == standing

    (cfg_root / pf.OVERRIDE_FILE_NAME).unlink()
    assert pf.resolve_promoted_footprint_override(root=cfg_root, env={}) is None

    # Lease exceeding 24h TTL fails closed.
    (cfg_root / LEASE_FILE_NAME).write_text(
        json.dumps({
            "schema": LEASE_SCHEMA,
            "version": LEASE_VERSION,
            "lease_id": "lease002",
            "path": str(leased),
            "owner_ref": "host/repo/wt-a",
            "worktree_id": "wt-a",
            "acquired_at": _fmt(now),
            "expires_at": _fmt(now + timedelta(hours=48)),
        }),
        encoding="utf-8",
    )
    with pytest.raises(pf.PromotedFootprintError, match="TTL exceeds"):
        pf.resolve_promoted_footprint_override(root=cfg_root, env={})


def test_standalone_promoted_footprint_import_and_symlinked_absent_override(tmp_path: Path) -> None:
    import importlib.util

    # 1. Standalone import without package context (matching tools/local_promoted_footprint.py loader).
    pf_file = Path(pf.__file__).resolve()
    spec = importlib.util.spec_from_file_location("standalone_promoted_footprint_test", pf_file)
    assert spec is not None and spec.loader is not None
    standalone = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(standalone)
    assert standalone.resolve_promoted_footprint_override(root=tmp_path / "empty", env={}) is None

    # 2. Absent override + absent lease under a symlinked profile must return None (not fail closed).
    real_home = tmp_path / "real-home"
    (real_home / ".copilot-extensions").mkdir(parents=True)
    linked_home = tmp_path / "linked-home"
    try:
        linked_home.symlink_to(real_home, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    assert pf.resolve_promoted_footprint_override(root=linked_home / ".copilot-extensions", env={}) is None


def test_runtime_source_prepare_locks_active_worktree_lease_footprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Iterator
    from contextlib import contextmanager
    from worktree_manager import runtime_source_prepare as rsp

    cfg_root = tmp_path / "suite"
    cfg_root.mkdir()
    standing = _make_local_footprint(tmp_path / "standing", commit="1" * 40)
    leased = _make_local_footprint(tmp_path / "leased", commit="2" * 40)
    (cfg_root / pf.OVERRIDE_FILE_NAME).write_text(
        json.dumps({"schema": pf.OVERRIDE_SCHEMA, "version": pf.OVERRIDE_VERSION, "path": str(standing)}),
        encoding="utf-8",
    )
    now = datetime.now(timezone.utc)
    (cfg_root / LEASE_FILE_NAME).write_text(
        json.dumps({
            "schema": LEASE_SCHEMA,
            "version": LEASE_VERSION,
            "lease_id": "locklease1",
            "path": str(leased),
            "owner_ref": "host/repo/wt-a",
            "worktree_id": "wt-a",
            "acquired_at": _fmt(now - timedelta(minutes=1)),
            "expires_at": _fmt(now + timedelta(hours=2)),
        }),
        encoding="utf-8",
    )

    locked_paths: list[Path] = []

    class _FakeFS:
        @staticmethod
        @contextmanager
        def hold_footprint_lease(
            path: Path, *, exclusive: bool = False, deadline: float | None = None,
        ) -> Iterator[Path]:
            assert exclusive is False
            locked_paths.append(path.resolve())
            yield path

        @staticmethod
        @contextmanager
        def hold_generation_lease(
            folder: Path, generation_dir: str, *, deadline: float | None = None,
        ) -> Iterator[Path]:
            yield folder / generation_dir

    monkeypatch.setattr(rsp, "_load_local_promoted_fs", lambda _tool: _FakeFS)
    monkeypatch.delenv(pf.OVERRIDE_ENV, raising=False)
    with rsp.resolve_leased_promoted_override(Path("/fake/tool"), root=cfg_root, deadline=1e12) as res:
        assert res is not None
        folder, meta, _target = res
        assert folder.resolve() == leased.resolve()
        assert meta["manifest"]["source_commit"] == "2" * 40
    assert leased.resolve() in locked_paths
    assert standing.resolve() not in locked_paths

    # Lease expiry between candidate pick and recheck: MUST lock standing BEFORE validating it.
    events: list[tuple[str, Path]] = []
    real_validate = pf.validate_promoted_directory

    def _recording_validate(directory: Path, *, deadline: float | None = None) -> dict[str, object]:
        events.append(("validate", Path(directory).resolve()))
        return real_validate(directory, deadline=deadline)

    class _ExpirySimFS:
        @staticmethod
        @contextmanager
        def hold_footprint_lease(
            path: Path, *, exclusive: bool = False, deadline: float | None = None,
        ) -> Iterator[Path]:
            events.append(("lock", path.resolve()))
            if path.resolve() == leased.resolve():
                # Simulate lease expiring while first lock is acquired.
                (cfg_root / LEASE_FILE_NAME).unlink(missing_ok=True)
            yield path

        @staticmethod
        @contextmanager
        def hold_generation_lease(
            folder: Path, generation_dir: str, *, deadline: float | None = None,
        ) -> Iterator[Path]:
            yield folder / generation_dir

    monkeypatch.setattr(rsp, "_load_local_promoted_fs", lambda _tool: _ExpirySimFS)
    monkeypatch.setattr(pf, "validate_promoted_directory", _recording_validate)
    with rsp.resolve_leased_promoted_override(Path("/fake/tool"), root=cfg_root, deadline=1e12) as res2:
        assert res2 is not None
        assert res2[0].resolve() == standing.resolve()
    # Standing footprint was locked BEFORE validate_promoted_directory was ever called on it!
    first_standing_lock = next(i for i, e in enumerate(events) if e == ("lock", standing.resolve()))
    first_standing_validate = next(i for i, e in enumerate(events) if e == ("validate", standing.resolve()))
    assert first_standing_lock < first_standing_validate


def test_prepare_suite_uses_active_worktree_lease_instead_of_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worktree_manager import engine_client as ec
    from worktree_manager import runtime_source_config as rsc
    from worktree_manager import runtime_source_prepare as rsp
    from worktree_manager import runtime_source_update as rsu

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(tmp_path / "manager"))
    monkeypatch.delenv(pf.OVERRIDE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)

    cfg_root = tmp_path / ".copilot-extensions"
    cfg_root.mkdir()
    monkeypatch.setattr(pf, "default_override_root", lambda: cfg_root)
    leased = _make_local_footprint(tmp_path / "leased", commit="2" * 40)
    main_seed = "9" * 40
    (leased / "generations" / "gen-1" / "install-source.json").write_text(
        json.dumps({"source_commit": "2" * 40, "source_tree": "b" * 40, "main_head": main_seed}),
        encoding="utf-8",
    )
    now = datetime.now(timezone.utc)
    (cfg_root / LEASE_FILE_NAME).write_text(
        json.dumps({
            "schema": LEASE_SCHEMA,
            "version": LEASE_VERSION,
            "lease_id": "suitelease1",
            "path": str(leased),
            "owner_ref": "host/repo/wt-a",
            "worktree_id": "wt-a",
            "acquired_at": _fmt(now - timedelta(minutes=1)),
            "expires_at": _fmt(now + timedelta(hours=2)),
        }),
        encoding="utf-8",
    )

    monkeypatch.setattr(rsu, "configured_source", lambda: rsc.RuntimeSource("marketplace"))
    monkeypatch.setattr(rsu, "_on_profile_new_footprint", lambda: True)
    monkeypatch.setattr(ec, "engine_base_command", lambda: ["agent-worktrees"])
    monkeypatch.setattr(
        ec,
        "run_json",
        lambda *_a, **_kw: {
            "contract": 1,
            "runtime_sources": {
                "schema": rsu.SCHEMA,
                "version": rsu.CONTRACT,
                "application_footprint_targeting": 1,
                "application_profiles": {},
            },
            "entries": [{
                "id": "agent-worktrees",
                "title": "agent-worktrees",
                "kind": "universal",
                "enabled": "active",
                "installed": True,
                "payload": "1",
                "selected": "1",
                "running": "1",
                "source": "marketplace",
                "updatable": True,
                "limitation": "",
            }],
        },
    )
    fake_tool = tmp_path / "tools" / "prepare_runtime_source.py"
    fake_tool.parent.mkdir(parents=True)
    fake_tool.write_text("# stub\n", encoding="utf-8")
    monkeypatch.setattr(rsu, "_preparer", lambda: fake_tool)
    monkeypatch.setattr(rsp, "_load_local_promoted_fs", lambda _tool: None)
    monkeypatch.setattr(
        rsu,
        "acquire",
        lambda *_a, **_kw: pytest.fail("prepare_suite must not acquire standing main while a lease is active"),
    )

    prepared_calls: list[tuple[Path, tuple[str, ...], str]] = []

    def _fake_prepare_local_apps(
        _tool: Path,
        local_folder: Path,
        names: tuple[str, ...],
        output: Path,
        *,
        commit: str,
        deadline: float,
        environment: dict[str, str] | None = None,
        extras: dict[str, tuple[str, ...]] | None = None,
    ) -> dict[str, Path]:
        del deadline, environment, extras
        prepared_calls.append((local_folder.resolve(), names, commit))
        out: dict[str, Path] = {}
        for name in names:
            snap = output / name / "profile" / "snapshot"
            snap.mkdir(parents=True, exist_ok=True)
            (snap / "install-source.json").write_text(
                json.dumps({"source_commit": commit, "source_tree": "b" * 40, "main_head": main_seed}),
                encoding="utf-8",
            )
            out[name] = snap
        return out

    monkeypatch.setattr(rsu, "prepare_local_applications", _fake_prepare_local_apps)

    suite = rsu.prepare_suite(None, ["update"])
    assert prepared_calls == [((leased / "generations" / "gen-1").resolve(), ("agent-worktrees",), "2" * 40)]
    assert suite.arguments[:2] == ["update", "--runtime-sources"]
    packet = json.loads(suite.arguments[2])
    assert packet["source"] == {"commit": "2" * 40, "tree": "b" * 40, "main_seed": main_seed}
    assert packet["sources"]["agent-worktrees"]["snapshot"].endswith("/agent-worktrees/profile/snapshot")


def test_engine_update_process_forwards_active_lease_to_require_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess
    from types import SimpleNamespace
    from worktree_manager import engine_toolchain_context as etc
    from worktree_manager import engine_update_process as eup
    from worktree_manager import picker_review

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv(pf.OVERRIDE_ENV, raising=False)

    cfg_root = tmp_path / ".copilot-extensions"
    cfg_root.mkdir()
    monkeypatch.setattr(pf, "default_override_root", lambda: cfg_root)
    leased = _make_local_footprint(tmp_path / "leased", commit="2" * 40)
    explicit = _make_local_footprint(tmp_path / "explicit", commit="3" * 40)

    monkeypatch.setattr(picker_review, "require_writable", lambda: None)
    seen_require_envs: list[str | None] = []
    seen_spawn_envs: list[str | None] = []

    def _record_require(
        _project: str | None, _args: list[str], _cmd: list[str], env: dict[str, str],
    ) -> None:
        seen_require_envs.append(env.get(pf.OVERRIDE_ENV))

    def _fake_run(_cmd: list[str], **kw: object) -> SimpleNamespace:
        env = kw.get("env")
        assert isinstance(env, dict)
        seen_spawn_envs.append(env.get(pf.OVERRIDE_ENV))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(etc, "require_context", _record_require)
    monkeypatch.setattr(subprocess, "run", _fake_run)
    from worktree_manager import update_driver_cli as manager_udc

    # Simulate admitted/dequeued execution with active participant handoff custody.
    handoff_state: dict[str, dict[str, str]] = {"value": {"UPDATE_DRIVER_PARTICIPANT": "tok-1"}}
    monkeypatch.setattr(manager_udc, "handoff_environment", lambda _args: dict(handoff_state["value"]))

    # 1. Active lease is injected after queue admission before require_context() and into child env.
    now = datetime.now(timezone.utc)
    (cfg_root / LEASE_FILE_NAME).write_text(
        json.dumps({
            "schema": LEASE_SCHEMA,
            "version": LEASE_VERSION,
            "lease_id": "ctxlease1",
            "path": str(leased),
            "owner_ref": "host/repo/wt-a",
            "worktree_id": "wt-a",
            "acquired_at": _fmt(now - timedelta(minutes=1)),
            "expires_at": _fmt(now + timedelta(hours=2)),
        }),
        encoding="utf-8",
    )
    rc = eup.run_engine_passthrough(None, ["update"], engine_command=["agent-worktrees"])
    assert rc == 0
    assert seen_require_envs[-1] == str(leased)
    assert seen_spawn_envs[-1] == str(leased)

    # 2. Pre-admission forwarding (empty handoff, e.g. project-controller handoff) MUST NOT
    #    inject a lease path so RequestSpec.context never persists an expiring lease, while
    #    still forwarding an explicit env override.
    handoff_state["value"] = {}
    rc_pre = eup.run_engine_passthrough(None, ["update"], engine_command=["agent-worktrees"])
    assert rc_pre == 0
    assert seen_require_envs[-1] is None
    assert seen_spawn_envs[-1] is None

    rc_pre_explicit = eup.run_engine_passthrough(
        None, ["update"], environment={pf.OVERRIDE_ENV: str(explicit)}, engine_command=["agent-worktrees"],
    )
    assert rc_pre_explicit == 0
    assert seen_require_envs[-1] == str(explicit)
    assert seen_spawn_envs[-1] == str(explicit)

    # 3. Explicit env var still outranks the active lease during admitted execution.
    handoff_state["value"] = {"UPDATE_DRIVER_PARTICIPANT": "tok-1"}
    rc2 = eup.run_engine_passthrough(
        None, ["update"], environment={pf.OVERRIDE_ENV: str(explicit)}, engine_command=["agent-worktrees"],
    )
    assert rc2 == 0
    assert seen_require_envs[-1] == str(explicit)
    assert seen_spawn_envs[-1] == str(explicit)

    # 4. Expired or released lease is NOT injected when dequeued and executed later.
    (cfg_root / LEASE_FILE_NAME).write_text(
        json.dumps({
            "schema": LEASE_SCHEMA,
            "version": LEASE_VERSION,
            "lease_id": "ctxlease1",
            "path": str(leased),
            "owner_ref": "host/repo/wt-a",
            "worktree_id": "wt-a",
            "acquired_at": _fmt(now - timedelta(hours=3)),
            "expires_at": _fmt(now - timedelta(minutes=1)),
        }),
        encoding="utf-8",
    )
    rc3 = eup.run_engine_passthrough(None, ["update"], engine_command=["agent-worktrees"])
    assert rc3 == 0
    assert seen_require_envs[-1] is None
    assert seen_spawn_envs[-1] is None

    (cfg_root / LEASE_FILE_NAME).unlink()
    rc4 = eup.run_engine_passthrough(None, ["update"], engine_command=["agent-worktrees"])
    assert rc4 == 0
    assert seen_require_envs[-1] is None
    assert seen_spawn_envs[-1] is None


def test_prepare_local_applications_batches_portfolio_forwards_containers_extras_and_translates_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess
    import time
    from types import SimpleNamespace
    from worktree_manager import runtime_source_prepare as rsp

    tools_dir = tmp_path / "tools"
    tools_dir.mkdir()
    tool = tools_dir / "prepare_runtime_source.py"
    tool.write_text("# stub\n", encoding="utf-8")
    provider = tools_dir / "bootstrap_manager_release.py"
    provider.write_text("# stub\n", encoding="utf-8")

    local_folder = tmp_path / "leased-gen"
    local_folder.mkdir()
    output = tmp_path / "out" / "run1"
    names = ("agent-worktrees", "agent-containers")
    extras = {"agent-containers": ("provider-exec",)}
    calls: list[list[str]] = []

    def _run_ok(cmd: list[str], **_kw: object) -> SimpleNamespace:
        calls.append(cmd)
        return SimpleNamespace(
            stdout=json.dumps({name: str(output / "profiles" / name / "snapshot") for name in names}),
        )

    monkeypatch.setattr(
        rsp,
        "_runtime_installer",
        lambda: SimpleNamespace(engine=SimpleNamespace(
            _native_retained_path=lambda p: str(p),
            run_owned=_run_ok,
        )),
    )
    deadline = time.monotonic() + 60.0
    snaps = rsp.prepare_local_applications(
        tool, local_folder, names, output, commit="2" * 40, deadline=deadline, extras=extras,
    )
    assert len(calls) == 1
    assert "--snapshots" in calls[0]
    assert "--application-extras" in calls[0]
    extras_idx = calls[0].index("--application-extras") + 1
    assert json.loads(calls[0][extras_idx]) == {"agent-containers": ["provider-exec"]}
    assert snaps == {name: output / "profiles" / name / "snapshot" for name in names}

    # CalledProcessError and TimeoutExpired are translated into ValueError for run_update_steps().
    def _run_cpe(cmd: list[str], **_kw: object) -> SimpleNamespace:
        raise subprocess.CalledProcessError(2, cmd, stderr="ValueError: boom\n")

    monkeypatch.setattr(
        rsp,
        "_runtime_installer",
        lambda: SimpleNamespace(engine=SimpleNamespace(
            _native_retained_path=lambda p: str(p),
            run_owned=_run_cpe,
        )),
    )
    with pytest.raises(ValueError, match=r"Local application preparation failed: preparer exited 2 \(ValueError\)"):
        rsp.prepare_local_applications(
            tool, local_folder, names, output, commit="2" * 40, deadline=deadline, extras=extras,
        )

    def _run_timeout(cmd: list[str], **_kw: object) -> SimpleNamespace:
        raise subprocess.TimeoutExpired(cmd, 5.0)

    monkeypatch.setattr(
        rsp,
        "_runtime_installer",
        lambda: SimpleNamespace(engine=SimpleNamespace(
            _native_retained_path=lambda p: str(p),
            run_owned=_run_timeout,
        )),
    )
    with pytest.raises(ValueError, match="Local application preparation failed:"):
        rsp.prepare_local_applications(
            tool, local_folder, names, output, commit="2" * 40, deadline=deadline, extras=extras,
        )


@pytest.mark.parametrize("mid_update_event", ["expire", "takeover"])
def test_run_update_steps_pins_prepared_lease_through_expiry_and_takeover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mid_update_event: str,
) -> None:
    from contextlib import nullcontext
    from types import SimpleNamespace
    from worktree_manager import (
        engine_client as ec,
        manager_update_check,
        runtime_source_update as rsu,
        self_install,
        update_orchestration,
    )

    cfg_root = tmp_path / ".copilot-extensions"
    cfg_root.mkdir()
    monkeypatch.setattr(pf, "default_override_root", lambda: cfg_root)
    monkeypatch.delenv(pf.OVERRIDE_ENV, raising=False)

    lease_a = _make_local_footprint(tmp_path / "lease-a", commit="a" * 40)
    lease_b = _make_local_footprint(tmp_path / "lease-b", commit="b" * 40)
    now = datetime.now(timezone.utc)
    (cfg_root / LEASE_FILE_NAME).write_text(
        json.dumps({
            "schema": LEASE_SCHEMA,
            "version": LEASE_VERSION,
            "lease_id": "leaseA",
            "path": str(lease_a),
            "owner_ref": "host/repo/wt-a",
            "worktree_id": "wt-a",
            "acquired_at": _fmt(now - timedelta(minutes=1)),
            "expires_at": _fmt(now + timedelta(hours=2)),
        }),
        encoding="utf-8",
    )

    monkeypatch.setattr(update_orchestration, "preflight_runtime_source", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        rsu,
        "prepare_suite",
        lambda *_a, **_kw: rsu.PreparedSuite(
            ["--runtime-sources", "{}"], ["agent-worktrees"], promoted_footprint=lease_a,
        ),
    )

    seen_self_update_envs: list[str | None] = []

    def _mutate_lease_during_self_update(*_a: object, **_kw: object) -> self_install.SelfUpdateResult:
        import os

        seen_self_update_envs.append(os.environ.get(pf.OVERRIDE_ENV))
        if mid_update_event == "expire":
            (cfg_root / LEASE_FILE_NAME).unlink()
        else:
            (cfg_root / LEASE_FILE_NAME).write_text(
                json.dumps({
                    "schema": LEASE_SCHEMA,
                    "version": LEASE_VERSION,
                    "lease_id": "leaseB",
                    "path": str(lease_b),
                    "owner_ref": "host/repo/wt-b",
                    "worktree_id": "wt-b",
                    "acquired_at": _fmt(now),
                    "expires_at": _fmt(now + timedelta(hours=2)),
                }),
                encoding="utf-8",
            )
        return self_install.SelfUpdateResult(action="already-current", version="1.0.0")

    monkeypatch.setattr(self_install, "self_update", _mutate_lease_during_self_update)
    monkeypatch.setattr(manager_update_check, "invalidate", lambda: None)

    seen_envs: list[str | None] = []

    def _fake_passthrough(_project: str | None, _args: list[str], **kw: object) -> int:
        env = kw.get("environment")
        assert isinstance(env, dict)
        seen_envs.append(env.get(pf.OVERRIDE_ENV))
        return 0

    monkeypatch.setattr(ec, "run_engine_passthrough", _fake_passthrough)

    fake_run = SimpleNamespace(
        child_environment=lambda env: dict(env) if env is not None else {},
        self_update_phase=lambda: nullcontext(),
        say=lambda *_a, **_kw: None,
        record_self_update=lambda *_a, **_kw: None,
        record_engine_error=lambda *_a, **_kw: None,
    )
    rc = update_orchestration.run_update_steps([], fake_run, version="1.0.0")  # type: ignore[arg-type]
    assert rc == 0
    assert seen_self_update_envs == [str(lease_a)]
    assert seen_envs == [str(lease_a)]


def test_run_update_steps_preserves_inherited_env_when_environment_is_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import nullcontext
    from types import SimpleNamespace
    from worktree_manager import (
        engine_client as ec,
        manager_update_check,
        runtime_source_update as rsu,
        self_install,
        update_orchestration,
    )

    lease_a = _make_local_footprint(tmp_path / "lease-a", commit="a" * 40)
    monkeypatch.setenv("SENTINEL_INHERITED_VAR", "keep-me")
    monkeypatch.delenv(pf.OVERRIDE_ENV, raising=False)
    monkeypatch.setattr(update_orchestration, "preflight_runtime_source", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        rsu,
        "prepare_suite",
        lambda *_a, **_kw: rsu.PreparedSuite(
            ["--runtime-sources", "{}"], ["agent-worktrees"], promoted_footprint=lease_a,
        ),
    )
    monkeypatch.setattr(
        self_install,
        "self_update",
        lambda **_kw: self_install.SelfUpdateResult(action="already-current", version="1.0.0"),
    )
    monkeypatch.setattr(manager_update_check, "invalidate", lambda: None)

    captured_env: list[dict[str, str]] = []

    def _fake_passthrough(_project: str | None, _args: list[str], **kw: object) -> int:
        env = kw.get("environment")
        assert isinstance(env, dict)
        captured_env.append(env)
        return 0

    monkeypatch.setattr(ec, "run_engine_passthrough", _fake_passthrough)
    fake_run = SimpleNamespace(
        child_environment=lambda env: env,  # returns None when environment=None
        self_update_phase=lambda: nullcontext(),
        say=lambda *_a, **_kw: None,
        record_self_update=lambda *_a, **_kw: None,
        record_engine_error=lambda *_a, **_kw: None,
    )
    rc = update_orchestration.run_update_steps([], fake_run, version="1.0.0", environment=None)  # type: ignore[arg-type]
    assert rc == 0
    assert captured_env[0].get(pf.OVERRIDE_ENV) == str(lease_a)
    assert captured_env[0].get("SENTINEL_INHERITED_VAR") == "keep-me"
    assert "PATH" in captured_env[0]


def test_run_update_steps_suppresses_post_preparation_lease_acquisition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import nullcontext
    from types import SimpleNamespace
    from plugin_resolve import resolve_promoted_marketplace_override
    from worktree_manager import (
        manager_update_check,
        runtime_source_update as rsu,
        self_install,
        update_orchestration,
    )

    cfg_root = tmp_path / ".copilot-extensions"
    cfg_root.mkdir()
    monkeypatch.setattr(pf, "default_override_root", lambda: cfg_root)
    monkeypatch.delenv(pf.OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(pf.OVERRIDE_DISABLE_ENV, raising=False)
    lease_late = _make_local_footprint(tmp_path / "lease-late", commit="c" * 40)

    monkeypatch.setattr(update_orchestration, "preflight_runtime_source", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        rsu,
        "prepare_suite",
        lambda *_a, **_kw: rsu.PreparedSuite(
            ["--runtime-sources", "{}"], ["agent-worktrees"], promoted_footprint=None,
        ),
    )

    def _acquire_late_lease(**_kw: object) -> self_install.SelfUpdateResult:
        now = datetime.now(timezone.utc)
        (cfg_root / LEASE_FILE_NAME).write_text(
            json.dumps({
                "schema": LEASE_SCHEMA,
                "version": LEASE_VERSION,
                "lease_id": "latelease1",
                "path": str(lease_late),
                "owner_ref": "host/repo/wt-late",
                "worktree_id": "wt-late",
                "acquired_at": _fmt(now - timedelta(minutes=1)),
                "expires_at": _fmt(now + timedelta(hours=2)),
            }),
            encoding="utf-8",
        )
        return self_install.SelfUpdateResult(action="already-current", version="1.0.0")

    monkeypatch.setattr(self_install, "self_update", _acquire_late_lease)
    monkeypatch.setattr(manager_update_check, "invalidate", lambda: None)

    import subprocess
    from worktree_manager import engine_toolchain_context as etc, picker_review

    monkeypatch.setattr(picker_review, "require_writable", lambda: None)
    monkeypatch.setattr(etc, "require_context", lambda *_a, **_kw: None)
    captured_env: list[dict[str, str]] = []

    def _fake_subprocess_run(_cmd: list[str], **kw: object) -> SimpleNamespace:
        env = kw.get("env")
        assert isinstance(env, dict)
        captured_env.append(env)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", _fake_subprocess_run)
    fake_run = SimpleNamespace(
        child_environment=lambda env: env,
        self_update_phase=lambda: nullcontext(),
        say=lambda *_a, **_kw: None,
        record_self_update=lambda *_a, **_kw: None,
        record_engine_error=lambda *_a, **_kw: None,
    )
    rc = update_orchestration.run_update_steps([], fake_run, version="1.0.0", environment=None)  # type: ignore[arg-type]
    assert rc == 0
    assert captured_env[0].get(pf.OVERRIDE_DISABLE_ENV) == "1"
    assert captured_env[0].get(pf.OVERRIDE_ENV) is None
    # Both Manager and plugin_resolve ignore the late-acquired lease under the passed env.
    assert pf.resolve_promoted_footprint_override_path(root=cfg_root, env=captured_env[0]) is None
    assert resolve_promoted_marketplace_override(root=cfg_root, env=captured_env[0]) is None


def test_repair_selection_and_prepare_update_honor_active_worktree_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worktree_manager import (
        application_footprints,
        runtime_source_config as rsc,
        runtime_source_prepare as rsp,
        runtime_source_update as rsu,
        update_bootstrap,
    )

    cfg_root = tmp_path / ".copilot-extensions"
    cfg_root.mkdir()
    monkeypatch.setattr(pf, "default_override_root", lambda: cfg_root)
    monkeypatch.delenv(pf.OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(pf.OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)

    leased = _make_local_footprint(tmp_path / "leased", commit="5" * 40)
    now = datetime.now(timezone.utc)
    (cfg_root / LEASE_FILE_NAME).write_text(
        json.dumps({
            "schema": LEASE_SCHEMA,
            "version": LEASE_VERSION,
            "lease_id": "repairlease1",
            "path": str(leased),
            "owner_ref": "host/repo/wt-r",
            "worktree_id": "wt-r",
            "acquired_at": _fmt(now - timedelta(minutes=1)),
            "expires_at": _fmt(now + timedelta(hours=2)),
        }),
        encoding="utf-8",
    )

    monkeypatch.setattr(rsu, "configured_source", lambda: rsc.RuntimeSource("marketplace"))
    monkeypatch.setattr(rsu, "_on_profile_new_footprint", lambda: True)
    monkeypatch.setattr(application_footprints, "install_footprint", lambda: "new")
    monkeypatch.setattr(rsp, "_load_local_promoted_fs", lambda _tool: None)
    monkeypatch.setattr(
        rsu,
        "acquire",
        lambda *_a, **_kw: pytest.fail("repair_selection must not acquire standing main while a lease is active"),
    )

    repair_calls: list[tuple[Path, str, str | None]] = []

    def _fake_local_repair(
        leased_target: Path, commit: str, environment: dict[str, str], *, deadline: float,
    ) -> update_bootstrap.RepairResult:
        del deadline
        repair_calls.append((leased_target.resolve(), commit, environment.get(pf.OVERRIDE_ENV)))
        return update_bootstrap.RepairResult(0, environment)

    monkeypatch.setattr(update_bootstrap, "_repair_local_application_engine", _fake_local_repair)

    rest = ["--repair-engine", str(tmp_path / "fresh-src"), "--force"]
    with rsu.repair_selection(rest) as runtime_source:
        assert runtime_source is None
        prepared = update_bootstrap.prepare_update(rest)
    assert prepared.exit_code == 0
    assert prepared.arguments == ["--force"]
    assert prepared.environment is not None
    assert prepared.environment.get(pf.OVERRIDE_ENV) == str(leased)
    assert repair_calls == [((leased / "generations" / "gen-1").resolve(), "5" * 40, str(leased))]


def test_prepare_suite_retains_shared_read_lease_through_engine_execution_blocking_repromotion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager, nullcontext
    from collections.abc import Iterator
    from types import SimpleNamespace
    from worktree_manager import (
        engine_client as ec,
        manager_update_check,
        runtime_source_config as rsc,
        runtime_source_prepare as rsp,
        runtime_source_update as rsu,
        self_install,
        update_orchestration,
    )

    cfg_root = tmp_path / ".copilot-extensions"
    cfg_root.mkdir()
    monkeypatch.setattr(pf, "default_override_root", lambda: cfg_root)
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(tmp_path / "manager"))
    monkeypatch.delenv(pf.OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(pf.OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)

    standing_mutable = _make_local_footprint(tmp_path / "standing-mutable", commit="1" * 40)
    (cfg_root / pf.OVERRIDE_FILE_NAME).write_text(
        json.dumps({"schema": pf.OVERRIDE_SCHEMA, "version": pf.OVERRIDE_VERSION, "path": str(standing_mutable)}),
        encoding="utf-8",
    )

    active_shared_readers = 0
    events: list[str] = []

    class _TrackingFS:
        @staticmethod
        @contextmanager
        def hold_footprint_lease(
            path: Path, *, exclusive: bool = False, deadline: float | None = None,
        ) -> Iterator[Path]:
            nonlocal active_shared_readers
            del deadline
            assert not exclusive and path.resolve() == standing_mutable.resolve()
            active_shared_readers += 1
            events.append("lock_enter")
            try:
                yield path
            finally:
                active_shared_readers -= 1
                events.append("lock_exit")

        @staticmethod
        @contextmanager
        def hold_generation_lease(
            folder: Path, generation_dir: str, *, deadline: float | None = None,
        ) -> Iterator[Path]:
            del deadline
            yield folder / generation_dir

    fake_tool = tmp_path / "tools" / "prepare_runtime_source.py"
    fake_tool.parent.mkdir(parents=True)
    fake_tool.write_text("# stub\n", encoding="utf-8")
    monkeypatch.setattr(rsu, "configured_source", lambda: rsc.RuntimeSource("marketplace"))
    monkeypatch.setattr(rsu, "_on_profile_new_footprint", lambda: True)
    monkeypatch.setattr(rsu, "_preparer", lambda: fake_tool)
    monkeypatch.setattr(rsp, "_load_local_promoted_fs", lambda _t: _TrackingFS)
    monkeypatch.setattr(ec, "engine_base_command", lambda: ["agent-worktrees"])
    monkeypatch.setattr(
        ec,
        "run_json",
        lambda *_a, **_kw: {
            "contract": 1,
            "runtime_sources": {
                "schema": rsu.SCHEMA,
                "version": rsu.CONTRACT,
                "application_footprint_targeting": 1,
                "application_profiles": {},
            },
            "entries": [{
                "id": "agent-worktrees", "title": "agent-worktrees", "kind": "universal",
                "enabled": "active", "installed": True, "payload": "1", "selected": "1",
                "running": "1", "source": "marketplace", "updatable": True, "limitation": "",
            }],
        },
    )
    monkeypatch.setattr(
        rsu,
        "prepare_local_applications",
        lambda _t, _f, names, out, **_kw: {n: out / "profiles" / n / "snapshot" for n in names},
    )
    monkeypatch.setattr(update_orchestration, "preflight_runtime_source", lambda *_a, **_kw: True)
    monkeypatch.setattr(manager_update_check, "invalidate", lambda: None)

    def _check_locked_during_self_update(**_kw: object) -> self_install.SelfUpdateResult:
        # An in-place re-promotion at the same standing_mutable path needs exclusive write lock,
        # which is blocked while active_shared_readers > 0.
        assert active_shared_readers == 1
        events.append("self_update")
        return self_install.SelfUpdateResult(action="already-current", version="1.0.0")

    def _check_locked_during_passthrough(_project: str | None, _args: list[str], **_kw: object) -> int:
        assert active_shared_readers == 1
        events.append("passthrough")
        return 0

    monkeypatch.setattr(self_install, "self_update", _check_locked_during_self_update)
    monkeypatch.setattr(ec, "run_engine_passthrough", _check_locked_during_passthrough)
    fake_run = SimpleNamespace(
        child_environment=lambda env: env,
        self_update_phase=lambda: nullcontext(),
        say=lambda *_a, **_kw: None,
        record_self_update=lambda *_a, **_kw: None,
        record_engine_error=lambda *_a, **_kw: None,
    )
    rc = update_orchestration.run_update_steps([], fake_run, version="1.0.0", environment=None)  # type: ignore[arg-type]
    assert rc == 0
    assert active_shared_readers == 0
    assert events == ["lock_enter", "self_update", "passthrough", "lock_exit"]


def test_promoted_checkout_override_accepted_across_repair_selection_bootstrap_and_prepare_suite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager
    from collections.abc import Iterator
    from worktree_manager import (
        application_footprints,
        engine_client as ec,
        runtime_source,
        runtime_source_config as rsc,
        runtime_source_prepare as rsp,
        runtime_source_update as rsu,
        update_bootstrap,
    )

    checkout = tmp_path / "promoted-checkout"
    checkout.mkdir()
    promoted_commit = "7" * 40
    promoted_meta: dict[str, object] = {"kind": "promoted-checkout", "commit": promoted_commit}

    monkeypatch.delenv(pf.OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(pf.OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(tmp_path / "manager"))
    monkeypatch.setattr(rsu, "configured_source", lambda: rsc.RuntimeSource("marketplace"))
    monkeypatch.setattr(rsu, "_on_profile_new_footprint", lambda: True)
    monkeypatch.setattr(application_footprints, "install_footprint", lambda: "new")
    monkeypatch.setattr(pf, "resolve_promoted_footprint_override", lambda **_kw: (checkout, promoted_meta))

    @contextmanager
    def _fake_resolve_leased(*_a: object, **_kw: object) -> Iterator[tuple[Path, dict[str, object], Path]]:
        yield (checkout, promoted_meta, checkout)

    monkeypatch.setattr(rsu, "resolve_leased_promoted_override", _fake_resolve_leased)
    monkeypatch.setattr(rsp, "resolve_leased_promoted_override", _fake_resolve_leased)

    acquired_selections: list[rsc.RuntimeSource] = []

    @contextmanager
    def _fake_acquire(sel: rsc.RuntimeSource, **_kw: object) -> Iterator[runtime_source.ResolvedSource]:
        acquired_selections.append(sel)
        yield runtime_source.ResolvedSource(sel, checkout, promoted_commit, "8" * 40, promoted_commit, promoted_commit)

    monkeypatch.setattr(rsu, "acquire", _fake_acquire)
    monkeypatch.setattr(
        update_bootstrap,
        "_repair_application_engine",
        lambda _rs, env: update_bootstrap.RepairResult(0, env),
    )
    monkeypatch.setattr(ec, "engine_base_command", lambda: ["agent-worktrees"])
    monkeypatch.setattr(ec, "installed_engine_command", lambda _env: ["agent-worktrees"])
    monkeypatch.setattr(
        ec,
        "run_json",
        lambda *_a, **_kw: {
            "contract": 1,
            "runtime_sources": {
                "schema": rsu.SCHEMA,
                "version": rsu.CONTRACT,
                "application_footprint_targeting": 1,
                "application_profiles": {},
            },
            "entries": [{
                "id": "agent-worktrees", "title": "agent-worktrees", "kind": "universal",
                "enabled": "active", "installed": True, "payload": "1", "selected": "1",
                "running": "1", "source": "marketplace", "updatable": True, "limitation": "",
            }],
        },
    )
    fake_tool = tmp_path / "tools" / "prepare_runtime_source.py"
    fake_tool.parent.mkdir(parents=True)
    fake_tool.write_text("# stub\n", encoding="utf-8")
    monkeypatch.setattr(rsu, "_preparer", lambda: fake_tool)
    monkeypatch.setattr(
        rsu,
        "prepare_applications",
        lambda _t, _r, names, out, **_kw: {n: out / "profiles" / n / "snapshot" for n in names},
    )

    rest = ["--repair-engine", str(tmp_path / "fresh-src"), "--force"]
    with rsu.repair_selection(rest) as rs:
        assert rs is not None
        assert acquired_selections == [rsc.RuntimeSource("exact", repo=str(checkout), ref=promoted_commit)]
        repaired = update_bootstrap.prepare_update(rest, runtime_source=rs)
        assert repaired.exit_code == 0
        assert repaired.environment is not None
        assert repaired.environment.get(pf.OVERRIDE_ENV) == str(checkout)
        with rsu.prepare_suite(None, repaired.arguments, environment=repaired.environment, runtime_source=rs) as suite:
            assert suite.promoted_footprint == checkout
            assert "--runtime-sources" in suite.arguments


def test_repair_local_application_engine_passes_nonexistent_output_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time
    from worktree_manager import runtime_source_prepare as rsp, update_bootstrap

    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(tmp_path / "manager"))
    fake_tool = tmp_path / "tools" / "prepare_runtime_source.py"
    fake_tool.parent.mkdir(parents=True)
    fake_tool.write_text("# stub\n", encoding="utf-8")
    monkeypatch.setattr(rsp, "preparer", lambda: fake_tool)

    seen_outputs: list[Path] = []

    def _fake_prepare_local_footprint(
        _tool: Path, _target: Path, output: Path, **_kw: object,
    ) -> Path:
        # bootstrap_manager_release.prepare_local() calls output.mkdir(parents=True, exist_ok=False).
        assert output.parent.is_dir()
        assert not output.exists()
        output.mkdir(parents=True, exist_ok=False)
        seen_outputs.append(output)
        return output / "footprint"

    monkeypatch.setattr(rsp, "prepare_local_footprint", _fake_prepare_local_footprint)
    monkeypatch.setattr(
        update_bootstrap,
        "_install_repaired_engine_footprint",
        lambda _fp, env, *, deadline: update_bootstrap.RepairResult(0, env),
    )

    leased_gen = tmp_path / "leased-gen"
    leased_gen.mkdir()
    res = update_bootstrap._repair_local_application_engine(
        leased_gen, "a" * 40, {"PATH": "/usr/bin"}, deadline=time.monotonic() + 60.0,
    )
    assert res.exit_code == 0
    assert len(seen_outputs) == 1
    assert seen_outputs[0].name == "output"


