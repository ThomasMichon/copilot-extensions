"""Machine-local by-convention configuration for scheduled JSON-only analytics."""

from __future__ import annotations

import copy
import re
from pathlib import Path
from typing import Any

_TASK_NAME_RE = re.compile(r"^[\\A-Za-z0-9 ._()-]{1,200}$")

ANALYTICS_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    # When set, `analytics run` executes only on the matching machine name
    # (case-insensitive); other hosts return `skipped_wrong_host` (exit 0).
    "writer_host": None,
    # Multi-machine synced corpus root (<root>/<source>/session-state + archived).
    # None -> sync_path.
    "corpus_root": None,
    # Compiled JSON analytics output directory (daily/, rollups/, .cache/).
    # None -> sibling `analytics/` next to corpus_root.
    "out_dir": None,
    # Report JSON output directory (latest.json). None -> <out_dir>/reports.
    "reports_dir": None,
    # Optional JSON/YAML USD pricing rate card path.
    "rate_card": None,
    # Optional ISO-8601 UTC timestamp for before-vs-after comparison in latest.json.
    "compare_cutoff": None,
    # Minimum assistant turns for filtered rollups in latest.json.
    "min_turns": 0,
    # IANA timezone for daily bucketing.
    "timezone": "UTC",
    # Single-writer lock filename under <home>.
    "lock_name": "fleet-analytics.lock",
    # Windows Scheduled Task cadence and execution budget (reconciled when
    # installation-local `analytics_scheduled_task: enabled` is configured).
    "schedule": {
        "interval_hours": 6,
        "execution_time_limit_minutes": 180,
        "start_minute": 20,
    },
    # Optional post-compile reporting trigger executed only after compile and
    # atomic latest.json publication succeed. `agent-logger` itself emits only
    # JSON data; downstream HTML/dashboard renderers plug in here.
    "on_complete": {
        "mode": "none",
        "command": [],
        "task_name": None,
        "timeout_seconds": 600,
    },
}


def validate_analytics_schedule(raw: Any) -> dict[str, int]:
    """Validate ``analytics.schedule`` settings and return normalized integers."""
    mapping = raw if isinstance(raw, dict) else {}
    interval_raw = mapping.get("interval_hours", 6)
    limit_raw = mapping.get("execution_time_limit_minutes", 180)
    start_raw = mapping.get("start_minute", 20)
    if (
        isinstance(interval_raw, bool)
        or not isinstance(interval_raw, int)
        or not (1 <= interval_raw <= 24)
    ):
        raise ValueError(
            f"analytics.schedule.interval_hours must be an integer in 1..24: {interval_raw!r}"
        )
    max_limit = interval_raw * 60 - 1
    if (
        isinstance(limit_raw, bool)
        or not isinstance(limit_raw, int)
        or not (1 <= limit_raw <= max_limit)
    ):
        raise ValueError(
            "analytics.schedule.execution_time_limit_minutes must be an integer "
            f"strictly less than interval_hours*60 (1..{max_limit}): {limit_raw!r}"
        )
    if (
        isinstance(start_raw, bool)
        or not isinstance(start_raw, int)
        or not (0 <= start_raw <= 59)
    ):
        raise ValueError(
            f"analytics.schedule.start_minute must be an integer in 0..59: {start_raw!r}"
        )
    return {
        "interval_hours": interval_raw,
        "execution_time_limit_minutes": limit_raw,
        "start_minute": start_raw,
    }


