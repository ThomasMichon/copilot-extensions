"""Prepare one admitted Git application and existing wheels; never build or install."""
from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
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
from runtime_profile import ProfileError
from runtime_profile_wheels import profile_wheel_inputs

CONTRACT = {
    "schema": "copilot-extensions.closed-wheel-source-preparation",
    "version": 1,
}


def _profile_wheels(profile: Any, retained: Any, deadline: float) -> Any:
    return profile_wheel_inputs(
        profile, retained, max_archive_bytes=512 << 20, max_unpacked_bytes=1 << 30,
        max_metadata_bytes=4 << 20, limits=profiles.wheel_limits(), deadline=deadline,
    )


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
    with profiles._retain_wheels(dict(archives), dict(digests), deadline=deadline) as retained:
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
        inputs = _profile_wheels(profile, retained, deadline)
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
_MAX_CLOSURE_BYTES = 512 << 20


class BatchPreparationError(RuntimeError):
    def __init__(self, exceptions: list[BaseException]) -> None:
        self.exceptions: tuple[BaseException, ...] = tuple(exceptions)
        super().__init__(f"batch failed ({len(self.exceptions)}): " + "; ".join(f"{type(e).__name__}: {e}" for e in self.exceptions))


def _assemble_profile_snapshot(
    snapshot: Path, selected: Any, wheels: dict[str, dict[str, Any]],
    record: dict[str, Any], output: Path, *,
    acquired_paths: Mapping[str, Path], acquisition_bytes: bytes | None,
    policy_id: str, acquisition_id: str, uv: str, deadline: float,
    move_payload: bool = False,
) -> Path:
    proj = selected.project
    archives = dict(acquired_paths)
    archives.update({w["filename"]: profiles.source_inputs._member(snapshot, w.get("wheel_directory", proj["wheels"]) + "/" + w["filename"]) for w in wheels.values()})
    expected = {r["filename"]: r["sha256"] for r in (*record["files"], *wheels.values())}
    if len(archives) != len(record["files"]) + len(wheels):
        raise ProfileError("registry and associated first-party wheel filenames collide")
    with profiles._retain_wheels(archives, expected, deadline=deadline, read_only=True) as retained:
        profile = profiles.complete_profile(selected, record["target"], record["roots"], retained, policy_id=policy_id, acquisition_id=acquisition_id, deadline=deadline)
        rt = retained.subset(tuple(r["filename"] for r in profile.record()["wheels"]))
        inputs = _profile_wheels(profile, rt, deadline)
        inputs.verify()
        prepared = profiles._write_snapshot(
            selected, output, profile, retained, deadline=deadline, uv=uv,
            move_payload=move_payload,
        )
        inputs.verify()
        if acquisition_bytes is not None:
            (output / "acquisition.json").write_bytes(acquisition_bytes)
        return prepared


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
        val = profiles._associated_first_party(snapshot, deadline=deadline, component=name)
        with lock:
            return cache.setdefault(name, val)
    return profiles.first_party(snapshot, deadline=deadline, component=component, _associated_loader=_cached)


def _transport_key(feed: Any) -> tuple[Any, ...]:
    from installer_wheel_acquisition import _tls_record
    return (
        tuple((i.identity, i.index_url, i.headers) for i in feed.feeds),
        tuple(feed.download_origins), tuple(sorted(feed.proxies.items())),
        json.dumps(_tls_record(feed.context), sort_keys=True),
    )


def _pack_acquisition_chunks(
    items: list[_LockedComponent], *, max_closure_bytes: int = _MAX_CLOSURE_BYTES,
) -> list[tuple[list[dict[str, Any]], dict[str, datetime]]]:
    """Deduplicate third-party wheels into conflict-free, byte-bounded chunks."""
    dedup: dict[tuple[str, str], tuple[dict[str, Any], datetime]] = {}
    for locked in items:
        for row in locked.record["files"]:
            k = (row["filename"], row["sha256"])
            c = locked.feed.cutoffs[canonicalize_name(row["name"])]
            prev = dedup.get(k)
            dedup[k] = (dict(row), c) if prev is None else (prev[0], min(prev[1], c))
    chunks: list[tuple[list[dict[str, Any]], dict[str, datetime], set[str], set[str], int]] = []
    for _k, (row, c) in sorted(dedup.items()):
        pkg, fld = canonicalize_name(row["name"]), row["filename"].casefold()
        sz = row["size"] if isinstance(row.get("size"), int) and row["size"] > 0 else 0
        for idx, (rows, cuts, pkgs, files, used) in enumerate(chunks):
            if len(rows) < _ACQUISITION_CHUNK_LIMIT and pkg not in pkgs and fld not in files and (not sz or used + sz <= max_closure_bytes):
                rows.append(row)
                cuts[pkg] = c
                pkgs.add(pkg)
                files.add(fld)
                chunks[idx] = (rows, cuts, pkgs, files, used + sz)
                break
        else:
            chunks.append(([row], {pkg: c}, {pkg}, {fld}, sz))
    return [(r, c) for r, c, _p, _f, _b in chunks]


