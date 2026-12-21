"""Native connected-session admission at the existing Manager IPC boundary."""

from __future__ import annotations

import logging
import os
import re
import subprocess
from collections.abc import Callable
from datetime import datetime
from pathlib import PureWindowsPath
from typing import Any

from agent_procutil import no_window_kwargs
from agent_remote_driver.mux_observation import (
    list_psmux as list_psmux,
    observe_psmux as observe_psmux,
)

from .mux_child_process import run as run_mux_child
from .mux_mapping_registry import MuxMappingRegistry

KIND = "mux-discover-v1"
LOG = logging.getLogger(__name__)


def passive_cli_supported(binary: str) -> bool:
    """PSMux startup cleanup makes nominal read commands unsafe to observe with."""
    return PureWindowsPath(binary).stem.casefold() != "psmux"


def confirm_creation_cli(payload: dict[str, Any]) -> dict[str, Any]:
    """Confirm the actual launch pane; psmux's session_path may remain HOME."""
    if not passive_cli_supported(payload["mux_bin"]):
        observed = observe_psmux(payload["mux_session"], timeout=2)
        if observed.status != "present":
            return {"applied": False, "reason": "enumeration-unavailable"}
        if observed.incarnation != payload["session_incarnation"]:
            return {"applied": False, "reason": "stale-incarnation"}
        matches = [p for p in observed.panes if p.pane_id == payload["panes"][0]["pane_id"]]
        if len(matches) != 1 or matches[0].dead or not matches[0].path:
            return {"applied": False, "reason": "cli-unconfirmed"}
        if os.path.normcase(os.path.realpath(matches[0].path)) != os.path.normcase(
            os.path.realpath(payload["worktree_path"])
        ):
            return {"applied": False, "reason": "unattributed-path"}
        return {"applied": True}
    try:
        probe = run_mux_child(
            [payload["mux_bin"], "list-panes", "-s", "-t", "=" + payload["mux_session"], "-F",
             "#{pane_id}\t#{pane_dead}\t#{session_name}\t"
             "#{session_id}:#{session_created}\t#{pane_current_path}"],
            capture_output=True, text=True, timeout=2, **no_window_kwargs(),
        )
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return {"applied": False, "reason": "enumeration-unavailable"}
    if probe.returncode or not isinstance(probe.stdout, str):
        return {"applied": False, "reason": "enumeration-unavailable"}
    rows = [line.split("\t") for line in probe.stdout.splitlines() if line.strip()]
    if any(
        len(row) != 5 or not re.fullmatch(r"%[0-9]+", row[0])
        or row[1] not in {"0", "1"} or row[2] != payload["mux_session"]
        or not re.fullmatch(r"\$[0-9]+:[0-9]+", row[3])
        for row in rows
    ) or len({row[0] for row in rows}) != len(rows) or len({row[3] for row in rows}) > 1:
        return {"applied": False, "reason": "session-unconfirmed"}
    if rows and rows[0][3] != payload["session_incarnation"]:
        return {"applied": False, "reason": "stale-incarnation"}
    matched_rows = [row for row in rows if row[0] == payload["panes"][0]["pane_id"]]
    if len(matched_rows) != 1 or matched_rows[0][1] != "0" or not matched_rows[0][4]:
        return {"applied": False, "reason": "cli-unconfirmed"}
    if os.path.normcase(os.path.realpath(matched_rows[0][4])) != os.path.normcase(
        os.path.realpath(payload["worktree_path"])
    ):
        return {"applied": False, "reason": "unattributed-path"}
    return {"applied": True}


def _valid_native_incarnation(value: object) -> bool:
    if not isinstance(value, str):
        return False
    session_id, separator, created = value.partition(":")
    return bool(
        separator and session_id.startswith("$")
        and session_id[1:].isdecimal() and created.isdecimal()
    )


def parse_rendered_at(value: str) -> float | None:
    """Best-effort ISO-8601 -> epoch-seconds parse for ordering renders.

    An unparseable render retains the existing unorderable/not-older contract;
    this fence rejects old renders, not an additional class of new requests.
    """
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


