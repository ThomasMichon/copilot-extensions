"""Daemon version/protocol skew detection and remediation messaging."""

from __future__ import annotations

import contextlib
import json
import os
import re
import urllib.parse
from collections.abc import Iterator
from contextvars import ContextVar
from pathlib import Path
from typing import Any

_IN_STATUS_HEALTH_PROBE: ContextVar[bool] = ContextVar(
    "_IN_STATUS_HEALTH_PROBE", default=False,
)


@contextlib.contextmanager
def status_health_probe() -> Iterator[None]:
    """Allow top-level status commands to inspect /health before protocol refusal."""
    token = _IN_STATUS_HEALTH_PROBE.set(True)
    try:
        yield
    finally:
        _IN_STATUS_HEALTH_PROBE.reset(token)


def in_status_health_probe() -> bool:
    """True while top-level ``status`` / ``service status`` acquires its client."""
    return _IN_STATUS_HEALTH_PROBE.get()


def _is_loopback_endpoint(endpoint: str) -> bool:
    """True when *endpoint* is empty or targets the local loopback interface."""
    if not endpoint:
        return True
    parsed = urllib.parse.urlparse(endpoint)
    host = (parsed.hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


_SOURCE_LOCAL_RE = re.compile(
    r"^(?P<base>.+?)(?P<sep>[+.])source\.(?P<commit>[0-9a-f]{40}|[0-9a-f]{64})\.(?P<assembly>[0-9a-f]{16})"
    r"(?:\.profile\.(?P<profile>[0-9a-f]{16}))?(?:[+.]repair\.(?P<repair>[0-9a-f]{32}))?$",
    re.IGNORECASE,
)
_PROFILE_LOCAL_RE = re.compile(
    r"^(?P<base>.+?)\.profile\.(?P<profile>[0-9a-f]{16})(?:[+.]repair\.(?P<repair>[0-9a-f]{32}))?$",
    re.IGNORECASE,
)
_REPAIR_LOCAL_RE = re.compile(
    r"^(?P<base>.+?)(?P<sep>[+.])repair\.(?P<repair>[0-9a-f]{32})$",
    re.IGNORECASE,
)


def _normalize_version(value: str) -> str:
    """Normalize PEP 440 prerelease separators while keeping local suffixes exact."""
    base, plus, local = value.strip().partition("+")
    normalized = re.sub(r"[-_](?=(?:dev|post)\d+$)", ".", base, flags=re.IGNORECASE)
    normalized = re.sub(r"[-_.](?=(?:rc|a|b)\d+$)", "", normalized, flags=re.IGNORECASE).lower()
    return f"{normalized}+{local}" if plus else normalized


def _parse_slot_identity(
    value: str | None,
) -> tuple[str | None, str | None, str, tuple[str | None, str | None, str | None] | None]:
    """Parse installer slot/runtime version grammar without losing opaque hashes.

    Returns ``(normalized_full, base_package, build_label, tags)`` where ``tags``
    is ``(source_tag, profile_tag, repair_tag)`` for valid parsed versions, or
    ``None`` when the version is missing or unparseable.
    """
    if not isinstance(value, str):
        return None, None, "unknown", None
    raw = value.strip()
    if not raw:
        return None, None, "unknown", None

    source_tag: str | None = None
    profile_tag: str | None = None
    repair_tag: str | None = None
    base_raw = raw
    label = "unqualified"

    if m := _SOURCE_LOCAL_RE.fullmatch(raw):
        base_raw = m.group("base")
        source_tag = f"{m.group('commit').lower()}.{m.group('assembly').lower()}"
        profile_tag = m.group("profile").lower() if m.group("profile") else None
        repair_tag = m.group("repair").lower() if m.group("repair") else None
        label = "source_profile" if profile_tag else "source"
    elif m := _PROFILE_LOCAL_RE.fullmatch(raw):
        base_raw = m.group("base")
        profile_tag = m.group("profile").lower()
        repair_tag = m.group("repair").lower() if m.group("repair") else None
        label = "profile"
    elif m := _REPAIR_LOCAL_RE.fullmatch(raw):
        base_raw = m.group("base")
        repair_tag = m.group("repair").lower()
        label = "repair"

    base_norm = _normalize_version(base_raw)
    try:
        from packaging.version import InvalidVersion, Version

        Version(base_norm)
    except (ImportError, InvalidVersion):
        return None, None, "unknown", None

    normalized_full = _normalize_version(raw)
    return normalized_full, base_norm, label, (source_tag, profile_tag, repair_tag)


def _describe_build(value: str | None) -> dict[str, Any]:
    """Describe a version string's build label (descriptive only, never deployment proof)."""
    raw = value.strip() if isinstance(value, str) and value.strip() else None
    _, base_norm, label, _ = _parse_slot_identity(raw)
    return {
        "version": raw,
        "package_version": base_norm,
        "build_label": label,
    }


def _compare_versions(daemon: str, expected: str) -> str:
    """Compare *daemon* against *expected*.

    Returns ``current``, ``older``, ``newer``, ``different_build``,
    ``different``, ``profile_unconfirmed``, or ``incomparable``.
    """
    left_full, left_base, left_label, left_tags = _parse_slot_identity(daemon)
    right_full, right_base, right_label, right_tags = _parse_slot_identity(expected)
    if left_base is None or right_base is None or left_tags is None or right_tags is None:
        return "incomparable"

    try:
        from packaging.version import InvalidVersion, Version

        left_pkg = Version(left_base)
        right_pkg = Version(right_base)
    except (ImportError, InvalidVersion):
        return "incomparable"

    left_has_generated = any(tag is not None for tag in left_tags)
    right_has_generated = any(tag is not None for tag in right_tags)

    if left_full == right_full and left_tags == right_tags:
        return "current"

    if left_has_generated or right_has_generated:
        if left_pkg < right_pkg:
            return "older"
        if left_pkg > right_pkg:
            return "newer"
        # Same base package version: compare opaque generated build tags exactly.
        if left_tags == right_tags and left_pkg == right_pkg:
            return "current"
        # Standalone `.profile.<16hex>` slots (including repaired ones) are not
        # echoed in `/health.version` by `effective_runtime_version`, so a bare
        # package version against a standalone profile slot is unconfirmed
        # rather than a proven match or mismatch.
        if left_label == "unqualified" and right_label == "profile":
            return "profile_unconfirmed"
        return "different_build"

    if left_pkg == right_pkg:
        return "current"
    left_pub = Version(left_pkg.public)
    right_pub = Version(right_pkg.public)
    if left_pub < right_pub:
        return "older"
    if left_pub > right_pub:
        return "newer"
    return "different"


def _read_marker_name(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        raw = path.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeError):
        return None
    if (
        not raw
        or len(raw) > 200
        or any(ord(ch) < 32 for ch in raw)
        or "/" in raw
        or "\\" in raw
        or raw in (".", "..")
        or Path(raw).name != raw
    ):
        return None
    return raw


def _resolve_physical_slot(root: Path, name: str) -> Path | None:
    """Resolve a logical version selector to its physical short or legacy slot."""
    versions_dir = root / "versions"
    try:
        from ._installation_slot_binding import find_short_runtime_slot

        short_slot = find_short_runtime_slot(versions_dir, name)
    except (OSError, ValueError):
        return None
    except ImportError:
        short_slot = None
    if short_slot is not None:
        return short_slot
    return versions_dir / name


def _slot_is_usable(root: Path, name: str) -> bool:
    target = _resolve_physical_slot(root, name)
    if target is None:
        return False
    marker = target / ".install-complete.json"
    rel_py = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    if not target.is_dir() or not marker.is_file():
        return False
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return False
    if not isinstance(data, dict) or data.get("version") != name:
        return False
    return (target / ".venv" / rel_py).is_file() or (target / rel_py).is_file()


def _selected_slot_info(
    install_root: Path | None, *, is_local: bool,
) -> tuple[str | None, str, Path | None]:
    """Read the effective installed slot name, provenance, and resolved root."""
    if not is_local:
        return None, "unavailable_non_local", None
    root = install_root
    if root is None:
        try:
            from .install_paths import INSTALL_DIR_ENV, install_dir

            root = install_dir()
            if not (os.environ.get(INSTALL_DIR_ENV) or os.environ.get("AGENT_BRIDGE_HOME")):
                # Only consult the default install root when executing from one
                # of its own versioned slots (avoids leaking host state into
                # source checkouts or isolated tests).
                import sys

                versions_root = (root / "versions").resolve()
                if not Path(sys.prefix).resolve().is_relative_to(versions_root):
                    return None, "unavailable", None
        except Exception:
            return None, "unavailable", None
    try:
        selected = _read_marker_name(root / "current-version")
    except OSError:
        return None, "unavailable", root

    if selected and _slot_is_usable(root, selected):
        return selected, "current-version", root
    try:
        lkg = _read_marker_name(root / "last-known-good")
    except OSError:
        lkg = None
    if lkg and _slot_is_usable(root, lkg):
        return lkg, "last-known-good", root
    if selected:
        return None, "unusable", root
    return None, "unavailable", root


def _executing_in_selected_slot(
    install_root: Path | None,
    selected_version: str | None,
    *,
    cli_prefix: Path | None = None,
    cli_module_path: Path | None = None,
) -> bool:
    """True only when both sys.prefix and this module live inside the selected slot."""
    if install_root is None or not selected_version:
        return False
    slot = _resolve_physical_slot(install_root, selected_version)
    if slot is None:
        return False
    import sys

    try:
        slot_resolved = slot.resolve()
        prefix_resolved = (cli_prefix if cli_prefix is not None else Path(sys.prefix)).resolve()
        module_resolved = (
            cli_module_path if cli_module_path is not None else Path(__file__)
        ).resolve()
        return (
            prefix_resolved.is_relative_to(slot_resolved)
            and module_resolved.is_relative_to(slot_resolved)
        )
    except (OSError, ValueError):
        return False


def _selected_slot_version(install_root: Path | None) -> str | None:
    """Read the effective installed slot name without mutating state."""
    version, _, _ = _selected_slot_info(install_root, is_local=True)
    return version


def _routed_slot_fields(info: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
    """Extract routed active/previous versions and slot role from `/health`."""
    slot = info.get("slot")
    if not isinstance(slot, dict):
        return None, None, None
    role_raw = slot.get("role")
    role = role_raw.strip() if isinstance(role_raw, str) and role_raw.strip() else None
    active = slot.get("active")
    active_raw = active.get("version") if isinstance(active, dict) else None
    active_ver = active_raw.strip() if isinstance(active_raw, str) and active_raw.strip() else None
    previous = slot.get("previous")
    prev_raw = previous.get("version") if isinstance(previous, dict) else None
    prev_ver = prev_raw.strip() if isinstance(prev_raw, str) and prev_raw.strip() else None
    return active_ver, prev_ver, role


def _comparison_entry(
    daemon_version: str | None,
    target_version: str | None,
    *,
    missing_reason: str,
    incomparable_serving_reason: str,
    incomparable_target_reason: str,
    profile_unconfirmed_reason: str = "serving_profile_unconfirmed",
    mismatch_reasons: dict[str, str],
) -> dict[str, Any]:
    if target_version is None:
        return {"status": "unknown", "relation": "unavailable", "reason": missing_reason}
    if daemon_version is None:
        return {"status": "unknown", "relation": "unavailable", "reason": "serving_version_missing"}
    _, daemon_base, _, _ = _parse_slot_identity(daemon_version)
    if daemon_base is None:
        return {"status": "unknown", "relation": "incomparable", "reason": incomparable_serving_reason}
    _, target_base, _, _ = _parse_slot_identity(target_version)
    if target_base is None:
        return {"status": "unknown", "relation": "incomparable", "reason": incomparable_target_reason}
    rel = _compare_versions(daemon_version, target_version)
    if rel == "current":
        return {"status": "match", "relation": "current", "reason": None}
    if rel == "profile_unconfirmed":
        return {"status": "unknown", "relation": "profile_unconfirmed", "reason": profile_unconfirmed_reason}
    if rel == "incomparable":
        return {"status": "unknown", "relation": "incomparable", "reason": incomparable_target_reason}
    return {
        "status": "mismatch",
        "relation": rel,
        "reason": mismatch_reasons.get(rel, mismatch_reasons.get("different", "version_mismatch")),
    }


def _evaluate_protocol(
    daemon_proto: int | None,
    daemon_min: int | None,
    client_protocol: int,
    client_min_protocol: int,
) -> dict[str, Any]:
    if daemon_proto is None:
        return {"status": "unknown", "reason": "serving_protocol_missing"}
    effective_min = daemon_min if daemon_min is not None else 0
    if effective_min > daemon_proto:
        return {"status": "unknown", "reason": "serving_protocol_malformed"}
    if effective_min > client_protocol:
        return {"status": "incompatible", "reason": "client_protocol_too_old"}
    if daemon_proto < client_min_protocol:
        return {"status": "incompatible", "reason": "serving_protocol_too_old"}
    if daemon_proto < client_protocol:
        return {"status": "older", "reason": "serving_protocol_older_than_client"}
    return {"status": "compatible", "reason": None}


def _build_return_path(
    *,
    verdict: str,
    is_local: bool,
    serving_label: str,
    selected_version: str | None,
    selected_cmp: dict[str, Any],
    routed_cmp: dict[str, Any],
    client_cmp: dict[str, Any],
    protocol_cmp: dict[str, Any],
    slot_role: str | None,
    client_matches_selected: bool,
) -> dict[str, Any] | None:
    if verdict != "mismatch":
        return None

    source_involved = serving_label in ("source", "source_profile")
    catalog_note = (
        " If runtime-source policy was overridden from the default marketplace catalog, "
        "run 'worktree-manager runtime-source reset' before 'worktree-manager update'."
        if source_involved
        else ""
    )

    # Passive responder (incoming candidate or retiring predecessor during cutover):
    # always direct the operator to re-check the active endpoint rather than
    # recommending a redundant restart/cutover, even when slot.active matches
    # or is unavailable.
    if slot_role == "passive":
        return {
            "owner": "agent-bridge",
            "command": None,
            "summary": (
                "This endpoint is a passive daemon role during or after cutover; "
                "wait for cutover completion and re-check 'agent-bridge service status' "
                "against the active route before initiating another restart."
            ),
        }

    # Client older than daemon (protocol incompatible or newer daemon with no selected mismatch).
    if protocol_cmp["reason"] == "client_protocol_too_old" or (
        client_cmp["status"] == "mismatch"
        and client_cmp["relation"] == "newer"
        and selected_cmp["status"] != "mismatch"
        and routed_cmp["status"] != "mismatch"
        and protocol_cmp["status"] not in ("incompatible", "older")
    ):
        return {
            "owner": "worktree-manager",
            "command": "worktree-manager update",
            "summary": (
                "Update the agent-bridge client via 'worktree-manager update' "
                "or verify the active installation."
            ),
        }

    if not is_local:
        return {
            "owner": "agent-bridge",
            "command": None,
            "summary": (
                "Restart the host agent-bridge service (or run 'worktree-manager update' "
                "on the host) to activate the installed selected daemon version."
                + catalog_note
            ),
        }

    # Local deployment mismatch: only recommend `agent-bridge service restart`
    # when a verified selected slot exists and the executing CLI matches it.
    cli_verified_for_restart = selected_version is not None and client_matches_selected
    if cli_verified_for_restart:
        return {
            "owner": "agent-bridge",
            "command": "agent-bridge service restart",
            "catalog_return_owner": "worktree-manager",
            "catalog_return_command": "worktree-manager update",
            "summary": (
                "Run 'agent-bridge service restart' to activate the installed selected "
                "daemon version (or run 'worktree-manager update' to reconcile the installation)."
                + catalog_note
            ),
        }

    return {
        "owner": "worktree-manager",
        "command": "worktree-manager update",
        "summary": (
            "Run 'worktree-manager update' to reconcile and activate the installed "
            "selected daemon version from the installation owner."
            + catalog_note
        ),
    }


def evaluate_serving_identity(
    info: dict[str, Any],
    *,
    base: str = "",
    forwarded: bool = False,
    client_version: str | None = None,
    client_protocol: int | None = None,
    client_min_protocol: int | None = None,
    install_root: Path | None = None,
    cli_prefix: Path | None = None,
    cli_module_path: Path | None = None,
) -> dict[str, Any]:
    """Compare live serving daemon identity against installed selected and CLI identities.

    Source/profile suffixes are reported strictly as descriptive ``build_label``
    metadata and are never treated as deployment proof on their own. Missing or
    incomparable evidence stays explicitly ``unknown``.
    """
    if client_version is None:
        from . import __version__

        client_version = __version__
    if client_protocol is None or client_min_protocol is None:
        from .protocol import HTTP_PROTOCOL_MIN_SUPPORTED, HTTP_PROTOCOL_VERSION

        if client_protocol is None:
            client_protocol = HTTP_PROTOCOL_VERSION
        if client_min_protocol is None:
            client_min_protocol = HTTP_PROTOCOL_MIN_SUPPORTED

    raw_version = info.get("version")
    daemon_version = (
        raw_version.strip() if isinstance(raw_version, str) and raw_version.strip() else None
    )
    raw_proto = info.get("protocol_version")
    daemon_proto = raw_proto if type(raw_proto) is int and raw_proto > 0 else None
    raw_min = info.get("min_protocol_version")
    daemon_min = raw_min if type(raw_min) is int and raw_min >= 0 else None

    endpoint_scope = (
        "forwarded" if forwarded else ("local" if _is_loopback_endpoint(base) else "remote")
    )
    is_local = endpoint_scope == "local"

    routed_active_version, routed_previous_version, slot_role = _routed_slot_fields(info)
    selected_version, selected_source, resolved_root = _selected_slot_info(
        install_root, is_local=is_local,
    )

    serving_desc = _describe_build(daemon_version)
    selected_desc = _describe_build(selected_version)
    client_desc = _describe_build(client_version)

    selected_missing_reason = {
        "unavailable_non_local": "selected_slot_unavailable_non_local",
        "unusable": "selected_slot_unusable",
    }.get(selected_source, "selected_slot_unavailable")

    if serving_desc["build_label"] in ("source", "source_profile") and selected_desc["build_label"] == "unqualified":
        selected_diff_build_reason = "serving_source_build_differs_from_selected"
    elif serving_desc["build_label"] == "unqualified" and selected_desc["build_label"] in ("source", "source_profile"):
        selected_diff_build_reason = "serving_differs_from_selected_source_build"
    else:
        selected_diff_build_reason = "serving_build_differs_from_selected"

    selected_cmp = _comparison_entry(
        daemon_version,
        selected_version,
        missing_reason=selected_missing_reason,
        incomparable_serving_reason="serving_version_incomparable",
        incomparable_target_reason="selected_version_incomparable",
        mismatch_reasons={
            "older": "serving_older_than_selected",
            "newer": "serving_newer_than_selected",
            "different_build": selected_diff_build_reason,
            "different": "serving_differs_from_selected",
        },
    )

    routed_mismatch_reason = (
        "serving_passive_differs_from_routed_active_slot"
        if slot_role == "passive"
        else "serving_differs_from_routed_active_slot"
    )
    routed_cmp = _comparison_entry(
        daemon_version,
        routed_active_version,
        missing_reason="routed_active_slot_unavailable",
        incomparable_serving_reason="serving_version_incomparable",
        incomparable_target_reason="routed_active_version_incomparable",
        mismatch_reasons={
            "older": routed_mismatch_reason,
            "newer": routed_mismatch_reason,
            "different_build": routed_mismatch_reason,
            "different": routed_mismatch_reason,
        },
    )

    client_cmp = _comparison_entry(
        daemon_version,
        client_desc["version"],
        missing_reason="client_version_unavailable",
        incomparable_serving_reason="serving_version_incomparable",
        incomparable_target_reason="client_version_incomparable",
        mismatch_reasons={
            "older": "serving_older_than_client",
            "newer": "serving_newer_than_client",
            "different_build": "serving_build_differs_from_client",
            "different": "serving_differs_from_client",
        },
    )

    protocol_cmp = _evaluate_protocol(
        daemon_proto, daemon_min, client_protocol, client_min_protocol,
    )

    reasons: list[str] = []

    def _add_reason(code: str | None) -> None:
        if code and code not in reasons:
            reasons.append(code)

    has_deployment_mismatch = (
        selected_cmp["status"] == "mismatch"
        or routed_cmp["status"] == "mismatch"
    )

    if has_deployment_mismatch:
        verdict = "mismatch"
        if selected_cmp["status"] == "mismatch":
            _add_reason(selected_cmp["reason"])
            if (
                selected_cmp["relation"] == "older"
                and serving_desc["build_label"] in ("source", "source_profile")
                and selected_desc["build_label"] == "unqualified"
            ):
                _add_reason("serving_source_build_differs_from_selected")
        if routed_cmp["status"] == "mismatch":
            _add_reason(routed_cmp["reason"])
    elif selected_cmp["status"] == "match" and (
        routed_active_version is None or routed_cmp["status"] == "match"
    ):
        verdict = "match"
    else:
        verdict = "unknown"
        if daemon_version is None:
            _add_reason("serving_version_missing")
        elif serving_desc["build_label"] == "unknown":
            _add_reason("serving_version_incomparable")
        if selected_cmp["status"] == "unknown":
            _add_reason(selected_cmp["reason"])
        if routed_active_version is not None and routed_cmp["status"] == "unknown":
            _add_reason(routed_cmp["reason"])

    client_matches_selected = (
        selected_version is not None
        and client_desc["version"] is not None
        and _compare_versions(client_desc["version"], selected_version) == "current"
        and _executing_in_selected_slot(
            resolved_root,
            selected_version,
            cli_prefix=cli_prefix,
            cli_module_path=cli_module_path,
        )
    )
    return_path = _build_return_path(
        verdict=verdict,
        is_local=is_local,
        serving_label=serving_desc["build_label"],
        selected_version=selected_version,
        selected_cmp=selected_cmp,
        routed_cmp=routed_cmp,
        client_cmp=client_cmp,
        protocol_cmp=protocol_cmp,
        slot_role=slot_role,
        client_matches_selected=client_matches_selected,
    )

    from .adoption_diagnostics import (
        RELAY_UNAVAILABLE,
        evaluate_adoption,
        inspect_relaunch_selection,
        relay_degraded_reason,
    )

    relaunch_selection = inspect_relaunch_selection(
        install_root=resolved_root if resolved_root is not None else install_root,
        is_local=is_local,
    )
    adoption_error: str | None = None
    if forwarded:
        adoption_live_state = "forwarded"
    elif not daemon_version:
        adoption_live_state = "unknown"
    elif info.get("ready") is not True:
        adoption_live_state = "unknown"
        adoption_error = "serving_not_ready"
    elif info.get("draining") is True:
        adoption_live_state = "unknown"
        adoption_error = "serving_draining"
    elif slot_role != "active" or routed_cmp["status"] != "match":
        adoption_live_state = "unknown"
        adoption_error = "routed_active_unverified"
    elif relay_degraded_reason(info) is not None:
        adoption_live_state = "degraded"
        adoption_error = RELAY_UNAVAILABLE
    else:
        adoption_live_state = "serving"
    adoption = evaluate_adoption(
        relaunch=relaunch_selection,
        live_state=adoption_live_state,
        live_version=daemon_version,
        comparison_relation=selected_cmp["relation"],
        error=adoption_error,
        owner_action=(
            return_path.get("command")
            if isinstance(return_path, dict) and isinstance(return_path.get("command"), str)
            else None
        ),
    )

    return {
        "schema": "agent-bridge.serving-identity",
        "version": 1,
        "verdict": verdict,
        "reasons": reasons,
        "serving": {
            **serving_desc,
            "protocol_version": daemon_proto,
            "min_protocol_version": daemon_min,
            "routed_active_version": routed_active_version,
            "routed_previous_version": routed_previous_version,
            "slot_role": slot_role,
            "endpoint_scope": endpoint_scope,
        },
        "selected": {
            **selected_desc,
            "source": selected_source,
        },
        "client": {
            **client_desc,
            "protocol_version": client_protocol,
            "min_protocol_version": client_min_protocol,
        },
        "comparisons": {
            "selected": selected_cmp,
            "routed_active": routed_cmp,
            "client": client_cmp,
            "protocol": protocol_cmp,
        },
        "relaunch_selection": relaunch_selection,
        "adoption": adoption,
        "return_path": return_path,
    }


def status_json_payload(
    info: dict[str, Any],
    *,
    base: str = "",
    forwarded: bool = False,
    client_version: str | None = None,
    client_protocol: int | None = None,
    client_min_protocol: int | None = None,
    install_root: Path | None = None,
) -> dict[str, Any]:
    """Return a copy of `/health` enriched with the CLI-owned ``serving_identity``."""
    identity = evaluate_serving_identity(
        info,
        base=base,
        forwarded=forwarded,
        client_version=client_version,
        client_protocol=client_protocol,
        client_min_protocol=client_min_protocol,
        install_root=install_root,
    )
    return {**info, "serving_identity": identity}


def format_status_identity_line(identity: dict[str, Any]) -> str:
    """Format a concise human-readable line naming serving and selected identities."""
    serving = identity["serving"]
    selected = identity["selected"]
    verdict = identity["verdict"]
    reasons = identity.get("reasons") or []

    serving_ver = serving.get("version") or "unknown"
    serving_label = serving.get("build_label")
    serving_text = (
        f"{serving_ver} ({serving_label})"
        if serving.get("version") and serving_label and serving_label != "unknown"
        else serving_ver
    )

    selected_ver = selected.get("version")
    selected_label = selected.get("build_label")
    selected_source = selected.get("source")
    if selected_ver:
        selected_text = (
            f"{selected_ver} ({selected_label})"
            if selected_label and selected_label != "unknown"
            else selected_ver
        )
    else:
        selected_text = f"unknown ({selected_source})"

    tag = f"{verdict}: {', '.join(reasons)}" if verdict != "match" and reasons else verdict
    return f"  Serving:  {serving_text} | Selected: {selected_text} [{tag}]"


def _format_warning_from_identity(identity: dict[str, Any]) -> str | None:
    serving = identity["serving"]
    selected = identity["selected"]
    client = identity["client"]
    comparisons = identity["comparisons"]
    selected_cmp = comparisons["selected"]
    routed_cmp = comparisons["routed_active"]
    client_cmp = comparisons["client"]
    protocol_cmp = comparisons["protocol"]

    daemon_version = serving.get("version")
    daemon_proto = serving.get("protocol_version")
    daemon_min = serving.get("min_protocol_version")
    client_version = client.get("version")
    client_protocol = client.get("protocol_version")
    selected_version = selected.get("version")
    routed_active = serving.get("routed_active_version")

    client_protocol_too_old = protocol_cmp["reason"] == "client_protocol_too_old"
    daemon_protocol_too_old = protocol_cmp["reason"] == "serving_protocol_too_old"
    protocol_incompatible = protocol_cmp["status"] == "incompatible"
    protocol_older = daemon_version is not None and protocol_cmp["status"] == "older"
    has_cli_or_protocol_skew = (
        client_cmp["status"] == "mismatch" or protocol_incompatible or protocol_older
    )

    if identity["verdict"] != "mismatch" and not has_cli_or_protocol_skew:
        return None

    show_proto = daemon_proto is not None and (protocol_incompatible or protocol_older)

    daemon_desc = daemon_version or "unknown"
    if serving.get("build_label") in ("source", "source_profile"):
        daemon_desc = f"{daemon_desc} [{serving['build_label']}]"
    if show_proto:
        if client_protocol_too_old:
            daemon_desc = f"{daemon_desc} (protocol {daemon_min or 0}-{daemon_proto})"
        else:
            daemon_desc = f"{daemon_desc} (protocol {daemon_proto})"

    expected_parts: list[str] = []
    if client_cmp["status"] == "mismatch" or protocol_older or protocol_incompatible:
        part = f"installed client is {client_version}"
        if show_proto:
            part = f"{part} (protocol {client_protocol})"
        expected_parts.append(part)
    if selected_cmp["status"] == "mismatch" and selected_version is not None:
        if not expected_parts or (
            client_version is not None
            and _compare_versions(selected_version, client_version) != "current"
        ):
            expected_parts.append(f"selected runtime slot is {selected_version}")
    if routed_cmp["status"] == "mismatch" and routed_active is not None:
        expected_parts.append(f"routed active slot is {routed_active}")
    expected_desc = ", ".join(expected_parts) if expected_parts else "expected build differs"

    daemon_stale = not client_protocol_too_old and (
        client_cmp["relation"] == "older"
        or protocol_older
        or daemon_protocol_too_old
        or selected_cmp["relation"] == "older"
    )
    if client_protocol_too_old:
        impact = (
            "; this client predates the daemon's minimum supported protocol and "
            "requests will fail with HTTP 426"
        )
    elif daemon_stale:
        impact = "; commands requiring newer capabilities may fail with HTTP 426"
    else:
        impact = ""

    return_path = identity.get("return_path") or {}
    remediation = return_path.get("summary")
    if not remediation:
        is_local = serving.get("endpoint_scope") == "local"
        if client_protocol_too_old or (
            client_cmp["relation"] == "newer"
            and not protocol_older
            and not daemon_protocol_too_old
        ):
            remediation = (
                "Update the agent-bridge client via 'worktree-manager update' "
                "or verify the active installation."
            )
        elif not is_local:
            remediation = (
                "Restart the host agent-bridge service (or run 'worktree-manager update' "
                "on the host) to activate the current daemon version."
            )
        elif selected_cmp["status"] == "match":
            remediation = (
                "The serving daemon matches the installed selected slot; "
                "verify which agent-bridge CLI executable is on PATH."
            )
        else:
            remediation = (
                "Run 'worktree-manager update' to reconcile and activate the "
                "installed selected daemon version from the installation owner."
            )
    return (
        f"[WARN] Daemon version skew: running daemon is {daemon_desc}, "
        f"{expected_desc}{impact}. {remediation}"
    )


def format_status_skew_warning(
    info: dict[str, Any],
    *,
    base: str = "",
    forwarded: bool = False,
    client_version: str | None = None,
    client_protocol: int | None = None,
    client_min_protocol: int | None = None,
    install_root: Path | None = None,
    cli_prefix: Path | None = None,
    cli_module_path: Path | None = None,
) -> str | None:
    """Return an actionable warning when the running daemon is skewed from selected/client."""
    identity = evaluate_serving_identity(
        info,
        base=base,
        forwarded=forwarded,
        client_version=client_version,
        client_protocol=client_protocol,
        client_min_protocol=client_min_protocol,
        install_root=install_root,
        cli_prefix=cli_prefix,
        cli_module_path=cli_module_path,
    )
    return _format_warning_from_identity(identity)


def print_status_health(
    info: dict[str, Any], *, base: str = "", forwarded: bool = False,
) -> None:
    """Print human-readable daemon health, explicit identity line, and any skew warning."""
    from .adoption_diagnostics import relay_degraded_reason

    svc = info.get("service", "agent-bridge")
    if (reason := relay_degraded_reason(info)) is not None:
        print(f"[WARN] agent-bridge is running (degraded: credential relay unavailable -- {reason})")
    elif base:
        print(f"[OK] agent-bridge is running -- {svc} ({base})")
    else:
        print(f"[OK] agent-bridge is running -- {svc}")
    identity = evaluate_serving_identity(info, base=base, forwarded=forwarded)
    print(format_status_identity_line(identity))
    warning = _format_warning_from_identity(identity)
    if warning:
        print(warning)


def unreattached_legacy_restart_sessions(
    sessions: dict[str, Any], reattached_ids: set[str],
) -> list[str]:
    """Return previously active/recoverable legacy sessions still stopped after restart."""
    from .session_status import SessionStatus

    pre_restart_recoverable = {
        SessionStatus.IDLE.value,
        SessionStatus.RUNNING.value,
        SessionStatus.STARTING.value,
        SessionStatus.STOPPED.value,
    }
    return sorted(
        sid
        for sid, session in sessions.items()
        if sid not in reattached_ids
        and getattr(session, "restart_status", None) in pre_restart_recoverable
        and getattr(session, "status", None) == SessionStatus.STOPPED
        and bool(getattr(session, "background_recovery_enabled", True))
    )


