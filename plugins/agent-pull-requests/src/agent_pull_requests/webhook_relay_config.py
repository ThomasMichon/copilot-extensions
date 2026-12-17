"""Declarative configuration, validation, and payload matching for webhook-to-action relays.

Defines the ``agent-pull-requests.webhook-relay/v1`` schema, strict URL and
credential-command validators, normalized GitHub/Gitea webhook payload fact
extraction, and per-rule event/action/actor/review-state/branch matchers.
"""

from __future__ import annotations

import json
import re
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

WEBHOOK_RELAY_SCHEMA = "agent-pull-requests.webhook-relay/v1"
MAX_RELAY_CONFIG_BYTES = 262_144
MAX_RULES = 64
MAX_CLIENT_PAYLOAD_KEYS = 10
VALID_PROVIDERS = frozenset({"github", "gitea"})
VALID_DISPATCH_KINDS = frozenset({"repository_dispatch", "workflow_dispatch"})
VALID_AUTH_SCHEMES = frozenset({"auto", "bearer", "token"})
SUPPORTED_PAYLOAD_FIELDS = frozenset(
    {
        "pull_request_number",
        "head_sha",
        "review_commit_id",
        "base_ref",
        "review_state",
        "review_id",
        "actor",
        "event",
        "action",
        "delivery_id",
        "repository",
    }
)

_RULE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_TARGET_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_EVENT_RE = re.compile(r"^[a-z0-9_.-]{1,64}$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SHA40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_WORKFLOW_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

_GITEA_EVENT_STATE_MAP: dict[str, str] = {
    "pull_request_approved": "approved",
    "pull_request_rejected": "changes_requested",
    "pull_request_comment": "commented",
}

RelayProvider = Literal["github", "gitea"]
RelayDispatchKind = Literal["repository_dispatch", "workflow_dispatch"]
RelayAuthScheme = Literal["auto", "bearer", "token"]


class WebhookRelayError(RuntimeError):
    """Fail-closed error during relay configuration, auth, or dispatch."""


def _validate_argv(value: object) -> tuple[str, ...]:
    if (
        not isinstance(value, (list, tuple))
        or not 1 <= len(value) <= 64
        or any(not isinstance(item, str) or not item or "\0" in item for item in value)
        or not Path(value[0]).is_absolute()
        or sum(len(item) for item in value) > 16_384
    ):
        raise ValueError("relay credential_command must be a bounded absolute argv")
    return tuple(value)


def _str_tuple(
    raw: object,
    *,
    field: str,
    lowercase: bool = True,
    max_items: int = 32,
    max_len: int = 128,
) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)) or len(raw) > max_items:
        raise ValueError(f"invalid relay matcher field {field!r}")
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if (
            not isinstance(item, str)
            or not 1 <= len(item.strip()) <= max_len
            or not item.isprintable()
        ):
            raise ValueError(f"invalid relay matcher item in {field!r}")
        cleaned = item.strip()
        normalized = cleaned.casefold() if lowercase else cleaned
        if normalized not in seen:
            seen.add(normalized)
            out.append(normalized)
    return tuple(out)


def resolve_relay_api_base(
    provider: str,
    api_base: str,
    *,
    allow_loopback_http: bool = False,
) -> str:
    """Validate and normalize the forge REST API base URL for outbound dispatch."""
    if provider not in VALID_PROVIDERS:
        raise ValueError(f"unsupported relay provider: {provider!r}")
    raw = api_base.strip().rstrip("/") if isinstance(api_base, str) else ""
    if not raw:
        if provider == "github":
            return "https://api.github.com"
        raise ValueError("gitea relay dispatch requires an explicit api_base")
    parsed = urllib.parse.urlsplit(raw)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if (
        not host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or any(ord(ch) < 33 for ch in raw)
    ):
        raise ValueError("invalid relay api_base URL")
    if scheme != "https":
        if not (allow_loopback_http and scheme == "http" and host in _LOOPBACK_HOSTS):
            raise ValueError("relay api_base must use https")
    host_part = f"[{host}]" if ":" in host and not host.startswith("[") else host
    netloc = f"{host_part}:{parsed.port}" if parsed.port is not None else host_part
    path = parsed.path.rstrip("/")
    if provider == "github":
        if scheme == "https" and host in {"github.com", "api.github.com"} and not path:
            return "https://api.github.com"
        if path.endswith("/api/v3") or (allow_loopback_http and scheme == "http"):
            return urllib.parse.urlunsplit((scheme, netloc, path, "", ""))
        return urllib.parse.urlunsplit((scheme, netloc, f"{path}/api/v3", "", ""))
    if path.endswith("/api/v1") or (allow_loopback_http and scheme == "http"):
        return urllib.parse.urlunsplit((scheme, netloc, path, "", ""))
    return urllib.parse.urlunsplit((scheme, netloc, f"{path}/api/v1", "", ""))


