"""Actual owner policy/native settings composed with controlled TLS acquisition."""
from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, ContextManager, Protocol, TypedDict, cast
from email.message import Message

if TYPE_CHECKING:
    from test_runtime_profile_policy import _Adopter, _PolicyModule, _Arguments
    from runtime_profile_policy import InstallationProfilePlan
    from runtime_profile_release import ReleaseSelection
    from runtime_profile import RuntimeProfile
    from runtime_feed_configuration import RetainedNativeFeedInputs
    from installer_native_feed import NativeFeedInputs

    class _OwnedPolicy(Protocol):
        def __call__(self, module: _PolicyModule, arguments: _Arguments, **profiles: object) -> tuple[Path, dict[str, Any]]: ...

    class _CaptureOptions(TypedDict):
        deadline: float
        env: dict[str, str] | None

    class _LegacyProfilePlan(Protocol):
        def __call__(self, adopter: _Adopter, release: tuple[Path, dict[str, Any], dict[str, Any]], **overrides: object) -> InstallationProfilePlan: ...

    class _LegacyVerification(Protocol):
        def __call__(self, monkeypatch: pytest.MonkeyPatch, release: tuple[Path, dict[str, Any], dict[str, Any]], *, failure: str | None = None, on_verify: Callable[[Path], object] | None = None) -> list[Path]: ...

import base64
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
from types import FunctionType, ModuleType
import shutil
import ssl
import subprocess
import sys
import time
import zipfile

from packaging.markers import default_environment
import pytest

import runtime_feed_configuration as configuration
import installer_engine_ref
from runtime_profile import ProfileError
from runtime_profile_wheels import profile_wheel_inputs, verify_profile_wheels
from test_installer_closed_wheels import engine as engine, plugin as plugin
from test_installer_wheel_acquisition import (
    CERTIFICATE, feeds as feeds, limits as untyped_limits, worker_procutil as untyped_worker_procutil,
)
from test_runtime_profile_policy_plan import adopter as adopter, plan as untyped_plan
import test_runtime_profile_policy_plan as policy_fixtures
from test_runtime_profile_release import (
    _verification as untyped_verification, release as release,
)
from test_promotion_python_artifacts import _write_index
from installer_wheel_acquisition import AcquisitionUnavailable, acquire_wheel_inputs
from installer_dependency_policy import RetainedUVInstall

limits = cast(Callable[..., Any], untyped_limits)
worker_procutil = cast(Callable[..., Any], untyped_worker_procutil)
plan = cast(Callable[..., Any], untyped_plan)
_verification = cast(Callable[..., Any], untyped_verification)
owned_policy = cast("_OwnedPolicy", vars(policy_fixtures)["owned_policy"])


def _required_executable(command: str) -> str:
    executable = shutil.which(command)
    assert executable is not None
    return executable


@pytest.fixture(autouse=True)
def non_guest_policy_context(monkeypatch: pytest.MonkeyPatch) -> None:
    import runtime_profile_policy as planner

    # Adopter fixtures reload the facade; the planner retains its first import.
    resolver = vars(planner)["resolve_runtime_profile_policy"]
    assert isinstance(resolver, FunctionType)
    monkeypatch.setitem(resolver.__globals__, "_is_wsl_guest", lambda: False)


@pytest.mark.skipif(sys.platform == "darwin", reason="native certificate provider is unsupported on macOS")
@pytest.mark.parametrize("projected", [False, True])
def test_native_tls_captures_selected_ca_without_ambient_trust(monkeypatch: pytest.MonkeyPatch, projected: bool) -> None:
    from installer_native_feed import _tls

    selected = ssl.create_default_context(cafile=str(CERTIFICATE)).get_ca_certs(binary_form=True)
    network = {"allow_insecure_host": "[]", "system_certs": "true"}
    if projected:
        network["custom_certificates"] = "Some(Certificates([" + "".join(
            "CertificateDer(0x" + value.hex() + ")," for value in selected
        ) + "]))"
    monkeypatch.setenv("SSL_CERT_FILE", "unselected-ca")
    context = _tls(
        network, environment={"SSL_CERT_FILE": str(CERTIFICATE)}, deadline=time.monotonic() + 10,
    )
    assert set(selected).issubset(context.get_ca_certs(binary_form=True))
    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED


@pytest.mark.skipif(sys.platform == "darwin", reason="native certificate provider is unsupported on macOS")
@pytest.mark.parametrize(
    "content", [b"not a certificate", b"x" * ((1 << 20) + 1)],
    ids=["invalid-pem", "oversized"],
)
def test_native_tls_refuses_invalid_or_oversized_selected_ca(tmp_path: Path, content: bytes) -> None:
    from installer_native_feed import NativeFeedError, _tls

    certificate = tmp_path / "selected-ca.pem"
    certificate.write_bytes(content)
    with pytest.raises(NativeFeedError, match="selected certificate file"):
        _tls(
            {"allow_insecure_host": "[]", "system_certs": "true"},
            environment={"SSL_CERT_FILE": str(certificate)}, deadline=time.monotonic() + 10,
        )


def test_native_tls_keeps_deadline_failure_distinct_from_invalid_ca() -> None:
    from installer_native_feed import _tls
    from installer_wheel_inputs import WheelDeadlineError

    with pytest.raises(WheelDeadlineError, match="deadline"):
        _tls(
            {"allow_insecure_host": "[]", "system_certs": "true"},
            environment={"SSL_CERT_FILE": str(CERTIFICATE)}, deadline=time.monotonic() - 1,
        )


