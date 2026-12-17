"""Unit tests for per-harness master/credential declarations (#16688) and CLI hints (#16690)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests import cli_hints, master_federation, standalone_cli
from agent_pull_requests.__main__ import build_parser
from agent_pull_requests.master_harness import (
    HARNESS_ENV,
    HarnessDeclaration,
    VaultBinding,
    format_credential_diagnostic,
    harness_subprocess_env,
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

    # 4. Out-of-repo cwd with no matching repo and no default_harness fails closed,
    # even if a legacy top-level credential_command is also present.
    monkeypatch.delenv(HARNESS_ENV, raising=False)
    with pytest.raises(master_federation.MasterUnavailableError) as exc_info:
        cfg.for_harness(repo="org/unknown", cwd=outside)
    assert exc_info.value.code == "master_harness_required"

    cfg_with_top = master_federation.MasterConfig(
        url="https://master.example",
        credential_command=(str(fake_bin), "--legacy"),
        harnesses=cfg.harnesses,
    )
    with pytest.raises(master_federation.MasterUnavailableError) as exc_info:
        cfg_with_top.for_harness(repo="org/unknown", cwd=outside)
    assert exc_info.value.code == "master_harness_required"

    # 5. Tied cwd matches raise master_harness_ambiguous even with default_harness.
    tied_cfg = master_federation.MasterConfig(
        url="https://master.example",
        default_harness="alpha",
        harnesses={
            "alpha": HarnessDeclaration(harness_id="alpha", vault=VaultBinding(cwd=repo_a)),
            "alpha2": HarnessDeclaration(harness_id="alpha2", vault=VaultBinding(cwd=repo_a)),
        },
    )
    with pytest.raises(master_federation.MasterUnavailableError) as exc_tied:
        tied_cfg.for_harness(cwd=repo_a)
    assert exc_tied.value.code == "master_harness_ambiguous"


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
        "assert os.environ['AGENT_VAULT'] == 'vault-alpha'\n"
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
    basic = "Bas" + "ic "
    tok = "Tok" + "en "
    redacted = redact_credential_stderr(
        f'failed with {scheme}gho_LeakedToken1234567890 {basic}YTpi {tok}\'opaqueQuoted789\' '
        '{"password":"opaqueValue123"} password=\'opaqueSingle456\' Cookie: a=c1; b=c2'
    )
    for leaked in (
        "gho_LeakedToken1234567890",
        "YTpi",
        "opaqueQuoted789",
        "opaqueValue123",
        "opaqueSingle456",
        "b=c2",
    ):
        assert leaked not in redacted
    multi_word = redact_credential_stderr("login failed: password=correct horse battery staple")
    for word in ("correct", "horse", "battery", "staple"):
        assert word not in multi_word
    for sample, leaked_tok in (
        ("password=one,two", "two"),
        ('{"token":["opaqueContainerVal"]}', "opaqueContainerVal"),
        ('{"token":[["secret-one"],["secret-two"]]}', "secret-two"),
        ("PAT=opaquePatSecret99", "opaquePatSecret99"),
        ("request to https://opaqueUrlCred@host.example/api failed", "opaqueUrlCred"),
        ("cmd failed: --password opaqueSpaceSecret", "opaqueSpaceSecret"),
        ("CalledProcessError(['helper', '--password', 'opaqueListSecret'])", "opaqueListSecret"),
    ):
        assert leaked_tok not in redact_credential_stderr(sample)
    partial_echo = redact_credential_stderr(
        "vault error near opaqueFirstLine999",
        known_secret="opaqueFirstLine999\nhelper warning",  # noqa: S106
    )
    assert "opaqueFirstLine999" not in partial_echo
    assert "[REDACTED_TOKEN]" in partial_echo
    bad_val = "bad value with space"
    msg = format_credential_diagnostic(
        returncode=0, stderr="", token=bad_val, harness_id="alpha",
    )
    assert "whitespace" in msg
    assert bad_val not in msg


def test_fetch_pr_routes_out_of_repo_call_through_repo_bound_harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from agent_pull_requests.repository_contract import PROTOCOL as REPO_PROTO

    seen_auth: list[str] = []
    now = 1_700_000_000

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def _send(self, code: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            seen_auth.append(self.headers.get("Authorization", ""))
            if self.path == "/v1/repositories/alpha-target/capabilities":
                self._send(200, {
                    "protocol": REPO_PROTO,
                    "namespace": "ns-a",
                    "repository_key": "a" * 64,
                    "target": "alpha-target",
                    "identity": {
                        "provider": "github",
                        "endpoint": "https://api.github.com",
                        "repo": "org/alpha",
                    },
                })
                return
            self._send(404, {"error": "not_found"})

        def do_POST(self) -> None:
            seen_auth.append(self.headers.get("Authorization", ""))
            self._send(200, {
                "protocol": REPO_PROTO,
                "namespace": "ns-a",
                "repository_key": "a" * 64,
                "target": "alpha-target",
                "result": {
                    "now": now,
                    "cursor": 1,
                    "identity": {
                        "provider": "github",
                        "endpoint": "https://api.github.com",
                        "repo": "org/alpha",
                    },
                    "inventory": {"outcome": "complete", "observed_at": now},
                    "pulls": [{
                        "number": 42,
                        "observed_at": now - 400,
                        "error": "",
                        "facts": {
                            "provider": "github",
                            "pr_state": "open",
                            "merged": False,
                            "head_sha": "c" * 40,
                            "base_ref": "dev",
                            "base_sha": "d" * 40,
                            "mergeable": True,
                            "checks_state": "success",
                            "title": "PR #42",
                            "draft": False,
                            "reviews": [],
                            "reviews_complete": True,
                            "updated_at": "2026-12-17T10:00:00Z",
                        },
                    }],
                },
            })

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        raw_host, raw_port = srv.server_address[:2]
        host = raw_host.decode("ascii") if isinstance(raw_host, bytes) else str(raw_host)
        port = int(raw_port)
        outside = tmp_path / "outside"
        outside.mkdir()
        helper = tmp_path / "alpha_cred.py"
        helper.write_text("import sys; sys.stdout.write('alpha_tok\\n')\n", encoding="utf-8")
        cfg_path = _write_config(tmp_path, {
            "schema": master_federation.SCHEMA,
            "version": 1,
            "url": f"http://{host}:{port}",
            "max_age_seconds": 1800,
            "harnesses": {
                "alpha": {
                    "identity": "bot-alpha",
                    "repos": ["org/alpha"],
                    "targets": {"org/alpha": "alpha-target"},
                    "max_age_seconds": 300,
                    "credential_command": [sys.executable, str(helper)],
                },
            },
        })
        monkeypatch.delenv(HARNESS_ENV, raising=False)
        client = master_federation.MasterClient(
            master_federation.load_master_config(cfg_path),
            clock=lambda: float(now),
            cwd=outside,
        )
        # Harness alpha sets max_age_seconds=300; PR observed 400s ago must fail closed as stale.
        with pytest.raises(master_federation.MasterUnavailableError) as exc_info:
            client.fetch_pr("org/alpha", 42)
        assert exc_info.value.code == "master_pr_stale"
        assert any(hdr.endswith("alpha_tok") for hdr in seen_auth)
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2.0)


@pytest.mark.parametrize(("argv", "expected_fragments", "forbidden_fragments"), [
    (["status", "owner/repo", "42"], ["--repo owner/repo", "--number 42"], []),
    (
        ["merge", "owner/repo", "42", "--dry-run"],
        ["agent-pull-requests merge --repo owner/repo --number 42 --dry-run"],
        [],
    ),
    (["wait", "owner/repo", "42"], ["agent-pull-requests wait --repo owner/repo --number 42"], []),
    (["checks", "42"], ["agent-pull-requests checks --number 42"], []),
    (["list", "owner/repo"], ["agent-pull-requests list --repo owner/repo"], []),
    (
        ["watch", "42", "--until", "approved"],
        ["use 'wait' instead", "agent-pull-requests wait --number 42 --until approved"],
        [],
    ),
    (
        ["watch", "owner/repo", "42"],
        ["use 'wait' instead", "agent-pull-requests wait --repo owner/repo --number 42"],
        [],
    ),
    (
        ["-p", "project-a", "merge", "42", "--now"],
        ["agent-pull-requests -p project-a merge --number 42 --now"],
        [],
    ),
    (
        ["--project", "project-a", "merge", "42", "--now"],
        ["agent-pull-requests --project project-a merge --number 42 --now"],
        [],
    ),
    (
        ["--project=project-a", "watch", "42", "--until", "approved"],
        ["agent-pull-requests --project=project-a wait --number 42 --until approved"],
        [],
    ),
    (
        ["watch", "--repo", "owner/repo", "42"],
        ["agent-pull-requests wait --number 42 --repo owner/repo"],
        ["--repo owner/repo --number 42 --repo"],
    ),
    (
        ["watch", "--timeout", "60", "42"],
        ["agent-pull-requests wait --number 42 --timeout 60"],
        ["--number 60"],
    ),
    (
        ["wait", "--timeout", "42", "42"],
        ["agent-pull-requests wait --number 42 --timeout 42"],
        [],
    ),
    (
        ["review", "--comment", "owner/repo", "42", "--body", "text"],
        ["agent-pull-requests review --repo owner/repo --number 42 --comment --body text"],
        [],
    ),
])
def test_cli_migration_hints_on_legacy_positional_and_watch_mistakes(
    argv: list[str],
    expected_fragments: list[str],
    forbidden_fragments: list[str],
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
    for forbidden in forbidden_fragments:
        assert forbidden not in stderr
    assert cli_hints.build_migration_hint("invalid choice: '42'", ["watch", "42"]) is not None


def test_harness_subprocess_env_clears_inherited_vault_and_harness_selectors(
    tmp_path: Path,
) -> None:
    repo_b = tmp_path / "repo-b"
    repo_b.mkdir()
    parent_env = {
        "PATH": "/usr/bin",
        HARNESS_ENV: "alpha",
        "AGENT_PULL_REQUESTS_HARNESS_IDENTITY": "bot-alpha",
        "AGENT_PULL_REQUESTS_HARNESS_ROLE": "author",
        "AGENT_PULL_REQUESTS_VAULT_ENTRY": "Alpha/Entry",
        "AGENT_VAULT": "vault-alpha",
        "AGENT_VAULT_CONFIG": str(tmp_path / "alpha-vault.json"),
        "AGENT_VAULT_PINNED_CONTEXT": "alpha-pinned",
        "AGENT_VAULT_PORT": "9999",
        "AGENT_VAULT_REPO_INDEPENDENT": "1",
        "KPDB": str(tmp_path / "alpha.kdbx"),
        "VAULT_GROUP": "AlphaGroup",
    }
    beta = HarnessDeclaration(
        harness_id="beta",
        vault=VaultBinding(cwd=repo_b),
    )
    scoped_env = harness_subprocess_env(beta, base_env=parent_env)
    assert scoped_env["PATH"] == "/usr/bin"
    assert scoped_env[HARNESS_ENV] == "beta"
    for cleared in (
        "AGENT_PULL_REQUESTS_HARNESS_IDENTITY",
        "AGENT_PULL_REQUESTS_HARNESS_ROLE",
        "AGENT_PULL_REQUESTS_VAULT_ENTRY",
        "AGENT_VAULT",
        "AGENT_VAULT_CONFIG",
        "AGENT_VAULT_PINNED_CONTEXT",
        "AGENT_VAULT_PORT",
        "AGENT_VAULT_REPO_INDEPENDENT",
        "KPDB",
        "VAULT_GROUP",
    ):
        assert cleared not in scoped_env
    # Name-only vault binding sets repo-independent mode so repo groups cannot override it.
    name_only = HarnessDeclaration(harness_id="gamma", vault=VaultBinding(name="vault-gamma"))
    gamma_env = harness_subprocess_env(name_only, base_env=parent_env)
    assert gamma_env["AGENT_VAULT"] == "vault-gamma"
    assert gamma_env["AGENT_VAULT_REPO_INDEPENDENT"] == "1"


def test_opaque_stdout_credential_echoed_in_stderr_is_stripped_on_nonzero_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    opaque = "z9kQ4mP7vR2xL8nB3cW6yT1jH5fD0sA"
    helper = tmp_path / "echo_opaque.py"
    helper.write_text(
        f"import sys\nsys.stdout.write({opaque!r} + '\\n')\n"
        f"sys.stderr.write('vault error near ' + {opaque!r} + ' after retry\\n')\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    cfg_path = _write_config(tmp_path, {
        "schema": master_federation.SCHEMA,
        "version": 1,
        "url": "https://master.example",
        "default_harness": "alpha",
        "harnesses": {
            "alpha": {"credential_command": [sys.executable, str(helper)]},
        },
    })
    monkeypatch.delenv(HARNESS_ENV, raising=False)
    client = master_federation.MasterClient(master_federation.load_master_config(cfg_path))
    with pytest.raises(master_federation.MasterUnavailableError) as exc_info:
        client._authorize()
    assert exc_info.value.code == "master_credential_unavailable"
    assert opaque not in exc_info.value.detail
    assert "[REDACTED_TOKEN]" in exc_info.value.detail


def test_cli_status_keeps_binding_and_subscriptions_on_repo_scoped_harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from agent_pull_requests.dynamic_subscriptions_federation import (
        DYNAMIC_SUBSCRIPTIONS_PROTOCOL as sub_proto,
    )
    from agent_pull_requests.dynamic_subscriptions_federation import capability_advertisement
    from agent_pull_requests.repository_contract import PROTOCOL as REPO_PROTO

    now = 1_700_000_000
    alpha_hits: list[tuple[str, str]] = []
    beta_hits: list[tuple[str, str]] = []

    def _make_handler(
        hits: list[tuple[str, str]], target: str, repo: str, ns: str,
    ) -> type[BaseHTTPRequestHandler]:
        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def _send(self, code: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                hits.append((self.path, self.headers.get("Authorization", "")))
                if self.path == "/v1/repositories":
                    self._send(200, {
                        "protocol": REPO_PROTO,
                        "namespace": ns,
                        "dynamic_subscriptions": capability_advertisement(),
                        "repositories": [{
                            "target": target,
                            "identity": {
                                "provider": "github",
                                "endpoint": "https://api.github.com",
                                "repo": repo,
                            },
                        }],
                    })
                    return
                if self.path == f"/v1/repositories/{target}/capabilities":
                    self._send(200, {
                        "protocol": REPO_PROTO,
                        "namespace": ns,
                        "repository_key": "a" * 64,
                        "target": target,
                        "identity": {
                            "provider": "github",
                            "endpoint": "https://api.github.com",
                            "repo": repo,
                        },
                    })
                    return
                self._send(404, {"error": "not_found"})

            def do_POST(self) -> None:
                hits.append((self.path, self.headers.get("Authorization", "")))
                length = int(self.headers.get("Content-Length", "0"))
                if length:
                    self.rfile.read(length)
                if self.path == "/v1/subscriptions/ensure":
                    self._send(200, {
                        "protocol": sub_proto,
                        "namespace": ns,
                        "result": {
                            "created": True,
                            "subscription": {"subscription_id": "sub-alpha-1"},
                        },
                    })
                    return
                if self.path == "/v1/subscriptions/observe":
                    self._send(200, {
                        "protocol": sub_proto,
                        "namespace": ns,
                        "result": {"retired": []},
                    })
                    return
                if self.path == f"/v1/repositories/{target}/query":
                    self._send(200, {
                        "protocol": REPO_PROTO,
                        "namespace": ns,
                        "repository_key": "a" * 64,
                        "target": target,
                        "result": {
                            "now": now,
                            "cursor": 1,
                            "identity": {
                                "provider": "github",
                                "endpoint": "https://api.github.com",
                                "repo": repo,
                            },
                            "inventory": {"outcome": "complete", "observed_at": now},
                            "pulls": [{
                                "number": 42,
                                "observed_at": now - 5,
                                "error": "",
                                "facts": {
                                    "provider": "github",
                                    "pr_state": "open",
                                    "merged": False,
                                    "head_sha": "c" * 40,
                                    "base_ref": "dev",
                                    "base_sha": "d" * 40,
                                    "mergeable": True,
                                    "checks_state": "success",
                                    "title": "PR #42",
                                    "draft": False,
                                    "reviews": [],
                                    "reviews_complete": True,
                                    "updated_at": "2026-12-17T10:00:00Z",
                                },
                            }],
                        },
                    })
                    return
                self._send(404, {"error": "not_found"})

        return _Handler

    srv_a = ThreadingHTTPServer(
        ("127.0.0.1", 0), _make_handler(alpha_hits, "alpha-target", "org/alpha", "ns-a"),
    )
    srv_b = ThreadingHTTPServer(
        ("127.0.0.1", 0), _make_handler(beta_hits, "beta-target", "org/beta", "ns-b"),
    )
    t_a = threading.Thread(target=srv_a.serve_forever, daemon=True)
    t_b = threading.Thread(target=srv_b.serve_forever, daemon=True)
    t_a.start()
    t_b.start()
    try:
        raw_host_a, port_a = srv_a.server_address[:2]
        raw_host_b, port_b = srv_b.server_address[:2]
        host_a = raw_host_a.decode("ascii") if isinstance(raw_host_a, bytes) else str(raw_host_a)
        host_b = raw_host_b.decode("ascii") if isinstance(raw_host_b, bytes) else str(raw_host_b)
        url_a = f"http://{host_a}:{int(port_a)}"
        url_b = f"http://{host_b}:{int(port_b)}"
        cred_a = tmp_path / "cred_a.py"
        cred_b = tmp_path / "cred_b.py"
        cred_a.write_text("import sys; sys.stdout.write('tok_alpha_only\\n')\n", encoding="utf-8")
        cred_b.write_text("import sys; sys.stdout.write('tok_beta_only\\n')\n", encoding="utf-8")
        outside = tmp_path / "outside"
        outside.mkdir()
        monkeypatch.chdir(outside)
        monkeypatch.delenv(HARNESS_ENV, raising=False)
        monkeypatch.setattr("time.time", lambda: float(now))

        # Test BOTH (a) no default_harness and (b) a different default_harness ("beta").
        for idx, default_h in enumerate((None, "beta")):
            alpha_hits.clear()
            beta_hits.clear()
            payload: dict[str, Any] = {
                "schema": master_federation.SCHEMA,
                "version": 1,
                "url": url_b,
                "harnesses": {
                    "alpha": {
                        "url": url_a,
                        "repos": ["org/alpha"],
                        "targets": {"org/alpha": "alpha-target"},
                        "credential_command": [sys.executable, str(cred_a)],
                    },
                    "beta": {
                        "url": url_b,
                        "repos": ["org/beta"],
                        "targets": {"org/beta": "beta-target"},
                        "credential_command": [sys.executable, str(cred_b)],
                    },
                },
            }
            if default_h is not None:
                payload["default_harness"] = default_h
            cfg_path = tmp_path / f"master_{idx}.json"
            cfg_path.write_text(json.dumps(payload), encoding="utf-8")
            state_dir = tmp_path / f"state_{idx}"
            state_dir.mkdir()
            parser = build_parser()
            args = parser.parse_args([
                "status", "--repo", "org/alpha", "--number", "42",
                "--master-config", str(cfg_path), "--json",
            ])
            rc = standalone_cli.run_status(args, state_root=state_dir)
            assert rc == 0, capsys.readouterr()
            out = json.loads(capsys.readouterr().out)
            assert out["number"] == 42
            assert beta_hits == []
            paths = {p for p, _ in alpha_hits}
            assert "/v1/repositories/alpha-target/capabilities" in paths
            assert "/v1/repositories/alpha-target/query" in paths
            assert "/v1/subscriptions/ensure" in paths
            assert "/v1/subscriptions/observe" in paths
            assert all(hdr.endswith("tok_alpha_only") for _, hdr in alpha_hits)
    finally:
        srv_a.shutdown()
        srv_a.server_close()
        srv_b.shutdown()
        srv_b.server_close()
        t_a.join(timeout=2.0)
        t_b.join(timeout=2.0)


def test_vault_name_without_cwd_runs_helper_outside_other_repo_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import tempfile

    state_home = tmp_path / "apr-state"
    beta_repo = tmp_path / "beta-repo"
    beta_repo.mkdir()
    monkeypatch.setenv("AGENT_PULL_REQUESTS_HOME", str(state_home))
    helper = tmp_path / "check_cwd.py"
    helper.write_text(
        "import os, pathlib, sys\n"
        "cwd = pathlib.Path(os.getcwd()).resolve()\n"
        "assert not os.path.samefile(cwd, os.environ['FORBIDDEN_CWD'])\n"
        "assert not os.path.samefile(cwd, os.environ['FORBIDDEN_TMP'])\n"
        "assert cwd.is_relative_to(pathlib.Path(os.environ['EXPECTED_STATE']).resolve())\n"
        "assert os.environ.get('PYTHONSAFEPATH') == '1'\n"
        "sys.stdout.write('alpha_isolated_tok\\n')\n",
        encoding="utf-8",
    )
    cfg_path = _write_config(tmp_path, {
        "schema": master_federation.SCHEMA,
        "version": 1,
        "url": "https://master.example",
        "default_harness": "alpha",
        "harnesses": {
            "alpha": {
                "vault": {"name": "vault-alpha"},
                "credential_command": [sys.executable, str(helper)],
                "credential_env": {
                    "FORBIDDEN_CWD": str(beta_repo),
                    "FORBIDDEN_TMP": tempfile.gettempdir(),
                    "EXPECTED_STATE": str(state_home),
                },
            },
        },
    })
    monkeypatch.chdir(beta_repo)
    monkeypatch.delenv(HARNESS_ENV, raising=False)
    client = master_federation.MasterClient(master_federation.load_master_config(cfg_path))
    hdr = client._authorize()
    assert hdr is not None and hdr.endswith("alpha_isolated_tok")


def test_explicit_harness_env_fails_closed_against_legacy_config_without_harnesses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    helper = tmp_path / "global_cred.py"
    helper.write_text("import sys; sys.stdout.write('global_tok\\n')\n", encoding="utf-8")
    cfg_path = _write_config(tmp_path, {
        "schema": master_federation.SCHEMA,
        "version": 1,
        "url": "https://master.example",
        "credential_command": [sys.executable, str(helper)],
    })
    monkeypatch.setenv(HARNESS_ENV, "alpha")
    client = master_federation.MasterClient(master_federation.load_master_config(cfg_path))
    with pytest.raises(master_federation.MasterUnavailableError) as exc_info:
        client._authorize()
    assert exc_info.value.code == "master_harness_unknown"
    with pytest.raises(master_federation.MasterUnavailableError) as exc_repo:
        client.for_repo("org/alpha")
    assert exc_repo.value.code == "master_harness_unknown"


def test_two_harness_subscribe_then_cancel_targets_owning_harness_not_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from agent_pull_requests.dynamic_subscriptions_cli import _cmd_cancel, _cmd_subscribe
    from agent_pull_requests.dynamic_subscriptions_federation import (
        DYNAMIC_SUBSCRIPTIONS_PROTOCOL as sub_proto,
    )
    from agent_pull_requests.dynamic_subscriptions_federation import capability_advertisement
    from agent_pull_requests.repository_contract import PROTOCOL as REPO_PROTO

    alpha_ops: list[str] = []
    beta_ops: list[str] = []

    def _make_handler(
        ops: list[str], ns: str, repo: str, target: str,
    ) -> type[BaseHTTPRequestHandler]:
        class _H(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def _send(self, code: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                ops.append(self.path)
                if self.path == "/v1/repositories":
                    self._send(200, {
                        "protocol": REPO_PROTO,
                        "namespace": ns,
                        "dynamic_subscriptions": capability_advertisement(),
                        "repositories": [{
                            "target": target,
                            "identity": {
                                "provider": "github",
                                "endpoint": "https://api.github.com",
                                "repo": repo,
                            },
                        }],
                    })
                    return
                if self.path == f"/v1/repositories/{target}/capabilities":
                    self._send(200, {
                        "protocol": REPO_PROTO,
                        "namespace": ns,
                        "repository_key": "a" * 64,
                        "target": target,
                        "identity": {
                            "provider": "github",
                            "endpoint": "https://api.github.com",
                            "repo": repo,
                        },
                    })
                    return
                self._send(404, {"error": "not_found"})

            def do_POST(self) -> None:
                ops.append(self.path)
                n = int(self.headers.get("Content-Length", "0"))
                if n:
                    self.rfile.read(n)
                if self.path == "/v1/subscriptions/ensure":
                    self._send(200, {
                        "protocol": sub_proto,
                        "namespace": ns,
                        "result": {
                            "created": True,
                            "subscription": {
                                "subscription_id": "sub-alpha-99",
                                "scope": "pr",
                                "repo": repo,
                                "number": 42,
                                "protocol": "github",
                                "perspective": "author",
                                "api_base": "",
                                "state": "active",
                            },
                        },
                    })
                    return
                if self.path == "/v1/subscriptions/retire":
                    self._send(200, {
                        "protocol": sub_proto,
                        "namespace": ns,
                        "result": {"retired": [{"subscription_id": "sub-alpha-99"}]},
                    })
                    return
                self._send(404, {"error": "not_found"})

        return _H

    srv_a = ThreadingHTTPServer(
        ("127.0.0.1", 0), _make_handler(alpha_ops, "ns-a", "org/alpha", "alpha-t"),
    )
    srv_b = ThreadingHTTPServer(
        ("127.0.0.1", 0), _make_handler(beta_ops, "ns-b", "org/beta", "beta-t"),
    )
    t_a = threading.Thread(target=srv_a.serve_forever, daemon=True)
    t_b = threading.Thread(target=srv_b.serve_forever, daemon=True)
    t_a.start()
    t_b.start()
    try:
        ha, pa = srv_a.server_address[:2]
        hb, pb = srv_b.server_address[:2]
        url_a = f"http://{ha.decode('ascii') if isinstance(ha, bytes) else ha}:{int(pa)}"
        url_b = f"http://{hb.decode('ascii') if isinstance(hb, bytes) else hb}:{int(pb)}"
        cfg_path = _write_config(tmp_path, {
            "schema": master_federation.SCHEMA,
            "version": 1,
            "url": url_b,
            "default_harness": "beta",
            "harnesses": {
                "alpha": {
                    "url": url_a, "repos": ["org/alpha"], "targets": {"org/alpha": "alpha-t"},
                },
                "beta": {
                    "url": url_b, "repos": ["org/beta"], "targets": {"org/beta": "beta-t"},
                },
            },
        })
        state_dir = tmp_path / "sub_state"
        state_dir.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        monkeypatch.chdir(outside)
        monkeypatch.delenv(HARNESS_ENV, raising=False)
        parser = build_parser()
        no_daemon = lambda *_a, **_kw: {"error": "no daemon"}  # noqa: E731

        sub_args = parser.parse_args([
            "subscribe", "--repo", "org/alpha", "--number", "42",
            "--master-config", str(cfg_path), "--json",
        ])
        assert _cmd_subscribe(sub_args, no_daemon, lambda: state_dir) == 0
        capsys.readouterr()

        cancel_args = parser.parse_args([
            "subscriptions", "cancel", "sub-alpha-99",
            "--master-config", str(cfg_path), "--json",
        ])
        assert _cmd_cancel(cancel_args, no_daemon, lambda: state_dir) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is True
        assert "/v1/subscriptions/retire" in alpha_ops
        assert beta_ops == []

        # Retrying cancel after local retirement/expiry still recovers org/alpha -> alpha harness!
        alpha_ops.clear()
        assert _cmd_cancel(cancel_args, no_daemon, lambda: state_dir) == 0
        capsys.readouterr()
        assert "/v1/subscriptions/retire" in alpha_ops
        assert beta_ops == []
    finally:
        srv_a.shutdown()
        srv_a.server_close()
        srv_b.shutdown()
        srv_b.server_close()
        t_a.join(timeout=2.0)
        t_b.join(timeout=2.0)


def test_space_api_key_redaction_cache_env_isolation_and_list_numeric_hints(
    tmp_path: Path,
) -> None:
    from agent_pull_requests import cli_hints, master_harness

    # 1. Space-separated "API key" spelling redacted from credential-helper stderr.
    sample_val = "opaqueSyntheticCredential927461"
    redacted = master_harness.redact_credential_stderr(f"invalid API key: {sample_val}")
    assert sample_val not in redacted
    assert "[REDACTED]" in redacted

    # 2. Switching harnesses clears inherited AGENT_VAULT_CACHE & AGENT_VAULT_CACHE_DIR.
    decl = master_harness.HarnessDeclaration(harness_id="beta")
    env = master_harness.harness_subprocess_env(
        decl,
        base_env={
            "AGENT_VAULT_CACHE": "1",
            "AGENT_VAULT_CACHE_DIR": str(tmp_path / "alpha-cache"),
            "PATH": "/usr/bin",
        },
    )
    assert "AGENT_VAULT_CACHE" not in env
    assert "AGENT_VAULT_CACHE_DIR" not in env

    # 3. `list` does not get invalid `--number` migration hints, while keeping `--repo`.
    parser = build_parser()
    assert cli_hints.build_migration_hint(
        "unrecognized arguments: 42", ["list", "42"], parser=parser,
    ) is None
    assert cli_hints.build_migration_hint(
        "unrecognized arguments: owner/repo 42", ["list", "owner/repo", "42"], parser=parser,
    ) is None
    repo_hint = cli_hints.build_migration_hint(
        "unrecognized arguments: owner/repo", ["list", "owner/repo"], parser=parser,
    )
    assert repo_hint is not None and "list --repo owner/repo" in repo_hint
