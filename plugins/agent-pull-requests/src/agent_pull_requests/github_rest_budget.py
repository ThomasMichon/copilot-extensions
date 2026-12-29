"""Bounded, identity-scoped GitHub REST request budget and conditional ETag cache.

Scoping and guarantees:
- Process-local and per-credential (keyed by canonical REST base URL + SHA-256
  token/account fingerprint; raw credentials are never stored or reported).
- Covers GitHub REST v3 calls routed through ``GitHubProtocolDriver._rest``.
- Conditional ``If-None-Match`` GET requests convert ``304 Not Modified`` into
  cached payloads without charging the local rolling budget, while preserving
  preflight admission (a conditional GET can still return ``200``).
- Preserves a configured ``watch_reserve`` for ``lane="watch"`` reads by
  refusing non-watch reads before they consume reserved watch capacity.
- Tracks server-observed ``X-RateLimit-*`` and ``Retry-After`` headers honestly
  (unobserved fields stay ``None`` rather than synthesized defaults).
"""

from __future__ import annotations

import copy
import email.utils
import hashlib
import json
import math
import os
import re
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urlsplit

from .protocol_base import (
    ProtocolError,
    ResolvedToken,
    http_json_request,
    is_transient_status,
)

RestLane = Literal["watch", "read", "write"]
HttpJsonCall = Callable[..., tuple[int, Any, dict[str, str]]]

PROTOCOL = "agent-pull-requests.github-rest-budget/v1"
BUDGET_MAX_REQUESTS_ENV = "AGENT_PULL_REQUESTS_GITHUB_REST_BUDGET"
BUDGET_WATCH_RESERVE_ENV = "AGENT_PULL_REQUESTS_GITHUB_REST_WATCH_RESERVE"

_MAX_ETAG_CHARS = 512
_PR_SUBPATH_RE = re.compile(
    r"^(?P<prefix>.*/repos/[^/]+/[^/]+)/(?:pulls|issues)/(?P<number>\d+)(?:/.*)?$"
)


def _canonical_rest_base(rest_base: str) -> str:
    parsed = urlsplit(rest_base.strip())
    scheme = (parsed.scheme or "https").lower()
    host = (parsed.hostname or "").lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = f":{parsed.port}" if parsed.port is not None else ""
    path = parsed.path.rstrip("/")
    return f"{scheme}://{host}{port}{path}"


def _identity_fingerprint(token: ResolvedToken) -> str:
    material = f"{token.auth_kind}\0{token.account.strip().casefold()}\0{token.value}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def _header_get(headers: dict[str, str], name: str) -> str:
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return value.strip()
    return ""


def _parse_nonneg_int(raw: str) -> int | None:
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value >= 0 else None


def _parse_retry_after_seconds(raw: str, *, wall_now: float) -> float | None:
    if not raw:
        return None
    try:
        seconds = float(raw)
        if math.isfinite(seconds) and seconds >= 0:
            return seconds
    except ValueError:
        pass
    try:
        parsed = email.utils.parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError):
        return None
    if parsed is None:
        return None
    return max(0.0, parsed.timestamp() - wall_now)


def _is_rate_limit_response(
    status: int, resp_headers: dict[str, str], payload: Any,
) -> bool:
    if status == 429:
        return True
    if status != 403:
        return False
    remaining = _parse_nonneg_int(_header_get(resp_headers, "x-ratelimit-remaining"))
    if remaining == 0:
        return True
    if _header_get(resp_headers, "retry-after"):
        return True
    if isinstance(payload, dict):
        msg = str(payload.get("message") or "").lower()
        if "rate limit" in msg:
            return True
    return False


def _serialized_payload_bytes(payload: Any) -> int | None:
    try:
        encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError):
        return None
    return len(encoded)


def _parent_pr_url(url: str) -> str | None:
    parsed = urlsplit(url)
    match = _PR_SUBPATH_RE.match(parsed.path)
    if not match:
        return None
    prefix = match.group("prefix")
    number = match.group("number")
    return f"{parsed.scheme}://{parsed.netloc}{prefix}/pulls/{number}"


