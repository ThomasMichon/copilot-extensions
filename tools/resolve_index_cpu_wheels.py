"""Freeze the standalone Index CPU wheel set; never install or select a service."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from typing import Any, Protocol, cast

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "libs/installer-engine"), str(ROOT / "services/index/src")]

import installer_dependency_policy as dependencies
from agent_index_service.release import inspect_wheel as inspect_release_wheel
from agent_index_service.release import verify_descriptor
from core_native_delivery import _producer_procutil, _read_document
from core_native_feed_errors import GuardedSelectionError, GuardedWitnessError
from core_native_feed_resolution import (
    compile_guarded, hold_compile_inputs, verify_guarded_cutoffs, verify_guarded_projects,
)
from core_native_feed_seed import HeldWheel
from core_native_feed_witness import lock_witness_offers
from installer_native_feed import NativeFeedInputs, capture_native_feed_inputs
from installer_wheel_acquisition import AcquisitionLimits, _unique, acquire_wheel_inputs
from installer_wheel_inputs import WheelError, WheelLimits, _check_deadline, _ordinary, inspect_wheel
from installer_wheel_snapshot import retain_wheel_inputs
from local_install_profile import registry_roots, wheel_limits
from packaging.markers import default_environment
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.tags import sys_tags
from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import Version
from runtime_profile import ProfileError, _reachable
from runtime_source_lock import _wheel_pins

_Record = dict[str, Any]
_procutil = cast(Callable[[], ModuleType], _producer_procutil)


class _WheelPaths(Protocol):
    @property
    def paths(self) -> Mapping[str, Path]: ...


def _bound_document(path: Path, expected: str, deadline: float) -> bytes:
    content = _read_document(path, deadline, limit=1 << 20, label="bound input")
    if "sha256:" + hashlib.sha256(content).hexdigest() != expected:
        raise ProfileError("bound input does not match the authorized digest")
    return content


def _require_python(requirement: str | None, version: str) -> None:
    if requirement and not SpecifierSet(requirement).contains(version, prereleases=True):
        raise ProfileError("wheel Requires-Python does not admit the selected interpreter")


def _canonical_descriptor(document: _Record) -> _Record:
    """Mirror the release verifier's version and artifact-order normalization."""
    for key in ("service_version", "core_version"):
        if key in document:
            document[key] = str(Version(document[key]))
    artifacts = document["artifacts"]
    for artifact in artifacts:
        artifact["version"] = str(Version(artifact["version"]))
    artifacts.sort(key=lambda artifact: artifact["distribution"])
    return document


def _release_inputs(
    descriptor: Path, commit: str, expected: str, target: _Record, deadline: float,
) -> tuple[dict[str, _Record], list[str], list[str]]:
    bound_release = json.loads(_bound_document(descriptor, expected, deadline), object_pairs_hook=_unique)
    release = verify_descriptor(descriptor, expected_source_commit=commit, profile="cpu-query")
    if json.dumps(release, sort_keys=True) != json.dumps(_canonical_descriptor(bound_release), sort_keys=True):
        raise ProfileError("verified release differs from the digest-bound descriptor")
    names = frozenset(row["distribution"] for row in release["artifacts"])
    wheels = {}
    for row in release["artifacts"]:
        _check_deadline(deadline)
        name = row["distribution"]
        value = inspect_release_wheel(descriptor.parent / row["file"], distributions=names)
        if value["artifact"] != row:
            raise ProfileError("released first-party wheel differs from its descriptor")
        _require_python(value["requires_python"], target["environment"]["python_full_version"])
        wheels[name] = {
            "version": row["version"], "requires_dist": value["requires_dist"],
            "provides_extras": value["provides_extra"],
        }
    roots = [
        "agent-index-service[native]==" + wheels["agent-index-service"]["version"],
        "agent-index-engine==" + wheels["agent-index-engine"]["version"],
    ]
    requirements = sorted({
        req for root in roots for req in registry_roots(wheels, root, target["environment"], deadline=deadline)
    })
    return wheels, roots, requirements


