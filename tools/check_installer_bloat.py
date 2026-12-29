#!/usr/bin/env python3
"""Audit and enforce shrink-only installer bloat and update performance budgets.

Defends against structural overhead that slows suite updates beyond the 5-minute
(300 s) upper bound:
  1. Static ``APPLICATION_RESOURCES`` file/byte growth and duplicate embedded
     ``.py`` modules inside packaged application trees.
  2. Duplicated ``plugins/*/scripts/*.py`` vendoring across runtime plugins.
  3. Cold subprocess call sites in ``runtime_preflight`` (``update_runtime_plan.py``).
  4. Optional ``--timings-ledger`` validation of ``update-phase-timings/v1`` JSON
     artifacts against wall-time (<= 300 s full suite) and log-liveness (<= 30 s)
     ceilings.

Usage:
  python tools/check_installer_bloat.py                  # CI gate (ratchet)
  python tools/check_installer_bloat.py --audit          # human summary table
  python tools/check_installer_bloat.py --json           # machine-readable report
  python tools/check_installer_bloat.py --strict-target  # fail against targets
  python tools/check_installer_bloat.py --refresh-baseline  # tighten only
  python tools/check_installer_bloat.py --timings-ledger timings.json
"""
from __future__ import annotations

import argparse
import ast
from collections import Counter
from collections.abc import Mapping, Sequence
import re
import importlib
import json
import math
from pathlib import Path
import sys
from typing import Any

REPO = Path(__file__).resolve().parent.parent
BASELINE_PATH = REPO / "tools" / "installer-performance-budget.json"
SCHEMA = "copilot-extensions.installer-performance-budget/v1"
TIMINGS_SCHEMA = "copilot-extensions.update-phase-timings/v1"

_IGNORED_DUP_NAMES = frozenset({"__init__.py", "setup.py"})
_SUBPROCESS_ATTRS = frozenset({
    "run", "Popen", "call", "check_output", "check_call", "getoutput", "getstatusoutput",
})
_RESOURCE_SUFFIXES = frozenset({
    ".py", ".ps1", ".sh", ".cmd", ".conf", ".pyz", ".json", ".yaml", ".awk", ".cs", ".mjs",
})
_TEXT_NORMALIZED_SUFFIXES = frozenset({
    ".py", ".ps1", ".sh", ".cmd", ".conf", ".json", ".yaml", ".awk", ".cs", ".mjs", ".txt", ".md",
})


def _normalized_byte_size(path: Path) -> int:
    """Return LF-normalized byte size for text files so Windows CRLF checkouts match Linux CI."""
    if path.suffix.lower() in _TEXT_NORMALIZED_SUFFIXES:
        return len(path.read_bytes().replace(b"\r\n", b"\n"))
    return path.stat().st_size

APP_PROJECT_DIRS: dict[str, str] = {
    "worktree_manager": "worktree-manager",
    "agent_worktrees": "plugins/agent-worktrees",
    "agent_remote_driver_app": "plugins/agent-remote-driver",
}

APP_METRICS = ("files", "py_files", "bytes", "duplicate_py_names", "max_duplicate_copies")
SCRIPT_METRICS = (
    "total_scripts_py_files",
    "total_scripts_bytes",
    "max_plugin_scripts_py_files",
    "vendored_installer_engine_copies",
)
PREFLIGHT_METRICS = ("subprocess_call_sites", "no_bytecode_flag_sites")
IO_METRICS = ("closed_wheel_freeze_hash_passes", "closed_wheel_include_generated")
DEADLINE_METRICS = ("wheel_deadline_clamps_child_timeout",)

