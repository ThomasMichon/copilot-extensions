"""Prepare one admitted Git application and existing wheels; never build or install."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime
from functools import partial
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any, cast
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))

from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import Version

import local_install_source as source
import local_install_profile as profiles
from application_sources import application_sources
from artifact_bundle_validation import validate_wheel_sources
from build_toolchain_lock import _query_marker_environment
from installer_wheel_inputs import _check_deadline, inspect_archive
from installer_wheel_snapshot import retain_wheel_inputs
from runtime_profile import ProfileError
from runtime_profile_wheels import profile_wheel_inputs

CONTRACT = {
    "schema": "copilot-extensions.closed-wheel-source-preparation",
    "version": 1,
}


def prepare(
    repository: Path, commit: str, component: str, output: Path, *,
    archives: Mapping[str, Path], digests: Mapping[str, str],
    target: dict[str, Any], roots: list[str], artifact_provenance: dict[str, Any],
    policy_id: str, acquisition_id: str, uv: str, deadline: float,
) -> Path:
    """Compose the canonical Source, wheel profile, application and actual UV lock.

    The caller independently admits the Git source, wheel digests, target, policy
    and tooling. Consistency checks here do not confer source/feed approval.
    Source code and backends are data only. Occupied or partial output is retained.
    """
    _check_deadline(deadline)
    if (
        not isinstance(component, str) or component.startswith("standalone:")
        or not isinstance(artifact_provenance, dict) or not artifact_provenance
        or not output.is_absolute()
        or not isinstance(uv, str) or not Path(uv).is_absolute() or not Path(uv).is_file()
        or set(archives) != set(digests)
    ):
        raise ValueError("closed-wheel preparation requires explicit source, wheels, provenance and tooling")
    output = Path(source.native_retained_path(output))
    provenance = json.loads(json.dumps(artifact_provenance, allow_nan=False))
    if len(json.dumps(provenance).encode("utf-8")) > 4 << 20:
        raise ValueError("source artifact provenance exceeds its document bound")
    environment = _query_marker_environment(Path(sys.executable), deadline=deadline)
    if target.get("environment") != environment:
        raise ProfileError("closed-wheel preparation target differs from its selected native interpreter")
    # Retain exact admitted bytes before any source output or child operation.
    with retain_wheel_inputs(
        dict(archives), dict(digests), max_wheels=256, max_archive_bytes=128 << 20,
        max_total_bytes=512 << 20, max_snapshot_bytes=1 << 30, deadline=deadline,
    ) as retained:
        record = source.compose(
            repository, commit, None, output, projects=(component,),
            closed_wheel_source=True, deadline=deadline,
        )
        _roster, _selected, payloads, identities = source._source_projects(
            output / "source", record, (component,),
        )
        payload, identity = payloads[component], identities[component]
        metadata = profiles.dependencies._toml(payload / "pyproject.toml")
        declared_sources = application_sources(metadata)
        name = canonicalize_name(metadata["project"]["name"])
        associated: dict[str, Any] | None = None
        for filename, archive in retained.archives.items():
            _check_deadline(deadline)
            if canonicalize_name(parse_wheel_filename(filename)[0]) != name:
                continue
            facts = inspect_archive(archive, limits=profiles.wheel_limits(), deadline=deadline)
            if canonicalize_name(facts.name) != name:
                continue
            if associated is not None or Version(facts.version) != Version(identity.package_version):
                raise ProfileError("source requires one matching first-party wheel")
            with zipfile.ZipFile(archive) as bundle:
                validate_wheel_sources(
                    bundle, dict(facts.member_hashes), source_dir=payload,
                    prefix=facts.prefix, metadata=facts.metadata,
                    candidate_root=output / "source",
                )
            _check_deadline(deadline)
            associated = {
                "name": name, "version": facts.version, "filename": filename,
                "sha256": retained.digests[filename],
            }
        if associated is None:
            raise ProfileError("closed-wheel inputs omit their source-associated application")
        record["projects"] = {component: {
            "payload": payload.relative_to(output).as_posix(),
            "source": identity.document(), "input_mode": "closed-wheels",
            "source_artifact": {
                "schema": "copilot-extensions.source-associated-wheel", "version": 1,
                "source": identity.document(), "wheel": associated,
                "provenance": provenance,
            },
        }}
        (output / source.MANIFEST).write_text(
            json.dumps(record, sort_keys=True, indent=2) + "\n", encoding="utf-8",
        )
        selected = profiles.source_inputs.select_project(output, component)
        profile = profiles.complete_profile(
            selected, target, roots, retained, policy_id=policy_id,
            acquisition_id=acquisition_id, deadline=deadline,
        )
        if {row["filename"] for row in profile.record()["wheels"]} != set(retained.archives):
            raise ProfileError("closed-wheel inputs contain unselected distributions")
        if declared_sources:
            wheels = {row["name"]: row for row in profile.record()["wheels"]}
            wheels[name] = {**wheels[name], "application_sources": declared_sources}
            for root in roots:
                profiles.registry_roots(
                    wheels, root, target["environment"], deadline=deadline,
                )
        inputs = profile_wheel_inputs(
            profile, retained, max_archive_bytes=512 << 20, max_unpacked_bytes=1 << 30,
            max_metadata_bytes=4 << 20, limits=profiles.wheel_limits(), deadline=deadline,
        )
        inputs.verify()
        prepared = profiles._write_snapshot(
            selected, output, profile, retained, deadline=deadline, uv=uv,
            source_in_place=True,
        )
        inputs.verify()
        # All original application bytes, including development metadata, remain
        # bound to the same Source identity after emission and the owned UV lock.
        if profiles.source_inputs.select_project(prepared, component).identity != identity:
            raise ProfileError("original application source changed during preparation")
        return prepared


_BATCH_MAX_WORKERS = 4
_ACQUISITION_CHUNK_LIMIT = 200


@dataclass(frozen=True)
class _LockedComponent:
    index: int
    component: str
    profile_output: Path
    selected: Any
    wheels: dict[str, dict[str, Any]]
    record: dict[str, Any]
    policy: dict[str, Any]
    feed: Any


def _first_party_with_cache(
    snapshot: Path, component: str, *, deadline: float,
    cache: dict[str, tuple[Any, dict[str, dict[str, Any]]]], lock: threading.Lock,
) -> tuple[Any, dict[str, dict[str, Any]]]:
    def _cached(name: str) -> tuple[Any, dict[str, dict[str, Any]]]:
        with lock:
            hit = cache.get(name)
        if hit is not None:
            return hit
        value = profiles._associated_first_party(snapshot, deadline=deadline, component=name)
        with lock:
            return cache.setdefault(name, value)

    return profiles.first_party(snapshot, deadline=deadline, component=component, _associated_loader=_cached)


def _transport_key(feed: Any) -> tuple[Any, ...]:
    from installer_wheel_acquisition import _tls_record

    return (
        tuple((item.identity, item.index_url, item.headers) for item in feed.feeds),
        tuple(feed.download_origins),
        tuple(sorted(feed.proxies.items())),
        json.dumps(_tls_record(feed.context), sort_keys=True),
    )


def _pack_acquisition_chunks(
    items: list[_LockedComponent],
) -> list[tuple[list[dict[str, Any]], dict[str, datetime]]]:
    """Deduplicate third-party wheels across components into conflict-free chunks."""
    dedup: dict[tuple[str, str], tuple[dict[str, Any], datetime]] = {}
    for locked in items:
        for row in locked.record["files"]:
            key = (row["filename"], row["sha256"])
            cutoff = locked.feed.cutoffs[canonicalize_name(row["name"])]
            prev = dedup.get(key)
            dedup[key] = (dict(row), cutoff) if prev is None else (prev[0], min(prev[1], cutoff))
    chunks: list[tuple[list[dict[str, Any]], dict[str, datetime], set[str], set[str]]] = []
    for _key, (row, cutoff) in sorted(dedup.items()):
        pkg, folded = canonicalize_name(row["name"]), row["filename"].casefold()
        for rows, cutoffs, seen_pkgs, seen_files in chunks:
            if len(rows) < _ACQUISITION_CHUNK_LIMIT and pkg not in seen_pkgs and folded not in seen_files:
                rows.append(row)
                cutoffs[pkg] = cutoff
                seen_pkgs.add(pkg)
                seen_files.add(folded)
                break
        else:
            chunks.append(([row], {pkg: cutoff}, {pkg}, {folded}))
    return [(rows, cutoffs) for rows, cutoffs, _p, _f in chunks]


def prepare_applications_batch(
    snapshot: Path, output: Path, components: list[str], *,
    extras: dict[str, list[str]], projects: dict[str, str],
    record: dict[str, Any], uv: str, deadline: float,
) -> dict[str, str]:
    """Prepare multiple applications with parallel lock/snapshot steps and deduplicated acquisition."""
    from installer_source_build import frozen_procutil
    from installer_wheel_acquisition import AcquisitionLimits, acquire_wheel_inputs
    from local_install_adopter import producer_procutil
    from packaging.tags import sys_tags
    from runtime_source_lock import _wheel_pins

    total = len(components)
    max_workers = min(_BATCH_MAX_WORKERS, max(1, total))
    environment = (
        profiles._BATCH_MARKER_ENVIRONMENT
        if profiles._BATCH_MARKER_ENVIRONMENT is not None
        else _query_marker_environment(Path(sys.executable), deadline=deadline)
    )
    target: dict[str, Any] = {"environment": environment, "tags": [str(tag) for tag in sys_tags()], "device": "cpu"}
    fp_cache: dict[str, tuple[Any, dict[str, dict[str, Any]]]] = {}
    fp_lock, print_lock = threading.Lock(), threading.Lock()

    def _say(message: str) -> None:
        with print_lock:
            print(message, file=sys.stderr, flush=True)

    def _lock_one(index: int, component: str) -> _LockedComponent:
        _check_deadline(deadline)
        _say(f"[prepare] ({index}/{total}) {component}")
        selected, wheels = _first_party_with_cache(
            snapshot, component, deadline=deadline, cache=fp_cache, lock=fp_lock,
        )
        sel_extras = profiles.engine._selected_extras(selected.payload, tuple(extras.get(component, ())))
        pkg_name = profiles.engine._package_name(selected.payload)
        if pkg_name not in wheels:
            raise ProfileError("associated closure has no selected project wheel")
        root = f"{pkg_name}{'[' + ','.join(sel_extras) + ']' if sel_extras else ''}=={wheels[pkg_name]['version']}"
        requirements = profiles.registry_roots(wheels, root, environment, deadline=deadline)
        profile_output = output / component
        profile_output.mkdir(parents=True, exist_ok=False)
        req_file = profile_output / "registry.in"
        req_file.write_text("\n".join(requirements) + "\n", encoding="utf-8")
        native = profile_output / "pylock.toml"
        projections: list[str] = []
        with profiles.dependencies.retain_uv_compile(
            uv, [
                str(req_file), "--python", sys.executable, "--python-version", environment["python_full_version"],
                "--only-binary", ":all:", "--no-python-downloads", "--format", "pylock.toml",
                "--output-file", str(native), "--system-certs",
            ], cwd=profile_output, env=dict(os.environ), deadline=deadline, native_target=True, _projection=projections,
        ) as transaction:
            profiles._profile_feed(selected, transaction, projections, uv=uv, download_origins=(), wheels=None, deadline=deadline)
            res = subprocess.run(
                list(transaction.argv), cwd=transaction.cwd, env=transaction.environment,
                capture_output=True, text=True, timeout=deadline - time.monotonic(), creationflags=profiles._HEADLESS,
            )
            if res.returncode:
                raise ProfileError(f"native registry resolution failed: {res.stderr.strip()}")
            _check_deadline(deadline)
            with native.open("rb") as stream:
                content = stream.read((4 << 20) + 1)
            if len(content) > 4 << 20:
                raise ProfileError("native registry lock exceeds its document budget")
            files = cast(list[dict[str, Any]], _wheel_pins(content, target, deadline, prefer_target_tags=True))
            policy, feed = profiles._profile_feed(
                selected, transaction, projections, uv=uv, download_origins=(), wheels=files, deadline=deadline,
            )
        lock_record: dict[str, Any] = {
            "phase": "registry-locked", "install_ready": False, "source": selected.identity.document(),
            "target": target, "roots": [root], "registry_roots": requirements, "files": files, "first_party": wheels,
        }
        return _LockedComponent(index, component, profile_output, selected, wheels, lock_record, policy, feed)

    def _run_pool(tasks: list[Callable[[], Any]]) -> list[Any]:
        with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="profile-batch") as pool:
            return [f.result() for f in [pool.submit(fn) for fn in tasks]]

    locked_items: list[_LockedComponent] = _run_pool([
        partial(_lock_one, idx, comp) for idx, comp in enumerate(components, start=1)
    ])
    limits = AcquisitionLimits(
        max_packages=256, max_requests=2048, max_redirects=128, max_candidates_per_project=100_000,
        max_index_bytes=16 << 20, max_total_metadata_bytes=128 << 20, max_wheel_bytes=128 << 20,
        max_closure_bytes=512 << 20, max_temporary_bytes=1 << 30,
    )
    groups: dict[tuple[Any, ...], list[_LockedComponent]] = {}
    for item in locked_items:
        if item.record["files"]:
            groups.setdefault(_transport_key(item.feed), []).append(item)

    acquired_lookup: dict[tuple[tuple[Any, ...], str, str], tuple[Path, dict[str, Any]]] = {}
    snapshots: dict[str, str] = {}
    with ExitStack() as owner:
        for group_key, group_items in groups.items():
            rep = group_items[0]
            packages = set(profiles.engine._package_roots(rep.selected.payload))
            associated = {row.get("wheel_directory") for row in rep.wheels.values()}
            for project in rep.selected.record["projects"].values():
                if project.get("wheels") in associated:
                    packages.update(profiles.engine._package_roots(profiles.source_inputs._member(snapshot, project["payload"])))
            procutil = producer_procutil(rep.selected.record)
            packages.update(profiles._embedded_procutil(owner, snapshot, rep.selected, packages) if procutil is None else ())
            effective_procutil = procutil or frozen_procutil(
                profiles.engine.FrozenInputs(rep.selected.payload, tuple(sorted(packages)), rep.selected.identity.assembly_hash)
            )
            for chunk_files, chunk_cutoffs in _pack_acquisition_chunks(group_items):
                acquired = owner.enter_context(acquire_wheel_inputs(
                    chunk_files, feeds=rep.feed.feeds, download_origins=rep.feed.download_origins,
                    cutoffs=chunk_cutoffs, policy_id=rep.feed.policy_id, limits=limits, deadline=deadline,
                    ssl_context=rep.feed.context, proxies=rep.feed.proxies, procutil=effective_procutil,
                ))
                ev_rows = {(r["filename"], r["sha256"]): r for r in acquired.evidence().get("files", [])}
                for row in chunk_files:
                    pair = (row["filename"], row["sha256"])
                    acquired_lookup[(group_key, row["filename"], row["sha256"])] = (
                        acquired.snapshot.paths[row["filename"]], ev_rows[pair],
                    )

        def _emit_one(item: _LockedComponent) -> tuple[str, str]:
            _check_deadline(deadline)
            project = item.selected.project
            archives: dict[str, Path] = {}
            comp_ev_files: list[dict[str, Any]] = []
            if item.record["files"]:
                gkey = _transport_key(item.feed)
                for row in item.record["files"]:
                    path_obj, ev_row = acquired_lookup[(gkey, row["filename"], row["sha256"])]
                    archives[row["filename"]] = path_obj
                    comp_ev_files.append(ev_row)
            archives.update({
                w["filename"]: profiles.source_inputs._member(snapshot, w.get("wheel_directory", project["wheels"]) + "/" + w["filename"])
                for w in item.wheels.values()
            })
            expected = {r["filename"]: r["sha256"] for r in (*item.record["files"], *item.wheels.values())}
            if len(archives) != len(item.record["files"]) + len(item.wheels):
                raise ProfileError("registry and associated first-party wheel filenames collide")
            with retain_wheel_inputs(
                archives, expected, max_wheels=256, max_archive_bytes=128 << 20,
                max_total_bytes=512 << 20, max_snapshot_bytes=1 << 30, deadline=deadline,
            ) as retained:
                profile = profiles.complete_profile(
                    item.selected, item.record["target"], item.record["roots"], retained,
                    policy_id=item.policy["policyId"], acquisition_id=item.feed.policy_id, deadline=deadline,
                )
                runtime = retained.subset(tuple(r["filename"] for r in profile.record()["wheels"]))
                inputs = profile_wheel_inputs(
                    profile, runtime, max_archive_bytes=512 << 20, max_unpacked_bytes=1 << 30,
                    max_metadata_bytes=4 << 20, limits=profiles.wheel_limits(), deadline=deadline,
                )
                inputs.verify()
                prepared = profiles._write_snapshot(item.selected, item.profile_output, profile, retained, deadline=deadline, uv=uv)
                inputs.verify()
                if comp_ev_files:
                    ev_doc = {
                        "schema": "copilot-extensions.wheel-acquisition", "version": 1,
                        "policy_id": item.feed.policy_id, "files": comp_ev_files,
                        "wheel_bytes": sum(int(r.get("size", 0)) for r in comp_ev_files),
                    }
                    (item.profile_output / "acquisition.json").write_bytes(
                        json.dumps(ev_doc, sort_keys=True, separators=(",", ":")).encode("ascii")
                    )
            item.record.update({"phase": "profile-prepared", "install_ready": True, "snapshot": str(prepared)})
            if profiles.source_inputs.select_project(snapshot, item.component).identity != item.selected.identity:
                raise ProfileError("selected source changed during native resolution")
            (item.profile_output / "registry-lock.json").write_text(json.dumps(item.record, sort_keys=True), encoding="utf-8")
            expected_path = item.profile_output / "snapshot"
            if item.record.get("phase") != "profile-prepared" or item.record.get("install_ready") is not True or item.record.get("snapshot") != str(expected_path):
                raise ProfileError("application profile did not complete its selected snapshot")
            if item.record.get("source") != record["projects"][projects[item.component]]["source"]:
                raise ProfileError("prepared application differs from the selected source")
            _say(f"[prepare] ({item.index}/{total}) {item.component}: ready")
            return item.component, str(expected_path)

        for comp, snap_path in _run_pool([partial(_emit_one, item) for item in locked_items]):
            snapshots[comp] = snap_path

    def _verify_one(comp: str, snap_path: str) -> None:
        prepared_snapshot = Path(snap_path)
        with profiles.source_inputs.project_inputs(prepared_snapshot, comp, deadline=deadline) as (sel, inp):
            profiles._verify_application(prepared_snapshot, comp, record, sel, inp)
            inp.verify()

    _run_pool([partial(_verify_one, comp, snap_path) for comp, snap_path in snapshots.items()])
    return snapshots