def _parse_env_int(name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    if minimum <= value <= maximum:
        return value
    return default


@dataclass(frozen=True)
class RestBudgetConfig:
    """Configuration for bounded GitHub REST request budgeting and ETag caching."""

    max_requests: int = 5000
    window_seconds: float = 3600.0
    watch_reserve: int = 500
    max_cache_entries: int = 256
    max_entry_bytes: int = 524_288
    max_identities: int = 64
    default_cooldown_seconds: float = 60.0
    max_cooldown_seconds: float = 3600.0

    def __post_init__(self) -> None:
        if type(self.max_requests) is not int or self.max_requests < 1:
            raise ValueError("max_requests must be a positive integer")
        if not math.isfinite(self.window_seconds) or self.window_seconds <= 0:
            raise ValueError("window_seconds must be a positive finite number")
        if type(self.watch_reserve) is not int or self.watch_reserve < 0:
            raise ValueError("watch_reserve must be a non-negative integer")
        if self.watch_reserve >= self.max_requests and self.max_requests > 1:
            raise ValueError("watch_reserve must be strictly less than max_requests")
        if self.max_requests == 1 and self.watch_reserve > 1:
            raise ValueError("watch_reserve cannot exceed max_requests")
        if type(self.max_cache_entries) is not int or self.max_cache_entries < 1:
            raise ValueError("max_cache_entries must be a positive integer")
        if type(self.max_entry_bytes) is not int or self.max_entry_bytes < 1:
            raise ValueError("max_entry_bytes must be a positive integer")
        if type(self.max_identities) is not int or self.max_identities < 1:
            raise ValueError("max_identities must be a positive integer")
        if not math.isfinite(self.default_cooldown_seconds) or self.default_cooldown_seconds <= 0:
            raise ValueError("default_cooldown_seconds must be positive")
        if not math.isfinite(self.max_cooldown_seconds) or self.max_cooldown_seconds <= 0:
            raise ValueError("max_cooldown_seconds must be positive")

    @classmethod
    def from_env(cls) -> RestBudgetConfig:
        max_requests = _parse_env_int(
            BUDGET_MAX_REQUESTS_ENV, 5000, minimum=1, maximum=100_000,
        )
        default_reserve = min(500, max(0, max_requests - 1)) if max_requests > 1 else 0
        raw_reserve = _parse_env_int(
            BUDGET_WATCH_RESERVE_ENV, default_reserve, minimum=0, maximum=max_requests,
        )
        watch_reserve = (
            min(raw_reserve, max(0, max_requests - 1))
            if max_requests > 1
            else min(raw_reserve, 1)
        )
        return cls(max_requests=max_requests, watch_reserve=watch_reserve)


class RestBudgetExceededError(ProtocolError):
    """Typed transient denial when REST budget, watch reserve, or cooldown blocks a read."""

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        lane: RestLane,
        http_status: int = 429,
        retry_after_s: float | None = None,
        remaining: int = 0,
        watch_reserve: int = 0,
    ) -> None:
        super().__init__(message, transient=True, http_status=http_status)
        self.reason = reason
        self.lane = lane
        self.retry_after_s = retry_after_s
        self.remaining = remaining
        self.watch_reserve = watch_reserve


@dataclass(frozen=True)
class _CacheEntry:
    etag: str
    payload: Any


@dataclass
class _IdentityBucket:
    rest_base: str
    identity_id: str
    window_charges: deque[float] = field(default_factory=deque)
    in_flight: int = 0
    server_limit: int | None = None
    server_remaining: int | None = None
    server_reset_at: float | None = None
    server_remaining_expires_mono: float | None = None
    event_seq: int = 0
    unobserved_charge_done_seqs: list[int] = field(default_factory=list)
    cooldown_until_mono: float | None = None
    requests_total: int = 0
    requests_charged: int = 0
    etag_hits: int = 0
    etag_misses: int = 0
    watch_requests: int = 0
    non_watch_requests: int = 0
    rate_limited_responses: int = 0
    watch_reserve_refusals: int = 0
    budget_exhausted_refusals: int = 0
    cooldown_refusals: int = 0
    last_used_mono: float = 0.0


