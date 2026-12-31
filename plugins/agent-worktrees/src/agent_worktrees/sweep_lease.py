"""Bounded/cached lease-store inspection and conservative terminal task checks.

Prevents ``claims sweep`` from timing out on projects with dozens of legacy
``task`` or ``container`` claims by:
1. Caching settings resolution (and unconfigured/failing tiers) per sweep.
2. Prefetching existing remote lease refs once per ``(origin, ref_prefix)``
   for real :class:`GitLeaseStore` instances so absent legacy refs return
   ``None`` in O(1) without N sequential ``git ls-remote`` subprocesses.
3. Short-circuiting unreachable stores per origin for the rest of the sweep
   and enforcing a monotonic latency budget.
4. Conservatively settling eligible ``task`` claims via registered
   ``agent-dispatch`` claim providers only when ``completed`` or ``abandoned``
   is definitively confirmed without ambiguity.
"""

from __future__ import annotations

import logging
import re
import subprocess
import time
from typing import Any

from agent_procutil import no_window_kwargs

from . import (
    claim_providers,
    config as cfg,
    git_acquisition_budget,
    git_ops,
    lease_store as _lease_store_mod,
    obligations,
)

_REAL_GIT_LEASE_STORE = _lease_store_mod.GitLeaseStore

log = logging.getLogger(__name__)

_EXTERNALLY_DISCOVERABLE_KINDS: frozenset[str] = frozenset({"task"})
_SETTLED_DISPOSITIONS: frozenset[str] = frozenset(
    {obligations.AT_REST, obligations.RELEASED, obligations.ABANDONED}
)
_TERMINAL_TASK_STATES: frozenset[str] = frozenset({"completed", "abandoned"})
_DISPATCH_TASK_NAMESPACES: tuple[str, ...] = (
    "dispatch-task",
    "dispatch-local-task",
    "dispatch-central-task",
)
_EXPLICIT_TASK_NAMESPACES: tuple[str, ...] = (
    "dispatch-local-task",
    "dispatch-central-task",
)
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

#: Default per-sweep monotonic wall-time budgets so sweeps finish predictably.
DEFAULT_LEASE_BUDGET_SECONDS = 15.0
DEFAULT_TASK_BUDGET_SECONDS = 15.0
DEFAULT_PREFETCH_TIMEOUT_SECONDS = 8.0
DEFAULT_TASK_CALLBACK_TIMEOUT_SECONDS = 5.0

_UNAVAILABLE_DETAIL_TOKENS = (
    "unreachable",
    "timed out",
    "timeout",
    "connection refused",
    "connection failed",
    "not installed",
    "no claim provider",
    "declares no status_command",
    "failed to start",
    "cannot connect",
)


def _is_bare_uuid(ref: str) -> bool:
    return bool(_UUID_RE.fullmatch((ref or "").strip()))


def _provider_failure_is_transport_outage(response: dict[str, Any]) -> bool:
    """True when an unavailable response indicates the provider/coordinator cannot be reached."""
    text = " ".join(
        str(response.get(key) or "") for key in ("reason", "callback_error", "detail")
    ).lower()
    if any(token in text for token in _UNAVAILABLE_DETAIL_TOKENS):
        return True
    # Explicit-authority ambiguity on dispatch-task is per-ref, not a coordinator outage.
    if "explicit" in text or "ambiguous" in text or "authority" in text:
        return False
    return False


