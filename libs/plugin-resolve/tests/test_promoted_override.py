"""Tests for plugin_resolve.promoted_override."""

from __future__ import annotations

import json
from pathlib import Path
import time

import pytest

from plugin_resolve import (
    PROMOTED_OVERRIDE_ENV,
    PROMOTED_OVERRIDE_FILE_NAME,
    PromotedOverrideError,
    resolve_promoted_marketplace_override,
)
from plugin_resolve.promoted_override import (
    LOCAL_MANIFEST_NAME,
    LOCAL_MANIFEST_SCHEMA,
    LOCAL_MANIFEST_VERSION,
    OVERRIDE_SCHEMA,
    OVERRIDE_VERSION,
)


def _make_footprint(
    root: Path,
    *,
    commit: str = "a" * 40,
    gen_id: str = "gen-1",
    include_marketplace_dir: bool = True,
    plugins: tuple[str, ...] = ("agent-worktrees", "efforts"),
) -> Path:
    gen_root = root / "generations" / gen_id
    market = gen_root / "marketplace"
    (market / ".github" / "plugin").mkdir(parents=True)
    (market / ".github" / "plugin" / "marketplace.json").write_text(
        json.dumps(
            {
                "name": "copilot-extensions",
                "plugins": [
                    {"name": name, "source": f"plugins/{name}"}
                    for name in plugins
                ],
            }
        ),
        encoding="utf-8",
    )
    for name in plugins:
        pdir = market / "plugins" / name
        pdir.mkdir(parents=True)
        (pdir / "plugin.json").write_text(json.dumps({"name": name}), encoding="utf-8")

    manifest: dict[str, object] = {
        "schema": LOCAL_MANIFEST_SCHEMA,
        "version": LOCAL_MANIFEST_VERSION,
        "kind": "local-promotion",
        "source_commit": commit,
        "source_tree": "b" * 40,
        "generation_dir": f"generations/{gen_id}",
        "wheels_dir": f"generations/{gen_id}/wheels",
        "apps": ["agent-worktrees"],
    }
    if include_marketplace_dir:
        manifest["marketplace_dir"] = f"generations/{gen_id}/marketplace"
    (root / LOCAL_MANIFEST_NAME).write_text(json.dumps(manifest), encoding="utf-8")
    return root


def test_resolve_precedence_and_plugin_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    cfg_root = home / ".copilot-extensions"
    cfg_root.mkdir()
    from_file = _make_footprint(home / "from-file", commit="1" * 40, gen_id="g-file")
    from_env = _make_footprint(tmp_path / "from-env", commit="2" * 40, gen_id="g-env")
    from_cli = _make_footprint(tmp_path / "from-cli", commit="3" * 40, gen_id="g-cli")

    assert resolve_promoted_marketplace_override(root=cfg_root, env={}) is None

    (cfg_root / PROMOTED_OVERRIDE_FILE_NAME).write_text(
        json.dumps({
            "schema": OVERRIDE_SCHEMA,
            "version": OVERRIDE_VERSION,
            "path": "~/from-file",
        }),
        encoding="utf-8",
    )
    resolved = resolve_promoted_marketplace_override(root=cfg_root, env={})
    assert resolved is not None
    assert resolved.footprint_root == from_file.resolve()
    assert resolved.marketplace_dir == (from_file / "generations" / "g-file" / "marketplace").resolve()
    assert resolved.source_commit == "1" * 40
    assert resolved.marketplace_definition() == {
        "source": {
            "source": "directory",
            "path": resolved.marketplace_dir.as_posix(),
        }
    }
    assert resolved.plugin_dir("efforts") == resolved.marketplace_dir / "plugins" / "efforts"
    assert resolved.plugin_dir("missing") is None

    # Empty env falls through to config file.
    resolved_empty = resolve_promoted_marketplace_override(
        root=cfg_root, env={PROMOTED_OVERRIDE_ENV: ""},
    )
    assert resolved_empty is not None and resolved_empty.source_commit == "1" * 40

    # Env overrides config file.
    resolved_env = resolve_promoted_marketplace_override(
        root=cfg_root, env={PROMOTED_OVERRIDE_ENV: str(from_env)},
    )
    assert resolved_env is not None and resolved_env.source_commit == "2" * 40

    # Explicit overrides env and config file.
    resolved_cli = resolve_promoted_marketplace_override(
        explicit=from_cli, root=cfg_root, env={PROMOTED_OVERRIDE_ENV: str(from_env)},
    )
    assert resolved_cli is not None and resolved_cli.source_commit == "3" * 40


