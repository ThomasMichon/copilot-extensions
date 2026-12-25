"""Regression tests for classified Gitea PR observation failures."""

from __future__ import annotations

import argparse
import json
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import NoReturn

import pytest

from agent_worktrees import config as cfg
from agent_worktrees import output, pr_cli, pr_config, pr_ops, pr_read_context, pr_state_cli
from agent_worktrees import pr_contract as pc
from agent_worktrees import pr_watch as prw
from agent_worktrees.providers import ProviderError, base, gitea
from agent_worktrees.providers.gitea_pagination import COUNT_WRITE_OUT


class _Clock:
    """Advance by one second per read."""

    def __init__(self) -> None:
        self.t = 0.0

    def now(self) -> float:
        value = self.t
        self.t += 1.0
        return value


def _proc(stdout: str = "", returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def test_command_failure_reports_redacted_stderr_without_stdout(monkeypatch: pytest.MonkeyPatch) -> None:
    command = "credential-helper synthetic-private-argument"
    token = "synthetic-stdout-value"
    stderr = "x" * 450 + f"\n+ {command}\nAuthorization: token {token}\ncache offline"
    monkeypatch.setattr(subprocess, "run", lambda *a, **k:
                        subprocess.CompletedProcess(command, 7, token + "\n", stderr))

    with pytest.raises(ProviderError, match="exited with code 7") as error:
        base.resolve_token(cfg.PRConfig(token_command=command))
    exc = error.value
    assert exc.error_kind == "token_command_failed" and exc.transient
    assert exc.details["exit_code"] == 7
    assert len(exc.details["stderr"]) <= 400
    assert exc.details["stderr"].endswith("Authorization: ***\ncache offline")
    for secret in (token, "synthetic-private-argument"):
        assert secret not in str(exc) + str(exc.details)


@pytest.mark.parametrize("secret_field", [
    "password=fixture-prefix&fixture-suffix",
    "password=fixture-prefix,fixture-suffix",
    r'"password": "fixture-prefix\"fixture-suffix"',
    r"'password': 'fixture-prefix\'fixture-suffix'",
])
def test_empty_stdout_failure_masks_entire_secret_field(
    monkeypatch: pytest.MonkeyPatch, secret_field: str,
) -> None:
    monkeypatch.delenv("FIXTURE_TOKEN", raising=False)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k:
                        _proc(returncode=7, stderr=f"{secret_field}\ncache offline"))
    with pytest.raises(ProviderError, match="exited with code 7") as error:
        base.resolve_token(cfg.PRConfig(token_command="credential-helper", token_env="FIXTURE_TOKEN"))
    exc = error.value
    assert exc.details["stderr"].endswith("***\ncache offline")
    for diagnostic in (str(exc), exc.details["stderr"]):
        assert "fixture-prefix" not in diagnostic and "fixture-suffix" not in diagnostic


@pytest.mark.parametrize("failure,reason", [
    (subprocess.TimeoutExpired("synthetic-private-argument", 30,
                               output=b"synthetic-output", stderr=b"cache busy"), "timed out"),
    (OSError("synthetic-private-argument"), "OSError"),
])
def test_command_exception_is_classified(
    monkeypatch: pytest.MonkeyPatch, failure: Exception, reason: str,
) -> None:
    def run(*args: object, **kwargs: object) -> NoReturn:
        raise failure

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(ProviderError, match=reason) as error:
        base.resolve_token(cfg.PRConfig(token_command="synthetic-private-argument"))
    exc = error.value
    assert exc.error_kind == "token_command_failed" and exc.transient
    assert exc.details == {
        "exit_code": None, "stderr": "cache busy" if reason == "timed out" else "",
    }
    assert "synthetic-" not in str(exc)


def test_empty_command_output_is_classified(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _proc(stdout="  \n"))
    with pytest.raises(ProviderError, match="returned no token") as error:
        base.resolve_token(cfg.PRConfig(token_command="credential-helper"))
    assert error.value.error_kind == "token_command_failed" and error.value.transient
    assert error.value.details["exit_code"] == 0


