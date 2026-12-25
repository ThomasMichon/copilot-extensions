"""Hermetic recovery CLI and Gitea optimistic-write contract."""

from __future__ import annotations

import copy
import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests import __main__ as cli
from agent_pull_requests import attribution_recovery as recovery
from agent_pull_requests import protocol_gitea
from agent_pull_requests.native_command import run_observation_command
from agent_pull_requests.protocol_base import ProtocolError, ResolvedToken

_REPO = "example/app"
_FORGE = "https://forge.example.test"
_URL = f"{_FORGE}/{_REPO}/pulls/7"
_OPENING = "a" * 40
_HEAD = "b" * 40
_BASE = "c" * 40
_BODY = "Original body  \r\n\r\n"
_MARKER = f"<!-- agent-worktrees:source worktree=fixture machine=worker head={_OPENING} -->"
_ACTOR = {"id": 29, "login": "fixture-user", "is_admin": False}
_CHECKER = f"""\
import json
import os
from pathlib import Path

assert 'FIXTURE_SENSITIVE' not in os.environ
pr = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_bytes())['pull_request']
assert pr['head']['sha'] == {_HEAD!r}
assert pr['body'].startswith({_BODY!r})
assert pr['body'].splitlines().count({_MARKER!r}) == 1
"""
_ARGS = [
    "attribution", "recover", "--repo", _REPO, "--number", "7", "--worktree", "fixture",
    "--checker", "check.py",
]


@dataclass
class Forge:
    record_path: Path
    checker: Path
    event_path: Path
    pull: dict[str, Any]
    record: dict[str, Any]
    writes: list[dict[str, Any]] = field(default_factory=list)
    version: str = "28.3.0"
    private: bool = True
    race: bool = False
    lose_response: bool = False
    checker_bytes: str = _CHECKER

    def http(
        self, method: str, url: str, *, headers: dict[str, str], json_body: dict[str, Any] | None = None,
    ) -> tuple[int, object, dict[str, str]]:
        assert url.startswith(f"{_FORGE}/api/v1/")
        assert headers["Authorization"] == "token synthetic-fixture"
        path = url.removeprefix(f"{_FORGE}/api/v1")
        if method == "PATCH":
            assert path == f"/repos/{_REPO}/pulls/7" and json_body is not None
            assert set(json_body) == {"body", "content_version"}
            self.writes.append(json_body)
            if self.race:
                self.pull["body"] = "Concurrent edit"
                self.pull["content_version"] += 1
            if json_body["content_version"] != self.pull["content_version"]:
                return 409, {"message": "synthetic-sensitive-error"}, {}
            self.pull.update(body=json_body["body"], content_version=json_body["content_version"] + 1)
            if self.lose_response:
                raise ProtocolError("synthetic-sensitive-error")
            return 201, copy.deepcopy(self.pull), {}
        assert method == "GET"
        if path == "/version":
            return 200, {"version": self.version}, {}
        if path == "/user":
            return 200, _ACTOR, {}
        if path == f"/repos/{_REPO}":
            return 200, {"id": 11, "full_name": _REPO, "private": self.private}, {}
        assert path == f"/repos/{_REPO}/pulls/7"
        return 200, copy.deepcopy(self.pull), {}

    def save_record(self) -> None:
        self.record_path.write_text(json.dumps(self.record), encoding="utf-8")

    def save_opened_event(self, sha: str = _OPENING, action: str = "opened") -> None:
        opening = copy.deepcopy(self.pull)
        opening["head"]["sha"] = sha
        self.event_path.write_text(json.dumps({
            "action": action, "repository": {"id": 11}, "pull_request": opening,
        }), encoding="utf-8")


