"""Local-only crash-candidate detection and opt-in login ``auto-embody`` reconciliation.

This module implements two strictly separated responsibilities:

1. :func:`detect_recovery_candidates`: **evidence-only** crash detection. Scans
   local active worktrees whose authoritative head session never recorded a
   graceful end and is confirmed dead with no live mux session, marking them
   ``recovery_candidate = True`` in their ``.startup`` sidecar. Fails closed on
   unknown liveness or unavailable mux state and **never launches processes**.
2. :func:`reconcile_startup_policies`: **opt-in** local login reconciliation for
   worktrees explicitly marked ``startup_policy = "auto-embody"``. Enforces
   local-environment ownership, active/non-paused/no-pending-handoff guards,
   single-writer liveness and mux/ACP probes, per-boot-epoch idempotency,
   auth/vault readiness gating (``pending_auth``), launch staggering, and
   detached CLI (``embody``) or strict ACP (``agent-bridge resume --strict``)
   dispatch. Worktrees marked ``manual`` or ``reopen-tab`` are never launched.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from agent_procutil import no_window_kwargs

from . import config as cfg
from . import native_source_context, peer_launch_adapter, reconcile, sessions, startup_policy, tracking
from ._peer_launch import ContextRefused
from .session_liveness import session_liveness
from .status_monitor_reap_stale import current_runtime_python

DEFAULT_STAGGER_SECONDS = 2.0
DEFAULT_LAUNCH_TIMEOUT_SECONDS = 150.0 if sys.platform == "win32" else 90.0
DEFAULT_EMBODY_WAIT_SESSION_SECONDS = 90.0 if sys.platform == "win32" else 30.0
DEFAULT_AUTH_CHECK_TIMEOUT_SECONDS = 5.0
_TERMINAL_STATUSES = frozenset({"complete", "completed", "finalized", "orphaned", "archived"})
_COPILOT_TOKEN_ENV_VARS = ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN")

LivenessProbe = Callable[[str], str]
MuxListProbe = Callable[[], set[str] | None]
AcpLiveProbe = Callable[[tracking.WorktreeRecord], bool | None]
AuthReadinessCheck = Callable[[], tuple[bool, str]]
LaunchCallback = Callable[[tracking.WorktreeRecord, str | None], tuple[bool, str]]
SleepCallback = Callable[[float], None]


@dataclass(frozen=True)
class CrashDetectionEntry:
    worktree_id: str
    action: Literal["flagged", "cleared", "skipped", "unknown"]
    reason: str
    head_session_id: str | None = None
    epoch: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "worktree_id": self.worktree_id,
            "action": self.action,
            "reason": self.reason,
        }
        if self.head_session_id:
            out["head_session_id"] = self.head_session_id
        if self.epoch:
            out["epoch"] = self.epoch
        return out


@dataclass(frozen=True)
class CrashDetectionReport:
    epoch: str
    dry_run: bool
    flagged: list[CrashDetectionEntry] = field(default_factory=list)
    cleared: list[CrashDetectionEntry] = field(default_factory=list)
    skipped: list[CrashDetectionEntry] = field(default_factory=list)
    unknown: list[CrashDetectionEntry] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "epoch": self.epoch,
            "dry_run": self.dry_run,
            "flagged": [item.to_dict() for item in self.flagged],
            "cleared": [item.to_dict() for item in self.cleared],
            "skipped": [item.to_dict() for item in self.skipped],
            "unknown": [item.to_dict() for item in self.unknown],
        }


@dataclass(frozen=True)
class ReconcileOutcome:
    worktree_id: str
    startup_policy: startup_policy.StartupPolicy
    interface: str
    action: Literal["launched", "would_launch", "pending_auth", "reopen_tab", "skipped", "failed"]
    reason: str
    head_session_id: str | None = None
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "worktree_id": self.worktree_id,
            "startup_policy": self.startup_policy,
            "interface": self.interface,
            "action": self.action,
            "reason": self.reason,
        }
        if self.head_session_id:
            out["head_session_id"] = self.head_session_id
        if self.detail:
            out["detail"] = self.detail
        return out


@dataclass(frozen=True)
class ReconcileReport:
    epoch: str
    dry_run: bool
    auth_ready: bool
    auth_reason: str = ""
    launched: list[ReconcileOutcome] = field(default_factory=list)
    pending_auth: list[ReconcileOutcome] = field(default_factory=list)
    reopen_tab_candidates: list[ReconcileOutcome] = field(default_factory=list)
    skipped: list[ReconcileOutcome] = field(default_factory=list)
    failed: list[ReconcileOutcome] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "epoch": self.epoch,
            "dry_run": self.dry_run,
            "auth_ready": self.auth_ready,
            "auth_reason": self.auth_reason,
            "launched": [item.to_dict() for item in self.launched],
            "pending_auth": [item.to_dict() for item in self.pending_auth],
            "reopen_tab_candidates": [item.to_dict() for item in self.reopen_tab_candidates],
            "skipped": [item.to_dict() for item in self.skipped],
            "failed": [item.to_dict() for item in self.failed],
        }


def is_local_record(
    record: tracking.WorktreeRecord,
    *,
    local_machine: str,
    local_platform: str,
) -> bool:
    """Return True only when *record* belongs to this exact local machine and platform."""
    rec_machine = (record.execution_machine or record.machine or "").strip()
    rec_platform = (record.platform or "").strip()
    if not rec_machine or not rec_platform:
        return False
    return (
        rec_machine.casefold() == local_machine.strip().casefold()
        and rec_platform.casefold() == local_platform.strip().casefold()
    )


def _has_ungracefully_ended_head(record: tracking.WorktreeRecord) -> tuple[bool, str | None, str]:
    """Inspect *record* for an active head session that never gracefully ended."""
    head_id = record.resolved_head_session
    if not head_id:
        return False, None, "no-resumable-head"
    entry = record.session_entry(head_id)
    if entry is None:
        return False, head_id, "missing-head-entry"
    if entry.state != "active":
        return False, head_id, f"head-state-{entry.state}"
    if entry.ended_at is not None:
        return False, head_id, "head-gracefully-ended"
    if entry.activations:
        latest = max(entry.activations, key=lambda item: item.ordinal)
        if latest.ended_at is not None and latest.end_source != "inferred:next-start":
            return False, head_id, "latest-activation-ended"
    return True, head_id, "active-head-unended"


def _default_mux_probe() -> set[str] | None:
    raw = sessions._list_mux_sessions()
    return set(raw) if raw is not None else None


def _default_acp_live_probe(record: tracking.WorktreeRecord) -> bool | None:
    """Check whether an ACP-backed worktree currently has a live session process."""
    head_id = record.resolved_head_session or sessions.resolve_resume_target(record)
    if not head_id:
        return False
    state = session_liveness(head_id)
    if state == "live":
        return True
    if state == "dead":
        return False
    return None


def resolve_local_boot_epoch() -> str:
    """Derive a stable local host boot-epoch identifier for per-boot idempotency.

    Returns an empty string when the host platform's boot epoch cannot be
    confirmed reliably (callers should fail closed on ``--apply`` unless
    ``--epoch`` or ``--force`` was explicitly provided).
    """
    if sys.platform.startswith("linux"):
        try:
            observed = native_source_context.epoch()
        except (OSError, ValueError):
            return ""
        return f"{observed['platform']}:{observed['environment_id']}:{observed['boot_id']}"
    if sys.platform == "win32":
        return _resolve_windows_boot_epoch()
    return ""


def _resolve_windows_boot_epoch() -> str:
    if sys.platform != "win32":
        return ""
    try:
        import winreg

        flags = winreg.KEY_READ | winreg.KEY_WOW64_64KEY
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Cryptography",
            0,
            flags,
        ) as key:
            raw_guid, _ = winreg.QueryValueEx(key, "MachineGuid")
        if not isinstance(raw_guid, str):
            return ""
        env_id = UUID(raw_guid.strip()).hex
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management\PrefetchParameters",
            0,
            flags,
        ) as key:
            raw_boot_id, _ = winreg.QueryValueEx(key, "BootId")
        if type(raw_boot_id) is not int or raw_boot_id <= 0:
            return ""
        return f"windows:{env_id}:bootid-{raw_boot_id}"
    except (OSError, ValueError, ImportError):
        return ""


def _resolve_legacy_peer_launcher(peer: str) -> list[str] | None:
    """Resolve an installed legacy/application peer binary without PATH lookup."""
    bin_name = f"{peer}.cmd" if os.name == "nt" else peer
    try:
        payload_root = reconcile.core_installed_payload_dir(peer)
        if payload_root is None:
            return None
        installation = reconcile.resolve_runtime_installation(peer, payload_root)
        if (
            installation.actual_mode not in {"legacy", "application"}
            or installation.desired_mode != installation.actual_mode
            or installation.status != "ready"
            or installation.context is not None
        ):
            return None
        launcher = (payload_root / "bin" / bin_name).resolve()
        if not launcher.is_file():
            return None
        return [str(launcher)]
    except (OSError, ValueError, RuntimeError, ImportError):
        return None


def _has_copilot_auth_evidence(copilot_home: Path) -> bool:
    """Check non-interactive Copilot CLI credential evidence without reading secrets."""
    if any(os.environ.get(var, "").strip() for var in _COPILOT_TOKEN_ENV_VARS):
        return True
    if not copilot_home.is_dir():
        return False
    config_file = copilot_home / "config.json"
    if config_file.is_file():
        try:
            loaded = json.loads(config_file.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            loaded = None
        if isinstance(loaded, dict):
            users = loaded.get("logged_in_users")
            if isinstance(users, list) and len(users) > 0:
                return True
            last_user = loaded.get("last_logged_in_user")
            if isinstance(last_user, dict) and bool(last_user):
                return True
    for name in ("hosts.json", "apps.json"):
        auth_file = copilot_home / name
        if auth_file.is_file():
            try:
                loaded = json.loads(auth_file.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                loaded = None
            if isinstance(loaded, dict) and len(loaded) > 0:
                return True
    return False


def _resolve_local_identity(
    local_machine: str | None = None,
    local_platform: str | None = None,
) -> tuple[str, str]:
    """Resolve local machine/platform using project/registry config before falling back to hostname."""
    if local_machine is not None and local_platform is not None:
        return local_machine, local_platform
    resolved_machine = local_machine
    resolved_platform = local_platform
    try:
        config = cfg.load_config()
        if resolved_machine is None:
            resolved_machine = (config.machine or "").strip() or cfg.detect_machine(
                config.default_repo.anchor, config=config
            )
        if resolved_platform is None:
            resolved_platform = (config.platform or "").strip() or cfg.detect_platform()
    except Exception:
        pass
    if not resolved_machine:
        resolved_machine = cfg.detect_machine()
    if not resolved_platform:
        resolved_platform = cfg.detect_platform()
    return resolved_machine, resolved_platform


def _interpret_vault_readiness(returncode: int, stdout: str) -> tuple[bool, str]:
    """Parse ``agent-vault installer-readiness`` JSON contract without unlocking."""
    try:
        data = json.loads(stdout)
    except ValueError:
        return False, f"vault-readiness-exit-{returncode}" if returncode != 0 else "vault-readiness-invalid-json"
    if (
        not isinstance(data, dict)
        or data.get("schema") != "copilot-extensions.module-readiness"
        or data.get("version") != 1
    ):
        return False, "vault-readiness-invalid-payload"
    state = str(data.get("state", "") or "").strip().lower()
    detail = str(data.get("detail", "") or "").strip().lower()
    if state == "configuration-empty":
        return True, ""
    if state == "failed" or returncode != 0:
        return False, "vault-unavailable"
    if state == "ready":
        if "currently locked" in detail:
            return False, "vault-locked"
        if "currently unlocked" in detail:
            return True, ""
        return False, "vault-readiness-ambiguous"
    return False, f"vault-readiness-{state or 'unknown'}"


def _check_vault_readiness(*, timeout_seconds: float = DEFAULT_AUTH_CHECK_TIMEOUT_SECONDS) -> tuple[bool, str]:
    """Check installed ``agent-vault`` readiness non-interactively via ``installer-readiness``."""
    if peer_launch_adapter.explicit_context():
        try:
            proc = peer_launch_adapter.run("agent-vault", "installer-readiness", timeout=timeout_seconds)
        except ContextRefused:
            return False, "vault-peer-context-refused"
        if proc is None:
            return True, ""
        return _interpret_vault_readiness(int(proc.returncode), proc.stdout or "")

    argv = _resolve_legacy_peer_launcher("agent-vault")
    if argv is None:
        return True, ""
    try:
        proc = subprocess.run(
            [*argv, "installer-readiness"],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
            **no_window_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return False, "vault-readiness-timeout"
    except OSError:
        return False, "vault-readiness-os-error"
    return _interpret_vault_readiness(int(proc.returncode), proc.stdout or "")


def _default_auth_readiness_check() -> tuple[bool, str]:
    """Non-interactive credential readiness check covering Copilot auth and installed vault."""
    if not _has_copilot_auth_evidence(cfg.copilot_home()):
        return False, "copilot-auth-unavailable"
    return _check_vault_readiness()


def _parse_embody_receipt(stdout: str) -> dict[str, Any] | None:
    stripped = stdout.strip()
    if not stripped:
        return None
    for candidate in (stripped, *[line.strip() for line in reversed(stripped.splitlines()) if line.strip()]):
        if not candidate.startswith("{"):
            continue
        try:
            parsed = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _default_cli_launcher(
    record: tracking.WorktreeRecord,
    head_session_id: str | None,
    *,
    timeout_seconds: float = DEFAULT_LAUNCH_TIMEOUT_SECONDS,
    wait_session_seconds: float = DEFAULT_EMBODY_WAIT_SESSION_SECONDS,
) -> tuple[bool, str]:
    """Launch a detached CLI mux session and verify positive native session startup."""
    del head_session_id  # embody resolves and validates the authoritative head under lock
    argv = [
        current_runtime_python(),
        "-m",
        "agent_worktrees",
        "--project",
        record.repo,
        "embody",
        "--worktree-id",
        record.worktree_id,
        "--wait-session-timeout",
        str(wait_session_seconds),
        "--json",
    ]
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
            **no_window_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return False, f"cli-embody-timeout ({timeout_seconds:.0f}s)"
    except OSError as exc:
        return False, f"cli-embody-os-error: {exc}"
    receipt = _parse_embody_receipt(proc.stdout or "")
    if proc.returncode != 0:
        state = str(receipt.get("state") or "unknown") if receipt else "unknown"
        reason = str(receipt.get("session_reason") or "") if receipt else ""
        detail = (
            f"state={state}" + (f", reason={reason}" if reason else "")
            if receipt
            else (proc.stderr or proc.stdout or "").strip()[:240]
        )
        return False, f"cli-embody-exit-{proc.returncode}: {detail}"
    if receipt is None:
        return False, "cli-embody-missing-receipt"
    if receipt.get("state") != "live" or receipt.get("session_verified") is not True:
        state = str(receipt.get("state") or "unknown")
        verified = receipt.get("session_verified")
        reason = str(receipt.get("session_reason") or "")
        return (
            False,
            f"cli-embody-unconfirmed: state={state}, session_verified={verified}"
            + (f", reason={reason}" if reason else ""),
        )
    return True, "embody-live-verified"


def _default_acp_launcher(
    record: tracking.WorktreeRecord,
    head_session_id: str | None,
    *,
    timeout_seconds: float = DEFAULT_LAUNCH_TIMEOUT_SECONDS,
) -> tuple[bool, str]:
    """Resume an ACP worktree strictly via the selected cell/installed ``agent-bridge``.

    Uses exact-worktree strict resume without ``--project`` (which legacy strict
    Bridge resume rejects) and never resolves ``agent-bridge`` through ``PATH``.
    """
    del head_session_id  # bridge resolves and enforces exact head identity under --strict
    bridge_args = ("--json", "resume", "--worktree-id", record.worktree_id, "--strict")
    if peer_launch_adapter.explicit_context():
        try:
            proc = peer_launch_adapter.run("agent-bridge", *bridge_args, timeout=timeout_seconds)
        except ContextRefused as exc:
            return False, f"acp-peer-context-refused: {exc}"
        if proc is None:
            return False, "agent-bridge-absent-from-cell"
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[:240]
            return False, f"acp-resume-exit-{proc.returncode}: {detail}"
        return True, "acp-resumed-strict"

    launcher = _resolve_legacy_peer_launcher("agent-bridge")
    if launcher is None:
        return False, "agent-bridge-not-installed"
    try:
        proc = subprocess.run(
            [*launcher, *bridge_args],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
            **no_window_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return False, f"acp-resume-timeout ({timeout_seconds:.0f}s)"
    except OSError as exc:
        return False, f"acp-resume-os-error: {exc}"
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:240]
        return False, f"acp-resume-exit-{proc.returncode}: {detail}"
    return True, "acp-resumed-strict"


def detect_recovery_candidates(
    tracking_dir: Path,
    *,
    current_epoch: str = "",
    local_machine: str | None = None,
    local_platform: str | None = None,
    dry_run: bool = False,
    liveness_probe: LivenessProbe | None = None,
    mux_probe: MuxListProbe | None = None,
) -> CrashDetectionReport:
    """Scan local worktrees and flag ungracefully terminated active sessions.

    Evidence-only: sets ``recovery_candidate = True`` without modifying
    ``startup_policy`` or launching any processes. Clears stale flags when a
    worktree becomes terminal or live again.
    """
    resolve_liveness = liveness_probe if liveness_probe is not None else session_liveness
    resolve_mux = mux_probe if mux_probe is not None else _default_mux_probe
    machine, platform_name = _resolve_local_identity(local_machine, local_platform)
    report = CrashDetectionReport(epoch=current_epoch, dry_run=dry_run)
    records = tracking.list_records(tracking_dir)
    if not records:
        return report

    mux_sessions = resolve_mux()
    with startup_policy.startup_batch_scope():
        for rec in records:
            wid = rec.worktree_id
            state = startup_policy.load_startup_state(tracking_dir, wid)
            if not is_local_record(rec, local_machine=machine, local_platform=platform_name):
                report.skipped.append(CrashDetectionEntry(wid, "skipped", "foreign-environment", epoch=current_epoch))
                continue

            if rec.status != "active" or rec.completed_at is not None or rec.status in _TERMINAL_STATUSES:
                if state.recovery_candidate:
                    if not dry_run:
                        startup_policy.clear_recovery_candidate(tracking_dir, wid)
                    report.cleared.append(CrashDetectionEntry(wid, "cleared", "non-active-status", epoch=current_epoch))
                else:
                    report.skipped.append(CrashDetectionEntry(wid, "skipped", "non-active-status", epoch=current_epoch))
                continue

            if rec.paused:
                report.skipped.append(CrashDetectionEntry(wid, "skipped", "paused", epoch=current_epoch))
                continue

            if not Path(rec.worktree_path).is_dir():
                report.skipped.append(CrashDetectionEntry(wid, "skipped", "missing-checkout", epoch=current_epoch))
                continue

            unended, head_id, head_reason = _has_ungracefully_ended_head(rec)
            if not unended or not head_id:
                report.skipped.append(
                    CrashDetectionEntry(wid, "skipped", head_reason, head_session_id=head_id, epoch=current_epoch)
                )
                continue

            live_state = resolve_liveness(head_id)
            if live_state == "live":
                if state.recovery_candidate:
                    if not dry_run:
                        startup_policy.clear_recovery_candidate(tracking_dir, wid)
                    report.cleared.append(
                        CrashDetectionEntry(wid, "cleared", "session-live", head_session_id=head_id, epoch=current_epoch)
                    )
                else:
                    report.skipped.append(
                        CrashDetectionEntry(wid, "skipped", "session-live", head_session_id=head_id, epoch=current_epoch)
                    )
                continue
            if live_state != "dead":
                report.unknown.append(
                    CrashDetectionEntry(
                        wid, "unknown", f"liveness-{live_state}", head_session_id=head_id, epoch=current_epoch
                    )
                )
                continue

            if rec.resolved_interface == "cli":
                if mux_sessions is None:
                    report.unknown.append(
                        CrashDetectionEntry(
                            wid, "unknown", "mux-state-unknown", head_session_id=head_id, epoch=current_epoch
                        )
                    )
                    continue
                if sessions.mux_session_name(wid) in mux_sessions:
                    if state.recovery_candidate:
                        if not dry_run:
                            startup_policy.clear_recovery_candidate(tracking_dir, wid)
                        report.cleared.append(
                            CrashDetectionEntry(wid, "cleared", "mux-live", head_session_id=head_id, epoch=current_epoch)
                        )
                    else:
                        report.skipped.append(
                            CrashDetectionEntry(wid, "skipped", "mux-live", head_session_id=head_id, epoch=current_epoch)
                        )
                    continue

            reason = "host-epoch-changed" if current_epoch else "ungraceful-session-exit"
            if state.recovery_candidate and (not current_epoch or state.recovery_epoch == current_epoch):
                report.skipped.append(
                    CrashDetectionEntry(
                        wid, "skipped", "already-flagged", head_session_id=head_id, epoch=current_epoch
                    )
                )
                continue

            if not dry_run:
                startup_policy.flag_recovery_candidate(
                    tracking_dir, wid, reason=reason, epoch=current_epoch
                )
            report.flagged.append(
                CrashDetectionEntry(wid, "flagged", reason, head_session_id=head_id, epoch=current_epoch)
            )
    return report


def _revalidate_launch_admission(
    tracking_dir: Path,
    worktree_id: str,
    *,
    current_epoch: str,
    local_machine: str,
    local_platform: str,
    force: bool,
    resolve_liveness: LivenessProbe,
    resolve_mux: MuxListProbe,
    resolve_acp_live: AcpLiveProbe,
) -> tuple[tracking.WorktreeRecord | None, startup_policy.WorktreeStartupState, str | None, ReconcileOutcome | None]:
    """Re-read tracking YAML and sidecar right before launching to avoid stale-snapshot launches."""
    yaml_path = tracking_dir / f"{worktree_id}.yaml"
    state = startup_policy.load_startup_state(tracking_dir, worktree_id, use_batch_cache=False)
    try:
        rec = tracking.load_record(yaml_path)
    except (FileNotFoundError, OSError, ValueError):
        return (
            None,
            state,
            None,
            ReconcileOutcome(worktree_id, state.startup_policy, "cli", "skipped", "record-disappeared", None),
        )
    iface = rec.resolved_interface
    head_id = rec.resolved_head_session or sessions.resolve_resume_target(rec)

    if not is_local_record(rec, local_machine=local_machine, local_platform=local_platform):
        return None, state, head_id, ReconcileOutcome(worktree_id, state.startup_policy, iface, "skipped", "foreign-environment", head_id)
    if rec.status != "active" or rec.completed_at is not None or rec.status in _TERMINAL_STATUSES:
        return None, state, head_id, ReconcileOutcome(worktree_id, state.startup_policy, iface, "skipped", "non-active-status", head_id)
    if rec.paused:
        return None, state, head_id, ReconcileOutcome(worktree_id, state.startup_policy, iface, "skipped", "paused", head_id)
    if not Path(rec.worktree_path).is_dir():
        return None, state, head_id, ReconcileOutcome(worktree_id, state.startup_policy, iface, "skipped", "missing-checkout", head_id)
    if state.startup_policy != "auto-embody":
        return None, state, head_id, ReconcileOutcome(
            worktree_id, state.startup_policy, iface, "skipped", f"policy-changed-{state.startup_policy}", head_id
        )
    if rec.pending_handoffs:
        return None, state, head_id, ReconcileOutcome(worktree_id, state.startup_policy, iface, "skipped", "pending-handoff", head_id)
    if not force and current_epoch and state.last_reconciled_epoch == current_epoch and not state.pending_auth:
        return None, state, head_id, ReconcileOutcome(
            worktree_id, state.startup_policy, iface, "skipped", "already-reconciled-this-epoch", head_id
        )
    if head_id:
        live_state = resolve_liveness(head_id)
        if live_state == "live":
            return None, state, head_id, ReconcileOutcome(worktree_id, state.startup_policy, iface, "skipped", "already-live", head_id)
        if live_state != "dead":
            return None, state, head_id, ReconcileOutcome(
                worktree_id, state.startup_policy, iface, "skipped", "liveness-unknown", head_id,
                detail=f"session_liveness={live_state}",
            )
    if iface == "cli":
        fresh_mux = resolve_mux()
        if fresh_mux is None:
            return None, state, head_id, ReconcileOutcome(worktree_id, state.startup_policy, iface, "skipped", "mux-state-unknown", head_id)
        if sessions.mux_session_name(worktree_id) in fresh_mux:
            return None, state, head_id, ReconcileOutcome(worktree_id, state.startup_policy, iface, "skipped", "mux-already-live", head_id)
    else:
        acp_live = resolve_acp_live(rec)
        if acp_live is True:
            return None, state, head_id, ReconcileOutcome(worktree_id, state.startup_policy, iface, "skipped", "acp-already-live", head_id)
        if acp_live is None:
            return None, state, head_id, ReconcileOutcome(worktree_id, state.startup_policy, iface, "skipped", "acp-liveness-unknown", head_id)
    return rec, state, head_id, None


def reconcile_startup_policies(
    tracking_dir: Path,
    *,
    current_epoch: str = "",
    local_machine: str | None = None,
    local_platform: str | None = None,
    dry_run: bool = False,
    force: bool = False,
    stagger_seconds: float = DEFAULT_STAGGER_SECONDS,
    max_launches: int | None = None,
    liveness_probe: LivenessProbe | None = None,
    mux_probe: MuxListProbe | None = None,
    acp_live_probe: AcpLiveProbe | None = None,
    auth_readiness_check: AuthReadinessCheck | None = None,
    cli_launcher: LaunchCallback | None = None,
    acp_launcher: LaunchCallback | None = None,
    sleep_fn: SleepCallback | None = None,
) -> ReconcileReport:
    """Reconcile opt-in ``auto-embody`` worktrees locally on login/startup.

    Never auto-launches ``manual`` or ``reopen-tab`` worktrees. Surfaces
    ``reopen-tab`` and ``recovery_candidate`` worktrees in
    ``reopen_tab_candidates`` so terminal frontends can restore parked tabs.
    """
    if stagger_seconds < 0:
        raise ValueError("stagger_seconds must be non-negative")
    if max_launches is not None and max_launches < 0:
        raise ValueError("max_launches must be non-negative")

    resolve_liveness = liveness_probe if liveness_probe is not None else session_liveness
    resolve_mux = mux_probe if mux_probe is not None else _default_mux_probe
    resolve_acp_live = acp_live_probe if acp_live_probe is not None else _default_acp_live_probe
    resolve_auth = auth_readiness_check if auth_readiness_check is not None else _default_auth_readiness_check
    resolve_cli_launcher = cli_launcher if cli_launcher is not None else _default_cli_launcher
    resolve_acp_launcher = acp_launcher if acp_launcher is not None else _default_acp_launcher
    resolve_sleep = sleep_fn if sleep_fn is not None else time.sleep

    machine, platform_name = _resolve_local_identity(local_machine, local_platform)

    records = tracking.list_records(tracking_dir)
    if not records:
        return ReconcileReport(epoch=current_epoch, dry_run=dry_run, auth_ready=True)

    mux_sessions = resolve_mux()
    eligible_auto: list[tuple[tracking.WorktreeRecord, startup_policy.WorktreeStartupState, str | None]] = []
    reopen_tabs: list[ReconcileOutcome] = []
    skipped: list[ReconcileOutcome] = []

    with startup_policy.startup_batch_scope():
        for rec in records:
            wid = rec.worktree_id
            state = startup_policy.load_startup_state(tracking_dir, wid)
            iface = rec.resolved_interface
            head_id = rec.resolved_head_session or sessions.resolve_resume_target(rec)

            if not is_local_record(rec, local_machine=machine, local_platform=platform_name):
                skipped.append(
                    ReconcileOutcome(wid, state.startup_policy, iface, "skipped", "foreign-environment", head_id)
                )
                continue

            if rec.status != "active" or rec.completed_at is not None or rec.status in _TERMINAL_STATUSES:
                skipped.append(
                    ReconcileOutcome(wid, state.startup_policy, iface, "skipped", "non-active-status", head_id)
                )
                continue

            if rec.paused:
                skipped.append(
                    ReconcileOutcome(wid, state.startup_policy, iface, "skipped", "paused", head_id)
                )
                continue

            if not Path(rec.worktree_path).is_dir():
                skipped.append(
                    ReconcileOutcome(wid, state.startup_policy, iface, "skipped", "missing-checkout", head_id)
                )
                continue

            if state.startup_policy != "auto-embody":
                if state.startup_policy == "reopen-tab" or state.recovery_candidate:
                    reason = (
                        "policy-reopen-tab"
                        if state.startup_policy == "reopen-tab"
                        else "recovery-candidate"
                    )
                    reopen_tabs.append(
                        ReconcileOutcome(wid, state.startup_policy, iface, "reopen_tab", reason, head_id)
                    )
                else:
                    skipped.append(
                        ReconcileOutcome(wid, state.startup_policy, iface, "skipped", "policy-manual", head_id)
                    )
                continue

            if rec.pending_handoffs:
                skipped.append(
                    ReconcileOutcome(wid, state.startup_policy, iface, "skipped", "pending-handoff", head_id)
                )
                continue

            if (
                not force
                and current_epoch
                and state.last_reconciled_epoch == current_epoch
                and not state.pending_auth
            ):
                skipped.append(
                    ReconcileOutcome(
                        wid, state.startup_policy, iface, "skipped", "already-reconciled-this-epoch", head_id
                    )
                )
                continue

            if head_id:
                live_state = resolve_liveness(head_id)
                if live_state == "live":
                    skipped.append(
                        ReconcileOutcome(wid, state.startup_policy, iface, "skipped", "already-live", head_id)
                    )
                    continue
                if live_state != "dead":
                    skipped.append(
                        ReconcileOutcome(
                            wid,
                            state.startup_policy,
                            iface,
                            "skipped",
                            "liveness-unknown",
                            head_id,
                            detail=f"session_liveness={live_state}",
                        )
                    )
                    continue

            if iface == "cli":
                if mux_sessions is None:
                    skipped.append(
                        ReconcileOutcome(wid, state.startup_policy, iface, "skipped", "mux-state-unknown", head_id)
                    )
                    continue
                if sessions.mux_session_name(wid) in mux_sessions:
                    skipped.append(
                        ReconcileOutcome(wid, state.startup_policy, iface, "skipped", "mux-already-live", head_id)
                    )
                    continue
            else:
                acp_live = resolve_acp_live(rec)
                if acp_live is True:
                    skipped.append(
                        ReconcileOutcome(wid, state.startup_policy, iface, "skipped", "acp-already-live", head_id)
                    )
                    continue
                if acp_live is None:
                    skipped.append(
                        ReconcileOutcome(wid, state.startup_policy, iface, "skipped", "acp-liveness-unknown", head_id)
                    )
                    continue

            eligible_auto.append((rec, state, head_id))

    if not eligible_auto:
        return ReconcileReport(
            epoch=current_epoch,
            dry_run=dry_run,
            auth_ready=True,
            reopen_tab_candidates=reopen_tabs,
            skipped=skipped,
        )

    auth_ready, auth_reason = resolve_auth()
    if not auth_ready:
        pending_outcomes: list[ReconcileOutcome] = []
        reason_detail = auth_reason or "auth-not-ready"
        for rec, state, head_id in eligible_auto:
            if not dry_run:
                startup_policy.record_reconcile_outcome(
                    tracking_dir,
                    rec.worktree_id,
                    epoch=current_epoch,
                    pending_auth=True,
                    pending_auth_reason=reason_detail,
                )
            pending_outcomes.append(
                ReconcileOutcome(
                    rec.worktree_id,
                    state.startup_policy,
                    rec.resolved_interface,
                    "pending_auth",
                    "auth-unavailable",
                    head_id,
                    detail=reason_detail,
                )
            )
        return ReconcileReport(
            epoch=current_epoch,
            dry_run=dry_run,
            auth_ready=False,
            auth_reason=reason_detail,
            pending_auth=pending_outcomes,
            reopen_tab_candidates=reopen_tabs,
            skipped=skipped,
        )

    launched: list[ReconcileOutcome] = []
    failed: list[ReconcileOutcome] = []
    launch_index = 0
    for rec, state, head_id in eligible_auto:
        iface = rec.resolved_interface
        if max_launches is not None and launch_index >= max_launches:
            skipped.append(
                ReconcileOutcome(rec.worktree_id, state.startup_policy, iface, "skipped", "max-launches-reached", head_id)
            )
            continue

        if dry_run:
            launched.append(
                ReconcileOutcome(
                    rec.worktree_id,
                    state.startup_policy,
                    iface,
                    "would_launch",
                    "eligible-auto-embody",
                    head_id,
                )
            )
            launch_index += 1
            continue

        if launch_index > 0 and stagger_seconds > 0:
            resolve_sleep(stagger_seconds)

        fresh_rec, fresh_state, fresh_head_id, skip_outcome = _revalidate_launch_admission(
            tracking_dir,
            rec.worktree_id,
            current_epoch=current_epoch,
            local_machine=machine,
            local_platform=platform_name,
            force=force,
            resolve_liveness=resolve_liveness,
            resolve_mux=resolve_mux,
            resolve_acp_live=resolve_acp_live,
        )
        if skip_outcome is not None or fresh_rec is None:
            if skip_outcome is not None:
                skipped.append(skip_outcome)
            continue

        fresh_iface = fresh_rec.resolved_interface
        launcher = resolve_cli_launcher if fresh_iface == "cli" else resolve_acp_launcher
        ok, detail = launcher(fresh_rec, fresh_head_id)
        launch_index += 1
        if ok:
            startup_policy.record_reconcile_outcome(
                tracking_dir,
                fresh_rec.worktree_id,
                epoch=current_epoch,
                pending_auth=False,
                clear_recovery=True,
            )
            launched.append(
                ReconcileOutcome(
                    fresh_rec.worktree_id,
                    fresh_state.startup_policy,
                    fresh_iface,
                    "launched",
                    "auto-embodied",
                    fresh_head_id,
                    detail=detail,
                )
            )
        else:
            failed.append(
                ReconcileOutcome(
                    fresh_rec.worktree_id,
                    fresh_state.startup_policy,
                    fresh_iface,
                    "failed",
                    "launch-failed",
                    fresh_head_id,
                    detail=detail,
                )
            )

    return ReconcileReport(
        epoch=current_epoch,
        dry_run=dry_run,
        auth_ready=True,
        launched=launched,
        reopen_tab_candidates=reopen_tabs,
        skipped=skipped,
        failed=failed,
    )