def handle_discovery(
    registry: MuxMappingRegistry, payload: dict[str, Any], runtime: Any = None,
    handler_tracker: Any = None,
) -> dict[str, Any]:
    from .mux_daemon_live import _mapping_to_observation

    if runtime is not None and not runtime.accepting_requests():
        return {"applied": False, "reason": "draining"}
    if handler_tracker is not None:
        handler_tracker.enter()
    try:
        result = discover_mapping(registry, payload)
    finally:
        if handler_tracker is not None:
            handler_tracker.exit()
    if result.get("applied"):
        result["entry"] = _mapping_to_observation(result["entry"])
    return result


def status_key_content(payload: dict[str, Any], values: dict[str, Any]) -> dict[str, Any]:
    """Different mapping identities must not coalesce onto an earlier render."""
    return {"values": values, **{
        field: payload[field] for field in (
            "mapping_revision", "mux_session", "session_incarnation",
        ) if field in payload
    }}


def status_fence_failure(
    entry: dict[str, Any], payload: dict[str, Any], *,
    registry: MuxMappingRegistry | None = None,
) -> dict[str, Any] | None:
    if any(
        field in payload and payload[field] != entry.get(field)
        for field in ("mapping_revision", "mux_session", "session_incarnation")
    ):
        return {"applied": False, "reason": "stale-mapping"}
    if entry.get("native_session_incarnation"):
        confirmed = confirm_native_session(
            entry, connected_only=False, require_worktree_path=False,
        )
        if not confirmed.get("applied"):
            if confirmed.get("reason") == "session-absent" and registry is not None:
                return retire_missing_mapping(registry, entry)
            return confirmed
    return None


def retire_missing_mapping_with_status(
    registry: MuxMappingRegistry,
    entry: dict[str, Any],
    *,
    publish: Callable[..., dict[str, Any]] | None = None,
    ensure_monitor: bool = False,
) -> tuple[dict[str, Any] | None, bool]:
    """Retire a confirmed-absent mapping; return ``(tombstone, published)``."""
    from .mux_daemon_live import publish_live_observation

    publish_fn = publish if publish is not None else publish_live_observation
    result = registry.remove(
        entry["project"], entry["worktree_id"],
        mapping_revision=entry["mapping_revision"], mux_session=entry["mux_session"],
        session_incarnation=entry.get("session_incarnation"),
        mux_bin=entry.get("mux_bin"),
    )
    if result.get("applied"):
        current = registry.get(entry["project"], entry["worktree_id"])
        if current is not None and not current["live"] and all(
            current.get(field) == entry.get(field)
            for field in ("mapping_revision", "mux_session", "session_incarnation", "mux_bin")
        ):
            pub_result = publish_fn(current, ensure_monitor=ensure_monitor)
            return current, bool(isinstance(pub_result, dict) and pub_result.get("applied"))
    return None, True


def retire_missing_mapping(
    registry: MuxMappingRegistry,
    entry: dict[str, Any],
    *,
    publish: Callable[..., dict[str, Any]] | None = None,
    ensure_monitor: bool = False,
) -> dict[str, Any]:
    retire_missing_mapping_with_status(
        registry, entry, publish=publish, ensure_monitor=ensure_monitor,
    )
    return {"applied": False, "reason": "not-live"}


def list_live_sessions(
    mux_bin: str, *, timeout_s: float = 2.0,
) -> dict[str, str | None] | None:
    """Batch-enumerate live sessions for ``mux_bin``; fail closed (``None``) on error."""
    if not passive_cli_supported(mux_bin):
        observed = list_psmux(timeout=min(timeout_s, 5.0))
        if observed is None or any(
            item.status not in {"present", "absent"} for item in observed.values()
        ):
            return None
        return {
            name: item.incarnation
            for name, item in observed.items()
            if item.status == "present"
        }
    try:
        probe = run_mux_child(
            [mux_bin, "list-sessions", "-F", "#{session_name}\t#{session_id}:#{session_created}"],
            capture_output=True, text=True, timeout=timeout_s, **no_window_kwargs(),
        )
    except (OSError, RuntimeError, subprocess.SubprocessError, UnicodeError) as exc:
        LOG.warning("Batch mux session enumeration failed using %s: %s", mux_bin, exc)
        return None
    if probe.returncode != 0:
        if (
            (probe.stdout is None or isinstance(probe.stdout, str))
            and (probe.stderr is None or isinstance(probe.stderr, str))
            and _is_empty_tmux_listing(mux_bin, probe)
        ):
            return {}
        return None
    if not isinstance(probe.stdout, str) or (probe.stderr or "").strip():
        return None
    sessions: dict[str, str | None] = {}
    for line in probe.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if (
            len(parts) != 2
            or not parts[0]
            or not _valid_native_incarnation(parts[1])
            or parts[0] in sessions
        ):
            return None
        sessions[parts[0]] = parts[1]
    return sessions


