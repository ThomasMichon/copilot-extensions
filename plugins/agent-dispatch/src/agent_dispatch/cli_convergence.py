"""Wave 4D CLI convergence for ``agent-dispatch`` onto ``agent-cli-core``.

Adds ``[DATA]`` ``--format {table,json,jsonl}`` streaming on task/event queries,
``[PROC]`` ``--dry-run`` plans across task mutations, scoped ``--key`` idempotency
with live-caller OS locks and coordinator ``lookup_dedup`` reconciliation,
``task <verb>`` noun-verb routing (including ``task bind --allocate`` for Drill 2),
``MIGRATION_MAP`` real-time ``[CLI-RELEARN]`` forwarding, and ``$CE_JOB_ID``
emergent-task artifact recording behind a single revertible KillSwitch GUID.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from agent_cli_core import (
    CE_PARENT_CLAIM_REF,
    DryRunPlan,
    OutputFormat,
    Tier,
    emit_records,
    format_relearn_card,
    record_emergent_artifact,
)
from agent_killswitch import tripped

AGENT_DISPATCH_CONVERGENCE_GUID = "3f7a1c84-5e29-4b10-9d63-8a4e2f7c1b50"

MIGRATION_MAP: dict[str, str] = {
    "enqueue": "create",
    "task-create": "create",
    "task-list": "list",
    "task-show": "show",
    "task-events": "events",
    "task-claim": "claim",
    "task-complete": "complete",
    "task-yield": "yield",
    "task-release": "release",
    "task-abandon": "abandon",
}

_TASK_NOUN_VERBS: frozenset[str] = frozenset(
    {
        "create",
        "propose",
        "list",
        "inbox",
        "find",
        "sweep",
        "show",
        "events",
        "claim",
        "bind",
        "start",
        "suspend",
        "resume",
        "complete",
        "yield",
        "release",
        "abandon",
    }
)

_GLOBAL_VALUE_FLAGS: frozenset[str] = frozenset({"--url", "--token", "--control-token"})

DATA_EXAMPLES: tuple[str, ...] = (
    "list --repo <repo> --format jsonl",
    "events <task-id> --format jsonl",
    "show <task-id> --format json",
)

PROC_EXAMPLES: tuple[str, ...] = (
    "create <title> --prompt <p> [--dry-run] [--key <k>]",
    "bind <task-id> [--allocate] [--dry-run]",
    "claim [<task-id>] [--dry-run]",
    "complete <task-id> [--dry-run]",
)

_DRY_RUN_COMMANDS: frozenset[str] = frozenset(
    {"create", "propose", "claim", "bind", "complete", "yield", "release", "abandon"}
)

ReconcileResult = tuple[
    Literal["applied", "not_applied", "uncertain"],
    dict[str, Any] | str | None,
]

_LOCK_MUTEX = threading.Lock()
_ACTIVE_KEYS: set[str] = set()
_HELD_MUTEX = threading.Lock()
_HELD_LOCKS: dict[str, _ActiveKeyLock] = {}


def convergence_enabled() -> bool:
    """Return True unless ``agent-dispatch`` subsystem or Wave 4D GUID is tripped."""
    return not (tripped("agent-dispatch") or tripped(AGENT_DISPATCH_CONVERGENCE_GUID))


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


class _ActiveKeyLock:
    """OS-backed exclusive file lock + in-process guard for live keyed mutations."""

    def __init__(self, lock_id: str, path: Path, fd: int | None) -> None:
        self._lock_id = lock_id
        self._path = path
        self._fd = fd

    @classmethod
    def acquire(cls, lock_id: str, path: Path) -> _ActiveKeyLock:
        with _LOCK_MUTEX:
            if lock_id in _ACTIVE_KEYS:
                raise BlockingIOError("key lock held in current process")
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


def _default_idem_db_path() -> Path:
    durable = os.environ.get("COPILOT_EXTENSIONS_DURABLE_HOME", "").strip()
    if durable:
        return Path(durable) / "agent-dispatch" / "cli-idempotency.sqlite3"
    agent_home = os.environ.get("AGENT_HOME", "").strip()
    if agent_home:
        return Path(agent_home) / ".agent-dispatch" / "cli-idempotency.sqlite3"
    return Path.home() / ".copilot-extensions" / "agent-dispatch" / "cli-idempotency.sqlite3"


class DispatchKeyLedger:
    """Scoped SQLite-WAL idempotency store for ``agent-dispatch create --key``."""

    def __init__(self, db_path: Path | None = None) -> None:
        self._db_path = db_path or _default_idem_db_path()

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
            "CREATE TABLE IF NOT EXISTS dispatch_key_receipts ("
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
                "SELECT payload_sha256, state, response_json FROM dispatch_key_receipts "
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
        if not isinstance(parsed, dict):
            return None
        return {**parsed, "created": False, "replayed": True}

    def acquire_or_wait(
        self,
        scope: str,
        idem_key: str,
        fp: str,
        *,
        wait_timeout: float = 30.0,
        reconcile_fn: Callable[[], ReconcileResult] | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        clean_key = idem_key.strip()
        lock_id, lock_file = self._lock_path(scope, clean_key)
        deadline = time.monotonic() + wait_timeout
        while True:
            cached = self.lookup(scope, clean_key, fp)
            if cached is not None:
                return "", cached
            try:
                active_lock = _ActiveKeyLock.acquire(lock_id, lock_file)
            except OSError:
                if time.monotonic() >= deadline:
                    raise RuntimeError(
                        f"concurrent mutation with --key {clean_key!r} is still in progress"
                    ) from None
                time.sleep(0.05)
                continue

            needs_reconcile = False
            try:
                now = time.time()
                with contextlib.closing(self._connect()) as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        row = conn.execute(
                            "SELECT payload_sha256, state, response_json "
                            "FROM dispatch_key_receipts WHERE scope = ? AND idem_key = ?",
                            (scope, clean_key),
                        ).fetchone()
                        if row is None:
                            token = uuid.uuid4().hex
                            conn.execute(
                                "INSERT INTO dispatch_key_receipts "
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
                                return "", {**parsed, "created": False, "replayed": True}
                        if state == "reserved":
                            token = uuid.uuid4().hex
                            conn.execute(
                                "UPDATE dispatch_key_receipts "
                                "SET owner_token = ?, recorded_at = ? "
                                "WHERE scope = ? AND idem_key = ? AND state = 'reserved'",
                                (token, now, scope, clean_key),
                            )
                            conn.execute("COMMIT")
                            with _HELD_MUTEX:
                                _HELD_LOCKS[token] = active_lock
                            return token, None
                        conn.execute("COMMIT")
                        needs_reconcile = True
                    except Exception:
                        with contextlib.suppress(sqlite3.Error):
                            conn.execute("ROLLBACK")
                        raise

                if needs_reconcile:
                    outcome: ReconcileResult = (
                        reconcile_fn()
                        if reconcile_fn is not None
                        else ("uncertain", "previous --key outcome is unconfirmed")
                    )
                    kind, info = outcome
                    if kind == "applied" and isinstance(info, dict):
                        serialized = json.dumps(info, sort_keys=True)
                        with contextlib.closing(self._connect()) as conn:
                            conn.execute("BEGIN IMMEDIATE")
                            conn.execute(
                                "UPDATE dispatch_key_receipts "
                                "SET state = 'completed', owner_token = '', "
                                "response_json = ?, recorded_at = ? "
                                "WHERE scope = ? AND idem_key = ?",
                                (serialized, time.time(), scope, clean_key),
                            )
                            conn.execute("COMMIT")
                        active_lock.release()
                        return "", {**info, "created": False, "replayed": True}
                    if kind == "not_applied":
                        token = uuid.uuid4().hex
                        with contextlib.closing(self._connect()) as conn:
                            conn.execute("BEGIN IMMEDIATE")
                            conn.execute(
                                "UPDATE dispatch_key_receipts "
                                "SET state = 'reserved', owner_token = ?, "
                                "response_json = '{}', recorded_at = ? "
                                "WHERE scope = ? AND idem_key = ?",
                                (token, time.time(), scope, clean_key),
                            )
                            conn.execute("COMMIT")
                        with _HELD_MUTEX:
                            _HELD_LOCKS[token] = active_lock
                        return token, None
                    active_lock.release()
                    raise RuntimeError(
                        str(info)
                        if isinstance(info, str) and info
                        else f"previous --key {clean_key!r} attempt left an unconfirmed outcome"
                    )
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
                "UPDATE dispatch_key_receipts SET state = 'dispatched', recorded_at = ? "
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
                cur = conn.execute(
                    "UPDATE dispatch_key_receipts "
                    "SET state = 'completed', owner_token = '', response_json = ?, "
                    "recorded_at = ? WHERE scope = ? AND idem_key = ? AND owner_token = ?",
                    (serialized, time.time(), scope, idem_key.strip(), token),
                )
                if cur.rowcount != 1:
                    conn.execute("ROLLBACK")
                    raise RuntimeError("dispatch idempotency reservation token is no longer valid")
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
                    "UPDATE dispatch_key_receipts "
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
                    "DELETE FROM dispatch_key_receipts "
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
    """Rewrite ``MIGRATION_MAP`` aliases (with ``[CLI-RELEARN]``) and ``task <verb>`` nouns."""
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
    if verb == "task" and (idx + 1) < len(tokens) and tokens[idx + 1] in _TASK_NOUN_VERBS:
        return [*tokens[:idx], tokens[idx + 1], *tokens[idx + 2 :]]
    canonical = MIGRATION_MAP.get(verb)
    if canonical is None:
        return tokens
    card, _ = format_relearn_card(
        "agent-dispatch",
        verb,
        known_verbs=tuple(sorted(_TASK_NOUN_VERBS)),
        migration_map={k: (v,) for k, v in MIGRATION_MAP.items()},
        data_examples=DATA_EXAMPLES,
        proc_examples=PROC_EXAMPLES,
    )
    print(card, file=sys.stderr)
    updated = list(tokens)
    updated[idx] = canonical
    return updated


def add_format_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--format",
        dest="out_format",
        choices=("table", "json", "jsonl"),
        default=None,
        help="[DATA] output format: json (default), jsonl (NDJSON), or table",
    )


def add_dry_run_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="[PROC] preview the mutation plan as JSON without modifying coordinator state",
    )


def emit_formatted(
    payload: Any,
    *,
    raw_fmt: str | None,
    default_emit: Callable[[Any], int],
    columns: Sequence[str] | None = None,
) -> int:
    if raw_fmt is None:
        return default_emit(payload)
    if not convergence_enabled():
        print("agent-dispatch: --format is disabled by killswitch", file=sys.stderr)
        return 2
    if raw_fmt == "json":
        return default_emit(payload)
    fmt: OutputFormat = "jsonl" if raw_fmt == "jsonl" else "table"
    rows: list[Mapping[str, object]]
    if isinstance(payload, list):
        rows = [r for r in payload if isinstance(r, Mapping)]
    elif isinstance(payload, Mapping):
        rows = [payload]
    else:
        rows = [{"value": payload}]
    emit_records(rows, fmt=fmt, columns=columns)
    return 0


def maybe_handle_dry_run(args: argparse.Namespace, core: Any) -> int | None:
    if not bool(getattr(args, "dry_run", False)):
        return None
    cmd = str(getattr(args, "command", "") or "")
    if cmd not in _DRY_RUN_COMMANDS:
        return None
    if not convergence_enabled():
        print(
            f"agent-dispatch {cmd}: --dry-run is disabled by killswitch; "
            "refusing to execute a real mutation",
            file=sys.stderr,
        )
        return 2
    if cmd == "propose" and (getattr(args, "claim", False) or getattr(args, "spawn", False)):
        print(
            "agent-dispatch propose: a proposed draft is not claimed or spawned",
            file=sys.stderr,
        )
        return 2
    if cmd == "create" and (
        getattr(args, "execution_mode", "legacy") == "coordination"
        and getattr(args, "spawn", False)
    ):
        print("agent-dispatch create: coordination tasks cannot use --spawn", file=sys.stderr)
        return 2
    if cmd == "abandon" and not (
        getattr(args, "permit", False) or getattr(args, "duplicate_of", None)
    ):
        print(
            "agent-dispatch abandon: requires --permit or --duplicate-of",
            file=sys.stderr,
        )
        return 2
    step: dict[str, object] = {"step": f"dispatch-{cmd}"}
    target = cmd
    if cmd in ("create", "propose"):
        repo = core._scope_repo(args)
        if not repo:
            print(core._REPO_UNRESOLVED, file=sys.stderr)
            return 2
        idem_err = _validate_create_key_flags(args)
        if idem_err is not None:
            print(idem_err, file=sys.stderr)
            return 2
        target = str(repo)
        step["repo"] = str(repo)
        step["title"] = str(getattr(args, "title", "") or "")
        step["proposed"] = True if cmd == "propose" else bool(getattr(args, "proposed", False))
        raw_key = str(getattr(args, "idem_key", None) or getattr(args, "dedup_key", None) or "")
        if raw_key.strip():
            step["key"] = raw_key.strip()
    elif cmd == "claim":
        if not getattr(args, "all_repos", False):
            repo = core._scope_repo(args)
            if not repo:
                print(core._REPO_UNRESOLVED, file=sys.stderr)
                return 2
            step["repo"] = str(repo)
        tid = getattr(args, "task_id", None) or getattr(args, "task", None)
        target = str(tid or step.get("repo") or "any-eligible")
        if tid:
            step["task_id"] = str(tid)
    else:
        tid = str(getattr(args, "task_id", "") or "")
        target = tid
        step["task_id"] = tid
        if cmd == "bind":
            step["allocate"] = bool(getattr(args, "allocate", False))
    tier = Tier.DESTRUCTIVE if cmd == "abandon" else Tier.MUTATE
    plan = DryRunPlan(
        action=f"agent-dispatch {cmd}",
        tier=tier,
        target=target,
        steps=(step,),
    )
    print(json.dumps(plan.to_dict(), indent=2, sort_keys=True))
    return 0


def _validate_create_key_flags(args: argparse.Namespace) -> str | None:
    raw_idem = getattr(args, "idem_key", None)
    if raw_idem is None:
        return None
    if not str(raw_idem).strip():
        return "agent-dispatch create: --key must be non-empty"
    dedup = getattr(args, "dedup_key", None)
    if dedup is not None and str(dedup).strip() != str(raw_idem).strip():
        return "agent-dispatch create: --key and --dedup-key cannot specify different keys"
    return None


def _matches_existing_task(existing: Mapping[str, Any], args: argparse.Namespace) -> bool:
    if str(existing.get("title") or "") != str(args.title or ""):
        return False
    if str(existing.get("prompt") or "") != str(args.prompt or ""):
        return False
    if str(existing.get("category") or "work") != str(getattr(args, "category", "work")):
        return False
    for attr in ("target_machine", "target_worktree", "target_repo", "exclusive_key", "goal"):
        req_val = getattr(args, attr, None)
        ex_val = existing.get(attr)
        if (req_val or None) != (ex_val or None):
            return False
    return True


def run_keyed_or_tracked_create(
    args: argparse.Namespace,
    core: Any,
    legacy_create: Callable[[argparse.Namespace], int],
) -> int:
    raw_idem = getattr(args, "idem_key", None)
    if raw_idem is None:
        return legacy_create(args)
    if not convergence_enabled():
        print("agent-dispatch create: --key is disabled by killswitch", file=sys.stderr)
        return 2
    key_err = _validate_create_key_flags(args)
    if key_err is not None:
        print(key_err, file=sys.stderr)
        return 2
    clean_key = str(raw_idem).strip()
    repo = core._scope_repo(args)
    if not repo:
        print(core._REPO_UNRESOLVED, file=sys.stderr)
        return 2
    if getattr(args, "payload_file", None):
        args.payload_inline = core._read_payload_file(args.payload_file)
        args.payload_file = None
    args.dedup_key = clean_key

    coord_hint = str(getattr(args, "url", None) or os.environ.get("AGENT_DISPATCH_URL", "local"))
    scope = f"create:{coord_hint}:{repo}"
    fp = DispatchKeyLedger.fingerprint(
        {
            "repo": repo,
            "title": args.title,
            "prompt": args.prompt,
            "payload_inline": args.payload_inline,
            "payload_ref": args.payload_ref,
            "proposed": bool(args.proposed),
            "category": getattr(args, "category", "work"),
            "execution_mode": getattr(args, "execution_mode", "legacy"),
            "requires": list(args.require or []),
            "excludes": list(args.exclude or []),
            "affinity": list(args.affinity or []),
            "labels": list(args.label or []),
            "criteria_json": getattr(args, "criteria_json", None),
            "target_machine": args.target_machine,
            "target_worktree": args.target_worktree,
            "target_repo": args.target_repo,
            "exclusive_key": args.exclusive_key,
            "goal": args.goal,
            "done_criteria": args.done_criteria,
            "claim": bool(getattr(args, "claim", False)),
        }
    )
    ledger = DispatchKeyLedger()

    def _reconcile_coord() -> ReconcileResult:
        with contextlib.suppress(Exception):
            with core._client(args) as client:
                rows = client.lookup_dedup(clean_key, repo=repo)
                if rows:
                    found = rows[0]
                    if not _matches_existing_task(found, args):
                        return (
                            "uncertain",
                            f"idempotency --key {clean_key!r} conflicts with existing live task",
                        )
                    return ("applied", dict(core._enrich(found)))
                return ("not_applied", None)
        return ("uncertain", f"could not reconcile --key {clean_key!r} with coordinator")

    try:
        token, replay = ledger.acquire_or_wait(scope, clean_key, fp, reconcile_fn=_reconcile_coord)
    except (ValueError, RuntimeError) as exc:
        print(f"agent-dispatch create: {exc}", file=sys.stderr)
        return 2
    if replay is not None:
        return int(core._emit(replay))

    with contextlib.suppress(Exception):
        with core._client(args) as client:
            existing_rows = client.lookup_dedup(clean_key, repo=repo)
            if existing_rows:
                found = existing_rows[0]
                if not _matches_existing_task(found, args):
                    ledger.release_not_attempted(scope, clean_key, token)
                    print(
                        f"agent-dispatch create: idempotency --key {clean_key!r} was already "
                        "used with different parameters",
                        file=sys.stderr,
                    )
                    return 2
                enriched_existing = dict(core._enrich(found))
                ledger.complete(scope, clean_key, token, enriched_existing)
                return int(
                    core._emit({**enriched_existing, "created": False, "replayed": True})
                )

    import io

    buf = io.StringIO()
    ledger.mark_dispatched(scope, clean_key, token)
    try:
        with contextlib.redirect_stdout(buf):
            rc = legacy_create(args)
    except BaseException as exc:
        ledger.mark_uncertain(scope, clean_key, token, str(exc))
        raise
    raw_out = buf.getvalue()
    if rc != 0:
        ledger.mark_uncertain(scope, clean_key, token, f"create exited {rc}")
        if raw_out:
            sys.stdout.write(raw_out)
        return rc
    parsed_out = json.loads(raw_out)
    if isinstance(parsed_out, dict):
        record_created_task_artifact(str(repo), parsed_out)
        stored = {**parsed_out, "created": True, "replayed": False}
        ledger.complete(scope, clean_key, token, parsed_out)
        return int(core._emit(stored))
    ledger.release_not_attempted(scope, clean_key, token)
    sys.stdout.write(raw_out)
    return 0


def record_created_task_artifact(repo: str, task: Mapping[str, Any]) -> None:
    if not convergence_enabled():
        return
    tid = str(task.get("id") or "").strip()
    if not tid:
        return
    record_emergent_artifact(
        "dispatch-task",
        f"{repo}:{tid}" if repo else tid,
        metadata={"task_id": tid, "repo": repo, "title": str(task.get("title") or "")},
    )


def _run_claims_subprocess(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        argv,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=30.0,
    )


def _journal_parent_claim(
    parent_ref: str,
    *,
    kind: str,
    ref: str,
    note: str,
    worktrees_cmd: str | None = None,
) -> tuple[bool, str | None]:
    parts = parent_ref.split("/", 2)
    parent_wt = parts[2] if len(parts) == 3 else parent_ref.strip()
    if not parent_wt:
        return False, "empty CE_PARENT_CLAIM_REF worktree id"
    exe = worktrees_cmd or shutil.which("agent-worktrees")
    if not exe:
        return False, "agent-worktrees command not found on PATH"
    argv = [exe, "claims", "add", kind, ref, "--worktree", parent_wt, "--note", note, "--json"]
    proc = _run_claims_subprocess(argv)
    if proc.returncode != 0:
        return False, (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
    return True, None


def cmd_bind(args: argparse.Namespace) -> int:
    """Bind a queued/claimed task to a worker/worktree and record outbound parent claims."""
    from .loop_commands import _resolve_cli_module
    from .queue_common import worker_id_for

    core = _resolve_cli_module()
    if not convergence_enabled():
        print("agent-dispatch bind: disabled by killswitch", file=sys.stderr)
        return 2
    machine, worktree = core._identity(args)
    worker_id = getattr(args, "worker_id", None) or (
        worker_id_for(machine, worktree) if (machine and worktree) else None
    )
    if not worker_id:
        print(
            "agent-dispatch bind: could not resolve worker identity; pass --worker or "
            "--machine/--worktree",
            file=sys.stderr,
        )
        return 2
    resolved_repo = core._scope_repo(args) or None
    with core._client(args) as client:
        current = client.get(args.task_id)
        if current.get("status") == "queued":
            bound_task = client.claim(
                worker_id,
                task_id=args.task_id,
                machine=machine,
                worktree=worktree,
                repo=resolved_repo or current.get("repo"),
            )
            if bound_task is None:
                print(
                    f"agent-dispatch bind: task {args.task_id} was not eligible to bind",
                    file=sys.stderr,
                )
                return 1
        elif current.get("owner") == worker_id:
            bound_task = current
        else:
            print(
                f"agent-dispatch bind: task {args.task_id} is in status "
                f"{current.get('status')!r} (owner={current.get('owner')!r})",
                file=sys.stderr,
            )
            return 1

    allocate = bool(getattr(args, "allocate", False))
    claim_ref = getattr(args, "bridge_ref", None) or f"dispatch-task:{args.task_id}"
    claim_kind = "bridge" if getattr(args, "bridge_ref", None) else "pr"
    parent_ref = os.environ.get(CE_PARENT_CLAIM_REF, "").strip()
    claim_recorded = False
    claim_warning: str | None = None
    if allocate:
        record_emergent_artifact(
            "dispatch-task",
            str(args.task_id),
            metadata={"owner": worker_id, "bridge_ref": getattr(args, "bridge_ref", None)},
        )
        if parent_ref:
            claim_recorded, claim_warning = _journal_parent_claim(
                parent_ref,
                kind=claim_kind,
                ref=claim_ref,
                note=f"task:{args.task_id}",
                worktrees_cmd=getattr(args, "worktrees_command", None),
            )
    result: dict[str, Any] = {
        **dict(core._enrich(bound_task)),
        "bound": True,
        "allocated": allocate,
        "parent_claim_ref": parent_ref or None,
        "claim_recorded": claim_recorded,
    }
    if claim_warning:
        result["claim_warning"] = claim_warning
    return emit_formatted(
        result,
        raw_fmt=getattr(args, "out_format", None),
        default_emit=core._emit,
    )


def register_bind_command(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = sub.add_parser(
        "bind",
        help="atomically bind a task to a worker/worktree and (with --allocate) "
        "record outbound claims under CE_PARENT_CLAIM_REF",
    )
    p.add_argument("task_id")
    p.add_argument("--allocate", action="store_true", help="allocate/record outbound claim")
    p.add_argument("--worker", dest="worker_id", help="explicit worker id")
    p.add_argument("--machine", help="override machine identity")
    p.add_argument("--worktree", help="override worktree identity")
    p.add_argument("--repo", help="repository lane")
    p.add_argument("--bridge-ref", help="optional allocated bridge:// session URI to claim")
    p.add_argument("--worktrees-command", default=None, help=argparse.SUPPRESS)
    add_dry_run_flag(p)
    add_format_flag(p)
    p.set_defaults(func=cmd_bind)


def augment_lifecycle_and_events_parsers(
    sub: argparse._SubParsersAction[argparse.ArgumentParser],
    *,
    core: Any,
) -> None:
    """Attach ``--dry-run`` to lifecycle verbs and ``--format`` to ``events``."""
    for verb in ("claim", "release", "yield", "complete", "abandon"):
        target_p = sub.choices.get(verb)
        if target_p is not None:
            add_dry_run_flag(target_p)
    events_p = sub.choices.get("events")
    if events_p is not None:
        add_format_flag(events_p)

        def _cmd_events_converged(args: argparse.Namespace) -> int:
            with core._client(args) as client:
                rows = client.events(args.task_id)
            return emit_formatted(
                rows,
                raw_fmt=getattr(args, "out_format", None),
                default_emit=core._emit,
                columns=("id", "task_id", "type"),
            )

        events_p.set_defaults(func=_cmd_events_converged)
