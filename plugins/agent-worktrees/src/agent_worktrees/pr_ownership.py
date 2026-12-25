"""Recorded PR ownership from an already admitted worktree snapshot."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from . import controller_lineage, tracking

RecordKey = tuple[str, str]
RecordResolver = Callable[[str, str, str], tracking.WorktreeRecord | None]


class OwnershipSnapshot:
    """Reuse controller lineage without reading session trees or other cells."""

    def __init__(
        self,
        records: Mapping[RecordKey, tracking.WorktreeRecord],
        resolve_record: RecordResolver,
        *,
        local_machine: str,
    ) -> None:
        self.records = records
        self.resolve_record = resolve_record
        self.local_machine = local_machine
        self.session_targets: dict[str, set[RecordKey]] = {}
        for key, record in records.items():
            for entry in record.sessions or ():
                self.session_targets.setdefault(entry.session_id, set()).add(key)

    def _target(
        self, child: tracking.WorktreeRecord, relation: tracking.ControllerRelation,
    ) -> controller_lineage.ControllerTarget:
        ref = tracking.parse_claim_ref(relation.controller_ref) if relation.controller_ref else None
        session_id = relation.controller_session_id or (ref.session if ref else None)
        if ref is not None:
            project = ref.project or child.repo
            record = self.resolve_record(
                ref.machine or child.execution_machine, project, ref.worktree_id,
            )
            return (
                "local" if record is not None else "outside-snapshot",
                project, ref.worktree_id, session_id,
            )
        if relation.controller_ref:
            return "invalid-ref", child.repo, None, session_id
        if not session_id:
            return "missing-session", child.repo, None, None
        targets = self.session_targets.get(session_id, set())
        if len(targets) != 1:
            return (
                "ambiguous" if targets else "outside-snapshot",
                child.repo, None, session_id,
            )
        project, worktree_id = next(iter(targets))
        return "local", project, worktree_id, session_id

    def observe(self, record: tracking.WorktreeRecord) -> dict[str, object]:
        """Return recorded binding and origin separately from held PR claims."""
        findings = controller_lineage.controller_findings(
            record,
            record_loader=lambda project, identity: self.records.get((project, identity)),
            local_machine=self.local_machine,
            target_resolver=self._target,
        )
        for finding in findings:
            project = finding.get("controller_project")
            worktree_id = finding.get("controller_worktree_id")
            controller = (
                self.records.get((project, worktree_id))
                if isinstance(project, str) and isinstance(worktree_id, str)
                and finding["status"] != "outside-snapshot" else None
            )
            bound = controller.resolved_head_session if controller is not None else None
            finding["bound_session_id"] = bound
            status = finding["status"]
            if status == "resolved":
                binding = "current" if bound == finding.get("terminal_session_id") else "stale"
            elif status in ("ambiguous", "cycle"):
                binding = "ambiguous"
            elif status == "ended":
                binding = "ended"
            elif status == "controller-terminal":
                binding = "stale"
            else:
                binding = "unavailable"
            finding["binding_status"] = binding
        head = record.resolved_head_session
        entry = record.session_entry(head) if head else None
        return {
            "version": 1,
            "liveness": "not-observed",
            "claim_owner_ref": record.owner_ref,
            "origin_session_id": record.parent_session,
            "bound_session_id": head,
            "bound_session_state": entry.state if entry else None,
            "head_revision": record.head_revision,
            "controller_metadata_opaque": record.controller_metadata_opaque,
            "controllers": findings,
        }


def validate_ownership(value: object) -> None:
    """Validate optional version-one observations without requiring old peers."""
    if not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] != 1:
        raise ValueError("The selected cell returned unsupported PR ownership data")
    if (
        value.get("liveness") != "not-observed"
        or type(value.get("head_revision")) is not int
        or type(value.get("controller_metadata_opaque")) is not bool
        or not isinstance(value.get("controllers"), list)
        or any(value.get(key) is not None and not isinstance(value[key], str) for key in (
            "claim_owner_ref", "origin_session_id", "bound_session_id", "bound_session_state",
        ))
    ):
        raise ValueError("The selected cell returned invalid PR ownership data")
    for finding in value["controllers"]:
        if (
            not isinstance(finding, dict)
            or not isinstance(finding.get("status"), str)
            or finding.get("binding_status") not in (
                "current", "stale", "unavailable", "ambiguous", "ended",
            )
            or finding.get("relation_state") not in ("active", "ended")
            or type(finding.get("relation_revision")) is not int
            or (finding.get("head_revision") is not None and type(finding["head_revision"]) is not int)
            or any(finding.get(key) is not None and not isinstance(finding[key], str) for key in (
                "controller_ref", "controller_session_id", "controller_project",
                "controller_worktree_id", "controller_machine", "terminal_session_id",
                "bound_session_id", "remote_session_id", "next_session_id",
            ))
            or any(
                key in finding and (
                    not isinstance(finding[key], list)
                    or any(not isinstance(item, str) for item in finding[key])
                ) for key in ("lineage", "successors")
            )
        ):
            raise ValueError("The selected cell returned invalid PR controller data")
