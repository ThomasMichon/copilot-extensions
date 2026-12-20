"""Fail-closed live Komodo Core reconciler for signed OCI suite releases.

Polls published ``suite-oci-*`` GitHub Releases with ETag caching, verifies the
Ed25519 signature and exact ``suite-release.lock.json`` digest pins via
:mod:`fleet_manager.suite_release`, enforces a monotonic ``published_at``
anti-downgrade floor, and converges Komodo Core 2.3.4 deployments across
controller and worker nodes in deterministic topological order.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .planning import MAX_BYTES, PlanError, canonical, decode, identifier, integer
from .suite_release import (
    VerifiedSuiteRelease,
    load_trusted_public_keys,
    resolve_locked_release,
)

RECONCILE_STATE_SCHEMA = "fleet-manager.komodo-live-reconcile-state"
RECONCILE_STATE_VERSION = 1
DEFAULT_RELEASES_URL = (
    "https://api.github.com/repos/ThomasMichon/copilot-extensions/releases?per_page=20"
)
DEFAULT_KOMODO_URL = "http://127.0.0.1:9120"
DEFAULT_ADMIN_USERNAME_SECRET = "fleet-komodo-admin-username"
DEFAULT_ADMIN_PASSWORD_SECRET = "fleet-komodo-admin-password"
DEFAULT_SERVICE_MAP: tuple[tuple[str, str], ...] = (
    ("services/dispatch", "fleet-dispatch"),
    ("services/chat", "fleet-chat"),
    ("services/index", "fleet-index"),
    ("services/pr", "fleet-pull-requests"),
)

_MAX_RELEASES_LIST_BYTES = 16 * 1024 * 1024
_MAX_RELEASES_PAGES = 5
_SYSTEMD_INTERVAL_RE = re.compile(r"^[1-9][0-9]{0,5}(?:s|m|h|d)\Z")
_SECRET_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,62}\Z")
_REL_SERVICE_REF_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+\Z")
_DEPLOYMENT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_TAG_PREFIX_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")

HttpGetFn = Callable[[str, str | None], tuple[int, bytes, str | None]]
HttpPostFn = Callable[[str, Mapping[str, Any], str | None], Any]
SecretReaderFn = Callable[[str], str]


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so credentials and JWTs never leave the validated endpoint."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        raise PlanError(f"refused HTTP redirect ({code}) on authenticated Komodo request")


def _systemd_escape_arg(token: str) -> str:
    escaped = (
        token.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("%", "%%")
        .replace("$", "$$")
    )
    return f'"{escaped}"'


def _canonical_komodo_lease_key(komodo_url: str) -> str:
    parsed = urlsplit(komodo_url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    default_port = 443 if scheme == "https" else 80
    port = parsed.port if parsed.port is not None else default_port
    path = parsed.path.rstrip("/")
    return f"{scheme}://{host}:{port}{path}"


@contextmanager
def _reconcile_lease(komodo_url: str, *, lock_dir: Path | None = None) -> Iterator[None]:
    """Acquire an OS-enforced exclusive lock keyed by canonical Komodo Core endpoint."""
    canonical_target = _canonical_komodo_lease_key(komodo_url)
    target_digest = hashlib.sha256(canonical_target.encode("utf-8")).hexdigest()[:16]
    base_dir = Path(tempfile.gettempdir()) if lock_dir is None else lock_dir
    lock_path = base_dir / f"fleet-manager-komodo-reconcile-{target_digest}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    try:
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                acquired = True
            except OSError:
                raise PlanError(
                    "reconcile ownership lease is already held by another live invocation"
                ) from None
        else:
            import fcntl

            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except OSError:
                raise PlanError(
                    "reconcile ownership lease is already held by another live invocation"
                ) from None
        yield
    finally:
        if acquired:
            try:
                if sys.platform == "win32":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def _validate_https_url(url: str, label: str) -> str:
    if not isinstance(url, str) or not url.startswith("https://") or len(url) > 2048:
        raise PlanError(f"{label} must be an https:// URL")
    parsed = urlsplit(url)
    if not parsed.hostname or parsed.username is not None or parsed.password is not None:
        raise PlanError(f"{label} must be a valid https:// URL without embedded credentials")
    if any(ord(ch) < 33 or ord(ch) > 126 for ch in url):
        raise PlanError(f"{label} contains unsupported characters")
    return url


def _validate_komodo_url(url: str) -> str:
    if not isinstance(url, str) or len(url) > 512:
        raise PlanError("komodo_url must be a bounded URL")
    if any(ord(ch) < 33 or ord(ch) > 126 for ch in url):
        raise PlanError("komodo_url contains unsupported characters")
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise PlanError("komodo_url must be an http:// or https:// URL")
    if parsed.username is not None or parsed.password is not None:
        raise PlanError("komodo_url must not contain embedded credentials")
    if parsed.scheme == "http" and parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise PlanError("plaintext http:// komodo_url is permitted only on loopback")
    return url.rstrip("/")


def _validate_abs_posix(path: str, label: str) -> str:
    if not isinstance(path, str) or not path.startswith("/") or len(path) > 512:
        raise PlanError(f"{label} must be a bounded absolute POSIX path")
    if any(ord(ch) < 33 or ch in "$%:\r\n\0;'\"`\\|&<>()[]{}" for ch in path):
        raise PlanError(f"{label} contains unsupported characters")
    if path != "/" and path.endswith("/"):
        raise PlanError(f"{label} must not end with a trailing slash")
    parts = path.split("/")
    if ".." in parts or "." in parts or "//" in path:
        raise PlanError(f"{label} must be a normalized absolute POSIX path")
    return path


def _validate_systemd_interval(value: str, label: str) -> str:
    if not isinstance(value, str) or not _SYSTEMD_INTERVAL_RE.fullmatch(value):
        raise PlanError(f"{label} must be a bounded systemd interval (e.g. 5m, 30s, 1h)")
    return value


def parse_service_map(entries: Sequence[str] | None) -> tuple[tuple[str, str], ...]:
    """Parse repeatable ``service_ref=deployment_name`` overrides."""
    if not entries:
        return DEFAULT_SERVICE_MAP
    parsed: list[tuple[str, str]] = []
    seen_refs: set[str] = set()
    seen_deps: set[str] = set()
    for raw in entries:
        ref, sep, dep = raw.partition("=")
        if not sep or not _REL_SERVICE_REF_RE.fullmatch(ref):
            raise PlanError("service map entries must be service_ref=deployment_name")
        if not _DEPLOYMENT_NAME_RE.fullmatch(dep):
            raise PlanError(f"invalid Komodo deployment name in service map: {dep!r}")
        if ref in seen_refs or dep in seen_deps:
            raise PlanError("duplicate service_ref or deployment_name in service map")
        seen_refs.add(ref)
        seen_deps.add(dep)
        parsed.append((ref, dep))
    return tuple(parsed)


def default_http_get(
    url: str,
    etag: str | None = None,
    *,
    timeout: float = 20.0,
    max_bytes: int = _MAX_RELEASES_LIST_BYTES,
) -> tuple[int, bytes, str | None]:
    """Bounded HTTPS GET with optional ETag conditional request."""
    checked_url = _validate_https_url(url, "release URL")
    headers = {
        "User-Agent": "fleet-manager-reconciler/1",
        "Accept": "application/vnd.github+json",
    }
    if etag:
        headers["If-None-Match"] = etag
    request = urllib.request.Request(checked_url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read(max_bytes + 1)
            if len(body) > max_bytes:
                raise PlanError("release response exceeded bounded byte limit")
            return int(response.status), body, response.headers.get("ETag")
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            return 304, b"", etag
        raise PlanError(f"release fetch failed with HTTP {exc.code}") from None
    except (OSError, urllib.error.URLError):
        raise PlanError("release fetch transport error") from None


def read_podman_secret(name: str) -> str:
    """Read a rootless Podman secret value without leaking it in diagnostics."""
    if not isinstance(name, str) or not _SECRET_NAME_RE.fullmatch(name):
        raise PlanError("invalid Podman secret name")
    try:
        raw = subprocess.check_output(
            ["podman", "secret", "inspect", "--showsecret", name],
            stderr=subprocess.DEVNULL,
            timeout=15.0,
        )
    except (OSError, subprocess.SubprocessError):
        raise PlanError(f"failed to read Podman secret {name}") from None
    try:
        entries = json.loads(raw.decode("utf-8"))
        if not isinstance(entries, list) or not entries:
            raise ValueError
        secret = entries[0].get("SecretData")
        if not isinstance(secret, str) or not secret.strip():
            raise ValueError
        return secret.strip()
    except (UnicodeError, ValueError, KeyError, TypeError):
        raise PlanError(f"malformed Podman secret response for {name}") from None


def read_secret_file(path: Path, label: str) -> str:
    """Read a non-empty bounded secret string from an explicit local file."""
    try:
        raw = path.read_bytes()
    except OSError:
        raise PlanError(f"{label} file could not be read") from None
    if not raw or len(raw) > 4096:
        raise PlanError(f"{label} file size is invalid")
    try:
        value = raw.decode("utf-8").strip()
    except UnicodeError:
        raise PlanError(f"{label} file must be UTF-8") from None
    if not value:
        raise PlanError(f"{label} file is empty")
    return value


class LiveKomodoClient:
    """Bounded Komodo Core 2.3.4 HTTP API client for live deployment convergence."""

    def __init__(
        self,
        base_url: str,
        *,
        http_post: HttpPostFn | None = None,
        timeout: float = 30.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._base_url = _validate_komodo_url(base_url)
        self._http_post = http_post
        self._timeout = timeout
        self._sleep = sleep

    def post(self, path: str, body: Mapping[str, Any], *, jwt: str | None = None) -> Any:
        if not path.startswith("/"):
            raise PlanError("Komodo API path must start with '/'")
        if self._http_post is not None:
            return self._http_post(path, dict(body), jwt)
        headers = {"Content-Type": "application/json"}
        if jwt is not None:
            headers["Authorization"] = jwt
        request = urllib.request.Request(
            f"{self._base_url}{path}",
            data=json.dumps(dict(body), separators=(",", ":")).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirectHandler(),
        )
        try:
            with opener.open(request, timeout=self._timeout) as response:
                raw = response.read(MAX_BYTES + 1)
                if len(raw) > MAX_BYTES:
                    raise PlanError("Komodo API response exceeded byte limit")
                return json.loads(raw.decode("utf-8"))
        except PlanError:
            raise
        except urllib.error.HTTPError as exc:
            raise PlanError(f"Komodo API {path} failed with HTTP {exc.code}") from None
        except (OSError, urllib.error.URLError, UnicodeError, json.JSONDecodeError):
            raise PlanError(f"Komodo API {path} request failed") from None

    def login(self, username: str, password: str) -> str:
        response = self.post(
            "/auth/login/LoginLocalUser",
            {"username": username, "password": password},
        )
        data = response.get("data") if isinstance(response, dict) else None
        jwt = data.get("jwt") if isinstance(data, dict) else None
        if not isinstance(jwt, str) or not jwt:
            raise PlanError("Komodo LoginLocalUser response did not return a JWT")
        return jwt

    def list_deployments(self, jwt: str) -> dict[str, str]:
        return {name: info[0] for name, info in self.list_deployment_summaries(jwt).items()}

    def list_deployment_summaries(
        self, jwt: str
    ) -> dict[str, tuple[str, str | None, str | None]]:
        """Return ``name -> (id, runtime_state, runtime_image)`` from ListDeployments."""
        items = self.post("/read/ListDeployments", {"limit": 0}, jwt=jwt)
        if not isinstance(items, list):
            raise PlanError("Komodo ListDeployments returned non-list response")
        result: dict[str, tuple[str, str | None, str | None]] = {}
        for item in items:
            if isinstance(item, dict):
                name = item.get("name")
                dep_id = item.get("id")
                if isinstance(name, str) and isinstance(dep_id, str) and name and dep_id:
                    info = item.get("info")
                    runtime_state: str | None = None
                    runtime_image: str | None = None
                    if isinstance(info, dict):
                        if isinstance(info.get("state"), str):
                            runtime_state = str(info["state"])
                        if isinstance(info.get("image"), str):
                            runtime_image = str(info["image"])
                    result[name] = (dep_id, runtime_state, runtime_image)
        return result

    def get_deployment_state(self, deployment_id: str, jwt: str) -> tuple[str, bool, bool]:
        """Return ``(current_image, auto_update, poll_for_updates)`` from GetDeployment."""
        full = self.post("/read/GetDeployment", {"deployment": deployment_id}, jwt=jwt)
        if not isinstance(full, dict):
            raise PlanError("Komodo GetDeployment returned invalid payload")
        config = full.get("config")
        if not isinstance(config, dict):
            return "", False, False
        image_block = config.get("image")
        image = ""
        if isinstance(image_block, dict):
            params = image_block.get("params")
            if isinstance(params, dict) and isinstance(params.get("image"), str):
                image = str(params["image"])
        auto_update = bool(config.get("auto_update", False))
        poll_for_updates = bool(config.get("poll_for_updates", False))
        return image, auto_update, poll_for_updates

    def get_deployment_image(self, deployment_id: str, jwt: str) -> str:
        image, _, _ = self.get_deployment_state(deployment_id, jwt)
        return image

    def update_deployment_image(self, deployment_id: str, image: str, jwt: str) -> None:
        self.post(
            "/write/UpdateDeployment",
            {
                "id": deployment_id,
                "config": {
                    "image": {"type": "Image", "params": {"image": image}},
                    "poll_for_updates": False,
                    "auto_update": False,
                },
            },
            jwt=jwt,
        )

    def deploy_and_wait(
        self,
        deployment_id: str,
        jwt: str,
        *,
        max_polls: int = 60,
        poll_interval_seconds: float = 1.0,
    ) -> str:
        update = self.post("/execute/Deploy", {"deployment": deployment_id}, jwt=jwt)
        if not isinstance(update, dict):
            raise PlanError("Komodo Deploy returned invalid update payload")
        raw_id = update.get("_id")
        update_id = raw_id.get("$oid") if isinstance(raw_id, dict) else update.get("id")
        if not isinstance(update_id, str) or not update_id:
            raise PlanError("Komodo Deploy response missing update ID")
        for _ in range(max_polls):
            status_doc = self.post("/read/GetUpdate", {"id": update_id}, jwt=jwt)
            if isinstance(status_doc, dict) and status_doc.get("status") == "Complete":
                if not status_doc.get("success"):
                    raise PlanError(f"Komodo deployment {deployment_id} failed (update {update_id})")
                return update_id
            self._sleep(poll_interval_seconds)
        raise PlanError(f"Komodo deployment {deployment_id} timed out (update {update_id})")


@dataclass(frozen=True)
class ReleaseSelection:
    tag_name: str
    release_asset_url: str
    lock_asset_url: str
    etag: str | None


def select_latest_suite_release(
    releases: object,
    *,
    tag_prefix: str = "suite-oci-",
    etag: str | None = None,
) -> ReleaseSelection | None:
    """Select the newest published non-draft suite release containing release + lock assets."""
    if not _TAG_PREFIX_RE.fullmatch(tag_prefix):
        raise PlanError("tag_prefix must be a bounded identifier prefix")
    if not isinstance(releases, list):
        raise PlanError("GitHub releases payload must be a JSON list")
    for item in releases:
        if not isinstance(item, dict) or item.get("draft"):
            continue
        tag_name = item.get("tag_name")
        if not isinstance(tag_name, str) or not tag_name.startswith(tag_prefix):
            continue
        assets_raw = item.get("assets")
        if not isinstance(assets_raw, list):
            continue
        assets: dict[str, str] = {}
        for asset in assets_raw:
            if not isinstance(asset, dict):
                continue
            name = asset.get("name")
            url = asset.get("browser_download_url")
            if isinstance(name, str) and isinstance(url, str):
                assets[name] = url
        if "suite-release.json" in assets and "suite-release.lock.json" in assets:
            return ReleaseSelection(
                tag_name=tag_name,
                release_asset_url=_validate_https_url(
                    assets["suite-release.json"], "suite-release.json asset URL"
                ),
                lock_asset_url=_validate_https_url(
                    assets["suite-release.lock.json"], "suite-release.lock.json asset URL"
                ),
                etag=etag,
            )
    return None


def _load_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = path.read_bytes()
    except OSError:
        raise PlanError("reconcile state file could not be read") from None
    parsed = decode(raw)
    if not isinstance(parsed, dict):
        raise PlanError("reconcile state file must contain a JSON object")
    return dict(parsed)


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    encoded = json.dumps(dict(payload), indent=2, sort_keys=True).encode("utf-8") + b"\n"
    try:
        with tmp_path.open("wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        if hasattr(os, "chmod") and os.name != "nt":
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        if os.name != "nt":
            dir_fd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    except OSError:
        tmp_path.unlink(missing_ok=True)
        raise PlanError("failed to persist reconcile state atomically") from None


def _append_history(path: Path, entry: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = canonical(dict(entry)).decode("utf-8") + "\n"
    try:
        with path.open("a", encoding="utf-8") as stream:
            stream.write(line)
    except OSError:
        raise PlanError("failed to append reconcile history log") from None


def _cache_paths(state_path: Path) -> tuple[Path, Path]:
    return (
        state_path.with_name(f".{state_path.name}.cached-release.json"),
        state_path.with_name(f".{state_path.name}.cached-lock.json"),
    )


def _load_cached_verified_release(
    state_path: Path,
    state: Mapping[str, Any],
    *,
    releases_url: str,
    tag_prefix: str,
    trusted_public_keys: Mapping[str, str],
) -> VerifiedSuiteRelease | None:
    if (
        state.get("releases_url") != releases_url
        or state.get("tag_prefix") != tag_prefix
        or not isinstance(state.get("suite_release_sha256"), str)
    ):
        return None
    rel_cache, lock_cache = _cache_paths(state_path)
    if not rel_cache.is_file() or not lock_cache.is_file():
        return None
    try:
        rel_doc = decode(rel_cache.read_bytes())
        lock_doc = decode(lock_cache.read_bytes())
        return resolve_locked_release(
            rel_doc,
            lock_doc,
            trusted_public_keys=trusted_public_keys,
            expected_release_lock=str(state["suite_release_sha256"]),
        )
    except (OSError, PlanError):
        return None


def _releases_page_url(releases_url: str, page: int) -> str | None:
    parsed = urlsplit(releases_url)
    params = parse_qsl(parsed.query, keep_blank_values=True)
    if any(k == "page" for k, _ in params):
        return None
    params.append(("page", str(page)))
    return urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, urlencode(params), parsed.fragment)
    )


def _releases_per_page(releases_url: str) -> int | None:
    parsed = urlsplit(releases_url)
    for k, v in parse_qsl(parsed.query, keep_blank_values=True):
        if k == "per_page" and v.isdigit():
            val = int(v)
            if val > 0:
                return val
    return None


def _fetch_verified_release(
    *,
    releases_url: str,
    tag_prefix: str,
    previous_etag: str | None,
    trusted_public_keys: Mapping[str, str],
    http_get: HttpGetFn,
    max_pages: int = _MAX_RELEASES_PAGES,
) -> tuple[str, VerifiedSuiteRelease | None, dict[str, Any] | None, dict[str, Any] | None, str | None, str | None]:
    status, body, page1_etag = http_get(releases_url, previous_etag)
    if status == 304:
        return "not_modified", None, None, None, previous_etag, None
    if status != 200:
        raise PlanError(f"release listing returned unexpected HTTP {status}")
    try:
        releases_obj = json.loads(body.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        raise PlanError("release listing response is not valid JSON") from None
    selection = select_latest_suite_release(
        releases_obj, tag_prefix=tag_prefix, etag=page1_etag
    )
    per_page = _releases_per_page(releases_url)
    page = 1
    while (
        selection is None
        and page < max_pages
        and isinstance(releases_obj, list)
        and len(releases_obj) > 0
        and (per_page is None or len(releases_obj) >= per_page)
    ):
        page += 1
        next_url = _releases_page_url(releases_url, page)
        if next_url is None:
            break
        next_status, next_body, _ = http_get(next_url, None)
        if next_status != 200:
            raise PlanError(f"release listing page {page} returned unexpected HTTP {next_status}")
        try:
            releases_obj = json.loads(next_body.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            raise PlanError(f"release listing page {page} response is not valid JSON") from None
        selection = select_latest_suite_release(
            releases_obj, tag_prefix=tag_prefix, etag=page1_etag
        )
    if selection is None:
        return "no_release", None, None, None, page1_etag, None

    rel_status, rel_bytes, _ = http_get(selection.release_asset_url, None)
    if rel_status != 200 or len(rel_bytes) > MAX_BYTES:
        raise PlanError("failed to download bounded suite-release.json asset")
    lock_status, lock_bytes, _ = http_get(selection.lock_asset_url, None)
    if lock_status != 200 or len(lock_bytes) > MAX_BYTES:
        raise PlanError("failed to download bounded suite-release.lock.json asset")

    rel_doc = decode(rel_bytes)
    lock_doc = decode(lock_bytes)
    verified = resolve_locked_release(
        rel_doc,
        lock_doc,
        trusted_public_keys=trusted_public_keys,
    )
    assert isinstance(rel_doc, dict) and isinstance(lock_doc, dict)
    return "verified", verified, rel_doc, lock_doc, selection.etag, selection.tag_name


def reconcile_komodo_live(
    *,
    pubkeys_path: Path,
    state_path: Path,
    history_path: Path | None = None,
    releases_url: str = DEFAULT_RELEASES_URL,
    tag_prefix: str = "suite-oci-",
    komodo_url: str = DEFAULT_KOMODO_URL,
    service_map: Sequence[tuple[str, str]] = DEFAULT_SERVICE_MAP,
    admin_username: str | None = None,
    admin_password: str | None = None,
    admin_username_secret: str = DEFAULT_ADMIN_USERNAME_SECRET,
    admin_password_secret: str = DEFAULT_ADMIN_PASSWORD_SECRET,
    dry_run: bool = False,
    http_get: HttpGetFn | None = None,
    komodo_client: LiveKomodoClient | None = None,
    secret_reader: SecretReaderFn | None = None,
    now_fn: Callable[[], int] | None = None,
) -> dict[str, Any]:
    """Poll, cryptographically verify, anti-downgrade check, and converge Komodo deployments."""
    _validate_https_url(releases_url, "releases_url")
    norm_komodo_url = _validate_komodo_url(komodo_url)
    trusted_keys = load_trusted_public_keys(pubkeys_path)
    getter = default_http_get if http_get is None else http_get

    with _reconcile_lease(norm_komodo_url):
        state = _load_state(state_path)
        prev_etag = (
            state.get("etag")
            if (
                isinstance(state.get("etag"), str)
                and state.get("releases_url") == releases_url
                and state.get("tag_prefix") == tag_prefix
            )
            else None
        )
        fetch_status, verified, rel_doc, lock_doc, etag, tag_name = _fetch_verified_release(
            releases_url=releases_url,
            tag_prefix=tag_prefix,
            previous_etag=prev_etag,
            trusted_public_keys=trusted_keys,
            http_get=getter,
        )
        from_304_cache = False
        if fetch_status == "not_modified":
            cached = _load_cached_verified_release(
                state_path,
                state,
                releases_url=releases_url,
                tag_prefix=tag_prefix,
                trusted_public_keys=trusted_keys,
            )
            if cached is not None:
                verified = cached
                from_304_cache = True
                tag_name = state.get("tag_name") if isinstance(state.get("tag_name"), str) else None
            else:
                # No usable selector-bound verified cache: refetch unconditionally.
                fetch_status, verified, rel_doc, lock_doc, etag, tag_name = _fetch_verified_release(
                    releases_url=releases_url,
                    tag_prefix=tag_prefix,
                    previous_etag=None,
                    trusted_public_keys=trusted_keys,
                    http_get=getter,
                )

        if fetch_status == "no_release" or verified is None:
            return {
                "status": "no_release",
                "release_id": state.get("release_id"),
                "suite_release_sha256": state.get("suite_release_sha256"),
                "converged": [],
                "unchanged": [],
                "missing_deployments": [],
                "dry_run": dry_run,
            }

        floor_raw = state.get("published_at", 0)
        if type(floor_raw) is not int or floor_raw < 0:
            raise PlanError("reconcile state published_at floor is invalid")
        if verified.published_at < floor_raw:
            raise PlanError(
                f"refusing release downgrade: {verified.release_id} "
                f"({verified.published_at}) < monotonic floor ({floor_raw})"
            )

        if not dry_run and rel_doc is not None and lock_doc is not None:
            rel_cache, lock_cache = _cache_paths(state_path)
            _write_json_atomic(rel_cache, rel_doc)
            _write_json_atomic(lock_cache, lock_doc)

        reader = read_podman_secret if secret_reader is None else secret_reader
        username = admin_username if admin_username is not None else reader(admin_username_secret)
        password = admin_password if admin_password is not None else reader(admin_password_secret)
        client = LiveKomodoClient(komodo_url) if komodo_client is None else komodo_client
        jwt = client.login(username, password)
        deployment_summaries = client.list_deployment_summaries(jwt)

        raw_pending = state.get("pending_deployments")
        pending: set[str] = (
            {str(item) for item in raw_pending if isinstance(item, str)}
            if isinstance(raw_pending, list)
            else set()
        )
        gateway_artifact = verified.service_for_ref("services/gateway")

        def _persist_state(
            *,
            checked_at: int,
            converged_items: list[dict[str, str]],
            pending_items: set[str],
        ) -> None:
            new_state: dict[str, Any] = {
                "schema": RECONCILE_STATE_SCHEMA,
                "version": RECONCILE_STATE_VERSION,
                "releases_url": releases_url,
                "tag_prefix": tag_prefix,
                "etag": etag,
                "tag_name": tag_name,
                "release_id": verified.release_id,
                "git_commit": verified.git_commit,
                "suite_release_sha256": verified.document_sha256,
                "published_at": verified.published_at,
                "signer_key_id": verified.signer_key_id,
                "last_checked_at": checked_at,
                "last_converged": converged_items,
                "pending_deployments": sorted(pending_items),
                "gateway_release_image": (
                    gateway_artifact.image if gateway_artifact is not None else None
                ),
            }
            _write_json_atomic(state_path, new_state)

        converged: list[dict[str, str]] = []
        unchanged: list[str] = []
        missing_deployments: list[str] = []
        for svc_ref, dep_name in service_map:
            artifact = verified.service_for_ref(svc_ref)
            if artifact is None:
                raise PlanError(f"verified release does not declare service {svc_ref}")
            if dep_name not in deployment_summaries:
                missing_deployments.append(dep_name)
                continue
            dep_id, runtime_state, runtime_image = deployment_summaries[dep_name]
            current_image, auto_update, poll_for_updates = client.get_deployment_state(dep_id, jwt)
            needs_config_update = (
                current_image != artifact.image
                or auto_update
                or poll_for_updates
            )
            runtime_drifted = (
                (runtime_state is not None and runtime_state != "running")
                or (runtime_image is not None and runtime_image != artifact.image)
            )
            needs_deploy = needs_config_update or runtime_drifted or dep_name in pending
            if not needs_deploy:
                unchanged.append(dep_name)
                continue
            if not dry_run:
                pending.add(dep_name)
                _persist_state(
                    checked_at=int(time.time()) if now_fn is None else int(now_fn()),
                    converged_items=converged,
                    pending_items=pending,
                )
                if needs_config_update:
                    client.update_deployment_image(dep_id, artifact.image, jwt)
                client.deploy_and_wait(dep_id, jwt)
                pending.discard(dep_name)
            converged.append(
                {
                    "service_ref": svc_ref,
                    "deployment": dep_name,
                    "from": current_image,
                    "to": artifact.image,
                }
            )

        checked_at = int(time.time()) if now_fn is None else int(now_fn())
        if not dry_run:
            _persist_state(
                checked_at=checked_at,
                converged_items=converged,
                pending_items=pending,
            )
            if converged and history_path is not None:
                _append_history(
                    history_path,
                    {
                        "ts": checked_at,
                        "release_id": verified.release_id,
                        "suite_release_sha256": verified.document_sha256,
                        "signer_key_id": verified.signer_key_id,
                        "converged": converged,
                    },
                )

        if dry_run:
            status_str = "dry_run_ok"
        elif converged:
            status_str = "converged"
        elif from_304_cache:
            status_str = "unchanged_etag"
        else:
            status_str = "up_to_date"

        return {
            "status": status_str,
            "tag_name": tag_name,
            "release_id": verified.release_id,
            "suite_release_sha256": verified.document_sha256,
            "published_at": verified.published_at,
            "signer_key_id": verified.signer_key_id,
            "converged": converged,
            "unchanged": unchanged,
            "missing_deployments": missing_deployments,
            "gateway_release_image": (
                gateway_artifact.image if gateway_artifact is not None else None
            ),
            "dry_run": dry_run,
        }


@dataclass(frozen=True)
class ReconcileTimerSpec:
    """Declarative specification for rootless systemd user reconciliation timer units."""

    fleet_manager_bin: str
    pubkeys_path: str
    state_path: str
    history_path: str
    komodo_url: str = DEFAULT_KOMODO_URL
    releases_url: str = DEFAULT_RELEASES_URL
    tag_prefix: str = "suite-oci-"
    on_boot_sec: str = "2m"
    on_unit_active_sec: str = "5m"
    randomized_delay_sec: str = "15s"
    admin_username_secret: str = DEFAULT_ADMIN_USERNAME_SECRET
    admin_password_secret: str = DEFAULT_ADMIN_PASSWORD_SECRET
    service_map: tuple[tuple[str, str], ...] = DEFAULT_SERVICE_MAP
    unit_name: str = "fleet-reconcile"


def render_reconcile_timer_units(spec: ReconcileTimerSpec) -> dict[str, str]:
    """Deterministically render ``<unit>.service`` and ``<unit>.timer`` systemd user units."""
    identifier(spec.unit_name, "reconcile timer unit_name")
    fm_bin = _validate_abs_posix(spec.fleet_manager_bin, "fleet_manager_bin")
    pubkeys = _validate_abs_posix(spec.pubkeys_path, "pubkeys_path")
    state = _validate_abs_posix(spec.state_path, "state_path")
    history = _validate_abs_posix(spec.history_path, "history_path")
    komodo_url = _validate_komodo_url(spec.komodo_url)
    releases_url = _validate_https_url(spec.releases_url, "releases_url")
    if not _TAG_PREFIX_RE.fullmatch(spec.tag_prefix):
        raise PlanError("tag_prefix must be a bounded identifier prefix")
    on_boot = _validate_systemd_interval(spec.on_boot_sec, "on_boot_sec")
    on_active = _validate_systemd_interval(spec.on_unit_active_sec, "on_unit_active_sec")
    rand_delay = _validate_systemd_interval(spec.randomized_delay_sec, "randomized_delay_sec")
    for secret_label, secret_name in (
        ("admin_username_secret", spec.admin_username_secret),
        ("admin_password_secret", spec.admin_password_secret),
    ):
        if not _SECRET_NAME_RE.fullmatch(secret_name):
            raise PlanError(f"{secret_label} must be a bounded Podman secret name")

    exec_parts = [
        fm_bin,
        "komodo-reconcile",
        "--pubkeys",
        pubkeys,
        "--state-file",
        state,
        "--history-file",
        history,
        "--komodo-url",
        komodo_url,
        "--releases-url",
        releases_url,
        "--tag-prefix",
        spec.tag_prefix,
        "--admin-username-secret",
        spec.admin_username_secret,
        "--admin-password-secret",
        spec.admin_password_secret,
    ]
    for svc_ref, dep_name in spec.service_map:
        if not _REL_SERVICE_REF_RE.fullmatch(svc_ref) or not _DEPLOYMENT_NAME_RE.fullmatch(dep_name):
            raise PlanError("invalid service_map entry in ReconcileTimerSpec")
        exec_parts.extend(["--service-map", f"{svc_ref}={dep_name}"])

    service_unit = "\n".join(
        [
            "# Managed by fleet-manager render-reconcile-timer; do not edit by hand.",
            "[Unit]",
            "Description=Fail-closed signed OCI suite release reconciler for Komodo Core",
            "After=network-online.target komodo-core.service",
            "Wants=komodo-core.service",
            "",
            "[Service]",
            "Type=oneshot",
            "ExecStart=" + " ".join(_systemd_escape_arg(part) for part in exec_parts),
            "",
        ]
    )
    timer_unit = "\n".join(
        [
            "# Managed by fleet-manager render-reconcile-timer; do not edit by hand.",
            "[Unit]",
            f"Description=Bounded {on_active} Komodo fleet reconciliation timer",
            "",
            "[Timer]",
            f"OnBootSec={on_boot}",
            f"OnUnitActiveSec={on_active}",
            f"RandomizedDelaySec={rand_delay}",
            "Persistent=true",
            "",
            "[Install]",
            "WantedBy=timers.target",
            "",
        ]
    )
    return {
        f"{spec.unit_name}.service": service_unit,
        f"{spec.unit_name}.timer": timer_unit,
    }


def write_reconcile_timer_units(
    spec: ReconcileTimerSpec,
    output_dir: Path,
) -> dict[str, Any]:
    """Render and atomically write reconcile systemd user units into ``output_dir``."""
    units = render_reconcile_timer_units(spec)
    output_dir.mkdir(parents=True, exist_ok=True)
    written: dict[str, str] = {}
    for filename, content in sorted(units.items()):
        target = output_dir / filename
        tmp = target.with_name(f".{filename}.{os.getpid()}.tmp")
        try:
            tmp.write_text(content, encoding="utf-8")
            os.replace(tmp, target)
        except OSError:
            tmp.unlink(missing_ok=True)
            raise PlanError(f"failed to write systemd unit {filename}") from None
        written[filename] = str(target)
    integer(len(written), "written unit count", minimum=2, maximum=2)
    return {
        "schema": "fleet-manager.reconcile-timer-units",
        "version": 1,
        "unit_name": spec.unit_name,
        "output_dir": str(output_dir),
        "units": written,
    }
