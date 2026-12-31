"""Cross-platform dual-layout setup, repair, upgrade, rollback, and hardening tests.

Exercises ``worktree-manager/scripts/update_entry.py``,
``worktree-manager/scripts/runtime_install_selection.py``,
``worktree_manager.core_install``, ``worktree_manager.update_bootstrap``,
and ``worktree_manager.dual_layout`` on both Windows (``win32``) and Linux
(``linux``) layouts inside isolated ``tmp_path`` fixtures with zero sibling
repo checkouts.
"""
from __future__ import annotations

import os
import runpy
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

import pytest

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

from worktree_manager import (
    _dual_layout_fs,
    _dual_layout_runtime,
    _dual_layout_slots,
    core_install,
    dual_layout,
    runtime_launchers,
    update_bootstrap,
)

_SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
_UPDATE_ENTRY = _SCRIPTS_DIR / "update_entry.py"


def _make_package(
    root: Path,
    relpath: str,
    *,
    name: str,
    version: str,
    marker: str,
    broken_import: bool = False,
) -> Path:
    pkg_dir = root / relpath
    mod = name.replace("-", "_")
    (pkg_dir / "src" / mod).mkdir(parents=True, exist_ok=True)
    init_body = (
        "raise ImportError('simulated broken package')\n"
        if broken_import
        else (
            f'__version__ = "{version}"\n'
            f'LAYOUT_MARKER = "{marker}"\n'
            f'def main() -> int:\n    print("{marker}:{version}")\n    return 0\n'
        )
    )
    (pkg_dir / "src" / mod / "__init__.py").write_text(init_body, encoding="utf-8")
    (pkg_dir / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\nversion = "{version}"\n'
        f'[project.scripts]\n{name} = "{mod}:main"\n',
        encoding="utf-8",
    )
    return pkg_dir


def _load_update_entry() -> dict[str, object]:
    return runpy.run_path(str(_UPDATE_ENTRY))


# ── Finding 1: Production wiring across core_install, update_bootstrap, runtime_install ──


@pytest.mark.parametrize("platform_name,ext", [("win32", "ps1"), ("linux", "sh")])
def test_production_update_bootstrap_policy_sdk_resolves_independently_of_thin_app_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform_name: str, ext: str,
) -> None:
    """Selecting apps/worktrees/bin/setup.{ps1,sh} MUST still locate scripts/command_binding.py
    under plugins/agent-worktrees/ when apps/worktrees only hosts the thin setup wrapper."""
    source = tmp_path / "checkout"
    # Thin apps/worktrees setup entrypoint (no scripts/command_binding.py under apps/worktrees!).
    thin_setup = source / "apps" / "worktrees" / "bin" / f"setup.{ext}"
    thin_setup.parent.mkdir(parents=True)
    thin_setup.write_text("# thin app setup wrapper\n", encoding="utf-8")

    # Publication SDK lives under legacy plugins/agent-worktrees/scripts/command_binding.py.
    sdk_dir = source / "plugins" / "agent-worktrees"
    binding = sdk_dir / "scripts" / "command_binding.py"
    binding.parent.mkdir(parents=True)
    binding.write_text(
        "SENTINEL_SDK = 'legacy-plugin-sdk'\n"
        "def _load_primitive(engine):\n"
        "    return type('Prim', (), {'engine': engine})()\n",
        encoding="utf-8",
    )

    # Copy real update_entry.py into the checkout fixture.
    ue_dest = source / "worktree-manager" / "scripts" / "update_entry.py"
    ue_dest.parent.mkdir(parents=True)
    ue_dest.write_bytes(_UPDATE_ENTRY.read_bytes())

    def fake_install_script(
        repo_root: Path | None = None, *, platform_name: str | None = platform_name,
    ) -> Path | None:
        plat: Literal["win32", "linux"] = "win32" if platform_name == "win32" else "linux"
        return dual_layout.resolve_install_entrypoint(
            repo_root or source, "agent-worktrees", platform_name=plat,
        )

    monkeypatch.setattr(core_install, "install_script", fake_install_script)

    fresh_script, sdk, _helper, api, primitive = update_bootstrap._policy_sdk(source)
    assert fresh_script == thin_setup
    assert sdk == sdk_dir
    assert api["SENTINEL_SDK"] == "legacy-plugin-sdk"
    assert primitive.engine == sdk_dir

    # Public core_install.install_command respects dual layout on both Windows and Linux.
    cmd = core_install.install_command(source, platform_name=platform_name)
    assert cmd is not None and str(thin_setup) in cmd
    assert cmd[0] == ("pwsh" if platform_name == "win32" else "bash")


@pytest.mark.parametrize("platform_name,ext", [("win32", "ps1"), ("linux", "sh")])
def test_production_update_bootstrap_invoke_and_runtime_install_resolve_dual_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform_name: str, ext: str,
) -> None:
    checkout = tmp_path / "checkout"
    payload = checkout / "worktree-manager"
    payload.mkdir(parents=True)
    app_pkg = _make_package(checkout, "apps/worktrees", name="agent-worktrees", version="1.0.0", marker="app")
    app_setup = app_pkg / "bin" / f"setup.{ext}"
    app_setup.parent.mkdir(parents=True)
    app_setup.write_text("# app setup\n", encoding="utf-8")

    # runtime_install_selection.resolve_repair_engine_source (called by runtime_install.py)
    # resolves apps/worktrees when present.
    monkeypatch.syspath_prepend(str(_SCRIPTS_DIR))
    import runtime_install_selection

    src, entry = runtime_install_selection.resolve_repair_engine_source(payload)
    assert src is not None and getattr(src, "layout") == "app"
    if (platform_name == "win32") == (os.name == "nt"):
        assert entry == app_setup

    # update_bootstrap._invoke picks apps/worktrees/bin/setup.{ps1,sh} for the target platform.
    installation = update_bootstrap._Installation(
        root=tmp_path / "runtime",
        payload=app_pkg,
        identity={},
        sdk=tmp_path / "sdk",
    )
    observed: list[list[str]] = []

    def fake_wait(cmd: list[str], _env: dict[str, str], _cwd: Path) -> int:
        observed.append(cmd)
        return 0

    monkeypatch.setattr(update_bootstrap, "os", SimpleNamespace(
        name="nt" if platform_name == "win32" else "posix", pathsep=os.pathsep,
    ))
    monkeypatch.setattr(shutil, "which", lambda name: name)
    monkeypatch.setattr(update_bootstrap, "_wait", fake_wait)
    assert update_bootstrap._invoke(installation, "update", {"PATH": ""}) == 0
    assert str(app_setup) in observed[0]


# ── Finding 7 & dual-layout update_entry admission ───────────────────────


@pytest.mark.parametrize("layout", ["apps", "plugins", "standalone"])
def test_update_entry_validates_manager_ownership_across_layouts_without_sibling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: str,
) -> None:
    home = tmp_path / "home"
    commands = home / ".local" / "bin"
    commands.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", raising=False)
    monkeypatch.setenv(
        "AGENT_WORKTREES_CONTROL_PLANE_PROVIDERS_DIR",
        str(home / ".agent-worktrees" / "control-plane-providers.d"),
    )

    isolated = tmp_path / "isolated-workspace"
    payload = isolated / "worktree-manager"
    payload.mkdir(parents=True)

    sentinel = tmp_path / f"executed-{layout}.sentinel"
    if layout in {"apps", "plugins"}:
        rel = (
            "apps/worktrees/src/agent_worktrees/manager_launcher_ownership.py"
            if layout == "apps"
            else "plugins/agent-worktrees/src/agent_worktrees/manager_launcher_ownership.py"
        )
        dest = isolated / rel
        dest.parent.mkdir(parents=True)
        dest.write_text(
            f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('RAN')\n"
            "def owns_launcher(name, body): return True\n",
            encoding="utf-8",
        )

    canonical_stub = runtime_launchers._sh_binstub().encode("utf-8")
    stub_path = commands / "worktree-manager"
    stub_path.write_bytes(canonical_stub)

    api = _load_update_entry()
    validate = api["validate_manager_ownership"]
    assert callable(validate)

    root = home / ".worktree-manager"
    admitted = validate(root, payload)
    assert isinstance(admitted, dict)
    assert admitted[stub_path] == canonical_stub
    assert not sentinel.exists()

    stub_path.write_bytes(canonical_stub + b"\necho foreign\n")
    with pytest.raises(RuntimeError, match="Foreign Manager command preserved"):
        validate(root, payload)
    assert not sentinel.exists()


@pytest.mark.parametrize("platform_name,ext", [("win32", "ps1"), ("linux", "sh")])
def test_update_entry_dual_layout_prefers_apps_and_falls_back_to_plugins(
    tmp_path: Path, platform_name: str, ext: str,
) -> None:
    api = _load_update_entry()
    resolve_source = api["resolve_domain_source"]
    resolve_entry = api["resolve_install_entrypoint"]
    assert callable(resolve_source) and callable(resolve_entry)

    root = tmp_path / "source-tree"
    legacy = _make_package(root, "plugins/agent-dispatch", name="agent-dispatch", version="1.0.0", marker="plugin")
    (legacy / "scripts").mkdir(parents=True)
    legacy_installer = legacy / "scripts" / f"install.{ext}"
    legacy_installer.write_text("# legacy installer\n", encoding="utf-8")

    found_legacy = resolve_source(root, "agent-dispatch", platform_name=platform_name)
    assert found_legacy is not None
    assert found_legacy.domain == "dispatch"
    assert found_legacy.layout == "plugin"
    assert found_legacy.path == legacy
    assert found_legacy.install_script == legacy_installer
    assert resolve_entry(root, "dispatch", platform_name=platform_name) == legacy_installer

    new_app = _make_package(root, "apps/dispatch", name="agent-dispatch", version="2.0.0", marker="app")
    (new_app / "bin").mkdir(parents=True)
    app_setup = new_app / "bin" / f"setup.{ext}"
    app_setup.write_text("# app setup\n", encoding="utf-8")

    found_app = resolve_source(root, "agent-dispatch", platform_name=platform_name)
    assert found_app is not None
    assert found_app.layout == "app"
    assert found_app.path == new_app
    assert found_app.install_script == app_setup
    assert resolve_entry(root, "agent-dispatch", platform_name=platform_name) == app_setup

    found_explicit_legacy = resolve_source(
        root, "dispatch", prefer_layout="plugin", platform_name=platform_name,
    )
    assert found_explicit_legacy is not None
    assert found_explicit_legacy.layout == "plugin"
    assert found_explicit_legacy.path == legacy

    pr_svc = _make_package(root, "services/pr", name="agent-pull-requests-service", version="1.0.0", marker="svc")
    (pr_svc / f"bootstrap.{ext}").write_text("# pr bootstrap\n", encoding="utf-8")
    found_pr = resolve_source(root, "pull-requests", include_services=True, platform_name=platform_name)
    assert found_pr is not None
    assert found_pr.layout == "service"
    assert found_pr.path == pr_svc
    assert resolve_entry(root, "pull-requests", platform_name=platform_name) == pr_svc / f"bootstrap.{ext}"


# ── Findings 2, 3, 4, 5, 6: Built runtime, atomic publication, locking, slot keying, reparse ──


@pytest.mark.parametrize("platform_name", ["win32", "linux"])
def test_dual_layout_built_runtime_mandatory_probe_upgrade_rollback_and_prune(
    tmp_path: Path, platform_name: Literal["win32", "linux"],
) -> None:
    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    user_state_file = runtime_root / "state" / "queue.sqlite"
    user_state_file.parent.mkdir(parents=True)
    user_state_file.write_bytes(b"durable-user-state-v1")

    # 1. Clean install from legacy plugins/agent-dispatch builds a real .venv + entrypoint (NO uv run!).
    legacy_tree = tmp_path / "release-v1"
    _make_package(legacy_tree, "plugins/agent-dispatch", name="agent-dispatch", version="1.0.0", marker="legacy-plugin")

    res_v1 = dual_layout.replace_domain_runtime(
        legacy_tree, "agent-dispatch", runtime_root, bin_dir, platform_name=platform_name,
    )
    assert res_v1.layout == "plugin"
    assert res_v1.version == "1.0.0"
    assert res_v1.slot_id.startswith("1.0.0-plugin-")
    assert res_v1.previous_slot is None
    assert dual_layout.read_selection(runtime_root).current_slot == res_v1.slot_id

    expected_stubs = (
        {"agent-dispatch.cmd", "agent-dispatch.ps1", "agent-dispatch"}
        if platform_name == "win32"
        else {"agent-dispatch"}
    )
    assert {p.name for p in res_v1.binstubs} == expected_stubs
    for stub in res_v1.binstubs:
        text = stub.read_text(encoding="utf-8")
        assert "uv run" not in text, f"Shim must not defer to uv run: {stub}"
        assert dual_layout.SELECTION_MARKER in text

    # On host platform, executing the emitted shim runs the real built runtime directly!
    if (platform_name == "win32") == (os.name == "nt"):
        if os.name == "nt":
            proc = subprocess.run(
                [os.environ.get("ComSpec", "cmd.exe"), "/d", "/c", str(bin_dir / "agent-dispatch.cmd")],
                capture_output=True, text=True, check=True,
            )
        else:
            proc = subprocess.run([str(bin_dir / "agent-dispatch")], capture_output=True, text=True, check=True)
        assert "legacy-plugin:1.0.0" in proc.stdout

    # 2. Mandatory readiness probe fails EVEN when readiness_check=None on a broken package!
    broken_tree = tmp_path / "release-broken"
    _make_package(
        broken_tree, "apps/dispatch", name="agent-dispatch", version="2.0.0.dev0",
        marker="broken", broken_import=True,
    )
    with pytest.raises(RuntimeError, match="Readiness import probe failed"):
        dual_layout.replace_domain_runtime(
            broken_tree, "agent-dispatch", runtime_root, bin_dir, platform_name=platform_name,
        )
    assert dual_layout.read_selection(runtime_root).current_slot == res_v1.slot_id
    assert not list((runtime_root / "versions").glob("2.0.0.dev0*"))

    # 3. Existing binstub repair restores damaged attributable shims without touching slot or user state.
    damaged = bin_dir / ("agent-dispatch.cmd" if platform_name == "win32" else "agent-dispatch")
    orig_stub = damaged.read_text(encoding="utf-8")
    if platform_name == "win32":
        damaged.write_text(
            orig_stub.replace('set "LAUNCHER_PY=', 'set "LAUNCHER_PY=C:\\broken\\stale-'),
            encoding="utf-8",
        )
    else:
        damaged.write_text(
            orig_stub.replace("\npy=", "\npy=/broken/stale-"),
            encoding="utf-8",
        )
    assert "broken" in damaged.read_text(encoding="utf-8")
    repaired = dual_layout.repair_domain_binstubs(
        "agent-dispatch", runtime_root, bin_dir, platform_name=platform_name,
    )
    assert {p.name for p in repaired} == expected_stubs
    assert "broken" not in damaged.read_text(encoding="utf-8")
    assert dual_layout.SELECTION_MARKER in damaged.read_text(encoding="utf-8")
    assert user_state_file.read_bytes() == b"durable-user-state-v1"

    # 4. Upgrade legacy plugin -> new apps/dispatch with best-effort predecessor retirement failure.
    app_tree = tmp_path / "release-v2"
    _make_package(app_tree, "apps/dispatch", name="agent-dispatch", version="2.0.0", marker="new-app")

    def failing_retire(prev: str) -> None:
        raise OSError(f"predecessor {prev} still busy")

    res_v2 = dual_layout.replace_domain_runtime(
        app_tree, "agent-dispatch", runtime_root, bin_dir,
        platform_name=platform_name, retire_predecessor=failing_retire,
    )
    assert res_v2.layout == "app"
    assert res_v2.version == "2.0.0"
    assert res_v2.previous_slot == res_v1.slot_id
    assert res_v2.predecessor_retired is False
    assert res_v2.predecessor_warning is not None and res_v1.slot_id in res_v2.predecessor_warning
    sel = dual_layout.read_selection(runtime_root)
    assert sel.current_slot == res_v2.slot_id
    assert sel.rollback_slot == res_v1.slot_id

    # 5. Rollback from apps/dispatch (2.0.0) -> legacy plugins/agent-dispatch (1.0.0).
    rolled = dual_layout.rollback_domain_runtime(
        "agent-dispatch", runtime_root, bin_dir, platform_name=platform_name,
    )
    assert rolled.restored_slot == res_v1.slot_id
    assert rolled.restored_version == "1.0.0"
    assert rolled.restored_layout == "plugin"
    assert rolled.previous_slot == res_v2.slot_id
    sel_after = dual_layout.read_selection(runtime_root)
    assert sel_after.current_slot == res_v1.slot_id
    assert sel_after.rollback_slot == res_v2.slot_id
    assert user_state_file.read_bytes() == b"durable-user-state-v1"


def test_same_version_migration_creates_distinct_slots_and_rolls_back_cleanly(tmp_path: Path) -> None:
    """Finding 5 regression: plugins/agent-foo v1.0.0 -> apps/foo v1.0.0 MUST create
    distinct identity-keyed slots, install new bytes, and roll back cleanly."""
    runtime_root = tmp_path / "runtime" / ".agent-foo"
    bin_dir = tmp_path / "bin"

    legacy_tree = tmp_path / "legacy-v1"
    _make_package(legacy_tree, "plugins/agent-foo", name="agent-foo", version="1.0.0", marker="legacy-v1-bytes")
    res_legacy = dual_layout.replace_domain_runtime(legacy_tree, "agent-foo", runtime_root, bin_dir)

    app_tree = tmp_path / "app-v1"
    _make_package(app_tree, "apps/foo", name="agent-foo", version="1.0.0", marker="new-app-v1-bytes")
    res_app = dual_layout.replace_domain_runtime(app_tree, "agent-foo", runtime_root, bin_dir)

    # Distinct slot IDs even though version == "1.0.0" for both!
    assert res_legacy.version == res_app.version == "1.0.0"
    assert res_legacy.slot_id != res_app.slot_id
    assert res_legacy.slot_id.startswith("1.0.0-plugin-")
    assert res_app.slot_id.startswith("1.0.0-app-")
    assert "new-app-v1-bytes" in (res_app.slot / "src/agent_foo/__init__.py").read_text(encoding="utf-8")
    assert "legacy-v1-bytes" in (res_legacy.slot / "src/agent_foo/__init__.py").read_text(encoding="utf-8")

    sel = dual_layout.read_selection(runtime_root)
    assert sel.current_slot == res_app.slot_id
    assert sel.rollback_slot == res_legacy.slot_id

    # Rollback cleanly restores the exact legacy plugins/agent-foo v1.0.0 slot.
    rolled = dual_layout.rollback_domain_runtime("agent-foo", runtime_root, bin_dir)
    assert rolled.restored_slot == res_legacy.slot_id
    assert rolled.restored_layout == "plugin"
    assert rolled.restored_version == "1.0.0"
    assert dual_layout.read_selection(runtime_root).current_slot == res_legacy.slot_id


@pytest.mark.parametrize("failure_step", ["staging", "probe", "shim", "selection"])
def test_atomic_publication_failure_injection_leaves_incumbent_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_step: str,
) -> None:
    """Finding 3 regression: failures at staging, probe, shim write, OR selection commit
    MUST leave the active runtime and selection completely unchanged."""
    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"

    v1_tree = tmp_path / "v1"
    _make_package(v1_tree, "plugins/agent-dispatch", name="agent-dispatch", version="1.0.0", marker="v1")
    res_v1 = dual_layout.replace_domain_runtime(v1_tree, "agent-dispatch", runtime_root, bin_dir)
    before_sel = dual_layout.read_selection(runtime_root)
    before_sel_bytes = (runtime_root / dual_layout.SELECTION_MARKER).read_bytes()

    v2_tree = tmp_path / "v2"
    _make_package(v2_tree, "apps/dispatch", name="agent-dispatch", version="2.0.0", marker="v2")

    builder: Any = None
    probe: Any = None
    if failure_step == "staging":
        def failing_builder(*_args: Any) -> dual_layout.BuiltRuntime:
            raise OSError("simulated staging build failure")
        builder = failing_builder
    elif failure_step == "probe":
        def failing_probe(_slot: Path) -> None:
            raise RuntimeError("simulated readiness probe failure")
        probe = failing_probe
    elif failure_step == "shim":
        def failing_shims(*_args: Any, **_kwargs: Any) -> tuple[Path, ...]:
            raise PermissionError("simulated Windows sharing violation writing shim")
        monkeypatch.setattr(dual_layout, "_write_binstubs", failing_shims)
    elif failure_step == "selection":
        real_replace = os.replace

        def failing_replace(src: Any, dst: Any) -> None:
            if Path(dst).name == dual_layout.SELECTION_MARKER:
                raise OSError("simulated selection commit replace failure")
            real_replace(src, dst)

        monkeypatch.setattr(os, "replace", failing_replace)

    with pytest.raises((OSError, RuntimeError, PermissionError)):
        dual_layout.replace_domain_runtime(
            v2_tree, "agent-dispatch", runtime_root, bin_dir,
            runtime_builder=builder, readiness_check=probe,
        )

    assert dual_layout.read_selection(runtime_root) == before_sel
    assert (runtime_root / dual_layout.SELECTION_MARKER).read_bytes() == before_sel_bytes
    assert dual_layout.read_selection(runtime_root).current_slot == res_v1.slot_id


def test_coordinated_lock_active_staging_keeper_lease_and_interleaved_prune(tmp_path: Path) -> None:
    """Finding 4 regression: prune protects active staging dir, current slot, rollback slot,
    and live OS-leased slot, while reclaiming abandoned staging dirs and unleased slots."""
    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"

    v1 = tmp_path / "v1"
    v2 = tmp_path / "v2"
    v3 = tmp_path / "v3"
    _make_package(v1, "plugins/agent-dispatch", name="agent-dispatch", version="1.0.0", marker="v1")
    _make_package(v2, "apps/dispatch", name="agent-dispatch", version="2.0.0", marker="v2")
    _make_package(v3, "apps/dispatch", name="agent-dispatch", version="3.0.0", marker="v3")

    r1 = dual_layout.replace_domain_runtime(v1, "agent-dispatch", runtime_root, bin_dir)
    r2 = dual_layout.replace_domain_runtime(v2, "agent-dispatch", runtime_root, bin_dir)
    r3 = dual_layout.replace_domain_runtime(v3, "agent-dispatch", runtime_root, bin_dir)

    # Create an abandoned unlocked staging dir AND an active locked staging dir.
    staging_root = runtime_root / dual_layout.STAGING_DIR
    abandoned_stage = staging_root / "stage-abandoned-old"
    abandoned_stage.mkdir(parents=True)
    (abandoned_stage / "junk.txt").write_text("stale", encoding="utf-8")

    # Interleave a concurrent prune WHILE v4 is actively staging AND r1 holds a live keeper lease!
    v4 = tmp_path / "v4"
    _make_package(v4, "apps/dispatch", name="agent-dispatch", version="4.0.0", marker="v4")
    prune_observed: list[dual_layout.CleanupResult] = []
    stage_entered = threading.Event()
    prune_done = threading.Event()

    def probe_holding_stage(staged_dir: Path) -> None:
        stage_entered.set()
        assert prune_done.wait(timeout=15), "interleaved prune did not complete"
        # Active staging dir MUST still exist intact after prune!
        assert staged_dir.is_dir()

    def run_upgrade() -> None:
        dual_layout.replace_domain_runtime(
            v4, "agent-dispatch", runtime_root, bin_dir, readiness_check=probe_holding_stage,
        )

    with dual_layout.acquire_slot_lease(runtime_root, r1.slot_id):
        worker = threading.Thread(target=run_upgrade)
        worker.start()
        assert stage_entered.wait(timeout=30)
        # While v4 is staging: current=r3, rollback=r2, leased=r1, active_stage=v4, abandoned=abandoned_stage.
        cleaned = dual_layout.prune_retired_slots(runtime_root)
        prune_observed.append(cleaned)
        prune_done.set()
        worker.join(timeout=30)
        assert not worker.is_alive()

    assert len(prune_observed) == 1
    assert "stage-abandoned-old" in prune_observed[0].removed
    assert r1.slot_id in prune_observed[0].retained
    assert r2.slot_id in prune_observed[0].retained
    assert r3.slot_id in prune_observed[0].retained
    assert any(name.startswith("stage-4.0.0-") for name in prune_observed[0].retained)

    # After r1's keeper lease is released and v4 is active (rollback=r3), pruning reclaims r1 and r2!
    cleaned_after = dual_layout.prune_retired_slots(runtime_root)
    assert r1.slot_id in cleaned_after.removed
    assert r2.slot_id in cleaned_after.removed
    assert r3.slot_id in cleaned_after.retained


def test_reparse_point_and_symlink_checks_fail_closed_across_copy_and_prune(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 6 regression: symlinks / Windows reparse points fail closed across
    staging tree copy AND prune roots."""
    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    src_tree = tmp_path / "src-reparse"
    pkg = _make_package(src_tree, "apps/dispatch", name="agent-dispatch", version="1.0.0", marker="ok")
    poison = pkg / "src" / "agent_dispatch" / "poison.py"
    poison.write_text("X = 1\n", encoding="utf-8")

    real_lstat = Path.lstat

    class _FakeReparseStat:
        def __init__(self, wrapped: Any) -> None:
            self.st_mode = wrapped.st_mode
            self.st_file_attributes = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT

    # 1. Reparse point inside copied package tree MUST fail closed before copy.
    def lstat_reparse_poison(self: Path) -> Any:
        st = real_lstat(self)
        if self.absolute() == poison.absolute():
            return _FakeReparseStat(st)
        return st

    monkeypatch.setattr(Path, "lstat", lstat_reparse_poison)
    with pytest.raises(ValueError, match="reparse point"):
        dual_layout.replace_domain_runtime(src_tree, "agent-dispatch", runtime_root, bin_dir)
    monkeypatch.undo()

    # 2. Install cleanly, then mark versions/ as a reparse point -> prune MUST fail closed!
    res = dual_layout.replace_domain_runtime(src_tree, "agent-dispatch", runtime_root, bin_dir)
    assert dual_layout.slot_is_complete(runtime_root, res.slot_id)
    versions_dir = runtime_root / "versions"

    def lstat_reparse_versions(self: Path) -> Any:
        st = real_lstat(self)
        if self.absolute() == versions_dir.absolute():
            return _FakeReparseStat(st)
        return st

    monkeypatch.setattr(Path, "lstat", lstat_reparse_versions)
    with pytest.raises(ValueError, match="reparse point"):
        dual_layout.prune_retired_slots(runtime_root)
    monkeypatch.undo()

    # Verify _dual_layout_fs helper directly detects reparse attribute.
    assert _dual_layout_fs.is_link_or_reparse_point(versions_dir) is False


@pytest.mark.parametrize("platform_name", ["win32", "linux"])
def test_dual_layout_installs_standalone_package_with_zero_sibling_checkout(
    tmp_path: Path, platform_name: Literal["win32", "linux"],
) -> None:
    standalone_pkg = _make_package(
        tmp_path, "prepared-pull-requests", name="agent-pull-requests", version="4.0.0", marker="standalone",
    )
    runtime_root = tmp_path / "runtime" / ".agent-pull-requests"
    bin_dir = tmp_path / "bin"

    result = dual_layout.replace_domain_runtime(
        standalone_pkg, "pull-requests", runtime_root, bin_dir, platform_name=platform_name,
    )
    assert result.layout == "standalone"
    assert result.version == "4.0.0"
    assert result.domain == "pull-requests"
    assert result.slot_id.startswith("4.0.0-standalone-")
    assert dual_layout.slot_is_complete(runtime_root, result.slot_id) is True
    receipt = dual_layout.read_slot_receipt(result.slot)
    assert receipt is not None
    assert receipt["package_name"] == "agent-pull-requests"
    assert receipt["source_digest"] == result.source_digest


def _run_host_binstub(bin_dir: Path, command: str, *args: str) -> subprocess.CompletedProcess[str]:
    if os.name == "nt":
        cmd = [os.environ.get("ComSpec", "cmd.exe"), "/d", "/c", str(bin_dir / f"{command}.cmd"), *args]
    else:
        cmd = [str(bin_dir / command), *args]
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def test_stable_launcher_locks_selection_and_lease_racing_prune(tmp_path: Path) -> None:
    """Finding #2 regression: stable launcher acquires .runtime-ops.lock around selection +
    lease creation and retains its keeper lease so concurrent pruning cannot delete the slot."""
    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    gate_dir = tmp_path / "gate"
    gate_dir.mkdir()
    ready_file = gate_dir / "ready"
    release_file = gate_dir / "release"

    v1 = tmp_path / "v1"
    pkg = _make_package(v1, "apps/dispatch", name="agent-dispatch", version="1.0.0", marker="v1")
    (pkg / "src" / "agent_dispatch" / "__init__.py").write_text(
        "import sys, time\nfrom pathlib import Path\n"
        f"READY = Path({str(ready_file)!r})\nRELEASE = Path({str(release_file)!r})\n"
        "def main() -> int:\n"
        "    READY.write_text('up', encoding='utf-8')\n"
        "    deadline = time.monotonic() + 120.0\n"
        "    while not RELEASE.exists() and time.monotonic() < deadline:\n"
        "        time.sleep(0.05)\n"
        "    assert Path(__file__).is_file(), 'slot deleted while running'\n"
        "    print('survived:1.0.0')\n"
        "    return 0\n",
        encoding="utf-8",
    )
    r1 = dual_layout.replace_domain_runtime(v1, "agent-dispatch", runtime_root, bin_dir)

    cmd = (
        [os.environ.get("ComSpec", "cmd.exe"), "/d", "/c", str(bin_dir / "agent-dispatch.cmd")]
        if os.name == "nt"
        else [str(bin_dir / "agent-dispatch")]
    )
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = os.times().elapsed + 30.0
        while not ready_file.exists() and proc.poll() is None and os.times().elapsed < deadline:
            import time as _t
            _t.sleep(0.05)
        assert ready_file.exists(), f"launcher did not start: rc={proc.poll()} err={proc.stderr.read() if proc.stderr else ''}"

        # Advance active & rollback away from r1, then race prune_retired_slots while r1 runs!
        v2 = tmp_path / "v2"
        v3 = tmp_path / "v3"
        _make_package(v2, "apps/dispatch", name="agent-dispatch", version="2.0.0", marker="v2")
        _make_package(v3, "apps/dispatch", name="agent-dispatch", version="3.0.0", marker="v3")
        dual_layout.replace_domain_runtime(v2, "agent-dispatch", runtime_root, bin_dir)
        dual_layout.replace_domain_runtime(v3, "agent-dispatch", runtime_root, bin_dir)

        for _ in range(5):
            cleaned = dual_layout.prune_retired_slots(runtime_root)
            assert r1.slot_id in cleaned.retained
            assert r1.slot.is_dir()

        release_file.write_text("go", encoding="utf-8")
        out, err = proc.communicate(timeout=30)
        assert proc.returncode == 0, err
        assert "survived:1.0.0" in out
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)

    cleaned_after = dual_layout.prune_retired_slots(runtime_root)
    assert r1.slot_id in cleaned_after.removed


def test_readiness_probe_rejects_broken_cli_with_valid_package_initializer(tmp_path: Path) -> None:
    """Finding #3 regression: valid __init__.py with broken or non-callable [project.scripts]
    target MUST fail readiness and leave incumbent active."""
    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"

    v1 = tmp_path / "v1"
    _make_package(v1, "apps/dispatch", name="agent-dispatch", version="1.0.0", marker="healthy")
    r1 = dual_layout.replace_domain_runtime(v1, "agent-dispatch", runtime_root, bin_dir)

    for case, cli_body, target in (
        ("import-error", "raise ImportError('broken cli module')\n", "agent_dispatch.cli:main"),
        ("non-callable", "NOT_A_FUNC = 42\n", "agent_dispatch.cli:NOT_A_FUNC"),
    ):
        broken = tmp_path / f"broken-{case}"
        pkg = _make_package(broken, "apps/dispatch", name="agent-dispatch", version="2.0.0", marker=case)
        (pkg / "src" / "agent_dispatch" / "__init__.py").write_text("OK = True\n", encoding="utf-8")
        (pkg / "src" / "agent_dispatch" / "cli.py").write_text(cli_body, encoding="utf-8")
        (pkg / "pyproject.toml").write_text(
            '[project]\nname = "agent-dispatch"\nversion = "2.0.0"\n'
            f'[project.scripts]\nagent-dispatch = "{target}"\n',
            encoding="utf-8",
        )
        with pytest.raises(RuntimeError, match="Readiness entrypoint probe failed"):
            dual_layout.replace_domain_runtime(broken, "agent-dispatch", runtime_root, bin_dir)
        assert dual_layout.read_selection(runtime_root).current_slot == r1.slot_id


def test_default_builder_installs_local_dependency_closure_and_package_data(tmp_path: Path) -> None:
    """Finding #4 regression: default builder installs local uv.sources dependency closure
    AND package data into the isolated slot venv."""
    repo = tmp_path / "repo"
    helper = repo / "libs" / "helper-lib"
    (helper / "src" / "helper_lib").mkdir(parents=True)
    (helper / "src" / "helper_lib" / "__init__.py").write_text('VALUE = "closure-ok"\n', encoding="utf-8")
    (helper / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "helper-lib"\nversion = "0.1.0"\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/helper_lib"]\n',
        encoding="utf-8",
    )

    app = repo / "apps" / "dispatch"
    (app / "src" / "agent_dispatch" / "assets").mkdir(parents=True)
    (app / "src" / "agent_dispatch" / "assets" / "config.json").write_text('{"mode": "dual-data"}\n', encoding="utf-8")
    (app / "src" / "agent_dispatch" / "__init__.py").write_text(
        "import importlib.resources, json, helper_lib\n"
        "def main() -> int:\n"
        "    data = json.loads((importlib.resources.files('agent_dispatch') / 'assets/config.json').read_text(encoding='utf-8'))\n"
        "    print(f'{helper_lib.VALUE}:{data[\"mode\"]}')\n"
        "    return 0\n",
        encoding="utf-8",
    )
    (app / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n'
        'dependencies = ["helper-lib"]\n'
        '[project.scripts]\nagent-dispatch = "agent_dispatch:main"\n'
        '[tool.uv.sources]\nhelper-lib = { path = "../../libs/helper-lib", editable = true }\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_dispatch"]\n',
        encoding="utf-8",
    )

    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    res = dual_layout.replace_domain_runtime(repo, "agent-dispatch", runtime_root, bin_dir)
    assert dual_layout.slot_is_complete(runtime_root, res.slot_id)
    proc = _run_host_binstub(bin_dir, "agent-dispatch")
    assert proc.returncode == 0, proc.stderr
    assert "closure-ok:dual-data" in proc.stdout


def test_staging_toctou_source_drift_rejected_before_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #5 regression: source edits between resolver digest and staging copy fail closed
    before the runtime builder runs."""
    repo = tmp_path / "repo"
    pkg = _make_package(repo, "apps/dispatch", name="agent-dispatch", version="1.0.0", marker="orig")
    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"

    real_copy = _dual_layout_fs.copy_ordinary_tree
    builder_called = False

    def mutating_copy(src: Path, dst: Path, **kwargs: Any) -> None:
        (pkg / "src" / "agent_dispatch" / "__init__.py").write_text("MUTATED = True\n", encoding="utf-8")
        real_copy(src, dst, **kwargs)

    def spy_builder(*_args: Any) -> dual_layout.BuiltRuntime:
        nonlocal builder_called
        builder_called = True
        raise AssertionError("builder must not run after source drift")

    monkeypatch.setattr(dual_layout, "copy_ordinary_tree", mutating_copy)
    with pytest.raises(RuntimeError, match="drifted"):
        dual_layout.replace_domain_runtime(
            repo, "agent-dispatch", runtime_root, bin_dir, runtime_builder=spy_builder,
        )
    assert builder_called is False
    assert not list((runtime_root / dual_layout.STAGING_DIR).glob("stage-*"))


def test_repair_never_overwrites_active_incumbent_and_corrupt_reuse_triggers_rebuild(tmp_path: Path) -> None:
    """Findings #6 & #8 regression:
    1) Repairing identical source after a lost receipt builds a fresh -g<nonce> generation
       without ever moving or deleting the incumbent slot directory in place.
    2) Reinstalling identical source when a matching slot's installed module is corrupt treats
       failed reuse qualification as a cache miss and stages a fresh healthy generation."""
    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    src = tmp_path / "src"
    _make_package(src, "apps/dispatch", name="agent-dispatch", version="1.0.0", marker="v1-intact")

    # Part A (Finding #6): lose receipt on incumbent, repair from identical source.
    r1 = dual_layout.replace_domain_runtime(src, "agent-dispatch", runtime_root, bin_dir)
    sentinel = r1.slot / "incumbent.sentinel"
    sentinel.write_text("still-here", encoding="utf-8")
    (r1.slot / dual_layout.COMPLETE_MARKER).unlink()

    r2 = dual_layout.replace_domain_runtime(src, "agent-dispatch", runtime_root, bin_dir)
    assert r2.slot_id != r1.slot_id
    assert r2.slot_id.startswith(f"{r1.slot_id}-g")
    assert sentinel.read_text(encoding="utf-8") == "still-here"
    assert dual_layout.read_selection(runtime_root).current_slot == r2.slot_id

    # Part B (Finding #8): receipt & launcher stay intact on r2, but installed module is deleted!
    installed_pkgs = list((r2.slot / ".venv").rglob("site-packages/agent_dispatch"))
    assert installed_pkgs, "expected installed agent_dispatch package inside .venv"
    for installed_pkg in installed_pkgs:
        shutil.rmtree(installed_pkg)
    resolved_r2 = dual_layout.resolve_domain_source(src, "agent-dispatch")
    assert resolved_r2 is not None
    assert dual_layout.slot_matches_source(runtime_root, r2.slot_id, resolved_r2)

    r3 = dual_layout.replace_domain_runtime(src, "agent-dispatch", runtime_root, bin_dir)
    assert r3.slot_id != r2.slot_id
    assert r3.slot_id.startswith(f"{r1.slot_id}-g")
    assert r2.slot.is_dir()
    assert dual_layout.read_selection(runtime_root).current_slot == r3.slot_id
    proc = _run_host_binstub(bin_dir, "agent-dispatch")
    assert proc.returncode == 0, proc.stderr
    assert "v1-intact:1.0.0" in proc.stdout


@pytest.mark.parametrize("failure_step", ["shim", "selection"])
def test_legacy_marker_migration_restores_shims_on_failure_and_supports_transitional_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_step: str,
) -> None:
    """Finding #7 regression: first upgrade from legacy current-version keeps transitional
    shims compatible with the legacy incumbent AND restores overwritten shims on pre-commit failure."""
    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True)
    legacy_slot = runtime_root / "versions" / "1.0.0-legacy"
    if os.name == "nt":
        legacy_ep = legacy_slot / ".venv" / "Scripts" / "agent-dispatch.cmd"
        legacy_ep.parent.mkdir(parents=True)
        legacy_ep.write_text("@echo off\r\necho legacy-incumbent-ok\r\n", encoding="utf-8")
        shim_path = bin_dir / "agent-dispatch.cmd"
        original_legacy_shim = (
            "@echo off\r\n"
            f'set "AGENT_DISPATCH_ROOT={runtime_root}"\r\n'
            'rem legacy [agent-dispatch] current-version shim\r\n'
        )
    else:
        legacy_ep = legacy_slot / ".venv" / "bin" / "agent-dispatch"
        legacy_ep.parent.mkdir(parents=True)
        legacy_ep.write_text("#!/usr/bin/env bash\necho legacy-incumbent-ok\n", encoding="utf-8")
        legacy_ep.chmod(0o755)
        shim_path = bin_dir / "agent-dispatch"
        original_legacy_shim = (
            "#!/usr/bin/env bash\n"
            f"_root='{runtime_root.as_posix()}'\n"
            '# [agent-dispatch] legacy resolve-runtime.sh shim\n'
        )
    (runtime_root / dual_layout.CURRENT_MARKER).write_text("1.0.0-legacy\n", encoding="utf-8")
    shim_path.write_bytes(original_legacy_shim.encode("utf-8"))

    # Failure injection during upgrade from legacy current-version MUST restore original legacy shim.
    v2 = tmp_path / "v2"
    _make_package(v2, "apps/dispatch", name="agent-dispatch", version="2.0.0", marker="v2")
    if failure_step == "shim":
        real_write_binstubs = dual_layout._write_binstubs

        def failing_write(*args: Any, **kwargs: Any) -> tuple[Path, ...]:
            shim_path.write_text("PARTIALLY OVERWRITTEN", encoding="utf-8")
            raise PermissionError("simulated shim sharing violation")

        monkeypatch.setattr(dual_layout, "_write_binstubs", failing_write)
        assert real_write_binstubs is not None
    else:
        real_replace = os.replace

        def failing_commit(src: Any, dst: Any) -> None:
            if Path(dst).name == dual_layout.SELECTION_MARKER:
                raise OSError("simulated current-selection commit failure")
            real_replace(src, dst)

        monkeypatch.setattr(os, "replace", failing_commit)

    with pytest.raises((OSError, PermissionError)):
        dual_layout.replace_domain_runtime(v2, "agent-dispatch", runtime_root, bin_dir)

    assert not (runtime_root / dual_layout.SELECTION_MARKER).exists()
    assert not (runtime_root / dual_layout.LAUNCHER_SCRIPT).exists()
    assert shim_path.read_bytes() == original_legacy_shim.encode("utf-8")
    assert (runtime_root / dual_layout.CURRENT_MARKER).read_text(encoding="utf-8").strip() == "1.0.0-legacy"

    # Transitional shims (written before current-selection exists) MUST still execute legacy incumbent!
    monkeypatch.undo()
    dual_layout._write_binstubs("agent-dispatch", runtime_root, bin_dir)
    assert not (runtime_root / dual_layout.SELECTION_MARKER).exists()
    proc = _run_host_binstub(bin_dir, "agent-dispatch")
    assert proc.returncode == 0, proc.stderr
    assert "legacy-incumbent-ok" in proc.stdout


