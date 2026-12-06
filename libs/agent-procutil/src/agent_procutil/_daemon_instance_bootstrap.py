"""Finite native bootstrap records and their prepared-receiver handoff."""

from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
import time

CONTRACT_VERSION = 1
IDENTITY_KIND = "windows-ntfs-index64"
CLOCK = "windows-qpc-v1"
monotonic = time.perf_counter


@dataclass(frozen=True)
class BootstrapBounds:
    started: float
    deadline: float
    lease_deadline: float
    lease_hard: float

    @property
    def hard(self) -> float:
        return min(self.deadline, self.lease_hard) if self.lease_hard else self.deadline


def _number(record: dict[str, str], key: str) -> float:
    try:
        value = float(record[key])
    except KeyError as error:
        raise ValueError("native bootstrap clock field is missing: " + key) from error
    if not math.isfinite(value):
        raise ValueError("native bootstrap clock must be finite")
    return value


def bounds(record: dict[str, str]) -> BootstrapBounds:
    if (
        record.get("bootstrap_protocol") != str(CONTRACT_VERSION)
        or record.get("bootstrap_clock") != CLOCK
        or record.get("schema") != "1"
        or record.get("runtime_identity_kind") != IDENTITY_KIND
        or record.get("bootstrap_phase") not in ("native", "prepared")
        or record.get("lifecycle") != "finite-worker"
        or record.get("artifact_count") != "0"
    ):
        raise ValueError("unsupported native bootstrap record")
    started = _number(record, "bootstrap_started_monotonic")
    deadline = _number(record, "bootstrap_deadline_monotonic")
    soft = _number(record, "bootstrap_lease_deadline_monotonic")
    hard = _number(record, "bootstrap_lease_hard_monotonic")
    if not 0 <= started < deadline <= started + 7200:
        raise ValueError("invalid native bootstrap operation bound")
    if record.get("purpose") == "production":
        if soft != 0 or hard != 0:
            raise ValueError("production bootstrap cannot declare a test lease")
    elif record.get("purpose") in ("unattended-test", "interactive-test"):
        ttl = _number(record, "ttl")
        wall_soft = _number(record, "deadline")
        wall_hard = _number(record, "hard_deadline")
        if (
            not started <= soft <= hard or hard <= started or ttl <= 0
            or not 0 < wall_soft <= wall_hard
        ):
            raise ValueError("invalid native bootstrap test lease")
    else:
        raise ValueError("unknown native bootstrap purpose")
    return BootstrapBounds(started, deadline, soft, hard)


class BootstrapObservation:
    """Use the original cross-process Windows QPC bounds, including after handoff."""

    def __init__(self, record: dict[str, str]) -> None:
        self.original = bounds(record)
        self.purpose = record["purpose"]
        self.ttl = _number(record, "ttl") if self.original.lease_hard else 0
        self.wall_hard = _number(record, "hard_deadline") if self.original.lease_hard else 0
        self.lease_deadline = self.original.lease_deadline
        self.wall_deadline = _number(record, "deadline") if self.original.lease_hard else 0

    def past_hard(self, monotonic: float) -> bool:
        return monotonic >= self.original.hard

    def past_observed(self, *, wall: float, monotonic: float) -> bool:
        return self.past_hard(monotonic) or bool(self.original.lease_hard) and (
            monotonic >= self.lease_deadline or wall >= self.wall_deadline
        )

    def expired(self, record: dict[str, str], *, wall: float, monotonic: float) -> bool:
        current = bounds(record)
        if (
            (current.started, current.deadline, current.lease_hard) != (
                self.original.started, self.original.deadline, self.original.lease_hard,
            )
            or record["purpose"] != self.purpose
            or current.lease_hard and (
                _number(record, "ttl") != self.ttl
                or _number(record, "hard_deadline") != self.wall_hard
            )
        ):
            raise ValueError("native bootstrap hard bound changed after admission")
        self.lease_deadline = current.lease_deadline
        self.wall_deadline = _number(record, "deadline") if current.lease_hard else 0
        return self.past_observed(wall=wall, monotonic=monotonic)


def expired(record: dict[str, str], *, wall: float, monotonic: float) -> bool:
    return BootstrapObservation(record).expired(record, wall=wall, monotonic=monotonic)


def renew(record: dict[str, str], *, wall: float, monotonic: float) -> None:
    current = bounds(record)
    if not current.lease_hard or expired(record, wall=wall, monotonic=monotonic):
        raise ValueError("expired native bootstrap lease cannot be renewed")
    ttl = _number(record, "ttl")
    if ttl <= 0:
        raise ValueError("invalid native bootstrap lease ttl")
    record["bootstrap_lease_deadline_monotonic"] = str(
        min(monotonic + ttl, current.lease_hard),
    )


def expire_lease(record: dict[str, str], monotonic: float) -> None:
    current = bounds(record)
    if current.lease_hard:
        record["bootstrap_lease_deadline_monotonic"] = str(
            min(current.lease_deadline, monotonic),
        )


def runtime_identity_matches(path: Path, record: dict[str, str]) -> bool:
    from ._daemon_instance_bootstrap_identity import ntfs_identity

    bounds(record)
    return ntfs_identity(path) == (record["runtime_device"], record["runtime_inode"])


def validate_handoff(record: dict[str, str], parameters: dict[str, object]) -> None:
    from . import _daemon_instance_store as store

    bounds(record)
    if (
        record["state"] != "running" or record["bootstrap_phase"] != "native"
        or record["artifact_count"] != "0" or record.get("protected", "0") != "0"
        or parameters.get("service") != record["service"]
        or not isinstance(parameters.get("runtime_root"), str)
        or not isinstance(parameters.get("source"), str)
    ):
        raise ValueError("native bootstrap handoff differs from its admitted phase")
    runtime = store._runtime_anchor(Path(str(parameters["runtime_root"])), create=False)
    source, member = store.source_provenance(Path(str(parameters["source"])))
    if (
        runtime != Path(record["runtime_root"]) or source != Path(record["source"])
        or member != record["source_member"] or not runtime_identity_matches(runtime, record)
    ):
        raise ValueError("native bootstrap source or runtime identity changed")
