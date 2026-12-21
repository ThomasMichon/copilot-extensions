"""Pricing, rate cards, timezone/day-splitting, and path helpers for analytics."""

from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from agent_logger import sessions
from agent_logger.journal_chain import HEAD_SEGMENT, live_segment_opener

RATE_CARD_SCHEMA = "agent-logger.rate-card"
RATE_CARD_VERSION = 1

# Guidance-file classification patterns (matched on normalized POSIX paths).
_GUIDANCE_BASENAMES = frozenset({
    "agents.md",
    "claude.md",
    "copilot-instructions.md",
    "contributing.md",
    "review.md",
    "skill.md",
    "testing.md",
})
_GUIDANCE_SUFFIXES = (".mdc", ".instructions.md")
_GUIDANCE_DIR_SEGMENTS = frozenset({
    "references",
    "docs",
    "visions",
    "rules",
    "skills",
    ".ai",
    ".github",
})
_GUIDANCE_ANCHORS = (
    "installed-plugins",
    ".ai",
    ".github",
    "plugins",
    "skills",
    "docs",
    "visions",
    "references",
    "rules",
    "instructions",
)


@dataclass(frozen=True)
class ModelRate:
    """Per-million-token USD rates for one model."""

    input_per_1m: float
    output_per_1m: float
    cache_read_per_1m: float = 0.0
    cache_write_per_1m: float = 0.0
    reasoning_per_1m: float | None = None
    reasoning_included_in_output: bool = True


@dataclass(frozen=True)
class RateCard:
    """Injectable USD model rate card."""

    currency: str = "USD"
    models: dict[str, ModelRate] = field(default_factory=dict)
    aliases: dict[str, str] = field(default_factory=dict)
    nano_aiu_usd_per_aiu: float | None = None
    source_label: str | None = None

    def resolve_model(self, model: str) -> ModelRate | None:
        if not model:
            return None
        key = model.strip()
        if key in self.models:
            return self.models[key]
        low = key.lower()
        if low in self.models:
            return self.models[low]
        target = self.aliases.get(key) or self.aliases.get(low)
        if target:
            return self.models.get(target) or self.models.get(target.lower())
        return None


def _finite_nonneg(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"rate card field {name!r} must be a non-negative number")
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise ValueError(f"rate card field {name!r} must be finite and >= 0")
    return result


def load_rate_card(path: Path) -> RateCard:
    """Load a JSON or YAML USD rate-card file."""
    raw_text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in (".yaml", ".yml"):
        data = yaml.safe_load(raw_text)
    else:
        data = json.loads(raw_text)
    if not isinstance(data, dict):
        raise ValueError(f"rate card must be a JSON/YAML object: {path}")
    schema = data.get("schema")
    if schema is not None and schema != RATE_CARD_SCHEMA:
        raise ValueError(f"unsupported rate card schema: {schema!r}")
    version = data.get("version", RATE_CARD_VERSION)
    if version != RATE_CARD_VERSION:
        raise ValueError(f"unsupported rate card version: {version!r}")

    currency = str(data.get("currency") or "USD").strip().upper()
    if currency != "USD":
        raise ValueError(
            f"unsupported rate card currency {currency!r}; only 'USD' is supported"
        )
    raw_models = data.get("models") or {}
    if not isinstance(raw_models, dict):
        raise ValueError("rate card 'models' must be a mapping")
    models: dict[str, ModelRate] = {}
    for model_id, entry in raw_models.items():
        if not isinstance(entry, dict):
            raise ValueError(f"rate card entry for {model_id!r} must be a mapping")
        inp = _finite_nonneg(entry.get("input_per_1m"), f"{model_id}.input_per_1m")
        out = _finite_nonneg(entry.get("output_per_1m"), f"{model_id}.output_per_1m")
        cr = (
            _finite_nonneg(entry["cache_read_per_1m"], f"{model_id}.cache_read_per_1m")
            if entry.get("cache_read_per_1m") is not None
            else 0.0
        )
        cw = (
            _finite_nonneg(entry["cache_write_per_1m"], f"{model_id}.cache_write_per_1m")
            if entry.get("cache_write_per_1m") is not None
            else 0.0
        )
        rp = (
            _finite_nonneg(entry["reasoning_per_1m"], f"{model_id}.reasoning_per_1m")
            if entry.get("reasoning_per_1m") is not None
            else None
        )
        inc = bool(entry.get("reasoning_included_in_output", True))
        models[str(model_id).strip()] = ModelRate(
            input_per_1m=inp,
            output_per_1m=out,
            cache_read_per_1m=cr,
            cache_write_per_1m=cw,
            reasoning_per_1m=rp,
            reasoning_included_in_output=inc,
        )

    raw_aliases = data.get("aliases") or {}
    if not isinstance(raw_aliases, dict):
        raise ValueError("rate card 'aliases' must be a mapping")
    aliases = {str(k).strip(): str(v).strip() for k, v in raw_aliases.items()}

    aiu_rate: float | None = None
    if data.get("nano_aiu_usd_per_aiu") is not None:
        aiu_rate = _finite_nonneg(data["nano_aiu_usd_per_aiu"], "nano_aiu_usd_per_aiu")

    return RateCard(
        currency=currency,
        models=models,
        aliases=aliases,
        nano_aiu_usd_per_aiu=aiu_rate,
        source_label=path.name,
    )


