"""Ordinary project updates must not ask a stale Manager to verify its successor."""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory, mkstemp
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest
import update_driver
from agent_procutil import owned_process

from agent_worktrees import config, control_plane_providers, manager_launch_cli, manager_recovery, manager_release_custody, update_cli
from agent_worktrees.runtime_candidate import _native


@pytest.mark.parametrize("exit_code", [0, 7, 78])
@pytest.mark.parametrize("interrupted", [False, True])
def test_durable_release_deadline_waits_for_the_publisher_before_releasing_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exit_code: int, interrupted: bool,
) -> None:
    entered, release, completed = (tmp_path / name for name in ("entered", "release", "completed"))
    publisher = """
import sys, time
from pathlib import Path
evidence, entered, release, completed = map(Path, sys.argv[1:5])
entered.touch()
until = time.monotonic() + 10
while not release.exists() and time.monotonic() < until:
    time.sleep(0.01)
assert release.exists()
completed.write_bytes(evidence.read_bytes())
raise SystemExit(int(sys.argv[5]))
"""
    wrapper = """
import os, subprocess, sys
flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
code = subprocess.run([sys.executable, "-I", "-B", "-c", *sys.argv[1:]], creationflags=flags).returncode
if code == 78:
    print("confirmed-no-effect", flush=True)
raise SystemExit(code)
"""
    process_wait = subprocess.Popen.wait
    expired: list[int] = []
    interruptions: list[int] = []
    settled: list[bool] = []

    def wait(
        process: subprocess.Popen[str], timeout: float | None = None,
    ) -> int:
        if timeout is None:
            if interrupted and not interruptions:
                interruptions.append(process.pid)
                assert not completed.exists()
                release.touch()
                raise KeyboardInterrupt
            return process_wait(process)
        until = time.monotonic() + 10
        while not entered.exists() and time.monotonic() < until:
            time.sleep(0.01)
        assert entered.exists(), "publication did not start"
        try:
            return process_wait(process, timeout=timeout)
        except subprocess.TimeoutExpired:
            expired.append(process.pid)
            assert not completed.exists()
            if interrupted:
                raise KeyboardInterrupt from None
            release.touch()
            raise

    monkeypatch.setattr(subprocess.Popen, "wait", wait)
    with TemporaryDirectory(dir=tmp_path) as workspace:
        evidence = Path(workspace) / "adoption.json"
        evidence.write_bytes(b"fixture publication evidence")
        command = [
            sys.executable, "-I", "-B", "-c", wrapper, publisher, str(evidence),
            str(entered), str(release), str(completed), str(exit_code),
        ]
        def await_result() -> subprocess.CompletedProcess[str]:
            return manager_release_custody.await_durable_publication(
                command, cwd=tmp_path, env=dict(os.environ), timeout=0.1,
                on_settled=lambda: settled.append(completed.is_file()),
                no_effect=lambda result: result.returncode == 78 and result.stdout.strip() == "confirmed-no-effect",
            )

        if exit_code == 7:
            with pytest.raises(manager_recovery.RecoveryPublicationUnconfirmed, match="unknown.*before retrying"):
                await_result()
        elif interrupted:
            with pytest.raises(KeyboardInterrupt):
                await_result()
        else:
            assert await_result().returncode == exit_code
        assert len(expired) == 1
        assert settled == ([] if exit_code == 7 else [True])
        assert completed.read_bytes() == evidence.read_bytes()
    assert not evidence.exists()


def test_publisher_that_cannot_launch_releases_the_next_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    publication = _staging_publication()
    with pytest.raises(FileNotFoundError):
        with manager_release_custody.release_staging_workspace(tmp_path, nullcontext(), publication) as stage:
            stage.mark("publishing")
            monkeypatch.setattr(subprocess, "Popen", Mock(side_effect=FileNotFoundError("publisher missing")))
            manager_release_custody.await_durable_publication(
                [str(tmp_path / "missing")], cwd=tmp_path, env=dict(os.environ), timeout=1,
                on_settled=lambda: stage.mark("settled"),
            )
    with manager_release_custody.release_staging_workspace(tmp_path, nullcontext(), publication) as retry:
        assert retry.phase == "prepared"


def test_publisher_exit_does_not_wait_for_an_inherited_output_handle(tmp_path: Path) -> None:
    release, finished = (tmp_path / name for name in ("release", "finished"))
    descendant = """
import sys, time
from pathlib import Path
release, finished = map(Path, sys.argv[1:])
until = time.monotonic() + 8
while not release.exists() and time.monotonic() < until:
    time.sleep(0.01)
finished.touch()
"""
    publisher = """
import os, subprocess, sys
flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
subprocess.Popen([sys.executable, '-I', '-B', '-c', *sys.argv[1:]], creationflags=flags)
print('published', flush=True)
"""
    try:
        result = manager_release_custody.await_durable_publication(
            [str(_native(Path(sys.executable))), "-I", "-B", "-c", publisher, descendant, str(release), str(finished)],
            cwd=tmp_path, env=dict(os.environ), timeout=1,
        )
        assert result.returncode == 0 and result.stdout.strip() == "published"
        assert not finished.exists()
    finally:
        release.touch()
        until = time.monotonic() + 8
        while not finished.exists() and time.monotonic() < until:
            time.sleep(0.01)
    assert finished.exists()


