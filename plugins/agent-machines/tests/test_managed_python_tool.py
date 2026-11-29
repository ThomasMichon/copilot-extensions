"""Tests for the opt-in ``versioned-python-tool`` package manager.

``uv`` and ``run_owned`` are replaced by :class:`FakeUv`, which plays the build /
venv / install / verify steps on disk. Everything above that seam is real: the
kernel leases, slots, completion markers, the atomic selector and cleanup all
come from the plugin's shipped ``versioned_runtime`` helpers.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_machines import managed_python_tool as T
from agent_machines import resources as R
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
        #: step -> an exception instance to raise, or an int return code to report
        self.fail: dict[str, BaseException | int] = {}
        self.install_effect: Callable[[Path], None] | None = None

    @staticmethod
    def step(argv: list[str]) -> str:
        if argv[1] == "build":
            return "build"
        if argv[1] == "venv":
            return "venv"
        if argv[1:3] == ["pip", "install"]:
            return "pip"
        if argv[1] == "-I":
            return "verify"
        raise AssertionError(f"unexpected child: {argv}")

    def __call__(self, argv, *, cwd, timeout, custody):  # noqa: ANN001
        step = self.step(argv)
        self.calls.append(step)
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

    def _venv(self, argv: list[str]) -> None:
        slot = Path(argv[2])
        if self.real_venv:
            subprocess.run(
                [sys.executable, "-m", "venv", "--without-pip", str(slot)],
                check=True, capture_output=True,
            )
            return
        (slot / "pyvenv.cfg").write_text("home = x\ninclude-system-site-packages = false\n")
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
        assert argv[4:6] == ["demo-tool", self.rig.wheel_version()]


class Rig:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, real_venv: bool = False) -> None:
        self.tmp = tmp_path
        self.src = tmp_path / "proj"
        self.src.mkdir()
        self.root = tmp_path / "root"
        self.bin = tmp_path / "bin"
        self.runtime = T._load_runtime()
        self.uv = FakeUv(self, real_venv=real_venv)
        monkeypatch.setattr(T, "_run_child", self.uv)
        monkeypatch.setattr(
            T, "shutil", SimpleNamespace(which=lambda name: "uv" if name == "uv" else None, rmtree=shutil.rmtree),
        )
        self.set_version("0.1.0")

    def set_version(self, version: str, body: str = "x = 1\n") -> None:
        self._version = version
        (self.src / "pyproject.toml").write_text(
            f'[project]\nname = "demo-tool"\nversion = "{version}"\n', encoding="utf-8",
        )
        (self.src / "demo_tool.py").write_text(body + f"# {version}\n", encoding="utf-8")

    def wheel_version(self) -> str:
        return self._version

    @property
    def declaration(self) -> dict:
        return {
            "type": "package", "id": "demo-tool", "manager": T.MANAGER,
            "source": {"path": str(self.src)}, "entry_points": list(ENTRIES),
            "install_root": str(self.root), "bin_dir": str(self.bin),
        }

    def reconcile(self, *, dry_run: bool = False, lock_timeout: float = 5.0) -> T.Outcome:
        desired = {k: v for k, v in self.declaration.items() if k != "type"}
        return T.reconcile(desired, platform=PLATFORM, home=self.tmp, dry_run=dry_run, lock_timeout=lock_timeout)

    def slots(self) -> list[str]:
        versions = self.root / "versions"
        return sorted(p.name for p in versions.iterdir()) if versions.is_dir() else []

    def current(self) -> str | None:
        return self.runtime.current_version(self.root)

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
    assert (rig.root / "launcher" / "launcher.py").is_file()
    assert (rig.root / "launcher" / "versioned_runtime.py").read_bytes() == (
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


def _first_line(proc: subprocess.Popen, timeout: float = 30.0) -> str:
    assert proc.stdout is not None
    stream = proc.stdout
    box: list[str] = []
    reader = threading.Thread(target=lambda: box.append(stream.readline()), daemon=True)
    reader.start()
    reader.join(timeout)
    assert box, "no output within the timeout"
    return box[0].strip()


def _kill_tree(proc: subprocess.Popen) -> None:
    if WIN:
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

    def plan_then_lose_the_race(runtime, spec, payload_hash):  # noqa: ANN001
        plan = real_plan(runtime, spec, payload_hash)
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
def _installed_then_bumped(rig: Rig) -> dict:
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

    seen: dict = {}
    mode: dict = {}

    def run_owned(argv, **kwargs):  # noqa: ANN001
        seen.update(kwargs)
        failure = mode.get("raise")
        if failure:
            raise failure
        return subprocess.CompletedProcess(argv, 0, "ok", "")

    owned = SimpleNamespace(run_owned=run_owned, ChildTimeoutExpired=ChildTimeoutExpired,
                            ChildLaunchError=ChildLaunchError)
    monkeypatch.undo()  # use the real _run_child, not the fake
    monkeypatch.setattr(T, "_owned_module", lambda: owned)
    runtime = T._load_runtime()
    custody = T.Custody(runtime, rig.root, "0.1.0", 7)
    result = T._run_child(["uv", "x"], cwd=rig.tmp, timeout=5.0, custody=custody)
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
            T._run_child(["uv", "x"], cwd=rig.tmp, timeout=5.0, custody=custody)
    mode["raise"] = RuntimeError("stop API error")
    with pytest.raises(RuntimeError, match="stop API error"):  # untranslated: unconfirmed
        T._run_child(["uv", "x"], cwd=rig.tmp, timeout=5.0, custody=custody)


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
    assert rig.uv.calls == calls and rig.current() == "0.1.0"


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
    probe = tmp_path / "probe.py"
    probe.write_text(PROBE)
    assert rig.reconcile().action == "install"

    def start(*args: str) -> subprocess.Popen:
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
    rig.set_version("0.4.0")
    assert rig.reconcile().action == "update"
    assert "0.1.0" not in rig.slots()  # once the old process exited, cleanup reclaimed it


# --------------------------------------------------------------------------- #
# Manifest, merge and resource handler
# --------------------------------------------------------------------------- #
def _decl(**over: object) -> dict:
    decl: dict = {
        "type": "package", "id": "demo-tool", "manager": T.MANAGER,
        "source": {"path": "tools/demo"}, "entry_points": ["demo-b", "demo-a"],
    }
    decl.update(over)
    return decl


def _pkg(tmp_path: Path, name: str, resources: list[dict]):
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
def test_the_manifest_rejects_an_invalid_declaration(tmp_path: Path, patch: dict, message: str) -> None:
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
    def no_package_manager(argv):  # noqa: ANN001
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
    monkeypatch.setattr(R.shutil, "which", lambda name: "uv")
    calls: list[list[str]] = []

    def runner(argv):  # noqa: ANN001
        calls.append(argv)
        return R.RunOutcome(0, "", "")

    ctx = ResourceContext(home=tmp_path, repo_paths={"acme": tmp_path}, platform=PLATFORM, runner=runner)
    res = next(r for r in apply_resources([pkg], "box-1", PLATFORM, ctx, dry_run=True) if r.type == "package")
    assert res.action == "install"
    assert res.commands == [["uv", "tool", "install", "--force", desired["source"]["path"]]]
    assert calls == [["uv", "tool", "list"]]
