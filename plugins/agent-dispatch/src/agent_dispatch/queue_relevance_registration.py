"""Resolve registered relevance scope under the task decision's SQLite lock."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import json
import sqlite3
from typing import Any

from .identity import canonicalize_remote
from .queue_common import Task
from .queue_records import TaskError
from .registrations import RegistrationKind, RegistrationStatus
from .supervisor_registration import registration_override_ids


@dataclass(frozen=True)
class RelevanceRegistration:
    registration_id: str
    machine: str
    env: str
    revision: int | None = None
    effective_revision: str | None = None


@dataclass(frozen=True)
class EffectiveRelevanceSources:
    registrations: dict[str, dict[str, Any]]
    revision: str
    foreign_emitters: tuple[dict[str, Any], ...] = ()
    predecessor_override_ids: dict[str, frozenset[str]] = field(default_factory=dict)


@dataclass(frozen=True)
class ResolvedRelevanceScope:
    scope: tuple[str, str, str]
    effective_revision: str | None = None
    emitter_spec_revision: str | None = None


RelevanceAdmission = Callable[[sqlite3.Connection, RelevanceRegistration], EffectiveRelevanceSources]


def registration_revision(conn: sqlite3.Connection) -> int:
    return int(
        conn.execute(
            "SELECT registration_revision FROM pool_catalog_clock WHERE singleton=1",
        ).fetchone()["registration_revision"]
    )


def _emitters_for_source(
    effective: EffectiveRelevanceSources, source: str | None, origin: str | None,
) -> list[dict[str, Any]]:
    return [
        item for item in (*effective.registrations.values(), *effective.foreign_emitters)
        if item["kind"] == RegistrationKind.EMITTER
        and ((spec := item["spec"]).get("source") or "emitter", spec.get("id")) == (source, origin)
    ]


def emitter_candidate_scope(
    conn: sqlite3.Connection, selector: RelevanceRegistration, *, admission: RelevanceAdmission,
    disabled_ids: frozenset[str],
) -> tuple[str, str, str, str | None]:
    effective = admission(conn, selector)
    reg = effective.registrations.get(selector.registration_id)
    if reg is None or reg["kind"] != RegistrationKind.EMITTER or not _local_active(reg, selector):
        raise TaskError("relevance needs an active emitter in the executing local scope")
    if _held(reg, disabled_ids, effective.predecessor_override_ids):
        raise TaskError("relevance registration is disabled by operator override")
    spec = reg["spec"]
    config = spec.get("relevance")
    repo = config.get("task_repo") if isinstance(config, dict) else None
    if (
        not isinstance(repo, str) or not repo or "\0" in repo or canonicalize_remote(repo) != repo
        or spec.get("task_output") != "json" or not spec.get("command")
    ):
        raise TaskError("relevance task discovery needs a repository-scoped command emitter")
    source, origin = spec.get("source") or "emitter", spec["id"]
    if _emitters_for_source(effective, source, origin) != [reg]:
        raise TaskError("relevance emitter attribution is ambiguous across registrations")
    return repo, source, origin, spec.get("evaluator_ref")


def resolve_registration(
    conn: sqlite3.Connection, task: Task, selector: RelevanceRegistration, *,
    disabled_ids: frozenset[str], require_revision: bool,
    admission: RelevanceAdmission | None = None,
) -> ResolvedRelevanceScope:
    """Resolve source ownership under the same queue transaction as the decision."""
    for value in (selector.registration_id, selector.machine, selector.env):
        if not isinstance(value, str) or not value.strip() or value != value.strip():
            raise TaskError("relevance registration needs an explicit id, machine and environment")
    current_revision = registration_revision(conn)
    if require_revision and (
        type(selector.revision) is not int or selector.revision != current_revision
    ):
        raise TaskError("relevance registration revision changed; refresh the source check")
    if admission is not None:
        effective = admission(conn, selector)
        registrations, effective_revision = effective.registrations, effective.revision
        predecessor_overrides = effective.predecessor_override_ids
    else:
        if selector.registration_id.startswith("declared:"):
            raise TaskError("declared relevance scope requires effective registrar admission")
        registrations = {}
        for row in conn.execute("SELECT * FROM registrations").fetchall():
            row_reg = dict(row)
            row_reg["spec"] = json.loads(row["spec"])
            registrations[row_reg["id"]] = row_reg
        effective = EffectiveRelevanceSources(registrations, "")
        effective_revision = None
        predecessor_overrides = {}
    reg = registrations.get(selector.registration_id)
    if reg is None or not _local_active(reg, selector):
        raise TaskError("relevance needs an active registration in the executing local scope")
    if _held(reg, disabled_ids, predecessor_overrides):
        raise TaskError("relevance registration is disabled by operator override")
    extended = reg["id"].startswith("declared:") or reg["kind"] == RegistrationKind.EVALUATOR
    if extended and effective_revision is None:
        raise TaskError("relevance scope requires effective registrar admission")
    if require_revision and (
        (extended and selector.effective_revision is None)
        or (selector.effective_revision is not None and selector.effective_revision != effective_revision)
    ):
        raise TaskError("relevance effective registration revision changed; refresh the source check")
    emitters = _emitters_for_source(effective, task.source, task.origin_ref)
    if len(emitters) > 1:
        raise TaskError("relevance emitter attribution is ambiguous across registrations")
    if task.kind != "finite" or len(emitters) != 1:
        raise TaskError("relevance registration does not match this finite task's source")
    emitter = emitters[0]
    spec = emitter["spec"]
    if (
        not _local_active(emitter, selector)
        or _held(emitter, disabled_ids, predecessor_overrides)
    ):
        raise TaskError("relevance companion emitter is unavailable or disabled by operator override")
    is_command_emitter = spec.get("task_output") == "json" and bool(spec.get("command"))
    is_pr_service_emitter = (
        isinstance(spec.get("pr_service_reviewer"), dict)
        and isinstance(spec.get("relevance"), dict)
        and spec["relevance"].get("builtin") == "pr_service_reviewer"
    )
    if not is_command_emitter and not is_pr_service_emitter:
        raise TaskError(
            "relevance requires a task-authoring command emitter or built-in pr_service_reviewer emitter"
        )
    if reg["kind"] == RegistrationKind.EVALUATOR:
        from .verification import _evaluator_for_task

        candidates = [
            (item["spec"], item) for item in registrations.values()
            if item["kind"] == RegistrationKind.EVALUATOR
            and item["status"] == RegistrationStatus.ACTIVE
            and item["machine"] in (None, selector.machine) and item["env"] == selector.env
        ]
        selected = _evaluator_for_task(
            candidates, repo=task.repo, evaluator_ref=task.evaluator_ref,
        ) if task.evaluator_ref else None
        if (
            selected is not reg or not task.evaluator_ref
            or spec.get("evaluator_ref") != task.evaluator_ref
        ):
            raise TaskError("relevance evaluator does not match this emitter's repo/evaluator scope")
    elif reg["kind"] != RegistrationKind.EMITTER or reg["id"] != emitter["id"]:
        raise TaskError("relevance registration does not match this finite task's source")
    elif (
        isinstance(relevance := spec.get("relevance"), dict)
        and "task_repo" in relevance
    ):
        if (task.repo, task.evaluator_ref) != (relevance["task_repo"], spec.get("evaluator_ref")):
            raise TaskError("relevance task does not match emitter repository/evaluator scope")
        if require_revision and task.hold_reason is not None:
            raise TaskError("relevance task is held by an operator")
    from .task_relevance_contract import emitter_spec_revision

    return ResolvedRelevanceScope(
        (str(task.repo or ""), str(task.source or ""), str(task.origin_ref or "")),
        effective_revision,
        emitter_spec_revision(spec),
    )


def _local_active(reg: dict[str, Any], selector: RelevanceRegistration) -> bool:
    return bool(
        reg["status"] == RegistrationStatus.ACTIVE
        and reg["machine"] == selector.machine and reg["env"] == selector.env
    )


def _held(reg: dict[str, Any], disabled_ids: frozenset[str], predecessors: dict[str, frozenset[str]]) -> bool:
    return bool((
        registration_override_ids(reg) | predecessors.get(reg["id"], frozenset())
    ) & disabled_ids)
