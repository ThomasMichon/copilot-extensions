"""Qualification tests for Wave 4F2 ``agent-index`` CLI convergence."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from agent_index import __main__ as cli
from agent_index import cli_convergence, transport


def test_index_cli_convergence_dry_run_ndjson_relearn_noun_verb_and_killswitch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(tmp_path / "durable"))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    monkeypatch.setattr(transport, "plan_route", lambda: ("unconfigured", None))
    monkeypatch.setattr(transport, "maybe_delegate", lambda *_a, **_k: None)

    def fake_search(_args: Any) -> int:
        print(
            json.dumps(
                {
                    "hits": [
                        {"chunk_id": "c-1", "path": "docs/a.md", "score": 0.92},
                        {"chunk_id": "c-2", "path": "docs/b.md", "score": 0.85},
                    ]
                }
            )
        )
        return 0

    monkeypatch.setattr(cli, "cmd_search", fake_search)

    # 1. `--dry-run` on `index` and `stop` emits DryRunPlan without touching local/remote service:
    assert cli.main(["index", "--source", "monorepo", "--full", "--dry-run"]) == 0
    idx_plan = json.loads(capsys.readouterr().out)
    assert idx_plan["dry_run"] is True and idx_plan["tier"] == "MUTATE"
    assert idx_plan["reversible"] is True
    assert idx_plan["steps"][0]["source"] == "monorepo"

    assert cli.main(["service", "stop", "--dry-run"]) == 0
    stop_plan = json.loads(capsys.readouterr().out)
    assert stop_plan["tier"] == "DESTRUCTIVE"
    assert stop_plan["reversible"] is False

    # 2. `MIGRATION_MAP` alias (`query` -> `search`) + `--format jsonl` streams individual hits:
    assert cli.main(["query", "killswitch", "--format", "jsonl"]) == 0
    cap = capsys.readouterr()
    assert "[CLI-RELEARN]" in cap.err
    hits = [json.loads(ln) for ln in cap.out.strip().splitlines()]
    assert [h["chunk_id"] for h in hits] == ["c-1", "c-2"]

    # 3. KillSwitch GUID trips `--dry-run` and `--format` in `<1s`:
    monkeypatch.setenv("CE_KILLSWITCH", cli_convergence.AGENT_INDEX_CONVERGENCE_GUID)
    assert cli.main(["index", "--dry-run"]) == 2
    assert cli.main(["search", "killswitch", "--format", "jsonl"]) == 2
    capsys.readouterr()


def test_index_transport_strips_format_and_enforces_killswitch_before_dispatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(tmp_path / "durable"))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    monkeypatch.setattr(transport, "plan_route", lambda: ("client", {"machine": "remote"}))

    seen_remote_argv: list[list[str]] = []

    def fake_old_host_delegate(sub: str, raw: list[str]) -> int:
        seen_remote_argv.append(list(raw))
        # Older host rejects `--format` if forwarded:
        assert all(not tok.startswith("--format") for tok in raw)
        assert sub == "search" and "--json" in raw
        print(json.dumps({"hits": [{"chunk_id": "r-1", "score": 0.9}]}))
        return 0

    monkeypatch.setattr(transport, "maybe_delegate", fake_old_host_delegate)
    assert cli.main(["query", "killswitch", "--format", "jsonl"]) == 0
    cap = capsys.readouterr()
    assert "[CLI-RELEARN]" in cap.err
    assert [json.loads(ln) for ln in cap.out.strip().splitlines()] == [
        {"chunk_id": "r-1", "score": 0.9}
    ]
    assert seen_remote_argv == [["search", "killswitch", "--json"]]

    # KillSwitch refuses `--format` BEFORE invoking SSH delegation:
    monkeypatch.setenv("CE_KILLSWITCH", cli_convergence.AGENT_INDEX_CONVERGENCE_GUID)
    assert cli.main(["search", "killswitch", "--format", "jsonl"]) == 2
    assert len(seen_remote_argv) == 1
    capsys.readouterr()

    # Host server-venv dispatch also strips `--format` and formats legacy JSON on client:
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    monkeypatch.setattr(transport, "plan_route", lambda: ("host", None))
    monkeypatch.setattr(transport, "maybe_delegate", lambda *_a, **_k: None)
    seen_venv_argv: list[list[str]] = []

    def fake_old_server_venv(_args: Any, sub: str, *, raw_args: list[str] | None = None) -> int:
        assert raw_args is not None
        seen_venv_argv.append(list(raw_args))
        assert all(not tok.startswith("--format") for tok in raw_args)
        assert sub == "search" and "--json" in raw_args
        print(json.dumps({"hits": [{"chunk_id": "v-1", "score": 0.88}]}))
        return 0

    monkeypatch.setattr(cli, "_dispatch_to_server_venv", fake_old_server_venv)
    assert cli.main(["search", "killswitch", "--format", "jsonl"]) == 0
    assert json.loads(capsys.readouterr().out.strip()) == {"chunk_id": "v-1", "score": 0.88}
    assert seen_venv_argv == [["search", "killswitch", "--json"]]


def test_index_format_jsonl_preserves_error_envelope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(tmp_path / "durable"))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    monkeypatch.setattr(transport, "plan_route", lambda: ("unconfigured", None))
    monkeypatch.setattr(transport, "maybe_delegate", lambda *_a, **_k: None)

    def failing_search(_args: Any) -> int:
        return cli._emit_error(RuntimeError("index store unavailable"))

    monkeypatch.setattr(cli, "cmd_search", failing_search)
    assert cli.main(["search", "anything", "--format", "jsonl"]) == 1
    out = capsys.readouterr().out.strip()
    assert out, "error envelope must not be swallowed under --format jsonl"
    parsed = json.loads(out)
    assert "index store unavailable" in parsed["error"]
    assert parsed["hits"] == []


def test_index_standalone_killswitch_yaml_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    guid = cli_convergence.AGENT_INDEX_CONVERGENCE_GUID
    ks_file = tmp_path / "killswitches.yaml"
    monkeypatch.setenv("CE_KILLSWITCH_TABLE_FILE", str(ks_file))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    monkeypatch.setitem(sys.modules, "agent_killswitch", None)

    ks_file.write_text(f"tripped_guids: [{guid}]\n", encoding="utf-8")
    assert cli_convergence.convergence_enabled() is False

    ks_file.write_text(
        f"guids:\n  {guid}:\n    tripped: false\n"
        f"tripped_guids:\n  {guid}:\n    tripped: false\n"
        "subsystems:\n  agent-index:\n    enabled: true\n",
        encoding="utf-8",
    )
    assert cli_convergence.convergence_enabled() is True

    ks_file.write_text(
        "subsystems:\n  agent-index:\n    enabled: false\n",
        encoding="utf-8",
    )
    assert cli_convergence.convergence_enabled() is False


def test_index_local_similar_and_clusters_format_table(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(tmp_path / "durable"))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    monkeypatch.setattr(transport, "plan_route", lambda: ("unconfigured", None))
    monkeypatch.setattr(transport, "maybe_delegate", lambda *_a, **_k: None)

    monkeypatch.setattr(
        cli,
        "cmd_similar",
        lambda _a: cli._emit([{"chunk_id": "c-9", "path": "docs/z.md", "score": 0.91}]),
    )
    monkeypatch.setattr(
        cli,
        "cmd_clusters",
        lambda _a: cli._emit([{"bucket": "git", "cluster_id": "cl-1", "size": 3}]),
    )

    assert cli.main(["similar", "c-1", "--format", "table"]) == 0
    sim_out = capsys.readouterr().out.strip()
    assert not sim_out.startswith(("[", "{"))
    assert "chunk_id=c-9" in sim_out and "path=docs/z.md" in sim_out

    assert cli.main(["clusters", "--format", "table"]) == 0
    cl_out = capsys.readouterr().out.strip()
    assert not cl_out.startswith(("[", "{"))
    assert "cluster_id=cl-1" in cl_out and "size=3" in cl_out


def test_index_missing_server_venv_error_honors_format(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(tmp_path / "durable"))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    monkeypatch.setattr(transport, "plan_route", lambda: ("host", None))
    monkeypatch.setattr(transport, "maybe_delegate", lambda *_a, **_k: None)

    def missing_server_venv(*_a: Any, **_k: Any) -> int:
        raise FileNotFoundError("server runtime python missing")

    monkeypatch.setattr(cli, "_dispatch_to_server_venv", missing_server_venv)

    assert cli.main(["search", "killswitch", "--format", "jsonl"]) == 1
    jsonl_lines = capsys.readouterr().out.strip().splitlines()
    assert len(jsonl_lines) == 1
    err_doc = json.loads(jsonl_lines[0])
    assert "server runtime python missing" in err_doc["error"]
    assert err_doc["hits"] == []

    assert cli.main(["search", "killswitch", "--format", "table"]) == 1
    table_out = capsys.readouterr().out.strip()
    assert not table_out.startswith("{")
    assert "error:" in table_out
    assert "server runtime python missing" in table_out


