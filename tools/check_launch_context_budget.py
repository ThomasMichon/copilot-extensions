#!/usr/bin/env python3
"""Audit and enforce launch-time instruction context budgets across plugins.

Measures every plugin's always-on launch footprint (rules, model-invocable skill
descriptions with Copilot CLI's 90-char XML overhead, and custom sub-agent
descriptions) individually and in aggregate, and optionally gates a captured
``copilot-extensions.client-request-analysis`` wire snapshot against explicit
thresholds.

Usage:
  python tools/check_launch_context_budget.py                  # CI gate (ratchet)
  python tools/check_launch_context_budget.py --audit          # ranked per-plugin table
  python tools/check_launch_context_budget.py --json           # machine-readable report
  python tools/check_launch_context_budget.py --strict-target  # fail against aggressive targets
  python tools/check_launch_context_budget.py --refresh-baseline  # tighten baselines only
  python tools/check_launch_context_budget.py --wire-snapshot analysis.json --max-wire-bytes 80000
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
BASELINE_PATH = REPO / "tools" / "launch-context-budget.json"
SCHEMA = "copilot-extensions.launch-context-budget/v1"

SKILL_ENTRY_OVERHEAD = 90
COPILOT_SKILL_BUDGET = 15_000
METRICS = ("rules_bytes", "skills_formatted_chars", "agents_chars", "total_bytes")

DEFAULT_TARGETS: dict[str, dict[str, int]] = {
    "per_plugin": {
        "rules_bytes": 800,
        "skills_formatted_chars": 1_500,
        "agents_chars": 500,
        "total_bytes": 2_500,
    },
    "default_enabled": {
        "rules_bytes": 10_000,
        "skills_formatted_chars": 12_000,
        "agents_chars": 1_500,
        "total_bytes": 22_000,
    },
    "all_plugins": {
        "rules_bytes": 12_000,
        "skills_formatted_chars": 14_000,
        "agents_chars": 2_000,
        "total_bytes": 26_000,
    },
}

_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)(.*)\Z", re.DOTALL)
_KEY_RE = re.compile(r"^([A-Za-z0-9_-]+):[ \t]*(.*)$")


def _parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    clean = text.lstrip("\ufeff").replace("\r\n", "\n")
    match = _FRONTMATTER_RE.match(clean)
    if not match:
        return {}, clean
    fm_text, body = match.group(1), match.group(2)
    try:
        import yaml
    except ImportError:
        return _fallback_yaml(fm_text), body
    try:
        loaded = yaml.safe_load(fm_text)
    except yaml.YAMLError:
        return _fallback_yaml(fm_text), body
    return (loaded if isinstance(loaded, dict) else {}), body


def _fallback_yaml(fm_text: str) -> dict[str, Any]:
    data: dict[str, Any] = {}
    lines = fm_text.splitlines()
    idx = 0
    while idx < len(lines):
        m = _KEY_RE.match(lines[idx])
        if not m:
            idx += 1
            continue
        key, rest = m.group(1), m.group(2).strip()
        block = re.match(r"^([|>])([+-]?)[ \t]*(#.*)?$", rest)
        if block:
            style, chomp = block.group(1), block.group(2)
            idx += 1
            collected: list[str] = []
            indent: int | None = None
            while idx < len(lines):
                line = lines[idx]
                if not line.strip():
                    collected.append("")
                    idx += 1
                    continue
                cur = len(line) - len(line.lstrip())
                if indent is None:
                    indent = cur
                if cur < indent:
                    break
                collected.append(line[indent:])
                idx += 1
            while collected and collected[-1] == "":
                collected.pop()
            val = "\n".join(collected) if style == "|" else " ".join(
                part.strip() for part in collected if part.strip()
            )
            if chomp != "-":
                val += "\n"
            data[key] = val
            continue
        if rest in ("true", "false"):
            data[key] = rest == "true"
        elif len(rest) >= 2 and rest[0] == "'" and rest[-1] == "'":
            data[key] = rest[1:-1].replace("''", "'")
        elif len(rest) >= 2 and rest[0] == '"' and rest[-1] == '"':
            data[key] = rest[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        else:
            data[key] = rest
        idx += 1
    return data


def _declared_dirs(plugin_root: Path, manifest: dict[str, Any], key: str, default: str) -> list[Path]:
    raw = manifest.get(key)
    if not raw:
        return [plugin_root / default]
    if isinstance(raw, str):
        entries = [raw]
    elif isinstance(raw, dict):
        entries = [v for v in raw.values() if isinstance(v, str)]
    elif isinstance(raw, list):
        entries = [v for v in raw if isinstance(v, str)]
    else:
        return [plugin_root / default]
    return [plugin_root / entry for entry in entries]


def _marketplace_defaults(repo: Path) -> dict[str, bool]:
    path = repo / ".github" / "plugin" / "marketplace.json"
    if not path.is_file():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    out: dict[str, bool] = {}
    for entry in raw.get("plugins", []):
        if isinstance(entry, dict) and isinstance(entry.get("name"), str):
            out[entry["name"]] = entry.get("defaultEnabled", True) is not False
    return out


def audit_plugin(plugin_root: Path, marketplace_defaults: dict[str, bool]) -> dict[str, Any]:
    manifest = json.loads((plugin_root / "plugin.json").read_text(encoding="utf-8"))
    name = str(manifest.get("name") or plugin_root.name)
    default_enabled = marketplace_defaults.get(name, manifest.get("defaultEnabled", True) is not False)

    rules_bytes = 0
    rules_count = 0
    sg_rule_bytes = 0
    seen_rules: set[Path] = set()
    for rdir in _declared_dirs(plugin_root, manifest, "rules", "rules"):
        if not rdir.is_dir():
            continue
        for rule in sorted(rdir.glob("*.mdc")):
            resolved = rule.resolve()
            if resolved in seen_rules:
                continue
            seen_rules.add(resolved)
            fm, body = _parse_frontmatter(rule.read_text(encoding="utf-8", errors="replace"))
            if fm.get("alwaysApply") is not True:
                continue
            size = len(body.strip().encode("utf-8"))
            rules_bytes += size
            rules_count += 1
            if "session-guidance" in rule.name:
                sg_rule_bytes += size

    skills_raw_chars = 0
    skills_formatted_chars = 0
    skills_formatted_bytes = 0
    skills_count = 0
    seen_skills: set[Path] = set()
    for sdir in _declared_dirs(plugin_root, manifest, "skills", "skills"):
        if not sdir.is_dir():
            continue
        for skill in sorted(sdir.glob("*/SKILL.md")):
            resolved = skill.resolve()
            if resolved in seen_skills:
                continue
            seen_skills.add(resolved)
            fm, _ = _parse_frontmatter(skill.read_text(encoding="utf-8", errors="replace"))
            if fm.get("disable-model-invocation") is True:
                continue
            sname = str(fm.get("name") or skill.parent.name)
            sdesc = str(fm.get("description") or "").strip()
            raw_len = len(sname) + len(sdesc)
            skills_raw_chars += raw_len
            skills_formatted_chars += raw_len + SKILL_ENTRY_OVERHEAD
            skills_formatted_bytes += (
                len(sname.encode("utf-8")) + len(sdesc.encode("utf-8")) + SKILL_ENTRY_OVERHEAD
            )
            skills_count += 1

    agents_chars = 0
    agents_bytes = 0
    agents_count = 0
    seen_agents: set[Path] = set()
    for adir in _declared_dirs(plugin_root, manifest, "agents", "agents"):
        if not adir.is_dir():
            continue
        for agent in sorted(adir.glob("*.agent.md")):
            resolved = agent.resolve()
            if resolved in seen_agents:
                continue
            seen_agents.add(resolved)
            fm, _ = _parse_frontmatter(agent.read_text(encoding="utf-8", errors="replace"))
            aname = str(fm.get("name") or agent.stem.removesuffix(".agent"))
            adesc = str(fm.get("description") or "").strip()
            agents_chars += len(aname) + len(adesc)
            agents_bytes += len(aname.encode("utf-8")) + len(adesc.encode("utf-8"))
            agents_count += 1

    total_bytes = rules_bytes + skills_formatted_bytes + agents_bytes
    return {
        "name": name,
        "default_enabled": default_enabled,
        "rules_count": rules_count,
        "rules_bytes": rules_bytes,
        "session_guidance_rule_bytes": sg_rule_bytes,
        "skills_count": skills_count,
        "skills_raw_chars": skills_raw_chars,
        "skills_formatted_chars": skills_formatted_chars,
        "skills_formatted_bytes": skills_formatted_bytes,
        "agents_count": agents_count,
        "agents_chars": agents_chars,
        "agents_bytes": agents_bytes,
        "total_bytes": total_bytes,
    }


def _aggregate(rows: list[dict[str, Any]]) -> dict[str, int]:
    keys = (
        "rules_count", "rules_bytes", "session_guidance_rule_bytes",
        "skills_count", "skills_raw_chars", "skills_formatted_chars", "skills_formatted_bytes",
        "agents_count", "agents_chars", "agents_bytes", "total_bytes",
    )
    return {key: sum(int(row[key]) for row in rows) for key in keys}


def audit_repo(repo: Path = REPO) -> dict[str, Any]:
    plugins_dir = repo / "plugins"
    audit_errors: list[str] = []
    try:
        defaults = _marketplace_defaults(repo)
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
        defaults = {}
        audit_errors.append(f".github/plugin/marketplace.json: launch-context-budget audit failed: {exc}")
    rows: list[dict[str, Any]] = []
    for manifest in sorted(plugins_dir.glob("*/plugin.json")):
        try:
            rows.append(audit_plugin(manifest.parent, defaults))
        except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
            rel = manifest.relative_to(repo).as_posix()
            audit_errors.append(f"{rel}: launch-context-budget audit failed: {exc}")
    enabled_rows = [row for row in rows if row["default_enabled"]]
    return {
        "schema": SCHEMA,
        "plugins": {row["name"]: row for row in rows},
        "default_enabled": _aggregate(enabled_rows),
        "all_plugins": _aggregate(rows),
        "audit_errors": audit_errors,
    }


def load_config(baseline_path: Path = BASELINE_PATH) -> dict[str, Any]:
    if not baseline_path.is_file():
        return {"schema": SCHEMA, "targets": DEFAULT_TARGETS, "baselines": {}}
    raw = json.loads(baseline_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise TypeError(f"{baseline_path} must contain a JSON object")
    return raw


def check_budget(
    audit: dict[str, Any],
    config: dict[str, Any],
    *,
    strict_target: bool = False,
) -> list[str]:
    targets: dict[str, dict[str, int]] = config.get("targets", DEFAULT_TARGETS)
    baselines: dict[str, Any] = {} if strict_target else config.get("baselines", {})
    errors: list[str] = list(audit.get("audit_errors", []))

    per_target = targets.get("per_plugin", DEFAULT_TARGETS["per_plugin"])
    plugin_baselines: dict[str, dict[str, int]] = baselines.get("plugins", {})
    for name, row in sorted(audit["plugins"].items()):
        p_base = plugin_baselines.get(name, {})
        for metric in METRICS:
            actual = int(row[metric])
            target = int(per_target[metric])
            ceiling = target if strict_target else max(target, int(p_base.get(metric, target)))
            if actual > ceiling:
                kind = "target" if strict_target or metric not in p_base else "baseline"
                errors.append(
                    f"plugin {name} {metric}={actual:,} exceeds {kind} {ceiling:,} "
                    f"(target {target:,}, +{actual - ceiling:,})"
                )

    for scope in ("default_enabled", "all_plugins"):
        s_target = targets.get(scope, DEFAULT_TARGETS[scope])
        s_base: dict[str, int] = baselines.get(scope, {})
        for metric in METRICS:
            actual = int(audit[scope][metric])
            target = int(s_target[metric])
            ceiling = target if strict_target else max(target, int(s_base.get(metric, target)))
            if actual > ceiling:
                kind = "target" if strict_target or metric not in s_base else "baseline"
                errors.append(
                    f"{scope} {metric}={actual:,} exceeds {kind} {ceiling:,} "
                    f"(target {target:,}, +{actual - ceiling:,})"
                )
    return errors


def build_refreshed_config(
    audit: dict[str, Any],
    existing: dict[str, Any] | None = None,
    *,
    initialize: bool = False,
) -> dict[str, Any]:
    """Tighten baselines downward (or initialize them when missing). Never raises an existing ceiling."""
    targets = (existing or {}).get("targets", DEFAULT_TARGETS)
    old_baselines = (existing or {}).get("baselines", {})
    per_target = targets["per_plugin"]

    new_plugins: dict[str, dict[str, int]] = {}
    old_plugins: dict[str, dict[str, int]] = old_baselines.get("plugins", {})
    for name, row in sorted(audit["plugins"].items()):
        old_p = old_plugins.get(name, {})
        kept: dict[str, int] = {}
        for metric in METRICS:
            actual = int(row[metric])
            target = int(per_target[metric])
            if actual <= target:
                continue
            if initialize:
                kept[metric] = actual
            elif metric in old_p:
                kept[metric] = min(int(old_p[metric]), actual)
        if kept:
            new_plugins[name] = kept

    new_baselines: dict[str, Any] = {}
    for scope in ("default_enabled", "all_plugins"):
        s_target = targets[scope]
        old_s: dict[str, int] = old_baselines.get(scope, {})
        kept_s: dict[str, int] = {}
        for metric in METRICS:
            actual = int(audit[scope][metric])
            target = int(s_target[metric])
            if actual <= target:
                continue
            if initialize:
                kept_s[metric] = actual
            elif metric in old_s:
                kept_s[metric] = min(int(old_s[metric]), actual)
        if kept_s:
            new_baselines[scope] = kept_s
    new_baselines["plugins"] = new_plugins
    return {"schema": SCHEMA, "targets": targets, "baselines": new_baselines}


_INCOMPLETE_INVENTORY_WARNINGS = frozenset({
    "inventory_read_budget_exhausted",
    "inventory_byte_limit",
    "inventory_file_unreadable",
    "instruction_inventory_truncated",
    "plugin_discovery_failed",
    "plugin_source_unavailable",
})


def _nonneg_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def check_wire_snapshot(
    snapshot_path: Path,
    *,
    max_wire_bytes: int | None = None,
    max_message_text_bytes: int | None = None,
    max_system_bytes: int | None = None,
    forbid_session_guidance: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    """Gate a ``copilot-extensions.client-request-analysis`` JSON report."""
    report = json.loads(snapshot_path.read_text(encoding="utf-8"))
    if not isinstance(report, dict) or report.get("schema") != "copilot-extensions.client-request-analysis":
        raise ValueError(f"{snapshot_path} is not a copilot-extensions.client-request-analysis report")
    req = report.get("request", {})
    req_dict = req if isinstance(req, dict) else {}
    bp = report.get("builtin_prompt", {})
    bp_dict = bp if isinstance(bp, dict) else {}
    wire_bytes = _nonneg_int(req_dict.get("original_wire_utf8_bytes"))
    msg_bytes = _nonneg_int(req_dict.get("message_text_utf8_bytes"))
    sys_bytes = _nonneg_int(bp_dict.get("system_message_utf8_bytes"))
    inst = report.get("instruction_files", {})
    inst_dict = inst if isinstance(inst, dict) else {}
    present_paths = inst_dict.get("present_paths", [])
    sg_paths = [
        p for p in present_paths
        if isinstance(p, str) and "session-guidance.instructions.md" in p.replace("\\", "/")
    ]
    match_complete = isinstance(inst_dict.get("match_evidence"), dict) and (
        inst_dict["match_evidence"].get("complete") is True
    )
    inv_cov = report.get("inventory_coverage")
    session_inv_ok = (
        isinstance(inv_cov, dict)
        and inv_cov.get("session_instruction_inventory") == "selected_session"
    )
    warnings = report.get("warnings", [])
    blocking_warnings = sorted({
        str(w.get("kind") or w.get("code"))
        for w in (warnings if isinstance(warnings, list) else [])
        if isinstance(w, dict)
        and (w.get("kind") in _INCOMPLETE_INVENTORY_WARNINGS or w.get("code") in _INCOMPLETE_INVENTORY_WARNINGS)
    })
    summary = {
        "wire_bytes": wire_bytes,
        "message_text_bytes": msg_bytes,
        "system_message_bytes": sys_bytes,
        "session_guidance_paths": sg_paths,
        "match_evidence_complete": match_complete,
        "session_inventory_selected": session_inv_ok,
        "inventory_warnings": blocking_warnings,
    }
    errors: list[str] = []
    if max_wire_bytes is not None:
        if wire_bytes is None:
            errors.append("missing or invalid request.original_wire_utf8_bytes")
        elif wire_bytes > max_wire_bytes:
            errors.append(f"wire_bytes={wire_bytes:,} exceeds threshold {max_wire_bytes:,}")
    if max_message_text_bytes is not None:
        if msg_bytes is None:
            errors.append("missing or invalid request.message_text_utf8_bytes")
        elif msg_bytes > max_message_text_bytes:
            errors.append(f"message_text_bytes={msg_bytes:,} exceeds threshold {max_message_text_bytes:,}")
    if max_system_bytes is not None:
        if sys_bytes is None:
            errors.append("missing or invalid builtin_prompt.system_message_utf8_bytes")
        elif sys_bytes > max_system_bytes:
            errors.append(f"system_message_bytes={sys_bytes:,} exceeds threshold {max_system_bytes:,}")
    if forbid_session_guidance:
        if sg_paths:
            errors.append(f"session-guidance loaded on wire: {', '.join(sg_paths)}")
        elif not match_complete or not session_inv_ok or blocking_warnings:
            detail = f" (warnings: {', '.join(blocking_warnings)})" if blocking_warnings else ""
            errors.append(
                "cannot verify absence of session-guidance: requires "
                "instruction_files.match_evidence.complete=true, "
                "inventory_coverage.session_instruction_inventory='selected_session', "
                f"and no inventory read/truncation warnings{detail}"
            )
    return summary, errors


def format_audit_table(audit: dict[str, Any], targets: dict[str, dict[str, int]]) -> str:
    rows = sorted(audit["plugins"].values(), key=lambda r: int(r["total_bytes"]), reverse=True)
    lines = [
        f"{'plugin':30} {'en':2} {'rules':>9} {'sg_r':>6} {'skills(fmt)':>12} {'agents':>8} {'TOTAL':>8} {'vs_tgt':>8}",
    ]
    per_tgt = int(targets["per_plugin"]["total_bytes"])
    for r in rows:
        delta = int(r["total_bytes"]) - per_tgt
        delta_s = f"+{delta:,}" if delta > 0 else "OK"
        lines.append(
            f"{r['name']:30} {'Y' if r['default_enabled'] else 'N':2} "
            f"{r['rules_count']:2}({r['rules_bytes']:5}B) {r['session_guidance_rule_bytes']:5}B "
            f"{r['skills_count']:2}({r['skills_formatted_chars']:6}c) "
            f"{r['agents_count']:1}({r['agents_chars']:5}c) {r['total_bytes']:7}B {delta_s:>8}"
        )
    for scope in ("default_enabled", "all_plugins"):
        agg = audit[scope]
        tgt = int(targets[scope]["total_bytes"])
        delta = int(agg["total_bytes"]) - tgt
        lines.append(
            f"\n{scope:16} rules={agg['rules_bytes']:,}B (sg={agg['session_guidance_rule_bytes']:,}B) "
            f"skills_fmt={agg['skills_formatted_chars']:,}c ({agg['skills_count']}) "
            f"agents={agg['agents_chars']:,}c ({agg['agents_count']}) "
            f"TOTAL={agg['total_bytes']:,}B (~{agg['total_bytes'] // 4:,} tok, target={tgt:,}B, delta={delta:+,}B)"
        )
    return "\n".join(lines)


def check_repo(repo: Path = REPO, baseline_path: Path | None = None) -> list[str]:
    cfg_path = baseline_path or (repo / "tools" / "launch-context-budget.json")
    if not cfg_path.is_file():
        return []
    try:
        return check_budget(audit_repo(repo), load_config(cfg_path))
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
        return [f"launch-context-budget audit failed: {exc}"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=REPO)
    parser.add_argument("--baseline", type=Path, default=None)
    parser.add_argument("--audit", action="store_true", help="Print per-plugin footprint table")
    parser.add_argument("--json", action="store_true", help="Emit JSON audit report")
    parser.add_argument("--strict-target", action="store_true", help="Fail against aggressive targets")
    parser.add_argument("--refresh-baseline", action="store_true", help="Tighten baseline JSON downward")
    parser.add_argument("--init-baseline", action="store_true", help="Initialize baseline JSON from current repo")
    parser.add_argument("--wire-snapshot", type=Path, default=None, help="Gate a client-request-analysis JSON")
    parser.add_argument("--max-wire-bytes", type=int, default=None)
    parser.add_argument("--max-message-text-bytes", type=int, default=None)
    parser.add_argument("--max-system-bytes", type=int, default=None)
    parser.add_argument("--forbid-session-guidance", action="store_true")
    args = parser.parse_args(argv)

    if args.wire_snapshot is not None:
        summary, errors = check_wire_snapshot(
            args.wire_snapshot,
            max_wire_bytes=args.max_wire_bytes,
            max_message_text_bytes=args.max_message_text_bytes,
            max_system_bytes=args.max_system_bytes,
            forbid_session_guidance=args.forbid_session_guidance,
        )
        if args.json:
            print(json.dumps({"summary": summary, "errors": errors}, indent=2))
        else:
            for err in errors:
                print(f"ERROR {err}")
            print(
                f"wire-snapshot: wire={summary['wire_bytes']}B "
                f"messages={summary['message_text_bytes']}B "
                f"system={summary['system_message_bytes']}B "
                f"sg_files={len(summary['session_guidance_paths'])} errors={len(errors)}"
            )
        return 1 if errors else 0

    baseline_path = args.baseline or (args.repo / "tools" / "launch-context-budget.json")
    audit = audit_repo(args.repo)
    existing = load_config(baseline_path) if baseline_path.is_file() else None

    if args.init_baseline and baseline_path.is_file():
        print(
            f"ERROR {baseline_path} already exists; --init-baseline never overwrites an existing "
            "baseline (use --refresh-baseline to tighten ceilings).",
            file=sys.stderr,
        )
        return 1
    if args.init_baseline or args.refresh_baseline:
        if audit.get("audit_errors"):
            for err in audit["audit_errors"]:
                print(f"ERROR {err}", file=sys.stderr)
            print("ERROR refusing to write baseline while plugin audit errors exist.", file=sys.stderr)
            return 1
        refreshed = build_refreshed_config(audit, existing, initialize=args.init_baseline)
        baseline_path.write_text(json.dumps(refreshed, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(f"Updated {baseline_path}")
        return 0

    config = existing or {"schema": SCHEMA, "targets": DEFAULT_TARGETS, "baselines": {}}
    errors = check_budget(audit, config, strict_target=args.strict_target)
    if args.json:
        print(json.dumps({"audit": audit, "targets": config["targets"], "errors": errors}, indent=2))
        return 1 if errors else 0
    if args.audit:
        print(format_audit_table(audit, config["targets"]))
    for err in errors:
        print(f"ERROR {err}")
    de = audit["default_enabled"]
    tgt = config["targets"]["default_enabled"]["total_bytes"]
    print(
        f"launch-context-budget: {len(errors)} error(s); "
        f"default-enabled={de['total_bytes']:,}B (target={tgt:,}B, "
        f"rules={de['rules_bytes']:,}B, skills_fmt={de['skills_formatted_chars']:,}c, "
        f"agents={de['agents_chars']:,}c)."
    )
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
