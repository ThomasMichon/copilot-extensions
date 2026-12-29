"""Bounded resident reads and explicitly advisory durable fallback, never compute."""

from __future__ import annotations

import json
import math
import sys
import time
from argparse import Namespace
from pathlib import Path
from types import ModuleType
from typing import Any

from zdd import routing

from . import list_watchdog
from . import status_monitor_cutover as control
from .app_footprint import projection_path
from . import config as cfg
from . import worktrees_observation_contract as observations
from . import worktrees_reporting
from .worktrees_projection import SCHEMA_VERSION, _encode_row, read_advisory
from .worktrees_projection_index import ProjectionError, ProjectionUnavailable
from .worktrees_runtime import CONTRACT_VERSION, request_selection

READ_TIMEOUT = 1.0
RECOVERY_WAIT = 0.5
WAIT_TIMEOUT = 60.0


class ResidentRecoveryPending(ProjectionUnavailable):
    """An authenticated resident or admitted recovery has no usable roster yet."""


class _ResidentRetryable(ProjectionUnavailable):
    """A validated resident is temporarily unable to serve a publication."""


class _ResidentUnready(_ResidentRetryable):
    """A validated resident error reports that its first roster is not ready."""


def __getattr__(name: str) -> ModuleType:
    if name == "monitor":
        from . import status_monitor_runtime

        return status_monitor_runtime
    raise AttributeError(name)


