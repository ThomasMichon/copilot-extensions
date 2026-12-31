"""Declarative webhook-to-action relay dispatcher for verified forge webhooks.

Evaluates explicit per-target rules against HMAC-verified inbound webhook
payloads (GitHub and Gitea) and dispatches bounded, coalesced, rate-limited
outbound ``repository_dispatch`` or ``workflow_dispatch`` triggers on a
background worker pool so webhook HTTP handlers never block on outbound calls.
"""

from __future__ import annotations

import json
import logging
import queue
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from agent_procutil import no_window_kwargs

from .webhook_relay_config import (
    MAX_CLIENT_PAYLOAD_KEYS as MAX_CLIENT_PAYLOAD_KEYS,
)
from .webhook_relay_config import (
    MAX_RELAY_CONFIG_BYTES as MAX_RELAY_CONFIG_BYTES,
)
from .webhook_relay_config import (
    MAX_RULES as MAX_RULES,
)
from .webhook_relay_config import (
    SUPPORTED_PAYLOAD_FIELDS as SUPPORTED_PAYLOAD_FIELDS,
)
from .webhook_relay_config import (
    VALID_AUTH_SCHEMES as VALID_AUTH_SCHEMES,
)
from .webhook_relay_config import (
    VALID_DISPATCH_KINDS as VALID_DISPATCH_KINDS,
)
from .webhook_relay_config import (
    VALID_PROVIDERS as VALID_PROVIDERS,
)
from .webhook_relay_config import (
    WEBHOOK_RELAY_SCHEMA as WEBHOOK_RELAY_SCHEMA,
)
from .webhook_relay_config import (
    RelayAuthScheme as RelayAuthScheme,
)
from .webhook_relay_config import (
    RelayDispatchKind as RelayDispatchKind,
)
from .webhook_relay_config import (
    RelayProvider as RelayProvider,
)
from .webhook_relay_config import (
    WebhookEventFacts as WebhookEventFacts,
)
from .webhook_relay_config import (
    WebhookRelayConfig as WebhookRelayConfig,
)
from .webhook_relay_config import (
    WebhookRelayDispatch as WebhookRelayDispatch,
)
from .webhook_relay_config import (
    WebhookRelayError as WebhookRelayError,
)
from .webhook_relay_config import (
    WebhookRelayMatch as WebhookRelayMatch,
)
from .webhook_relay_config import (
    WebhookRelayRule as WebhookRelayRule,
)
from .webhook_relay_config import (
    build_relay_auth_header as build_relay_auth_header,
)
from .webhook_relay_config import (
    extract_webhook_facts as extract_webhook_facts,
)
from .webhook_relay_config import (
    load_webhook_relay_config as load_webhook_relay_config,
)
from .webhook_relay_config import (
    resolve_relay_api_base as resolve_relay_api_base,
)

LOG = logging.getLogger(__name__)
MAX_RESPONSE_BYTES = 65_536
MAX_DELIVERY_HISTORY = 2048

RelayAdmissionStatus = Literal[
    "queued",
    "dry_run",
    "duplicate_delivery",
    "coalesced",
    "rate_limited",
    "queue_full",
    "closed",
]


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str,
    ) -> None:
        raise WebhookRelayError(f"webhook relay redirect refused (HTTP {code})")


def _extract_payload_map(
    rule: WebhookRelayRule,
    facts: WebhookEventFacts,
) -> dict[str, Any]:
    values: dict[str, Any] = dict(rule.dispatch.static_payload)
    extracted: dict[str, Any] = {
        "pull_request_number": facts.pull_request_number,
        "head_sha": facts.head_sha,
        "review_commit_id": facts.review_commit_id,
        "base_ref": facts.base_ref,
        "review_state": facts.review_state,
        "review_id": facts.review_id,
        "actor": facts.actor,
        "event": facts.event,
        "action": facts.action,
        "delivery_id": facts.delivery_id,
        "repository": facts.repository,
    }
    for field in rule.dispatch.payload_fields:
        val = extracted.get(field)
        if val is not None:
            values[field] = val
    if len(values) > MAX_CLIENT_PAYLOAD_KEYS:
        raise WebhookRelayError("relay payload exceeds maximum top-level properties")
    return values


