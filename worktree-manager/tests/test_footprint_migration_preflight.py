"""Focused tests for read-only footprint migration preflight checks."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from _footprint_migration_fixtures import isolate_home, legacy_profile, run, write
from test_footprint_migration_receivers import FakeFootprints, World, dispatch_profile
from worktree_manager import footprint_migration as migration
from worktree_manager import footprint_migration_preflight as preflight
from worktree_manager import footprint_migration_state as states


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return isolate_home(tmp_path, monkeypatch)


def _repo_tools_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "tools"


def test_governed_feed_refusals_uses_producer_env_and_cwd_without_printing_url(
    tmp_path: Path,
) -> None:
    tools_dir = _repo_tools_dir()
    tool = tools_dir / "prepare_runtime_source.py"
    assert (tools_dir / "governed_feed_trust.py").is_file()

    # 1. Empty isolated environment and empty cwd -> refuses without printing any index URL.
    empty_cwd = tmp_path / "empty-cwd"
    empty_cwd.mkdir()
    isolated_env = {
        "HOME": str(tmp_path / "empty-home"),
        "USERPROFILE": str(tmp_path / "empty-home"),
        "APPDATA": str(tmp_path / "empty-appdata"),
        "PROGRAMDATA": str(tmp_path / "empty-programdata"),
        "XDG_CONFIG_HOME": str(tmp_path / "empty-xdg"),
        "XDG_CONFIG_DIRS": str(tmp_path / "empty-xdg-sys"),
    }
    refused = preflight.governed_feed_refusals(tool, environment=isolated_env, cwd=empty_cwd)
    assert len(refused) == 1
    assert refused[0]["reason"] == "stage-governed-feed-unconfigured"
    assert "https://" not in str(refused[0])

    # 2. Non-public HTTPS UV_DEFAULT_INDEX passes cleanly.
    env_with_feed = {**isolated_env, "UV_DEFAULT_INDEX": "https://feed.corp.invalid/pypi/simple/"}
    assert preflight.governed_feed_refusals(tool, environment=env_with_feed, cwd=empty_cwd) == []

    # 3. Project-level uv.toml in producer cwd is honored while unrelated directory is not.
    proj_cwd = tmp_path / "proj-cwd"
    write(
        proj_cwd / "uv.toml",
        '[[index]]\nurl = "https://feed.corp.invalid/pypi/simple/"\ndefault = true\n',
    )
    assert preflight.governed_feed_refusals(tool, environment=isolated_env, cwd=proj_cwd) == []
    assert len(preflight.governed_feed_refusals(tool, environment=isolated_env, cwd=empty_cwd)) == 1

    # 4. Public PyPI UV_DEFAULT_INDEX still refuses fail-closed.
    env_public = {**isolated_env, "UV_DEFAULT_INDEX": "https://pypi.org/simple/"}
    refused_public = preflight.governed_feed_refusals(tool, environment=env_public, cwd=empty_cwd)
    assert len(refused_public) == 1
    assert refused_public[0]["reason"] == "stage-governed-feed-unconfigured"


def test_uv_python_refusals_accepts_local_exact_or_downloadable_and_refuses_missing_catalog(
    tmp_path: Path,
) -> None:
    tool = tmp_path / "tools" / "prepare_runtime_source.py"
    pin = "cpython@3.12.16"

    # 1. Missing uv on PATH refuses immediately.
    missing_uv = preflight.uv_python_refusals(
        tool, pinned_python=pin, which=lambda _name: None,
    )
    assert len(missing_uv) == 1 and missing_uv[0]["reason"] == "stage-uv-unavailable"

    # 2. Locally installed exact interpreter passes even if download catalog would be empty.
    seen_calls: list[list[str]] = []

    def local_present(
        argv: Sequence[str], _env: Mapping[str, str], _cwd: Path | None, _timeout: float,
    ) -> tuple[int, str]:
        seen_calls.append(list(argv))
        if "find" in argv:
            return 0, "/home/user/.local/share/uv/python/cpython-3.12.16/bin/python"
        raise AssertionError("list should not run when local exact interpreter is installed")

    assert preflight.uv_python_refusals(
        tool, pinned_python=pin, which=lambda _name: "/usr/bin/uv", runner=local_present,
    ) == []
    assert len(seen_calls) == 1 and "--no-python-downloads" in seen_calls[0]

    # 3. Not installed locally, but present in uv's download catalog -> passes without downloading.
    def downloadable(
        argv: Sequence[str], _env: Mapping[str, str], _cwd: Path | None, _timeout: float,
    ) -> tuple[int, str]:
        if "find" in argv:
            return 1, "error: No interpreter found"
        return 0, "cpython-3.12.16-linux-x86_64-gnu    <download available>\n"

    assert preflight.uv_python_refusals(
        tool, pinned_python=pin, which=lambda _name: "/usr/bin/uv", runner=downloadable,
    ) == []

    # 4. Neither installed nor in uv's download catalog (stale uv) -> actionable refusal.
    def stale_uv(
        argv: Sequence[str], _env: Mapping[str, str], _cwd: Path | None, _timeout: float,
    ) -> tuple[int, str]:
        if "find" in argv:
            return 1, "error: No interpreter found"
        return 0, ""

    refused = preflight.uv_python_refusals(
        tool, pinned_python=pin, which=lambda _name: "/usr/bin/uv", runner=stale_uv,
    )
    assert len(refused) == 1
    assert refused[0]["reason"] == "stage-uv-python-unavailable"
    assert refused[0]["python"] == pin
    assert "uv self update" in refused[0]["advice"]


def test_disk_space_refusals_groups_shared_volumes_and_checks_separate_temp_volume(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy_profile(home)
    state = states.build_map(home)
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    # 1. Shared volume: dest (1 GiB floor) + temp (512 MiB floor) = ~1.5 GiB required.
    # 1.2 GiB free passes if unchecked as one volume, but MUST refuse when grouped!
    monkeypatch.setattr(preflight, "_volume_key", lambda _p: "shared-vol")
    refused_shared = preflight.disk_space_refusals(
        home, state, forward=True, staging_required=True,
        disk_usage=lambda _p: SimpleNamespace(free=1200 << 20),
        temp_dir=scratch,
    )
    assert len(refused_shared) == 1
    assert refused_shared[0]["reason"] == "insufficient-disk-space"
    assert refused_shared[0]["requiredBytes"] >= (1536 << 20)

    # Plenty of space on shared volume passes.
    assert preflight.disk_space_refusals(
        home, state, forward=True, staging_required=True,
        disk_usage=lambda _p: SimpleNamespace(free=10 << 30),
        temp_dir=scratch,
    ) == []

    # 2. Separate volumes: destination has 10 GiB free, temp volume only has 100 MiB free -> refuses temp.
    monkeypatch.setattr(
        preflight, "_volume_key",
        lambda p: "temp-vol" if str(p).startswith(str(scratch)) else "dest-vol",
    )
    refused_temp = preflight.disk_space_refusals(
        home, state, forward=True, staging_required=True,
        disk_usage=lambda p: SimpleNamespace(
            free=(100 << 20) if str(p).startswith(str(scratch)) else (10 << 30),
        ),
        temp_dir=scratch,
    )
    assert len(refused_temp) == 1
    assert refused_temp[0]["reason"] == "insufficient-disk-space"
    assert str(scratch) in refused_temp[0]["path"]


def test_guest_identity_refusals_and_plan_integration(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worktree_manager import _installation_context as facade

    # 1. Outside WSL -> no refusal.
    monkeypatch.setattr(facade, "_resolve_wsl_distribution", lambda *_a, **_k: None)
    assert preflight.guest_identity_refusals(home) == []

    # 2. Direct WSL entry or valid guest-environment.json -> no refusal.
    monkeypatch.setattr(facade, "_resolve_wsl_distribution", lambda *_a, **_k: "Ubuntu")
    assert preflight.guest_identity_refusals(home) == []

    # 3. Unregistered WSL guest surfaces guest-identity-unregistered in migration.plan() read-only.
    def _unregistered(*_a: Any, **_k: Any) -> str:
        raise RuntimeError(
            "guest-identity-unregistered: this WSL entry has no distribution identity."
        )

    monkeypatch.setattr(facade, "_resolve_wsl_distribution", _unregistered)
    refusals = preflight.guest_identity_refusals(home)
    assert len(refusals) == 1 and refusals[0]["reason"] == "guest-identity-unregistered"

    dispatch_profile(home)
    world = World(home)
    steps = world.steps(FakeFootprints(home, {"worktree-manager": ("0.17.14", ("worktree-manager",))}))
    plan_result = run(migration.plan, home, steps, enumerator=world.enumerate)
    assert plan_result["ready"] is False
    assert any(item["reason"] == "guest-identity-unregistered" for item in plan_result["refusals"])
    assert not (home / ".copilot-extensions" / "guest-environment.json").exists()