def mapping_confirmed_absent(
    entry: dict[str, Any], live_sessions: dict[str, str | None],
) -> bool:
    """Return True only when ``live_sessions`` proves this mapping's session is gone."""
    name = entry["mux_session"]
    if name not in live_sessions:
        return True
    expected = entry.get("session_incarnation")
    observed = live_sessions[name]
    return (
        _valid_native_incarnation(expected)
        and _valid_native_incarnation(observed)
        and observed != expected
    )


def _is_tmux_binary(binary: object) -> bool:
    if not isinstance(binary, str) or not binary:
        return False
    name = binary.replace("\\", "/").rsplit("/", 1)[-1].casefold().removesuffix(".exe")
    return name == "tmux"


def initial_status_values(
    entry: dict[str, Any],
    values: dict[str, Any],
    *,
    force_formats: bool = False,
) -> dict[str, Any]:
    """Use the launcher's cached-option formats through the existing status writer."""
    is_discovered = bool(entry.get("native_session_incarnation"))
    is_managed_tmux = bool(entry.get("worktree_id")) and _is_tmux_binary(entry.get("mux_bin"))
    if not (is_discovered or is_managed_tmux):
        return values
    if not force_formats and entry.get("last_status_rendered_at"):
        return values
    if not ("@aw_ctx" in values or "@aw_seg" in values):
        return values
    return {
        "status": "on", "status-interval": "15",
        "status-left-length": "100", "status-left": "#{@aw_ctx} ",
        "status-right-length": "150", "status-right": "#{@aw_seg} %H:%M ",
        "window-status-format": " ", "window-status-current-format": " ",
        **values,
    }


def discover_mapping(registry: MuxMappingRegistry, payload: dict[str, Any]) -> dict[str, Any]:
    """Admit native-confirmed identity only against the pre-probe registry snapshot."""
    for key in ("project", "worktree_id", "worktree_path", "mux_session",
                "mux_bin", "session_incarnation"):
        if not isinstance(payload.get(key), str) or not payload[key]:
            raise ValueError(f"mux-discover-v1 missing {key!r}")
    name = payload["mux_session"]
    if name != "wt-" + payload["worktree_id"].replace(".", "_"):
        return {"applied": False, "reason": "unattributed-session"}
    incumbent = registry.get(payload["project"], payload["worktree_id"])
    confirmed = confirm_native_session(payload, connected_only=True)
    if not confirmed.get("applied"):
        return confirmed
    return registry.discover(
        dict(payload, attached_clients=confirmed["attached_clients"]), expected=incumbent,
    )


def _is_empty_tmux_listing(binary: str, result: subprocess.CompletedProcess[str]) -> bool:
    """Mirror the engine's mux_list_result contract without crossing process ownership."""
    name = binary.replace("\\", "/").rsplit("/", 1)[-1].casefold().removesuffix(".exe")
    if name != "tmux" or result.returncode != 1 or (result.stdout or "").strip():
        return False
    message = (result.stderr or "").strip()
    return bool(
        re.fullmatch(r"no server running on [^\r\n]+", message)
        or re.fullmatch(
            r"error connecting to [^\r\n]+ \(No such file or directory\)",
            message,
        )
    )


def legacy_session_presence(
    binary: str, session: str, probe: Callable[[], subprocess.CompletedProcess[Any]],
) -> bool | None:
    """Classify a bounded legacy probe without turning failures into retirement."""
    if not passive_cli_supported(binary):
        observation = observe_psmux(session)
        return (
            observation.status == "present"
            if observation.status in {"present", "absent"} else None
        )
    try:
        result = probe()
        stdout = result.stdout.decode(errors="replace") if isinstance(result.stdout, bytes) else result.stdout
        stderr = result.stderr.decode(errors="replace") if isinstance(result.stderr, bytes) else result.stderr
        if result.returncode == 0:
            return None if (stderr or "").strip() else True
        evidence = subprocess.CompletedProcess(result.args, result.returncode, stdout, stderr)
        if _is_empty_tmux_listing(binary, evidence) or (
            result.returncode == 1 and not (stdout or "").strip()
            and (stderr or "").strip() == f"can't find session: {session}"
        ):
            return False
        return None
    except Exception:
        return None


