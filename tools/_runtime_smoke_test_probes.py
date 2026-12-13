"""Portable stdlib-only runtime smoke-test probes for copilot-extensions hosts."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import tempfile
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from _runtime_smoke_test_proc import (
    BENIGN_READINESS_STATES,
    INACTIVE_READINESS_STATES,
    INSTALL_ROOTS,
    READINESS_COMMANDS,
    SCHEMA,
    SUITE_COMMANDS,
    TRACEBACK_MARKERS,
    VERSION,
    CheckResult,
    _NO_MUX_SERVER_MARKERS,
    _is_windows,
    discover_default_project,
    discover_expected_suite_commands,
    extract_json,
    home_dir,
    is_project_knowledge_only,
    list_local_wt_mux_sessions,
    remaining_budget,
    resolve_anchor,
    run_cmd,
)

__all__ = [
    "BENIGN_READINESS_STATES",
    "INACTIVE_READINESS_STATES",
    "INSTALL_ROOTS",
    "READINESS_COMMANDS",
    "SCHEMA",
    "SUITE_COMMANDS",
    "TRACEBACK_MARKERS",
    "VERSION",
    "CheckResult",
    "_NO_MUX_SERVER_MARKERS",
    "analyze_picker_captures",
    "check_aliases_and_contexts",
    "check_bridge_and_live_sessions",
    "check_dispatch_and_handoff",
    "check_promoted_overlay",
    "check_services_and_convergence",
    "check_vault_continuity",
    "detect_version_drift",
    "discover_default_project",
    "discover_expected_suite_commands",
    "extract_json",
    "home_dir",
    "is_project_knowledge_only",
    "list_local_wt_mux_sessions",
    "remaining_budget",
    "resolve_anchor",
    "run_cmd",
    "validate_doctor_report",
]

# Role-based drift exemptions (never arbitrary path substrings).
_EXEMPT_EXECUTABLES: frozenset[str] = frozenset({
    "copilot",
    "copilot.exe",
    "tmux",
    "psmux",
    "psmux.exe",
    "pane-wrapper.sh",
    "pane-wrapper.ps1",
    "launch-session.sh",
    "launch-session.ps1",
    "runtime-smoke-test",
    "runtime_smoke_test.py",
})
_EXEMPT_MODULES: frozenset[str] = frozenset({
    "agent_worktrees.normalized_backend",
    "agent_worktrees.launch_seed_exec",
    "agent_worktrees.status_updater",
    "agent_bridge.session_host_agent",
})
_EXEMPT_MODULE_SUBCOMMANDS: dict[str, frozenset[str]] = {
    "agent_mcp": frozenset({"forward", "bridge"}),
    "agent_dispatch": frozenset({"supervise"}),
    "agent_bridge": frozenset({"session-host-agent"}),
    "agent_worktrees": frozenset({"status-updater"}),
}
_EXEMPT_ROLE_SUBCOMMANDS: frozenset[str] = frozenset({
    "session-host-agent",
    "status-updater",
    "supervise",
})

_VERSION_TOKEN_RE = re.compile(
    r"^(.*)[/\\]\.(worktree-manager|agent-[a-z-]+)[/\\]versions[/\\]([^/\\\s\"']+)(?:[/\\].*)?$"
)
_OVERRIDE_FILE = "promoted-footprint-override.json"
_OVERRIDE_ENV = "COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT"
# Documented idle-on-demand systemd user units that legitimately exit 0 when idle.
_IDLE_ON_DEMAND_UNITS: frozenset[str] = frozenset({"agent-codespaces-owner.service"})


def validate_doctor_report(doc_json: Any) -> list[str]:
    """Validate blocking ``worktree-manager doctor --json`` sections fail-closed."""
    if not isinstance(doc_json, dict):
        return ["worktree-manager doctor returned malformed JSON (expected object)"]

    issues: list[str] = []
    prereqs = doc_json.get("prerequisites")
    if not isinstance(prereqs, list) or not all(isinstance(p, dict) for p in prereqs):
        issues.append("worktree-manager doctor missing valid 'prerequisites' list")
    else:
        for prereq in prereqs:
            if not prereq.get("optional", False) and prereq.get("satisfied") is not True:
                issues.append(f"unsatisfied prerequisite: {prereq.get('name')}")

    core = doc_json.get("core")
    if not isinstance(core, dict):
        issues.append("worktree-manager doctor missing valid 'core' report")
    elif core.get("installed") is not True:
        issues.append(f"worktree-manager core not installed (state={core.get('state')!r})")

    alignment = doc_json.get("plugin_alignment")
    if not isinstance(alignment, dict) or not isinstance(alignment.get("source_kind"), str):
        issues.append("worktree-manager doctor missing valid 'plugin_alignment' report")
    elif alignment.get("source_kind") != "none" and alignment.get("ok") is not True:
        phantom = alignment.get("phantom")
        gaps = alignment.get("published_prereq_gaps")
        issues.append(f"plugin_alignment failed (phantom={phantom!r}, gaps={gaps!r})")

    repo_reg = doc_json.get("repo_registration")
    if not isinstance(repo_reg, dict) or not isinstance(repo_reg.get("ok"), bool):
        issues.append("worktree-manager doctor missing valid 'repo_registration' report")
    elif repo_reg.get("ok") is not True:
        problems = repo_reg.get("problems")
        names = [
            str(item.get("repo") or item.get("detail") or "unknown")
            for item in (problems if isinstance(problems, list) else [])
            if isinstance(item, dict)
        ]
        suffix = f": {', '.join(names[:5])}" if names else ""
        issues.append(f"repo_registration failed{suffix}")

    return issues


def check_promoted_overlay(home: Path, anchor: Path | None, env: Mapping[str, str]) -> dict[str, Any]:
    """Read-only check of promoted-footprint override and pure-schema anchor overlay."""
    env_val = env.get(_OVERRIDE_ENV, "").strip()
    override_path = home / ".copilot-extensions" / _OVERRIDE_FILE
    fp_root: Path | None = None
    source: str | None = None
    if env_val:
        fp_root = Path(env_val).expanduser()
        source = "env"
    elif override_path.exists() or override_path.is_symlink():
        source = "override-file"
        try:
            parsed = json.loads(override_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return {"active": True, "ok": False, "source": source, "error": f"invalid override file: {exc}"}
        if not isinstance(parsed, dict):
            return {"active": True, "ok": False, "source": source, "error": "override file must be a JSON object"}
        raw_path = parsed.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            return {"active": True, "ok": False, "source": source, "error": "override file missing non-empty 'path'"}
        fp_root = Path(raw_path.strip()).expanduser()
    if fp_root is None:
        return {"active": False, "ok": True}

    manifest_path = fp_root / "promoted-footprint.json"
    if not manifest_path.is_file():
        return {"active": True, "ok": False, "source": source, "error": f"missing {manifest_path}"}
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"active": True, "ok": False, "source": source, "error": f"invalid manifest: {exc}"}
    if not isinstance(manifest, dict):
        return {"active": True, "ok": False, "source": source, "error": "promoted-footprint.json must be a JSON object"}
    mp_rel = manifest.get("marketplace_dir")
    if not isinstance(mp_rel, str) or not mp_rel.strip() or not (fp_root / mp_rel).is_dir():
        return {"active": True, "ok": False, "source": source, "error": "missing active marketplace_dir"}
    expected_mp = (fp_root / mp_rel).resolve()

    info: dict[str, Any] = {
        "active": True,
        "ok": True,
        "source": source,
        "generation": manifest.get("generation_dir"),
        "marketplace_dir": str(expected_mp),
    }
    if anchor is not None:
        local_cfg = anchor / ".github" / "copilot" / "settings.local.json"
        if not local_cfg.is_file():
            info["ok"] = False
            info["error"] = f"anchor missing {local_cfg}"
            return info
        try:
            doc = json.loads(local_cfg.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            info["ok"] = False
            info["error"] = f"invalid anchor settings.local.json: {exc}"
            return info
        if not isinstance(doc, dict):
            info["ok"] = False
            info["error"] = "anchor settings.local.json must be a JSON object"
            return info
        non_copilot = [k for k in doc if isinstance(k, str) and k.startswith("_")]
        if non_copilot:
            info["ok"] = False
            info["error"] = f"non-Copilot keys in settings.local.json: {non_copilot}"
            return info
        extra_mps = doc.get("extraKnownMarketplaces")
        mp_entry = extra_mps.get("copilot-extensions") if isinstance(extra_mps, dict) else None
        mp_src = mp_entry.get("source") if isinstance(mp_entry, dict) else None
        actual_path = mp_src.get("path") if isinstance(mp_src, dict) else None
        try:
            matches = isinstance(actual_path, str) and bool(actual_path.strip()) and Path(actual_path).resolve() == expected_mp
        except OSError:
            matches = False
        if not matches:
            info["ok"] = False
            info["error"] = f"anchor overlay points to {actual_path!r}, expected {str(expected_mp)!r}"
    return info


def check_aliases_and_contexts(
    *,
    env: Mapping[str, str],
    project: str | None,
    commands: Sequence[str],
    worktree_cwd: Path | None,
    deadline: float,
    knowledge_only_project: bool = False,
) -> CheckResult:
    t0 = time.monotonic()
    if remaining_budget(deadline, cap=1.0) is None:
        return CheckResult("aliases_and_contexts", "fail", time.monotonic() - t0, "budget exceeded")
    if not commands:
        return CheckResult(
            "aliases_and_contexts",
            "fail",
            time.monotonic() - t0,
            "no copilot-extensions suite components detected on PATH or in installed-footprint metadata",
            {"contexts": [], "resolved_count": 0, "missing": [], "broken": []},
        )
    home = home_dir(env)
    anchor = resolve_anchor(env, project, deadline=deadline)
    contexts: list[tuple[str, Path]] = []
    with tempfile.TemporaryDirectory(prefix="ce-smoke-neutral-") as tmp_dir:
        contexts.append(("neutral", Path(tmp_dir)))
        if anchor is not None:
            contexts.append(("anchor", anchor))
        if (
            worktree_cwd is not None
            and worktree_cwd.is_dir()
            and (anchor is None or worktree_cwd.resolve() != anchor.resolve())
        ):
            contexts.append(("worktree", worktree_cwd))

        missing: list[str] = []
        broken: list[dict[str, Any]] = []
        resolved_bins: dict[str, str] = {}
        for cmd in commands:
            if remaining_budget(deadline, cap=1.0) is None:
                return CheckResult("aliases_and_contexts", "fail", time.monotonic() - t0, "budget exceeded")
            found = shutil.which(cmd, path=env.get("PATH"))
            if not found:
                missing.append(cmd)
                continue
            resolved_bins[cmd] = found
            for ctx_name, ctx_path in contexts:
                step_budget = remaining_budget(deadline, cap=15.0)
                if step_budget is None:
                    return CheckResult("aliases_and_contexts", "fail", time.monotonic() - t0, "budget exceeded")
                rc, out, err, err_msg = run_cmd([found, "--version"], cwd=ctx_path, env=env, timeout=step_budget)
                if err_msg is not None or rc != 0:
                    broken.append({
                        "command": cmd,
                        "context": ctx_name,
                        "returncode": rc,
                        "error": err_msg or (err or out).strip()[-240:],
                    })

        doctor_issues: list[str] = []
        wm = resolved_bins.get("worktree-manager")
        if wm:
            doc_budget = remaining_budget(deadline, cap=25.0)
            if doc_budget is None:
                return CheckResult("aliases_and_contexts", "fail", time.monotonic() - t0, "budget exceeded")
            rc, out, err, err_msg = run_cmd([wm, "doctor", "--json"], cwd=Path(tmp_dir), env=env, timeout=doc_budget)
            if err_msg is not None or rc != 0:
                doctor_issues.append(f"worktree-manager doctor failed: {err_msg or (err or out).strip()[-200:]}")
            else:
                doctor_issues.extend(validate_doctor_report(extract_json(out)))

    overlay_info = check_promoted_overlay(home, anchor, env)
    failures: list[str] = []
    if missing:
        failures.append(f"missing on PATH: {', '.join(missing)}")
    if broken:
        failures.append(f"{len(broken)} alias/context failure(s)")
    if doctor_issues:
        failures.extend(doctor_issues)
    if overlay_info.get("active") and not overlay_info.get("ok"):
        failures.append(f"promoted overlay: {overlay_info.get('error')}")

    status = "fail" if failures else "pass"
    summary = (
        f"all {len(resolved_bins)} aliases resolved across {len(contexts)} context(s)"
        if not failures
        else "; ".join(failures)
    )
    return CheckResult(
        name="aliases_and_contexts",
        status=status,
        duration_seconds=time.monotonic() - t0,
        summary=summary,
        details={
            "contexts": [name for name, _ in contexts],
            "expected_commands": list(commands),
            "knowledge_only_project": knowledge_only_project,
            "resolved_count": len(resolved_bins),
            "missing": missing,
            "broken": broken,
            "doctor_issues": doctor_issues,
            "promoted_overlay": overlay_info,
        },
    )


def _list_processes(
    env: Mapping[str, str],
    *,
    deadline: float | None = None,
) -> tuple[list[tuple[int, str]] | None, str | None]:
    budget = 15.0 if deadline is None else remaining_budget(deadline, cap=15.0)
    if budget is None:
        return None, "budget exceeded before process census"
    if os.name == "nt":
        rc, out, err, err_msg = run_cmd(
            [
                "powershell.exe",
                "-NoProfile",
                "-Command",
                "Get-CimInstance Win32_Process | Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress",
            ],
            env=env,
            timeout=budget,
        )
        if err_msg is not None or rc != 0:
            return None, f"Win32_Process census failed: {err_msg or (err or out).strip()[:180]}"
        stripped = out.strip()
        if not stripped:
            return [], None
        parsed = extract_json(stripped)
        if not isinstance(parsed, (dict, list)):
            return None, "Win32_Process census returned invalid JSON"
        items = [parsed] if isinstance(parsed, dict) else parsed
        rows: list[tuple[int, str]] = []
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("ProcessId"), int):
                cmd = item.get("CommandLine")
                if isinstance(cmd, str) and cmd:
                    rows.append((item["ProcessId"], cmd))
        return rows, None

    rc, out, err, err_msg = run_cmd(["ps", "-eo", "pid=,args="], env=env, timeout=budget)
    if err_msg is not None or rc != 0:
        return None, f"ps process census failed: {err_msg or (err or out).strip()[:180]}"
    rows = []
    for line in out.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and parts[0].isdigit():
            rows.append((int(parts[0]), parts[1]))
    return rows, None


def _tokenize_cmdline(cmdline: str) -> list[str]:
    try:
        tokens = shlex.split(cmdline, posix=(os.name != "nt"))
    except ValueError:
        tokens = cmdline.split()
    return [t.strip('"').strip("'") for t in tokens if t]


def _normalize_dir(path_text: str) -> str:
    return os.path.normcase(os.path.normpath(path_text))


def _home_prefixes(home: Path) -> set[str]:
    prefixes = {_normalize_dir(str(home))}
    try:
        prefixes.add(_normalize_dir(str(home.resolve())))
    except OSError:
        pass
    return prefixes


def _is_drift_exempt_process(tokens: Sequence[str]) -> bool:
    """Match drift-spanning roles by executable/module/subcommand rather than arbitrary paths."""
    if not tokens:
        return False
    exe_name = Path(tokens[0]).name.lower()
    if exe_name in _EXEMPT_EXECUTABLES:
        return True
    for idx, tok in enumerate(tokens):
        if tok == "-m" and idx + 1 < len(tokens):
            mod_name = tokens[idx + 1].lower()
            if mod_name in _EXEMPT_MODULES:
                return True
            allowed_subs = _EXEMPT_MODULE_SUBCOMMANDS.get(mod_name)
            if allowed_subs is not None and idx + 2 < len(tokens):
                next_sub = tokens[idx + 2].lower()
                if next_sub in allowed_subs:
                    return True
            return False
    for tok in tokens[1:4]:
        low = tok.lower()
        if Path(tok).name.lower() in {
            "pane-wrapper.sh",
            "pane-wrapper.ps1",
            "launch-session.sh",
            "launch-session.ps1",
            "runtime_smoke_test.py",
            "session-host",
        }:
            return True
        if low in _EXEMPT_ROLE_SUBCOMMANDS:
            return True
    return False


def detect_version_drift(
    *,
    home: Path,
    processes: Sequence[tuple[int, str]],
    grace_seconds: float,
    now_epoch: float | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Compare running ``<home>/.<app>/versions/<ver>`` processes against ``current-version``."""
    now = time.time() if now_epoch is None else now_epoch
    allowed_homes = _home_prefixes(home)
    current_versions: dict[str, tuple[str, float]] = {}
    for root_name in INSTALL_ROOTS:
        marker = home / root_name / "current-version"
        if not marker.is_file():
            continue
        try:
            ver = marker.read_text(encoding="utf-8").strip()
            mtime = marker.stat().st_mtime
        except OSError:
            continue
        if ver:
            current_versions[root_name.lstrip(".")] = (ver, mtime)

    stale: list[dict[str, Any]] = []
    exempted: list[dict[str, Any]] = []
    for pid, cmdline in processes:
        tokens = _tokenize_cmdline(cmdline)
        matched_app: str | None = None
        matched_ver: str | None = None
        for tok in tokens:
            match = _VERSION_TOKEN_RE.match(tok)
            if match is None:
                continue
            prefix, app_name, running_ver = match.group(1), match.group(2), match.group(3)
            if not prefix:
                continue
            norm_prefix = _normalize_dir(prefix)
            resolved_prefix = norm_prefix
            try:
                resolved_prefix = _normalize_dir(str(Path(prefix).resolve()))
            except OSError:
                pass
            if norm_prefix in allowed_homes or resolved_prefix in allowed_homes:
                matched_app, matched_ver = app_name, running_ver
                break
        if matched_app is None or matched_ver is None:
            continue
        expected_entry = current_versions.get(matched_app)
        if expected_entry is None:
            continue
        expected_ver, marker_mtime = expected_entry
        if matched_ver == expected_ver:
            continue
        age_since_update = now - marker_mtime
        if age_since_update < grace_seconds:
            continue
        record = {
            "pid": pid,
            "app": matched_app,
            "running_version": matched_ver,
            "current_version": expected_ver,
            "seconds_since_update": round(age_since_update, 1),
            "cmdline_head": cmdline[:160],
        }
        if _is_drift_exempt_process(tokens):
            exempted.append(record)
        else:
            stale.append(record)
    return stale, exempted