def price_usage_bucket(
    model: str,
    *,
    uncached_input_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
    output_tokens: int,
    reasoning_tokens: int,
    total_nano_aiu: int,
    rate_card: RateCard | None,
) -> tuple[float | None, str]:
    """Compute USD cost for one model bucket; returns ``(None, "unpriced")`` if unknown."""
    if rate_card is None:
        return None, "unpriced"
    rate = rate_card.resolve_model(model)
    if rate is not None:
        cost = (
            (uncached_input_tokens / 1_000_000.0) * rate.input_per_1m
            + (cache_read_tokens / 1_000_000.0) * rate.cache_read_per_1m
            + (cache_write_tokens / 1_000_000.0) * rate.cache_write_per_1m
            + (output_tokens / 1_000_000.0) * rate.output_per_1m
        )
        if not rate.reasoning_included_in_output and rate.reasoning_per_1m is not None:
            cost += (reasoning_tokens / 1_000_000.0) * rate.reasoning_per_1m
        return round(cost, 6), "rate-card-tokens"
    if rate_card.nano_aiu_usd_per_aiu is not None and total_nano_aiu > 0:
        aiu = total_nano_aiu / 1_000_000_000.0
        return round(aiu * rate_card.nano_aiu_usd_per_aiu, 6), "rate-card-aiu"
    return None, "unpriced"


def resolve_timezone(tz_name: str | None) -> timezone | ZoneInfo:
    """Resolve an IANA timezone name, defaulting to UTC."""
    if not tz_name or tz_name.strip().upper() == "UTC":
        return timezone.utc
    try:
        return ZoneInfo(tz_name.strip())
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ValueError(f"invalid timezone: {tz_name!r}") from exc


