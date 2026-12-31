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

    # 4. `list-members --format jsonl` streams typed member rows + page metadata:
    assert (
        cli.main(["--config", str(cfg_file), "list-members", "ops-room", "--format", "jsonl"]) == 0
    )
    mem_cap = capsys.readouterr()
    assert "[CLI-RELEARN]" in mem_cap.err
    mem_rows = [json.loads(ln) for ln in mem_cap.out.strip().splitlines()]
    assert [m["record_type"] for m in mem_rows] == ["member", "member", "page"]
    assert [m["codename"] for m in mem_rows if m["record_type"] == "member"] == [
        "alpha-one",
        "beta-two",
    ]
    assert mem_rows[-1]["more"] is False and mem_rows[-1]["next_after"] is None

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


def test_chat_standalone_killswitch_yaml_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    monkeypatch.setitem(sys.modules, "agent_killswitch", None)
    ks_yaml = tmp_path / "killswitches.yaml"
    monkeypatch.setenv("CE_KILLSWITCH_TABLE_FILE", str(ks_yaml))
    guid = cli_convergence.AGENT_CHAT_CONVERGENCE_GUID

    # Flow list on `tripped_guids`:
    ks_yaml.write_text(f"tripped_guids: [{guid}]\n", encoding="utf-8")
    assert cli_convergence.convergence_enabled() is False
    ks_yaml.write_text("tripped_guids: []\n", encoding="utf-8")
    assert cli_convergence.convergence_enabled() is True

    # Indentless block list on `tripped_guids`:
    ks_yaml.write_text(f"tripped_guids:\n- {guid}\n", encoding="utf-8")
    assert cli_convergence.convergence_enabled() is False

    # Nested subsystem mapping with `enabled: true` must NOT falsely trip:
    ks_yaml.write_text("subsystems:\n  agent-chat:\n    enabled: true\n", encoding="utf-8")
    assert cli_convergence.convergence_enabled() is True

    # Nested subsystem mapping with `tripped: false` reset must NOT trip:
    ks_yaml.write_text("subsystems:\n  agent-chat:\n    tripped: false\n", encoding="utf-8")
    assert cli_convergence.convergence_enabled() is True

    # GUID mapping with `tripped: false` reset must NOT trip:
    ks_yaml.write_text(
        f"tripped_guids:\n  {guid}:\n    tripped: false\n",
        encoding="utf-8",
    )
    assert cli_convergence.convergence_enabled() is True

    # Nested subsystem mapping with `tripped: true` or `enabled: false` MUST trip:
    ks_yaml.write_text("subsystems:\n  agent-chat:\n    tripped: true\n", encoding="utf-8")
    assert cli_convergence.convergence_enabled() is False
    ks_yaml.write_text("subsystems:\n  agent-chat:\n    enabled: false\n", encoding="utf-8")
    assert cli_convergence.convergence_enabled() is False


def test_chat_formatted_read_stream_accepts_large_pages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    big_text = "x" * 8000
    messages = [
        {
            "id": i,
            "channel": "ops-room",
            "timestamp": "2026-12-13T20:00:00Z",
            "author": {"codename": "peer-one"},
            "text": big_text,
            "request_id": f"req-{i}",
        }
        for i in range(1, 11)
    ]
    page_dict: dict[str, Any] = {
        "channel": "ops-room",
        "codename": "alpha-one",
        "cursor": 0,
        "next_cursor": 10,
        "messages": messages,
        "more": False,
    }
    raw_page = json.dumps(page_dict)
    assert len(raw_page.encode("utf-8")) > 65536

    # Both `--format jsonl` and `--format table` accept >64 KiB pages up to MAX_PAGE_BYTES:
    jsonl_buf = io.StringIO()
    cli_convergence.FormattedReadStream(jsonl_buf, raw_fmt="jsonl").write(raw_page)
    jsonl_rows = [json.loads(ln) for ln in jsonl_buf.getvalue().strip().splitlines()]
    assert len(jsonl_rows) == 10 and all(len(r["text"]) == 8000 for r in jsonl_rows)

    table_buf = io.StringIO()
    cli_convergence.FormattedReadStream(table_buf, raw_fmt="table").write(raw_page)
    table_lines = table_buf.getvalue().strip().splitlines()
    assert len(table_lines) == 11 and table_lines[0].startswith("ID  CHANNEL")