def test_tracked_json_status_reports_classified_provider_error(
    record_repo: tuple[cfg.Config, str, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, wid, _wt, _ = record_repo
    binding = cfg.PRConfig(
        enabled=True, provider="gitea", branch_prefix="feature",
        head_scheme="snapshot", auto_open=False,
        api_base="https://h/gitea", automerge_label="auto-merge",
        allow_stale_approval=True,
        hold_labels=("do-not-merge", "needs-rebase", "wip"),
        wip_title_prefixes=("wip:",),
    )
    repo = replace(config.default_repo, pr=binding)
    config = replace(config, repos={config.repo_name: repo})
    monkeypatch.setattr(cfg, "load_config", lambda *args, **kwargs: config)
    pr_ops.set_pr(wid, number=7, state="open", provider="gitea")

    def fail(*args: object, **kwargs: object) -> NoReturn:
        raise ProviderError("Gitea observation failed", error_kind="transport_failure", transient=True)

    monkeypatch.setattr(gitea.GiteaProvider, "get_snapshot", fail)
    with output.capture_json_output() as capture:
        assert pr_state_cli.cmd_pr_status(argparse.Namespace(worktree_id=wid, config=None, json=True)) == 1
    payload = json.loads(capture.getvalue())
    assert payload["has_pr"] and payload["number"] == 7
    assert payload["error_kind"] == "transport_failure" and payload["transient"]
    assert payload["live_error"] == "Gitea observation failed"


@pytest.mark.parametrize("first_poll_fails", [False, True])
def test_wait_resolves_token_command_lazily_and_caches_success(
    monkeypatch: pytest.MonkeyPatch, first_poll_fails: bool,
) -> None:
    command_calls = 0
    snapshot_tokens: list[str] = []
    successful_polls = 2 if first_poll_fails else 3

    def run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal command_calls
        command_calls += 1
        if first_poll_fails and command_calls == 1:
            return _proc(returncode=1, stderr="cache unavailable")
        return _proc(stdout="renewed")

    def snapshot(*args: object, token: str, **kwargs: object) -> pc.PRSnapshot:
        snapshot_tokens.append(token)
        return pc.PRSnapshot(merged=len(snapshot_tokens) == successful_polls)

    monkeypatch.delenv("FIXTURE_TOKEN", raising=False)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(gitea.GiteaProvider, "get_snapshot", snapshot)
    fetch = prw.build_fetch(
        cfg.PRConfig(provider="gitea", token_command="credential-helper", token_env="FIXTURE_TOKEN"), "o/r", 5,
    )
    assert command_calls == 0
    errors: list[ProviderError] = []
    result = prw.run_wait(
        repo="o/r", pr=5, until=["merged"], baseline=None, fetch=fetch,
        timeout=10, interval=1, now=_Clock().now, sleep=lambda _: None, on_error=errors.append,
    )
    assert result.matched
    assert snapshot_tokens == ["renewed"] * successful_polls
    assert command_calls == (2 if first_poll_fails else 1)
    assert [error.error_kind for error in errors] == (["token_command_failed"] if first_poll_fails else [])


@pytest.fixture
def watch_binding(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    config = cfg.Config(srcroot="", machine="", platform="", repo_name="example")
    options: dict[str, str] = {}

    def resolve(*args: object) -> pr_config.ForeignRepoResolution:
        binding = cfg.PRConfig(provider="gitea", api_base="https://forge.example",
                               token_command=options.get("token_command", ""))
        repo = cfg.RepoConfig(anchor="", worktree_root="", pr=binding)
        return pr_config.ForeignRepoResolution(repo, "example")

    monkeypatch.setattr(pr_read_context, "load_read_config", lambda *args: config)
    monkeypatch.setattr(cfg, "load_config", lambda *args: config)
    monkeypatch.setattr(pr_config, "resolve_repo_config_for_slug", resolve)
    return options


@pytest.mark.parametrize("kind,transient,exit_code", [
    ("no_token_configured", False, None),
    ("token_command_failed", True, 1),
    ("transport_failure", True, 56),
    ("response_parse_failure", False, None),
])
def test_watch_dispatch_emits_classified_json(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    watch_binding: dict[str, str], kind: str, transient: bool, exit_code: int | None,
) -> None:
    if kind == "token_command_failed":
        watch_binding["token_command"] = "credential-helper"
        monkeypatch.setattr(subprocess, "run", lambda *a, **k:
                            _proc(returncode=1, stdout="synthetic-private-output", stderr="cache unavailable"))
    args = ["snapshot", "owner/repository", "42", "--json"]
    if kind in {"transport_failure", "response_parse_failure"}:
        args += ["--token", "fixture"]
        monkeypatch.setattr(gitea, "run_cli", lambda *a, **k:
                            _proc(stdout="partial body\n200", returncode=exit_code or 0, stderr="curl diagnostic"))

    assert pr_cli.cmd_pr_watch_dispatch(args) == 3
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["error_kind"] == kind and payload["transient"] == transient
    assert (payload["repo"], payload["pr"]) == ("owner/repository", 42)
    assert payload["error"] in captured.err
    assert "synthetic-private-output" not in captured.out + captured.err
    if exit_code is not None:
        assert payload["exit_code"] == exit_code
        assert payload["stderr"] == ("curl diagnostic" if exit_code == 56 else "cache unavailable")


@pytest.mark.parametrize("args", [
    ["snapshot", "owner/repository", "bad-number"],
    ["diff", "42"],
    ["snapshot", "owner/repository", "42"],
    ["wait", "owner/repository", "42", "--foreground-only", "--timeout", "0"],
])
def test_watch_dispatch_emits_json_for_argument_and_resolution_errors(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], args: list[str],
) -> None:
    monkeypatch.setattr(pr_read_context, "load_read_config", lambda *args: object())
    monkeypatch.setattr(pr_config, "resolve_repo_config_for_slug",
                        lambda *args: pr_config.ForeignRepoResolution(None, error="No matching binding"))
    assert pr_cli.cmd_pr_watch_dispatch([*args, "--json"]) == 2
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["ok"] is False and payload["error_kind"] == "invalid_argument"
    assert captured.err


def test_explicit_pr_status_emits_json_when_provider_fails(
    watch_binding: dict[str, str], capsys: pytest.CaptureFixture[str],
) -> None:
    args = argparse.Namespace(repo="owner/repository", pr=42, json=True, worktree_id=None, config=None)
    assert pr_state_cli.cmd_pr_status(args) == 3
    assert json.loads(capsys.readouterr().out)["error_kind"] == "no_token_configured"


def test_watch_timeout_reports_last_provider_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], watch_binding: dict[str, str],
) -> None:
    watch_binding["token_command"] = "credential-helper"
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _proc(returncode=1, stderr="cache unavailable"))
    monkeypatch.setattr(pr_cli, "_tracked_pr_head_evidence", lambda *args: ("", ""))
    run_wait = prw.run_wait
    monkeypatch.setattr(prw, "run_wait", lambda **kwargs: run_wait(
        **kwargs, now=_Clock().now, sleep=lambda _: None,
    ))
    assert pr_cli.cmd_pr_watch_dispatch([
        "wait", "owner/repository", "42", "--foreground-only", "--timeout", "1", "--json",
    ]) == 124
    payload = json.loads(capsys.readouterr().out)
    assert payload["timed_out"] is True
    assert payload["poll_error"]["error_kind"] == "token_command_failed"
    assert payload["poll_error"]["exit_code"] == 1