def _local_runtime_is_ready(
    unit_cmd: str,
    readiness: Mapping[str, Mapping[str, Any]],
    *,
    env: Mapping[str, str],
    deadline: float,
) -> bool:
    """Confirm the local runtime is ready before downgrading an inactive/failed systemd unit."""
    if unit_cmd == "agent-dispatch":
        ad = shutil.which("agent-dispatch", path=env.get("PATH"))
        if not ad:
            return False
        budget = remaining_budget(deadline, cap=10.0)
        if budget is None:
            return False
        rc, out, _err, err_msg = run_cmd([ad, "--local", "installer-readiness"], env=env, timeout=budget)
        parsed = extract_json(out) if err_msg is None and rc == 0 else None
        return isinstance(parsed, dict) and parsed.get("state") == "ready"
    return readiness.get(unit_cmd, {}).get("state") == "ready"


def check_services_and_convergence(
    *,
    env: Mapping[str, str],
    drift_grace_seconds: float,
    deadline: float,
    expected_commands: Sequence[str] | None = None,
) -> CheckResult:
    t0 = time.monotonic()
    if remaining_budget(deadline, cap=1.0) is None:
        return CheckResult("services_and_convergence", "fail", time.monotonic() - t0, "budget exceeded")
    home = home_dir(env)
    readiness: dict[str, Any] = {}
    unready: list[str] = []
    expected_set = set(expected_commands) if expected_commands is not None else None
    target_readiness = (
        [cmd for cmd in READINESS_COMMANDS if cmd in expected_set]
        if expected_set is not None
        else list(READINESS_COMMANDS)
    )
    for cmd in target_readiness:
        step_budget = remaining_budget(deadline, cap=15.0)
        if step_budget is None:
            return CheckResult(
                "services_and_convergence",
                "fail",
                time.monotonic() - t0,
                "budget exceeded during readiness checks",
                {"readiness": readiness},
            )
        found = shutil.which(cmd, path=env.get("PATH"))
        if not found:
            if expected_set is not None:
                readiness[cmd] = {"state": "missing", "detail": f"{cmd} expected in footprint but missing on PATH"}
                unready.append(f"{cmd}=missing")
            continue
        rc, out, err, err_msg = run_cmd([found, "installer-readiness"], env=env, timeout=step_budget)
        parsed = extract_json(out) if err_msg is None else None
        raw_state = parsed.get("state") if isinstance(parsed, dict) else None
        if err_msg is None and rc == 0 and isinstance(parsed, dict) and isinstance(raw_state, str) and raw_state.strip():
            state = raw_state.strip()
            readiness[cmd] = {"state": state, "detail": str(parsed.get("detail", ""))[:200]}
            if state not in BENIGN_READINESS_STATES:
                unready.append(f"{cmd}={state}")
        else:
            detail = err_msg or (err or out).strip()[:200] or f"rc={rc} invalid readiness JSON"
            readiness[cmd] = {"state": "error", "returncode": rc, "detail": detail}
            unready.append(f"{cmd}=error")

    inactive_enabled: list[str] = []
    idle_exited_units: list[str] = []
    zdd_superseded_units: list[str] = []
    if not _is_windows() and shutil.which("systemctl", path=env.get("PATH")):
        list_budget = remaining_budget(deadline, cap=10.0)
        if list_budget is None:
            return CheckResult("services_and_convergence", "fail", time.monotonic() - t0, "budget exceeded")
        rc, out, _err, err_msg = run_cmd(
            [
                "systemctl", "--user", "list-unit-files", "agent-*.service",
                "--state=enabled", "--no-legend", "--no-pager",
            ],
            env=env,
            timeout=list_budget,
        )
        if err_msg is None and rc == 0:
            for line in out.splitlines():
                unit = line.strip().split()[0] if line.strip() else ""
                if not unit:
                    continue
                unit_budget = remaining_budget(deadline, cap=5.0)
                if unit_budget is None:
                    return CheckResult("services_and_convergence", "fail", time.monotonic() - t0, "budget exceeded")
                rc_a, out_a, _err_a, err_a = run_cmd(
                    ["systemctl", "--user", "is-active", unit], env=env, timeout=unit_budget,
                )
                unit_state = out_a.strip()
                if err_a is None and rc_a == 0 and unit_state == "active":
                    continue
                if err_a is None and unit_state == "inactive" and unit in _IDLE_ON_DEMAND_UNITS:
                    show_budget = remaining_budget(deadline, cap=5.0)
                    if show_budget is not None:
                        rc_sh, out_sh, _err_sh, err_sh = run_cmd(
                            ["systemctl", "--user", "show", "-p", "Result", "-p", "ExecMainStatus", unit],
                            env=env,
                            timeout=show_budget,
                        )
                        props: dict[str, str] = {}
                        for prop_line in out_sh.splitlines():
                            if "=" in prop_line:
                                key, val = prop_line.split("=", 1)
                                props[key.strip()] = val.strip()
                        if (
                            err_sh is None
                            and rc_sh == 0
                            and props.get("Result") == "success"
                            and props.get("ExecMainStatus") == "0"
                        ):
                            idle_exited_units.append(unit)
                            continue
                unit_cmd = unit[:-8] if unit.endswith(".service") else unit
                if (
                    err_a is None
                    and unit_state in {"inactive", "failed"}
                    and _local_runtime_is_ready(unit_cmd, readiness, env=env, deadline=deadline)
                ):
                    zdd_superseded_units.append(f"{unit}({unit_state})")
                    continue
                inactive_enabled.append(f"{unit}({unit_state or err_a or 'inactive'})")

    processes, proc_err = _list_processes(env, deadline=deadline)
    stale: list[dict[str, Any]] = []
    exempted: list[dict[str, Any]] = []
    if processes is not None:
        stale, exempted = detect_version_drift(
            home=home, processes=processes, grace_seconds=drift_grace_seconds,
        )

    issues: list[str] = []
    warnings: list[str] = []
    if unready:
        issues.append(f"unready runtimes: {', '.join(unready)}")
    if inactive_enabled:
        issues.append(f"enabled systemd units not active: {', '.join(inactive_enabled)}")
    if proc_err is not None:
        issues.append(f"process census unavailable: {proc_err}")
    elif stale:
        issues.append(f"{len(stale)} stale non-exempt daemon(s) past {int(drift_grace_seconds)}s grace")
    if zdd_superseded_units:
        warnings.append(
            f"systemd shim unit(s) not active while runtime reports ready: {', '.join(zdd_superseded_units)}"
        )

    status = "fail" if issues else ("warn" if warnings else "pass")
    summary = (
        f"{len(readiness)} runtime(s) ready, 0 stale daemons ({len(exempted)} drift-spanning exempt)"
        if not (issues or warnings)
        else "; ".join(issues + warnings)
    )
    return CheckResult(
        name="services_and_convergence",
        status=status,
        duration_seconds=time.monotonic() - t0,
        summary=summary,
        details={
            "readiness": readiness,
            "inactive_enabled_units": inactive_enabled,
            "idle_exited_units": idle_exited_units,
            "zdd_superseded_units": zdd_superseded_units,
            "process_census_error": proc_err,
            "stale_processes": stale,
            "exempt_drift_processes": exempted,
        },
    )


