"""Strictly typed CLI tests for refusing --force eviction of protected/ambiguous holders."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import ssh_manager.locks as locks_mod

from agent_codespaces.__main__ import _BUSY_EXIT, main


@pytest.mark.parametrize(
    "payload",
    [
        {"pid": 424242, "op": "session-host", "target": "cs-protected", "started_at": 100.0},
        {"pid": "424242", "op": "session-host", "target": "cs-protected", "started_at": 100.0, "protected": True},
        {"pid": 424242, "target": "cs-protected", "started_at": 100.0},
    ],
)
def test_ssh_force_refuses_protected_or_ambiguous_lock_holder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    payload: dict[str, Any],
) -> None:
    locks = tmp_path / "locks"
    locks.mkdir(parents=True)
    monkeypatch.setattr(locks_mod, "locks_dir", lambda: locks)
    monkeypatch.setattr(
        "agent_codespaces.__main__.load_merged_config",
        lambda: SimpleNamespace(
            credentials=SimpleNamespace(relay_port=9857),
            repos={},
        ),
    )
    monkeypatch.setattr(locks_mod, "pid_alive", lambda pid: pid == 424242)
    terminated: list[int] = []
    monkeypatch.setattr(locks_mod, "_terminate", lambda pid, **_kw: terminated.append(pid))

    lock_path = locks / "cs-protected.lock"
    raw = json.dumps(payload)
    lock_path.write_text(raw, encoding="utf-8")

    rc = main(["ssh", "cs-protected", "--force", "--no-relay"])
    assert rc == _BUSY_EXIT
    assert terminated == []
    assert lock_path.read_text(encoding="utf-8") == raw
    err = capsys.readouterr().err
    assert "Refusing to evict" in err
    assert "re-run with --force" not in err
