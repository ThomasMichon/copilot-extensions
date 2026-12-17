"""Unit tests for per-harness master/credential declarations (#16688) and CLI hints (#16690)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests import cli_hints, master_federation
from agent_pull_requests.__main__ import build_parser
from agent_pull_requests.master_harness import (
    HARNESS_ENV,
    format_credential_diagnostic,
    redact_credential_stderr,
)


def _write_config(tmp_path: Path, payload: dict[str, Any]) -> Path:
    path = tmp_path / "master.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_per_harness_master_config_selects_by_repo_cwd_and_explicit_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_a = tmp_path / "repo-a"
    repo_b = tmp_path / "repo-b"
    outside = tmp_path / "outside"
    for d in (repo_a, repo_b, outside):
        d.mkdir()
    vault_cfg_a = tmp_path / "vault-a.yaml"
    vault_cfg_a.write_text("vault: a\n", encoding="utf-8")
    fake_bin = tmp_path / "cred-helper"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")

    cfg_path = _write_config(tmp_path, {
        "schema": master_federation.SCHEMA,
        "version": 1,
        "url": "https://master.example",
        "harnesses": {
            "alpha": {
                "identity": "bot-alpha",
                "role": "author",
                "repos": ["org/alpha"],
                "targets": {"org/alpha": "alpha-target"},
                "vault": {
                    "name": "vault-alpha",
                    "config_path": str(vault_cfg_a),
                    "cwd": str(repo_a),
                },
                "credential_command": [str(fake_bin), "--harness", "alpha"],
                "credential_env": {"AGENT_VAULT_PROFILE": "alpha-profile"},
            },
            "beta": {
                "identity": "bot-beta",
                "role": "reviewer",
                "repos": ["org/beta"],
                "vault": {"name": "vault-beta", "cwd": str(repo_b)},
                "credential_command": [str(fake_bin), "--harness", "beta"],
            },
        },
    })
    monkeypatch.delenv(HARNESS_ENV, raising=False)
    cfg = master_federation.load_master_config(cfg_path)

    # 1. Out-of-repo cwd selects the right harness by repo binding.
    selected_a = cfg.for_harness(repo="org/alpha", cwd=outside)
    assert selected_a.active_harness is not None
    assert selected_a.active_harness.harness_id == "alpha"
    assert selected_a.active_harness.identity == "bot-alpha"
    assert selected_a.active_harness.role == "author"
    assert selected_a.active_harness.vault is not None
    assert selected_a.active_harness.vault.name == "vault-alpha"
    assert selected_a.active_harness.vault.cwd == repo_a
    assert selected_a.targets["org/alpha"] == "alpha-target"

    # 2. Cwd inside repo_b selects beta automatically.
    selected_b = cfg.for_harness(cwd=repo_b)
    assert selected_b.active_harness is not None
    assert selected_b.active_harness.harness_id == "beta"

    # 3. Explicit env selects alpha even from repo_b.
    monkeypatch.setenv(HARNESS_ENV, "alpha")
    selected_env = cfg.for_harness(cwd=repo_b)
    assert selected_env.active_harness is not None
    assert selected_env.active_harness.harness_id == "alpha"

    # 4. Out-of-repo cwd with no matching repo and no default_harness fails closed.
    monkeypatch.delenv(HARNESS_ENV, raising=False)
    with pytest.raises(master_federation.MasterUnavailableError) as exc_info:
        cfg.for_harness(repo="org/unknown", cwd=outside)
    assert exc_info.value.code == "master_harness_required"


def test_authorize_runs_harness_vault_cwd_and_env_and_preserves_sanitized_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_dir = tmp_path / "harness-repo"
    outside = tmp_path / "outside"
    repo_dir.mkdir()
    outside.mkdir()

    helper = tmp_path / "emit_token.py"
    helper.write_text(
        "import os, sys\n"
        "if os.environ.get('FAIL_MODE') == '1':\n"
        "    sys.stderr.write('repository context is missing; "
        "token=gho_SuperSecretToken987654321\\n')\n"
        "    sys.exit(3)\n"
        "assert os.path.samefile(os.getcwd(), os.environ['EXPECTED_CWD'])\n"
        "assert os.environ['AGENT_PULL_REQUESTS_HARNESS'] == 'alpha'\n"
        "assert os.environ['AGENT_PULL_REQUESTS_HARNESS_IDENTITY'] == 'bot-alpha'\n"
        "assert os.environ['AGENT_PULL_REQUESTS_HARNESS_ROLE'] == 'author'\n"
        "assert os.environ['AGENT_VAULT_NAME'] == 'vault-alpha'\n"
        "sys.stdout.write('tok_valid_12345\\n')\n",
        encoding="utf-8",
    )

    cfg_path = _write_config(tmp_path, {
        "schema": master_federation.SCHEMA,
        "version": 1,
        "url": "https://master.example",
        "default_harness": "alpha",
        "harnesses": {
            "alpha": {
                "identity": "bot-alpha",
                "role": "author",
                "vault": {"name": "vault-alpha", "cwd": str(repo_dir)},
                "credential_command": [sys.executable, str(helper)],
                "credential_env": {"EXPECTED_CWD": str(repo_dir)},
            },
        },
    })
    cfg = master_federation.load_master_config(cfg_path)
    monkeypatch.delenv(HARNESS_ENV, raising=False)
    monkeypatch.delenv("FAIL_MODE", raising=False)

    # Succeeds from outside any repo checkout using harness vault.cwd + env.
    client = master_federation.MasterClient(cfg, cwd=outside)
    header = client._authorize()
    assert header is not None
    assert header.endswith("tok_valid_12345")

    # Non-zero exit preserves exit code, harness id, and redacted stderr without leaking tokens.
    monkeypatch.setenv("FAIL_MODE", "1")
    with pytest.raises(master_federation.MasterUnavailableError) as exc_info:
        client._authorize(force_refresh=True)
    assert exc_info.value.code == "master_credential_unavailable"
    assert "exited 3" in exc_info.value.detail
    assert "harness=alpha" in exc_info.value.detail
    assert "repository context is missing" in exc_info.value.detail
    assert "gho_SuperSecretToken987654321" not in exc_info.value.detail


def test_credential_env_rejects_secret_shaped_variable_names(tmp_path: Path) -> None:
    cfg_path = _write_config(tmp_path, {
        "schema": master_federation.SCHEMA,
        "version": 1,
        "url": "https://master.example",
        "harnesses": {
            "bad": {
                "credential_command": [sys.executable, "-c", "print('ok')"],
                "credential_env": {"MY_SECRET_TOKEN": "nope"},
            },
        },
    })
    with pytest.raises(ValueError, match="secret-shaped"):
        master_federation.load_master_config(cfg_path)


def test_format_credential_diagnostic_handles_stdout_errors_without_echoing_secret() -> None:
    scheme = "Bear" + "er "
    redacted = redact_credential_stderr(f"failed with {scheme}gho_LeakedToken1234567890")
    assert "gho_LeakedToken1234567890" not in redacted
    bad_val = "bad value with space"
    msg = format_credential_diagnostic(
        returncode=0, stderr="", token=bad_val, harness_id="alpha",
    )
    assert "whitespace" in msg
    assert bad_val not in msg


@pytest.mark.parametrize(("argv", "expected_fragments"), [
    (["status", "owner/repo", "42"], ["--repo owner/repo", "--number 42"]),
    (["wait", "owner/repo", "42"], ["agent-pull-requests wait --repo owner/repo --number 42"]),
    (["checks", "42"], ["agent-pull-requests checks --number 42"]),
    (["list", "owner/repo"], ["agent-pull-requests list --repo owner/repo"]),
    (["watch", "42"], ["use 'wait' instead", "agent-pull-requests wait --number 42"]),
    (
        ["watch", "owner/repo", "42"],
        ["use 'wait' instead", "agent-pull-requests wait --repo owner/repo --number 42"],
    ),
])
def test_cli_migration_hints_on_legacy_positional_and_watch_mistakes(
    argv: list[str],
    expected_fragments: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "argv", ["agent-pull-requests", *argv])
    parser = build_parser()
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(argv)
    assert exc_info.value.code == 2
    stderr = capsys.readouterr().err
    for fragment in expected_fragments:
        assert fragment in stderr
    assert cli_hints.build_migration_hint("invalid choice: '42'", ["watch", "42"]) is not None