def build_dispatch_request(
    rule: WebhookRelayRule,
    facts: WebhookEventFacts,
) -> tuple[str, dict[str, Any], dict[str, str]]:
    """Build `(url, json_body, headers_without_auth)` for one matched relay rule."""
    owner, repo = rule.dispatch.repository.split("/", 1)
    q_owner = urllib.parse.quote(owner, safe="")
    q_repo = urllib.parse.quote(repo, safe="")
    payload_map = _extract_payload_map(rule, facts)

    if rule.dispatch.provider == "github":
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
            "User-Agent": "agent-pull-requests-webhook-relay/1",
        }
    else:
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "agent-pull-requests-webhook-relay/1",
        }

    if rule.dispatch.kind == "repository_dispatch":
        url = f"{rule.dispatch.api_base}/repos/{q_owner}/{q_repo}/dispatches"
        body: dict[str, Any] = {
            "event_type": rule.dispatch.event_type,
            "client_payload": payload_map,
        }
        return url, body, headers

    q_workflow = urllib.parse.quote(str(rule.dispatch.workflow_id), safe="")
    url = (
        f"{rule.dispatch.api_base}/repos/{q_owner}/{q_repo}"
        f"/actions/workflows/{q_workflow}/dispatches"
    )
    inputs = {
        key: ("true" if val else "false") if isinstance(val, bool) else str(val)
        for key, val in payload_map.items()
    }
    body = {"ref": rule.dispatch.ref, "inputs": inputs}
    return url, body, headers


def resolve_relay_token(rule: WebhookRelayRule, timeout: float) -> str:
    """Resolve outbound dispatch credentials from the rule's explicit credential_command."""
    if not rule.dispatch.credential_command:
        raise WebhookRelayError("no credential_command configured for relay rule")
    try:
        proc = subprocess.run(  # noqa: S603
            list(rule.dispatch.credential_command),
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
        raise WebhookRelayError("relay credential_command timed out or failed") from None
    if proc.returncode != 0:
        raise WebhookRelayError("relay credential_command exited non-zero")
    raw = str(proc.stdout or "").strip()
    if not raw:
        raise WebhookRelayError("relay credential_command returned empty output")
    if raw.startswith("{"):
        try:
            doc = json.loads(raw)
        except ValueError:
            raise WebhookRelayError("relay credential_command returned invalid JSON") from None
        if not isinstance(doc, Mapping) or not isinstance(doc.get("token"), str):
            raise WebhookRelayError("relay credential_command JSON missing token string")
        raw = doc["token"].strip()
    if not raw:
        raise WebhookRelayError("relay credential_command returned empty token")
    return raw


@dataclass(frozen=True)
class RelayAdmission:
    """Non-secret synchronous admission result returned to the webhook HTTP handler."""

    rule_id: str
    status: RelayAdmissionStatus
    kind: str
    repository: str
    event_type: str | None = None
    workflow_id: str | None = None

    def to_public_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "rule_id": self.rule_id,
            "status": self.status,
            "kind": self.kind,
            "repository": self.repository,
        }
        if self.event_type is not None:
            out["event_type"] = self.event_type
        if self.workflow_id is not None:
            out["workflow_id"] = self.workflow_id
        return out


@dataclass(frozen=True)
class RelayDeliveryOutcome:
    """Outcome emitted after a background relay dispatch attempt settles."""

    rule_id: str
    target: str
    delivery_id: str | None
    ok: bool
    http_status: int | None
    error: str | None
    attempts: int


@dataclass(frozen=True)
class _QueuedDispatch:
    rule: WebhookRelayRule
    facts: WebhookEventFacts
    delivery_key: tuple[str, str] | None
    coalesce_key: tuple[str, str, int | None, str | None] | None
    prior_coalesce: float | None
    admitted_at: float


