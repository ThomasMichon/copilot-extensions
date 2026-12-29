"""The owner exports exactly one verified direct block, without evaluating SSH."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path

import pytest

from agent_ssh.__main__ import main
from test_fragment_registry import _managed_fragment, _sources

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX profile ownership")


def test_generated_profile_exports_selected_exact_bytes_and_refuses_stale_fragment(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "config.d"
    registry, module, registry_data, module_data = _sources(
        tmp_path, "direct", aliases=("fixture-a", "fixture-b"),
    )
    fragment = _managed_fragment(root, registry, module, registry_data, module_data)
    fragment.chmod(0o644)
    args = ["export-generated-profile", "fixture-a", "--config-d", str(root), "--json"]
    assert main(args) == 0
    payload = json.loads(capsys.readouterr().out)
    raw = fragment.read_bytes()
    expected = raw[raw.index(b"Host fixture-a\n"):raw.index(b"Host fixture-b\n")]
    assert base64.b64decode(payload["profile"]) == expected
    assert payload["source_revision"] == hashlib.sha256(raw).hexdigest()
    assert payload["peer"] == {"hostname": "fixture-a.example.com", "port": "22", "user": "example"}

    fragment.write_bytes(raw.replace(b"fixture-a.example.com", b"substituted.example.com"))
    assert main(args) == 1
    refusal = capsys.readouterr()
    assert not refusal.out and "example.com" not in refusal.err


def test_pre_metadata_profile_cannot_supply_generated_proof(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "config.d"
    root.mkdir()
    profile = root / "50-agent-ssh-direct.conf"
    profile.write_text(
        "# agent-ssh :: transport=direct\nHost example\n  User fixture\n"
        "  StrictHostKeyChecking yes\n", encoding="utf-8",
    )
    assert main(["export-generated-profile", "example", "--config-d", str(root), "--json"]) == 1
    assert not capsys.readouterr().out
