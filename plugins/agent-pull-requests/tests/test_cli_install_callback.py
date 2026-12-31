"""Compatibility with Manager footprints that recorded a PR tool start callback."""
from __future__ import annotations

import sys

import pytest

from agent_pull_requests import __main__ as cli
from agent_pull_requests.watch_invocation import WatchInvocation


@pytest.mark.parametrize("process_args", [False, True])
def test_exact_start_callback_skips_parser_and_watch_discovery(
    monkeypatch: pytest.MonkeyPatch, process_args: bool,
) -> None:
    callback = ["__source-start"]
    monkeypatch.setattr(sys, "argv", ["agent-pull-requests", *(callback if process_args else ["version"])])
    monkeypatch.setattr(cli, "build_parser", lambda: pytest.fail("installation entered CLI dispatch"))
    monkeypatch.setattr(WatchInvocation, "capture", lambda **kw: pytest.fail("installation discovered watch state"))
    assert cli.main(None if process_args else callback) == 0


def test_start_callback_does_not_accept_other_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["agent-pull-requests", "__source-start"])
    with pytest.raises(SystemExit) as refused:
        cli.main(["__source-start", "unexpected"])
    assert refused.value.code == 2
