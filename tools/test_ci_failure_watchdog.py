"""Regression tests for the CI-failure watchdog's pure decision logic
(signature extraction, dedup lookup, rate-limiting) -- the `gh` issue-filing
I/O itself is intentionally left untested here, mirroring
`tools/test_module_health_watchdog.py`'s own convention.

Run:  python -m pytest tools/test_ci_failure_watchdog.py
"""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parent / "ci_failure_watchdog.py"

# Realistic Actions job log shape: EVERY line is timestamp-prefixed by the
# runner, including pytest's own FAILED summary line -- a fixture without
# that prefix would hide a real "^FAILED never matches a real log" bug
# (exactly the bug a review pass caught here).
SAMPLE_PYTEST_LOG = """
2026-09-26T05:08:32.1000000Z tests/test_first_install_bootstrap.py::test_a PASSED
2026-09-26T05:08:33.2000000Z tests/test_first_install_bootstrap.py::test_b FAILED
2026-09-26T05:08:34.3000000Z =========================== short test summary info ============================
2026-09-26T05:08:34.4000000Z FAILED tests/test_first_install_bootstrap.py::test_posix_lean_provision_installs_resolver_and_launchers_reenter_runtime - Failed: Timeout (>30.0s) from pytest-timeout.
2026-09-26T05:08:34.5000000Z 1 failed, 592 passed, 5 skipped in 64.97s (0:01:04)
"""

SAMPLE_NON_PYTEST_LOG = "\n".join(f"line {i}" for i in range(60)) + "\nERROR: module too large\nExit 1\n"



def _load_watchdog() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ci_failure_watchdog", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def watchdog() -> ModuleType:
    return _load_watchdog()


def test_extract_failed_test_ids_finds_the_node_id(watchdog: ModuleType) -> None:
    ids = watchdog.extract_failed_test_ids(SAMPLE_PYTEST_LOG)
    assert ids == [
        "tests/test_first_install_bootstrap.py::test_posix_lean_provision_installs_resolver_and_launchers_reenter_runtime"
    ]


def test_extract_failed_test_ids_matches_a_timestamp_prefixed_line(watchdog: ModuleType) -> None:
    # A real Actions log timestamps EVERY line, including pytest's own
    # FAILED summary line -- an un-stripped `^FAILED` anchor never matches
    # a real log at all. Regression for that exact bug.
    log = "2026-09-26T05:08:34.4000000Z FAILED tests/x.py::test_y - AssertionError\n"
    assert watchdog.extract_failed_test_ids(log) == ["tests/x.py::test_y"]


def test_extract_failed_test_ids_dedupes_and_preserves_order(watchdog: ModuleType) -> None:
    log = "FAILED a::x\nFAILED b::y\nFAILED a::x\n"
    assert watchdog.extract_failed_test_ids(log) == ["a::x", "b::y"]


def test_extract_failed_test_ids_preserves_spaces_in_parametrized_ids(watchdog: ModuleType) -> None:
    # A naive \S+-style match would truncate at the first space inside the
    # brackets; the real separator between node id and reason is " - ".
    log = "FAILED tests/test_x.py::test_case[a b] - AssertionError: boom\n"
    assert watchdog.extract_failed_test_ids(log) == ["tests/test_x.py::test_case[a b]"]


def test_extract_failed_test_ids_with_no_reason_suffix(watchdog: ModuleType) -> None:
    log = "FAILED tests/test_x.py::test_case[a b]\n"
    assert watchdog.extract_failed_test_ids(log) == ["tests/test_x.py::test_case[a b]"]


def test_extract_failed_test_ids_reason_containing_a_hyphen_separator(watchdog: ModuleType) -> None:
    # A naive rsplit(" - ", 1) would cut at the LAST " - ", mistaking part
    # of the reason itself for the node id when the reason contains " - ".
    log = "FAILED tests/test_x.py::test_case - AssertionError: left - right\n"
    assert watchdog.extract_failed_test_ids(log) == ["tests/test_x.py::test_case"]


def test_build_signatures_one_per_failing_test(watchdog: ModuleType) -> None:
    sigs = watchdog.build_signatures("full - agent-worktrees", SAMPLE_PYTEST_LOG)
    assert len(sigs) == 1
    assert sigs[0].test_id.endswith("reenter_runtime")
    assert sigs[0].title == f"CI failure: {sigs[0].test_id}"
    assert "FAILED" in sigs[0].excerpt


def test_build_signatures_falls_back_to_whole_job_when_no_test_id(watchdog: ModuleType) -> None:
    sigs = watchdog.build_signatures("guards (full-tree, non-PR-scoped)", SAMPLE_NON_PYTEST_LOG)
    assert len(sigs) == 1
    assert sigs[0].test_id is None
    assert sigs[0].title == "CI failure: guards (full-tree, non-PR-scoped)"
    assert "module too large" in sigs[0].excerpt