def test_chat_view_and_scan_formatting_preserves_recent_and_pagination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    epoch = "0123456789abcdef0123456789abcdef"

    # 1. `recent`-only inbox preserves recent items and page continuation metadata:
    recent_only_inbox: dict[str, Any] = {
        "schema": "agent-chat.collaboration-view",
        "version": 1,
        "view": "inbox",
        "channel": "ops-room",
        "codename": "alpha-one",
        "epoch": epoch,
        "head": 12,
        "entries": [],
        "recent": [
            {
                "event": {
                    "id": 12,
                    "channel": "ops-room",
                    "timestamp": "2026-12-13T20:05:00Z",
                    "author": {"codename": "peer-one"},
                    "text": "Ambient update",
                    "request_id": "req-12",
                },
                "collaboration": None,
                "thread_root": 12,
                "attention": None,
            }
        ],
        "count": 1,
        "more": True,
        "next": {"epoch": epoch, "head": 12, "after": 10, "recent_after": 12, "recent_limit": 10},
    }
    inbox_jsonl = io.StringIO()
    cli_convergence.emit_chat_formatted(
        "inbox", recent_only_inbox, raw_fmt="jsonl", default_emit=lambda _v, _s: None, stream=inbox_jsonl
    )
    recs = [json.loads(ln) for ln in inbox_jsonl.getvalue().strip().splitlines()]
    assert [r["record_type"] for r in recs] == ["message", "page"]
    assert recs[0]["collection"] == "recent"
    assert recs[0]["event"]["text"] == "Ambient update"
    assert recs[1]["epoch"] == epoch and recs[1]["more"] is True
    assert recs[1]["next"]["recent_after"] == 12

    inbox_tbl = io.StringIO()
    cli_convergence.emit_chat_formatted(
        "inbox", recent_only_inbox, raw_fmt="table", default_emit=lambda _v, _s: None, stream=inbox_tbl
    )
    tbl_text = inbox_tbl.getvalue()
    assert "recent" in tbl_text and "Ambient update" in tbl_text
    assert epoch in tbl_text and "True" in tbl_text

    # 2. Paginated `thread` preserves `thread_root`, `epoch`, `more`, and `next`:
    paginated_thread: dict[str, Any] = {
        "schema": "agent-chat.collaboration-view",
        "version": 1,
        "view": "thread",
        "channel": "ops-room",
        "codename": "alpha-one",
        "epoch": epoch,
        "head": 20,
        "thread_root": 5,
        "entries": [
            {
                "event": {
                    "id": 5,
                    "channel": "ops-room",
                    "timestamp": "2026-12-13T20:00:00Z",
                    "author": {"codename": "peer-one"},
                    "text": "Root question",
                    "request_id": "req-5",
                },
                "collaboration": None,
                "thread_root": 5,
                "attention": None,
            }
        ],
        "recent": [],
        "count": 1,
        "more": True,
        "next": {"epoch": epoch, "head": 20, "after": 5},
    }
    thread_jsonl = io.StringIO()
    cli_convergence.emit_chat_formatted(
        "thread", paginated_thread, raw_fmt="jsonl", default_emit=lambda _v, _s: None, stream=thread_jsonl
    )
    t_recs = [json.loads(ln) for ln in thread_jsonl.getvalue().strip().splitlines()]
    assert [r["record_type"] for r in t_recs] == ["message", "page"]
    assert t_recs[1]["thread_root"] == 5 and t_recs[1]["next"] == {"epoch": epoch, "head": 20, "after": 5}

    # 3. Paginated `scan` preserves events AND channel cursor positions + `epoch` + `more`:
    paginated_scan: dict[str, Any] = {
        "schema": "agent-chat.scan",
        "version": 1,
        "installation_id": "inst-1",
        "epoch": epoch,
        "codename": "alpha-one",
        "channels": [
            {
                "channel": "ops-room",
                "after": 0,
                "scan_cursor": 7,
                "head": 15,
                "history_start": 0,
                "read_cursor": 3,
            }
        ],
        "events": [
            {
                "id": 7,
                "channel": "ops-room",
                "timestamp": "2026-12-13T20:01:00Z",
                "author": {"codename": "peer-one"},
            }
        ],
        "more": True,
    }
    scan_jsonl = io.StringIO()
    cli_convergence.emit_chat_formatted(
        "scan", paginated_scan, raw_fmt="jsonl", default_emit=lambda _v, _s: None, stream=scan_jsonl
    )
    s_recs = [json.loads(ln) for ln in scan_jsonl.getvalue().strip().splitlines()]
    assert [r["record_type"] for r in s_recs] == ["message", "page"]
    assert s_recs[0]["id"] == 7
    assert s_recs[1]["epoch"] == epoch and s_recs[1]["more"] is True
    assert s_recs[1]["channels"][0]["scan_cursor"] == 7

    # 4. Empty inbox & empty scan pages STILL emit page metadata in both `jsonl` and `table`:
    empty_inbox: dict[str, Any] = {
        **recent_only_inbox,
        "recent": [],
        "count": 0,
        "more": False,
        "next": None,
    }
    empty_jsonl = io.StringIO()
    cli_convergence.emit_chat_formatted(
        "inbox", empty_inbox, raw_fmt="jsonl", default_emit=lambda _v, _s: None, stream=empty_jsonl
    )
    e_recs = [json.loads(ln) for ln in empty_jsonl.getvalue().strip().splitlines()]
    assert len(e_recs) == 1 and e_recs[0]["record_type"] == "page" and e_recs[0]["more"] is False

    empty_tbl = io.StringIO()
    cli_convergence.emit_chat_formatted(
        "inbox", empty_inbox, raw_fmt="table", default_emit=lambda _v, _s: None, stream=empty_tbl
    )
    assert epoch in empty_tbl.getvalue() and "False" in empty_tbl.getvalue() and "0" in empty_tbl.getvalue()


