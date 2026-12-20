"""Per-harness master & credential declaration support for ``agent-pull-requests``.

User-level ``~/.agent-pull-requests/master.json`` may declare multiple registered
harnesses under ``harnesses.<id>``, each carrying its own identity, role, vault
binding (named vault, config path, canonical cwd), and optional endpoint/command
overrides — without inventing a global default vault fallback.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from .repository_contract import validate_repo_slug

_TARGET_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def validate_master_url(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("master url must be a non-empty string")
    value = raw.strip().rstrip("/")
    parsed = urlsplit(value)
    if (
        parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("master url must not contain credentials, query, or fragment")
    if parsed.scheme == "https" and parsed.hostname:
        return value
    if parsed.scheme == "http" and parsed.hostname == "127.0.0.1" and parsed.port:
        return value
    raise ValueError("master url must use https:// (or http://127.0.0.1:<port> loopback)")


def validate_abs_path(raw: object, label: str) -> Path:
    if not isinstance(raw, str) or not raw.strip() or "\0" in raw:
        raise ValueError(f"{label} must be an absolute path")
    path = Path(raw)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError(f"{label} must be a canonical absolute path")
    return path


def validate_credential_command(
    raw: object, *, url: str, allow_empty_https: bool = False,
) -> tuple[str, ...]:
    if raw is None:
        if url.startswith("https://") and not allow_empty_https:
            raise ValueError("https master configuration requires credential_command")
        return ()
    if (
        not isinstance(raw, list)
        or not 1 <= len(raw) <= 64
        or any(not isinstance(item, str) or not item or "\0" in item for item in raw)
    ):
        raise ValueError("credential_command must be a non-empty list of strings")
    validate_abs_path(raw[0], "credential_command[0]")
    return tuple(raw)


def validate_targets(raw: object) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or len(raw) > 128:
        raise ValueError("targets must be a mapping of owner/repo to target slug")
    normalized: dict[str, str] = {}
    for repo, target in raw.items():
        if (
            not validate_repo_slug(repo, allow_ado_spaces=True)
            or not isinstance(target, str)
            or not _TARGET_RE.fullmatch(target)
        ):
            raise ValueError(f"invalid target mapping: {repo!r} -> {target!r}")
        key = repo.casefold()
        if key in normalized:
            raise ValueError(f"duplicate case-folded target mapping for {repo!r}")
        normalized[key] = target
    return normalized


def validate_master_config_bounds(cfg: Any) -> None:
    validate_master_url(cfg.url)
    if type(cfg.max_age_seconds) is not int or not 1 <= cfg.max_age_seconds <= 86400:
        raise ValueError("max_age_seconds must be an integer between 1 and 86400")
    if (
        isinstance(cfg.timeout_seconds, bool)
        or not isinstance(cfg.timeout_seconds, (int, float))
        or not 0.5 <= float(cfg.timeout_seconds) <= 120.0
    ):
        raise ValueError("timeout_seconds must be between 0.5 and 120.0")
    if type(cfg.auto_discover) is not bool:
        raise ValueError("auto_discover must be a boolean")
    if type(cfg.discovery_ttl_seconds) is not int or not 1 <= cfg.discovery_ttl_seconds <= 3600:
        raise ValueError("discovery_ttl_seconds must be an integer between 1 and 3600")
    if type(cfg.credential_ttl_seconds) is not int or not 1 <= cfg.credential_ttl_seconds <= 3600:
        raise ValueError("credential_ttl_seconds must be an integer between 1 and 3600")
    if cfg.default_harness is not None and cfg.default_harness not in cfg.harnesses:
        raise ValueError(f"default_harness {cfg.default_harness!r} is not declared in harnesses")

HARNESS_ENV = "AGENT_PULL_REQUESTS_HARNESS"
_HARNESS_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_FORBIDDEN_ENV_TOKENS = (
    "TOKEN", "SECRET", "PASSWORD", "PASSWD", "AUTHORIZATION", "COOKIE", "PRIVATE_KEY",
)
_AUTH_BEARER = "Bear" + "er"
_AUTH_TOKEN = "Tok" + "en"
_AUTH_BASIC = "Bas" + "ic"
_STDERR_REDACTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            rf"""(?i)\b(?:{_AUTH_BEARER}|{_AUTH_TOKEN}|{_AUTH_BASIC})\s+"""
            r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;}"'&]+)"""
        ),
        "[REDACTED_AUTH]",
    ),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{8,}\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{10,}\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"(?i)(https?://)([^/\s@]+)@"), r"\1[REDACTED]@"),
    (re.compile(r"(?i)\b((?:set-)?cookie)\s*:\s*[^\r\n]+"), r"\1: [REDACTED]"),
    (
        re.compile(
            r"""(?i)(["']?(?:token|secret|password|passwd|api[\s_-]?key|access[\s_-]?token"""
            r"""|refresh[\s_-]?token|authorization|cookie|credential|pat)["']?\s*[:=]\s*)"""
            r"""[^\r\n]+"""
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"""(?i)(--?(?:password|passwd|token|secret|api[\s_-]?key|pat|credential)"""
            r"""["']?(?:\s*,\s*|\s+))[^\r\n]+"""
        ),
        r"\1[REDACTED]",
    ),
)
_MAX_STDERR_CHARS = 240