def _run_pool(tasks: list[Callable[[], Any]], *, max_workers: int) -> list[Any]:
    """Execute tasks concurrently, preserving every failure and cleanup custody."""
    import source_preparation_process as processes

    results: list[Any] = []
    errors: list[BaseException] = []
    with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="profile-batch") as pool:
        for future in [pool.submit(fn) for fn in tasks]:
            try:
                results.append(future.result())
            except BaseException as exc:
                errors.append(exc)
    if not errors:
        return results
    if len(errors) == 1:
        raise errors[0]
    cleanup = [e for e in errors if processes._cleanup_unconfirmed(e)]
    ordered = [*cleanup, *(e for e in errors if e not in cleanup)]
    raise BatchPreparationError(ordered) from ordered[0]


def _acquire_chunk_bounded(
    owner: ExitStack, chunk_files: list[dict[str, Any]], chunk_cutoffs: Mapping[str, datetime], *,
    acquire_fn: Callable[..., Any], kwargs: dict[str, Any],
) -> list[tuple[list[dict[str, Any]], Any]]:
    """Acquire a chunk, bisecting if a combined multi-app union exceeds byte budgets."""
    from installer_wheel_inputs import WheelError

    try:
        return [(chunk_files, owner.enter_context(acquire_fn(chunk_files, cutoffs=chunk_cutoffs, **kwargs)))]
    except WheelError as exc:
        if len(chunk_files) <= 1 or "byte budget" not in str(exc).lower():
            raise
        mid = len(chunk_files) // 2
        left, right = chunk_files[:mid], chunk_files[mid:]
        lc = {str(canonicalize_name(r["name"])): chunk_cutoffs[canonicalize_name(r["name"])] for r in left}
        rc = {str(canonicalize_name(r["name"])): chunk_cutoffs[canonicalize_name(r["name"])] for r in right}
        return [
            *_acquire_chunk_bounded(owner, left, lc, acquire_fn=acquire_fn, kwargs=kwargs),
            *_acquire_chunk_bounded(owner, right, rc, acquire_fn=acquire_fn, kwargs=kwargs),
        ]


def _component_acquisition_bytes(
    policy_id: str, file_rows: list[dict[str, Any]], chunk_evs: list[dict[str, Any]],
) -> bytes:
    """Build schema-complete v1 ``acquisition.json`` for ``WheelInstallInputs._acquisition()``."""
    wb = sum(int(r["size"]) for r in file_rows)
    cb = sum(int(ev.get("control_bytes", 0)) for ev in chunk_evs)
    doc = {
        "schema": "copilot-extensions.wheel-acquisition", "version": 1, "policy_id": policy_id, "files": file_rows,
        "metadata_bytes": sum(int(ev.get("metadata_bytes", 0)) for ev in chunk_evs), "wheel_bytes": wb,
        "request_count": sum(int(ev.get("request_count", 0)) for ev in chunk_evs),
        "redirect_count": sum(int(ev.get("redirect_count", 0)) for ev in chunk_evs),
        "control_bytes": cb, "temporary_highwater_bytes": max(cb + wb, 2 * wb),
    }
    return json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("ascii")


