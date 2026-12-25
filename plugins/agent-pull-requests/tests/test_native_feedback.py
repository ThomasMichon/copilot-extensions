"""Native candidate-fenced PR comment and review frontend tests."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from agent_pull_requests import __main__ as cli, native_author, native_feedback

REPO = "octo/example"
HEAD = "a" * 40


def _caps(*, provider: str = "github", comment: bool = True, review: bool = True) -> dict[str, Any]:
    return {
        "schema": "agent-worktrees.pr-author-capabilities",
        "version": 1,
        "repo": REPO,
        "provider": provider,
        "operations": {
            "comment-post": comment,
            "review-submit": review,
            "worker-policy-config": provider == "github",
        },
    }


def _comment_receipt(
    *, provider: str = "github", status: str = "confirmed", ok: bool = True,
    error: str = "", actor: str = "alice", receipt_author: str = "alice",
) -> dict[str, Any]:
    return {
        "schema": native_feedback.COMMENT_SCHEMA,
        "version": 1,
        "repo": REPO,
        "number": 7,
        "operation_id": "op-c1",
        "expected_head": HEAD,
        "observed_head": HEAD,
        "provider": provider,
        "actor": actor,
        "ok": ok,
        "reason": "posted" if ok else "candidate-changed",
        "error": error,
        "receipt": (
            {"id": 100, "url": "https://example/c/100", "author": receipt_author}
            if ok else None
        ),
        "actions": {"comment": {"status": status}},
    }


def _review_receipt(
    *, provider: str = "gitea", event: str = "APPROVED", status: str = "confirmed",
    ok: bool = True, error: str = "", actor: str = "alice", commit_id: str = HEAD,
    state_override: str | None = None,
) -> dict[str, Any]:
    state_map = (
        {"APPROVED": "APPROVED", "CHANGES_REQUESTED": "REQUEST_CHANGES", "COMMENTED": "COMMENT"}
        if provider == "gitea"
        else {"APPROVED": "APPROVED", "CHANGES_REQUESTED": "CHANGES_REQUESTED", "COMMENTED": "COMMENTED"}
    )
    return {
        "schema": native_feedback.REVIEW_SCHEMA,
        "version": 1,
        "repo": REPO,
        "number": 7,
        "operation_id": "op-r1",
        "expected_head": HEAD,
        "observed_head": HEAD,
        "event": event,
        "provider": provider,
        "actor": actor,
        "ok": ok,
        "reason": "submitted" if ok else "native-rejected",
        "error": error,
        "receipt": (
            {
                "id": 200,
                "url": "https://example/r/200",
                "author": actor,
                "commit_id": commit_id,
                "state": state_override if state_override is not None else state_map[event],
            }
            if ok else None
        ),
        "actions": {"review": {"status": status}},
    }


def _stub_run(
    monkeypatch: pytest.MonkeyPatch,
    cap_body: Any,
    resp_body: Any,
    *,
    code: int = 0,
) -> list[tuple[list[str], dict[str, Any]]]:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((argv, kwargs))
        item = cap_body if len(calls) == 1 else resp_body
        if isinstance(item, Exception):
            raise item
        out = item if isinstance(item, str) else json.dumps(item)
        return subprocess.CompletedProcess(argv, 0 if len(calls) == 1 else code, out, "")

    monkeypatch.setattr(native_author, "run_command", fake)
    monkeypatch.setattr(native_feedback, "run_command", fake)
    return calls


@pytest.fixture
def aw_cmd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(cli, "_WATCH_INVOCATION", None)
    path = tmp_path / "selected-worktrees"
    path.touch()
    return str(path)


def test_author_capabilities_advertises_feedback_frontend_support(
    aw_cmd: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    _stub_run(monkeypatch, _caps(), {})
    assert cli.main(["author-capabilities", "--repo", REPO, "--worktrees-command", aw_cmd, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["frontend"]["comment-post"] is True
    assert payload["frontend"]["review-submit"] is True


@pytest.mark.parametrize("argv_extra", [
    ["comment", "--number", "0", "--expected-head", HEAD, "--operation-id", "op1", "--body", "hi"],
    ["comment", "--number", "7", "--expected-head", "SHORT", "--operation-id", "op1", "--body", "hi"],
    ["comment", "--number", "7", "--expected-head", HEAD, "--operation-id", "bad id", "--body", "hi"],
    ["comment", "--number", "7", "--expected-head", HEAD, "--operation-id", "op1", "--body", "   "],
    ["review", "--number", "7", "--expected-head", HEAD, "--operation-id", "op1", "--event", "BOGUS"],
    ["review", "--number", "7", "--expected-head", HEAD, "--operation-id", "op1", "--event", "COMMENTED"],
    ["review", "--number", "7", "--expected-head", HEAD, "--operation-id", "op1", "--event", "CHANGES_REQUESTED", "--body", "  "],
    ["comment", "--number", "7", "--expected-head", HEAD, "--operation-id", "op1", "--body-file", "/nonexistent/file.md"],
    ["comment", "--number", "7", "--expected-head", HEAD, "--operation-id", "op1", "--body", "hi", "--claimant-dir", "relative/dir"],
])
def test_invalid_inputs_refuse_before_capability_probe(
    aw_cmd: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    argv_extra: list[str],
) -> None:
    calls = _stub_run(monkeypatch, _caps(), _comment_receipt())
    verb, *rest = argv_extra
    rc = cli.main([verb, "--repo", REPO, "--worktrees-command", aw_cmd, "--json", *rest])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    action_key = "review" if verb == "review" else "comment"
    assert out["actions"][action_key]["status"] == "not-attempted"
    assert not calls


@pytest.mark.parametrize("cap_body", [
    _caps(comment=False),
    _caps(provider="azure-devops", comment=True),
    {"schema": "agent-worktrees.pr-author-capabilities", "version": 1, "repo": REPO, "provider": "github", "operations": {}},
])
def test_missing_or_unsupported_provider_capability_refuses_without_dispatch(
    aw_cmd: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    cap_body: dict[str, Any],
) -> None:
    calls = _stub_run(monkeypatch, cap_body, _comment_receipt())
    rc = cli.main([
        "comment", "--repo", REPO, "--number", "7", "--expected-head", HEAD,
        "--operation-id", "op-c1", "--body", "hello", "--worktrees-command", aw_cmd, "--json",
    ])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["actions"]["comment"]["status"] == "not-attempted"
    assert len(calls) == 1
    assert calls[0][0][1] == "pr-author-capabilities"


def test_comment_and_bodyless_review_confirm_and_preserve_owner_receipt(
    aw_cmd: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    calls_c = _stub_run(monkeypatch, _caps(provider="github"), _comment_receipt(provider="github"))
    assert cli.main([
        "comment", "--repo", REPO, "--number", "7", "--expected-head", HEAD,
        "--operation-id", "op-c1", "--body", "Looks good.", "--worktrees-command", aw_cmd, "--json",
    ]) == 0
    out_c = json.loads(capsys.readouterr().out)
    assert out_c["ok"] is True
    assert out_c["receipt"]["id"] == 100
    assert calls_c[1][0][1] == "pr-author-comment"

    # Reconciled confirmation retains ok=True even when the PR head later moved or was unavailable.
    reconciled_body = {**_comment_receipt(provider="github"), "reconciled": True, "observed_head": "b" * 40}
    _stub_run(monkeypatch, _caps(provider="github"), reconciled_body)
    assert cli.main([
        "comment", "--repo", REPO, "--number", "7", "--expected-head", HEAD,
        "--operation-id", "op-c1", "--body", "Looks good.", "--worktrees-command", aw_cmd, "--json",
    ]) == 0
    out_rec = json.loads(capsys.readouterr().out)
    assert out_rec["ok"] is True
    assert out_rec["reconciled"] is True

    calls_r = _stub_run(monkeypatch, _caps(provider="gitea"), _review_receipt(provider="gitea"))
    assert cli.main([
        "review", "--repo", REPO, "--number", "7", "--expected-head", HEAD,
        "--operation-id", "op-r1", "--event", "approved", "--worktrees-command", aw_cmd, "--json",
    ]) == 0
    out_r = json.loads(capsys.readouterr().out)
    assert out_r["ok"] is True
    assert out_r["event"] == "APPROVED"
    assert out_r["receipt"]["id"] == 200
    assert calls_r[1][0][1] == "pr-author-review"
    assert "--event=APPROVED" in calls_r[1][0]
    assert not any(arg.startswith("--body") for arg in calls_r[1][0])


@pytest.mark.parametrize("bad_resp", [
    "not-json",
    subprocess.TimeoutExpired(["pr-author-comment"], 90),
    OSError("pipe closed"),
    _comment_receipt(receipt_author="other-user"),
    {**_comment_receipt(), "number": 999},
    {**_comment_receipt(), "ok": True, "error": "contradictory"},
    {**_comment_receipt(), "observed_head": None},
    {**_comment_receipt(), "observed_head": "b" * 40},
    {**_comment_receipt(), "reconciled": "true", "observed_head": None},
])
def test_malformed_or_lost_postdispatch_response_stays_unknown_without_retry(
    aw_cmd: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    bad_resp: Any,
) -> None:
    calls = _stub_run(monkeypatch, _caps(provider="github"), bad_resp)
    rc = cli.main([
        "comment", "--repo", REPO, "--number", "7", "--expected-head", HEAD,
        "--operation-id", "op-c1", "--body", "hello", "--worktrees-command", aw_cmd, "--json",
    ])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert out["actions"]["comment"]["status"] == "unknown"
    assert len(calls) == 2


def test_real_subprocess_arbitrary_cwd_anchors_body_file_and_scrubs_git_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "_WATCH_INVOCATION", None)
    monkeypatch.setenv("GIT_DIR", "/stale/.git")
    monkeypatch.setenv("GIT_WORK_TREE", "/stale")
    outside = tmp_path / "outside"
    claimant = tmp_path / "claimant-wt"
    outside.mkdir()
    claimant.mkdir()
    note = outside / "review-note.md"
    note.write_text("Anchored note body.", encoding="utf-8")
    observed = tmp_path / "calls.jsonl"

    script = (
        "import json, os, pathlib, sys\n"
        f"log = pathlib.Path({str(observed)!r})\n"
        "entry = {\n"
        "  'argv': sys.argv[1:],\n"
        "  'cwd': os.path.realpath(os.getcwd()),\n"
        "  'leaked': [k for k in ('GIT_DIR', 'GIT_WORK_TREE') if k in os.environ],\n"
        "}\n"
        "with log.open('a', encoding='utf-8') as f: f.write(json.dumps(entry) + '\\n')\n"
        "verb = sys.argv[1]\n"
        "if verb == 'pr-author-capabilities':\n"
        f"    print({json.dumps(_caps(provider='gitea'))!r})\n"
        "elif verb == 'pr-author-review':\n"
        f"    print({json.dumps(_review_receipt(provider='gitea', event='CHANGES_REQUESTED'))!r})\n"
        "else:\n"
        "    sys.exit(2)\n"
    )
    if os.name == "nt":
        target = tmp_path / "receiver.py"
        target.write_text(script, encoding="utf-8")
        receiver = tmp_path / "receiver.ps1"
        py = sys.executable.replace("'", "''")
        tp = str(target).replace("'", "''")
        receiver.write_text(f"& '{py}' '{tp}' @args\nexit $LASTEXITCODE\n", encoding="utf-8")
    else:
        receiver = tmp_path / "receiver"
        receiver.write_text(f"#!{sys.executable}\n{script}", encoding="utf-8")
        receiver.chmod(0o700)

    monkeypatch.chdir(outside)
    rc = cli.main([
        "review", "--repo", REPO, "--number", "7", "--expected-head", HEAD,
        "--operation-id", "op-r1", "--event", "CHANGES_REQUESTED",
        "--body-file", "review-note.md",
        "--worktrees-command", str(receiver), "--claimant-dir", str(claimant), "--json",
    ])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    rows = [json.loads(line) for line in observed.read_text(encoding="utf-8").splitlines()]
    assert [row["argv"][0] for row in rows] == ["pr-author-capabilities", "pr-author-review"]
    expected_cwd = os.path.realpath(str(claimant))
    assert all(row["cwd"] == expected_cwd for row in rows)
    assert all(row["leaked"] == [] for row in rows)
    body_arg = next(arg for arg in rows[1]["argv"] if arg.startswith("--body-file="))
    assert Path(body_arg.split("=", 1)[1]).resolve() == note.resolve()


def test_nan_receipt_does_not_contaminate_unknown_fallback_json(
    aw_cmd: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    nan_raw = (
        '{"schema":"agent-worktrees.pr-comment","version":1,"repo":"octo/example","number":7,'
        '"operation_id":"op-c1","expected_head":"' + HEAD + '","observed_head":"' + HEAD + '",'
        '"provider":"github","actor":"alice","ok":true,"reason":"posted","error":"",'
        '"receipt":{"id":NaN,"author":"alice"},"actions":{"comment":{"status":"confirmed"}}}'
    )
    calls = _stub_run(monkeypatch, _caps(provider="github"), nan_raw)
    rc = cli.main([
        "comment", "--repo", REPO, "--number", "7", "--expected-head", HEAD,
        "--operation-id", "op-c1", "--body", "hello", "--worktrees-command", aw_cmd, "--json",
    ])
    assert rc == 1
    raw_out = capsys.readouterr().out
    out = json.loads(raw_out)
    json.dumps(out, allow_nan=False)
    assert out["actions"]["comment"]["status"] == "unknown"
    assert "owner_observation" not in out
    assert len(calls) == 2


def test_owned_cleanup_error_settles_or_transfers_custody_without_replay(
    aw_cmd: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_procutil.owned_process import OwnedCleanupError

    settled_deadlines: list[float] = []

    class _SettlingCleanupError(OwnedCleanupError):
        def __init__(self) -> None:
            subprocess.SubprocessError.__init__(self, "cleanup pending")

        def retry_cleanup(self, *, deadline: float) -> None:
            settled_deadlines.append(deadline)

    calls = _stub_run(monkeypatch, _caps(provider="github"), _SettlingCleanupError())
    rc = cli.main([
        "comment", "--repo", REPO, "--number", "7", "--expected-head", HEAD,
        "--operation-id", "op-c1", "--body", "hello", "--worktrees-command", aw_cmd, "--json",
    ])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["actions"]["comment"]["status"] == "unknown"
    assert len(settled_deadlines) == 1
    assert len(calls) == 2

    class _TimeoutCleanupError(OwnedCleanupError):
        def __init__(self) -> None:
            subprocess.SubprocessError.__init__(self, "cleanup still blocked")

        def retry_cleanup(self, *, deadline: float) -> None:
            raise TimeoutError("timed out waiting for child exit")

    unsettled_post = _TimeoutCleanupError()
    calls2 = _stub_run(monkeypatch, _caps(provider="github"), unsettled_post)
    with pytest.raises(OwnedCleanupError) as post_exc:
        cli.main([
            "comment", "--repo", REPO, "--number", "7", "--expected-head", HEAD,
            "--operation-id", "op-c1", "--body", "hello", "--worktrees-command", aw_cmd, "--json",
        ])
    assert post_exc.value is unsettled_post
    assert len(calls2) == 2

    # Probe-stage OwnedCleanupError: settled -> not-attempted refusal; unsettled -> propagates exact owner.
    settled_probe_deadlines: list[float] = []

    class _SettlingProbeCleanupError(OwnedCleanupError):
        def __init__(self) -> None:
            subprocess.SubprocessError.__init__(self, "probe cleanup pending")

        def retry_cleanup(self, *, deadline: float) -> None:
            settled_probe_deadlines.append(deadline)

    calls3 = _stub_run(monkeypatch, _SettlingProbeCleanupError(), _comment_receipt())
    rc3 = cli.main([
        "comment", "--repo", REPO, "--number", "7", "--expected-head", HEAD,
        "--operation-id", "op-c1", "--body", "hello", "--worktrees-command", aw_cmd, "--json",
    ])
    assert rc3 == 1
    out3 = json.loads(capsys.readouterr().out)
    assert out3["actions"]["comment"]["status"] == "not-attempted"
    assert len(settled_probe_deadlines) == 1
    assert len(calls3) == 1

    unsettled_probe = _TimeoutCleanupError()
    calls4 = _stub_run(monkeypatch, unsettled_probe, _comment_receipt())
    with pytest.raises(OwnedCleanupError) as probe_exc:
        cli.main([
            "comment", "--repo", REPO, "--number", "7", "--expected-head", HEAD,
            "--operation-id", "op-c1", "--body", "hello", "--worktrees-command", aw_cmd, "--json",
        ])
    assert probe_exc.value is unsettled_probe
    assert len(calls4) == 1
