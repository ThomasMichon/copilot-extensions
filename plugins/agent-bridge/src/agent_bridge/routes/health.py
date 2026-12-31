"""Health check endpoint."""

from __future__ import annotations

import asyncio
from pathlib import Path
import sys
from typing import Any

from fastapi import APIRouter, Request
from ssh_manager import get_default_manager

from .. import __version__, managed_stop_state
from ..config import config_dir
from ..protocol import (
    HTTP_PROTOCOL_MIN_SUPPORTED,
    HTTP_PROTOCOL_VERSION,
    NATIVE_SEND_RECEIPT_CAPABILITY,
    NATIVE_SEND_RECEIPT_CAPABILITY_VERSION,
    NATIVE_SEND_NO_RESUME_CAPABILITY,
    NATIVE_SEND_NO_RESUME_CAPABILITY_VERSION,
    PORTABLE_MUX_CAPABILITY,
    READONLY_PLUGIN_CONTROLS_CAPABILITY,
    SUBTREE_TARGETING_CAPABILITY,
    SUBTREE_TARGETING_CAPABILITY_VERSION,
    PORTABLE_INBOX_CAPABILITY,
)
from ..drain_contract import DRAIN_CONTRACT_VERSION
from ..hosting_admission_cli import HOSTING_CAPABILITY, HOSTING_CAPABILITY_VERSION
from ..self_retire import slot_descriptor
from ..live_keyed_receipt import CAPABILITY as LIVE_KEYED_RECEIPT_CAPABILITY
from ..live_exact_notify import CAPABILITY as LIVE_EXACT_NOTIFY_CAPABILITY
from ..session_observation_contract import CURRENT_REQUESTS, HISTORY, OBSERVATIONS, TOOL_STATISTICS
from ..owner_membership import CAPABILITY as OWNER_MEMBERSHIP
from ..worktree_writer_observation import observe as observe_worktree_writer
from .._peer_launch import ContextRefused
from ..acquisition_worktree_writer import CAPABILITY as RETAINED_WRITER_CAPABILITY
from ..acquisition_writer_inspection import CAPABILITY as WRITER_INSPECTION_CAPABILITY
from ..creation_worktree_writer import CAPABILITY as CREATION_WRITER_CAPABILITY
from ..creation_worktree_writer import RESUME_CAPABILITY as CREATION_WRITER_RESUME_CAPABILITY
from ..creation_writer_inspection import CAPABILITY as CREATION_WRITER_INSPECTION_CAPABILITY
from ..live_questions import CAPABILITY as LIVE_QUESTION_ANSWERS_CAPABILITY
from ..live_delivery_state import CAPABILITY as LIVE_DELIVERY_OBSERVATION_CAPABILITY
from ..mux_questions import CAPABILITY as MUX_QUESTION_ANSWERS_CAPABILITY
from ..status_schema import CAPABILITY as HOST_STATUS_CAPABILITY
from ..dispatch_origin import CAPABILITY as DISPATCH_ORIGIN_CAPABILITY
from ..dispatch_cli_origin import CAPABILITY as DISPATCH_CLI_ORIGIN_CAPABILITY
from ..native_send_settlement import CAPABILITY as NATIVE_SEND_SETTLEMENT_CAPABILITY
from ..managed_messages import CAPABILITY as MANAGED_MESSAGES_CAPABILITY
from ..queued_resume import CAPABILITY as STATE_GATED_SEND_RESUME_CAPABILITY
from ..client_worktree_exact_resume import CAPABILITY as WORKTREE_EXACT_RESUME_CAPABILITY
from ..managed_exact_stop import CAPABILITY as MANAGED_EXACT_STOP_CAPABILITY
from ..managed_exact_end import CAPABILITY as MANAGED_EXACT_END_CAPABILITY
from ..live_exact_end import CAPABILITY as LIVE_EXACT_END_CAPABILITY
from ..live_exact_end import STOP_CAPABILITY as LIVE_EXACT_STOP_CAPABILITY
from ..placement_admission import CAPABILITY as PLACEMENT_ADMISSION_CAPABILITY
from ..resume_preferences import CAPABILITY as RESUME_PREFERENCES_CAPABILITY
from ..resume_preferences import CAPABILITY_VERSION as RESUME_PREFERENCES_CAPABILITY_VERSION
from ..live_message_inspection import (
    LIVE_MESSAGE_INSPECTION_CAPABILITY, LIVE_MESSAGE_INSPECTION_CAPABILITY_VERSION,
)
from ..remote_acp_interactive import HTTP_CAPABILITY as REMOTE_ACP_INTERACTIVE_CAPABILITY

router = APIRouter()