@contextmanager
def _compile_registry_lock(
    selected: Any, wheels: dict[str, dict[str, Any]], output: Path, *,
    uv: str, deadline: float, prepare_profile: bool,
    download_origins: tuple[str, ...] = (), extras: tuple[str, ...] = (),
    target: dict[str, Any] | None = None,
) -> Iterator[tuple[dict[str, Any], Any, list[str]]]:
    from packaging.tags import sys_tags
    from runtime_source_lock import _wheel_pins

    sel_extras = profiles.engine._selected_extras(selected.payload, extras)
    if target is None:
        env = profiles._BATCH_MARKER_ENVIRONMENT or _query_marker_environment(Path(sys.executable), deadline=deadline)
        target = {"environment": env, "tags": [str(t) for t in sys_tags()], "device": "cpu"}
    env = target["environment"]
    pkg = profiles.engine._package_name(selected.payload)
    if pkg not in wheels:
        raise ProfileError("associated closure has no selected project wheel")
    root = f"{pkg}{'[' + ','.join(sel_extras) + ']' if sel_extras else ''}=={wheels[pkg]['version']}"
    reqs = profiles.registry_roots(wheels, root, env, deadline=deadline)
    output.mkdir(parents=True, exist_ok=False)
    req_file = output / "registry.in"
    req_file.write_text("\n".join(reqs) + "\n", encoding="utf-8")
    native = output / "pylock.toml"
    projs: list[str] = []
    with profiles.dependencies.retain_uv_compile(
        uv, [str(req_file), "--python", sys.executable, "--python-version", env["python_full_version"], "--only-binary", ":all:", "--no-python-downloads", "--format", "pylock.toml", "--output-file", str(native), *(["--system-certs"] if prepare_profile else [])],
        cwd=output, env=dict(os.environ), deadline=deadline, native_target=True, _projection=projs,
    ) as tx:
        if prepare_profile:
            profiles._profile_feed(selected, tx, projs, uv=uv, download_origins=download_origins, wheels=None, deadline=deadline)
        res = subprocess.run(list(tx.argv), cwd=tx.cwd, env=tx.environment, capture_output=True, text=True, timeout=deadline - time.monotonic(), creationflags=profiles._HEADLESS)
        if res.returncode:
            raise ProfileError(f"native registry resolution failed: {res.stderr.strip()}")
        _check_deadline(deadline)
        with native.open("rb") as s:
            content = s.read((4 << 20) + 1)
        if len(content) > 4 << 20:
            raise ProfileError("native registry lock exceeds its document budget")
        files = cast(list[dict[str, Any]], _wheel_pins(content, target, deadline, prefer_target_tags=True))
        rec: dict[str, Any] = {"phase": "registry-locked", "install_ready": False, "source": selected.identity.document(), "target": target, "roots": [root], "registry_roots": reqs, "files": files, "first_party": wheels}
        yield rec, tx, projs


def _acquisition_limits() -> Any:
    from installer_wheel_acquisition import AcquisitionLimits
    return AcquisitionLimits(256, 2048, 128, 100_000, 16 << 20, 128 << 20, 128 << 20, _MAX_CLOSURE_BYTES, 1 << 30)


def _acquisition_procutil(owner: ExitStack, snapshot: Path, selected: Any, wheels: dict[str, dict[str, Any]]) -> Any:
    from installer_source_build import frozen_procutil
    from local_install_adopter import producer_procutil

    pkgs = set(profiles.engine._package_roots(selected.payload))
    assoc = {r.get("wheel_directory") for r in wheels.values()}
    for p in selected.record["projects"].values():
        if p.get("wheels") in assoc:
            pkgs.update(profiles.engine._package_roots(profiles.source_inputs._member(snapshot, p["payload"])))
    pu = producer_procutil(selected.record)
    pkgs.update(profiles._embedded_procutil(owner, snapshot, selected, pkgs) if pu is None else ())
    return pu or frozen_procutil(profiles.engine.FrozenInputs(selected.payload, tuple(sorted(pkgs)), selected.identity.assembly_hash))