@pytest.mark.parametrize("outcome", [
    "prepared", "current-reader", "adoption-changed", "child-refused", "cleanup", "permanent-cleanup",
])
def test_prepare_project_manager_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    def write(path: Path, data: bytes = b"") -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    root = tmp_path / "manager"
    slot = root / "versions" / "0.7.251-dev1"
    payload = slot / "payload"
    selector = root / "current-version"
    write(selector, slot.name.encode())
    write(payload / "pyproject.toml", b'[project]\nname="copilot-extensions-worktree-manager"\n')
    source = payload / "src/worktree_manager/source_config.py"
    write(source, f"DEFAULT_REPO = {str(tmp_path)!r}\nDEFAULT_REF = 'main'\n".encode())
    helper = Path("libs/versioned-runtime/standalone_build.py")
    write(payload / "scripts/runtime-input-provider" / helper, b"current" if outcome == "current-reader" else b"old")
    python = slot / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    write(python)

    package = tmp_path / "installed" / "agent_worktrees"
    scripts = package / "_runtime_assets/scripts"
    entry = scripts / "project_manager_update.py"
    write(entry)
    write(scripts / "project-manager-release" / helper, b"current")
    monkeypatch.setattr(manager_recovery, "__file__", str(package / "manager_recovery.py"))
    monkeypatch.setattr(manager_recovery, "sys", SimpleNamespace(prefix=str(tmp_path / "installed")))
    command = (str(root / "manager"),)
    adoption = manager_recovery.Adoption(
        root, command, ((selector, hashlib.sha256(selector.read_bytes()).hexdigest()),),
        tmp_path / "registry", (), (0, 0, 0, 0),
    )
    monkeypatch.setattr(manager_recovery, "adopted_manager", lambda: adoption)
    monkeypatch.setattr(update_driver, "participant_environment", lambda: {"TEST_WITNESS": "owned"})
    monkeypatch.setattr(manager_launch_cli, "_agent_worktrees_launch_command", Mock(return_value=["engine"]))

    events: list[str] = []
    uncertain = owned_process.OwnedCleanupError(None, cleanup_resources=[("descriptor", 42)])

    @contextmanager
    def lease(selected_root: Path, version: str) -> Iterator[None]:
        assert (selected_root, version) == (root, slot.name)
        events.append("lease")
        if outcome == "adoption-changed":
            source.write_bytes(b"changed")
        try:
            yield
        finally:
            events.append("release")

    publication = _staging_publication()
    monkeypatch.setattr(manager_recovery, "_runtime_api", lambda: SimpleNamespace(
        retention_lease=lease, _runtime_component=lambda _: publication,
    ))

    def stage(argv: list[str], *, env: dict[str, str], **_options: object) -> subprocess.CompletedProcess[str]:
        assert events == ["lease"]
        events.append("launch")
        assert argv[1:3] == ["-I", "-B"] and argv[-3] == str(root) and argv[-1] == "--stage-only"
        evidence_path = Path(argv[-2])
        evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
        assert evidence["root"] == str(root)
        assert [str(source), hashlib.sha256(source.read_bytes()).hexdigest()] in evidence["evidence"]
        assert env["TEST_WITNESS"] == "owned" and env["WORKTREE_MANAGER_ROOT"] == str(root)
        if outcome == "permanent-cleanup":
            raise uncertain
        if outcome == "cleanup":
            def cleanup(deadline: float) -> None:
                assert time.monotonic() < deadline <= time.monotonic() + 5
                assert evidence_path.is_file() and "release" not in events
                events.append("retry")
                if events.count("retry") == 1:
                    raise TimeoutError("native cleanup remains unconfirmed")

            raise owned_process.OwnedCleanupError(None, cleanup_retry=cleanup)
        notify = _options["on_settled"]
        assert callable(notify)
        notify()
        return subprocess.CompletedProcess(
            argv, 3 if outcome == "child-refused" else 0, json.dumps({
                "schema": "worktree-manager.project-release-stage", "root": str(root),
                "slot": None, "completion": None, "reused": False,
            }), "invalid artifact",
        )

    monkeypatch.setattr(owned_process, "run_caller_owned", stage)
    monkeypatch.setattr(manager_release_custody, "time", SimpleNamespace(monotonic=time.monotonic, sleep=lambda _: None))
    monkeypatch.setattr(
        manager_recovery, "_await_durable_publication",
        lambda *_args, **_kwargs: pytest.fail("staging did not admit any publication"),
    )
    if outcome == "permanent-cleanup":
        custody = manager_release_custody
        staging = root / ".installer-inputs" / "manager-project-release-stage"
        try:
            with pytest.raises(custody.StagingCleanupUnconfirmed) as refusal:
                manager_recovery.prepare_project_manager_release(command, "example")
            assert refusal.value.__cause__ is uncertain
            assert custody._retained[staging][1] is uncertain
            assert (staging / "adoption.json").is_file() and events == ["lease", "launch"]
            with pytest.raises(RuntimeError, match="staging is fenced"):
                manager_recovery.prepare_project_manager_release(command, "example")
            assert events.count("launch") == 1
        finally:
            if staged := custody._retained.pop(staging, None):
                staged[0].close()
    elif outcome in ("adoption-changed", "child-refused", "cleanup"):
        reason = {
            "adoption-changed": "adoption/source changed",
            "child-refused": r"exit 3.*invalid artifact",
            "cleanup": "before publication; staging cleanup confirmed",
        }[outcome]
        with pytest.raises(manager_recovery.RecoveryRefused, match=reason) as failure:
            manager_recovery.prepare_project_manager_release(command, "example")
        if outcome == "cleanup":
            assert isinstance(failure.value.__cause__, owned_process.OwnedCleanupError)
        assert selector.read_text() == slot.name
    else:
        manager_recovery.prepare_project_manager_release(command, "example")
    assert events == {
        "current-reader": [], "adoption-changed": ["lease", "release"],
        "prepared": ["lease", "launch", "release"], "child-refused": ["lease", "launch", "release"],
        "cleanup": ["lease", "launch", "retry", "retry", "release"],
        "permanent-cleanup": ["lease", "launch", "release"],
    }[outcome]


