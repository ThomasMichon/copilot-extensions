"""Deterministic rootless systemd timer renderer for ``fleet-manager komodo-reconcile``."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .planning import PlanError, identifier, integer

_SYSTEMD_INTERVAL_RE = re.compile(r"^[1-9][0-9]{0,5}(?:s|m|h|d)\Z")
_SECRET_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,62}\Z")
_REL_SERVICE_REF_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+\Z")
_DEPLOYMENT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_TAG_PREFIX_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")

DEFAULT_RELEASES_URL = (
    "https://api.github.com/repos/ThomasMichon/copilot-extensions/releases?per_page=20"
)
DEFAULT_KOMODO_URL = "http://127.0.0.1:9120"
DEFAULT_ADMIN_USERNAME_SECRET = "fleet-komodo-admin-username"
DEFAULT_ADMIN_PASSWORD_SECRET = "fleet-komodo-admin-password"
DEFAULT_SERVICE_MAP: tuple[tuple[str, str], ...] = (
    ("services/dispatch", "fleet-dispatch"),
    ("services/chat", "fleet-chat"),
    ("services/index", "fleet-index"),
    ("services/pr", "fleet-pull-requests"),
)


def _systemd_escape_arg(token: str) -> str:
    escaped = (
        token.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("%", "%%")
        .replace("$", "$$")
    )
    return f'"{escaped}"'


def _validate_systemd_interval(value: str, label: str) -> str:
    if not isinstance(value, str) or not _SYSTEMD_INTERVAL_RE.fullmatch(value):
        raise PlanError(f"{label} must be a bounded systemd interval (e.g. '2m', '5m', '15s')")
    return value


def _validate_abs_posix(value: str, label: str) -> str:
    if (
        not isinstance(value, str)
        or not value.startswith("/")
        or len(value) > 512
        or any(ch in value for ch in "\r\n\0")
        or any(part in ("..",) for part in value.split("/"))
    ):
        raise PlanError(f"{label} must be a clean absolute POSIX path")
    return value


@dataclass(frozen=True)
class ReconcileTimerSpec:
    """Declarative specification for rootless systemd user reconciliation timer units."""

    fleet_manager_bin: str
    pubkeys_path: str
    state_path: str
    history_path: str
    komodo_url: str = DEFAULT_KOMODO_URL
    releases_url: str = DEFAULT_RELEASES_URL
    tag_prefix: str = "suite-oci-"
    on_boot_sec: str = "2m"
    on_unit_active_sec: str = "5m"
    randomized_delay_sec: str = "15s"
    admin_username_secret: str = DEFAULT_ADMIN_USERNAME_SECRET
    admin_password_secret: str = DEFAULT_ADMIN_PASSWORD_SECRET
    service_map: tuple[tuple[str, str], ...] = DEFAULT_SERVICE_MAP
    unit_name: str = "fleet-reconcile"


def render_reconcile_timer_units(spec: ReconcileTimerSpec) -> dict[str, str]:
    """Deterministically render ``<unit>.service`` and ``<unit>.timer`` systemd user units."""
    from .komodo_live_reconcile import _validate_https_url, _validate_komodo_url

    identifier(spec.unit_name, "reconcile timer unit_name")
    fm_bin = _validate_abs_posix(spec.fleet_manager_bin, "fleet_manager_bin")
    pubkeys = _validate_abs_posix(spec.pubkeys_path, "pubkeys_path")
    state = _validate_abs_posix(spec.state_path, "state_path")
    history = _validate_abs_posix(spec.history_path, "history_path")
    komodo_url = _validate_komodo_url(spec.komodo_url)
    releases_url = _validate_https_url(spec.releases_url, "releases_url")
    if not _TAG_PREFIX_RE.fullmatch(spec.tag_prefix):
        raise PlanError("tag_prefix must be a bounded identifier prefix")
    on_boot = _validate_systemd_interval(spec.on_boot_sec, "on_boot_sec")
    on_active = _validate_systemd_interval(spec.on_unit_active_sec, "on_unit_active_sec")
    rand_delay = _validate_systemd_interval(spec.randomized_delay_sec, "randomized_delay_sec")
    for secret_label, secret_name in (
        ("admin_username_secret", spec.admin_username_secret),
        ("admin_password_secret", spec.admin_password_secret),
    ):
        if not _SECRET_NAME_RE.fullmatch(secret_name):
            raise PlanError(f"{secret_label} must be a bounded Podman secret name")

    exec_parts = [
        fm_bin,
        "komodo-reconcile",
        "--pubkeys",
        pubkeys,
        "--state-file",
        state,
        "--history-file",
        history,
        "--komodo-url",
        komodo_url,
        "--releases-url",
        releases_url,
        "--tag-prefix",
        spec.tag_prefix,
        "--admin-username-secret",
        spec.admin_username_secret,
        "--admin-password-secret",
        spec.admin_password_secret,
    ]
    for svc_ref, dep_name in spec.service_map:
        if not _REL_SERVICE_REF_RE.fullmatch(svc_ref) or not _DEPLOYMENT_NAME_RE.fullmatch(dep_name):
            raise PlanError("invalid service_map entry in ReconcileTimerSpec")
        exec_parts.extend(["--service-map", f"{svc_ref}={dep_name}"])

    service_unit = "\n".join(
        [
            "# Managed by fleet-manager render-reconcile-timer; do not edit by hand.",
            "[Unit]",
            "Description=Fail-closed signed OCI suite release reconciler for Komodo Core",
            "After=network-online.target komodo-core.service",
            "Wants=komodo-core.service",
            "",
            "[Service]",
            "Type=oneshot",
            "ExecStart=" + " ".join(_systemd_escape_arg(part) for part in exec_parts),
            "",
        ]
    )
    timer_unit = "\n".join(
        [
            "# Managed by fleet-manager render-reconcile-timer; do not edit by hand.",
            "[Unit]",
            f"Description=Bounded {on_active} Komodo fleet reconciliation timer",
            "",
            "[Timer]",
            f"OnBootSec={on_boot}",
            f"OnUnitActiveSec={on_active}",
            f"RandomizedDelaySec={rand_delay}",
            "Persistent=true",
            "",
            "[Install]",
            "WantedBy=timers.target",
            "",
        ]
    )
    return {
        f"{spec.unit_name}.service": service_unit,
        f"{spec.unit_name}.timer": timer_unit,
    }


def write_reconcile_timer_units(
    spec: ReconcileTimerSpec,
    output_dir: Path,
) -> dict[str, Any]:
    """Render and atomically write reconcile systemd user units into ``output_dir``."""
    units = render_reconcile_timer_units(spec)
    output_dir.mkdir(parents=True, exist_ok=True)
    written: dict[str, str] = {}
    for filename, content in sorted(units.items()):
        target = output_dir / filename
        tmp = target.with_name(f".{filename}.{os.getpid()}.tmp")
        try:
            tmp.write_text(content, encoding="utf-8")
            os.replace(tmp, target)
        except OSError:
            tmp.unlink(missing_ok=True)
            raise PlanError(f"failed to write systemd unit {filename}") from None
        written[filename] = str(target)
    integer(len(written), "written unit count", minimum=2, maximum=2)
    return {
        "schema": "fleet-manager.reconcile-timer-units",
        "version": 1,
        "unit_name": spec.unit_name,
        "output_dir": str(output_dir),
        "units": written,
    }