def parse_iso_timestamp(value: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp into an aware UTC datetime."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def day_for_dt(dt: datetime | None, tz: timezone | ZoneInfo) -> str:
    if dt is None:
        return "unknown"
    return dt.astimezone(tz).strftime("%Y-%m-%d")


def split_duration_by_day(
    start_utc: datetime,
    end_utc: datetime,
    tz: timezone | ZoneInfo,
    *,
    max_ms: float,
) -> list[tuple[str, float]]:
    """Split a bounded interval across local calendar-day boundaries (DST-safe)."""
    if end_utc <= start_utc:
        return []
    capped_end = min(end_utc, start_utc + timedelta(milliseconds=max_ms))
    slices: list[tuple[str, float]] = []
    cursor_utc = start_utc
    while cursor_utc < capped_end:
        local_cur = cursor_utc.astimezone(tz)
        day_str = local_cur.strftime("%Y-%m-%d")
        next_day_date = local_cur.date() + timedelta(days=1)
        next_midnight_local = datetime(
            next_day_date.year, next_day_date.month, next_day_date.day, tzinfo=tz
        )
        next_midnight_utc = next_midnight_local.astimezone(timezone.utc)
        if next_midnight_utc <= cursor_utc:
            # Guard against degenerate timezone transitions.
            next_midnight_utc = capped_end
        seg_end = min(capped_end, next_midnight_utc)
        ms = max(0.0, (seg_end - cursor_utc).total_seconds() * 1000.0)
        if ms > 0:
            slices.append((day_str, ms))
        cursor_utc = seg_end
    return slices


def classify_guidance_path(raw_path: str) -> str | None:
    """Return a sanitized, portable guidance key, or ``None`` for non-guidance files.

    When no known repository/plugin anchor is present, returns only the basename
    so private home directories (e.g. ``/home/alice`` or ``C:\\Users\\bob``) are
    never persisted.
    """
    if not raw_path or not isinstance(raw_path, str):
        return None
    norm = raw_path.strip().replace("\\", "/")
    if not norm:
        return None
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return None
    basename = parts[-1]
    lower_base = basename.lower()
    lower_parts = [p.lower() for p in parts]

    is_guidance = (
        lower_base in _GUIDANCE_BASENAMES
        or lower_base.endswith(_GUIDANCE_SUFFIXES)
        or (
            lower_base.endswith(".md")
            and any(seg in _GUIDANCE_DIR_SEGMENTS for seg in lower_parts[:-1])
        )
    )
    if not is_guidance:
        return None

    for anchor in _GUIDANCE_ANCHORS:
        if anchor in lower_parts:
            idx = lower_parts.index(anchor)
            if anchor == "installed-plugins" and idx + 2 < len(parts):
                return "/".join(parts[idx + 2 :])
            return "/".join(parts[idx:])

    for idx, seg in enumerate(lower_parts):
        if seg.endswith(".worktrees") and idx + 2 < len(parts):
            return "/".join(parts[idx + 2 :])

    return basename


def safe_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float) and math.isfinite(value):
        return max(0, int(value))
    return 0


def safe_float(value: Any) -> float:
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        return max(0.0, float(value))
    return 0.0


def extract_token_split(usage: dict[str, Any]) -> tuple[int, int, int, int, int, int]:
    """Return ``(uncached_input, input_total, cache_read, cache_write, output, reasoning)``."""
    input_total = safe_int(usage.get("inputTokens"))
    cache_read = safe_int(usage.get("cacheReadTokens"))
    cache_write = safe_int(usage.get("cacheWriteTokens"))
    output = safe_int(usage.get("outputTokens"))
    reasoning = safe_int(usage.get("reasoningTokens"))

    uncached_from_details: int | None = None
    copilot_usage = usage.get("copilotUsage")
    if isinstance(copilot_usage, dict):
        details = copilot_usage.get("tokenDetails")
        if isinstance(details, list):
            detail_totals: dict[str, int] = defaultdict(int)
            for item in details:
                if isinstance(item, dict) and isinstance(item.get("tokenType"), str):
                    detail_totals[item["tokenType"]] += safe_int(item.get("tokenCount"))
            if "input" in detail_totals:
                uncached_from_details = detail_totals["input"]
            if cache_read == 0 and "cache_read" in detail_totals:
                cache_read = detail_totals["cache_read"]
            if cache_write == 0 and "cache_write" in detail_totals:
                cache_write = detail_totals["cache_write"]
            if output == 0 and "output" in detail_totals:
                output = detail_totals["output"]

    if uncached_from_details is not None:
        uncached_input = uncached_from_details
        if input_total < uncached_input + cache_read + cache_write:
            input_total = uncached_input + cache_read + cache_write
    elif input_total >= cache_read + cache_write:
        uncached_input = input_total - cache_read - cache_write
    else:
        uncached_input = input_total
        input_total = uncached_input + cache_read + cache_write

    return uncached_input, input_total, cache_read, cache_write, output, reasoning


