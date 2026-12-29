"""HTTP/TLS client for subscribing to an ``agent-pull-requests`` master endpoint.

Speaks the ``agent-pull-requests.repository-cache/v1`` HTTP contract directly
from ``agent-dispatch`` without importing or shelling out to the
``agent-pull-requests`` CLI. Supports both explicit endpoint settings and the
standard ``~/.agent-pull-requests/master.json`` federation config file.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import socket
import ssl
import stat
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from agent_procutil import no_window_kwargs

REPOSITORY_PROTOCOL = "agent-pull-requests.repository-cache/v1"
REVIEWER_ACTIONS_PROTOCOL = "agent-pull-requests.reviewer-actions/v1"
MASTER_CONFIG_SCHEMA = "agent-pull-requests.master-federation/v1"
MAX_CONFIG_BYTES = 65_536
MAX_RESPONSE_BYTES = 1_048_576
DEFAULT_TIMEOUT_SECONDS = 15.0
DEFAULT_CREDENTIAL_TTL_SECONDS = 300
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_TARGET_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_SUBSCRIPTION_OPS = frozenset({"subscribe", "events", "acknowledge"})
SUPPORTED_PROVIDERS = frozenset({"github", "gitea", "azure-devops"})
_FORBIDDEN_ADO_CHARS = frozenset("#?%\\")


def validate_repo_slug(repo: str, *, provider: str | None = None) -> bool:
    """Validate repository slug; allow literal spaces in Azure DevOps Project/repo names."""
    if not isinstance(repo, str) or not repo or len(repo) > 256:
        return False
    if provider == "azure-devops":
        if repo.count("/") != 1:
            return False
        project, repository = repo.split("/")
        for part in (project, repository):
            if (
                not part
                or part != part.strip()
                or part in (".", "..")
                or any(ord(ch) < 32 or ord(ch) == 127 or ch in _FORBIDDEN_ADO_CHARS for ch in part)
            ):
                return False
        return True
    return _REPO_RE.fullmatch(repo) is not None


class PRServiceUnavailableError(RuntimeError):
    """Fail-closed refusal when the PR service cannot serve fresh, valid state."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


class PRServiceHttpError(PRServiceUnavailableError):
    """Structured 4xx protocol error returned by the PR service HTTP endpoint."""

    def __init__(self, status: int, error_code: str) -> None:
        self.status = status
        super().__init__(error_code, f"HTTP {status}")