def _capture(
    transaction: dependencies.RetainedUVInstall, projections: list[str], uv: str, cutoff_policy: _Record,
    deadline: float, *, wheels: Sequence[Mapping[str, Any]], exclusions: tuple[str, ...],
) -> NativeFeedInputs:
    def public_identity(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    feed = capture_native_feed_inputs(
        transaction, projections[1], projections[0], None, cutoff_policy, uv, deadline,
        wheels=[dict(wheel) for wheel in wheels], profile_policy="native-source-profile", opaque_identity=public_identity,
        excluded_local_packages=exclusions, allow_public_indexes=True,
    )
    if (
        len(feed.feeds) != 1 or feed.feeds[0].index_url != "https://pypi.org/simple"
        or feed.feeds[0].headers or feed.proxies
    ):
        raise ProfileError("CPU qualification requires the admitted anonymous default registry")
    return feed


def _check_graph(
    first: dict[str, _Record], roots: list[str], selected: Sequence[Mapping[str, Any]], retained: _WheelPaths,
    target: _Record, limits: WheelLimits, deadline: float,
) -> dict[str, set[str]]:
    observed = dict(first)
    for item in selected:
        name, filename = item["name"], item["filename"]
        if name in observed or name == "triton" or name.startswith(("cuda-", "nvidia-", "rocm-")):
            raise ProfileError("CPU closure contains a first-party replacement or an accelerator package")
        path = retained.paths[filename]
        facts = inspect_wheel(path, sha256=item["sha256"], limits=limits, deadline=deadline)
        wheel_name, wheel_version, _, tags = parse_wheel_filename(filename)
        if (
            wheel_name != name or wheel_version != Version(item["version"])
            or canonicalize_name(facts.name) != wheel_name or Version(facts.version) != wheel_version
            or set(facts.tags) != {str(tag) for tag in tags}
        ):
            raise ProfileError("inspected wheel identity or tags differ from the selected file")
        _require_python(facts.requires_python, target["environment"]["python_full_version"])
        observed[name] = {
            "version": facts.version, "requires_dist": facts.requires_dist,
            "provides_extras": list(facts.provides_extras),
        }
    graph = {name: (wheel, [Requirement(req) for req in wheel["requires_dist"]]) for name, wheel in observed.items()}
    if any(req.url is not None for _, requirements in graph.values() for req in requirements):
        raise ProfileError("inspected closure contains a direct dependency")
    wanted = _reachable(graph, roots, target["environment"], deadline)
    if set(wanted) != set(observed):
        raise ProfileError("CPU closure contains an unreachable wheel")
    return wanted


def _seed_inputs(receipt: Path, expected: str, deadline: float) -> tuple[tuple[HeldWheel, ...], datetime]:
    document = json.loads(_bound_document(receipt, expected, deadline), object_pairs_hook=_unique)
    if document.get("schema") != 1 or not isinstance(document.get("files"), list):
        raise ProfileError("unsupported held-wheel receipt")
    wheels = []
    for row in document["files"]:
        filename = row["filename"]
        if Path(filename).name != filename or "/" in filename or "\\" in filename:
            raise ProfileError("held-wheel receipt has a foreign filename")
        wheels.append(HeldWheel(
            receipt.parent / "wheels" / filename, row["sha256"], row["uploaded"],
            row["yanked"], row["withdrawn"],
        ))
    if not wheels or not any(w.path.name.startswith("torch-") and "+cpu-" in w.path.name for w in wheels):
        raise ProfileError("CPU qualification requires an admitted CPU Torch wheel")
    cutoff = datetime.fromisoformat(document["upload_cutoff_utc"])
    if cutoff.tzinfo is None or cutoff > datetime.now(timezone.utc) - timedelta(days=7):
        raise ProfileError("held-wheel receipt does not preserve the seven-day seasoning floor")
    return tuple(wheels), cutoff


@contextmanager
def _complete_wheel_inputs(
    lock: bytes, selected: Sequence[Mapping[str, Any]], witness: _Record, downloads: Path,
    seeds: tuple[HeldWheel, ...], feed: NativeFeedInputs, limits: AcquisitionLimits,
    deadline: float, procutil: ModuleType,
) -> Iterator[tuple[dict[str, Path], dict[str, str], AcquisitionLimits]]:
    offers, served = lock_witness_offers(lock, selected, witness, deadline)
    held = {seed.path.name: seed for seed in seeds}
    paths, remote = {}, []
    completed = dict(served)
    evidence_by_url = dict(witness["admitted"])
    verified = [item for item in selected if item["name"] in served]
    verify_guarded_cutoffs(verified, served, witness, feed.cutoffs, deadline=deadline)
    held_bytes = 0
    for item in selected:
        name, filename = item["name"], item["filename"]
        if name in served:
            paths[filename] = downloads / filename
        elif len(offers[name]) != 1:
            raise GuardedWitnessError("WITNESS_CANDIDATE_SET_MISMATCH", "unserved wheel has ambiguous exact offers")
        elif name in witness["held_wheels"]:
            seed = held[filename]
            paths[filename] = seed.path
            completed[name] = offers[name][0]
            evidence_by_url[completed[name]] = {
                "upload-time": seed.uploaded, "requires-python": None,
                "yanked": seed.yanked, "withdrawn": seed.withdrawn,
            }
            held_bytes += _ordinary(seed.path).st_size
        else:
            remote.append(dict(item))
    remaining = replace(
        limits,
        max_requests=limits.max_requests - witness["usage"]["requests"],
        max_redirects=limits.max_redirects - witness["usage"]["redirects"],
        max_total_metadata_bytes=limits.max_total_metadata_bytes - witness["usage"]["metadata_bytes"],
        max_closure_bytes=limits.max_closure_bytes - witness["usage"]["wheel_bytes"] - held_bytes,
        max_temporary_bytes=limits.max_temporary_bytes - 3 * witness["usage"]["wheel_bytes"] - held_bytes,
    )
    if remaining.max_closure_bytes < 0:
        raise ProfileError("exact wheel closure exceeded its byte budget")
    try:
        with (acquire_wheel_inputs(
            remote, feeds=feed.feeds, download_origins=feed.download_origins,
            cutoffs=feed.cutoffs, policy_id=feed.policy_id, limits=remaining,
            deadline=deadline, ssl_context=feed.context, proxies=feed.proxies, procutil=procutil,
        ) if remote else nullcontext()) as acquired:
            if acquired is not None:
                evidence = acquired.evidence()
                observed = {row["filename"]: row for row in evidence["files"]}
                wanted = {item["filename"] for item in remote}
                if observed.keys() - wanted:
                    raise GuardedWitnessError("WITNESS_EXTRA_FILE", "exact acquisition returned another file set")
                if wanted - observed.keys():
                    raise GuardedWitnessError("WITNESS_MISSING", "exact acquisition omitted a selected file")
                for item in remote:
                    name, filename = item["name"], item["filename"]
                    row = observed[filename]
                    if row["sha256"] != item["sha256"]:
                        raise GuardedWitnessError("WITNESS_HASH_MISMATCH", "acquired and selected digests differ")
                    paths[filename] = acquired.snapshot.paths[filename]
                    completed[name] = offers[name][0]
                    evidence_by_url[completed[name]] = {
                        "upload-time": row["uploaded"], "requires-python": row.get("requires_python"),
                        "yanked": row["yanked"], "withdrawn": row["withdrawn"],
                    }
                remaining = replace(
                    remaining, max_requests=remaining.max_requests - evidence["request_count"],
                    max_redirects=remaining.max_redirects - evidence["redirect_count"],
                    max_total_metadata_bytes=remaining.max_total_metadata_bytes - evidence["metadata_bytes"],
                    max_closure_bytes=remaining.max_closure_bytes - evidence["wheel_bytes"],
                )
            verify_guarded_cutoffs(
                selected, completed, {**witness, "admitted": evidence_by_url}, feed.cutoffs, deadline=deadline,
            )
            metadata_limits = replace(remaining, max_closure_bytes=max(1, remaining.max_closure_bytes))
            yield paths, {name: evidence_by_url[url]["upload-time"] for name, url in completed.items()}, metadata_limits
    except WheelError as error:
        if str(error) in {
            "acquired wheel digest differs from the exact lock",
            "selected wheel index digest differs from the exact lock",
            "wheel snapshot source digest or size mismatch",
            "retained wheel snapshot digest changed",
        }:
            raise GuardedWitnessError("WITNESS_HASH_MISMATCH", "retained and selected digests differ") from None
        raise


def resolve(
    descriptor: Path, commit: str, release_sha: str, receipt: Path, receipt_sha: str, output: Path, uv: str,
    *, timeout: int, max_bytes: int,
) -> _Record:
    if any(not isinstance(path, Path) or not path.is_absolute() for path in (descriptor, receipt, output)):
        raise ProfileError("CPU qualification requires absolute input and output paths")
    if os.path.lexists(output) or any(output.is_relative_to(path.parent) for path in (descriptor, receipt)):
        raise ProfileError("CPU qualification needs a new, disjoint output directory")
    deadline = time.monotonic() + timeout
    environment = default_environment()
    target: _Record = {"environment": environment, "tags": [str(tag) for tag in sys_tags()], "device": "cpu"}
    first, roots, requirements = _release_inputs(descriptor, commit, release_sha, target, deadline)
    seeds, cutoff = _seed_inputs(receipt, receipt_sha, deadline)
    policy = {
        "policyId": "seasoned-default-pypi",
        "selection": {"downloadOrigins": ["https://files.pythonhosted.org"]},
    }
    limits = AcquisitionLimits(
        128, 3072, 48, 24000, 12 << 20, 96 << 20, 128 << 20, max_bytes, 6 * max_bytes, max_workers=4,
    )
    limits.verify()
    exclusions = tuple(sorted(first))
    with tempfile.TemporaryDirectory(prefix="index-cpu-closure-", dir=output.parent) as temp:
        work = Path(temp)
        requirements_file, native_lock, config = (work / name for name in ("registry.in", "pylock.toml", "uv.toml"))
        requirements_file.write_text("\n".join(requirements) + "\n", encoding="utf-8")
        config.write_text("system-certs = true\n", encoding="utf-8")
        env = {
            "PATH": os.defpath, "HOME": temp, "XDG_CONFIG_HOME": temp, "TMPDIR": temp,
            "UV_CONFIG_FILE": str(config), "UV_CACHE_DIR": str(work / "cache"),
        }
        projection: list[str] = []
        with dependencies.retain_uv_compile(
            uv, [
                str(requirements_file), "--python", sys.executable, "--python-version",
                environment["python_full_version"], "--only-binary", ":all:", "--no-python-downloads",
                "--system-certs", "--format", "pylock.toml", "--output-file", str(native_lock),
            ], cwd=work, env=env, deadline=deadline, native_target=True,
            excluded_local_packages=exclusions, _projection=projection, now=cutoff + timedelta(days=7),
        ) as transaction, hold_compile_inputs(transaction, deadline):
            feed = _capture(transaction, projection, uv, policy, deadline, wheels=[], exclusions=exclusions)
            procutil = _procutil()
            with compile_guarded(
                transaction, projection[1], feed, floor=cutoff, cutoffs={}, exclusions=exclusions,
                target_tags=target["tags"], limits=limits, wheel_limits=wheel_limits(),
                deadline=deadline, procutil=procutil, held_wheels=seeds, max_held_bytes=min(max_bytes, 256 << 20),
            ) as (witness, downloads, snapshot_budget):
                lock = _read_document(native_lock, deadline, limit=4 << 20, label="native wheel selection")
                selected = _wheel_pins(lock, target, deadline, prefer_target_tags=True)
                final = _capture(transaction, projection, uv, policy, deadline, wheels=selected, exclusions=exclusions)
                if final.policy_id != feed.policy_id:
                    raise ProfileError("native registry policy changed during resolution")
                digests = {item["filename"]: item["sha256"] for item in selected}
                # UV can finalize a wheel pin from shared metadata without retrieving that exact archive.
                with _complete_wheel_inputs(
                    lock, selected, witness, downloads, seeds, final, limits, deadline, procutil,
                ) as (inputs, admission, remaining), retain_wheel_inputs(
                    inputs, digests, max_wheels=limits.max_packages, max_archive_bytes=256 << 20,
                    max_total_bytes=max_bytes, max_snapshot_bytes=snapshot_budget, deadline=deadline,
                ) as retained:
                    wanted = _check_graph(
                        first, roots, selected, retained, target,
                        replace(wheel_limits(), max_archive_bytes=256 << 20), deadline,
                    )
                    lines = []
                    for item in sorted(selected, key=lambda row: row["name"]):
                        name = item["name"]
                        extras = "[" + ",".join(sorted(wanted[name])) + "]" if wanted[name] else ""
                        lines.append(f'{name}{extras}=={item["version"]} --hash={item["sha256"]}')
                    provenance = {
                        "schema": 1, "source_commit": commit, "release_descriptor_sha256": release_sha,
                        "held_receipt_sha256": receipt_sha, "registry_policy": final.policy_id,
                        "upload_cutoff_utc": cutoff.isoformat(),
                        "files": [
                            {**item, "uploaded": admission[item["name"]],
                             "source": "held" if item["name"] in witness["held_wheels"] else "seasoned-default-pypi"}
                            for item in selected
                        ],
                    }
                    verify_guarded_projects(
                        final, witness["projects"], limits=remaining, wheel_limits=wheel_limits(),
                        target_tags=target["tags"], deadline=deadline, procutil=procutil,
                    )
                    staged = work / "verified-wheels"
                    staged.mkdir(mode=0o700)
                    for filename, archive in retained.archives.items():
                        _check_deadline(deadline)
                        archive.seek(0)
                        with (staged / filename).open("xb") as destination:
                            shutil.copyfileobj(archive, destination, length=1 << 20)
                    retained.verify()
        _bound_document(receipt, receipt_sha, deadline)
        _release_inputs(descriptor, commit, release_sha, target, deadline)
        with retain_wheel_inputs(
            {name: staged / name for name in digests}, digests, max_wheels=limits.max_packages,
            max_archive_bytes=256 << 20, max_total_bytes=max_bytes, max_snapshot_bytes=max_bytes,
            deadline=deadline,
        ):
            output.mkdir(mode=0o700)
            staged.rename(output / "wheels")
            with (output / "closure-receipt.json").open("x", encoding="ascii") as file:
                json.dump(provenance, file, sort_keys=True)
                file.write("\n")
            with (output / "requirements.lock").open("x", encoding="ascii") as file:
                file.write("\n".join(lines) + "\n")
    return {"selected": len(selected), "held": len(seeds), "source_commit": commit}


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("descriptor", "receipt", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("commit", "release-sha", "receipt-sha", "uv"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--timeout", type=int, required=True)
    parser.add_argument("--max-bytes", type=int, required=True)
    args = parser.parse_args(argv)
    if args.timeout <= 0 or args.max_bytes <= 0:
        parser.error("timeout and byte budget must be positive")
    os.umask(0o077)
    try:
        result = resolve(**vars(args))
    except GuardedWitnessError as error:
        parser.exit(2, f"{error}\n")
    except GuardedSelectionError as error:
        if str(error) == "guarded candidate changed after acquisition":
            parser.exit(2, "WITNESS_HASH_MISMATCH: guarded candidate changed after acquisition\n")
        raise
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
