"""Shared pytest fixtures for the agent-dispatch suite."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

# Force `single_instance`'s own module-level `if os.name == "nt": import
# msvcrt` to evaluate now, against the *real* `os.name`, rather than lazily
# whenever some test first imports it (directly or transitively). Several
# tests legitimately monkeypatch `os.name = "nt"` to exercise Windows-only
# code paths (`procutil`'s own `run_agent_worktrees_capture` tests, for
# one) -- since that monkeypatch mutates the real, shared `os` module
# object, any *unrelated* first import of `single_instance` that happens to
# land inside such a test's patched window would otherwise try a genuine
# `import msvcrt` on a non-Windows host and crash with
# `ModuleNotFoundError`. Which subsuite/test-file grouping a given pytest
# run collects determines whether some earlier module import already
# cached `single_instance` safely -- a real, environment-dependent flake,
# not merely a hermeticity nicety. Importing it here, at collection time
# before any test runs, makes every subsuite grouping safe.
import agent_dispatch.single_instance  # noqa: F401


@pytest.fixture
def isolated_service_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    original = os.environ
    before = dict(original)
    monkeypatch.setattr(os, "environ", before.copy())
    yield
    assert dict(original) == before


@pytest.fixture(autouse=True)
def _isolate_discovery(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    request: pytest.FixtureRequest,
) -> None:
    """Isolate endpoint discovery from ambient machine state, suite-wide.

    Without this, any test that resolves the local endpoint (``client_url`` /
    ``_resolve_client_target``) reads the real ``~/.agent-dispatch/run/endpoint.json``
    of a *live* coordinator on the test machine and gets its OS-assigned
    (discovered) port instead of the fixed fallback -- a hermeticity bug that only
    surfaces once a discovery-capable coordinator is actually running (Stage C).
    Point the run dir at an empty tmp dir and clear the endpoint / Windows-mount
    overrides so discovery finds nothing and the fixed-fallback path is exercised.

    A test that needs a specific rendezvous file sets ``AGENT_DISPATCH_RUN_DIR``
    itself; this fixture runs first, so the test's ``setenv`` wins.
    """
    monkeypatch.setenv("AGENT_DISPATCH_RUN_DIR", str(tmp_path / "run"))
    # Coordinator self-update is now default-ON in production (mirrors
    # self-retire/the supervisor daemon's own already-default-on loop), but
    # no coordinator test here ever anticipated an extra always-on background
    # loop touching the `current-version` marker and potentially firing a
    # self-triggered `deploy` subprocess during its own lifespan -- none of
    # them set this var, since it never needed setting before. Disable it as
    # part of this suite's own hermetic baseline; a test that specifically
    # exercises the live self-update loop sets it explicitly in its own body,
    # same as `AGENT_DISPATCH_SELF_RETIRE`/`AGENT_DISPATCH_ABANDONED_PASSIVE_REAP`
    # already do above this fixture's defaults (last `setenv` wins).
    monkeypatch.setenv("AGENT_DISPATCH_SELF_UPDATE", "0")
    # ``core_v2`` local headless lane wiring is default-ON in production; keep
    # legacy non-core_v2 supervisor unit tests (which mock V1 ``Supervisor``/
    # ``make_headless_spawn``) hermetic unless the test exercises core_v2 directly.
    if "test_core_v2" in request.node.nodeid:
        monkeypatch.delenv("AGENT_DISPATCH_CORE_V2", raising=False)
    else:
        monkeypatch.setenv("AGENT_DISPATCH_CORE_V2", "0")
    # Isolate every test from this (or any) machine's real installed
    # service.env (read by `apply_service_env_overlay`, called from both
    # `__main__.py`'s first-use bootstrap and `coordinator_cli.py`'s own
    # cutover). A real machine's installed root can carry a genuine pinned
    # `AGENT_DISPATCH_HOST`/token -- discovered via a cutover test silently
    # getting this machine's actual production `AGENT_DISPATCH_HOST=
    # 127.0.0.1` pin instead of the test's own monkeypatched host, clobbered
    # by the overlay immediately before `_config.load_config()` ran. Point it
    # at an empty tmp dir so the overlay always finds no file and no-ops.
    # Isolate every test from accidental local coordinator autostart into
    # pytest's temporary install/run directories. Without this default, any
    # unit test that reaches `_client(args)` without stubbing `_client` or
    # `_ensure_local_coordinator` during a direct (uncontained) pytest run
    # launches a detached resident `agent_dispatch serve` under `tmp_path`
    # that outlives pytest. Tests exercising autostart explicitly clear
    # `AGENT_DISPATCH_NO_AUTOSTART` (e.g. `test_lazy_start.py`).
    monkeypatch.setenv("AGENT_DISPATCH_NO_AUTOSTART", "1")
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(tmp_path / "install"))
    # Isolate daemon-instance pruning from the OS user's real registry and reset
    # the module debounce timer between tests (an explicit test override still wins).
    monkeypatch.setenv("COPILOT_EXTENSIONS_DAEMON_REGISTRY", str(tmp_path / "daemon-instances"))
    from agent_dispatch import diagnostic_logs as _dispatch_diagnostic_logs

    monkeypatch.setattr(_dispatch_diagnostic_logs, "_next_instance_prune", 0.0)
    for var in (
        "AGENT_DISPATCH_ENDPOINT",
        "AGENT_DISPATCH_WINDOWS_RUN_DIR",
        "AGENT_DISPATCH_WINDOWS_MOUNT",
        # `consume`'s claimed/started fencing reads this to bind a
        # per-session identity (see task_query_cli.py); an ambient value
        # from the *actual* Copilot session running this test suite would
        # otherwise leak in and silently change `consume`'s behavior/
        # transition list out from under tests that don't expect it.
        "COPILOT_AGENT_SESSION_ID",
        # Authentication helpers belong to the test, never the invoking agent.
        "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND",
        "AGENT_DISPATCH_TOKEN_COMMAND",
        "AGENT_DISPATCH_SHARED_TOKEN_COMMAND",
        "AGENT_DISPATCH_SHARED_CONTROL_TOKEN_COMMAND",
        "AGENT_DISPATCH_TASK_AUTHORITY",
        "AGENT_DISPATCH_TOKEN_CACHE_TTL",
    ):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(autouse=True)
def _clear_token_cache() -> Iterator[None]:
    """Token-command results are cached per process; never share across tests."""
    from agent_dispatch import token_cache

    token_cache.clear()
    yield
    token_cache.clear()
