"""Tests for identity-vault strict encryption persistence, decode CLI, and multi-key keyrings."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import (
    config as cfg,
    identity_github,
    identity_marker,
    identity_vault,
    identity_vault_cli as cli,
    identity_vault_settings as settings,
)


@pytest.fixture
def vault_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    install = tmp_path / ".agent-worktrees"
    install.mkdir()
    monkeypatch.setattr(cfg, "install_dir", lambda: install)
    for var in (
        identity_marker.KEY_ENV_VAR,
        identity_vault.ARGV_ENV,
        identity_vault.ENTRY_ENV,
        identity_github.REQUIRE_ENCRYPTED_ENV,
    ):
        monkeypatch.delenv(var, raising=False)
    vault_cmd = str((tmp_path / "agent-vault").resolve())
    cache_dir = str((tmp_path / "cache").resolve())
    kpdb = str((tmp_path / "shared.kdbx").resolve())
    return {
        "version": 1,
        "argv": [vault_cmd],
        "entry": "Identity/PR-attribution",
        "env": {
            "COPILOT_EXTENSIONS_CONTEXT": "",
            "AGENT_VAULT_CACHE": "1",
            "AGENT_VAULT_CACHE_DIR": cache_dir,
            "AGENT_VAULT_PINNED_CONTEXT": json.dumps(
                {"version": 1, "kpdb": kpdb, "group": "Team", "vault_name": "", "port": 19999}
            ),
        },
    }


def _vault_args(verb: str, **overrides: Any) -> argparse.Namespace:
    ns = argparse.Namespace(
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
    for k, v in overrides.items():
        setattr(ns, k, v)
    return ns


def test_require_encrypted_persists_preserves_and_fails_closed(
    vault_source: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "_candidate", lambda a: vault_source)
    monkeypatch.setattr(cli, "_vault_json", lambda *a, **k: {"version": 1, "status": "reused", "cached": True})
    monkeypatch.setattr(
        cli, "_fresh_probe",
        lambda selected: {"version": 1, "ready": True, "cache_only": True, "roundtrip": True},
    )
    monkeypatch.setattr(cli, "_cache_ready", lambda selected: True)

    assert identity_marker.is_encrypted_identity_required() is False

    # Enable strict mode via --require-encrypted; identity-vault.json MUST keep
    # its original 4-key schema (rollback compatibility) while policy lives in sidecar
    assert cli.cmd_identity_vault(_vault_args("setup", require_encrypted=True)) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ready"] is True and out["require_encrypted"] is True
    assert identity_marker.is_encrypted_identity_required() is True
    persisted_source = json.loads(settings.settings_path().read_text(encoding="utf-8"))
    assert set(persisted_source) == {"version", "argv", "entry", "env"}
    assert settings.policy_path().is_file()

    # Status reports ready=True and require_encrypted=True
    assert cli.cmd_identity_vault(_vault_args("status")) == 0
    st = json.loads(capsys.readouterr().out)
    assert st["ready"] is True and st["require_encrypted"] is True

    # Re-running setup without --require-encrypted preserves strict mode
    assert cli.cmd_identity_vault(_vault_args("setup", require_encrypted=None)) == 0
    assert json.loads(capsys.readouterr().out)["require_encrypted"] is True
    assert identity_marker.is_encrypted_identity_required() is True

    # Explicit --no-require-encrypted disables strict mode and removes sidecar
    assert cli.cmd_identity_vault(_vault_args("setup", require_encrypted=False)) == 0
    assert json.loads(capsys.readouterr().out)["require_encrypted"] is False
    assert identity_marker.is_encrypted_identity_required() is False
    assert not settings.policy_path().exists()

    # Ordinary setup without strict flags preserves exact legacy response keys
    # AND must never unlink a strict policy enabled concurrently during setup!
    def enable_concurrent_strict(selected: dict[str, Any]) -> dict[str, Any]:
        settings.save_policy(require_encrypted=True)
        return {"version": 1, "ready": True, "cache_only": True, "roundtrip": True}

    with monkeypatch.context() as mp:
        mp.setattr(cli, "_fresh_probe", enable_concurrent_strict)
        assert cli.cmd_identity_vault(_vault_args("setup", require_encrypted=None)) == 0
        assert json.loads(capsys.readouterr().out) == {
            "version": 1, "configured": True, "ready": True, "key": "reused",
        }
    assert settings.policy_path().is_file()
    assert identity_marker.is_encrypted_identity_required() is True
    settings.save_policy(require_encrypted=False)

    # Non-boolean require_encrypted is rejected by policy validation
    with pytest.raises(ValueError, match="boolean"):
        settings.validate_policy({"version": 1, "require_encrypted": 1})

    # Corrupted policy or source file fails closed, and recovery preserves strict mode
    settings.policy_path().write_text("{corrupt", encoding="utf-8")
    assert identity_marker.is_encrypted_identity_required() is True
    assert cli.cmd_identity_vault(_vault_args("setup", require_encrypted=None)) == 0
    recovered = json.loads(capsys.readouterr().out)
    assert recovered["ready"] is True and recovered["require_encrypted"] is True
    assert identity_marker.is_encrypted_identity_required() is True

    settings.save_policy(require_encrypted=False)
    settings.settings_path().write_text("{corrupt", encoding="utf-8")
    assert identity_marker.is_encrypted_identity_required() is True
    # If strict policy write fails during recovery, corrupt source must remain untouched
    # so fail-closed enforcement is never weakened.
    with monkeypatch.context() as mp:
        mp.setattr(
            settings, "save_policy",
            lambda *, require_encrypted: (_ for _ in ()).throw(OSError("disk full")),
        )
        assert cli.cmd_identity_vault(_vault_args("setup", require_encrypted=None)) == 1
        capsys.readouterr()
    assert settings.settings_path().read_text(encoding="utf-8") == "{corrupt"
    assert identity_marker.is_encrypted_identity_required() is True

    assert cli.cmd_identity_vault(_vault_args("setup", require_encrypted=None)) == 0
    recovered_src = json.loads(capsys.readouterr().out)
    assert recovered_src["ready"] is True and recovered_src["require_encrypted"] is True


def test_vault_multikey_keyring_and_decode_cli(
    vault_source: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    old_key = b"\x11" * 32
    new_key = b"\x22" * 32
    keyring_bytes = identity_github.serialize_keyring(
        "k2", {"k1": old_key, "k2": new_key},
    )
    settings.save_settings(vault_source)
    monkeypatch.setattr(
        identity_vault, "_read_key_output",
        lambda *a, **k: keyring_bytes,
    )

    loaded = identity_marker.load_identity_keys()
    assert loaded == (new_key, old_key)
    assert identity_marker.load_identity_key() == new_key
    assert cli._cache_ready(vault_source) is True

    old_payload = identity_marker.build_identity_payload(worktree_id="wt-old-1234", machine="work-box")
    new_payload = identity_marker.build_identity_payload(worktree_id="wt-new-5678", machine="home-box")
    old_tok = identity_marker.encrypt_identity_payload(old_payload, key=old_key)
    new_tok = identity_marker.encrypt_identity_payload(new_payload, key=new_key)
    assert isinstance(old_tok, str) and isinstance(new_tok, str)

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    cli.add_parsers(sub)

    # Decode raw token encrypted with prior retired key
    parsed_old = parser.parse_args(["identity-vault", "decode", old_tok, "--json"])
    assert cli.cmd_identity_vault(parsed_old) == 0
    assert json.loads(capsys.readouterr().out)["machine"] == "work-box"

    # Decode full HTML source-attribution marker encrypted with active key
    marker = f"<!-- agent-worktrees:source codename=brisk-anvil-5678 enc={new_tok} -->"
    parsed_new = parser.parse_args(["identity-vault", "decode", marker, "--json"])
    assert cli.cmd_identity_vault(parsed_new) == 0
    assert json.loads(capsys.readouterr().out)["machine"] == "home-box"

    # Invalid token fails cleanly with JSON error and exit 1
    parsed_bad = parser.parse_args(["identity-vault", "decode", "not-a-valid-token", "--json"])
    assert cli.cmd_identity_vault(parsed_bad) == 1
    err = json.loads(capsys.readouterr().err)
    assert err["ready"] is False and err["error"] == "decode_failed"

    # Codename-only marker without enc= reports decode_failed with actionable message
    codename_only = "<!-- agent-worktrees:source codename=brisk-anvil-5678 -->"
    parsed_missing = parser.parse_args(["identity-vault", "decode", codename_only, "--json"])
    assert cli.cmd_identity_vault(parsed_missing) == 1
    err_missing = json.loads(capsys.readouterr().err)
    assert err_missing["ready"] is False and err_missing["error"] == "decode_failed"
    assert "enc=" in err_missing["message"]


def test_real_subprocess_vault_keyring_over_128_bytes_uses_single_read(
    vault_source: dict[str, Any],
    tmp_path: Path,
) -> None:
    import sys

    old_key = b"\x33" * 32
    new_key = b"\x44" * 32
    keyring_bytes = identity_github.serialize_keyring("k2", {"k1": old_key, "k2": new_key})
    assert len(keyring_bytes) > 128
    payload_file = tmp_path / "keyring.json"
    payload_file.write_bytes(keyring_bytes)
    count_file = tmp_path / "calls.txt"

    adapter = tmp_path / "vault_adapter.py"
    adapter.write_text(
        f"import pathlib, sys\n"
        f"p = pathlib.Path({str(count_file)!r})\n"
        f"p.write_text((p.read_text() if p.exists() else '') + '1\\n', encoding='utf-8')\n"
        f"sys.stdout.buffer.write(pathlib.Path({str(payload_file)!r}).read_bytes())\n",
        encoding="utf-8",
    )
    real_source = {**vault_source, "argv": [sys.executable, str(adapter)]}
    settings.save_settings(real_source)
    assert identity_marker.load_identity_keys() == (new_key, old_key)
    assert len(count_file.read_text(encoding="utf-8").splitlines()) == 1
    assert cli._cache_ready(real_source) is True


def test_agent_vault_validate_key_accepts_v1_keyring_and_rejects_malformed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = Path(__file__).resolve().parents[3]
    av_src = root / "plugins" / "agent-vault" / "src"
    if not av_src.is_dir():
        pytest.skip("sibling plugins/agent-vault/src not present")
    monkeypatch.syspath_prepend(str(av_src))
    for source in (root / "libs").glob("*/src"):
        monkeypatch.syspath_prepend(str(source))

    from agent_vault import identity_key
    import threading
    from types import SimpleNamespace

    keyring_str = identity_github.serialize_keyring(
        "k2", {"k1": b"\x11" * 32, "k2": b"\x22" * 32},
    ).decode("utf-8")
    assert identity_key.validate_key(keyring_str) == keyring_str

    # Full agent_vault.identity_key.provision() enrollment with an existing JSON keyring
    fake_service: Any = SimpleNamespace(
        _request_ctx=SimpleNamespace(allow_prompt=False),
        _credential_lock=threading.Lock(),
        _check_password_ttl=lambda: None,
        ensure_unlocked=lambda kpdb: True,
        cli=SimpleNamespace(read_identity_key=lambda kpdb, entry, deadline: keyring_str),
        cache={},
        _credential_generations={},
    )
    prov = identity_key.provision(fake_service, "/tmp/shared.kdbx", "Identity/PR-attribution", False, False)
    assert prov["ok"] is True and prov["status"] == "reused" and prov["value"] == keyring_str
    assert fake_service.cache[("/tmp/shared.kdbx", "Identity/PR-attribution", "password")] == keyring_str

    with pytest.raises(identity_key.IdentityKeyError) as exc_info:
        identity_key.validate_key('{"version":1,"active_kid":"missing","keys":{}}')
    assert exc_info.value.code == "malformed_key"


def test_setup_auto_discovers_installed_vault_peer_without_vault_argv(
    vault_source: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import os
    from types import SimpleNamespace
    from agent_worktrees import _peer_launch, peer_launch_adapter, reconcile

    # 1. Legacy installed payload auto-discovery selects OS-appropriate launcher
    payload = tmp_path / "installed-agent-vault"
    bin_dir = payload / "bin"
    bin_dir.mkdir(parents=True)
    expected_bin = bin_dir / ("agent-vault.cmd" if os.name == "nt" else "agent-vault")
    expected_bin.write_text("#!/bin/sh\n", encoding="utf-8")

    legacy_root = tmp_path / "legacy-vault-home"
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "core_installed_payload_dir", lambda name: payload if name == "agent-vault" else None)
    monkeypatch.setattr(
        reconcile, "resolve_runtime_installation",
        lambda name, p: SimpleNamespace(
            actual_mode="legacy", desired_mode="legacy", status="ready", context=None,
            runtime_root=legacy_root,
        ),
    )

    seen_calls: list[tuple[list[str], list[str], dict[str, str] | None]] = []

    def fake_vault_json(
        argv: list[str], args_list: list[str], *, env: dict[str, str] | None = None, **kwargs: Any,
    ) -> dict[str, Any]:
        seen_calls.append((list(argv), list(args_list), env))
        if args_list[:2] == ["identity-key", "context"]:
            return {"version": 1, "env": vault_source["env"]}
        return {"version": 1, "status": "reused", "cached": True}

    monkeypatch.setattr(cli, "_vault_json", fake_vault_json)
    monkeypatch.setattr(
        cli, "_fresh_probe",
        lambda selected: {"version": 1, "ready": True, "cache_only": True, "roundtrip": True},
    )

    assert cli.cmd_identity_vault(_vault_args("setup", vault_argv=None, require_encrypted=True)) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ready"] is True and out["require_encrypted"] is True
    saved = settings.load_settings()
    assert saved is not None and saved["argv"] == [str(expected_bin.resolve())]
    assert seen_calls[0][0] == [str(expected_bin.resolve())]
    assert (seen_calls[0][2] or {}).get("AGENT_VAULT_HOME") == str(legacy_root)

    # 1b. Application-footprint (`install-footprint=new`, no explicit receipt) discovery
    #     preserves the application runtime/state root in AGENT_VAULT_HOME.
    app_root = tmp_path / "app-vault-home"
    settings.settings_path().unlink(missing_ok=True)
    monkeypatch.setattr(
        reconcile, "resolve_runtime_installation",
        lambda name, p: SimpleNamespace(
            actual_mode="application", desired_mode="application", status="ready", context=None,
            runtime_root=app_root,
        ),
    )
    assert cli.cmd_identity_vault(_vault_args("setup", vault_argv=None, require_encrypted=True)) == 0
    capsys.readouterr()
    assert (seen_calls[-2][2] or {}).get("AGENT_VAULT_HOME") == str(app_root)

    # 2. Managed COPILOT_EXTENSIONS_CONTEXT discovery passes the peer's installReceipt
    managed_payload = tmp_path / "managed-agent-vault"
    managed_bin_dir = managed_payload / "bin"
    managed_bin_dir.mkdir(parents=True)
    managed_bin = managed_bin_dir / ("agent-vault.cmd" if os.name == "nt" else "agent-vault")
    managed_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    peer_receipt = str((tmp_path / "peer-install.json").resolve())

    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str((tmp_path / "own-install.json").resolve()))
    monkeypatch.setattr(
        peer_launch_adapter, "validate_context",
        lambda: {"pluginRoot": str(tmp_path / "own"), "installReceipt": str((tmp_path / "own-install.json").resolve())},
    )
    monkeypatch.setattr(
        _peer_launch, "_resolve_peer",
        lambda *a, **k: ({"payloadRoot": str(managed_payload), "installReceipt": peer_receipt}, {}, None),
    )
    discovered = cli._discover_installed_vault()
    assert discovered == ([str(managed_bin.resolve())], peer_receipt, None)

    # 3. Missing installed peer gives actionable error when --vault-argv is omitted
    settings.settings_path().unlink(missing_ok=True)
    monkeypatch.setattr(cli, "_discover_installed_vault", lambda: None)
    assert cli.cmd_identity_vault(_vault_args("setup", vault_argv=None)) == 1
    err = json.loads(capsys.readouterr().err)
    assert "installed agent-vault peer" in err["message"]

    # 4. Corrupt identity-vault.json recovery through the real _candidate() discovery
    #    path (no --vault-argv): failures preserve the corrupt source, and success
    #    preserves fail-closed strict encryption.
    settings.save_policy(require_encrypted=False)
    settings.settings_path().write_text("{corrupt", encoding="utf-8")
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    # 4a. Discovery failure leaves corrupt source untouched
    monkeypatch.setattr(cli, "_discover_installed_vault", lambda: None)
    assert cli.cmd_identity_vault(_vault_args("setup", vault_argv=None)) == 1
    capsys.readouterr()
    assert settings.settings_path().read_text(encoding="utf-8") == "{corrupt"
    assert identity_marker.is_encrypted_identity_required() is True
    # 4b. Probe failure after discovery leaves corrupt source untouched
    monkeypatch.setattr(
        cli, "_discover_installed_vault",
        lambda: ([str(expected_bin.resolve())], None, str(app_root)),
    )
    with monkeypatch.context() as mp:
        mp.setattr(cli, "_fresh_probe", lambda selected: (_ for _ in ()).throw(ValueError("probe failed")))
        assert cli.cmd_identity_vault(_vault_args("setup", vault_argv=None)) == 1
        capsys.readouterr()
    assert settings.settings_path().read_text(encoding="utf-8") == "{corrupt"
    # 4c. Provisioning failure after discovery leaves corrupt source untouched
    with monkeypatch.context() as mp:
        def fail_prov(argv: list[str], args_list: list[str], **kwargs: Any) -> dict[str, Any]:
            if args_list[:2] == ["identity-key", "context"]:
                return {"version": 1, "env": vault_source["env"]}
            raise cli.VaultActionRequired("needs_unlock")
        mp.setattr(cli, "_vault_json", fail_prov)
        assert cli.cmd_identity_vault(_vault_args("setup", vault_argv=None)) == 1
        capsys.readouterr()
    assert settings.settings_path().read_text(encoding="utf-8") == "{corrupt"
    # 4d. Successful recovery via discovery repairs source and preserves strict mode
    assert cli.cmd_identity_vault(_vault_args("setup", vault_argv=None)) == 0
    rec_out = json.loads(capsys.readouterr().out)
    assert rec_out["ready"] is True and rec_out["require_encrypted"] is True
    assert settings.load_settings() is not None
    assert identity_marker.is_encrypted_identity_required() is True

    # 5. Windows rejects .ps1 launcher directly with actionable error
    ps1_path = str((tmp_path / "agent-vault.ps1").resolve())
    with monkeypatch.context() as mp:
        mp.setattr(os, "name", "nt")
        with pytest.raises(ValueError, match="omit --vault-argv"):
            settings.validate_argv([ps1_path])
