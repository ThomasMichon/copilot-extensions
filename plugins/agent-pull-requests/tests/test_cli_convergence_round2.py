"""Regression coverage for Wave 4C Round 2 review findings."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests import __main__ as cli
from agent_pull_requests import cli_convergence, native_author, native_cli, native_feedback
from agent_pull_requests.cli_idempotency import IdempotencyLedger, _release_token_lock
from agent_pull_requests.watch_contract import PRSnapshot


def _fake_aw(tmp_path: Path) -> Path:
    aw = tmp_path / "agent-worktrees"
    aw.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    aw.chmod(0o755)
    return aw


def test_fences_query_urls_allow_mentions_dry_run_and_killswitch_dry_run_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("AGENT_HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    aw = _fake_aw(tmp_path)

    # 1. Four-backtick fence containing nested triple-backtick example with `@alice` AND
    #    URL query/fragment strings (`?user=@alice#tab=@bob`) remain untouched:
    doc = (
        "Outside @reviewer and https://example.invalid/path?user=@alice&cc=@bob#sec-@carol\n"
        "````markdown\n"
        "```python\n"
        "# @alice inside nested fence\n"
        "```\n"
        "````\n"
        "After @dave"
    )
    san = cli_convergence.sanitize_outbound_mentions(doc)
    assert "Outside `@reviewer`" in san
    assert "https://example.invalid/path?user=@alice&cc=@bob#sec-@carol" in san
    assert "# @alice inside nested fence" in san
    assert "After `@dave`" in san

    # 2. `create --allow-mentions --dry-run` preserves bare `@alice` in preview title:
    monkeypatch.setattr(cli, "_resolve_claimant_worktree_id", lambda **_k: "wt-1")
    rc = cli.main(
        [
            "create",
            "--repo",
            "owner/demo-repo",
            "--head",
            "feat/x",
            "--title",
            "Notify @alice",
            "--allow-mentions",
            "--dry-run",
            "--json",
        ]
    )
    assert rc == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["steps"][0]["title"] == "Notify @alice"

    # 3. `push --dry-run` emits DryRunPlan without invoking `native_author.run`:
    monkeypatch.setattr(
        native_author,
        "run",
        lambda *_a, **_k: pytest.fail("push --dry-run must not dispatch native_author.run"),
    )
    rc_push = cli.main(
        [
            "push",
            "--repo",
            "owner/demo-repo",
            "--worktrees-command",
            str(aw),
            "--workspace",
            str(tmp_path),
            "--head",
            "feat/x",
            "--expected-head",
            "a" * 40,
            "--dry-run",
            "--json",
        ]
    )
    assert rc_push == 0
    push_plan = json.loads(capsys.readouterr().out)
    assert push_plan["dry_run"] is True
    assert push_plan["steps"][0]["step"] == "pr-push"

    # 4. Tripping KillSwitch refuses `create --dry-run` on BOTH GitHub and native paths
    #    without dispatching any real mutation:
    monkeypatch.setenv("CE_KILLSWITCH", cli_convergence.AGENT_PR_CONVERGENCE_GUID)
    monkeypatch.setattr(
        cli, "_github_create", lambda *_a, **_k: pytest.fail("must not mutate GitHub")
    )
    monkeypatch.setattr(
        native_cli, "run_command", lambda *_a, **_k: pytest.fail("must not mutate native")
    )
    assert (
        cli.main(
            [
                "create",
                "--repo",
                "owner/demo-repo",
                "--head",
                "feat/x",
                "--title",
                "T",
                "--dry-run",
                "--json",
            ]
        )
        == 2
    )
    capsys.readouterr()
    assert (
        cli.main(
            [
                "create",
                "--repo",
                "owner/demo-repo",
                "--head",
                "feat/x",
                "--title",
                "T",
                "--worktrees-command",
                str(aw),
                "--dry-run",
                "--json",
            ]
        )
        == 2
    )
    capsys.readouterr()


def test_concurrent_key_locking_body_file_sanitization_checks_pagination_and_native_jsonl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("AGENT_HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    aw = _fake_aw(tmp_path)

    # 1. Concurrent `IdempotencyLedger.acquire_or_wait` serializes callers so only ONE
    #    dispatches to the provider and the second replays the completed receipt:
    ledger = IdempotencyLedger(db_path=tmp_path / "idem.sqlite3")
    entered = threading.Event()
    proceed = threading.Event()
    provider_calls = 0
    outcomes: list[tuple[str, dict[str, Any] | None]] = []

    def _worker() -> None:
        nonlocal provider_calls
        tok, rep = ledger.acquire_or_wait("create:github:owner/demo", "k-race", "hash1")
        if rep is not None:
            outcomes.append(("replayed", rep))
            return
        provider_calls += 1
        entered.set()
        proceed.wait(timeout=5.0)
        ledger.complete(
            "create:github:owner/demo",
            "k-race",
            tok,
            {
                "repo": "owner/demo",
                "number": 55,
                "url": "https://example.invalid/55",
                "created": True,
            },
        )
        outcomes.append(("executed", {"number": 55}))

    t1 = threading.Thread(target=_worker)
    t2 = threading.Thread(target=_worker)
    t1.start()
    assert entered.wait(timeout=5.0)
    t2.start()
    # Conflicting parameter hash while in-flight (`pending`) fails immediately:
    with pytest.raises(ValueError, match="different parameters"):
        ledger.acquire_or_wait("create:github:owner/demo", "k-race", "hash-conflict")
    proceed.set()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert provider_calls == 1
    assert sorted(kind for kind, _ in outcomes) == ["executed", "replayed"]

    # 2. Native `create --body-file` and `comment --body-file` neutralize bare `@mentions`
    #    via a temporary file (keeping file-based transport) and native `--key` replays:
    body_md = tmp_path / "body.md"
    body_md.write_text("Hello @alice from file!\n", encoding="utf-8")
    seen_native_files: list[tuple[str, str]] = []

    def fake_native_run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        bf_arg = next((a for a in argv if a.startswith("--body-file=")), "")
        bf_path = bf_arg.removeprefix("--body-file=")
        seen_native_files.append((bf_path, Path(bf_path).read_text(encoding="utf-8")))
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout=json.dumps(
                {
                    "repo": "owner/demo-repo",
                    "number": 77,
                    "pr_opened": True,
                    "url": "https://example.invalid/pull/77",
                }
            ),
            stderr="",
        )

    monkeypatch.setattr(
        native_author,
        "run_command",
        lambda argv, **_k: subprocess.CompletedProcess(
            argv,
            0,
            stdout=json.dumps(
                {
                    "schema": "agent-worktrees.pr-author-capabilities",
                    "version": 1,
                    "repo": "owner/demo-repo",
                    "provider": "github",
                    "api_base": "https://api.github.example",
                    "operations": {
                        "qualified-create": True,
                        "worker-policy-config": True,
                    },
                }
            ),
            stderr="",
        ),
    )
    monkeypatch.setattr(native_author, "create_options", lambda *_a, **_k: [])
    monkeypatch.setattr(native_cli, "run_command", fake_native_run)
    for _attempt in range(2):
        rc_nc = cli.main(
            [
                "create",
                "--repo",
                "owner/demo-repo",
                "--head",
                "feat/native",
                "--title",
                "Hi @bob",
                "--body-file",
                str(body_md),
                "--worktrees-command",
                str(aw),
                "--key",
                "native-k1",
                "--json",
            ]
        )
        assert rc_nc == 0
    second_out = json.loads(capsys.readouterr().out.splitlines()[-1] if False else "{}")
    del second_out
    capsys.readouterr()
    assert len(seen_native_files) == 1
    assert seen_native_files[0][0] != str(body_md)
    assert seen_native_files[0][1] == "Hello `@alice` from file!\n"
    assert not Path(seen_native_files[0][0]).exists()

    seen_feedback_text: list[str] = []

    def fake_feedback_run(eff_args: Any, _launch: list[str]) -> tuple[int, dict[str, Any]]:
        seen_feedback_text.append(Path(eff_args.body_file).read_text(encoding="utf-8"))
        return 0, {"repo": eff_args.repo, "number": eff_args.number, "ok": True}

    monkeypatch.setattr(native_feedback, "run", fake_feedback_run)
    assert (
        cli.main(
            [
                "comment",
                "--repo",
                "owner/demo-repo",
                "--number",
                "77",
                "--expected-head",
                "a" * 40,
                "--operation-id",
                "op-1",
                "--body-file",
                str(body_md),
                "--worktrees-command",
                str(aw),
                "--json",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert seen_feedback_text == ["Hello `@alice` from file!\n"]

    # 3. `checks` paginates past page 1 (`hasNextPage: True` -> `endCursor`):
    seen_cursors: list[str | None] = []

    def fake_checks_gh(_repo: str, gh_args: list[str]) -> dict[str, Any]:
        cur = next(
            (a.removeprefix("cursor=") for a in gh_args if a.startswith("cursor=")),
            None,
        )
        seen_cursors.append(cur)
        if cur is None:
            return {
                "data": {
                    "repository": {
                        "pullRequest": {
                            "headRefOid": "d" * 40,
                            "commits": {
                                "nodes": [
                                    {
                                        "commit": {
                                            "statusCheckRollup": {
                                                "state": "SUCCESS",
                                                "contexts": {
                                                    "pageInfo": {
                                                        "hasNextPage": True,
                                                        "endCursor": "cur-p2",
                                                    },
                                                    "nodes": [
                                                        {
                                                            "__typename": "CheckRun",
                                                            "name": "c1",
                                                            "status": "COMPLETED",
                                                            "conclusion": "SUCCESS",
                                                            "detailsUrl": "",
                                                        }
                                                    ],
                                                },
                                            }
                                        }
                                    }
                                ]
                            },
                        }
                    }
                }
            }
        return {
            "data": {
                "repository": {
                    "pullRequest": {
                        "headRefOid": "d" * 40,
                        "commits": {
                            "nodes": [
                                {
                                    "commit": {
                                        "statusCheckRollup": {
                                            "state": "SUCCESS",
                                            "contexts": {
                                                "pageInfo": {
                                                    "hasNextPage": False,
                                                    "endCursor": None,
                                                },
                                                "nodes": [
                                                    {
                                                        "__typename": "CheckRun",
                                                        "name": "c2",
                                                        "status": "COMPLETED",
                                                        "conclusion": "SUCCESS",
                                                        "detailsUrl": "",
                                                    }
                                                ],
                                            },
                                        }
                                    }
                                }
                            ]
                        },
                    }
                }
            }
        }

    monkeypatch.setattr(cli, "_run_agent_worktrees_gh", fake_checks_gh)
    assert (
        cli.main(["checks", "--repo", "owner/demo-repo", "--number", "77", "--format", "jsonl"])
        == 0
    )
    chk_lines = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert [r["name"] for r in chk_lines] == ["c1", "c2"]
    assert seen_cursors == [None, "cur-p2"]

    # 4. `status --worktrees-command ... --format jsonl` emits single-line NDJSON:
    monkeypatch.setattr(
        native_cli,
        "fetch_snapshot",
        lambda *_a, **_k: PRSnapshot(
            pr_state="open",
            merged=False,
            head_sha="e" * 40,
            mergeable="MERGEABLE",
            review_decision="APPROVED",
            checks_state="success",
            updated_at="2026-12-13T19:00:00Z",
            native_snapshot={"repo": "owner/demo-repo", "number": 77, "votes": ["approved"]},
        ),
    )
    assert (
        cli.main(
            [
                "status",
                "--repo",
                "owner/demo-repo",
                "--number",
                "77",
                "--worktrees-command",
                str(aw),
                "--format",
                "jsonl",
            ]
        )
        == 0
    )
    raw_native_jsonl = capsys.readouterr().out.strip().splitlines()
    assert len(raw_native_jsonl) == 1
    assert json.loads(raw_native_jsonl[0])["votes"] == ["approved"]


def test_round3_live_locks_uncertain_retention_owner_binding_and_markdown_spans(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "home3"
    home.mkdir()
    monkeypatch.setenv("AGENT_HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)

    # 1. Markdown-aware inline code spans: backslash-escaped backticks (`\`@alice\``) do NOT
    #    mask `@alice`, while valid multiline code spans (`code\nwith @bob`) stay intact:
    md_sample = (
        "Escaped ticks \\`@alice\\` must wrap, whereas `multiline code\n"
        "mentioning @bob and @org/team` stays literal, and plain @carol wraps.\n"
    )
    sanitized = cli_convergence.sanitize_outbound_mentions(md_sample)
    assert "\\``@alice`\\`" in sanitized
    assert "`multiline code\nmentioning @bob and @org/team`" in sanitized
    assert "`@carol`" in sanitized

    # 2. Unchanged `--body-file` (no bare mentions) forwards the exact original file path:
    clean_file = tmp_path / "no-mentions.md"
    clean_file.write_text("Plain prose without any mentions.\n", encoding="utf-8")
    ns_in = cli.build_parser().parse_args(
        [
            "create",
            "--repo",
            "owner/demo-repo",
            "--head",
            "h",
            "--title",
            "T",
            "--body-file",
            str(clean_file),
        ]
    )
    ns_out, cleanup = cli_convergence.prepare_sanitized_namespace(ns_in)
    assert cleanup == []
    assert ns_out.body_file == str(clean_file)

    # 3. Live caller reservation aged well past 120s is NEVER stolen while caller holds lock,
    #    and original caller can still record completion:
    db_path = tmp_path / "r3.sqlite3"
    ledger = IdempotencyLedger(db_path=db_path)
    tok1, rep1 = ledger.acquire_or_wait("create:github:owner/demo", "k-long", "fp-1")
    assert tok1 and rep1 is None
    ledger.mark_dispatched("create:github:owner/demo", "k-long", tok1)
    with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute(
            "UPDATE mutation_receipts SET recorded_at = ? WHERE idem_key = 'k-long'",
            (time.time() - 600.0,),
        )
        conn.commit()
    with pytest.raises(RuntimeError, match="still in progress"):
        ledger.acquire_or_wait(
            "create:github:owner/demo", "k-long", "fp-1", wait_timeout=0.12
        )
    ledger.complete(
        "create:github:owner/demo",
        "k-long",
        tok1,
        {"repo": "owner/demo", "number": 88, "url": "https://example.invalid/88", "created": True},
    )
    _, rep_after = ledger.acquire_or_wait("create:github:owner/demo", "k-long", "fp-1")
    assert rep_after is not None and rep_after["number"] == 88 and rep_after["replayed"] is True

    # 4. Crashed/abandoned `'dispatched'` reservation invokes `reconcile_fn` before redispatch:
    tok_crash, _ = ledger.acquire_or_wait("merge:github:owner/demo:9", "k-crash", "fp-c")
    ledger.mark_dispatched("merge:github:owner/demo:9", "k-crash", tok_crash)
    _release_token_lock(tok_crash)  # simulate process exit releasing OS lock
    reconcile_calls = 0

    def _reconcile_applied() -> tuple[str, dict[str, Any]]:
        nonlocal reconcile_calls
        reconcile_calls += 1
        return ("applied", {"repo": "owner/demo", "number": 9, "merged": True, "message": "ok"})

    _, rep_rec = ledger.acquire_or_wait(
        "merge:github:owner/demo:9",
        "k-crash",
        "fp-c",
        reconcile_fn=_reconcile_applied,  # type: ignore[arg-type]
    )
    assert reconcile_calls == 1
    assert rep_rec is not None and rep_rec["merged"] is True and rep_rec["replayed"] is True

    # 5. Uncertain native failure ("may have applied") retains `uncertain` reservation
    #    instead of deleting it:
    aw_a = tmp_path / "aw-owner-a"
    aw_a.write_text("#!/bin/sh\n# owner-a\n", encoding="utf-8")
    aw_b = tmp_path / "aw-owner-b"
    aw_b.write_text("#!/bin/sh\n# owner-b\n", encoding="utf-8")

    caps_calls: list[str] = []

    def fake_caps(argv: list[str], **_k: Any) -> subprocess.CompletedProcess[str]:
        caps_calls.append(argv[0])
        is_b = "aw-owner-b" in argv[0]
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout=json.dumps(
                {
                    "schema": "agent-worktrees.pr-author-capabilities",
                    "version": 1,
                    "repo": "owner/demo-repo",
                    "provider": "gitea" if is_b else "github",
                    "api_base": "https://gitea.example/api" if is_b else "https://gh.example",
                    "operations": {
                        "qualified-create": True,
                        "worker-policy-config": True,
                    },
                }
            ),
            stderr="",
        )

    monkeypatch.setattr(native_author, "run_command", fake_caps)

    def fail_timeout(_argv: list[str], **_k: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=["pr-create"], timeout=90.0)

    monkeypatch.setattr(native_cli, "run_command", fail_timeout)
    rc_unc = cli.main(
        [
            "create",
            "--repo",
            "owner/demo-repo",
            "--head",
            "feat/u",
            "--title",
            "Uncertain",
            "--worktrees-command",
            str(aw_a),
            "--key",
            "k-uncertain",
            "--json",
        ]
    )
    assert rc_unc == 1
    assert "may have applied" in json.loads(capsys.readouterr().out)["error"]
    # Second call with SAME key is refused because `uncertain` reservation was retained:
    mut_dispatches = 0

    def ok_native(argv: list[str], **_k: Any) -> subprocess.CompletedProcess[str]:
        nonlocal mut_dispatches
        mut_dispatches += 1
        num = 202 if "aw-owner-b" in argv[0] else 101
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout=json.dumps(
                {
                    "repo": "owner/demo-repo",
                    "number": num,
                    "pr_opened": True,
                    "url": f"https://example.invalid/pull/{num}",
                }
            ),
            stderr="",
        )

    monkeypatch.setattr(native_cli, "run_command", ok_native)
    rc_retry_unc = cli.main(
        [
            "create",
            "--repo",
            "owner/demo-repo",
            "--head",
            "feat/u",
            "--title",
            "Uncertain",
            "--worktrees-command",
            str(aw_a),
            "--key",
            "k-uncertain",
            "--json",
        ]
    )
    assert rc_retry_unc == 1
    retry_err = json.loads(capsys.readouterr().out)["error"]
    assert "Reconcile" in retry_err or "unconfirmed" in retry_err
    assert mut_dispatches == 0

    # 6. Native receipts bind to Worktrees owner/target identity AND reject unsupported flags
    #    or changed `--config` contents on replay:
    cfg1 = tmp_path / "policy.json"
    cfg1.write_text('{"policy": 1}\n', encoding="utf-8")
    assert (
        cli.main(
            [
                "create",
                "--repo",
                "owner/demo-repo",
                "--head",
                "feat/bound",
                "--title",
                "Bound",
                "--config",
                str(cfg1),
                "--worktrees-command",
                str(aw_a),
                "--key",
                "k-bound",
                "--json",
            ]
        )
        == 0
    )
    out_a = json.loads(capsys.readouterr().out)
    assert out_a["number"] == 101
    assert mut_dispatches == 1

    # Different `--worktrees-command` (`aw_b`) with SAME `--repo` and SAME `--key` contacts
    # `aw_b` and creates on `aw_b` instead of replaying `aw_a`'s receipt:
    assert (
        cli.main(
            [
                "create",
                "--repo",
                "owner/demo-repo",
                "--head",
                "feat/bound",
                "--title",
                "Bound",
                "--config",
                str(cfg1),
                "--worktrees-command",
                str(aw_b),
                "--key",
                "k-bound",
                "--json",
            ]
        )
        == 0
    )
    out_b = json.loads(capsys.readouterr().out)
    assert out_b["number"] == 202
    assert mut_dispatches == 2

    # Unsupported `--base` on native replay fails instead of returning cached success:
    rc_bad_base = cli.main(
        [
            "create",
            "--repo",
            "owner/demo-repo",
            "--head",
            "feat/bound",
            "--base",
            "main",
            "--title",
            "Bound",
            "--config",
            str(cfg1),
            "--worktrees-command",
            str(aw_a),
            "--key",
            "k-bound",
            "--json",
        ]
    )
    assert rc_bad_base == 1
    assert "--base is not supported" in json.loads(capsys.readouterr().out)["error"]

    # Mutating `--config` file contents on the SAME owner/target is rejected as conflicting
    # policy parameters rather than returning cached success:
    cfg1.write_text('{"policy": 2}\n', encoding="utf-8")
    rc_changed_cfg = cli.main(
        [
            "create",
            "--repo",
            "owner/demo-repo",
            "--head",
            "feat/bound",
            "--title",
            "Bound",
            "--config",
            str(cfg1),
            "--worktrees-command",
            str(aw_a),
            "--key",
            "k-bound",
            "--json",
        ]
    )
    assert rc_changed_cfg == 1
    assert "different parameters" in json.loads(capsys.readouterr().out)["error"]
    assert mut_dispatches == 2

    # Also test native `merge --key` rejecting `--squash` / `--auto` / `--delete-branch` on replay:
    monkeypatch.setattr(
        native_cli,
        "run_command",
        lambda argv, **_k: subprocess.CompletedProcess(
            argv,
            0,
            stdout=json.dumps({"repo": "owner/demo-repo", "pr": 101, "merged": True}),
            stderr="",
        ),
    )
    assert (
        cli.main(
            [
                "merge",
                "--repo",
                "owner/demo-repo",
                "--number",
                "101",
                "--worktrees-command",
                str(aw_a),
                "--key",
                "k-merge-bound",
                "--json",
            ]
        )
        == 0
    )
    capsys.readouterr()
    for bad_flag in ("--squash", "--auto", "--delete-branch"):
        rc_bad_m = cli.main(
            [
                "merge",
                "--repo",
                "owner/demo-repo",
                "--number",
                "101",
                bad_flag,
                "--worktrees-command",
                str(aw_a),
                "--key",
                "k-merge-bound",
                "--json",
            ]
        )
        assert rc_bad_m == 1
        assert "not supported" in json.loads(capsys.readouterr().out)["error"]


def test_round4_persistent_locks_closed_reconcile_attempt_correlation_and_code_comments(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "home4"
    home.mkdir()
    monkeypatch.setenv("AGENT_HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)

    # 1. Code-span context is preserved across `<!-- ... -->` substrings:
    span_with_comment = "`prefix <!-- note --> @alice`"
    assert cli_convergence.sanitize_outbound_mentions(span_with_comment) == span_with_comment
    adjacent_after_comment = "`prefix <!-- note --> `@alice"
    assert (
        cli_convergence.sanitize_outbound_mentions(adjacent_after_comment)
        == "`prefix <!-- note --> ` `@alice`"
    )

    # 2. Per-key lock files remain persistent on disk across release_not_attempted and complete:
    db_path = tmp_path / "r4.sqlite3"
    ledger = IdempotencyLedger(db_path=db_path)
    tok_a, _ = ledger.acquire_or_wait("create:github:owner/r", "k-persist", "fp-a")
    _, lock_file = ledger._lock_identity("create:github:owner/r", "k-persist")
    assert lock_file.is_file()
    ledger.release_not_attempted("create:github:owner/r", "k-persist", tok_a)
    assert lock_file.is_file()
    tok_b, _ = ledger.acquire_or_wait("create:github:owner/r", "k-persist", "fp-a")
    ledger.complete(
        "create:github:owner/r",
        "k-persist",
        tok_b,
        {"repo": "owner/r", "number": 1, "url": "https://example.invalid/1", "created": True},
    )
    assert lock_file.is_file()

    # 3. GitHub create reconciliation:
    #    (a) Ignores historical MERGED PR (#12) captured in pre-dispatch baseline when a new
    #        create fails before writing, allowing the retry to create PR #51!
    #    (b) Matches a newly created PR (#50) even if it was CLOSED before the retry,
    #        replaying #50 instead of creating a duplicate!
    monkeypatch.setattr(cli, "_resolve_claimant_worktree_id", lambda **_k: "wt-r4")
    monkeypatch.setattr(cli, "_journal_pr_claim", lambda *_a, **_k: None)

    remote_prs: list[dict[str, Any]] = [
        {
            "number": 12,
            "url": "https://github.com/owner/demo-repo/pull/12",
            "title": "New Feature",
            "body": "Body text",
            "isDraft": False,
            "headRefName": "feat/reuse",
            "baseRefName": "main",
            "state": "MERGED",
            "createdAt": "2026-12-01T00:00:00Z",
        }
    ]

    def fake_gh(_repo: str, _gh_args: list[str], **_kw: Any) -> dict[str, Any]:
        return {"data": {"repository": {"pullRequests": {"nodes": list(remote_prs)}}}}

    monkeypatch.setattr(cli, "_run_agent_worktrees_gh", fake_gh)

    create_invocations = 0

    def fail_before_write(*_a: Any) -> dict[str, Any]:
        nonlocal create_invocations
        create_invocations += 1
        raise RuntimeError("transient connection failure before write")

    monkeypatch.setattr(cli, "_github_create", fail_before_write)
    assert (
        cli.main(
            [
                "create",
                "--repo",
                "owner/demo-repo",
                "--head",
                "feat/reuse",
                "--title",
                "New Feature",
                "--body",
                "Body text",
                "--key",
                "k-hist-branch",
                "--json",
            ]
        )
        == 1
    )
    capsys.readouterr()

    def succeed_create(
        repo: str, head: str, base: str | None, title: str, _body: str, draft: bool
    ) -> dict[str, Any]:
        nonlocal create_invocations
        create_invocations += 1
        return {
            "repo": repo,
            "number": 51,
            "url": "https://github.com/owner/demo-repo/pull/51",
            "title": title,
            "head": head,
            "base": base,
            "isDraft": draft,
        }

    monkeypatch.setattr(cli, "_github_create", succeed_create)
    assert (
        cli.main(
            [
                "create",
                "--repo",
                "owner/demo-repo",
                "--head",
                "feat/reuse",
                "--title",
                "New Feature",
                "--body",
                "Body text",
                "--key",
                "k-hist-branch",
                "--json",
            ]
        )
        == 0
    )
    created_51 = json.loads(capsys.readouterr().out)
    assert created_51["number"] == 51
    assert create_invocations == 2

    # Case (b): Create succeeds on GitHub (#50), response is lost, and #50 is CLOSED before retry:
    def create_then_lose_response(
        _repo: str, head: str, base: str | None, title: str, body: str, draft: bool
    ) -> dict[str, Any]:
        nonlocal create_invocations
        create_invocations += 1
        remote_prs.insert(
            0,
            {
                "number": 50,
                "url": "https://github.com/owner/demo-repo/pull/50",
                "title": title,
                "body": body,
                "isDraft": draft,
                "headRefName": head,
                "baseRefName": base or "main",
                "state": "CLOSED",
                "createdAt": "2026-12-13T20:30:00Z",
            },
        )
        raise RuntimeError("socket closed after server committed PR #50")

    monkeypatch.setattr(cli, "_github_create", create_then_lose_response)
    assert (
        cli.main(
            [
                "create",
                "--repo",
                "owner/demo-repo",
                "--head",
                "feat/reuse",
                "--title",
                "Lost Response PR",
                "--body",
                "Closed before retry",
                "--key",
                "k-closed-reconcile",
                "--json",
            ]
        )
        == 1
    )
    capsys.readouterr()

    monkeypatch.setattr(
        cli, "_github_create", lambda *_a: pytest.fail("must reconcile #50, not duplicate")
    )
    assert (
        cli.main(
            [
                "create",
                "--repo",
                "owner/demo-repo",
                "--head",
                "feat/reuse",
                "--title",
                "Lost Response PR",
                "--body",
                "Closed before retry",
                "--key",
                "k-closed-reconcile",
                "--json",
            ]
        )
        == 0
    )
    replayed_50 = json.loads(capsys.readouterr().out)
    assert replayed_50["number"] == 50
    assert replayed_50["state"] == "closed"
    assert replayed_50["replayed"] is True
    assert replayed_50["created"] is False

    # 4. Worktrees runtime upgrade (new slot path + changed launcher bytes, same logical
    #    owner + target metadata) preserves `--key` replay and conflict rejection:
    slot_v1 = tmp_path / "slots" / "0.26.0" / "agent-worktrees"
    slot_v2 = tmp_path / "slots" / "0.26.1" / "agent-worktrees"
    slot_v1.parent.mkdir(parents=True)
    slot_v2.parent.mkdir(parents=True)
    slot_v1.write_text("#!/bin/sh\n# v0.26.0 launcher\n", encoding="utf-8")
    slot_v2.write_text("#!/bin/sh\n# v0.26.1 upgraded launcher bytes\n", encoding="utf-8")

    monkeypatch.setattr(
        native_author,
        "run_command",
        lambda argv, **_k: subprocess.CompletedProcess(
            argv,
            0,
            stdout=json.dumps(
                {
                    "schema": "agent-worktrees.pr-author-capabilities",
                    "version": 1,
                    "repo": "owner/demo-repo",
                    "provider": "github",
                    "api_base": "https://api.github.example",
                    "operations": {"qualified-create": True},
                }
            ),
            stderr="",
        ),
    )
    upgrade_dispatches = 0

    def run_native_v(argv: list[str], **_k: Any) -> subprocess.CompletedProcess[str]:
        nonlocal upgrade_dispatches
        upgrade_dispatches += 1
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout=json.dumps(
                {
                    "repo": "owner/demo-repo",
                    "number": 303,
                    "pr_opened": True,
                    "url": "https://example.invalid/pull/303",
                }
            ),
            stderr="",
        )

    monkeypatch.setattr(native_cli, "run_command", run_native_v)
    assert (
        cli.main(
            [
                "create",
                "--repo",
                "owner/demo-repo",
                "--head",
                "feat/upgrade",
                "--title",
                "Across Upgrade",
                "--worktrees-command",
                str(slot_v1),
                "--key",
                "k-slot-upgrade",
                "--json",
            ]
        )
        == 0
    )
    first_303 = json.loads(capsys.readouterr().out)
    assert first_303["number"] == 303
    assert upgrade_dispatches == 1

    # Retry via upgraded `slot_v2` with identical parameters replays cached #303:
    assert (
        cli.main(
            [
                "create",
                "--repo",
                "owner/demo-repo",
                "--head",
                "feat/upgrade",
                "--title",
                "Across Upgrade",
                "--worktrees-command",
                str(slot_v2),
                "--key",
                "k-slot-upgrade",
                "--json",
            ]
        )
        == 0
    )
    rep_303 = json.loads(capsys.readouterr().out)
    assert rep_303["number"] == 303
    assert rep_303["replayed"] is True
    assert rep_303["created"] is False
    assert upgrade_dispatches == 1

    # Retry via upgraded `slot_v2` with conflicting title is rejected:
    rc_upg_conflict = cli.main(
        [
            "create",
            "--repo",
            "owner/demo-repo",
            "--head",
            "feat/upgrade",
            "--title",
            "DIFFERENT TITLE AFTER UPGRADE",
            "--worktrees-command",
            str(slot_v2),
            "--key",
            "k-slot-upgrade",
            "--json",
        ]
    )
    assert rc_upg_conflict == 1
    assert "different parameters" in json.loads(capsys.readouterr().out)["error"]
    assert upgrade_dispatches == 1


