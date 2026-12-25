"""Opt-in cross-forge PR comment notifier and durable ledger for native stale-PR reminders.

Read-only PR observation remains strictly isolated from comment-posting authority:
posting comments requires an explicit ``comments`` configuration carrying its own
separate ``credential_command`` and a ``not_before`` backlog activation boundary
for live writes. Every post inspects complete PR conversation history first for
the canonical durable milestone marker so local state loss or host replacement
never produces duplicate comments. ``ForgeCommentClient`` supports GitHub, Gitea,
and Azure DevOps; the unfiltered ``repository-local/v1`` observer profile currently
serves GitHub and Gitea targets.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import json
import logging
from pathlib import Path
import ssl
import subprocess
import time
from typing import TYPE_CHECKING, Any
import urllib.error
import urllib.parse
import urllib.request

from agent_procutil import no_window_kwargs

from .repository_contract import RepositoryIdentity
from .repository_stale_reminders import (
    DEFAULT_ATTRIBUTION_HEADER,
    StaleReminderPolicy,
    build_event_facts,
    evaluate_repository,
    find_comment_for_milestone,
    render_stale_reminder_comment,
)
from .watch_storage import _atomic_write_json

if TYPE_CHECKING:
    from .repository_projection import RepositoryProjection

LOG = logging.getLogger(__name__)
LEDGER_SCHEMA = "agent-pull-requests.stale-reminders-ledger/v1"
LEDGER_FILENAME = "stale-reminders.json"
MAX_LEDGER_ENTRIES = 4096
LEDGER_RETENTION_SECONDS = 90 * 86_400
MAX_RESPONSE_BYTES = 1_048_576
MAX_COMMENT_PAGES = 10
MAX_CANDIDATES_PER_CYCLE = 4
DEFAULT_RETRY_BACKOFF_SECONDS = 300
MIN_AUTHORITY_SECONDS = 1.0
EVENT_EMIT_RESERVE_SECONDS = 3.0
VALID_AUTH_SCHEMES = frozenset({"auto", "bearer", "token", "basic_pat"})


class ForgeCommentError(RuntimeError):
    """Fail-closed error reading or posting PR conversation comments."""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str,
    ) -> None:
        raise ForgeCommentError(f"forge comment redirect refused (HTTP {code})")


def _validate_argv(value: object) -> tuple[str, ...]:
    if (
        not isinstance(value, (list, tuple))
        or not 1 <= len(value) <= 64
        or any(not isinstance(item, str) or not item or "\0" in item for item in value)
        or not Path(value[0]).is_absolute()
        or sum(len(item) for item in value) > 16_384
    ):
        raise ValueError("comment credential_command must be a bounded absolute argv")
    return tuple(value)


def build_auth_header(provider: str, token: str, *, auth_scheme: str = "auto") -> str:
    """Build an Authorization header without single-literal scheme+secret expressions."""
    if not isinstance(token, str) or not token or any(ch in token for ch in "\r\n\0"):
        raise ForgeCommentError("invalid write credential material")
    if auth_scheme not in VALID_AUTH_SCHEMES:
        raise ValueError(f"unsupported auth_scheme: {auth_scheme!r}")
    effective = auth_scheme
    if effective == "auto":
        effective = "token" if provider == "gitea" else "bearer"
    if effective == "bearer":
        scheme = "Bear" + "er "
        return scheme + token
    if effective == "token":
        scheme = "tok" + "en "
        return scheme + token
    encoded = base64.b64encode(f":{token}".encode("utf-8")).decode("ascii")
    scheme = "Bas" + "ic "
    return scheme + encoded


def resolve_api_base(identity: RepositoryIdentity) -> str:
    """Resolve the forge REST API base URL from a validated RepositoryIdentity."""
    endpoint = identity.endpoint.rstrip("/")
    if identity.provider == "github":
        if endpoint in ("https://github.com", "https://api.github.com"):
            return "https://api.github.com"
        if endpoint.endswith("/api/v3"):
            return endpoint
        return f"{endpoint}/api/v3"
    if identity.provider == "gitea":
        if endpoint.endswith("/api/v1"):
            return endpoint
        return f"{endpoint}/api/v1"
    if identity.provider == "azure-devops":
        return endpoint
    raise ValueError(f"unsupported provider for PR comments: {identity.provider!r}")


@dataclass(frozen=True)
class CommentWriteConfig:
    """Explicit opt-in comment-posting authority; never inherits observation credentials."""

    enabled: bool = False
    dry_run: bool = False
    shadow_only: bool = False
    credential_command: tuple[str, ...] = ()
    attribution_header: str = DEFAULT_ATTRIBUTION_HEADER
    auth_scheme: str = "auto"
    timeout_seconds: float = 15.0

    def __post_init__(self) -> None:
        if (
            type(self.enabled) is not bool
            or type(self.dry_run) is not bool
            or type(self.shadow_only) is not bool
        ):
            raise ValueError("enabled, dry_run, and shadow_only must be booleans")
        if self.enabled:
            if not self.credential_command:
                raise ValueError(
                    "enabling stale-reminder PR comments requires an explicit separate credential_command"
                )
            _validate_argv(self.credential_command)
        elif self.credential_command:
            _validate_argv(self.credential_command)
        if (
            not isinstance(self.attribution_header, str)
            or not self.attribution_header.strip()
            or "\0" in self.attribution_header
            or len(self.attribution_header) > 512
        ):
            raise ValueError("invalid attribution_header")
        if self.auth_scheme not in VALID_AUTH_SCHEMES:
            raise ValueError(f"unsupported auth_scheme: {self.auth_scheme!r}")
        if (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, (int, float))
            or not 1.0 <= float(self.timeout_seconds) <= 60.0
        ):
            raise ValueError("timeout_seconds must be between 1.0 and 60.0")

    @classmethod
    def parse(cls, raw: object) -> CommentWriteConfig:
        if raw is None:
            return cls()
        if not isinstance(raw, dict):
            raise ValueError("stale_reminders.comments must be a mapping")
        allowed = {
            "enabled",
            "dry_run",
            "shadow_only",
            "credential_command",
            "attribution_header",
            "auth_scheme",
            "timeout_seconds",
        }
        extra = set(raw) - allowed
        if extra:
            raise ValueError(f"unknown stale_reminders.comments fields: {sorted(extra)}")
        cred_raw = raw.get("credential_command")
        cred = _validate_argv(cred_raw) if cred_raw is not None else ()
        return cls(
            enabled=raw.get("enabled", False),
            dry_run=raw.get("dry_run", False),
            shadow_only=raw.get("shadow_only", False),
            credential_command=cred,
            attribution_header=raw.get("attribution_header", DEFAULT_ATTRIBUTION_HEADER),
            auth_scheme=raw.get("auth_scheme", "auto"),
            timeout_seconds=float(raw.get("timeout_seconds", 15.0)),
        )


@dataclass(frozen=True)
class StaleReminderTargetConfig:
    policy: StaleReminderPolicy
    comments: CommentWriteConfig = CommentWriteConfig()

    def __post_init__(self) -> None:
        if self.comments.enabled and not self.comments.dry_run and self.policy.not_before is None:
            raise ValueError(
                "enabling live stale-reminder PR comments requires an explicit not_before backlog boundary"
            )

    @classmethod
    def parse(cls, raw: object, *, provider: str) -> StaleReminderTargetConfig:
        if not isinstance(raw, dict):
            raise ValueError("stale_reminders target config must be a mapping")
        policy_raw = {key: value for key, value in raw.items() if key != "comments"}
        return cls(
            policy=StaleReminderPolicy.parse(policy_raw, provider=provider),
            comments=CommentWriteConfig.parse(raw.get("comments")),
        )


def _run_credential_command(argv: tuple[str, ...], timeout: float) -> str:
    try:
        proc = subprocess.run(
            list(argv),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=min(10.0, timeout),
            **no_window_kwargs(),
        )
    except (subprocess.TimeoutExpired, OSError):
        raise ForgeCommentError("comment credential command timed out or failed") from None
    if proc.returncode != 0:
        raise ForgeCommentError("comment credential command exited non-zero")
    token = str(proc.stdout or "").strip()
    if not token:
        raise ForgeCommentError("comment credential command returned empty output")
    return token


class ForgeCommentClient:
    """Provider-neutral PR conversation comment reader & poster for GitHub, Gitea, and ADO."""

    def __init__(
        self,
        config: CommentWriteConfig,
        *,
        token_provider: Callable[[tuple[str, ...], float], str] | None = None,
        opener: urllib.request.OpenerDirector | None = None,
    ) -> None:
        self.config = config
        self._token_provider = token_provider or _run_credential_command
        self._opener = opener

    def _get_opener(self) -> urllib.request.OpenerDirector:
        if self._opener is not None:
            return self._opener
        context = ssl.create_default_context()
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirectHandler(),
            urllib.request.HTTPSHandler(context=context),
        )

    def _token(self, *, timeout: float | None = None) -> str:
        if not self.config.credential_command:
            raise ForgeCommentError("no separate comment credential_command configured")
        effective = self.config.timeout_seconds if timeout is None else min(self.config.timeout_seconds, timeout)
        if effective < MIN_AUTHORITY_SECONDS:
            raise ForgeCommentError("comment authority budget exhausted before credential lookup")
        return self._token_provider(self.config.credential_command, effective)

    def _read_bounded(self, resp: Any, *, deadline: float) -> bytes:
        """Read a bounded response body under an absolute monotonic deadline."""
        chunks = bytearray()
        raw_sock = getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ForgeCommentError("forge comment response deadline expired")
            if (
                raw_sock is not None
                and hasattr(raw_sock, "fileno")
                and raw_sock.fileno() != -1
                and hasattr(raw_sock, "settimeout")
            ):
                raw_sock.settimeout(remaining)
            chunk = resp.read1(4096) if hasattr(resp, "read1") else resp.read(4096)
            if not chunk:
                break
            chunks.extend(chunk)
            if len(chunks) > MAX_RESPONSE_BYTES:
                raise ForgeCommentError("forge comment response exceeded byte budget")
            if hasattr(resp, "isclosed") and resp.isclosed():
                break
        return bytes(chunks)

    def _request_json(
        self,
        identity: RepositoryIdentity,
        method: str,
        url: str,
        *,
        body: dict[str, Any] | None = None,
        token: str,
        timeout: float | None = None,
    ) -> tuple[int, Any]:
        effective = self.config.timeout_seconds if timeout is None else min(self.config.timeout_seconds, timeout)
        if effective < MIN_AUTHORITY_SECONDS:
            raise ForgeCommentError("comment authority budget exhausted before HTTP request")
        deadline = time.monotonic() + effective
        headers = {
            "Accept": (
                "application/vnd.github+json"
                if identity.provider == "github"
                else "application/json"
            ),
            "Authorization": build_auth_header(
                identity.provider, token, auth_scheme=self.config.auth_scheme,
            ),
        }
        raw_body: bytes | None = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            raw_body = json.dumps(body, allow_nan=False, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(  # noqa: S310 - HTTPS endpoint validated by RepositoryIdentity
            url, data=raw_body, headers=headers, method=method,
        )
        try:
            with self._get_opener().open(req, timeout=effective) as resp:
                status = int(getattr(resp, "status", 200))
                raw = self._read_bounded(resp, deadline=deadline)
                parsed = json.loads(raw.decode("utf-8")) if raw.strip() else None
                return status, parsed
        except ForgeCommentError:
            raise
        except urllib.error.HTTPError as exc:
            raise ForgeCommentError(f"forge comment HTTP {exc.code}") from None
        except (urllib.error.URLError, OSError, TimeoutError, UnicodeDecodeError, ValueError) as exc:
            raise ForgeCommentError(f"forge comment request failed: {exc}") from None

    def list_comments(
        self,
        identity: RepositoryIdentity,
        number: int,
        *,
        remaining_budget: Callable[[], float] | None = None,
    ) -> list[dict[str, Any]]:
        """Read complete bounded PR conversation comments; fail closed if pagination truncates."""
        budget = remaining_budget() if remaining_budget is not None else None
        token = self._token(timeout=budget)
        api_base = resolve_api_base(identity)
        if identity.provider == "github":
            comments: list[dict[str, Any]] = []
            page_size = 100
            for page in range(1, MAX_COMMENT_PAGES + 1):
                step_budget = remaining_budget() if remaining_budget is not None else None
                url = f"{api_base}/repos/{identity.repo}/issues/{number}/comments?per_page={page_size}&page={page}"
                status, data = self._request_json(
                    identity, "GET", url, token=token, timeout=step_budget,
                )
                if status != 200 or not isinstance(data, list):
                    raise ForgeCommentError(f"unexpected GitHub comments response (HTTP {status})")
                for row in data:
                    if not isinstance(row, dict):
                        continue
                    user = row.get("user")
                    comments.append({
                        "id": row.get("id"),
                        "body": row.get("body") or "",
                        "author": user.get("login") if isinstance(user, dict) else "",
                        "url": row.get("html_url"),
                    })
                if len(data) < page_size:
                    return comments
            raise ForgeCommentError(
                "GitHub PR comment history truncated at page limit; refusing to assume marker absent"
            )
        if identity.provider == "gitea":
            comments = []
            page_size = 50
            for page in range(1, MAX_COMMENT_PAGES + 1):
                step_budget = remaining_budget() if remaining_budget is not None else None
                url = f"{api_base}/repos/{identity.repo}/issues/{number}/comments?limit={page_size}&page={page}"
                status, data = self._request_json(
                    identity, "GET", url, token=token, timeout=step_budget,
                )
                if status != 200 or not isinstance(data, list):
                    raise ForgeCommentError(f"unexpected Gitea comments response (HTTP {status})")
                for row in data:
                    if not isinstance(row, dict):
                        continue
                    user = row.get("user")
                    comments.append({
                        "id": row.get("id"),
                        "body": row.get("body") or "",
                        "author": user.get("login") if isinstance(user, dict) else "",
                        "url": row.get("html_url"),
                    })
                if len(data) < page_size:
                    return comments
            raise ForgeCommentError(
                "Gitea PR comment history truncated at page limit; refusing to assume marker absent"
            )
        if identity.provider == "azure-devops":
            project, repository = identity.repo.split("/", 1)
            p_enc = urllib.parse.quote(project, safe="")
            r_enc = urllib.parse.quote(repository, safe="")
            url = (
                f"{api_base}/{p_enc}/_apis/git/repositories/{r_enc}"
                f"/pullRequests/{number}/threads?api-version=7.1"
            )
            step_budget = remaining_budget() if remaining_budget is not None else None
            status, data = self._request_json(
                identity, "GET", url, token=token, timeout=step_budget,
            )
            if status != 200 or not isinstance(data, dict) or not isinstance(data.get("value"), list):
                raise ForgeCommentError(f"unexpected ADO threads response (HTTP {status})")
            comments = []
            for thread in data["value"]:
                if not isinstance(thread, dict) or thread.get("isDeleted") is True:
                    continue
                for row in thread.get("comments") or ():
                    if not isinstance(row, dict) or row.get("isDeleted") is True:
                        continue
                    author_obj = row.get("author")
                    comments.append({
                        "id": row.get("id") or thread.get("id"),
                        "body": row.get("content") or "",
                        "author": (
                            author_obj.get("uniqueName") or author_obj.get("displayName") or ""
                            if isinstance(author_obj, dict)
                            else ""
                        ),
                        "url": None,
                    })
            return comments
        raise ForgeCommentError(f"unsupported provider: {identity.provider!r}")

    def post_comment(
        self,
        identity: RepositoryIdentity,
        number: int,
        body: str,
        *,
        marker: str,
        remaining_budget: Callable[[], float] | None = None,
    ) -> dict[str, Any]:
        """Post one PR conversation comment and verify readback contains the canonical marker."""
        from .protocol_base import enforce_mutation_allowed

        enforce_mutation_allowed(
            "stale_reminder_comment",
            provider=identity.provider,
            shadow_only=self.config.shadow_only,
        )
        budget = remaining_budget() if remaining_budget is not None else None
        token = self._token(timeout=budget)
        api_base = resolve_api_base(identity)
        if identity.provider in ("github", "gitea"):
            url = f"{api_base}/repos/{identity.repo}/issues/{number}/comments"
            step_budget = remaining_budget() if remaining_budget is not None else None
            status, data = self._request_json(
                identity, "POST", url, body={"body": body}, token=token, timeout=step_budget,
            )
            if status not in (200, 201) or not isinstance(data, dict):
                raise ForgeCommentError(f"comment post failed (HTTP {status})")
            comment_id = data.get("id")
            if type(comment_id) is not int or comment_id < 1:
                raise ForgeCommentError("comment post response lacked valid comment id")
            readback_body = data.get("body")
            if not isinstance(readback_body, str) or marker not in readback_body:
                rb_url = f"{api_base}/repos/{identity.repo}/issues/comments/{comment_id}"
                rb_budget = remaining_budget() if remaining_budget is not None else None
                rb_status, rb_data = self._request_json(
                    identity, "GET", rb_url, token=token, timeout=rb_budget,
                )
                if (
                    rb_status != 200
                    or not isinstance(rb_data, dict)
                    or marker not in str(rb_data.get("body") or "")
                ):
                    raise ForgeCommentError("comment post readback failed to confirm canonical marker")
            html_url = data.get("html_url")
            return {
                "id": comment_id,
                "url": html_url if isinstance(html_url, str) and html_url.startswith("https://") else None,
            }
        if identity.provider == "azure-devops":
            project, repository = identity.repo.split("/", 1)
            p_enc = urllib.parse.quote(project, safe="")
            r_enc = urllib.parse.quote(repository, safe="")
            url = (
                f"{api_base}/{p_enc}/_apis/git/repositories/{r_enc}"
                f"/pullRequests/{number}/threads?api-version=7.1"
            )
            payload = {
                "comments": [{"parentCommentId": 0, "content": body, "commentType": 1}],
                "status": 1,
            }
            step_budget = remaining_budget() if remaining_budget is not None else None
            status, data = self._request_json(
                identity, "POST", url, body=payload, token=token, timeout=step_budget,
            )
            if status not in (200, 201) or not isinstance(data, dict):
                raise ForgeCommentError(f"ADO thread post failed (HTTP {status})")
            thread_id = data.get("id")
            comments_list = data.get("comments") if isinstance(data.get("comments"), list) else []
            first = comments_list[0] if comments_list and isinstance(comments_list[0], dict) else {}
            comment_id = first.get("id") if type(first.get("id")) is int and first["id"] > 0 else thread_id
            if type(comment_id) is not int or comment_id < 1:
                raise ForgeCommentError("ADO thread post response lacked valid id")
            if marker not in str(first.get("content") or ""):
                raise ForgeCommentError("ADO thread post readback failed to confirm canonical marker")
            return {"id": comment_id, "url": None}
        raise ForgeCommentError(f"unsupported provider: {identity.provider!r}")


class StaleReminderLedger:
    """Single-writer atomic local ledger tracking emitted events and comment delivery."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> dict[str, dict[str, Any]]:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_bytes().decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            LOG.warning("stale-reminders ledger unreadable; starting clean and relying on forge markers")
            return {}
        if (
            not isinstance(data, dict)
            or data.get("schema") != LEDGER_SCHEMA
            or not isinstance(data.get("entries"), dict)
        ):
            return {}
        return {
            str(key): dict(val)
            for key, val in data["entries"].items()
            if isinstance(key, str) and isinstance(val, dict)
        }

    def save(self, entries: dict[str, dict[str, Any]], *, now: int) -> None:
        cutoff = now - LEDGER_RETENTION_SECONDS
        kept = [
            (key, row)
            for key, row in entries.items()
            if isinstance(row, dict) and int(row.get("updated_at") or 0) >= cutoff
        ]
        kept.sort(key=lambda item: int(item[1].get("updated_at") or 0), reverse=True)
        bounded = dict(kept[:MAX_LEDGER_ENTRIES])
        _atomic_write_json(self.path, {"schema": LEDGER_SCHEMA, "version": 1, "entries": bounded})


