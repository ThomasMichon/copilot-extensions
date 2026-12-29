"""Regression tests for retiring ``AGENT_WORKTREES_IDENTITY_VAULT_*`` overrides (#17696)."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from agent_worktrees import config as cfg
from agent_worktrees import (
    daemon_launch_context,
    git_ops,
    github_credentials,
    identity_marker,
    identity_vault,
    launch_environment,
    repos,
)
from agent_worktrees import identity_vault_cli as cli
from agent_worktrees import identity_vault_settings as settings


def _valid_source(tmp_path: Path, adapter: Path) -> dict[str, object]:
    return {
        "version": 1,
        "argv": [sys.executable, str(adapter)],
        "entry": "Identity/PR-attribution",
        "env": {
            "COPILOT_EXTENSIONS_CONTEXT": "",
            "AGENT_VAULT_CACHE": "1",
            "AGENT_VAULT_CACHE_DIR": str((tmp_path / "protected").resolve()),
            "AGENT_VAULT_PINNED_CONTEXT": json.dumps({
                "version": 1,
                "kpdb": str((tmp_path / "owner.kdbx").resolve()),
                "group": "",
                "vault_name": "",
                "port": 19999,
            }),
        },
    }


def _vault_args(verb: str) -> argparse.Namespace:
    return argparse.Namespace(
        identity_vault_command=verb,
        json=True,
        vault_argv=None,
        vault_context=None,
        entry=None,
        prompt=False,
        initialize_owner=False,
        confirm_first_owner=False,
        require_encrypted=None,
    )


@pytest.mark.parametrize(
    ("legacy_argv", "legacy_entry"),
    [
        ("", ""),
        ("", "Identity/Stale"),
        ("   ", "Legacy/Old"),
        ("not-json", "Legacy/Old"),
        (json.dumps(["/stale/nonexistent-vault"]), "Identity/Wrong"),
    ],
)
def test_inherited_empty_and_stale_overrides_ignored_with_valid_file_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    legacy_argv: str,
    legacy_entry: str,
) -> None:
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv(identity_marker.KEY_ENV_VAR, raising=False)
    monkeypatch.setenv(identity_vault.ARGV_ENV, legacy_argv)
    monkeypatch.setenv(identity_vault.ENTRY_ENV, legacy_entry)
    monkeypatch.setenv("AGENT_WORKTREES_IDENTITY_VAULT_EXTRA", "stale")

    key = b"a" * 32
    adapter = tmp_path / "vault-ok.py"
    adapter.write_text(
        "import base64, os, sys\n"
        "assert not any(k.upper().startswith('AGENT_WORKTREES_IDENTITY_VAULT_') "
        "for k in os.environ)\n"
        f"print(base64.b64encode({key!r}).decode())\n",
        encoding="utf-8",
    )
    settings.save_settings(_valid_source(tmp_path, adapter))

    assert identity_marker.load_identity_key() == key
    assert cli.cmd_identity_vault(_vault_args("status")) == 0
    status_doc = json.loads(capsys.readouterr().out)
    assert status_doc["ready"] is True
    assert status_doc["overrides"] == []
    assert cli.cmd_identity_vault(_vault_args("verify")) == 0
    verify_doc = json.loads(capsys.readouterr().out)
    assert verify_doc == {"version": 1, "ready": True, "cache_only": True, "roundtrip": True}


@pytest.mark.parametrize("corrupt_body", ["{not-json", "{}", '{"version": 99}'])
def test_invalid_file_config_rejects_without_fallback_even_with_valid_retired_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    corrupt_body: str,
) -> None:
    install = tmp_path / ".agent-worktrees"
    install.mkdir()
    monkeypatch.setattr(cfg, "install_dir", lambda: install)
    monkeypatch.delenv(identity_marker.KEY_ENV_VAR, raising=False)

    # Even if retired env points to a working adapter and OneDrive has a key,
    # an invalid authoritative file configuration must fail closed.
    adapter = tmp_path / "retired-adapter.py"
    adapter.write_text(
        f"import base64; print(base64.b64encode({(b'z' * 32)!r}).decode())\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(identity_vault.ARGV_ENV, json.dumps([sys.executable, str(adapter)]))
    monkeypatch.setattr(
        identity_marker, "default_identity_key_path",
        lambda: pytest.fail("invalid file config must never fall back to another identity"),
    )
    settings.settings_path().write_text(corrupt_body, encoding="utf-8")

    result = identity_vault.load_cached_vault_keys_result()
    assert result.keys == ()
    assert result.reason == "config_invalid"
    assert identity_marker.load_identity_key() is None
    assert identity_marker.is_encrypted_identity_required() is True


def test_launchers_daemon_and_wrappers_strip_retired_vault_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(identity_vault.ARGV_ENV, '["/stale/vault"]')
    monkeypatch.setenv(identity_vault.ENTRY_ENV, "")
    monkeypatch.setenv("AGENT_WORKTREES_IDENTITY_VAULT_CUSTOM", "stale")

    # 1. identity_vault_settings source & discovery environments
    source = _valid_source(tmp_path, tmp_path / "vault.py")
    src_env = settings.source_environment(source)
    disc_env = settings.discovery_environment()
    for env_map in (src_env, disc_env):
        assert not any(
            k.upper().startswith(settings.RETIRED_VAULT_ENV_PREFIX) for k in env_map
        )

    # 2. daemon_launch_context.build (both refresh=False and refresh=True)
    inherited = {
        **os.environ,
        identity_vault.ARGV_ENV: '["/stale/vault"]',
        identity_vault.ENTRY_ENV: "",
        "AGENT_WORKTREES_IDENTITY_VAULT_EXTRA": "1",
    }
    daemon_plain = daemon_launch_context.build(
        inherited,
        refresh=False,
        fresh=lambda *, overrides: dict(overrides),
        git=lambda *, env: "git",
        auth_excluded=(),
        scoped=(),
        paths=(),
    )
    daemon_refreshed = daemon_launch_context.build(
        inherited,
        refresh=True,
        fresh=lambda *, overrides: dict(overrides),
        git=lambda *, env: "git",
        auth_excluded=(),
        scoped=(),
        paths=(),
    )
    for env_map in (daemon_plain, daemon_refreshed):
        assert not any(
            k.upper().startswith(settings.RETIRED_VAULT_ENV_PREFIX) for k in env_map
        )

    # 3. launch_environment._build_env scrubs repo session_env and profile.env
    monkeypatch.setattr(cfg, "project_dir", lambda project=None: tmp_path)
    monkeypatch.setattr(launch_environment, "_agent_index_enabled", lambda *a, **k: False)
    profile = cfg.CopilotProfile(
        name="p",
        label="p",
        env={
            identity_vault.ARGV_ENV: '["/profile/vault"]',
            "KEEP_ME": "1",
        },
    )
    built = launch_environment._build_env(
        profile,
        session_env={identity_vault.ENTRY_ENV: "Stale/Entry", "SESSION_OK": "1"},
        work_dir=str(tmp_path),
    )
    assert built["KEEP_ME"] == "1"
    assert built["SESSION_OK"] == "1"
    assert not any(
        k.upper().startswith(settings.RETIRED_VAULT_ENV_PREFIX) for k in built
    )

    # 4. github_credentials.gh_env_for_repo scrubs retired env before launching gh
    monkeypatch.setattr(repos, "account_for_github_slug", lambda *a, **k: None)
    monkeypatch.setattr(git_ops, "gh_token_for_account", lambda login: None)
    gh_env, _, _ = github_credentials.gh_env_for_repo("example/demo")
    assert not any(
        k.upper().startswith(settings.RETIRED_VAULT_ENV_PREFIX) for k in gh_env
    )


def test_launch_command_wrapper_unsets_retired_vault_env(tmp_path: Path) -> None:
    scripts_dir = Path(__file__).resolve().parents[1] / "scripts"
    env = {
        **os.environ,
        identity_vault.ARGV_ENV: '["/stale/vault"]',
        identity_vault.ENTRY_ENV: "",
        "AGENT_WORKTREES_IDENTITY_VAULT_CUSTOM": "stale",
    }
    probe_code = (
        "import json, os; "
        "print(json.dumps([k for k in os.environ "
        "if k.upper().startswith('AGENT_WORKTREES_IDENTITY_VAULT_')]))"
    )
    if os.name == "nt":
        ps_host = shutil.which("pwsh") or shutil.which("powershell")
        assert ps_host is not None
        cmd = [
            ps_host, "-NoProfile", "-NoLogo", "-ExecutionPolicy", "Bypass",
            "-File", str(scripts_dir / "launch-command.ps1"),
            "--", sys.executable, "-c", probe_code,
        ]
    else:
        cmd = [
            "bash", str(scripts_dir / "launch-command.sh"),
            "--", sys.executable, "-c", probe_code,
        ]
    proc = subprocess.run(
        cmd, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert json.loads(proc.stdout.strip()) == []


@pytest.mark.skipif(os.name != "nt", reason="Windows default-setup.ps1 EnvScript import")
def test_default_setup_ps1_rescrubs_retired_vault_env_exported_by_env_script(
    tmp_path: Path,
) -> None:
    """A legacy -EnvScript exporting retired vault vars must not leak to hooks or Copilot."""
    scripts_dir = Path(__file__).resolve().parents[1] / "scripts"
    ps_host = shutil.which("pwsh") or shutil.which("powershell")
    assert ps_host is not None

    env_script = tmp_path / "legacy-env.cmd"
    env_script.write_text(
        "@echo off\r\n"
        'set "KEEP_BUILD_VAR=preserved"\r\n'
        'set "AGENT_WORKTREES_IDENTITY_VAULT_ARGV=[\\"/legacy/vault\\"]"\r\n'
        'set "AGENT_WORKTREES_IDENTITY_VAULT_ENTRY=Legacy/Entry"\r\n',
        encoding="utf-8",
    )
    hook_out = tmp_path / "hook-env.json"
    setup_hook = tmp_path / "probe-hook.ps1"
    setup_hook.write_text(
        "$retired = @(Get-ChildItem Env:AGENT_WORKTREES_IDENTITY_VAULT_* "
        "-ErrorAction SilentlyContinue | Select-Object -ExpandProperty Name)\n"
        "@{ keep = $env:KEEP_BUILD_VAR; retired = $retired } | "
        f"ConvertTo-Json -Compress | Set-Content -Path '{hook_out}' -Encoding UTF8\n",
        encoding="utf-8",
    )
    copilot_out = tmp_path / "copilot-env.json"
    fake_copilot = tmp_path / "fake-copilot.cmd"
    fake_copilot.write_text(
        "@echo off\r\n"
        f'"{sys.executable}" -c "import json, os, pathlib; '
        "data = {'keep': os.environ.get('KEEP_BUILD_VAR'), "
        "'retired': [k for k in os.environ "
        "if k.upper().startswith('AGENT_WORKTREES_IDENTITY_VAULT_')]}; "
        f"pathlib.Path(r'{copilot_out}').write_text(json.dumps(data), encoding='utf-8')\"\r\n",
        encoding="utf-8",
    )
    env = {
        **os.environ,
        identity_vault.ARGV_ENV: '["/inherited/vault"]',
        identity_vault.ENTRY_ENV: "",
    }
    proc = subprocess.run(
        [
            ps_host, "-NoProfile", "-NoLogo", "-ExecutionPolicy", "Bypass",
            "-File", str(scripts_dir / "default-setup.ps1"),
            "-Machine", "fixture-host",
            "-EnvScript", str(env_script),
            "-SetupHook", str(setup_hook),
            "-ConfigRoot", str(tmp_path),
            "-RuntimePython", sys.executable,
            "-CopilotPath", str(fake_copilot),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    hook_data = json.loads(hook_out.read_text(encoding="utf-8-sig"))
    copilot_data = json.loads(copilot_out.read_text(encoding="utf-8"))
    assert hook_data["keep"] == "preserved"
    assert hook_data["retired"] == []
    assert copilot_data == {"keep": "preserved", "retired": []}