def _prefetch_remote_lease_refs(
    origin: str,
    ref_prefix: str,
    *,
    auth_args: list[str] | None = None,
    auth_remote: str | None = None,
    auth_cwd: str | None = None,
    timeout: float = DEFAULT_PREFETCH_TIMEOUT_SECONDS,
) -> set[str]:
    """List existing refs under ``ref_prefix/*`` in one bounded ``git ls-remote`` call."""
    resolved_auth: list[str] = list(auth_args) if auth_args is not None else []
    if auth_args is None and auth_remote and auth_cwd:
        resolved_auth = git_ops._auth_config_args(auth_remote, cwd=auth_cwd)
    env = git_ops.repository_identity_env()
    env.update({"GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"})
    cmd = ["git", *resolved_auth, "ls-remote", "--refs", origin, f"{ref_prefix}/*"]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=max(1.0, timeout),
        env=env,
        **no_window_kwargs(),
    )
    if proc.returncode != 0:
        raise RuntimeError(
            (proc.stderr or proc.stdout or f"git ls-remote exited {proc.returncode}").strip()
        )
    refs: set[str] = set()
    for line in proc.stdout.splitlines():
        parts = line.split("\t", 1)
        if len(parts) == 2 and parts[1].strip():
            refs.add(parts[1].strip())
    return refs


def read_lease_disposition(
    kind: str, ref: str, config: cfg.Config,
) -> obligations.Disposition | None:
    """Single-claim uncached best-effort read of a leaseable resource's disposition."""
    try:
        from . import lease_store

        if kind in _EXTERNALLY_DISCOVERABLE_KINDS:
            from . import task_claim_registry
            settings = task_claim_registry.load_task_claim_settings()
        else:
            from . import lease_config
            settings = lease_config.load_lease_settings()
        snapshot = lease_store.GitLeaseStore(settings).inspect(kind, ref)
    except Exception as exc:
        log.debug("lease disposition read for %s/%s degraded: %s", kind, ref, exc)
        return None
    if snapshot is None:
        return None
    return obligations.from_context(snapshot.record.context)


def task_claim_terminal(
    ref: str,
    *,
    timeout: float = DEFAULT_TASK_CALLBACK_TIMEOUT_SECONDS,
) -> bool | None:
    """Conservatively confirm whether a ``task`` claim is terminal via ``agent-dispatch``.

    Returns ``True`` ONLY when a registered ``agent-dispatch`` claim provider
    unambiguously confirms ``exists is True`` and ``state`` in
    ``{"completed", "abandoned"}``. Active, queued, claimed, suspended, failed,
    absent (404), unconfirmed, non-dispatch, or ambiguous refs return ``None``.
    """
    session = LeaseSweepSession(
        config=None,
        task_callback_timeout=timeout,
    )
    return session.task_provider_terminal(ref)


