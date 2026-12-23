"""Tests for PR 1: master-binding checkout-free ADO resolution, ADO sign-in guard, and direct fallback."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_pull_requests import dynamic_subscriptions_cli, protocol_azure_devops, protocol_base, standalone_cli
from agent_pull_requests.master_federation import MasterUnavailableError
from agent_pull_requests.repo_config import ResolvedRepoConfig
from agent_pull_requests.standalone_subscriptions import refine_config_from_master
from agent_pull_requests.watch_contract import PRSnapshot


class _FakeMasterClient:
    def __init__(
        self,
        *,
        target: str | None = "ado-sample",
        provider: str = "azure-devops",
        endpoint: str = "https://exampleorg.visualstudio.com",
        repo: str = "My Project/my-repo",
        fetch_error: MasterUnavailableError | None = None,
        resolve_error: Exception | None = None,
    ) -> None:
        self._target = target
        self._provider = provider
        self._endpoint = endpoint
        self._repo = repo
        self._fetch_error = fetch_error
        self._resolve_error = resolve_error

    def for_repo(self, _repo: str) -> _FakeMasterClient:
        return self

    def resolve_target(self, _repo: str, **_kw: Any) -> str | None:
        if self._resolve_error is not None:
            raise self._resolve_error
        return self._target

    def supports_dynamic_subscriptions(self) -> bool:
        return False

    def _binding(self, _target: str, **_kw: Any) -> Any:
        return SimpleNamespace(
            provider=self._provider,
            endpoint=self._endpoint,
            repo=self._repo,
            refresh_hint_supported=False,
        )

    def covers(self, _repo: str) -> bool:
        return self._target is not None

    def fetch_pr(
        self, _repo: str, _number: int, *, expected_provider: str | None = None,
    ) -> tuple[PRSnapshot, dict[str, Any]]:
        _ = expected_provider
        if self._fetch_error is not None:
            raise self._fetch_error
        snap = PRSnapshot(
            pr_state="open",
            merged=False,
            head_sha="a" * 40,
            mergeable="MERGEABLE",
            review_decision="",
            checks_state="success",
            updated_at="2026-12-22T00:00:00Z",
            provider=self._provider,
        )
        return snap, {"repo": self._repo, "number": _number, "state": "OPEN", "source": "master"}


def test_refine_config_from_master_adopts_spaced_ado_and_trusts_master_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeMasterClient()
    monkeypatch.setattr(
        "agent_pull_requests.master_cli.resolve_client_for_args",
        lambda *_a, **_k: client,
    )
    inferred = ResolvedRepoConfig(
        repo="My Project/my-repo",
        protocol="github",
        perspective="reviewer",
        api_base="",
        source="inferred",
        binding_concrete=False,
    )
    refined, _ = refine_config_from_master(
        SimpleNamespace(protocol=None, api_base=None, master_config=None),
        "My Project/my-repo",
        inferred,
        state_root=tmp_path,
    )
    assert refined.protocol == "azure-devops"
    assert refined.api_base == "https://exampleorg.visualstudio.com"
    assert refined.source == "master"
    assert refined.binding_concrete is True

    # Explicit matching --protocol/--api-base (equivalent dev.azure.com org alias) also promotes source="master".
    explicit_inferred = ResolvedRepoConfig(
        repo="My Project/my-repo",
        protocol="azure-devops",
        perspective="reviewer",
        api_base="https://dev.azure.com/exampleorg",
        source="inferred",
        binding_concrete=True,
    )
    promoted, _ = refine_config_from_master(
        SimpleNamespace(
            protocol="azure-devops",
            api_base="https://dev.azure.com/exampleorg",
            master_config=None,
        ),
        "My Project/my-repo",
        explicit_inferred,
        state_root=tmp_path,
    )
    assert promoted.source == "master"
    assert promoted.api_base == "https://dev.azure.com/exampleorg"

    # Explicit mismatched --api-base must NOT be promoted to source="master".
    mismatched = ResolvedRepoConfig(
        repo="My Project/my-repo",
        protocol="azure-devops",
        perspective="reviewer",
        api_base="https://dev.azure.com/otherorg",
        source="inferred",
        binding_concrete=True,
    )
    untouched, _ = refine_config_from_master(
        SimpleNamespace(
            protocol="azure-devops",
            api_base="https://dev.azure.com/otherorg",
            master_config=None,
        ),
        "My Project/my-repo",
        mismatched,
        state_root=tmp_path,
    )
    assert untouched.source == "inferred"


def test_refine_config_from_master_survives_outage_only_for_concrete_bindings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    broken = _FakeMasterClient(
        resolve_error=MasterUnavailableError("master_unreachable", "connection refused"),
    )
    monkeypatch.setattr(
        "agent_pull_requests.master_cli.resolve_client_for_args",
        lambda *_a, **_k: broken,
    )
    # Unbound (binding_concrete=False) target MUST fail closed rather than silently defaulting to public github.com:
    unbound = ResolvedRepoConfig(
        repo="owner/repo",
        protocol="github",
        perspective="author",
        source="inferred",
        binding_concrete=False,
    )
    with pytest.raises(MasterUnavailableError) as exc_info:
        refine_config_from_master(
            SimpleNamespace(protocol=None, api_base=None, master_config=None),
            "owner/repo",
            unbound,
            state_root=tmp_path,
        )
    assert exc_info.value.code == "master_unreachable"

    # Concrete local/explicit binding (binding_concrete=True) survives outage cleanly for direct fallback:
    concrete = ResolvedRepoConfig(
        repo="owner/repo",
        protocol="github",
        perspective="author",
        api_base="",
        source="inferred",
        binding_concrete=True,
    )
    out, _ = refine_config_from_master(
        SimpleNamespace(protocol=None, api_base=None, master_config=None),
        "owner/repo",
        concrete,
        state_root=tmp_path,
    )
    assert out == concrete


def test_resolve_driver_token_accepts_master_bound_ado_and_refuses_inferred(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AZURE_DEVOPS_EXT_PAT", "test-pat-value")
    master_cfg = ResolvedRepoConfig(
        repo="My Project/my-repo",
        protocol="azure-devops",
        perspective="reviewer",
        api_base="https://exampleorg.visualstudio.com",
        source="master",
        binding_concrete=True,
    )
    tok = protocol_base.resolve_driver_token(master_cfg)
    assert tok.value == "test-pat-value"
    assert tok.auth_kind == "basic-pat"

    inferred_cfg = ResolvedRepoConfig(
        repo="My Project/my-repo",
        protocol="azure-devops",
        perspective="reviewer",
        api_base="https://exampleorg.visualstudio.com",
        source="inferred",
        binding_concrete=True,
    )
    with pytest.raises(protocol_base.ProtocolError, match="refusing ambient Azure DevOps credentials"):
        protocol_base.resolve_driver_token(inferred_cfg)


def test_ado_driver_suppresses_fedauth_redirect_and_rejects_signin_html(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = protocol_azure_devops.AzureDevOpsProtocolDriver()
    token = protocol_base.ResolvedToken(value="tok", auth_kind="bearer")
    headers = driver._headers(token)
    assert headers.get("X-TFS-FedAuthRedirect") == "Suppress"

    monkeypatch.setattr(
        protocol_azure_devops,
        "http_json_request",
        lambda *_a, **_k: (203, "<html>Sign in</html>", {"content-type": "text/html; charset=utf-8"}),
    )
    with pytest.raises(protocol_base.ProtocolError, match="sign-in page") as exc_203:
        driver._request("GET", "https://dev.azure.com/exampleorg/_apis/connectionData", token=token)
    assert exc_203.value.transient is False
    assert exc_203.value.http_status == 203

    monkeypatch.setattr(
        protocol_azure_devops,
        "http_json_request",
        lambda *_a, **_k: (200, "<html>Login</html>", {"content-type": "text/html"}),
    )
    with pytest.raises(protocol_base.ProtocolError, match="sign-in page") as exc_html:
        driver._request("GET", "https://dev.azure.com/exampleorg/_apis/connectionData", token=token)
    assert exc_html.value.transient is False
    assert exc_html.value.http_status == 200


@pytest.mark.parametrize(
    "error_code",
    ["master_timeout", "master_unreachable", "master_inventory_incomplete", "master_pr_not_found"],
)
def test_run_status_falls_back_to_direct_driver_on_master_availability_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error_code: str,
) -> None:
    failing_master = _FakeMasterClient(
        provider="github",
        endpoint="https://github.com",
        repo="owner/sample",
        fetch_error=MasterUnavailableError(error_code, "master degraded", retryable=True),
    )
    monkeypatch.setattr(
        "agent_pull_requests.master_cli.resolve_client_for_args",
        lambda *_a, **_k: failing_master,
    )
    monkeypatch.setattr(
        standalone_cli,
        "resolve_pr_target",
        lambda *_a, **_k: (
            "owner/sample",
            42,
            ResolvedRepoConfig(
                repo="owner/sample",
                protocol="github",
                perspective="reviewer",
                source="repos.yaml",
                binding_concrete=True,
            ),
        ),
    )

    class _FakeDriver:
        def get_status(self, repo: str, number: int, *, config: ResolvedRepoConfig) -> dict[str, Any]:
            _ = config
            return {
                "repo": repo,
                "number": number,
                "state": "OPEN",
                "headRefOid": "b" * 40,
                "provider": "github",
                "transport": "direct-github",
            }

    monkeypatch.setattr(standalone_cli, "get_protocol_driver", lambda _p: _FakeDriver())
    args = argparse.Namespace(
        repo="owner/sample",
        number=42,
        all=False,
        no_live=False,
        threads=False,
        resolve_threads=False,
        json=True,
        out_format=None,
        protocol=None,
        perspective="reviewer",
        api_base=None,
        master_config=None,
        claimant_dir=None,
        project=None,
    )
    rc = standalone_cli.run_status(args, state_root=tmp_path)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["transport"] == "direct-github"
    assert payload["master_fallback_reason"] == error_code
    assert payload["headRefOid"] == "b" * 40


@pytest.mark.parametrize("security_code", ["master_identity_mismatch", "master_redirect_refused"])
def test_run_status_fails_closed_on_master_security_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    security_code: str,
) -> None:
    bad_master = _FakeMasterClient(
        provider="github",
        endpoint="https://github.com",
        repo="owner/sample",
        fetch_error=MasterUnavailableError(security_code, "spoofed identity"),
    )
    monkeypatch.setattr(
        "agent_pull_requests.master_cli.resolve_client_for_args",
        lambda *_a, **_k: bad_master,
    )
    monkeypatch.setattr(
        standalone_cli,
        "resolve_pr_target",
        lambda *_a, **_k: (
            "owner/sample",
            42,
            ResolvedRepoConfig(
                repo="owner/sample",
                protocol="github",
                perspective="reviewer",
                source="repos.yaml",
                binding_concrete=True,
            ),
        ),
    )
    monkeypatch.setattr(
        standalone_cli,
        "get_protocol_driver",
        lambda _p: (_ for _ in ()).throw(AssertionError("must not fall back on security error")),
    )
    args = argparse.Namespace(
        repo="owner/sample",
        number=42,
        all=False,
        no_live=False,
        threads=False,
        resolve_threads=False,
        json=True,
        out_format=None,
        protocol=None,
        perspective="reviewer",
        api_base=None,
        master_config=None,
        claimant_dir=None,
        project=None,
    )
    rc = standalone_cli.run_status(args, state_root=tmp_path)
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert security_code in payload["error"]


def test_run_wait_falls_back_to_direct_snapshot_when_master_times_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    failing_master = _FakeMasterClient(
        provider="azure-devops",
        endpoint="https://exampleorg.visualstudio.com",
        repo="My Project/my-repo",
        fetch_error=MasterUnavailableError("master_timeout", "timed out", retryable=True),
    )
    monkeypatch.setattr(
        "agent_pull_requests.master_cli.resolve_client_for_args",
        lambda *_a, **_k: failing_master,
    )
    monkeypatch.setattr(
        standalone_cli,
        "resolve_pr_target",
        lambda *_a, **_k: (
            "My Project/my-repo",
            77,
            ResolvedRepoConfig(
                repo="My Project/my-repo",
                protocol="azure-devops",
                perspective="reviewer",
                api_base="https://exampleorg.visualstudio.com",
                source="master",
                binding_concrete=True,
            ),
        ),
    )

    class _FakeAdoDriver:
        def get_snapshot(self, _repo: str, _number: int, *, config: ResolvedRepoConfig) -> PRSnapshot:
            _ = config
            return PRSnapshot(
                pr_state="closed",
                merged=True,
                head_sha="c" * 40,
                mergeable="MERGEABLE",
                review_decision="APPROVED",
                checks_state="success",
                updated_at="2026-12-22T00:00:00Z",
                provider="azure-devops",
            )

    monkeypatch.setattr(standalone_cli, "get_protocol_driver", lambda _p: _FakeAdoDriver())
    args = argparse.Namespace(
        repo="My Project/my-repo",
        number=77,
        interval=0.0,
        timeout=5.0,
        until="merged",
        since=None,
        json=True,
        protocol=None,
        perspective="reviewer",
        api_base=None,
        master_config=None,
        claimant_dir=None,
        project=None,
    )
    rc = standalone_cli.run_wait(args, state_root=tmp_path, sleep_fn=lambda _s: None)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["transport"] == "direct-azure-devops"
    assert payload["master_fallback_reason"] == "master_timeout"
    assert payload["transitions"] == ["merged"]


def test_subscriptions_resolve_config_adopts_master_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    client = _FakeMasterClient()
    monkeypatch.setattr(
        "agent_pull_requests.master_cli.resolve_client_for_args",
        lambda *_a, **_k: client,
    )
    args = argparse.Namespace(
        repo="My Project/my-repo",
        project=None,
        perspective="reviewer",
        protocol=None,
        api_base=None,
        verb="threads",
        local_only=False,
        master_config=None,
        json=True,
    )
    rc = dynamic_subscriptions_cli._cmd_resolve_config(args, lambda: tmp_path)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["protocol"] == "azure-devops"
    assert payload["api_base"] == "https://exampleorg.visualstudio.com"
    assert payload["source"] == "master"


def test_refine_config_from_master_respects_concrete_inferred_provider_and_org(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A concrete source='inferred' binding (checkout remote or 3-part ADO slug) must not be overridden."""
    client = _FakeMasterClient(
        provider="azure-devops",
        endpoint="https://exampleorg.visualstudio.com",
        repo="My Project/my-repo",
    )
    monkeypatch.setattr(
        "agent_pull_requests.master_cli.resolve_client_for_args",
        lambda *_a, **_k: client,
    )
    # No CLI --protocol/--api-base flags, but config is already concrete from a 3-part slug on otherorg:
    concrete_other_org = ResolvedRepoConfig(
        repo="My Project/my-repo",
        protocol="azure-devops",
        perspective="author",
        api_base="https://dev.azure.com/otherorg",
        source="inferred",
        binding_concrete=True,
    )
    kept, _ = refine_config_from_master(
        SimpleNamespace(protocol=None, api_base=None, master_config=None),
        "My Project/my-repo",
        concrete_other_org,
        state_root=tmp_path,
    )
    assert kept.source == "inferred"
    assert kept.api_base == "https://dev.azure.com/otherorg"

    # Concrete checkout-derived GitHub binding must not be silently redirected to ADO:
    concrete_gh = ResolvedRepoConfig(
        repo="My Project/my-repo",
        protocol="github",
        perspective="author",
        api_base="",
        source="inferred",
        binding_concrete=True,
    )
    kept_gh, _ = refine_config_from_master(
        SimpleNamespace(protocol=None, api_base=None, master_config=None),
        "My Project/my-repo",
        concrete_gh,
        state_root=tmp_path,
    )
    assert kept_gh.protocol == "github"
    assert kept_gh.source == "inferred"

    # Matching concrete ADO org (dev.azure.com alias for visualstudio.com) IS safely promoted:
    concrete_same_org = ResolvedRepoConfig(
        repo="My Project/my-repo",
        protocol="azure-devops",
        perspective="reviewer",
        api_base="https://dev.azure.com/exampleorg",
        source="inferred",
        binding_concrete=True,
    )
    promoted, _ = refine_config_from_master(
        SimpleNamespace(protocol=None, api_base=None, master_config=None),
        "My Project/my-repo",
        concrete_same_org,
        state_root=tmp_path,
    )
    assert promoted.source == "master"
    assert promoted.api_base == "https://dev.azure.com/exampleorg"


