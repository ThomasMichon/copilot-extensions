"""Unified 3-tier dynamic subscription ledger for standalone and federated PR tracking.

Unifies all three demand classes under one persisted subscription set:
- ``temp``: temporary ad-hoc subscriptions created automatically by one-off
  commands targeting arbitrary repositories (idle-TTL expiration).
- ``pr``: single-PR lifetime subscriptions created automatically by
  ``create`` (``author`` perspective) or single-PR review operations
  (``reviewer`` perspective), active until ``merged``, ``closed``, explicit
  ``abandoned``, or ``max_staleness_seconds`` without PR activity.
- ``repo``: whole-repo subscriptions registered by sub-processes/emitters
  calling in with ``pr_filters`` subscription filter intent and renewable TTL.

No secrets, tokens, or credential commands are persisted in subscription state.
"""

from __future__ import annotations

import copy
import json
import math
import os
import re
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

from pr_filters import Expression

from .repo_config import (
    Perspective,
    Protocol,
    ResolvedRepoConfig,
    normalize_perspective,
    normalize_protocol,
)
from .repository_contract import validate_repo_slug
from .watch_contract import PRSnapshot

SCHEMA = "agent-pull-requests.dynamic-subscriptions/v1"
SCHEMA_VERSION = 1
STATE_FILENAME = "dynamic-subscriptions.json"

Scope = Literal["temp", "pr", "repo"]
State = Literal["active", "merged", "closed", "abandoned", "stale", "expired", "cancelled"]

DEFAULT_TEMP_IDLE_TTL_SECONDS = 600
DEFAULT_PR_MAX_STALENESS_SECONDS = 7 * 86400
DEFAULT_REPO_TTL_SECONDS = 3600
RETIRED_RETENTION_SECONDS = 86400

MIN_IDLE_TTL_SECONDS = 60
MAX_IDLE_TTL_SECONDS = 86400
MIN_STALENESS_SECONDS = 300
MAX_STALENESS_SECONDS = 90 * 86400
MIN_REPO_TTL_SECONDS = 60
MAX_REPO_TTL_SECONDS = 7 * 86400

MAX_ACTIVE_SUBSCRIPTIONS = 512
MAX_RETIRED_SUBSCRIPTIONS = 256

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_VALID_SCOPES = frozenset({"temp", "pr", "repo"})
_VALID_STATES = frozenset({
    "active", "merged", "closed", "abandoned", "stale", "expired", "cancelled",
})


def _validate_repo(
    raw: object, *, protocol: str | None = None, allow_ado_spaces: bool = False,
) -> str:
    if not isinstance(raw, str):
        raise ValueError(f"invalid repository slug: {raw!r}")
    stripped = raw.strip()
    if not validate_repo_slug(stripped, provider=protocol, allow_ado_spaces=allow_ado_spaces):
        raise ValueError(f"invalid repository slug: {raw!r}")
    return stripped


def _validate_scope(raw: object) -> Scope:
    if raw == "temp":
        return "temp"
    if raw == "pr":
        return "pr"
    if raw == "repo":
        return "repo"
    raise ValueError(f"invalid subscription scope: {raw!r} (expected 'temp', 'pr', or 'repo')")


