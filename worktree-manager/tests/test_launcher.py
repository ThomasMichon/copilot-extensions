"""Tests for the launch executor + mux-by-capability composition (slice 3, DQ9).

These pin the DQ9 rule: the Manager owns mux, so a launch is muxed **only** when a
Manager-owned mux capability is present and the caller wants it -- never gated on
the plan's ``no_mux`` (which the engine always sets in ``--json`` mode). The pure
:func:`compose_launch` is exercised with a fake capability so nothing spawns a real
Copilot; :func:`execute` runs a harmless argv.
"""

from __future__ import annotations

import sys
import os
import shutil
import signal
import subprocess
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from worktree_manager import engine_client, launcher, terminal_launch
from worktree_manager.engine_client import LaunchPlan

if TYPE_CHECKING:
    from worktree_manager.picker_app import LaunchRequest


@pytest.fixture(autouse=True)
def _reset_capability(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    launcher.set_mux_capability(None)
    monkeypatch.delenv(launcher.MUX_ENV, raising=False)
    yield
    launcher.set_mux_capability(None)


def _exec_plan(**over: Any) -> LaunchPlan:
    base: dict[str, Any] = dict(action="exec", cmd=["copilot", "--resume=abc"], work_dir="/w/x",
                status_path="/w/x", env={"FOO": "bar"},
                worktree_id="m-win-1200-ab12", post_exit=True, no_mux=True,
                exit_code=0, seed_claimed=False, raw={})
    base.update(over)
    return LaunchPlan(**base)


def _fake_mux() -> launcher.MuxCapability:
    def wrap(argv: Sequence[str], session: str, work_dir: str | None) -> list[str]:
        return ["mux", "new", "-s", session, "--", *argv]
    return launcher.MuxCapability(name="fake", available=True, wrap=wrap)


def test_compose_direct_when_no_capability() -> None:
    le = launcher.compose_launch(_exec_plan())
    assert le.kind == "exec"
    assert le.muxed is False
    assert le.argv == ["copilot", "--resume=abc"]
    assert le.cwd == "/w/x"
    assert le.env["FOO"] == "bar"
    # The plan's env is merged over the ambient process env.
    assert "PATH" in le.env or "Path" in le.env


def test_compose_muxes_ignoring_plan_no_mux() -> None:
    # plan.no_mux is True (as --json always sets); the Manager still muxes because
    # it owns mux and the caller wants it -- DQ9's key inversion.
    le = launcher.compose_launch(_exec_plan(no_mux=True), _fake_mux())
    assert le.muxed is True
    assert le.argv[:4] == ["mux", "new", "-s", "wt-m-win-1200-ab12"]
    assert le.argv[-2:] == ["copilot", "--resume=abc"]


def test_want_mux_false_forces_direct() -> None:
    le = launcher.compose_launch(_exec_plan(), _fake_mux(), want_mux=False)
    assert le.muxed is False
    assert le.argv == ["copilot", "--resume=abc"]


def test_env_off_forces_direct(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(launcher.MUX_ENV, "off")
    launcher.set_mux_capability(_fake_mux())
    le = launcher.compose_launch(_exec_plan())
    assert le.muxed is False


def test_active_capability_is_used_by_default() -> None:
    launcher.set_mux_capability(_fake_mux())
    le = launcher.compose_launch(_exec_plan())
    assert le.muxed is True


def test_none_action_composes_to_noop_with_exit_code() -> None:
    plan = _exec_plan(action="none", cmd=[], exit_code=7)
    le = launcher.compose_launch(plan)
    assert le.kind == "none"
    assert le.argv == []
    assert launcher.execute(le) == 7


def test_remote_action_composes_to_ssh_handoff() -> None:
    plan = _exec_plan(
        action="remote",
        cmd=[],
        work_dir=None,
        worktree_id=None,
        raw={
            "ssh_alias": "example-wsl",
            "remote_command": "dotfiles --worktree-id wt-1",
        },
    )
    le = launcher.compose_launch(plan, _fake_mux())
    assert le.kind == "exec"
    assert le.argv == [
        "ssh",
        "-t",
        "-o",
        "ConnectTimeout=10",
        "example-wsl",
        "dotfiles --worktree-id wt-1",
    ]
    assert le.muxed is False
    assert le.session is None
    assert le.replace_process


@pytest.mark.parametrize("fails", [False, True])
def test_posix_remote_handoff_replaces_picker_without_a_waiting_parent(
    monkeypatch: pytest.MonkeyPatch, fails: bool,
) -> None:
    plan = _exec_plan(action="remote", raw={
        "ssh_alias": "example-ssh", "remote_command": "example --worktree-id existing",
    })
    composed = launcher.compose_launch(plan)
    monkeypatch.setattr(launcher, "_windows_host", lambda: False)
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_kw: pytest.fail("waiting Python parent"))
    monkeypatch.setattr(os, "chdir", lambda *_a: pytest.fail("remote handoff changed cwd"))

    def replace(executable: str, argv: list[str], env: dict[str, str]) -> None:
        assert executable == "ssh" and argv == composed.argv and env == composed.env
        for name in ("SIGPIPE", "SIGXFZ", "SIGXFSZ"):
            if (signum := getattr(signal, name, None)) is not None:
                assert signal.getsignal(signum) == signal.SIG_DFL
        if fails:
            raise FileNotFoundError("SSH unavailable")
        raise SystemExit(17)

    monkeypatch.setattr(os, "execvpe", replace)
    previous = {
        signum: signal.signal(signum, signal.SIG_IGN)
        for name in ("SIGPIPE", "SIGXFZ", "SIGXFSZ")
        if (signum := getattr(signal, name, None)) is not None
    }
    try:
        with pytest.raises(FileNotFoundError if fails else SystemExit):
            launcher.execute(composed)
        assert all(signal.getsignal(signum) == signal.SIG_IGN for signum in previous)
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


@pytest.mark.skipif(os.name == "nt", reason="POSIX process replacement")
@pytest.mark.parametrize("signal_exit", [False, True])
def test_native_remote_handoff_keeps_the_callers_pid(signal_exit: bool) -> None:
    shell = shutil.which("sh")
    if shell is None:
        pytest.skip("native POSIX shell unavailable")
    child = "echo $$; kill -s PIPE $$" if signal_exit else "echo $$; exit 17"
    program = (
        "import os\n"
        "from worktree_manager.launcher import LaunchExec, execute\n"
        "print(os.getpid(), flush=True)\n"
        f"execute(LaunchExec(kind='exec', argv=[{shell!r}, '-c', {child!r}], "
        "cwd=None, env=dict(os.environ), muxed=False, exit_code=0, session=None, "
        "replace_process=True))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", program], capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == (-getattr(signal, "SIGPIPE") if signal_exit else 17), result.stderr
    before, after = result.stdout.splitlines()
    assert before == after


@pytest.mark.parametrize("command,allowed", [
    ("project --new", True),
    ("x" * 32000, True),
    ("x" * 40000, False),
    ("\U0001f600" * 17000, False),
    ('"' * 17000, False),
], ids=["ordinary", "near-os-limit", "too-long", "utf16", "quoted"])
def test_windows_remote_arguments_refuse_before_spawn_without_truncating(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    command: str, allowed: bool,
) -> None:
    monkeypatch.setattr(launcher, "_windows_host", lambda: True)
    plan = _exec_plan(action="remote", raw={
        "ssh_alias": "target", "remote_command": command,
    })
    composed = launcher.compose_launch(plan)
    if allowed:
        assert composed.kind == "exec" and composed.argv[-1] == command
    else:
        def unexpected(*args: object, **kwargs: object) -> None:
            pytest.fail("unrepresentable SSH command reached a process")

        monkeypatch.setattr(subprocess, "run", unexpected)
        assert composed.kind == "invalid" and launcher.execute(composed) == 1
        assert "target was not contacted" in capsys.readouterr().err


def test_nonwindows_remote_arguments_do_not_inherit_the_windows_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(launcher, "_windows_host", lambda: False)
    command = "x" * 40000
    plan = _exec_plan(action="remote", raw={
        "ssh_alias": "target", "remote_command": command,
    })
    composed = launcher.compose_launch(plan)
    assert composed.kind == "exec" and composed.argv[-1] == command


def test_remote_creation_yields_picker_before_foreground_ssh(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    from worktree_manager import __main__ as entrypoint, process_priority
    from worktree_manager.production_picker import runner

    events: list[str] = []
    requests: list[LaunchRequest] = []

    def picker(project: str | None, **kwargs: Any) -> dict[str, Any]:
        events.append("picker-exited")
        return {
            "action": "new", "project": "example", "is_local": False,
            "machine": "target-wsl", "env": "WSL",
            "options": {"seed_prompt": "literal prompt", "no_mux": True},
        }

    def resolve(req: LaunchRequest, **kwargs: Any) -> tuple[LaunchPlan, int]:
        assert events == ["picker-exited"]
        requests.append(req)
        events.append("packaged")
        return _exec_plan(action="remote", raw={
            "ssh_alias": "target-wsl", "remote_command": "example --new",
        }), 0

    def execute(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        assert events == ["picker-exited", "packaged"]
        assert argv[:2] == ["ssh", "-t"]
        assert "timeout" not in kwargs and "capture_output" not in kwargs
        events.append("ssh")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(runner, "run", picker)
    monkeypatch.setattr(process_priority, "raise_current_process_priority", lambda: None)
    monkeypatch.setattr(process_priority, "restore_normal_process_priority", lambda: None)
    monkeypatch.setattr(terminal_launch, "validate", lambda: None)
    monkeypatch.setattr(entrypoint, "_relocated_launch_script", lambda: None)
    monkeypatch.setattr(entrypoint, "_resolve_for", resolve)
    monkeypatch.setattr(launcher, "_windows_host", lambda: True)
    monkeypatch.setattr(subprocess, "run", execute)
    assert entrypoint._run_production_picker("example") == 0
    assert events == ["picker-exited", "packaged", "ssh"]
    assert requests[0].mode == "new" and requests[0].no_mux
    assert requests[0].seed_prompt == "literal prompt"


def test_remote_action_without_target_is_invalid() -> None:
    plan = _exec_plan(action="remote", cmd=[], raw={})
    le = launcher.compose_launch(plan)
    assert le.kind == "invalid"
    assert launcher.execute(le) == 1


@pytest.fixture
def owner_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    calls: list[list[str]] = []

    def query(project: str | None, args: list[str]) -> dict[str, Any]:
        assert project is None
        assert args == [
            "agent-policy", "check", "--path", str(tmp_path), "--operation", "launch", "--json",
        ]
        calls.append(args)
        return {
            "version": 1, "repository": str(tmp_path), "expose_agent": None,
            "sources": [], "denied_by": [], "allowed": True,
        }

    monkeypatch.setattr(engine_client, "run_json", query)
    yield tmp_path
    assert len(calls) == 1


def test_execute_runs_argv_and_returns_code(owner_workspace: Path) -> None:
    plan = _exec_plan(cmd=[sys.executable, "-c", "import sys; sys.exit(3)"],
                      work_dir=str(owner_workspace), status_path=str(owner_workspace), no_mux=True, env={})
    assert launcher.launch(plan) == 3


def test_execute_success_path(owner_workspace: Path) -> None:
    plan = _exec_plan(cmd=[sys.executable, "-c", "print('ok')"],
                      work_dir=str(owner_workspace), status_path=str(owner_workspace), env={})
    assert launcher.launch(plan) == 0


# --- open_venue (picker-venue-pivots Phase 3) ------------------------------

def test_open_venue_execs_the_provider_copilot_verb(monkeypatch: pytest.MonkeyPatch) -> None:
    from worktree_manager import __main__ as entrypoint

    monkeypatch.setattr(entrypoint, "_relocated_launch_script", lambda: None)
    monkeypatch.setattr(shutil, "which", lambda name: f"/bin/{name}")
    calls: list[list[str]] = []

    class _Proc:
        returncode = 42

    def run(argv: list[str]) -> _Proc:
        calls.append(argv)
        return _Proc()

    monkeypatch.setattr(
        subprocess, "run", run,
    )

    assert launcher.open_venue("agent-codespaces", "my-codespace") == 42
    assert calls == [["/bin/agent-codespaces", "copilot", "my-codespace"]]


def test_open_venue_missing_provider_or_venue_is_an_error(capsys: pytest.CaptureFixture[str]) -> None:
    assert launcher.open_venue("", "my-codespace") == 1
    assert launcher.open_venue("agent-codespaces", "") == 1
    assert "missing provider/venue" in capsys.readouterr().out


def test_open_venue_provider_not_on_path_is_an_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert launcher.open_venue("agent-codespaces", "my-codespace") == 1
    assert "not on PATH" in capsys.readouterr().out
