"""Focused tests for legacy-footprint forwarding shims and E9 app-footprint updates."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from worktree_manager import application_footprints as footprints
from worktree_manager import footprint_follow as follow
from worktree_manager import footprint_migration as migration
from worktree_manager import footprint_migration_shims as shims
from worktree_manager import runtime_source_update
from worktree_manager.runtime_source_config import RuntimeSource


def _seed_new_app(home: Path, app: str, version: str) -> Path:
    app_root = home / ".copilot-extensions" / "apps" / app
    slot = app_root / "versions" / version
    slot.mkdir(parents=True, exist_ok=True)
    (app_root / "current-version").write_text(version + "\n", encoding="utf-8")
    (slot / f"{app}.ps1").write_text("Write-Output 'new-ps1'\n", encoding="utf-8")
    (slot / f"{app}.sh").write_text("#!/bin/sh\necho new-sh\n", encoding="utf-8")
    (slot / f"{app}.cmd").write_text("@echo off\r\necho new-cmd\r\n", encoding="utf-8")
    py = slot / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    py.parent.mkdir(parents=True, exist_ok=True)
    py.write_text("# fake python\n", encoding="utf-8")
    if os.name != "nt":
        (slot / f"{app}.sh").chmod(0o755)
        py.chmod(0o755)
    return slot


def _set_selector(home: Path, value: str) -> None:
    path = home / ".copilot-extensions" / "install-footprint"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value + "\n", encoding="utf-8")


def test_selector_gate_never_overwrites_live_legacy_runtime(tmp_path: Path) -> None:
    _set_selector(tmp_path, "legacy")
    _seed_new_app(tmp_path, "worktree-manager", "0.9.17-dev1")
    legacy_slot = tmp_path / ".worktree-manager" / "versions" / "0.9.16-dev1"
    legacy_slot.mkdir(parents=True)
    legacy_ps1 = legacy_slot / "worktree-manager.ps1"
    legacy_ps1.write_text("# live legacy launcher\n", encoding="utf-8")

    result = shims.install(tmp_path)

    assert result == {"status": "skipped", "reason": "selector-not-new", "installed": 0}
    assert legacy_ps1.read_text(encoding="utf-8") == "# live legacy launcher\n"
    assert not shims.ledger_path(tmp_path).exists()


def test_flag_and_env_opt_out_skip_shims(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_selector(tmp_path, "new")
    _seed_new_app(tmp_path, "worktree-manager", "0.9.17-dev1")

    assert shims.install(tmp_path, enabled=False)["reason"] == "disabled"
    assert not shims.ledger_path(tmp_path).exists()

    monkeypatch.setenv(shims.OPT_OUT_ENV, "0")
    assert shims.install(tmp_path)["reason"] == "disabled"
    assert not shims.ledger_path(tmp_path).exists()

    args = migration._parser().parse_args(["migrate", "--apply", "--no-legacy-shims"])
    assert args.no_legacy_shims is True
    assert "--no-legacy-shims" in migration._runner_arguments(args, "sess-1")


def test_install_idempotence_and_byte_identical_rollback(tmp_path: Path) -> None:
    _set_selector(tmp_path, "new")
    _seed_new_app(tmp_path, "worktree-manager", "0.9.17-dev1")
    _seed_new_app(tmp_path, "agent-worktrees", "0.9.17-dev1")

    # Pre-existing legacy files (including a stale ~/.local/bin door referencing 0.9.16-dev1)
    legacy_bin = tmp_path / ".local" / "bin"
    legacy_bin.mkdir(parents=True)
    stale_door = legacy_bin / "worktree-manager.ps1"
    stale_bytes = b"& '$env:USERPROFILE\\.worktree-manager\\versions\\0.9.16-dev1\\worktree-manager.ps1' @args\r\n"
    stale_door.write_bytes(stale_bytes)

    # Already-new ~/.local/bin door must stay untouched
    new_door = legacy_bin / "agent-worktrees.ps1"
    new_door_bytes = b"# .copilot-extensions\\apps\\agent-worktrees\\versions\\0.9.17-dev1\r\n"
    new_door.write_bytes(new_door_bytes)

    # Existing legacy resolve-runtime (non-follow-aware) should be shimmed and backed up
    aw_bin = tmp_path / ".agent-worktrees" / "bin"
    aw_bin.mkdir(parents=True)
    legacy_rr = aw_bin / "resolve-runtime.ps1"
    legacy_rr_bytes = b"# original legacy resolve-runtime\r\n"
    legacy_rr.write_bytes(legacy_rr_bytes)

    first = shims.install(tmp_path)
    assert first["status"] == "installed"
    assert first["installed"] > 0

    # Shims cover referenced missing slot 0.9.16-dev1, stale door, and resolve-runtime
    missing_slot_ps1 = tmp_path / ".worktree-manager" / "versions" / "0.9.16-dev1" / "worktree-manager.ps1"
    assert missing_slot_ps1.is_file()
    assert shims.is_shim_bytes(missing_slot_ps1.read_bytes())
    assert shims.is_shim_bytes(stale_door.read_bytes())
    assert shims.is_shim_bytes(legacy_rr.read_bytes())
    # Already-new door was NOT overwritten
    assert new_door.read_bytes() == new_door_bytes

    # Second install is idempotent and does not clobber original backups
    ledger_before = json.loads(shims.ledger_path(tmp_path).read_text(encoding="utf-8"))
    second = shims.install(tmp_path)
    assert second["status"] == "installed"
    ledger_after = json.loads(shims.ledger_path(tmp_path).read_text(encoding="utf-8"))
    assert ledger_after == ledger_before

    # Rollback removes newly-created shims and restores overwritten files byte-for-byte
    removed = shims.remove(tmp_path)
    assert removed["status"] == "removed"
    assert stale_door.read_bytes() == stale_bytes
    assert legacy_rr.read_bytes() == legacy_rr_bytes
    assert new_door.read_bytes() == new_door_bytes
    assert not missing_slot_ps1.exists()
    assert not shims.ledger_path(tmp_path).exists()
    assert not shims.backup_dir(tmp_path).exists()


def test_preserves_existing_follow_aware_resolve_runtime(tmp_path: Path) -> None:
    _set_selector(tmp_path, "new")
    _seed_new_app(tmp_path, "agent-worktrees", "0.9.17-dev1")
    aw_bin = tmp_path / ".agent-worktrees" / "bin"
    aw_bin.mkdir(parents=True)
    rr_ps1 = aw_bin / "resolve-runtime.ps1"
    follow_bytes = f"# {follow.MARKER}\n# real follow-aware resolver\n".encode()
    rr_ps1.write_bytes(follow_bytes)

    shims.install(tmp_path)

    assert rr_ps1.read_bytes() == follow_bytes


def test_real_consumer_legacy_path_and_env_reaches_new_runtime(tmp_path: Path) -> None:
    """Real subprocess: pre-switch env + legacy version path reaches the new slot."""
    _set_selector(tmp_path, "new")
    slot = _seed_new_app(tmp_path, "worktree-manager", "0.9.17-dev1")
    _seed_new_app(tmp_path, "agent-worktrees", "0.9.17-dev1")

    # Seed a stale ~/.local/bin door pointing at legacy 0.9.16-dev1
    local_bin = tmp_path / ".local" / "bin"
    local_bin.mkdir(parents=True)
    (local_bin / "worktree-manager.ps1").write_text(
        "& \"$env:USERPROFILE\\.worktree-manager\\versions\\0.9.16-dev1\\worktree-manager.ps1\" @args\n",
        encoding="utf-8",
    )

    if os.name == "nt":
        shell = shutil.which("pwsh") or shutil.which("powershell")
        if not shell:
            pytest.skip("PowerShell not available")
        (slot / "worktree-manager.ps1").write_text(
            "Write-Output \"ROOT=$env:WORKTREE_MANAGER_ROOT\"\n"
            "Write-Output \"ENGINE=$env:WORKTREE_MANAGER_ENGINE_ARGV\"\n"
            "Write-Output \"ARGS=$($args -join ',')\"\n"
            "exit 7\n",
            encoding="utf-8",
        )
        shims.install(tmp_path)
        legacy_slot_ps1 = (
            tmp_path / ".worktree-manager" / "versions" / "0.9.16-dev1" / "worktree-manager.ps1"
        )
        env = {
            **os.environ,
            "USERPROFILE": str(tmp_path),
            "HOME": str(tmp_path),
            "WORKTREE_MANAGER_ROOT": str(tmp_path / ".worktree-manager"),
            "WORKTREE_MANAGER_ENGINE_ARGV": str(
                tmp_path / ".agent-worktrees" / "versions" / "0.1" / "python.exe"
            ),
        }
        proc = subprocess.run(
            [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(legacy_slot_ps1), "alpha", "beta"],
            env=env, capture_output=True, text=True, timeout=30, check=False,
        )
        assert proc.returncode == 7, proc.stderr
        expected_root = str(tmp_path / ".copilot-extensions" / "apps" / "worktree-manager")
        assert f"ROOT={expected_root}" in proc.stdout
        assert "ENGINE=\n" in proc.stdout.replace("\r\n", "\n")
        assert "ARGS=alpha,beta" in proc.stdout

        # Also verify resolve-runtime.ps1 dot-source contract (explicit + default root + AwPy alias)
        rr_ps1 = tmp_path / ".agent-worktrees" / "bin" / "resolve-runtime.ps1"
        rr_proc = subprocess.run(
            [
                shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
                (
                    f"$env:AGENT_RT_ROOT = '{tmp_path / '.worktree-manager'}'; "
                    f". '{rr_ps1}'; "
                    'Write-Output "PY=$AgentRtPy"; Write-Output "AW=$AwPy"; Write-Output "RT=$env:AGENT_RT_ROOT"'
                ),
            ],
            env=env, capture_output=True, text=True, timeout=30, check=False,
        )
        assert rr_proc.returncode == 0, rr_proc.stderr
        assert str(slot / ".venv" / "Scripts" / "python.exe") in rr_proc.stdout
        assert f"AW={slot / '.venv' / 'Scripts' / 'python.exe'}" in rr_proc.stdout
        assert f"RT={expected_root}" in rr_proc.stdout

        # Default root (AGENT_RT_ROOT unset) resolves agent-worktrees and sets AwPy
        rr_default = subprocess.run(
            [
                shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
                (
                    "Remove-Item Env:AGENT_RT_ROOT -ErrorAction SilentlyContinue; "
                    f". '{rr_ps1}'; "
                    'Write-Output "AW=$AwPy"'
                ),
            ],
            env=env, capture_output=True, text=True, timeout=30, check=False,
        )
        assert rr_default.returncode == 0, rr_default.stderr
        aw_py = (
            tmp_path / ".copilot-extensions" / "apps" / "agent-worktrees"
            / "versions" / "0.9.17-dev1" / ".venv" / "Scripts" / "python.exe"
        )
        assert f"AW={aw_py}" in rr_default.stdout

        # CMD shim remaps ROOT, HOME, and INSTALL_DIR (including legacy descendants)
        # AND preserves literal '!' in arguments without delayed-expansion mangling.
        (slot / "worktree-manager.cmd").write_text(
            "@echo off\r\n"
            "setlocal DisableDelayedExpansion\r\n"
            "echo ROOT=%WORKTREE_MANAGER_ROOT%\r\n"
            "echo HOME=%WORKTREE_MANAGER_HOME%\r\n"
            "echo INSTALL=%WORKTREE_MANAGER_INSTALL_DIR%\r\n"
            "echo ARGS=%*\r\n"
            "exit /b 9\r\n",
            encoding="utf-8",
        )
        legacy_slot_cmd = (
            tmp_path / ".worktree-manager" / "versions" / "0.9.16-dev1" / "worktree-manager.cmd"
        )
        cmd_env = {
            **env,
            "WORKTREE_MANAGER_ROOT": str(tmp_path / ".worktree-manager"),
            "WORKTREE_MANAGER_HOME": str(tmp_path / ".worktree-manager" / "sub"),
            "WORKTREE_MANAGER_INSTALL_DIR": str(tmp_path / ".worktree-manager"),
            "BANGVAR": "EXPANDED",
        }
        cmd_proc = subprocess.run(
            ["cmd.exe", "/c", str(legacy_slot_cmd), "hello!", "!BANGVAR!"],
            env=cmd_env, capture_output=True, text=True, timeout=30, check=False,
        )
        assert cmd_proc.returncode == 9, cmd_proc.stderr
        assert f"ROOT={expected_root}" in cmd_proc.stdout
        assert f"HOME={expected_root}\\sub" in cmd_proc.stdout
        assert f"INSTALL={expected_root}" in cmd_proc.stdout
        assert "ARGS=hello! !BANGVAR!" in cmd_proc.stdout

        # PS1 shim: descendant suffix preservation, unpinned declared root_environment,
        # pipeline-input capability marker and $input forwarding.
        logger_slot = _seed_new_app(tmp_path, "agent-logger", "0.8.1")
        (logger_slot / "application.json").write_text(
            '{"name": "agent-logger", "root_environment": "AGENT_LOGGER_HOME"}\n',
            encoding="utf-8",
        )
        (logger_slot / "agent-logger.ps1").write_text(
            "$piped = @($input) -join ','\n"
            'Write-Output "LHOME=$env:AGENT_LOGGER_HOME"\n'
            'Write-Output "PIPED=$piped"\n',
            encoding="utf-8",
        )
        shims.install(tmp_path)
        logger_shim = tmp_path / ".agent-logger" / "versions" / "0.8.1" / "agent-logger.ps1"
        assert shims.PIPELINE_INPUT_CAPABILITY in logger_shim.read_text(encoding="utf-8")
        expected_logger = str(tmp_path / ".copilot-extensions" / "apps" / "agent-logger")
        unpinned_env = {k: v for k, v in env.items() if k != "AGENT_LOGGER_HOME"}
        ps_unpinned = subprocess.run(
            [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", f"'msg1','msg2' | & '{logger_shim}'"],
            env=unpinned_env, capture_output=True, text=True, timeout=30, check=False,
        )
        assert ps_unpinned.returncode == 0, ps_unpinned.stderr
        assert f"LHOME={expected_logger}" in ps_unpinned.stdout
        assert "PIPED=msg1,msg2" in ps_unpinned.stdout

        desc_env = {**unpinned_env, "AGENT_LOGGER_HOME": str(tmp_path / ".agent-logger" / "sub")}
        ps_desc = subprocess.run(
            [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(logger_shim)],
            env=desc_env, capture_output=True, text=True, timeout=30, check=False,
        )
        assert ps_desc.returncode == 0, ps_desc.stderr
        assert f"LHOME={expected_logger}\\sub" in ps_desc.stdout
    else:
        (slot / "worktree-manager.sh").write_text(
            "#!/bin/sh\n"
            "printf 'ROOT=%s\\n' \"$WORKTREE_MANAGER_ROOT\"\n"
            "printf 'HOME=%s\\n' \"${WORKTREE_MANAGER_HOME:-}\"\n"
            "printf 'ENGINE=%s\\n' \"${WORKTREE_MANAGER_ENGINE_ARGV:-}\"\n"
            "printf 'ARGS=%s\\n' \"$*\"\n"
            "exit 7\n",
            encoding="utf-8",
        )
        (slot / "worktree-manager.sh").chmod(0o755)
        logger_slot = _seed_new_app(tmp_path, "agent-logger", "0.8.1")
        (logger_slot / "application.json").write_text(
            '{"name": "agent-logger", "root_environment": "AGENT_LOGGER_HOME"}\n',
            encoding="utf-8",
        )
        (logger_slot / "agent-logger.sh").write_text(
            "#!/bin/sh\nprintf 'LHOME=%s\\n' \"${AGENT_LOGGER_HOME:-}\"\n",
            encoding="utf-8",
        )
        (logger_slot / "agent-logger.sh").chmod(0o755)
        shims.install(tmp_path)
        legacy_slot_sh = (
            tmp_path / ".worktree-manager" / "versions" / "0.9.16-dev1" / "worktree-manager.sh"
        )
        env = {
            **os.environ,
            "HOME": str(tmp_path),
            "WORKTREE_MANAGER_ROOT": str(tmp_path / ".worktree-manager"),
            "WORKTREE_MANAGER_HOME": str(tmp_path / ".worktree-manager" / "sub"),
            "WORKTREE_MANAGER_ENGINE_ARGV": str(tmp_path / ".agent-worktrees" / "versions" / "0.1" / "python"),
        }
        proc = subprocess.run(
            ["/bin/sh", str(legacy_slot_sh), "alpha", "beta"],
            env=env, capture_output=True, text=True, timeout=30, check=False,
        )
        assert proc.returncode == 7, proc.stderr
        expected_root = str(tmp_path / ".copilot-extensions" / "apps" / "worktree-manager")
        assert f"ROOT={expected_root}" in proc.stdout
        assert f"HOME={expected_root}/sub" in proc.stdout
        assert "ENGINE=\n" in proc.stdout
        assert "ARGS=alpha beta" in proc.stdout

        unpinned_env = {k: v for k, v in env.items() if k != "AGENT_LOGGER_HOME"}
        logger_sh = tmp_path / ".agent-logger" / "versions" / "0.8.1" / "agent-logger.sh"
        unpinned_proc = subprocess.run(
            ["/bin/sh", str(logger_sh)],
            env=unpinned_env, capture_output=True, text=True, timeout=30, check=False,
        )
        assert unpinned_proc.returncode == 0, unpinned_proc.stderr
        assert f"LHOME={tmp_path / '.copilot-extensions' / 'apps' / 'agent-logger'}" in unpinned_proc.stdout

        rr_sh = tmp_path / ".agent-worktrees" / "bin" / "resolve-runtime.sh"
        rr_proc = subprocess.run(
            [
                "/bin/sh", "-c",
                (
                    f'AGENT_RT_ROOT="{tmp_path / ".worktree-manager"}"; '
                    f'. "{rr_sh}"; printf "PY=%s\\nRT=%s\\n" "$AGENT_RT_PY" "$AGENT_RT_ROOT"'
                ),
            ],
            env=env, capture_output=True, text=True, timeout=30, check=False,
        )
        assert rr_proc.returncode == 0, rr_proc.stderr
        assert f"PY={slot / '.venv' / 'bin' / 'python'}" in rr_proc.stdout
        assert f"RT={expected_root}" in rr_proc.stdout


def test_e9_effective_selection_preserves_independent_runtime_source_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    marketplace = RuntimeSource("marketplace")
    monkeypatch.setattr(footprints, "install_footprint", lambda _home=None: "legacy")
    assert runtime_source_update._effective_selection(marketplace) is None

    monkeypatch.setattr(footprints, "install_footprint", lambda _home=None: "new")
    from worktree_manager import source_config

    # Configuring Manager [source] with ref=dev and a fork must NOT bleed into
    # the independent RuntimeSource marketplace policy or synthesize allow_dev=True.
    monkeypatch.setattr(source_config, "resolved_repo", lambda: "https://github.com/fork/copilot-extensions.git")
    monkeypatch.setattr(source_config, "resolved_ref", lambda: "dev")
    effective = runtime_source_update._effective_selection(marketplace)
    assert effective is not None
    assert effective.channel == "main"
    assert effective.allow_dev is False
    assert effective.repo == marketplace.repo


def test_e9_targets_refuse_pre_fix_engine_and_exclude_ssh_carriers_on_new_footprint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(footprints, "install_footprint", lambda _home=None: "new")
    def _row(name: str) -> dict[str, object]:
        return {
            "id": name, "title": name, "kind": "universal", "enabled": "yes",
            "installed": True, "payload": "1.0.0", "selected": "1.0.0",
            "running": "1.0.0", "source": "marketplace", "updatable": True, "limitation": "",
        }

    base_inventory = {
        "contract": 1,
        "entries": [_row("agent-worktrees"), _row("agent-ssh"), _row("agent-logger")],
        "runtime_sources": {
            "schema": runtime_source_update.SCHEMA,
            "version": runtime_source_update.CONTRACT,
        },
    }
    # Mixed-version: Manager upgraded first (or Worktrees rolled back to pre-fix)
    # lacks application_footprint_targeting -> refuse before installation.
    with pytest.raises(ValueError, match="application-footprint targeting"):
        runtime_source_update._targets(base_inventory, [])

    # Footprint-aware engine is accepted and SSH carriers stay excluded.
    aware_inventory: dict[str, Any] = {
        "contract": 1,
        "entries": base_inventory["entries"],
        "runtime_sources": {
            "schema": "copilot-extensions.prepared-runtime-sources",
            "version": 2,
            "prepared_install_source": 1,
            "application_footprint_targeting": 1,
            "target_contract": {
                "schema": "copilot-extensions.runtime-source-target", "version": 1,
            },
        },
    }
    assert runtime_source_update._targets(aware_inventory, []) == [
        "agent-logger", "agent-worktrees",
    ]


def test_agent_worktrees_slot_shims_enforce_fence_in_all_shell_variants(
    tmp_path: Path,
) -> None:
    """Worktrees slot/bin shims honor canonical raise_fence(), owner/expiry/recovery, and front-door exit codes."""
    from worktree_manager import footprint_follow as follow

    def _write(path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    home = tmp_path
    _write(home / ".copilot-extensions" / "install-footprint", "new\n")
    _write(home / ".copilot-extensions" / "apps" / "agent-worktrees" / "current-version", "2.0.0\n")
    new_slot = home / ".copilot-extensions" / "apps" / "agent-worktrees" / "versions" / "2.0.0"
    _write(new_slot / "agent-worktrees.ps1", "Write-Output 'new-slot-ok'\nexit 0\n")
    _write(new_slot / "agent-worktrees.cmd", "@echo new-slot-ok\r\n@exit /b 0\r\n")
    new_sh = new_slot / "agent-worktrees.sh"
    _write(new_sh, "#!/bin/sh\necho new-slot-ok\nexit 0\n")
    if os.name != "nt":
        new_sh.chmod(0o755)
    _write(home / ".agent-worktrees" / "current-version", "1.0.0\n")
    _write(home / ".agent-worktrees" / "versions" / "1.0.0" / "agent-worktrees.ps1", "old")
    shims.install(home)

    slot = home / ".agent-worktrees" / "versions" / "1.0.0"
    for name in ("agent-worktrees.ps1", "agent-worktrees.sh", "agent-worktrees.cmd"):
        text = (slot / name).read_text(encoding="utf-8")
        assert "COPILOT_FOOTPRINT_FENCE_OWNER" in text
        assert "recovery" in text
        assert "fence.json" not in text

    # Raise canonical fence via follow.raise_fence() and verify active/owner/expired/recovery.
    follow.raise_fence(home, "mig-owner-1", 60.0)
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home)}
    owner_env = {**env, follow.FENCE_OWNER_ENV: "mig-owner-1"}
    if os.name == "nt":
        shell = shutil.which("pwsh") or shutil.which("powershell")
        assert shell is not None
        ps1_cmd = [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(slot / "agent-worktrees.ps1")]
        cmd_cmd = ["cmd.exe", "/d", "/c", str(slot / "agent-worktrees.cmd")]
        # Active fence refuses with exit 126.
        assert subprocess.run(ps1_cmd, env=env, capture_output=True, text=True, check=False).returncode == 126
        assert subprocess.run(cmd_cmd, env=env, capture_output=True, text=True, check=False).returncode == 126
        # Matching fence owner bypasses fence and reaches the new slot.
        res_ps1_own = subprocess.run(ps1_cmd, env=owner_env, capture_output=True, text=True, check=False)
        assert res_ps1_own.returncode == 0 and "new-slot-ok" in res_ps1_own.stdout
        res_cmd_own = subprocess.run(cmd_cmd, env=owner_env, capture_output=True, text=True, check=False)
        assert res_cmd_own.returncode == 0 and "new-slot-ok" in res_cmd_own.stdout
        # Expired fence allows entry.
        _write(home / ".copilot-extensions" / "footprint-migration" / "fence", f"{os.getpid()} 1 mig-owner-1\n")
        assert subprocess.run(ps1_cmd, env=env, capture_output=True, text=True, check=False).returncode == 0
        assert subprocess.run(cmd_cmd, env=env, capture_output=True, text=True, check=False).returncode == 0
        follow.lower_fence(home, "mig-owner-1")
        # Recovery marker with invalid selector refuses with exit 126.
        _write(home / ".copilot-extensions" / "footprint-migration" / "recovery", "mig-owner-1\n")
        _write(home / ".copilot-extensions" / "install-footprint", "corrupt\n")
        assert subprocess.run(ps1_cmd, env=env, capture_output=True, text=True, check=False).returncode == 126
        assert subprocess.run(cmd_cmd, env=env, capture_output=True, text=True, check=False).returncode == 126
        _write(home / ".copilot-extensions" / "install-footprint", "new\n")
        # Front door delegation in CMD preserves nonzero exit code (e.g. exit 7, not 0).
        _write(home / ".local" / "bin" / "agent-worktrees.cmd", "@echo front-door-fail\r\n@exit /b 7\r\n")
        res_cmd_door = subprocess.run(cmd_cmd, env=env, capture_output=True, text=True, check=False)
        assert res_cmd_door.returncode == 7, res_cmd_door.stdout + res_cmd_door.stderr
        assert "front-door-fail" in res_cmd_door.stdout
        # Front door delegation in PS1.
        _write(home / ".local" / "bin" / "agent-worktrees.ps1", "Write-Output 'front-door-hit'\nexit 0\n")
        res_door = subprocess.run(ps1_cmd, env=env, capture_output=True, text=True, check=False)
        assert res_door.returncode == 0 and "front-door-hit" in res_door.stdout
    else:
        sh_cmd = [str(slot / "agent-worktrees.sh")]
        assert subprocess.run(sh_cmd, env=env, capture_output=True, text=True, check=False).returncode == 126
        res_sh_own = subprocess.run(sh_cmd, env=owner_env, capture_output=True, text=True, check=False)
        assert res_sh_own.returncode == 0 and "new-slot-ok" in res_sh_own.stdout
        _write(home / ".copilot-extensions" / "footprint-migration" / "fence", f"{os.getpid()} 1 mig-owner-1\n")
        assert subprocess.run(sh_cmd, env=env, capture_output=True, text=True, check=False).returncode == 0
        follow.lower_fence(home, "mig-owner-1")
        _write(home / ".copilot-extensions" / "footprint-migration" / "recovery", "mig-owner-1\n")
        _write(home / ".copilot-extensions" / "install-footprint", "corrupt\n")
        assert subprocess.run(sh_cmd, env=env, capture_output=True, text=True, check=False).returncode == 126


def test_missing_resolver_installs_canonical_follow_aware_and_fallback_omits_marker(
    tmp_path: Path,
) -> None:
    """Missing legacy resolvers get canonical follow-aware copies when available; fallbacks omit MARKER."""
    from worktree_manager import footprint_follow as follow

    def _write(path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    # 1. Without a canonical source in the app slot, fallback shims must NOT advertise follow.MARKER.
    home_fb = tmp_path / "fallback"
    _write(home_fb / ".copilot-extensions" / "install-footprint", "new\n")
    _write(home_fb / ".copilot-extensions" / "apps" / "agent-worktrees" / "current-version", "2.0.0\n")
    shims.install(home_fb)
    for name in ("resolve-runtime.ps1", "resolve-runtime.sh"):
        text = (home_fb / ".agent-worktrees" / "bin" / name).read_text(encoding="utf-8")
        assert follow.MARKER not in text, name

    # 2. With a canonical follow-aware source in the app slot, shims.install() installs those canonical
    #    files (preserving fence admission) and shims.remove() cleanly removes them on rollback.
    home_can = tmp_path / "canonical"
    _write(home_can / ".copilot-extensions" / "install-footprint", "new\n")
    _write(home_can / ".copilot-extensions" / "apps" / "agent-worktrees" / "current-version", "2.0.0\n")
    scripts_dir = (
        home_can / ".copilot-extensions" / "apps" / "agent-worktrees" / "versions" / "2.0.0" / "scripts"
    )
    canonical_ps1 = f"# {follow.MARKER}\n# canonical-ps1-fence-aware\n"
    canonical_sh = f"#!/bin/sh\n# {follow.MARKER}\n# canonical-sh-fence-aware\n"
    _write(scripts_dir / "resolve-runtime.ps1", canonical_ps1)
    _write(scripts_dir / "resolve-runtime.sh", canonical_sh)

    shims.install(home_can)
    assert (home_can / ".agent-worktrees" / "bin" / "resolve-runtime.ps1").read_text(encoding="utf-8") == canonical_ps1
    assert (home_can / ".agent-worktrees" / "bin" / "resolve-runtime.sh").read_text(encoding="utf-8") == canonical_sh

    removed = shims.remove(home_can)
    assert removed["removed"] >= 2
    assert not (home_can / ".agent-worktrees" / "bin" / "resolve-runtime.ps1").exists()
    assert not (home_can / ".agent-worktrees" / "bin" / "resolve-runtime.sh").exists()


def test_rollback_partial_shim_removal_failure_reinstates_or_holds_maintenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rollback shims.remove() failure reinstates forwarding, or holds maintenance if reinstatement fails."""
    from _footprint_migration_fixtures import FakeSteps, isolate_home, legacy_profile, run

    from worktree_manager import footprint_migration as migration

    # Case A: shims.remove() raises, reinstatement succeeds -> forwarding restored, resume allowed.
    dir_a = tmp_path / "case_a"
    dir_a.mkdir()
    home_a = isolate_home(dir_a, monkeypatch)
    legacy_profile(home_a)
    steps_a = FakeSteps(home_a)
    assert run(migration.apply, home_a, steps_a)["outcome"] == "applied"

    reinstated: list[Path] = []

    def _reinstate(h: Path, **_kw: object) -> dict[str, str]:
        reinstated.append(h)
        return {"status": "installed"}

    monkeypatch.setattr(shims, "remove", lambda _h: (_ for _ in ()).throw(OSError("partial remove")))
    monkeypatch.setattr(shims, "install", _reinstate)
    res_a = run(migration.rollback, home_a, FakeSteps(home_a))
    assert res_a["outcome"] == "failed"
    assert reinstated == [home_a]

    # Case B: shims.remove() raises AND reinstatement also raises -> maintenance held, no resume.
    monkeypatch.undo()
    dir_b = tmp_path / "case_b"
    dir_b.mkdir()
    home_b = isolate_home(dir_b, monkeypatch)
    legacy_profile(home_b)
    assert run(migration.apply, home_b, FakeSteps(home_b))["outcome"] == "applied"
    steps_b = FakeSteps(home_b)
    monkeypatch.setattr(shims, "remove", lambda _h: (_ for _ in ()).throw(OSError("partial remove")))
    monkeypatch.setattr(shims, "install", lambda _h, **_kw: (_ for _ in ()).throw(OSError("reinstate boom")))
    res_b = run(migration.rollback, home_b, steps_b)
    assert res_b["outcome"] == "failed"
    assert res_b["uncertain"] == "legacy-shims-uncertain"
    assert "keep 'new'" in res_b["recovery"]
    assert "repair the new-footprint forwarding shims" in res_b["recovery"]
    assert "resume" not in steps_b.calls, steps_b.calls
    assert (home_b / ".copilot-extensions" / "maintenance").is_file()


