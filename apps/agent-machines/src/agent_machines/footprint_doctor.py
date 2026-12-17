"""Report-first footprint and harness-repository config-evolution doctor."""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

Authority = Literal["safe-auto", "pr-codemod", "operator-ceremony"]
Plane = Literal["local-footprint", "repo-config"]
Severity = Literal["error", "warning", "info"]

_LEGACY_PATH_RE = re.compile(
    r"(?:~|\$HOME|%USERPROFILE%)[/\\]\.(?:agent-vault|agent-worktrees|agent-mcp)(?:[/\\]|[\"'\s]|$)"
)
_LEGACY_ENV_ROOT_VARS = ("AGENT_VAULT_HOME", "AGENT_WORKTREES_HOME", "AGENT_MCP_HOME")


@dataclass(frozen=True)
class FootprintFinding:
    """One structured finding emitted by the footprint/config-evolution doctor."""

    rule_id: str
    plane: Plane
    severity: Severity
    authority: Authority
    target: str
    summary: str
    remediation: str
    evidence: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class FootprintReport:
    """Aggregated report across local-machine footprint and registered harness repos."""

    footprint_mode: str
    suite_root: str
    findings: tuple[FootprintFinding, ...]

    @property
    def ok(self) -> bool:
        return not any(item.severity == "error" for item in self.findings)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "agent-machines.footprint-doctor",
            "version": 1,
            "ok": self.ok,
            "footprint_mode": self.footprint_mode,
            "suite_root": self.suite_root,
            "finding_count": len(self.findings),
            "findings": [item.to_dict() for item in self.findings],
        }


def _read_footprint_mode(suite_root: Path) -> str:
    marker = suite_root / "install-footprint"
    try:
        raw = marker.read_text(encoding="utf-8").strip().lower()
    except OSError:
        return "legacy"
    return raw if raw in {"new", "legacy"} else f"invalid:{raw}"


def _extract_repo_names(repos_yaml: Path) -> set[str]:
    if not repos_yaml.is_file():
        return set()
    names: set[str] = set()
    in_repos = False
    try:
        for line in repos_yaml.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = line.rstrip()
            if not stripped or stripped.lstrip().startswith("#"):
                continue
            indent = len(stripped) - len(stripped.lstrip(" "))
            token = stripped.strip()
            if indent == 0:
                in_repos = token == "repos:"
                continue
            if in_repos and indent == 2 and ":" in token:
                key = token.split(":", 1)[0].strip().strip("'\"")
                if key:
                    names.add(key)
    except OSError:
        return set()
    return names


def _check_env_pins(
    findings: list[FootprintFinding],
    *,
    env: Mapping[str, str],
    footprint_mode: str,
    home: Path,
) -> None:
    bind_port = env.get("AGENT_VAULT_BIND_PORT")
    if bind_port is not None and bind_port != "0":
        findings.append(
            FootprintFinding(
                rule_id="FP-ENV-001",
                plane="local-footprint",
                severity="error",
                authority="operator-ceremony",
                target="AGENT_VAULT_BIND_PORT",
                summary=f"Retired or invalid AGENT_VAULT_BIND_PORT={bind_port!r} blocks dynamic loopback vault startup.",
                remediation="Remove AGENT_VAULT_BIND_PORT (or set it to exact '0') from persistent user/shell environment.",
                evidence={"var": "AGENT_VAULT_BIND_PORT", "value": bind_port},
            )
        )
    if footprint_mode == "new":
        for var in _LEGACY_ENV_ROOT_VARS:
            raw = env.get(var, "").strip()
            if not raw:
                continue
            legacy_name = "." + var.removesuffix("_HOME").lower().replace("_", "-")
            legacy_dir = os.path.normcase(str((home / legacy_name).resolve()))
            if os.path.normcase(str(Path(raw).expanduser().resolve())) == legacy_dir:
                findings.append(
                    FootprintFinding(
                        rule_id="FP-ENV-001",
                        plane="local-footprint",
                        severity="warning",
                        authority="operator-ceremony",
                        target=var,
                        summary=f"Inherited {var} pins retired legacy root while install-footprint is 'new'.",
                        remediation=f"Unset {var} so the active application footprint is selected automatically.",
                        evidence={"var": var, "value": raw, "footprint_mode": footprint_mode},
                    )
                )