@pytest.mark.skipif(sys.platform == "darwin", reason="native certificate provider is unsupported on macOS")
def test_native_tls_materializes_hashed_platform_directory_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Some Linux interpreters expose platform roots only as an OpenSSL capath,
    # which loads lazily and would leave the worker's trust record empty.
    from installer_native_feed import _tls

    directory = tmp_path / "certs"
    directory.mkdir()
    shutil.copyfile(CERTIFICATE, directory / "0123abcd.0")
    (directory / "README").write_text("not a certificate", encoding="utf-8")
    (directory / "89abcdef.0").write_text("not a certificate", encoding="ascii")
    paths = ssl.DefaultVerifyPaths(
        cast(str, None), cast(str, None),
        "SSL_CERT_FILE", str(tmp_path / "missing.pem"), "SSL_CERT_DIR", str(directory),
    )
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(ssl, "get_default_verify_paths", lambda: paths)
    context = _tls(
        {"allow_insecure_host": "[]", "system_certs": "true"}, environment={},
        deadline=time.monotonic() + 10,
    )
    expected = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    expected.load_verify_locations(cafile=str(CERTIFICATE))
    selected = expected.get_ca_certs(binary_form=True)
    assert selected
    assert set(selected) == set(context.get_ca_certs(binary_form=True))


