"""Candidate-fenced Gitea REST PR comment & review submission with consumed ledger."""

from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import re
import subprocess
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import urlparse, urlunparse

from ..pr_ado_remediation import Ledger, RemediationError, digest
from ..pr_author_feedback import outcome
from .base import ProviderError

if TYPE_CHECKING:
    from .gitea import GiteaProvider

_GITEA_WRITE_EVENTS: dict[str, str] = {
    "APPROVED": "APPROVED",
    "CHANGES_REQUESTED": "REQUEST_CHANGES",
    "COMMENTED": "COMMENT",
}
_AUTHORITATIVE_HTTP_REJECTIONS = frozenset({403, 404, 422})
_FULL_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$|^[0-9a-fA-F]{64}$")

CurlRunner = Callable[..., tuple[int, str]]


class GiteaFeedbackRejected(ProviderError):
    """Authoritative 4xx HTTP rejection; write definitely did not apply."""


def _positive_int(value: object) -> int | None:
    return value if type(value) is int and 0 < value <= 2**63 - 1 else None


def _normalize_gitea_endpoint(api_base: str) -> str:
    """Lowercase only scheme and hostname; preserve case-sensitive deployment path."""
    parsed = urlparse(api_base.strip())
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if not scheme or not host:
        return api_base.rstrip("/")
    netloc = f"[{host}]" if ":" in host else host
    if parsed.port is not None:
        netloc = f"{netloc}:{parsed.port}"
    path = parsed.path.rstrip("/")
    return urlunparse((scheme, netloc, path, "", "", ""))


def _parse_json(body: str) -> Any:
    if not body.strip():
        return None
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        return None


def _extract_pull_info(
    repo: str, number: int, pull: Any,
) -> tuple[int, str, bool, str]:
    if not isinstance(pull, dict):
        raise RemediationError("Gitea pull request response is invalid")
    if _positive_int(pull.get("number")) != number:
        raise RemediationError("Native PR identity differs from the selected target")
    base = pull.get("base")
    base_repo = base.get("repo") if isinstance(base, dict) else None
    if not isinstance(base_repo, dict):
        raise RemediationError("Native repository identity is unavailable")
    repo_id = _positive_int(base_repo.get("id"))
    full_name = str(base_repo.get("full_name") or "").strip()
    if repo_id is None or full_name.casefold() != repo.strip().casefold():
        raise RemediationError("Native repository identity differs from the selected target")
    state = str(pull.get("state") or "").strip().lower()
    merged = pull.get("merged") is True or bool(pull.get("merged_at"))
    head = pull.get("head")
    head_sha = str(head.get("sha") or "").strip() if isinstance(head, dict) else ""
    if _FULL_SHA_RE.fullmatch(head_sha) is None:
        raise RemediationError("Native PR head commit SHA is unavailable")
    return repo_id, state, merged, head_sha.lower()