#: ``GET /health?probe=liveness`` answers from the event loop with constant
#: fields only. The serving watchdog polls it every few seconds; the full
#: response's slot, carrier and worktree-writer observations stay per request
#: for every other caller.
LIVENESS_PROBE = "liveness"


@router.get("/health")
async def health(request: Request, probe: str | None = None) -> dict[str, Any]:
    if probe == LIVENESS_PROBE:
        return {
            "status": "ok", "service": "agent-bridge",
            "version": __version__, "probe": LIVENESS_PROBE,
        }
    mgr = getattr(request.app.state, "session_manager", None)
    draining = bool(getattr(mgr, "is_draining", False)) if mgr else False
    # protocol_version / min_protocol_version advertise the HTTP wire-contract
    # version + supported range so a client can gate a version-introduced
    # capability on the daemon's support instead of blind-sending (dotfiles #632).
    # Additive: a client predating these fields simply ignores them.
    body = {
        "status": "ok",
        "service": "agent-bridge",
        "version": __version__,
        "ready": bool(getattr(request.app.state, "ready", False)),
        "topology_ready": bool(
            getattr(request.app.state, "topology_ready", False)
        ),
        "credential_relay_ready": bool(
            getattr(request.app.state, "credential_relay_ready", False)
        ),
        "draining": draining,
        "protocol_version": HTTP_PROTOCOL_VERSION,
        "min_protocol_version": HTTP_PROTOCOL_MIN_SUPPORTED,
        "capabilities": {
            HOSTING_CAPABILITY: HOSTING_CAPABILITY_VERSION,
            NATIVE_SEND_RECEIPT_CAPABILITY: NATIVE_SEND_RECEIPT_CAPABILITY_VERSION,
            NATIVE_SEND_SETTLEMENT_CAPABILITY: 1,
            MANAGED_MESSAGES_CAPABILITY: 1,
            STATE_GATED_SEND_RESUME_CAPABILITY: 1,
            NATIVE_SEND_NO_RESUME_CAPABILITY: NATIVE_SEND_NO_RESUME_CAPABILITY_VERSION,
            LIVE_KEYED_RECEIPT_CAPABILITY: 1,
            LIVE_EXACT_NOTIFY_CAPABILITY: 1,
            OBSERVATIONS: 1,
            HISTORY: 1,
            CURRENT_REQUESTS: 1,
            TOOL_STATISTICS: 1,
            OWNER_MEMBERSHIP: 1,
            PORTABLE_MUX_CAPABILITY: 1,
            READONLY_PLUGIN_CONTROLS_CAPABILITY: 1,
            PORTABLE_INBOX_CAPABILITY: 1,
            SUBTREE_TARGETING_CAPABILITY: SUBTREE_TARGETING_CAPABILITY_VERSION,
            "worktree_record_delegation": 1,
            RETAINED_WRITER_CAPABILITY: 1,
            WRITER_INSPECTION_CAPABILITY: 1,
            CREATION_WRITER_CAPABILITY: 1,
            CREATION_WRITER_RESUME_CAPABILITY: 1,
            CREATION_WRITER_INSPECTION_CAPABILITY: 1,
            "retained_native_session_recovery": 1,
            "retained_native_metadata_adoption": 1,
            "retained_worktree_resume": 1,
            "retained_keyed_native_admission": 1,
            "target_inventory": 1,
            "potential_targets": 1,
            "bridge_inventory": 3,
            "bridge_activity": 1,
            "live_event_producer": 1,
            "bridge_archive": 1,
            "bridge_fleet": 1,
            "bridge_fleet_transport": 1,
            "bridge_uuid_resolution": 1,
            "live_exact_send": 1,
            "result_native_identity": 1,
            "remote_native_result": 1,
            "remote_native_prompt": 1,
            "remote_exact_live_prompt": 1,
            REMOTE_ACP_INTERACTIVE_CAPABILITY: 1,
            "worktree_metadata_hydration": 2,
            WORKTREE_EXACT_RESUME_CAPABILITY: 1,
            managed_stop_state.READ_CAPABILITY: 1,
            **({MANAGED_EXACT_STOP_CAPABILITY: 1} if managed_stop_state.WRITE_VERSION == 1 else {}),
            MANAGED_EXACT_END_CAPABILITY: 1,
            LIVE_EXACT_END_CAPABILITY: 1,
            LIVE_EXACT_STOP_CAPABILITY: 1,
            PLACEMENT_ADMISSION_CAPABILITY: 1,
            LIVE_QUESTION_ANSWERS_CAPABILITY: 1,
            LIVE_DELIVERY_OBSERVATION_CAPABILITY: 1,
            MUX_QUESTION_ANSWERS_CAPABILITY: 1,
            HOST_STATUS_CAPABILITY: 1,
            DISPATCH_ORIGIN_CAPABILITY: 1,
            DISPATCH_CLI_ORIGIN_CAPABILITY: 1,
            "compatible_native_inbox": 1,
            "durable_live_inbox": 1,
            "retained_delivery_reattempt": 1,
            "retained_inbox_long_poll": 1,
            "native_consumption_inbox": 1,
            "versioned_messages": 1,
            "quiescent_stop": 1,
            RESUME_PREFERENCES_CAPABILITY: RESUME_PREFERENCES_CAPABILITY_VERSION,
            LIVE_MESSAGE_INSPECTION_CAPABILITY: LIVE_MESSAGE_INSPECTION_CAPABILITY_VERSION,
            **(
                {"directory_keyed_creation": 1}
                if getattr(mgr, "core_v2_enabled", False) and sys.platform.startswith("linux")
                else {}
            ),
            **(
                {"remote_directory_keyed_creation": 1}
                if getattr(mgr, "core_v2_enabled", False)
                else {}
            ),
            **(
                {"directory_keyed_creation_replay": 1}
                if callable(getattr(mgr, "has_core_v2_create_key", None))
                else {}
            ),
        },
        "drain_contract": {"minimum": DRAIN_CONTRACT_VERSION, "maximum": DRAIN_CONTRACT_VERSION},
        "ssh_carriers": get_default_manager().carrier_diagnostics(),
    }
    from ..consumer_telemetry import capability

    body["consumer_telemetry_contract"] = capability()
    # process-slot-ownership Phase 5 (private-downstream-repo): "doctor"/"activity"/cockpit
    # render process -> slot -> owner -> alive?. Read-only and best-effort; see
    # slot_descriptor's own docstring for why agent-bridge's shape omits the
    # abandoned_passive_reap key agent-dispatch's coordinator publishes.
    slot = slot_descriptor(
        config_dir(),
        self_retire_status=getattr(request.app.state, "self_retire_status", None),
    )
    body["slot"] = slot
    relay = getattr(request.app.state, "credential_relay", None)
    relay_error = getattr(request.app.state, "credential_relay_error", None)
    relay_expected = getattr(request.app.state, "credential_relay_expected", False)
    if relay is not None and not getattr(relay, "running", False):
        body["credential_relay_ready"] = False
        relay_expected = True
        relay_error = relay_error or "listener_stopped"
    if not body["credential_relay_ready"]:
        if (
            not relay_expected
            and getattr(request.app.state, "passive", False)
            and slot.get("role") == "active"
            and getattr(request.app.state, "_relay_needs_probe", True)
        ):
            from ..relay_recovery import relay_configured

            relay_expected = relay_configured(request.app)
        if relay_expected or relay_error:
            body["credential_relay_expected"] = True
            body["credential_relay_error"] = str(relay_error or "adoption_pending")
    from ..auto_adopt import snapshot_auto_adopt_status

    body["auto_adopt"] = snapshot_auto_adopt_status(request.app.state, Path(config_dir()))
    status_runtime = getattr(request.app.state, "status_runtime", None)
    body["host_status"] = {
        "availability": "unavailable" if (
            status_runtime is None or status_runtime.error
            or status_runtime.task is None or status_runtime.task.done()
        ) else "available",
        "reason": status_runtime.error if status_runtime is not None else "runtime_unavailable",
    }
    try:
        writer = await asyncio.to_thread(observe_worktree_writer)
    except (ContextRefused, OSError, ValueError, ImportError):
        writer = {"installation_root": None, "runtime_generation": None}
    body["worktree_record_writer"] = writer
    readiness_error = getattr(request.app.state, "readiness_error", None)
    if readiness_error:
        body["readiness_error"] = readiness_error
    # A passive cutover start loads sessions only after it owns them; this
    # never gates readiness (the routing flip it waits for needs readiness).
    # Other starts load at startup and keep their existing health body.
    deferred = getattr(request.app.state, "deferred_cold_start", None)
    if deferred is not None:
        body["sessions_loaded"] = deferred.loaded
        if not deferred.loaded:
            body["sessions_load_reason"] = deferred.reason
    # Live Session Host census (dotfiles#1656): how many independent Session
    # Hosts (each owning a possibly-mid-turn child that survives a frontend
    # restart) this daemon is fronting. Always surfaced so a drain/cutover is
    # never judged "clean" while live hosts it must preserve go unaccounted for.
    if mgr is not None and hasattr(mgr, "live_host_count"):
        body["live_host_count"] = mgr.live_host_count
    inventory_diagnostics: list[str] = []
    observed_hosts_count = 0
    unattributed_hosts_count = 0
    host_source_evidence: dict[str, Any] = {"availability": "unknown", "reason": None}
    local_worktrees_summary: dict[str, Any] | None = None
    try:
        from ..session_host.registered_inventory import cached_registered_hosts

        observed_hosts, host_source_evidence = cached_registered_hosts(request.app.state)
        observed_hosts_count = len(observed_hosts)
        unattributed_hosts_count = sum(
            1
            for item in observed_hosts
            if isinstance(item, dict)
            and isinstance(item.get("registration"), dict)
            and not item["registration"].get("session_id")
        )
        if host_source_evidence.get("availability") != "available":
            reason = host_source_evidence.get("reason") or host_source_evidence.get("availability") or "unavailable"
            inventory_diagnostics.append(f"standalone_session_host:{reason}")
        if unattributed_hosts_count > 0:
            inventory_diagnostics.append(f"unattributed_session_hosts:{unattributed_hosts_count}")
    except Exception:  # noqa: BLE001 -- health probe never crashes on optional observation error
        host_source_evidence = {"availability": "unavailable", "reason": "observation_error"}
        inventory_diagnostics.append("standalone_session_host:observation_error")
    if getattr(request.app.state, "worktree_discovery_cache", None) is not None:
        try:
            from ..bridge_observations import cached_local_worktrees

            local_wt = cached_local_worktrees(request, warm=False)
            disc = local_wt.get("discovery") if isinstance(local_wt, dict) else None
            if isinstance(disc, dict):
                local_worktrees_summary = {
                    "completeness": disc.get("completeness"),
                    "freshness": disc.get("freshness"),
                    "diagnostic": disc.get("diagnostic"),
                }
                if disc.get("completeness") != "complete" or disc.get("diagnostic"):
                    diag = disc.get("diagnostic") or f"completeness_{disc.get('completeness') or 'unknown'}"
                    inventory_diagnostics.append(f"local_worktrees:{diag}")
        except Exception:  # noqa: BLE001 -- health probe stays resilient
            inventory_diagnostics.append("local_worktrees:observation_error")
    elif getattr(getattr(request.app.state, "resolver", None), "repository_inventory_unavailable", False):
        local_worktrees_summary = {
            "completeness": "incomplete",
            "freshness": "unknown",
            "diagnostic": "repository_inventory_unavailable",
        }
        inventory_diagnostics.append("local_worktrees:repository_inventory_unavailable")
    body["inventory_health"] = {
        "status": "degraded" if inventory_diagnostics else "ok",
        "observed_session_host_count": observed_hosts_count,
        "unattributed_host_count": unattributed_hosts_count,
        "standalone_session_host": host_source_evidence,
        **({"local_worktrees": local_worktrees_summary} if local_worktrees_summary is not None else {}),
        "diagnostics": inventory_diagnostics,
    }
    resolver = getattr(request.app.state, "resolver", None)
    if resolver is not None:
        errors = getattr(resolver, "topology_errors", [])
        warnings = getattr(resolver, "topology_warnings", [])
        body["topology_error_count"] = len(errors) if isinstance(errors, list) else 0
        body["topology_warning_count"] = (
            len(warnings) if isinstance(warnings, list) else 0
        )
    # When drained, surface *how long* and *why* so a stuck/aborted drain is
    # visible to monitoring without grepping logs (#1757).
    if draining and mgr is not None:
        drain_status = getattr(mgr, "drain_status", None)
        if callable(drain_status):
            body["drain"] = drain_status()
    fed_spoke = getattr(request.app.state, "federation_spoke", None)
    if fed_spoke is not None:
        fed_summary = getattr(fed_spoke, "status_summary", None)
        if callable(fed_summary):
            raw_fed = fed_summary()
            if isinstance(raw_fed, dict):
                # /health is unauthenticated: expose only non-sensitive readiness
                # booleans/enums, never endpoint URLs, IDs, or raw last_error text.
                safe_fed: dict[str, Any] = {
                    "enabled": bool(raw_fed.get("enabled")),
                    "connected": bool(raw_fed.get("connected")),
                    "bridge_inventory_snapshots": bool(raw_fed.get("bridge_inventory_snapshots")),
                }
                refl = raw_fed.get("fleet_bridge_reflection")
                if isinstance(refl, dict):
                    safe_fed["fleet_bridge_reflection"] = {
                        "enabled": bool(refl.get("enabled")),
                        "negotiated": bool(refl.get("negotiated")),
                        "state": str(refl.get("state") or "disabled"),
                    }
                body["federation"] = safe_fed
    return body
