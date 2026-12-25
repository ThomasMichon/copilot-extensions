"""Cache-only stale-PR author reminder evaluator and canonical durable marker codec."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import re
from typing import Any

from .repository_activity import review_evidence
from .repository_author import next_action
from .repository_contract import RepositoryIdentity, normalize_exclude_authors

PROTOCOL = "agent-pull-requests.stale-reminders/v1"
MARKER_PROTOCOL = "agent-pull-requests:stale-reminder/v1"
MARKER_TAG = "agent-pull-requests:stale-reminder"
DEFAULT_ATTRIBUTION_HEADER = "*The following contribution was assisted using Copilot.*"

DEFAULT_THRESHOLDS: tuple[tuple[str, int], ...] = (
    ("1d", 86_400),
    ("3d", 259_200),
    ("7d", 604_800),
)
DEFAULT_ACTIONS: tuple[str, ...] = ("address_review", "re_request_review", "rebase")
ALLOWED_ACTIONS = frozenset({
    "address_review",
    "re_request_review",
    "rebase",
})
COMMENT_STATUSES = frozenset({
    "disabled",
    "dry_run",
    "posted",
    "already_present",
    "failed",
})

_MAX_THRESHOLDS = 16
_MIN_THRESHOLD_SECONDS = 60
_MAX_THRESHOLD_SECONDS = 365 * 86_400
_LABEL_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
_SHORTHAND_RE = re.compile(r"^([1-9][0-9]{0,6})([smhdw])$")
_UNIT_SECONDS: dict[str, int] = {
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86_400,
    "w": 7 * 86_400,
}
_REVIEW_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_MARKER_STRICT_RE = re.compile(
    r"<!--\s*agent-pull-requests:stale-reminder\s+"
    r"v=1\s+"
    r"milestone=([A-Za-z0-9._-]{1,32})\s+"
    r"review=([A-Za-z0-9_.:-]{1,128})\s+"
    r"due=([0-9]{4}-[0-9]{2}-[0-9]{2})\s*-->"
)
_SELF_ECHO_RE = re.compile(r"<!--\s*agent-pull-requests:stale-reminder\b[^>]*-->")
_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_/`])@([A-Za-z0-9][A-Za-z0-9_.-]{0,127})")
_AUTHOR_LOGIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_CHANGES_STATES = frozenset(("REQUEST_CHANGES", "CHANGES_REQUESTED"))
_BOT_LOGINS = frozenset({
    "copilot",
    "copilot-pull-request-reviewer",
    "github-actions",
    "dependabot",
    "renovate",
})
_ACTION_SUMMARIES: dict[str, tuple[str, str]] = {
    "address_review": (
        "standing change request on the current head commit",
        "Address the standing review feedback and push updated commits or reply in the PR.",
    ),
    "re_request_review": (
        "standing change request from an earlier commit",
        "Re-request review once the earlier feedback has been addressed.",
    ),
    "rebase": (
        "merge conflict with the base branch",
        "Rebase or merge the base branch to resolve conflicts.",
    ),
    "fix_checks": (
        "failing required checks",
        "Inspect and fix the failing checks on this pull request.",
    ),
    "mark_ready": (
        "pull request still marked as draft",
        "Mark the pull request ready for review when it is complete.",
    ),
    "merge_consent": (
        "approved and ready to merge",
        "Complete or merge the approved pull request.",
    ),
}


@dataclass(frozen=True)
class StaleReminderMarker:
    version: int
    milestone: str
    review: str
    due: str


def is_bot_login(login: object) -> bool:
    if not isinstance(login, str):
        return False
    low = login.strip().casefold()
    if not low:
        return False
    return low in _BOT_LOGINS or low.endswith("[bot]") or low.startswith("app/")


def format_marker(milestone: str, review: str, due: str) -> str:
    """Format the canonical cross-forge durable milestone marker."""
    if not isinstance(milestone, str) or _LABEL_RE.fullmatch(milestone) is None:
        raise ValueError("invalid stale-reminder milestone label")
    if not isinstance(review, str) or _REVIEW_TOKEN_RE.fullmatch(review) is None:
        raise ValueError("invalid stale-reminder review token")
    if not isinstance(due, str) or _DATE_RE.fullmatch(due) is None:
        raise ValueError("invalid stale-reminder due date")
    return f"<!-- {MARKER_TAG} v=1 milestone={milestone} review={review} due={due} -->"


def parse_markers(body: object) -> list[StaleReminderMarker]:
    """Extract all valid canonical stale-reminder markers from a comment body."""
    if not isinstance(body, str) or MARKER_TAG not in body:
        return []
    return [
        StaleReminderMarker(
            version=1,
            milestone=match.group(1),
            review=match.group(2),
            due=match.group(3),
        )
        for match in _MARKER_STRICT_RE.finditer(body)
    ]


def is_self_echo_comment(body: object) -> bool:
    """Return True when a PR comment carries a service stale-reminder marker."""
    return isinstance(body, str) and _SELF_ECHO_RE.search(body) is not None


def filter_non_echo_comments(comments: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Drop self-posted stale-reminder comments so they never count as author/reviewer activity."""
    result: list[dict[str, Any]] = []
    for item in comments:
        if not isinstance(item, Mapping):
            continue
        body = item.get("body")
        if body is None:
            body = item.get("content")
        if is_self_echo_comment(body):
            continue
        result.append(dict(item))
    return result


