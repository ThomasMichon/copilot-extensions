"""Bounded recovery of the CLI's unavailable Sigstore verifiers."""
from __future__ import annotations

import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TypedDict
from unittest.mock import Mock

import pytest

import publish_python_artifacts as publisher
import artifact_attestation as attestation
from artifact_source_build import PromotionArtifactError


INIT_ERROR = (
    "Error: failed to choose verifier based on provided bundle issuer: "
    "public good verifier is not available (initialization may have failed)"
)
NO_VERIFIERS_ERROR = (
    "error creating Sigstore verifier: no valid Sigstore verifiers could be initialized"
)
TRUST_COMMAND = ["attestation", "trusted-root", "--hostname", "github.com", "--verify-only"]
TRUST_ERROR = "Failed to verify the TUF repository: failed to create TUF client: tuf refresh failed: "
TRUST_URL = "https://tuf-repo-cdn.sigstore.dev/timestamp.json"
UNAVAILABLE = TRUST_ERROR + f"failed to download {TRUST_URL}, http status code: 503"
CONNECTION_RESET = TRUST_ERROR + f'Get "{TRUST_URL}": read tcp: connection reset by peer'


class Identity(TypedDict):
    repository: str
    signer_digest: str
    source_digest: str
    source_ref: str


IDENTITY: Identity = {
    "repository": "example/plugins",
    "signer_digest": "a" * 40,
    "source_digest": "b" * 40,
    "source_ref": "refs/heads/main",
}


@pytest.fixture
def subject(tmp_path: Path) -> Path:
    path = tmp_path / "python-artifacts.json"
    path.write_text("{}", encoding="utf-8")
    return path


def _result(stderr: str = "", returncode: int = 1) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["gh"], returncode, "", stderr)


@pytest.mark.parametrize("stderr", [
    INIT_ERROR, "Loaded 1 attestation\n\n" + INIT_ERROR + "\n",
    NO_VERIFIERS_ERROR, "Loaded 1 attestation\n\n" + NO_VERIFIERS_ERROR + "\n",
])
def test_init_failure_retries_identical_policy_with_remaining_deadline(
    subject: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    stderr: str,
) -> None:
    gh = Mock(side_effect=[_result(stderr), _result(returncode=0), _result(returncode=0)])
    monkeypatch.setattr(publisher, "_gh", gh)
    monkeypatch.setattr(time, "monotonic", Mock(side_effect=[10.0, 27.5, 27.5, 27.5, 27.5]))

    publisher.verify_attestation_subject(subject, **IDENTITY)

    assert gh.call_count == 3
    first, preflight, retry = gh.call_args_list
    assert first.args == retry.args
    assert first.kwargs == {"verification": True}
    assert preflight.args == (TRUST_COMMAND,)
    assert preflight.kwargs == {"verification": True, "timeout": 20.0}
    assert retry.kwargs == {"verification": True, "timeout": 102.5}
    argv = first.args[0]
    assert argv[:3] == ["attestation", "verify", str(subject)]
    for flag, expected in (
        ("--repo", IDENTITY["repository"]),
        ("--signer-workflow", "example/plugins/.github/workflows/validate-and-promote.yml"),
        ("--signer-digest", IDENTITY["signer_digest"]),
        ("--source-digest", IDENTITY["source_digest"]),
        ("--source-ref", IDENTITY["source_ref"]),
    ):
        assert argv[argv.index(flag) + 1] == expected
    assert "--deny-self-hosted-runners" in argv
    assert "resuming pinned verification" in capsys.readouterr().err


@pytest.mark.parametrize("transient", [
    _result(UNAVAILABLE), _result(CONNECTION_RESET), subprocess.TimeoutExpired(TRUST_COMMAND, 20),
])
def test_only_transient_trust_fetch_is_retried(
    subject: Path, monkeypatch: pytest.MonkeyPatch,
    transient: subprocess.CompletedProcess[str] | subprocess.TimeoutExpired,
) -> None:
    gh = Mock(side_effect=[_result(INIT_ERROR), transient, _result(returncode=0), _result(returncode=0)])
    delay = Mock()
    monkeypatch.setattr(publisher, "_gh", gh)
    monkeypatch.setattr(time, "sleep", delay)

    publisher.verify_attestation_subject(subject, **IDENTITY)

    first, fetch, retry_fetch, last = gh.call_args_list
    assert first.args == last.args
    assert fetch.args == retry_fetch.args == (TRUST_COMMAND,)
    delay.assert_called_once_with(1.0)