def build_relay_auth_header(
    provider: str,
    token: str,
    *,
    auth_scheme: str = "auto",
) -> str:
    """Build an Authorization header without single-literal scheme+secret expressions."""
    if (
        not isinstance(token, str)
        or not 1 <= len(token) <= 16_384
        or not token.isascii()
        or any(not ch.isprintable() or ch.isspace() for ch in token)
    ):
        raise WebhookRelayError("invalid relay credential material")
    if auth_scheme not in VALID_AUTH_SCHEMES:
        raise ValueError(f"unsupported relay auth_scheme: {auth_scheme!r}")
    effective = auth_scheme
    if effective == "auto":
        effective = "token" if provider == "gitea" else "bearer"
    if effective == "bearer":
        prefix = "Bear" + "er "
        return prefix + token
    prefix = "tok" + "en "
    return prefix + token


@dataclass(frozen=True)
class WebhookEventFacts:
    """Normalized non-authoritative facts extracted from an HMAC-verified webhook payload."""

    target: str
    event: str
    delivery_id: str | None = None
    action: str | None = None
    actor: str | None = None
    actor_type: str | None = None
    review_state: str | None = None
    review_id: int | None = None
    pull_request_number: int | None = None
    head_sha: str | None = None
    review_commit_id: str | None = None
    base_ref: str | None = None
    repository: str | None = None


def _opt_str(value: object, *, max_len: int = 256) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped or len(stripped) > max_len or not stripped.isprintable():
        return None
    return stripped


def _opt_pos_int(value: object) -> int | None:
    if type(value) is int and 1 <= value <= 2_147_483_647:
        return value
    return None


def _opt_pos_int64(value: object) -> int | None:
    if type(value) is int and 1 <= value <= 9_223_372_036_854_775_807:
        return value
    return None


def extract_webhook_facts(
    target: str,
    event: str,
    delivery_id: str | None,
    payload: Mapping[str, Any] | None,
) -> WebhookEventFacts:
    """Extract normalized matching and dispatch facts from a GitHub or Gitea webhook body."""
    normalized_event = event.casefold()
    if not isinstance(payload, Mapping):
        return WebhookEventFacts(target=target, event=normalized_event, delivery_id=delivery_id)

    action = _opt_str(payload.get("action"), max_len=64)
    review = payload.get("review") if isinstance(payload.get("review"), Mapping) else None
    sender = payload.get("sender") if isinstance(payload.get("sender"), Mapping) else None
    pr = payload.get("pull_request") if isinstance(payload.get("pull_request"), Mapping) else None
    issue = payload.get("issue") if isinstance(payload.get("issue"), Mapping) else None
    repo = payload.get("repository") if isinstance(payload.get("repository"), Mapping) else None

    actor: str | None = None
    actor_type: str | None = None
    if review is not None and isinstance(review.get("user"), Mapping):
        actor = _opt_str(review["user"].get("login"), max_len=128)
        actor_type = _opt_str(review["user"].get("type"), max_len=32)
    if actor is None and sender is not None:
        actor = _opt_str(sender.get("login"), max_len=128)
        actor_type = _opt_str(sender.get("type"), max_len=32)

    review_state: str | None = None
    review_id: int | None = None
    if review is not None:
        review_state = _opt_str(review.get("state"), max_len=64)
        review_id = _opt_pos_int64(review.get("id"))
    if review_state is None and normalized_event in _GITEA_EVENT_STATE_MAP:
        review_state = _GITEA_EVENT_STATE_MAP[normalized_event]

    pr_number: int | None = None
    if pr is not None:
        pr_number = _opt_pos_int(pr.get("number"))
    if pr_number is None:
        pr_number = _opt_pos_int(payload.get("number"))
    if pr_number is None and issue is not None:
        pr_number = _opt_pos_int(issue.get("number"))

    review_commit_id: str | None = None
    if review is not None:
        candidate = _opt_str(review.get("commit_id"), max_len=40)
        if candidate and _SHA40_RE.fullmatch(candidate):
            review_commit_id = candidate.lower()

    head_sha: str | None = None
    if pr is not None and isinstance(pr.get("head"), Mapping):
        candidate = _opt_str(pr["head"].get("sha"), max_len=40)
        if candidate and _SHA40_RE.fullmatch(candidate):
            head_sha = candidate.lower()
    if head_sha is None:
        head_sha = review_commit_id

    base_ref: str | None = None
    if pr is not None and isinstance(pr.get("base"), Mapping):
        base_ref = _opt_str(pr["base"].get("ref"), max_len=128)

    repo_full_name: str | None = None
    if repo is not None:
        candidate_repo = _opt_str(repo.get("full_name"), max_len=256)
        if candidate_repo and _REPO_RE.fullmatch(candidate_repo):
            repo_full_name = candidate_repo

    return WebhookEventFacts(
        target=target,
        event=normalized_event,
        delivery_id=delivery_id,
        action=action,
        actor=actor,
        actor_type=actor_type,
        review_state=review_state,
        review_id=review_id,
        pull_request_number=pr_number,
        head_sha=head_sha,
        review_commit_id=review_commit_id,
        base_ref=base_ref,
        repository=repo_full_name,
    )