@pytest.fixture
def forge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Forge:
    home = tmp_path / "home"
    for key in ("HOME", "USERPROFILE", "AGENT_HOME"):
        monkeypatch.setenv(key, str(home))
    for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "TMP", "TEMP", "TMPDIR"):
        directory = tmp_path / key
        directory.mkdir()
        monkeypatch.setenv(key, str(directory))
    for key in ("COPILOT_EXTENSIONS_CONTEXT", "COPILOT_EXTENSIONS_DURABLE_HOME", "AGENT_PULL_REQUESTS_PROJECT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("FIXTURE_SENSITIVE", "synthetic-sensitive-error")
    (home / ".agent-worktrees").mkdir(parents=True)
    monkeypatch.setenv("AGENT_WORKTREES_HOME", str(home / ".agent-worktrees"))
    (home / ".agent-worktrees/repos.yaml").write_text(
        f"repos:\n  app:\n    remote: {_FORGE}/{_REPO}.git\n", encoding="utf-8",
    )
    (home / ".app/worktrees").mkdir(parents=True)
    (home / ".app/config.yaml").write_text(
        f"pr:\n  enabled: true\n  provider: gitea\n  api_base: {_FORGE}\n  source_attribution: true\n",
        encoding="utf-8",
    )
    root = tmp_path / "checkout"
    (root / ".git").mkdir(parents=True)
    (root / ".git/config").write_text(f'[remote "origin"]\nurl = {_FORGE}/{_REPO}.git\n', encoding="utf-8")
    monkeypatch.chdir(root)
    instance = Forge(
        home / ".app/worktrees/fixture.yaml", root / "check.py", tmp_path / "opened.json",
        {
            "number": 7, "id": 42, "user": _ACTOR, "merged": False, "state": "open",
            "title": "Original title", "created_at": "2026-03-01T10:00:00Z", "html_url": _URL,
            "body": _BODY, "content_version": 2,
            "head": {"ref": "topic", "sha": _HEAD, "repo": {"id": 11}},
            "base": {"ref": "main", "sha": _BASE, "repo": {"id": 11}},
        },
        {
            "worktree_id": "fixture", "worktree_path": str(root), "repo": "app",
            "resources": [{"kind": "pr", "state": "active", "ref": _URL}],
            "prs": [{"repo": _REPO, "number": 7, "url": _URL, "branch": "topic",
                     "state": "open", "provider": "gitea", "head_sha": _HEAD}],
        },
    )
    instance.checker.write_bytes(_CHECKER.encode("utf-8"))
    instance.save_record()
    instance.save_opened_event()
    monkeypatch.setattr(protocol_gitea, "http_json_request", instance.http)
    monkeypatch.setattr(protocol_gitea, "resolve_driver_token", lambda config: ResolvedToken("synthetic-fixture"))
    monkeypatch.setattr(
        protocol_gitea.GiteaProtocolDriver, "get_file",
        lambda *a, **k: {"content": instance.checker_bytes},
    )
    monkeypatch.setattr(recovery, "resolve_worktrees_prefix", lambda *a, **k: ["fixture-worktrees"])
    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[0] == "fixture-worktrees":
            assert argv[1:] == ["--project", "app", "attribution-prepare", "--json",
                                "--recovery-opening-head", _OPENING]
            return subprocess.CompletedProcess(argv, 0, json.dumps({
                "version": 1, "attributed": True, "marker": _MARKER,
            }))
        return run_observation_command(argv, **kwargs)

    monkeypatch.setattr(recovery, "run_observation_command", run)
    return instance


def test_dry_run_and_confirm_append_only_and_audit(
    forge: Forge, capsys: pytest.CaptureFixture[str],
) -> None:
    args = [*_ARGS, "--opening-event", str(forge.event_path)]
    assert cli.main([*args, "--dry-run"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["opening_head"] == _OPENING and preview["applied"] is False
    assert preview["proof"] == "retained-opened-event" and forge.writes == []
    assert cli.main([*args, "--confirm", "--expected-revision", str(preview["expected_revision"])]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["applied"] is True and receipt["content_version"] == 3
    assert receipt["actor"] == _ACTOR["login"]
    assert forge.pull["body"].startswith(f"{_BODY}\n\n{_MARKER}\n\n")
    assert receipt["proof_fingerprint"] in forge.pull["body"]
    assert receipt["at"] in forge.pull["body"] and _ACTOR["login"] in forge.pull["body"]
    assert forge.pull["title"] == "Original title" and forge.pull["head"]["sha"] == _HEAD
    assert cli.main([*args, "--confirm", "--expected-revision", "3"]) == 2
    assert len(forge.writes) == 1


@pytest.mark.parametrize("behavior", ["race", "lose_response"])
def test_write_does_not_retry_or_echo_provider_content(
    forge: Forge, capsys: pytest.CaptureFixture[str], behavior: str,
) -> None:
    setattr(forge, behavior, True)
    assert cli.main([*_ARGS, "--opening-event", str(forge.event_path), "--confirm", "--expected-revision", "2"]) == 2
    error = capsys.readouterr().err
    assert "synthetic-sensitive-error" not in error
    assert len(forge.writes) == 1
    if behavior == "race":
        assert "revision changed" in error
        assert forge.pull["body"] == "Concurrent edit"
    else:
        assert "inspect the PR" in error
        assert _MARKER in forge.pull["body"]


@pytest.mark.parametrize("reason", [
    "no_claim", "no_opening", "wrong_action", "ambiguous", "older", "public", "checker", "untrusted_checker",
    "no_revision", "different_author",
])
def test_refusals_do_not_write(
    forge: Forge, capsys: pytest.CaptureFixture[str], reason: str,
) -> None:
    args = [*_ARGS, "--confirm", "--expected-revision", "2"]
    if reason != "no_opening":
        args += ["--opening-event", str(forge.event_path)]
    if reason == "no_claim":
        forge.record["resources"] = []
    elif reason == "wrong_action":
        forge.save_opened_event(action="synchronized")
    elif reason == "ambiguous":
        forge.record["prs"][0]["creation"] = {
            "unattributed_opening_head": _HEAD, "unattributed_opening_number": "7",
            "unattributed_opening_url": _URL,
        }
    elif reason == "older":
        forge.version = "28.2.0"
    elif reason == "public":
        forge.private = False
    elif reason == "checker":
        script = "raise SystemExit(1)\n"
        forge.checker.write_bytes(script.encode())
        forge.checker_bytes = script
    elif reason == "untrusted_checker":
        forge.checker.write_bytes(b"raise SystemExit(0)\n")
    elif reason == "no_revision":
        del forge.pull["content_version"]
    elif reason == "different_author":
        forge.pull["user"] = {**_ACTOR, "id": 31}
    forge.save_record()
    assert cli.main(args) == 2
    assert forge.writes == []
    assert json.loads(capsys.readouterr().err)["error"]


def test_closed_circuit_managed_creation_receipt_can_supply_opening_head(
    forge: Forge, capsys: pytest.CaptureFixture[str],
) -> None:
    forge.record["prs"][0]["creation"] = {
        "unattributed_opening_head": _OPENING, "unattributed_opening_number": "7",
        "unattributed_opening_url": _URL,
    }
    forge.save_record()
    assert cli.main(_ARGS) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["opening_head"] == _OPENING and result["proof"] == "worktrees-creation"
    assert not forge.writes


def test_github_refuses_before_resolving_authentication(
    forge: Forge, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_pull_requests.repo_config import ResolvedRepoConfig

    monkeypatch.setattr(recovery, "resolve_pr_target",
                        lambda *a, **k: (_REPO, 7, ResolvedRepoConfig(_REPO, "github", "author")))
    monkeypatch.setattr(protocol_gitea, "resolve_driver_token", lambda *a: pytest.fail("unexpected auth"))
    assert cli.main([*_ARGS, "--confirm", "--expected-revision", "2"]) == 2
    assert "no supported atomic PR description update" in capsys.readouterr().err
    assert not forge.writes


@pytest.mark.parametrize("existing", [False, True])
def test_original_worktrees_create_result_is_not_a_later_reuse(
    forge: Forge, capsys: pytest.CaptureFixture[str], existing: bool,
) -> None:
    forge.event_path.write_text(json.dumps({
        "success": True, "pr_opened": True, "pr_existing": existing, "provider": "gitea",
        "repo": _REPO, "number": 7, "worktree_id": "fixture",
        "url": _URL, "branch": "topic", "head_sha": _OPENING,
    }), encoding="utf-8")
    status = cli.main([*_ARGS, "--creation-receipt", str(forge.event_path)])
    output = capsys.readouterr()
    if existing:
        assert status == 2 and "does not prove the original open" in output.err
    else:
        assert status == 0 and json.loads(output.out)["proof"] == "retained-worktrees-create"
    assert not forge.writes
