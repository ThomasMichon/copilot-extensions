"""Controlled TLS-feed checks; no live feed or production installation."""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing import Any, BinaryIO, Callable, Protocol
    from pathlib import Path
    class _PrivateRoot(Protocol):
        def __call__(self, parent: Path, *, name: str = "inputs") -> Path: ...

from typing import BinaryIO

from typing import cast



from typing import ContextManager, Iterator, IO
from types import ModuleType

if TYPE_CHECKING:
    from installer_wheel_snapshot import WheelSnapshot
    from installer_wheel_acquisition import AcquiredWheels
    from installer_wheel_acquisition import AdmittedRetainedWheels

from typing import Callable

from typing import Any

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import importlib.util
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import ssl
import subprocess
import sys
import threading
import time
from urllib.error import URLError
from urllib.request import Request

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "libs" / "installer-engine"))
import installer_dependency_policy as policy
import installer_wheel_acquisition as acquisition

CERTIFICATE = Path(__file__).with_name("fixtures") / "wheel-feed-localhost.pem"
IDENTITY = "sha256:" + "a" * 64
POLICY = "sha256:" + "b" * 64
FILENAME = "fixture-1.0-py3-none-any.whl"
DATA = b"selected synthetic archive bytes"
EXPECTED = {
    "name": "fixture", "version": "1.0", "filename": FILENAME,
    "sha256": "sha256:" + hashlib.sha256(DATA).hexdigest(), "requires_python": ">=3.9",
}


@pytest.fixture
def feeds() -> Iterator[Callable[..., dict[str, Any]]]:
    owned = []

    def create(*, certificate: Path=CERTIFICATE) -> dict[str, Any]:
        state: dict[str, Any] = {"routes": {}, "requests": []}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.respond(head=False)

            def do_HEAD(self) -> None:
                self.respond(head=True)

            def respond(self, *, head: bool) -> None:
                state["requests"].append((self.path, dict(self.headers)))
                if state.get("authorize") and not state["authorize"](self.headers):
                    self.send_response(401)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                route = state["routes"].get(self.path)
                if callable(route):
                    route(self)
                    return
                status, headers, body = route or (404, {}, b"")
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if not head:
                    self.wfile.write(body)

            def log_message(self, *_arguments: object) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificate)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        state["origin"] = f"https://127.0.0.1:{server.server_port}"
        owned.append((server, thread))
        return state

    yield create
    for server, thread in reversed(owned):
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()


def listed(*, url: str | None=None, **changes: object) -> dict[str, Any]:
    return {
        "filename": FILENAME, "url": url or "/files/" + FILENAME,
        "hashes": {"sha256": EXPECTED["sha256"].removeprefix("sha256:")},
        "requires-python": ">=3.9", "upload-time": "2020-01-01T00:00:00Z", "yanked": False,
        **changes,
    }


def project(state: dict[str, Any], entries: list[Any] | None=None) -> bytes:
    body = json.dumps({
        "meta": {"api-version": "1.1"}, "name": "fixture",
        "files": entries if entries is not None else [listed()],
    }).encode()
    state["routes"]["/simple/fixture/"] = (
        200, {"Content-Type": "application/vnd.pypi.simple.v1+json"}, body,
    )
    state["routes"]["/files/" + FILENAME] = (200, {}, DATA)
    return body


def limits(**changes: Any) -> acquisition.AcquisitionLimits:
    return replace(acquisition.AcquisitionLimits(
        max_packages=3, max_requests=10, max_redirects=5,
        max_candidates_per_project=10, max_index_bytes=4096,
        max_total_metadata_bytes=8192, max_wheel_bytes=4096,
        max_closure_bytes=8192, max_temporary_bytes=1 << 20,
    ), **changes)