def _staging_publication() -> ModuleType:
    module = ModuleType("test_stage_publication")
    setattr(module, "target_leases", lambda *_: nullcontext())
    setattr(module, "state_path", lambda path, **_: path.read_bytes() if path.is_file() else None)
    setattr(module, "CopyPublication", SimpleNamespace(_bytes=lambda _path, snapshot: snapshot))
    setattr(module, "_publish_receipt", lambda source, target: source.rename(target))
    setattr(module, "_temporary_file", lambda parent, prefix: mkstemp(dir=parent, prefix=prefix))
    setattr(module, "_pairs", dict)
    setattr(module, "replace_selector", lambda source, target: source.replace(target))
    return module


@pytest.mark.parametrize("phase", ["prepared", "stage-settled", "staging", "publishing"])
def test_restart_only_archives_positive_stage_settlement(tmp_path: Path, phase: str) -> None:
    from agent_procutil import no_window_kwargs
    from zdd.diagnostics import process_start_time

    workspace = tmp_path / "manager-project-release-stage"
    workspace.mkdir()
    evidence = workspace / "adoption.json"
    evidence.write_text("fixture retained evidence", encoding="utf-8")
    publication = _staging_publication()
    with subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", "import sys; sys.stdin.buffer.read(1)"],
        stdin=subprocess.PIPE, **no_window_kwargs(),
    ) as prior:
        identity = process_start_time(prior.pid)
        assert prior.stdin is not None and identity
        manager_release_custody.StageWorkspace(workspace, prior.pid, identity, publication).mark(phase)
        with pytest.raises(RuntimeError, match="staging is fenced"):
            with manager_release_custody.release_staging_workspace(tmp_path, nullcontext(), publication):
                pytest.fail("the prior worker is still alive")
        prior.stdin.write(b"x")
        prior.stdin.flush()
        assert prior.wait(timeout=10) == 0
    if phase in ("prepared", "stage-settled"):
        with manager_release_custody.release_staging_workspace(tmp_path, nullcontext(), publication) as stage:
            assert stage.path == workspace and not evidence.exists()
            archived = list(tmp_path.glob("manager-project-release-stage-retired-*"))
            assert len(archived) == 1 and (archived[0] / evidence.name).read_text() == "fixture retained evidence"
    else:
        with pytest.raises(RuntimeError, match="staging is fenced"):
            with manager_release_custody.release_staging_workspace(tmp_path, nullcontext(), publication):
                pytest.fail("the old child or publisher has no settlement proof")
        assert evidence.is_file()