def test_rollback_switch_compensation_shim_reinstall_failure_holds_maintenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If rollback removes shims, switch fails back to new, and reinstall fails, hold maintenance."""
    from _footprint_migration_fixtures import FakeSteps, isolate_home, legacy_profile, run

    from worktree_manager import footprint_migration as migration

    home = isolate_home(tmp_path, monkeypatch)
    legacy_profile(home)
    assert run(migration.apply, home, FakeSteps(home))["outcome"] == "applied"

    class FailingRollbackVerifySteps(FakeSteps):
        def verify(self, context: Any) -> list[dict[str, Any]]:
            return [{"reason": "forced-rollback-verify-failure"}]

    steps = FailingRollbackVerifySteps(home)
    monkeypatch.setattr(shims, "remove", lambda _h: {"status": "removed", "removed": 1, "restored": 0})
    monkeypatch.setattr(shims, "install", lambda _h, **_kw: (_ for _ in ()).throw(OSError("reinstall boom")))

    result = run(migration.rollback, home, steps)
    assert result["outcome"] == "failed", result
    assert result["uncertain"] == "legacy-shims-uncertain"
    assert "keep 'new'" in result["recovery"]
    assert "repair the new-footprint forwarding shims" in result["recovery"]
    assert "resume" not in steps.calls, steps.calls
    assert (home / ".copilot-extensions" / "maintenance").is_file()


def test_failed_shim_restoration_during_switch_rollback_holds_maintenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If shims.remove() fails during forward-switch compensation, hold maintenance and do not resume."""
    from _footprint_migration_fixtures import FakeSteps, isolate_home, legacy_profile, run

    from worktree_manager import footprint_migration as migration

    home = isolate_home(tmp_path, monkeypatch)
    legacy_profile(home)

    class FailingVerifySteps(FakeSteps):
        def verify(self, context: Any) -> list[dict[str, Any]]:
            return [{"reason": "forced-verify-failure"}]

    steps = FailingVerifySteps(home)
    monkeypatch.setattr(shims, "install", lambda _h: {"status": "installed", "installed": 1, "files": []})

    def boom(_h: Path) -> dict[str, Any]:
        raise OSError("injected shim restoration failure")

    monkeypatch.setattr(shims, "remove", boom)

    result = run(migration.apply, home, steps)
    assert result["outcome"] == "failed", result
    assert result["uncertain"] == "legacy-shims-uncertain"
    assert "keep 'legacy'" in result["recovery"]
    assert "restore the legacy launchers" in result["recovery"]
    assert "resume" not in steps.calls, steps.calls
    assert (home / ".copilot-extensions" / "maintenance").is_file()


