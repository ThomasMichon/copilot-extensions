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
    assert idx_plan["steps"][0]["source"] == "monorepo"

    assert cli.main(["service", "stop", "--dry-run"]) == 0
    stop_plan = json.loads(capsys.readouterr().out)
    assert stop_plan["tier"] == "DESTRUCTIVE"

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
