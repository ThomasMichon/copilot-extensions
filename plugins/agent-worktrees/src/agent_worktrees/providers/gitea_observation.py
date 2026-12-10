"""Authoritative Gitea branch-tip observation for qualified source publication."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING
from urllib.parse import quote

from .base import ProviderError

if TYPE_CHECKING:
    from .gitea import GiteaProvider

_COMMIT_SHA_RE = re.compile(r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$")


def observe_branch(
    provider: GiteaProvider,
    repo: str,
    branch: str,
    *,
    api_base: str = "",
    token: str | None = None,
) -> dict[str, str]:
    """Read an exact authoritative remote branch tip via Gitea's branches API."""
    owner, separator, name = repo.partition("/")
    if (
        not owner or not separator or not name or "/" in name
        or owner in (".", "..") or name in (".", "..")
        or any(ord(char) < 33 or ord(char) == 127 or char in "?#\\" for char in repo)
    ):
        raise ProviderError("Branch observation needs an exact owner/repository")
    normalized_branch = branch.removeprefix("refs/heads/")
    if (
        not normalized_branch
        or normalized_branch.startswith("refs/")
        or any(ord(char) < 33 or ord(char) == 127 or char in "?#\\" for char in normalized_branch)
    ):
        raise ProviderError("Branch observation needs a nonempty branch name")
    segments = normalized_branch.split("/")
    if any(part in ("", ".", "..") for part in segments):
        raise ProviderError("Branch observation rejected invalid branch path segments")
    if not token:
        raise ProviderError("Gitea branch observation needs a token")
    encoded_branch = "/".join(quote(part, safe="") for part in segments)
    url = provider._api(
        api_base,
        f"/repos/{quote(owner, safe='')}/{quote(name, safe='')}/branches/{encoded_branch}",
    )
    status, body = provider._curl_with_retry("GET", url, token)
    if status != 200:
        raise ProviderError(
            f"Gitea branch observation returned HTTP {status}",
            transient=status in (0, 408, 429) or status >= 500,
        )
    try:
        data = json.loads(body)
        if not isinstance(data, dict) or data.get("name") != normalized_branch:
            raise ValueError("missing exact branch name")
        commit = data.get("commit")
        if not isinstance(commit, dict):
            raise ValueError("missing commit object")
        sha = commit.get("id")
        if (
            not isinstance(sha, str)
            or _COMMIT_SHA_RE.fullmatch(sha) is None
            or sha == "0" * len(sha)
        ):
            raise ValueError("invalid branch tip")
    except (ValueError, TypeError) as exc:
        raise ProviderError(
            "Gitea branch observation did not return one exact valid branch tip"
        ) from exc
    return {"repository": repo, "branch": normalized_branch, "head_sha": sha.lower()}
