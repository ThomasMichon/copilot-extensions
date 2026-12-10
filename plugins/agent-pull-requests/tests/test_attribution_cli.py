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

    def fake_run(argv: list[str], *, timeout: float, **_k: Any) -> subprocess.CompletedProcess[str]:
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
        lambda argv, *, timeout, **_k: subprocess.CompletedProcess(argv, 0, json.dumps(payload), ""),
    )
    args = cli.build_parser().parse_args([
        "attribution", "sweep", "--repo", "example/widgets", "--worktrees-command", wt_cmd,
    ])
    assert args.handler(args) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out and "\r" not in out and "\u202e" not in out
    assert "\\x1b[2J\\rspoof\\u202ehidden" in out

    # Launch failure (OSError) -> clean JSON error, no traceback
    def fail_os(argv: list[str], *, timeout: float, **_k: Any) -> subprocess.CompletedProcess[str]:
        raise OSError("missing binary")

    monkeypatch.setattr(attribution_cli, "_run_peer", fail_os)
    args_j = cli.build_parser().parse_args([
        "attribution", "sweep", "--repo", "example/widgets", "--worktrees-command", wt_cmd, "--json",
    ])
    assert args_j.handler(args_j) == 1
    assert "missing binary" in json.loads(capsys.readouterr().out)["error"]

    # TimeoutExpired -> clean JSON error, no traceback
    def fail_timeout(argv: list[str], *, timeout: float, **_k: Any) -> subprocess.CompletedProcess[str]:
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
        lambda argv, *, timeout, **_k: subprocess.CompletedProcess(argv, 2, "", "unrecognized arguments: --match-patch-id"),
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


