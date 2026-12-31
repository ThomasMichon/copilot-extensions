"""Draft-only GitHub readiness via GraphQL markPullRequestReadyForReview."""

from __future__ import annotations

import json
import subprocess
from typing import TYPE_CHECKING, Any, Callable

from ..pr_readiness import outcome
from .base import ProviderError, run_cli
from .github_thread_resolution import normalize_github_host

if TYPE_CHECKING:
    from .github import GitHubProvider

_AUTHORITATIVE_GQL_REJECTIONS = frozenset({
    "FORBIDDEN", "NOT_FOUND", "UNPROCESSABLE", "VALIDATION_ERROR",
})

_READ_QUERY = (
    "query($owner:String!,$name:String!,$number:Int!){"
    "repository(owner:$owner,name:$name){"
    "nameWithOwner "
    "pullRequest(number:$number){id number state isDraft}}}"
)

_MARK_READY_MUTATION = (
    "mutation($pullRequestId:ID!){"
    "markPullRequestReadyForReview(input:{pullRequestId:$pullRequestId}){"
    "pullRequest{id number state isDraft}}}"
)


class _GitHubReadyRejected(ProviderError):
    """The readiness mutation was authoritatively rejected before applying."""


def _graphql_env(provider: GitHubProvider, host: str, token: str | None) -> dict[str, str]:
    env = provider._env(token, host=host)
    if token:
        env.update({
            name: token
            for name in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
        })
    return env


def _graphql(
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
                str(item.get("message") or item) if isinstance(item, dict) else str(item)
                for item in errors[:3]
            ]
            detail = "; ".join(messages)
            if mutation_field is not None:
                data = payload.get("data")
                has_result = isinstance(data, dict) and data.get(mutation_field) is not None
                types = [
                    str(item.get("type") or "").upper() if isinstance(item, dict) else ""
                    for item in errors
                ]
                if not has_result and types and all(kind in _AUTHORITATIVE_GQL_REJECTIONS for kind in types):
                    raise _GitHubReadyRejected(f"GitHub rejected {mutation_field}: {detail}")
            raise ProviderError(f"GitHub readiness GraphQL error: {detail}")
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
        raise ProviderError(f"gh api graphql failed: {detail}")
    if not isinstance(payload, dict):
        raise ProviderError("Unexpected GitHub readiness GraphQL payload")
    return payload


def _validate_pull(
    pull: Any,
    *,
    number: int,
    expected_id: str | None = None,
) -> dict[str, Any]:
    if not isinstance(pull, dict):
        raise ProviderError("Malformed GitHub readiness PR evidence")
    pr_id = pull.get("id")
    if not isinstance(pr_id, str) or not pr_id.strip():
        raise ProviderError("GitHub readiness evidence lacks native PR node ID")
    if expected_id is not None and pr_id != expected_id:
        raise ProviderError("GitHub readiness evidence differs from the selected PR node ID")
    if type(pull.get("number")) is not int or pull["number"] != number:
        raise ProviderError("GitHub readiness evidence differs from the selected PR number")
    state = pull.get("state")
    if not isinstance(state, str) or state.upper() != "OPEN":
        raise ProviderError("GitHub readiness requires a confirmed open PR")
    if type(pull.get("isDraft")) is not bool:
        raise ProviderError("GitHub readiness requires boolean native draft evidence")
    return pull


def ready(
    provider: GitHubProvider,
    repo: str,
    number: int,
    *,
    api_base: str = "",
    token: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """Refuse incomplete preflight; preserve uncertainty after the single write."""
    def result(status: str, error: str = "") -> dict[str, Any]:
        return outcome(repo, number, provider=provider.name, status=status, error=error)

    failures = (ProviderError, RuntimeError, OSError, ValueError, TypeError, subprocess.SubprocessError)
    try:
        if type(number) is not int or number < 1:
            raise ValueError("GitHub readiness needs a positive PR number")
        owner, name = provider._split_owner_name(repo)
        host = normalize_github_host(provider, api_base)

        def read_pull(*, expected_id: str | None = None) -> dict[str, Any]:
            payload = _graphql(
                provider,
                host=host,
                token=token,
                query=_READ_QUERY,
                string_fields={"owner": owner, "name": name},
                int_fields={"number": number},
                runner=runner,
            )
            data = payload.get("data")
            repository = data.get("repository") if isinstance(data, dict) else None
            if not isinstance(repository, dict):
                raise ProviderError("GitHub readiness repository evidence is unavailable")
            slug = repository.get("nameWithOwner")
            if not isinstance(slug, str) or slug.casefold() != repo.strip().casefold():
                raise ProviderError("GitHub readiness evidence differs from the selected repository")
            return _validate_pull(repository.get("pullRequest"), number=number, expected_id=expected_id)

        before = read_pull()
        if not before["isDraft"]:
            return result("not-attempted", "PR is already ready; no draft transition was attempted")
        pr_id = str(before["id"])
    except failures as exc:
        return result("not-attempted", str(exc))

    try:
        payload = _graphql(
            provider,
            host=host,
            token=token,
            query=_MARK_READY_MUTATION,
            string_fields={"pullRequestId": pr_id},
            runner=runner,
            mutation_field="markPullRequestReadyForReview",
        )
        data = payload.get("data")
        mutation_obj = data.get("markPullRequestReadyForReview") if isinstance(data, dict) else None
        mutated = mutation_obj.get("pullRequest") if isinstance(mutation_obj, dict) else None
        _validate_pull(mutated, number=number, expected_id=pr_id)
        after = read_pull(expected_id=pr_id)
        if after["isDraft"]:
            return result("failed", "PR remains draft after readiness write; inspect this PR before retrying")
        return result("confirmed")
    except _GitHubReadyRejected as exc:
        return result("failed", f"{exc}; inspect this PR")
    except failures as exc:
        return result("unknown", f"{exc}; reconcile this PR before retrying readiness")
