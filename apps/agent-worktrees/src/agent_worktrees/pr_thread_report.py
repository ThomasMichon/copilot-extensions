"""On-demand discussion bodies stay outside persisted watch snapshots."""

from __future__ import annotations

from typing import Any


def thread_report(
    provider: Any, repo: str, number: int, *, api_base: str = "", token: str | None = None,
) -> dict[str, Any]:
    native = getattr(provider, "get_thread_report", None)
    if native is not None:
        return dict(native(repo, number, api_base=api_base, token=token))
    from .providers.gitea import GiteaProvider
    from .providers.github import GitHubProvider

    if isinstance(provider, GiteaProvider):
        from .providers.gitea_threads import get_report as gitea_report

        return gitea_report(provider, repo, number, api_base=api_base, token=token)
    if isinstance(provider, GitHubProvider):
        from .providers.github_threads import get_report as github_report

        return github_report(provider, repo, number, api_base=api_base, token=token)
    result = provider.get_comment_threads(repo, number, api_base=api_base, token=token)
    return {
        "schema": "agent-worktrees.pr-threads", "version": 1,
        "provider": provider.name, "repo": repo, "pr": number,
        "supported": result.supported, "complete": False if result.error else None,
        "error": result.error, "threads": [
            {"id": thread.id, "status": thread.status, "file_path": thread.file_path,
             "comments": [{"author": comment.author, "text": comment.content} for comment in thread.comments]}
            for thread in result.threads
        ],
    }