class GitHubRestBudget:
    """Thread-safe, per-credential GitHub REST budget and conditional ETag cache."""

    def __init__(
        self,
        config: RestBudgetConfig | None = None,
        *,
        wall_clock: Callable[[], float] | None = None,
        monotonic_clock: Callable[[], float] | None = None,
    ) -> None:
        self._config = config or RestBudgetConfig()
        self._wall_clock = wall_clock or time.time
        self._mono_clock = monotonic_clock or (
            wall_clock if wall_clock is not None else time.monotonic
        )
        self._lock = threading.Lock()
        self._epoch = 0
        self._identity_capacity_refusals = 0
        self._buckets: dict[tuple[str, str], _IdentityBucket] = {}
        self._etag_cache: OrderedDict[
            tuple[tuple[str, str], str, str], _CacheEntry
        ] = OrderedDict()
        self._key_generations: dict[tuple[tuple[str, str], str, str], int] = {}
        self._in_flight_keys: dict[tuple[tuple[str, str], str, str], int] = {}

    @property
    def config(self) -> RestBudgetConfig:
        return self._config

    def reset(self) -> None:
        """Clear all cached ETags and budget counters safely against in-flight requests."""
        with self._lock:
            self._epoch += 1
            self._identity_capacity_refusals = 0
            self._buckets.clear()
            self._etag_cache.clear()
            self._key_generations.clear()
            self._in_flight_keys.clear()

    def _prune_bucket_locked(
        self, bucket: _IdentityBucket, mono_now: float, wall_now: float,
    ) -> None:
        cutoff = mono_now - self._config.window_seconds
        while bucket.window_charges and bucket.window_charges[0] <= cutoff:
            bucket.window_charges.popleft()
        if bucket.cooldown_until_mono is not None and mono_now >= bucket.cooldown_until_mono:
            bucket.cooldown_until_mono = None
        if bucket.server_reset_at is not None and wall_now >= bucket.server_reset_at:
            bucket.server_remaining = None
            bucket.server_reset_at = None
            bucket.server_remaining_expires_mono = None
            bucket.unobserved_charge_done_seqs.clear()
        elif (
            bucket.server_remaining_expires_mono is not None
            and mono_now >= bucket.server_remaining_expires_mono
        ):
            bucket.server_remaining = None
            bucket.server_remaining_expires_mono = None
            bucket.unobserved_charge_done_seqs.clear()

    def _cleanup_generation_locked(
        self, cache_key: tuple[tuple[str, str], str, str],
    ) -> None:
        if cache_key not in self._etag_cache and self._in_flight_keys.get(cache_key, 0) == 0:
            self._key_generations.pop(cache_key, None)

    def _prune_idle_identities_locked(self, mono_now: float, wall_now: float) -> None:
        if len(self._buckets) < self._config.max_identities:
            return
        idle: list[tuple[float, tuple[str, str]]] = []
        for ident_key, bucket in self._buckets.items():
            self._prune_bucket_locked(bucket, mono_now, wall_now)
            if (
                bucket.in_flight == 0
                and not bucket.window_charges
                and bucket.cooldown_until_mono is None
                and bucket.server_remaining is None
            ):
                idle.append((bucket.last_used_mono, ident_key))
        idle.sort()
        for _, ident_key in idle:
            if len(self._buckets) < self._config.max_identities:
                break
            self._buckets.pop(ident_key, None)
            self._drop_identity_cache_locked(ident_key)

    def _drop_identity_cache_locked(self, ident_key: tuple[str, str]) -> None:
        for cache_key in [k for k in self._etag_cache if k[0] == ident_key]:
            self._etag_cache.pop(cache_key, None)
        for cache_key in [k for k in self._key_generations if k[0] == ident_key]:
            if self._in_flight_keys.get(cache_key, 0) == 0:
                self._key_generations.pop(cache_key, None)

    def _bucket_locked(
        self,
        ident_key: tuple[str, str],
        mono_now: float,
        wall_now: float,
        *,
        lane: RestLane,
        enforce_capacity: bool,
    ) -> _IdentityBucket | None:
        bucket = self._buckets.get(ident_key)
        if bucket is None:
            self._prune_idle_identities_locked(mono_now, wall_now)
            if len(self._buckets) >= self._config.max_identities:
                if enforce_capacity:
                    self._identity_capacity_refusals += 1
                    raise RestBudgetExceededError(
                        "GitHub REST identity budget table is at capacity "
                        f"({self._config.max_identities} active identities)",
                        reason="identity_capacity_reached",
                        lane=lane,
                        http_status=429,
                        remaining=0,
                        watch_reserve=self._config.watch_reserve,
                    )
                return None
            bucket = _IdentityBucket(rest_base=ident_key[0], identity_id=ident_key[1][:12])
            self._buckets[ident_key] = bucket
        self._prune_bucket_locked(bucket, mono_now, wall_now)
        bucket.last_used_mono = mono_now
        return bucket

    def _effective_state_locked(
        self, bucket: _IdentityBucket,
    ) -> tuple[int, int, int, int]:
        local_used = len(bucket.window_charges)
        local_remaining = max(0, self._config.max_requests - local_used)
        srv_rem = bucket.server_remaining
        if srv_rem is not None:
            adjusted_srv = max(0, srv_rem - len(bucket.unobserved_charge_done_seqs))
            base_remaining = min(local_remaining, adjusted_srv)
        else:
            base_remaining = local_remaining
        effective_remaining = max(0, base_remaining - bucket.in_flight)
        effective_limit = (
            min(self._config.max_requests, bucket.server_limit)
            if bucket.server_limit is not None and bucket.server_limit > 0
            else self._config.max_requests
        )
        effective_reserve = (
            min(self._config.watch_reserve, max(0, effective_limit - 1))
            if effective_limit > 1
            else min(self._config.watch_reserve, effective_limit)
        )
        return local_used, local_remaining, effective_remaining, effective_reserve

    def _admit_locked(
        self,
        bucket: _IdentityBucket,
        *,
        lane: RestLane,
        enforce_budget: bool,
        enforce_cooldown: bool,
        mono_now: float,
    ) -> None:
        _, _, effective_remaining, effective_reserve = self._effective_state_locked(bucket)
        if (
            enforce_cooldown
            and bucket.cooldown_until_mono is not None
            and mono_now < bucket.cooldown_until_mono
        ):
            retry_after = max(0.0, bucket.cooldown_until_mono - mono_now)
            bucket.cooldown_refusals += 1
            raise RestBudgetExceededError(
                f"GitHub REST rate-limit cooldown active for {retry_after:.1f}s",
                reason="rate_limit_cooldown",
                lane=lane,
                http_status=429,
                retry_after_s=retry_after,
                remaining=0,
                watch_reserve=effective_reserve,
            )
        if not enforce_budget:
            bucket.in_flight += 1
            return
        if effective_remaining <= 0:
            bucket.budget_exhausted_refusals += 1
            raise RestBudgetExceededError(
                "GitHub REST request budget exhausted for this identity",
                reason="budget_exhausted",
                lane=lane,
                http_status=429,
                remaining=0,
                watch_reserve=effective_reserve,
            )
        if lane != "watch" and effective_remaining <= effective_reserve:
            bucket.watch_reserve_refusals += 1
            raise RestBudgetExceededError(
                f"GitHub REST non-watch read deferred to preserve watch reserve "
                f"({effective_remaining} remaining <= {effective_reserve} watch reserve)",
                reason="watch_reserve_protected",
                lane=lane,
                http_status=429,
                remaining=effective_remaining,
                watch_reserve=effective_reserve,
            )
        bucket.in_flight += 1

    def _update_rate_limit_headers_locked(
        self,
        bucket: _IdentityBucket,
        resp_headers: dict[str, str],
        *,
        req_start_seq: int,
        mono_now: float,
        wall_now: float,
    ) -> bool:
        resource = _header_get(resp_headers, "x-ratelimit-resource").lower()
        if resource and resource != "core":
            return False
        limit = _parse_nonneg_int(_header_get(resp_headers, "x-ratelimit-limit"))
        remaining = _parse_nonneg_int(_header_get(resp_headers, "x-ratelimit-remaining"))
        reset_raw = _parse_nonneg_int(_header_get(resp_headers, "x-ratelimit-reset"))
        reset_at = float(reset_raw) if reset_raw is not None and reset_raw > 0 else None
        if limit is not None and limit > 0:
            bucket.server_limit = limit
        if remaining is None:
            return False
        if reset_at is not None and reset_at <= wall_now:
            # Already-expired reset window; do not pin future reads on stale headers.
            return False
        # Only charges completed strictly before this request started are guaranteed
        # to be reflected in its observed server_remaining header.
        preserved = [s for s in bucket.unobserved_charge_done_seqs if s >= req_start_seq]
        if reset_at is not None:
            if bucket.server_reset_at is None or reset_at > bucket.server_reset_at:
                bucket.server_reset_at = reset_at
                bucket.server_remaining = remaining
                bucket.server_remaining_expires_mono = None
                bucket.unobserved_charge_done_seqs = preserved
            elif reset_at == bucket.server_reset_at:
                bucket.server_remaining = (
                    remaining
                    if bucket.server_remaining is None
                    else min(bucket.server_remaining, remaining)
                )
                bucket.unobserved_charge_done_seqs = preserved
            else:
                return False
            if remaining == 0:
                deadline = mono_now + max(1.0, reset_at - wall_now)
                if bucket.cooldown_until_mono is None or deadline > bucket.cooldown_until_mono:
                    bucket.cooldown_until_mono = deadline
            return True
        # No reset timestamp provided; bound validity so remaining=0 cannot block forever.
        bucket.server_remaining = (
            remaining
            if bucket.server_remaining is None
            else min(bucket.server_remaining, remaining)
        )
        bucket.server_remaining_expires_mono = mono_now + self._config.default_cooldown_seconds
        bucket.unobserved_charge_done_seqs = preserved
        return True

    def _apply_rate_limit_cooldown_locked(
        self,
        bucket: _IdentityBucket,
        resp_headers: dict[str, str],
        *,
        mono_now: float,
        wall_now: float,
    ) -> float:
        retry_after_s = _parse_retry_after_seconds(
            _header_get(resp_headers, "retry-after"), wall_now=wall_now,
        )
        remaining = _parse_nonneg_int(_header_get(resp_headers, "x-ratelimit-remaining"))
        reset_raw = _parse_nonneg_int(_header_get(resp_headers, "x-ratelimit-reset"))
        provider_deltas: list[float] = []
        if retry_after_s is not None:
            provider_deltas.append(max(1.0, retry_after_s))
        if remaining == 0 and reset_raw is not None and reset_raw > wall_now:
            provider_deltas.append(max(1.0, float(reset_raw) - wall_now))
        if provider_deltas:
            delay_s = max(provider_deltas)
        else:
            delay_s = min(self._config.default_cooldown_seconds, self._config.max_cooldown_seconds)
        new_deadline = mono_now + delay_s
        if bucket.cooldown_until_mono is None or new_deadline > bucket.cooldown_until_mono:
            bucket.cooldown_until_mono = new_deadline
        return max(0.0, bucket.cooldown_until_mono - mono_now)

    def _invalidate_url_locked(self, ident_key: tuple[str, str], url: str) -> None:
        targets = {url}
        parent = _parent_pr_url(url)
        if parent is not None:
            targets.add(parent)
        affected: set[tuple[tuple[str, str], str, str]] = set()
        for cache_key in list(self._etag_cache):
            if cache_key[0] == ident_key and cache_key[1] in targets:
                self._etag_cache.pop(cache_key, None)
                affected.add(cache_key)
        for cache_key in list(self._key_generations):
            if cache_key[0] == ident_key and cache_key[1] in targets:
                affected.add(cache_key)
        for cache_key in affected:
            if self._in_flight_keys.get(cache_key, 0) > 0:
                self._key_generations[cache_key] = self._key_generations.get(cache_key, 0) + 1
            else:
                self._key_generations.pop(cache_key, None)

    def _store_etag_locked(
        self, cache_key: tuple[tuple[str, str], str, str], etag: str, payload: Any,
    ) -> None:
        if not etag or len(etag) > _MAX_ETAG_CHARS:
            self._etag_cache.pop(cache_key, None)
            self._cleanup_generation_locked(cache_key)
            return
        size = _serialized_payload_bytes(payload)
        if size is None or size > self._config.max_entry_bytes:
            self._etag_cache.pop(cache_key, None)
            self._cleanup_generation_locked(cache_key)
            return
        self._etag_cache[cache_key] = _CacheEntry(etag=etag, payload=copy.deepcopy(payload))
        self._etag_cache.move_to_end(cache_key)
        while len(self._etag_cache) > self._config.max_cache_entries:
            evicted_key, _ = self._etag_cache.popitem(last=False)
            self._cleanup_generation_locked(evicted_key)

    def request_json(
        self,
        method: str,
        url: str,
        *,
        rest_base: str,
        token: ResolvedToken,
        headers: dict[str, str],
        json_body: Any | None = None,
        accept: str = "application/vnd.github+json",
        lane: RestLane = "read",
        enforce_budget: bool | None = None,
        enforce_cooldown: bool | None = None,
        http_call: HttpJsonCall = http_json_request,
    ) -> tuple[int, Any]:
        """Execute one GitHub REST JSON request with ETag caching and budget enforcement."""
        upper_method = method.upper()
        is_get = upper_method == "GET"
        should_enforce = is_get if enforce_budget is None else enforce_budget
        should_enforce_cooldown = True if enforce_cooldown is None else enforce_cooldown
        ident_key = (_canonical_rest_base(rest_base), _identity_fingerprint(token))
        cache_key = (ident_key, url, accept.strip().lower())

        caller_supplied_conditional = bool(
            _header_get(headers, "if-none-match") or _header_get(headers, "if-modified-since")
        )
        cached_snapshot: _CacheEntry | None = None
        start_gen = 0
        req_start_seq = 0
        tracked_in_flight = False

        with self._lock:
            epoch = self._epoch
            mono_now = self._mono_clock()
            wall_now = self._wall_clock()
            bucket = self._bucket_locked(
                ident_key,
                mono_now,
                wall_now,
                lane=lane,
                enforce_capacity=should_enforce or should_enforce_cooldown,
            )
            if bucket is not None:
                self._admit_locked(
                    bucket,
                    lane=lane,
                    enforce_budget=should_enforce,
                    enforce_cooldown=should_enforce_cooldown,
                    mono_now=mono_now,
                )
                req_start_seq = bucket.event_seq
                bucket.event_seq += 1
                if is_get:
                    self._in_flight_keys[cache_key] = self._in_flight_keys.get(cache_key, 0) + 1
                    tracked_in_flight = True
                    if not caller_supplied_conditional:
                        cached_snapshot = self._etag_cache.get(cache_key)
                        if cached_snapshot is not None:
                            start_gen = self._key_generations.get(cache_key, 0)
                            self._key_generations.setdefault(cache_key, start_gen)

        req_headers = dict(headers)
        sent_etag = ""
        if cached_snapshot is not None:
            sent_etag = cached_snapshot.etag
            req_headers["If-None-Match"] = sent_etag

        def _release_key_in_flight_locked() -> None:
            if not tracked_in_flight:
                return
            remaining_if = self._in_flight_keys.get(cache_key, 0) - 1
            if remaining_if <= 0:
                self._in_flight_keys.pop(cache_key, None)
            else:
                self._in_flight_keys[cache_key] = remaining_if

        try:
            status, payload, resp_headers = http_call(
                upper_method,
                url,
                headers=req_headers,
                json_body=json_body,
            )
        except BaseException:
            with self._lock:
                if self._epoch == epoch:
                    _release_key_in_flight_locked()
                    self._cleanup_generation_locked(cache_key)
                    if ident_key in self._buckets:
                        mono_done = self._mono_clock()
                        wall_done = self._wall_clock()
                        b = self._buckets[ident_key]
                        b.in_flight = max(0, b.in_flight - 1)
                        b.requests_total += 1
                        b.requests_charged += 1
                        b.window_charges.append(mono_done)
                        if b.server_remaining is not None:
                            done_seq = b.event_seq
                            b.event_seq += 1
                            b.unobserved_charge_done_seqs.append(done_seq)
                        if lane == "watch":
                            b.watch_requests += 1
                        else:
                            b.non_watch_requests += 1
                        self._prune_bucket_locked(b, mono_done, wall_done)
            raise

        with self._lock:
            if self._epoch != epoch or ident_key not in self._buckets:
                if self._epoch == epoch:
                    _release_key_in_flight_locked()
                    self._cleanup_generation_locked(cache_key)
                if status == 304 and sent_etag and cached_snapshot is not None:
                    return 200, copy.deepcopy(cached_snapshot.payload)
                return status, payload

            _release_key_in_flight_locked()
            mono_done = self._mono_clock()
            wall_done = self._wall_clock()
            b = self._buckets[ident_key]
            b.in_flight = max(0, b.in_flight - 1)
            b.requests_total += 1
            if lane == "watch":
                b.watch_requests += 1
            else:
                b.non_watch_requests += 1
            self._prune_bucket_locked(b, mono_done, wall_done)
            obs_updated = self._update_rate_limit_headers_locked(
                b, resp_headers, req_start_seq=req_start_seq,
                mono_now=mono_done, wall_now=wall_done,
            )

            # 304 Not Modified never consumes primary quota (both budget- and caller-conditioned).
            if is_get and status == 304:
                if sent_etag and cached_snapshot is not None:
                    b.etag_hits += 1
                    if self._key_generations.get(cache_key, 0) == start_gen:
                        self._etag_cache[cache_key] = cached_snapshot
                        self._etag_cache.move_to_end(cache_key)
                        while len(self._etag_cache) > self._config.max_cache_entries:
                            evicted_key, _ = self._etag_cache.popitem(last=False)
                            self._cleanup_generation_locked(evicted_key)
                    self._cleanup_generation_locked(cache_key)
                    return 200, copy.deepcopy(cached_snapshot.payload)
                self._cleanup_generation_locked(cache_key)
                return status, payload

            # All non-304 responses consume quota.
            b.requests_charged += 1
            b.window_charges.append(mono_done)
            if not obs_updated and b.server_remaining is not None:
                done_seq = b.event_seq
                b.event_seq += 1
                b.unobserved_charge_done_seqs.append(done_seq)

            if _is_rate_limit_response(status, resp_headers, payload):
                b.rate_limited_responses += 1
                retry_after = self._apply_rate_limit_cooldown_locked(
                    b, resp_headers, mono_now=mono_done, wall_now=wall_done,
                )
                _, _, _, eff_reserve = self._effective_state_locked(b)
                self._cleanup_generation_locked(cache_key)
                if should_enforce or should_enforce_cooldown:
                    msg = (
                        f"GitHub REST rate limit exceeded (HTTP {status}); "
                        f"cooldown {retry_after:.1f}s"
                    )
                    raise RestBudgetExceededError(
                        msg,
                        reason="rate_limit_cooldown",
                        lane=lane,
                        http_status=status,
                        retry_after_s=retry_after,
                        remaining=0,
                        watch_reserve=eff_reserve,
                    )
                return status, payload

            if is_get:
                if status == 200:
                    b.etag_misses += 1
                    etag = _header_get(resp_headers, "etag")
                    if etag:
                        self._key_generations[cache_key] = (
                            self._key_generations.get(cache_key, 0) + 1
                        )
                        self._store_etag_locked(cache_key, etag, payload)
                    else:
                        self._etag_cache.pop(cache_key, None)
                        if self._in_flight_keys.get(cache_key, 0) > 0:
                            self._key_generations[cache_key] = (
                                self._key_generations.get(cache_key, 0) + 1
                            )
                        else:
                            self._key_generations.pop(cache_key, None)
                elif status in (401, 403, 404, 410):
                    self._etag_cache.pop(cache_key, None)
                    if self._in_flight_keys.get(cache_key, 0) > 0:
                        self._key_generations[cache_key] = (
                            self._key_generations.get(cache_key, 0) + 1
                        )
                    else:
                        self._key_generations.pop(cache_key, None)
                else:
                    self._cleanup_generation_locked(cache_key)
            elif 200 <= status < 300:
                self._invalidate_url_locked(ident_key, url)

            return status, payload

    def status(self) -> dict[str, Any]:
        """Return an honest, secret-free snapshot of current REST budget and ETag usage."""
        with self._lock:
            mono_now = self._mono_clock()
            wall_now = self._wall_clock()
            totals = {
                "requests_total": 0,
                "requests_charged": 0,
                "etag_hits": 0,
                "etag_misses": 0,
                "watch_requests": 0,
                "non_watch_requests": 0,
                "rate_limited_responses": 0,
                "watch_reserve_refusals": 0,
                "budget_exhausted_refusals": 0,
                "cooldown_refusals": 0,
                "identity_capacity_refusals": self._identity_capacity_refusals,
            }
            identities: list[dict[str, Any]] = []
            for bucket in self._buckets.values():
                self._prune_bucket_locked(bucket, mono_now, wall_now)
                local_used, local_remaining, effective_remaining, effective_reserve = (
                    self._effective_state_locked(bucket)
                )
                cooldown_until = bucket.cooldown_until_mono
                cooldown_remaining_s = (
                    round(max(0.0, cooldown_until - mono_now), 3)
                    if cooldown_until is not None and mono_now < cooldown_until
                    else 0.0
                )
                totals["requests_total"] += bucket.requests_total
                totals["requests_charged"] += bucket.requests_charged
                totals["etag_hits"] += bucket.etag_hits
                totals["etag_misses"] += bucket.etag_misses
                totals["watch_requests"] += bucket.watch_requests
                totals["non_watch_requests"] += bucket.non_watch_requests
                totals["rate_limited_responses"] += bucket.rate_limited_responses
                totals["watch_reserve_refusals"] += bucket.watch_reserve_refusals
                totals["budget_exhausted_refusals"] += bucket.budget_exhausted_refusals
                totals["cooldown_refusals"] += bucket.cooldown_refusals
                identities.append({
                    "identity_id": bucket.identity_id,
                    "rest_base": bucket.rest_base,
                    "local_used": local_used,
                    "local_remaining": local_remaining,
                    "effective_remaining": effective_remaining,
                    "watch_reserve": effective_reserve,
                    "watch_reserve_active": effective_remaining <= effective_reserve,
                    "server_limit": bucket.server_limit,
                    "server_remaining": bucket.server_remaining,
                    "server_reset_at": bucket.server_reset_at,
                    "cooldown_active": cooldown_remaining_s > 0.0,
                    "cooldown_remaining_s": cooldown_remaining_s,
                    "in_flight": bucket.in_flight,
                    "etag_hits": bucket.etag_hits,
                    "requests_charged": bucket.requests_charged,
                })
            observed = (
                totals["requests_total"] > 0
                or totals["watch_reserve_refusals"] > 0
                or totals["budget_exhausted_refusals"] > 0
                or totals["cooldown_refusals"] > 0
                or totals["identity_capacity_refusals"] > 0
            )
            return {
                "protocol": PROTOCOL,
                "scope": "process-local-per-credential-rest",
                "covers": "github_protocol_driver._rest",
                "observed": observed,
                "configured": {
                    "max_requests": self._config.max_requests,
                    "window_seconds": self._config.window_seconds,
                    "watch_reserve": self._config.watch_reserve,
                    "max_cache_entries": self._config.max_cache_entries,
                },
                "cache_entries": len(self._etag_cache),
                "identities_tracked": len(identities),
                "totals": totals,
                "identities": identities,
            }