def _normalize_api_base(raw: object) -> str:
    """Normalize scheme/host case while preserving URL path case and rejecting credentials."""
    if not isinstance(raw, str):
        return ""
    stripped = raw.strip().rstrip("/")
    if not stripped:
        return ""
    if "://" not in stripped:
        if "@" in stripped:
            raise ValueError("api_base must not contain embedded credentials")
        return stripped
    parsed = urlsplit(stripped)
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("api_base must not contain embedded credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("api_base must not contain query or fragment")
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{parsed.port}" if parsed.port is not None else host
    path = parsed.path.rstrip("/")
    return urlunsplit((scheme, netloc, path, "", ""))


def _validate_bound(value: object, *, label: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{label} must be an integer between {minimum} and {maximum}")
    return value


def _validate_filter_intent(raw: object) -> tuple[dict[str, Any], str]:
    """Validate optional ``pr_filters`` expression; empty dict means unfiltered open PRs."""
    if raw is None or raw == {}:
        return {}, ""
    if not isinstance(raw, dict):
        raise ValueError("filter_intent must be a JSON object")
    expr = Expression.parse(raw)
    return copy.deepcopy(raw), expr.revision


def _snapshot_to_dict(snap: PRSnapshot, *, observed_at: float) -> dict[str, Any]:
    out: dict[str, Any] = {
        "pr_state": snap.pr_state,
        "merged": bool(snap.merged),
        "head_sha": snap.head_sha,
        "mergeable": snap.mergeable,
        "review_decision": snap.review_decision,
        "checks_state": snap.checks_state,
        "updated_at": snap.updated_at,
        "provider": snap.provider,
        "observed_at": observed_at,
    }
    if isinstance(snap.observation, dict):
        out["observation"] = copy.deepcopy(snap.observation)
    return out


def _snapshot_changed(previous: dict[str, Any] | None, current: dict[str, Any]) -> bool:
    if previous is None:
        return True
    keys = ("pr_state", "merged", "head_sha", "mergeable", "review_decision", "checks_state", "updated_at", "observation")
    return any(previous.get(key) != current.get(key) for key in keys)


@dataclass
class DynamicSubscription:
    subscription_id: str
    scope: Scope
    repo: str
    number: int | None
    protocol: Protocol
    perspective: Perspective
    api_base: str
    subscriber_id: str
    filter_intent: dict[str, Any]
    filter_revision: str
    idle_ttl_seconds: int
    max_staleness_seconds: int
    created_at: float
    last_accessed_at: float
    last_activity_at: float
    expires_at: float | None
    state: State = "active"
    retired_at: float | None = None
    last_snapshot: dict[str, Any] | None = None
    master_subscription_id: str = ""

    def identity_key(self) -> tuple[str, str, int, str, str, str, str]:
        return (
            self.scope,
            self.repo.casefold(),
            self.number or 0,
            self.protocol,
            _normalize_api_base(self.api_base),
            self.perspective,
            self.subscriber_id,
        )

    def matches_target(
        self,
        repo: str,
        number: int,
        *,
        protocol: str | None = None,
        api_base: str | None = None,
    ) -> bool:
        if self.repo.casefold() != repo.casefold() or self.number != number:
            return False
        if protocol is not None and self.protocol != protocol:
            return False
        if api_base is not None and _normalize_api_base(self.api_base) != _normalize_api_base(api_base):
            return False
        return True

    def is_active_at(self, now: float) -> bool:
        if self.state != "active":
            return False
        if self.scope == "temp" and (now - self.last_accessed_at) >= self.idle_ttl_seconds:
            return False
        if self.scope == "pr" and (now - self.last_activity_at) >= self.max_staleness_seconds:
            return False
        if self.scope == "repo" and self.expires_at is not None and now >= self.expires_at:
            return False
        return True

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "subscription_id": self.subscription_id,
            "scope": self.scope,
            "repo": self.repo,
            "number": self.number,
            "protocol": self.protocol,
            "perspective": self.perspective,
            "api_base": self.api_base,
            "subscriber_id": self.subscriber_id,
            "filter_intent": copy.deepcopy(self.filter_intent),
            "filter_revision": self.filter_revision,
            "idle_ttl_seconds": self.idle_ttl_seconds,
            "max_staleness_seconds": self.max_staleness_seconds,
            "created_at": self.created_at,
            "last_accessed_at": self.last_accessed_at,
            "last_activity_at": self.last_activity_at,
            "expires_at": self.expires_at,
            "state": self.state,
            "retired_at": self.retired_at,
            "last_snapshot": copy.deepcopy(self.last_snapshot),
        }
        if self.master_subscription_id:
            out["master_subscription_id"] = self.master_subscription_id
        return out

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> DynamicSubscription:
        scope = _validate_scope(raw.get("scope"))
        protocol = normalize_protocol(raw.get("protocol"))
        if protocol is None:
            raise ValueError(f"invalid protocol: {raw.get('protocol')!r}")
        repo = _validate_repo(raw.get("repo"), protocol=protocol)
        raw_num = raw.get("number")
        number: int | None
        if raw_num is None:
            number = None
        elif type(raw_num) is int and raw_num > 0:
            number = raw_num
        else:
            raise ValueError(f"invalid PR number: {raw_num!r}")
        if scope == "pr" and number is None:
            raise ValueError("pr-scoped subscription requires a positive PR number")
        if scope == "repo" and number is not None:
            raise ValueError("repo-scoped subscription cannot specify a PR number")
        perspective = normalize_perspective(raw.get("perspective"))
        if perspective is None:
            raise ValueError(f"invalid perspective: {raw.get('perspective')!r}")
        sub_id = raw.get("subscription_id")
        if not isinstance(sub_id, str) or not sub_id.strip():
            raise ValueError("invalid subscription_id")
        subscriber_id = raw.get("subscriber_id")
        if not isinstance(subscriber_id, str) or not subscriber_id.strip():
            raise ValueError("invalid subscriber_id")
        api_base_raw = raw.get("api_base", "")
        if not isinstance(api_base_raw, str):
            raise ValueError("invalid api_base")
        api_base = _normalize_api_base(api_base_raw)
        filter_intent, filter_revision = _validate_filter_intent(raw.get("filter_intent"))
        state_raw = raw.get("state", "active")
        if state_raw not in _VALID_STATES:
            raise ValueError(f"invalid subscription state: {state_raw!r}")
        state: State = state_raw
        idle_ttl = _validate_bound(
            raw.get("idle_ttl_seconds", DEFAULT_TEMP_IDLE_TTL_SECONDS),
            label="idle_ttl_seconds",
            minimum=MIN_IDLE_TTL_SECONDS,
            maximum=MAX_IDLE_TTL_SECONDS,
        )
        max_staleness = _validate_bound(
            raw.get("max_staleness_seconds", DEFAULT_PR_MAX_STALENESS_SECONDS),
            label="max_staleness_seconds",
            minimum=MIN_STALENESS_SECONDS,
            maximum=MAX_STALENESS_SECONDS,
        )
        for ts_field in ("created_at", "last_accessed_at", "last_activity_at"):
            val = raw.get(ts_field)
            if not isinstance(val, (int, float)) or isinstance(val, bool) or not math.isfinite(float(val)):
                raise ValueError(f"invalid timestamp {ts_field}")
        expires_raw = raw.get("expires_at")
        expires_at = None if expires_raw is None else float(expires_raw)
        if expires_at is not None and not math.isfinite(expires_at):
            raise ValueError("invalid expires_at")
        retired_raw = raw.get("retired_at")
        retired_at = None if retired_raw is None else float(retired_raw)
        if retired_at is not None and not math.isfinite(retired_at):
            raise ValueError("invalid retired_at")
        last_snap = raw.get("last_snapshot")
        if last_snap is not None and not isinstance(last_snap, dict):
            raise ValueError("invalid last_snapshot")
        raw_master_id = raw.get("master_subscription_id", "")
        if not isinstance(raw_master_id, str):
            raise ValueError("invalid master_subscription_id")
        return cls(
            subscription_id=sub_id.strip(),
            scope=scope,
            repo=repo,
            number=number,
            protocol=protocol,
            perspective=perspective,
            api_base=api_base,
            subscriber_id=subscriber_id.strip(),
            filter_intent=filter_intent,
            filter_revision=filter_revision,
            idle_ttl_seconds=idle_ttl,
            max_staleness_seconds=max_staleness,
            created_at=float(raw["created_at"]),
            last_accessed_at=float(raw["last_accessed_at"]),
            last_activity_at=float(raw["last_activity_at"]),
            expires_at=expires_at,
            state=state,
            retired_at=retired_at,
            last_snapshot=copy.deepcopy(last_snap) if last_snap is not None else None,
            master_subscription_id=raw_master_id.strip(),
        )


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


_LOCK_DEADLINE = threading.local()


@contextmanager
def subscription_lock_deadline(deadline: float | None) -> Iterator[None]:
    """Bind a monotonic request deadline to in-process and file-lock waits on the current thread."""
    prev = getattr(_LOCK_DEADLINE, "value", None)
    _LOCK_DEADLINE.value = deadline
    try:
        yield
    finally:
        _LOCK_DEADLINE.value = prev


def _remaining_lock_budget(default: float = 5.0) -> float:
    deadline = getattr(_LOCK_DEADLINE, "value", None)
    if deadline is None:
        return default
    remaining = float(deadline) - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("dynamic subscription request deadline expired")
    return min(default, remaining)


@contextmanager
def _interprocess_lock(lock_path: Path, *, timeout: float = 5.0) -> Iterator[None]:
    """Cross-platform inter-process lock guarding read-modify-write ledger updates."""
    effective_timeout = _remaining_lock_budget(timeout)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    deadline = time.monotonic() + effective_timeout
    locked = False
    try:
        while True:
            try:
                if sys.platform == "win32":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"dynamic subscription ledger lock timed out: {lock_path}") from None
                time.sleep(0.01)
        yield
    finally:
        if locked:
            try:
                if sys.platform == "win32":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


