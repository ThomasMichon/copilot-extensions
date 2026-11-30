"""Tests for the opt-in ``versioned-python-tool`` package manager.

``uv`` and ``run_owned`` are replaced by :class:`FakeUv`, which plays the build /
venv / install / verify steps on disk. Everything above that seam is real: the
kernel leases, slots, completion markers, the atomic selector and cleanup all
come from the plugin's shipped ``versioned_runtime`` helpers.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import agent_procutil
import pytest

from agent_machines import managed_python_tool as T
from agent_machines import managed_python_tool_build as TB
from agent_machines import managed_python_tool_env as TE
from agent_machines import managed_python_tool_model as TM
from agent_machines import managed_python_tool_shims as TS
from agent_machines import package_source
from agent_machines import resources as R
from agent_machines.managed_python_tool_assets import LAUNCHER_PY
from agent_machines.manifest import ManifestError, load_package
from agent_machines.resources import ResourceContext, apply_resources

from ._helpers import base_package, write_package

WIN = os.name == "nt"
PLATFORM = "windows" if WIN else "linux"
SCRIPTS = Path(T.__file__).resolve().parents[2] / "scripts"
ENTRIES = ("demo-a", "demo-b")


class FakeUv:
    """Stands in for ``_run_child``: plays uv build / venv / pip install and the verify step."""

    def __init__(self, rig: Rig, *, real_venv: bool = False) -> None:
        self.rig, self.real_venv = rig, real_venv
        self.calls: list[str] = []
        self.generations: list[str] = []
        #: (step, cwd, argv) of every child, in order
        self.invocations: list[tuple[str, Path, list[str]]] = []
        #: step -> an exception instance to raise, or an int return code to report
        self.fail: dict[str, BaseException | int] = {}
        self.install_effect: Callable[[Path], None] | None = None

    @staticmethod
    def step(argv: list[str]) -> str:
        if Path(argv[0]).name.lower().startswith(("pwsh", "powershell")):
            return "venv"  # Windows: the installer engine's New-SignedVenv
        if argv[1] == "build":
            return "build"
        if argv[1] == "venv":
            return "venv"
        if argv[1:3] == ["pip", "install"]:
            return "pip"
        if argv[1] == "-I":
            return "verify"
        raise AssertionError(f"unexpected child: {argv}")

    def __call__(
        self, argv: list[str], *, cwd: Path, timeout: float, custody: T.Custody,
    ) -> subprocess.CompletedProcess[str]:
        step = self.step(argv)
        self.calls.append(step)
        self.invocations.append((step, cwd, list(argv)))
        assert custody.descriptor >= 0 and custody.root == self.rig.root.resolve()
        self.generations.append(custody.generation)
        outcome = self.fail.get(step)
        if isinstance(outcome, BaseException):
            raise outcome
        if isinstance(outcome, int):
            return subprocess.CompletedProcess(argv, outcome, "out text", "err text")
        getattr(self, f"_{step}")(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    def _build(self, argv: list[str]) -> None:
        out = Path(argv[argv.index("--out-dir") + 1])
        version = self.rig.wheel_version()
        (out / f"demo_tool-{version}-py3-none-any.whl").write_bytes(b"wheel")

    @staticmethod
    def venv_slot(argv: list[str]) -> Path:
        if argv[1] == "venv":
            return Path(argv[2])
        found = re.search(r"-VenvDir '((?:[^']|'')*)'", argv[-1])
        assert found, argv
        return Path(found.group(1).replace("''", "'"))

    @staticmethod
    def venv_request(argv: list[str]) -> str:
        if argv[1] == "venv":
            return argv[argv.index("--python") + 1]
        found = re.search(r"-PythonVersion '((?:[^']|'')*)'", argv[-1])
        assert found, argv
        return found.group(1).replace("''", "'")

    def _venv(self, argv: list[str]) -> None:
        slot = self.venv_slot(argv)
        if self.real_venv:
            subprocess.run(
                [sys.executable, "-m", "venv", "--without-pip", str(slot)],
                check=True, capture_output=True,
            )
            return
        # A present base under the (faked) managed directory: the slot is admitted and launchable.
        home = Path(HOST_PYTHON).parent
        (slot / "pyvenv.cfg").write_text(f"home = {home}\ninclude-system-site-packages = false\n")
        scripts = slot / ("Scripts" if WIN else "bin")
        scripts.mkdir()
        (scripts / ("python.exe" if WIN else "python")).write_text("python")

    def _pip(self, argv: list[str]) -> None:
        python = Path(argv[argv.index("--python") + 1])
        scripts = python.parent
        for entry in ENTRIES:
            exe = scripts / (entry + (".exe" if WIN else ""))
            if self.real_venv:
                if WIN:
                    shutil.copy2(python, exe)
                else:
                    exe.symlink_to(python.name)
            else:
                exe.write_text(self.rig.src.name)
        if self.install_effect:
            self.install_effect(python)

    def _verify(self, argv: list[str]) -> None:
        # A fresh build verifies the exact wheel version; a reused generation passes "-" (unknown).
        assert argv[4] == "demo-tool" and argv[5] in {self.rig.wheel_version(), "-"}, argv


class Rig:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, real_venv: bool = False) -> None:
        self.tmp = tmp_path
        self.src = tmp_path / "proj"
        self.src.mkdir()
        self.root = tmp_path / "root"
        self.bin = tmp_path / "bin"
        self.runtime = TE._load_runtime()
        self.overrides: dict[str, Any] = {}  # declaration fields a test changes (python, entry_points, id, ...)
        self.uv = FakeUv(self, real_venv=real_venv)
        monkeypatch.setattr(TE, "_run_child", self.uv)
        #: what uv's queries answer: the launchers' lookup, the managed directory, slot admission
        self.found: Path | None = Path(HOST_PYTHON)
        self.managed: Path | None = Path(HOST_PYTHON).parent
        self.admit: Callable[[str], bool] = lambda python: Path(python).is_file()
        self.tools = {"uv": "uv", "pwsh": "pwsh", "powershell": "powershell"}
        monkeypatch.setattr(T, "shutil", SimpleNamespace(which=self.tools.get, rmtree=shutil.rmtree))
        monkeypatch.setattr(TE, "_on_path", self.tools.get)
        #: the engine's exact managed patch for an X.Y request (default: the request itself)
        self.exact: Callable[[str], str | None] = lambda request: request
        self.prepared: list[str] = []
        monkeypatch.setattr(TB, "_exact_patch", lambda spec, uv, request: self.exact(request))
        monkeypatch.setattr(TB, "_prepare_python", lambda uv, request: self.prepared.append(request))
        monkeypatch.setattr(TE, "_find_managed", lambda uv, request: self.found)
        monkeypatch.setattr(TE, "_managed_dir", lambda uv: self.managed)
        monkeypatch.setattr(TE, "_resolve_runtime_python", self._resolve)
        self.set_version("0.1.0")

    def _resolve(self, expected: str, *, uv: str) -> str:
        if not self.admit(expected):
            raise RuntimeError(f"uv did not retain {expected}")
        return expected

    def set_version(self, version: str, body: str = "x = 1\n") -> None:
        self._version = version
        (self.src / "pyproject.toml").write_text(
            f'[project]\nname = "demo-tool"\nversion = "{version}"\nrequires-python = ">=3.9"\n', encoding="utf-8",
        )
        (self.src / "demo_tool.py").write_text(body + f"# {version}\n", encoding="utf-8")

    def wheel_version(self) -> str:
        return self._version

    @property
    def declaration(self) -> dict[str, Any]:
        return {
            "type": "package", "id": "demo-tool", "manager": T.MANAGER,
            "source": {"path": str(self.src)}, "entry_points": list(ENTRIES),
            "install_root": str(self.root), **({"bin_dir": str(self.bin)} if self.bin else {}), **self.overrides,
        }

    def reconcile(self, *, dry_run: bool = False, lock_timeout: float = 5.0) -> T.Outcome:
        desired = {k: v for k, v in self.declaration.items() if k != "type"}
        return T.reconcile(desired, platform=PLATFORM, home=self.tmp, dry_run=dry_run, lock_timeout=lock_timeout)

    def slots(self) -> list[str]:
        versions = self.root / "versions"
        return sorted(p.name for p in versions.iterdir()) if versions.is_dir() else []

    def current(self) -> str | None:
        current: str | None = self.runtime.current_version(self.root)
        return current

    def shim(self, entry: str = "demo-a") -> Path:
        return self.bin / (entry + (".cmd" if WIN else ""))

    def tree(self) -> dict[str, tuple[int, int]]:
        found = {}
        for path in sorted(self.tmp.rglob("*")):
            info = path.lstat()
            found[str(path.relative_to(self.tmp))] = (info.st_size, info.st_mtime_ns)
        return found


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Rig:
    return Rig(tmp_path, monkeypatch)


#: An interpreter that is not agent-machines' own environment: the base the test venv was made from.
HOST_PYTHON = str(Path(getattr(sys, "_base_executable", "") or sys.executable).resolve())
#: Selection settings a caller's shell may carry; the shim must not let them reach the lookup.
HOSTILE_SELECTION = {"UV_PYTHON": sys.executable, "UV_NO_MANAGED_PYTHON": "1", "VIRTUAL_ENV": sys.prefix}
#: The module's PATH-only resolver (the Rig replaces ``TE._on_path`` with its own table).
ON_PATH = TE._on_path


_FAKE_UV = '''\
import os, sys
LOG, NAMES, FOUND, CODE, ADMIT, MANAGED = {log!r}, {names!r}, {found!r}, {code!r}, {admit!r}, {managed!r}
args = sys.argv[1:]
lookup = "--system" in args  # the launchers' helper lookup; the launcher's admission has no --system
managed_dir = args[:2] == ["python", "dir"]
with open(LOG, "a", encoding="utf-8") as log:
    log.write(("DIR " if managed_dir else "ARGS " if lookup else "ADMIT ") + " ".join(args) + "\\n")
    log.writelines(f"LEAK {{name}}\\n" for name in NAMES if name in os.environ)
if managed_dir:
    if MANAGED is None:
        sys.exit(2)
    print(MANAGED)
    sys.exit(0)
if lookup:
    if FOUND is None:
        sys.exit(2)
    sys.stdout.write(FOUND + "\\n")
    sys.stdout.flush()
    sys.exit(CODE)
if not ADMIT:
    sys.exit(2)
print(args[-1])
'''


def _fake_uv_on_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, found: str | None = HOST_PYTHON, code: int = 0,
    admit: bool = True, managed: str | None = str(Path(HOST_PYTHON).parent),
) -> Path:
    """Put a ``uv`` first on PATH whose ``python find --system`` answers ``found`` (nothing: exit 2).

    ``found`` is printed even when ``code`` is not 0, as a failing uv may still write to stdout.
    ``python dir`` answers ``managed`` (the managed-Python directory; nothing: exit 2). Any other
    ``python find`` (the launcher's admission of the slot's own interpreter) echoes the
    interpreter it was asked about, or exits 2 when ``admit`` is false. It logs every argv
    (``ARGS`` for the lookup, ``DIR`` and ``ADMIT`` for admission) and any selection variable that
    reached it, so a test can show what was asked without depending on which Pythons uv manages here.
    """
    where = tmp_path / "fake-uv"
    where.mkdir(exist_ok=True)
    log = where / "uv.log"
    names = sorted(HOSTILE_SELECTION | {"PYTHONHOME": "", "PYTHONPATH": ""})
    script = where / "fake_uv.py"
    script.write_text(
        _FAKE_UV.format(log=str(log), names=names, found=found, code=code, admit=admit, managed=managed),
        encoding="utf-8",
    )
    if WIN:  # -I: a caller's PYTHONHOME/PYTHONPATH must not break the fake itself
        wrapper = f'@"{HOST_PYTHON}" -I "{script}" %*\r\n@exit /b %ERRORLEVEL%\r\n'
        (where / "uv.cmd").write_text(wrapper, encoding="utf-8")
    else:
        uv = where / "uv"
        uv.write_text(f'#!/bin/sh\nexec "{HOST_PYTHON}" -I "{script}" "$@"\n', encoding="utf-8")
        uv.chmod(0o755)
    monkeypatch.setenv("PATH", str(where) + os.pathsep + os.environ.get("PATH", ""))
    for name, value in HOSTILE_SELECTION.items():
        monkeypatch.setenv(name, value)
    return log


def _lookups(log: Path) -> list[str]:
    return log.read_text(encoding="utf-8").splitlines() if log.is_file() else []


def _assert_prepared_only_lookup(log: Path, request: str) -> None:
    lines = _lookups(log)
    assert lines and not [line for line in lines if line.startswith("LEAK")], lines
    lookups = [line for line in lines if line.startswith("ARGS")]
    assert lookups, lines
    for line in lookups:
        assert line.startswith("ARGS " + " ".join(T.FIND_ARGS)) and request in line, line
    for line in lines:  # the launcher admits the slot with the shared resolver's own flags
        if line.startswith("ADMIT"):
            assert line.startswith("ADMIT python find --no-project --managed-python --no-python-downloads "), line
        if line.startswith("DIR"):  # and its base against uv's managed directory
            assert line == "DIR python dir", line


# --------------------------------------------------------------------------- #
# Install, no-op and dry-run
# --------------------------------------------------------------------------- #
def test_first_install_builds_a_slot_publishes_launchers_and_switches(rig: Rig) -> None:
    out = rig.reconcile()
    assert (out.action, out.changed) == ("install", True), out.detail
    assert rig.uv.calls == ["build", "venv", "pip", "verify"]
    assert rig.current() == "0.1.0"
    assert rig.slots() == ["0.1.0"]
    assert rig.runtime.is_complete(rig.root, "0.1.0")
    for entry in ENTRIES:
        text = rig.shim(entry).read_text(encoding="utf-8")
        assert f"{T.OWNER_PREFIX}: id=demo-tool root={rig.root.resolve()} entry={entry}" in text
    launchers = _launcher_dir(rig)
    assert launchers.parent == rig.root / T.LAUNCHERS_DIR and (launchers / "launcher.py").is_file()
    assert (launchers / "versioned_runtime.py").read_bytes() == (
        SCRIPTS / "versioned_runtime.py"
    ).read_bytes()


def test_a_current_install_is_a_no_op_that_takes_no_lock_and_writes_nothing(rig: Rig) -> None:
    assert rig.reconcile().action == "install"
    before, calls = rig.tree(), list(rig.uv.calls)
    out = rig.reconcile()
    assert (out.action, out.changed) == ("none", False)
    assert rig.uv.calls == calls
    assert rig.tree() == before


def test_dry_run_writes_nothing_before_and_after_an_install(rig: Rig) -> None:
    before = rig.tree()
    out = rig.reconcile(dry_run=True)
    assert (out.action, out.changed) == ("install", True) and "would install" in out.detail
    assert rig.tree() == before and not rig.root.exists() and not rig.bin.exists()
    assert rig.uv.calls == []
    rig.reconcile()
    rig.set_version("0.2.0")
    snapshot, calls = rig.tree(), list(rig.uv.calls)
    out = rig.reconcile(dry_run=True)
    assert out.action == "update" and "would update" in out.detail
    assert rig.tree() == snapshot and rig.uv.calls == calls and rig.current() == "0.1.0"


def test_a_source_change_without_a_version_bump_installs_a_new_generation(rig: Rig) -> None:
    rig.reconcile()
    rig.set_version("0.1.0", body="x = 2\n")
    out = rig.reconcile()
    assert out.action == "update", out.detail
    assert (rig.current() or "").startswith("0.1.0+repair.")  # the 0.1.0 slot holds different content
    assert rig.slots()[0] == "0.1.0"  # kept as the previous generation


def test_the_candidate_is_built_under_its_own_construction_custody(rig: Rig) -> None:
    rig.reconcile()
    assert set(rig.uv.generations) == {"0.1.0"}


# --------------------------------------------------------------------------- #
# Contention and hard-kill
# --------------------------------------------------------------------------- #
HOLDER = """
import importlib.util, sys, time
from pathlib import Path
spec = importlib.util.spec_from_file_location("rt", sys.argv[2])
rt = importlib.util.module_from_spec(spec)
sys.modules["rt"] = rt
spec.loader.exec_module(rt)
with rt._kernel_lease(Path(sys.argv[1]), "install", kind="reconcile", shared=False, timeout=10):
    print("locked", flush=True)
    time.sleep(120)
