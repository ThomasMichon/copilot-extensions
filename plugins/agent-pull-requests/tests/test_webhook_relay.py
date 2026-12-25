"""Unit and loopback-HTTP integration tests for declarative webhook-to-action relays."""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests.webhook_relay import (
    MAX_CLIENT_PAYLOAD_KEYS,
    WEBHOOK_RELAY_SCHEMA,
    RelayDeliveryOutcome,
    WebhookEventFacts,
    WebhookRelayConfig,
    WebhookRelayDispatcher,
    WebhookRelayError,
    WebhookRelayMatch,
    build_dispatch_request,
    build_relay_auth_header,
    extract_webhook_facts,
    load_webhook_relay_config,
    resolve_relay_api_base,
    resolve_relay_token,
)

_SHA_A = "a" * 40
_SHA_B = "b" * 40


def _review_payload(
    *,
    action: str = "submitted",
    actor: str = "copilot-pull-request-reviewer[bot]",
    actor_type: str = "Bot",
    state: str = "commented",
    pr_number: int = 42,
    commit_id: str = _SHA_A,
    base_ref: str = "dev",
    repo: str = "octocat/example",
) -> bytes:
    return json.dumps(
        {
            "action": action,
            "review": {
                "id": 9001,
                "state": state,
                "commit_id": commit_id,
                "user": {"login": actor, "type": actor_type},
            },
            "pull_request": {
                "number": pr_number,
                "base": {"ref": base_ref},
                "head": {"sha": commit_id},
            },
            "repository": {"full_name": repo},
            "sender": {"login": actor, "type": actor_type},
        }
    ).encode("utf-8")


def _base_rule_dict(
    *,
    rule_id: str = "review-relay",
    target: str = "example",
    provider: str = "github",
    kind: str = "repository_dispatch",
    api_base: str = "https://api.github.com",
    repository: str = "octocat/example",
    credential_command: list[str] | None = None,
    extra_dispatch: dict[str, Any] | None = None,
    extra_match: dict[str, Any] | None = None,
) -> dict[str, Any]:
    dispatch: dict[str, Any] = {
        "provider": provider,
        "kind": kind,
        "repository": repository,
        "api_base": api_base,
    }
    if kind == "repository_dispatch":
        dispatch["event_type"] = "maintainer-approval-review-submitted"
    else:
        dispatch["workflow_id"] = "maintainer-approval.yml"
        dispatch["ref"] = "main"
    if credential_command is not None:
        dispatch["credential_command"] = credential_command
    if extra_dispatch:
        dispatch.update(extra_dispatch)
    match: dict[str, Any] = {
        "event": "pull_request_review",
        "actions": ["submitted"],
        "actors": ["copilot-pull-request-reviewer[bot]"],
        "review_states": ["approved", "commented"],
        "base_branches": ["dev"],
        "repository": repository,
    }
    if extra_match:
        match.update(extra_match)
    return {
        "id": rule_id,
        "target": target,
        "enabled": True,
        "match": match,
        "dispatch": dispatch,
    }


def _wrap_config(
    rules: list[dict[str, Any]],
    *,
    max_concurrent: int = 2,
    max_queue: int = 16,
) -> dict[str, Any]:
    return {
        "schema": WEBHOOK_RELAY_SCHEMA,
        "version": 1,
        "max_concurrent_dispatches": max_concurrent,
        "max_queue_size": max_queue,
        "rules": rules,
    }


class _MockForgeServer:
    def __init__(self, responses: list[int] | None = None) -> None:
        self.requests: list[dict[str, Any]] = []
        self._responses = list(responses or [])
        self._lock = threading.Lock()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: Any) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b""
                with owner._lock:
                    owner.requests.append(
                        {
                            "path": self.path,
                            "headers": {k.casefold(): v for k, v in self.headers.items()},
                            "body": json.loads(raw.decode("utf-8")) if raw else {},
                        }
                    )
                    code = owner._responses.pop(0) if owner._responses else 204
                if code in (301, 302, 307):
                    self.send_response(code)
                    self.send_header("Location", "https://evil.example/redirected")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(code)
                self.send_header("Content-Length", "0")
                self.end_headers()

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._httpd.server_port}"

    def __enter__(self) -> _MockForgeServer:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)