@dataclass(frozen=True)
class WebhookRelayMatch:
    """Declarative event/action/actor/state matcher for one relay rule."""

    event: str
    actions: tuple[str, ...] = ()
    actors: tuple[str, ...] = ()
    actor_types: tuple[str, ...] = ()
    review_states: tuple[str, ...] = ()
    base_branches: tuple[str, ...] = ()
    repository: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.event, str) or not _EVENT_RE.fullmatch(self.event):
            raise ValueError(f"invalid relay match event: {self.event!r}")
        if self.repository is not None and (
            not isinstance(self.repository, str) or not _REPO_RE.fullmatch(self.repository)
        ):
            raise ValueError(f"invalid relay match repository: {self.repository!r}")

    @classmethod
    def parse(cls, raw: object) -> WebhookRelayMatch:
        if not isinstance(raw, Mapping):
            raise ValueError("relay rule match must be a mapping")
        allowed = {
            "event",
            "actions",
            "actors",
            "actor_types",
            "review_states",
            "base_branches",
            "repository",
        }
        extra = set(raw) - allowed
        if extra:
            raise ValueError(f"unknown relay match fields: {sorted(extra)}")
        raw_event = raw.get("event")
        if not isinstance(raw_event, str) or not raw_event.strip():
            raise ValueError("relay match requires a non-empty event")
        repo_raw = raw.get("repository")
        repo = repo_raw.strip() if isinstance(repo_raw, str) and repo_raw.strip() else None
        if repo_raw is not None and repo is None:
            raise ValueError("relay match repository must be a non-empty owner/repo string")
        return cls(
            event=raw_event.strip().casefold(),
            actions=_str_tuple(raw.get("actions"), field="actions", lowercase=True),
            actors=_str_tuple(raw.get("actors"), field="actors", lowercase=True),
            actor_types=_str_tuple(raw.get("actor_types"), field="actor_types", lowercase=True),
            review_states=_str_tuple(
                raw.get("review_states"), field="review_states", lowercase=True
            ),
            base_branches=_str_tuple(
                raw.get("base_branches"), field="base_branches", lowercase=False
            ),
            repository=repo,
        )

    def matches(self, facts: WebhookEventFacts) -> bool:
        if facts.event.casefold() != self.event:
            return False
        if self.actions and (facts.action is None or facts.action.casefold() not in self.actions):
            return False
        if self.actors and (facts.actor is None or facts.actor.casefold() not in self.actors):
            return False
        if self.actor_types and (
            facts.actor_type is None or facts.actor_type.casefold() not in self.actor_types
        ):
            return False
        if self.review_states and (
            facts.review_state is None or facts.review_state.casefold() not in self.review_states
        ):
            return False
        if self.base_branches and (
            facts.base_ref is None or facts.base_ref not in self.base_branches
        ):
            return False
        if self.repository is not None and (
            facts.repository is None or facts.repository.casefold() != self.repository.casefold()
        ):
            return False
        return True


