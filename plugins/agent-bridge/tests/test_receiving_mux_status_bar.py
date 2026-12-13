"""Unit tests for unmanaged remote-mux source-attribution status bars."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest

from agent_bridge import receiving_mux


def test_source_status_bar_formats_and_applies_best_effort_options(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert (
        receiving_mux._format_source_status_label({"scope_id": "codespaces:cs-1:org/repo"})
        == "[codespaces:cs-1:org/repo]"
    )
    assert (
        receiving_mux._format_source_status_label({
            "scope_id": "containers:box#1\nline2",
            "driven_by": "cli-mode #(cmd)",
        })
        == "[containers:box##1 line2] (cli-mode ##(cmd))"
    )

    attempt = tmp_path / "attempt"
    attempt.mkdir()
    sock = attempt / "tmux.sock"
    sock.write_text("", encoding="utf-8")
    (attempt / "receipt.json").write_text(
        json.dumps({"native": {"incarnation": "$7:999", "pane": "%1"}}),
        encoding="utf-8",
    )
    req: dict[str, Any] = {
        "attempt": "att-1",
        "cwd": str(tmp_path),
        "scope_id": "codespaces:cs-1",
        "driven_by": "cli-mode",
    }
    seen: list[list[str]] = []

    def _record_run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        seen.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")

    def _fake_lstat(_self: Path) -> Any:
        return type("_S", (), {"st_mode": stat.S_IFSOCK | 0o600})()

    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/tmux" if name == "tmux" else None)
    monkeypatch.setattr(Path, "lstat", _fake_lstat)
    monkeypatch.setattr(subprocess, "run", _record_run)

    receiving_mux._apply_source_status_bar(attempt, req)
    assert len(seen) == 1
    batched = seen[0]
    assert batched[:7] == ["/usr/bin/tmux", "-S", str(sock), "set-option", "-t", "$7", "status"]
    assert ";" in batched
    assert "@aw_ctx" in batched
    assert "[codespaces:cs-1] (cli-mode)" in batched
    assert batched.count("set-option") == 6

    def _boom(*_a: Any, **_kw: Any) -> subprocess.CompletedProcess[str]:
        raise OSError("tmux crashed")

    monkeypatch.setattr(subprocess, "run", _boom)
    receiving_mux._apply_source_status_bar(attempt, req)
