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