DEFAULT_TARGETS: dict[str, dict[str, int]] = {
    "application_resources": {
        "files": 120,
        "py_files": 80,
        "bytes": 1_500_000,
        "duplicate_py_names": 0,
        "max_duplicate_copies": 1,
    },
    "plugin_scripts": {
        "total_scripts_py_files": 150,
        "total_scripts_bytes": 2_000_000,
        "max_plugin_scripts_py_files": 30,
        "vendored_installer_engine_copies": 1,
    },
    "preflight": {
        "subprocess_call_sites": 0,
        "no_bytecode_flag_sites": 0,
    },
    "io": {
        "closed_wheel_freeze_hash_passes": 2,
        "closed_wheel_include_generated": 0,
    },
    "deadline": {
        "wheel_deadline_clamps_child_timeout": 0,
    },
    "timings_s": {
        "max_log_silence_s": 30,
        "noop_update_total_s": 15,
        "incremental_update_total_s": 60,
        "full_suite_update_total_s": 300,
    },
}


def _load_standalone_resource_declarations(
    repo: Path,
) -> tuple[
    dict[str, tuple[str, ...]],
    dict[str, tuple[str, ...]],
    dict[str, tuple[tuple[str, str, tuple[str, ...]], ...]],
]:
    standalone = repo / "libs" / "versioned-runtime" / "standalone_build.py"
    if not standalone.is_file():
        return {}, {}, {}
    tree = ast.parse(standalone.read_text(encoding="utf-8"))
    resources: dict[str, tuple[str, ...]] = {}
    metadata: dict[str, tuple[str, ...]] = {}
    fallbacks: dict[str, tuple[tuple[str, str, tuple[str, ...]], ...]] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if not isinstance(target, ast.Name):
                continue
            if target.id == "APPLICATION_RESOURCES":
                raw = ast.literal_eval(node.value)
                if not isinstance(raw, dict):
                    raise ValueError("APPLICATION_RESOURCES must be a dict")
                for key, pats in raw.items():
                    if isinstance(key, str) and isinstance(pats, (tuple, list)):
                        resources[key] = tuple(str(p) for p in pats)
            elif target.id == "APPLICATION_METADATA_RESOURCES":
                raw = ast.literal_eval(node.value)
                if not isinstance(raw, dict):
                    raise ValueError("APPLICATION_METADATA_RESOURCES must be a dict")
                for key, pats in raw.items():
                    if isinstance(key, str) and isinstance(pats, (tuple, list)):
                        metadata[key] = tuple(str(p) for p in pats)
            elif target.id == "APPLICATION_SOURCE_FALLBACKS":
                raw = ast.literal_eval(node.value)
                if not isinstance(raw, dict):
                    raise ValueError("APPLICATION_SOURCE_FALLBACKS must be a dict")
                for key, entries in raw.items():
                    if isinstance(key, str) and isinstance(entries, (tuple, list)):
                        parsed: list[tuple[str, str, tuple[str, ...]]] = []
                        for entry in entries:
                            if isinstance(entry, (tuple, list)) and len(entry) == 3:
                                dest, rel, names = entry
                                parsed.append((str(dest), str(rel), tuple(str(n) for n in names)))
                        fallbacks[key] = tuple(parsed)
    return resources, metadata, fallbacks


def _materialized_file_projection(repo: Path) -> dict[Path, Path]:
    """Read-only map of derived destination path -> canonical source path."""
    canonical_dir = repo / "libs" / "installer-engine"
    if not canonical_dir.is_dir():
        return {}
    tools_dir = str(Path(__file__).resolve().parent)
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    mie = importlib.import_module("materialize_installer_engine")

    pairs: Any = mie.derived_file_pairs(repo, repo)
    projection: dict[Path, Path] = {}
    for item in pairs:
        if isinstance(item, tuple) and len(item) == 2:
            src, dest = item
            if isinstance(src, Path) and isinstance(dest, Path) and src.is_file():
                projection[dest.resolve()] = src
    return projection