def extract_nano_aiu(usage: dict[str, Any]) -> int:
    copilot_usage = usage.get("copilotUsage")
    if isinstance(copilot_usage, dict) and copilot_usage.get("totalNanoAiu") is not None:
        return safe_int(copilot_usage.get("totalNanoAiu"))
    if usage.get("totalNanoAiu") is not None:
        return safe_int(usage.get("totalNanoAiu"))
    return 0


@dataclass
class UsageBucket:
    """Mutable token/AIU/duration accumulator for one model or aggregate bucket."""

    calls: int = 0
    subagent_calls: int = 0
    uncached_input_tokens: int = 0
    input_tokens_total: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    total_nano_aiu: int = 0
    request_multiplier: float = 0.0
    api_duration_ms: float = 0.0
    ttft_ms_sum: float = 0.0
    ttft_count: int = 0

    def add(
        self,
        *,
        uncached_input: int,
        input_total: int,
        cache_read: int,
        cache_write: int,
        output: int,
        reasoning: int,
        nano_aiu: int,
        multiplier: float,
        duration_ms: float,
        ttft_ms: float | None = None,
        is_subagent: bool = False,
        calls: int = 1,
    ) -> None:
        self.calls += calls
        if is_subagent:
            self.subagent_calls += calls
        self.uncached_input_tokens += uncached_input
        self.input_tokens_total += input_total
        self.cache_read_tokens += cache_read
        self.cache_write_tokens += cache_write
        self.output_tokens += output
        self.reasoning_tokens += reasoning
        self.total_nano_aiu += nano_aiu
        self.request_multiplier += multiplier
        self.api_duration_ms += duration_ms
        if ttft_ms is not None and ttft_ms > 0:
            self.ttft_ms_sum += ttft_ms
            self.ttft_count += 1

    def to_dict(
        self,
        model: str | None = None,
        *,
        rate_card: RateCard | None = None,
        active_duration_ms: float | None = None,
    ) -> dict[str, Any]:
        total_tokens = (
            self.uncached_input_tokens
            + self.cache_read_tokens
            + self.cache_write_tokens
            + self.output_tokens
        )
        prompt_tokens = (
            self.uncached_input_tokens + self.cache_read_tokens + self.cache_write_tokens
        )
        cache_hit_ratio = (
            round(self.cache_read_tokens / prompt_tokens, 4) if prompt_tokens > 0 else None
        )
        api_minutes = self.api_duration_ms / 60_000.0 if self.api_duration_ms > 0 else 0.0
        eff_ms = (
            active_duration_ms
            if active_duration_ms is not None and active_duration_ms > 0
            else self.api_duration_ms
        )
        eff_minutes = eff_ms / 60_000.0 if eff_ms > 0 else 0.0

        cost_usd: float | None = None
        cost_source = "unpriced"
        if model is not None:
            cost_usd, cost_source = price_usage_bucket(
                model,
                uncached_input_tokens=self.uncached_input_tokens,
                cache_read_tokens=self.cache_read_tokens,
                cache_write_tokens=self.cache_write_tokens,
                output_tokens=self.output_tokens,
                reasoning_tokens=self.reasoning_tokens,
                total_nano_aiu=self.total_nano_aiu,
                rate_card=rate_card,
            )

        return {
            "calls": self.calls,
            "subagent_calls": self.subagent_calls,
            "uncached_input_tokens": self.uncached_input_tokens,
            "input_tokens_total": self.input_tokens_total,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "output_tokens": self.output_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "total_tokens": total_tokens,
            "total_nano_aiu": self.total_nano_aiu,
            "total_aiu": round(self.total_nano_aiu / 1_000_000_000.0, 6),
            "request_multiplier": round(self.request_multiplier, 4),
            "api_duration_ms": round(self.api_duration_ms, 2),
            "avg_ttft_ms": (
                round(self.ttft_ms_sum / self.ttft_count, 2) if self.ttft_count else None
            ),
            "cache_hit_ratio": cache_hit_ratio,
            "tokens_per_api_minute": (
                round(total_tokens / api_minutes, 2) if api_minutes > 0 else None
            ),
            "output_tokens_per_api_minute": (
                round(self.output_tokens / api_minutes, 2) if api_minutes > 0 else None
            ),
            "aiu_per_api_minute": (
                round((self.total_nano_aiu / 1_000_000_000.0) / api_minutes, 6)
                if api_minutes > 0 and self.total_nano_aiu > 0
                else None
            ),
            "cost_usd": cost_usd,
            "cost_source": cost_source,
            "usd_per_api_minute": (
                round(cost_usd / api_minutes, 6)
                if cost_usd is not None and api_minutes > 0
                else None
            ),
            "usd_per_active_minute": (
                round(cost_usd / eff_minutes, 6)
                if cost_usd is not None and eff_minutes > 0
                else None
            ),
        }


def percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    rank = (pct / 100.0) * (len(ordered) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return round(ordered[lo], 2)
    frac = rank - lo
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * frac, 2)


_WORKTREE_RE = re.compile(r"\.worktrees[/\\]([^/\\]+)", re.IGNORECASE)
_WORKTREE_BRANCH_RE = re.compile(r"^worktree/(.+)$")


def extract_worktree_id(
    cwd: str | None, git_root: str | None, branch: str | None
) -> str | None:
    for candidate in (cwd, git_root):
        if candidate:
            match = _WORKTREE_RE.search(candidate)
            if match:
                return match.group(1)
    if branch:
        match = _WORKTREE_BRANCH_RE.match(branch.strip())
        if match:
            return match.group(1)
    return None


_ERROR_CATEGORIES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("timeout", re.compile(r"timed?\s*out|deadline|timeoutexpired", re.IGNORECASE)),
    (
        "permission-denied",
        re.compile(
            r"permission\s+denied|access\s+is\s+denied|eacces|eperm|unauthorized|forbidden",
            re.IGNORECASE,
        ),
    ),
    (
        "not-found",
        re.compile(
            r"no\s+such\s+file|not\s+found|enoent|does\s+not\s+exist|cannot\s+find",
            re.IGNORECASE,
        ),
    ),
    (
        "rate-limited",
        re.compile(r"rate\s*limit|too\s+many\s+requests|\b429\b|throttl", re.IGNORECASE),
    ),
    (
        "network-error",
        re.compile(
            r"connection\s+(refused|reset|closed)|network|dns|econn|ssl|tls|\b50[234]\b",
            re.IGNORECASE,
        ),
    ),
    (
        "parse-or-syntax",
        re.compile(
            r"syntaxerror|jsondecodeerror|parse\s+error|invalid\s+json|yaml", re.IGNORECASE
        ),
    ),
    (
        "assertion-or-test",
        re.compile(r"assertionerror|pytest|failed\s+test|expected\s+.*\bgot\b", re.IGNORECASE),
    ),
    (
        "exit-nonzero",
        re.compile(
            r"exit\s+(code|status)\s+[1-9]|returncode\s+[1-9]|command\s+failed",
            re.IGNORECASE,
        ),
    ),
)


def error_signature(text: str) -> str:
    """Classify tool error text into a content-free allowlisted category."""
    cleaned = text.strip()
    if not cleaned:
        return "empty-error"
    for category, pattern in _ERROR_CATEGORIES:
        if pattern.search(cleaned):
            return category
    return "tool-error"


