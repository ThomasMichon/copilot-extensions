"""Verify an existing SQLite consumer before optional private runtime transfer."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from .db import Database


def verify_database_binding(database: Database) -> None:
    """Check the retained connection without opening, repairing or migrating one.

    SQLite's main-file name must match the advertised database, with no
    untransferred attached or temporary schema. Prepared file identity and
    connection write policy remain distinct checks, not native handle custody.
    """
    try:
        if type(database) is not Database:
            raise ValueError
        connection = getattr(database._local, "conn", None)
        if not isinstance(connection, sqlite3.Connection):
            raise ValueError
        rows = connection.execute("PRAGMA database_list").fetchall()
        if (
            len(rows) != 1 or rows[0][0] != 0 or rows[0][1] != "main"
            or not rows[0][2]
        ):
            raise ValueError
        expected = database.db_path.resolve(strict=True)
        if Path(rows[0][2]).resolve(strict=True) != expected:
            raise ValueError
        identity = database._read_only_file_id
        if identity is not None:
            stat = expected.stat()
            if (stat.st_dev, stat.st_ino) != identity:
                raise ValueError
        query_only = connection.execute("PRAGMA query_only").fetchone()
        if query_only is None or query_only[0] != int(database.read_only):
            raise ValueError
    except (AttributeError, OSError, TypeError, ValueError, sqlite3.Error):
        raise ValueError("Database connection does not match retained owner") from None