@pytest.mark.parametrize("error", [
    TRUST_ERROR + f"failed to download {TRUST_URL}, http status code: 403",
    TRUST_ERROR + f'Get "{TRUST_URL}": tls: certificate has expired',
    TRUST_ERROR + "metadata signature threshold not met",
    TRUST_ERROR + "failed to download https://untrusted.example/tuf, http status code: 503",
])
def test_unvalidated_or_nontransient_trust_material_blocks_witness_verification(
    subject: Path, monkeypatch: pytest.MonkeyPatch, error: str,
) -> None:
    gh = Mock(side_effect=[_result(NO_VERIFIERS_ERROR), _result(error)])
    monkeypatch.setattr(publisher, "_gh", gh)
    with pytest.raises(PromotionArtifactError, match="Failed to verify the TUF repository"):
        publisher.verify_attestation_subject(subject, **IDENTITY)
    assert gh.call_count == 2 and gh.call_args.args == (TRUST_COMMAND,)


@pytest.mark.parametrize("rejection", ["unknown command \"trusted-root\"", "unknown flag: --verify-only"])
def test_older_gh_reports_unsupported_recovery_without_a_verification_fallback(
    subject: Path, monkeypatch: pytest.MonkeyPatch, rejection: str,
) -> None:
    gh = Mock(side_effect=[_result(INIT_ERROR), _result(rejection)])
    monkeypatch.setattr(publisher, "_gh", gh)
    with pytest.raises(PromotionArtifactError, match=rejection):
        publisher.verify_attestation_subject(subject, **IDENTITY)
    assert gh.call_count == 2 and gh.call_args.args == (TRUST_COMMAND,)


@pytest.mark.parametrize("final_failure,reason", [
    (_result(UNAVAILABLE), "HTTP 503"),
    (_result(CONNECTION_RESET), "connection reset by peer"),
    (subprocess.TimeoutExpired(["fixture-internal-command"], 20), "trust fetch subprocess timed out"),
])
def test_repeated_transient_trust_failures_exhaust_only_the_fetch_budget(
    subject: Path, monkeypatch: pytest.MonkeyPatch,
    final_failure: subprocess.CompletedProcess[str] | subprocess.TimeoutExpired, reason: str,
) -> None:
    gh = Mock(side_effect=[_result(NO_VERIFIERS_ERROR), _result(UNAVAILABLE), _result(UNAVAILABLE), final_failure])
    delays: list[float] = []
    monkeypatch.setattr(publisher, "_gh", gh)
    monkeypatch.setattr(time, "sleep", delays.append)
    with pytest.raises(PromotionArtifactError, match=f"exhausted its transport retry budget; last failure: {reason}") as error:
        publisher.verify_attestation_subject(subject, **IDENTITY)
    assert "fixture-internal-command" not in str(error.value) and TRUST_URL not in str(error.value)
    assert [call.args for call in gh.call_args_list[1:]] == [(TRUST_COMMAND,)] * 3
    assert delays == [1.0, 2.0]


