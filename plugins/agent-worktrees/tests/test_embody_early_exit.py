"""Fixture-only tests of startup failures correlated to the current launch."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from agent_procutil import owned_process

from agent_worktrees import activity, embody_receipt, output, tracking
from agent_worktrees import config as cfg


@pytest.mark.parametrize("explicit", [False, True])
def test_wsl_setup_prefers_native_user_install_unless_explicitly_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit: bool,
) -> None:
    if os.name == "nt":
        git = shutil.which("git.exe")
        bash = Path(git).parent.parent / "bin" / "bash.exe" if git else None
        if bash is None or not bash.is_file():
            pytest.skip("Git for Windows Bash unavailable")
        utilities = str(bash.parent.parent / "usr" / "bin")
    else:
        bash = Path(shutil.which("bash") or "/bin/bash")
        utilities = "/usr/bin"
    home = tmp_path / "home"
    native = home / ".local" / "bin" / "copilot"
    shim = tmp_path / "interop" / "copilot"
    for path, label in ((native, "native"), (shim, "explicit")):
        path.parent.mkdir(parents=True)
        path.write_text(f"#!/bin/sh\nprintf '%s\\n' {label}\n", encoding="utf-8")
        path.chmod(0o700)
    monkeypatch.setenv("HOME", home.as_posix())
    monkeypatch.setenv("WSL_DISTRO_NAME", "test")
    monkeypatch.delenv("AGENT_WORKTREES_LAUNCH_RUNTIME_ROOT", raising=False)
    monkeypatch.delenv("AW_PY", raising=False)
    monkeypatch.setenv("PATH", os.pathsep.join((str(shim.parent), utilities, os.environ["PATH"])))
    setup = Path(__file__).resolve().parents[1] / "scripts" / "default-setup.sh"
    cmd = [str(bash), str(setup), "--recovery"]
    if explicit:
        cmd += ["--copilot-path", shim.as_posix()]
    completed = owned_process.run_owned(cmd, timeout=15)
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.splitlines()[-1] == ("explicit" if explicit else "native")


@pytest.mark.parametrize(
    ("exit_code", "matches", "delay", "expected"),
    [(127, True, 0, 127), (127, False, 0, 3), (127, True, 0.3, 127),
     (-1073741819, True, 0, 4), (3221225477, True, 0, 4)],
)
def test_embody_wait_distinguishes_exact_early_exit_from_another_attempt(
    tmp_path: Path, capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    exit_code: int, matches: bool, delay: float, expected: int,
) -> None:
    now = [0.0]
    emitted = False
    observed_launch = ""
    log = tmp_path / "activity.jsonl"
    log.write_bytes(b"\n" * 100_000)
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tmp_path)
    monkeypatch.setattr(activity, "log_path", lambda: log)
    monkeypatch.setattr(tracking, "load_record", lambda _path: SimpleNamespace(
        resolved_head_session=None,
    ))
    monkeypatch.setattr(
        embody_receipt,
        "observe_starting_pane",
        lambda session_name, pane_id, **_kw: {
            "status": "absent",
            "session_name": session_name,
            "pane_id": pane_id,
            "process_alive": False,
        },
    )
    monkeypatch.setattr(time, "monotonic", lambda: now[0])

    def exit_when_due() -> None:
        nonlocal emitted
        if not emitted and now[0] >= delay:
            emitted = True
            activity.log_event(
                "pane_exited", worktree_id="example", source="launcher",
                launch_id=observed_launch if matches else "old", exit_code=str(exit_code),
            )

    def sleep(seconds: float) -> None:
        now[0] += seconds
        exit_when_due()

    monkeypatch.setattr(time, "sleep", sleep)

    def operation(target: dict[str, Any]) -> int:
        nonlocal observed_launch
        env = embody_receipt.launch_environment(target, {"WORKTREE_LAUNCH_ID": "old"})
        observed_launch = env["WORKTREE_LAUNCH_ID"]
        assert observed_launch != "old"
        exit_when_due()
        output._json_output({
            "created": True, "session": "wt-example", "worktree_id": "example",
            "new_pane": "%3", "resume_session": "original",
        })
        return 0

    assert embody_receipt.run(argparse.Namespace(wait_session_timeout=0.5), operation) == expected
    result = json.loads(capfd.readouterr().out)
    assert not result["ok"] and not result["session_verified"]
    assert "launch_exit_observation_id" not in result
    if matches:
        assert now[0] == (0.5 if delay else 0) and result["session_wait"] == "exited"
        assert result["exit_code"] == exit_code and result["launch_log_path"] == str(log)
    else:
        assert now[0] == 0.5 and result["session_wait"] == "timeout"
        assert "exit_code" not in result and "do not create another process" in result["error"]
