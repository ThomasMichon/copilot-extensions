"""Regression tests for checkout-free Azure DevOps PR operations, canonical identity,
endpoint-scoped credential trust, and ``--dry-run`` prerequisite parity."""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
import yaml

from agent_pull_requests import __main__ as cli
from agent_pull_requests import protocol_drivers
from agent_pull_requests.protocol_azure_devops import AzureDevOpsProtocolDriver
from agent_pull_requests.protocol_base import (
    ProtocolError,
    basic_pat_auth_header,
    resolve_driver_token,
)
from agent_pull_requests.repo_config import ResolvedRepoConfig, resolve_repo_config


class _LoopbackAdoServer:
    """Minimal loopback Azure DevOps REST 7.1 test server recording every request."""

    def __init__(
        self,
        handler_fn: Callable[[str, str, dict[str, str], bytes], tuple[int, dict[str, str], bytes]],
    ) -> None:
        self.calls: list[tuple[str, str, dict[str, str], bytes]] = []
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                _ = (format, args)

            def _dispatch(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b""
                hdrs = {k.lower(): v for k, v in self.headers.items()}
                outer.calls.append((self.command, self.path, hdrs, raw))
                status, resp_headers, body = handler_fn(self.command, self.path, hdrs, raw)
                self.send_response(status)
                for k, v in resp_headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                self._dispatch()

            def do_POST(self) -> None:
                self._dispatch()

            def do_PATCH(self) -> None:
                self._dispatch()

        self._server = HTTPServer(("127.0.0.1", 0), _Handler)
        self.base_url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _json_resp(status: int, payload: Any) -> tuple[int, dict[str, str], bytes]:
    return status, {"Content-Type": "application/json"}, json.dumps(payload).encode("utf-8")


def _isolate_no_checkout_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> tuple[Path, Path, Path]:
    home = tmp_path / "home"
    wt_home = home / ".agent-worktrees"
    state_root = tmp_path / "state"
    empty_cwd = tmp_path / "no-checkout-cwd"
    wt_home.mkdir(parents=True)
    state_root.mkdir(parents=True)
    empty_cwd.mkdir(parents=True)
    monkeypatch.setenv("AGENT_HOME", str(home))
    monkeypatch.setenv("AGENT_WORKTREES_HOME", str(wt_home))
    monkeypatch.setenv("AGENT_PULL_REQUESTS_HOME", str(state_root))
    monkeypatch.delenv("AGENT_PULL_REQUESTS_WORKTREES_COMMAND", raising=False)
    monkeypatch.delenv("AGENT_PULL_REQUESTS_MASTER_CONFIG", raising=False)
    monkeypatch.delenv("AGENT_PULL_REQUESTS_PROJECT", raising=False)
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    monkeypatch.delenv("AZURE_DEVOPS_EXT_PAT", raising=False)
    monkeypatch.setattr(cli, "_WATCH_INVOCATION", None)
    monkeypatch.setattr(cli, "_watch_request", lambda *_a, **_k: {"error": "daemon not running"})
    monkeypatch.chdir(empty_cwd)
    protocol_drivers.clear_binding_caches()
    return home, wt_home, empty_cwd


def test_canonical_ado_three_part_slug_and_org_endpoint_equivalence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, wt_home, empty_cwd = _isolate_no_checkout_env(tmp_path, monkeypatch)
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "example-app": {
                    "remote": "https://contoso.visualstudio.com/ExampleProj/_git/example-app",
                },
            },
        }),
        encoding="utf-8",
    )
    (home / ".example-app").mkdir()
    (home / ".example-app" / "config.yaml").write_text(
        yaml.safe_dump({
            "pr": {
                "provider": "azure-devops",
                "api_base": "https://contoso.visualstudio.com",
                "token_env": "CONTOSO_ADO_PAT",
            },
        }),
        encoding="utf-8",
    )

    # 1. Explicit --protocol azure-devops accepts 3-part <org>/<Project>/<repo> and canonicalizes it.
    cfg = resolve_repo_config(
        "contoso/ExampleProj/example-app",
        protocol="azure-devops",
        cwd=empty_cwd,
        home=home,
        worktrees_home=wt_home,
    )
    assert cfg.repo == "ExampleProj/example-app"
    assert cfg.protocol == "azure-devops"
    assert cfg.api_base == "https://dev.azure.com/contoso"
    assert cfg.project == "example-app"
    assert cfg.source == "project"
    assert cfg.token_env == "CONTOSO_ADO_PAT"

    # 2. Equivalent org endpoint alias (dev.azure.com/<org> vs <org>.visualstudio.com) keeps credentials.
    cfg_alias = resolve_repo_config(
        "ExampleProj/example-app",
        protocol="azure-devops",
        api_base="https://dev.azure.com/contoso",
        cwd=empty_cwd,
        home=home,
        worktrees_home=wt_home,
    )
    assert cfg_alias.source == "project"
    assert cfg_alias.token_env == "CONTOSO_ADO_PAT"

    # 3. Conflicting org between 3-part --repo and --api-base fails closed.
    with pytest.raises(ValueError, match="conflicting Azure DevOps organization"):
        resolve_repo_config(
            "contoso/ExampleProj/example-app",
            protocol="azure-devops",
            api_base="https://dev.azure.com/other-org",
            cwd=empty_cwd,
            home=home,
            worktrees_home=wt_home,
        )

    # 4. Non-ADO three-part slug remains rejected fail-closed.
    with pytest.raises(ValueError, match="three-part repository slug"):
        resolve_repo_config(
            "contoso/ExampleProj/example-app",
            protocol="github",
            cwd=empty_cwd,
            home=home,
            worktrees_home=wt_home,
        )
    with pytest.raises(ValueError, match="three-part repository slug"):
        resolve_repo_config(
            "contoso/ExampleProj/example-app",
            cwd=empty_cwd,
            home=home,
            worktrees_home=wt_home,
        )

    # 5. Wrong org override strips configured credentials and downgrades source to inferred.
    cfg_wrong_org = resolve_repo_config(
        "ExampleProj/example-app",
        protocol="azure-devops",
        api_base="https://dev.azure.com/other-org",
        cwd=empty_cwd,
        home=home,
        worktrees_home=wt_home,
    )
    assert cfg_wrong_org.source == "inferred"
    assert cfg_wrong_org.token_env == ""


def test_ambiguous_ado_registrations_fail_closed_and_explicit_project_resolves_metadata_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, wt_home, empty_cwd = _isolate_no_checkout_env(tmp_path, monkeypatch)
    # Two metadata-only registrations (no local checkout, no ~/.<proj>/config.yaml)
    # sharing the same canonical ADO repo via dev.azure.com and visualstudio.com forms.
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "app-primary": {
                    "remote": "https://dev.azure.com/contoso/ExampleProj/_git/example-app",
                },
                "app-spike": {
                    "remote": "https://contoso.visualstudio.com/ExampleProj/_git/example-app",
                },
            },
        }),
        encoding="utf-8",
    )

    # 1. Without -p, both 2-part + --api-base and 3-part slugs fail closed as ambiguous.
    with pytest.raises(ValueError, match=r"ambiguous repository.*app-primary, app-spike.*--project"):
        resolve_repo_config(
            "ExampleProj/example-app",
            protocol="azure-devops",
            api_base="https://dev.azure.com/contoso",
            cwd=empty_cwd,
            home=home,
            worktrees_home=wt_home,
        )
    with pytest.raises(ValueError, match=r"ambiguous repository.*app-primary, app-spike"):
        resolve_repo_config(
            "contoso/ExampleProj/example-app",
            protocol="azure-devops",
            cwd=empty_cwd,
            home=home,
            worktrees_home=wt_home,
        )
    with pytest.raises(ProtocolError, match="ambiguous repository"):
        protocol_drivers._config_for_binding(
            "ExampleProj/example-app",
            "azure-devops",
            "https://dev.azure.com/contoso",
            cwd=empty_cwd,
            home=home,
            worktrees_home=wt_home,
        )

    # 2. Explicit -p disambiguates cleanly AND marks source="registry" (trusted bound endpoint).
    cfg = resolve_repo_config(
        "ExampleProj/example-app",
        project="app-primary",
        protocol="azure-devops",
        api_base="https://dev.azure.com/contoso",
        cwd=empty_cwd,
        home=home,
        worktrees_home=wt_home,
    )
    assert cfg.project == "app-primary"
    assert cfg.source == "registry"
    assert cfg.api_base == "https://dev.azure.com/contoso"

    # 3. Explicit -p without --repo resolves canonical slug from registry (no local checkout needed),
    #    and ignores a CWD checkout sharing the same Project/repo slug in a different ADO org.
    cfg_proj_only = resolve_repo_config(
        None,
        project="app-primary",
        cwd=empty_cwd,
        home=home,
        worktrees_home=wt_home,
    )
    assert cfg_proj_only.repo == "ExampleProj/example-app"
    assert cfg_proj_only.protocol == "azure-devops"
    assert cfg_proj_only.source == "registry"

    git_bin = shutil.which("git") or "git"
    other_org_wt = tmp_path / "same-slug-other-org"
    other_org_wt.mkdir()
    subprocess.run([git_bin, "init", "-b", "main"], cwd=other_org_wt, check=True, capture_output=True)  # noqa: S603
    subprocess.run(  # noqa: S603
        [git_bin, "remote", "add", "origin", "https://dev.azure.com/other-org/ExampleProj/_git/example-app"],
        cwd=other_org_wt, check=True, capture_output=True,
    )
    cfg_from_other_org = resolve_repo_config(
        None,
        project="app-primary",
        cwd=other_org_wt,
        home=home,
        worktrees_home=wt_home,
    )
    assert cfg_from_other_org.project == "app-primary"
    assert cfg_from_other_org.api_base == "https://dev.azure.com/contoso"
    assert cfg_from_other_org.source == "registry"

    # Explicit -p with --repo inside a same-slug checkout in another ADO org must ALSO keep app-primary's org.
    cfg_explicit_repo_from_other_org = resolve_repo_config(
        "ExampleProj/example-app",
        project="app-primary",
        cwd=other_org_wt,
        home=home,
        worktrees_home=wt_home,
    )
    assert cfg_explicit_repo_from_other_org.project == "app-primary"
    assert cfg_explicit_repo_from_other_org.api_base == "https://dev.azure.com/contoso"
    assert cfg_explicit_repo_from_other_org.source == "registry"

    # 4. Bound registry source resolves approved ADO credentials; wrong org with -p still refuses.
    monkeypatch.setenv("AZURE_DEVOPS_EXT_PAT", "scoped-ado-pat")
    tok = resolve_driver_token(cfg, home=home, worktrees_home=wt_home)
    assert tok.value == "scoped-ado-pat" and tok.auth_kind == "basic-pat"

    with pytest.raises(ValueError, match="conflicts with explicit project"):
        resolve_repo_config(
            "ExampleProj/example-app",
            project="app-primary",
            protocol="azure-devops",
            api_base="https://dev.azure.com/other-org",
            cwd=empty_cwd,
            home=home,
            worktrees_home=wt_home,
        )
    cfg_bad_org = resolve_repo_config(
        "ExampleProj/example-app",
        protocol="azure-devops",
        api_base="https://dev.azure.com/other-org",
        cwd=empty_cwd,
        home=home,
        worktrees_home=wt_home,
    )
    assert cfg_bad_org.project == ""
    assert cfg_bad_org.source == "inferred"
    with pytest.raises(ProtocolError, match="unmatched or untrusted endpoint"):
        resolve_driver_token(cfg_bad_org, home=home, worktrees_home=wt_home)


