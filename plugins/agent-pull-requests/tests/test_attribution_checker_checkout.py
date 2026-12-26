"""A recovery pack contains exact local history and enforces its output budget."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent_pull_requests import attribution_checker_checkout as checkout
from agent_pull_requests.attribution_checker_executable import trusted_command
from agent_pull_requests.attribution_recovery_proof import RecoveryRefusal


@pytest.mark.parametrize("scenario", ["complete", "over_budget", "shallow"])
def test_pack_contains_base_history_and_enforces_streaming_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str,
) -> None:
    root, restored = tmp_path / "source", tmp_path / "isolated"
    root.mkdir()
    restored.mkdir()
    git_path = trusted_command("git", root)
    home = tmp_path / "home"
    home.mkdir()
    for key in ("HOME", "USERPROFILE", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME",
                "XDG_STATE_HOME", "TMP", "TEMP", "TMPDIR"):
        monkeypatch.setenv(key, str(home))
    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(directory: Path, *args: str, data: bytes | None = None) -> bytes:
        return subprocess.check_output(
            [git_path, "-C", str(directory), "-c", "user.name=Fixture",
             "-c", "user.email=fixture@example.invalid", *args],
            input=data, stderr=subprocess.PIPE, timeout=15, env=os.environ.copy(),
        )

    git(root, "init", "--quiet")
    (root / "policy.txt").write_bytes(b"base")
    git(root, "add", "policy.txt")
    git(root, "commit", "-qm", "root")
    git(root, "commit", "-qm", "base", "--allow-empty")
    base = git(root, "rev-parse", "HEAD").decode().strip()
    checker = Path("checker.py")
    code = b"""\
