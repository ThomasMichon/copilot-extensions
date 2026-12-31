"""Use explicitly admitted wheel bytes without adding a resolver source."""
from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

import installer_wheel_acquisition as acquisition
import installer_wheel_inputs as inspection
import installer_wheel_snapshot as snapshots
from core_native_feed_errors import GuardedSelectionError, GuardedWitnessError
from packaging.tags import Tag
from packaging.utils import parse_wheel_filename

_Record = dict[str, Any]


@dataclass(frozen=True)
class HeldWheel:
    path: Path
    sha256: str
    uploaded: str
    yanked: bool
    withdrawn: bool


@contextmanager
def hold_seeds(
    wheels: tuple[HeldWheel, ...], *, floor: datetime, cutoffs: dict[str, datetime],
    exclusions: tuple[str, ...], tags: frozenset[Tag], limits: acquisition.AcquisitionLimits,
    wheel_limits: inspection.WheelLimits, max_bytes: int, deadline: float,
) -> Iterator[dict[str, _Record]]:
    """Snapshot caller-admitted exact bytes and reapply the target's admission rules."""
    if not wheels:
        yield {}
        return
    if (
        not isinstance(wheels, tuple) or len(wheels) > limits.max_packages
        or type(max_bytes) is not int or not 0 < max_bytes <= limits.max_closure_bytes
    ):
        raise GuardedSelectionError("held wheels require an explicit byte and count budget")
    paths: dict[str, Path] = {}
    hashes: dict[str, str] = {}
    names: set[str] = set()
    records: dict[str, _Record] = {}
    for wheel in wheels:
        if (
            not isinstance(wheel, HeldWheel) or not isinstance(wheel.path, Path) or not wheel.path.is_absolute()
            or not isinstance(wheel.sha256, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", wheel.sha256) is None
        ):
            raise GuardedSelectionError("held wheel requires an absolute admitted path")
        filename = wheel.path.name
        try:
            normalized, _version, _, wheel_tags = parse_wheel_filename(filename)
        except ValueError:
            raise GuardedSelectionError("held wheel has an invalid filename") from None
        name = str(normalized)
        if name in names or name in exclusions or wheel_tags.isdisjoint(tags):
            raise GuardedSelectionError("held wheel is duplicate, excluded or incompatible")
        names.add(name)
        paths[filename], hashes[filename] = wheel.path, wheel.sha256
        records[name] = {
            "filename": filename, "url": filename, "hashes": {"sha256": wheel.sha256.removeprefix("sha256:")},
            "upload-time": wheel.uploaded, "yanked": wheel.yanked, "withdrawn": wheel.withdrawn,
        }
        acquisition._selected([records[name]], {"filename": filename, "sha256": wheel.sha256},
                              "https://held.invalid/", cutoffs.get(name, floor))
    with ExitStack() as custody:
        try:
            snapshot = custody.enter_context(snapshots.retain_wheel_inputs(
                paths, hashes, max_wheels=limits.max_packages, max_archive_bytes=max_bytes,
                max_total_bytes=max_bytes, max_snapshot_bytes=max_bytes, deadline=deadline,
            ))
        except FileNotFoundError:
            raise GuardedWitnessError("WITNESS_MISSING", "admitted held wheel is unavailable") from None
        total = 0
        seed_limits = replace(wheel_limits, max_archive_bytes=max_bytes)
        for name, row in records.items():
            filename = row["filename"]
            path = snapshot.paths[filename]
            facts = inspection.inspect_wheel(path, sha256=hashes[filename], limits=seed_limits, deadline=deadline)
            total += facts.size
            row.update({"requires-python": facts.requires_python, "path": str(path), "size": facts.size})
        if total > max_bytes:
            raise GuardedSelectionError("held wheels exceed their byte budget")
        yield records
        snapshot.verify()


def project_for_seed(record: _Record, base: str) -> tuple[list[_Record], str, str, str]:
    entry = {key: value for key, value in record.items() if key not in {"path", "size"}}
    digest = str(entry["hashes"]["sha256"])
    return [entry], base, acquisition._url(base)[1], digest


def read_seed(record: _Record, expected: _Record, budget: acquisition._Budget, deadline: float) -> bytes:
    size = int(record["size"])
    budget.reserve("wheel_bytes", size)
    path = Path(record["path"])
    before = inspection._ordinary(path)
    if before.st_size != size:
        raise GuardedSelectionError("held wheel changed before resolution")
    with snapshots._open(path) as stream:
        opened = snapshots._unchanged(path, before, stream)
        content = stream.read(size + 1)
        snapshots._unchanged(path, before, stream, opened=opened)
    inspection._check_deadline(deadline)
    if len(content) != size or "sha256:" + hashlib.sha256(content).hexdigest() != expected["sha256"]:
        raise GuardedSelectionError("held wheel changed before resolution")
    return content


def require_selected_seeds(records: Mapping[str, _Record], selected: Sequence[Mapping[str, Any]]) -> None:
    selected_by_name = {item["name"]: item for item in selected}
    for name, row in records.items():
        item = selected_by_name.get(name)
        if not item or (item["filename"], item["sha256"]) != (row["filename"], row["sha256"]):
            raise GuardedWitnessError("WITNESS_CANDIDATE_SET_MISMATCH", "resolver did not select the admitted held wheel")