class _GiteaFeedbackExecutor:
    def __init__(
        self,
        provider: GiteaProvider,
        repo: str,
        number: int,
        *,
        kind: str,
        expected_head: str,
        operation_id: str,
        body: str,
        event: str = "",
        api_base: str = "",
        token: str | None = None,
        token_error: str = "",
        state_dir: Path | None = None,
        curl_runner: CurlRunner | None = None,
    ) -> None:
        self.provider = provider
        self.repo = repo.strip()
        self.number = number
        self.kind = kind
        self.expected_head = expected_head
        self.operation_id = operation_id
        self.body = body
        self.event = event
        self.api_base = provider.authority_endpoint(api_base)
        if not self.api_base:
            raise RemediationError("Gitea provider needs 'pr.api_base' for candidate-fenced feedback")
        self.token = token or ""
        self.token_error = token_error or (
            "" if self.token else "Gitea provider needs a token for candidate-fenced feedback"
        )
        self.state_dir = state_dir
        self.curl_runner = curl_runner
        self.actor: str | None = None
        self.observed_head: str | None = None
        self.consumed_write = False

    def result(self, **kwargs: Any) -> dict[str, Any]:
        return outcome(
            self.kind, self.repo, self.number, self.expected_head, self.operation_id,
            event=self.event, provider="gitea", actor=self.actor,
            observed_head=self.observed_head, **kwargs,
        )

    def _call(
        self, method: str, path: str, *, payload: dict[str, Any] | None = None,
    ) -> tuple[int, Any, str]:
        url = self.provider._api(self.api_base, path)
        if self.curl_runner is not None:
            status, text = self.curl_runner(method, url, self.token, payload=payload)
        else:
            status, text = self.provider._curl(
                method, url, self.token, payload=payload, payload_stdin=payload is not None,
            )
        parsed = _parse_json(text)
        detail = ""
        if isinstance(parsed, dict) and isinstance(parsed.get("message"), str):
            detail = parsed["message"].strip()
        elif text:
            detail = text.strip()[:300]
        return status, parsed, detail

    def _read_actor(self) -> str:
        status, parsed, detail = self._call("GET", "/user")
        if status != 200 or not isinstance(parsed, dict):
            raise RemediationError(f"Gitea authenticated principal read failed (HTTP {status}): {detail}")
        login = str(parsed.get("login") or parsed.get("username") or "").strip()
        if not login:
            raise RemediationError("Gitea authenticated principal login is unavailable")
        return login

    def _read_pull(self) -> tuple[int, str, bool, str]:
        status, parsed, detail = self._call("GET", f"/repos/{self.repo}/pulls/{self.number}")
        if status != 200:
            raise RemediationError(f"Gitea PR read failed (HTTP {status}): {detail}")
        return _extract_pull_info(self.repo, self.number, parsed)

    def _consumed(
        self, ledger_target: str, key: str, prior: dict[str, Any], request_hash: str,
    ) -> dict[str, Any]:
        if prior["request_hash"] != request_hash:
            res = self.result(
                reason="operation-conflict",
                error="Operation ID already binds another target, actor, action, head or payload",
            )
            res["original_operation"] = deepcopy(prior.get("result"))
            return res
        original = prior.get("result")
        post_receipt = prior.get("post_receipt")
        if (
            (not isinstance(original, dict) or not original.get("ok"))
            and isinstance(post_receipt, dict)
            and _positive_int(post_receipt.get("id")) is not None
        ):
            # Reconcile the previously returned native object read-only; never POST again.
            try:
                verified = (
                    self._verify_review(post_receipt)
                    if self.kind == "review"
                    else self._verify_comment(post_receipt)
                )
                confirmed = self.result(
                    status="confirmed",
                    reason="submitted" if self.kind == "review" else "posted",
                    receipt=verified,
                )
                with Ledger(ledger_target, state_dir=self.state_dir).locked() as ledger:
                    ledger.update(
                        key, state="verified", post_receipt=post_receipt, result=confirmed,
                    )
                res = deepcopy(confirmed)
                res["reconciled"] = True
                return res
            except (ValueError, OSError, RuntimeError, subprocess.SubprocessError):
                pass
        if not isinstance(original, dict):
            original = self.result(
                status="unknown",
                reason="operation-consumed",
                error="Operation was consumed before interruption; reconcile without automatic replay",
                receipt=deepcopy(post_receipt) if isinstance(post_receipt, dict) else None,
            )
        res = deepcopy(original)
        if res.get("receipt") is None and isinstance(post_receipt, dict):
            res["receipt"] = deepcopy(post_receipt)
        res["reconciled"] = True
        try:
            _, pr_state, merged, head_sha = self._read_pull()
            res["reconciliation_observation"] = {
                "head_sha": head_sha,
                "state": "merged" if merged else pr_state,
            }
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError):
            pass
        return res

    def _post_comment(self) -> dict[str, Any]:
        status, created, detail = self._call(
            "POST", f"/repos/{self.repo}/issues/{self.number}/comments",
            payload={"body": self.body},
        )
        if status in _AUTHORITATIVE_HTTP_REJECTIONS:
            raise GiteaFeedbackRejected(f"Gitea rejected comment (HTTP {status}): {detail}")
        if status not in (200, 201) or not isinstance(created, dict):
            raise RemediationError(f"Gitea comment write returned HTTP {status}: {detail}")
        comment_id = _positive_int(created.get("id"))
        if comment_id is None:
            raise RemediationError("Gitea comment response lacks a valid native comment ID")
        user = created.get("user")
        author = str(user.get("login") or user.get("username") or "") if isinstance(user, dict) else ""
        return {
            "id": comment_id,
            "url": str(created.get("html_url") or ""),
            "author": author,
            "created_at": str(created.get("created_at") or ""),
        }

    def _verify_comment(self, post_receipt: dict[str, Any]) -> dict[str, Any]:
        comment_id = _positive_int(post_receipt.get("id"))
        if comment_id is None:
            raise RemediationError("Stored Gitea comment receipt lacks a valid native ID")
        rb_status, readback, rb_detail = self._call(
            "GET", f"/repos/{self.repo}/issues/comments/{comment_id}",
        )
        if rb_status != 200 or not isinstance(readback, dict):
            raise RemediationError(f"Gitea comment readback failed (HTTP {rb_status}): {rb_detail}")
        issue_url = str(readback.get("issue_url") or "")
        expected_suffix = f"/{self.repo}/issues/{self.number}".casefold()
        rb_user = readback.get("user")
        author = (
            str(rb_user.get("login") or rb_user.get("username") or "").strip()
            if isinstance(rb_user, dict)
            else ""
        )
        if (
            _positive_int(readback.get("id")) != comment_id
            or readback.get("body") != self.body
            or (issue_url and not issue_url.casefold().endswith(expected_suffix))
            or not author
            or (self.actor and author.casefold() != self.actor.casefold())
        ):
            raise RemediationError("Gitea comment readback does not match the submitted comment or bound actor")
        return {
            "id": comment_id,
            "url": str(readback.get("html_url") or post_receipt.get("url") or ""),
            "author": author,
            "created_at": str(readback.get("created_at") or post_receipt.get("created_at") or ""),
        }

    def _post_review(self) -> dict[str, Any]:
        gitea_event = _GITEA_WRITE_EVENTS[self.event]
        payload: dict[str, Any] = {
            "commit_id": self.expected_head,
            "event": gitea_event,
            "body": self.body,
        }
        status, created, detail = self._call(
            "POST", f"/repos/{self.repo}/pulls/{self.number}/reviews",
            payload=payload,
        )
        if status in _AUTHORITATIVE_HTTP_REJECTIONS:
            raise GiteaFeedbackRejected(f"Gitea rejected review (HTTP {status}): {detail}")
        if status not in (200, 201) or not isinstance(created, dict):
            raise RemediationError(f"Gitea review write returned HTTP {status}: {detail}")
        review_id = _positive_int(created.get("id"))
        if review_id is None:
            raise RemediationError("Gitea review response lacks a valid native review ID")
        user = created.get("user")
        author = str(user.get("login") or user.get("username") or "") if isinstance(user, dict) else ""
        return {
            "id": review_id,
            "url": str(created.get("html_url") or ""),
            "author": author,
            "commit_id": str(created.get("commit_id") or "").strip().lower(),
            "state": str(created.get("state") or "").strip().upper(),
            "submitted_at": str(created.get("submitted_at") or ""),
        }

    def _verify_review(self, post_receipt: dict[str, Any]) -> dict[str, Any]:
        review_id = _positive_int(post_receipt.get("id"))
        if review_id is None:
            raise RemediationError("Stored Gitea review receipt lacks a valid native ID")
        gitea_event = _GITEA_WRITE_EVENTS[self.event]
        rb_status, readback, rb_detail = self._call(
            "GET", f"/repos/{self.repo}/pulls/{self.number}/reviews/{review_id}",
        )
        if rb_status != 200 or not isinstance(readback, dict):
            raise RemediationError(f"Gitea review readback failed (HTTP {rb_status}): {rb_detail}")
        rb_commit = str(readback.get("commit_id") or "").strip().lower()
        rb_state = str(readback.get("state") or "").strip().upper()
        rb_user = readback.get("user")
        author = (
            str(rb_user.get("login") or rb_user.get("username") or "").strip()
            if isinstance(rb_user, dict)
            else ""
        )
        if (
            _positive_int(readback.get("id")) != review_id
            or rb_commit != self.expected_head
            or rb_state != gitea_event
            or (self.body and readback.get("body") != self.body)
            or not author
            or (self.actor and author.casefold() != self.actor.casefold())
        ):
            raise RemediationError("Gitea review readback does not match the submitted review or bound actor")
        return {
            "id": review_id,
            "url": str(readback.get("html_url") or post_receipt.get("url") or ""),
            "author": author,
            "commit_id": rb_commit,
            "state": rb_state,
            "submitted_at": str(readback.get("submitted_at") or post_receipt.get("submitted_at") or ""),
        }

    def _consumed_outage(
        self, prior: dict[str, Any], caller_hash: str, exc: Exception,
    ) -> dict[str, Any]:
        """Preserve consumed uncertainty when preflight refresh fails during an outage."""
        if (
            prior.get("caller_hash") != caller_hash
            or (self.actor is not None and prior.get("actor") != self.actor)
        ):
            res = self.result(
                reason="operation-conflict",
                error="Operation ID already binds another target, actor, action, head or payload",
            )
            res["original_operation"] = deepcopy(prior.get("result"))
            return res
        original = prior.get("result")
        post_receipt = prior.get("post_receipt")
        if isinstance(original, dict):
            res = deepcopy(original)
            if res.get("receipt") is None and isinstance(post_receipt, dict):
                res["receipt"] = deepcopy(post_receipt)
            res["reconciled"] = True
            res["reconciliation_error"] = str(exc)
            return res
        res = self.result(
            status="unknown",
            reason="reconciliation-unavailable",
            error=f"Operation was already consumed and cannot be verified during outage: {exc}",
            receipt=deepcopy(post_receipt) if isinstance(post_receipt, dict) else None,
        )
        res["reconciled"] = True
        return res

    def run(self) -> dict[str, Any]:
        endpoint = _normalize_gitea_endpoint(self.api_base)
        op_digest = digest(self.operation_id)
        ledger_target = "feedback-op-" + op_digest
        key = "feedback:" + op_digest
        caller_hash = digest([
            "gitea", endpoint, self.repo.casefold(), self.number,
            self.kind, self.expected_head, self.event, self.body,
        ])
        with Ledger(ledger_target, state_dir=self.state_dir).locked() as ledger:
            prior = deepcopy(ledger.records.get(key))
        if prior is not None:
            if self.token_error:
                return self._consumed_outage(prior, caller_hash, RemediationError(self.token_error))
            try:
                actor = self._read_actor()
                self.actor = actor
                repo_id, _, _, head_sha = self._read_pull()
                self.observed_head = head_sha
            except (
                ValueError, TypeError, KeyError, AttributeError,
                OSError, RuntimeError, subprocess.SubprocessError,
            ) as exc:
                return self._consumed_outage(prior, caller_hash, exc)
            target = "gitea-" + digest([endpoint, repo_id, self.number])
            request_hash = digest([
                "gitea", target, actor, self.kind, self.expected_head, self.event, self.body,
            ])
            return self._consumed(ledger_target, key, prior, request_hash)

        if self.token_error:
            raise RemediationError(self.token_error)
        actor = self._read_actor()
        self.actor = actor
        repo_id, pr_state, merged, head_sha = self._read_pull()
        self.observed_head = head_sha
        target = "gitea-" + digest([endpoint, repo_id, self.number])
        request_hash = digest([
            "gitea", target, actor, self.kind, self.expected_head, self.event, self.body,
        ])

        if merged or pr_state != "open":
            return self.result(
                reason="terminal-pr",
                error=f"Selected Gitea PR #{self.number} is not open (state={'merged' if merged else pr_state})",
            )
        if head_sha != self.expected_head:
            return self.result(
                reason="candidate-changed",
                error=f"PR head moved before dispatch (expected {self.expected_head}, observed {head_sha})",
            )

        pending = self.result(
            status="unknown",
            reason="operation-consumed",
            error="Operation consumed; write completion is not yet confirmed",
        )
        with Ledger(ledger_target, state_dir=self.state_dir).locked() as ledger:
            raced = deepcopy(ledger.records.get(key))
            if raced is None:
                self.consumed_write = True
                ledger.consume(
                    key,
                    request_hash,
                    caller_hash=caller_hash,
                    target=target,
                    actor=actor,
                    expected_head=self.expected_head,
                    kind=self.kind,
                    result=pending,
                )
        if raced is not None:
            return self._consumed(ledger_target, key, raced, request_hash)

        post_receipt: dict[str, Any] | None = None
        try:
            post_receipt = (
                self._post_review() if self.kind == "review" else self._post_comment()
            )
            post_pending = self.result(
                status="unknown",
                reason="readback-pending",
                error="Write returned a native ID; readback verification is not yet confirmed",
                receipt=post_receipt,
            )
            with Ledger(ledger_target, state_dir=self.state_dir).locked() as ledger:
                existing = ledger.records.get(key)
                if not (isinstance(existing, dict) and existing.get("state") == "verified"):
                    ledger.update(
                        key, state="in_flight", post_receipt=post_receipt, result=post_pending,
                    )
            verified = (
                self._verify_review(post_receipt)
                if self.kind == "review"
                else self._verify_comment(post_receipt)
            )
            res = self.result(
                status="confirmed",
                reason="submitted" if self.kind == "review" else "posted",
                receipt=verified,
            )
        except GiteaFeedbackRejected as exc:
            res = self.result(status="failed", reason="native-rejected", error=str(exc))
        except (
            ValueError, TypeError, KeyError, AttributeError,
            OSError, RuntimeError, subprocess.SubprocessError,
        ) as exc:
            res = self.result(
                status="unknown", reason="write-unconfirmed",
                error=str(exc), receipt=post_receipt,
            )
        with Ledger(ledger_target, state_dir=self.state_dir).locked() as ledger:
            existing = ledger.records.get(key)
            if isinstance(existing, dict) and existing.get("state") == "verified":
                verified_result = existing.get("result")
                if isinstance(verified_result, dict) and verified_result.get("ok") is True:
                    return deepcopy(verified_result)
            update_fields: dict[str, Any] = {
                "state": "verified" if res["ok"] else "unknown",
                "result": res,
            }
            if post_receipt is not None:
                update_fields["post_receipt"] = post_receipt
            ledger.update(key, **update_fields)
        return res


