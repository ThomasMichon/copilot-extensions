"""Tests for Windows Credential Manager fallback in host_copilot_cli_token."""

from __future__ import annotations

import ctypes
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from agent_containers import _copilot_keyring as keyring
from agent_containers.config import ContainersConfig
from agent_containers.resolver import (
    copilot_cli_account_missing_hint,
    diagnose_host_copilot_cli_login,
    host_copilot_cli_token,
    resolve_copilot_cli_token_or_raise,
)


def test_read_windows_generic_credential_reads_blob_and_frees_pointer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    raw_blob = "gho_native_secret".encode("utf-16-le")
    freed: list[int] = []
    allocated_refs: list[Any] = []

    class _FakeFunc:
        argtypes: Any = None
        restype: Any = None

        def __init__(self, impl: Any) -> None:
            self._impl = impl

        def __call__(self, *args: Any) -> Any:
            return self._impl(*args)

    def _make_dll(blob: bytes | None, *, found: bool) -> Any:
        def _cred_read(target: str, cred_type: int, flags: int, out_ptr: Any) -> int:
            assert cred_type == 1 and flags == 0
            if not found:
                return 0
            cred_ptr_type = out_ptr._obj.__class__
            cred_struct_type = cred_ptr_type._type_
            cred = cred_struct_type()
            cred.TargetName = target
            if blob:
                buf = (ctypes.c_ubyte * len(blob))(*blob)
                cred.CredentialBlobSize = len(blob)
                cred.CredentialBlob = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
                allocated_refs.append(buf)
            else:
                cred.CredentialBlobSize = 0
                cred.CredentialBlob = ctypes.POINTER(ctypes.c_ubyte)()
            allocated_refs.append(cred)
            ptr_val = ctypes.pointer(cred)
            allocated_refs.append(ptr_val)
            ctypes.memmove(
                ctypes.addressof(out_ptr._obj),
                ctypes.addressof(ptr_val),
                ctypes.sizeof(ctypes.c_void_p),
            )
            return 1

        def _cred_free(ptr: Any) -> None:
            freed.append(ctypes.cast(ptr, ctypes.c_void_p).value or 0)

        class _FakeAdvapi32:
            CredReadW = _FakeFunc(_cred_read)
            CredFree = _FakeFunc(_cred_free)

        return lambda name, use_last_error=False: _FakeAdvapi32()

    monkeypatch.setattr(ctypes, "WinDLL", _make_dll(raw_blob, found=True), raising=False)
    assert keyring._read_windows_generic_credential("https://github.com:alice:github.copilot-cli") == raw_blob
    assert len(freed) == 1 and freed[0] != 0

    freed.clear()
    monkeypatch.setattr(ctypes, "WinDLL", _make_dll(None, found=False), raising=False)
    assert keyring._read_windows_generic_credential("https://github.com:missing:github.copilot-cli") is None
    assert freed == []

    freed.clear()
    monkeypatch.setattr(ctypes, "WinDLL", _make_dll(b"", found=True), raising=False)
    assert keyring._read_windows_generic_credential("https://github.com:empty:github.copilot-cli") is None
    assert len(freed) == 1 and freed[0] != 0


def test_decode_credential_blob_handles_utf16le_and_utf8() -> None:
    assert keyring._decode_credential_blob("gho_sample_token".encode("utf-16-le")) == "gho_sample_token"
    assert keyring._decode_credential_blob(b"gho_utf8_token\n") == "gho_utf8_token"
    assert keyring._decode_credential_blob(b"") is None
    assert keyring._decode_credential_blob(b"\x00\x00") is None


def test_windows_copilot_cli_token_checks_primary_then_alternate_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    queried: list[str] = []

    def fake_read(target: str) -> bytes | None:
        queried.append(target)
        if target == "https://github.com:alice.copilot-cli":
            return "gho_from_alt".encode("utf-16-le")
        return None

    monkeypatch.setattr(keyring, "_read_windows_generic_credential", fake_read)
    assert keyring.windows_copilot_cli_token("alice") == "gho_from_alt"
    assert queried == [
        "https://github.com:alice:github.copilot-cli",
        "https://github.com:alice.copilot-cli",
    ]


def test_windows_copilot_cli_token_noop_on_non_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    assert keyring.windows_copilot_cli_token("alice") is None


def test_host_copilot_cli_token_falls_back_to_keyring_when_config_lacks_auth_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = tmp_path / "config.json"
    cfg.write_text('{"loggedInUsers": [{"login": "alice"}]}', encoding="utf-8")
    monkeypatch.delenv("AGENT_CONTAINERS_COPILOT_CLI_CONFIG", raising=False)
    monkeypatch.setattr("agent_containers.resolver.copilot_cli_config_path", lambda: cfg)
    monkeypatch.setattr(keyring, "windows_copilot_cli_token", lambda acct: f"gho_{acct}_keyring")

    assert host_copilot_cli_token("alice") == "gho_alice_keyring"
    assert resolve_copilot_cli_token_or_raise(
        ContainersConfig(copilot_cli_account="alice"), None, "fixture-container",
    ) == "gho_alice_keyring"


