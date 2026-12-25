"""Installation ownership shared by supplementary installation and retirement.

An installation that builds on already-installed dependencies holds a *lease* on them from
planning until its receipts are published. A retirement *claims* a provider before its
application-owned removal: the claim rechecks the latest receipts and leases under the receipt
lock, and a claimed provider cannot be leased. Neither side holds the lock across production,
construction or removal; expired records (a crashed owner) stop counting.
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

from . import supplementary_install as si

SCHEMA = "copilot-extensions/supplementary-ownership"
Holders = Callable[[Mapping[str, Mapping[str, Any]]], "list[str]"]


def _path(ctx: si.Context) -> Path:
    return ctx.receipts_path.with_name("ownership.json")


def _load(ctx: si.Context, now: float) -> dict[str, dict[str, dict[str, Any]]]:
    try:
        document = json.loads(_path(ctx).read_bytes())
    except FileNotFoundError:
        document = {}
    if document and (not isinstance(document, dict) or document.get("schema") != SCHEMA):
        raise ValueError(f"unsupported supplementary ownership: {_path(ctx)}")
    live: dict[str, dict[str, dict[str, Any]]] = {}
    for kind in ("leases", "retiring"):
        records = document.get(kind, {}) if document else {}
        if not isinstance(records, dict):
            raise ValueError(f"unsupported supplementary ownership: {_path(ctx)}")
        live[kind] = {
            key: record for key, record in cast("dict[str, Any]", records).items()
            if isinstance(record, dict) and isinstance(record.get("expires"), (int, float)) and record["expires"] > now
        }
    return live


def _write(ctx: si.Context, document: Mapping[str, Mapping[str, Any]]) -> None:
    ctx.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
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


def lease(ctx: si.Context, dependencies: Iterable[str], lifetime: float) -> tuple[str | None, str]:
    """``(lease, "")`` when every installed dependency is still recorded and not being retired."""
    wanted = sorted(set(dependencies))
    with _locked(ctx):
        now = time.time()
        document = _load(ctx, now)
        receipts = si.load_receipts(ctx)
        for key in wanted:
            if key not in receipts:
                return None, f"installed dependency {key} is no longer recorded"
            if key in document["retiring"]:
                return None, f"installed dependency {key} is being retired"
        identity = uuid.uuid4().hex
        document["leases"][identity] = {"dependencies": wanted, "expires": now + max(lifetime, 0.0) + 60.0}
        _write(ctx, document)
        return identity, ""


def release(ctx: si.Context, identity: str) -> None:
    with _locked(ctx):
        document = _load(ctx, time.time())
        if document["leases"].pop(identity, None) is not None:
            _write(ctx, document)


def claim(ctx: si.Context, key: str, generation: object, holders: Holders, lifetime: float) -> str | None:
    """Claim ``key`` for removal, or the reason it must be retained (re-checked under the lock)."""
    with _locked(ctx):
        now = time.time()
        document = _load(ctx, now)
        receipts = si.load_receipts(ctx)
        current = receipts.get(key)
        if current is None or current.get("generation") != generation:
            raise ValueError(f"receipt {key} changed concurrently; re-plan")
        found = holders(receipts)
        if found:
            return f"still installed: {', '.join(found)}; retained"
        if any(key in record.get("dependencies", []) for record in document["leases"].values()):
            return "an installation in progress depends on it; retained"
        document["retiring"][key] = {"expires": now + max(lifetime, 0.0) + 60.0}
        _write(ctx, document)
        return None


def unclaim(ctx: si.Context, key: str) -> None:
    with _locked(ctx):
        document = _load(ctx, time.time())
        if document["retiring"].pop(key, None) is not None:
            _write(ctx, document)
