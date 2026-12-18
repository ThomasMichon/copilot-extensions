"""Verify exact-path injection without resolving any real credentials."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from agent_vault import authenticated_curl, cli
from agent_vault.http_bindings import BindingError, read_bindings, select_binding

ORIGIN = "https://api.example.test:8443"


def _record(path: str, **fields: Any) -> dict[str, Any]:
    return {
        "url_prefix": ORIGIN + path, "entry": "API/fixture",
        "scheme": "headers", "headers": {"X-API-Key": "username", "X-API-Secret": "password"},
        "allow_injection": True, **fields,
    }


def _write(path: Path, *records: dict[str, Any]) -> Path:
    path.write_text(json.dumps({"version": 1, "bindings": records}), encoding="utf-8")
    return path


@pytest.mark.parametrize("suffix", ["/", "/child", "-other"])
def test_exact_path_rejects_nearby_requests_before_credential_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str,
) -> None:
    path = _write(tmp_path / "policy.json", _record("/api/action", exact_path=True))
    monkeypatch.setattr(authenticated_curl, "binding_file", lambda: path)
    monkeypatch.setattr(
        authenticated_curl, "read_credential", lambda *_args: pytest.fail("read credentials"),
    )
    assert cli.main(["curl", "--", ORIGIN + "/api/action" + suffix]) == 2
    binding = select_binding(ORIGIN + "/api/action?mode=read", read_bindings(path))
    assert binding.exact_path and len(binding.headers) == 2


def test_exact_record_does_not_override_an_overlapping_prefix(tmp_path: Path) -> None:
    path = _write(
        tmp_path / "policy.json", _record("/api/action", exact_path=True), _record("/api"),
    )
    bindings = read_bindings(path)
    with pytest.raises(BindingError, match="ambiguous binding"):
        select_binding(ORIGIN + "/api/action", bindings)
    assert not select_binding(ORIGIN + "/api/action/sub", bindings).exact_path


def test_non_boolean_exact_path_is_refused_even_on_disabled_record(tmp_path: Path) -> None:
    path = _write(
        tmp_path / "policy.json", _record("/api/action", exact_path="true", allow_injection=False),
    )
    with pytest.raises(BindingError):
        read_bindings(path)
