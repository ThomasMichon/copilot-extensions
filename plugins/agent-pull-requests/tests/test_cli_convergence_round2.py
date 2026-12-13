"""Regression coverage for Wave 4C Round 2 review findings."""

from __future__ import annotations

import json
import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests import __main__ as cli
from agent_pull_requests import cli_convergence, native_author, native_cli, native_feedback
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
    ledger = cli_convergence.IdempotencyLedger(db_path=tmp_path / "idem.sqlite3")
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