def _packaged_assets_projection(repo: Path) -> dict[Path, Path]:
    """Read-only map of packaged-assets.json destinations -> canonical source paths."""
    projection: dict[Path, Path] = {}
    for rel_dir in APP_PROJECT_DIRS.values():
        project_dir = (repo / rel_dir).resolve()
        manifest = project_dir / "packaged-assets.json"
        if not manifest.is_file():
            continue
        data = json.loads(manifest.read_text(encoding="utf-8"))
        groups = data.get("groups") if isinstance(data, dict) else None
        if not isinstance(groups, list):
            continue
        for group in groups:
            if not isinstance(group, dict):
                continue
            canon_dir = group.get("canonicalDir")
            payload_dir = group.get("payloadDir")
            files = group.get("files")
            if not (
                isinstance(canon_dir, str)
                and isinstance(payload_dir, str)
                and isinstance(files, list)
            ):
                continue
            for name in files:
                if not isinstance(name, str):
                    continue
                src = (repo / canon_dir / name).resolve()
                dest = (project_dir / payload_dir / name).resolve()
                if src.is_file():
                    projection[dest] = src
    return projection


def _matches_any_glob(rel_posix: str, patterns: Sequence[str]) -> bool:
    for pattern in patterns:
        parts = pattern.split("/**/")
        rendered = "(?:/|/.+/)".join(
            re.escape(part).replace(r"\*\*", ".*").replace(r"\*", "[^/]*")
            for part in parts
        )
        if re.fullmatch(rendered, rel_posix):
            return True
    return False


def _audit_application_resources(
    repo: Path, materialized: Mapping[Path, Path] | None = None,
) -> dict[str, dict[str, int]]:
    patterns_by_pkg, meta_by_pkg, fallbacks_by_pkg = _load_standalone_resource_declarations(repo)
    base_proj = materialized if materialized is not None else _materialized_file_projection(repo)
    proj = {**base_proj, **_packaged_assets_projection(repo)}
    audited: dict[str, dict[str, int]] = {}
    for pkg, rel_dir in sorted(APP_PROJECT_DIRS.items()):
        project_dir = (repo / rel_dir).resolve()
        if not project_dir.is_dir():
            continue
        res_patterns = patterns_by_pkg.get(pkg, ())
        meta_patterns = meta_by_pkg.get(pkg, ())
        selected: dict[str, Path] = {}
        for pattern in res_patterns:
            for path in project_dir.glob(pattern):
                if (
                    path.is_file()
                    and "__pycache__" not in path.parts
                    and path.suffix in _RESOURCE_SUFFIXES
                ):
                    rel = path.relative_to(project_dir).as_posix()
                    selected[rel] = proj.get(path.resolve(), path)
        for pattern in meta_patterns:
            for path in project_dir.glob(pattern):
                if path.is_file() and "__pycache__" not in path.parts:
                    rel = path.relative_to(project_dir).as_posix()
                    selected[rel] = proj.get(path.resolve(), path)
        for dest, src in proj.items():
            if not dest.is_relative_to(project_dir):
                continue
            rel = dest.relative_to(project_dir).as_posix()
            if "__pycache__" in dest.parts:
                continue
            if (
                (dest.suffix in _RESOURCE_SUFFIXES and _matches_any_glob(rel, res_patterns))
                or _matches_any_glob(rel, meta_patterns)
            ):
                selected[rel] = src
        if selected:
            for dest_prefix, rel_src, fallback_names in fallbacks_by_pkg.get(pkg, ()):
                for name in fallback_names:
                    key = f"{dest_prefix}/{name}"
                    candidate = project_dir / rel_src / name
                    if key not in selected and candidate.is_file():
                        selected[key] = proj.get(candidate.resolve(), candidate)
        else:
            included = project_dir / "src" / pkg / "_runtime_assets"
            if included.is_dir():
                for path in included.rglob("*"):
                    if path.is_file() and "__pycache__" not in path.parts:
                        rel = path.relative_to(included).as_posix()
                        selected[rel] = proj.get(path.resolve(), path)
        matched = [selected[k] for k in sorted(selected)]
        py_files = [path for path in matched if path.suffix == ".py"]
        py_name_counts = Counter(
            path.name for path in py_files if path.name not in _IGNORED_DUP_NAMES
        )
        dup_names = sum(1 for count in py_name_counts.values() if count > 1)
        max_copies = max(py_name_counts.values(), default=0)
        audited[pkg] = {
            "files": len(matched),
            "py_files": len(py_files),
            "bytes": sum(_normalized_byte_size(path) for path in matched),
            "duplicate_py_names": dup_names,
            "max_duplicate_copies": max_copies,
        }
    return audited


