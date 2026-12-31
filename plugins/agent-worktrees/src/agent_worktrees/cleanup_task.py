"""Conservative task-kind orphan journal reconciliation via agent-dispatch.

Distinguishes Dispatch wait-generation entries (``<32-hex-task-id>:<gen>``)
from Dispatch spawn reservations (``dispatch-task:<task-id>:<attempt>``) and
plain Dispatch task claims, consults the verified ``agent-dispatch`` claim
provider(s), and retires only entries affirmatively proven released/terminal.
Live, unknown, malformed, ambiguous, provenance-mismatched, or unavailable-
backend entries are always preserved.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from . import claim_providers, config as cfg

if TYPE_CHECKING:
    from .cleanup import ReclaimResult

_TASK_HEX_PAT = r"[0-9a-f]{32}"
_UUID_PAT = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_DISPATCH_NS_PAT = r"dispatch-(?:local-|central-)?task"

_CANONICAL_TASK_RE = re.compile(r"^cref1:task::(.+)\Z")
_SPAWN_RESERVATION_RE = re.compile(
    rf"^(?P<ns>{_DISPATCH_NS_PAT}):(?P<task>{_TASK_HEX_PAT}|{_UUID_PAT}):(?P<attempt>[1-9][0-9]*)\Z"
)
_RELATIONSHIP_REF_RE = re.compile(rf"^(?P<ns>{_DISPATCH_NS_PAT}):l1\..+\Z")
_WAITER_GEN_RE = re.compile(rf"^(?P<task>{_TASK_HEX_PAT}):(?P<gen>[1-9][0-9]*)\Z")
_PLAIN_NAMESPACED_TASK_RE = re.compile(
    rf"^(?P<ns>{_DISPATCH_NS_PAT}):(?P<task>{_TASK_HEX_PAT}|{_UUID_PAT})\Z"
)
_PLAIN_BARE_TASK_RE = re.compile(rf"^(?P<task>{_TASK_HEX_PAT}|{_UUID_PAT})\Z")

_EXPLICIT_TASK_NAMESPACES: tuple[str, ...] = (
    "dispatch-local-task",
    "dispatch-central-task",
)
_ALL_DISPATCH_NAMESPACES: frozenset[str] = frozenset({
    "dispatch-task",
    "dispatch-local-task",
    "dispatch-central-task",
})
_EXPECTED_AUTHORITY_FLAGS: dict[str, str] = {
    "dispatch-local-task": "--local",
    "dispatch-central-task": "--shared",
}
_TERMINAL_TASK_STATES: frozenset[str] = frozenset({"completed", "abandoned"})
_SETTLED_WAITER_STATES: frozenset[str] = frozenset({"retired", "superseded"})
_WAITER_SCHEMA = "dispatch-waiter-claim-status"
_WAITER_REQUIRED_FIELDS = frozenset({
    "schema",
    "version",
    "task_id",
    "generation",
    "authority_configured",
    "task_exists",
    "task_state",
    "waiter_exists",
    "waiter_state",
    "resume_worktree",
    "host",
    "unsettled_wakes",
    "replay_unsettled",
    "released",
    "reason",
})
_TASK_STATUS_TIMEOUT_SECONDS = 15.0


def _result(status: str, detail: str) -> ReclaimResult:
    from .cleanup import ReclaimResult

    return ReclaimResult(status, detail)


def _decode_raw_task_ref(raw_ref: object) -> str | None:
    """Validate raw task ref strictly before unwrapping canonical task refs."""
    if not isinstance(raw_ref, str) or not raw_ref:
        return None
    if raw_ref != raw_ref.strip():
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_ref):
        return None
    if raw_ref.startswith("cref1:"):
        match = _CANONICAL_TASK_RE.fullmatch(raw_ref)
        if match is None:
            return None
        inner = match.group(1)
        if not inner or inner != inner.strip() or inner.startswith("cref1:"):
            return None
        return inner
    return raw_ref


def _owner_plugin_id(owner: object) -> str:
    if not isinstance(owner, str) or not owner:
        return ""
    plugin, sep, _marketplace = owner.partition("@")
    return plugin if sep and plugin else owner


def _verified_dispatch_providers() -> tuple[dict[str, claim_providers.ClaimProviderManifest] | None, str | None]:
    """Return verified agent-dispatch providers, failing closed on ambiguity or mismatch."""
    try:
        providers, findings = claim_providers.discover_claim_providers()
    except Exception as exc:
        return None, f"agent-dispatch claim provider discovery failed: {exc}"
    for finding in findings:
        target = getattr(finding, "target", None)
        reason = getattr(finding, "reason", None)
        status = getattr(finding, "status", None)
        owner = getattr(finding, "owner", None)
        status_val = getattr(status, "value", status)
        if target in _ALL_DISPATCH_NAMESPACES and (
            reason == "duplicate" or status_val == "indeterminate"
        ):
            return (
                None,
                f"ambiguous or indeterminate agent-dispatch claim provider registration for {target!r}",
            )
        if status_val == "indeterminate" and (
            target is None or _owner_plugin_id(owner) == "agent-dispatch"
        ):
            return None, "claim provider activation evidence is indeterminate"
    verified: dict[str, claim_providers.ClaimProviderManifest] = {}
    for namespace in _ALL_DISPATCH_NAMESPACES:
        provider = providers.get(namespace)
        if provider is None:
            continue
        plugin_id = claim_providers._provider_plugin_id(provider)
        if plugin_id != "agent-dispatch":
            return (
                None,
                f"unexpected publisher {provider.plugin!r} registered for {namespace!r}",
            )
        if provider.status_command is None or provider.no_self_provision_env is None:
            return (
                None,
                f"agent-dispatch provider for {namespace!r} lacks a guarded status command",
            )
        expected_flag = _EXPECTED_AUTHORITY_FLAGS.get(namespace)
        if expected_flag is not None and expected_flag not in provider.status_command[1:]:
            return (
                None,
                f"agent-dispatch provider for {namespace!r} does not bind expected authority {expected_flag}",
            )
        verified[namespace] = provider
    if not verified:
        return None, "agent-dispatch claim provider is unavailable"
    return verified, None


def _valid_waiter_snapshot(value: object, *, task_id: str, generation: int) -> bool:
    if not isinstance(value, dict) or not _WAITER_REQUIRED_FIELDS <= value.keys():
        return False
    if (
        value["schema"] != _WAITER_SCHEMA
        or type(value["version"]) is not int
        or value["version"] != 1
        or value["task_id"] != task_id
        or type(value["generation"]) is not int
        or value["generation"] != generation
        or not isinstance(value["reason"], str)
        or not value["reason"].strip()
    ):
        return False
    for flag in (
        "authority_configured",
        "task_exists",
        "waiter_exists",
        "unsettled_wakes",
        "replay_unsettled",
        "released",
    ):
        if type(value[flag]) is not bool:
            return False
    for opt_text in ("task_state", "waiter_state", "resume_worktree", "host"):
        raw = value[opt_text]
        if raw is not None and (not isinstance(raw, str) or not raw.strip()):
            return False
    if value["released"] and (
        not value["authority_configured"]
        or not value["task_exists"]
        or not value["waiter_exists"]
        or value["waiter_state"] not in _SETTLED_WAITER_STATES
        or value["unsettled_wakes"]
        or value["replay_unsettled"]
    ):
        return False
    if not value["authority_configured"] and (value["task_exists"] or value["waiter_exists"]):
        return False
    if not value["task_exists"] and value["waiter_exists"]:
        return False
    return True


def _expected_source_hosts(
    *,
    source_worktree: str,
    project: str | None,
    config: cfg.Config,
) -> set[str]:
    """Derive trusted local host identities without consulting the untrusted snapshot."""
    hosts: set[str] = set()
    config_machine = getattr(config, "machine", None)
    if isinstance(config_machine, str) and config_machine.strip():
        hosts.add(config_machine.strip())
    proj = project or getattr(config, "repo_name", None)
    if isinstance(proj, str) and proj.strip():
        try:
            from . import orphan_receiving, tracking

            path = orphan_receiving._source_path(
                {"project": proj, "source_worktree": source_worktree},
                config,
            )
            if path is not None and path.is_file():
                record = tracking.load_record_by_id(path.stem, tracking_path=path.parent)
                if record is not None and record.worktree_id == source_worktree:
                    for attr in ("machine", "execution_machine"):
                        val = getattr(record, attr, None)
                        if isinstance(val, str) and val.strip():
                            hosts.add(val.strip())
        except Exception:
            pass
    return hosts


def _waiter_matches_source(
    snapshot: dict[str, Any],
    *,
    source_worktree: str | None,
    project: str | None,
    config: cfg.Config,
) -> bool:
    if not isinstance(source_worktree, str) or not source_worktree.strip():
        return False
    resume_worktree = snapshot.get("resume_worktree")
    if not isinstance(resume_worktree, str) or not resume_worktree.strip():
        return False
    expected_hosts = _expected_source_hosts(
        source_worktree=source_worktree, project=project, config=config,
    )
    if not expected_hosts:
        return False
    expected_hosts_cf = {h.casefold() for h in expected_hosts}
    snapshot_host = snapshot.get("host")
    has_matching_host = (
        isinstance(snapshot_host, str)
        and bool(snapshot_host.strip())
        and snapshot_host.strip().casefold() in expected_hosts_cf
    )
    if isinstance(snapshot_host, str) and snapshot_host.strip() and not has_matching_host:
        return False
    if resume_worktree == source_worktree:
        return has_matching_host
    parts = resume_worktree.split("/")
    proj = project or getattr(config, "repo_name", None)
    if len(parts) == 2:
        return parts[0].casefold() in expected_hosts_cf and parts[1] == source_worktree
    if len(parts) == 3 and isinstance(proj, str) and proj.strip():
        return (
            parts[0].casefold() in expected_hosts_cf
            and parts[1] == proj
            and parts[2] == source_worktree
        )
    return False


def _probe_waiter_generation(
    namespace: str,
    task_id: str,
    generation: int,
    providers: dict[str, claim_providers.ClaimProviderManifest],
    *,
    source_worktree: str | None,
    project: str | None,
    config: cfg.Config,
) -> tuple[str, str]:
    """Return ``(verdict, detail)`` where verdict is one of:
    ``released``, ``absent``, ``unconfigured``, ``live``, ``unconfirmed``, ``unavailable``.
    """
    try:
        response = claim_providers.resolve_claim_status(
            f"{namespace}:{task_id}",
            timeout=_TASK_STATUS_TIMEOUT_SECONDS,
            waiter_generation=generation,
            providers=providers,
        )
    except Exception as exc:
        return "unavailable", f"{namespace} waiter status callback failed: {exc}"
    if not isinstance(response, dict) or response.get("available") is not True:
        reason = (
            str(response.get("callback_error") or response.get("reason") or "callback unavailable")
            if isinstance(response, dict)
            else "callback returned non-mapping"
        )
        return "unavailable", f"{namespace}: {reason}"
    snapshot = response.get("waiter_claim_status")
    if not _valid_waiter_snapshot(snapshot, task_id=task_id, generation=generation):
        return "unavailable", f"{namespace}: invalid or unversioned waiter_claim_status payload"
    assert isinstance(snapshot, dict)
    if not snapshot["authority_configured"]:
        return "unconfigured", f"{namespace}: authority not configured"
    if not snapshot["task_exists"]:
        return "absent", f"{namespace}: task not found"
    if not snapshot["waiter_exists"]:
        return "unconfirmed", f"{namespace}: waiter generation {generation} not found ({snapshot['reason']})"
    if snapshot["released"]:
        if not _waiter_matches_source(
            snapshot, source_worktree=source_worktree, project=project, config=config,
        ):
            return (
                "unconfirmed",
                f"{namespace}: waiter resume_worktree does not match source worktree {source_worktree!r}",
            )
        return "released", f"{namespace}: confirmed {snapshot['waiter_state']} waiter generation {generation}"
    reason = str(snapshot["reason"])
    if snapshot["waiter_state"] not in _SETTLED_WAITER_STATES:
        return "live", f"{namespace}: waiter generation {generation} is still {snapshot['waiter_state']}"
    return "unconfirmed", f"{namespace}: waiter generation {generation} is not settled ({reason})"


def _reconcile_waiter_generation(
    raw_ref: str,
    task_id: str,
    generation: int,
    config: cfg.Config,
    *,
    apply: bool,
    source_worktree: str | None,
    project: str | None,
) -> ReclaimResult:
    if not isinstance(source_worktree, str) or not source_worktree.strip():
        return _result("skipped", "wait-generation provenance requires source_worktree; entry retained")
    providers, error = _verified_dispatch_providers()
    if providers is None:
        return _result("failed", error or "agent-dispatch claim provider unavailable")
    explicit_present = [ns for ns in _EXPLICIT_TASK_NAMESPACES if ns in providers]
    if len(explicit_present) != len(_EXPLICIT_TASK_NAMESPACES):
        return _result(
            "failed",
            "wait-generation reconciliation requires explicit agent-dispatch authority providers; entry retained",
        )
    namespaces = list(_EXPLICIT_TASK_NAMESPACES)

    verdicts = [
        _probe_waiter_generation(
            ns,
            task_id,
            generation,
            providers,
            source_worktree=source_worktree,
            project=project,
            config=config,
        )
        for ns in namespaces
    ]
    for status, detail in verdicts:
        if status == "unavailable":
            return _result("failed", f"Dispatch backend unavailable ({detail}); entry retained")
    for status, detail in verdicts:
        if status == "live":
            return _result("skipped", f"Dispatch waiter is still live ({detail}); entry retained")
    for status, detail in verdicts:
        if status == "unconfirmed":
            return _result("skipped", f"Dispatch waiter release unproven ({detail}); entry retained")
    released_details = [detail for status, detail in verdicts if status == "released"]
    configured_count = sum(1 for status, _ in verdicts if status != "unconfigured")
    if configured_count == 0:
        return _result("failed", "no configured Dispatch authority could confirm wait-generation status; entry retained")
    if released_details:
        action = "would retire" if not apply else "retired"
        return _result("reclaimed", f"{action} released wait-generation {raw_ref} ({released_details[0]})")
    return _result("skipped", f"Dispatch task {task_id} not found on configured authorities; unknown entry retained")


def _probe_plain_task(
    namespace: str,
    task_id: str,
    providers: dict[str, claim_providers.ClaimProviderManifest],
) -> tuple[str, str]:
    try:
        response = claim_providers.resolve_claim_status(
            f"{namespace}:{task_id}",
            timeout=_TASK_STATUS_TIMEOUT_SECONDS,
            providers=providers,
        )
    except Exception as exc:
        return "unavailable", f"{namespace} task status callback failed: {exc}"
    if not isinstance(response, dict) or response.get("available") is not True:
        reason = (
            str(response.get("callback_error") or response.get("reason") or "callback unavailable")
            if isinstance(response, dict)
            else "callback returned non-mapping"
        )
        return "unavailable", f"{namespace}: {reason}"
    exists = response.get("exists")
    if exists is False:
        return "absent", f"{namespace}: task not found"
    if exists is not True:
        return "unavailable", f"{namespace}: malformed exists flag"
    state = response.get("state")
    if not isinstance(state, str) or not state.strip():
        return "unavailable", f"{namespace}: missing task state"
    normalized = state.strip().lower()
    if normalized in _TERMINAL_TASK_STATES:
        return "terminal", f"{namespace}: confirmed {normalized}"
    return "live", f"{namespace}: task state is {normalized}"


def _reconcile_plain_task(
    raw_ref: str,
    namespace: str | None,
    task_id: str,
    *,
    apply: bool,
) -> ReclaimResult:
    providers, error = _verified_dispatch_providers()
    if providers is None:
        return _result("failed", error or "agent-dispatch claim provider unavailable")
    if namespace in _EXPLICIT_TASK_NAMESPACES:
        if namespace not in providers:
            return _result("failed", f"agent-dispatch provider {namespace!r} is unavailable")
        namespaces = [namespace]
    else:
        explicit_present = [ns for ns in _EXPLICIT_TASK_NAMESPACES if ns in providers]
        if len(explicit_present) != len(_EXPLICIT_TASK_NAMESPACES):
            return _result(
                "failed",
                "unqualified task reconciliation requires explicit agent-dispatch authority providers; entry retained",
            )
        namespaces = list(_EXPLICIT_TASK_NAMESPACES)

    verdicts = [_probe_plain_task(ns, task_id, providers) for ns in namespaces]
    for status, detail in verdicts:
        if status == "unavailable":
            return _result("failed", f"Dispatch backend unavailable ({detail}); entry retained")
    for status, detail in verdicts:
        if status == "live":
            return _result("skipped", f"Dispatch task is still active ({detail}); entry retained")
    terminal_details = [detail for status, detail in verdicts if status == "terminal"]
    if terminal_details:
        action = "would retire" if not apply else "retired"
        return _result("reclaimed", f"{action} terminal Dispatch task {raw_ref} ({terminal_details[0]})")
    return _result("skipped", f"Dispatch task {task_id} not found; unknown entry retained")


def reclaim_task(
    ref: object,
    config: cfg.Config,
    *,
    apply: bool,
    source_worktree: str | None = None,
    project: str | None = None,
) -> ReclaimResult:
    """Reconcile one ``task``-kind orphan journal entry conservatively."""
    decoded = _decode_raw_task_ref(ref)
    if decoded is None:
        return _result("failed", "malformed task claim ref; entry retained")

    if _SPAWN_RESERVATION_RE.fullmatch(decoded) is not None:
        return _result(
            "unsupported",
            "Dispatch spawn reservation entries are distinct from wait-generation records; entry retained",
        )
    if _RELATIONSHIP_REF_RE.fullmatch(decoded) is not None:
        return _result(
            "unsupported",
            "Dispatch task relationship entries are not retired by task orphan cleanup; entry retained",
        )

    waiter_match = _WAITER_GEN_RE.fullmatch(decoded)
    if waiter_match is not None:
        generation = int(waiter_match.group("gen"))
        if not 1 <= generation < 2**63:
            return _result("failed", "wait-generation number out of range; entry retained")
        return _reconcile_waiter_generation(
            str(ref),
            waiter_match.group("task"),
            generation,
            config,
            apply=apply,
            source_worktree=source_worktree,
            project=project,
        )

    ns_match = _PLAIN_NAMESPACED_TASK_RE.fullmatch(decoded)
    if ns_match is not None:
        return _reconcile_plain_task(
            str(ref),
            ns_match.group("ns"),
            ns_match.group("task"),
            apply=apply,
        )

    bare_match = _PLAIN_BARE_TASK_RE.fullmatch(decoded)
    if bare_match is not None:
        return _reconcile_plain_task(
            str(ref),
            None,
            bare_match.group("task"),
            apply=apply,
        )

    return _result("failed", "malformed or unrecognized task claim ref; entry retained")
