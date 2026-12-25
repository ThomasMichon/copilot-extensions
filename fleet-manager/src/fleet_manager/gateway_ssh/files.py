"""Durable Gateway public authorization state and admitted-effect fences.

SQLite supplies cross-process serialization, atomic publication, and FULL-sync
commit. These files contain public domain state only, never credentials.
"""

from __future__ import annotations

import os
import sqlite3
import stat
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from typing import Any

from .enrollment import initial_state, validate_state
from .protocol import (
    MAX_BYTES,
    Refused,
    UnknownEffect,
    decode,
    encode,
    fields,
    public_key,
    roster,
    text,
)

_SCHEMA = (
    "CREATE TABLE gateway (id INTEGER PRIMARY KEY CHECK(id=1), "
    "revision INTEGER NOT NULL, payload BLOB NOT NULL)"
)


def checked_path(value: str | os.PathLike[str]) -> Path:
    path = Path(value)
    if not path.is_absolute():
        raise Refused("absolute-domain-path-required")
    for candidate in (path, *path.parents):
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise Refused("domain-reparse-path-refused")
        if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
            raise Refused("domain-hardlink-refused")
    return path


class _Database:
    def __init__(self, root: str | os.PathLike[str], name: str) -> None:
        self.root = Path(root)
        if not self.root.is_absolute():
            raise Refused("absolute-domain-path-required")
        self.path = self.root / name

    def exists(self) -> bool:
        checked_path(self.path)
        return self.path.exists()

    @contextmanager
    def open(self, *, create: bool = False) -> Iterator[sqlite3.Connection]:
        checked_path(self.path)
        if not self.root.exists():
            if not create:
                raise Refused("domain-state-uninitialized")
            self.root.mkdir(mode=0o700)
        if not self.root.is_dir():
            raise Refused("domain-root-not-directory")
        if os.name != "nt" and self.root.stat().st_mode & 0o022:
            raise Refused("domain-root-writable-by-others")
        existed = self.path.exists()
        if not existed:
            if not create:
                raise Refused("domain-state-uninitialized")
            try:
                fd = os.open(
                    self.path,
                    os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                )
                os.close(fd)
            except FileExistsError:
                existed = True
        for suffix in ("", "-journal", "-wal", "-shm"):
            checked_path(str(self.path) + suffix)
        before = self.path.stat()
        if before.st_size > 4 * 1024 * 1024:
            raise Refused("domain-database-too-large")
        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(self.path, timeout=10, isolation_level=None)
            connection.execute("PRAGMA busy_timeout=10000")
            connection.execute("PRAGMA synchronous=FULL")
            if connection.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
                raise Refused("unknown-domain-journal-mode")
            connection.execute("BEGIN IMMEDIATE")
            objects = connection.execute("SELECT type,name,sql FROM sqlite_master").fetchall()
            if not objects and not existed and create:
                connection.execute(_SCHEMA)
            elif objects != [("table", "gateway", _SCHEMA)]:
                raise Refused("unknown-domain-database-schema")
            yield connection
            checked_path(self.path)
            after = self.path.stat()
            if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
                raise UnknownEffect("domain-database-identity-changed")
            try:
                connection.commit()
            except sqlite3.Error:
                raise UnknownEffect("domain-publication-outcome-unknown") from None
        except sqlite3.Error:
            raise Refused("domain-database-unavailable-or-corrupt") from None
        finally:
            if connection is not None:
                connection.close()

    @staticmethod
    def read(connection: sqlite3.Connection) -> tuple[int, Any]:
        sizes = connection.execute("SELECT length(payload) FROM gateway LIMIT 2").fetchall()
        if len(sizes) != 1 or type(sizes[0][0]) is not int or sizes[0][0] > MAX_BYTES:
            raise Refused("unknown-domain-state")
        rows = connection.execute("SELECT revision,payload FROM gateway LIMIT 1").fetchall()
        revision, raw = rows[0]
        if type(revision) is not int or revision < 0:
            raise Refused("invalid-domain-revision")
        return revision, decode(raw)

    @staticmethod
    def write(connection: sqlite3.Connection, revision: int, value: Any) -> None:
        changed = connection.execute(
            "UPDATE gateway SET revision=?,payload=? WHERE id=1 AND revision=?",
            (revision + 1, encode(value), revision),
        ).rowcount
        if changed != 1:
            raise Refused("stale-domain-revision")


