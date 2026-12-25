"""Bounded acquisition of exact selected wheels; never a resolver or approval."""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
from html.parser import HTMLParser
import http.client
import json
import os
from pathlib import Path
import re
import socket
import ssl
import subprocess
import sys
import threading
import time as time
from types import ModuleType
from typing import Any, BinaryIO, cast
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import HTTPSHandler, HTTPRedirectHandler, ProxyHandler, Request, build_opener

from installer_wheel_inputs import WheelError as WheelError, _check_deadline
from installer_wheel_snapshot import WheelInstallInputs, WheelSnapshot as WheelSnapshot, retain_wheel_inputs as _retain_wheel_inputs
import installer_wheel_inputs as _inspection
import installer_wheel_snapshot as _snapshots
import installer_feed_policy as _feed_policy


DELIVERY_POLICY = "configured-feed-delegation-v1"
_TRANSIENT_HTTP_STATUSES = frozenset({429, 500, 502, 503, 504})
_MAX_HTTP_RETRIES = 2
_MAX_RETRY_WAIT_S = 5.0
_PER_ADDRESS_CONNECT_TIMEOUT_S = 5.0
_Record = dict[str, Any]
retain_wheel_inputs = cast(Callable[..., Any], _retain_wheel_inputs)


def _http_error_message(status: object) -> str:
    if type(status) is int and 100 <= status <= 599:
        return f"wheel feed request failed (HTTP {status})"
    return "wheel feed request failed"