"""


def _first_line(proc: subprocess.Popen[str], timeout: float = 30.0) -> str:
    assert proc.stdout is not None
    stream = proc.stdout
    box: list[str] = []
    reader = threading.Thread(target=lambda: box.append(stream.readline()), daemon=True)
    reader.start()
    reader.join(timeout)
    assert box, "no output within the timeout"
    return box[0].strip()


def _kill_tree(proc: subprocess.Popen[str]) -> None:
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
    else:
        os.killpg(proc.pid, signal.SIGKILL)
    proc.wait(timeout=30)


def test_concurrent_reconcile_is_blocked_and_a_hard_killed_holder_releases_the_lock(rig: Rig) -> None:
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(rig.root.resolve()), str(SCRIPTS / "versioned_runtime.py")],
        stdout=subprocess.PIPE, text=True, start_new_session=not WIN,
    )
    try:
        assert _first_line(holder) == "locked"
        out = rig.reconcile(lock_timeout=0.3)
        assert out.action == "blocked" and "another reconcile holds the install lock" in out.detail
        assert rig.uv.calls == [] and rig.slots() == [] and not rig.shim().exists()
    finally:
        _kill_tree(holder)  # a hard kill: no cleanup code runs in the holder
    out = rig.reconcile(lock_timeout=10)  # the OS released the lock; no stale-lock logic is involved
    assert out.action == "install", out.detail
    assert rig.current() == "0.1.0"


def test_a_reconcile_that_waited_rechecks_under_the_lock_and_does_not_rebuild(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_plan = T._plan
    state = {"racing": False}

    def plan_then_lose_the_race(runtime: Any, spec: T.ToolSpec, payload_hash: str, uv: str) -> T.Plan:
        plan = real_plan(runtime, spec, payload_hash, uv)
        if not state["racing"]:
            state["racing"] = True
            assert rig.reconcile().action == "install"  # another reconcile finishes first
        return plan  # the first, unlocked answer is now stale

    monkeypatch.setattr(T, "_plan", plan_then_lose_the_race)
    out = rig.reconcile()
    assert out.action == "none" and "concurrent reconcile" in out.detail
    assert rig.uv.calls == ["build", "venv", "pip", "verify"]  # one build in total, not two


# --------------------------------------------------------------------------- #
# Failures keep the previous selection
# --------------------------------------------------------------------------- #
def _installed_then_bumped(rig: Rig) -> dict[str, Any]:
    assert rig.reconcile().action == "install"
    rig.set_version("0.2.0")
    return {"selected": rig.current(), "shims": {e: rig.shim(e).read_bytes() for e in ENTRIES}}


@pytest.mark.parametrize("step", ["build", "venv", "pip", "verify"])
def test_a_settled_failure_keeps_the_previous_selection_and_discards_the_candidate(
    rig: Rig, step: str,
) -> None:
    before = _installed_then_bumped(rig)
    rig.uv.fail[step] = 2
    out = rig.reconcile()
    assert out.action == "error" and "exited 2" in out.detail and "out text" in out.detail
    assert rig.current() == before["selected"] == "0.1.0"
    assert {e: rig.shim(e).read_bytes() for e in ENTRIES} == before["shims"]
    assert rig.slots() == ["0.1.0"]  # the failed candidate was discarded, the selection untouched
    rig.uv.fail.clear()
    assert rig.reconcile().action == "update" and rig.current() == "0.2.0"


def test_a_missing_entry_point_fails_verification_without_switching(rig: Rig) -> None:
    rig.reconcile()
    rig.set_version("0.2.0")
    rig.uv.install_effect = lambda python: (python.parent / ("demo-b" + (".exe" if WIN else ""))).unlink()
    out = rig.reconcile()
    assert out.action == "error" and "entry point demo-b was not installed" in out.detail
    assert rig.current() == "0.1.0" and rig.slots() == ["0.1.0"]


@pytest.mark.parametrize(
    ("step", "failure"),
    [
        ("pip", RuntimeError("stop API failed")),
        ("build", OSError("job terminate failed")),
        ("verify", PermissionError("cannot signal the process tree")),
    ],
)
def test_an_unconfirmed_stop_never_switches_or_deletes_the_candidate(
    rig: Rig, step: str, failure: BaseException,
) -> None:
    before = _installed_then_bumped(rig)
    rig.uv.fail[step] = failure
    out = rig.reconcile()
    assert out.action == "error" and "could not be confirmed stopped" in out.detail
    assert rig.current() == before["selected"] == "0.1.0"
    assert {e: rig.shim(e).read_bytes() for e in ENTRIES} == before["shims"]
    assert rig.slots() == ["0.1.0", "0.2.0"]  # the unconfirmed candidate is kept untouched
    assert str(rig.root / "versions" / "0.2.0") in out.detail
    rig.uv.fail.clear()
    out = rig.reconcile()  # the retry builds a new generation and never reuses the kept slot
    assert out.action == "update", out.detail
    assert (rig.current() or "").startswith("0.2.0+repair.")
    assert "0.2.0" not in rig.slots()  # once idle (its owner is gone) cleanup reclaims it


def test_a_pipe_less_grandchild_still_running_from_the_candidate_blocks_publication(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = _installed_then_bumped(rig)
    monkeypatch.setattr(rig.runtime, "_versions_with_live_process", lambda root, **kw: {"0.2.0"})
    out = rig.reconcile()
    assert out.action == "error" and "still running from candidate" in out.detail
    assert rig.current() == before["selected"] == "0.1.0"
    assert (rig.root / "versions" / "0.2.0").is_dir()
    assert not rig.runtime.is_complete(rig.root, "0.2.0")  # never published


def test_run_child_settles_or_leaves_unconfirmed_as_the_owned_runner_reports(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    class ChildTimeoutExpired(subprocess.TimeoutExpired):
        pass

    class ChildLaunchError(RuntimeError):
        pass

    seen: dict[str, Any] = {}
    mode: dict[str, Any] = {}

    def run_owned(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.update(kwargs)
        failure = mode.get("raise")
        if failure:
            raise failure
        return subprocess.CompletedProcess(argv, 0, "ok", "")

    owned = SimpleNamespace(run_owned=run_owned, ChildTimeoutExpired=ChildTimeoutExpired,
                            ChildLaunchError=ChildLaunchError)
    monkeypatch.undo()  # use the real _run_child, not the fake
    monkeypatch.setattr(TE, "_owned_module", lambda *scripts: owned)
    runtime = TE._load_runtime()
    custody = T.Custody(runtime, rig.root, "0.1.0", 7)
    result = TE._run_child(["uv", "x"], cwd=rig.tmp, timeout=5.0, custody=custody)
    assert result.stdout == "ok"
    assert seen["construction_fd"] == 7 and seen["runtime_root"] == rig.root
    assert seen["runtime_version"] == "0.1.0" and seen["runtime_path"] == Path(str(runtime.__file__))
    for failure in (
        subprocess.CalledProcessError(3, ["uv"], "o", "e"),
        ChildTimeoutExpired(["uv"], 5, "o", "e"),
        ChildLaunchError("no exe"),
    ):
        mode["raise"] = failure
        with pytest.raises(T.ChildFailed):  # the tree is confirmed stopped: a settled failure
            TE._run_child(["uv", "x"], cwd=rig.tmp, timeout=5.0, custody=custody)
    mode["raise"] = RuntimeError("stop API error")
    with pytest.raises(RuntimeError, match="stop API error"):  # untranslated: unconfirmed
        TE._run_child(["uv", "x"], cwd=rig.tmp, timeout=5.0, custody=custody)


# --------------------------------------------------------------------------- #
# Cleanup (GC)
# --------------------------------------------------------------------------- #
def test_cleanup_keeps_current_rollback_and_leased_slots_and_reclaims_idle_ones(rig: Rig) -> None:
    rig.reconcile()  # 0.1.0
    rig.set_version("0.2.0")
    rig.reconcile()
    assert rig.slots() == ["0.1.0", "0.2.0"]  # 0.1.0 is the rollback-retained slot
    with rig.runtime.retention_lease(rig.root, "0.1.0"):  # what a running launcher holds
        rig.set_version("0.3.0")
        rig.reconcile()
        assert rig.slots() == ["0.1.0", "0.2.0", "0.3.0"]  # 0.1.0 is leased, so it was skipped
        assert rig.current() == "0.3.0"
    rig.set_version("0.4.0")
    out = rig.reconcile()
    assert rig.slots() == ["0.3.0", "0.4.0"], out.detail  # idle 0.1.0 / 0.2.0 reclaimed
    assert "removed idle generations" in out.detail


def test_cleanup_never_touches_an_owned_unfinished_candidate_and_reclaims_it_after_exit(rig: Rig) -> None:
    rig.reconcile()
    stray = rig.root / "versions" / ("0.9.0+repair." + "a" * 32)  # a candidate a guardian still owns
    stray.mkdir()
    (stray / "partial.txt").write_text("still being written")
    with rig.runtime.construction_lease(rig.root, stray.name):
        rig.set_version("0.2.0")
        rig.reconcile()
        assert (stray / "partial.txt").read_text() == "still being written"
    rig.set_version("0.3.0")
    rig.reconcile()
    assert not stray.exists()  # its owner exited, so cleanup reclaimed it


# --------------------------------------------------------------------------- #
# Shared entry directory
# --------------------------------------------------------------------------- #
def test_a_foreign_launcher_is_never_overwritten(rig: Rig) -> None:
    rig.bin.mkdir()
    rig.shim("demo-a").write_text("echo not ours", encoding="utf-8")
    out = rig.reconcile()
    assert out.action == "blocked" and "not owned by this install" in out.detail
    assert rig.shim("demo-a").read_text() == "echo not ours"
    assert rig.uv.calls == [] and not rig.root.exists()  # refused before any change


@pytest.mark.skipif(not WIN, reason="PATHEXT shadowing is Windows-only")
def test_a_legacy_exe_that_would_shadow_a_launcher_is_not_ours_and_blocks(rig: Rig) -> None:
    rig.bin.mkdir()
    (rig.bin / "demo-b.exe").write_bytes(b"MZ")
    out = rig.reconcile()
    assert out.action == "blocked" and "demo-b.exe" in out.detail
    assert (rig.bin / "demo-b.exe").read_bytes() == b"MZ" and rig.uv.calls == []


def test_a_launcher_of_another_install_root_is_foreign(rig: Rig) -> None:
    rig.reconcile()
    other = rig.shim("demo-a")
    other.write_text(other.read_text().replace(str(rig.root.resolve()), str(rig.tmp / "elsewhere")))
    out = rig.reconcile()
    assert out.action == "blocked" and "not owned by this install" in out.detail


def test_a_stale_own_launcher_is_repaired_without_a_rebuild(rig: Rig) -> None:
    rig.reconcile()
    good = rig.shim("demo-a").read_text()
    stale = good.replace("current-version", "old-selector")
    rig.shim("demo-a").write_text(stale)
    calls = list(rig.uv.calls)
    out = rig.reconcile()
    assert out.action == "repair" and rig.shim("demo-a").read_text() == good
    # no rebuild: the generation is reused, and verified like a fresh one before launchers are republished
    assert rig.uv.calls == [*calls, "verify"] and rig.current() == "0.1.0"


# --------------------------------------------------------------------------- #
# A running tool keeps its slot; a new start picks the new one (real launcher)
# --------------------------------------------------------------------------- #
PROBE = """
import sys, time
print(sys.prefix, flush=True)
if len(sys.argv) > 1:
    time.sleep(120)
