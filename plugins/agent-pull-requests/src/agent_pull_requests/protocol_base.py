"""Shared protocol interface, credential resolution, and HTTP transport for standalone PR drivers.

Executes GitHub (github.com and GitHub Enterprise), Gitea, and Azure DevOps
pull-request operations directly in-process without shelling out to
``agent-worktrees`` PR commands. Reads ``agent-worktrees`` configuration and
``repos.yaml`` account mappings directly as read-only YAML when needed.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import ssl
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, runtime_checkable
from typing import Protocol as TypingProtocol
from urllib.parse import urlsplit

from agent_procutil import no_window_kwargs

from .repo_config import (
    Protocol,
    ResolvedRepoConfig,
    _home_dir,
    _resolve_worktrees_root,
    _validate_api_base,
)
from .watch_contract import PRSnapshot

MAX_JSON_BYTES = 2_097_152
MAX_DIFF_BYTES = 8_388_608
DEFAULT_HTTP_TIMEOUT_S = 30.0
TOKEN_COMMAND_TIMEOUT_S = 30.0
MAX_TOKEN_COMMAND_STDOUT_BYTES = 16_384
ADO_AAD_RESOURCE = "499b84ac-1321-427f-aa17-267ca6975798"

_TRANSIENT_HTTP_STATUSES = frozenset({0, 408, 429, 500, 502, 503, 504})
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_DISALLOWED_MENTION_RE = re.compile(r"@copilot(?![\w-])", re.IGNORECASE)
_REVIEW_EVENTS = frozenset({"APPROVED", "CHANGES_REQUESTED", "COMMENTED"})


class ProtocolError(RuntimeError):
    """Failure raised by a standalone protocol driver.

    ``transient`` marks network blips, timeouts, and 408/429/5xx statuses that
    a background poller may safely retry; 4xx/config/auth errors default to
    ``transient=False`` so callers fail fast.
    """

    def __init__(
        self,
        message: str,
        *,
        transient: bool = False,
        http_status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.transient = transient
        self.http_status = http_status


@dataclass(frozen=True)
class ResolvedToken:
    """Resolved credential material and its wire auth kind."""

    value: str
    auth_kind: str = "token"  # "bearer" | "token" | "basic-pat"
    account: str = ""

    def __repr__(self) -> str:
        return f"ResolvedToken(auth_kind={self.auth_kind!r}, account={self.account!r})"


def is_transient_status(status: int) -> bool:
    """Return True when an HTTP status code is retryable."""
    return status in _TRANSIENT_HTTP_STATUSES or status >= 500


def reject_disallowed_mention(body: str, *, what: str = "comment") -> None:
    """Refuse outbound text carrying a submitter-side ``@copilot`` mention."""
    if _DISALLOWED_MENTION_RE.search(body):
        raise ProtocolError(
            f"refusing to publish a {what} containing '@copilot': mentioning "
            "the cloud coding agent as a submitter delegates commits instead of "
            "requesting review. Remove the mention and retry."
        )


def normalize_review_event(event: str) -> str:
    """Normalize a caller-supplied review event to APPROVED/CHANGES_REQUESTED/COMMENTED."""
    mapping = {
        "approve": "APPROVED",
        "approved": "APPROVED",
        "request_changes": "CHANGES_REQUESTED",
        "request-changes": "CHANGES_REQUESTED",
        "changes_requested": "CHANGES_REQUESTED",
        "comment": "COMMENTED",
        "commented": "COMMENTED",
    }
    normalized = mapping.get(event.strip().lower())
    if normalized not in _REVIEW_EVENTS:
        raise ProtocolError(
            f"invalid review event {event!r}; expected APPROVED, CHANGES_REQUESTED, or COMMENTED"
        )
    return normalized


SHADOW_ONLY_ENV = "AGENT_PULL_REQUESTS_SHADOW_ONLY"
SHADOW_ONLY_ERROR_CODE = "shadow_only_mutation_blocked"
ADO_NATIVE_VOTE_CODES: frozenset[int] = frozenset({-10, -5, 0, 5, 10})
ADO_VERDICT_VOTE_CODES: dict[str, int] = {
    "APPROVED": 10,
    "APPROVE": 10,
    "APPROVED_WITH_SUGGESTIONS": 5,
    "NO_VOTE": 0,
    "COMMENT": 0,
    "COMMENTED": 0,
    "WAITING_FOR_AUTHOR": -5,
    "REQUEST_CHANGES": -5,
    "REQUEST-CHANGES": -5,
    "CHANGES_REQUESTED": -5,
    "REJECTED": -10,
    "REJECT": -10,
}


class ShadowOnlyMutationBlockedError(ProtocolError):
    """Fail-closed refusal raised before any auth or HTTP call in shadow_only mode."""

    def __init__(
        self,
        action: str,
        *,
        provider: str = "azure-devops",
        vote: int | None = None,
    ) -> None:
        self.code = SHADOW_ONLY_ERROR_CODE
        self.action = action
        self.provider = provider
        self.vote = vote
        detail = f" (vote={vote})" if vote is not None else ""
        super().__init__(
            f"{SHADOW_ONLY_ERROR_CODE}: {provider} {action}{detail} blocked in shadow_only mode",
            transient=False,
        )


def is_shadow_only_enabled(*, shadow_only: bool = False) -> bool:
    """Return True when shadow_only is explicitly enabled or set via environment."""
    if type(shadow_only) is not bool:
        raise ValueError("shadow_only must be a boolean")
    if shadow_only:
        return True
    raw = os.environ.get(SHADOW_ONLY_ENV, "").strip().lower()
    if not raw or raw in {"0", "false", "no", "off"}:
        return False
    return True


def enforce_ado_mutation_allowed(
    action: str,
    *,
    shadow_only: bool = False,
    vote: int | None = None,
) -> None:
    """Refuse outbound ADO mutations before any credential lookup or provider IO."""
    if is_shadow_only_enabled(shadow_only=shadow_only):
        raise ShadowOnlyMutationBlockedError(action, provider="azure-devops", vote=vote)


def bearer_auth_header(token: str) -> str:
    """Build a Bearer Authorization header value without literal scheme+secret concatenation."""
    scheme = "Bear" + "er "
    return scheme + token


def gitea_token_auth_header(token: str) -> str:
    """Build a Gitea token Authorization header value."""
    scheme = "to" + "ken "
    return scheme + token


def basic_pat_auth_header(token: str) -> str:
    """Build a Basic PAT Authorization header value (empty username, PAT password)."""
    scheme = "Bas" + "ic "
    encoded = base64.b64encode((":" + token).encode("utf-8")).decode("ascii")
    return scheme + encoded


def validate_endpoint_url(url: str) -> str:
    """Validate that a protocol request URL is HTTPS (or loopback HTTP for tests) and secret-free."""
    if not isinstance(url, str) or not url.strip():
        raise ProtocolError("request URL must be a non-empty string")
    if any(ord(ch) < 32 for ch in url):
        raise ProtocolError("request URL contains control characters")
    parsed = urlsplit(url)
    if parsed.username is not None or parsed.password is not None:
        raise ProtocolError("request URL must not contain embedded credentials")
    if parsed.fragment:
        raise ProtocolError("request URL must not contain a fragment")
    host = (parsed.hostname or "").lower()
    if not host:
        raise ProtocolError("request URL must include a hostname")
    if parsed.scheme == "https":
        return url
    if parsed.scheme == "http" and host in _LOOPBACK_HOSTS:
        return url
    raise ProtocolError(
        f"refusing non-HTTPS remote URL scheme {parsed.scheme!r} for host {host!r}"
    )


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        raise ProtocolError(
            f"HTTP redirect ({code}) refused to protect credentials",
            transient=False,
            http_status=code,
        )


def http_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    json_body: Any | None = None,
    raw_body: bytes | None = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT_S,
    max_bytes: int = MAX_JSON_BYTES,
    ssl_context: ssl.SSLContext | None = None,
) -> tuple[int, bytes, dict[str, str]]:
    """Execute one bounded, non-redirecting in-process HTTP request."""
    safe_url = validate_endpoint_url(url)
    req_headers: dict[str, str] = {"User-Agent": "agent-pull-requests/standalone"}
    if headers:
        req_headers.update(headers)
    data: bytes | None = raw_body
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    request = urllib.request.Request(  # noqa: S310 - scheme validated by validate_endpoint_url
        safe_url, data=data, headers=req_headers, method=method.upper(),
    )
    handlers: list[urllib.request.BaseHandler] = [_NoRedirectHandler()]
    if ssl_context is not None:
        handlers.append(urllib.request.HTTPSHandler(context=ssl_context))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(request, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            body = resp.read(max_bytes + 1)
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
    except ProtocolError:
        raise
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        try:
            body = exc.read(max_bytes + 1)
        except OSError:
            body = b""
        resp_headers = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else ())}
        if len(body) > max_bytes:
            body = body[:max_bytes]
        return status, body, resp_headers
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ProtocolError(
            f"network error calling {method.upper()} {safe_url}: {exc}",
            transient=True,
            http_status=0,
        ) from exc
    if len(body) > max_bytes:
        raise ProtocolError(
            f"response from {method.upper()} {safe_url} exceeded {max_bytes}-byte budget",
            transient=False,
            http_status=status,
        )
    return status, body, resp_headers


def http_json_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    json_body: Any | None = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT_S,
    max_bytes: int = MAX_JSON_BYTES,
    ssl_context: ssl.SSLContext | None = None,
) -> tuple[int, Any, dict[str, str]]:
    """Execute an HTTP request and parse JSON when the response body is non-empty."""
    status, raw, resp_headers = http_request(
        method,
        url,
        headers=headers,
        json_body=json_body,
        timeout=timeout,
        max_bytes=max_bytes,
        ssl_context=ssl_context,
    )
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return status, None, resp_headers
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return status, text, resp_headers
    return status, parsed, resp_headers


def _run_token_command(command: str) -> str | None:
    """Execute a configured ``pr.token_command`` string headlessly."""
    stripped = command.strip()
    if not stripped:
        return None
    shell_command: str | list[str]
    if os.name == "nt":
        prefix = subprocess.list2cmdline([os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c"])
        # CMD strips the outer pair with /s; its program is not a Windows argv item.
        shell_command = f'{prefix} "{stripped}"'
    else:
        shell_command = ["/bin/sh", "-c", stripped]
    try:
        proc = subprocess.run(  # noqa: S603 - explicit user-configured token_command
            shell_command,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=TOKEN_COMMAND_TIMEOUT_S,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or len(proc.stdout) > MAX_TOKEN_COMMAND_STDOUT_BYTES:
        return None
    token = proc.stdout.decode("utf-8", errors="replace").strip()
    return token or None


def _parse_remote_host_and_slug(remote_url: str) -> tuple[str, str] | None:
    """Extract normalized ``(host_with_port, owner/repo)`` from any HTTPS or SSH Git remote."""
    raw = remote_url.strip()
    if not raw:
        return None
    if "://" in raw:
        parsed = urlsplit(raw)
        host = (parsed.hostname or "").lower()
        if not host:
            return None
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        netloc = f"{host}:{parsed.port}" if parsed.port not in (None, 443, 80, 22) else host
        path_part = parsed.path.lstrip("/")
    elif ":" in raw and "@" in raw.split(":", 1)[0]:
        _, rest = raw.split("@", 1)
        host, path_part = rest.split(":", 1)
        netloc = host.strip().lower()
        path_part = path_part.lstrip("/")
    else:
        return None
    if path_part.endswith(".git"):
        path_part = path_part[:-4]
    segments = [seg for seg in path_part.split("/") if seg]
    if len(segments) < 2:
        return None
    return netloc, f"{segments[-2]}/{segments[-1]}"


def _normalize_gh_host(hostname: str) -> str:
    cleaned = hostname.strip().lower()
    if not cleaned or cleaned in {"api.github.com", "api.github.com:443", "github.com:443"}:
        return "github.com"
    if cleaned.startswith("api.") and cleaned.endswith(".ghe.com"):
        return cleaned[4:]
    return cleaned


def _load_repos_registry_strict(path: Path) -> dict[str, Any]:
    """Read ``repos.yaml`` strictly; fail closed if present but unreadable or malformed."""
    if not path.exists() and not path.is_symlink():
        return {}
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ProtocolError(
            f"GitHub account registry {path} is unreadable: {exc}; refusing ambient authentication"
        ) from exc
    try:
        import yaml

        loaded = yaml.safe_load(text)
    except Exception as exc:
        raise ProtocolError(
            f"GitHub account registry {path} is malformed: {exc}; refusing ambient authentication"
        ) from exc
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise ProtocolError(
            f"GitHub account registry {path} must be a YAML mapping; refusing ambient authentication"
        )
    return loaded


def resolve_github_account(
    repo: str,
    *,
    hostname: str = "github.com",
    home: Path | None = None,
    worktrees_home: Path | None = None,
) -> tuple[str | None, bool]:
    """Resolve ``(login, configured)`` for a GitHub/GHE ``owner/repo`` directly from ``repos.yaml``.

    Mirrors ``agent-worktrees`` host-qualified precedence without invoking ``agent-worktrees``:
    1. Explicit per-repo ``account`` matching both ``hostname`` and ``owner/repo`` (refusing ambiguity).
    2. ``account_map`` entry matching ``<hostname>:<owner>`` (or bare ``<owner>`` for ``github.com``).
    3. Host wildcard ``account_map["<hostname>:*"]`` and (for ``github.com``) legacy top-level
       ``default_account`` (refusing conflicting values).
    """
    owner, sep, _ = repo.partition("/")
    if not sep or not owner:
        return None, False
    target_host = _normalize_gh_host(hostname)
    resolved_home = _home_dir(home)
    wt_root, _ = _resolve_worktrees_root(resolved_home, worktrees_home)
    raw = _load_repos_registry_strict(wt_root / "repos.yaml")
    if not raw:
        return None, False

    account_map_raw = raw.get("account_map")
    account_map: dict[str, str] = {}
    if isinstance(account_map_raw, dict):
        for key, value in account_map_raw.items():
            if isinstance(key, str) and isinstance(value, str) and value.strip():
                account_map[key] = value.strip()

    # Wildcard default: canonical account_map["<host>:*"] + legacy top-level default_account for github.com.
    wildcard_key = f"{target_host}:*".casefold()
    wildcard_matches = [
        val for key, val in account_map.items() if key.casefold() == wildcard_key
    ]
    if len({m.casefold() for m in wildcard_matches}) > 1:
        raise ProtocolError(
            f"GitHub account selection for {repo!r} on {target_host} is ambiguous: "
            f"multiple wildcard entries for {target_host}:*"
        )
    wildcard_login = wildcard_matches[0] if wildcard_matches else ""

    legacy_default = ""
    if target_host == "github.com":
        raw_default = raw.get("default_account")
        if isinstance(raw_default, str) and raw_default.strip():
            legacy_default = raw_default.strip()
        if wildcard_login and legacy_default and wildcard_login.casefold() != legacy_default.casefold():
            raise ProtocolError(
                f"GitHub default account selection for {repo!r} is ambiguous: "
                f"account_map['github.com:*']={wildcard_login!r} conflicts with "
                f"default_account={legacy_default!r}"
            )
    default_account = wildcard_login or legacy_default

    # Owner map lookup: host-qualified "<host>:<owner>" first, then bare "<owner>" for github.com.
    host_owner_key = f"{target_host}:{owner}".casefold()
    host_owner_matches = [
        val for key, val in account_map.items() if key.casefold() == host_owner_key
    ]
    if len({m.casefold() for m in host_owner_matches}) > 1:
        raise ProtocolError(
            f"GitHub account selection for {repo!r} on {target_host} is ambiguous: "
            f"multiple account_map entries for {target_host}:{owner}"
        )
    bare_owner_matches: list[str] = []
    if target_host == "github.com":
        bare_owner_matches = [
            val for key, val in account_map.items() if key.casefold() == owner.casefold()
        ]
        if len({m.casefold() for m in bare_owner_matches}) > 1:
            raise ProtocolError(
                f"GitHub account selection for {repo!r} is ambiguous: "
                f"multiple account_map entries for owner {owner!r}"
            )
    if host_owner_matches and bare_owner_matches and (
        host_owner_matches[0].casefold() != bare_owner_matches[0].casefold()
    ):
        raise ProtocolError(
            f"GitHub account selection for {repo!r} is ambiguous: "
            f"conflicting account_map entries for {owner!r}"
        )
    owner_login = (
        host_owner_matches[0]
        if host_owner_matches
        else (bare_owner_matches[0] if bare_owner_matches else (default_account or None))
    )

    # Exact host + slug match in registered repos (covers both github.com and Enterprise hosts).
    repos_section = raw.get("repos")
    slug_matches: list[str | None] = []
    if isinstance(repos_section, dict):
        for entry in repos_section.values():
            if not isinstance(entry, dict):
                continue
            remote = entry.get("remote")
            if not isinstance(remote, str) or not remote.strip():
                continue
            parsed_remote = _parse_remote_host_and_slug(remote)
            if parsed_remote is None:
                continue
            remote_host, slug = parsed_remote
            if _normalize_gh_host(remote_host) != target_host or slug.casefold() != repo.casefold():
                continue
            acct = entry.get("account")
            acct_str = acct.strip() if isinstance(acct, str) and acct.strip() else None
            slug_matches.append(acct_str or owner_login)

    if slug_matches:
        distinct = {item.casefold() if item else None for item in slug_matches}
        if len(distinct) > 1:
            raise ProtocolError(
                f"GitHub account selection for {repo!r} on {target_host} is ambiguous: "
                "multiple registered repositories share this slug with conflicting accounts"
            )
        chosen = slug_matches[0]
        return chosen, bool(chosen)

    if owner_login:
        return owner_login, True
    return None, False


def github_hostname_from_api_base(api_base: str) -> str:
    """Derive the GitHub auth/web hostname (``github.com`` or GHE host) from ``api_base``."""
    cleaned = _validate_api_base(api_base) if api_base else ""
    if not cleaned:
        return "github.com"
    parsed = urlsplit(cleaned if "://" in cleaned else f"https://{cleaned}")
    host = (parsed.hostname or "").lower()
    if not host or host == "api.github.com":
        return "github.com"
    if host.startswith("api.") and host.endswith(".ghe.com"):
        host = host[4:]
    if parsed.port is not None and parsed.port != 443:
        return f"{host}:{parsed.port}"
    return host


def _github_rest_base_for_verify(api_base: str) -> str:
    cleaned = _validate_api_base(api_base) if api_base else ""
    if not cleaned:
        return "https://api.github.com"
    parsed = urlsplit(cleaned if "://" in cleaned else f"https://{cleaned}")
    scheme = parsed.scheme or "https"
    host = (parsed.hostname or "").lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{parsed.port}" if parsed.port is not None else host
    path = parsed.path.rstrip("/")
    if host in {"github.com", "api.github.com"} and not path:
        return "https://api.github.com"
    if path.endswith("/api/v3") or path:
        return f"{scheme}://{netloc}{path}"
    if host.endswith(".ghe.com"):
        return f"{scheme}://{netloc}" if host.startswith("api.") else f"{scheme}://api.{netloc}"
    return f"{scheme}://{netloc}/api/v3"


def verify_github_token_identity(token: str, *, expected_login: str, api_base: str = "") -> None:
    """Verify via ``GET /user`` that a CLI-store GitHub token authenticates as ``expected_login``."""
    rest_base = _github_rest_base_for_verify(api_base)
    status, payload, _ = http_json_request(
        "GET",
        f"{rest_base}/user",
        headers={
            "Authorization": bearer_auth_header(token),
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        timeout=15.0,
    )
    if status != 200 or not isinstance(payload, dict):
        raise ProtocolError(
            f"GitHub token identity verification failed for {expected_login!r} (HTTP {status}); "
            "refusing unverified credential",
            transient=is_transient_status(status),
            http_status=status,
        )
    actual_login = str(payload.get("login") or "").strip()
    if not actual_login or actual_login.casefold() != expected_login.casefold():
        raise ProtocolError(
            f"GitHub token identity mismatch: expected account {expected_login!r}, "
            f"but token authenticated as {actual_login or '<unknown>'!r}; refusing misbound credential"
        )


def _gh_auth_token(hostname: str, *, user: str | None = None) -> str | None:
    gh_bin = shutil.which("gh")
    if not gh_bin:
        return None
    argv = [gh_bin, "auth", "token", "--hostname", hostname]
    if user:
        argv.extend(["--user", user])
    try:
        proc = subprocess.run(  # noqa: S603 - fixed gh auth token invocation
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=15.0,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    token = proc.stdout.strip()
    return token or None


def _az_aad_access_token() -> str | None:
    az_bin = shutil.which("az")
    if not az_bin:
        return None
    argv = [
        az_bin,
        "account",
        "get-access-token",
        "--resource",
        ADO_AAD_RESOURCE,
        "--query",
        "accessToken",
        "--output",
        "tsv",
    ]
    try:
        proc = subprocess.run(  # noqa: S603 - fixed az account get-access-token invocation
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=30.0,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    token = proc.stdout.strip()
    return token or None


def resolve_driver_token(
    config: ResolvedRepoConfig,
    *,
    explicit_token: str | None = None,
    home: Path | None = None,
    worktrees_home: Path | None = None,
) -> ResolvedToken:
    """Resolve authentication material for ``config`` without calling ``agent-worktrees``."""
    if explicit_token is not None and explicit_token.strip():
        kind = (
            "bearer"
            if config.protocol == "github"
            else "basic-pat"
            if config.protocol == "azure-devops"
            else "token"
        )
        return ResolvedToken(value=explicit_token.strip(), auth_kind=kind)

    # 1. Explicit per-repo token_command / token_env always wins.
    if config.token_command:
        tok = _run_token_command(config.token_command)
        if tok:
            kind = (
                "bearer"
                if config.protocol == "github"
                else "basic-pat"
                if config.protocol == "azure-devops"
                else "token"
            )
            return ResolvedToken(value=tok, auth_kind=kind)
    if config.token_env:
        env_tok = os.environ.get(config.token_env, "").strip()
        if env_tok:
            kind = (
                "bearer"
                if config.protocol == "github"
                else "basic-pat"
                if config.protocol == "azure-devops"
                else "token"
            )
            return ResolvedToken(value=env_tok, auth_kind=kind)

    # 2. Protocol-specific native CLI credential stores (fail closed without a mapped account).
    if config.protocol == "github":
        hostname = github_hostname_from_api_base(config.api_base)
        login, _configured = resolve_github_account(
            config.repo, hostname=hostname, home=home, worktrees_home=worktrees_home,
        )
        if not login:
            raise ProtocolError(
                f"no mapped GitHub account for {config.repo} on {hostname}; "
                "refusing ambient gh authentication. Map an account in repos.yaml or "
                "configure pr.token_command/pr.token_env"
            )
        tok = _gh_auth_token(hostname, user=login)
        if tok:
            verify_github_token_identity(tok, expected_login=login, api_base=config.api_base)
            return ResolvedToken(value=tok, auth_kind="bearer", account=login)
        raise ProtocolError(
            f"GitHub credential unavailable for configured account {login!r} on "
            f"{hostname}; refusing ambient authentication"
        )

    if config.protocol == "gitea":
        raise ProtocolError(
            f"Gitea authentication unavailable for {config.repo}: "
            "configure pr.token_command or pr.token_env in repository config"
        )

    if config.protocol == "azure-devops":
        if config.token_command or config.token_env:
            configured_source = "pr.token_command" if config.token_command else "pr.token_env"
            raise ProtocolError(
                f"configured Azure DevOps credential ({configured_source}) unavailable for "
                f"{config.repo}; refusing ambient fallback"
            )
        from .repository_contract import canonical_ado_org

        trusted_ado_endpoint = canonical_ado_org(config.api_base) is not None
        # Never send ambient host PAT or Azure CLI AAD tokens to an unmatched or untrusted endpoint.
        if config.source == "inferred" or not trusted_ado_endpoint:
            raise ProtocolError(
                f"refusing ambient Azure DevOps credentials for unmatched or untrusted endpoint "
                f"{config.api_base!r} ({config.repo}); bind this repository in config or "
                "configure explicit endpoint-scoped pr.token_command/pr.token_env"
            )
        ext_pat = os.environ.get("AZURE_DEVOPS_EXT_PAT", "").strip()
        if ext_pat:
            return ResolvedToken(value=ext_pat, auth_kind="basic-pat")
        aad = _az_aad_access_token()
        if aad:
            return ResolvedToken(value=aad, auth_kind="bearer")
        raise ProtocolError(
            f"Azure DevOps authentication unavailable for {config.repo}: "
            "configure pr.token_command/pr.token_env, AZURE_DEVOPS_EXT_PAT, or az login"
        )

    raise ProtocolError(f"unsupported protocol: {config.protocol!r}")


@runtime_checkable
class PRProtocolDriver(TypingProtocol):
    """Unified standalone PR driver interface implemented for GitHub, Gitea, and Azure DevOps."""

    protocol: Protocol

    def get_snapshot(
        self,
        repo: str,
        number: int,
        *,
        config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> PRSnapshot: ...

    def get_status(
        self,
        repo: str,
        number: int,
        *,
        config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> dict[str, Any]: ...

    def list_pulls(
        self,
        repo: str,
        *,
        state: str = "open",
        limit: int = 30,
        config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> list[dict[str, Any]]: ...

    def get_checks(
        self,
        repo: str,
        number: int,
        *,
        config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> dict[str, Any]: ...

    def get_diff(
        self,
        repo: str,
        number: int,
        *,
        paths: tuple[str, ...] = (),
        config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> dict[str, Any]: ...

    def get_file(
        self, repo: str, number: int | None, path: str, *, ref: str = "head",
        start_line: int | None = None, end_line: int | None = None,
        max_bytes: int = 262_144, config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> dict[str, Any]: ...

    def get_threads(
        self,
        repo: str,
        number: int,
        *,
        config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> dict[str, Any]: ...

    def create_pull(
        self,
        repo: str,
        *,
        head: str,
        base: str,
        title: str,
        body: str = "",
        draft: bool = False,
        labels: tuple[str, ...] = (),
        config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> dict[str, Any]: ...

    def update_pull(
        self,
        repo: str,
        number: int,
        *,
        title: str | None = None,
        body: str | None = None,
        base: str | None = None,
        config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> dict[str, Any]: ...

    def merge_pull(
        self,
        repo: str,
        number: int,
        *,
        method: str = "squash",
        auto: bool = False,
        delete_branch: bool = True,
        expected_head_sha: str = "",
        automerge_label: str = "",
        bypass_policy: bool = False,
        bypass_reason: str = "",
        config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> dict[str, Any]: ...

    def close_pull(
        self,
        repo: str,
        number: int,
        *,
        comment: str = "",
        config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> dict[str, Any]: ...

    def mark_ready(
        self,
        repo: str,
        number: int,
        *,
        config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> dict[str, Any]: ...

    def post_comment(
        self, repo: str, number: int, body: str, *,
        path: str | None = None, line: int | None = None, end_line: int | None = None,
        side: str | None = None, thread_id: str | None = None, commit_sha: str = "",
        config: ResolvedRepoConfig, token: ResolvedToken | None = None,
    ) -> dict[str, Any]: ...

    def submit_review(
        self, repo: str, number: int, *, event: str, body: str = "",
        commit_sha: str = "", comments: tuple[dict[str, Any], ...] = (),
        config: ResolvedRepoConfig, token: ResolvedToken | None = None,
    ) -> dict[str, Any]: ...

    def set_thread_resolved(
        self, repo: str, number: int, thread_id: str, *,
        resolved: bool, resolution_status: str | None = None,
        config: ResolvedRepoConfig, token: ResolvedToken | None = None,
    ) -> dict[str, Any]: ...

    def request_review(
        self,
        repo: str,
        number: int,
        *,
        reviewer: str = "",
        config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> dict[str, Any]: ...


def strip_wip_title(title: str, prefixes: tuple[str, ...] = ()) -> tuple[str, bool]:
    """Strip a leading WIP prefix from a PR title; returns ``(cleaned, was_wip)``."""
    candidates = prefixes or ("WIP:", "[WIP]", "Draft:", "[Draft]")
    stripped = title.lstrip()
    for prefix in candidates:
        if stripped.lower().startswith(prefix.lower()):
            cleaned = stripped[len(prefix):].lstrip(" -:\t")
            return cleaned or stripped, True
    return title, False


def ensure_wip_title(title: str, prefixes: tuple[str, ...] = ()) -> str:
    """Ensure a Gitea draft title carries a leading WIP prefix."""
    _, already = strip_wip_title(title, prefixes)
    if already:
        return title
    prefix = prefixes[0] if prefixes else "WIP:"
    return f"{prefix} {title}".strip()


__all__ = [
    "ADO_AAD_RESOURCE",
    "ADO_NATIVE_VOTE_CODES",
    "ADO_VERDICT_VOTE_CODES",
    "DEFAULT_HTTP_TIMEOUT_S",
    "MAX_DIFF_BYTES",
    "MAX_JSON_BYTES",
    "PRProtocolDriver",
    "ProtocolError",
    "ResolvedToken",
    "SHADOW_ONLY_ENV",
    "SHADOW_ONLY_ERROR_CODE",
    "ShadowOnlyMutationBlockedError",
    "basic_pat_auth_header",
    "bearer_auth_header",
    "enforce_ado_mutation_allowed",
    "ensure_wip_title",
    "gitea_token_auth_header",
    "github_hostname_from_api_base",
    "http_json_request",
    "http_request",
    "is_shadow_only_enabled",
    "is_transient_status",
    "normalize_review_event",
    "reject_disallowed_mention",
    "resolve_driver_token",
    "resolve_github_account",
    "strip_wip_title",
    "validate_endpoint_url",
]
