"""Relevance admission through the existing fresh registrar and merge owners."""

from __future__ import annotations

import json
import sqlite3
from threading import Condition, Lock

from .pool_source_snapshot import DeclarationRead, read_supervisor_declarations
from .pool_source_snapshot import local_input_revision
from .queue_records import TaskError
from .queue_relevance_registration import EffectiveRelevanceSources, RelevanceAdmission, RelevanceRegistration
from .registrar_discovery import RegistrarSources
from .registrar_reconcile import declaration_to_registration, declared_registrations, runs_on_machine
from .supervisor_registration import merge_registration_sources, registration_override_ids


class RelevanceSource:
    def __init__(self, sources: RegistrarSources | None = None) -> None:
        self.sources = sources if sources is not None else RegistrarSources()
        self._lock = Lock()
        self._cond = Condition(self._lock)
        self._inflight_gen = 0
        self._completed_gen = 0
        self._last_observation: DeclarationRead | None = None
        self._last_failure: str | None = None

    def resolve(
        self, conn: sqlite3.Connection, selector: RelevanceRegistration,
    ) -> EffectiveRelevanceSources:
        return self.prepare()(conn, selector)

    def _observe(self) -> tuple[DeclarationRead | None, str | None]:
        """Coalesce concurrent discovery refreshes (single-flight) to prevent lock convoys."""
        with self._cond:
            if self._inflight_gen > self._completed_gen:
                target_gen = self._inflight_gen
                while self._completed_gen < target_gen:
                    self._cond.wait()
                return self._last_observation, self._last_failure
            self._inflight_gen += 1
            my_gen = self._inflight_gen
        observation: DeclarationRead | None = None
        failure: str | None = None
        try:
            observation = read_supervisor_declarations(self.sources, legacy=True)
        except (OSError, ValueError, RuntimeError) as exc:
            failure = f"relevance effective registrar source is unavailable: {exc}"
        except BaseException as exc:
            failure = f"relevance effective registrar source failed unexpectedly: {exc}"
            raise
        else:
            failure = None if observation.complete else "relevance effective registrar source is incomplete"
        finally:
            with self._cond:
                self._last_observation = observation
                self._last_failure = failure
                self._completed_gen = my_gen
                self._cond.notify_all()
        return observation, failure

    def prepare(self) -> RelevanceAdmission:
        """Discover once per HTTP request (coalesced across concurrent callers), before any queue write lock."""
        observation, failure = self._observe()

        def admit(conn: sqlite3.Connection, selector: RelevanceRegistration) -> EffectiveRelevanceSources:
            if failure is not None or observation is None:
                raise TaskError(failure or "relevance effective registrar source is unavailable")
            return self._resolve(conn, selector, observation)

        return admit

    @staticmethod
    def _resolve(
        conn: sqlite3.Connection, selector: RelevanceRegistration, observation: DeclarationRead,
    ) -> EffectiveRelevanceSources:
        machine, env = selector.machine, selector.env
        declared = declared_registrations(observation, machine=machine, env=env)
        foreign_emitters = tuple(
            declaration_to_registration(decl, machine=None, env=env)
            for decl in observation
            if decl.kind == "emitter" and not runs_on_machine(decl, machine)
        )
        direct, local_direct, other = [], [], {}
        for row in conn.execute("SELECT * FROM registrations").fetchall():
            if row["id"].startswith("declared:"):
                continue
            item = dict(row)
            item["spec"] = json.loads(row["spec"])
            if (row["machine"], row["env"]) == (machine, env):
                local_direct.append(item)
            if (row["machine"], row["env"], row["status"]) == (machine, env, "active"):
                direct.append(item)
            else:
                other[item["id"]] = item
        merged = merge_registration_sources(direct, declared)
        if selector.registration_id in merged.replacements:
            raise TaskError("relevance direct registration is superseded by its effective declaration")
        predecessors: dict[str, frozenset[str]] = {}
        hold_replacements = merge_registration_sources(local_direct, declared).replacements
        registrations = {
            **{rid: reg for rid, reg in other.items() if rid not in hold_replacements},
            **merged.registrations,
        }
        for reg in local_direct:
            if replacement := hold_replacements.get(reg["id"]):
                predecessors[replacement] = (
                    predecessors.get(replacement, frozenset()) | registration_override_ids(reg)
                )
        revision = local_input_revision([
            {key: reg.get(key) for key in ("id", "kind", "spec", "machine", "env", "status", "owner")}
            for reg in sorted(
                [*registrations.values(), *foreign_emitters], key=lambda reg: reg["id"],
            )
        ], {key: sorted(tokens) for key, tokens in predecessors.items()})
        return EffectiveRelevanceSources(registrations, revision, foreign_emitters, predecessors)
