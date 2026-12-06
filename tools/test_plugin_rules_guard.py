"""Malformed plugin manifests remain actionable without hiding other rule failures."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest


@pytest.mark.parametrize("failure", ["json", "utf8", "unreadable"])
def test_invalid_manifest_does_not_hide_other_plugin_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    failure: str,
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
    manifest = malformed / "plugin.json"
    manifest.write_bytes(b"\xff" if failure == "utf8" else b"{")
    if failure == "unreadable":
        read_text = Path.read_text

        def guarded_read(
            path: Path, encoding: str | None = None, errors: str | None = None,
        ) -> str:
            if path == manifest:
                raise PermissionError("fixture manifest is unreadable")
            return read_text(path, encoding=encoding, errors=errors)

        monkeypatch.setattr(Path, "read_text", guarded_read)
    (valid / "plugin.json").write_text("{}", encoding="utf-8")
    (valid / "rules" / "broken.mdc").write_text("No frontmatter", encoding="utf-8")
    monkeypatch.setattr(guard, "REPO", tmp_path)
    monkeypatch.setattr(guard, "plugin_roots", lambda: [malformed, valid])

    assert guard.main() == 1
    output = capsys.readouterr()
    category = "invalid JSON" if failure == "json" else "unreadable manifest"
    assert f"ERROR plugins/malformed/plugin.json: {category}:" in output.out
    assert "ERROR plugins/valid/rules/broken.mdc: missing '---' frontmatter block" in output.out
    assert "2 error(s) across 1 rule(s)" in output.out
    assert not output.err
