"""Lazy on-demand coordinator start: gating + no-double-start.

On an interactive-required host the coordinator runs from a non-elevated logon
auto-start; a fresh session (or one that outlived a service restart) may issue a
dispatch before that is up. The CLI therefore lazily starts a local coordinator
when none answers -- but never for an explicit remote target, on a WSL guest
opted into Windows-client mode, or when opted out, and never a *second* one when
a live coordinator already answers.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

import pytest

import agent_dispatch.__main__ as m


@pytest.fixture(autouse=True)
def isolate_startup_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_dispatch import action_controls, installation_policy

    monkeypatch.setattr(action_controls, "action_decision", lambda *_, **__: (
        SimpleNamespace(inhibited=False, error=None)
    ))
    monkeypatch.setattr(installation_policy, "windows_policy", lambda *_, **__: {
        "windows_scheduled_task": "preserve", "start_coordinator": True,
        "start_supervisor": True,
    })


def _args(argv: list[str]) -> argparse.Namespace:
    return m.build_parser().parse_args(argv)


def _record_lazy(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    calls: list[bool] = []

    def _record(**_k: Any) -> bool:
        calls.append(True)
        return True

    monkeypatch.setattr(m, "_lazy_start_coordinator", _record)
    return calls


def test_ensure_skips_explicit_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_DISPATCH_NO_AUTOSTART", raising=False)
    calls = _record_lazy(monkeypatch)
    m._ensure_local_coordinator(_args(["--url", "http://direct:9847", "list"]))
    assert calls == []


def test_ensure_skips_shared(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_DISPATCH_NO_AUTOSTART", raising=False)
    monkeypatch.setenv("AGENT_DISPATCH_SHARED_URL", "https://coordinator.example/dispatch")
    calls = _record_lazy(monkeypatch)
    m._ensure_local_coordinator(_args(["--shared", "list"]))
    assert calls == []


def test_ensure_skips_when_opted_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_DISPATCH_NO_AUTOSTART", "1")
    calls = _record_lazy(monkeypatch)
    m._ensure_local_coordinator(_args(["list"]))
    assert calls == []


def test_ensure_skips_on_wsl_windows_client_optin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_DISPATCH_NO_AUTOSTART", raising=False)
    monkeypatch.setenv("AGENT_DISPATCH_WSL_WINDOWS_CLIENT", "1")
    monkeypatch.setattr("agent_dispatch.netinfo.is_wsl", lambda: True)
    calls = _record_lazy(monkeypatch)
    m._ensure_local_coordinator(_args(["list"]))
    assert calls == []


def test_ensure_starts_on_wsl_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    # Per-environment ownership: a WSL guest (no Windows-client opt-in) autostarts
    # its OWN coordinator, exactly like a standalone Linux host.
    monkeypatch.delenv("AGENT_DISPATCH_NO_AUTOSTART", raising=False)
    monkeypatch.delenv("AGENT_DISPATCH_WSL_WINDOWS_CLIENT", raising=False)
    monkeypatch.setattr("agent_dispatch.netinfo.is_wsl", lambda: True)
    calls = _record_lazy(monkeypatch)
    m._ensure_local_coordinator(_args(["list"]))
    assert calls == [True]


def test_ensure_starts_local_when_eligible(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_DISPATCH_NO_AUTOSTART", raising=False)
    monkeypatch.setattr("agent_dispatch.netinfo.is_wsl", lambda: False)
    calls = _record_lazy(monkeypatch)
    m._ensure_local_coordinator(_args(["list"]))
    assert calls == [True]


def test_ensure_swallows_lazy_start_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_DISPATCH_NO_AUTOSTART", raising=False)
    monkeypatch.setattr("agent_dispatch.netinfo.is_wsl", lambda: False)

    def _boom(**_k: Any) -> bool:
        raise RuntimeError("spawn blew up")

    monkeypatch.setattr(m, "_lazy_start_coordinator", _boom)
    # Must not propagate -- the command itself will fail loudly if truly down.
    m._ensure_local_coordinator(_args(["list"]))


def test_lazy_start_noop_when_live(monkeypatch: pytest.MonkeyPatch) -> None:
    spawned: list[bool] = []
    monkeypatch.setattr("agent_dispatch.config.has_live_local_coordinator", lambda: True)
    monkeypatch.setattr(m, "_spawn_coordinator_process", lambda: spawned.append(True))
    assert m._lazy_start_coordinator(timeout=1.0) is True
    assert spawned == []  # a live coordinator answered -> never spawn a second


def test_lazy_start_spawns_when_absent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    spawned: list[bool] = []
    # Never live -> starter spawns once, then we time out fast (still not live).
    monkeypatch.setattr("agent_dispatch.config.has_live_local_coordinator", lambda: False)
    monkeypatch.setattr("agent_dispatch.config.run_dir", lambda: tmp_path)
    monkeypatch.setattr(m, "_spawn_coordinator_process", lambda: spawned.append(True))
    assert m._lazy_start_coordinator(timeout=0.5) is False
    assert spawned == [True]


def test_coordinator_spawn_uses_console_interpreter_and_no_window_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Regression test: the coordinator has RECURRING console-subsystem
    descendants (it shells out to `agent-worktrees` etc. for repo/worktree-
    status queries), so it must keep a hidden console of its own
    (`windowless_daemon_kwargs()` / `CREATE_NO_WINDOW`) rather than detaching
    entirely under a `pythonw.exe` substitution -- a `DETACHED_PROCESS` root
    has no console for those children to inherit, so each one would allocate
    its own fresh, visible Default Terminal window."""
    calls: list[tuple[list[str], dict[str, Any]]] = []
    monkeypatch.setattr(m.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(
        "agent_dispatch.procutil.spawn_dispatch_daemon",
        lambda argv, **kwargs: calls.append((argv, kwargs)),
    )

    m._spawn_coordinator_process()

    # The interpreter is NOT substituted to a pythonw.exe sibling.
    assert calls[0][0][1:] == ["-m", "agent_dispatch", "serve"]
    assert not calls[0][0][0].lower().endswith("pythonw.exe")
    assert calls[0][1]["console_children"] is True


def test_coordinator_spawn_resolves_installed_slot_not_sys_executable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Regression test for a production incident: a stale legacy `.venv` path
    check + sys.executable fallback let a self-relaunch site silently spawn
    under whatever interpreter happened to be running the CLI, instead of the
    canonically-resolved current-version slot -- and because a detached child
    inherits whatever its parent resolved, that divergence compounded down an
    entire spawn tree. `_spawn_coordinator_process` must always resolve via
    `resolve_own_runtime_python` (the canonical, current-version-marker-driven
    resolver), never a hard-coded legacy path or a bare `sys.executable`."""
    # This suite's own hermeticity fixture now pins AGENT_DISPATCH_INSTALL_DIR
    # suite-wide (isolating against a real machine's installed service.env);
    # clear it here so install_dir() falls through to the Path.home() this
    # test patches below, exactly as it did before that pin existed.
    monkeypatch.delenv("AGENT_DISPATCH_INSTALL_DIR", raising=False)
    monkeypatch.setattr(m.Path, "home", lambda: tmp_path)
    install_dir = tmp_path / ".agent-dispatch"
    monkeypatch.setattr("agent_dispatch.runtime_version.install_dir", lambda: install_dir)
    interpreter = ("Scripts", "python.exe") if os.name == "nt" else ("bin", "python")
    slot_py = install_dir / "versions" / "0.1.2-dev49" / interpreter[0] / interpreter[1]
    slot_py.parent.mkdir(parents=True)
    slot_py.write_text("")
    (install_dir / "current-version").write_text("0.1.2-dev49")
    # A stale legacy `.venv` also present must NOT win over the versioned slot.
    legacy = install_dir / ".venv" / "Scripts" / "python.exe"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("")

    calls: list[tuple[list[str], dict[str, Any]]] = []
    monkeypatch.setattr("agent_dispatch.procutil.spawn_dispatch_daemon", lambda argv, **kwargs: (
        calls.append((argv, kwargs))
    ))

    m._spawn_coordinator_process()

    assert calls[0][0][0] == str(slot_py)


def test_ensure_coordinator_cmd_reports_live_after_ensure(monkeypatch: pytest.MonkeyPatch) -> None:
    """The internal `_ensure-coordinator` entrypoint (installer-only, #2524):
    runs the same tier-1 ensure path as any ordinary client command, then
    reports success/failure via exit code rather than any command-specific
    output -- so a shell installer's `do_start` fallback can trigger it
    without depending on a data command's repo-resolution or output shape."""
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(m, "_ensure_local_coordinator", lambda args, **options: calls.append(options))
    monkeypatch.setattr("agent_dispatch.config.has_live_local_coordinator", lambda: True)
    rc = m._cmd_ensure_coordinator(_args(["_ensure-coordinator"]))
    assert rc == 0
    assert len(calls) == 1
    assert calls[0] == {"automatic": False}


def test_ensure_coordinator_cmd_reports_failure_when_still_down(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m, "_ensure_local_coordinator", lambda args, **options: None)
    monkeypatch.setattr("agent_dispatch.config.has_live_local_coordinator", lambda: False)
    rc = m._cmd_ensure_coordinator(_args(["_ensure-coordinator"]))
    assert rc == 1


def test_ensure_coordinator_is_wired_into_the_cli_parser() -> None:
    """The subcommand must actually be registered and route to the internal
    handler (argparse.SUPPRESS keeps it out of its own help-line description;
    it still appears in the bare subcommand-choices list, which is fine for
    an unlisted/undocumented installer-only entrypoint)."""
    args = _args(["_ensure-coordinator"])
    assert args.func is m._cmd_ensure_coordinator


class _FakeClient:
    def __init__(self) -> None:
        self.shutdown_called = False

    def shutdown(self) -> dict[str, bool]:
        self.shutdown_called = True
        return {"shutdown": True}

    def __enter__(self) -> _FakeClient:
        return self

    def __exit__(self, *exc: object) -> Literal[False]:
        return False


def test_stop_coordinator_cmd_is_noop_when_nothing_live(monkeypatch: pytest.MonkeyPatch) -> None:
    """`_stop-coordinator` (installer-only, do_stop's direct-stop fallback for
    a coordinator not managed by systemd) must never try to build a client --
    let alone raise -- when nothing is reachable to stop."""
    monkeypatch.setattr("agent_dispatch.config.has_live_local_coordinator", lambda: False)
    called: list[bool] = []
    monkeypatch.setattr(m, "_client", lambda *a, **k: called.append(True))
    rc = m._cmd_stop_coordinator(_args(["_stop-coordinator"]))
    assert rc == 0
    assert called == []


def test_stop_coordinator_cmd_shuts_down_a_live_coordinator(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent_dispatch.config.has_live_local_coordinator", lambda: True)
    fake = _FakeClient()
    monkeypatch.setattr(m, "_client", lambda *a, **k: fake)
    rc = m._cmd_stop_coordinator(_args(["_stop-coordinator"]))
    assert rc == 0
    assert fake.shutdown_called


def test_stop_coordinator_cmd_fails_soft_on_client_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent_dispatch.config.has_live_local_coordinator", lambda: True)

    def _boom(*a: Any, **k: Any) -> Any:
        raise RuntimeError("connection refused")

    monkeypatch.setattr(m, "_client", _boom)
    rc = m._cmd_stop_coordinator(_args(["_stop-coordinator"]))
    assert rc == 1


def test_stop_coordinator_is_wired_into_the_cli_parser() -> None:
    args = _args(["_stop-coordinator"])
    assert args.func is m._cmd_stop_coordinator
