"""Tests for bounded --tail transcript reads in agent-worktrees."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from agent_worktrees import session_tail, session_tracking_cli, sessions


def _write_events(session_dir: Path, session_id: str, records: list[str]) -> Path:
    path = session_dir / session_id / "events.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(records) + "\n", encoding="utf-8")
    return path


def test_read_renderable_transcript_tail_matches_full_slice_across_chunks(
    tmp_path: Path,
) -> None:
    session_id = "11111111-2222-3333-4444-555555555555"
    records: list[str] = []
    for i in range(40):
        records.append(
            json.dumps(
                {
                    "type": "user.message" if i % 2 == 0 else "assistant.message",
                    "data": {"content": f"msg-{i}-" + ("x" * 180)},
                }
            )
        )
        # Non-renderable noise and a malformed line interspersed.
        records.append(json.dumps({"type": "debug.noop", "seq": i}))
        if i == 35:
            records.append("{not-valid-json")

    events_file = _write_events(tmp_path, session_id, records)
    tail = session_tail.read_renderable_transcript_tail(
        events_file,
        sessions._RENDERABLE_EVENT_TYPES,
        tail=5,
        chunk_size=1024,
    )
    assert len(tail) == 5
    assert [ev["data"]["content"].split("-")[1] for ev in tail] == [
        "35",
        "36",
        "37",
        "38",
        "39",
    ]


def test_read_session_transcript_tail_and_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    session_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_path)
    records = [
        json.dumps({"type": "user.message", "data": {"content": f"turn-{i}"}})
        for i in range(10)
    ]
    _write_events(tmp_path, session_id, records)

    full = sessions.read_session_transcript(session_id)
    tailed = sessions.read_session_transcript(session_id, tail=3)
    assert tailed == full[-3:]

    import argparse

    rc = session_tracking_cli.cmd_session_transcript(
        argparse.Namespace(session_id=session_id, tail=2, json=True)
    )
    assert rc == 0
    payload = json.loads(capfd.readouterr().out)
    assert payload["session_id"] == session_id
    assert [ev["data"]["content"] for ev in payload["events"]] == [
        "turn-8",
        "turn-9",
    ]

    rc_bad = session_tracking_cli.cmd_session_transcript(
        argparse.Namespace(session_id=session_id, tail=0, json=True)
    )
    assert rc_bad != 0


def test_read_renderable_transcript_tail_handles_multi_chunk_single_record(
    tmp_path: Path,
) -> None:
    session_id = "22222222-3333-4444-5555-666666666666"
    huge_payload = "A" * 25_000
    records = [
        json.dumps({"type": "user.message", "data": {"content": "first"}}),
        json.dumps({"type": "assistant.message", "data": {"content": huge_payload}}),
    ]
    events_file = _write_events(tmp_path, session_id, records)
    tail = session_tail.read_renderable_transcript_tail(
        events_file,
        sessions._RENDERABLE_EVENT_TYPES,
        tail=1,
        chunk_size=1024,
    )
    assert len(tail) == 1
    assert tail[0]["data"]["content"] == huge_payload


def test_session_transcript_cli_delivers_large_utf8_json_over_subprocess_pipe(
    tmp_path: Path,
) -> None:
    """Exercise ``session-transcript --json`` over a real OS stdout pipe with a
    synthetic >200 KiB UTF-8 payload (above typical 64 KiB/100 KiB pipe and
    Windows console thresholds) and verify complete, valid JSON framing."""
    session_id = "33333333-4444-5555-6666-777777777777"
    home, anchor = tmp_path / "home", tmp_path / "anchor"
    anchor.mkdir()
    registry = home / ".agent-worktrees"
    registry.mkdir(parents=True)
    state = home / ".test-project"
    (state / "worktrees").mkdir(parents=True)
    (state / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "repo_name": "test-project",
                "repos": {
                    "test-project": {
                        "anchor": str(anchor),
                        "remote": "origin",
                        "default_branch": "dev",
                        "worktree_root": str(anchor),
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (registry / "projects.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 2,
                "projects": {"test-project": {"config_dir": str(state)}},
            }
        ),
        encoding="utf-8",
    )
    (registry / "repos.yaml").write_text(
        yaml.safe_dump(
            {
                "repos": {
                    "test-project": {
                        "class": "worktree",
                        sys.platform: str(anchor),
                        "windows": str(anchor),
                        "linux": str(anchor),
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    session_state_dir = home / ".copilot" / "session-state"
    # 60 turns x ~4 KiB each (~240+ KiB JSON output) with multi-byte UTF-8.
    records = [
        json.dumps(
            {
                "type": "user.message" if i % 2 == 0 else "assistant.message",
                "data": {"content": f"turn-{i:03d}-" + ("é€😀x" * 650)},
            }
        )
        for i in range(60)
    ]
    _write_events(session_state_dir, session_id, records)

    env = os.environ.copy()
    for key in list(env):
        if key.startswith(("COPILOT_", "AGENT_WORKTREES_")):
            env.pop(key)
    env.pop("WORKTREE_ID", None)
    env.update(
        {
            "AGENT_HOME": str(home),
            "HOME": str(home),
            "USERPROFILE": str(home),
            "AGENT_WORKTREES_STATUS_MONITOR": "0",
        }
    )
    plugin_src = str(Path(__file__).resolve().parents[1] / "src")
    env["PYTHONPATH"] = (
        plugin_src + os.pathsep + env["PYTHONPATH"]
        if env.get("PYTHONPATH")
        else plugin_src
    )

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "agent_worktrees",
            "--project",
            "test-project",
            "session-transcript",
            session_id,
            "--json",
        ],
        cwd=anchor,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert len(proc.stdout.encode("utf-8")) > 200_000
    payload = json.loads(proc.stdout)
    assert payload["session_id"] == session_id
    assert len(payload["events"]) == 60
    assert payload["events"][0]["data"]["content"].startswith("turn-000-")
    assert payload["events"][-1]["data"]["content"].startswith("turn-059-")

    tailed = subprocess.run(
        [
            sys.executable,
            "-m",
            "agent_worktrees",
            "--project",
            "test-project",
            "session-transcript",
            session_id,
            "--tail",
            "3",
            "--json",
        ],
        cwd=anchor,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=30,
        check=False,
    )
    assert tailed.returncode == 0, tailed.stderr
    tailed_payload = json.loads(tailed.stdout)
    assert [ev["data"]["content"][:8] for ev in tailed_payload["events"]] == [
        "turn-057",
        "turn-058",
        "turn-059",
    ]