@dataclass(frozen=True)
class VaultBinding:
    """Explicit vault configuration bound to one registered harness (never a global default)."""

    name: str = ""
    entry: str = ""
    config_path: Path | None = None
    cwd: Path | None = None


@dataclass(frozen=True)
class HarnessDeclaration:
    """Registered harness entry carrying identity, role, vault binding, and overrides."""

    harness_id: str
    identity: str = ""
    role: str = ""
    vault: VaultBinding | None = None
    url: str | None = None
    credential_command: tuple[str, ...] = ()
    credential_env: dict[str, str] = field(default_factory=dict)
    targets: dict[str, str] = field(default_factory=dict)
    repos: tuple[str, ...] = ()
    ca_file: Path | None = None
    max_age_seconds: int | None = None
    timeout_seconds: float | None = None
    auto_discover: bool | None = None
    discovery_ttl_seconds: int | None = None
    credential_ttl_seconds: int | None = None


def _validate_identifier(raw: object, label: str) -> str:
    if not isinstance(raw, str) or not _HARNESS_ID_RE.fullmatch(raw.strip()):
        raise ValueError(f"{label} must match {_HARNESS_ID_RE.pattern}")
    return raw.strip()


def _validate_optional_str(raw: object, label: str) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str) or not raw.strip() or "\0" in raw or len(raw) > 256:
        raise ValueError(f"{label} must be a non-empty bounded string")
    return raw.strip()


def _validate_vault_binding(
    raw: object, *, validate_abs_path: Callable[[object, str], Path],
) -> VaultBinding | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("harness vault must be a JSON object")
    allowed = {"name", "entry", "config_path", "cwd"}
    extra = set(raw) - allowed
    if extra:
        raise ValueError(f"unknown harness vault fields: {sorted(extra)}")
    name = _validate_optional_str(raw.get("name"), "vault.name")
    entry = _validate_optional_str(raw.get("entry"), "vault.entry")
    cfg = raw.get("config_path")
    config_path = validate_abs_path(cfg, "vault.config_path") if cfg is not None else None
    cwd_raw = raw.get("cwd")
    cwd = validate_abs_path(cwd_raw, "vault.cwd") if cwd_raw is not None else None
    return VaultBinding(name=name, entry=entry, config_path=config_path, cwd=cwd)


def _validate_credential_env(raw: object) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or len(raw) > 32:
        raise ValueError("credential_env must be a bounded object of string key/values")
    out: dict[str, str] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not _ENV_KEY_RE.fullmatch(k):
            raise ValueError(f"invalid credential_env variable name: {k!r}")
        if any(tok in k for tok in _FORBIDDEN_ENV_TOKENS):
            raise ValueError(f"credential_env must not carry secret-shaped variable {k!r}")
        if not isinstance(v, str) or "\0" in v or len(v) > 1024:
            raise ValueError(f"invalid credential_env value for {k!r}")
        out[k] = v
    return out


