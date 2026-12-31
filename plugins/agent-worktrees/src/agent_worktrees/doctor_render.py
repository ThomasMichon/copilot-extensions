"""Render helpers for ``agent-worktrees doctor``."""

from __future__ import annotations

from typing import Any


def _cutover_blocked(report: dict[str, object]) -> bool:
    if report.get("cutover_in_progress"):
        return True
    nested = report.get("before")
    return isinstance(nested, dict) and bool(nested.get("cutover_in_progress"))


def _census(report: dict[str, object]) -> dict[str, object]:
    # An apply report's fresh re-census can become uncertain even when the
    # pre-repair census was not; show the census that explains the refusal.
    after = report.get("after")
    if isinstance(after, dict) and after.get("grouping_uncertain"):
        return after
    before = report.get("before")
    return before if isinstance(before, dict) else report


def _generation_lines(census: dict[str, object]) -> list[str]:
    """A launcher and its worker are one daemon generation, shown as one."""
    lines: list[str] = []
    generations = census.get("generations")
    for generation in generations if isinstance(generations, list) else []:
        if isinstance(generation, dict) and generation.get("launcher_pid") is not None:
            lines.append(
                f"      generation: launcher pid {generation['launcher_pid']} -> "
                f"worker pid {generation.get('worker_pid')} (one daemon)"
            )
    if census.get("grouping_uncertain"):
        lines.append(
            "      ! generation grouping uncertain; terminations refused "
            f"({census.get('grouping_uncertain_reason')})"
        )
    return lines


def render_daemon_health_report(report: dict[str, object]) -> None:
    chk = "\u2713"
    findings = report.get("findings")
    if _cutover_blocked(report):
        print("  ! Resident daemon health: cutover in progress; audit skipped")
        return
    if not isinstance(findings, list) or not findings:
        print(f"  {chk} Resident daemon health: no abnormal cutover findings")
        for line in _generation_lines(_census(report)):
            print(line)
        return

    mode = str(report.get("mode") or "report")
    label = "fix" if mode == "apply" else "report-only"
    remaining = report.get("remaining_findings")
    unresolved = remaining if isinstance(remaining, list) else findings
    marker = chk if mode == "apply" and not unresolved else "!"
    print(
        f"  {marker} Resident daemon health ({label}): "
        f"{len(findings)} finding(s)"
    )
    detail_source = (
        report.get("before")
        if isinstance(report.get("before"), dict)
        else report
    )
    detail_findings = (
        detail_source.get("findings")
        if isinstance(detail_source, dict)
        else findings
    )
    for finding in detail_findings or []:
        kind = str(finding.get("kind") or "unknown")
        summary = str(finding.get("summary") or kind.replace("_", " "))
        target_bits: list[str] = []
        targets = finding.get("targets")
        if isinstance(targets, list):
            target_bits = [
                f"pid {item['pid']}" + (f" ({item['role']})" if item.get("role") else "")
                for item in targets
                if isinstance(item, dict) and "pid" in item
            ]
        suffix = f" -> {', '.join(target_bits)}" if target_bits else ""
        blocked = finding.get("blocked_reason")
        if blocked and mode != "apply":
            suffix += f" [{blocked}]"
        print(f"      - {summary}{suffix}")
    for line in _generation_lines(_census(report)):
        print(line)

    actions = report.get("actions")
    if not isinstance(actions, list):
        return
    for action in actions:
        if not isinstance(action, dict):
            continue
        kind = str(action.get("kind") or "unknown")
        if action.get("blocked"):
            print(f"        {kind}: blocked ({action.get('reason')})")
            continue
        result = action.get("result")
        if isinstance(result, dict):
            print(f"        {kind}: {result.get('reason')}")
            continue
        termination = action.get("termination")
        if isinstance(termination, dict):
            print(
                f"        {kind}: pid {action.get('pid')} -> "
                f"{'terminated' if termination.get('killed') else 'left running'} "
                f"({termination.get('method')})"
            )


def render_dropin_registry_report(label: str, report: dict[str, Any]) -> None:
    """Render one exhaustive report-only drop-in registry section."""
    authority = report.get("authority", "indeterminate")
    active = report.get("active_entries") or []
    findings = report.get("findings") or []
    if not findings:
        print(f"  \u2713 {label}: {len(active)} active, authority={authority}")
        return
    print(
        f"  ! {label}: {len(active)} active, {len(findings)} finding(s), "
        f"authority={authority} (report-only)"
    )
    for finding in findings:
        target = f" target={finding['target']}" if finding.get("target") else ""
        print(f"      - {finding.get('entry', '?')}: {finding.get('reason', 'unknown')}{target}")
        if finding.get("remedy"):
            print(f"        -> {finding['remedy']}")


def render_retirement_holds(report: dict[str, Any] | None) -> None:
    """Display independent ownership and process-use holds without repair authority."""
    if report is None:
        return
    if report.get("other_execution_spaces"):
        print(
            "  \u2022 Retirement checkout probes skipped for other execution spaces: "
            f"{report['other_execution_spaces']}"
        )
    items = report["items"]
    if not items:
        print("  \u2713 No terminal worktree retirement holds detected")
        return
    print(f"  ! Retirement holds (report-only): {len(items)} terminal worktree(s)")
    for item in items:
        print(f"      - {item['worktree_id']}")
        if item["ownership"] is not None:
            print(f"        ownership: {item['ownership']['reason']}")
            print(f"        -> inspect claims for {item['worktree_id']}; verify each resource with its owner")
        if item["checkout"] is not None:
            print(f"        checkout: {item['checkout']}")
            print("        -> settle process use with its owner before retrying cleanup")
    print("      These holds remain protected; --fix does not release claims or stop processes.")


