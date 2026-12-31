"""Typed, pinned runtime state of a far-side Session Host's venue.

A container or CodeSpace transport records its venue's identity around a
launch (:func:`container_identity`, :func:`codespace_identity`) and later
classifies a fresh reading against that pinned identity
(:func:`classify_container`, :func:`classify_codespace`). Only ``stopped``,
``removed`` and ``restarted`` prove that every process of the recorded
venue start is gone; everything else is ``unknown`` or ``running``, and
neither releases anything.

Every value read from a reply is checked with its exact JSON type: a
``bool`` is not an ``int``, a ``null`` is not a missing key, and nothing is
coerced. A reply from an older agent-containers provider carries no engine
identity, so it is ``unknown``. ``detail`` names the reason without
repeating any value from the reply.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, TypeGuard
from urllib.parse import quote

from agent_procutil import no_window_flags

RuntimeKind = Literal["running", "stopped", "removed", "restarted", "unknown"]

_PROOF_KINDS = frozenset({"stopped", "removed", "restarted"})
_FULL_CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
_ENGINE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9:._-]{0,127}")
_CONTAINER_KEYS = frozenset({"kind", "engine_id", "container_id", "started_at", "pid_mode"})
_CODESPACE_KEYS = frozenset({"kind", "codespace_id", "owner_id"})
_CODESPACE_STATES: dict[str, RuntimeKind] = {
    "Available": "running",
    "Shutdown": "stopped",
    "Archived": "stopped",
    "Deleted": "removed",
}


@dataclass(frozen=True)
class RuntimeState:
    """One classified reading of a venue against its pinned identity."""

    kind: RuntimeKind
    detail: str = ""

    @property
    def is_proof(self) -> bool:
        """Whether this reading proves every process of the recorded start is gone."""
        return self.kind in _PROOF_KINDS


def _unknown(detail: str) -> RuntimeState:
    return RuntimeState("unknown", detail)


def _matches(value: object, pattern: re.Pattern[str]) -> bool:
    return type(value) is str and pattern.fullmatch(value) is not None


def _positive_int(value: object) -> bool:
    return type(value) is int and value > 0


def valid_container_identity(recorded: object) -> TypeGuard[dict[str, Any]]:
    """Whether ``recorded`` is a complete pinned container identity."""
    return (
        type(recorded) is dict
        and set(recorded) == _CONTAINER_KEYS
        and recorded["kind"] == "container"
        and _matches(recorded["engine_id"], _ENGINE_ID)
        and _matches(recorded["container_id"], _FULL_CONTAINER_ID)
        and type(recorded["started_at"]) is str and bool(recorded["started_at"])
        and type(recorded["pid_mode"]) is str
    )


def valid_codespace_identity(recorded: object) -> TypeGuard[dict[str, Any]]:
    """Whether ``recorded`` is a complete pinned CodeSpace identity."""
    return (
        type(recorded) is dict
        and set(recorded) == _CODESPACE_KEYS
        and recorded["kind"] == "codespace"
        and _positive_int(recorded["codespace_id"])
        and _positive_int(recorded["owner_id"])
    )


def container_identity(
    reply: object, name: str, id_prefix: str | None = None,
) -> dict[str, Any]:
    """The identity to pin from one provider reply for a running container.

    Empty unless the reply names ``name``, reports it running with every
    new field present and well typed, and (when the SSH alias carries one)
    its full id starts with ``id_prefix``.
    """
    if type(reply) is not dict:
        return {}
    identity = {
        "kind": "container",
        "engine_id": reply.get("engine_id"),
        "container_id": reply.get("container_id"),
        "started_at": reply.get("started_at"),
        "pid_mode": reply.get("pid_mode"),
    }
    if (
        reply.get("name") != name
        or reply.get("running") is not True
        or reply.get("status") != "running"
        or not valid_container_identity(identity)
        or (id_prefix is not None and not identity["container_id"].startswith(id_prefix))
    ):
        return {}
    return identity


def classify_container(reply: object, recorded: object) -> RuntimeState:
    """Classify one provider reply for the pinned container ``recorded``."""
    if not valid_container_identity(recorded):
        return _unknown("no pinned container identity")
    if type(reply) is not dict:
        return _unknown("unexpected reply shape")
    if "engine_id" not in reply:
        return _unknown("the provider reported no engine identity")
    if reply["engine_id"] != recorded["engine_id"]:
        return _unknown("a different engine answered")
    status = reply.get("status")
    container_id = reply.get("container_id", "")
    if status == "missing":
        if container_id is None and reply.get("running") is False:
            return RuntimeState("removed", "the engine reports the pinned container absent")
        return _unknown("unexpected reply shape")
    if container_id != recorded["container_id"]:
        return _unknown("a different container answered")
    started_at = reply.get("started_at")
    running = reply.get("running")
    if type(started_at) is not str or not started_at or type(running) is not bool:
        return _unknown("unexpected reply shape")
    same_start = started_at == recorded["started_at"]
    if status == "running" and running:
        return (RuntimeState("running", "the recorded start is running") if same_start
                else RuntimeState("restarted", "the container started again"))
    if status in ("exited", "dead") and not running:
        return (RuntimeState("stopped", "the recorded start has stopped") if same_start
                else RuntimeState("restarted", "the container started again"))
    return _unknown("the container status is not a proof")


def codespace_identity(reply: object) -> dict[str, Any]:
    """The identity to pin from one API reply for an available CodeSpace."""
    if type(reply) is not dict or reply.get("state") != "Available":
        return {}
    identity = {
        "kind": "codespace",
        "codespace_id": reply.get("id"),
        "owner_id": reply.get("owner"),
    }
    return identity if valid_codespace_identity(identity) else {}


def classify_codespace(reply: object, recorded: object) -> RuntimeState:
    """Classify one API reply for the pinned CodeSpace ``recorded``.

    The reply comes from the authenticated user's own codespace endpoint,
    so its owner is that user: an owner equal to the recorded one means the
    launching account answered.
    """
    if not valid_codespace_identity(recorded):
        return _unknown("no pinned CodeSpace identity")
    if reply is None:
        return _unknown("the CodeSpace query failed")
    if type(reply) is not dict or type(reply.get("state")) is not str:
        return _unknown("unexpected reply shape")
    if type(reply.get("id")) is not int or reply["id"] != recorded["codespace_id"]:
        return _unknown("a different CodeSpace answered")
    if type(reply.get("owner")) is not int or reply["owner"] != recorded["owner_id"]:
        return _unknown("a different account answered")
    kind = _CODESPACE_STATES.get(reply["state"])
    if kind is None:
        return _unknown("the CodeSpace state is not a proof")
    return RuntimeState(kind, "classified from the CodeSpace state")


def read_codespace(
    name: str, env: Mapping[str, str] | None, *, timeout: float = 30.0,
) -> object:
    """One read of the authenticated user's CodeSpace ``name``, or ``None``.

    ``env`` pins the launching account; ``None`` uses this process's
    environment. Unlike the availability check, a denied lookup never
    falls back to another account. Any failure is ``None``.
    """
    if not name or name.strip() != name:
        return None
    try:
        result = subprocess.run(
            [
                "gh", "api", f"/user/codespaces/{quote(name, safe='')}",
                "--method", "GET", "--hostname", "github.com",
                "--jq", "{id: .id, state: .state, owner: .owner.id}",
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, env=dict(env) if env is not None else None,
            creationflags=no_window_flags(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