@pytest.mark.parametrize("phase", ["unclaimed", "before-start", "started", "settled", "live", "foreign", "legacy"])
def test_explicit_retry_archives_only_proven_settled_staging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str) -> None:
    from zdd import process_exit

    workspace = tmp_path / "manager-project-release-stage"
    workspace.mkdir()
    publication = _staging_publication()
    stage = manager_release_custody.StageWorkspace(workspace, 42, "original birth", publication)
    token = stage.start_staging({})["WORKTREE_MANAGER_STAGE_ATTEMPT"]
    monkeypatch.setattr(process_exit, "observe_original_exit", lambda pid, birth: (pid, birth) in (
        [(42, "original birth")] + ([] if phase == "live" else [(43, "stager birth")])
    ))
    binding = {"root": str(tmp_path.parent), "stage_token": token}
    if phase != "unclaimed":
        (workspace / "stager.json").write_text(json.dumps({
            **binding, "stage_token": "unrelated" if phase == "foreign" else token,
            "schema": "worktree-manager.project-release-stager", "pid": 43, "birth": "stager birth",
            "revision": 1 if phase == "legacy" else 2,
        }), encoding="utf-8")
    if phase in ("started", "settled", "live", "foreign"):
        (workspace / "staging-started.json").write_text(json.dumps({
            **binding, "schema": "worktree-manager.project-release-staging-started",
        }), encoding="utf-8")
    if phase in ("settled", "live", "foreign"):
        (workspace / "staging-settled.json").write_text(json.dumps({
            **binding, "schema": "worktree-manager.project-release-staging-settled",
        }), encoding="utf-8")
    authorize, reconcile = Mock(), Mock()
    if phase not in ("unclaimed", "before-start", "settled"):
        with pytest.raises(RuntimeError, match="staging is fenced"):
            manager_release_custody.reconcile_previous_publication(tmp_path, publication, reconcile, authorize)
        assert workspace.is_dir()
    else:
        manager_release_custody.reconcile_previous_publication(tmp_path, publication, reconcile, authorize)
        archive, = tmp_path.glob("manager-project-release-stage-retired-*")
        assert not workspace.exists() and (archive / "custody.json").is_file()
    authorize.assert_called_once_with()
    reconcile.assert_not_called()


@pytest.mark.parametrize("allowed", [False, True])
def test_bound_project_update_settles_retained_attempt_before_probing_missing_launcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, allowed: bool,
) -> None:
    root = tmp_path / "manager"
    inputs = root / ".installer-inputs"
    (inputs / "manager-project-release-stage").mkdir(parents=True)
    launcher = tmp_path / "worktree-manager"
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(root))
    monkeypatch.setattr(update_driver, "participant_environment", lambda: {"TEST_CUSTODY": "fixture"})
    monkeypatch.setattr(manager_release_custody, "explicit_publication_retry", Mock(return_value=allowed))
    monkeypatch.setattr(manager_recovery, "_registration", Mock(
        return_value=(SimpleNamespace(provider="worktree-manager", provider_root=str(root)), ()),
    ))

    def restore(*_args: object) -> None:
        assert not launcher.exists()
        launcher.touch()

    recover = Mock(side_effect=restore)
    monkeypatch.setattr(manager_recovery, "_reconcile_prior_release", recover)
    monkeypatch.setattr(config, "active_project", lambda: "example")
    monkeypatch.setattr(update_cli, "_usable_worktree_manager", lambda: str(launcher) if launcher.exists() else None)
    handoff = Mock(return_value=23)
    monkeypatch.setattr(update_cli, "_exec_worktree_manager", handoff)
    assert update_cli.manager_handoff(argparse.Namespace()) == (23 if allowed else None)
    if allowed:
        recover.assert_called_once()
        assert handoff.call_args.args[:2] == (str(launcher), "example")
    else:
        recover.assert_not_called()
        handoff.assert_not_called()


@pytest.mark.parametrize("registered", [False, True])
def test_interrupted_worker_archives_only_never_started_or_reconciled_attempts(tmp_path: Path, registered: bool) -> None:
    from agent_procutil import no_window_kwargs
    from zdd.diagnostics import process_start_time

    inputs = tmp_path / ".installer-inputs"
    workspace = inputs / "manager-project-release-stage"
    workspace.mkdir(parents=True)
    evidence = workspace / "adoption.json"
    evidence.write_bytes(b"fixture publication evidence")
    publication = _staging_publication()
    with subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", "import sys; sys.stdin.buffer.read(1)"],
        stdin=subprocess.PIPE, **no_window_kwargs(),
    ) as worker, subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", "import sys; sys.stdin.buffer.read(1)"],
        stdin=subprocess.PIPE, **no_window_kwargs(),
    ) as publisher:
        identity = process_start_time(worker.pid)
        assert worker.stdin is not None and identity
        stage = manager_release_custody.StageWorkspace(workspace, worker.pid, identity, publication)
        attempt = stage.begin_publication("2.0.0", "b" * 64)
        retry = Mock()
        authorized = Mock()
        with pytest.raises(RuntimeError, match="staging is fenced"):
            manager_release_custody.reconcile_previous_publication(inputs, publication, retry, authorized)
        if registered:
            (workspace / "publisher.json").write_text(json.dumps({
                "schema": "worktree-manager.project-release-publisher", "root": str(tmp_path),
                "generation": attempt.generation, "completion": attempt.completion, "attempt": attempt.token,
                "pid": publisher.pid, "birth": process_start_time(publisher.pid),
            }), encoding="utf-8")
        worker.stdin.write(b"x")
        worker.stdin.flush()
        assert worker.wait(timeout=10) == 0
        if registered:
            with pytest.raises(RuntimeError, match="staging is fenced"):
                manager_release_custody.reconcile_previous_publication(inputs, publication, retry, authorized)
        assert publisher.stdin is not None
        publisher.stdin.write(b"x")
        publisher.stdin.flush()
        assert publisher.wait(timeout=10) == 0
    retry.assert_not_called()
    with pytest.raises(RuntimeError, match="staging is fenced"):
        with manager_release_custody.release_staging_workspace(inputs, nullcontext(), publication):
            pytest.fail("staging alone cannot release an unresolved publication")
    if registered:
        retry.side_effect = manager_recovery.RecoveryPublicationUnconfirmed("no attributable journal")
        with pytest.raises(manager_recovery.RecoveryPublicationUnconfirmed):
            manager_release_custody.reconcile_previous_publication(inputs, publication, retry, authorized)
        assert evidence.is_file()
        retry.side_effect = None
    manager_release_custody.reconcile_previous_publication(inputs, publication, retry, authorized)
    if registered:
        retry.assert_called_with(attempt)
    else:
        retry.assert_not_called()
    archive = list(inputs.glob("manager-project-release-stage-retired-*"))
    assert not workspace.exists() and len(archive) == 1
    assert (archive[0] / evidence.name).read_bytes() == b"fixture publication evidence"