def _load_fixture_module(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Fixture module cannot be loaded: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def worker_procutil() -> ModuleType:
    name = "_wheel_acquisition_test_procutil"
    if name not in sys.modules:
        _load_fixture_module(
            name, Path(__file__).resolve().parents[1] / "libs" / "agent-procutil" / "src" / "agent_procutil" / "__init__.py",
        )
    return sys.modules[name]


def acquisition_arguments(state: dict[str, Any]) -> dict[str, Any]:
    return {
        "feeds": (acquisition.WheelFeed(IDENTITY, state["origin"] + "/simple"),),
        "download_origins": (), "cutoffs": {"fixture": datetime(2025, 1, 1, tzinfo=timezone.utc)},
        "policy_id": POLICY, "limits": limits(), "deadline": time.monotonic() + 10,
        "ssl_context": ssl.create_default_context(cafile=str(CERTIFICATE)), "proxies": {},
        "procutil": worker_procutil(),
    }


def acquire(state: dict[str, Any], **changes: Any) -> ContextManager[AcquiredWheels]:
    expected = changes.pop("expected", [EXPECTED])
    return acquisition.acquire_wheel_inputs(expected, **(acquisition_arguments(state) | changes))


@contextmanager
def retained_wheel(tmp_path: Path) -> Iterator[WheelSnapshot]:
    source = tmp_path / FILENAME
    source.write_bytes(DATA)
    with acquisition.retain_wheel_inputs(
        {FILENAME: source}, {FILENAME: EXPECTED["sha256"]},
        max_wheels=1, max_archive_bytes=4096, max_total_bytes=4096,
        max_snapshot_bytes=4096, deadline=time.monotonic() + 30,
    ) as snapshot:
        yield snapshot


def admit_retained(state: dict[str, Any], snapshot: WheelSnapshot, **changes: Any) -> ContextManager[AdmittedRetainedWheels]:
    expected = changes.pop("expected", [EXPECTED])
    return acquisition.admit_retained_wheel_inputs(
        expected, snapshot=snapshot, **(acquisition_arguments(state) | changes),
    )


def test_retained_bytes_are_admitted_by_current_feed_without_wheel_download(feeds: Callable[..., dict[str, Any]], tmp_path: Path) -> None:
    state = feeds()
    metadata = project(state)
    with retained_wheel(tmp_path) as snapshot, admit_retained(state, snapshot) as admitted:
        assert admitted.snapshot.paths == snapshot.paths
        assert admitted.snapshot.archives[FILENAME] is snapshot.archives[FILENAME]
        admitted.snapshot.verify()
        evidence = admitted.evidence()
        assert evidence["schema"] == "copilot-extensions.retained-wheel-feed-admission"
        assert evidence["version"] == 1 and evidence["policy_id"] == POLICY
        assert evidence["metadata_bytes"] == len(metadata)
        assert evidence["downloaded_wheel_bytes"] == 0
        assert evidence["retained_wheel_bytes"] == len(DATA)
        assert evidence["request_count"] == 1
        assert evidence["temporary_highwater_bytes"] == evidence["control_bytes"] + len(DATA)
        assert evidence["files"][0]["sha256"] == EXPECTED["sha256"]
        assert evidence["files"][0]["feed"] == IDENTITY
        assert b"127.0.0.1" not in admitted.evidence_json
    assert [path for path, _ in state["requests"]] == ["/simple/fixture/"]


def test_retained_byte_identity_and_storage_refusals_precede_network(feeds: Callable[..., dict[str, Any]], tmp_path: Path) -> None:
    state = feeds()
    project(state)
    with retained_wheel(tmp_path) as snapshot:
        for changes in (
            {"expected": [EXPECTED | {"sha256": "sha256:" + "f" * 64}]},
            {"limits": limits(max_wheel_bytes=len(DATA) - 1)},
            {"limits": limits(max_closure_bytes=len(DATA) - 1)},
            {"limits": limits(max_temporary_bytes=len(DATA))},
        ):
            with pytest.raises(acquisition.WheelError), admit_retained(state, snapshot, **changes):
                pytest.fail("unselected or over-budget bytes were admitted")
    assert not state["requests"]


@pytest.mark.parametrize("entry", [
    {"yanked": True}, {"withdrawn": True},
    {"hashes": {"sha256": "f" * 64}},
    {"url": "http://127.0.0.1:9/file.whl"},
    {"url": "https://other.invalid/file.whl"},
])
def test_retained_bytes_cannot_bypass_feed_policy(feeds: Callable[..., dict[str, Any]], tmp_path: Path, entry: dict[str, Any]) -> None:
    state = feeds()
    project(state, [listed(**entry)])
    with retained_wheel(tmp_path) as snapshot:
        with pytest.raises(acquisition.WheelError), admit_retained(
            state, snapshot, download_origins=("https://permitted.invalid",),
        ):
            pytest.fail("ineligible retained bytes were admitted")
    assert [path for path, _ in state["requests"]] == ["/simple/fixture/"]


def test_first_owning_feed_still_controls_retained_bytes(feeds: Callable[..., dict[str, Any]], tmp_path: Path) -> None:
    first, second = feeds(), feeds()
    project(first, [listed(yanked=True)])
    project(second)
    options: dict[str, Any] = {
        "feeds": (
            acquisition.WheelFeed(IDENTITY, first["origin"] + "/simple"),
            acquisition.WheelFeed("sha256:" + "c" * 64, second["origin"] + "/simple"),
        ),
    }
    with retained_wheel(tmp_path) as snapshot:
        with pytest.raises(acquisition.AcquisitionUnavailable), admit_retained(first, snapshot, **options):
            pytest.fail("later feed replaced the first owner's refusal")
    assert len(first["requests"]) == 1 and not second["requests"]


def test_retained_bytes_remain_held_through_admission(feeds: Callable[..., dict[str, Any]], tmp_path: Path) -> None:
    state = feeds()
    project(state)
    with pytest.raises((ValueError, PermissionError), match="changed|digest|denied"):
        with retained_wheel(tmp_path) as snapshot, admit_retained(state, snapshot):
            path = snapshot.paths[FILENAME]
            path.chmod(0o600)
            path.write_bytes(b"changed")


def test_retained_admission_deadline_bounds_consumption(feeds: Callable[..., dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = feeds()
    project(state)
    deadline = time.monotonic() + 10
    with retained_wheel(tmp_path) as snapshot:
        with pytest.raises(acquisition.WheelError, match="deadline"):
            with admit_retained(state, snapshot, deadline=deadline):
                monkeypatch.setattr(acquisition.time, "monotonic", lambda: deadline + 1)


def test_retained_admission_deadline_interrupts_snapshot_reads(feeds: Callable[..., dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = feeds()
    project(state)
    clock = [time.monotonic()]
    deadline = clock[0] + 10
    reads = []
    with retained_wheel(tmp_path) as snapshot:
        class SlowStream:
            def __getattr__(self, name: str) -> Any:
                return getattr(snapshot.archives[FILENAME], name)

            def read(self, size: int) -> bytes:
                reads.append(size)
                result = snapshot.archives[FILENAME].read(size)
                clock[0] = deadline + 1
                return result

        slow = replace(snapshot, archives={FILENAME: cast(BinaryIO, SlowStream())})
        with monkeypatch.context() as patch:
            patch.setattr(acquisition.time, "monotonic", lambda: clock[0])
            with pytest.raises(acquisition.WheelError, match="deadline"):
                with admit_retained(state, slow, deadline=deadline):
                    pytest.fail("expired snapshot reached feed admission")
    assert len(reads) == 1 and not state["requests"]


def test_snapshot_deadline_bounds_a_stalled_retained_feed_worker(feeds: Callable[..., dict[str, Any]], tmp_path: Path) -> None:
    state = feeds()
    metadata = project(state)
    started, release = threading.Event(), threading.Event()

    def stall(handler: BaseHTTPRequestHandler) -> None:
        started.set()
        release.wait(5)
        try:
            handler.send_response(200)
            handler.send_header("Content-Type", "application/vnd.pypi.simple.v1+json")
            handler.send_header("Content-Length", str(len(metadata)))
            handler.end_headers()
            handler.wfile.write(metadata)
        except OSError:
            pass

    state["routes"]["/simple/fixture/"] = stall
    with retained_wheel(tmp_path) as snapshot:
        shorter = replace(snapshot, _deadline=time.monotonic() + 2)
        before = time.monotonic()
        try:
            with pytest.raises(acquisition.WheelError, match="deadline"):
                with admit_retained(state, shorter, deadline=time.monotonic() + 10):
                    pytest.fail("stalled feed outlived snapshot custody")
        finally:
            release.set()
        assert started.is_set() and time.monotonic() - before < 4


@pytest.mark.parametrize("certificate", [
    CERTIFICATE, CERTIFICATE.with_name("wheel-feed-localhost-leaf.pem"),
])
def test_real_tls_acquisition_retains_exact_bytes_and_policy_facts(feeds: Callable[..., dict[str, Any]], certificate: Path) -> None:
    state = feeds(certificate=certificate)
    metadata = project(state)
    with acquire(state) as result:
        paths = tuple(result.snapshot.paths.values())
        assert result.snapshot.archives[FILENAME].read() == DATA
        result.snapshot.verify()
        evidence = result.evidence()
        assert evidence["policy_id"] == POLICY
        assert evidence["metadata_bytes"] == len(metadata)
        assert evidence["wheel_bytes"] == len(DATA)
        assert evidence["request_count"] == 2
        assert evidence["files"][0]["feed"] == IDENTITY
        assert evidence["files"][0]["sha256"] == EXPECTED["sha256"]
        assert evidence["files"][0]["uploaded"] == "2020-01-01T00:00:00+00:00"
        assert b"127.0.0.1" not in result.evidence_json
    assert all(not path.exists() for path in paths)
    assert [path for path, _ in state["requests"]] == ["/simple/fixture/", "/files/" + FILENAME]


def test_real_tls_request_recovers_from_one_reset_before_headers(feeds: Callable[..., dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    state = feeds()
    metadata = project(state)
    feed = acquisition.WheelFeed(IDENTITY, state["origin"] + "/simple")
    client = acquisition._Client(
        limits(), time.monotonic() + 10, ssl.create_default_context(cafile=str(CERTIFICATE)), {},
    )
    actual_open = client.opener.open
    calls = []

    def open_request(request: Request, *, timeout: float) -> IO[bytes]:
        calls.append(request.full_url)
        if len(calls) == 1:
            raise URLError(ConnectionResetError(10054, "fixture reset"))
        return cast(IO[bytes], actual_open(request, timeout=timeout))

    monkeypatch.setattr(client.opener, "open", open_request)
    response, _location, chain = client.request(
        state["origin"] + "/simple/fixture/", feed, None, "application/json", index=True,
    )
    try:
        content, _digest, size = client.read(response, 4096)
    finally:
        response.close()
    assert content == metadata and size == len(metadata)
    assert calls == [calls[0], calls[0]]
    assert client.requests == 2 and len(chain) == 1
    assert [path for path, _ in state["requests"]] == ["/simple/fixture/"]


def parallel_projects(state: dict[str, Any], count: int=2) -> tuple[list[dict[str, str]], dict[str, datetime]]:
    expected = []
    for index in range(count):
        item = {
            **EXPECTED, "name": f"fixture{index}",
            "filename": f"fixture{index}-1.0-py3-none-any.whl",
        }
        expected.append(item)
        metadata = json.dumps({
            "meta": {"api-version": "1.1"}, "name": item["name"],
            "files": [listed(filename=item["filename"], url="/files/" + item["filename"])],
        }).encode()
        state["routes"]["/simple/" + item["name"] + "/"] = (
            200, {"Content-Type": "application/vnd.pypi.simple.v1+json"}, metadata,
        )
        state["routes"]["/files/" + item["filename"]] = (200, {}, DATA)
    return expected, {item["name"]: datetime(2025, 1, 1, tzinfo=timezone.utc) for item in expected}


def test_real_parallel_transfers_overlap_and_keep_selected_evidence_order(feeds: Callable[..., dict[str, Any]]) -> None:
    state = feeds()
    expected, cutoffs = parallel_projects(state)
    barrier = threading.Barrier(2)
    completed = []

    def download(handler: BaseHTTPRequestHandler) -> None:
        barrier.wait(timeout=3)
        if handler.path.endswith(expected[0]["filename"]):
            time.sleep(0.1)
        handler.send_response(200)
        handler.send_header("Content-Length", str(len(DATA)))
        handler.end_headers()
        handler.wfile.write(DATA)
        completed.append(handler.path)

    for item in expected:
        state["routes"]["/files/" + item["filename"]] = download
    with acquire(state, expected=expected, cutoffs=cutoffs, limits=limits(max_workers=2)) as result:
        assert [item["filename"] for item in result.evidence()["files"]] == [
            item["filename"] for item in expected
        ]
        assert result.evidence()["request_count"] == 4
        paths = tuple(result.snapshot.paths.values())
        assert all(path.read_bytes() == DATA for path in paths)
    assert completed[0].endswith(expected[1]["filename"])
    assert all(not path.exists() for path in paths)


@pytest.mark.parametrize("maximum,accepted", [(3, False), (4, True)])
def test_parallel_requests_share_one_inclusive_budget(feeds: Callable[..., dict[str, Any]], maximum: int, accepted: bool) -> None:
    state = feeds()
    expected, cutoffs = parallel_projects(state)
    options: dict[str, Any] = dict(
        expected=expected, cutoffs=cutoffs,
        limits=limits(max_workers=2, max_requests=maximum),
    )
    if accepted:
        with acquire(state, **options) as result:
            assert result.evidence()["request_count"] == maximum
    else:
        with pytest.raises(acquisition.WheelError, match="request budget"):
            with acquire(state, **options):
                pytest.fail("parallel requests multiplied the aggregate limit")
    assert len(state["requests"]) <= maximum


@pytest.mark.parametrize("kind", ["metadata", "wheels", "redirects"])
@pytest.mark.parametrize("accepted", [False, True])
def test_parallel_transfers_share_aggregate_byte_and_redirect_budgets(feeds: Callable[..., dict[str, Any]], kind: str, accepted: bool) -> None:
    state = feeds()
    expected, cutoffs = parallel_projects(state)
    if kind == "metadata":
        maximum = sum(len(state["routes"]["/simple/" + item["name"] + "/"][2]) for item in expected)
        changes = {"max_total_metadata_bytes": maximum - int(not accepted)}
        counter = "metadata_bytes"
    elif kind == "wheels":
        maximum = len(DATA) * len(expected)
        changes = {"max_closure_bytes": maximum - int(not accepted)}
        counter = "wheel_bytes"
    else:
        maximum = 2
        changes = {"max_redirects": maximum - int(not accepted)}
        counter = "redirect_count"
        for item in expected:
            state["routes"]["/files/" + item["filename"]] = (
                302, {"Location": "/redirected/" + item["filename"]}, b"",
            )
            state["routes"]["/redirected/" + item["filename"]] = (200, {}, DATA)
    options: dict[str, Any] = dict(expected=expected, cutoffs=cutoffs, limits=limits(max_workers=2, **changes))
    if accepted:
        with acquire(state, **options) as result:
            assert result.evidence()[counter] == maximum
    else:
        with pytest.raises(acquisition.WheelError, match="budget"):
            with acquire(state, **options):
                pytest.fail("parallel transfers multiplied an aggregate budget")


def test_parallel_digest_failure_settles_a_peer_before_releasing_private_inputs(feeds: Callable[..., dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    state = feeds()
    expected, cutoffs = parallel_projects(state)
    barrier = threading.Barrier(2)
    peer_finished = threading.Event()
    roots = []
    temporary = policy._temporary_inputs

    @contextmanager
    def tracked(parent: Path | None) -> Iterator[str]:
        with temporary(parent) as root:
            roots.append(Path(root))
            yield root

    def download(handler: BaseHTTPRequestHandler) -> None:
        barrier.wait(timeout=3)
        peer = handler.path.endswith(expected[1]["filename"])
        body = DATA if peer else b"x" * len(DATA)
        try:
            handler.send_response(200)
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            if peer:
                time.sleep(0.15)
            handler.wfile.write(body)
        except OSError:
            pass
        finally:
            if peer:
                peer_finished.set()

    for item in expected:
        state["routes"]["/files/" + item["filename"]] = download
    monkeypatch.setattr(policy, "_temporary_inputs", tracked)
    with pytest.raises(acquisition.WheelError, match="digest"):
        with acquire(state, expected=expected, cutoffs=cutoffs, limits=limits(max_workers=2)):
            pytest.fail("one successful peer concealed a changed wheel")
    assert peer_finished.wait(timeout=2)
    assert roots and all(not root.exists() for root in roots)


def test_html_metadata_preserves_hash_upload_time_and_python_hint(feeds: Callable[..., dict[str, Any]]) -> None:
    state = feeds()
    project(state)
    digest = EXPECTED["sha256"].removeprefix("sha256:")
    body = (
        f'<a href="/files/{FILENAME}#sha256={digest}" data-upload-time="2020-01-01T00:00:00Z" '
        f'data-requires-python="&gt;=3.9">{FILENAME}</a>'
    ).encode()
    state["routes"]["/simple/fixture/"] = (200, {"Content-Type": "text/html"}, body)
    with acquire(state) as result:
        assert result.snapshot.archives[FILENAME].read() == DATA


@pytest.mark.parametrize("change,message,error", [
    ({"yanked": True}, "refused", acquisition.AcquisitionUnavailable),
    ({"yanked": "withdrawn by owner"}, "refused", acquisition.AcquisitionUnavailable),
    ({"withdrawn": True}, "refused", acquisition.AcquisitionUnavailable),
    ({"upload-time": "2030-01-01T00:00:00Z"}, "seasoning", acquisition.AcquisitionUnavailable),
    ({"upload-time": None}, "upload time", ValueError),
    ({"upload-time": "2020-01-01"}, "upload time", ValueError),
    ({"hashes": {"sha256": "0" * 64}}, "digest", ValueError),
    ({"requires-python": ">=9"}, "Python hint", ValueError),
])
def test_file_admission_refusals_precede_wheel_download(feeds: Callable[..., dict[str, Any]], change: dict[str, Any], message: str, error: type[Exception]) -> None:
    state = feeds()
    project(state, [listed(**change)])
    with pytest.raises(error, match=message):
        with acquire(state):
            pytest.fail("refused file was acquired")
    assert len(state["requests"]) == 1


@pytest.mark.parametrize("route", ["link", "redirect"])
def test_explicit_download_restriction_refuses_other_origins_before_request(feeds: Callable[..., dict[str, Any]], route: str) -> None:
    state, untrusted = feeds(), feeds()
    location = untrusted["origin"] + "/files/" + FILENAME + "?signature=synthetic-private-value"
    project(state)
    if route == "link":
        project(state, [listed(url=location)])
    elif route == "redirect":
        state["routes"]["/files/" + FILENAME] = (
            302, {"Location": location}, b"",
        )
    with pytest.raises(ValueError, match="source trust") as error:
        with acquire(state, download_origins=(state["origin"],)):
            pytest.fail("untrusted endpoint was reached")
    assert untrusted["requests"] == []
    assert untrusted["origin"] in str(error.value)
    assert "synthetic-private-value" not in str(error.value)
    assert FILENAME not in str(error.value)


@pytest.mark.parametrize("index_redirect", [False, True])
def test_feed_delegates_https_delivery_without_origin_list_or_credential_forwarding(feeds: Callable[..., dict[str, Any]], index_redirect: bool) -> None:
    state, delegated, storage = feeds(), feeds(), feeds()
    signature = "synthetic-private-value"
    location = delegated["origin"] + "/files/" + FILENAME + "?signature=" + signature
    if index_redirect:
        project(delegated, [listed(url=location)])
        state["routes"]["/simple/fixture/"] = (
            302, {"Location": delegated["origin"] + "/simple/fixture/"}, b"",
        )
    else:
        project(state, [listed(url=location)])
    delegated["routes"]["/files/" + FILENAME + "?signature=" + signature] = (
        307, {"Location": storage["origin"] + "/files/" + FILENAME}, b"",
    )
    storage["routes"]["/files/" + FILENAME] = (200, {}, DATA)
    credential = "synthetic-test-header"
    feed = acquisition.WheelFeed(
        IDENTITY, state["origin"] + "/simple", (("Authorization", credential),),
    )
    with acquire(state, feeds=(feed,)) as result:
        paths = tuple(result.snapshot.paths.values())
        assert result.snapshot.archives[FILENAME].read() == DATA
        assert result.evidence()["redirect_count"] == 1 + int(index_redirect)
        assert result.evidence()["files"][0]["feed"] == IDENTITY
        assert credential.encode() not in result.evidence_json
        assert signature.encode() not in result.evidence_json
        assert b"127.0.0.1" not in result.evidence_json
    assert all(not path.exists() for path in paths)
    assert all(headers.get("Authorization") == credential for _, headers in state["requests"])
    assert delegated["requests"] and storage["requests"]
    assert all("Authorization" not in headers for _, headers in (
        delegated["requests"] + storage["requests"]
    ))


@pytest.mark.parametrize("route", ["index", "artifact"])
@pytest.mark.parametrize("location", ["http://127.0.0.1:9/file", "file:///untrusted.whl"])
def test_delegated_redirect_refuses_downgrade_and_non_https_before_request(feeds: Callable[..., dict[str, Any]], route: str, location: str) -> None:
    state = feeds()
    project(state)
    path = "/simple/fixture/" if route == "index" else "/files/" + FILENAME
    state["routes"][path] = (302, {"Location": location}, b"")
    with pytest.raises(acquisition.WheelError, match="HTTPS location"):
        with acquire(state):
            pytest.fail("unsafe delegated redirect admitted")
    assert len(state["requests"]) == (1 if route == "index" else 2)


def test_delegated_index_redirect_cannot_substitute_public_registry(feeds: Callable[..., dict[str, Any]]) -> None:
    state = feeds()
    state["routes"]["/simple/fixture/"] = (
        302, {"Location": "https://pypi.org/simple/fixture/"}, b"",
    )
    with pytest.raises(acquisition.WheelError, match="public package index"):
        with acquire(state):
            pytest.fail("public registry substituted for configured feed")
    assert len(state["requests"]) == 1


def test_explicit_download_origin_allows_redirect_without_forwarding_credentials(feeds: Callable[..., dict[str, Any]]) -> None:
    state, download = feeds(), feeds()
    project(state)
    download["routes"]["/files/" + FILENAME] = (200, {}, DATA)
    state["routes"]["/files/" + FILENAME] = (
        307, {"Location": download["origin"] + "/files/" + FILENAME}, b"",
    )
    fake = "synthetic-test-header"
    feed = acquisition.WheelFeed(IDENTITY, state["origin"] + "/simple", (("Authorization", fake),))
    with acquire(
        state, feeds=(feed,), download_origins=(download["origin"],),
    ) as result:
        assert result.snapshot.archives[FILENAME].read() == DATA
        assert fake.encode() not in result.evidence_json
    assert all(headers.get("Authorization") == fake for _, headers in state["requests"])
    assert all("Authorization" not in headers for _, headers in download["requests"])


@pytest.mark.parametrize("route", ["link", "index-redirect", "chain", "insecure", "loop", "digest"])
def test_feed_delegation_follows_only_https_locations_with_existing_bounds(feeds: Callable[..., dict[str, Any]], route: str) -> None:
    state, foreign = feeds(), feeds()
    project(state)
    project(foreign)
    location = foreign["origin"] + "/files/" + FILENAME
    expected_error = None
    if route == "link":
        project(state, [listed(url=location)])
    elif route == "index-redirect":
        state["routes"]["/simple/fixture/"] = (
            302, {"Location": foreign["origin"] + "/simple/fixture/"}, b"",
        )
    elif route == "chain":
        state["routes"]["/files/" + FILENAME] = (302, {"Location": location}, b"")
        foreign["routes"]["/files/" + FILENAME] = (
            307, {"Location": state["origin"] + "/final.whl"}, b"",
        )
        state["routes"]["/final.whl"] = (200, {}, DATA)
    elif route == "insecure":
        state["routes"]["/files/" + FILENAME] = (
            302, {"Location": "http://127.0.0.1:9/file.whl"}, b"",
        )
        expected_error = "HTTPS location"
    elif route == "loop":
        state["routes"]["/files/" + FILENAME] = (
            302, {"Location": "/files/" + FILENAME}, b"",
        )
        expected_error = "redirect budget"
    else:
        project(state, [listed(url=location)])
        foreign["routes"]["/files/" + FILENAME] = (200, {}, b"incorrect bytes")
        expected_error = "digest"
    if expected_error is not None:
        with pytest.raises(ValueError, match=expected_error):
            with acquire(state):
                pytest.fail("feed delegation bypassed an existing safety boundary")
    else:
        with acquire(state) as result:
            assert result.snapshot.archives[FILENAME].read() == DATA
            assert result.evidence()["files"][0]["source_origins"]
        assert foreign["requests"]


@pytest.mark.parametrize("location", [
    "http://127.0.0.1:9/file.whl", "file:///untrusted.whl",
    "https://user:password@example.invalid/wheel.whl", "https://*.invalid/wheel.whl",
])
def test_unsafe_link_location_is_refused_before_request(feeds: Callable[..., dict[str, Any]], location: str) -> None:
    state = feeds()
    project(state, [listed(url=location)])
    with pytest.raises(ValueError, match="HTTPS location"):
        with acquire(state):
            pytest.fail("unsafe link reached transport")
    assert len(state["requests"]) == 1


@pytest.mark.parametrize("option,value,message", [
    ("max_requests", 1, "request budget"), ("max_index_bytes", 1, "byte budget"),
    ("max_total_metadata_bytes", 1, "byte budget"), ("max_wheel_bytes", len(DATA) - 1, "byte budget"),
    ("max_closure_bytes", len(DATA) - 1, "byte budget"),
    ("max_temporary_bytes", len(DATA) * 2 - 1, "storage"),
])
def test_independent_inclusive_budgets_refuse_and_clean_partial_inputs(
    feeds: Callable[..., dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, option: str, value: int, message: str,
) -> None:
    state = feeds()
    project(state)
    actual = cast("_PrivateRoot", getattr(policy, "_private_retained_root"))
    roots = []

    def private(path: Path) -> Path:
        roots.append(path)
        return actual(path)

    monkeypatch.setattr(policy, "_private_retained_root", private)
    with pytest.raises(ValueError, match=message):
        with acquire(state, limits=limits(**{option: value})):
            pytest.fail("over-budget input was admitted")
    assert roots and all(not path.exists() for path in roots)
    assert list(tmp_path.iterdir()) == []


def test_exact_metadata_wheel_and_double_copy_storage_limits_are_inclusive(feeds: Callable[..., dict[str, Any]]) -> None:
    state = feeds()
    metadata = project(state)
    with acquire(state, limits=limits(
        max_requests=2, max_candidates_per_project=1,
        max_index_bytes=len(metadata), max_total_metadata_bytes=len(metadata),
        max_wheel_bytes=len(DATA), max_closure_bytes=len(DATA),
    )) as result:
        assert result.snapshot.archives[FILENAME].read() == DATA


@pytest.mark.parametrize("entries,maximum,reason", [
    ([listed(), listed(filename="other.whl")], 1, "candidate budget exceeded for fixture: 2 > 1"),
    ([None], 10, "invalid entries for fixture"),
])
def test_index_budget_and_invalid_rows_are_distinct_refusals(feeds: Callable[..., dict[str, Any]], entries: list[Any], maximum: int, reason: str) -> None:
    state = feeds()
    project(state, entries)
    with pytest.raises(acquisition.WheelError, match=reason):
        with acquire(state, limits=limits(max_candidates_per_project=maximum)):
            pytest.fail("invalid or over-budget index reached its selected download")
    assert [path for path, _ in state["requests"]] == ["/simple/fixture/"]


def test_changed_download_digest_is_not_an_availability_failure(feeds: Callable[..., dict[str, Any]]) -> None:
    state = feeds()
    project(state)
    state["routes"]["/files/" + FILENAME] = (200, {}, b"changed bytes")
    with pytest.raises(acquisition.WheelError, match="digest") as failure:
        with acquire(state):
            pytest.fail("changed wheel admitted")
    assert not isinstance(failure.value, acquisition.AcquisitionUnavailable)


def test_expired_deadline_does_not_send_a_request(feeds: Callable[..., dict[str, Any]]) -> None:
    state = feeds()
    project(state)
    with pytest.raises(ValueError, match="deadline"):
        with acquire(state, deadline=time.monotonic() - 1):
            pytest.fail("expired acquisition admitted")
    assert not state["requests"]


def test_invalid_tls_trust_is_a_sanitized_refusal(feeds: Callable[..., dict[str, Any]]) -> None:
    state = feeds()
    project(state)
    with pytest.raises(ValueError, match="request failed") as failure:
        with acquire(state, ssl_context=ssl.create_default_context()):
            pytest.fail("untrusted TLS certificate admitted")
    assert "127.0.0.1" not in str(failure.value)
    assert not state["requests"]


def test_cancellation_during_consumption_settles_both_owned_input_contexts(feeds: Callable[..., dict[str, Any]]) -> None:
    state = feeds()
    project(state)
    with pytest.raises(KeyboardInterrupt):
        with acquire(state) as result:
            paths = tuple(result.snapshot.paths.values())
            raise KeyboardInterrupt
    assert all(not path.exists() for path in paths)


def test_storage_peak_counts_worker_control_and_exact_snapshot_copies(feeds: Callable[..., dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    state = feeds()
    content = b"x" * 131_072
    expected = EXPECTED | {"sha256": "sha256:" + hashlib.sha256(content).hexdigest()}
    metadata = project(state, [listed(hashes={"sha256": expected["sha256"][7:]})])
    state["routes"]["/files/" + FILENAME] = (200, {}, content)
    roots = []
    actual = cast("_PrivateRoot", getattr(policy, "_private_retained_root"))

    def private(path: Path) -> Path:
        roots.append(path)
        return actual(path)

    monkeypatch.setattr(policy, "_private_retained_root", private)
    budget = 2 * len(content)
    with acquire(state, expected=[expected], limits=limits(
        max_index_bytes=len(metadata), max_total_metadata_bytes=len(metadata),
        max_wheel_bytes=len(content), max_closure_bytes=len(content), max_temporary_bytes=budget,
    )) as result:
        actual_bytes = sum(path.stat().st_size for root in roots for path in root.rglob("*") if path.is_file())
        assert actual_bytes == result.evidence()["temporary_highwater_bytes"] == budget
        assert result.evidence()["control_bytes"] < len(content)
    with pytest.raises(ValueError, match="storage"):
        with acquire(state, expected=[expected], limits=limits(
            max_wheel_bytes=len(content), max_closure_bytes=len(content), max_temporary_bytes=budget - 1,
        )):
            pytest.fail("one byte below the exact storage peak was admitted")
    assert all(not root.exists() for root in roots)


@pytest.mark.parametrize("phase", ["headers", "body"])
def test_trickling_http_cannot_renew_the_whole_deadline(feeds: Callable[..., dict[str, Any]], phase: str) -> None:
    state = feeds()
    project(state)
    done = threading.Event()

    def trickle(handler: BaseHTTPRequestHandler) -> None:
        try:
            if phase == "headers":
                handler.wfile.write(b"HTTP/1.1 200 OK\r\n")
                handler.wfile.flush()
                for _ in range(40):
                    handler.wfile.write(b"X-Slow: value\r\n")
                    handler.wfile.flush()
                    time.sleep(0.2)
            else:
                handler.send_response(200)
                handler.send_header("Content-Length", str(len(DATA)))
                handler.end_headers()
                for value in DATA:
                    handler.wfile.write(bytes([value]))
                    handler.wfile.flush()
                    time.sleep(0.2)
        except OSError:
            pass
        finally:
            done.set()

    state["routes"]["/simple/fixture/" if phase == "headers" else "/files/" + FILENAME] = trickle
    started = time.monotonic()
    with pytest.raises(ValueError, match="deadline|timed out"):
        with acquire(state, deadline=started + 2):
            pytest.fail("trickling response extended the deadline")
    assert time.monotonic() - started < 5
    assert done.wait(2)


def _running(pid: int) -> bool:
    if os.name == "nt":
        import ctypes

        kernel = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel.OpenProcess(0x00100000, False, pid)
        if not handle:
            return False
        try:
            return cast(bool, kernel.WaitForSingleObject(handle, 0) == 258)
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_blocked_dns_worker_is_reaped_before_return_and_private_cleanup(
    feeds: Callable[..., dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = feeds()
    project(state)
    marker = tmp_path / "worker-pid"
    sources = acquisition._worker_sources()
    sources["installer_wheel_acquisition.py"] += (
        "\nimport socket\n"
        "def _blocked_dns(*args, **kwargs):\n"
        "    Path(" + repr(str(marker)) + ").write_text(str(os.getpid()))\n"
        "    time.sleep(30)\n"
        "socket.getaddrinfo = _blocked_dns\n"
    ).encode()
    monkeypatch.setattr(acquisition, "_worker_sources", lambda: sources)
    roots = []
    actual = cast("_PrivateRoot", getattr(policy, "_private_retained_root"))

    def private(path: Path) -> Path:
        roots.append(path)
        return actual(path)

    monkeypatch.setattr(policy, "_private_retained_root", private)
    started = time.monotonic()
    with pytest.raises(ValueError, match="deadline"):
        with acquire(state, deadline=started + 2):
            pytest.fail("blocked DNS outlived acquisition custody")
    assert marker.is_file()
    assert not _running(int(marker.read_text()))
    assert time.monotonic() - started < 5
    assert state["requests"] == []
    assert roots and all(not root.exists() for root in roots)


@pytest.mark.parametrize("entries,message,error", [
    ([listed(), listed()], "ambiguous", ValueError),
    ([listed(yanked=None)], "malformed", ValueError),
    ([listed(withdrawn="no")], "malformed", ValueError),
    ([], "unavailable", acquisition.AcquisitionUnavailable),
    ([listed(filename="another.whl")], "not listed", acquisition.AcquisitionUnavailable),
])
def test_ambiguous_or_refused_index_data_is_not_substituted(feeds: Callable[..., dict[str, Any]], entries: list[Any], message: str, error: type[Exception]) -> None:
    state = feeds()
    project(state, entries)
    with pytest.raises(error, match=message):
        with acquire(state):
            pytest.fail("bad selected-file metadata was substituted")
    assert len(state["requests"]) == 1


def test_first_index_ownership_does_not_search_a_later_compatible_file(feeds: Callable[..., dict[str, Any]]) -> None:
    first, second = feeds(), feeds()
    project(first, [listed(filename="fixture-2.0-py3-none-any.whl")])
    project(second)
    selected = (
        acquisition.WheelFeed(IDENTITY, first["origin"] + "/simple"),
        acquisition.WheelFeed("sha256:" + "c" * 64, second["origin"] + "/simple"),
    )
    with pytest.raises(acquisition.AcquisitionUnavailable, match="not listed"):
        with acquire(first, feeds=selected):
            pytest.fail("later index replaced the native owning index")
    assert len(first["requests"]) == 1 and second["requests"] == []


def test_long_selected_wheel_name_keeps_native_extended_path_custody(feeds: Callable[..., dict[str, Any]]) -> None:
    state = feeds()
    name = "fixture" + "x" * 190
    filename = name + "-1.0-py3-none-any.whl"
    expected = EXPECTED | {"name": name, "filename": filename}
    body = json.dumps({
        "meta": {"api-version": "1.1"}, "name": name,
        "files": [listed(filename=filename, url="/files/" + filename)],
    }).encode()
    state["routes"]["/simple/" + name + "/"] = (
        200, {"Content-Type": "application/vnd.pypi.simple.v1+json"}, body,
    )
    state["routes"]["/files/" + filename] = (200, {}, DATA)
    with acquire(state, expected=[expected], cutoffs={name: datetime(2025, 1, 1, tzinfo=timezone.utc)}) as result:
        path = result.snapshot.paths[filename]
        if os.name == "nt":
            assert len(str(path)) > 260
        assert result.snapshot.archives[filename].read() == DATA
        result.snapshot.verify()
    assert not path.exists()


@pytest.mark.parametrize("filename", ["NUL.whl", "CON.whl", "../escape.whl"])
def test_invalid_selected_paths_refuse_before_any_request(feeds: Callable[..., dict[str, Any]], filename: str) -> None:
    state = feeds()
    project(state)
    with pytest.raises(ValueError, match="exact file"):
        with acquire(state, expected=[EXPECTED | {"filename": filename}]):
            pytest.fail("invalid selected filename reached acquisition")
    assert state["requests"] == []


@pytest.mark.skipif(os.name != "nt", reason="native Windows windowless-parent observation")
def test_acquisition_console_workers_from_windowless_parent_surface_no_ui(feeds: Callable[..., dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = feeds()
    project(state)
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "libs" / "agent-procutil" / "src"))
    observer = _load_fixture_module(
        "_acquisition_window_observer",
        root / "libs" / "agent-procutil" / "tests" / "test_spawn_daemon_windows_integration.py",
    )
    procutil = worker_procutil()
    pythonw = procutil.windowless_python(sys.executable, require_windowless=True)
    script = tmp_path / "windowless-parent.py"
    result_path, workers_path = tmp_path / "result.json", tmp_path / "workers.jsonl"
    script.write_text("""
import importlib.util, json, pathlib, ssl, sys, time, traceback
spec = json.loads(sys.argv[1])
try:
    sys.path.insert(0, spec["engine"])
    import installer_wheel_acquisition as acquisition
    module_spec = importlib.util.spec_from_file_location(
        "_windowless_acquisition_procutil", pathlib.Path(spec["procutil"]),
    )
    assert module_spec is not None and module_spec.loader is not None
    procutil = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = procutil
    module_spec.loader.exec_module(procutil)
    sources = acquisition._worker_sources
    def observed_sources():
        result = sources()
        result["installer_wheel_acquisition.py"] += (
            "\\nwith Path(" + repr(spec["workers"]) + ").open('a') as output:\\n"
            "    output.write(json.dumps({'pid': os.getpid(), 'executable': sys.executable}) + '\\\\n')\\n"
        ).encode()
        return result
    acquisition._worker_sources = observed_sources
    cycles = 0
    for _ in range(2):
        with acquisition.acquire_wheel_inputs(
            spec["expected"], feeds=(acquisition.WheelFeed(spec["identity"], spec["origin"] + "/simple"),),
            download_origins=(), cutoffs={"fixture": acquisition.datetime(2025, 1, 1, tzinfo=acquisition.timezone.utc)},
            policy_id=spec["policy"], limits=acquisition.AcquisitionLimits(**spec["limits"]),
            deadline=time.monotonic() + 20, ssl_context=ssl.create_default_context(cafile=spec["certificate"]),
            proxies={}, procutil=procutil,
        ) as acquired:
            acquired.snapshot.verify()
        cycles += 1
    result = {"cycles": cycles}
except BaseException:
    result = {"error": traceback.format_exc()}
pathlib.Path(spec["result"]).write_text(json.dumps(result))
""", encoding="utf-8")
    specification = {
        "engine": str(root / "libs" / "installer-engine"),
        "procutil": str(Path(cast(str, procutil.__file__))), "workers": str(workers_path),
        "expected": [EXPECTED], "identity": IDENTITY, "origin": state["origin"],
        "policy": POLICY, "limits": vars(limits()), "certificate": str(CERTIFICATE),
        "result": str(result_path),
    }
    with observer._WindowObserver(*observer._configure_win32()) as windows:
        parent, job = procutil.spawn_sync_in_kill_on_close_job(
            [pythonw, "-I", "-S", "-B", str(script), json.dumps(specification)],
            env=os.environ.copy(), require_job=True, allow_breakaway=False,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            parent.communicate(timeout=50)
            assert parent.returncode == 0
        finally:
            job.terminate_and_wait(10)
            parent.wait(timeout=10)
    assert json.loads(result_path.read_text()) == {"cycles": 2}
    workers = [json.loads(line) for line in workers_path.read_text().splitlines()]
    assert len(workers) == 2 and all(Path(item["executable"]).name.lower() == "python.exe" for item in workers)
    assert all(not _running(item["pid"]) for item in workers)
    assert len(state["requests"]) == 4
    assert windows.surfaced == {} and windows.focus_changes == {}


def test_interleave_addrinfo_and_bounded_connect_failover(monkeypatch: pytest.MonkeyPatch) -> None:
    import socket as _socket

    v6_a = (_socket.AF_INET6, _socket.SOCK_STREAM, 6, "", ("2a04:4e42::1", 443, 0, 0))
    v6_b = (_socket.AF_INET6, _socket.SOCK_STREAM, 6, "", ("2a04:4e42::2", 443, 0, 0))
    v4_a = (_socket.AF_INET, _socket.SOCK_STREAM, 6, "", ("151.101.64.223", 443))
    v4_b = (_socket.AF_INET, _socket.SOCK_STREAM, 6, "", ("151.101.128.223", 443))
    assert acquisition._interleave_addrinfo([v6_a, v6_b, v4_a, v4_b]) == [v6_a, v4_a, v6_b, v4_b]
    assert acquisition._interleave_addrinfo([v4_a, v4_b]) == [v4_a, v4_b]

    attempts: list[tuple[Any, float | None]] = []
    closed: list[Any] = []
    wrapped: list[tuple[Any, str | None, float | None]] = []
    now = [100.0]
    v6_cost = [5.0]
    v4_cost = [1.0]
    dns_cost = [0.0]

    class _FakeSocket:
        def __init__(self, af: int, _t: int, _p: int) -> None:
            self.af = af
            self.timeout_val: float | None = None
            self.sa: Any = None

        def settimeout(self, val: float | None) -> None:
            self.timeout_val = val

        def bind(self, _addr: Any) -> None:
            pass

        def connect(self, sa: Any) -> None:
            self.sa = sa
            attempts.append((sa, self.timeout_val))
            if self.af == _socket.AF_INET6:
                now[0] += v6_cost[0]
                raise TimeoutError("ipv6 blackholed")
            now[0] += v4_cost[0]

        def close(self) -> None:
            closed.append(self.sa)

    class _FakeContext:
        def wrap_socket(self, sock: Any, *, server_hostname: str | None = None) -> Any:
            wrapped.append((sock.sa, server_hostname, sock.timeout_val))
            return sock

    def _fake_getaddrinfo(*_a: Any, **_kw: Any) -> list[Any]:
        now[0] += dns_cost[0]
        return [v6_a, v6_b, v4_a, v4_b]

    monkeypatch.setattr(acquisition.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(_socket, "getaddrinfo", _fake_getaddrinfo)
    monkeypatch.setattr(_socket, "socket", _FakeSocket)

    # 1. IPv6 stalls 5s, IPv4 connects in 1s -> TLS gets exact remaining budget (600 - 6 = 594s).
    conn = acquisition._BoundedConnectHTTPSConnection(
        "pypi.org", 443, timeout=600.0, context=cast(ssl.SSLContext, _FakeContext()),
    )
    conn.connect()
    assert [sa for sa, _ in attempts] == [v6_a[4], v4_a[4]]
    assert all(t == acquisition._PER_ADDRESS_CONNECT_TIMEOUT_S for _, t in attempts)
    assert closed == [v6_a[4]]
    assert wrapped == [(v4_a[4], "pypi.org", 594.0)]

    # 2. Sub-5s total timeout clamps per-address attempt below 5.0s and accounts remaining time.
    attempts.clear()
    closed.clear()
    wrapped.clear()
    now[0], v6_cost[0], v4_cost[0], dns_cost[0] = 200.0, 1.5, 0.5, 0.0
    conn2 = acquisition._BoundedConnectHTTPSConnection(
        "pypi.org", 443, timeout=3.0, context=cast(ssl.SSLContext, _FakeContext()),
    )
    conn2.connect()
    assert attempts == [(v6_a[4], 3.0), (v4_a[4], 1.5)]
    assert wrapped == [(v4_a[4], "pypi.org", 1.0)]

    # 3. Deadline exhausted during DNS prevents any socket connect attempt.
    attempts.clear()
    closed.clear()
    wrapped.clear()
    now[0], dns_cost[0] = 300.0, 4.0
    conn3 = acquisition._BoundedConnectHTTPSConnection(
        "pypi.org", 443, timeout=3.0, context=cast(ssl.SSLContext, _FakeContext()),
    )
    with pytest.raises(TimeoutError):
        conn3.connect()
    assert not attempts and not wrapped

    # 4. Deadline exhausted during IPv4 connect closes connected socket before raising.
    attempts.clear()
    closed.clear()
    wrapped.clear()
    now[0], dns_cost[0], v6_cost[0], v4_cost[0] = 400.0, 0.0, 1.0, 2.5
    conn4 = acquisition._BoundedConnectHTTPSConnection(
        "pypi.org", 443, timeout=3.0, context=cast(ssl.SSLContext, _FakeContext()),
    )
    with pytest.raises(TimeoutError):
        conn4.connect()
    assert closed == [v6_a[4], v4_a[4]]
    assert not wrapped
