"""Use the existing Worktrees claim owner, never the wake transport."""

from __future__ import annotations

import json
import re
import shlex
import shutil
import sys
from dataclasses import dataclass
from typing import Any, Protocol

from . import remote_dispatch
from .procutil import run_agent_worktrees_capture, run_ssh_capture
from .queue_records import TaskError

OWNER_PART = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
NONCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@-]{0,255}")
HELD = frozenset({"active", "at-rest"})
COMPLETE_TASK_OWNERS = "complete-local-task-claim-owners/v1"


class ClaimOwnerUnavailable(TaskError):
    """The original owner could not be contacted; a read can be retried."""


@dataclass(frozen=True)
class ClaimOwner:
    machine: str
    project: str
    worktree: str

    @classmethod
    def parse(cls, raw: str) -> ClaimOwner:
        parts = raw.split("/")
        if len(parts) != 3 or not all(OWNER_PART.fullmatch(part) for part in parts):
            raise TaskError("an exact machine/project/worktree owner reference is required")
        return cls(*parts)

    @property
    def ref(self) -> str:
        return f"{self.machine}/{self.project}/{self.worktree}"


@dataclass(frozen=True)
class ClaimEvidence:
    record_nonce: str
    claim_nonce: str
    state: str

    @property
    def pins(self) -> tuple[str, str]:
        return self.record_nonce, self.claim_nonce


class WaiterClaimProvider(Protocol):
    def observe(self, host: str, owner: ClaimOwner, ref: str) -> ClaimEvidence: ...

    def settle(
        self, host: str, owner: ClaimOwner, ref: str, expected: ClaimEvidence,
    ) -> None: ...


class WorktreesWaiterClaims:
    def _invoke(self, host: str, owner: ClaimOwner, *args: str) -> dict[str, Any]:
        if not OWNER_PART.fullmatch(host):
            raise TaskError("retained waiter host is not an exact route")
        argv = ["--project", owner.project, *args, "--json"]
        try:
            local = remote_dispatch.local_machine()
            if not local:
                raise ClaimOwnerUnavailable("local coordinator route is unknown")
            if host.casefold() == local.casefold():
                result = run_agent_worktrees_capture(*argv, timeout=8)
            else:
                # The Dispatch compatibility SSH runner does not own Windows
                # ProxyCommand/ProxyJump descendants through a broker.
                if sys.platform == "win32":
                    raise TaskError("remote claim closeout requires a non-Windows coordinator")
                ssh = shutil.which("ssh")
                if not ssh:
                    raise ClaimOwnerUnavailable("original workspace owner is unavailable")
                command = shlex.join(["agent-worktrees", *argv])
                result = run_ssh_capture(
                    [ssh, "-o", "BatchMode=yes", "-o", "ConnectTimeout=3", host, command],
                    timeout=8,
                )
            if result is None or result.returncode == 255:
                raise ClaimOwnerUnavailable("original workspace owner is unavailable")
            try:
                value = json.loads(result.stdout)
            except ValueError as exc:
                raise TaskError("original workspace owner returned unqualified evidence") from exc
            if (
                args[:2] == ("claims", "owner") and isinstance(value, dict)
                and value.get("protocol") == COMPLETE_TASK_OWNERS
                and value.get("complete") is False
                and value.get("error") == "inventory_unavailable"
            ):
                raise ClaimOwnerUnavailable("complete original workspace inventory is unavailable")
            if result.returncode:
                raise TaskError("original workspace owner did not confirm the requested operation")
        except (OSError, ValueError, RuntimeError) as exc:
            if isinstance(exc, TaskError):
                raise
            raise ClaimOwnerUnavailable("original workspace owner is unavailable") from exc
        if not isinstance(value, dict) or value.get("error") or value.get("deferred"):
            raise TaskError("original workspace owner returned unqualified evidence")
        return value

    def _binding(self, host: str, owner: ClaimOwner, ref: str) -> tuple[str, str]:
        response = self._invoke(host, owner, "claims", "binding", ref, "--owner-ref", owner.ref)
        binding = response.get("claim_binding")
        if not isinstance(binding, dict) or any(
            binding.get(key) != expected for key, expected in {
                "contract": "context-handoff-creator-claim/v1",
                "kind": "task", "ref": ref, "machine": owner.machine,
                "project": owner.project, "worktree_id": owner.worktree,
            }.items()
        ):
            raise TaskError("workspace claim does not identify the original owner")
        record, claim = binding.get("creation_nonce"), binding.get("claim_nonce")
        if not isinstance(record, str) or not NONCE.fullmatch(record):
            raise TaskError("workspace incarnation is unqualified")
        if not isinstance(claim, str) or not NONCE.fullmatch(claim):
            raise TaskError("claim incarnation is unqualified")
        return record, claim

    def observe(self, host: str, owner: ClaimOwner, ref: str) -> ClaimEvidence:
        pins = self._binding(host, owner, ref)
        response = self._invoke(
            host, owner, "claims", "owner", "task", ref, "--all-states", "--require-complete",
        )
        matches = response.get("owners")
        if (
            response.get("protocol") != COMPLETE_TASK_OWNERS
            or response.get("complete") is not True
            or response.get("kind") != "task" or response.get("ref") != ref
            or not isinstance(matches, list) or len(matches) != 1
            or not isinstance(matches[0], dict) or matches[0].get("owner_ref") != owner.ref
        ):
            raise TaskError("original claim owner is missing or ambiguous")
        state = matches[0].get("state")
        if state not in (*HELD, "released") or self._binding(host, owner, ref) != pins:
            raise TaskError("original claim changed or is not in a supported state")
        return ClaimEvidence(*pins, state)

    def settle(
        self, host: str, owner: ClaimOwner, ref: str, expected: ClaimEvidence,
    ) -> None:
        result = self._invoke(
            host, owner, "claims", "settle", ref, "--owner-ref", owner.ref, "--released",
            "--release-if-held",
            "--expected-record-nonce", expected.record_nonce,
            "--expected-claim-nonce", expected.claim_nonce, "--expected-kind", "task",
        )
        if (
            result.get("worktree_id") != owner.worktree or result.get("ref") != ref
            or result.get("disposition") != "released"
            or type(result.get("already_released")) is not bool
        ):
            raise TaskError("workspace owner did not acknowledge the exact settlement")