def validate_service_url(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("pr_service url must be a non-empty string")
    value = raw.strip().rstrip("/")
    parsed = urlsplit(value)
    if (
        parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("pr_service url must not contain credentials, query, or fragment")
    if parsed.scheme == "https" and parsed.hostname:
        return value
    if parsed.scheme == "http" and parsed.hostname == "127.0.0.1" and parsed.port:
        return value
    raise ValueError("pr_service url must use https:// (or http://127.0.0.1:<port> loopback)")


def _validate_abs_path(raw: object, label: str) -> Path:
    if not isinstance(raw, str) or not raw.strip() or "\0" in raw:
        raise ValueError(f"{label} must be an absolute path")
    path = Path(raw).expanduser()
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError(f"{label} must be a canonical absolute path")
    return path


def _validate_credential_command(raw: object, *, url: str) -> tuple[str, ...]:
    if raw is None:
        if url.startswith("https://"):
            raise ValueError("https pr_service endpoint requires credential_command")
        return ()
    if (
        not isinstance(raw, (list, tuple))
        or not 1 <= len(raw) <= 64
        or any(not isinstance(item, str) or not item or "\0" in item for item in raw)
    ):
        raise ValueError("credential_command must be a non-empty list of strings")
    resolved = _validate_abs_path(raw[0], "credential_command[0]")
    return (str(resolved), *raw[1:])


@dataclass(frozen=True)
class PRServiceConnectionConfig:
    url: str
    credential_command: tuple[str, ...] = ()
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    ca_file: Path | None = None
    credential_ttl_seconds: int = DEFAULT_CREDENTIAL_TTL_SECONDS

    def __post_init__(self) -> None:
        validate_service_url(self.url)
        if (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, (int, float))
            or not 0.5 <= float(self.timeout_seconds) <= 120.0
        ):
            raise ValueError("timeout_seconds must be between 0.5 and 120.0")
        if (
            type(self.credential_ttl_seconds) is not int
            or not 1 <= self.credential_ttl_seconds <= 3600
        ):
            raise ValueError("credential_ttl_seconds must be an integer in 1..3600")


@dataclass(frozen=True)
class PRServiceScope:
    expected_provider: str | None = None
    expected_endpoint: str | None = None
    expected_repo: str | None = None
    expected_account: str | None = None
    expected_namespace: str | None = None


@dataclass(frozen=True)
class TargetCapabilities:
    protocol: str
    namespace: str
    repository_key: str
    target: str
    identity: dict[str, str]
    subscriptions_supported: bool


def default_master_config_path() -> Path:
    from .install_paths import sibling_install_dir

    env_override = os.environ.get("AGENT_PULL_REQUESTS_MASTER_CONFIG")
    if env_override:
        return Path(env_override).expanduser()
    home = os.environ.get("AGENT_PULL_REQUESTS_HOME")
    if home:
        return Path(home).expanduser() / "master.json"
    return sibling_install_dir("agent-pull-requests") / "master.json"


def load_connection_config(
    *,
    url: str | None = None,
    credential_command: Sequence[str] | None = None,
    ca_file: str | None = None,
    master_config: str | None = None,
    timeout_seconds: float | None = None,
) -> PRServiceConnectionConfig:
    """Resolve endpoint connection details from explicit settings or ``master.json``."""
    if url is not None:
        clean_url = validate_service_url(url)
        cred = _validate_credential_command(credential_command, url=clean_url)
        ca = _validate_abs_path(ca_file, "ca_file") if ca_file is not None else None
        return PRServiceConnectionConfig(
            url=clean_url,
            credential_command=cred,
            timeout_seconds=float(timeout_seconds or DEFAULT_TIMEOUT_SECONDS),
            ca_file=ca,
        )
    path = (
        _validate_abs_path(master_config, "master_config")
        if master_config is not None
        else default_master_config_path()
    )
    if path.is_symlink() or not path.is_file():
        raise PRServiceUnavailableError(
            "master_config_unavailable", f"missing master config: {path}",
        )
    info = path.stat()
    if info.st_size > MAX_CONFIG_BYTES:
        raise PRServiceUnavailableError("invalid_master_config", "master config exceeds size limit")
    if os.name == "posix" and (info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
        raise PRServiceUnavailableError(
            "invalid_master_config", "master config must not be group/world writable",
        )
    try:
        data = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise PRServiceUnavailableError("invalid_master_config", str(exc)) from None
    if (
        not isinstance(data, dict)
        or data.get("schema") != MASTER_CONFIG_SCHEMA
        or type(data.get("version")) is not int
        or data["version"] != 1
    ):
        raise PRServiceUnavailableError("invalid_master_config", "unsupported schema or version")
    try:
        clean_url = validate_service_url(data.get("url"))
        cred = _validate_credential_command(data.get("credential_command"), url=clean_url)
        raw_ca = data.get("ca_file")
        ca = _validate_abs_path(raw_ca, "ca_file") if raw_ca is not None else None
        eff_timeout = (
            float(timeout_seconds)
            if timeout_seconds is not None
            else float(data.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS))
        )
        return PRServiceConnectionConfig(
            url=clean_url,
            credential_command=cred,
            timeout_seconds=eff_timeout,
            ca_file=ca,
            credential_ttl_seconds=int(
                data.get("credential_ttl_seconds", DEFAULT_CREDENTIAL_TTL_SECONDS)
            ),
        )
    except (TypeError, ValueError) as exc:
        raise PRServiceUnavailableError("invalid_master_config", str(exc)) from None


def validate_identity(
    raw: object, scope: PRServiceScope, *, require_ado_pins: bool = True,
) -> dict[str, str]:
    """Fail-closed validation of a repository identity document against configured scope."""
    if not isinstance(raw, Mapping):
        raise PRServiceUnavailableError("feed_unavailable_or_scope_changed")
    fields = ("namespace", "provider", "endpoint", "account", "repo")
    identity: dict[str, str] = {}
    for key in fields:
        val = raw.get(key)
        if not isinstance(val, str) or not val.strip() or any(ord(ch) < 32 for ch in val):
            raise PRServiceUnavailableError("feed_unavailable_or_scope_changed")
        identity[key] = val.strip()
    if identity["provider"] not in SUPPORTED_PROVIDERS:
        raise PRServiceUnavailableError("feed_unavailable_or_scope_changed")
    if require_ado_pins and identity["provider"] == "azure-devops" and (
        scope.expected_provider != "azure-devops"
        or scope.expected_endpoint is None
        or scope.expected_repo is None
    ):
        raise PRServiceUnavailableError("feed_unavailable_or_scope_changed")
    if not validate_repo_slug(identity["repo"], provider=identity["provider"]):
        raise PRServiceUnavailableError("feed_unavailable_or_scope_changed")
    parsed_ep = urlsplit(identity["endpoint"])
    if parsed_ep.scheme != "https" or not parsed_ep.hostname or identity["endpoint"].endswith("/"):
        raise PRServiceUnavailableError("feed_unavailable_or_scope_changed")
    if (
        (scope.expected_namespace is not None and identity["namespace"] != scope.expected_namespace)
        or (scope.expected_provider is not None and identity["provider"] != scope.expected_provider)
        or (scope.expected_endpoint is not None and identity["endpoint"] != scope.expected_endpoint)
        or (scope.expected_account is not None and identity["account"] != scope.expected_account)
        or (
            scope.expected_repo is not None
            and identity["repo"].casefold() != scope.expected_repo.casefold()
        )
    ):
        raise PRServiceUnavailableError("feed_unavailable_or_scope_changed")
    return identity


def target_repo_for_identity(identity: Mapping[str, str]) -> str:
    """Render the canonical host-qualified target repository path from an identity."""
    repo = identity["repo"]
    parsed_ep = urlsplit(identity["endpoint"])
    base_prefix = parsed_ep.path.rstrip("/")
    if identity["provider"] == "github":
        if parsed_ep.netloc.casefold() == "api.github.com":
            return f"github.com/{repo}"
        if base_prefix.endswith("/api/v3"):
            base_prefix = base_prefix[: -len("/api/v3")]
        return f"{parsed_ep.netloc}{base_prefix}/{repo}"
    return f"{parsed_ep.netloc}{base_prefix}/{repo}"


def validate_inventory(inventory: object, *, now: int, max_age_seconds: int) -> int:
    """Validate that repository inventory is complete, error-free, and within max_age."""
    if not isinstance(inventory, Mapping) or inventory.get("outcome") != "complete":
        raise PRServiceUnavailableError("repository_inventory_incomplete")
    if inventory.get("error"):
        raise PRServiceUnavailableError("repository_inventory_errored")
    observed_at = inventory.get("observed_at")
    if type(observed_at) is not int or observed_at <= 0:
        raise PRServiceUnavailableError("repository_inventory_missing_timestamp")
    if now - observed_at > max_age_seconds:
        raise PRServiceUnavailableError("repository_inventory_stale")
    return observed_at


def validate_audit_pr(
    pr_doc: object, *, now: int, max_age_seconds: int,
) -> tuple[str, bool, str, str, int]:
    """Return ``(pr_state, merged, head_sha, base_sha, observed_at)`` or fail closed."""
    if not isinstance(pr_doc, Mapping):
        raise PRServiceUnavailableError("pr_audit_missing")
    if pr_doc.get("error"):
        raise PRServiceUnavailableError("pr_audit_entry_errored")
    observed_at = pr_doc.get("observed_at")
    if type(observed_at) is not int or observed_at <= 0:
        raise PRServiceUnavailableError("pr_audit_missing_observed_at")
    facts = pr_doc.get("facts")
    if not isinstance(facts, Mapping):
        raise PRServiceUnavailableError("pr_audit_missing_facts")
    pr_state = facts.get("pr_state")
    merged = facts.get("merged")
    if pr_state not in {"open", "closed", "merged"} or type(merged) is not bool:
        raise PRServiceUnavailableError("pr_audit_invalid_state")
    is_merged = merged or pr_state == "merged"
    # Merged PRs are terminal; open and closed-unmerged PRs can still change/reopen.
    if not is_merged and now - observed_at > max_age_seconds:
        raise PRServiceUnavailableError("pr_audit_entry_stale")
    head_sha = str(facts.get("head_sha") or "")
    base_sha = str(facts.get("base_sha") or "")
    return ("merged" if is_merged else str(pr_state)), is_merged, head_sha, base_sha, observed_at


class _DeadlineSocket:
    """Socket wrapper enforcing an absolute monotonic deadline on every I/O operation."""

    def __init__(
        self,
        sock: Any,
        *,
        deadline: float,
        monotonic: Callable[[], float],
    ) -> None:
        self._sock = sock
        self._deadline = deadline
        self._monotonic = monotonic

    def _apply_budget(self) -> float:
        remaining = self._deadline - self._monotonic()
        if remaining <= 0:
            raise TimeoutError("pr_service_deadline_exceeded")
        self._sock.settimeout(remaining)
        return remaining

    def recv(self, bufsize: int, flags: int = 0) -> bytes:
        self._apply_budget()
        data: bytes = self._sock.recv(bufsize, flags)
        return data

    def recv_into(self, buffer: Any, nbytes: int = 0, flags: int = 0) -> int:
        self._apply_budget()
        count: int = self._sock.recv_into(buffer, nbytes, flags)
        return count

    def sendall(self, data: Any, flags: int = 0) -> None:
        self._apply_budget()
        self._sock.sendall(data, flags)

    def send(self, data: Any, flags: int = 0) -> int:
        self._apply_budget()
        sent: int = self._sock.send(data, flags)
        return sent

    def makefile(self, mode: str = "r", buffering: int | None = None, **kwargs: Any) -> Any:
        # Wrap ``self`` in SocketIO so BufferedReader.readline() (response status & headers)
        # and read1() (body chunks) route every recv_into() through _apply_budget().
        import io

        self._sock._io_refs += 1
        raw = socket.SocketIO(self, mode)  # type: ignore[arg-type]
        buf_size: int = (
            io.DEFAULT_BUFFER_SIZE if (buffering is None or buffering == -1) else buffering
        )
        if buf_size == 0:
            return raw
        return io.BufferedReader(raw, buf_size)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._sock, name)


