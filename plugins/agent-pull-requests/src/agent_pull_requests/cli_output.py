"""Human-readable pull-request presentation, independent of command routing."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def version(_args: Any) -> int:
    """Print the package version without capturing a runtime invocation."""
    from . import __version__

    print(f"agent-pull-requests {__version__}")
    return 0


def render_status(status: Mapping[str, Any]) -> str:
    review = status.get("reviewDecision") or "(none)"
    mergeable = status.get("mergeable") or "(unknown)"
    raw_draft = status.get("isDraft")
    draft = "(unknown)" if raw_draft is None else ("yes" if raw_draft else "no")
    repo = status.get("repo") or "(unknown)"
    number = status.get("number")
    number_text = f"#{number}" if number is not None else "(unknown)"
    state = status.get("state") or "(unknown)"
    title = status["title"] if "title" in status and status["title"] is not None else "(unknown)"
    url = status["url"] if "url" in status and status["url"] is not None else "(unknown)"
    return "\n".join(
        [
            f"repo:            {repo}",
            f"number:          {number_text}",
            f"state:           {state}",
            f"mergeable:       {mergeable}",
            f"review decision: {review}",
            f"draft:           {draft}",
            f"title:           {title}",
            f"url:             {url}",
        ]
    )