class WebhookRelayDispatcher:
    """Bounded background dispatcher with delivery dedup, coalescing, and egress rate limiting."""

    def __init__(
        self,
        config: WebhookRelayConfig,
        *,
        token_provider: Callable[[WebhookRelayRule, float], str] | None = None,
        opener: urllib.request.OpenerDirector | None = None,
        clock: Callable[[], float] | None = None,
        on_outcome: Callable[[RelayDeliveryOutcome], None] | None = None,
    ) -> None:
        self.config = config
        self._token_provider = token_provider or resolve_relay_token
        self._opener = opener
        self._clock = clock or time.monotonic
        self._on_outcome = on_outcome
        self._lock = threading.Lock()
        self._closed = False
        self._shutdown_done = threading.Event()
        self._stop = threading.Event()
        self._queue: queue.Queue[_QueuedDispatch | None] = queue.Queue(
            maxsize=config.max_queue_size
        )
        self._workers: list[threading.Thread] = []
        self._seen_deliveries: OrderedDict[tuple[str, str], float] = OrderedDict()
        self._coalesce_ts: OrderedDict[
            tuple[str, str, int | None, str | None], float
        ] = OrderedDict()
        self._egress_windows: dict[str, deque[float]] = {}
        self._pending_counts: dict[str, int] = {}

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

    def _ensure_workers_locked(self) -> None:
        if self._workers:
            return
        for idx in range(self.config.max_concurrent_dispatches):
            worker = threading.Thread(
                target=self._worker_loop,
                name=f"webhook-relay-{idx}",
                daemon=True,
            )
            worker.start()
            self._workers.append(worker)

    def _prune_egress_window_locked(self, rule_id: str, now: float) -> deque[float]:
        window = self._egress_windows.setdefault(rule_id, deque())
        cutoff = now - 60.0
        while window and window[0] <= cutoff:
            window.popleft()
        return window

    def _admit_rule_locked(
        self,
        rule: WebhookRelayRule,
        facts: WebhookEventFacts,
    ) -> tuple[
        RelayAdmissionStatus,
        tuple[str, str] | None,
        tuple[str, str, int | None, str | None] | None,
        float | None,
        float,
    ]:
        now = self._clock()
        delivery_key = (
            (rule.id, facts.delivery_id) if facts.delivery_id is not None else None
        )
        # Only coalesce by PR/head identity when at least one of those fields is present;
        # non-PR events must not collapse onto a shared (None, None) bucket.
        coalesce_key = (
            (rule.id, facts.target, facts.pull_request_number, facts.head_sha)
            if (facts.pull_request_number is not None or facts.head_sha is not None)
            else None
        )
        prior_coalesce = (
            self._coalesce_ts.get(coalesce_key) if coalesce_key is not None else None
        )

        if self._closed:
            return "closed", delivery_key, coalesce_key, prior_coalesce, now

        if delivery_key is not None and delivery_key in self._seen_deliveries:
            self._seen_deliveries.move_to_end(delivery_key)
            return "duplicate_delivery", delivery_key, coalesce_key, prior_coalesce, now

        if (
            coalesce_key is not None
            and rule.dispatch.cooldown_seconds > 0
            and prior_coalesce is not None
            and (now - prior_coalesce) < rule.dispatch.cooldown_seconds
        ):
            return "coalesced", delivery_key, coalesce_key, prior_coalesce, now

        window = self._prune_egress_window_locked(rule.id, now)
        pending = self._pending_counts.get(rule.id, 0)
        if len(window) + pending >= rule.dispatch.max_dispatches_per_minute:
            return "rate_limited", delivery_key, coalesce_key, prior_coalesce, now

        if delivery_key is not None:
            self._seen_deliveries[delivery_key] = now
            self._seen_deliveries.move_to_end(delivery_key)
            while len(self._seen_deliveries) > MAX_DELIVERY_HISTORY:
                self._seen_deliveries.popitem(last=False)

        if coalesce_key is not None:
            self._coalesce_ts[coalesce_key] = now
            self._coalesce_ts.move_to_end(coalesce_key)
            while len(self._coalesce_ts) > MAX_DELIVERY_HISTORY:
                self._coalesce_ts.popitem(last=False)

        if rule.dispatch.dry_run:
            window.append(now)
            return "dry_run", delivery_key, coalesce_key, prior_coalesce, now

        self._pending_counts[rule.id] = pending + 1
        return "queued", delivery_key, coalesce_key, prior_coalesce, now

    def _release_reservation_locked(
        self,
        delivery_key: tuple[str, str] | None,
        coalesce_key: tuple[str, str, int | None, str | None] | None,
        prior_coalesce: float | None,
        admitted_at: float,
    ) -> None:
        if delivery_key is not None and self._seen_deliveries.get(delivery_key) == admitted_at:
            self._seen_deliveries.pop(delivery_key, None)
        if coalesce_key is not None and self._coalesce_ts.get(coalesce_key) == admitted_at:
            if prior_coalesce is None:
                self._coalesce_ts.pop(coalesce_key, None)
            else:
                self._coalesce_ts[coalesce_key] = prior_coalesce

    def _decrement_pending_locked(self, rule_id: str) -> None:
        remaining = self._pending_counts.get(rule_id, 0) - 1
        if remaining > 0:
            self._pending_counts[rule_id] = remaining
        else:
            self._pending_counts.pop(rule_id, None)

    def submit(
        self,
        target: str,
        event: str,
        delivery_id: str | None,
        raw_body: bytes,
    ) -> list[RelayAdmission]:
        """Evaluate matching rules for one verified webhook and enqueue non-blocking dispatches."""
        rules = self.config.rules_for_target(target)
        if not rules:
            return []
        try:
            decoded = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return []
        if not isinstance(decoded, Mapping):
            return []
        facts = extract_webhook_facts(target, event, delivery_id, decoded)
        admissions: list[RelayAdmission] = []
        for rule in rules:
            if not rule.match.matches(facts):
                continue
            with self._lock:
                status, delivery_key, coalesce_key, prior_coalesce, admitted_at = (
                    self._admit_rule_locked(rule, facts)
                )
                if status == "queued":
                    queued = _QueuedDispatch(
                        rule=rule,
                        facts=facts,
                        delivery_key=delivery_key,
                        coalesce_key=coalesce_key,
                        prior_coalesce=prior_coalesce,
                        admitted_at=admitted_at,
                    )
                    try:
                        self._queue.put_nowait(queued)
                    except queue.Full:
                        self._decrement_pending_locked(rule.id)
                        self._release_reservation_locked(
                            delivery_key, coalesce_key, prior_coalesce, admitted_at
                        )
                        status = "queue_full"
                    else:
                        self._ensure_workers_locked()
            admissions.append(
                RelayAdmission(
                    rule_id=rule.id,
                    status=status,
                    kind=rule.dispatch.kind,
                    repository=rule.dispatch.repository,
                    event_type=rule.dispatch.event_type,
                    workflow_id=rule.dispatch.workflow_id,
                )
            )
        return admissions

    def _acquire_egress_slot(self, rule: WebhookRelayRule) -> bool:
        with self._lock:
            now = self._clock()
            window = self._prune_egress_window_locked(rule.id, now)
            if len(window) >= rule.dispatch.max_dispatches_per_minute:
                return False
            window.append(now)
            return True

    def _emit_outcome(self, outcome: RelayDeliveryOutcome) -> None:
        if self._on_outcome is not None:
            try:
                self._on_outcome(outcome)
            except Exception:
                LOG.warning("webhook relay on_outcome callback failed", exc_info=True)

    def _execute_dispatch(self, queued: _QueuedDispatch) -> None:
        rule = queued.rule
        facts = queued.facts
        timeout = rule.dispatch.timeout_seconds

        # Phase 1: pre-send preparation (credential fetch + request construction).
        # Any failure here is provably unsent, so release dedup/cooldown reservations.
        try:
            token = self._token_provider(rule, timeout)
            auth_header = build_relay_auth_header(
                rule.dispatch.provider,
                token,
                auth_scheme=rule.dispatch.auth_scheme,
            )
            url, body_dict, headers = build_dispatch_request(rule, facts)
            headers["Authorization"] = auth_header
            data = json.dumps(body_dict, allow_nan=False, separators=(",", ":")).encode("utf-8")
            req = urllib.request.Request(  # noqa: S310
                url, data=data, method="POST", headers=headers
            )
        except (WebhookRelayError, ValueError, OSError) as exc:
            with self._lock:
                self._decrement_pending_locked(rule.id)
                self._release_reservation_locked(
                    queued.delivery_key,
                    queued.coalesce_key,
                    queued.prior_coalesce,
                    queued.admitted_at,
                )
            err_name = type(exc).__name__
            LOG.warning(
                "webhook relay rule=%s target=%s repo=%s pre-send failed (%s); "
                "reservation released",
                rule.id,
                facts.target,
                rule.dispatch.repository,
                err_name,
            )
            self._emit_outcome(
                RelayDeliveryOutcome(
                    rule_id=rule.id,
                    target=facts.target,
                    delivery_id=facts.delivery_id,
                    ok=False,
                    http_status=None,
                    error=err_name,
                    attempts=0,
                )
            )
            return

        # Phase 1b: if shutdown's drain deadline already elapsed while waiting for
        # credentials, abort before sending so no outbound POST starts post-shutdown.
        if self._stop.is_set():
            with self._lock:
                self._decrement_pending_locked(rule.id)
                self._release_reservation_locked(
                    queued.delivery_key,
                    queued.coalesce_key,
                    queued.prior_coalesce,
                    queued.admitted_at,
                )
            self._emit_outcome(
                RelayDeliveryOutcome(
                    rule_id=rule.id,
                    target=facts.target,
                    delivery_id=facts.delivery_id,
                    ok=False,
                    http_status=None,
                    error="shutdown_unsettled",
                    attempts=0,
                )
            )
            return

        # Phase 2: execution-time egress rate-limit gate (never holds lock across I/O).
        if not self._acquire_egress_slot(rule):
            with self._lock:
                self._decrement_pending_locked(rule.id)
                self._release_reservation_locked(
                    queued.delivery_key,
                    queued.coalesce_key,
                    queued.prior_coalesce,
                    queued.admitted_at,
                )
            LOG.warning(
                "webhook relay rule=%s target=%s repo=%s egress rate limit exceeded",
                rule.id,
                facts.target,
                rule.dispatch.repository,
            )
            self._emit_outcome(
                RelayDeliveryOutcome(
                    rule_id=rule.id,
                    target=facts.target,
                    delivery_id=facts.delivery_id,
                    ok=False,
                    http_status=None,
                    error="egress_rate_limited",
                    attempts=0,
                )
            )
            return

        with self._lock:
            self._decrement_pending_locked(rule.id)

        # Phase 3: single outbound POST attempt. Dispatch endpoints lack an idempotency
        # key, so ambiguous transport or 5xx errors are reported without blind reposting.
        http_status: int | None = None
        error_code: str | None = None
        ok = False
        try:
            opener = self._get_opener()
            with opener.open(req, timeout=timeout) as resp:
                resp.read(MAX_RESPONSE_BYTES)
                http_status = int(getattr(resp, "status", 204))
            if 200 <= http_status < 300:
                ok = True
            else:
                error_code = f"http_{http_status}"
        except urllib.error.HTTPError as exc:
            http_status = int(exc.code)
            error_code = f"http_{http_status}"
        except (WebhookRelayError, urllib.error.URLError, OSError, ValueError) as exc:
            error_code = type(exc).__name__

        if not ok:
            LOG.warning(
                "webhook relay rule=%s target=%s repo=%s dispatch failed (%s)",
                rule.id,
                facts.target,
                rule.dispatch.repository,
                error_code,
            )
        self._emit_outcome(
            RelayDeliveryOutcome(
                rule_id=rule.id,
                target=facts.target,
                delivery_id=facts.delivery_id,
                ok=ok,
                http_status=http_status,
                error=error_code,
                attempts=1,
            )
        )

    def _worker_loop(self) -> None:
        while True:
            try:
                item = self._queue.get(timeout=0.1)
            except queue.Empty:
                if self._stop.is_set():
                    return
                continue
            try:
                if item is None:
                    return
                self._execute_dispatch(item)
            except Exception:
                LOG.warning("webhook relay worker error", exc_info=True)
            finally:
                self._queue.task_done()

    def drain(self, timeout: float = 5.0) -> bool:
        """Wait up to ``timeout`` seconds for currently queued dispatches to settle."""
        deadline = time.monotonic() + max(0.0, timeout)
        with self._queue.all_tasks_done:
            while self._queue.unfinished_tasks:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._queue.all_tasks_done.wait(timeout=remaining)
        return True

    def close(self, timeout: float = 5.0) -> bool:
        """Close admission, drain accepted work within timeout, and return True iff settled."""
        deadline = time.monotonic() + max(0.1, timeout)
        with self._lock:
            first_closer = not self._closed
            self._closed = True
            workers = list(self._workers)
        if not first_closer:
            remaining = max(0.05, deadline - time.monotonic())
            if self._shutdown_done.wait(timeout=remaining):
                return True
            for worker in workers:
                worker.join(timeout=max(0.05, deadline - time.monotonic()))
            settled = all(not worker.is_alive() for worker in workers)
            if settled:
                self._shutdown_done.set()
            return settled

        # Drain accepted dispatches before signaling workers to exit so graceful
        # shutdown never silently discards already-acknowledged 202 work.
        self.drain(timeout=max(0.0, deadline - time.monotonic()))
        self._stop.set()
        unsettled: list[_QueuedDispatch] = []
        while True:
            try:
                leftover = self._queue.get_nowait()
            except queue.Empty:
                break
            self._queue.task_done()
            if leftover is not None:
                unsettled.append(leftover)
        for item in unsettled:
            with self._lock:
                self._decrement_pending_locked(item.rule.id)
                self._release_reservation_locked(
                    item.delivery_key,
                    item.coalesce_key,
                    item.prior_coalesce,
                    item.admitted_at,
                )
            LOG.warning(
                "webhook relay rule=%s target=%s delivery=%s unsettled on shutdown",
                item.rule.id,
                item.facts.target,
                item.facts.delivery_id,
            )
            self._emit_outcome(
                RelayDeliveryOutcome(
                    rule_id=item.rule.id,
                    target=item.facts.target,
                    delivery_id=item.facts.delivery_id,
                    ok=False,
                    http_status=None,
                    error="shutdown_unsettled",
                    attempts=0,
                )
            )
        for _ in workers:
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                break
        for worker in workers:
            worker.join(timeout=max(0.05, deadline - time.monotonic()))
        settled = all(not worker.is_alive() for worker in workers)
        if settled:
            self._shutdown_done.set()
        return settled
