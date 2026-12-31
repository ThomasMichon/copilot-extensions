#!/usr/bin/env python3
"""Parse update-driver logs into ``copilot-extensions.update-phase-timings/v1`` ledgers.

Extracts total wall-clock elapsed time, per-phase and per-app durations, the
maximum wall-clock silence gap between consecutive timestamped log lines, and
diagnostics-completeness markers so CI and host benchmarks can enforce the
5-minute (300 s) update ceiling and 30 s log-liveness gate via
``tools/check_installer_bloat.py``.

Usage:
  python tools/parse_update_timings.py <request.log> [--result <request.result.json>]
  python tools/parse_update_timings.py <request.log> --output timings.json --enforce
"""
from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
import sys
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
REPO = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import check_installer_bloat as bloat

TIMINGS_SCHEMA = bloat.TIMINGS_SCHEMA

# Matches "[08:35:36.029Z] body" or "[2026-12-29T08:35:36.029Z] body"
_TS_TIME_ONLY_RE = re.compile(
    r"^\[(?P<h>\d{2}):(?P<m>\d{2}):(?P<s>\d{2})(?:\.(?P<frac>\d+))?Z\]\s*(?P<body>.*)$"
)
_TS_ISO_RE = re.compile(
    r"^\[(?P<iso>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2}))\]\s*(?P<body>.*)$"
)
_DURATION_RE = re.compile(r"\[duration\s+(?P<sec>\d+(?:\.\d+)?)s\]")
_ELAPSED_RE = re.compile(r"\[elapsed\s+\d+(?:\.\d+)?s\]")
_PHASE_DONE_RE = re.compile(
    r"^update/(?:engine/|manager/)?(?P<phase>[a-zA-Z0-9_.-]+)\s+(?P<state>done|failed|current|skipped)\b"
)
_APP_PREFIX_RE = re.compile(
    r"^update/engine/(?:runtime_reconcile|engine_runtime|module_update)/(?P<app>[a-zA-Z0-9_.-]+)\b"
)
_APP_START_RE = re.compile(
    r"^update/engine/(?:runtime_reconcile|engine_runtime|module_update)/(?P<app>[a-zA-Z0-9_.-]+)\s+starting\b"
)
_APP_DONE_RE = re.compile(
    r"^update/engine/(?:runtime_reconcile|engine_runtime|module_update)/(?P<app>[a-zA-Z0-9_.-]+)\s+"
    r"(?P<state>done|failed|skipped)\s*(?P<detail>.*)$"
)
_MODULE_SKIP_SUMMARY_RE = re.compile(
    r"^update/engine/module_update\s+(?:(?:info|done|skipped)\s+)?(?P<app>[a-zA-Z0-9_.-]+)\s+"
    r"\((?:skipped|SKIPPED(?:\s*\([^)]*\))?)\)"
)
_MANAGER_UPDATED_RE = re.compile(
    r"^update/manager(?:/manager_self_update)?\s+updated\b"
)
_NOOP_COMPLETION_RE = re.compile(
    r"^update/(?:manager/manager_self_update\s+current\b"
    r"|manager/manager_self_update\s+already\s+current\b"
    r"|engine/runtime_reconcile\s+done\b"
    r"|engine\s+done\s+exit\s+0\b"
    r"|manager\s+done\s+exit\s+0\b)"
)
_MISSING_DIAG_RE = re.compile(
    r"(?i)(?:missing_diagnostics[\"']?\s*[:=]\s*true"
    r"|installer_entry[\"']?\s*[:=]\s*[\"']?missing\b"
    r"|continuing with missing diagnostics\b"
    r"|installer diagnostics unavailable\b)"
)
_COMPLETE_DIAG_RE = re.compile(
    r"(?i)(?:missing_diagnostics[\"']?\s*[:=]\s*false"
    r"|diagnostics_written[\"']?\s*[:=]\s*true"
    r"|installer diagnostics (?:captured|saved|written)\b)"
)
_NESTED_TOP_PHASES = frozenset({"manager", "engine"})
_TIMEOUT_RE = re.compile(r"(?i)(?:timed?\s*out|deadline\s+exceeded|ChildTimeoutExpired)")


def _parse_timestamp_seconds(
    line: str,
    prev_sec: float | None,
    day_offset: float,
) -> tuple[float, float, str, str] | None:
    """Return ``(monotonic_sec, new_day_offset, raw_ts, body)`` if timestamped."""
    iso_match = _TS_ISO_RE.match(line)
    if iso_match:
        raw_ts = iso_match.group("iso")
        dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp(), day_offset, raw_ts, iso_match.group("body")

    time_match = _TS_TIME_ONLY_RE.match(line)
    if not time_match:
        return None
    hours = int(time_match.group("h"))
    minutes = int(time_match.group("m"))
    seconds = int(time_match.group("s"))
    frac_str = time_match.group("frac") or "0"
    frac = int(frac_str) / (10 ** len(frac_str))
    sec_of_day = hours * 3600 + minutes * 60 + seconds + frac
    candidate = sec_of_day + day_offset
    # Treat only a >12h backward jump (e.g. 23:xx -> 00:xx) as UTC midnight
    # rollover; smaller backward steps are delayed/buffered child timestamps.
    if prev_sec is not None and (prev_sec - candidate) > 43200.0:
        day_offset += 86400.0
        candidate = sec_of_day + day_offset
    raw_ts = line[1 : line.index("]")]
    return candidate, day_offset, raw_ts, time_match.group("body")


