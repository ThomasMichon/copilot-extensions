"""Typed provider reads compose with real, private fenced Git publication."""
from __future__ import annotations

import base64
from dataclasses import replace
from io import BytesIO
import json
from pathlib import Path
import sys
import time
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request

import pytest

from agent_procutil.owned_process import OwnedCleanupError
from agent_worktrees import __main__ as cli, config as cfg, front_door_cli, git_ops, output
from agent_worktrees import pr_cli, pr_config, pr_worker_config
from agent_worktrees import pr_source_publication as source
from agent_worktrees.providers.azure_devops import AzureDevOpsProvider
from agent_worktrees.providers import azure_devops, azure_observation_reads
from test_pr_source_publication import publication as publication

pytestmark = pytest.mark.timeout(120)


class Response(BytesIO):
    status = 200
    headers: dict[str, str] = {}


def publish(p: SimpleNamespace, **overrides: Any) -> dict[str, Any]:
    return source.publish_source(
        p.wid, p.caller, target_repo=p.repo, workspace=p.workspace, branch=p.branch,
        expected_head=p.head, **overrides,
    )


def remote_head(p: SimpleNamespace) -> str:
    return git_ops.git(
        "--git-dir", str(p.remote), "rev-parse", "--verify", f"refs/heads/{p.branch}",
        cwd=p.remote, check=False,
    ).stdout.strip()


