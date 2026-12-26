"""Hermetic recovery CLI and Gitea optimistic-write contract."""

from __future__ import annotations

import copy
import hashlib
from textwrap import indent
import json
import sqlite3
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests import __main__ as cli
from agent_pull_requests import attribution_recovery as recovery
from agent_pull_requests import attribution_recovery_ci
from agent_pull_requests import attribution_recovery_status
from agent_pull_requests import protocol_gitea
from agent_pull_requests import repo_config
from agent_pull_requests.attribution_recovery_proof import RecoveryRefusal
from agent_pull_requests.attribution_recovery_proof import url_key
from agent_pull_requests.native_command import run_observation_command
from agent_pull_requests.scoped_config_git import bind_config_git
from agent_pull_requests.protocol_base import ProtocolError, ResolvedToken

_REPO = "example/app"
_FORGE = "https://forge.example.test"
_URL = f"{_FORGE}/{_REPO}/pulls/7"
_OPENING = "a" * 40
_HEAD = "b" * 40
_BASE = "c" * 40
_BODY = "Original body  \r\n\r\n"
_MARKER = f"<!-- agent-worktrees:source worktree=fixture machine=worker head={_OPENING} -->"
_ACTOR = {"id": 29, "login": "fixture-user", "is_admin": False, "email": "private@example.invalid"}
_WORKFLOW = ".gitea/workflows/metadata.yml"
_CONTEXT = "checks/metadata"
_WORKFLOW_CONTENT = f"""\
on:
  pull_request:
    types: [opened, edited]
jobs:
  metadata:
    runs-on: ubuntu-latest
    env:
      GIT_HOST: forge.example.test
      REPO: ${{{{ github.repository }}}}
      BASE_SHA: ${{{{ github.event.pull_request.base.sha }}}}
      HEAD_SHA: ${{{{ github.event.pull_request.head.sha }}}}
      GH_TOKEN: ${{{{ github.token }}}}
    steps:
      - shell: bash
        run: |
          set -euo pipefail
          WORK="$(mktemp -d)"
          git clone --filter=tree:0 --no-checkout --single-branch --no-tags --branch main \\
            "https://x-access-token:${{GH_TOKEN}}@${{GIT_HOST}}/${{REPO}}.git" "$WORK"
          cd "$WORK"
          git fetch --filter=tree:0 --no-tags origin "$BASE_SHA" "$HEAD_SHA"
          git checkout --detach "$HEAD_SHA"
          test "$(git rev-parse HEAD)" = "$HEAD_SHA"
          PYTHON=python3
          post_status() {{
            local state="$1" description="$2"
            curl -fsS -X POST \\
              "https://${{GIT_HOST}}/api/v1/repos/${{REPO}}/statuses/${{HEAD_SHA}}" \\
              -H "Authorization: token ${{GH_TOKEN}}" \\
              -H "Content-Type: application/json" \\
              -d "$(printf '{{"state":"%s","context":"{_CONTEXT}","description":"%s"}}' "$state" "$description")"
          }}
          if ! "$PYTHON" -I check.py; then
            post_status "failure" "Required checker failed"
            exit 1
          fi
          post_status "success" "Required checker passed"
"""
_CHECKER = f"""\
import json
import os
from pathlib import Path

assert 'FIXTURE_SENSITIVE' not in os.environ
event = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_bytes())
assert event['action'] == 'edited' and event['number'] == 7
assert event['repository']['id'] == 11 and event['sender']['id'] == 29
assert event['repository']['permissions'] == {{'admin': False, 'push': False, 'pull': False}}
assert event['sender']['email'] == '' and event['sender']['is_admin'] is False
pr = event['pull_request']
for side in ('head', 'base'):
    assert pr[side]['repo']['permissions'] == {{'admin': False, 'push': False, 'pull': False}}
assert pr['title'] == 'Original title' and pr['content_version'] == 3
assert pr['head']['sha'] == {_HEAD!r}
assert pr['body'].startswith({_BODY!r})
assert pr['body'].splitlines().count({_MARKER!r}) == 1
"""
_ARGS = [
    "attribution", "recover", "--repo", _REPO, "--number", "7", "--worktree", "fixture",
    "--checker", "check.py", "--checker-workflow", _WORKFLOW, "--required-check", _CONTEXT,
    "--checker-image", "sha256:" + "d" * 64,
]


def _correlating_workflow() -> str:
    setup = '            local state="$1" description="$2"\n'
    return _WORKFLOW_CONTENT.replace(
        setup, setup + indent(attribution_recovery_ci._CORRELATION_EXTRACT, " " * 10)
        + '            if [ -n "$edit" ]; then description="attribution-recovery:$edit"; fi\n',
    )


def test_installation_mount_case_is_not_folded_like_repository_names() -> None:
    assert url_key("https://FORGE.test/Git/Owner/App/pulls/7") == url_key("https://forge.test/Git/owner/app/pulls/7")
    assert url_key("https://forge.test/Git/owner/app/pulls/7") != url_key("https://forge.test/git/owner/app/pulls/7")