def test_resolve_fails_closed_on_invalid_or_legacy_targets(tmp_path: Path) -> None:
    cfg_root = tmp_path / "suite-root"
    cfg_root.mkdir()

    # Dual-field mixed-version manifest (marketplace_dir under generation_dir for legacy readers +
    # persistent_marketplace_dir at constant <root>/marketplace) resolves to <root>/marketplace.
    const_root = tmp_path / "const-fp"
    const_gen = const_root / "generations" / "g-const"
    (const_gen / "wheels").mkdir(parents=True)
    (const_gen / "apps" / "agent-worktrees").mkdir(parents=True)
    for mp_dir in (const_gen / "marketplace", const_root / "marketplace"):
        (mp_dir / ".github" / "plugin").mkdir(parents=True)
        (mp_dir / ".github" / "plugin" / "marketplace.json").write_text(
            json.dumps({"name": "copilot-extensions", "plugins": [{"name": "efforts", "source": "./plugins/efforts"}]}),
            encoding="utf-8",
        )
        (mp_dir / "plugins" / "efforts").mkdir(parents=True)
        (mp_dir / "plugins" / "efforts" / "plugin.json").write_text('{"name":"efforts"}\n', encoding="utf-8")
    const_mp = const_root / "marketplace"
    (const_root / "promoted-footprint.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.promoted-footprint",
            "version": 1,
            "kind": "local-promotion",
            "source_commit": "a" * 40,
            "source_tree": "b" * 40,
            "apps": ["agent-worktrees"],
            "generation_dir": "generations/g-const",
            "wheels_dir": "generations/g-const/wheels",
            "marketplace_dir": "generations/g-const/marketplace",
            "persistent_marketplace_dir": "marketplace",
        }),
        encoding="utf-8",
    )
    resolved_const = resolve_promoted_marketplace_override(
        env={"COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT": str(const_root)},
        root=cfg_root,
    )
    assert resolved_const is not None
    assert resolved_const.marketplace_dir == const_mp.resolve()
    assert resolved_const.marketplace_definition()["source"]["path"] == const_mp.resolve().as_posix()

    # Pure constant-target manifest (no generation_dir, marketplace_dir="marketplace") resolves directly.
    flat_root = tmp_path / "flat-fp"
    (flat_root / "wheels").mkdir(parents=True)
    (flat_root / "apps" / "agent-worktrees").mkdir(parents=True)
    flat_mp = flat_root / "marketplace"
    (flat_mp / ".github" / "plugin").mkdir(parents=True)
    (flat_mp / ".github" / "plugin" / "marketplace.json").write_text(
        json.dumps({"name": "copilot-extensions", "plugins": [{"name": "efforts", "source": "./plugins/efforts"}]}),
        encoding="utf-8",
    )
    (flat_mp / "plugins" / "efforts").mkdir(parents=True)
    (flat_mp / "plugins" / "efforts" / "plugin.json").write_text('{"name":"efforts"}\n', encoding="utf-8")
    (flat_root / "promoted-footprint.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.promoted-footprint",
            "version": 1,
            "kind": "local-promotion",
            "source_commit": "c" * 40,
            "source_tree": "d" * 40,
            "apps": ["agent-worktrees"],
            "wheels_dir": "wheels",
            "marketplace_dir": "marketplace",
        }),
        encoding="utf-8",
    )
    resolved_flat = resolve_promoted_marketplace_override(explicit=flat_root, root=cfg_root, env={})
    assert resolved_flat is not None
    assert resolved_flat.generation_dir is None
    assert resolved_flat.marketplace_dir == flat_mp.resolve()

    # Legacy generation-scoped manifest with commit-bound <root>/marketplace still prefers constant <root>/marketplace.
    (const_root / "marketplace-manifest.json").write_text(
        json.dumps({"source_commit": "a" * 40, "source_tree": "b" * 40}),
        encoding="utf-8",
    )
    (const_root / "promoted-footprint.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.promoted-footprint",
            "version": 1,
            "kind": "local-promotion",
            "source_commit": "a" * 40,
            "source_tree": "b" * 40,
            "apps": ["agent-worktrees"],
            "generation_dir": "generations/g-const",
            "wheels_dir": "generations/g-const/wheels",
            "marketplace_dir": "generations/g-const/marketplace",
        }),
        encoding="utf-8",
    )
    resolved_bound = resolve_promoted_marketplace_override(explicit=const_root, root=cfg_root, env={})
    assert resolved_bound is not None
    assert resolved_bound.marketplace_dir == const_mp.resolve()

    # Legacy generation missing marketplace_dir fails closed.
    legacy = _make_footprint(tmp_path / "legacy", include_marketplace_dir=False)
    with pytest.raises(PromotedOverrideError, match="marketplace_dir"):
        resolve_promoted_marketplace_override(explicit=legacy, root=cfg_root, env={})

    # Raw source directory (.changefiles) fails closed.
    raw = tmp_path / "raw"
    (raw / ".changefiles").mkdir(parents=True)
    with pytest.raises(PromotedOverrideError, match="raw source footprint"):
        resolve_promoted_marketplace_override(explicit=raw, root=cfg_root, env={})

    # Missing declared plugin.json fails closed.
    broken = _make_footprint(tmp_path / "broken")
    (broken / "generations" / "gen-1" / "marketplace" / "plugins" / "efforts" / "plugin.json").unlink()
    with pytest.raises(PromotedOverrideError, match="missing plugin.json"):
        resolve_promoted_marketplace_override(explicit=broken, root=cfg_root, env={})

    # Relative path fails closed.
    with pytest.raises(PromotedOverrideError, match="absolute path"):
        resolve_promoted_marketplace_override(explicit="relative/dir", root=cfg_root, env={})