def existing_milestones_for_review(
    comments: Iterable[Mapping[str, Any]], *, review: str,
) -> set[str]:
    """Return every milestone label already marked on PR comments for the given waiting review."""
    found: set[str] = set()
    for item in comments:
        if not isinstance(item, Mapping):
            continue
        body = item.get("body")
        if body is None:
            body = item.get("content")
        for marker in parse_markers(body):
            if marker.review == review:
                found.add(marker.milestone)
    return found


def find_comment_for_milestone(
    comments: Iterable[Mapping[str, Any]],
    *,
    review: str,
    milestone: str,
    thresholds: tuple[tuple[str, int], ...],
) -> dict[str, Any] | None:
    """Return an existing PR comment if this milestone or a higher one is already marked."""
    order = {label: seconds for label, seconds in thresholds}
    target_seconds = order.get(milestone)
    for item in comments:
        if not isinstance(item, Mapping):
            continue
        body = item.get("body")
        if body is None:
            body = item.get("content")
        for marker in parse_markers(body):
            if marker.review != review:
                continue
            if marker.milestone == milestone:
                return dict(item)
            existing_seconds = order.get(marker.milestone)
            if (
                target_seconds is not None
                and existing_seconds is not None
                and existing_seconds >= target_seconds
            ):
                return dict(item)
    return None


def parse_thresholds(raw: object) -> tuple[tuple[str, int], ...]:
    """Parse bounded, unique milestone thresholds from shorthand strings or label/seconds dicts."""
    if raw is None:
        return DEFAULT_THRESHOLDS
    if not isinstance(raw, list) or not 1 <= len(raw) <= _MAX_THRESHOLDS:
        raise ValueError("thresholds must be a non-empty bounded list (1..16)")
    parsed: list[tuple[str, int]] = []
    seen_labels: set[str] = set()
    seen_seconds: set[int] = set()
    for entry in raw:
        if isinstance(entry, str):
            match = _SHORTHAND_RE.fullmatch(entry.strip())
            if match is None:
                raise ValueError(f"invalid threshold shorthand: {entry!r}")
            label = entry.strip()
            seconds = int(match.group(1)) * _UNIT_SECONDS[match.group(2)]
        elif isinstance(entry, dict) and set(entry) == {"label", "seconds"}:
            label = entry["label"]
            seconds = entry["seconds"]
            if not isinstance(label, str) or _LABEL_RE.fullmatch(label) is None:
                raise ValueError("invalid threshold label")
            if type(seconds) is not int:
                raise ValueError("threshold seconds must be an integer")
        else:
            raise ValueError("each threshold must be a shorthand string or {label, seconds}")
        if not _MIN_THRESHOLD_SECONDS <= seconds <= _MAX_THRESHOLD_SECONDS:
            raise ValueError("threshold seconds out of bounded range (60..31536000)")
        if label in seen_labels or seconds in seen_seconds:
            raise ValueError("duplicate threshold label or duration")
        seen_labels.add(label)
        seen_seconds.add(seconds)
        parsed.append((label, seconds))
    parsed.sort(key=lambda item: item[1])
    return tuple(parsed)


