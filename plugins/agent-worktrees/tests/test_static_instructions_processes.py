"""Native ownership across Bridge -> Worktrees -> captured cleanup Git descendants."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import os
from pathlib import Path
import signal
import sys
import time

import pytest

pytestmark = [
    pytest.mark.portfolio_tier("T2"),
    pytest.mark.effect("process"),
    pytest.mark.effect("filesystem"),
    pytest.mark.skipif(
        sys.platform != "linux" or not hasattr(os, "pidfd_open"),
        reason="native Linux process-group and identity-safe cleanup required",
    ),
]

_FIXTURE = (
    "import json,os,pathlib,subprocess,sys,time\n"
    "child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)'])\n"
    "members=[(p,pathlib.Path(f'/proc/{p}/stat').read_text().rsplit(')',1)[1].split()[19]) "
    "for p in (os.getpid(),child.pid)]\n"
    "path=pathlib.Path(sys.argv[1]);stage=path.with_suffix('.new')\n"
    "stage.write_text(json.dumps({'group':os.getpgrp(),'owner':os.getppid(),'members':members}))\n"
    "os.replace(stage,path)\n"
    "time.sleep(30)\n"
)
_DRIVER = (
    "import os,pathlib,sys,threading,time\n"
    "from agent_worktrees import static_instructions as s,push_timeout as p\n"
    "assert not os.environ.get('COPILOT_EXTENSIONS_TEST_CONTAINED')\n"
    "original=p.run_bounded\n"
    "def run(cmd,**kw):\n"
    " assert kw['inherit_process_group'] is True\n"
    " return original([sys.executable,'-c',sys.argv[1],sys.argv[2]],**kw)\n"
    "p.run_bounded=run\n"
    "def failure():\n"
    " while not pathlib.Path(sys.argv[3]).exists(): time.sleep(.01)\n"
    " os._exit(23)\n"
    "threading.Thread(target=failure,daemon=True).start()\n"
    "s._git(pathlib.Path.cwd(),'status',deadline=None)\n"
)


def _live(pid: int, started: str) -> bool:
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except (FileNotFoundError, ProcessLookupError):
        # A process that exits while /proc is read is no longer live.
        return False
    return fields[19] == started and fields[0] != "Z"


def _own_group() -> int:
    if sys.platform == "win32":
        raise RuntimeError("POSIX process groups are unavailable")
    return os.getpgrp()


@pytest.mark.parametrize("ending", ["cancel", "owner-failure"])
def test_bridge_owner_retires_nested_cleanup_git(tmp_path: Path, ending: str) -> None:
    repo = Path(__file__).resolve().parents[3]
    source = repo / "plugins/agent-bridge/src/agent_bridge/local_cache_refresh.py"
    spec = importlib.util.spec_from_file_location("native_bridge_preparation", source)
    assert spec is not None and spec.loader is not None
    bridge = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = bridge
    spec.loader.exec_module(bridge)
    ready, fail = tmp_path / "ready.json", tmp_path / "fail"
    env = dict(os.environ, WORKTREE_MANAGER_ENGINE_OWNS_PROCESS_GROUP="1")
    env.pop("COPILOT_EXTENSIONS_TEST_CONTAINED", None)
    env["PYTHONPATH"] = str(repo / "plugins/agent-worktrees/src")
    members: list[tuple[int, str]] = []

    def record(raw: str) -> None:
        members.extend((int(pid), str(started)) for pid, started in json.loads(raw)["members"])

    async def exercise() -> None:
        task = asyncio.create_task(bridge._run_bounded_result(
            [sys.executable, "-c", _DRIVER, _FIXTURE, str(ready), str(fail)],
            timeout=10, env=env, retire_group=True,
        ))
        try:
            until = time.monotonic() + 5
            while not ready.exists() and time.monotonic() < until:
                await asyncio.sleep(.02)
            assert ready.exists(), "nested Git fixture did not start"
            raw = ready.read_text()
            record(raw)
            data = json.loads(raw)
            assert data["group"] == data["owner"] != _own_group()
            if ending == "cancel":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                fail.touch()
                assert (await task).returncode == 23
            until = time.monotonic() + 2
            while any(_live(pid, started) for pid, started in members) and time.monotonic() < until:
                await asyncio.sleep(.02)
            assert not any(_live(pid, started) for pid, started in members)
        finally:
            if not task.done():
                task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    try:
        asyncio.run(exercise())
    finally:
        if not members and ready.exists():
            record(ready.read_text())
        _kill(members)


def _kill(members: list[tuple[int, str]]) -> None:
    if sys.platform != "linux":
        return
    for pid, started in members:
        try:
            descriptor = os.pidfd_open(pid)
        except ProcessLookupError:
            continue
        try:
            if _live(pid, started):
                signal.pidfd_send_signal(descriptor, signal.SIGKILL)
        finally:
            os.close(descriptor)