def test_rollback_probes_outside_operation_lock_and_revalidates_selection(tmp_path: Path) -> None:
    """Finding #9 regression: rollback holds a keeper lease on the candidate while probing
    OUTSIDE .runtime-ops.lock so concurrent operations do not block, and fails closed if
    selection changes concurrently before commit."""
    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    v1, v2, v3 = tmp_path / "v1", tmp_path / "v2", tmp_path / "v3"
    _make_package(v1, "apps/dispatch", name="agent-dispatch", version="1.0.0", marker="v1")
    _make_package(v2, "apps/dispatch", name="agent-dispatch", version="2.0.0", marker="v2")
    _make_package(v3, "apps/dispatch", name="agent-dispatch", version="3.0.0", marker="v3")

    r1 = dual_layout.replace_domain_runtime(v1, "agent-dispatch", runtime_root, bin_dir)
    r2 = dual_layout.replace_domain_runtime(v2, "agent-dispatch", runtime_root, bin_dir)

    # Part A: concurrent prune and lease acquisition succeed while rollback is inside readiness probe.
    probe_entered = threading.Event()
    probe_release = threading.Event()
    rollback_out: list[dual_layout.RollbackResult] = []
    rollback_err: list[BaseException] = []

    def slow_probe(_slot: Path) -> None:
        probe_entered.set()
        assert probe_release.wait(timeout=60)

    def run_rb() -> None:
        try:
            rollback_out.append(dual_layout.rollback_domain_runtime(
                "agent-dispatch", runtime_root, bin_dir, readiness_check=slow_probe,
            ))
        except BaseException as exc:
            rollback_err.append(exc)

    worker = threading.Thread(target=run_rb)
    worker.start()
    assert probe_entered.wait(timeout=30)
    cleaned = dual_layout.prune_retired_slots(runtime_root)
    assert r1.slot_id in cleaned.retained
    with dual_layout.acquire_slot_lease(runtime_root, r2.slot_id):
        pass
    probe_release.set()
    worker.join(timeout=30)
    assert not rollback_err and len(rollback_out) == 1
    assert rollback_out[0].restored_slot == r1.slot_id

    # Part B: concurrent selection change during rollback probe MUST fail closed on revalidation.
    dual_layout.replace_domain_runtime(v2, "agent-dispatch", runtime_root, bin_dir)
    probe_entered.clear()
    probe_release.clear()
    rollback_out.clear()
    rollback_err.clear()
    worker2 = threading.Thread(target=run_rb)
    worker2.start()
    assert probe_entered.wait(timeout=30)
    r3 = dual_layout.replace_domain_runtime(v3, "agent-dispatch", runtime_root, bin_dir)
    probe_release.set()
    worker2.join(timeout=30)
    assert len(rollback_err) == 1 and "Active selection changed during rollback verification" in str(rollback_err[0])
    assert dual_layout.read_selection(runtime_root).current_slot == r3.slot_id


# ── Review Round 2 regressions (Findings 1–7) ────────────────────────────


