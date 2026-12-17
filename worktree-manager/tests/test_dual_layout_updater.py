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
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

import pytest

from worktree_manager import (
    _dual_layout_fs,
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
        broken_tree, "apps/dispatch", name="agent-dispatch", version="2.0.0-broken",
        marker="broken", broken_import=True,
    )
    with pytest.raises(RuntimeError, match="Readiness import probe failed"):
        dual_layout.replace_domain_runtime(
            broken_tree, "agent-dispatch", runtime_root, bin_dir, platform_name=platform_name,
        )
    assert dual_layout.read_selection(runtime_root).current_slot == res_v1.slot_id
    assert not list((runtime_root / "versions").glob("2.0.0-broken*"))

    # 3. Existing binstub repair restores damaged shims without touching slot or user state.
    damaged = bin_dir / ("agent-dispatch.cmd" if platform_name == "win32" else "agent-dispatch")
    damaged.write_text("CORRUPTED STUB", encoding="utf-8")
    repaired = dual_layout.repair_domain_binstubs(
        "agent-dispatch", runtime_root, bin_dir, platform_name=platform_name,
    )
    assert {p.name for p in repaired} == expected_stubs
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