class _DeadlineHTTPConnection(http.client.HTTPConnection):
    def __init__(
        self,
        host: str,
        port: int | None,
        *,
        deadline: float,
        monotonic: Callable[[], float],
    ) -> None:
        self._deadline = deadline
        self._monotonic = monotonic
        remaining = max(0.001, deadline - monotonic())
        super().__init__(host, port, timeout=remaining)

    def connect(self) -> None:
        remaining = self._deadline - self._monotonic()
        if remaining <= 0:
            raise TimeoutError("pr_service_deadline_exceeded")
        self.timeout = remaining
        super().connect()
        self.sock = _DeadlineSocket(
            self.sock, deadline=self._deadline, monotonic=self._monotonic,
        )


class _DeadlineHTTPSConnection(http.client.HTTPSConnection):
    def __init__(
        self,
        host: str,
        port: int | None,
        *,
        context: ssl.SSLContext | None,
        deadline: float,
        monotonic: Callable[[], float],
    ) -> None:
        self._deadline = deadline
        self._monotonic = monotonic
        remaining = max(0.001, deadline - monotonic())
        super().__init__(host, port, timeout=remaining, context=context)

    def connect(self) -> None:
        remaining = self._deadline - self._monotonic()
        if remaining <= 0:
            raise TimeoutError("pr_service_deadline_exceeded")
        self.timeout = remaining
        super().connect()
        self.sock = _DeadlineSocket(
            self.sock, deadline=self._deadline, monotonic=self._monotonic,
        )


