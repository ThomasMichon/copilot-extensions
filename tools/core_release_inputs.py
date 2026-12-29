"""Retain the authenticated first-party core from a frozen source release."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import time
import zipfile
import zlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, BinaryIO

from artifact_attestation import (
    INDEX_LIMIT,
    INDEX_NAME,
    _gh as _gh,
    verify_attestation_subject as verify_attestation_subject,
)
from artifact_release_discovery import download, read_admitted_source_index
from artifact_source_build import PromotionArtifactError
from core_runtime_profile import _core_manifest
from installer_dependency_config import native_retained_path
from installer_dependency_policy import _private_retained_root, _temporary_inputs
from installer_wheel_inputs import (
    WheelError,
    WheelLimits,
    _check_deadline,
    _member_chunks,
    _ordinary,
    preflight_archive,
)
from installer_wheel_snapshot import (
    WheelSnapshot,
    _digest,
    _open,
    _selected_hashes,
    _unchanged,
    retain_wheel_inputs,
)
from promotion_bundle_members import _bundle_manifest, _write_bundle_members
from promotion_python_artifacts import _bundle_filename
from runtime_profile_bundle import _BoundedOutput
from runtime_profile_delivery import _held
from runtime_profile_release import _unique_object


@dataclass(frozen=True)
class CoreReleaseInputs:
    """Paths are private and valid only while the retaining context is open."""

    index_path: Path
    bundle_path: Path
    manifest_path: Path
    manifest_data: bytes
    wheel_dir: Path


@contextmanager
def retain_reconstructed_core(
    *, manifest_data: bytes, entry: dict[str, Any], wheels: WheelSnapshot,
    deadline: float, max_bytes: int, max_wheels: int,
) -> Iterator[Path]:
    """Hold the selected core ZIP reconstructed from already-retained wheels.

    The caller must independently authenticate the source index and entry,
    authenticate the reconstructed subject if required, and admit the profile
    and source. Stage any consequential output until this context exits.
    """
    _check_deadline(deadline)
    if type(max_bytes) is not int or max_bytes <= 0 or type(max_wheels) is not int or max_wheels <= 0:
        raise WheelError("core reconstruction limits must be explicit positive integers")
    if not isinstance(manifest_data, bytes) or not 0 < len(manifest_data) <= min(max_bytes, 1 << 20):
        raise WheelError("core reconstruction manifest exceeds its byte limit")
    manifest = _core_manifest(manifest_data)
    filename = _bundle_filename(manifest)
    if (
        not isinstance(entry, dict)
        or any(manifest.get(key) != entry.get(key) for key in ("composition", "version", "artifact_id"))
        or "plugin" in entry or "component" in entry
        or entry.get("filename") != filename or len(filename) > 255
        or not isinstance(entry.get("sha256"), str)
        or re.fullmatch(r"[0-9a-f]{64}", entry["sha256"]) is None
    ):
        raise WheelError("core reconstruction differs from its selected source entry")
    if _bundle_manifest(manifest) != manifest_data:
        raise WheelError("core reconstruction requires the exact canonical manifest bytes")
    rows = manifest["wheels"]
    expected = {row["filename"]: row["sha256"] for row in rows}
    if len(expected) != len(rows):
        raise WheelError("duplicate core reconstruction wheel")
    expected = _selected_hashes(expected, max_wheels, deadline)
    if not isinstance(wheels, WheelSnapshot):
        raise WheelError("core reconstruction requires a retained wheel snapshot")
    retained = replace(wheels, _deadline=min(wheels._deadline, deadline)).subset(tuple(expected))
    if dict(retained.digests) != expected:
        raise WheelError("retained wheels differ from the selected core manifest")
    total = len(manifest_data)
    for stream in retained.archives.values():
        _check_deadline(deadline)
        total += os.fstat(stream.fileno()).st_size
        if total > max_bytes:
            raise WheelError("core reconstruction input byte budget exceeded")

    with _temporary_inputs(None) as temporary:
        root = Path(native_retained_path(_private_retained_root(Path(temporary)).resolve()))
        path = root / filename
        with path.open("xb") as output, zipfile.ZipFile(
            _BoundedOutput(output, max_bytes, deadline), "w", compression=zipfile.ZIP_STORED,
        ) as bundle:
            def write_wheel(wheel: dict[str, Any], info: zipfile.ZipInfo) -> None:
                stream = retained.archives[wheel["filename"]]
                stream.seek(0)
                with bundle.open(info, "w") as target:
                    while True:
                        _check_deadline(deadline)
                        chunk = stream.read(1 << 20)
                        if not chunk:
                            break
                        target.write(chunk)

            _write_bundle_members(bundle, manifest, write_wheel)
        retained.verify()
        before = _ordinary(path)
        with _open(path) as stream:
            opened = _unchanged(path, before, stream)
            digest, size = _digest(stream, max_bytes, deadline)
            _unchanged(path, before, stream, opened=opened)
        if digest != "sha256:" + entry["sha256"]:
            raise WheelError("reconstructed core differs from its selected source digest")
        with _held(
            {"core": path}, {"core": {"sha256": digest, "size": size}}, deadline,
        ):
            yield path
        retained.verify()


def _unpack_core(
    stream: BinaryIO, entry: dict[str, Any], root: Path, *,
    deadline: float, max_bytes: int, max_wheels: int,
) -> tuple[bytes, dict[str, Path], dict[str, str]]:
    limits = WheelLimits(
        max_archive_bytes=max_bytes, max_expanded_bytes=max_bytes,
        max_member_bytes=max_bytes, max_metadata_bytes=min(max_bytes, 16 << 20),
        max_members=max_wheels + 1, max_tags=1,
        max_metadata_member_bytes=min(max_bytes, 1 << 20),
    )
    preflight_archive(stream, limits=limits, deadline=deadline)
    with zipfile.ZipFile(stream) as archive:
        members = archive.infolist()
        names = [member.filename for member in members]
        if (
            len(names) != len(set(names)) or "manifest.json" not in names
            or sum(member.file_size for member in members) > max_bytes
            or any(
                member.orig_filename != member.filename or member.is_dir() or member.flag_bits & 1
                or member.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                or stat.S_IFMT(member.external_attr >> 16) not in (0, stat.S_IFREG)
                or member.external_attr & 0x10
                for member in members
            )
        ):
            raise WheelError("unsafe core release bundle members")
        manifest_data = b"".join(_member_chunks(
            stream, archive, archive.getinfo("manifest.json"),
            limit=min(max_bytes, 1 << 20), deadline=deadline,
        ))
        manifest = _core_manifest(manifest_data)
        if any(manifest.get(key) != entry.get(key) for key in ("composition", "version", "artifact_id")):
            raise WheelError("core release manifest differs from the signed index")
        rows = manifest["wheels"]
        expected = {row["filename"]: row["sha256"] for row in rows}
        if len(expected) != len(rows):
            raise WheelError("duplicate core release wheel")
        expected = _selected_hashes(expected, max_wheels, deadline)
        if set(names) != {"manifest.json", *expected}:
            raise WheelError("core release wheel set differs from its manifest")
        directory = root / "unpacked"
        directory.mkdir(mode=0o700)
        paths = {}
        for name, digest in expected.items():
            path = directory / name
            calculated = hashlib.sha256()
            with path.open("xb") as output:
                for chunk in _member_chunks(
                    stream, archive, archive.getinfo(name), limit=max_bytes, deadline=deadline,
                ):
                    calculated.update(chunk)
                    output.write(chunk)
            if "sha256:" + calculated.hexdigest() != digest:
                raise WheelError("core release wheel differs from its manifest")
            path.chmod(0o400)
            paths[name] = path
    return manifest_data, paths, expected


@contextmanager
def retain_released_core(
    *, repository: str, dev_head: str, main_head: str, content_tree: str,
    is_ancestor: Callable[[str, str], bool], deadline: float, max_bytes: int, max_wheels: int,
) -> Iterator[CoreReleaseInputs]:
    """Authenticate and hold core inputs; caller owns source selection and admission.

    The caller supplies independent source facts and stages any output until this
    context exits successfully. This does not approve a runtime profile or publish.
    """
    _check_deadline(deadline)
    if type(max_bytes) is not int or max_bytes <= 0 or type(max_wheels) is not int or max_wheels <= 0:
        raise WheelError("core release limits must be explicit positive integers")

    def bounded_gh(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        _check_deadline(deadline)
        kwargs["timeout"] = min(kwargs.get("timeout", 120), deadline - time.monotonic())
        try:
            return _gh(argv, **kwargs)
        except subprocess.TimeoutExpired:
            if argv[:2] == ["attestation", "trusted-root"]:
                raise
            raise PromotionArtifactError("source release request timed out") from None

    with _temporary_inputs(None) as temporary:
        root = Path(native_retained_path(_private_retained_root(Path(temporary)).resolve()))
        signed: dict[str, bytes] = {}

        def verify_index(
            path: Path, *, repository: str, signer_digest: str, source_digest: str, source_ref: str,
        ) -> None:
            before = _ordinary(path)
            with _open(path) as stream:
                opened = _unchanged(path, before, stream)
                data = stream.read(INDEX_LIMIT + 1)
                if len(data) > INDEX_LIMIT:
                    raise PromotionArtifactError("source index exceeds its byte limit")
                verify_attestation_subject(
                    path, repository=repository, signer_digest=signer_digest,
                    source_digest=source_digest, source_ref=source_ref,
                    runner=bounded_gh, deadline=deadline,
                )
                _unchanged(path, before, stream, opened=opened)
                stream.seek(0)
                if stream.read(INDEX_LIMIT + 1) != data:
                    raise PromotionArtifactError("source index changed during attestation")
            signed["data"] = data

        admitted = read_admitted_source_index(
            root, repository=repository, dev_head=dev_head, main_before=main_head,
            content_tree=content_tree, is_ancestor=is_ancestor, runner=bounded_gh,
            verify_subject=verify_index,
        )
        if admitted is None:
            raise PromotionArtifactError("source release is unavailable")
        index, assets = admitted
        index_data = signed["data"]
        if json.loads(index_data, object_pairs_hook=_unique_object) != index:
            raise PromotionArtifactError("authenticated source index differs from discovery")
        index_digest = "sha256:" + hashlib.sha256(index_data).hexdigest()
        if (
            type(assets[INDEX_NAME].get("size")) is not int
            or assets[INDEX_NAME]["size"] != len(index_data)
            or assets[INDEX_NAME]["digest"] != index_digest
        ):
            raise PromotionArtifactError("source index size or digest differs from its asset")
        entries = [item for item in index["artifacts"] if item.get("composition") == "core"]
        if len(entries) != 1:
            raise PromotionArtifactError("source release requires exactly one core artifact")
        entry = entries[0]
        asset = assets[entry["filename"]]
        if type(asset.get("size")) is not int or not 0 < asset["size"] <= max_bytes:
            raise PromotionArtifactError("core release asset exceeds its byte limit")
        download(
            root, repository=repository, tag="python-artifacts-" + dev_head,
            name=entry["filename"], asset=asset, limit=max_bytes, runner=bounded_gh,
        )
        index_path, bundle_path = root / INDEX_NAME, root / entry["filename"]
        held_paths = {"index": index_path, "bundle": bundle_path}
        held_files = {
            "index": {"sha256": index_digest, "size": len(index_data)},
            "bundle": {"sha256": asset["digest"], "size": asset["size"]},
        }
        with _held(held_paths, held_files, deadline) as streams:
            control = index["admission"]
            verify_attestation_subject(
                bundle_path, repository=repository, signer_digest=control["signer_digest"],
                source_digest=control["source_digest"], source_ref=control["source_ref"],
                runner=bounded_gh, deadline=deadline,
            )
            try:
                manifest_data, paths, expected = _unpack_core(
                    streams["bundle"], entry, root, deadline=deadline,
                    max_bytes=max_bytes, max_wheels=max_wheels,
                )
            except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, UnicodeError) as error:
                raise WheelError("invalid core release archive") from error
            manifest_path = root / "core-manifest.json"
            manifest_path.write_bytes(manifest_data)
            manifest_path.chmod(0o400)
            manifest_files = {
                "manifest": {
                    "sha256": "sha256:" + hashlib.sha256(manifest_data).hexdigest(),
                    "size": len(manifest_data),
                },
            }
            with _held({"manifest": manifest_path}, manifest_files, deadline), retain_wheel_inputs(
                paths, expected, max_wheels=max_wheels, max_archive_bytes=max_bytes,
                max_total_bytes=max_bytes, max_snapshot_bytes=max_bytes, deadline=deadline,
            ) as wheels, _held(held_paths, held_files, deadline):
                yield CoreReleaseInputs(
                    index_path, bundle_path, manifest_path, manifest_data,
                    next(iter(wheels.paths.values())).parent,
                )