def test_repair_installation_accepts_marketplace_new_footprint_effective_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """With install-footprint=new and marketplace policy, _repair_installation routes to apps/agent-worktrees."""
    from types import SimpleNamespace

    from worktree_manager import (
        application_footprints,
        footprint_migration_shims,
        runtime_source_config,
        runtime_source_prepare,
        runtime_source_update,
        self_install,
        update_bootstrap,
    )

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    monkeypatch.setattr(self_install, "default_root", lambda: tmp_path / "wm-root")
    monkeypatch.setattr(application_footprints, "install_footprint", lambda *_a, **_kw: "new")
    monkeypatch.setattr(
        runtime_source_config,
        "configured_source",
        lambda: runtime_source_config.RuntimeSource("marketplace"),
    )
    effective = runtime_source_update.effective_selection(runtime_source_config.configured_source())
    assert effective == runtime_source_config.RuntimeSource("main")

    # Legacy incumbent/installer must never run on the new application footprint.
    monkeypatch.setattr(
        update_bootstrap,
        "_incumbent",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("legacy _incumbent called")),
    )
    monkeypatch.setattr(
        update_bootstrap,
        "_invoke",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("legacy _invoke called")),
    )

    recorded: dict[str, Any] = {}
    prepared_footprint = tmp_path / "prepared-footprint"
    prepared_footprint.mkdir()
    monkeypatch.setattr(runtime_source_prepare, "preparer", lambda: "fake-preparer")
    def fake_prepare(
        _p: Any, _rs: Any, _dest: Path, **kw: Any,
    ) -> Path:
        recorded["prepare_applications"] = kw.get("applications")
        return prepared_footprint

    monkeypatch.setattr(runtime_source_prepare, "prepare_footprint", fake_prepare)

    def fake_plan(fp: Path, apps_root: Path, *, selected: tuple[str, ...]) -> tuple[Any, ...]:
        recorded["plan_footprint"] = fp
        recorded["plan_apps_root"] = apps_root
        recorded["plan_selected"] = selected
        return (SimpleNamespace(name="agent-worktrees", version="0.9.99-dev1", root=apps_root / "agent-worktrees"),)

    def fake_select(app: Any, current: str | None, **_kw: Any) -> Any:
        recorded["select_generation"] = (app.name, current)
        return SimpleNamespace(name=app.name, version="0.9.99-dev1.repair.abc", root=app.root)

    def fake_install(apps: tuple[Any, ...], *, stage: bool, deadline: float) -> None:
        recorded["installed"] = ([(a.name, a.version) for a in apps], stage)
        assert deadline > 0
        target = apps[0].root
        target.mkdir(parents=True, exist_ok=True)
        (target / "current-version").write_text(f"{apps[0].version}\n", encoding="utf-8")

    monkeypatch.setattr(application_footprints, "plan", fake_plan)
    monkeypatch.setattr(application_footprints, "select_generation", fake_select)
    monkeypatch.setattr(application_footprints, "install", fake_install)
    monkeypatch.setattr(
        footprint_migration_shims,
        "install",
        lambda h, **_kw: recorded.setdefault("shims_home", h),
    )

    fake_resolved = SimpleNamespace(selection=effective)
    result = update_bootstrap._repair_installation(tmp_path, runtime_source=fake_resolved)  # type: ignore[arg-type]
    assert result.exit_code == 0, capsys.readouterr().err
    assert recorded["prepare_applications"] == ("agent-worktrees",)
    assert recorded["plan_apps_root"] == home / ".copilot-extensions" / "apps"
    assert recorded["plan_selected"] == ("agent-worktrees",)
    assert recorded["select_generation"] == ("agent-worktrees", None)
    assert recorded["installed"] == ([("agent-worktrees", "0.9.99-dev1.repair.abc")], False)
    assert recorded["shims_home"] == home


def test_engine_repair_allocates_fresh_generation_when_existing_slot_is_damaged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the installed agent-worktrees slot is damaged (e.g. bin/setup.sh deleted), repair selects a fresh .repair.<hex> generation."""
    import importlib
    from types import SimpleNamespace

    from worktree_manager import (
        application_footprints,
        footprint_migration_shims,
        runtime_application_inputs,
        runtime_source_prepare,
        self_install,
        update_bootstrap,
    )

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    (home / ".copilot-extensions").mkdir(parents=True, exist_ok=True)
    (home / ".copilot-extensions" / "install-footprint").write_text("new\n", encoding="utf-8")
    apps_root = home / ".copilot-extensions" / "apps"

    # Build a valid prepared source tree for agent-worktrees with bin/setup.sh.
    version = "0.9.99-dev1"
    source_slot = tmp_path / "prepared-footprint" / "apps" / "agent-worktrees"
    (source_slot / "bin").mkdir(parents=True, exist_ok=True)
    (source_slot / "pyproject.toml").write_text("[project]\nname='agent-worktrees'\n", encoding="utf-8")
    (source_slot / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (source_slot / "bin" / "setup.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (source_slot / "bin" / "setup.ps1").write_text("exit 0\n", encoding="utf-8")
    decl_obj = {
        "schema_version": 1,
        "name": "agent-worktrees",
        "version": version,
        "construction": {"mode": "source"},
    }
    decl_bytes = json.dumps(decl_obj, indent=2).encode("utf-8")
    (source_slot / "application.json").write_bytes(decl_bytes)

    # Seed an existing installed slot for the SAME version, then delete bin/setup.sh to damage it.
    app_root = apps_root / "agent-worktrees"
    existing_slot = app_root / "versions" / version
    (existing_slot / "bin").mkdir(parents=True, exist_ok=True)
    (existing_slot / "pyproject.toml").write_text("[project]\nname='agent-worktrees'\n", encoding="utf-8")
    (existing_slot / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (existing_slot / "bin" / "setup.ps1").write_text("exit 0\n", encoding="utf-8")
    (existing_slot / "application.json").write_bytes(decl_bytes)
    (app_root / "current-version").write_text(f"{version}\n", encoding="utf-8")

    planned_app = application_footprints.Application(
        name="agent-worktrees",
        version=version,
        environment="agent-worktrees",
        source=source_slot,
        root=app_root,
        declaration=decl_bytes,
        dependencies=(),
    )

    # Stub only the external installer-engine validation so select_generation exercises real damaged-slot detection.
    fake_owner = SimpleNamespace(
        _validate_application=lambda _r: None,
        _construction_metadata=lambda *_a, **_kw: None,
    )
    fake_loader = SimpleNamespace(_load=lambda *_a, **_kw: fake_owner)
    real_import_module = importlib.import_module
    monkeypatch.setattr(
        importlib,
        "import_module",
        lambda name, *a, **kw: fake_loader if name == "runtime_application_install" else real_import_module(name, *a, **kw),
    )
    monkeypatch.setattr(application_footprints, "_validate_declaration", lambda _r: None)
    monkeypatch.setattr(runtime_application_inputs, "provider_root", lambda: tmp_path)
    monkeypatch.setattr(
        self_install,
        "_runtime_installer",
        lambda: SimpleNamespace(runtime="py", engine="eng"),
    )
    monkeypatch.setattr(runtime_source_prepare, "preparer", lambda: "fake-preparer")
    monkeypatch.setattr(
        runtime_source_prepare,
        "prepare_footprint",
        lambda *_a, **_kw: tmp_path / "prepared-footprint",
    )
    monkeypatch.setattr(application_footprints, "plan", lambda *_a, **_kw: (planned_app,))

    installed_versions: list[str] = []

    def fake_install(apps: tuple[Any, ...], *, stage: bool, deadline: float) -> None:
        assert stage is False
        assert len(apps) == 1
        app = apps[0]
        installed_versions.append(app.version)
        assert app.version.startswith(f"{version}.repair."), app.version
        (app.root / "current-version").write_text(f"{app.version}\n", encoding="utf-8")

    monkeypatch.setattr(application_footprints, "install", fake_install)
    monkeypatch.setattr(footprint_migration_shims, "install", lambda _h, **_kw: {"status": "installed"})

    res = update_bootstrap._repair_application_engine(SimpleNamespace(), {})  # type: ignore[arg-type]
    assert res.exit_code == 0
    assert len(installed_versions) == 1
    assert installed_versions[0].startswith(f"{version}.repair.")


def test_rollback_compensation_forces_shim_reinstall_despite_opt_out_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """COPILOT_FOOTPRINT_LEGACY_SHIMS=0 set after migration must not skip rollback compensation reinstall."""
    from _footprint_migration_fixtures import FakeSteps, isolate_home, legacy_profile, run

    from worktree_manager import footprint_migration as migration

    # Path 1: shims.remove() fails mid-rollback while opt-out env is set.
    dir_a = tmp_path / "optout_remove"
    dir_a.mkdir()
    home_a = isolate_home(dir_a, monkeypatch)
    legacy_profile(home_a)
    assert run(migration.apply, home_a, FakeSteps(home_a))["outcome"] == "applied"
    monkeypatch.setenv("COPILOT_FOOTPRINT_LEGACY_SHIMS", "0")
    calls_a: list[bool | None] = []
    real_install = shims.install

    def spy_install_a(h: Path, *, enabled: bool | None = None) -> dict[str, Any]:
        calls_a.append(enabled)
        return real_install(h, enabled=enabled)

    monkeypatch.setattr(shims, "remove", lambda _h: (_ for _ in ()).throw(OSError("partial remove")))
    monkeypatch.setattr(shims, "install", spy_install_a)
    res_a = run(migration.rollback, home_a, FakeSteps(home_a))
    assert res_a["outcome"] == "failed"
    assert calls_a == [True]

    # Path 2: rollback verify fails after shims.remove() while opt-out env is set.
    monkeypatch.undo()
    dir_b = tmp_path / "optout_switch"
    dir_b.mkdir()
    home_b = isolate_home(dir_b, monkeypatch)
    legacy_profile(home_b)
    assert run(migration.apply, home_b, FakeSteps(home_b))["outcome"] == "applied"
    monkeypatch.setenv("COPILOT_FOOTPRINT_LEGACY_SHIMS", "0")
    calls_b: list[bool | None] = []

    def spy_install_b(h: Path, *, enabled: bool | None = None) -> dict[str, Any]:
        calls_b.append(enabled)
        return real_install(h, enabled=enabled)

    class FailingRollbackVerifySteps(FakeSteps):
        def verify(self, context: Any) -> list[dict[str, Any]]:
            return [{"reason": "forced-rollback-verify-failure"}]

    monkeypatch.setattr(shims, "install", spy_install_b)
    res_b = run(migration.rollback, home_b, FailingRollbackVerifySteps(home_b))
    assert res_b["outcome"] == "failed"
    assert calls_b == [True]


def test_remove_raises_and_retains_ledger_when_backup_missing_or_corrupted(tmp_path: Path) -> None:
    """Missing or corrupted backups must raise and preserve the shim ledger rather than deleting it."""
    home = tmp_path / "home"
    _seed_new_app(home, "worktree-manager", "0.9.16-dev1")
    legacy_wm = home / ".worktree-manager" / "versions" / "0.9.16-dev1" / "worktree-manager.ps1"
    legacy_wm.parent.mkdir(parents=True, exist_ok=True)
    legacy_wm.write_text("# original legacy wm\n", encoding="utf-8")
    (home / ".copilot-extensions").mkdir(parents=True, exist_ok=True)
    (home / ".copilot-extensions" / "install-footprint").write_text("new\n", encoding="utf-8")
    assert shims.install(home)["status"] == "installed"
    ledger_file = shims.ledger_path(home)
    assert ledger_file.is_file()
    entries = json.loads(ledger_file.read_text(encoding="utf-8"))["entries"]
    backup_entry = next(e for e in entries if e.get("existed") and e.get("backup"))
    backup_path = Path(backup_entry["backup"])
    original_bytes = backup_path.read_bytes()

    # Corrupted backup raises and keeps ledger intact.
    backup_path.write_bytes(b"corrupted-bytes")
    with pytest.raises(RuntimeError, match="corrupted"):
        shims.remove(home)
    assert ledger_file.is_file()

    # Missing backup raises and keeps ledger intact.
    backup_path.unlink()
    with pytest.raises(RuntimeError, match="missing"):
        shims.remove(home)
    assert ledger_file.is_file()

    # Restoring the valid backup allows remove() to succeed cleanly.
    backup_path.write_bytes(original_bytes)
    assert shims.remove(home)["status"] == "removed"
    assert not ledger_file.is_file()
    assert legacy_wm.read_text(encoding="utf-8") == "# original legacy wm\n"


def test_keep_new_after_shim_failure_with_incoming_writes_holds_or_completes_shims(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When shim install fails after incoming services wrote state, _keep() completes shims or holds maintenance."""
    from _footprint_migration_fixtures import FakeSteps, isolate_home, legacy_profile, run

    from worktree_manager import footprint_migration as migration

    home = isolate_home(tmp_path, monkeypatch)
    legacy_profile(home)

    class IncomingWriteSteps(FakeSteps):
        def switch(self, context: Any) -> dict[str, Any]:
            result = super().switch(context)
            # Simulate incoming service writing new state during switch before shim install fails.
            written = home / ".copilot-extensions" / "apps" / "agent-dispatch" / "config.yaml"
            written.write_text("mode: mutated-by-incoming\n", encoding="utf-8")
            return result

    steps = IncomingWriteSteps(home)
    monkeypatch.setattr(shims, "install", lambda _h, **_kw: (_ for _ in ()).throw(OSError("shim write failed")))

    result = run(migration.apply, home, steps)
    assert result["outcome"] == "failed", result
    assert result["uncertain"] == "legacy-shims-uncertain"
    assert "keep 'new'" in result["recovery"]
    assert "repair the new-footprint forwarding shims" in result["recovery"]
    assert "keep" not in steps.calls, steps.calls
    assert "resume" not in steps.calls, steps.calls
    assert (home / ".copilot-extensions" / "maintenance").is_file()


