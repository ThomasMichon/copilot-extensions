"""Native process custody and durable settlement for a project Manager attempt."""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
from types import ModuleType
from collections.abc import Callable, Iterator, Mapping
from typing import Any


_LIMIT = 4096
_OUTCOMES = frozenset({"published", "rolled-back", "no-effect", "reconciled"})
_PUBLISHER = "worktree-manager.project-release-publisher"
_EFFECTS = "worktree-manager.project-release-effects"


class Attempt:
    def __init__(self, path: Path, publication: ModuleType, binding: dict[str, str]) -> None:
        self.path, self.publication, self.binding = path, publication, binding

    def read(self, name: str) -> dict[str, Any] | None:
        path = self.path / name
        state = self.publication.state_path(path, private=True, max_bytes=_LIMIT)
        if state is None:
            return None
        record = json.loads(
            self.publication.CopyPublication._bytes(path, state), object_pairs_hook=self.publication._pairs,
        )
        if not isinstance(record, dict):
            raise ValueError(f"Invalid Manager publication evidence: {name}")
        return record

    def _write(self, name: str, record: Mapping[str, object]) -> None:
        fd, temporary = self.publication._temporary_file(self.path, ".attempt-")
        path = Path(temporary)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write((json.dumps(dict(record), sort_keys=True) + "\n").encode())
                stream.flush()
                os.fsync(stream.fileno())
            self.publication._publish_receipt(path, self.path / name)
            if os.name != "nt":
                directory = os.open(self.path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        finally:
            path.unlink(missing_ok=True)

    def bind_publisher(self, *, start: bool) -> None:
        from zdd.process_exit import observe_original_exit

        process = self.read("publisher.json")
        if start:
            if process is not None or self.read("settlement.json") is not None:
                raise ValueError("Manager publication attempt has already started")
            self.claim("publisher.json", _PUBLISHER, revision=2)
        elif (
            process is None or process.get("schema") != _PUBLISHER
            or any(process.get(key) != value for key, value in self.binding.items())
            or type(process.get("pid")) is not int or process["pid"] <= 0
            or not isinstance(process.get("birth"), str) or not process["birth"]
            or not observe_original_exit(process["pid"], process["birth"])
        ):
            raise RuntimeError("Manager publisher exit is not established")

    def claim(self, name: str, schema: str, **fields: object) -> None:
        from zdd.diagnostics import process_start_time

        pid = os.getpid()
        birth = process_start_time(pid)
        if not birth:
            raise RuntimeError("Manager attempt cannot establish its native owner")
        self._write(name, {**self.binding, **fields, "schema": schema, "pid": pid, "birth": birth})

    def effects_possible(self) -> bool:
        record = self.read("effects.json")
        if record is not None and record != {**self.binding, "schema": _EFFECTS}:
            raise ValueError("Manager effect evidence belongs to another publication attempt")
        publisher = self.read("publisher.json")
        return record is not None or publisher is None or publisher.get("revision") != 2

    def begin_effects(self) -> None:
        publisher = self.read("publisher.json")
        if (
            publisher is None or publisher.get("schema") != _PUBLISHER or publisher.get("revision") != 2
            or any(publisher.get(key) != value for key, value in self.binding.items())
        ):
            raise RuntimeError("Manager publication lost its native claim")
        if not self.effects_possible():
            self._write("effects.json", {**self.binding, "schema": _EFFECTS})

    def settlement(self) -> str | None:
        record = self.read("settlement.json")
        if record is None:
            return None
        outcome = record.get("outcome")
        if not isinstance(outcome, str) or outcome not in _OUTCOMES or record != self._settlement(outcome):
            raise ValueError("Manager settlement belongs to another publication attempt")
        return outcome

    def _settlement(self, outcome: str) -> dict[str, str]:
        return {**self.binding, "schema": "worktree-manager.project-release-settlement", "outcome": outcome}

    def settle(self, outcome: str) -> None:
        previous = self.settlement()
        if outcome not in _OUTCOMES or previous not in (None, outcome):
            raise ValueError("Conflicting Manager publication settlement")
        if previous is None:
            self._write("settlement.json", self._settlement(outcome))


@contextmanager
def open_attempt(
    root: Path, slot: Path, token: str, publication: ModuleType, *, start: bool,
) -> Iterator[Attempt]:
    if re.fullmatch(r"[0-9a-f]{32}", token) is None:
        raise ValueError("Invalid Manager publication attempt")
    inputs = root / ".installer-inputs"
    workspace = inputs / "manager-project-release-stage"
    with publication.target_leases(inputs, [inputs / "manager-project-release-publisher"]):
        complete = slot / ".install-complete.json"
        state = publication.state_path(complete, max_bytes=65536)
        if state is None:
            raise ValueError("Manager publication slot has no completion evidence")
        digest = hashlib.sha256(publication.CopyPublication._bytes(complete, state)).hexdigest()
        attempt = Attempt(workspace, publication, {
            "root": str(root), "generation": slot.name, "completion": digest, "attempt": token,
        })
        record = attempt.read("custody.json")
        if (
            record is None or record.get("schema") != "worktree-manager.project-release-custody"
            or record.get("phase") != "publishing"
            or any(record.get(key) != attempt.binding[key] for key in ("generation", "completion", "attempt"))
        ):
            raise ValueError("Manager publication custody has changed")
        attempt.bind_publisher(start=start)
        yield attempt


@contextmanager
def open_staging(root: Path, evidence: Path, token: str, publication: ModuleType) -> Iterator[Callable[[], None]]:
    inputs = root / ".installer-inputs"
    workspace = inputs / "manager-project-release-stage"
    if re.fullmatch(r"[0-9a-f]{32}", token) is None or evidence != workspace / "adoption.json":
        raise ValueError("Manager staging evidence is outside the attempted workspace")
    with publication.target_leases(inputs, [inputs / "manager-project-release-stager"]):
        attempt = Attempt(workspace, publication, {"root": str(root), "stage_token": token})
        record = attempt.read("custody.json")
        if (
            record is None or record.get("schema") != "worktree-manager.project-release-custody"
            or record.get("phase") != "staging" or record.get("stage_token") != token
            or attempt.read("stager.json") is not None
        ):
            raise ValueError("Manager staging custody has changed")
        attempt.claim("stager.json", "worktree-manager.project-release-stager", revision=2)
        started = False

        def begin() -> None:
            nonlocal started
            attempt._write("staging-started.json", {
                **attempt.binding, "schema": "worktree-manager.project-release-staging-started",
            })
            started = True

        yield begin
        if started:
            attempt._write("staging-settled.json", {
                **attempt.binding, "schema": "worktree-manager.project-release-staging-settled",
            })
