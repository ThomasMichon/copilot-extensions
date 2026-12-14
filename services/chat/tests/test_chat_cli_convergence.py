"""Qualification tests for Wave 4E ``agent-chat`` CLI convergence and standalone fallback."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest

from agent_chat_service import cli, cli_convergence
from agent_chat_service.client import Client


class _FakeTransport:
    identity = "fake://chat"

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.cursor = 0

    def call(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(dict(payload))
        op = payload["op"]
        if op == "post":
            return {
                "event": {
                    "id": 1,
                    "channel": payload["channel"],
                    "timestamp": "2026-12-13T20:00:00Z",
                    "author": {"codename": payload["codename"]},
                    "text": payload["text"],
                    "request_id": payload["request_id"],
                },
                "duplicate": False,
            }
        if op == "read":
            return {
                "channel": payload["channel"],
                "codename": payload["codename"],
                "cursor": 0,
                "next_cursor": 1,
                "messages": [
                    {
                        "id": 1,
                        "channel": payload["channel"],
                        "timestamp": "2026-12-13T20:00:00Z",
                        "author": {"codename": "peer-one"},
                        "text": "Status green",
                        "request_id": "req-1",
                    }
                ],
                "more": False,
            }
        if op == "cursor":
            self.cursor = int(payload["next_cursor"])
            return {
                "channel": payload["channel"],
                "codename": payload["codename"],
                "cursor": self.cursor,
            }
        if op == "members":
            return {
                "channel": payload["channel"],
                "members": [
                    {"codename": "alpha-one", "joined_at": "2026-12-13T19:00:00Z"},
                    {"codename": "beta-two", "joined_at": "2026-12-13T19:05:00Z"},
                ],
            }
        raise AssertionError(f"unexpected op {op}")


def test_chat_cli_convergence_dry_run_key_read_ndjson_relearn_and_killswitch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    state_dir = tmp_path / "chat-state"
    state_dir.mkdir()
    cfg_file = tmp_path / "chat-client.json"
    cfg_file.write_text(
        json.dumps(
            {
                "schema": "agent-chat.client",
                "version": 1,
                "endpoint": "http://127.0.0.1:9999",
                "actor": {"codename": "alpha-one"},
                "state_dir": str(state_dir),
            }
        ),
        encoding="utf-8",
    )

    transport = _FakeTransport()
    monkeypatch.setattr(
        cli,
        "configured",
        lambda _p: Client(transport, {"codename": "alpha-one"}, str(state_dir)),
    )

    # 1. `message post ... --key <k> --dry-run` validates inputs and makes zero RPC calls:
    assert (
        cli.main(
            [
                "--config",
                str(cfg_file),
                "message",
                "post",
                "ops-room",
                "Hello team",
                "--key",
                "chat-k1",
                "--dry-run",
            ]
        )
        == 0
    )
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["dry_run"] is True and dry_out["steps"][0]["key"] == "chat-k1"
    assert transport.calls == []

    # 2. `MIGRATION_MAP` `send` -> `post` with `--key` forwards `--request-id` and emits relearn:
    assert (
        cli.main(["--config", str(cfg_file), "send", "ops-room", "Hello team", "--key", "chat-k1"])
        == 0
    )
    post_cap = capsys.readouterr()
    assert "[CLI-RELEARN]" in post_cap.err
    posted = json.loads(post_cap.out)
    assert posted["event"]["request_id"] == "chat-k1"

    # Conflicting `--key` and `--request-id` fails closed (exit 1 with structured error):
    assert (
        cli.main(
            [
                "--config",
                str(cfg_file),
                "post",
                "ops-room",
                "Hello",
                "--key",
                "k-a",
                "--request-id",
                "k-b",
            ]
        )
        == 1
    )
    capsys.readouterr()

    # 3. `channel read --format jsonl` streams NDJSON message rows and commits cursor cleanly:
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert (
        cli.main(["--config", str(cfg_file), "channel", "read", "ops-room", "--format", "jsonl"])
        == 0
    )
    read_rows = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert len(read_rows) == 1 and read_rows[0]["text"] == "Status green"
    assert transport.cursor == 1

    # 4. `list-members --format jsonl` streams member rows:
    assert (
        cli.main(["--config", str(cfg_file), "list-members", "ops-room", "--format", "jsonl"]) == 0
    )
    mem_cap = capsys.readouterr()
    assert "[CLI-RELEARN]" in mem_cap.err
    mem_rows = [json.loads(ln) for ln in mem_cap.out.strip().splitlines()]
    assert [m["codename"] for m in mem_rows] == ["alpha-one", "beta-two"]

    # 5. `<1s` GUID and subsystem KillSwitches work in zero-dependency standalone mode
    # across env vars, YAML `tripped_guids` lists, and YAML `subsystems` boolean polarity:
    monkeypatch.setitem(__import__("sys").modules, "agent_killswitch", None)
    monkeypatch.setenv("CE_KILLSWITCH", cli_convergence.AGENT_CHAT_CONVERGENCE_GUID)
    calls_before = len(transport.calls)
    assert cli.main(["--config", str(cfg_file), "join", "ops-room", "--dry-run"]) == 1
    assert cli.main(["--config", str(cfg_file), "members", "ops-room", "--format", "jsonl"]) == 1
    assert len(transport.calls) == calls_before

    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    ks_yaml = tmp_path / "killswitches.yaml"
    monkeypatch.setenv("CE_KILLSWITCH_TABLE_FILE", str(ks_yaml))
    ks_yaml.write_text("subsystems:\n  agent-chat: true\n", encoding="utf-8")
    assert cli_convergence.convergence_enabled() is True
    ks_yaml.write_text("subsystems:\n  agent-chat: false\n", encoding="utf-8")
    assert cli_convergence.convergence_enabled() is False
    ks_yaml.write_text(
        f"tripped_guids:\n  - {cli_convergence.AGENT_CHAT_CONVERGENCE_GUID}\n",
        encoding="utf-8",
    )
    assert cli_convergence.convergence_enabled() is False
    monkeypatch.delenv("CE_KILLSWITCH_TABLE_FILE", raising=False)

    # 6. `scan --describe --format jsonl` and multi-page `FormattedReadStream` table header:
    assert cli.main(["scan", "--describe", "--format", "jsonl"]) == 0
    desc_row = json.loads(capsys.readouterr().out.strip())
    assert desc_row["schema"] == "agent-chat.scan-capability"

    table_buf = io.StringIO()
    reader = cli_convergence.FormattedReadStream(table_buf, raw_fmt="table")
    page_json = json.dumps(
        {
            "messages": [
                {
                    "id": 1,
                    "channel": "ops-room",
                    "timestamp": "2026-12-13T20:00:00Z",
                    "author": {"codename": "peer-one"},
                    "text": "One",
                }
            ]
        }
    )
    reader.write(page_json)
    reader.write(page_json)
    lines = table_buf.getvalue().strip().splitlines()
    assert len(lines) == 3 and lines[0].startswith("ID  CHANNEL")