class LeaseSweepSession:
    """Per-sweep cache, unreachable short-circuit, and latency bound for lease + task probes."""

    def __init__(
        self,
        config: cfg.Config | None,
        *,
        lease_budget_seconds: float = DEFAULT_LEASE_BUDGET_SECONDS,
        task_budget_seconds: float = DEFAULT_TASK_BUDGET_SECONDS,
        prefetch_timeout_seconds: float = DEFAULT_PREFETCH_TIMEOUT_SECONDS,
        task_callback_timeout: float = DEFAULT_TASK_CALLBACK_TIMEOUT_SECONDS,
    ) -> None:
        self._config = config
        self._lease_budget = max(0.0, lease_budget_seconds)
        self._task_budget = max(0.0, task_budget_seconds)
        self._prefetch_timeout = max(0.5, prefetch_timeout_seconds)
        self._task_callback_timeout = max(0.5, task_callback_timeout)
        self._lease_started_at: float | None = None
        self._task_started_at: float | None = None

        # Tier -> cached LeaseSettings | None (None = unconfigured/failed).
        self._settings_cache: dict[str, Any] = {}
        self._settings_loaded: set[str] = set()
        # (origin, ref_prefix) -> unreachable flag.
        self._unreachable_origins: set[tuple[str, str]] = set()
        # (origin, ref_prefix) -> cached GitLeaseStore (reuses auth setup per sweep).
        self._stores: dict[tuple[str, str], Any] = {}
        # (origin, ref_prefix) -> prefetched existing refs set (when real GitLeaseStore).
        self._prefetched_refs: dict[tuple[str, str], set[str] | None] = {}
        # (kind, ref) -> cached disposition verdict.
        self._disposition_cache: dict[tuple[str, str], obligations.Disposition | None] = {}
        # (kind, ref) -> cached settled verdict.
        self._settled_cache: dict[tuple[str, str], bool | None] = {}

        # Registered claim providers discovered once per sweep.
        self._providers_discovered = False
        self._providers: dict[str, Any] = {}
        self._unavailable_namespaces: set[str] = set()
        self._task_terminal_cache: dict[str, bool | None] = {}

    def _lease_deadline(self) -> float:
        now = time.monotonic()
        if self._lease_started_at is None:
            self._lease_started_at = now
        return self._lease_started_at + self._lease_budget

    def _lease_budget_remaining(self) -> float:
        return self._lease_deadline() - time.monotonic()

    def _task_budget_remaining(self) -> float:
        now = time.monotonic()
        if self._task_started_at is None:
            self._task_started_at = now
        return self._task_budget - (now - self._task_started_at)

    def _load_settings(self, kind: str) -> Any | None:
        tier = "task" if kind in _EXTERNALLY_DISCOVERABLE_KINDS else "default"
        if tier in self._settings_loaded:
            return self._settings_cache.get(tier)
        self._settings_loaded.add(tier)
        deadline = self._lease_deadline()
        if deadline - time.monotonic() <= 0:
            self._settings_cache[tier] = None
            return None
        try:
            with git_acquisition_budget.acquisition_budget(deadline):
                if tier == "task":
                    from . import task_claim_registry
                    settings = task_claim_registry.load_task_claim_settings()
                else:
                    from . import lease_config
                    settings = lease_config.load_lease_settings()
        except Exception as exc:
            log.debug("lease settings resolution for tier %s degraded: %s", tier, exc)
            self._settings_cache[tier] = None
            return None
        self._settings_cache[tier] = settings
        return settings

    def _ensure_prefetched(
        self, store: Any, settings: Any, origin_key: tuple[str, str],
    ) -> set[str] | None:
        if origin_key in self._prefetched_refs:
            return self._prefetched_refs[origin_key]
        origin, ref_prefix = origin_key
        if not origin or not ref_prefix:
            self._prefetched_refs[origin_key] = None
            return None
        # Only prefetch for genuine GitLeaseStore instances; preserve test fakes
        # that implement only `.inspect(kind, ref)`.
        if type(store) is not _REAL_GIT_LEASE_STORE:
            self._prefetched_refs[origin_key] = None
            return None
        remaining = self._lease_budget_remaining()
        if remaining <= 0:
            self._unreachable_origins.add(origin_key)
            self._prefetched_refs[origin_key] = None
            return None
        try:
            refs = _prefetch_remote_lease_refs(
                origin,
                ref_prefix,
                auth_args=list(getattr(store, "_auth_args", ()) or ()),
                timeout=min(self._prefetch_timeout, remaining),
            )
        except Exception as exc:
            log.debug("lease ref prefetch for %s degraded: %s", origin, exc)
            self._unreachable_origins.add(origin_key)
            self._prefetched_refs[origin_key] = None
            return None
        self._prefetched_refs[origin_key] = refs
        return refs

    def _get_store(self, settings: Any, origin_key: tuple[str, str]) -> Any | None:
        if origin_key in self._stores:
            return self._stores[origin_key]
        deadline = self._lease_deadline()
        if deadline - time.monotonic() <= 0:
            self._unreachable_origins.add(origin_key)
            return None
        from . import lease_store
        try:
            with git_acquisition_budget.acquisition_budget(deadline):
                store = lease_store.GitLeaseStore(settings)
        except (lease_store.GitError, OSError, subprocess.TimeoutExpired) as exc:
            log.debug("lease store setup for %s degraded: %s", origin_key[0], exc)
            self._unreachable_origins.add(origin_key)
            return None
        self._stores[origin_key] = store
        if self._lease_budget_remaining() <= 0:
            self._unreachable_origins.add(origin_key)
            return None
        return store

    def lease_disposition(
        self, kind: str, ref: str,
    ) -> obligations.Disposition | None:
        cache_key = (kind, ref)
        if cache_key in self._disposition_cache:
            return self._disposition_cache[cache_key]
        if self._lease_budget_remaining() <= 0:
            self._disposition_cache[cache_key] = None
            return None
        settings = self._load_settings(kind)
        if settings is None:
            self._disposition_cache[cache_key] = None
            return None
        origin = str(getattr(settings, "origin", "") or "")
        ref_prefix = str(getattr(settings, "ref_prefix", "") or "")
        origin_key = (origin, ref_prefix)
        if origin_key in self._unreachable_origins:
            self._disposition_cache[cache_key] = None
            return None

        from . import lease_protocol, lease_store

        # Fast-path: if we already prefetched refs for this origin, avoid any
        # further store/network work when the expected ref is absent.
        if origin_key in self._prefetched_refs:
            existing = self._prefetched_refs[origin_key]
            if existing is not None:
                try:
                    expected_ref = lease_protocol.ref_for(
                        ref_prefix, lease_protocol.resource(kind, ref),
                    )
                except Exception:
                    self._disposition_cache[cache_key] = None
                    return None
                if expected_ref not in existing:
                    self._disposition_cache[cache_key] = None
                    return None

        try:
            store = self._get_store(settings, origin_key)
            if store is None or origin_key in self._unreachable_origins:
                self._disposition_cache[cache_key] = None
                return None
            existing = self._ensure_prefetched(store, settings, origin_key)
            if origin_key in self._unreachable_origins:
                self._disposition_cache[cache_key] = None
                return None
            if existing is not None:
                expected_ref = lease_protocol.ref_for(
                    ref_prefix, lease_protocol.resource(kind, ref),
                )
                if expected_ref not in existing:
                    self._disposition_cache[cache_key] = None
                    return None
            if self._lease_budget_remaining() <= 0:
                self._disposition_cache[cache_key] = None
                return None
            if type(store) is _REAL_GIT_LEASE_STORE:
                snapshot = store.inspect(kind, ref, deadline=self._lease_deadline())
            else:
                snapshot = store.inspect(kind, ref)
        except (
            lease_store.GitError,
            OSError,
            subprocess.TimeoutExpired,
        ) as exc:
            log.debug("lease store %s unreachable for %s/%s: %s", origin, kind, ref, exc)
            self._unreachable_origins.add(origin_key)
            self._disposition_cache[cache_key] = None
            return None
        except Exception as exc:
            log.debug("lease disposition read for %s/%s degraded: %s", kind, ref, exc)
            self._disposition_cache[cache_key] = None
            return None

        result = None if snapshot is None else obligations.from_context(snapshot.record.context)
        self._disposition_cache[cache_key] = result
        return result

    def _discover_providers(self) -> dict[str, Any]:
        if not self._providers_discovered:
            self._providers_discovered = True
            try:
                providers, _findings = claim_providers.discover_claim_providers()
                self._providers = dict(providers)
            except Exception as exc:
                log.debug("claim provider discovery degraded: %s", exc)
                self._providers = {}
        return self._providers

    def _probe_task_namespace(
        self, namespace: str, task_id: str,
    ) -> dict[str, Any] | None:
        if namespace in self._unavailable_namespaces:
            return None
        providers_map = self._discover_providers()
        if namespace not in providers_map:
            self._unavailable_namespaces.add(namespace)
            return None
        remaining = self._task_budget_remaining()
        if remaining <= 0:
            return None
        try:
            response = claim_providers.resolve_claim_status(
                f"{namespace}:{task_id}",
                timeout=min(self._task_callback_timeout, max(0.5, remaining)),
                providers=providers_map,
            )
        except Exception as exc:
            log.debug("task claim status for %s:%s degraded: %s", namespace, task_id, exc)
            self._unavailable_namespaces.add(namespace)
            return None
        if not isinstance(response, dict):
            return None
        if response.get("available") is not True:
            if _provider_failure_is_transport_outage(response):
                self._unavailable_namespaces.add(namespace)
            return response
        return response

    @staticmethod
    def _classify_provider_status(response: dict[str, Any] | None) -> str:
        """Map a provider response to 'terminal' | 'non-terminal' | 'absent' | 'unknown'."""
        if not isinstance(response, dict) or response.get("available") is not True:
            return "unknown"
        exists = response.get("exists")
        if exists is False:
            return "absent"
        if exists is not True:
            return "unknown"
        state = response.get("state")
        if not isinstance(state, str) or not state.strip():
            return "unknown"
        if state.strip().lower() in _TERMINAL_TASK_STATES:
            return "terminal"
        return "non-terminal"

    def _reconcile_unqualified_task(self, task_id: str) -> bool | None:
        """Reconcile an unqualified task id (bare UUID or legacy ``dispatch-task:``).

        Whenever explicit authority providers (``dispatch-local-task`` /
        ``dispatch-central-task``) are registered, require BOTH explicit
        authorities to confirm terminal state or confirmed absence rather than
        trusting an unqualified default response that can hide a live task at
        the other authority.
        """
        providers_map = self._discover_providers()
        explicit_present = [ns for ns in _EXPLICIT_TASK_NAMESPACES if ns in providers_map]
        if explicit_present:
            if len(explicit_present) != len(_EXPLICIT_TASK_NAMESPACES):
                return None
            classes = [
                self._classify_provider_status(
                    self._probe_task_namespace(ns, task_id),
                )
                for ns in _EXPLICIT_TASK_NAMESPACES
            ]
            if (
                len(classes) == len(_EXPLICIT_TASK_NAMESPACES)
                and "terminal" in classes
                and all(cls in ("terminal", "absent") for cls in classes)
            ):
                return True
            return None
        if "dispatch-task" in providers_map:
            primary = self._probe_task_namespace("dispatch-task", task_id)
            if self._classify_provider_status(primary) == "terminal":
                return True
        return None

    def task_provider_terminal(self, ref: str) -> bool | None:
        """Definitively confirm terminal ``completed``/``abandoned`` task state."""
        cleaned = (ref or "").strip()
        if not cleaned:
            return None
        if cleaned in self._task_terminal_cache:
            return self._task_terminal_cache[cleaned]

        verdict: bool | None = None
        split = claim_providers.split_namespaced_ref(cleaned)
        if split is not None:
            namespace, task_id = split
            if namespace in _EXPLICIT_TASK_NAMESPACES:
                status = self._classify_provider_status(
                    self._probe_task_namespace(namespace, task_id),
                )
                verdict = True if status == "terminal" else None
            elif namespace == "dispatch-task":
                verdict = self._reconcile_unqualified_task(task_id)
        elif _is_bare_uuid(cleaned):
            verdict = self._reconcile_unqualified_task(cleaned)

        self._task_terminal_cache[cleaned] = verdict
        return verdict

    def settled(self, kind: str, ref: str) -> bool | None:
        """Tri-state settled verdict for a leaseable claim within this sweep."""
        cache_key = (kind, ref)
        if cache_key in self._settled_cache:
            return self._settled_cache[cache_key]
        disposition = self.lease_disposition(kind, ref)
        if disposition in _SETTLED_DISPOSITIONS:
            self._settled_cache[cache_key] = True
            return True
        if kind == "task" and self.task_provider_terminal(ref) is True:
            self._settled_cache[cache_key] = True
            return True
        self._settled_cache[cache_key] = None
        return None