def args_fingerprint(tool_name: str, args: Any) -> str:
    import hashlib

    try:
        serialized = json.dumps(args, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    except (TypeError, ValueError):
        serialized = str(args)
    digest = hashlib.sha256(f"{tool_name}:{serialized}".encode()).hexdigest()[:12]
    return f"{tool_name}:{digest}"


def finalize_guidance_lists(
    inst: dict[str, dict[str, Any]],
    skills: dict[str, dict[str, Any]],
    files: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], int]:
    inst_list = sorted(
        (
            {**v, "est_tokens": max(1, v["total_chars"] // 4) if v["total_chars"] else 0}
            for v in inst.values()
        ),
        key=lambda x: (-x["total_chars"], x["name"]),
    )
    skills_list = sorted(
        (
            {**v, "est_tokens": max(1, v["total_chars"] // 4) if v["total_chars"] else 0}
            for v in skills.values()
        ),
        key=lambda x: (-x["total_chars"], -x["invocations"], x["skill"]),
    )
    files_list = sorted(
        files.values(), key=lambda x: (-x["est_tokens"], -x["reads"], x["path"])
    )
    total_est = (
        sum(x["est_tokens"] for x in inst_list)
        + sum(x["est_tokens"] for x in skills_list)
        + sum(x["est_tokens"] for x in files_list)
    )
    return inst_list, skills_list, files_list, total_est


def finalize_model_map(
    buckets: dict[str, UsageBucket],
    *,
    rate_card: RateCard | None,
    active_duration_ms: float | None,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    models_out: dict[str, dict[str, Any]] = {}
    totals_bucket = UsageBucket()
    priced_cost_sum = 0.0
    priced_tokens = 0
    unpriced_models: list[str] = []

    for model_name in sorted(buckets):
        b = buckets[model_name]
        b_dict = b.to_dict(
            model_name, rate_card=rate_card, active_duration_ms=active_duration_ms
        )
        models_out[model_name] = b_dict
        totals_bucket.add(
            uncached_input=b.uncached_input_tokens,
            input_total=b.input_tokens_total,
            cache_read=b.cache_read_tokens,
            cache_write=b.cache_write_tokens,
            output=b.output_tokens,
            reasoning=b.reasoning_tokens,
            nano_aiu=b.total_nano_aiu,
            multiplier=b.request_multiplier,
            duration_ms=b.api_duration_ms,
            calls=b.calls,
        )
        totals_bucket.subagent_calls += b.subagent_calls
        if b_dict["cost_usd"] is not None:
            priced_cost_sum += b_dict["cost_usd"]
            priced_tokens += b_dict["total_tokens"]
        else:
            unpriced_models.append(model_name)

    totals_dict = totals_bucket.to_dict(None, active_duration_ms=active_duration_ms)
    if rate_card is not None and not unpriced_models and models_out:
        totals_dict["cost_usd"] = round(priced_cost_sum, 6)
        totals_dict["cost_source"] = "rate-card-complete"
    elif rate_card is not None and priced_tokens > 0:
        totals_dict["cost_usd"] = round(priced_cost_sum, 6)
        totals_dict["cost_source"] = "rate-card-partial"
    else:
        totals_dict["cost_usd"] = None
        totals_dict["cost_source"] = "unpriced"

    api_min = totals_bucket.api_duration_ms / 60_000.0
    act_min = (active_duration_ms or 0.0) / 60_000.0
    if totals_dict["cost_usd"] is not None:
        totals_dict["usd_per_api_minute"] = (
            round(totals_dict["cost_usd"] / api_min, 6) if api_min > 0 else None
        )
        totals_dict["usd_per_active_minute"] = (
            round(totals_dict["cost_usd"] / act_min, 6)
            if act_min > 0
            else totals_dict["usd_per_api_minute"]
        )
    totals_dict["priced_token_ratio"] = (
        round(priced_tokens / totals_dict["total_tokens"], 4)
        if totals_dict["total_tokens"] > 0 and rate_card is not None
        else None
    )
    totals_dict["unpriced_models"] = unpriced_models
    totals_dict["currency"] = rate_card.currency if rate_card is not None else None
    return models_out, totals_dict


def extract_repo_name(
    repository: str | None,
    origin: dict[str, Any],
    git_root: str | None,
    cwd: str | None,
) -> str | None:
    if repository and isinstance(repository, str) and repository.strip():
        return repository.strip()
    origin_repo = origin.get("source_repo") or origin.get("repo")
    if isinstance(origin_repo, str) and origin_repo.strip():
        return origin_repo.strip()
    for candidate in (git_root, cwd):
        if not candidate:
            continue
        norm = candidate.replace("\\", "/").rstrip("/")
        wt = re.search(r"/([^/]+)\.worktrees(?:/|$)", norm, re.IGNORECASE)
        if wt:
            return wt.group(1)
        leaf = norm.rsplit("/", 1)[-1]
        if leaf and not leaf.endswith(":"):
            return leaf
    return None


def detect_archive_wrapper_prefix(member_names: Iterable[str], session_id: str) -> str:
    """Return ``'<session_id>/'`` for a legacy wrapped archive, else ``''``."""
    names = [m for m in member_names if m]
    if not names or sessions.EVENTS_MEMBER in names:
        return ""
    prefix = f"{session_id}/"
    if not all(name.startswith(prefix) and len(name) > len(prefix) for name in names):
        return ""
    stripped = [name[len(prefix) :] for name in names]
    if sessions.EVENTS_MEMBER not in stripped or len(set(stripped)) != len(stripped):
        return ""
    return prefix


def read_usage_evidence_fallback(ref: sessions.SessionRef) -> list[dict[str, Any]]:
    raw = sessions.read_member(ref, "usage-evidence.json")
    if not raw and ref.is_archive:
        codec = sessions.codec_for_archive(ref.path)
        prefix = detect_archive_wrapper_prefix(codec.list_members(ref.path), ref.id)
        if prefix:
            raw = codec.read_member(ref.path, f"{prefix}usage-evidence.json")
    if not raw:
        return []
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return []
    records = payload.get("records")
    if not isinstance(records, list):
        return []
    by_source: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in records:
        if isinstance(rec, dict) and isinstance(rec.get("source"), str):
            by_source[rec["source"]].append(rec)
    if by_source.get("session-store"):
        return by_source["session-store"]
    return by_source.get("transcript", [])


def path_to_ref(session_path: Path) -> sessions.SessionRef:
    resolved = session_path.expanduser().resolve()
    if resolved.is_dir():
        return sessions.SessionRef(id=resolved.name, kind="live", path=resolved)
    stem = sessions.archive_stem(resolved)
    if resolved.is_file() and stem is not None:
        return sessions.SessionRef(
            id=stem, kind="archive", path=resolved, store=resolved.parent
        )
    raise FileNotFoundError(f"not a live session directory or archive: {session_path}")


def _is_journal_segment_name(name: str) -> bool:
    from agent_logger.journal_chain import segment_number

    return name == HEAD_SEGMENT or segment_number(name) is not None


def iter_events_lines(
    ref: sessions.SessionRef,
    *,
    since_cutoff_epoch: float | None = None,
    chain_status_sink: list[Any] | None = None,
) -> Iterator[str]:
    import io

    from agent_logger.journal_chain import (
        JournalChainStatus,
        is_plain_segment,
        iter_history_lines_with_status,
    )
    from agent_logger.session_codecs import MAX_ARCHIVE_BYTES

    sink: list[JournalChainStatus] = []

    if ref.kind == "live":
        base_opener = live_segment_opener(ref.path)

        @contextmanager
        def _live_opener(name: str) -> Iterator[Iterable[str] | None]:
            seg_path = ref.path / name
            if not is_plain_segment(seg_path):
                yield None
                return
            if since_cutoff_epoch is not None and name != HEAD_SEGMENT:
                try:
                    if seg_path.stat().st_mtime < since_cutoff_epoch:
                        yield None
                        return
                except OSError:
                    yield None
                    return
            with base_opener(name) as lines:
                yield lines

        yield from iter_history_lines_with_status(_live_opener, sink)
        if chain_status_sink is not None and sink:
            chain_status_sink.append(sink[-1])
        return

    codec = sessions.codec_for_archive(ref.path)
    prefix = f"{ref.id}/"

    def _wanted_journal(member: str) -> bool:
        if _is_journal_segment_name(member):
            return True
        return member.startswith(prefix) and _is_journal_segment_name(member[len(prefix) :])

    try:
        raw_members = codec.read_members_bounded(
            ref.path, _wanted_journal, max_bytes=MAX_ARCHIVE_BYTES
        )
    except ValueError as exc:
        if "bounded member reads" not in str(exc):
            raise
        raw_members = {}
        names = codec.list_members(ref.path)
        wrap = detect_archive_wrapper_prefix(names, ref.id)
        for m in names:
            stripped = m[len(wrap) :] if wrap and m.startswith(wrap) else m
            if _is_journal_segment_name(stripped):
                data = codec.read_member(ref.path, m)
                if data is not None:
                    raw_members[m] = data

    # Use wrapped members only when the archive is a validated <session_id>/ wrapper.
    if HEAD_SEGMENT in raw_members:
        by_segment = {k: v for k, v in raw_members.items() if _is_journal_segment_name(k)}
    else:
        all_names = codec.list_members(ref.path)
        wrap = detect_archive_wrapper_prefix(all_names, ref.id)
        by_segment = (
            {
                k[len(wrap) :]: v
                for k, v in raw_members.items()
                if k.startswith(wrap) and _is_journal_segment_name(k[len(wrap) :])
            }
            if wrap
            else {}
        )

    @contextmanager
    def _mem_opener(name: str) -> Iterator[Iterable[str] | None]:
        blob = by_segment.get(name)
        if blob is None:
            yield None
            return
        with io.TextIOWrapper(
            io.BytesIO(blob), encoding="utf-8", errors="replace", newline="\n"
        ) as text:
            yield text

    yield from iter_history_lines_with_status(_mem_opener, sink)
    if chain_status_sink is not None and sink:
        chain_status_sink.append(sink[-1])


_SCHEMA_ERA_BY_SOURCE: dict[str, str] = {
    "transcript-usage-record": "usage-record",
    "transcript-assistant-usage": "assistant-usage",
    "usage-evidence": "usage-evidence",
    "shutdown-snapshot": "shutdown-snapshot",
    "none": "no-usage",
}


def build_session_provenance(
    ref: sessions.SessionRef,
    *,
    accounting_source: str,
    source_layout: str | None = None,
    venue_kind: str | None = None,
    chain_status: Any | None = None,
) -> dict[str, Any]:
    """Assemble the content-free provenance block for a session analytics record."""
    archive_codec: str | None = None
    if ref.is_archive:
        try:
            archive_codec = sessions.codec_for_archive(ref.path).name
        except ValueError:
            archive_codec = None

    if chain_status is not None:
        journal_segments = int(chain_status.segment_count)
        missing_predecessor = chain_status.missing_predecessor
        invalid_predecessor = chain_status.invalid_predecessor
        limit_exceeded = bool(chain_status.limit_exceeded)
        declared_rotation = bool(chain_status.declared_rotation)
        chain_complete = bool(chain_status.complete)
    else:
        journal_segments, missing_predecessor = inspect_session_journal_chain(ref)
        invalid_predecessor = None
        limit_exceeded = False
        declared_rotation = journal_segments > 1 or missing_predecessor is not None
        chain_complete = missing_predecessor is None

    effective_layout = source_layout or "unknown"
    effective_venue = venue_kind or (
        "codespace"
        if effective_layout == "codespace"
        else "container"
        if effective_layout == "container"
        else "machine"
        if effective_layout == "state-root"
        else "unknown"
    )
    return {
        "storage_kind": ref.kind,
        "archive_codec": archive_codec,
        "source_layout": effective_layout,
        "venue_kind": effective_venue,
        "journal_segments": journal_segments,
        "journal_rotated": declared_rotation,
        "missing_journal_predecessor": missing_predecessor,
        "invalid_journal_predecessor": invalid_predecessor,
        "journal_limit_exceeded": limit_exceeded,
        "journal_chain_complete": chain_complete,
        "schema_era": _SCHEMA_ERA_BY_SOURCE.get(accounting_source, "unknown"),
    }


def inspect_session_journal_chain(ref: sessions.SessionRef) -> tuple[int, str | None]:
    """Return ``(segment_count, missing_predecessor)`` for a live or archived session."""
    sink: list[Any] = []
    for _ in iter_events_lines(ref, chain_status_sink=sink):
        break
    if not sink:
        return 0, None
    return int(sink[-1].segment_count), sink[-1].missing_predecessor


