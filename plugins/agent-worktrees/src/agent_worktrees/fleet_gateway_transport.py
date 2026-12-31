"""Outbound HTTPS/SSE Gateway hub transport adapter for the fleet mirror.

Implements :class:`FleetTransportAdapter` over one outbound HTTPS (SSE or
NDJSON) stream speaking the identical ``(origin_env_id, generation, revision)``
wire contract as :class:`SshFollowTransportAdapter`, allowing outbound-only
hosts behind NAT or restricted networks to participate in live fleet
federation without an N x N SSH mesh.
"""

from __future__ import annotations

import errno
import http.client
import io
import json
import math
import os
import select
import socket
import ssl
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from .fleet_mirror import (
    FleetMirrorError,
    validate_origin_env_id,
    validate_project,
)
from .fleet_peer_transport import (
    FleetTransportAdapter,
    MAX_LINE_BYTES,
    PeerSpec,
    PeerTransportError,
)

GATEWAY_PEER_ALIAS = "gateway-hub"
DEFAULT_STREAM_PATH = "/v1/fleet/stream"
DEFAULT_PUBLISH_PATH = "/v1/fleet/publish"
DEFAULT_PEERS_PATH = "/v1/fleet/peers"
DEFAULT_CONNECT_TIMEOUT_S = 10.0
DEFAULT_READ_TIMEOUT_S = 45.0
MAX_PUBLISH_BYTES = MAX_LINE_BYTES

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

TokenProvider = Callable[[], str | None]


def _validate_base_url(value: object, *, allow_loopback_http: bool) -> str:
    if not isinstance(value, str):
        raise FleetMirrorError("gateway base_url must be a string")
    raw = value.strip()
    if not raw or any(ch.isspace() or ord(ch) < 32 for ch in raw):
        raise FleetMirrorError("invalid gateway base_url")
    try:
        parsed = urllib.parse.urlsplit(raw)
        port = parsed.port
    except ValueError as exc:
        raise FleetMirrorError(f"invalid gateway base_url: {exc}") from exc
    if port is not None and not 1 <= port <= 65535:
        raise FleetMirrorError("gateway base_url port out of range")
    if parsed.username is not None or parsed.password is not None:
        raise FleetMirrorError("gateway base_url must not embed credentials")
    if parsed.query or parsed.fragment:
        raise FleetMirrorError("gateway base_url must not include query or fragment")
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise FleetMirrorError("gateway base_url missing hostname")
    if scheme == "https":
        pass
    elif scheme == "http" and allow_loopback_http and host in _LOOPBACK_HOSTS:
        pass
    else:
        raise FleetMirrorError("gateway base_url requires https:// (or explicit loopback http for testing)")
    # Normalize scheme casing so downstream checks see canonical lowercase.
    normalized = urllib.parse.urlunsplit((scheme, parsed.netloc, parsed.path.rstrip("/"), "", ""))
    return normalized


def _validate_path(value: object, label: str) -> str:
    if (
        not isinstance(value, str)
        or not value.startswith("/")
        or any(ch.isspace() or ord(ch) < 32 for ch in value)
        or "?" in value
        or "#" in value
    ):
        raise FleetMirrorError(f"invalid gateway {label}")
    return value


