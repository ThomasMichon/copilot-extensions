"""Portable stdlib-only runtime smoke-test probes for copilot-extensions hosts."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SCHEMA = "copilot-extensions.runtime-smoke-test"
VERSION = 1

SUITE_COMMANDS: tuple[str, ...] = (
    "worktree-manager",
    "agent-worktrees",
    "agent-bridge",
    "agent-dispatch",
    "agent-vault",
    "agent-mcp",
    "agent-ssh",
)

READINESS_COMMANDS: tuple[str, ...] = (
    "agent-worktrees",
    "agent-bridge",
    "agent-dispatch",
    "agent-vault",
    "agent-mcp",
)

INACTIVE_READINESS_STATES: frozenset[str] = frozenset({
    "not-configured",
    "disabled",
    "optional-absent",
    "configuration-empty",
})

BENIGN_READINESS_STATES: frozenset[str] = frozenset({"ready"}) | INACTIVE_READINESS_STATES

INSTALL_ROOTS: tuple[str, ...] = (
    ".worktree-manager",
    ".agent-worktrees",
    ".agent-bridge",
    ".agent-dispatch",
    ".agent-vault",
    ".agent-mcp",
    ".agent-ssh",
    ".agent-logger",
    ".agent-machines",
    ".agent-codespaces",
    ".agent-containers",
    ".agent-pull-requests",
)

# Role-based drift exemptions (never arbitrary path substrings).
_EXEMPT_EXECUTABLES: frozenset[str] = frozenset({
    "copilot",
    "copilot.exe",
    "tmux",
    "psmux",
    "psmux.exe",
    "pane-wrapper.sh",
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
_PROJECT_KEY_RE = re.compile(r"^  ([A-Za-z0-9][A-Za-z0-9._-]*):\s*(?:#.*)?$")
TRACEBACK_MARKERS: tuple[str, ...] = (
    "Traceback (most recent call last):",
    "ModuleNotFoundError:",
    "ImportError:",
    "SyntaxError:",
    "AttributeError:",
    "Unhandled exception",
)
_NO_MUX_SERVER_MARKERS: tuple[str, ...] = (
    "no server running",
    "failed to connect to server",
    "error connecting to",
    "no such file or directory",
    "no sessions",
    "can't find server",
)
_OVERRIDE_FILE = "promoted-footprint-override.json"
_OVERRIDE_ENV = "COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT"


@dataclass
class CheckResult:
    name: str
    status: str  # "pass" | "warn" | "fail" | "skip"
    duration_seconds: float
    summary: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "duration_seconds": round(self.duration_seconds, 3),
            "summary": self.summary,
            "details": self.details,
        }


def home_dir(env: Mapping[str, str]) -> Path:
    raw = env.get("HOME") or env.get("USERPROFILE")
    return Path(raw) if raw else Path.home()


def remaining_budget(deadline: float, *, cap: float, reserve: float = 0.0) -> float | None:
    """Return bounded remaining seconds until ``deadline - reserve``, or ``None`` if expired."""
    left = deadline - time.monotonic() - reserve
    if left <= 0.0:
        return None
    return min(cap, left)


def run_cmd(
    argv: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float = 20.0,
    stdin_text: str | None = None,
) -> tuple[int | None, str, str, str | None]:
    """Run a command fail-closed with UTF-8 replacement decoding."""
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": max(0.5, timeout),
    }
    if stdin_text is None:
        kwargs["stdin"] = subprocess.DEVNULL
    else:
        kwargs["input"] = stdin_text
    if cwd is not None:
        kwargs["cwd"] = str(cwd)
    if env is not None:
        kwargs["env"] = dict(env)
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(list(argv), check=False, **kwargs)
        return proc.returncode, proc.stdout or "", proc.stderr or "", None
    except subprocess.TimeoutExpired:
        return None, "", "", f"timed out after {timeout:.1f}s"
    except OSError as exc:
        return None, "", "", f"launch failed: {exc}"


def extract_json(text: str) -> Any:
    """Parse JSON from stdout, tolerating leading non-JSON warning/banner lines."""
    stripped = text.strip()
    if not stripped:
        return None
    try:
        return json.loads(stripped)
    except ValueError:
        pass
    for idx, ch in enumerate(stripped):
        if ch in "{[":
            try:
                return json.loads(stripped[idx:])
            except ValueError:
                continue
    return None


def discover_default_project(home: Path) -> str | None:
    """Read the first registered project key from ``~/.agent-worktrees/projects.yaml``."""
    projects_file = home / ".agent-worktrees" / "projects.yaml"
    if not projects_file.is_file():
        return None
    try:
        lines = projects_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    in_projects = False
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not line.startswith((" ", "\t")):
            in_projects = stripped.startswith("projects:")
            continue
        if in_projects:
            match = _PROJECT_KEY_RE.match(line)
            if match:
                return match.group(1)
    return None


def resolve_anchor(
    env: Mapping[str, str],
    project: str | None,
    *,
    deadline: float | None = None,
) -> Path | None:
    if not project:
        return None
    aw = shutil.which("agent-worktrees", path=env.get("PATH"))
    if aw:
        budget = 15.0 if deadline is None else remaining_budget(deadline, cap=15.0)
        if budget is not None:
            rc, out, _err, err_msg = run_cmd([aw, "repos", "find", project], env=env, timeout=budget)
            if err_msg is None and rc == 0:
                for line in out.splitlines():
                    candidate = Path(line.strip())
                    if candidate.is_dir():
                        return candidate
    fallback = home_dir(env) / "src" / project
    return fallback if fallback.is_dir() else None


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
) -> CheckResult:
    t0 = time.monotonic()
    if remaining_budget(deadline, cap=1.0) is None:
        return CheckResult("aliases_and_contexts", "fail", time.monotonic() - t0, "budget exceeded")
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
                doc_json = extract_json(out)
                if isinstance(doc_json, dict):
                    for prereq in doc_json.get("prerequisites", []):
                        if (
                            isinstance(prereq, dict)
                            and not prereq.get("optional", False)
                            and not prereq.get("satisfied", True)
                        ):
                            doctor_issues.append(f"unsatisfied prerequisite: {prereq.get('name')}")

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
        if Path(tok).name.lower() in {"pane-wrapper.sh", "runtime_smoke_test.py", "session-host"}:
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


def check_services_and_convergence(
    *,
    env: Mapping[str, str],
    drift_grace_seconds: float,
    deadline: float,
) -> CheckResult:
    t0 = time.monotonic()
    if remaining_budget(deadline, cap=1.0) is None:
        return CheckResult("services_and_convergence", "fail", time.monotonic() - t0, "budget exceeded")
    home = home_dir(env)
    readiness: dict[str, Any] = {}
    unready: list[str] = []
    for cmd in READINESS_COMMANDS:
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
    if os.name != "nt" and shutil.which("systemctl", path=env.get("PATH")):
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
                if err_a is not None or rc_a != 0 or out_a.strip() != "active":
                    inactive_enabled.append(f"{unit}({out_a.strip() or err_a or 'inactive'})")

    processes, proc_err = _list_processes(env, deadline=deadline)
    stale: list[dict[str, Any]] = []
    exempted: list[dict[str, Any]] = []
    if processes is not None:
        stale, exempted = detect_version_drift(
            home=home, processes=processes, grace_seconds=drift_grace_seconds,
        )

    issues: list[str] = []
    if unready:
        issues.append(f"unready runtimes: {', '.join(unready)}")
    if inactive_enabled:
        issues.append(f"enabled systemd units not active: {', '.join(inactive_enabled)}")
    if proc_err is not None:
        issues.append(f"process census unavailable: {proc_err}")
    elif stale:
        issues.append(f"{len(stale)} stale non-exempt daemon(s) past {int(drift_grace_seconds)}s grace")

    status = "fail" if issues else "pass"
    summary = (
        f"{len(readiness)} runtime(s) ready, 0 stale daemons ({len(exempted)} drift-spanning exempt)"
        if not issues
        else "; ".join(issues)
    )
    return CheckResult(
        name="services_and_convergence",
        status=status,
        duration_seconds=time.monotonic() - t0,
        summary=summary,
        details={
            "readiness": readiness,
            "inactive_enabled_units": inactive_enabled,
            "process_census_error": proc_err,
            "stale_processes": stale,
            "exempt_drift_processes": exempted,
        },
    )


def check_vault_continuity(*, env: Mapping[str, str], deadline: float) -> CheckResult:
    t0 = time.monotonic()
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
) -> CheckResult:
    t0 = time.monotonic()
    if remaining_budget(deadline, cap=1.0) is None:
        return CheckResult("dispatch_and_handoff", "fail", time.monotonic() - t0, "budget exceeded")
    details: dict[str, Any] = {}
    failures: list[str] = []
    warnings: list[str] = []
    anchor = resolve_anchor(env, project, deadline=deadline)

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

    if failures:
        status = "fail"
        summary = "; ".join(failures + warnings)
    elif warnings:
        status = "warn"
        summary = "; ".join(warnings)
    else:
        status = "pass"
        checked = details.get("handoffs_check", {}).get("checked", 0)
        summary = f"dispatch healthy (0 held_gone), handoffs-check clean ({checked} checked)"
    return CheckResult("dispatch_and_handoff", status, time.monotonic() - t0, summary, details)


def list_local_wt_mux_sessions(
    env: Mapping[str, str],
    *,
    deadline: float | None = None,
) -> tuple[list[str] | None, str | None]:
    """Return ``(wt_sessions, error)`` distinguishing no-server from mux query failures."""
    mux = shutil.which("psmux" if os.name == "nt" else "tmux", path=env.get("PATH"))
    if not mux:
        return [], None
    budget = 8.0 if deadline is None else remaining_budget(deadline, cap=8.0)
    if budget is None:
        return None, "budget exceeded before mux session inspection"
    rc, out, err, err_msg = run_cmd([mux, "list-sessions", "-F", "#{session_name}"], env=env, timeout=budget)
    if err_msg is not None:
        return None, f"mux list-sessions failed: {err_msg}"
    if rc == 0:
        return [line.strip() for line in out.splitlines() if line.strip().startswith("wt-")], None
    combined = f"{err}\n{out}".lower()
    if any(marker in combined for marker in _NO_MUX_SERVER_MARKERS):
        return [], None
    return None, f"mux list-sessions exited rc={rc}: {(err or out).strip()[:160]}"


def check_bridge_and_live_sessions(
    *,
    env: Mapping[str, str],
    project: str | None = None,
    deadline: float,
) -> CheckResult:
    t0 = time.monotonic()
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
        issues.append(f"mux session inspection failed: {mux_err}")
    elif local_wt_mux and len(live_bridges) == 0:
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