def _check_split_registry(
    findings: list[FootprintFinding],
    *,
    home: Path,
    suite_root: Path,
    footprint_mode: str,
) -> None:
    suite_repos = suite_root / "registry" / "repos.yaml"
    legacy_repos = home / ".agent-worktrees" / "repos.yaml"
    if footprint_mode == "new" and not suite_repos.is_file() and legacy_repos.is_file():
        findings.append(
            FootprintFinding(
                rule_id="FP-REG-001",
                plane="local-footprint",
                severity="error",
                authority="safe-auto",
                target=str(suite_repos),
                summary="Active footprint registry is missing while legacy ~/.agent-worktrees/repos.yaml exists.",
                remediation="Migrate or copy repos.yaml into the active suite registry directory.",
                evidence={"suite_registry": str(suite_repos), "legacy_registry": str(legacy_repos)},
            )
        )
        return
    if suite_repos.is_file() and legacy_repos.is_file():
        suite_names = _extract_repo_names(suite_repos)
        legacy_names = _extract_repo_names(legacy_repos)
        missing_in_suite = sorted(legacy_names - suite_names)
        if missing_in_suite:
            findings.append(
                FootprintFinding(
                    rule_id="FP-REG-001",
                    plane="local-footprint",
                    severity="warning",
                    authority="safe-auto",
                    target=str(suite_repos),
                    summary="Split repository registries: legacy repos.yaml lists repositories absent from suite registry.",
                    remediation="Reconcile missing repositories into the active suite registry and retire the legacy copy.",
                    evidence={"missing_in_suite": missing_in_suite},
                )
            )


def _check_protected_cache(
    findings: list[FootprintFinding],
    *,
    home: Path,
    suite_root: Path,
    footprint_mode: str,
) -> None:
    if footprint_mode != "new":
        return
    new_cache = suite_root / "apps" / "agent-vault" / "cache" / "credential-cache.enc"
    legacy_cache_dir = home / ".agent-vault" / "cache"
    legacy_has_files = legacy_cache_dir.is_dir() and any(legacy_cache_dir.iterdir())
    if not new_cache.is_file() and legacy_has_files:
        findings.append(
            FootprintFinding(
                rule_id="FP-CACHE-001",
                plane="local-footprint",
                severity="warning",
                authority="operator-ceremony",
                target=str(new_cache),
                summary="New-footprint protected vault cache is unpopulated while legacy vault cache files exist.",
                remediation="Unlock the vault interactively and run 'agent-vault cache-populate' (never copy encrypted caches blindly).",
                evidence={"new_cache": str(new_cache), "legacy_cache_dir": str(legacy_cache_dir)},
            )
        )


def _check_command_doors(
    findings: list[FootprintFinding],
    *,
    home: Path,
    suite_root: Path,
    footprint_mode: str,
) -> None:
    if footprint_mode != "new":
        return
    apps_dir = suite_root / "apps"
    local_bin = home / ".local" / "bin"
    if not apps_dir.is_dir():
        return
    ext = ".ps1" if sys.platform == "win32" else ""
    for app_dir in sorted(apps_dir.iterdir()):
        if not app_dir.is_dir() or not app_dir.name.startswith("agent-"):
            continue
        door = local_bin / f"{app_dir.name}{ext}"
        app_door = app_dir / "bin" / f"{app_dir.name}{ext}"
        door_ok = door.is_file() and (sys.platform == "win32" or os.access(door, os.X_OK))
        app_door_ok = app_door.is_file() and (sys.platform == "win32" or os.access(app_door, os.X_OK))
        if not door_ok and not app_door_ok:
            findings.append(
                FootprintFinding(
                    rule_id="FP-DOOR-001",
                    plane="local-footprint",
                    severity="warning",
                    authority="safe-auto",
                    target=str(door),
                    summary=f"Installed application {app_dir.name!r} has no command door in ~/.local/bin or app bin/.",
                    remediation=f"Re-stamp command doors for {app_dir.name} through the suite updater.",
                    evidence={"application": app_dir.name, "expected_door": str(door)},
                )
            )


def _check_legacy_service_registrations(
    findings: list[FootprintFinding],
    *,
    home: Path,
    footprint_mode: str,
    service_manifests: Sequence[Path] = (),
) -> None:
    if footprint_mode != "new":
        return
    candidates: list[Path] = list(service_manifests)
    systemd_user = home / ".config" / "systemd" / "user"
    if systemd_user.is_dir():
        candidates.extend(sorted(systemd_user.glob("agent-*.service")))
    legacy_markers = (".agent-vault", ".agent-worktrees", ".agent-mcp")
    for unit_path in candidates:
        if not unit_path.is_file():
            continue
        try:
            text = unit_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        matched = [m for m in legacy_markers if m in text]
        if matched:
            findings.append(
                FootprintFinding(
                    rule_id="FP-SVC-001",
                    plane="local-footprint",
                    severity="warning",
                    authority="operator-ceremony",
                    target=str(unit_path),
                    summary=f"OS service unit {unit_path.name!r} still references legacy runtime root(s): {', '.join(matched)}.",
                    remediation="Re-register the service against the active application footprint and retire the legacy unit.",
                    evidence={"unit": str(unit_path), "legacy_markers": matched},
                )
            )