@pytest.fixture
def typed_ado_publication(publication: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    p = publication
    p.target = replace(p.target, pr=replace(
        p.target.pr, provider="azure-devops", api_base="https://dev.azure.com/example",
        repository=p.repo,
    ))
    monkeypatch.setattr(pr_config, "resolve_repo_config_for_slug", lambda config, *_:
                        SimpleNamespace(resolved=True, repo_config=config.explicit_pr_target or p.target))
    monkeypatch.setattr(AzureDevOpsProvider, "_auth_header",
                        lambda *_: pytest.fail("typed selection fell back to ambient authentication"))
    monkeypatch.setattr(azure_devops, "run_cli",
                        lambda *_a, **_kw: pytest.fail("typed credentials entered process arguments"))
    p.requests = []
    p.mismatch_at = None

    def request(request: Request, *, timeout: float) -> Response:
        assert request.get_method() == "GET" and 0 < timeout <= 20
        branch = parse_qs(urlsplit(request.full_url).query)["filter"][0]
        sha = git_ops.git("--git-dir", str(p.remote), "rev-parse", "--verify", "refs/" + branch,
                          cwd=p.remote).stdout.strip()
        p.requests.append((branch, "Authorization: " + str(request.get_header("Authorization"))))
        if len(p.requests) == p.mismatch_at:
            sha = "b" * 40
        return Response(json.dumps({"value": [{"name": "refs/" + branch, "objectId": sha}]}).encode())

    monkeypatch.setattr(azure_observation_reads, "build_opener",
                        lambda *_: SimpleNamespace(open=request))
    p.material = lambda: SimpleNamespace(
        token="synthetic-observe-secret", expires_at=time.time() + 60,
        forge=SimpleNamespace(provider="azure-devops", api_base=p.target.pr.api_base,
                              repository=p.repo, permission="observe", authentication="bearer"),
    )
    return p


@pytest.mark.parametrize("authentication", ["bearer", "basic"])
def test_typed_source_push_preserves_git_transport_and_independently_reads_provider(
    typed_ado_publication: SimpleNamespace, authentication: str,
) -> None:
    p = typed_ado_publication

    def credential() -> Any:
        material = p.material()
        material.forge.authentication = authentication
        return material

    result = publish(p, credential_source=credential)
    assert result["ok"] and result["provider_observed_head"] == remote_head(p) == p.head, result
    expected = ("Bearer synthetic-observe-secret" if authentication == "bearer" else
                "Basic " + base64.b64encode(b":synthetic-observe-secret").decode())
    assert p.requests == [
        ("heads/master", "Authorization: " + expected),
        ("heads/" + p.branch, "Authorization: " + expected),
    ]


@pytest.mark.parametrize("failure", ["wrong-target", "expired", "denied", "write-permission"])
def test_typed_preflight_refuses_before_source_mutation(
    typed_ado_publication: SimpleNamespace, failure: str,
) -> None:
    p = typed_ado_publication

    def credential() -> Any:
        material = p.material()
        if failure == "wrong-target":
            material.forge.repository = "other/repository"
        elif failure == "expired":
            material.expires_at = 0
        elif failure == "write-permission":
            material.forge.permission = "mutate"
        else:
            raise RuntimeError("synthetic-observe-secret")
        return material

    result = publish(p, credential_source=credential)
    assert not result["ok"] and result["publication_state"] == "not_pushed"
    assert not remote_head(p) and not p.requests
    assert "synthetic-observe-secret" not in repr(result)


def test_typed_readback_loss_preserves_pushed_outcome_without_replaying(
    typed_ado_publication: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    p = typed_ado_publication
    transport = git_ops.push
    pushes: list[tuple[Any, ...]] = []

    def push(*args: Any, **kwargs: Any) -> git_ops.PushResult:
        pushes.append(args)
        return transport(*args, **kwargs)

    def credential() -> Any:
        if p.requests:
            raise RuntimeError("synthetic-observe-secret")
        return p.material()

    monkeypatch.setattr(git_ops, "push", push)
    result = publish(p, credential_source=credential)
    assert not result["ok"] and result["publication_state"] == "pushed"
    assert len(pushes) == 1 and remote_head(p) == p.head
    assert "synthetic-observe-secret" not in repr(result)


@pytest.mark.parametrize("changed", ["base", "source"])
def test_typed_provider_disagreement_cannot_confirm_source(
    typed_ado_publication: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, changed: str,
) -> None:
    p = typed_ado_publication
    p.mismatch_at = 1 if changed == "base" else 2
    result = publish(p, credential_source=p.material)
    assert not result["ok"]
    if changed == "base":
        assert result["publication_state"] == "not_pushed" and not remote_head(p)
        assert "target base differs" in result["error"]
    else:
        assert result["publication_state"] == "pushed" and remote_head(p) == p.head
        assert result["provider_observed_head"] == "b" * 40
        assert "provider head readback differs" in result["error"]


def test_typed_cli_uses_real_credential_command_without_rewriting_worker_policy(
    typed_ado_publication: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    p = typed_ado_publication
    policy = tmp_path / "worker-author.json"
    pr_worker_config.export_config(
        p.repo, p.target, str(p.workspace), "origin/master", policy, include_author=True,
    )
    original = policy.read_bytes()
    value = {
        "schema": "fleet-manager.forge-credential", "version": 1,
        "token": "synthetic-observe-secret", "expires_at": time.time() + 60,
        "forge": vars(p.material().forge),
    }
    helper = tmp_path / "credential.py"
    helper.write_text("print(" + repr(json.dumps(value)) + ")\n", encoding="utf-8")
    monkeypatch.setattr(front_door_cli, "resolve_invocation_project", lambda *args: True)
    monkeypatch.setattr(
        cfg, "load_config", lambda path=None, **options:
        p.caller if path is None else cfg._load_config_uncached(path, **options),
    )
    monkeypatch.setattr(pr_cli, "require_claimant_worktree", lambda *_: (p.wid, ""))
    with output.capture_json_output() as capture:
        code = cli.main([
            "pr-push", "--repo", p.repo, "--workspace", str(p.workspace), "--branch", p.branch,
            "--expected-head", p.head, "--config", str(policy), "--credential-command",
            json.dumps([sys.executable, str(helper)]), "--json",
        ])
    result = json.loads(capture.getvalue())
    assert code == 0 and result["provider_observed_head"] == remote_head(p) == p.head, result
    assert policy.read_bytes() == original and "synthetic-observe-secret" not in capture.getvalue()


def test_typed_branch_read_normalizes_the_native_endpoint(typed_ado_publication: SimpleNamespace) -> None:
    p = typed_ado_publication
    result = AzureDevOpsProvider().observe_branch(
        p.repo, "master", api_base=p.target.pr.api_base + "/", credential_source=p.material,
    )
    assert result["head_sha"] and p.requests[0][0] == "heads/master"


@pytest.mark.parametrize("phase", ["preflight", "readback"])
@pytest.mark.parametrize("settled", [False, True])
def test_helper_cleanup_retains_custody_and_publication_outcome(
    typed_ado_publication: SimpleNamespace, phase: str, settled: bool,
) -> None:
    p = typed_ado_publication
    retries: list[float] = []
    job = object()

    def retry(deadline: float) -> None:
        assert time.monotonic() < deadline <= time.monotonic() + 2
        retries.append(deadline)
        if not settled:
            raise TimeoutError("synthetic cleanup remains unconfirmed")

    failure = OwnedCleanupError(None, job=job, cleanup_retry=retry)

    def credential() -> Any:
        if len(p.requests) == (0 if phase == "preflight" else 1):
            raise failure
        return p.material()

    if settled:
        result = publish(p, credential_source=credential)
        assert not result["ok"] and "cleanup is now confirmed" in result["error"]
    else:
        with pytest.raises(OwnedCleanupError) as retained:
            publish(p, credential_source=credential)
        assert retained.value is failure and retained.value.job is job
        result = getattr(retained.value, "publication_result")
    assert len(retries) == 1
    assert result["publication_state"] == ("not_pushed" if phase == "preflight" else "pushed")
    if phase == "readback":
        assert result["observed_head"] == remote_head(p) == p.head
    else:
        assert not remote_head(p)
