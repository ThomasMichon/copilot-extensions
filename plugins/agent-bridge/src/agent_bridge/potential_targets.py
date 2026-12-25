"""Pure potential-placement projection, separate from conversation inventory."""

from __future__ import annotations

from typing import Any

CAPABILITY = "potential_targets"
VERSION = 1
KINDS = {"worktree", "root", "agent", "venue", "remote_acp"}
_FIELDS = (
    "kind", "handle", "owner", "project", "projects", "global_scope", "machine",
    "namespace", "directory", "source", "observation", "declared_state", "session_count",
)
_AssignmentIdentity = tuple[str, str | None, str, str, str | None, str | None]


def _assignment_identity(
    row: dict[str, Any], *, owner_key: str,
) -> _AssignmentIdentity | None:
    owner, directory = row.get(owner_key), row.get("directory")
    project, transport = row.get("project"), row.get("transport")
    if not (
        isinstance(owner, str) and owner and isinstance(directory, str) and directory
        and (project is None or isinstance(project, str)) and isinstance(transport, dict)
    ):
        return None
    kind, host, user = transport.get("type"), transport.get("host"), transport.get("user")
    if not (
        isinstance(kind, str) and kind and (host is None or isinstance(host, str))
        and (user is None or isinstance(user, str))
    ):
        return None
    return owner, project, directory, kind, host, user


def _assignment(row: dict[str, Any], sessions: list[dict[str, Any]]) -> dict[str, Any]:
    matches = []
    for session in sessions:
        if session.get("status") == "ended":
            continue
        if not (
            row.get("owner") and row.get("directory") and row.get("transport") is not None
            and session.get("agent_name") == row["owner"]
            and session.get("project") == row.get("project")
            and session.get("directory") == row["directory"]
            and session.get("transport") == row["transport"]
        ):
            continue
        retained_machine = session.get("machine")
        if retained_machine is not None and not (
            isinstance(retained_machine, str) and isinstance(row.get("machine"), str)
            and retained_machine.casefold() == row["machine"].casefold()
        ):
            continue
        if row["kind"] == "worktree":
            if session.get("worktree_id") != row["handle"]:
                continue
        elif session.get("agent_name") != row["handle"]:
            continue
        matches.append(session)
    native = {
        item["native_session_id"] for item in matches if item.get("native_session_id")
    }
    if row.get("last_session_id"):
        native.add(row["last_session_id"])
    managed = {item["session_id"] for item in matches if item.get("session_id")}
    count = row.get("session_count")
    history = type(count) is int and count > 0
    return {
        "status": (
            "conflict" if len(native) > 1 or not native and len(managed) > 1
            else "assigned" if native or managed or history else "unknown"
        ),
        "native_session_ids": sorted(native),
        "managed_session_ids": sorted(managed),
    }


def project(
    targets: list[dict[str, Any]], sessions: list[dict[str, Any]], sources: dict[str, Any],
    *, project: str | None = None, all_projects: bool = False,
    machine: str | None = None, namespace: str | None = None,
) -> dict[str, Any]:
    """Cached identity is evidence of assignment, never proof of a free slot."""
    if not project and not all_projects:
        raise ValueError("select a project or explicitly select all projects")
    by_identity: dict[_AssignmentIdentity, list[dict[str, Any]]] = {}
    for session in sessions:
        if session.get("status") == "ended":
            continue
        identity = _assignment_identity(session, owner_key="agent_name")
        if identity is not None:
            by_identity.setdefault(identity, []).append(session)
    rows = []
    for target in targets:
        if not all_projects and not (
            target.get("project") == project or project in (target.get("projects") or [])
            or target.get("global_scope") is True
        ):
            continue
        if machine is not None and target.get("machine") != machine:
            continue
        if namespace is not None and target.get("namespace") != namespace:
            continue
        identity = _assignment_identity(target, owner_key="owner")
        assignment = _assignment(
            target, by_identity.get(identity, []) if identity is not None else [],
        )
        row = {key: target[key] for key in _FIELDS if key in target}
        row["assignment"] = assignment
        row["allocation"] = {
            "behavior": (
                "inspect-conflict" if assignment["status"] == "conflict"
                else "explicit-resume" if target["kind"] == "worktree"
                and assignment["status"] == "assigned" else "owner-defined"
            ),
            "admission": "required",
            "supports_worktrees": target.get("supports_worktrees"),
        }
        rows.append(row)
    return {
        "version": VERSION, "targets": rows, "sources": sources,
        "complete": bool(sources) and all(
            source.get("complete") is True for source in sources.values()
        ),
        "admission_checked": False,
    }


def validate_report(value: Any) -> dict[str, Any]:
    """Reject an older or malformed provider instead of falling back to targets."""
    if not (
        isinstance(value, dict) and type(value.get("version")) is int
        and value["version"] == VERSION and type(value.get("complete")) is bool
        and value.get("admission_checked") is False
        and isinstance(value.get("sources"), dict) and isinstance(value.get("targets"), list)
    ):
        raise ValueError("unconfirmed potential-placement report")
    if any(
        not isinstance(source, dict) or type(source.get("complete")) is not bool
        for source in value["sources"].values()
    ) or value["complete"] != (
        bool(value["sources"]) and all(
            source["complete"] is True for source in value["sources"].values()
        )
    ):
        raise ValueError("unconfirmed potential-placement sources")
    for row in value["targets"]:
        if not (
            isinstance(row, dict) and isinstance(row.get("kind"), str) and row["kind"] in KINDS
            and isinstance(row.get("handle"), str) and row["handle"]
            and isinstance(row.get("assignment"), dict)
            and row["assignment"].get("status") in ("unknown", "assigned", "conflict")
            and all(isinstance(row["assignment"].get(key), list) and all(
                isinstance(item, str) and item for item in row["assignment"][key]
            ) for key in ("native_session_ids", "managed_session_ids"))
            and isinstance(row.get("allocation"), dict)
            and row["allocation"].get("admission") == "required"
            and row["allocation"].get("behavior") in (
                "owner-defined", "explicit-resume", "inspect-conflict",
            )
            and (row["allocation"].get("supports_worktrees") is None
                 or type(row["allocation"]["supports_worktrees"]) is bool)
        ):
            raise ValueError("unconfirmed potential placement")
    return value