def parse_actions(raw: object) -> tuple[str, ...]:
    """Validate configured author actions eligible for stale-PR reminders."""
    if raw is None:
        return DEFAULT_ACTIONS
    if not isinstance(raw, list) or not raw or len(raw) > len(ALLOWED_ACTIONS):
        raise ValueError("actions must be a non-empty bounded list of author actions")
    seen: list[str] = []
    for item in raw:
        if not isinstance(item, str) or item not in ALLOWED_ACTIONS or item in seen:
            raise ValueError(f"invalid or duplicate stale-reminder action: {item!r}")
        seen.append(item)
    return tuple(seen)


@dataclass(frozen=True)
class StaleReminderPolicy:
    thresholds: tuple[tuple[str, int], ...] = DEFAULT_THRESHOLDS
    exclude_authors: tuple[str, ...] = ()
    actions: tuple[str, ...] = DEFAULT_ACTIONS
    not_before: int | None = None
    max_age_seconds: int = 1800
    ignore_bot_reviewers: bool = True

    def __post_init__(self) -> None:
        if not self.thresholds or len(self.thresholds) > _MAX_THRESHOLDS:
            raise ValueError("invalid stale-reminder thresholds")
        if self.not_before is not None and (
            type(self.not_before) is not int or not 0 <= self.not_before <= 2**53 - 1
        ):
            raise ValueError("not_before must be a non-negative unix timestamp integer")
        if type(self.max_age_seconds) is not int or not 1 <= self.max_age_seconds <= 86_400:
            raise ValueError("max_age_seconds must be an integer from 1 to 86400")
        if type(self.ignore_bot_reviewers) is not bool:
            raise ValueError("ignore_bot_reviewers must be a boolean")

    @classmethod
    def parse(cls, raw: object, *, provider: str) -> StaleReminderPolicy:
        if raw is None:
            return cls()
        if not isinstance(raw, dict):
            raise ValueError("stale-reminder policy must be a mapping")
        allowed = {
            "thresholds",
            "exclude_authors",
            "actions",
            "not_before",
            "max_age_seconds",
            "ignore_bot_reviewers",
        }
        extra = set(raw) - allowed
        if extra:
            raise ValueError(f"unknown stale-reminder policy fields: {sorted(extra)}")
        return cls(
            thresholds=parse_thresholds(raw.get("thresholds")),
            exclude_authors=normalize_exclude_authors(raw.get("exclude_authors"), provider),
            actions=parse_actions(raw.get("actions")),
            not_before=raw.get("not_before"),
            max_age_seconds=raw.get("max_age_seconds", 1800),
            ignore_bot_reviewers=raw.get("ignore_bot_reviewers", True),
        )

    def document(self) -> dict[str, Any]:
        return {
            "thresholds": [
                {"label": label, "seconds": seconds} for label, seconds in self.thresholds
            ],
            "exclude_authors": list(self.exclude_authors),
            "actions": list(self.actions),
            "not_before": self.not_before,
            "max_age_seconds": self.max_age_seconds,
            "ignore_bot_reviewers": self.ignore_bot_reviewers,
        }