def test_chat_members_formatting_preserves_pagination(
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

    all_members = [
        {"codename": "alpha-one", "joined_at": "2026-12-13T19:00:00Z"},
        {"codename": "beta-two", "joined_at": "2026-12-13T19:05:00Z"},
        {"codename": "gamma-three", "joined_at": "2026-12-13T19:10:00Z"},
    ]

    class _PagedMembersTransport:
        identity = "fake://paged-members"

        def call(self, payload: dict[str, Any]) -> dict[str, Any]:
            assert payload["op"] == "members"
            after = payload.get("after")
            limit = int(payload.get("limit", 100))
            filtered = [m for m in all_members if after is None or m["codename"] > after]
            page = filtered[:limit]
            more = len(filtered) > limit
            return {
                "channel": payload["channel"],
                "members": page,
                "more": more,
                "next_after": page[-1]["codename"] if more else None,
            }

    monkeypatch.setattr(
        cli,
        "configured",
        lambda _p: Client(_PagedMembersTransport(), {"codename": "alpha-one"}, str(state_dir)),
    )

    # Page 1 (`--limit 2 --format jsonl`): preserves `more=True` and `next_after="beta-two"`:
    assert (
        cli.main(
            ["--config", str(cfg_file), "members", "ops-room", "--limit", "2", "--format", "jsonl"]
        )
        == 0
    )
    p1_rows = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert [r["record_type"] for r in p1_rows] == ["member", "member", "page"]
    assert [r["codename"] for r in p1_rows[:2]] == ["alpha-one", "beta-two"]
    assert p1_rows[2]["more"] is True and p1_rows[2]["next_after"] == "beta-two"

    # Page 1 (`--limit 2 --format table`): renders members AND page continuation controls:
    assert (
        cli.main(
            ["--config", str(cfg_file), "members", "ops-room", "--limit", "2", "--format", "table"]
        )
        == 0
    )
    p1_tbl = capsys.readouterr().out
    assert "alpha-one" in p1_tbl and "beta-two" in p1_tbl
    assert "MORE" in p1_tbl and "NEXT_AFTER" in p1_tbl and "True" in p1_tbl

    # Page 2 (`--after beta-two --limit 2 --format jsonl`): terminal page `more=False`:
    assert (
        cli.main(
            [
                "--config",
                str(cfg_file),
                "members",
                "ops-room",
                "--limit",
                "2",
                "--after",
                "beta-two",
                "--format",
                "jsonl",
            ]
        )
        == 0
    )
    p2_rows = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert [r["record_type"] for r in p2_rows] == ["member", "page"]
    assert p2_rows[0]["codename"] == "gamma-three"
    assert p2_rows[1]["more"] is False and p2_rows[1]["next_after"] is None

    # Empty page (`--after gamma-three --limit 2 --format jsonl`): still emits page record:
    assert (
        cli.main(
            [
                "--config",
                str(cfg_file),
                "members",
                "ops-room",
                "--limit",
                "2",
                "--after",
                "gamma-three",
                "--format",
                "jsonl",
            ]
        )
        == 0
    )
    p3_rows = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert len(p3_rows) == 1 and p3_rows[0]["record_type"] == "page"
    assert p3_rows[0]["count"] == 0 and p3_rows[0]["more"] is False


def test_chat_table_escapes_terminal_controls_preserving_jsonl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    epoch = "0123456789abcdef0123456789abcdef"
    evil_text = "peer \x1b]52;c;ZXZpbA==\x07\x1b[31mred\x1b[0m\r\n\t\x9b2J"
    event = {
        "id": 1,
        "channel": "ops-room",
        "timestamp": "2026-12-13T20:00:00Z",
        "author": {"codename": "peer-one"},
        "text": evil_text,
        "request_id": "req-ctrl",
    }

    # 1. `read` (`FormattedReadStream`):
    read_page = json.dumps({"messages": [event]})
    read_tbl = io.StringIO()
    cli_convergence.FormattedReadStream(read_tbl, raw_fmt="table").write(read_page)
    read_tbl_out = read_tbl.getvalue()
    assert not any(ch in read_tbl_out for ch in ("\x1b", "\x07", "\r", "\t", "\x9b"))
    assert "\\x1b" in read_tbl_out and "\\x07" in read_tbl_out and "\\x9b" in read_tbl_out
    assert len(read_tbl_out.strip().splitlines()) == 2

    read_jsonl = io.StringIO()
    cli_convergence.FormattedReadStream(read_jsonl, raw_fmt="jsonl").write(read_page)
    assert json.loads(read_jsonl.getvalue().strip())["text"] == evil_text

    # 2. `inbox` and `thread`:
    for view_name, extra in (
        ("inbox", {"entries": [], "recent": [{"event": event, "collaboration": None, "thread_root": 1, "attention": None}]}),
        ("thread", {"thread_root": 1, "entries": [{"event": event, "collaboration": None, "thread_root": 1, "attention": None}], "recent": []}),
    ):
        payload: dict[str, Any] = {
            "schema": "agent-chat.collaboration-view",
            "version": 1,
            "view": view_name,
            "channel": "ops-room",
            "codename": "alpha-one",
            "epoch": epoch,
            "head": 1,
            "count": 1,
            "more": False,
            "next": None,
            **extra,
        }
        tbl_buf = io.StringIO()
        cli_convergence.emit_chat_formatted(
            view_name, payload, raw_fmt="table", default_emit=lambda _v, _s: None, stream=tbl_buf
        )
        tbl_text = tbl_buf.getvalue()
        assert not any(ch in tbl_text for ch in ("\x1b", "\x07", "\r", "\t", "\x9b"))
        assert "\\x1b" in tbl_text and "\\x07" in tbl_text

        jsonl_buf = io.StringIO()
        cli_convergence.emit_chat_formatted(
            view_name, payload, raw_fmt="jsonl", default_emit=lambda _v, _s: None, stream=jsonl_buf
        )
        recs = [json.loads(ln) for ln in jsonl_buf.getvalue().strip().splitlines()]
        assert recs[0]["event"]["text"] == evil_text


def test_chat_artifact_ref_scopes_by_transport_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import sqlite3
    import sys
    import types

    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    job_id = "job-dual-chat-1"
    db_file = tmp_path / "jobs.sqlite3"
    monkeypatch.setenv("CE_JOB_ID", job_id)
    monkeypatch.setenv("CE_JOBS_DB_FILE", str(db_file))

    repo_cli_core = Path(__file__).resolve().parents[3] / "libs" / "cli-core" / "src"
    if repo_cli_core.is_dir():
        monkeypatch.syspath_prepend(str(repo_cli_core))
        sys.modules.pop("agent_cli_core", None)
    else:
        # Source-removed sdist/wheel fallback matching exact `job_artifacts` UNIQUE + INSERT OR IGNORE:
        conn = sqlite3.connect(db_file)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS job_artifacts ("
            "artifact_id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "job_id TEXT NOT NULL, parent_claim_ref TEXT NOT NULL, "
            "kind TEXT NOT NULL, ref TEXT NOT NULL, metadata_json TEXT NOT NULL, "
            "created_at TEXT NOT NULL, UNIQUE(job_id, kind, ref))"
        )
        conn.commit()
        conn.close()

        stub = types.ModuleType("agent_cli_core")

        def _rec(kind: str, ref: str, *, metadata: dict[str, object] | None = None) -> bool:
            c = sqlite3.connect(db_file)
            c.execute(
                "INSERT OR IGNORE INTO job_artifacts "
                "(job_id, parent_claim_ref, kind, ref, metadata_json, created_at) "
                "VALUES (?, '', ?, ?, ?, '2026-12-13T20:00:00Z')",
                (job_id, kind, ref, json.dumps(metadata or {}, sort_keys=True)),
            )
            c.commit()
            c.close()
            return True

        stub.record_emergent_artifact = _rec  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "agent_cli_core", stub)

    state_a = tmp_path / "state-a"
    state_b = tmp_path / "state-b"
    state_a.mkdir()
    state_b.mkdir()
    cfg_a = tmp_path / "cfg-a.json"
    cfg_b = tmp_path / "cfg-b.json"
    cfg_a.write_text("{}", encoding="utf-8")
    cfg_b.write_text("{}", encoding="utf-8")

    class _NamedServiceTransport(_FakeTransport):
        def __init__(self, identity: str) -> None:
            super().__init__()
            self.identity = identity

    clients = {
        str(cfg_a): Client(_NamedServiceTransport("https://chat-a.example"), {"codename": "alpha-one"}, str(state_a)),
        str(cfg_b): Client(_NamedServiceTransport("https://chat-b.example"), {"codename": "alpha-one"}, str(state_b)),
    }
    monkeypatch.setattr(cli, "configured", lambda p: clients[str(p)])

    # Both independent services return event id 1 for `ops-room` under the same CE_JOB_ID:
    assert cli.main(["--config", str(cfg_a), "post", "ops-room", "from A", "--key", "k-a"]) == 0
    capsys.readouterr()
    assert cli.main(["--config", str(cfg_b), "post", "ops-room", "from B", "--key", "k-b"]) == 0
    capsys.readouterr()

    conn = sqlite3.connect(db_file)
    rows = conn.execute(
        "SELECT kind, ref, metadata_json FROM job_artifacts WHERE job_id = ? ORDER BY ref",
        (job_id,),
    ).fetchall()
    conn.close()
    assert len(rows) == 2
    assert [r[0] for r in rows] == ["chat_message", "chat_message"]
    assert [r[1] for r in rows] == [
        "https://chat-a.example#ops-room#1",
        "https://chat-b.example#ops-room#1",
    ]
    metas = [json.loads(r[2]) for r in rows]
    assert [m["transport_identity"] for m in metas] == [
        "https://chat-a.example",
        "https://chat-b.example",
    ]
    assert all(m["channel"] == "ops-room" and m["event_id"] == 1 for m in metas)