def _audit_plugin_scripts(
    repo: Path, materialized: Mapping[Path, Path] | None = None,
) -> dict[str, int]:
    plugins_dir = repo / "plugins"
    if not plugins_dir.is_dir():
        return {metric: 0 for metric in SCRIPT_METRICS}
    proj = materialized if materialized is not None else _materialized_file_projection(repo)
    total_files = 0
    total_bytes = 0
    max_plugin_files = 0
    engine_copies = 0
    for plugin in sorted(p for p in plugins_dir.iterdir() if p.is_dir()):
        if not (plugin / "pyproject.toml").is_file():
            continue
        scripts_dir = (plugin / "scripts").resolve()
        selected: dict[str, Path] = {}
        if scripts_dir.is_dir():
            for path in scripts_dir.rglob("*.py"):
                if path.is_file() and "__pycache__" not in path.parts:
                    rel = path.relative_to(scripts_dir).as_posix()
                    selected[rel] = proj.get(path.resolve(), path)
        for dest, src in proj.items():
            if (
                dest.suffix == ".py"
                and "__pycache__" not in dest.parts
                and dest.is_relative_to(scripts_dir)
            ):
                rel = dest.relative_to(scripts_dir).as_posix()
                selected[rel] = src
        py_files = [selected[k] for k in sorted(selected)]
        count = len(py_files)
        total_files += count
        total_bytes += sum(_normalized_byte_size(path) for path in py_files)
        if count > max_plugin_files:
            max_plugin_files = count
        engine_copies += sum(1 for path in py_files if path.name == "installer_engine.py")
    return {
        "total_scripts_py_files": total_files,
        "total_scripts_bytes": total_bytes,
        "max_plugin_scripts_py_files": max_plugin_files,
        "vendored_installer_engine_copies": engine_copies,
    }


def _call_contains_flag(node: ast.Call, flag: str) -> bool:
    for arg in (*node.args, *(kw.value for kw in node.keywords)):
        for sub in ast.walk(arg):
            if isinstance(sub, ast.Constant) and sub.value == flag:
                return True
    return False


def _audit_preflight(repo: Path) -> dict[str, int]:
    pkg_dir = repo / "plugins" / "agent-worktrees" / "src" / "agent_worktrees"
    plan_files = (
        pkg_dir / "update_runtime_plan.py",
        pkg_dir / "_preflight_inprocess.py",
    )
    sites = 0
    no_bytecode_sites = 0
    for plan_file in plan_files:
        if not plan_file.is_file():
            continue
        tree = ast.parse(plan_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in _SUBPROCESS_ATTRS
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "subprocess"
            ):
                sites += 1
                if _call_contains_flag(node, "-B"):
                    no_bytecode_sites += 1
    return {
        "subprocess_call_sites": sites,
        "no_bytecode_flag_sites": no_bytecode_sites,
    }


def audit_repo(repo: Path = REPO) -> dict[str, Any]:
    """Compute current static installer bloat and preflight spawn metrics."""
    materialized = _materialized_file_projection(repo)
    return {
        "application_resources": _audit_application_resources(repo, materialized),
        "plugin_scripts": _audit_plugin_scripts(repo, materialized),
        "preflight": _audit_preflight(repo),
    }