def normalize_github_rest_pull(
    repo: str, number: int, status: int, payload: Any,
) -> dict[str, Any]:
    """Normalize a GitHub REST ``GET /repos/{owner}/{name}/pulls/{number}`` response."""
    if status != 200 or not isinstance(payload, dict):
        detail = ""
        if isinstance(payload, dict) and isinstance(payload.get("message"), str):
            detail = f": {payload['message'].strip()}"
        raise ProtocolError(
            f"GitHub REST PR #{number} read failed (HTTP {status}){detail}",
            transient=is_transient_status(status),
            http_status=status,
        )
    raw_head = payload.get("head")
    raw_base = payload.get("base")
    head: dict[str, Any] = raw_head if isinstance(raw_head, dict) else {}
    base: dict[str, Any] = raw_base if isinstance(raw_base, dict) else {}
    raw_state = str(payload.get("state") or "open").lower()
    merged = bool(payload.get("merged", False)) or bool(payload.get("merged_at"))
    pr_state = "closed" if merged or raw_state == "closed" else "open"
    return {
        "repo": repo,
        "number": int(payload.get("number") or number),
        "state": pr_state,
        "merged": merged,
        "draft": bool(payload.get("draft", False)),
        "title": str(payload.get("title") or ""),
        "head_sha": str(head.get("sha") or ""),
        "base_sha": str(base.get("sha") or ""),
        "mergeable_state": str(payload.get("mergeable_state") or ""),
        "updated_at": str(payload.get("updated_at") or ""),
        "provider": "github",
        "transport": "direct-github-rest",
    }


__all__ = [
    "BUDGET_MAX_REQUESTS_ENV",
    "BUDGET_WATCH_RESERVE_ENV",
    "PROTOCOL",
    "GitHubRestBudget",
    "RestBudgetConfig",
    "RestBudgetExceededError",
    "RestLane",
    "normalize_github_rest_pull",
]