class PRServiceClient:
    """Bounded stdlib HTTP/TLS client for ``agent-pull-requests.repository-cache/v1``."""

    def __init__(
        self,
        config: PRServiceConnectionConfig,
        *,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        credential_runner: Callable[[Sequence[str], float], Any] | None = None,
    ) -> None:
        self.config = config
        self._clock = clock
        self._monotonic = monotonic
        self._credential_runner = credential_runner
        self._cached_token: str | None = None
        self._cached_token_expires: float = 0.0
        self._capabilities: dict[str, TargetCapabilities] = {}
        self._ssl_context: ssl.SSLContext | None = (
            ssl.create_default_context(cafile=str(config.ca_file))
            if config.ca_file is not None
            else ssl.create_default_context()
        )
        parsed = urlsplit(config.url)
        self._scheme = parsed.scheme
        self._host = str(parsed.hostname or "")
        self._port = parsed.port
        self._base_path = parsed.path.rstrip("/")

    def _effective_timeout(self, deadline: float | None) -> float:
        if deadline is None:
            return self.config.timeout_seconds
        remaining = deadline - self._monotonic()
        if remaining <= 0:
            raise PRServiceUnavailableError("pr_service_deadline_exceeded")
        return min(self.config.timeout_seconds, remaining)

    def _bearer_token(self, *, deadline: float | None = None) -> str | None:
        if not self.config.credential_command:
            return None
        now = self._clock()
        if self._cached_token is not None and now < self._cached_token_expires:
            return self._cached_token
        timeout = min(10.0, self._effective_timeout(deadline))
        try:
            if self._credential_runner is not None:
                proc = self._credential_runner(self.config.credential_command, timeout)
            else:
                from .local_control_ipc import strip_control_credential_env

                proc = subprocess.run(
                    list(self.config.credential_command),
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                    timeout=timeout,
                    env=strip_control_credential_env(os.environ),
                    **no_window_kwargs(),
                )
        except (subprocess.TimeoutExpired, OSError):
            raise PRServiceUnavailableError("credential_command_failed") from None
        if int(getattr(proc, "returncode", 1)) != 0:
            raise PRServiceUnavailableError("credential_command_failed")
        token = str(getattr(proc, "stdout", "") or "").rstrip("\r\n")
        if not token or not token.isascii() or any(ch.isspace() for ch in token):
            raise PRServiceUnavailableError("credential_command_invalid_output")
        self._cached_token = token
        self._cached_token_expires = now + self.config.credential_ttl_seconds
        return token

    def _headers(self, *, has_body: bool, deadline: float | None = None) -> dict[str, str]:
        headers: dict[str, str] = {"Accept": "application/json", "Connection": "close"}
        if has_body:
            headers["Content-Type"] = "application/json"
        token = self._bearer_token(deadline=deadline)
        if token is not None:
            # Split scheme literal to avoid downstream content-masking rewrites.
            scheme = "Bear" + "er "
            headers["Authorization"] = scheme + token
        return headers

    def _read_bounded(
        self, stream: Any, max_bytes: int, deadline: float,
    ) -> bytes:
        """Read up to ``max_bytes`` while enforcing the remaining monotonic deadline per chunk."""
        buf = bytearray()
        read_fn = getattr(stream, "read1", None)
        if not callable(read_fn):
            read_fn = stream.read
        while len(buf) < max_bytes:
            if callable(getattr(stream, "isclosed", None)) and stream.isclosed():
                break
            self._effective_timeout(deadline)
            chunk = read_fn(min(4096, max_bytes - len(buf)))
            if not chunk:
                break
            buf.extend(chunk)
        return bytes(buf)

    def _http_json(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        eff_deadline = (
            deadline
            if deadline is not None
            else self._monotonic() + self.config.timeout_seconds
        )
        raw_body = (
            json.dumps(body, allow_nan=False, separators=(",", ":")).encode("utf-8")
            if body is not None
            else None
        )
        # Acquire headers (including credential command) first, then verify remaining
        # budget before opening the deadline-enforcing socket connection.
        headers = self._headers(has_body=raw_body is not None, deadline=eff_deadline)
        self._effective_timeout(eff_deadline)
        conn: http.client.HTTPConnection
        if self._scheme == "https":
            conn = _DeadlineHTTPSConnection(
                self._host,
                self._port,
                context=self._ssl_context,
                deadline=eff_deadline,
                monotonic=self._monotonic,
            )
        else:
            conn = _DeadlineHTTPConnection(
                self._host,
                self._port,
                deadline=eff_deadline,
                monotonic=self._monotonic,
            )
        try:
            conn.request(method, self._base_path + path, body=raw_body, headers=headers)
            resp = conn.getresponse()
            status = int(resp.status)
            if 300 <= status < 400:
                raise PRServiceUnavailableError("pr_service_redirect_refused", f"HTTP {status}")
            if status >= 400:
                err_code = f"http_{status}"
                try:
                    err_raw = self._read_bounded(resp, 8192, eff_deadline)
                    err_doc = json.loads(err_raw.decode("utf-8"))
                    if isinstance(err_doc, dict) and isinstance(err_doc.get("error"), str):
                        err_code = err_doc["error"]
                except PRServiceUnavailableError:
                    raise
                except Exception:
                    pass
                if status in (400, 404, 409, 410, 413):
                    raise PRServiceHttpError(status, err_code)
                raise PRServiceUnavailableError(err_code, f"HTTP {status}")
            raw = self._read_bounded(resp, MAX_RESPONSE_BYTES + 1, eff_deadline)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise PRServiceUnavailableError("pr_service_response_too_large")
            parsed = json.loads(raw.decode("utf-8"))
        except PRServiceUnavailableError:
            raise
        except (http.client.HTTPException, TimeoutError, OSError, UnicodeError, ValueError) as exc:
            if eff_deadline - self._monotonic() <= 0 or "pr_service_deadline_exceeded" in str(exc):
                raise PRServiceUnavailableError("pr_service_deadline_exceeded") from None
            raise PRServiceUnavailableError("pr_service_unreachable", str(exc)) from None
        finally:
            conn.close()
        if not isinstance(parsed, dict):
            raise PRServiceUnavailableError("pr_service_invalid_response")
        return parsed

    def capabilities(
        self, target: str, *, refresh: bool = False, deadline: float | None = None,
    ) -> TargetCapabilities:
        if not _TARGET_RE.fullmatch(target):
            raise PRServiceUnavailableError("invalid_target")
        if not refresh and target in self._capabilities:
            return self._capabilities[target]
        doc = self._http_json(
            "GET", f"/v1/repositories/{target}/capabilities", deadline=deadline,
        )
        protocol = doc.get("protocol")
        namespace = doc.get("namespace")
        repo_key = doc.get("repository_key")
        identity = doc.get("identity")
        if (
            protocol != REPOSITORY_PROTOCOL
            or not isinstance(namespace, str)
            or not namespace
            or not isinstance(repo_key, str)
            or not repo_key
            or not isinstance(identity, Mapping)
        ):
            raise PRServiceUnavailableError("pr_service_invalid_capabilities")
        clean_id = validate_identity(identity, PRServiceScope(), require_ado_pins=False)
        subs = doc.get("subscriptions")
        subs_supported = (
            isinstance(subs, Mapping)
            and subs.get("protocol") == REPOSITORY_PROTOCOL
            and isinstance(subs.get("operations"), list)
            and _SUBSCRIPTION_OPS.issubset(set(subs["operations"]))
        )
        caps = TargetCapabilities(
            protocol=protocol,
            namespace=namespace,
            repository_key=repo_key,
            target=target,
            identity=clean_id,
            subscriptions_supported=subs_supported,
        )
        self._capabilities[target] = caps
        return caps

    def request(
        self,
        target: str,
        operation: str,
        payload: dict[str, Any],
        *,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        caps = self.capabilities(target, deadline=deadline)
        envelope = {
            "protocol": caps.protocol,
            "namespace": caps.namespace,
            "repository_key": caps.repository_key,
            "request": payload,
        }
        try:
            reply = self._http_json(
                "POST", f"/v1/repositories/{target}/{operation}", envelope, deadline=deadline,
            )
        except PRServiceHttpError as exc:
            if exc.status == 409 and exc.code == "repository_binding_mismatch":
                self._capabilities.pop(target, None)
            raise
        result = reply.get("result")
        if (
            reply.get("protocol") != caps.protocol
            or reply.get("namespace") != caps.namespace
            or reply.get("repository_key") != caps.repository_key
            or not isinstance(result, dict)
        ):
            raise PRServiceUnavailableError("pr_service_binding_mismatch")
        return result

    def subscribe(
        self,
        target: str,
        *,
        request_id: str,
        ttl: int,
        after: int | None = None,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"request_id": request_id, "ttl": ttl}
        if after is not None:
            payload["after"] = after
        return self.request(target, "subscribe", payload, deadline=deadline)

    def events(
        self,
        target: str,
        *,
        registration_id: str,
        after: int | None = None,
        limit: int = 16,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"registration_id": registration_id, "limit": min(max(limit, 1), 16)}
        if after is not None:
            payload["after"] = after
        return self.request(target, "events", payload, deadline=deadline)

    def acknowledge(
        self,
        target: str,
        *,
        registration_id: str,
        event_id: str,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        return self.request(
            target,
            "acknowledge",
            {"registration_id": registration_id, "event_id": event_id},
            deadline=deadline,
        )

    def cancel(
        self, target: str, *, registration_id: str, deadline: float | None = None,
    ) -> dict[str, Any]:
        return self.request(target, "cancel", {"registration_id": registration_id}, deadline=deadline)

    def inspect(
        self, target: str, *, registration_id: str, deadline: float | None = None,
    ) -> dict[str, Any]:
        return self.request(target, "inspect", {"registration_id": registration_id}, deadline=deadline)

    def next_actions(
        self,
        target: str,
        *,
        reviewer: str,
        max_age_seconds: int,
        after: int | None = None,
        limit: int = 16,
        cursor: str | None = None,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "reviewer": reviewer,
            "max_age_seconds": max_age_seconds,
            "limit": min(max(limit, 1), 16),
        }
        if after is not None:
            payload["after"] = after
        if cursor is not None:
            payload["cursor"] = cursor
        return self.request(target, "next-actions", payload, deadline=deadline)

    def audit(
        self,
        target: str,
        *,
        number: int,
        reviewer: str,
        max_age_seconds: int,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        return self.request(
            target,
            "audit",
            {"number": number, "reviewer": reviewer, "max_age_seconds": max_age_seconds},
            deadline=deadline,
        )