def _int_section(mapping: Mapping[str, Any], key: str) -> dict[str, int]:
    raw = mapping.get(key)
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if isinstance(k, str) and type(v) is int}


def _nested_int_section(mapping: Mapping[str, Any], key: str) -> dict[str, dict[str, int]]:
    raw = mapping.get(key)
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, int]] = {}
    for name, inner in raw.items():
        if isinstance(name, str) and isinstance(inner, dict):
            out[name] = {k: v for k, v in inner.items() if isinstance(k, str) and type(v) is int}
    return out


def _effective_targets(config: Mapping[str, Any]) -> dict[str, dict[str, int]]:
    targets = {section: dict(values) for section, values in DEFAULT_TARGETS.items()}
    raw = config.get("targets")
    if isinstance(raw, dict):
        for section, defaults in targets.items():
            overrides = _int_section(raw, section)
            defaults.update(overrides)
    return targets


def check_budget(
    audit: Mapping[str, Any],
    config: Mapping[str, Any],
    *,
    strict_target: bool = False,
) -> list[str]:
    """Return violations where audited metrics exceed their target or shrink-only baseline."""
    errors: list[str] = []
    targets = _effective_targets(config)
    raw_baselines = config.get("baselines")
    baselines = raw_baselines if isinstance(raw_baselines, dict) else {}

    app_targets = targets["application_resources"]
    app_baselines = _nested_int_section(baselines, "application_resources")
    audited_apps = _nested_int_section(audit, "application_resources")
    for pkg, metrics in sorted(audited_apps.items()):
        pkg_base = app_baselines.get(pkg, {})
        for metric in APP_METRICS:
            actual = metrics.get(metric, 0)
            target = app_targets[metric]
            ceiling = target if strict_target else pkg_base.get(metric, target)
            if actual > ceiling:
                kind = "target" if (strict_target or metric not in pkg_base) else "baseline"
                errors.append(
                    f"application_resources.{pkg}.{metric}={actual:,} exceeds {kind} {ceiling:,} "
                    f"(target {target:,})"
                )

    script_targets = targets["plugin_scripts"]
    script_baselines = _int_section(baselines, "plugin_scripts")
    audited_scripts = _int_section(audit, "plugin_scripts")
    for metric in SCRIPT_METRICS:
        actual = audited_scripts.get(metric, 0)
        target = script_targets[metric]
        ceiling = target if strict_target else script_baselines.get(metric, target)
        if actual > ceiling:
            kind = "target" if (strict_target or metric not in script_baselines) else "baseline"
            errors.append(
                f"plugin_scripts.{metric}={actual:,} exceeds {kind} {ceiling:,} "
                f"(target {target:,})"
            )

    preflight_targets = targets["preflight"]
    preflight_baselines = _int_section(baselines, "preflight")
    audited_preflight = _int_section(audit, "preflight")
    for metric in PREFLIGHT_METRICS:
        actual = audited_preflight.get(metric, 0)
        target = preflight_targets[metric]
        ceiling = target if strict_target else preflight_baselines.get(metric, target)
        if actual > ceiling:
            kind = "target" if (strict_target or metric not in preflight_baselines) else "baseline"
            errors.append(
                f"preflight.{metric}={actual:,} exceeds {kind} {ceiling:,} "
                f"(target {target:,})"
            )

    return errors