def test_resolve_runtime_shims_preserve_custom_explicit_root(tmp_path: Path) -> None:
    """Fallback resolve-runtime shims remap only the profile's ~/.<app> root, never custom roots."""
    home = tmp_path / "home"
    slot = _seed_new_app(home, "agent-worktrees", "0.9.16-dev1")
    app_root = slot.parent.parent
    app_py_win = slot / ".venv" / "Scripts" / "python.exe"
    app_py_posix = slot / ".venv" / "bin" / "python"
    app_py_win.parent.mkdir(parents=True, exist_ok=True)
    app_py_win.write_text("", encoding="utf-8")
    app_py_posix.parent.mkdir(parents=True, exist_ok=True)
    app_py_posix.write_text("#!/bin/sh\n", encoding="utf-8")
    if os.name != "nt":
        app_py_posix.chmod(0o755)

    custom_empty = tmp_path / "custom" / "agent-worktrees"
    custom_empty.mkdir(parents=True)
    custom_dot = tmp_path / "custom" / ".agent-worktrees"
    custom_dot.mkdir(parents=True)

    ps1 = tmp_path / "resolve-runtime.ps1"
    sh = tmp_path / "resolve-runtime.sh"
    cmd = tmp_path / "resolve-runtime.cmd"
    ps1.write_text(shims._resolve_runtime_ps1_shim(), encoding="utf-8")
    sh.write_text(shims._resolve_runtime_sh_shim(), encoding="utf-8")
    cmd.write_text(shims._resolve_runtime_cmd_shim(), encoding="utf-8")

    base_env = {k: v for k, v in os.environ.items() if k != "AGENT_RT_ROOT"}
    base_env["USERPROFILE"] = str(home)
    base_env["HOME"] = str(home)

    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if pwsh:
        for custom in (custom_empty, custom_dot):
            env = {**base_env, "AGENT_RT_ROOT": str(custom)}
            proc = subprocess.run(
                [pwsh, "-NoProfile", "-Command", f". '{ps1}'; Write-Output \"PY=$AgentRtPy|ROOT=$env:AGENT_RT_ROOT\""],
                env=env, capture_output=True, text=True, check=True,
            )
            assert proc.stdout.strip() == f"PY=|ROOT={custom}", proc.stdout
        env_leg = {**base_env, "AGENT_RT_ROOT": str(home / ".agent-worktrees")}
        proc_leg = subprocess.run(
            [pwsh, "-NoProfile", "-Command", f". '{ps1}'; Write-Output \"PY=$AgentRtPy|ROOT=$env:AGENT_RT_ROOT\""],
            env=env_leg, capture_output=True, text=True, check=True,
        )
        assert f"ROOT={app_root}" in proc_leg.stdout and str(app_py_win) in proc_leg.stdout, proc_leg.stdout

    if os.name == "nt":
        harness = tmp_path / "run_cmd.cmd"
        harness.write_text(
            "@echo off\r\n"
            "setlocal enabledelayedexpansion\r\n"
            f'call "{cmd}"\r\n'
            "echo PY=!AGENT_RT_PY!^|ROOT=!AGENT_RT_ROOT!\r\n",
            encoding="utf-8",
        )
        for custom in (custom_empty, custom_dot):
            env = {**base_env, "AGENT_RT_ROOT": str(custom)}
            proc = subprocess.run(
                ["cmd.exe", "/c", str(harness)],
                env=env, capture_output=True, text=True, check=True,
            )
            assert proc.stdout.strip() == f"PY=|ROOT={custom}", proc.stdout
        env_leg = {**base_env, "AGENT_RT_ROOT": str(home / ".agent-worktrees")}
        proc_leg = subprocess.run(
            ["cmd.exe", "/c", str(harness)],
            env=env_leg, capture_output=True, text=True, check=True,
        )
        assert f"ROOT={app_root}" in proc_leg.stdout and str(app_py_win) in proc_leg.stdout, proc_leg.stdout

    sh_bin = shutil.which("sh")
    if sh_bin and os.name != "nt":
        for custom in (custom_empty, custom_dot):
            env = {**base_env, "AGENT_RT_ROOT": str(custom)}
            proc = subprocess.run(
                [sh_bin, "-c", f'. "{sh}"; printf "PY=%s|ROOT=%s" "$AGENT_RT_PY" "$AGENT_RT_ROOT"'],
                env=env, capture_output=True, text=True, check=True,
            )
            assert proc.stdout.strip() == f"PY=|ROOT={custom}", proc.stdout
        env_leg = {**base_env, "AGENT_RT_ROOT": str(home / ".agent-worktrees")}
        proc_leg = subprocess.run(
            [sh_bin, "-c", f'. "{sh}"; printf "PY=%s|ROOT=%s" "$AGENT_RT_PY" "$AGENT_RT_ROOT"'],
            env=env_leg, capture_output=True, text=True, check=True,
        )
        assert f"ROOT={app_root}" in proc_leg.stdout and str(app_py_posix) in proc_leg.stdout, proc_leg.stdout


def test_context_bound_update_ignores_profile_new_footprint_selector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit COPILOT_EXTENSIONS_CONTEXT cells keep marketplace delegation and SSH targets even when profile selector=new."""
    from worktree_manager import runtime_source_config, runtime_source_update

    home = tmp_path / "home"
    (home / ".copilot-extensions").mkdir(parents=True, exist_ok=True)
    (home / ".copilot-extensions" / "install-footprint").write_text("new\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(tmp_path / "cell" / "context.json"))

    assert runtime_source_update.effective_selection(
        runtime_source_config.RuntimeSource("marketplace"),
    ) is None

    def _row(name: str) -> dict[str, Any]:
        return {
            "id": name,
            "title": name,
            "kind": "universal",
            "enabled": "yes",
            "installed": True,
            "payload": "0.2.0",
            "selected": "0.1.0",
            "running": "no",
            "source": "marketplace",
            "updatable": True,
            "limitation": "",
        }

    inventory = {
        "contract": 1,
        "runtime_sources": {"schema": runtime_source_update.SCHEMA, "version": runtime_source_update.CONTRACT},
        "entries": [_row("agent-worktrees"), _row("agent-ssh"), _row("agent-logger")],
    }
    assert runtime_source_update._targets(inventory, []) == [
        "agent-logger", "agent-ssh", "agent-worktrees",
    ]


def test_context_bound_update_orchestration_skips_profile_shim_reinstall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit COPILOT_EXTENSIONS_CONTEXT updates must not touch the user profile's legacy shims."""
    from contextlib import nullcontext
    from types import SimpleNamespace

    from worktree_manager import (
        engine_client as ec,
        manager_update_check,
        runtime_source_update,
        update_orchestration,
    )

    home = tmp_path / "home"
    (home / ".copilot-extensions").mkdir(parents=True, exist_ok=True)
    (home / ".copilot-extensions" / "install-footprint").write_text("new\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(tmp_path / "cell" / "context.json"))
    monkeypatch.setattr(
        shims, "install",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("profile shims.install called for context cell")),
    )
    monkeypatch.setattr(update_orchestration, "preflight_runtime_source", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        runtime_source_update, "prepare_suite",
        lambda *_a, **_kw: runtime_source_update.PreparedSuite(arguments=[]),
    )
    monkeypatch.setattr(manager_update_check, "invalidate", lambda: None)
    monkeypatch.setattr(ec, "run_engine_passthrough", lambda *_a, **_kw: 0)
    run_obj = SimpleNamespace(
        child_environment=lambda env: dict(env or {}),
        self_update_phase=lambda: nullcontext(),
        say=lambda *_a, **_kw: None,
        record_self_update=lambda *_a, **_kw: None,
        record_engine_error=lambda *_a, **_kw: None,
    )
    assert update_orchestration.run_update_steps(
        [], run_obj, version="0.9.17-dev1", fresh_manager=True,  # type: ignore[arg-type]
    ) == 0


def test_malformed_version_markers_are_rejected_and_never_escape_versions_dir(tmp_path: Path) -> None:
    """Traversal or absolute version markers in current-version must never produce writes outside versions/."""
    home = tmp_path / "home"
    _seed_new_app(home, "worktree-manager", "0.9.17-dev1")
    # Malformed new-app current-version must be ignored entirely.
    bad_app = home / ".copilot-extensions" / "apps" / "agent-logger"
    bad_app.mkdir(parents=True)
    (bad_app / "current-version").write_text("../..\n", encoding="utf-8")

    # Malformed legacy current-version on a valid app must be ignored without escaping versions/.
    legacy_wm = home / ".worktree-manager"
    legacy_wm.mkdir(parents=True)
    for bad in ("../..", "..\\..", "C:\\evil", "/abs/path", "..", "."):
        (legacy_wm / "current-version").write_text(bad + "\n", encoding="utf-8")
        versions = shims._discovered_versions(home, "worktree-manager", "0.9.17-dev1")
        assert versions == ["0.9.17-dev1"], (bad, versions)

    (legacy_wm / "current-version").write_text("../..\n", encoding="utf-8")
    (home / ".copilot-extensions" / "install-footprint").write_text("new\n", encoding="utf-8")
    result = shims.install(home)
    assert result["status"] == "installed"
    assert not (home / "worktree-manager.ps1").exists()
    assert not (home / "agent-logger.ps1").exists()
    assert (legacy_wm / "versions" / "0.9.17-dev1" / "worktree-manager.ps1").is_file()


def test_rollback_fallback_to_canonical_forwarding_does_not_resurrect_shim(tmp_path: Path) -> None:
    """When rollback _forward() replaces an installed fallback resolver shim with a canonical one,
    remove() + report_unforward() must restore the pre-shim legacy file (or remove it), never resurrect the shim."""
    from worktree_manager import footprint_follow as follow
    from worktree_manager import footprint_migration_forwarding as forwarding

    home = tmp_path / "home"
    slot = _seed_new_app(home, "agent-worktrees", "0.9.17-dev1")
    (home / ".copilot-extensions" / "install-footprint").write_text("new\n", encoding="utf-8")

    # Pre-shim state: resolve-runtime.ps1 existed (legacy), resolve-runtime.sh did NOT exist.
    legacy_bin = home / ".agent-worktrees" / "bin"
    legacy_bin.mkdir(parents=True)
    orig_ps1 = b"# original legacy resolve-runtime.ps1\n"
    (legacy_bin / "resolve-runtime.ps1").write_bytes(orig_ps1)
    assert not (legacy_bin / "resolve-runtime.sh").exists()

    # Step 1: shims.install() installs fallback resolvers (no canonical scripts/ in slot yet).
    res_install = shims.install(home)
    assert res_install["status"] == "installed"
    fallback_ps1 = (legacy_bin / "resolve-runtime.ps1").read_bytes()
    fallback_sh = (legacy_bin / "resolve-runtime.sh").read_bytes()
    assert shims.is_shim_bytes(fallback_ps1)
    assert shims.is_shim_bytes(fallback_sh)
    assert follow.MARKER.encode("ascii") not in fallback_ps1

    # Step 2: later, the new app slot has canonical follow-aware resolvers and rollback's _forward() runs.
    scripts_dir = slot / "scripts"
    scripts_dir.mkdir(parents=True)
    canonical_ps1 = f"# {follow.MARKER}\n# canonical ps1\n".encode("ascii")
    canonical_sh = f"#!/bin/sh\n# {follow.MARKER}\n# canonical sh\n".encode("ascii")
    (scripts_dir / "resolve-runtime.ps1").write_bytes(canonical_ps1)
    (scripts_dir / "resolve-runtime.sh").write_bytes(canonical_sh)

    rollback_folder = tmp_path / "rollback-run"
    rollback_folder.mkdir()
    fwd_res = forwarding.forward(home, rollback_folder)
    assert sorted(fwd_res["forwarded"]) == ["resolve-runtime.ps1", "resolve-runtime.sh"]
    assert (legacy_bin / "resolve-runtime.ps1").read_bytes() == canonical_ps1
    assert (legacy_bin / "resolve-runtime.sh").read_bytes() == canonical_sh

    # Step 3: rollback runs shims.remove(home, forwarding_folder=rollback_folder) while fence is up.
    rem_res = shims.remove(home, forwarding_folder=rollback_folder)
    assert rem_res["status"] == "removed"
    assert not shims.ledger_path(home).exists()
    # Canonical follow-aware resolvers stay in place while the write fence is still up.
    assert (legacy_bin / "resolve-runtime.ps1").read_bytes() == canonical_ps1
    assert (legacy_bin / "resolve-runtime.sh").read_bytes() == canonical_sh

    # Step 4: after selector switches to legacy, report_unforward() runs.
    receipt: dict[str, Any] = {}
    forwarding.report_unforward(receipt, [rollback_folder])
    # Pre-shim resolve-runtime.ps1 is restored byte-for-byte; resolve-runtime.sh is removed.
    assert (legacy_bin / "resolve-runtime.ps1").read_bytes() == orig_ps1
    assert not shims.is_shim_bytes((legacy_bin / "resolve-runtime.ps1").read_bytes())
    assert not (legacy_bin / "resolve-runtime.sh").exists()


def test_rollback_direct_canonical_resolver_stays_until_unforward(tmp_path: Path) -> None:
    """When apply installs canonical follow-aware resolvers directly, rollback's remove()
    must keep them in place while the fence is up and defer removal/restoration to report_unforward()."""
    from worktree_manager import footprint_follow as follow
    from worktree_manager import footprint_migration_forwarding as forwarding

    home = tmp_path / "home"
    slot = _seed_new_app(home, "agent-worktrees", "0.9.17-dev1")
    scripts_dir = slot / "scripts"
    scripts_dir.mkdir(parents=True)
    canonical_ps1 = f"# {follow.MARKER}\n# canonical ps1\n".encode("ascii")
    canonical_sh = f"#!/bin/sh\n# {follow.MARKER}\n# canonical sh\n".encode("ascii")
    (scripts_dir / "resolve-runtime.ps1").write_bytes(canonical_ps1)
    (scripts_dir / "resolve-runtime.sh").write_bytes(canonical_sh)
    (home / ".copilot-extensions" / "install-footprint").write_text("new\n", encoding="utf-8")

    # Pre-shim state: resolve-runtime.ps1 existed (legacy), resolve-runtime.sh did NOT exist.
    legacy_bin = home / ".agent-worktrees" / "bin"
    legacy_bin.mkdir(parents=True)
    orig_ps1 = b"# original legacy resolve-runtime.ps1\n"
    (legacy_bin / "resolve-runtime.ps1").write_bytes(orig_ps1)
    assert not (legacy_bin / "resolve-runtime.sh").exists()

    # Step 1: apply's shims.install() copies the canonical follow-aware resolvers directly.
    assert shims.install(home)["status"] == "installed"
    assert (legacy_bin / "resolve-runtime.ps1").read_bytes() == canonical_ps1
    assert (legacy_bin / "resolve-runtime.sh").read_bytes() == canonical_sh

    # Step 2: rollback's forward() sees both are already follow-aware and writes no forwarding.json.
    rollback_folder = tmp_path / "rollback-run"
    rollback_folder.mkdir()
    fwd_res = forwarding.forward(home, rollback_folder)
    assert fwd_res["forwarded"] == []
    assert forwarding.read_record(rollback_folder) is None

    # Step 3: rollback's shims.remove() defers both resolvers so the fence stays enforced.
    rem_res = shims.remove(home, forwarding_folder=rollback_folder)
    assert rem_res["status"] == "removed"
    assert not shims.ledger_path(home).exists()
    assert (legacy_bin / "resolve-runtime.ps1").read_bytes() == canonical_ps1
    assert (legacy_bin / "resolve-runtime.sh").read_bytes() == canonical_sh

    # Step 4: report_unforward() restores orig_ps1 and removes the created resolve-runtime.sh.
    receipt: dict[str, Any] = {}
    forwarding.report_unforward(receipt, [rollback_folder])
    assert (legacy_bin / "resolve-runtime.ps1").read_bytes() == orig_ps1
    assert not (legacy_bin / "resolve-runtime.sh").exists()