def test_absent_override_under_symlinked_profile_returns_none(tmp_path: Path) -> None:
    real_home = tmp_path / "real-home"
    (real_home / ".copilot-extensions").mkdir(parents=True)
    linked_home = tmp_path / "linked-home"
    try:
        linked_home.symlink_to(real_home, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    linked_root = linked_home / ".copilot-extensions"

    assert resolve_promoted_marketplace_override(root=linked_root, env={}) is None

    valid = _make_footprint(tmp_path / "valid")
    (real_home / ".copilot-extensions" / PROMOTED_OVERRIDE_FILE_NAME).write_text(
        json.dumps({"schema": OVERRIDE_SCHEMA, "version": OVERRIDE_VERSION, "path": str(valid)}),
        encoding="utf-8",
    )
    with pytest.raises(PromotedOverrideError, match="linked paths"):
        resolve_promoted_marketplace_override(root=linked_root, env={})


def test_worktree_lease_precedence_expiry_and_bounds(tmp_path: Path) -> None:
    from plugin_resolve import (
        PROMOTED_LEASE_FILE_NAME,
        PROMOTED_LEASE_SCHEMA,
        PROMOTED_LEASE_VERSION,
        PROMOTED_MAX_LEASE_TTL_SECONDS,
        PromotedLeaseError,
        active_promoted_footprint_lease,
        configured_promoted_footprint_root,
        read_promoted_footprint_lease,
        remove_promoted_footprint_lease,
        write_promoted_footprint_lease,
    )

    cfg_root = tmp_path / "suite"
    cfg_root.mkdir()
    standing = _make_footprint(tmp_path / "standing")
    leased = _make_footprint(tmp_path / "leased")
    env_fp = _make_footprint(tmp_path / "env-fp")

    (cfg_root / PROMOTED_OVERRIDE_FILE_NAME).write_text(
        json.dumps({"schema": OVERRIDE_SCHEMA, "version": OVERRIDE_VERSION, "path": str(standing)}),
        encoding="utf-8",
    )

    # Active lease outranks standing override, while env & explicit still outrank lease.
    written = write_promoted_footprint_lease(
        path=leased,
        owner_ref="host/repo/wt-1",
        worktree_id="wt-1",
        ttl_seconds=3600.0,
        root=cfg_root,
        source_commit="c" * 40,
        reason="urgent bridge fix",
    )
    assert active_promoted_footprint_lease(cfg_root) is not None
    assert configured_promoted_footprint_root(root=cfg_root, env={}) == leased.resolve()

    resolved_leased = resolve_promoted_marketplace_override(root=cfg_root, env={})
    assert resolved_leased is not None
    assert resolved_leased.footprint_root == leased.resolve()

    resolved_env = resolve_promoted_marketplace_override(
        root=cfg_root, env={PROMOTED_OVERRIDE_ENV: str(env_fp)},
    )
    assert resolved_env is not None
    assert resolved_env.footprint_root == env_fp.resolve()

    # Expired lease is ignored automatically -> falls back to standing override (and None when standing absent).
    expired_epoch = time.time() - 7200.0
    write_promoted_footprint_lease(
        path=leased,
        owner_ref="host/repo/wt-1",
        worktree_id="wt-1",
        ttl_seconds=60.0,
        root=cfg_root,
        now=expired_epoch,
    )
    expired_record = read_promoted_footprint_lease(cfg_root)
    assert expired_record is not None and expired_record.is_expired()
    assert active_promoted_footprint_lease(cfg_root) is None
    assert configured_promoted_footprint_root(root=cfg_root, env={}) == standing.resolve()

    resolved_fallback = resolve_promoted_marketplace_override(root=cfg_root, env={})
    assert resolved_fallback is not None
    assert resolved_fallback.footprint_root == standing.resolve()

    (cfg_root / PROMOTED_OVERRIDE_FILE_NAME).unlink()
    assert resolve_promoted_marketplace_override(root=cfg_root, env={}) is None

    # TTL > 24h is rejected on write and on hand-edited read (fail-closed).
    with pytest.raises(PromotedLeaseError, match="24h"):
        write_promoted_footprint_lease(
            path=leased,
            owner_ref="host/repo/wt-1",
            worktree_id="wt-1",
            ttl_seconds=PROMOTED_MAX_LEASE_TTL_SECONDS + 1.0,
            root=cfg_root,
        )
    (cfg_root / PROMOTED_LEASE_FILE_NAME).write_text(
        json.dumps({
            "schema": PROMOTED_LEASE_SCHEMA,
            "version": PROMOTED_LEASE_VERSION,
            "lease_id": "badttl01",
            "path": str(leased),
            "owner_ref": "host/repo/wt-1",
            "worktree_id": "wt-1",
            "acquired_at": "2026-12-14T00:00:00Z",
            "expires_at": "2026-12-20T00:00:00Z",
        }),
        encoding="utf-8",
    )
    with pytest.raises(PromotedOverrideError, match="TTL exceeds"):
        resolve_promoted_marketplace_override(root=cfg_root, env={})

    # Safe remove respects expected_lease_id on valid leases, and unconditionally removes corrupt leases when None.
    assert remove_promoted_footprint_lease(cfg_root) is True
    assert not (cfg_root / PROMOTED_LEASE_FILE_NAME).exists()

    fresh = write_promoted_footprint_lease(
        path=leased, owner_ref="host/repo/wt-1", worktree_id="wt-1", ttl_seconds=600.0, root=cfg_root,
    )
    assert remove_promoted_footprint_lease(cfg_root, expected_lease_id="wrong") is False
    assert (cfg_root / PROMOTED_LEASE_FILE_NAME).is_file()
    assert remove_promoted_footprint_lease(cfg_root, expected_lease_id=fresh.lease_id) is True
    assert not (cfg_root / PROMOTED_LEASE_FILE_NAME).exists()
    assert written.lease_id != ""


def test_resolve_leased_promoted_marketplace_override_rechecks_on_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Iterator
    from contextlib import contextmanager
    from plugin_resolve import (
        PROMOTED_LEASE_FILE_NAME,
        promoted_override as po,
        resolve_leased_promoted_marketplace_override,
        write_promoted_footprint_lease,
    )

    cfg_root = tmp_path / "suite"
    cfg_root.mkdir()
    standing = _make_footprint(tmp_path / "standing")
    leased = _make_footprint(tmp_path / "leased")
    (cfg_root / PROMOTED_OVERRIDE_FILE_NAME).write_text(
        json.dumps({"schema": OVERRIDE_SCHEMA, "version": OVERRIDE_VERSION, "path": str(standing)}),
        encoding="utf-8",
    )
    write_promoted_footprint_lease(
        path=leased, owner_ref="host/repo/wt-1", worktree_id="wt-1", ttl_seconds=600.0, root=cfg_root,
    )

    events: list[tuple[str, Path]] = []
    real_validate = po._validate_footprint

    @contextmanager
    def _sim_read_lease(footprint_root: Path, *, timeout: float = 30.0) -> Iterator[Path]:
        del timeout
        resolved = Path(footprint_root).resolve()
        events.append(("lock", resolved))
        if resolved == leased.resolve():
            # Simulate lease expiry/release between discovery and lock acquisition.
            (cfg_root / PROMOTED_LEASE_FILE_NAME).unlink(missing_ok=True)
        yield resolved

    def _sim_validate(directory: Path) -> po.PromotedMarketplaceOverride:
        events.append(("validate", Path(directory).resolve()))
        return real_validate(directory)

    monkeypatch.setattr(po, "hold_promoted_footprint_read_lease", _sim_read_lease)
    monkeypatch.setattr(po, "_validate_footprint", _sim_validate)

    with resolve_leased_promoted_marketplace_override(root=cfg_root, env={}) as resolved:
        assert resolved is not None
        assert resolved.footprint_root == standing.resolve()
    # Standing footprint MUST be locked BEFORE _validate_footprint is called on it.
    first_standing_lock = next(i for i, e in enumerate(events) if e == ("lock", standing.resolve()))
    first_standing_validate = next(i for i, e in enumerate(events) if e == ("validate", standing.resolve()))
    assert first_standing_lock < first_standing_validate


def test_write_promoted_footprint_lease_handles_partial_os_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    from plugin_resolve import (
        read_promoted_footprint_lease,
        write_promoted_footprint_lease,
    )

    cfg_root = tmp_path / "suite"
    cfg_root.mkdir()
    leased = _make_footprint(tmp_path / "leased")
    real_write = os.write
    chunks: list[int] = []

    def _chunked_write(fd: int, data: bytes | memoryview) -> int:
        buf = bytes(data)
        piece = buf[:7] if len(buf) > 7 else buf
        written = real_write(fd, piece)
        chunks.append(written)
        return written

    monkeypatch.setattr(os, "write", _chunked_write)
    written = write_promoted_footprint_lease(
        path=leased, owner_ref="host/repo/wt-1", worktree_id="wt-1", ttl_seconds=600.0, root=cfg_root,
    )
    assert len(chunks) > 5
    reloaded = read_promoted_footprint_lease(cfg_root)
    assert reloaded == written

    # Expired lease whose retired target path later became a symlink still falls back cleanly.
    real_dir = tmp_path / "real-retired"
    real_dir.mkdir()
    sym_target = tmp_path / "retired-link"
    try:
        sym_target.symlink_to(real_dir, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    (cfg_root / PROMOTED_OVERRIDE_FILE_NAME).write_text(
        json.dumps({"schema": OVERRIDE_SCHEMA, "version": OVERRIDE_VERSION, "path": str(leased)}),
        encoding="utf-8",
    )
    from plugin_resolve import PROMOTED_LEASE_FILE_NAME, PROMOTED_LEASE_SCHEMA, PROMOTED_LEASE_VERSION
    (cfg_root / PROMOTED_LEASE_FILE_NAME).write_text(
        json.dumps({
            "schema": PROMOTED_LEASE_SCHEMA,
            "version": PROMOTED_LEASE_VERSION,
            "lease_id": "expiredlink1",
            "path": str(sym_target),
            "owner_ref": "host/repo/wt-1",
            "worktree_id": "wt-1",
            "acquired_at": "2020-01-01T00:00:00Z",
            "expires_at": "2020-01-01T01:00:00Z",
        }),
        encoding="utf-8",
    )
    fallback = resolve_promoted_marketplace_override(root=cfg_root, env={})
    assert fallback is not None and fallback.footprint_root == leased.resolve()


def test_same_second_lease_rewrites_emit_distinct_revision_tokens(tmp_path: Path) -> None:
    from plugin_resolve import (
        read_promoted_footprint_lease,
        write_promoted_footprint_lease,
    )

    cfg_root = tmp_path / "suite"
    cfg_root.mkdir()
    leased = _make_footprint(tmp_path / "leased")
    fixed_now = 1_800_000_000.0
    first = write_promoted_footprint_lease(
        path=leased,
        owner_ref="host/repo/wt-1",
        worktree_id="wt-1",
        ttl_seconds=600.0,
        root=cfg_root,
        lease_id="same-id-1",
        acquired_at="2026-12-14T00:00:00Z",
        now=fixed_now,
    )
    second = write_promoted_footprint_lease(
        path=leased,
        owner_ref="host/repo/wt-1",
        worktree_id="wt-1",
        ttl_seconds=600.0,
        root=cfg_root,
        lease_id="same-id-1",
        acquired_at="2026-12-14T00:00:00Z",
        now=fixed_now,
    )
    assert first.revision is not None and second.revision is not None
    assert first.revision != second.revision
    assert first.expires_at == second.expires_at
    assert first.renewed_at == second.renewed_at
    assert read_promoted_footprint_lease(cfg_root) == second


def _make_main_marketplace(suite_root: Path, plugins: tuple[str, ...] = ("agent-worktrees",)) -> Path:
    suite_root.mkdir(parents=True, exist_ok=True)
    (suite_root / "install-footprint").write_text("new\n", encoding="utf-8")
    market = suite_root / "main-marketplace"
    (market / ".github" / "plugin").mkdir(parents=True)
    (market / ".github" / "release-pipeline-state.json").write_text(
        json.dumps({"last_promotion": {"dev_head": "c" * 40}}),
        encoding="utf-8",
    )
    (market / ".github" / "plugin" / "marketplace.json").write_text(
        json.dumps({
            "name": "copilot-extensions",
            "plugins": [{"name": name, "source": f"plugins/{name}"} for name in plugins],
        }),
        encoding="utf-8",
    )
    for name in plugins:
        pdir = market / "plugins" / name
        pdir.mkdir(parents=True)
        (pdir / "plugin.json").write_text(json.dumps({"name": name}), encoding="utf-8")
    return market


def test_build_plan_copy_peels_host_main_marketplace_overlay_to_committed_remote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from plugin_resolve import promoted_override as po
    from plugin_resolve.reflection import build_plan
    from plugin_resolve.target import requires_repository_binding

    suite_root = tmp_path / "suite"
    main_mp = _make_main_marketplace(suite_root)
    monkeypatch.setattr(po, "default_override_root", lambda: suite_root)

    repo = tmp_path / "harness"
    settings_dir = repo / ".github" / "copilot"
    settings_dir.mkdir(parents=True)
    committed_remote = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    overlay_local = {"source": {"source": "directory", "path": main_mp.as_posix()}}
    (settings_dir / "settings.json").write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": committed_remote}}),
        encoding="utf-8",
    )
    (settings_dir / "settings.local.json").write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": overlay_local}}),
        encoding="utf-8",
    )

    specs = [{"source": "agent-worktrees@copilot-extensions", "enable": True}]
    assert requires_repository_binding(specs, [repo], environment={}) is False

    plan = build_plan(
        specs,
        [repo],
        marketplaces={"copilot-extensions": overlay_local},
        local_mode="copy",
        environment={},
    )
    assert plan["marketplaces"]["copilot-extensions"] == committed_remote
    assert plan["plugins"] == [{
        "source": "agent-worktrees@copilot-extensions",
        "enable": True,
        "marketplace": committed_remote,
    }]


