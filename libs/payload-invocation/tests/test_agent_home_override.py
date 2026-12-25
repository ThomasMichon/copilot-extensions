"""Tests that generated shims honor AGENT_HOME for runtime root resolution."""
from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]


def test_shim_templates_honor_agent_home() -> None:
    ps_template = (REPO / "libs" / "payload-invocation" / "templates" / "powershell-shim.tmpl").read_text(encoding="utf-8")
    posix_template = (REPO / "libs" / "payload-invocation" / "templates" / "posix-shim.tmpl").read_text(encoding="utf-8")
    assert "$env:AGENT_HOME" in ps_template
    assert "IsPathRooted" not in ps_template
    assert "^(?:[A-Za-z]:[\\\\/]|[\\\\/]{2}[^\\\\/]+[\\\\/][^\\\\/]+(?:[\\\\/]|$))" in ps_template
    assert 'case "${AGENT_HOME:-}" in' in posix_template
    assert '/*) _runtime_root="$AGENT_HOME/@@RUNTIME_ROOT@@" ;;' in posix_template