@pytest.mark.skipif(sys.platform == "darwin", reason="native certificate provider is unsupported on macOS")
@pytest.mark.parametrize("limit", ["_DIRECTORY_MAX_FILES", "_DIRECTORY_MAX_BYTES"])
def test_native_tls_refuses_oversized_hashed_platform_directory(
    limit: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import installer_native_feed
    from installer_wheel_acquisition import AcquisitionUnavailable

    directory = tmp_path / "certs"
    directory.mkdir()
    shutil.copyfile(CERTIFICATE, directory / "0123abcd.0")
    shutil.copyfile(CERTIFICATE, directory / "0123abcd.1")
    paths = ssl.DefaultVerifyPaths(
        cast(str, None), cast(str, None),
        "SSL_CERT_FILE", str(tmp_path / "missing.pem"), "SSL_CERT_DIR", str(directory),
    )
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(ssl, "get_default_verify_paths", lambda: paths)
    monkeypatch.setattr(
        installer_native_feed, limit, 1 if limit == "_DIRECTORY_MAX_FILES" else CERTIFICATE.stat().st_size,
    )
    with pytest.raises(AcquisitionUnavailable, match="too large"):
        installer_native_feed._tls(
            {"allow_insecure_host": "[]", "system_certs": "true"}, environment={},
            deadline=time.monotonic() + 10,
        )


@pytest.mark.skipif(sys.platform == "darwin", reason="native certificate provider is unsupported on macOS")
def test_native_tls_refuses_unprojected_certificate_directory(tmp_path: Path) -> None:
    from installer_native_feed import _tls

    directory = tmp_path / "selected-certificates"
    directory.mkdir()
    with pytest.raises(AcquisitionUnavailable, match="certificate directories"):
        _tls(
            {"allow_insecure_host": "[]", "system_certs": "true"},
            environment={"SSL_CERT_DIR": str(directory)}, deadline=time.monotonic() + 10,
        )


@pytest.mark.skipif(sys.platform == "darwin", reason="native certificate provider is unsupported on macOS")
def test_native_tls_accepts_uv_0_14_certificate_settings_and_refuses_other_stores() -> None:
    from installer_native_feed import NativeFeedError, _certificate_settings, _tls

    selected = ssl.create_default_context(cafile=str(CERTIFICATE)).get_ca_certs(binary_form=True)
    custom_some = "Some(Certificates([" + "".join(
        "CertificateDer(0x" + value.hex() + ")," for value in selected
    ) + "]))"
    assert _certificate_settings({
        "certificates": "CertificateSettings { custom: None, stores: System }",
    }) == (True, "None")
    assert _certificate_settings({
        "certificates": f"CertificateSettings {{ custom: {custom_some}, stores: System }}",
    }) == (True, custom_some)

    context = _tls(
        {
            "allow_insecure_host": "[]",
            "certificates": f"CertificateSettings {{ custom: {custom_some}, stores: System }}",
        },
        environment={}, deadline=time.monotonic() + 10,
    )
    assert set(selected).issubset(context.get_ca_certs(binary_form=True))
    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED

    for store in ("Bundled", "SystemAndBundled"):
        with pytest.raises(AcquisitionUnavailable, match="certificate provider"):
            _tls(
                {
                    "allow_insecure_host": "[]",
                    "certificates": f"CertificateSettings {{ custom: None, stores: {store} }}",
                },
                environment={}, deadline=time.monotonic() + 10,
            )

    with pytest.raises(NativeFeedError, match="duplicate"):
        _certificate_settings({
            "system_certs": "true",
            "certificates": "CertificateSettings { custom: None, stores: System }",
        })

    with pytest.raises(NativeFeedError, match="unsupported"):
        _certificate_settings({
            "certificates": "CertificateSettings { custom: None, stores: System, extra: true }",
        })


@pytest.mark.parametrize("wrapper", ["SafeUrl", "DisplaySafeUrl"])
@pytest.mark.parametrize(("username", "password", "expected"), [
    ('""', "None", ("https://feed.example:8443/simple/", "", False)),
    ('"fixture%40user"', 'Some("redacted")',
     ("https://feed.example:8443/simple/", "fixture@user", True)),
])
def test_native_index_url_preserves_uv_wrapper_compatibility(wrapper: str, username: str, password: str, expected: tuple[str, str, bool]) -> None:
    from installer_native_feed import _index_url

    projection = (
        "Url(VerbatimUrl { url: " + wrapper + " {"
        'scheme: "https", cannot_be_a_base: false, username: ' + username + ","
        "password: " + password + ', host: Some(Domain("feed.example")),'
        'port: Some(8443), path: "/simple/", query: None, fragment: None,'
        "}, given: None, expanded: false, })"
    )
    assert _index_url(projection) == expected


@pytest.mark.parametrize("wrapper", ["UnknownUrl", "UnsafeUrl", "SafeUrlExtra"])
def test_native_index_url_refuses_unknown_uv_wrapper(wrapper: str) -> None:
    from installer_native_feed import NativeFeedError, _index_url

    with pytest.raises(NativeFeedError, match="unsupported"):
        _index_url("Url(VerbatimUrl { url: " + wrapper + " {}, given: None, })")


def test_native_settings_accept_uv_index_options_rename() -> None:
    from installer_native_feed import NativeFeedError, _fields

    assert _fields("index_options: IndexLocations { indexes: [] }, index_strategy: FirstIndex") == {
        "index_locations": "IndexLocations { indexes: [] }", "index_strategy": "FirstIndex",
    }
    with pytest.raises(NativeFeedError, match="duplicate"):
        _fields("index_locations: IndexLocations {}, index_options: IndexLocations {}")


@pytest.mark.parametrize("quote", ["", "`"])
@pytest.mark.parametrize("authentication", ["Auto", "Always"])
def test_native_uv_missing_credentials_message_compatibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, quote: str, authentication: str,
) -> None:
    from types import SimpleNamespace

    from installer_native_feed import _credentials

    origin = "https://feed.example"
    transaction = cast(RetainedUVInstall, SimpleNamespace(
        environment={"HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}, cwd=tmp_path,
    ))

    def missing(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        assert command == ["fixture-uv", "auth", "token", origin]
        message = "error: Failed to fetch credentials for " + quote + origin + "/" + quote
        return subprocess.CompletedProcess(command, 2, "", message + "\n")

    monkeypatch.setattr(subprocess, "run", missing)
    if authentication == "Always":
        with pytest.raises(AcquisitionUnavailable, match="requires unavailable authentication"):
            _credentials(
                {"name": None, "authenticate": authentication}, transaction,
                origin + "/simple/", "", False, [], "fixture-uv", time.monotonic() + 10,
            )
    else:
        assert _credentials(
            {"name": None, "authenticate": authentication}, transaction,
            origin + "/simple/", "", False, [], "fixture-uv", time.monotonic() + 10,
        ) == ()


@pytest.mark.parametrize(("exit_code", "message"), [
    (2, "error: credential store unavailable"),
    (2, "error: Failed to fetch credentials for https://other.example/"),
    (1, "error: Failed to fetch credentials for https://feed.example/"),
])
def test_native_uv_credential_lookup_errors_are_not_absence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exit_code: int, message: str,
) -> None:
    from types import SimpleNamespace

    from installer_native_feed import NativeFeedError, _credentials

    transaction = cast(RetainedUVInstall, SimpleNamespace(
        environment={"HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}, cwd=tmp_path,
    ))
    monkeypatch.setattr(
        subprocess, "run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, exit_code, "", message),
    )
    with pytest.raises(NativeFeedError, match="credential lookup failed"):
        _credentials(
            {"name": None, "authenticate": "Auto"}, transaction,
            "https://feed.example/simple/", "", False, [], "fixture-uv", time.monotonic() + 10,
        )


@pytest.fixture
def selected(adopter: _Adopter, release: tuple[Path, dict[str, Any], dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> InstallationProfilePlan:
    record = release[2]
    record["target"] = {"environment": default_environment(), "tags": ["py3-none-any"], "device": "cpu"}
    record["wheels"][0]["requires_python"] = ""
    _write_index(release[0], release[1])
    cast("_LegacyVerification", _verification)(monkeypatch, release)
    # The pre-existing keyed-identity helper has independent tests. These
    # synthetic projections must never create a real machine credential key.
    monkeypatch.setattr(configuration, "_opaque_index_identity", lambda value: hashlib.sha256(value.encode()).hexdigest())
    return cast("_LegacyProfilePlan", plan)(adopter, release)


def environment(adopter: _Adopter, state: dict[str, Any], tmp_path: Path, *, authenticate: str="never", **settings: str | list[str] | bool | int) -> dict[str, str]:
    path = tmp_path / "native-uv.toml"
    path.write_text(
        "system-certs=true\n"
        + "\n".join(key.replace("_", "-") + "=" + json.dumps(value) for key, value in settings.items())
        + "\n[[index]]\nname=\"governed\"\ndefault=true\n"
        + "url=" + json.dumps(state["origin"] + "/simple") + "\n"
        + "authenticate=" + json.dumps(authenticate) + "\n",
        encoding="utf-8",
    )
    result = {
        key: value for key, value in os.environ.items()
        if key.upper() in (
            "PATH", "SYSTEMROOT", "TEMP", "TMP", "WINDIR", "COMSPEC",
            "PROCESSOR_ARCHITECTURE", "PROCESSOR_ARCHITEW6432",
        )
    }
    result.update(
        HOME=str(adopter[1]["os_profile"]), USERPROFILE=str(adopter[1]["os_profile"]),
        UV_CONFIG_FILE=str(path), UV_CACHE_DIR=str(tmp_path / "uv-cache"),
        SSL_CERT_FILE=str(CERTIFICATE),
    )
    return result


def capture(selected: InstallationProfilePlan, adopter: _Adopter, environment: dict[str, str], **changes: Any) -> ContextManager[RetainedNativeFeedInputs]:
    return configuration.retain_native_feed_inputs(
        selected, installation=adopter[1], uv="uv", python=Path(sys.executable),
        **cast("_CaptureOptions", {"deadline": time.monotonic() + 30, "env": environment} | changes),
    )


def serve_release(state: dict[str, Any], release: tuple[Path, dict[str, Any], dict[str, Any]]) -> dict[str, Any]:
    record = release[2]
    expected = record["wheels"][0]
    with zipfile.ZipFile(release[0] / release[1]["artifacts"][0]["filename"]) as bundle:
        content = bundle.read(expected["filename"])
    metadata = {
        "meta": {"api-version": "1.1"}, "name": expected["name"], "files": [{
            "filename": expected["filename"], "url": "/files/" + expected["filename"],
            "hashes": {"sha256": expected["sha256"].removeprefix("sha256:")},
            "upload-time": "2020-01-01T00:00:00Z",
        }],
    }
    state["routes"]["/simple/" + expected["name"] + "/"] = (
        200, {"Content-Type": "application/vnd.pypi.simple.v1+json"}, json.dumps(metadata).encode(),
    )
    state["routes"]["/files/" + expected["filename"]] = (200, {}, content)
    return record


def test_actual_owner_native_configuration_and_tls_download_into_complete_inspection(
    adopter: _Adopter, release: tuple[Path, dict[str, Any], dict[str, Any]], selected: InstallationProfilePlan, feeds: Callable[..., dict[str, Any]], tmp_path: Path, engine: ModuleType, plugin: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = feeds()
    record = serve_release(state, release)
    env = environment(adopter, state, tmp_path)
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "unselected-ca"))
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1/unselected-proxy")
    deadline = time.monotonic() + 90
    with capture(selected, adopter, env, deadline=deadline) as inputs:
        assert state["requests"] == []
        assert cast("RuntimeProfile", inputs.profile).record() == record
        assert len(inputs.feeds) == 1
        assert inputs.feeds[0].index_url == state["origin"] + "/simple"
        with acquire_wheel_inputs(
            record["wheels"], feeds=inputs.feeds, download_origins=inputs.download_origins,
            cutoffs=inputs.cutoffs, policy_id=inputs.policy_id, limits=limits(),
            deadline=deadline, ssl_context=inputs.context, proxies=inputs.proxies,
            procutil=worker_procutil(),
        ) as acquired:
            verify_profile_wheels(
                cast("RuntimeProfile", inputs.profile), acquired.snapshot.archives,
                max_archive_bytes=4096, max_unpacked_bytes=4096, max_metadata_bytes=4096,
                deadline=deadline,
            )
            assert acquired.evidence()["policy_id"] == inputs.policy_id
            paths = tuple(acquired.snapshot.paths.values())
            unbound = profile_wheel_inputs(
                cast("RuntimeProfile", inputs.profile), acquired.snapshot, max_archive_bytes=4096,
                max_unpacked_bytes=4096, max_metadata_bytes=4096, deadline=deadline,
            )
            wheel_inputs = acquired.construction_inputs(unbound)
            for change in ("unexpected", "digest", "size", "origin"):
                altered = acquired.evidence()
                if change == "unexpected":
                    altered["Authorization"] = "synthetic-private-header"
                elif change == "digest":
                    altered["files"][0]["sha256"] = "sha256:" + "0" * 64
                elif change == "size":
                    altered["files"][0]["size"] += 1
                else:
                    altered["files"][0]["source_origins"] = ["https://files.example"]
                invalid = replace(
                    acquired, evidence_json=json.dumps(altered, sort_keys=True, separators=(",", ":")).encode(),
                )
                with pytest.raises(ValueError, match="acquisition facts"):
                    invalid.construction_inputs(unbound)
            manifest = plugin / "pyproject.toml"
            manifest.write_text(manifest.read_text().replace("demo-pkg", "demo"))
            poison = tmp_path / "unadmitted-cache"
            monkeypatch.setenv("UV_INDEX_URL", state["origin"] + "/unexpected-index")
            monkeypatch.setenv("UV_CONFIG_FILE", str(tmp_path / "missing-config"))
            monkeypatch.setenv("UV_CACHE_DIR", str(poison))
            root = tmp_path / "runtime"
            with engine.numbered_candidate(
                root, "1.0.0", plugin=plugin, uv=Path(_required_executable("uv")),
                base_python=Path(sys.executable), health_module="demo",
                local_packages=("demo",), wheel_inputs=wheel_inputs,
            ) as built:
                assert not built.reused
                assert engine.runtime.is_complete(root, "1.0.0", expect_hash=built.payload_hash)
                assert engine.runtime.current_version(root) is None
                receipt = json.loads((built.slot / ".runtime-input-origins.json").read_text())
                assert receipt["wheel_inputs"]["acquisition"]["policy_id"] == inputs.policy_id
                python = built.slot / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
                proof = subprocess.run(
                    [str(python), "-I", "-c", "import importlib.metadata as m, demo; print(m.version('demo'))"],
                    capture_output=True, text=True, check=True, timeout=deadline - time.monotonic(),
                    creationflags=cast(int, vars(subprocess)["CREATE_NO_WINDOW"]) if os.name == "nt" else 0,
                )
                assert proof.stdout.strip() == "1.0"
            assert not poison.exists()
            route = "/simple/" + record["wheels"][0]["name"] + "/"
            status, headers, content = state["routes"][route]
            metadata = json.loads(content)
            metadata["files"].append({
                **metadata["files"][0], "filename": "unselected-2.0-py3-none-any.whl",
            })
            state["routes"][route] = status, headers, json.dumps(metadata).encode()
            with acquire_wheel_inputs(
                record["wheels"], feeds=inputs.feeds, download_origins=inputs.download_origins,
                cutoffs=inputs.cutoffs, policy_id=inputs.policy_id, limits=limits(),
                deadline=deadline, ssl_context=inputs.context, proxies=inputs.proxies,
                procutil=worker_procutil(),
            ) as reacquired:
                repeated = reacquired.construction_inputs(profile_wheel_inputs(
                    cast("RuntimeProfile", inputs.profile), reacquired.snapshot, max_archive_bytes=4096,
                    max_unpacked_bytes=4096, max_metadata_bytes=4096, deadline=deadline,
                ))
                assert reacquired.evidence()["metadata_bytes"] > acquired.evidence()["metadata_bytes"]
                assert repeated.receipt() == wheel_inputs.receipt()
                assert set(repeated.receipt()["acquisition"]) == {
                    "schema", "version", "policy_id", "files",
                }
                with engine.numbered_candidate(
                    root, "1.0.0", plugin=plugin, uv=Path(_required_executable("uv")),
                    base_python=Path(sys.executable), health_module="demo",
                    local_packages=("demo",), wheel_inputs=repeated,
                ) as reused:
                    assert reused.reused and reused.payload_hash == built.payload_hash
            altered = acquired.evidence()
            altered["policy_id"] = "sha256:" + "0" * 64
            changed = replace(
                wheel_inputs, acquisition_json=json.dumps(altered, sort_keys=True, separators=(",", ":")),
            )
            for candidate_inputs in (changed, unbound):
                with pytest.raises(RuntimeError, match="different content"):
                    with engine.numbered_candidate(
                        root, "1.0.0", plugin=plugin, uv=Path(_required_executable("uv")),
                        base_python=Path(sys.executable), health_module="demo",
                        local_packages=("demo",), wheel_inputs=candidate_inputs,
                    ):
                        pytest.fail("changed or removed acquisition policy reused the generation")
    assert len(state["requests"]) == 4
    assert all(not path.exists() for path in paths)


@pytest.mark.parametrize("origin", ["named-environment", "retained-url"])
def test_native_named_and_retained_url_credentials_are_built_without_masking(
    adopter: _Adopter, release: tuple[Path, dict[str, Any], dict[str, Any]], selected: InstallationProfilePlan, feeds: Callable[..., dict[str, Any]], tmp_path: Path, origin: str,
) -> None:
    state = feeds()
    env = environment(adopter, state, tmp_path, authenticate="always")
    user, password = "fixture-user", "synthetic-secret"
    record = serve_release(state, release)

    def authorized(headers: Message) -> bool:
        try:
            scheme, value = headers.get("Authorization", "").split(" ", 1)
            return scheme == "Ba" + "sic" and base64.b64decode(value, validate=True) == (user + ":" + password).encode()
        except ValueError:
            return False

    state["authorize"] = authorized
    if origin == "named-environment":
        env.update(UV_INDEX_GOVERNED_USERNAME=user, UV_INDEX_GOVERNED_PASSWORD=password)
    else:
        path = Path(env["UV_CONFIG_FILE"])
        path.write_text(path.read_text().replace(
            state["origin"] + "/simple",
            state["origin"].replace("https://", "https://" + user + ":" + password + "@") + "/simple",
        ))
    with capture(selected, adopter, env) as inputs:
        headers = dict(inputs.feeds[0].headers)
        value = headers["Authorization"]
        assert base64.b64decode(value.split(" ", 1)[1]) == (user + ":" + password).encode()
        assert password not in repr(inputs.feeds[0])
        with acquire_wheel_inputs(
            record["wheels"], feeds=inputs.feeds, download_origins=inputs.download_origins,
            cutoffs=inputs.cutoffs, policy_id=inputs.policy_id, limits=limits(),
            deadline=time.monotonic() + 20, ssl_context=inputs.context, proxies=inputs.proxies,
            procutil=worker_procutil(),
        ) as acquired:
            acquired.snapshot.verify()
    assert len(state["requests"]) == 2


def test_header_builder_exercises_real_bytes_not_a_mocked_transport() -> None:
    from installer_native_feed import _basic

    value = dict(_basic("fixture-user", "synthetic-secret"))["Authorization"]
    assert base64.b64decode(value.split(" ", 1)[1]) == b"fixture-user:synthetic-secret"
    assert value.split(" ", 1)[0] == "Ba" + "sic"


@pytest.mark.parametrize("setting,error", [
    ("ready", None),
    ("offline", "AcquisitionUnavailable"),
    ("unsafe-index", "AcquisitionUnavailable"),
    ("insecure", "NativeFeedError"),
])
def test_native_capture_first_touch_is_stdlib_and_payload_local(
    adopter: _Adopter, selected: InstallationProfilePlan, feeds: Callable[..., dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setting: str, error: None | str,
) -> None:
    import installer_native_feed as native

    payload = tmp_path / "payload"
    payload.mkdir()
    for name in (*installer_engine_ref.PYTHON_FILES, *installer_engine_ref.SUPPORT_FILES):
        shutil.copyfile(installer_engine_ref.CANONICAL_DIR / name, payload / name)
    poison = tmp_path / "foreign"
    poison.mkdir()
    for name in ("packaging", "runtime_profile", "governed_feed_trust", "build_toolchain_lock"):
        (poison / (name + ".py")).write_text("raise AssertionError('ambient import')\n")
    state = feeds()
    all_settings: dict[str, dict[str, Any]] = {
        "unsafe-index": {"index_strategy": "unsafe-best-match"},
        "insecure": {"allow_insecure_host": ["127.0.0.1"]},
    }
    settings = all_settings.get(setting, {})
    env = environment(adopter, state, tmp_path, authenticate="always", **settings)
    env.update(UV_INDEX_GOVERNED_USERNAME="fixture-user", UV_INDEX_GOVERNED_PASSWORD="synthetic-secret")
    if setting == "offline":
        env["UV_OFFLINE"] = "1"
    seen = []
    script = """
import base64, hashlib, json, pathlib, sys
from types import SimpleNamespace
assert sys.flags.isolated and sys.flags.no_site
source = pathlib.Path(sys.argv[2]).resolve()
assert all(not pathlib.Path(path).resolve().is_relative_to(source) for path in sys.path)
sys.path.insert(0, sys.argv[1])
import installer_native_feed as native
data = json.load(sys.stdin)
transaction = SimpleNamespace(
    argv=tuple(data["argv"]), environment=data["environment"],
    cwd=pathlib.Path(data["cwd"]),
    sources={pathlib.Path(key): pathlib.Path(value) for key, value in data["sources"]},
)
try:
    result = native.capture_native_feed_inputs(
        transaction, data["projection"], data["original"], None, data["policy"],
        data["uv"], data["deadline"], wheels=data["wheels"],
        profile_policy=data["profile_policy"],
        opaque_identity=lambda value: hashlib.sha256(value.encode()).hexdigest(),
    )
except (native.NativeFeedError, native.AcquisitionUnavailable) as error:
    document = {"error": type(error).__name__, "message": str(error)}
else:
    value = dict(result.feeds[0].headers)["Authorization"]
    assert base64.b64decode(value.split(" ", 1)[1]) == b"fixture-user:synthetic-secret"
    document = {
        "policy_id": result.policy_id,
        "feeds": [[feed.identity, feed.index_url] for feed in result.feeds],
        "cutoffs": {name: value.isoformat() for name, value in result.cutoffs.items()},
        "download_origins": list(result.download_origins),
    }
assert not any(name in sys.modules for name in (
    "packaging", "runtime_profile", "governed_feed_trust", "build_toolchain_lock",
))
assert pathlib.Path(native.__file__).resolve().parent == pathlib.Path(sys.argv[1]).resolve()
print(json.dumps(document))
"""

    def first_touch(transaction: RetainedUVInstall, projection: str, original: str, profile: object, policy: dict[str, Any], uv: str, deadline: float, **options: Any) -> NativeFeedInputs:
        data = {
            "argv": transaction.argv, "environment": transaction.environment,
            "cwd": str(transaction.cwd),
            "sources": [(str(key), str(value)) for key, value in transaction.sources.items()],
            "projection": projection, "original": original, "policy": policy,
            "uv": uv, "deadline": deadline,
            "wheels": options["wheels"], "profile_policy": options["profile_policy"],
        }
        child = subprocess.run(
            [sys.executable, "-I", "-S", "-B", "-c", script, str(payload), str(installer_engine_ref.REPO)],
            input=json.dumps(data), capture_output=True, text=True, check=True,
            cwd=poison, env={**env, "PYTHONPATH": str(poison)},
            timeout=min(20, deadline - time.monotonic()),
            creationflags=cast(int, vars(subprocess)["CREATE_NO_WINDOW"]) if os.name == "nt" else 0,
        )
        document = json.loads(child.stdout)
        seen.append(document)
        result = native.capture_native_feed_inputs(
            transaction, projection, original, profile, policy, uv, deadline, **options,
        )
        assert document == {
            "policy_id": result.policy_id,
            "feeds": [[feed.identity, feed.index_url] for feed in result.feeds],
            "cutoffs": {name: value.isoformat() for name, value in result.cutoffs.items()},
            "download_origins": list(result.download_origins),
        }
        return result

    monkeypatch.setattr(configuration, "capture_native_feed_inputs", first_touch)
    if error is None:
        with capture(selected, adopter, env) as inputs:
            assert cast("RuntimeProfile", inputs.profile) == cast("ReleaseSelection", selected.release_selection).selected.profile
        assert seen and "error" not in seen[0]
    else:
        with pytest.raises((ProfileError, AcquisitionUnavailable)):
            with capture(selected, adopter, env):
                pytest.fail("unsupported native feed policy was admitted")
        assert len(seen) == 1 and seen[0]["error"] == error
    assert state["requests"] == []


def test_native_netrc_provider_is_bounded_and_preserved(adopter: _Adopter, selected: InstallationProfilePlan, feeds: Callable[..., dict[str, Any]], tmp_path: Path) -> None:
    state = feeds()
    env = environment(adopter, state, tmp_path, authenticate="always")
    path = tmp_path / "selected-netrc"
    path.write_text("machine 127.0.0.1 login fixture-user password synthetic-secret\n")
    env["NETRC"] = str(path)
    with capture(selected, adopter, env) as inputs:
        value = dict(inputs.feeds[0].headers)["Authorization"]
        assert base64.b64decode(value.split(" ", 1)[1]) == b"fixture-user:synthetic-secret"
    assert state["requests"] == []


@pytest.mark.parametrize("provider", ["named-environment", "retained-url", "netrc"])
@pytest.mark.parametrize("change", ["account", "password"])
def test_native_authentication_changes_invalidate_opaque_reuse_identity(
    adopter: _Adopter, selected: InstallationProfilePlan, feeds: Callable[..., dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: str, change: str,
) -> None:
    import governed_feed_trust as trust

    monkeypatch.setattr(trust, "_provenance_key", lambda: b"synthetic-test-provenance-key")
    monkeypatch.setattr(configuration, "_opaque_index_identity", trust._opaque_index_identity)
    state = feeds()
    env = environment(adopter, state, tmp_path, authenticate="always")
    path = Path(env["UV_CONFIG_FILE"])
    config = path.read_text()

    def select(user: str, password: str) -> None:
        if provider == "named-environment":
            env.update(UV_INDEX_GOVERNED_USERNAME=user, UV_INDEX_GOVERNED_PASSWORD=password)
        elif provider == "retained-url":
            path.write_text(config.replace(
                state["origin"], state["origin"].replace("https://", "https://" + user + ":" + password + "@"),
            ))
        else:
            netrc_path = tmp_path / "selected-netrc"
            netrc_path.write_text(f"machine 127.0.0.1 login {user} password {password}\n")
            env["NETRC"] = str(netrc_path)

    select("fixture-user", "synthetic-secret")
    with capture(selected, adopter, env) as first:
        identity, feed = first.policy_id, first.feeds[0].identity
    with capture(selected, adopter, env) as unchanged:
        assert (unchanged.policy_id, unchanged.feeds[0].identity) == (identity, feed)
    select("other-user" if change == "account" else "fixture-user",
           "other-secret" if change == "password" else "synthetic-secret")
    with capture(selected, adopter, env) as changed:
        assert changed.policy_id != identity
        assert changed.feeds[0].identity != feed
        assert all(len(value) == 71 and value.startswith("sha256:") for value in (
            identity, feed, changed.policy_id, changed.feeds[0].identity,
        ))
    assert state["requests"] == []


def test_native_automatic_no_credentials_is_not_a_new_approval_map(adopter: _Adopter, selected: InstallationProfilePlan, feeds: Callable[..., dict[str, Any]], tmp_path: Path) -> None:
    state = feeds()
    env = environment(adopter, state, tmp_path, authenticate="auto")
    with capture(selected, adopter, env) as inputs:
        assert inputs.feeds[0].headers == ()
    assert state["requests"] == []


def test_changed_owner_policy_cannot_be_replaced_by_a_stale_plan(adopter: _Adopter, selected: InstallationProfilePlan, feeds: Callable[..., dict[str, Any]], tmp_path: Path) -> None:
    state = feeds()
    env = environment(adopter, state, tmp_path)
    owned_policy(adopter[0], adopter[1], downloadOrigins=["https://files.example"])
    with pytest.raises(ProfileError, match="installation owner"):
        with capture(selected, adopter, env):
            pytest.fail("stale owner plan was accepted")
    assert state["requests"] == []


@pytest.mark.parametrize("change", ["settings", "policy", "closed"])
def test_artifact_feed_live_checks_keep_current_native_and_owner_inputs(
    adopter: _Adopter, selected: InstallationProfilePlan, feeds: Callable[..., dict[str, Any]], tmp_path: Path, change: str,
) -> None:
    state = feeds()
    env = environment(adopter, state, tmp_path)
    if change == "closed":
        with capture(selected, adopter, env) as inputs:
            inputs.verify()
        with pytest.raises(ProfileError, match="custody is closed"):
            inputs.verify()
    else:
        with pytest.raises(ProfileError, match="changed"):
            with capture(selected, adopter, env) as inputs:
                if change == "policy":
                    owned_policy(adopter[0], adopter[1], downloadOrigins=["https://files.example"])
                else:
                    path = Path(env["UV_CONFIG_FILE"])
                    path.write_text(
                        path.read_text().replace('authenticate="never"', 'authenticate="auto"'),
                    )
                inputs.verify()
    assert state["requests"] == []


@pytest.mark.parametrize("changes,message", [
    ({"index_strategy": "unsafe-best-match"}, "index strategy"),
    ({"keyring_provider": "subprocess"}, "credential provider"),
    ({"allow_insecure_host": ["127.0.0.1"]}, "insecure"),
])
def test_unsupported_native_settings_refuse_before_http(
    adopter: _Adopter, selected: InstallationProfilePlan, feeds: Callable[..., dict[str, Any]], tmp_path: Path, changes: dict[str, Any], message: str,
) -> None:
    state = feeds()
    env = environment(adopter, state, tmp_path, **changes)
    with pytest.raises(ValueError, match=message):
        with capture(selected, adopter, env):
            pytest.fail("unsupported native policy was silently changed")
    assert state["requests"] == []


def test_unsupported_bundled_root_provider_is_not_silently_replaced(adopter: _Adopter, selected: InstallationProfilePlan, feeds: Callable[..., dict[str, Any]], tmp_path: Path) -> None:
    state = feeds()
    env = environment(adopter, state, tmp_path)
    path = Path(env["UV_CONFIG_FILE"])
    path.write_text(path.read_text().replace("system-certs=true", "system-certs=false"))
    with pytest.raises(AcquisitionUnavailable, match="certificate provider"):
        with capture(selected, adopter, env):
            pytest.fail("native root provider was replaced")
    assert state["requests"] == []


def test_offline_native_configuration_is_a_typed_unavailable_outcome(adopter: _Adopter, selected: InstallationProfilePlan, feeds: Callable[..., dict[str, Any]], tmp_path: Path) -> None:
    state = feeds()
    env = environment(adopter, state, tmp_path)
    env["UV_OFFLINE"] = "1"
    with pytest.raises(AcquisitionUnavailable, match="offline"):
        with capture(selected, adopter, env):
            pytest.fail("offline configuration sent a request")
    assert state["requests"] == []


def test_owner_selected_download_origins_survive_native_capture(
    adopter: _Adopter, release: tuple[Path, dict[str, Any], dict[str, Any]], feeds: Callable[..., dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = feeds()
    owned_policy(
        adopter[0], adopter[1], downloadOrigins=["https://files.example"],
    )
    release[2]["target"] = {"environment": default_environment(), "tags": ["py3-none-any"], "device": "cpu"}
    _write_index(release[0], release[1])
    cast("_LegacyVerification", _verification)(monkeypatch, release)
    monkeypatch.setattr(configuration, "_opaque_index_identity", lambda value: hashlib.sha256(value.encode()).hexdigest())
    selected = cast("_LegacyProfilePlan", plan)(adopter, release)
    with capture(selected, adopter, environment(adopter, state, tmp_path)) as inputs:
        assert inputs.download_origins == ("https://files.example",)
    assert state["requests"] == []


def test_changed_delivery_contract_invalidates_native_acquisition_reuse(
    adopter: _Adopter, selected: InstallationProfilePlan, feeds: Callable[..., dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import installer_native_feed as native

    state = feeds()
    env = environment(adopter, state, tmp_path)
    with capture(selected, adopter, env) as first:
        identity = first.policy_id
    monkeypatch.setattr(native, "DELIVERY_POLICY", str(vars(native)["DELIVERY_POLICY"]) + "-changed")
    with capture(selected, adopter, env) as changed:
        assert changed.policy_id != identity
    assert state["requests"] == []


def test_unchanged_native_policy_identity_excludes_retained_paths_and_current_cutoff(
    adopter: _Adopter, selected: InstallationProfilePlan, feeds: Callable[..., dict[str, Any]], tmp_path: Path,
) -> None:
    state = feeds()
    env = environment(adopter, state, tmp_path)
    with capture(selected, adopter, env) as first:
        identity, feeds_first = first.policy_id, tuple(feed.identity for feed in first.feeds)
        cutoff = dict(first.cutoffs)
    with capture(selected, adopter, env) as second:
        assert second.policy_id == identity
        assert tuple(feed.identity for feed in second.feeds) == feeds_first
        assert all(second.cutoffs[name] >= value for name, value in cutoff.items())
    assert state["requests"] == []


@pytest.mark.parametrize("change,equivalent", [
    ("duplicate", True), ("order", True), ("added", False), ("removed", False), ("transport", False),
])
def test_native_trust_identity_uses_certificate_sets_but_preserves_real_changes(
    adopter: _Adopter, selected: InstallationProfilePlan, feeds: Callable[..., dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str, equivalent: bool,
) -> None:
    import installer_native_feed as native

    state = feeds()
    env = environment(adopter, state, tmp_path)
    original = native._tls_record
    certificates = ["certificate-a", "certificate-b"]
    changed_transport = False

    def record(context: ssl.SSLContext) -> dict[str, Any]:
        result = original(context)
        result["certificates"] = list(certificates)
        if changed_transport:
            result["verify_flags"] += 1
        return result

    monkeypatch.setattr(native, "_tls_record", record)
    with capture(selected, adopter, env) as first:
        identity = first.policy_id
    if change == "duplicate":
        certificates.append("certificate-a")
    elif change == "order":
        certificates.reverse()
    elif change == "added":
        certificates.append("certificate-c")
    elif change == "removed":
        certificates.pop()
    else:
        changed_transport = True
    with capture(selected, adopter, env) as second:
        assert (second.policy_id == identity) is equivalent
    assert state["requests"] == []


def test_changed_relative_seasoning_changes_effective_policy_identity(
    adopter: _Adopter, selected: InstallationProfilePlan, feeds: Callable[..., dict[str, Any]], tmp_path: Path,
) -> None:
    state = feeds()
    env = environment(adopter, state, tmp_path, exclude_newer="14d")
    with capture(selected, adopter, env) as first:
        identity, cutoff = first.policy_id, first.cutoffs["demo"]
    path = Path(env["UV_CONFIG_FILE"])
    path.write_text(path.read_text().replace('exclude-newer="14d"', 'exclude-newer="21d"'))
    with capture(selected, adopter, env) as second:
        assert second.policy_id != identity
        assert second.cutoffs["demo"] < cutoff
    assert state["requests"] == []


@pytest.mark.parametrize("variable", ["UV_CONSTRAINT", "UV_OVERRIDE", "UV_BUILD_CONSTRAINT"])
def test_machine_package_constraints_are_not_ignored_for_an_exact_profile(
    adopter: _Adopter, selected: InstallationProfilePlan, feeds: Callable[..., dict[str, Any]], tmp_path: Path, variable: str,
) -> None:
    state = feeds()
    env = environment(adopter, state, tmp_path)
    declaration = tmp_path / "machine-requirements.txt"
    declaration.write_text("demo!=1.0\n")
    env[variable] = str(declaration)
    with pytest.raises(AcquisitionUnavailable, match="resolver-altering"):
        with capture(selected, adopter, env):
            pytest.fail("an exact profile bypassed unsupported machine constraints")
    assert state["requests"] == []


def test_selected_package_index_mapping_is_not_silently_replaced(adopter: _Adopter, selected: InstallationProfilePlan, feeds: Callable[..., dict[str, Any]], tmp_path: Path) -> None:
    state = feeds()
    env = environment(adopter, state, tmp_path)
    project = Path(adopter[1]["payload_root"])
    (project / "pyproject.toml").write_text(
        '[project]\nname="fixture-host"\nversion="1.0"\ndependencies=["demo==1.0"]\n'
        '[tool.uv.sources]\nDemo={index="governed"}\n',
    )
    env["UV_PROJECT"] = str(project)
    with pytest.raises(AcquisitionUnavailable, match="per-package index"):
        with capture(selected, adopter, env):
            pytest.fail("a per-package native index choice was silently ignored")
    assert state["requests"] == []