def test_build_plan_copy_peels_overlay_without_committed_declaration_to_resolve_on_target(
    tmp_path: Path,
) -> None:
    from plugin_resolve.reflection import build_plan

    footprint = _make_footprint(tmp_path / "promoted")
    market = footprint / "generations" / "gen-1" / "marketplace"
    repo = tmp_path / "harness"
    settings_dir = repo / ".github" / "copilot"
    settings_dir.mkdir(parents=True)
    overlay_local = {"source": {"source": "directory", "path": market.as_posix()}}
    (settings_dir / "settings.local.json").write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": overlay_local}}),
        encoding="utf-8",
    )

    plan = build_plan(
        [{"source": "agent-worktrees@copilot-extensions", "enable": True}],
        [repo],
        marketplaces={"copilot-extensions": overlay_local},
        local_mode="copy",
        environment={PROMOTED_OVERRIDE_ENV: str(footprint)},
    )
    assert "copilot-extensions" not in plan["marketplaces"]
    assert plan["plugins"] == [{
        "source": "agent-worktrees@copilot-extensions",
        "enable": True,
        "resolve_on_target": True,
    }]


def test_build_plan_copy_rejects_committed_or_unverified_external_copilot_extensions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from plugin_resolve import promoted_override as po
    from plugin_resolve.reflection import build_plan
    from plugin_resolve.target import requires_repository_binding

    suite_root = tmp_path / "suite"
    main_mp = _make_main_marketplace(suite_root)
    monkeypatch.setattr(po, "default_override_root", lambda: suite_root)

    # 1. Committed settings.json pointing outside the repo MUST still fail closed.
    committed_repo = tmp_path / "committed-escape"
    (committed_repo / ".github" / "copilot").mkdir(parents=True)
    (committed_repo / ".github" / "copilot" / "settings.json").write_text(
        json.dumps({
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {"source": "directory", "path": main_mp.as_posix()},
                }
            }
        }),
        encoding="utf-8",
    )
    specs = [{"source": "agent-worktrees@copilot-extensions", "enable": True}]
    assert requires_repository_binding(specs, [committed_repo], environment={}) is True
    with pytest.raises(ValueError, match="Local marketplace escapes declaring checkout: copilot-extensions"):
        build_plan(specs, [committed_repo], local_mode="copy", environment={})

    # 2. settings.local.json pointing to an arbitrary external path outside the host's
    #    promoted footprint MUST still fail closed.
    arbitrary = _make_main_marketplace(tmp_path / "other-root")
    arbitrary_repo = tmp_path / "arbitrary-local"
    (arbitrary_repo / ".github" / "copilot").mkdir(parents=True)
    (arbitrary_repo / ".github" / "copilot" / "settings.local.json").write_text(
        json.dumps({
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {"source": "directory", "path": arbitrary.as_posix()},
                }
            }
        }),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Local marketplace escapes declaring checkout: copilot-extensions"):
        build_plan(specs, [arbitrary_repo], local_mode="copy", environment={})