"""


def test_after_a_switch_an_old_process_keeps_its_slot_and_a_new_start_uses_the_new_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = Rig(tmp_path, monkeypatch, real_venv=True)
    lookup = _fake_uv_on_path(tmp_path, monkeypatch)
    probe = tmp_path / "probe.py"
    probe.write_text(PROBE)
    assert rig.reconcile().action == "install"

    def start(*args: str) -> subprocess.Popen[str]:
        return subprocess.Popen(
            [str(rig.shim()), str(probe), *args], stdout=subprocess.PIPE, text=True,
            start_new_session=not WIN,
        )

    old = start("sleep")
    try:
        assert Path(_first_line(old)).name == "0.1.0"  # resolved once, from the then-current slot
        rig.set_version("0.2.0")
        assert rig.reconcile().action == "update"
        rig.set_version("0.3.0")
        assert rig.reconcile().action == "update"
        assert rig.current() == "0.3.0"
        assert "0.1.0" in rig.slots()  # the running launcher's lease (and process) protect it
        assert old.poll() is None  # the old process was not disturbed by either switch
        fresh = start()
        assert Path(_first_line(fresh)).name == "0.3.0"  # a new start picks the new slot
        fresh.wait(timeout=30)
    finally:
        _kill_tree(old)
    _assert_prepared_only_lookup(lookup, ">=3.9")  # each start asked uv for the project's managed Python
    assert len([line for line in _lookups(lookup) if line.startswith("ARGS")]) == 2
    rig.set_version("0.4.0")
    assert rig.reconcile().action == "update"
    assert "0.1.0" not in rig.slots()  # once the old process exited, cleanup reclaimed it


# --------------------------------------------------------------------------- #
# Review fixes: deployed layout, ownership, launcher publication, reuse, ordering,
# unsupported input and staging
# --------------------------------------------------------------------------- #
def _installed_layout(tmp_path: Path) -> tuple[Path, Path]:
    """A copy of the package as a runtime environment holds it, next to a separate payload."""
    site = tmp_path / "site-packages"
    shutil.copytree(
        Path(T.__file__).resolve().parent, site / "agent_machines",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    shutil.copytree(  # a declared runtime dependency, installed beside the package
        Path(agent_procutil.__file__).resolve().parent, site / "agent_procutil",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    payload = tmp_path / "payload"
    (payload / "scripts").mkdir(parents=True)
    for name in TM._REQUIRED_HELPERS:
        shutil.copy2(SCRIPTS / name, payload / "scripts" / name)
    (payload / "plugin.json").write_text("{}", encoding="utf-8")
    return site, payload


def _run_installed(
    site: Path, code: str, payload: Path | None = None, *, extra: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k != T.PAYLOAD_ROOT_ENV}
    env["PYTHONPATH"] = os.pathsep.join([str(site), *sys.path])  # the installed copy resolves first
    if payload is not None:
        env[T.PAYLOAD_ROOT_ENV] = str(payload)
    env.update(extra or {})
    return subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=300,
    )


def test_the_helpers_resolve_from_the_deployed_payload_not_from_the_installed_package(
    tmp_path: Path,
) -> None:
    site, payload = _installed_layout(tmp_path)
    code = (
        "import json, agent_machines.managed_python_tool as T\n"
        "import agent_machines.managed_python_tool_env as TE\n"
        "runtime = TE._load_runtime()\n"
        "print(json.dumps([T.__file__, str(TE._scripts_dir()), runtime.__file__]))\n"
    )
    done = _run_installed(site, code, payload)
    assert done.returncode == 0, done.stderr
    module, scripts, runtime = json.loads(done.stdout)
    assert Path(module).is_relative_to(site)  # really the installed copy, not the source tree
    assert Path(scripts) == payload / "scripts"
    assert Path(runtime).is_relative_to(payload / "scripts")


def test_without_a_payload_the_installed_package_says_where_it_looked(tmp_path: Path) -> None:
    site, _payload = _installed_layout(tmp_path)
    (tmp_path / "scripts").mkdir()  # the source-tree guess holds only part of the helper family
    shutil.copy2(SCRIPTS / "versioned_runtime.py", tmp_path / "scripts" / "versioned_runtime.py")
    code = (
        "import agent_machines.managed_python_tool as T\n"
        "import agent_machines.managed_python_tool_env as TE\n"
        "try:\n"
        "    TE._scripts_dir()\n"
        "except T.ToolError as exc:\n"
        "    print(exc)\n"
    )
    done = _run_installed(site, code)
    assert done.returncode == 0, done.stderr
    assert T.PAYLOAD_ROOT_ENV in done.stdout and str(tmp_path / "scripts") in done.stdout


UV = shutil.which("uv")

#: A PEP 517 backend that ships with the project and needs nothing from an index, so the real-uv
#: test builds, installs and runs a wheel with no network.
BACKEND = '''\
import base64, hashlib, zipfile
from pathlib import Path


def get_requires_for_build_wheel(config_settings=None):
    return []


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    dist = "demo_tool-0.1.0"
    files = {
        "demo_tool.py": Path("demo_tool.py").read_bytes(),
        dist + ".dist-info/METADATA": b"Metadata-Version: 2.1\\nName: demo-tool\\nVersion: 0.1.0\\n",
        dist + ".dist-info/WHEEL": (
            b"Wheel-Version: 1.0\\nGenerator: demo\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n"),
        dist + ".dist-info/entry_points.txt": (
            b"[console_scripts]\\ndemo-a = demo_tool:main\\ndemo-b = demo_tool:main\\n"),
    }
    record = [
        f"{n},sha256={base64.urlsafe_b64encode(hashlib.sha256(d).digest()).rstrip(b'=').decode()},{len(d)}"
        for n, d in files.items()
    ] + [dist + ".dist-info/RECORD,,"]
    files[dist + ".dist-info/RECORD"] = ("\\n".join(record) + "\\n").encode()
    name = dist + "-py3-none-any.whl"
    with zipfile.ZipFile(Path(wheel_directory) / name, "w") as archive:
        for member, data in files.items():
            archive.writestr(member, data)
    return name
'''


def _managed_python_dir() -> Path | None:
    """The uv-managed install directory the test interpreter came from, if it came from one."""
    base = Path(sys.base_prefix)
    return base.parent if base.name.startswith(("cpython-", "pypy-")) else None


# The Windows build runs the installer engine's PowerShell venv construction, beyond the default item deadline.
@pytest.mark.timeout(180)
@pytest.mark.skipif(UV is None, reason="uv is not installed")
def test_a_real_uv_install_works_from_the_installed_layout(tmp_path: Path) -> None:
    managed = _managed_python_dir()
    if managed is None:
        pytest.skip("the test interpreter is not uv-managed, so no managed Python is known to be prepared")
    site, payload = _installed_layout(tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    (project / "pyproject.toml").write_text(
        '[build-system]\nrequires = []\nbuild-backend = "_backend"\nbackend-path = ["."]\n'
        '[project]\nname = "demo-tool"\nversion = "0.1.0"\nrequires-python = ">=3.9"\n', encoding="utf-8",
    )
    (project / "_backend.py").write_text(BACKEND, encoding="utf-8")
    (project / "demo_tool.py").write_text('def main():\n    print("demo-tool 0.1.0")\n', encoding="utf-8")
    root, bin_dir = tmp_path / "root", tmp_path / "bin"
    code = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "import agent_machines.managed_python_tool as T\n"
        "import agent_machines.managed_python_tool_env as TE\n"
        f"desired = {{'id': 'demo-tool', 'manager': T.MANAGER, 'source': {{'path': {str(project)!r}}},\n"
        f"           'entry_points': ['demo-a', 'demo-b'], 'install_root': {str(root)!r},\n"
        f"           'bin_dir': {str(bin_dir)!r}}}\n"
        "plat = 'windows' if TE._windows() else 'linux'\n"
        f"outs = [T.reconcile(desired, platform=plat, home=Path({str(tmp_path)!r}), dry_run=False)\n"
        "        for _ in range(2)]\n"
        "print(json.dumps([T.__file__, [[o.action, o.detail] for o in outs]]))\n"
    )
    # A shell that selects agent-machines' own interpreter (and forbids managed Python) must not
    # change what the install builds on or what a launch runs under.
    hostile = {**HOSTILE_SELECTION, "UV_PYTHON_INSTALL_DIR": str(managed)}
    done = _run_installed(site, code, payload, extra=hostile)
    assert done.returncode == 0, done.stderr
    module, outs = json.loads(done.stdout)
    assert Path(module).is_relative_to(site)
    assert [action for action, _ in outs] == ["install", "none"], outs
    cfg = (root / "versions" / "0.1.0" / "pyvenv.cfg").read_text(encoding="utf-8")
    home = next(line.split("=", 1)[1].strip() for line in cfg.splitlines() if line.startswith("home"))
    assert Path(home).resolve().is_relative_to(managed.resolve()), cfg  # the slot's base is uv-managed
    assert not list(root.glob("launcher*/**/base-python"))  # and no interpreter was recorded
    shim = bin_dir / ("demo-a.cmd" if WIN else "demo-a")
    ran = subprocess.run([str(shim)], capture_output=True, text=True, timeout=120, env={**os.environ, **hostile})
    assert ran.returncode == 0 and ran.stdout.strip() == "demo-tool 0.1.0", ran.stderr
    # The build ran in a staged copy: the project is untouched, and the stage went with the candidate.
    assert sorted(p.name for p in project.iterdir()) == ["_backend.py", "demo_tool.py", "pyproject.toml"]
    assert not any((root / "staging").iterdir())


# --- the install root belongs to one tool -------------------------------------------------- #
def test_a_root_owned_by_another_tool_is_refused_with_no_writes(rig: Rig) -> None:
    assert rig.reconcile().action == "install"
    record = json.loads((rig.root / T.OWNER_FILE).read_text(encoding="utf-8"))
    assert record == {
        "schema": 1, "manager": T.MANAGER, "id": "demo-tool",
        "launchers": sorted(str(rig.shim(entry)) for entry in ("demo-a", "demo-b")),
    }
    before, calls, current = rig.tree(), list(rig.uv.calls), rig.current()
    rig.overrides["id"] = "other-tool"
    for dry_run in (False, True):
        out = rig.reconcile(dry_run=dry_run)
        assert out.action == "blocked" and "belongs to another install" in out.detail
    assert rig.tree() == before and rig.uv.calls == calls and rig.current() == current


def test_a_non_empty_root_without_an_ownership_record_is_refused(rig: Rig) -> None:
    rig.root.mkdir()
    (rig.root / "something.txt").write_text("not ours", encoding="utf-8")
    before = rig.tree()
    out = rig.reconcile()
    assert out.action == "blocked" and "not empty" in out.detail
    assert rig.tree() == before and rig.uv.calls == []


def test_a_root_holding_only_lease_files_is_claimed(rig: Rig) -> None:
    with rig.runtime._kernel_lease(rig.root, "install", kind="reconcile", shared=False, timeout=5):
        pass  # what a crash between taking the lease and recording the owner leaves behind
    assert (rig.root / ".reconcile-leases").is_dir()
    assert rig.reconcile().action == "install"
    assert (rig.root / T.OWNER_FILE).is_file()


# --- shared launcher directory: atomic no-overwrite publish -------------------------------- #
def _tool_spec(tmp_path: Path, name: str, entries: tuple[str, ...] = ("demo-a",)) -> T.ToolSpec:
    return T.ToolSpec(
        name=name, source=tmp_path / "src", entry_points=entries, root=tmp_path / name,
        bin_dir=tmp_path / "bin", python=None,
    )


def test_two_installs_racing_for_one_launcher_name_leave_exactly_one_winner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second = _tool_spec(tmp_path, "tool-a"), _tool_spec(tmp_path, "tool-b")
    real, seen, gate = TS._shim_state, threading.local(), threading.Barrier(2)

    def state(spec: T.ToolSpec, entry: str) -> tuple[str, Path]:
        found = real(spec, entry)
        if not getattr(seen, "waited", False):
            seen.waited = True
            gate.wait(timeout=10)  # both installs have now seen the name as absent
        return found

    monkeypatch.setattr(TS, "_shim_state", state)
    results: dict[str, object] = {}

    def publish(spec: T.ToolSpec) -> None:
        try:
            results[spec.name] = TS._write_shims(spec)
        except T.Blocked as exc:
            results[spec.name] = exc

    threads = [threading.Thread(target=publish, args=(spec,)) for spec in (first, second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    winners = [name for name, result in results.items() if isinstance(result, T.Published)]
    losers = [name for name, result in results.items() if isinstance(result, T.Blocked)]
    assert len(winners) == 1 and len(losers) == 1, results
    assert "created by another install" in str(results[losers[0]])
    shim = tmp_path / "bin" / ("demo-a.cmd" if WIN else "demo-a")
    assert f"id={winners[0]} " in shim.read_text(encoding="utf-8")  # the loser changed nothing
    assert sorted(p.name for p in shim.parent.iterdir()) == [shim.name]  # and left no temp file


def test_a_failed_publish_undoes_the_launchers_it_created_and_restores_those_it_replaced(
    tmp_path: Path,
) -> None:
    spec = _tool_spec(tmp_path, "tool-a", entries=("demo-a", "demo-b", "demo-c"))
    TS._write_shims(spec)
    stale = TS._shim_path(spec, "demo-a")
    old = stale.read_bytes().replace(b"current-version", b"old-selector")
    stale.write_bytes(old)  # ours but outdated: the next publish replaces it
    TS._shim_path(spec, "demo-b").unlink()  # missing: the next publish creates it
    TS._shim_path(spec, "demo-c").write_text("echo not ours", encoding="utf-8")  # foreign: blocks
    with pytest.raises(T.Blocked):
        TS._write_shims(spec)
    assert stale.read_bytes() == old  # replaced, then put back
    assert not TS._shim_path(spec, "demo-b").exists()  # created, then removed
    assert TS._shim_path(spec, "demo-c").read_text(encoding="utf-8") == "echo not ours"


# --- what may be reused ---------------------------------------------------------------------- #
def test_a_changed_interpreter_request_is_a_different_install(rig: Rig) -> None:
    assert rig.reconcile().action == "install"
    first = rig.current()
    rig.overrides["python"] = "3.11"
    out = rig.reconcile()
    assert out.action == "update", out.detail
    venv = [argv for step, _cwd, argv in rig.uv.invocations if step == "venv"][-1]
    assert FakeUv.venv_request(venv) == "3.11"
    assert rig.current() != first and (rig.current() or "").startswith("0.1.0+repair.")
    assert rig.reconcile().action == "none"  # and it is stable afterwards


def test_a_changed_entry_point_list_is_a_different_install(rig: Rig) -> None:
    assert rig.reconcile().action == "install"
    rig.overrides["entry_points"] = ["demo-a"]
    out = rig.reconcile()
    assert out.action == "update", out.detail
    assert rig.reconcile().action == "none"


def test_a_reused_generation_is_verified_before_it_is_selected(rig: Rig) -> None:
    rig.reconcile()  # 0.1.0
    rig.set_version("0.2.0")
    rig.reconcile()  # 0.1.0 is kept as the rollback generation
    rig.set_version("0.1.0")  # the source is back to what the kept generation holds
    before = len(rig.uv.calls)
    out = rig.reconcile()
    assert out.action == "update" and rig.current() == "0.1.0", out.detail
    assert rig.uv.calls[before:] == ["verify"]  # reused without a build, but verified first
    assert rig.uv.invocations[-1][2][5] == "-"  # (the wheel version is not known on reuse)


def test_a_reused_generation_that_does_not_verify_is_rebuilt_not_selected(rig: Rig) -> None:
    rig.reconcile()
    rig.set_version("0.2.0")
    rig.reconcile()
    scripts = rig.root / "versions" / "0.1.0" / ("Scripts" if WIN else "bin")
    (scripts / ("demo-b" + (".exe" if WIN else ""))).unlink()  # the kept generation lost an entry
    rig.set_version("0.1.0")
    out = rig.reconcile()
    assert out.action == "update", out.detail
    assert (rig.current() or "").startswith("0.1.0+repair.")
    assert rig.uv.calls[-5:] == ["verify", "build", "venv", "pip", "verify"]


# --- the selector moves last ------------------------------------------------------------------ #
def test_every_launcher_exists_before_the_selector_moves(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    real = rig.runtime.activate
    seen: dict[str, dict[str, bool]] = {}

    def activate(root: Path, generation: str, **kwargs: Any) -> Any:
        seen["shims"] = {entry: rig.shim(entry).is_file() for entry in ENTRIES}
        return real(root, generation, **kwargs)

    monkeypatch.setattr(rig.runtime, "activate", activate)
    assert rig.reconcile().action == "install"
    assert seen["shims"] == {entry: True for entry in ENTRIES}


def test_a_launcher_lost_to_another_install_keeps_the_old_selection(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig.overrides["entry_points"] = ["demo-a"]
    assert rig.reconcile().action == "install"
    first, old = rig.current(), rig.shim("demo-a").read_bytes()
    rig.overrides["entry_points"] = list(ENTRIES)  # demo-b is new
    real = TS._create_exclusive

    def lose_the_race(path: Path, data: bytes, **kwargs: Any) -> None:
        if path.name.startswith("demo-b"):
            raise FileExistsError(path)  # someone else created it between the check and the publish
        real(path, data, **kwargs)

    monkeypatch.setattr(TS, "_create_exclusive", lose_the_race)
    out = rig.reconcile()
    assert out.action == "blocked" and "created by another install" in out.detail
    assert rig.current() == first and rig.shim("demo-a").read_bytes() == old
    assert not rig.shim("demo-b").exists()


def test_a_failed_switch_undoes_the_launchers_the_run_created(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig.overrides["entry_points"] = ["demo-a"]
    assert rig.reconcile().action == "install"
    first = rig.current()
    rig.overrides["entry_points"] = list(ENTRIES)

    def boom(root: Path, generation: str, **kwargs: object) -> None:
        raise OSError("selector write failed")

    monkeypatch.setattr(rig.runtime, "activate", boom)
    out = rig.reconcile()
    assert out.action == "error" and "selector write failed" in out.detail
    assert rig.current() == first and not rig.shim("demo-b").exists()


def _run_shim(rig: Rig, *args: str, entry: str = "demo-a") -> subprocess.CompletedProcess[str]:
    return subprocess.run([str(rig.shim(entry)), *args], capture_output=True, text=True, timeout=60)


def test_a_failed_switch_to_a_new_launcher_generation_leaves_the_old_command_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = Rig(tmp_path, monkeypatch, real_venv=True)
    _fake_uv_on_path(tmp_path, monkeypatch)
    probe = tmp_path / "probe.py"
    probe.write_text(PROBE)
    assert rig.reconcile().action == "install"
    old_shim, old_dir = rig.shim().read_bytes(), _launcher_dir(rig)
    old_launcher = {p.name: p.read_bytes() for p in old_dir.iterdir()}
    # The next generation's launcher cannot run anything an old launcher hands it.
    monkeypatch.setattr(TS, "LAUNCHER_PY", "import sys\nsys.exit(97)\n")
    rig.set_version("0.2.0")

    def boom(root: Path, generation: str, **kwargs: object) -> None:
        raise OSError("selector write failed")

    monkeypatch.setattr(rig.runtime, "activate", boom)
    out = rig.reconcile()
    assert out.action == "error" and "selector write failed" in out.detail
    assert rig.current() == "0.1.0" and rig.shim().read_bytes() == old_shim
    assert {p.name: p.read_bytes() for p in old_dir.iterdir()} == old_launcher  # never touched
    assert [p.name for p in (rig.root / T.LAUNCHERS_DIR).iterdir()] == [old_dir.name]  # the new one is gone
    done = _run_shim(rig, str(probe))  # the old command, actually run
    assert done.returncode == 0, (done.stdout, done.stderr)
    assert Path(done.stdout.strip()).name == "0.1.0"


def test_launcher_directories_are_collected_only_once_no_launcher_of_ours_runs_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = Rig(tmp_path, monkeypatch, real_venv=True)
    _fake_uv_on_path(tmp_path, monkeypatch)
    probe = tmp_path / "probe.py"
    probe.write_text(PROBE)
    assert rig.reconcile().action == "install"
    first = _launcher_dir(rig)
    legacy = rig.root / T.LEGACY_LAUNCHER_DIR  # the unversioned layout an earlier build wrote
    legacy.mkdir()
    (legacy / "launcher.py").write_text("raise SystemExit(1)\n")
    launcher = LAUNCHER_PY
    monkeypatch.setattr(TS, "LAUNCHER_PY", launcher + "\n# generation 2\n")
    rig.set_version("0.2.0")
    assert rig.reconcile().action == "update"
    second = _launcher_dir(rig)
    assert second != first and first.is_dir()  # kept: a start may have read the replaced launcher
    assert not legacy.exists()  # no launcher of ours runs it
    # A launcher of ours outside the declaration still names its directory, so that one stays.
    rig.overrides["entry_points"] = ["demo-a"]
    monkeypatch.setattr(TS, "LAUNCHER_PY", launcher + "\n# generation 3\n")
    rig.set_version("0.3.0")
    assert rig.reconcile().action == "update"
    third = _launcher_dir(rig)
    assert rig.shim("demo-b").is_file() and _launcher_dir(rig, "demo-b") == second
    assert sorted(p.name for p in (rig.root / T.LAUNCHERS_DIR).iterdir()) == sorted([second.name, third.name])
    done = _run_shim(rig, str(probe))
    assert done.returncode == 0 and Path(done.stdout.strip()).name == "0.3.0", (done.stdout, done.stderr)
    assert rig.reconcile().action == "none"


def test_a_launcher_left_in_a_former_bin_dir_keeps_its_launcher_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = Rig(tmp_path, monkeypatch, real_venv=True)
    _fake_uv_on_path(tmp_path, monkeypatch)
    probe = tmp_path / "probe.py"
    probe.write_text(PROBE)
    assert rig.reconcile().action == "install"
    old_shim, old_dir = rig.shim(), _launcher_dir(rig)
    old_shims = [rig.shim(entry) for entry in ("demo-a", "demo-b")]
    launcher = LAUNCHER_PY
    monkeypatch.setattr(TS, "LAUNCHER_PY", launcher + "\n# generation 2\n")
    rig.bin = tmp_path / "bin2"
    rig.set_version("0.2.0")
    assert rig.reconcile().action == "update"
    assert _launcher_dir(rig) != old_dir and old_dir.is_dir()  # the old bin_dir's launchers still run it
    record = json.loads((rig.root / T.OWNER_FILE).read_text(encoding="utf-8"))
    assert str(old_shim) in record["launchers"] and str(rig.shim()) in record["launchers"]
    done = subprocess.run([str(old_shim), str(probe)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, (done.stdout, done.stderr)
    assert Path(done.stdout.strip()).name == "0.2.0"  # the old command, actually run
    # Once no launcher of ours names it, it is collected and dropped from the record.
    for shim in old_shims:
        shim.unlink()
    monkeypatch.setattr(TS, "LAUNCHER_PY", launcher + "\n# generation 3\n")
    rig.set_version("0.3.0")
    assert rig.reconcile().action == "update"
    assert not old_dir.exists()
    record = json.loads((rig.root / T.OWNER_FILE).read_text(encoding="utf-8"))
    assert not any(Path(p).parent == tmp_path / "bin" for p in record["launchers"])


def test_launcher_directories_are_kept_when_a_recorded_launcher_cannot_be_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = Rig(tmp_path, monkeypatch, real_venv=True)
    _fake_uv_on_path(tmp_path, monkeypatch)
    assert rig.reconcile().action == "install"
    old_shim, old_dir = rig.shim(), _launcher_dir(rig)
    monkeypatch.setattr(TS, "LAUNCHER_PY", LAUNCHER_PY + "\n# generation 2\n")
    rig.bin = tmp_path / "bin2"
    rig.set_version("0.2.0")
    assert rig.reconcile().action == "update"
    real = TS._launcher_text

    def unreadable(path: Path) -> str | None:
        if Path(path).parent == old_shim.parent:
            raise PermissionError(13, "access denied", str(path))
        return real(path)

    monkeypatch.setattr(TS, "_launcher_text", unreadable)
    monkeypatch.setattr(TS, "LAUNCHER_PY", LAUNCHER_PY + "\n# generation 3\n")
    rig.set_version("0.3.0")
    assert rig.reconcile().action == "update"
    assert old_dir.is_dir()  # what the unchecked launcher runs is unknown: nothing is collected
    record = json.loads((rig.root / T.OWNER_FILE).read_text(encoding="utf-8"))
    assert str(old_shim) in record["launchers"]  # still known for the next reconcile


def test_an_ownership_record_from_before_launchers_were_recorded_pins_their_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = Rig(tmp_path, monkeypatch, real_venv=True)
    _fake_uv_on_path(tmp_path, monkeypatch)
    probe = tmp_path / "probe.py"
    probe.write_text(PROBE)
    assert rig.reconcile().action == "install"
    old_shim, old_dir = rig.shim(), _launcher_dir(rig)
    # The record an earlier build wrote: it never listed the launchers it published.
    (rig.root / T.OWNER_FILE).write_text(
        json.dumps({"schema": 1, "manager": T.MANAGER, "id": "demo-tool"}), encoding="utf-8",
    )
    launcher = LAUNCHER_PY
    rig.bin = tmp_path / "bin2"
    for generation, version in ((2, "0.2.0"), (3, "0.3.0")):
        monkeypatch.setattr(TS, "LAUNCHER_PY", launcher + f"\n# generation {generation}\n")
        rig.set_version(version)
        assert rig.reconcile().action == "update"
        assert old_dir.is_dir()  # what the unrecorded launchers run is unknown: never collected
        record = json.loads((rig.root / T.OWNER_FILE).read_text(encoding="utf-8"))
        assert f"{T.LAUNCHERS_DIR}/{old_dir.name}" in record["pinned_launchers"]
        assert str(old_shim) not in record["launchers"]
        done = subprocess.run([str(old_shim), str(probe)], capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, (done.stdout, done.stderr)
        assert Path(done.stdout.strip()).name == version  # the old command, actually run


def test_launchers_published_through_a_relative_bin_dir_are_recorded_by_absolute_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = Rig(tmp_path, monkeypatch, real_venv=True)
    _fake_uv_on_path(tmp_path, monkeypatch)
    probe = tmp_path / "probe.py"
    probe.write_text(PROBE)
    rig.bin = None  # type: ignore[assignment]  # the bin_dir comes from UV_TOOL_BIN_DIR
    monkeypatch.setenv("UV_TOOL_BIN_DIR", "rel-bin")
    monkeypatch.delenv("XDG_BIN_HOME", raising=False)
    first, second = tmp_path / "cwd1", tmp_path / "cwd2"
    first.mkdir()
    second.mkdir()
    monkeypatch.chdir(first)
    assert rig.reconcile().action == "install"
    old_shim = first / "rel-bin" / ("demo-a.cmd" if WIN else "demo-a")
    old_dir = rig.root / _launcher_ref_of(old_shim)
    record = json.loads((rig.root / T.OWNER_FILE).read_text(encoding="utf-8"))
    assert str(old_shim) in record["launchers"] and all(Path(p).is_absolute() for p in record["launchers"])
    monkeypatch.chdir(second)  # the same relative value now names another directory
    monkeypatch.setattr(TS, "LAUNCHER_PY", LAUNCHER_PY + "\n# generation 2\n")
    rig.set_version("0.2.0")
    assert rig.reconcile().action == "update"
    assert (second / "rel-bin" / old_shim.name).is_file()
    assert old_dir.is_dir()  # the launchers left in cwd1's rel-bin still run it
    done = subprocess.run([str(old_shim), str(probe)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, (done.stdout, done.stderr)
    assert Path(done.stdout.strip()).name == "0.2.0"  # the old command, actually run


def _launcher_ref_of(shim: Path) -> str:
    ref = TS._launcher_ref(shim.read_bytes())
    assert ref is not None
    return ref


def test_a_launcher_whose_resolved_generation_was_collected_repins_under_the_managed_interpreter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = Rig(tmp_path, monkeypatch, real_venv=True)
    probe = tmp_path / "probe.py"
    probe.write_text(PROBE)
    for version in ("0.1.0", "0.2.0", "0.3.0"):
        rig.set_version(version)
        assert rig.reconcile().action in {"install", "update"}
    assert "0.1.0" not in rig.slots()  # collected: neither current nor the rollback generation
    assert not list(rig.root.glob("launcher*/**/base-python"))  # no recorded interpreter to fall back on
    lookup = _fake_uv_on_path(tmp_path, monkeypatch)
    done = _launch(rig, "0.1.0", str(probe))  # what a shim that read "0.1.0" before the collection would run
    assert done.returncode == 0, done.stderr  # re-resolved before anything of the tool started
    assert Path(done.stdout.strip()).name == "0.3.0"
    assert [line for line in _lookups(lookup) if line.startswith("ADMIT")]  # the repinned slot was admitted


@pytest.mark.skipif(not WIN, reason="removes the interpreter a POSIX entry symlinks to")
def test_the_shim_starts_the_launcher_without_the_slots_interpreter_and_reports_it_broken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = Rig(tmp_path, monkeypatch, real_venv=True)
    lookup = _fake_uv_on_path(tmp_path, monkeypatch)
    probe = tmp_path / "probe.py"
    probe.write_text(PROBE)
    assert rig.reconcile().action == "install"
    (rig.root / "versions" / "0.1.0" / "Scripts" / "python.exe").unlink()  # the slot's python is gone
    done = subprocess.run([str(rig.shim()), str(probe)], capture_output=True, text=True, timeout=60)
    # The managed interpreter uv found still started the launcher, which refuses the broken slot.
    assert done.returncode == T.EXIT_BROKEN_SLOT, (done.stdout, done.stderr)
    assert "broken" in done.stderr and "agent-machines restore" in done.stderr and not done.stdout
    _assert_prepared_only_lookup(lookup, ">=3.9")
    assert rig.reconcile().action == "repair"  # what the launch told the user to run repairs it
    done = subprocess.run([str(rig.shim()), str(probe)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert Path(done.stdout.strip()).name.startswith("0.1.0+repair.")


# --- the project's uv-managed Python: prepared on install, found (never fetched) on launch ---- #
def test_construction_asks_uv_for_managed_python_matching_the_project(rig: Rig) -> None:
    assert rig.reconcile().action == "install"
    argv = {step: args for step, _cwd, args in rig.uv.invocations}
    build = argv["build"]
    assert build[build.index("--managed-python") + 1:][:2] == ["--python", ">=3.9"], build
    _assert_managed_venv(argv["venv"], ">=3.9")
    rig.overrides["python"] = "3.11"  # an explicit option narrows the project's own requirement
    assert rig.reconcile().action == "update"
    _assert_managed_venv([args for step, _cwd, args in rig.uv.invocations if step == "venv"][-1], "3.11")


def _assert_managed_venv(argv: list[str], request: str) -> None:
    """The slot is built by the installer engine's managed-only venv form, for ``request``."""
    assert FakeUv.venv_request(argv) == request, argv
    if not WIN:
        assert argv[1] == "venv" and argv[3:] == ["--managed-python", "--python", request], argv
        return
    script = argv[-1]
    assert Path(argv[0]).name in {"pwsh", "powershell"}
    assert argv[1:-1] == ["-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command"]
    assert "$ErrorActionPreference = 'Continue'" in script and "exit 1" in script
    assert f". '{SCRIPTS / T.ENGINE_SCRIPT}'".lower() in script.lower(), script
    assert "New-SignedVenv " in script and "-RequireSignedBase $true" in script and "-AllowExisting $false" in script
    assert "-UvCommand 'uv'" in script and "-WithoutPip" in script