def test_refine_config_and_resolve_config_reject_mismatched_master_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stale_client = _FakeMasterClient(
        provider="azure-devops",
        endpoint="https://exampleorg.visualstudio.com",
        repo="Different Project/other-repo",
    )
    monkeypatch.setattr(
        "agent_pull_requests.master_cli.resolve_client_for_args",
        lambda *_a, **_k: stale_client,
    )
    inferred = ResolvedRepoConfig(
        repo="My Project/my-repo",
        protocol="github",
        perspective="reviewer",
        source="inferred",
        binding_concrete=False,
    )
    with pytest.raises(MasterUnavailableError) as exc_info:
        refine_config_from_master(
            SimpleNamespace(protocol=None, api_base=None, master_config=None),
            "My Project/my-repo",
            inferred,
            state_root=tmp_path,
        )
    assert exc_info.value.code == "master_identity_mismatch"

    # subscriptions resolve-config catches MasterUnavailableError and emits ok=False cleanly:
    args = argparse.Namespace(
        repo="My Project/my-repo",
        project=None,
        perspective="reviewer",
        protocol=None,
        api_base=None,
        verb="threads",
        local_only=False,
        master_config=None,
        json=True,
    )
    rc = dynamic_subscriptions_cli._cmd_resolve_config(args, lambda: tmp_path)
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert "master_identity_mismatch" in payload["error"]