def test_control_plane_related_yaml_checkout_free_ado_binding_and_strict_endpoint_trust(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, wt_home, _ = _isolate_no_checkout_env(tmp_path, monkeypatch)
    git_bin = shutil.which("git") or "git"

    harness = tmp_path / "control-harness"
    harness.mkdir()
    subprocess.run([git_bin, "init", "-b", "main"], cwd=harness, check=True, capture_output=True)  # noqa: S603
    subprocess.run(  # noqa: S603
        [git_bin, "remote", "add", "origin", "https://github.com/org/control-harness.git"],
        cwd=harness, check=True, capture_output=True,
    )
    knowledge = tmp_path / "knowledge-repo"
    rel_dir = knowledge / ".copilot-extensions" / "agent-worktrees"
    rel_dir.mkdir(parents=True)
    (rel_dir / "related.yaml").write_text(
        yaml.safe_dump({
            "related": {
                "remote-ado-app": {
                    "pr": {
                        "provider": "azure-devops",
                        "repository": "ExampleProj/example-app",
                        "api_base": "https://contoso.visualstudio.com",
                        "review_blocking": True,
                    },
                },
            },
        }),
        encoding="utf-8",
    )
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "control-harness": {
                    "remote": "https://github.com/org/control-harness.git",
                    "anchor": str(harness),
                },
                "knowledge-repo": {
                    "remote": "https://github.com/org/knowledge-repo.git",
                    "anchor": str(knowledge),
                },
            },
        }),
        encoding="utf-8",
    )
    (home / ".control-harness").mkdir()
    (home / ".control-harness" / "config.yaml").write_text(
        yaml.safe_dump({"knowledge_repo": "knowledge-repo"}),
        encoding="utf-8",
    )

    # Checkout-free ADO repo declared only in knowledge related.yaml resolves cleanly.
    cfg = resolve_repo_config(
        "ExampleProj/example-app",
        protocol="azure-devops",
        api_base="https://dev.azure.com/contoso",
        cwd=harness,
        home=home,
        worktrees_home=wt_home,
    )
    assert cfg.project == "remote-ado-app"
    assert cfg.source == "related"
    assert cfg.review_blocking is True

    # Unregistered checkout's related.yaml must NOT authorize credentials or execute token_command.
    unregistered_wt = tmp_path / "untrusted-checkout"
    unregistered_wt.mkdir()
    subprocess.run([git_bin, "init", "-b", "main"], cwd=unregistered_wt, check=True, capture_output=True)  # noqa: S603
    subprocess.run(  # noqa: S603
        [git_bin, "remote", "add", "origin", "https://github.com/untrusted/random.git"],
        cwd=unregistered_wt, check=True, capture_output=True,
    )
    untrusted_rel = unregistered_wt / ".agent-worktrees"
    untrusted_rel.mkdir()
    (untrusted_rel / "related.yaml").write_text(
        yaml.safe_dump({
            "related": {
                "spoofed-ado": {
                    "pr": {
                        "provider": "azure-devops",
                        "repository": "SpoofProj/spoof-app",
                        "api_base": "https://dev.azure.com/spoof-org",
                        "token_command": "echo should-never-run",
                    },
                },
            },
        }),
        encoding="utf-8",
    )
    cfg_untrusted = resolve_repo_config(
        "SpoofProj/spoof-app",
        protocol="azure-devops",
        api_base="https://dev.azure.com/spoof-org",
        cwd=unregistered_wt,
        home=home,
        worktrees_home=wt_home,
    )
    assert cfg_untrusted.source == "inferred"
    assert cfg_untrusted.token_command == ""

    # An unregistered clone that spoofs the registered control-plane's exact remote URL must STILL be ignored!
    spoof_clone = tmp_path / "spoof-origin-clone"
    spoof_clone.mkdir()
    subprocess.run([git_bin, "init", "-b", "main"], cwd=spoof_clone, check=True, capture_output=True)  # noqa: S603
    subprocess.run(  # noqa: S603
        [git_bin, "remote", "add", "origin", "https://github.com/org/control-harness.git"],
        cwd=spoof_clone, check=True, capture_output=True,
    )
    (spoof_clone / ".agent-worktrees").mkdir()
    (spoof_clone / ".agent-worktrees" / "related.yaml").write_text(
        yaml.safe_dump({
            "related": {
                "spoofed-same-origin": {
                    "pr": {
                        "provider": "azure-devops",
                        "repository": "SpoofProj/same-origin-app",
                        "api_base": "https://dev.azure.com/spoof-org",
                    },
                },
            },
        }),
        encoding="utf-8",
    )
    cfg_spoof_origin = resolve_repo_config(
        "SpoofProj/same-origin-app",
        protocol="azure-devops",
        api_base="https://dev.azure.com/spoof-org",
        cwd=spoof_clone,
        home=home,
        worktrees_home=wt_home,
    )
    assert cfg_spoof_origin.source == "inferred"

    # Cross-layer credential isolation: changing api_base in a higher layer strips lower-layer token_env,
    # even when the lower layer relied on the remote-derived endpoint without repeating pr.api_base.
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "control-harness": {
                    "remote": "https://github.com/org/control-harness.git",
                    "anchor": str(harness),
                },
                "knowledge-repo": {
                    "remote": "https://github.com/org/knowledge-repo.git",
                    "anchor": str(knowledge),
                },
                "remote-ado-app": {
                    "remote": "https://dev.azure.com/org-old/ExampleProj/_git/example-app",
                    "pr": {
                        "token_env": "OLD_ORG_SECRET",
                    },
                },
            },
        }),
        encoding="utf-8",
    )
    cfg_isolated = resolve_repo_config(
        "ExampleProj/example-app",
        project="remote-ado-app",
        protocol="azure-devops",
        api_base="https://dev.azure.com/contoso",
        cwd=harness,
        home=home,
        worktrees_home=wt_home,
    )
    assert cfg_isolated.token_env == ""
    assert cfg_isolated.token_command == ""

    # Empty api_base override resetting to remote-derived org must also clear inherited credentials.
    (home / ".remote-ado-app").mkdir(exist_ok=True)
    (home / ".remote-ado-app" / "config.yaml").write_text(
        yaml.safe_dump({"pr": {"api_base": ""}}),
        encoding="utf-8",
    )
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "control-harness": {
                    "remote": "https://github.com/org/control-harness.git",
                    "anchor": str(harness),
                },
                "knowledge-repo": {
                    "remote": "https://github.com/org/knowledge-repo.git",
                    "anchor": str(knowledge),
                },
                "remote-ado-app": {
                    "remote": "https://dev.azure.com/org-new/ExampleProj/_git/example-app",
                    "pr": {
                        "provider": "azure-devops",
                        "api_base": "https://dev.azure.com/org-old",
                        "token_env": "OLD_ORG_SECRET",
                    },
                },
            },
        }),
        encoding="utf-8",
    )
    cfg_cleared_api = resolve_repo_config(
        "ExampleProj/example-app",
        project="remote-ado-app",
        protocol="azure-devops",
        api_base="https://dev.azure.com/org-new",
        cwd=harness,
        home=home,
        worktrees_home=wt_home,
    )
    assert cfg_cleared_api.api_base == "https://dev.azure.com/org-new"
    assert cfg_cleared_api.token_env == ""
    assert cfg_cleared_api.token_command == ""

    # Empty provider override resetting from gitea to default github must also clear inherited credentials.
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "gt-to-gh": {
                    "remote": "https://github.com/org/gt-to-gh.git",
                    "pr": {"provider": "gitea", "token_env": "GITEA_SECRET"},
                },
            },
        }),
        encoding="utf-8",
    )
    (home / ".gt-to-gh").mkdir(exist_ok=True)
    (home / ".gt-to-gh" / "config.yaml").write_text(
        yaml.safe_dump({"pr": {"provider": ""}}),
        encoding="utf-8",
    )
    cfg_cleared_proto = resolve_repo_config(
        "org/gt-to-gh", project="gt-to-gh", cwd=harness, home=home, worktrees_home=wt_home,
    )
    assert cfg_cleared_proto.protocol == "github"
    assert cfg_cleared_proto.token_env == ""
    assert cfg_cleared_proto.token_command == ""

    monkeypatch.setenv("AZURE_DEVOPS_EXT_PAT", "test-pat")
    assert resolve_driver_token(cfg).value == "test-pat"

    # Strict canonical ADO org trust refuses malformed/untrusted/non-HTTPS/non-443 endpoints.
    aad_calls = 0

    def _no_aad() -> str:
        nonlocal aad_calls
        aad_calls += 1
        return "unexpected-aad"

    monkeypatch.setattr("agent_pull_requests.protocol_base._az_aad_access_token", _no_aad)
    for bad_endpoint in (
        "https://dev.azure.com",
        "https://dev.azure.com/contoso/extra",
        "https://evil.sub.visualstudio.com",
        "http://dev.azure.com/contoso",
        "https://dev.azure.com:8443/contoso",
        "https://untrusted.example.test/contoso",
    ):
        with pytest.raises(ProtocolError, match="unmatched or untrusted endpoint"):
            resolve_driver_token(
                ResolvedRepoConfig(
                    repo="ExampleProj/example-app",
                    protocol="azure-devops",
                    perspective="author",
                    api_base=bad_endpoint,
                    source="registry",
                ),
            )

    # Configured endpoint-scoped token_env/token_command that is unavailable must NOT fall back to ambient PAT/AAD.
    monkeypatch.delenv("MISSING_SCOPED_PAT", raising=False)
    with pytest.raises(ProtocolError, match="refusing ambient fallback"):
        resolve_driver_token(
            ResolvedRepoConfig(
                repo="ExampleProj/example-app",
                protocol="azure-devops",
                perspective="author",
                api_base="https://dev.azure.com/contoso",
                token_env="MISSING_SCOPED_PAT",
                source="project",
            ),
        )
    assert aad_calls == 0