def test_prior_publication_recovery_launches_from_the_native_volume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "installed" / "manager"
    inputs = root / ".installer-inputs"
    inputs.mkdir(parents=True)
    attempt = manager_release_custody.PublicationAttempt("2.0.0", "b" * 64, "c" * 32)
    runtime = ModuleType("test_retained_runtime")
    lease = Mock(return_value=nullcontext())
    monkeypatch.setattr(runtime, "retention_lease", lease, raising=False)
    monkeypatch.setattr(runtime, "_runtime_component", lambda _: _staging_publication(), raising=False)
    monkeypatch.setattr(manager_recovery, "_runtime_api", lambda: runtime)
    monkeypatch.setattr(manager_recovery, "_project_release_scripts", lambda: tmp_path)
    monkeypatch.setattr(manager_recovery, "explicit_publication_retry", lambda *_: True)
    monkeypatch.setattr(manager_recovery, "_publisher_invocation", lambda *_: ["native-publisher"])

    def retry(
        _inputs: Path, _publication: ModuleType, reconcile: Callable[[manager_release_custody.PublicationAttempt], None],
        authorize: Callable[[], None],
    ) -> None:
        authorize()
        reconcile(attempt)

    def publish(argv: list[str], *, cwd: Path, env: dict[str, str], timeout: float) -> subprocess.CompletedProcess[str]:
        assert cwd == (Path(root.anchor) if os.name == "nt" else root)
        assert argv == ["native-publisher", "--reconcile", str(root), attempt.generation, "example", attempt.token]
        return subprocess.CompletedProcess(argv, 0, json.dumps({
            "schema": "worktree-manager.project-release-reconciled", "root": str(root),
            "generation": attempt.generation, "attempt": attempt.token,
        }), "")

    monkeypatch.setattr(manager_recovery, "reconcile_previous_publication", retry)
    execute = Mock(side_effect=publish)
    monkeypatch.setattr(manager_recovery, "_await_durable_publication", execute)
    manager_recovery._reconcile_prior_release(root, "example", inputs, {})
    execute.assert_called_once()
    lease.assert_called_once_with(root, attempt.generation)


