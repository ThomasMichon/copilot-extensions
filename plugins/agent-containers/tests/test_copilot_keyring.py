"""Tests for Windows Credential Manager fallback in host_copilot_cli_token."""

from __future__ import annotations

import ctypes
import sys
from pathlib import Path
from typing import Any

import pytest

from agent_containers import _copilot_keyring as keyring
from agent_containers.resolver import host_copilot_cli_token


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
    assert called is False