def test_whole_job_signature_ignores_upload_and_cleanup_noise(watchdog: ModuleType) -> None:
    def log(exit_code: int, console: str, artifact_id: int) -> str:
        lines = [
            "Traceback (most recent call last):",
            f"RuntimeError: Consumer exited {exit_code} before keyboard-driven quit dialog: {console}",
            "##[error]Process completed with exit code 1.",
            "##[group]Run actions/upload-artifact@v4",
            "##[endgroup]",
            *(f"Uploaded artifact {artifact_id}, file {i}" for i in range(42)),
            "Post job cleanup.",
            f"(node:{artifact_id}) Removing runner temporary files",
        ]
        return "\n".join(f"2026-01-01T00:00:01.111Z {line}" for line in lines)

    [first] = watchdog.build_signatures("terminal check", log(4294967295, "", 345))
    [repeat] = watchdog.build_signatures("terminal check", log(4294967295, "console snapshot\nERROR: redraw failed", 678))
    [other] = watchdog.build_signatures("terminal check", log(23, "", 345))

    assert first.key == repeat.key
    assert first.key != other.key
    assert "RuntimeError: Consumer exited 4294967295" in first.excerpt
    assert "console snapshot" in repeat.excerpt
    assert "Uploaded artifact" not in first.excerpt


def test_whole_job_signature_normalizes_runner_identifiers_without_changing_excerpt(watchdog: ModuleType) -> None:
    first = r"ERROR: pid=43 on fv-az123-456 cannot read C:\a\_temp\12345678-1234-1234-1234-123456789abc\config.toml"
    repeat = r"ERROR: pid=81 on fv-az789-123 cannot read C:\a\_temp\cba98765-4321-4321-4321-cba987654321\config.toml"
    [original] = watchdog.build_signatures("configuration", first)
    [recurrence] = watchdog.build_signatures("configuration", repeat)
    [different_file] = watchdog.build_signatures("configuration", repeat.replace("config.toml", "other.toml"))

    assert original.key == recurrence.key
    assert original.key != different_file.key
    assert recurrence.excerpt == repeat


def test_whole_job_signature_can_report_an_artifact_upload_failure(watchdog: ModuleType) -> None:
    log = "\n".join([
        "##[group]Run actions/upload-artifact@v4",
        "##[endgroup]",
        "##[error]Artifact storage quota reached",
        "Post job cleanup.",
    ])

    [sig] = watchdog.build_signatures("artifact check", log)

    assert "Artifact storage quota reached" in sig.excerpt
    assert "Post job cleanup." not in sig.excerpt


def test_whole_job_signature_can_report_a_post_action_failure(watchdog: ModuleType) -> None:
    prefix = "Checks passed\nPost job cleanup.\n"
    [first] = watchdog.build_signatures("cleanup check", prefix + "##[error]Failed to remove temporary files")
    [other] = watchdog.build_signatures("cleanup check", prefix + "##[error]Failed to remove a credential helper")

    assert first.key != other.key
    assert "Failed to remove temporary files" in first.excerpt


def test_whole_job_signature_distinguishes_multiline_diagnostics(watchdog: ModuleType) -> None:
    prefix = "RuntimeError: external command failed\n"
    suffix = "\n##[error]Process completed with exit code 1."
    [first] = watchdog.build_signatures("external command", prefix + "Configuration missing" + suffix)
    [other] = watchdog.build_signatures("external command", prefix + "ERROR: Server unavailable" + suffix)

    assert first.key != other.key


def test_whole_job_signature_prefers_stderr_beyond_the_excerpt_window(watchdog: ModuleType) -> None:
    prefix = "\n".join([
        "RuntimeError: external command failed",
        "[command stdout]",
        *(f"Common stdout line {i}" for i in range(8)),
        "[command stderr]",
    ])
    suffix = "\n##[error]Process completed with exit code 1."
    [first] = watchdog.build_signatures("external command", prefix + "\nPort already in use" + suffix)
    [other] = watchdog.build_signatures("external command", prefix + "\nConfiguration missing" + suffix)

    assert first.key != other.key
    assert "Port already in use" in first.excerpt
    assert "Configuration missing" in other.excerpt


@pytest.mark.parametrize("stderr", ["", " \t "])
def test_whole_job_signature_keeps_stdout_when_stderr_is_empty(
    watchdog: ModuleType, stderr: str,
) -> None:
    prefix = "RuntimeError: external command exited 1; stdout_bytes=13 stderr_bytes=0\n[command stdout]\n"
    suffix = f"\n[command stderr]\n{stderr}\n##[error]Process completed with exit code 1."
    [first] = watchdog.build_signatures("external command", prefix + "Port occupied" + suffix)
    [other] = watchdog.build_signatures("external command", prefix + "Missing input" + suffix)

    assert first.key != other.key
    assert "Port occupied" in first.excerpt
    assert "Missing input" in other.excerpt