def check_timings_ledger(
    ledger: Mapping[str, Any],
    config: Mapping[str, Any],
) -> list[str]:
    """Validate an ``update-phase-timings/v1`` ledger against wall-time & liveness ceilings."""
    errors: list[str] = []
    if ledger.get("schema") != TIMINGS_SCHEMA:
        errors.append(f"timings ledger schema must be {TIMINGS_SCHEMA!r}")
        return errors
    targets = _effective_targets(config)["timings_s"]
    mode = ledger.get("update_kind", "full_suite")
    mode_key_map = {
        "noop": "noop_update_total_s",
        "incremental": "incremental_update_total_s",
        "full_suite": "full_suite_update_total_s",
    }
    if not isinstance(mode, str) or mode not in mode_key_map:
        errors.append(f"timings ledger has invalid update_kind: {mode!r}")
        return errors
    total_s = ledger.get("total_s")
    if (
        not isinstance(total_s, (int, float))
        or isinstance(total_s, bool)
        or not math.isfinite(total_s)
        or total_s < 0
    ):
        errors.append("timings ledger missing valid finite non-negative total_s")
    else:
        limit = targets[mode_key_map[mode]]
        if total_s > limit:
            errors.append(
                f"timings ledger total_s={total_s:.2f}s exceeds {mode} ceiling {limit}s"
            )
    silence_s = ledger.get("max_log_silence_s")
    if (
        not isinstance(silence_s, (int, float))
        or isinstance(silence_s, bool)
        or not math.isfinite(silence_s)
        or silence_s < 0
    ):
        errors.append("timings ledger missing valid finite non-negative max_log_silence_s")
    else:
        silence_limit = targets["max_log_silence_s"]
        if silence_s > silence_limit:
            errors.append(
                f"timings ledger max_log_silence_s={silence_s:.2f}s exceeds ceiling {silence_limit}s"
            )
    if ledger.get("missing_diagnostics") is not False:
        errors.append("timings ledger requires missing_diagnostics to be exactly false")
    return errors


def build_refreshed_config(
    audit: Mapping[str, Any],
    existing: Mapping[str, Any] | None = None,
    *,
    initialize: bool = False,
) -> dict[str, Any]:
    """Return a budget config with shrink-only baselines (never raises ceilings)."""
    base_cfg: Mapping[str, Any] = existing if existing is not None else {}
    targets = _effective_targets(base_cfg)
    raw_old = base_cfg.get("baselines")
    old_baselines = raw_old if isinstance(raw_old, dict) else {}

    old_apps = _nested_int_section(old_baselines, "application_resources")
    new_apps: dict[str, dict[str, int]] = {}
    for pkg, metrics in sorted(_nested_int_section(audit, "application_resources").items()):
        pkg_out: dict[str, int] = {}
        for metric in APP_METRICS:
            actual = metrics.get(metric, 0)
            target = targets["application_resources"][metric]
            if initialize:
                if actual > target:
                    pkg_out[metric] = actual
            elif pkg in old_apps and metric in old_apps[pkg]:
                tightened = min(old_apps[pkg][metric], actual)
                if tightened > target:
                    pkg_out[metric] = tightened
        if pkg_out:
            new_apps[pkg] = pkg_out

    def _tighten_flat(
        section: str, keys: Sequence[str], audited: Mapping[str, int],
    ) -> dict[str, int]:
        old_sec = _int_section(old_baselines, section)
        out: dict[str, int] = {}
        for metric in keys:
            actual = audited.get(metric, 0)
            target = targets[section][metric]
            if initialize:
                if actual > target:
                    out[metric] = actual
            elif metric in old_sec:
                tightened = min(old_sec[metric], actual)
                if tightened > target:
                    out[metric] = tightened
        return out

    new_scripts = _tighten_flat(
        "plugin_scripts", SCRIPT_METRICS, _int_section(audit, "plugin_scripts"),
    )
    new_preflight = _tighten_flat(
        "preflight", PREFLIGHT_METRICS, _int_section(audit, "preflight"),
    )

    baselines_out: dict[str, Any] = {}
    if new_apps:
        baselines_out["application_resources"] = new_apps
    if new_scripts:
        baselines_out["plugin_scripts"] = new_scripts
    if new_preflight:
        baselines_out["preflight"] = new_preflight
    for preserved_section, keys in (("io", IO_METRICS), ("deadline", DEADLINE_METRICS)):
        existing_sec = _int_section(old_baselines, preserved_section)
        kept = {
            k: existing_sec[k]
            for k in keys
            if k in existing_sec and existing_sec[k] > targets[preserved_section][k]
        }
        if kept:
            baselines_out[preserved_section] = kept

    return {
        "schema": SCHEMA,
        "targets": targets,
        "baselines": baselines_out,
    }