def _as_int(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _bucket_count(item: dict[str, object], key: str, field: str) -> int:
    bucket = item.get(key)
    return _as_int(bucket.get(field)) if isinstance(bucket, dict) else 0


def _item_summary_parts(item: dict[str, object], *, applied: bool) -> list[str]:
    field = "removed" if applied else "found"
    parts: list[str] = []
    for key, label in (
        ("generated_files", "generated"),
        ("context_locals_files", "context-locals"),
        ("local_instruction_files", "*.local.instructions.md"),
        ("metadata_files", "metadata"),
    ):
        count = _bucket_count(item, key, field)
        if count:
            parts.append(f"{count} {label}")
    dirs = _bucket_count(item, "retired_dirs", field)
    if dirs:
        parts.append(f"{dirs} dir(s)")
    exclude = item.get("exclude_rule")
    if isinstance(exclude, dict) and exclude.get(field):
        parts.append("info/exclude rule")
    return parts


def render_retired_projection_report(
    report: dict[str, object] | None, *, applied: bool = False,
) -> None:
    """Render retired static instruction-projection findings for ``doctor``."""
    if report is None:
        return
    chk = "\u2713"
    checked = _as_int(report.get("checked"))
    affected = _as_int(report.get("affected"))
    files_found = _as_int(report.get("files_found"))
    files_removed = _as_int(report.get("files_removed"))
    dirs_found = _as_int(report.get("dirs_found"))
    dirs_removed = _as_int(report.get("dirs_removed"))
    exclude_found = _as_int(report.get("exclude_rules_found"))
    exclude_removed = _as_int(report.get("exclude_rules_removed"))
    skipped_count = _as_int(report.get("skipped_count"))
    failure_count = _as_int(report.get("failure_count"))

    if affected == 0 and not (
        files_found or dirs_found or exclude_found or skipped_count or failure_count
    ):
        print(
            f"  {chk} Retired instruction projections: clean "
            f"({checked} checkout(s) scanned)"
        )
        return

    if applied:
        clean_fix = (
            failure_count == 0
            and skipped_count == 0
            and files_removed == files_found
            and exclude_removed == exclude_found
        )
        marker = chk if clean_fix else "!"
        summary_bits: list[str] = []
        if files_found or files_removed:
            summary_bits.append(f"removed {files_removed}/{files_found} file(s)")
        if dirs_removed:
            summary_bits.append(f"pruned {dirs_removed} dir(s)")
        if exclude_found or exclude_removed:
            summary_bits.append(
                f"removed {exclude_removed}/{exclude_found} info/exclude rule(s)"
            )
        if skipped_count:
            summary_bits.append(f"{skipped_count} skipped")
        if failure_count:
            summary_bits.append(f"{failure_count} failed")
        summary = ", ".join(summary_bits) or "checked"
        print(
            f"  {marker} Retired instruction projections: {summary} "
            f"across {affected}/{checked} checkout(s)"
        )
    else:
        summary_bits = []
        if files_found:
            summary_bits.append(f"{files_found} file(s)")
        if dirs_found:
            summary_bits.append(f"{dirs_found} empty retired dir(s)")
        if exclude_found:
            summary_bits.append(f"{exclude_found} info/exclude rule(s)")
        if skipped_count:
            summary_bits.append(f"{skipped_count} skipped")
        if failure_count:
            summary_bits.append(f"{failure_count} failed")
        summary = ", ".join(summary_bits) or "findings"
        hint = (
            " (run `doctor --fix` to clean)"
            if (files_found or dirs_found or exclude_found)
            else ""
        )
        print(
            f"  ! Retired instruction projections: {summary} "
            f"across {affected}/{checked} checkout(s){hint}"
        )

    raw_items = report.get("items")
    items = [i for i in raw_items if isinstance(i, dict)] if isinstance(raw_items, list) else []
    for item in items[:8]:
        repo = str(item.get("repo") or "?")
        kind = str(item.get("kind") or "checkout")
        wt_id = str(item.get("worktree_id") or "")
        label = f"{repo} ({kind}{f' {wt_id}' if wt_id else ''})"
        parts = _item_summary_parts(item, applied=applied)
        detail = f": {', '.join(parts)}" if parts else ""
        print(f"      - {label}{detail}  [{item.get('path', '')}]")
        item_skipped = item.get("skipped")
        if isinstance(item_skipped, list):
            for msg in item_skipped:
                print(f"        skipped: {msg}")
        item_failures = item.get("failures")
        if isinstance(item_failures, list):
            for msg in item_failures:
                print(f"        failed: {msg}")
    if len(items) > 8:
        print(f"      ... and {len(items) - 8} more checkout(s)")


def render_ownership_summary(summary: dict[str, Any] | None) -> None:
    """Render cheap ledger-only ownership counts pointing to ``--stitch-ownership``."""
    if not isinstance(summary, dict) or not summary:
        return
    missing = _as_int(summary.get("bare_missing_owner"))
    self_ref = _as_int(summary.get("self_referential_controllers"))
    dup = _as_int(summary.get("duplicate_heads"))
    if not (missing or self_ref or dup):
        return
    print(
        f"  ! Worktree ownership ledger: {missing} bare worktree(s) missing owner_ref, "
        f"{self_ref} self-referential controller(s), {dup} duplicate head(s) "
        "(run `doctor --stitch-ownership` to inspect)"
    )