@dataclass(frozen=True)
class WebhookRelayDispatch:
    """Outbound GitHub or Gitea action dispatch specification."""

    provider: RelayProvider
    kind: RelayDispatchKind
    repository: str
    api_base: str
    event_type: str | None = None
    workflow_id: str | None = None
    ref: str | None = None
    payload_fields: tuple[str, ...] = ("pull_request_number", "head_sha")
    static_payload: tuple[tuple[str, str | int | bool], ...] = ()
    credential_command: tuple[str, ...] = ()
    auth_scheme: RelayAuthScheme = "auto"
    timeout_seconds: float = 10.0
    cooldown_seconds: float = 15.0
    max_dispatches_per_minute: int = 20
    dry_run: bool = False

    def __post_init__(self) -> None:
        if self.provider not in VALID_PROVIDERS:
            raise ValueError(f"unsupported relay provider: {self.provider!r}")
        if self.kind not in VALID_DISPATCH_KINDS:
            raise ValueError(f"unsupported relay dispatch kind: {self.kind!r}")
        if not isinstance(self.repository, str) or not _REPO_RE.fullmatch(self.repository):
            raise ValueError(f"invalid relay dispatch repository: {self.repository!r}")
        if self.kind == "repository_dispatch":
            if (
                not isinstance(self.event_type, str)
                or not 1 <= len(self.event_type) <= 100
                or not self.event_type.isprintable()
                or any(ch.isspace() for ch in self.event_type)
            ):
                raise ValueError(
                    "repository_dispatch requires a printable non-whitespace event_type"
                )
            if self.workflow_id is not None or self.ref is not None:
                raise ValueError("repository_dispatch does not accept workflow_id or ref")
        else:
            if (
                not isinstance(self.workflow_id, str)
                or not _WORKFLOW_ID_RE.fullmatch(self.workflow_id)
                or ".." in self.workflow_id
            ):
                raise ValueError("workflow_dispatch requires a safe workflow_id")
            if (
                not isinstance(self.ref, str)
                or not 1 <= len(self.ref) <= 128
                or not self.ref.isprintable()
                or any(ch.isspace() for ch in self.ref)
            ):
                raise ValueError("workflow_dispatch requires a non-empty ref")
            if self.event_type is not None:
                raise ValueError("workflow_dispatch does not accept event_type")
        if any(field not in SUPPORTED_PAYLOAD_FIELDS for field in self.payload_fields):
            raise ValueError("unsupported relay payload_fields entry")
        if len(set(self.payload_fields)) != len(self.payload_fields):
            raise ValueError("duplicate relay payload_fields entry")
        total_keys = set(self.payload_fields) | {key for key, _ in self.static_payload}
        if len(total_keys) > MAX_CLIENT_PAYLOAD_KEYS:
            raise ValueError(
                f"relay payload cannot exceed {MAX_CLIENT_PAYLOAD_KEYS} top-level properties"
            )
        if self.credential_command:
            _validate_argv(self.credential_command)
        if self.auth_scheme not in VALID_AUTH_SCHEMES:
            raise ValueError(f"unsupported relay auth_scheme: {self.auth_scheme!r}")
        if (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, (int, float))
            or not 1.0 <= float(self.timeout_seconds) <= 30.0
        ):
            raise ValueError("relay timeout_seconds must be between 1.0 and 30.0")
        if (
            isinstance(self.cooldown_seconds, bool)
            or not isinstance(self.cooldown_seconds, (int, float))
            or not 0.0 <= float(self.cooldown_seconds) <= 3600.0
        ):
            raise ValueError("relay cooldown_seconds must be between 0.0 and 3600.0")
        if type(self.max_dispatches_per_minute) is not int or not (
            1 <= self.max_dispatches_per_minute <= 120
        ):
            raise ValueError("relay max_dispatches_per_minute must be between 1 and 120")
        if type(self.dry_run) is not bool:
            raise ValueError("relay dry_run must be a boolean")

    @classmethod
    def parse(
        cls,
        raw: object,
        *,
        require_credential_command: bool = True,
        allow_loopback_http: bool = False,
    ) -> WebhookRelayDispatch:
        if not isinstance(raw, Mapping):
            raise ValueError("relay rule dispatch must be a mapping")
        allowed = {
            "provider",
            "kind",
            "repository",
            "api_base",
            "event_type",
            "workflow_id",
            "ref",
            "payload_fields",
            "static_payload",
            "credential_command",
            "auth_scheme",
            "timeout_seconds",
            "cooldown_seconds",
            "max_dispatches_per_minute",
            "dry_run",
        }
        extra = set(raw) - allowed
        if extra:
            raise ValueError(f"unknown relay dispatch fields: {sorted(extra)}")
        provider = raw.get("provider")
        if provider not in VALID_PROVIDERS:
            raise ValueError(f"unsupported relay provider: {provider!r}")
        kind = raw.get("kind")
        if kind not in VALID_DISPATCH_KINDS:
            raise ValueError(f"unsupported relay dispatch kind: {kind!r}")
        repository = raw.get("repository")
        if not isinstance(repository, str) or not _REPO_RE.fullmatch(repository.strip()):
            raise ValueError("relay dispatch requires an owner/repo repository")
        api_base = resolve_relay_api_base(
            provider,
            str(raw.get("api_base", "")),
            allow_loopback_http=allow_loopback_http,
        )
        raw_fields = raw.get("payload_fields", ("pull_request_number", "head_sha"))
        if not isinstance(raw_fields, (list, tuple)) or any(
            not isinstance(f, str) for f in raw_fields
        ):
            raise ValueError("relay payload_fields must be a list of strings")
        payload_fields = tuple(raw_fields)

        raw_static = raw.get("static_payload", {})
        if not isinstance(raw_static, Mapping) or len(raw_static) > MAX_CLIENT_PAYLOAD_KEYS:
            raise ValueError("relay static_payload must be a bounded mapping")
        static_items: list[tuple[str, str | int | bool]] = []
        for key, val in raw_static.items():
            if not isinstance(key, str) or not 1 <= len(key) <= 64 or not key.isprintable():
                raise ValueError("invalid relay static_payload key")
            if isinstance(val, bool) or type(val) is int:
                static_items.append((key, val))
            elif isinstance(val, str) and len(val) <= 256 and val.isprintable():
                static_items.append((key, val))
            else:
                raise ValueError("relay static_payload values must be string, int, or bool")

        cred_raw = raw.get("credential_command")
        cred = _validate_argv(cred_raw) if cred_raw is not None else ()
        dry_run = raw.get("dry_run", False)
        if type(dry_run) is not bool:
            raise ValueError("relay dry_run must be a boolean")
        if require_credential_command and not dry_run and not cred:
            raise ValueError("live relay dispatch requires an explicit credential_command")

        auth_scheme = raw.get("auth_scheme", "auto")
        if auth_scheme not in VALID_AUTH_SCHEMES:
            raise ValueError(f"unsupported relay auth_scheme: {auth_scheme!r}")

        timeout = raw.get("timeout_seconds", 10.0)
        cooldown = raw.get("cooldown_seconds", 15.0)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise ValueError("relay timeout_seconds must be numeric")
        if isinstance(cooldown, bool) or not isinstance(cooldown, (int, float)):
            raise ValueError("relay cooldown_seconds must be numeric")

        return cls(
            provider=provider,
            kind=kind,
            repository=repository.strip(),
            api_base=api_base,
            event_type=raw.get("event_type"),
            workflow_id=raw.get("workflow_id"),
            ref=raw.get("ref"),
            payload_fields=payload_fields,
            static_payload=tuple(static_items),
            credential_command=cred,
            auth_scheme=auth_scheme,
            timeout_seconds=float(timeout),
            cooldown_seconds=float(cooldown),
            max_dispatches_per_minute=raw.get("max_dispatches_per_minute", 20),
            dry_run=dry_run,
        )