def check_vault_continuity(
    *,
    env: Mapping[str, str],
    deadline: float,
    expected_commands: Sequence[str] | None = None,
) -> CheckResult:
    t0 = time.monotonic()
    if expected_commands is not None and "agent-vault" not in expected_commands:
        return CheckResult(
            "vault_continuity",
            "skip",
            time.monotonic() - t0,
            "agent-vault not installed in this footprint",
        )
    readiness_budget = remaining_budget(deadline, cap=10.0)
    if readiness_budget is None:
        return CheckResult("vault_continuity", "fail", time.monotonic() - t0, "budget exceeded")
    vault_bin = shutil.which("agent-vault", path=env.get("PATH"))
    if not vault_bin:
        return CheckResult("vault_continuity", "fail", time.monotonic() - t0, "agent-vault not on PATH")

    rc_r, out_r, err_r, err_msg_r = run_cmd([vault_bin, "installer-readiness"], env=env, timeout=readiness_budget)
    parsed = extract_json(out_r) if err_msg_r is None and rc_r == 0 else None
    raw_state = parsed.get("state") if isinstance(parsed, dict) else None
    state = raw_state.strip() if isinstance(raw_state, str) and raw_state.strip() else None

    ping_budget = remaining_budget(deadline, cap=10.0)
    if ping_budget is None:
        return CheckResult("vault_continuity", "fail", time.monotonic() - t0, "budget exceeded")
    rc_p, out_p, err_p, err_msg_p = run_cmd([vault_bin, "ping"], env=env, timeout=ping_budget)
    ping_line = (out_p or err_p).strip().splitlines()[0] if (out_p or err_p).strip() else (err_msg_p or "")

    if err_msg_p is not None or rc_p != 0:
        if state in INACTIVE_READINESS_STATES:
            return CheckResult(
                "vault_continuity",
                "skip",
                time.monotonic() - t0,
                f"vault explicitly inactive ({state})",
                {"ping": ping_line, "readiness": parsed},
            )
        return CheckResult(
            "vault_continuity",
            "fail",
            time.monotonic() - t0,
            f"agent-vault ping failed: {ping_line[:180]}",
            {"ping": ping_line, "readiness": parsed},
        )
    if state in BENIGN_READINESS_STATES:
        status = "pass"
        summary = f"vault ready ({ping_line[:120]})"
    elif "locked" in ping_line.lower() or state in {"locked", "passively-locked"}:
        status = "warn"
        summary = f"vault running but passively locked ({ping_line[:120]})"
    else:
        status = "fail"
        summary = f"vault ping ok, readiness state={state!r}"
    return CheckResult(
        name="vault_continuity",
        status=status,
        duration_seconds=time.monotonic() - t0,
        summary=summary,
        details={
            "ping": ping_line,
            "readiness": parsed,
            "readiness_rc": rc_r,
            "readiness_err": (err_msg_r or err_r).strip()[:160],
        },
    )