def test_build_relay_auth_header_regression_unmangled() -> None:
    fake_secret = "gho_fake_relay_token_987654321"  # noqa: S105
    expected_bearer = ("Bear" + "er ") + fake_secret
    expected_token = ("tok" + "en ") + fake_secret

    assert build_relay_auth_header("github", fake_secret) == expected_bearer
    assert build_relay_auth_header("gitea", fake_secret) == expected_token
    assert build_relay_auth_header("gitea", fake_secret, auth_scheme="bearer") == expected_bearer
    assert build_relay_auth_header("github", fake_secret, auth_scheme="token") == expected_token

    for bad_token in ("", "has space", "has\nnewline", "has\rreturn"):
        with pytest.raises(WebhookRelayError):
            build_relay_auth_header("github", bad_token)


def test_resolve_relay_api_base_and_validation() -> None:
    assert resolve_relay_api_base("github", "") == "https://api.github.com"
    assert resolve_relay_api_base("github", "https://github.com/") == "https://api.github.com"
    assert resolve_relay_api_base("github", "https://ghe.example") == "https://ghe.example/api/v3"
    assert (
        resolve_relay_api_base("github", "https://ghe.example/api/v3")
        == "https://ghe.example/api/v3"
    )
    assert (
        resolve_relay_api_base("gitea", "https://gitea.example")
        == "https://gitea.example/api/v1"
    )
    assert (
        resolve_relay_api_base("gitea", "https://gitea.example/api/v1/")
        == "https://gitea.example/api/v1"
    )
    assert (
        resolve_relay_api_base("github", "http://127.0.0.1:9999", allow_loopback_http=True)
        == "http://127.0.0.1:9999"
    )

    with pytest.raises(ValueError, match="https"):
        resolve_relay_api_base("github", "http://127.0.0.1:9999")
    with pytest.raises(ValueError, match="https"):
        resolve_relay_api_base("github", "http://evil.example", allow_loopback_http=True)
    with pytest.raises(ValueError):
        resolve_relay_api_base("github", "https://user:pass@api.github.com")
    with pytest.raises(ValueError):
        resolve_relay_api_base("gitea", "")


def test_config_validation_and_file_loading(tmp_path: Path) -> None:
    cred_cmd = [sys.executable, "-c", "print('tok_value')"]
    doc = _wrap_config([_base_rule_dict(credential_command=cred_cmd)])
    json_path = tmp_path / "relay.json"
    json_path.write_text(json.dumps(doc), encoding="utf-8")

    cfg = load_webhook_relay_config(json_path)
    assert len(cfg.rules) == 1
    assert cfg.rules[0].dispatch.api_base == "https://api.github.com"

    # Reject missing credential_command when required and not dry_run.
    with pytest.raises(ValueError, match="credential_command"):
        WebhookRelayConfig.parse(_wrap_config([_base_rule_dict(credential_command=None)]))

    # Allow missing credential_command when dry_run=True.
    dry_cfg = WebhookRelayConfig.parse(
        _wrap_config([_base_rule_dict(credential_command=None, extra_dispatch={"dry_run": True})])
    )
    assert dry_cfg.rules[0].dispatch.dry_run is True

    # Reject >10 top-level properties (GitHub repository_dispatch limit).
    too_many_static = {f"k{i}": f"v{i}" for i in range(MAX_CLIENT_PAYLOAD_KEYS)}
    with pytest.raises(ValueError, match="top-level"):
        WebhookRelayConfig.parse(
            _wrap_config(
                [
                    _base_rule_dict(
                        credential_command=cred_cmd,
                        extra_dispatch={
                            "payload_fields": ["pull_request_number"],
                            "static_payload": too_many_static,
                        },
                    )
                ]
            )
        )

    # Reject path traversal in workflow_id and mismatched dispatch fields.
    with pytest.raises(ValueError, match="workflow_id"):
        WebhookRelayConfig.parse(
            _wrap_config(
                [
                    _base_rule_dict(
                        kind="workflow_dispatch",
                        credential_command=cred_cmd,
                        extra_dispatch={"workflow_id": "../bad.yml"},
                    )
                ]
            )
        )

    # Reject duplicate rule IDs.
    with pytest.raises(ValueError, match="duplicate"):
        WebhookRelayConfig.parse(
            _wrap_config(
                [
                    _base_rule_dict(rule_id="dup", credential_command=cred_cmd),
                    _base_rule_dict(rule_id="dup", credential_command=cred_cmd),
                ]
            )
        )


