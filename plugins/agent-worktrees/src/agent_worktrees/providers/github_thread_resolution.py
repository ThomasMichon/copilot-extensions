"""Selected-ID GitHub GraphQL thread resolution and reopening with consumed ledger."""

from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import re
import subprocess
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import urlparse

from ..pr_ado_remediation import Ledger, RemediationError, digest
from ..pr_thread_resolution import outcome
from .base import ProviderError, run_cli

if TYPE_CHECKING:
    from .github import GitHubProvider

_MAX_COMMENT_PAGES = 50
_GITHUB_NODE_ID_RE = re.compile(r"^[A-Za-z0-9_+/=-]{2,128}$")
_SIGNED_INT_RE = re.compile(r"^[+-]?[0-9]+$")
_FULL_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_WRITE_PERMISSIONS = frozenset({"ADMIN", "MAINTAIN", "WRITE", "TRIAGE"})
_AUTHORITATIVE_GQL_REJECTIONS = frozenset({
    "FORBIDDEN", "NOT_FOUND", "UNPROCESSABLE", "VALIDATION_ERROR",
})

_IDENTITY_QUERY = (
    "query($owner:String!,$name:String!,$number:Int!){"
    "viewer{login}"
    "repository(owner:$owner,name:$name){"
    "id nameWithOwner "
    "pullRequest(number:$number){id number}}}"
)

_CONTEXT_QUERY = (
    "query($owner:String!,$name:String!,$number:Int!){"
    "viewer{login}"
    "repository(owner:$owner,name:$name){"
    "id nameWithOwner viewerPermission "
    "pullRequest(number:$number){"
    "id number state headRefName baseRefName headRefOid baseRefOid "
    "headRepository{id nameWithOwner}"
    "headRepositoryOwner{login}"
    "author{login}}}}"
)

_THREAD_NODE_QUERY = (
    "query($threadId:ID!,$after:String){"
    "node(id:$threadId){... on PullRequestReviewThread{"
    "id isResolved isOutdated viewerCanResolve viewerCanUnresolve path line originalLine "
    "pullRequest{id number repository{id nameWithOwner}}"
    "comments(first:50,after:$after){pageInfo{hasNextPage endCursor}"
    "nodes{id databaseId author{login} body createdAt updatedAt "
    "commit{oid} originalCommit{oid}}}}}}"
)

_RESOLVE_MUTATION = (
    "mutation($threadId:ID!){"
    "resolveReviewThread(input:{threadId:$threadId}){"
    "thread{id isResolved isOutdated path line originalLine}}}"
)

_UNRESOLVE_MUTATION = (
    "mutation($threadId:ID!){"
    "unresolveReviewThread(input:{threadId:$threadId}){"
    "thread{id isResolved isOutdated path line originalLine}}}"
)


class GitHubWriteRejected(ProviderError):
    """The selected GraphQL mutation was authoritatively rejected, not lost."""


def is_github_thread_id(value: object) -> bool:
    """True for opaque GitHub GraphQL node IDs; rejects numeric display indexes."""
    return (
        isinstance(value, str)
        and _GITHUB_NODE_ID_RE.fullmatch(value) is not None
        and _SIGNED_INT_RE.fullmatch(value) is None
    )


def normalize_github_host(provider: GitHubProvider, api_base: str) -> str:
    """Validate and normalize a GitHub/GHES endpoint hostname."""
    if api_base:
        configured = api_base.strip()
        parsed = urlparse(configured if "://" in configured else "//" + configured)
        if (
            not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.scheme not in ("", "http", "https")
            or any(character.isspace() for character in parsed.netloc)
        ):
            raise RemediationError("GitHub threads endpoint is invalid")
    try:
        host = provider.authority_endpoint(api_base)
    except ValueError as exc:
        raise RemediationError("GitHub threads endpoint is invalid") from exc
    if host in ("api.github.com", "api.github.com:443"):
        host = "github.com"
    normalized = host.strip().lower()
    if not normalized:
        raise RemediationError("GitHub threads endpoint is invalid")
    return normalized