@pytest.mark.parametrize("outcome", [
    "published", "prep-timeout", "changed", "unconfirmed", "refused", "foreign-refusal", "rolled-back",
])
def test_staging_is_cancellable_before_the_retained_publication_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    root = tmp_path / "manager"
    slot = root / "versions" / "1.2.3"
    bootstrap = slot / ".runtime-bootstrap"
    bootstrap.mkdir(parents=True)
    launcher = bootstrap / "runtime_launcher.py"
    launcher.touch()
    python = slot / "python"
    python.touch()
    evidence = tmp_path / "adoption.json"
    evidence.touch()
    complete = slot / ".install-complete.json"
    complete.write_bytes(b"fixture completion")
    receipt = json.dumps({
        "schema": "worktree-manager.project-release-stage", "root": str(root), "slot": str(slot),
        "completion": hashlib.sha256(complete.read_bytes()).hexdigest(), "reused": True,
    })
    entry = tmp_path / "project_manager_update.py"
    entry.touch()
    adoption = manager_recovery.Adoption(root, (), (), tmp_path / "providers", (), (0, 0, 0, 0))
    events: list[str] = []

    def stage(argv: list[str], **options: object) -> subprocess.CompletedProcess[str]:
        assert argv[-1] == "--stage-only" and "--publish" not in argv
        assert options["timeout"] == 1800 and callable(options["on_settled"])
        events.append("stage")
        if outcome == "prep-timeout":
            raise subprocess.TimeoutExpired(argv, 1800)
        if outcome == "changed":
            complete.write_bytes(b"replaced candidate")
        return subprocess.CompletedProcess(argv, 0, receipt, "")

    @contextmanager
    def lease(selected_root: Path, version: str) -> Iterator[None]:
        assert selected_root == root and version == slot.name
        events.append("retained")
        try:
            yield
        finally:
            events.append("released")

    runtime = ModuleType("test_retained_runtime")
    monkeypatch.setattr(runtime, "retention_lease", lease, raising=False)
    monkeypatch.setattr(runtime, "is_complete", lambda *_: True, raising=False)
    monkeypatch.setattr(runtime, "slot_python", lambda *_: python, raising=False)
    workspace = manager_release_custody.StageWorkspace(tmp_path, 42, "fixture", _staging_publication())

    def apply(argv: list[str], **options: object) -> subprocess.CompletedProcess[str]:
        assert events == ["stage", "retained"] and evidence.is_file()
        assert options["timeout"] == 1800
        assert workspace.attempt is not None
        assert argv == [
            str(_native(python)), "-I", "-S", "-B", "-X", "utf8", str(_native(launcher)),
            str(_native(entry)), "--publish", str(root), str(evidence), slot.name, workspace.attempt.token, "--reused",
        ]
        events.append("publish")
        status = 7 if outcome == "unconfirmed" else 0
        stdout = ""
        if outcome in ("refused", "foreign-refusal", "rolled-back"):
            status = 79 if outcome == "rolled-back" else 78
            stdout = json.dumps({
                "schema": f"worktree-manager.project-release-{'rolled-back' if status == 79 else 'no-effect'}",
                "root": str(tmp_path / "foreign" if outcome == "foreign-refusal" else root),
                "generation": slot.name, "attempt": workspace.attempt.token,
            })
        completed = subprocess.CompletedProcess(argv, status, stdout, "")
        no_effect, settled = options["no_effect"], options["on_settled"]
        assert callable(no_effect) and callable(settled)
        if not status or no_effect(completed):
            settled()
        return completed

    monkeypatch.setattr(owned_process, "run_caller_owned", stage)
    monkeypatch.setattr(manager_recovery, "_await_durable_publication", apply)
    def run() -> None:
        manager_recovery._stage_and_publish_release(adoption, entry, evidence, python, {}, runtime, stage=workspace)

    if outcome == "prep-timeout":
        with pytest.raises(manager_recovery.RecoveryTimeout, match="before publication"):
            run()
        assert events == ["stage"]
    elif outcome == "changed":
        with pytest.raises(manager_recovery.RecoveryRefused, match="changed before publication"):
            run()
        assert events == ["stage", "retained", "released"]
    elif outcome in ("unconfirmed", "foreign-refusal"):
        with pytest.raises(manager_recovery.RecoveryPublicationUnconfirmed):
            run()
        assert workspace.phase == "publishing"
        assert events == ["stage", "retained", "publish", "released"]
    elif outcome in ("refused", "rolled-back"):
        reason = "rolled back" if outcome == "rolled-back" else "refused before activation"
        with pytest.raises(manager_recovery.RecoveryRefused, match=reason):
            run()
        assert workspace.phase == "settled"
        assert events == ["stage", "retained", "publish", "released"]
    else:
        run()
        assert workspace.phase == "settled"
        assert events == ["stage", "retained", "publish", "released"]


def test_staging_launches_through_the_native_settlement_runner(tmp_path: Path) -> None:
    entry, evidence = tmp_path / "stage.py", tmp_path / "adoption.json"
    evidence.write_text("available", encoding="utf-8")
    entry.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "root, evidence, phase = sys.argv[1:]\n"
        "assert phase == '--stage-only' and Path(evidence).read_text() == 'available'\n"
        "Path(evidence).with_name('settled').touch()\n"
        "print(json.dumps(dict(schema='worktree-manager.project-release-stage', "
        "root=root, slot=None, completion=None, reused=False)))\n",
        encoding="utf-8",
    )
    adoption = manager_recovery.Adoption(tmp_path, (), (), tmp_path / "providers", (), (0, 0, 0, 0))
    manager_recovery._stage_and_publish_release(
        adoption, entry, evidence, Path(sys.executable), dict(os.environ), ModuleType("test_retained_runtime"),
    )
    assert (tmp_path / "settled").is_file()


