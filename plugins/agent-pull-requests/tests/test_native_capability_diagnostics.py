"""Author discovery relays only errors from the selected target's wire response."""

from __future__ import annotations

import argparse
import json
import subprocess
from typing import Any

import pytest

from agent_pull_requests import native_author


@pytest.mark.parametrize("response_repo,expected", [
    ("example/repo", "Ambiguous registered PR target"),
    ("elsewhere/repo", "does not advertise"),
])
def test_read_only_capability_probe_preserves_target_bound_refusal(
    monkeypatch: pytest.MonkeyPatch, response_repo: str, expected: str,
) -> None:
    calls: list[list[str]] = []

    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        payload = {
            "schema": "agent-worktrees.pr-author-capabilities", "version": 1,
            "repo": response_repo, "error": "Ambiguous registered PR target",
        }
        return subprocess.CompletedProcess(argv, 1, json.dumps(payload), "")

    monkeypatch.setattr(native_author, "run_command", run)
    args = argparse.Namespace(repo="example/repo")
    with pytest.raises(ValueError, match=expected):
        native_author.capability(args, ["worktrees"])
    assert calls == [["worktrees", "pr-author-capabilities", "--repo=example/repo", "--json"]]

    with pytest.raises(ValueError, match="does not advertise"):
        native_author.capability(args, ["worktrees"], "metadata-update")