def _infer_update_kind(
    changed_apps: Sequence[str],
    skipped_apps: Sequence[str],
    failed_apps: Sequence[str],
    *,
    manager_updated: bool,
    saw_noop_completion: bool,
) -> str:
    active = len(changed_apps) + len(failed_apps)
    if active == 0 and not manager_updated:
        if skipped_apps or saw_noop_completion:
            return "noop"
        raise ValueError(
            "cannot infer update_kind from log with no app or completion records; "
            "pass --update-kind explicitly"
        )
    if active <= 3 and not manager_updated:
        return "incremental"
    return "full_suite"


def parse_log_text(
    text: str,
    *,
    result: Mapping[str, Any] | None = None,
    update_kind: str = "auto",
) -> dict[str, Any]:
    """Parse update-driver log text into an ``update-phase-timings/v1`` ledger."""
    first_ts: float | None = None
    prev_ts: float | None = None
    prev_raw_ts: str | None = None
    prev_line: str = ""
    day_offset = 0.0

    max_silence_s = 0.0
    silence_window: dict[str, Any] | None = None

    phases: dict[str, float] = {}
    apps: dict[str, dict[str, Any]] = {}
    changed_apps: set[str] = set()
    skipped_apps: set[str] = set()
    failed_apps: set[str] = set()
    manager_updated = False
    saw_noop_completion = False

    current_attempt: str | None = None
    active_app_attempts: dict[str, str] = {}
    app_attempt_counts: dict[str, int] = {}
    explicit_missing_diag = False
    timeout_attempts: set[str] = set()
    complete_diag_attempts: set[str] = set()

    for raw_line in text.splitlines():
        line = raw_line.rstrip("\r\n")
        parsed = _parse_timestamp_seconds(line, prev_ts, day_offset)
        body_for_diag = line
        if len(active_app_attempts) == 1:
            line_attempt = next(iter(active_app_attempts.values()))
        elif len(active_app_attempts) > 1:
            # Multiple concurrent apps are running; unprefixed lines are ambiguous
            # and must never satisfy another app's diagnostics completeness check.
            line_attempt = "__ambiguous__"
        else:
            line_attempt = current_attempt or "__global__"
        if parsed is not None:
            ts_sec, day_offset, raw_ts, body = parsed
            body_for_diag = body
            if first_ts is None or ts_sec < first_ts:
                first_ts = ts_sec
            if prev_ts is not None and ts_sec >= prev_ts:
                gap = ts_sec - prev_ts
                if gap > max_silence_s:
                    max_silence_s = gap
                    silence_window = {
                        "from": prev_raw_ts,
                        "to": raw_ts,
                        "gap_s": round(gap, 3),
                        "last_line": prev_line[:200],
                    }
            if prev_ts is None or ts_sec >= prev_ts:
                prev_ts = ts_sec
                prev_raw_ts = raw_ts
                prev_line = body

            start_match = _APP_START_RE.match(body)
            if start_match:
                app_name = start_match.group("app")
                app_attempt_counts[app_name] = app_attempt_counts.get(app_name, 0) + 1
                attempt_id = f"{app_name}#{app_attempt_counts[app_name]}"
                active_app_attempts[app_name] = attempt_id
                current_attempt = attempt_id
                line_attempt = attempt_id
            else:
                prefix_match = _APP_PREFIX_RE.match(body)
                if prefix_match is not None:
                    prefixed_app = prefix_match.group("app")
                    if prefixed_app in active_app_attempts:
                        line_attempt = active_app_attempts[prefixed_app]

            if _MANAGER_UPDATED_RE.match(body):
                manager_updated = True
            if _NOOP_COMPLETION_RE.match(body):
                saw_noop_completion = True

            skip_summary = _MODULE_SKIP_SUMMARY_RE.match(body)
            if skip_summary:
                app_name = skip_summary.group("app")
                if app_name not in changed_apps and app_name not in failed_apps:
                    skipped_apps.add(app_name)

            dur_match = _DURATION_RE.search(body)
            duration_s = float(dur_match.group("sec")) if dur_match else None

            app_match = None if _ELAPSED_RE.search(body) else _APP_DONE_RE.match(body)
            if app_match:
                app_name = app_match.group("app")
                app_state = app_match.group("state")
                detail = app_match.group("detail").strip()
                detail_clean = _DURATION_RE.sub("", detail).strip()
                active = active_app_attempts.pop(app_name, None)
                if active is not None:
                    line_attempt = active
                elif current_attempt is not None and current_attempt.startswith(f"{app_name}#"):
                    line_attempt = current_attempt
                else:
                    app_attempt_counts[app_name] = app_attempt_counts.get(app_name, 0) + 1
                    line_attempt = f"{app_name}#{app_attempt_counts[app_name]}"
                apps[app_name] = {
                    "state": app_state,
                    "detail": detail_clean,
                    "duration_s": round(duration_s, 3) if duration_s is not None else None,
                }
                if app_state == "failed" or detail_clean.lower().startswith("failed"):
                    failed_apps.add(app_name)
                    changed_apps.discard(app_name)
                    skipped_apps.discard(app_name)
                elif app_state == "skipped" or detail_clean.upper().startswith("SKIPPED"):
                    if app_name not in changed_apps and app_name not in failed_apps:
                        skipped_apps.add(app_name)
                else:
                    changed_apps.add(app_name)
                    failed_apps.discard(app_name)
                    skipped_apps.discard(app_name)
                if current_attempt == line_attempt:
                    current_attempt = None
            else:
                phase_match = _PHASE_DONE_RE.match(body)
                if phase_match:
                    active_app_attempts.clear()
                    current_attempt = None
                    if duration_s is not None:
                        phase_name = phase_match.group("phase")
                        if phase_name in _NESTED_TOP_PHASES:
                            phases[phase_name] = round(
                                max(phases.get(phase_name, 0.0), duration_s), 3,
                            )
                        else:
                            phases[phase_name] = round(
                                phases.get(phase_name, 0.0) + duration_s, 3,
                            )

        if _MISSING_DIAG_RE.search(body_for_diag):
            explicit_missing_diag = True
        if _COMPLETE_DIAG_RE.search(body_for_diag):
            complete_diag_attempts.add(line_attempt)
        if _TIMEOUT_RE.search(body_for_diag):
            timeout_attempts.add(line_attempt)

    if first_ts is None or prev_ts is None:
        raise ValueError("log contains no timestamped records")

    total_s = max(0.0, prev_ts - first_ts)

    result_declares_complete = False
    if result is not None:
        raw_dur = result.get("duration_s")
        if (
            isinstance(raw_dur, (int, float))
            and not isinstance(raw_dur, bool)
            and math.isfinite(raw_dur)
            and raw_dur >= 0
        ):
            total_s = max(total_s, float(raw_dur))
        if result.get("missing_diagnostics") is True:
            explicit_missing_diag = True
        if result.get("installer_entry") == "missing":
            explicit_missing_diag = True
        if (
            result.get("missing_diagnostics") is False
            and result.get("installer_entry") != "missing"
        ):
            result_declares_complete = True

    if explicit_missing_diag:
        missing_diagnostics = True
    elif result_declares_complete:
        missing_diagnostics = False
    elif timeout_attempts:
        missing_diagnostics = bool(timeout_attempts - complete_diag_attempts)
    else:
        missing_diagnostics = False

    resolved_kind = (
        update_kind
        if update_kind != "auto"
        else _infer_update_kind(
            sorted(changed_apps),
            sorted(skipped_apps),
            sorted(failed_apps),
            manager_updated=manager_updated,
            saw_noop_completion=saw_noop_completion,
        )
    )

    ledger: dict[str, Any] = {
        "schema": TIMINGS_SCHEMA,
        "update_kind": resolved_kind,
        "total_s": round(total_s, 3),
        "max_log_silence_s": round(max_silence_s, 3),
        "missing_diagnostics": missing_diagnostics,
        "phases": phases,
        "apps": apps,
        "changed_apps": sorted(changed_apps),
        "skipped_apps": sorted(skipped_apps),
        "failed_apps": sorted(failed_apps),
    }
    if silence_window is not None:
        ledger["max_log_silence_window"] = silence_window
    return ledger