def _check_repo_configs(findings: list[FootprintFinding], repos: Sequence[Path]) -> None:
    for raw_repo in repos:
        repo = Path(raw_repo)
        if not repo.is_dir():
            continue
        legacy_bridges = repo / ".github" / "agents"
        if legacy_bridges.is_dir():
            for ext in ("*.mcp.yaml", "*.mcp.yml", "*.mcp.json"):
                for bridge in sorted(legacy_bridges.glob(ext)):
                    canonical = repo / ".copilot-extensions" / "agent-mcp" / "agents" / bridge.name
                    if not canonical.exists():
                        findings.append(
                            FootprintFinding(
                                rule_id="REPO-CFG-001",
                                plane="repo-config",
                                severity="warning",
                                authority="pr-codemod",
                                target=str(bridge),
                                summary=f"Deprecated in-repo MCP bridge path {bridge.relative_to(repo).as_posix()}.",
                                remediation=f"Move bridge config to {canonical.relative_to(repo).as_posix()} via reviewed PR.",
                                evidence={"repo": repo.name, "legacy": str(bridge), "canonical": str(canonical)},
                            )
                        )
        config_files: list[Path] = []
        vault_cfg = repo / ".agent-vault.json"
        if vault_cfg.is_file():
            config_files.append(vault_cfg)
        ce_dir = repo / ".copilot-extensions"
        if ce_dir.is_dir():
            for pattern in ("*.yaml", "*.yml", "*.json"):
                config_files.extend(sorted(ce_dir.rglob(pattern)))
        for cfg_file in config_files:
            try:
                content = cfg_file.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if _LEGACY_PATH_RE.search(content):
                findings.append(
                    FootprintFinding(
                        rule_id="REPO-CFG-002",
                        plane="repo-config",
                        severity="warning",
                        authority="pr-codemod",
                        target=str(cfg_file),
                        summary=f"Repository config {cfg_file.relative_to(repo).as_posix()} references a retired legacy dot-directory path.",
                        remediation="Update configuration to use portable command names or active footprint conventions via reviewed PR.",
                        evidence={"repo": repo.name, "file": str(cfg_file)},
                    )
                )


def run_footprint_doctor(
    *,
    home: Path | None = None,
    suite_root: Path | None = None,
    repos: Sequence[Path] = (),
    env: Mapping[str, str] | None = None,
    service_manifests: Sequence[Path] = (),
) -> FootprintReport:
    """Inspect local-machine footprint and harness-repo configs without mutating anything."""
    resolved_home = Path.home() if home is None else home
    env_map = os.environ if env is None else env
    if suite_root is not None:
        resolved_suite = suite_root
    else:
        raw_suite = env_map.get("COPILOT_EXTENSIONS_HOME")
        resolved_suite = Path(raw_suite).expanduser() if raw_suite else (resolved_home / ".copilot-extensions")
    footprint_mode = _read_footprint_mode(resolved_suite)
    findings: list[FootprintFinding] = []
    _check_env_pins(findings, env=env_map, footprint_mode=footprint_mode, home=resolved_home)
    _check_split_registry(findings, home=resolved_home, suite_root=resolved_suite, footprint_mode=footprint_mode)
    _check_protected_cache(findings, home=resolved_home, suite_root=resolved_suite, footprint_mode=footprint_mode)
    _check_command_doors(findings, home=resolved_home, suite_root=resolved_suite, footprint_mode=footprint_mode)
    _check_legacy_service_registrations(
        findings, home=resolved_home, footprint_mode=footprint_mode, service_manifests=service_manifests,
    )
    _check_repo_configs(findings, repos)
    return FootprintReport(
        footprint_mode=footprint_mode,
        suite_root=str(resolved_suite),
        findings=tuple(findings),
    )


def format_report(report: FootprintReport) -> str:
    lines = [
        f"Footprint doctor: mode={report.footprint_mode} suite={report.suite_root} "
        f"findings={len(report.findings)}",
    ]
    if not report.findings:
        lines.append("  no footprint or config-evolution drift detected.")
        return "\n".join(lines)
    for item in report.findings:
        lines.append(
            f"  [{item.severity.upper()}] {item.rule_id} ({item.plane} / {item.authority}) {item.target}"
        )
        lines.append(f"      {item.summary}")
        lines.append(f"      remediation: {item.remediation}")
    return "\n".join(lines)


def format_report_json(report: FootprintReport) -> str:
    return json.dumps(report.to_dict(), indent=2, sort_keys=True)
