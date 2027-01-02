"""Private local-Git diagnostic regression, separate from actor-free units."""

from types import SimpleNamespace

from agent_worktrees import git_ops, pr_source_publication
from test_pr_source_publication import publication as publication


def test_real_pre_push_failure_retains_sanitized_streams(publication: SimpleNamespace) -> None:
    p = publication
    hook = p.workspace / ".git" / "hooks" / "pre-push"
    hook.write_text(
        "#!/bin/sh\necho 'source hook refused'\necho 'advisory on stderr' >&2\n"
        "echo 'Authorization: Basic fixture-basic' >&2\nexit 1\n",
        encoding="utf-8",
    )
    hook.chmod(0o700)
    result = pr_source_publication.publish_source(
        p.wid, p.caller, target_repo=p.repo, workspace=p.workspace, branch=p.branch,
        expected_head=p.head,
    )
    assert not result["ok"] and "source hook refused" in result["error"]
    assert "advisory on stderr" in result["error"]
    assert result["diagnostics"]["stdout"] == "source hook refused"
    assert "advisory on stderr" in result["diagnostics"]["stderr"]
    assert result["diagnostics"]["returncode"] == 1
    assert "fixture-basic" not in repr(result)
    assert result["publication_state"] == "unknown"
    assert not git_ops.git(
        "--git-dir", str(p.remote), "rev-parse", "--verify", f"refs/heads/{p.branch}",
        cwd=p.remote, check=False,
    ).stdout.strip()
