#!/usr/bin/env python3
"""agent-worktrees disposition nudge -- a Copilot CLI ``postToolUse`` command hook.

Keeps the Worktree Picker's disposition (summary / title / follow-up) honest on a
long run. The static ``sessionStart`` conduct is delivered exactly ONCE, so on a
lengthy session the summary/title silently go stale -- only the agent knows the
focus moved. This hook fires after each successful write/shell tool call (the
``hooks.json`` matcher skips read-only tools), maintains a tiny per-worktree
drift counter + timer sidecar, and injects a lean reminder to run
``agent-worktrees status --summary`` (and ``--title`` when the focus changed) once
the agent has drifted far enough from its last disposition write.

Wiring: agent-worktrees' ``hooks.json`` declares a ``postToolUse`` command hook
that runs this script (deployed to ``~/.agent-worktrees/bin/``). The hook payload
arrives as JSON on **stdin**; a due nudge is written as JSON to **stdout**:

    {"additionalContext": "<reminder>"}

Anything else (empty output) is a no-op -- the tool result passes through
unchanged.

**Reactive, never a scheduler.** ``postToolUse`` fires only while the agent is
actively using tools -- never on a clock and never when idle. That is exactly
when a re-nudge is useful, so it is a good fit; it just cannot wake an idle
session (no hook can).

**Fail-open + advisory.** A nudge is never a blocker. This wraps everything and,
on ANY error, emits nothing and exits 0.

Reset semantics (``on_status_write_or_finalize``): the counter/timer reset when
the agent writes ANY disposition -- ``agent-worktrees status
--summary/--title/--follow-up/--resolved`` stamps ``status_note_at``, which this
hook watches -- and when the worktree is finalized (``finalize`` removes the
sidecar).

Thresholds (defaults; env-overridable): nudge when the drift since the last
disposition write reaches **>= AGENT_WORKTREES_NUDGE_CALLS** (25) write/shell
tool calls OR **>= AGENT_WORKTREES_NUDGE_MINUTES** (20) minutes, checked at the
next write/shell call. After a nudge the window resets, so the next one needs
another full threshold (no per-call spam).

Kill switch: ``AGENT_WORKTREES_NUDGE=off`` (or ``0``/``false``/``no``).

**Agenda nudge.** When the effective ``agendas.default`` preference is
``expected`` and this worktree has no detected agenda lane, a second, separately
throttled reminder suggests adopting one via the ``driving-effort-agendas``
skill. It shares the same lock and the same call/minute thresholds, but keeps
its own window sidecar (a disposition write does not reset it). The policy is
never resolved here: the owner (the sessionStart session-context path, running
in the selected runtime) publishes a tiny record,
``<runtime>/nudge-state/<worktree>.agenda-policy.json`` =
``{"version": 1, "policy": "off"|"expected", "written_at": <epoch>}``, on every
session start/resume and every ``agent-worktrees status`` write (which the
disposition nudge above prompts), so a running session sees a changed setting
at its next disposition write. This hook (and the Windows prepared PowerShell path)
reads only that record and the local lane evidence on a due tick -- stdlib-only,
no config loader, no git -- so it works under a bare fallback interpreter and
cannot stall the resident. A missing/unreadable record or policy ``off`` is
silent. Adoption is never automatic. Kill switch:
``AGENT_WORKTREES_AGENDA_NUDGE=off``.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

_DEFAULT_CALLS = 25
_DEFAULT_MINUTES = 20

# Worktrees that are done/finalized should not be nudged (their disposition is
# sealed). Mirrors the tracking record ``state``/``status`` vocabulary.
_TERMINAL_STATES = frozenset({"completed", "finalized", "removed", "pruned"})

_OFF_VALUES = frozenset({"0", "off", "false", "no"})
_UNSET = object()


def _truthy_off(val: str | None) -> bool:
    return (val or "").strip().lower() in _OFF_VALUES


def _int_env(env: Mapping[str, str], name: str, default: int) -> int:
    try:
        v = int(str(env.get(name, "")).strip())
        return v if v > 0 else default
    except (TypeError, ValueError):
        return default


def _is_new_footprint(home: Path, env: Mapping[str, str] | None = None) -> bool:
    """Return True when ``install-footprint`` selects ``new`` (non-reparse, bounded)."""
    if (env if env is not None else os.environ).get("AGENT_RT_FOLLOW") == "0":
        return False
    selector = home / ".copilot-extensions" / "install-footprint"
    try:
        info = selector.lstat()
        reparse_tag: int = int(getattr(info, "st_reparse_tag", 0))
        file_attrs: int = int(getattr(info, "st_file_attributes", 0))
        if (
            not os.path.isfile(selector)
            or os.path.islink(selector)
            or reparse_tag
            or (file_attrs & 0x400)
            or info.st_size > 64
        ):
            return False
        raw = selector.read_bytes()
        return raw in (b"new", b"new\n", b"new\r\n")
    except OSError:
        return False


_BINDING_MAX_BYTES = 16384
_SAFE_SESSION_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_INDEX_SCHEMA_VERSION = "1"


def _repos_index_path(home: Path) -> Path:
    return (
        home / ".copilot-extensions" / "apps" / "agent-worktrees"
        / "nudge-state" / ".repos-worktrees-index.sqlite3"
    )


def _dir_mtime_ns(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


def _scan_project_worktrees(wt_dir: Path) -> list[str] | None:
    """Return worktree YAML stems in ``wt_dir``, or ``None`` on transient OSError."""
    names: list[str] = []
    try:
        for entry in wt_dir.iterdir():
            if entry.name.endswith(".yaml") and entry.is_file():
                stem = entry.name[:-5]
                if stem:
                    names.append(stem)
    except OSError:
        return None
    return names


def _open_repos_index(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=0.1)
    conn.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS projects "
        "(name TEXT PRIMARY KEY, wt_mtime_ns INTEGER NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS worktrees "
        "(wt_id TEXT NOT NULL, project TEXT NOT NULL, PRIMARY KEY (wt_id, project))"
    )
    return conn


def _query_repos_worktree_index(
    home: Path, repos_dir: Path, names: list[str],
) -> dict[str, list[str]]:
    """Return ``wt_id -> [project, ...]`` for ``names`` via an mtime-validated SQLite index.

    Scales past any fixed JSON size ceiling, refreshes only repositories whose
    ``worktrees/`` mtime changed, and never caches failed scans as empty.
    """
    repos_mtime_ns = _dir_mtime_ns(repos_dir)
    if repos_mtime_ns == 0 or not names:
        return {}
    # Persist/open only when the follow lease admits writes (never while fenced).
    if _follow(home, home / ".copilot-extensions" / "apps" / "agent-worktrees") is None:
        return {}
    db_path = _repos_index_path(home)
    conn: sqlite3.Connection | None = None
    try:
        conn = _open_repos_index(db_path)
        meta = dict(conn.execute("SELECT k, v FROM meta").fetchall())
        if (
            meta.get("schema_version") == _INDEX_SCHEMA_VERSION
            and meta.get("repos_mtime_ns") == str(repos_mtime_ns)
        ):
            wt_mtimes: dict[str, int] = {
                str(name): int(mtime)
                for name, mtime in conn.execute("SELECT name, wt_mtime_ns FROM projects").fetchall()
            }
            projects = sorted(wt_mtimes)
            removed: set[str] = set()
            roster_changed = False
        else:
            roster_changed = True
            existing = {
                str(name): int(mtime)
                for name, mtime in conn.execute("SELECT name, wt_mtime_ns FROM projects").fetchall()
            }
            projects = []
            try:
                for entry in repos_dir.iterdir():
                    if entry.is_dir():
                        projects.append(entry.name)
            except OSError:
                return {}
            projects.sort()
            removed = set(existing) - set(projects)
            wt_mtimes = {proj: existing.get(proj, -1) for proj in projects}
        # Scan all changed worktrees/ directories lock-free BEFORE acquiring SQLite's write lock.
        scanned: list[tuple[str, int, list[str] | None]] = []
        for proj in projects:
            cur_mtime = _dir_mtime_ns(repos_dir / proj / "worktrees")
            if wt_mtimes.get(proj, -1) != cur_mtime:
                stems = [] if cur_mtime == 0 else _scan_project_worktrees(repos_dir / proj / "worktrees")
                scanned.append((proj, cur_mtime, stems))
        if scanned or roster_changed:
            with conn:
                if roster_changed:
                    for proj in removed:
                        conn.execute("DELETE FROM worktrees WHERE project = ?", (proj,))
                        conn.execute("DELETE FROM projects WHERE name = ?", (proj,))
                    for proj in projects:
                        conn.execute(
                            "INSERT OR IGNORE INTO projects (name, wt_mtime_ns) VALUES (?, ?)",
                            (proj, wt_mtimes[proj]),
                        )
                    conn.execute(
                        "INSERT OR REPLACE INTO meta (k, v) VALUES ('schema_version', ?)",
                        (_INDEX_SCHEMA_VERSION,),
                    )
                    conn.execute(
                        "INSERT OR REPLACE INTO meta (k, v) VALUES ('repos_mtime_ns', ?)",
                        (str(repos_mtime_ns),),
                    )
                for proj, cur_mtime, stems in scanned:
                    if cur_mtime == 0:
                        conn.execute("DELETE FROM worktrees WHERE project = ?", (proj,))
                        conn.execute(
                            "INSERT OR REPLACE INTO projects (name, wt_mtime_ns) VALUES (?, 0)",
                            (proj,),
                        )
                        continue
                    if stems is None:
                        # Transient scan failure: keep project dirty (-1) so the next call retries.
                        conn.execute(
                            "INSERT OR REPLACE INTO projects (name, wt_mtime_ns) VALUES (?, -1)",
                            (proj,),
                        )
                        continue
                    conn.execute("DELETE FROM worktrees WHERE project = ?", (proj,))
                    if stems:
                        conn.executemany(
                            "INSERT OR IGNORE INTO worktrees (wt_id, project) VALUES (?, ?)",
                            [(stem, proj) for stem in stems],
                        )
                    conn.execute(
                        "INSERT OR REPLACE INTO projects (name, wt_mtime_ns) VALUES (?, ?)",
                        (proj, cur_mtime),
                    )
        unique_names = list(dict.fromkeys(names))
        placeholders = ",".join("?" for _ in unique_names)
        rows = conn.execute(
            f"SELECT wt_id, project FROM worktrees WHERE wt_id IN ({placeholders}) ORDER BY project",
            unique_names,
        ).fetchall()
        result: dict[str, list[str]] = {}
        for wt_id, proj in rows:
            result.setdefault(str(wt_id), []).append(str(proj))
        return result
    except (OSError, sqlite3.Error):
        # Fallback without poisoning persistent state if SQLite is temporarily locked/corrupt.
        result = {}
        target_set = set(names)
        try:
            for entry in repos_dir.iterdir():
                if not entry.is_dir():
                    continue
                stems = _scan_project_worktrees(entry / "worktrees")
                if stems is None:
                    continue
                for stem in stems:
                    if stem in target_set:
                        result.setdefault(stem, []).append(entry.name)
        except OSError:
            pass
        return result
    finally:
        if conn is not None:
            conn.close()


def _session_bound_tracking_yaml(
    payload: Mapping[str, Any], cwd: str, home: Path, *, state_home: Path | None = None,
) -> tuple[str, Path] | None:
    """Resolve tracking YAML in O(1) from the session's published worktree binding."""
    session_id = str(payload.get("sessionId") or "").strip()
    if not session_id or not _SAFE_SESSION_RE.match(session_id):
        return None
    binding_path = home / ".copilot" / "session-state" / session_id / "worktree-binding.json"
    try:
        with binding_path.open("rb") as stream:
            raw = stream.read(_BINDING_MAX_BYTES + 1)
        if len(raw) > _BINDING_MAX_BYTES:
            return None
        binding = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(binding, dict) or binding.get("sessionId") != session_id:
        return None
    wt_id = binding.get("worktreeId")
    locator = binding.get("hookFacts")
    if (
        not isinstance(wt_id, str) or not wt_id
        or not isinstance(locator, dict) or locator.get("version") != 1
    ):
        return None
    proj_root = locator.get("projectRoot")
    workspace = locator.get("workspace")
    if not isinstance(proj_root, str) or not proj_root or not isinstance(workspace, str) or not workspace:
        return None
    try:
        p = Path(cwd).resolve()
        ws = Path(workspace).resolve()
        p.relative_to(ws)
    except (OSError, ValueError):
        return None
    yml = Path(proj_root) / "worktrees" / f"{wt_id}.yaml"
    if not yml.is_file():
        return None
    followed = _follow(state_home if state_home is not None else home, yml, project=True)
    return (wt_id, followed) if followed is not None and followed.is_file() else None


