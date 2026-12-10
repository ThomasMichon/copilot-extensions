"""Tests for the session ramp-up front end.

Covers the one primitive ramp-up adds over the segmenter engine it reuses:
worktree -> session discovery. Collation itself is exercised by the segmenter
tests and functional checks.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import agent_logger.segmenter.ramp_up as ramp_up
import pytest


def _make_session(
    state_root: Path,
    session_id: str,
    cwd: str,
    *,
    updated_at: str,
    quip: bool = False,
    events: bool = True,
    name: str = "Test Session",
) -> Path:
    """Create a minimal session-state dir with workspace.yaml (+ events.jsonl)."""
    d = state_root / session_id
    d.mkdir(parents=True)
    ws = [
        f"id: {session_id}",
        f"cwd: {cwd}",
        f"git_root: {cwd}",
        "branch: worktree/test",
        f"name: {name}",
        "created_at: 2026-01-01T00:00:00.000Z",
        f"updated_at: {updated_at}",
    ]
    (d / "workspace.yaml").write_text("\n".join(ws) + "\n", encoding="utf-8")
    if events:
        start = {
            "type": "session.start",
            "timestamp": "2026-01-01T00:00:00.000Z",
            "data": {"sessionId": session_id, "context": {"cwd": cwd}},
        }
        (d / "events.jsonl").write_text(
            json.dumps(start) + "\n", encoding="utf-8"
        )
    return d


def _point_home(monkeypatch, home: Path) -> Path:
    """Point find_copilot_dir at *home*/.copilot and return the state root."""
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    state_root = home / ".copilot" / "session-state"
    state_root.mkdir(parents=True)
    return state_root


def test_main_callable() -> None:
    assert callable(ramp_up.main)


def test_discovers_matching_worktree(monkeypatch, tmp_path: Path) -> None:
    state_root = _point_home(monkeypatch, tmp_path / "home")
    worktree = str(tmp_path / "wt")
    _make_session(state_root, "aaaa", worktree, updated_at="2026-01-02T00:00:00.000Z")

    found = ramp_up.discover_sessions(worktree)
    assert [s["id"] for s in found] == ["aaaa"]
    assert found[0]["name"] == "Test Session"


def test_ignores_other_worktrees(monkeypatch, tmp_path: Path) -> None:
    state_root = _point_home(monkeypatch, tmp_path / "home")
    _make_session(
        state_root, "aaaa", str(tmp_path / "other"), updated_at="2026-01-02T00:00:00.000Z"
    )

    found = ramp_up.discover_sessions(str(tmp_path / "wt"))
    assert found == []


def test_excludes_quip_sessions(monkeypatch, tmp_path: Path) -> None:
    state_root = _point_home(monkeypatch, tmp_path / "home")
    quip_cwd = str(tmp_path / "temp" / "quip-abc")
    _make_session(state_root, "qqqq", quip_cwd, updated_at="2026-01-02T00:00:00.000Z")

    found = ramp_up.discover_sessions(quip_cwd)
    assert found == []


def test_requires_events_jsonl(monkeypatch, tmp_path: Path) -> None:
    state_root = _point_home(monkeypatch, tmp_path / "home")
    worktree = str(tmp_path / "wt")
    _make_session(
        state_root, "noev", worktree, updated_at="2026-01-02T00:00:00.000Z", events=False
    )

    found = ramp_up.discover_sessions(worktree)
    assert found == []


def test_sorts_most_recent_first(monkeypatch, tmp_path: Path) -> None:
    state_root = _point_home(monkeypatch, tmp_path / "home")
    worktree = str(tmp_path / "wt")
    _make_session(state_root, "older", worktree, updated_at="2026-01-01T10:00:00.000Z")
    _make_session(state_root, "newer", worktree, updated_at="2026-01-05T10:00:00.000Z")

    found = ramp_up.discover_sessions(worktree)
    assert [s["id"] for s in found] == ["newer", "older"]


def test_matching_is_case_insensitive(monkeypatch, tmp_path: Path) -> None:
    import os

    if os.path.normcase("A") != "a":
        # normcase is identity on this platform (POSIX); case-folding N/A.
        return
    state_root = _point_home(monkeypatch, tmp_path / "home")
    worktree = str(tmp_path / "WT")
    _make_session(state_root, "aaaa", worktree, updated_at="2026-01-02T00:00:00.000Z")

    # Query with a differently-cased path resolves to the same session.
    found = ramp_up.discover_sessions(str(tmp_path / "wt"))
    assert [s["id"] for s in found] == ["aaaa"]


def test_default_output_dir_matches_read_digest_temp_fallback(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("TEMP", str(tmp_path))
    out = ramp_up._default_output_dir("abcd")
    assert out == tmp_path / "session-digest" / "abcd"


def test_worktree_suffix() -> None:
    assert ramp_up._worktree_suffix("C:/x/anomalous-potato-win-20260724-120542-fbc5") == "fbc5"
    assert ramp_up._worktree_suffix("/home/u/emancipation-cube-win-20260101-000000-ABCD") == "abcd"
    assert ramp_up._worktree_suffix("") == ""


def test_discover_by_suffix(monkeypatch, tmp_path: Path) -> None:
    state_root = _point_home(monkeypatch, tmp_path / "home")
    wt = str(tmp_path / "anomalous-potato-win-20260724-120542-fbc5")
    _make_session(state_root, "aaaa", wt, updated_at="2026-01-02T00:00:00.000Z")

    found = ramp_up.discover_by_suffix("fbc5")
    assert [s["id"] for s in found] == ["aaaa"]
    # Case-insensitive, and a leading dash is tolerated.
    assert ramp_up.discover_by_suffix("-FBC5")[0]["id"] == "aaaa"
    # A non-matching suffix finds nothing.
    assert ramp_up.discover_by_suffix("9999") == []


def test_local_machine_selector_ignores_historical_prefixes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capfd: pytest.CaptureFixture[str],
) -> None:
    state_root = _point_home(monkeypatch, tmp_path / "home")
    for session, dirname, updated in (
        ("old", "old-host-win-20260724-120542-dupe", "2026-01-02"),
        ("opaque", "workspace-dupe", "2026-01-03"),
        ("other", "current-host-win-20260724-120542-other", "2026-01-04"),
    ):
        _make_session(
            state_root, session, str(tmp_path / dirname),
            updated_at=f"{updated}T00:00:00.000Z",
        )
    monkeypatch.setattr(ramp_up, "detect_machine", lambda: "current-host")
    monkeypatch.setattr(
        ramp_up.sys, "argv",
        ["ramp-up-session", "dupe", "--machine", "current-host", "--list", "--json"],
    )
    ramp_up.main()
    value = json.loads(capfd.readouterr().out)
    assert value["machine"] == "current-host"
    assert [s["id"] for s in value["sessions"]] == ["opaque", "old"]


def test_remote_machine_selector_still_delegates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ramp_up, "detect_machine", lambda: "current-host")
    monkeypatch.setattr(
        ramp_up.sys, "argv",
        ["ramp-up-session", "dupe", "--machine", "remote-host", "--list", "--json"],
    )
    calls = []

    def delegate(machine: str, ref: str, passthrough: list[str]) -> int:
        calls.append((machine, ref, passthrough))
        return 17

    monkeypatch.setattr(ramp_up, "_delegate_remote", delegate)
    with pytest.raises(SystemExit) as result:
        ramp_up.main()
    assert result.value.code == 17
    assert calls == [("remote-host", "dupe", ["--tail-turns", "6", "--list", "--json"])]


def test_remote_delegation_uses_shared_headless_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    startup = object()
    monkeypatch.setattr(ramp_up, "no_window_kwargs", lambda: {"startupinfo": startup})
    calls = []

    def run(
        argv: list[str], *, check: bool, startupinfo: object,
    ) -> subprocess.CompletedProcess[bytes]:
        calls.append((argv, check, startupinfo))
        return subprocess.CompletedProcess(argv, 17)

    monkeypatch.setattr(ramp_up.subprocess, "run", run)
    assert ramp_up._delegate_remote("remote-host", "dupe", ["--list"]) == 17
    assert calls == [
        (["ssh", "remote-host", "ramp-up-session", "dupe", "--list"], False, startup),
    ]


def test_remote_session_live_delegates_over_ssh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ramp_up, "detect_machine", lambda: "current-host")
    monkeypatch.setattr(
        ramp_up.sys,
        "argv",
        [
            "ramp-up-session",
            "--machine",
            "remote-host",
            "--session",
            "11111111-2222-3333-4444-555555555555",
            "--live",
            "--since",
            "line:12",
            "--max-chars",
            "2048",
            "--json",
        ],
    )
    calls = []

    def delegate(machine: str, ref: str | None, passthrough: list[str]) -> int:
        calls.append((machine, ref, passthrough))
        return 0

    monkeypatch.setattr(ramp_up, "_delegate_remote", delegate)
    with pytest.raises(SystemExit) as result:
        ramp_up.main()
    assert result.value.code == 0
    assert calls == [
        (
            "remote-host",
            None,
            [
                "--session",
                "11111111-2222-3333-4444-555555555555",
                "--live",
                "--since",
                "line:12",
                "--max-chars",
                "2048",
                "--json",
            ],
        )
    ]


def test_live_digest_incremental_cursor_pending_input_prs_and_budget(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capfd: pytest.CaptureFixture[str],
) -> None:
    state_root = _point_home(monkeypatch, tmp_path / "home")
    session_dir = _make_session(
        state_root,
        "live-sess-1",
        str(tmp_path / "wt"),
        updated_at="2026-01-02T00:00:00.000Z",
        events=False,
    )
    (session_dir / "checkpoint.md").write_text(
        "# Checkpoint\nNext action: finish PR #42 validation.\n",
        encoding="utf-8",
    )
    events = [
        {
            "type": "session.start",
            "timestamp": "2026-01-02T00:00:00Z",
            "data": {"sessionId": "live-sess-1", "context": {"cwd": str(tmp_path / "wt")}},
        },
        {
            "type": "user.message",
            "timestamp": "2026-01-02T00:01:00Z",
            "data": {"content": "Check owner/repo#99 status"},
        },
        {
            "type": "assistant.message",
            "timestamp": "2026-01-02T00:02:00Z",
            "data": {
                "content": "Checking PR #99 and asking for confirmation.",
                "toolRequests": [
                    {
                        "name": "ask_user",
                        "toolCallId": "call-ask-1",
                        "arguments": {
                            "message": "Proceed with deployment?",
                            "requestedSchema": {
                                "properties": {
                                    "choice": {
                                        "title": "Action",
                                        "type": "string",
                                        "enum": ["deploy", "hold"],
                                        "default": "hold",
                                    }
                                }
                            },
                        },
                    }
                ],
            },
        },
    ]
    # Append an incomplete trailing JSON line to verify live-write resilience.
    raw_lines = [json.dumps(e) for e in events] + ['{"type": "assistant.message", "partial": ']
    (session_dir / "events.jsonl").write_text("\n".join(raw_lines), encoding="utf-8")

    monkeypatch.setattr(ramp_up, "detect_machine", lambda: "current-host")
    monkeypatch.setattr(
        ramp_up.sys,
        "argv",
        [
            "ramp-up-session",
            "--session",
            "live-sess-1",
            "--live",
            "--max-chars",
            "4096",
            "--json",
        ],
    )
    ramp_up.main()
    first = json.loads(capfd.readouterr().out)
    assert first["mode"] == "live"
    assert first["cursor"] == "line:3"
    assert first["skipped_partial_tail"] is True
    assert "owner/repo#99" in first["active_prs"]
    assert first["checkpoint_delta"]["source"] == "checkpoint.md"
    assert len(first["pending_input"]) == 1
    assert first["pending_input"][0]["message"] == "Proceed with deployment?"
    assert first["pending_input"][0]["defaults"] == {"choice": "hold"}
    assert first["used_chars"] <= 4096

    # Complete the ask_user call and append a new turn; incremental read from
    # cursor line:3 should return only the new turn and clear pending_input.
    events.append(
        {
            "type": "tool.execution_complete",
            "timestamp": "2026-01-02T00:03:00Z",
            "data": {"toolCallId": "call-ask-1", "success": True, "result": {"content": "hold"}},
        }
    )
    events.append(
        {
            "type": "user.message",
            "timestamp": "2026-01-02T00:04:00Z",
            "data": {"content": "Follow-up after hold"},
        }
    )
    (session_dir / "events.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8"
    )

    monkeypatch.setattr(
        ramp_up.sys,
        "argv",
        [
            "ramp-up-session",
            "--session",
            "live-sess-1",
            "--live",
            "--since",
            first["cursor"],
            "--max-chars",
            "4096",
            "--json",
        ],
    )
    ramp_up.main()
    second = json.loads(capfd.readouterr().out)
    assert second["cursor"] == "line:5"
    assert second["skipped_partial_tail"] is False
    assert second["pending_input"] == []
    assert len(second["turns"]) == 1
    assert second["turns"][0]["user"] == "Follow-up after hold"


def test_is_local_machine(monkeypatch) -> None:
    monkeypatch.setattr(ramp_up, "detect_machine", lambda: "anomalous-potato")
    assert ramp_up._is_local_machine(None) is True
    assert ramp_up._is_local_machine("anomalous-potato") is True
    assert ramp_up._is_local_machine("anomalous-potato-wsl") is True
    assert ramp_up._is_local_machine("emancipation-cube") is False
