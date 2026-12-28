"""Blank legacy argv must not claim identity key source authority."""

from __future__ import annotations

import json
import sys
from typing import Any

import pytest

from agent_worktrees import identity_github, identity_marker, identity_vault
from agent_worktrees import identity_vault_cli, identity_vault_settings


@pytest.mark.parametrize("encoded", ["", " \t\n", "valid"])
def test_reader_and_cli_agree_on_legacy_argv_presence(
    monkeypatch: pytest.MonkeyPatch, encoded: str,
) -> None:
    stored = {"argv": [sys.executable, "persisted-adapter"], "entry": "fixture/stored"}
    legacy = [sys.executable, "legacy-adapter"]
    valid = encoded == "valid"
    monkeypatch.setenv(identity_vault.ARGV_ENV, json.dumps(legacy) if valid else encoded)
    monkeypatch.delenv(identity_vault.ENTRY_ENV, raising=False)
    monkeypatch.delenv(identity_marker.KEY_ENV_VAR, raising=False)
    monkeypatch.setattr(identity_vault_settings, "load_settings", lambda: stored)
    monkeypatch.setattr(identity_vault_settings, "source_environment", lambda _settings: {})
    calls: list[list[str]] = []

    def read(argv: list[str], **_kwargs: Any) -> bytes:
        calls.append(argv)
        return b"fixture-output"

    monkeypatch.setattr(identity_vault, "_read_key_output", read)
    monkeypatch.setattr(identity_github, "parse_keyring_bytes", lambda _output: ("fixture", {}))
    monkeypatch.setattr(identity_github, "ordered_keys", lambda *_args: ())
    identity_vault.load_cached_vault_keys()
    assert calls == [[
        *(legacy if valid else stored["argv"]),
        "get", identity_vault.DEFAULT_ENTRY if valid else "fixture/stored", "password", "--cache-only",
    ]]
    assert identity_vault_cli._overrides({"argv": legacy}) == (
        ["legacy-vault-environment-override"] if valid else []
    )


@pytest.mark.parametrize("encoded", ["", " \t\n"])
def test_blank_override_does_not_hide_the_unconfigured_legacy_key_path(
    monkeypatch: pytest.MonkeyPatch, encoded: str,
) -> None:
    monkeypatch.setenv(identity_vault.ARGV_ENV, encoded)
    monkeypatch.delenv(identity_marker.KEY_ENV_VAR, raising=False)
    monkeypatch.setattr(identity_vault_settings, "configured", lambda: False)
    monkeypatch.setattr(identity_github, "configured", lambda: False)
    monkeypatch.setattr(identity_vault, "load_cached_vault_keys", lambda: pytest.fail("Vault was selected"))
    seen: list[bool] = []

    def legacy_path() -> None:
        seen.append(True)

    monkeypatch.setattr(identity_marker, "identity_key_path", legacy_path)
    assert identity_marker.load_identity_keys() == ()
    assert seen == [True]
