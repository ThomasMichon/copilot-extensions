"""The script-backed spawn body: handle encode/decode, liveness, spec
loading, and the ``make_script_spawn`` factory itself.

Split out of :mod:`agent_dispatch.spawn_factories` (itself split out of
:mod:`agent_dispatch.supervisor` -- see that module's own docstring for the
invariant these functions serve) purely for module size: the script-body
family is a cohesive, self-contained concern (a plain deterministic
subprocess embodiment, distinct from the embody/headless agent-session
factories) with no shared mutable state. Every name here is re-exported
unchanged from ``spawn_factories.py``, so a plain *import* of any of them
through ``agent_dispatch.spawn_factories.<name>`` is unaffected -- but
re-exporting a function does not change its own defining module's globals,
so a test that *monkeypatches* one of this module's globals (e.g.
``subprocess``, used by ``make_script_spawn``'s own ``Popen`` call) must
patch it on ``agent_dispatch.spawn_script_body`` directly, not on
``spawn_factories``.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

import httpx

from .script_scope_runner import RunnerQualification

SpawnFn = Callable[[dict[str, Any]], tuple[bool, dict[str, Any]]]
ScriptBodyVerdictFn = Callable[[int, "str | None"], str]

_SCRIPT_BODY_PREFIX = "script-body:"


def _cleanup_script_task_file(task_file: str | None, *, unpublished: bool = False) -> None:
    if not isinstance(task_file, str) or not task_file:
        return
    try:
        path = Path(task_file)
        if path.name == "task.json" and path.parent.parent.name == "script-worker-scopes":
            from .script_scope_worker import _directory, _read_receipt, verdict

            folder = _directory(path)
            receipt = folder / "started.json"
            if not unpublished:
                scope = _read_receipt(receipt).get("binding")
                if not isinstance(scope, dict) or verdict(path, scope) != _tracking().GONE:
                    return
                receipt.unlink()
            path.unlink(missing_ok=True)
            folder.rmdir()
        else:
            path.unlink(missing_ok=True)
    except (OSError, ValueError):
        pass


def _encode_script_body_handle(
    worker_id: str,
    pid: int,
    start_token: str | None,
    *,
    task_file: str | None = None,
    scope: dict[str, Any] | None = None,
) -> str:
    payload = json.dumps(
        {
            "worker_id": worker_id,
            "pid": pid,
            "start_token": start_token,
            "task_file": task_file,
            **({"scope": scope} if scope is not None else {}),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return f"{_SCRIPT_BODY_PREFIX}{payload}"


def _parse_script_body_handle(
    session_handle: str | None,
) -> tuple[str, int, str | None, str | None] | None:
    """Decode a ``script-body:<json>`` reservation handle.

    Returns ``(worker_id, pid, start_token, task_file)`` for a script body embodied on this
    host, else ``None``.
    """
    if not session_handle or not session_handle.startswith(_SCRIPT_BODY_PREFIX):
        return None
    raw = session_handle[len(_SCRIPT_BODY_PREFIX) :]
    try:
        payload = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    worker_id = payload.get("worker_id")
    pid = payload.get("pid")
    start_token = payload.get("start_token")
    task_file = payload.get("task_file")
    if not isinstance(worker_id, str) or not worker_id:
        return None
    scope = payload.get("scope")
    if type(pid) is not int or (pid <= 0 and not (pid == 0 and isinstance(scope, dict))):
        return None
    if start_token is not None and not isinstance(start_token, str):
        return None
    if task_file is not None and not isinstance(task_file, str):
        return None
    return worker_id, pid, start_token, task_file


def _scope_binding(handle: str | None) -> dict[str, Any] | None:
    if _parse_script_body_handle(handle) is None or handle is None:
        return None
    data = json.loads(handle[len(_SCRIPT_BODY_PREFIX):])
    scope = data.get("scope")
    return scope if isinstance(scope, dict) else None


def require_script_scope_revision(
    handle: str | None, key: str, task_id: str, revision: int, complete: bool | None,
) -> None:
    scope = _scope_binding(handle)
    if scope is not None and (
        scope.get("reservation") != key or scope.get("task") != task_id
        or scope.get("revision") != revision or complete is not None
    ):
        from .queue_records import TaskError

        raise TaskError("script scope requires the exact unpublished startup revision")


def script_body_verdict(
    handle: str | None, pid: int, start_token: str | None, fallback: ScriptBodyVerdictFn,
) -> str:
    scope = _scope_binding(handle)
    if scope is None:
        return fallback(pid, start_token)
    from .script_scope_worker import verdict

    parsed = _parse_script_body_handle(handle)
    if parsed is None or not parsed[3] or parsed[0] != scope.get("worker"):
        return _tracking().UNKNOWN
    return verdict(Path(parsed[3]), scope)


def _default_script_body_verdict(pid: int, start_token: str | None) -> str:
    """Resolve a local script body's liveness to a tri-state verdict.

    PID reuse is fenced with ``start_token`` when available. A missing process is
    ``gone``; a running process with a matching start token is ``live``; any probe
    uncertainty is ``unknown`` rather than a false death.
    """
    from . import companion

    try:
        if not companion._process_exists(pid):
            return _tracking().GONE
    except Exception:
        return _tracking().UNKNOWN
    if not start_token:
        return _tracking().LIVE
    try:
        current = companion.process_start_token(pid)
    except Exception:
        return _tracking().UNKNOWN
    if current is None:
        return _tracking().UNKNOWN
    return _tracking().LIVE if current == start_token else _tracking().GONE


def _load_script_spec(
    task: dict[str, Any],
) -> tuple[list[str], str | None, dict[str, str], int | None]:
    raw_payload = task.get("payload_inline")
    if not isinstance(raw_payload, str) or not raw_payload.strip():
        raise ValueError("script embodiment requires a JSON payload_inline object")
    try:
        payload = json.loads(raw_payload)
    except ValueError as exc:
        raise ValueError("script payload_inline is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise ValueError("script payload_inline must be a JSON object")
    spec = payload.get("script") if isinstance(payload.get("script"), dict) else payload
    if not isinstance(spec, dict):
        raise ValueError("script payload must be an object or carry a 'script' object")

    argv_value = spec.get("argv")
    path_value = spec.get("path")
    args_value = spec.get("args") or []
    cwd_value = spec.get("cwd")
    env_value = spec.get("env") or {}
    heartbeat_value = spec.get("heartbeat_seconds")

    if path_value is not None:
        if argv_value is not None:
            raise ValueError("script payload cannot specify both 'path' and 'argv'")
        if not isinstance(path_value, str) or not path_value.strip():
            raise ValueError("script payload 'path' must be a non-empty string")
        if not isinstance(args_value, list) or not all(
            isinstance(item, str) and item for item in args_value
        ):
            raise ValueError("script payload 'args' must be a list of non-empty strings")
        script_path = Path(path_value).expanduser()
        if not script_path.is_absolute():
            raise ValueError("script payload 'path' must be absolute")
        if not script_path.is_file():
            raise ValueError(f"script payload path does not exist: {script_path}")
        from .procutil import resolve_own_runtime_python

        argv = [resolve_own_runtime_python(), str(script_path), *args_value]
    else:
        if not isinstance(argv_value, list) or not argv_value:
            raise ValueError("script payload must provide either 'path' or a non-empty 'argv'")
        if not all(isinstance(item, str) and item for item in argv_value):
            raise ValueError("script payload 'argv' must be a list of non-empty strings")
        argv = list(argv_value)

    cwd: str | None = None
    if cwd_value is not None:
        if not isinstance(cwd_value, str) or not cwd_value.strip():
            raise ValueError("script payload 'cwd' must be a non-empty string when provided")
        cwd_path = Path(cwd_value).expanduser()
        if not cwd_path.is_absolute():
            raise ValueError("script payload 'cwd' must be absolute")
        cwd = str(cwd_path)

    if not isinstance(env_value, dict) or not all(
        isinstance(key, str) and key and isinstance(value, str)
        for key, value in env_value.items()
    ):
        raise ValueError("script payload 'env' must be an object of string:string pairs")
    env = dict(env_value)

    heartbeat_seconds: int | None = None
    if heartbeat_value is not None:
        if not isinstance(heartbeat_value, int) or heartbeat_value <= 0:
            raise ValueError("script payload 'heartbeat_seconds' must be a positive integer")
        heartbeat_seconds = heartbeat_value

    return argv, cwd, env, heartbeat_seconds


class _Tracking(Protocol):
    GONE: str
    UNKNOWN: str
    LIVE: str

    def list_local_body_sessions(
        self, *, timeout: float = 3.0, ensure_daemon: bool = True,
    ) -> list[dict[str, Any]]: ...

    def session_activity(self, session: dict[str, Any] | None) -> str | None: ...


def _tracking() -> _Tracking:
    """Lazy accessor for the ``tracking`` module (its verdict constants)."""
    from . import tracking

    return tracking


def _scope_revision(startup: dict[str, Any]) -> int:
    # Publishing a new handle over a carried one advances the queue's revision.
    return int(startup["revision"]) + int(startup.get("carried_handle") is not None)


def _handle_digest(handle: str | None) -> str | None:
    return None if handle is None else hashlib.sha256(handle.encode()).hexdigest()


def _start_scoped_script(
    scope: dict[str, Any], startup: dict[str, Any], worker_id: str, task_file: Path,
    argv: list[str], cwd: str | None, env: dict[str, str], qualification: RunnerQualification,
) -> tuple[bool, dict[str, Any]]:
    from .client import DispatchError
    from .procutil import _process_tree_kwargs
    from .queue_records import SpawnState
    from .script_scope_worker import (
        _receipt,
        clear_scope_preparation,
        prepare_worker,
        record_launch_failure,
    )
    from .supervisor_native_lifecycle import native_restart_unit

    instance = task_file.parent.name
    revision = _scope_revision(startup)
    try:
        if native_restart_unit() is None:
            raise ValueError("script worker cannot prove its named supervisor unit")
        prep = prepare_worker(task_file, scope, argv, env)
        command = qualification.command(prep, instance, os.environ, cwd=os.getcwd())
        launch_options = _process_tree_kwargs()
    except (OSError, RuntimeError, ValueError) as error:
        try:
            record_launch_failure(task_file, scope)
            clear_scope_preparation(task_file)
        except (OSError, RuntimeError, ValueError):
            pass
        return False, {"error": str(error)}
    handle = _encode_script_body_handle(worker_id, 0, None, task_file=str(task_file), scope=scope)
    client, key = startup["client"], startup["key"]

    def published(row: dict[str, Any]) -> bool:
        return (
            row.get("key") == key and row.get("task_id") == scope["task"]
            and row.get("session_handle") == handle and row.get("startup_revision") == revision
        )

    def nonlaunch(detail: str, *, check_publication: bool = False) -> tuple[bool, dict[str, Any]]:
        try:
            record_launch_failure(task_file, scope)
            clear_scope_preparation(task_file)
            if not check_publication or published(client.get_reservation(key)):
                client.request_spawn_release(
                    key, detail=detail, finished_startup_revision=revision,
                )
        except (OSError, ValueError, RuntimeError, DispatchError, httpx.TransportError):
            pass
        return False, {"retained": True, "error": detail}

    unconfirmed = "scope reservation publication unconfirmed; process was not created"
    try:
        row = client.record_spawn(key, session_handle=handle, startup_revision=startup["revision"])
    except (DispatchError, httpx.TransportError):
        return nonlaunch(unconfirmed, check_publication=True)
    if not published(row):
        return nonlaunch(unconfirmed, check_publication=True)
    if row.get("state") != SpawnState.SPAWNED or row.get("startup_complete") is not False:
        return nonlaunch("scope reservation is not accepting startup", check_publication=True)
    try:
        clear_scope_preparation(task_file, required=True)
        child = subprocess.Popen(  # noqa: S603 -- exact argv from the selected spawn path
            command, cwd=cwd or None, env=env, stdin=subprocess.DEVNULL, **launch_options,
        )
    except (OSError, ValueError):
        return nonlaunch("scoped script process was not created")
    try:
        until = time.monotonic() + 3.0
        while True:
            try:
                if _receipt(task_file, scope)["pid"] != child.pid:
                    raise ValueError("native scope returned a different worker PID")
                return True, {"session": handle, "worktree": None, "startup_revision": revision}
            except FileNotFoundError:
                if child.poll() is not None or time.monotonic() >= until:
                    break
                time.sleep(0.05)
    except (OSError, ValueError):
        pass
    return False, {"retained": True, "error": "scope admission remains unconfirmed; not retried"}


def make_script_spawn(
    *,
    route: str = "",
    all_repos: bool = False,
) -> SpawnFn:
    """Build a :data:`SpawnFn` that embodies a worker as a plain deterministic
    subprocess rather than an agent session.

    The task's ``payload_inline`` must be JSON describing the command to run:

    - ``{"path": "C:\\absolute\\worker.py", "args": [...], "cwd": "...", "env": {...}}``
      runs the file with this plugin's own runtime Python; or
    - ``{"argv": ["python-or-exe", "..."], "cwd": "...", "env": {...}}``
      runs the exact argv directly.

    The spawned process receives task/coordinator context via environment
    variables so it can drive the ordinary claim/start/progress/complete/
    abandon lifecycle through :mod:`agent_dispatch.script_worker` without ever
    invoking an LLM.
    """

    qualification = RunnerQualification()

    def spawn(task: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        worker_id = f"script-{uuid.uuid4().hex[:8]}"
        try:
            argv, cwd, extra_env, heartbeat_seconds = _load_script_spec(task)
        except ValueError as exc:
            return False, {"error": str(exc)}

        task_file_path: str | None = None
        scope: dict[str, Any] | None = None
        scope_start_called = False
        try:
            startup = task.get("_script_scope_startup")
            from .supervisor_lane_status import RESTART_NATIVE_LANE

            native_scope = RESTART_NATIVE_LANE.get()
            if native_scope:
                from .install_paths import install_dir
                from .script_scope_worker import (
                    _failure_host,
                    prepare_scope_directory,
                    require_unified_cgroup,
                    sync_scope_dir,
                )

                if not isinstance(startup, dict):
                    return False, {"error": "named supervisor has no script reservation binding"}
                require_unified_cgroup()
                if _failure_host() is None:
                    return False, {"error": "cannot qualify local script worker receipt origin"}
                root = install_dir()
                parent = root / "run" / "script-worker-scopes"
                revision = _scope_revision(startup)
                attempt = json.dumps([str(task["id"]), startup["key"], revision])
                scope_dir = parent / hashlib.sha256(attempt.encode()).hexdigest()[:32]
                task_data = {k: v for k, v in task.items() if not k.startswith("_")}
                payload = json.dumps(task_data, sort_keys=True).encode()
                scope = {
                    "scope": f"agent-daemon-{scope_dir.name}.scope", "task": str(task["id"]),
                    "worker": worker_id, "reservation": startup["key"], "revision": revision,
                    "publication_base": startup["revision"],
                    "antecedent_sha256": _handle_digest(startup.get("carried_handle")),
                    "task_sha256": hashlib.sha256(payload).hexdigest(),
                }
                path = scope_dir / "task.json"
                try:
                    prepare_scope_directory(root, path, scope)
                except FileExistsError:
                    return False, {"retained": True, "error": "scope launch intent already exists"}
                task_file_path = str(path)
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                with os.fdopen(fd, "wb") as file:
                    file.write(payload)
                    file.flush()
                    os.fsync(file.fileno())
                for directory in (scope_dir, parent):
                    sync_scope_dir(directory)
            else:
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", suffix=f"-{task.get('id') or 'task'}.json",
                    delete=False,
                ) as file:
                    task_file_path = file.name
                    json.dump(task, file, sort_keys=True)

            env = dict(os.environ)
            if not native_scope:
                env.update(extra_env)
            env.update(
                {
                    "AGENT_DISPATCH_SCRIPT_TASK_ID": str(task["id"]),
                    "AGENT_DISPATCH_SCRIPT_WORKER_ID": worker_id,
                    "AGENT_DISPATCH_SCRIPT_ROUTE": (
                        "shared" if route.strip() == "--shared"
                        else "strict-local" if route.strip() == "--local" else "local"
                    ),
                    "AGENT_DISPATCH_SCRIPT_REPO": (
                        "" if all_repos else str(task.get("repo") or "")
                    ),
                    "AGENT_DISPATCH_SCRIPT_ALL_REPOS": "1" if all_repos else "0",
                    "AGENT_DISPATCH_SCRIPT_TASK_FILE": task_file_path,
                }
            )
            if heartbeat_seconds is not None:
                env["AGENT_DISPATCH_SCRIPT_HEARTBEAT_SECONDS"] = str(heartbeat_seconds)

            if scope is not None and isinstance(startup, dict):
                scope_start_called = True
                return _start_scoped_script(
                    scope, startup, worker_id, Path(task_file_path), argv, cwd, env, qualification,
                )
            from .procutil import _process_tree_kwargs

            process = subprocess.Popen(  # noqa: S603 -- deterministic argv from task payload
                argv,
                cwd=cwd or None,
                env=env,
                stdin=subprocess.DEVNULL,
                **_process_tree_kwargs(),
            )
        except (OSError, RuntimeError, ValueError) as exc:
            if scope_start_called:
                return False, {"retained": True, "error": str(exc)}
            if task_file_path and scope is None:
                _cleanup_script_task_file(task_file_path, unpublished=True)
            elif task_file_path and scope is not None:
                from .script_scope_worker import clear_scope_preparation, record_launch_failure

                try:
                    record_launch_failure(Path(task_file_path), scope)
                    clear_scope_preparation(Path(task_file_path))
                except (OSError, ValueError, RuntimeError):
                    pass
            return False, {"error": str(exc)}
        start_token = None
        try:
            from . import companion

            start_token = companion.process_start_token(process.pid)
        except Exception:
            start_token = None
        return True, {
            "session": _encode_script_body_handle(
                worker_id,
                process.pid,
                start_token,
                task_file=task_file_path,
            ),
            "worktree": None,
        }

    setattr(spawn, "requires_reusable_worktree", False)
    setattr(spawn, "allocation_driver", "agent-dispatch")
    setattr(spawn, "allocation_interface", "script")
    return spawn