def validate_analytics_on_complete(raw: Any) -> dict[str, Any]:
    """Validate ``analytics.on_complete`` post-compile trigger settings."""
    mapping = raw if isinstance(raw, dict) else {}
    mode = str(mapping.get("mode") or "none").strip().lower()
    if mode not in {"none", "command", "scheduled_task"}:
        raise ValueError(
            "analytics.on_complete.mode must be one of none, command, scheduled_task: "
            f"{mode!r}"
        )
    timeout_raw = mapping.get("timeout_seconds", 600)
    if (
        isinstance(timeout_raw, bool)
        or not isinstance(timeout_raw, int)
        or not (1 <= timeout_raw <= 3600)
    ):
        raise ValueError(
            "analytics.on_complete.timeout_seconds must be an integer in 1..3600: "
            f"{timeout_raw!r}"
        )

    command_raw = mapping.get("command") or []
    command: list[str] = []
    if mode == "command":
        if not isinstance(command_raw, list) or not command_raw or not all(
            isinstance(item, str) and item.strip() for item in command_raw
        ):
            raise ValueError(
                "analytics.on_complete.command must be a non-empty list of strings "
                "when mode is 'command'"
            )
        command = [str(item) for item in command_raw]

    task_name: str | None = None
    if mode == "scheduled_task":
        raw_tn = mapping.get("task_name")
        if (
            not isinstance(raw_tn, str)
            or not raw_tn.strip()
            or not _TASK_NAME_RE.fullmatch(raw_tn.strip())
        ):
            raise ValueError(
                "analytics.on_complete.task_name must be a valid scheduled task name "
                f"when mode is 'scheduled_task': {raw_tn!r}"
            )
        task_name = raw_tn.strip()

    return {
        "mode": mode,
        "command": command,
        "task_name": task_name,
        "timeout_seconds": timeout_raw,
    }


class AnalyticsConfig:
    """Resolved ``analytics`` configuration mixin for :class:`agent_logger.config.Config`."""

    _data: dict[str, Any]
    home: Path

    @property
    def sync_path(self) -> Path:  # pragma: no cover - supplied by Config
        raise NotImplementedError

    def _analytics_block(self) -> dict[str, Any]:
        raw = self._data.get("analytics")
        return raw if isinstance(raw, dict) else {}

    @property
    def analytics(self) -> dict[str, Any]:
        """Deep copy of the resolved ``analytics`` configuration block."""
        return copy.deepcopy(self._analytics_block())

    @property
    def analytics_enabled(self) -> bool:
        return bool(self._analytics_block().get("enabled", False))

    @property
    def analytics_writer_host(self) -> str | None:
        raw = self._analytics_block().get("writer_host")
        if raw is None:
            return None
        text = str(raw).strip()
        return text or None

    @property
    def analytics_corpus_root(self) -> Path:
        raw = self._analytics_block().get("corpus_root")
        if raw:
            return Path(str(raw)).expanduser()
        return self.sync_path

    @property
    def analytics_out_dir(self) -> Path:
        raw = self._analytics_block().get("out_dir")
        if raw:
            return Path(str(raw)).expanduser()
        return self.analytics_corpus_root.resolve().parent / "analytics"

    @property
    def analytics_reports_dir(self) -> Path:
        raw = self._analytics_block().get("reports_dir")
        if raw:
            return Path(str(raw)).expanduser()
        return self.analytics_out_dir / "reports"

    @property
    def analytics_rate_card(self) -> Path | None:
        raw = self._analytics_block().get("rate_card")
        if not raw:
            return None
        return Path(str(raw)).expanduser()

    @property
    def analytics_compare_cutoff(self) -> str | None:
        raw = self._analytics_block().get("compare_cutoff")
        if not raw:
            return None
        text = str(raw).strip()
        return text or None

    @property
    def analytics_min_turns(self) -> int:
        raw = self._analytics_block().get("min_turns", 0)
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
            raise ValueError(f"analytics.min_turns must be a non-negative integer: {raw!r}")
        return int(raw)

    @property
    def analytics_timezone(self) -> str:
        raw = self._analytics_block().get("timezone") or "UTC"
        return str(raw).strip() or "UTC"

    @property
    def analytics_lock_name(self) -> str:
        raw = self._analytics_block().get("lock_name") or "fleet-analytics.lock"
        name = Path(str(raw).strip() or "fleet-analytics.lock").name
        return name or "fleet-analytics.lock"

    @property
    def analytics_schedule(self) -> dict[str, int]:
        return validate_analytics_schedule(self._analytics_block().get("schedule"))

    @property
    def analytics_on_complete(self) -> dict[str, Any]:
        return validate_analytics_on_complete(self._analytics_block().get("on_complete"))