def test_build_plan_copy_peeling_overlay_only_first_root_preserves_later_root_local_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from plugin_resolve import promoted_override as po
    from plugin_resolve.reflection import build_plan

    suite_root = tmp_path / "suite"
    main_mp = _make_main_marketplace(suite_root)
    monkeypatch.setattr(po, "default_override_root", lambda: suite_root)

    first = tmp_path / "first"
    (first / ".github" / "copilot").mkdir(parents=True)
    overlay_local = {"source": {"source": "directory", "path": main_mp.as_posix()}}
    (first / ".github" / "copilot" / "settings.local.json").write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": overlay_local}}),
        encoding="utf-8",
    )

    second = tmp_path / "second"
    second_mp = second / ".ai"
    (second_mp / ".github" / "plugin").mkdir(parents=True)
    (second_mp / ".github" / "plugin" / "marketplace.json").write_text(
        json.dumps({
            "name": "copilot-extensions",
            "plugins": [{"name": "agent-worktrees", "source": "plugins/agent-worktrees"}],
        }),
        encoding="utf-8",
    )
    (second_mp / "plugins" / "agent-worktrees").mkdir(parents=True)
    (second_mp / "plugins" / "agent-worktrees" / "plugin.json").write_text(
        json.dumps({"name": "agent-worktrees"}),
        encoding="utf-8",
    )
    (second / ".github" / "copilot").mkdir(parents=True)
    # Committed remote shadowed by legitimate in-repo settings.local.json in second root.
    (second / ".github" / "copilot" / "settings.json").write_text(
        json.dumps({
            "extraKnownMarketplaces": {
                "copilot-extensions": {"source": {"source": "github", "repo": "shadowed/repo"}},
            }
        }),
        encoding="utf-8",
    )
    second_local_def = {"source": {"source": "directory", "path": "./.ai"}}
    (second / ".github" / "copilot" / "settings.local.json").write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": second_local_def}}),
        encoding="utf-8",
    )

    plan = build_plan(
        [{"source": "agent-worktrees@copilot-extensions", "enable": True}],
        [first, second],
        marketplaces={"copilot-extensions": overlay_local},
        local_mode="copy",
        environment={},
    )
    assert plan["marketplaces"]["copilot-extensions"] == second_local_def
    item = plan["plugins"][0]
    assert "archive" in item and item["relative"] == ".ai/plugins/agent-worktrees"


