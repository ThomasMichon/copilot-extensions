"""Qualification tests for Wave 4C ``agent-pull-requests`` CLI convergence."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml
from agent_cli_core import CE_JOB_ID, JobLedger, default_jobs_db_path

from agent_pull_requests import __main__ as cli
from agent_pull_requests import cli_convergence


def _fake_list_payload() -> dict[str, Any]:
    return {
        "data": {
            "repository": {
                "pullRequests": {
                    "nodes": [
                        {
                            "number": 101,
                            "title": "Add streaming PR inventory",
                            "url": "https://github.com/owner/demo-repo/pull/101",
                            "state": "OPEN",
                            "isDraft": False,
                            "mergeable": "MERGEABLE",
                            "reviewDecision": "APPROVED",
                            "headRefName": "pr/feat-streaming-a1b2",
                            "baseRefName": "dev",
                            "headRefOid": "a" * 40,
                            "updatedAt": "2026-12-13T18:00:00Z",
                            "author": {"login": "dev-one"},
                        },
                        {
                            "number": 102,
                            "title": "Dormant refactor",
                            "url": "https://github.com/owner/demo-repo/pull/102",
                            "state": "OPEN",
                            "isDraft": True,
                            "mergeable": "MERGEABLE",
                            "reviewDecision": "",
                            "headRefName": "pr/dormant-c3d4",
                            "baseRefName": "dev",
                            "headRefOid": "b" * 40,
                            "updatedAt": "2026-12-13T17:30:00Z",
                            "author": {"login": "dev-two"},
                        },
                    ]
                }
            }
        }
    }


def _fake_checks_payload() -> dict[str, Any]:
    return {
        "data": {
            "repository": {
                "pullRequest": {
                    "headRefOid": "c" * 40,
                    "commits": {
                        "nodes": [
                            {
                                "commit": {
                                    "statusCheckRollup": {
                                        "state": "SUCCESS",
                                        "contexts": {
                                            "nodes": [
                                                {
                                                    "__typename": "CheckRun",
                                                    "name": "guards + lint",
                                                    "status": "COMPLETED",
                                                    "conclusion": "SUCCESS",
                                                    "detailsUrl": "https://example.invalid/r/1",
                                                },
                                                {
                                                    "__typename": "StatusContext",
                                                    "context": "maintainer-approval",
                                                    "state": "SUCCESS",
                                                    "targetUrl": "https://example.invalid/s/1",
                                                },
                                            ]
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


def test_list_jsonl_checks_status_and_drill1_join_pipeline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AGENT_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)

    monkeypatch.setattr(
        cli,
        "_run_agent_worktrees_gh",
        lambda _repo, gh_args: (
            _fake_list_payload()
            if "pullRequests(" in " ".join(gh_args)
            else _fake_checks_payload()
        ),
    )

    rc = cli.main(["list", "--repo", "owner/demo-repo", "--format", "jsonl"])
    assert rc == 0
    ndjson_out = capsys.readouterr().out
    lines = [json.loads(line) for line in ndjson_out.strip().splitlines()]
    assert [row["number"] for row in lines] == [101, 102]
    assert lines[0]["head_branch"] == "pr/feat-streaming-a1b2"
    assert lines[1]["draft"] is True

    # Verify direct NDJSON interoperability with `agent-worktrees space join-prs` (Drill 1):
    repo_root = Path(__file__).resolve().parents[3]
    for extra_src in [
        repo_root / "plugins" / "agent-worktrees" / "src",
        *(d / "src" for d in sorted((repo_root / "libs").iterdir()) if (d / "src").is_dir()),
    ]:
        src_str = str(extra_src)
        if src_str not in sys.path:
            sys.path.insert(0, src_str)
    from agent_worktrees import space_pipeline_cli

    host_a = tmp_path / "host-alpha" / "worktrees"
    host_b = tmp_path / "host-beta" / "worktrees"
    host_a.mkdir(parents=True)
    host_b.mkdir(parents=True)

    (host_a / "active-gear-a1b2.yaml").write_text(
        yaml.safe_dump(
            {
                "worktree_id": "active-gear-a1b2",
                "branch": "worktree/active-gear-a1b2",
                "worktree_path": str(tmp_path / "wt-a"),
                "repo": "demo-repo",
                "machine": "host-alpha",
                "platform": "linux",
                "started_at": "2026-12-13T10:00:00",
                "last_resumed_at": "2026-12-13T10:00:00",
                "resume_count": 0,
                "status": "active",
                "sessions": [
                    {
                        "session_id": "sess-live-101",
                        "started_at": "2026-12-13T10:00:00",
                        "ended_at": None,
                    }
                ],
                "prs": [
                    {
                        "number": 101,
                        "repo": "owner/demo-repo",
                        "branch": "pr/feat-streaming-a1b2",
                        "state": "open",
                        "provider": "github",
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    (host_b / "dormant-bolt-c3d4.yaml").write_text(
        yaml.safe_dump(
            {
                "worktree_id": "dormant-bolt-c3d4",
                "branch": "worktree/dormant-bolt-c3d4",
                "worktree_path": str(tmp_path / "wt-b"),
                "repo": "demo-repo",
                "machine": "host-beta",
                "platform": "linux",
                "started_at": "2026-12-13T09:00:00",
                "last_resumed_at": "2026-12-13T09:00:00",
                "resume_count": 0,
                "status": "active",
                "sessions": [
                    {
                        "session_id": "sess-ended-102",
                        "started_at": "2026-12-13T09:00:00",
                        "ended_at": "2026-12-13T09:30:00",
                    }
                ],
                "prs": [
                    {
                        "number": 102,
                        "repo": "owner/demo-repo",
                        "branch": "pr/dormant-c3d4",
                        "state": "open",
                        "provider": "github",
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    join_rc = space_pipeline_cli.cmd_space_dispatch(
        [
            "join-prs",
            "--project",
            "demo-repo",
            "--tracking-dir",
            str(tmp_path / "empty-local"),
            "--extra-tracking-dir",
            f"host-alpha={host_a}",
            "--extra-tracking-dir",
            f"host-beta={host_b}",
            "--stdin",
            "--format",
            "jsonl",
        ],
        stdin=io.StringIO(ndjson_out),
        cwd=tmp_path,
    )
    assert join_rc == 0
    joined = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
    assert len(joined) == 2
    assert joined[0]["worktree_id"] == "active-gear-a1b2"
    assert joined[0]["owning_machine"] == "host-alpha"
    assert joined[0]["agent_liveness"] == "live"
    assert joined[1]["worktree_id"] == "dormant-bolt-c3d4"
    assert joined[1]["owning_machine"] == "host-beta"
    assert joined[1]["agent_liveness"] == "dormant"

    # `checks --format jsonl` normalizes both CheckRun and StatusContext:
    chk_rc = cli.main(
        ["checks", "--repo", "owner/demo-repo", "--number", "101", "--format", "jsonl"]
    )
    assert chk_rc == 0
    chk_rows = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
    assert [(r["name"], r["kind"], r["conclusion"]) for r in chk_rows] == [
        ("guards + lint", "check_run", "SUCCESS"),
        ("maintainer-approval", "status", "SUCCESS"),
    ]


def test_mention_sanitization_dry_run_idempotency_emergent_job_and_relearn(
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

    # 1. Mention sanitization wraps bare mentions while preserving code, URLs, emails, comments:
    sample = (
        "Ping @alice and (@org/reviewers); keep `@bob`, ``@carol``, user@example.com, "
        "https://github.com/@dave, <!-- agent-worktrees:source codename=x -->\n"
        "```\n@eve\n```"
    )
    cleaned = cli_convergence.sanitize_outbound_mentions(sample)
    assert "`@alice`" in cleaned
    assert "(`@org/reviewers`)" in cleaned
    assert "`` `@bob` ``" not in cleaned
    assert "`@bob`" in cleaned
    assert "``@carol``" in cleaned
    assert "user@example.com" in cleaned
    assert "https://github.com/@dave" in cleaned
    assert "<!-- agent-worktrees:source codename=x -->" in cleaned
    assert "\n@eve\n" in cleaned

    # 2. `create --dry-run` emits a structured DryRunPlan with zero GitHub mutation:
    monkeypatch.setattr(cli, "_resolve_claimant_worktree_id", lambda **_k: "claimant-wt-1")
    created_calls: list[tuple[str, str]] = []

    def fake_create(
        repo: str, head: str, base: str | None, title: str, body: str, draft: bool
    ) -> dict[str, Any]:
        created_calls.append((title, body))
        return {
            "repo": repo,
            "number": 99,
            "title": title,
            "url": f"https://github.com/{repo}/pull/99",
            "head": head,
            "base": base,
            "isDraft": draft,
        }

    monkeypatch.setattr(cli, "_github_create", fake_create)
    monkeypatch.setattr(cli, "_journal_pr_claim", lambda *_a, **_k: None)

    dry_rc = cli.main(
        [
            "create",
            "--repo",
            "owner/demo-repo",
            "--head",
            "feat/x",
            "--title",
            "Notify @alice",
            "--dry-run",
            "--json",
        ]
    )
    assert dry_rc == 0
    assert created_calls == []
    dry_plan = json.loads(capsys.readouterr().out)
    assert dry_plan["dry_run"] is True
    assert dry_plan["tier"] == "MUTATE"
    assert dry_plan["steps"][0]["title"] == "Notify `@alice`"

    # 3. `create --key k1` records emergent `$CE_JOB_ID` artifact, replays idempotently,
    #    and refuses conflicting reuse of `k1`:
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(tmp_path / "durable"))
    monkeypatch.setenv("COPILOT_EXTENSIONS_HOME", str(tmp_path / "ce-home"))
    monkeypatch.setenv(CE_JOB_ID, "job-drill-4c")
    ledger = JobLedger(db_path=default_jobs_db_path())

    rc1 = cli.main(
        [
            "create",
            "--repo",
            "owner/demo-repo",
            "--head",
            "feat/x",
            "--title",
            "Notify @alice",
            "--body",
            "Body for @bob",
            "--key",
            "idem-create-1",
            "--json",
        ]
    )
    assert rc1 == 0
    res1 = json.loads(capsys.readouterr().out)
    assert res1["number"] == 99
    assert len(created_calls) == 1
    assert created_calls[0] == ("Notify `@alice`", "Body for `@bob`")

    arts = ledger.list_artifacts(job_id="job-drill-4c")
    assert len(arts) == 1
    assert arts[0].kind == "pr" and arts[0].ref == "owner/demo-repo#99"

    # Replay with identical parameters does NOT call `_github_create` again:
    rc2 = cli.main(
        [
            "create",
            "--repo",
            "owner/demo-repo",
            "--head",
            "feat/x",
            "--title",
            "Notify @alice",
            "--body",
            "Body for @bob",
            "--key",
            "idem-create-1",
            "--json",
        ]
    )
    assert rc2 == 0
    res2 = json.loads(capsys.readouterr().out)
    assert res2["replayed"] is True
    assert res2["created"] is False
    assert len(created_calls) == 1

    # Conflicting parameters on same `--key` fail closed with exit code 2:
    rc_conflict = cli.main(
        [
            "create",
            "--repo",
            "owner/demo-repo",
            "--head",
            "feat/different-branch",
            "--title",
            "Notify @alice",
            "--body",
            "Body for @bob",
            "--key",
            "idem-create-1",
            "--json",
        ]
    )
    assert rc_conflict == 2
    assert "different parameters" in json.loads(capsys.readouterr().out)["error"]

    # 4. Legacy verb alias (`pr-list`) emits `[CLI-RELEARN]` on stderr and forwards:
    monkeypatch.setattr(cli, "_run_agent_worktrees_gh", lambda _r, _a: _fake_list_payload())
    rc_relearn = cli.main(["pr-list", "--repo", "owner/demo-repo", "--format", "jsonl"])
    assert rc_relearn == 0
    captured = capsys.readouterr()
    assert "[CLI-RELEARN]" in captured.err
    assert "agent-pull-requests list" in captured.err

    # 5. `<1s` GUID KillSwitch reverts mention neutralization and legacy forwarding:
    monkeypatch.setenv("CE_KILLSWITCH", cli_convergence.AGENT_PR_CONVERGENCE_GUID)
    assert cli_convergence.sanitize_outbound_mentions("Hello @alice") == "Hello @alice"