def test_fact_extraction_and_matchers_github_and_gitea() -> None:
    review_id_64bit = 4_294_967_301
    diverged_payload = json.loads(_review_payload().decode("utf-8"))
    diverged_payload["review"]["id"] = review_id_64bit
    diverged_payload["review"]["commit_id"] = _SHA_B
    diverged_payload["pull_request"]["head"]["sha"] = _SHA_A

    gh_facts = extract_webhook_facts(
        "example",
        "pull_request_review",
        "gh-d-1",
        diverged_payload,
    )
    assert gh_facts == WebhookEventFacts(
        target="example",
        event="pull_request_review",
        delivery_id="gh-d-1",
        action="submitted",
        actor="copilot-pull-request-reviewer[bot]",
        actor_type="Bot",
        review_state="commented",
        review_id=review_id_64bit,
        pull_request_number=42,
        head_sha=_SHA_A,
        review_commit_id=_SHA_B,
        base_ref="dev",
        repository="octocat/example",
    )

    cfg_64 = WebhookRelayConfig.parse(
        _wrap_config(
            [
                _base_rule_dict(
                    extra_dispatch={
                        "dry_run": True,
                        "payload_fields": [
                            "pull_request_number",
                            "head_sha",
                            "review_commit_id",
                            "review_id",
                        ],
                    }
                )
            ]
        ),
        require_credential_command=False,
    )
    _, payload_body, _ = build_dispatch_request(cfg_64.rules[0], gh_facts)
    assert payload_body["client_payload"] == {
        "pull_request_number": 42,
        "head_sha": _SHA_A,
        "review_commit_id": _SHA_B,
        "review_id": review_id_64bit,
    }

    matcher = WebhookRelayMatch.parse(
        {
            "event": "pull_request_review",
            "actions": ["submitted"],
            "actors": ["copilot-pull-request-reviewer[bot]"],
            "actor_types": ["Bot"],
            "review_states": ["approved", "commented"],
            "base_branches": ["dev"],
            "repository": "octocat/example",
        }
    )
    assert matcher.matches(gh_facts)
    assert not matcher.matches(
        extract_webhook_facts(
            "example",
            "pull_request_review",
            "gh-d-2",
            json.loads(_review_payload(actor="other-user").decode("utf-8")),
        )
    )
    assert not matcher.matches(
        extract_webhook_facts(
            "example",
            "pull_request_review",
            "gh-d-3",
            json.loads(_review_payload(base_ref="main").decode("utf-8")),
        )
    )
    assert not matcher.matches(
        extract_webhook_facts(
            "example",
            "pull_request_review",
            "gh-d-4",
            json.loads(_review_payload(state="dismissed").decode("utf-8")),
        )
    )

    # Gitea pull_request_approved maps review_state from event name when review.state is absent.
    gitea_facts = extract_webhook_facts(
        "private-repo",
        "pull_request_approved",
        "gt-d-1",
        {
            "action": "reviewed",
            "number": 19,
            "pull_request": {
                "number": 19,
                "base": {"ref": "master"},
                "head": {"sha": _SHA_B},
            },
            "repository": {"full_name": "org/private"},
            "sender": {"login": "reviewer-bot", "type": "User"},
        },
    )
    assert gitea_facts.review_state == "approved"
    assert gitea_facts.pull_request_number == 19
    assert gitea_facts.head_sha == _SHA_B
    gitea_matcher = WebhookRelayMatch.parse(
        {
            "event": "pull_request_approved",
            "repository": "org/private",
            "actors": ["reviewer-bot"],
            "review_states": ["approved"],
        }
    )
    assert gitea_matcher.matches(gitea_facts)
    with pytest.raises(ValueError, match="repository"):
        WebhookRelayMatch.parse({"event": "pull_request_approved"})