def test_host_copilot_cli_token_prefers_config_json_and_respects_explicit_config_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    called = False

    def fail_if_called(_acct: str) -> str:
        nonlocal called
        called = True
        return "gho_unexpected"

    monkeypatch.setattr(keyring, "windows_copilot_cli_token", fail_if_called)

    empty_cfg = tmp_path / "empty.json"
    empty_cfg.write_text("{}", encoding="utf-8")
    assert host_copilot_cli_token("alice", config_path=empty_cfg) is None
    assert called is False

    populated = tmp_path / "populated.json"
    populated.write_text(
        '{"authTokens": {"https://github.com:alice": {"token": "gho_from_file"}}}',
        encoding="utf-8",
    )
    monkeypatch.delenv("AGENT_CONTAINERS_COPILOT_CLI_CONFIG", raising=False)
    monkeypatch.setattr("agent_containers.resolver.copilot_cli_config_path", lambda: populated)
    assert host_copilot_cli_token("alice") == "gho_from_file"
    assert resolve_copilot_cli_token_or_raise(
        ContainersConfig(copilot_cli_account="alice"), None, "fixture-container",
    ) == "gho_from_file"
    assert called is False


@pytest.mark.parametrize(("platform", "pinned", "reason", "allow_relogin"), [
    ("win32", False, "Windows Credential Manager had no readable entry", True),
    ("linux", False, "OS credential store fallback is not supported on this platform", False),
    ("win32", True, "the explicit config path disables OS credential store fallback", False),
])
def test_signed_in_without_readable_token_reports_storage_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str, pinned: bool, reason: str,
    allow_relogin: bool,
) -> None:
    account = "fixture-account"
    cfg = tmp_path / "config.json"
    cfg.write_text("// Copilot config\n" + json.dumps({
        "loggedInUsers": [{"host": "https://github.com/", "login": account.upper()}],
        "authTokens": {"https://github.com:other-account": {"token": "synthetic-other-token"}},
    }), encoding="utf-8")
    monkeypatch.delenv("AGENT_CONTAINERS_COPILOT_CLI_CONFIG", raising=False)
    if pinned:
        monkeypatch.setenv("AGENT_CONTAINERS_COPILOT_CLI_CONFIG", str(cfg))
    else:
        monkeypatch.setattr("agent_containers.resolver.copilot_cli_config_path", lambda: cfg)
    monkeypatch.setattr(sys, "platform", platform)
    reads: list[str] = []
    monkeypatch.setattr(keyring, "_read_windows_generic_credential", reads.append)

    with pytest.raises(RuntimeError, match=r"is listed as signed in \(loggedInUsers\)") as exc:
        resolve_copilot_cli_token_or_raise(
            ContainersConfig(copilot_cli_account=account), None, "fixture-container",
        )
    message = str(exc.value)
    assert f"'{account}' is listed" in message
    assert "No token was present in authTokens" in message
    assert reason in message
    if allow_relogin:
        assert f"run `copilot login` as {account} on this host to refresh" in message
        assert "will not resolve this credential-storage compatibility gap" not in message
    else:
        assert "Repeating `copilot login` on this host will not resolve" in message
    assert f"`agent-containers copilot-login fixture-container --account {account}`" in message
    assert "from an interactive terminal" in message
    assert "synthetic-other-token" not in message
    assert len(reads) == (2 if platform == "win32" and not pinned else 0)


def test_diagnosis_respects_config_path_argument(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tmp_path / "config.json"
    cfg.write_text('{"loggedInUsers": [{"host": "https://github.com", "login": "fixture-account"}]}',
                   encoding="utf-8")
    monkeypatch.delenv("AGENT_CONTAINERS_COPILOT_CLI_CONFIG", raising=False)
    diagnosis = diagnose_host_copilot_cli_login("fixture-account", str(cfg))
    assert diagnosis.state == "logged_in_storage_unavailable"
    assert "explicit config path" in diagnosis.storage_reason


@pytest.mark.parametrize(("body", "message"), [
    (None, "no matching Copilot CLI login was found"),
    ("", "no matching Copilot CLI login was found"),
    ('{"loggedInUsers": [], "authTokens": {}}', "no matching Copilot CLI login was found"),
    ('{"loggedInUsers": [null, {"host": "https://other.example", "login": "fixture-account"},'
     ' {"host": "https://github.com", "login": "other-account"}]}',
     "no matching Copilot CLI login was found"),
    ('{"loggedInUsers": {}}', "config is malformed"),
    ('{"loggedInUsers": [{"host": "https://github.com", "login": "fixture-account"}], "authTokens": []}',
     "config is malformed"),
    ('{"token": "synthetic-unparseable-token"', "config is malformed"),
    ("[]", "config is malformed"),
])
def test_missing_token_diagnoses_host_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str | None, message: str,
) -> None:
    cfg = tmp_path / "config.json"
    if body is not None:
        cfg.write_text(body, encoding="utf-8")
    monkeypatch.setenv("AGENT_CONTAINERS_COPILOT_CLI_CONFIG", str(cfg))
    account = "fixture-account"
    name = "fixture-container"

    with pytest.raises(RuntimeError, match=message) as exc:
        resolve_copilot_cli_token_or_raise(ContainersConfig(copilot_cli_account=account), None, name)
    if message.startswith("no matching"):
        hint = copilot_cli_account_missing_hint(account, name)
        assert str(exc.value) == hint
        assert f"run `copilot login` as {account} on this host" in hint
        assert f"`agent-containers copilot-login {name} --account {account}` from an interactive terminal" in hint
    else:
        assert "no matching Copilot CLI login" not in str(exc.value)
        assert "synthetic-unparseable-token" not in str(exc.value)


def test_unreadable_config_does_not_report_absent_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_CONTAINERS_COPILOT_CLI_CONFIG", str(tmp_path))
    with pytest.raises(RuntimeError, match="host Copilot CLI config could not be read") as exc:
        resolve_copilot_cli_token_or_raise(
            ContainersConfig(copilot_cli_account="fixture-account"), None, "fixture-container",
        )
    assert "no matching Copilot CLI login" not in str(exc.value)
