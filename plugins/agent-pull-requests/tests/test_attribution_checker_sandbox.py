"""Verify Docker admission, isolation arguments and unknown-outcome cleanup."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_procutil import SyncProcessLaunchError
from agent_procutil.owned_process import OwnedCleanupError
from agent_pull_requests import attribution_checker_custody as custody
from agent_pull_requests import attribution_checker_sandbox as sandbox
from agent_pull_requests.attribution_checker_executable import trusted_command
from agent_pull_requests.attribution_recovery_proof import RecoveryRefusal

_IMAGE = "sha256:" + "d" * 64
_CONTAINER = "e" * 64
_HEAD = "a" * 40
_BASE = "b" * 40
_REQUIRE_CREATE_EXECUTABLE = sandbox._require_create_executable


@pytest.fixture(autouse=True)
def fake_pinned_checkout(monkeypatch: pytest.MonkeyPatch) -> None:
    def export(root: Path, head: str, base: str, checker: Path, expected: bytes, archive: Path,
               *, lease: custody.CheckerLease) -> None:
        assert head == _HEAD and base == _BASE and checker == Path("checks/checker.py") and expected == b"pass"
        archive.write_bytes(b"synthetic-checkout")

    monkeypatch.setattr(sandbox, "checker_checkout", export)
    monkeypatch.setattr(sandbox, "_require_create_executable", lambda docker: None)


@pytest.mark.parametrize(
    "behavior", [
        "pass", "volumes", "timeout", "lost_create", "failed_start", "wrong_owner", "interrupted", "interrupt_rm",
        "auto_removed", "rm_missing_short_id",
    ],
)
def test_checker_never_mounts_host_state_or_uses_network(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, behavior: str,
) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []
    packet: dict[str, Any] = {}

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((argv, kwargs))
        if argv[3] == "image":
            line = 'linux {"/data":{}}' if behavior == "volumes" else "linux null"
            return subprocess.CompletedProcess(argv, 0, line, "")
        if argv[3] == "create":
            if behavior == "lost_create" or behavior == "wrong_owner":
                kwargs["on_settled"]()
                raise subprocess.TimeoutExpired(argv, 15)
            return subprocess.CompletedProcess(argv, 0, _CONTAINER, "")
        if argv[3] == "container":
            created = calls[1][0]
            owner = created[created.index("--label") + 1].split("=")[1]
            return subprocess.CompletedProcess(argv, 0, f"{_CONTAINER} {owner if behavior != 'wrong_owner' else 'f' * 32}", "")
        if argv[3] == "rm":
            if behavior == "interrupt_rm":
                raise KeyboardInterrupt
            if behavior in ("auto_removed", "rm_missing_short_id"):
                missing = _CONTAINER if behavior == "auto_removed" else _CONTAINER[:-1]
                return subprocess.CompletedProcess(argv, 1, "", f"Error response from daemon: No such container: {missing}")
            return subprocess.CompletedProcess(argv, 0, "", "")
        stream = kwargs["stdin_stream"]
        packet.update(json.loads(stream.readline()))
        assert stream.read() == b"synthetic-checkout"
        if behavior == "timeout":
            kwargs["on_settled"]()
            raise subprocess.TimeoutExpired(argv, 30)
        if behavior in ("failed_start", "interrupt_rm"):
            return subprocess.CompletedProcess(argv, 125, "", "")
        if behavior == "interrupted":
            kwargs["on_settled"]()
            raise KeyboardInterrupt
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(sandbox, "docker_command", lambda root: "/fixture/docker")
    monkeypatch.setattr(sandbox, "run_caller_owned", run)
    monkeypatch.setenv("FIXTURE_SECRET", "synthetic")
    if behavior in ("pass", "auto_removed"):
        assert sandbox.check_isolated(_IMAGE, b"pass", {"action": "edited"}, source_root=tmp_path,
                                      head=_HEAD, base=_BASE, host="forge.test", checker_path=Path("checks/checker.py"),
                                      state_root=tmp_path)
    elif behavior == "interrupted":
        with pytest.raises(KeyboardInterrupt):
            sandbox.check_isolated(_IMAGE, b"pass", {"action": "edited"}, source_root=tmp_path,
                                   head=_HEAD, base=_BASE, host="forge.test", checker_path=Path("checks/checker.py"),
                                   state_root=tmp_path)
    else:
        detail = {
            "volumes": "declared volumes", "timeout": "did not finish",
            "lost_create": "creation was not confirmed", "failed_start": "rejected",
            "wrong_owner": "identity or ownership could not be verified", "interrupt_rm": "cleanup is unconfirmed",
            "rm_missing_short_id": "container removal could not be verified",
        }[behavior]
        with pytest.raises(RecoveryRefusal, match=detail):
            sandbox.check_isolated(_IMAGE, b"pass", {"action": "edited"}, source_root=tmp_path,
                                   head=_HEAD, base=_BASE, host="forge.test", checker_path=Path("checks/checker.py"),
                                   state_root=tmp_path)
    assert (tmp_path / "attribution-checker-inflight").exists() is (
        behavior in ("wrong_owner", "interrupt_rm", "rm_missing_short_id")
    )
    if behavior == "volumes":
        assert len(calls) == 1
        return
    flags, _ = calls[1]
    assert {"--pull=never", "--network=none", "--read-only", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--log-driver=none", "--no-healthcheck",
            "--user", _IMAGE} <= set(flags)
    assert "--mount" not in flags and "--volume" not in flags
    if behavior in ("lost_create", "wrong_owner"):
        assert calls[2][0][-1] == flags[flags.index("--name") + 1]
        assert [call[0][3] for call in calls[2:]] == (
            ["container", "rm"] if behavior == "lost_create" else ["container"]
        )
        return
    start, options = calls[2]
    assert start[3:] == ["start", "--attach", "--interactive", _CONTAINER]
    assert "FIXTURE_SECRET" not in options["env"]
    assert packet["head"] == _HEAD and packet["checker"] == "checks/checker.py"
    if behavior in ("timeout", "failed_start", "interrupted", "interrupt_rm", "auto_removed", "rm_missing_short_id"):
        assert calls[3][0][3:5] == ["container", "inspect"]
        assert calls[3][0][-1] == _CONTAINER
        assert calls[4][0][3:] == ["rm", "--force", _CONTAINER]


@pytest.mark.parametrize("stage", ["inspect", "create", "start", "remove"])
def test_owned_cleanup_settles_before_another_docker_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stage: str,
) -> None:
    flow: list[str] = []
    owner = ""

    def settle(deadline: float) -> None:
        flow.append("settled")

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal owner
        cmd = argv[3]
        flow.append(cmd)
        if cmd == "create":
            owner = argv[argv.index("--label") + 1].split("=")[1]
        if (cmd, stage) in (("image", "inspect"), ("create", "create"), ("start", "start")):
            raise OwnedCleanupError(None, cleanup_retry=settle)
        if cmd == "create":
            return subprocess.CompletedProcess(argv, 0, _CONTAINER, "")
        if cmd == "start":
            kwargs["on_settled"]()
            raise subprocess.TimeoutExpired(argv, 30)
        if cmd == "container":
            return subprocess.CompletedProcess(argv, 0, f"{_CONTAINER} {owner}", "")
        if cmd == "rm" and stage == "remove":
            raise OwnedCleanupError(None, cleanup_retry=settle)
        return subprocess.CompletedProcess(argv, 0, "linux null", "")

    monkeypatch.setattr(sandbox, "docker_command", lambda root: "/fixture/docker")
    monkeypatch.setattr(sandbox, "run_caller_owned", run)
    with pytest.raises(RecoveryRefusal):
        sandbox.check_isolated(_IMAGE, b"pass", {}, source_root=tmp_path, head=_HEAD, base=_BASE, host="forge.test",
                               checker_path=Path("checks/checker.py"), state_root=tmp_path)
    assert flow == {
        "inspect": ["image", "settled"],
        "create": ["image", "create", "settled", "container", "rm"],
        "start": ["image", "create", "start", "settled", "container", "rm"],
        "remove": ["image", "create", "start", "container", "rm", "settled"],
    }[stage]


def test_unconfirmed_create_keeps_receipt_for_container_appearing_after_inspect(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    first = "linux:aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    second = "linux:bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    monkeypatch.setattr(custody, "kernel_boot_identity", lambda: first)
    monkeypatch.setattr(sandbox, "docker_command", lambda root: "/trusted/docker")
    calls: list[list[str]] = []
    owner = name = ""
    exists = False

    def run(argv: list[str], *, on_settled: Callable[[], None], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal owner, name
        command = argv[3:]
        calls.append(command)
        if command[0] == "image":
            return subprocess.CompletedProcess(argv, 0, "linux null", "")
        if command[0] == "create":
            owner = command[command.index("--label") + 1].split("=", 1)[1]
            name = command[command.index("--name") + 1]
            on_settled()
            raise subprocess.TimeoutExpired(argv, 15)
        if command[0] == "container":
            assert command[-1] == name
            if not exists:
                return subprocess.CompletedProcess(argv, 1, "", f"Error: No such object: {name}")
            return subprocess.CompletedProcess(argv, 0, f"{_CONTAINER} {owner}", "")
        assert command == ["rm", "--force", _CONTAINER]
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(sandbox, "run_caller_owned", run)
    with pytest.raises(custody.CheckerCleanupPending, match="name not-found; ownership receipt retained"):
        sandbox.check_isolated(_IMAGE, b"pass", {}, source_root=tmp_path, head=_HEAD, base=_BASE, host="forge.test",
                               checker_path=Path("checks/checker.py"), state_root=tmp_path)
    receipt_path = tmp_path / "attribution-checker-inflight/receipt.json"
    receipt = json.loads(receipt_path.read_bytes())
    assert receipt["phase"] == "creating" and receipt["owner"] == owner and receipt["container_name"] == name
    assert [call[0] for call in calls] == ["image", "create", "container"]

    with pytest.raises(custody.CheckerCleanupPending, match="not proven settled"):
        sandbox.reclaim_checker(tmp_path, tmp_path, owner)
    assert receipt_path.is_file() and len(calls) == 3
    monkeypatch.setattr(custody, "kernel_boot_identity", lambda: second)
    monkeypatch.setattr(sandbox, "kernel_boot_identity", lambda: second)
    with pytest.raises(custody.CheckerCleanupPending, match="name not-found; ownership receipt retained"):
        sandbox.reclaim_checker(tmp_path, tmp_path, owner)
    assert json.loads(receipt_path.read_bytes())["boot"] == first
    assert calls[-1][0] == "container" and calls[-1][-1] == name
    with pytest.raises(custody.CheckerCleanupPending, match="still owns its state receipt"):
        with custody.checker_lease(tmp_path):
            pytest.fail("new checker launched while engine create was uncertain")
    exists = True
    sandbox.reclaim_checker(tmp_path, tmp_path, owner)
    assert calls[-1] == ["rm", "--force", _CONTAINER] and not receipt_path.exists()


@pytest.mark.parametrize("case", ["path_missing", "proven_no_launch", "ambiguous_os_error"])
def test_only_proven_native_no_launch_releases_create_fence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: str,
) -> None:
    calls: list[str] = []
    docker = str(tmp_path / "absent-docker")

    def run(argv: list[str], *, on_settled: Callable[[], None], **kwargs: object) -> subprocess.CompletedProcess[str]:
        command = argv[3]
        calls.append(command)
        if command == "image":
            return subprocess.CompletedProcess(argv, 0, "linux null", "")
        if command == "create":
            error = FileNotFoundError(2, "fixture")
            if case == "proven_no_launch":
                raise SyncProcessLaunchError(error)
            on_settled()
            raise error
        assert command == "container"
        return subprocess.CompletedProcess(argv, 1, "", f"Error: No such object: {argv[-1]}")

    monkeypatch.setattr(sandbox, "docker_command", lambda root: docker)
    monkeypatch.setattr(sandbox, "run_caller_owned", run)
    if case == "path_missing":
        monkeypatch.setattr(sandbox, "_require_create_executable", _REQUIRE_CREATE_EXECUTABLE)
    with pytest.raises(RecoveryRefusal, match={
        "path_missing": "unavailable before checker creation",
        "proven_no_launch": "could not launch",
        "ambiguous_os_error": "ownership receipt retained",
    }[case]):
        sandbox.check_isolated(_IMAGE, b"pass", {}, source_root=tmp_path, head=_HEAD, base=_BASE, host="forge.test",
                               checker_path=Path("checks/checker.py"), state_root=tmp_path)
    assert calls == {
        "path_missing": ["image"],
        "proven_no_launch": ["image", "create"],
        "ambiguous_os_error": ["image", "create", "container"],
    }[case]
    assert (tmp_path / "attribution-checker-inflight").exists() is (case == "ambiguous_os_error")


@pytest.mark.parametrize("terminal", [True, False])
def test_only_proven_preallocation_rejection_releases_missing_container_receipt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, terminal: bool,
) -> None:
    calls: list[str] = []

    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        command = argv[3]
        calls.append(command)
        if command == "image":
            return subprocess.CompletedProcess(argv, 0, "linux null", "")
        if command == "create":
            error = f"Error response from daemon: No such image: {_IMAGE}" if terminal else "connection reset"
            return subprocess.CompletedProcess(argv, 1, "", error)
        assert command == "container"
        return subprocess.CompletedProcess(argv, 1, "", f"Error: No such object: {argv[-1]}")

    monkeypatch.setattr(sandbox, "docker_command", lambda root: "/trusted/docker")
    monkeypatch.setattr(sandbox, "run_caller_owned", run)
    message = "pinned image was missing" if terminal else "name not-found; ownership receipt retained"
    with pytest.raises(RecoveryRefusal, match=message):
        sandbox.check_isolated(_IMAGE, b"pass", {}, source_root=tmp_path, head=_HEAD, base=_BASE, host="forge.test",
                               checker_path=Path("checks/checker.py"), state_root=tmp_path)
    assert calls == ["image", "create", "container"]
    assert (tmp_path / "attribution-checker-inflight").exists() is not terminal


def test_unretryable_native_cleanup_blocks_removal_without_relaunch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    pending: list[tuple[OwnedCleanupError, Path, str]] = []
    calls: list[str] = []
    error = OwnedCleanupError(None)

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        cmd = argv[3]
        calls.append(cmd)
        if cmd == "create":
            return subprocess.CompletedProcess(argv, 0, _CONTAINER, "")
        if cmd == "start":
            raise error
        return subprocess.CompletedProcess(argv, 0, "linux null", "")

    monkeypatch.setattr(custody, "_PENDING", pending)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setenv("TEMP", str(tmp_path))
    monkeypatch.setenv("TMP", str(tmp_path))
    monkeypatch.setattr(sandbox, "docker_command", lambda root: "/fixture/docker")
    monkeypatch.setattr(sandbox, "run_caller_owned", run)
    with pytest.raises(custody.CheckerCleanupPending, match="cleanup remains unconfirmed"):
        sandbox.check_isolated(_IMAGE, b"pass", {}, source_root=tmp_path, head=_HEAD, base=_BASE, host="forge.test",
                               checker_path=Path("checks/checker.py"), state_root=tmp_path)
    assert len(pending) == 1 and pending[0][0] is error and pending[0][2] == _CONTAINER
    assert pending[0][1].is_dir() and calls == ["image", "create", "start"]
    # A new command has no native handles from this process, but still sees the durable fence.
    pending.clear()
    receipt = json.loads((tmp_path / "attribution-checker-inflight/receipt.json").read_bytes())
    assert receipt["container_id"] == _CONTAINER and receipt["phase"] == "starting"
    with pytest.raises(custody.CheckerCleanupPending, match="still owns its state receipt"):
        sandbox.check_isolated(_IMAGE, b"pass", {}, source_root=tmp_path, head=_HEAD, base=_BASE, host="forge.test",
                               checker_path=Path("checks/checker.py"), state_root=tmp_path)
    assert calls == ["image", "create", "start"]


@pytest.mark.parametrize("command", ["docker", "git"])
def test_executable_selection_excludes_checkout_and_relative_path_entries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: str,
) -> None:
    root = tmp_path / "source"
    trusted = tmp_path / "installed"
    root.mkdir()
    trusted.mkdir()
    filename = f"{command}.exe" if os.name == "nt" else command
    for location in (root, trusted):
        executable = location / filename
        executable.write_bytes(b"fixture")
        executable.chmod(0o700)
    monkeypatch.chdir(root)
    monkeypatch.setenv("PATH", os.pathsep.join((".", str(root), str(trusted))))
    assert Path(trusted_command(command, root)) == trusted / filename


def test_failed_initial_receipt_releases_unstarted_checker_lease(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise OSError("fixture disk error")

    with monkeypatch.context() as patch:
        patch.setattr(custody.CheckerLease, "record", fail)
        with pytest.raises(OSError, match="fixture disk error"), custody.checker_lease(tmp_path):
            pytest.fail("checker launched with no receipt")
    assert not (tmp_path / "attribution-checker-inflight").exists()
    with custody.checker_lease(tmp_path) as lease:
        assert lease.scratch.is_dir()


@pytest.mark.skipif(os.name == "nt", reason="POSIX receipt and namespace fsync boundaries")
@pytest.mark.parametrize("failure", [
    "unstarted-file", "unstarted-rename", "unstarted-directory", "reservation-rename",
    "reservation-directory", "creating-file", "creating-rename", "creating-directory", "starting-directory",
    None,
])
def test_durable_receipt_and_reservation_boundaries_precede_docker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: str | None,
) -> None:
    from agent_pull_requests import watch_private

    events: list[str] = []
    phase = ""
    owner = ""
    state = tmp_path / "new" / "state"
    inflight = state / "attribution-checker-inflight"
    receipt_path = inflight / "receipt.json"
    real_write, file_sync, replace, rename = watch_private.write_private, os.fsync, os.replace, Path.rename
    sync_directory = watch_private._sync_directory
    in_directory_sync = False

    def boundary(step: str) -> None:
        if step == failure:
            raise OSError(f"fixture storage loss at {step}")
        events.append(step)

    def write(path: Path, data: dict[str, Any], **kwargs: Any) -> None:
        nonlocal phase
        phase = data["phase"]
        try:
            real_write(path, data, **kwargs)
        finally:
            phase = ""

    def fsync(descriptor: int) -> None:
        if phase and not in_directory_sync:
            boundary(f"{phase}-file")
        file_sync(descriptor)

    def replace_receipt(src: Path, dst: Path) -> None:
        if phase:
            boundary(f"{phase}-rename")
        replace(src, dst)

    def rename_reservation(src: Path, dst: Path) -> Path:
        if dst == inflight:
            boundary("reservation-rename")
        return rename(src, dst)

    def sync(path: Path) -> None:
        nonlocal in_directory_sync
        if phase:
            boundary(f"{phase}-directory")
        elif path == state and inflight.exists():
            boundary("reservation-directory")
        in_directory_sync = True
        try:
            sync_directory(path)
        finally:
            in_directory_sync = False

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal owner
        verb = argv[3]
        events.append(verb)
        assert "reservation-directory" in events
        if verb == "image":
            return subprocess.CompletedProcess(argv, 0, "linux null", "")
        if verb == "create":
            owner = argv[argv.index("--label") + 1].split("=", 1)[1]
            assert events.index("creating-directory") < events.index("create")
            assert json.loads(receipt_path.read_bytes())["phase"] == "creating"
            return subprocess.CompletedProcess(argv, 0, _CONTAINER, "")
        if verb == "start":
            assert events.index("starting-directory") < events.index("start")
            assert json.loads(receipt_path.read_bytes())["container_id"] == _CONTAINER
        if verb == "container":
            return subprocess.CompletedProcess(argv, 0, f"{_CONTAINER} {owner}", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(custody, "write_private", write)
    monkeypatch.setattr(custody, "_sync_directory", sync)
    monkeypatch.setattr(watch_private, "_sync_directory", sync)
    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", replace_receipt)
    monkeypatch.setattr(Path, "rename", rename_reservation)
    monkeypatch.setattr(sandbox, "docker_command", lambda root: "/trusted/docker")
    monkeypatch.setattr(sandbox, "run_caller_owned", run)

    def check() -> str:
        return sandbox.check_isolated(
            _IMAGE, b"pass", {}, source_root=tmp_path, head=_HEAD, base=_BASE, host="forge.test",
            checker_path=Path("checks/checker.py"), state_root=state,
        )

    if failure is None:
        check()
        assert not inflight.exists()
    else:
        with pytest.raises((OSError, custody.CheckerCleanupPending)):
            check()
        assert "start" not in events
        assert ("create" in events) is (failure == "starting-directory")
        assert "container" not in events and "rm" not in events
        if failure.endswith("-directory") and failure != "unstarted-directory":
            assert receipt_path.is_file()


def test_windows_custody_directory_publication_uses_write_through_rename(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    source, destination = tmp_path / "reservation", tmp_path / "inflight"
    calls: list[tuple[Path, Path]] = []
    monkeypatch.setattr(custody, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(custody, "windows_move_no_replace", lambda src, dst: calls.append((src, dst)))
    monkeypatch.setattr(custody, "_sync_directory", lambda _: pytest.fail("POSIX directory fsync used on Windows"))
    custody._publish_directory(source, destination)
    assert calls == [(source, destination)]


def test_custody_creates_private_state_and_spool_before_publishing_receipt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_procutil._daemon_instance_owner import mkdir_private
    from agent_pull_requests.watch_private import write_private

    calls: list[Path] = []
    state = tmp_path / "new-state"

    def private(path: Path, *, exist_ok: bool = False) -> None:
        mkdir_private(path, exist_ok=exist_ok)
        calls.append(path)

    def record(path: Path, data: dict[str, Any], *, create_parent: bool) -> None:
        if data["phase"] == "unstarted":
            assert calls == [state, path.parent, path.parent / "scratch"]
        write_private(path, data, create_parent=create_parent)

    monkeypatch.setattr(custody, "mkdir_private", private)
    if os.name == "nt":
        from agent_procutil._daemon_instance_owner import mkdtemp_private

        def private_stage(path: Path, *, prefix: str) -> Path:
            stage = mkdtemp_private(path, prefix=prefix)
            calls.append(state)
            return stage

        monkeypatch.setattr(custody, "mkdtemp_private", private_stage)
    monkeypatch.setattr(custody, "write_private", record)
    with custody.checker_lease(state) as lease:
        assert lease.scratch.is_dir()


@pytest.mark.parametrize("case", [
    "previous_boot", "same_boot", "wrong_label", "preparing", "unstarted",
    "missing_docker", "unsettled_remove",
])
def test_reclaim_proves_boot_and_exact_container_ownership(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: str,
) -> None:
    first = "linux:aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    second = "linux:bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    monkeypatch.setattr(custody, "kernel_boot_identity", lambda: first)
    pending: list[str] = []

    with pytest.raises(custody.CheckerCleanupPending), custody.checker_lease(tmp_path) as lease:
        pending.append(lease.owner)
        if case == "preparing":
            lease.record(phase="preparing")
        elif case != "unstarted":
            lease.record(phase="starting", container=_CONTAINER)
        raise custody.CheckerCleanupPending

    owner = pending[0]
    monkeypatch.setattr(custody, "kernel_boot_identity", lambda: first if case in ("same_boot", "unstarted") else second)
    monkeypatch.setattr(sandbox, "kernel_boot_identity", lambda: second)
    calls: list[list[str]] = []

    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv[3:])
        if argv[3] == "rm" and case == "unsettled_remove":
            raise OwnedCleanupError(None)
        label = "a" * 32 if case == "wrong_label" else owner
        return subprocess.CompletedProcess(argv, 0, f"{_CONTAINER} {label}", "")

    monkeypatch.setattr(sandbox, "docker_command", lambda root: "/trusted/docker")
    monkeypatch.setattr(sandbox, "run_caller_owned", run)
    if case == "missing_docker":
        def missing(root: Path) -> str:
            raise RecoveryRefusal("Docker unavailable")

        with monkeypatch.context() as patch:
            patch.setattr(sandbox, "docker_command", missing)
            with pytest.raises(RecoveryRefusal, match="Docker unavailable"):
                sandbox.reclaim_checker(tmp_path, tmp_path, owner)
        receipt = json.loads((tmp_path / "attribution-checker-inflight/receipt.json").read_text(encoding="utf-8"))
        assert receipt["boot"] == first and receipt["container_id"] == _CONTAINER and calls == []
    if case == "unsettled_remove":
        monkeypatch.setattr(custody, "_PENDING", [])
        with pytest.raises(custody.CheckerCleanupPending, match="cleanup remains unconfirmed"):
            sandbox.reclaim_checker(tmp_path, tmp_path, owner)
        receipt = json.loads((tmp_path / "attribution-checker-inflight/receipt.json").read_text(encoding="utf-8"))
        assert receipt["boot"] == second and receipt["container_id"] == _CONTAINER
        return
    if case in ("same_boot", "wrong_label"):
        with pytest.raises(custody.CheckerCleanupPending):
            sandbox.reclaim_checker(tmp_path, tmp_path, owner)
        assert (tmp_path / "attribution-checker-inflight/receipt.json").is_file()
        assert all(call[0] != "rm" for call in calls)
    else:
        sandbox.reclaim_checker(tmp_path, tmp_path, owner)
        assert not (tmp_path / "attribution-checker-inflight").exists()
        if case in ("preparing", "unstarted"):
            assert calls == []
        else:
            assert calls[0][-1] == _CONTAINER and calls[1] == ["rm", "--force", _CONTAINER]


def test_unpublished_crash_reservation_does_not_block_new_checker(tmp_path: Path) -> None:
    abandoned = tmp_path / ("attribution-checker-reservation-" + "a" * 32)
    abandoned.mkdir()
    with custody.checker_lease(tmp_path) as lease:
        receipt = json.loads((lease.directory / "receipt.json").read_text(encoding="utf-8"))
        assert receipt["phase"] == "unstarted" and receipt["owner"] == lease.owner
    assert not (tmp_path / "attribution-checker-inflight").exists()
    assert abandoned.is_dir()  # The next checker does not delete ambiguous scratch.


def test_active_lease_refuses_reclamation_even_before_launch(tmp_path: Path) -> None:
    with custody.checker_lease(tmp_path) as lease:
        with pytest.raises(custody.CheckerCleanupPending, match="owns the custody lock"):
            sandbox.reclaim_checker(tmp_path, tmp_path, lease.owner)
        assert (lease.directory / "receipt.json").is_file()


def test_interruption_after_start_preserves_exact_container_receipt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    calls: list[str] = []

    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        command = argv[3]
        calls.append(command)
        assert command in ("image", "create", "start")
        result = {"image": "linux null", "create": _CONTAINER, "start": ""}[command]
        return subprocess.CompletedProcess(argv, 0, result, "")

    def interrupt(*args: object, **kwargs: object) -> None:
        raise SystemExit(130)

    monkeypatch.setattr(sandbox, "docker_command", lambda root: "/trusted/docker")
    monkeypatch.setattr(sandbox, "run_caller_owned", run)
    monkeypatch.setattr(sandbox, "_remove_owned", interrupt)
    with pytest.raises(SystemExit, match="130"):
        sandbox.check_isolated(_IMAGE, b"pass", {}, source_root=tmp_path, head=_HEAD, base=_BASE, host="forge.test",
                               checker_path=Path("checks/checker.py"), state_root=tmp_path)
    receipt_path = tmp_path / "attribution-checker-inflight/receipt.json"
    receipt = json.loads(receipt_path.read_bytes())
    assert receipt["phase"] == "starting" and receipt["container_id"] == _CONTAINER
    assert (receipt_path.parent / "scratch").is_dir()
    assert calls == ["image", "create", "start"]


def test_interruption_entering_docker_settle_does_not_launch_container_inspect(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    calls: list[str] = []

    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        command = argv[3]
        calls.append(command)
        if command == "start":
            raise OwnedCleanupError(None)
        assert command in ("image", "create")
        result = "linux null" if command == "image" else _CONTAINER
        return subprocess.CompletedProcess(argv, 0, result, "")

    def interrupt(*args: object, **kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(sandbox, "docker_command", lambda root: "/trusted/docker")
    monkeypatch.setattr(sandbox, "run_caller_owned", run)
    monkeypatch.setattr(sandbox, "settle_native", interrupt)
    with pytest.raises(custody.CheckerCleanupPending, match="native cleanup is unconfirmed"):
        sandbox.check_isolated(_IMAGE, b"pass", {}, source_root=tmp_path, head=_HEAD, base=_BASE, host="forge.test",
                               checker_path=Path("checks/checker.py"), state_root=tmp_path)
    receipt_path = tmp_path / "attribution-checker-inflight/receipt.json"
    receipt = json.loads(receipt_path.read_bytes())
    assert receipt["phase"] == "starting" and receipt["container_id"] == _CONTAINER
    assert calls == ["image", "create", "start"]


@pytest.mark.parametrize("phase", ["scratch", "retired"])
def test_interrupted_settled_retirement_is_recoverable_without_docker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, phase: str,
) -> None:
    remove_tree = shutil.rmtree

    def interrupt(path: Path | str, *args: Any, **kwargs: Any) -> None:
        directory = Path(path)
        if phase == "scratch" and directory.name == "scratch":
            (directory / "input").unlink()
            raise KeyboardInterrupt
        if phase == "retired" and directory.name.startswith("attribution-checker-retired-"):
            (directory / "receipt.json").unlink()
            raise KeyboardInterrupt
        remove_tree(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", interrupt)
        with pytest.raises(KeyboardInterrupt), custody.checker_lease(tmp_path) as lease:
            (lease.scratch / "input").write_text("test", encoding="utf-8")
            lease.record(phase="creating")
            lease.record(phase="settled")
    if phase == "scratch":
        receipt = json.loads((lease.directory / "receipt.json").read_bytes())
        assert receipt["phase"] == "settled" and receipt["owner"] == lease.owner
        monkeypatch.setattr(sandbox, "docker_command", lambda root: pytest.fail("settled cleanup launched Docker"))
        sandbox.reclaim_checker(tmp_path, tmp_path, lease.owner)
    assert not lease.directory.exists()
    with custody.checker_lease(tmp_path):
        pass