def check_dispatch_and_handoff(
    *,
    env: Mapping[str, str],
    project: str | None = None,
    deadline: float,
    expected_commands: Sequence[str] | None = None,
) -> CheckResult:
    t0 = time.monotonic()
    if remaining_budget(deadline, cap=1.0) is None:
        return CheckResult("dispatch_and_handoff", "fail", time.monotonic() - t0, "budget exceeded")
    expect_dispatch = expected_commands is None or "agent-dispatch" in expected_commands
    expect_worktrees = expected_commands is None or "agent-worktrees" in expected_commands
    if not expect_dispatch and not expect_worktrees:
        return CheckResult(
            "dispatch_and_handoff",
            "skip",
            time.monotonic() - t0,
            "neither agent-dispatch nor agent-worktrees installed in this footprint",
        )
    details: dict[str, Any] = {}
    failures: list[str] = []
    warnings: list[str] = []
    anchor = resolve_anchor(env, project, deadline=deadline)

    if expect_dispatch:
        ad = shutil.which("agent-dispatch", path=env.get("PATH"))
        if ad:
            ad_budget = remaining_budget(deadline, cap=15.0)
            if ad_budget is None:
                return CheckResult("dispatch_and_handoff", "fail", time.monotonic() - t0, "budget exceeded", details)
            rc, out, err, err_msg = run_cmd([ad, "health"], env=env, timeout=ad_budget)
            health = extract_json(out) if err_msg is None and rc == 0 else None
            if isinstance(health, dict):
                raw_backlog = health.get("backlog")
                backlog: dict[str, Any] = raw_backlog if isinstance(raw_backlog, dict) else {}
                details["dispatch_backlog"] = backlog
                held_gone = backlog.get("held_gone", 0)
                dead_letter = backlog.get("dead_letter", 0)
                if isinstance(held_gone, int) and held_gone > 0:
                    failures.append(f"agent-dispatch has {held_gone} held_gone orphaned task(s)")
                if isinstance(dead_letter, int) and dead_letter > 0:
                    warnings.append(f"agent-dispatch dead_letter={dead_letter}")
            else:
                ir_budget = remaining_budget(deadline, cap=10.0)
                if ir_budget is None:
                    return CheckResult("dispatch_and_handoff", "fail", time.monotonic() - t0, "budget exceeded", details)
                rc_ir, out_ir, _e, err_ir = run_cmd([ad, "installer-readiness"], env=env, timeout=ir_budget)
                ir = extract_json(out_ir) if err_ir is None and rc_ir == 0 else None
                ir_state = ir.get("state") if isinstance(ir, dict) else None
                details["dispatch_health_error"] = (err_msg or err or out).strip()[:200]
                details["dispatch_readiness"] = ir
                if ir_state not in INACTIVE_READINESS_STATES:
                    failures.append(f"agent-dispatch health failed: {details['dispatch_health_error'][:120]}")
        else:
            failures.append("agent-dispatch not on PATH")
    else:
        details["dispatch"] = {"skipped": "agent-dispatch not installed in this footprint"}

    if expect_worktrees:
        aw = shutil.which("agent-worktrees", path=env.get("PATH"))
        if aw and anchor is not None:
            hc_budget = remaining_budget(deadline, cap=25.0)
            if hc_budget is None:
                return CheckResult("dispatch_and_handoff", "fail", time.monotonic() - t0, "budget exceeded", details)
            rc_h, out_h, err_h, err_msg_h = run_cmd(
                [aw, "handoffs-check", "--all", "--json"], cwd=anchor, env=env, timeout=hc_budget,
            )
            hc = extract_json(out_h) if err_msg_h is None and rc_h == 0 else None
            if isinstance(hc, dict):
                found_count = hc.get("found", 0)
                details["handoffs_check"] = {
                    "checked": hc.get("checked"),
                    "found": found_count,
                    "findings": hc.get("findings", [])[:5],
                }
                if isinstance(found_count, int) and found_count > 0:
                    warnings.append(f"handoffs-check found {found_count} stale/misaligned head(s)")
            else:
                failures.append(f"handoffs-check failed: {(err_msg_h or err_h or out_h).strip()[:120]}")
        elif not aw:
            failures.append("agent-worktrees not on PATH")
        else:
            details["handoffs_check"] = {"skipped": "no adopted project anchor resolved"}
    else:
        details["handoffs_check"] = {"skipped": "agent-worktrees not installed in this footprint"}

    if failures:
        status = "fail"
        summary = "; ".join(failures + warnings)
    elif warnings:
        status = "warn"
        summary = "; ".join(warnings)
    else:
        status = "pass"
        parts: list[str] = []
        if expect_dispatch:
            parts.append("dispatch healthy (0 held_gone)")
        if expect_worktrees:
            checked = details.get("handoffs_check", {}).get("checked", 0)
            parts.append(f"handoffs-check clean ({checked} checked)")
        summary = ", ".join(parts) or "dispatch/handoff checks skipped"
    return CheckResult("dispatch_and_handoff", status, time.monotonic() - t0, summary, details)