def test_needs_token() -> None:
    with pytest.raises(ProviderError, match="needs a token") as error:
        gitea.GiteaProvider().get_snapshot("o/r", 9, api_base="h", token=None)
    assert error.value.error_kind == "no_token_configured" and not error.value.transient


def test_recovers_complete_pr_and_counted_reviews_after_curl_error(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "number": 9, "state": "open", "merged": False, "mergeable": True,
        "title": "A change", "draft": False,
        "head": {"sha": "deadbeef"}, "base": {"ref": "master"},
        "user": {"login": "contributor_user"},
        "labels": [{"name": "auto-merge"}, {"name": "source:mantis-counter"}],
    }

    def run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if any("/reviews?" in arg for arg in args):
            assert args[-1] == COUNT_WRITE_OUT
            return _proc(stdout="[]\n0\n200", returncode=56)
        return _proc(stdout=json.dumps(payload) + "\n200", returncode=56)

    monkeypatch.setattr(gitea, "run_cli", run)
    snap = gitea.GiteaProvider().get_snapshot("o/r", 9, api_base="https://h", token="t")
    assert snap.head_sha == "deadbeef" and snap.pr_state == "open"
    assert snap.reviews_complete is True


@pytest.mark.parametrize("body,return_code", [
    ('{"state":\n200', 56), ('{"error":"unavailable"}\n500', 56), ("", 56), ("\n000", 0),
])
def test_curl_transport_failure_does_not_report_stdout(
    monkeypatch: pytest.MonkeyPatch, body: str, return_code: int,
) -> None:
    monkeypatch.setattr(gitea, "run_cli", lambda *args, **kwargs:
                        _proc(stdout=body, returncode=return_code, stderr="connection closed"))
    with pytest.raises(ProviderError) as error:
        gitea.GiteaProvider().get_snapshot("o/r", 9, api_base="https://h", token="fixture")
    exc = error.value
    assert exc.error_kind == "transport_failure" and exc.transient
    assert exc.details == {"exit_code": return_code, "stderr": "connection closed"}
    assert str(exc).endswith("connection closed")