def load_config(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"schema": SCHEMA, "targets": DEFAULT_TARGETS, "baselines": {}}
    loaded = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError(f"budget config must be a JSON object: {path}")
    return loaded


def check_repo(repo: Path = REPO, *, baseline_path: Path | None = None) -> list[str]:
    """Entry point invoked by ``tools/check-install-contract.py``."""
    bpath = baseline_path if baseline_path is not None else (repo / "tools" / "installer-performance-budget.json")
    try:
        config = load_config(bpath)
        audit = audit_repo(repo)
    except (OSError, ValueError, SyntaxError) as exc:
        return [f"installer-performance-budget audit failed: {exc}"]
    return check_budget(audit, config)


def _format_audit(audit: Mapping[str, Any]) -> str:
    lines = ["Installer bloat & preflight audit:"]
    apps = _nested_int_section(audit, "application_resources")
    for pkg, m in sorted(apps.items()):
        lines.append(
            f"  app {pkg:<24} files={m['files']:<4} py={m['py_files']:<4} "
            f"bytes={m['bytes']:>10,} dup_names={m['duplicate_py_names']} "
            f"max_copies={m['max_duplicate_copies']}"
        )
    sc = _int_section(audit, "plugin_scripts")
    lines.append(
        f"  plugin_scripts               total_py={sc['total_scripts_py_files']} "
        f"bytes={sc['total_scripts_bytes']:,} max_plugin_py={sc['max_plugin_scripts_py_files']} "
        f"engine_copies={sc['vendored_installer_engine_copies']}"
    )
    pf = _int_section(audit, "preflight")
    lines.append(
        f"  preflight                    subprocess_call_sites={pf['subprocess_call_sites']} "
        f"no_bytecode_flag_sites={pf.get('no_bytecode_flag_sites', 0)}"
    )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=REPO)
    parser.add_argument("--baseline", type=Path, default=None)
    parser.add_argument("--audit", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--strict-target", action="store_true")
    parser.add_argument("--init-baseline", action="store_true")
    parser.add_argument("--refresh-baseline", action="store_true")
    parser.add_argument("--timings-ledger", type=Path, default=None)
    args = parser.parse_args(list(argv) if argv is not None else None)

    repo: Path = args.repo.resolve()
    bpath: Path = args.baseline if args.baseline is not None else (repo / "tools" / "installer-performance-budget.json")
    audit = audit_repo(repo)

    if args.init_baseline:
        if bpath.exists():
            print(f"Refusing to overwrite existing baseline: {bpath}", file=sys.stderr)
            return 1
        cfg = build_refreshed_config(audit, initialize=True)
        bpath.parent.mkdir(parents=True, exist_ok=True)
        bpath.write_text(json.dumps(cfg, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(f"Initialized baseline: {bpath}")
        return 0

    config = load_config(bpath)
    if args.refresh_baseline:
        refreshed = build_refreshed_config(audit, config)
        bpath.write_text(json.dumps(refreshed, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(f"Refreshed shrink-only baseline: {bpath}")
        return 0

    errors = check_budget(audit, config, strict_target=args.strict_target)
    if args.timings_ledger is not None:
        ledger = json.loads(args.timings_ledger.read_text(encoding="utf-8"))
        if not isinstance(ledger, dict):
            errors.append(f"timings ledger must be a JSON object: {args.timings_ledger}")
        else:
            errors.extend(check_timings_ledger(ledger, config))

    if args.json:
        print(json.dumps({"audit": audit, "errors": errors}, indent=2, sort_keys=True))
    elif args.audit or not errors:
        print(_format_audit(audit))

    if errors:
        print("Installer performance budget violations:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