def _authorities(value: Any) -> dict[str, str]:
    checked = fields(value, ("request_public_key", "recovery_public_key"))
    keys = {k: public_key(v) for k, v in checked.items()}
    if len(set(keys.values())) != 2:
        raise Refused("authority-role-conflict")
    return keys


class FileState:
    """Public authorization oracle: enrollment, audit, and authority pins commit together."""

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        request_public_key: str,
        recovery_public_key: str,
    ) -> None:
        self.db = _Database(root, "gateway-public.sqlite3")
        self.authorities = _authorities({
            "request_public_key": request_public_key,
            "recovery_public_key": recovery_public_key,
        })
        self.snapshot()

    @classmethod
    def initialize(
        cls,
        root: str | os.PathLike[str],
        *,
        request_public_key: str,
        recovery_public_key: str,
        state: dict[str, Any] | None = None,
    ) -> FileState:
        authorities = _authorities({
            "request_public_key": request_public_key,
            "recovery_public_key": recovery_public_key,
        })
        validated = validate_state(initial_state() if state is None else state)
        value = {
            "schema": 1,
            "authorities": authorities,
            "state": validated,
            "pins": roster(validated["peers"] + [r["peer"] for r in validated["pending"]]),
        }
        cls._validate(value, authorities)
        db = _Database(root, "gateway-public.sqlite3")
        with db.open(create=True) as connection:
            if connection.execute("SELECT count(*) FROM gateway").fetchone()[0]:
                raise Refused("domain-already-initialized")
            connection.execute("INSERT INTO gateway VALUES(1,0,?)", (encode(value),))
        return cls(
            root,
            request_public_key=authorities["request_public_key"],
            recovery_public_key=authorities["recovery_public_key"],
        )

    @staticmethod
    def _validate(value: Any, authorities: dict[str, str]) -> dict[str, Any]:
        checked = fields(value, ("schema", "authorities", "state", "pins"))
        if (
            type(checked["schema"]) is not int
            or checked["schema"] != 1
            or checked["authorities"] != authorities
        ):
            raise Refused("domain-authority-pin-mismatch")
        _authorities(checked["authorities"])
        state = validate_state(checked["state"])
        pins = roster(checked["pins"])
        rows = state["peers"] + [r["peer"] for r in state["pending"]]
        if any(row not in pins for row in rows):
            raise Refused("domain-identity-pin-mismatch")
        keys = {r[k] for r in pins for k in ("public_key", "host_key")}
        if keys & set(authorities.values()):
            raise Refused("authority-peer-key-conflict")
        return {"schema": 1, "authorities": authorities, "state": state, "pins": pins}

    def bind_authorities(self, request_public_key: str, recovery_public_key: str) -> None:
        if self.authorities != _authorities({
            "request_public_key": request_public_key,
            "recovery_public_key": recovery_public_key,
        }):
            raise Refused("domain-authority-pin-mismatch")

    def snapshot_with_revision(self) -> tuple[int, dict[str, Any]]:
        with self.db.open() as connection:
            revision, value = self.db.read(connection)
            validated = self._validate(value, self.authorities)
            return revision, deepcopy(validated["state"])

    def snapshot(self) -> dict[str, Any]:
        return self.snapshot_with_revision()[1]

    def _transition(
        self,
        transition: Callable[[dict[str, Any]], Any],
        expected: int | None = None,
    ) -> Any:
        with self.db.open() as connection:
            revision, value = self.db.read(connection)
            value = self._validate(value, self.authorities)
            if expected is not None and revision != expected:
                raise Refused("stale-domain-revision")
            state = deepcopy(value["state"])
            result = transition(state)
            state = validate_state(state)
            if state != value["state"]:
                pins = {r["machine"]: r for r in value["pins"]}
                for row in state["peers"] + [r["peer"] for r in state["pending"]]:
                    if row["machine"] in pins and pins[row["machine"]] != row:
                        raise Refused("retained-identity-pin-mismatch")
                    pins[row["machine"]] = row
                value.update(state=state, pins=roster(list(pins.values())))
                self._validate(value, self.authorities)
                self.db.write(connection, revision, value)
            return result

    def transaction(self, transition: Callable[[dict[str, Any]], Any]) -> Any:
        return self._transition(transition)

    def compare_and_swap(self, revision: int, state: dict[str, Any]) -> None:
        if type(revision) is not int or revision < 0:
            raise Refused("invalid-domain-revision")
        checked = validate_state(state)

        def replace(current: dict[str, Any]) -> None:
            current.clear()
            current.update(checked)

        self._transition(replace, expected=revision)