def test_resolve_relay_token_raw_and_json_envelope() -> None:
    raw_cfg = WebhookRelayConfig.parse(
        _wrap_config(
            [
                _base_rule_dict(
                    credential_command=[sys.executable, "-c", "print('plain_secret_123')"]
                )
            ]
        )
    )
    assert resolve_relay_token(raw_cfg.rules[0], 5.0) == "plain_secret_123"

    json_cfg = WebhookRelayConfig.parse(
        _wrap_config(
            [
                _base_rule_dict(
                    credential_command=[
                        sys.executable,
                        "-c",
                        "import json; print(json.dumps({'token': 'env_secret_456'}))",
                    ]
                )
            ]
        )
    )
    assert resolve_relay_token(json_cfg.rules[0], 5.0) == "env_secret_456"

    fail_cfg = WebhookRelayConfig.parse(
        _wrap_config(
            [_base_rule_dict(credential_command=[sys.executable, "-c", "import sys; sys.exit(1)"])]
        )
    )
    with pytest.raises(WebhookRelayError):
        resolve_relay_token(fail_cfg.rules[0], 5.0)


def test_dispatcher_github_repository_dispatch_and_safeguards() -> None:
    now = [1000.0]
    outcomes: list[RelayDeliveryOutcome] = []
    fake_token = "gho_dispatch_secret_abc"  # noqa: S105

    with _MockForgeServer(responses=[204, 204]) as forge:
        cfg = WebhookRelayConfig.parse(
            _wrap_config(
                [
                    _base_rule_dict(
                        api_base=forge.url,
                        extra_dispatch={
                            "cooldown_seconds": 30.0,
                            "max_dispatches_per_minute": 2,
                        },
                    )
                ]
            ),
            require_credential_command=False,
            allow_loopback_http=True,
        )
        dispatcher = WebhookRelayDispatcher(
            cfg,
            token_provider=lambda _rule, _timeout: fake_token,
            clock=lambda: now[0],
            on_outcome=outcomes.append,
        )
        try:
            # 1. First matching webhook queues and dispatches repository_dispatch.
            adm1 = dispatcher.submit("example", "pull_request_review", "d-1", _review_payload())
            assert [a.status for a in adm1] == ["queued"]

            # 2. Exact duplicate delivery_id is deduplicated.
            adm2 = dispatcher.submit("example", "pull_request_review", "d-1", _review_payload())
            assert [a.status for a in adm2] == ["duplicate_delivery"]

            # 3. Distinct delivery_id for same PR+head within cooldown is coalesced.
            now[0] += 5.0
            adm3 = dispatcher.submit("example", "pull_request_review", "d-2", _review_payload())
            assert [a.status for a in adm3] == ["coalesced"]

            # 4. New head SHA on same PR bypasses cooldown and dispatches.
            adm4 = dispatcher.submit(
                "example", "pull_request_review", "d-3", _review_payload(commit_id=_SHA_B)
            )
            assert [a.status for a in adm4] == ["queued"]

            # 5. Third dispatch within 60s trips max_dispatches_per_minute=2.
            adm5 = dispatcher.submit(
                "example", "pull_request_review", "d-4", _review_payload(pr_number=43)
            )
            assert [a.status for a in adm5] == ["rate_limited"]

            assert dispatcher.drain(timeout=5.0)
        finally:
            dispatcher.close()

    assert len(forge.requests) == 2
    assert all(req["path"] == "/repos/octocat/example/dispatches" for req in forge.requests)
    assert all(
        req["headers"]["authorization"] == ("Bear" + "er ") + fake_token
        for req in forge.requests
    )
    assert {req["body"]["event_type"] for req in forge.requests} == {
        "maintainer-approval-review-submitted"
    }
    assert {req["body"]["client_payload"]["head_sha"] for req in forge.requests} == {
        _SHA_A,
        _SHA_B,
    }
    assert all(
        req["body"]["client_payload"]["pull_request_number"] == 42 for req in forge.requests
    )
    assert len(outcomes) == 2 and all(o.ok and o.http_status == 204 for o in outcomes)