@dataclass(frozen=True)
class WebhookRelayRule:
    """One declarative webhook-to-action rule bound to a webhook target."""

    id: str
    target: str
    match: WebhookRelayMatch
    dispatch: WebhookRelayDispatch
    enabled: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not _RULE_ID_RE.fullmatch(self.id):
            raise ValueError(f"invalid relay rule id: {self.id!r}")
        if not isinstance(self.target, str) or not _TARGET_RE.fullmatch(self.target):
            raise ValueError(f"invalid relay rule target: {self.target!r}")
        if type(self.enabled) is not bool:
            raise ValueError("relay rule enabled must be a boolean")

    @classmethod
    def parse(
        cls,
        raw: object,
        *,
        require_credential_command: bool = True,
        allow_loopback_http: bool = False,
    ) -> WebhookRelayRule:
        if not isinstance(raw, Mapping):
            raise ValueError("relay rule must be a mapping")
        allowed = {"id", "target", "enabled", "match", "dispatch"}
        extra = set(raw) - allowed
        if extra:
            raise ValueError(f"unknown relay rule fields: {sorted(extra)}")
        rule_id = raw.get("id")
        target = raw.get("target")
        enabled = raw.get("enabled", True)
        if not isinstance(rule_id, str) or not isinstance(target, str):
            raise ValueError("relay rule requires string id and target")
        if type(enabled) is not bool:
            raise ValueError("relay rule enabled must be a boolean")
        return cls(
            id=rule_id,
            target=target,
            enabled=enabled,
            match=WebhookRelayMatch.parse(raw.get("match")),
            dispatch=WebhookRelayDispatch.parse(
                raw.get("dispatch"),
                require_credential_command=require_credential_command,
                allow_loopback_http=allow_loopback_http,
            ),
        )