def test_install_batches_ledger_save_and_skips_unchanged_shims(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """install() saves legacy-shims.json once before target writes and skips unchanged targets on re-runs."""
    _set_selector(tmp_path, "new")
    _seed_new_app(tmp_path, "worktree-manager", "0.9.17-dev1")
    _seed_new_app(tmp_path, "agent-worktrees", "0.9.17-dev1")
    (tmp_path / ".agent-worktrees" / "bin").mkdir(parents=True)
    legacy_bin = tmp_path / ".local" / "bin"
    legacy_bin.mkdir(parents=True)
    stale_door = legacy_bin / "worktree-manager.ps1"
    stale_door.write_bytes(b"& '$env:USERPROFILE\\.worktree-manager\\versions\\0.9.16-dev1\\worktree-manager.ps1'\r\n")

    events: list[tuple[str, Path]] = []
    real_save_ledger = shims._save_ledger
    real_atomic_write = shims._atomic_write
    ledger_file = shims.ledger_path(tmp_path)

    def spy_save_ledger(home: Path, entries: dict[str, dict[str, Any]]) -> None:
        events.append(("ledger", shims.ledger_path(home)))
        real_save_ledger(home, entries)

    def spy_atomic_write(path: Path, data: bytes) -> None:
        if path != ledger_file:
            events.append(("write", path))
        real_atomic_write(path, data)

    monkeypatch.setattr(shims, "_save_ledger", spy_save_ledger)
    monkeypatch.setattr(shims, "_atomic_write", spy_atomic_write)

    first = shims.install(tmp_path)
    assert first["status"] == "installed"
    assert first["installed"] > 1
    ledger_saves = [i for i, (kind, _p) in enumerate(events) if kind == "ledger"]
    target_writes = [
        i for i, (kind, p) in enumerate(events)
        if kind == "write" and p.parent != shims.backup_dir(tmp_path)
    ]
    assert len(ledger_saves) == 1
    assert target_writes and ledger_saves[0] < target_writes[0]

    # Idempotent re-run must not rewrite legacy-shims.json or any already-current shim.
    events.clear()
    second = shims.install(tmp_path)
    assert second == {"status": "installed", "installed": 0, "tracked": first["tracked"]}
    assert events == []

    # Deleting one tracked shim rewrites only that target without rewriting the unchanged ledger.
    missing_target = tmp_path / ".worktree-manager" / "versions" / "0.9.17-dev1" / "worktree-manager.ps1"
    missing_target.unlink()
    events.clear()
    third = shims.install(tmp_path)
    assert third == {"status": "installed", "installed": 1, "tracked": first["tracked"]}
    assert events == [("write", missing_target)]
    assert shims.is_shim_bytes(missing_target.read_bytes())


def test_atomic_write_and_write_private_retry_transient_windows_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Transient Windows WinError 5/32 PermissionError during os.replace() retries and cleans up temp files."""
    import time

    from worktree_manager import footprint_migration_copy as copying

    class _WinPermissionError(PermissionError):
        winerror: int

        def __init__(self, winerror: int, message: str) -> None:
            super().__init__(13, message)
            self.winerror = winerror

    err5 = _WinPermissionError(5, "Access is denied")
    err32 = _WinPermissionError(32, "Sharing violation")
    err_other = _WinPermissionError(19, "Other error")

    assert copying._is_transient_windows_replace_error(err5, platform_name="nt") is True
    assert copying._is_transient_windows_replace_error(err32, platform_name="nt") is True
    assert copying._is_transient_windows_replace_error(err_other, platform_name="nt") is False
    assert copying._is_transient_windows_replace_error(err5, platform_name="posix") is False

    # Force transient-Windows classification on both Linux and Windows CI runners.
    monkeypatch.setattr(copying, "_is_transient_windows_replace_error", lambda _err: True)
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", sleeps.append)

    real_replace = os.replace
    failures_remaining: list[PermissionError] = [err5, err32]

    def flaky_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if failures_remaining:
            raise failures_remaining.pop(0)
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky_replace)

    ledger = tmp_path / "legacy-shims.json"
    shims._atomic_write(ledger, b'{"version": 1}\n')
    assert ledger.read_bytes() == b'{"version": 1}\n'
    assert len(sleeps) == 2
    assert list(tmp_path.glob("*.tmp")) == []

    # Same retry protection covers footprint_migration_copy.write_private().
    failures_remaining.extend([err5])
    sleeps.clear()
    private_file = tmp_path / "state.json"
    copying.write_private(private_file, b'{"ok": true}\n')
    assert private_file.read_bytes() == b'{"ok": true}\n'
    assert len(sleeps) == 1
    assert list(tmp_path.glob("*.tmp*")) == []


def test_atomic_write_cleans_up_temp_file_on_persistent_replace_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When os.replace() fails persistently, _atomic_write() removes its temp file instead of leaking it."""
    from worktree_manager import footprint_migration_copy as copying

    monkeypatch.setattr(copying, "_is_transient_windows_replace_error", lambda _err: False)

    def always_deny(_src: str | os.PathLike[str], _dst: str | os.PathLike[str]) -> None:
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(os, "replace", always_deny)

    target = tmp_path / "legacy-shims.json"
    with pytest.raises(PermissionError):
        shims._atomic_write(target, b'{"version": 1}\n')
    assert not target.exists()
    assert list(tmp_path.glob("*.tmp")) == []


def test_target_is_current_requires_owner_execute_bit_for_mixed_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mixed execute-bit modes like 0o655 (missing owner +x) must not be skipped on POSIX."""
    import hashlib
    import stat
    from types import SimpleNamespace

    shim = tmp_path / "worktree-manager.sh"
    content = b"#!/bin/sh\necho ok\n"
    shim.write_bytes(content)
    entry = {"installedSha256": hashlib.sha256(content).hexdigest()}

    if os.name != "nt":
        shim.chmod(0o655)
        assert shims._target_is_current(shim, content, entry["installedSha256"], True, entry) is False
        shim.chmod(0o755)
        assert shims._target_is_current(shim, content, entry["installedSha256"], True, entry) is True
    else:
        real_stat = Path.stat
        fake_mode = stat.S_IFREG | 0o655
        monkeypatch.setattr(
            Path, "stat",
            lambda self, *a, **kw: SimpleNamespace(st_mode=fake_mode) if self == shim else real_stat(self, *a, **kw),
        )
        assert shims._target_is_current(
            shim, content, entry["installedSha256"], True, entry, platform_name="posix",
        ) is False
        fake_mode = stat.S_IFREG | 0o755
        assert shims._target_is_current(
            shim, content, entry["installedSha256"], True, entry, platform_name="posix",
        ) is True


def test_shims_migrate_runtime_root_pointers_and_all_app_resolvers_with_rollback(
    tmp_path: Path,
) -> None:
    """Migrated apps update existing runtime-root pointers and bin/resolve-runtime.* shims reversibly."""
    home = tmp_path
    suite = home / ".copilot-extensions"
    (suite / "install-footprint").parent.mkdir(parents=True, exist_ok=True)
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")

    # Seed migrated apps + protected SSH carrier.
    for app, ver in (("agent-worktrees", "1.5.0"), ("agent-codespaces", "0.9.0"), ("agent-dispatch", "0.28.0"), ("agent-ssh", "0.5.0")):
        _seed_new_app(home, app, ver)
        pointer = suite / app / "runtime-root"
        pointer.parent.mkdir(parents=True, exist_ok=True)
        pointer.write_text(f"{home / ('.' + app)}\n", encoding="utf-8")

    # Seed legacy bin/resolve-runtime.{ps1,sh} and retained service entrypoints.
    cs_bin = home / ".agent-codespaces" / "bin"
    cs_bin.mkdir(parents=True, exist_ok=True)
    orig_cs_ps1 = "# original codespaces resolver\n$AgentRtPy = 'legacy'\n"
    orig_cs_sh = "#!/bin/sh\nAGENT_RT_PY='legacy'\n"
    orig_owner_ps1 = "# original codespaces-owner\n"
    orig_owner_sh = "#!/bin/sh\necho original\n"
    (cs_bin / "resolve-runtime.ps1").write_text(orig_cs_ps1, encoding="utf-8")
    (cs_bin / "resolve-runtime.sh").write_text(orig_cs_sh, encoding="utf-8")
    (cs_bin / "codespaces-owner.ps1").write_text(orig_owner_ps1, encoding="utf-8")
    (cs_bin / "codespaces-owner.sh").write_text(orig_owner_sh, encoding="utf-8")

    installed = shims.install(home)
    assert installed["status"] == "installed"

    # Non-carrier runtime-root pointers now point to ~/.copilot-extensions/apps/<app>.
    for app in ("agent-worktrees", "agent-codespaces", "agent-dispatch"):
        assert (suite / app / "runtime-root").read_text(encoding="utf-8").strip() == str(suite / "apps" / app)
    # Protected SSH carrier pointer is never touched.
    assert (suite / "agent-ssh" / "runtime-root").read_text(encoding="utf-8").strip() == str(home / ".agent-ssh")

    # Non-worktrees app resolve-runtime.{ps1,sh} preserve the trace-contract header required by runtime-gate.
    shimmed_ps1 = (cs_bin / "resolve-runtime.ps1").read_text(encoding="utf-8")
    shimmed_sh = (cs_bin / "resolve-runtime.sh").read_text(encoding="utf-8")
    assert shims.SHIM_MARKER in shimmed_ps1 and ".agent-codespaces" in shimmed_ps1
    assert "# Trace contract: normal/read-only/ready-v1" in shimmed_ps1
    assert shims.SHIM_MARKER in shimmed_sh and ".agent-codespaces" in shimmed_sh
    assert "# Trace contract: normal/read-only/ready-v1" in shimmed_sh

    # Retained service entrypoints (codespaces-owner.{ps1,sh}) forward BOTH interpreter and state root.
    owner_ps1 = (cs_bin / "codespaces-owner.ps1").read_text(encoding="utf-8")
    owner_sh = (cs_bin / "codespaces-owner.sh").read_text(encoding="utf-8")
    assert shims.SHIM_MARKER in owner_ps1 and "AGENT_CODESPACES_HOME" in owner_ps1
    assert "param([switch]$EnsureSelected)" in owner_ps1
    assert "ensure_owner_running(None)" in owner_ps1
    assert "-m agent_codespaces @_arguments" in owner_ps1
    assert shims.SHIM_MARKER in owner_sh and 'export AGENT_CODESPACES_HOME="$new_root"' in owner_sh
    assert "exec \"$py\" -I -B -X utf8 -m 'agent_codespaces' 'owner' \"$@\"" in owner_sh

    # Rollback restores runtime-root pointers, resolvers, and service entrypoints byte-for-byte.
    removed = shims.remove(home)
    assert removed["status"] == "removed"
    for app in ("agent-worktrees", "agent-codespaces", "agent-dispatch"):
        assert (suite / app / "runtime-root").read_text(encoding="utf-8") == f"{home / ('.' + app)}\n"
    assert (cs_bin / "resolve-runtime.ps1").read_text(encoding="utf-8") == orig_cs_ps1
    assert (cs_bin / "resolve-runtime.sh").read_text(encoding="utf-8") == orig_cs_sh
    assert (cs_bin / "codespaces-owner.ps1").read_text(encoding="utf-8") == orig_owner_ps1
    assert (cs_bin / "codespaces-owner.sh").read_text(encoding="utf-8") == orig_owner_sh


def test_windows_retained_service_shims_preserve_cli_contracts_and_rollback(
    tmp_path: Path,
) -> None:
    """codespaces-owner.ps1 preserves owner/owner --status/-EnsureSelected; session-sync-task.ps1 preserves run --prune and repo env."""
    import venv

    home = tmp_path
    suite = home / ".copilot-extensions"
    (suite / "install-footprint").parent.mkdir(parents=True, exist_ok=True)
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")

    cs_slot = _seed_new_app(home, "agent-codespaces", "0.9.0")
    logger_slot = _seed_new_app(home, "agent-logger", "0.8.1")

    cs_bin = home / ".agent-codespaces" / "bin"
    cs_bin.mkdir(parents=True, exist_ok=True)
    orig_owner_ps1 = "# original codespaces-owner.ps1\n"
    (cs_bin / "codespaces-owner.ps1").write_text(orig_owner_ps1, encoding="utf-8")

    logger_bin = home / ".agent-logger" / "bin"
    logger_bin.mkdir(parents=True, exist_ok=True)
    repo_cfg_line = "$env:AGENT_LOGGER_REPO_CONFIG = 'C:\\Users\\demo\\o''brien\\config.yaml'"
    repos_yaml_line = "$env:AGENT_WORKTREES_REPOS_YAML = 'C:\\Users\\demo\\repos.yaml'"
    orig_logger_ps1 = (
        "# original session-sync-task.ps1\n"
        "$env:AGENT_LOGGER_HOME = 'C:\\legacy'\n"
        f"{repo_cfg_line}\n"
        f"{repos_yaml_line}\n"
        "& python -m agent_logger.sync.engine run --prune\n"
    )
    (logger_bin / "session-sync-task.ps1").write_text(orig_logger_ps1, encoding="utf-8")
    # Unrelated logger-sync.ps1 is not the Windows scheduled-task launcher and must not be touched.
    (logger_bin / "logger-sync.ps1").write_text("# untouched\n", encoding="utf-8")

    assert shims.install(home)["status"] == "installed"
    # Second install must stay idempotent and preserve the extracted repo config lines.
    assert shims.install(home)["installed"] == 0

    task_ps1 = (logger_bin / "session-sync-task.ps1").read_text(encoding="utf-8")
    assert shims.SHIM_MARKER in task_ps1
    assert repo_cfg_line in task_ps1
    assert repos_yaml_line in task_ps1
    assert "-m agent_logger.sync.engine run --prune" in task_ps1
    assert "Scheduled Logger sync does not accept command arguments." in task_ps1
    assert (logger_bin / "logger-sync.ps1").read_text(encoding="utf-8") == "# untouched\n"

    if os.name == "nt":
        shell = shutil.which("pwsh") or shutil.which("powershell")
        assert shell is not None
        # Build real lightweight venvs so -I -B -X utf8 executes real Python modules.
        for slot, mod_files in (
            (
                cs_slot,
                {
                    "agent_codespaces/__init__.py": "",
                    "agent_codespaces/__main__.py": (
                        "import json, os, sys\n"
                        "print(json.dumps({'argv': sys.argv[1:], 'home': os.environ.get('AGENT_CODESPACES_HOME'), 'rt': os.environ.get('AGENT_RT_ROOT')}))\n"
                    ),
                    "agent_codespaces/connection_owner.py": (
                        "import json, os\n"
                        "def ensure_owner_running(arg):\n"
                        "    print(json.dumps({'ensured': True, 'arg': arg, 'home': os.environ.get('AGENT_CODESPACES_HOME'), 'rt': os.environ.get('AGENT_RT_ROOT')}))\n"
                        "    return True\n"
                    ),
                },
            ),
            (
                logger_slot,
                {
                    "agent_logger/__init__.py": "",
                    "agent_logger/sync/__init__.py": "",
                    "agent_logger/sync/engine.py": (
                        "import json, os, sys\n"
                        "print(json.dumps({'argv': sys.argv[1:], 'home': os.environ.get('AGENT_LOGGER_HOME'), "
                        "'rt': os.environ.get('AGENT_RT_ROOT'), "
                        "'repo_cfg': os.environ.get('AGENT_LOGGER_REPO_CONFIG'), "
                        "'repos_yaml': os.environ.get('AGENT_WORKTREES_REPOS_YAML')}))\n"
                    ),
                },
            ),
        ):
            venv_dir = slot / ".venv"
            shutil.rmtree(venv_dir, ignore_errors=True)
            venv.create(venv_dir, with_pip=False, symlinks=False)
            site_dir = venv_dir / "Lib" / "site-packages"
            for rel, code in mod_files.items():
                dest = site_dir / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(code, encoding="utf-8")

        env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home)}
        expected_cs = str(suite / "apps" / "agent-codespaces")
        expected_logger = str(suite / "apps" / "agent-logger")

        # 1. Retained Windows task passes `owner` -> Python receives ['owner'], never ['owner', 'owner'].
        r_task = subprocess.run(
            [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(cs_bin / "codespaces-owner.ps1"), "owner"],
            env=env, capture_output=True, text=True, timeout=30, check=False,
        )
        assert r_task.returncode == 0, r_task.stderr
        assert json.loads(r_task.stdout.strip()) == {"argv": ["owner"], "home": expected_cs, "rt": expected_cs}

        # 2. `owner --status` forwards cleanly without duplicating `owner`.
        r_status = subprocess.run(
            [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(cs_bin / "codespaces-owner.ps1"), "owner", "--status"],
            env=env, capture_output=True, text=True, timeout=30, check=False,
        )
        assert r_status.returncode == 0, r_status.stderr
        assert json.loads(r_status.stdout.strip()) == {"argv": ["owner", "--status"], "home": expected_cs, "rt": expected_cs}

        # 3. `-EnsureSelected` runs ensure_owner_running(None) without forwarding the switch to Python.
        r_ensure = subprocess.run(
            [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(cs_bin / "codespaces-owner.ps1"), "-EnsureSelected"],
            env=env, capture_output=True, text=True, timeout=30, check=False,
        )
        assert r_ensure.returncode == 0, r_ensure.stderr
        assert json.loads(r_ensure.stdout.strip()) == {
            "ensured": True, "arg": None, "home": expected_cs, "rt": expected_cs,
        }

        # 4. `-EnsureSelected` with extra arguments is rejected.
        r_bad_ensure = subprocess.run(
            [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(cs_bin / "codespaces-owner.ps1"), "-EnsureSelected", "owner"],
            env=env, capture_output=True, text=True, timeout=30, check=False,
        )
        assert r_bad_ensure.returncode != 0
        assert "does not accept command arguments" in (r_bad_ensure.stderr + r_bad_ensure.stdout)

        # 5. Logger `session-sync-task.ps1` runs `run --prune` with new AGENT_LOGGER_HOME and preserved repo env.
        r_log = subprocess.run(
            [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(logger_bin / "session-sync-task.ps1")],
            env=env, capture_output=True, text=True, timeout=30, check=False,
        )
        assert r_log.returncode == 0, r_log.stderr
        assert json.loads(r_log.stdout.strip()) == {
            "argv": ["run", "--prune"],
            "home": expected_logger,
            "rt": expected_logger,
            "repo_cfg": "C:\\Users\\demo\\o'brien\\config.yaml",
            "repos_yaml": "C:\\Users\\demo\\repos.yaml",
        }

        # 6. Logger `session-sync-task.ps1` rejects command arguments.
        r_log_bad = subprocess.run(
            [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(logger_bin / "session-sync-task.ps1"), "extra"],
            env=env, capture_output=True, text=True, timeout=30, check=False,
        )
        assert r_log_bad.returncode != 0
        assert "does not accept command arguments" in (r_log_bad.stderr + r_log_bad.stdout)

    # Rollback restores both Windows service launchers byte-for-byte.
    assert shims.remove(home)["status"] == "removed"
    assert (cs_bin / "codespaces-owner.ps1").read_text(encoding="utf-8") == orig_owner_ps1
    assert (logger_bin / "session-sync-task.ps1").read_text(encoding="utf-8") == orig_logger_ps1


def test_onboarding_overlay_refresh_cli_overrides_inherited_promoted_footprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Explicit --local-promoted-footprint overrides inherited COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT."""
    from worktree_manager import (
        footprint_migration_services as migration_services,
        harness_onboarding,
        promoted_footprint,
    )

    home = tmp_path / "home"
    root = home / ".copilot-extensions"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    launcher = root / "apps" / "agent-worktrees" / "versions" / "1.0.0" / "agent-worktrees.ps1"
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.write_text("# stub\n", encoding="utf-8")
    folder_a = tmp_path / "footprint-a"
    folder_b = tmp_path / "footprint-b"
    anchor = tmp_path / "anchor"
    anchor.mkdir()

    monkeypatch.setenv(promoted_footprint.OVERRIDE_ENV, str(folder_a))
    monkeypatch.setenv(promoted_footprint.OVERRIDE_DISABLE_ENV, "1")
    monkeypatch.setattr(
        migration_services, "side_launcher",
        lambda _h, _app, _side: (launcher, root / "apps" / "agent-worktrees"),
    )

    captured: dict[str, Any] = {}

    def fake_run(argv: list[str], env: dict[str, str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured["argv"] = argv
        captured["env"] = dict(env)
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    monkeypatch.setattr(harness_onboarding, "_run_owned_refresh", fake_run)

    harness_onboarding._refresh_onboarded_overlays(
        root, local_promoted_folder=folder_b, anchors={"harness": anchor},
    )
    assert captured["env"][promoted_footprint.OVERRIDE_ENV] == str(folder_b)
    assert promoted_footprint.OVERRIDE_DISABLE_ENV not in captured["env"]
    assert "--checkout" in captured["argv"] and str(anchor) in captured["argv"]
    assert "--include-user-settings" not in captured["argv"]

    # Older agent-worktrees runtime without slot capability descriptor runs single checkout-only call.
    calls_old: list[list[str]] = []

    def fake_run_old(argv: list[str], _env: dict[str, str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls_old.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    monkeypatch.setattr(harness_onboarding, "_run_owned_refresh", fake_run_old)
    harness_onboarding._refresh_onboarded_overlays(
        root, local_promoted_folder=None, anchors={"harness": anchor},
    )
    assert len(calls_old) == 1
    assert "--include-user-settings" not in calls_old[0]
    assert "--checkout" in calls_old[0] and str(anchor) in calls_old[0]

    # Newer agent-worktrees runtime declaring refresh-promoted-overlays-v1.json passes the flag in separate call.
    slot_dir = launcher.parent
    descriptor = (
        slot_dir / ".venv" / "Lib" / "site-packages" / "agent_worktrees" / "refresh-promoted-overlays-v1.json"
        if os.name == "nt"
        else slot_dir / ".venv" / "lib" / "python3.12" / "site-packages" / "agent_worktrees" / "refresh-promoted-overlays-v1.json"
    )
    descriptor.parent.mkdir(parents=True, exist_ok=True)
    descriptor.write_text(
        json.dumps({
            "contract": "agent-worktrees.refresh-promoted-overlays",
            "version": 1,
            "capabilities": ["include-user-settings"],
            "legacy_default": "checkout-only",
        }),
        encoding="utf-8",
    )
    calls_new: list[list[str]] = []

    def fake_run_new(argv: list[str], _env: dict[str, str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls_new.append(list(argv))
        if "--include-user-settings" in argv:
            return subprocess.CompletedProcess(
                argv, 0,
                json.dumps({
                    "ok": True,
                    "errors": [],
                    "user_global_marketplace": {
                        "action": "skipped_incompatible_installed_plugins",
                        "incompatible_plugins": ["agent-bridge"],
                    },
                }),
                "",
            )
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    monkeypatch.setattr(harness_onboarding, "_run_owned_refresh", fake_run_new)
    harness_onboarding._refresh_onboarded_overlays(
        root, local_promoted_folder=None, anchors={"harness": anchor},
    )
    assert len(calls_new) == 2
    assert "--include-user-settings" not in calls_new[0]
    assert "--checkout" in calls_new[0] and str(anchor) in calls_new[0]
    assert "--include-user-settings" in calls_new[1]
    assert "--checkout" not in calls_new[1]
    assert "--no-anchors" in calls_new[1] and "--no-worktrees" in calls_new[1]
    warn_err = capsys.readouterr().err
    assert "agent-bridge" in warn_err
    assert "agent-worktrees refresh-promoted-overlays --include-user-settings" in warn_err

    # Published ~/.local/bin/agent-worktrees front-door fallback resolves capability from current-version slot.
    if os.name != "nt":
        (slot_dir / "agent-worktrees.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (root / "apps" / "agent-worktrees" / "current-version").write_text("1.0.0\n", encoding="utf-8")
    published = home / ".local" / "bin" / ("agent-worktrees.ps1" if os.name == "nt" else "agent-worktrees")
    published.parent.mkdir(parents=True, exist_ok=True)
    published.write_text(
        f"$root = '{root / 'apps' / 'agent-worktrees'}'\n$v = Get-Content (Join-Path $root 'current-version')\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(migration_services, "side_launcher", lambda _h, _app, _side: (published, False))
    calls_pub: list[list[str]] = []

    def fake_run_pub(argv: list[str], _env: dict[str, str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls_pub.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    monkeypatch.setattr(harness_onboarding, "_run_owned_refresh", fake_run_pub)
    harness_onboarding._refresh_onboarded_overlays(
        root, local_promoted_folder=None, anchors={"harness": anchor},
    )
    assert len(calls_pub) == 2
    assert "--include-user-settings" not in calls_pub[0]
    assert "--checkout" in calls_pub[0] and str(anchor) in calls_pub[0]
    assert "--include-user-settings" in calls_pub[1] and "--checkout" not in calls_pub[1]

    # When published launcher pins an older slot (0.9.0, no descriptor) while a newer slot (1.0.0)
    # IS installed with the descriptor, onboarding must NOT pass --include-user-settings.
    older_slot = root / "apps" / "agent-worktrees" / "versions" / "0.9.0"
    (older_slot / ".venv").mkdir(parents=True, exist_ok=True)
    published.write_text(f"& '{older_slot / 'agent-worktrees.ps1'}' @args\n", encoding="utf-8")
    calls_pinned_old: list[list[str]] = []

    def fake_run_pinned_old(argv: list[str], _env: dict[str, str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls_pinned_old.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    monkeypatch.setattr(harness_onboarding, "_run_owned_refresh", fake_run_pinned_old)
    harness_onboarding._refresh_onboarded_overlays(
        root, local_promoted_folder=None, anchors={"harness": anchor},
    )
    assert len(calls_pinned_old) == 1
    assert "--include-user-settings" not in calls_pinned_old[0]
    assert "--checkout" in calls_pinned_old[0] and str(anchor) in calls_pinned_old[0]

    # Real generated POSIX launcher (with `[ -n "$root" ] || root=...`) AND ~/.local/lib present
    # (no pyvenv.cfg) still resolves the actual slot, pins its executable, and runs separate profile reconciliation.
    (home / ".local" / "lib").mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        posix_slot_exec = slot_dir / "agent-worktrees.sh"
        posix_slot_exec.write_text("#!/bin/sh\n", encoding="utf-8")
    import importlib.util

    binstubs_path = Path(__file__).resolve().parents[2] / "libs" / "installer-engine" / "runtime_application_binstubs.py"
    spec = importlib.util.spec_from_file_location("_test_binstubs", binstubs_path)
    assert spec is not None and spec.loader is not None
    binstubs_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(binstubs_mod)
    posix_text = binstubs_mod.global_binstubs(
        "agent-worktrees",
        "AGENT_WORKTREES_ROOT",
        ".agent-worktrees",
        root=root / "apps" / "agent-worktrees",
    )["agent-worktrees"]
    published_posix = home / ".local" / "bin" / "agent-worktrees"
    published_posix.write_text(posix_text, encoding="utf-8")
    monkeypatch.setattr(migration_services, "side_launcher", lambda _h, _app, _side: (published_posix, False))
    calls_posix: list[list[str]] = []

    def fake_run_posix(argv: list[str], _env: dict[str, str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls_posix.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    monkeypatch.setattr(harness_onboarding, "_run_owned_refresh", fake_run_posix)
    harness_onboarding._refresh_onboarded_overlays(
        root, local_promoted_folder=None, anchors={"harness": anchor},
    )
    assert len(calls_posix) == 2
    assert "--include-user-settings" not in calls_posix[0]
    assert "--checkout" in calls_posix[0] and str(anchor) in calls_posix[0]
    assert "--include-user-settings" in calls_posix[1] and "--checkout" not in calls_posix[1]
    # Verify onboarding invoked the pinned slot executable directly (not the unpinned ~/.local/bin front door).
    assert any("versions" in part and "1.0.0" in part for part in calls_posix[1]), calls_posix[1]

    # Non-default --root stays checkout-only (must NOT pass --include-user-settings).
    non_default_root = tmp_path / "alt-home" / ".copilot-extensions"
    non_default_root.mkdir(parents=True)
    calls_non_default: list[list[str]] = []

    def fake_run_non_default(argv: list[str], _env: dict[str, str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls_non_default.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    monkeypatch.setattr(harness_onboarding, "_run_owned_refresh", fake_run_non_default)
    harness_onboarding._refresh_onboarded_overlays(
        non_default_root, local_promoted_folder=None, anchors={"harness": anchor},
    )
    assert len(calls_non_default) == 1
    assert "--include-user-settings" not in calls_non_default[0]


def test_onboarding_overlay_refresh_real_process_boundary_mixed_versions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real subprocess boundary (no subprocess.run mock): a prior checkout-only launcher
    rejecting --include-user-settings refreshes the checkout without touching user settings,
    while a current launcher running the real agent_worktrees CLI refreshes both."""
    import sys

    from worktree_manager import harness_onboarding

    repo_root = Path(__file__).resolve().parents[2]
    home = tmp_path / "home"
    root = home / ".copilot-extensions"
    main_mp = root / "main-marketplace"
    (main_mp / ".github" / "plugin").mkdir(parents=True)
    (main_mp / "plugins" / "agent-worktrees").mkdir(parents=True)
    (main_mp / "plugins" / "agent-worktrees" / "plugin.json").write_text(
        json.dumps({"name": "agent-worktrees", "version": "1.0.0"}), encoding="utf-8",
    )
    (main_mp / ".github" / "plugin" / "marketplace.json").write_text(
        json.dumps({
            "name": "copilot-extensions",
            "plugins": [{"name": "agent-worktrees", "source": "./plugins/agent-worktrees"}],
        }),
        encoding="utf-8",
    )
    (main_mp / ".github" / "release-pipeline-state.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.release-pipeline-state",
            "version": 1,
            "last_promotion": {"dev_head": "a" * 40},
        }),
        encoding="utf-8",
    )
    (root / "install-footprint").write_text("new\n", encoding="utf-8")
    (root / "main-marketplace-state.json").write_text(
        json.dumps({"source_repo": "ThomasMichon/copilot-extensions"}), encoding="utf-8",
    )

    copilot_home = home / ".copilot"
    copilot_home.mkdir(parents=True)
    user_settings = copilot_home / "settings.json"
    prior_upstream = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    user_settings.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": prior_upstream}}, indent=2) + "\n",
        encoding="utf-8",
    )
    initial_user_bytes = user_settings.read_bytes()

    anchor = tmp_path / "anchor-repo"
    anchor.mkdir()
    subprocess.run(
        ["git", "init", "-q", str(anchor)],
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("COPILOT_HOME", str(copilot_home))
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE", raising=False)

    app_root = root / "apps" / "agent-worktrees"

    def _write_slot_launcher(slot: Path, py_script: Path) -> None:
        if os.name == "nt":
            launcher = slot / "agent-worktrees.ps1"
            launcher.write_text(
                f"& '{sys.executable}' -B '{py_script}' @args\nexit $LASTEXITCODE\n",
                encoding="utf-8",
            )
        else:
            launcher = slot / "agent-worktrees"
            launcher.write_text(
                f"#!/bin/sh\nexec '{sys.executable}' -B '{py_script}' \"$@\"\n",
                encoding="utf-8",
            )
            launcher.chmod(0o755)

    # 1. Prior checkout-only launcher (slot 0.9.0, NO capability descriptor):
    #    real argparse parser rejects --include-user-settings with exit 2.
    old_slot = app_root / "versions" / "0.9.0"
    (old_slot / ".venv").mkdir(parents=True)
    old_py = old_slot / "old_cli.py"
    old_py.write_text(
        "import argparse, json, sys\n"
        "from pathlib import Path\n"
        "parser = argparse.ArgumentParser()\n"
        "sub = parser.add_subparsers(dest='cmd', required=True)\n"
        "p = sub.add_parser('refresh-promoted-overlays')\n"
        "p.add_argument('--json', action='store_true')\n"
        "p.add_argument('--checkout', action='append', default=[])\n"
        "args = parser.parse_args()\n"
        "for co in args.checkout:\n"
        "    out = Path(co) / '.github' / 'copilot' / 'settings.local.json'\n"
        "    out.parent.mkdir(parents=True, exist_ok=True)\n"
        f"    out.write_text(json.dumps({{'extraKnownMarketplaces': {{'copilot-extensions': {{'source': {{'source': 'directory', 'path': {main_mp.as_posix()!r}}}}}}}}}), encoding='utf-8')\n"
        "print(json.dumps({'processed': len(args.checkout), 'errors': []}))\n",
        encoding="utf-8",
    )
    _write_slot_launcher(old_slot, old_py)
    (app_root / "current-version").write_text("0.9.0\n", encoding="utf-8")

    harness_onboarding._refresh_onboarded_overlays(
        root, local_promoted_folder=None, anchors={"anchor": anchor},
    )
    checkout_overlay = anchor / ".github" / "copilot" / "settings.local.json"
    assert checkout_overlay.is_file()
    assert Path(
        json.loads(checkout_overlay.read_text(encoding="utf-8"))[
            "extraKnownMarketplaces"
        ]["copilot-extensions"]["source"]["path"]
    ).resolve() == main_mp.resolve()
    assert user_settings.read_bytes() == initial_user_bytes
    assert not (root / "agent-worktrees" / "promoted-user-marketplace.json").exists()

    # 2a. Current agent-worktrees launcher (slot 0.10.0, REAL shipped capability descriptor +
    #     REAL agent_worktrees CLI) WITHOUT a rollback-capable Manager slot installed:
    #     refreshes the checkout overlay, and the real CLI skips user settings because Manager lacks rollback.
    checkout_overlay.unlink()
    new_slot = app_root / "versions" / "0.10.0"
    site_pkg = (
        new_slot / ".venv" / "Lib" / "site-packages" / "agent_worktrees"
        if os.name == "nt"
        else new_slot / ".venv" / "lib" / "python3.12" / "site-packages" / "agent_worktrees"
    )
    site_pkg.mkdir(parents=True)
    real_descriptor = repo_root / "plugins" / "agent-worktrees" / "src" / "agent_worktrees" / "refresh-promoted-overlays-v1.json"
    (site_pkg / "refresh-promoted-overlays-v1.json").write_bytes(real_descriptor.read_bytes())

    extra_paths = [
        str(repo_root / "plugins" / "agent-worktrees" / "src"),
        *(str(p) for p in sorted((repo_root / "libs").glob("*/src"))),
    ]
    new_py = new_slot / "real_cli.py"
    new_py.write_text(
        "import argparse, sys\n"
        f"for p in {extra_paths!r}:\n"
        "    if p not in sys.path: sys.path.insert(0, p)\n"
        "from agent_worktrees import promoted_footprint_overlay as pfo\n"
        "parser = argparse.ArgumentParser()\n"
        "sub = parser.add_subparsers(dest='cmd', required=True)\n"
        "pfo.add_parsers(sub)\n"
        "args = parser.parse_args()\n"
        "raise SystemExit(pfo.cmd_refresh_promoted_overlays(args))\n",
        encoding="utf-8",
    )
    _write_slot_launcher(new_slot, new_py)
    (app_root / "current-version").write_text("0.10.0\n", encoding="utf-8")

    harness_onboarding._refresh_onboarded_overlays(
        root, local_promoted_folder=None, anchors={"anchor": anchor},
    )
    assert checkout_overlay.is_file()
    assert user_settings.read_bytes() == initial_user_bytes
    assert not (root / "agent-worktrees" / "promoted-user-marketplace.json").exists()

    # 2b. Supported pairing: install current Manager slot with the REAL shipped rollback descriptor
    #     (`user-marketplace-rollback-v1.json`). Real CLI now refreshes BOTH checkout and user settings.
    checkout_overlay.unlink()
    wm_root = root / "apps" / "worktree-manager"
    wm_slot = wm_root / "versions" / "1.0.0"
    wm_data = (
        wm_slot / ".venv" / "Lib" / "site-packages" / "worktree_manager" / "data"
        if os.name == "nt"
        else wm_slot / ".venv" / "lib" / "python3.12" / "site-packages" / "worktree_manager" / "data"
    )
    wm_data.mkdir(parents=True)
    real_wm_desc = repo_root / "worktree-manager" / "src" / "worktree_manager" / "data" / "user-marketplace-rollback-v1.json"
    (wm_data / "user-marketplace-rollback-v1.json").write_bytes(real_wm_desc.read_bytes())
    (wm_root / "current-version").write_text("1.0.0\n", encoding="utf-8")

    harness_onboarding._refresh_onboarded_overlays(
        root, local_promoted_folder=None, anchors={"anchor": anchor},
    )
    assert checkout_overlay.is_file()
    assert Path(
        json.loads(checkout_overlay.read_text(encoding="utf-8"))[
            "extraKnownMarketplaces"
        ]["copilot-extensions"]["source"]["path"]
    ).resolve() == main_mp.resolve()
    assert Path(
        json.loads(user_settings.read_text(encoding="utf-8"))[
            "extraKnownMarketplaces"
        ]["copilot-extensions"]["source"]["path"]
    ).resolve() == main_mp.resolve()
    assert (root / "agent-worktrees" / "promoted-user-marketplace.json").is_file()


def test_update_orchestration_distinguishes_standing_main_handoff_from_temporary_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Standing Manager update sets COPILOT_EXTENSIONS_STANDING_MAIN_HANDOFF=1 alongside the
    main-marketplace pin; temporary local promotion or caller override strips the handoff marker."""
    from contextlib import nullcontext
    from types import SimpleNamespace

    from worktree_manager import (
        engine_client as ec,
        manager_update_check,
        runtime_source_update,
        update_orchestration,
    )

    home = tmp_path / "home"
    main_mp = home / ".copilot-extensions" / "main-marketplace"
    temp_fp = tmp_path / "temp-fp"
    main_mp.mkdir(parents=True)
    temp_fp.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_STANDING_MAIN_HANDOFF", raising=False)
    monkeypatch.setattr(update_orchestration, "preflight_runtime_source", lambda *_a, **_kw: True)
    monkeypatch.setattr(manager_update_check, "invalidate", lambda: None)

    captured_envs: list[dict[str, str]] = []

    def fake_engine(_proj: Any, _argv: Any, **kw: Any) -> int:
        captured_envs.append(dict(kw.get("environment") or {}))
        return 0

    monkeypatch.setattr(ec, "run_engine_passthrough", fake_engine)
    run_obj = SimpleNamespace(
        child_environment=lambda env: dict(env or {}),
        self_update_phase=lambda: nullcontext(),
        say=lambda *_a, **_kw: None,
        record_self_update=lambda *_a, **_kw: None,
        record_engine_error=lambda *_a, **_kw: None,
    )

    # 1. Standing main-marketplace mirror handoff sets both OVERRIDE_ENV and STANDING_MAIN_HANDOFF=1.
    monkeypatch.setattr(
        runtime_source_update, "prepare_suite",
        lambda *_a, **_kw: runtime_source_update.PreparedSuite(
            arguments=[], payload_marketplace=main_mp,
        ),
    )
    assert update_orchestration.run_update_steps([], run_obj, version="1.0.0", fresh_manager=True) == 0  # type: ignore[arg-type]
    assert captured_envs[-1]["COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT"] == str(main_mp)
    assert captured_envs[-1].get("COPILOT_EXTENSIONS_STANDING_MAIN_HANDOFF") == "1"

    # 2. Temporary promoted_footprint strips STANDING_MAIN_HANDOFF even if inherited.
    monkeypatch.setenv("COPILOT_EXTENSIONS_STANDING_MAIN_HANDOFF", "1")
    monkeypatch.setattr(
        runtime_source_update, "prepare_suite",
        lambda *_a, **_kw: runtime_source_update.PreparedSuite(
            arguments=[], promoted_footprint=temp_fp,
        ),
    )
    assert update_orchestration.run_update_steps([], run_obj, version="1.0.0", fresh_manager=True) == 0  # type: ignore[arg-type]
    assert captured_envs[-1]["COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT"] == str(temp_fp)
    assert "COPILOT_EXTENSIONS_STANDING_MAIN_HANDOFF" not in captured_envs[-1]


def test_dispatch_and_index_retained_service_shims_move_interpreter_and_state_roots_with_rollback(
    tmp_path: Path,
) -> None:
    """Dispatch runtime-gate.{ps1,sh} and Index service-runtime.{ps1,sh} move code+state roots together and roll back cleanly."""
    import venv

    home = tmp_path
    suite = home / ".copilot-extensions"
    (suite / "install-footprint").parent.mkdir(parents=True, exist_ok=True)
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")

    disp_slot = _seed_new_app(home, "agent-dispatch", "0.28.0")
    idx_slot = _seed_new_app(home, "agent-index", "0.9.0")

    disp_bin = home / ".agent-dispatch" / "bin"
    disp_bin.mkdir(parents=True, exist_ok=True)
    orig_disp_ps1 = "# original dispatch runtime-gate.ps1\n"
    orig_disp_sh = "#!/bin/sh\necho original-dispatch\n"
    (disp_bin / "runtime-gate.ps1").write_text(orig_disp_ps1, encoding="utf-8")
    (disp_bin / "runtime-gate.sh").write_text(orig_disp_sh, encoding="utf-8")

    idx_root = home / ".agent-index"
    idx_bin = idx_root / "bin"
    idx_bin.mkdir(parents=True, exist_ok=True)
    orig_idx_ps1 = "# original index service-runtime.ps1\n"
    orig_idx_sh = "#!/bin/bash\necho original-index\n"
    (idx_bin / "service-runtime.ps1").write_text(orig_idx_ps1, encoding="utf-8")
    (idx_bin / "service-runtime.sh").write_text(orig_idx_sh, encoding="utf-8")
    (idx_root / "service.env").write_text("AGENT_INDEX_MARKER=legacy\n", encoding="utf-8")
    (suite / "apps" / "agent-index" / "service.env").write_text(
        "AGENT_INDEX_MARKER=incoming\n", encoding="utf-8",
    )

    assert shims.install(home)["status"] == "installed"
    assert shims.install(home)["installed"] == 0

    assert shims.SHIM_MARKER in (disp_bin / "runtime-gate.ps1").read_text(encoding="utf-8")
    assert 'export AGENT_DISPATCH_INSTALL_DIR="$new_root"' in (disp_bin / "runtime-gate.sh").read_text(encoding="utf-8")
    assert shims.SHIM_MARKER in (idx_bin / "service-runtime.ps1").read_text(encoding="utf-8")
    assert 'export AGENT_INDEX_HOME="$app_root"' in (idx_bin / "service-runtime.sh").read_text(encoding="utf-8")

    expected_disp = str(suite / "apps" / "agent-dispatch")
    expected_idx = str(suite / "apps" / "agent-index")

    for slot, mod_files in (
        (
            disp_slot,
            {
                "agent_dispatch/__init__.py": "",
                "agent_dispatch/__main__.py": (
                    "import json, os, sys\n"
                    "stdin = '' if sys.stdin.isatty() else sys.stdin.read()\n"
                    "print(json.dumps({'module': 'agent_dispatch', 'argv': sys.argv[1:], "
                    "'stdin': stdin, "
                    "'install_dir': os.environ.get('AGENT_DISPATCH_INSTALL_DIR'), "
                    "'rt': os.environ.get('AGENT_RT_ROOT')}))\n"
                ),
                "agent_dispatch/board_cli.py": (
                    "import json, os, sys\n"
                    "print(json.dumps({'module': 'agent_dispatch.board_cli', 'argv': sys.argv[1:], "
                    "'install_dir': os.environ.get('AGENT_DISPATCH_INSTALL_DIR')}))\n"
                ),
            },
        ),
        (
            idx_slot,
            {
                "agent_index/__init__.py": "",
                "agent_index/__main__.py": (
                    "import json, os, sys\n"
                    "print(json.dumps({'argv': sys.argv[1:], "
                    "'home': os.environ.get('AGENT_INDEX_HOME'), "
                    "'marker': os.environ.get('AGENT_INDEX_MARKER'), "
                    "'uv': os.environ.get('AGENT_INDEX_UV')}))\n"
                ),
            },
        ),
    ):
        venv_dir = slot / ".venv"
        shutil.rmtree(venv_dir, ignore_errors=True)
        venv.create(venv_dir, with_pip=False, symlinks=(os.name != "nt"))
        site_dir = (
            venv_dir / "Lib" / "site-packages"
            if os.name == "nt"
            else next((venv_dir / "lib").glob("python*/site-packages"))
        )
        for rel, code in mod_files.items():
            dest = site_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(code, encoding="utf-8")

    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"AGENT_DISPATCH_INSTALL_DIR", "AGENT_INDEX_HOME", "AGENT_INDEX_MARKER", "AGENT_RT_ROOT"}
    }
    env["HOME"] = str(home) if os.name == "nt" else home.as_posix()
    env["USERPROFILE"] = str(home)

    if os.name == "nt":
        shell = shutil.which("pwsh") or shutil.which("powershell")
        assert shell is not None
        r_disp = subprocess.run(
            [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(disp_bin / "runtime-gate.ps1"), "serve", "--check"],
            env=env, capture_output=True, text=True, timeout=30, check=False,
        )
        assert r_disp.returncode == 0, r_disp.stderr
        assert json.loads(r_disp.stdout.strip()) == {
            "module": "agent_dispatch", "argv": ["serve", "--check"], "stdin": "",
            "install_dir": expected_disp, "rt": expected_disp,
        }

        # Board CLI module selection via AGENT_DISPATCH_COMMAND_MODULE + unsupported module rejection.
        r_board = subprocess.run(
            [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(disp_bin / "runtime-gate.ps1"), "--port", "9090"],
            env={**env, "AGENT_DISPATCH_COMMAND_MODULE": "agent_dispatch.board_cli"},
            capture_output=True, text=True, timeout=30, check=False,
        )
        assert r_board.returncode == 0, r_board.stderr
        assert json.loads(r_board.stdout.strip()) == {
            "module": "agent_dispatch.board_cli", "argv": ["--port", "9090"], "install_dir": expected_disp,
        }
        r_bad_mod = subprocess.run(
            [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(disp_bin / "runtime-gate.ps1")],
            env={**env, "AGENT_DISPATCH_COMMAND_MODULE": "os"},
            capture_output=True, text=True, timeout=30, check=False,
        )
        assert r_bad_mod.returncode == 126

        # Legacy argument-passing mode preserves embedded JSON quotes, empty args, and UTF-8 piped input.
        r_legacy_pipe = subprocess.run(
            [
                shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
                (
                    "$PSNativeCommandArgumentPassing = 'Legacy'; "
                    f"'café — résumé' | & '{disp_bin / 'runtime-gate.ps1'}' --criteria-json '[\"label\"]' ''"
                ),
            ],
            env=env, capture_output=True, text=True, encoding="utf-8", timeout=30, check=False,
        )
        assert r_legacy_pipe.returncode == 0, r_legacy_pipe.stderr
        parsed_pipe = json.loads(r_legacy_pipe.stdout.strip())
        assert parsed_pipe["argv"] == ["--criteria-json", '["label"]', ""]
        assert parsed_pipe["stdin"].strip() == "café — résumé"

        # Simulate legacy service.ps1 loading legacy service.env first, then dot-sourcing service-runtime.ps1.
        r_idx = subprocess.run(
            [
                shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
                (
                    "$env:AGENT_INDEX_MARKER = 'legacy'; "
                    f". '{idx_bin / 'service-runtime.ps1'}' -Root '{idx_root}' -Uv 'C:\\uv.exe'; "
                    "& $IndexServicePython -I -B -X utf8 -m agent_index start"
                ),
            ],
            env=env, capture_output=True, text=True, timeout=30, check=False,
        )
        assert r_idx.returncode == 0, r_idx.stderr
        assert json.loads(r_idx.stdout.strip()) == {
            "argv": ["start"], "home": expected_idx, "marker": "incoming", "uv": "C:\\uv.exe",
        }
    else:
        r_disp = subprocess.run(
            ["/bin/sh", str(disp_bin / "runtime-gate.sh"), "serve", "--check"],
            env=env, capture_output=True, text=True, timeout=30, check=False,
        )
        assert r_disp.returncode == 0, r_disp.stderr
        assert json.loads(r_disp.stdout.strip()) == {
            "module": "agent_dispatch", "argv": ["serve", "--check"], "stdin": "",
            "install_dir": expected_disp, "rt": expected_disp,
        }

        r_board = subprocess.run(
            ["/bin/sh", str(disp_bin / "runtime-gate.sh"), "--port", "9090"],
            env={**env, "AGENT_DISPATCH_COMMAND_MODULE": "agent_dispatch.board_cli"},
            capture_output=True, text=True, timeout=30, check=False,
        )
        assert r_board.returncode == 0, r_board.stderr
        assert json.loads(r_board.stdout.strip()) == {
            "module": "agent_dispatch.board_cli", "argv": ["--port", "9090"], "install_dir": expected_disp,
        }
        r_bad_mod = subprocess.run(
            ["/bin/sh", str(disp_bin / "runtime-gate.sh")],
            env={**env, "AGENT_DISPATCH_COMMAND_MODULE": "os"},
            capture_output=True, text=True, timeout=30, check=False,
        )
        assert r_bad_mod.returncode == 126

        r_idx = subprocess.run(
            ["/bin/bash", str(idx_bin / "service-runtime.sh"), idx_root.as_posix(), "/usr/bin/uv", "service", ""],
            env=env, capture_output=True, text=True, timeout=30, check=False,
        )
        assert r_idx.returncode == 0, r_idx.stderr
        assert json.loads(r_idx.stdout.strip()) == {
            "argv": ["start"], "home": expected_idx, "marker": "incoming", "uv": "/usr/bin/uv",
        }

    # Rollback restores all four Dispatch and Index service files byte-for-byte.
    assert shims.remove(home)["status"] == "removed"
    assert (disp_bin / "runtime-gate.ps1").read_text(encoding="utf-8") == orig_disp_ps1
    assert (disp_bin / "runtime-gate.sh").read_text(encoding="utf-8") == orig_disp_sh
    assert (idx_bin / "service-runtime.ps1").read_text(encoding="utf-8") == orig_idx_ps1
    assert (idx_bin / "service-runtime.sh").read_text(encoding="utf-8") == orig_idx_sh


def test_bridge_retained_posix_service_shim_moves_interpreter_and_config_roots_with_rollback(
    tmp_path: Path,
) -> None:
    """Retained ~/.agent-bridge/bin/start-agent-bridge forwards both interpreter and install/config/log roots with rollback."""
    import venv

    home = tmp_path
    suite = home / ".copilot-extensions"
    (suite / "install-footprint").parent.mkdir(parents=True, exist_ok=True)
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")

    bridge_slot = _seed_new_app(home, "agent-bridge", "0.21.0")
    bridge_bin = home / ".agent-bridge" / "bin"
    bridge_bin.mkdir(parents=True, exist_ok=True)
    orig_start = "#!/usr/bin/env bash\necho original-bridge\n"
    (bridge_bin / "start-agent-bridge").write_text(orig_start, encoding="utf-8")

    assert shims.install(home)["status"] == "installed"
    assert shims.install(home)["installed"] == 0

    shimmed = (bridge_bin / "start-agent-bridge").read_text(encoding="utf-8")
    assert shims.SHIM_MARKER in shimmed
    assert 'export AGENT_BRIDGE_INSTALL_DIR="$new_root"' in shimmed
    assert 'export AGENT_BRIDGE_CONFIG_DIR="$new_root"' in shimmed
    assert 'export AGENT_BRIDGE_CONNECT_LOG="$new_root/logs/connect.log"' in shimmed
    assert 'exec "$py" -I -B -X utf8 -m agent_bridge start "$@"' in shimmed

    if os.name != "nt":
        venv_dir = bridge_slot / ".venv"
        shutil.rmtree(venv_dir, ignore_errors=True)
        venv.create(venv_dir, with_pip=False, symlinks=True)
        site_dir = next((venv_dir / "lib").glob("python*/site-packages"))
        pkg = site_dir / "agent_bridge"
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / "__init__.py").write_text("", encoding="utf-8")
        (pkg / "__main__.py").write_text(
            "import json, os, sys\n"
            "print(json.dumps({'argv': sys.argv[1:], "
            "'install': os.environ.get('AGENT_BRIDGE_INSTALL_DIR'), "
            "'config': os.environ.get('AGENT_BRIDGE_CONFIG_DIR'), "
            "'log': os.environ.get('AGENT_BRIDGE_CONNECT_LOG'), "
            "'cwd': os.getcwd()}))\n",
            encoding="utf-8",
        )
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in {"AGENT_BRIDGE_INSTALL_DIR", "AGENT_BRIDGE_CONFIG_DIR", "AGENT_BRIDGE_CONNECT_LOG", "AGENT_RT_ROOT"}
        }
        env["HOME"] = home.as_posix()
        env["USERPROFILE"] = str(home)
        r = subprocess.run(
            ["/bin/bash", str(bridge_bin / "start-agent-bridge"), "--port", "7777"],
            env=env, capture_output=True, text=True, timeout=30, check=False,
        )
        assert r.returncode == 0, r.stderr
        expected = (suite / "apps" / "agent-bridge").as_posix()
        data = json.loads(r.stdout.strip())
        assert data["argv"] == ["start", "--port", "7777"]
        assert data["install"] == expected
        assert data["config"] == expected
        assert data["log"] == f"{expected}/logs/connect.log"
        assert Path(data["cwd"]).resolve() == (suite / "apps" / "agent-bridge").resolve()

    assert shims.remove(home)["status"] == "removed"
    assert (bridge_bin / "start-agent-bridge").read_text(encoding="utf-8") == orig_start


def test_legacy_runtime_launcher_shim_refuses_legacy_daemon_under_new_footprint_and_rolls_back(
    tmp_path: Path,
) -> None:
    """Legacy ~/.agent-worktrees/versions/<v>/.runtime-bootstrap/runtime_launcher.py
    is wrapped with a reversible guard that refuses legacy resident daemon launches
    while install-footprint=new, preserves non-daemon & legacy-selector execution,
    and restores byte-for-byte on rollback."""
    import sys

    home = tmp_path / "home"
    suite = home / ".copilot-extensions"
    selector = suite / "install-footprint"
    selector.parent.mkdir(parents=True)
    selector.write_text("new\n", encoding="utf-8")

    new_aw = suite / "apps" / "agent-worktrees"
    new_slot = new_aw / "versions" / "1.51.20-dev1"
    new_slot.mkdir(parents=True)
    (new_aw / "current-version").write_text("1.51.20-dev1\n", encoding="utf-8")

    legacy_aw = home / ".agent-worktrees"
    (legacy_aw / "bin").mkdir(parents=True)
    legacy_slot = legacy_aw / "versions" / "1.44.1-dev1"
    bootstrap = legacy_slot / ".runtime-bootstrap"
    bootstrap.mkdir(parents=True)
    (legacy_aw / "current-version").write_text("1.44.1-dev1\n", encoding="utf-8")
    launcher = bootstrap / "runtime_launcher.py"
    marker_out = tmp_path / "launcher-ran.txt"
    original_launcher = (
        '"""Slot-local bootstrap."""\n'
        "\n"
        "from __future__ import annotations\n"
        "\n"
        "import sys\n"
        f"with open({str(marker_out)!r}, 'a', encoding='utf-8') as _f:\n"
        "    _f.write(' '.join(sys.argv[1:]) + '\\n')\n"
    )
    launcher.write_text(original_launcher, encoding="utf-8")

    first = shims.install(home)
    assert first["status"] == "installed"
    assert first["installed"] > 0
    wrapped_text = launcher.read_text(encoding="utf-8")
    assert shims.SHIM_MARKER in wrapped_text

    # Idempotent second run writes zero files.
    second = shims.install(home)
    assert second["status"] == "installed"
    assert second["installed"] == 0

    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"COPILOT_EXTENSIONS_CONTEXT", "AGENT_RT_FOLLOW"}
    }
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)

    # Legacy status-monitor (direct, --runtime-identity, and supported CLI prefixes) is refused under new.
    for argv in (
        ["-m", "agent_worktrees", "status-monitor"],
        ["--runtime-identity", "a" * 32 + ":" + "b" * 64, "-m", "agent_worktrees", "status-monitor"],
        ["-m", "agent_worktrees", "agent-worktrees", "status-monitor"],
        ["-m", "agent_worktrees", "--project", "demo", "status-monitor"],
        ["-m", "agent_worktrees", "--project=demo", "status-monitor"],
        ["-m", "agent_worktrees", "-p", "demo", "status-monitor"],
        ["-m", "agent_worktrees", "-pdemo", "status-monitor"],
        ["-m", "agent_worktrees", "agent-worktrees", "--project", "demo", "status-monitor"],
        ["-m", "agent_worktrees", "--project", "demo", "agent-worktrees", "status-monitor"],
        ["-m", "agent_worktrees", "worktrees", "status-monitor"],
        ["-m", "agent_worktrees", "worktree", "status-monitor"],
        ["-m", "agent_worktrees", "--project", "demo", "worktree", "status-monitor"],
        ["-m", "agent_worktrees", "--force-tty", "status-monitor"],
        ["-m", "agent_worktrees", "-p", "demo", "worktrees", "--force-tty", "status-monitor"],
        ["-m", "agent_worktrees.__main__", "--project=demo", "status-monitor-restart"],
        ["-m", "agent_worktrees", "status-updater"],
    ):
        proc = subprocess.run(
            [sys.executable, "-I", "-S", "-B", str(launcher), *argv],
            env=env, capture_output=True, text=True, timeout=15, check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert "refused legacy ~/.agent-worktrees" in proc.stderr
    assert not marker_out.exists()

    # Non-daemon invocations still execute the retained launcher.
    non_daemon = subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(launcher), "-m", "agent_worktrees", "list"],
        env=env, capture_output=True, text=True, timeout=15, check=False,
    )
    assert non_daemon.returncode == 0, non_daemon.stderr
    assert marker_out.read_text(encoding="utf-8").strip() == "-m agent_worktrees list"

    # Switching selector back to legacy allows status-monitor even before restore runs.
    selector.write_text("legacy\n", encoding="utf-8")
    legacy_run = subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(launcher), "-m", "agent_worktrees", "status-monitor"],
        env=env, capture_output=True, text=True, timeout=15, check=False,
    )
    assert legacy_run.returncode == 0, legacy_run.stderr
    assert "-m agent_worktrees status-monitor" in marker_out.read_text(encoding="utf-8")

    # Rollback restores runtime_launcher.py byte-for-byte.
    assert shims.remove(home)["status"] == "removed"
    assert launcher.read_text(encoding="utf-8") == original_launcher


@pytest.mark.parametrize("alias_kind", ["legacy-root", "versions-dir"])
def test_legacy_runtime_launcher_shim_skips_aliased_active_app_tree(
    tmp_path: Path, alias_kind: str,
) -> None:
    """When ~/.agent-worktrees or ~/.agent-worktrees/versions aliases the active
    apps/agent-worktrees tree via a symlink or Windows junction, shims.install()
    must never wrap the active footprint's runtime_launcher.py."""
    home = tmp_path / "home"
    suite = home / ".copilot-extensions"
    selector = suite / "install-footprint"
    selector.parent.mkdir(parents=True)
    selector.write_text("new\n", encoding="utf-8")

    new_aw = suite / "apps" / "agent-worktrees"
    new_slot = new_aw / "versions" / "1.51.20-dev1"
    active_bootstrap = new_slot / ".runtime-bootstrap"
    active_bootstrap.mkdir(parents=True)
    (new_aw / "current-version").write_text("1.51.20-dev1\n", encoding="utf-8")
    active_launcher = active_bootstrap / "runtime_launcher.py"
    original_active = '"""Active app launcher."""\nfrom __future__ import annotations\nprint("active")\n'
    active_launcher.write_text(original_active, encoding="utf-8")

    legacy_aw = home / ".agent-worktrees"
    if alias_kind == "legacy-root":
        link_path = legacy_aw
        target_path = new_aw
    else:
        legacy_aw.mkdir(parents=True)
        (legacy_aw / "current-version").write_text("1.51.20-dev1\n", encoding="utf-8")
        link_path = legacy_aw / "versions"
        target_path = new_aw / "versions"

    if os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(target_path)],
            capture_output=True, text=True, check=False,
        )
        assert proc.returncode == 0, proc.stderr + proc.stdout
    else:
        link_path.symlink_to(target_path, target_is_directory=True)

    result = shims.install(home)
    assert result["status"] == "installed"
    assert active_launcher.read_text(encoding="utf-8") == original_active
    assert shims.SHIM_MARKER not in active_launcher.read_text(encoding="utf-8")







