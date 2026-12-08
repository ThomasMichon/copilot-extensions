"""A waiting process cannot release the accepted worker's enrollment barrier."""

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

import agent_procutil
import single_instance_lease
import update_driver
from single_instance_lease.operation import OperationLockedError
from update_driver import RequestSpec, TrustedRunner, enqueue, status, wait
from update_driver.automatic_updates import enrollment_custody


def test_waiter_exit_cannot_release_active_engine_enrollment_barrier(area: Path) -> None:
    root, manager = area / "state", area / "manager"
    manager.mkdir()
    started, release = area / "started", area / "release"
    program = (
        "import pathlib,sys,time\n"
        "from update_driver import borrowed_custody\n"
        "with borrowed_custody(root=pathlib.Path(sys.argv[1])) as custody:\n"
        " pathlib.Path(sys.argv[2]).touch()\n"
        " deadline=time.monotonic()+15\n"
        " while not pathlib.Path(sys.argv[3]).exists():\n"
        "  assert time.monotonic()<deadline\n"
        "  time.sleep(.02)\n"
        " custody.assert_owned()\n"
        "sys.exit(37)\n"
    )
    request = enqueue(
        RequestSpec(
            "engine", ("--auto", "--no-manager"), cwd=str(area),
            context=(("WORKTREE_MANAGER_ROOT", str(manager)),),
        ),
        runner=TrustedRunner(
            (sys.executable, "-c", program, str(root), str(started), str(release)),
            str(area), timeout=20,
        ), root=root,
    )
    environment = dict(os.environ)
    paths = []
    for package in (update_driver, agent_procutil, single_instance_lease):
        assert package.__file__ is not None
        paths.append(str(Path(package.__file__).resolve().parent.parent))
    environment["PYTHONPATH"] = os.pathsep.join(paths)
    owner = subprocess.Popen(
        [sys.executable, "-m", "update_driver", "worker", "--root", str(root)],
        cwd=area, env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        **agent_procutil.no_window_kwargs(),
    )
    try:
        deadline = time.monotonic() + 10
        while not started.exists():
            assert owner.poll() is None
            assert time.monotonic() < deadline
            time.sleep(.02)
        caller = subprocess.run(
            [
                sys.executable, "-c",
                "import sys; from pathlib import Path; from update_driver import wait\n"
                "try: wait(sys.argv[2],root=Path(sys.argv[1]),timeout=.1)\n"
                "except TimeoutError: pass\n",
                str(root), request.id,
            ],
            env=environment, capture_output=True, timeout=5,
            **agent_procutil.no_window_kwargs(),
        )
        assert caller.returncode == 0, caller.stderr
        assert owner.poll() is None
        assert status(request.id, root=root).state == "running"
        with pytest.raises(OperationLockedError):
            with enrollment_custody(root=root):
                pytest.fail("the exited waiter released the worker's admission")
        release.touch()
        output = owner.communicate(timeout=20)
        assert owner.returncode == 0, output
        assert wait(request.id, root=root, timeout=1).exit_code == 37
        with enrollment_custody(root=root):
            assert status(request.id, root=root).exit_code == 37
    finally:
        release.touch()
        if owner.poll() is None:
            owner.communicate(timeout=20)