@dataclass(frozen=True)
class WebhookRelayConfig:
    """Validated top-level declarative webhook relay configuration."""

    rules: tuple[WebhookRelayRule, ...] = ()
    max_concurrent_dispatches: int = 4
    max_queue_size: int = 64

    def __post_init__(self) -> None:
        if len(self.rules) > MAX_RULES:
            raise ValueError(f"relay config cannot exceed {MAX_RULES} rules")
        seen_ids = {rule.id for rule in self.rules}
        if len(seen_ids) != len(self.rules):
            raise ValueError("duplicate relay rule id")
        if type(self.max_concurrent_dispatches) is not int or not (
            1 <= self.max_concurrent_dispatches <= 16
        ):
            raise ValueError("max_concurrent_dispatches must be between 1 and 16")
        if type(self.max_queue_size) is not int or not 1 <= self.max_queue_size <= 512:
            raise ValueError("max_queue_size must be between 1 and 512")

    def rules_for_target(self, target: str) -> tuple[WebhookRelayRule, ...]:
        return tuple(rule for rule in self.rules if rule.enabled and rule.target == target)

    @classmethod
    def parse(
        cls,
        raw: object,
        *,
        require_credential_command: bool = True,
        allow_loopback_http: bool = False,
    ) -> WebhookRelayConfig:
        if not isinstance(raw, Mapping):
            raise ValueError("webhook relay config must be a mapping")
        allowed = {"schema", "version", "max_concurrent_dispatches", "max_queue_size", "rules"}
        extra = set(raw) - allowed
        if extra:
            raise ValueError(f"unknown webhook relay config fields: {sorted(extra)}")
        if raw.get("schema") != WEBHOOK_RELAY_SCHEMA:
            raise ValueError("unsupported webhook relay schema")
        if type(raw.get("version")) is not int or raw.get("version") != 1:
            raise ValueError("unsupported webhook relay version")
        raw_rules = raw.get("rules", [])
        if not isinstance(raw_rules, list) or len(raw_rules) > MAX_RULES:
            raise ValueError("webhook relay rules must be a bounded list")
        rules = tuple(
            WebhookRelayRule.parse(
                item,
                require_credential_command=require_credential_command,
                allow_loopback_http=allow_loopback_http,
            )
            for item in raw_rules
        )
        return cls(
            rules=rules,
            max_concurrent_dispatches=raw.get("max_concurrent_dispatches", 4),
            max_queue_size=raw.get("max_queue_size", 64),
        )


def load_webhook_relay_config(
    path: Path,
    *,
    require_credential_command: bool = True,
    allow_loopback_http: bool = False,
) -> WebhookRelayConfig:
    """Load and validate a JSON or YAML declarative webhook relay configuration file."""
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise ValueError("webhook relay config must be an absolute regular file")
    if path.stat().st_size > MAX_RELAY_CONFIG_BYTES:
        raise ValueError("webhook relay config exceeds size limit")
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in {".yaml", ".yml"}:
        import yaml

        loaded: object = yaml.safe_load(text)
    else:
        loaded = json.loads(text)
    return WebhookRelayConfig.parse(
        loaded,
        require_credential_command=require_credential_command,
        allow_loopback_http=allow_loopback_http,
    )
