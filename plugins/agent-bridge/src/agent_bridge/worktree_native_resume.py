"""Ordinary resume derives native history from its workspace owner, not a cache."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from .acquisition_contract import AcquisitionRefused
from .acquisition_gates import AcquisitionGateHeld
from .acquisition_executor import executor
from .acquisition_store import AcquisitionStore
from .models import SessionInfo
from .session_status import SessionStatus
from .session_manager import DaemonDrainingError, ProviderTargetRefreshError
from .singleton_anchor import repo_name_from_anchor_key
from .worktree_charter import _apply_bound_charter
from .worktree_owner_operation import (
    OwnerOperationRefused,
    OwnerOperationUnconfirmed,
    run_owner_operation,
)

log = logging.getLogger("agent-bridge")
Mode = Literal["acp", "cli"]
router = APIRouter(tags=["worktrees"])


def _refuse(reason: str, detail: str, *, status: int = 409) -> HTTPException:
    log.warning("Native worktree resume refused (%s): %s", reason, detail)
    return HTTPException(status, detail={"reason": reason, "detail": detail})


@router.get("/api/v1/targets")
async def list_targets(request: Request, refresh: bool = False) -> dict[str, Any]:
    """Project registrations and every discovered workspace without hydration."""
    from .target_inventory import inventory

    return await inventory(request, refresh=refresh)


@router.get("/api/v1/bridges")
async def list_bridges(
    request: Request, project: str | None = None, machine: str | None = None,
    namespace: str | None = None, status: str | None = None, live: bool = False,
    hosts: str | None = None, local_only: bool = False, include_retained_managed: bool = False,
    active: bool = False,
    fleet: bool = False, excluded_hosts: str | None = None, archived: bool = False,
    coverage: bool = False, activity_focus: str | None = None,
    transport: Literal["auto", "federation", "ssh"] = "auto",
) -> dict[str, Any]:
    from .bridge_inventory import inventory
    from .bridge_fleet_inventory import declared_fleet_inventory, fleet_inventory
    from .remote_errors import RemoteBridgeError

    scope: dict[str, Any] = dict(
        project=project, machine=machine, namespace=namespace, status=status, live=live,
    )
    if activity_focus is not None:
        if not activity_focus.strip() or len(activity_focus) > 256:
            raise HTTPException(400, detail="invalid_bridge_selector")
        scope["activity_focus"] = activity_focus
    if active:
        scope["active"] = True
    if fleet and (hosts is not None or local_only) or excluded_hosts is not None and not fleet:
        raise HTTPException(400, detail="fleet conflicts with explicit hosts/local_only; exclusions require fleet")
    if transport != "auto" and not (fleet or hosts is not None):
        raise HTTPException(400, detail="transport requires fleet or explicit hosts")
    if include_retained_managed or archived:
        if hosts is not None or fleet:
            raise HTTPException(400, detail="retained managed expansion is a local coordinator lookup")
        scope["include_retained_managed"] = True
    if archived:
        scope["include_archived"] = True
    if fleet:
        try:
            return await declared_fleet_inventory(
                request, excluded_hosts.split(",") if excluded_hosts is not None else [],
                coverage=coverage, transport=transport, **scope,
            )
        except (ValueError, RemoteBridgeError) as error:
            raise HTTPException(400, detail=str(error)) from error
    if hosts is not None:
        if local_only:
            raise HTTPException(400, detail="local_only cannot select remote hosts")
        try:
            return await fleet_inventory(
                request, hosts.split(","), coverage=coverage, transport=transport, **scope,
            )
        except (ValueError, RemoteBridgeError) as error:
            raise HTTPException(400, detail=str(error)) from error
    return await inventory(request, local_only=local_only, **scope)


@router.get("/api/v1/bridges/resolve-uuid/{session_uuid}")
async def resolve_uuid_bridge(
    session_uuid: str,
    request: Request,
    project: str | None = None,
    machine: str | None = None,
    namespace: str | None = None,
    host: str | None = None,
) -> dict[str, Any]:
    from .bridge_inventory import BridgeSelectionError
    from .bridge_uuid_resolution import resolve_uuid_inventory
    from .remote_errors import RemoteBridgeError

    try:
        return await resolve_uuid_inventory(
            request,
            session_uuid,
            project=project,
            machine=machine,
            namespace=namespace,
            host=host,
        )
    except BridgeSelectionError as error:
        raise HTTPException(
            error.status,
            detail={"reason": error.reason, "selector": session_uuid},
        ) from error
    except (ValueError, RemoteBridgeError) as error:
        raise HTTPException(400, detail=str(error)) from error


@router.post("/api/v1/worktrees/{worktree_id}/metadata", response_model=SessionInfo)
async def hydrate_worktree(
    worktree_id: str, request: Request, project: str | None = None,
) -> JSONResponse:
    """Resolve and hydrate the authoritative head without resuming it."""
    from .worktree_metadata import hydrate

    return await hydrate(worktree_id, request, project=project)


@router.post("/api/v1/worktrees/{worktree_id}/resume/{mode}", response_model=SessionInfo)
async def resume_native_worktree(
    worktree_id: str, request: Request, mode: Mode, reclaim: bool = False, strict: bool = False,
) -> SessionInfo | JSONResponse:
    return await _resume_native_worktree(
        worktree_id, request, mode, reclaim=reclaim, strict=strict,
    )


async def _resume_native_worktree(
    worktree_id: str, request: Request, mode: Mode, *,
    reclaim: bool = False, strict: bool = False, expected_native: str | None = None,
) -> SessionInfo | JSONResponse:
    from .routes import worktrees as wt

    singleton = repo_name_from_anchor_key(worktree_id) if isinstance(worktree_id, str) else None
    if not singleton and (
        not isinstance(worktree_id, str)
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}", worktree_id) is None
        or ".." in worktree_id
    ):
        raise _refuse("invalid_worktree_id", "Expected one exact owner-record worktree ID", status=400)
    manager = request.app.state.session_manager
    db = request.app.state.db
    resolver = request.app.state.resolver
    if manager.is_draining:
        raise _refuse("draining", "Bridge is draining", status=503)
    async with wt._fresh_start_locks.setdefault(worktree_id, asyncio.Lock()):
        try:
            manager._active_acquisitions = getattr(manager, "_active_acquisitions", 0) + 1
            try:
                if not singleton:
                    from .retained_worktree_resume import resume

                    recovered = await resume(
                        request, worktree_id, mode, expected_native=expected_native,
                    )
                    if recovered is not None:
                        return recovered
                with executor(db, worktree_id):
                    if singleton:
                        from .singleton_resume import resume_singleton_anchor

                        return await resume_singleton_anchor(
                            worktree_id, request, mode, strict=strict, expected_native=expected_native,
                        )
                    return await _resume(
                        worktree_id, request, mode, manager, db, resolver,
                        expected_native=expected_native,
                    )
            finally:
                manager._active_acquisitions -= 1
        except AcquisitionRefused as exc:
            raise _refuse(exc.code, str(exc)) from exc
        except AcquisitionGateHeld as exc:
            raise _refuse("launch_gate_held", str(exc)) from exc
        except DaemonDrainingError as exc:
            raise _refuse("draining", str(exc), status=503) from exc
        except ProviderTargetRefreshError as exc:
            raise _refuse("provider_target_unavailable", exc.public_message, status=502) from exc
        except sqlite3.IntegrityError as exc:
            if str(exc) != "acquisition launch fence held":
                raise
            raise _refuse("launch_gate_held", str(exc)) from exc
        except (KeyError, ValueError) as exc:
            raise _refuse("native_resume_refused", str(exc)) from exc
        except (ConnectionError, TimeoutError, asyncio.TimeoutError, RuntimeError) as exc:
            from .acp_diagnostics import connection_error_detail, unwrap_resume_error

            unwrapped = unwrap_resume_error(exc)
            if isinstance(unwrapped, ConnectionError):
                detail = connection_error_detail(unwrapped)
                log.warning("Native worktree resume connection closed: %s", detail["detail"])
                raise HTTPException(502, detail=detail) from exc
            if isinstance(unwrapped, (TimeoutError, asyncio.TimeoutError)):
                raise _refuse(
                    "acp_resume_timeout", str(exc) or "ACP resume timed out", status=504,
                ) from exc
            raise _refuse("native_resume_failed", str(exc), status=502) from exc


async def _resume(
    worktree_id: str, request: Request, mode: Mode,
    manager: Any, db: Any, resolver: Any, *, expected_native: str | None = None,
) -> SessionInfo:
    from .routes import worktrees as wt
    from .routes.sessions import _session_info

    owner, entry = await getattr(wt, "_find_cached_worktree_entry")(
        worktree_id, resolver, cache=wt.cache_for_app(request.app),
    )
    if owner is None or entry is None or not entry.path:
        raise _refuse("worktree_unknown", "No owning workspace was found", status=404)
    config = resolver.agents.get(owner)
    if config is None:
        raise _refuse("owner_unavailable", "The workspace owner is unavailable", status=503)

    async def command(args: list[str], *, launch: bool = False) -> dict[str, Any]:
        try:
            raw = (
                await run_owner_operation(owner, config, resolver, args)
                if launch else await wt._run_for_agent(owner, config, resolver, args)
            )
        except OwnerOperationUnconfirmed as exc:
            raise _refuse("owner_operation_unconfirmed", str(exc), status=503) from exc
        except OwnerOperationRefused as exc:
            raise _refuse("owner_refused", str(exc), status=502) from exc
        if raw is None:
            raise _refuse(
                "owner_operation_unconfirmed",
                "The owner operation did not complete; native history is preserved",
                status=503,
            )
        try:
            result = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise _refuse("owner_response_invalid", "Owner returned invalid JSON", status=502) from exc
        if not isinstance(result, dict) or result.get("error"):
            raise _refuse("owner_refused", "Owner did not return a successful object", status=502)
        return result

    async def head() -> dict[str, Any]:
        value = await command(["head-session", "--worktree-id", worktree_id, "--json"])
        if value.get("tracked") is not True or value.get("worktree_id") != worktree_id:
            raise _refuse("head_unknown", "The owner did not assert this workspace's head")
        if value.get("state") != "active" or value.get("pending_handoffs"):
            raise _refuse("head_unavailable", "No active native head, or a handoff is pending")
        if not isinstance(value.get("head_session"), str) or not value["head_session"]:
            raise _refuse("head_unavailable", "The owner has no native conversation to resume")
        if expected_native is not None and value["head_session"] != expected_native:
            raise _refuse("native_identity_changed", "The owner no longer asserts the selected conversation")
        return value

    initial = await head()
    native = initial["head_session"]
    exact = await command(["record", "--worktree-id", worktree_id, "--json"])
    row = exact.get("worktree")
    if (
        exact.get("ok") is not True or not isinstance(row, dict)
        or row.get("id") != worktree_id or row.get("path") != entry.path
        or not isinstance(row.get("repo"), str) or not row["repo"].strip()
        or not isinstance(row.get("status"), str) or not row["status"].strip()
        or row.get("last_session_id") != native
        or "bound_agent" not in row
        or (row["bound_agent"] is not None and not isinstance(row["bound_agent"], str))
        or row.get("execution_leg_opaque") is not False
        or row.get("session_backend_opaque") is not False
        or row.get("status") in {"finalizing", "archived", "gone"}
    ):
        raise _refuse("workspace_identity_changed", "Owner did not confirm the exact execution workspace")
    entry = replace(entry, bound_agent=row["bound_agent"])
    delivery = f"ordinary-resume:{worktree_id}:{native}:{mode}"
    store = AcquisitionStore(db)
    owner_sessions = await command(["list-sessions", "--worktree", worktree_id, "--json"])
    owner_live = [
        row for row in owner_sessions.get("sessions", [])
        if isinstance(row, dict) and row.get("live") is True
    ]
    owned = [
        session for session in manager.list_sessions()
        if session.target.worktree_id == worktree_id
    ]
    from .retained_session_recovery import require_resume

    for session in owned:
        if session.acp_session_id == native:
            require_resume(manager, session)
        if session.status not in {SessionStatus.STOPPED, SessionStatus.ENDED, SessionStatus.FAILED}:
            already_live = await getattr(wt, "_resolve_already_live")(manager, worktree_id, session)
            if (
                mode == "acp" and session.acp_session_id == native
                and session.target.cwd == entry.path and session.target.project == config.project
                and session.client is not None and session.client.is_running
                and already_live
            ):
                from .managed_stop_state import prompt_fenced

                if prompt_fenced(manager, session.session_id):
                    return await _load_acp(
                        manager, db, store, session, worktree_id, native, delivery, head,
                        attached=True,
                    )
                if expected_native is not None:
                    await head()
                store.release_workspace_gate(worktree_id, delivery)
                return _session_info(session, manager)
            if session.status != SessionStatus.STOPPED:
                raise _refuse("live_holder", "An owned execution leg still holds this workspace")
    if owner_live:
        if (
            mode == "cli" and len(owner_live) == 1
            and owner_live[0].get("id") == native
            and owner_sessions.get("head_session") == native
        ):
            represented = db.list_fresh_live_sessions(worktree_id, now=time.time())
            if any(row["session_id"] != native for row in represented):
                raise _refuse("live_holder", "A conflicting represented execution holds this workspace")
            registration = next((row for row in represented if row["session_id"] == native), None)
            if expected_native is not None:
                await head()
            store.release_workspace_gate(worktree_id, delivery)
            _release_cli_reservation(db, worktree_id, native)
            return _cli_info(native, owner, entry, config, registration)
        retained = [
            session for session in owned
            if session.acp_session_id == native and session.status == SessionStatus.STOPPED
            and session.target.project == config.project and session.target.cwd == entry.path
        ]
        if (
            mode == "acp" and len(retained) == 1 and len(owner_live) == 1
            and owner_live[0].get("id") == native
        ):
            return await _load_acp(manager, db, store, retained[0], worktree_id, native, delivery, head)
        raise _refuse("live_holder", "The workspace owner reports a live execution leg")
    live = db.list_fresh_live_sessions(worktree_id, now=time.time())
    if live:
        if mode == "cli" and len(live) == 1 and live[0]["session_id"] == native:
            if expected_native is not None:
                await head()
            store.release_workspace_gate(worktree_id, delivery)
            _release_cli_reservation(db, worktree_id, native)
            return _cli_info(native, owner, entry, config, live[0])
        raise _refuse("live_holder", "A represented execution leg still holds this workspace")

    from .hosting_policy import require_owner_hosting

    await require_owner_hosting(owner, resolver, entry.path, operation="native resume")
    preflight = await command([
        "embody", "--worktree-id", worktree_id, "--json",
        "--bridge-acquisition", native, "--require-native-admission", "--dry-run",
    ])
    if (
        type(preflight.get("native_admission_version")) is not int
        or preflight["native_admission_version"] != 1
    ):
        raise _refuse("owner_capability_missing", "Owner cannot prove fenced native admission", status=503)
    if (
        preflight.get("ok") is not True or preflight.get("dry_run") is not True
        or preflight.get("worktree_id") != worktree_id
        or preflight.get("work_dir") != entry.path
        or preflight.get("resume_session") != native
    ):
        raise _refuse("native_resume_unproven", "Owner did not prove the exact dormant native head")
    async def require_prepared_head() -> None:
        current = await head()
        if (
            current["head_session"] != native
            or current.get("head_revision") != initial.get("head_revision")
        ):
            raise _refuse("head_changed", "The authoritative native head changed during preparation")
        if manager.is_draining:
            raise _refuse("draining", "Bridge drained during preparation", status=503)

    await require_prepared_head()
    if db.execute_read(
        "SELECT 1 FROM workspace_embodiments WHERE creation_writer_json IS NOT NULL "
        "AND (native_session_id=? OR json_extract(worktree_json,'$.id')=?) LIMIT 1",
        (native, worktree_id),
    ) and not any(session.acp_session_id == native for session in owned):
        raise _refuse(
            "retained_metadata_held",
            "The original keyed conversation requires retained metadata recovery, not generic native import",
        )
    if mode == "acp":
        target = replace(
            resolver.resolve(owner), cwd=entry.path, worktree_id=worktree_id,
            explicit_cwd=True,
        )
        target = _apply_bound_charter(target, resolver, entry, worktree_id)
        if target.type != "ssh":
            await require_owner_hosting(owner, resolver, entry.path, operation="native resume")
        try:
            session = (
                await manager.import_ssh_native_session(
                    target, native, agent_name=owner, require_current=require_prepared_head,
                )
                if target.type == "ssh" else manager.import_native_session(target, native, agent_name=owner)
            )
        except ValueError as exc:
            raise _refuse("native_import_refused", str(exc)) from exc
        return await _load_acp(manager, db, store, session, worktree_id, native, delivery, head)
    await require_owner_hosting(owner, resolver, entry.path, operation="native resume")
    _claim_gate(db, store, worktree_id, delivery, mode, None, native)
    reservation = db.get_cli_mode_reservation(worktree_id)
    if reservation and reservation["expires_at"] > time.time():
        raise _refuse("cli_launch_pending", "The existing CLI launch remains unconfirmed")
    reservation_id = db.create_cli_mode_reservation(worktree_id, now=time.time(), ttl_seconds=300)
    if reservation_id is None:
        raise _refuse("cli_launch_pending", "Another CLI launch holds this workspace")
    launched = await command([
        "embody", "--worktree-id", worktree_id, "--json",
        "--bridge-acquisition", native, "--require-native-admission", "--ensure-mux",
        "--driver", delivery, "--verify-timeout", "30",
    ], launch=True)
    if (
        launched.get("ok") is not True or launched.get("worktree_id") != worktree_id
        or launched.get("work_dir") != entry.path
        or launched.get("resume_session") != native
        or launched.get("mux_verified") is not True
    ):
        raise _refuse("cli_launch_unconfirmed", "Owner did not confirm the native CLI launch")
    deadline = time.monotonic() + 30
    while True:
        actual = await head()
        listed = await command(["list-sessions", "--worktree", worktree_id, "--json"])
        matches = [
            row for row in listed.get("sessions", [])
            if isinstance(row, dict) and row.get("id") == native and row.get("live") is True
        ]
        if actual["head_session"] != native or listed.get("head_session") != native:
            raise _refuse("native_identity_changed", "CLI launch changed the native conversation")
        represented = db.list_fresh_live_sessions(worktree_id, now=time.time())
        registration = next((row for row in represented if row["session_id"] == native), None)
        if (
            any(row.get("live") is True and row.get("id") != native
                for row in listed.get("sessions", []) if isinstance(row, dict))
            or any(row["session_id"] != native for row in represented)
        ):
            raise _refuse("live_holder", "Another execution leg appeared during CLI launch")
        # Reuse the same fresh represented-session evidence accepted before
        # launch; a display-only owner liveness flag must not veto its runtime.
        if len(matches) == 1 or (len(represented) == 1 and registration is not None):
            store.release_workspace_gate(worktree_id, delivery)
            _release_cli_reservation(db, worktree_id, native, owned_id=reservation_id)
            return _cli_info(native, owner, entry, config, registration)
        if time.monotonic() >= deadline:
            raise _refuse("cli_launch_unconfirmed", "The exact native CLI is not yet confirmed live")
        await asyncio.sleep(0.25)


def _release_cli_reservation(
    db: Any, worktree_id: str, native: str, *, owned_id: str | None = None,
) -> None:
    reservation = db.get_cli_mode_reservation(worktree_id)
    if reservation is None:
        return
    if reservation.get("claimed_by_session_id") == native:
        db.release_cli_mode_reservation(worktree_id, reservation_id=reservation["reservation_id"])
    elif owned_id is not None and reservation["reservation_id"] == owned_id:
        db.release_cli_mode_reservation(
            worktree_id, reservation_id=owned_id, unclaimed_only=True,
        )


def _claim_gate(
    db: Any, store: AcquisitionStore, worktree_id: str, delivery: str,
    mode: Mode, session: str | None, native: str,
) -> None:
    existing = db.execute_read(
        "SELECT * FROM acquisition_launch_gates WHERE worktree_id=?", (worktree_id,),
    )
    if existing:
        gate = existing[0]
        if (
            gate["delivery_id"] != delivery or gate["mode"] != mode
            or gate["native_session_id"] != native
            or gate["session_id"] != session
        ):
            raise _refuse("launch_gate_held", "Another operation owns the native launch fence")
    else:
        store.gate_workspace(
            worktree_id, delivery, mode, session, native, delivery,
        )
    # Keep this exact fence on uncertain launch/load outcomes; retries retain
    # the same native identity instead of creating a replacement conversation.


async def _load_acp(
    manager: Any, db: Any, store: AcquisitionStore, session: Any,
    worktree_id: str, native: str, delivery: str,
    head: Callable[[], Awaitable[dict[str, Any]]], *, attached: bool = False,
) -> SessionInfo:
    from .routes.sessions import _session_info
    from .hosting_policy import require_session_hosting
    from .cold_outages import recovery_admission

    with recovery_admission(manager, session.session_id):
        await require_session_hosting(manager, session, operation="native resume")
        _claim_gate(db, store, worktree_id, delivery, "acp", session.session_id, native)
        if not db.reserve_worktree_ownership(worktree_id, session.session_id, now=time.time()):
            raise _refuse("live_holder", "Could not acquire native workspace ownership")
        if attached:
            await _complete_attached_acp(manager, db, session, worktree_id, native, head)
        else:
            try:
                session = await manager.resume_session(
                    session.session_id, drain=False, allow_recreate=False, owner_native_resume=True,
                )
            except Exception as exc:
                from .acp_diagnostics import unwrap_resume_error

                if (
                    unwrap_resume_error(exc) is not None
                    and session.status == SessionStatus.STOPPED
                    and session.client is None
                ):
                    db.release_worktree_ownership(session_id=session.session_id)
                    store.release_workspace_gate(worktree_id, delivery)
                raise
            if session.acp_session_id != native or session.status not in {SessionStatus.IDLE, SessionStatus.RUNNING}:
                raise _refuse("native_identity_changed", "ACP resume did not preserve the exact native head")
            actual = await head()
            if actual["head_session"] != native:
                raise _refuse("head_changed", "Owner no longer asserts the resumed native conversation")
    store.release_workspace_gate(worktree_id, delivery)
    return _session_info(session, manager)


async def _complete_attached_acp(
    manager: Any, db: Any, session: Any, worktree_id: str, native: str,
    head: Callable[[], Awaitable[dict[str, Any]]],
) -> None:
    from .cold_outages import complete_attached_recovery

    async with session._lifecycle_lock:
        client = session.client
        target = session.target.to_json()

        def require_same_attachment() -> None:
            row = db.get_session(session.session_id)
            if (
                manager.get_session(session.session_id) is not session
                or session.client is not client or client is None or not client.is_running
                or client.acp_session_id != native or session.acp_session_id != native
                or session.target.worktree_id != worktree_id or session.target.to_json() != target
                or session.status not in {SessionStatus.IDLE, SessionStatus.RUNNING}
                or row is None or row["acp_session_id"] != native or row["target_json"] != target
            ):
                raise _refuse("native_identity_changed", "The attached native conversation changed during retry")

        require_same_attachment()
        actual = await head()
        require_same_attachment()
        if actual["head_session"] != native:
            raise _refuse("head_changed", "Owner no longer asserts the attached native conversation")
        complete_attached_recovery(manager, session)


def _cli_info(
    native: str, owner: str, entry: Any, config: Any, registration: dict[str, Any] | None,
) -> SessionInfo:
    now = datetime.now(timezone.utc)
    turn_state = str(registration.get("turn_state") or "") if registration else ""
    status = {
        "running": SessionStatus.RUNNING, "idle": SessionStatus.IDLE,
    }.get(turn_state, SessionStatus.STARTING)
    return SessionInfo(
        session_id=native, name=f"resumed-{native[:8]}", agent_name=owner,
        acp_session_id=native, durable_session_id=native, target_dir=entry.path,
        target_type="ssh" if config.host else "local", target_host=config.host,
        project=config.project, worktree_id=entry.id, mode="cli",
        read_only=registration is None,
        status=status,
        pid=registration.get("pid") if registration else None,
        created_at=now, updated_at=now,
    )