def _create_dir_link_or_junction(link_path: Path, target_path: Path) -> None:
    """Create a real OS symlink (or unprivileged Windows directory junction)."""
    try:
        os.symlink(str(target_path), str(link_path), target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        proc = subprocess.run(
            [os.environ.get("ComSpec", "cmd.exe"), "/d", "/c", "mklink", "/J", str(link_path), str(target_path)],
            capture_output=True, text=True, check=False,
        )
        assert proc.returncode == 0, f"mklink /J failed: {proc.stderr or proc.stdout}"


def test_preexisting_symlinked_binstub_rejected_without_unlinking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review Finding 1: pre-existing symlinked/reparse binstub MUST be rejected fail-closed
    before writing or rollback, and MUST survive intact (never unlinked by restore_files)."""
    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True)
    src = tmp_path / "src"
    _make_package(src, "apps/dispatch", name="agent-dispatch", version="1.0.0", marker="v1")

    external_target = tmp_path / "external-tool.sh"
    external_target.write_text("#!/usr/bin/env bash\necho external-owner\n", encoding="utf-8")
    stub_name = "agent-dispatch.cmd" if os.name == "nt" else "agent-dispatch"
    binstub = bin_dir / stub_name

    # Try real symlink first; fall back to reparse-point lstat simulation on restricted Windows.
    used_real_symlink = False
    try:
        os.symlink(str(external_target), str(binstub))
        used_real_symlink = True
    except OSError:
        binstub.write_text("PREEXISTING REPARSE STUB", encoding="utf-8")
        real_lstat = Path.lstat

        class _FakeReparse:
            def __init__(self, wrapped: Any) -> None:
                self.st_mode = wrapped.st_mode
                self.st_file_attributes = 0x400

        def fake_lstat(self: Path) -> Any:
            st = real_lstat(self)
            if self.absolute() == binstub.absolute():
                return _FakeReparse(st)
            return st

        monkeypatch.setattr(Path, "lstat", fake_lstat)

    with pytest.raises(ValueError, match="links or reparse points"):
        dual_layout.replace_domain_runtime(src, "agent-dispatch", runtime_root, bin_dir)

    # Pre-existing symlinked/reparse binstub MUST still exist untouched, and selection NOT committed!
    if used_real_symlink:
        assert binstub.is_symlink()
        assert binstub.resolve() == external_target.resolve()
    else:
        assert binstub.exists()
        assert binstub.read_text(encoding="utf-8") == "PREEXISTING REPARSE STUB"
    assert external_target.read_text(encoding="utf-8").endswith("echo external-owner\n")
    assert not (runtime_root / dual_layout.SELECTION_MARKER).exists()

    # restore_files itself MUST refuse to unlink any link/reparse point even if invoked directly.
    _dual_layout_fs.restore_files([(binstub, None, 0)])
    assert binstub.is_symlink() if used_real_symlink else binstub.exists()


def test_build_slot_runtime_routes_through_installer_dependency_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review Finding 2: slot construction MUST route uv pip install through
    installer_dependency_policy.run_uv_install with admitted roots and preserved resolver config."""
    repo = tmp_path / "repo"
    helper = repo / "libs" / "helper-lib"
    (helper / "src" / "helper_lib").mkdir(parents=True)
    (helper / "src" / "helper_lib" / "__init__.py").write_text('TAG = "governed"\n', encoding="utf-8")
    (helper / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "helper-lib"\nversion = "0.1.0"\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/helper_lib"]\n',
        encoding="utf-8",
    )
    app = repo / "apps" / "dispatch"
    (app / "src" / "agent_dispatch").mkdir(parents=True)
    (app / "src" / "agent_dispatch" / "__init__.py").write_text(
        "import helper_lib\ndef main() -> int:\n    print(helper_lib.TAG)\n    return 0\n",
        encoding="utf-8",
    )
    (app / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n'
        'dependencies = ["helper-lib"]\n'
        '[project.scripts]\nagent-dispatch = "agent_dispatch:main"\n'
        '[tool.uv.sources]\nhelper-lib = { path = "../../libs/helper-lib", editable = true }\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_dispatch"]\n',
        encoding="utf-8",
    )

    real_policy = _dual_layout_runtime._load_installer_dependency_policy()
    observed_calls: list[dict[str, Any]] = []
    real_run = real_policy.run_uv_install

    def spy_run_uv_install(uv: str, arguments: list[str], **kwargs: Any) -> Any:
        observed_calls.append({"uv": uv, "arguments": list(arguments), "kwargs": dict(kwargs)})
        return real_run(uv, arguments, **kwargs)

    monkeypatch.setattr(real_policy, "run_uv_install", spy_run_uv_install)
    # Supply a valid operator UV_CONFIG_FILE and verify it is preserved (not ignored by --no-config).
    op_cfg = tmp_path / "operator-uv.toml"
    op_cfg.write_text('exclude-newer = "7 days"\n', encoding="utf-8")
    monkeypatch.setenv("UV_CONFIG_FILE", str(op_cfg))

    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    res = dual_layout.replace_domain_runtime(repo, "agent-dispatch", runtime_root, bin_dir)
    assert dual_layout.slot_is_complete(runtime_root, res.slot_id)
    assert len(observed_calls) == 1
    call = observed_calls[0]
    assert "--no-config" not in call["arguments"]
    assert call["kwargs"]["non_editable"] is True
    assert call["kwargs"]["env"].get("UV_NO_CONFIG") != "1"
    assert call["kwargs"]["env"].get("UV_CONFIG_FILE") == str(op_cfg)
    roots = call["kwargs"]["trusted_source_roots"]
    assert len(roots) == 2
    assert all(isinstance(r, Path) and r.is_absolute() for r in roots)
    # Frozen inputs MUST NOT point back to the mutable repo checkout!
    assert all(not r.is_relative_to(repo.resolve()) for r in roots)


def test_legacy_versioned_runtime_receipt_migration_rollback_and_prune(tmp_path: Path) -> None:
    """Review Finding 3: actual legacy versioned_runtime.mark_complete() receipt MUST be
    recognized as a valid rollback anchor in BOTH fresh-build and reuse branches, protected
    from pruning, and cleanly roll-backable."""
    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"

    # Build a real legacy slot with an authentic versioned_runtime.mark_complete() receipt.
    legacy_slot_id = "1.0.0"
    legacy_slot = runtime_root / "versions" / legacy_slot_id
    v1_src = tmp_path / "legacy-v1-src"
    _make_package(v1_src, "plugins/agent-dispatch", name="agent-dispatch", version="1.0.0", marker="legacy-vr")
    # Also add __main__.py so `python -I -m agent_dispatch` works when launched via legacy fallback.
    (v1_src / "plugins" / "agent-dispatch" / "src" / "agent_dispatch" / "__main__.py").write_text(
        "from agent_dispatch import main\nraise SystemExit(main())\n",
        encoding="utf-8",
    )
    resolved_v1 = dual_layout.resolve_domain_source(v1_src, "agent-dispatch")
    assert resolved_v1 is not None
    _dual_layout_fs.copy_ordinary_tree(resolved_v1.path, legacy_slot)
    _dual_layout_runtime.build_slot_runtime(legacy_slot, resolved_v1, "agent-dispatch", _dual_layout_runtime.host_platform())
    # Remove dual-layout runner so this slot is genuinely a legacy versioned_runtime slot!
    shutil.rmtree(legacy_slot / ".runtime-bootstrap", ignore_errors=True)
    (legacy_slot / "pyproject.toml").unlink()
    # Stamp exact versioned_runtime.mark_complete() schema receipt.
    vr_api = runpy.run_path(str(_SCRIPTS_DIR / "versioned_runtime.py"))
    legacy_receipt = {
        "version": legacy_slot_id,
        "completed_at": "2026-04-01T00:00:00Z",
        "pid": os.getpid(),
    }
    assert vr_api["validate_marker"](legacy_receipt, legacy_slot_id) is not None
    import json as _json
    (legacy_slot / dual_layout.COMPLETE_MARKER).write_text(_json.dumps(legacy_receipt), encoding="utf-8")
    (runtime_root / dual_layout.CURRENT_MARKER).write_text(f"{legacy_slot_id}\n", encoding="utf-8")

    assert dual_layout.slot_is_complete(runtime_root, legacy_slot_id) is True

    # 1. Fresh-build upgrade from legacy slot -> apps/dispatch v2.0.0 captures "1.0.0" as rollback anchor.
    v2_src = tmp_path / "v2-src"
    _make_package(v2_src, "apps/dispatch", name="agent-dispatch", version="2.0.0", marker="new-app")
    res_v2 = dual_layout.replace_domain_runtime(v2_src, "agent-dispatch", runtime_root, bin_dir)
    assert res_v2.previous_slot == legacy_slot_id
    sel = dual_layout.read_selection(runtime_root)
    assert sel.current_slot == res_v2.slot_id
    assert sel.rollback_slot == legacy_slot_id

    # Prune MUST protect the legacy rollback anchor!
    cleaned = dual_layout.prune_retired_slots(runtime_root)
    assert legacy_slot_id in cleaned.retained
    assert legacy_slot.is_dir()

    # Rollback MUST succeed and restore the legacy slot!
    rolled = dual_layout.rollback_domain_runtime("agent-dispatch", runtime_root, bin_dir)
    assert rolled.restored_slot == legacy_slot_id
    assert rolled.restored_layout == "legacy"
    assert rolled.restored_version == legacy_slot_id
    assert dual_layout.read_selection(runtime_root).current_slot == legacy_slot_id
    proc = _run_host_binstub(bin_dir, "agent-dispatch")
    assert proc.returncode == 0, proc.stderr
    assert "legacy-vr:1.0.0" in proc.stdout

    # 2. Reuse publication branch from active legacy slot -> existing v2.0.0 slot MUST also preserve "1.0.0"!
    res_v2_reused = dual_layout.replace_domain_runtime(v2_src, "agent-dispatch", runtime_root, bin_dir)
    assert res_v2_reused.slot_id == res_v2.slot_id
    assert res_v2_reused.previous_slot == legacy_slot_id
    assert dual_layout.read_selection(runtime_root).rollback_slot == legacy_slot_id
    cleaned2 = dual_layout.prune_retired_slots(runtime_root)
    assert legacy_slot_id in cleaned2.retained


def test_prune_reclaims_retired_slot_and_stage_with_venv_lib64_symlink(tmp_path: Path) -> None:
    """Review Finding 4: cleanup MUST reclaim retired slots and abandoned staging dirs
    containing Linux-style .venv/lib64 -> lib symlinks without following links, while
    preserving fail-closed root/ancestor link rejection."""
    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    versions_dir = runtime_root / "versions"
    staging_root = runtime_root / dual_layout.STAGING_DIR
    external_dir = tmp_path / "external-must-survive"
    external_dir.mkdir(parents=True)
    external_sentinel = external_dir / "keep.txt"
    external_sentinel.write_text("do-not-delete", encoding="utf-8")

    # Create a retired slot and an abandoned stage with .venv/lib64 -> lib and an external link.
    retired = versions_dir / "0.9.0-retired"
    abandoned = staging_root / "stage-abandoned-lib64"
    for target_tree in (retired, abandoned):
        lib_dir = target_tree / ".venv" / "lib" / "python3.11" / "site-packages"
        lib_dir.mkdir(parents=True)
        (lib_dir / "mod.py").write_text("X = 1\n", encoding="utf-8")
        _create_dir_link_or_junction(target_tree / ".venv" / "lib64", target_tree / ".venv" / "lib")
        _create_dir_link_or_junction(target_tree / ".venv" / "ext-link", external_dir)

    cleaned = dual_layout.prune_retired_slots(runtime_root)
    assert "0.9.0-retired" in cleaned.removed
    assert "stage-abandoned-lib64" in cleaned.removed
    assert not retired.exists()
    assert not abandoned.exists()
    # External target linked from inside retired venv MUST survive untouched!
    assert external_sentinel.read_text(encoding="utf-8") == "do-not-delete"

    # Root-level link on a slot directory itself MUST STILL fail closed!
    linked_slot = versions_dir / "0.8.0-linked-root"
    _create_dir_link_or_junction(linked_slot, external_dir)
    with pytest.raises(ValueError, match="links or reparse points"):
        dual_layout.prune_retired_slots(runtime_root)
    assert external_sentinel.read_text(encoding="utf-8") == "do-not-delete"


def test_local_wheel_staging_preserves_pep427_basename(tmp_path: Path) -> None:
    """Review Finding 5: external local wheels discovered via tool.uv.sources MUST be copied
    into uniquely named subdirectories preserving their exact PEP 427 basenames."""
    repo = tmp_path / "repo"
    whl1 = repo / "vendor" / "demo_wheel-1.2.3-py3-none-any.whl"
    whl2 = repo / "vendor2" / "other_wheel-0.4.0-py3-none-any.whl"
    whl1.parent.mkdir(parents=True)
    whl2.parent.mkdir(parents=True)
    whl1.write_bytes(b"PK-fake-wheel-1")
    whl2.write_bytes(b"PK-fake-wheel-2")

    app = repo / "apps" / "dispatch"
    (app / "src" / "agent_dispatch").mkdir(parents=True)
    (app / "src" / "agent_dispatch" / "__init__.py").write_text("X = 1\n", encoding="utf-8")
    (app / "pyproject.toml").write_text(
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n'
        '[tool.uv.sources]\n'
        'demo-wheel = { path = "../../vendor/demo_wheel-1.2.3-py3-none-any.whl" }\n'
        'other-wheel = { path = "../../vendor2/other_wheel-0.4.0-py3-none-any.whl" }\n',
        encoding="utf-8",
    )

    resolved = dual_layout.resolve_domain_source(repo, "agent-dispatch")
    assert resolved is not None
    assert len(resolved.local_dependencies) == 2

    # 1. Verify stage_local_dependencies preserves PEP 427 wheel basenames in w0/, w1/.
    staging_a = tmp_path / "staging-a"
    _dual_layout_fs.copy_ordinary_tree(app, staging_a)
    staged = _dual_layout_runtime.stage_local_dependencies(staging_a, resolved.local_dependencies)
    staged_paths = [path for _, path in staged]
    assert {p.name for p in staged_paths} == {whl1.name, whl2.name}
    assert {p.parent.name for p in staged_paths} == {"w0", "w1"}
    assert all(not p.name.startswith("0-") and not p.name.startswith("1-") for p in staged_paths)

    # 2. Verify _collect_local_install_targets also preserves exact PEP 427 basenames.
    staging_b = tmp_path / "staging-b"
    _dual_layout_fs.copy_ordinary_tree(app, staging_b)
    targets = _dual_layout_runtime._collect_local_install_targets(staging_b, resolved)
    assert {p.name for p in targets} == {whl1.name, whl2.name}
    assert {p.parent.name for p in targets} == {"w0", "w1"}


def test_sibling_lib_only_update_changes_digest_and_rebuilds_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review Finding 6: modifying ONLY a sibling libs/* dependency MUST change the admitted
    source_digest, build a new slot (not reuse stale slot), and reject TOCTOU drift in libs/*."""
    repo = tmp_path / "repo"
    helper = repo / "libs" / "helper-lib"
    (helper / "src" / "helper_lib").mkdir(parents=True)
    helper_init = helper / "src" / "helper_lib" / "__init__.py"
    helper_init.write_text('VALUE = "lib-v1"\n', encoding="utf-8")
    (helper / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "helper-lib"\nversion = "0.1.0"\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/helper_lib"]\n',
        encoding="utf-8",
    )

    app = repo / "apps" / "dispatch"
    (app / "src" / "agent_dispatch").mkdir(parents=True)
    (app / "src" / "agent_dispatch" / "__init__.py").write_text(
        "import helper_lib\ndef main() -> int:\n    print(helper_lib.VALUE)\n    return 0\n",
        encoding="utf-8",
    )
    (app / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n'
        'dependencies = ["helper-lib"]\n'
        '[project.scripts]\nagent-dispatch = "agent_dispatch:main"\n'
        '[tool.uv.sources]\nhelper-lib = { path = "../../libs/helper-lib", editable = true }\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_dispatch"]\n',
        encoding="utf-8",
    )

    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    r1 = dual_layout.replace_domain_runtime(repo, "agent-dispatch", runtime_root, bin_dir)
    proc1 = _run_host_binstub(bin_dir, "agent-dispatch")
    assert proc1.returncode == 0 and "lib-v1" in proc1.stdout

    # Modify ONLY the sibling lib (app/dispatch is 100% untouched!).
    helper_init.write_text('VALUE = "lib-v2"\n', encoding="utf-8")
    r2 = dual_layout.replace_domain_runtime(repo, "agent-dispatch", runtime_root, bin_dir)
    assert r2.source_digest != r1.source_digest
    assert r2.slot_id != r1.slot_id
    proc2 = _run_host_binstub(bin_dir, "agent-dispatch")
    assert proc2.returncode == 0 and "lib-v2" in proc2.stdout

    # TOCTOU drift in sibling lib between resolve and staging copy MUST fail closed before build.
    real_stage_deps = _dual_layout_runtime.stage_local_dependencies

    def mutating_stage_deps(staging_dir: Path, external_deps: Any) -> Any:
        helper_init.write_text('VALUE = "lib-drifted"\n', encoding="utf-8")
        return real_stage_deps(staging_dir, external_deps)

    monkeypatch.setattr(dual_layout, "stage_local_dependencies", mutating_stage_deps)
    helper_init.write_text('VALUE = "lib-v3"\n', encoding="utf-8")
    with pytest.raises(RuntimeError, match="drifted"):
        dual_layout.replace_domain_runtime(repo, "agent-dispatch", runtime_root, bin_dir)


def test_prune_detaches_under_short_lock_and_deletes_outside_ops_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review Finding 7: prune_retired_slots MUST atomically detach unprotected targets under
    the short .runtime-ops.lock and perform recursive venv deletion OUTSIDE .runtime-ops.lock."""
    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    v1, v2, v3 = tmp_path / "v1", tmp_path / "v2", tmp_path / "v3"
    _make_package(v1, "apps/dispatch", name="agent-dispatch", version="1.0.0", marker="v1")
    _make_package(v2, "apps/dispatch", name="agent-dispatch", version="2.0.0", marker="v2")
    _make_package(v3, "apps/dispatch", name="agent-dispatch", version="3.0.0", marker="v3")

    r1 = dual_layout.replace_domain_runtime(v1, "agent-dispatch", runtime_root, bin_dir)
    dual_layout.replace_domain_runtime(v2, "agent-dispatch", runtime_root, bin_dir)
    r3 = dual_layout.replace_domain_runtime(v3, "agent-dispatch", runtime_root, bin_dir)

    delete_entered = threading.Event()
    delete_release = threading.Event()
    real_remove = _dual_layout_fs.remove_ordinary_tree
    paused_once = False

    def slow_remove(tree: Path, *, root: Path) -> None:
        nonlocal paused_once
        if not paused_once and r1.slot_id in tree.name:
            paused_once = True
            delete_entered.set()
            assert delete_release.wait(timeout=15), "test did not release slow_remove"
        real_remove(tree, root=root)

    monkeypatch.setattr(dual_layout, "remove_ordinary_tree", slow_remove)
    results: list[dual_layout.CleanupResult] = []
    errors: list[BaseException] = []

    def run_prune() -> None:
        try:
            results.append(dual_layout.prune_retired_slots(runtime_root))
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=run_prune)
    worker.start()
    assert delete_entered.wait(timeout=15), "prune did not reach outside-lock deletion"

    # While recursive deletion of r1 is paused:
    # 1. r1 is ALREADY detached from versions/.
    assert not (runtime_root / "versions" / r1.slot_id).exists()
    # 2. .runtime-ops.lock is NOT held (acquires immediately with short timeout).
    with dual_layout.runtime_operation_lock(runtime_root, timeout=1.0):
        pass
    # 3. Lease acquisition AND real binstub launch succeed immediately without blocking!
    with dual_layout.acquire_slot_lease(runtime_root, r3.slot_id):
        pass
    proc = _run_host_binstub(bin_dir, "agent-dispatch")
    assert proc.returncode == 0 and "v3:3.0.0" in proc.stdout

    delete_release.set()
    worker.join(timeout=30)
    assert not errors, errors
    assert len(results) == 1
    assert r1.slot_id in results[0].removed
    assert not (runtime_root / ".cleanup-trash").exists()


# ── Review Round 3 regressions (Findings 1–7) ────────────────────────────


def test_child_runtime_holds_own_keeper_lease_after_parent_launcher_exits(tmp_path: Path) -> None:
    """Round 3 Finding 1: spawned child runtime acquires its own independent keeper lease so
    terminating the parent launcher while the child runs does NOT expose the child's slot to pruning."""
    import json as _json
    import signal as _signal
    import sys as _sys
    import time as _time

    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    gate_dir = tmp_path / "gate"
    gate_dir.mkdir()
    child_pid_file = gate_dir / "child.pid"
    release_file = gate_dir / "release"
    done_file = gate_dir / "done"

    v1 = tmp_path / "v1"
    pkg = _make_package(v1, "apps/dispatch", name="agent-dispatch", version="1.0.0", marker="v1")
    (pkg / "src" / "agent_dispatch" / "__init__.py").write_text(
        "import os, time\nfrom pathlib import Path\n"
        f"PID_FILE = Path({str(child_pid_file)!r})\n"
        f"RELEASE = Path({str(release_file)!r})\n"
        f"DONE = Path({str(done_file)!r})\n"
        "def main() -> int:\n"
        "    PID_FILE.write_text(str(os.getpid()), encoding='utf-8')\n"
        "    deadline = time.monotonic() + 120.0\n"
        "    while not RELEASE.exists() and time.monotonic() < deadline:\n"
        "        time.sleep(0.05)\n"
        "    assert Path(__file__).is_file(), 'child slot deleted while running'\n"
        "    DONE.write_text('child-survived:1.0.0', encoding='utf-8')\n"
        "    return 0\n",
        encoding="utf-8",
    )
    r1 = dual_layout.replace_domain_runtime(v1, "agent-dispatch", runtime_root, bin_dir)

    launcher_cmd = [_sys.executable, "-I", str(runtime_root / dual_layout.LAUNCHER_SCRIPT)]
    parent_proc = subprocess.Popen(
        launcher_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    child_pid: int | None = None
    try:
        deadline = _time.monotonic() + 30.0
        while not child_pid_file.exists() and parent_proc.poll() is None and _time.monotonic() < deadline:
            _time.sleep(0.05)
        assert child_pid_file.exists(), (
            f"child did not start: rc={parent_proc.poll()} "
            f"err={parent_proc.stderr.read() if parent_proc.stderr else ''}"
        )
        child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
        assert child_pid != parent_proc.pid

        # BOTH parent launcher AND child runtime hold distinct lease files for r1.slot_id.
        # (On Windows, sys.executable inside a venv may be a venvlauncher shim whose child
        # runs .runtime-launcher.py, so locate the parent launcher PID from its lease record.)
        lease_files = sorted((runtime_root / dual_layout.LEASES_DIR).glob("*.lease"))
        lease_pids = {
            int(_json.loads(lf.read_text(encoding="utf-8"))["pid"])
            for lf in lease_files
        }
        assert child_pid in lease_pids
        parent_lease_pids = lease_pids - {child_pid}
        assert len(parent_lease_pids) == 1, f"expected distinct parent + child leases, got {lease_pids}"
        parent_lease_pid = next(iter(parent_lease_pids))

        # Kill parent launcher abruptly while child continues running!
        os.kill(parent_lease_pid, _signal.SIGTERM)
        parent_proc.wait(timeout=10)

        # Advance active & rollback past r1, then prune: child's own lease MUST protect r1!
        v2, v3 = tmp_path / "v2", tmp_path / "v3"
        _make_package(v2, "apps/dispatch", name="agent-dispatch", version="2.0.0", marker="v2")
        _make_package(v3, "apps/dispatch", name="agent-dispatch", version="3.0.0", marker="v3")
        dual_layout.replace_domain_runtime(v2, "agent-dispatch", runtime_root, bin_dir)
        dual_layout.replace_domain_runtime(v3, "agent-dispatch", runtime_root, bin_dir)

        cleaned = dual_layout.prune_retired_slots(runtime_root)
        assert r1.slot_id in cleaned.retained
        assert r1.slot.is_dir()
        remaining_lease_pids = {
            int(_json.loads(lf.read_text(encoding="utf-8"))["pid"])
            for lf in (runtime_root / dual_layout.LEASES_DIR).glob("*.lease")
        }
        assert remaining_lease_pids == {child_pid}

        # Release child and confirm it survived cleanly and exited, releasing its lease.
        release_file.write_text("go", encoding="utf-8")
        end_deadline = _time.monotonic() + 30.0
        while not done_file.exists() and _time.monotonic() < end_deadline:
            _time.sleep(0.05)
        assert done_file.read_text(encoding="utf-8") == "child-survived:1.0.0"

        # Wait briefly for child process teardown to release OS lease, then prune removes r1.
        prune_deadline = _time.monotonic() + 15.0
        removed = False
        while _time.monotonic() < prune_deadline:
            after = dual_layout.prune_retired_slots(runtime_root)
            if r1.slot_id in after.removed:
                removed = True
                break
            _time.sleep(0.1)
        assert removed, f"expected {r1.slot_id} to be pruned after child exit"
    finally:
        release_file.write_text("cleanup", encoding="utf-8")
        if parent_proc.poll() is None:
            parent_proc.kill()
            parent_proc.wait(timeout=10)
        if child_pid is not None and not done_file.exists():
            try:
                os.kill(child_pid, _signal.SIGTERM)
            except OSError:
                pass


def test_dual_layout_maintains_current_version_and_supports_dispatch_self_spawn(
    tmp_path: Path,
) -> None:
    """Round 3 Finding 2: dual-layout publication maintains current-version alongside
    current-selection (including repair and rollback), and real Dispatch procutil
    resolve_own_runtime_python() self-spawns cleanly after install AND after upgrade."""
    import sys as _sys

    repo_root = Path(__file__).resolve().parents[2]
    dispatch_src = repo_root / "plugins" / "agent-dispatch" / "src"
    procutil_src = repo_root / "libs" / "agent-procutil" / "src"
    assert (dispatch_src / "agent_dispatch" / "procutil.py").is_file()

    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    v1, v2 = tmp_path / "v1", tmp_path / "v2"
    _make_package(v1, "apps/dispatch", name="agent-dispatch", version="1.0.0", marker="dispatch-v1")
    _make_package(v2, "apps/dispatch", name="agent-dispatch", version="2.0.0", marker="dispatch-v2")

    # 1. Fresh dual-layout install populates BOTH current-selection AND current-version.
    r1 = dual_layout.replace_domain_runtime(v1, "agent-dispatch", runtime_root, bin_dir)
    assert (runtime_root / dual_layout.CURRENT_MARKER).read_text(encoding="utf-8").strip() == r1.slot_id

    py_rel = ".venv/Scripts/python.exe" if os.name == "nt" else ".venv/bin/python"
    v1_py = r1.slot / py_rel
    probe_script = (
        "import subprocess, sys\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(dispatch_src)!r})\n"
        f"sys.path.insert(0, {str(procutil_src)!r})\n"
        "from agent_dispatch import procutil\n"
        "procutil.__file__ = str(Path(sys.prefix) / 'lib' / 'agent_dispatch' / 'procutil.py')\n"
        "selected = procutil.resolve_own_runtime_python()\n"
        "child = subprocess.run([selected, '-I', '-c', 'import agent_dispatch; print(agent_dispatch.LAYOUT_MARKER)'], "
        "capture_output=True, text=True, check=True)\n"
        "print(selected + '|' + child.stdout.strip())\n"
    )
    out1 = subprocess.run([str(v1_py), "-I", "-c", probe_script], capture_output=True, text=True, check=True)
    resolved1, marker1 = out1.stdout.strip().split("|", 1)
    assert Path(resolved1).resolve() == v1_py.resolve()
    assert marker1 == "dispatch-v1"

    # 2. Upgrade to v2 updates BOTH current-selection and current-version (plus last-known-good);
    # running resolve_own_runtime_python() inside the OLD v1 venv now self-spawns v2!
    r2 = dual_layout.replace_domain_runtime(v2, "agent-dispatch", runtime_root, bin_dir)
    v2_py = r2.slot / py_rel
    assert (runtime_root / dual_layout.CURRENT_MARKER).read_text(encoding="utf-8").strip() == r2.slot_id
    assert (runtime_root / dual_layout.ROLLBACK_MARKER).read_text(encoding="utf-8").strip() == r1.slot_id
    out2 = subprocess.run([str(v1_py), "-I", "-c", probe_script], capture_output=True, text=True, check=True)
    resolved2, marker2 = out2.stdout.strip().split("|", 1)
    assert Path(resolved2).resolve() == v2_py.resolve()
    assert marker2 == "dispatch-v2"

    # 3. Even if current-version is missing, Dispatch procutil resolves via current-selection,
    # and repair_domain_binstubs reconciles current-version cleanly.
    (runtime_root / dual_layout.CURRENT_MARKER).unlink()
    out3 = subprocess.run([str(v1_py), "-I", "-c", probe_script], capture_output=True, text=True, check=True)
    resolved3, marker3 = out3.stdout.strip().split("|", 1)
    assert Path(resolved3).resolve() == v2_py.resolve()
    assert marker3 == "dispatch-v2"

    dual_layout.repair_domain_binstubs("agent-dispatch", runtime_root, bin_dir)
    assert (runtime_root / dual_layout.CURRENT_MARKER).read_text(encoding="utf-8").strip() == r2.slot_id

    # 4. Rollback updates BOTH current-selection and current-version back to r1.
    dual_layout.rollback_domain_runtime("agent-dispatch", runtime_root, bin_dir)
    assert (runtime_root / dual_layout.CURRENT_MARKER).read_text(encoding="utf-8").strip() == r1.slot_id
    assert _sys.executable  # keep import used cleanly


def test_prune_honors_legacy_retention_leases_and_runtime_references(tmp_path: Path) -> None:
    """Round 3 Finding 3: pruning honors legacy .retention-leases locks, durable
    runtime-references.json pins, and fails closed on invalid reference records."""
    vr_leases = _dual_layout_runtime.load_versioned_runtime_leases()
    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    versions = runtime_root / "versions"
    for name in ("1.0.0-leased", "1.0.0-referenced", "1.0.0-unprotected", "2.0.0-current"):
        (versions / name).mkdir(parents=True)
        (versions / name / "sentinel.txt").write_text(name, encoding="utf-8")
    _dual_layout_slots.commit_selection(runtime_root, "2.0.0-current", None)

    # Pin 1.0.0-referenced through durable runtime-references.json.
    vr_leases.replace_runtime_references(
        runtime_root, "legacy/consumer", ["1.0.0-referenced"], expected=[],
    )

    # Hold a live shared legacy retention lease on 1.0.0-leased while pruning!
    with vr_leases._kernel_lease(runtime_root, "1.0.0-leased", kind="retention", shared=True):
        cleaned = dual_layout.prune_retired_slots(runtime_root)
        assert "1.0.0-leased" in cleaned.retained
        assert "1.0.0-referenced" in cleaned.retained
        assert "2.0.0-current" in cleaned.retained
        assert "1.0.0-unprotected" in cleaned.removed
        assert (versions / "1.0.0-leased").is_dir()
        assert (versions / "1.0.0-referenced").is_dir()
        assert not (versions / "1.0.0-unprotected").exists()

    # After releasing the legacy retention lease, 1.0.0-leased is pruned while 1.0.0-referenced stays.
    cleaned2 = dual_layout.prune_retired_slots(runtime_root)
    assert "1.0.0-leased" in cleaned2.removed
    assert "1.0.0-referenced" in cleaned2.retained
    assert not (versions / "1.0.0-leased").exists()
    assert (versions / "1.0.0-referenced").is_dir()

    # A pending reference transaction (or malformed runtime-references.json) MUST fail closed!
    tx = vr_leases.begin_runtime_reference_transaction(runtime_root, "legacy/consumer")
    with pytest.raises(ValueError, match="pending"):
        dual_layout.prune_retired_slots(runtime_root)
    assert (versions / "1.0.0-referenced").is_dir()

    # Clearing the reference lets pruning reclaim 1.0.0-referenced cleanly.
    vr_leases.commit_runtime_reference_transaction(
        runtime_root,
        "legacy/consumer",
        tx["token"],
        {"legacy/consumer": []},
        expected={"legacy/consumer": ["1.0.0-referenced"]},
    )
    cleaned3 = dual_layout.prune_retired_slots(runtime_root)
    assert "1.0.0-referenced" in cleaned3.removed
    assert not (versions / "1.0.0-referenced").exists()


def test_single_file_module_without_console_script_passes_readiness_and_runs(tmp_path: Path) -> None:
    """Round 3 Finding 5: single-file module src/foo.py without [project.scripts] MUST pass
    mandatory readiness (never calling find_spec('foo.__main__')) and execute via runpy."""
    repo = tmp_path / "repo"
    app = repo / "apps" / "singlefile"
    (app / "src").mkdir(parents=True)
    (app / "src" / "agent_singlefile.py").write_text(
        'VALUE = "singlefile-ok"\n'
        'if __name__ == "__main__":\n'
        '    print(VALUE)\n',
        encoding="utf-8",
    )
    (app / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-singlefile"\nversion = "1.0.0"\n'
        '[tool.hatch.build.targets.wheel]\n'
        'only-include = ["src/agent_singlefile.py"]\n'
        'sources = ["src"]\n',
        encoding="utf-8",
    )

    runtime_root = tmp_path / "runtime" / ".agent-singlefile"
    bin_dir = tmp_path / "bin"
    res = dual_layout.replace_domain_runtime(repo, "agent-singlefile", runtime_root, bin_dir)
    assert dual_layout.slot_is_complete(runtime_root, res.slot_id)
    proc = _run_host_binstub(bin_dir, "agent-singlefile")
    assert proc.returncode == 0, proc.stderr
    assert "singlefile-ok" in proc.stdout

    # Contrast: a package directory (has __path__) with neither console script nor __main__.py MUST fail!
    pkg_repo = tmp_path / "pkg-repo"
    pkg_app = pkg_repo / "apps" / "noentry"
    (pkg_app / "src" / "agent_noentry").mkdir(parents=True)
    (pkg_app / "src" / "agent_noentry" / "__init__.py").write_text("X = 1\n", encoding="utf-8")
    (pkg_app / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-noentry"\nversion = "1.0.0"\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_noentry"]\n',
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="Readiness entrypoint probe failed"):
        dual_layout.replace_domain_runtime(
            pkg_repo, "agent-noentry", tmp_path / "runtime" / ".agent-noentry", bin_dir,
        )


def test_malformed_incumbent_selection_repaired_while_symlink_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 3 Finding 6: ordinary malformed current-selection or legacy current-version MUST
    be repairable by installing an intact runtime, while pruning stays conservative and
    symlink/reparse-point markers still fail closed."""
    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    v1, v2 = tmp_path / "v1", tmp_path / "v2"
    _make_package(v1, "apps/dispatch", name="agent-dispatch", version="1.0.0", marker="v1")
    _make_package(v2, "apps/dispatch", name="agent-dispatch", version="2.0.0", marker="v2")

    r1 = dual_layout.replace_domain_runtime(v1, "agent-dispatch", runtime_root, bin_dir)

    def _corrupt_traversal_selection() -> None:
        (runtime_root / dual_layout.SELECTION_MARKER).write_text("CURRENT_SLOT=../broken\n", encoding="utf-8")

    def _corrupt_json_selection() -> None:
        (runtime_root / dual_layout.SELECTION_MARKER).write_text('{"broken": true}\n', encoding="utf-8")

    def _corrupt_legacy_marker() -> None:
        (runtime_root / dual_layout.SELECTION_MARKER).unlink(missing_ok=True)
        (runtime_root / dual_layout.CURRENT_MARKER).write_text("../broken\n", encoding="utf-8")

    for label, corrupt_setup in (
        ("traversal-selection", _corrupt_traversal_selection),
        ("corrupt-json-selection", _corrupt_json_selection),
        ("traversal-legacy-marker", _corrupt_legacy_marker),
    ):
        corrupt_setup()
        # Conservative cleanup refuses to prune while selection marker is corrupt!
        with pytest.raises(ValueError):
            dual_layout.prune_retired_slots(runtime_root)
        assert r1.slot.is_dir(), f"{label}: conservative prune must not delete existing slot"

        # Installing intact incoming runtime succeeds and repairs selection cleanly!
        repaired = dual_layout.replace_domain_runtime(v2, "agent-dispatch", runtime_root, bin_dir)
        assert repaired.previous_slot is None
        sel = dual_layout.read_selection(runtime_root)
        assert sel.current_slot == repaired.slot_id
        assert (runtime_root / dual_layout.CURRENT_MARKER).read_text(encoding="utf-8").strip() == repaired.slot_id

    # Path-safety check: a reparse point on current-selection MUST still fail closed!
    sel_path = runtime_root / dual_layout.SELECTION_MARKER
    real_lstat = Path.lstat

    class _FakeReparse:
        def __init__(self, wrapped: Any) -> None:
            self.st_mode = wrapped.st_mode
            self.st_file_attributes = 0x400

    def fake_lstat(self: Path) -> Any:
        st = real_lstat(self)
        if self.absolute() == sel_path.absolute():
            return _FakeReparse(st)
        return st

    monkeypatch.setattr(Path, "lstat", fake_lstat)
    with pytest.raises(ValueError, match="reparse point"):
        dual_layout.replace_domain_runtime(v2, "agent-dispatch", runtime_root, bin_dir)


def test_prune_detach_failure_releases_batch_lock_for_same_process_adoption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 3 Finding 7: an exception during detachment (e.g., Windows sharing violation
    in replace_dir_atomic) MUST release all acquired batch locks so a later prune in the
    same process can adopt and delete the abandoned batch cleanly."""
    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    versions = runtime_root / "versions"
    for name in ("0.8.0-a", "0.9.0-b", "2.0.0-current"):
        (versions / name).mkdir(parents=True)
        (versions / name / "file.txt").write_text(name, encoding="utf-8")
    _dual_layout_slots.commit_selection(runtime_root, "2.0.0-current", None)

    # Also seed a pre-existing stale batch so adoption is exercised too.
    trash_root = runtime_root / ".cleanup-trash"
    preexisting_stale = trash_root / "batch-preexisting-stale"
    preexisting_stale.mkdir(parents=True)
    (preexisting_stale / "leftover.txt").write_text("stale", encoding="utf-8")

    real_replace_dir = _dual_layout_fs.replace_dir_atomic
    calls = 0

    def flaky_replace_dir(src: Path, dst: Path, *, timeout: float = 3.0) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise PermissionError("simulated Windows sharing violation during detach")
        real_replace_dir(src, dst, timeout=timeout)

    monkeypatch.setattr(dual_layout, "replace_dir_atomic", flaky_replace_dir)
    with pytest.raises(PermissionError, match="sharing violation"):
        dual_layout.prune_retired_slots(runtime_root)

    # First slot was detached into the abandoned batch; second slot remained in versions/.
    assert not (versions / "0.8.0-a").exists()
    assert (versions / "0.9.0-b").is_dir()
    abandoned_batches = [p for p in trash_root.iterdir() if p.is_dir() and p != preexisting_stale]
    assert len(abandoned_batches) == 1

    # Restore replace_dir_atomic and retry pruning in the SAME process:
    # MUST adopt and delete BOTH the abandoned batch AND preexisting stale batch cleanly!
    monkeypatch.undo()
    cleaned = dual_layout.prune_retired_slots(runtime_root)
    assert "0.9.0-b" in cleaned.removed
    assert "2.0.0-current" in cleaned.retained
    assert not (versions / "0.9.0-b").exists()
    assert not trash_root.exists()


# ── Review Round 4 regressions (Findings 1–4) ────────────────────────────


def test_legacy_retained_bootstrap_holds_retention_lease_after_parent_launcher_exits(
    tmp_path: Path,
) -> None:
    """Round 4 Finding 1: when rolling back to a retained legacy slot containing
    .runtime-bootstrap/runtime_launcher.py, the stable launcher MUST invoke it with
    -I -S -B so the child acquires its own .retention-leases lease and stays protected
    from pruning even after the parent launcher terminates."""
    import hashlib as _hashlib
    import importlib.util as _importlib_util
    import json as _json
    import signal as _signal
    import sys as _sys
    import time as _time

    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    gate_dir = tmp_path / "gate"
    gate_dir.mkdir()
    child_pid_file = gate_dir / "child.pid"
    release_file = gate_dir / "release"
    done_file = gate_dir / "done"

    legacy_slot_id = "1.0.0"
    legacy_slot = runtime_root / "versions" / legacy_slot_id
    v1_src = tmp_path / "legacy-v1-src"
    pkg = _make_package(
        v1_src, "plugins/agent-dispatch", name="agent-dispatch", version="1.0.0", marker="legacy-retained",
    )
    (pkg / "src" / "agent_dispatch" / "__init__.py").write_text(
        "import os, sys, time\nfrom pathlib import Path\n"
        f"PID_FILE = Path({str(child_pid_file)!r})\n"
        f"RELEASE = Path({str(release_file)!r})\n"
        f"DONE = Path({str(done_file)!r})\n"
        "def main() -> int:\n"
        "    PID_FILE.write_text(str(os.getpid()), encoding='utf-8')\n"
        "    deadline = time.monotonic() + 120.0\n"
        "    while not RELEASE.exists() and time.monotonic() < deadline:\n"
        "        time.sleep(0.05)\n"
        "    assert Path(__file__).is_file(), 'legacy child slot deleted while running'\n"
        "    DONE.write_text('legacy-child-survived:1.0.0', encoding='utf-8')\n"
        "    return 0\n",
        encoding="utf-8",
    )
    (pkg / "src" / "agent_dispatch" / "__main__.py").write_text(
        "from agent_dispatch import main\nraise SystemExit(main())\n",
        encoding="utf-8",
    )
    resolved_v1 = dual_layout.resolve_domain_source(v1_src, "agent-dispatch")
    assert resolved_v1 is not None
    _dual_layout_fs.copy_ordinary_tree(resolved_v1.path, legacy_slot)
    _dual_layout_runtime.build_slot_runtime(
        legacy_slot, resolved_v1, "agent-dispatch", _dual_layout_runtime.host_platform(),
    )
    # Replace dual-layout .runtime-bootstrap/run.py and auto-lease hook with authentic retained versioned-runtime bootstrap.
    shutil.rmtree(legacy_slot / ".runtime-bootstrap")
    for hook in (legacy_slot / ".venv").rglob("_dual_layout_slot_lease.*"):
        hook.unlink()
    (legacy_slot / "pyproject.toml").unlink()
    bootstrap_dir = legacy_slot / ".runtime-bootstrap"
    bootstrap_dir.mkdir()
    for helper_name in (
        "runtime_launcher.py",
        "versioned_runtime.py",
        "versioned_runtime_leases.py",
        "versioned_runtime_source.py",
        "versioned_runtime_identity.py",
        "versioned_runtime_fingerprint.py",
        "versioned_runtime_construction.py",
        "versioned_runtime_publication.py",
        "versioned_runtime_cache.py",
        "daemon_instance_runtime.pyz",
    ):
        shutil.copyfile(_SCRIPTS_DIR / helper_name, bootstrap_dir / helper_name)

    payload_hash = _hashlib.sha256(b"legacy-retained-1.0.0").hexdigest()
    legacy_receipt = {
        "version": legacy_slot_id,
        "completed_at": "2026-01-01T00:00:00Z",
        "pid": os.getpid(),
        "payload_hash": payload_hash,
    }
    (legacy_slot / dual_layout.COMPLETE_MARKER).write_text(_json.dumps(legacy_receipt), encoding="utf-8")
    (runtime_root / dual_layout.CURRENT_MARKER).write_text(f"{legacy_slot_id}\n", encoding="utf-8")

    # Upgrade to v2.0.0 (capturing legacy 1.0.0 as rollback anchor), then roll back to 1.0.0!
    v2 = tmp_path / "v2"
    _make_package(v2, "apps/dispatch", name="agent-dispatch", version="2.0.0", marker="v2")
    dual_layout.replace_domain_runtime(v2, "agent-dispatch", runtime_root, bin_dir)
    rolled = dual_layout.rollback_domain_runtime("agent-dispatch", runtime_root, bin_dir)
    assert rolled.restored_slot == legacy_slot_id
    assert rolled.restored_layout == "legacy"

    # Verify _resolve_slot_command selects runtime_launcher.py with -I -S -B!
    launcher_path = runtime_root / dual_layout.LAUNCHER_SCRIPT
    spec = _importlib_util.spec_from_file_location("_test_legacy_launcher", launcher_path)
    assert spec is not None and spec.loader is not None
    launcher_mod = _importlib_util.module_from_spec(spec)
    spec.loader.exec_module(launcher_mod)
    resolved_cmd, resolved_env = launcher_mod._resolve_slot_command(legacy_slot, ["--flag"])
    assert resolved_env == {}
    assert resolved_cmd[1:4] == ["-I", "-S", "-B"]
    assert Path(resolved_cmd[6]).resolve() == (legacy_slot / ".runtime-bootstrap" / "runtime_launcher.py").resolve()
    assert resolved_cmd[7:] == ["-m", "agent_dispatch", "--flag"]

    # Launch via stable launcher, kill parent abruptly while legacy child runs, advance slots, and prune.
    parent_proc = subprocess.Popen(
        [_sys.executable, "-I", str(launcher_path)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    child_pid: int | None = None
    try:
        deadline = _time.monotonic() + 30.0
        while not child_pid_file.exists() and parent_proc.poll() is None and _time.monotonic() < deadline:
            _time.sleep(0.05)
        assert child_pid_file.exists(), (
            f"legacy child did not start: rc={parent_proc.poll()} "
            f"err={parent_proc.stderr.read() if parent_proc.stderr else ''}"
        )
        child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
        assert child_pid != parent_proc.pid

        # Parent holds .leases/*.lease; legacy child holds .retention-leases via runtime_launcher.py!
        lease_files = sorted((runtime_root / dual_layout.LEASES_DIR).glob("*.lease"))
        parent_pids = {int(_json.loads(lf.read_text(encoding="utf-8"))["pid"]) for lf in lease_files}
        assert len(parent_pids) == 1 and child_pid not in parent_pids
        parent_lease_pid = next(iter(parent_pids))

        vr_leases = _dual_layout_runtime.load_versioned_runtime_leases()
        with vr_leases._cleanup_lease(runtime_root, legacy_slot_id) as admitted:
            assert admitted is False, "expected legacy child to hold .retention-leases lock"

        # Terminate parent launcher abruptly while legacy child continues!
        os.kill(parent_lease_pid, _signal.SIGTERM)
        parent_proc.wait(timeout=10)

        # Advance active & rollback past 1.0.0, then prune: child's .retention-leases MUST protect 1.0.0!
        v3, v4 = tmp_path / "v3", tmp_path / "v4"
        _make_package(v3, "apps/dispatch", name="agent-dispatch", version="3.0.0", marker="v3")
        _make_package(v4, "apps/dispatch", name="agent-dispatch", version="4.0.0", marker="v4")
        dual_layout.replace_domain_runtime(v3, "agent-dispatch", runtime_root, bin_dir)
        dual_layout.replace_domain_runtime(v4, "agent-dispatch", runtime_root, bin_dir)

        cleaned = dual_layout.prune_retired_slots(runtime_root)
        assert legacy_slot_id in cleaned.retained
        assert legacy_slot.is_dir()

        # Release child, verify clean survival, and confirm prune reclaims 1.0.0 once child exits.
        release_file.write_text("go", encoding="utf-8")
        end_deadline = _time.monotonic() + 30.0
        while not done_file.exists() and _time.monotonic() < end_deadline:
            _time.sleep(0.05)
        assert done_file.read_text(encoding="utf-8") == "legacy-child-survived:1.0.0"

        prune_deadline = _time.monotonic() + 15.0
        removed = False
        while _time.monotonic() < prune_deadline:
            after = dual_layout.prune_retired_slots(runtime_root)
            if legacy_slot_id in after.removed:
                removed = True
                break
            _time.sleep(0.1)
        assert removed, f"expected legacy slot {legacy_slot_id} to be pruned after child exit"
    finally:
        release_file.write_text("cleanup", encoding="utf-8")
        if parent_proc.poll() is None:
            parent_proc.kill()
            parent_proc.wait(timeout=10)
        if child_pid is not None and not done_file.exists():
            try:
                os.kill(child_pid, _signal.SIGTERM)
            except OSError:
                pass


@pytest.mark.parametrize("platform_name", ["win32", "linux"])
def test_binstub_collision_refuses_foreign_and_other_root_commands_in_publication_and_repair(
    tmp_path: Path, platform_name: Literal["win32", "linux"],
) -> None:
    """Round 4 Finding 2: publication, rollback, and repair_domain_binstubs MUST refuse
    to overwrite foreign user scripts, binary commands, or another installation's binstubs,
    preserving foreign files untouched while still allowing repair of absent/attributable stubs."""
    runtime_root = tmp_path / "cell-a" / ".agent-dispatch"
    other_root = tmp_path / "cell-b" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True)

    v1 = tmp_path / "v1"
    v2 = tmp_path / "v2"
    _make_package(v1, "apps/dispatch", name="agent-dispatch", version="1.0.0", marker="v1")
    _make_package(v2, "apps/dispatch", name="agent-dispatch", version="2.0.0", marker="v2")

    stub_name = "agent-dispatch.cmd" if platform_name == "win32" else "agent-dispatch"
    foreign_stub = bin_dir / stub_name
    foreign_script = "@echo off\r\necho user-owned-script\r\n" if platform_name == "win32" else "#!/usr/bin/env bash\necho user-owned-script\n"
    foreign_bytes = foreign_script.encode("utf-8")
    foreign_stub.write_bytes(foreign_bytes)

    # 1. Fresh publication refuses foreign text command without mutating bin_dir or runtime_root.
    with pytest.raises(ValueError, match="foreign command"):
        dual_layout.replace_domain_runtime(
            v1, "agent-dispatch", runtime_root, bin_dir, platform_name=platform_name,
        )
    assert foreign_stub.read_bytes() == foreign_bytes
    assert not (runtime_root / dual_layout.LAUNCHER_SCRIPT).exists()
    assert not (runtime_root / dual_layout.SELECTION_MARKER).exists()
    if platform_name == "win32":
        assert not (bin_dir / "agent-dispatch.ps1").exists()

    # 2. Fresh publication also refuses non-UTF-8 binary foreign executables cleanly.
    binary_bytes = b"\x7fELF\x02\x01\x01\x00\xff\xfe\x00foreign-binary"
    foreign_stub.write_bytes(binary_bytes)
    with pytest.raises(ValueError, match="foreign command"):
        dual_layout.replace_domain_runtime(
            v1, "agent-dispatch", runtime_root, bin_dir, platform_name=platform_name,
        )
    assert foreign_stub.read_bytes() == binary_bytes
    foreign_stub.unlink()

    # 3. Publication from cell-a refuses to overwrite a valid binstub owned by cell-b!
    dual_layout.replace_domain_runtime(
        v1, "agent-dispatch", other_root, bin_dir, platform_name=platform_name,
    )
    cell_b_bytes = foreign_stub.read_bytes()
    with pytest.raises(ValueError, match="foreign command"):
        dual_layout.replace_domain_runtime(
            v1, "agent-dispatch", runtime_root, bin_dir, platform_name=platform_name,
        )
    assert foreign_stub.read_bytes() == cell_b_bytes
    assert not (runtime_root / dual_layout.SELECTION_MARKER).exists()

    # 4. Install cell-a into its own bin dir, then test repair_domain_binstubs + rollback collisions.
    own_bin = tmp_path / "own-bin"
    res1 = dual_layout.replace_domain_runtime(
        v1, "agent-dispatch", runtime_root, own_bin, platform_name=platform_name,
    )
    res2 = dual_layout.replace_domain_runtime(
        v2, "agent-dispatch", runtime_root, own_bin, platform_name=platform_name,
    )
    own_stub = own_bin / stub_name

    # Replace one binstub with a foreign script -> repair_domain_binstubs MUST refuse!
    own_stub.write_bytes(foreign_bytes)
    with pytest.raises(ValueError, match="foreign command"):
        dual_layout.repair_domain_binstubs(
            "agent-dispatch", runtime_root, own_bin, platform_name=platform_name,
        )
    assert own_stub.read_bytes() == foreign_bytes

    # Rollback MUST ALSO refuse while foreign command sits at own_stub, leaving selection at res2!
    with pytest.raises(ValueError, match="foreign command"):
        dual_layout.rollback_domain_runtime(
            "agent-dispatch", runtime_root, own_bin, platform_name=platform_name,
        )
    assert own_stub.read_bytes() == foreign_bytes
    assert dual_layout.read_selection(runtime_root).current_slot == res2.slot_id

    # Replace own_stub with cell-b's binstub -> repair_domain_binstubs MUST ALSO refuse!
    own_stub.write_bytes(cell_b_bytes)
    with pytest.raises(ValueError, match="foreign command"):
        dual_layout.repair_domain_binstubs(
            "agent-dispatch", runtime_root, own_bin, platform_name=platform_name,
        )
    assert own_stub.read_bytes() == cell_b_bytes

    # Remove foreign stub (absent -> admitted) -> repair_domain_binstubs succeeds and restores it!
    own_stub.unlink()
    repaired = dual_layout.repair_domain_binstubs(
        "agent-dispatch", runtime_root, own_bin, platform_name=platform_name,
    )
    assert own_stub in repaired and own_stub.is_file()
    assert dual_layout.is_attributable_binstub(own_stub, command="agent-dispatch", runtime_root=runtime_root)
    assert not dual_layout.is_attributable_binstub(own_stub, command="agent-dispatch", runtime_root=other_root)
    assert res1.slot_id != res2.slot_id


def test_prune_handles_vanished_keeper_lease_during_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 4 Finding 3: if an exiting keeper unlinks its lease file after is_file()
    and before read_text() or OperationLock.acquire(), pruning MUST treat the vanished
    lease as inactive rather than aborting with FileNotFoundError."""
    import json as _json

    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    v1, v2, v3 = tmp_path / "v1", tmp_path / "v2", tmp_path / "v3"
    _make_package(v1, "apps/dispatch", name="agent-dispatch", version="1.0.0", marker="v1")
    _make_package(v2, "apps/dispatch", name="agent-dispatch", version="2.0.0", marker="v2")
    _make_package(v3, "apps/dispatch", name="agent-dispatch", version="3.0.0", marker="v3")
    r1 = dual_layout.replace_domain_runtime(v1, "agent-dispatch", runtime_root, bin_dir)
    dual_layout.replace_domain_runtime(v2, "agent-dispatch", runtime_root, bin_dir)
    r3 = dual_layout.replace_domain_runtime(v3, "agent-dispatch", runtime_root, bin_dir)

    # Part A: lease file vanishes strictly between is_file() and read_text().
    leases_dir = runtime_root / dual_layout.LEASES_DIR
    leases_dir.mkdir(parents=True, exist_ok=True)
    vanishing_lease = leases_dir / f"{r1.slot_id}-99999-vanish01.lease"
    vanishing_lease.write_text(
        _json.dumps({"schema": _dual_layout_fs.LEASE_SCHEMA, "slot_id": r1.slot_id, "pid": 99999}) + "\n",
        encoding="utf-8",
    )

    real_read_text = Path.read_text
    vanished_hit = False

    def racing_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        nonlocal vanished_hit
        if self.resolve() == vanishing_lease.resolve():
            vanished_hit = True
            self.unlink(missing_ok=True)
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", racing_read_text)
    cleaned = dual_layout.prune_retired_slots(runtime_root)
    monkeypatch.undo()
    assert vanished_hit is True
    assert r1.slot_id in cleaned.removed
    assert not r1.slot.exists()

    # Part B: lease file vanishes right before OperationLock.acquire() inside probe_lease_file.
    from single_instance_lease import OperationLock as _OperationLock

    vanishing_lease2 = leases_dir / f"{r3.slot_id}-99998-vanish02.lease"
    vanishing_lease2.write_text(
        _json.dumps({"schema": _dual_layout_fs.LEASE_SCHEMA, "slot_id": r3.slot_id, "pid": 99998}) + "\n",
        encoding="utf-8",
    )
    real_acquire = _OperationLock.acquire

    def racing_acquire(self: Any) -> None:
        if self.path.resolve() == vanishing_lease2.resolve():
            self.path.unlink(missing_ok=True)
            raise FileNotFoundError(str(self.path))
        real_acquire(self)

    monkeypatch.setattr(_OperationLock, "acquire", racing_acquire)
    assert _dual_layout_fs.probe_lease_file(vanishing_lease2, leases_root=leases_dir) == (False, None)
    monkeypatch.undo()

    # Part C: concurrent keeper thread rapidly acquiring/unlinking leases while scan runs.
    stop_flag = threading.Event()
    keeper_errors: list[BaseException] = []

    def churn_keepers() -> None:
        try:
            while not stop_flag.is_set():
                with dual_layout.acquire_slot_lease(runtime_root, r3.slot_id):
                    pass
        except BaseException as exc:
            keeper_errors.append(exc)

    worker = threading.Thread(target=churn_keepers)
    worker.start()
    try:
        for _ in range(40):
            _dual_layout_fs.live_leased_slots(runtime_root, leases_dir_name=dual_layout.LEASES_DIR)
    finally:
        stop_flag.set()
        worker.join(timeout=15)
    assert not keeper_errors, keeper_errors


def test_stable_launcher_windows_headless_flags_and_interactive_console_preservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 4 Finding 4: on Windows, .runtime-launcher.py applies CREATE_NO_WINDOW with
    explicit stdio handles for non-interactive/consoleless launches (both python.exe and
    legacy cmd.exe) while preserving normal console inheritance for interactive terminals."""
    import importlib.util as _importlib_util
    import sys as _sys

    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    runtime_root.mkdir(parents=True)
    launcher_path = runtime_root / dual_layout.LAUNCHER_SCRIPT
    launcher_path.write_text(
        _dual_layout_runtime.render_stable_launcher("agent-dispatch"), encoding="utf-8",
    )

    spec = _importlib_util.spec_from_file_location("_test_win_launcher", launcher_path)
    assert spec is not None and spec.loader is not None
    mod = _importlib_util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

    # 1. Consoleless / non-interactive Windows launch (stdin=None, stdout=None) -> CREATE_NO_WINDOW + DEVNULL.
    monkeypatch.setattr(mod.sys, "platform", "win32")
    monkeypatch.setattr(mod.sys, "stdin", None)
    monkeypatch.setattr(mod.sys, "stdout", None)
    monkeypatch.setattr(mod.sys, "stderr", None)
    assert mod._has_interactive_console() is False
    kw_none = mod._windows_launch_kwargs()
    assert kw_none["creationflags"] == create_no_window
    assert kw_none["stdin"] == subprocess.DEVNULL
    assert kw_none["stdout"] == subprocess.DEVNULL
    assert kw_none["stderr"] == subprocess.DEVNULL

    # 2. Verify main() forwards CREATE_NO_WINDOW for both python.exe and legacy cmd.exe children!
    for slot_name, make_legacy_cmd in (("1.0.0-py", False), ("1.0.0-cmd", True)):
        slot_dir = runtime_root / "versions" / slot_name
        if make_legacy_cmd:
            ep = slot_dir / ".venv" / "Scripts" / "agent-dispatch.cmd"
            ep.parent.mkdir(parents=True, exist_ok=True)
            ep.write_text("@echo off\r\necho ok\r\n", encoding="utf-8")
        else:
            py = slot_dir / ".venv" / "Scripts" / "python.exe"
            runner = slot_dir / ".runtime-bootstrap" / "run.py"
            py.parent.mkdir(parents=True, exist_ok=True)
            runner.parent.mkdir(parents=True, exist_ok=True)
            py.write_bytes(b"")
            runner.write_text("print('ok')\n", encoding="utf-8")
        (runtime_root / dual_layout.SELECTION_MARKER).write_text(
            f"CURRENT_SLOT={slot_name}\nROLLBACK_SLOT=\n", encoding="utf-8",
        )
        captured: list[tuple[list[str], dict[str, Any]]] = []

        def fake_run(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
            captured.append((list(cmd), dict(kwargs)))
            return SimpleNamespace(returncode=0)

        monkeypatch.setattr(mod.subprocess, "run", fake_run)
        monkeypatch.setattr(mod, "_os_lock", lambda *_a, **_kw: None)
        monkeypatch.setattr(mod, "_os_unlock", lambda *_a, **_kw: None)
        assert mod.main(["--status"]) == 0
        assert len(captured) == 1
        cmd_used, kwargs_used = captured[0]
        if make_legacy_cmd:
            assert cmd_used[1:3] == ["/d", "/c"]
        else:
            assert cmd_used[0].endswith("python.exe")
        assert kwargs_used.get("creationflags") == create_no_window

        # 3. Interactive Windows terminal launch MUST preserve console inheritance (no CREATE_NO_WINDOW).
        captured.clear()
        monkeypatch.setattr(mod, "_has_interactive_console", lambda: True)
        assert mod._windows_launch_kwargs() == {}
        assert mod.main(["--status"]) == 0
        assert len(captured) == 1
        assert "creationflags" not in captured[0][1]
        monkeypatch.setattr(mod, "_has_interactive_console", lambda: False)

    monkeypatch.undo()

    # 4. On a real Windows host, verify end-to-end headless launch under DETACHED_PROCESS forwards stdio + exit code.
    if os.name == "nt":
        live_root = tmp_path / "live-runtime" / ".agent-dispatch"
        live_bin = tmp_path / "live-bin"
        src = tmp_path / "live-src"
        pkg = _make_package(src, "apps/dispatch", name="agent-dispatch", version="1.0.0", marker="live")
        (pkg / "src" / "agent_dispatch" / "__init__.py").write_text(
            "import sys\n"
            "def main() -> int:\n"
            "    data = sys.stdin.read().strip()\n"
            "    print(f'HEADLESS-OUT:{data}')\n"
            "    print(f'HEADLESS-ERR:{data}', file=sys.stderr)\n"
            "    return 5\n",
            encoding="utf-8",
        )
        dual_layout.replace_domain_runtime(src, "agent-dispatch", live_root, live_bin)
        proc = subprocess.run(
            [_sys.executable, "-I", str(live_root / dual_layout.LAUNCHER_SCRIPT)],
            input="echo-check\n",
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
        )
        assert proc.returncode == 5
        assert "HEADLESS-OUT:echo-check" in proc.stdout
        assert "HEADLESS-ERR:echo-check" in proc.stderr


# ── Review Round 5 regressions (Findings 1–5) ────────────────────────────


@pytest.mark.parametrize("platform_name", ["win32", "linux"])
def test_generated_binstubs_default_to_stable_base_python_not_manager_venv_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform_name: Literal["win32", "linux"],
) -> None:
    """Round 5 Finding 1: generated app binstubs MUST default to the stable base Python
    executable rather than the caller's removable Manager versioned-slot venv interpreter."""
    import sys as _sys
    from worktree_manager import _dual_layout_launchers

    # Create simulated stable base Python and removable Manager slot venv Python.
    base_dir = tmp_path / "managed-python"
    base_py = (base_dir / "python.exe") if os.name == "nt" else (base_dir / "bin" / "python3")
    base_py.parent.mkdir(parents=True)
    base_py.write_bytes(b"base-python")

    slot_venv = tmp_path / ".worktree-manager" / "versions" / "1.0.0" / ".venv"
    slot_py = (slot_venv / "Scripts" / "python.exe") if os.name == "nt" else (slot_venv / "bin" / "python3")
    slot_py.parent.mkdir(parents=True)
    slot_py.write_bytes(b"slot-venv-python")

    runtime_root = tmp_path / "runtime" / ".agent-dispatch"

    # Case A: sys._base_executable points to stable base Python while sys.executable is inside removable slot venv.
    monkeypatch.setattr(_sys, "executable", str(slot_py))
    monkeypatch.setattr(_sys, "prefix", str(slot_venv))
    monkeypatch.setattr(_sys, "base_prefix", str(base_dir))
    monkeypatch.setattr(_sys, "base_exec_prefix", str(base_dir))
    monkeypatch.setattr(_sys, "_base_executable", str(base_py), raising=False)

    assert _dual_layout_launchers._default_base_python().resolve() == base_py.resolve()
    stubs = dual_layout.render_domain_binstubs("agent-dispatch", runtime_root, platform_name=platform_name)
    for stub_name, body in stubs.items():
        assert str(slot_venv) not in body and slot_venv.as_posix() not in body, (
            f"{stub_name} must not depend on removable Manager venv slot"
        )
        expected_str = str(base_py).replace("/", "\\") if stub_name.endswith((".cmd", ".ps1")) else base_py.as_posix()
        assert expected_str in body

    # Case B: sys._base_executable unavailable or points inside venv -> falls back to sys.base_prefix!
    monkeypatch.setattr(_sys, "_base_executable", str(slot_py), raising=False)
    assert _dual_layout_launchers._default_base_python().resolve() == base_py.resolve()

    # Pruning the removable Manager slot does not break the resolved base executable path.
    shutil.rmtree(slot_venv)
    assert base_py.is_file()


def test_delayed_predecessor_retirement_skips_generation_reselected_by_concurrent_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 5 Finding 2: delayed predecessor retirement MUST coordinate via runtime_lifecycle_lock
    and re-check current selection before retiring, skipping retirement when a concurrent rollback
    has re-selected previous, while never holding .runtime-ops.lock across slow draining."""
    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    v1, v2, v3 = tmp_path / "v1", tmp_path / "v2", tmp_path / "v3"
    _make_package(v1, "apps/dispatch", name="agent-dispatch", version="1.0.0", marker="v1")
    _make_package(v2, "apps/dispatch", name="agent-dispatch", version="2.0.0", marker="v2")
    _make_package(v3, "apps/dispatch", name="agent-dispatch", version="3.0.0", marker="v3")

    r1 = dual_layout.replace_domain_runtime(v1, "agent-dispatch", runtime_root, bin_dir)

    # Part A: Delay replace_domain_runtime(v2) right before entering runtime_lifecycle_lock for retirement;
    # execute concurrent rollback_domain_runtime back to r1; resume retirement -> MUST SKIP!
    real_lifecycle_lock = dual_layout.runtime_lifecycle_lock
    retire_tid = threading.current_thread().ident
    delay_entered = threading.Event()
    rollback_done = threading.Event()
    delayed_once = False
    retired_calls: list[str] = []

    def delaying_lifecycle_lock(root: Path, *, timeout: float = 30.0) -> Any:
        nonlocal delayed_once
        if not delayed_once and threading.current_thread().ident == retire_tid:
            delayed_once = True
            delay_entered.set()
            assert rollback_done.wait(timeout=30), "concurrent rollback did not finish"
        return real_lifecycle_lock(root, timeout=timeout)

    monkeypatch.setattr(dual_layout, "runtime_lifecycle_lock", delaying_lifecycle_lock)
    rb_results: list[dual_layout.RollbackResult] = []
    rb_errors: list[BaseException] = []

    def run_concurrent_rollback() -> None:
        try:
            assert delay_entered.wait(timeout=30), "replace_domain_runtime did not reach retirement"
            rb_results.append(dual_layout.rollback_domain_runtime("agent-dispatch", runtime_root, bin_dir))
        except BaseException as exc:
            rb_errors.append(exc)
        finally:
            rollback_done.set()

    rb_thread = threading.Thread(target=run_concurrent_rollback)
    rb_thread.start()
    try:
        r2 = dual_layout.replace_domain_runtime(
            v2, "agent-dispatch", runtime_root, bin_dir, retire_predecessor=retired_calls.append,
        )
    finally:
        rb_thread.join(timeout=30)
    monkeypatch.undo()

    assert not rb_errors, rb_errors
    assert len(rb_results) == 1 and rb_results[0].restored_slot == r1.slot_id
    assert retired_calls == [], f"re-selected generation {r1.slot_id} must NOT be retired!"
    assert r2.predecessor_retired is False
    assert r2.predecessor_warning is not None and "active again" in r2.predecessor_warning
    assert dual_layout.read_selection(runtime_root).current_slot == r1.slot_id
    proc1 = _run_host_binstub(bin_dir, "agent-dispatch")
    assert proc1.returncode == 0 and "v1:1.0.0" in proc1.stdout

    # Part B: While slow retire_predecessor drains r1, .runtime-ops.lock is NOT held (hot-path
    # launches + leases proceed immediately), AND a concurrent rollback waits until drain completes!
    drain_entered = threading.Event()
    drain_release = threading.Event()
    events: list[str] = []

    def slow_retire(prev_slot: str) -> None:
        events.append(f"retire-start:{prev_slot}")
        drain_entered.set()
        assert drain_release.wait(timeout=30)
        events.append(f"retire-end:{prev_slot}")

    r3_holder: list[dual_layout.ReplacementResult] = []
    r3_err: list[BaseException] = []

    def run_replace_v3() -> None:
        try:
            r3_holder.append(dual_layout.replace_domain_runtime(
                v3, "agent-dispatch", runtime_root, bin_dir, retire_predecessor=slow_retire,
            ))
        except BaseException as exc:
            r3_err.append(exc)

    rep_thread = threading.Thread(target=run_replace_v3)
    rep_thread.start()
    assert drain_entered.wait(timeout=30)

    # Hot-path lock, lease acquisition, and binstub execution MUST NOT block during draining!
    with dual_layout.runtime_operation_lock(runtime_root, timeout=1.0):
        pass
    active_now = dual_layout.read_selection(runtime_root).current_slot
    assert active_now is not None and active_now.startswith("3.0.0-")
    with dual_layout.acquire_slot_lease(runtime_root, active_now):
        pass
    proc3 = _run_host_binstub(bin_dir, "agent-dispatch")
    assert proc3.returncode == 0 and "v3:3.0.0" in proc3.stdout

    # Launch concurrent rollback while drain is paused -> rollback MUST wait until drain finishes!
    rb2_done = threading.Event()
    rb2_err: list[BaseException] = []

    def run_rb_during_drain() -> None:
        try:
            res = dual_layout.rollback_domain_runtime("agent-dispatch", runtime_root, bin_dir)
            events.append(f"rollback-done:{res.restored_slot}")
        except BaseException as exc:
            rb2_err.append(exc)
        finally:
            rb2_done.set()

    rb2_thread = threading.Thread(target=run_rb_during_drain)
    rb2_thread.start()
    assert not rb2_done.wait(timeout=0.3), "rollback must serialize behind active retirement drain"

    drain_release.set()
    rep_thread.join(timeout=30)
    rb2_thread.join(timeout=30)
    assert not r3_err and not rb2_err
    assert events == [f"retire-start:{r1.slot_id}", f"retire-end:{r1.slot_id}", f"rollback-done:{r1.slot_id}"]
    assert dual_layout.read_selection(runtime_root).current_slot == r1.slot_id


def test_overlapping_local_dependency_closure_reuses_verified_descendant_and_fails_on_drift(
    tmp_path: Path,
) -> None:
    """Round 5 Finding 3: recursive closures containing overlapping directories such as
    libs/helper AND libs/helper/libs/nested MUST verify hash equality, reuse the already-copied
    descendant without FileExistsError, retain it as an install target, and fail closed on drift."""
    from worktree_manager import _dual_layout_deps

    repo = tmp_path / "repo"
    helper = repo / "libs" / "helper"
    nested = helper / "libs" / "nested"

    (nested / "src" / "nested_lib").mkdir(parents=True)
    (nested / "src" / "nested_lib" / "__init__.py").write_text('NESTED = "nested-ok"\n', encoding="utf-8")
    (nested / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "nested-lib"\nversion = "0.1.0"\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/nested_lib"]\n',
        encoding="utf-8",
    )

    (helper / "src" / "helper_lib").mkdir(parents=True)
    (helper / "src" / "helper_lib" / "__init__.py").write_text(
        "import nested_lib\nVALUE = f'helper+{nested_lib.NESTED}'\n",
        encoding="utf-8",
    )
    (helper / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "helper-lib"\nversion = "0.1.0"\n'
        'dependencies = ["nested-lib"]\n'
        '[tool.uv.sources]\nnested-lib = { path = "libs/nested", editable = true }\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/helper_lib"]\n',
        encoding="utf-8",
    )

    app = repo / "apps" / "dispatch"
    (app / "src" / "agent_dispatch").mkdir(parents=True)
    (app / "src" / "agent_dispatch" / "__init__.py").write_text(
        "import helper_lib, nested_lib\n"
        "def main() -> int:\n"
        "    print(f'{helper_lib.VALUE}|{nested_lib.NESTED}')\n"
        "    return 0\n",
        encoding="utf-8",
    )
    (app / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n'
        'dependencies = ["helper-lib", "nested-lib"]\n'
        '[project.scripts]\nagent-dispatch = "agent_dispatch:main"\n'
        '[tool.uv.sources]\n'
        'helper-lib = { path = "../../libs/helper", editable = true }\n'
        'nested-lib = { path = "../../libs/helper/libs/nested", editable = true }\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_dispatch"]\n',
        encoding="utf-8",
    )

    resolved = dual_layout.resolve_domain_source(repo, "agent-dispatch")
    assert resolved is not None
    assert [rel for rel, _ in resolved.local_dependencies] == [
        "libs/helper",
        "libs/helper/libs/nested",
    ]

    # End-to-end install MUST succeed without FileExistsError and execute both libs!
    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    res = dual_layout.replace_domain_runtime(repo, "agent-dispatch", runtime_root, bin_dir)
    assert dual_layout.slot_is_complete(runtime_root, res.slot_id)
    proc = _run_host_binstub(bin_dir, "agent-dispatch")
    assert proc.returncode == 0, proc.stderr
    assert "helper+nested-ok|nested-ok" in proc.stdout

    # Drift check: if the frozen staged child differs from the parent's nested copy, MUST fail closed!
    staging_drift = tmp_path / "staging-drift"
    _dual_layout_fs.copy_ordinary_tree(app, staging_drift)
    staged = _dual_layout_deps.stage_local_dependencies(staging_drift, resolved.local_dependencies)
    staged_map = dict(staged)
    (staged_map["libs/helper/libs/nested"] / "src" / "nested_lib" / "__init__.py").write_text(
        'NESTED = "drifted"\n', encoding="utf-8",
    )
    build_root = tmp_path / "build-drift"
    ctx_primary = build_root / "apps" / "dispatch"
    _dual_layout_fs.copy_ordinary_tree(staging_drift, ctx_primary, ignore_dir_names=_dual_layout_fs.DEFAULT_IGNORE_DIRS | {".local-deps"})
    with pytest.raises(RuntimeError, match="drifted"):
        _dual_layout_deps._materialize_build_closure(build_root, ctx_primary, staged)


def _write_valid_wheel(dest: Path, *, dist_name: str, pkg_name: str, version: str, body: str) -> Path:
    import base64 as _base64
    import hashlib as _hashlib
    import zipfile as _zipfile

    dest.parent.mkdir(parents=True, exist_ok=True)
    dist_info = f"{pkg_name}-{version}.dist-info"
    members = {
        f"{pkg_name}/__init__.py": body.encode("utf-8"),
        f"{dist_info}/METADATA": (
            f"Metadata-Version: 2.1\nName: {dist_name}\nVersion: {version}\n"
        ).encode("utf-8"),
        f"{dist_info}/WHEEL": (
            "Wheel-Version: 1.0\nGenerator: dual-layout-test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        ).encode("utf-8"),
    }
    record_lines: list[str] = []
    for name, payload in members.items():
        digest = _base64.urlsafe_b64encode(_hashlib.sha256(payload).digest()).rstrip(b"=").decode("ascii")
        record_lines.append(f"{name},sha256={digest},{len(payload)}\n")
    record_lines.append(f"{dist_info}/RECORD,,\n")
    members[f"{dist_info}/RECORD"] = "".join(record_lines).encode("utf-8")

    with _zipfile.ZipFile(dest, "w", compression=_zipfile.ZIP_DEFLATED) as zf:
        for name, payload in members.items():
            zf.writestr(name, payload)
    return dest


def test_external_and_standalone_local_wheels_install_via_closed_wheel_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 5 Finding 4: external AND standalone local wheels referenced via tool.uv.sources
    MUST install end-to-end through supported closed-wheel admission (retain_closed_wheel_install)
    without failing dependency-policy validation or silently dropping wheel files."""
    policy = _dual_layout_runtime._load_installer_dependency_policy()
    closed_wheel_calls: list[list[str]] = []
    real_retain_closed = policy.retain_closed_wheel_install

    from contextlib import contextmanager as _cm

    @_cm
    def spy_retain_closed(uv: str, snapshot: Any, *, python: Path, env: dict[str, str] | None = None) -> Any:
        closed_wheel_calls.append(sorted(snapshot.paths.keys()))
        with real_retain_closed(uv, snapshot, python=python, env=env) as tx:
            yield tx

    monkeypatch.setattr(policy, "retain_closed_wheel_install", spy_retain_closed)

    # Part A: External local wheel in repo/vendor/ referenced from repo/apps/dispatch (staged_closure branch).
    repo = tmp_path / "repo"
    whl_name = "demo_wheel-1.2.3-py3-none-any.whl"
    _write_valid_wheel(
        repo / "vendor" / whl_name,
        dist_name="demo-wheel",
        pkg_name="demo_wheel",
        version="1.2.3",
        body='WHEEL_TAG = "closed-wheel-external-ok"\n',
    )
    app = repo / "apps" / "dispatch"
    (app / "src" / "agent_dispatch").mkdir(parents=True)
    (app / "src" / "agent_dispatch" / "__init__.py").write_text(
        "import demo_wheel\n"
        "def main() -> int:\n"
        "    print(demo_wheel.WHEEL_TAG)\n"
        "    return 0\n",
        encoding="utf-8",
    )
    (app / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n'
        'dependencies = ["demo-wheel"]\n'
        '[project.scripts]\nagent-dispatch = "agent_dispatch:main"\n'
        f'[tool.uv.sources]\ndemo-wheel = {{ path = "../../vendor/{whl_name}" }}\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_dispatch"]\n',
        encoding="utf-8",
    )

    runtime_a = tmp_path / "runtime-a" / ".agent-dispatch"
    bin_a = tmp_path / "bin-a"
    res_a = dual_layout.replace_domain_runtime(repo, "agent-dispatch", runtime_a, bin_a)
    assert dual_layout.slot_is_complete(runtime_a, res_a.slot_id)
    assert closed_wheel_calls == [[whl_name]]
    proc_a = _run_host_binstub(bin_a, "agent-dispatch")
    assert proc_a.returncode == 0, proc_a.stderr
    assert "closed-wheel-external-ok" in proc_a.stdout

    # Part B: Internal local wheel inside standalone package (fallback branch, previously filtered out!).
    standalone = tmp_path / "standalone-dispatch"
    _write_valid_wheel(
        standalone / "vendor" / whl_name,
        dist_name="demo-wheel",
        pkg_name="demo_wheel",
        version="1.2.3",
        body='WHEEL_TAG = "closed-wheel-standalone-ok"\n',
    )
    (standalone / "src" / "agent_dispatch").mkdir(parents=True)
    (standalone / "src" / "agent_dispatch" / "__init__.py").write_text(
        "import demo_wheel\n"
        "def main() -> int:\n"
        "    print(demo_wheel.WHEEL_TAG)\n"
        "    return 0\n",
        encoding="utf-8",
    )
    (standalone / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n'
        'dependencies = ["demo-wheel"]\n'
        '[project.scripts]\nagent-dispatch = "agent_dispatch:main"\n'
        f'[tool.uv.sources]\ndemo-wheel = {{ path = "vendor/{whl_name}" }}\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_dispatch"]\n',
        encoding="utf-8",
    )

    runtime_b = tmp_path / "runtime-b" / ".agent-dispatch"
    bin_b = tmp_path / "bin-b"
    res_b = dual_layout.replace_domain_runtime(standalone, "agent-dispatch", runtime_b, bin_b)
    assert res_b.layout == "standalone"
    assert dual_layout.slot_is_complete(runtime_b, res_b.slot_id)
    assert closed_wheel_calls == [[whl_name], [whl_name]]
    proc_b = _run_host_binstub(bin_b, "agent-dispatch")
    assert proc_b.returncode == 0, proc_b.stderr
    assert "closed-wheel-standalone-ok" in proc_b.stdout


def test_legacy_rollback_rejects_broken_cli_or_broken_retained_bootstrap_despite_importable_package(
    tmp_path: Path,
) -> None:
    """Round 5 Finding 5: legacy rollback qualification MUST validate the actual CLI execution
    path (console-script target / __main__ / retained runtime_launcher.py bootstrap), rejecting
    a slot whose __init__.py imports cleanly while its CLI or retained bootstrap is broken."""
    import hashlib as _hashlib
    import json as _json

    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    legacy_slot_id = "1.0.0"
    legacy_slot = runtime_root / "versions" / legacy_slot_id

    v1_src = tmp_path / "legacy-v1-src"
    pkg = _make_package(
        v1_src, "plugins/agent-dispatch", name="agent-dispatch", version="1.0.0", marker="legacy-cli",
    )
    (pkg / "src" / "agent_dispatch" / "__init__.py").write_text("PACKAGE_OK = True\n", encoding="utf-8")
    (pkg / "src" / "agent_dispatch" / "cli.py").write_text(
        'def main() -> int:\n    print("legacy-cli:1.0.0")\n    return 0\n',
        encoding="utf-8",
    )
    (pkg / "src" / "agent_dispatch" / "__main__.py").write_text(
        "from agent_dispatch.cli import main\nif __name__ == '__main__':\n    raise SystemExit(main())\n",
        encoding="utf-8",
    )
    (pkg / "pyproject.toml").write_text(
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n'
        '[project.scripts]\nagent-dispatch = "agent_dispatch.cli:main"\n',
        encoding="utf-8",
    )

    resolved_v1 = dual_layout.resolve_domain_source(v1_src, "agent-dispatch")
    assert resolved_v1 is not None
    _dual_layout_fs.copy_ordinary_tree(resolved_v1.path, legacy_slot)
    _dual_layout_runtime.build_slot_runtime(
        legacy_slot, resolved_v1, "agent-dispatch", _dual_layout_runtime.host_platform(),
    )
    shutil.rmtree(legacy_slot / ".runtime-bootstrap", ignore_errors=True)
    for hook in (legacy_slot / ".venv").rglob("_dual_layout_slot_lease.*"):
        hook.unlink()
    (legacy_slot / "pyproject.toml").unlink()
    payload_hash = _hashlib.sha256(b"legacy-cli-1.0.0").hexdigest()
    legacy_receipt = {
        "version": legacy_slot_id,
        "completed_at": "2026-01-01T00:00:00Z",
        "pid": os.getpid(),
        "payload_hash": payload_hash,
    }
    (legacy_slot / dual_layout.COMPLETE_MARKER).write_text(_json.dumps(legacy_receipt), encoding="utf-8")
    (runtime_root / dual_layout.CURRENT_MARKER).write_text(f"{legacy_slot_id}\n", encoding="utf-8")

    # Upgrade to healthy v2.0.0 so legacy 1.0.0 becomes rollback anchor.
    v2_src = tmp_path / "v2-src"
    _make_package(v2_src, "apps/dispatch", name="agent-dispatch", version="2.0.0", marker="v2")
    r2 = dual_layout.replace_domain_runtime(v2_src, "agent-dispatch", runtime_root, bin_dir)
    assert dual_layout.read_selection(runtime_root).rollback_slot == legacy_slot_id

    installed_pkgs = list((legacy_slot / ".venv").rglob("site-packages/agent_dispatch"))
    assert installed_pkgs, "expected installed agent_dispatch in legacy venv"
    installed_pkg = installed_pkgs[0]

    # Case 1: Break console-script CLI module while leaving __init__.py 100% importable!
    cli_py = installed_pkg / "cli.py"
    orig_cli = cli_py.read_text(encoding="utf-8")
    cli_py.write_text("raise ImportError('broken legacy cli entrypoint')\n", encoding="utf-8")

    # Sanity check: plain `import agent_dispatch` STILL succeeds!
    py_exe = _dual_layout_runtime.legacy_slot_python(legacy_slot)
    assert py_exe is not None
    plain_imp = subprocess.run(
        [str(py_exe), "-I", "-c", "import agent_dispatch; assert agent_dispatch.PACKAGE_OK"],
        capture_output=True, text=True, check=False,
    )
    assert plain_imp.returncode == 0, plain_imp.stderr

    # Rollback MUST REJECT the broken legacy slot and keep r2 active!
    with pytest.raises(RuntimeError, match="Legacy rollback readiness entrypoint probe"):
        dual_layout.rollback_domain_runtime("agent-dispatch", runtime_root, bin_dir)
    assert dual_layout.read_selection(runtime_root).current_slot == r2.slot_id

    # Case 2: Install retained .runtime-bootstrap/runtime_launcher.py, restore cli.py,
    # then break __main__.py while keeping __init__.py importable -> rollback MUST REJECT!
    cli_py.write_text(orig_cli, encoding="utf-8")
    bootstrap_dir = legacy_slot / ".runtime-bootstrap"
    bootstrap_dir.mkdir(exist_ok=True)
    for helper_name in (
        "runtime_launcher.py",
        "versioned_runtime.py",
        "versioned_runtime_leases.py",
        "versioned_runtime_source.py",
        "versioned_runtime_identity.py",
        "versioned_runtime_fingerprint.py",
        "versioned_runtime_construction.py",
        "versioned_runtime_publication.py",
        "versioned_runtime_cache.py",
        "daemon_instance_runtime.pyz",
    ):
        shutil.copyfile(_SCRIPTS_DIR / helper_name, bootstrap_dir / helper_name)

    main_py = installed_pkg / "__main__.py"
    orig_main = main_py.read_text(encoding="utf-8")
    main_py.write_text("from agent_dispatch.missing_module import nope\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="Legacy rollback readiness entrypoint probe"):
        dual_layout.rollback_domain_runtime("agent-dispatch", runtime_root, bin_dir)
    assert dual_layout.read_selection(runtime_root).current_slot == r2.slot_id

    # Case 3: Restore __main__.py, then break retained .runtime-bootstrap/runtime_launcher.py
    # while package & CLI are intact -> rollback MUST REJECT!
    main_py.write_text(orig_main, encoding="utf-8")
    (bootstrap_dir / "runtime_launcher.py").write_text(
        "raise RuntimeError('corrupt retained bootstrap')\n", encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="Legacy rollback readiness entrypoint probe"):
        dual_layout.rollback_domain_runtime("agent-dispatch", runtime_root, bin_dir)
    assert dual_layout.read_selection(runtime_root).current_slot == r2.slot_id

    # Case 4: Restore intact runtime_launcher.py -> rollback SUCCEEDS and executes cleanly!
    shutil.copyfile(_SCRIPTS_DIR / "runtime_launcher.py", bootstrap_dir / "runtime_launcher.py")
    rolled = dual_layout.rollback_domain_runtime("agent-dispatch", runtime_root, bin_dir)
    assert rolled.restored_slot == legacy_slot_id
    proc = _run_host_binstub(bin_dir, "agent-dispatch")
    assert proc.returncode == 0, proc.stderr
    assert "legacy-cli:1.0.0" in proc.stdout


# ── Review Round 6 regressions (Findings 1–5) ────────────────────────────


def _write_valid_wheel_with_metadata(
    dest: Path,
    *,
    dist_name: str,
    pkg_name: str,
    version: str,
    body: str,
    provides_extras: tuple[str, ...] = (),
    requires_dist: tuple[str, ...] = (),
) -> Path:
    import base64 as _base64
    import hashlib as _hashlib
    import zipfile as _zipfile

    dest.parent.mkdir(parents=True, exist_ok=True)
    dist_info = f"{pkg_name}-{version}.dist-info"
    meta_lines = [
        "Metadata-Version: 2.1",
        f"Name: {dist_name}",
        f"Version: {version}",
        *(f"Provides-Extra: {extra}" for extra in provides_extras),
        *(f"Requires-Dist: {req}" for req in requires_dist),
    ]
    members = {
        f"{pkg_name}/__init__.py": body.encode("utf-8"),
        f"{dist_info}/METADATA": ("\n".join(meta_lines) + "\n").encode("utf-8"),
        f"{dist_info}/WHEEL": (
            "Wheel-Version: 1.0\nGenerator: dual-layout-test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        ).encode("utf-8"),
    }
    record_lines: list[str] = []
    for name, payload in members.items():
        digest = _base64.urlsafe_b64encode(_hashlib.sha256(payload).digest()).rstrip(b"=").decode("ascii")
        record_lines.append(f"{name},sha256={digest},{len(payload)}\n")
    record_lines.append(f"{dist_info}/RECORD,,\n")
    members[f"{dist_info}/RECORD"] = "".join(record_lines).encode("utf-8")

    with _zipfile.ZipFile(dest, "w", compression=_zipfile.ZIP_DEFLATED) as zf:
        for name, payload in members.items():
            zf.writestr(name, payload)
    return dest


def test_local_wheel_preserves_version_constraints_extras_markers_and_package_metadata(
    tmp_path: Path,
) -> None:
    """Round 6 Finding 1: local wheel installs MUST validate PEP 440 version constraints,
    requested extras, and PEP 508 markers fail-closed, install extra-gated dependencies,
    and preserve the built package's original Requires-Dist metadata."""
    import json as _json

    # Part A: constrained version mismatch (helper[feature]>=2 vs wheel 1.0.0) MUST fail closed!
    repo_mismatch = tmp_path / "repo-mismatch"
    whl_v1 = "helper_wheel-1.0.0-py3-none-any.whl"
    _write_valid_wheel_with_metadata(
        repo_mismatch / "vendor" / whl_v1,
        dist_name="helper-wheel",
        pkg_name="helper_wheel",
        version="1.0.0",
        body='TAG = "v1"\n',
        provides_extras=("feature",),
    )
    app_mismatch = repo_mismatch / "apps" / "dispatch"
    (app_mismatch / "src" / "agent_dispatch").mkdir(parents=True)
    (app_mismatch / "src" / "agent_dispatch" / "__init__.py").write_text(
        "def main() -> int:\n    return 0\n", encoding="utf-8",
    )
    (app_mismatch / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n'
        'dependencies = ["helper-wheel[feature]>=2"]\n'
        '[project.scripts]\nagent-dispatch = "agent_dispatch:main"\n'
        f'[tool.uv.sources]\nhelper-wheel = {{ path = "../../vendor/{whl_v1}" }}\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_dispatch"]\n',
        encoding="utf-8",
    )
    rt_mismatch = tmp_path / "rt-mismatch" / ".agent-dispatch"
    bin_mismatch = tmp_path / "bin-mismatch"
    with pytest.raises(RuntimeError, match="does not satisfy requirement"):
        dual_layout.replace_domain_runtime(repo_mismatch, "agent-dispatch", rt_mismatch, bin_mismatch)
    assert dual_layout.read_selection(rt_mismatch).current_slot is None

    # Part B: unknown requested extra (helper-wheel[missing]>=2 vs wheel without 'missing') MUST fail closed!
    repo_bad_extra = tmp_path / "repo-bad-extra"
    whl_v2 = "helper_wheel-2.0.0-py3-none-any.whl"
    _write_valid_wheel_with_metadata(
        repo_bad_extra / "vendor" / whl_v2,
        dist_name="helper-wheel",
        pkg_name="helper_wheel",
        version="2.0.0",
        body='TAG = "v2"\n',
        provides_extras=("feature",),
    )
    app_bad_extra = repo_bad_extra / "apps" / "dispatch"
    (app_bad_extra / "src" / "agent_dispatch").mkdir(parents=True)
    (app_bad_extra / "src" / "agent_dispatch" / "__init__.py").write_text(
        "def main() -> int:\n    return 0\n", encoding="utf-8",
    )
    (app_bad_extra / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n'
        'dependencies = ["helper-wheel[missing]>=2"]\n'
        '[project.scripts]\nagent-dispatch = "agent_dispatch:main"\n'
        f'[tool.uv.sources]\nhelper-wheel = {{ path = "../../vendor/{whl_v2}" }}\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_dispatch"]\n',
        encoding="utf-8",
    )
    rt_bad_extra = tmp_path / "rt-bad-extra" / ".agent-dispatch"
    bin_bad_extra = tmp_path / "bin-bad-extra"
    with pytest.raises(RuntimeError, match="does not provide requested extra"):
        dual_layout.replace_domain_runtime(repo_bad_extra, "agent-dispatch", rt_bad_extra, bin_bad_extra)

    # Part C: compatible wheel with requested extra installs extra-gated dependency, honors
    # marker-false wheel requirements without installing dead wheels, and preserves METADATA!
    repo_ok = tmp_path / "repo-ok"
    extra_whl = "feature_extra_lib-1.2.0-py3-none-any.whl"
    dead_whl = "dead_os_wheel-1.0.0-py3-none-any.whl"
    _write_valid_wheel_with_metadata(
        repo_ok / "vendor" / extra_whl,
        dist_name="feature-extra-lib",
        pkg_name="feature_extra_lib",
        version="1.2.0",
        body='EXTRA_VALUE = "extra-gated-installed"\n',
    )
    _write_valid_wheel_with_metadata(
        repo_ok / "vendor" / dead_whl,
        dist_name="dead-os-wheel",
        pkg_name="dead_os_wheel",
        version="1.0.0",
        body='DEAD = True\n',
    )
    _write_valid_wheel_with_metadata(
        repo_ok / "vendor" / whl_v2,
        dist_name="helper-wheel",
        pkg_name="helper_wheel",
        version="2.0.0",
        body='TAG = "helper-v2"\n',
        provides_extras=("feature",),
        requires_dist=('feature-extra-lib>=1.0; extra == "feature"',),
    )
    app_ok = repo_ok / "apps" / "dispatch"
    (app_ok / "src" / "agent_dispatch").mkdir(parents=True)
    (app_ok / "src" / "agent_dispatch" / "__init__.py").write_text(
        "import importlib.metadata, json\n"
        "import helper_wheel, feature_extra_lib\n"
        "def main() -> int:\n"
        "    reqs = importlib.metadata.requires('agent-dispatch') or []\n"
        "    try:\n"
        "        import dead_os_wheel  # noqa: F401\n"
        "        dead_present = True\n"
        "    except ModuleNotFoundError:\n"
        "        dead_present = False\n"
        "    print(json.dumps({'tag': helper_wheel.TAG, 'extra': feature_extra_lib.EXTRA_VALUE, 'reqs': reqs, 'dead': dead_present}))\n"
        "    return 0\n",
        encoding="utf-8",
    )
    (app_ok / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n'
        'dependencies = [\n'
        '    "helper-wheel[feature]>=2",\n'
        '    "dead-os-wheel>=9; sys_platform == \'nonexistent_os\'",\n'
        ']\n'
        '[project.scripts]\nagent-dispatch = "agent_dispatch:main"\n'
        '[tool.uv.sources]\n'
        f'helper-wheel = {{ path = "../../vendor/{whl_v2}" }}\n'
        f'feature-extra-lib = {{ path = "../../vendor/{extra_whl}" }}\n'
        f'dead-os-wheel = {{ path = "../../vendor/{dead_whl}" }}\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_dispatch"]\n',
        encoding="utf-8",
    )

    rt_ok = tmp_path / "rt-ok" / ".agent-dispatch"
    bin_ok = tmp_path / "bin-ok"
    res_ok = dual_layout.replace_domain_runtime(repo_ok, "agent-dispatch", rt_ok, bin_ok)
    assert dual_layout.slot_is_complete(rt_ok, res_ok.slot_id)
    proc = _run_host_binstub(bin_ok, "agent-dispatch")
    assert proc.returncode == 0, proc.stderr
    payload = _json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["tag"] == "helper-v2"
    assert payload["extra"] == "extra-gated-installed"
    assert payload["dead"] is False
    assert "helper-wheel[feature]>=2" in payload["reqs"]
    assert "dead-os-wheel>=9; sys_platform == 'nonexistent_os'" in payload["reqs"]


def test_stage_lock_acquired_under_runtime_operation_lock_prevents_prune_unlink_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 6 Finding 2: stage lock acquisition MUST happen under runtime_operation_lock so a
    concurrent prune cannot probe+unlink the new lock file before acquisition, while copying
    and building stay outside runtime_operation_lock."""
    from single_instance_lease import OperationLock, OperationLockedError

    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    src = tmp_path / "src"
    _make_package(src, "apps/dispatch", name="agent-dispatch", version="1.0.0", marker="stage-race")

    real_acquire_stage_lock = _dual_layout_fs.acquire_stage_lock
    real_builder = _dual_layout_runtime.build_slot_runtime
    ops_lock_path = runtime_root.resolve() / _dual_layout_runtime.OPS_LOCK_NAME

    race_started = threading.Event()
    prune_done = threading.Event()
    prune_results: list[dual_layout.CleanupResult] = []
    prune_errors: list[BaseException] = []
    stage_lock_file_holder: list[Path] = []
    stage_name_holder: list[str] = []

    def racing_prune() -> None:
        try:
            assert race_started.wait(timeout=30)
            prune_results.append(dual_layout.prune_retired_slots(runtime_root))
        except BaseException as exc:
            prune_errors.append(exc)
        finally:
            prune_done.set()

    prune_thread = threading.Thread(target=racing_prune)
    prune_thread.start()

    def instrumented_acquire_stage_lock(staging_root: Path, stage_name: str) -> Any:
        # 1. Verify runtime_operation_lock IS currently held when acquiring stage lock!
        probe = OperationLock(ops_lock_path)
        with pytest.raises(OperationLockedError):
            probe.acquire()
        # 2. Pre-create the lock file BEFORE locking it and launch concurrent prune!
        lock_file = staging_root.resolve() / f"{stage_name}.lock"
        lock_file.touch()
        stage_lock_file_holder.append(lock_file)
        stage_name_holder.append(stage_name)
        race_started.set()
        # Concurrent prune MUST stay blocked on runtime_operation_lock (cannot probe or unlink yet).
        assert not prune_done.wait(timeout=0.2), "prune raced ahead of runtime_operation_lock!"
        assert lock_file.exists(), "stage lock file was unlinked before acquisition!"
        return real_acquire_stage_lock(staging_root, stage_name)

    def checking_builder(
        staging: Path, resolved: dual_layout.DualLayoutSource, command: str, plat: dual_layout.PlatformKind,
    ) -> dual_layout.BuiltRuntime:
        # Copying/building MUST run OUTSIDE runtime_operation_lock!
        with dual_layout.runtime_operation_lock(runtime_root, timeout=1.0):
            pass
        # Wait for the racing prune to finish and verify it did NOT unlink our active stage lock!
        assert prune_done.wait(timeout=30), "racing prune did not finish after ops lock released"
        assert stage_lock_file_holder and stage_lock_file_holder[0].exists()
        # A subsequent prune while building MUST retain our active staging directory!
        second_prune = dual_layout.prune_retired_slots(runtime_root)
        assert stage_name_holder[0] in second_prune.retained
        assert staging.is_dir()
        return real_builder(staging, resolved, command, plat)

    monkeypatch.setattr(dual_layout, "acquire_stage_lock", instrumented_acquire_stage_lock)
    try:
        res = dual_layout.replace_domain_runtime(
            src, "agent-dispatch", runtime_root, bin_dir, runtime_builder=checking_builder,
        )
    finally:
        prune_thread.join(timeout=30)
    monkeypatch.undo()

    assert not prune_errors, prune_errors
    assert len(prune_results) == 1
    assert dual_layout.slot_is_complete(runtime_root, res.slot_id)


def test_surviving_direct_python_m_child_holds_independent_slot_lease_across_upgrades_and_prune(
    tmp_path: Path,
) -> None:
    """Round 6 Finding 3: a direct self-spawned `[slot_python, '-m', 'agent_dispatch', ...]`
    worker bypassing both keeper-aware launchers MUST hold its own independent slot lease,
    surviving two subsequent upgrades and prune_retired_slots(), and be pruned cleanly once
    the worker exits."""
    import time as _time

    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    gate = tmp_path / "gate"
    gate.mkdir()
    ready_file = gate / "ready.pid"
    release_file = gate / "release"
    done_file = gate / "done.txt"

    v1, v2, v3 = tmp_path / "v1", tmp_path / "v2", tmp_path / "v3"
    pkg1 = _make_package(v1, "apps/dispatch", name="agent-dispatch", version="1.0.0", marker="v1")
    (pkg1 / "src" / "agent_dispatch" / "__main__.py").write_text(
        "import os, time\nfrom pathlib import Path\n"
        f"READY = Path({str(ready_file)!r})\n"
        f"RELEASE = Path({str(release_file)!r})\n"
        f"DONE = Path({str(done_file)!r})\n"
        "READY.write_text(str(os.getpid()), encoding='utf-8')\n"
        "deadline = time.monotonic() + 120.0\n"
        "while not RELEASE.exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.05)\n"
        "assert Path(__file__).is_file(), 'direct child slot deleted while running'\n"
        "DONE.write_text('direct-child-survived', encoding='utf-8')\n",
        encoding="utf-8",
    )
    _make_package(v2, "apps/dispatch", name="agent-dispatch", version="2.0.0", marker="v2")
    _make_package(v3, "apps/dispatch", name="agent-dispatch", version="3.0.0", marker="v3")

    r1 = dual_layout.replace_domain_runtime(v1, "agent-dispatch", runtime_root, bin_dir)
    slot1_receipt = dual_layout.read_slot_receipt(r1.slot)
    assert slot1_receipt is not None
    slot1_python = r1.slot / str(slot1_receipt["python_relpath"])
    assert slot1_python.is_file()

    # Launch direct `[slot_python, '-m', 'agent_dispatch']` child bypassing BOTH launchers!
    from worktree_manager import _dual_layout_deps

    child = subprocess.Popen(
        [str(slot1_python), "-m", "agent_dispatch"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_dual_layout_deps.clean_subprocess_env(),
    )
    try:
        deadline = _time.monotonic() + 30.0
        while not ready_file.exists() and _time.monotonic() < deadline:
            assert child.poll() is None, f"direct child exited early: {child.communicate()}"
            _time.sleep(0.05)
        assert ready_file.exists(), "direct child did not reach ready gate"
        child_pid = int(ready_file.read_text(encoding="utf-8").strip())
        assert child_pid > 0
        # Confirm the direct child acquired an independent locked lease for r1.slot_id with its own PID!
        live_slots = _dual_layout_fs.live_leased_slots(runtime_root, leases_dir_name=dual_layout.LEASES_DIR)
        assert r1.slot_id in live_slots
        lease_files = list((runtime_root / dual_layout.LEASES_DIR).glob(f"{r1.slot_id}-pid-{child_pid}-*.lease"))
        assert lease_files, "expected auto-lease file created by direct python -m child"

        # Upgrade twice so BOTH current_slot (v3) and rollback_slot (v2) move past v1!
        r2 = dual_layout.replace_domain_runtime(v2, "agent-dispatch", runtime_root, bin_dir)
        r3 = dual_layout.replace_domain_runtime(v3, "agent-dispatch", runtime_root, bin_dir)
        sel = dual_layout.read_selection(runtime_root)
        assert sel.current_slot == r3.slot_id
        assert sel.rollback_slot == r2.slot_id

        # Prune while direct child is still running -> v1 MUST be preserved!
        cleaned_live = dual_layout.prune_retired_slots(runtime_root)
        assert r1.slot_id in cleaned_live.retained
        assert r1.slot_id not in cleaned_live.removed
        assert r1.slot.is_dir()

        # Release child and verify clean exit with intact files.
        release_file.write_text("go\n", encoding="utf-8")
        out, err = child.communicate(timeout=30)
        assert child.returncode == 0, f"stdout={out!r} stderr={err!r}"
        assert done_file.read_text(encoding="utf-8") == "direct-child-survived"
    finally:
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=10)

    # After direct child exits, v1 MUST be pruned cleanly with no lingering lease!
    cleaned_after = dual_layout.prune_retired_slots(runtime_root)
    assert r1.slot_id in cleaned_after.removed
    assert not r1.slot.exists()
    leases_dir = runtime_root / dual_layout.LEASES_DIR
    if leases_dir.is_dir():
        assert not [p for p in leases_dir.iterdir() if p.name.startswith(f"{r1.slot_id}-")]


def test_posix_binstub_shell_quotes_dollar_backtick_and_space_paths_without_expansion(
    tmp_path: Path,
) -> None:
    """Round 6 Finding 4: POSIX PATH shims MUST emit shlex-quoted literal assignments
    separately from the env override so `$fleet`, backticks, quotes, and spaces never expand
    under `set -euo pipefail`, and attribution/repair MUST still recognize them."""
    import shlex as _shlex

    runtime_root = tmp_path / "opt" / "$fleet" / "dir `id` space" / "O'Brien" / ".agent-dispatch"
    fake_py = tmp_path / "py $unset_var" / "O'Brien" / "python3"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    stubs = dual_layout.render_domain_binstubs(
        "agent-dispatch", runtime_root, platform_name="linux", launcher_python=fake_py,
    )
    sh_text = stubs["agent-dispatch"]
    assert f"default_root={_shlex.quote(runtime_root.as_posix())}\n" in sh_text
    assert 'root="${AGENT_DISPATCH_ROOT:-$default_root}"\n' in sh_text
    assert f"py={_shlex.quote(fake_py.as_posix())}\n" in sh_text
    assert f'root="${{AGENT_DISPATCH_ROOT:-{runtime_root.as_posix()}}}"' not in sh_text
    assert f'py="{fake_py.as_posix()}"' not in sh_text

    stub_path = bin_dir / "agent-dispatch"
    stub_path.write_text(sh_text, encoding="utf-8")
    assert dual_layout.is_attributable_binstub(
        stub_path, command="agent-dispatch", runtime_root=runtime_root,
    )
    assert not dual_layout.is_attributable_binstub(
        stub_path, command="agent-dispatch", runtime_root=tmp_path / "other",
    )

    # On POSIX hosts with bash, evaluate the assignment lines under `set -euo pipefail`
    # with `fleet` and `unset_var` unset to prove zero shell expansion occurs!
    if os.name != "nt" and shutil.which("bash"):
        assign_lines = "\n".join(sh_text.splitlines()[1:6])
        probe = subprocess.run(
            [
                "bash", "-c",
                f"unset AGENT_DISPATCH_ROOT fleet unset_var\n{assign_lines}\nprintf '%s\\n%s\\n' \"$root\" \"$py\"",
            ],
            capture_output=True, text=True, check=False,
        )
        assert probe.returncode == 0, probe.stderr
        out_lines = probe.stdout.splitlines()
        assert out_lines == [runtime_root.as_posix(), fake_py.as_posix()]


def test_powershell_binstub_escapes_single_quotes_for_execution_and_attribution(
    tmp_path: Path,
) -> None:
    """Round 6 Finding 5: PowerShell `.ps1` shims MUST double embedded single quotes (`'` -> `''`)
    in both `$root` and `$py`, decode them during attribution/repair, and execute cleanly on Windows."""
    user_dir = tmp_path / "Users" / "O'Brien"
    runtime_root = user_dir / ".agent-dispatch"
    bin_dir = user_dir / "bin"
    fake_py = user_dir / "python" / "python.exe"

    # 1. Verify quoting and attribution for single quotes in BOTH $root and $py.
    stubs = dual_layout.render_domain_binstubs(
        "agent-dispatch", runtime_root, platform_name="win32", launcher_python=fake_py,
    )
    ps1_text = stubs["agent-dispatch.ps1"]
    assert "O''Brien" in ps1_text
    assert str(runtime_root).replace("/", "\\").replace("'", "''") in ps1_text
    assert str(fake_py).replace("/", "\\").replace("'", "''") in ps1_text

    bin_dir.mkdir(parents=True)
    ps1_path = bin_dir / "agent-dispatch.ps1"
    ps1_path.write_text(ps1_text, encoding="utf-8")
    assert dual_layout.is_attributable_binstub(
        ps1_path, command="agent-dispatch", runtime_root=runtime_root,
    )
    assert not dual_layout.is_attributable_binstub(
        ps1_path, command="agent-dispatch", runtime_root=tmp_path / "Users" / "Other" / ".agent-dispatch",
    )

    # 2. Full install + repair under `O'Brien` runtime root and bin dir!
    src = tmp_path / "src"
    _make_package(src, "apps/dispatch", name="agent-dispatch", version="1.0.0", marker="obrien-ok")
    res = dual_layout.replace_domain_runtime(
        src, "agent-dispatch", runtime_root, bin_dir, platform_name="win32",
    )
    assert dual_layout.slot_is_complete(runtime_root, res.slot_id)
    repaired = dual_layout.repair_domain_binstubs(
        "agent-dispatch", runtime_root, bin_dir, platform_name="win32",
    )
    assert ps1_path in repaired

    # 3. On Windows, execute the generated `.ps1` shim live via PowerShell!
    if os.name == "nt":
        pwsh = shutil.which("pwsh") or shutil.which("powershell")
        assert pwsh is not None
        proc = subprocess.run(
            [pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps1_path)],
            capture_output=True, text=True, timeout=60, check=False,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
        assert "obrien-ok:1.0.0" in proc.stdout


def test_prune_honors_inactive_dev_claim_selected_generation_and_previous_version(
    tmp_path: Path,
) -> None:
    """Round 7 Finding 2: pruning MUST preserve dev-claim.json selected_generation,
    previous_version, and dev slots even when inactive and superseded by newer current/rollback."""
    import json as _json

    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"

    v1 = tmp_path / "v1"
    _make_package(v1, "apps/dispatch", name="agent-dispatch", version="1.0.0", marker="v1")
    r1 = dual_layout.replace_domain_runtime(v1, "agent-dispatch", runtime_root, bin_dir)

    v2 = tmp_path / "v2"
    _make_package(v2, "apps/dispatch", name="agent-dispatch", version="2.0.0", marker="v2")
    r2 = dual_layout.replace_domain_runtime(v2, "agent-dispatch", runtime_root, bin_dir)

    v3 = tmp_path / "v3"
    _make_package(v3, "apps/dispatch", name="agent-dispatch", version="3.0.0", marker="v3")
    r3 = dual_layout.replace_domain_runtime(v3, "agent-dispatch", runtime_root, bin_dir)

    assert dual_layout.read_selection(runtime_root).current_slot == r3.slot_id
    assert dual_layout.read_selection(runtime_root).rollback_slot == r2.slot_id

    dev_gen = "dev-0123456789abcdef0123456789abcdef"
    (runtime_root / "versions" / dev_gen).mkdir(parents=True)
    (runtime_root / "versions" / "dev").mkdir(parents=True)
    orphan = runtime_root / "versions" / "0.5.0"
    orphan.mkdir(parents=True)

    # Inactive (no live process, no lease) dev-claim.json pinning dev_gen and r1.slot_id.
    claim_path = runtime_root / "dev-claim.json"
    claim_path.write_text(
        _json.dumps({
            "schema": "copilot-extensions.dev-slot-claim",
            "version": 1,
            "owner": "worktree:feature-branch",
            "host": "test-host",
            "pid": 999999,
            "claimed_at": "2026-01-01T00:00:00Z",
            "selected_generation": dev_gen,
            "previous_version": r1.slot_id,
        }),
        encoding="utf-8",
    )

    cleanup = dual_layout.prune_retired_slots(runtime_root)
    assert "0.5.0" in cleanup.removed
    assert not orphan.exists()
    assert (runtime_root / "versions" / dev_gen).is_dir()
    assert (runtime_root / "versions" / r1.slot_id).is_dir()
    assert (runtime_root / "versions" / "dev").is_dir()
    assert dev_gen in cleanup.retained
    assert r1.slot_id in cleanup.retained
    assert "dev" in cleanup.retained

    # Malformed dev-claim.json MUST fail closed rather than silently deleting slots.
    (runtime_root / "versions" / "0.6.0").mkdir(parents=True)
    claim_path.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ValueError):
        dual_layout.prune_retired_slots(runtime_root)
    assert (runtime_root / "versions" / "0.6.0").is_dir()


def test_admit_repair_engine_source_returns_root_and_rejects_mid_construction_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 7 Finding 3: runtime_install_selection.admit_repair_engine_source returns the
    validated dual-layout checkout root and rejects mid-construction source drift."""
    monkeypatch.syspath_prepend(str(_SCRIPTS_DIR))
    import runtime_install_selection

    checkout = tmp_path / "checkout"
    payload = checkout / "worktree-manager"
    payload.mkdir(parents=True)
    _make_package(
        checkout, "plugins/agent-worktrees", name="agent-worktrees", version="1.0.0", marker="plugin",
    )
    root, resolved = runtime_install_selection.admit_repair_engine_source(payload)
    assert root == checkout
    assert resolved[0] is not None and getattr(resolved[0], "layout") == "plugin"

    # Re-admitting with the same state succeeds.
    root2, _ = runtime_install_selection.admit_repair_engine_source(payload, expected=resolved)
    assert root2 == checkout

    # Adding apps/worktrees mid-construction changes the resolved source and MUST fail closed.
    _make_package(checkout, "apps/worktrees", name="agent-worktrees", version="2.0.0", marker="app")
    with pytest.raises(RuntimeError, match="repair engine source changed during construction"):
        runtime_install_selection.admit_repair_engine_source(payload, expected=resolved)


def test_mixed_in_tree_wheel_and_external_local_dep_install_via_governed_closure(
    tmp_path: Path,
) -> None:
    """Round 7 Finding 4: an app referencing BOTH an in-tree wheel (vendor/*.whl) AND an
    external local dependency (../../libs/shared) MUST discover and install both cleanly."""
    repo = tmp_path / "repo"

    shared = repo / "libs" / "shared-lib"
    (shared / "src" / "shared_lib").mkdir(parents=True)
    (shared / "src" / "shared_lib" / "__init__.py").write_text('SHARED_TAG = "ext-ok"\n', encoding="utf-8")
    (shared / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "shared-lib"\nversion = "0.1.0"\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/shared_lib"]\n',
        encoding="utf-8",
    )

    app = repo / "apps" / "dispatch"
    whl_name = "helper_wheel-1.0.0-py3-none-any.whl"
    _write_valid_wheel_with_metadata(
        app / "vendor" / whl_name,
        dist_name="helper-wheel",
        pkg_name="helper_wheel",
        version="1.0.0",
        body='WHEEL_TAG = "in-tree-ok"\n',
    )
    (app / "src" / "agent_dispatch").mkdir(parents=True)
    (app / "src" / "agent_dispatch" / "__init__.py").write_text(
        "import helper_wheel\nimport shared_lib\n"
        "def main() -> int:\n"
        '    print(f"{helper_wheel.WHEEL_TAG}+{shared_lib.SHARED_TAG}")\n'
        "    return 0\n",
        encoding="utf-8",
    )
    (app / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n'
        'dependencies = ["helper-wheel>=1.0", "shared-lib>=0.1"]\n'
        '[project.scripts]\nagent-dispatch = "agent_dispatch:main"\n'
        "[tool.uv.sources]\n"
        f'helper-wheel = {{ path = "vendor/{whl_name}" }}\n'
        'shared-lib = { path = "../../libs/shared-lib", editable = true }\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_dispatch"]\n',
        encoding="utf-8",
    )

    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    res = dual_layout.replace_domain_runtime(repo, "agent-dispatch", runtime_root, bin_dir)
    assert dual_layout.slot_is_complete(runtime_root, res.slot_id)

    receipt = dual_layout.read_slot_receipt(res.slot)
    assert receipt is not None
    proc = subprocess.run(
        [str(res.slot / str(receipt["python_relpath"])), "-I", str(res.slot / str(receipt["runner_relpath"]))],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "in-tree-ok+ext-ok" in proc.stdout


def test_readiness_probe_validates_unconditional_system_exit_main_without_executing_cli(
    tmp_path: Path,
) -> None:
    """Round 7 Finding 5: packages without [project.scripts] whose __main__.py unconditionally
    runs `raise SystemExit(main())` MUST pass readiness without executing the CLI body."""
    sentinel = tmp_path / "cli-ran.sentinel"
    src = tmp_path / "src"
    pkg = src / "apps" / "dispatch"
    (pkg / "src" / "agent_dispatch").mkdir(parents=True)
    (pkg / "src" / "agent_dispatch" / "__init__.py").write_text(
        "from pathlib import Path\n"
        "def main() -> int:\n"
        f"    Path({str(sentinel)!r}).write_text('EXECUTED', encoding='utf-8')\n"
        '    print("cli-executed")\n'
        "    return 0\n",
        encoding="utf-8",
    )
    (pkg / "src" / "agent_dispatch" / "__main__.py").write_text(
        "from . import main\n"
        "raise SystemExit(main())\n",
        encoding="utf-8",
    )
    (pkg / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_dispatch"]\n',
        encoding="utf-8",
    )

    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    res = dual_layout.replace_domain_runtime(src, "agent-dispatch", runtime_root, bin_dir)
    assert dual_layout.slot_is_complete(runtime_root, res.slot_id)
    # Readiness probe MUST NOT have executed the CLI body!
    assert not sentinel.exists()

    # Running the slot entrypoint DOES execute __main__.py cleanly.
    receipt = dual_layout.read_slot_receipt(res.slot)
    assert receipt is not None
    proc = subprocess.run(
        [str(res.slot / str(receipt["python_relpath"])), "-I", str(res.slot / str(receipt["runner_relpath"]))],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "cli-executed" in proc.stdout
    assert sentinel.read_text(encoding="utf-8") == "EXECUTED"

    # Broken import inside __main__.py MUST still fail readiness.
    broken = tmp_path / "broken"
    bpkg = broken / "apps" / "dispatch"
    (bpkg / "src" / "agent_dispatch").mkdir(parents=True)
    (bpkg / "src" / "agent_dispatch" / "__init__.py").write_text("OK = True\n", encoding="utf-8")
    (bpkg / "src" / "agent_dispatch" / "__main__.py").write_text(
        "from .nonexistent_cli import main\nraise SystemExit(main())\n", encoding="utf-8",
    )
    (bpkg / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-dispatch"\nversion = "2.0.0"\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_dispatch"]\n',
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="Readiness entrypoint probe failed"):
        dual_layout.replace_domain_runtime(broken, "agent-dispatch", runtime_root, bin_dir)


def test_inactive_platform_marker_wheel_preserves_requirement_for_index_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 7 Finding 6: when a local wheel source has an inactive platform marker for the
    current environment, its requirement MUST stay in resolver inputs for index fallback."""
    from worktree_manager import _dual_layout_deps

    inactive_marker = "sys_platform == 'linux'" if sys.platform == "win32" else "sys_platform == 'win32'"
    dist_name = "round7-inactive-helper-wheel"
    pkg_name = "round7_inactive_helper_wheel"
    repo = tmp_path / "repo"
    app = repo / "apps" / "dispatch"
    whl_local = f"{pkg_name}-1.0.0-py3-none-any.whl"
    _write_valid_wheel_with_metadata(
        app / "vendor" / whl_local,
        dist_name=dist_name,
        pkg_name=pkg_name,
        version="1.0.0",
        body='TAG = "inactive-local-1.0.0"\n',
    )
    (app / "src" / "agent_dispatch").mkdir(parents=True)
    (app / "src" / "agent_dispatch" / "__init__.py").write_text(
        f"import {pkg_name}\n"
        "def main() -> int:\n"
        f'    print(f"fallback:{{{pkg_name}.TAG}}")\n'
        "    return 0\n",
        encoding="utf-8",
    )
    (app / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n'
        f'dependencies = ["{dist_name}>=1"]\n'
        '[project.scripts]\nagent-dispatch = "agent_dispatch:main"\n'
        "[tool.uv.sources]\n"
        f'{dist_name} = {{ path = "vendor/{whl_local}", marker = "{inactive_marker}" }}\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_dispatch"]\n',
        encoding="utf-8",
    )

    # Part A: Without any fallback index providing dist_name, install MUST fail specifically
    # trying to resolve dist_name (proving it was NOT dropped from resolver inputs!).
    monkeypatch.setenv("DUAL_LAYOUT_OFFLINE", "1")
    with pytest.raises(RuntimeError, match=dist_name):
        dual_layout.replace_domain_runtime(
            repo, "agent-dispatch", tmp_path / "rt-fail" / ".agent-dispatch", tmp_path / "bin-fail",
        )
    monkeypatch.delenv("DUAL_LAYOUT_OFFLINE", raising=False)

    # Part B: Simulate index fallback wheelhouse providing dist_name==1.5.0 while inspecting
    # the rewritten build-context pyproject.toml passed to policy.run_uv_install.
    fallback_dir = tmp_path / "fallback-index"
    _write_valid_wheel_with_metadata(
        fallback_dir / f"{pkg_name}-1.5.0-py3-none-any.whl",
        dist_name=dist_name,
        pkg_name=pkg_name,
        version="1.5.0",
        body='TAG = "fallback-index-1.5.0"\n',
    )
    real_policy = _dual_layout_deps.load_installer_dependency_policy()
    observed_manifest: dict[str, Any] = {}

    class _FallbackPolicyProxy:
        def __getattr__(self, name: str) -> Any:
            return getattr(real_policy, name)

        def run_uv_install(self, uv: str, args: list[str], **kwargs: Any) -> Any:
            cwd = Path(kwargs["cwd"])
            observed_manifest.update(tomllib.loads((cwd / "pyproject.toml").read_text(encoding="utf-8")))
            return subprocess.run(
                [uv, "pip", "install", "--find-links", str(fallback_dir), *args],
                env=kwargs.get("env"),
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=300,
                check=False,
            )

    monkeypatch.setattr(_dual_layout_deps, "load_installer_dependency_policy", lambda: _FallbackPolicyProxy())
    rt_ok = tmp_path / "rt-ok" / ".agent-dispatch"
    bin_ok = tmp_path / "bin-ok"
    res = dual_layout.replace_domain_runtime(repo, "agent-dispatch", rt_ok, bin_ok)
    assert dual_layout.slot_is_complete(rt_ok, res.slot_id)
    assert f"{dist_name}>=1" in observed_manifest.get("project", {}).get("dependencies", [])
    assert dist_name not in observed_manifest.get("tool", {}).get("uv", {}).get("sources", {})

    receipt = dual_layout.read_slot_receipt(res.slot)
    assert receipt is not None
    proc = subprocess.run(
        [str(res.slot / str(receipt["python_relpath"])), "-I", str(res.slot / str(receipt["runner_relpath"]))],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "fallback:fallback-index-1.5.0" in proc.stdout


def test_platform_split_wheels_install_active_marker_and_reject_simultaneous_conflict(
    tmp_path: Path,
) -> None:
    """Mutually exclusive platform wheels for the same distribution in [tool.uv.sources]
    MUST install the active platform's wheel cleanly, while simultaneously active wheels
    for the same distribution MUST still fail closed."""
    dist_name = "round8-platform-wheel"
    pkg_name = "round8_platform_wheel"
    active_marker = "sys_platform == 'win32'" if sys.platform == "win32" else "sys_platform == 'linux'"
    inactive_marker = "sys_platform == 'linux'" if sys.platform == "win32" else "sys_platform == 'win32'"

    repo = tmp_path / "repo-split"
    app = repo / "apps" / "dispatch"
    whl_win = f"{pkg_name}-1.0.0-py3-none-any.whl"
    whl_lin = f"{pkg_name}-2.0.0-py3-none-any.whl"
    _write_valid_wheel_with_metadata(
        app / "vendor" / "win" / whl_win,
        dist_name=dist_name,
        pkg_name=pkg_name,
        version="1.0.0",
        body='PLATFORM_TAG = "win32-wheel-1.0.0"\n',
    )
    _write_valid_wheel_with_metadata(
        app / "vendor" / "linux" / whl_lin,
        dist_name=dist_name,
        pkg_name=pkg_name,
        version="2.0.0",
        body='PLATFORM_TAG = "linux-wheel-2.0.0"\n',
    )
    (app / "src" / "agent_dispatch").mkdir(parents=True)
    (app / "src" / "agent_dispatch" / "__init__.py").write_text(
        f"import {pkg_name}\n"
        "def main() -> int:\n"
        f'    print(f"selected:{{{pkg_name}.PLATFORM_TAG}}")\n'
        "    return 0\n",
        encoding="utf-8",
    )
    (app / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n'
        f'dependencies = ["{dist_name}>=1.0"]\n'
        '[project.scripts]\nagent-dispatch = "agent_dispatch:main"\n'
        "[tool.uv.sources]\n"
        f"{dist_name} = [\n"
        f'  {{ path = "vendor/win/{whl_win}", marker = "sys_platform == \'win32\'" }},\n'
        f'  {{ path = "vendor/linux/{whl_lin}", marker = "sys_platform == \'linux\'" }},\n'
        "]\n"
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_dispatch"]\n',
        encoding="utf-8",
    )

    rt_ok = tmp_path / "rt-split" / ".agent-dispatch"
    bin_ok = tmp_path / "bin-split"
    res = dual_layout.replace_domain_runtime(repo, "agent-dispatch", rt_ok, bin_ok)
    assert dual_layout.slot_is_complete(rt_ok, res.slot_id)
    receipt = dual_layout.read_slot_receipt(res.slot)
    assert receipt is not None
    proc = subprocess.run(
        [str(res.slot / str(receipt["python_relpath"])), "-I", str(res.slot / str(receipt["runner_relpath"]))],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    expected_tag = "win32-wheel-1.0.0" if sys.platform == "win32" else "linux-wheel-2.0.0"
    assert f"selected:{expected_tag}" in proc.stdout

    # Part B: Two simultaneously active wheels for the same distribution MUST be rejected!
    repo_conflict = tmp_path / "repo-conflict"
    app_c = repo_conflict / "apps" / "dispatch"
    _write_valid_wheel_with_metadata(
        app_c / "vendor" / "a" / whl_win,
        dist_name=dist_name,
        pkg_name=pkg_name,
        version="1.0.0",
        body='PLATFORM_TAG = "dup-a"\n',
    )
    _write_valid_wheel_with_metadata(
        app_c / "vendor" / "b" / whl_lin,
        dist_name=dist_name,
        pkg_name=pkg_name,
        version="2.0.0",
        body='PLATFORM_TAG = "dup-b"\n',
    )
    (app_c / "src" / "agent_dispatch").mkdir(parents=True)
    (app_c / "src" / "agent_dispatch" / "__init__.py").write_text(
        "def main() -> int:\n    return 0\n", encoding="utf-8",
    )
    (app_c / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n'
        f'dependencies = ["{dist_name}>=1.0"]\n'
        '[project.scripts]\nagent-dispatch = "agent_dispatch:main"\n'
        "[tool.uv.sources]\n"
        f"{dist_name} = [\n"
        f'  {{ path = "vendor/a/{whl_win}", marker = "{active_marker}" }},\n'
        f'  {{ path = "vendor/b/{whl_lin}" }},\n'
        f'  {{ path = "vendor/b/{whl_lin}", marker = "{inactive_marker}" }},\n'
        "]\n"
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_dispatch"]\n',
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="Duplicate active local wheel distribution"):
        dual_layout.replace_domain_runtime(
            repo_conflict, "agent-dispatch", tmp_path / "rt-conflict" / ".agent-dispatch", tmp_path / "bin-conflict",
        )


def test_inherited_source_root_uv_toml_preserved_through_slot_construction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An app inheriting source_root/uv.toml MUST retain that configuration through staging
    and build-context installation so installer_dependency_config.config_inputs() discovers it,
    while an app's own uv.toml retains precedence."""
    from worktree_manager import _dual_layout_deps

    empty_cfg = tmp_path / "empty-user-cfg"
    empty_cfg.mkdir(parents=True)
    monkeypatch.setenv("APPDATA", str(empty_cfg))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(empty_cfg))

    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    (repo / "uv.toml").write_text(
        'exclude-newer = "14 days"\n'
        "system-certs = true\n",
        encoding="utf-8",
    )
    app = repo / "apps" / "dispatch"
    (app / "src" / "agent_dispatch").mkdir(parents=True)
    (app / "src" / "agent_dispatch" / "__init__.py").write_text(
        'def main() -> int:\n    print("inherited-uv-ok")\n    return 0\n',
        encoding="utf-8",
    )
    (app / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n'
        '[project.scripts]\nagent-dispatch = "agent_dispatch:main"\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_dispatch"]\n',
        encoding="utf-8",
    )

    real_policy = _dual_layout_deps.load_installer_dependency_policy()
    observed_argv: list[str] = []
    observed_config: dict[str, Any] = {}

    class _InspectingPolicyProxy:
        def __getattr__(self, name: str) -> Any:
            return getattr(real_policy, name)

        def run_uv_install(self, uv: str, args: list[str], **kwargs: Any) -> Any:
            cwd = Path(kwargs["cwd"])
            env = kwargs.get("env")
            trusted = kwargs.get("trusted_source_roots", ())
            with real_policy.retain_uv_install(
                uv,
                args,
                env=env,
                cwd=cwd,
                trusted_source_roots=trusted,
                non_editable=bool(kwargs.get("non_editable", False)),
            ) as tx:
                observed_argv.clear()
                observed_argv.extend(tx.argv)
                cfg_idx = tx.argv.index("--config-file")
                cfg_path = Path(tx.argv[cfg_idx + 1])
                observed_config.clear()
                observed_config.update(tomllib.loads(cfg_path.read_text(encoding="utf-8")))
                return subprocess.run(
                    list(tx.argv),
                    env=tx.environment,
                    cwd=tx.cwd,
                    capture_output=True,
                    text=True,
                    timeout=300,
                    check=False,
                )

    monkeypatch.setattr(_dual_layout_deps, "load_installer_dependency_policy", lambda: _InspectingPolicyProxy())
    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    res1 = dual_layout.replace_domain_runtime(repo, "agent-dispatch", runtime_root, bin_dir)
    assert dual_layout.slot_is_complete(runtime_root, res1.slot_id)
    assert "--exclude-newer" in observed_argv
    cutoff_1 = observed_argv[observed_argv.index("--exclude-newer") + 1]
    assert observed_config.get("exclude-newer") == "14 days"
    assert observed_config.get("system-certs") is True

    # Mutating source_root/uv.toml MUST change the admitted source digest and produce a new slot.
    (repo / "uv.toml").write_text(
        'exclude-newer = "21 days"\n'
        "system-certs = true\n",
        encoding="utf-8",
    )
    res2 = dual_layout.replace_domain_runtime(repo, "agent-dispatch", runtime_root, bin_dir)
    assert res2.source_digest != res1.source_digest
    assert res2.slot_id != res1.slot_id
    cutoff_2 = observed_argv[observed_argv.index("--exclude-newer") + 1]
    assert cutoff_2 < cutoff_1
    assert observed_config.get("exclude-newer") == "21 days"

    # App's own uv.toml takes precedence over source_root/uv.toml without being clobbered.
    (app / "uv.toml").write_text(
        'exclude-newer = "30 days"\n',
        encoding="utf-8",
    )
    res3 = dual_layout.replace_domain_runtime(repo, "agent-dispatch", runtime_root, bin_dir)
    assert res3.slot_id != res2.slot_id
    cutoff_3 = observed_argv[observed_argv.index("--exclude-newer") + 1]
    assert cutoff_3 < cutoff_2
    assert observed_config.get("exclude-newer") == "30 days"
    assert "system-certs" not in observed_config


def test_platform_split_directory_sources_select_active_roots_and_reject_conflicts(
    tmp_path: Path,
) -> None:
    """Platform-split local directory sources in [tool.uv.sources] MUST retain the full frozen
    closure for admission/digest while installing ONLY active roots selected by requirements,
    markers, and requested extras — and rejecting simultaneously active conflicts."""
    import json as _json

    active_marker = "sys_platform == 'win32'" if sys.platform == "win32" else "sys_platform == 'linux'"
    inactive_marker = "sys_platform == 'linux'" if sys.platform == "win32" else "sys_platform == 'win32'"
    dist_name = "round9-platform-dir-lib"
    pkg_name = "round9_platform_dir_lib"

    def _write_dir_pkg(
        dest: Path,
        *,
        name: str,
        mod: str,
        version: str,
        body: str,
        deps: tuple[str, ...] = (),
        opt_deps: dict[str, tuple[str, ...]] | None = None,
        sources_toml: str = "",
    ) -> Path:
        (dest / "src" / mod).mkdir(parents=True, exist_ok=True)
        (dest / "src" / mod / "__init__.py").write_text(body, encoding="utf-8")
        deps_lit = ", ".join(f'"{d}"' for d in deps)
        opt_section = ""
        if opt_deps:
            opt_lines = ["[project.optional-dependencies]"]
            for grp, reqs in opt_deps.items():
                req_lit = ", ".join(f'"{r}"' for r in reqs)
                opt_lines.append(f"{grp} = [{req_lit}]")
            opt_section = "\n".join(opt_lines) + "\n"
        (dest / "pyproject.toml").write_text(
            '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
            f'[project]\nname = "{name}"\nversion = "{version}"\n'
            f"dependencies = [{deps_lit}]\n"
            f"{opt_section}"
            f"{sources_toml}"
            f'[tool.hatch.build.targets.wheel]\npackages = ["src/{mod}"]\n',
            encoding="utf-8",
        )
        return dest

    repo = tmp_path / "repo-dir-split"
    # Inactive platform dir deliberately requires an unresolvable package so accidental install fails!
    win_deps = () if sys.platform == "win32" else ("nonexistent-win-only-dep>=99",)
    lin_deps = () if sys.platform != "win32" else ("nonexistent-linux-only-dep>=99",)
    win_dir = _write_dir_pkg(
        repo / "libs" / "win-platform-dir",
        name=dist_name,
        mod=pkg_name,
        version="1.0.0",
        body='PLATFORM_TAG = "win32-dir-1.0.0"\n',
        deps=win_deps,
    )
    lin_dir = _write_dir_pkg(
        repo / "libs" / "linux-platform-dir",
        name=dist_name,
        mod=pkg_name,
        version="2.0.0",
        body='PLATFORM_TAG = "linux-dir-2.0.0"\n',
        deps=lin_deps,
    )
    _write_dir_pkg(
        repo / "libs" / "feat-extra-dir",
        name="round9-feat-extra-dir",
        mod="round9_feat_extra_dir",
        version="1.0.0",
        body='EXTRA_TAG = "feat-extra-ok"\n',
    )
    _write_dir_pkg(
        repo / "libs" / "unused-extra-dir",
        name="round9-unused-extra-dir",
        mod="round9_unused_extra_dir",
        version="1.0.0",
        body="UNUSED = True\n",
        deps=("nonexistent-unused-extra-dep>=99",),
    )
    _write_dir_pkg(
        repo / "libs" / "mid-dir",
        name="round9-mid-dir",
        mod="round9_mid_dir",
        version="1.0.0",
        body='MID_TAG = "mid-ok"\n',
        opt_deps={
            "feat": ("round9-feat-extra-dir>=1.0",),
            "unused": ("round9-unused-extra-dir>=1.0",),
        },
        sources_toml=(
            "[tool.uv.sources]\n"
            'round9-feat-extra-dir = { path = "../feat-extra-dir", extra = "feat" }\n'
            'round9-unused-extra-dir = { path = "../unused-extra-dir", extra = "unused" }\n'
        ),
    )

    app = repo / "apps" / "dispatch"
    (app / "src" / "agent_dispatch").mkdir(parents=True)
    (app / "src" / "agent_dispatch" / "__init__.py").write_text(
        f"import json, {pkg_name}, round9_mid_dir, round9_feat_extra_dir\n"
        "def main() -> int:\n"
        "    try:\n"
        "        import round9_unused_extra_dir  # noqa: F401\n"
        "        unused_present = True\n"
        "    except ModuleNotFoundError:\n"
        "        unused_present = False\n"
        "    print(json.dumps({\n"
        f"        'platform': {pkg_name}.PLATFORM_TAG,\n"
        "        'mid': round9_mid_dir.MID_TAG,\n"
        "        'extra': round9_feat_extra_dir.EXTRA_TAG,\n"
        "        'unused': unused_present,\n"
        "    }))\n"
        "    return 0\n",
        encoding="utf-8",
    )
    (app / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n'
        f'dependencies = ["{dist_name}>=1.0", "round9-mid-dir[feat]>=1.0"]\n'
        '[project.scripts]\nagent-dispatch = "agent_dispatch:main"\n'
        "[tool.uv.sources]\n"
        f"{dist_name} = [\n"
        '  { path = "../../libs/win-platform-dir", marker = "sys_platform == \'win32\'" },\n'
        '  { path = "../../libs/linux-platform-dir", marker = "sys_platform == \'linux\'" },\n'
        "]\n"
        'round9-mid-dir = { path = "../../libs/mid-dir" }\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_dispatch"]\n',
        encoding="utf-8",
    )

    # Full frozen closure MUST retain both platform dirs and unrequested extra dirs for admission.
    resolved_before = dual_layout.resolve_domain_source(repo, "agent-dispatch")
    assert resolved_before is not None
    closure_keys = {rel for rel, _ in resolved_before.local_dependencies}
    assert "libs/win-platform-dir" in closure_keys
    assert "libs/linux-platform-dir" in closure_keys
    assert "libs/unused-extra-dir" in closure_keys

    rt_ok = tmp_path / "rt-dir-split" / ".agent-dispatch"
    bin_ok = tmp_path / "bin-dir-split"
    res = dual_layout.replace_domain_runtime(repo, "agent-dispatch", rt_ok, bin_ok)
    assert dual_layout.slot_is_complete(rt_ok, res.slot_id)
    receipt = dual_layout.read_slot_receipt(res.slot)
    assert receipt is not None
    proc = subprocess.run(
        [str(res.slot / str(receipt["python_relpath"])), "-I", str(res.slot / str(receipt["runner_relpath"]))],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = _json.loads(proc.stdout.strip().splitlines()[-1])
    expected_tag = "win32-dir-1.0.0" if sys.platform == "win32" else "linux-dir-2.0.0"
    assert payload == {
        "platform": expected_tag,
        "mid": "mid-ok",
        "extra": "feat-extra-ok",
        "unused": False,
    }

    # Mutating the inactive platform directory MUST still change the admitted closure digest.
    inactive_dir = lin_dir if sys.platform == "win32" else win_dir
    (inactive_dir / "src" / pkg_name / "__init__.py").write_text(
        'PLATFORM_TAG = "mutated-inactive"\n', encoding="utf-8",
    )
    resolved_after = dual_layout.resolve_domain_source(repo, "agent-dispatch")
    assert resolved_after is not None
    assert resolved_after.source_digest != resolved_before.source_digest

    # Part B: Two simultaneously active local directory sources for the same dist MUST fail closed.
    repo_conflict = tmp_path / "repo-dir-conflict"
    _write_dir_pkg(
        repo_conflict / "libs" / "dup-a",
        name=dist_name,
        mod=pkg_name,
        version="1.0.0",
        body='PLATFORM_TAG = "dup-a"\n',
    )
    _write_dir_pkg(
        repo_conflict / "libs" / "dup-b",
        name=dist_name,
        mod=pkg_name,
        version="2.0.0",
        body='PLATFORM_TAG = "dup-b"\n',
    )
    app_c = repo_conflict / "apps" / "dispatch"
    (app_c / "src" / "agent_dispatch").mkdir(parents=True)
    (app_c / "src" / "agent_dispatch" / "__init__.py").write_text(
        "def main() -> int:\n    return 0\n", encoding="utf-8",
    )
    (app_c / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n'
        f'dependencies = ["{dist_name}>=1.0"]\n'
        '[project.scripts]\nagent-dispatch = "agent_dispatch:main"\n'
        "[tool.uv.sources]\n"
        f"{dist_name} = [\n"
        f'  {{ path = "../../libs/dup-a", marker = "{active_marker}" }},\n'
        '  { path = "../../libs/dup-b" },\n'
        f'  {{ path = "../../libs/dup-b", marker = "{inactive_marker}" }},\n'
        "]\n"
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_dispatch"]\n',
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="Duplicate active local directory distribution"):
        dual_layout.replace_domain_runtime(
            repo_conflict, "agent-dispatch", tmp_path / "rt-dir-conflict" / ".agent-dispatch", tmp_path / "bin-dir-conflict",
        )


def test_secondary_console_script_executes_after_publication_and_abandoned_slot_prunes(
    tmp_path: Path,
) -> None:
    """Building .venv directly at its final immutable slot path MUST produce valid launchers
    for secondary console scripts after publication and staging cleanup, while abandoned
    incomplete slot directories without an active stage lock are reclaimed by pruning."""
    from worktree_manager import _dual_layout_deps

    repo = tmp_path / "repo-secondary-cli"
    app = repo / "apps" / "dispatch"
    (app / "src" / "agent_dispatch").mkdir(parents=True)
    (app / "src" / "agent_dispatch" / "__init__.py").write_text(
        'def main() -> int:\n    print("primary-ok:1.0.0")\n    return 0\n\n'
        'def aux_main() -> int:\n    print("demo-aux-ok:1.0.0")\n    return 0\n',
        encoding="utf-8",
    )
    (app / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n'
        "[project.scripts]\n"
        'agent-dispatch = "agent_dispatch:main"\n'
        'demo-aux = "agent_dispatch:aux_main"\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_dispatch"]\n',
        encoding="utf-8",
    )

    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    res = dual_layout.replace_domain_runtime(repo, "agent-dispatch", runtime_root, bin_dir)
    assert dual_layout.slot_is_complete(runtime_root, res.slot_id)
    assert not list((runtime_root / dual_layout.STAGING_DIR).glob("stage-*"))

    aux_rel = ".venv/Scripts/demo-aux.exe" if sys.platform == "win32" else ".venv/bin/demo-aux"
    aux_exe = res.slot / aux_rel
    assert aux_exe.is_file(), f"expected secondary console script at {aux_exe}"
    if sys.platform != "win32":
        first_line = aux_exe.read_text(encoding="utf-8").splitlines()[0]
        assert str(res.slot.resolve()) in first_line
        assert dual_layout.STAGING_DIR not in first_line

    aux_proc = subprocess.run(
        [str(aux_exe)],
        capture_output=True,
        text=True,
        env=_dual_layout_deps.clean_subprocess_env(),
        timeout=60,
        check=False,
    )
    assert aux_proc.returncode == 0, aux_proc.stderr
    assert "demo-aux-ok:1.0.0" in aux_proc.stdout

    # Simulate an abandoned incomplete slot + unlocked staging marker from a crashed installer.
    abandoned_slot_id = "9.9.9-app-deadbeefcafe"
    abandoned_slot = runtime_root / "versions" / abandoned_slot_id
    abandoned_slot.mkdir(parents=True)
    (abandoned_slot / "partial.txt").write_text("incomplete", encoding="utf-8")
    abandoned_stage = runtime_root / dual_layout.STAGING_DIR / "stage-9.9.9-abandoned"
    abandoned_stage.mkdir(parents=True)
    (abandoned_stage / _dual_layout_fs.STAGE_SLOT_MARKER).write_text(
        abandoned_slot_id + "\n", encoding="utf-8",
    )

    cleaned = dual_layout.prune_retired_slots(runtime_root)
    assert abandoned_slot_id in cleaned.removed
    assert "stage-9.9.9-abandoned" in cleaned.removed
    assert not abandoned_slot.exists()
    assert not abandoned_stage.exists()
    assert res.slot_id in cleaned.retained

    # Secondary console script continues running cleanly after pruning.
    aux_after = subprocess.run(
        [str(aux_exe)],
        capture_output=True,
        text=True,
        env=_dual_layout_deps.clean_subprocess_env(),
        timeout=60,
        check=False,
    )
    assert aux_after.returncode == 0, aux_after.stderr
    assert "demo-aux-ok:1.0.0" in aux_after.stdout


# ── Review Round 10 regressions (Findings 1–5) ───────────────────────────


def test_auto_lease_and_slot_runner_fork_safety_child_exit_and_parent_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 10 Finding 2: fork children MUST NOT unlock or unlink the parent's lease on exit,
    and surviving fork children MUST hold an independent lease that outlives parent exit —
    for BOTH the automatic .pth lease module and the slot runner's _keeper_lease context."""
    import importlib.util as _importlib_util

    from worktree_manager import _dual_layout_wheels

    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    v1, v2, v3 = tmp_path / "v1", tmp_path / "v2", tmp_path / "v3"
    _make_package(v1, "apps/dispatch", name="agent-dispatch", version="1.0.0", marker="v1")
    _make_package(v2, "apps/dispatch", name="agent-dispatch", version="2.0.0", marker="v2")
    _make_package(v3, "apps/dispatch", name="agent-dispatch", version="3.0.0", marker="v3")

    r1 = dual_layout.replace_domain_runtime(v1, "agent-dispatch", runtime_root, bin_dir)
    receipt = dual_layout.read_slot_receipt(r1.slot)
    assert receipt is not None
    slot1_python = r1.slot / str(receipt["python_relpath"])
    site_packages = _dual_layout_wheels.venv_site_packages(slot1_python, root=r1.slot)
    auto_lease_py = site_packages / "_dual_layout_slot_lease.py"
    runner_py = r1.slot / str(receipt["runner_relpath"])
    assert auto_lease_py.is_file() and runner_py.is_file()

    # ── Part A: Direct PID-mismatch & after-fork handler tests (cross-platform: Win + POSIX) ──
    def _load_mod(name: str, path: Path) -> Any:
        spec = _importlib_util.spec_from_file_location(name, path)
        assert spec is not None and spec.loader is not None
        mod = _importlib_util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    # A1. Automatic lease module: child PID mismatch MUST close inherited fd without unlock/unlink.
    auto_mod = _load_mod("_test_auto_lease_fork_a1", auto_lease_py)
    assert auto_mod._LEASE_STATE is not None
    parent_stream, parent_lease_path, parent_pid = auto_mod._LEASE_STATE
    assert parent_pid == os.getpid() and parent_lease_path.is_file()

    unlock_calls: list[object] = []
    real_unlock = auto_mod._os_unlock

    def _track_auto_unlock(stream: object) -> None:
        unlock_calls.append(stream)
        real_unlock(stream)

    monkeypatch.setattr(auto_mod, "_os_unlock", _track_auto_unlock)
    # Simulate an inherited stream object so closing the child's copy does not drop parent's OS fd.
    closed_child_stream: list[bool] = []

    class _FakeInheritedStream:
        def close(self) -> None:
            closed_child_stream.append(True)

    auto_mod._LEASE_STATE = (_FakeInheritedStream(), parent_lease_path, parent_pid)
    monkeypatch.setattr(auto_mod.os, "getpid", lambda: parent_pid + 50001)
    auto_mod._release_lease()
    assert closed_child_stream == [True]
    assert unlock_calls == [], "child exit must NEVER unlock parent's lease"
    assert parent_lease_path.is_file(), "child exit must NEVER unlink parent's lease"
    assert r1.slot_id in _dual_layout_fs.live_leased_slots(runtime_root, leases_dir_name=dual_layout.LEASES_DIR)

    # A2. Automatic lease module: _after_fork_in_child closes inherited fd and acquires child-owned lease
    # that survives parent exit!
    child_pid = parent_pid + 50002
    closed_inherited_2: list[bool] = []

    class _FakeInheritedStream2:
        def close(self) -> None:
            closed_inherited_2.append(True)

    auto_mod._LEASE_STATE = (_FakeInheritedStream2(), parent_lease_path, parent_pid)
    monkeypatch.setattr(auto_mod.os, "getpid", lambda: child_pid)
    auto_mod._after_fork_in_child()
    assert closed_inherited_2 == [True]
    assert parent_lease_path.is_file()
    assert auto_mod._LEASE_STATE is not None
    _child_stream, child_lease_path, acquired_child_pid = auto_mod._LEASE_STATE
    assert acquired_child_pid == child_pid
    assert child_lease_path != parent_lease_path and child_lease_path.is_file()

    # Now parent exits (releasing parent_stream & parent_lease_path): surviving child lease MUST protect r1!
    real_unlock(parent_stream)
    parent_stream.close()
    parent_lease_path.unlink(missing_ok=True)
    assert not parent_lease_path.exists()
    assert r1.slot_id in _dual_layout_fs.live_leased_slots(runtime_root, leases_dir_name=dual_layout.LEASES_DIR)

    # Child exits cleanly -> releases its own child lease!
    auto_mod._release_lease()
    assert not child_lease_path.exists()
    monkeypatch.undo()

    # A3. Slot runner _keeper_lease: PID-mismatch finally and _after_fork_in_child protection.
    run_mod = _load_mod("_test_slot_runner_fork_a3", runner_py)
    real_run_unlock = run_mod._os_unlock
    runner_unlock_calls: list[object] = []

    # Subcase A3a: Child exits _keeper_lease without after_in_child -> no unlock, no unlink of parent lease!
    with run_mod._keeper_lease(r1.slot) as p_runner_lease:
        assert p_runner_lease.is_file()
        assert len(run_mod._ACTIVE_LEASES) == 1
        entry = run_mod._ACTIVE_LEASES[0]
        p_runner_stream = entry[0]
        p_runner_pid = entry[2]
        assert p_runner_pid == os.getpid()
        # Swap in fake inherited stream & child PID before exiting the context to simulate child exit.
        fake_child_closed: list[bool] = []

        class _FakeRunnerStream:
            def close(self) -> None:
                fake_child_closed.append(True)

        def _track_runner_unlock(stream: object) -> None:
            runner_unlock_calls.append(stream)
            real_run_unlock(stream)

        entry[0] = _FakeRunnerStream()
        monkeypatch.setattr(run_mod, "_os_unlock", _track_runner_unlock)
        monkeypatch.setattr(run_mod.os, "getpid", lambda: p_runner_pid + 60001)

    assert fake_child_closed == [True]
    assert runner_unlock_calls == [], "runner child exit must NEVER unlock parent's lease"
    assert p_runner_lease.is_file(), "runner child exit must NEVER unlink parent's lease"
    assert r1.slot_id in _dual_layout_fs.live_leased_slots(runtime_root, leases_dir_name=dual_layout.LEASES_DIR)
    real_run_unlock(p_runner_stream)
    p_runner_stream.close()
    p_runner_lease.unlink(missing_ok=True)
    monkeypatch.undo()

    # Subcase A3b: _after_fork_in_child in runner establishes child-owned lease that survives parent exit!
    runner_child_pid = os.getpid() + 60002
    with run_mod._keeper_lease(r1.slot) as p_runner_lease_2:
        assert p_runner_lease_2.is_file()
        entry2 = run_mod._ACTIVE_LEASES[0]
        p_runner_stream_2 = entry2[0]
        fake_inherited_closed: list[bool] = []

        class _FakeRunnerStream2:
            def close(self) -> None:
                fake_inherited_closed.append(True)

        entry2[0] = _FakeRunnerStream2()
        monkeypatch.setattr(run_mod.os, "getpid", lambda: runner_child_pid)
        run_mod._after_fork_in_child()
        assert fake_inherited_closed == [True]
        assert p_runner_lease_2.is_file()
        c_runner_lease = entry2[1]
        assert c_runner_lease is not None and c_runner_lease != p_runner_lease_2
        assert entry2[2] == runner_child_pid and c_runner_lease.is_file()

        # Parent exits while child is still inside _keeper_lease: child's lease keeps r1 live!
        real_run_unlock(p_runner_stream_2)
        p_runner_stream_2.close()
        p_runner_lease_2.unlink(missing_ok=True)
        assert not p_runner_lease_2.exists()
        assert r1.slot_id in _dual_layout_fs.live_leased_slots(runtime_root, leases_dir_name=dual_layout.LEASES_DIR)

    # Child exited _keeper_lease -> child's own lease is cleaned up cleanly!
    assert not c_runner_lease.exists()
    monkeypatch.undo()

    # ── Part B: Real POSIX os.fork() end-to-end tests (child exit + parent exit) ──
    if hasattr(os, "fork"):
        import time as _time

        from worktree_manager import _dual_layout_deps

        # Upgrade twice so r1 is only protected by live leases (not current/rollback).
        dual_layout.replace_domain_runtime(v2, "agent-dispatch", runtime_root, bin_dir)
        dual_layout.replace_domain_runtime(v3, "agent-dispatch", runtime_root, bin_dir)

        gate = tmp_path / "fork-gate"
        gate.mkdir()
        child_exited_flag = gate / "child-exited"
        release_parent_flag = gate / "release-parent"
        surviving_child_ready = gate / "surviving-ready"
        release_surviving_child = gate / "release-surviving"

        # B1: Fork child exits normally while parent remains alive -> parent's lease MUST stay live!
        script_b1 = (
            "import os, sys, time\nfrom pathlib import Path\n"
            f"pid = os.fork()\n"
            "if pid == 0:\n"
            "    sys.exit(0)\n"
            "os.waitpid(pid, 0)\n"
            f"Path({str(child_exited_flag)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
            f"while not Path({str(release_parent_flag)!r}).exists():\n"
            "    time.sleep(0.05)\n"
        )
        parent_proc = subprocess.Popen(
            [str(slot1_python), "-c", script_b1],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=_dual_layout_deps.clean_subprocess_env(),
        )
        try:
            deadline = _time.monotonic() + 30.0
            while not child_exited_flag.exists() and _time.monotonic() < deadline:
                assert parent_proc.poll() is None, parent_proc.communicate()
                _time.sleep(0.05)
            assert child_exited_flag.exists()
            assert r1.slot_id in _dual_layout_fs.live_leased_slots(runtime_root, leases_dir_name=dual_layout.LEASES_DIR)
            cleaned = dual_layout.prune_retired_slots(runtime_root)
            assert r1.slot_id in cleaned.retained and r1.slot.is_dir()
            release_parent_flag.write_text("go\n", encoding="utf-8")
            parent_proc.communicate(timeout=30)
            assert parent_proc.returncode == 0
        finally:
            if parent_proc.poll() is None:
                parent_proc.terminate()
                parent_proc.wait(timeout=10)

        # B2: Parent exits normally while forked child survives -> child's lease MUST protect r1!
        script_b2 = (
            "import os, sys, time\nfrom pathlib import Path\n"
            "pid = os.fork()\n"
            "if pid > 0:\n"
            "    sys.exit(0)\n"
            f"Path({str(surviving_child_ready)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
            f"while not Path({str(release_surviving_child)!r}).exists():\n"
            "    time.sleep(0.05)\n"
        )
        b2_err_log = gate / "b2-stderr.log"
        with b2_err_log.open("wb") as err_stream:
            parent_proc_2 = subprocess.run(
                [str(slot1_python), "-c", script_b2],
                stdout=subprocess.DEVNULL, stderr=err_stream, timeout=30, check=False,
                env=_dual_layout_deps.clean_subprocess_env(),
            )
        assert parent_proc_2.returncode == 0, b2_err_log.read_text(encoding="utf-8", errors="replace")
        deadline = _time.monotonic() + 30.0
        while not surviving_child_ready.exists() and _time.monotonic() < deadline:
            _time.sleep(0.05)
        assert surviving_child_ready.exists()
        try:
            assert r1.slot_id in _dual_layout_fs.live_leased_slots(runtime_root, leases_dir_name=dual_layout.LEASES_DIR)
            cleaned2 = dual_layout.prune_retired_slots(runtime_root)
            assert r1.slot_id in cleaned2.retained and r1.slot.is_dir()
        finally:
            release_surviving_child.write_text("go\n", encoding="utf-8")
            surviving_pid = int(surviving_child_ready.read_text(encoding="utf-8").strip())
            deadline = _time.monotonic() + 15.0
            while _time.monotonic() < deadline:
                if r1.slot_id not in _dual_layout_fs.live_leased_slots(runtime_root, leases_dir_name=dual_layout.LEASES_DIR):
                    break
                _time.sleep(0.05)
            assert surviving_pid > 0


def test_cmd_binstub_escapes_percent_paths_for_native_execution_attribution_and_repair(
    tmp_path: Path,
) -> None:
    """Round 10 Finding 3: Windows `.cmd` binstubs MUST escape literal `%` as `%%` in BOTH
    runtime root and launcher Python paths, decode `%%` during attribution/repair, and execute
    natively under cmd.exe without expanding matching environment variables."""
    pct_root_parent = tmp_path / "apps" / "%FLEET%"
    runtime_root = pct_root_parent / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    fake_py = tmp_path / "py" / "%PYROOT%" / "python.exe"

    # 1. Verify escaping in BOTH embedded paths and attribution decoding.
    stubs = dual_layout.render_domain_binstubs(
        "agent-dispatch", runtime_root, platform_name="win32", launcher_python=fake_py,
    )
    cmd_text = stubs["agent-dispatch.cmd"]
    assert "%%FLEET%%" in cmd_text
    assert "%%PYROOT%%" in cmd_text
    assert str(runtime_root).replace("/", "\\").replace("%", "%%") in cmd_text
    assert str(fake_py).replace("/", "\\").replace("%", "%%") in cmd_text

    bin_dir.mkdir(parents=True)
    cmd_path = bin_dir / "agent-dispatch.cmd"
    cmd_path.write_text(cmd_text, encoding="utf-8")
    assert dual_layout.is_attributable_binstub(
        cmd_path, command="agent-dispatch", runtime_root=runtime_root,
    )
    assert not dual_layout.is_attributable_binstub(
        cmd_path, command="agent-dispatch", runtime_root=tmp_path / "apps" / "WRONG" / ".agent-dispatch",
    )

    # 2. Full install + repair under literal `%FLEET%` directory!
    src = tmp_path / "src"
    _make_package(src, "apps/dispatch", name="agent-dispatch", version="1.0.0", marker="percent-fleet-ok")
    res = dual_layout.replace_domain_runtime(
        src, "agent-dispatch", runtime_root, bin_dir, platform_name="win32",
    )
    assert dual_layout.slot_is_complete(runtime_root, res.slot_id)
    repaired = dual_layout.repair_domain_binstubs(
        "agent-dispatch", runtime_root, bin_dir, platform_name="win32",
    )
    assert cmd_path in repaired

    # 3. Native cmd.exe execution on Windows with FLEET and PYROOT env vars poisoned!
    if os.name == "nt":
        from worktree_manager import _dual_layout_deps

        env = _dual_layout_deps.clean_subprocess_env()
        env["FLEET"] = "WRONG_ENV_EXPANSION"
        env["PYROOT"] = "WRONG_PY_EXPANSION"
        env.pop("AGENT_DISPATCH_ROOT", None)
        proc = subprocess.run(
            [os.environ.get("ComSpec", "cmd.exe"), "/d", "/c", str(cmd_path)],
            capture_output=True, text=True, timeout=60, env=env, check=False,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
        assert "percent-fleet-ok:1.0.0" in proc.stdout

        # Also prove a literal `%PYROOT%` launcher_python path executes via native cmd.exe!
        slot_receipt = dual_layout.read_slot_receipt(res.slot)
        assert slot_receipt is not None
        pct_py_venv = tmp_path / "py" / "%PYROOT%" / "venv"
        venv_proc = subprocess.run(
            [sys.executable, "-I", "-m", "venv", "--without-pip", "--copies", str(pct_py_venv)],
            capture_output=True, text=True, timeout=60, check=False,
        )
        assert venv_proc.returncode == 0, venv_proc.stderr
        pct_py_exe = pct_py_venv / "Scripts" / "python.exe"
        assert pct_py_exe.is_file()
        pct_stubs = dual_layout.render_domain_binstubs(
            "agent-dispatch", runtime_root, platform_name="win32", launcher_python=pct_py_exe,
        )
        pct_cmd_path = bin_dir / "agent-dispatch.cmd"
        pct_cmd_path.write_text(pct_stubs["agent-dispatch.cmd"], encoding="utf-8")
        assert dual_layout.is_attributable_binstub(
            pct_cmd_path, command="agent-dispatch", runtime_root=runtime_root,
        )
        proc2 = subprocess.run(
            [os.environ.get("ComSpec", "cmd.exe"), "/d", "/c", str(pct_cmd_path)],
            capture_output=True, text=True, timeout=60, env=env, check=False,
        )
        assert proc2.returncode == 0, f"stdout={proc2.stdout!r} stderr={proc2.stderr!r}"
        assert "percent-fleet-ok:1.0.0" in proc2.stdout


@pytest.mark.parametrize("failing_marker", [dual_layout.CURRENT_MARKER, dual_layout.ROLLBACK_MARKER])
def test_forward_only_selection_commit_retains_slot_and_reports_legacy_marker_failure_with_concurrent_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing_marker: str,
) -> None:
    """Round 10 Finding 4: once authoritative `current-selection` is atomically replaced,
    a subsequent legacy-marker failure MUST NOT roll back `current-selection` or delete the
    published slot; a concurrent lock-free reader MUST keep seeing an intact runnable slot,
    compatibility-marker failure MUST be reported, and reconciliation MUST repair the markers."""
    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    v1, v2 = tmp_path / "v1", tmp_path / "v2"
    _make_package(v1, "apps/dispatch", name="agent-dispatch", version="1.0.0", marker="v1-old")
    _make_package(v2, "apps/dispatch", name="agent-dispatch", version="2.0.0", marker="v2-new")

    r1 = dual_layout.replace_domain_runtime(v1, "agent-dispatch", runtime_root, bin_dir)
    assert r1.compatibility_marker_warning is None

    # Inject a failure AFTER current-selection commits, simulating a concurrent lock-free
    # reader observing the newly committed current-selection without holding .runtime-ops.lock!
    real_replace = os.replace
    concurrent_observed: dict[str, Any] = {}

    def _read_selection_lock_free(root: Path) -> str | None:
        raw = (root / dual_layout.SELECTION_MARKER).read_text(encoding="utf-8")
        for line in raw.splitlines():
            k, sep, v = line.partition("=")
            if sep and k == "CURRENT_SLOT" and v.strip():
                return v.strip()
        return None

    def failing_legacy_replace(src: Any, dst: Any) -> None:
        dst_path = Path(dst)
        if dst_path.name == failing_marker and dst_path.parent == runtime_root:
            # Concurrent lock-free reader immediately reads current-selection!
            selected = _read_selection_lock_free(runtime_root)
            concurrent_observed["selected_slot"] = selected
            if selected is not None:
                selected_slot = runtime_root / "versions" / selected
                receipt = dual_layout.read_slot_receipt(selected_slot)
                concurrent_observed["receipt_present"] = receipt is not None
                if receipt is not None:
                    concurrent_observed["python_path"] = selected_slot / str(receipt["python_relpath"])
                    concurrent_observed["python_exists_during_commit"] = concurrent_observed["python_path"].is_file()
            raise PermissionError(f"simulated Windows lock on {failing_marker}")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", failing_legacy_replace)
    r2 = dual_layout.replace_domain_runtime(v2, "agent-dispatch", runtime_root, bin_dir)
    monkeypatch.undo()

    # 1. Forward-only commit: current-selection, slot, and receipt MUST stay intact for concurrent reader!
    assert concurrent_observed["selected_slot"] == r2.slot_id
    assert concurrent_observed["receipt_present"] is True
    assert concurrent_observed["python_exists_during_commit"] is True
    assert concurrent_observed["python_path"].is_file(), "published slot disappeared after concurrent read!"
    assert dual_layout.read_selection(runtime_root).current_slot == r2.slot_id
    assert dual_layout.read_selection(runtime_root).rollback_slot == r1.slot_id
    assert dual_layout.slot_is_complete(runtime_root, r2.slot_id)
    assert r2.compatibility_marker_warning is not None
    assert failing_marker in r2.compatibility_marker_warning

    # Concurrent reader's selected slot executes cleanly right away!
    proc = _run_host_binstub(bin_dir, "agent-dispatch")
    assert proc.returncode == 0, proc.stderr
    assert "v2-new:2.0.0" in proc.stdout

    # 2. Separate reconciliation repairs the stale legacy marker to match current-selection!
    warnings_after = dual_layout.reconcile_legacy_markers(runtime_root)
    assert warnings_after == ()
    assert (runtime_root / dual_layout.CURRENT_MARKER).read_text(encoding="utf-8").strip() == r2.slot_id
    assert (runtime_root / dual_layout.ROLLBACK_MARKER).read_text(encoding="utf-8").strip() == r1.slot_id


def test_dev_prerelease_versions_satisfy_unconstrained_and_bounded_requirements_on_packaging_25(
    tmp_path: Path,
) -> None:
    """Round 10 Finding 5: already-selected local dev prereleases (e.g., agent-cli-core==0.1.0-dev1
    or local dev wheels) MUST satisfy unconstrained and compatible bounded requirements via
    SpecifierSet.contains(..., prereleases=True), while still failing incompatible bounds."""
    # Part A: Local directory project agent-cli-core==0.1.0-dev1 + local dev wheel 0.1.0.dev1
    # both required unconstrained (plus wheel depending on agent-cli-core unconstrained!).
    repo = tmp_path / "repo-dev-ok"
    core_dir = repo / "libs" / "cli-core"
    (core_dir / "src" / "agent_cli_core").mkdir(parents=True)
    (core_dir / "src" / "agent_cli_core" / "__init__.py").write_text(
        'CORE_VER = "0.1.0-dev1"\n', encoding="utf-8",
    )
    (core_dir / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-cli-core"\nversion = "0.1.0-dev1"\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_cli_core"]\n',
        encoding="utf-8",
    )

    whl_name = "dev_helper_whl-0.1.0.dev1-py3-none-any.whl"
    _write_valid_wheel_with_metadata(
        repo / "vendor" / whl_name,
        dist_name="dev-helper-whl",
        pkg_name="dev_helper_whl",
        version="0.1.0.dev1",
        body='WHL_VER = "0.1.0.dev1"\n',
        requires_dist=("agent-cli-core",),
    )

    app = repo / "apps" / "dispatch"
    (app / "src" / "agent_dispatch").mkdir(parents=True)
    (app / "src" / "agent_dispatch" / "__init__.py").write_text(
        "import agent_cli_core, dev_helper_whl\n"
        "def main() -> int:\n"
        '    print(f"dev-ok:{agent_cli_core.CORE_VER}:{dev_helper_whl.WHL_VER}")\n'
        "    return 0\n",
        encoding="utf-8",
    )
    (app / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n'
        'dependencies = ["agent-cli-core", "dev-helper-whl"]\n'
        '[project.scripts]\nagent-dispatch = "agent_dispatch:main"\n'
        "[tool.uv.sources]\n"
        'agent-cli-core = { path = "../../libs/cli-core", editable = true }\n'
        f'dev-helper-whl = {{ path = "../../vendor/{whl_name}" }}\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_dispatch"]\n',
        encoding="utf-8",
    )

    rt_ok = tmp_path / "rt-dev-ok" / ".agent-dispatch"
    bin_ok = tmp_path / "bin-dev-ok"
    res = dual_layout.replace_domain_runtime(repo, "agent-dispatch", rt_ok, bin_ok)
    assert dual_layout.slot_is_complete(rt_ok, res.slot_id)
    proc = _run_host_binstub(bin_ok, "agent-dispatch")
    assert proc.returncode == 0, proc.stderr
    assert "dev-ok:0.1.0-dev1:0.1.0.dev1" in proc.stdout

    # Part B: Incompatible lower bound (`agent-cli-core>=0.1.0` vs `0.1.0-dev1`) MUST still fail closed!
    repo_bad = tmp_path / "repo-dev-bad"
    shutil.copytree(repo, repo_bad)
    (repo_bad / "apps" / "dispatch" / "pyproject.toml").write_text(
        (repo_bad / "apps" / "dispatch" / "pyproject.toml").read_text(encoding="utf-8").replace(
            'dependencies = ["agent-cli-core", "dev-helper-whl"]',
            'dependencies = ["agent-cli-core>=0.1.0", "dev-helper-whl"]',
        ),
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="does not satisfy requirement"):
        dual_layout.replace_domain_runtime(
            repo_bad, "agent-dispatch", tmp_path / "rt-dev-bad" / ".agent-dispatch", tmp_path / "bin-dev-bad",
        )


# ── Review Round 11 regressions (Findings 2–5) ───────────────────────────


def test_legacy_rollback_rejects_broken_console_wrapper_despite_healthy_package_and_metadata(
    tmp_path: Path,
) -> None:
    """Round 11 Finding 2: for mode == 'console', rollback readiness MUST validate the
    selected console wrapper itself so a broken wrapper (e.g. importing a missing module)
    is rejected even when the installed package and entry-point metadata are healthy."""
    import hashlib as _hashlib
    import io as _io
    import json as _json
    import zipfile as _zipfile

    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    legacy_slot_id = "1.0.0"
    legacy_slot = runtime_root / "versions" / legacy_slot_id

    v1_src = tmp_path / "legacy-v1-src"
    pkg = _make_package(
        v1_src, "plugins/agent-dispatch", name="agent-dispatch", version="1.0.0", marker="legacy-wrap",
    )
    (pkg / "src" / "agent_dispatch" / "__init__.py").write_text("PACKAGE_OK = True\n", encoding="utf-8")
    (pkg / "src" / "agent_dispatch" / "cli.py").write_text(
        'def main() -> int:\n    print("legacy-wrap:1.0.0")\n    return 0\n',
        encoding="utf-8",
    )
    (pkg / "pyproject.toml").write_text(
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n'
        '[project.scripts]\nagent-dispatch = "agent_dispatch.cli:main"\n',
        encoding="utf-8",
    )

    resolved_v1 = dual_layout.resolve_domain_source(v1_src, "agent-dispatch")
    assert resolved_v1 is not None
    _dual_layout_fs.copy_ordinary_tree(resolved_v1.path, legacy_slot)
    _dual_layout_runtime.build_slot_runtime(
        legacy_slot, resolved_v1, "agent-dispatch", _dual_layout_runtime.host_platform(),
    )
    shutil.rmtree(legacy_slot / ".runtime-bootstrap", ignore_errors=True)
    for hook in (legacy_slot / ".venv").rglob("_dual_layout_slot_lease.*"):
        hook.unlink()
    (legacy_slot / "pyproject.toml").unlink()
    # Keep only the native console wrapper (.exe on Windows, bin/agent-dispatch on POSIX).
    if os.name == "nt":
        cmd_wrapper = legacy_slot / ".venv" / "Scripts" / "agent-dispatch.cmd"
        cmd_wrapper.unlink(missing_ok=True)
    legacy_receipt = {
        "version": legacy_slot_id,
        "completed_at": "2026-01-01T00:00:00Z",
        "pid": os.getpid(),
        "payload_hash": _hashlib.sha256(b"legacy-wrap-1.0.0").hexdigest(),
    }
    (legacy_slot / dual_layout.COMPLETE_MARKER).write_text(_json.dumps(legacy_receipt), encoding="utf-8")
    (runtime_root / dual_layout.CURRENT_MARKER).write_text(f"{legacy_slot_id}\n", encoding="utf-8")

    # Upgrade to v2 so legacy 1.0.0 becomes rollback anchor.
    v2_src = tmp_path / "v2-src"
    _make_package(v2_src, "apps/dispatch", name="agent-dispatch", version="2.0.0", marker="v2")
    r2 = dual_layout.replace_domain_runtime(v2_src, "agent-dispatch", runtime_root, bin_dir)
    assert dual_layout.read_selection(runtime_root).rollback_slot == legacy_slot_id

    # Corrupt ONLY the selected console wrapper with a syntactically valid import of a missing module,
    # leaving agent_dispatch package AND console_scripts metadata 100% healthy!
    if os.name == "nt":
        wrapper = legacy_slot / ".venv" / "Scripts" / "agent-dispatch.exe"
        assert wrapper.is_file() and _zipfile.is_zipfile(wrapper)
        orig_wrapper_bytes = wrapper.read_bytes()
        # Preserve PE stub prefix before PK\x03\x04 and replace embedded __main__.py.
        pk_offset = orig_wrapper_bytes.find(b"PK\x03\x04")
        assert pk_offset > 0
        with _zipfile.ZipFile(wrapper) as zf:
            orig_main = zf.read("__main__.py").decode("utf-8")
        shebang = orig_main.splitlines()[0]
        broken_main = (
            f"{shebang}\n"
            "import missing_wrapper_dep_xyz\n"
            "if __name__ == '__main__':\n"
            "    missing_wrapper_dep_xyz.main()\n"
        )
        zip_buf = _io.BytesIO()
        with _zipfile.ZipFile(zip_buf, "w") as zf:
            zf.writestr("__main__.py", broken_main.encode("utf-8"))
        wrapper.write_bytes(orig_wrapper_bytes[:pk_offset] + zip_buf.getvalue())
    else:
        wrapper = legacy_slot / ".venv" / "bin" / "agent-dispatch"
        assert wrapper.is_file()
        orig_wrapper_bytes = wrapper.read_bytes()
        shebang = orig_wrapper_bytes.decode("utf-8").splitlines()[0]
        broken_script = (
            f"{shebang}\n"
            "import missing_wrapper_dep_xyz\n"
            "if __name__ == '__main__':\n"
            "    missing_wrapper_dep_xyz.main()\n"
        )
        wrapper.write_text(broken_script, encoding="utf-8")
        wrapper.chmod(0o755)

    # Rollback MUST reject the broken console wrapper even though metadata and package are healthy!
    with pytest.raises(RuntimeError, match="Legacy rollback readiness entrypoint probe"):
        dual_layout.rollback_domain_runtime("agent-dispatch", runtime_root, bin_dir)
    assert dual_layout.read_selection(runtime_root).current_slot == r2.slot_id

    # Restore intact console wrapper -> rollback SUCCEEDS and executes cleanly!
    wrapper.write_bytes(orig_wrapper_bytes)
    if os.name != "nt":
        wrapper.chmod(0o755)
    rolled = dual_layout.rollback_domain_runtime("agent-dispatch", runtime_root, bin_dir)
    assert rolled.restored_slot == legacy_slot_id
    proc = _run_host_binstub(bin_dir, "agent-dispatch")
    assert proc.returncode == 0, proc.stderr
    assert "legacy-wrap:1.0.0" in proc.stdout


def test_standalone_worktree_manager_preserves_command_name_across_replace_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 11 Finding 3: standalone prepared worktree-manager packages MUST preserve the
    published `worktree-manager` command name (never `agent-worktree-manager`) across
    replacement, repair, and rollback."""
    monkeypatch.delenv("WORKTREE_MANAGER_ROOT", raising=False)
    assert dual_layout.command_name_for_domain("worktree-manager") == "worktree-manager"
    assert dual_layout.legacy_plugin_name("worktree-manager") == "worktree-manager"

    runtime_root = tmp_path / "runtime" / ".worktree-manager"
    bin_dir = tmp_path / "bin"

    v1_dir = tmp_path / "prepared-wm-v1"
    _make_package(v1_dir, ".", name="worktree-manager", version="1.0.0", marker="wm-v1")
    v2_dir = tmp_path / "prepared-wm-v2"
    _make_package(v2_dir, ".", name="worktree-manager", version="2.0.0", marker="wm-v2")

    res1 = dual_layout.replace_domain_runtime(v1_dir, "worktree-manager", runtime_root, bin_dir)
    assert res1.layout == "standalone"
    assert res1.domain == "worktree-manager"
    stub_names = {p.name for p in res1.binstubs}
    assert "worktree-manager" in stub_names
    assert not any(name.startswith("agent-worktree-manager") for name in stub_names)
    proc1 = _run_host_binstub(bin_dir, "worktree-manager")
    assert proc1.returncode == 0, proc1.stderr
    assert "wm-v1:1.0.0" in proc1.stdout

    res2 = dual_layout.replace_domain_runtime(v2_dir, "worktree-manager", runtime_root, bin_dir)
    assert res2.previous_slot == res1.slot_id
    proc2 = _run_host_binstub(bin_dir, "worktree-manager")
    assert proc2.returncode == 0, proc2.stderr
    assert "wm-v2:2.0.0" in proc2.stdout

    rolled = dual_layout.rollback_domain_runtime("worktree-manager", runtime_root, bin_dir)
    assert rolled.restored_slot == res1.slot_id
    assert not any(p.name.startswith("agent-worktree-manager") for p in bin_dir.iterdir())
    proc_rb = _run_host_binstub(bin_dir, "worktree-manager")
    assert proc_rb.returncode == 0, proc_rb.stderr
    assert "wm-v1:1.0.0" in proc_rb.stdout


def test_keyboard_interrupt_during_legacy_marker_sync_preserves_committed_selection_and_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 11 Finding 4: KeyboardInterrupt during legacy compatibility-marker sync AFTER
    current-selection is atomically replaced MUST NOT restore the old selection or delete the
    newly published slot."""
    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    v1, v2 = tmp_path / "v1", tmp_path / "v2"
    _make_package(v1, "apps/dispatch", name="agent-dispatch", version="1.0.0", marker="v1")
    _make_package(v2, "apps/dispatch", name="agent-dispatch", version="2.0.0", marker="v2")

    r1 = dual_layout.replace_domain_runtime(v1, "agent-dispatch", runtime_root, bin_dir)

    def interrupt_after_commit(_root: Path, _current: str, _rollback: str | None) -> tuple[str, ...]:
        raise KeyboardInterrupt("simulated Ctrl+C during sync_legacy_markers")

    monkeypatch.setattr(dual_layout, "_sync_legacy_markers", interrupt_after_commit)
    with pytest.raises(KeyboardInterrupt, match="simulated Ctrl\\+C"):
        dual_layout.replace_domain_runtime(v2, "agent-dispatch", runtime_root, bin_dir)
    monkeypatch.undo()

    # Authoritative selection MUST stay on v2, and the v2 slot + receipt MUST remain intact!
    sel = dual_layout.read_selection(runtime_root)
    assert sel.current_slot is not None and sel.current_slot != r1.slot_id
    assert sel.rollback_slot == r1.slot_id
    assert dual_layout.slot_is_complete(runtime_root, sel.current_slot)
    assert (runtime_root / "versions" / sel.current_slot / dual_layout.COMPLETE_MARKER).is_file()

    # Live binstub executes the newly committed v2 generation immediately!
    proc = _run_host_binstub(bin_dir, "agent-dispatch")
    assert proc.returncode == 0, proc.stderr
    assert "v2:2.0.0" in proc.stdout

    # Separate reconciliation brings legacy markers up to date.
    assert dual_layout.reconcile_legacy_markers(runtime_root) == ()
    assert (runtime_root / dual_layout.CURRENT_MARKER).read_text(encoding="utf-8").strip() == sel.current_slot
    assert (runtime_root / dual_layout.ROLLBACK_MARKER).read_text(encoding="utf-8").strip() == r1.slot_id


def test_slot_runner_preserves_sys_exit_semantics_for_console_script_return_values(
    tmp_path: Path,
) -> None:
    """Round 11 Finding 5: console-script return values MUST preserve `sys.exit(target())`
    semantics (string -> stderr message + exit 1; None -> exit 0; int -> exit that code)."""
    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    src = tmp_path / "src"
    pkg = src / "apps" / "dispatch"
    (pkg / "src" / "agent_dispatch").mkdir(parents=True)
    (pkg / "src" / "agent_dispatch" / "__init__.py").write_text(
        "import sys\n"
        "def main() -> object:\n"
        "    mode = sys.argv[1] if len(sys.argv) > 1 else 'zero'\n"
        "    if mode == 'errstr':\n"
        "        return 'fatal: bad option'\n"
        "    if mode == 'none':\n"
        "        return None\n"
        "    if mode == 'two':\n"
        "        return 2\n"
        "    return 0\n",
        encoding="utf-8",
    )
    (pkg / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n'
        '[project.scripts]\nagent-dispatch = "agent_dispatch:main"\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_dispatch"]\n',
        encoding="utf-8",
    )

    dual_layout.replace_domain_runtime(src, "agent-dispatch", runtime_root, bin_dir)

    p_err = _run_host_binstub(bin_dir, "agent-dispatch", "errstr")
    assert p_err.returncode == 1
    assert "fatal: bad option" in p_err.stderr

    p_none = _run_host_binstub(bin_dir, "agent-dispatch", "none")
    assert p_none.returncode == 0, p_none.stderr

    p_zero = _run_host_binstub(bin_dir, "agent-dispatch", "zero")
    assert p_zero.returncode == 0, p_zero.stderr

    p_two = _run_host_binstub(bin_dir, "agent-dispatch", "two")
    assert p_two.returncode == 2


# ── Review Round 12 regressions (Findings 2–3) ───────────────────────────


def test_reconcile_legacy_markers_holds_operation_lock_against_concurrent_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 12 Finding 2: reconcile_legacy_markers MUST hold runtime_operation_lock across
    reading current-selection and syncing legacy markers so a concurrent v2 update cannot
    commit in between and then have its legacy markers clobbered back to v1."""
    from single_instance_lease import OperationLock, OperationLockedError

    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    v1, v2 = tmp_path / "v1", tmp_path / "v2"
    _make_package(v1, "apps/dispatch", name="agent-dispatch", version="1.0.0", marker="v1")
    _make_package(v2, "apps/dispatch", name="agent-dispatch", version="2.0.0", marker="v2")

    r1 = dual_layout.replace_domain_runtime(v1, "agent-dispatch", runtime_root, bin_dir)
    # Simulate stale/missing current-version before reconciliation.
    (runtime_root / dual_layout.CURRENT_MARKER).unlink()

    ops_lock_path = runtime_root.resolve() / _dual_layout_runtime.OPS_LOCK_NAME
    reconcile_entered = threading.Event()
    reconcile_release = threading.Event()
    reconcile_errors: list[BaseException] = []
    update_results: list[dual_layout.ReplacementResult] = []
    update_errors: list[BaseException] = []
    real_sync = _dual_layout_slots.sync_legacy_markers

    def gated_sync(root: Path, current_slot: str, rollback_slot: str | None) -> tuple[str, ...]:
        if current_slot == r1.slot_id and not reconcile_entered.is_set():
            # Prove runtime_operation_lock IS held inside reconcile_legacy_markers!
            probe = OperationLock(ops_lock_path)
            with pytest.raises(OperationLockedError):
                probe.acquire()
            reconcile_entered.set()
            assert reconcile_release.wait(timeout=30)
        return real_sync(root, current_slot, rollback_slot)

    monkeypatch.setattr(_dual_layout_slots, "sync_legacy_markers", gated_sync)

    def run_reconcile() -> None:
        try:
            assert dual_layout.reconcile_legacy_markers(runtime_root) == ()
        except BaseException as exc:
            reconcile_errors.append(exc)

    def run_update() -> None:
        try:
            update_results.append(
                dual_layout.replace_domain_runtime(v2, "agent-dispatch", runtime_root, bin_dir),
            )
        except BaseException as exc:
            update_errors.append(exc)

    t_reconcile = threading.Thread(target=run_reconcile)
    t_update = threading.Thread(target=run_update)
    t_reconcile.start()
    assert reconcile_entered.wait(timeout=30)
    t_update.start()
    # Give update time to build v2 and block waiting for runtime_operation_lock, then release reconcile.
    threading.Event().wait(0.25)
    reconcile_release.set()
    t_reconcile.join(timeout=30)
    t_update.join(timeout=120)
    monkeypatch.undo()

    assert not reconcile_errors, reconcile_errors
    assert not update_errors, update_errors
    assert len(update_results) == 1
    r2 = update_results[0]
    assert dual_layout.read_selection(runtime_root).current_slot == r2.slot_id
    assert (runtime_root / dual_layout.CURRENT_MARKER).read_text(encoding="utf-8").strip() == r2.slot_id
    assert (runtime_root / dual_layout.ROLLBACK_MARKER).read_text(encoding="utf-8").strip() == r1.slot_id


def test_guarded_main_non_callable_target_rejected_in_replacement_and_legacy_rollback(
    tmp_path: Path,
) -> None:
    """Round 12 Finding 3: a guarded `if __name__ == '__main__': raise SystemExit(main())`
    referencing a non-callable imported `main` MUST fail readiness in BOTH dual-layout
    replacement AND legacy rollback without executing the CLI body."""
    import hashlib as _hashlib
    import json as _json

    # Part A: Dual-layout replacement (no console_scripts -> module fallback __main__.py).
    bad_src = tmp_path / "bad-guarded"
    pkg = bad_src / "apps" / "dispatch"
    (pkg / "src" / "agent_dispatch").mkdir(parents=True)
    (pkg / "src" / "agent_dispatch" / "__init__.py").write_text("PACKAGE_OK = True\n", encoding="utf-8")
    (pkg / "src" / "agent_dispatch" / "cli.py").write_text("main = 123  # non-callable\n", encoding="utf-8")
    (pkg / "src" / "agent_dispatch" / "__main__.py").write_text(
        "from agent_dispatch.cli import main\n"
        "if __name__ == '__main__':\n"
        "    raise SystemExit(main())\n",
        encoding="utf-8",
    )
    (pkg / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_dispatch"]\n',
        encoding="utf-8",
    )
    rt_a = tmp_path / "rt-a" / ".agent-dispatch"
    bin_a = tmp_path / "bin-a"
    with pytest.raises(RuntimeError, match="not callable"):
        dual_layout.replace_domain_runtime(bad_src, "agent-dispatch", rt_a, bin_a)
    assert dual_layout.read_selection(rt_a).current_slot is None

    # Part B: Legacy rollback with healthy package + guarded __main__.py calling non-callable main!
    rt_b = tmp_path / "rt-b" / ".agent-dispatch"
    bin_b = tmp_path / "bin-b"
    legacy_slot_id = "1.0.0"
    legacy_slot = rt_b / "versions" / legacy_slot_id

    ok_v1 = tmp_path / "legacy-ok"
    pkg_ok = ok_v1 / "plugins" / "agent-dispatch"
    (pkg_ok / "src" / "agent_dispatch").mkdir(parents=True)
    (pkg_ok / "src" / "agent_dispatch" / "__init__.py").write_text("PACKAGE_OK = True\n", encoding="utf-8")
    (pkg_ok / "src" / "agent_dispatch" / "cli.py").write_text(
        'def main() -> int:\n    print("legacy-mod-ok")\n    return 0\n', encoding="utf-8",
    )
    (pkg_ok / "src" / "agent_dispatch" / "__main__.py").write_text(
        "from agent_dispatch.cli import main\n"
        "if __name__ == '__main__':\n"
        "    raise SystemExit(main())\n",
        encoding="utf-8",
    )
    (pkg_ok / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_dispatch"]\n',
        encoding="utf-8",
    )
    resolved_v1 = dual_layout.resolve_domain_source(ok_v1, "agent-dispatch")
    assert resolved_v1 is not None
    _dual_layout_fs.copy_ordinary_tree(resolved_v1.path, legacy_slot)
    _dual_layout_runtime.build_slot_runtime(
        legacy_slot, resolved_v1, "agent-dispatch", _dual_layout_runtime.host_platform(),
    )
    shutil.rmtree(legacy_slot / ".runtime-bootstrap", ignore_errors=True)
    for hook in (legacy_slot / ".venv").rglob("_dual_layout_slot_lease.*"):
        hook.unlink()
    if os.name == "nt":
        (legacy_slot / ".venv" / "Scripts" / "agent-dispatch.cmd").unlink(missing_ok=True)
    (legacy_slot / "pyproject.toml").unlink()
    (legacy_slot / dual_layout.COMPLETE_MARKER).write_text(
        _json.dumps({
            "version": legacy_slot_id,
            "completed_at": "2026-01-01T00:00:00Z",
            "pid": os.getpid(),
            "payload_hash": _hashlib.sha256(b"legacy-mod-1.0.0").hexdigest(),
        }),
        encoding="utf-8",
    )
    (rt_b / dual_layout.CURRENT_MARKER).write_text(f"{legacy_slot_id}\n", encoding="utf-8")

    # Upgrade to v2 so legacy 1.0.0 becomes rollback anchor.
    v2_src = tmp_path / "v2-src"
    _make_package(v2_src, "apps/dispatch", name="agent-dispatch", version="2.0.0", marker="v2")
    r2 = dual_layout.replace_domain_runtime(v2_src, "agent-dispatch", rt_b, bin_b)
    assert dual_layout.read_selection(rt_b).rollback_slot == legacy_slot_id

    # Replace cli.main with non-callable while keeping __init__.py & guarded __main__.py importable!
    installed_pkgs = list((legacy_slot / ".venv").rglob("site-packages/agent_dispatch"))
    assert installed_pkgs
    cli_py = installed_pkgs[0] / "cli.py"
    orig_cli = cli_py.read_text(encoding="utf-8")
    cli_py.write_text("main = 123  # non-callable\n", encoding="utf-8")

    with pytest.raises(RuntimeError, match="not callable"):
        dual_layout.rollback_domain_runtime("agent-dispatch", rt_b, bin_b)
    assert dual_layout.read_selection(rt_b).current_slot == r2.slot_id

    # Restore callable main -> legacy rollback succeeds!
    cli_py.write_text(orig_cli, encoding="utf-8")
    rolled = dual_layout.rollback_domain_runtime("agent-dispatch", rt_b, bin_b)
    assert rolled.restored_slot == legacy_slot_id


# ── Review Round 13 regressions (Findings 2–3) ───────────────────────────


def test_fork_handoff_preserves_protection_during_parent_exit_and_concurrent_prune(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 13 Finding 2: both auto-lease and slot-runner `_after_fork_in_child()` MUST keep
    inherited protection open until the child's replacement lease is locked, and parent exit
    during blocked child registration MUST NOT drop/unlink protection while pruning runs."""
    import importlib.util as _importlib_util

    from worktree_manager import _dual_layout_wheels

    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    v1, v2, v3 = tmp_path / "v1", tmp_path / "v2", tmp_path / "v3"
    _make_package(v1, "apps/dispatch", name="agent-dispatch", version="1.0.0", marker="v1")
    _make_package(v2, "apps/dispatch", name="agent-dispatch", version="2.0.0", marker="v2")
    _make_package(v3, "apps/dispatch", name="agent-dispatch", version="3.0.0", marker="v3")

    r1 = dual_layout.replace_domain_runtime(v1, "agent-dispatch", runtime_root, bin_dir)
    receipt = dual_layout.read_slot_receipt(r1.slot)
    assert receipt is not None
    slot1_python = r1.slot / str(receipt["python_relpath"])
    site_packages = _dual_layout_wheels.venv_site_packages(slot1_python, root=r1.slot)
    auto_lease_py = site_packages / "_dual_layout_slot_lease.py"
    runner_py = r1.slot / str(receipt["runner_relpath"])

    # Upgrade twice so r1 is retired and protected ONLY by live leases!
    dual_layout.replace_domain_runtime(v2, "agent-dispatch", runtime_root, bin_dir)
    dual_layout.replace_domain_runtime(v3, "agent-dispatch", runtime_root, bin_dir)

    def _load(name: str, path: Path) -> Any:
        spec = _importlib_util.spec_from_file_location(name, path)
        assert spec is not None and spec.loader is not None
        mod = _importlib_util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    # Case A: Auto-lease module handoff during parent exit + concurrent prune.
    auto_mod = _load("_test_r13_auto_handoff", auto_lease_py)
    assert auto_mod._LEASE_STATE is not None
    p_stream, p_path, p_pid = auto_mod._LEASE_STATE
    real_acquire = auto_mod._acquire_auto_lease
    checked_auto: list[bool] = []

    def gated_acquire() -> None:
        # Inherited lease stream MUST still be open during child registration!
        assert not p_stream.closed
        assert p_path.is_file()
        if sys.platform != "win32":
            # Simulate parent exiting while child is blocked inside registration:
            # parent closes its dup fd and probes p_path -> MUST NOT unlink p_path!
            parent_dup = os.fdopen(os.dup(p_stream.fileno()), "r+b", buffering=0)
            auto_mod._release_owned_lease(parent_dup, p_path)
            assert p_path.is_file(), "parent exit unlinked lease still held by fork child!"
        cleaned_mid = dual_layout.prune_retired_slots(runtime_root)
        assert r1.slot_id in cleaned_mid.retained and r1.slot.is_dir()
        checked_auto.append(True)
        real_acquire()

    monkeypatch.setattr(auto_mod, "_acquire_auto_lease", gated_acquire)
    monkeypatch.setattr(auto_mod.os, "getpid", lambda: p_pid + 70001)
    auto_mod._after_fork_in_child()
    assert checked_auto == [True]
    assert p_stream.closed, "inherited stream must close after child lease is established"
    assert not p_path.exists(), "stale parent lease should be cleaned once unheld"
    assert auto_mod._LEASE_STATE is not None
    _c_stream, c_path, c_pid = auto_mod._LEASE_STATE
    assert c_pid == p_pid + 70001 and c_path != p_path and c_path.is_file()
    cleaned_after_auto = dual_layout.prune_retired_slots(runtime_root)
    assert r1.slot_id in cleaned_after_auto.retained and r1.slot.is_dir()
    auto_mod._release_lease()
    assert not c_path.exists()
    monkeypatch.undo()

    # Case B: Slot runner `_keeper_lease` handoff during parent exit + concurrent prune.
    run_mod = _load("_test_r13_runner_handoff", runner_py)
    real_open = run_mod._open_lease
    checked_runner: list[bool] = []
    with run_mod._keeper_lease(r1.slot) as rp_path:
        entry = run_mod._ACTIVE_LEASES[0]
        rp_stream = entry[0]
        rp_pid = entry[2]

        def gated_open(slot: Path) -> Any:
            assert not rp_stream.closed
            assert rp_path.is_file()
            if sys.platform != "win32":
                parent_dup = os.fdopen(os.dup(rp_stream.fileno()), "r+b", buffering=0)
                run_mod._release_owned_lease(parent_dup, rp_path)
                assert rp_path.is_file(), "runner parent exit unlinked lease still held by fork child!"
            cleaned_mid = dual_layout.prune_retired_slots(runtime_root)
            assert r1.slot_id in cleaned_mid.retained and r1.slot.is_dir()
            checked_runner.append(True)
            return real_open(slot)

        monkeypatch.setattr(run_mod, "_open_lease", gated_open)
        monkeypatch.setattr(run_mod.os, "getpid", lambda: rp_pid + 70002)
        run_mod._after_fork_in_child()
        assert checked_runner == [True]
        assert rp_stream.closed
        assert not rp_path.exists()
        rc_path = entry[1]
        assert rc_path is not None and rc_path != rp_path and rc_path.is_file()
        cleaned_after_runner = dual_layout.prune_retired_slots(runtime_root)
        assert r1.slot_id in cleaned_after_runner.retained and r1.slot.is_dir()
    assert not rc_path.exists()
    monkeypatch.undo()


def test_standalone_fleet_manager_preserves_command_and_legacy_rollback_module_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 13 Finding 3: standalone fleet-manager packages MUST preserve the published
    `fleet-manager` command name and probe `fleet_manager` (not `agent_fleet_manager`) on
    legacy rollback."""
    import hashlib as _hashlib
    import json as _json

    monkeypatch.delenv("FLEET_MANAGER_ROOT", raising=False)
    assert dual_layout.command_name_for_domain("fleet-manager") == "fleet-manager"
    assert dual_layout.legacy_plugin_name("fleet-manager") == "fleet-manager"

    runtime_root = tmp_path / "runtime" / ".fleet-manager"
    bin_dir = tmp_path / "bin"
    legacy_slot_id = "1.0.0"
    legacy_slot = runtime_root / "versions" / legacy_slot_id

    v1_dir = tmp_path / "prepared-fm-v1"
    _make_package(v1_dir, ".", name="fleet-manager", version="1.0.0", marker="fm-v1")
    v2_dir = tmp_path / "prepared-fm-v2"
    _make_package(v2_dir, ".", name="fleet-manager", version="2.0.0", marker="fm-v2")

    # Seed a legacy versioned_runtime 1.0.0 slot for fleet-manager.
    resolved_v1 = dual_layout.resolve_domain_source(v1_dir, "fleet-manager")
    assert resolved_v1 is not None
    _dual_layout_fs.copy_ordinary_tree(resolved_v1.path, legacy_slot)
    _dual_layout_runtime.build_slot_runtime(
        legacy_slot, resolved_v1, "fleet-manager", _dual_layout_runtime.host_platform(),
    )
    shutil.rmtree(legacy_slot / ".runtime-bootstrap", ignore_errors=True)
    for hook in (legacy_slot / ".venv").rglob("_dual_layout_slot_lease.*"):
        hook.unlink()
    if os.name == "nt":
        (legacy_slot / ".venv" / "Scripts" / "fleet-manager.cmd").unlink(missing_ok=True)
    (legacy_slot / "pyproject.toml").unlink()
    (legacy_slot / dual_layout.COMPLETE_MARKER).write_text(
        _json.dumps({
            "version": legacy_slot_id,
            "completed_at": "2026-01-01T00:00:00Z",
            "pid": os.getpid(),
            "payload_hash": _hashlib.sha256(b"fm-v1-1.0.0").hexdigest(),
        }),
        encoding="utf-8",
    )
    (runtime_root / dual_layout.CURRENT_MARKER).write_text(f"{legacy_slot_id}\n", encoding="utf-8")

    # Upgrade to standalone v2 -> must publish `fleet-manager` (never `agent-fleet-manager`).
    res2 = dual_layout.replace_domain_runtime(v2_dir, "fleet-manager", runtime_root, bin_dir)
    assert res2.layout == "standalone"
    assert res2.domain == "fleet-manager"
    stub_names = {p.name for p in res2.binstubs}
    assert "fleet-manager" in stub_names
    assert not any(name.startswith("agent-fleet-manager") for name in stub_names)
    proc2 = _run_host_binstub(bin_dir, "fleet-manager")
    assert proc2.returncode == 0, proc2.stderr
    assert "fm-v2:2.0.0" in proc2.stdout

    # Roll back to legacy 1.0.0 -> must probe `fleet_manager` and restore cleanly!
    rolled = dual_layout.rollback_domain_runtime("fleet-manager", runtime_root, bin_dir)
    assert rolled.restored_slot == legacy_slot_id
    assert not any(p.name.startswith("agent-fleet-manager") for p in bin_dir.iterdir())
    proc1 = _run_host_binstub(bin_dir, "fleet-manager")
    assert proc1.returncode == 0, proc1.stderr
    assert "fm-v1:1.0.0" in proc1.stdout


# ── Review Round 14 regression (Finding 2) ───────────────────────────────


def test_unguarded_main_call_does_not_execute_during_replacement_or_legacy_rollback_probe(
    tmp_path: Path,
) -> None:
    """Round 14 Finding 2: a module-only package whose `__main__.py` ends with unguarded
    `main()` MUST NOT execute `main()` during readiness probing in either dual-layout
    replacement or legacy rollback (no side-effect sentinel written before real invocation)."""
    import hashlib as _hashlib
    import json as _json

    sentinel = tmp_path / "unguarded-main-executed.sentinel"

    # Part A: Dual-layout replacement with unguarded `main()` in __main__.py.
    src_a = tmp_path / "src-a"
    pkg_a = src_a / "apps" / "dispatch"
    (pkg_a / "src" / "agent_dispatch").mkdir(parents=True)
    (pkg_a / "src" / "agent_dispatch" / "__init__.py").write_text("PACKAGE_OK = True\n", encoding="utf-8")
    (pkg_a / "src" / "agent_dispatch" / "cli.py").write_text(
        "from pathlib import Path\n"
        f"SENTINEL = Path({str(sentinel)!r})\n"
        "def main() -> int:\n"
        "    SENTINEL.write_text('EXECUTED', encoding='utf-8')\n"
        "    print('unguarded-cli-ran')\n"
        "    return 0\n",
        encoding="utf-8",
    )
    (pkg_a / "src" / "agent_dispatch" / "__main__.py").write_text(
        "from agent_dispatch.cli import main\n"
        "main()\n",
        encoding="utf-8",
    )
    (pkg_a / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_dispatch"]\n',
        encoding="utf-8",
    )

    rt_a = tmp_path / "rt-a" / ".agent-dispatch"
    bin_a = tmp_path / "bin-a"
    res_a = dual_layout.replace_domain_runtime(src_a, "agent-dispatch", rt_a, bin_a)
    assert dual_layout.slot_is_complete(rt_a, res_a.slot_id)
    assert not sentinel.exists(), "readiness probe executed unguarded main() during replacement!"

    # Actual launch via binstub DOES run main() and write the sentinel.
    proc_a = _run_host_binstub(bin_a, "agent-dispatch")
    assert proc_a.returncode == 0, proc_a.stderr
    assert "unguarded-cli-ran" in proc_a.stdout
    assert sentinel.is_file()
    sentinel.unlink()

    # Part B: Legacy rollback with unguarded `main()` in __main__.py MUST NOT execute main()!
    rt_b = tmp_path / "rt-b" / ".agent-dispatch"
    bin_b = tmp_path / "bin-b"
    legacy_slot_id = "1.0.0"
    legacy_slot = rt_b / "versions" / legacy_slot_id

    resolved_a = dual_layout.resolve_domain_source(src_a, "agent-dispatch")
    assert resolved_a is not None
    _dual_layout_fs.copy_ordinary_tree(resolved_a.path, legacy_slot)
    _dual_layout_runtime.build_slot_runtime(
        legacy_slot, resolved_a, "agent-dispatch", _dual_layout_runtime.host_platform(),
    )
    shutil.rmtree(legacy_slot / ".runtime-bootstrap", ignore_errors=True)
    for hook in (legacy_slot / ".venv").rglob("_dual_layout_slot_lease.*"):
        hook.unlink()
    if os.name == "nt":
        (legacy_slot / ".venv" / "Scripts" / "agent-dispatch.cmd").unlink(missing_ok=True)
    (legacy_slot / "pyproject.toml").unlink()
    (legacy_slot / dual_layout.COMPLETE_MARKER).write_text(
        _json.dumps({
            "version": legacy_slot_id,
            "completed_at": "2026-01-01T00:00:00Z",
            "pid": os.getpid(),
            "payload_hash": _hashlib.sha256(b"unguarded-legacy-1.0.0").hexdigest(),
        }),
        encoding="utf-8",
    )
    (rt_b / dual_layout.CURRENT_MARKER).write_text(f"{legacy_slot_id}\n", encoding="utf-8")

    v2_src = tmp_path / "v2-src"
    _make_package(v2_src, "apps/dispatch", name="agent-dispatch", version="2.0.0", marker="v2")
    dual_layout.replace_domain_runtime(v2_src, "agent-dispatch", rt_b, bin_b)
    assert not sentinel.exists()

    rolled = dual_layout.rollback_domain_runtime("agent-dispatch", rt_b, bin_b)
    assert rolled.restored_slot == legacy_slot_id
    assert not sentinel.exists(), "legacy rollback probe executed unguarded main()!"

    # And unguarded call to a non-callable main() MUST still be rejected!
    installed_pkgs = list((legacy_slot / ".venv").rglob("site-packages/agent_dispatch"))
    assert installed_pkgs
    (installed_pkgs[0] / "cli.py").write_text("main = 999\n", encoding="utf-8")
    dual_layout.replace_domain_runtime(v2_src, "agent-dispatch", rt_b, bin_b)
    with pytest.raises(RuntimeError, match="not callable"):
        dual_layout.rollback_domain_runtime("agent-dispatch", rt_b, bin_b)


# ── Review Round 15 regressions (Findings 1–3) ───────────────────────────


def test_undefined_main_target_rejected_preserving_incumbent_in_replacement_and_rollback(
    tmp_path: Path,
) -> None:
    """Round 15 Finding 1: an undefined target in `if __name__ == '__main__': main()` MUST fail
    readiness in both dual-layout replacement (preserving incumbent) and legacy rollback."""
    import hashlib as _hashlib
    import json as _json

    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    v1_src = tmp_path / "v1"
    _make_package(v1_src, "apps/dispatch", name="agent-dispatch", version="1.0.0", marker="incumbent-v1")
    r1 = dual_layout.replace_domain_runtime(v1_src, "agent-dispatch", runtime_root, bin_dir)

    # Part A: Replacement with undefined `main()` MUST fail and preserve incumbent r1!
    bad_v2 = tmp_path / "bad-v2"
    pkg_bad = bad_v2 / "apps" / "dispatch"
    (pkg_bad / "src" / "agent_dispatch").mkdir(parents=True)
    (pkg_bad / "src" / "agent_dispatch" / "__init__.py").write_text("OK = True\n", encoding="utf-8")
    (pkg_bad / "src" / "agent_dispatch" / "__main__.py").write_text(
        "if __name__ == '__main__':\n"
        "    main()\n",
        encoding="utf-8",
    )
    (pkg_bad / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-dispatch"\nversion = "2.0.0"\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_dispatch"]\n',
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="undefined target"):
        dual_layout.replace_domain_runtime(bad_v2, "agent-dispatch", runtime_root, bin_dir)
    assert dual_layout.read_selection(runtime_root).current_slot == r1.slot_id

    # Part B: Legacy rollback with undefined `main()` MUST also fail and keep incumbent!
    rt_b = tmp_path / "rt-b" / ".agent-dispatch"
    bin_b = tmp_path / "bin-b"
    legacy_slot_id = "1.0.0"
    legacy_slot = rt_b / "versions" / legacy_slot_id

    ok_v1 = tmp_path / "legacy-ok"
    pkg_ok = ok_v1 / "plugins" / "agent-dispatch"
    (pkg_ok / "src" / "agent_dispatch").mkdir(parents=True)
    (pkg_ok / "src" / "agent_dispatch" / "__init__.py").write_text("OK = True\n", encoding="utf-8")
    (pkg_ok / "src" / "agent_dispatch" / "__main__.py").write_text(
        "def main() -> int:\n    return 0\n"
        "if __name__ == '__main__':\n    main()\n",
        encoding="utf-8",
    )
    (pkg_ok / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_dispatch"]\n',
        encoding="utf-8",
    )
    resolved_v1 = dual_layout.resolve_domain_source(ok_v1, "agent-dispatch")
    assert resolved_v1 is not None
    _dual_layout_fs.copy_ordinary_tree(resolved_v1.path, legacy_slot)
    _dual_layout_runtime.build_slot_runtime(
        legacy_slot, resolved_v1, "agent-dispatch", _dual_layout_runtime.host_platform(),
    )
    shutil.rmtree(legacy_slot / ".runtime-bootstrap", ignore_errors=True)
    for hook in (legacy_slot / ".venv").rglob("_dual_layout_slot_lease.*"):
        hook.unlink()
    if os.name == "nt":
        (legacy_slot / ".venv" / "Scripts" / "agent-dispatch.cmd").unlink(missing_ok=True)
    (legacy_slot / "pyproject.toml").unlink()
    (legacy_slot / dual_layout.COMPLETE_MARKER).write_text(
        _json.dumps({
            "version": legacy_slot_id,
            "completed_at": "2026-01-01T00:00:00Z",
            "pid": os.getpid(),
            "payload_hash": _hashlib.sha256(b"undef-legacy-1.0.0").hexdigest(),
        }),
        encoding="utf-8",
    )
    (rt_b / dual_layout.CURRENT_MARKER).write_text(f"{legacy_slot_id}\n", encoding="utf-8")

    r2 = dual_layout.replace_domain_runtime(v1_src, "agent-dispatch", rt_b, bin_b)
    installed_pkgs = list((legacy_slot / ".venv").rglob("site-packages/agent_dispatch"))
    assert installed_pkgs
    (installed_pkgs[0] / "__main__.py").write_text(
        "if __name__ == '__main__':\n    main()\n", encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="undefined target"):
        dual_layout.rollback_domain_runtime("agent-dispatch", rt_b, bin_b)
    assert dual_layout.read_selection(rt_b).current_slot == r2.slot_id


def test_dotted_import_pkg_cli_entrypoint_passes_replacement_and_legacy_rollback(
    tmp_path: Path,
) -> None:
    """Round 15 Finding 2: `import pkg.cli; if __name__ == '__main__': pkg.cli.main()` MUST
    bind `pkg` to the root package (not `pkg.cli`) so replacement and legacy rollback succeed."""
    import hashlib as _hashlib
    import json as _json

    src = tmp_path / "src-dotted"
    pkg = src / "apps" / "dispatch"
    (pkg / "src" / "agent_dispatch").mkdir(parents=True)
    (pkg / "src" / "agent_dispatch" / "__init__.py").write_text("PACKAGE_OK = True\n", encoding="utf-8")
    (pkg / "src" / "agent_dispatch" / "cli.py").write_text(
        'def main() -> int:\n    print("dotted-import-ok")\n    return 0\n', encoding="utf-8",
    )
    (pkg / "src" / "agent_dispatch" / "__main__.py").write_text(
        "import agent_dispatch.cli\n"
        "if __name__ == '__main__':\n"
        "    raise SystemExit(agent_dispatch.cli.main())\n",
        encoding="utf-8",
    )
    (pkg / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_dispatch"]\n',
        encoding="utf-8",
    )

    # Part A: Dual-layout replacement succeeds and runs cleanly.
    rt_a = tmp_path / "rt-a" / ".agent-dispatch"
    bin_a = tmp_path / "bin-a"
    res_a = dual_layout.replace_domain_runtime(src, "agent-dispatch", rt_a, bin_a)
    assert dual_layout.slot_is_complete(rt_a, res_a.slot_id)
    proc_a = _run_host_binstub(bin_a, "agent-dispatch")
    assert proc_a.returncode == 0, proc_a.stderr
    assert "dotted-import-ok" in proc_a.stdout

    # Part B: Legacy rollback also validates dotted import cleanly!
    rt_b = tmp_path / "rt-b" / ".agent-dispatch"
    bin_b = tmp_path / "bin-b"
    legacy_slot_id = "1.0.0"
    legacy_slot = rt_b / "versions" / legacy_slot_id
    resolved = dual_layout.resolve_domain_source(src, "agent-dispatch")
    assert resolved is not None
    _dual_layout_fs.copy_ordinary_tree(resolved.path, legacy_slot)
    _dual_layout_runtime.build_slot_runtime(
        legacy_slot, resolved, "agent-dispatch", _dual_layout_runtime.host_platform(),
    )
    shutil.rmtree(legacy_slot / ".runtime-bootstrap", ignore_errors=True)
    for hook in (legacy_slot / ".venv").rglob("_dual_layout_slot_lease.*"):
        hook.unlink()
    if os.name == "nt":
        (legacy_slot / ".venv" / "Scripts" / "agent-dispatch.cmd").unlink(missing_ok=True)
    (legacy_slot / "pyproject.toml").unlink()
    (legacy_slot / dual_layout.COMPLETE_MARKER).write_text(
        _json.dumps({
            "version": legacy_slot_id,
            "completed_at": "2026-01-01T00:00:00Z",
            "pid": os.getpid(),
            "payload_hash": _hashlib.sha256(b"dotted-legacy-1.0.0").hexdigest(),
        }),
        encoding="utf-8",
    )
    (rt_b / dual_layout.CURRENT_MARKER).write_text(f"{legacy_slot_id}\n", encoding="utf-8")

    v2_src = tmp_path / "v2-src"
    _make_package(v2_src, "apps/dispatch", name="agent-dispatch", version="2.0.0", marker="v2")
    dual_layout.replace_domain_runtime(v2_src, "agent-dispatch", rt_b, bin_b)
    rolled = dual_layout.rollback_domain_runtime("agent-dispatch", rt_b, bin_b)
    assert rolled.restored_slot == legacy_slot_id


def test_legacy_windows_cmd_wrapper_preserves_literal_metacharacter_and_env_argv(
    tmp_path: Path,
) -> None:
    """Round 15 Finding 3: invoking a legacy Windows `.cmd` wrapper via `.runtime-launcher.py`
    MUST preserve literal argv (including `a&echo INJECTED` and `%TEMP%`) without command
    injection or environment-variable expansion."""
    import json as _json

    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    runtime_root.mkdir(parents=True)
    launcher = runtime_root / dual_layout.LAUNCHER_SCRIPT
    launcher.write_text(_dual_layout_runtime.render_stable_launcher("agent-dispatch"), encoding="utf-8")

    if os.name != "nt":
        # On non-Windows hosts, verify the rendered launcher includes safe wrapper parsing & transport.
        text = launcher.read_text(encoding="utf-8")
        assert "_parse_windows_cmd_wrapper" in text and "_build_safe_cmd_invocation" in text
        return

    from worktree_manager import _dual_layout_deps

    # Case 1: Legacy `.cmd` wrapper delegating `%*` to a Python executable -> direct CreateProcess!
    slot1 = runtime_root / "versions" / "1.0.0-cmd-direct"
    ep1 = slot1 / ".venv" / "Scripts" / "agent-dispatch.cmd"
    ep1.parent.mkdir(parents=True)
    helper1 = slot1 / "dump_argv.py"
    helper1.write_text("import json, sys\nprint(json.dumps(sys.argv[1:]))\n", encoding="utf-8")
    ep1.write_text(
        "@echo off\r\n"
        "setlocal\r\n"
        'set "PYTHONUTF8=1"\r\n'
        f'"{sys.executable}" -I "{helper1}" %*\r\n',
        encoding="utf-8",
    )
    (runtime_root / dual_layout.SELECTION_MARKER).write_text(
        "CURRENT_SLOT=1.0.0-cmd-direct\nROLLBACK_SLOT=\n", encoding="utf-8",
    )
    evil_args = ["a&echo INJECTED", "%TEMP%", "hello world", "a|b>c<d^e", "!BANG!"]
    env = _dual_layout_deps.clean_subprocess_env()
    env["BANG"] = "WRONG_EXPANSION"
    proc1 = subprocess.run(
        [sys.executable, "-I", str(launcher), *evil_args],
        capture_output=True, text=True, timeout=60, env=env, check=False,
    )
    assert proc1.returncode == 0, f"stdout={proc1.stdout!r} stderr={proc1.stderr!r}"
    assert "INJECTED" not in proc1.stdout.replace("a&echo INJECTED", "")
    assert _json.loads(proc1.stdout.strip().splitlines()[-1]) == evil_args

    # Case 2: Multi-statement pure-batch `.cmd` wrapper -> safe env/delayed-expansion transport!
    slot2 = runtime_root / "versions" / "1.0.0-cmd-batch"
    ep2 = slot2 / ".venv" / "Scripts" / "agent-dispatch.cmd"
    ep2.parent.mkdir(parents=True)
    ep2.write_text(
        "@echo off\r\n"
        "echo pre-step>nul\r\n"
        f'"{sys.executable}" -I "{helper1}" %*\r\n',
        encoding="utf-8",
    )
    (runtime_root / dual_layout.SELECTION_MARKER).write_text(
        "CURRENT_SLOT=1.0.0-cmd-batch\nROLLBACK_SLOT=\n", encoding="utf-8",
    )
    batch_args = ["a&echo INJECTED", "%TEMP%", "hello world"]
    proc2 = subprocess.run(
        [sys.executable, "-I", str(launcher), *batch_args],
        capture_output=True, text=True, timeout=60, env=env, check=False,
    )
    assert proc2.returncode == 0, f"stdout={proc2.stdout!r} stderr={proc2.stderr!r}"
    assert _json.loads(proc2.stdout.strip().splitlines()[-1]) == batch_args


# ── Review Round 16 regressions (Findings 1–4) ───────────────────────────


def test_legacy_windows_cmd_under_percent_and_ampersand_path_launches_with_ordinary_args(
    tmp_path: Path,
) -> None:
    """Round 16 Finding 1: `_build_safe_cmd_invocation` MUST include `cand` in its metacharacter
    check so multi-statement `.cmd` wrappers under literal `%NAME%` or `R&D` directories launch
    cleanly even when user arguments are ordinary."""
    import json as _json

    for special_dir in ("%NAME%", "R&D"):
        runtime_root = tmp_path / special_dir / ".agent-dispatch"
        runtime_root.mkdir(parents=True)
        launcher = runtime_root / dual_layout.LAUNCHER_SCRIPT
        launcher.write_text(_dual_layout_runtime.render_stable_launcher("agent-dispatch"), encoding="utf-8")

        slot = runtime_root / "versions" / "1.0.0-batch"
        ep = slot / ".venv" / "Scripts" / "agent-dispatch.cmd"
        ep.parent.mkdir(parents=True)
        helper = slot / "echo_args.py"
        helper.write_text("import json, sys\nprint(json.dumps(sys.argv[1:]))\n", encoding="utf-8")
        helper_cmd = str(helper).replace("%", "%%")
        ep.write_text(
            "@echo off\r\n"
            "echo pre-step>nul\r\n"
            f'"{sys.executable}" -I "{helper_cmd}" %*\r\n',
            encoding="utf-8",
        )
        (runtime_root / dual_layout.SELECTION_MARKER).write_text(
            "CURRENT_SLOT=1.0.0-batch\nROLLBACK_SLOT=\n", encoding="utf-8",
        )

        if os.name == "nt":
            from worktree_manager import _dual_layout_deps

            env = _dual_layout_deps.clean_subprocess_env()
            env["NAME"] = "WRONG_EXPANSION"
            proc = subprocess.run(
                [sys.executable, "-I", str(launcher), "ordinary-arg"],
                capture_output=True, text=True, timeout=60, env=env, check=False,
            )
            assert proc.returncode == 0, f"dir={special_dir!r} stdout={proc.stdout!r} stderr={proc.stderr!r}"
            assert _json.loads(proc.stdout.strip().splitlines()[-1]) == ["ordinary-arg"]
        else:
            import importlib.util as _importlib_util

            spec = _importlib_util.spec_from_file_location(f"_test_r16_cmd_{len(special_dir)}", launcher)
            assert spec is not None and spec.loader is not None
            mod = _importlib_util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            cmd, extra_env = mod._build_safe_cmd_invocation(ep, ["ordinary-arg"])
            assert isinstance(cmd, str) and "/v:on" in cmd
            assert extra_env["_DL_CMD"] == str(ep)


def test_stable_launcher_allows_posix_interpreter_symlink_in_legacy_module_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 16 Finding 2: legacy module-only fallback in `.runtime-launcher.py` MUST allow
    POSIX `bin/python` symlinks (matching the retained-bootstrap branch) while rejecting
    symlinked parent/env directories."""
    import importlib.util as _importlib_util

    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    runtime_root.mkdir(parents=True)
    launcher = runtime_root / dual_layout.LAUNCHER_SCRIPT
    launcher.write_text(_dual_layout_runtime.render_stable_launcher("agent-dispatch"), encoding="utf-8")

    spec = _importlib_util.spec_from_file_location("_test_r16_posix_py_link", launcher)
    assert spec is not None and spec.loader is not None
    mod = _importlib_util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    slot_dir = runtime_root / "versions" / "1.0.0-posix-legacy"
    bin_dir = slot_dir / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    py_path = bin_dir / "python"
    py_path.write_text("", encoding="utf-8")

    monkeypatch.setattr(mod.sys, "platform", "linux")
    real_is_link = mod._is_link

    def fake_is_link(path: Path) -> bool:
        if path == py_path:
            return True
        return bool(real_is_link(path))

    monkeypatch.setattr(mod, "_is_link", fake_is_link)
    cmd, extra_env = mod._resolve_slot_command(slot_dir, ["--version"])
    assert cmd == [str(py_path), "-I", "-m", "agent_dispatch", "--version"]
    assert extra_env == {}

    # Symlinked bin directory MUST still be rejected!
    def fake_is_link_bin(path: Path) -> bool:
        if path == bin_dir:
            return True
        return bool(real_is_link(path))

    monkeypatch.setattr(mod, "_is_link", fake_is_link_bin)
    with pytest.raises(RuntimeError, match="no runnable entrypoint"):
        mod._resolve_slot_command(slot_dir, ["--version"])


def test_relative_runtime_root_normalizes_to_absolute_in_binstubs_and_runs_from_other_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 16 Finding 3: passing a relative `Path('runtime')` to `render_domain_binstubs`,
    `replace_domain_runtime`, or `repair_domain_binstubs` MUST embed the absolute normalized
    root in all three shell variants so the installed command works from any working directory."""
    install_cwd = tmp_path / "install-cwd"
    other_cwd = tmp_path / "other-cwd"
    install_cwd.mkdir()
    other_cwd.mkdir()
    bin_dir = tmp_path / "bin"
    src = tmp_path / "src"
    _make_package(src, "apps/dispatch", name="agent-dispatch", version="1.0.0", marker="abs-root-ok")

    monkeypatch.chdir(install_cwd)
    rel_root = Path("runtime")
    abs_root = (install_cwd / "runtime").resolve()

    stubs = dual_layout.render_domain_binstubs("agent-dispatch", rel_root, platform_name="win32")
    assert abs_root.as_posix() in stubs["agent-dispatch"]
    assert str(abs_root).replace("/", "\\") in stubs["agent-dispatch.cmd"]
    assert str(abs_root).replace("/", "\\") in stubs["agent-dispatch.ps1"]

    res = dual_layout.replace_domain_runtime(src, "agent-dispatch", rel_root, bin_dir)
    assert dual_layout.slot_is_complete(abs_root, res.slot_id)
    assert dual_layout.repair_domain_binstubs("agent-dispatch", rel_root, bin_dir)

    # Switch to a completely different working directory and run the installed binstub!
    monkeypatch.chdir(other_cwd)
    proc = _run_host_binstub(bin_dir, "agent-dispatch")
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert "abs-root-ok:1.0.0" in proc.stdout


def test_readiness_probe_succeeds_under_percent_fleet_dir_with_poisoned_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 16 Finding 4: native Windows readiness probe MUST encode `.cmd` entrypoint paths
    via `windows_batch_command` so a literal `%FLEET%` installation directory passes readiness
    even when `FLEET` is set to a bogus value in the ambient environment."""
    monkeypatch.setenv("FLEET", "WRONG_POISONED_FLEET_DIR")
    runtime_root = tmp_path / "apps" / "%FLEET%" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    src = tmp_path / "src"
    _make_package(src, "apps/dispatch", name="agent-dispatch", version="1.0.0", marker="probe-pct-ok")

    res = dual_layout.replace_domain_runtime(src, "agent-dispatch", runtime_root, bin_dir)
    assert dual_layout.slot_is_complete(runtime_root, res.slot_id)
    proc = _run_host_binstub(bin_dir, "agent-dispatch")
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert "probe-pct-ok:1.0.0" in proc.stdout


# ── Review Round 17 regressions (Findings 1–2) ───────────────────────────


def test_in_package_dist_wheel_retained_in_closure_digest_and_frozen_staging(
    tmp_path: Path,
) -> None:
    """Round 17 Finding 1: an explicitly referenced wheel inside a package's `dist/` (or
    `build/`) directory MUST be retained in the dependency closure, included in `source_digest`,
    and installed during frozen staging — and modifying its bytes MUST change `source_digest`."""
    repo = tmp_path / "repo-dist-whl"
    app = repo / "apps" / "dispatch"
    whl_path = app / "dist" / "dist_embedded_lib-0.1.0-py3-none-any.whl"
    _write_valid_wheel_with_metadata(
        whl_path,
        dist_name="dist-embedded-lib",
        pkg_name="dist_embedded_lib",
        version="0.1.0",
        body='VAL = "dist-v1"\n',
    )
    (app / "src" / "agent_dispatch").mkdir(parents=True)
    (app / "src" / "agent_dispatch" / "__init__.py").write_text(
        "import dist_embedded_lib\n"
        "def main() -> int:\n"
        '    print(f"dist-whl:{dist_embedded_lib.VAL}")\n'
        "    return 0\n",
        encoding="utf-8",
    )
    (app / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n'
        'dependencies = ["dist-embedded-lib"]\n'
        '[project.scripts]\nagent-dispatch = "agent_dispatch:main"\n'
        "[tool.uv.sources]\n"
        'dist-embedded-lib = { path = "dist/dist_embedded_lib-0.1.0-py3-none-any.whl" }\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_dispatch"]\n',
        encoding="utf-8",
    )

    rt = tmp_path / "rt" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    res1 = dual_layout.replace_domain_runtime(repo, "agent-dispatch", rt, bin_dir)
    assert dual_layout.slot_is_complete(rt, res1.slot_id)
    proc1 = _run_host_binstub(bin_dir, "agent-dispatch")
    assert proc1.returncode == 0, proc1.stderr
    assert "dist-whl:dist-v1" in proc1.stdout

    # Modifying ONLY the wheel inside dist/ MUST change source_digest and build a new slot!
    _write_valid_wheel_with_metadata(
        whl_path,
        dist_name="dist-embedded-lib",
        pkg_name="dist_embedded_lib",
        version="0.1.0",
        body='VAL = "dist-v2"\n',
    )
    res2 = dual_layout.replace_domain_runtime(repo, "agent-dispatch", rt, bin_dir)
    assert res2.source_digest != res1.source_digest
    assert res2.slot_id != res1.slot_id
    proc2 = _run_host_binstub(bin_dir, "agent-dispatch")
    assert proc2.returncode == 0, proc2.stderr
    assert "dist-whl:dist-v2" in proc2.stdout


def test_conditional_platform_and_try_import_bindings_pass_replacement_and_legacy_rollback(
    tmp_path: Path,
) -> None:
    """Round 17 Finding 2: module-only packages binding `main` via a platform-conditional
    `if sys.platform == ...: ... else: ...` or `try: ... except ImportError: ...` MUST pass
    readiness in both dual-layout replacement and legacy rollback without executing the CLI."""
    import hashlib as _hashlib
    import json as _json

    sentinel = tmp_path / "cond-main-ran.sentinel"
    active_mod = "win_cli" if sys.platform == "win32" else "posix_cli"

    # Part A: Platform-conditional `if sys.platform == 'win32': ... else: ...` (only active mod exists!).
    src_plat = tmp_path / "src-plat"
    pkg_plat = src_plat / "apps" / "dispatch"
    (pkg_plat / "src" / "agent_dispatch").mkdir(parents=True)
    (pkg_plat / "src" / "agent_dispatch" / "__init__.py").write_text("OK = True\n", encoding="utf-8")
    (pkg_plat / "src" / "agent_dispatch" / f"{active_mod}.py").write_text(
        "from pathlib import Path\n"
        f"SENTINEL = Path({str(sentinel)!r})\n"
        "def main() -> int:\n"
        "    SENTINEL.write_text('RAN', encoding='utf-8')\n"
        f'    print("plat-cond-ok:{active_mod}")\n'
        "    return 0\n",
        encoding="utf-8",
    )
    (pkg_plat / "src" / "agent_dispatch" / "__main__.py").write_text(
        "import sys\n"
        "if sys.platform == 'win32':\n"
        "    from agent_dispatch.win_cli import main\n"
        "else:\n"
        "    from agent_dispatch.posix_cli import main\n"
        "if __name__ == '__main__':\n"
        "    raise SystemExit(main())\n",
        encoding="utf-8",
    )
    (pkg_plat / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_dispatch"]\n',
        encoding="utf-8",
    )

    rt_a = tmp_path / "rt-a" / ".agent-dispatch"
    bin_a = tmp_path / "bin-a"
    res_a = dual_layout.replace_domain_runtime(src_plat, "agent-dispatch", rt_a, bin_a)
    assert dual_layout.slot_is_complete(rt_a, res_a.slot_id)
    assert not sentinel.exists(), "conditional probe executed main()"
    proc_a = _run_host_binstub(bin_a, "agent-dispatch")
    assert proc_a.returncode == 0, proc_a.stderr
    assert f"plat-cond-ok:{active_mod}" in proc_a.stdout
    assert sentinel.is_file()
    sentinel.unlink()

    # Part B: Legacy rollback with both platform-conditional and try/except ImportError bindings!
    rt_b = tmp_path / "rt-b" / ".agent-dispatch"
    bin_b = tmp_path / "bin-b"
    legacy_slot_id = "1.0.0"
    legacy_slot = rt_b / "versions" / legacy_slot_id
    resolved = dual_layout.resolve_domain_source(src_plat, "agent-dispatch")
    assert resolved is not None
    _dual_layout_fs.copy_ordinary_tree(resolved.path, legacy_slot)
    _dual_layout_runtime.build_slot_runtime(
        legacy_slot, resolved, "agent-dispatch", _dual_layout_runtime.host_platform(),
    )
    shutil.rmtree(legacy_slot / ".runtime-bootstrap", ignore_errors=True)
    for hook in (legacy_slot / ".venv").rglob("_dual_layout_slot_lease.*"):
        hook.unlink()
    if os.name == "nt":
        (legacy_slot / ".venv" / "Scripts" / "agent-dispatch.cmd").unlink(missing_ok=True)
    (legacy_slot / "pyproject.toml").unlink()
    (legacy_slot / dual_layout.COMPLETE_MARKER).write_text(
        _json.dumps({
            "version": legacy_slot_id,
            "completed_at": "2026-01-01T00:00:00Z",
            "pid": os.getpid(),
            "payload_hash": _hashlib.sha256(b"cond-legacy-1.0.0").hexdigest(),
        }),
        encoding="utf-8",
    )
    (rt_b / dual_layout.CURRENT_MARKER).write_text(f"{legacy_slot_id}\n", encoding="utf-8")

    v2_src = tmp_path / "v2-src"
    _make_package(v2_src, "apps/dispatch", name="agent-dispatch", version="2.0.0", marker="v2")
    dual_layout.replace_domain_runtime(v2_src, "agent-dispatch", rt_b, bin_b)
    rolled = dual_layout.rollback_domain_runtime("agent-dispatch", rt_b, bin_b)
    assert rolled.restored_slot == legacy_slot_id
    assert not sentinel.exists(), "legacy rollback conditional probe executed main()"

    # Also verify `try: ... except ImportError: ...` conditional binding!
    installed_pkgs = list((legacy_slot / ".venv").rglob("site-packages/agent_dispatch"))
    assert installed_pkgs
    (installed_pkgs[0] / "__main__.py").write_text(
        "try:\n"
        "    from agent_dispatch.nonexistent_fast_cli import main\n"
        "except ImportError:\n"
        f"    from agent_dispatch.{active_mod} import main\n"
        "if __name__ == '__main__':\n"
        "    raise SystemExit(main())\n",
        encoding="utf-8",
    )
    dual_layout.replace_domain_runtime(v2_src, "agent-dispatch", rt_b, bin_b)
    rolled_try = dual_layout.rollback_domain_runtime("agent-dispatch", rt_b, bin_b)
    assert rolled_try.restored_slot == legacy_slot_id
    assert not sentinel.exists()


# ── Review Round 18 regressions (Findings 2–3) ───────────────────────────


def test_in_package_build_dir_dependency_retained_in_closure_digest_and_frozen_staging(
    tmp_path: Path,
) -> None:
    """Round 18 Finding 2: an explicit local directory dependency under an ignored directory
    such as `build/helper` inside the primary package MUST be retained in the dependency closure,
    included in `source_digest`, and installed during frozen staging."""
    repo = tmp_path / "repo-build-dir-dep"
    app = repo / "apps" / "dispatch"
    helper_dir = app / "build" / "helper"
    (helper_dir / "src" / "build_helper_pkg").mkdir(parents=True)
    (helper_dir / "src" / "build_helper_pkg" / "__init__.py").write_text(
        'HELPER_TAG = "build-helper-v1"\n', encoding="utf-8",
    )
    (helper_dir / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "build-helper-pkg"\nversion = "0.1.0"\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/build_helper_pkg"]\n',
        encoding="utf-8",
    )

    (app / "src" / "agent_dispatch").mkdir(parents=True)
    (app / "src" / "agent_dispatch" / "__init__.py").write_text(
        "import build_helper_pkg\n"
        "def main() -> int:\n"
        '    print(f"build-dep:{build_helper_pkg.HELPER_TAG}")\n'
        "    return 0\n",
        encoding="utf-8",
    )
    (app / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n'
        'dependencies = ["build-helper-pkg"]\n'
        '[project.scripts]\nagent-dispatch = "agent_dispatch:main"\n'
        "[tool.uv.sources]\n"
        'build-helper-pkg = { path = "build/helper", editable = true }\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_dispatch"]\n',
        encoding="utf-8",
    )

    rt = tmp_path / "rt" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    res1 = dual_layout.replace_domain_runtime(repo, "agent-dispatch", rt, bin_dir)
    assert dual_layout.slot_is_complete(rt, res1.slot_id)
    proc1 = _run_host_binstub(bin_dir, "agent-dispatch")
    assert proc1.returncode == 0, proc1.stderr
    assert "build-dep:build-helper-v1" in proc1.stdout

    # Mutating build/helper MUST change source_digest and build a distinct slot!
    (helper_dir / "src" / "build_helper_pkg" / "__init__.py").write_text(
        'HELPER_TAG = "build-helper-v2"\n', encoding="utf-8",
    )
    res2 = dual_layout.replace_domain_runtime(repo, "agent-dispatch", rt, bin_dir)
    assert res2.source_digest != res1.source_digest
    assert res2.slot_id != res1.slot_id
    proc2 = _run_host_binstub(bin_dir, "agent-dispatch")
    assert proc2.returncode == 0, proc2.stderr
    assert "build-dep:build-helper-v2" in proc2.stdout


def test_legacy_rollback_rejects_foreign_os_interpreter_slot(tmp_path: Path) -> None:
    """Round 18 Finding 3: a legacy slot containing ONLY a foreign-OS interpreter
    (`bin/python` on Windows or `Scripts/python.exe` on POSIX) MUST be rejected by
    rollback readiness instead of publishing an unlaunchable generation."""
    import hashlib as _hashlib
    import json as _json

    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    legacy_slot_id = "1.0.0"
    legacy_slot = runtime_root / "versions" / legacy_slot_id

    # Create ONLY the opposite-OS interpreter inside the legacy slot.
    foreign_py = (
        legacy_slot / ".venv" / "bin" / "python"
        if os.name == "nt"
        else legacy_slot / ".venv" / "Scripts" / "python.exe"
    )
    foreign_py.parent.mkdir(parents=True)
    foreign_py.write_bytes(b"#!/bin/sh\n" if os.name == "nt" else b"MZ\x00\x00")
    (legacy_slot / dual_layout.COMPLETE_MARKER).write_text(
        _json.dumps({
            "version": legacy_slot_id,
            "completed_at": "2026-01-01T00:00:00Z",
            "pid": os.getpid(),
            "payload_hash": _hashlib.sha256(b"foreign-legacy").hexdigest(),
        }),
        encoding="utf-8",
    )
    (runtime_root / dual_layout.CURRENT_MARKER).write_text(f"{legacy_slot_id}\n", encoding="utf-8")

    # Upgrade to a healthy v2 so the foreign legacy slot becomes the rollback anchor.
    v2_src = tmp_path / "v2"
    _make_package(v2_src, "apps/dispatch", name="agent-dispatch", version="2.0.0", marker="v2-ok")
    r2 = dual_layout.replace_domain_runtime(v2_src, "agent-dispatch", runtime_root, bin_dir)
    assert dual_layout.read_selection(runtime_root).rollback_slot == legacy_slot_id

    # Rollback MUST reject the foreign-OS interpreter and keep r2 active!
    with pytest.raises(RuntimeError, match="incompatible with host platform"):
        dual_layout.rollback_domain_runtime("agent-dispatch", runtime_root, bin_dir)
    assert dual_layout.read_selection(runtime_root).current_slot == r2.slot_id


# ── Review Round 19 regression (Finding 2) ───────────────────────────────


def test_direct_slot_python_fails_closed_when_auto_lease_acquisition_fails(
    tmp_path: Path,
) -> None:
    """Round 19 Finding 2: direct published-slot Python startup MUST fail closed (nonzero exit,
    user code never executed) when auto-lease acquisition fails due to ops-lock timeout or
    lease-file creation failure, rather than continuing unprotected."""
    from worktree_manager import _dual_layout_deps

    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    src = tmp_path / "v1"
    _make_package(src, "apps/dispatch", name="agent-dispatch", version="1.0.0", marker="v1")
    res = dual_layout.replace_domain_runtime(src, "agent-dispatch", runtime_root, bin_dir)
    receipt = dual_layout.read_slot_receipt(res.slot)
    assert receipt is not None
    slot_python = res.slot / str(receipt["python_relpath"])

    # Sanity check: healthy direct startup acquires auto-lease and runs cleanly.
    ok_proc = subprocess.run(
        [str(slot_python), "-c", "print('healthy-direct-ok')"],
        capture_output=True, text=True, timeout=30,
        env=_dual_layout_deps.clean_subprocess_env(), check=False,
    )
    assert ok_proc.returncode == 0, ok_proc.stderr
    assert "healthy-direct-ok" in ok_proc.stdout

    # Case 1: Hold runtime_operation_lock so auto-lease times out -> MUST fail closed!
    timeout_env = _dual_layout_deps.clean_subprocess_env()
    timeout_env["DUAL_LAYOUT_AUTO_LEASE_TIMEOUT"] = "0.2"
    with dual_layout.runtime_operation_lock(runtime_root):
        blocked = subprocess.run(
            [str(slot_python), "-c", "print('SHOULD_NOT_RUN')"],
            capture_output=True, text=True, timeout=30, env=timeout_env, check=False,
        )
    assert blocked.returncode != 0
    assert "SHOULD_NOT_RUN" not in blocked.stdout
    assert "dual-layout auto-lease failed" in blocked.stderr

    # Case 2: Replace .leases with a regular file so lease creation fails -> MUST fail closed!
    leases_path = runtime_root / dual_layout.LEASES_DIR
    if leases_path.is_dir():
        shutil.rmtree(leases_path)
    leases_path.write_text("not-a-directory", encoding="utf-8")
    broken = subprocess.run(
        [str(slot_python), "-c", "print('SHOULD_NOT_RUN')"],
        capture_output=True, text=True, timeout=30,
        env=_dual_layout_deps.clean_subprocess_env(), check=False,
    )
    assert broken.returncode != 0
    assert "SHOULD_NOT_RUN" not in broken.stdout
    assert "dual-layout auto-lease failed" in broken.stderr


# ── Review Round 20 regressions (Findings 1–4) ───────────────────────────


def test_constructor_assignment_and_method_call_passes_replacement_and_legacy_rollback(
    tmp_path: Path,
) -> None:
    """Round 20 Finding 1: statically unknown constructor/factory assignments such as
    `parser = argparse.ArgumentParser(); parser.add_argument('--value')` MUST NOT be treated
    as undefined targets in replacement or legacy rollback readiness."""
    import hashlib as _hashlib
    import json as _json

    sentinel = tmp_path / "ctor-cli-ran.sentinel"
    src = tmp_path / "src-ctor"
    pkg = src / "apps" / "dispatch"
    (pkg / "src" / "agent_dispatch").mkdir(parents=True)
    (pkg / "src" / "agent_dispatch" / "__init__.py").write_text(
        "from pathlib import Path\n"
        f"SENTINEL = Path({str(sentinel)!r})\n"
        "def run(val: str) -> int:\n"
        "    SENTINEL.write_text(val, encoding='utf-8')\n"
        "    print(f'ctor-ok:{val}')\n"
        "    return 0\n",
        encoding="utf-8",
    )
    (pkg / "src" / "agent_dispatch" / "__main__.py").write_text(
        "import argparse\n"
        "from agent_dispatch import run\n"
        "if __name__ == '__main__':\n"
        "    parser = argparse.ArgumentParser()\n"
        "    parser.add_argument('--value', default='ok')\n"
        "    ns = parser.parse_args()\n"
        "    raise SystemExit(run(ns.value))\n",
        encoding="utf-8",
    )
    (pkg / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_dispatch"]\n',
        encoding="utf-8",
    )

    rt_a = tmp_path / "rt-a" / ".agent-dispatch"
    bin_a = tmp_path / "bin-a"
    res_a = dual_layout.replace_domain_runtime(src, "agent-dispatch", rt_a, bin_a)
    assert dual_layout.slot_is_complete(rt_a, res_a.slot_id)
    assert not sentinel.exists(), "constructor probe executed CLI!"
    proc_a = _run_host_binstub(bin_a, "agent-dispatch", "--value", "hello")
    assert proc_a.returncode == 0, proc_a.stderr
    assert "ctor-ok:hello" in proc_a.stdout
    sentinel.unlink()

    # Legacy rollback with the same constructor/method-call pattern MUST also pass!
    rt_b = tmp_path / "rt-b" / ".agent-dispatch"
    bin_b = tmp_path / "bin-b"
    legacy_slot_id = "1.0.0"
    legacy_slot = rt_b / "versions" / legacy_slot_id
    resolved = dual_layout.resolve_domain_source(src, "agent-dispatch")
    assert resolved is not None
    _dual_layout_fs.copy_ordinary_tree(resolved.path, legacy_slot)
    _dual_layout_runtime.build_slot_runtime(
        legacy_slot, resolved, "agent-dispatch", _dual_layout_runtime.host_platform(),
    )
    shutil.rmtree(legacy_slot / ".runtime-bootstrap", ignore_errors=True)
    for hook in (legacy_slot / ".venv").rglob("_dual_layout_slot_lease.*"):
        hook.unlink()
    if os.name == "nt":
        (legacy_slot / ".venv" / "Scripts" / "agent-dispatch.cmd").unlink(missing_ok=True)
    (legacy_slot / "pyproject.toml").unlink()
    (legacy_slot / dual_layout.COMPLETE_MARKER).write_text(
        _json.dumps({
            "version": legacy_slot_id,
            "completed_at": "2026-01-01T00:00:00Z",
            "pid": os.getpid(),
            "payload_hash": _hashlib.sha256(b"ctor-legacy-1.0.0").hexdigest(),
        }),
        encoding="utf-8",
    )
    (rt_b / dual_layout.CURRENT_MARKER).write_text(f"{legacy_slot_id}\n", encoding="utf-8")

    v2_src = tmp_path / "v2"
    _make_package(v2_src, "apps/dispatch", name="agent-dispatch", version="2.0.0", marker="v2")
    dual_layout.replace_domain_runtime(v2_src, "agent-dispatch", rt_b, bin_b)
    rolled = dual_layout.rollback_domain_runtime("agent-dispatch", rt_b, bin_b)
    assert rolled.restored_slot == legacy_slot_id
    assert not sentinel.exists()


def test_post_fork_lease_failure_terminates_child_with_os_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 20 Finding 2: if lease acquisition fails in `_after_fork_in_child()` for either
    the auto-lease module or slot runner, the callback MUST terminate via `os._exit(1)` rather
    than swallowing the error or raising SystemExit (which CPython's register_at_fork ignores)."""
    import importlib.util as _importlib_util

    from worktree_manager import _dual_layout_wheels

    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    bin_dir = tmp_path / "bin"
    src = tmp_path / "v1"
    _make_package(src, "apps/dispatch", name="agent-dispatch", version="1.0.0", marker="v1")
    res = dual_layout.replace_domain_runtime(src, "agent-dispatch", runtime_root, bin_dir)
    receipt = dual_layout.read_slot_receipt(res.slot)
    assert receipt is not None
    slot_python = res.slot / str(receipt["python_relpath"])
    site_packages = _dual_layout_wheels.venv_site_packages(slot_python, root=res.slot)
    auto_lease_py = site_packages / "_dual_layout_slot_lease.py"
    runner_py = res.slot / str(receipt["runner_relpath"])

    class _SimulatedOsExit(BaseException):
        def __init__(self, code: int) -> None:
            super().__init__(code)
            self.code = code

    def _fake_os_exit(code: int) -> None:
        raise _SimulatedOsExit(code)

    def _load(name: str, path: Path) -> Any:
        spec = _importlib_util.spec_from_file_location(name, path)
        assert spec is not None and spec.loader is not None
        mod = _importlib_util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    # Case A: Auto-lease `_after_fork_in_child()` calls `os._exit(1)` on acquisition failure.
    auto_mod = _load("_test_r20_auto_fork_fail", auto_lease_py)
    assert auto_mod._LEASE_STATE is not None
    p_stream, p_path, _p_pid = auto_mod._LEASE_STATE
    monkeypatch.setattr(auto_mod, "_acquire_auto_lease", lambda: (_ for _ in ()).throw(SystemExit(1)))
    monkeypatch.setattr(auto_mod.os, "_exit", _fake_os_exit)
    with pytest.raises(_SimulatedOsExit) as exc_auto:
        auto_mod._after_fork_in_child()
    assert exc_auto.value.code == 1
    assert not p_stream.closed and p_path.is_file()
    auto_mod._release_owned_lease(p_stream, p_path)
    monkeypatch.undo()

    # Case B: Slot runner `_after_fork_in_child()` calls `os._exit(1)` on acquisition failure.
    run_mod = _load("_test_r20_runner_fork_fail", runner_py)
    with run_mod._keeper_lease(res.slot) as rp_path:
        entry = run_mod._ACTIVE_LEASES[0]
        rp_stream = entry[0]
        monkeypatch.setattr(run_mod, "_open_lease", lambda _slot: (_ for _ in ()).throw(OSError("lease broken")))
        monkeypatch.setattr(run_mod.os, "_exit", _fake_os_exit)
        with pytest.raises(_SimulatedOsExit) as exc_run:
            run_mod._after_fork_in_child()
        assert exc_run.value.code == 1
        assert not rp_stream.closed and rp_path.is_file()
        # Restore entry so outer context manager cleans up parent lease normally.
        entry[0], entry[1], entry[2] = rp_stream, rp_path, os.getpid()
        monkeypatch.undo()

    # Case C: On POSIX, verify a REAL os.fork() child terminates with exit status 1 when lease fails!
    if hasattr(os, "fork"):
        from worktree_manager import _dual_layout_deps

        marker = tmp_path / "fork-child-should-not-run.txt"
        leases_path = runtime_root / dual_layout.LEASES_DIR
        script = (
            "import os, shutil\nfrom pathlib import Path\n"
            f"leases = Path({str(leases_path)!r})\n"
            "if leases.is_dir(): shutil.rmtree(leases)\n"
            "leases.write_text('blocked', encoding='utf-8')\n"
            "pid = os.fork()\n"
            "if pid == 0:\n"
            f"    Path({str(marker)!r}).write_text('BAD', encoding='utf-8')\n"
            "    os._exit(0)\n"
            "_, status = os.waitpid(pid, 0)\n"
            "assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 1, status\n"
        )
        proc = subprocess.run(
            [str(slot_python), "-c", script],
            capture_output=True, text=True, timeout=30,
            env=_dual_layout_deps.clean_subprocess_env(), check=False,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
        assert not marker.exists()


def test_posix_corrupt_non_shebang_console_wrapper_rejected_in_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 20 Finding 3: a POSIX console wrapper corrupted to `garbage\\n` (mode 0755)
    MUST be rejected by `_check_legacy_console_candidate` / rollback readiness so the
    incumbent selection remains unchanged."""
    slot_dir = tmp_path / "versions" / "1.0.0"
    wrapper = slot_dir / ".venv" / "bin" / "agent-dispatch"
    py_exe = slot_dir / ".venv" / "bin" / "python"
    wrapper.parent.mkdir(parents=True)
    py_exe.write_bytes(b"#!/bin/sh\n")
    wrapper.write_bytes(b"garbage\n")
    if os.name != "nt":
        wrapper.chmod(0o755)
    else:
        monkeypatch.setattr(os, "access", lambda *_a, **_kw: True)

    with pytest.raises(RuntimeError, match="unsupported executable format"):
        _dual_layout_runtime._check_legacy_console_candidate(
            wrapper, slot_dir=slot_dir, host_is_win=False, fallback_python=py_exe,
        )

    # Genuine ELF magic header is still accepted.
    wrapper.write_bytes(b"\x7fELF\x02\x01\x01\x00")
    probe_py, w_code, extra_mod = _dual_layout_runtime._check_legacy_console_candidate(
        wrapper, slot_dir=slot_dir, host_is_win=False, fallback_python=py_exe,
    )
    assert probe_py == py_exe and w_code is None and extra_mod is None


def test_legacy_command_with_distinct_import_module_name_passes_rollback_and_launch(
    tmp_path: Path,
) -> None:
    """Round 20 Finding 4: a legacy slot whose command name (`agent-remote-driver`) differs from
    its Python module (`agent_remote_driver_app:main`) MUST pass rollback readiness and execute
    cleanly via the stable launcher."""
    import hashlib as _hashlib
    import importlib.util as _importlib_util
    import json as _json

    runtime_root = tmp_path / "runtime" / ".agent-remote-driver"
    bin_dir = tmp_path / "bin"
    legacy_slot_id = "1.0.0"
    legacy_slot = runtime_root / "versions" / legacy_slot_id

    v1_src = tmp_path / "v1-ard"
    pkg1 = v1_src / "plugins" / "agent-remote-driver"
    (pkg1 / "src" / "agent_remote_driver_app").mkdir(parents=True)
    (pkg1 / "src" / "agent_remote_driver_app" / "__init__.py").write_text(
        'def main() -> int:\n    print("ard-legacy-ok:1.0.0")\n    return 0\n',
        encoding="utf-8",
    )
    (pkg1 / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-remote-driver"\nversion = "1.0.0"\n'
        '[project.scripts]\nagent-remote-driver = "agent_remote_driver_app:main"\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_remote_driver_app"]\n',
        encoding="utf-8",
    )

    resolved_v1 = dual_layout.resolve_domain_source(v1_src, "agent-remote-driver")
    assert resolved_v1 is not None
    _dual_layout_fs.copy_ordinary_tree(resolved_v1.path, legacy_slot)
    _dual_layout_runtime.build_slot_runtime(
        legacy_slot, resolved_v1, "agent-remote-driver", _dual_layout_runtime.host_platform(),
    )
    shutil.rmtree(legacy_slot / ".runtime-bootstrap", ignore_errors=True)
    for hook in (legacy_slot / ".venv").rglob("_dual_layout_slot_lease.*"):
        hook.unlink()
    if os.name == "nt":
        (legacy_slot / ".venv" / "Scripts" / "agent-remote-driver.cmd").unlink(missing_ok=True)
    (legacy_slot / "pyproject.toml").unlink()
    (legacy_slot / dual_layout.COMPLETE_MARKER).write_text(
        _json.dumps({
            "version": legacy_slot_id,
            "completed_at": "2026-01-01T00:00:00Z",
            "pid": os.getpid(),
            "payload_hash": _hashlib.sha256(b"ard-legacy-1.0.0").hexdigest(),
        }),
        encoding="utf-8",
    )
    (runtime_root / dual_layout.CURRENT_MARKER).write_text(f"{legacy_slot_id}\n", encoding="utf-8")

    # Upgrade to v2 so legacy 1.0.0 becomes rollback anchor.
    v2_src = tmp_path / "v2-ard"
    pkg2 = v2_src / "apps" / "remote-driver"
    (pkg2 / "src" / "agent_remote_driver_app").mkdir(parents=True)
    (pkg2 / "src" / "agent_remote_driver_app" / "__init__.py").write_text(
        'def main() -> int:\n    print("ard-v2-ok:2.0.0")\n    return 0\n',
        encoding="utf-8",
    )
    (pkg2 / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-remote-driver"\nversion = "2.0.0"\n'
        '[project.scripts]\nagent-remote-driver = "agent_remote_driver_app:main"\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_remote_driver_app"]\n',
        encoding="utf-8",
    )
    dual_layout.replace_domain_runtime(v2_src, "agent-remote-driver", runtime_root, bin_dir)

    # Rollback to legacy 1.0.0 MUST succeed without ModuleNotFoundError for agent_remote_driver!
    rolled = dual_layout.rollback_domain_runtime("agent-remote-driver", runtime_root, bin_dir)
    assert rolled.restored_slot == legacy_slot_id
    proc = _run_host_binstub(bin_dir, "agent-remote-driver")
    assert proc.returncode == 0, proc.stderr
    assert "ard-legacy-ok:1.0.0" in proc.stdout

    # Verify stable launcher's `_legacy_import_module` also resolves `agent_remote_driver_app`!
    launcher_path = runtime_root / dual_layout.LAUNCHER_SCRIPT
    spec = _importlib_util.spec_from_file_location("_test_r20_ard_launcher", launcher_path)
    assert spec is not None and spec.loader is not None
    lmod = _importlib_util.module_from_spec(spec)
    spec.loader.exec_module(lmod)
    assert lmod._legacy_import_module(legacy_slot) == "agent_remote_driver_app"


# ── Review Round 21 regressions (Findings 1–3) ───────────────────────────


def test_load_runtime_script_module_serializes_concurrent_init_and_cleans_up_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 21 Finding 1: concurrent callers of `load_runtime_script_module` MUST NOT observe
    a partially initialized module before `exec_module()` finishes, and failed initializations
    MUST be evicted from `sys.modules`."""
    from worktree_manager import _dual_layout_deps

    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    slow_script = scripts_dir / "slow_mod.py"
    slow_script.write_text(
        "import time\n"
        "time.sleep(0.2)\n"
        "READY_ATTR = 'fully-initialized'\n",
        encoding="utf-8",
    )
    failing_script = scripts_dir / "failing_mod.py"
    failing_script.write_text("PARTIAL = 1\nraise RuntimeError('init boom')\n", encoding="utf-8")

    monkeypatch.setattr(_dual_layout_deps, "runtime_scripts", lambda *_a, **_kw: scripts_dir)
    slow_name = "_test_r21_concurrent_slow_mod"
    fail_name = "_test_r21_failing_mod"
    sys.modules.pop(slow_name, None)
    sys.modules.pop(fail_name, None)

    barrier = threading.Barrier(2)
    observed: list[str] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            barrier.wait(timeout=10)
            mod = _dual_layout_deps.load_runtime_script_module("slow_mod.py", slow_name)
            observed.append(str(mod.READY_ATTR))
        except BaseException as exc:
            errors.append(exc)

    try:
        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join(timeout=30)
        t2.join(timeout=30)
        assert not errors, errors
        assert observed == ["fully-initialized", "fully-initialized"]

        with pytest.raises(RuntimeError, match="init boom"):
            _dual_layout_deps.load_runtime_script_module("failing_mod.py", fail_name)
        assert fail_name not in sys.modules
    finally:
        sys.modules.pop(slow_name, None)
        sys.modules.pop(fail_name, None)


def test_class_staticmethod_entrypoint_passes_replacement_and_legacy_rollback(
    tmp_path: Path,
) -> None:
    """Round 21 Finding 2: a class-scoped entrypoint (`class Entry: ...; Entry.main()`) MUST
    treat the class as unknown rather than memberless so both replacement and legacy rollback pass."""
    import hashlib as _hashlib
    import json as _json

    sentinel = tmp_path / "class-entry-ran.sentinel"
    src = tmp_path / "src-cls"
    pkg = src / "apps" / "dispatch"
    (pkg / "src" / "agent_dispatch").mkdir(parents=True)
    (pkg / "src" / "agent_dispatch" / "__init__.py").write_text("OK = True\n", encoding="utf-8")
    (pkg / "src" / "agent_dispatch" / "__main__.py").write_text(
        "import sys\nfrom pathlib import Path\n"
        f"SENTINEL = Path({str(sentinel)!r})\n"
        "class Entry:\n"
        "    @staticmethod\n"
        "    def main() -> int:\n"
        "        SENTINEL.write_text('RAN', encoding='utf-8')\n"
        "        print('class-entry-ok')\n"
        "        return 0\n"
        "if __name__ == '__main__':\n"
        "    sys.exit(Entry.main())\n",
        encoding="utf-8",
    )
    (pkg / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/agent_dispatch"]\n',
        encoding="utf-8",
    )

    rt_a = tmp_path / "rt-a" / ".agent-dispatch"
    bin_a = tmp_path / "bin-a"
    res_a = dual_layout.replace_domain_runtime(src, "agent-dispatch", rt_a, bin_a)
    assert dual_layout.slot_is_complete(rt_a, res_a.slot_id)
    assert not sentinel.exists()
    proc_a = _run_host_binstub(bin_a, "agent-dispatch")
    assert proc_a.returncode == 0, proc_a.stderr
    assert "class-entry-ok" in proc_a.stdout
    sentinel.unlink()

    # Legacy rollback with the same class entrypoint MUST also succeed!
    rt_b = tmp_path / "rt-b" / ".agent-dispatch"
    bin_b = tmp_path / "bin-b"
    legacy_slot_id = "1.0.0"
    legacy_slot = rt_b / "versions" / legacy_slot_id
    resolved = dual_layout.resolve_domain_source(src, "agent-dispatch")
    assert resolved is not None
    _dual_layout_fs.copy_ordinary_tree(resolved.path, legacy_slot)
    _dual_layout_runtime.build_slot_runtime(
        legacy_slot, resolved, "agent-dispatch", _dual_layout_runtime.host_platform(),
    )
    shutil.rmtree(legacy_slot / ".runtime-bootstrap", ignore_errors=True)
    for hook in (legacy_slot / ".venv").rglob("_dual_layout_slot_lease.*"):
        hook.unlink()
    if os.name == "nt":
        (legacy_slot / ".venv" / "Scripts" / "agent-dispatch.cmd").unlink(missing_ok=True)
    (legacy_slot / "pyproject.toml").unlink()
    (legacy_slot / dual_layout.COMPLETE_MARKER).write_text(
        _json.dumps({
            "version": legacy_slot_id,
            "completed_at": "2026-01-01T00:00:00Z",
            "pid": os.getpid(),
            "payload_hash": _hashlib.sha256(b"cls-legacy-1.0.0").hexdigest(),
        }),
        encoding="utf-8",
    )
    (rt_b / dual_layout.CURRENT_MARKER).write_text(f"{legacy_slot_id}\n", encoding="utf-8")

    v2_src = tmp_path / "v2"
    _make_package(v2_src, "apps/dispatch", name="agent-dispatch", version="2.0.0", marker="v2")
    dual_layout.replace_domain_runtime(v2_src, "agent-dispatch", rt_b, bin_b)
    rolled = dual_layout.rollback_domain_runtime("agent-dispatch", rt_b, bin_b)
    assert rolled.restored_slot == legacy_slot_id
    assert not sentinel.exists()


def test_windows_cmd_wrapper_preserves_explicit_exit_code_and_echo_output(
    tmp_path: Path,
) -> None:
    """Round 21 Finding 3: `_parse_windows_cmd_wrapper` MUST NOT drop meaningful batch
    statements like `exit /b 17` or `@echo banner`; those wrappers MUST execute through batch
    transport and preserve their exact exit code and stdout."""
    import importlib.util as _importlib_util

    runtime_root = tmp_path / "runtime" / ".agent-dispatch"
    runtime_root.mkdir(parents=True)
    launcher = runtime_root / dual_layout.LAUNCHER_SCRIPT
    launcher.write_text(_dual_layout_runtime.render_stable_launcher("agent-dispatch"), encoding="utf-8")

    slot1 = runtime_root / "versions" / "1.0.0-exit17"
    ep1 = slot1 / ".venv" / "Scripts" / "agent-dispatch.cmd"
    ep1.parent.mkdir(parents=True)
    helper = slot1 / "ok.py"
    helper.write_text("print('py-ran')\n", encoding="utf-8")
    ep1.write_text(
        "@echo off\r\n"
        f'"{sys.executable}" -I "{helper}" %*\r\n'
        "exit /b 17\r\n",
        encoding="utf-8",
    )

    slot2 = runtime_root / "versions" / "1.0.0-echo"
    ep2 = slot2 / ".venv" / "Scripts" / "agent-dispatch.cmd"
    ep2.parent.mkdir(parents=True)
    ep2.write_text(
        "@echo off\r\n"
        "@echo banner-line\r\n"
        f'"{sys.executable}" -I "{helper}" %*\r\n',
        encoding="utf-8",
    )

    # Cross-platform parser assertion: neither wrapper is eligible for direct-exec optimization!
    spec = _importlib_util.spec_from_file_location("_test_r21_cmd_parser", launcher)
    assert spec is not None and spec.loader is not None
    lmod = _importlib_util.module_from_spec(spec)
    spec.loader.exec_module(lmod)
    assert lmod._parse_windows_cmd_wrapper(ep1, slot1, []) is None
    assert lmod._parse_windows_cmd_wrapper(ep2, slot2, []) is None

    if os.name == "nt":
        from worktree_manager import _dual_layout_deps

        env = _dual_layout_deps.clean_subprocess_env()
        (runtime_root / dual_layout.SELECTION_MARKER).write_text(
            "CURRENT_SLOT=1.0.0-exit17\nROLLBACK_SLOT=\n", encoding="utf-8",
        )
        p1 = subprocess.run(
            [sys.executable, "-I", str(launcher)],
            capture_output=True, text=True, timeout=60, env=env, check=False,
        )
        assert p1.returncode == 17, f"rc={p1.returncode} stdout={p1.stdout!r} stderr={p1.stderr!r}"
        assert "py-ran" in p1.stdout

        (runtime_root / dual_layout.SELECTION_MARKER).write_text(
            "CURRENT_SLOT=1.0.0-echo\nROLLBACK_SLOT=\n", encoding="utf-8",
        )
        p2 = subprocess.run(
            [sys.executable, "-I", str(launcher)],
            capture_output=True, text=True, timeout=60, env=env, check=False,
        )
        assert p2.returncode == 0, f"stdout={p2.stdout!r} stderr={p2.stderr!r}"
        assert "banner-line" in p2.stdout and "py-ran" in p2.stdout
