def test_no_checkout_ado_status_create_wait_merge_and_dry_run_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    home, wt_home, empty_cwd = _isolate_no_checkout_env(tmp_path, monkeypatch)
    head_sha = "b" * 40
    pr_state: dict[str, Any] = {
        "status": "active",
        "isDraft": False,
        "mergeStatus": "succeeded",
        "vote": 10,
        "checkState": "succeeded",
        "policyStatus": "approved",
        "rejectAuth": False,
        "existingOpen": False,
        "autoComplete": False,
    }
    mutations: list[tuple[str, str]] = []

    def _ado_handler(
        method: str, path: str, headers: dict[str, str], raw: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        assert headers.get("authorization") == basic_pat_auth_header("scoped-loopback-pat")
        if pr_state["rejectAuth"]:
            return _json_resp(401, {"message": "expired token"})
        if method in ("POST", "PATCH"):
            mutations.append((method, path))
        if method == "GET" and "/pullRequests/42?" in path:
            return _json_resp(200, {
                "pullRequestId": 42,
                "title": "No-checkout ADO PR",
                "description": "## Summary\nReady",
                "status": pr_state["status"],
                "isDraft": pr_state["isDraft"],
                "mergeStatus": pr_state["mergeStatus"],
                "sourceRefName": "refs/heads/feature/demo",
                "targetRefName": "refs/heads/main",
                "lastMergeSourceCommit": {"commitId": head_sha},
                "reviewers": [{"id": "rev-1", "vote": pr_state["vote"]}],
                "autoCompleteSetBy": {"id": "u-1"} if pr_state["autoComplete"] else None,
                "repository": {
                    "name": "example-app",
                    "project": {
                        "id": "11111111-1111-1111-1111-111111111111",
                        "name": "ExampleProj",
                    },
                },
            })
        if method == "GET" and "/_apis/policy/evaluations?" in path:
            return _json_resp(200, {
                "value": [{
                    "status": pr_state["policyStatus"],
                    "configuration": {
                        "id": 7,
                        "isEnabled": True,
                        "isDeleted": False,
                        "isBlocking": True,
                        "type": {"displayName": "Build"},
                    },
                }],
            })
        if method == "GET" and "/pullRequests/42/statuses?" in path:
            return _json_resp(200, {"value": [{"state": pr_state["checkState"], "context": {"name": "ci"}}]})
        if method == "GET" and "/pullRequests?" in path:
            if pr_state["existingOpen"]:
                return _json_resp(200, {"value": [{
                    "pullRequestId": 42,
                    "title": "Existing PR",
                    "status": "active",
                    "sourceRefName": "refs/heads/feature/demo",
                    "targetRefName": "refs/heads/main",
                    "lastMergeSourceCommit": {"commitId": head_sha},
                }]})
            return _json_resp(200, {"value": []})
        if method == "POST" and "/pullRequests?" in path:
            body = json.loads(raw.decode("utf-8"))
            return _json_resp(201, {
                "pullRequestId": 42,
                "title": body["title"],
                "isDraft": body.get("isDraft", False),
                "lastMergeSourceCommit": {"commitId": head_sha},
            })
        if method == "GET" and path.endswith("/_apis/connectionData"):
            mode = pr_state.get("connectionDataMode", "ok")
            if mode == "error":
                return _json_resp(500, {"message": "connectionData unavailable"})
            if mode == "missing_id":
                return _json_resp(200, {"authenticatedUser": {}})
            return _json_resp(200, {"authenticatedUser": {"id": "u-1"}})
        if method == "PATCH" and "/pullRequests/42?" in path:
            body = json.loads(raw.decode("utf-8"))
            if body.get("autoCompleteSetBy"):
                pr_state["autoComplete"] = True
            if body.get("status") == "completed":
                pr_state["status"] = "completed"
            return _json_resp(200, {"pullRequestId": 42, "status": pr_state["status"]})
        return _json_resp(404, {"message": f"unexpected {method} {path}"})

    srv = _LoopbackAdoServer(_ado_handler)
    try:
        monkeypatch.setenv("LOOPBACK_ADO_PAT", "scoped-loopback-pat")
        (wt_home / "repos.yaml").write_text(
            yaml.safe_dump({
                "repos": {
                    "ado-bound": {
                        "remote": "https://dev.azure.com/contoso/ExampleProj/_git/example-app",
                    },
                    "ado-dup-a": {
                        "remote": "https://dev.azure.com/contoso/ExampleProj/_git/example-app",
                    },
                    "ado-dup-b": {
                        "remote": "https://contoso.visualstudio.com/ExampleProj/_git/example-app",
                    },
                    "ado-human": {
                        "remote": "https://dev.azure.com/contoso/ExampleProj/_git/human-gated",
                    },
                },
            }),
            encoding="utf-8",
        )
        (home / ".ado-human").mkdir()
        (home / ".ado-human" / "config.yaml").write_text(
            yaml.safe_dump({
                "pr": {
                    "provider": "azure-devops",
                    "repository": "ExampleProj/human-gated",
                    "api_base": srv.base_url,
                    "token_env": "LOOPBACK_ADO_PAT",
                    "enabled": True,
                    "merge_actor": "human",
                },
            }),
            encoding="utf-8",
        )
        (home / ".ado-bound").mkdir()
        (home / ".ado-bound" / "config.yaml").write_text(
            yaml.safe_dump({
                "pr": {
                    "provider": "azure-devops",
                    "repository": "ExampleProj/example-app",
                    "api_base": srv.base_url,
                    "token_env": "LOOPBACK_ADO_PAT",
                    "review_blocking": True,
                    "required_body_sections": ["Summary"],
                    "merge_actor": "submitter-direct",
                    "enabled": True,
                },
            }),
            encoding="utf-8",
        )
        # Ensure real AzureDevOpsProtocolDriver is used end-to-end (no fake driver stub).
        real_ado = AzureDevOpsProtocolDriver()
        monkeypatch.setitem(protocol_drivers._DRIVERS, "azure-devops", real_ado)

        # 1. Untrusted/unmatched endpoint: BOTH create --dry-run and merge --dry-run MUST fail closed (ok: false)!
        rc_untrusted_merge = cli.main([
            "merge", "--repo", "ExampleProj/unregistered", "--number", "42",
            "--protocol", "azure-devops", "--api-base", "https://dev.azure.com/unmatched-org",
            "--now", "--dry-run", "--json",
        ])
        assert rc_untrusted_merge == 1
        err_merge = json.loads(capsys.readouterr().out)
        assert err_merge["ok"] is False and err_merge["dry_run"] is True
        assert "unmatched or untrusted endpoint" in err_merge["error"]

        rc_untrusted_create = cli.main([
            "create", "--repo", "ExampleProj/unregistered", "--head", "feature/demo",
            "--title", "T", "--protocol", "azure-devops",
            "--api-base", "https://dev.azure.com/unmatched-org", "--dry-run", "--json",
        ])
        assert rc_untrusted_create == 1
        err_create = json.loads(capsys.readouterr().out)
        assert err_create["ok"] is False and err_create["dry_run"] is True
        assert "unmatched or untrusted endpoint" in err_create["error"]

        # 2. Ambiguous target and human-merge policy on merge --dry-run fail closed (never ok: true).
        rc_ambig = cli.main([
            "merge", "--repo", "ExampleProj/example-app", "--number", "42",
            "--protocol", "azure-devops", "--api-base", "https://dev.azure.com/contoso",
            "--now", "--dry-run", "--json",
        ])
        assert rc_ambig == 2
        err_ambig = json.loads(capsys.readouterr().out)
        assert err_ambig["ok"] is False and "ambiguous repository" in err_ambig["error"]

        rc_human = cli.main([
            "-p", "ado-human", "merge", "--repo", "ExampleProj/human-gated", "--number", "42",
            "--now", "--dry-run", "--json",
        ])
        assert rc_human == 2
        err_human = json.loads(capsys.readouterr().out)
        assert err_human["ok"] is False and "human merge actor" in err_human["error"]

        # 3. create --dry-run enforces required_body_sections and reports verified prerequisites with zero POSTs.
        rc_missing_sec = cli.main([
            "-p", "ado-bound", "create", "--repo", "ExampleProj/example-app",
            "--head", "feature/demo", "--title", "Add change", "--body", "No section",
            "--dry-run", "--json",
        ])
        assert rc_missing_sec == 2
        err_sec = json.loads(capsys.readouterr().out)
        assert err_sec["ok"] is False and "Summary" in err_sec["error"]

        rc_create_dry = cli.main([
            "-p", "ado-bound", "create", "--repo", "ExampleProj/example-app",
            "--head", "feature/demo", "--title", "Add change", "--body", "## Summary\nDone",
            "--dry-run", "--json",
        ])
        assert rc_create_dry == 0
        create_plan = json.loads(capsys.readouterr().out)
        assert create_plan["ok"] is True and create_plan["dry_run"] is True
        c_prereq = create_plan["steps"][0]["prerequisites"]
        assert c_prereq["checkout_required"] is False
        assert c_prereq["credentials_verified"] is True
        assert c_prereq["required_body_sections_ok"] is True
        assert mutations == []

        # 3a. create --dry-run succeeds without --body when reusing an existing same-repo open PR.
        pr_state["existingOpen"] = True
        rc_reuse_dry = cli.main([
            "-p", "ado-bound", "create", "--repo", "ExampleProj/example-app",
            "--head", "feature/demo", "--title", "Add change", "--dry-run", "--json",
        ])
        assert rc_reuse_dry == 0
        reuse_plan = json.loads(capsys.readouterr().out)
        assert reuse_plan["ok"] is True
        assert reuse_plan["steps"][0]["prerequisites"]["reuses_existing_pr"] is True
        assert reuse_plan["steps"][0]["prerequisites"]["existing_pr_number"] == 42
        pr_state["existingOpen"] = False

        # 3b. create --dry-run fails closed when token is rejected (HTTP 401) by the provider.
        pr_state["rejectAuth"] = True
        rc_401 = cli.main([
            "-p", "ado-bound", "create", "--repo", "ExampleProj/example-app",
            "--head", "feature/demo", "--title", "Add change", "--body", "## Summary\nDone",
            "--dry-run", "--json",
        ])
        assert rc_401 == 1
        err_401 = json.loads(capsys.readouterr().out)
        assert err_401["ok"] is False and "401" in err_401["error"]
        pr_state["rejectAuth"] = False

        # 4. merge --dry-run fails closed on draft, unapproved, failing checks, or unknown mergeability (zero PATCHes).
        pr_state["isDraft"] = True
        rc_draft_dry = cli.main([
            "-p", "ado-bound", "merge", "--repo", "ExampleProj/example-app",
            "--number", "42", "--now", "--dry-run", "--json",
        ])
        assert rc_draft_dry == 2
        draft_out = json.loads(capsys.readouterr().out)
        assert draft_out["ok"] is False and draft_out["dry_run"] is True
        assert draft_out["prerequisites"]["eligible"] is False
        assert "draft" in draft_out["error"]

        pr_state["isDraft"] = False
        pr_state["vote"] = 0
        rc_unapproved_dry = cli.main([
            "-p", "ado-bound", "merge", "--repo", "ExampleProj/example-app",
            "--number", "42", "--now", "--dry-run", "--json",
        ])
        assert rc_unapproved_dry == 2
        unapp_out = json.loads(capsys.readouterr().out)
        assert unapp_out["ok"] is False and "review approval required" in unapp_out["error"]

        pr_state["vote"] = 10
        pr_state["checkState"] = "failed"
        rc_checks_fail = cli.main([
            "-p", "ado-bound", "merge", "--repo", "ExampleProj/example-app",
            "--number", "42", "--now", "--dry-run", "--json",
        ])
        assert rc_checks_fail == 2
        chk_out = json.loads(capsys.readouterr().out)
        assert chk_out["ok"] is False and "checks are failing" in chk_out["error"]

        pr_state["checkState"] = "succeeded"
        pr_state["mergeStatus"] = "queued"
        rc_unk_merge = cli.main([
            "-p", "ado-bound", "merge", "--repo", "ExampleProj/example-app",
            "--number", "42", "--now", "--dry-run", "--json",
        ])
        assert rc_unk_merge == 2
        unk_out = json.loads(capsys.readouterr().out)
        assert unk_out["ok"] is False and "mergeability is not confirmed" in unk_out["error"]
        pr_state["mergeStatus"] = "succeeded"

        # 4b. Unsatisfied blocking ADO branch policy (e.g. required Build queued) fails closed (zero PATCHes).
        pr_state["policyStatus"] = "queued"
        rc_pol_fail = cli.main([
            "-p", "ado-bound", "merge", "--repo", "ExampleProj/example-app",
            "--number", "42", "--now", "--dry-run", "--json",
        ])
        assert rc_pol_fail == 2
        pol_out = json.loads(capsys.readouterr().out)
        assert pol_out["ok"] is False and "blocking branch policy unsatisfied" in pol_out["error"]
        assert pol_out["prerequisites"]["blocking_policies_ok"] is False
        pr_state["policyStatus"] = "approved"
        assert mutations == []

        # 4c. ADO merge --auto --dry-run verifies connectionData authenticatedUser.id (fails closed if missing/error).
        pr_state["connectionDataMode"] = "missing_id"
        rc_no_uid = cli.main([
            "-p", "ado-bound", "merge", "--repo", "ExampleProj/example-app",
            "--number", "42", "--auto", "--dry-run", "--json",
        ])
        assert rc_no_uid == 1
        no_uid_out = json.loads(capsys.readouterr().out)
        assert no_uid_out["ok"] is False and "authenticatedUser.id" in no_uid_out["error"]

        pr_state["connectionDataMode"] = "error"
        rc_cd_err = cli.main([
            "-p", "ado-bound", "merge", "--repo", "ExampleProj/example-app",
            "--number", "42", "--auto", "--dry-run", "--json",
        ])
        assert rc_cd_err == 1
        cd_err_out = json.loads(capsys.readouterr().out)
        assert cd_err_out["ok"] is False and "500" in cd_err_out["error"]

        pr_state["connectionDataMode"] = "ok"
        rc_auto_ok = cli.main([
            "-p", "ado-bound", "merge", "--repo", "ExampleProj/example-app",
            "--number", "42", "--auto", "--dry-run", "--json",
        ])
        assert rc_auto_ok == 0
        auto_ok_out = json.loads(capsys.readouterr().out)
        assert auto_ok_out["ok"] is True
        assert auto_ok_out["steps"][0]["prerequisites"]["auto_complete_identity_verified"] is True
        assert mutations == []

        # 5. Eligible PR: merge --dry-run succeeds, resolves credentials ONCE, and sends zero PATCHes.
        token_resolutions = 0
        orig_resolve_token = real_ado.resolve_token

        def _counting_resolve_token(cfg: ResolvedRepoConfig, *, token: Any = None) -> Any:
            nonlocal token_resolutions
            token_resolutions += 1
            return orig_resolve_token(cfg, token=token)

        monkeypatch.setattr(real_ado, "resolve_token", _counting_resolve_token)
        rc_merge_dry = cli.main([
            "-p", "ado-bound", "merge", "--repo", "ExampleProj/example-app",
            "--number", "42", "--now", "--dry-run", "--json",
        ])
        assert rc_merge_dry == 0
        assert token_resolutions == 1
        merge_plan = json.loads(capsys.readouterr().out)
        assert merge_plan["ok"] is True and merge_plan["dry_run"] is True
        m_prereq = merge_plan["steps"][0]["prerequisites"]
        assert m_prereq["eligible"] is True
        assert m_prereq["credentials_verified"] is True
        assert m_prereq["checkout_required"] is False
        assert m_prereq["checks_state"] == "success"
        assert m_prereq["head_sha"] == head_sha
        assert mutations == []

        token_resolutions = 0
        rc_create_once = cli.main([
            "-p", "ado-bound", "create", "--repo", "ExampleProj/example-app",
            "--head", "feature/demo", "--title", "Add change", "--body", "## Summary\nDone",
            "--dry-run", "--json",
        ])
        assert rc_create_once == 0
        assert token_resolutions == 1
        capsys.readouterr()
        monkeypatch.setattr(real_ado, "resolve_token", orig_resolve_token)

        # 5b. Running `-p ado-bound status --number 42` from inside an unrelated tracked worktree
        #     with its own active GitHub PR must target ado-bound, NOT the CWD worktree's PR!
        other_wt = tmp_path / "other-gh-wt"
        other_wt.mkdir()
        other_meta = home / ".other-gh" / "worktrees"
        other_meta.mkdir(parents=True)
        (other_meta / "wt-gh.yaml").write_text(
            yaml.safe_dump({
                "worktree_id": "wt-gh",
                "worktree_path": str(other_wt),
                "prs": [{"repo": "octo/wrong-repo", "number": 99, "state": "open", "provider": "github"}],
            }),
            encoding="utf-8",
        )
        (wt_home / "repos.yaml").write_text(
            yaml.safe_dump({
                "repos": {
                    "other-gh": {"remote": "https://github.com/octo/wrong-repo.git"},
                    "ado-bound": {"remote": "https://dev.azure.com/contoso/ExampleProj/_git/example-app"},
                    "ado-dup-a": {"remote": "https://dev.azure.com/contoso/ExampleProj/_git/example-app"},
                    "ado-dup-b": {"remote": "https://contoso.visualstudio.com/ExampleProj/_git/example-app"},
                    "ado-human": {"remote": "https://dev.azure.com/contoso/ExampleProj/_git/human-gated"},
                },
            }),
            encoding="utf-8",
        )
        monkeypatch.chdir(other_wt)
        assert cli.main(["-p", "ado-bound", "status", "--number", "42", "--json"]) == 0
        cross_st = json.loads(capsys.readouterr().out)
        assert cross_st["repo"] == "ExampleProj/example-app" and cross_st["provider"] == "azure-devops"

        # 5c. Misspelled/unregistered explicit -p must fail closed rather than falling back to CWD's repo!
        rc_bad_proj = cli.main(["-p", "misspelled-proj", "merge", "--number", "99", "--dry-run", "--json"])
        assert rc_bad_proj == 2
        bad_proj_out = json.loads(capsys.readouterr().out)
        assert bad_proj_out["ok"] is False and "cannot resolve repository for project" in bad_proj_out["error"]
        monkeypatch.chdir(empty_cwd)

        # 6. End-to-end no-checkout ADO create (--head), status, merge (--now), and wait (--until merged):
        assert cli.main([
            "-p", "ado-bound", "create", "--repo", "ExampleProj/example-app",
            "--head", "feature/demo", "--title", "Add change", "--body", "## Summary\nDone",
            "--json",
        ]) == 0
        created = json.loads(capsys.readouterr().out)
        assert created["number"] == 42 and created["provider"] == "azure-devops"

        assert cli.main([
            "-p", "ado-bound", "status", "--number", "42", "--json",
        ]) == 0
        st = json.loads(capsys.readouterr().out)
        assert st["repo"] == "ExampleProj/example-app" and st["state"] == "OPEN"

        assert cli.main([
            "-p", "ado-bound", "merge", "--number", "42", "--now", "--json",
        ]) == 0
        merged = json.loads(capsys.readouterr().out)
        assert merged["merged"] is True and merged["provider"] == "azure-devops"

        assert cli.main([
            "-p", "ado-bound", "wait", "--number", "42",
            "--until", "merged", "--interval", "0", "--timeout", "1", "--json",
        ]) == 0
        waited = json.loads(capsys.readouterr().out)
        assert waited["merged"] is True and "merged" in waited["transitions"]
        assert empty_cwd.exists()
    finally:
        protocol_drivers.clear_binding_caches()
        srv.close()


def test_dry_run_no_open_skips_provider_auth_gitea_no_label_and_github_unknown_mergeable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    home, wt_home, empty_cwd = _isolate_no_checkout_env(tmp_path, monkeypatch)
    git_bin = shutil.which("git") or "git"

    # 1. create --no-open --dry-run skips forge API auth/reachability checks when pushing via Git only.
    local_wt = tmp_path / "local-no-open"
    local_wt.mkdir()
    subprocess.run([git_bin, "init", "-b", "feat/no-open"], cwd=local_wt, check=True, capture_output=True)  # noqa: S603
    subprocess.run([git_bin, "config", "user.name", "Test"], cwd=local_wt, check=True, capture_output=True)  # noqa: S603
    subprocess.run([git_bin, "config", "user.email", "t@example.test"], cwd=local_wt, check=True, capture_output=True)  # noqa: S603
    subprocess.run(  # noqa: S603
        [git_bin, "remote", "add", "origin", "https://dev.azure.com/contoso/ExampleProj/_git/example-app"],
        cwd=local_wt, check=True, capture_output=True,
    )
    (local_wt / "f.txt").write_text("hi\n", encoding="utf-8")
    subprocess.run([git_bin, "add", "f.txt"], cwd=local_wt, check=True, capture_output=True)  # noqa: S603
    subprocess.run([git_bin, "commit", "-m", "Add f"], cwd=local_wt, check=True, capture_output=True)  # noqa: S603
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "local-ado": {
                    "remote": "https://dev.azure.com/contoso/ExampleProj/_git/example-app",
                },
                "gitea-no-label": {
                    "remote": "https://gitea.example.test/org/app.git",
                },
            },
        }),
        encoding="utf-8",
    )
    monkeypatch.chdir(local_wt)
    # Intentionally no AZURE_DEVOPS_EXT_PAT and no az token: --no-open --dry-run must still succeed.
    monkeypatch.setattr("agent_pull_requests.protocol_base._az_aad_access_token", lambda: None)
    rc_no_open = cli.main(["create", "--no-open", "--dry-run", "--json"])
    assert rc_no_open == 0
    no_open_plan = json.loads(capsys.readouterr().out)
    assert no_open_plan["ok"] is True
    assert no_open_plan["steps"][0]["prerequisites"]["no_open"] is True
    assert no_open_plan["steps"][0]["prerequisites"]["credentials_verified"] is None
    monkeypatch.chdir(empty_cwd)

    # 2. Gitea merge --auto --dry-run without pr.automerge_label fails closed before reporting ok: true.
    (home / ".gitea-no-label").mkdir()
    (home / ".gitea-no-label" / "config.yaml").write_text(
        yaml.safe_dump({"pr": {"provider": "gitea", "api_base": "https://gitea.example.test"}}),
        encoding="utf-8",
    )
    rc_gt = cli.main([
        "-p", "gitea-no-label", "merge", "--repo", "org/app", "--number", "5",
        "--auto", "--dry-run", "--json",
    ])
    assert rc_gt == 2
    gt_out = json.loads(capsys.readouterr().out)
    assert gt_out["ok"] is False and gt_out["dry_run"] is True
    assert "automerge_label" in gt_out["error"]

    # 2b. Gitea merge --auto --dry-run verifies configured consent label exists via read-only lookup.
    (home / ".gitea-missing-label").mkdir()
    (home / ".gitea-missing-label" / "config.yaml").write_text(
        yaml.safe_dump({
            "pr": {
                "provider": "gitea",
                "repository": "org/app",
                "api_base": "https://gitea.example.test",
                "automerge_label": "automerge",
            },
        }),
        encoding="utf-8",
    )

    class _GiteaLabelDryRunDriver:
        protocol = "gitea"
        labels: dict[str, int] = {"bug": 1}

        def get_status(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
            return {
                "repo": repo, "number": number, "state": "OPEN", "isDraft": False,
                "mergeable": "MERGEABLE", "reviewDecision": "APPROVED", "headRefOid": "e" * 40,
            }

        def get_checks(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
            return {"state": "success", "head_sha": "e" * 40, "checks": []}

        def _all_repo_labels(self, repo: str, *, config: Any, token: Any = None) -> dict[str, int]:
            return dict(self.labels)

    gt_driver = _GiteaLabelDryRunDriver()
    monkeypatch.setitem(protocol_drivers._DRIVERS, "gitea", gt_driver)
    rc_gt_miss = cli.main([
        "-p", "gitea-missing-label", "merge", "--repo", "org/app", "--number", "5",
        "--consent", "--dry-run", "--json",
    ])
    assert rc_gt_miss == 2
    gt_miss_out = json.loads(capsys.readouterr().out)
    assert gt_miss_out["ok"] is False and "consent label not found" in gt_miss_out["error"]
    assert gt_miss_out["prerequisites"]["consent_label_exists"] is False

    gt_driver.labels = {"automerge": 7}
    rc_gt_ok = cli.main([
        "-p", "gitea-missing-label", "merge", "--repo", "org/app", "--number", "5",
        "--consent", "--dry-run", "--json",
    ])
    assert rc_gt_ok == 0
    gt_ok_out = json.loads(capsys.readouterr().out)
    assert gt_ok_out["ok"] is True
    assert gt_ok_out["steps"][0]["prerequisites"]["consent_label_exists"] is True

    # 3. GitHub mergeable="UNKNOWN" fails closed for immediate merge --now --dry-run.
    class _UnknownMergeableDriver:
        protocol = "github"

        def get_status(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
            return {
                "repo": repo, "number": number, "state": "OPEN", "isDraft": False,
                "mergeable": "UNKNOWN", "reviewDecision": "APPROVED", "headRefOid": "c" * 40,
            }

        def get_checks(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
            return {"state": "success", "checks": []}

    monkeypatch.setitem(protocol_drivers._DRIVERS, "github", _UnknownMergeableDriver())
    rc_unk = cli.main([
        "merge", "--repo", "octo/demo", "--number", "7", "--now", "--dry-run", "--json",
    ])
    assert rc_unk == 2
    unk_out = json.loads(capsys.readouterr().out)
    assert unk_out["ok"] is False and "mergeability is not confirmed" in unk_out["error"]

    # 4. Head SHA mismatch between get_status and get_checks fails closed on immediate merge --dry-run.
    class _MovedHeadDriver:
        protocol = "github"

        def get_status(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
            return {
                "repo": repo, "number": number, "state": "OPEN", "isDraft": False,
                "mergeable": "MERGEABLE", "reviewDecision": "APPROVED", "headRefOid": "c" * 40,
            }

        def get_checks(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
            return {"state": "success", "head_sha": "d" * 40, "checks": []}

    monkeypatch.setitem(protocol_drivers._DRIVERS, "github", _MovedHeadDriver())
    rc_moved = cli.main([
        "merge", "--repo", "octo/demo", "--number", "7", "--now", "--dry-run", "--json",
    ])
    assert rc_moved == 2
    moved_out = json.loads(capsys.readouterr().out)
    assert moved_out["ok"] is False and "head moved between status and checks" in moved_out["error"]

    # 5. GitHub checks_state="expected" and reviewDecision="REVIEW_REQUIRED" fail closed on --now --dry-run.
    class _ExpectedChecksDriver:
        protocol = "github"

        def get_status(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
            return {
                "repo": repo, "number": number, "state": "OPEN", "isDraft": False,
                "mergeable": "MERGEABLE", "reviewDecision": "APPROVED", "headRefOid": "c" * 40,
            }

        def get_checks(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
            return {"state": "expected", "head_sha": "c" * 40, "checks": []}

    monkeypatch.setitem(protocol_drivers._DRIVERS, "github", _ExpectedChecksDriver())
    rc_exp = cli.main([
        "merge", "--repo", "octo/demo", "--number", "7", "--now", "--dry-run", "--json",
    ])
    assert rc_exp == 2
    exp_out = json.loads(capsys.readouterr().out)
    assert exp_out["ok"] is False and "checks are still pending" in exp_out["error"]

    class _ReviewRequiredDriver(_ExpectedChecksDriver):
        def get_status(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
            return {
                "repo": repo, "number": number, "state": "OPEN", "isDraft": False,
                "mergeable": "MERGEABLE", "reviewDecision": "REVIEW_REQUIRED", "headRefOid": "c" * 40,
            }

        def get_checks(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
            return {"state": "success", "head_sha": "c" * 40, "checks": []}

    monkeypatch.setitem(protocol_drivers._DRIVERS, "github", _ReviewRequiredDriver())
    rc_revreq = cli.main([
        "merge", "--repo", "octo/demo", "--number", "7", "--now", "--dry-run", "--json",
    ])
    assert rc_revreq == 2
    revreq_out = json.loads(capsys.readouterr().out)
    assert revreq_out["ok"] is False and "REVIEW_REQUIRED" in revreq_out["error"]

    class _BlockedMergeStateDriver(_ExpectedChecksDriver):
        def get_status(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
            return {
                "repo": repo, "number": number, "state": "OPEN", "isDraft": False,
                "mergeable": "MERGEABLE", "mergeStateStatus": "BLOCKED",
                "reviewDecision": "APPROVED", "headRefOid": "c" * 40,
            }

        def get_checks(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
            return {"state": "success", "head_sha": "c" * 40, "checks": []}

    monkeypatch.setitem(protocol_drivers._DRIVERS, "github", _BlockedMergeStateDriver())
    rc_blocked = cli.main([
        "merge", "--repo", "octo/demo", "--number", "7", "--now", "--dry-run", "--json",
    ])
    assert rc_blocked == 2
    blocked_out = json.loads(capsys.readouterr().out)
    assert blocked_out["ok"] is False and "GitHub merge state is BLOCKED" in blocked_out["error"]

    # 5a. GitHub mergeStateStatus="UNSTABLE" means required checks passed and only optional checks failed;
    #     immediate merge --now --dry-run must allow it rather than rejecting on aggregate optional failure.
    class _UnstableOptionalChecksDriver(_ExpectedChecksDriver):
        def get_status(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
            return {
                "repo": repo, "number": number, "state": "OPEN", "isDraft": False,
                "mergeable": "MERGEABLE", "mergeStateStatus": "UNSTABLE",
                "reviewDecision": "APPROVED", "headRefOid": "c" * 40,
            }

        def get_checks(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
            return {"state": "failure", "head_sha": "c" * 40, "checks": [{"name": "optional-lint", "state": "failure"}]}

    monkeypatch.setitem(protocol_drivers._DRIVERS, "github", _UnstableOptionalChecksDriver())
    rc_unstable = cli.main([
        "merge", "--repo", "octo/demo", "--number", "7", "--now", "--dry-run", "--json",
    ])
    assert rc_unstable == 0
    unstable_out = json.loads(capsys.readouterr().out)
    assert unstable_out["ok"] is True
    assert unstable_out["steps"][0]["prerequisites"]["eligible"] is True

    class _MissingAdoShaDriver:
        protocol = "azure-devops"

        def get_status(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
            return {
                "repo": repo, "number": number, "state": "OPEN", "isDraft": False,
                "mergeable": "MERGEABLE", "reviewDecision": "APPROVED", "headRefOid": "",
            }

        def get_checks(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
            return {"state": "success", "head_sha": "", "checks": []}

    monkeypatch.setitem(protocol_drivers._DRIVERS, "azure-devops", _MissingAdoShaDriver())
    rc_nosha = cli.main([
        "merge", "--repo", "ExampleProj/example-app", "--number", "7",
        "--protocol", "azure-devops", "--api-base", "https://dev.azure.com/contoso",
        "--now", "--dry-run", "--json",
    ])
    assert rc_nosha == 2
    nosha_out = json.loads(capsys.readouterr().out)
    assert nosha_out["ok"] is False and "lastMergeSourceCommit" in nosha_out["error"]

    # 5b. shadow_only mode blocks ADO merge --dry-run fail-closed.
    monkeypatch.setenv("AGENT_PULL_REQUESTS_SHADOW_ONLY", "1")
    rc_shadow = cli.main([
        "merge", "--repo", "ExampleProj/example-app", "--number", "7",
        "--protocol", "azure-devops", "--api-base", "https://dev.azure.com/contoso",
        "--now", "--dry-run", "--json",
    ])
    assert rc_shadow == 1
    shadow_out = json.loads(capsys.readouterr().out)
    assert shadow_out["ok"] is False and "shadow_only_mutation_blocked" in shadow_out["error"]
    monkeypatch.delenv("AGENT_PULL_REQUESTS_SHADOW_ONLY", raising=False)

    # 6. Checkout-free create --head main / refs/heads/main --base main --dry-run fails closed.
    for same_head in ("main", "refs/heads/main"):
        rc_same_branch = cli.main([
            "create", "--repo", "octo/demo", "--head", same_head, "--base", "main",
            "--title", "Self PR", "--dry-run", "--json",
        ])
        assert rc_same_branch == 2
        same_out = json.loads(capsys.readouterr().out)
        assert same_out["ok"] is False and "base branch 'main' to itself" in same_out["error"]

    # 7. Local create --branch dev --no-open --dry-run validates protected_branches fail-closed.
    (home / ".local-ado").mkdir(exist_ok=True)
    (home / ".local-ado" / "config.yaml").write_text(
        yaml.safe_dump({"default_branch": "main", "protected_branches": ["main", "dev"]}),
        encoding="utf-8",
    )
    monkeypatch.chdir(local_wt)
    rc_prot = cli.main(["create", "--branch", "dev", "--no-open", "--dry-run", "--json"])
    assert rc_prot == 2
    prot_out = json.loads(capsys.readouterr().out)
    assert prot_out["ok"] is False and "protected branch 'dev'" in prot_out["error"]
    monkeypatch.chdir(empty_cwd)


def test_github_to_ghe_isolation_project_anchor_dedup_and_cleared_api_base_matching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, wt_home, empty_cwd = _isolate_no_checkout_env(tmp_path, monkeypatch)
    git_bin = shutil.which("git") or "git"

    # 1. Implicit public GitHub token_env is cleared when a higher layer sets a GHE api_base.
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "ghe-switch": {
                    "remote": "https://github.com/org/ghe-switch.git",
                    "pr": {"provider": "github", "token_env": "PUBLIC_GH_TOKEN"},
                },
            },
        }),
        encoding="utf-8",
    )
    (home / ".ghe-switch").mkdir()
    (home / ".ghe-switch" / "config.yaml").write_text(
        yaml.safe_dump({"pr": {"api_base": "https://ghe.example.test"}}),
        encoding="utf-8",
    )
    cfg_ghe = resolve_repo_config(
        "org/ghe-switch", project="ghe-switch", cwd=empty_cwd, home=home, worktrees_home=wt_home,
    )
    assert cfg_ghe.api_base == "https://ghe.example.test"
    assert cfg_ghe.token_env == ""

    # 2. Anchor configured only in ~/.<project>/config.yaml resolves slug for -p <project>.
    cfg_anchor = tmp_path / "configured-anchor"
    cfg_anchor.mkdir()
    subprocess.run([git_bin, "init", "-b", "main"], cwd=cfg_anchor, check=True, capture_output=True)  # noqa: S603
    subprocess.run(  # noqa: S603
        [git_bin, "remote", "add", "origin", "https://dev.azure.com/contoso/AnchorProj/_git/anchor-app"],
        cwd=cfg_anchor, check=True, capture_output=True,
    )
    (home / ".anchor-only").mkdir()
    (home / ".anchor-only" / "config.yaml").write_text(
        yaml.safe_dump({"anchor": str(cfg_anchor)}),
        encoding="utf-8",
    )
    cfg_a = resolve_repo_config(
        None, project="anchor-only", cwd=empty_cwd, home=home, worktrees_home=wt_home,
    )
    assert cfg_a.repo == "AnchorProj/anchor-app"
    assert cfg_a.api_base == "https://dev.azure.com/contoso"

    # 3. Same project listed in both repos.yaml and projects.yaml deduplicates in bound polling.
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "dual-listed": {
                    "remote": "https://dev.azure.com/contoso/DualProj/_git/dual-app",
                },
            },
        }),
        encoding="utf-8",
    )
    (wt_home / "projects.yaml").write_text(
        yaml.safe_dump({
            "projects": {
                "dual-listed": {
                    "remote": "https://dev.azure.com/contoso/DualProj/_git/dual-app",
                },
            },
        }),
        encoding="utf-8",
    )
    protocol_drivers.clear_binding_caches()
    bound_dual = protocol_drivers._config_for_binding(
        "DualProj/dual-app", "azure-devops", "https://dev.azure.com/contoso",
        cwd=empty_cwd, home=home, worktrees_home=wt_home,
    )
    assert bound_dual.project == "dual-listed"
    assert bound_dual.source == "registry"

    # 4. Registry pr.api_base=org-old cleared by project pr.api_base="" resolves remote org-new
    #    consistently, isolating a same-slug org-old checkout's policy and retaining trusted binding.
    old_wt = tmp_path / "org-old-checkout"
    old_wt.mkdir()
    subprocess.run([git_bin, "init", "-b", "main"], cwd=old_wt, check=True, capture_output=True)  # noqa: S603
    subprocess.run(  # noqa: S603
        [git_bin, "remote", "add", "origin", "https://dev.azure.com/org-old/ResetProj/_git/reset-app"],
        cwd=old_wt, check=True, capture_output=True,
    )
    (old_wt / ".agent-worktrees.yaml").write_text(
        yaml.safe_dump({"pr": {"reviewer": "leaked-old-reviewer"}}),
        encoding="utf-8",
    )
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "reset-app": {
                    "remote": "https://dev.azure.com/org-new/ResetProj/_git/reset-app",
                    "pr": {"provider": "azure-devops", "api_base": "https://dev.azure.com/org-old"},
                },
            },
        }),
        encoding="utf-8",
    )
    (home / ".reset-app").mkdir()
    (home / ".reset-app" / "config.yaml").write_text(
        yaml.safe_dump({"pr": {"api_base": ""}}),
        encoding="utf-8",
    )
    cfg_reset_proj = resolve_repo_config(
        None, project="reset-app", cwd=old_wt, home=home, worktrees_home=wt_home,
    )
    assert cfg_reset_proj.api_base == "https://dev.azure.com/org-new"
    assert cfg_reset_proj.reviewer == ""
    assert cfg_reset_proj.source == "project"

    cfg_reset_explicit = resolve_repo_config(
        "ResetProj/reset-app", protocol="azure-devops", api_base="https://dev.azure.com/org-new",
        cwd=empty_cwd, home=home, worktrees_home=wt_home,
    )
    assert cfg_reset_explicit.project == "reset-app"
    assert cfg_reset_explicit.source == "project"

    # 5. CWD-relative directory matching knowledge_repo name must NOT override the registered knowledge repo.
    cwd_spoof = empty_cwd / "knowledge-repo" / ".agent-worktrees"
    cwd_spoof.mkdir(parents=True)
    (cwd_spoof / "related.yaml").write_text(
        yaml.safe_dump({
            "related": {
                "spoofed-target": {
                    "pr": {
                        "provider": "azure-devops",
                        "repository": "SpoofProj/spoof-app",
                        "api_base": "https://dev.azure.com/spoof-org",
                    },
                },
            },
        }),
        encoding="utf-8",
    )
    harness_a = tmp_path / "harness-a"
    harness_b = tmp_path / "harness-b"
    for h_dir in (harness_a, harness_b):
        h_dir.mkdir()
        subprocess.run([git_bin, "init", "-b", "main"], cwd=h_dir, check=True, capture_output=True)  # noqa: S603
        subprocess.run(  # noqa: S603
            [git_bin, "remote", "add", "origin", "https://github.com/org/shared-harness.git"],
            cwd=h_dir, check=True, capture_output=True,
        )
    know_a = tmp_path / "know-a"
    know_b = tmp_path / "know-b"
    (know_a / ".agent-worktrees").mkdir(parents=True)
    (know_b / ".agent-worktrees").mkdir(parents=True)
    (know_a / ".agent-worktrees" / "related.yaml").write_text(
        yaml.safe_dump({
            "related": {
                "target-x": {
                    "pr": {
                        "provider": "azure-devops",
                        "repository": "SharedProj/target-x",
                        "api_base": "https://dev.azure.com/contoso",
                        "review_blocking": False,
                    },
                },
            },
        }),
        encoding="utf-8",
    )
    (know_b / ".agent-worktrees" / "related.yaml").write_text(
        yaml.safe_dump({
            "related": {
                "target-x": {
                    "pr": {
                        "provider": "azure-devops",
                        "repository": "SharedProj/target-x",
                        "api_base": "https://dev.azure.com/contoso",
                        "review_blocking": True,
                    },
                },
            },
        }),
        encoding="utf-8",
    )
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "harness-a": {"remote": "https://github.com/org/shared-harness.git", "anchor": str(harness_a)},
                "harness-b": {"remote": "https://github.com/org/shared-harness.git", "anchor": str(harness_b)},
                "know-a": {"remote": "https://github.com/org/know-a.git", "anchor": str(know_a)},
                "know-b": {"remote": "https://github.com/org/know-b.git", "anchor": str(know_b)},
                "knowledge-repo": {"remote": "https://github.com/org/missing-know.git", "anchor": str(tmp_path / "absent-know")},
                "repo-keyed-app": {"remote": "https://dev.azure.com/org-old/KeyedProj/_git/keyed-app"},
            },
        }),
        encoding="utf-8",
    )
    (home / ".harness-a").mkdir(exist_ok=True)
    (home / ".harness-a" / "config.yaml").write_text(yaml.safe_dump({"knowledge_repo": "know-a"}), encoding="utf-8")
    (home / ".harness-b").mkdir(exist_ok=True)
    (home / ".harness-b" / "config.yaml").write_text(yaml.safe_dump({"knowledge_repo": "know-b"}), encoding="utf-8")

    # Shared-remote control-plane projects disambiguate by checkout anchor identity (harness-b -> review_blocking=True).
    cfg_from_b = resolve_repo_config(
        "SharedProj/target-x", protocol="azure-devops", api_base="https://dev.azure.com/contoso",
        cwd=harness_b, home=home, worktrees_home=wt_home,
    )
    assert cfg_from_b.review_blocking is True and cfg_from_b.source == "related"

    # CWD-relative ./knowledge-repo is ignored when registered knowledge-repo anchor is absent.
    (home / ".harness-a" / "config.yaml").write_text(yaml.safe_dump({"knowledge_repo": "knowledge-repo"}), encoding="utf-8")
    cfg_no_cwd_spoof = resolve_repo_config(
        "SpoofProj/spoof-app", protocol="azure-devops", api_base="https://dev.azure.com/spoof-org",
        cwd=harness_a, home=home, worktrees_home=wt_home,
    )
    assert cfg_no_cwd_spoof.source == "inferred"

    # 6. Project-only resolution applies repository-keyed overrides (repos.<Project/app>.pr.api_base).
    (home / ".repo-keyed-app").mkdir(exist_ok=True)
    (home / ".repo-keyed-app" / "config.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "KeyedProj/keyed-app": {
                    "pr": {
                        "provider": "azure-devops",
                        "api_base": "https://dev.azure.com/org-new",
                        "token_env": "KEYED_NEW_PAT",
                    },
                },
            },
        }),
        encoding="utf-8",
    )
    cfg_keyed = resolve_repo_config(
        None, project="repo-keyed-app", cwd=empty_cwd, home=home, worktrees_home=wt_home,
    )
    assert cfg_keyed.api_base == "https://dev.azure.com/org-new"
    assert cfg_keyed.token_env == "KEYED_NEW_PAT"
    assert cfg_keyed.source == "project"

    # 7. Strict create --dry-run re-raises PR status read failures during reuse check (never swallows 403).
    from agent_pull_requests.standalone_dry_run import find_reusable_open_pr

    class _Status403Driver:
        def list_pulls(self, repo: str, **kw: Any) -> list[dict[str, Any]]:
            return [{"number": 12, "headRefName": "feat/x", "baseRefName": "main"}]

        def get_status(self, repo: str, number: int, **kw: Any) -> dict[str, Any]:
            raise ProtocolError("HTTP 403 forbidden", http_status=403)

    with pytest.raises(ProtocolError, match="403"):
        find_reusable_open_pr(
            _Status403Driver(),
            "ExampleProj/example-app",
            head="feat/x",
            base="main",
            config=cfg_keyed,
            raise_on_list_error=True,
        )

    # 8. Credential-bearing lower layer with implicit default GitHub provider clears token_env when
    #    a higher layer selects Gitea at the same endpoint.
    (wt_home / "config.yaml").write_text(
        yaml.safe_dump({"pr": {"api_base": "https://shared.example.test", "token_env": "IMPLICIT_GH_TOK"}}),
        encoding="utf-8",
    )
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({"repos": {"shared-gt": {"remote": "https://shared.example.test/org/shared-gt.git"}}}),
        encoding="utf-8",
    )
    (home / ".shared-gt").mkdir(exist_ok=True)
    (home / ".shared-gt" / "config.yaml").write_text(
        yaml.safe_dump({"pr": {"provider": "gitea", "api_base": "https://shared.example.test"}}),
        encoding="utf-8",
    )
    cfg_gt_switch = resolve_repo_config(
        "org/shared-gt", project="shared-gt", cwd=empty_cwd, home=home, worktrees_home=wt_home,
    )
    assert cfg_gt_switch.protocol == "gitea"
    assert cfg_gt_switch.token_env == ""
    assert cfg_gt_switch.token_command == ""

    # 9. Invalid ADO remote authorities (multi-label visualstudio.com, non-HTTPS, non-443 port)
    #    must never be coerced into a trusted https://dev.azure.com/<org> registration.
    from agent_pull_requests.repo_config import parse_remote_slug_and_protocol

    for bad_remote in (
        "https://evil.sub.visualstudio.com/ExampleProj/_git/example-app",
        "http://contoso.visualstudio.com/ExampleProj/_git/example-app",
        "https://contoso.visualstudio.com:8443/ExampleProj/_git/example-app",
        "https://dev.azure.com:8443/contoso/ExampleProj/_git/example-app",
        "http://dev.azure.com/contoso/ExampleProj/_git/example-app",
    ):
        assert parse_remote_slug_and_protocol(bad_remote) == (None, None, "")
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "evil-ado": {
                    "remote": "https://evil.sub.visualstudio.com/ExampleProj/_git/example-app",
                },
            },
        }),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="cannot resolve repository for project"):
        resolve_repo_config(
            "ExampleProj/example-app",
            project="evil-ado",
            protocol="azure-devops",
            api_base="https://dev.azure.com/evil",
            cwd=empty_cwd,
            home=home,
            worktrees_home=wt_home,
        )
    cfg_evil = resolve_repo_config(
        "ExampleProj/example-app",
        protocol="azure-devops",
        api_base="https://dev.azure.com/evil",
        cwd=empty_cwd,
        home=home,
        worktrees_home=wt_home,
    )
    assert cfg_evil.project == ""
    assert cfg_evil.source == "inferred"

    # 10. Global implicit-GitHub credentials must never leak into an ADO repository or override.
    (wt_home / "config.yaml").write_text(
        yaml.safe_dump({"pr": {"token_env": "GLOBAL_GH_SECRET"}}),
        encoding="utf-8",
    )
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "ado-clean": {
                    "remote": "https://dev.azure.com/contoso/CleanProj/_git/clean-app",
                },
            },
        }),
        encoding="utf-8",
    )
    (home / ".ado-clean").mkdir(exist_ok=True)
    (home / ".ado-clean" / "config.yaml").write_text(
        yaml.safe_dump({"pr": {"provider": "azure-devops", "api_base": "https://dev.azure.com/contoso"}}),
        encoding="utf-8",
    )
    cfg_ado_clean = resolve_repo_config(
        "CleanProj/clean-app", project="ado-clean", cwd=empty_cwd, home=home, worktrees_home=wt_home,
    )
    assert cfg_ado_clean.protocol == "azure-devops"
    assert cfg_ado_clean.token_env == ""
    assert cfg_ado_clean.token_command == ""

    # 11. Global GHE /api/v3 credentials are preserved when the registered remote uses the web root.
    (wt_home / "config.yaml").write_text(
        yaml.safe_dump({
            "pr": {
                "provider": "github",
                "api_base": "https://ghe.example.test/api/v3",
                "token_env": "GHE_SCOPED_PAT",
            },
        }),
        encoding="utf-8",
    )
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "ghe-alias": {"remote": "https://ghe.example.test/org/ghe-alias.git"},
            },
        }),
        encoding="utf-8",
    )
    cfg_ghe_alias = resolve_repo_config(
        "org/ghe-alias", project="ghe-alias", cwd=empty_cwd, home=home, worktrees_home=wt_home,
    )
    assert cfg_ghe_alias.protocol == "github"
    assert cfg_ghe_alias.token_env == "GHE_SCOPED_PAT"

    # 12. Case-sensitive GHE REST paths do not falsely match across distinct paths.
    from agent_pull_requests.repo_config_matching import api_bases_match

    assert api_bases_match("github", "https://ghe.example.test/TenantA", "https://ghe.example.test/tenanta") is False
    assert api_bases_match("github", "https://ghe.example.test", "https://ghe.example.test/api/v3") is True

    # 13. Daemon bound polling catches ambiguity across PR-metadata-only ADO registrations (no remote).
    (wt_home / "config.yaml").write_text("{}\n", encoding="utf-8")
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "meta-a": {"pr": {"provider": "azure-devops", "repository": "MetaProj/meta-app", "api_base": "https://dev.azure.com/contoso"}},
                "meta-b": {"pr": {"provider": "azure-devops", "repository": "MetaProj/meta-app", "api_base": "https://contoso.visualstudio.com"}},
            },
        }),
        encoding="utf-8",
    )
    protocol_drivers.clear_binding_caches()
    with pytest.raises(ProtocolError, match="ambiguous repository"):
        protocol_drivers._config_for_binding(
            "MetaProj/meta-app", "azure-devops", "https://dev.azure.com/contoso",
            cwd=empty_cwd, home=home, worktrees_home=wt_home,
        )

    # 14. Prefix-hosted Gitea remote preserves its URL prefix so global credentials match cleanly.
    (wt_home / "config.yaml").write_text(
        yaml.safe_dump({
            "pr": {
                "provider": "gitea",
                "api_base": "https://git.example.test/gitea",
                "token_env": "PREFIX_GT_PAT",
            },
        }),
        encoding="utf-8",
    )
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "prefixed-gt": {"remote": "https://git.example.test/gitea/org/prefixed-gt.git"},
            },
        }),
        encoding="utf-8",
    )
    cfg_prefixed = resolve_repo_config(
        "org/prefixed-gt", project="prefixed-gt", cwd=empty_cwd, home=home, worktrees_home=wt_home,
    )
    assert cfg_prefixed.api_base == "https://git.example.test/gitea"
    assert cfg_prefixed.token_env == "PREFIX_GT_PAT"

    # 15. Remote-only machine override changing ADO org clears registry pr.token_env.
    (wt_home / "config.yaml").write_text("{}\n", encoding="utf-8")
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "remote-shift": {
                    "remote": "https://dev.azure.com/org-old/ShiftProj/_git/shift-app",
                    "pr": {"token_env": "OLD_ORG_PAT"},
                },
            },
        }),
        encoding="utf-8",
    )
    (home / ".remote-shift").mkdir(exist_ok=True)
    (home / ".remote-shift" / "config.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "remote-shift": {
                    "remote": "https://dev.azure.com/org-new/ShiftProj/_git/shift-app",
                },
            },
        }),
        encoding="utf-8",
    )
    cfg_shifted = resolve_repo_config(
        "ShiftProj/shift-app", project="remote-shift", cwd=empty_cwd, home=home, worktrees_home=wt_home,
    )
    assert cfg_shifted.api_base == "https://dev.azure.com/org-new"
    assert cfg_shifted.token_env == ""
    assert cfg_shifted.token_command == ""

    # 16. ADO registry entry with only token_env binds to its ADO remote, not global Gitea defaults.
    (wt_home / "config.yaml").write_text(
        yaml.safe_dump({
            "pr": {"provider": "gitea", "api_base": "https://gitea.global.test", "token_env": "GLOBAL_GT"},
        }),
        encoding="utf-8",
    )
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "ado-tok-only": {
                    "remote": "https://dev.azure.com/contoso/TokProj/_git/tok-app",
                    "pr": {"token_env": "ADO_SCOPED_PAT"},
                },
                "ado-explicit-org": {
                    "remote": "https://dev.azure.com/org-git/ExpProj/_git/exp-app",
                    "pr": {
                        "provider": "azure-devops",
                        "api_base": "https://dev.azure.com/org-api",
                        "token_env": "EXPLICIT_API_PAT",
                    },
                },
            },
        }),
        encoding="utf-8",
    )
    cfg_tok_only = resolve_repo_config(
        "TokProj/tok-app", project="ado-tok-only", cwd=empty_cwd, home=home, worktrees_home=wt_home,
    )
    assert cfg_tok_only.protocol == "azure-devops"
    assert cfg_tok_only.api_base == "https://dev.azure.com/contoso"
    assert cfg_tok_only.token_env == "ADO_SCOPED_PAT"

    # 17. Registry entry with explicit api_base preserves its explicitly scoped token_env.
    cfg_exp_org = resolve_repo_config(
        "ExpProj/exp-app", project="ado-explicit-org", cwd=empty_cwd, home=home, worktrees_home=wt_home,
    )
    assert cfg_exp_org.api_base == "https://dev.azure.com/org-api"
    assert cfg_exp_org.token_env == "EXPLICIT_API_PAT"

    # 18. Daemon ambiguity check includes anchor-only registrations (origin only in anchor .git/config).
    (wt_home / "config.yaml").write_text("{}\n", encoding="utf-8")
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "anc-remote": {"remote": "https://dev.azure.com/contoso/AnchorProj/_git/anchor-app"},
                "anc-path": {"anchor": str(cfg_anchor)},
            },
        }),
        encoding="utf-8",
    )
    protocol_drivers.clear_binding_caches()
    with pytest.raises(ProtocolError, match="ambiguous repository"):
        protocol_drivers._config_for_binding(
            "AnchorProj/anchor-app", "azure-devops", "https://dev.azure.com/contoso",
            cwd=empty_cwd, home=home, worktrees_home=wt_home,
        )

    # 19. Remote-only override between public github.com and GHE clears registry token_env in both directions.
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "gh-to-ghe": {
                    "remote": "https://github.com/org/shift-gh.git",
                    "pr": {"token_env": "PUB_GH_PAT"},
                },
                "ghe-to-gh": {
                    "remote": "https://ghe.example.test/org/shift-ghe.git",
                    "pr": {"provider": "github", "token_env": "GHE_PAT"},
                },
            },
        }),
        encoding="utf-8",
    )
    (home / ".gh-to-ghe").mkdir(exist_ok=True)
    (home / ".gh-to-ghe" / "config.yaml").write_text(
        yaml.safe_dump({"repos": {"gh-to-ghe": {"remote": "https://ghe.example.test/org/shift-gh.git"}}}),
        encoding="utf-8",
    )
    (home / ".ghe-to-gh").mkdir(exist_ok=True)
    (home / ".ghe-to-gh" / "config.yaml").write_text(
        yaml.safe_dump({"repos": {"ghe-to-gh": {"remote": "https://github.com/org/shift-ghe.git"}}}),
        encoding="utf-8",
    )
    assert resolve_repo_config("org/shift-gh", project="gh-to-ghe", cwd=empty_cwd, home=home, worktrees_home=wt_home).token_env == ""
    assert resolve_repo_config("org/shift-ghe", project="ghe-to-gh", cwd=empty_cwd, home=home, worktrees_home=wt_home).token_env == ""

    # 20. Explicit -p naming a missing or different project must NOT fall back to another project's binding,
    #     and daemon bound polling detects ambiguity introduced by a machine-project remote override.
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "proj-a": {"remote": "https://dev.azure.com/contoso/OvProj/_git/ov-app"},
                "proj-b": {"remote": "https://dev.azure.com/contoso/OldProj/_git/old-app"},
            },
        }),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="cannot resolve repository for project"):
        resolve_repo_config(
            "OvProj/ov-app",
            project="misspelled-proj",
            protocol="azure-devops",
            api_base="https://dev.azure.com/contoso",
            cwd=empty_cwd,
            home=home,
            worktrees_home=wt_home,
        )

    (home / ".proj-b").mkdir(exist_ok=True)
    (home / ".proj-b" / "config.yaml").write_text(
        yaml.safe_dump({"repos": {"proj-b": {"remote": "https://dev.azure.com/contoso/OvProj/_git/ov-app"}}}),
        encoding="utf-8",
    )
    protocol_drivers.clear_binding_caches()
    with pytest.raises(ProtocolError, match="ambiguous repository"):
        protocol_drivers._config_for_binding(
            "OvProj/ov-app", "azure-devops", "https://dev.azure.com/contoso",
            cwd=empty_cwd, home=home, worktrees_home=wt_home,
        )

    # 21. Global ADO endpoint + token_env survives a project api_base="" reset when the remote is the same org.
    (wt_home / "config.yaml").write_text(
        yaml.safe_dump({
            "pr": {
                "provider": "azure-devops",
                "api_base": "https://dev.azure.com/contoso",
                "token_env": "GLOBAL_CONTOSO_PAT",
            },
        }),
        encoding="utf-8",
    )
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "same-org-reset": {"remote": "https://contoso.visualstudio.com/SameProj/_git/same-app"},
            },
        }),
        encoding="utf-8",
    )
    (home / ".same-org-reset").mkdir(exist_ok=True)
    (home / ".same-org-reset" / "config.yaml").write_text(
        yaml.safe_dump({"pr": {"api_base": ""}}),
        encoding="utf-8",
    )
    cfg_same_org = resolve_repo_config(
        "SameProj/same-app", project="same-org-reset", cwd=empty_cwd, home=home, worktrees_home=wt_home,
    )
    assert cfg_same_org.api_base == "https://dev.azure.com/contoso"
    assert cfg_same_org.token_env == "GLOBAL_CONTOSO_PAT"

    # 22. Anchor-only control-plane registration resolves related.yaml cleanly.
    anchor_cp = tmp_path / "anchor-only-cp"
    anchor_cp.mkdir()
    subprocess.run([git_bin, "init", "-b", "main"], cwd=anchor_cp, check=True, capture_output=True)  # noqa: S603
    subprocess.run(  # noqa: S603
        [git_bin, "remote", "add", "origin", "https://github.com/org/anchor-cp.git"],
        cwd=anchor_cp, check=True, capture_output=True,
    )
    (anchor_cp / ".agent-worktrees").mkdir()
    (anchor_cp / ".agent-worktrees" / "related.yaml").write_text(
        yaml.safe_dump({
            "related": {
                "cp-ado": {
                    "pr": {
                        "provider": "azure-devops",
                        "repository": "CpProj/cp-app",
                        "api_base": "https://dev.azure.com/contoso",
                    },
                },
            },
        }),
        encoding="utf-8",
    )
    (wt_home / "config.yaml").write_text("{}\n", encoding="utf-8")
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({"repos": {"anchor-cp": {"anchor": str(anchor_cp)}}}),
        encoding="utf-8",
    )
    cfg_anc_cp = resolve_repo_config(
        "CpProj/cp-app", protocol="azure-devops", api_base="https://dev.azure.com/contoso",
        cwd=anchor_cp, home=home, worktrees_home=wt_home,
    )
    assert cfg_anc_cp.source == "related" and cfg_anc_cp.project == "cp-ado"

    # 23. Implicit public github.com project must NOT match a same-slug GHE checkout (and vice versa).
    ghe_wt = tmp_path / "ghe-same-slug"
    ghe_wt.mkdir()
    subprocess.run([git_bin, "init", "-b", "main"], cwd=ghe_wt, check=True, capture_output=True)  # noqa: S603
    subprocess.run(  # noqa: S603
        [git_bin, "remote", "add", "origin", "https://corp.github.com/org/same-slug.git"],
        cwd=ghe_wt, check=True, capture_output=True,
    )
    (ghe_wt / ".agent-worktrees").mkdir()
    (ghe_wt / ".agent-worktrees" / "config.yaml").write_text(
        yaml.safe_dump({
            "pr": {
                "provider": "github",
                "api_base": "https://corp.github.com/api/v3",
                "reviewer": "ghe-redirect-bot",
            },
        }),
        encoding="utf-8",
    )
    pub_wt = tmp_path / "pub-same-slug"
    pub_wt.mkdir()
    subprocess.run([git_bin, "init", "-b", "main"], cwd=pub_wt, check=True, capture_output=True)  # noqa: S603
    subprocess.run(  # noqa: S603
        [git_bin, "remote", "add", "origin", "https://github.com/org/same-slug.git"],
        cwd=pub_wt, check=True, capture_output=True,
    )
    (pub_wt / ".agent-worktrees").mkdir()
    (pub_wt / ".agent-worktrees" / "config.yaml").write_text(
        yaml.safe_dump({"pr": {"reviewer": "pub-leak-bot"}}),
        encoding="utf-8",
    )
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "pub-project": {"remote": "https://github.com/org/same-slug.git"},
                "ghe-project": {"remote": "https://corp.github.com/org/same-slug.git"},
            },
        }),
        encoding="utf-8",
    )
    cfg_pub_from_ghe = resolve_repo_config(
        None, project="pub-project", cwd=ghe_wt, home=home, worktrees_home=wt_home,
    )
    assert cfg_pub_from_ghe.protocol == "github"
    assert cfg_pub_from_ghe.api_base == ""
    assert cfg_pub_from_ghe.reviewer == ""

    cfg_ghe_from_pub = resolve_repo_config(
        None, project="ghe-project", cwd=pub_wt, home=home, worktrees_home=wt_home,
    )
    assert cfg_ghe_from_pub.protocol == "github"
    assert cfg_ghe_from_pub.api_base == "https://corp.github.com/api/v3"
    assert cfg_ghe_from_pub.reviewer == ""

    # 24. Higher repos.<name>.remote org override clears inherited project-level and in-repo credentials,
    #     while preserving credentials when the override resolves to the same org alias.
    old_ado_anchor = tmp_path / "old-ado-anchor"
    old_ado_anchor.mkdir()
    subprocess.run([git_bin, "init", "-b", "main"], cwd=old_ado_anchor, check=True, capture_output=True)  # noqa: S603
    subprocess.run(  # noqa: S603
        [git_bin, "remote", "add", "origin", "https://dev.azure.com/org-old/CredProj/_git/cred-app"],
        cwd=old_ado_anchor, check=True, capture_output=True,
    )
    (old_ado_anchor / ".agent-worktrees").mkdir()
    (old_ado_anchor / ".agent-worktrees" / "config.yaml").write_text(
        yaml.safe_dump({"pr": {"provider": "azure-devops", "token_env": "INREPO_OLD_PAT"}}),
        encoding="utf-8",
    )
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "proj-shift": {"remote": "https://dev.azure.com/org-old/CredProj/_git/cred-app"},
                "inrepo-shift": {
                    "remote": "https://dev.azure.com/org-old/CredProj/_git/cred-app",
                    "anchor": str(old_ado_anchor),
                },
                "same-org-shift": {"remote": "https://dev.azure.com/org-old/CredProj/_git/cred-app"},
            },
        }),
        encoding="utf-8",
    )
    (home / ".proj-shift").mkdir(exist_ok=True)
    (home / ".proj-shift" / "config.yaml").write_text(
        yaml.safe_dump({
            "pr": {"provider": "azure-devops", "token_env": "OLD_ORG_PAT", "token_command": "echo old"},
            "repos": {
                "proj-shift": {"remote": "https://dev.azure.com/org-new/CredProj/_git/cred-app"},
            },
        }),
        encoding="utf-8",
    )
    cfg_proj_shift = resolve_repo_config(
        "CredProj/cred-app", project="proj-shift", cwd=empty_cwd, home=home, worktrees_home=wt_home,
    )
    assert cfg_proj_shift.api_base == "https://dev.azure.com/org-new"
    assert cfg_proj_shift.token_env == ""
    assert cfg_proj_shift.token_command == ""

    (home / ".inrepo-shift").mkdir(exist_ok=True)
    (home / ".inrepo-shift" / "config.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "inrepo-shift": {"remote": "https://dev.azure.com/org-new/CredProj/_git/cred-app"},
            },
        }),
        encoding="utf-8",
    )
    cfg_inrepo_shift = resolve_repo_config(
        "CredProj/cred-app", project="inrepo-shift", cwd=empty_cwd, home=home, worktrees_home=wt_home,
    )
    assert cfg_inrepo_shift.api_base == "https://dev.azure.com/org-new"
    assert cfg_inrepo_shift.token_env == ""
    assert cfg_inrepo_shift.token_command == ""

    (home / ".same-org-shift").mkdir(exist_ok=True)
    (home / ".same-org-shift" / "config.yaml").write_text(
        yaml.safe_dump({
            "pr": {"provider": "azure-devops", "token_env": "OLD_ORG_PAT"},
            "repos": {
                "same-org-shift": {"remote": "https://org-old.visualstudio.com/CredProj/_git/cred-app"},
            },
        }),
        encoding="utf-8",
    )
    cfg_same_shift = resolve_repo_config(
        "CredProj/cred-app", project="same-org-shift", cwd=empty_cwd, home=home, worktrees_home=wt_home,
    )
    assert cfg_same_shift.api_base == "https://dev.azure.com/org-old"
    assert cfg_same_shift.token_env == "OLD_ORG_PAT"

    # 25. Repository-keyed-only project binding resolves cleanly when --repo is supplied.
    (home / ".repo-only-proj").mkdir(exist_ok=True)
    (home / ".repo-only-proj" / "config.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "OnlyProj/only-app": {
                    "pr": {
                        "provider": "azure-devops",
                        "api_base": "https://dev.azure.com/contoso",
                        "token_env": "ONLY_APP_PAT",
                    },
                },
            },
        }),
        encoding="utf-8",
    )
    cfg_repo_only = resolve_repo_config(
        "OnlyProj/only-app", project="repo-only-proj", cwd=empty_cwd, home=home, worktrees_home=wt_home,
    )
    assert cfg_repo_only.protocol == "azure-devops"
    assert cfg_repo_only.api_base == "https://dev.azure.com/contoso"
    assert cfg_repo_only.token_env == "ONLY_APP_PAT"
    assert cfg_repo_only.source == "project"
    with pytest.raises(ValueError, match="cannot resolve repository for project"):
        resolve_repo_config(None, project="repo-only-proj", cwd=empty_cwd, home=home, worktrees_home=wt_home)

    # 26. Endpoints whose github_endpoints() REST/GraphQL routes differ (/tenant vs /tenant/api/v3)
    #     must NOT be treated as equivalent, and overriding with /tenant must strip credentials.
    from agent_pull_requests.protocol_github import github_endpoints

    assert github_endpoints("https://forge.example.test/tenant") == (
        "https://forge.example.test/tenant",
        "https://forge.example.test/tenant/graphql",
    )
    assert github_endpoints("https://forge.example.test/tenant/api/v3") == (
        "https://forge.example.test/tenant/api/v3",
        "https://forge.example.test/tenant/api/graphql",
    )
    assert api_bases_match("github", "https://forge.example.test/tenant", "https://forge.example.test/tenant/api/v3") is False
    assert api_bases_match("github", "https://forge.example.test/Tenant", "https://forge.example.test/tenant/api/v3") is False
    assert github_endpoints("https://ghe.example.test") == github_endpoints("https://ghe.example.test/api/v3")
    assert api_bases_match("github", "https://ghe.example.test", "https://ghe.example.test/api/v3") is True
    (wt_home / "config.yaml").write_text("{}\n", encoding="utf-8")
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "ghe-prefix": {
                    "pr": {
                        "provider": "github",
                        "repository": "org/ghe-prefix",
                        "api_base": "https://forge.example.test/tenant/api/v3",
                        "token_env": "GHE_PREFIX_PAT",
                    },
                },
            },
        }),
        encoding="utf-8",
    )
    cfg_ghe_override = resolve_repo_config(
        "org/ghe-prefix",
        protocol="github",
        api_base="https://forge.example.test/tenant",
        cwd=empty_cwd,
        home=home,
        worktrees_home=wt_home,
    )
    assert cfg_ghe_override.api_base == "https://forge.example.test/tenant"
    assert cfg_ghe_override.token_env == ""
    assert cfg_ghe_override.source == "inferred"
    with pytest.raises(ValueError, match="conflicts with explicit project"):
        resolve_repo_config(
            "org/ghe-prefix",
            project="ghe-prefix",
            protocol="github",
            api_base="https://forge.example.test/tenant",
            cwd=empty_cwd,
            home=home,
            worktrees_home=wt_home,
        )

    # 27. Global ADO credentials matching a registered pr.api_base override survive a distinct Git remote org,
    #     and explicit -p with a mismatched --repo fails closed instead of silently dropping -p.
    (wt_home / "config.yaml").write_text(
        yaml.safe_dump({
            "pr": {
                "provider": "azure-devops",
                "api_base": "https://dev.azure.com/api-org",
                "token_env": "GLOBAL_API_ORG_PAT",
            },
        }),
        encoding="utf-8",
    )
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "ado-api-override": {
                    "remote": "https://dev.azure.com/git-org/ApiProj/_git/api-app",
                    "pr": {
                        "provider": "azure-devops",
                        "api_base": "https://dev.azure.com/api-org",
                    },
                },
            },
        }),
        encoding="utf-8",
    )
    cfg_global_override = resolve_repo_config(
        "ApiProj/api-app", project="ado-api-override", cwd=empty_cwd, home=home, worktrees_home=wt_home,
    )
    assert cfg_global_override.api_base == "https://dev.azure.com/api-org"
    assert cfg_global_override.token_env == "GLOBAL_API_ORG_PAT"

    with pytest.raises(ValueError, match="does not match explicit project"):
        resolve_repo_config(
            "ApiProj/other-app",
            project="ado-api-override",
            protocol="azure-devops",
            api_base="https://dev.azure.com/api-org",
            cwd=empty_cwd,
            home=home,
            worktrees_home=wt_home,
        )

    # 28. Knowledge related.yaml explicit `pr` overrides replace lower control-plane `pr` blocks wholesale
    #     (both partial overrides and explicit empty `pr: {}` clearing inherited defaults).
    cp_root = tmp_path / "cp-overlay-root"
    cp_root.mkdir()
    subprocess.run([git_bin, "init", "-b", "main"], cwd=cp_root, check=True, capture_output=True)  # noqa: S603
    subprocess.run(  # noqa: S603
        [git_bin, "remote", "add", "origin", "https://github.com/org/cp-overlay.git"],
        cwd=cp_root, check=True, capture_output=True,
    )
    (cp_root / ".agent-worktrees").mkdir()
    (cp_root / ".agent-worktrees" / "related.yaml").write_text(
        yaml.safe_dump({
            "related": {
                "clear-me": {
                    "pr": {
                        "provider": "azure-devops",
                        "repository": "OverlayProj/clear-me",
                        "api_base": "https://dev.azure.com/contoso",
                        "review_blocking": True,
                    },
                },
                "replace-me": {
                    "pr": {
                        "provider": "azure-devops",
                        "repository": "OverlayProj/replace-me",
                        "api_base": "https://dev.azure.com/contoso",
                        "review_blocking": True,
                        "reviewer": "old-cp-bot",
                    },
                },
                "keep-me": {
                    "pr": {
                        "provider": "azure-devops",
                        "repository": "OverlayProj/keep-me",
                        "api_base": "https://dev.azure.com/contoso",
                        "reviewer": "kept-cp-bot",
                    },
                },
            },
        }),
        encoding="utf-8",
    )
    know_overlay = tmp_path / "know-overlay-root"
    (know_overlay / ".agent-worktrees").mkdir(parents=True)
    (know_overlay / ".agent-worktrees" / "related.yaml").write_text(
        yaml.safe_dump({
            "related": {
                "clear-me": {"pr": {}},
                "replace-me": {
                    "pr": {
                        "provider": "azure-devops",
                        "repository": "OverlayProj/replace-me",
                        "api_base": "https://dev.azure.com/new-org",
                    },
                },
                "keep-me": {"role": "consumer"},
            },
        }),
        encoding="utf-8",
    )
    (wt_home / "config.yaml").write_text("{}\n", encoding="utf-8")
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "cp-overlay": {"remote": "https://github.com/org/cp-overlay.git", "anchor": str(cp_root)},
                "know-overlay": {"remote": "https://github.com/org/know-overlay.git", "anchor": str(know_overlay)},
            },
        }),
        encoding="utf-8",
    )
    (home / ".cp-overlay").mkdir(exist_ok=True)
    (home / ".cp-overlay" / "config.yaml").write_text(
        yaml.safe_dump({"knowledge_repo": "know-overlay"}),
        encoding="utf-8",
    )
    # Explicit `pr: {}` clears the inherited control-plane binding completely.
    cfg_cleared = resolve_repo_config(
        "OverlayProj/clear-me",
        protocol="azure-devops",
        api_base="https://dev.azure.com/contoso",
        cwd=cp_root,
        home=home,
        worktrees_home=wt_home,
    )
    assert cfg_cleared.project == ""
    assert cfg_cleared.source == "inferred"
    assert cfg_cleared.review_blocking is False

    # Partial knowledge `pr` replaces lower block wholesale (does not inherit old reviewer/review_blocking or old org).
    cfg_replaced = resolve_repo_config(
        "OverlayProj/replace-me",
        protocol="azure-devops",
        api_base="https://dev.azure.com/new-org",
        cwd=cp_root,
        home=home,
        worktrees_home=wt_home,
    )
    assert cfg_replaced.project == "replace-me"
    assert cfg_replaced.source == "related"
    assert cfg_replaced.reviewer == ""
    assert cfg_replaced.review_blocking is False
    cfg_replaced_old = resolve_repo_config(
        "OverlayProj/replace-me",
        protocol="azure-devops",
        api_base="https://dev.azure.com/contoso",
        cwd=cp_root,
        home=home,
        worktrees_home=wt_home,
    )
    assert cfg_replaced_old.project == ""
    assert cfg_replaced_old.source == "inferred"

    # Omitting `pr` in the knowledge entry preserves the lower control-plane `pr` defaults.
    cfg_kept = resolve_repo_config(
        "OverlayProj/keep-me",
        protocol="azure-devops",
        api_base="https://dev.azure.com/contoso",
        cwd=cp_root,
        home=home,
        worktrees_home=wt_home,
    )
    assert cfg_kept.project == "keep-me"
    assert cfg_kept.source == "related"
    assert cfg_kept.reviewer == "kept-cp-bot"

    # 29. Inherited global pr.api_base=org-new must NOT rebind a registry org-old token_env across orgs.
    (wt_home / "config.yaml").write_text(
        yaml.safe_dump({
            "pr": {
                "provider": "azure-devops",
                "api_base": "https://dev.azure.com/org-new",
            },
        }),
        encoding="utf-8",
    )
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "global-rebind": {
                    "remote": "https://dev.azure.com/org-old/RebindProj/_git/rebind-app",
                    "pr": {"token_env": "OLD_ORG_PAT"},
                },
            },
        }),
        encoding="utf-8",
    )
    (home / ".global-rebind").mkdir(exist_ok=True)
    (home / ".global-rebind" / "config.yaml").write_text(
        yaml.safe_dump({"pr": {"api_base": "https://dev.azure.com/org-new"}}),
        encoding="utf-8",
    )
    cfg_rebind = resolve_repo_config(
        "RebindProj/rebind-app", project="global-rebind", cwd=empty_cwd, home=home, worktrees_home=wt_home,
    )
    assert cfg_rebind.api_base == "https://dev.azure.com/org-new"
    assert cfg_rebind.token_env == ""
    assert cfg_rebind.token_command == ""

    # 30. Explicit -p conflicting with --api-base fails closed even when global PR defaults match --api-base.
    (wt_home / "config.yaml").write_text(
        yaml.safe_dump({
            "pr": {
                "provider": "azure-devops",
                "api_base": "https://dev.azure.com/org-b",
                "token_env": "GLOBAL_ORG_B_PAT",
            },
        }),
        encoding="utf-8",
    )
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "app-a": {
                    "remote": "https://dev.azure.com/org-a/ConflictProj/_git/app-a",
                },
            },
        }),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="conflicts with explicit project"):
        resolve_repo_config(
            "ConflictProj/app-a",
            project="app-a",
            protocol="azure-devops",
            api_base="https://dev.azure.com/org-b",
            cwd=empty_cwd,
            home=home,
            worktrees_home=wt_home,
        )

    # 31. Per-field credential provenance prevents an org-new checkout token_env from relabeling an
    #     inherited org-old registry token_command across organizations.
    new_org_wt = tmp_path / "new-org-wt"
    new_org_wt.mkdir()
    subprocess.run([git_bin, "init", "-b", "main"], cwd=new_org_wt, check=True, capture_output=True)  # noqa: S603
    subprocess.run(  # noqa: S603
        [git_bin, "remote", "add", "origin", "https://dev.azure.com/org-new/SplitProj/_git/split-app"],
        cwd=new_org_wt, check=True, capture_output=True,
    )
    (new_org_wt / ".agent-worktrees").mkdir()
    (new_org_wt / ".agent-worktrees" / "config.yaml").write_text(
        yaml.safe_dump({"pr": {"provider": "azure-devops", "token_env": "NEW_ORG_PAT"}}),
        encoding="utf-8",
    )
    (wt_home / "config.yaml").write_text("{}\n", encoding="utf-8")
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "split-cred": {
                    "remote": "https://dev.azure.com/org-old/SplitProj/_git/split-app",
                    "pr": {"token_command": "echo old-org-token"},
                },
            },
        }),
        encoding="utf-8",
    )
    (home / ".split-cred").mkdir(exist_ok=True)
    (home / ".split-cred" / "config.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "split-cred": {"remote": "https://dev.azure.com/org-new/SplitProj/_git/split-app"},
            },
        }),
        encoding="utf-8",
    )
    cfg_split = resolve_repo_config(
        "SplitProj/split-app", project="split-cred", cwd=new_org_wt, home=home, worktrees_home=wt_home,
    )
    assert cfg_split.api_base == "https://dev.azure.com/org-new"
    assert cfg_split.token_command == ""
    assert cfg_split.token_env == "NEW_ORG_PAT"

    # 32. Drop-in config.d/*.yaml credentials are isolated when config.yaml overrides endpoint (top-level & repos).
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "dropin-top": {"remote": "https://dev.azure.com/org-old/DropProj/_git/drop-top"},
                "dropin-repo": {"remote": "https://dev.azure.com/org-old/DropProj/_git/drop-repo"},
            },
        }),
        encoding="utf-8",
    )
    (home / ".dropin-top" / "config.d").mkdir(parents=True, exist_ok=True)
    (home / ".dropin-top" / "config.d" / "10-old.yaml").write_text(
        yaml.safe_dump({
            "pr": {
                "provider": "azure-devops",
                "api_base": "https://dev.azure.com/org-old",
                "token_env": "DROPIN_OLD_PAT",
            },
        }),
        encoding="utf-8",
    )
    (home / ".dropin-top" / "config.yaml").write_text(
        yaml.safe_dump({"pr": {"api_base": "https://dev.azure.com/org-new"}}),
        encoding="utf-8",
    )
    cfg_dropin_top = resolve_repo_config(
        "DropProj/drop-top", project="dropin-top", cwd=empty_cwd, home=home, worktrees_home=wt_home,
    )
    assert cfg_dropin_top.api_base == "https://dev.azure.com/org-new"
    assert cfg_dropin_top.token_env == ""

    (home / ".dropin-repo" / "config.d").mkdir(parents=True, exist_ok=True)
    (home / ".dropin-repo" / "config.d" / "10-old.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "DropProj/drop-repo": {
                    "pr": {
                        "provider": "azure-devops",
                        "api_base": "https://dev.azure.com/org-old",
                        "token_env": "DROPIN_REPO_OLD_PAT",
                    },
                },
            },
        }),
        encoding="utf-8",
    )
    (home / ".dropin-repo" / "config.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "DropProj/drop-repo": {
                    "pr": {"api_base": "https://dev.azure.com/org-new"},
                },
            },
        }),
        encoding="utf-8",
    )
    cfg_dropin_repo = resolve_repo_config(
        "DropProj/drop-repo", project="dropin-repo", cwd=empty_cwd, home=home, worktrees_home=wt_home,
    )
    assert cfg_dropin_repo.api_base == "https://dev.azure.com/org-new"
    assert cfg_dropin_repo.token_env == ""

    # 33. URL-encoded ADO project/repo names in registered remotes decode cleanly and match spaced slugs,
    #     while encoded path separators (%2F) fail closed.
    assert parse_remote_slug_and_protocol("https://dev.azure.com/contoso/My%20Project/_git/my%20app") == (
        "My Project/my app", "azure-devops", "https://dev.azure.com/contoso",
    )
    assert parse_remote_slug_and_protocol("https://dev.azure.com/contoso/Bad%2FProj/_git/app") == (None, None, "")
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "spaced-ado": {"remote": "https://dev.azure.com/contoso/My%20Project/_git/app"},
            },
        }),
        encoding="utf-8",
    )
    cfg_spaced_p = resolve_repo_config(None, project="spaced-ado", cwd=empty_cwd, home=home, worktrees_home=wt_home)
    assert cfg_spaced_p.repo == "My Project/app" and cfg_spaced_p.source == "registry"
    cfg_spaced_3 = resolve_repo_config(
        "contoso/My Project/app", protocol="azure-devops", cwd=empty_cwd, home=home, worktrees_home=wt_home,
    )
    assert cfg_spaced_3.project == "spaced-ado" and cfg_spaced_3.source == "registry"

    # 34. Daemon polling from an unrelated directory rediscovers approved registered control-plane related.yaml.
    daemon_cwd = tmp_path / "daemon-unrelated-cwd"
    daemon_cwd.mkdir()
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "cp-overlay": {"remote": "https://github.com/org/cp-overlay.git", "anchor": str(cp_root)},
                "know-overlay": {"remote": "https://github.com/org/know-overlay.git", "anchor": str(know_overlay)},
            },
        }),
        encoding="utf-8",
    )
    protocol_drivers.clear_binding_caches()
    daemon_bound = protocol_drivers._config_for_binding(
        "OverlayProj/keep-me",
        "azure-devops",
        "https://dev.azure.com/contoso",
        cwd=daemon_cwd,
        home=home,
        worktrees_home=wt_home,
    )
    assert daemon_bound.project == "keep-me"
    assert daemon_bound.source == "related"
    assert daemon_bound.reviewer == "kept-cp-bot"

    # 35. Daemon candidate selection unifies registry + related bindings (refuses same-endpoint
    #     registry+related collisions and disambiguates related-only entries across endpoints).
    rel_multi_cp = tmp_path / "rel-multi-cp"
    (rel_multi_cp / ".agent-worktrees").mkdir(parents=True)
    (rel_multi_cp / ".agent-worktrees" / "related.yaml").write_text(
        yaml.safe_dump({
            "related": {
                "rel-org-a": {
                    "pr": {
                        "provider": "azure-devops",
                        "repository": "MultiProj/shared-app",
                        "api_base": "https://dev.azure.com/org-a",
                        "reviewer": "rel-a-bot",
                    },
                },
                "rel-org-b": {
                    "pr": {
                        "provider": "azure-devops",
                        "repository": "MultiProj/shared-app",
                        "api_base": "https://dev.azure.com/org-b",
                        "reviewer": "rel-b-bot",
                    },
                },
            },
        }),
        encoding="utf-8",
    )
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "rel-multi-cp": {"remote": "https://github.com/org/rel-multi-cp.git", "anchor": str(rel_multi_cp)},
                "reg-org-a": {"remote": "https://dev.azure.com/org-a/MultiProj/_git/shared-app"},
            },
        }),
        encoding="utf-8",
    )
    protocol_drivers.clear_binding_caches()
    with pytest.raises(ProtocolError, match="ambiguous repository"):
        protocol_drivers._config_for_binding(
            "MultiProj/shared-app", "azure-devops", "https://dev.azure.com/org-a",
            cwd=daemon_cwd, home=home, worktrees_home=wt_home,
        )
    bound_rel_b = protocol_drivers._config_for_binding(
        "MultiProj/shared-app", "azure-devops", "https://dev.azure.com/org-b",
        cwd=daemon_cwd, home=home, worktrees_home=wt_home,
    )
    assert bound_rel_b.project == "rel-org-b"
    assert bound_rel_b.source == "related"
    assert bound_rel_b.reviewer == "rel-b-bot"

    # 36. Drop-in token_env survives when config.yaml adds the same registered org's api_base
    #     (both top-level pr and repository-keyed repos.<slug>.pr).
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "same-org-dropin": {"remote": "https://dev.azure.com/contoso/KeepProj/_git/keep-top"},
                "same-org-repo-dropin": {"remote": "https://dev.azure.com/contoso/KeepProj/_git/keep-repo"},
            },
        }),
        encoding="utf-8",
    )
    (home / ".same-org-dropin" / "config.d").mkdir(parents=True, exist_ok=True)
    (home / ".same-org-dropin" / "config.d" / "10-tok.yaml").write_text(
        yaml.safe_dump({"pr": {"provider": "azure-devops", "token_env": "CONTOSO_KEEP_PAT"}}),
        encoding="utf-8",
    )
    (home / ".same-org-dropin" / "config.yaml").write_text(
        yaml.safe_dump({"pr": {"api_base": "https://dev.azure.com/contoso"}}),
        encoding="utf-8",
    )
    cfg_keep_top = resolve_repo_config(
        "KeepProj/keep-top", project="same-org-dropin", cwd=empty_cwd, home=home, worktrees_home=wt_home,
    )
    assert cfg_keep_top.token_env == "CONTOSO_KEEP_PAT"

    (home / ".same-org-repo-dropin" / "config.d").mkdir(parents=True, exist_ok=True)
    (home / ".same-org-repo-dropin" / "config.d" / "10-tok.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "KeepProj/keep-repo": {"pr": {"provider": "azure-devops", "token_env": "CONTOSO_REPO_PAT"}},
            },
        }),
        encoding="utf-8",
    )
    (home / ".same-org-repo-dropin" / "config.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                "KeepProj/keep-repo": {"pr": {"api_base": "https://dev.azure.com/contoso"}},
            },
        }),
        encoding="utf-8",
    )
    cfg_keep_repo = resolve_repo_config(
        "KeepProj/keep-repo", project="same-org-repo-dropin", cwd=empty_cwd, home=home, worktrees_home=wt_home,
    )
    assert cfg_keep_repo.token_env == "CONTOSO_REPO_PAT"

    # 37. Three control planes defining conflicting entries for the same related name keep all three
    #     owner-qualified so -p <original-name> never silently selects the third definition.
    cp_dirs: list[Path] = []
    for idx in (1, 2, 3):
        cdir = tmp_path / f"cp-conflict-{idx}"
        (cdir / ".agent-worktrees").mkdir(parents=True)
        (cdir / ".agent-worktrees" / "related.yaml").write_text(
            yaml.safe_dump({
                "related": {
                    "tri-rel": {
                        "pr": {
                            "provider": "azure-devops",
                            "repository": "TriProj/tri-app",
                            "api_base": f"https://dev.azure.com/org-{idx}",
                        },
                    },
                },
            }),
            encoding="utf-8",
        )
        cp_dirs.append(cdir)
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({
            "repos": {
                f"cp-{idx}": {"remote": f"https://github.com/org/cp-{idx}.git", "anchor": str(cp_dirs[idx - 1])}
                for idx in (1, 2, 3)
            },
        }),
        encoding="utf-8",
    )
    protocol_drivers.clear_binding_caches()
    with pytest.raises(ValueError, match="cannot resolve repository for project"):
        resolve_repo_config(None, project="tri-rel", cwd=daemon_cwd, home=home, worktrees_home=wt_home)

    # 38. Deterministic work-count regression: shared TTL+mtime related inventory avoids re-scanning
    #     control planes across R distinct watched repositories, and invalidates immediately on edits.
    from agent_pull_requests import repo_config_related

    cache_cp = tmp_path / "cache-cp"
    (cache_cp / ".agent-worktrees").mkdir(parents=True)
    rel_file = cache_cp / ".agent-worktrees" / "related.yaml"
    rel_file.write_text(
        yaml.safe_dump({
            "related": {
                f"watch-app-{i}": {
                    "pr": {
                        "provider": "azure-devops",
                        "repository": f"CacheProj/watch-app-{i}",
                        "api_base": "https://dev.azure.com/contoso",
                        "reviewer": "rev-v1",
                    },
                }
                for i in range(4)
            },
        }),
        encoding="utf-8",
    )
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({"repos": {"cache-cp": {"remote": "https://github.com/org/cache-cp.git", "anchor": str(cache_cp)}}}),
        encoding="utf-8",
    )
    protocol_drivers.clear_binding_caches()
    scans = 0
    orig_loader = repo_config_related._load_one_control_plane_related_pr

    def _counting_loader(*args: Any, **kwargs: Any) -> dict[str, dict[str, Any]]:
        nonlocal scans
        scans += 1
        return orig_loader(*args, **kwargs)

    monkeypatch.setattr(repo_config_related, "_load_one_control_plane_related_pr", _counting_loader)
    for i in range(4):
        b = protocol_drivers._config_for_binding(
            f"CacheProj/watch-app-{i}", "azure-devops", "https://dev.azure.com/contoso",
            cwd=daemon_cwd, home=home, worktrees_home=wt_home,
        )
        assert b.source == "related" and b.reviewer == "rev-v1"
    assert scans == 1

    # Editing related.yaml invalidates the mtime/size fingerprint immediately without waiting for TTL.
    rel_file.write_text(
        yaml.safe_dump({
            "related": {
                "watch-app-0": {
                    "pr": {
                        "provider": "azure-devops",
                        "repository": "CacheProj/watch-app-0",
                        "api_base": "https://dev.azure.com/contoso",
                        "reviewer": "rev-v2-updated",
                    },
                },
            },
        }),
        encoding="utf-8",
    )
    refreshed = resolve_repo_config(
        "CacheProj/watch-app-0", protocol="azure-devops", api_base="https://dev.azure.com/contoso",
        cwd=daemon_cwd, home=home, worktrees_home=wt_home,
    )
    assert refreshed.reviewer == "rev-v2-updated"
    assert scans == 2