def _find_tracking_yaml(cwd: str, home: Path) -> tuple[str, Path] | None:
    """Resolve ``(worktree_id, tracking_yaml)`` for the worktree owning *cwd*.

    Tracking records live per-project at ``~/.copilot-extensions/repos/<project>/worktrees/<id>.yaml``
    (new application footprint) or ``~/.<project>/worktrees/<id>.yaml`` (legacy), so
    we match an ancestor directory name of *cwd* (the worktree root basename IS
    the id) against such a file across every project root. Returns None when
    *cwd* is not inside a tracked worktree (e.g. an anchor / base-repo checkout)."""
    try:
        p = Path(cwd).resolve()
    except Exception:
        return None
    ancestors = (p, *p.parents)
    if _is_new_footprint(home):
        repos_dir = home / ".copilot-extensions" / "repos"
        if repos_dir.is_dir():
            # O(1) fast path when cwd itself is the root of `<project>.worktrees/<id>`.
            if p.name and p.parent.name.endswith(".worktrees"):
                direct_proj = p.parent.name[: -len(".worktrees")]
                if direct_proj:
                    direct = repos_dir / direct_proj / "worktrees" / f"{p.name}.yaml"
                    if direct.is_file():
                        followed = _follow(home, direct, project=True)
                        if followed is not None and followed.is_file():
                            return (p.name, followed)
            # Indexed nearest-ancestor lookup via the mtime-validated SQLite worktree index:
            # zero per-repo is_file probes for intermediate subdirectories, immediate invalidation
            # when any repo's worktrees/ directory changes, and no 64 KiB JSON size ceiling.
            ancestor_names = [cand.name for cand in ancestors if cand.name]
            by_name = _query_repos_worktree_index(home, repos_dir, ancestor_names)
            for cand in ancestors:
                name = cand.name
                if not name:
                    continue
                projs = by_name.get(name)
                if not projs:
                    continue
                parent_name = cand.parent.name
                ordered = list(projs)
                if parent_name.endswith(".worktrees"):
                    preferred = parent_name[: -len(".worktrees")]
                    if preferred in ordered:
                        ordered.remove(preferred)
                        ordered.insert(0, preferred)
                for proj in ordered:
                    yml = repos_dir / proj / "worktrees" / f"{name}.yaml"
                    if yml.is_file():
                        followed = _follow(home, yml, project=True)
                        return (name, followed) if followed is not None and followed.is_file() else None
    # Only real project roots (a ``~/.<project>/worktrees/`` dir) are candidates
    # -- pre-filter so we never stat-probe unrelated home dotdirs (.cache, .ssh,
    # .config, ...) on every tool call.
    legacy_dirs = [
        d / "worktrees" for d in home.glob(".*")
        if (d / "worktrees").is_dir()
    ]
    if not legacy_dirs:
        return None
    for cand in ancestors:
        name = cand.name
        if not name:
            continue
        for wdir in legacy_dirs:
            yml = wdir / f"{name}.yaml"
            if yml.is_file():
                followed = _follow(home, yml, project=True)
                return (name, followed) if followed is not None and followed.is_file() else None
    return None