def confirm_native_session(
    payload: dict[str, Any], *, connected_only: bool, timeout_s: float = 2.0,
    require_worktree_path: bool = True,
    psmux_inventory: Callable[[], dict[str, tuple[str, int]]] | None = None,
) -> dict[str, Any]:
    """A failed enumeration remains unknown and cannot mutate a stored fence.

    ``psmux_inventory`` lets a caller share one native inventory across
    several psmux probes; a failed inventory is unknown, never absence."""
    name = payload["mux_session"]
    if not _valid_native_incarnation(payload.get("session_incarnation")):
        LOG.warning("Refusing malformed native mux identity for %s", name)
        return {"applied": False, "reason": "session-unconfirmed"}
    if not passive_cli_supported(payload["mux_bin"]):
        observed = observe_psmux(name, timeout=min(timeout_s, 5), _inventory=psmux_inventory)
        if observed.status != "present":
            return {
                "applied": False,
                "reason": "session-absent" if observed.status == "absent" else "enumeration-unavailable",
            }
        if observed.incarnation != payload["session_incarnation"]:
            return {"applied": False, "reason": "stale-incarnation"}
        expected = os.path.normcase(os.path.realpath(payload["worktree_path"]))
        if require_worktree_path and not any(
            p.path and os.path.normcase(os.path.realpath(p.path)) == expected
            for p in observed.panes
        ):
            return {"applied": False, "reason": "unattributed-path"}
        if observed.clients is None or (connected_only and observed.clients <= 0):
            return {"applied": False, "reason": "not-connected"}
        return {"applied": True, "attached_clients": observed.clients}
    try:
        probe = run_mux_child(
            [payload["mux_bin"], "list-panes", "-a", "-F",
             "#{session_name}\t#{session_attached}\t#{session_id}:#{session_created}\t#{pane_current_path}"],
            capture_output=True, text=True, timeout=timeout_s, **no_window_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        LOG.warning("Connected mux discovery probe failed for %s: %s", name, exc)
        return {"applied": False, "reason": "enumeration-unavailable"}
    if probe.returncode != 0:
        if (
            (probe.stdout is None or isinstance(probe.stdout, str))
            and (probe.stderr is None or isinstance(probe.stderr, str))
            and _is_empty_tmux_listing(payload["mux_bin"], probe)
        ):
            return {"applied": False, "reason": "session-absent"}
        return {"applied": False, "reason": "enumeration-unavailable"}
    if not isinstance(probe.stdout, str) or (probe.stderr or "").strip():
        return {"applied": False, "reason": "session-unconfirmed"}
    rows = [line.split("\t", 3) for line in probe.stdout.splitlines() if line.strip()]
    if any(
        len(row) != 4 or not row[0] or not row[1].isdecimal()
        or not _valid_native_incarnation(row[2])
        for row in rows
    ):
        return {"applied": False, "reason": "session-unconfirmed"}
    matches = [row for row in rows if row[0] == name]
    if not matches:
        return {"applied": False, "reason": "session-absent"}
    if len({(row[1], row[2]) for row in matches}) != 1:
        return {"applied": False, "reason": "session-unconfirmed"}
    _, count, incarnation, _ = matches[0]
    if incarnation != payload["session_incarnation"]:
        return {"applied": False, "reason": "stale-incarnation"}
    expected_path = os.path.normcase(os.path.realpath(payload["worktree_path"]))
    if require_worktree_path and not any(
        row[3] and os.path.normcase(os.path.realpath(row[3])) == expected_path
        for row in matches
    ):
        return {"applied": False, "reason": "unattributed-path"}
    if not count.isdecimal() or (connected_only and int(count) <= 0):
        return {"applied": False, "reason": "not-connected"}
    return {"applied": True, "attached_clients": int(count)}
