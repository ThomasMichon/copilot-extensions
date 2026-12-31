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
        observe_activity: bool = False,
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
                    activity_focus=handle if observe_activity else None,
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

    def resolve_projectless_managed_bridge(
        self: InventoryClient,
        handle: str,
        *,
        machine: str | None = None,
        namespace: str | None = None,
        observe_activity: bool = False,
    ) -> dict[str, Any] | None:
        """Resolve an exact, unique, projectless active local managed_session_id."""
        import time
        from .bridge_fleet_coverage import _age_source
        from .bridge_inventory import BridgeSelectionError, _source_complete, match_bridges
        from .client import BridgeClientError

        if not isinstance(handle, str) or not handle.strip():
            return None

        selected: dict[str, Any] | None = None
        for retained in (False, True):
            started = time.monotonic()
            try:
                report = InventoryClientMixin._list_bridges(
                    self, project=None, machine=machine, namespace=namespace,
                    all_projects=True, local_only=True,
                    identity_version=3 if retained else 2,
                    include_retained_managed=retained,
                    activity_focus=handle if observe_activity else None,
                )
            except BridgeClientError as error:
                if (
                    retained and selected is not None and error.status == 426
                    and getattr(error, "_bridge_inventory_attempted", None) is False
                ):
                    return selected
                raise
            matches = match_bridges(report, handle)
            if len(matches) > 1 or any(
                row.get("control_reason") in ("identity_ambiguous", "retained_head_unknown")
                for row in matches
            ):
                raise BridgeSelectionError(409, "ambiguous_bridge_selector")
            if len(matches) != 1:
                return None
            row = matches[0]
            if (
                row.get("project") is not None
                or row.get("managed_session_id") != handle
                or row.get("live") is False
            ):
                return None
            sources = report.get("sources")
            managed_source = sources.get("managed") if isinstance(sources, dict) else None
            if not _source_complete(managed_source):
                return None
            if report.get("source_freshness_version") == 1 and isinstance(managed_source, dict):
                elapsed = max(0.0, time.monotonic() - started)
                offset = report.get("freshness_sample_offset_s")
                if (
                    isinstance(offset, (int, float))
                    and not isinstance(offset, bool)
                    and 0 <= float(offset) <= elapsed
                ):
                    elapsed -= float(offset)
                if not _age_source(dict(managed_source), elapsed):
                    return None
            result = {
                "version": 1,
                "bridge": row,
                "sources": report["sources"],
                "complete": report["complete"],
            }
            if retained:
                return result
            selected = result
        return None

    def resolve_uuid_bridge(
        self: InventoryClient,
        session_uuid: str,
        *,
        project: str | None = None,
        machine: str | None = None,
        namespace: str | None = None,
        host: str | None = None,
    ) -> dict[str, Any]:
        """Resolve a bare session UUID across configured local and federated inventory."""
        from urllib.parse import quote
        from .bridge_inventory import BridgeSelectionError
        from .bridge_uuid_resolution import (
            CAPABILITY as UUID_CAPABILITY,
            is_bare_uuid,
            resolve_uuid_observations,
        )
        from .client import BridgeClientError, BridgeConnectionError
        from .client_protocol_floor import protocol_floored_request
        from .protocol import PLUGIN_READINESS_PROTOCOL_VERSION

        if not is_bare_uuid(session_uuid):
            raise BridgeClientError(
                400, {"reason": "invalid_bridge_selector", "selector": session_uuid},
            )
        params = {
            key: value
            for key, value in {
                "project": project,
                "machine": machine,
                "namespace": namespace,
                "host": host,
            }.items()
            if value is not None
        }
        send = protocol_floored_request(
            self,
            PLUGIN_READINESS_PROTOCOL_VERSION,
            capabilities={UUID_CAPABILITY: 1},
        )
        attempted = False

        def mark_attempt() -> None:
            nonlocal attempted
            attempted = True

        try:
            result = send(
                "GET",
                f"/api/v1/bridges/resolve-uuid/{quote(session_uuid, safe='')}",
                params=params or None,
                request_timeout=70.0 if host is None else 25.0,
                _on_request=mark_attempt,
            )
            if not (
                isinstance(result, dict)
                and type(result.get("version")) is int
                and result["version"] == 1
                and isinstance(result.get("bridge"), dict)
                and type(result.get("local")) is bool
                and (
                    result.get("resolved_host") is None
                    or isinstance(result.get("resolved_host"), str)
                )
            ):
                raise BridgeClientError(
                    503,
                    {"reason": "bridge_inventory_incomplete", "selector": session_uuid},
                )
            return result
        except BridgeClientError as error:
            if not (error.status == 426 and not attempted):
                raise

        # Older daemon predating bridge_uuid_resolution: fall back to strict
        # Option-B resolution over local and per-host /api/v1/bridges reads,
        # revalidating every collected snapshot's freshness at final selection.
        import time
        from types import SimpleNamespace
        from .bridge_fleet_coverage import CoverageRound

        scope: dict[str, Any] = {
            "project": project,
            "machine": machine,
            "namespace": namespace,
            "all_projects": project is None,
        }
        observations: list[tuple[str | None, bool, dict[str, Any]]] = []
        freshness_snapshots: list[tuple[str, float, dict[str, Any]]] = []
        complete_strict = True
        sources: dict[str, Any] = {}

        def _local_aliases(local_host: str | None) -> tuple[set[str], set[str]]:
            """Return (confirmed_local_aliases, ambiguous_same_machine_aliases)."""
            import sys

            confirmed: set[str] = set()
            ambiguous: set[str] = set()
            local_platform = (
                "windows" if sys.platform == "win32"
                else ("macos" if sys.platform == "darwin" else "linux")
            )
            try:
                machines, _errors = self.list_machines_with_diagnostics()
            except Exception:
                machines = []
            matched_machine = False
            for entry in machines:
                if not isinstance(entry, dict):
                    continue
                key = entry.get("key") or entry.get("name")
                key_cf = key.casefold() if isinstance(key, str) and key else None
                is_self = entry.get("is_local") is True or entry.get("local") is True or (
                    isinstance(local_host, str)
                    and bool(local_host)
                    and key_cf == local_host.casefold()
                )
                if not is_self:
                    continue
                matched_machine = True
                envs = [e for e in (entry.get("ssh_environments") or ()) if isinstance(e, dict)]
                serving_platform = entry.get("local_platform") or entry.get("platform")
                if not isinstance(serving_platform, str) or not serving_platform:
                    serving_platform = local_platform if len(envs) <= 1 else None
                if len(envs) <= 1:
                    if key_cf:
                        confirmed.add(key_cf)
                    for env in envs:
                        alias = env.get("alias")
                        if isinstance(alias, str) and alias:
                            if not serving_platform or env.get("name") in (None, serving_platform):
                                confirmed.add(alias.casefold())
                            else:
                                ambiguous.add(alias.casefold())
                else:
                    # Multi-environment host (e.g. Windows + WSL/Linux): never treat
                    # another environment's alias as local; if serving platform is
                    # unknown on legacy metadata, mark all aliases ambiguous.
                    if serving_platform:
                        matching = [
                            env for env in envs
                            if env.get("name") == serving_platform
                            and isinstance(env.get("alias"), str)
                            and env["alias"]
                        ]
                        if len(matching) == 1:
                            confirmed.add(matching[0]["alias"].casefold())
                        else:
                            for env in envs:
                                if isinstance(env.get("alias"), str) and env["alias"]:
                                    ambiguous.add(env["alias"].casefold())
                    else:
                        if key_cf:
                            ambiguous.add(key_cf)
                        for env in envs:
                            if isinstance(env.get("alias"), str) and env["alias"]:
                                ambiguous.add(env["alias"].casefold())
            if not matched_machine and isinstance(local_host, str) and local_host:
                confirmed.add(local_host.casefold())
            return confirmed, ambiguous

        def _read_local_retained() -> tuple[dict[str, Any], bool]:
            try:
                report = InventoryClientMixin._list_bridges(
                    self,
                    local_only=True,
                    identity_version=3,
                    include_retained_managed=True,
                    **scope,
                )
                return report, True
            except BridgeClientError as exc:
                if exc.status != 426:
                    raise
                report = InventoryClientMixin._list_bridges(
                    self, local_only=True, identity_version=2, **scope,
                )
                return report, False

        if host is not None:
            host_started = time.monotonic()
            try:
                host_report = InventoryClientMixin._list_bridges(
                    self, hosts=[host], coverage=True, identity_version=2, **scope,
                )
            except (BridgeClientError, BridgeConnectionError) as exc:
                raise BridgeClientError(
                    503,
                    {"reason": "bridge_inventory_incomplete", "selector": session_uuid},
                ) from exc
            host_evidence = (host_report.get("sources") or {}).get("hosts", {}).get(host, {})
            if isinstance(host_evidence, dict) and "local" in host_evidence:
                is_local = host_evidence.get("local") is True
                locality_ambiguous = False
            else:
                local_host_name: str | None = None
                try:
                    local_probe = InventoryClientMixin._list_bridges(
                        self, local_only=True, identity_version=2, **scope,
                    )
                    probe_host = local_probe.get("host")
                    if isinstance(probe_host, str) and probe_host:
                        local_host_name = probe_host
                except (BridgeClientError, BridgeConnectionError):
                    local_host_name = None
                confirmed_local, ambiguous_local = _local_aliases(local_host_name)
                is_local = host.casefold() in confirmed_local
                locality_ambiguous = not is_local and host.casefold() in ambiguous_local
            if locality_ambiguous:
                raise BridgeClientError(
                    503,
                    {"reason": "bridge_inventory_incomplete", "selector": session_uuid},
                )
            if is_local:
                local_started = time.monotonic()
                local_report, local_retained_ok = _read_local_retained()
                observations.append((host, True, local_report))
                complete_strict = bool(
                    local_retained_ok
                    and local_report.get("complete_strict", local_report.get("complete"))
                )
                freshness_snapshots.append((host, local_started, local_report))
                sources = local_report.get("sources", {})
            else:
                observations.append((host, False, host_report))
                retained_ok = (
                    (isinstance(host_evidence, dict) and host_evidence.get("retained_complete") is True)
                    or (
                        type(host_report.get("identity_version")) is int
                        and host_report["identity_version"] >= 3
                    )
                )
                complete_strict = bool(
                    retained_ok
                    and host_report.get("complete_strict", host_report.get("complete"))
                )
                if isinstance(host_evidence, dict):
                    freshness_snapshots.append((host, host_started, host_evidence))
                else:
                    complete_strict = False
                sources = host_report.get("sources", {})
        else:
            local_started = time.monotonic()
            local_report, local_retained_ok = _read_local_retained()
            local_strict = bool(
                local_retained_ok
                and local_report.get("complete_strict", local_report.get("complete"))
            )
            local_host = local_report.get("host")
            local_key = local_host if isinstance(local_host, str) and local_host else "__local__"
            observations.append((local_host, True, local_report))
            freshness_snapshots.append((local_key, local_started, local_report))
            sources["local"] = local_report.get("sources", {})
            fleet_strict = False
            try:
                fleet_report = InventoryClientMixin._list_bridges(
                    self, fleet=True, coverage=True, identity_version=2, **scope,
                )
            except (BridgeClientError, BridgeConnectionError):
                fleet_report = None
            if fleet_report is not None:
                fleet_hosts = (fleet_report.get("sources") or {}).get("hosts", {})
                sources["fleet"] = fleet_report.get("sources", {})
                confirmed_local, _ambiguous_local = _local_aliases(
                    local_host if isinstance(local_host, str) else None
                )
                fleet_strict = bool(
                    fleet_report.get("complete_strict", fleet_report.get("complete"))
                )
                # Query each remote host individually so two remote admission
                # owners for the same UUID/workspace are never merged before
                # uniqueness checking.
                per_host_strict = True
                for remote_host, host_meta in sorted(fleet_hosts.items()):
                    if not isinstance(remote_host, str) or not remote_host:
                        continue
                    if isinstance(host_meta, dict) and host_meta.get("local") is True:
                        continue
                    if remote_host.casefold() in confirmed_local:
                        continue
                    if not isinstance(host_meta, dict) or host_meta.get("availability") != "available":
                        per_host_strict = False
                        continue
                    remote_started = time.monotonic()
                    try:
                        host_report = InventoryClientMixin._list_bridges(
                            self,
                            hosts=[remote_host],
                            coverage=True,
                            identity_version=2,
                            **scope,
                        )
                    except (BridgeClientError, BridgeConnectionError):
                        per_host_strict = False
                        continue
                    observations.append((remote_host, False, host_report))
                    remote_ev = (host_report.get("sources") or {}).get("hosts", {}).get(remote_host)
                    retained_ok = (
                        (isinstance(remote_ev, dict) and remote_ev.get("retained_complete") is True)
                        or (
                            type(host_report.get("identity_version")) is int
                            and host_report["identity_version"] >= 3
                        )
                    )
                    host_ok = bool(
                        retained_ok
                        and host_report.get("complete_strict", host_report.get("complete"))
                    )
                    per_host_strict = per_host_strict and host_ok
                    if isinstance(remote_ev, dict):
                        freshness_snapshots.append((remote_host, remote_started, remote_ev))
                    else:
                        per_host_strict = False
                fleet_strict = fleet_strict and per_host_strict
            complete_strict = local_strict and fleet_strict

        cov = CoverageRound(SimpleNamespace())
        for snap_key, snap_started, snap_ev in freshness_snapshots:
            if not complete_strict:
                break
            if type(snap_ev.get("source_freshness_version")) is not int or snap_ev["source_freshness_version"] != 1:
                complete_strict = False
                break
            cov.started[snap_key] = snap_started
            fresh, strict_fresh = cov.refresh_host(snap_key, snap_ev)
            if not (fresh and strict_fresh is not False):
                complete_strict = False
                break
        try:
            resolved = resolve_uuid_observations(
                session_uuid,
                observations,
                complete_strict=complete_strict,
                project=project,
                machine=machine,
                namespace=namespace,
                sources=sources,
            )
        except BridgeSelectionError as error:
            raise BridgeClientError(
                error.status, {"reason": error.reason, "selector": session_uuid},
            ) from error
        if not resolved["local"] and resolved["resolved_host"] is None:
            route_host = (resolved["bridge"].get("route") or {}).get("host")
            if isinstance(route_host, str) and route_host:
                resolved["resolved_host"] = route_host
        return resolved

    def list_bridges(
        self: InventoryClient, *, project: str | None = None, machine: str | None = None,
        namespace: str | None = None, status: str | None = None, live: bool = False,
        all_projects: bool = False, hosts: list[str] | None = None, local_only: bool = False,
        active: bool = False,
        fleet: bool = False, excluded_hosts: list[str] | None = None,
        archived: bool = False, activity_focus: str | None = None,
        transport: str | None = None,
    ) -> dict[str, Any]:
        if fleet and project is None:
            all_projects = True
        return InventoryClientMixin._list_bridges(
            self, project=project, machine=machine, namespace=namespace, status=status,
            live=live, all_projects=all_projects, hosts=hosts, local_only=local_only,
            active=active,
            fleet=fleet, excluded_hosts=excluded_hosts, archived=archived,
            coverage=bool(fleet or hosts), activity_focus=activity_focus,
            transport=transport,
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
        transport: str | None = None,
    ) -> dict[str, Any]:
        from .bridge_fleet_inventory import validate_report
        from .client import BridgeClientError
        from .client_protocol_floor import protocol_floored_request
        from .protocol import PLUGIN_READINESS_PROTOCOL_VERSION

        if not project and not all_projects:
            raise ValueError("select a project or explicitly select all projects")
        if fleet and (hosts or local_only) or excluded_hosts and not fleet:
            raise ValueError("fleet cannot select explicit hosts or local_only; exclusions require fleet")
        if transport not in (None, "auto", "federation", "ssh"):
            raise ValueError("transport must be one of auto, federation, ssh")
        if transport in ("federation", "ssh") and not (fleet or hosts):
            raise ValueError("transport requires fleet or explicit hosts")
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
                "transport": transport if transport in ("federation", "ssh") else None,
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
        if transport in ("federation", "ssh"):
            capabilities["bridge_fleet_transport"] = 1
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
