"""Installation ownership shared by supplementary installation and retirement.

An installation attempt holds a *lease* naming every installed key it builds on and every key it
publishes, from before construction until its receipts are published; recovered receipts are
published inside the same locked step that takes the lease. A retirement *claims* a receipt
before its application-owned removal: the claim re-checks the latest receipts, leases and claims
under the receipt lock and is created only when no live claim exists. Every record carries an
owner token and only its owner releases it. Neither side holds the lock across construction or
removal; expired records (a crashed owner) stop counting. The receipt is deleted only by
``finish``, which re-validates the whole decision under the lock after removal returns.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
import time
from typing import Any, cast
import uuid

from . import supplementary_documents as documents, supplementary_install as si

SCHEMA = "copilot-extensions/supplementary-ownership"
Holders = Callable[[Mapping[str, Mapping[str, Any]]], "list[str]"]
Document = dict[str, dict[str, dict[str, Any]]]


def _path(ctx: si.Context) -> Path:
    return ctx.receipts_path.with_name("ownership.json")


def _load(ctx: si.Context, now: float) -> Document:
    """Live records only; a missing document is empty and never created by reading."""
    try:
        document = documents.load_json(_path(ctx).read_bytes())
    except FileNotFoundError:
        document = {"schema": SCHEMA}
    if not isinstance(document, dict) or document.get("schema") != SCHEMA:
        raise ValueError(f"unsupported supplementary ownership: {_path(ctx)}")
    live: Document = {}
    for kind in ("leases", "retiring"):
        records = document.get(kind, {})
        if not isinstance(records, dict):
            raise ValueError(f"unsupported supplementary ownership: {_path(ctx)}")
        live[kind] = {
            key: record for key, record in cast("dict[str, Any]", records).items()
            if isinstance(record, dict) and isinstance(record.get("token"), str)
            and isinstance(record.get("expires"), (int, float)) and record["expires"] > now
        }
    return live


def _write(ctx: si.Context, document: Document) -> None:
    payload = json.dumps({"schema": SCHEMA, **document}, indent=2, sort_keys=True) + "\n"
    descriptor, temporary = tempfile.mkstemp(prefix=".ownership-", dir=ctx.state_dir)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(payload)
        os.replace(temporary, _path(ctx))
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


@contextmanager
def _locked(ctx: si.Context) -> Iterator[None]:
    from .config_write_lock import config_write_lock

    ctx.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with config_write_lock(ctx.receipts_path):
        yield


def _token() -> str:
    return uuid.uuid4().hex


def lease(
    ctx: si.Context, *, installed: Iterable[str], publishing: Iterable[str],
    recovered: Mapping[str, Mapping[str, Any]], lifetime: float,
) -> tuple[str | None, str]:
    """Lease an attempt's keys and publish its recovered receipts in one locked step.

    ``installed`` keys must still be recorded; no leased key may be claimed for retirement.
    Returns ``(token, "")``, or ``(None, reason)`` when the attempt must wait and re-plan.
    """
    required = set(installed)
    keys = sorted(required | set(publishing) | set(recovered))
    with _locked(ctx):
        now = time.time()
        document = _load(ctx, now)
        receipts = si.load_receipts(ctx)
        for key in keys:
            if key in required and key not in receipts:
                return None, f"installed dependency {key} is no longer recorded"
            if key in document["retiring"]:
                return None, f"{key} is being retired"
        token = _token()
        document["leases"][token] = {"token": token, "keys": keys, "expires": now + max(lifetime, 0.0) + 60.0}
        _write(ctx, document)
        if recovered:
            try:
                si.merge_receipts_locked(ctx, recovered)
            except BaseException:
                del document["leases"][token]
                _write(ctx, document)
                raise
        return token, ""


def release(ctx: si.Context, token: str) -> None:
    """Drop the caller's own lease; another owner's records are never touched."""
    with _locked(ctx):
        document = _load(ctx, time.time())
        if document["leases"].pop(token, None) is not None:
            _write(ctx, document)


def _retain(
    document: Document, receipts: Mapping[str, Mapping[str, Any]], key: str, generation: object,
    holders: Holders,
) -> str | None:
    current = receipts.get(key)
    if current is None or current.get("generation") != generation:
        raise ValueError(f"receipt {key} changed concurrently; re-plan")
    if key in document["retiring"]:
        return "another retirement of it is in progress; retained"
    found = holders(receipts)
    if found:
        return f"still installed: {', '.join(found)}; retained"
    if any(key in record.get("keys", []) for record in document["leases"].values()):
        return "an installation in progress depends on it; retained"
    return None


def claim(
    ctx: si.Context, key: str, generation: object, holders: Holders, lifetime: float,
) -> tuple[str | None, str]:
    """Create-only claim on ``key`` for removal: ``(token, "")`` or ``(None, retain reason)``."""
    with _locked(ctx):
        now = time.time()
        document = _load(ctx, now)
        reason = _retain(document, si.load_receipts(ctx), key, generation, holders)
        if reason is not None:
            return None, reason
        token = _token()
        document["retiring"][key] = {"token": token, "expires": now + max(lifetime, 0.0) + 60.0}
        _write(ctx, document)
        return token, ""


def preview(ctx: si.Context, key: str, generation: object, holders: Holders) -> str | None:
    """``claim``'s decision without the lock or any write (for ``--dry-run``)."""
    return _retain(_load(ctx, time.time()), si.load_receipts(ctx), key, generation, holders)


def unclaim(ctx: si.Context, key: str, token: str) -> None:
    """Drop the caller's own claim; a claim another owner holds now is left in place."""
    with _locked(ctx):
        document = _load(ctx, time.time())
        record = document["retiring"].get(key)
        if record is not None and record.get("token") == token:
            del document["retiring"][key]
            _write(ctx, document)


def finish(ctx: si.Context, key: str, receipt: Mapping[str, Any], token: str, holders: Holders) -> None:
    """Delete the retired receipt and this owner's claim in one locked, re-validated step.

    Removal ran without the lock, so the decision is re-made against the latest records: the
    claim must still be this owner's, the receipt exactly the one retired (a republished or newer
    receipt is never deleted), and no lease or installed dependent may name it.
    """
    with _locked(ctx):
        document = _load(ctx, time.time())
        record = document["retiring"].get(key)
        if record is None or record.get("token") != token:
            raise ValueError(f"retirement claim on {key} expired or is held by another owner; re-plan")
        receipts = si.load_receipts(ctx)
        current = receipts.get(key)
        if current is not None and current != receipt:
            raise ValueError(f"receipt {key} changed concurrently; re-plan")
        found = holders(receipts)
        if found:
            raise ValueError(f"{', '.join(found)} now depends on it; re-plan")
        if any(key in lease.get("keys", []) for lease in document["leases"].values()):
            raise ValueError("an installation in progress now depends on it; re-plan")
        if current is not None:
            del receipts[key]
            si._write_receipts(ctx, receipts)
        del document["retiring"][key]
        _write(ctx, document)