def check_bridge_and_live_sessions(
    *,
    env: Mapping[str, str],
    project: str | None = None,
    deadline: float,
    expected_commands: Sequence[str] | None = None,
) -> CheckResult:
    t0 = time.monotonic()
    if expected_commands is not None and "agent-bridge" not in expected_commands:
        return CheckResult(
            "bridge_and_live_sessions",
            "skip",
            time.monotonic() - t0,
            "agent-bridge not installed in this footprint",
        )
    if remaining_budget(deadline, cap=1.0) is None:
        return CheckResult("bridge_and_live_sessions", "fail", time.monotonic() - t0, "budget exceeded")
    ab = shutil.which("agent-bridge", path=env.get("PATH"))
    if not ab:
        return CheckResult("bridge_and_live_sessions", "fail", time.monotonic() - t0, "agent-bridge not on PATH")
    anchor = resolve_anchor(env, project, deadline=deadline)

    st_budget = remaining_budget(deadline, cap=15.0)
    if st_budget is None:
        return CheckResult("bridge_and_live_sessions", "fail", time.monotonic() - t0, "budget exceeded")
    rc_s, out_s, err_s, err_msg_s = run_cmd([ab, "--json", "status"], cwd=anchor, env=env, timeout=st_budget)
    status_doc = extract_json(out_s) if err_msg_s is None and rc_s == 0 else None
    if not isinstance(status_doc, dict) or status_doc.get("status") != "ok" or not status_doc.get("ready"):
        return CheckResult(
            "bridge_and_live_sessions",
            "fail",
            time.monotonic() - t0,
            f"agent-bridge not ready: {(err_msg_s or err_s or out_s).strip()[:180]}",
            {"status": status_doc},
        )

    list_budget = remaining_budget(deadline, cap=15.0)
    if list_budget is None:
        return CheckResult("bridge_and_live_sessions", "fail", time.monotonic() - t0, "budget exceeded")
    rc_l, out_l, err_l, err_msg_l = run_cmd(
        [ab, "list", "--all-projects", "--json"], cwd=anchor, env=env, timeout=list_budget,
    )
    list_doc = extract_json(out_l) if err_msg_l is None and rc_l == 0 else None
    all_bridges = (
        list_doc.get("bridges", [])
        if isinstance(list_doc, dict) and isinstance(list_doc.get("bridges"), list)
        else None
    )
    if all_bridges is None:
        return CheckResult(
            "bridge_and_live_sessions",
            "fail",
            time.monotonic() - t0,
            f"agent-bridge list --all-projects --json failed: {(err_msg_l or err_l or out_l).strip()[:180]}",
            {"status": status_doc},
        )
    live_bridges = [b for b in all_bridges if isinstance(b, dict) and b.get("live")]
    local_wt_mux, mux_err = list_local_wt_mux_sessions(env, deadline=deadline)

    issues: list[str] = []
    warnings: list[str] = []
    if status_doc.get("draining"):
        warnings.append("agent-bridge is draining")
    if status_doc.get("topology_ready") is False:
        warnings.append("topology_ready=false")
    if status_doc.get("credential_relay_ready") is False:
        warnings.append("credential_relay_ready=false")
    if isinstance(list_doc, dict) and list_doc.get("complete") is False:
        warnings.append("bridge inventory incomplete (complete=false)")
    if mux_err is not None:
        if "passive windows psmux observation" in mux_err.lower():
            warnings.append(mux_err)
        else:
            issues.append(f"mux session inspection failed: {mux_err}")
    if local_wt_mux and len(live_bridges) == 0:
        issues.append(
            f"live bridges list is empty despite {len(local_wt_mux)} active local wt-* mux session(s)"
        )

    status = "fail" if issues else ("warn" if warnings else "pass")
    mux_count = len(local_wt_mux) if local_wt_mux is not None else None
    summary = (
        f"bridge v{status_doc.get('version')} ready, {len(live_bridges)} live bridge(s) "
        f"({len(all_bridges)} total), {mux_count} local wt-* mux session(s)"
        if not (issues or warnings)
        else "; ".join(issues + warnings)
    )
    return CheckResult(
        name="bridge_and_live_sessions",
        status=status,
        duration_seconds=time.monotonic() - t0,
        summary=summary,
        details={
            "version": status_doc.get("version"),
            "ready": status_doc.get("ready"),
            "topology_ready": status_doc.get("topology_ready"),
            "credential_relay_ready": status_doc.get("credential_relay_ready"),
            "inventory_complete": list_doc.get("complete") if isinstance(list_doc, dict) else None,
            "live_bridge_count": len(live_bridges),
            "total_bridge_count": len(all_bridges),
            "local_wt_mux_count": mux_count,
            "local_wt_mux_error": mux_err,
            "local_wt_mux_sample": (local_wt_mux or [])[:5],
        },
    )


