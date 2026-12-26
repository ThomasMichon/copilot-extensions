"""Read an exact completed create receipt without creating or migrating a ledger."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from .attribution_recovery_proof import RecoveryRefusal, _event_object, mapping, sha, url_key
from .dynamic_subscriptions import _normalize_api_base


def opening_from_ledger(
    ledger: Path, key: str, *, endpoint: str, repo: str, number: int, branch: object, worktree: str, url: str,
) -> tuple[str, str]:
    if not ledger.is_absolute() or not ledger.is_file() or ledger.is_symlink() or not key or len(key) > 256:
        raise RecoveryRefusal("Opening ledger must be a local absolute file with its exact create key")
    scope = f"create:gitea:{_normalize_api_base(endpoint)}:{repo.casefold()}"
    try:
        with closing(sqlite3.connect(f"{ledger.as_uri()}?mode=ro", uri=True, timeout=2)) as db:
            db.execute("PRAGMA query_only = ON")
            records = db.execute(
                "SELECT state, CASE WHEN length(response_json) <= 262144 THEN response_json END "
                "FROM mutation_receipts WHERE scope = ? AND idem_key = ? LIMIT 2", (scope, key),
            ).fetchall()
        if len(records) != 1 or records[0][0] != "completed" or not isinstance(records[0][1], str):
            raise ValueError
        raw = records[0][1]
        receipt = mapping(json.loads(raw, object_pairs_hook=_event_object))
    except (sqlite3.Error, OSError, ValueError, RecursionError):
        raise RecoveryRefusal("No unique completed creation receipt for the selected forge, repository and key") from None
    if (
        receipt.get("created") is not True or receipt.get("pr_opened") is not True
        or receipt.get("reused") is not False or receipt.get("reconciled") is True
        or receipt.get("provider") != "gitea" or str(receipt.get("repo")).casefold() != repo.casefold()
        or type(receipt.get("number")) is not int or receipt.get("number") != number
        or receipt.get("head") != branch or receipt.get("claimed_by") != worktree
        or url_key(receipt.get("url")) != url_key(url)
    ):
        raise RecoveryRefusal("Completed creation receipt does not identify this original, owned PR open")
    return sha(receipt.get("head_sha")), hashlib.sha256(raw.encode()).hexdigest()
