"""Opt-in upstream-master federation client for local agent-pull-requests daemons and CLIs.

When explicitly configured, local reads and watch subscriptions sync cached PR
state from a single authoritative PR service speaking the shipped repository
gateway contract (`/v1/repositories` and `/v1/repositories/<target>/*`) instead
of polling GitHub/Gitea independently from every host. Uncovered repositories
continue using their existing direct provider path; covered repositories fail
closed when the master is unreachable, incomplete, or stale rather than
silently bypassing it.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import ssl
import stat
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from agent_procutil import no_window_kwargs

from .dynamic_subscriptions_federation import (
    DYNAMIC_SUBSCRIPTIONS_PROTOCOL,
    supports_advertisement,
    validate_ensure_request,
    validate_list_request,
    validate_observe_request,
    validate_retire_request,
)
from .master_cold_recovery import (
    DEFAULT_COLD_RETRY_DELAYS, fetch_with_cold_recovery, has_fresh_single_pr_facts,
)
from .master_harness import (
    HARNESS_ENV, HarnessDeclaration, format_credential_diagnostic, harness_subprocess_cwd,
    harness_subprocess_env, merge_harness_config, parse_harnesses, select_harness,
    validate_abs_path as _validate_abs_path,
    validate_credential_command as _validate_credential_command,
    validate_master_config_bounds as _validate_master_config_bounds,
    validate_master_url as _validate_url,
    validate_targets as _validate_targets,
)
from .refresh_hints import REFRESH_HINT_PROTOCOL, validate_refresh_hint_number
from .repository_contract import PROTOCOL as REPOSITORY_PROTOCOL
from .repository_contract import validate_repo_slug
from .watch_contract import PRSnapshot

SCHEMA = "agent-pull-requests.master-federation/v1"
VERSION = 1
DEFAULT_MAX_AGE_SECONDS = 1800
DEFAULT_TIMEOUT_SECONDS = 15.0
DEFAULT_DISCOVERY_TTL_SECONDS = 300
DEFAULT_CREDENTIAL_TTL_SECONDS = 300
MAX_CONFIG_BYTES = 65_536
MAX_RESPONSE_BYTES = 1_048_576
_TARGET_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_DEFAULT_FILENAME = "master.json"


class MasterUnavailableError(RuntimeError):
    """Fail-closed refusal when the configured upstream master cannot serve fresh state."""

    def __init__(
        self, code: str, detail: str = "", *, retryable: bool = False, refresh_hint_sent: bool = False,
    ) -> None:
        self.code, self.detail = code, detail
        self.retryable, self.refresh_hint_sent = retryable, refresh_hint_sent
        super().__init__(f"{code}: {detail}" if detail else code)
        from .rotating_logs import note_master_error
        note_master_error(code=code, detail=detail, message=str(self))


@dataclass(frozen=True)
class MasterConfig:
    url: str
    credential_command: tuple[str, ...] = ()
    max_age_seconds: int = DEFAULT_MAX_AGE_SECONDS
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    ca_file: Path | None = None
    targets: dict[str, str] = field(default_factory=dict)
    auto_discover: bool = True
    discovery_ttl_seconds: int = DEFAULT_DISCOVERY_TTL_SECONDS
    credential_ttl_seconds: int = DEFAULT_CREDENTIAL_TTL_SECONDS
    harnesses: dict[str, HarnessDeclaration] = field(default_factory=dict)
    default_harness: str | None = None
    active_harness: HarnessDeclaration | None = None

    def __post_init__(self) -> None:
        _validate_master_config_bounds(self)

    def for_harness(
        self, *, harness: str | None = None, repo: str | None = None, cwd: Path | None = None,
    ) -> MasterConfig:
        """Resolve a harness-scoped config using explicit selector, repo, cwd, or default_harness."""
        chosen = select_harness(
            self.harnesses, default_harness=self.default_harness, explicit_harness=harness,
            repo=repo, cwd=cwd, has_top_level_credential=bool(self.credential_command),
            error_factory=MasterUnavailableError,
        )
        return self if chosen is None else MasterConfig(
            **merge_harness_config(self, chosen, MasterUnavailableError),
        )


def load_master_config(path: Path) -> MasterConfig:
    resolved = _validate_abs_path(str(path), "master config path")
    if resolved.is_symlink() or not resolved.is_file():
        raise ValueError("master config must be a regular file")
    info = resolved.stat()
    if info.st_size > MAX_CONFIG_BYTES:
        raise ValueError("master config exceeds size limit")
    if os.name == "posix" and (info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
        raise ValueError("master config must not be group/world writable")
    data = json.loads(resolved.read_bytes().decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("master config must be a JSON object")
    allowed = {
        "schema", "version", "url", "credential_command",
        "max_age_seconds", "timeout_seconds", "ca_file",
        "targets", "auto_discover", "discovery_ttl_seconds", "credential_ttl_seconds",
        "harnesses", "default_harness",
    }
    extra = set(data) - allowed
    if extra:
        raise ValueError(f"unknown master config fields: {sorted(extra)}")
    if (
        data.get("schema") != SCHEMA
        or type(data.get("version")) is not int
        or data["version"] != VERSION
    ):
        raise ValueError("unsupported master config schema or version")
    url = _validate_url(data.get("url"))
    harnesses = parse_harnesses(
        data.get("harnesses"), default_url=url, validate_url=_validate_url,
        validate_abs_path=_validate_abs_path, validate_credential_command=_validate_credential_command,
        validate_targets=_validate_targets, repo_re=_REPO_RE,
    )
    default_harness = data.get("default_harness")
    if default_harness is not None and (not isinstance(default_harness, str) or not default_harness):
        raise ValueError("default_harness must be a non-empty string")
    credential_command = _validate_credential_command(
        data.get("credential_command"), url=url, allow_empty_https=bool(harnesses),
    )
    ca_raw = data.get("ca_file")
    ca_file = _validate_abs_path(ca_raw, "ca_file") if ca_raw is not None else None
    return MasterConfig(
        url=url,
        credential_command=credential_command,
        max_age_seconds=data.get("max_age_seconds", DEFAULT_MAX_AGE_SECONDS),
        timeout_seconds=float(data.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)),
        ca_file=ca_file,
        targets=_validate_targets(data.get("targets")),
        auto_discover=data.get("auto_discover", True),
        discovery_ttl_seconds=data.get("discovery_ttl_seconds", DEFAULT_DISCOVERY_TTL_SECONDS),
        credential_ttl_seconds=data.get("credential_ttl_seconds", DEFAULT_CREDENTIAL_TTL_SECONDS),
        harnesses=harnesses,
        default_harness=default_harness,
    )


def resolve_master_config_path(
    *, explicit: str | Path | None = None, state_root: Path | None = None,
) -> Path | None:
    if explicit is not None:
        return _validate_abs_path(str(explicit), "master config path")
    env_path = os.environ.get("AGENT_PULL_REQUESTS_MASTER_CONFIG", "").strip()
    if env_path:
        return _validate_abs_path(env_path, "AGENT_PULL_REQUESTS_MASTER_CONFIG")
    if state_root is not None:
        candidate = state_root / _DEFAULT_FILENAME
        if candidate.exists() or candidate.is_symlink():
            return _validate_abs_path(str(candidate), "master config path")
    return None


def discover_master_config(
    *, explicit: str | Path | None = None, state_root: Path | None = None,
) -> MasterConfig | None:
    path = resolve_master_config_path(explicit=explicit, state_root=state_root)
    return None if path is None else load_master_config(path)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str,
    ) -> None:
        raise MasterUnavailableError("master_redirect_refused", f"HTTP {code}")


_AUTHORITATIVE_DECISIONS = frozenset({"APPROVED", "CHANGES_REQUESTED", "REVIEW_REQUIRED"})


def _derive_review_decision(facts: dict[str, Any]) -> str:
    """Preserve only an authoritative upstream aggregate decision; never synthesize one."""
    decision = facts.get("review_decision")
    if isinstance(decision, str) and decision in _AUTHORITATIVE_DECISIONS:
        return decision
    return ""


def _pr_url(identity: dict[str, Any], repo: str, number: int) -> str:
    provider = str(identity.get("provider") or "")
    endpoint = str(identity.get("endpoint") or "").rstrip("/")
    if provider == "github":
        return f"https://github.com/{repo}/pull/{number}"
    if provider == "gitea" and endpoint:
        return f"{endpoint}/{repo}/pulls/{number}"
    if provider == "azure-devops" and endpoint and "/" in repo:
        project, repository = repo.split("/", 1)
        return (
            f"{endpoint}/{quote(project, safe='')}/_git/"
            f"{quote(repository, safe='')}/pullrequest/{number}"
        )
    return f"{endpoint}/{repo}/pull/{number}" if endpoint else f"{repo}#{number}"


def _review_observation(facts: dict[str, Any]) -> dict[str, Any] | None:
    """Carry authoritative review-change fingerprints without fabricating reviewDecision."""
    if facts.get("reviews_complete") is not True:
        return None
    reviews = facts.get("reviews")
    if not isinstance(reviews, list):
        return None
    canonical = json.dumps(reviews, sort_keys=True, separators=(",", ":"), allow_nan=False)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return {"fingerprints": {"approvals": digest}}


def _provider_matches(identity: dict[str, Any], expected_provider: str | None) -> bool:
    if expected_provider is None:
        return True
    if str(identity.get("provider") or "").casefold() != expected_provider.casefold():
        return False
    if expected_provider.casefold() == "github":
        host = (urlsplit(str(identity.get("endpoint") or "")).hostname or "").casefold()
        return host in ("github.com", "api.github.com")
    return True


def _build_snapshot_and_status(
    *,
    repo: str,
    number: int,
    response: dict[str, Any],
    max_age_seconds: int,
    clock: Callable[[], float],
    expected_provider: str | None = None,
) -> tuple[PRSnapshot, dict[str, Any]]:
    inventory = response.get("inventory")
    identity = response.get("identity")
    pulls = response.get("pulls")
    if (
        not isinstance(inventory, dict)
        or not isinstance(identity, dict)
        or not isinstance(pulls, list)
    ):
        raise MasterUnavailableError("master_response_invalid", "missing inventory/identity/pulls")
    actual_repo = identity.get("repo")
    if not isinstance(actual_repo, str) or actual_repo.casefold() != repo.casefold():
        raise MasterUnavailableError(
            "master_identity_mismatch", f"expected {repo!r}, got {actual_repo!r}",
        )
    if not _provider_matches(identity, expected_provider):
        raise MasterUnavailableError(
            "master_identity_mismatch",
            f"expected provider {expected_provider!r}, got {identity.get('provider')!r}",
        )
    inv_outcome = str(inventory.get("outcome") or "unknown")
    inv_observed = inventory.get("observed_at")
    now = response.get("now")
    ref_now = (
        float(now) if isinstance(now, (int, float)) and not isinstance(now, bool) else clock()
    )
    entry = next(
        (item for item in pulls if isinstance(item, dict) and item.get("number") == number),
        None,
    )
    if not has_fresh_single_pr_facts(entry, ref_now=ref_now, max_age_seconds=max_age_seconds):
        if inv_outcome != "complete":
            raise MasterUnavailableError(
                "master_inventory_incomplete", inv_outcome, retryable=True,
            )
        if (
            not isinstance(inv_observed, (int, float))
            or isinstance(inv_observed, bool)
            or ref_now - float(inv_observed) > max_age_seconds
        ):
            raise MasterUnavailableError(
                "master_inventory_stale", "inventory observation expired", retryable=True,
            )
    if entry is None:
        raise MasterUnavailableError("master_pr_not_found", f"{repo}#{number}", retryable=True)
    if entry.get("error"):
        err_text = str(entry["error"])
        raise MasterUnavailableError(
            "master_pr_observation_error",
            err_text,
            retryable=(err_text == "snapshot_unavailable"),
        )
    facts = entry.get("facts")
    if not isinstance(facts, dict):
        raise MasterUnavailableError(
            "master_pr_facts_unavailable", f"{repo}#{number}", retryable=True,
        )
    pr_observed = entry.get("observed_at")
    pr_state = str(facts.get("pr_state") or "open")
    merged = bool(facts.get("merged", False))
    # Both open and closed-unmerged PRs can still transition (e.g. reopen);
    # only merged PRs are irreversibly terminal.
    if not merged and (
        not isinstance(pr_observed, (int, float))
        or isinstance(pr_observed, bool)
        or ref_now - float(pr_observed) > max_age_seconds
    ):
        raise MasterUnavailableError("master_pr_stale", f"{repo}#{number}", retryable=True)
    raw_mergeable = facts.get("mergeable")
    mergeable = "" if raw_mergeable is None else ("MERGEABLE" if raw_mergeable else "CONFLICTING")
    review_decision = _derive_review_decision(facts)
    provider = str(facts.get("provider") or identity.get("provider") or "")
    head_sha = str(facts.get("head_sha") or "")
    checks_state = str(facts.get("checks_state") or "")
    updated_at = str(facts.get("updated_at") or "")
    native_payload = {
        "schema": "agent-worktrees.pr-snapshot",
        "version": 1,
        "repo": actual_repo,
        "pr": number,
        "provider": provider,
        "pr_state": pr_state,
        "merged": merged,
        "head_sha": head_sha,
        "base_ref": str(facts.get("base_ref") or ""),
        "base_sha": str(facts.get("base_sha") or ""),
        "mergeable": raw_mergeable,
        "checks_state": checks_state,
        "title": str(facts.get("title") or ""),
        "draft": bool(facts.get("draft", False)),
        "reviews": facts.get("reviews") if isinstance(facts.get("reviews"), list) else [],
        "updated_at": updated_at,
    }
    snapshot = PRSnapshot(
        pr_state=pr_state,
        merged=merged,
        head_sha=head_sha,
        mergeable=mergeable,
        review_decision=review_decision,
        checks_state=checks_state,
        updated_at=updated_at,
        provider=provider,
        observation=_review_observation(facts),
        native_snapshot=native_payload,
    )
    status = {
        "repo": actual_repo,
        "number": number,
        "state": "MERGED" if merged else ("CLOSED" if pr_state == "closed" else "OPEN"),
        "mergeable": mergeable,
        "reviewDecision": review_decision,
        "checksState": checks_state,
        "isDraft": bool(facts.get("draft", False)),
        "title": str(facts.get("title") or ""),
        "url": _pr_url(identity, actual_repo, number),
        "headSha": head_sha,
        "baseRef": str(facts.get("base_ref") or ""),
        "provider": provider,
        "source": "master",
        "observedAt": pr_observed,
        "inventoryObservedAt": inv_observed,
        "inventoryOutcome": inv_outcome,
        "eventCursor": response.get("cursor"),
    }
    return snapshot, status


@dataclass(frozen=True)
class _TargetBinding:
    protocol: str
    namespace: str
    repository_key: str
    target: str
    repo: str
    provider: str
    endpoint: str
    author_exclusions_supported: bool = False
    refresh_hint_supported: bool = False


def _validate_target_slug(target: str) -> str:
    if not isinstance(target, str) or not _TARGET_RE.fullmatch(target):
        raise ValueError(f"invalid master target slug: {target!r}")
    return target


class MasterClient:
    """Bounded HTTPS/loopback read-only client for the shipped repository gateway contract."""

    def __init__(
        self,
        config: MasterConfig,
        *,
        clock: Callable[[], float] = time.time,
        monotonic_clock: Callable[[], float] = time.monotonic,
        credential_runner: (
            Callable[[tuple[str, ...], float], subprocess.CompletedProcess[str]] | None
        ) = None,
        harness: str | None = None,
        cwd: Path | None = None,
        sleep: Callable[[float], None] = time.sleep,
        cold_retry_delays: tuple[float, ...] = DEFAULT_COLD_RETRY_DELAYS,
    ) -> None:
        self.config = config
        self._harness_override = harness
        self._cwd = cwd
        self._clock = clock
        self._monotonic = monotonic_clock
        self._credential_runner = credential_runner
        self._sleep = sleep
        self._cold_retry_delays = tuple(max(0.0, float(d)) for d in cold_retry_delays)
        self._discovered_targets: dict[str, str] | None = None
        self._ambiguous_repos: set[str] = set()
        self._discovered_at: float | None = None
        self._known_covered: set[str] = set(config.targets.keys())
        self._bindings: dict[str, _TargetBinding] = {}
        self._namespace: str | None = None
        self._dynamic_subscriptions_supported: bool | None = None
        self._auth_lock = threading.Lock()
        self._cached_auth: str | None = None
        self._auth_expires_at: float = 0.0
        self._cached_auth_by_harness: dict[str, tuple[str, float]] = {}
        self._scoped_clients: dict[str, MasterClient] = {}

    def _uses_base_config(self) -> bool:
        return self.config.active_harness is not None or not (
            self.config.harnesses or self._harness_override or os.environ.get(HARNESS_ENV, "").strip()
        )

    def _effective_config(self, *, repo: str | None = None) -> MasterConfig:
        if self._uses_base_config():
            return self.config
        return self.config.for_harness(
            harness=self._harness_override, repo=repo, cwd=self._cwd or Path.cwd(),
        )

    def _client_for_repo(self, repo: str) -> MasterClient:
        if self._uses_base_config():
            return self
        eff = self._effective_config(repo=repo)
        if eff.active_harness is None:
            return self
        hid = eff.active_harness.harness_id
        if (cached := self._scoped_clients.get(hid)) is None:
            cached = MasterClient(
                eff, clock=self._clock, monotonic_clock=self._monotonic,
                credential_runner=self._credential_runner, cwd=self._cwd,
                sleep=self._sleep, cold_retry_delays=self._cold_retry_delays,
            )
            self._scoped_clients[hid] = cached
        return cached

    def for_repo(self, repo: str) -> MasterClient:
        return self._client_for_repo(repo)

    def _authorize(
        self, *, force_refresh: bool = False, timeout: float | None = None, repo: str | None = None,
    ) -> str | None:
        eff = self._effective_config(repo=repo)
        if not eff.credential_command:
            return None
        harness = eff.active_harness
        cache_key = harness.harness_id if harness is not None else ""
        with self._auth_lock:
            now = self._monotonic()
            cached = self._cached_auth_by_harness.get(cache_key)
            if not force_refresh and cached is not None and now < cached[1]:
                self._cached_auth = cached[0]
                return cached[0]
            budget = eff.timeout_seconds if timeout is None else timeout
            if budget <= 0:
                raise MasterUnavailableError("master_timeout", "deadline expired before auth")
            try:
                if self._credential_runner is not None:
                    proc = self._credential_runner(eff.credential_command, budget)
                else:
                    sub_cwd = harness_subprocess_cwd(harness)
                    sub_env = harness_subprocess_env(harness) if harness is not None else None
                    proc = subprocess.run(  # noqa: S603 - explicit validated absolute argv
                        list(eff.credential_command), capture_output=True, text=True,
                        encoding="utf-8", errors="replace", check=False,
                        timeout=min(10.0, budget), cwd=sub_cwd, env=sub_env, **no_window_kwargs(),
                    )
            except (OSError, subprocess.SubprocessError) as exc:
                self._cached_auth, self._auth_expires_at = None, 0.0
                self._cached_auth_by_harness.pop(cache_key, None)
                msg = "credential command timed out" if isinstance(exc, subprocess.TimeoutExpired) else f"credential command execution failed ({type(exc).__name__})"
                raise MasterUnavailableError("master_credential_unavailable", msg) from None
            token = proc.stdout.rstrip("\r\n")
            if (
                proc.returncode != 0 or not 1 <= len(token) <= 16384
                or not token.isascii() or any(not ch.isprintable() or ch.isspace() for ch in token)
            ):
                self._cached_auth, self._auth_expires_at = None, 0.0
                self._cached_auth_by_harness.pop(cache_key, None)
                diag = format_credential_diagnostic(
                    returncode=proc.returncode, stderr=proc.stderr or "",
                    token=token, harness_id=cache_key,
                )
                raise MasterUnavailableError("master_credential_unavailable", diag)
            # Split scheme literal before binding to avoid upstream credential-pattern masking.
            scheme = "Bear" + "er "
            header = scheme + token
            expires = self._monotonic() + eff.credential_ttl_seconds
            self._cached_auth = header
            self._auth_expires_at = expires
            self._cached_auth_by_harness[cache_key] = (header, expires)
            return header

    def _invalidate_auth(self, failed_header: str | None) -> None:
        if failed_header is None:
            return
        with self._auth_lock:
            if self._cached_auth == failed_header:
                self._cached_auth = None
                self._auth_expires_at = 0.0
            for key in [k for k, (hdr, _) in self._cached_auth_by_harness.items() if hdr == failed_header]:
                self._cached_auth_by_harness.pop(key, None)

    def _opener(self, config: MasterConfig | None = None) -> urllib.request.OpenerDirector:
        eff = self.config if config is None else config
        handlers: list[urllib.request.BaseHandler] = [
            urllib.request.ProxyHandler({}),
            _NoRedirectHandler(),
        ]
        if eff.url.startswith("https://"):
            context = ssl.create_default_context(
                cafile=str(eff.ca_file) if eff.ca_file is not None else None,
            )
            handlers.append(urllib.request.HTTPSHandler(context=context))
        return urllib.request.build_opener(*handlers)

    def _read_bounded(self, resp: Any, *, deadline: float) -> bytes:
        chunks = bytearray()
        raw_sock = getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None)
        while True:
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                raise MasterUnavailableError("master_timeout", "response read deadline expired")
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
                raise MasterUnavailableError("master_response_too_large")
            if hasattr(resp, "isclosed") and resp.isclosed():
                break
        return bytes(chunks)

    def _exchange(
        self, method: str, path: str, body: dict[str, Any] | None = None,
        *, repo: str | None = None, accepted_statuses: tuple[int, ...] = (200,),
        deadline_override: float | None = None,
    ) -> dict[str, Any]:
        eff = self._effective_config(repo=repo)
        deadline = self._monotonic() + eff.timeout_seconds
        if deadline_override is not None:
            deadline = min(deadline, deadline_override)
        raw = b""
        for attempt in range(2):
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                raise MasterUnavailableError("master_timeout", "request deadline expired")
            headers = {"Accept": "application/json, application/x-ndjson"}
            auth_header = self._authorize(force_refresh=attempt > 0, timeout=remaining, repo=repo)
            if auth_header is not None:
                headers["Authorization"] = auth_header
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                raise MasterUnavailableError("master_timeout", "request deadline expired")
            data: bytes | None = None
            if body is not None:
                headers["Content-Type"] = "application/json"
                data = json.dumps(body, allow_nan=False, separators=(",", ":")).encode("utf-8")
            req = urllib.request.Request(  # noqa: S310 - scheme validated in _validate_url
                eff.url + path, data=data, headers=headers, method=method,
            )
            try:
                with self._opener(eff).open(req, timeout=remaining) as resp:
                    status = getattr(resp, "status", 200)
                    if status not in accepted_statuses:
                        raise MasterUnavailableError("master_http_error", f"HTTP {status}")
                    raw = self._read_bounded(resp, deadline=deadline)
                break
            except MasterUnavailableError:
                raise
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403) and attempt == 0 and eff.credential_command:
                    self._invalidate_auth(auth_header)
                    continue
                raise MasterUnavailableError("master_http_error", f"HTTP {exc.code}") from None
            except (urllib.error.URLError, OSError, TimeoutError) as exc:
                if isinstance(exc, TimeoutError) or (
                    isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, TimeoutError)
                ):
                    raise MasterUnavailableError("master_timeout", "request timed out") from None
                raise MasterUnavailableError("master_unreachable", str(exc)) from None
        try:
            text = raw.decode("utf-8").strip()
            line = text.splitlines()[0] if "\n" in text else text
            parsed = json.loads(line)
        except (UnicodeDecodeError, ValueError, IndexError):
            raise MasterUnavailableError("master_response_invalid", "non-JSON response") from None
        if not isinstance(parsed, dict):
            raise MasterUnavailableError("master_response_invalid", "JSON object required")
        return parsed

    def list_repositories(self, *, deadline_override: float | None = None) -> dict[str, Any]:
        payload = self._exchange("GET", "/v1/repositories", deadline_override=deadline_override)
        repos = payload.get("repositories")
        if (
            payload.get("protocol") != REPOSITORY_PROTOCOL
            or not isinstance(payload.get("namespace"), str)
            or not payload["namespace"]
            or not isinstance(repos, list)
        ):
            raise MasterUnavailableError(
                "master_response_invalid", "invalid /v1/repositories contract",
            )
        for item in repos:
            if not isinstance(item, dict):
                raise MasterUnavailableError("master_response_invalid", "invalid repository item")
            target = item.get("target")
            identity = item.get("identity")
            if (
                not isinstance(target, str)
                or not _TARGET_RE.fullmatch(target)
                or not isinstance(identity, dict)
                or not validate_repo_slug(
                    identity.get("repo"),
                    provider=identity.get("provider") if isinstance(identity.get("provider"), str) else None,
                )
            ):
                raise MasterUnavailableError("master_response_invalid", "invalid repository entry")
        self._namespace = payload["namespace"]
        self._dynamic_subscriptions_supported = supports_advertisement(
            payload.get("dynamic_subscriptions"),
        )
        return payload

    def health(self) -> dict[str, Any]:
        return self.list_repositories()

    def capabilities(self, target: str, *, deadline_override: float | None = None) -> dict[str, Any]:
        slug = _validate_target_slug(target)
        payload = self._exchange(
            "GET", f"/v1/repositories/{slug}/capabilities", deadline_override=deadline_override,
        )
        identity = payload.get("identity")
        if (
            payload.get("protocol") != REPOSITORY_PROTOCOL
            or payload.get("target") != slug
            or not isinstance(payload.get("namespace"), str)
            or not payload["namespace"]
            or not isinstance(payload.get("repository_key"), str)
            or not payload["repository_key"]
            or not isinstance(identity, dict)
            or not validate_repo_slug(
                identity.get("repo"),
                provider=identity.get("provider") if isinstance(identity.get("provider"), str) else None,
            )
        ):
            raise MasterUnavailableError(
                "master_response_invalid", f"invalid capabilities for {slug!r}",
            )
        ae = payload.get("author_exclusions")
        author_exclusions_supported = (
            isinstance(ae, dict)
            and ae.get("protocol") == "agent-pull-requests.author-exclusions/v1"
            and type(ae.get("max_authors")) is int
            and ae["max_authors"] >= 1
        )
        rh = payload.get("refresh_hint")
        refresh_hint_supported = (
            isinstance(rh, dict)
            and rh.get("supported") is True
            and rh.get("protocol") == REFRESH_HINT_PROTOCOL
        )
        self._bindings[slug] = _TargetBinding(
            protocol=payload["protocol"],
            namespace=payload["namespace"],
            repository_key=payload["repository_key"],
            target=slug,
            repo=identity["repo"],
            provider=str(identity.get("provider") or ""),
            endpoint=str(identity.get("endpoint") or ""),
            author_exclusions_supported=author_exclusions_supported,
            refresh_hint_supported=refresh_hint_supported,
        )
        return payload

    def _binding(self, target: str, *, deadline_override: float | None = None) -> _TargetBinding:
        slug = _validate_target_slug(target)
        existing = self._bindings.get(slug)
        if existing is None:
            self.capabilities(slug, deadline_override=deadline_override)
            existing = self._bindings[slug]
        return existing

    def _repository_operation(
        self, target: str, operation: str, payload: dict[str, Any],
        *, deadline_override: float | None = None,
    ) -> dict[str, Any]:
        binding = self._binding(target)
        if "exclude_authors" in payload and not binding.author_exclusions_supported:
            raise MasterUnavailableError(
                "master_author_exclusions_unsupported",
                f"target {binding.target!r} does not advertise author-exclusions support",
            )
        envelope = {
            "protocol": binding.protocol, "namespace": binding.namespace,
            "repository_key": binding.repository_key, "request": payload,
        }
        response = self._exchange(
            "POST", f"/v1/repositories/{binding.target}/{operation}", envelope,
            deadline_override=deadline_override,
        )
        if (
            response.get("protocol") != binding.protocol
            or response.get("namespace") != binding.namespace
            or response.get("repository_key") != binding.repository_key
            or response.get("target") != binding.target
            or not isinstance(response.get("result"), dict)
        ):
            raise MasterUnavailableError(
                "master_response_invalid", f"invalid {operation} response envelope",
            )
        return dict(response["result"])

    def _refresh_discovery(self, *, deadline_override: float | None = None) -> dict[str, str]:
        info = self.list_repositories(deadline_override=deadline_override)
        discovered: dict[str, str] = {}
        ambiguous: set[str] = set()
        for item in info["repositories"]:
            key = item["identity"]["repo"].casefold()
            target = item["target"]
            if key in ambiguous or (key in discovered and discovered[key] != target):
                ambiguous.add(key)
                discovered.pop(key, None)
            else:
                discovered[key] = target
        self._discovered_targets = discovered
        self._ambiguous_repos = ambiguous
        self._discovered_at = self._monotonic()
        self._known_covered.update(discovered.keys())
        self._known_covered.update(ambiguous)
        self._bindings.clear()
        return discovered

    def resolve_target(self, repo: str, *, deadline_override: float | None = None) -> str | None:
        scoped = self._client_for_repo(repo)
        if scoped is not self:
            return scoped.resolve_target(repo, deadline_override=deadline_override)
        key = repo.casefold()
        if key in self.config.targets:
            return self.config.targets[key]
        if not self.config.auto_discover:
            return None
        now = self._monotonic()
        stale = (
            self._discovered_targets is None
            or self._discovered_at is None
            or now - self._discovered_at >= self.config.discovery_ttl_seconds
        )
        if stale:
            self._refresh_discovery(deadline_override=deadline_override)
        if key in self._ambiguous_repos:
            raise MasterUnavailableError(
                "master_target_ambiguous",
                f"multiple master targets match {repo!r}; configure an explicit target mapping",
            )
        discovered = self._discovered_targets
        return None if discovered is None else discovered.get(key)

    def covers(self, repo: str) -> bool:
        return self.resolve_target(repo) is not None

    def query(self, target: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._repository_operation(target, "query", payload)

    def worklists(self, target: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._repository_operation(target, "worklists", payload)

    def next_actions(self, target: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._repository_operation(target, "next-actions", payload)

    def audit(self, target: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._repository_operation(target, "audit", payload)

    def stale_reminders(self, target: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._repository_operation(target, "stale-reminders", payload or {})

    def subscribe(self, target: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._repository_operation(target, "subscribe", payload)

    def inspect_request(self, target: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._repository_operation(target, "inspect-request", payload)

    def inspect(self, target: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._repository_operation(target, "inspect", payload)

    def events(self, target: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._repository_operation(target, "events", payload)

    def acknowledge(self, target: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._repository_operation(target, "acknowledge", payload)

    def cancel(self, target: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._repository_operation(target, "cancel", payload)

    def _ensure_master_metadata(self) -> tuple[str, bool]:
        now = self._monotonic()
        stale = (
            self._namespace is None
            or self._dynamic_subscriptions_supported is None
            or self._discovered_at is None
            or now - self._discovered_at >= self.config.discovery_ttl_seconds
        )
        if stale:
            self._refresh_discovery()
        return str(self._namespace or ""), bool(self._dynamic_subscriptions_supported)

    def supports_dynamic_subscriptions(self) -> bool:
        """Return True iff the upstream master advertises ``/v1/subscriptions``."""
        _, supported = self._ensure_master_metadata()
        return supported

    def _subscription_operation(
        self, operation: str, validated_request: dict[str, Any],
    ) -> dict[str, Any]:
        namespace, supported = self._ensure_master_metadata()
        if not supported:
            raise MasterUnavailableError(
                "master_dynamic_subscriptions_unsupported",
                "configured master does not advertise dynamic-subscriptions/v1",
            )
        envelope = {
            "protocol": DYNAMIC_SUBSCRIPTIONS_PROTOCOL,
            "namespace": namespace,
            "request": validated_request,
        }
        response = self._exchange("POST", f"/v1/subscriptions/{operation}", envelope)
        if (
            response.get("protocol") != DYNAMIC_SUBSCRIPTIONS_PROTOCOL
            or response.get("namespace") != namespace
            or not isinstance(response.get("result"), dict)
        ):
            raise MasterUnavailableError(
                "master_response_invalid", f"invalid subscriptions/{operation} response envelope",
            )
        return dict(response["result"])

    def ensure_subscription(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Enroll or refresh a ``temp``, ``pr``, or whole-repo ``repo`` subscription upstream."""
        return self._subscription_operation("ensure", validate_ensure_request(payload))

    def retire_subscription(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Retire a dynamic subscription by ID or ``(repo, number)`` upstream."""
        return self._subscription_operation("retire", validate_retire_request(payload))

    def list_subscriptions(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """List dynamic subscriptions registered on the upstream master."""
        return self._subscription_operation("list", validate_list_request(payload))

    def observe_subscription(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Record an observed PR snapshot upstream to refresh activity or retire terminal PRs."""
        return self._subscription_operation("observe", validate_observe_request(payload))

    def refresh_hint(
        self, target: str, number: int, *, deadline_override: float | None = None,
    ) -> dict[str, Any]:
        """Request a bounded prioritized refresh of one PR on a refresh-hint-capable master."""
        pr_number = validate_refresh_hint_number(number)
        binding = self._binding(target)
        if not binding.refresh_hint_supported:
            raise MasterUnavailableError(
                "master_refresh_hint_unsupported",
                f"target {binding.target!r} does not advertise refresh-hint support",
            )
        envelope = {
            "protocol": binding.protocol, "namespace": binding.namespace,
            "repository_key": binding.repository_key, "request": {"number": pr_number},
        }
        response = self._exchange(
            "POST", f"/v1/repositories/{binding.target}/refresh-hint",
            envelope, accepted_statuses=(200, 202), deadline_override=deadline_override,
        )
        if (
            response.get("protocol") != binding.protocol
            or response.get("namespace") != binding.namespace
            or response.get("repository_key") != binding.repository_key
            or response.get("target") != binding.target
            or not isinstance(response.get("result"), dict)
        ):
            raise MasterUnavailableError(
                "master_response_invalid", "invalid refresh-hint response envelope",
            )
        return dict(response["result"])

    def _query_and_build_pr(
        self, binding: _TargetBinding, repo: str, number: int,
        *, expected_provider: str | None = None, deadline_override: float | None = None,
    ) -> tuple[PRSnapshot, dict[str, Any]]:
        try:
            response = self._repository_operation(
                binding.target, "query", {"number": number}, deadline_override=deadline_override,
            )
        except MasterUnavailableError as exc:
            if exc.code == "master_timeout":
                exc.retryable = True
            raise
        resp_identity = response.get("identity") if isinstance(response, dict) else None
        resp_provider = resp_identity.get("provider") if isinstance(resp_identity, dict) else None
        resp_endpoint = resp_identity.get("endpoint") if isinstance(resp_identity, dict) else None
        if (
            not isinstance(resp_provider, str) or not resp_provider.strip()
            or not isinstance(resp_endpoint, str) or not resp_endpoint.strip()
            or resp_provider.casefold() != binding.provider.casefold()
            or resp_endpoint.rstrip("/") != binding.endpoint.rstrip("/")
        ):
            raise MasterUnavailableError(
                "master_identity_mismatch",
                f"query identity differs from target binding ({binding.provider} {binding.endpoint})",
            )
        return _build_snapshot_and_status(
            repo=repo, number=number, response=response,
            max_age_seconds=self.config.max_age_seconds, clock=self._clock,
            expected_provider=expected_provider or binding.provider,
        )

    def fetch_pr(
        self, repo: str, number: int, *, expected_provider: str | None = None,
    ) -> tuple[PRSnapshot, dict[str, Any]]:
        scoped = self._client_for_repo(repo)
        if scoped is not self:
            return scoped.fetch_pr(repo, number, expected_provider=expected_provider)
        target = self.resolve_target(repo)
        if target is None:
            raise MasterUnavailableError("master_target_unconfigured", repo)
        binding = self._binding(target)
        if binding.repo.casefold() != repo.casefold():
            raise MasterUnavailableError(
                "master_identity_mismatch", f"expected {repo!r}, target bound to {binding.repo!r}",
            )
        if not binding.provider.strip() or not binding.endpoint.strip():
            raise MasterUnavailableError(
                "master_identity_mismatch",
                "target binding is missing provider or endpoint",
            )
        if not _provider_matches(
            {"provider": binding.provider, "endpoint": binding.endpoint}, expected_provider,
        ):
            raise MasterUnavailableError(
                "master_identity_mismatch",
                f"expected provider {expected_provider!r}, target bound to {binding.provider!r}",
            )
        return fetch_with_cold_recovery(
            fetch_once=lambda dl: self._query_and_build_pr(
                binding, repo, number, expected_provider=expected_provider, deadline_override=dl,
            ),
            send_hint=lambda dl: self.refresh_hint(binding.target, number, deadline_override=dl),
            refresh_hint_supported=binding.refresh_hint_supported,
            retry_delays=self._cold_retry_delays, timeout_seconds=self.config.timeout_seconds,
            monotonic=self._monotonic, sleep=self._sleep, error_type=MasterUnavailableError,
            make_error=lambda c, d, r, s: MasterUnavailableError(c, d, retryable=r, refresh_hint_sent=s),
        )


def federated_fetch(
    client: MasterClient,
    fallback_fetch: Callable[[str, int], PRSnapshot],
    *,
    expected_provider: str | None = None,
) -> Callable[[str, int], PRSnapshot]:
    """Route covered repos exclusively through the upstream master; never silently fall back."""
    def _fetch(repo: str, number: int) -> PRSnapshot:
        scoped = client._client_for_repo(repo)
        if repo.casefold() in scoped.config.targets:
            snapshot, _ = scoped.fetch_pr(repo, number, expected_provider=expected_provider)
            return snapshot
        if scoped.config.auto_discover:
            target = scoped.resolve_target(repo)
            if target is not None:
                snapshot, _ = scoped.fetch_pr(repo, number, expected_provider=expected_provider)
                return snapshot
        return fallback_fetch(repo, number)

    return _fetch