def analyze_picker_captures(captures: Sequence[str]) -> tuple[str, str, dict[str, Any]]:
    """Analyze scraped Picker TUI screens for crashes/tracebacks and stale ``MUX(?)`` rows."""
    non_empty = [c for c in captures if c.strip()]
    if not non_empty:
        return "fail", "Picker TUI produced empty screen capture", {"mux_unknown_count": 0, "tracebacks": []}
    tracebacks: list[str] = []
    mux_unknown_lines: list[str] = []
    for screen in non_empty:
        for marker in TRACEBACK_MARKERS:
            if marker in screen and marker not in tracebacks:
                tracebacks.append(marker)
        for line in screen.splitlines():
            if "MUX(?)" in line:
                mux_unknown_lines.append(line.strip()[:140])
    details = {
        "screens_captured": len(non_empty),
        "tracebacks": tracebacks,
        "mux_unknown_count": len(mux_unknown_lines),
        "mux_unknown_sample": mux_unknown_lines[:5],
    }
    if tracebacks:
        return "fail", f"Picker TUI crashed: {', '.join(tracebacks)}", details
    if mux_unknown_lines:
        return (
            "warn",
            (
                f"Picker rendered cleanly across {len(non_empty)} screen(s), "
                f"but found {len(mux_unknown_lines)} stale MUX(?) line(s)"
            ),
            details,
        )
    return "pass", f"Picker rendered cleanly across {len(non_empty)} pivot capture(s), 0 MUX(?)", details