@pytest.mark.parametrize("surface", ["provider", "snapshot", "wait"])
def test_review_transport_exhaustion_preserves_diagnostics(
    surface: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    watch_binding: dict[str, str],
) -> None:
    requests: list[str] = []

    def run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if any("/pulls/42/reviews?" in arg for arg in args):
            requests.append("reviews")
            return _proc(returncode=56, stderr="connection reset\npassword=fixture-secret&fixture-suffix")
        assert any(arg.endswith("/pulls/42") for arg in args)
        requests.append("pull")
        return _proc(stdout='{"state":"open","head":{"sha":"deadbeef"}}\n200')

    monkeypatch.setattr(gitea, "run_cli", run)
    monkeypatch.setattr(gitea, "time", SimpleNamespace(sleep=lambda _: None))
    expected_details = {"exit_code": 56, "stderr": "connection reset\npassword=***"}
    if surface == "provider":
        with pytest.raises(ProviderError) as error:
            gitea.GiteaProvider().get_snapshot("owner/repository", 42, api_base="https://forge.example", token="t")
        exc = error.value
        assert exc.error_kind == "transport_failure" and exc.transient is True
        assert exc.details == expected_details
        assert "fixture-suffix" not in str(exc)
    else:
        args = [surface, "owner/repository", "42", "--json", "--token", "t"]
        if surface == "wait":
            monkeypatch.setattr(pr_cli, "_tracked_pr_head_evidence", lambda *args: ("", ""))
            run_wait = prw.run_wait
            monkeypatch.setattr(prw, "run_wait", lambda **kwargs: run_wait(
                **kwargs, now=_Clock().now, sleep=lambda _: None,
            ))
            args += ["--foreground-only", "--timeout", "1"]
        assert pr_cli.cmd_pr_watch_dispatch(args) == (124 if surface == "wait" else 3)
        captured = capsys.readouterr()
        payload = json.loads(captured.out)
        if surface == "wait":
            assert payload["timed_out"] is True
            payload = payload["poll_error"]
        else:
            assert payload["ok"] is False
        assert payload["error_kind"] == "transport_failure" and payload["transient"] is True
        for key, value in expected_details.items():
            assert payload[key] == value
        assert "fixture-suffix" not in captured.out + captured.err
    assert requests == ["pull"] + ["reviews"] * gitea._LABEL_RETRIES


def test_observe_head_recovers_complete_response_after_curl_error(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = json.dumps({"number": 9, "head": {"sha": "deadbeef"}})
    stdout = f"{payload}\nMon, 21 Dec 2026 12:34:56 GMT\n200"
    monkeypatch.setattr(gitea, "run_cli", lambda *a, **k: _proc(stdout=stdout, returncode=56, stderr="eof"))
    result = gitea.GiteaProvider().observe_head("o/r", 9, api_base="https://h", token="t")
    assert result.number == 9 and result.head_sha == "deadbeef"
    assert result.observed_at == "2026-12-21T12:34:56+00:00"


@pytest.mark.parametrize("stdout", [
    '{"number":9,"head":{"sha":"deadbeef"}}\nnot-a-date\n200',
    '{"number":9,"head":{"sha":"deadbeef"}}\n\n200',
    '{"number":9\nMon, 21 Dec 2026 12:34:56 GMT\n200',
    '{"error":"oops"}\nMon, 21 Dec 2026 12:34:56 GMT\n500',
])
def test_observe_head_rejects_incomplete_or_undated_curl_error(
    monkeypatch: pytest.MonkeyPatch, stdout: str,
) -> None:
    monkeypatch.setattr(gitea, "run_cli", lambda *a, **k: _proc(stdout=stdout, returncode=56, stderr="reset"))
    with pytest.raises(ProviderError) as error:
        gitea.GiteaProvider().observe_head("o/r", 9, api_base="https://h", token="t")
    assert error.value.error_kind == "transport_failure" and error.value.transient is True
    assert error.value.details == {"exit_code": 56, "stderr": "reset"}


@pytest.mark.parametrize("body", ["not JSON", "[]"])
def test_http_success_with_malformed_pr_payload_is_permanent(
    monkeypatch: pytest.MonkeyPatch, body: str,
) -> None:
    monkeypatch.setattr(gitea, "run_cli", lambda *args, **kwargs: _proc(stdout=body + "\n200"))
    with pytest.raises(ProviderError) as error:
        gitea.GiteaProvider().get_snapshot("o/r", 9, api_base="https://h", token="fixture")
    assert error.value.error_kind == "response_parse_failure" and not error.value.transient