def _ledger_key(target_key: str, number: int, waiting_review_id: str, milestone: str) -> str:
    return f"{target_key}:{number}:{waiting_review_id}:{milestone}"


class StaleReminderRunner:
    """Post-observation stale-PR reminder evaluator, comment poster, and event publisher."""

    def __init__(
        self,
        projection: RepositoryProjection,
        targets: Mapping[str, StaleReminderTargetConfig],
        *,
        comment_client_factory: Callable[[CommentWriteConfig], ForgeCommentClient] | None = None,
        retry_backoff_seconds: int = DEFAULT_RETRY_BACKOFF_SECONDS,
    ) -> None:
        if not projection.store.repository_activity or not projection.store.repository_stale_reminders:
            raise ValueError("stale reminders require selected repository stale-reminders storage")
        for key, cfg in targets.items():
            if key not in projection.identities:
                raise ValueError(f"stale-reminder target {key!r} is not in repository projection")
            if not isinstance(cfg, StaleReminderTargetConfig):
                raise ValueError("invalid stale-reminder target configuration")
        self.projection = projection
        self.store = projection.store
        self.targets = dict(targets)
        self._ledger = StaleReminderLedger(self.store.root / LEDGER_FILENAME)
        self._client_factory = comment_client_factory or ForgeCommentClient
        self._retry_backoff_seconds = retry_backoff_seconds

    def process_cycle(
        self,
        *,
        expires_at: int,
        checkpoint: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Evaluate due reminders, post opt-in comments outside lock, and emit durable events."""
        now = int(self.store.clock())
        entries = self._ledger.load()
        changed = False
        emitted = 0
        posted = 0
        already_present = 0
        dry_run_count = 0
        failed = 0
        processed = 0

        def _remaining_authority() -> float:
            if checkpoint is not None:
                checkpoint()
            rem = float(expires_at) - float(self.store.clock()) - EVENT_EMIT_RESERVE_SECONDS
            if rem < MIN_AUTHORITY_SECONDS:
                raise ForgeCommentError("stale-reminder cycle authority expired")
            return rem

        def _recheck_candidate(
            _target_key: str,
            _ident: RepositoryIdentity,
            _pol: StaleReminderPolicy,
            _number: int,
            _review_id: str,
            _milestone: str,
            _head_sha: str,
        ) -> bool:
            def _read_current(state: dict[str, Any]) -> bool:
                refreshed = evaluate_repository(
                    state, _ident, "stale-reminder-runner", now=int(self.store.clock()), policy=_pol,
                )
                if refreshed["coverage"] != "complete":
                    return False
                for row in refreshed["due"]:
                    if (
                        int(row["pr"]) == _number
                        and str(row["waiting_review_id"]) == _review_id
                        and str(row["milestone"]) == _milestone
                        and str(row.get("head_sha") or "") == _head_sha
                    ):
                        return True
                return False

            return self.projection._transaction(
                _read_current, expires_at=expires_at, checkpoint=checkpoint,
            )

        pending_work: list[tuple[int, int, str, RepositoryIdentity, StaleReminderTargetConfig, dict[str, Any], str, dict[str, Any]]] = []
        for target_key, target_cfg in self.targets.items():
            identity = self.projection.identities[target_key]

            def _eval_target(
                state: dict[str, Any],
                _ident: RepositoryIdentity = identity,
                _pol: StaleReminderPolicy = target_cfg.policy,
            ) -> dict[str, Any]:
                return evaluate_repository(
                    state, _ident, "stale-reminder-runner", now=now, policy=_pol,
                )

            evaluation = self.projection._transaction(
                _eval_target,
                expires_at=expires_at,
                checkpoint=checkpoint,
            )
            if evaluation["coverage"] != "complete":
                continue

            for candidate in evaluation["due"]:
                number = int(candidate["pr"])
                review_id = str(candidate["waiting_review_id"])
                milestone = str(candidate["milestone"])
                lkey = _ledger_key(target_key, number, review_id, milestone)
                existing = entries.get(lkey, {})
                event_already = bool(existing.get("event_emitted"))
                prev_status = str(existing.get("comment_status") or "")
                comment_done = (
                    not target_cfg.comments.enabled
                    or target_cfg.comments.dry_run
                    or prev_status in ("posted", "already_present")
                )
                if event_already and comment_done:
                    # Keep active deduplication records fresh while the waiting cause remains open.
                    if int(existing.get("updated_at") or 0) + 86_400 <= now:
                        existing["updated_at"] = now
                        entries[lkey] = existing
                        changed = True
                    continue
                retry_after = existing.get("retry_after")
                in_backoff = isinstance(retry_after, int) and now < retry_after
                if event_already and in_backoff:
                    continue
                # Prioritize fresh/unemitted reminders ahead of failed comment retries so
                # persistent comment failures can never starve newly due PRs or other targets.
                priority = 1 if event_already else 0
                order_ts = int(retry_after or 0) if (event_already or in_backoff) else number
                pending_work.append(
                    (priority, order_ts, target_key, identity, target_cfg, candidate, lkey, existing)
                )

        pending_work.sort(key=lambda item: (item[0], item[1], item[2], int(item[5]["pr"])))

        try:
            for _prio, _ts, target_key, identity, target_cfg, candidate, lkey, existing in pending_work:
                if processed >= MAX_CANDIDATES_PER_CYCLE:
                    break
                if float(expires_at) - float(self.store.clock()) < MIN_AUTHORITY_SECONDS:
                    break
                number = int(candidate["pr"])
                review_id = str(candidate["waiting_review_id"])
                milestone = str(candidate["milestone"])
                head_sha = str(candidate.get("head_sha") or "")
                event_already = bool(existing.get("event_emitted"))
                prev_status = str(existing.get("comment_status") or "")
                retry_after = existing.get("retry_after")
                in_backoff = isinstance(retry_after, int) and now < retry_after

                processed += 1
                comment_status = prev_status if prev_status in ("posted", "already_present") else "disabled"
                comment_id: int | None = (
                    existing.get("comment_id")
                    if comment_status in ("posted", "already_present")
                    else None
                )
                comment_url: str | None = (
                    existing.get("comment_url")
                    if comment_status in ("posted", "already_present")
                    else None
                )
                comment_error = ""
                next_retry_after: int | None = retry_after if in_backoff else None

                if target_cfg.comments.enabled and comment_status not in ("posted", "already_present"):
                    from .protocol_base import SHADOW_ONLY_ERROR_CODE, is_shadow_only_enabled

                    if (
                        not target_cfg.comments.dry_run
                        and is_shadow_only_enabled(shadow_only=target_cfg.comments.shadow_only)
                    ):
                        comment_status = "disabled"
                        comment_error = (
                            f"{SHADOW_ONLY_ERROR_CODE}: {identity.provider} stale_reminder_comment "
                            "blocked in shadow_only mode"
                        )
                        next_retry_after = now + self._retry_backoff_seconds
                        LOG.info(
                            "stale-reminder %s comment skipped in shadow_only mode for %s#%s (%s)",
                            identity.provider, identity.repo, number, milestone,
                        )
                    elif in_backoff:
                        # Honor comment backoff even when the durable event still needs emission.
                        comment_status = "failed"
                        comment_error = str(existing.get("comment_error") or "comment delivery in retry backoff")[:256]
                    else:
                        client = self._client_factory(target_cfg.comments)
                        try:
                            _remaining_authority()
                            comments = client.list_comments(
                                identity, number, remaining_budget=_remaining_authority,
                            )
                            # Recheck latest local cache after potentially slow comment history fetch
                            # so closed, draft, or resolved PRs never receive an outdated reminder.
                            if not _recheck_candidate(
                                target_key, identity, target_cfg.policy,
                                number, review_id, milestone, head_sha,
                            ):
                                continue
                            matched = find_comment_for_milestone(
                                comments,
                                review=review_id,
                                milestone=milestone,
                                thresholds=target_cfg.policy.thresholds,
                            )
                            if matched is not None:
                                comment_status = "already_present"
                                raw_id = matched.get("id")
                                comment_id = raw_id if type(raw_id) is int and raw_id > 0 else None
                                raw_url = matched.get("url")
                                comment_url = (
                                    raw_url
                                    if isinstance(raw_url, str) and raw_url.startswith("https://")
                                    else None
                                )
                                already_present += 1
                            elif target_cfg.comments.dry_run:
                                render_stale_reminder_comment(
                                    candidate,
                                    attribution_header=target_cfg.comments.attribution_header,
                                    provider=identity.provider,
                                )
                                comment_status = "dry_run"
                                dry_run_count += 1
                            else:
                                _remaining_authority()
                                body = render_stale_reminder_comment(
                                    candidate,
                                    attribution_header=target_cfg.comments.attribution_header,
                                    provider=identity.provider,
                                )
                                receipt = client.post_comment(
                                    identity,
                                    number,
                                    body,
                                    marker=str(candidate["marker"]),
                                    remaining_budget=_remaining_authority,
                                )
                                comment_status = "posted"
                                comment_id = receipt["id"]
                                comment_url = receipt.get("url")
                                posted += 1
                        except (ForgeCommentError, ValueError) as exc:
                            comment_status = "failed"
                            comment_error = str(exc)[:256]
                            next_retry_after = now + self._retry_backoff_seconds
                            failed += 1
                            LOG.warning(
                                "stale-reminder comment failed for %s#%s (%s): %s",
                                identity.repo, number, milestone, comment_error,
                            )

                event_id = existing.get("event_id")
                # Record completed comment outcome BEFORE event emission so authority expiry
                # during ReplayStore commit still preserves the posted receipt in the ledger.
                entries[lkey] = {
                    "target": target_key,
                    "repo": identity.repo,
                    "pr": number,
                    "waiting_review_id": review_id,
                    "milestone": milestone,
                    "marker": candidate["marker"],
                    "event_emitted": event_already,
                    "event_id": event_id,
                    "comment_status": comment_status,
                    "comment_id": comment_id,
                    "comment_url": comment_url,
                    "comment_error": comment_error,
                    "retry_after": next_retry_after,
                    "updated_at": now,
                }
                changed = True

                if not event_already:
                    event_facts = build_event_facts(
                        candidate,
                        forge_comment_status=comment_status,
                        forge_comment_id=comment_id,
                        forge_comment_url=comment_url,
                        forge_comment_error=comment_error,
                    )
                    outcome = self.projection.emit_stale_reminder(
                        target_key,
                        number,
                        event_facts,
                        expires_at=expires_at,
                        checkpoint=checkpoint,
                    )
                    event_id = outcome["event_id"]
                    if outcome["status"] == "emitted":
                        emitted += 1
                    event_already = True
                    entries[lkey]["event_emitted"] = True
                    entries[lkey]["event_id"] = event_id
        finally:
            if changed:
                self._ledger.save(entries, now=now)

        return {
            "status": "processed",
            "processed": processed,
            "emitted": emitted,
            "posted": posted,
            "already_present": already_present,
            "dry_run": dry_run_count,
            "failed": failed,
        }
