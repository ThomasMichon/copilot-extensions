"""Focused tests for usage_capture session enumeration ceiling."""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_logger import usage_capture


def _make_session(source: Path, session_id: str) -> Path:
    session_dir = source / "session-state" / session_id
    session_dir.mkdir(parents=True, exist_ok=True)
    (session_dir / "events.jsonl").write_text("", encoding="utf-8")
    return session_dir


def test_usage_capture_ceiling_exceeds_10k_and_still_enforces_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert usage_capture.MAX_SESSIONS == 100_000
    for idx in range(3):
        _make_session(tmp_path, f"s{idx}")
    monkeypatch.setattr(usage_capture, "MAX_SESSIONS", 2)
    result = usage_capture.capture_usage(tmp_path, None)
    assert not result.complete
    assert result.failures == ("session enumeration: session enumeration limit exceeded",)
