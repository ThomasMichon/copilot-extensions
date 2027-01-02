"""Reconcile an already-serving daemon without constructing or activating a slot."""

from __future__ import annotations

import argparse
import errno
import socket
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any, NoReturn

from packaging.version import InvalidVersion, Version
from zdd import diagnostics, process_exit, routing

from .protocol import HTTP_PROTOCOL_VERSION
from .routing_state import active_route_is_forward

if TYPE_CHECKING:
    from .client import BridgeClient
    from .routing_state import ClientRoute


def _core() -> ModuleType:
    from . import __main__ as core

    return core


class ServingReconcileError(RuntimeError):
    """The selected slot cannot safely converge an observed serving runtime."""


def compare_serving_version(running: str, target: str) -> str:
    from .source_build import is_repair_build_version, is_source_build_version, package_version

    try:
        left, right = Version(running), Version(target)
        left_package, right_package = Version(package_version(running)), Version(package_version(target))
    except (InvalidVersion, TypeError) as exc:
        raise ServingReconcileError("serving version could not be verified") from exc
    if left == right:
        return "current"
    if left_package != right_package:
        return "older" if left_package < right_package else "newer"
    if (
        is_source_build_version(target) or is_source_build_version(running)
        or is_repair_build_version(target) or is_repair_build_version(running)
    ):
        return "different-source"
    return "older" if left < right else "newer"


