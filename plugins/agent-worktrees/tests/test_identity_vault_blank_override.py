"""Retired ``AGENT_WORKTREES_IDENTITY_VAULT_*`` env vars do not override file config."""

from __future__ import annotations

import json
import sys
from typing import Any

import pytest

from agent_worktrees import (
    identity_github,
    identity_marker,
    identity_vault,
    identity_vault_cli,
    identity_vault_settings,
)


@pytest.mark.parametrize("encoded", ["", " \t\n", "invalid", "valid"])
@pytest.mark.parametrize("entry_val", [None, "", "Legacy/Stale-Entry"])
def test_retired_vault_env_overrides_are_ignored_in_favor_of_file_config(
    monkeypatch: pytest.MonkeyPatch, encoded: str, entry_val: str | None,
) -> None:
    stored_argv = [sys.executable, "persisted-adapter"]
    stored: dict[str, Any] = {
        "version": 1,
        "argv": stored_argv,
        "entry": "fixture/stored",
        "env": {
            "COPILOT_EXTENSIONS_CONTEXT": "",
            "AGENT_VAULT_CACHE": "1",
            "AGENT_VAULT_CACHE_DIR": "/tmp/fixture-cache",
            "AGENT_VAULT_PINNED_CONTEXT": json.dumps({
                "version": 1, "kpdb": "/tmp/owner.kdbx",
                "group": "", "vault_name": "", "port": 19999,
            }),
        },
    }
    legacy = [sys.executable, "legacy-adapter"]
    monkeypatch.setenv(
        identity_vault.ARGV_ENV,
        json.dumps(legacy) if encoded == "valid" else encoded,
    )
    if entry_val is None:
        monkeypatch.delenv(identity_vault.ENTRY_ENV, raising=False)
    else:
        monkeypatch.setenv(identity_vault.ENTRY_ENV, entry_val)
    monkeypatch.delenv(identity_marker.KEY_ENV_VAR, raising=False)
    monkeypatch.setattr(identity_vault_settings, "load_settings", lambda: stored)
    calls: list[tuple[list[str], dict[str, str]]] = []

    def read(argv: list[str], *, env: dict[str, str], **_kwargs: Any) -> bytes:
        calls.append((argv, env))
        return b"fixture-output"

    monkeypatch.setattr(identity_vault, "_read_key_output", read)
    monkeypatch.setattr(identity_github, "parse_keyring_bytes", lambda _output: ("fixture", {}))
    monkeypatch.setattr(identity_github, "ordered_keys", lambda *_args: ())
    identity_vault.load_cached_vault_keys()
    assert len(calls) == 1
    assert calls[0][0] == [
        *stored_argv, "get", "fixture/stored", "password", "--cache-only",
    ]
    assert not any(
        k.upper().startswith("AGENT_WORKTREES_IDENTITY_VAULT_") for k in calls[0][1]
    )
    assert identity_vault_cli._overrides(stored) == []


@pytest.mark.parametrize("encoded", ["", " \t\n", "invalid", '["/abs/legacy-vault"]'])
def test_retired_vault_env_does_not_activate_vault_when_file_config_absent(
    monkeypatch: pytest.MonkeyPatch, encoded: str,
) -> None:
    monkeypatch.setenv(identity_vault.ARGV_ENV, encoded)
    monkeypatch.setenv(identity_vault.ENTRY_ENV, "Legacy/Entry")
    monkeypatch.delenv(identity_marker.KEY_ENV_VAR, raising=False)
    monkeypatch.setattr(identity_vault_settings, "configured", lambda: False)
    monkeypatch.setattr(identity_github, "configured", lambda: False)
    monkeypatch.setattr(
        identity_vault, "load_cached_vault_keys_result",
        lambda *a, **k: pytest.fail("Vault was selected from retired env override"),
    )
    seen: list[bool] = []

    def legacy_path() -> None:
        seen.append(True)

    monkeypatch.setattr(identity_marker, "identity_key_path", legacy_path)
    assert identity_marker.load_identity_keys() == ()
    assert seen == [True]