def _retry_wait_seconds(retry_after: str | None, attempt: int, deadline: float) -> float | None:
    """Return bounded retry delay in seconds, or ``None`` if retrying would violate bounds."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    if retry_after is not None:
        raw = retry_after.strip()
        if raw.isascii() and raw.isdecimal():
            delay = float(raw)
        else:
            try:
                target = parsedate_to_datetime(raw)
                if target.tzinfo is None:
                    target = target.replace(tzinfo=timezone.utc)
                delay = (target - datetime.now(timezone.utc)).total_seconds()
            except (TypeError, ValueError, OverflowError):
                delay = 0.25 * (2 ** attempt)
        if delay > _MAX_RETRY_WAIT_S or delay >= remaining:
            return None
        return max(0.0, delay)
    delay = min(0.25 * (2 ** attempt), _MAX_RETRY_WAIT_S)
    return delay if delay < remaining else None


class AcquisitionUnavailable(WheelError):
    """The permitted acquisition path is unavailable, not an integrity refusal."""


@dataclass(frozen=True)
class AcquisitionLimits:
    max_packages: int
    max_requests: int
    max_redirects: int
    max_candidates_per_project: int
    max_index_bytes: int
    max_total_metadata_bytes: int
    max_wheel_bytes: int
    max_closure_bytes: int
    max_temporary_bytes: int
    max_workers: int = 8

    def verify(self) -> None:
        if any(type(value) is not int or value <= 0 for value in vars(self).values()):
            raise WheelError("wheel acquisition needs explicit positive finite limits")
        if self.max_workers > 8:
            raise WheelError("wheel acquisition concurrency exceeds eight workers")


@dataclass(frozen=True)
class WheelFeed:
    """Captured transport inputs; the installation owner establishes their trust."""

    identity: str
    index_url: str = field(repr=False)
    headers: tuple[tuple[str, str], ...] = field(default=(), repr=False)


@dataclass(frozen=True)
class AcquiredWheels:
    snapshot: WheelSnapshot
    evidence_json: bytes

    def evidence(self) -> _Record:
        return cast(_Record, json.loads(self.evidence_json))

    def construction_inputs(self, inputs: WheelInstallInputs) -> WheelInstallInputs:
        """Bind acquired facts into the existing receipt, never grant approval."""
        if not isinstance(inputs, WheelInstallInputs) or inputs.snapshot is not self.snapshot:
            raise WheelError("acquired construction inputs must share exact retained custody")
        canonical = self.evidence_json.decode("ascii")
        if inputs.acquisition_json is not None and inputs.acquisition_json != canonical:
            raise WheelError("wheel construction is already bound to another acquisition")
        result = replace(inputs, acquisition_json=canonical)
        result.verify()
        return result


@dataclass(frozen=True)
class AdmittedRetainedWheels:
    snapshot: WheelSnapshot
    evidence_json: bytes

    def evidence(self) -> _Record:
        return cast(_Record, json.loads(self.evidence_json))


def _url(value: str) -> tuple[str, str]:
    try:
        if (
            not isinstance(value, str) or not value.isascii() or len(value) > 16_384
            or "\\" in value
            or any(character.isspace() or ord(character) < 32 for character in value)
        ):
            raise ValueError
        parsed = urlsplit(value)
        if (
            parsed.scheme != "https" or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.port == 0
        ):
            raise ValueError
        host = parsed.hostname.lower()
        if ":" in host:
            host = "[" + host + "]"
        elif not all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
            for label in host.split(".")
        ):
            raise ValueError
        origin = "https://" + host
        if parsed.port is not None and parsed.port != 443:
            origin += ":" + str(parsed.port)
        return urlunsplit(("https", origin[8:], parsed.path or "/", parsed.query, "")), origin
    except (TypeError, ValueError):
        raise WheelError("wheel acquisition requires an ordinary HTTPS location") from None


def _name(value: object) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,255}", value) is None:
        raise WheelError("wheel acquisition needs an exact distribution identity")
    return re.sub(r"[-_.]+", "-", value).lower()


def _unique(pairs: list[tuple[str, Any]]) -> _Record:
    result: _Record = {}
    for key, value in pairs:
        if key in result:
            raise WheelError("wheel index contains duplicate JSON properties")
        result[key] = value
    return result


class _Links(HTMLParser):
    def __init__(self, limit: int) -> None:
        super().__init__(convert_charrefs=True)
        self.limit = limit
        self.links: list[_Record] = []
        self.current: tuple[dict[str, str | None], list[str]] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "a":
            return
        if self.current is not None or len(self.links) >= self.limit:
            raise WheelError("wheel index exceeds its candidate budget or has nested links")
        if len({name for name, _ in attrs}) != len(attrs):
            raise WheelError("wheel index has ambiguous link attributes")
        self.current = (dict(attrs), [])

    def handle_data(self, data: str) -> None:
        if self.current is not None:
            self.current[1].append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self.current is not None:
            attrs, text = self.current
            self.links.append({
                "filename": "".join(text).strip(), "url": attrs.get("href"),
                "hashes": {}, "yanked": "data-yanked" in attrs,
                "upload-time": attrs.get("data-upload-time"),
                "requires-python": attrs.get("data-requires-python"),
                "withdrawn": "data-withdrawn" in attrs,
            })
            self.current = None


def _entries(content: bytes, media: str, name: str, limit: int) -> list[_Record]:
    try:
        text = content.decode("utf-8")
        if media in ("application/vnd.pypi.simple.v1+json", "application/json"):
            document = json.loads(text, object_pairs_hook=_unique)
            if (
                not isinstance(document, dict) or _name(document.get("name")) != name
                or not isinstance(document.get("files"), list)
                or not isinstance(document.get("meta"), dict)
                or document["meta"].get("api-version") not in ("1.0", "1.1", "1.2", "1.3", "1.4")
            ):
                raise WheelError("unsupported wheel index document")
            entries = document["files"]
        elif media in ("text/html", "application/vnd.pypi.simple.v1+html"):
            parser = _Links(limit)
            parser.feed(text)
            parser.close()
            if parser.current is not None:
                raise WheelError("wheel index contains an incomplete link")
            entries = parser.links
        else:
            raise WheelError("unsupported wheel index content type")
        if len(entries) > limit:
            raise WheelError(f"wheel index candidate budget exceeded for {name}: {len(entries)} > {limit}")
        if any(not isinstance(item, dict) for item in entries):
            raise WheelError(f"wheel index has invalid entries for {name}")
        return cast(list[_Record], entries)
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        raise WheelError("wheel index is malformed") from None


def _selected(
    entries: list[_Record], expected: _Record, base: str, cutoff: datetime,
) -> tuple[str, str, str | None]:
    selected = [item for item in entries if item.get("filename") == expected["filename"]]
    if not selected:
        raise AcquisitionUnavailable("selected exact wheel is not listed by its feed")
    if len(selected) != 1:
        raise WheelError("wheel index has ambiguous selected-file entries")
    item = selected[0]
    yanked, withdrawn = item.get("yanked", False), item.get("withdrawn", False)
    if not isinstance(yanked, (bool, str)) or type(withdrawn) is not bool:
        raise WheelError("selected wheel has malformed file admission evidence")
    if yanked is not False or withdrawn:
        raise AcquisitionUnavailable("selected exact wheel is refused by its feed")
    location = item.get("url")
    hashes = item.get("hashes", {})
    if not isinstance(location, str) or not location or not isinstance(hashes, dict):
        raise WheelError("selected wheel index entry is malformed")
    fragment = urlsplit(location).fragment
    fragment_digest = fragment.removeprefix("sha256=") if fragment.startswith("sha256=") else None
    digest = hashes.get("sha256", fragment_digest)
    if (
        not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None
        or "sha256:" + digest != expected["sha256"]
        or (fragment_digest is not None and fragment_digest != digest)
    ):
        raise WheelError("selected wheel index digest differs from the exact lock")
    try:
        uploaded = item.get("upload-time")
        if not isinstance(uploaded, str):
            raise ValueError
        timestamp = datetime.fromisoformat(uploaded.replace("Z", "+00:00"))
        if timestamp.tzinfo is None:
            raise ValueError
    except ValueError:
        raise WheelError("selected wheel lacks an unambiguous upload time") from None
    if timestamp > cutoff:
        raise AcquisitionUnavailable("selected exact wheel does not satisfy seasoning")
    hint = item.get("requires-python")
    if hint not in (None, ""):
        if not isinstance(hint, str) or hint != hint.strip() or len(hint) > 4096:
            raise WheelError("selected wheel index Python hint is malformed")
        if "requires_python" in expected and hint != expected["requires_python"]:
            raise WheelError("selected wheel index Python hint differs from its profile")
    return urljoin(base, location), timestamp.astimezone(timezone.utc).isoformat(), hint


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(
        self, request: Request, fp: Any, code: int, msg: str, headers: Any, newurl: str,
    ) -> None:
        return None


class _Budget:
    def __init__(self, limits: AcquisitionLimits, deadline: float, control_bytes: int = 0) -> None:
        self.deadline = deadline
        self.maximums = {
            "requests": limits.max_requests, "redirects": limits.max_redirects,
            "metadata_bytes": limits.max_total_metadata_bytes,
            "wheel_bytes": min(limits.max_closure_bytes, limits.max_temporary_bytes - control_bytes),
        }
        self.counts = dict.fromkeys(self.maximums, 0)
        self.lock = threading.Lock()
        self.failed = threading.Event()
        self.failure: BaseException | None = None

    def check(self) -> None:
        _check_deadline(self.deadline)
        if self.failed.is_set():
            raise WheelError("wheel acquisition cancelled after a transfer failure")

    def current(self, kind: str) -> int:
        with self.lock:
            return self.counts[kind]

    def reserve(self, kind: str, amount: int) -> None:
        with self.lock:
            self.check()
            if self.counts[kind] + amount > self.maximums[kind]:
                label = {"requests": "request", "redirects": "redirect"}.get(kind, "byte")
                raise WheelError(f"wheel acquisition {label} budget exceeded")
            self.counts[kind] += amount

    def fail(self, error: BaseException) -> None:
        with self.lock:
            if self.failure is None:
                self.failure = error
            self.failed.set()


def _interleave_addrinfo(entries: Sequence[Any]) -> list[Any]:
    groups: dict[int, list[Any]] = {}
    for entry in entries:
        groups.setdefault(int(entry[0]), []).append(entry)
    buckets = list(groups.values())
    result: list[Any] = []
    while any(buckets):
        result.extend(bucket.pop(0) for bucket in buckets if bucket)
    return result


class _BoundedConnectHTTPSConnection(http.client.HTTPSConnection):
    def connect(self) -> None:
        total = float(self.timeout) if isinstance(self.timeout, (int, float)) else None
        deadline = time.monotonic() + total if total is not None else None
        addrs = _interleave_addrinfo(socket.getaddrinfo(self.host, self.port, 0, socket.SOCK_STREAM))
        if not addrs:
            raise OSError("getaddrinfo returns an empty list")
        last_error: OSError | None = None
        sock: socket.socket | None = None
        for af, socktype, proto, _canon, sa in addrs:
            remaining = (deadline - time.monotonic()) if deadline is not None else None
            if remaining is not None and remaining <= 0:
                last_error = TimeoutError("timed out")
                break
            per_addr = min(_PER_ADDRESS_CONNECT_TIMEOUT_S, remaining) if (len(addrs) > 1 and remaining is not None) else (_PER_ADDRESS_CONNECT_TIMEOUT_S if len(addrs) > 1 else remaining)
            candidate: socket.socket | None = None
            try:
                candidate = socket.socket(af, socktype, proto)
                if per_addr is not None:
                    candidate.settimeout(per_addr)
                if (src_addr := getattr(self, "source_address", None)):
                    candidate.bind(src_addr)
                candidate.connect(sa)
                sock = candidate
                break
            except OSError as error:
                last_error = error
                if candidate is not None:
                    candidate.close()
        if sock is None:
            raise last_error or OSError("connection failed")
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                sock.close()
                raise TimeoutError("timed out")
            sock.settimeout(remaining)
        self.sock = sock
        tunnel_host = cast(str | None, getattr(self, "_tunnel_host", None))
        if tunnel_host:
            cast(Callable[[], None], getattr(self, "_tunnel"))()
        self.sock = cast(ssl.SSLContext, getattr(self, "_context")).wrap_socket(
            self.sock, server_hostname=tunnel_host or self.host,
        )


class _BoundedConnectHTTPSHandler(HTTPSHandler):
    def https_open(self, req: Request) -> Any:
        return self.do_open(_BoundedConnectHTTPSConnection, req, context=getattr(self, "_context"))


class _Client:
    def __init__(
        self, limits: AcquisitionLimits, deadline: float, context: ssl.SSLContext,
        proxies: dict[str, str], budget: _Budget | None = None,
    ) -> None:
        self.limits, self.deadline = limits, deadline
        self.budget = budget or _Budget(limits, deadline)
        self.opener = build_opener(ProxyHandler(proxies), _BoundedConnectHTTPSHandler(context=context), _NoRedirect())

    @property
    def requests(self) -> int:
        return self.budget.current("requests")

    @property
    def redirects(self) -> int:
        return self.budget.current("redirects")

    @property
    def metadata_bytes(self) -> int:
        return self.budget.current("metadata_bytes")

    @property
    def wheel_bytes(self) -> int:
        return self.budget.current("wheel_bytes")

    def request(
        self, location: str, feed: WheelFeed, origins: set[str] | None, accept: str, *,
        index: bool = False,
    ) -> tuple[Any, str, list[str]]:
        chain = []
        resets = 0
        http_retries = 0
        while True:
            self.budget.check()
            location, origin = _url(location)
            if (
                index and _feed_policy._is_public_pypi_url(location)
                and origin != _url(feed.index_url)[1]
            ):
                raise WheelError("wheel feed cannot substitute a public package index")
            if origins is not None and origin not in origins:
                raise WheelError(f"wheel acquisition location is outside selected source trust: {origin}")
            self.budget.reserve("requests", 1)
            headers = {"Accept": accept, "Accept-Encoding": "identity"}
            if origin == _url(feed.index_url)[1]:
                headers.update(feed.headers)
            request = Request(location, headers=headers, method="GET")
            chain.append(hashlib.sha256(origin.encode("ascii")).hexdigest())
            try:
                response = self.opener.open(request, timeout=self.deadline - time.monotonic())
                try:
                    _check_deadline(self.deadline)
                except BaseException:
                    response.close()
                    raise
                return response, location, chain
            except HTTPError as error:
                retry_delay: float | None = None
                try:
                    status = error.code
                    if status not in (301, 302, 303, 307, 308):
                        if status == 404:
                            raise AcquisitionUnavailable("selected feed input is unavailable") from None
                        if status in _TRANSIENT_HTTP_STATUSES and http_retries < _MAX_HTTP_RETRIES:
                            retry_after = error.headers.get("Retry-After") if error.headers else None
                            retry_delay = _retry_wait_seconds(retry_after, http_retries, self.deadline)
                        if retry_delay is None:
                            raise WheelError(_http_error_message(status)) from None
                    else:
                        self.budget.reserve("redirects", 1)
                        redirect = error.headers.get("Location")
                        if not redirect:
                            raise WheelError("wheel feed redirect has no location") from None
                        location = urljoin(location, redirect)
                        resets = 0
                finally:
                    error.close()
                if retry_delay is not None:
                    self.budget.check()
                    if retry_delay > 0:
                        time.sleep(retry_delay)
                    self.budget.check()
                    http_retries += 1
                    chain.pop()
                    continue
            except (OSError, URLError, ValueError) as error:
                reason = error.reason if isinstance(error, URLError) else error
                if isinstance(reason, ConnectionResetError) and resets == 0:
                    resets = 1
                    chain.pop()
                    continue
                raise WheelError("wheel feed request failed or timed out") from None

    def read(
        self, response: Any, limit: int, *, output: BinaryIO | None = None,
    ) -> tuple[bytes, str, int]:
        self.budget.check()
        if (
            len(response.headers.get_all("Content-Length", [])) > 1
            or len(response.headers.get_all("Content-Encoding", [])) > 1
            or len(response.headers.get_all("Content-Type", [])) > 1
        ):
            raise WheelError("wheel acquisition response headers are ambiguous")
        encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
        if encoding != "identity":
            raise WheelError("wheel acquisition refuses encoded response bodies")
        length = response.headers.get("Content-Length")
        if length is not None and (not length.isdecimal() or int(length) > limit):
            raise WheelError("wheel acquisition response exceeds its byte budget")
        size, chunks, digest = 0, [], hashlib.sha256()
        while True:
            self.budget.check()
            if length is not None and size == int(length):
                break
            try:
                response.fp.raw._sock.settimeout(self.deadline - time.monotonic())
                chunk = response.read1(min(1 << 16, limit - size + 1))
            except (OSError, ValueError, AttributeError):
                raise WheelError("wheel feed body read failed or timed out") from None
            _check_deadline(self.deadline)
            if not chunk:
                break
            size += len(chunk)
            if size > limit:
                raise WheelError("wheel acquisition response exceeds its byte budget")
            self.budget.reserve("metadata_bytes" if output is None else "wheel_bytes", len(chunk))
            digest.update(chunk)
            if output is None:
                chunks.append(chunk)
            else:
                output.write(chunk)
        if length is not None and size != int(length):
            raise WheelError("wheel acquisition response length is inconsistent")
        return b"".join(chunks), "sha256:" + digest.hexdigest(), size


def validate_acquisition_inputs(
    expected: Sequence[_Record], *, feeds: tuple[WheelFeed, ...], download_origins: tuple[str, ...],
    cutoffs: dict[str, datetime], policy_id: str, limits: AcquisitionLimits,
    deadline: float, ssl_context: ssl.SSLContext, proxies: dict[str, str],
    procutil: ModuleType,
) -> tuple[list[_Record], set[str]]:
    """Validate captured transport and exact selected records without acquiring bytes."""
    limits.verify()
    _check_deadline(deadline)
    if (
        not isinstance(ssl_context, ssl.SSLContext) or not ssl_context.check_hostname
        or ssl_context.verify_mode != ssl.CERT_REQUIRED or not isinstance(proxies, dict) or proxies
        or not isinstance(policy_id, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", policy_id) is None
        or not isinstance(feeds, tuple) or not feeds
        or not isinstance(download_origins, tuple)
        or not isinstance(procutil, ModuleType)
    ):
        raise WheelError("wheel acquisition requires captured verified transport policy")
    origins = set()
    for origin in download_origins:
        canonical, identity = _url(origin)
        if canonical != identity + "/":
            raise WheelError("download trust must name exact HTTPS origins")
        origins.add(identity)
    for feed in feeds:
        if (
            not isinstance(feed, WheelFeed)
            or not isinstance(feed.identity, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", feed.identity) is None
            or not isinstance(feed.headers, tuple)
            or any(
                not isinstance(pair, tuple) or len(pair) != 2
                or pair[0] != "Authorization" or not isinstance(pair[1], str)
                or not pair[1].isascii() or len(pair[1]) > 16_384
                or any(ord(character) < 32 or ord(character) == 127 for character in pair[1])
                for pair in feed.headers
            )
            or len(feed.headers) > 1
        ):
            raise WheelError("wheel acquisition needs captured named-feed inputs")
        _url(feed.index_url)
    if (
        not isinstance(expected, (list, tuple)) or not expected
        or len(expected) > limits.max_packages or not isinstance(cutoffs, dict)
    ):
        raise WheelError("wheel acquisition exceeds its selected package budget")
    selected, names, filenames = [], set(), set()
    for item in expected:
        if not isinstance(item, dict):
            raise WheelError("wheel acquisition needs exact wheel records")
        item = dict(item)
        name, filename = _name(item.get("name")), item.get("filename")
        if (
            name in names or not isinstance(filename, str)
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,250}\.whl", filename) is None
            or _inspection._unsafe_windows_component(filename)
            or filename.casefold() in filenames
            or not isinstance(item.get("sha256"), str)
            or re.fullmatch(r"sha256:[0-9a-f]{64}", item["sha256"]) is None
            or not isinstance(cutoffs.get(name), datetime) or cutoffs[name].tzinfo is None
        ):
            raise WheelError("wheel acquisition needs unambiguous exact file/cutoff records")
        names.add(name)
        filenames.add(filename.casefold())
        selected.append(item)
    return selected, origins


@contextmanager
def acquire_wheel_inputs(
    expected: Sequence[_Record], *, feeds: tuple[WheelFeed, ...], download_origins: tuple[str, ...],
    cutoffs: dict[str, datetime], policy_id: str, limits: AcquisitionLimits,
    deadline: float, ssl_context: ssl.SSLContext, proxies: dict[str, str],
    procutil: ModuleType,
) -> Iterator[AcquiredWheels]:
    """Retain exact downloads and file-policy facts through inspected construction.

    This mechanism cannot establish feed/profile trust. The existing installation
    adapter supplies captured policy, configuration and independently selected
    exact records before calling it. Empty download_origins delegates HTTPS
    delivery to that feed; a nonempty tuple restricts artifact destinations.
    """
    import installer_dependency_policy as policy

    selected, origins = validate_acquisition_inputs(
        expected, feeds=feeds, download_origins=download_origins, cutoffs=cutoffs,
        policy_id=policy_id, limits=limits, deadline=deadline, ssl_context=ssl_context,
        proxies=proxies, procutil=procutil,
    )
    with policy._temporary_inputs(None) as temporary:
        root = policy._private_retained_root(Path(temporary)).resolve()
        result = _run_worker(
            root, selected, feeds, origins, cutoffs, limits, deadline, ssl_context, procutil,
        )
        paths = {
            item["filename"]: Path(policy._native_retained_path(root / "downloads" / item["filename"]))
            for item in selected
        }
        with retain_wheel_inputs(
            paths, {item["filename"]: item["sha256"] for item in selected},
            max_wheels=limits.max_packages, max_archive_bytes=limits.max_wheel_bytes,
            max_total_bytes=limits.max_closure_bytes,
            max_snapshot_bytes=limits.max_temporary_bytes - result["wheel_bytes"],
            deadline=deadline,
        ) as snapshot:
            evidence = {
                "schema": "copilot-extensions.wheel-acquisition", "version": 1,
                "policy_id": policy_id, **result,
                "temporary_highwater_bytes": max(
                    result["control_bytes"] + result["wheel_bytes"], 2 * result["wheel_bytes"],
                ),
            }
            yield AcquiredWheels(
                snapshot, json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode("ascii"),
            )


@contextmanager
def admit_retained_wheel_inputs(
    expected: Sequence[_Record], *, snapshot: WheelSnapshot, feeds: tuple[WheelFeed, ...],
    download_origins: tuple[str, ...], cutoffs: dict[str, datetime], policy_id: str,
    limits: AcquisitionLimits, deadline: float, ssl_context: ssl.SSLContext,
    proxies: dict[str, str], procutil: ModuleType,
) -> Iterator[AdmittedRetainedWheels]:
    """Check selected retained bytes against one current feed-metadata pass.

    The caller independently selects the exact records, owns snapshot custody,
    and must re-admit feed policy at any later publication boundary. This does
    not authenticate the transport, approve a profile or download wheel bytes.
    Its temporary budget includes this worker and the selected borrowed copies;
    any enclosing delivery or unselected wheels remain the caller's budget.
    Consequential output must stay staged until this context exits successfully.
    """
    import installer_dependency_policy as policy

    if not isinstance(snapshot, WheelSnapshot):
        raise WheelError("feed admission requires retained wheel custody")
    _check_deadline(deadline)
    _check_deadline(snapshot._deadline)
    deadline = min(snapshot._deadline, deadline)
    selected, origins = validate_acquisition_inputs(
        expected, feeds=feeds, download_origins=download_origins, cutoffs=cutoffs,
        policy_id=policy_id, limits=limits, deadline=deadline, ssl_context=ssl_context,
        proxies=proxies, procutil=procutil,
    )
    snapshot = replace(snapshot, _deadline=deadline)
    snapshot.verify()
    expected_hashes = {item["filename"]: item["sha256"] for item in selected}
    if dict(snapshot.digests) != expected_hashes:
        raise WheelError("retained wheel set differs from independently selected inputs")
    sizes = {name: snapshot._records[name][3] for name in expected_hashes}
    if (
        any(type(size) is not int or size < 0 or size > limits.max_wheel_bytes for size in sizes.values())
        or sum(sizes.values()) > limits.max_closure_bytes
        or sum(sizes.values()) > limits.max_temporary_bytes
    ):
        raise WheelError("retained wheel byte or storage budget exceeded")
    with policy._temporary_inputs(None) as temporary:
        root = policy._private_retained_root(Path(temporary)).resolve()
        result = _run_worker(
            root, selected, feeds, origins, cutoffs, limits, deadline, ssl_context, procutil,
            retained_sizes=sizes,
        )
        try:
            files = result["files"]
            actual = {item["filename"]: (item["sha256"], item["size"]) for item in files}
            if (
                not isinstance(files, list) or len(files) != len(sizes)
                or actual != {name: (expected_hashes[name], size) for name, size in sizes.items()}
                or result["wheel_bytes"] != 0
            ):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise WheelError("retained feed evidence differs from selected bytes") from None
        snapshot.verify()
        evidence = {
            "schema": "copilot-extensions.retained-wheel-feed-admission", "version": 1,
            "policy_id": policy_id, "files": files,
            **{key: result[key] for key in ("metadata_bytes", "request_count", "redirect_count", "control_bytes")},
            "downloaded_wheel_bytes": 0, "retained_wheel_bytes": sum(sizes.values()),
            "temporary_highwater_bytes": result["control_bytes"] + sum(sizes.values()),
        }
        yield AdmittedRetainedWheels(
            snapshot, json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode("ascii"),
        )
        _check_deadline(deadline)
        snapshot.verify()


def _download_one(
    root: Path, item: _Record, feeds: tuple[WheelFeed, ...], origins: set[str],
    cutoffs: dict[str, datetime], limits: AcquisitionLimits, deadline: float,
    context: ssl.SSLContext, budget: _Budget, retained_size: int | None = None,
) -> _Record:
    client = _Client(limits, deadline, context, {}, budget)
    budget.check()
    name = _name(item["name"])
    chosen = None
    for feed in feeds:
        parsed = urlsplit(feed.index_url)
        project = urlunsplit((
            parsed.scheme, parsed.netloc, parsed.path.rstrip("/") + "/" + name + "/",
            parsed.query, "",
        ))
        origin = _url(project)[1]
        response = None
        try:
            response, base, chain = client.request(
                project, feed, None, "application/vnd.pypi.simple.v1+json, text/html", index=True,
            )
        except AcquisitionUnavailable:
            continue
        try:
            content, _, _size = client.read(response, limits.max_index_bytes)
            entries = _entries(
                content, response.headers.get_content_type(), name, limits.max_candidates_per_project,
            )
        finally:
            if response is not None:
                response.close()
        # The first configured feed owning this project owns selection.
        if entries:
            location, uploaded, hint = _selected(entries, item, base, cutoffs[name])
            chosen = feed, origin, location, uploaded, hint, chain
            break
    if chosen is None:
        raise AcquisitionUnavailable("selected exact project is unavailable on permitted feeds")
    feed, origin, location, uploaded, hint, chain = chosen
    if retained_size is not None:
        _, selected_origin = _url(location)
        if origins and selected_origin not in {origin, *origins}:
            raise WheelError("wheel acquisition location is outside selected source trust")
        return {
            "filename": item["filename"], "sha256": item["sha256"], "size": retained_size,
            "feed": feed.identity, "uploaded": uploaded, "source_origins": chain,
            "yanked": False, "withdrawn": False,
            **({"requires_python": hint} if hint not in (None, "") else {}),
        }
    response = None
    try:
        response, _, downloads = client.request(
            location, feed, {origin, *origins} if origins else None, "application/octet-stream",
        )
        destination = root / item["filename"]
        with destination.open("xb") as output:
            _, digest, size = client.read(response, limits.max_wheel_bytes, output=output)
        if digest != item["sha256"]:
            raise WheelError("acquired wheel digest differs from the exact lock")
        return {
            "filename": item["filename"], "sha256": digest, "size": size,
            "feed": feed.identity, "uploaded": uploaded,
            "source_origins": [*chain, *downloads], "yanked": False, "withdrawn": False,
            **({"requires_python": hint} if hint not in (None, "") else {}),
        }
    finally:
        if response is not None:
            response.close()


def _download(
    root: Path, expected: list[_Record], feeds: tuple[WheelFeed, ...], origins: set[str],
    cutoffs: dict[str, datetime], limits: AcquisitionLimits, deadline: float,
    context: ssl.SSLContext, control_bytes: int, retained_sizes: dict[str, int] | None = None,
) -> _Record:
    budget = _Budget(limits, deadline, control_bytes)
    if retained_sizes is None:
        root.mkdir()

    def transfer(item: _Record) -> _Record:
        try:
            retained = {} if retained_sizes is None else {"retained_size": retained_sizes[item["filename"]]}
            return _download_one(
                root, item, feeds, origins, cutoffs, limits, deadline, context, budget,
                **retained,
            )
        except BaseException as error:
            budget.fail(error)
            raise

    try:
        if limits.max_workers == 1 or len(expected) < 2:
            records = [transfer(item) for item in expected]
        else:
            with ThreadPoolExecutor(max_workers=min(limits.max_workers, len(expected))) as executor:
                records = list(executor.map(transfer, expected))
    except BaseException:
        if budget.failure is not None:
            raise budget.failure
        raise
    return {
        "files": records, "metadata_bytes": budget.current("metadata_bytes"),
        "wheel_bytes": budget.current("wheel_bytes"), "request_count": budget.current("requests"),
        "redirect_count": budget.current("redirects"), "control_bytes": control_bytes,
    }


def _tls_record(context: ssl.SSLContext) -> _Record:
    return {
        "certificates": [base64.b64encode(value).decode("ascii") for value in context.get_ca_certs(binary_form=True)],
        "minimum": int(context.minimum_version), "maximum": int(context.maximum_version),
        "options": context.options, "verify_flags": int(context.verify_flags),
        "ciphers": ":".join(
            item["name"] for item in context.get_ciphers() if item["protocol"] != "TLSv1.3"
        ) + ":@SECLEVEL=" + str(context.security_level),
    }


def _tls_context(record: _Record) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version, context.maximum_version = ssl.TLSVersion(record["minimum"]), ssl.TLSVersion(record["maximum"])
    context.options, context.verify_flags = record["options"], record["verify_flags"]
    context.set_ciphers(record["ciphers"])
    for value in record["certificates"]:
        context.load_verify_locations(cadata=ssl.DER_cert_to_PEM_cert(base64.b64decode(value, validate=True)))
    return context


def _worker_sources() -> dict[str, bytes]:
    result = {}
    for source in (
        Path(__file__), Path(_inspection.__file__), Path(_snapshots.__file__),
        Path(_feed_policy.__file__),
    ):
        before = _inspection._ordinary(source, allow_hardlinks=True)
        if before.st_size > 1 << 20:
            raise WheelError("acquisition worker source protocol budget exceeded")
        with _snapshots._open(source) as stream:
            opened = _snapshots._unchanged(source, before, stream, allow_hardlinks=True)
            content = stream.read((1 << 20) + 1)
            _snapshots._unchanged(source, before, stream, opened=opened, allow_hardlinks=True)
        if len(content) > 1 << 20:
            raise WheelError("acquisition worker source protocol budget exceeded")
        result[source.name] = content
    return result


def _run_worker(
    root: Path, expected: list[_Record], feeds: tuple[WheelFeed, ...], origins: set[str],
    cutoffs: dict[str, datetime], limits: AcquisitionLimits, deadline: float,
    context: ssl.SSLContext, procutil: ModuleType, *, retained_sizes: dict[str, int] | None = None,
) -> _Record:
    from installer_engine_process import ChildLaunchError, run_owned
    from installer_dependency_policy import _native_retained_path

    _check_deadline(deadline)
    sources = _worker_sources()
    request = {
        "version": 1 if retained_sizes is None else 2,
        "expected": expected, "feeds": [asdict(feed) for feed in feeds],
        "origins": sorted(origins), "cutoffs": {name: value.isoformat() for name, value in cutoffs.items()},
        "limits": asdict(limits), "deadline": deadline, "tls": _tls_record(context), "control_bytes": 0,
        "download_root": _native_retained_path(root / "downloads"),
        **({"retained_sizes": retained_sizes} if retained_sizes is not None else {}),
    }
    while True:
        content = json.dumps(request, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")
        overhead = sum(map(len, sources.values())) + len(content)
        if overhead == request["control_bytes"]:
            break
        request["control_bytes"] = overhead
    if (
        len(content) > 4 << 20
        or overhead + (sum(retained_sizes.values()) if retained_sizes is not None else 0)
        > limits.max_temporary_bytes
    ):
        raise WheelError("acquisition control protocol exceeds its temporary storage budget")
    worker = root / "worker"
    worker.mkdir()
    for name, value in sources.items():
        (worker / name).write_bytes(value)
    control = root / "control.json"
    control.write_bytes(content)
    environment = {
        key: value for key, value in os.environ.items()
        if not key.startswith(("UV_", "PIP_", "PYTHON", "SSL_"))
        and key.upper() not in {
            "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
        }
    }
    executable = sys.executable
    if os.name == "nt" and Path(executable).name.lower() == "pythonw.exe":
        executable, extra = procutil.direct_python(executable)
        environment.pop("__PYVENV_LAUNCHER__", None)
        environment.update(extra)
    launch = (
        "import sys;sys.path.insert(0,sys.argv[1]);"
        "from installer_wheel_acquisition import _worker;_worker(sys.argv[2])"
    )
    try:
        with ExitStack() as held:
            for name in sources:
                held.enter_context(_snapshots._open(worker / name))
            custody = held.enter_context(_snapshots._open(control))
            _check_deadline(deadline)
            result = run_owned(
                [executable, "-I", "-S", "-B", "-c", launch, str(worker), str(control)],
                cwd=root, env=environment, timeout=deadline - time.monotonic(),
                procutil=procutil, construction_fd=custody.fileno(),
                deadline=deadline,
            )
        _check_deadline(deadline)
        if len(result.stdout) > 4 << 20:
            raise WheelError("acquisition worker result exceeds its protocol budget")
        response = json.loads(result.stdout, object_pairs_hook=_unique)
        if response.get("status") != "ok":
            message = response.get("message")
            if not isinstance(message, str) or len(message) > 512 or not message.isascii():
                raise WheelError("acquisition worker returned an unsupported failure")
            error_type = AcquisitionUnavailable if response.get("status") == "unavailable" else WheelError
            raise error_type(message)
        evidence = response["evidence"]
        if evidence.get("control_bytes") != overhead:
            raise WheelError("acquisition worker control storage evidence differs")
    except (ValueError, KeyError, TypeError) as error:
        if isinstance(error, WheelError):
            raise
        raise WheelError("acquisition worker returned malformed protocol data") from None
    except (ChildLaunchError, OSError):
        raise WheelError("acquisition worker could not be started") from None
    except subprocess.TimeoutExpired:
        raise WheelError("wheel acquisition deadline exceeded") from None
    except subprocess.CalledProcessError:
        raise WheelError("wheel acquisition worker failed") from None
    for name in sources:
        (worker / name).unlink()
    worker.rmdir()
    control.unlink()
    return cast(_Record, evidence)


def _worker(path: str) -> None:
    try:
        control = Path(path)
        with control.open("rb") as stream:
            content = stream.read((4 << 20) + 1)
        if len(content) > 4 << 20:
            raise WheelError("acquisition worker control protocol budget exceeded")
        request = json.loads(content, object_pairs_hook=_unique)
        if request.get("version") not in (1, 2):
            raise WheelError("unsupported acquisition worker protocol")
        retained_sizes = request.get("retained_sizes") if request["version"] == 2 else None
        if request["version"] == 2 and (
            not isinstance(retained_sizes, dict)
            or set(retained_sizes) != {item["filename"] for item in request["expected"]}
            or any(type(size) is not int or size < 0 for size in retained_sizes.values())
        ):
            raise WheelError("invalid retained wheel worker inputs")
        feeds = tuple(WheelFeed(
            item["identity"], item["index_url"], tuple(tuple(pair) for pair in item["headers"]),
        ) for item in request["feeds"])
        evidence = _download(
            Path(request["download_root"]), request["expected"], feeds, set(request["origins"]),
            {name: datetime.fromisoformat(value) for name, value in request["cutoffs"].items()},
            AcquisitionLimits(**request["limits"]), request["deadline"],
            _tls_context(request["tls"]), request["control_bytes"], retained_sizes=retained_sizes,
        )
        result = {"status": "ok", "evidence": evidence}
    except WheelError as error:
        result = {
            "status": "unavailable" if isinstance(error, AcquisitionUnavailable) else "refused",
            "message": str(error),
        }
    except Exception:
        result = {"status": "refused", "message": "wheel acquisition worker failed"}
    print(json.dumps(result, sort_keys=True, separators=(",", ":")), flush=True)
