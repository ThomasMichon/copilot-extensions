"""Native merge --consent and --dry-run parity across consent/self-merge repos."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
from typing import Any

import pytest

from agent_pull_requests import __main__ as cli
from agent_pull_requests import native_author, native_cli


def _fake_aw(tmp_path: Path) -> Path:
    path = tmp_path / ("aw.exe" if os.name == "nt" else "aw")
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    return path


def _consent_summary(
    *,
    repo: str = "org/app",
    number: int = 42,
    action: str = "apply",
    apply: bool = True,
    applied: bool = True,
    failed: int = 0,
    reason: str = "",
    error: str = "",
) -> dict[str, Any]:
    row: dict[str, Any] = {"pr": number, "action": action, "applied": applied}
    if reason:
        row["reason"] = reason
    if error:
        row["error"] = error
    return {
        "repo": repo,
        "open": 1,
        "eligible": 1 if action == "apply" else 0,
        "applied": 1 if applied else 0,
        "failed": failed,
        "apply": apply,
        "decisions": [row],
    }


def test_native_merge_consent_omits_now_and_honors_claimant_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_aw(tmp_path)
    claimant = tmp_path / "claimant"
    claimant.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "wrong/.git"))

    calls: list[tuple[list[str], Any, dict[str, str] | None]] = []

    def fake_run(
        argv: list[str], *, timeout: float, cwd: Any = None, env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        calls.append((argv, cwd, env))
        return subprocess.CompletedProcess(
            argv, 0,
            stdout=json.dumps(_consent_summary(repo="org/app", number=42, action="apply", apply=True, applied=True)),
            stderr="",
        )

    monkeypatch.setattr(native_cli, "run_command", fake_run)
    rc = cli.main([
        "merge", "--repo", "org/app", "--number", "42",
        "--consent", "--claimant-dir", str(claimant),
        "--worktrees-command", str(aw), "--json",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["repo"] == "org/app"
    assert payload["apply"] is True
    assert payload["decisions"][0]["action"] == "apply"
    assert len(calls) == 1
    argv, cwd, env = calls[0]
    assert argv[1:] == ["pr-merge", "org/app", "42", "--json"]
    assert "--now" not in argv
    assert cwd == claimant
    assert env is not None and "GIT_DIR" not in {k.upper() for k in env}


def test_native_merge_consent_already_and_dry_run_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_aw(tmp_path)
    seen: list[list[str]] = []

    def fake_already(argv: list[str], **_k: Any) -> subprocess.CompletedProcess[str]:
        seen.append(argv)
        return subprocess.CompletedProcess(
            argv, 0,
            stdout=json.dumps(_consent_summary(action="already", apply=True, applied=False)),
            stderr="",
        )

    monkeypatch.setattr(native_cli, "run_command", fake_already)
    assert cli.main([
        "merge", "--repo", "org/app", "--number", "42", "--consent",
        "--worktrees-command", str(aw), "--json",
    ]) == 0
    assert json.loads(capsys.readouterr().out)["decisions"][0]["action"] == "already"

    def fake_dry_run(argv: list[str], **_k: Any) -> subprocess.CompletedProcess[str]:
        seen.append(argv)
        return subprocess.CompletedProcess(
            argv, 0,
            stdout=json.dumps(_consent_summary(action="apply", apply=False, applied=False)),
            stderr="",
        )

    monkeypatch.setattr(native_cli, "run_command", fake_dry_run)
    assert cli.main([
        "merge", "--repo", "org/app", "--number", "42", "--consent", "--dry-run",
        "--worktrees-command", str(aw), "--json",
    ]) == 0
    dry_payload = json.loads(capsys.readouterr().out)
    assert dry_payload["apply"] is False
    assert seen[-1][1:] == ["pr-merge", "org/app", "42", "--dry-run", "--json"]


def test_native_merge_consent_skip_surfaces_row_reason_and_exits_nonzero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_aw(tmp_path)

    def fake_skip(argv: list[str], **_k: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            argv, 1,
            stdout=json.dumps(_consent_summary(
                action="skip", apply=True, applied=False, reason="not yet approved",
            )),
            stderr="",
        )

    monkeypatch.setattr(native_cli, "run_command", fake_skip)
    rc = cli.main([
        "merge", "--repo", "org/app", "--number", "42", "--consent",
        "--worktrees-command", str(aw), "--json",
    ])
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"] == "not yet approved"


def test_native_merge_direct_dry_run_forwards_now_and_dry_run_and_validates_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_aw(tmp_path)
    seen: list[list[str]] = []

    def fake_run(argv: list[str], **_k: Any) -> subprocess.CompletedProcess[str]:
        seen.append(argv)
        return subprocess.CompletedProcess(
            argv, 0,
            stdout=json.dumps({
                "repo": "octo/widgets",
                "pr": 7,
                "action": "dry-run",
                "applied": False,
                "flow_profile": "pr-self-merge",
            }),
            stderr="",
        )

    monkeypatch.setattr(native_cli, "run_command", fake_run)
    rc = cli.main([
        "merge", "--repo", "octo/widgets", "--number", "7", "--dry-run",
        "--worktrees-command", str(aw), "--json",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["action"] == "dry-run"
    assert payload["applied"] is False
    assert seen == [[str(aw), "pr-merge", "octo/widgets", "7", "--now", "--dry-run", "--json"]]


@pytest.mark.parametrize(
    ("extra_flags", "response"),
    [
        (["--consent"], _consent_summary(number=999)),
        (["--consent"], _consent_summary(action="skip", apply=True, applied=False)),
        (["--consent"], _consent_summary(action="apply", apply=True, applied=False)),
        (["--consent"], _consent_summary(action="apply", apply=True, applied=True, failed=1)),
        (["--consent"], {**_consent_summary(action="apply", apply=True, applied=True), "failed": False}),
        (["--consent"], {**_consent_summary(action="apply", apply=True, applied=True), "applied": 0}),
        (["--consent"], {**_consent_summary(action="apply", apply=True, applied=True), "applied": True}),
        (["--consent"], {**_consent_summary(action="already", apply=True, applied=False), "applied": 1}),
        (["--consent"], _consent_summary(action="already", apply=True, applied=True)),
        (
            ["--consent"],
            {
                **_consent_summary(action="already", apply=True, applied=False),
                "decisions": [{"pr": 42, "action": "already", "applied": 1}],
            },
        ),
        (["--consent", "--dry-run"], _consent_summary(action="apply", apply=True, applied=False)),
        (["--consent", "--dry-run"], _consent_summary(action="apply", apply=False, applied=True)),
        (["--consent", "--dry-run"], _consent_summary(action="apply", apply=False, applied=False, failed=1)),
        (["--consent", "--dry-run"], {**_consent_summary(action="apply", apply=False, applied=False), "failed": False}),
        (
            ["--consent", "--dry-run"],
            {k: v for k, v in _consent_summary(action="apply", apply=False, applied=False).items() if k != "failed"},
        ),
        (
            ["--consent", "--dry-run"],
            {
                **_consent_summary(action="apply", apply=False, applied=False),
                "decisions": [{"pr": 42, "action": "apply", "applied": 1}],
            },
        ),
        (
            ["--consent", "--dry-run"],
            {**_consent_summary(action="apply", apply=False, applied=False), "applied": 1},
        ),
        (["--dry-run"], {"repo": "org/app", "pr": 42, "action": "merge", "applied": True}),
    ],
)
def test_native_merge_rejects_mismatched_consent_or_dry_run_envelopes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra_flags: list[str],
    response: dict[str, Any],
) -> None:
    aw = _fake_aw(tmp_path)
    monkeypatch.setattr(
        native_cli, "run_command",
        lambda argv, **_k: subprocess.CompletedProcess(argv, 0, stdout=json.dumps(response), stderr=""),
    )
    rc = cli.main([
        "merge", "--repo", "org/app", "--number", "42", *extra_flags,
        "--worktrees-command", str(aw), "--json",
    ])
    assert rc == 1
    assert "mismatched" in json.loads(capsys.readouterr().out)["error"]


@pytest.mark.parametrize("flag", ["--consent", "--dry-run"])
def test_legacy_merge_refuses_native_only_flags_without_github_call(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], flag: str,
) -> None:
    monkeypatch.setattr(cli, "_github_merge", lambda *a, **k: pytest.fail("legacy github merge called"))
    rc = cli.main(["merge", "--repo", "octo/widgets", "--number", "7", flag, "--json"])
    assert rc == 2
    payload = json.loads(capsys.readouterr().out)
    assert flag in payload["error"]
    assert "--worktrees-command" in payload["error"]


def test_native_merge_rejects_nonpositive_number_before_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_aw(tmp_path)
    monkeypatch.setattr(native_cli, "run_command", lambda *a, **k: pytest.fail("should not spawn"))
    rc = cli.main([
        "merge", "--repo", "org/app", "--number", "0", "--consent",
        "--worktrees-command", str(aw), "--json",
    ])
    assert rc == 1
    assert "positive" in json.loads(capsys.readouterr().out)["error"]


def test_author_capabilities_advertises_merge_consent_and_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_aw(tmp_path)
    monkeypatch.setattr(
        native_author, "run_command",
        lambda argv, **_k: subprocess.CompletedProcess(
            argv, 0,
            stdout=json.dumps({
                "schema": "agent-worktrees.pr-author-capabilities",
                "version": 1,
                "repo": "org/app",
                "provider": "gitea",
                "operations": {},
            }),
            stderr="",
        ),
    )
    assert cli.main([
        "author-capabilities", "--repo", "org/app",
        "--worktrees-command", str(aw), "--json",
    ]) == 0
    frontend = json.loads(capsys.readouterr().out)["frontend"]
    assert frontend["merge-consent"] is True
    assert frontend["merge-dry-run"] is True
