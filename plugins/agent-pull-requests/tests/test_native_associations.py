"""Durable PR-primary association and cross-repo claim view (associations)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from typing import Any

import pytest

from agent_pull_requests import __main__ as cli
from agent_pull_requests import native_associations

_COMPANION_DECL = {
    "contract": "companion-pr-observations-v1",
    "version": 1,
    "option": "--pr-associations",
    "snapshot": {"schema": "agent-worktrees.pr-snapshot", "version": 1},
}


def _fake_aw(tmp_path: Path) -> Path:
    path = tmp_path / ("aw.exe" if os.name == "nt" else "aw")
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    return path


def _bundle(
    *,
    worktree_id: str = "wt-alpha-001",
    project: str = "sample",
    associations: list[dict[str, Any]] | None = None,
    available: bool = True,
    complete: bool = True,
    omitted: int = 0,
    reason: str | None = None,
    claims: list[dict[str, Any]] | None = None,
    claims_confirmed: bool = True,
    with_contract: bool = True,
) -> dict[str, Any]:
    assoc_val: dict[str, Any] = {
        "schema": "agent-worktrees.pr-associations",
        "version": 1,
        "project": project,
        "worktree_id": worktree_id,
        "creation_nonce": "nonce-1",
        "available": available,
        "complete": complete,
        "associations": [] if associations is None else associations,
        "omitted": omitted,
    }
    if reason is not None:
        assoc_val["reason"] = reason
    out: dict[str, Any] = {
        "project": project,
        "worktree_id": worktree_id,
        "facts": {
            "claims": {
                "value": {"resources": [] if claims is None else claims, "owner_ref": None},
                "confirmed": claims_confirmed,
                "observed_at": 1.0,
            },
            "pr_associations": {
                "value": assoc_val,
                "confirmed": available,
                "observed_at": 1.0,
            },
        },
    }
    if with_contract:
        out["companion_pr_observations"] = dict(_COMPANION_DECL)
    return out


def _assoc(
    *,
    repo: str = "octo/widgets",
    number: int = 42,
    provider: str = "github",
    state: str = "open",
    bound: bool = True,
    reason: str = "target-binding-unavailable",
) -> dict[str, Any]:
    binding: dict[str, Any] = (
        {"available": True, "provider": provider, "repo": repo, "api_base": "", "endpoint": "github.com"}
        if bound
        else {"available": False, "reason": reason}
    )
    return {
        "pr_id": "a" * 32,
        "pr_revision": 1,
        "provider": provider,
        "repo": repo,
        "number": number,
        "url": f"https://github.com/{repo}/pull/{number}",
        "recorded_state": state,
        "binding": binding,
    }


def _snapshot_json(
    repo: str,
    number: int,
    *,
    provider: str = "github",
    merged: bool = False,
    endpoint: str | None = "github.com",
    api_base: str = "",
) -> str:
    payload: dict[str, Any] = {
        "schema": "agent-worktrees.pr-snapshot",
        "version": 1,
        "repo": repo,
        "pr": number,
        "provider": provider,
        "pr_state": "closed" if merged else "open",
        "merged": merged,
        "head_sha": "a" * 40,
        "base_ref": "main",
        "mergeable": True,
        "checks_state": "success",
        "title": f"PR #{number}",
        "draft": False,
        "api_base": api_base,
    }
    if endpoint is not None:
        payload["endpoint"] = endpoint
    return json.dumps(payload)


def test_associations_negotiates_contract_separates_tracked_and_claims_and_honors_claimant_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_aw(tmp_path)
    claimant = tmp_path / "claimant-wt"
    claimant.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "wrong/.git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path / "wrong"))

    calls: list[tuple[list[str], Any, dict[str, str] | None]] = []

    def fake_run(
        argv: list[str], *, timeout: float, cwd: Any = None, env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        calls.append((argv, cwd, env))
        if argv[1:3] == ["get", "worktree-id"]:
            return subprocess.CompletedProcess(argv, 0, stdout="wt-alpha-001\n", stderr="")
        if argv[1] == "worktree-status-bundle" and "--pr-associations" not in argv:
            return subprocess.CompletedProcess(
                argv, 0,
                stdout=json.dumps({"worktree_id": "wt-alpha-001", "companion_pr_observations": _COMPANION_DECL}),
                stderr="",
            )
        if argv[1] == "worktree-status-bundle" and "--pr-associations" in argv:
            return subprocess.CompletedProcess(
                argv, 0,
                stdout=json.dumps(_bundle(
                    associations=[_assoc(repo="octo/widgets", number=42)],
                    claims=[
                        {"kind": "pr", "ref": "https://github.com/other/repo/pull/99", "state": "active", "note": "Cross-repo fix"},
                        {"kind": "pr", "ref": "https://github.com/other/repo/pull/12", "state": "released"},
                        {"kind": "worktree", "ref": "child-wt", "state": "active"},
                    ],
                )),
                stderr="",
            )
        raise AssertionError(f"unexpected command: {argv}")

    monkeypatch.setattr(native_associations, "run_observation_command", fake_run)
    rc = cli.main([
        "associations",
        "--claimant-dir", str(claimant),
        "--worktrees-command", str(aw),
        "--json",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema"] == "agent-pull-requests.pr-associations"
    assert payload["version"] == 1
    assert payload["worktree_id"] == "wt-alpha-001"
    assert payload["available"] is True
    assert payload["complete"] is True
    assert payload["live_requested"] is False
    assert len(payload["associations"]) == 1
    assert payload["associations"][0]["repo"] == "octo/widgets"
    assert payload["associations"][0]["number"] == 42
    assert len(payload["pr_claims"]) == 2
    assert payload["pr_claims"][0]["ref"] == "https://github.com/other/repo/pull/99"
    assert payload["pr_claims"][0]["held"] is True
    assert payload["pr_claims"][1]["held"] is False
    assert payload["claims_confirmed"] is True

    assert len(calls) == 3
    for _argv, cwd, env in calls:
        assert cwd == claimant
        assert env is not None
        assert "GIT_DIR" not in {k.upper() for k in env}
        assert "GIT_WORK_TREE" not in {k.upper() for k in env}


def test_associations_refuses_legacy_runtime_without_companion_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_aw(tmp_path)
    calls: list[list[str]] = []

    def fake_run(argv: list[str], *, timeout: float, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(
            argv, 0, stdout=json.dumps({"worktree_id": "wt-legacy", "facts": {}}), stderr="",
        )

    monkeypatch.setattr(native_associations, "run_observation_command", fake_run)
    rc = cli.main([
        "associations",
        "--worktree", "wt-legacy",
        "--worktrees-command", str(aw),
        "--json",
    ])
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["available"] is False
    assert "companion-pr-observations-v1" in payload["error"]
    assert len(calls) == 1
    assert "--pr-associations" not in calls[0]


def test_associations_live_deduplicates_snapshots_and_reports_per_entry_failure_honestly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_aw(tmp_path)
    snapshot_calls: list[tuple[str, int]] = []

    def fake_run(argv: list[str], *, timeout: float, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[1] == "worktree-status-bundle":
            if "--pr-associations" not in argv:
                return subprocess.CompletedProcess(
                    argv, 0,
                    stdout=json.dumps({"worktree_id": "wt-live", "companion_pr_observations": _COMPANION_DECL}),
                    stderr="",
                )
            return subprocess.CompletedProcess(
                argv, 0,
                stdout=json.dumps(_bundle(
                    worktree_id="wt-live",
                    associations=[
                        _assoc(repo="octo/one", number=10, bound=True),
                        _assoc(repo="octo/one", number=10, bound=True),
                        _assoc(repo="octo/two", number=20, bound=True),
                        _assoc(repo="octo/three", number=30, bound=False, reason="provider-mismatch"),
                    ],
                )),
                stderr="",
            )
        if argv[2:4] == ["pr-watch", "snapshot"]:
            assert argv[1] == "--project=sample"
            repo, num = argv[4], int(argv[5])
            snapshot_calls.append((repo, num))
            if num == 10:
                return subprocess.CompletedProcess(argv, 0, stdout=_snapshot_json(repo, num, merged=True), stderr="")
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="provider timeout")
        raise AssertionError(f"unexpected argv: {argv}")

    monkeypatch.setattr(native_associations, "run_observation_command", fake_run)
    rc = cli.main([
        "associations",
        "--worktree", "wt-live",
        "--live",
        "--worktrees-command", str(aw),
        "--json",
    ])
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["available"] is True
    assert payload["live_requested"] is True
    assert payload["live_complete"] is False
    # Duplicate bound target octo/one#10 fetched only once; unbound #30 not fetched
    assert snapshot_calls == [("octo/one", 10), ("octo/two", 20)]
    assert payload["associations"][0]["live"]["available"] is True
    assert payload["associations"][0]["live"]["snapshot"]["merged"] is True
    assert payload["associations"][1]["live"]["available"] is True
    assert payload["associations"][2]["live"]["available"] is False
    assert payload["associations"][2]["live"]["error"]
    assert payload["associations"][3]["live"] == {"available": False, "reason": "provider-mismatch"}


def test_associations_live_rejects_mismatched_provider_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_aw(tmp_path)

    def fake_run(argv: list[str], *, timeout: float, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[1] == "worktree-status-bundle":
            return subprocess.CompletedProcess(
                argv, 0,
                stdout=json.dumps(_bundle(
                    worktree_id="wt-prov",
                    associations=[_assoc(repo="octo/one", number=10, provider="github", bound=True)],
                )),
                stderr="",
            )
        if argv[2:4] == ["pr-watch", "snapshot"]:
            return subprocess.CompletedProcess(
                argv, 0, stdout=_snapshot_json("octo/one", 10, provider="gitea"), stderr="",
            )
        raise AssertionError(f"unexpected argv: {argv}")

    monkeypatch.setattr(native_associations, "run_observation_command", fake_run)
    rc = cli.main([
        "associations", "--worktree", "wt-prov", "--live",
        "--worktrees-command", str(aw), "--json",
    ])
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["live_complete"] is False
    assert payload["associations"][0]["live"]["available"] is False
    assert "differs from recorded association binding" in payload["associations"][0]["live"]["error"]


def test_associations_unavailable_fact_and_plain_rendering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_aw(tmp_path)

    def fake_run(argv: list[str], *, timeout: float, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            argv, 0,
            stdout=json.dumps(_bundle(
                worktree_id="wt-old",
                available=False,
                complete=False,
                reason="legacy-worktree-incarnation",
                claims=[{"kind": "pr", "ref": "https://github.com/o/r/pull/5", "state": "active", "note": "Follow-up"}],
            )),
            stderr="",
        )

    monkeypatch.setattr(native_associations, "run_observation_command", fake_run)
    rc = cli.main([
        "associations", "--worktree", "wt-old", "--worktrees-command", str(aw),
    ])
    assert rc == 1
    captured = capsys.readouterr()
    assert "worktree: wt-old (project: sample)" in captured.out
    assert "claimed PR obligations (1):" in captured.out
    assert "https://github.com/o/r/pull/5" in captured.out
    assert "legacy-worktree-incarnation" in captured.err


def test_associations_refuses_invalid_claimant_dir_and_bad_worktree_before_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_aw(tmp_path)
    monkeypatch.setattr(
        native_associations, "run_observation_command",
        lambda *_a, **_k: pytest.fail("peer must not run on invalid input"),
    )

    assert cli.main([
        "associations", "--claimant-dir", "relative/path",
        "--worktrees-command", str(aw), "--json",
    ]) == 1
    assert "--claimant-dir" in json.loads(capsys.readouterr().out)["error"]

    assert cli.main([
        "associations", "--worktree=-bad",
        "--worktrees-command", str(aw), "--json",
    ]) == 1
    assert "--worktree" in json.loads(capsys.readouterr().out)["error"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable script seam")
def test_real_subprocess_associations_honors_claimant_dir_and_live_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    claimant = tmp_path / "real-claimant"
    claimant.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    peer = tmp_path / "fake-aw"
    peer.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "assert str(Path.cwd().resolve()) == str(Path(os.environ['EXPECTED_CWD']).resolve())\n"
        "assert 'GIT_DIR' not in {k.upper() for k in os.environ}\n"
        "if sys.argv[1:3] == ['get', 'worktree-id']:\n"
        "    print('wt-real-1')\n"
        "elif sys.argv[1] == 'worktree-status-bundle':\n"
        "    decl = {'contract': 'companion-pr-observations-v1', 'version': 1, 'option': '--pr-associations', 'snapshot': {'schema': 'agent-worktrees.pr-snapshot', 'version': 1}}\n"
        "    if '--pr-associations' not in sys.argv:\n"
        "        print(json.dumps({'worktree_id': 'wt-real-1', 'companion_pr_observations': decl}))\n"
        "    else:\n"
        "        print(json.dumps({\n"
        "            'project': 'demo', 'worktree_id': 'wt-real-1', 'companion_pr_observations': decl,\n"
        "            'facts': {\n"
        "                'claims': {'confirmed': True, 'value': {'resources': [{'kind': 'pr', 'ref': 'https://github.com/o/x/pull/3', 'state': 'active'}]}},\n"
        "                'pr_associations': {'confirmed': True, 'value': {\n"
        "                    'schema': 'agent-worktrees.pr-associations', 'version': 1,\n"
        "                    'project': 'demo', 'worktree_id': 'wt-real-1', 'creation_nonce': 'n1',\n"
        "                    'available': True, 'complete': True, 'omitted': 0,\n"
        "                    'associations': [{'pr_id': 'a'*32, 'pr_revision': 1, 'provider': 'github', 'repo': 'o/r', 'number': 5, 'url': 'https://github.com/o/r/pull/5', 'recorded_state': 'open', 'binding': {'available': True, 'provider': 'github', 'repo': 'o/r', 'api_base': '', 'endpoint': 'github.com'}}],\n"
        "                }},\n"
        "            },\n"
        "        }))\n"
        "elif sys.argv[2:4] == ['pr-watch', 'snapshot']:\n"
        "    assert sys.argv[1] == '--project=demo'\n"
        "    print(json.dumps({'schema': 'agent-worktrees.pr-snapshot', 'version': 1, 'repo': 'o/r', 'pr': 5, 'provider': 'github', 'endpoint': 'github.com', 'api_base': '', 'pr_state': 'open', 'merged': False, 'head_sha': 'b'*40, 'base_ref': 'main', 'mergeable': True, 'checks_state': 'success', 'title': 'Demo', 'draft': False}))\n"
        "else:\n"
        "    sys.exit(2)\n",
        encoding="utf-8",
    )
    peer.chmod(peer.stat().st_mode | stat.S_IXUSR)

    monkeypatch.chdir(outside)
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "hostile/.git"))
    monkeypatch.setenv("EXPECTED_CWD", str(claimant))

    rc = cli.main([
        "associations",
        "--claimant-dir", str(claimant),
        "--live",
        "--worktrees-command", str(peer),
        "--json",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["available"] is True
    assert payload["live_complete"] is True
    assert payload["associations"][0]["live"]["snapshot"]["title"] == "Demo"
    assert payload["pr_claims"][0]["ref"] == "https://github.com/o/x/pull/3"


def test_associations_pins_suffix_to_canonical_worktree_id_and_surfaces_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_aw(tmp_path)
    seen_args: list[list[str]] = []

    def fake_run(argv: list[str], *, timeout: float, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_args.append(argv)
        if "--pr-associations" not in argv:
            return subprocess.CompletedProcess(
                argv, 0,
                stdout=json.dumps({
                    "worktree_id": "host-20261210-0431",
                    "companion_pr_observations": _COMPANION_DECL,
                }),
                stderr="",
            )
        return subprocess.CompletedProcess(
            argv, 0,
            stdout=json.dumps(_bundle(worktree_id="host-20261210-0431", associations=[])),
            stderr="",
        )

    monkeypatch.setattr(native_associations, "run_observation_command", fake_run)
    assert cli.main([
        "associations", "--worktree", "0431",
        "--worktrees-command", str(aw), "--json",
    ]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["worktree_id"] == "host-20261210-0431"
    # Step 2 must use the pinned canonical ID rather than re-resolving the suffix.
    assert "--worktree=host-20261210-0431" in seen_args[1]

    # Non-JSON stderr failure on discovery surfaces the actual stderr text.
    monkeypatch.setattr(
        native_associations, "run_observation_command",
        lambda argv, **_k: subprocess.CompletedProcess(argv, 1, stdout="", stderr="No worktree found: missing"),
    )
    assert cli.main([
        "associations", "--worktree", "missing",
        "--worktrees-command", str(aw), "--json",
    ]) == 1
    assert "No worktree found: missing" in json.loads(capsys.readouterr().out)["error"]


def test_associations_live_rejects_mismatched_api_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_aw(tmp_path)
    gitea_assoc = _assoc(repo="team/app", number=12, provider="gitea", bound=True)
    gitea_assoc["binding"] = {
        "available": True,
        "provider": "gitea",
        "repo": "team/app",
        "api_base": "https://gitea-a.example",
        "endpoint": "https://gitea-a.example",
    }

    def fake_run(argv: list[str], *, timeout: float, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[1] == "worktree-status-bundle":
            return subprocess.CompletedProcess(
                argv, 0,
                stdout=json.dumps(_bundle(worktree_id="wt-gt", associations=[gitea_assoc])),
                stderr="",
            )
        if argv[2:4] == ["pr-watch", "snapshot"]:
            return subprocess.CompletedProcess(
                argv, 0,
                stdout=_snapshot_json(
                    "team/app", 12, provider="gitea",
                    endpoint="https://gitea-b.example", api_base="https://gitea-b.example",
                ),
                stderr="",
            )
        raise AssertionError(f"unexpected argv: {argv}")

    monkeypatch.setattr(native_associations, "run_observation_command", fake_run)
    assert cli.main([
        "associations", "--worktree", "wt-gt", "--live",
        "--worktrees-command", str(aw), "--json",
    ]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["live_complete"] is False
    assert "endpoint" in payload["associations"][0]["live"]["error"]


def test_associations_live_validates_github_empty_api_base_and_preserves_path_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_aw(tmp_path)

    # 1. Public GitHub association (api_base="") must reject Enterprise snapshot and missing endpoint.
    for snap_kw, expected_err in (
        ({"endpoint": "ghe.example.com", "api_base": "https://ghe.example.com/api/v3"}, "endpoint"),
        ({"endpoint": None, "api_base": ""}, "lacks endpoint identity"),
    ):
        def fake_gh(
            argv: list[str], *, timeout: float, _kw: dict[str, Any] = snap_kw, **_k: Any,
        ) -> subprocess.CompletedProcess[str]:
            if argv[1] == "worktree-status-bundle":
                return subprocess.CompletedProcess(
                    argv, 0,
                    stdout=json.dumps(_bundle(worktree_id="wt-gh", associations=[_assoc(repo="octo/r", number=3)])),
                    stderr="",
                )
            return subprocess.CompletedProcess(
                argv, 0, stdout=_snapshot_json("octo/r", 3, provider="github", **_kw), stderr="",
            )

        monkeypatch.setattr(native_associations, "run_observation_command", fake_gh)
        assert cli.main([
            "associations", "--worktree", "wt-gh", "--live",
            "--worktrees-command", str(aw), "--json",
        ]) == 1
        out = json.loads(capsys.readouterr().out)
        assert out["live_complete"] is False
        assert expected_err in out["associations"][0]["live"]["error"]

    # 2. Case-sensitive URL path differs -> rejected; host-only case differs -> accepted.
    gitea_assoc = _assoc(repo="team/app", number=15, provider="gitea", bound=True)
    gitea_assoc["binding"] = {
        "available": True,
        "provider": "gitea",
        "repo": "team/app",
        "api_base": "https://gitea.example/OrgA",
        "endpoint": "https://gitea.example/OrgA",
    }

    def fake_case_mismatch(argv: list[str], *, timeout: float, **_k: Any) -> subprocess.CompletedProcess[str]:
        if argv[1] == "worktree-status-bundle":
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps(_bundle(worktree_id="wt-case", associations=[gitea_assoc])), stderr="",
            )
        return subprocess.CompletedProcess(
            argv, 0,
            stdout=_snapshot_json(
                "team/app", 15, provider="gitea",
                endpoint="https://gitea.example/orga", api_base="https://gitea.example/orga",
            ),
            stderr="",
        )

    monkeypatch.setattr(native_associations, "run_observation_command", fake_case_mismatch)
    assert cli.main([
        "associations", "--worktree", "wt-case", "--live",
        "--worktrees-command", str(aw), "--json",
    ]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["live_complete"] is False
    assert "endpoint" in out["associations"][0]["live"]["error"]

    def fake_host_case_ok(argv: list[str], *, timeout: float, **_k: Any) -> subprocess.CompletedProcess[str]:
        if argv[1] == "worktree-status-bundle":
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps(_bundle(worktree_id="wt-case", associations=[gitea_assoc])), stderr="",
            )
        return subprocess.CompletedProcess(
            argv, 0,
            stdout=_snapshot_json(
                "team/app", 15, provider="gitea",
                endpoint="HTTPS://GITEA.EXAMPLE/OrgA/", api_base="HTTPS://GITEA.EXAMPLE/OrgA/",
            ),
            stderr="",
        )

    monkeypatch.setattr(native_associations, "run_observation_command", fake_host_case_ok)
    assert cli.main([
        "associations", "--worktree", "wt-case", "--live",
        "--worktrees-command", str(aw), "--json",
    ]) == 0
    out_ok = json.loads(capsys.readouterr().out)
    assert out_ok["live_complete"] is True
    assert out_ok["associations"][0]["live"]["snapshot"]["endpoint"] == "HTTPS://GITEA.EXAMPLE/OrgA/"


def test_associations_live_unbound_only_exits_nonzero_and_marks_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_aw(tmp_path)

    def fake_run(argv: list[str], *, timeout: float, **_k: Any) -> subprocess.CompletedProcess[str]:
        if argv[1] == "worktree-status-bundle":
            return subprocess.CompletedProcess(
                argv, 0,
                stdout=json.dumps(_bundle(
                    worktree_id="wt-unbound",
                    associations=[_assoc(repo="octo/unregistered", number=9, bound=False, reason="target-binding-unavailable")],
                )),
                stderr="",
            )
        pytest.fail(f"unbound association must not invoke snapshot: {argv}")

    monkeypatch.setattr(native_associations, "run_observation_command", fake_run)
    assert cli.main([
        "associations", "--worktree", "wt-unbound", "--live",
        "--worktrees-command", str(aw), "--json",
    ]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["available"] is True
    assert payload["live_requested"] is True
    assert payload["live_complete"] is False
    assert payload["associations"][0]["live"] == {
        "available": False,
        "reason": "target-binding-unavailable",
    }


def test_associations_settles_owned_cleanup_error_before_next_snapshot_or_return(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_procutil.owned_process import OwnedCleanupError
    from agent_pull_requests import native_command

    aw = _fake_aw(tmp_path)
    events: list[str] = []
    attempts = {"snapshot": 0, "bundle": 0}

    def retry_snapshot(_deadline: float) -> None:
        attempts["snapshot"] += 1
        events.append(f"snapshot-retry-{attempts['snapshot']}")
        if attempts["snapshot"] == 1:
            raise TimeoutError("still settling")

    def fake_snapshot_run_command(
        argv: list[str], *, timeout: float, **_k: Any,
    ) -> subprocess.CompletedProcess[str]:
        if argv[1] == "worktree-status-bundle":
            return subprocess.CompletedProcess(
                argv, 0,
                stdout=json.dumps(_bundle(
                    worktree_id="wt-clean",
                    associations=[
                        _assoc(repo="octo/first", number=1),
                        _assoc(repo="octo/second", number=2),
                    ],
                )),
                stderr="",
            )
        if argv[2:4] == ["pr-watch", "snapshot"]:
            repo = argv[4]
            events.append(f"dispatch-{repo}")
            if repo == "octo/first":
                raise OwnedCleanupError(None, cleanup_retry=retry_snapshot)
            return subprocess.CompletedProcess(
                argv, 0, stdout=_snapshot_json(repo, 2, endpoint="github.com"), stderr="",
            )
        raise AssertionError(f"unexpected argv: {argv}")

    monkeypatch.setattr(native_command, "run_command", fake_snapshot_run_command)
    monkeypatch.setattr("agent_pull_requests.native_command.time.sleep", lambda _s: None)
    assert cli.main([
        "associations", "--worktree", "wt-clean", "--live",
        "--worktrees-command", str(aw), "--json",
    ]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["live_complete"] is False
    assert out["associations"][0]["live"]["available"] is False
    assert out["associations"][1]["live"]["available"] is True
    # Exact OwnedCleanupError for octo/first MUST settle before octo/second is dispatched.
    assert events == [
        "dispatch-octo/first",
        "snapshot-retry-1",
        "snapshot-retry-2",
        "dispatch-octo/second",
    ]

    # Bundle read OwnedCleanupError must also settle before returning.
    bundle_events: list[str] = []

    def retry_bundle(_deadline: float) -> None:
        attempts["bundle"] += 1
        bundle_events.append(f"bundle-retry-{attempts['bundle']}")

    def fake_bundle_cleanup(
        argv: list[str], *, timeout: float, **_k: Any,
    ) -> subprocess.CompletedProcess[str]:
        bundle_events.append("dispatch-bundle")
        raise OwnedCleanupError(None, cleanup_retry=retry_bundle)

    monkeypatch.setattr(native_command, "run_command", fake_bundle_cleanup)
    assert cli.main([
        "associations", "--worktree", "wt-clean",
        "--worktrees-command", str(aw), "--json",
    ]) == 1
    out_bundle = json.loads(capsys.readouterr().out)
    assert out_bundle["available"] is False
    assert bundle_events == ["dispatch-bundle", "bundle-retry-1"]


def test_associations_live_explicit_worktree_passes_bundle_project_from_unrelated_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_aw(tmp_path)
    unrelated = tmp_path / "unrelated-cwd"
    unrelated.mkdir()
    monkeypatch.chdir(unrelated)
    snapshot_argvs: list[list[str]] = []

    def fake_run(argv: list[str], *, timeout: float, **_k: Any) -> subprocess.CompletedProcess[str]:
        if argv[1] == "worktree-status-bundle":
            return subprocess.CompletedProcess(
                argv, 0,
                stdout=json.dumps(_bundle(
                    worktree_id="wt-remote-proj",
                    project="other-project",
                    associations=[_assoc(repo="octo/r", number=8, bound=True)],
                )),
                stderr="",
            )
        if argv[2:4] == ["pr-watch", "snapshot"]:
            snapshot_argvs.append(argv)
            return subprocess.CompletedProcess(
                argv, 0, stdout=_snapshot_json("octo/r", 8, endpoint="github.com"), stderr="",
            )
        raise AssertionError(f"unexpected argv: {argv}")

    monkeypatch.setattr(native_associations, "run_observation_command", fake_run)
    rc = cli.main([
        "associations", "--worktree", "wt-remote-proj", "--live",
        "--worktrees-command", str(aw), "--json",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["live_complete"] is True
    assert len(snapshot_argvs) == 1
    assert snapshot_argvs[0][1] == "--project=other-project"


def test_associations_live_marks_incomplete_when_discovery_unavailable_or_truncated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_aw(tmp_path)

    # 1. Truncated discovery (omitted > 0, complete=False) must report live_complete=False and exit 1.
    def fake_truncated(argv: list[str], *, timeout: float, **_k: Any) -> subprocess.CompletedProcess[str]:
        if argv[1] == "worktree-status-bundle":
            return subprocess.CompletedProcess(
                argv, 0,
                stdout=json.dumps(_bundle(
                    worktree_id="wt-trunc",
                    associations=[_assoc(repo="octo/r", number=1, bound=True)],
                    complete=False,
                    omitted=3,
                )),
                stderr="",
            )
        return subprocess.CompletedProcess(
            argv, 0, stdout=_snapshot_json("octo/r", 1, endpoint="github.com"), stderr="",
        )

    monkeypatch.setattr(native_associations, "run_observation_command", fake_truncated)
    assert cli.main([
        "associations", "--worktree", "wt-trunc", "--live",
        "--worktrees-command", str(aw), "--json",
    ]) == 1
    trunc_out = json.loads(capsys.readouterr().out)
    assert trunc_out["available"] is True
    assert trunc_out["complete"] is False
    assert trunc_out["omitted"] == 3
    assert trunc_out["live_requested"] is True
    assert trunc_out["live_complete"] is False
    assert trunc_out["associations"][0]["live"]["available"] is True

    # 2. Unavailable association fact under --live must also report live_complete=False and exit 1.
    def fake_unavail(argv: list[str], *, timeout: float, **_k: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            argv, 0,
            stdout=json.dumps(_bundle(
                worktree_id="wt-unavail",
                available=False,
                complete=False,
                reason="record-changed",
            )),
            stderr="",
        )

    monkeypatch.setattr(native_associations, "run_observation_command", fake_unavail)
    assert cli.main([
        "associations", "--worktree", "wt-unavail", "--live",
        "--worktrees-command", str(aw), "--json",
    ]) == 1
    unavail_out = json.loads(capsys.readouterr().out)
    assert unavail_out["available"] is False
    assert unavail_out["live_requested"] is True
    assert unavail_out["live_complete"] is False


def test_associations_preserves_resource_claim_fields_and_fails_closed_for_producer_or_opaque_claims(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_aw(tmp_path)

    def fake_run(argv: list[str], *, timeout: float, **_k: Any) -> subprocess.CompletedProcess[str]:
        if argv[1] == "worktree-status-bundle":
            return subprocess.CompletedProcess(
                argv, 0,
                stdout=json.dumps(_bundle(
                    worktree_id="wt-claims",
                    claims=[
                        {
                            "kind": "pr",
                            "ref": "https://example.org/org/repo/pulls/1",
                            "state": "active",
                            "created_at": "2026-12-10T18:00:00+00:00",
                            "claim_nonce": "nonce-abc123",
                            "handoff_bundle": "bundle-1",
                            "note": "Live claim from ResourceClaim.to_dict()",
                        },
                        {
                            "kind": "pr",
                            "ref": "https://example.org/org/repo/pulls/2",
                            "state": "released",
                            "metadata_opaque": True,
                        },
                        {
                            "kind": "pr",
                            "ref": "https://example.org/org/repo/pulls/3",
                            "state": "released",
                            "producer": {"version": 1, "phase": "bound"},
                        },
                        {
                            "kind": "pr",
                            "ref": "https://example.org/org/repo/pulls/4",
                            "state": "released",
                            "producer": {"error": "invalid-producer-metadata"},
                        },
                        {
                            "kind": "pr",
                            "ref": "https://example.org/org/repo/pulls/5",
                            "state": "released",
                            "producer": {"version": 1, "phase": "closed"},
                        },
                        {
                            "kind": "pr",
                            "ref": "https://example.org/org/repo/pulls/6",
                            "state": "released",
                            "producer": {"version": 1, "phase": []},
                        },
                        {
                            "kind": "pr",
                            "ref": "https://example.org/org/repo/pulls/7",
                            "state": "released",
                            "producer": {"version": 1, "phase": {}},
                        },
                    ],
                )),
                stderr="",
            )
        raise AssertionError(f"unexpected argv: {argv}")

    monkeypatch.setattr(native_associations, "run_observation_command", fake_run)
    assert cli.main([
        "associations", "--worktree", "wt-claims",
        "--worktrees-command", str(aw), "--json",
    ]) == 0
    payload = json.loads(capsys.readouterr().out)
    claims = payload["pr_claims"]
    assert len(claims) == 7

    assert claims[0]["held"] is True
    assert claims[0]["created_at"] == "2026-12-10T18:00:00+00:00"
    assert claims[0]["claim_nonce"] == "nonce-abc123"
    assert claims[0]["handoff_bundle"] == "bundle-1"
    assert claims[0]["note"] == "Live claim from ResourceClaim.to_dict()"

    assert claims[1]["held"] is True
    assert claims[1]["metadata_opaque"] is True

    assert claims[2]["held"] is True
    assert claims[2]["producer"] == {"version": 1, "phase": "bound"}

    assert claims[3]["held"] is True
    assert claims[3]["producer"] == {"error": "invalid-producer-metadata"}

    # Terminal producer receipt without verified subject binding / authoritative settlement stays held.
    assert claims[4]["held"] is True
    assert claims[4]["producer"] == {"version": 1, "phase": "closed"}

    # Non-string / unhashable phase values must not raise TypeError and remain held.
    assert claims[5]["held"] is True
    assert claims[5]["producer"] == {"version": 1, "phase": []}
    assert claims[6]["held"] is True
    assert claims[6]["producer"] == {"version": 1, "phase": {}}