def test_run_wait_bypasses_stale_daemon_cache_during_master_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    failing_master = _FakeMasterClient(
        provider="azure-devops",
        endpoint="https://exampleorg.visualstudio.com",
        repo="My Project/my-repo",
        fetch_error=MasterUnavailableError("master_timeout", "timed out", retryable=True),
    )
    monkeypatch.setattr(
        "agent_pull_requests.master_cli.resolve_client_for_args",
        lambda *_a, **_k: failing_master,
    )
    monkeypatch.setattr(
        standalone_cli,
        "resolve_pr_target",
        lambda *_a, **_k: (
            "My Project/my-repo",
            77,
            ResolvedRepoConfig(
                repo="My Project/my-repo",
                protocol="azure-devops",
                perspective="reviewer",
                api_base="https://exampleorg.visualstudio.com",
                source="master",
                binding_concrete=True,
            ),
        ),
    )

    daemon_calls: list[str] = []

    def _stale_daemon(kind: str, _payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        daemon_calls.append(kind)
        if kind == "cached_snapshot":
            return {
                "ok": True,
                "snapshot": {
                    "pr_state": "open",
                    "merged": False,
                    "head_sha": "c" * 40,
                    "mergeable": "MERGEABLE",
                    "review_decision": "",
                    "checks_state": "pending",
                    "updated_at": "2026-12-20T00:00:00Z",
                    "provider": "azure-devops",
                },
            }
        return {"ok": True}

    class _LiveMergedDriver:
        def get_snapshot(self, _repo: str, _number: int, *, config: ResolvedRepoConfig) -> PRSnapshot:
            _ = config
            return PRSnapshot(
                pr_state="closed",
                merged=True,
                head_sha="c" * 40,
                mergeable="MERGEABLE",
                review_decision="APPROVED",
                checks_state="success",
                updated_at="2026-12-22T00:00:00Z",
                provider="azure-devops",
            )

    monkeypatch.setattr(standalone_cli, "get_protocol_driver", lambda _p: _LiveMergedDriver())
    args = argparse.Namespace(
        repo="My Project/my-repo",
        number=77,
        interval=0.0,
        timeout=5.0,
        until="merged",
        since=None,
        json=True,
        protocol=None,
        perspective="reviewer",
        api_base=None,
        master_config=None,
        claimant_dir=None,
        project=None,
    )
    rc = standalone_cli.run_wait(
        args, watch_request=_stale_daemon, state_root=tmp_path, sleep_fn=lambda _s: None,
    )
    assert rc == 0
    assert "cached_snapshot" not in daemon_calls
    payload = json.loads(capsys.readouterr().out)
    assert payload["transport"] == "direct-azure-devops"
    assert payload["master_fallback_reason"] == "master_timeout"
    assert payload["transitions"] == ["merged"]


def test_concrete_public_github_checkout_is_not_redirected_to_ghe_master(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ghe_master = _FakeMasterClient(
        provider="github",
        endpoint="https://ghe.example.test/api/v3",
        repo="org/shared-slug",
    )
    monkeypatch.setattr(
        "agent_pull_requests.master_cli.resolve_client_for_args",
        lambda *_a, **_k: ghe_master,
    )
    # Checkout-derived public github.com has binding_concrete=True, api_base="", source="inferred":
    public_checkout = ResolvedRepoConfig(
        repo="org/shared-slug",
        protocol="github",
        perspective="author",
        api_base="",
        source="inferred",
        binding_concrete=True,
    )
    kept, _ = refine_config_from_master(
        SimpleNamespace(protocol=None, api_base=None, master_config=None),
        "org/shared-slug",
        public_checkout,
        state_root=tmp_path,
    )
    assert kept.protocol == "github"
    assert kept.api_base == ""
    assert kept.source == "inferred"

    # Explicit provider-only selector (--protocol github without --api-base) may still discover GHE endpoint:
    discovered, _ = refine_config_from_master(
        SimpleNamespace(protocol="github", api_base=None, master_config=None),
        "org/shared-slug",
        public_checkout,
        state_root=tmp_path,
    )
    assert discovered.protocol == "github"
    assert discovered.api_base == "https://ghe.example.test/api/v3"
    assert discovered.source == "master"


def test_for_repo_credential_error_falls_back_cleanly_in_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class _CredFailMaster:
        def __init__(self) -> None:
            self.for_repo_calls = 0

        def for_repo(self, _repo: str) -> Any:
            self.for_repo_calls += 1
            raise MasterUnavailableError(
                "master_credential_unavailable", "no credential_command configured",
            )

    cred_master = _CredFailMaster()
    monkeypatch.setattr(
        "agent_pull_requests.master_cli.resolve_client_for_args",
        lambda *_a, **_k: cred_master,
    )
    monkeypatch.setattr(
        standalone_cli,
        "resolve_pr_target",
        lambda *_a, **_k: (
            "owner/sample",
            9,
            ResolvedRepoConfig(
                repo="owner/sample",
                protocol="github",
                perspective="reviewer",
                source="repos.yaml",
                binding_concrete=True,
            ),
        ),
    )

    class _FakeDriver:
        def get_status(self, repo: str, number: int, *, config: ResolvedRepoConfig) -> dict[str, Any]:
            _ = config
            return {
                "repo": repo,
                "number": number,
                "state": "OPEN",
                "headRefOid": "d" * 40,
                "provider": "github",
                "transport": "direct-github",
            }

    monkeypatch.setattr(standalone_cli, "get_protocol_driver", lambda _p: _FakeDriver())
    args = argparse.Namespace(
        repo="owner/sample",
        number=9,
        all=False,
        no_live=False,
        threads=False,
        resolve_threads=False,
        json=True,
        out_format=None,
        protocol=None,
        perspective="reviewer",
        api_base=None,
        master_config=None,
        claimant_dir=None,
        project=None,
    )
    rc = standalone_cli.run_status(args, state_root=tmp_path)
    assert rc == 0
    assert cred_master.for_repo_calls == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["transport"] == "direct-github"
    assert payload["master_fallback_reason"] == "master_credential_unavailable"


def test_discovery_timeout_backoff_bounds_master_attempts_across_status_and_wait(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    clock = [100.0]

    class _CountingTimeoutMaster:
        def __init__(self) -> None:
            self.attempts = 0

        def _monotonic(self) -> float:
            return clock[0]

        def for_repo(self, _repo: str) -> _CountingTimeoutMaster:
            return self

        def resolve_target(self, _repo: str, **_kw: Any) -> str | None:
            self.attempts += 1
            raise MasterUnavailableError("master_timeout", "discovery timed out", retryable=True)

        def supports_dynamic_subscriptions(self) -> bool:
            self.attempts += 1
            raise MasterUnavailableError("master_timeout", "discovery timed out", retryable=True)

        def covers(self, _repo: str) -> bool:
            self.attempts += 1
            raise MasterUnavailableError("master_timeout", "discovery timed out", retryable=True)

    master = _CountingTimeoutMaster()
    monkeypatch.setattr(
        "agent_pull_requests.master_cli.resolve_client_for_args",
        lambda *_a, **_k: master,
    )
    monkeypatch.setattr(
        standalone_cli,
        "resolve_pr_target",
        lambda *_a, **_k: (
            "owner/sample",
            15,
            ResolvedRepoConfig(
                repo="owner/sample",
                protocol="github",
                perspective="reviewer",
                source="inferred",
                binding_concrete=True,
            ),
        ),
    )

    snapshots = [
        PRSnapshot(
            pr_state="open",
            merged=False,
            head_sha="e" * 40,
            mergeable="MERGEABLE",
            review_decision="",
            checks_state="pending",
            updated_at="2026-12-22T00:00:00Z",
            provider="github",
        ),
        PRSnapshot(
            pr_state="closed",
            merged=True,
            head_sha="e" * 40,
            mergeable="MERGEABLE",
            review_decision="APPROVED",
            checks_state="success",
            updated_at="2026-12-22T00:01:00Z",
            provider="github",
        ),
    ]

    class _TwoPollDriver:
        def get_snapshot(self, _repo: str, _number: int, *, config: ResolvedRepoConfig) -> PRSnapshot:
            _ = config
            return snapshots.pop(0) if len(snapshots) > 1 else snapshots[0]

    monkeypatch.setattr(standalone_cli, "get_protocol_driver", lambda _p: _TwoPollDriver())
    args = argparse.Namespace(
        repo="owner/sample",
        number=15,
        interval=0.0,
        timeout=5.0,
        until="merged",
        since=None,
        json=True,
        protocol=None,
        perspective="reviewer",
        api_base=None,
        master_config=None,
        claimant_dir=None,
        project=None,
    )
    rc = standalone_cli.run_wait(
        args, state_root=tmp_path, sleep_fn=lambda _s: clock.__setitem__(0, clock[0] + 1.0),
    )
    assert rc == 0
    # Exactly ONE master attempt across refine + enroll + 2 poll fetches + 2 observations!
    assert master.attempts == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["master_fallback_reason"] == "master_timeout"
    assert payload["transitions"] == ["merged"]


@pytest.mark.parametrize(
    ("provider", "endpoint"),
    [("github", ""), ("", "https://github.com"), ("bitbucket", "https://bitbucket.org")],
)
def test_refine_config_rejects_empty_endpoint_or_unsupported_provider_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    endpoint: str,
) -> None:
    malformed = _FakeMasterClient(provider=provider, endpoint=endpoint, repo="org/sample")
    monkeypatch.setattr(
        "agent_pull_requests.master_cli.resolve_client_for_args",
        lambda *_a, **_k: malformed,
    )
    inferred = ResolvedRepoConfig(
        repo="org/sample",
        protocol="github",
        perspective="reviewer",
        source="inferred",
        binding_concrete=False,
    )
    with pytest.raises(MasterUnavailableError) as exc_info:
        refine_config_from_master(
            SimpleNamespace(protocol=None, api_base=None, master_config=None),
            "org/sample",
            inferred,
            state_root=tmp_path,
        )
    assert exc_info.value.code == "master_identity_mismatch"
