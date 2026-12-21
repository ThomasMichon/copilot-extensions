"""The native provider must receive source-owner evidence, never a guessed identity."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
from typing import Any

import pytest

from agent_pull_requests import __main__ as cli
from agent_pull_requests import create_attribution, standalone_create_merge, standalone_mutations
from test_standalone_cli import HEAD_SHA, _FakeDriver, _isolate_env

RAW = f"<!-- agent-worktrees:source worktree=example machine=host session=test head={HEAD_SHA} -->"
PUBLIC = "<!-- agent-worktrees:source codename=blue-gear-1234 -->"


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _FakeDriver:
    driver = _FakeDriver("gitea")
    _isolate_env(tmp_path, monkeypatch, {"gitea": driver, "github": driver})
    monkeypatch.setattr(driver, "is_private_repository", lambda repo, **kw: repo == "org/app", raising=False)
    root = tmp_path / "checkout"
    (root / ".git").mkdir(parents=True)
    (root / ".git/config").write_text('[remote "origin"]\nurl = https://gitea.example.test/org/app.git\n')
    home = tmp_path / "home"
    (home / ".agent-worktrees").mkdir(exist_ok=True)
    (home / ".agent-worktrees/repos.yaml").write_text(
        "repos:\n  app:\n    remote: https://gitea.example.test/org/app.git\n",
    )
    tracking = home / ".app/worktrees"
    tracking.mkdir(parents=True)
    (tracking / "example.yaml").write_text(json.dumps({
        "worktree_path": str(root), "worktree_id": "example", "repo": "app",
    }))
    (home / ".app/config.yaml").write_text("pr:\n  source_attribution: true\n")
    monkeypatch.chdir(root)
    monkeypatch.setattr(standalone_create_merge, "current_git_head_sha", lambda _: HEAD_SHA)
    monkeypatch.setattr(standalone_create_merge, "current_git_branch", lambda _: "feature/topic")
    monkeypatch.setattr(standalone_create_merge, "_effective_push_urls",
                        lambda _, **kw: ["https://gitea.example.test/org/app.git"])
    monkeypatch.setattr(standalone_create_merge, "git_push_branch", lambda *a, **kw: {})
    monkeypatch.setattr(cli, "_best_effort_journal_pr_claim", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "_peer_prefix_factory", lambda: lambda: ["source-owner"])
    return driver


def _prepare(monkeypatch: pytest.MonkeyPatch, marker: str) -> None:
    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert argv == ["source-owner", "--project", "app", "attribution-prepare", "--json"]
        assert kwargs["cwd"] == Path.cwd()
        return subprocess.CompletedProcess(argv, 0, json.dumps({
            "version": 1, "attributed": True, "marker": marker,
        }))

    monkeypatch.setattr(create_attribution, "run_observation_command", run)


def test_create_stamps_before_provider_write_and_key_replay(
    checkout: _FakeDriver, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    _prepare(monkeypatch, RAW)
    args = ["create", "--title", "Change", "--body", "Intent", "--key", "example", "--json"]
    assert cli.main(args) == 0
    assert cli.main(args) == 0
    capsys.readouterr()
    monkeypatch.setattr(create_attribution, "run_observation_command", lambda *a, **kw: pytest.fail("restamped"))
    assert cli.main([*args, "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["replayed"] is True
    assert [call["body"] for op, call in checkout.calls if op == "create_pull"] == [f"Intent\n\n{RAW}\n"]


def test_preview_checks_private_source_without_publishing(
    checkout: _FakeDriver, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    def preview_push(*args: Any, dry_run: bool, **kwargs: Any) -> dict[str, Any]:
        assert dry_run
        return {}

    monkeypatch.setattr(standalone_create_merge, "git_push_branch", preview_push)
    _prepare(monkeypatch, RAW)
    args = ["create", "--title", "Change", "--dry-run", "--json"]
    assert cli.main([*args, "--head", "feature/topic"]) == 2
    denied = json.loads(capsys.readouterr().out)
    assert denied["dry_run"] is True and denied["ok"] is False
    assert denied["prerequisites"]["source_attribution_ok"] is False
    assert "managed checkout" in denied["error"]
    assert cli.main(args) == 0
    output = capsys.readouterr().out
    assert json.loads(output)["steps"][0]["prerequisites"]["source_attribution_ok"] is True
    assert RAW not in output
    monkeypatch.setattr(create_attribution, "run_observation_command", lambda *a, **kw: pytest.fail("restamped"))
    assert cli.main([*args, "--no-open"]) == 0
    assert json.loads(capsys.readouterr().out)["steps"][0]["prerequisites"]["source_attribution_ok"] is None
    assert not any(op == "create_pull" for op, _ in checkout.calls)


@pytest.mark.parametrize("marker", [PUBLIC, RAW.replace(HEAD_SHA, "b" * 40), RAW.replace("example", "foreign")])
def test_bad_private_evidence_refuses_before_push(
    checkout: _FakeDriver, monkeypatch: pytest.MonkeyPatch, marker: str,
) -> None:
    _prepare(monkeypatch, marker)
    monkeypatch.setattr(standalone_create_merge, "git_push_branch", lambda *a, **kw: pytest.fail("pushed"))
    assert cli.main(["create", "--title", "Change", "--json"]) == 2
    assert not any(op == "create_pull" for op, _ in checkout.calls)


def test_never_publish_raw_identity_in_codename_mode(
    checkout: _FakeDriver, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "home/.app/config.yaml").write_text("pr:\n  source_attribution: codename\n")
    _prepare(monkeypatch, RAW)
    args = ["create", "--title", "Change", "--json"]
    assert cli.main(args) == 2
    _prepare(monkeypatch, PUBLIC)
    assert cli.main(args) == 0
    assert [call["body"] for op, call in checkout.calls if op == "create_pull"] == [PUBLIC + "\n"]


@pytest.mark.parametrize("args", [
    ["--no-attribution"], ["--head", "unverified"],
    ["--protocol", "gitea", "--api-base", "https://other.example.test"],
    ["--body", "Provided\n\n" + RAW],
])
def test_private_create_rejects_unverifiable_origin_before_push(
    checkout: _FakeDriver, monkeypatch: pytest.MonkeyPatch, args: list[str],
) -> None:
    _prepare(monkeypatch, RAW)
    monkeypatch.setattr(standalone_create_merge, "git_push_branch", lambda *a, **kw: pytest.fail("pushed"))
    assert cli.main(["create", "--title", "Change", "--json", *args]) == 2
    assert not any(op == "create_pull" for op, _ in checkout.calls)


def test_disabled_policy_needs_no_source_peer(checkout: _FakeDriver, tmp_path: Path) -> None:
    (tmp_path / "home/.app/config.yaml").write_text("pr:\n  source_attribution: false\n")
    assert cli.main(["create", "--title", "Change", "--body", "Original", "--json"]) == 0
    assert [call["body"] for op, call in checkout.calls if op == "create_pull"] == ["Original"]


@pytest.mark.parametrize("host,provider", [
    ("github.com", "github"), ("ghe.example.test", "github"), ("forge.example.test", "gitea"),
])
def test_registered_destination_inherits_global_policy(
    checkout: _FakeDriver, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host: str, provider: str,
) -> None:
    home = tmp_path / "home"
    url = f"https://{host}/org/app.git"
    Path(".git/config").write_text(f'[remote "origin"]\nurl = {url}\n')
    (home / ".app/config.yaml").write_text("{}")
    (home / ".agent-worktrees/repos.yaml").write_text(f"repos:\n  app:\n    remote: {url}\n")
    (home / ".agent-worktrees/config.yaml").write_text(
        f"pr:\n  provider: {provider}\n  api_base: https://{host}\n  source_attribution: true\n",
    )
    monkeypatch.setattr(standalone_create_merge, "_effective_push_urls", lambda _, **kw: [url])
    _prepare(monkeypatch, RAW)
    assert cli.main(["create", "--title", "Change", "--json"]) == 0
    assert [call["body"] for op, call in checkout.calls if op == "create_pull"] == [RAW + "\n"]


def test_private_policy_does_not_authorize_public_destination(
    checkout: _FakeDriver, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(checkout, "is_private_repository", lambda *a, **kw: False)
    monkeypatch.setattr(standalone_create_merge, "git_push_branch", lambda *a, **kw: pytest.fail("pushed"))
    assert cli.main(["create", "--title", "Change", "--json"]) == 2


def test_ambiguous_tracking_root_refuses_private_attribution(
    checkout: _FakeDriver, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracking = tmp_path / "home/.app/worktrees"
    (tracking / "foreign.yaml").write_text(json.dumps({
        "worktree_path": str(Path.cwd()), "worktree_id": "foreign", "repo": "app",
    }))
    _prepare(monkeypatch, RAW)
    monkeypatch.setattr(standalone_create_merge, "git_push_branch", lambda *a, **kw: pytest.fail("pushed"))
    assert cli.main(["create", "--title", "Change", "--json"]) == 2
    assert not any(op == "create_pull" for op, _ in checkout.calls)


def test_private_policy_may_come_from_matching_registry_entry(
    checkout: _FakeDriver, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    (home / ".app/config.yaml").write_text("{}")
    (home / ".agent-worktrees/repos.yaml").write_text(
        "repos:\n  app:\n    remote: https://gitea.example.test/org/app.git\n"
        "    pr:\n      source_attribution: true\n",
    )
    _prepare(monkeypatch, RAW)
    assert cli.main(["create", "--title", "Change", "--json"]) == 0
    assert [call["body"] for op, call in checkout.calls if op == "create_pull"] == [RAW + "\n"]


@pytest.mark.parametrize("body", ["```text\nstill open", "<!-- still open", "~~~"])
def test_hidden_opening_marker_refuses_before_push(
    checkout: _FakeDriver, monkeypatch: pytest.MonkeyPatch, body: str,
) -> None:
    _prepare(monkeypatch, RAW)
    monkeypatch.setattr(standalone_create_merge, "git_push_branch", lambda *a, **kw: pytest.fail("pushed"))
    assert cli.main(["create", "--title", "Change", "--body", body, "--json"]) == 2


def test_literal_examples_are_not_real_markers(checkout: _FakeDriver, monkeypatch: pytest.MonkeyPatch) -> None:
    _prepare(monkeypatch, RAW)
    example = f"```md\n{PUBLIC}\n```\n\n> {RAW}"
    assert cli.main(["create", "--title", "Change", "--body", example, "--json"]) == 0
    assert [call["body"] for op, call in checkout.calls if op == "create_pull"] == [example + "\n\n" + RAW + "\n"]


@pytest.mark.parametrize("real", [True, False])
@pytest.mark.parametrize("dry", [True, False])
def test_reuse_requires_an_actual_opening_marker(
    checkout: _FakeDriver, monkeypatch: pytest.MonkeyPatch, real: bool, dry: bool,
) -> None:
    body = f"```\n{RAW}\n```" + (f"\n\n{RAW}" if real else "")
    monkeypatch.setattr(checkout, "get_status", lambda *a, **kw: {"body": body, "headRepository": "org/app"})
    monkeypatch.setattr(standalone_create_merge, "current_git_branch", lambda _: "feat/direct")
    args = ["create", "--title", "Change", "--json"] + (["--dry-run"] if dry else [])
    assert cli.main(args) == (0 if real else 2)
    assert not any(op == "create_pull" for op, _ in checkout.calls)


def test_edit_keeps_only_the_real_source_and_refuses_an_open_literal() -> None:
    example = f"```md\n{PUBLIC}\n```"
    original = f"{example}\n\n{RAW}"
    assert standalone_mutations._preserve_source_marker("Updated", original) == f"Updated\n\n{RAW}\n"
    with pytest.raises(ValueError, match="standalone source"):
        standalone_mutations._preserve_source_marker("<!-- open", original)


@pytest.mark.parametrize("body", [f"Text {RAW}", f"- {RAW}", f"<div>\n{RAW}\n</div>"])
def test_nonstandalone_source_refuses_creation_and_edit(
    checkout: _FakeDriver, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str,
) -> None:
    (tmp_path / "home/.app/config.yaml").write_text("pr:\n  source_attribution: codename\n")
    _prepare(monkeypatch, PUBLIC)
    monkeypatch.setattr(standalone_create_merge, "git_push_branch", lambda *a, **kw: pytest.fail("pushed"))
    assert cli.main(["create", "--title", "Change", "--body", body, "--json"]) == 2
    with pytest.raises(ValueError, match="standalone source"):
        standalone_mutations._preserve_source_marker("Updated", body)
    with pytest.raises(ValueError, match="standalone source"):
        standalone_mutations._preserve_source_marker(body, "No marker")
