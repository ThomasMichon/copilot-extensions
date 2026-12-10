"""Tests for agent-pull-requests attribution parse, sweep, and decode CLI."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests import __main__ as cli, attribution_cli


def test_parse_source_markers_supports_codename_workflow_and_raw() -> None:
    text = (
        "Summary\n\n"
        "<!-- agent-worktrees:source codename=brisk-anvil-1a2b root=steady-lever-9c8d enc=QVdJMQAAAA -->\n"
        "<!-- agent-worktrees:source workflow=purge-consumed-changefiles run=42 -->\n"
    )
    markers = attribution_cli.parse_source_markers(text)
    assert len(markers) == 2
    assert markers[0] == {
        "kind": "codename",
        "codename": "brisk-anvil-1a2b",
        "root": "steady-lever-9c8d",
        "has_enc": True,
        "enc": "QVdJMQAAAA",
    }
    assert markers[1] == {
        "kind": "workflow",
        "workflow": "purge-consumed-changefiles",
        "run": "42",
    }


def test_summarize_sweep_ranks_decrypted_owner_above_signals_and_never_promotes_ambiguous() -> None:
    sweep_payload: dict[str, Any] = {
        "schema": attribution_cli.SWEEP_SCHEMA,
        "version": 1,
        "repo": "example/widgets",
        "complete": True,
        "provider": {"status": "ok"},
        "cells": [{"cell": "host-a/linux", "status": "ok"}],
        "summary": {"author_filter": "alice"},
        "prs": [
            {
                "number": 1,
                "url": "https://github.com/example/widgets/pull/1",
                "title": "External machine PR",
                "author": "alice",
                "head_ref": "pr/ext-1111",
                "head_sha": "a" * 40,
                "claimants": [],
                "candidates": [],
                "decrypted_owner": {
                    "machine": "work-laptop",
                    "project": "widgets",
                    "worktree_id": "brisk-anvil-1111",
                },
                "signals": [{"evidence": "decrypted-identity", "machine": "work-laptop"}],
                "ambiguous_matches": [],
            },
            {
                "number": 2,
                "url": "https://github.com/example/widgets/pull/2",
                "title": "Ambiguous bare codename PR",
                "author": "alice",
                "head_ref": "pr/other",
                "head_sha": "b" * 40,
                "claimants": [],
                "candidates": [],
                "decrypted_owner": None,
                "signals": [],
                "ambiguous_matches": [{"evidence": "codename-ambiguous", "cell": "host-a/linux"}],
            },
            {
                "number": 3,
                "url": "https://github.com/example/widgets/pull/3",
                "title": "Other author PR",
                "author": "bob",
                "head_ref": "pr/bob",
                "head_sha": "c" * 40,
                "claimants": [],
                "candidates": [],
                "signals": [],
                "ambiguous_matches": [],
            },
        ],
    }
    full = attribution_cli.summarize_sweep(sweep_payload)
    assert full["summary"]["matched_count"] == 2
    assert full["summary"]["attributed_count"] == 1
    assert full["summary"]["unattributed_count"] == 1
    by_num = {p["number"]: p for p in full["prs"]}
    assert by_num[1]["resolved_owner"]["source"] == "decrypted-identity"
    assert by_num[1]["resolved_owner"]["machine"] == "work-laptop"
    assert by_num[2]["attributed"] is False
    assert by_num[2]["resolved_owner"] is None

    filtered_machine = attribution_cli.summarize_sweep(sweep_payload, owner_machine="work-laptop")
    assert [p["number"] for p in filtered_machine["prs"]] == [1]

    unattributed = attribution_cli.summarize_sweep(sweep_payload, unattributed_only=True)
    assert [p["number"] for p in unattributed["prs"]] == [2]


def test_cli_attribution_sweep_and_decode_delegate_to_explicit_worktrees_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[list[str]] = []
    fake_sweep = {
        "schema": attribution_cli.SWEEP_SCHEMA,
        "version": 1,
        "repo": "example/widgets",
        "complete": True,
        "provider": {"status": "ok"},
        "cells": [],
        "summary": {"author_filter": None},
        "prs": [],
    }

    def fake_run(argv: list[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        if argv[1] == "pr-sweep":
            return subprocess.CompletedProcess(argv, 0, json.dumps(fake_sweep), "")
        return subprocess.CompletedProcess(argv, 0, json.dumps({"worktree_id": "wt-1"}), "")

    monkeypatch.setattr(attribution_cli, "_run_peer", fake_run)
    wt_cmd = str((tmp_path / "agent-worktrees").resolve())

    args = cli.build_parser().parse_args([
        "attribution", "sweep", "--repo", "example/widgets",
        "--worktrees-command", wt_cmd, "--fleet", "--match-patch-id", "--json",
    ])
    assert args.handler(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["schema"] == attribution_cli.ATTR_SCHEMA
    assert calls[0][:3] == [wt_cmd, "pr-sweep", "example/widgets"]
    assert "--fleet" in calls[0] and "--match-patch-id" in calls[0]

    dec_args = cli.build_parser().parse_args([
        "attribution", "decode", "QVdJMQAAAA", "--worktrees-command", wt_cmd, "--json",
    ])
    assert dec_args.handler(dec_args) == 0
    dec_out = json.loads(capsys.readouterr().out)
    assert dec_out["worktree_id"] == "wt-1"
    assert calls[1] == [wt_cmd, "identity-github", "decode", "QVdJMQAAAA", "--json"]
