"""Strict, opt-in repository observation identity and finite source contracts."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

PROTOCOL = "agent-pull-requests.repository-cache/v1"
CONSUMER_BINDING_PROTOCOL = "agent-pull-requests.repository-consumer/v1"
STORAGE_EXTENSION = "repository_cache_version:1"
MAX_TARGETS = 16
MAX_PULLS = 200
MAX_PENDING_RECONCILIATIONS = MAX_PULLS * 4
MAX_PAGES = 4
MAX_EVENTS = 4096
MAX_REGISTRATIONS = 128
MAX_CACHE_BYTES = 16 * 1024 * 1024
MAX_EXCLUDE_AUTHORS = 64


def normalize_exclude_authors(value: object, provider: str) -> tuple[str, ...]:
    """Validate and canonicalize an explicit actor-exclusion list for one forge provider."""
    if value is None:
        return ()
    if not isinstance(value, list) or len(value) > MAX_EXCLUDE_AUTHORS:
        raise ValueError("exclude_authors must be a bounded list of actor logins")
    suffix = r"(?:\[[Bb][Oo][Tt]\])?" if provider == "github" else ""
    pattern = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*" + suffix)
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str) or len(item) > 128 or pattern.fullmatch(item) is None:
            raise ValueError("invalid excluded author identity")
        folded = item.casefold()
        if folded in seen:
            raise ValueError("duplicate excluded author identity")
        seen.add(folded)
    return tuple(sorted(seen))


class RepositoryBackpressure(ValueError):
    """Unsettled state cannot be evicted to admit another projection."""


_FORBIDDEN_ADO_REPO_CHARS = frozenset("#?%\\")
_NON_ADO_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def validate_repo_slug(
    repo: object, *, provider: str | None = None, allow_ado_spaces: bool = False,
) -> bool:
    """Validate an exact ``owner/repo`` (or spaced ADO ``Project/repo``) slug."""
    if not isinstance(repo, str) or not repo or len(repo) > 256 or repo.count("/") != 1:
        return False
    left, right = repo.split("/")
    if not left or not right or left in (".", "..") or right in (".", ".."):
        return False
    if provider == "azure-devops" or (provider is None and allow_ado_spaces):
        for part in (left, right):
            if (
                part != part.strip()
                or any(
                    ord(ch) < 32 or ord(ch) == 127 or ch in _FORBIDDEN_ADO_REPO_CHARS
                    for ch in part
                )
            ):
                return False
        return True
    return _NON_ADO_REPO_RE.fullmatch(repo) is not None


_ADO_VSO_HOST_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}\.visualstudio\.com$")
_ADO_ORG_SEG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


def _canonical_ado_org(endpoint: object) -> str | None:
    if not isinstance(endpoint, str) or not endpoint:
        return None
    parsed = urlsplit(endpoint.rstrip("/"))
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port not in (None, 443) or parsed.query or parsed.fragment:
        return None
    host = parsed.hostname.lower()
    if _ADO_VSO_HOST_RE.fullmatch(host):
        if parsed.path.strip("/"):
            return None
        return host.split(".", 1)[0]
    if host == "dev.azure.com":
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) == 1 and _ADO_ORG_SEG_RE.fullmatch(parts[0].lower()):
            return parts[0].lower()
    return None


canonical_ado_org = _canonical_ado_org


def endpoint_matches(provider: str, observed: object, selected: str) -> bool:
    """Match equivalent provider origins (GitHub web/API, ADO dev.azure.com/visualstudio.com)."""
    if observed == selected:
        return True
    origins = ("https://github.com", "https://api.github.com")
    if provider == "github" and observed in origins and selected in origins:
        return True
    if provider == "azure-devops":
        obs_org = _canonical_ado_org(observed)
        sel_org = _canonical_ado_org(selected)
        return obs_org is not None and obs_org == sel_org
    return False


@dataclass(frozen=True)
class RepositoryIdentity:
    namespace: str
    provider: str
    endpoint: str
    account: str
    repo: str

    def __post_init__(self) -> None:
        if self.provider not in ("github", "gitea", "azure-devops"):
            raise ValueError("repository cache provider unsupported")
        if any(not isinstance(value, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value,
        ) for value in (self.namespace, self.account)):
            raise ValueError("invalid repository namespace or account")
        if not validate_repo_slug(self.repo, provider=self.provider):
            raise ValueError("invalid exact repository")
        address = urlsplit(self.endpoint)
        if (
            address.scheme != "https" or not address.hostname
            or address.username is not None or address.password is not None
            or address.query or address.fragment or self.endpoint.endswith("/")
            or any(part in (".", "..") for part in address.path.split("/"))
        ):
            raise ValueError("repository endpoint requires a canonical HTTPS origin/base")
        address.port

    def document(self) -> dict[str, str]:
        return {
            "namespace": self.namespace, "provider": self.provider, "endpoint": self.endpoint,
            "account": self.account, "repo": self.repo,
        }

    @property
    def key(self) -> str:
        return hashlib.sha256(json.dumps(
            self.document(), sort_keys=True, separators=(",", ":"),
        ).encode()).hexdigest()

    @classmethod
    def parse(cls, value: object) -> RepositoryIdentity:
        if not isinstance(value, dict) or set(value) != {
            "namespace", "provider", "endpoint", "account", "repo",
        }:
            raise ValueError("invalid full repository identity")
        return cls(**value)


def capability() -> dict[str, object]:
    """Source seam declaration, not a running host capability advertisement."""
    return {
        "protocol": PROTOCOL, "storage_extension": STORAGE_EXTENSION,
        "native_inventory": "agent-worktrees.pr-inventory/v1",
        "native_snapshot": "agent-worktrees.pr-snapshot/v1",
        "effects": "none",
    }