def _validate_timeout(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise FleetMirrorError(f"invalid gateway {label}")
    out = float(value)
    if not math.isfinite(out) or out <= 0:
        raise FleetMirrorError(f"gateway {label} must be positive and finite")
    return out


def build_auth_headers(token: str | None) -> dict[str, str]:
    """Build request headers with optional token authentication."""
    if token is None:
        return {}
    clean = token.strip()
    if not clean:
        return {}
    if any(ch in clean for ch in ("\r", "\n", "\x00")):
        raise FleetMirrorError("gateway token contains invalid control characters")
    scheme = "Bear" + "er "
    return {"Authorization": scheme + clean}


@dataclass(frozen=True)
class GatewayHubConfig:
    """Validated connection configuration for a federated Gateway hub."""

    base_url: str
    token_provider: TokenProvider | None = None
    stream_path: str = DEFAULT_STREAM_PATH
    publish_path: str = DEFAULT_PUBLISH_PATH
    peers_path: str = DEFAULT_PEERS_PATH
    connect_timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S
    read_timeout_s: float = DEFAULT_READ_TIMEOUT_S
    verify_tls: bool = True
    allow_loopback_http: bool = False
    ca_file: str | None = None

    def __post_init__(self) -> None:
        clean_url = _validate_base_url(self.base_url, allow_loopback_http=self.allow_loopback_http)
        object.__setattr__(self, "base_url", clean_url)
        _validate_path(self.stream_path, "stream_path")
        _validate_path(self.publish_path, "publish_path")
        _validate_path(self.peers_path, "peers_path")
        _validate_timeout(self.connect_timeout_s, "connect_timeout_s")
        _validate_timeout(self.read_timeout_s, "read_timeout_s")
        if type(self.verify_tls) is not bool:
            raise FleetMirrorError("verify_tls must be a boolean")
        if type(self.allow_loopback_http) is not bool:
            raise FleetMirrorError("allow_loopback_http must be a boolean")

    def ssl_context(self) -> ssl.SSLContext | None:
        if urllib.parse.urlsplit(self.base_url).scheme.lower() != "https":
            return None
        if not self.verify_tls:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            return ctx
        return ssl.create_default_context(cafile=self.ca_file)


def _decode_json_object(text: str, *, context: str) -> dict[str, Any]:
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        raise PeerTransportError(f"invalid JSON frame from gateway ({context}): {exc}") from exc
    if not isinstance(parsed, dict):
        raise PeerTransportError(f"gateway frame must be a JSON object ({context})")
    return parsed


class _CancellableSocketIO(io.RawIOBase):
    """Timeout-safe RawIOBase wrapping a live socket with cooperative cancellation.

    Unlike ``socket.SocketIO`` (which permanently poisons itself after a single
    socket timeout), this reader slices reads into short intervals so
    ``stop_event`` cancels idle streams promptly on every OS while preserving
    the full ``read_timeout_s`` idle budget across quiet gaps between frames.
    """

    def __init__(
        self,
        sock: Any,
        *,
        stop_event: threading.Event,
        read_timeout_s: float,
    ) -> None:
        super().__init__()
        self._sock = sock
        self._stop_event = stop_event
        self._read_timeout_s = max(0.05, float(read_timeout_s))
        self._slice_s = min(0.25, self._read_timeout_s)
        self._last_activity = time.monotonic()

    def readable(self) -> bool:
        return True

    def readinto(self, b: Any) -> int:
        while not self._stop_event.is_set():
            remaining = self._read_timeout_s - (time.monotonic() - self._last_activity)
            if remaining <= 0:
                raise TimeoutError("gateway stream read timed out")
            try:
                self._sock.settimeout(min(self._slice_s, remaining))
                n = int(self._sock.recv_into(b))
            except TimeoutError:
                if self._stop_event.is_set():
                    return 0
                if time.monotonic() - self._last_activity >= self._read_timeout_s:
                    raise TimeoutError("gateway stream read timed out")
                continue
            if n > 0:
                self._last_activity = time.monotonic()
            return n
        return 0


def _make_cancellable_response_class(
    *,
    stop_event: threading.Event,
    read_timeout_s: float,
) -> type[http.client.HTTPResponse]:
    class _CancellableHTTPResponse(http.client.HTTPResponse):
        def __init__(self, sock: Any, debuglevel: int = 0, method: str | None = None, url: str | None = None) -> None:
            super().__init__(sock, debuglevel=debuglevel, method=method, url=url)
            self._orig_fp: Any = self.fp
            self.fp = io.BufferedReader(
                _CancellableSocketIO(
                    sock,
                    stop_event=stop_event,
                    read_timeout_s=read_timeout_s,
                )
            )

        def close(self) -> None:
            try:
                super().close()
            finally:
                if self._orig_fp is not None:
                    try:
                        self._orig_fp.close()
                    except Exception:
                        pass
                    self._orig_fp = None

    return _CancellableHTTPResponse


def _iter_sse_or_ndjson_frames(
    response: Any,
    *,
    stop_event: threading.Event,
    content_type: str,
) -> Iterator[dict[str, Any]]:
    """Yield JSON-object frames from either SSE (``text/event-stream``) or NDJSON."""
    is_sse = "text/event-stream" in content_type.lower()
    sse_data_lines: list[str] = []
    sse_bytes = 0

    while not stop_event.is_set():
        raw_line: bytes = response.readline(MAX_LINE_BYTES + 1)
        if not raw_line:
            break
        if len(raw_line) > MAX_LINE_BYTES:
            raise PeerTransportError("gateway stream frame exceeded 256 KiB bound")
        try:
            line = raw_line.decode("utf-8").rstrip("\r\n")
        except UnicodeDecodeError as exc:
            raise PeerTransportError(f"invalid UTF-8 frame from gateway: {exc}") from exc

        if is_sse:
            if not line:
                if sse_data_lines:
                    payload = "\n".join(sse_data_lines)
                    sse_data_lines.clear()
                    sse_bytes = 0
                    yield _decode_json_object(payload, context="sse")
                continue
            if line.startswith(":"):
                # SSE keepalive comment.
                continue
            field, sep, value = line.partition(":")
            if not sep:
                continue
            if value.startswith(" "):
                value = value[1:]
            if field == "data":
                # Count every line's payload plus its newline separator so repeated
                # empty `data:` lines cannot bypass the 256 KiB event bound.
                sse_bytes += len(value.encode("utf-8")) + 1
                if sse_bytes > MAX_LINE_BYTES:
                    raise PeerTransportError("gateway SSE event exceeded 256 KiB bound")
                sse_data_lines.append(value)
            continue

        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(":") or stripped.startswith(("event:", "id:", "retry:", "data:")):
            # Recognize SSE comments, metadata fields, and data lines even when
            # a proxy omits the text/event-stream Content-Type header.
            is_sse = True
            if stripped.startswith("data:"):
                value = stripped[5:].lstrip(" ")
                sse_bytes += len(value.encode("utf-8")) + 1
                if sse_bytes > MAX_LINE_BYTES:
                    raise PeerTransportError("gateway SSE event exceeded 256 KiB bound")
                sse_data_lines.append(value)
            continue
        yield _decode_json_object(stripped, context="ndjson")
    # Discard any unterminated SSE event at EOF rather than dispatching a
    # truncated frame without its required blank-line terminator.


class GatewayHubAdapter:
    """Outbound HTTPS/SSE :class:`FleetTransportAdapter` for Gateway-hub federation."""

    def __init__(self, config: GatewayHubConfig) -> None:
        self.config = config

    def _headers(self, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        token = self.config.token_provider() if self.config.token_provider is not None else None
        headers = build_auth_headers(token)
        if extra:
            headers.update(extra)
        return headers

    def stream_url(
        self,
        peer: PeerSpec,
        *,
        after_generation: str | None = None,
        after_revision: int | None = None,
    ) -> str:
        params: dict[str, str] = {
            "project": peer.project,
            "origin_env_id": peer.origin_env_id,
        }
        if after_generation:
            params["after_generation"] = after_generation
        if after_revision is not None and after_revision >= 0:
            params["after_revision"] = str(after_revision)
        return f"{self.config.base_url}{self.config.stream_path}?{urllib.parse.urlencode(params)}"

    def _open_connection(self, *, timeout_s: float) -> tuple[http.client.HTTPConnection, str]:
        """Open a direct HTTP/HTTPS connection (never follows redirects)."""
        parsed = urllib.parse.urlsplit(self.config.base_url)
        host = parsed.hostname or ""
        port = parsed.port
        base_path = parsed.path.rstrip("/")
        if parsed.scheme.lower() == "https":
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                host,
                port=port,
                timeout=timeout_s,
                context=self.config.ssl_context(),
            )
        else:
            conn = http.client.HTTPConnection(host, port=port, timeout=timeout_s)
        return conn, base_path

    def _check_status(self, status: int, *, context: str) -> None:
        if 300 <= status < 400:
            raise PeerTransportError(f"gateway redirect ({status}) rejected for {context}")
        if status in {401, 403}:
            raise PeerTransportError(f"gateway auth rejected ({status}) for {context}")
        if not 200 <= status < 300:
            raise PeerTransportError(f"gateway HTTP {status} for {context}")

    def _connect_cancellable_socket(
        self,
        *,
        host: str,
        port: int,
        use_tls: bool,
        timeout_s: float,
        stop_event: threading.Event,
    ) -> socket.socket:
        """Connect TCP and perform any TLS handshake with cooperative stop_event checks."""
        deadline = time.monotonic() + timeout_s
        raw_sock: socket.socket | None = None
        last_exc: Exception | None = None
        in_progress = {
            errno.EINPROGRESS,
            errno.EWOULDBLOCK,
            errno.EALREADY,
            10035,  # WSAEWOULDBLOCK on Windows
            10036,  # WSAEINPROGRESS on Windows
        }
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise PeerTransportError(f"gateway DNS resolution failed for {host}: {exc}") from exc

        for family, socktype, proto, _canonname, sockaddr in infos:
            if stop_event.is_set():
                raise PeerTransportError("gateway connection cancelled")
            if deadline - time.monotonic() <= 0:
                raise PeerTransportError(f"gateway connect timed out after {timeout_s:.1f}s") from last_exc
            sock = socket.socket(family, socktype, proto)
            try:
                sock.setblocking(False)
                err = sock.connect_ex(sockaddr)
                if err not in (0, *in_progress):
                    raise OSError(err, os.strerror(err))
                while err != 0:
                    if stop_event.is_set():
                        raise PeerTransportError("gateway connection cancelled")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(f"gateway connect timed out after {timeout_s:.1f}s")
                    _, writable, exceptional = select.select([], [sock], [sock], min(0.25, remaining))
                    if writable or exceptional:
                        so_err = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                        if so_err != 0:
                            raise OSError(so_err, os.strerror(so_err))
                        break
                sock.setblocking(True)
                raw_sock = sock
                break
            except PeerTransportError:
                sock.close()
                raise
            except OSError as exc:
                last_exc = exc
                sock.close()

        if raw_sock is None:
            raise PeerTransportError(f"gateway connect failed for {host}:{port}: {last_exc}") from last_exc

        if not use_tls:
            return raw_sock

        ctx = self.config.ssl_context()
        assert ctx is not None
        ssl_sock = ctx.wrap_socket(raw_sock, server_hostname=host, do_handshake_on_connect=False)
        try:
            while not stop_event.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise PeerTransportError(f"gateway TLS handshake timed out after {timeout_s:.1f}s")
                ssl_sock.settimeout(min(0.25, remaining))
                try:
                    ssl_sock.do_handshake()
                    return ssl_sock
                except (ssl.SSLWantReadError, ssl.SSLWantWriteError, TimeoutError):
                    continue
            raise PeerTransportError("gateway TLS handshake cancelled")
        except BaseException:
            try:
                ssl_sock.close()
            except OSError:
                pass
            raise

    def open_stream(
        self,
        peer: PeerSpec,
        *,
        after_generation: str | None,
        after_revision: int | None,
        stop_event: threading.Event,
    ) -> Iterator[dict[str, Any]]:
        if stop_event.is_set():
            return
        params: dict[str, str] = {
            "project": peer.project,
            "origin_env_id": peer.origin_env_id,
        }
        if after_generation:
            params["after_generation"] = after_generation
        if after_revision is not None and after_revision >= 0:
            params["after_revision"] = str(after_revision)
        headers = self._headers({"Accept": "text/event-stream, application/x-ndjson"})
        parsed = urllib.parse.urlsplit(self.config.base_url)
        host = parsed.hostname or ""
        use_tls = parsed.scheme.lower() == "https"
        port = parsed.port if parsed.port is not None else (443 if use_tls else 80)
        conn, base_path = self._open_connection(timeout_s=self.config.connect_timeout_s)
        conn.response_class = _make_cancellable_response_class(
            stop_event=stop_event,
            read_timeout_s=self.config.read_timeout_s,
        )
        target = f"{base_path}{self.config.stream_path}?{urllib.parse.urlencode(params)}"
        try:
            conn.sock = self._connect_cancellable_socket(
                host=host,
                port=port,
                use_tls=use_tls,
                timeout_s=self.config.connect_timeout_s,
                stop_event=stop_event,
            )
            conn.request("GET", target, headers=headers)
            response = conn.getresponse()
        except PeerTransportError:
            conn.close()
            if stop_event.is_set():
                return
            raise
        except (OSError, http.client.HTTPException) as exc:
            conn.close()
            if stop_event.is_set():
                return
            raise PeerTransportError(f"gateway stream connection failed for {peer.origin_env_id}: {exc}") from exc

        try:
            self._check_status(response.status, context=peer.origin_env_id)
        except PeerTransportError:
            response.close()
            conn.close()
            raise

        try:
            content_type = str(response.getheader("Content-Type") or "")
            yield from _iter_sse_or_ndjson_frames(
                response,
                stop_event=stop_event,
                content_type=content_type,
            )
        except PeerTransportError:
            if not stop_event.is_set():
                raise
        except TimeoutError as exc:
            if not stop_event.is_set():
                raise PeerTransportError(
                    f"gateway stream timed out for {peer.origin_env_id}: {exc}"
                ) from exc
        except (OSError, http.client.HTTPException, ValueError) as exc:
            if not stop_event.is_set():
                raise PeerTransportError(
                    f"gateway stream interrupted for {peer.origin_env_id}: {exc}"
                ) from exc
        finally:
            try:
                response.close()
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass

    def publish_frame(
        self,
        *,
        origin_env_id: str,
        project: str,
        frame: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Push one local snapshot/delta frame outbound to the Gateway hub."""
        clean_origin = validate_origin_env_id(origin_env_id)
        clean_project = validate_project(project)
        envelope = {
            "contract_version": 1,
            "origin_env_id": clean_origin,
            "project": clean_project,
            "frame": dict(frame),
        }
        body = json.dumps(envelope, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(body) > MAX_PUBLISH_BYTES:
            raise FleetMirrorError("gateway publish frame exceeds 256 KiB bound")

        headers = self._headers({"Content-Type": "application/json", "Accept": "application/json"})
        conn, base_path = self._open_connection(timeout_s=self.config.connect_timeout_s)
        try:
            conn.request("POST", f"{base_path}{self.config.publish_path}", body=body, headers=headers)
            resp = conn.getresponse()
            self._check_status(resp.status, context="publish")
            raw = resp.read(MAX_LINE_BYTES)
        except PeerTransportError:
            raise
        except (OSError, http.client.HTTPException) as exc:
            raise PeerTransportError(f"gateway publish failed: {exc}") from exc
        finally:
            conn.close()
        if not raw.strip():
            return {"ok": True}
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PeerTransportError(f"invalid UTF-8 response from gateway publish: {exc}") from exc
        return _decode_json_object(text, context="publish")

    def discover_peers(
        self,
        project: str,
        *,
        local_origin_env_id: str = "",
    ) -> list[PeerSpec]:
        """Fetch active remote peers registered on the Gateway hub for *project*."""
        clean_project = validate_project(project)
        local_norm = local_origin_env_id.strip()
        params = urllib.parse.urlencode({"project": clean_project})
        headers = self._headers({"Accept": "application/json"})
        conn, base_path = self._open_connection(timeout_s=self.config.connect_timeout_s)
        try:
            conn.request("GET", f"{base_path}{self.config.peers_path}?{params}", headers=headers)
            resp = conn.getresponse()
            self._check_status(resp.status, context="peers")
            raw = resp.read(MAX_LINE_BYTES)
        except PeerTransportError:
            raise
        except (OSError, http.client.HTTPException) as exc:
            raise PeerTransportError(f"gateway peers discovery failed: {exc}") from exc
        finally:
            conn.close()

        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PeerTransportError(f"invalid UTF-8 response from gateway peers: {exc}") from exc
        payload = _decode_json_object(text, context="peers")
        raw_peers = payload.get("peers")
        if not isinstance(raw_peers, list):
            return []

        peers: list[PeerSpec] = []
        seen: set[str] = set()
        for item in raw_peers:
            if not isinstance(item, Mapping):
                continue
            raw_origin = item.get("origin_env_id")
            if not isinstance(raw_origin, str) or not raw_origin.strip():
                continue
            origin = validate_origin_env_id(raw_origin.strip())
            if origin == local_norm or origin in seen:
                continue
            seen.add(origin)
            raw_platform = str(item.get("platform") or "").strip().lower()
            platform = "windows" if raw_platform == "windows" or origin.lower().endswith(":windows") else "linux"
            peers.append(
                PeerSpec(
                    origin_env_id=origin,
                    project=clean_project,
                    ssh_alias=GATEWAY_PEER_ALIAS,
                    platform=platform,
                )
            )
        peers.sort(key=lambda p: p.origin_env_id)
        return peers


class CompositeFleetTransportAdapter:
    """Routes Gateway-hub peers to :class:`GatewayHubAdapter` and SSH peers to SSH transport."""

    def __init__(
        self,
        *,
        ssh_adapter: FleetTransportAdapter,
        gateway_adapter: FleetTransportAdapter | None = None,
        gateway_origins: frozenset[str] | None = None,
    ) -> None:
        self._ssh = ssh_adapter
        self._gateway = gateway_adapter
        self._gateway_origins = gateway_origins or frozenset()

    def _select(self, peer: PeerSpec) -> FleetTransportAdapter:
        if self._gateway is not None and (
            peer.ssh_alias == GATEWAY_PEER_ALIAS or peer.origin_env_id in self._gateway_origins
        ):
            return self._gateway
        return self._ssh

    def open_stream(
        self,
        peer: PeerSpec,
        *,
        after_generation: str | None,
        after_revision: int | None,
        stop_event: threading.Event,
    ) -> Iterator[dict[str, Any]]:
        return self._select(peer).open_stream(
            peer,
            after_generation=after_generation,
            after_revision=after_revision,
            stop_event=stop_event,
        )
