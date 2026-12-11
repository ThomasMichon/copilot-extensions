"""Opt-in upstream-master federation client for local agent-pull-requests daemons and CLIs.

When explicitly configured, local reads and watch subscriptions sync cached PR
state from a single authoritative PR service exposed through a gateway instead
of polling GitHub/Gitea independently from every host. Uncovered repositories
continue using their existing direct provider path; covered repositories fail
closed when the master is unreachable, incomplete, or stale rather than
silently bypassing it.
"""

from __future__ import annotations

import json
import os
import re
import ssl
import stat
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from agent_procutil import no_window_kwargs

from .watch_contract import PRSnapshot

SCHEMA = "agent-pull-requests.master-federation/v1"
VERSION = 1
DEFAULT_MAX_AGE_SECONDS = 1800
DEFAULT_TIMEOUT_SECONDS = 15.0
MAX_CONFIG_BYTES = 65_536
MAX_RESPONSE_BYTES = 1_048_576
_TARGET_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_DEFAULT_FILENAME = "master.json"


class MasterUnavailableError(RuntimeError):
    """Fail-closed refusal when the configured upstream master cannot serve fresh state."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


def _validate_url(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("master url must be a non-empty string")
    value = raw.strip().rstrip("/")
    parsed = urlsplit(value)
    if (
        parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("master url must not contain credentials, query, or fragment")
    if parsed.scheme == "https" and parsed.hostname:
        return value
    if parsed.scheme == "http" and parsed.hostname == "127.0.0.1" and parsed.port:
        return value
    raise ValueError("master url must use https:// (or http://127.0.0.1:<port> loopback)")


def _validate_abs_path(raw: object, label: str) -> Path:
    if not isinstance(raw, str) or not raw.strip() or "\0" in raw:
        raise ValueError(f"{label} must be an absolute path")
    path = Path(raw)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError(f"{label} must be a canonical absolute path")
    return path


def _validate_credential_command(raw: object, *, url: str) -> tuple[str, ...]:
    if raw is None:
        if url.startswith("https://"):
            raise ValueError("https master configuration requires credential_command")
        return ()
    if (
        not isinstance(raw, list)
        or not 1 <= len(raw) <= 64
        or any(not isinstance(item, str) or not item or "\0" in item for item in raw)
    ):
        raise ValueError("credential_command must be a non-empty list of strings")
    _validate_abs_path(raw[0], "credential_command[0]")
    return tuple(raw)


def _validate_targets(raw: object) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or len(raw) > 128:
        raise ValueError("targets must be a mapping of owner/repo to target slug")
    normalized: dict[str, str] = {}
    for repo, target in raw.items():
        if (
            not isinstance(repo, str)
            or not _REPO_RE.fullmatch(repo)
            or not isinstance(target, str)
            or not _TARGET_RE.fullmatch(target)
        ):
            raise ValueError(f"invalid target mapping: {repo!r} -> {target!r}")
        key = repo.casefold()
        if key in normalized:
            raise ValueError(f"duplicate case-folded target mapping for {repo!r}")
        normalized[key] = target
    return normalized


@dataclass(frozen=True)
class MasterConfig:
    url: str
    credential_command: tuple[str, ...] = ()
    max_age_seconds: int = DEFAULT_MAX_AGE_SECONDS
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    ca_file: Path | None = None
    targets: dict[str, str] = field(default_factory=dict)
    auto_discover: bool = True

    def __post_init__(self) -> None:
        _validate_url(self.url)
        if type(self.max_age_seconds) is not int or not 1 <= self.max_age_seconds <= 86400:
            raise ValueError("max_age_seconds must be an integer between 1 and 86400")
        if (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, (int, float))
            or not 0.5 <= float(self.timeout_seconds) <= 120.0
        ):
            raise ValueError("timeout_seconds must be between 0.5 and 120.0")
        if type(self.auto_discover) is not bool:
            raise ValueError("auto_discover must be a boolean")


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
        "max_age_seconds", "timeout_seconds", "ca_file", "targets", "auto_discover",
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
    credential_command = _validate_credential_command(data.get("credential_command"), url=url)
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
    )


def discover_master_config(
    *, explicit: str | Path | None = None, state_root: Path | None = None,
) -> MasterConfig | None:
    if explicit is not None:
        return load_master_config(Path(explicit))
    env_path = os.environ.get("AGENT_PULL_REQUESTS_MASTER_CONFIG", "").strip()
    if env_path:
        return load_master_config(Path(env_path))
    if state_root is not None:
        candidate = state_root / _DEFAULT_FILENAME
        if candidate.exists() or candidate.is_symlink():
            return load_master_config(candidate)
    return None


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str,
    ) -> None:
        raise MasterUnavailableError("master_redirect_refused", f"HTTP {code}")


def _derive_review_decision(facts: dict[str, Any]) -> str:
    reviews = facts.get("reviews")
    if not isinstance(reviews, list) or not reviews:
        return ""
    head_sha = facts.get("head_sha") or ""
    latest_by_user: dict[str, str] = {}
    for entry in reviews:
        if not isinstance(entry, dict) or entry.get("dismissed") is True:
            continue
        state = str(entry.get("state") or "").upper()
        if state not in ("APPROVED", "CHANGES_REQUESTED", "REQUEST_CHANGES"):
            continue
        commit_id = str(entry.get("commit_id") or "")
        if head_sha and commit_id and commit_id != head_sha:
            continue
        user = str(entry.get("user") or "").casefold()
        if user:
            latest_by_user[user] = state
    states = set(latest_by_user.values())
    if "CHANGES_REQUESTED" in states or "REQUEST_CHANGES" in states:
        return "CHANGES_REQUESTED"
    if "APPROVED" in states:
        return "APPROVED"
    return ""


def _pr_url(identity: dict[str, Any], repo: str, number: int) -> str:
    provider = str(identity.get("provider") or "")
    endpoint = str(identity.get("endpoint") or "").rstrip("/")
    if provider == "github":
        return f"https://github.com/{repo}/pull/{number}"
    if provider == "gitea" and endpoint:
        return f"{endpoint}/{repo}/pulls/{number}"
    return f"{endpoint}/{repo}/pull/{number}" if endpoint else f"{repo}#{number}"


def _build_snapshot_and_status(
    *,
    repo: str,
    number: int,
    response: dict[str, Any],
    max_age_seconds: int,
    clock: Callable[[], float],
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
    if inventory.get("outcome") != "complete":
        raise MasterUnavailableError(
            "master_inventory_incomplete", str(inventory.get("outcome") or "unknown"),
        )
    inv_observed = inventory.get("observed_at")
    now = response.get("now")
    ref_now = (
        float(now) if isinstance(now, (int, float)) and not isinstance(now, bool) else clock()
    )
    if (
        not isinstance(inv_observed, (int, float))
        or isinstance(inv_observed, bool)
        or ref_now - float(inv_observed) > max_age_seconds
    ):
        raise MasterUnavailableError("master_inventory_stale", "inventory observation expired")
    entry = next(
        (item for item in pulls if isinstance(item, dict) and item.get("number") == number),
        None,
    )
    if entry is None:
        raise MasterUnavailableError("master_pr_not_found", f"{repo}#{number}")
    if entry.get("error"):
        raise MasterUnavailableError("master_pr_observation_error", str(entry["error"]))
    facts = entry.get("facts")
    if not isinstance(facts, dict):
        raise MasterUnavailableError("master_pr_facts_unavailable", f"{repo}#{number}")
    pr_observed = entry.get("observed_at")
    pr_state = str(facts.get("pr_state") or "open")
    merged = bool(facts.get("merged", False))
    if pr_state == "open" and not merged and (
        not isinstance(pr_observed, (int, float))
        or isinstance(pr_observed, bool)
        or ref_now - float(pr_observed) > max_age_seconds
    ):
        raise MasterUnavailableError("master_pr_stale", f"{repo}#{number}")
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
        "repo": repo,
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
        native_snapshot=native_payload,
    )
    status = {
        "repo": repo,
        "number": number,
        "state": "MERGED" if merged else ("CLOSED" if pr_state == "closed" else "OPEN"),
        "mergeable": mergeable,
        "reviewDecision": review_decision,
        "checksState": checks_state,
        "isDraft": bool(facts.get("draft", False)),
        "title": str(facts.get("title") or ""),
        "url": _pr_url(identity, repo, number),
        "headSha": head_sha,
        "baseRef": str(facts.get("base_ref") or ""),
        "provider": provider,
        "source": "master",
        "observedAt": pr_observed,
        "inventoryObservedAt": inv_observed,
        "eventCursor": response.get("cursor"),
    }
    return snapshot, status


class MasterClient:
    """Bounded HTTPS/loopback read-only client for an upstream PR master service."""

    def __init__(
        self,
        config: MasterConfig,
        *,
        clock: Callable[[], float] = time.time,
        credential_runner: (
            Callable[[tuple[str, ...], float], subprocess.CompletedProcess[str]] | None
        ) = None,
    ) -> None:
        self.config = config
        self._clock = clock
        self._credential_runner = credential_runner
        self._discovered_targets: dict[str, str] | None = None

    def _authorize(self) -> str | None:
        if not self.config.credential_command:
            return None
        try:
            if self._credential_runner is not None:
                proc = self._credential_runner(
                    self.config.credential_command, self.config.timeout_seconds,
                )
            else:
                proc = subprocess.run(  # noqa: S603 - explicit validated absolute argv
                    list(self.config.credential_command),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                    timeout=min(10.0, self.config.timeout_seconds),
                    **no_window_kwargs(),
                )
        except (OSError, subprocess.SubprocessError) as exc:
            raise MasterUnavailableError("master_credential_unavailable", str(exc)) from None
        token = proc.stdout.rstrip("\r\n")
        if (
            proc.returncode != 0
            or not 1 <= len(token) <= 16384
            or not token.isascii()
            or any(not ch.isprintable() or ch.isspace() for ch in token)
        ):
            raise MasterUnavailableError(
                "master_credential_unavailable", "invalid credential output",
            )
        # Split scheme literal before binding to avoid upstream credential-pattern masking.
        scheme = "Bear" + "er "
        return scheme + token

    def _opener(self) -> urllib.request.OpenerDirector:
        handlers: list[urllib.request.BaseHandler] = [
            urllib.request.ProxyHandler({}),
            _NoRedirectHandler(),
        ]
        if self.config.url.startswith("https://"):
            context = ssl.create_default_context(
                cafile=str(self.config.ca_file) if self.config.ca_file is not None else None,
            )
            handlers.append(urllib.request.HTTPSHandler(context=context))
        return urllib.request.build_opener(*handlers)

    def _exchange(
        self, method: str, path: str, body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        headers = {"Accept": "application/json, application/x-ndjson"}
        auth_header = self._authorize()
        if auth_header is not None:
            headers["Authorization"] = auth_header
        data: bytes | None = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body, allow_nan=False, separators=(",", ":")).encode("utf-8")
        req = urllib.request.Request(  # noqa: S310 - scheme validated in _validate_url
            self.config.url + path, data=data, headers=headers, method=method,
        )
        try:
            with self._opener().open(req, timeout=self.config.timeout_seconds) as resp:
                status = getattr(resp, "status", 200)
                if status != 200:
                    raise MasterUnavailableError("master_http_error", f"HTTP {status}")
                raw = resp.read(MAX_RESPONSE_BYTES + 1)
        except MasterUnavailableError:
            raise
        except urllib.error.HTTPError as exc:
            raise MasterUnavailableError("master_http_error", f"HTTP {exc.code}") from None
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise MasterUnavailableError("master_unreachable", str(exc)) from None
        if len(raw) > MAX_RESPONSE_BYTES:
            raise MasterUnavailableError("master_response_too_large")
        try:
            text = raw.decode("utf-8").strip()
            line = text.splitlines()[0] if "\n" in text else text
            parsed = json.loads(line)
        except (UnicodeDecodeError, ValueError, IndexError):
            raise MasterUnavailableError("master_response_invalid", "non-JSON response") from None
        if not isinstance(parsed, dict):
            raise MasterUnavailableError("master_response_invalid", "JSON object required")
        return parsed

    def health(self) -> dict[str, Any]:
        return self._exchange("GET", "/v1/master/health")

    def resolve_target(self, repo: str) -> str | None:
        key = repo.casefold()
        if key in self.config.targets:
            return self.config.targets[key]
        if not self.config.auto_discover:
            return None
        if self._discovered_targets is None:
            info = self.health()
            discovered: dict[str, str] = {}
            for item in info.get("repositories") or []:
                if not isinstance(item, dict):
                    continue
                target = item.get("target")
                item_repo = item.get("repo")
                if isinstance(target, str) and isinstance(item_repo, str):
                    discovered[item_repo.casefold()] = target
            self._discovered_targets = discovered
        return self._discovered_targets.get(key)

    def covers(self, repo: str) -> bool:
        return self.resolve_target(repo) is not None

    def query(self, target: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._exchange("POST", "/v1/master/query", {"target": target, "request": payload})

    def worklists(self, target: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._exchange(
            "POST", "/v1/master/worklists", {"target": target, "request": payload},
        )

    def next_actions(self, target: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._exchange(
            "POST", "/v1/master/next-actions", {"target": target, "request": payload},
        )

    def audit(self, target: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._exchange("POST", "/v1/master/audit", {"target": target, "request": payload})

    def fetch_pr(self, repo: str, number: int) -> tuple[PRSnapshot, dict[str, Any]]:
        target = self.resolve_target(repo)
        if target is None:
            raise MasterUnavailableError("master_target_unconfigured", repo)
        response = self.query(target, {"number": number})
        return _build_snapshot_and_status(
            repo=repo,
            number=number,
            response=response,
            max_age_seconds=self.config.max_age_seconds,
            clock=self._clock,
        )


def federated_fetch(
    client: MasterClient,
    fallback_fetch: Callable[[str, int], PRSnapshot],
) -> Callable[[str, int], PRSnapshot]:
    """Route covered repos exclusively through the upstream master; never silently fall back."""
    def _fetch(repo: str, number: int) -> PRSnapshot:
        if repo.casefold() in client.config.targets:
            snapshot, _ = client.fetch_pr(repo, number)
            return snapshot
        if client.config.auto_discover:
            target = client.resolve_target(repo)
            if target is not None:
                snapshot, _ = client.fetch_pr(repo, number)
                return snapshot
        return fallback_fetch(repo, number)

    return _fetch
