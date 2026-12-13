"""Wave 4D CLI convergence for ``agent-bridge`` onto ``agent-cli-core``.

Adds ``[DATA]`` ``--format {table,json,jsonl}`` streaming on ``sessions`` and the
new ``feed`` subcommand, ``[PROC]`` ``--dry-run`` plans across ``create``/``send``/
``stop``/``end``, scoped ``--key`` idempotency on ``send``, ``session <verb>``
noun-verb routing, ``MIGRATION_MAP`` real-time ``[CLI-RELEARN]`` forwarding, and
``$CE_JOB_ID`` emergent-session artifact recording behind a single KillSwitch GUID.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import sqlite3
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from agent_cli_core import (
    DryRunPlan,
    OutputFormat,
    Tier,
    emit_records,
    format_relearn_card,
    record_emergent_artifact,
)
from agent_killswitch import tripped

AGENT_BRIDGE_CONVERGENCE_GUID = "6c2e94b1-8d37-4f52-a190-3e7b5c8d2a14"

MIGRATION_MAP: dict[str, str] = {
    "list-sessions": "sessions",
    "session-list": "sessions",
    "session-peek": "peek",
    "session-send": "send",
    "session-stop": "stop",
}

_SESSION_NOUN_MAP: dict[str, str] = {
    "list": "sessions",
    "sessions": "sessions",
    "status": "session-status",
    "peek": "peek",
    "feed": "feed",
    "read": "read",
    "wait": "wait",
    "send": "send",
    "create": "create",
    "stop": "stop",
    "end": "end",
    "resume": "resume",
}

_GLOBAL_VALUE_FLAGS: frozenset[str] = frozenset({"--project", "-p"})

DATA_EXAMPLES: tuple[str, ...] = (
    "sessions --format jsonl",
    "feed <session-id> --format jsonl",
    "peek <target> --json",
)

PROC_EXAMPLES: tuple[str, ...] = (
    "create <target> [prompt] [--dry-run]",
    "send <target> <prompt> [--dry-run] [--key <k>]",
    "stop <session-id> [--dry-run]",
)

_DRY_RUN_COMMANDS: frozenset[str] = frozenset({"create", "send", "stop", "end"})

_LOCK_MUTEX = threading.Lock()
_ACTIVE_KEYS: set[str] = set()
_HELD_MUTEX = threading.Lock()
_HELD_LOCKS: dict[str, _ActiveBridgeLock] = {}


def convergence_enabled() -> bool:
    """Return True unless ``agent-bridge`` subsystem or Wave 4D GUID is tripped."""
    return not (tripped("agent-bridge") or tripped(AGENT_BRIDGE_CONVERGENCE_GUID))


def _lock_fd_nb(fd: int) -> None:
    os.lseek(fd, 0, os.SEEK_SET)
    if sys.platform == "win32":
        import msvcrt

        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        return
    import fcntl

    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_fd(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        with contextlib.suppress(OSError):
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        return
    import fcntl

    with contextlib.suppress(OSError):
        fcntl.flock(fd, fcntl.LOCK_UN)


def _ensure_private_dir(path: Path) -> None:
    missing: list[Path] = []
    cur = path
    while not cur.exists():
        missing.append(cur)
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    path.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32" and os.name != "nt":
        for target in (path, *missing):
            with contextlib.suppress(OSError):
                os.chmod(target, 0o700)


def _harden_sqlite_permissions(db_path: Path) -> None:
    if sys.platform == "win32" or os.name == "nt":
        return
    for candidate in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
        if candidate.is_file():
            with contextlib.suppress(OSError):
                os.chmod(candidate, 0o600)


class _ActiveBridgeLock:
    """OS-backed exclusive file lock + in-process guard for live ``send --key`` calls."""

    def __init__(self, lock_id: str, path: Path, fd: int | None) -> None:
        self._lock_id = lock_id
        self._path = path
        self._fd = fd

    @classmethod
    def acquire(cls, lock_id: str, path: Path) -> _ActiveBridgeLock:
        with _LOCK_MUTEX:
            if lock_id in _ACTIVE_KEYS:
                raise BlockingIOError("bridge key lock held in current process")
            _ensure_private_dir(path.parent)
            flags = os.O_RDWR | os.O_CREAT
            if sys.platform != "win32" and os.name != "nt":
                fd = os.open(path, flags, 0o600)
                with contextlib.suppress(OSError):
                    os.fchmod(fd, 0o600)
            else:
                fd = os.open(path, flags)
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, b"1")
                _lock_fd_nb(fd)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.close(fd)
                raise
            _ACTIVE_KEYS.add(lock_id)
            return cls(lock_id, path, fd)

    def release(self) -> None:
        """Release the OS lock and fd while keeping the per-key lock file persistent."""
        with _LOCK_MUTEX:
            fd = self._fd
            self._fd = None
            _ACTIVE_KEYS.discard(self._lock_id)
            if fd is not None:
                try:
                    _unlock_fd(fd)
                finally:
                    with contextlib.suppress(OSError):
                        os.close(fd)


def _default_bridge_idem_db_path() -> Path:
    durable = os.environ.get("COPILOT_EXTENSIONS_DURABLE_HOME", "").strip()
    if durable:
        return Path(durable) / "agent-bridge" / "cli-idempotency.sqlite3"
    agent_home = os.environ.get("AGENT_HOME", "").strip()
    if agent_home:
        return Path(agent_home) / ".agent-bridge" / "cli-idempotency.sqlite3"
    return Path.home() / ".copilot-extensions" / "agent-bridge" / "cli-idempotency.sqlite3"


class BridgeKeyLedger:
    """Scoped SQLite-WAL idempotency store for ``agent-bridge send --key``."""

    def __init__(self, db_path: Path | None = None) -> None:
        self._db_path = db_path or _default_bridge_idem_db_path()

    def _lock_path(self, scope: str, clean_key: str) -> tuple[str, Path]:
        digest = hashlib.sha256(
            f"{self._db_path.resolve()}\0{scope}\0{clean_key}".encode()
        ).hexdigest()[:32]
        return digest, self._db_path.parent / "idempotency-locks" / f"{digest}.lock"

    def _connect(self) -> sqlite3.Connection:
        _ensure_private_dir(self._db_path.parent)
        if sys.platform != "win32" and os.name != "nt" and not self._db_path.is_dir():
            fd = os.open(self._db_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                with contextlib.suppress(OSError):
                    os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
        conn = sqlite3.connect(str(self._db_path), timeout=5.0, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS bridge_key_receipts ("
            "scope TEXT NOT NULL, "
            "idem_key TEXT NOT NULL, "
            "payload_sha256 TEXT NOT NULL, "
            "state TEXT NOT NULL, "
            "owner_token TEXT NOT NULL, "
            "response_json TEXT NOT NULL, "
            "recorded_at REAL NOT NULL, "
            "PRIMARY KEY (scope, idem_key))"
        )
        _harden_sqlite_permissions(self._db_path)
        return conn

    @staticmethod
    def fingerprint(payload: Mapping[str, object]) -> str:
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def lookup(self, scope: str, idem_key: str, fp: str) -> dict[str, Any] | None:
        clean_key = idem_key.strip()
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT payload_sha256, state, response_json FROM bridge_key_receipts "
                "WHERE scope = ? AND idem_key = ?",
                (scope, clean_key),
            ).fetchone()
        if row is None:
            return None
        stored_fp, state, raw_json = str(row[0]), str(row[1]), str(row[2])
        if stored_fp != fp:
            raise ValueError(
                f"idempotency --key {clean_key!r} was already used for {scope} "
                "with different parameters"
            )
        if state != "completed":
            return None
        parsed = json.loads(raw_json)
        return {**parsed, "replayed": True} if isinstance(parsed, dict) else None

    def acquire_or_wait(
        self, scope: str, idem_key: str, fp: str, *, wait_timeout: float = 30.0
    ) -> tuple[str, dict[str, Any] | None]:
        clean_key = idem_key.strip()
        lock_id, lock_file = self._lock_path(scope, clean_key)
        deadline = time.monotonic() + wait_timeout
        while True:
            cached = self.lookup(scope, clean_key, fp)
            if cached is not None:
                return "", cached
            try:
                active_lock = _ActiveBridgeLock.acquire(lock_id, lock_file)
            except OSError:
                if time.monotonic() >= deadline:
                    raise RuntimeError(
                        f"concurrent send with --key {clean_key!r} is still in progress"
                    ) from None
                time.sleep(0.05)
                continue
            try:
                now = time.time()
                with contextlib.closing(self._connect()) as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        row = conn.execute(
                            "SELECT payload_sha256, state, response_json "
                            "FROM bridge_key_receipts WHERE scope = ? AND idem_key = ?",
                            (scope, clean_key),
                        ).fetchone()
                        if row is None:
                            token = uuid.uuid4().hex
                            conn.execute(
                                "INSERT INTO bridge_key_receipts "
                                "(scope, idem_key, payload_sha256, state, owner_token, "
                                "response_json, recorded_at) "
                                "VALUES (?, ?, ?, 'reserved', ?, '{}', ?)",
                                (scope, clean_key, fp, token, now),
                            )
                            conn.execute("COMMIT")
                            with _HELD_MUTEX:
                                _HELD_LOCKS[token] = active_lock
                            return token, None
                        stored_fp, state, raw_json = str(row[0]), str(row[1]), str(row[2])
                        if stored_fp != fp:
                            conn.execute("COMMIT")
                            active_lock.release()
                            raise ValueError(
                                f"idempotency --key {clean_key!r} was already used "
                                f"for {scope} with different parameters"
                            )
                        if state == "completed":
                            conn.execute("COMMIT")
                            active_lock.release()
                            parsed = json.loads(raw_json)
                            if isinstance(parsed, dict):
                                return "", {**parsed, "replayed": True}
                        if state == "reserved":
                            token = uuid.uuid4().hex
                            conn.execute(
                                "UPDATE bridge_key_receipts "
                                "SET owner_token = ?, recorded_at = ? "
                                "WHERE scope = ? AND idem_key = ? AND state = 'reserved'",
                                (token, now, scope, clean_key),
                            )
                            conn.execute("COMMIT")
                            with _HELD_MUTEX:
                                _HELD_LOCKS[token] = active_lock
                            return token, None
                        conn.execute("COMMIT")
                        active_lock.release()
                        raise RuntimeError(
                            f"previous send with --key {clean_key!r} left an unconfirmed "
                            "outcome; inspect delivery-receipt before retrying"
                        )
                    except Exception:
                        with contextlib.suppress(sqlite3.Error):
                            conn.execute("ROLLBACK")
                        raise
            except BaseException:
                with _HELD_MUTEX:
                    unassigned = active_lock not in _HELD_LOCKS.values()
                if unassigned:
                    active_lock.release()
                raise

    def mark_dispatched(self, scope: str, idem_key: str, token: str) -> None:
        if not token:
            return
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE bridge_key_receipts SET state = 'dispatched', recorded_at = ? "
                "WHERE scope = ? AND idem_key = ? AND owner_token = ?",
                (time.time(), scope, idem_key.strip(), token),
            )
            conn.execute("COMMIT")

    def complete(self, scope: str, idem_key: str, token: str, response: Mapping[str, Any]) -> None:
        if not token:
            return
        serialized = json.dumps(dict(response), sort_keys=True)
        try:
            with contextlib.closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE bridge_key_receipts "
                    "SET state = 'completed', owner_token = '', response_json = ?, "
                    "recorded_at = ? WHERE scope = ? AND idem_key = ? AND owner_token = ?",
                    (serialized, time.time(), scope, idem_key.strip(), token),
                )
                conn.execute("COMMIT")
        finally:
            self._drop_lock(token)

    def mark_uncertain(self, scope: str, idem_key: str, token: str, detail: str) -> None:
        if not token:
            return
        err_json = json.dumps({"error": detail}, sort_keys=True)
        try:
            with contextlib.closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE bridge_key_receipts "
                    "SET state = 'uncertain', owner_token = '', response_json = ?, "
                    "recorded_at = ? WHERE scope = ? AND idem_key = ? AND owner_token = ? "
                    "AND state != 'completed'",
                    (err_json, time.time(), scope, idem_key.strip(), token),
                )
                conn.execute("COMMIT")
        finally:
            self._drop_lock(token)

    def release_not_attempted(self, scope: str, idem_key: str, token: str) -> None:
        if not token:
            return
        try:
            with contextlib.closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "DELETE FROM bridge_key_receipts "
                    "WHERE scope = ? AND idem_key = ? AND owner_token = ? "
                    "AND state = 'reserved'",
                    (scope, idem_key.strip(), token),
                )
                conn.execute("COMMIT")
        finally:
            self._drop_lock(token)

    @staticmethod
    def _drop_lock(token: str) -> None:
        with _HELD_MUTEX:
            held = _HELD_LOCKS.pop(token, None)
        if held is not None:
            held.release()


def _find_verb_index(tokens: Sequence[str]) -> int:
    idx = 0
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        if tok in _GLOBAL_VALUE_FLAGS:
            idx += 2
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        return idx
    return n


def rewrite_legacy_argv(argv: Sequence[str] | None) -> list[str] | None:
    """Rewrite ``MIGRATION_MAP`` aliases (with ``[CLI-RELEARN]``) and ``session <verb>``."""
    if argv is None:
        raw = list(sys.argv[1:])
        rewritten = _rewrite_tokens(raw)
        if rewritten != raw:
            sys.argv[1:] = rewritten
        return None
    return _rewrite_tokens(list(argv))


def _rewrite_tokens(tokens: list[str]) -> list[str]:
    if not tokens or not convergence_enabled():
        return tokens
    idx = _find_verb_index(tokens)
    if idx >= len(tokens):
        return tokens
    verb = tokens[idx]
    if verb == "session" and (idx + 1) < len(tokens):
        mapped_sub = _SESSION_NOUN_MAP.get(tokens[idx + 1])
        if mapped_sub is not None:
            return [*tokens[:idx], mapped_sub, *tokens[idx + 2 :]]
    canonical = MIGRATION_MAP.get(verb)
    if canonical is None:
        return tokens
    card, _ = format_relearn_card(
        "agent-bridge",
        verb,
        known_verbs=("sessions", "feed", "peek", "read", "wait", "create", "send", "stop", "end"),
        migration_map={k: (v,) for k, v in MIGRATION_MAP.items()},
        data_examples=DATA_EXAMPLES,
        proc_examples=PROC_EXAMPLES,
    )
    print(card, file=sys.stderr)
    updated = list(tokens)
    updated[idx] = canonical
    return updated


def add_format_flag(
    parser: argparse.ArgumentParser, *, default: str | None = None
) -> None:
    parser.add_argument(
        "--format",
        dest="out_format",
        choices=("table", "json", "jsonl"),
        default=default,
        help="[DATA] output format: table, json, or jsonl (NDJSON)",
    )


def add_dry_run_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="[PROC] preview the mutation plan as JSON without modifying bridge sessions",
    )


def emit_sessions_formatted(sessions: Sequence[Mapping[str, Any]], raw_fmt: str) -> None:
    if not convergence_enabled():
        print("[FAIL] --format is disabled by killswitch.", file=sys.stderr)
        sys.exit(2)
    fmt: OutputFormat = (
        "jsonl" if raw_fmt == "jsonl" else ("json" if raw_fmt == "json" else "table")
    )
    emit_records(
        sessions,
        fmt=fmt,
        columns=("session_id", "agent_name", "status", "turn_count", "updated_at"),
    )


def maybe_handle_dry_run(args: argparse.Namespace) -> bool:
    if not bool(getattr(args, "dry_run", False)):
        return False
    cmd = str(getattr(args, "command", "") or "")
    if cmd not in _DRY_RUN_COMMANDS:
        return False
    if not convergence_enabled():
        print(
            f"[FAIL] --dry-run on {cmd} is disabled by killswitch; "
            "refusing to execute a real mutation.",
            file=sys.stderr,
        )
        sys.exit(2)
    step: dict[str, object] = {"step": f"bridge-{cmd}"}
    if cmd in ("create", "send"):
        target = str(getattr(args, "target", "") or "")
        step["target"] = target
        if cmd == "create":
            if getattr(args, "detach", False) and not getattr(args, "cli", False):
                print("[FAIL] --detach requires --cli", file=sys.stderr)
                sys.exit(2)
            step["cli_mode"] = bool(getattr(args, "cli", False))
            if getattr(args, "worktree_id", None):
                step["worktree_id"] = str(args.worktree_id)
        else:
            key_err = validate_send_key_flags(args)
            if key_err is not None:
                print(f"[FAIL] {key_err}", file=sys.stderr)
                sys.exit(2)
            from .session_targeting_cli import _resolve_prompt

            prompt = _resolve_prompt(args, required=True)
            args.prompt = prompt
            args.prompt_file = None
            step["prompt_chars"] = len(prompt or "")
            eff_key = effective_send_key(args)
            if eff_key:
                step["key"] = eff_key
    else:
        target = str(getattr(args, "session_id", "") or "")
        step["session_id"] = target
        step["force"] = bool(getattr(args, "force", False))
    tier = (
        Tier.DESTRUCTIVE
        if cmd == "end"
        else (Tier.SAFE if cmd == "stop" else Tier.MUTATE)
    )
    plan = DryRunPlan(
        action=f"agent-bridge {cmd}",
        tier=tier,
        target=target,
        steps=(step,),
    )
    print(json.dumps(plan.to_dict(), indent=2, sort_keys=True))
    return True


def validate_send_key_flags(args: argparse.Namespace) -> str | None:
    raw_key = getattr(args, "idem_key", None)
    if raw_key is None:
        return None
    if not str(raw_key).strip():
        return "--key must be non-empty"
    existing = getattr(args, "idempotency_key", None)
    if existing is not None and str(existing).strip() != str(raw_key).strip():
        return "--key and --idempotency-key cannot specify different keys"
    return None


def effective_send_key(args: argparse.Namespace) -> str | None:
    raw_key = getattr(args, "idem_key", None)
    if raw_key is not None:
        return str(raw_key).strip()
    existing = getattr(args, "idempotency_key", None)
    return str(existing).strip() if existing else None


def run_converged_send(
    args: argparse.Namespace,
    legacy_send: Callable[[argparse.Namespace], None],
) -> None:
    raw_key = getattr(args, "idem_key", None)
    if raw_key is None:
        legacy_send(args)
        return
    if not convergence_enabled():
        print("[FAIL] --key on send is disabled by killswitch.", file=sys.stderr)
        sys.exit(2)
    key_err = validate_send_key_flags(args)
    if key_err is not None:
        print(f"[FAIL] {key_err}", file=sys.stderr)
        sys.exit(2)
    clean_key = str(raw_key).strip()
    from .session_targeting_cli import _resolve_prompt

    prompt = _resolve_prompt(args, required=True)
    args.prompt = prompt
    args.prompt_file = None
    args.idempotency_key = clean_key

    project = str(getattr(args, "project", None) or "")
    scope = f"send:{project}:{args.target}"
    fp = BridgeKeyLedger.fingerprint(
        {
            "project": project,
            "target": args.target,
            "prompt": prompt,
            "kind": getattr(args, "kind", "prompt"),
            "delivery": getattr(args, "delivery", "steer"),
            "queue": bool(getattr(args, "queue", False)),
            "force": bool(getattr(args, "force", False)),
            "expected_session_id": getattr(args, "expected_session_id", None),
            "expected_native_session_id": getattr(args, "expected_native_session_id", None),
        }
    )
    ledger = BridgeKeyLedger()
    try:
        token, replay = ledger.acquire_or_wait(scope, clean_key, fp)
    except (ValueError, RuntimeError) as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        sys.exit(2)
    if replay is not None:
        if getattr(args, "json", False):
            print(json.dumps(replay, indent=2, sort_keys=True))
        else:
            print(f"[replayed] Session {replay.get('target', args.target)} -- key {clean_key}")
        return

    import io

    buf = io.StringIO()
    ledger.mark_dispatched(scope, clean_key, token)
    try:
        with contextlib.redirect_stdout(buf):
            legacy_send(args)
    except SystemExit as exc:
        if exc.code in (0, None):
            pass
        elif exc.code == 2:
            ledger.release_not_attempted(scope, clean_key, token)
            raise
        else:
            ledger.mark_uncertain(scope, clean_key, token, f"send exited {exc.code}")
            raise
    except BaseException as exc:
        ledger.mark_uncertain(scope, clean_key, token, str(exc))
        raise

    raw_out = buf.getvalue()
    receipt: dict[str, Any] = {"target": args.target, "key": clean_key, "accepted": True}
    with contextlib.suppress(ValueError, TypeError):
        parsed = json.loads(raw_out)
        if isinstance(parsed, dict):
            receipt = dict(parsed)
    ledger.complete(scope, clean_key, token, receipt)
    if raw_out:
        sys.stdout.write(raw_out)


def record_created_session_artifact(session_id: str, *, target: str) -> None:
    if not convergence_enabled() or not session_id:
        return
    record_emergent_artifact("bridge-session", session_id, metadata={"target": target})


def cmd_feed(args: argparse.Namespace) -> None:
    """Stream structured turn/session events as NDJSON, JSON, or table (Drill 2)."""
    from . import __main__ as core
    from .client import BridgeClientError

    if not convergence_enabled():
        print("[FAIL] feed is disabled by killswitch.", file=sys.stderr)
        sys.exit(2)
    raw_fmt = getattr(args, "out_format", None)
    fmt: OutputFormat = (
        "json"
        if (raw_fmt == "json" or (raw_fmt is None and getattr(args, "json", False)))
        else ("table" if raw_fmt == "table" else "jsonl")
    )
    client = core._get_client()
    caller_id = core._caller_id_for(args)
    session_id = str(args.session_id)
    after = int(getattr(args, "after", 0) or 0)
    limit = getattr(args, "limit", None)
    end_id = (after + int(limit)) if isinstance(limit, int) and limit > 0 else None

    if getattr(args, "follow", False):
        emitted = 0
        for evt in client.stream_events(session_id, after=after, caller_id=caller_id):
            etype = str(evt.get("event") or "")
            if etype == "_heartbeat":
                continue
            row: dict[str, object] = {
                "id": evt.get("id"),
                "session_id": session_id,
                "event": etype,
                "data": evt.get("data", {}),
            }
            emit_records([row], fmt="jsonl")
            emitted += 1
            if isinstance(limit, int) and limit > 0 and emitted >= limit:
                break
            if etype in ("turn_complete", "error"):
                break
        return

    try:
        events = client.read_range(session_id, start=after + 1, end=end_id)
    except BridgeClientError as exc:
        print(f"[FAIL] {exc.detail}", file=sys.stderr)
        sys.exit(1)
    rows: list[dict[str, object]] = [
        {
            "id": e.get("id"),
            "session_id": session_id,
            "event": str(e.get("event") or e.get("type") or ""),
            "data": e.get("data", {}),
        }
        for e in events
        if isinstance(e, Mapping)
    ]
    emit_records(rows, fmt=fmt, columns=("id", "session_id", "event"))


def register_feed_command(sub: argparse._SubParsersAction[Any]) -> None:
    feed_p = sub.add_parser(
        "feed",
        help="Read or stream structured session turn events as NDJSON/JSON (Drill 2)",
    )
    feed_p.add_argument("session_id", help="Session ID")
    feed_p.add_argument(
        "--after",
        type=int,
        default=0,
        help="Read events strictly after event id AFTER (default: 0)",
    )
    feed_p.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum number of events to emit",
    )
    feed_p.add_argument(
        "--follow",
        action="store_true",
        default=False,
        help="Follow live SSE stream until turn_complete or --limit",
    )
    add_format_flag(feed_p, default=None)
    feed_p.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    feed_p.set_defaults(func=cmd_feed)