def sanitize_mentions(text: str) -> str:
    """Wrap unintended @mentions inside untrusted text in backticks so forges do not notify them."""
    return _MENTION_RE.sub(lambda match: f"`@{match.group(1)}`", text)


def _format_utc(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _format_due_date(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime("%Y-%m-%d")


def render_stale_reminder_comment(
    candidate: Mapping[str, Any],
    *,
    attribution_header: str = DEFAULT_ATTRIBUTION_HEADER,
    provider: str = "github",
) -> str:
    """Render an attributed, mention-safe in-PR stale reminder carrying the canonical marker."""
    if (
        not isinstance(attribution_header, str)
        or not attribution_header.strip()
        or "\0" in attribution_header
    ):
        raise ValueError("attribution_header must be a non-empty string without NUL bytes")
    author = candidate.get("author")
    if (
        not isinstance(author, str)
        or _AUTHOR_LOGIN_RE.fullmatch(author) is None
        or author.casefold() == "copilot"
        or is_bot_login(author)
    ):
        raise ValueError("reminder comment requires a valid non-bot author login")
    milestone = str(candidate["milestone"])
    waiting_since = int(candidate["waiting_since"])
    action = str(candidate["action"])
    marker = str(candidate["marker"])
    if not parse_markers(marker):
        raise ValueError("reminder comment requires a valid canonical durable marker")
    summary, next_step = _ACTION_SUMMARIES.get(
        action, ("waiting on author action", "Review the open feedback and update this pull request."),
    )
    reviewer = candidate.get("waiting_reviewer")
    reviewer_note = ""
    if isinstance(reviewer, str) and reviewer.strip():
        safe_reviewer = sanitize_mentions(reviewer.strip())
        reviewer_note = f" from `{safe_reviewer}`"
    mention = f"@<{author}>" if provider == "azure-devops" and _UUID_RE.fullmatch(author) else f"@{author}"
    lines = [
        attribution_header.strip(),
        "",
        (
            f"{mention} — reminder (`{milestone}`): this pull request has been waiting on author "
            f"action since `{_format_utc(waiting_since)}` ({summary}{reviewer_note})."
        ),
        "",
        f"- **Next step:** {next_step}",
        f"- **Milestone:** `{milestone}`",
        "",
        marker,
    ]
    return "\n".join(lines)


def _standing_review_wait(
    facts: dict[str, Any],
    observed_at: int,
    evidence: list[dict[str, Any]],
    *,
    ignore_bot_reviewers: bool,
) -> tuple[int, str, str] | None:
    """Return ``(waiting_since, waiting_review_id, waiting_reviewer)`` for standing change requests."""
    evidence_ids = {row.get("id") for row in evidence if isinstance(row, dict)}
    candidates: list[tuple[int, int, str]] = []
    for row in facts.get("reviews") or ():
        if not isinstance(row, dict):
            continue
        if row.get("id") not in evidence_ids or row.get("state") not in _CHANGES_STATES:
            continue
        user = row.get("user")
        if ignore_bot_reviewers and is_bot_login(user):
            continue
        parsed = review_evidence(row, observed_at)
        if parsed is None or not isinstance(user, str):
            continue
        candidates.append((int(parsed.submitted_at), parsed.review_id, user))
    if not candidates:
        return None
    submitted_at, review_id, reviewer = max(candidates, key=lambda item: (item[0], item[1]))
    return submitted_at, str(review_id), reviewer


def evaluate_pull(
    pull: dict[str, Any], *, policy: StaleReminderPolicy, now: int,
) -> dict[str, Any]:
    """Evaluate one cached PR for due author-action stale reminders."""
    number = pull["number"]
    facts = pull.get("facts")
    if not pull.get("member") or not isinstance(facts, dict):
        return {"pr": number, "eligible": False, "reason": "not-an-active-member"}
    if facts.get("merged") is True or facts.get("pr_state") != "open":
        return {"pr": number, "eligible": False, "reason": "not-open"}
    if facts.get("draft") is True:
        return {"pr": number, "eligible": False, "reason": "draft"}
    author = facts.get("author")
    if not isinstance(author, str) or not author.strip():
        return {"pr": number, "eligible": False, "reason": "author-unavailable"}
    if is_bot_login(author):
        return {"pr": number, "author": author, "eligible": False, "reason": "bot-author"}
    if author.casefold() in set(policy.exclude_authors):
        return {"pr": number, "author": author, "eligible": False, "reason": "excluded-author"}

    # Filter bot reviews BEFORE selecting standing verdicts so a bot change request on the
    # current head cannot shadow a human change request on an earlier head.
    eval_pull = pull
    had_bot_changes = False
    if policy.ignore_bot_reviewers and isinstance(facts.get("reviews"), list):
        raw_reviews = facts["reviews"]
        filtered_reviews = []
        for rev in raw_reviews:
            if isinstance(rev, dict) and is_bot_login(rev.get("user")):
                if rev.get("state") in _CHANGES_STATES and rev.get("dismissed") is False:
                    had_bot_changes = True
                continue
            filtered_reviews.append(rev)
        if len(filtered_reviews) != len(raw_reviews):
            eval_pull = {**pull, "facts": {**facts, "reviews": filtered_reviews}}

    action_doc = next_action(eval_pull, now=now, max_age_seconds=policy.max_age_seconds)
    action_name = action_doc["action"]
    action_reason = action_doc["reason"]
    if action_name not in policy.actions:
        skip_reason = (
            "bot-only-review"
            if had_bot_changes and action_name not in ("unknown", "none")
            else (action_reason if action_name in ("unknown", "none") else "not-waiting-on-author")
        )
        return {
            "pr": number,
            "author": author,
            "action": action_name,
            "eligible": False,
            "reason": skip_reason,
        }

    head_sha = str(facts.get("head_sha") or "")
    observed_at = pull.get("observed_at")
    raw_activity = pull.get("activity")
    activity: dict[str, Any] = raw_activity if isinstance(raw_activity, dict) else {}
    waiting_reviewer: str | None = None
    if action_name in ("address_review", "re_request_review"):
        if type(observed_at) is not int:
            return {"pr": number, "author": author, "eligible": False, "reason": "observation-unavailable"}
        standing = _standing_review_wait(
            eval_pull["facts"],
            observed_at,
            list(action_doc.get("evidence") or ()),
            ignore_bot_reviewers=policy.ignore_bot_reviewers,
        )
        if standing is None:
            return {
                "pr": number,
                "author": author,
                "action": action_name,
                "eligible": False,
                "reason": "bot-only-review" if policy.ignore_bot_reviewers else "review-evidence-unavailable",
            }
        waiting_since, waiting_review_id, waiting_reviewer = standing
    elif action_name == "rebase":
        cause = activity.get("conflict")
        if (
            not isinstance(cause, dict)
            or type(cause.get("since")) is not int
            or not head_sha
        ):
            return {"pr": number, "author": author, "eligible": False, "reason": "conflict-activity-unavailable"}
        waiting_since = cause["since"]
        # Pure forge-derived commit identity survives simultaneous cache + ledger loss across UTC days
        # and stays stable across base-only updates while the head remains continuously conflicted.
        waiting_review_id = f"conflict:{head_sha[:12]}"
    else:
        return {"pr": number, "author": author, "eligible": False, "reason": "unsupported-action"}

    if policy.not_before is not None and waiting_since < policy.not_before:
        return {
            "pr": number,
            "author": author,
            "action": action_name,
            "waiting_since": waiting_since,
            "waiting_review_id": waiting_review_id,
            "eligible": False,
            "reason": "before-not-before",
        }

    elapsed = now - waiting_since
    due_thresholds = [(label, secs) for label, secs in policy.thresholds if elapsed >= secs]
    if not due_thresholds:
        next_label, next_secs = policy.thresholds[0]
        return {
            "pr": number,
            "author": author,
            "action": action_name,
            "waiting_since": waiting_since,
            "waiting_review_id": waiting_review_id,
            "waiting_reviewer": waiting_reviewer,
            "elapsed_seconds": max(0, elapsed),
            "next_milestone": next_label,
            "next_due_at": waiting_since + next_secs,
            "eligible": False,
            "reason": "below-threshold",
        }

    # Highest-due-only milestone selection prevents catch-up comment bursts.
    milestone, threshold_seconds = due_thresholds[-1]
    due_at = waiting_since + threshold_seconds
    marker = format_marker(milestone, waiting_review_id, _format_due_date(due_at))
    next_pair = next(
        ((label, secs) for label, secs in policy.thresholds if secs > threshold_seconds),
        None,
    )
    return {
        "pr": number,
        "author": author,
        "title": str(facts.get("title") or ""),
        "head_sha": head_sha,
        "action": action_name,
        "reason": action_reason,
        "eligible": True,
        "milestone": milestone,
        "threshold_seconds": threshold_seconds,
        "waiting_since": waiting_since,
        "waiting_review_id": waiting_review_id,
        "waiting_reviewer": waiting_reviewer,
        "elapsed_seconds": elapsed,
        "due_at": due_at,
        "marker": marker,
        "next_milestone": next_pair[0] if next_pair else None,
        "next_due_at": waiting_since + next_pair[1] if next_pair else None,
    }


def evaluate_repository(
    state: dict[str, Any],
    identity: RepositoryIdentity,
    consumer: str,
    *,
    now: int,
    policy: StaleReminderPolicy,
) -> dict[str, Any]:
    """Evaluate all active PRs in one cached repository without any forge IO."""
    repository = next(
        (
            row for row in state["repositories"]
            if RepositoryIdentity.parse(row["identity"]).key == identity.key
        ),
        None,
    )
    inventory = repository["inventory"] if repository else {"outcome": "unknown"}
    observed = inventory.get("observed_at")
    coverage = (
        "complete"
        if inventory.get("outcome") == "complete"
        and type(observed) is int
        and 0 <= now - observed < policy.max_age_seconds
        else "unavailable"
    )
    due: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    if coverage == "complete" and repository is not None:
        pulls = sorted(
            (pull for pull in repository["pulls"] if pull.get("member")),
            key=lambda pull: pull["number"],
        )
        for pull in pulls:
            evaluated = evaluate_pull(pull, policy=policy, now=now)
            if evaluated["eligible"]:
                due.append(evaluated)
            else:
                skipped.append(evaluated)
    return {
        "protocol": PROTOCOL,
        "marker_protocol": MARKER_PROTOCOL,
        "identity": identity.document(),
        "consumer": consumer,
        "now": now,
        "event_cursor": state["next_sequence"] - 1,
        "inventory": inventory,
        "coverage": coverage,
        "policy": policy.document(),
        "counts": {
            "due": len(due),
            "skipped": len(skipped),
            "total": len(due) + len(skipped),
        },
        "due": due,
        "skipped": skipped,
    }


def build_event_facts(
    candidate: Mapping[str, Any],
    *,
    forge_comment_status: str,
    forge_comment_id: int | None = None,
    forge_comment_url: str | None = None,
    forge_comment_error: str = "",
) -> dict[str, Any]:
    """Build a bounded, validated ``stale_reminder_due`` event payload."""
    facts = {
        "author": str(candidate["author"]),
        "title": str(candidate.get("title") or "")[:512],
        "head_sha": str(candidate.get("head_sha") or ""),
        "action": str(candidate["action"]),
        "reason": str(candidate["reason"]),
        "milestone": str(candidate["milestone"]),
        "threshold_seconds": int(candidate["threshold_seconds"]),
        "waiting_since": int(candidate["waiting_since"]),
        "waiting_review_id": str(candidate["waiting_review_id"]),
        "waiting_reviewer": (
            str(candidate["waiting_reviewer"])
            if candidate.get("waiting_reviewer") is not None
            else None
        ),
        "due_at": int(candidate["due_at"]),
        "marker": str(candidate["marker"]),
        "forge_comment_status": forge_comment_status,
        "forge_comment_id": forge_comment_id,
        "forge_comment_url": forge_comment_url,
        "forge_comment_error": forge_comment_error[:256],
    }
    validate_event_facts(facts)
    return facts


_EVENT_FACT_KEYS = frozenset({
    "author",
    "title",
    "head_sha",
    "action",
    "reason",
    "milestone",
    "threshold_seconds",
    "waiting_since",
    "waiting_review_id",
    "waiting_reviewer",
    "due_at",
    "marker",
    "forge_comment_status",
    "forge_comment_id",
    "forge_comment_url",
    "forge_comment_error",
})


def validate_event_facts(value: object) -> None:
    """Validate durable ``stale_reminder_due`` event facts stored in ReplayStore."""
    if not isinstance(value, dict) or set(value) != _EVENT_FACT_KEYS:
        raise ValueError("invalid stale_reminder_due event fields")
    if (
        not isinstance(value["author"], str)
        or not 1 <= len(value["author"]) <= 128
        or not isinstance(value["title"], str)
        or len(value["title"]) > 512
        or not isinstance(value["head_sha"], str)
        or len(value["head_sha"]) > 64
        or not isinstance(value["action"], str)
        or value["action"] not in ALLOWED_ACTIONS
        or not isinstance(value["reason"], str)
        or not 1 <= len(value["reason"]) <= 128
        or not isinstance(value["milestone"], str)
        or _LABEL_RE.fullmatch(value["milestone"]) is None
        or type(value["threshold_seconds"]) is not int
        or not _MIN_THRESHOLD_SECONDS <= value["threshold_seconds"] <= _MAX_THRESHOLD_SECONDS
        or type(value["waiting_since"]) is not int
        or value["waiting_since"] < 0
        or not isinstance(value["waiting_review_id"], str)
        or _REVIEW_TOKEN_RE.fullmatch(value["waiting_review_id"]) is None
        or (
            value["waiting_reviewer"] is not None
            and (not isinstance(value["waiting_reviewer"], str) or not 1 <= len(value["waiting_reviewer"]) <= 128)
        )
        or type(value["due_at"]) is not int
        or value["due_at"] < value["waiting_since"]
        or not isinstance(value["marker"], str)
        or not parse_markers(value["marker"])
        or value["forge_comment_status"] not in COMMENT_STATUSES
        or (
            value["forge_comment_id"] is not None
            and (type(value["forge_comment_id"]) is not int or value["forge_comment_id"] < 1)
        )
        or (
            value["forge_comment_url"] is not None
            and (
                not isinstance(value["forge_comment_url"], str)
                or not value["forge_comment_url"].startswith("https://")
                or len(value["forge_comment_url"]) > 1024
            )
        )
        or not isinstance(value["forge_comment_error"], str)
        or len(value["forge_comment_error"]) > 256
    ):
        raise ValueError("invalid stale_reminder_due event facts")
    if len(json.dumps(value, allow_nan=False).encode("utf-8")) > 4096:
        raise ValueError("stale_reminder_due event exceeds byte bound")


def capability() -> dict[str, Any]:
    """Advertise cache-only stale-reminder query and durable event-stream support."""
    return {
        "protocol": PROTOCOL,
        "marker_protocol": MARKER_PROTOCOL,
        "operation": "stale-reminders",
        "event_kind": "stale_reminder_due",
        "effects": "none",
        "forge_reads": False,
        "storage": "repository_activity_version:1",
        "event_storage": "repository_stale_reminders_version:1",
    }


def validate_extension(
    document: dict[str, Any], *, selected: bool, activity: bool,
) -> tuple[str, ...]:
    """Validate optional ``repository_stale_reminders_version`` envelope ownership."""
    from .watch_replay_store import ReplayStoreInvalid

    present = "repository_stale_reminders_version" in document
    if present != selected or (
        present
        and (
            not activity
            or type(document["repository_stale_reminders_version"]) is not int
            or document["repository_stale_reminders_version"] != 1
        )
    ):
        raise ReplayStoreInvalid("repository stale-reminders reader unavailable for adopted owner")
    return ("repository_stale_reminders_version",) if present else ()


def adopt(
    store: Any,
    *,
    lifecycle_checkpoint: Any,
    expires_at: int,
    checkpoint: Any = None,
) -> dict[str, str]:
    """Upgrade a valid activity-enabled envelope to admit ``stale_reminder_due`` events."""
    import copy

    if not store.repository_stale_reminders or not callable(lifecycle_checkpoint):
        raise ValueError("selected stale-reminders owner and reader lifecycle required")
    store.check_current(expires_at, checkpoint)
    with store._lock() as lock:
        store.check_current(expires_at, checkpoint)
        lifecycle_checkpoint()
        document = store._read_document()
        if "repository_stale_reminders_version" in document:
            store._validate_owner(document)
            return {"status": "already_adopted"}
        prior = copy.copy(store)
        prior.repository_stale_reminders = False
        prior._validate_owner(document)
        selected = copy.deepcopy(document)
        selected["repository_stale_reminders_version"] = 1
        store._validate_owner(selected)
        lock.assert_owned()
        lifecycle_checkpoint()
        store.check_current(expires_at, checkpoint)
        from .watch_storage import _atomic_write_json
        _atomic_write_json(store.path, selected)
        store.check_current(expires_at, checkpoint)
        return {"status": "adopted"}


def retire(
    store: Any,
    *,
    lifecycle_checkpoint: Any,
    expires_at: int,
    checkpoint: Any = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Explicit rollback to ``repository_activity_version:1`` once reminder events are settled."""
    import copy
    from .repository_contract import RepositoryBackpressure
    from .repository_projection import _active, _registration_protects

    if not store.repository_stale_reminders or not callable(lifecycle_checkpoint):
        raise ValueError("selected stale-reminders owner and reader lifecycle required")
    if type(dry_run) is not bool:
        raise ValueError("dry_run must be a boolean")
    store.check_current(expires_at, checkpoint)
    with store._lock() as lock:
        store.check_current(expires_at, checkpoint)
        lifecycle_checkpoint()
        document = store._read_document()
        if "repository_stale_reminders_version" not in document:
            prior = copy.copy(store)
            prior.repository_stale_reminders = False
            prior._validate_owner(document)
            return {
                "status": "dry_run" if dry_run else "already_retired",
                "would_retire": False,
                "removed_events": 0,
            }
        store._validate_owner(document)
        selected = copy.deepcopy(document)
        state = selected["repository_cache"]
        now = int(store.clock())
        active = _active(state, now)
        for ev in state["events"]:
            if ev["kind"] == "stale_reminder_due" and any(
                _registration_protects(reg, ev, now) for reg in active
            ):
                raise RepositoryBackpressure(
                    "unacknowledged stale_reminder_due event blocks storage rollback"
                )
        before_count = len(state["events"])
        state["events"] = [ev for ev in state["events"] if ev["kind"] != "stale_reminder_due"]
        removed = before_count - len(state["events"])
        selected.pop("repository_stale_reminders_version")
        prior = copy.copy(store)
        prior.repository_stale_reminders = False
        prior._validate_owner(selected)
        if dry_run:
            return {"status": "dry_run", "would_retire": True, "removed_events": removed}
        lock.assert_owned()
        lifecycle_checkpoint()
        store.check_current(expires_at, checkpoint)
        from .watch_storage import _atomic_write_json
        _atomic_write_json(store.path, selected)
        store.check_current(expires_at, checkpoint)
        return {"status": "retired", "removed_events": removed}