def _follow(home: Path, path: Path, *, project: bool = False) -> Path | None:
    """footprint-follow: 1 -- ``path`` on the selected footprint; ``None`` while fenced.

    After ``worktree-manager footprint migrate`` the outgoing roots are never
    written again, so counters and stamps land where the selected code reads.
    """
    runtime = _hook_runtime()
    if runtime is None:
        return path
    follow = runtime.follow_project_path if project else runtime.follow_runtime_root
    return cast(Path | None, follow(home, path))


_RUNTIME_MODULE: list[Any] = []


def _hook_runtime() -> Any:
    if not _RUNTIME_MODULE:
        module = None
        try:
            import importlib.util

            spec = importlib.util.spec_from_file_location(
                "_nudge_hook_runtime", Path(__file__).with_name("hook_runtime.py"))
            if spec is not None and spec.loader is not None:
                module = importlib.util.module_from_spec(spec)
                sys.modules[spec.name] = module
                spec.loader.exec_module(module)
        except Exception:
            module = None
        _RUNTIME_MODULE.append(
            module if module is not None and hasattr(module, "follow_project_path") else None)
    return _RUNTIME_MODULE[0]


_NOTE_RE = re.compile(r"^\s*status_note_at:\s*(.+?)\s*$", re.MULTILINE)
_STATE_RE = re.compile(r"^\s*(?:state|status):\s*(.+?)\s*$", re.MULTILINE)


