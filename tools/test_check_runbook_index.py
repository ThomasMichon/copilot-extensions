"""Unit tests for tools/check_runbook_index.py."""
from __future__ import annotations

import importlib.util
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parent / "check_runbook_index.py"
_SPEC = importlib.util.spec_from_file_location("check_runbook_index", _SCRIPT)
assert _SPEC and _SPEC.loader
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)


def test_real_repo_runbook_index_is_in_sync() -> None:
    assert _MOD.check_repo() == []
    rows = _MOD.collect_runbooks()
    assert len(rows) >= 42


def test_detects_missing_and_stale_index(tmp_path: Path) -> None:
    rb = tmp_path / "plugins" / "demo" / "runbooks" / "demo-setup" / "RUNBOOK.md"
    rb.parent.mkdir(parents=True)
    rb.write_text("---\nname: demo-setup\ndescription: 'Set up demo cleanly.'\n---\n# Demo\n", encoding="utf-8")

    # Missing index fails
    assert _MOD.check_repo(tmp_path)

    # Freshly rendered index passes
    idx = tmp_path / "plugins" / "copilot-extensions-harness" / "references" / "runbook-index.md"
    idx.parent.mkdir(parents=True)
    idx.write_text(_MOD.render_index(_MOD.collect_runbooks(tmp_path)), encoding="utf-8")
    assert _MOD.check_repo(tmp_path) == []

    # Stale index fails
    idx.write_text("# stale\n", encoding="utf-8")
    assert _MOD.check_repo(tmp_path)