def test_dispatcher_gitea_workflow_dispatch_no_blind_retry_and_redirects() -> None:
    outcomes: list[RelayDeliveryOutcome] = []
    fake_token = "gitea_tok_xyz"  # noqa: S105

    # First delivery gets 502 (single attempt; never blindly reposted), second gets 204, third 302.
    with _MockForgeServer(responses=[502, 204, 302]) as forge:
        cfg = WebhookRelayConfig.parse(
            _wrap_config(
                [
                    _base_rule_dict(
                        rule_id="gitea-wf",
                        target="internal",
                        provider="gitea",
                        kind="workflow_dispatch",
                        api_base=forge.url,
                        repository="org/private",
                        extra_match={
                            "event": "pull_request_approved",
                            "actions": [],
                            "actors": ["reviewer-bot"],
                            "review_states": ["approved"],
                            "base_branches": ["master"],
                            "repository": "org/private",
                        },
                        extra_dispatch={
                            "cooldown_seconds": 0.0,
                            "timeout_seconds": 1.0,
                        },
                    )
                ]
            ),
            require_credential_command=False,
            allow_loopback_http=True,
        )
        dispatcher = WebhookRelayDispatcher(
            cfg,
            token_provider=lambda _rule, _timeout: fake_token,
            on_outcome=outcomes.append,
        )
        try:
            body = json.dumps(
                {
                    "action": "reviewed",
                    "number": 77,
                    "pull_request": {
                        "number": 77,
                        "base": {"ref": "master"},
                        "head": {"sha": _SHA_A},
                    },
                    "repository": {"full_name": "org/private"},
                    "sender": {"login": "reviewer-bot"},
                }
            ).encode("utf-8")
            for did in ("gt-1", "gt-2", "gt-3"):
                assert [
                    a.status
                    for a in dispatcher.submit("internal", "pull_request_approved", did, body)
                ] == ["queued"]
                assert dispatcher.drain(timeout=5.0)
        finally:
            dispatcher.close()

    assert len(forge.requests) == 3
    assert (
        forge.requests[1]["path"]
        == "/repos/org/private/actions/workflows/maintainer-approval.yml/dispatches"
    )
    assert forge.requests[1]["headers"]["authorization"] == ("tok" + "en ") + fake_token
    assert forge.requests[1]["body"] == {
        "ref": "main",
        "inputs": {"pull_request_number": "77", "head_sha": _SHA_A},
    }
    assert outcomes[0].ok is False and outcomes[0].attempts == 1 and outcomes[0].http_status == 502
    assert outcomes[1].ok is True and outcomes[1].attempts == 1 and outcomes[1].http_status == 204
    assert (
        outcomes[2].ok is False
        and outcomes[2].attempts == 1
        and outcomes[2].error == "WebhookRelayError"
    )


def test_credential_failure_releases_reservation_and_graceful_shutdown_drains() -> None:
    outcomes: list[RelayDeliveryOutcome] = []
    should_fail = [True]

    def flaky_cred(_rule: Any, _timeout: float) -> str:
        if should_fail[0]:
            raise WebhookRelayError("vault_temporarily_unavailable")
        return "gho_recovered_token"

    with _MockForgeServer(responses=[204, 204]) as forge:
        cfg = WebhookRelayConfig.parse(
            _wrap_config([_base_rule_dict(api_base=forge.url)]),
            require_credential_command=False,
            allow_loopback_http=True,
        )
        dispatcher = WebhookRelayDispatcher(
            cfg,
            token_provider=flaky_cred,
            on_outcome=outcomes.append,
        )
        try:
            # Pre-send credential failure releases delivery + cooldown reservation.
            a1 = dispatcher.submit("example", "pull_request_review", "cred-1", _review_payload())
            assert a1[0].status == "queued"
            assert dispatcher.drain(timeout=5.0)
            assert outcomes[-1].ok is False and outcomes[-1].attempts == 0

            # Once credentials recover, redelivering the SAME delivery_id succeeds.
            should_fail[0] = False
            a2 = dispatcher.submit("example", "pull_request_review", "cred-1", _review_payload())
            assert a2[0].status == "queued"
            # Graceful close() drains accepted work without silently discarding it.
            dispatcher.close(timeout=5.0)
        finally:
            dispatcher.close()

    assert len(forge.requests) == 1
    assert outcomes[-1].ok is True and outcomes[-1].http_status == 204