@pytest.mark.parametrize("outcome", [
    "v2", "stable-v1", "unsafe-v1", "canonical-v1", "invalid-canonical-v1", "packaged-v2",
])
def test_retained_reader_advisory_evidence_preserves_the_registry_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    root = tmp_path / "manager"
    root.mkdir()
    (root / "current-version").write_text("1.0.0", encoding="utf-8")
    registry = tmp_path / "registry"
    registry.mkdir()
    use_canonical = outcome.endswith("canonical-v1")
    primary = "worktree-manager.cmd" if os.name == "nt" else "worktree-manager"
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    command = (str(tmp_path / ".local" / "bin" / primary),)
    original = {
        "provider": "worktree-manager", "schema_version": 1,
        "provider_root": str(root), "command": list(command), "minimum_version": "0.1.0-dev21",
    }
    alias = registry / "registered-manager.json"
    canonical = registry / "worktree-manager.json"
    if not use_canonical:
        alias.write_text(json.dumps(original), encoding="utf-8")
    if outcome in ("unsafe-v1", "packaged-v2") or use_canonical:
        generated = {
            **original, "resident_picker": {
                "version": 1, "command": [*command, "--resident-picker"],
                "session": {"version": 1, "root": str(root)},
            },
        }
        if outcome == "invalid-canonical-v1":
            del generated["minimum_version"]
        canonical.write_text(json.dumps(generated), encoding="utf-8")
    adoption = manager_recovery.Adoption(
        root, command, () if use_canonical else ((alias, hashlib.sha256(alias.read_bytes()).hexdigest()),),
        registry, () if use_canonical else (alias.name,), (0, 1, 0, 21),
        advisory_cards="canonical" if use_canonical else "legacy-alias",
    )
    monkeypatch.setattr(control_plane_providers, "_application_layout_selected", lambda: False)
    evidence = tmp_path / "adoption.json"
    python = tmp_path / "retained" / "python"

    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if outcome == "packaged-v2":
            pytest.fail("the packaged verifier must not depend on the retained reader")
        assert argv[:4] == [str(python), "-I", "-B", "-c"]
        assert argv[-2:] == [str(evidence), str(root)]
        assert json.loads(evidence.read_bytes())["version"] == 2
        return subprocess.CompletedProcess(argv, 0 if outcome == "v2" else 1, "", "")

    monkeypatch.setattr(manager_recovery, "_run", run)
    if outcome == "packaged-v2":
        verifier = tmp_path / "runtime_recovery.py"
        verifier.touch()
        manager_recovery._prepare_project_adoption_evidence(
            adoption, evidence, python=python, env={}, verifier=verifier,
        )
        observed = json.loads(evidence.read_bytes())
        assert observed["version"] == 2 and observed["effective_registrations"] == [alias.name]
    elif outcome in ("unsafe-v1", "invalid-canonical-v1"):
        with pytest.raises(manager_recovery.RecoveryRefused, match="cannot verify advisory"):
            manager_recovery._prepare_project_adoption_evidence(adoption, evidence, python=python, env={})
    else:
        manager_recovery._prepare_project_adoption_evidence(adoption, evidence, python=python, env={})
        observed = json.loads(evidence.read_bytes())
        assert observed["version"] == (2 if outcome == "v2" else 1)
        bound = canonical if use_canonical else alias
        assert observed["registrations"] == [bound.name]
        assert observed["evidence"] == [[str(bound), hashlib.sha256(bound.read_bytes()).hexdigest()]]


@pytest.mark.parametrize("changed", [None, "extra", "modified", "unbound"])
def test_pinned_v1_source_requires_the_one_unchanged_legacy_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: str | None,
) -> None:
    registry = tmp_path / "providers"
    registry.mkdir()
    alias = registry / "registered-manager.json"
    alias.write_bytes(b"fixture source evidence")
    adoption = manager_recovery.Adoption(
        tmp_path, (str(tmp_path / "worktree-manager"),),
        () if changed == "unbound" else ((alias, hashlib.sha256(alias.read_bytes()).hexdigest()),),
        registry, (alias.name,), (0, 1, 0, 21), advisory_cards="legacy-alias",
    )
    probes: list[bool] = []

    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        assert "--describe-recovery" in argv
        advisory = "--advisory-evidence" in argv
        probes.append(advisory)
        if advisory:
            if changed == "modified":
                alias.write_bytes(b"changed")
            elif changed == "extra":
                (registry / "worktree-manager.json").touch()
            return subprocess.CompletedProcess(argv, 2, "", "unsupported option")
        return subprocess.CompletedProcess(argv, 0, json.dumps({
            "schema": "copilot-extensions.manager-recovery-entry",
            "version": 1, "provider": "worktree-manager",
        }), "")

    monkeypatch.setattr(manager_recovery, "_run", run)
    arguments: tuple[manager_recovery.Adoption, Path, Path, str, dict[str, str]] = (
        adoption, tmp_path / "runtime_install.py", tmp_path, "python", {},
    )
    if changed:
        with pytest.raises(manager_recovery.RecoveryRefused):
            manager_recovery._negotiate_source_recovery(*arguments)
        assert probes == [True]
    else:
        strict = manager_recovery._negotiate_source_recovery(*arguments)
        assert probes == [True, False] and not strict.advisory_cards
        evidence = tmp_path / "adoption.json"
        manager_recovery._write_adoption_evidence(strict, evidence, advisory_supported=False)
        assert json.loads(evidence.read_bytes())["version"] == 1