class FileEffects:
    """Durable write-ahead admission, scoped to one exact public config binding."""

    def __init__(self, root: str | os.PathLike[str], binding: str) -> None:
        text(binding, 128)
        self.binding = binding
        self.db = _Database(root, "gateway-effects.sqlite3")

    def _read(self, connection: sqlite3.Connection) -> tuple[int, dict[str, Any]]:
        revision, raw = self.db.read(connection)
        value = fields(raw, ("schema", "binding", "effect"))
        if type(value["schema"]) is not int or value["schema"] != 1 or value["binding"] != self.binding:
            raise Refused("effects-binding-mismatch")
        effect = value["effect"]
        if effect is not None:
            ev = fields(effect, ("id", "operation", "status"))
            if (
                not isinstance(ev["id"], str)
                or len(ev["id"]) != 32
                or any(c not in "0123456789abcdef" for c in ev["id"])
                or ev["status"] not in ("intent", "complete", "refused", "unknown", "reconciled")
            ):
                raise Refused("invalid-effect-record")
            text(ev["operation"])
        return revision, value

    def pending(self) -> dict[str, Any] | None:
        if not self.db.exists():
            return None
        with self.db.open() as connection:
            _, value = self._read(connection)
            effect = value["effect"]
            if isinstance(effect, dict) and effect["status"] in ("intent", "unknown"):
                return deepcopy(effect)
            return None

    @property
    def blocked(self) -> bool:
        return self.pending() is not None

    def _finish(self, expected: dict[str, Any], status: str) -> None:
        with self.db.open() as connection:
            revision, value = self._read(connection)
            if value["effect"] != expected:
                raise UnknownEffect("effect-fence-changed")
            value["effect"] = {**expected, "status": status}
            self.db.write(connection, revision, value)

    def execute(self, operation: str, callback: Callable[[], Any]) -> Any:
        text(operation)
        effect = {"id": uuid.uuid4().hex, "operation": operation, "status": "intent"}
        with self.db.open(create=True) as connection:
            if not connection.execute("SELECT count(*) FROM gateway").fetchone()[0]:
                init_value: dict[str, Any] = {"schema": 1, "binding": self.binding, "effect": None}
                connection.execute("INSERT INTO gateway VALUES(1,0,?)", (encode(init_value),))
            revision, value = self._read(connection)
            if isinstance(value["effect"], dict) and value["effect"]["status"] in ("intent", "unknown"):
                raise UnknownEffect("durable-owner-reconciliation-required")
            value["effect"] = effect
            self.db.write(connection, revision, value)
        try:
            result = callback()
        except Refused:
            try:
                self._finish(effect, "refused")
            except Exception:
                raise UnknownEffect("effect-refusal-publication-unknown") from None
            raise
        except Exception:
            try:
                self._finish(effect, "unknown")
            except Exception:
                pass
            raise UnknownEffect("durable-owner-effect-unknown") from None
        try:
            self._finish(effect, "complete")
        except Exception:
            raise UnknownEffect("effect-completion-publication-unknown") from None
        return result

    def reconcile(
        self,
        expected: dict[str, Any] | None,
        read_owner: Callable[[], bool],
    ) -> None:
        if read_owner() is not True:
            raise UnknownEffect("owner-reconciliation-incomplete")
        if expected is None or expected.get("status") not in ("intent", "unknown"):
            raise Refused("exact-pending-effect-required")
        self._finish(expected, "reconciled")
