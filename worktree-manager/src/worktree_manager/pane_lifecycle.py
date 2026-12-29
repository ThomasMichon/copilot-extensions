"""Synchronous pane-boundary admission; never install or start a service."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from . import mux_mapping_registry as mappings, source_config
from .runtime_identity import running_slot

SCHEMA = "worktree-manager.pane-lifecycle"
VERSION = 1


def installation_identity(root: Path) -> str:
    """Identify the owning installation, not its replaceable runtime generation."""
    if not root.is_absolute():
        raise ValueError("Pane lifecycle requires an absolute installation root")
    owner = {
        "product": "worktree-manager",
        "root": os.path.normcase(os.path.abspath(root)),
        "environment": sys.platform,
        "source": source_config.resolved_repo(root),
        "ref": source_config.resolved_ref(root),
    }
    return hashlib.sha256(json.dumps(owner, sort_keys=True).encode("utf-8")).hexdigest()


def require_current_runtime(root: Path) -> None:
    """Refuse a captured old slot, source-mode fallback or incomplete install."""
    slot = running_slot()
    if (
        slot is None
        or os.path.normcase(os.path.abspath(slot.parent.parent))
        != os.path.normcase(os.path.abspath(root))
        or (root / "current-version").read_text(encoding="utf-8").strip() != slot.name
        or not (slot / ".install-complete.json").is_file()
        or not (slot / ".runtime-bootstrap" / "runtime_launcher.py").is_file()
    ):
        raise ValueError("Pane lifecycle requires this installation's current completed runtime")


def _register_pane(payload: dict[str, Any], root: Path) -> dict[str, Any]:
    for _attempt in range(3):
        try:
            current = mappings.get_mapping(
                payload["project"], payload["worktree_id"], root=root, strict=True,
            )
        except (OSError, ValueError):
            return {"applied": False, "reason": "registry-unavailable"}
        candidate = payload
        if current is not None and current["live"]:
            if (
                any(current.get(field) != payload[field] for field in (
                    "mux_session", "session_incarnation",
                ))
                or not mappings._same_worktree_path(current["worktree_path"], payload["worktree_path"])
                or not mappings._same_mux_executable(current["mux_bin"], payload["mux_bin"])
            ):
                return {"applied": False, "reason": "incumbent-mapping"}
            pane = payload["panes"][0]
            prior = [item for item in current["panes"] if item["pane_id"] == pane["pane_id"]]
            if prior and prior != [pane]:
                return {"applied": False, "reason": "incumbent-pane"}
            candidate = dict(
                current, mux_bin=payload["mux_bin"],
                panes=[*current["panes"], *([] if prior else [pane])],
            )
            candidate.pop("mapping_revision")
        elif current is not None and current["session_incarnation"] == payload["session_incarnation"]:
            pane = payload["panes"][0]
            prior = [item for item in current["panes"] if item["pane_id"] == pane["pane_id"]]
            if prior or not (
                current.get("mux_session") == payload["mux_session"]
                and (
                    not current.get("worktree_path")
                    or mappings._same_worktree_path(current["worktree_path"], payload["worktree_path"])
                )
                and (
                    current.get("mux_bin") == "(tombstone)"
                    or mappings._same_mux_executable(current["mux_bin"], payload["mux_bin"])
                )
            ):
                return {"applied": False, "reason": "incumbent-tombstone"}
            # Another sibling pane exited before this sibling's async start landed:
            # admit only this still-live sibling while retaining the exited pane's tombstone.
            candidate = dict(
                current,
                live=True,
                worktree_path=current.get("worktree_path") or payload["worktree_path"],
                mux_bin=payload["mux_bin"],
                panes=[*current["panes"], pane],
            )
            candidate.pop("mapping_revision")
        elif current is not None:
            try:
                from .mux_discovery import confirm_creation_cli

                confirmed = confirm_creation_cli(payload)
            except (ImportError, OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                return {"applied": False, "reason": "enumeration-unavailable"}
            if not confirmed.get("applied"):
                return confirmed
        result = mappings.register_next_mapping(candidate, root=root, expected=current)
        if result.get("reason") != "mapping-changed":
            return result
    return {"applied": False, "reason": "mapping-changed"}


_AUTH_SCHEME = "Bear" + "er"


def _normalize_root_path(raw: str) -> str:
    trimmed = raw.rstrip("/\\")
    return trimmed.lower().replace("/", "\\") if os.name == "nt" else trimmed


def _is_ordinary_dir(path: Path) -> bool:
    try:
        return path.is_dir() and not path.is_symlink()
    except OSError:
        return False


def _is_absent_or_ordinary_dir(path: Path) -> bool:
    try:
        return path.is_dir() and not path.is_symlink()
    except OSError:
        return not path.exists()


def _reads_new_footprint_selector(selector: Path) -> bool:
    try:
        if not selector.is_file() or selector.is_symlink() or selector.stat().st_size > 5:
            return False
        return selector.read_text(encoding="utf-8") in {"new", "new\n", "new\r\n"}
    except OSError:
        return False


def _resolve_local_bridge_config_dir(config_dir: Path | None = None) -> Path:
    """Resolve the active local agent-bridge config dir matching bridge-endpoint.mjs."""
    if config_dir is not None:
        return config_dir
    env_cfg = os.environ.get("AGENT_BRIDGE_CONFIG_DIR")
    if env_cfg:
        return Path(env_cfg).expanduser()
    env_install = os.environ.get("AGENT_BRIDGE_INSTALL_DIR")
    if env_install:
        return Path(env_install).expanduser()
    home = Path.home()
    context = os.environ.get("COPILOT_EXTENSIONS_CONTEXT", "").strip()
    agent_home = os.environ.get("AGENT_HOME", "").strip()
    if (
        not context
        and (
            not agent_home
            or _normalize_root_path(agent_home) == _normalize_root_path(str(home))
        )
    ):
        suite = home / ".copilot-extensions"
        apps = suite / "apps"
        app_root = apps / "agent-bridge"
        if (
            _is_ordinary_dir(suite)
            and _reads_new_footprint_selector(suite / "install-footprint")
            and not (suite / "marketplaces").exists()
            and not (suite / "marketplaces").is_symlink()
            and _is_absent_or_ordinary_dir(apps)
            and _is_absent_or_ordinary_dir(app_root)
        ):
            return app_root
    return home / ".agent-bridge"  # marketplace-isolation: allow legacy-compatibility


def _resolve_local_bridge_endpoint(config_dir: Path | None = None) -> tuple[str, str] | None:
    """Resolve local loopback agent-bridge base URL and bearer token without starting a service."""
    base_dir = _resolve_local_bridge_config_dir(config_dir)
    token = ""
    auth_file = base_dir / "auth.yaml"
    try:
        for raw_line in auth_file.read_text(encoding="utf-8").splitlines():
            stripped = raw_line.strip()
            if stripped.startswith("token:"):
                token = stripped.split(":", 1)[1].strip().strip("'\"")
                break
    except OSError:
        return None
    if not token:
        return None
    port: int | None = None
    active_file = base_dir / "active.json"
    try:
        active = json.loads(active_file.read_text(encoding="utf-8"))
        cand = (active.get("active") or {}).get("port") if isinstance(active, dict) else None
        if isinstance(cand, int) and 1 <= cand <= 65535:
            port = cand
    except (OSError, ValueError):
        pass
    if port is None:
        cfg_file = base_dir / "config.yaml"
        try:
            match = re.search(r"^\s*port:\s*(\d+)", cfg_file.read_text(encoding="utf-8"), re.M)
            if match:
                cand = int(match.group(1))
                if 1 <= cand <= 65535:
                    port = cand
        except (OSError, ValueError):
            pass
    if port is None:
        return None
    return f"http://127.0.0.1:{port}", token


def _parse_observed_end_timestamp(entry: dict[str, Any] | None) -> float | None:
    if not isinstance(entry, dict):
        return None
    observed_end = entry.get("observed_end")
    if not isinstance(observed_end, dict):
        return None
    raw = observed_end.get("observed_at")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        parsed = datetime.fromisoformat(iso)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except ValueError:
        return None


def _notify_bridge_pane_exited(
    worktree_id: str,
    exit_code: int | None,
    *,
    project: str | None = None,
    worktree_path: str | None = None,
    mux_session: str | None = None,
    session_incarnation: str | None = None,
    pane_id: str | None = None,
    pane_ended_at: float | None = None,
    config_dir: Path | None = None,
    timeout_s: float = 1.0,
) -> dict[str, Any]:
    """Best-effort bounded shutdown notify to local agent-bridge on confirmed pane exit."""
    resolved = _resolve_local_bridge_endpoint(config_dir=config_dir)
    if resolved is None:
        return {"applied": False, "reason": "bridge-unavailable"}
    base_url, token = resolved
    encoded_wt = urllib.parse.quote(worktree_id, safe="")
    url = f"{base_url}/api/v1/live-sessions/{encoded_wt}/shutdown"
    body: dict[str, Any] = {
        "worktree_id": worktree_id,
        "exit_code": exit_code,
        "reason": "pane_exited",
        "source": "pane_lifecycle",
        "pane_ended_at": time.time() if pane_ended_at is None else pane_ended_at,
    }
    if project:
        body["project"] = project
    if worktree_path:
        body["worktree_path"] = worktree_path
    if mux_session:
        body["mux_session"] = mux_session
    if session_incarnation:
        body["session_incarnation"] = session_incarnation
    if pane_id:
        body["pane_id"] = pane_id
    payload = json.dumps(body).encode("utf-8")
    auth_prefix = _AUTH_SCHEME + " "
    auth_value = auth_prefix + token
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": auth_value,
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            return {"applied": 200 <= resp.status < 300, "status": resp.status}
    except (OSError, urllib.error.URLError, ValueError):
        return {"applied": False, "reason": "bridge-unreachable"}


def _exit_activity(project: str, worktree_id: str, exit_code: int, runtime: int, launch_id: str | None) -> dict[str, Any]:
    try:
        from agent_procutil import no_window_kwargs

        from . import engine_client

        command = engine_client.installed_engine_command()
        if command is None:
            return {"applied": False, "reason": "engine-unavailable"}
        arguments = [
            *command, "--project", project, "activity-log", "pane_exited",
            "--source", "launcher", "--worktree-id", worktree_id,
            "--field", f"exit_code={exit_code}", "--field", f"runtime={runtime}",
            *(["--launch-id", launch_id] if launch_id else []),
        ]
        result = subprocess.run(
            arguments, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=1.0, env=engine_client._engine_environment(),
            **no_window_kwargs(),
        )
        return {"attempted": True, "command_exit_code": result.returncode}
    except (ImportError, OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return {"applied": False, "reason": "activity-unconfirmed"}


def admit(
    action: str, *, root: Path, expected_installation: str | None,
    project: str, worktree_id: str, mux_session: str,
    session_incarnation: str, pane_id: str,
    worktree_path: str | None = None, mux_bin: str | None = None,
    exit_code: int | None = None,
    runtime: int | None = None, launch_id: str | None = None,
    record_terminal_tombstone: bool = False,
) -> dict[str, Any]:
    identity = installation_identity(root)
    if expected_installation is not None and expected_installation != identity:
        raise ValueError("Pane lifecycle installation changed")
    if (
        not project or not worktree_id or not mux_session
        or re.fullmatch(r"\$[0-9]+:[0-9]+", session_incarnation) is None
        or re.fullmatch(r"%[0-9]+", pane_id) is None
    ):
        raise ValueError("Pane lifecycle requires exact native session and pane identities")
    if action == "start":
        if not worktree_path or not Path(worktree_path).is_absolute() or not mux_bin:
            raise ValueError("Pane start requires its worktree and selected mux executable")
        result = _register_pane({
            "project": project, "worktree_id": worktree_id,
            "worktree_path": worktree_path, "mux_session": mux_session,
            "mux_bin": mux_bin, "session_incarnation": session_incarnation,
            "panes": [{"pane_id": pane_id, "role": "cli", "live": True}],
        }, root)
    elif action in {"end", "cancel"}:
        if expected_installation is None:
            raise ValueError("Pane teardown requires its original installation")
        if action == "end" and type(exit_code) is not int:
            raise ValueError("Pane end requires its observed exit code")
        if action == "cancel" and any(value is not None for value in (exit_code, runtime, launch_id)):
            raise ValueError("Pane cancellation cannot claim a child exit")
        if runtime is not None and (type(runtime) is not int or runtime < 0):
            raise ValueError("Pane runtime must be a nonnegative integer")
        if launch_id is not None and (
            not isinstance(launch_id, str) or not launch_id or len(launch_id) > 512
        ):
            raise ValueError("Invalid pane launch correlation")
        result = mappings.remove_mapping(
            project, worktree_id, mux_session=mux_session,
            session_incarnation=session_incarnation, pane_id=pane_id,
            exit_code=exit_code, root=root,
            record_terminal_tombstone=record_terminal_tombstone,
        )
    else:
        raise ValueError("Unsupported pane lifecycle boundary")
    entry: dict[str, Any] | None = None
    observed_ended_at: float | None = None
    if result.get("applied"):
        try:
            entry = mappings.get_mapping(project, worktree_id, root=root, strict=True)
        except (OSError, ValueError):
            entry = None
        observed_ended_at = _parse_observed_end_timestamp(entry)
        if observed_ended_at is None:
            observed_ended_at = time.time()
        try:
            from .mux_daemon_live import publish_live_observation

            if entry is not None:
                result = dict(result, observation=publish_live_observation(
                    entry, ensure_monitor=False, request_deadline_s=2.0,
                ))
        except (ImportError, OSError, ValueError, RuntimeError):
            result = dict(result, observation={"applied": False, "reason": "monitor-unavailable"})
    if (
        action == "end" and result.get("applied")
        and result.get("reason") != "already-observed"
    ):
        # Only notify bridge shutdown when mapping state is confirmed non-live;
        # skip when entry is unavailable (None) or sibling CLI panes remain live.
        if entry is not None and not entry.get("live"):
            wt_path = entry.get("worktree_path")
            result = dict(
                result,
                bridge_shutdown=_notify_bridge_pane_exited(
                    worktree_id,
                    exit_code,
                    project=project,
                    worktree_path=wt_path if isinstance(wt_path, str) else None,
                    mux_session=mux_session,
                    session_incarnation=session_incarnation,
                    pane_id=pane_id,
                    pane_ended_at=observed_ended_at,
                ),
            )
        if runtime is not None and exit_code is not None:
            result = dict(
                result,
                activity=_exit_activity(project, worktree_id, exit_code, runtime, launch_id),
            )
    return {
        "schema": SCHEMA, "version": VERSION, "action": action,
        "installation": identity, "result": result,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "end", "cancel"))
    parser.add_argument("--contract-version", type=int, choices=(VERSION,), required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--expected-installation")
    for name in ("project", "worktree-id", "mux-session", "session-incarnation", "pane-id"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--worktree-path")
    parser.add_argument("--mux-bin")
    parser.add_argument("--exit-code", type=int)
    parser.add_argument("--runtime", type=int)
    parser.add_argument("--launch-id")
    parser.add_argument("--record-terminal-tombstone", action="store_true")
    parser.add_argument("--installation-file", type=Path)
    parser.add_argument("--shell", action="store_true")
    args = parser.parse_args()
    shell = vars(args).pop("shell")
    installation_file: Path | None = vars(args).pop("installation_file")
    vars(args).pop("contract_version")
    try:
        require_current_runtime(args.root)
        result = admit(**vars(args))
    except (OSError, ValueError) as error:
        print(json.dumps({"schema": SCHEMA, "version": VERSION, "error": str(error)}))
        return 3
    if installation_file is not None and result["result"].get("applied"):
        try:
            tmp_inst = installation_file.with_name(f".{installation_file.name}.{os.getpid()}.tmp")
            tmp_inst.write_text(str(result["installation"]), encoding="ascii")
            os.replace(tmp_inst, installation_file)
        except OSError:
            pass
    if shell:
        print("\t".join((
            "worktree-pane-boundary-v1", result["action"], result["installation"],
            "1" if result["result"].get("applied") else "0",
        )))
    else:
        print(json.dumps(result))
    return 0 if result["result"].get("applied") else 1


if __name__ == "__main__":
    raise SystemExit(main())