def test_requires_repository_binding_checks_restored_committed_absolute_in_checkout_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from plugin_resolve import promoted_override as po
    from plugin_resolve.target import requires_repository_binding

    suite_root = tmp_path / "suite"
    main_mp = _make_main_marketplace(suite_root)
    monkeypatch.setattr(po, "default_override_root", lambda: suite_root)

    repo = tmp_path / "repo"
    in_checkout_mp = repo / ".ai"
    in_checkout_mp.mkdir(parents=True)
    (repo / ".github" / "copilot").mkdir(parents=True)
    (repo / ".github" / "copilot" / "settings.json").write_text(
        json.dumps({
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {"source": "directory", "path": in_checkout_mp.resolve().as_posix()},
                }
            }
        }),
        encoding="utf-8",
    )
    (repo / ".github" / "copilot" / "settings.local.json").write_text(
        json.dumps({
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {"source": "directory", "path": main_mp.as_posix()},
                }
            }
        }),
        encoding="utf-8",
    )

    specs = [{"source": "agent-worktrees@copilot-extensions", "enable": True}]
    assert requires_repository_binding(specs, [repo], environment={}) is True


def test_default_main_marketplace_fallback_on_selector_new(tmp_path: Path) -> None:
    from plugin_resolve.promoted_override import (
        INSTALL_FOOTPRINT_FILE,
        MAIN_MARKETPLACE_DIR_NAME,
        OVERRIDE_DISABLE_ENV,
        PIPELINE_STATE_PATH,
        configured_promoted_footprint_root,
    )

    cfg_root = tmp_path / "suite"
    cfg_root.mkdir()
    main_mp = cfg_root / MAIN_MARKETPLACE_DIR_NAME
    (main_mp / ".github" / "plugin").mkdir(parents=True)
    (main_mp / ".github" / "plugin" / "marketplace.json").write_text(
        json.dumps({
            "name": "copilot-extensions",
            "plugins": [{"name": "agent-roles", "source": "plugins/agent-roles"}],
        }),
        encoding="utf-8",
    )
    (main_mp / "plugins" / "agent-roles").mkdir(parents=True)
    (main_mp / "plugins" / "agent-roles" / "plugin.json").write_text(
        json.dumps({"name": "agent-roles", "version": "0.8.2-dev1"}),
        encoding="utf-8",
    )
    (main_mp / PIPELINE_STATE_PATH).write_text(
        json.dumps({
            "schema": "copilot-extensions.release-pipeline-state",
            "version": 1,
            "last_promotion": {"dev_head": "4" * 40, "main_before": "3" * 40},
        }),
        encoding="utf-8",
    )

    # Absent or legacy install-footprint ignores main-marketplace.
    assert resolve_promoted_marketplace_override(root=cfg_root, env={}) is None
    assert configured_promoted_footprint_root(root=cfg_root, env={}) is None
    (cfg_root / INSTALL_FOOTPRINT_FILE).write_text("legacy\n", encoding="utf-8")
    assert resolve_promoted_marketplace_override(root=cfg_root, env={}) is None
    assert configured_promoted_footprint_root(root=cfg_root, env={}) is None

    # selector=new resolves <suite>/main-marketplace automatically.
    (cfg_root / INSTALL_FOOTPRINT_FILE).write_text("new\n", encoding="utf-8")
    resolved = resolve_promoted_marketplace_override(root=cfg_root, env={})
    assert resolved is not None
    assert resolved.footprint_root == main_mp.resolve()
    assert resolved.marketplace_dir == main_mp.resolve()
    assert resolved.source_commit == "4" * 40
    assert resolved.plugin_dir("agent-roles") == (main_mp / "plugins" / "agent-roles").resolve()
    assert configured_promoted_footprint_root(root=cfg_root, env={}) == main_mp.resolve()

    # Disable env turns off the fallback.
    assert resolve_promoted_marketplace_override(root=cfg_root, env={OVERRIDE_DISABLE_ENV: "1"}) is None
    assert configured_promoted_footprint_root(root=cfg_root, env={OVERRIDE_DISABLE_ENV: "1"}) is None

    # Explicit override file still wins over main-marketplace.
    explicit_fp = _make_footprint(tmp_path / "explicit-fp", commit="5" * 40, gen_id="g-exp")
    (cfg_root / PROMOTED_OVERRIDE_FILE_NAME).write_text(
        json.dumps({"schema": OVERRIDE_SCHEMA, "version": OVERRIDE_VERSION, "path": str(explicit_fp)}),
        encoding="utf-8",
    )
    overridden = resolve_promoted_marketplace_override(root=cfg_root, env={})
    assert overridden is not None and overridden.source_commit == "5" * 40
    (cfg_root / PROMOTED_OVERRIDE_FILE_NAME).unlink()

    # Raw source (.changefiles) inside main-marketplace fails closed.
    (main_mp / ".changefiles").mkdir()
    with pytest.raises(PromotedOverrideError, match="raw source footprint"):
        resolve_promoted_marketplace_override(root=cfg_root, env={})




