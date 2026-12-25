"""Candidate-fenced remote PR close executor for GitHub, Gitea, and Azure DevOps."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import json
from pathlib import Path
import re
import subprocess
from typing import TYPE_CHECKING, Any, Callable, Protocol
from urllib.parse import quote, urlparse, urlunparse

from ..pr_ado_remediation import Ledger, RemediationError, digest
from ..pr_author_close import outcome
from .base import ProviderError, reject_copilot_mention
from .github_feedback import _rest_json as _github_rest_json
from .github_thread_resolution import _graphql_request, normalize_github_host
from .gitea_feedback import _normalize_gitea_endpoint, _parse_json

if TYPE_CHECKING:
    from .azure_devops import AzureDevOpsProvider
    from .gitea import GiteaProvider
    from .github import GitHubProvider

_FULL_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$|^[0-9a-fA-F]{64}$")
_GITHUB_GITEA_REJECTIONS = frozenset({403, 404, 422})
_ADO_REJECTIONS = frozenset({400, 401, 403, 404, 405, 409, 412, 422})


class CloseWriteRejected(ProviderError):
    """Authoritative 4xx rejection proving the mutation did not apply."""


@dataclass(frozen=True)
class _PullSnapshot:
    repo_id: str
    state: str  # "open", "closed", or raw provider state
    merged: bool
    head_sha: str
    url: str
    head_repo: str = ""
    head_ref: str = ""


class _CloseAdapter(Protocol):
    provider_name: str
    endpoint: str
    token_error: str

    def read_actor(self) -> str | None: ...
    def read_pull(self) -> _PullSnapshot: ...
    def verify_source_ref(self, pull: _PullSnapshot) -> str | None: ...
    def post_comment(self, comment: str) -> dict[str, Any]: ...
    def close_pr(self) -> dict[str, Any]: ...


def _positive_int(value: object) -> int | None:
    return value if type(value) is int and 0 < value <= 2**63 - 1 else None


def _normalize_ado_endpoint(api_base: str) -> str:
    parsed = urlparse(api_base.strip())
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if not scheme or not host:
        return api_base.strip().rstrip("/")
    netloc = f"[{host}]" if ":" in host else host
    if parsed.port is not None:
        netloc = f"{netloc}:{parsed.port}"
    return urlunparse((scheme, netloc, parsed.path.rstrip("/"), "", "", ""))


class _GitHubCloseAdapter:
    provider_name = "github"

    def __init__(
        self,
        provider: GitHubProvider,
        repo: str,
        number: int,
        *,
        api_base: str = "",
        token: str | None = None,
        token_error: str = "",
        runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    ) -> None:
        self.provider = provider
        self.repo = repo.strip()
        self.number = number
        self.api_base = api_base
        self.endpoint = normalize_github_host(provider, api_base)
        self.token = token
        self.token_error = token_error
        self.runner = runner

    def read_actor(self) -> str | None:
        payload = _graphql_request(
            self.provider, host=self.endpoint, token=self.token,
            query="query{viewer{login}}", string_fields={}, runner=self.runner,
        )
        data = payload.get("data")
        viewer = data.get("viewer") if isinstance(data, dict) else None
        login = str(viewer.get("login") or "").strip() if isinstance(viewer, dict) else ""
        if not login:
            raise RemediationError("GitHub authenticated principal login is unavailable")
        return login

    def read_pull(self) -> _PullSnapshot:
        status, parsed, detail = _github_rest_json(
            self.provider, host=self.endpoint, token=self.token,
            method="GET", path=f"repos/{self.repo}/pulls/{self.number}", runner=self.runner,
        )
        if status != 200 or not isinstance(parsed, dict):
            raise RemediationError(f"GitHub PR read failed (HTTP {status}): {detail}")
        if _positive_int(parsed.get("number")) != self.number:
            raise RemediationError("Native PR identity differs from the selected target")
        base = parsed.get("base")
        base_repo = base.get("repo") if isinstance(base, dict) else None
        if not isinstance(base_repo, dict):
            raise RemediationError("Native repository identity is unavailable")
        repo_id = _positive_int(base_repo.get("id"))
        full_name = str(base_repo.get("full_name") or "").strip()
        if repo_id is None or full_name.casefold() != self.repo.casefold():
            raise RemediationError("Native repository identity differs from the selected target")
        state = str(parsed.get("state") or "").strip().lower()
        merged = parsed.get("merged") is True or bool(parsed.get("merged_at"))
        head = parsed.get("head")
        head_sha = str(head.get("sha") or "").strip() if isinstance(head, dict) else ""
        if _FULL_SHA_RE.fullmatch(head_sha) is None:
            raise RemediationError("Native PR head commit SHA is unavailable")
        head_repo_obj = head.get("repo") if isinstance(head, dict) else None
        head_repo = str(head_repo_obj.get("full_name") or "").strip() if isinstance(head_repo_obj, dict) else ""
        head_ref = str(head.get("ref") or "").strip() if isinstance(head, dict) else ""
        return _PullSnapshot(
            repo_id=str(repo_id), state=state, merged=merged,
            head_sha=head_sha.lower(), url=str(parsed.get("html_url") or ""),
            head_repo=head_repo, head_ref=head_ref,
        )

    def verify_source_ref(self, pull: _PullSnapshot) -> str | None:
        if not pull.head_repo or not pull.head_ref:
            raise RemediationError("GitHub PR source ref identity is unavailable")
        from . import github_observation

        if self.runner is None:
            obs = self.provider.observe_branch(
                pull.head_repo, pull.head_ref, api_base=self.api_base, token=self.token,
            )
        else:
            obs = github_observation.observe_branch(
                self.provider, pull.head_repo, pull.head_ref,
                api_base=self.api_base, token=self.token, run=self.runner,
            )
        live_sha = str(obs.get("head_sha") or "").strip().lower()
        if _FULL_SHA_RE.fullmatch(live_sha) is None:
            raise RemediationError("GitHub source ref observation lacked a valid commit SHA")
        return live_sha

    def post_comment(self, comment: str) -> dict[str, Any]:
        reject_copilot_mention(comment, what="pr-author-close")
        status, created, detail = _github_rest_json(
            self.provider, host=self.endpoint, token=self.token,
            method="POST", path=f"repos/{self.repo}/issues/{self.number}/comments",
            payload={"body": comment}, runner=self.runner,
        )
        if status in _GITHUB_GITEA_REJECTIONS:
            raise CloseWriteRejected(f"GitHub rejected close comment (HTTP {status}): {detail}")
        if status not in (200, 201) or not isinstance(created, dict):
            raise RemediationError(f"GitHub close comment returned HTTP {status}: {detail}")
        cid = _positive_int(created.get("id"))
        if cid is None:
            raise RemediationError("GitHub close comment response lacked a native ID")
        return {"id": cid, "url": str(created.get("html_url") or "")}

    def close_pr(self) -> dict[str, Any]:
        status, updated, detail = _github_rest_json(
            self.provider, host=self.endpoint, token=self.token,
            method="PATCH", path=f"repos/{self.repo}/pulls/{self.number}",
            payload={"state": "closed"}, runner=self.runner,
        )
        if status in _GITHUB_GITEA_REJECTIONS:
            raise CloseWriteRejected(f"GitHub rejected PR close (HTTP {status}): {detail}")
        if status != 200 or not isinstance(updated, dict):
            raise RemediationError(f"GitHub PR close returned HTTP {status}: {detail}")
        return {"state": str(updated.get("state") or "").lower(), "url": str(updated.get("html_url") or "")}


class _GiteaCloseAdapter:
    provider_name = "gitea"

    def __init__(
        self,
        provider: GiteaProvider,
        repo: str,
        number: int,
        *,
        api_base: str = "",
        token: str | None = None,
        token_error: str = "",
        curl_runner: Callable[..., tuple[int, str]] | None = None,
    ) -> None:
        self.provider = provider
        self.repo = repo.strip()
        self.number = number
        self.api_base = provider.authority_endpoint(api_base)
        if not self.api_base:
            raise RemediationError("Gitea provider needs 'pr.api_base' for candidate-fenced PR close")
        self.endpoint = _normalize_gitea_endpoint(self.api_base)
        self.token = token or ""
        self.token_error = token_error or (
            "" if self.token else "Gitea provider needs a token for candidate-fenced PR close"
        )
        self.curl_runner = curl_runner

    def _request(
        self, method: str, path: str, payload: dict[str, Any] | None = None,
    ) -> tuple[int, Any, str]:
        url = f"{self.api_base.rstrip('/')}/api/v1{path}"
        if self.curl_runner is not None:
            status, body = self.curl_runner(method, url, self.token, payload)
        else:
            status, body = self.provider._curl(
                method, url, self.token, payload=payload, payload_stdin=payload is not None,
            )
        parsed = _parse_json(body)
        detail = ""
        if isinstance(parsed, dict) and parsed.get("message"):
            detail = str(parsed["message"])
        elif body.strip():
            detail = body.strip()[:300]
        return status, parsed, detail

    def read_actor(self) -> str | None:
        status, parsed, detail = self._request("GET", "/user")
        if status != 200 or not isinstance(parsed, dict):
            raise RemediationError(f"Gitea authenticated user lookup failed (HTTP {status}): {detail}")
        login = str(parsed.get("login") or parsed.get("username") or "").strip()
        if not login:
            raise RemediationError("Gitea authenticated principal login is unavailable")
        return login

    def read_pull(self) -> _PullSnapshot:
        status, parsed, detail = self._request("GET", f"/repos/{self.repo}/pulls/{self.number}")
        if status != 200 or not isinstance(parsed, dict):
            raise RemediationError(f"Gitea PR read failed (HTTP {status}): {detail}")
        if _positive_int(parsed.get("number")) != self.number:
            raise RemediationError("Native PR identity differs from the selected target")
        base = parsed.get("base")
        base_repo = base.get("repo") if isinstance(base, dict) else None
        if not isinstance(base_repo, dict):
            raise RemediationError("Native repository identity is unavailable")
        repo_id = _positive_int(base_repo.get("id"))
        full_name = str(base_repo.get("full_name") or "").strip()
        if repo_id is None or full_name.casefold() != self.repo.casefold():
            raise RemediationError("Native repository identity differs from the selected target")
        state = str(parsed.get("state") or "").strip().lower()
        merged = parsed.get("merged") is True or bool(parsed.get("merged_at"))
        head = parsed.get("head")
        head_sha = str(head.get("sha") or "").strip() if isinstance(head, dict) else ""
        if _FULL_SHA_RE.fullmatch(head_sha) is None:
            raise RemediationError("Native PR head commit SHA is unavailable")
        return _PullSnapshot(
            repo_id=str(repo_id), state=state, merged=merged,
            head_sha=head_sha.lower(), url=str(parsed.get("html_url") or ""),
        )

    def verify_source_ref(self, pull: _PullSnapshot) -> str | None:
        _ = pull
        return None

    def post_comment(self, comment: str) -> dict[str, Any]:
        status, created, detail = self._request(
            "POST", f"/repos/{self.repo}/issues/{self.number}/comments", {"body": comment},
        )
        if status in _GITHUB_GITEA_REJECTIONS:
            raise CloseWriteRejected(f"Gitea rejected close comment (HTTP {status}): {detail}")
        if status not in (200, 201) or not isinstance(created, dict):
            raise RemediationError(f"Gitea close comment returned HTTP {status}: {detail}")
        cid = _positive_int(created.get("id"))
        if cid is None:
            raise RemediationError("Gitea close comment response lacked a native ID")
        return {"id": cid, "url": str(created.get("html_url") or "")}

    def close_pr(self) -> dict[str, Any]:
        status, updated, detail = self._request(
            "PATCH", f"/repos/{self.repo}/pulls/{self.number}", {"state": "closed"},
        )
        if status in _GITHUB_GITEA_REJECTIONS:
            raise CloseWriteRejected(f"Gitea rejected PR close (HTTP {status}): {detail}")
        if status not in (200, 201) or not isinstance(updated, dict):
            raise RemediationError(f"Gitea PR close returned HTTP {status}: {detail}")
        return {"state": str(updated.get("state") or "").lower(), "url": str(updated.get("html_url") or "")}


class _AzureCloseAdapter:
    provider_name = "azure-devops"

    def __init__(
        self,
        provider: AzureDevOpsProvider,
        repo: str,
        number: int,
        *,
        api_base: str = "",
        token: str | None = None,
        token_error: str = "",
    ) -> None:
        self.provider = provider
        self.repo = repo.strip()
        self.number = number
        if not api_base.strip():
            raise RemediationError("ADO PR close needs an organization 'pr.api_base'")
        project, repository = provider._split_repo(self.repo)
        if not project or not repository:
            raise RemediationError("ADO PR close needs 'project/repository'")
        self.project = project
        self.repository = repository
        self.endpoint = _normalize_ado_endpoint(api_base)
        self.org_url = api_base.strip().rstrip("/")
        self.base_pr_url = (
            f"{self.org_url}/{quote(project, safe='')}/_apis/git/repositories/"
            f"{quote(repository, safe='')}/pullRequests/{number}"
        )
        self.token = token
        self.token_error = token_error
        self._auth: str | None = None

    def _auth_header(self) -> str:
        if self._auth is None:
            auth, err = self.provider._auth_header(self.token)
            if err:
                raise RemediationError(err)
            self._auth = auth
        return self._auth

    def read_actor(self) -> str | None:
        code, body = self.provider._rest_call(
            "GET", f"{self.org_url}/_apis/connectionData?api-version=7.1-preview.1",
            self._auth_header(),
        )
        if code != 200:
            raise RemediationError(f"ADO authenticated principal lookup returned HTTP {code}")
        data = _parse_json(body)
        actor = data.get("authorizedUser") if isinstance(data, dict) else None
        actor_id = actor.get("id") if isinstance(actor, dict) else None
        if (
            not isinstance(actor_id, str)
            or not actor_id.strip()
            or actor_id != actor_id.strip()
            or any(ord(ch) < 32 for ch in actor_id)
        ):
            raise RemediationError("ADO authenticated principal ID (authorizedUser.id) is unavailable")
        return actor_id

    def read_pull(self) -> _PullSnapshot:
        code, body = self.provider._rest_call("GET", f"{self.base_pr_url}?api-version=7.1", self._auth_header())
        if code != 200:
            raise RemediationError(f"ADO PR read returned HTTP {code}")
        data = _parse_json(body)
        if not isinstance(data, dict):
            raise RemediationError("Malformed ADO PR response")
        native_repo = data.get("repository")
        native_project = native_repo.get("project") if isinstance(native_repo, dict) else None
        if (
            type(data.get("pullRequestId")) is not int
            or data["pullRequestId"] != self.number
            or not isinstance(native_repo, dict)
            or not isinstance(native_project, dict)
            or not any(
                isinstance(native_repo.get(k), str) and native_repo[k].casefold() == self.repository.casefold()
                for k in ("id", "name")
            )
            or not any(
                isinstance(native_project.get(k), str) and native_project[k].casefold() == self.project.casefold()
                for k in ("id", "name")
            )
        ):
            raise RemediationError("ADO PR evidence differs from the selected PR identity")
        raw_status = str(data.get("status") or "").strip().lower()
        merged = raw_status == "completed"
        state = "open" if raw_status == "active" else ("closed" if raw_status == "abandoned" else raw_status)
        commit = data.get("lastMergeSourceCommit")
        head_sha = str(commit.get("commitId") or "").strip() if isinstance(commit, dict) else ""
        if _FULL_SHA_RE.fullmatch(head_sha) is None:
            raise RemediationError("ADO PR head commit SHA is unavailable")
        repo_id = str(native_repo.get("id") or f"{self.project}/{self.repository}")
        return _PullSnapshot(
            repo_id=repo_id, state=state, merged=merged,
            head_sha=head_sha.lower(), url=str(data.get("url") or ""),
        )

    def verify_source_ref(self, pull: _PullSnapshot) -> str | None:
        _ = pull
        return None

    def post_comment(self, comment: str) -> dict[str, Any]:
        payload = json.dumps({
            "comments": [{"parentCommentId": 0, "content": comment, "commentType": 1}],
            "status": 1,
        })
        code, body = self.provider._rest_call(
            "POST", f"{self.base_pr_url}/threads?api-version=7.1", self._auth_header(), payload,
        )
        if code in _ADO_REJECTIONS:
            raise CloseWriteRejected(f"ADO rejected close comment (HTTP {code})")
        parsed = _parse_json(body)
        if code not in (200, 201) or not isinstance(parsed, dict):
            raise RemediationError(f"ADO close comment returned HTTP {code}")
        tid = _positive_int(parsed.get("id"))
        if tid is None:
            raise RemediationError("ADO close comment response lacked a thread ID")
        return {"thread_id": tid}

    def close_pr(self) -> dict[str, Any]:
        code, body = self.provider._rest_call(
            "PATCH", f"{self.base_pr_url}?api-version=7.1",
            self._auth_header(), json.dumps({"status": "abandoned"}),
        )
        if code in _ADO_REJECTIONS:
            raise CloseWriteRejected(f"ADO rejected PR abandon (HTTP {code})")
        parsed = _parse_json(body)
        if code != 200 or not isinstance(parsed, dict):
            raise RemediationError(f"ADO PR abandon returned HTTP {code}")
        return {"state": str(parsed.get("status") or "").lower(), "url": str(parsed.get("url") or "")}


class _CloseExecutor:
    def __init__(
        self,
        adapter: _CloseAdapter,
        repo: str,
        number: int,
        *,
        expected_head: str,
        operation_id: str,
        comment: str | None = None,
        state_dir: Path | None = None,
    ) -> None:
        self.adapter = adapter
        self.repo = repo.strip()
        self.number = number
        self.expected_head = expected_head
        self.operation_id = operation_id
        self.comment = comment
        self.state_dir = state_dir
        self.actor: str | None = None
        self.observed_head: str | None = None
        self.consumed_write = False

    def result(self, **kwargs: Any) -> dict[str, Any]:
        kwargs.setdefault("comment_status", "skipped" if self.comment is None else "not-attempted")
        return outcome(
            self.repo, self.number, self.expected_head, self.operation_id,
            provider=self.adapter.provider_name, actor=self.actor,
            observed_head=self.observed_head, **kwargs,
        )

    def _verify_closed_after_2xx(self, comment_receipt: dict[str, Any] | None) -> dict[str, Any]:
        after = self.adapter.read_pull()
        self.observed_head = after.head_sha
        comment_status = "skipped" if self.comment is None else "confirmed"
        receipt: dict[str, Any] = {
            "state": "merged" if after.merged else after.state,
            "url": after.url,
            "closed_head": after.head_sha,
        }
        if comment_receipt is not None:
            receipt["comment"] = deepcopy(comment_receipt)
        if after.merged:
            return self.result(
                comment_status=comment_status, close_status="failed",
                reason="already-merged",
                error=f"PR #{self.number} merged concurrently instead of closing",
                receipt=receipt,
            )
        if after.state != "closed":
            return self.result(
                comment_status=comment_status, close_status="unknown",
                reason="write-unconfirmed",
                error=f"PR #{self.number} read back state={after.state!r} after close write",
                receipt=receipt,
            )
        if after.head_sha != self.expected_head:
            return self.result(
                comment_status=comment_status, close_status="unknown",
                reason="candidate-changed",
                error=(
                    f"PR #{self.number} closed at head {after.head_sha}, "
                    f"which differs from confirmed candidate {self.expected_head}"
                ),
                receipt=receipt,
            )
        return self.result(
            comment_status=comment_status, close_status="confirmed",
            reason="confirmed", receipt=receipt,
        )

    def _consumed_outage(
        self, prior: dict[str, Any], caller_hash: str, exc: Exception,
    ) -> dict[str, Any]:
        original = prior.get("result")
        prior_actor = original.get("actor") if isinstance(original, dict) else None
        if prior.get("caller_hash") != caller_hash or (
            isinstance(prior_actor, str)
            and prior_actor
            and self.actor is not None
            and prior_actor.casefold() != self.actor.casefold()
        ):
            return self.result(
                reason="operation-conflict",
                error="Operation ID was already consumed for a different close target, actor, or comment",
            )
        if prior.get("state") == "verified" and isinstance(original, dict) and original.get("ok") is True:
            res = deepcopy(original)
            res["reconciled"] = True
            return res
        if isinstance(original, dict):
            res = deepcopy(original)
            res["reconciled"] = True
            return res
        return self.result(
            comment_status="unknown" if self.comment is not None else "skipped",
            close_status="unknown",
            reason="operation-consumed",
            error=f"Operation was consumed previously and live reconciliation failed: {exc}",
        )

    def _consumed(
        self, ledger_target: str, key: str, prior: dict[str, Any], request_hash: str,
    ) -> dict[str, Any]:
        if prior.get("request_hash") != request_hash:
            return self.result(
                reason="operation-conflict",
                error="Operation ID was already consumed for a different close target, actor, or comment",
            )
        original = prior.get("result")
        if prior.get("state") == "verified" and isinstance(original, dict) and original.get("ok") is True:
            res = deepcopy(original)
            res["reconciled"] = True
            return res
        comment_receipt = prior.get("comment_receipt") if isinstance(prior.get("comment_receipt"), dict) else None
        if prior.get("close_write_ok") is True and prior.get("rejected") is not True:
            try:
                verified = self._verify_closed_after_2xx(comment_receipt)
                if verified["ok"]:
                    with Ledger(ledger_target, state_dir=self.state_dir).locked() as ledger:
                        ledger.update(key, state="verified", result=verified)
                    res = deepcopy(verified)
                    res["reconciled"] = True
                    return res
            except (ValueError, OSError, RuntimeError, subprocess.SubprocessError):
                pass
        if isinstance(original, dict):
            res = deepcopy(original)
        else:
            res = self.result(
                comment_status="confirmed" if comment_receipt is not None else (
                    "unknown" if self.comment is not None else "skipped"
                ),
                close_status="unknown",
                reason="operation-consumed",
                error="Operation was consumed before interruption; reconcile without automatic replay",
                receipt={"comment": deepcopy(comment_receipt)} if comment_receipt is not None else None,
            )
        res["reconciled"] = True
        try:
            live = self.adapter.read_pull()
            res["reconciliation_observation"] = {
                "head_sha": live.head_sha,
                "state": "merged" if live.merged else live.state,
            }
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError):
            pass
        return res

    def run(self) -> dict[str, Any]:
        op_digest = digest(self.operation_id)
        ledger_target = "close-op-" + op_digest
        key = "close:" + op_digest
        caller_hash = digest([
            self.adapter.provider_name, self.adapter.endpoint,
            self.repo.casefold(), self.number, self.expected_head, self.comment,
        ])
        with Ledger(ledger_target, state_dir=self.state_dir).locked() as ledger:
            prior = deepcopy(ledger.records.get(key))
        if prior is not None:
            if self.adapter.token_error:
                return self._consumed_outage(prior, caller_hash, RemediationError(self.adapter.token_error))
            try:
                self.actor = self.adapter.read_actor()
                pull = self.adapter.read_pull()
                self.observed_head = pull.head_sha
            except (
                ValueError, TypeError, KeyError, AttributeError,
                OSError, RuntimeError, subprocess.SubprocessError,
            ) as exc:
                return self._consumed_outage(prior, caller_hash, exc)
            target = self.adapter.provider_name + "-" + digest([self.adapter.endpoint, pull.repo_id, self.number])
            request_hash = digest([
                self.adapter.provider_name, target, self.actor, self.expected_head, self.comment,
            ])
            return self._consumed(ledger_target, key, prior, request_hash)

        if self.adapter.token_error:
            raise RemediationError(self.adapter.token_error)
        self.actor = self.adapter.read_actor()
        pull = self.adapter.read_pull()
        self.observed_head = pull.head_sha
        target = self.adapter.provider_name + "-" + digest([self.adapter.endpoint, pull.repo_id, self.number])
        request_hash = digest([
            self.adapter.provider_name, target, self.actor, self.expected_head, self.comment,
        ])

        if pull.merged:
            return self.result(
                reason="already-merged",
                error=f"Selected PR #{self.number} is already merged",
            )
        if pull.state != "open":
            return self.result(
                reason="already-closed",
                error=f"Selected PR #{self.number} is not open (state={pull.state})",
            )
        if pull.head_sha != self.expected_head:
            return self.result(
                reason="candidate-changed",
                error=f"PR head moved before close (expected {self.expected_head}, observed {pull.head_sha})",
            )
        live_ref_sha = self.adapter.verify_source_ref(pull)
        if live_ref_sha is not None and live_ref_sha != self.expected_head:
            self.observed_head = live_ref_sha
            return self.result(
                reason="candidate-changed",
                error=f"PR source ref moved before close (expected {self.expected_head}, observed {live_ref_sha})",
            )

        pending = self.result(
            comment_status="unknown" if self.comment is not None else "skipped",
            close_status="unknown",
            reason="operation-consumed",
            error="Operation consumed; close completion is not yet confirmed",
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
                    actor=self.actor,
                    expected_head=self.expected_head,
                    comment_receipt=None,
                    close_write_ok=False,
                    result=pending,
                )
        if raced is not None:
            return self._consumed(ledger_target, key, raced, request_hash)

        comment_receipt: dict[str, Any] | None = None
        if self.comment is not None:
            try:
                comment_receipt = self.adapter.post_comment(self.comment)
            except CloseWriteRejected as exc:
                res = self.result(
                    comment_status="failed", close_status="not-attempted",
                    reason="comment-failed", error=str(exc),
                )
                with Ledger(ledger_target, state_dir=self.state_dir).locked() as ledger:
                    ledger.update(key, state="unknown", rejected=True, result=res)
                return res
            except (
                ValueError, TypeError, KeyError, AttributeError,
                OSError, RuntimeError, subprocess.SubprocessError,
            ) as exc:
                res = self.result(
                    comment_status="unknown", close_status="not-attempted",
                    reason="comment-unknown", error=str(exc),
                )
                with Ledger(ledger_target, state_dir=self.state_dir).locked() as ledger:
                    ledger.update(key, state="unknown", result=res)
                return res
            comment_pending = self.result(
                comment_status="confirmed", close_status="unknown",
                reason="operation-consumed",
                error="Close comment posted; PR close completion is not yet confirmed",
                receipt={"comment": deepcopy(comment_receipt)},
            )
            with Ledger(ledger_target, state_dir=self.state_dir).locked() as ledger:
                ledger.update(key, comment_receipt=comment_receipt, result=comment_pending)

            # Revalidate open, nonmerged candidate immediately before closing so a
            # concurrent push during comment posting cannot close an unconfirmed head.
            reval_error: tuple[str, str] | None = None
            try:
                pull_after_comment = self.adapter.read_pull()
                self.observed_head = pull_after_comment.head_sha
                if pull_after_comment.merged:
                    reval_error = ("already-merged", f"Selected PR #{self.number} merged before close")
                elif pull_after_comment.state != "open":
                    reval_error = (
                        "already-closed",
                        f"Selected PR #{self.number} is no longer open (state={pull_after_comment.state})",
                    )
                elif pull_after_comment.head_sha != self.expected_head:
                    reval_error = (
                        "candidate-changed",
                        f"PR head moved during close comment (expected {self.expected_head}, observed {pull_after_comment.head_sha})",
                    )
                else:
                    live_ref_after = self.adapter.verify_source_ref(pull_after_comment)
                    if live_ref_after is not None and live_ref_after != self.expected_head:
                        self.observed_head = live_ref_after
                        reval_error = (
                            "candidate-changed",
                            f"PR source ref moved during close comment (expected {self.expected_head}, observed {live_ref_after})",
                        )
            except (
                ValueError, TypeError, KeyError, AttributeError,
                OSError, RuntimeError, subprocess.SubprocessError,
            ) as exc:
                reval_error = ("preflight-refused", f"Candidate revalidation before close failed: {exc}")
            if reval_error is not None:
                res = self.result(
                    comment_status="confirmed", close_status="not-attempted",
                    reason=reval_error[0], error=reval_error[1],
                    receipt={"comment": deepcopy(comment_receipt)},
                )
                with Ledger(ledger_target, state_dir=self.state_dir).locked() as ledger:
                    ledger.update(key, state="unknown", rejected=True, comment_receipt=comment_receipt, result=res)
                return res

        comment_status = "skipped" if self.comment is None else "confirmed"
        close_write_ok = False
        try:
            self.adapter.close_pr()
            close_write_ok = True
            with Ledger(ledger_target, state_dir=self.state_dir).locked() as ledger:
                ledger.update(key, close_write_ok=True)
            res = self._verify_closed_after_2xx(comment_receipt)
        except CloseWriteRejected as exc:
            res = self.result(
                comment_status=comment_status, close_status="failed",
                reason="write-rejected", error=str(exc),
                receipt={"comment": deepcopy(comment_receipt)} if comment_receipt is not None else None,
            )
        except (
            ValueError, TypeError, KeyError, AttributeError,
            OSError, RuntimeError, subprocess.SubprocessError,
        ) as exc:
            res = self.result(
                comment_status=comment_status, close_status="unknown",
                reason="write-unconfirmed", error=str(exc),
                receipt={"comment": deepcopy(comment_receipt)} if comment_receipt is not None else None,
            )
        with Ledger(ledger_target, state_dir=self.state_dir).locked() as ledger:
            existing = ledger.records.get(key)
            if isinstance(existing, dict) and existing.get("state") == "verified":
                verified_res = existing.get("result")
                if isinstance(verified_res, dict) and verified_res.get("ok") is True:
                    return deepcopy(verified_res)
            ledger.update(
                key,
                state="verified" if res["ok"] else "unknown",
                rejected=(res["actions"]["close"]["status"] == "failed"),
                comment_receipt=comment_receipt,
                close_write_ok=close_write_ok,
                result=res,
            )
        return res


def _run_adapter(
    provider_name: str,
    build: Callable[[], _CloseAdapter],
    repo: str,
    number: int,
    *,
    expected_head: str,
    operation_id: str,
    comment: str | None = None,
    state_dir: Path | None = None,
    shadow_only: bool = False,
) -> dict[str, Any]:
    executor: _CloseExecutor | None = None
    comment_status = "skipped" if comment is None else "not-attempted"
    from .shadow_only import ShadowOnlyMutationBlockedError, enforce_mutation_allowed

    try:
        enforce_mutation_allowed(
            "close_pr", provider=provider_name, shadow_only=shadow_only,
        )
    except ShadowOnlyMutationBlockedError as exc:
        return outcome(
            repo, number, expected_head, operation_id,
            provider=provider_name,
            comment_status=comment_status,
            reason="preflight-refused",
            error=str(exc),
        )
    try:
        adapter = build()
        executor = _CloseExecutor(
            adapter, repo, number,
            expected_head=expected_head, operation_id=operation_id,
            comment=comment, state_dir=state_dir,
        )
        return executor.run()
    except (
        ValueError, TypeError, KeyError, AttributeError,
        OSError, RuntimeError, subprocess.SubprocessError,
    ) as exc:
        if executor is not None:
            if executor.consumed_write:
                return executor.result(
                    comment_status="unknown" if comment is not None else "skipped",
                    close_status="unknown", reason="write-unconfirmed", error=str(exc),
                )
            return executor.result(reason="preflight-refused", error=str(exc))
        return outcome(
            repo, number, expected_head, operation_id,
            provider=provider_name, comment_status=comment_status,
            reason="invalid-input", error=str(exc),
        )


def close_github(
    provider: GitHubProvider,
    repo: str,
    number: int,
    *,
    expected_head: str,
    operation_id: str,
    comment: str | None = None,
    api_base: str = "",
    token: str | None = None,
    token_error: str = "",
    state_dir: Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    shadow_only: bool = False,
) -> dict[str, Any]:
    """Close one candidate-fenced GitHub PR with native readback."""
    return _run_adapter(
        "github",
        lambda: _GitHubCloseAdapter(
            provider, repo, number, api_base=api_base, token=token,
            token_error=token_error, runner=runner,
        ),
        repo, number, expected_head=expected_head, operation_id=operation_id,
        comment=comment, state_dir=state_dir, shadow_only=shadow_only,
    )


def close_gitea(
    provider: GiteaProvider,
    repo: str,
    number: int,
    *,
    expected_head: str,
    operation_id: str,
    comment: str | None = None,
    api_base: str = "",
    token: str | None = None,
    token_error: str = "",
    state_dir: Path | None = None,
    curl_runner: Callable[..., tuple[int, str]] | None = None,
    shadow_only: bool = False,
) -> dict[str, Any]:
    """Close one candidate-fenced Gitea PR with native readback."""
    return _run_adapter(
        "gitea",
        lambda: _GiteaCloseAdapter(
            provider, repo, number, api_base=api_base, token=token,
            token_error=token_error, curl_runner=curl_runner,
        ),
        repo, number, expected_head=expected_head, operation_id=operation_id,
        comment=comment, state_dir=state_dir, shadow_only=shadow_only,
    )


def close_azure_devops(
    provider: AzureDevOpsProvider,
    repo: str,
    number: int,
    *,
    expected_head: str,
    operation_id: str,
    comment: str | None = None,
    api_base: str = "",
    token: str | None = None,
    token_error: str = "",
    state_dir: Path | None = None,
    shadow_only: bool = False,
) -> dict[str, Any]:
    """Abandon one candidate-fenced Azure DevOps PR with native readback."""
    return _run_adapter(
        "azure-devops",
        lambda: _AzureCloseAdapter(
            provider, repo, number, api_base=api_base, token=token,
            token_error=token_error,
        ),
        repo, number, expected_head=expected_head, operation_id=operation_id,
        comment=comment, state_dir=state_dir, shadow_only=shadow_only,
    )