def test_real_agent_worktrees_parser_and_decode_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify attribution sweep and decode emit exact CLI arguments accepted by the
    landed agent-worktrees pr-sweep and identity-github parsers (Linux + Windows)."""
    import argparse
    import base64
    import contextlib
    import io

    root = Path(__file__).resolve().parents[3]
    wt_src = root / "plugins" / "agent-worktrees" / "src"
    if not wt_src.is_dir():
        pytest.skip("sibling plugins/agent-worktrees/src not present in standalone test layout")
    monkeypatch.syspath_prepend(str(wt_src))
    for source in (root / "libs").glob("*/src"):
        monkeypatch.syspath_prepend(str(source))

    from agent_worktrees import (
        config as aw_cfg,
        identity_github_cli,
        identity_marker,
        pr_sweep as aw_pr_sweep,
        pr_sweep_cli,
        pr_sweep_transport,
    )

    wt_cmd = str((tmp_path / "agent-worktrees").resolve())
    key = b"\x42" * 32
    key_file = tmp_path / "id.key"
    key_file.write_text(base64.b64encode(key).decode("ascii"), encoding="utf-8")
    monkeypatch.setenv(identity_marker.KEY_ENV_VAR, str(key_file))
    payload = identity_marker.build_identity_payload(
        worktree_id="brisk-anvil-1a2b", machine="work-box", project="widgets",
    )
    token = identity_marker.encrypt_identity_payload(payload, key=key)
    assert isinstance(token, str)

    # 1. Run attribution decode -> real identity_github_cli parser + AES-GCM decryption
    def run_real_decode(argv: list[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
        parser = argparse.ArgumentParser()
        sub = parser.add_subparsers(dest="command")
        identity_github_cli.add_parsers(sub)
        parsed = parser.parse_args(argv[1:])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = identity_github_cli.cmd_identity_github(parsed)
        return subprocess.CompletedProcess(argv, rc, buf.getvalue(), "")

    monkeypatch.setattr(attribution_cli, "_run_peer", run_real_decode)
    dec_args = cli.build_parser().parse_args([
        "attribution", "decode", token, "--worktrees-command", wt_cmd, "--json",
    ])
    assert dec_args.handler(dec_args) == 0
    dec_out = json.loads(capsys.readouterr().out)
    assert dec_out["machine"] == "work-box"
    assert dec_out["worktree_id"] == "brisk-anvil-1a2b"
    assert dec_out["project"] == "widgets"

    # 2. Run attribution sweep (--match-patch-id --author) -> real pr_sweep_cli parser + join
    conf = aw_cfg.Config(
        srcroot=str(tmp_path), machine="host-a", platform="linux", repo_name="widgets",
        repos={"widgets": aw_cfg.RepoConfig(anchor=str(tmp_path), worktree_root=str(tmp_path))},
    )
    monkeypatch.setattr(aw_cfg, "load_config", lambda: conf)
    monkeypatch.setattr(aw_pr_sweep, "provider_inventory", lambda repo, c: {
        "status": "ok", "complete": True, "authority": "github.com",
        "checked_utc": "2026-12-01T00:00:00Z",
        "prs": [{
            "number": 101, "url": "https://github.com/example/widgets/pull/101",
            "title": "Encrypted PR", "author": "alice", "head_sha": "c" * 40,
            "head_ref": "pr/enc-1a2b", "created_at": "2026-12-01T00:00:00Z",
            "source_attribution": {"codename": "brisk-anvil-1a2b", "has_enc": True, "enc": token},
        }],
    })
    monkeypatch.setattr(aw_pr_sweep, "collect_local", lambda repo, c, **_k: {
        "schema": aw_pr_sweep.SCHEMA, "version": 1, "repo": repo, "cell": "host-a/linux",
        "checked_utc": "2026-12-01T00:00:00Z", "roots": [], "claims": [], "errors": [],
    })
    monkeypatch.setattr(pr_sweep_transport, "targets", lambda c, fleet: [
        {"cell": "host-a/linux", "local": True, "available": True, "shell": "", "alias": ""},
    ])

    def run_real_sweep(argv: list[str], *, timeout: float, **_k: Any) -> subprocess.CompletedProcess[str]:
        assert argv[1] == "pr-sweep"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = pr_sweep_cli.run_pr_sweep(argv[2:])
        return subprocess.CompletedProcess(argv, rc, buf.getvalue(), "")

    monkeypatch.setattr(attribution_cli, "_run_peer", run_real_sweep)
    sweep_args = cli.build_parser().parse_args([
        "attribution", "sweep", "--repo", "example/widgets",
        "--author", "alice", "--match-patch-id", "--worktrees-command", wt_cmd, "--json",
    ])
    assert sweep_args.handler(sweep_args) == 0
    sweep_out = json.loads(capsys.readouterr().out)
    assert sweep_out["complete"] is True
    assert sweep_out["summary"]["attributed_count"] == 1
    assert sweep_out["prs"][0]["resolved_owner"]["machine"] == "work-box"
    assert sweep_out["prs"][0]["resolved_owner"]["source"] == "decrypted-identity"


def test_powershell_launch_owned_cleanup_and_multibatch_sweep_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    import os
    import shutil
    import sys
    from agent_pull_requests import native_command

    # 1. Windows .ps1 launch wraps through pwsh via native_command.run_observation_command
    captured: list[tuple[list[str], float, str | None]] = []

    def fake_caller_owned(
        argv: list[str], *, timeout: float, input_text: str | None = None, **_k: Any,
    ) -> subprocess.CompletedProcess[str]:
        captured.append((list(argv), timeout, input_text))
        return subprocess.CompletedProcess(argv, 0, '{"machine":"win-box"}', "")

    with monkeypatch.context() as mp:
        mp.setattr(os, "name", "nt")
        mp.setattr(shutil, "which", lambda name: "C:/Program Files/PowerShell/7/pwsh.exe")
        mp.setattr(native_command, "run_caller_owned", fake_caller_owned)

        ps1_cmd = r"C:\tools\agent-worktrees.ps1"
        dec_args = cli.build_parser().parse_args([
            "attribution", "decode", "QVdJMQAAAA", "--worktrees-command", ps1_cmd, "--json",
        ])
        assert dec_args.handler(dec_args) == 0
        assert json.loads(capsys.readouterr().out)["machine"] == "win-box"
        assert captured and captured[0][0][0].endswith("pwsh.exe")
        assert "-EncodedCommand" in captured[0][0]
        stdin_payload = json.loads(captured[0][2] or "{}")
        assert stdin_payload["command"] == ps1_cmd
        assert stdin_payload["arguments"] == ["identity-github", "decode", "QVdJMQAAAA", "--json"]

        # Missing pwsh / batch shim (.cmd) -> clean structured JSON error, no traceback
        mp.setattr(shutil, "which", lambda name: None)
        assert dec_args.handler(dec_args) == 1
        assert "PowerShell 7.3" in json.loads(capsys.readouterr().err)["error"]

    # 2. Delayed caller-owned cleanup (NativeCommandUnavailable) -> clean JSON error
    def fail_cleanup(argv: list[str], *, timeout: float, **_k: Any) -> subprocess.CompletedProcess[str]:
        raise native_command.NativeCommandUnavailable("native read cleanup was delayed")

    monkeypatch.setattr(native_command, "run_observation_command", fail_cleanup)
    wt_cmd = str((tmp_path / "agent-worktrees").resolve())
    sweep_args = cli.build_parser().parse_args([
        "attribution", "sweep", "--repo", "example/widgets", "--worktrees-command", wt_cmd, "--json",
    ])
    assert sweep_args.handler(sweep_args) == 1
    assert "cleanup was delayed" in json.loads(capsys.readouterr().out)["error"]
    dec_args_local = cli.build_parser().parse_args([
        "attribution", "decode", "QVdJMQAAAA", "--worktrees-command", wt_cmd, "--json",
    ])
    assert dec_args_local.handler(dec_args_local) == 1
    assert "cleanup was delayed" in json.loads(capsys.readouterr().err)["error"]

    # 3. Multi-batch fleet budget: 9 cells with --timeout 100 needs 2 batches -> >= 260s
    cmd_file = tmp_path / "commands.json"
    cmd_file.write_text(
        json.dumps({f"host-{i}/linux": {"command": wt_cmd, "project": "demo"} for i in range(9)}),
        encoding="utf-8",
    )
    seen_timeouts: list[float] = []

    def capture_sweep(argv: list[str], *, timeout: float, **_k: Any) -> subprocess.CompletedProcess[str]:
        seen_timeouts.append(timeout)
        return subprocess.CompletedProcess(
            argv, 0,
            json.dumps({
                "schema": attribution_cli.SWEEP_SCHEMA, "version": 1, "repo": "example/widgets",
                "complete": True, "provider": {"status": "ok"}, "cells": [], "summary": {}, "prs": [],
            }),
            "",
        )

    monkeypatch.setattr(attribution_cli, "_run_peer", capture_sweep)
    batch_args = cli.build_parser().parse_args([
        "attribution", "sweep", "--repo", "example/widgets", "--fleet",
        "--commands", str(cmd_file), "--timeout", "100", "--worktrees-command", wt_cmd, "--json",
    ])
    assert batch_args.handler(batch_args) == 0
    capsys.readouterr()
    assert seen_timeouts[-1] == 260.0

    # Explicit --overall-timeout overrides default; non-positive fails with exit 2
    override_args = cli.build_parser().parse_args([
        "attribution", "sweep", "--repo", "example/widgets", "--fleet",
        "--timeout", "100", "--overall-timeout", "420", "--worktrees-command", wt_cmd, "--json",
    ])
    assert override_args.handler(override_args) == 0
    capsys.readouterr()
    assert seen_timeouts[-1] == 420.0

    bad_overall = cli.build_parser().parse_args([
        "attribution", "sweep", "--repo", "example/widgets",
        "--overall-timeout", "0", "--worktrees-command", wt_cmd,
    ])
    assert bad_overall.handler(bad_overall) == 2
    assert "--overall-timeout" in capsys.readouterr().err

    # 4. BOM-prefixed commands JSON with 35 cells -> 5 batches (5 * 100 + 60 = 560.0s, not 4-batch fallback)
    bom_file = tmp_path / "bom-commands.json"
    bom_file.write_text(
        json.dumps({f"host-{i}/linux": {"command": wt_cmd, "project": "demo"} for i in range(35)}),
        encoding="utf-8-sig",
    )
    bom_args = cli.build_parser().parse_args([
        "attribution", "sweep", "--repo", "example/widgets", "--fleet",
        "--commands", str(bom_file), "--timeout", "100", "--worktrees-command", wt_cmd, "--json",
    ])
    assert bom_args.handler(bom_args) == 0
    capsys.readouterr()
    assert seen_timeouts[-1] == 560.0

    # 5. Managed invocation uses same-cell peer prefix instead of stale --worktrees-command hint
    from agent_pull_requests.watch_invocation import WatchInvocation

    managed_prefix = [sys.executable, "-I", "managed-peer.py"]
    managed_calls: list[list[str]] = []

    def capture_managed(argv: list[str], *, timeout: float, **_k: Any) -> subprocess.CompletedProcess[str]:
        managed_calls.append(list(argv))
        if "identity-github" in argv:
            return subprocess.CompletedProcess(argv, 0, '{"machine":"managed-box"}', "")
        return subprocess.CompletedProcess(
            argv, 0,
            json.dumps({
                "schema": attribution_cli.SWEEP_SCHEMA, "version": 1, "repo": "example/widgets",
                "complete": True, "provider": {"status": "ok"}, "cells": [], "summary": {}, "prs": [],
            }),
            "",
        )

    monkeypatch.setattr(WatchInvocation, "capture", lambda **k: object())
    monkeypatch.setattr(cli, "_agent_worktrees_prefix", lambda: managed_prefix)
    monkeypatch.setattr(attribution_cli, "_run_peer", capture_managed)

    stale_hint = str((tmp_path / "stale-hint-does-not-exist").resolve())
    assert cli.main([
        "attribution", "sweep", "--repo", "example/widgets",
        "--worktrees-command", stale_hint, "--json",
    ]) == 0
    capsys.readouterr()
    assert managed_calls[0][:3] == managed_prefix
    assert stale_hint not in managed_calls[0]

    assert cli.main([
        "attribution", "decode", "QVdJMQAAAA",
        "--worktrees-command", stale_hint, "--json",
    ]) == 0
    assert json.loads(capsys.readouterr().out)["machine"] == "managed-box"
    assert managed_calls[1][:3] == managed_prefix
    assert stale_hint not in managed_calls[1]


def test_large_fleet_sweep_output_over_1mib_succeeds_with_configurable_capture_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Fleet pr-sweep responses carrying thousands of cell roots/claims exceed 1 MiB;
    attribution sweep must configure run_observation_command with >1 MiB capture."""
    import sys
    from agent_procutil.owned_process import run_caller_owned as real_run
    from agent_pull_requests import native_command

    # Build a real > 1.2 MiB JSON payload emitted by a real child Python process
    large_payload = {
        "schema": attribution_cli.SWEEP_SCHEMA, "version": 1, "repo": "example/widgets",
        "complete": True, "provider": {"status": "ok"},
        "cells": [{
            "cell": "host-a/linux", "status": "ok",
            "observation": {
                "roots": [
                    {"project": "widgets", "worktree_id": f"wt-{i:04d}", "codename": "brisk-anvil", "status": "active", "pad": "x" * 200}
                    for i in range(4500)
                ],
                "claims": [], "errors": [],
            },
        }],
        "summary": {},
        "prs": [{
            "number": 77, "url": "https://github.com/example/widgets/pull/77",
            "title": "Large fleet PR", "author": "alice", "claimants": [], "candidates": [],
            "signals": [{"evidence": "decrypted-identity", "machine": "work-box", "worktree_id": "wt-0001"}],
            "ambiguous_matches": [], "attributed": True,
        }],
    }
    raw_json = json.dumps(large_payload)
    assert len(raw_json.encode("utf-8")) > 1_048_576
    payload_file = tmp_path / "large-sweep.json"
    payload_file.write_text(raw_json, encoding="utf-8")

    # Exercise the REAL native_command.run_observation_command -> run_caller_owned path!
    seen_limits: list[int] = []

    def spy_caller_owned(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_limits.append(int(kwargs.get("max_stdout_bytes", 0)))
        return real_run(
            [sys.executable, "-c", f"from pathlib import Path; print(Path({str(payload_file)!r}).read_text(encoding='utf-8'))"],
            **kwargs,
        )

    monkeypatch.setattr(native_command, "run_caller_owned", spy_caller_owned)
    wt_cmd = str((tmp_path / "agent-worktrees").resolve())
    args = cli.build_parser().parse_args([
        "attribution", "sweep", "--repo", "example/widgets",
        "--worktrees-command", wt_cmd, "--json",
    ])
    assert args.handler(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["summary"]["attributed_count"] == 1
    assert out["prs"][0]["resolved_owner"]["machine"] == "work-box"
    assert seen_limits[-1] == attribution_cli._DEFAULT_SWEEP_MAX_STDOUT_BYTES

    # Explicit --max-output-bytes passes through; non-positive fails cleanly with exit 2
    args_custom = cli.build_parser().parse_args([
        "attribution", "sweep", "--repo", "example/widgets",
        "--max-output-bytes", str(4 * 1024 * 1024),
        "--worktrees-command", wt_cmd, "--json",
    ])
    assert args_custom.handler(args_custom) == 0
    capsys.readouterr()
    assert seen_limits[-1] == 4 * 1024 * 1024

    args_bad = cli.build_parser().parse_args([
        "attribution", "sweep", "--repo", "example/widgets",
        "--max-output-bytes", "0", "--worktrees-command", wt_cmd,
    ])
    assert args_bad.handler(args_bad) == 2
    assert "--max-output-bytes" in capsys.readouterr().err