def test_whole_job_signature_preserves_grouped_guard_errors(watchdog: ModuleType) -> None:
    prefix = "##[group]tools/check-example.py\n"
    summary = "\n##[endgroup]\n##[error]tools/check-example.py exited with status 1"
    first_log = prefix + "ERROR: invalid rule A" + summary
    [first] = watchdog.build_signatures("guards", first_log)
    [other] = watchdog.build_signatures("guards", prefix + "ERROR: invalid rule B" + summary)
    [later] = watchdog.build_signatures("guards", first_log + "\n##[error]Independent guard failed")

    assert first.key != other.key
    assert "invalid rule A" in first.excerpt
    assert first.key != later.key
    assert "Independent guard failed" in later.excerpt


@pytest.mark.parametrize("separator", [
    "The above exception was the direct cause of the following exception:",
    "During handling of the above exception, another exception occurred:",
])
def test_whole_job_signature_uses_terminal_exception_in_a_chain(
    watchdog: ModuleType, separator: str,
) -> None:
    prefix = "\n".join([
        "Traceback (most recent call last):",
        "ValueError: shared cause",
        "",
        separator,
        "",
        "Traceback (most recent call last):",
        "  File \"tool.py\", line 9, in run",
    ])
    [first] = watchdog.build_signatures("external command", prefix + "\nRuntimeError: terminal failure A")
    [other] = watchdog.build_signatures("external command", prefix + "\nRuntimeError: terminal failure B")

    assert first.key != other.key
    assert "RuntimeError: terminal failure A" in first.excerpt


def test_extract_failed_test_ids_ignores_run_plugin_tests_wrapper_summary(watchdog: ModuleType) -> None:
    # tools/run-plugin-tests.py's own wrapper emits "FAILED plugins: <name>"
    # on a failed job -- it starts with "FAILED" like a real pytest summary
    # line but has no "::" node-id shape, and must never produce a
    # misleading extra signature/issue.
    log = "FAILED plugins: agent-worktrees\n"
    assert watchdog.extract_failed_test_ids(log) == []


def test_build_signatures_falls_back_to_whole_job_for_the_wrapper_summary_alone(watchdog: ModuleType) -> None:
    log = "some earlier output\nFAILED plugins: agent-worktrees\n"
    sigs = watchdog.build_signatures("full - agent-worktrees", log)
    assert len(sigs) == 1
    assert sigs[0].test_id is None


def test_signature_key_fallback_is_stable_across_different_timestamps(watchdog: ModuleType) -> None:
    # The real Actions log timestamps every line -- the same underlying
    # failure must still dedupe across two runs whose timestamps differ.
    excerpt_a = "2026-09-26T05:08:32.0000000Z ERROR: module too large\n2026-09-26T05:08:32.1000000Z Exit 1\n"
    excerpt_b = "2026-09-27T11:22:33.4444444Z ERROR: module too large\n2026-09-27T11:22:33.5555555Z Exit 1\n"

    sigs_a = watchdog.build_signatures("guards (full-tree, non-PR-scoped)", excerpt_a)
    sigs_b = watchdog.build_signatures("guards (full-tree, non-PR-scoped)", excerpt_b)

    assert sigs_a[0].key == sigs_b[0].key


def test_signature_key_is_stable_for_the_same_test_id(watchdog: ModuleType) -> None:
    a = watchdog.signature_key("job", "path::test")
    b = watchdog.signature_key("job", "path::test")
    assert a == b


def test_signature_key_differs_for_different_test_ids(watchdog: ModuleType) -> None:
    a = watchdog.signature_key("job", "path::test_a")
    b = watchdog.signature_key("job", "path::test_b")
    assert a != b


def test_signature_key_whole_job_incorporates_job_name(watchdog: ModuleType) -> None:
    a = watchdog.signature_key("job-a", None, "same tail")
    b = watchdog.signature_key("job-b", None, "same tail")
    assert a != b


def test_signature_key_cross_job_same_test_id_produces_different_keys(watchdog: ModuleType) -> None:
    # This repo vendors shared libs into multiple plugins, so `full` can run
    # the identical test node id as separate jobs (e.g. `full - agent-bridge`
    # vs `full - agent-mcp`) -- those must never collapse into one dedup
    # key/issue, since they're failures in different plugins' own copies.
    a = watchdog.signature_key("full - agent-bridge", "tests/test_shared.py::test_x")
    b = watchdog.signature_key("full - agent-mcp", "tests/test_shared.py::test_x")
    assert a != b