def test_backoff_cannot_start_a_fetch_past_original_verification_deadline(
    subject: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    gh = Mock(side_effect=[_result(INIT_ERROR), _result(UNAVAILABLE)])
    delay = Mock()
    monkeypatch.setattr(publisher, "_gh", gh)
    monkeypatch.setattr(time, "sleep", delay)
    monkeypatch.setattr(time, "monotonic", Mock(side_effect=[0.0, 50.0, 50.0, 59.0, 59.0]))
    with pytest.raises(PromotionArtifactError, match="last failure: HTTP 503"):
        attestation.verify_attestation_subject(subject, runner=gh, deadline=60.0, **IDENTITY)
    assert gh.call_args_list[0].kwargs["timeout"] == 60.0
    assert gh.call_count == 2 and gh.call_args.kwargs["timeout"] == 1.0
    delay.assert_not_called()


def test_contended_refresh_lock_respects_the_callers_shorter_budget(
    subject: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    gh = Mock(return_value=_result(INIT_ERROR))
    lock = Mock()
    lock.acquire.return_value = False
    monkeypatch.setattr(attestation, "_TRUST_REFRESH_LOCK", lock)
    monkeypatch.setattr(time, "monotonic", Mock(side_effect=[10.0, 10.25]))
    with pytest.raises(PromotionArtifactError, match="public good verifier is not available"):
        attestation.verify_attestation_subject(subject, runner=gh, deadline=10.5, **IDENTITY)
    lock.acquire.assert_called_once_with(timeout=0.25)
    lock.release.assert_not_called()
    assert gh.call_count == 1 and gh.call_args.kwargs["timeout"] == 0.5


def test_overlapping_subjects_share_one_validated_refresh_in_the_same_cache(
    subject: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = tmp_path / "bundle.zip"
    other.write_bytes(b"an independent subject")
    first_attempts = threading.Barrier(2)
    lock = threading.Lock()
    attempts: dict[str, int] = {}
    refreshes: list[list[str]] = []
    monkeypatch.delenv("CODESPACES", raising=False)

    def gh(argv: list[str], *, verification: bool, timeout: float = 120) -> subprocess.CompletedProcess[str]:
        assert verification and 0 < timeout <= 120
        if argv[:2] == ["attestation", "trusted-root"]:
            refreshes.append(argv)
            return _result(returncode=0)
        with lock:
            attempts[argv[2]] = first = attempts.get(argv[2], 0) + 1
        if first == 1:
            first_attempts.wait(5)
            return _result(INIT_ERROR)
        return _result(returncode=0)

    with ThreadPoolExecutor(max_workers=2) as workers:
        tasks = [
            workers.submit(attestation.verify_attestation_subject, path, runner=gh, **IDENTITY)
            for path in (subject, other)
        ]
        for task in tasks:
            task.result(timeout=10)
    assert refreshes == [TRUST_COMMAND]
    assert attempts == {str(subject): 2, str(other): 2}


@pytest.mark.parametrize("stderr,returncode", [
    ("bad signer", 1),
    ("signature verification failed", 1),
    ("source digest mismatch", 1),
    ("self-hosted runner rejected", 1),
    ("unsupported bundle issuer", 1),
    ("public good verifier is not available", 1),
    (INIT_ERROR + " with another failure", 1),
    (INIT_ERROR + "\nsignature verification failed", 1),
    (INIT_ERROR, 2),
    (NO_VERIFIERS_ERROR + " with another failure", 1),
    (NO_VERIFIERS_ERROR + "\nsignature verification failed", 1),
    (NO_VERIFIERS_ERROR, 2),
    ("", 1),
])
def test_other_failures_never_retry(
    subject: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    stderr: str, returncode: int,
) -> None:
    gh = Mock(return_value=_result(stderr, returncode))
    monkeypatch.setattr(publisher, "_gh", gh)
    with pytest.raises(PromotionArtifactError):
        publisher.verify_attestation_subject(subject, **IDENTITY)
    assert gh.call_count == 1
    assert "retrying" not in capsys.readouterr().err


@pytest.mark.parametrize("stderr", [
    INIT_ERROR, NO_VERIFIERS_ERROR, "signature verification failed",
])
def test_second_failure_is_fatal_without_third_attempt(
    subject: Path, monkeypatch: pytest.MonkeyPatch, stderr: str,
) -> None:
    gh = Mock(side_effect=[_result(INIT_ERROR), _result(returncode=0), _result(stderr)])
    monkeypatch.setattr(publisher, "_gh", gh)
    with pytest.raises(PromotionArtifactError, match="gh failed"):
        publisher.verify_attestation_subject(subject, **IDENTITY)
    assert gh.call_count == 3


@pytest.mark.parametrize("elapsed", [120.0, 121.0])
@pytest.mark.parametrize("initial_error", [INIT_ERROR, NO_VERIFIERS_ERROR])
def test_exhausted_original_deadline_never_starts_retry(
    subject: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    elapsed: float, initial_error: str,
) -> None:
    gh = Mock(return_value=_result(initial_error))
    monkeypatch.setattr(publisher, "_gh", gh)
    monkeypatch.setattr(time, "monotonic", Mock(side_effect=[0.0, elapsed]))
    with pytest.raises(PromotionArtifactError, match="gh failed"):
        publisher.verify_attestation_subject(subject, **IDENTITY)
    assert gh.call_count == 1
    assert "retrying" not in capsys.readouterr().err


def test_success_keeps_original_single_call(
    subject: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    gh = Mock(return_value=_result(returncode=0))
    monkeypatch.setattr(publisher, "_gh", gh)
    publisher.verify_attestation_subject(subject, **IDENTITY)
    assert gh.call_count == 1
    assert gh.call_args.kwargs == {"verification": True}
    assert not capsys.readouterr().err


@pytest.mark.parametrize("initializes_first", [False, True])
def test_subprocess_timeout_is_not_retried_or_converted_to_success(
    subject: Path, monkeypatch: pytest.MonkeyPatch, initializes_first: bool,
) -> None:
    timeout = subprocess.TimeoutExpired(["gh", "attestation", "verify"], 120)
    gh = Mock(side_effect=[_result(INIT_ERROR), _result(returncode=0), timeout] if initializes_first else [timeout])
    monkeypatch.setattr(publisher, "_gh", gh)
    with pytest.raises(subprocess.TimeoutExpired):
        publisher.verify_attestation_subject(subject, **IDENTITY)
    assert gh.call_count == (3 if initializes_first else 1)


def test_run_win_serialized_prevents_overlapping_calls_and_enforces_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock = threading.Lock()
    active = 0
    max_active = 0
    guard = threading.Lock()

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal active, max_active
        with guard:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.05)
        with guard:
            active -= 1
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with ThreadPoolExecutor(max_workers=3) as pool:
        futs = [
            pool.submit(
                attestation._run_win_serialized,
                lock, ["gh", "attestation", "verify"], binary=False, env={}, timeout=5.0, flags=0,
            )
            for _ in range(3)
        ]
        assert all(f.result(timeout=5.0).returncode == 0 for f in futs)
    assert max_active == 1

    with lock:
        with pytest.raises(subprocess.TimeoutExpired):
            attestation._run_win_serialized(
                lock, ["gh", "attestation", "verify"], binary=False, env={}, timeout=0.02, flags=0,
            )


def test_run_win_attestation_parallelizes_verify_with_isolated_seeded_xdg_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ambient_local = tmp_path / "local"
    sigstore = ambient_local / "GitHub CLI" / ".sigstore" / "root" / "tuf-repo.github.com"
    sigstore.mkdir(parents=True)
    (sigstore / "root.json").write_text('{"root": 1}', encoding="utf-8")
    (sigstore / "tuf_tmp12345").write_text("stale partial", encoding="utf-8")

    lock = threading.Lock()
    barrier = threading.Barrier(3, timeout=5.0)
    seen_caches: list[str] = []
    seen_roots: list[str] = []
    seen_tmp_files: list[bool] = []
    guard = threading.Lock()

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        env = kwargs["env"]
        assert isinstance(env, dict)
        xdg = env["XDG_CACHE_HOME"]
        root_file = Path(xdg) / "gh" / ".sigstore" / "root" / "tuf-repo.github.com" / "root.json"
        tmp_file = Path(xdg) / "gh" / ".sigstore" / "root" / "tuf-repo.github.com" / "tuf_tmp12345"
        with guard:
            seen_caches.append(xdg)
            seen_roots.append(root_file.read_text(encoding="utf-8"))
            seen_tmp_files.append(tmp_file.exists())
        barrier.wait()
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    env = {"LOCALAPPDATA": str(ambient_local)}
    argv = ["attestation", "verify", "subject.zip"]
    with ThreadPoolExecutor(max_workers=3) as pool:
        futs = [
            pool.submit(
                attestation._run_win_attestation,
                lock, ["gh", *argv], argv, binary=False, env=env, timeout=5.0, flags=0,
            )
            for _ in range(3)
        ]
        assert all(f.result(timeout=5.0).returncode == 0 for f in futs)
    assert len(set(seen_caches)) == 3
    assert seen_roots == ['{"root": 1}'] * 3
    assert seen_tmp_files == [False, False, False]
    assert all(not Path(c).exists() for c in seen_caches)

    # trusted-root refreshes stay serialized behind lock without overriding XDG_CACHE_HOME.
    with lock:
        with pytest.raises(subprocess.TimeoutExpired):
            attestation._run_win_attestation(
                lock, ["gh", *TRUST_COMMAND], TRUST_COMMAND, binary=False, env=env, timeout=0.02, flags=0,
            )

    # Slow cache seeding subtracts elapsed time from the subprocess timeout and refuses to launch past deadline.
    clock = [100.0]
    seen_timeouts: list[float] = []

    def _slow_seed(_e: dict[str, str], _d: Path) -> None:
        clock[0] += 3.5

    def _capture_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        t = kwargs["timeout"]
        assert isinstance(t, (int, float))
        seen_timeouts.append(float(t))
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    monkeypatch.setattr(attestation, "_seed_win_tuf_cache", _slow_seed)
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(subprocess, "run", _capture_run)
    attestation._run_win_attestation(lock, ["gh", *argv], argv, binary=False, env=env, timeout=10.0, flags=0)
    assert seen_timeouts == [6.5]

    seen_timeouts.clear()
    with pytest.raises(subprocess.TimeoutExpired):
        attestation._run_win_attestation(lock, ["gh", *argv], argv, binary=False, env=env, timeout=3.0, flags=0)
    assert seen_timeouts == []


def test_inventory_tree_closes_iterator_and_rejects_type_flips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys
    from collections.abc import Callable, Generator
    from typing import Any

    engine_dir = str(Path(__file__).resolve().parents[1] / "libs" / "installer-engine")
    if engine_dir not in sys.path:
        sys.path.insert(0, engine_dir)
    import installer_wheel_inputs as wheel_inputs
    import runtime_application_artifacts as artifacts

    slot = tmp_path / "slot"
    slot.mkdir()
    for i in range(20):
        (slot / f"f{i:02d}.bin").write_bytes(b"x" * 16)
    monkeypatch.setattr(artifacts, "_MAX_TREE_BYTES", 32)
    closed: list[bool] = []
    real_inspect = wheel_inputs._inspect_row_list

    def tracked(rows: list[Any], fn: Callable[[Any], Any]) -> Generator[tuple[Any, Any], None, None]:
        gen = real_inspect(rows, fn)
        try:
            yield from gen
        finally:
            gen.close()
            closed.append(True)

    monkeypatch.setattr(artifacts, "_inspect_row_list", tracked)
    retained_exc: ValueError | None = None
    try:
        artifacts._tree(slot, time.monotonic() + 30.0)
    except ValueError as exc:
        retained_exc = exc
    assert retained_exc is not None and "byte bound" in str(retained_exc)
    assert closed == [True]

    monkeypatch.setattr(artifacts, "_inspect_row_list", real_inspect)
    monkeypatch.setattr(artifacts, "_MAX_TREE_BYTES", 4 << 30)

    # File queued during scandir that becomes a directory before _state() must be rejected.
    slot_f2d = tmp_path / "f2d"
    slot_f2d.mkdir()
    target = slot_f2d / "entry"
    target.write_bytes(b"abc")
    real_state = artifacts._state

    def flip_file_to_dir(path: Path, deadline: float, *, _parent_verified: bool = False) -> dict[str, Any]:
        if path == target and target.is_file():
            target.unlink()
            target.mkdir()
        return real_state(path, deadline, _parent_verified=_parent_verified)

    monkeypatch.setattr(artifacts, "_state", flip_file_to_dir)
    with pytest.raises(RuntimeError, match="changed type"):
        artifacts._tree(slot_f2d, time.monotonic() + 30.0)

    # Directory seen during scandir that becomes a regular file before _state() must be rejected.
    slot_d2f = tmp_path / "d2f"
    slot_d2f.mkdir()
    target_dir = slot_d2f / "entry"
    target_dir.mkdir()

    def flip_dir_to_file(path: Path, deadline: float, *, _parent_verified: bool = False) -> dict[str, Any]:
        if path == target_dir and target_dir.is_dir():
            target_dir.rmdir()
            target_dir.write_bytes(b"now-a-file")
        return real_state(path, deadline, _parent_verified=_parent_verified)

    monkeypatch.setattr(artifacts, "_state", flip_dir_to_file)
    with pytest.raises(RuntimeError, match="changed type"):
        artifacts._tree(slot_d2f, time.monotonic() + 30.0)

