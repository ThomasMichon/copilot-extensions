"""Regression tests for EMU underscore and legacy GitHub logins in authorize and auth parsing."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

import keyring
import pytest

from agent_codespaces import auth_preflight, authorize, oauth_device, picker_auth


@pytest.mark.parametrize("login", [
    "example_corp",
    "first-last_corp",
    "Example_Corp",
    "a" * 28 + "_" + "b" * 10,  # 39-character EMU login boundary
    "A-",  # legacy GitHub login ending in hyphen
])
@pytest.mark.parametrize("explicit_account", [True, False])
def test_authorize_accepts_emu_underscore_and_legacy_logins(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    login: str,
    explicit_account: bool,
) -> None:
    monkeypatch.setattr(picker_auth, "auth_root", lambda: tmp_path / "auth")
    keyring_store: dict[tuple[str, str], str] = {}

    def set_password(service: str, user: str, value: str) -> None:
        keyring_store[(service, user)] = value

    def get_password(service: str, user: str) -> str | None:
        return keyring_store.get((service, user))

    monkeypatch.setattr(keyring, "set_password", set_password)
    monkeypatch.setattr(keyring, "get_password", get_password)
    monkeypatch.setattr(oauth_device, "acquire", lambda _progress: "synthetic-emu-credential")
    monkeypatch.setattr(
        oauth_device,
        "_request",
        lambda *args, **kwargs: ({"login": login}, {"X-OAuth-Scopes": "codespace"}),
    )

    requested = login if explicit_account else ""
    assert authorize.authorize(requested, lambda _: None) == login
    assert picker_auth.authorized_configs() == {login: tmp_path / "auth" / login.casefold()}
    assert picker_auth.credential_token(login) == "synthetic-emu-credential"


@pytest.mark.parametrize("bad_login", [
    "_leading",
    "-leading",
    "trailing_",
    "example_-",
    "../escape",
    "a/b",
    "a\\b",
    "a.b",
    "user name",
    "a" * 29 + "_" + "b" * 10,  # 40 chars (> 39 limit)
    "ghp_" + "a" * 36,  # 40-char classic token shape
])
def test_authorize_rejects_malformed_input_and_verified_logins(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_login: str,
) -> None:
    monkeypatch.setattr(picker_auth, "auth_root", lambda: tmp_path / "auth")
    acquire = Mock(return_value="synthetic-credential")
    monkeypatch.setattr(oauth_device, "acquire", acquire)

    with pytest.raises(ValueError, match="Invalid GitHub account"):
        authorize.authorize(bad_login, lambda _: None)
    acquire.assert_not_called()

    monkeypatch.setattr(
        oauth_device,
        "_request",
        lambda *args, **kwargs: ({"login": bad_login}, {"X-OAuth-Scopes": "codespace"}),
    )
    with pytest.raises(RuntimeError, match="invalid login"):
        authorize.authorize("", lambda _: None)
    assert picker_auth.authorized_configs() == {}


def test_picker_classify_preserves_full_emu_and_legacy_active_logins() -> None:
    emu_text = (
        "github.com\n"
        "  Logged in to github.com account example (keyring)\n"
        "  - Active account: false\n"
        "  - Token scopes: 'repo'\n"
        "  Logged in to github.com account example_corp (keyring)\n"
        "  - Active account: true\n"
        "  - Token scopes: 'codespace', 'repo'\n"
    )
    assert picker_auth.classify(0, emu_text, "") == {
        "status": "ready", "account": "example_corp", "message": "",
    }

    emu_scope_blocked = (
        "github.com\n"
        "  Logged in to github.com account example (keyring)\n"
        "  - Active account: false\n"
        "  - Token scopes: 'codespace'\n"
        "  Logged in to github.com account example_corp (keyring)\n"
        "  - Active account: true\n"
        "  - Token scopes: 'repo'\n"
    )
    blocked = picker_auth.classify(0, emu_scope_blocked, "")
    assert blocked["status"] == "scope_blocked"
    assert blocked["account"] == "example_corp"

    legacy_text = (
        "github.com\n"
        "  Logged in to github.com account A (keyring)\n"
        "  - Active account: false\n"
        "  - Token scopes: 'repo'\n"
        "  Logged in to github.com account A- (keyring)\n"
        "  - Active account: true\n"
        "  - Token scopes: 'codespace'\n"
    )
    assert picker_auth.classify(0, legacy_text, "") == {
        "status": "ready", "account": "A-", "message": "",
    }
    assert auth_preflight.parse_gh_account_scopes(legacy_text) == {
        "A": {"repo"}, "A-": {"codespace"},
    }

    failure_text = (
        "Failed to log in to github.com account example_corp (keyring)\n"
        "Timeout trying to log in to github.com account A- (keyring)\n"
    )
    assert auth_preflight.gh_account_failures(failure_text) == {
        "example_corp": "failed",
        "a-": "timeout",
    }