def _read_record_fields(yaml_path: Path) -> tuple[str | None, str | None]:
    """Best-effort ``(status_note_at, state)`` from a worktree tracking yaml,
    without a yaml dependency (two flat scalar keys). Quotes are stripped."""
    try:
        text = yaml_path.read_text("utf-8", errors="replace")
    except OSError:
        return None, None

    def _clean(m: re.Match[str] | None) -> str | None:
        if not m:
            return None
        v = m.group(1).strip().strip("'\"")
        return v or None

    note = _clean(_NOTE_RE.search(text))
    # First state/status line wins (the record's top-level field).
    state = _clean(_STATE_RE.search(text))
    return note, (state.lower() if state else None)


def _note_identity(value: object) -> object:
    if not isinstance(value, str):
        return value
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp.astimezone(timezone.utc).isoformat(timespec="microseconds")
    except ValueError:
        return value


@contextmanager
def _counter_lock(
    aw: Path, worktree_id: str, deadline: float | None = None,
) -> Iterator[bool]:
    """Share one bounded byte-range transaction with the shell read consumer."""
    with _byte_lock(aw / "nudge-state" / f"{worktree_id}.lock", deadline) as acquired:
        yield acquired


@contextmanager
def _byte_lock(path: Path, deadline: float | None = None) -> Iterator[bool]:
    if deadline is not None and time.time() >= deadline:
        yield False
        return
    stream = None
    acquired = False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        stream = path.open("a+b")
        until = time.monotonic() + min(
            0.1, max(0, deadline - time.time()) if deadline is not None else 0.1,
        )
        while True:
            try:
                stream.seek(0)
                if os.name == "nt":
                    import msvcrt

                    getattr(msvcrt, "locking")(stream.fileno(), getattr(msvcrt, "LK_NBLCK"), 1)
                else:
                    import fcntl

                    getattr(fcntl, "lockf")(
                        stream, getattr(fcntl, "LOCK_EX") | getattr(fcntl, "LOCK_NB"), 1,
                    )
                acquired = True
                break
            except OSError:
                if time.monotonic() >= until:
                    break
                time.sleep(0.005)
    except OSError:
        pass
    try:
        yield acquired
    finally:
        if stream is not None:
            try:
                if acquired:
                    stream.seek(0)
                    if os.name == "nt":
                        getattr(msvcrt, "locking")(stream.fileno(), getattr(msvcrt, "LK_UNLCK"), 1)
                    else:
                        getattr(fcntl, "lockf")(stream, getattr(fcntl, "LOCK_UN"), 1)
            finally:
                stream.close()


