"""Shared test fixtures for agent-pull-requests."""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_pull_requests.protocol_ado_auth_cache import AAD_VAULT_CACHE_DISABLE_ENV


@pytest.fixture(autouse=True)
def _isolated_state_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate per-test state and disable real ``agent-vault`` IPC by default.

    Every test gets its own throwaway ``AGENT_PULL_REQUESTS_HOME`` so a
    ``WatchDaemon(persist=True)`` never touches a real operator's home, and
    ``AGENT_PULL_REQUESTS_DISABLE_VAULT_TOKEN_CACHE=1`` keeps legacy tests from
    dialing an installed ``agent-vault`` unless a test explicitly opts in.
    """
    monkeypatch.setenv("AGENT_PULL_REQUESTS_HOME", str(tmp_path))
    monkeypatch.setenv(AAD_VAULT_CACHE_DISABLE_ENV, "1")
