"""Strictly typed tests for settings surface serialization safety."""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_machines.surfaces import settings
from agent_machines.surfaces._common import SurfaceStateError


def test_settings_apply_rejects_non_finite_number_without_replacing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A valid JSON number like 1e400 (which Python parses as inf) must fail with
    SurfaceStateError rather than writing Infinity into settings.json."""
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    home = tmp_path / ".copilot"
    home.mkdir(parents=True, exist_ok=True)
    original = '// user settings banner\n{\n  "big": 1e400,\n  "model": "old"\n}\n'
    settings_path = home / "settings.json"
    settings_path.write_text(original, encoding="utf-8")

    with pytest.raises(SurfaceStateError):
        settings.apply([("enforce", {"model": "opus"})], home=home, dry_run=False)

    assert settings_path.read_text(encoding="utf-8") == original