def _nudge_text(calls: int, minutes: int) -> str:
    return (
        f"[agent-worktrees] It's been {calls} tool call(s) / ~{minutes} min since "
        "this worktree's Picker disposition was last written, and the focus or "
        "state may have moved. If so, refresh it: `agent-worktrees status "
        "--activity \"<current focus>\"` most often (whenever the immediate "
        "focus shifts, or you block or start waiting); add `--summary "
        "\"<updated recap>\"` occasionally, to fold newly completed work into "
        "the recap. `--title \"<goal or role>\"` names the worktree's "
        "persistent goal or standing role, not the current task: set it as "
        "soon as that is clear (replacing an auto-derived first-message "
        "title) and revise it only when the charter, root goal or role "
        "changes. Keep `--follow-up`/`--resolved` accurate. If nothing "
        "consequential changed, ignore this."
    )


_AGENDA_EXPECTED = "expected"
_WORKTREE_PATH_RE = re.compile(r"^worktree_path:\s*(.+?)\s*$", re.MULTILINE)


def _agenda_nudge_text() -> str:
    return (
        "[agent-worktrees] This project expects an agenda for this session "
        "(agendas.default: expected), but no agenda lane was found for this "
        "worktree. Adopt one via the `driving-effort-agendas` skill: "
        "`agenda_outline.py from-effort <effort README.md>` (or "
        "`agenda_backfill.py preview <session-folder>` to rebuild from this "
        "session), then `preview` and `adopt`. You own and edit the agenda; "
        "nothing is adopted automatically."
    )