@dataclass
class Forge:
    record_path: Path
    event_path: Path
    pull: dict[str, Any]
    record: dict[str, Any]
    writes: list[dict[str, Any]] = field(default_factory=list)
    invalidations: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    version: str = "28.3.0"
    private: bool = True
    race: bool = False
    lose_response: bool = False
    checker_bytes: str = _CHECKER
    workflow_bytes: str = _WORKFLOW_CONTENT
    status_check_required: bool = True
    plaintext_at_open: bool = True
    modified_checker_on_head: bool = False
    object_type: str = "file"
    edit_title_during_preflight: bool = False
    remove_label_during_preflight: bool = False
    change_head_on_final_marker: bool = False
    change_visibility_on_final_marker: bool = False
    release_claim_on_final_marker: bool = False
    release_claim_on_final_pull_read: bool = False
    change_opening_machine_on_final_pull_read: bool = False
    rewrite_opening_evidence_on_final_marker: bool = False
    marker_reads: int = 0
    actions_enabled: bool = True
    workflow_state: str = "active"
    observed_status: str = "success"
    observed_reads: int = 0
    observed_pending_first: bool = False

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
            return 200, {"id": 11, "full_name": _REPO, "private": self.private,
                         "has_actions": self.actions_enabled, "permissions": {"push": True}}, {}
        if path == f"/repos/{_REPO}/actions/workflows/metadata.yml":
            return 200, {"state": self.workflow_state, "path": _WORKFLOW}, {}
        if path == f"/repos/{_REPO}/branches/main":
            return 200, {"name": "main", "commit": {"id": _BASE}, "protected": True,
                         "user_can_push": False,
                         "enable_status_check": self.status_check_required, "status_check_contexts": [_CONTEXT]}, {}
        assert path == f"/repos/{_REPO}/pulls/7"
        if self.release_claim_on_final_pull_read and self.marker_reads == 2:
            self.record["resources"] = []
            self.save_record()
        if self.change_opening_machine_on_final_pull_read and self.marker_reads == 2:
            self.record["prs"][0]["creation"]["opening_machine"] = "renamed-worker"
            self.save_record()
        return 200, copy.deepcopy(self.pull), {}

    def status_http(self, url: str, headers: dict[str, str], deadline: float) -> dict[str, Any]:
        assert self.writes, "observation follows the confirmed edit"
        self.observed_reads += 1
        path = url.removeprefix(f"{_FORGE}/api/v1/repos/{_REPO}")
        target = f"{_FORGE}/{_REPO}/actions/runs/9"
        body = self.pull["body"]
        edit = body.split(" edit=", 1)[1].split(" ", 1)[0]
        if path.startswith("/commits/"):
            state = "failure" if self.observed_status == "failure" else "success"
            if self.observed_pending_first and self.observed_reads == 1:
                state = "pending"
            status_row = {
                "id": 7, "context": _CONTEXT, "status": state, "target_url": target,
                "creator": None if self.observed_status == "creator_missing" else {"id": -2, "login": "gitea-actions"},
                "description": {
                    "stale": "old green status", "title_only": "attribution-recovery:" + edit,
                    "wrong_previous": "attribution-recovery:" + edit + ":" + "0" * 64,
                }.get(self.observed_status, "attribution-recovery:" + edit + ":" + hashlib.sha256(_BODY.encode()).hexdigest()),
            }
            return {"sha": _HEAD, "repository": {"id": 11},
                    "statuses": [status_row, status_row] if self.observed_status == "duplicate" else [status_row]}
        if path == "/actions/runs/9":
            return {
                "id": "9" if self.observed_status == "malformed_run" else 9,
                "html_url": target, "run_number": 47, "run_attempt": 1, "event": "pull_request",
                "head_sha": _HEAD, "repository": {"id": 11}, "path": "metadata.yml@refs/pull/7/head",
                "status": "completed", "conclusion": "failure" if self.observed_status == "failure" else "success",
                "pull_requests": [{"id": 42, "number": 8 if self.observed_status == "foreign" else 7,
                                   "head": {"sha": _HEAD}}],
            }
        _, body, _ = self.http("GET", url, headers=headers)
        assert isinstance(body, dict)
        return body

    def save_record(self) -> None:
        self.record_path.write_text(json.dumps(self.record), encoding="utf-8")

    def save_opened_event(self, sha: str = _OPENING, action: str = "opened") -> None:
        opening = copy.deepcopy(self.pull)
        opening["head"]["sha"] = sha
        self.event_path.write_text(json.dumps({
            "action": action, "number": 7, "repository": {"id": 11}, "pull_request": opening,
        }), encoding="utf-8")

    def file(self, path: str, ref: str) -> str:
        if path == _WORKFLOW:
            return self.workflow_bytes
        assert path == "check.py"
        if ref == _HEAD and self.modified_checker_on_head:
            return "raise SystemExit(0)\n"
        return self.checker_bytes

    def raw(self, method: str, url: str, **kwargs: Any) -> tuple[int, bytes, dict[str, str]]:
        assert method == "GET"
        path, ref = url.removeprefix(f"{_FORGE}/api/v1/repos/{_REPO}/raw/").split("?ref=")
        assert ref in (_BASE, _HEAD)
        headers = {"x-gitea-object-type": self.object_type} if self.object_type else {}
        return 200, self.file(path, ref).encode(), headers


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
        home / ".app/worktrees/fixture.yaml", tmp_path / "opened.json",
        {
            "number": 7, "id": 42, "user": _ACTOR, "merged": False, "state": "open",
            "title": "Original title", "created_at": "2026-03-01T10:00:00Z", "html_url": _URL,
            "body": _BODY, "content_version": 2,
            "head": {"ref": "topic", "sha": _HEAD, "repo": {"id": 11, "private": True, "permissions": {"push": True}}},
            "base": {"ref": "main", "sha": _BASE, "repo": {"id": 11, "private": True, "permissions": {"push": True}}},
        },
        {
            "worktree_id": "fixture", "worktree_path": str(root), "repo": "app",
            "resources": [{"kind": "pr", "ref": _URL, "created_at": "2026-03-01T10:00:00Z"}],
            "prs": [{"repo": _REPO, "number": 7, "url": _URL, "branch": "topic",
                     "state": "open", "provider": "gitea", "head_sha": _HEAD,
                     "attribution_mode": "true", "attribution_explicit": True}],
        },
    )
    instance.save_record()
    instance.save_opened_event()
    monkeypatch.setattr(protocol_gitea, "http_json_request", instance.http)
    def watch(kind: str, payload: dict[str, Any], **kwargs: object) -> dict[str, object]:
        instance.invalidations.append((kind, payload))
        return {"ok": True}

    monkeypatch.setattr(cli, "_watch_request", watch)
    monkeypatch.setattr(protocol_gitea, "resolve_driver_token", lambda config: ResolvedToken("synthetic-fixture"))
    monkeypatch.setattr(attribution_recovery_ci, "http_request", instance.raw)
    monkeypatch.setattr(attribution_recovery_status, "read_json", instance.status_http)
    peer = tmp_path / "installed" / "fixture-worktrees"
    monkeypatch.setattr(recovery, "resolve_worktrees_prefix", lambda *a, **k: [str(peer)])
    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[0] == str(peer):
            assert Path(kwargs["env"]["AGENT_GIT_EXECUTABLE"]).is_absolute()
            assert kwargs["env"]["NoDefaultCurrentDirectoryInExePath"] == "1"
            assert argv[1:11] == ["--project", "app", "attribution-prepare", "--json",
                                "--recovery-opening-head", _OPENING, "--recovery-number", "7",
                                "--recovery-repo", _REPO]
            instance.marker_reads += 1
            if instance.change_head_on_final_marker and instance.marker_reads == 2:
                instance.pull["head"]["sha"] = "d" * 40
            if instance.change_visibility_on_final_marker and instance.marker_reads == 2:
                instance.pull["base"]["repo"]["private"] = False
            if instance.release_claim_on_final_marker and instance.marker_reads == 2:
                instance.record["resources"] = []
                instance.save_record()
            if instance.rewrite_opening_evidence_on_final_marker and instance.marker_reads == 2:
                instance.event_path.write_bytes(instance.event_path.read_bytes() + b"\n")
            return subprocess.CompletedProcess(argv, 0, json.dumps({
                "version": 1, "attributed": True, "marker": _MARKER,
                "opening_plaintext": instance.plaintext_at_open,
            }))
        return run_observation_command(argv, **kwargs)

    def fake_sandbox(
        image: str, code: bytes, event: dict[str, Any], *,
        source_root: Path, head: str, base: str, host: str, checker_path: Path, state_root: Path,
    ) -> str:
        assert image == "sha256:" + "d" * 64
        assert source_root == Path.cwd() and head == _HEAD and checker_path == Path("check.py")
        assert base == _BASE and host == "forge.example.test"
        assert state_root.is_relative_to(tmp_path)
        checker_path, event_path = tmp_path / "checker.py", tmp_path / "checker-event.json"
        checker_path.write_bytes(code)
        event_path.write_text(json.dumps(event), encoding="utf-8")
        result = run_observation_command(
            [sys.executable, "-I", str(checker_path)], timeout=15, cwd=tmp_path,
            env={"HOME": str(home), "GITHUB_EVENT_PATH": str(event_path)}, max_stdout_bytes=8192,
        )
        if result.returncode:
            raise RecoveryRefusal("The required CI attribution checker rejected the proposed description")
        if instance.edit_title_during_preflight:
            instance.pull["title"] = "Concurrent title"
        if instance.remove_label_during_preflight:
            instance.pull["labels"] = []
        return hashlib.sha256(code).hexdigest()

    monkeypatch.setattr(recovery, "run_observation_command", run)
    monkeypatch.setattr(recovery, "check_isolated", fake_sandbox)
    return instance