def test_egress_rate_limit_enforced_across_backlog_window_boundary() -> None:
    now = [1000.0]
    gate = threading.Event()
    entered = threading.Event()
    outcomes: list[RelayDeliveryOutcome] = []

    def gated_token(_rule: Any, _timeout: float) -> str:
        entered.set()
        gate.wait(timeout=5.0)
        return "gho_window_tok"

    with _MockForgeServer(responses=[204, 204, 204]) as forge:
        cfg = WebhookRelayConfig.parse(
            _wrap_config(
                [
                    _base_rule_dict(
                        api_base=forge.url,
                        extra_dispatch={
                            "cooldown_seconds": 0.0,
                            "max_dispatches_per_minute": 2,
                        },
                    )
                ],
                max_concurrent=1,
                max_queue=8,
            ),
            require_credential_command=False,
            allow_loopback_http=True,
        )
        dispatcher = WebhookRelayDispatcher(
            cfg,
            token_provider=gated_token,
            clock=lambda: now[0],
            on_outcome=outcomes.append,
        )
        try:
            assert (
                dispatcher.submit(
                    "example", "pull_request_review", "b-1", _review_payload(pr_number=1)
                )[0].status
                == "queued"
            )
            assert entered.wait(timeout=5.0)
            assert (
                dispatcher.submit(
                    "example", "pull_request_review", "b-2", _review_payload(pr_number=2)
                )[0].status
                == "queued"
            )
            # Advance clock > 60s while b-1 and b-2 are still pending in-flight/queued:
            # pending items STILL count toward the rule's 2/min ceiling, blocking b-3!
            now[0] += 65.0
            assert (
                dispatcher.submit(
                    "example", "pull_request_review", "b-3", _review_payload(pr_number=3)
                )[0].status
                == "rate_limited"
            )
            gate.set()
            assert dispatcher.drain(timeout=5.0)
        finally:
            gate.set()
            dispatcher.close()

    assert len(forge.requests) == 2
    assert all(o.ok for o in outcomes)


def test_concurrent_close_waits_for_drain_and_non_pr_events_do_not_coalesce() -> None:
    gate = threading.Event()
    entered = threading.Event()
    second_close_done = threading.Event()
    outcomes: list[RelayDeliveryOutcome] = []

    def gated_token(_rule: Any, _timeout: float) -> str:
        entered.set()
        gate.wait(timeout=5.0)
        return "gho_close_tok"

    with _MockForgeServer(responses=[204, 204]) as forge:
        cfg = WebhookRelayConfig.parse(
            _wrap_config(
                [
                    _base_rule_dict(
                        rule_id="deploy-relay",
                        api_base=forge.url,
                        extra_match={
                            "event": "deployment_status",
                            "actions": ["created"],
                            "actors": [],
                            "review_states": [],
                            "base_branches": [],
                            "repository": "octocat/example",
                        },
                        extra_dispatch={
                            "cooldown_seconds": 60.0,
                            "payload_fields": ["event", "action"],
                        },
                    )
                ],
                max_concurrent=1,
            ),
            require_credential_command=False,
            allow_loopback_http=True,
        )
        dispatcher = WebhookRelayDispatcher(
            cfg,
            token_provider=gated_token,
            on_outcome=outcomes.append,
        )
        body = json.dumps(
            {"action": "created", "repository": {"full_name": "octocat/example"}}
        ).encode("utf-8")
        # Two distinct non-PR deliveries within 60s cooldown must BOTH queue (never coalesce).
        assert (
            dispatcher.submit("example", "deployment_status", "dep-1", body)[0].status == "queued"
        )
        assert entered.wait(timeout=5.0)
        assert (
            dispatcher.submit("example", "deployment_status", "dep-2", body)[0].status == "queued"
        )

        def _second_close() -> None:
            dispatcher.close(timeout=5.0)
            second_close_done.set()

        # Simulate SIGTERM daemon thread + main-thread finally calling close() concurrently.
        t1 = threading.Thread(target=dispatcher.close, kwargs={"timeout": 5.0})
        t2 = threading.Thread(target=_second_close)
        t1.start()
        t2.start()
        # Neither close() caller may return while the in-flight dispatch is still blocked.
        assert not second_close_done.wait(timeout=0.15)
        gate.set()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
        assert second_close_done.is_set()

    assert len(forge.requests) == 2
    assert len(outcomes) == 2 and all(o.ok for o in outcomes)


