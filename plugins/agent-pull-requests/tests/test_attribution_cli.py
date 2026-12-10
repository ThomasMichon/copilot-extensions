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


def test_tracked_candidate_outranks_workflow_signal_and_matches_owner_machine() -> None:
    sweep_payload: dict[str, Any] = {
        "schema": attribution_cli.SWEEP_SCHEMA,
        "version": 1,
        "repo": "example/widgets",
        "complete": True,
        "provider": {"status": "ok"},
        "cells": [{"cell": "host-a/linux", "status": "ok"}],
        "summary": {"author_filter": None},
        "prs": [{
            "number": 10,
            "url": "https://github.com/example/widgets/pull/10",
            "title": "Tracked PR with workflow marker",
            "author": "alice",
            "claimants": [],
            "candidates": [{"cell": "host-a/linux", "machine": "host-a", "project": "widgets", "worktree_id": "wt-10"}],
            "signals": [{"evidence": "workflow-automation", "workflow": "sync-bot"}],
            "ambiguous_matches": [],
            "attributed": True,
        }],
    }
    res = attribution_cli.summarize_sweep(sweep_payload, owner_machine="host-a")
    assert len(res["prs"]) == 1
    assert res["prs"][0]["resolved_owner"]["source"] == "tracked-candidate"
    assert res["prs"][0]["resolved_owner"]["worktree_id"] == "wt-10"


def test_legacy_peer_without_signals_is_marked_incomplete_and_peer_errors_are_preserved() -> None:
    legacy_payload: dict[str, Any] = {
        "schema": attribution_cli.SWEEP_SCHEMA,
        "version": 1,
        "repo": "example/widgets",
        "complete": True,
        "provider": {"status": "ok"},
        "cells": [],
        "summary": {"author_filter": None},
        "prs": [{
            "number": 5, "url": "https://github.com/example/widgets/pull/5",
            "title": "Legacy row", "author": "alice", "claimants": [], "candidates": [],
        }],
    }
    legacy_res = attribution_cli.summarize_sweep(legacy_payload)
    assert legacy_res["complete"] is False
    assert legacy_res["legacy_peer_signals_unavailable"] is True

    error_payload = {"schema": attribution_cli.SWEEP_SCHEMA, "version": 1, "error": "bad config"}
    with pytest.raises(ValueError, match="bad config"):
        attribution_cli.summarize_sweep(error_payload)


def test_human_output_escapes_control_chars_and_handles_launch_timeout_and_unsupported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    wt_cmd = str((tmp_path / "agent-worktrees").resolve())
    spoof_title = "Safe\x1b[2J\rspoof\u202ehidden"
    payload = {
        "schema": attribution_cli.SWEEP_SCHEMA, "version": 1, "repo": "example/widgets",
        "complete": True, "provider": {"status": "ok"}, "cells": [], "summary": {},
        "prs": [{
            "number": 9, "url": "https://github.com/example/widgets/pull/9",
            "title": spoof_title, "author": "alice", "claimants": [], "candidates": [],
            "signals": [], "ambiguous_matches": [], "attributed": False,
        }],
    }
    monkeypatch.setattr(
        attribution_cli, "_run_peer",
        lambda argv, *, timeout: subprocess.CompletedProcess(argv, 0, json.dumps(payload), ""),
    )
    args = cli.build_parser().parse_args([
        "attribution", "sweep", "--repo", "example/widgets", "--worktrees-command", wt_cmd,
    ])
    assert args.handler(args) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out and "\r" not in out and "\u202e" not in out
    assert "\\x1b[2J\\rspoof\\u202ehidden" in out

    # Launch failure (OSError) -> clean JSON error, no traceback
    def fail_os(argv: list[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
        raise OSError("missing binary")

    monkeypatch.setattr(attribution_cli, "_run_peer", fail_os)
    args_j = cli.build_parser().parse_args([
        "attribution", "sweep", "--repo", "example/widgets", "--worktrees-command", wt_cmd, "--json",
    ])
    assert args_j.handler(args_j) == 1
    assert "missing binary" in json.loads(capsys.readouterr().out)["error"]

    # TimeoutExpired -> clean JSON error, no traceback
    def fail_timeout(argv: list[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(attribution_cli, "_run_peer", fail_timeout)
    dec_args = cli.build_parser().parse_args([
        "attribution", "decode", "QVdJMQAAAA", "--worktrees-command", wt_cmd, "--json",
    ])
    assert dec_args.handler(dec_args) == 1
    assert "timed out" in json.loads(capsys.readouterr().err)["error"]

    # Unsupported --match-patch-id and unsupported identity-github return exit 2 + unsupported: true
    monkeypatch.setattr(
        attribution_cli, "_run_peer",
        lambda argv, *, timeout: subprocess.CompletedProcess(argv, 2, "", "unrecognized arguments: --match-patch-id"),
    )
    args_mp = cli.build_parser().parse_args([
        "attribution", "sweep", "--repo", "example/widgets", "--worktrees-command", wt_cmd,
        "--match-patch-id", "--json",
    ])
    assert args_mp.handler(args_mp) == 2
    assert json.loads(capsys.readouterr().out)["unsupported"] is True

    monkeypatch.setattr(
        attribution_cli, "_run_peer",
        lambda argv, *, timeout: subprocess.CompletedProcess(argv, 2, "", "invalid choice: 'identity-github'"),
    )
    assert dec_args.handler(dec_args) == 2
    assert json.loads(capsys.readouterr().err)["unsupported"] is True