def test_dry_run_and_confirm_append_only_and_audit(
    forge: Forge, capsys: pytest.CaptureFixture[str],
) -> None:
    forge.workflow_bytes = _correlating_workflow()
    args = [*_ARGS, "--opening-event", str(forge.event_path)]
    assert cli.main([*args, "--dry-run"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["opening_head"] == _OPENING and preview["applied"] is False
    assert preview["proof"] == "retained-opened-event" and forge.writes == []
    confirmed = [*args, "--confirm", "--expected-revision", str(preview["expected_revision"]),
                 "--confirmation", preview["confirmation"], "--preview-at", preview["at"], "--status-timeout", "3"]
    forge.observed_pending_first = True
    assert cli.main(confirmed) == 3
    captured = capsys.readouterr()
    receipt = json.loads(captured.out)
    assert json.loads(captured.err)["required_status"]["state"] == "pending"
    assert forge.observed_reads >= 5
    assert receipt["applied"] is True and receipt["content_version"] == 3
    assert receipt["required_status"]["state"] == "unverified"
    assert "does not authenticate their publishing-job link" in receipt["required_status"]["reason"]
    assert receipt["at"] == preview["at"] and receipt["confirmation"] == preview["confirmation"]
    assert receipt["cache_invalidation"] == "best_effort"
    assert forge.invalidations == [("pr_cache_invalidate", {
        "repo": _REPO, "number": 7, "protocol": "gitea", "api_base": _FORGE,
    })]
    assert receipt["actor"] == _ACTOR["login"]
    assert forge.pull["body"].startswith(f"{_BODY}\n\n{_MARKER}\n\n")
    assert receipt["proof_fingerprint"] in forge.pull["body"]
    assert receipt["at"] in forge.pull["body"] and _ACTOR["login"] in forge.pull["body"]
    assert forge.pull["title"] == "Original title" and forge.pull["head"]["sha"] == _HEAD
    assert cli.main(confirmed) == 2
    assert len(forge.writes) == 1


def test_confirmed_receipt_precedes_interruptible_cache_work(
    forge: Forge, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    args = [*_ARGS, "--opening-event", str(forge.event_path)]
    assert cli.main(args) == 0
    preview = json.loads(capsys.readouterr().out)

    def interrupt(*args: object, **kwargs: object) -> None:
        receipt = json.loads(capsys.readouterr().err)
        assert receipt["applied"] is True and receipt["content_version"] == 3
        assert receipt["cache_invalidation"] == "not_attempted"
        assert receipt["required_status"]["state"] == "pending"
        raise KeyboardInterrupt

    monkeypatch.setattr(recovery, "invalidate_pr_state_cache", interrupt)
    confirm = [*args, "--confirm", "--expected-revision", "2",
               "--confirmation", preview["confirmation"], "--preview-at", preview["at"]]
    assert cli.main(confirm) == 3
    result = json.loads(capsys.readouterr().out)
    assert result["applied"] is True and result["cache_invalidation"] == "interrupted"
    assert result["required_status"]["state"] == "unverified"
    assert forge.observed_reads == 0 and len(forge.writes) == 1
    assert cli.main(confirm) == 2 and len(forge.writes) == 1


@pytest.mark.parametrize("mode", ["--dry-run", "--confirm"])
def test_composed_description_mention_refuses_before_checker(
    forge: Forge, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str,
) -> None:
    forge.pull["body"] += "@copilot"
    monkeypatch.setattr(recovery, "check_isolated", lambda *a, **k: pytest.fail("checker ran"))
    args = [*_ARGS, "--opening-event", str(forge.event_path), mode]
    if mode == "--confirm":
        args += ["--expected-revision", "2", "--confirmation", "fixture", "--preview-at", "2026-03-01T10:00:00+00:00"]
    assert cli.main(args) == 2
    assert "containing '@copilot'" in capsys.readouterr().err
    assert forge.writes == []


@pytest.mark.parametrize("change", ["before_confirm", "during_checker"])
def test_checker_visible_label_drift_refuses_without_revision_change(
    forge: Forge, capsys: pytest.CaptureFixture[str], change: str,
) -> None:
    forge.pull["labels"] = [{"id": 1, "name": "required-label"}]
    if change == "during_checker":
        forge.checker_bytes += "assert any(label['name'] == 'required-label' for label in pr['labels'])\n"
    args = [*_ARGS, "--opening-event", str(forge.event_path)]
    assert cli.main(args) == 0
    preview = json.loads(capsys.readouterr().out)
    if change == "during_checker":
        forge.remove_label_during_preflight = True
    else:
        forge.pull["labels"] = []
    confirm = [*args, "--confirm", "--expected-revision", "2",
               "--confirmation", preview["confirmation"], "--preview-at", preview["at"]]
    assert cli.main(confirm) == 2
    reason = "Checker-visible event changed" if change == "during_checker" else "differs from preview"
    assert reason in capsys.readouterr().err
    assert forge.pull["content_version"] == 2 and not forge.writes


@pytest.mark.parametrize("target_field,run_url", [(True, False), (False, True), (True, True)])
def test_status_target_format_and_run_url_argument_must_match(
    forge: Forge, capsys: pytest.CaptureFixture[str], target_field: bool, run_url: bool,
) -> None:
    workflow = _WORKFLOW_CONTENT.replace(
        "    steps:", "      RUN_URL: ${{ github.server_url }}${{ github.repository }}/actions/runs/${{ github.run_id }}\n"
        "    steps:",
    )
    if target_field:
        workflow = workflow.replace('"description":"%s"}', '"description":"%s","target_url":"%s"}')
    if run_url:
        workflow = workflow.replace('"$state" "$description")', '"$state" "$description" "$RUN_URL")')
    forge.workflow_bytes = workflow
    status = cli.main([*_ARGS, "--opening-event", str(forge.event_path)])
    if target_field and run_url:
        assert status == 0
    else:
        assert status == 2
        assert "unique isolated Python failure gate" in capsys.readouterr().err
    assert forge.writes == []


@pytest.mark.parametrize("status", [
    "stale", "foreign", "failure", "title_only", "creator_missing", "wrong_previous", "duplicate", "malformed_run",
])
def test_confirmed_write_never_trusts_unbound_ci_or_replays(
    forge: Forge, capsys: pytest.CaptureFixture[str], status: str,
) -> None:
    if status == "failure":
        forge.workflow_bytes = _correlating_workflow()
    args = [*_ARGS, "--opening-event", str(forge.event_path)]
    assert cli.main(args) == 0
    preview = json.loads(capsys.readouterr().out)
    forge.observed_status = status
    confirm = [*args, "--confirm", "--expected-revision", "2", "--status-timeout", "1",
               "--confirmation", preview["confirmation"], "--preview-at", preview["at"]]
    assert cli.main(confirm) == 3
    captured = capsys.readouterr()
    assert json.loads(captured.err)["required_status"]["state"] == "pending"
    result = json.loads(captured.out)
    assert result["applied"] is True and result["required_status"]["state"] == "unverified"
    assert ("publishing-job link" in result["required_status"]["reason"]) is (status == "failure")
    assert cli.main(confirm) == 2 and len(forge.writes) == 1


def test_requesting_pre_edit_scheduling_proof_refuses_before_provider_access(
    forge: Forge, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(protocol_gitea, "resolve_driver_token", lambda *a: pytest.fail("provider accessed"))
    assert cli.main([*_ARGS, "--require-scheduling-proof"]) == 2
    assert "effective Actions permissions and skip policy unavailable" in capsys.readouterr().err
    assert not forge.writes and forge.observed_reads == 0


@pytest.mark.parametrize("opening,claimed_by,expected", [
    ("absent", "fixture", "completed-create-ledger"),
    ("missing", "fixture", "marker was absent"),
    ("removed", "fixture", "already contains source attribution"),
    ("absent", "other", "does not identify this original, owned PR open"),
])
def test_completed_create_ledger_requires_independent_absence_even_at_revision_zero(
    forge: Forge, capsys: pytest.CaptureFixture[str], opening: str, claimed_by: str, expected: str,
) -> None:
    ledger = forge.event_path.with_name("idempotency.sqlite3")
    with sqlite3.connect(ledger) as db:
        db.execute("CREATE TABLE mutation_receipts (scope TEXT, idem_key TEXT, state TEXT, response_json TEXT)")
        db.execute(
            "INSERT INTO mutation_receipts VALUES (?, ?, ?, ?)",
            (f"create:gitea:{_FORGE}:{_REPO}", "original-create", "completed", json.dumps({
                "created": True, "pr_opened": True, "reused": False, "repo": _REPO,
                "provider": "gitea", "head": "topic", "head_sha": _OPENING,
                "url": _URL, "number": 7, "claimed_by": claimed_by,
            })),
        )
    before = ledger.read_bytes()
    forge.pull["content_version"] = 0
    args = [*_ARGS, "--creation-ledger", str(ledger), "--creation-key", "original-create"]
    if opening != "missing":
        args += ["--opening-event", str(forge.event_path)]
    if opening == "removed":
        event = json.loads(forge.event_path.read_bytes())
        event["pull_request"]["body"] = _BODY + _MARKER + "\n"
        forge.event_path.write_text(json.dumps(event), encoding="utf-8")
    if opening == "absent" and claimed_by == "fixture":
        forge.checker_bytes = forge.checker_bytes.replace("content_version'] == 3", "content_version'] == 1")
        assert cli.main(args) == 0
        preview = json.loads(capsys.readouterr().out)
        assert preview["proof"] == expected and preview["opening_head"] == _OPENING
        del forge.record["prs"][0]["attribution_mode"]
        forge.save_record()
        assert cli.main(args) == 2
        assert "frozen attribution policy" in capsys.readouterr().err
    else:
        assert cli.main(args) == 2
        assert expected in capsys.readouterr().err
    assert ledger.read_bytes() == before and not forge.writes


@pytest.mark.parametrize("behavior", ["race", "lose_response"])
def test_write_does_not_retry_or_echo_provider_content(
    forge: Forge, capsys: pytest.CaptureFixture[str], behavior: str,
) -> None:
    args = [*_ARGS, "--opening-event", str(forge.event_path), "--expected-revision", "2"]
    assert cli.main(args) == 0
    preview = json.loads(capsys.readouterr().out)
    setattr(forge, behavior, True)
    assert cli.main([*args, "--confirm", "--confirmation", preview["confirmation"], "--preview-at", preview["at"]]) == 2
    error = capsys.readouterr().err
    assert "synthetic-sensitive-error" not in error
    assert len(forge.writes) == 1
    if behavior == "race":
        assert "revision changed" in error
        assert forge.pull["body"] == "Concurrent edit"
    else:
        assert "inspect the PR" in error
        assert _MARKER in forge.pull["body"]


@pytest.mark.parametrize("reason,detail", [
    ("no_claim", "unique active PR claim"), ("no_opening", "marker was absent"),
    ("other_claim", "unique active PR claim"), ("duplicate_claim", "unique active PR claim"),
    ("wrong_action", "does not match this PR's identity"), ("ambiguous", "opening head is ambiguous"),
    ("older", "revision contract"), ("public", "configured private repository"),
    ("checker", "checker rejected"), ("untrusted_checker", "identical workflow and checker"),
    ("no_revision", "native content revision"), ("different_author", "authenticated author"),
    ("released", "unique active PR claim"), ("frozen_false", "frozen attribution policy"),
    ("invalid_claim_state", "unique active PR claim"), ("opaque_claim", "unique active PR claim"),
    ("invalid_claim_nonce", "unique active PR claim"),
    ("frozen_codename", "frozen attribution policy"), ("legacy_non_plaintext", "frozen attribution policy"),
    ("backfilled", "PR-specific plaintext policy"), ("status_not_required", "require the selected CI status"),
    ("unrelated_checker", "unique isolated Python failure gate"),
    ("unlinked_status", "unique isolated Python failure gate"),
    ("different_working_directory", "working-directory override"),
    ("wrong_status_repo", "not bound to the configured repository"),
    ("wrong_status_sha", "not bound to the configured repository"),
    ("skipped_job", "conditional or non-blocking checker"),
    ("skipped_step", "conditional or non-blocking checker"),
    ("preceding_step", "exactly one checker/publisher step"),
    ("following_step", "exactly one checker/publisher step"),
    ("second_job", "exactly one job"), ("duplicate_job", "Cannot parse"),
    ("container_job", "unsupported job or step shape"),
    ("environment_job", "unsupported job or step shape"),
    ("dynamic_runner", "unsupported job or step shape"),
    ("invalid_step_env", "unsupported checker inputs"),
    ("unknown_checker_env", "unsupported checker inputs"),
    ("missing_run_url", "lacks the supported RUN_URL binding"),
    ("dependent_job", "conditional or non-blocking checker"),
    ("matrix_job", "single job without a strategy"),
    ("actions_disabled", "Actions is not enabled"),
    ("workflow_disabled", "workflow is not enabled"),
    ("missing_checkout", "unique isolated Python failure gate"),
    ("wrong_checkout_ref", "unique isolated Python failure gate"),
    ("path_filtered", "cannot filter description edits"),
    ("opening_marker_present", "Original creation acknowledged a source marker"),
    ("contradictory_opening_head", "opening head is ambiguous"),
    ("unknown_opening_without_event", "marker was absent"),
    ("read_only_workflow", "explicitly lacks code write permission"),
    ("symlink_checker", "regular file"), ("unknown_file_type", "regular file"),
    ("skipped_gate", "unique isolated Python failure gate"),
    ("unauthenticated_status", "unique isolated Python failure gate"),
    ("anonymous_checkout", "unique isolated Python failure gate"),
    ("bare_checker_newline", "unique isolated Python failure gate"),
    ("bare_status_newline", "unique isolated Python failure gate"),
    ("blank_after_continuation", "unique isolated Python failure gate"),
    ("comment_after_continuation", "unique isolated Python failure gate"),
    ("failure_only_status", "unique isolated Python failure gate"),
    ("expanded_failure_description", "unique isolated Python failure gate"),
    ("expanded_success_description", "unique isolated Python failure gate"),
    ("excluding_branch_filter", "must explicitly validate pull request description edits"),
    ("ignored_checkout_failure", "unique isolated Python failure gate"),
    ("shell_override", "supported Bash checkout step"),
    ("unspecified_shell", "supported Bash checkout step"),
    ("foreign_event", "does not match this PR's identity"),
])
def test_refusals_do_not_write(
    forge: Forge, capsys: pytest.CaptureFixture[str], reason: str, detail: str,
) -> None:
    args = [*_ARGS, "--dry-run"]
    if reason not in ("no_opening", "unknown_opening_without_event"):
        args += ["--opening-event", str(forge.event_path)]
    if reason == "no_claim":
        forge.record["resources"] = []
    elif reason == "other_claim":
        forge.record["resources"][0]["ref"] = _URL.replace("/7", "/8")
    elif reason == "duplicate_claim":
        forge.record["resources"].append({**forge.record["resources"][0], "state": "released"})
    elif reason == "invalid_claim_state":
        forge.record["resources"][0]["state"] = None
    elif reason == "opaque_claim":
        forge.record["resources"][0]["metadata_opaque"] = True
    elif reason == "invalid_claim_nonce":
        forge.record["resources"][0]["claim_nonce"] = 17
    elif reason == "wrong_action":
        forge.save_opened_event(action="synchronized")
    elif reason in ("ambiguous", "released"):
        forge.record["prs"][0]["creation"] = {
            "unattributed_opening_head": _HEAD if reason == "ambiguous" else _OPENING,
            "opening_number": "7", "opening_policy": "plaintext", "opening_url": _URL,
            "opening_marker_state": "absent",
        }
        if reason == "released":
            forge.record["resources"][0]["state"] = "released"
    elif reason == "older":
        forge.version = "1.25.5"
    elif reason == "public":
        forge.private = False
    elif reason == "checker":
        forge.checker_bytes = "raise SystemExit(1)\n"
    elif reason == "untrusted_checker":
        forge.modified_checker_on_head = True
    elif reason == "no_revision":
        del forge.pull["content_version"]
    elif reason == "different_author":
        forge.pull["user"] = {**_ACTOR, "id": 31}
    elif reason in ("frozen_false", "frozen_codename"):
        forge.record["prs"][0]["attribution_mode"] = reason.removeprefix("frozen_")
    elif reason == "legacy_non_plaintext":
        del forge.record["prs"][0]["attribution_mode"]
    elif reason == "backfilled":
        forge.plaintext_at_open = False
    elif reason == "status_not_required":
        forge.status_check_required = False
    elif reason == "unrelated_checker":
        args[args.index("check.py")] = "unrelated.py"
    elif reason == "unlinked_status":
        forge.workflow_bytes = _WORKFLOW_CONTENT.replace('post_status "failure"', 'post_status "success"')
    elif reason == "different_working_directory":
        forge.workflow_bytes = _WORKFLOW_CONTENT.replace("steps:", "defaults: {run: {working-directory: other}}\n    steps:")
    elif reason == "wrong_status_repo":
        forge.workflow_bytes = _WORKFLOW_CONTENT.replace("${{ github.repository }}", "example/elsewhere")
    elif reason == "wrong_status_sha":
        forge.workflow_bytes = _WORKFLOW_CONTENT.replace("pull_request.head.sha", "pull_request.base.sha")
    elif reason == "skipped_job":
        forge.workflow_bytes = _WORKFLOW_CONTENT.replace("steps:", "if: false\n    steps:")
    elif reason == "skipped_step":
        forge.workflow_bytes = _WORKFLOW_CONTENT.replace("- shell: bash", "- if: false\n        shell: bash")
    elif reason == "preceding_step":
        forge.workflow_bytes = _WORKFLOW_CONTENT.replace("- shell: bash", "- run: exit 1\n      - shell: bash")
    elif reason == "following_step":
        forge.workflow_bytes += "      - run: exit 1\n"
    elif reason in ("second_job", "duplicate_job"):
        name = "metadata" if reason == "duplicate_job" else "secondary"
        forge.workflow_bytes += f"  {name}:\n    runs-on: ubuntu-latest\n    steps: [{{run: 'exit 1'}}]\n"
    elif reason == "container_job":
        forge.workflow_bytes = _WORKFLOW_CONTENT.replace("    env:", "    container: python:3.12\n    env:")
    elif reason == "environment_job":
        forge.workflow_bytes = _WORKFLOW_CONTENT.replace("    env:", "    environment: protected\n    env:")
    elif reason == "dynamic_runner":
        forge.workflow_bytes = _WORKFLOW_CONTENT.replace("ubuntu-latest", "${{ vars.RECOVERY_RUNNER }}")
    elif reason == "invalid_step_env":
        forge.workflow_bytes = _WORKFLOW_CONTENT.replace("- shell: bash", "- env: ['not a mapping']\n        shell: bash")
    elif reason == "unknown_checker_env":
        forge.workflow_bytes = _WORKFLOW_CONTENT.replace("GIT_HOST:", "POLICY_MODE: development\n      GIT_HOST:")
    elif reason == "missing_run_url":
        forge.workflow_bytes = _WORKFLOW_CONTENT.replace(
            '"$state" "$description"', '"$state" "$description" "$RUN_URL"',
        )
    elif reason == "dependent_job":
        forge.workflow_bytes = _WORKFLOW_CONTENT.replace("steps:", "needs: other\n    steps:")
    elif reason == "matrix_job":
        forge.workflow_bytes = _WORKFLOW_CONTENT.replace("steps:", "strategy: {matrix: {mode: [one, two]}}\n    steps:")
    elif reason == "actions_disabled":
        forge.actions_enabled = False
    elif reason == "workflow_disabled":
        forge.workflow_state = "disabled_manually"
    elif reason == "missing_checkout":
        forge.workflow_bytes = _WORKFLOW_CONTENT.replace('          git checkout --detach "$HEAD_SHA"\n', "")
    elif reason == "wrong_checkout_ref":
        forge.workflow_bytes = _WORKFLOW_CONTENT.replace('git checkout --detach "$HEAD_SHA"', 'git checkout --detach "$BASE_SHA"')
    elif reason == "path_filtered":
        forge.workflow_bytes = _WORKFLOW_CONTENT.replace("types:", "paths-ignore: ['docs/**']\n    types:")
    elif reason == "opening_marker_present":
        forge.record["prs"][0]["creation"] = {
            "opening_number": "7", "opening_policy": "plaintext", "opening_url": _URL,
            "opening_marker_state": "present-or-invalid",
        }
    elif reason in ("contradictory_opening_head", "unknown_opening_without_event"):
        forge.record["prs"][0]["creation"] = {
            "opening_number": "7", "opening_policy": "plaintext", "opening_url": _URL,
            "opening_marker_state": "unknown", "opening_observed_head": _HEAD,
        }
    elif reason == "read_only_workflow":
        forge.workflow_bytes = "permissions: read-all\n" + _WORKFLOW_CONTENT
    elif reason == "symlink_checker":
        forge.object_type = "symlink"
    elif reason == "unknown_file_type":
        forge.object_type = ""
    elif reason == "skipped_gate":
        forge.workflow_bytes = _WORKFLOW_CONTENT.replace('          if ! "$PYTHON"', '          exit 0\n          if ! "$PYTHON"')
    elif reason == "unauthenticated_status":
        forge.workflow_bytes = _WORKFLOW_CONTENT.replace('-H "Authorization: token ${GH_TOKEN}"', '-H "Accept: text/plain"')
    elif reason == "anonymous_checkout":
        forge.workflow_bytes = _WORKFLOW_CONTENT.replace("x-access-token:${GH_TOKEN}@", "")
    elif reason == "bare_checker_newline":
        forge.workflow_bytes = _WORKFLOW_CONTENT.replace("-I check.py", "-I\n          check.py")
    elif reason == "bare_status_newline":
        forge.workflow_bytes = _WORKFLOW_CONTENT.replace("' \"$state\"", "'\n              \"$state\"")
    elif reason in ("blank_after_continuation", "comment_after_continuation"):
        line = "            # interrupted continuation\n" if reason == "comment_after_continuation" else "\n"
        forge.workflow_bytes = _WORKFLOW_CONTENT.replace(
            '            "https://x-access-token:', line + '            "https://x-access-token:',
        )
    elif reason == "failure_only_status":
        forge.workflow_bytes = _WORKFLOW_CONTENT.replace('          post_status "success" "Required checker passed"\n', "")
    elif reason == "expanded_failure_description":
        forge.workflow_bytes = _WORKFLOW_CONTENT.replace("Required checker failed", "Failed for ${REPO}")
    elif reason == "expanded_success_description":
        forge.workflow_bytes = _WORKFLOW_CONTENT.replace("Required checker passed", "Passed $(true)")
    elif reason == "excluding_branch_filter":
        forge.workflow_bytes = _WORKFLOW_CONTENT.replace("types:", "branches: [main, '!main']\n    types:")
    elif reason == "ignored_checkout_failure":
        forge.workflow_bytes = _WORKFLOW_CONTENT.replace("set -euo pipefail", "set +e")
    elif reason == "shell_override":
        forge.workflow_bytes = _WORKFLOW_CONTENT.replace("shell: bash", "shell: bash -c {0}")
    elif reason == "unspecified_shell":
        forge.workflow_bytes = _WORKFLOW_CONTENT.replace("- shell: bash\n        run: |", "- run: |")
    elif reason == "foreign_event":
        event = json.loads(forge.event_path.read_bytes())
        event["pull_request"]["html_url"] = _URL.replace("forge.example.test", "other.example.test")
        forge.event_path.write_text(json.dumps(event), encoding="utf-8")
    forge.save_record()
    assert cli.main(args) == 2
    assert forge.writes == []
    assert detail in json.loads(capsys.readouterr().err)["error"]


def test_closed_circuit_managed_creation_receipt_can_supply_opening_head(
    forge: Forge, capsys: pytest.CaptureFixture[str],
) -> None:
    forge.record["prs"][0]["creation"] = {
        "unattributed_opening_head": _OPENING, "opening_number": "7", "opening_policy": "plaintext",
        "opening_url": _URL, "opening_marker_state": "absent",
    }
    forge.save_record()
    assert cli.main(_ARGS) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["opening_head"] == _OPENING and result["proof"] == "worktrees-creation"
    assert not forge.writes


@pytest.mark.parametrize("version", ["1.26.0", "1.27.0", "28.0.0"])
def test_qualified_gitea_versions_admit_the_body_revision_contract(
    forge: Forge, version: str,
) -> None:
    forge.version = version
    assert cli.main([*_ARGS, "--opening-event", str(forge.event_path)]) == 0
    assert not forge.writes


def test_title_only_edit_after_preflight_refuses_without_a_write(
    forge: Forge, capsys: pytest.CaptureFixture[str],
) -> None:
    args = [*_ARGS, "--opening-event", str(forge.event_path), "--expected-revision", "2"]
    assert cli.main(args) == 0
    preview = json.loads(capsys.readouterr().out)
    forge.edit_title_during_preflight = True
    assert cli.main([*args, "--confirm", "--confirmation", preview["confirmation"], "--preview-at", preview["at"]]) == 2
    assert "changed during verification" in capsys.readouterr().err
    assert not forge.writes


@pytest.mark.parametrize("change,detail", [
    ("head", "PR changed during verification"),
    ("visibility", "not affirmatively private"),
    ("claim", "unique active PR claim"),
    ("claim_during_final_pull_read", "unique active PR claim"),
    ("machine_during_final_pull_read", "opening evidence changed"),
    ("evidence", "opening evidence changed"),
])
def test_target_change_during_final_reads_refuses_without_a_write(
    forge: Forge, capsys: pytest.CaptureFixture[str], change: str, detail: str,
) -> None:
    args = [*_ARGS, "--opening-event", str(forge.event_path), "--expected-revision", "2"]
    if change == "machine_during_final_pull_read":
        forge.record["prs"][0]["creation"] = {
            "opening_policy": "plaintext", "opening_number": "7", "opening_url": _URL,
            "opening_worktree": "fixture", "opening_machine": "worker", "opening_marker_state": "unknown",
            "opening_observed_head": _OPENING,
        }
        forge.save_record()
    assert cli.main(args) == 0
    preview = json.loads(capsys.readouterr().out)
    forge.marker_reads = 0
    forge.change_head_on_final_marker = change == "head"
    forge.change_visibility_on_final_marker = change == "visibility"
    forge.release_claim_on_final_marker = change == "claim"
    forge.release_claim_on_final_pull_read = change == "claim_during_final_pull_read"
    forge.change_opening_machine_on_final_pull_read = change == "machine_during_final_pull_read"
    forge.rewrite_opening_evidence_on_final_marker = change == "evidence"
    assert cli.main([*args, "--confirm", "--confirmation", preview["confirmation"], "--preview-at", preview["at"]]) == 2
    assert detail in capsys.readouterr().err
    assert not forge.writes


def test_checkout_local_worktrees_command_is_not_launched(
    forge: Forge, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(recovery, "resolve_worktrees_prefix", lambda *a, **k: [str(Path.cwd() / "tool.exe")])
    monkeypatch.setattr(recovery, "run_observation_command", lambda *a, **k: pytest.fail("checkout tool launched"))
    assert cli.main([*_ARGS, "--opening-event", str(forge.event_path)]) == 2
    assert "outside the source checkout" in capsys.readouterr().err
    assert not forge.writes


def test_preflight_refuses_second_checker_even_if_the_first_would_pass(
    forge: Forge, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    args = [*_ARGS, "--opening-event", str(forge.event_path)]
    assert cli.main(args) == 0
    capsys.readouterr()
    second = tmp_path / "other.py"
    second.write_text("raise SystemExit(9)\n", encoding="utf-8")
    forge.workflow_bytes = _WORKFLOW_CONTENT.replace(
        '          post_status "success" "Required checker passed"\n',
        '          set +e\n'
        '          "$PYTHON" other.py --base "$BASE_SHA" \\\n'
        '            --rules fixture-rules\n'
        '          RC=$?\n'
        '          set -e\n'
        '          if [ "$RC" -eq 0 ]; then\n'
        '            post_status "success" "All checks passed"\n'
        '          else\n'
        '            post_status "failure" "Secondary policy check failed"\n'
        '          fi\n'
        '          exit "$RC"\n',
    )
    monkeypatch.setattr(recovery, "check_isolated", lambda *a, **k: pytest.fail("unsupported workflow was executed"))
    assert cli.main(args) == 2
    assert "unique isolated Python failure gate" in capsys.readouterr().err
    assert not forge.writes


def test_preflight_refuses_option_like_checker_path_before_reading_workflow(
    forge: Forge, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    args = [arg for arg in _ARGS if arg not in ("--checker", "check.py")]
    forge.workflow_bytes = _WORKFLOW_CONTENT.replace("-I check.py", "-I -checker.py")
    monkeypatch.setattr(attribution_recovery_ci, "http_request", lambda *a, **k: pytest.fail("raw file read"))
    monkeypatch.setattr(recovery, "check_isolated", lambda *a, **k: pytest.fail("checker ran"))
    assert cli.main([*args, "--checker=-checker.py", "--opening-event", str(forge.event_path)]) == 2
    assert "must not begin with '-'" in capsys.readouterr().err
    assert not forge.writes


def test_recovery_binds_config_git_for_a_registered_anchor_before_resolution(
    forge: Forge, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    anchor = tmp_path / "anchor"
    git = tmp_path / "bin" / "git"
    anchor.mkdir()
    monkeypatch.setattr(recovery, "qualified_git", lambda root: git if root == Path.cwd() else pytest.fail("wrong source"))
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        assert kwargs["env"]["GIT_NO_LAZY_FETCH"] == "1"
        return subprocess.CompletedProcess(argv, 0, "fixture", "")

    monkeypatch.setattr(subprocess, "run", run)
    def resolve(*args: object, **kwargs: object) -> None:
        assert repo_config._git_output(anchor, "show", "HEAD:config") == "fixture"
        raise RecoveryRefusal("test stops before forge")

    monkeypatch.setattr(recovery, "resolve_pr_target", resolve)
    assert cli.main(_ARGS) == 2
    assert calls == [[str(git), "-C", str(anchor), "show", "HEAD:config"]]
    with bind_config_git(anchor / "git"):
        with pytest.raises(ValueError, match="source or anchor"):
            repo_config._git_output(anchor, "show", "HEAD:config")


def test_fenced_source_example_is_not_an_existing_marker(
    forge: Forge, capsys: pytest.CaptureFixture[str],
) -> None:
    forge.pull["body"] = f"{_BODY}```html\n<!-- agent-worktrees:source worktree=example -->\n```\n"
    forge.save_opened_event()
    assert cli.main([*_ARGS, "--opening-event", str(forge.event_path)]) == 0
    assert json.loads(capsys.readouterr().out)["applied"] is False


def test_github_refuses_before_resolving_authentication(
    forge: Forge, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_pull_requests.repo_config import ResolvedRepoConfig

    monkeypatch.setattr(recovery, "resolve_pr_target",
                        lambda *a, **k: (_REPO, 7, ResolvedRepoConfig(_REPO, "github", "author")))
    monkeypatch.setattr(protocol_gitea, "resolve_driver_token", lambda *a: pytest.fail("unexpected auth"))
    assert cli.main([*_ARGS, "--confirm", "--expected-revision", "2", "--confirmation", "unused",
                     "--preview-at", "2026-03-01T10:00:00+00:00"]) == 2
    assert "no supported atomic PR description update" in capsys.readouterr().err
    assert not forge.writes


@pytest.mark.parametrize("existing", [False, True])
def test_original_worktrees_create_result_is_not_a_later_reuse(
    forge: Forge, capsys: pytest.CaptureFixture[str], existing: bool,
) -> None:
    creation_path = forge.event_path.with_name("creation.json")
    creation_path.write_text(json.dumps({
        "success": True, "pr_opened": True, "pr_existing": existing, "provider": "gitea",
        "repo": _REPO, "number": 7, "worktree_id": "fixture",
        "url": _URL, "branch": "topic", "head_sha": _OPENING,
    }), encoding="utf-8")
    args = [*_ARGS, "--creation-receipt", str(creation_path)]
    assert cli.main(args) == 2
    assert "marker was absent" in capsys.readouterr().err
    status = cli.main([*args, "--opening-event", str(forge.event_path)])
    output = capsys.readouterr()
    if existing:
        assert status == 2 and "does not prove the original open" in output.err
    else:
        assert status == 0 and json.loads(output.out)["proof"] == "retained-opened-event"
    assert not forge.writes


def test_confirmation_rejects_replaced_evidence_even_at_the_same_body_revision(
    forge: Forge, capsys: pytest.CaptureFixture[str],
) -> None:
    args = [*_ARGS, "--opening-event", str(forge.event_path), "--expected-revision", "2"]
    assert cli.main(args) == 0
    preview = json.loads(capsys.readouterr().out)
    original = forge.event_path.read_bytes()
    forge.event_path.write_bytes(original + b"\n")
    assert cli.main([*args, "--confirm", "--confirmation", preview["confirmation"], "--preview-at", preview["at"]]) == 2
    assert "differs from preview" in capsys.readouterr().err
    assert not forge.writes


def test_confirmation_rejects_a_changed_audit_timestamp(
    forge: Forge, capsys: pytest.CaptureFixture[str],
) -> None:
    args = [*_ARGS, "--opening-event", str(forge.event_path), "--expected-revision", "2"]
    assert cli.main(args) == 0
    preview = json.loads(capsys.readouterr().out)
    assert cli.main([*args, "--confirm", "--confirmation", preview["confirmation"],
                     "--preview-at", "2026-03-01T10:00:00+00:00"]) == 2
    assert "differs from preview" in capsys.readouterr().err
    assert not forge.writes
