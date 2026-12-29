"""Regression controls for exact standalone CPU selection and custody."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, cast

import pytest
import resolve_index_cpu_wheels as consumer
import installer_dependency_policy as dependencies
from core_native_delivery import _guarded_feed_inputs, _producer_procutil
from core_native_feed_errors import GuardedWitnessError
from core_native_feed_resolution import compile_guarded, hold_compile_inputs, verify_lock_witness
from core_native_feed_seed import HeldWheel, hold_seeds
from installer_native_feed import NativeFeedInputs
from installer_wheel_acquisition import AcquisitionLimits
from local_install_profile import wheel_limits
from packaging.markers import default_environment
from packaging.tags import sys_tags
from runtime_profile import ProfileError
from runtime_source_lock import _wheel_pins
from test_core_native_delivery import (
    _configure_native_tls,
    tls_source,  # noqa: F401
)
from test_installer_wheel_acquisition import FILENAME
from test_installer_wheel_acquisition import feeds as local_tls_feed  # noqa: F401
from test_promotion_python_artifacts import _wheel_bytes

_configure = cast(Callable[[Path, pytest.MonkeyPatch, dict[str, Any]], None], _configure_native_tls)
_fixtures = cast(Callable[..., bytes], _wheel_bytes)
_procutil = cast(Callable[[], ModuleType], _producer_procutil)
_guarded_inputs = cast(
    Callable[..., tuple[dict[str, Any], NativeFeedInputs, datetime, dict[str, datetime]]], _guarded_feed_inputs,
)


@pytest.mark.parametrize("refusal", [None, "digest", "seasoning", "budget", "missing"])
def test_held_seed_with_registry_dependency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    tls_source: tuple[ModuleType, Path, dict[str, Any], dict[str, Any], bytes, str], refusal: str | None,  # noqa: F811
) -> None:
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("native uv is required")
    _, _, _, state, external, external_digest = tls_source
    _configure(tmp_path, monkeypatch, state)
    seed = _fixtures("seed", "1.0+cpu", members={
        "seed-1.0+cpu.dist-info/METADATA": (
            b"Metadata-Version: 2.4\nName: seed\nVersion: 1.0+cpu\nRequires-Dist: fixture>=1\n"
        ),
        "seed/pad": hashlib.shake_256(b"held seed fixture").digest(4096),
    })
    path = tmp_path / "seed-1.0+cpu-py3-none-any.whl"
    if refusal != "missing":
        path.write_bytes(seed)
    digest = "sha256:" + ("0" * 64 if refusal == "digest" else hashlib.sha256(seed).hexdigest())
    uploaded = "2999-01-01T00:00:00Z" if refusal == "seasoning" else "2020-01-01T00:00:00Z"
    deadline = time.monotonic() + 120
    input_file, lock = tmp_path / "roots.in", tmp_path / "pylock.toml"
    input_file.write_text("seed==1.0+cpu\n", encoding="ascii")
    target: dict[str, Any] = {"environment": default_environment(), "tags": [str(tag) for tag in sys_tags()]}
    projection: list[str] = []
    exclusions = ("fixture-first-party",)
    limits = AcquisitionLimits(4, 64, 4, 100, 1 << 20, 1 << 20, len(external), 2 << 20, 16 << 20)
    assert len(seed) > limits.max_wheel_bytes
    with dependencies.retain_uv_compile(
        uv, [
            str(input_file), "--python", sys.executable, "--python-version", target["environment"]["python_full_version"],
            "--only-binary", ":all:", "--no-python-downloads", "--system-certs",
            "--format", "pylock.toml", "--output-file", str(lock),
        ], cwd=tmp_path, env=dict(os.environ), deadline=deadline, native_target=True,
        excluded_local_packages=exclusions, _projection=projection,
    ) as transaction, hold_compile_inputs(transaction, deadline):
        authority = SimpleNamespace(identity=SimpleNamespace(document=lambda: {"source_commit": "a" * 40}))
        _, feed, floor, cutoffs = _guarded_inputs(
            authority, transaction, projection, uv=uv, download_origins=(), exclusions=exclusions, deadline=deadline,
        )
        seeds = (HeldWheel(path, digest, uploaded, False, False),)
        guarded = compile_guarded(
            transaction, projection[1], feed, floor=floor, cutoffs=cutoffs, exclusions=exclusions,
            target_tags=target["tags"], limits=limits, wheel_limits=replace(wheel_limits(), max_archive_bytes=len(external)),
            deadline=deadline, procutil=_procutil(), held_wheels=seeds, max_held_bytes=len(seed) - (refusal == "budget"),
        )
        if refusal:
            with pytest.raises(ValueError) as error, guarded:
                pytest.fail("the resolver admitted a refused held wheel")
            if refusal == "missing":
                assert isinstance(error.value, GuardedWitnessError)
                assert error.value.code == "WITNESS_MISSING"
                assert str(path) not in str(error.value)
            assert not state["requests"] and not lock.exists()
            return
        with guarded as (witness, downloads, _budget):
            content = lock.read_bytes()
            pins = _wheel_pins(content, target, deadline, prefer_target_tags=True)
            verify_lock_witness(content, pins, witness, deadline)
            assert {item["name"]: item["sha256"] for item in pins} == {
                "seed": digest, "fixture": "sha256:" + external_digest,
            }
            assert (downloads / path.name).read_bytes() == seed
            assert set(witness["projects"]) == {"fixture"}
            external_requests = ["/simple/fixture/", "/files/" + FILENAME]
            assert [url for url, _ in state["requests"]] == external_requests
            tight = replace(limits, max_closure_bytes=witness["usage"]["wheel_bytes"])
            with consumer._complete_wheel_inputs(
                content, pins, witness, downloads, seeds, replace(feed, cutoffs={"seed": floor, "fixture": floor}),
                tight, deadline, _procutil(),
            ) as (paths, _, metadata_limits):
                assert sum(path.stat().st_size for path in paths.values()) == tight.max_closure_bytes
                assert metadata_limits.max_closure_bytes > 0
                assert metadata_limits.max_requests == tight.max_requests - witness["usage"]["requests"]
                assert metadata_limits.max_total_metadata_bytes == (
                    tight.max_total_metadata_bytes - witness["usage"]["metadata_bytes"]
                )
            assert [url for url, _ in state["requests"]] == external_requests
            metadata_only = {**witness, "served": [], "admitted": {}}
            with consumer._complete_wheel_inputs(
                content, pins, metadata_only, downloads, seeds, replace(feed, cutoffs={"seed": floor, "fixture": floor}),
                limits, deadline, _procutil(),
            ) as (paths, uploaded_by_name, _remaining):
                assert paths[path.name] == path
                assert paths[FILENAME].read_bytes() == external
                assert set(uploaded_by_name) == {"seed", "fixture"}
                assert set(consumer._check_graph(
                    {}, ["seed==1.0+cpu"], pins, SimpleNamespace(paths=paths), target, wheel_limits(), deadline,
                )) == {"seed", "fixture"}
            assert [url for url, _ in state["requests"]] == external_requests * 2
        with pytest.raises(FileNotFoundError, match="unrelated caller"), hold_seeds(
            seeds, floor=floor, cutoffs={}, exclusions=exclusions, tags=frozenset(sys_tags()), limits=limits,
            wheel_limits=wheel_limits(), max_bytes=len(seed), deadline=deadline,
        ):
            raise FileNotFoundError("unrelated caller")


@pytest.mark.parametrize(("fault", "code"), [
    ("unknown-url", "WITNESS_MISSING"),
    ("no-sha256", "WITNESS_MISSING"),
    ("not-served", "WITNESS_MISSING"),
    ("unoffered-name", "WITNESS_EXTRA_FILE"),
    ("wrong-digest", "WITNESS_HASH_MISMATCH"),
    ("wrong-candidate-set", "WITNESS_CANDIDATE_SET_MISMATCH"),
])
def test_witness_classifies_refusals_without_quoting_input(fault: str, code: str) -> None:
    url = "http://127.0.0.1:53121/fixture-private-route/" + FILENAME
    native_url = url
    if fault == "unknown-url":
        native_url = url.replace("fixture-private-route", "foreign-private-route")
    elif fault == "unoffered-name":
        native_url = url.replace(FILENAME, "private-extra-1.0-py3-none-any.whl")
    digest = "a" * 64
    native_hashes = "" if fault == "no-sha256" else ', hashes = {sha256 = "' + (
        "b" * 64 if fault == "wrong-digest" else digest
    ) + '"}'
    lock = f'[[packages]]\nname = "fixture"\nwheels = [{{url = "{native_url}"{native_hashes}}}]\n'
    selected = [{
        "name": "unselected" if fault == "wrong-candidate-set" else "fixture",
        "filename": FILENAME, "sha256": "sha256:" + digest,
    }]
    witness = {
        "offered": {url: {"filename": FILENAME, "sha256": "sha256:" + digest}},
        "served": [] if fault == "not-served" else [url],
    }

    with pytest.raises(GuardedWitnessError) as error:
        verify_lock_witness(lock.encode("ascii"), selected, witness, time.monotonic() + 10)

    assert error.value.code == code
    assert "private" not in str(error.value) and "127.0.0.1" not in str(error.value)
    assert digest not in str(error.value)


def test_descriptor_replacement_cannot_change_digest_bound_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    descriptor = tmp_path / "release.json"
    approved = b'{"profile":"cpu-query","artifacts":[],"source_commit":"approved"}'
    replacement = b'{"profile":"cpu-query","artifacts":[],"source_commit":"replacement"}'
    descriptor.write_bytes(approved)

    def reopen(path: Path, **_options: Any) -> dict[str, Any]:
        path.write_bytes(replacement)
        return {"profile": "cpu-query", "artifacts": [], "source_commit": "replacement"}

    monkeypatch.setattr(consumer, "verify_descriptor", reopen)
    with pytest.raises(ProfileError, match="verified release differs from the digest-bound descriptor"):
        consumer._release_inputs(
            descriptor, "approved", "sha256:" + hashlib.sha256(approved).hexdigest(), {}, time.monotonic() + 5,
        )


def test_release_projection_accepts_canonicalized_bound_versions_and_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    descriptor = tmp_path / "release.json"
    first = ("agent-index-engine", "agent-index-service")
    artifacts = [
        {"distribution": name, "file": f"{name}.whl", "version": "1.0.dev1"} for name in first
    ]
    canonical = {"artifacts": artifacts, "service_version": "1.0.dev1", "core_version": "1.0.dev1"}
    original = {
        "artifacts": [{**row, "version": "1.0-dev1"} for row in reversed(artifacts)],
        "service_version": "1.0-dev1", "core_version": "1.0-dev1",
    }
    data = json.dumps(original).encode("ascii")
    descriptor.write_bytes(data)
    monkeypatch.setattr(consumer, "verify_descriptor", lambda *args, **kwargs: canonical)
    monkeypatch.setattr(consumer, "inspect_release_wheel", lambda path, **kwargs: {
        "artifact": next(row for row in artifacts if row["file"] == path.name),
        "requires_python": ">=3.12", "provides_extra": ["native"], "requires_dist": ["fixture>=1"],
    })
    wheels, roots, requirements = consumer._release_inputs(
        descriptor, "approved", "sha256:" + hashlib.sha256(data).hexdigest(),
        {"environment": {"python_full_version": "3.12.16"}}, time.monotonic() + 5,
    )
    assert tuple(wheels) == first
    assert roots == ["agent-index-service[native]==1.0.dev1", "agent-index-engine==1.0.dev1"]
    assert requirements == ["fixture>=1"]


def test_release_projection_checks_first_party_interpreter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    descriptor = tmp_path / "release.json"
    data = b'{"artifacts":[{"distribution":"agent-index-service","file":"service.whl","version":"1"}]}'
    descriptor.write_bytes(data)
    artifact = {"distribution": "agent-index-service", "file": "service.whl", "version": "1"}
    monkeypatch.setattr(consumer, "verify_descriptor", lambda *args, **kwargs: {"artifacts": [artifact]})
    monkeypatch.setattr(consumer, "inspect_release_wheel", lambda *args, **kwargs: {
        "artifact": artifact, "requires_python": ">=3.12", "provides_extra": [], "requires_dist": [],
    })
    with pytest.raises(ProfileError, match="Requires-Python"):
        consumer._release_inputs(
            descriptor, "approved", "sha256:" + hashlib.sha256(data).hexdigest(),
            {"environment": {"python_full_version": "3.11.9"}}, time.monotonic() + 5,
        )


@pytest.mark.parametrize(("name", "version", "tag", "metadata_extra", "reason"), [
    ("foreign", "1.0", "py3-none-any", "", "identity or tags"),
    ("fixture", "2.0", "py3-none-any", "", "identity or tags"),
    ("fixture", "1.0", "py2-none-any", "", "identity or tags"),
    ("fixture", "1.0", "py3-none-any", "Requires-Python: >=99\n", "Requires-Python"),
    ("fixture", "1.0", "py3-none-any", "Requires-Dist: dep @ https://example.invalid/dep.whl\n", "direct dependency"),
])
def test_exact_inspected_archive_checks_metadata_not_only_hashes(
    tmp_path: Path, name: str, version: str, tag: str, metadata_extra: str, reason: str,
) -> None:
    data = _fixtures("fixture", "1.0", members={
        "fixture-1.0.dist-info/METADATA": (
            f"Metadata-Version: 2.4\nName: {name}\nVersion: {version}\n{metadata_extra}"
        ).encode("ascii"),
        "fixture-1.0.dist-info/WHEEL": f"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: {tag}\n".encode("ascii"),
    })
    path = tmp_path / FILENAME
    path.write_bytes(data)
    pins = [{"name": "fixture", "version": "1.0", "filename": FILENAME,
             "sha256": "sha256:" + hashlib.sha256(data).hexdigest()}]
    with pytest.raises(ProfileError, match=reason):
        consumer._check_graph(
            {}, ["fixture"], pins, SimpleNamespace(paths={FILENAME: path}),
            {"environment": default_environment()}, wheel_limits(), time.monotonic() + 5,
        )
