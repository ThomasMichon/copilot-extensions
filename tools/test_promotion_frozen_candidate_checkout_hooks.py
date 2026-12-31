"""Real-Git regression proving frozen candidate --checkout suppresses configured hooks."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import promote_release as promotion
import promotion_frozen_candidate as frozen
import promotion_source_archive as source
import pytest


def _trace_events(trace: Path) -> list[dict[str, object]]:
    if not trace.is_file():
        return []
    return [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines() if line.strip()]


def _hook_started(events: list[dict[str, object]]) -> bool:
    return any(
        event.get("event") == "child_start" and event.get("child_class") == "hook"
        for event in events
    )


@pytest.mark.parametrize("absolute", [False, True], ids=["relative", "absolute"])
def test_frozen_checkout_suppresses_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    absolute: bool,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    trace = tmp_path / "git-trace.jsonl"
    marker = tmp_path / "post-checkout-ran.txt"
    original_environment = source.git_environment

    def isolated_environment(*, repository: Path | None = None, **overrides: str) -> dict[str, str]:
        # The production Git boundary drops inherited GIT_* variables.
        return original_environment(
            repository=repository, **overrides,
            GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TRACE2_EVENT=str(trace),
        )

    monkeypatch.setattr(source, "git_environment", isolated_environment)

    def git(*args: str, cwd: Path = repo) -> str:
        return promotion._git(list(args), cwd=cwd)

    hook_script = f"#!/bin/sh\nprintf 'ran\\n' >> '{marker.as_posix()}'\n".encode("utf-8")

    git("init", "--initial-branch=main")
    git("config", "--local", "user.name", "Fixture")
    git("config", "--local", "user.email", "fixture@example.invalid")
    git("config", "--local", "commit.gpgsign", "false")
    git("commit", "--allow-empty", "-m", "Main base")
    main_before = git("rev-parse", "HEAD")
    git("switch", "-c", "dev")
    (repo / "content.txt").write_text("Dev content\n", encoding="utf-8")
    git("add", "content.txt")
    if not absolute:
        # Commit an executable candidate tools/hooks/post-checkout to match core.hooksPath=tools/hooks.
        candidate_hooks = repo / "tools" / "hooks"
        candidate_hooks.mkdir(parents=True)
        candidate_hook = candidate_hooks / "post-checkout"
        candidate_hook.write_bytes(hook_script)
        candidate_hook.chmod(0o755)
        git("add", "tools/hooks/post-checkout")
        git("update-index", "--chmod=+x", "tools/hooks/post-checkout")
    git("commit", "-m", "Dev content")
    dev_sha = git("rev-parse", "HEAD")
    content_tree = git("rev-parse", "HEAD^{tree}")
    git("reset", "--soft", main_before)
    prepared_at = "2026-10-23T12:00:00Z"
    state = repo / promotion.PIPELINE_STATE_PATH
    state.parent.mkdir()
    state.write_text(json.dumps({"last_promotion": {
        "dev_head": dev_sha, "main_before": main_before, "promoted_at": prepared_at,
    }}), encoding="utf-8")
    git("add", promotion.PIPELINE_STATE_PATH)
    git("commit", "-m", "Composed candidate")
    candidate_sha = git("rev-parse", "HEAD")
    directory = tmp_path / "frozen"
    record = frozen.export_candidate(
        directory, repo=repo, content_tree=content_tree, prepared_at=prepared_at,
        report={"dev_head": dev_sha, "main_before": main_before, "commit": candidate_sha},
    )
    git("reset", "--hard", dev_sha)

    if absolute:
        hooks_dir = tmp_path / "abs-hooks"
        hooks_dir.mkdir(parents=True)
        hook_file = hooks_dir / "post-checkout"
        hook_file.write_bytes(hook_script)
        hook_file.chmod(0o755)
        hooks_path = str(hooks_dir)
    else:
        hooks_path = "tools/hooks"
    git("config", "--local", "core.hooksPath", hooks_path)

    # Positive control: prove the configured hook executes on an unprotected worktree checkout.
    control_checkout = tmp_path / "control-checkout"
    trace.unlink(missing_ok=True)
    try:
        git("worktree", "add", "--detach", str(control_checkout), candidate_sha)
        assert marker.is_file() and marker.read_text(encoding="utf-8").strip() == "ran"
        assert _hook_started(_trace_events(trace))
    finally:
        if control_checkout.is_dir():
            git("worktree", "remove", "--force", str(control_checkout))
    marker.unlink(missing_ok=True)
    trace.unlink(missing_ok=True)

    # Protected CLI path: hooks must not run and caller Git config must remain unchanged.
    checkout = tmp_path / "checkout"
    monkeypatch.setattr(sys, "argv", [
        "promotion_frozen_candidate.py", "--repo", str(repo), "--directory", str(directory),
        "--dev-sha", dev_sha, "--main-before", main_before, "--candidate-sha", candidate_sha,
        "--checkout", str(checkout),
    ])
    try:
        frozen.main()
        assert json.loads(capsys.readouterr().out) == record
        assert git("rev-parse", "HEAD", cwd=checkout) == candidate_sha
        assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=checkout) == "HEAD"
        assert git("config", "--local", "--get", "core.hooksPath") == hooks_path
        assert not marker.exists()
        events = _trace_events(trace)
        assert not _hook_started(events)
        assert any(
            event.get("event") == "start"
            and isinstance(argv := event.get("argv"), list)
            and argv[-7:] == [
                "-c", f"core.hooksPath={os.devnull}", "worktree", "add", "--detach",
                str(checkout.resolve()), candidate_sha,
            ]
            for event in events
        )
    finally:
        if checkout.is_dir():
            git("worktree", "remove", "--force", str(checkout))