def _nonempty_str(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RemediationError(f"{label} is unavailable")
    return value.strip()


def _full_sha(value: object, label: str) -> str:
    if not isinstance(value, str) or _FULL_SHA_RE.fullmatch(value) is None:
        raise RemediationError(f"{label} is unavailable")
    return value.lower()


def _canonical_comments(comments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not comments:
        raise RemediationError("No live native discussion comment")
    seen: set[str] = set()
    normalized: list[dict[str, Any]] = []
    for raw in comments:
        if not isinstance(raw, dict):
            raise RemediationError("Comment evidence is invalid")
        cid = _nonempty_str(raw.get("id"), "Comment identity")
        if cid in seen:
            raise RemediationError("Duplicate comment identity in thread")
        seen.add(cid)
        text = raw.get("text")
        if not isinstance(text, str) or not text.strip():
            raise RemediationError("Comment body is unavailable")
        db_id = raw.get("database_id")
        if db_id is not None and type(db_id) is not int:
            raise RemediationError("Comment database identity is invalid")
        normalized.append({
            "id": cid,
            "database_id": db_id,
            "author": str(raw.get("author") or ""),
            "text": text.strip(),
            "created_at": str(raw.get("created_at") or ""),
            "updated_at": str(raw.get("updated_at") or ""),
            "commit_id": str(raw.get("commit_id") or ""),
            "original_commit_id": str(raw.get("original_commit_id") or ""),
        })
    return normalized


def canonical_thread_state(
    *,
    native_id: object,
    is_resolved: object,
    is_outdated: object,
    file_path: object,
    line: object,
    original_line: object,
    comments: list[dict[str, Any]],
) -> dict[str, Any]:
    """Validate and normalize a GitHub review thread for deterministic hashing."""
    if not is_github_thread_id(native_id):
        raise RemediationError("Native GitHub thread identity is unavailable")
    if type(is_resolved) is not bool or type(is_outdated) is not bool:
        raise RemediationError("Native GitHub thread status flags are unavailable")
    if line is not None and type(line) is not int:
        raise RemediationError("Native GitHub thread line is invalid")
    if original_line is not None and type(original_line) is not int:
        raise RemediationError("Native GitHub thread originalLine is invalid")
    return {
        "version": 1,
        "native_id": native_id,
        "is_resolved": is_resolved,
        "is_outdated": is_outdated,
        "file_path": str(file_path or ""),
        "line": line,
        "original_line": original_line,
        "comments": _canonical_comments(comments),
    }


def thread_fingerprint(state: dict[str, Any]) -> str:
    """Compute the full version-1 sha256 fingerprint for a canonical GitHub thread."""
    raw_comments = state.get("comments")
    comments: list[dict[str, Any]] = raw_comments if isinstance(raw_comments, list) else []
    canonical = canonical_thread_state(
        native_id=state.get("native_id"),
        is_resolved=state.get("is_resolved"),
        is_outdated=state.get("is_outdated"),
        file_path=state.get("file_path"),
        line=state.get("line"),
        original_line=state.get("original_line"),
        comments=comments,
    )
    return "sha256:" + digest(canonical)


def thread_content_signature(state: dict[str, Any]) -> dict[str, Any]:
    """Thread identity/content without mutable resolution state."""
    return {key: value for key, value in state.items() if key != "is_resolved"}


def thread_status_label(state: dict[str, Any]) -> str:
    if state.get("is_resolved") is True:
        return "resolved"
    if state.get("is_outdated") is True:
        return "outdated"
    return "active"


def candidate_from_pull(
    endpoint: str,
    repo: str,
    number: int,
    repository: dict[str, Any],
    pull: dict[str, Any],
) -> dict[str, Any]:
    """Build the version-1 GitHub PR candidate fingerprint."""
    repo_id = _nonempty_str(repository.get("id"), "Repository identity")
    repo_slug = _nonempty_str(repository.get("nameWithOwner"), "Repository name")
    if repo_slug.casefold() != repo.strip().casefold():
        raise RemediationError("Native repository identity differs from the selected target")
    if type(pull.get("number")) is not int or pull["number"] != number:
        raise RemediationError("Native PR identity differs from the selected target")
    pr_id = _nonempty_str(pull.get("id"), "Pull request identity")
    head_repo = pull.get("headRepository")
    head_owner = pull.get("headRepositoryOwner")
    source_repo_id = ""
    source_repo = ""
    if head_repo is not None:
        if not isinstance(head_repo, dict):
            raise RemediationError("Native source repository is malformed")
        source_repo_id = _nonempty_str(head_repo.get("id"), "Source repository identity")
        source_repo = _nonempty_str(head_repo.get("nameWithOwner"), "Source repository name")
    source_owner = ""
    if head_owner is not None:
        if not isinstance(head_owner, dict):
            raise RemediationError("Native source repository owner is malformed")
        source_owner = _nonempty_str(head_owner.get("login"), "Source repository owner")
    if not source_repo and not source_owner:
        raise RemediationError("Native source repository identity is unavailable")
    value: dict[str, Any] = {
        "version": 1,
        "endpoint": endpoint,
        "repository_id": repo_id,
        "repository": repo_slug,
        "number": number,
        "pull_request_id": pr_id,
        "source_repository_id": source_repo_id,
        "source_repository": source_repo,
        "source_owner": source_owner,
        "source_ref": _nonempty_str(pull.get("headRefName"), "Source ref"),
        "target_ref": _nonempty_str(pull.get("baseRefName"), "Target ref"),
        "head_sha": _full_sha(pull.get("headRefOid"), "Head commit SHA"),
        "base_sha": _full_sha(pull.get("baseRefOid"), "Base commit SHA"),
    }
    return {**value, "fingerprint": "sha256:" + digest(value)}


def report_candidate(
    endpoint: str,
    repo: str,
    number: int,
    repository: object,
    pull: object,
) -> tuple[dict[str, Any] | None, str]:
    """Extract additive candidate evidence without failing legacy minimal reports."""
    if not isinstance(repository, dict) or not isinstance(pull, dict):
        return None, "Complete GitHub candidate evidence is unavailable"
    try:
        return candidate_from_pull(endpoint, repo, number, repository, pull), ""
    except RemediationError as exc:
        return None, str(exc)


def report_evidence(
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
    *,
    complete_report: bool,
    error: str = "",
) -> dict[str, Any]:
    """Expose a usable expectation only for one complete, stable GitHub candidate."""
    changed = before != after if before is not None and after is not None else None
    if before is not None and after is not None and complete_report and not changed and not error:
        return {"available": True, "changed": False, "candidate": after, "error": ""}
    return {
        "available": False,
        "changed": changed,
        "candidate": None,
        "observed_candidate": after,
        "error": error or "Complete stable native resolution evidence is unavailable",
    }


def _graphql_env(provider: GitHubProvider, host: str, token: str | None) -> dict[str, str]:
    env = provider._env(token, host=host)
    if token:
        env.update({
            name: token
            for name in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
        })
    return env


def _graphql_request(
    provider: GitHubProvider,
    *,
    host: str,
    token: str | None,
    query: str,
    string_fields: dict[str, str],
    int_fields: dict[str, int] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    mutation_field: str | None = None,
) -> dict[str, Any]:
    args = ["gh", "api", "--hostname", host, "graphql", "-f", f"query={query}"]
    for key, value in string_fields.items():
        args += ["-f", f"{key}={value}"]
    for int_key, int_value in (int_fields or {}).items():
        args += ["-F", f"{int_key}={int_value}"]
    invoke = run_cli if runner is None else runner
    proc = invoke(args, env=_graphql_env(provider, host, token))
    payload: object = None
    if proc.stdout:
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError:
            payload = None
    if isinstance(payload, dict):
        errors = payload.get("errors")
        if isinstance(errors, list) and errors:
            messages = [
                str(item.get("message") or item)
                if isinstance(item, dict)
                else str(item)
                for item in errors[:3]
            ]
            detail = "; ".join(messages)
            if mutation_field is not None:
                data = payload.get("data")
                has_result = isinstance(data, dict) and data.get(mutation_field) is not None
                types = [
                    str(item.get("type") or "").upper()
                    if isinstance(item, dict)
                    else ""
                    for item in errors
                ]
                if not has_result and types and all(kind in _AUTHORITATIVE_GQL_REJECTIONS for kind in types):
                    raise GitHubWriteRejected(f"GitHub rejected {mutation_field}: {detail}")
            raise RemediationError(f"GitHub GraphQL error: {detail}")
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
        raise RemediationError(f"gh api graphql failed: {detail}")
    if not isinstance(payload, dict):
        raise RemediationError("Unexpected GitHub GraphQL payload")
    return payload


def _parse_comment(raw: dict[str, Any]) -> dict[str, Any] | None:
    body = str(raw.get("body") or "").strip()
    if not body:
        return None
    cid = _nonempty_str(raw.get("id"), "Comment identity")
    author = raw.get("author")
    commit = raw.get("commit")
    original_commit = raw.get("originalCommit")
    db_id = raw.get("databaseId")
    return {
        "id": cid,
        "database_id": db_id if type(db_id) is int else None,
        "author": str(author.get("login") or "") if isinstance(author, dict) else "",
        "text": body,
        "created_at": str(raw.get("createdAt") or ""),
        "updated_at": str(raw.get("updatedAt") or ""),
        "commit_id": str(commit.get("oid") or "") if isinstance(commit, dict) else "",
        "original_commit_id": (
            str(original_commit.get("oid") or "")
            if isinstance(original_commit, dict)
            else ""
        ),
    }


class GitHubResolver:
    """Bracketed, candidate-fenced GitHub review-thread resolver/reopener."""

    def __init__(
        self,
        provider: GitHubProvider,
        repo: str,
        number: int,
        thread: str,
        *,
        api_base: str,
        token: str | None,
        operation_id: str,
        expected_candidate: str,
        expected_thread: str,
        state_dir: Path | None = None,
        runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
        reopening: bool = False,
    ) -> None:
        if not is_github_thread_id(thread):
            raise ValueError("GitHub selected resolution requires an opaque native GraphQL thread node ID")
        self.provider = provider
        self.repo = repo
        self.number = number
        self.thread = thread
        self.owner, self.repo_name = provider._split_owner_name(repo)
        self.host = normalize_github_host(provider, api_base)
        self.token = token
        self.operation_id = operation_id
        self.expected_candidate = expected_candidate
        self.expected_thread = expected_thread
        self.state_dir = state_dir
        self.runner = run_cli if runner is None else runner
        self.reopening = reopening
        self.operation = "thread-reopen" if reopening else "thread-resolve"
        self.desired_resolved = not reopening
        self.actor: str | None = None
        self.observed_candidate: dict[str, Any] | None = None
        self.observed_thread: dict[str, Any] | None = None
        self.consumed_write = False

    def result(self, **kwargs: Any) -> dict[str, Any]:
        return outcome(
            self.repo,
            self.number,
            self.thread,
            self.operation_id,
            self.expected_candidate,
            self.expected_thread,
            provider="github",
            actor=self.actor,
            observed_candidate=self.observed_candidate,
            observed_thread=self.observed_thread,
            reopening=self.reopening,
            **kwargs,
        )

    def _read_identity(self) -> tuple[str, str]:
        """Resolve only authenticated principal and canonical target identity for ledger lookup."""
        payload = _graphql_request(
            self.provider,
            host=self.host,
            token=self.token,
            query=_IDENTITY_QUERY,
            string_fields={"owner": self.owner, "name": self.repo_name},
            int_fields={"number": self.number},
            runner=self.runner,
        )
        data = payload.get("data")
        if not isinstance(data, dict):
            raise RemediationError("GitHub context data is unavailable")
        viewer = data.get("viewer")
        actor = _nonempty_str(
            viewer.get("login") if isinstance(viewer, dict) else None,
            "Actual authenticated native principal",
        )
        repository = data.get("repository")
        if not isinstance(repository, dict):
            raise RemediationError("Selected GitHub repository is unavailable")
        repo_id = _nonempty_str(repository.get("id"), "Repository identity")
        repo_slug = _nonempty_str(repository.get("nameWithOwner"), "Repository name")
        if repo_slug.casefold() != self.repo.casefold():
            raise RemediationError("Native repository identity differs from the selected target")
        pull = repository.get("pullRequest")
        if not isinstance(pull, dict):
            raise RemediationError("Selected GitHub pull request is unavailable")
        if type(pull.get("number")) is not int or pull["number"] != self.number:
            raise RemediationError("Native PR identity differs from the selected target")
        _nonempty_str(pull.get("id"), "Pull request identity")
        target = "github-" + digest([self.host, repo_id, self.number])
        return actor, target

    def _read_context(self) -> tuple[str, str, str, dict[str, Any], dict[str, Any]]:
        payload = _graphql_request(
            self.provider,
            host=self.host,
            token=self.token,
            query=_CONTEXT_QUERY,
            string_fields={"owner": self.owner, "name": self.repo_name},
            int_fields={"number": self.number},
            runner=self.runner,
        )
        data = payload.get("data")
        if not isinstance(data, dict):
            raise RemediationError("GitHub context data is unavailable")
        viewer = data.get("viewer")
        actor = _nonempty_str(
            viewer.get("login") if isinstance(viewer, dict) else None,
            "Actual authenticated native principal",
        )
        repository = data.get("repository")
        if not isinstance(repository, dict):
            raise RemediationError("Selected GitHub repository is unavailable")
        permission = str(repository.get("viewerPermission") or "").strip().upper()
        pull = repository.get("pullRequest")
        if not isinstance(pull, dict):
            raise RemediationError("Selected GitHub pull request is unavailable")
        pr_author_obj = pull.get("author")
        pr_author = (
            str(pr_author_obj.get("login") or "").strip()
            if isinstance(pr_author_obj, dict)
            else ""
        )
        pr_state = _nonempty_str(pull.get("state"), "Pull request state").upper()
        candidate = candidate_from_pull(self.host, self.repo, self.number, repository, pull)
        return actor, permission, pr_state, candidate, {"author": pr_author}

    def _read_thread(self, expected_candidate: dict[str, Any]) -> tuple[dict[str, Any], dict[str, bool | None]]:
        comments: list[dict[str, Any]] = []
        seen_cursors: set[str] = set()
        after: str | None = None
        first_node: dict[str, Any] | None = None
        for _ in range(_MAX_COMMENT_PAGES):
            string_fields: dict[str, str] = {"threadId": self.thread}
            if after is not None:
                string_fields["after"] = after
            payload = _graphql_request(
                self.provider,
                host=self.host,
                token=self.token,
                query=_THREAD_NODE_QUERY,
                string_fields=string_fields,
                runner=self.runner,
            )
            node = (payload.get("data") or {}).get("node")
            if not isinstance(node, dict) or node.get("id") != self.thread:
                raise RemediationError("Selected discussion is unavailable")
            thread_pr = node.get("pullRequest")
            thread_repo = thread_pr.get("repository") if isinstance(thread_pr, dict) else None
            if (
                not isinstance(thread_pr, dict)
                or not isinstance(thread_repo, dict)
                or thread_pr.get("id") != expected_candidate["pull_request_id"]
                or type(thread_pr.get("number")) is not int
                or thread_pr.get("number") != self.number
                or thread_repo.get("id") != expected_candidate["repository_id"]
                or str(thread_repo.get("nameWithOwner") or "").casefold() != self.repo.casefold()
            ):
                raise RemediationError("Selected discussion does not belong to the addressed PR")
            if first_node is None:
                first_node = node
            elif any(
                node.get(field) != first_node.get(field)
                or type(node.get(field)) is not type(first_node.get(field))
                for field in (
                    "isResolved", "isOutdated", "viewerCanResolve", "viewerCanUnresolve",
                    "path", "line", "originalLine",
                )
            ):
                raise RemediationError("Selected discussion changed during nested comment pagination")
            conn = node.get("comments")
            if not isinstance(conn, dict) or not isinstance(conn.get("nodes"), list):
                raise RemediationError("Native nested discussion evidence is unavailable")
            info = conn.get("pageInfo")
            if not isinstance(info, dict) or type(info.get("hasNextPage")) is not bool:
                raise RemediationError("Native nested discussion pagination evidence is incomplete")
            for raw_comment in conn["nodes"]:
                if not isinstance(raw_comment, dict):
                    raise RemediationError("Native nested discussion comment is invalid")
                parsed = _parse_comment(raw_comment)
                if parsed is not None:
                    comments.append(parsed)
            if not info["hasNextPage"]:
                assert first_node is not None
                raw_can_resolve = first_node.get("viewerCanResolve")
                raw_can_unresolve = first_node.get("viewerCanUnresolve")
                thread_perms: dict[str, bool | None] = {
                    "can_resolve": raw_can_resolve if type(raw_can_resolve) is bool else None,
                    "can_unresolve": raw_can_unresolve if type(raw_can_unresolve) is bool else None,
                }
                state = canonical_thread_state(
                    native_id=first_node.get("id"),
                    is_resolved=first_node.get("isResolved"),
                    is_outdated=first_node.get("isOutdated"),
                    file_path=first_node.get("path"),
                    line=first_node.get("line"),
                    original_line=first_node.get("originalLine"),
                    comments=comments,
                )
                return state, thread_perms
            cursor = info.get("endCursor")
            if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
                raise RemediationError("Native nested discussion pagination cursor is invalid")
            seen_cursors.add(cursor)
            after = cursor
        raise RemediationError("Native nested discussion exceeded page bound")

    def _require_permission(
        self,
        actor: str,
        permission: str,
        pr_author: str,
        thread_perms: dict[str, bool | None],
    ) -> None:
        native_can = thread_perms["can_unresolve"] if self.reopening else thread_perms["can_resolve"]
        if native_can is True:
            return
        if native_can is False:
            raise RemediationError(
                "Authenticated principal lacks native thread-resolution permission on this PR"
            )
        if permission in _WRITE_PERMISSIONS:
            return
        if pr_author and actor.casefold() == pr_author.casefold():
            return
        raise RemediationError(
            "Authenticated principal lacks native thread-resolution permission on this PR"
        )

    def snapshot(
        self,
        *,
        require_open: bool = True,
        check_permission: bool = True,
    ) -> tuple[str, dict[str, Any], dict[str, Any]]:
        """Bracket complete candidate, optional action-permission, and thread acquisition."""
        actor, permission, pr_state, before, meta = self._read_context()
        self.observed_candidate = before
        if self.actor is not None and actor != self.actor:
            raise RemediationError("Actual authenticated native principal changed")
        if require_open and pr_state != "OPEN":
            raise RemediationError(f"Selected PR is not open (state={pr_state})")
        thread_state, thread_perms = self._read_thread(before)
        fingerprint = thread_fingerprint(thread_state)
        self.observed_thread = {
            "id": self.thread,
            "fingerprint": fingerprint,
            "status": thread_status_label(thread_state),
            "is_resolved": thread_state["is_resolved"],
            "is_outdated": thread_state["is_outdated"],
        }
        state_eligible = (
            thread_state["is_resolved"] is True
            if self.reopening
            else thread_state["is_resolved"] is False
        )
        if require_open and check_permission and state_eligible:
            self._require_permission(actor, permission, meta["author"], thread_perms)
        after_actor, after_perm, after_state, after, after_meta = self._read_context()
        self.observed_candidate = after
        if after_actor != actor:
            raise RemediationError("Actual authenticated native principal changed")
        if require_open and after_state != "OPEN":
            raise RemediationError(f"Selected PR is not open (state={after_state})")
        if require_open and check_permission and state_eligible:
            self._require_permission(after_actor, after_perm, after_meta["author"], thread_perms)
        if before != after:
            raise RemediationError("Native candidate changed during discussion acquisition")
        target = "github-" + digest([self.host, after["repository_id"], self.number])
        return target, after, thread_state

    def admission(self, current: tuple[str, dict[str, Any], dict[str, Any]]) -> None:
        _, observed, state = current
        if observed["fingerprint"] != self.expected_candidate:
            raise RemediationError("Full candidate fingerprint changed")
        if thread_fingerprint(state) != self.expected_thread:
            raise RemediationError("Selected thread fingerprint changed")
        if self.reopening and state["is_resolved"] is not True:
            raise RemediationError("Only a resolved native discussion can be reopened")
        if not self.reopening and state["is_resolved"] is not False:
            raise RemediationError("Only an unresolved native discussion can be resolved")

    def consumed(self, prior: dict[str, Any], request_hash: str) -> dict[str, Any]:
        if prior["request_hash"] != request_hash:
            result = self.result(
                reason="operation-conflict",
                error="Operation ID already binds another target, actor or revision",
            )
            result["original_operation"] = deepcopy(prior.get("result"))
            return result
        original = prior.get("result")
        if not isinstance(original, dict):
            original = self.result(
                status="unknown",
                reason="operation-consumed",
                error="Operation was consumed before interruption; no automatic replay",
            )
        result = deepcopy(original)
        result["reconciled"] = True
        try:
            self.snapshot(require_open=False, check_permission=False)
        except (ValueError, TypeError, KeyError, AttributeError, OSError, RuntimeError, subprocess.SubprocessError):
            pass
        result["reconciliation_observation"] = {
            "candidate": self.observed_candidate,
            "thread": self.observed_thread,
        }
        return result

    def run(self) -> dict[str, Any]:
        actor, target = self._read_identity()
        self.actor = actor
        key = self.operation + ":" + digest(self.operation_id)
        request_hash = digest([
            target, self.actor, self.operation, self.thread,
            self.expected_candidate, self.expected_thread, self.desired_resolved,
        ])
        with Ledger(target, state_dir=self.state_dir).locked() as ledger:
            prior = deepcopy(ledger.records.get(key))
        if prior is not None:
            return self.consumed(prior, request_hash)

        current = self.snapshot()
        self.admission(current)
        if current[0] != target:
            raise RemediationError("Canonical native target changed before admission")
        latest = self.snapshot()
        self.admission(latest)
        if current != latest:
            raise RemediationError("Native discussion changed immediately before dispatch")
        original_state = latest[2]
        pending = self.result(
            status="unknown",
            reason="operation-consumed",
            error="Operation consumed; write completion is not yet confirmed",
        )
        with Ledger(target, state_dir=self.state_dir).locked() as ledger:
            raced = deepcopy(ledger.records.get(key))
            if raced is None:
                self.consumed_write = True
                ledger.consume(
                    key,
                    request_hash,
                    thread_id=self.thread,
                    actor=self.actor,
                    candidate=latest[1],
                    expected_thread=self.expected_thread,
                    result=pending,
                )
        if raced is not None:
            return self.consumed(raced, request_hash)

        mutation = _UNRESOLVE_MUTATION if self.reopening else _RESOLVE_MUTATION
        mutation_field = "unresolveReviewThread" if self.reopening else "resolveReviewThread"
        try:
            payload = _graphql_request(
                self.provider,
                host=self.host,
                token=self.token,
                query=mutation,
                string_fields={"threadId": self.thread},
                runner=self.runner,
                mutation_field=mutation_field,
            )
            mutated = ((payload.get("data") or {}).get(mutation_field) or {}).get("thread")
            if (
                not isinstance(mutated, dict)
                or mutated.get("id") != self.thread
                or type(mutated.get("isResolved")) is not bool
                or mutated["isResolved"] is not self.desired_resolved
                or type(mutated.get("isOutdated")) is not bool
                or mutated["isOutdated"] is not original_state["is_outdated"]
                or str(mutated.get("path") or "") != original_state["file_path"]
                or type(mutated.get("line")) is not type(original_state["line"])
                or mutated.get("line") != original_state["line"]
                or type(mutated.get("originalLine")) is not type(original_state["original_line"])
                or mutated.get("originalLine") != original_state["original_line"]
            ):
                raise RemediationError("Native mutation response does not confirm the selected discussion")
            _, observed, after_state = self.snapshot(require_open=True, check_permission=False)
            if (
                observed != latest[1]
                or after_state["is_resolved"] is not self.desired_resolved
                or thread_content_signature(after_state) != thread_content_signature(original_state)
            ):
                raise RemediationError("Native candidate or discussion changed after dispatch")
            result = self.result(
                status="confirmed",
                reason="reopened" if self.reopening else "resolved",
            )
        except GitHubWriteRejected as exc:
            result = self.result(status="failed", reason="native-rejected", error=str(exc))
        except (
            ValueError, TypeError, KeyError, AttributeError,
            OSError, RuntimeError, subprocess.SubprocessError,
        ) as exc:
            result = self.result(status="unknown", reason="write-unconfirmed", error=str(exc))
        with Ledger(target, state_dir=self.state_dir).locked() as ledger:
            ledger.update(key, state="verified" if result["ok"] else "unknown", result=result)
        return result


def resolve(
    provider: GitHubProvider,
    repo: str,
    number: int,
    thread: str,
    *,
    operation_id: str,
    expected_candidate: str,
    expected_thread: str,
    api_base: str = "",
    token: str | None = None,
    state_dir: Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    reopening: bool = False,
) -> dict[str, Any]:
    """Refuse before dispatch, or retain an honest consumed GitHub thread operation outcome."""
    owner: GitHubResolver | None = None
    try:
        owner = GitHubResolver(
            provider,
            repo,
            number,
            thread,
            api_base=api_base,
            token=token,
            operation_id=operation_id,
            expected_candidate=expected_candidate,
            expected_thread=expected_thread,
            state_dir=state_dir,
            runner=runner,
            reopening=reopening,
        )
        return owner.run()
    except (
        ValueError, TypeError, KeyError, AttributeError,
        OSError, RuntimeError, subprocess.SubprocessError,
    ) as exc:
        if owner is not None:
            if owner.consumed_write:
                return owner.result(status="unknown", reason="write-unconfirmed", error=str(exc))
            return owner.result(reason="preflight-refused", error=str(exc))
        return outcome(
            repo,
            number,
            thread,
            operation_id,
            expected_candidate,
            expected_thread,
            provider="github",
            reason="invalid-input",
            error=str(exc),
            reopening=reopening,
        )