def prepare_applications_batch(
    snapshot: Path, output: Path, components: list[str], *,
    extras: dict[str, list[str]], projects: dict[str, str],
    record: dict[str, Any], uv: str, deadline: float,
    move_closed_source: bool = False,
) -> dict[str, str]:
    """Prepare multiple applications with parallel lock/snapshot steps and deduplicated acquisition."""
    from installer_wheel_acquisition import acquire_wheel_inputs
    from packaging.tags import sys_tags

    total, workers = len(components), min(_BATCH_MAX_WORKERS, max(1, len(components)))
    env = profiles._BATCH_MARKER_ENVIRONMENT or _query_marker_environment(Path(sys.executable), deadline=deadline)
    target: dict[str, Any] = {"environment": env, "tags": [str(t) for t in sys_tags()], "device": "cpu"}
    fp_cache: dict[str, tuple[Any, dict[str, dict[str, Any]]]] = {}
    fp_lock, print_lock = threading.Lock(), threading.Lock()

    def _say(msg: str) -> None:
        with print_lock:
            print(msg, file=sys.stderr, flush=True)

    def _lock_one(idx: int, comp: str) -> _LockedComponent:
        _check_deadline(deadline)
        _say(f"[prepare] ({idx}/{total}) {comp}")
        sel, wheels = _first_party_with_cache(snapshot, comp, deadline=deadline, cache=fp_cache, lock=fp_lock)
        out = output / comp
        with _compile_registry_lock(sel, wheels, out, uv=uv, deadline=deadline, prepare_profile=True, extras=tuple(extras.get(comp, ())), target=target) as (lrec, tx, projs):
            policy, feed = profiles._profile_feed(sel, tx, projs, uv=uv, download_origins=(), wheels=lrec["files"], deadline=deadline)
        return _LockedComponent(idx, comp, out, sel, wheels, lrec, policy, feed)

    locked: list[_LockedComponent] = _run_pool([partial(_lock_one, i, c) for i, c in enumerate(components, 1)], max_workers=workers)
    limits = _acquisition_limits()
    groups: dict[tuple[Any, ...], list[_LockedComponent]] = {}
    for it in locked:
        if it.record["files"]:
            groups.setdefault(_transport_key(it.feed), []).append(it)
    lookup: dict[tuple[tuple[Any, ...], str, str], tuple[Path, dict[str, Any], int, dict[str, Any]]] = {}
    snapshots: dict[str, str] = {}
    cseq = 0
    with ExitStack() as owner:
        for gk, gitems in groups.items():
            rep = gitems[0]
            kw = {
                "feeds": rep.feed.feeds, "download_origins": rep.feed.download_origins, "policy_id": rep.feed.policy_id,
                "limits": limits, "deadline": deadline, "ssl_context": rep.feed.context, "proxies": rep.feed.proxies,
                "procutil": _acquisition_procutil(owner, snapshot, rep.selected, rep.wheels),
            }
            for cfiles, ccuts in _pack_acquisition_chunks(gitems):
                for sfiles, acq in _acquire_chunk_bounded(owner, cfiles, ccuts, acquire_fn=acquire_wheel_inputs, kwargs=kw):
                    cseq += 1
                    ev = acq.evidence()
                    erows = {(r["filename"], r["sha256"]): r for r in ev.get("files", [])}
                    for row in sfiles:
                        fn, sh = row["filename"], row["sha256"]
                        lookup[(gk, fn, sh)] = (acq.snapshot.paths[fn], erows[(fn, sh)], cseq, ev)

        can_move = False
        if move_closed_source and locked:
            src_root = snapshot / "source"
            payloads = [it.selected.payload for it in locked]
            can_move = (
                all(
                    it.selected.closed_wheel_source
                    and it.selected.payload.is_relative_to(src_root)
                    and profiles.engine._package_roots(it.selected.payload, closed_wheels=True) == (it.selected.payload,)
                    for it in locked
                )
                and not any(
                    a == b or a.is_relative_to(b)
                    for i, a in enumerate(payloads) for j, b in enumerate(payloads) if i != j
                )
            )

        def _emit_one(it: _LockedComponent) -> tuple[str, str]:
            _check_deadline(deadline)
            apaths: dict[str, Path] = {}
            efiles: list[dict[str, Any]] = []
            used: dict[int, dict[str, Any]] = {}
            if it.record["files"]:
                gk = _transport_key(it.feed)
                for row in it.record["files"]:
                    po, er, cid, cev = lookup[(gk, row["filename"], row["sha256"])]
                    apaths[row["filename"]] = po
                    efiles.append(er)
                    used.setdefault(cid, cev)
            abytes = _component_acquisition_bytes(it.feed.policy_id, efiles, list(used.values())) if efiles else None
            prepared = _assemble_profile_snapshot(
                snapshot, it.selected, it.wheels, it.record, it.profile_output,
                acquired_paths=apaths, acquisition_bytes=abytes,
                policy_id=it.policy["policyId"], acquisition_id=it.feed.policy_id, uv=uv, deadline=deadline,
                move_payload=can_move,
            )
            it.record.update({"phase": "profile-prepared", "install_ready": True, "snapshot": str(prepared)})
            if not can_move and profiles.source_inputs.select_project(snapshot, it.component).identity != it.selected.identity:
                raise ProfileError("selected source changed during native resolution")
            (it.profile_output / "registry-lock.json").write_text(json.dumps(it.record, sort_keys=True), encoding="utf-8")
            exp = it.profile_output / "snapshot"
            if it.record.get("phase") != "profile-prepared" or it.record.get("install_ready") is not True or it.record.get("snapshot") != str(exp):
                raise ProfileError("application profile did not complete its selected snapshot")
            if it.record.get("source") != record["projects"][projects[it.component]]["source"]:
                raise ProfileError("prepared application differs from the selected source")
            _say(f"[prepare] ({it.index}/{total}) {it.component}: ready")
            return it.component, str(exp)

        for comp, spath in _run_pool([partial(_emit_one, it) for it in locked], max_workers=workers):
            snapshots[comp] = spath

    def _verify_one(comp: str, spath: str) -> None:
        ps = Path(spath)
        with profiles.source_inputs.project_inputs(ps, comp, deadline=deadline, read_only=True) as (sel, inp):
            profiles._verify_application(ps, comp, record, sel, inp)

    _run_pool([partial(_verify_one, c, p) for c, p in snapshots.items()], max_workers=workers)
    return snapshots