class DynamicSubscriptionStore:
    """Thread-safe, inter-process-locked 3-tier dynamic subscription manager."""

    def __init__(
        self,
        *,
        state_root: Path | None = None,
        persist: bool = True,
        before_write: Callable[[], None] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._state_root = state_root
        self._persist = persist
        self._before_write = before_write
        self._subscriptions: dict[str, DynamicSubscription] = {}
        if persist and state_root is not None:
            with self._lock:
                self._load_locked()

    def _state_path(self) -> Path | None:
        if self._state_root is None:
            return None
        return self._state_root / STATE_FILENAME

    def _lock_path(self) -> Path | None:
        if self._state_root is None:
            return None
        return self._state_root / f"{STATE_FILENAME}.lock"

    @contextmanager
    def _acquire_store_lock(self) -> Iterator[None]:
        deadline = getattr(_LOCK_DEADLINE, "value", None)
        if deadline is not None:
            remaining = float(deadline) - time.monotonic()
            if remaining <= 0 or not self._lock.acquire(timeout=remaining):
                raise TimeoutError("dynamic subscription store lock timed out")
        else:
            self._lock.acquire()
        try:
            yield
        finally:
            self._lock.release()

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        """Serialize in-process and cross-process mutations with reload and rollback on failure."""
        lock_path = self._lock_path() if self._persist else None
        with self._acquire_store_lock():
            if lock_path is not None:
                with _interprocess_lock(lock_path):
                    self._load_locked()
                    rollback = copy.deepcopy(self._subscriptions)
                    try:
                        yield
                    except BaseException:
                        self._subscriptions = rollback
                        raise
            else:
                rollback = copy.deepcopy(self._subscriptions)
                try:
                    yield
                except BaseException:
                    self._subscriptions = rollback
                    raise

    def reload(self) -> None:
        """Reload persisted state from disk (used on governed ownership transfer)."""
        with self._transaction():
            pass

    def _load_locked(self) -> None:
        path = self._state_path()
        if path is None or not path.is_file():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            return
        if not isinstance(raw, dict) or raw.get("schema_version") != SCHEMA_VERSION:
            return
        entries = raw.get("subscriptions")
        if not isinstance(entries, list):
            return
        loaded: dict[str, DynamicSubscription] = {}
        for item in entries:
            if not isinstance(item, dict):
                continue
            try:
                sub = DynamicSubscription.from_dict(item)
            except ValueError:
                continue
            loaded[sub.subscription_id] = sub
        self._subscriptions = loaded

    def _save_locked(self) -> None:
        if self._before_write is not None:
            self._before_write()
        if not self._persist:
            return
        path = self._state_path()
        if path is None:
            return
        payload = {
            "schema": SCHEMA,
            "schema_version": SCHEMA_VERSION,
            "subscriptions": [
                sub.to_dict()
                for sub in sorted(self._subscriptions.values(), key=lambda s: s.created_at)
            ],
        }
        _atomic_write_json(path, payload)

    def _sweep_locked(self, now: float) -> list[DynamicSubscription]:
        retired_now: list[DynamicSubscription] = []
        for sub in self._subscriptions.values():
            if sub.state != "active":
                continue
            if sub.scope == "temp" and (now - sub.last_accessed_at) >= sub.idle_ttl_seconds:
                sub.state = "expired"
                sub.retired_at = now
                retired_now.append(sub)
            elif sub.scope == "pr" and (now - sub.last_activity_at) >= sub.max_staleness_seconds:
                sub.state = "stale"
                sub.retired_at = now
                retired_now.append(sub)
            elif sub.scope == "repo" and sub.expires_at is not None and now >= sub.expires_at:
                sub.state = "expired"
                sub.retired_at = now
                retired_now.append(sub)

        # Prune old retired entries beyond retention window or cap.
        retired_ids = [
            (sub.retired_at or 0.0, sub.subscription_id)
            for sub in self._subscriptions.values()
            if sub.state != "active"
        ]
        retired_ids.sort()
        pruned = False
        for retired_ts, sub_id in retired_ids:
            if (now - retired_ts) >= RETIRED_RETENTION_SECONDS:
                self._subscriptions.pop(sub_id, None)
                pruned = True
        remaining_retired = [
            (sub.retired_at or 0.0, sub.subscription_id)
            for sub in self._subscriptions.values()
            if sub.state != "active"
        ]
        if len(remaining_retired) > MAX_RETIRED_SUBSCRIPTIONS:
            remaining_retired.sort()
            for _, sub_id in remaining_retired[:-MAX_RETIRED_SUBSCRIPTIONS]:
                self._subscriptions.pop(sub_id, None)
                pruned = True
        if retired_now or pruned:
            self._save_locked()
        return retired_now

    def sweep_expired(self, *, now: float | None = None) -> list[dict[str, Any]]:
        ts = time.time() if now is None else float(now)
        with self._transaction():
            return [sub.to_dict() for sub in self._sweep_locked(ts)]

    def ensure(
        self,
        *,
        scope: Scope,
        repo: str,
        protocol: Protocol,
        perspective: Perspective,
        number: int | None = None,
        api_base: str = "",
        subscriber_id: str = "",
        filter_intent: dict[str, Any] | None = None,
        idle_ttl_seconds: int = DEFAULT_TEMP_IDLE_TTL_SECONDS,
        max_staleness_seconds: int = DEFAULT_PR_MAX_STALENESS_SECONDS,
        ttl_seconds: int = DEFAULT_REPO_TTL_SECONDS,
        now: float | None = None,
        subscription_id: str | None = None,
    ) -> dict[str, Any]:
        """Idempotently enroll or refresh a dynamic subscription."""
        validated_scope = _validate_scope(scope)
        validated_proto = normalize_protocol(protocol)
        if validated_proto is None:
            raise ValueError(f"unsupported protocol: {protocol!r}")
        validated_repo = _validate_repo(repo, protocol=validated_proto)
        validated_persp = normalize_perspective(perspective)
        if validated_persp is None:
            raise ValueError(f"unsupported perspective: {perspective!r}")
        if validated_scope == "pr" and (type(number) is not int or number <= 0):
            raise ValueError("pr-scoped subscription requires a positive PR number")
        if validated_scope == "repo" and number is not None:
            raise ValueError("repo-scoped subscription cannot specify a PR number")
        if number is not None and (type(number) is not int or number <= 0):
            raise ValueError(f"invalid PR number: {number!r}")

        validated_idle = _validate_bound(
            idle_ttl_seconds,
            label="idle_ttl_seconds",
            minimum=MIN_IDLE_TTL_SECONDS,
            maximum=MAX_IDLE_TTL_SECONDS,
        )
        validated_stale = _validate_bound(
            max_staleness_seconds,
            label="max_staleness_seconds",
            minimum=MIN_STALENESS_SECONDS,
            maximum=MAX_STALENESS_SECONDS,
        )
        validated_ttl = _validate_bound(
            ttl_seconds,
            label="ttl_seconds",
            minimum=MIN_REPO_TTL_SECONDS,
            maximum=MAX_REPO_TTL_SECONDS,
        )
        clean_filter, filter_rev = _validate_filter_intent(filter_intent)
        if validated_scope != "repo" and clean_filter:
            raise ValueError("filter_intent is only supported on repo-scoped subscriptions")

        effective_sub_id = subscriber_id.strip() if isinstance(subscriber_id, str) and subscriber_id.strip() else (
            f"{validated_scope}:{validated_persp}"
        )
        ts = time.time() if now is None else float(now)
        expires_at = (ts + validated_ttl) if validated_scope == "repo" else None
        norm_api = _normalize_api_base(api_base)
        target_key = (
            validated_scope,
            validated_repo.casefold(),
            number or 0,
            validated_proto,
            norm_api,
            validated_persp,
            effective_sub_id,
        )

        validated_sub_id: str | None = None
        if subscription_id is not None:
            cleaned_id = subscription_id.strip()
            if not cleaned_id or len(cleaned_id) > 128 or not cleaned_id.isascii() or not cleaned_id.isprintable():
                raise ValueError(f"invalid subscription_id: {subscription_id!r}")
            validated_sub_id = cleaned_id

        with self._transaction():
            self._sweep_locked(ts)
            for existing in self._subscriptions.values():
                if existing.state == "active" and existing.identity_key() == target_key:
                    if (
                        validated_sub_id is not None
                        and existing.master_subscription_id
                        and existing.master_subscription_id != validated_sub_id
                    ):
                        # Upstream retired the prior incarnation and issued a replacement ID;
                        # retire the stale local mirror so retrying cancel on the old ID cannot
                        # redirect to the replacement.
                        existing.state = "cancelled"
                        existing.retired_at = ts
                        break
                    existing.protocol = validated_proto
                    existing.api_base = norm_api
                    existing.last_accessed_at = ts
                    existing.idle_ttl_seconds = validated_idle
                    existing.max_staleness_seconds = validated_stale
                    if validated_sub_id is not None:
                        existing.master_subscription_id = validated_sub_id
                    if validated_scope == "repo":
                        existing.filter_intent = clean_filter
                        existing.filter_revision = filter_rev
                        existing.expires_at = expires_at
                    self._save_locked()
                    return {"created": False, "subscription": existing.to_dict()}

            active_count = sum(1 for sub in self._subscriptions.values() if sub.state == "active")
            if active_count >= MAX_ACTIVE_SUBSCRIPTIONS:
                raise RuntimeError(
                    f"active dynamic subscription limit reached ({MAX_ACTIVE_SUBSCRIPTIONS})"
                )
            if validated_sub_id is not None:
                chosen_id = (
                    uuid.uuid4().hex
                    if (validated_sub_id in self._subscriptions and self._subscriptions[validated_sub_id].state == "active")
                    else validated_sub_id
                )
            else:
                chosen_id = uuid.uuid4().hex
            sub = DynamicSubscription(
                subscription_id=chosen_id,
                scope=validated_scope,
                repo=validated_repo,
                number=number,
                protocol=validated_proto,
                perspective=validated_persp,
                api_base=norm_api,
                subscriber_id=effective_sub_id,
                filter_intent=clean_filter,
                filter_revision=filter_rev,
                idle_ttl_seconds=validated_idle,
                max_staleness_seconds=validated_stale,
                created_at=ts,
                last_accessed_at=ts,
                last_activity_at=ts,
                expires_at=expires_at,
                master_subscription_id=validated_sub_id or "",
            )
            self._subscriptions[sub.subscription_id] = sub
            self._save_locked()
            return {"created": True, "subscription": sub.to_dict()}

    def ensure_from_config(
        self,
        config: ResolvedRepoConfig,
        *,
        scope: Scope,
        number: int | None = None,
        subscriber_id: str = "",
        filter_intent: dict[str, Any] | None = None,
        idle_ttl_seconds: int = DEFAULT_TEMP_IDLE_TTL_SECONDS,
        max_staleness_seconds: int = DEFAULT_PR_MAX_STALENESS_SECONDS,
        ttl_seconds: int = DEFAULT_REPO_TTL_SECONDS,
        now: float | None = None,
    ) -> dict[str, Any]:
        return self.ensure(
            scope=scope,
            repo=config.repo,
            protocol=config.protocol,
            perspective=config.perspective,
            number=number,
            api_base=config.api_base,
            subscriber_id=subscriber_id,
            filter_intent=filter_intent,
            idle_ttl_seconds=idle_ttl_seconds,
            max_staleness_seconds=max_staleness_seconds,
            ttl_seconds=ttl_seconds,
            now=now,
        )

    def observe_snapshot(
        self,
        repo: str,
        number: int,
        snap: PRSnapshot,
        *,
        protocol: str | None = None,
        api_base: str | None = None,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Update cached snapshot on matching subscriptions and retire on merge/close."""
        ts = time.time() if now is None else float(now)
        snap_dict = _snapshot_to_dict(snap, observed_at=ts)
        retired: list[dict[str, Any]] = []
        changed = False
        with self._transaction():
            self._sweep_locked(ts)
            for sub in self._subscriptions.values():
                if sub.state != "active":
                    continue
                if not sub.matches_target(repo, number, protocol=protocol, api_base=api_base):
                    continue
                if _snapshot_changed(sub.last_snapshot, snap_dict):
                    sub.last_activity_at = ts
                sub.last_snapshot = copy.deepcopy(snap_dict)
                changed = True
                if snap.merged:
                    sub.state = "merged"
                    sub.retired_at = ts
                    retired.append(sub.to_dict())
                elif snap.closed_unmerged:
                    sub.state = "closed"
                    sub.retired_at = ts
                    retired.append(sub.to_dict())
            if changed:
                self._save_locked()
        return retired

    def abandon_pr(
        self,
        repo: str,
        number: int,
        *,
        protocol: str | None = None,
        api_base: str | None = None,
        perspective: Perspective | None = None,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Explicitly retire active single-PR / temp subscriptions on abandon."""
        ts = time.time() if now is None else float(now)
        retired: list[dict[str, Any]] = []
        with self._transaction():
            self._sweep_locked(ts)
            for sub in self._subscriptions.values():
                if sub.state != "active":
                    continue
                if not sub.matches_target(repo, number, protocol=protocol, api_base=api_base):
                    continue
                if perspective is not None and sub.perspective != perspective:
                    continue
                sub.state = "abandoned"
                sub.retired_at = ts
                retired.append(sub.to_dict())
            if retired:
                self._save_locked()
        return retired

    def cancel(self, subscription_id: str, *, now: float | None = None) -> dict[str, Any] | None:
        ts = time.time() if now is None else float(now)
        with self._transaction():
            self._sweep_locked(ts)
            sub = self._subscriptions.get(subscription_id)
            if sub is None or sub.state != "active":
                return None
            sub.state = "cancelled"
            sub.retired_at = ts
            self._save_locked()
            return sub.to_dict()

    def touch_temp(
        self,
        repo: str,
        number: int,
        *,
        protocol: str | None = None,
        api_base: str | None = None,
        now: float | None = None,
    ) -> bool:
        """Refresh ``last_accessed_at`` on matching active ``temp`` subscriptions."""
        ts = time.time() if now is None else float(now)
        touched = False
        with self._transaction():
            self._sweep_locked(ts)
            for sub in self._subscriptions.values():
                if sub.state != "active" or sub.scope != "temp":
                    continue
                if not sub.matches_target(repo, number, protocol=protocol, api_base=api_base):
                    continue
                sub.last_accessed_at = ts
                touched = True
            if touched:
                self._save_locked()
        return touched

    def cached_snapshot(
        self,
        repo: str,
        number: int,
        *,
        protocol: str | None = None,
        api_base: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        """Read-only lookup of the freshest cached snapshot across matching active subscriptions."""
        ts = time.time() if now is None else float(now)
        best: tuple[float, DynamicSubscription] | None = None
        with self._lock:
            for sub in self._subscriptions.values():
                if not sub.is_active_at(ts):
                    continue
                if not sub.matches_target(repo, number, protocol=protocol, api_base=api_base):
                    continue
                if sub.last_snapshot is None:
                    continue
                observed = float(sub.last_snapshot.get("observed_at", 0.0))
                if best is None or observed > best[0]:
                    best = (observed, sub)
            if best is None:
                return None
            observed_at, sub = best
            return {
                "subscription_id": sub.subscription_id,
                "scope": sub.scope,
                "perspective": sub.perspective,
                "protocol": sub.protocol,
                "api_base": sub.api_base,
                "age_seconds": max(0.0, ts - observed_at),
                "snapshot": copy.deepcopy(sub.last_snapshot),
            }

    def list_subscriptions(
        self,
        *,
        scope: Scope | None = None,
        perspective: Perspective | None = None,
        repo: str | None = None,
        protocol: str | None = None,
        api_base: str | None = None,
        include_retired: bool = False,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Read-only listing of subscriptions (never mutates or persists the ledger)."""
        ts = time.time() if now is None else float(now)
        repo_cf = repo.casefold() if repo else None
        norm_api = _normalize_api_base(api_base) if api_base is not None else None
        with self._acquire_store_lock():
            out: list[dict[str, Any]] = []
            for sub in sorted(self._subscriptions.values(), key=lambda s: s.created_at):
                active = sub.is_active_at(ts)
                if not include_retired and not active:
                    continue
                if scope is not None and sub.scope != scope:
                    continue
                if perspective is not None and sub.perspective != perspective:
                    continue
                if repo_cf is not None and sub.repo.casefold() != repo_cf:
                    continue
                if protocol is not None and sub.protocol != protocol:
                    continue
                if norm_api is not None and _normalize_api_base(sub.api_base) != norm_api:
                    continue
                row = sub.to_dict()
                if not active and row["state"] == "active":
                    row["state"] = "stale" if sub.scope == "pr" else "expired"
                out.append(row)
            return out

    def active_pr_targets(self, *, now: float | None = None) -> list[tuple[str, int, Protocol, str]]:
        """Read-only deduplicated ``(repo, number, protocol, api_base)`` active PR targets."""
        ts = time.time() if now is None else float(now)
        seen: set[tuple[str, int, str, str]] = set()
        out: list[tuple[str, int, Protocol, str]] = []
        with self._acquire_store_lock():
            for sub in self._subscriptions.values():
                if not sub.is_active_at(ts) or sub.number is None:
                    continue
                norm_api = _normalize_api_base(sub.api_base)
                key = (sub.repo.casefold(), sub.number, sub.protocol, norm_api)
                if key not in seen:
                    seen.add(key)
                    out.append((sub.repo, sub.number, sub.protocol, norm_api))
        return out

    def active_repo_targets(self, *, now: float | None = None) -> list[dict[str, Any]]:
        """Read-only deduplicated active whole-repo demand grouped by provider binding."""
        ts = time.time() if now is None else float(now)
        grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
        with self._acquire_store_lock():
            for sub in self._subscriptions.values():
                if not sub.is_active_at(ts):
                    continue
                if sub.scope not in {"repo", "temp"} or (sub.scope == "temp" and sub.number is not None):
                    continue
                norm_api = _normalize_api_base(sub.api_base)
                key = (sub.repo.casefold(), sub.protocol, norm_api)
                bucket = grouped.setdefault(
                    key,
                    {
                        "repo": sub.repo,
                        "protocol": sub.protocol,
                        "api_base": norm_api,
                        "perspectives": [],
                        "filters": [],
                        "subscription_ids": [],
                    },
                )
                if sub.perspective not in bucket["perspectives"]:
                    bucket["perspectives"].append(sub.perspective)
                if sub.filter_intent:
                    bucket["filters"].append(copy.deepcopy(sub.filter_intent))
                bucket["subscription_ids"].append(sub.subscription_id)
        return list(grouped.values())
