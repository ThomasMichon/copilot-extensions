"""Version-gated cached inventory requests for Bridge rendering readers."""

from __future__ import annotations

from typing import Any, Protocol

from .protocol import WORKTREE_RENDER_CACHE_PROTOCOL_VERSION


class InventoryClient(Protocol):
    def daemon_supports(self, min_version: int) -> bool: ...

    def list_machines_with_diagnostics(self) -> tuple[list[dict[str, Any]], list[str]]: ...

    def _request(
        self, method: str, path: str, body: dict[str, Any] | None = None,
        *, params: dict[str, str] | None = None, request_timeout: float | None = None,
    ) -> Any: ...


class InventoryClientMixin:
    """Machine inventory and version-gated worktree rendering facades."""

    def list_potential_targets(
        self: InventoryClient, *, project: str | None = None, machine: str | None = None,
        namespace: str | None = None, all_projects: bool = False,
    ) -> dict[str, Any]:
        """Read cached placement evidence; never fall back to an active discovery."""
        from .client import BridgeClientError
        from .client_protocol_floor import protocol_floored_request
        from .potential_targets import CAPABILITY, VERSION, validate_report
        from .protocol import PLUGIN_READINESS_PROTOCOL_VERSION

        if not project and not all_projects:
            raise ValueError("select a project or explicitly select all projects")
        params = {key: value for key, value in {
            "project": project, "machine": machine, "namespace": namespace,
            "all_projects": "true" if all_projects else None,
        }.items() if value is not None}
        send = protocol_floored_request(
            self, PLUGIN_READINESS_PROTOCOL_VERSION, capabilities={CAPABILITY: VERSION},
        )
        try:
            return validate_report(send("GET", "/api/v1/potential-targets", params=params))
        except ValueError as error:
            raise BridgeClientError(502, "Potential placement inventory is unconfirmed") from error

    def resolve_bridge(
        self: InventoryClient, handle: str, *, project: str | None = None, machine: str | None = None,
        namespace: str | None = None, all_projects: bool = False,
        hosts: list[str] | None = None, local_only: bool = False,
    ) -> dict[str, Any]:
        """Resolve exact aliases through the negotiated inventory without execution."""
        from .bridge_inventory import BridgeSelectionError, select_bridge
        from .client import BridgeClientError

        selected: dict[str, Any] | None = None
        for retained in (False, True) if not hosts else (False,):
            try:
                report = InventoryClientMixin._list_bridges(
                    self, project=project, machine=machine, namespace=namespace,
                    all_projects=all_projects, hosts=hosts, local_only=local_only,
                    identity_version=3 if retained else 2, include_retained_managed=retained,
                    activity_focus=handle,
                )
            except BridgeClientError as error:
                if (
                    retained and selected is not None and error.status == 426
                    and getattr(error, "_bridge_inventory_attempted", None) is False
                ):
                    return selected
                raise
            try:
                result = select_bridge(report, handle)
            except BridgeSelectionError as error:
                if not retained and not hosts and error.status in (404, 503):
                    continue
                raise BridgeClientError(
                    error.status, {"reason": error.reason, "selector": handle},
                ) from error
            if retained or hosts:
                return result
            selected = result
        raise AssertionError("exact Bridge resolution has no remaining projection")

    def list_bridges(
        self: InventoryClient, *, project: str | None = None, machine: str | None = None,
        namespace: str | None = None, status: str | None = None, live: bool = False,
        all_projects: bool = False, hosts: list[str] | None = None, local_only: bool = False,
        active: bool = False,
        fleet: bool = False, excluded_hosts: list[str] | None = None,
        archived: bool = False, activity_focus: str | None = None,
    ) -> dict[str, Any]:
        if fleet and project is None:
            all_projects = True
        return InventoryClientMixin._list_bridges(
            self, project=project, machine=machine, namespace=namespace, status=status,
            live=live, all_projects=all_projects, hosts=hosts, local_only=local_only,
            active=active,
            fleet=fleet, excluded_hosts=excluded_hosts, archived=archived,
            coverage=bool(fleet or hosts), activity_focus=activity_focus,
        )

    def _list_bridges(
        self: InventoryClient, *, project: str | None = None, machine: str | None = None,
        namespace: str | None = None, status: str | None = None, live: bool = False,
        all_projects: bool = False, hosts: list[str] | None = None, local_only: bool = False,
        identity_version: int = 1,
        include_retained_managed: bool = False,
        active: bool = False,
        fleet: bool = False, excluded_hosts: list[str] | None = None,
        archived: bool = False,
        coverage: bool = False, activity_focus: str | None = None,
    ) -> dict[str, Any]:
        from .bridge_fleet_inventory import validate_report
        from .client import BridgeClientError
        from .client_protocol_floor import protocol_floored_request
        from .protocol import PLUGIN_READINESS_PROTOCOL_VERSION

        if not project and not all_projects:
            raise ValueError("select a project or explicitly select all projects")
        if fleet and (hosts or local_only) or excluded_hosts and not fleet:
            raise ValueError("fleet cannot select explicit hosts or local_only; exclusions require fleet")
        if archived and (fleet or hosts):
            raise ValueError("archived lookup is a local coordinator read; it cannot select hosts or fleet")
        params = {
            key: value for key, value in {
                "project": project, "machine": machine, "namespace": namespace, "status": status,
                "live": "true" if live else None,
                "active": "true" if active else None,
                "fleet": "true" if fleet else None,
                "excluded_hosts": ",".join(excluded_hosts) if excluded_hosts else None,
                "hosts": ",".join(hosts) if hosts else None,
                "local_only": "true" if local_only else None,
                "include_retained_managed": "true" if include_retained_managed else None,
                "archived": "true" if archived else None,
                "coverage": "true" if coverage else None,
                "activity_focus": activity_focus,
            }.items() if value is not None
        }
        capabilities = {
            "bridge_inventory": max(
                identity_version, 3 if include_retained_managed or archived else 1,
            ),
        }
        if archived:
            capabilities["bridge_archive"] = 1
        if active:
            capabilities["bridge_activity"] = 1
        if fleet:
            capabilities["bridge_fleet"] = 1
        send = protocol_floored_request(
            self, PLUGIN_READINESS_PROTOCOL_VERSION,
            capabilities=capabilities,
        )
        attempted = False

        def mark_attempt() -> None:
            nonlocal attempted
            attempted = True

        try:
            report = validate_report(send(
                "GET", "/api/v1/bridges", params=params or None,
                request_timeout=70.0 if fleet else (
                    (15.0 * ((len(hosts) + 3) // 4) + 10.0) if hosts else None
                ),
                _on_request=mark_attempt,
            ))
            version = report.get("identity_version")
            if (include_retained_managed or archived) and (type(version) is not int or version < 3):
                raise ValueError("retained managed inventory is unconfirmed")
            if archived and (
                type(report.get("archive_version")) is not int or report["archive_version"] != 1
                or any(type(row.get("archived")) is not bool for row in report["bridges"])
            ):
                raise ValueError("archived conversation lookup is unconfirmed")
            if active and (
                type(report.get("activity_version")) is not int
                or report["activity_version"] != 1
                or type(report.get("activity_complete")) is not bool
                or any(row.get("active") is not True for row in report["bridges"])
            ):
                raise ValueError("native process activity is unconfirmed")
            return report
        except BridgeClientError as error:
            setattr(error, "_bridge_inventory_attempted", attempted)
            raise
        except ValueError as error:
            raise BridgeClientError(502, "Bridge conversation inventory is unconfirmed") from error

    def list_machines(self: InventoryClient) -> list[dict[str, Any]]:
        """GET /api/v1/machines"""
        machines, _errors = self.list_machines_with_diagnostics()
        return machines

    def list_machines_with_diagnostics(
        self: InventoryClient,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """GET /api/v1/machines, including invalid-topology diagnostics."""
        resp = self._request("GET", "/api/v1/machines")
        if not resp:
            return [], []
        errors = [str(e) for e in resp.get("topology_errors", [])]
        return resp.get("machines", []), errors

    def list_worktrees_for_render(self: InventoryClient) -> dict[str, Any]:
        """Read the prompt snapshot; legacy daemons retain their blocking path."""
        return worktree_inventory(self, refresh=False)

    def refresh_worktrees(self: InventoryClient) -> dict[str, Any]:
        """Join the owned live refresh with a bounded daemon-side wall wait."""
        return worktree_inventory(self, refresh=True)

    def list_targets(self: InventoryClient, *, refresh: bool = False) -> dict[str, Any]:
        """List the negotiated union without treating missing metadata as absence."""
        from .client import BridgeClientError
        from .client_protocol_floor import protocol_floored_request
        from .protocol import PLUGIN_READINESS_PROTOCOL_VERSION

        send = protocol_floored_request(
            self, PLUGIN_READINESS_PROTOCOL_VERSION, capabilities={"target_inventory": 1},
        )
        result = send("GET", "/api/v1/targets", params={"refresh": "true"} if refresh else None)
        if not (
            isinstance(result, dict) and type(result.get("version")) is int
            and result["version"] == 1 and isinstance(result.get("targets"), list)
            and isinstance(result.get("sources"), dict)
            and all(
                isinstance(item, dict) and item.get("kind") in {"managed", "session_host", "live", "worktree"}
                and isinstance(item.get("handle"), str) and bool(item["handle"])
                for item in result["targets"]
            )
        ):
            raise BridgeClientError(502, "Bridge target inventory is unconfirmed")
        return result

    def hydrate_worktree(
        self: InventoryClient, worktree_id: str, *, project: str | None = None,
        request_timeout: float | None = None,
    ) -> dict[str, Any]:
        """Hydrate its current native head without a load, prompt or retry."""
        from urllib.parse import quote
        from .client import BridgeClientError
        from .client_protocol_floor import protocol_floored_request
        from .models import SessionInfo
        from .protocol import PLUGIN_READINESS_PROTOCOL_VERSION

        send = protocol_floored_request(
            self, PLUGIN_READINESS_PROTOCOL_VERSION,
            capabilities={"worktree_metadata_hydration": 2 if project is not None else 1},
        )
        result = send(
            "POST", f"/api/v1/worktrees/{quote(worktree_id, safe='')}/metadata",
            params={"project": project} if project is not None else None,
            request_timeout=request_timeout, allow_retry=False,
        )
        try:
            if not isinstance(result, dict):
                raise ValueError("missing workspace hydration response")
            info = SessionInfo.model_validate(result)
            marker = result.get("metadata_hydration")
            if not (
                info.worktree_id == worktree_id and info.acp_session_id
                and info.durable_session_id == info.acp_session_id
                and (project is None or info.project == project)
                and isinstance(marker, dict) and type(marker.get("version")) is int
                and marker["version"] == 1 and marker.get("native_execution") is False
            ):
                raise ValueError("unconfirmed hydrated workspace identity")
        except (ValueError, TypeError, AttributeError) as exc:
            raise BridgeClientError(502, "Workspace metadata hydration is unconfirmed; inspect, do not replay") from exc
        return result


def worktree_inventory(client: InventoryClient, *, refresh: bool) -> dict[str, Any]:
    supported = client.daemon_supports(WORKTREE_RENDER_CACHE_PROTOCOL_VERSION)
    params = {"refresh" if refresh else "render": "true"} if supported else None
    response = client._request("GET", "/api/v1/worktrees", params=params) or {}
    metadata = response.get("discovery")
    if (
        not supported or not isinstance(metadata, dict)
        or type(metadata.get("version")) is not int or metadata["version"] != 1
    ):
        response["discovery"] = {
            "version": 0,
            "freshness": "unknown",
            "completeness": "unknown",
            "render_latency_contract": False,
        }
    if refresh and not supported:
        response["refresh"] = {"outcome": "unsupported", "pending": None}
    return response