def agenda_lane_state(yaml_path: Path, worktree_id: str) -> str:
    """Return ``present``/``absent``/``unknown`` from cheap local evidence only.

    Evidence: a managed ``agendas`` placement in the project's worktree-data
    descriptor, or a non-empty worktree-local ``.effort-agenda/`` home.
    """
    try:
        root = Path(yaml_path).parent.parent
        candidates = [
            root / "worktrees" / worktree_id / "worktree-data" / "descriptor.json",
            root / "worktree-state" / worktree_id / "descriptor.json",
        ]
        present = [path for path in candidates if path.exists()]
        if len(present) > 1:
            return "unknown"
        descriptor = present[0] if present else candidates[0]
        if descriptor.is_file():
            if descriptor.stat().st_size > 1_048_576:
                return "unknown"
            value = json.loads(descriptor.read_text("utf-8"))
            placements = value.get("placements") if isinstance(value, dict) else None
            if not isinstance(placements, list):
                return "unknown"
            if any(isinstance(p, dict) and p.get("domain") == "agendas" for p in placements):
                return "present"
        match = _WORKTREE_PATH_RE.search(Path(yaml_path).read_text("utf-8", errors="replace"))
        if match:
            home = Path(match.group(1).strip().strip("'\"")) / ".effort-agenda"
            if home.is_dir() and any(child.is_dir() for child in home.iterdir()):
                return "present"
        return "absent"
    except (OSError, ValueError, TypeError):
        return "unknown"


AGENDA_POLICY_SUFFIX = ".agenda-policy.json"
# Session-level switches the hook client forwards to the resident, whose own
# process environment belongs to whichever session spawned it.
NUDGE_ENV_KEYS = (
    "AGENT_WORKTREES_NUDGE",
    "AGENT_WORKTREES_AGENDA_NUDGE",
    "AGENT_WORKTREES_NUDGE_CALLS",
    "AGENT_WORKTREES_NUDGE_MINUTES",
)


def forwarded_env(
    payload: dict[str, Any], base: Mapping[str, str] | None = None,
) -> dict[str, str] | None:
    """Return the session's forwarded nudge switches over ``base``, else None."""
    metadata = payload.get("_agentWorktrees")
    forwarded = metadata.get("environment") if isinstance(metadata, dict) else None
    if not isinstance(forwarded, dict):
        return None
    base = os.environ if base is None else base
    env = {key: value for key, value in base.items() if key not in NUDGE_ENV_KEYS}
    env.update({
        key: value for key, value in forwarded.items()
        if key in NUDGE_ENV_KEYS and isinstance(value, str)
    })
    return env
_AGENDA_POLICY_MAX_BYTES = 4096


