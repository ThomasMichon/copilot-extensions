"""Host-only child launch options: inherited-environment unsets and stderr capture."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
from pathlib import Path

import pytest

from agent_remote_driver.session_host import launcher
from agent_remote_driver.session_host.child_io import (
    CHILD_ENV_UNSET_ENV,
    CHILD_STDERR_LOG_ENV,
    stderr_tail,
    take_child_options,
)

_CHILD = """
import json, os, sys
sys.stderr.write("".join(f"noise {i:05d}\\n" for i in range(9000)))
sys.stderr.write("last diagnostic line\\n")
sys.stderr.flush()
names = ("VIRTUAL_ENV", "PYTHONHOME", "KEEP_ME", %r, %r)
print(json.dumps({name: os.environ.get(name) for name in names}), flush=True)
""" % (CHILD_ENV_UNSET_ENV, CHILD_STDERR_LOG_ENV)


def test_take_child_options_unsets_named_variables_and_consumes_the_options() -> None:
    env = {
        "VIRTUAL_ENV": "/venv", "PYTHONHOME": "/home", "KEEP_ME": "1",
        CHILD_ENV_UNSET_ENV: json.dumps(["VIRTUAL_ENV", "PYTHONHOME", "ABSENT"]),
        CHILD_STDERR_LOG_ENV: "/logs/child.log",
    }
    assert take_child_options(env) == "/logs/child.log"
    assert env == {"KEEP_ME": "1"}


@pytest.mark.parametrize("raw", ["not json", '{"VIRTUAL_ENV": 1}', '["ok", 2]'])
def test_take_child_options_refuses_a_malformed_unset_list(raw: str) -> None:
    with pytest.raises(ValueError, match="JSON list of names"):
        take_child_options({CHILD_ENV_UNSET_ENV: raw})


@pytest.mark.asyncio
async def test_spawned_child_drops_unset_variables_and_keeps_a_bounded_private_stderr_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(launcher, "_require_receiving_policy", lambda *_args: None)
    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "bridge-venv"))
    monkeypatch.setenv("PYTHONHOME", str(tmp_path / "bridge-home"))
    log_path = tmp_path / "child-stderr.log"
    proc = await launcher._spawn_child(
        [sys.executable, "-c", _CHILD], str(tmp_path), {
            "KEEP_ME": "kept",
            CHILD_ENV_UNSET_ENV: json.dumps(["VIRTUAL_ENV", "PYTHONHOME"]),
            CHILD_STDERR_LOG_ENV: str(log_path),
        },
    )
    assert proc.stdout is not None and proc.stdin is not None
    seen = json.loads(await asyncio.wait_for(proc.stdout.readline(), 15))
    proc.stdin.close()
    assert await asyncio.wait_for(proc.wait(), 15) == 0
    for _ in range(100):
        if stderr_tail(str(log_path), 1) == "last diagnostic line":
            break
        await asyncio.sleep(0.05)

    assert seen == {
        "VIRTUAL_ENV": None, "PYTHONHOME": None, "KEEP_ME": "kept",
        CHILD_ENV_UNSET_ENV: None, CHILD_STDERR_LOG_ENV: None,
    }
    data = log_path.read_bytes()
    assert 0 < len(data) <= 64 * 1024
    assert not data.startswith(b"noise 00000")
    assert stderr_tail(str(log_path), 2).splitlines() == ["noise 08999", "last diagnostic line"]
    if os.name == "posix":
        assert stat.S_IMODE(log_path.stat().st_mode) == 0o600


def test_stderr_tail_is_empty_without_a_log(tmp_path: Path) -> None:
    assert stderr_tail(None) == ""
    assert stderr_tail(str(tmp_path / "missing.log")) == ""