def test_construction_children_do_not_inherit_interpreter_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in HOSTILE_SELECTION.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("UV_PYTHON_PREFERENCE", "only-system")
    monkeypatch.setenv("AM_UNRELATED", "kept")
    env = TE._child_env()
    assert not {*HOSTILE_SELECTION, "UV_PYTHON_PREFERENCE"} & {key.upper() for key in env}
    assert env["AM_UNRELATED"] == "kept"


def test_a_project_without_a_python_request_or_with_an_unsafe_one_is_an_error(rig: Rig) -> None:
    (rig.src / "pyproject.toml").write_text('[project]\nname = "demo-tool"\nversion = "0.1.0"\n')
    out = rig.reconcile()
    assert out.action == "error" and "requires-python" in out.detail and rig.uv.calls == []
    rig.overrides["python"] = '3.11" & calc'
    out = rig.reconcile()
    assert out.action == "error" and "interpreter request" in out.detail and rig.uv.calls == []
    rig.overrides["python"] = "3.11"
    assert rig.reconcile().action == "install"


def test_both_shim_forms_find_the_projects_managed_python_and_record_no_interpreter(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert rig.reconcile().action == "install"
    assert not list(rig.root.glob("launcher*/**/base-python"))
    spec = T.ToolSpec(name="demo-tool", source=rig.src, entry_points=ENTRIES, root=rig.root.resolve(),
                      bin_dir=rig.bin, python=">=3.9")
    for windows in (True, False):
        monkeypatch.setattr(TE, "_windows", lambda windows=windows: windows)
        text = TS._shim_text(spec, "demo-a")
        assert " ".join(T.FIND_ARGS) in text and ">=3.9" in text and "-I -B" in text
        assert "agent-machines restore" in text and str(T.EXIT_UNAVAILABLE) in text
        for name in agent_procutil.managed_python._SELECTION_ENV:  # cleared for the lookup only
            assert (f'set "{name}="' if windows else name) in text
        for recorded in ("base-python", sys.executable, HOST_PYTHON, "python.exe"):
            assert recorded not in text
        assert text.index("python find") < text.index("launcher.py")


def test_without_the_prepared_python_a_launch_fails_with_an_action_and_downloads_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = Rig(tmp_path, monkeypatch, real_venv=True)
    marker = tmp_path / "ran"
    probe = tmp_path / "probe.py"
    probe.write_text(f"open({str(marker)!r}, 'w').close()\n")
    assert rig.reconcile().action == "install"
    lookup = _fake_uv_on_path(tmp_path, monkeypatch, found=None)  # uv knows no matching managed Python
    done = subprocess.run([str(rig.shim()), str(probe)], capture_output=True, text=True, timeout=60)
    assert done.returncode == T.EXIT_UNAVAILABLE, (done.stdout, done.stderr)
    assert "agent-machines restore" in done.stderr and ">=3.9" in done.stderr
    assert "never downloads" in done.stderr and not marker.exists()  # nothing of the tool started
    _assert_prepared_only_lookup(lookup, ">=3.9")  # one prepared-only lookup (--no-python-downloads --offline)


@pytest.mark.skipif(UV is None, reason="uv is not installed")
def test_a_real_uv_launch_without_a_matching_managed_python_does_not_download_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert UV is not None
    uv = UV
    rig = Rig(tmp_path, monkeypatch, real_venv=True)
    request = "{}.{}".format(*sys.version_info[:2])  # a released version, matched by the host interpreter
    rig.overrides["python"] = request
    assert rig.reconcile().action == "install"
    store = tmp_path / "managed-pythons"  # an empty managed store: nothing is prepared
    store.mkdir()
    marker = tmp_path / "ran"
    probe = tmp_path / "probe.py"
    probe.write_text(f"open({str(marker)!r}, 'w').close()\n")
    env = {**os.environ, **HOSTILE_SELECTION, "UV_PYTHON_INSTALL_DIR": str(store)}
    env["UV_PYTHON"] = HOST_PYTHON  # a matching interpreter outside the store, offered by the caller
    env["PATH"] = str(Path(HOST_PYTHON).parent) + os.pathsep + env.get("PATH", "")  # and first on PATH
    probe_env = {key: value for key, value in env.items() if key not in HOSTILE_SELECTION}
    found = subprocess.run(  # uv itself would accept it when system interpreters are allowed
        [uv, "python", "find", "--no-project", "--no-python-downloads", request],
        capture_output=True, text=True, timeout=60, env=probe_env,
    )
    if found.returncode != 0:
        pytest.skip(f"uv finds no system Python {request} here")
    done = subprocess.run([str(rig.shim()), str(probe)], capture_output=True, text=True, timeout=120, env=env)
    assert done.returncode == T.EXIT_UNAVAILABLE, (done.stdout, done.stderr)
    assert "agent-machines restore" in done.stderr and request in done.stderr
    assert not marker.exists()  # no fallback: nothing of the tool started under the other interpreter
    assert not any(store.iterdir())  # and nothing was downloaded


def test_a_launch_whose_slot_lost_its_managed_base_fails_with_an_action(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert rig.reconcile().action == "install"
    _fake_uv_on_path(rig.tmp, monkeypatch)
    slot = rig.root / "versions" / "0.1.0"
    (slot / "pyvenv.cfg").write_text(f"home = {rig.tmp / 'gone'}\n", encoding="utf-8")
    done = _launch(rig, "0.1.0")
    assert done.returncode == T.EXIT_BROKEN_SLOT and "agent-machines restore" in done.stderr, done.stderr
    assert "broken" in done.stderr and "never downloads" in done.stderr
    out = rig.reconcile()  # what the launch told the user to run repairs it
    assert out.action == "repair", out.detail
    assert rig.reconcile().action == "none"


def _launcher_dir(rig: Rig, entry: str = "demo-a") -> Path:
    """The launcher directory the installed launcher for ``entry`` runs."""
    ref = TS._launcher_ref(rig.shim(entry).read_bytes())
    assert ref and ref.startswith(f"{T.LAUNCHERS_DIR}/"), ref
    return rig.root / ref


def _launch(rig: Rig, version: str, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Run the stdlib launcher as a shim would, under an interpreter that is not agent-machines' own.

    Without ``env`` it is handed the uv a shim would resolve from PATH; with one, exactly ``env``.
    """
    if env is None:
        env = dict(os.environ)
        uv = ON_PATH("uv")
        if uv:
            env[T.TOOL_UV_ENV] = uv
    return subprocess.run(
        [HOST_PYTHON, "-I", "-B", str(_launcher_dir(rig) / "launcher.py"), str(rig.root.resolve()), version,
         "demo-a", *args],
        capture_output=True, text=True, timeout=60, env=env,
    )


def test_a_slot_whose_managed_base_is_gone_is_rebuilt_not_reused(rig: Rig) -> None:
    assert rig.reconcile().action == "install"
    (rig.root / "versions" / "0.1.0" / "pyvenv.cfg").write_text(f"home = {rig.tmp / 'gone'}\n")
    out = rig.reconcile()
    assert out.action == "repair", out.detail
    assert (rig.current() or "").startswith("0.1.0+repair.") and rig.uv.calls[-4:] == ["build", "venv", "pip", "verify"]
    assert rig.reconcile().action == "none"


def test_a_slot_from_before_managed_only_construction_runs_until_the_switch_but_is_never_reused(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig.overrides["python"] = "3.11"  # an explicit request: the identity is otherwise unchanged
    monkeypatch.setattr(T, "CONSTRUCTION", "legacy")  # as an install from before this protocol recorded it
    assert rig.reconcile().action == "install" and rig.current() == "0.1.0"
    legacy = rig.root / "versions" / "0.1.0"
    monkeypatch.setattr(T, "CONSTRUCTION", "managed-python/1")
    seen: list[tuple[str | None, bool]] = []
    rig.uv.install_effect = lambda python: seen.append((rig.current(), (legacy / "pyvenv.cfg").is_file()))
    out = rig.reconcile()
    assert out.action in {"update", "repair"}, out.detail
    assert seen == [("0.1.0", True)]  # still selected and launchable while its replacement was built
    assert (rig.current() or "").startswith("0.1.0+repair.")  # a new generation, never the old slot
    assert rig.uv.calls[-4:] == ["build", "venv", "pip", "verify"]
    assert rig.reconcile().action == "none"


def test_a_slot_resting_on_a_python_outside_the_managed_directory_is_rebuilt(rig: Rig) -> None:
    assert rig.reconcile().action == "install"
    system = rig.tmp / "system-python"  # an existing interpreter home that uv does not manage
    system.mkdir()
    (rig.root / "versions" / "0.1.0" / "pyvenv.cfg").write_text(f"home = {system}\n", encoding="utf-8")
    out = rig.reconcile()
    assert out.action == "repair", out.detail
    assert (rig.current() or "").startswith("0.1.0+repair.")
    assert rig.reconcile().action == "none"


def test_a_slot_the_shared_resolver_does_not_admit_is_rebuilt(rig: Rig) -> None:
    assert rig.reconcile().action == "install"
    rig.admit = lambda python: Path(python).is_file() and Path(python).parents[1].name != "0.1.0"
    out = rig.reconcile()
    assert out.action == "repair", out.detail
    assert (rig.current() or "").startswith("0.1.0+repair.")
    assert rig.reconcile().action == "none"


def test_an_unprepared_managed_python_is_what_restore_prepares(rig: Rig) -> None:
    assert rig.reconcile().action == "install"
    rig.found = None  # the launchers' lookup would fail (exit 69): restore must not call this current
    rig.uv.install_effect = lambda python: setattr(rig, "found", Path(HOST_PYTHON))  # uv venv prepared it
    out = rig.reconcile()
    assert out.action == "repair", out.detail
    assert rig.uv.calls[-4:] == ["build", "venv", "pip", "verify"]
    assert rig.reconcile().action == "none"


def test_a_candidate_its_launchers_could_not_start_is_never_selected(rig: Rig) -> None:
    before = _installed_then_bumped(rig)
    rig.found = None  # construction succeeded, but no prepared managed Python answers the lookup
    out = rig.reconcile()
    assert out.action == "error" and "does not rest on a prepared uv-managed Python" in out.detail
    assert rig.current() == before["selected"] == "0.1.0"
    assert {e: rig.shim(e).read_bytes() for e in ENTRIES} == before["shims"]
    assert rig.slots() == ["0.1.0"]  # the candidate was discarded
    rig.found = Path(HOST_PYTHON)
    assert rig.reconcile().action == "update" and rig.current() == "0.2.0"


def test_without_uv_reconcile_is_blocked_with_an_action_and_changes_nothing(rig: Rig) -> None:
    rig.tools["uv"] = None  # type: ignore[assignment]
    for dry_run in (True, False):
        out = rig.reconcile(dry_run=dry_run)
        assert out.action == "blocked" and "uv is not on PATH" in out.detail, out.detail
        assert "agent-machines restore" in out.detail
    assert rig.uv.calls == [] and not rig.shim().exists()


def _path_without_uv() -> str:
    path = str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32") if WIN else "/usr/bin:/bin"
    if shutil.which("uv", path=path):
        pytest.skip(f"uv is installed in {path}")
    return path


def test_a_launch_without_uv_on_path_fails_with_its_own_action(rig: Rig) -> None:
    assert rig.reconcile().action == "install"
    env = {key: value for key, value in os.environ.items() if key.upper() != "PATH"}
    env["PATH"] = _path_without_uv()
    done = subprocess.run([str(rig.shim())], capture_output=True, text=True, timeout=60, env=env)
    assert done.returncode == T.EXIT_NO_UV, (done.stdout, done.stderr)
    assert "uv was not found" in done.stderr and "agent-machines restore" in done.stderr
    done = _launch(rig, "0.1.0", env=env)  # the launcher's own admission needs uv as well
    assert done.returncode == T.EXIT_NO_UV and "uv" in done.stderr and "agent-machines restore" in done.stderr


@pytest.mark.parametrize(
    ("found", "code"),
    [(HOST_PYTHON, 17), (HOST_PYTHON + "\n" + HOST_PYTHON, 0)],
    ids=["output-but-nonzero-exit", "more-than-one-line"],
)
def test_the_shim_accepts_a_lookup_only_on_success_with_exactly_one_path(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, found: str, code: int,
) -> None:
    assert rig.reconcile().action == "install"
    marker = rig.tmp / "ran"
    probe = rig.tmp / "probe.py"
    probe.write_text(f"open({str(marker)!r}, 'w').close()\n")
    lookup = _fake_uv_on_path(rig.tmp, monkeypatch, found=found, code=code)
    done = subprocess.run([str(rig.shim()), str(probe)], capture_output=True, text=True, timeout=60)
    assert done.returncode == T.EXIT_UNAVAILABLE, (done.stdout, done.stderr)
    assert "agent-machines restore" in done.stderr and not marker.exists()
    assert not [line for line in _lookups(lookup) if line.startswith("ADMIT")]  # the launcher never started


ENV_PROBE = """
import json, os
print(json.dumps({k: os.environ.get(k) for k in ("PYTHONHOME", "PYTHONPATH", "UV_PYTHON", "VIRTUAL_ENV",
                                                  "UV_NO_MANAGED_PYTHON", "AGENT_MACHINES_TOOL_UV",
                                                  "AM_UNRELATED")}))
"""


def test_the_tool_process_itself_gets_the_scrubbed_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = Rig(tmp_path, monkeypatch, real_venv=True)
    assert rig.reconcile().action == "install"
    probe = tmp_path / "env_probe.py"
    probe.write_text(ENV_PROBE)
    _fake_uv_on_path(tmp_path, monkeypatch)
    monkeypatch.setenv("PYTHONHOME", str(tmp_path / "bogus-home"))  # would break the tool if it leaked
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "bogus-path"))
    monkeypatch.setenv("AM_UNRELATED", "kept")
    done = subprocess.run([str(rig.shim()), str(probe)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, (done.stdout, done.stderr)
    seen = json.loads(done.stdout.strip().splitlines()[-1])
    assert seen.pop("AM_UNRELATED") == "kept"  # unrelated variables are kept
    assert seen == dict.fromkeys(seen)  # every selection variable was removed for the tool


def test_uv_queries_need_success_and_exactly_one_line_under_the_scrubbed_offline_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name, value in HOSTILE_SELECTION.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("AM_UNRELATED", "kept")
    seen: list[dict[str, str]] = []

    def answer(code: int, out: str) -> Callable[..., subprocess.CompletedProcess[str]]:
        def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            seen.append(kwargs["env"])
            return subprocess.CompletedProcess(argv, code, out, "")
        return run

    for code, out, expected in [(17, "/x/python\n", None), (0, "/x/a\n/x/b\n", None), (0, "", None),
                                (0, "/x/python\n", "/x/python")]:
        monkeypatch.setattr(TE, "run_caller_owned", answer(code, out))
        assert TE._uv_query("uv", ["python", "dir"]) == expected
    for env in seen:
        assert not set(HOSTILE_SELECTION) & {key.upper() for key in env}
        assert env["UV_OFFLINE"] == "1" and env["UV_NO_CONFIG"] == "1" and env["AM_UNRELATED"] == "kept"


# --- one ownership predicate, one uv and one managed selection for reconcile and launch ------ #
def test_the_launcher_refuses_a_slot_uv_finds_by_path_but_that_is_not_under_its_managed_directory(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert rig.reconcile().action == "install"
    marker = rig.tmp / "ran"
    elsewhere = rig.tmp / "other-managed"
    elsewhere.mkdir()
    # uv echoes any absolute interpreter it is asked about (path identity), but the slot's base is not
    # under the directory uv manages: the launcher applies reconcile's ownership check and refuses it.
    lookup = _fake_uv_on_path(rig.tmp, monkeypatch, admit=True, managed=str(elsewhere))
    done = _launch(rig, "0.1.0", str(marker))
    assert done.returncode == T.EXIT_BROKEN_SLOT, (done.stdout, done.stderr)
    assert "does not rest on a prepared uv-managed Python" in done.stderr and "agent-machines restore" in done.stderr
    assert [line for line in _lookups(lookup) if line.startswith("DIR")]
    assert not [line for line in _lookups(lookup) if line.startswith("ADMIT")]  # refused before the echo
    rig.managed = elsewhere  # reconcile, asked the same question, repairs what the launch refused
    rig.uv.install_effect = lambda python: setattr(rig, "managed", Path(HOST_PYTHON).parent)
    assert rig.reconcile().action == "repair"


def _system_python() -> str | None:
    """An interpreter uv finds that is *not* uv-managed, or None."""
    env = {k: v for k, v in os.environ.items() if k.upper() not in {*HOSTILE_SELECTION, "UV_PYTHON_PREFERENCE"}}
    found = subprocess.run(
        [cast(str, UV), "python", "find", "--no-project", "--system", "--no-managed-python",
         "--no-python-downloads"],
        capture_output=True, text=True, timeout=60, env=env,
    )
    lines = found.stdout.split()
    return lines[0] if found.returncode == 0 and len(lines) == 1 else None


def _overlay(src: Path, dst: Path) -> None:
    """Copy the tree ``src`` over ``dst``, replacing files and symlinks it already has."""
    for path in sorted(src.rglob("*")):
        target = dst / path.relative_to(src)
        if path.is_dir() and not path.is_symlink():
            target.mkdir(parents=True, exist_ok=True)
            continue
        if target.is_symlink() or target.exists():
            target.unlink()
        if path.is_symlink():
            target.symlink_to(os.readlink(path))
        else:
            shutil.copy2(path, target)


@pytest.mark.timeout(120)
@pytest.mark.skipif(UV is None, reason="uv is not installed")
def test_a_real_uv_launcher_refuses_a_slot_built_on_a_system_python(rig: Rig, tmp_path: Path) -> None:
    system = _system_python()
    if system is None:
        pytest.skip("uv finds no system (non-managed) Python here")
    assert rig.reconcile().action == "install"
    venv = tmp_path / "system-venv"
    subprocess.run([system, "-m", "venv", "--without-pip", str(venv)], check=True, capture_output=True, timeout=90)
    slot = rig.root / "versions" / "0.1.0"
    _overlay(venv, slot)  # the slot is now a working venv on the system interpreter
    python, entry = TE._slot_python(slot), T._slot_entry(slot, "demo-a")
    entry.unlink()
    if WIN:
        shutil.copy2(python, entry)  # a launch that admitted the slot would run the probe below
    else:
        entry.symlink_to(python.name)
    marker = tmp_path / "ran"
    probe = tmp_path / "probe.py"
    probe.write_text(f"open({str(marker)!r}, 'w').close()\n")
    env = {**os.environ, T.TOOL_UV_ENV: cast(str, ON_PATH("uv"))}
    done = _launch(rig, "0.1.0", str(probe), env=env)
    assert done.returncode == T.EXIT_BROKEN_SLOT, (done.stdout, done.stderr)
    assert "does not rest on a prepared uv-managed Python" in done.stderr and not marker.exists()


def test_uv_is_resolved_from_absolute_path_entries_only_never_the_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    name = "uv.cmd" if WIN else "uv"
    decoy, real = tmp_path / "decoy", tmp_path / "real"
    for where in (decoy, real):
        where.mkdir()
        (where / name).write_text("@exit /b 0\r\n" if WIN else "#!/bin/sh\nexit 0\n")
        (where / name).chmod(0o755)
    rest = _path_without_uv()  # before the chdir: shutil.which itself searches the working directory
    monkeypatch.chdir(decoy)
    monkeypatch.setenv("PATH", os.pathsep.join([".", "decoy", rest]))  # only relative entries reach it
    assert ON_PATH("uv") is None
    monkeypatch.setenv("PATH", os.pathsep.join(["", ".", str(real), rest]))
    found = ON_PATH("uv")
    assert found is not None and os.path.normcase(found) == os.path.normcase(str(real / name))


@pytest.mark.skipif(not WIN, reason="cmd searches the working directory; sh does not")
def test_a_decoy_uv_in_the_working_directory_is_used_by_neither_the_shim_nor_the_launcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = Rig(tmp_path, monkeypatch, real_venv=True)
    assert rig.reconcile().action == "install"
    probe = tmp_path / "probe.py"
    probe.write_text(PROBE)
    lookup = _fake_uv_on_path(tmp_path, monkeypatch)
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    used = tmp_path / "decoy-used"
    for name in ("uv.cmd", "uv.bat", "uv.exe"):  # whatever PATHEXT order would pick from the CWD
        (decoy / name).write_text(f'@echo used> "{used}"\r\n@echo {HOST_PYTHON}\r\n')
    done = subprocess.run([str(rig.shim()), str(probe)], capture_output=True, text=True, timeout=60, cwd=decoy)
    assert done.returncode == 0, (done.stdout, done.stderr)
    assert not used.exists()
    lines = _lookups(lookup)  # the one PATH uv answered the lookup and the launcher's admission
    assert [line for line in lines if line.startswith("ARGS")] and [line for line in lines if line.startswith("ADMIT")]


def test_the_launcher_admits_only_with_the_absolute_uv_its_shim_handed_over(rig: Rig) -> None:
    assert rig.reconcile().action == "install"
    env = {key: value for key, value in os.environ.items() if key != T.TOOL_UV_ENV}
    for handed in (None, "uv", str(rig.tmp / "missing-uv")):
        if handed is not None:
            env[T.TOOL_UV_ENV] = handed
        done = _launch(rig, "0.1.0", env=env)
        assert done.returncode == T.EXIT_NO_UV, (handed, done.stderr)
        assert "did not hand over" in done.stderr and "agent-machines restore" in done.stderr


@pytest.mark.skipif(not WIN, reason="forward-slash drive paths are a Windows PATH form")
def test_a_forward_slash_path_entry_finds_uv_for_both_reconcile_and_the_cmd_launcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = Rig(tmp_path, monkeypatch, real_venv=True)
    assert rig.reconcile().action == "install"
    probe = tmp_path / "probe.py"
    probe.write_text(PROBE)
    lookup = _fake_uv_on_path(tmp_path, monkeypatch)
    slashed = str(lookup.parent).replace("\\", "/")
    assert "/" in slashed and "\\" not in slashed
    monkeypatch.setenv("PATH", os.pathsep.join([slashed, _path_without_uv()]))  # the only uv: C:/.../fake-uv
    found = ON_PATH("uv")
    assert found is not None and os.path.normcase(os.path.normpath(found)) == os.path.normcase(
        str(lookup.parent / "uv.cmd")
    )
    monkeypatch.setattr(TE, "_on_path", ON_PATH)
    assert rig.reconcile().action == "none"
    done = _run_shim(rig, str(probe))
    assert done.returncode == 0, (done.stdout, done.stderr)
    lines = _lookups(lookup)  # the forward-slash entry's uv answered both the lookup and the admission
    assert [line for line in lines if line.startswith("ARGS")] and [line for line in lines if line.startswith("ADMIT")]


# The engine runs a real PowerShell venv build, beyond the default item deadline.
@pytest.mark.timeout(240)
@pytest.mark.skipif(not WIN or UV is None, reason="Windows PowerShell 5.1 and uv are needed")
def test_the_engine_builds_under_windows_powershell_and_a_restricted_policy_with_one_exact_patch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = ON_PATH("powershell")
    managed = _managed_python_dir()
    if host is None or managed is None:
        pytest.skip("Windows PowerShell or a prepared uv-managed Python is not available")
    # The isolated test state moves uv's default directory; keep the one this interpreter came from.
    monkeypatch.setenv("UV_PYTHON_INSTALL_DIR", str(managed))
    request = "{}.{}".format(*sys.version_info[:2])
    uv = cast(str, ON_PATH("uv"))
    spec = T.ToolSpec(name="demo-tool", source=tmp_path, entry_points=("demo-a",), root=tmp_path / "root",
                      bin_dir=tmp_path / "bin", python=request, scripts=SCRIPTS)
    exact = TB._selection(spec, uv, request, prepare=False)  # the engine's own patch resolution
    assert re.fullmatch(re.escape(request) + r"\.\d+", exact), exact
    restricted = {**TE._child_env(), "PSExecutionPolicyPreference": "Restricted"}
    slot = tmp_path / "slot"
    argv = [host, *TB._venv_argv(spec, uv, slot, exact)[1:]]  # Windows PowerShell 5.1, not pwsh
    control = [arg for arg in argv if arg not in {"-ExecutionPolicy", "Bypass"}]
    refused = subprocess.run(control, capture_output=True, text=True, timeout=120, env=restricted)
    assert refused.returncode != 0 and not slot.exists()  # the policy is in force for a plain start
    done = subprocess.run(argv, capture_output=True, text=True, timeout=180, env=restricted)
    assert done.returncode == 0, (done.stdout, done.stderr)
    home = TE._slot_home(slot)
    assert home is not None and Path(home).resolve().is_relative_to(managed.resolve())
    # The same exact selection is what the launchers find and what slot admission accepts.
    found = TE._find_managed(uv, exact)
    assert found is not None and TE._canonical(found.parent) == TE._canonical(home)
    assert TE._slot_admitted(slot, uv)


def test_on_windows_an_x_y_request_is_pinned_to_the_engines_exact_patch_and_prepared_once(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(TE, "_windows", lambda: True)
    spec = T.ToolSpec(name="demo-tool", source=rig.src, entry_points=ENTRIES, root=rig.root,
                      bin_dir=rig.bin, python="3.11")
    answers = iter([None, "3.11.18"])
    rig.exact = lambda request: next(answers)
    assert TB._selection(spec, "uv", "cpython@3.11", prepare=True) == "3.11.18"
    assert rig.prepared == ["3.11"]  # prepared in the installer bootstrap's form, then resolved again
    rig.exact = lambda request: None
    assert TB._selection(spec, "uv", "3.11", prepare=False) == "3.11"  # a dry run prepares nothing
    with pytest.raises(T.ToolError, match="uv python install 3.11"):
        TB._selection(spec, "uv", "3.11", prepare=True)
    assert TB._selection(spec, "uv", ">=3.9", prepare=True) == ">=3.9"  # not an X.Y request
    monkeypatch.setattr(TE, "_windows", lambda: False)
    rig.exact = lambda request: "3.11.18"
    assert TB._selection(spec, "uv", "3.11", prepare=True) == "3.11"  # elsewhere, the request itself


@pytest.mark.skipif(not WIN, reason="RedirectionGuard and the X.Y junction are Windows-only")
def test_build_slot_admission_and_launchers_all_use_the_one_exact_patch(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig.overrides["python"] = "3.11"  # the X.Y request RedirectionGuard refuses (os error 448)
    rig.exact = lambda request: "3.11.18" if rig.prepared else None  # nothing prepared until restore
    asked: list[str] = []

    def find_managed(uv: str, request: str) -> Path | None:
        asked.append(request)
        return rig.found

    monkeypatch.setattr(TE, "_find_managed", find_managed)
    assert rig.reconcile().action == "install"
    assert rig.prepared == ["3.11"]
    argv = {step: args for step, _cwd, args in rig.uv.invocations}
    build = argv["build"]
    assert build[build.index("--python") + 1] == "3.11.18", build
    _assert_managed_venv(argv["venv"], "3.11.18")
    assert set(asked) == {"3.11.18"}  # the admission's lookup
    for entry in ENTRIES:
        text = rig.shim(entry).read_text(encoding="utf-8")
        assert '"3.11.18"' in text and '"3.11"' not in text  # and the launchers' own lookup
    assert rig.reconcile().action == "none"


@pytest.mark.skipif(not WIN, reason="the exact-patch preparation is Windows-only")
@pytest.mark.parametrize("conflict", ["launcher", "owner"])
def test_a_refused_install_never_prepares_a_managed_python(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, conflict: str,
) -> None:
    monkeypatch.setattr(TE, "_windows", lambda: True)
    rig.overrides["python"] = "3.11"
    rig.exact = lambda request: "3.11.18" if rig.prepared else None  # nothing prepared yet
    if conflict == "launcher":
        rig.bin.mkdir()
        rig.shim("demo-a").write_text("echo not ours", encoding="utf-8")
    else:
        rig.root.mkdir()
        (rig.root / "something.txt").write_text("not ours", encoding="utf-8")
    out = rig.reconcile()
    assert out.action == "blocked", out.detail
    assert rig.prepared == [] and rig.uv.calls == []  # `uv python install` never ran


@pytest.mark.skipif(not WIN, reason="the exact-patch preparation is Windows-only")
def test_a_launcher_name_taken_after_the_probe_is_refused_before_anything_is_prepared(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(TE, "_windows", lambda: True)
    rig.overrides["python"] = "3.11"
    rig.exact = lambda request: "3.11.18" if rig.prepared else None
    real = rig.runtime._kernel_lease

    def lease(*args: Any, **kwargs: Any) -> Any:  # another install takes the name while we wait
        rig.bin.mkdir(exist_ok=True)
        rig.shim("demo-a").write_text("echo not ours", encoding="utf-8")
        return real(*args, **kwargs)

    monkeypatch.setattr(rig.runtime, "_kernel_lease", lease)
    out = rig.reconcile()
    assert out.action == "blocked" and "not owned by this install" in out.detail
    assert rig.prepared == [] and rig.uv.calls == []


def test_a_slot_missing_one_declared_entry_point_is_rebuilt_not_selected(rig: Rig) -> None:
    assert rig.reconcile().action == "install"
    T._slot_entry(rig.root / "versions" / "0.1.0", "demo-b").unlink()  # the launcher would refuse demo-b
    out = rig.reconcile()
    assert out.action == "repair", out.detail
    assert (rig.current() or "").startswith("0.1.0+repair.")
    assert rig.reconcile().action == "none"


def test_a_uv_query_that_times_out_is_blocked_and_changes_nothing(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert rig.reconcile().action == "install"
    before = (rig.current(), rig.slots(), {e: rig.shim(e).read_bytes() for e in ENTRIES})

    def stuck(*args: Any, **kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired("uv", 10)

    monkeypatch.setattr(TE, "_resolve_runtime_python", stuck)  # the shared resolver's own uv query
    for dry_run in (True, False):
        out = rig.reconcile(dry_run=dry_run)
        assert out.action == "blocked" and "nothing was changed" in out.detail, out.detail
    assert (rig.current(), rig.slots(), {e: rig.shim(e).read_bytes() for e in ENTRIES}) == before
    monkeypatch.setattr(TE, "run_caller_owned", stuck)  # and this module's own queries
    with pytest.raises(T.Blocked, match="did not answer"):
        TE._uv_query("uv", ["python", "dir"])


# --- unsupported input is an explicit error, never an exception ------------------------------- #
def test_a_symlink_in_the_source_is_an_explicit_error_before_any_change(rig: Rig) -> None:
    try:
        (rig.src / "linked.py").symlink_to(rig.src / "demo_tool.py")
    except (OSError, NotImplementedError):
        pytest.skip("symbolic links cannot be created here")
    before = rig.tree()
    for dry_run in (False, True):
        out = rig.reconcile(dry_run=dry_run)
        assert out.action == "error" and "symbolic link" in out.detail
    assert rig.tree() == before and rig.uv.calls == [] and not rig.root.exists()


def test_an_input_the_fingerprint_cannot_cover_is_an_error_not_an_exception(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unsupported(paths: object, **kwargs: object) -> str:
        raise ValueError("unsupported file type")

    monkeypatch.setattr(rig.runtime, "fingerprint_source", unsupported)
    out = rig.reconcile()
    assert out.action == "error" and "cannot fingerprint" in out.detail
    assert "unsupported file type" in out.detail and rig.uv.calls == [] and not rig.root.exists()


def test_an_unexpected_oserror_or_valueerror_is_reported_as_an_error_outcome(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(T, "_project", lambda source: (_ for _ in ()).throw(ValueError("odd metadata")))
    out = rig.reconcile()
    assert out.action == "error" and "unexpected ValueError: odd metadata" in out.detail


def test_a_source_on_a_non_package_resource_is_not_waved_through_by_this_manager() -> None:
    with pytest.raises(ValueError, match="package source is only valid"):
        package_source.validate({"type": "file", "manager": T.MANAGER, "source": {"path": "/x"}})
    package_source.validate({"type": "package", "manager": T.MANAGER, "source": {"path": "/x"}})


# --- the build is staged inside the root and reclaimed with the candidate ---------------------- #
def test_the_build_is_staged_inside_the_root_and_nothing_is_left_in_temp_or_the_project(rig: Rig) -> None:
    project = sorted(p.name for p in rig.src.iterdir())

    def temp_wheels() -> set[str]:
        return {p.name for p in Path(tempfile.gettempdir()).glob("demo-tool-wheel-*")}

    before = temp_wheels()
    assert rig.reconcile().action == "install"
    _step, cwd, argv = next(inv for inv in rig.uv.invocations if inv[0] == "build")
    staging = rig.root.resolve() / "staging"
    assert Path(argv[argv.index("--out-dir") + 1]).is_relative_to(staging)
    assert cwd.is_relative_to(staging)  # built from the staged copy, not from the project
    assert not any(staging.iterdir())  # reclaimed with the candidate
    assert temp_wheels() == before and sorted(p.name for p in rig.src.iterdir()) == project


def test_a_settled_failure_removes_the_stage_with_the_candidate(rig: Rig) -> None:
    rig.uv.fail["pip"] = 2
    assert rig.reconcile().action == "error"
    assert not any((rig.root / "staging").iterdir()) and rig.slots() == []


def test_an_unconfirmed_stop_keeps_the_stage_while_its_lease_is_held_and_reclaims_it_after(
    rig: Rig,
) -> None:
    _installed_then_bumped(rig)
    rig.uv.fail["pip"] = RuntimeError("stop API failed")
    assert rig.reconcile().action == "error"
    stage = rig.root.resolve() / "staging" / "0.2.0"
    assert stage.is_dir()  # kept with the unconfirmed candidate
    rig.uv.fail.clear()
    with rig.runtime.construction_lease(rig.root, "0.2.0"):  # the unconfirmed writer's owner is still there
        assert rig.reconcile().action == "update"
        assert stage.is_dir()  # never deleted under a writer
    rig.set_version("0.3.0")
    rig.reconcile()
    assert not stage.exists()  # reclaimed once its owner was gone


# --- round 2: the PATH binstub, retention ownership, the built copy, the exclusive-create fallback --- #
STUB_MAIN = (
    "import json, os, pathlib\n"
    "import agent_machines.managed_python_tool as T\n"
    "import agent_machines.managed_python_tool_env as TE\n"
    "try:\n"
    "    scripts = str(TE._scripts_dir(pathlib.Path.home()))\n"
    "except T.ToolError as exc:\n"
    "    scripts = 'ERROR: ' + str(exc)\n"
    "print(json.dumps({'env': os.environ.get('AGENT_MACHINES_PAYLOAD_ROOT'), 'scripts': scripts}))\n"
)


def _run_generated_binstub(tmp_path: Path, home: Path, site: Path, binstub: Path) -> dict[str, Any]:
    stub = tmp_path / "stub" / "agent_machines"
    stub.mkdir(parents=True, exist_ok=True)
    # The runtime runs `python -m agent_machines`: the stub supplies __main__, the installed copy the rest.
    (stub / "__init__.py").write_text(
        "import os\n__path__.append(os.environ['REAL_PACKAGE'])\n", encoding="utf-8")
    (stub / "__main__.py").write_text(STUB_MAIN, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != T.PAYLOAD_ROOT_ENV}
    # The stub's directory comes first (its agent_machines wins); the installed site supplies the
    # declared runtime dependencies such as agent_procutil.
    env.update(USERPROFILE=str(home), HOME=str(home), PYTHONPATH=os.pathsep.join([str(stub.parent), str(site)]),
               REAL_PACKAGE=str(site / "agent_machines"))
    done = subprocess.run([str(binstub)], env=env, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    result: dict[str, Any] = json.loads(done.stdout.strip().splitlines()[-1])
    return result


@pytest.mark.skipif(not WIN, reason="runs the generated Windows .cmd binstub")
def test_the_generated_binstub_runs_the_runtime_without_the_payload_variable_and_helpers_resolve(
    tmp_path: Path,
) -> None:
    init = (Path(T.__file__).resolve().parents[2] / "scripts" / "init.ps1").read_text(encoding="utf-8")
    found = re.search(r"\$cmdContent = @'\r?\n(.*?)\r?\n'@", init, re.S)
    assert found, "the installer no longer embeds the .cmd binstub in this form"
    home = tmp_path / "home"
    runtime_root = home / ".agent-machines"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(runtime_root / "versions" / "1.0.0")],
                   check=True, capture_output=True)
    (runtime_root / "current-version").write_text("1.0.0\n")
    site, payload = _installed_layout(tmp_path)
    (runtime_root / "payload-dir").write_text(str(payload) + "\n")  # what the installer records
    binstub = home / ".local" / "bin" / "agent-machines.cmd"
    binstub.parent.mkdir(parents=True)
    binstub.write_bytes(found.group(1).replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8"))
    result = _run_generated_binstub(tmp_path, home, site, binstub)
    assert result["env"] is None  # the binstub does not pass the payload...
    assert Path(result["scripts"]) == payload / "scripts"  # ...so it is resolved from the install record
    (runtime_root / "payload-dir").unlink()
    lost = _run_generated_binstub(tmp_path, home, site, binstub)
    assert lost["scripts"].startswith("ERROR:") and T.PAYLOAD_ROOT_ENV in lost["scripts"]


def test_the_payload_variable_wins_over_the_install_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _site, payload = _installed_layout(tmp_path)
    other = tmp_path / "other"
    shutil.copytree(payload, other)
    home = tmp_path / "home"
    (home / ".agent-machines").mkdir(parents=True)
    (home / ".agent-machines" / "payload-dir").write_text(str(other), encoding="utf-8")
    monkeypatch.setenv(T.PAYLOAD_ROOT_ENV, str(payload))
    assert TE._scripts_dir(home) == payload / "scripts"
    monkeypatch.delenv(T.PAYLOAD_ROOT_ENV)
    assert TE._scripts_dir(home) == other / "scripts"


def test_staging_is_kept_while_only_the_guardians_retention_lease_is_held(rig: Rig) -> None:
    _installed_then_bumped(rig)
    rig.uv.fail["pip"] = RuntimeError("stop API failed")
    assert rig.reconcile().action == "error"
    stage = rig.root.resolve() / "staging" / "0.2.0"
    assert (stage / "src").is_dir() and (stage / "wheel").is_dir()
    rig.uv.fail.clear()
    # The parent's construction lease is released; the installer guardian still holds retention.
    with rig.runtime._kernel_lease(rig.root, "0.2.0", kind="retention", shared=True, timeout=5):
        assert rig.reconcile().action == "update"
        assert (stage / "src").is_dir() and (stage / "wheel").is_dir()  # never deleted under a writer
    rig.set_version("0.3.0")
    rig.reconcile()
    assert not stage.exists()  # reclaimed once nothing owns it


def test_the_staged_copy_fingerprints_like_the_source(rig: Rig) -> None:
    spec = T._spec({k: v for k, v in rig.declaration.items() if k != "type"}, rig.tmp)
    staged = T._stage_source(spec, rig.tmp / "stage")
    assert T._fingerprint(rig.runtime, staged) == T._fingerprint(rig.runtime, rig.src)


@pytest.mark.parametrize("edit", ["demo_tool.py", "pyproject.toml"])
def test_a_source_that_changes_before_the_build_is_not_published(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, edit: str,
) -> None:
    real = T._stage_source

    def changed_after_the_fingerprint(spec: T.ToolSpec, stage: Path) -> Path:
        source = real(spec, stage)  # the project was edited after it was fingerprinted
        target = source / edit
        target.write_text(target.read_text(encoding="utf-8").replace("0.1.0", "0.1.1"), encoding="utf-8")
        if edit == "demo_tool.py":
            target.write_text("x = 'edited'\n", encoding="utf-8")
        return source

    monkeypatch.setattr(T, "_stage_source", changed_after_the_fingerprint)
    out = rig.reconcile()
    assert out.action == "error" and "changed while this reconcile was running" in out.detail
    assert rig.uv.calls == [] and rig.current() is None and rig.slots() == []  # nothing built, nothing published
    assert not any((rig.root / "staging").iterdir())


def test_a_failed_exclusive_create_fallback_leaves_no_partial_launcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(TE, "_windows", lambda: False)

    def no_hard_links(src: str, dst: str) -> None:
        raise OSError(1, "this filesystem has no hard links")

    monkeypatch.setattr(os, "link", no_hard_links)
    real_fsync, calls = os.fsync, {"n": 0}

    def fsync(fd: int) -> None:
        calls["n"] += 1
        if calls["n"] == 2:  # the fallback's own write, after the temp file was synced
            raise OSError(5, "disk error")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    target = tmp_path / "bin" / "demo-a"
    with pytest.raises(OSError, match="disk error"):
        TS._create_exclusive(target, b"launcher", executable=True)
    assert not target.exists()  # no partial launcher at the final path
    assert list(target.parent.iterdir()) == []  # and no temp file
    TS._create_exclusive(target, b"launcher")  # a later attempt works
    assert target.read_bytes() == b"launcher"
    with pytest.raises(FileExistsError):  # and an existing file is never replaced
        TS._create_exclusive(target, b"other")
    assert target.read_bytes() == b"launcher"


# --------------------------------------------------------------------------- #
# Manifest, merge and resource handler
# --------------------------------------------------------------------------- #
def _decl(**over: object) -> dict[str, Any]:
    decl: dict[str, Any] = {
        "type": "package", "id": "demo-tool", "manager": T.MANAGER,
        "source": {"path": "tools/demo"}, "entry_points": ["demo-b", "demo-a"],
    }
    decl.update(over)
    return decl


def _pkg(tmp_path: Path, name: str, resources: list[dict[str, Any]]) -> Any:
    path = write_package(tmp_path / name.replace("/", "_"), "pkg.yaml",
                         base_package(name=name, gate=["box-1"], resources=resources))
    return load_package(path, source_repo=name.split("/")[0])


def test_a_valid_declaration_resolves_with_its_options_and_an_anchored_source(tmp_path: Path) -> None:
    pkg = _pkg(tmp_path, "acme/a", [_decl(install_root="~/tools/demo", python="3.12")])
    resolved, findings = R.resolve_resources([pkg], "box-1", PLATFORM)
    assert not findings
    desired = next(r for r in resolved if r.type == "package").desired
    assert desired["manager"] == T.MANAGER and desired["entry_points"] == ["demo-a", "demo-b"]
    assert desired["install_root"] == "~/tools/demo" and desired["python"] == "3.12"
    assert Path(desired["source"]["path"]).is_absolute()


@pytest.mark.parametrize(
    ("patch", "message"),
    [
        ({"entry_points": []}, "entry_points"),
        ({"entry_points": ["a/b"]}, "entry_points"),
        ({"entry_points": ["a", "a"]}, "entry_points"),
        ({"version": "1.0"}, "takes its version from the project"),
        ({"pin": True}, "takes its version from the project"),
        ({"state": "absent"}, "supports only state: present"),
        ({"source": {"git": "https://example.com/x.git"}}, "needs source"),
        ({"source": {"path": "a", "ref": "v1"}}, "needs source"),
        ({"bogus": 1}, "does not accept"),
        ({"install_root": ""}, "install_root"),
        ({"python": "--upgrade"}, "python"),
    ],
)
def test_the_manifest_rejects_an_invalid_declaration(
    tmp_path: Path, patch: dict[str, Any], message: str,
) -> None:
    with pytest.raises(ManifestError, match=message):
        _pkg(tmp_path, "acme/a", [_decl(**patch)])


def test_a_declaration_without_a_source_or_entry_points_is_rejected(tmp_path: Path) -> None:
    for missing in ("source", "entry_points"):
        decl = _decl()
        del decl[missing]
        with pytest.raises(ManifestError):
            _pkg(tmp_path, "acme/a", [decl])


def test_conflicting_options_across_packages_are_a_resource_conflict(tmp_path: Path) -> None:
    same_source = {"path": str(tmp_path / "proj")}  # identical, so only the option conflicts
    packages = [
        _pkg(tmp_path, "acme/a", [_decl(source=same_source, install_root="~/one")]),
        _pkg(tmp_path, "acme/b", [_decl(source=same_source, install_root="~/two")]),
    ]
    _, findings = R.resolve_resources(packages, "box-1", PLATFORM)
    assert [(f.level, f.code) for f in findings] == [("error", "resource-conflict")]
    assert "install_root" in findings[0].message


def _ctx(tmp_path: Path) -> ResourceContext:
    def no_package_manager(argv: list[str]) -> R.RunOutcome:
        pytest.fail(f"no package-manager command may run for this manager: {argv}")

    return ResourceContext(home=tmp_path, repo_paths={"acme": tmp_path}, platform=PLATFORM,
                           runner=no_package_manager)


def test_the_package_handler_maps_reconcile_outcomes_to_resource_results(rig: Rig) -> None:
    pkg = _pkg(rig.tmp, "acme/a", [rig.declaration])
    ctx = _ctx(rig.tmp)
    dry = next(r for r in apply_resources([pkg], "box-1", PLATFORM, ctx, dry_run=True) if r.type == "package")
    assert (dry.action, dry.changed, dry.dry_run) == ("install", True, True) and rig.uv.calls == []
    done = next(r for r in apply_resources([pkg], "box-1", PLATFORM, ctx, dry_run=False) if r.type == "package")
    assert (done.action, done.changed, done.status) == ("install", True, "changed") and rig.current() == "0.1.0"
    again = next(r for r in apply_resources([pkg], "box-1", PLATFORM, ctx, dry_run=False) if r.type == "package")
    assert (again.action, again.changed) == ("none", False)
    rig.shim("demo-a").write_text("echo not ours")
    blocked = next(r for r in apply_resources([pkg], "box-1", PLATFORM, ctx, dry_run=False) if r.type == "package")
    assert blocked.status == "blocked" and "not owned by this install" in (blocked.blocked_reason or "")
    rig.uv.fail["pip"] = 2
    rig.shim("demo-a").unlink()
    rig.set_version("0.2.0")
    failed = next(r for r in apply_resources([pkg], "box-1", PLATFORM, ctx, dry_run=False) if r.type == "package")
    assert failed.status == "error" and "exited 2" in failed.detail


def test_an_unsupported_platform_is_skipped(rig: Rig) -> None:
    out = T.reconcile({k: v for k, v in rig.declaration.items() if k != "type"},
                      platform="macos", home=rig.tmp, dry_run=False)
    assert out.action == "skip" and "not supported on 'macos'" in (out.reason or "")


# --------------------------------------------------------------------------- #
# The existing uv-tool path is unchanged
# --------------------------------------------------------------------------- #
def test_uv_tool_argv_resolution_and_apply_do_not_involve_the_managed_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    uv = R.MANAGERS["uv-tool"]
    assert uv["install"]("demo", None) == ["uv", "tool", "install", "demo"]
    assert uv["install"]("demo", "1.0") == ["uv", "tool", "install", "demo==1.0"]
    assert uv["update"]("demo", "1.0") == ["uv", "tool", "install", "--force", "demo==1.0"]
    assert uv["uninstall"]("demo", None) == ["uv", "tool", "uninstall", "demo"]
    pkg = _pkg(tmp_path, "acme/a", [{
        "type": "package", "id": "demo", "manager": "uv-tool", "source": {"path": "tools/demo"},
    }])
    resolved, findings = R.resolve_resources([pkg], "box-1", PLATFORM)
    assert not findings
    desired = next(r for r in resolved if r.type == "package").desired
    assert not {"entry_points", "install_root", "bin_dir", "python"} & set(desired)
    monkeypatch.setattr(T, "reconcile", lambda *a, **k: pytest.fail("uv-tool must not use the managed tool"))
    monkeypatch.setattr(shutil, "which", lambda name: "uv")
    calls: list[list[str]] = []

    def runner(argv: list[str]) -> R.RunOutcome:
        calls.append(argv)
        return R.RunOutcome(0, "", "")

    ctx = ResourceContext(home=tmp_path, repo_paths={"acme": tmp_path}, platform=PLATFORM, runner=runner)
    res = next(r for r in apply_resources([pkg], "box-1", PLATFORM, ctx, dry_run=True) if r.type == "package")
    assert res.action == "install"
    assert res.commands == [["uv", "tool", "install", "--force", desired["source"]["path"]]]
    assert calls == [["uv", "tool", "list"]]