def read_agenda_policy(aw: Path, worktree_id: str) -> str | None:
    """Return the owner-published ``agendas.default`` record value, else None."""
    path = Path(aw) / "nudge-state" / f"{worktree_id}{AGENDA_POLICY_SUFFIX}"
    try:
        with path.open("rb") as stream:
            raw = stream.read(_AGENDA_POLICY_MAX_BYTES + 1)
        if len(raw) > _AGENDA_POLICY_MAX_BYTES:
            return None
        value = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(value, dict) or value.get("version") != 1:
        return None
    policy = value.get("policy")
    return policy if isinstance(policy, str) else None


def _agenda_nudge(aw: Path, yaml_path: Path, worktree_id: str) -> str | None:
    if _read_record_fields(yaml_path)[1] in _TERMINAL_STATES:
        return None
    if read_agenda_policy(aw, worktree_id) != _AGENDA_EXPECTED:
        return None
    if agenda_lane_state(yaml_path, worktree_id) != "absent":
        return None
    return _agenda_nudge_text()


def decide(
    payload: dict[str, Any], *, env: Mapping[str, str] | None = None,
    home: Path | str | None = None, now: float | None = None,
    tracking_record: object = _UNSET, deadline: float | None = None,
    tracking_lookup: Callable[[str, Path], tuple[str, Path] | None] | None = None,
    resident: bool = False,
) -> str | None:
    """Return the ``additionalContext`` reminder string, or None for a no-op.

    Pure/injectable for tests: reads+writes the per-worktree sidecar under
    ``<home>/.agent-worktrees/nudge-state/`` and reads the worktree tracking yaml
    (per-project) at ``<home>/.<project>/worktrees/<id>.yaml``, where ``<home>``
    is ``AGENT_HOME`` when set. The agenda
    policy comes only from the owner-published ``<id>.agenda-policy.json``.
    """
    env = env if env is not None else os.environ
    home = Path(home) if home is not None else Path.home()
    now = time.time() if now is None else now
    if deadline is not None and time.time() >= deadline:
        return None
    if _truthy_off(env.get("AGENT_WORKTREES_NUDGE")):
        return None

    cwd = str(payload.get("cwd") or "") or os.getcwd()
    # The runtime tree (policy records, counters, tracking) lives under
    # AGENT_HOME when set, matching the publisher; session-state stays on home.
    agent_home = str(env.get("AGENT_HOME") or "").strip()
    state_home = Path(agent_home) if agent_home else home
    if resident:
        scope = getattr(_hook_runtime(), "resident_writer_scope", None)
        if not callable(scope):
            return None
        admission = scope(state_home)
    else:
        admission = nullcontext(True)
    with admission as admitted:
        if not admitted:
            return None
        initial_aw = (
            state_home / ".copilot-extensions" / "apps" / "agent-worktrees"
            if _is_new_footprint(state_home, env)
            else state_home / ".agent-worktrees"  # footprint-path: allow legacy-default-root
        )
        aw = _follow(state_home, initial_aw)
        if aw is None:
            return None
        found = (
            tracking_lookup(cwd, state_home)
            if tracking_lookup is not None
            else (
                _session_bound_tracking_yaml(payload, cwd, home, state_home=state_home)
                or _find_tracking_yaml(cwd, state_home)
            )
        ) if tracking_record is _UNSET else cast(tuple[str, Path] | None, tracking_record)
        if not found:
            return None
        worktree_id, yaml_path = found

        with _counter_lock(aw, worktree_id, deadline) as acquired:
            if not acquired:
                return None
            text = _update_counter(aw, worktree_id, yaml_path, env, now, deadline)
            agenda_due = _agenda_tick(aw, worktree_id, env, now, deadline)
        if agenda_due and not (deadline is not None and time.time() >= deadline):
            agenda_text = _agenda_nudge(aw, yaml_path, worktree_id)
            if agenda_text:
                text = f"{text}\n\n{agenda_text}" if text else agenda_text
        return text


