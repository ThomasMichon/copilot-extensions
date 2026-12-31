"""Regression tests for disposable runtime exclusions (E34) and preparer error diagnostics (E33a)."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from _footprint_migration_fixtures import (
    FakeSteps,
    database,
    isolate_home,
    legacy_profile,
    nothing_running,
    rows,
    run,
    write,
)
from worktree_manager import (
    footprint_migration as migration,
    footprint_migration_copy as copying,
    footprint_migration_state as states,
    runtime_source_prepare as prepare,
)
from worktree_manager.runtime_source import ResolvedSource
from worktree_manager.runtime_source_config import RuntimeSource


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return isolate_home(tmp_path, monkeypatch)


def _apps(home: Path) -> Path:
    return home / ".copilot-extensions" / "apps"


def test_e34_disposable_legacy_runtime_dirs_pruned_both_ways_while_preserving_state(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E34: managed-runtimes/mr, .venv.legacy-*, app tool/snapshots, and index engine never copy."""
    legacy_profile(home)

    dispatch_legacy = home / ".agent-dispatch"
    index_legacy = home / ".agent-index"
    aw_legacy = home / ".agent-worktrees"
    demo_legacy = home / ".demo"

    # Disposable directories that must be pruned at depth 1 (O(1)).
    write(dispatch_legacy / "managed-runtimes" / "c" / "plug" / "blob.bin", "huge\n")
    write(dispatch_legacy / "managed-runtimes" / ".staging" / "partial.whl", "tmp\n")
    write(dispatch_legacy / "snapshots" / "0.1.0" / "payload.py", "snap\n")
    write(dispatch_legacy / ".venv.legacy-1785455969" / "Scripts" / "python.exe", "old\n")
    write(dispatch_legacy / "tool" / "uv.exe", "uv-bin\n")
    write(aw_legacy / ".venv.legacy-1785455970" / "bin" / "python", "old\n")
    write(aw_legacy / "venv.legacy-1785455971" / "bin" / "python", "old\n")
    write(aw_legacy / "current.legacy-1785455972" / "bin" / "python", "old\n")
    write(aw_legacy / "tool" / "uv", "uv-bin\n")
    write(aw_legacy / "snapshots" / "1.0.0" / "file.py", "snap\n")
    write(index_legacy / "engine" / ".venv" / "Scripts" / "python.exe", "torch-venv\n")
    write(index_legacy / "tool" / "uv.exe", "uv-bin\n")
    write(index_legacy / "snapshots" / "0.12.0" / "pkg.py", "snap\n")

    # Durable state that MUST still migrate.
    database(dispatch_legacy / "queue.sqlite3", "task-1")
    write(index_legacy / "data" / "corpus" / "index.lance", "durable-vectors\n")
    write(index_legacy / "config.yaml", "role: host\n")
    # Nested "tool" inside durable app state (e.g. session artifacts) must still migrate.
    write(home / ".agent-logger" / "sessions" / "tool" / "notes.txt", "nested-tool\n")
    # Same-named directories inside a project root are ordinary project state and must migrate.
    write(demo_legacy / "managed-runtimes" / "keep.txt", "proj-mr\n")
    write(demo_legacy / "snapshots" / "keep.txt", "proj-snap\n")
    write(demo_legacy / "tool" / "keep.txt", "proj-tool\n")
    write(demo_legacy / "engine" / "keep.txt", "proj-engine\n")

    # Confirm O(1) pruning: os.scandir is never called inside excluded directories.
    real_scandir = os.scandir
    scanned: list[str] = []

    def tracking_scandir(path: Any = ".") -> Any:
        scanned.append(os.path.normcase(os.fspath(path)))
        return real_scandir(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", tracking_scandir)
        plan = migration.plan(home, FakeSteps(home), enumerator=nothing_running)

    assert plan["ready"] is True, plan
    for excluded_dir in (
        dispatch_legacy / "managed-runtimes",
        dispatch_legacy / "snapshots",
        dispatch_legacy / ".venv.legacy-1785455969",
        dispatch_legacy / "tool",
        aw_legacy / ".venv.legacy-1785455970",
        aw_legacy / "venv.legacy-1785455971",
        aw_legacy / "current.legacy-1785455972",
        aw_legacy / "tool",
        aw_legacy / "snapshots",
        index_legacy / "engine",
        index_legacy / "tool",
        index_legacy / "snapshots",
    ):
        assert os.path.normcase(str(excluded_dir)) not in scanned, (excluded_dir, scanned)

    applied = run(migration.apply, home, FakeSteps(home))
    assert applied["outcome"] == "applied", applied

    dispatch_new = _apps(home) / "agent-dispatch"
    index_new = _apps(home) / "agent-index"
    aw_new = _apps(home) / "agent-worktrees"
    demo_new = home / ".copilot-extensions" / "repos" / "demo"

    assert not (dispatch_new / "managed-runtimes").exists()
    assert not (dispatch_new / "snapshots").exists()
    assert not (dispatch_new / ".venv.legacy-1785455969").exists()
    assert not (dispatch_new / "tool").exists()
    assert not (aw_new / ".venv.legacy-1785455970").exists()
    assert not (aw_new / "venv.legacy-1785455971").exists()
    assert not (aw_new / "current.legacy-1785455972").exists()
    assert not (aw_new / "tool").exists()
    assert not (aw_new / "snapshots").exists()
    assert not (index_new / "engine").exists()
    assert not (index_new / "tool").exists()
    assert not (index_new / "snapshots").exists()

    assert rows(dispatch_new / "queue.sqlite3") == ["task-1"]
    assert (index_new / "data" / "corpus" / "index.lance").read_text(encoding="utf-8") == (
        "durable-vectors\n"
    )
    assert (index_new / "config.yaml").read_text(encoding="utf-8") == "role: host\n"
    assert (_apps(home) / "agent-logger" / "sessions" / "tool" / "notes.txt").read_text(
        encoding="utf-8"
    ) == "nested-tool\n"
    assert (demo_new / "managed-runtimes" / "keep.txt").read_text(encoding="utf-8") == "proj-mr\n"
    assert (demo_new / "snapshots" / "keep.txt").read_text(encoding="utf-8") == "proj-snap\n"
    assert (demo_new / "tool" / "keep.txt").read_text(encoding="utf-8") == "proj-tool\n"
    assert (demo_new / "engine" / "keep.txt").read_text(encoding="utf-8") == "proj-engine\n"

    # New-side disposable runtimes (including Dispatch's "mr/") created during soak
    # are neither foreign state nor copied back on rollback.
    write(dispatch_new / "mr" / "c" / "plug" / "soak.bin", "new-runtime\n")
    write(dispatch_new / "managed-runtimes" / "soak.bin", "legacy-name\n")
    write(dispatch_new / "tool" / "uv.exe", "soak-uv\n")
    write(index_new / "engine" / "soak.bin", "soak-engine\n")
    write(aw_new / ".venv.legacy-1785459999" / "soak.bin", "soak-venv\n")
    database(dispatch_new / "queue.sqlite3", "task-2")
    write(index_new / "data" / "corpus" / "index.lance", "updated-vectors\n")
    write(demo_new / "tool" / "keep.txt", "proj-tool-soak\n")
    assert states.foreign_state(home, states.build_map(home)) == []

    # Pre-fix journal entries pointing into excluded runtime dirs are skipped on rollback.
    applied_journal_path = states.migration_dir(home, applied["migrationId"]) / "journal.json"
    record = json.loads(applied_journal_path.read_text(encoding="utf-8"))
    legacy_old = write(index_legacy / "engine" / "old.txt", "legacy-engine\n")
    new_old = write(index_new / "engine" / "old.txt", "soak-engine\n")
    record["entries"].append({
        "source": str(legacy_old), "target": str(new_old),
        "sourceRoot": str(index_legacy), "targetRoot": str(index_new),
        "kind": "file", "sha256Before": copying.sha256(legacy_old),
        "sha256After": copying.sha256(legacy_old),
    })
    applied_journal_path.write_text(json.dumps(record), encoding="utf-8")

    rolled = run(migration.rollback, home, FakeSteps(home))
    assert rolled["outcome"] == "rolled-back", rolled
    assert not (dispatch_legacy / "mr").exists()
    assert not (dispatch_legacy / "managed-runtimes" / "soak.bin").exists()
    assert not (aw_legacy / ".venv.legacy-1785459999").exists()
    assert legacy_old.read_text(encoding="utf-8") == "legacy-engine\n"
    assert rows(dispatch_legacy / "queue.sqlite3") == ["task-1", "task-2"]
    assert (index_legacy / "data" / "corpus" / "index.lance").read_text(encoding="utf-8") == (
        "updated-vectors\n"
    )
    assert (demo_legacy / "tool" / "keep.txt").read_text(encoding="utf-8") == "proj-tool-soak\n"


def test_e33a_prepare_footprint_surfaces_stderr_and_bounds_long_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E33a: prepare_footprint() surfaces bounded stderr (or stdout fallback) on failure."""
    tool_dir = tmp_path / "tools"
    tool = write(tool_dir / "local_install_source.py", "")
    write(tool_dir / "application_footprint.py", "")
    output = tmp_path / "out"
    resolved = ResolvedSource(
        selection=RuntimeSource(
            "dev", repo="https://example.invalid/repo.git", allow_dev=True,
        ),
        checkout=tmp_path / "checkout",
        commit="a" * 40,
        tree="c" * 40,
        branch_tip="d" * 40,
        main_head="b" * 40,
    )

    def _install_failing_engine(exc: subprocess.CalledProcessError) -> None:
        class _FailingEngine:
            @staticmethod
            def _native_retained_path(path: Path) -> str:
                return str(path)

            @staticmethod
            def run_owned(command: list[str], **_kwargs: Any) -> Any:
                raise exc

        monkeypatch.setattr(
            prepare, "_runtime_installer", lambda: SimpleNamespace(engine=_FailingEngine()),
        )
        monkeypatch.setattr(prepare, "_ensure_private_parent", lambda *_a, **_kw: None)

    # 1. Clear ProfileError stderr is surfaced and original CalledProcessError kept as __cause__.
    cause = subprocess.CalledProcessError(
        1, ["python", "application_footprint.py"],
        output="",
        stderr="Traceback:\nProfileError: no wheel for win_arm64\x07\n",
    )
    _install_failing_engine(cause)
    with pytest.raises(RuntimeError) as raised:
        prepare.prepare_footprint(tool, resolved, output, deadline=time.monotonic() + 60)
    message = str(raised.value)
    assert "Application footprint preparation failed (exit 1)" in message
    assert "ProfileError: no wheel for win_arm64" in message
    assert "\x07" not in message
    assert raised.value.__cause__ is cause

    # 2. Empty stderr falls back to stdout, and huge output is bounded to tail.
    huge_stdout = ("noise line\n" * 600) + "FINAL_DIAGNOSTIC_TOKEN"
    _install_failing_engine(
        subprocess.CalledProcessError(2, ["python", "application_footprint.py"], output=huge_stdout, stderr="   ")
    )
    with pytest.raises(RuntimeError) as raised_huge:
        prepare.prepare_footprint(tool, resolved, output, deadline=time.monotonic() + 60)
    huge_msg = str(raised_huge.value)
    assert "FINAL_DIAGNOSTIC_TOKEN" in huge_msg
    assert "... " in huge_msg
    assert len(huge_msg) < prepare._MAX_PREPARER_DETAIL + 120

    # 3. Credentials in stderr AND stdout fallback (including near truncation boundary) are redacted.
    secret_payload = (
        "Authorization: Bearer raw-bearer-secret\n"
        "ProfileError: https://user:supersecret@feed.example/simple "
        'token=topsecret {"token": "json part1 part2"} {\'password\': \' leading secret\'} '
        '{"secret": "escaped \\"inner\\" secretval"} '
        "gh=ghp_0123456789abcdef env=injected-env-secret"
    )
    env_with_secret = {"CUSTOM_FEED_TOKEN": "injected-env-secret"}
    for stream_kwargs in (
        {"output": "", "stderr": secret_payload},
        {"output": ("x" * 5000) + "\n" + secret_payload, "stderr": "   "},
    ):
        _install_failing_engine(
            subprocess.CalledProcessError(1, ["python", "application_footprint.py"], **stream_kwargs)
        )
        with pytest.raises(RuntimeError) as raised_secret:
            prepare.prepare_footprint(
                tool, resolved, output, deadline=time.monotonic() + 60,
                environment=env_with_secret,
            )
        redacted_msg = str(raised_secret.value)
        assert "ProfileError:" in redacted_msg
        assert "feed.example/simple" in redacted_msg
        for leaked in (
            "raw-bearer-secret",
            "supersecret",
            "topsecret",
            "part1",
            "part2",
            "leading",
            "inner",
            "secretval",
            "ghp_0123456789abcdef",
            "injected-env-secret",
        ):
            assert leaked not in redacted_msg, (leaked, redacted_msg)
        assert "[redacted]" in redacted_msg

    # 4. Long delimiter-free input stays linear-time (no quadratic URL-scheme backtracking).
    started = time.monotonic()
    redacted_long = prepare._redact_preparer_text(("a" * 40000) + " https://u:pw@host.example/p")
    elapsed = time.monotonic() - started
    assert elapsed < 0.5, elapsed
    assert "pw" not in redacted_long
    assert "https://[redacted]@host.example/p" in redacted_long


def test_e33a_prepare_local_footprint_surfaces_stderr_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E33a: prepare_local_footprint() surfaces redacted stderr/stdout when preparer fails."""
    tool_dir = tmp_path / "tools"
    tool = write(tool_dir / "local_install_source.py", "")
    write(tool_dir / "bootstrap_manager_release.py", "")
    output = tmp_path / "out"

    for stream_kwargs in (
        {
            "output": "",
            "stderr": (
                b"Authorization: Bearer local-bearer-secret\n"
                b'RuntimeError: missing local wheel from https://acct:localpass@feed.example/idx '
                b'token=localtok {"token": "local partA partB"} {\'password\': \' locallead\'}\n'
            ),
        },
        {
            "output": (
                "Authorization: Bearer local-bearer-secret\n"
                'RuntimeError: missing local wheel from https://acct:localpass@feed.example/idx '
                'token=localtok {"token": "local partA partB"} {\'password\': \' locallead\'}\n'
            ),
            "stderr": "",
        },
    ):
        cause = subprocess.CalledProcessError(
            1, ["python", "bootstrap_manager_release.py"], **stream_kwargs,
        )

        class _FailingEngine:
            @staticmethod
            def _native_retained_path(path: Path) -> str:
                return str(path)

            @staticmethod
            def run_owned(command: list[str], **_kwargs: Any) -> Any:
                raise cause

        monkeypatch.setattr(
            prepare, "_runtime_installer", lambda: SimpleNamespace(engine=_FailingEngine()),
        )
        monkeypatch.setattr(prepare, "_ensure_private_parent", lambda *_a, **_kw: None)

        with pytest.raises(RuntimeError) as raised:
            prepare.prepare_local_footprint(
                tool, tmp_path / "promoted", output,
                commit="a" * 40, deadline=time.monotonic() + 60,
            )
        message = str(raised.value)
        assert "Local application footprint preparation failed (exit 1)" in message
        assert "RuntimeError: missing local wheel" in message
        assert "feed.example/idx" in message
        for leaked in (
            "local-bearer-secret", "localpass", "localtok",
            "partA", "partB", "locallead",
        ):
            assert leaked not in message, (leaked, message)
        assert raised.value.__cause__ is cause