import os
from pathlib import Path
workspace = Path(os.environ["GITHUB_WORKSPACE"])
assert workspace == Path(os.environ["GITEA_WORKSPACE"])
assert workspace.is_dir() and not (workspace / "policy.txt").exists()
assert Path("policy.txt").read_bytes() == b"head"
"""
    (root / checker).write_bytes(code)
    (root / "policy.txt").write_bytes(b"head")
    git(root, "add", "checker.py", "policy.txt")
    git(root, "commit", "-qm", "head")
    head = git(root, "rev-parse", "HEAD").decode().strip()
    output = tmp_path / "source.pack"
    if scenario == "shallow":
        shallow = tmp_path / "shallow"
        git(tmp_path, "clone", "--quiet", "--depth=2", root.as_uri(), str(shallow))
        assert git(shallow, "cat-file", "-t", base) == b"commit\n"
        assert git(shallow, "cat-file", "-t", head) == b"commit\n"
        with pytest.raises(RecoveryRefusal, match="non-shallow clone"):
            checkout.checker_checkout(shallow, head, base, checker, code, output)
        assert not output.exists()
        return
    if scenario == "over_budget":
        monkeypatch.setattr(checkout, "CHECKOUT_LIMIT", 16)
        with pytest.raises(RecoveryRefusal, match="within the checker budget"):
            checkout.checker_checkout(root, head, base, checker, code, output)
        assert output.stat().st_size <= 16
        return
    checkout.checker_checkout(root, head, base, checker, code, output)
    git(restored, "init", "--quiet")
    git(restored, "index-pack", "--stdin", data=output.read_bytes())
    git(restored, "checkout", "--quiet", "--detach", head)
    assert (restored / "policy.txt").read_bytes() == b"head"
    assert git(restored, "show", f"{base}:policy.txt") == b"base"
    if os.name != "nt":
        from agent_pull_requests.attribution_checker_sandbox import _BOOTSTRAP

        packet = {
            "head": head, "base": base, "checker": checker.as_posix(), "event": {},
            "repo": "example/app", "host": "forge.test", "digest": hashlib.sha256(code).hexdigest(),
        }
        subprocess.run(
            [sys.executable, "-I", "-c", _BOOTSTRAP], cwd=restored, check=True, timeout=35,
            input=json.dumps(packet).encode() + b"\n" + output.read_bytes(),
        )


def test_native_git_cleanup_refuses_without_dropping_scratch_custody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_procutil.owned_process import OwnedCleanupError

    from agent_pull_requests import attribution_checker_custody as custody

    pending: list[tuple[OwnedCleanupError, Path, str]] = []
    root = tmp_path / "source"
    root.mkdir()
    error = OwnedCleanupError(None)
    calls: list[object] = []

    def run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(args)
        raise error

    monkeypatch.setattr(custody, "_PENDING", pending)
    monkeypatch.setattr(checkout, "trusted_command", lambda *a: "/trusted/git")
    monkeypatch.setattr(checkout, "run_caller_owned", run)
    args = (root, "a" * 40, "b" * 40, Path("checker.py"), b"pass", tmp_path / "pack")
    with pytest.raises(custody.CheckerCleanupPending, match="cleanup remains unconfirmed"):
        checkout.checker_checkout(*args)
    with pytest.raises(custody.CheckerCleanupPending, match="previous checker process"):
        checkout.checker_checkout(*args)
    assert pending == [(error, tmp_path, "")] and len(calls) == 1


def test_old_git_is_refused_before_any_repository_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "git version 2.44.0\n", "")

    monkeypatch.setattr(checkout, "trusted_command", lambda *a: "/trusted/git")
    monkeypatch.setattr(checkout, "run_caller_owned", run)
    with pytest.raises(RecoveryRefusal, match="Git 2.45 or newer"):
        checkout.checker_checkout(tmp_path, "a" * 40, "b" * 40, Path("checker.py"), b"pass", tmp_path / "pack")
    assert calls == [["/trusted/git", "--version"]]


def test_interrupt_during_native_retry_retains_ownership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_procutil.owned_process import OwnedCleanupError

    from agent_pull_requests import attribution_checker_custody as custody

    def interrupt(deadline: float) -> None:
        raise KeyboardInterrupt

    error = OwnedCleanupError(None, cleanup_retry=interrupt)
    pending: list[tuple[OwnedCleanupError, Path, str]] = []
    monkeypatch.setattr(custody, "_PENDING", pending)
    with pytest.raises(custody.CheckerCleanupPending, match="cleanup remains unconfirmed"):
        custody.settle_native(error, tmp_path, "pr-checker-fixture")
    assert pending == [(error, tmp_path, "pr-checker-fixture")]


def test_interrupt_entering_git_settle_preserves_preparing_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_procutil.owned_process import OwnedCleanupError

    from agent_pull_requests import attribution_checker_custody as custody

    error = OwnedCleanupError(None)
    calls: list[list[str]] = []

    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]:
        calls.append(argv)
        if argv[-1] == "--version":
            return subprocess.CompletedProcess(argv, 0, "git version 2.45.0", "")
        if argv[-1] == "--is-shallow-repository":
            return subprocess.CompletedProcess(argv, 0, "false", "")
        if "cat-file" in argv:
            return subprocess.CompletedProcess(argv, 0, b"pass", b"")
        raise error

    def interrupt(retained: OwnedCleanupError, scratch: Path) -> None:
        assert retained is error and scratch == lease.scratch
        raise KeyboardInterrupt

    monkeypatch.setattr(checkout, "trusted_command", lambda *a: "/trusted/git")
    monkeypatch.setattr(checkout, "run_caller_owned", run)
    monkeypatch.setattr(checkout, "settle_native", interrupt)
    with pytest.raises(KeyboardInterrupt), custody.checker_lease(tmp_path) as lease:
        lease.record(phase="preparing")
        checkout.checker_checkout(tmp_path, "a" * 40, "b" * 40, Path("checker.py"), b"pass",
                                  lease.scratch / "pack", lease=lease)
    receipt_path = lease.directory / "receipt.json"
    assert json.loads(receipt_path.read_bytes())["phase"] == "preparing"
    with pytest.raises(custody.CheckerCleanupPending, match="not proven settled"):
        with custody.abandoned_checker(tmp_path, lease.owner):
            pytest.fail("same-boot cleanup admitted")
    assert len(calls) == 4 and lease.scratch.is_dir()