@pytest.mark.parametrize("stale", [False, True])
@pytest.mark.parametrize("mixed_case", [False, pytest.param(True, marks=pytest.mark.skipif(
    os.name != "nt", reason="Native Windows case-insensitive registration",
))])
def test_pinned_v1_source_accepts_only_the_bound_canonical_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stale: bool, mixed_case: bool,
) -> None:
    registry = tmp_path / "providers"
    registry.mkdir()
    root = tmp_path / "manager"
    root.mkdir()
    (root / "current-version").write_text("1.0.0", encoding="utf-8")
    primary = "worktree-manager.cmd" if os.name == "nt" else "worktree-manager"
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    command = (str(tmp_path / ".local" / "bin" / primary),)
    card = registry / ("worktree-Manager.json" if mixed_case else "worktree-manager.json")
    target = tmp_path / "other" if stale else root
    card.write_text(json.dumps({
        "provider": "worktree-manager", "schema_version": 1,
        "provider_root": str(target), "command": list(command), "minimum_version": "0.1.0-dev21",
        "resident_picker": {
            "version": 1, "command": [*command, "--resident-picker"],
            "session": {"version": 1, "root": str(target)},
        },
    }), encoding="utf-8")
    adoption = manager_recovery.Adoption(
        root, command, (), registry, (), (0, 1, 0, 21), advisory_cards="canonical",
    )
    probes: list[bool] = []

    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        advisory = "--advisory-evidence" in argv
        probes.append(advisory)
        return subprocess.CompletedProcess(argv, 2 if advisory else 0, json.dumps({
            "schema": "copilot-extensions.manager-recovery-entry",
            "version": 1, "provider": "worktree-manager",
        }), "")

    monkeypatch.setattr(manager_recovery, "_run", run)
    if stale:
        with pytest.raises(manager_recovery.RecoveryRefused):
            manager_recovery._negotiate_source_recovery(adoption, tmp_path / "runtime_install.py", tmp_path, "python", {})
        assert probes == [True]
    else:
        strict = manager_recovery._negotiate_source_recovery(
            adoption, tmp_path / "runtime_install.py", tmp_path, "python", {},
        )
        assert probes == [True, False] and not strict.advisory_cards
        assert strict.evidence == ((card, hashlib.sha256(card.read_bytes()).hexdigest()),)
        assert strict.registrations == (card.name,)


@pytest.mark.parametrize("valid", [True, False], ids=["published-release", "invalid-release"])
def test_project_update_admits_release_before_manager_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, valid: bool,
) -> None:
    root = tmp_path / "manager"
    root.mkdir()
    selector = root / "current-version"
    selector.write_text("0.7.251-dev1", encoding="utf-8")
    command = (str(tmp_path / "registered-manager"),)
    calls: list[str] = []

    def prepare(selected: tuple[str, ...], project: str) -> None:
        assert tuple(selected) == command and project == "example"
        calls.append("preparation")
        if not valid:
            raise ValueError("artifact digest mismatch")
        selector.write_text("0.7.261-dev1", encoding="utf-8")

    def exec_manager(executable: str, argv: list[str], env: dict[str, str]) -> None:
        assert executable == command[0]
        assert argv == [*command, "update", "--project", "example"]
        calls.append("manager")
        assert selector.read_text(encoding="utf-8") == "0.7.261-dev1"
        raise SystemExit(0)

    monkeypatch.setattr(update_cli, "_usable_worktree_manager", lambda: command)
    monkeypatch.setattr(config, "active_project", lambda: "example")
    core = SimpleNamespace(_exec_worktree_manager=manager_launch_cli._exec_worktree_manager)
    monkeypatch.setattr(update_cli, "_core", lambda: core)
    monkeypatch.setattr(update_cli, "_invocation_update_context", lambda: None)
    monkeypatch.setattr(manager_launch_cli, "platform", SimpleNamespace(system=lambda: "Linux"))
    monkeypatch.setattr(manager_launch_cli, "_agent_worktrees_launch_command", Mock(return_value=["engine"]))
    monkeypatch.setattr(os, "execvpe", exec_manager)
    monkeypatch.setattr(manager_recovery, "prepare_project_manager_release", prepare)
    if valid:
        with pytest.raises(SystemExit) as launched:
            update_cli.manager_handoff(argparse.Namespace())
        assert launched.value.code == 0
    else:
        assert update_cli.manager_handoff(argparse.Namespace()) == 1
    assert calls == (["preparation", "manager"] if valid else ["preparation"])
    if not valid:
        assert selector.read_text(encoding="utf-8") == "0.7.251-dev1"
