"""Read-only HTTP master gateway exposing local `agent-pull-requests-service` state.

Speaks the `agent-pull-requests.repository-cache/v1` federation contract so
remote or local `agent-pull-requests` clients (`MasterClient`, `master` CLI,
`master emit-reviewer`) can sync cached PR state and reviewer actions from one
authoritative service instance without duplicating forge polling.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

from agent_procutil.daemon_instances import daemon_entrypoint
from agent_pull_requests.dynamic_subscriptions import DynamicSubscriptionStore
from agent_pull_requests.webhook_relay import (
    WebhookRelayConfig,
    WebhookRelayDispatcher,
    load_webhook_relay_config,
)

from .http_master_subscriptions import (
    MasterSubscriptionsHandler,
    SubscriptionChangeCallback,
)
from .local_client import PROTOCOL as REPOSITORY_PROTOCOL
from .local_client import LocalClient, LocalRefreshHintUnsupported, LocalWebhookUnsupported
from .webhook_verify import (
    MAX_WEBHOOK_BYTES,
    WEBHOOK_PROTOCOL,
    classify_webhook_event,
    extract_webhook_event,
    verify_webhook_signature,
)

MAX_REQUEST_BYTES = 16_384
MAX_RESPONSE_BYTES = 1_048_576
DEFAULT_READ_DEADLINE_SECONDS = 25.0
DEFAULT_HEADER_TIMEOUT_SECONDS = 5.0
DEFAULT_AUTH_HEADER = "Authorization"
FEDERATED_READS = frozenset({"query", "audit", "worklists", "next-actions", "stale-reminders"})
FEDERATED_SUBSCRIPTIONS = frozenset(
    {"subscribe", "inspect-request", "inspect", "events", "acknowledge", "cancel"}
)
FEDERATED_OPERATIONS = FEDERATED_READS | FEDERATED_SUBSCRIPTIONS
_STRUCTURED_PROTOCOL_ERRORS: dict[str, int] = {
    "invalid_repository_request": 400,
    "repository_registration_not_found": 404,
    "repository_binding_mismatch": 409,
    "repository_consumer_mismatch": 409,
    "repository_request_conflict": 409,
    "repository_history_gap": 410,
    "repository_request_expired": 410,
    "repository_response_limit": 413,
    "refresh_hint_queue_full": 429,
}
_TARGET_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


class MasterReader(Protocol):
    deadline: float | None

    def request(self, operation: str, payload: dict[str, Any]) -> dict[str, Any]: ...


@dataclass
class LocalSocketReader:
    """Public-contract adapter over `LocalClient`."""

    client: LocalClient
    deadline: float | None = None

    def request(self, operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.client.deadline = self.deadline
        return self.client.request(operation, payload)

    def list_repositories(self) -> dict[str, Any]:
        self.client.deadline = self.deadline
        return self.client.list_repositories()

    def capabilities(self) -> dict[str, Any]:
        self.client.deadline = self.deadline
        return self.client.capabilities()

    def webhook_ping(
        self, *, event: str | None = None, delivery_id: str | None = None,
    ) -> dict[str, Any]:
        self.client.deadline = self.deadline
        return self.client.webhook_ping(event=event, delivery_id=delivery_id)

    def refresh_hint(self, *, number: int) -> dict[str, Any]:
        self.client.deadline = self.deadline
        return self.client.refresh_hint(number=number)


def _validate_capability(value: object) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 16_384
        or not value.isascii()
        or any(not ch.isprintable() or ch.isspace() for ch in value)
    ):
        raise ValueError("invalid master capability material")
    return value


def read_capability_file(path: Path) -> str:
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise ValueError("capability file must be an absolute regular file")
    info = path.stat()
    if os.name == "posix" and (info.st_mode & (stat.S_IRWXG | stat.S_IRWXO)):
        raise ValueError("capability file must be owner-only (0600)")
    if info.st_size > 16_386:
        raise ValueError("capability file exceeds size limit")
    return _validate_capability(path.read_text(encoding="ascii").rstrip("\r\n"))


def read_capability_command(argv: Sequence[str], *, timeout: float = 10.0) -> str:
    if not argv or not Path(argv[0]).is_absolute():
        raise ValueError("capability command must start with an absolute executable path")
    extra: dict[str, Any] = {}
    if sys.platform == "win32":
        extra["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            list(argv),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
            **extra,
        )
    except (subprocess.TimeoutExpired, OSError):
        raise ValueError("capability command timed out or failed") from None
    if proc.returncode != 0:
        raise ValueError("capability command exited non-zero")
    return _validate_capability(proc.stdout.rstrip("\r\n"))


@dataclass(frozen=True)
class HttpMasterConfig:
    namespace: str
    targets: tuple[str, ...]
    host: str = "127.0.0.1"
    port: int = 8080
    capability: str | None = None
    require_capability: bool = True
    auth_header: str = DEFAULT_AUTH_HEADER
    max_concurrency: int = 4
    read_deadline_seconds: float = DEFAULT_READ_DEADLINE_SECONDS
    webhook_secret: str | None = None
    webhook_relay_config: WebhookRelayConfig | None = None
    subscriptions_state_root: Path | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.namespace, str) or not 1 <= len(self.namespace) <= 128:
            raise ValueError("invalid master namespace")
        if (
            not self.targets
            or len(self.targets) > 64
            or len(set(self.targets)) != len(self.targets)
            or any(not isinstance(t, str) or not _TARGET_RE.fullmatch(t) for t in self.targets)
        ):
            raise ValueError("invalid master targets")
        if type(self.port) is not int or not 0 <= self.port <= 65535:
            raise ValueError("invalid master port")
        if not self.require_capability and self.host != "127.0.0.1":
            raise ValueError("unauthenticated HTTP master is permitted only on 127.0.0.1")
        if self.require_capability and self.capability is None:
            raise ValueError(
                "HTTP master requires a capability (--capability-file or "
                "--capability-command-arg), or explicit --allow-loopback-unauthenticated on 127.0.0.1"
            )
        if self.capability is not None:
            _validate_capability(self.capability)
        if self.webhook_secret is not None:
            _validate_capability(self.webhook_secret)
        if self.webhook_relay_config is not None and not isinstance(
            self.webhook_relay_config, WebhookRelayConfig
        ):
            raise ValueError("invalid master webhook_relay_config")
        if not isinstance(self.auth_header, str) or not re.fullmatch(
            r"[A-Za-z0-9-]+", self.auth_header
        ):
            raise ValueError("invalid master auth header name")
        if type(self.max_concurrency) is not int or not 1 <= self.max_concurrency <= 32:
            raise ValueError("invalid master max_concurrency")
        if self.subscriptions_state_root is not None:
            if (
                not isinstance(self.subscriptions_state_root, Path)
                or not self.subscriptions_state_root.is_absolute()
                or ".." in self.subscriptions_state_root.parts
            ):
                raise ValueError("subscriptions_state_root must be a canonical absolute path")


def _derive_capabilities(
    namespace: str, target: str, reader: MasterReader,
) -> dict[str, Any]:
    cap_fn = getattr(reader, "capabilities", None)
    if callable(cap_fn):
        derived = dict(cap_fn())
    else:
        sample = reader.request("query", {"limit": 1})
        identity = sample.get("identity") if isinstance(sample, dict) else None
        if not isinstance(identity, dict):
            identity = {
                "namespace": namespace,
                "provider": "unknown",
                "endpoint": "",
                "account": "",
                "repo": target,
            }
        repo_key = hashlib.sha256(
            json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        derived = {
            "protocol": REPOSITORY_PROTOCOL,
            "namespace": namespace,
            "repository_key": repo_key,
            "target": target,
            "identity": identity,
        }
    if derived.get("continuing") is not False and "subscriptions" not in derived:
        derived["subscriptions"] = {
            "protocol": REPOSITORY_PROTOCOL,
            "operations": sorted(FEDERATED_SUBSCRIPTIONS),
        }
    return derived


class _DeadlineReader:
    """Bounded-deadline byte stream preventing slow-trickle header/body slot monopolization."""

    def __init__(self, raw: Any, sock: Any, deadline: float) -> None:
        self._raw = raw
        self._sock = sock
        self.deadline = deadline

    def _apply_budget(self) -> None:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("request receive deadline expired")
        self._sock.settimeout(remaining)

    def readline(self, limit: int = -1) -> bytes:
        buf = bytearray()
        while True:
            self._apply_budget()
            if limit >= 0 and len(buf) >= limit:
                return bytes(buf)
            chunk = self._raw.read1(1) if hasattr(self._raw, "read1") else self._raw.read(1)
            if not chunk:
                return bytes(buf)
            buf.extend(chunk)
            if chunk == b"\n":
                return bytes(buf)

    def read(self, size: int = -1) -> bytes:
        if size == 0:
            return b""
        buf = bytearray()
        while size < 0 or len(buf) < size:
            self._apply_budget()
            want = 4096 if size < 0 else min(4096, size - len(buf))
            chunk = (
                self._raw.read1(want) if hasattr(self._raw, "read1") else self._raw.read(want)
            )
            if not chunk:
                break
            buf.extend(chunk)
        return bytes(buf)

    def close(self) -> None:
        self._raw.close()


class _BoundedHTTPServer(ThreadingHTTPServer):
    """Bound connection admission before spawning handler threads and enforce socket timeouts."""

    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_class: type[BaseHTTPRequestHandler],
        *,
        slots: threading.BoundedSemaphore,
        stopping: threading.Event,
        header_timeout: float,
    ) -> None:
        self._slots = slots
        self._stopping = stopping
        self._header_timeout = header_timeout
        super().__init__(server_address, handler_class)

    def process_request(self, request: Any, client_address: Any) -> None:
        if self._stopping.is_set() or not self._slots.acquire(timeout=0.1):
            try:
                request.settimeout(0.5)
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Type: application/json\r\n"
                    b"Cache-Control: no-store\r\n"
                    b"Content-Length: 33\r\n"
                    b"Connection: close\r\n\r\n"
                    b'{"error":"pr_master_unavailable"}'
                )
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            request.settimeout(self._header_timeout)
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            self.shutdown_request(request)
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class HttpMasterServer:
    """Bounded read-only HTTP master server speaking `repository-cache/v1`."""

    def __init__(
        self,
        config: HttpMasterConfig,
        reader_factory: Callable[[str], MasterReader],
        *,
        subscription_store: DynamicSubscriptionStore | None = None,
        on_subscription_change: SubscriptionChangeCallback | None = None,
        webhook_relay: WebhookRelayDispatcher | None = None,
    ) -> None:
        self.config = config
        self._reader_factory = reader_factory
        self._owns_webhook_relay = (
            webhook_relay is None and config.webhook_relay_config is not None
        )
        self._webhook_relay: WebhookRelayDispatcher | None = (
            webhook_relay
            if webhook_relay is not None
            else (
                WebhookRelayDispatcher(config.webhook_relay_config)
                if config.webhook_relay_config is not None
                else None
            )
        )
        effective_store = subscription_store
        if effective_store is None and config.subscriptions_state_root is not None:
            effective_store = DynamicSubscriptionStore(
                state_root=config.subscriptions_state_root, persist=True,
            )
        self._subscriptions: MasterSubscriptionsHandler | None = (
            MasterSubscriptionsHandler(
                config.namespace, effective_store, on_change=on_subscription_change,
            )
            if effective_store is not None
            else None
        )
        self._slots = threading.BoundedSemaphore(config.max_concurrency)
        self._stopping = threading.Event()
        self._httpd = _BoundedHTTPServer(
            (config.host, config.port),
            self._make_handler(),
            slots=self._slots,
            stopping=self._stopping,
            header_timeout=min(DEFAULT_HEADER_TIMEOUT_SECONDS, config.read_deadline_seconds),
        )

    @property
    def port(self) -> int:
        return int(self._httpd.server_port)

    @property
    def url(self) -> str:
        return f"http://{self.config.host}:{self.port}"

    def _submit_webhook_relay(
        self, target: str, event_name: str, delivery_id: str | None, raw_body: bytes,
    ) -> list[dict[str, Any]]:
        if self._webhook_relay is None:
            return []
        return [
            item.to_public_dict()
            for item in self._webhook_relay.submit(target, event_name, delivery_id, raw_body)
        ]

    def _authorized(self, headers: Any) -> bool:
        if headers.get("Origin") is not None:
            return False
        if not self.config.require_capability:
            return True
        if not self.config.capability:
            return False
        supplied = headers.get(self.config.auth_header, "")
        if not supplied:
            return False
        if self.config.auth_header.casefold() == "authorization":
            scheme = "Bear" + "er "
            if not supplied.startswith(scheme):
                return False
            token = supplied[len(scheme) :]
            return bool(token) and hmac.compare_digest(
                token.encode("utf-8"), self.config.capability.encode("utf-8"),
            )
        return hmac.compare_digest(
            supplied.encode("utf-8"), self.config.capability.encode("utf-8"),
        )

    def _list_repositories(self) -> dict[str, Any]:
        first_reader = self._reader_factory(self.config.targets[0])
        first_reader.deadline = time.monotonic() + self.config.read_deadline_seconds
        list_fn = getattr(first_reader, "list_repositories", None)
        if callable(list_fn):
            listing = dict(list_fn())
            raw_repos = listing.get("repositories")
            if (
                listing.get("protocol") == REPOSITORY_PROTOCOL
                and listing.get("namespace") == self.config.namespace
                and isinstance(raw_repos, list)
            ):
                allowed = set(self.config.targets)
                filtered = [
                    item
                    for item in raw_repos
                    if isinstance(item, dict) and item.get("target") in allowed
                ]
                out: dict[str, Any] = {
                    "protocol": REPOSITORY_PROTOCOL,
                    "namespace": self.config.namespace,
                    "repositories": filtered,
                }
                if self._subscriptions is not None:
                    out["dynamic_subscriptions"] = self._subscriptions.capability()
                return out
        repos: list[dict[str, Any]] = []
        for target in self.config.targets:
            reader = self._reader_factory(target)
            reader.deadline = time.monotonic() + self.config.read_deadline_seconds
            sample = reader.request("query", {"limit": 1})
            identity = sample.get("identity") if isinstance(sample, dict) else {}
            inventory = (
                sample.get("inventory")
                if isinstance(sample, dict) and isinstance(sample.get("inventory"), dict)
                else {"outcome": "unknown"}
            )
            pulls = sample.get("pulls") if isinstance(sample, dict) else []
            member_count = (
                sum(
                    1
                    for item in pulls
                    if isinstance(item, dict)
                    and item.get("member") is not False
                    and item.get("departed_at") is None
                )
                if isinstance(pulls, list)
                else 0
            )
            repos.append(
                {
                    "target": target,
                    "identity": identity,
                    "inventory": inventory,
                    "known_members": member_count,
                }
            )
        out_fallback: dict[str, Any] = {
            "protocol": REPOSITORY_PROTOCOL,
            "namespace": self.config.namespace,
            "repositories": repos,
        }
        if self._subscriptions is not None:
            out_fallback["dynamic_subscriptions"] = self._subscriptions.capability()
        return out_fallback

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self) -> None:
                super().setup()
                header_deadline = time.monotonic() + min(
                    DEFAULT_HEADER_TIMEOUT_SECONDS, owner.config.read_deadline_seconds,
                )
                self.rfile = _DeadlineReader(  # type: ignore[assignment]
                    self.rfile, self.connection, header_deadline,
                )

            def log_message(self, _fmt: str, *_args: Any) -> None:
                return

            def _send_json(self, status: int, value: dict[str, Any]) -> None:
                raw = json.dumps(value, allow_nan=False, separators=(",", ":")).encode("utf-8")
                if len(raw) > MAX_RESPONSE_BYTES:
                    status = 503
                    raw = b'{"error":"pr_master_response_too_large"}'
                self.connection.settimeout(min(5.0, owner.config.read_deadline_seconds))
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                if not owner._authorized(self.headers):
                    self._send_json(403, {"error": "pr_master_not_authorized"})
                    return
                path = urlsplit(self.path).path
                if path == "/v1/repositories":
                    try:
                        self._send_json(200, owner._list_repositories())
                    except (OSError, ValueError, TypeError, KeyError, AttributeError):
                        self._send_json(503, {"error": "pr_master_read_unavailable"})
                    return
                if path == "/v1/subscriptions":
                    if owner._subscriptions is None:
                        self._send_json(404, {"error": "dynamic_subscriptions_unsupported"})
                        return
                    sub_deadline = time.monotonic() + owner.config.read_deadline_seconds
                    status, payload = owner._subscriptions.handle_get_list(deadline=sub_deadline)
                    self._send_json(status, payload)
                    return
                parts = [p for p in path.split("/") if p]
                if (
                    len(parts) == 4
                    and parts[:2] == ["v1", "repositories"]
                    and parts[3] == "capabilities"
                ):
                    target = parts[2]
                    if target not in owner.config.targets:
                        self._send_json(403, {"error": "repository_scope_refused"})
                        return
                    try:
                        reader = owner._reader_factory(target)
                        reader.deadline = time.monotonic() + owner.config.read_deadline_seconds
                        self._send_json(
                            200,
                            _derive_capabilities(owner.config.namespace, target, reader),
                        )
                    except (OSError, ValueError, TypeError, KeyError, AttributeError):
                        self._send_json(503, {"error": "pr_master_read_unavailable"})
                    return
                self._send_json(404, {"error": "not_found"})

            def _handle_webhook(self, target: str) -> None:
                if self.headers.get("Origin") is not None:
                    self._send_json(403, {"error": "pr_master_not_authorized"})
                    return
                secret = owner.config.webhook_secret
                if secret is None:
                    self._send_json(404, {"error": "webhook_not_configured"})
                    return
                if target not in owner.config.targets:
                    self._send_json(403, {"error": "repository_scope_refused"})
                    return
                try:
                    raw_len = int(self.headers.get("Content-Length", "-1"))
                except ValueError:
                    self._send_json(400, {"error": "invalid_webhook_request"})
                    return
                if raw_len < 0:
                    self._send_json(400, {"error": "invalid_webhook_request"})
                    return
                if raw_len > MAX_WEBHOOK_BYTES:
                    self._send_json(413, {"error": "webhook_payload_too_large"})
                    return
                deadline = time.monotonic() + owner.config.read_deadline_seconds
                body_deadline = min(deadline, time.monotonic() + 5.0)
                if isinstance(self.rfile, _DeadlineReader):
                    self.rfile.deadline = body_deadline
                else:
                    self.connection.settimeout(min(5.0, owner.config.read_deadline_seconds))
                try:
                    raw_body = self.rfile.read(raw_len)
                except TimeoutError:
                    self._send_json(408, {"error": "request_timeout"})
                    return
                if len(raw_body) != raw_len:
                    self._send_json(400, {"error": "invalid_webhook_request"})
                    return
                hdr_map = {k: v for k, v in self.headers.items()}
                if not verify_webhook_signature(raw_body, hdr_map, secret):
                    self._send_json(401, {"error": "invalid_webhook_signature"})
                    return
                event_name, delivery_id = extract_webhook_event(hdr_map)
                kind = classify_webhook_event(event_name)
                if kind == "ping":
                    self._send_json(
                        200,
                        {"protocol": WEBHOOK_PROTOCOL, "target": target, "pong": True},
                    )
                    return
                relays = owner._submit_webhook_relay(target, event_name, delivery_id, raw_body)
                if kind == "ignore":
                    if relays:
                        self._send_json(
                            202,
                            {
                                "protocol": WEBHOOK_PROTOCOL,
                                "target": target,
                                "accepted": True,
                                "ignored": False,
                                "event": event_name,
                                "relays": relays,
                            },
                        )
                        return
                    self._send_json(
                        202,
                        {
                            "protocol": WEBHOOK_PROTOCOL,
                            "target": target,
                            "accepted": False,
                            "ignored": True,
                            "event": event_name,
                        },
                    )
                    return
                def _send_relay_or_error(err_status: int, err_code: str) -> None:
                    if relays:
                        self._send_json(
                            202,
                            {
                                "protocol": WEBHOOK_PROTOCOL,
                                "target": target,
                                "accepted": True,
                                "event": event_name,
                                "relays": relays,
                                "ping_error": err_code,
                            },
                        )
                        return
                    self._send_json(err_status, {"error": err_code})

                try:
                    reader = owner._reader_factory(target)
                    reader.deadline = deadline
                    ping_fn = getattr(reader, "webhook_ping", None)
                    if not callable(ping_fn):
                        _send_relay_or_error(503, "webhook_ping_unavailable")
                        return
                    result = ping_fn(event=event_name, delivery_id=delivery_id)
                    response_doc: dict[str, Any] = {
                        "protocol": WEBHOOK_PROTOCOL,
                        "target": target,
                        "accepted": True,
                        "event": event_name,
                        "result": result,
                    }
                    if relays:
                        response_doc["relays"] = relays
                    self._send_json(202, response_doc)
                except LocalWebhookUnsupported:
                    _send_relay_or_error(501, "webhook_ping_unsupported")
                except (OSError, ValueError, TypeError, KeyError, AttributeError):
                    _send_relay_or_error(503, "pr_master_read_unavailable")

            def do_POST(self) -> None:
                path = urlsplit(self.path).path
                parts = [p for p in path.split("/") if p]
                if len(parts) == 3 and parts[:2] == ["v1", "webhooks"]:
                    self._handle_webhook(parts[2])
                    return
                if not owner._authorized(self.headers):
                    self._send_json(403, {"error": "pr_master_not_authorized"})
                    return
                if len(parts) == 3 and parts[:2] == ["v1", "subscriptions"]:
                    if owner._subscriptions is None:
                        self._send_json(404, {"error": "dynamic_subscriptions_unsupported"})
                        return
                    ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                    if ctype != "application/json":
                        self._send_json(415, {"error": "subscription_json_required"})
                        return
                    try:
                        raw_len = int(self.headers.get("Content-Length", "-1"))
                    except ValueError:
                        self._send_json(400, {"error": "invalid_subscription_request"})
                        return
                    if raw_len < 0:
                        self._send_json(400, {"error": "invalid_subscription_request"})
                        return
                    if raw_len > MAX_REQUEST_BYTES:
                        self._send_json(413, {"error": "subscription_request_limit"})
                        return
                    deadline = time.monotonic() + owner.config.read_deadline_seconds
                    body_deadline = min(deadline, time.monotonic() + 5.0)
                    if isinstance(self.rfile, _DeadlineReader):
                        self.rfile.deadline = body_deadline
                    else:
                        self.connection.settimeout(min(5.0, owner.config.read_deadline_seconds))
                    try:
                        raw_body = self.rfile.read(raw_len)
                    except TimeoutError:
                        self._send_json(408, {"error": "request_timeout"})
                        return
                    if len(raw_body) != raw_len:
                        self._send_json(400, {"error": "invalid_subscription_request"})
                        return
                    try:
                        sub_body = json.loads(raw_body.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError):
                        self._send_json(400, {"error": "invalid_subscription_request"})
                        return
                    status, payload = owner._subscriptions.handle_post(
                        parts[2], sub_body, deadline=deadline,
                    )
                    self._send_json(status, payload)
                    return
                if len(parts) != 4 or parts[:2] != ["v1", "repositories"]:
                    self._send_json(404, {"error": "not_found"})
                    return
                target, operation = parts[2], parts[3]
                if target not in owner.config.targets:
                    self._send_json(403, {"error": "repository_scope_refused"})
                    return
                if operation not in FEDERATED_OPERATIONS and operation not in ("webhook-ping", "refresh-hint"):
                    self._send_json(405, {"error": "repository_operation_refused"})
                    return
                try:
                    raw_len = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    self._send_json(400, {"error": "invalid_repository_request"})
                    return
                if raw_len < 0 or raw_len > MAX_REQUEST_BYTES:
                    self._send_json(413, {"error": "repository_request_limit"})
                    return
                deadline = time.monotonic() + owner.config.read_deadline_seconds
                body_deadline = min(deadline, time.monotonic() + 5.0)
                if isinstance(self.rfile, _DeadlineReader):
                    self.rfile.deadline = body_deadline
                else:
                    self.connection.settimeout(min(5.0, owner.config.read_deadline_seconds))
                try:
                    raw_body = self.rfile.read(raw_len)
                except TimeoutError:
                    self._send_json(408, {"error": "request_timeout"})
                    return
                try:
                    body = json.loads(raw_body.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    self._send_json(400, {"error": "invalid_repository_request"})
                    return
                if (
                    not isinstance(body, dict)
                    or not {"protocol", "namespace", "repository_key", "request"} <= body.keys()
                    or not isinstance(body["request"], dict)
                    or any(
                        not isinstance(body[k], str) or not body[k]
                        for k in ("protocol", "namespace", "repository_key")
                    )
                ):
                    self._send_json(400, {"error": "invalid_repository_request"})
                    return
                try:
                    # Reuse ONE reader across capability derivation and operation so LocalClient
                    # retains and enforces its originally selected repository_key binding.
                    reader = owner._reader_factory(target)
                    reader.deadline = deadline
                    cap = _derive_capabilities(owner.config.namespace, target, reader)
                    cap_protocol = cap.get("protocol") if isinstance(cap, dict) else None
                    cap_namespace = cap.get("namespace") if isinstance(cap, dict) else None
                    cap_repo_key = cap.get("repository_key") if isinstance(cap, dict) else None
                    if (
                        cap_protocol != REPOSITORY_PROTOCOL
                        or cap_namespace != owner.config.namespace
                        or not isinstance(cap_repo_key, str)
                        or not cap_repo_key
                    ):
                        self._send_json(503, {"error": "pr_master_read_unavailable"})
                        return
                    if (
                        body["protocol"] != cap_protocol
                        or body["namespace"] != cap_namespace
                        or body["repository_key"] != cap_repo_key
                    ):
                        self._send_json(409, {"error": "repository_binding_mismatch"})
                        return
                    if operation == "webhook-ping":
                        ping_fn = getattr(reader, "webhook_ping", None)
                        if not callable(ping_fn):
                            self._send_json(501, {"error": "webhook_ping_unsupported"})
                            return
                        req_doc = body["request"]
                        if req_doc.keys() - {"event", "delivery_id"}:
                            self._send_json(400, {"error": "invalid_repository_request"})
                            return
                        for field, limit in (("event", 64), ("delivery_id", 128)):
                            if field in req_doc:
                                raw_field = req_doc[field]
                                if (
                                    not isinstance(raw_field, str)
                                    or not 1 <= len(raw_field) <= limit
                                    or not raw_field.isprintable()
                                ):
                                    self._send_json(400, {"error": "invalid_repository_request"})
                                    return
                        event_arg = req_doc.get("event")
                        delivery_arg = req_doc.get("delivery_id")
                        try:
                            result = ping_fn(event=event_arg, delivery_id=delivery_arg)
                        except LocalWebhookUnsupported:
                            self._send_json(501, {"error": "webhook_ping_unsupported"})
                            return
                        self._send_json(
                            202,
                            {
                                "protocol": cap_protocol,
                                "namespace": cap_namespace,
                                "repository_key": cap_repo_key,
                                "target": target,
                                "result": result,
                            },
                        )
                        return
                    if operation == "refresh-hint":
                        if set(body) != {"protocol", "namespace", "repository_key", "request"}:
                            self._send_json(400, {"error": "invalid_repository_request"})
                            return
                        hint_fn = getattr(reader, "refresh_hint", None)
                        if not callable(hint_fn):
                            self._send_json(501, {"error": "refresh_hint_unsupported"})
                            return
                        req_doc = body["request"]
                        if set(req_doc) != {"number"}:
                            self._send_json(400, {"error": "invalid_repository_request"})
                            return
                        raw_num = req_doc["number"]
                        if type(raw_num) is not int or not 1 <= raw_num <= 2_147_483_647:
                            self._send_json(400, {"error": "invalid_repository_request"})
                            return
                        try:
                            result = hint_fn(number=raw_num)
                        except LocalRefreshHintUnsupported:
                            self._send_json(501, {"error": "refresh_hint_unsupported"})
                            return
                        self._send_json(
                            202,
                            {
                                "protocol": cap_protocol,
                                "namespace": cap_namespace,
                                "repository_key": cap_repo_key,
                                "target": target,
                                "result": result,
                            },
                        )
                        return
                    result = reader.request(operation, body["request"])
                    self._send_json(
                        200,
                        {
                            "protocol": cap_protocol,
                            "namespace": cap_namespace,
                            "repository_key": cap_repo_key,
                            "target": target,
                            "result": result,
                        },
                    )
                except ValueError as exc:
                    err_code = str(exc)
                    mapped = _STRUCTURED_PROTOCOL_ERRORS.get(err_code)
                    if mapped is not None:
                        self._send_json(mapped, {"error": err_code})
                    else:
                        self._send_json(503, {"error": "pr_master_read_unavailable"})
                except (OSError, TypeError, KeyError, AttributeError):
                    self._send_json(503, {"error": "pr_master_read_unavailable"})

        return Handler

    def serve_forever(self) -> None:
        self._httpd.serve_forever()

    def close(self) -> None:
        self._stopping.set()
        self._httpd.shutdown()
        self._httpd.server_close()
        if self._owns_webhook_relay and self._webhook_relay is not None:
            self._webhook_relay.close()


COMMAND = "serve-master"


def add_command(commands: Any) -> None:
    parser = commands.add_parser(
        COMMAND,
        help="Expose a local repository-cache Unix socket over read-only HTTP for master federation",
    )
    parser.add_argument("--socket", type=Path, required=True)
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--target", action="append", required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--auth-header", default=DEFAULT_AUTH_HEADER)
    auth = parser.add_mutually_exclusive_group()
    auth.add_argument("--capability-file", type=Path)
    auth.add_argument("--capability-command-arg", action="append", default=[])
    auth.add_argument("--allow-loopback-unauthenticated", action="store_true")
    wh = parser.add_mutually_exclusive_group()
    wh.add_argument("--webhook-secret-file", type=Path)
    wh.add_argument("--webhook-secret-command-arg", action="append", default=[])
    parser.add_argument(
        "--webhook-relay-config",
        type=Path,
        default=None,
        help="Optional absolute JSON/YAML file declaring per-target webhook-to-action relay rules",
    )
    parser.add_argument(
        "--subscriptions-state-root",
        type=Path,
        default=None,
        help="Optional absolute directory enabling /v1/subscriptions dynamic subscription persistence",
    )


@daemon_entrypoint(
    "agent-pull-requests-service", source=__file__, purpose="production",
)
def run_command(args: argparse.Namespace) -> int:
    capability: str | None = None
    require_capability = not args.allow_loopback_unauthenticated
    if args.capability_file is not None:
        capability = read_capability_file(args.capability_file)
    elif args.capability_command_arg:
        capability = read_capability_command(args.capability_command_arg)
    webhook_secret: str | None = None
    if args.webhook_secret_file is not None:
        webhook_secret = read_capability_file(args.webhook_secret_file)
    elif args.webhook_secret_command_arg:
        webhook_secret = read_capability_command(args.webhook_secret_command_arg)
    webhook_relay_config: WebhookRelayConfig | None = None
    if args.webhook_relay_config is not None:
        webhook_relay_config = load_webhook_relay_config(args.webhook_relay_config)
    config = HttpMasterConfig(
        namespace=args.namespace,
        targets=tuple(args.target),
        host=args.host,
        port=args.port,
        capability=capability,
        require_capability=require_capability,
        auth_header=args.auth_header,
        webhook_secret=webhook_secret,
        webhook_relay_config=webhook_relay_config,
        subscriptions_state_root=args.subscriptions_state_root,
    )
    server = HttpMasterServer(
        config,
        lambda target: LocalSocketReader(LocalClient(args.socket, args.namespace, target)),
    )

    def _shutdown(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.close, daemon=True).start()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)
    try:
        server.serve_forever()
    finally:
        server.close()
    return 0