def _execute(
    provider: GiteaProvider,
    repo: str,
    number: int,
    *,
    kind: str,
    expected_head: str,
    operation_id: str,
    body: str,
    event: str = "",
    api_base: str = "",
    token: str | None = None,
    token_error: str = "",
    state_dir: Path | None = None,
    curl_runner: CurlRunner | None = None,
) -> dict[str, Any]:
    executor: _GiteaFeedbackExecutor | None = None
    try:
        executor = _GiteaFeedbackExecutor(
            provider, repo, number,
            kind=kind, expected_head=expected_head, operation_id=operation_id,
            body=body, event=event, api_base=api_base, token=token,
            token_error=token_error, state_dir=state_dir, curl_runner=curl_runner,
        )
        return executor.run()
    except (
        ValueError, TypeError, KeyError, AttributeError,
        OSError, RuntimeError, subprocess.SubprocessError,
    ) as exc:
        if executor is not None:
            if executor.consumed_write:
                return executor.result(status="unknown", reason="write-unconfirmed", error=str(exc))
            return executor.result(reason="preflight-refused", error=str(exc))
        return outcome(
            kind, repo, number, expected_head, operation_id,
            event=event, provider="gitea", reason="invalid-input", error=str(exc),
        )


def post_comment(
    provider: GiteaProvider,
    repo: str,
    number: int,
    *,
    expected_head: str,
    operation_id: str,
    body: str,
    api_base: str = "",
    token: str | None = None,
    token_error: str = "",
    state_dir: Path | None = None,
    curl_runner: CurlRunner | None = None,
) -> dict[str, Any]:
    """Post one candidate-fenced Gitea PR comment with receipt readback."""
    return _execute(
        provider, repo, number, kind="comment",
        expected_head=expected_head, operation_id=operation_id, body=body,
        api_base=api_base, token=token, token_error=token_error,
        state_dir=state_dir, curl_runner=curl_runner,
    )


def submit_review(
    provider: GiteaProvider,
    repo: str,
    number: int,
    *,
    expected_head: str,
    operation_id: str,
    event: str,
    body: str = "",
    api_base: str = "",
    token: str | None = None,
    token_error: str = "",
    state_dir: Path | None = None,
    curl_runner: CurlRunner | None = None,
) -> dict[str, Any]:
    """Submit one candidate-fenced Gitea PR review with receipt readback."""
    return _execute(
        provider, repo, number, kind="review",
        expected_head=expected_head, operation_id=operation_id,
        event=event, body=body,
        api_base=api_base, token=token, token_error=token_error,
        state_dir=state_dir, curl_runner=curl_runner,
    )