def _agenda_tick(
    aw: Path, worktree_id: str, env: Mapping[str, str], now: float, deadline: float | None,
) -> bool:
    """Advance the agenda window; True when a policy/lane check is due."""
    if _truthy_off(env.get("AGENT_WORKTREES_AGENDA_NUDGE")):
        return False
    sidecar = aw / "nudge-state" / f"{worktree_id}.agenda.json"
    try:
        data = json.loads(sidecar.read_text("utf-8")) if sidecar.is_file() else {}
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    if "window_start" not in data:
        data = {"count": 0, "window_start": now}
    try:
        count = int(data.get("count", 0)) + 1
        elapsed_min = (now - float(data["window_start"])) / 60.0
    except (TypeError, ValueError):
        count, elapsed_min, data = 1, 0.0, {"window_start": now}
    due = (
        count >= _int_env(env, "AGENT_WORKTREES_NUDGE_CALLS", _DEFAULT_CALLS)
        or elapsed_min >= _int_env(env, "AGENT_WORKTREES_NUDGE_MINUTES", _DEFAULT_MINUTES)
    )
    data = {"count": 0, "window_start": now} if due else {**data, "count": count}
    if deadline is not None and time.time() >= deadline:
        return False
    try:
        sidecar.parent.mkdir(parents=True, exist_ok=True)
        sidecar.write_text(json.dumps(data), encoding="utf-8")
    except OSError:
        return False
    return due


def _update_counter(
    aw: Path, worktree_id: str, yaml_path: Path, env: Mapping[str, str],
    now: float, deadline: float | None,
) -> str | None:
    raw_note_at, state = _read_record_fields(yaml_path)
    note_at = _note_identity(raw_note_at)
    if state in _TERMINAL_STATES:
        if deadline is not None and time.time() >= deadline:
            return None
        # Sealed disposition -- stop nudging and drop any sidecar.
        try:
            (aw / "nudge-state" / f"{worktree_id}.json").unlink(missing_ok=True)
        except OSError:
            pass
        return None

    calls_thresh = _int_env(env, "AGENT_WORKTREES_NUDGE_CALLS", _DEFAULT_CALLS)
    mins_thresh = _int_env(env, "AGENT_WORKTREES_NUDGE_MINUTES", _DEFAULT_MINUTES)

    state_dir = aw / "nudge-state"
    sidecar = state_dir / f"{worktree_id}.json"
    data: dict[str, Any] = {}
    try:
        if sidecar.is_file():
            data = json.loads(sidecar.read_text("utf-8")) or {}
    except (OSError, ValueError):
        data = {}

    # Reset the drift window when the agent has written a disposition since we
    # last looked (status_note_at advanced), or on first sight of this worktree.
    if _note_identity(data.get("seen_note_at")) != note_at or "window_start" not in data:
        data = {"count": 0, "window_start": now, "seen_note_at": note_at}

    data["count"] = int(data.get("count", 0)) + 1
    elapsed_min = (now - float(data.get("window_start", now))) / 60.0

    due = data["count"] >= calls_thresh or elapsed_min >= mins_thresh
    text: str | None = None
    if due:
        text = _nudge_text(int(data["count"]), max(1, round(elapsed_min)))
        # Reset the window so the next nudge needs another full threshold (no
        # per-call spam); keep seen_note_at so a real disposition write still
        # resets independently.
        data = {"count": 0, "window_start": now, "seen_note_at": note_at}

    if deadline is not None and time.time() >= deadline:
        return None
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        sidecar.write_text(json.dumps(data), encoding="utf-8")
    except OSError:
        pass
    return text


def _clear_sidecar(aw: Path, worktree_id: str) -> None:
    with _counter_lock(aw, worktree_id) as acquired:
        if acquired:
            try:
                (aw / "nudge-state" / f"{worktree_id}.json").unlink(missing_ok=True)
                (aw / "nudge-state" / f"{worktree_id}.agenda.json").unlink(missing_ok=True)
            except OSError:
                pass


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        text = decide(payload)
        if text:
            sys.stdout.write(json.dumps({"additionalContext": text}))
    except Exception:
        # Advisory only: never let a nudge error disturb the tool result.
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
