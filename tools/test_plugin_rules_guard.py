"""Malformed plugin manifests remain actionable without hiding other rule failures."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest


def test_invalid_manifest_does_not_hide_other_plugin_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    spec = importlib.util.spec_from_file_location(
        "plugin_rules_guard", Path(__file__).with_name("check-plugin-rules.py"),
    )
    assert spec is not None and spec.loader is not None
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    malformed = tmp_path / "plugins" / "malformed"
    valid = tmp_path / "plugins" / "valid"
    malformed.mkdir(parents=True)
    (valid / "rules").mkdir(parents=True)
    (malformed / "plugin.json").write_text("{", encoding="utf-8")
    (valid / "plugin.json").write_text("{}", encoding="utf-8")
    (valid / "rules" / "broken.mdc").write_text("No frontmatter", encoding="utf-8")
    monkeypatch.setattr(guard, "REPO", tmp_path)
    monkeypatch.setattr(guard, "plugin_roots", lambda: [malformed, valid])

    assert guard.main() == 1
    output = capsys.readouterr()
    assert "ERROR plugins/malformed/plugin.json: invalid JSON:" in output.out
    assert "ERROR plugins/valid/rules/broken.mdc: missing '---' frontmatter block" in output.out
    assert "2 error(s) across 1 rule(s)" in output.out
    assert not output.err