def validate_result(
    result: dict[str, Any],
    request: dict[str, Any],
    *,
    quality: str = "current",
    inventory_selection: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if not isinstance(result, dict) or type(result.get("contract_version")) is not int:
        raise ProjectionUnavailable("resident lacks worktrees-current-v1; update the engine")
    if result["contract_version"] not in (CONTRACT_VERSION, observations.VERSION) or (
        result["contract_version"] != request["contract_version"]
        and not (result.get("ok") is False and result["contract_version"] == CONTRACT_VERSION)
    ):
        raise ProjectionUnavailable(
            "incompatible resident current-roster contract; update the engine"
        )
    if result.get("ok") is True and result["contract_version"] == observations.VERSION and (
        result.get("project") != request["project"]
    ):
        raise ProjectionUnavailable("resident observation response changed project")
    if result.get("ok") is not True:
        error = result.get("error")
        if (
            result.get("ok") is not False
            or not isinstance(error, dict)
            or not isinstance(error.get("code"), str) or not error["code"]
            or not isinstance(error.get("message"), str) or not error["message"]
        ):
            raise ProjectionUnavailable("malformed resident current-roster error")
        if error.get("code") == "invalid-request":
            raise ProjectionError(error["message"])
        if error["code"] == "unready":
            raise _ResidentUnready(f"unready: {error['message']}")
        if error.get("code") in {"draining", "superseded", "unavailable"}:
            raise _ResidentRetryable(f"{error['code']}: {error['message']}")
        raise ProjectionUnavailable(f"{error.get('code')}: {error['message']}")
    rows, head = result.get("worktrees"), result.get("projection")
    if not isinstance(rows, list) or not isinstance(head, dict):
        raise ProjectionUnavailable("incomplete resident current-roster response")
    generation, revision = head.get("generation"), head.get("revision")
    observed_at, count = head.get("observed_at"), head.get("roster_count")
    if (
        head.get("quality") != quality
        or type(head.get("schema_version")) is not int
        or head["schema_version"] != SCHEMA_VERSION
        or not isinstance(generation, str)
        or len(generation) != 32
        or any(c not in "0123456789abcdef" for c in generation)
        or type(revision) is not int
        or revision < 1
        or type(count) is not int
        or count < len(rows)
        or type(head.get("selected_count")) is not int
        or head["selected_count"] != len(rows)
        or (type(observed_at) is not int and type(observed_at) is not float)
        or not math.isfinite(observed_at)
        or observed_at < 0
    ):
        raise ProjectionUnavailable("invalid resident current-roster provenance")
    identities = set()
    availability = result.get("availability")
    if availability is not None and (
        not isinstance(availability, dict)
        or availability.get("status") != ("advisory" if quality == "advisory" else "stale")
        or not isinstance(availability.get("reason"), str)
        or not availability["reason"]
        or len(availability["reason"].encode("utf-8")) > 4096
    ):
        raise ProjectionUnavailable("invalid resident current-roster availability")
    if quality == "advisory" and availability is None:
        raise ProjectionUnavailable("unlabeled advisory current-roster result")
    try:
        if "reporting_context" in result:
            worktrees_reporting.validate(result["reporting_context"])
        if result["contract_version"] == observations.VERSION:
            items = result.get("observations")
            if not isinstance(items, list):
                raise ProjectionError("incomplete observation roster")
            observations.validate_rows(rows, items, revision)
        for row in rows:
            if result["contract_version"] == observations.VERSION:
                wid = row["id"]
            else:
                wid, _encoded = _encode_row(row)
            if wid in identities:
                raise ProjectionError("duplicate current-roster row")
            identities.add(wid)
    except ProjectionError as exc:
        raise ProjectionUnavailable(f"invalid resident current-roster row: {exc}") from exc
    _project, selection = request_selection(request)
    req_inv = inventory_selection
    res_inv = result.get("inventory_selection")
    validated_inv: dict[str, Any] | None = None
    inventory_filtered = False
    if req_inv is not None or res_inv is not None:
        from . import list_inventory

        try:
            validated_req_inv = (
                list_inventory.validate_inventory_selection(req_inv)
                if req_inv is not None
                else None
            )
            validated_res_inv = (
                list_inventory.validate_inventory_selection(res_inv)
                if res_inv is not None
                else None
            )
        except ValueError as exc:
            raise ProjectionUnavailable(
                f"invalid resident current-roster inventory_selection: {exc}"
            ) from exc
        if validated_req_inv != validated_res_inv:
            raise ProjectionUnavailable(
                "resident current-roster response violates inventory_selection"
            )
        validated_inv = validated_res_inv
        inventory_filtered = (
            validated_inv is not None
            and list_inventory.inventory_selection_filters_rows(validated_inv)
        )
    for row in rows:
        if (
            (
                selection["status_filter"] is not None
                and row.get("status") != selection["status_filter"]
            )
            or (
                selection["platform_filter"] is not None
                and row.get("platform") != selection["platform_filter"]
            )
            or (
                not selection["include_missing"]
                and (row.get("checkout_present") is not True or row.get("status") == "archived")
            )
            or (selection["codename"] is not None and row.get("codename") != selection["codename"])
            or (
                selection["worktree_id"] is not None
                and not row["id"].endswith(selection["worktree_id"])
            )
        ):
            raise ProjectionUnavailable("resident current-roster response violates selection")
        if validated_inv is not None:
            from . import list_inventory

            if not list_inventory.row_matches_inventory_selection(row, validated_inv):
                raise ProjectionUnavailable(
                    "resident current-roster response violates inventory_selection"
                )
    if selection["worktree_id"] is not None or selection["codename"] is not None:
        if len(rows) > 1:
            raise ProjectionUnavailable("point read returned multiple current-roster rows")
    elif (
        selection["status_filter"] is None
        and selection["platform_filter"] is None
        and selection["include_missing"]
        and not inventory_filtered
        and len(rows) != count
    ):
        raise ProjectionUnavailable("incomplete resident current roster")
    if "refresh_id" in request:
        from .worktrees_refresh import receipt_matches

        receipt = result.get("point_refresh")
        if (
            not isinstance(receipt, dict)
            or receipt.get("request_id") != request["refresh_id"]
            or not receipt_matches(receipt, result)
        ):
            raise ProjectionUnavailable("resident did not prove the requested point refresh")
    if "project_refresh_id" in request:
        from .worktrees_refresh import project_refresh_receipt_matches

        proj_receipt = result.get("project_refresh")
        if (
            not isinstance(proj_receipt, dict)
            or proj_receipt.get("request_id") != request["project_refresh_id"]
            or not project_refresh_receipt_matches(proj_receipt, result)
        ):
            raise ProjectionUnavailable("resident did not prove the requested project refresh")
    return result


def resident_endpoint(runtime_home: Path) -> routing.Endpoint:
    """Reject a confirmed dead route before a short Windows connect can time out."""
    from . import locks

    endpoint = routing.read_active_endpoint(control.routing_dir(runtime_home), verify_listener=False)
    if endpoint is None:
        raise ConnectionError("resident current-roster endpoint is unavailable")
    pid = getattr(endpoint, "pid", None)
    if type(pid) is int and pid > 0 and not locks.lock_is_running({
        "pid": pid, "start_time": getattr(endpoint, "process_start_time", None),
    }):
        raise ConnectionError("resident current-roster endpoint owner exited or was replaced")
    return endpoint


def _control_client() -> control.ControlClient:
    runtime_home = cfg.install_dir()
    endpoint = resident_endpoint(runtime_home)
    # An ordinary reader must never create or replace the owner's credential.
    with control.control_token_path(runtime_home).open(encoding="utf-8") as token_file:
        token = token_file.read(4097).strip()
    if not token or len(token) > 4096:
        raise ProjectionUnavailable("resident current-roster authentication is unavailable")
    return control.ControlClient(endpoint.base_url, token=token, timeout=READ_TIMEOUT)


def read_health() -> dict[str, Any]:
    """Read the actual authenticated resident's capabilities, without an advisory fallback."""
    return _control_client().health()


def _retain_reported_staleness(result: dict[str, Any]) -> dict[str, Any]:
    freshness = result["projection"].get("freshness")
    if result.get("availability") is not None or not isinstance(freshness, dict):
        return result
    age: object = freshness.get("refreshed_age_s")
    bound: object = freshness.get("bound_s")
    if not (
        isinstance(age, (float, int)) and not isinstance(age, bool)
        and isinstance(bound, (float, int)) and not isinstance(bound, bool)
        and 0 < bound < age <= sys.float_info.max
    ):
        return result
    return {
        **result, "availability": {
            "status": "stale",
            "reason": f"current roster refresh overdue ({age:.0f}s > {bound:.0f}s)",
        },
    }


def _resident(request: dict[str, Any]) -> dict[str, Any]:
    point_request = {key: value for key, value in request.items() if key != "bootstrap"}
    try:
        result = validate_result(_control_client().worktrees_read(point_request), request)
    except ProjectionError:
        if "include_charter" not in point_request or point_request.get("passive") is True:
            raise
        legacy_request = {key: value for key, value in point_request.items() if key != "include_charter"}
        result = validate_result(_control_client().worktrees_read(legacy_request), legacy_request)
    return _retain_reported_staleness(result)


def saved_result(request: dict[str, Any], reason: str, *, db_path: Path | None = None) -> dict[str, Any]:
    """Read the bounded saved publication without starting or computing anything."""
    project, selection = request_selection(request)
    path = projection_path(cfg.install_dir()) if db_path is None else db_path
    result = worktrees_reporting.read_publication(
        lambda project, **kwargs: read_advisory(path, project, **kwargs), project, **selection,
        contract_version=request["contract_version"],
        include_charter=bool(request.get("include_charter", False)),
    )
    result.update(
        ok=True, contract_version=request["contract_version"],
        availability={"status": "advisory", "reason": reason},
        reporting_context=worktrees_reporting.current(project),
    )
    if request["contract_version"] == observations.VERSION:
        result["project"] = project
    return validate_result(result, request, quality="advisory")


MAX_WAIT_RECOVERY_ATTEMPTS = 2
MIN_RECOVERY_REMAINING_SECONDS = 5.0


def _wait_current(
    request: dict[str, Any], *, recover: bool, deadline_at: float | None = None,
    wait_started: float | None = None,
) -> dict[str, Any]:
    """Wait for usable resident data up to :data:`WAIT_TIMEOUT` seconds."""
    request_selection(request)
    deadline = time.monotonic() + WAIT_TIMEOUT
    if deadline_at is not None:
        deadline = min(deadline, deadline_at)
    next_recovery = 0.0
    recovery_attempts = 0
    delay = 0.05
    last_reason: str | None = None
    while True:
        if list_watchdog.pipe_closed(sys.stdout):
            raise BrokenPipeError("stdout pipe closed while waiting for current roster")
        attempt_started = time.monotonic()
        try:
            result = _resident(request)
        except (_ResidentRetryable, TimeoutError) as exc:
            last_reason = str(exc) or type(exc).__name__
        except ConnectionError as exc:
            from . import status_monitor_runtime as monitor

            last_reason = str(exc) or type(exc).__name__
            now = time.monotonic()
            if (
                recover
                and recovery_attempts < MAX_WAIT_RECOVERY_ATTEMPTS
                and (deadline - now) >= MIN_RECOVERY_REMAINING_SECONDS
                and now >= next_recovery
                and monitor._status_monitor_enabled()
            ):
                # The existing owner checks live identity and coalesces startup.
                recovery_attempts += 1
                next_recovery = now + 5.0
                monitor._ensure_status_monitor()
        else:
            availability = result.get("availability")
            if availability is None:
                if wait_started is not None and isinstance(result.get("project_refresh"), dict):
                    result = {
                        **result,
                        "project_refresh": {
                            **result["project_refresh"],
                            "wait_s": round(max(0.0, attempt_started - wait_started), 3),
                        },
                    }
                return result
            if isinstance(availability, dict) and isinstance(availability.get("reason"), str):
                last_reason = availability["reason"]
            else:
                last_reason = "current roster is stale"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ProjectionUnavailable(
                f"timed out waiting for current roster: {last_reason or 'resident unavailable'}"
            )
        time.sleep(min(delay, remaining))
        delay = min(delay * 2, 1.0)


def _negotiate_project_refresh(deadline: float) -> bool:
    """Resolve worktrees-project-refresh-v1, preserving refresh intent across cold start."""
    from . import status_monitor_runtime as monitor
    from .worktrees_refresh import PROJECT_REFRESH_CAPABILITY

    next_recovery = 0.0
    recovery_attempts = 0
    delay = 0.05
    last_reason: str | None = None
    while True:
        if list_watchdog.pipe_closed(sys.stdout):
            raise BrokenPipeError("stdout pipe closed while negotiating project refresh")
        try:
            health = read_health()
        except ConnectionError as exc:
            last_reason = str(exc) or type(exc).__name__
            now = time.monotonic()
            if (
                recovery_attempts < MAX_WAIT_RECOVERY_ATTEMPTS
                and (deadline - now) >= MIN_RECOVERY_REMAINING_SECONDS
                and now >= next_recovery
                and monitor._status_monitor_enabled()
            ):
                recovery_attempts += 1
                next_recovery = now + 5.0
                monitor._ensure_status_monitor()
        except TimeoutError as exc:
            last_reason = str(exc) or type(exc).__name__
        else:
            capabilities = health.get("capabilities") if isinstance(health, dict) else None
            return isinstance(capabilities, list) and PROJECT_REFRESH_CAPABILITY in capabilities
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ProjectionUnavailable(
                f"timed out waiting for current roster: {last_reason or 'resident unavailable'}"
            )
        time.sleep(min(delay, remaining))
        delay = min(delay * 2, 1.0)


def read_current(
    request: dict[str, Any], *, recover: bool = True, wait: bool = False,
    deadline_at: float | None = None, wait_started: float | None = None,
) -> dict[str, Any]:
    if wait or "refresh_id" in request or "project_refresh_id" in request:
        return _wait_current(request, recover=recover, deadline_at=deadline_at, wait_started=wait_started)
    request_selection(request)
    unavailable = None
    recovery_pending = False
    try:
        return _resident(request)
    except ProjectionError as exc:
        # A resident that predates the demand-free marker rejects it; a passive
        # read then degrades to the labeled saved roster, never to a demand read.
        if request.get("passive") is not True:
            raise
        unavailable = f"resident rejected the passive read: {exc}"
    except _ResidentUnready as exc:
        unavailable = str(exc)
        recovery_pending = True
    except (ConnectionError, FileNotFoundError) as exc:
        from . import status_monitor_runtime as monitor

        unavailable = str(exc)
        if recover and monitor._status_monitor_enabled():
            started = monitor._ensure_status_monitor()
            if started:
                try:
                    return saved_result(request, "Resident starting; showing saved worktrees")
                except (ProjectionError, ProjectionUnavailable):
                    pass
            deadline = time.monotonic() + RECOVERY_WAIT if started else 0.0
            while time.monotonic() < deadline:
                try:
                    return _resident(request)
                except (ConnectionError, FileNotFoundError):
                    time.sleep(0.05)
                except _ResidentUnready as recovery_error:
                    unavailable = str(recovery_error)
                    time.sleep(0.05)
                except ProjectionError:
                    raise
                except (
                    OSError,
                    ValueError,
                    RecursionError,
                    ProjectionUnavailable,
                ) as recovery_error:
                    unavailable = str(recovery_error)
                    break
            else:
                unavailable = "resident launch/recovery did not produce a usable current roster"
                recovery_pending = bool(started)
    except (OSError, ValueError, RecursionError, ProjectionUnavailable) as exc:
        unavailable = str(exc)
    from . import status_monitor_runtime as monitor

    try:
        return saved_result(
            request, unavailable or "Resident unavailable; showing saved worktrees",
            db_path=projection_path(monitor._aw_runtime_home()),
        )
    except (ProjectionError, ProjectionUnavailable) as exc:
        failure = ResidentRecoveryPending if recovery_pending else ProjectionUnavailable
        raise failure(f"{unavailable}; no usable advisory roster: {exc}") from exc


def emit_current(args: Namespace, *, deadline_at: float | None = None) -> int:
    from . import config as cfg
    from . import list_cache, output

    if getattr(args, "profile_assignment_history", False):
        return output._json_error("current-roster reads cannot include profile history")
    passive = bool(getattr(args, "passive", False))
    if passive and any(getattr(args, flag, False) for flag in ("follow", "glance", "refresh")):
        return output._json_error("--passive cannot be combined with --follow, --glance or --refresh")
    if getattr(args, "refresh", False) and getattr(args, "follow", False):
        return output._json_error("--refresh cannot be combined with --follow")
    request: dict[str, Any] = {
        "contract_version": CONTRACT_VERSION,
        "project": cfg.project_name(),
        "worktree_id": getattr(args, "worktree_id", None),
        "codename": None
        if getattr(args, "worktree_id", None)
        else getattr(args, "codename", None),
        "status_filter": (
            None if getattr(args, "tracking_status", "all") == "all" else args.tracking_status
        ),
        "platform_filter": None
        if getattr(args, "include_other_platforms", False)
        else cfg.detect_platform(),
        "include_missing": bool(getattr(args, "all", False)),
    }
    if passive:
        request["passive"] = True
    request["include_charter"] = True
    refresh_wait_started: float | None = None
    if getattr(args, "refresh", False):
        import uuid

        if request["worktree_id"] is not None:
            from .worktrees_refresh import CAPABILITY as REFRESH_CAPABILITY

            try:
                health = read_health()
                capabilities = health.get("capabilities") if isinstance(health, dict) else None
                if not isinstance(capabilities, list) or REFRESH_CAPABILITY not in capabilities:
                    raise ProjectionUnavailable(
                        f"selected resident lacks {REFRESH_CAPABILITY}; update the engine and retry"
                    )
            except (OSError, ValueError, RecursionError, ProjectionUnavailable) as exc:
                return output._json_error(str(exc))
            request["refresh_id"] = uuid.uuid4().hex
        else:
            if request["codename"] is not None:
                return output._json_error("--refresh requires --worktree-id when selecting one worktree")
            if getattr(args, "stream", False) or getattr(args, "cache_only", False):
                return output._json_error("--refresh without --worktree-id requires one-shot JSON output")
            from .worktrees_refresh import PROJECT_REFRESH_CAPABILITY

            refresh_wait_started = time.monotonic()
            shared_deadline = refresh_wait_started + WAIT_TIMEOUT
            if deadline_at is not None:
                shared_deadline = min(shared_deadline, deadline_at)
            try:
                if not _negotiate_project_refresh(shared_deadline):
                    raise ProjectionUnavailable(
                        f"selected resident lacks {PROJECT_REFRESH_CAPABILITY}; update the engine and retry"
                    )
            except BrokenPipeError:
                return 0
            except (OSError, ValueError, RecursionError, ProjectionError, ProjectionUnavailable) as exc:
                return output._json_error(str(exc))
            request["project_refresh_id"] = uuid.uuid4().hex
            deadline_at = shared_deadline
    key = list_cache.cache_key(
        args, project=request["project"], tracking_status=args.tracking_status
    )
    if not passive:
        list_cache.note_demand(
            key, args, project=request["project"], tracking_status=args.tracking_status
        )
    if getattr(args, "follow", False):
        from .worktrees_feed_client import FeedFailure, relay

        try:
            return (
                relay(request, bootstrap=True) if getattr(args, "cache_only", False)
                else relay(request, wait=True)
            )
        except BrokenPipeError:
            return 0
        except (OSError, ValueError, RecursionError, ProjectionError, ProjectionUnavailable) as exc:
            if isinstance(exc, FeedFailure):
                code, retry = exc.code, exc.retry
            elif isinstance(exc, ResidentRecoveryPending):
                code, retry = "unready", True
            elif isinstance(exc, TimeoutError):
                code, retry = "timeout", False
            elif isinstance(exc, ConnectionError):
                code, retry = "disconnected", True
            elif isinstance(exc, (ValueError, RecursionError, ProjectionUnavailable)):
                code, retry = "malformed-peer", False
            else:
                code, retry = "unavailable", False
            print(json.dumps({
                "type": "error",
                "contract_version": CONTRACT_VERSION,
                "error": {"code": code, "message": str(exc), "retry": retry},
            }), flush=True)
            return 1
    try:
        # A passive read makes one bounded resident attempt and otherwise
        # returns the labeled saved roster; it never starts or awaits a resident.
        if passive:
            result = read_current(request, recover=False)
        elif refresh_wait_started is not None:
            result = read_current(request, wait=True, deadline_at=deadline_at, wait_started=refresh_wait_started)
        elif deadline_at is not None:
            result = read_current(request, wait=True, deadline_at=deadline_at)
        else:
            result = read_current(request, wait=True)
    except BrokenPipeError:
        return 0
    except (OSError, ValueError, RecursionError, ProjectionError, ProjectionUnavailable) as exc:
        return output._json_error(str(exc))
    from . import bridge_turn_evidence, list_inventory

    inv_error = list_inventory.validate_inventory_args(args)
    if inv_error is not None:
        return output._json_error(inv_error, 2)
    filtered_rows = list_inventory.apply_filters_and_sort(list(result["worktrees"]), args)
    bridge_turn_evidence.annotate_list(
        filtered_rows, args, project=request["project"],
        current=result.get("availability") is None, deadline=deadline_at,
        reporting_contexts={request["project"]: result.get("reporting_context")},
    )
    inventory_selection = list_inventory.describe_inventory_selection(args)
    emitted = dict(result)
    emitted["worktrees"] = filtered_rows
    if inventory_selection is not None:
        emitted["inventory_selection"] = inventory_selection
    if isinstance(result.get("projection"), dict):
        proj = dict(result["projection"])
        proj["selected_count"] = len(filtered_rows)
        emitted["projection"] = proj
    if getattr(args, "stream", False):
        head = emitted["projection"]
        print(
            json.dumps(
                {
                    "type": "begin",
                    "contract_version": CONTRACT_VERSION,
                    "projection": head,
                    "availability": emitted.get("availability"),
                    "selected_count": len(emitted["worktrees"]),
                    **({"inventory_selection": inventory_selection}
                       if inventory_selection is not None else {}),
                    **({"reporting_context": emitted["reporting_context"]}
                       if "reporting_context" in emitted else {}),
                }
            ),
            flush=True,
        )
        for row in emitted["worktrees"]:
            print(
                json.dumps(
                    {
                        "type": "worktree",
                        "phase": "current",
                        "wt": row,
                        "projection": head,
                    }
                ),
                flush=True,
            )
        print(json.dumps({"type": "done", "projection": head}), flush=True)
    else:
        output._json_output(emitted)
    return 0