def parse_harnesses(
    raw: object,
    *,
    default_url: str,
    validate_url: Callable[[object], str],
    validate_abs_path: Callable[[object, str], Path],
    validate_credential_command: Callable[..., tuple[str, ...]],
    validate_targets: Callable[[object], dict[str, str]],
    repo_re: re.Pattern[str],
) -> dict[str, HarnessDeclaration]:
    """Validate and parse the optional ``harnesses`` map from ``master.json``."""
    if raw is None:
        return {}
    if not isinstance(raw, dict) or len(raw) > 64:
        raise ValueError("harnesses must be a JSON object of registered harness declarations")
    parsed: dict[str, HarnessDeclaration] = {}
    allowed = {
        "identity", "role", "vault", "url", "credential_command", "credential_env",
        "targets", "repos", "ca_file", "max_age_seconds", "timeout_seconds",
        "auto_discover", "discovery_ttl_seconds", "credential_ttl_seconds",
    }
    for raw_id, body in raw.items():
        hid = _validate_identifier(raw_id, "harness id")
        if not isinstance(body, dict):
            raise ValueError(f"harness {hid!r} must be a JSON object")
        extra = set(body) - allowed
        if extra:
            raise ValueError(f"unknown fields in harness {hid!r}: {sorted(extra)}")
        url_override = validate_url(body["url"]) if body.get("url") is not None else None
        effective_url = url_override or default_url
        cmd_raw = body.get("credential_command")
        cmd = (
            validate_credential_command(cmd_raw, url=effective_url)
            if cmd_raw is not None
            else ()
        )
        repos_raw = body.get("repos")
        repos_list: list[str] = []
        if repos_raw is not None:
            if not isinstance(repos_raw, list) or len(repos_raw) > 128:
                raise ValueError(f"harness {hid!r} repos must be a list of owner/repo slugs")
            for item in repos_raw:
                if not isinstance(item, str) or (
                    not repo_re.fullmatch(item)
                    and not validate_repo_slug(item, allow_ado_spaces=True)
                ):
                    raise ValueError(f"invalid repo slug {item!r} in harness {hid!r}")
                repos_list.append(item)
        ca_raw = body.get("ca_file")
        ca_file = (
            validate_abs_path(ca_raw, f"harnesses.{hid}.ca_file")
            if ca_raw is not None
            else None
        )
        parsed[hid] = HarnessDeclaration(
            harness_id=hid,
            identity=_validate_optional_str(body.get("identity"), f"harnesses.{hid}.identity"),
            role=_validate_optional_str(body.get("role"), f"harnesses.{hid}.role"),
            vault=_validate_vault_binding(body.get("vault"), validate_abs_path=validate_abs_path),
            url=url_override,
            credential_command=cmd,
            credential_env=_validate_credential_env(body.get("credential_env")),
            targets=validate_targets(body.get("targets")),
            repos=tuple(repos_list),
            ca_file=ca_file,
            max_age_seconds=body.get("max_age_seconds"),
            timeout_seconds=(
                float(body["timeout_seconds"]) if body.get("timeout_seconds") is not None else None
            ),
            auto_discover=body.get("auto_discover"),
            discovery_ttl_seconds=body.get("discovery_ttl_seconds"),
            credential_ttl_seconds=body.get("credential_ttl_seconds"),
        )
    return parsed


def select_harness(
    harnesses: Mapping[str, HarnessDeclaration],
    *,
    default_harness: str | None = None,
    explicit_harness: str | None = None,
    repo: str | None = None,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    has_top_level_credential: bool = False,
    error_factory: Callable[[str, str], Exception],
) -> HarnessDeclaration | None:
    """Resolve one registered harness by explicit selector, repo, cwd, or default_harness."""
    active_env = os.environ if env is None else env
    requested = (explicit_harness or active_env.get(HARNESS_ENV, "")).strip()
    if not harnesses:
        if requested:
            raise error_factory(
                "master_harness_unknown", f"harness {requested!r} is not configured",
            )
        return None
    if requested:
        chosen = harnesses.get(requested)
        if chosen is None:
            raise error_factory(
                "master_harness_unknown", f"registered harness {requested!r} not found",
            )
        return chosen
    if repo:
        repo_key = repo.casefold()
        matched = [
            decl for decl in harnesses.values()
            if repo_key in decl.targets or any(r.casefold() == repo_key for r in decl.repos)
        ]
        if len(matched) == 1:
            return matched[0]
        if len(matched) > 1:
            names = ", ".join(sorted(d.harness_id for d in matched))
            raise error_factory(
                "master_harness_ambiguous",
                f"multiple harnesses cover {repo!r} ({names}); set {HARNESS_ENV}",
            )
    if cwd is not None:
        try:
            resolved_cwd = cwd.resolve()
        except OSError:
            resolved_cwd = cwd
        cwd_matches: list[tuple[int, HarnessDeclaration]] = []
        for decl in harnesses.values():
            if decl.vault is None or decl.vault.cwd is None:
                continue
            try:
                base = decl.vault.cwd.resolve()
            except OSError:
                base = decl.vault.cwd
            if resolved_cwd == base or resolved_cwd.is_relative_to(base):
                cwd_matches.append((len(base.parts), decl))
        if cwd_matches:
            cwd_matches.sort(key=lambda pair: pair[0], reverse=True)
            top_len = cwd_matches[0][0]
            top = [decl for length, decl in cwd_matches if length == top_len]
            if len(top) == 1:
                return top[0]
            names = ", ".join(sorted(d.harness_id for d in top))
            raise error_factory(
                "master_harness_ambiguous",
                f"multiple harnesses match cwd {resolved_cwd!s} ({names}); set {HARNESS_ENV}",
            )
    if default_harness:
        chosen = harnesses.get(default_harness)
        if chosen is not None:
            return chosen
    raise error_factory(
        "master_harness_required",
        f"no registered harness matched; set {HARNESS_ENV} or bind repo/cwd in master.json",
    )


