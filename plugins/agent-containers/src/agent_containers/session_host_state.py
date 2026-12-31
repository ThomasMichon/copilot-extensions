"""The non-waking ``session-host-state`` reply for one container.

agent-bridge reads this reply in two ways. An older bridge's
``ContainerTransport.is_running()`` requires ``name`` and ``running is True``
and matches ``container_id`` by prefix, so those fields, ``state`` and
``started_at`` keep their meaning. A newer bridge pins a Session Host launch
to one runtime instance and later proves the instance stopped, removed or
restarted from the added fields:

* ``engine_id`` -- the Docker engine's ID, read before and after the inspect.
  The query fails if both reads answer and differ, so the reply describes one
  engine. It is present only when the container is Docker-owned, both reads
  answered and agree, and the inspect answered for one full 64-hex container
  id, or (with ``--expected-container-id``) reported that pinned id absent. A
  reply without it is never a runtime proof.
* ``status`` -- the engine's ``State.Status``, lowercased; ``"missing"`` only
  when the engine reported the ``--expected-container-id`` absent; otherwise
  ``None``.
* ``pid_mode`` -- ``HostConfig.PidMode``.

``--expected-container-id`` queries one full 64-hex container id on its
engine, never a name, so a container recreated under the same name is not
mistaken for the pinned one.

The bridge stops waiting for this command after 45 s. The inspect keeps its
30 s bound; the two engine-ID reads are optional and share one short budget,
so they add at most a few seconds to it, and the second read is skipped when
the first did not answer. A read that times out, fails or does not fit the
budget leaves ``engine_id`` out; it never fails the reply, so a slow
``docker info`` cannot hide the inspect result from an older bridge's
``is_running()``. For a name with no owning driver namespace, discovery gets
four seconds plus a shared one-second settlement allowance. Owning-driver
discovery keeps its normal deadline and failure semantics.
"""

from __future__ import annotations

import argparse
import json
import re
import time
from collections.abc import Callable
from typing import Any

__all__ = ["run"]

_FULL_ID = re.compile(r"[0-9a-f]{64}")
# Classic engine IDs are colon-separated base32 groups; current ones are UUIDs.
_ENGINE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9:._-]{0,127}")


_INSPECT_TIMEOUT_S = 30.0
_FALLBACK_DISCOVERY_TIMEOUT_S = 4.0
# Both optional engine-ID reads together: at most this much on top of the
# inspect's bound, well short of the bridge's 45 s provider deadline.
_ENGINE_ID_BUDGET_S = 4.0
_MIN_ENGINE_ID_READ_S = 0.5
_clock: Callable[[], float] = time.monotonic


def _engine_id(timeout: float = _ENGINE_ID_BUDGET_S) -> str | None:
    """The engine's ID, or ``None`` when it cannot be read within ``timeout``."""
    from . import lifecycle

    try:
        result = lifecycle._docker(["info", "--format", "{{.ID}}"], timeout=timeout)
    except (RuntimeError, OSError):
        return None
    value = (result.stdout or "").strip() if result.returncode == 0 else ""
    return value if _ENGINE_ID.fullmatch(value) else None


class _EngineIdBudget:
    """The time the two engine-ID reads share; a read that cannot fit is skipped."""

    def __init__(self, seconds: float = _ENGINE_ID_BUDGET_S) -> None:
        self._left = seconds

    def read(self) -> str | None:
        if self._left < _MIN_ENGINE_ID_READ_S:
            return None
        started = _clock()
        try:
            return _engine_id(self._left)
        finally:
            self._left -= max(0.0, _clock() - started)


def _inspect_full_id(container_id: str) -> dict[str, Any]:
    """Inspect exactly ``container_id`` as a container on the Docker engine."""
    from . import lifecycle

    result = lifecycle._docker(["inspect", "--type", "container", container_id],
                               timeout=_INSPECT_TIMEOUT_S)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        prefixes = ("error: no such object: ", "error: no such container: ",
                    "error response from daemon: no such container: ")
        if any(detail.lower().startswith(prefix) and detail[len(prefix):] == container_id
               for prefix in prefixes):
            raise lifecycle.ContainerNotFoundError("the pinned container does not exist")
        raise RuntimeError("docker inspect of the pinned container failed")
    try:
        rows = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("docker inspect returned invalid JSON") from exc
    if type(rows) is not list or len(rows) != 1 or type(rows[0]) is not dict:
        raise RuntimeError("docker inspect returned an unexpected shape")
    if rows[0].get("Id") != container_id:
        raise RuntimeError("docker inspect answered for another container")
    return rows[0]


def run(args: argparse.Namespace, drivers: Any, config: Any) -> int:
    """Print the reply for ``args.name``; see the module docstring."""
    from .lifecycle import ContainerNotFoundError, inspect_container

    pinned = args.expected_container_id
    if pinned is not None and not _FULL_ID.fullmatch(pinned):
        raise ValueError("--expected-container-id must be a full 64-hex container id")
    drivers.discover(config, member=args.name, fallback_timeout=_FALLBACK_DISCOVERY_TIMEOUT_S)
    docker_owned = drivers.owner_of(args.name) is None
    if pinned is not None and drivers.owner_of(pinned) is not None:
        docker_owned = False
    budget = _EngineIdBudget()
    before = budget.read() if docker_owned else None
    answered = False  # whether ``details`` (or its absence) is the Docker engine's answer
    try:
        handle = args.expected_instance and drivers.prepared_handle(  # runtime checked first
            args.name, args.expected_instance, args.expected_runtime)
        if pinned is None:
            details = (drivers.inspect_pinned(args.name, args.expected_instance)
                       or inspect_container(handle or args.name))
            answered = bool(details)  # an absent name says nothing about an instance
        elif docker_owned:
            details = _inspect_full_id(pinned)
            answered = True
        else:
            details = {}  # a driver member has no pinned engine query
    except drivers.RetiredIncarnation:
        details = {}  # the prepared member is gone; its id now names another
    except ContainerNotFoundError:
        details = {}
        answered = pinned is not None
    except RuntimeError as exc:
        detail = str(exc)
        if pinned is not None or (
            "No such object" not in detail and "No such container" not in detail
        ):
            raise
        details = {}
    doc: dict[str, Any] = details if isinstance(details, dict) else {}
    after = budget.read() if before is not None else None
    if before is not None and after is not None and before != after:
        raise RuntimeError("the container engine changed during the state query")
    raw_state, raw_host = doc.get("State"), doc.get("HostConfig")
    state_doc: dict[str, Any] = raw_state if isinstance(raw_state, dict) else {}
    host_config: dict[str, Any] = raw_host if isinstance(raw_host, dict) else {}
    status = state_doc.get("Status")
    state = str(status or "").lower()
    container_id = doc.get("Id") or None
    reply: dict[str, Any] = {
        "name": args.name,
        "state": state or "missing",
        "running": state == "running",
        "container_id": container_id,
        "started_at": state_doc.get("StartedAt") or None,
        "status": (status.lower() if isinstance(status, str) and status
                   else "missing" if answered and not doc else None),
        "pid_mode": host_config.get("PidMode") if isinstance(host_config.get("PidMode"), str)
        else None,
    }
    if (
        before is not None and after == before and answered
        and (not doc or (isinstance(container_id, str) and _FULL_ID.fullmatch(container_id)))
    ):
        reply["engine_id"] = before
    print(json.dumps(reply))
    return 0