def parse_log_file(
    log_path: Path,
    *,
    result_path: Path | None = None,
    update_kind: str = "auto",
) -> dict[str, Any]:
    text = log_path.read_text(encoding="utf-8", errors="replace")
    result: Mapping[str, Any] | None = None
    if result_path is not None and result_path.is_file():
        loaded = json.loads(result_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            result = loaded
    return parse_log_text(text, result=result, update_kind=update_kind)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log_path", type=Path)
    parser.add_argument("--result", type=Path, default=None)
    parser.add_argument(
        "--update-kind",
        choices=("auto", "full_suite", "incremental", "noop"),
        default="auto",
    )
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--baseline", type=Path, default=None)
    parser.add_argument("--enforce", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        ledger = parse_log_file(
            args.log_path, result_path=args.result, update_kind=args.update_kind,
        )
    except (OSError, ValueError) as exc:
        print(f"Update phase timings parse error: {exc}", file=sys.stderr)
        return 1
    encoded = json.dumps(ledger, indent=2, sort_keys=True) + "\n"
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(encoded, encoding="utf-8")
    else:
        print(encoded, end="")

    if args.enforce:
        bpath = (
            args.baseline
            if args.baseline is not None
            else (REPO / "tools" / "installer-performance-budget.json")
        )
        config = bloat.load_config(bpath)
        errors = bloat.check_timings_ledger(ledger, config)
        if errors:
            print("Update phase timings gate violations:", file=sys.stderr)
            for err in errors:
                print(f"  - {err}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