def merge_harness_config(
    config: Any,
    chosen: HarnessDeclaration,
    error_factory: Callable[[str, str], Exception],
) -> dict[str, Any]:
    """Build merged ``MasterConfig`` kwargs from a base config and a resolved harness."""
    eff_url = chosen.url or config.url
    eff_cmd = chosen.credential_command or config.credential_command
    if eff_url.startswith("https://") and not eff_cmd:
        raise error_factory(
            "master_credential_unavailable",
            f"harness {chosen.harness_id!r} has no credential_command for https master",
        )
    return {
        "url": eff_url,
        "credential_command": eff_cmd,
        "max_age_seconds": (
            chosen.max_age_seconds
            if chosen.max_age_seconds is not None
            else config.max_age_seconds
        ),
        "timeout_seconds": (
            chosen.timeout_seconds
            if chosen.timeout_seconds is not None
            else config.timeout_seconds
        ),
        "ca_file": chosen.ca_file if chosen.ca_file is not None else config.ca_file,
        "targets": {**config.targets, **chosen.targets},
        "auto_discover": (
            chosen.auto_discover if chosen.auto_discover is not None else config.auto_discover
        ),
        "discovery_ttl_seconds": (
            chosen.discovery_ttl_seconds
            if chosen.discovery_ttl_seconds is not None
            else config.discovery_ttl_seconds
        ),
        "credential_ttl_seconds": (
            chosen.credential_ttl_seconds
            if chosen.credential_ttl_seconds is not None
            else config.credential_ttl_seconds
        ),
        "harnesses": config.harnesses,
        "default_harness": config.default_harness,
        "active_harness": chosen,
    }


_HARNESS_CLEARED_ENV: tuple[str, ...] = (
    HARNESS_ENV,
    "AGENT_PULL_REQUESTS_HARNESS_IDENTITY",
    "AGENT_PULL_REQUESTS_HARNESS_ROLE",
    "AGENT_PULL_REQUESTS_VAULT_ENTRY",
    "AGENT_VAULT",
    "AGENT_VAULT_CACHE",
    "AGENT_VAULT_CACHE_DIR",
    "AGENT_VAULT_CONFIG",
    "AGENT_VAULT_PINNED_CONTEXT",
    "AGENT_VAULT_PORT",
    "AGENT_VAULT_REPO_INDEPENDENT",
    "KPDB",
    "VAULT_GROUP",
)


def _private_isolated_helper_dir() -> Path:
    """Return an owner-private, repo-free directory under the configured state root."""
    from .watch_storage import state_dir

    base = state_dir() / "credential-cwd"
    base.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(base, 0o700)
        except OSError:
            pass
    return base


def harness_subprocess_cwd(harness: HarnessDeclaration | None) -> str | None:
    """Return a repository-isolated working directory for a harness credential helper."""
    if harness is None or harness.vault is None:
        return None
    if harness.vault.cwd is not None:
        return str(harness.vault.cwd)
    if harness.vault.config_path is not None:
        return str(harness.vault.config_path.parent)
    if harness.vault.name:
        return str(_private_isolated_helper_dir())
    return None