def existing_auth_token(root: Path) -> str:
    """Read existing control authority; reconcile never creates or repairs it."""
    import yaml

    try:
        data = yaml.safe_load((root / "auth.yaml").read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ServingReconcileError(
            "existing Bridge credential is unavailable or unreadable; no credential was created"
        ) from exc
    token = data.get("token") if isinstance(data, dict) else None
    if not isinstance(token, str) or not token.strip():
        raise ServingReconcileError(
            "existing Bridge credential is empty or malformed; no credential was changed"
        )
    return token


def _local_bind_supported(bind: str) -> bool:
    try:
        addresses = socket.getaddrinfo(bind or "0.0.0.0", 0, type=socket.SOCK_DGRAM)
        for family, kind, protocol, _, address in addresses:
            try:
                with socket.socket(family, kind, protocol) as probe:
                    probe.bind(address)
                return True
            except OSError:
                continue
    except OSError:
        pass
    return False


def _previous_has_exited(previous: dict[str, Any] | None) -> bool:
    endpoint = routing.Endpoint.from_dict(previous) if isinstance(previous, dict) else None
    if endpoint is None or endpoint.pid is None or not endpoint.process_start_time:
        return False
    try:
        with process_exit.open_process(
            endpoint.pid, endpoint.process_start_time, allow_exited=True,
        ) as reference:
            return bool(reference.wait(0))
    except OSError as exc:
        if exc.errno == errno.ESRCH or getattr(exc, "winerror", None) == 87:
            return True
        raise


def parse_protocol_version(health: object) -> int | None:
    if not isinstance(health, dict):
        return None
    value = health.get("protocol_version")
    return value if type(value) is int and value > 0 else None


def verify_target_protocol(
    protocol_version: int | None, expected: int = HTTP_PROTOCOL_VERSION,
) -> None:
    if type(protocol_version) is not int or protocol_version != expected:
        raise ServingReconcileError(
            f"serving protocol version ({protocol_version!r}) does not match "
            f"expected HTTP protocol ({expected})"
        )


@dataclass
class ServingRuntime:
    root: Path
    route: dict[str, Any]
    version: str
    process: process_exit.ProcessExitReference
    protocol_version: int | None = None
    native_listener: int | None = None
    relay_degraded: str | None = None

    def refuse(self, active: dict[str, Any] | None) -> str | None:
        if active != self.route:
            return "serving predecessor route changed; rerun update from fresh evidence"
        if (
            self.process.wait(0)
            or diagnostics.process_start_time(self.process.pid) != self.process.start_time
        ):
            return "serving predecessor process identity changed"
        return None

    def verify_health(self, health: dict[str, Any] | None) -> None:
        slot = health.get("slot") if isinstance(health, dict) else None
        version = health.get("version") if isinstance(health, dict) else None
        if (
            self.refuse(self.route)
            or not isinstance(health, dict)
            or health.get("status") != "ok"
            or health.get("service") != "agent-bridge"
            or health.get("ready") is not True
            or not isinstance(version, str)
            or not isinstance(slot, dict)
            or type(slot.get("pid")) is not int
            or slot.get("pid") != self.process.pid
            or compare_serving_version(version, self.version) != "current"
        ):
            raise ServingReconcileError("serving predecessor no longer owns its observed endpoint")

    def verify_control(self, *, undrain: bool = False, shutdown: bool = False) -> None:
        """Recheck the captured process at its old port before authenticated control."""
        table = routing.read_table(self.root, strict=True) or {}
        active = table.get("active")
        previous = table.get("previous")
        expected = routing.Endpoint.from_dict(self.route)
        current = routing.Endpoint.from_dict(active) if isinstance(active, dict) else None
        predecessor = routing.Endpoint.from_dict(previous) if isinstance(previous, dict) else None
        restored = (
            undrain and current is not None and expected is not None
            and current.generation >= expected.generation
            and replace(current, generation=expected.generation) == expected
        )
        if expected is None or active_route_is_forward(active) or (
            not restored and current != expected and (current is None or predecessor != expected)
        ):
            raise ServingReconcileError("serving ownership changed before predecessor control")
        health = _core()._service_health_on_port(expected.port, host=expected.client_host)
        self.verify_health(health)
        if shutdown and health.get("draining") is not True:
            raise ServingReconcileError("serving predecessor drain gate reopened; shutdown refused")
        if restored and (
            health["slot"].get("role") != "active" or health["slot"].get("active") != active
        ):
            raise ServingReconcileError("restored predecessor route is unverified")


@contextmanager
def observe_serving(
    root: Path, *, native_probe: bool = False,
    _route_state_out: list[str] | None = None,
) -> Iterator[ServingRuntime | None]:
    """Capture a native reference only after the routed daemon identifies itself."""
    try:
        from zdd import breadcrumb, storage_binding

        if breadcrumb.breadcrumb_path(root).exists():
            raise ServingReconcileError(
                "retained cutover evidence requires owner-led reconciliation"
            )
        table = routing.read_table(root, strict=True)
        if table is None:
            if (root / "agent-bridge.pid").exists() or any(root.glob("agent-bridge*.lock")):
                raise ServingReconcileError("service markers exist without a verified active route")
            if _route_state_out is not None:
                _route_state_out.append("inactive")
            yield None
            return
        active = table.get("active")
        if active_route_is_forward(active):
            if _route_state_out is not None:
                _route_state_out.append("forwarded")
            yield None
            return
        routing._validate_endpoint_rows(table)
        if active is None and _previous_has_exited(storage_binding.predecessor_evidence(table)):
            if routing.read_table(root, strict=True) != table:
                raise ServingReconcileError("stopped predecessor route changed during observation")
            if _route_state_out is not None:
                _route_state_out.append("inactive")
            yield None
            return
        endpoint = routing.Endpoint.from_dict(active) if isinstance(active, dict) else None
        if (
            not isinstance(active, dict)
            or endpoint is None
            or type(active.get("pid")) is not int
            or type(active.get("generation")) is not int
            or type(endpoint.pid) is not int
            or endpoint.pid <= 0
            or endpoint.generation <= 0
            or not 0 < endpoint.port < 65536
            or (not native_probe and not _local_bind_supported(endpoint.bind))
            or not isinstance(endpoint.version, str)
            or not endpoint.process_start_time
        ):
            raise ServingReconcileError("active route does not identify an adopted local daemon")
        core = _core()
        inode = None
        if native_probe:
            from .client_read_budget import ReadDeadlineExpired, command_deadline, pinned_loopback
            from .native_serving_listener import listener_inode

            if sys.platform != "linux":
                raise ServingReconcileError("native owner verification requires Linux user systemd")
            inode = listener_inode(endpoint)
            try:
                with pinned_loopback(), command_deadline(3):
                    health = core._service_health_on_port(endpoint.port, host=endpoint.client_host)
            except ReadDeadlineExpired:
                raise ServingReconcileError("native serving health observation timed out") from None
        else:
            health = core._service_health_on_port(endpoint.port, host=endpoint.client_host)
        slot = health.get("slot") if isinstance(health, dict) else None
        if (
            not isinstance(health, dict)
            or health.get("status") != "ok"
            or health.get("service") != "agent-bridge"
            or health.get("ready") is not True
            or health.get("draining") is True
            or not isinstance(health.get("version"), str)
            or not isinstance(slot, dict)
            or type(slot.get("pid")) is not int
            or slot.get("pid") != endpoint.pid
            or slot.get("role") != "active"
            or slot.get("active") != active
            or compare_serving_version(health["version"], endpoint.version) != "current"
            or not core._pid_is_agent_bridge(endpoint.pid)
        ):
            raise ServingReconcileError("routed daemon health, version or ownership is unverified")
        start = diagnostics.process_start_time(endpoint.pid)
        if not start or endpoint.process_start_time != start:
            raise ServingReconcileError("routed daemon native process identity is unverified")
        with process_exit.open_process(endpoint.pid, start) as reference:
            from .relay_recovery import relay_degraded_reason

            observed = ServingRuntime(
                root, active.copy(), health["version"], reference,
                protocol_version=parse_protocol_version(health),
                native_listener=inode,
                relay_degraded=relay_degraded_reason(health),
            )
            refusal = observed.refuse((routing.read_table(root, strict=True) or {}).get("active"))
            if refusal:
                raise ServingReconcileError(refusal)
            yield observed
    except (OSError, ValueError, NotImplementedError, routing.ActivePublicationRefused) as exc:
        raise ServingReconcileError(
            f"serving runtime observation failed ({type(exc).__name__})"
        ) from exc


def guarded_client(serving: ServingRuntime, base_url: str, token: str, timeout: int) -> BridgeClient:
    from .client import BridgeClient

    class ServingClient(BridgeClient):
        def _request(
            self,
            method: str,
            path: str,
            body: dict[str, Any] | None = None,
            *,
            params: dict[str, Any] | list[tuple[str, Any]] | None = None,
            request_timeout: float | None = None,
            allow_retry: bool = True,
            _endpoint: str | None = None,
            _route: ClientRoute | None = None,
        ) -> dict[str, Any] | None:
            if method == "POST" and path in (
                "/api/v1/drain", "/api/v1/undrain", "/api/v1/shutdown",
            ):
                serving.verify_control(
                    undrain=path == "/api/v1/undrain", shutdown=path == "/api/v1/shutdown",
                )
            response = super()._request(
                method, path, body, params=params, request_timeout=request_timeout,
                allow_retry=allow_retry, _endpoint=_endpoint, _route=_route,
            )
            if method == "POST" and path == "/api/v1/shutdown":
                if not serving.process.wait(15.0):
                    raise ServingReconcileError("serving predecessor native exit is unconfirmed")
            return response

    endpoint = routing.Endpoint.from_dict(serving.route)
    if endpoint is not None and base_url == endpoint.base_url:
        return ServingClient(base_url, token, timeout=timeout, connect_grace=0)
    return BridgeClient(base_url, token, timeout=timeout)


def _run_pinned_auto_adopt(args: argparse.Namespace, request_arg: str) -> None:
    """Execute a service-initiated, selection-and-incumbent-pinned cutover."""
    from contextlib import ExitStack
    from datetime import datetime, timezone
    import os

    from agent_procutil.daemon_instances import INSTANCE_ENV, admit_daemon_instance
    from zdd.cutover_lock import CutoverLock, CutoverLockedError

    from . import __version__
    from .auto_adopt import (
        is_valid_request_path,
        read_auto_adopt_request,
        revalidate_auto_adopt_request,
        sanitize_auto_adopt_reason,
        write_auto_adopt_outcome,
    )
    from .config import config_dir
    from .daemon_skew import _compare_versions
    from .install_paths import install_dir, normalized_path
    from .venue_cli import _cmd_deploy

    req_path = Path(request_arg)
    claimed_req_path: Path | None = None
    attempt_id: str | None = None
    target_version: str | None = None
    incumbent_pid: int | None = None
    cfg_root = Path(config_dir()).resolve()
    can_write_outcome = False

    def _finish_json(
        payload: dict[str, Any], *, exit_code: int, outcome: str, reason: str | None = None,
    ) -> NoReturn:
        safe_reason = (
            None
            if outcome == "succeeded"
            else sanitize_auto_adopt_reason(
                reason, rolled_back=bool(payload.get("rolled_back", False)),
            )
        )
        if can_write_outcome:
            write_auto_adopt_outcome(
                cfg_root,
                {
                    "schema_version": 1,
                    "attempt_id": attempt_id,
                    "target_version": target_version,
                    "incumbent_pid": incumbent_pid,
                    "outcome": outcome,
                    "rolled_back": bool(payload.get("rolled_back", False)),
                    "reason": safe_reason,
                    "finished_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                },
            )
        if getattr(args, "json", False):
            _core()._json_out(payload)
        else:
            stream = sys.stdout if exit_code == 0 else sys.stderr
            tag = "[OK]" if exit_code == 0 else "[FAIL]"
            print(f"{tag} Auto-adopt reconcile: {safe_reason or outcome}", file=stream)
        sys.exit(exit_code)

    with ExitStack() as stack:
        if os.environ.get(INSTANCE_ENV):
            stack.enter_context(
                admit_daemon_instance("agent-bridge", source=__file__, purpose="production")
            )
        try:
            if (
                getattr(args, "force", False)
                or getattr(args, "recover", False)
                or getattr(args, "probe_serving", False)
                or getattr(args, "probe_native_owner", False)
                or getattr(args, "probe_adoption", False)
            ):
                raise ServingReconcileError(
                    "auto-adopt request is incompatible with force/recover/probe flags"
                )
            if not is_valid_request_path(req_path, cfg_root):
                raise ServingReconcileError("auto-adopt request path is outside config root")
            req = read_auto_adopt_request(req_path)
            if normalized_path(Path(req["config_root"])) != normalized_path(cfg_root):
                raise ServingReconcileError("auto-adopt request config root mismatch")
            claimed_req_path = req_path
            can_write_outcome = True
            attempt_id = str(req["attempt_id"])
            target_version = str(req["target_version"])
            incumbent_pid = int(req["incumbent_pid"])
            inst_root = install_dir().resolve()

            lock = CutoverLock(cfg_root)
            try:
                lock.acquire(timeout=5.0)
            except CutoverLockedError:
                _finish_json(
                    {"ok": False, "auto_adopt_deferred": True, "reason": "cutover_lock_held"},
                    exit_code=1,
                    outcome="deferred",
                    reason="cutover_lock_held",
                )
            try:
                ok_valid, defer_reason = revalidate_auto_adopt_request(
                    req,
                    running_version=__version__,
                    install_root=inst_root,
                    config_root=cfg_root,
                    check_breadcrumb=True,
                )
                if not ok_valid:
                    _finish_json(
                        {"ok": False, "auto_adopt_deferred": True, "reason": defer_reason},
                        exit_code=1,
                        outcome="deferred",
                        reason=defer_reason or "revalidation_failed",
                    )
                with observe_serving(cfg_root) as serving:
                    if serving is None:
                        _finish_json(
                            {
                                "ok": False,
                                "auto_adopt_deferred": True,
                                "reason": "no_serving_incumbent",
                            },
                            exit_code=1,
                            outcome="deferred",
                            reason="no_serving_incumbent",
                        )
                    if (
                        serving.process.pid != int(req["incumbent_pid"])
                        or serving.process.start_time != str(req["incumbent_process_start_time"])
                        or serving.route.get("generation") != int(req["incumbent_generation"])
                    ):
                        _finish_json(
                            {
                                "ok": False,
                                "auto_adopt_deferred": True,
                                "reason": "incumbent_changed",
                            },
                            exit_code=1,
                            outcome="deferred",
                            reason="incumbent_changed",
                        )
                    relation = _compare_versions(serving.version, target_version)
                    if relation not in ("older", "different_build"):
                        _finish_json(
                            {
                                "ok": False,
                                "auto_adopt_deferred": True,
                                "reason": f"relation_{relation}",
                            },
                            exit_code=1,
                            outcome="deferred",
                            reason=f"relation_{relation}",
                        )
                    _cmd_deploy(
                        args,
                        serving=serving,
                        held_lock=lock,
                        auto_adopt_request=req,
                    )
                    return
            finally:
                lock.release()
        except (ServingReconcileError, ValueError, OSError) as exc:
            _finish_json(
                {"ok": False, "error": str(exc)},
                exit_code=1,
                outcome="failed",
                reason=str(exc),
            )
        finally:
            if claimed_req_path is not None:
                try:
                    claimed_req_path.unlink(missing_ok=True)
                except OSError:
                    pass


def degraded_serving_result(reason: str) -> dict[str, Any]:
    return {
        "ok": False, "degraded": True, "serving_reconcile": "degraded", "skipped": False,
        "error": f"serving credential relay is degraded ({reason})",
    }


def verify_cutover_relay(endpoint: routing.Endpoint, *, health_timeout: float) -> str | None:
    from .config import config_dir
    from .relay_recovery import relay_degraded_reason, wait_for_relay

    core = _core()
    deadline = time.monotonic() + min(10.0, max(0.0, health_timeout))

    def read_health(timeout: float) -> dict[str, Any] | None:
        health = core._service_health_on_port(endpoint.port, host=endpoint.client_host, timeout=timeout)
        if not isinstance(health, dict):
            return None
        slot = health.get("slot")
        if (
            health.get("status") != "ok"
            or health.get("service") != "agent-bridge"
            or health.get("ready") is not True
            or health.get("draining") is True
            or not isinstance(slot, dict)
            or slot.get("active") != endpoint.to_dict()
            or slot.get("role") != "active"
            or slot.get("pid") != endpoint.pid
            or routing.read_active_endpoint(config_dir(), verify_listener=False) != endpoint
            or not isinstance(health.get("credential_relay_ready"), bool)
        ):
            return None
        return health

    health = read_health(max(0.05, min(2.0, health_timeout)))
    reason = "health_unverified" if health is None else relay_degraded_reason(health)
    return wait_for_relay(reason, read_health, deadline=deadline) if reason is not None else None


def reconcile_serving(args: argparse.Namespace) -> None:
    from .relay_recovery import RELAY_UNAVAILABLE
    auto_adopt_req = getattr(args, "auto_adopt_request", None)
    if auto_adopt_req:
        _run_pinned_auto_adopt(args, str(auto_adopt_req))
        return

    from . import __version__
    from .config import config_dir
    from .venue_cli import _cmd_deploy

    code = 0
    native_probe = getattr(args, "probe_native_owner", False)
    adoption_probe = getattr(args, "probe_adoption", False)
    relaunch_info: dict[str, Any] | None = None
    live_info: dict[str, Any] | None = None
    route_state_out: list[str] = []
    if adoption_probe:
        from .adoption_diagnostics import inspect_relaunch_selection

        relaunch_info = inspect_relaunch_selection(is_local=True)
    try:
        if getattr(args, "force", False) or getattr(args, "recover", False):
            raise ServingReconcileError("serving reconcile cannot force retirement or run recovery")
        if native_probe and not getattr(args, "probe_serving", False):
            raise ServingReconcileError("native owner verification requires a read-only probe")
        if adoption_probe and not getattr(args, "probe_serving", False):
            raise ServingReconcileError("adoption diagnostics require a read-only probe")
        if adoption_probe:
            from .install_paths import effective_config_dir

            root = effective_config_dir()
        else:
            root = Path(config_dir())
        if adoption_probe:
            observation = observe_serving(
                root, native_probe=native_probe, _route_state_out=route_state_out,
            )
        else:
            observation = observe_serving(root, native_probe=True) if native_probe else observe_serving(root)
        with observation as serving:
            if adoption_probe:
                if serving is not None:
                    live_info = {
                        "state": "serving",
                        "version": serving.version,
                        "pid": serving.process.pid,
                        "generation": serving.route.get("generation"),
                        "protocol_version": serving.protocol_version,
                    }
                else:
                    live_state = route_state_out[0] if route_state_out else "inactive"
                    live_info = {
                        "state": live_state,
                        "version": None,
                        "pid": None,
                        "generation": None,
                        "protocol_version": None,
                    }
            target_version = __version__
            use_profile_compare = False
            if (
                adoption_probe
                and relaunch_info is not None
                and isinstance(relaunch_info.get("selected_version"), str)
                and relaunch_info.get("status") in ("configured", "slot-selected")
            ):
                target_version = relaunch_info["selected_version"]
                use_profile_compare = True
            adoption_relation: str | None = None
            if serving is None:
                state = "inactive-or-forwarded"
            elif use_profile_compare:
                from .daemon_skew import _compare_versions

                adoption_relation = _compare_versions(serving.version, target_version)
                if adoption_relation == "current":
                    state = "current"
                elif adoption_relation == "older":
                    state = "older"
                elif adoption_relation == "different_build":
                    state = "different-source"
                elif adoption_relation == "newer":
                    state = "newer"
                elif adoption_relation == "profile_unconfirmed":
                    raise ServingReconcileError("serving profile identity is unconfirmed")
                else:
                    raise ServingReconcileError("serving version could not be verified")
            else:
                state = compare_serving_version(serving.version, target_version)
            if state == "newer":
                raise ServingReconcileError("serving daemon is newer than the selected runtime")
            if state == "current" and serving is not None:
                verify_target_protocol(getattr(serving, "protocol_version", None))
            result: dict[str, Any] = {
                "ok": True, "serving_reconcile": state, "skipped": serving is None,
            }
            relay_degraded = getattr(serving, "relay_degraded", None)
            if state == "current" and relay_degraded is not None:
                result = degraded_serving_result(relay_degraded)
            if adoption_probe and relaunch_info is not None and live_info is not None:
                from .adoption_diagnostics import evaluate_adoption
                from .daemon_skew import _compare_versions as _cmp_ver
                from .daemon_skew import _executing_in_selected_slot
                from .install_paths import install_dir

                sel_ver = relaunch_info.get("selected_version")
                cli_matches_selected = (
                    isinstance(sel_ver, str)
                    and _cmp_ver(__version__, sel_ver) == "current"
                    and _executing_in_selected_slot(install_dir(), sel_ver)
                )
                qualified_action = (
                    "agent-bridge deploy --reconcile-serving"
                    if cli_matches_selected
                    else "worktree-manager update"
                )
                result["relaunch_selection"] = relaunch_info
                result["live_serving"] = live_info
                result["adoption"] = evaluate_adoption(
                    relaunch=relaunch_info,
                    live_state="degraded" if relay_degraded is not None else live_info["state"],
                    live_version=live_info["version"],
                    comparison_relation=adoption_relation,
                    error=RELAY_UNAVAILABLE if relay_degraded is not None else None,
                    owner_action=qualified_action if relay_degraded is None else None,
                )
            if native_probe:
                from .native_serving_owner import verify_native_serving_owner

                if serving is None or state != "current":
                    raise ServingReconcileError("no verified current local worker for native ownership")
                result.update(
                    native_owner=verify_native_serving_owner(serving),
                    consumer_continuity="unverified",
                )
            elif state in ("older", "different-source"):
                if getattr(args, "probe_serving", False):
                    code = 10
                else:
                    _cmd_deploy(args, serving=serving)
                    return
    except ServingReconcileError as exc:
        result = {"ok": False, "error": str(exc)}
        if adoption_probe and relaunch_info is not None:
            from .adoption_diagnostics import evaluate_adoption

            observed_live = live_info or {
                "state": "unknown",
                "version": None,
                "pid": None,
                "generation": None,
                "protocol_version": None,
            }
            result["relaunch_selection"] = relaunch_info
            result["live_serving"] = observed_live
            result["adoption"] = evaluate_adoption(
                relaunch=relaunch_info,
                live_state=observed_live["state"],
                live_version=observed_live["version"],
                error=str(exc),
            )
    if getattr(args, "json", False):
        _core()._json_out(result)
    elif result["ok"] and native_probe:
        print("[OK] Selected native service owns the serving worker; consumer continuity is unverified.")
    elif result["ok"]:
        print(f"[OK] Serving runtime reconcile: {result['serving_reconcile']} (no cutover).")
    else:
        print(f"[FAIL] Serving runtime reconcile: {result['error']}", file=sys.stderr)
    sys.exit(code if result["ok"] else 1)