def test_is_rate_limited_true_within_the_window(watchdog: ModuleType) -> None:
    now = datetime.now(timezone.utc)
    issue = {"updatedAt": (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")}
    assert watchdog.is_rate_limited(issue, now, hours=6) is True


def test_is_rate_limited_false_outside_the_window(watchdog: ModuleType) -> None:
    now = datetime.now(timezone.utc)
    issue = {"updatedAt": (now - timedelta(hours=7)).isoformat().replace("+00:00", "Z")}
    assert watchdog.is_rate_limited(issue, now, hours=6) is False


def test_existing_issue_raises_lookup_failed_on_a_nonzero_exit(watchdog: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    class _FailedRun:
        returncode = 1
        stdout = ""
        stderr = "label 'ci-failure-signature' not found"

    monkeypatch.setattr(watchdog.subprocess, "run", lambda *a, **k: _FailedRun())

    with pytest.raises(watchdog.LookupFailed):
        watchdog._existing_issue("owner/repo", "abc123")


def test_existing_issue_returns_none_on_a_clean_no_match(watchdog: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    class _EmptyRun:
        returncode = 0
        stdout = "[]"
        stderr = ""

    monkeypatch.setattr(watchdog.subprocess, "run", lambda *a, **k: _EmptyRun())

    assert watchdog._existing_issue("owner/repo", "abc123") is None


def test_existing_issue_returns_the_match(watchdog: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    class _MatchRun:
        returncode = 0
        stdout = json.dumps([{"number": 42, "updatedAt": "2026-01-01T00:00:00Z"}])
        stderr = ""

    monkeypatch.setattr(watchdog.subprocess, "run", lambda *a, **k: _MatchRun())

    issue = watchdog._existing_issue("owner/repo", "abc123")
    assert issue["number"] == 42


def test_fetch_job_log_passes_allow_escape_sequences(watchdog: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    # Regression: `gh api` (since ~2.94) refuses to print a raw non-JSON
    # body containing ANSI escape sequences unless this flag is passed -- a
    # terminal-safety guard, not an API restriction. Real job logs are
    # almost always colored pytest output, so omitting this flag silently
    # broke every real failure report in production (confirmed live against
    # run 36230190121: both `_fetch_job_log` calls raised `LookupFailed`,
    # and NO issue was filed for a real double-test-failure run). This
    # script only regex-matches the captured text -- it is never rendered
    # to a terminal -- so allowing escape sequences through is safe.
    captured_args = []

    class _Run:
        returncode = 0
        stdout = "some log text"
        stderr = ""

    def _fake_run(args: list[str]) -> _Run:
        captured_args.append(args)
        return _Run()

    monkeypatch.setattr(watchdog, "_run_gh", _fake_run)

    result = watchdog._fetch_job_log("owner/repo", 123)

    assert result == "some log text"
    assert "--allow-escape-sequences" in captured_args[0]
    assert len(captured_args) == 1  # no fallback retry needed on success


def test_fetch_job_log_falls_back_for_a_gh_version_without_the_flag(watchdog: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    # This repo's own clean-room helper still provisions gh 2.62.0 by
    # default (tools/clean-room/lib/clean-room-lib.sh), predating
    # --allow-escape-sequences entirely -- a real review finding. Such a
    # `gh` rejects the flag with "unknown flag", but has no escape-sequence
    # guard to begin with, so a plain retry without it must succeed.
    calls = []

    class _UnknownFlagRun:
        returncode = 1
        stdout = ""
        stderr = "unknown flag: --allow-escape-sequences"

    class _PlainRun:
        returncode = 0
        stdout = "some log text"
        stderr = ""

    def _fake_run(args: list[str]) -> _UnknownFlagRun | _PlainRun:
        calls.append(args)
        return _UnknownFlagRun() if "--allow-escape-sequences" in args else _PlainRun()

    monkeypatch.setattr(watchdog, "_run_gh", _fake_run)

    result = watchdog._fetch_job_log("owner/repo", 123)

    assert result == "some log text"
    assert len(calls) == 2
    assert "--allow-escape-sequences" not in calls[1]


def test_fetch_job_log_strips_ansi_escape_sequences(watchdog: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    # A colored `FAILED ...` line must still match `_FAILED_TEST_RE` --
    # a real review finding: allowing escape sequences through without
    # stripping them would silently break per-test parsing/excerpting for
    # exactly the colored output this fix exists to handle.
    class _Run:
        returncode = 0
        stdout = "\x1b[31mFAILED tests/x.py::test_y\x1b[0m - AssertionError"
        stderr = ""

    monkeypatch.setattr(watchdog, "_run_gh", lambda *_a, **_k: _Run())

    result = watchdog._fetch_job_log("owner/repo", 123)

    assert result == "FAILED tests/x.py::test_y - AssertionError"
    assert watchdog.extract_failed_test_ids(result) == ["tests/x.py::test_y"]


def test_fetch_job_log_still_raises_lookup_failed_on_a_nonzero_exit(watchdog: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    class _FailedRun:
        returncode = 1
        stdout = ""
        stderr = "some genuine, non-flag-related gh failure"

    monkeypatch.setattr(watchdog, "_run_gh", lambda *_a, **_k: _FailedRun())

    with pytest.raises(watchdog.LookupFailed):
        watchdog._fetch_job_log("owner/repo", 123)


def test_process_signature_dry_run_never_shells_out(watchdog: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    called = False

    def _fail(*_a: object, **_k: object) -> None:
        nonlocal called
        called = True
        raise AssertionError("should not shell out in dry-run mode")

    monkeypatch.setattr(watchdog.subprocess, "run", _fail)
    sig = watchdog.FailureSignature(job_name="j", test_id="t", key="k", excerpt="e")

    rc = watchdog.process_signature("owner/repo", sig, "1", "sha", 6, file_issue=False)

    assert rc == 0
    assert called is False


def test_process_signature_aborts_without_filing_when_lookup_fails(
    watchdog: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    def _raise_lookup_failed(*_a: object, **_k: object) -> None:
        raise watchdog.LookupFailed("simulated transient failure")

    called_file_issue = False

    def _fake_file_issue(*_a: object, **_k: object) -> bool:
        nonlocal called_file_issue
        called_file_issue = True
        return True

    monkeypatch.setattr(watchdog, "_existing_issue", _raise_lookup_failed)
    monkeypatch.setattr(watchdog, "_file_issue", _fake_file_issue)
    sig = watchdog.FailureSignature(job_name="j", test_id="t", key="k", excerpt="e")

    rc = watchdog.process_signature("owner/repo", sig, "1", "sha", 6, file_issue=True)

    # Nonzero, not zero: nothing was actually filed/commented in
    # --file-issue mode, so reporting success would mask a broken dedup
    # lookup behind a green step.
    assert rc == 1
    assert called_file_issue is False
    assert "aborting without filing" in capsys.readouterr().err


def test_process_signature_files_when_no_existing_issue(watchdog: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(watchdog, "_existing_issue", lambda *_a, **_k: None)
    filed_with: dict[str, str] = {}

    def _fake_file_issue(repo: str, sig: object, run_id: str, sha: str) -> bool:
        filed_with["repo"] = repo
        return True

    monkeypatch.setattr(watchdog, "_file_issue", _fake_file_issue)
    sig = watchdog.FailureSignature(job_name="j", test_id="t", key="k", excerpt="e")

    rc = watchdog.process_signature("owner/repo", sig, "1", "sha", 6, file_issue=True)

    assert rc == 0
    assert filed_with["repo"] == "owner/repo"


def test_file_issue_records_the_filed_issue_number(watchdog: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    # Phase 2's fix-attempt dispatch (validate-and-promote.yml's
    # `report-failure` job) needs the real issue number to `gh workflow
    # run ... -f item_number=<N>` -- parsed from `gh issue create`'s own
    # printed URL, not re-derived some other way.
    class _CreateRun:
        returncode = 0
        stdout = "https://github.com/owner/repo/issues/456\n"
        stderr = ""

    monkeypatch.setattr(watchdog, "_run_gh", lambda *_a, **_k: _CreateRun())
    sig = watchdog.FailureSignature(job_name="j", test_id="t", key="k", excerpt="e")

    assert watchdog._file_issue("owner/repo", sig, "1", "sha") is True
    assert watchdog.FILED_ISSUE_NUMBERS == ["456"]


def test_comment_occurrence_never_records_a_filed_issue_number(watchdog: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    # A dedup comment on an already-tracked issue must NEVER be treated as
    # a fresh filing -- re-dispatching the fix-attempt agent against an
    # issue it may already be mid-attempt on would be a real race.
    class _CommentRun:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.setattr(watchdog, "_run_gh", lambda *_a, **_k: _CommentRun())
    sig = watchdog.FailureSignature(job_name="j", test_id="t", key="k", excerpt="e")

    assert watchdog._comment_occurrence("owner/repo", 7, sig, "1", "sha") is True
    assert watchdog.FILED_ISSUE_NUMBERS == []


def test_main_writes_filed_issue_numbers_to_github_output(
    watchdog: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    jobs_response = {
        "jobs": [
            {"id": 2, "name": "full - agent-worktrees", "conclusion": "failure"},
        ]
    }

    class _JobsRun:
        returncode = 0
        stdout = json.dumps(jobs_response)
        stderr = ""

    class _CreateRun:
        returncode = 0
        stdout = "https://github.com/owner/repo/issues/789\n"
        stderr = ""

    def _fake_gh(args: list[str]) -> _JobsRun | _CreateRun:
        if args[:2] == ["api", "repos/owner/repo/actions/runs/1/jobs?per_page=100"]:
            return _JobsRun()
        if args[:2] == ["issue", "create"]:
            return _CreateRun()
        raise AssertionError(f"unexpected gh call: {args}")

    monkeypatch.setattr(watchdog, "_run_gh", _fake_gh)
    monkeypatch.setattr(watchdog, "_fetch_job_log", lambda repo, job_id: SAMPLE_PYTEST_LOG)
    monkeypatch.setattr(watchdog, "_existing_issue", lambda *_a, **_k: None)

    output_file = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output_file))

    rc = watchdog.main(["--repo", "owner/repo", "--run-id", "1", "--sha", "deadbeef", "--file-issue"])

    assert rc == 0
    assert output_file.read_text(encoding="utf-8") == "filed_issue_numbers=789\n"


def test_main_writes_nothing_to_github_output_when_no_issue_was_filed(
    watchdog: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    jobs_response = {
        "jobs": [
            {"id": 1, "name": "gate (confirm this is a dev commit)", "conclusion": "success"},
        ]
    }

    class _JobsRun:
        returncode = 0
        stdout = json.dumps(jobs_response)
        stderr = ""

    monkeypatch.setattr(watchdog, "_run_gh", lambda args: _JobsRun())

    output_file = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output_file))

    rc = watchdog.main(["--repo", "owner/repo", "--run-id", "1", "--sha", "deadbeef", "--file-issue"])

    assert rc == 0
    assert not output_file.exists()


def test_process_signature_skips_comment_when_rate_limited(watchdog: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.now(timezone.utc)
    existing = {
        "number": 7,
        "updatedAt": (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
    }
    monkeypatch.setattr(watchdog, "_existing_issue", lambda *_a, **_k: existing)

    called = False

    def _fake_comment(*_a: object, **_k: object) -> bool:
        nonlocal called
        called = True
        return True

    monkeypatch.setattr(watchdog, "_comment_occurrence", _fake_comment)
    sig = watchdog.FailureSignature(job_name="j", test_id="t", key="k", excerpt="e")

    rc = watchdog.process_signature("owner/repo", sig, "1", "sha", 6, file_issue=True)

    assert rc == 0
    assert called is False


def test_process_signature_comments_when_outside_rate_limit(watchdog: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.now(timezone.utc)
    existing = {
        "number": 7,
        "updatedAt": (now - timedelta(hours=30)).isoformat().replace("+00:00", "Z"),
    }
    monkeypatch.setattr(watchdog, "_existing_issue", lambda *_a, **_k: existing)

    commented_on = {}

    def _fake_comment(repo: str, issue_number: int, sig: object, run_id: str, sha: str) -> bool:
        commented_on["number"] = issue_number
        return True

    monkeypatch.setattr(watchdog, "_comment_occurrence", _fake_comment)
    sig = watchdog.FailureSignature(job_name="j", test_id="t", key="k", excerpt="e")

    rc = watchdog.process_signature("owner/repo", sig, "1", "sha", 6, file_issue=True)

    assert rc == 0
    assert commented_on["number"] == 7


def test_main_skips_control_jobs_and_reports_dry_run(
    watchdog: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    jobs_response = {
        "jobs": [
            {"id": 1, "name": "gate (confirm this is a dev commit)", "conclusion": "success"},
            {"id": 2, "name": "full - agent-worktrees", "conclusion": "failure"},
            {"id": 3, "name": "Promote dev -> main", "conclusion": "skipped"},
        ]
    }

    class _JobsRun:
        returncode = 0
        stdout = json.dumps(jobs_response)
        stderr = ""

    def _fake_gh(args: list[str]) -> _JobsRun:
        if args[:2] == ["api", "repos/owner/repo/actions/runs/1/jobs?per_page=100"]:
            return _JobsRun()
        raise AssertionError(f"unexpected gh call: {args}")

    monkeypatch.setattr(watchdog, "_run_gh", _fake_gh)
    monkeypatch.setattr(watchdog, "_fetch_job_log", lambda repo, job_id: SAMPLE_PYTEST_LOG)

    rc = watchdog.main(["--repo", "owner/repo", "--run-id", "1", "--sha", "deadbeef"])

    assert rc == 0
    out = capsys.readouterr().out
    assert "dry run" in out
    assert "reenter_runtime" in out


def test_main_returns_zero_when_nothing_failed(
    watchdog: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    jobs_response = {
        "jobs": [
            {"id": 1, "name": "gate (confirm this is a dev commit)", "conclusion": "success"},
            {"id": 2, "name": "full - agent-worktrees", "conclusion": "success"},
        ]
    }

    class _JobsRun:
        returncode = 0
        stdout = json.dumps(jobs_response)
        stderr = ""

    monkeypatch.setattr(watchdog, "_run_gh", lambda args: _JobsRun())

    rc = watchdog.main(["--repo", "owner/repo", "--run-id", "1", "--sha", "deadbeef"])

    assert rc == 0
    assert "nothing to report" in capsys.readouterr().out


def test_main_reports_a_timed_out_job_not_just_failure(
    watchdog: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    # A job that exceeds its own timeout-minutes gets conclusion timed_out,
    # not failure -- it still turns the run red and must be reportable.
    jobs_response = {
        "jobs": [
            {"id": 1, "name": "gate (confirm this is a dev commit)", "conclusion": "success"},
            {"id": 2, "name": "full - agent-worktrees", "conclusion": "timed_out"},
        ]
    }

    class _JobsRun:
        returncode = 0
        stdout = json.dumps(jobs_response)
        stderr = ""

    def _fake_gh(args: list[str]) -> _JobsRun:
        if args[:2] == ["api", "repos/owner/repo/actions/runs/1/jobs?per_page=100"]:
            return _JobsRun()
        raise AssertionError(f"unexpected gh call: {args}")

    monkeypatch.setattr(watchdog, "_run_gh", _fake_gh)
    monkeypatch.setattr(watchdog, "_fetch_job_log", lambda repo, job_id: SAMPLE_NON_PYTEST_LOG)

    rc = watchdog.main(["--repo", "owner/repo", "--run-id", "1", "--sha", "deadbeef"])

    assert rc == 0
    out = capsys.readouterr().out
    assert "nothing to report" not in out
    assert "dry run" in out


def test_main_returns_nonzero_when_job_list_fetch_fails_in_file_issue_mode(
    watchdog: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    class _FailedRun:
        returncode = 1
        stdout = ""
        stderr = "gh: Not Found (HTTP 404)"

    monkeypatch.setattr(watchdog, "_run_gh", lambda args: _FailedRun())

    rc = watchdog.main(["--repo", "owner/repo", "--run-id", "1", "--sha", "deadbeef", "--file-issue"])

    assert rc == 1
    assert "could not fetch run jobs" in capsys.readouterr().err


def test_main_stays_zero_when_job_list_fetch_fails_in_dry_run_mode(watchdog: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    class _FailedRun:
        returncode = 1
        stdout = ""
        stderr = "gh: Not Found (HTTP 404)"

    monkeypatch.setattr(watchdog, "_run_gh", lambda args: _FailedRun())

    rc = watchdog.main(["--repo", "owner/repo", "--run-id", "1", "--sha", "deadbeef"])

    assert rc == 0


def test_main_returns_nonzero_when_a_job_log_fetch_fails_in_file_issue_mode(
    watchdog: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    jobs_response = {
        "jobs": [
            {"id": 2, "name": "full - agent-worktrees", "conclusion": "failure"},
        ]
    }

    class _JobsRun:
        returncode = 0
        stdout = json.dumps(jobs_response)
        stderr = ""

    def _fake_gh(args: list[str]) -> _JobsRun:
        if args[:2] == ["api", "repos/owner/repo/actions/runs/1/jobs?per_page=100"]:
            return _JobsRun()
        raise AssertionError(f"unexpected gh call: {args}")

    def _raise_log_fetch(repo: str, job_id: int) -> None:
        raise watchdog.LookupFailed("simulated log fetch failure")

    monkeypatch.setattr(watchdog, "_run_gh", _fake_gh)
    monkeypatch.setattr(watchdog, "_fetch_job_log", _raise_log_fetch)

    rc = watchdog.main(["--repo", "owner/repo", "--run-id", "1", "--sha", "deadbeef", "--file-issue"])

    assert rc == 1
    assert "could not fetch log" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# reverify_signature -- verify-issue's independent re-derivation: binds a
# claimed excerpt/signature to the referenced run's real, current log
# content instead of trusting the issue body's own claim.
# ---------------------------------------------------------------------------

def test_reverify_signature_returns_the_matching_signature(watchdog: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        watchdog,
        "_fetch_run_jobs",
        lambda repo, run_id: [
            {"id": 1, "name": "full - agent-worktrees", "conclusion": "failure"},
        ],
    )
    monkeypatch.setattr(watchdog, "_fetch_job_log", lambda repo, job_id: SAMPLE_PYTEST_LOG)

    [sig] = watchdog.build_signatures(
        "full - agent-worktrees", SAMPLE_PYTEST_LOG
    )
    result = watchdog.reverify_signature("owner/repo", "1", sig.key)

    assert result.key == sig.key
    assert result.job_name == "full - agent-worktrees"
    assert result.test_id == sig.test_id
    assert result.excerpt == sig.excerpt


def test_reverify_signature_accepts_legacy_whole_job_key(
    watchdog: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    name = "terminal check"
    tail = "\n".join(f"Uploaded artifact line {i}" for i in range(42))
    log = "\n".join([
        "RuntimeError: Terminal closed unexpectedly",
        "##[error]Process completed with exit code 1.",
        "##[group]Run actions/upload-artifact@v4",
        "##[endgroup]",
        tail,
    ])
    legacy_key = watchdog.signature_key(name, None, "\n".join(tail.splitlines()[-40:]))
    monkeypatch.setattr(watchdog, "_fetch_run_jobs", lambda repo, run_id: [
        {"id": 1, "name": name, "conclusion": "failure"},
    ])
    monkeypatch.setattr(watchdog, "_fetch_job_log", lambda repo, job_id: log)

    result = watchdog.reverify_signature("owner/repo", "1", legacy_key)

    assert result.key == legacy_key
    assert "Terminal closed unexpectedly" in result.excerpt
    assert "Uploaded artifact" not in result.excerpt
    assert watchdog.build_signatures(name, log)[0].key != legacy_key


def test_reverify_signature_raises_when_no_job_matches(watchdog: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        watchdog,
        "_fetch_run_jobs",
        lambda repo, run_id: [
            {"id": 1, "name": "full - agent-worktrees", "conclusion": "failure"},
        ],
    )
    monkeypatch.setattr(watchdog, "_fetch_job_log", lambda repo, job_id: SAMPLE_PYTEST_LOG)

    with pytest.raises(watchdog.ReverifyFailed):
        watchdog.reverify_signature("owner/repo", "1", "0" * 12)


def test_reverify_signature_skips_control_jobs_and_non_reportable_conclusions(
    watchdog: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []

    def _fake_log(repo: str, job_id: int) -> str:
        calls.append(job_id)
        return SAMPLE_PYTEST_LOG

    monkeypatch.setattr(
        watchdog,
        "_fetch_run_jobs",
        lambda repo, run_id: [
            {"id": 1, "name": "gate (confirm this is a dev commit)", "conclusion": "failure"},
            {"id": 2, "name": "full - agent-worktrees", "conclusion": "success"},
        ],
    )
    monkeypatch.setattr(watchdog, "_fetch_job_log", _fake_log)

    with pytest.raises(watchdog.ReverifyFailed):
        watchdog.reverify_signature("owner/repo", "1", "anything")

    assert calls == []


@pytest.mark.parametrize("job_name", [
    "Promote dev -> main",
    "Merge the exact ready candidate without administrator authority",
    "Publish attested first-party Python artifacts",
    "Verify required workflows at the immutable merged release",
])
def test_reverify_signature_includes_every_artifact_promotion_failure(
    watchdog: ModuleType, monkeypatch: pytest.MonkeyPatch, job_name: str,
) -> None:
    signature = watchdog.build_signatures(job_name, SAMPLE_PYTEST_LOG)[0]
    monkeypatch.setattr(watchdog, "_fetch_run_jobs", lambda repo, run_id: [
        {"id": 1, "name": job_name, "conclusion": "failure"},
    ])
    monkeypatch.setattr(watchdog, "_fetch_job_log", lambda repo, job_id: SAMPLE_PYTEST_LOG)
    result = watchdog.reverify_signature("owner/repo", "1", signature.key)
    assert result.job_name == job_name and result.key == signature.key


def test_reverify_signature_propagates_lookup_failed_from_jobs_fetch(
    watchdog: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _raise(repo: str, run_id: str) -> None:
        raise watchdog.LookupFailed("simulated")

    monkeypatch.setattr(watchdog, "_fetch_run_jobs", _raise)

    with pytest.raises(watchdog.LookupFailed):
        watchdog.reverify_signature("owner/repo", "1", "anything")


def test_main_reverify_signature_mode_prints_json_and_ignores_other_flags(
    watchdog: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    fake_sig = watchdog.FailureSignature(
        job_name="full - agent-worktrees",
        test_id="tests/test_x.py::test_y",
        key="abc123def456",
        excerpt="the real excerpt",
    )
    monkeypatch.setattr(
        watchdog, "reverify_signature", lambda repo, run_id, sig: fake_sig
    )

    # No --sha given -- must not be required in this mode.
    rc = watchdog.main(["--repo", "owner/repo", "--run-id", "1", "--reverify-signature", "abc123def456"])

    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "job_name": "full - agent-worktrees",
        "test_id": "tests/test_x.py::test_y",
        "title": "CI failure: tests/test_x.py::test_y",
        "excerpt": "the real excerpt",
    }


def test_main_reverify_signature_mode_returns_nonzero_on_mismatch(
    watchdog: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    def _raise(repo: str, run_id: str, sig: str) -> None:
        raise watchdog.ReverifyFailed("no match")

    monkeypatch.setattr(watchdog, "reverify_signature", _raise)

    rc = watchdog.main(["--repo", "owner/repo", "--run-id", "1", "--reverify-signature", "deadbeef0000"])

    assert rc == 1
    assert "reverify failed" in capsys.readouterr().err


def test_main_requires_sha_when_not_reverifying(watchdog: ModuleType) -> None:
    with pytest.raises(SystemExit):
        watchdog.main(["--repo", "owner/repo", "--run-id", "1"])