def harness_subprocess_env(
    harness: HarnessDeclaration | None, base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build subprocess environment with explicit harness identity, role, and vault config."""
    env = dict(os.environ if base_env is None else base_env)
    if harness is None:
        return env
    # Clear inherited harness/vault selectors so another harness's pinned context,
    # explicit vault name, or KPDB path cannot override the selected harness.
    for key in _HARNESS_CLEARED_ENV:
        env.pop(key, None)
    env["PYTHONSAFEPATH"] = "1"
    env[HARNESS_ENV] = harness.harness_id
    if harness.identity:
        env["AGENT_PULL_REQUESTS_HARNESS_IDENTITY"] = harness.identity
    if harness.role:
        env["AGENT_PULL_REQUESTS_HARNESS_ROLE"] = harness.role
    if harness.vault is not None:
        if harness.vault.name:
            env["AGENT_VAULT"] = harness.vault.name
            if harness.vault.cwd is None and harness.vault.config_path is None:
                env["AGENT_VAULT_REPO_INDEPENDENT"] = "1"
        if harness.vault.entry:
            env["AGENT_PULL_REQUESTS_VAULT_ENTRY"] = harness.vault.entry
        if harness.vault.config_path is not None:
            env["AGENT_VAULT_CONFIG"] = str(harness.vault.config_path)
    env.update(harness.credential_env)
    return env


def redact_credential_stderr(
    stderr: str, *, limit: int = _MAX_STDERR_CHARS, known_secret: str = "",
) -> str:
    """Return a bounded, single-line, secret-redacted diagnostic extracted from stderr."""
    cleaned = " ".join(stderr.replace("\r", "\n").splitlines()).strip()
    if known_secret:
        candidates: set[str] = set()
        stripped = known_secret.strip()
        if stripped:
            candidates.add(stripped)
        collapsed = " ".join(known_secret.replace("\r", "\n").splitlines()).strip()
        if collapsed:
            candidates.add(collapsed)
        for line in known_secret.replace("\r", "\n").splitlines():
            part = line.strip()
            if part:
                candidates.add(part)
        for cand in sorted(candidates, key=len, reverse=True):
            cleaned = cleaned.replace(cand, "[REDACTED_TOKEN]")
    for pattern, replacement in _STDERR_REDACTIONS:
        cleaned = pattern.sub(replacement, cleaned)
    if len(cleaned) > limit:
        return cleaned[: max(0, limit - 3)] + "..."
    return cleaned


def format_credential_diagnostic(
    *, returncode: int, stderr: str, token: str, harness_id: str = "",
) -> str:
    """Build a structured, secret-safe failure message for ``master_credential_unavailable``."""
    scope = f" (harness={harness_id})" if harness_id else ""
    if returncode != 0:
        detail = redact_credential_stderr(stderr, known_secret=token)
        if detail:
            return f"credential command exited {returncode}{scope}: {detail}"
        return f"credential command exited {returncode}{scope} with empty stderr"
    if not token:
        return f"credential command returned empty output{scope}"
    if len(token) > 16384:
        return f"credential output exceeds maximum length{scope}"
    if not token.isascii() or any(not ch.isprintable() or ch.isspace() for ch in token):
        return f"credential output contains whitespace or non-ASCII characters{scope}"
    return f"invalid credential output{scope}"


AUTHORITATIVE_DECISIONS = frozenset({"APPROVED", "CHANGES_REQUESTED", "REVIEW_REQUIRED"})


def derive_review_decision(facts: dict[str, Any]) -> str:
    """Preserve only an authoritative upstream aggregate decision; never synthesize one."""
    decision = facts.get("review_decision")
    if isinstance(decision, str) and decision in AUTHORITATIVE_DECISIONS:
        return decision
    return ""


def render_master_pr_url(identity: dict[str, Any], repo: str, number: int) -> str:
    provider = str(identity.get("provider") or "")
    endpoint = str(identity.get("endpoint") or "").rstrip("/")
    if provider == "github":
        return f"https://github.com/{repo}/pull/{number}"
    if provider == "gitea" and endpoint:
        return f"{endpoint}/{repo}/pulls/{number}"
    if provider == "azure-devops" and endpoint and "/" in repo:
        project, repository = repo.split("/", 1)
        return (
            f"{endpoint}/{quote(project, safe='')}/_git/"
            f"{quote(repository, safe='')}/pullrequest/{number}"
        )
    return f"{endpoint}/{repo}/pull/{number}" if endpoint else f"{repo}#{number}"


def build_review_observation(facts: dict[str, Any]) -> dict[str, Any] | None:
    """Carry authoritative review-change fingerprints without fabricating reviewDecision."""
    if facts.get("reviews_complete") is not True:
        return None
    reviews = facts.get("reviews")
    if not isinstance(reviews, list):
        return None
    canonical = json.dumps(reviews, sort_keys=True, separators=(",", ":"), allow_nan=False)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return {"fingerprints": {"approvals": digest}}


def provider_identity_matches(identity: dict[str, Any], expected_provider: str | None) -> bool:
    if expected_provider is None:
        return True
    if str(identity.get("provider") or "").casefold() != expected_provider.casefold():
        return False
    if expected_provider.casefold() == "github":
        host = (urlsplit(str(identity.get("endpoint") or "")).hostname or "").casefold()
        return host in ("github.com", "api.github.com")
    return True