def test_shutdown_timeout_blocks_post_and_allows_retry_close() -> None:
    gate = threading.Event()
    entered = threading.Event()
    outcomes: list[RelayDeliveryOutcome] = []

    def stalled_cred(_rule: Any, _timeout: float) -> str:
        entered.set()
        gate.wait(timeout=5.0)
        return "gho_late_token"

    with _MockForgeServer(responses=[204]) as forge:
        cfg = WebhookRelayConfig.parse(
            _wrap_config([_base_rule_dict(api_base=forge.url)], max_concurrent=1),
            require_credential_command=False,
            allow_loopback_http=True,
        )
        dispatcher = WebhookRelayDispatcher(
            cfg,
            token_provider=stalled_cred,
            on_outcome=outcomes.append,
        )
        try:
            assert (
                dispatcher.submit("example", "pull_request_review", "t-1", _review_payload())[
                    0
                ].status
                == "queued"
            )
            assert entered.wait(timeout=5.0)
            # Timeout expires while credential lookup is still blocked -> returns False.
            assert dispatcher.close(timeout=0.15) is False
            gate.set()
            # Subsequent close() retries settlement and completes cleanly without any POST.
            assert dispatcher.close(timeout=5.0) is True
        finally:
            gate.set()
            dispatcher.close(timeout=5.0)

    assert forge.requests == []
    assert len(outcomes) == 1
    assert outcomes[0].ok is False and outcomes[0].error == "shutdown_unsettled"
    assert outcomes[0].attempts == 0


def test_dispatcher_queue_full_and_dry_run_and_build_request() -> None:
    gate = threading.Event()
    entered = threading.Event()

    def slow_token(_rule: Any, _timeout: float) -> str:
        entered.set()
        gate.wait(timeout=5.0)
        return "tok_slow"

    with _MockForgeServer() as forge:
        cfg = WebhookRelayConfig.parse(
            _wrap_config(
                [
                    _base_rule_dict(
                        api_base=forge.url,
                        extra_dispatch={"cooldown_seconds": 0.0, "max_dispatches_per_minute": 50},
                    )
                ],
                max_concurrent=1,
                max_queue=1,
            ),
            require_credential_command=False,
            allow_loopback_http=True,
        )
        dispatcher = WebhookRelayDispatcher(cfg, token_provider=slow_token)
        try:
            a1 = dispatcher.submit(
                "example", "pull_request_review", "q-1", _review_payload(pr_number=1)
            )
            assert a1[0].status == "queued"
            assert entered.wait(timeout=5.0)
            a2 = dispatcher.submit(
                "example", "pull_request_review", "q-2", _review_payload(pr_number=2)
            )
            assert a2[0].status == "queued"
            a3 = dispatcher.submit(
                "example", "pull_request_review", "q-3", _review_payload(pr_number=3)
            )
            assert a3[0].status == "queue_full"
            gate.set()
            assert dispatcher.drain(timeout=5.0)
            # q-3 rollback allows retry once queue clears.
            a3_retry = dispatcher.submit(
                "example", "pull_request_review", "q-3", _review_payload(pr_number=3)
            )
            assert a3_retry[0].status == "queued"
            assert dispatcher.drain(timeout=5.0)
        finally:
            gate.set()
            dispatcher.close()

    # Dry-run never performs network calls and never requires a credential_command.
    dry_cfg = WebhookRelayConfig.parse(
        _wrap_config([_base_rule_dict(extra_dispatch={"dry_run": True})]),
        require_credential_command=True,
    )
    dry_disp = WebhookRelayDispatcher(dry_cfg)
    try:
        res = dry_disp.submit("example", "pull_request_review", "dry-1", _review_payload())
        assert [r.status for r in res] == ["dry_run"]
        dry_facts = extract_webhook_facts(
            "example", "pull_request_review", "dry-1", json.loads(_review_payload())
        )
        url, body_dict, headers = build_dispatch_request(dry_cfg.rules[0], dry_facts)
        assert url == "https://api.github.com/repos/octocat/example/dispatches"
        assert body_dict["event_type"] == "maintainer-approval-review-submitted"
        assert headers["Accept"] == "application/vnd.github+json"
    finally:
        dry_disp.close()
