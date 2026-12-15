"""Read-only Workers resource table and CLI entry points for local configuration."""

from __future__ import annotations

import argparse
from collections.abc import Mapping
import json
import os
import sys
import time
from typing import Any

from . import registrar_discovery as rd
from .config import overrides_path
from .overrides import overridden_off_ids
from .registrar import ProfileDeclaration, RegistrarError, _load_title
from .registrar_reconcile import declared_registration_id, declaration_to_registration
from .supervisor_registration import registration_override_ids
from .worker_instances import (
    ACTIVATION_CONSENT, OWNER, active_dir, digest, instance_dir, read_records,
    save_instance, templates, validate_configuration, _validate_dependencies,
)

SAVE_EFFECTS = (
    "Save only: persists a distinct user-local configuration on this CLI's local machine. "
    "Does not edit repository/plugin/template source, publish changes, start a service, "
    "create tasks, or launch agents. An already activated version continues unchanged."
)
ACTIVATE_EFFECTS = (
    "Save and Activate: saves locally and publishes this version to the existing supervisor's "
    "registrar directory pointer, clearing this instance's disable overrides. "
    "Reconciliation may start/restart worker processes, bind queued tasks, and, for "
    "loop templates, create agentic tasks. No second supervisor is started. "
    "Without a running supervisor activation remains pending; publication is not proof of running."
)
TEMPLATE_METADATA = {
    "worker-pool": ("Task worker pool", "Run eligible queued tasks with a bounded number of workers."),
    "repository-issue-loop": ("Repository issue worker", "Discover and reserve repository issues for one worker at a time."),
    "goal-driven": ("Issue goal driver", "Work on repository issue goals until their completion requirements are met."),
    "backlog-triager": ("Backlog triager", "Classify repository backlog issues using the configured evaluation policy."),
    "issue-reproducer": ("Issue reproducer", "Reproduce repository issues and evaluate the findings."),
    "effort-builder": ("Effort builder", "Turn repository issues into tracked implementation efforts."),
    "effort-driver": ("Effort driver", "Drive tracked efforts through their planned work and validation."),
    "reviewer": ("Pull request reviewer", "Discover, review and evaluate repository pull requests."),
    "pr-reviewer": (
        "PR service reviewer",
        "Subscribe to an agent-pull-requests service endpoint to create, steer and evaluate pull request review tasks.",
    ),
    "conflict-resolution": ("Pull request conflict resolver", "Reconcile conflicted pull requests under the repository's landing policy."),
}
TEMPLATE_DESCRIPTIONS = {name: description for name, (_, description) in TEMPLATE_METADATA.items()}


def _fields(name: str, document: dict[str, Any], repo_root: str = "") -> list[dict[str, Any]]:
    return [
        {"name": "name", "type": "text", "label": "Unique local instance name (immutable)", "default": name},
        {"name": "declaration", "type": "textarea", "label": "Complete declaration JSON", "default": json.dumps(document, indent=2)},
        {"name": "repo_root", "type": "text", "label": "Absolute repository root (required by issue/effort loops)", "default": repo_root},
    ]


def _template_defaults(fragment: dict[str, Any], *, name: str = "") -> dict[str, Any]:
    from .registrar_recipes import deep_merge
    if name == "pr-reviewer":
        return dict(deep_merge(fragment, {
            "repo": "",
            "task_label": "",
            "pr_service": {
                "target": "",
                "reviewer": "",
                "interval_seconds": 60,
            },
        }))
    if fragment["kind"] == "repository-issue-loop":
        return dict(deep_merge(fragment, {
            "repo": "", "source": "", "task_label": "", "cadence_seconds": 3600,
            "forge": {"provider": "github", "producer_login": ""},
            "reservation": {"label": "", "comment": True},
        }))
    if fragment["kind"] == "reviewer-loop":
        return dict(deep_merge(fragment, {
            "repo": "", "task_label": "",
            "emitter": {"command": [], "interval_seconds": 60},
            "evaluator": {"evaluator_spec": {"rules": []}},
        }))
    return fragment


def _observation() -> dict[str, Any]:
    from .remote_dispatch import local_machine
    from .supervisor_registration import supervisor_lease_scope
    from .supervisor_status_io import read_status, runtime_status_path
    scope = supervisor_lease_scope(local_machine(), os.environ.get("AGENT_DISPATCH_ENV", "default"))
    payload, error = read_status(runtime_status_path(scope))
    if error or not payload:
        return {"known": False, "reason": error or "no local supervisor receipt"}
    updated = payload.get("updated_at")
    if not isinstance(updated, (int, float)) or not 0 <= time.time() - updated <= 60:
        return {"known": False, "reason": "stale local supervisor receipt"}
    return {"known": True, **payload}


def _states(
    declarations: tuple[ProfileDeclaration, ...],
    overrides: set[str],
    observed: dict[str, Any],
) -> dict[str, Any]:
    ids = [declared_registration_id(d) for d in declarations]
    disabled = [
        d for d in declarations
        if registration_override_ids(declaration_to_registration(d, machine=None)) & overrides
    ]
    enabled = "disabled" if len(disabled) == len(declarations) else (
        "partly-disabled" if disabled else "enabled"
    )
    running = set(observed.get("running", ())).intersection(ids)
    activity = "unknown"
    if observed["known"]:
        activity = "observed-running" if running else "not-observed-running"
    return {
        "enabled": enabled, "activity": activity, "registration_ids": ids,
        "statistics": {
            "declarations": len(declarations),
            "lanes": sum(d.concurrency for d in declarations if d.kind == "supervised-lane"),
            "observed_running": len(running) if observed["known"] else None,
        },
        "lanes": sum(d.concurrency for d in declarations if d.kind == "supervised-lane"),
    }


def _code_span(value: str) -> str:
    delimiter = "`"
    while delimiter in value:
        delimiter += "`"
    return f"{delimiter} {value} {delimiter}"


def _cards(row: dict[str, Any], body: str) -> dict[str, Any]:
    if row.get("operator_unsupported_reason"):
        body += "\n\nOperator controls unavailable: " + row["operator_unsupported_reason"]
    body += (
        "\n\nAgent guidance and executable structure remain source-owned. "
        "Operator controls never accept declaration JSON. "
        "Use the advanced owning CLI for unsupported configuration."
    )
    if row.get("component_errors"):
        row.update(validity="metadata-error", pool_toggleable="false")
        body += "\n\nComponent metadata requires repair: " + "; ".join(row["component_errors"])
    if row.get("components"):
        body += f"\n\nComponents ({row['components_basis']}):\n\n" + "\n\n".join(
            f"{component['name']} ({component['kind']}, {component['id']})\n\n"
            f"Declared scopes: {json.dumps(component['repo_scopes'])}; "
            f"labels: {json.dumps(component['labels'])}.\n\n"
            f"Source document: {_code_span(component['source_path']) if component['source_path'] else 'not recorded'}\n\n"
            f"Content revision: {component['revision']}"
            for component in row["components"]
        )
    row["card"] = {"title": row["title"], "body": body}
    row["save_card"] = {"title": f"Save {row['title']}", "body": f"{body}\n\n{SAVE_EFFECTS}"}
    row["activate_card"] = {"title": f"Save and Activate {row['title']}", "body": f"{body}\n\n{ACTIVATE_EFFECTS}"}
    return row


def _declared_routing(declaration: ProfileDeclaration) -> tuple[list[str], list[str]]:
    if declaration.kind == "supervised-lane":
        return [declaration.repos], list(declaration.labels)
    spec = declaration.spec
    if declaration.kind == "emitter" and spec.get("ci_repair") is not None:
        from .producers.ci_repair import task_routing
        config = spec["ci_repair"]
        if not isinstance(config, Mapping):
            raise RegistrarError(f"{declaration.name}: CI repair routing requires an object")
        repo, labels = task_routing(config)
        if not isinstance(repo, str):
            raise RegistrarError(f"{declaration.name}: declared repo scope must be text")
        return [repo], labels
    if declaration.kind == "emitter" and spec.get("pr_service_reviewer") is not None:
        pr_cfg = spec["pr_service_reviewer"]
        if not isinstance(pr_cfg, Mapping):
            raise RegistrarError(f"{declaration.name}: PR service reviewer routing requires an object")
        pr_repo = pr_cfg.get("dispatch_repo")
        if pr_repo is not None and not isinstance(pr_repo, str):
            raise RegistrarError(f"{declaration.name}: declared repo scope must be text")
        pr_label = pr_cfg.get("task_label")
        if pr_label is not None and not isinstance(pr_label, str):
            raise RegistrarError(f"{declaration.name}: declared task_label must be text")
        return ([pr_repo] if pr_repo else []), ([pr_label] if pr_label else [])
    loop = next(
        (spec[key] for key in ("repository_issue_loop", "effort_driver_loop") if spec.get(key) is not None),
        None,
    ) if declaration.kind == "emitter" else None
    raw_schedules = spec.get("schedules") if declaration.kind == "schedule" else None
    entries: list[Any] = (
        list(raw_schedules)
        if declaration.kind == "schedule" and isinstance(raw_schedules, (list, tuple)) and raw_schedules
        else ([spec] if declaration.kind == "schedule" else [spec if loop is None else loop])
    )
    scopes: list[str] = []
    collected_labels: list[str] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise RegistrarError(f"{declaration.name}: routing metadata requires an object")
        entry_repo: Any = (
            "all" if declaration.kind == "evaluator" and entry.get("all_repos") else entry.get("repo")
        )
        if declaration.kind == "schedule":
            entry_repo = entry_repo or spec.get("default_repo")
        if entry_repo is not None and not isinstance(entry_repo, str):
            raise RegistrarError(f"{declaration.name}: declared repo scope must be text")
        if entry_repo:
            scopes.append(entry_repo)
        selected_labels: Any = [entry.get("task_label")] if loop is not None else entry.get("labels", ())
        if selected_labels is None:
            selected_labels = ()
        if not isinstance(selected_labels, (list, tuple)) or any(
            not isinstance(label, str) for label in selected_labels
        ):
            raise RegistrarError(f"{declaration.name}: declared labels must be a list of text")
        collected_labels.extend(selected_labels)
    return list(dict.fromkeys(scopes)), list(dict.fromkeys(collected_labels))


def _component_metadata(
    declarations: tuple[ProfileDeclaration, ...], *, basis: str, source_path: str | None = None,
) -> dict[str, Any]:
    """Project registrar identity without exposing executable specs or environment."""
    components = []
    for declaration in declarations:
        registration = declaration_to_registration(declaration, machine=None)
        scopes, labels = _declared_routing(declaration)
        components.append({
            "id": registration["id"],
            "name": declaration.name,
            "kind": registration["kind"],
            "declaration_kind": declaration.kind,
            "owner": declaration.owner,
            "repo_scope": scopes[0] if scopes else None,
            "repo_scopes": scopes,
            "labels": labels,
            "source_path": declaration.source_path or source_path,
            "revision": digest(registration),
        })
    if len(components) == 1:
        kind = components[0]["kind"]
    else:
        kind = "composite" if components else "unknown"
    return {
        "kind": kind,
        "components": components,
        "components_basis": basis,
    }


def _catalog_components(
    declarations: tuple[ProfileDeclaration, ...], *, basis: str, context: str, errors: list[str],
    source_path: str | None = None,
) -> dict[str, Any]:
    try:
        return {
            **_component_metadata(declarations, basis=basis, source_path=source_path),
            "component_errors": [],
        }
    except (RegistrarError, TypeError, ValueError) as exc:
        message = f"{context}: cannot project component metadata: {exc}"
        errors.append(message)
        return {
            "kind": "unknown", "components": [], "components_basis": "unknown",
            "component_errors": [message],
        }


def builtin_template_rows() -> list[dict[str, Any]]:
    from .worker_operator_inputs import builtin_fields, project
    rows: list[dict[str, Any]] = []
    for name, fragment in templates().items():
        kind = fragment["kind"]
        title, description = TEMPLATE_METADATA[name]
        prerequisite = (
            "Supply a unique instance name and complete JSON declaration. "
            + ("Requires repository root, repo, source, task_label, cadence_seconds, forge "
               "identity, reservation and any referenced evaluator/worker identity dependencies."
               if kind == "repository-issue-loop" else
               "Requires repo, task_label, pr_service (target, reviewer) and pool body inputs."
               if name == "pr-reviewer" else
               "Requires complete emitter discovery/evaluator policy and pool inputs."
               if kind == "reviewer-loop" else
               "Choose watched labels, placement/filter, capacity and worker body.")
        )
        if name == "worker-pool":
            prerequisite = (
                "Supply a unique local instance name, watched task label, repository scope "
                "and worker capacity. The headless worker body remains source-owned."
            )
        row = _cards({
            "id": f"template:{name}", "name": name, "title": title, "group": "Available templates",
            "description": description,
            "provenance": "agent-dispatch built-in recipe",
            "validity": "fragment" if name != "worker-pool" else "template",
            "enabled": "not-instantiated", "activity": "not-applicable",
            "editable": "false", "instantiable": "true", "prerequisites": prerequisite,
            "dependency_status": "inputs-required", "dependency_errors": [],
            "revision": digest(fragment), "fields": _fields("", _template_defaults(fragment, name=name)),
            "kind": kind, "components": [], "components_basis": "template",
        }, f"Template: {name}\n\n{prerequisite}\n\nValidation refuses missing inputs/dependencies "
           "before saving or publishing. The template/source remains unchanged.")
        project(row, builtin_fields(name))
        if row.get("operator_unsupported_reason"):
            row["card"]["body"] += "\n\nOperator controls unavailable: " + row["operator_unsupported_reason"]
        rows.append(row)
    return rows


def catalog() -> dict[str, Any]:
    """No mkdir, network clients, mutation, service ensure, or task access."""
    from functools import cache
    from plugin_activation import resolve_active_plugins
    from .overrides import load_overrides
    from .worker_templates import discover_templates
    from .worker_operator_inputs import project
    from .repository_resources import RepositoryResourceSnapshot

    activation = cache(resolve_active_plugins)
    errors: list[str] = []
    records = read_records(errors=errors)
    report = rd.RegistrarSources(activation_source=activation).refresh(emit_warnings=False)
    errors.extend(str(finding) for finding in report.combined.findings)
    if report.trusted_error:
        errors.append(report.trusted_error)
    overrides = overridden_off_ids(load_overrides(overrides_path()))
    observed = _observation()
    definitions: dict[str, Any] = {}
    resources = RepositoryResourceSnapshot(execution=False)
    provider_rows, template_discovery = discover_templates(
        activation(), _definitions=definitions, snapshot=resources,
    )
    rows: list[dict[str, Any]] = []
    for index, error in enumerate(errors):
        rows.append(_cards({
            "id": f"discovery-error:{index}", "title": "Discovery requires repair",
            "group": "Discovery errors", "description": error,
            "validity": "error", "enabled": "unknown", "activity": "unknown",
            "editable": "false", "instantiable": "false",
            "provenance": "registrar discovery",
            "kind": "error", "components": [], "components_basis": "unknown",
        }, error + "\n\nRun registrar doctor; unsafe mutations are refused."))
    local_names: set[str] = set()
    for record in records:
        conf = record["configuration"]
        draft_errors: list[str] = []
        declarations: tuple[ProfileDeclaration, ...] = ()
        try:
            _, declarations = validate_configuration(
                record["name"], conf["declaration"], conf["repo_root"], snapshot=resources,
            )
            _validate_dependencies(
                declarations, conf["repo_root"],
                available_declarations=report.combined.declarations,
                snapshot=resources,
            )
        except RegistrarError as exc:
            draft_errors.append(str(exc))
        publication = active_dir() / f"{record['name']}.json"
        active_conf: dict[str, Any] | None = None
        active_declarations: tuple[ProfileDeclaration, ...] = ()
        publication_errors: list[str] = []
        try:
            from .worker_instances import _regular
            _regular(publication)
            if publication.exists():
                payload = rd._decode(publication.read_text(encoding="utf-8"), ".json", where=str(publication))
                loaded_conf: dict[str, Any] = (
                    {"declaration": payload.get("configuration"), "repo_root": payload.get("repo_root", "")}
                    if payload.get("kind") == "user-worker-instance"
                    else {"declaration": payload, "repo_root": ""}
                )
                _, active_declarations = validate_configuration(
                    record["name"], loaded_conf["declaration"], loaded_conf["repo_root"],
                    snapshot=resources,
                )
                active_conf = loaded_conf
        except (RegistrarError, OSError, UnicodeError) as exc:
            publication_errors.append(f"{publication}: cannot read published configuration: {exc}")
            errors.extend(publication_errors)
        local_names.update(decl.name for decl in (*declarations, *active_declarations))
        runtime_declarations = active_declarations if active_conf is not None else declarations
        state = _states(runtime_declarations, overrides, observed)
        discovered_names = {
            decl.name for decl in report.combined.declarations if decl.owner == OWNER
        }
        discovered = bool(active_declarations) and all(
            decl.name in discovered_names for decl in active_declarations
        )
        published_revision = digest(active_conf) if active_conf is not None else None
        display_document = (active_conf or conf)["declaration"]
        try:
            title = _load_title(display_document.get("title"))
        except RegistrarError:
            title = None
        row: dict[str, Any] = {
            "id": record["id"], "name": record["name"], "title": title or record["name"],
            "group": "Configured",
            "description": display_document.get("description") or "User-local worker instance",
            "validity": "invalid" if draft_errors or publication_errors else "valid",
            "editable": "true", "instantiable": "false",
            "revision": record["revision"], "fields": _fields(record["name"], conf["declaration"], conf["repo_root"]),
            "provenance": record["source"]["id"], "source": record["source"],
            "publication": "published" if discovered else (
                "not-discovered" if active_conf is not None else "draft"
            ),
            "published_revision": published_revision,
            "draft_state": "matches-published" if published_revision == record["revision"]
            else "modified" if active_conf is not None else "unpublished",
            "draft_statistics": {
                "declarations": len(declarations),
                "lanes": sum(decl.concurrency for decl in declarations if decl.kind == "supervised-lane"),
            },
            "pool_toggleable": str(
                not errors and discovered and len(runtime_declarations) == 1
                and runtime_declarations[0].kind == "supervised-lane"
            ).lower(),
            "pool_name": runtime_declarations[0].name if len(runtime_declarations) == 1 else "",
            "owner": OWNER,
            "dependency_status": "invalid-or-missing" if draft_errors else "resolved",
            "dependency_errors": draft_errors,
            "publication_errors": publication_errors,
            **state,
            **_catalog_components(
                runtime_declarations, basis="published" if active_conf is not None else "draft",
                context=record["id"], errors=errors,
                source_path=str((publication if active_conf is not None else instance_dir() / f"{record['name']}.json").absolute()),
            ),
        }
        if publication_errors:
            row.update(
                publication="error", draft_state="publication-error",
                enabled="unknown", activity="unknown", pool_toggleable="false",
                pool_name="", lanes=None,
                statistics={"declarations": None, "lanes": None, "observed_running": None},
                kind="unknown", components=[], components_basis="unknown",
            )
        elif active_conf is None:
            row.update(enabled="not-published", activity="not-published")
        body = (
            f"{row['description']}\n\nInstance name: {record['name']}."
            f"\n\nSource: {row['provenance']} ({record['source']['revision']}). "
            f"Local publication: {row['publication']}; effective state: {row['enabled']}; "
            f"activity: {row['activity']}. Statistics: {json.dumps(row['statistics'])}."
            f"\n\nDraft: {row['draft_state']} ({record['revision']}); "
            f"draft capacity: {json.dumps(row['draft_statistics'])}. "
            f"Published revision: {published_revision or 'none'}."
        )
        if draft_errors:
            body += "\n\nUnmet draft prerequisites: " + "; ".join(draft_errors)
        if publication_errors:
            body += "\n\nPublished configuration requires repair: " + "; ".join(publication_errors)
        fleets = [d.fleet for d in runtime_declarations if d.fleet.enabled]
        if fleets:
            body += (
                "\n\nFleet transport requires SSH. Host reachability and remote "
                "runtime readiness are unknown here; the existing FleetSpawner probes "
                "them at dispatch time. An all-asleep fleet defers without reserving tasks."
            )
        project(
            row, None, record=record, definitions=definitions, activation=activation(), snapshot=resources,
        )
        rows.append(_cards(row, body))
    for declaration in report.combined.declarations:
        if declaration.owner == OWNER and declaration.name in local_names:
            continue
        row = {
            "id": f"source:{declared_registration_id(declaration)}",
            "name": declaration.name, "title": declaration.title or declaration.name,
            "group": "Source declarations",
            "description": declaration.description or f"{declaration.kind} declaration",
            "provenance": declaration.owner or "local",
            "source_path": declaration.source_path,
            "validity": "valid", "editable": "false", "instantiable": "false",
            "pool_toggleable": str(not errors and declaration.kind == "supervised-lane").lower(),
            "pool_name": declaration.name, "owner": declaration.owner or "local",
            **_states((declaration,), overrides, observed),
            **_catalog_components(
                (declaration,), basis="source",
                context=f"source:{declared_registration_id(declaration)}", errors=errors,
            ),
        }
        body = (f"{row['description']}\n\nDeclaration name: {declaration.name}."
                f"\n\nOwned by {row['provenance']}. "
                "Read-only here: edit through the owning repository/plugin configuration flow.")
        try:
            _validate_dependencies(
                (declaration,), "", available_declarations=report.combined.declarations,
                snapshot=resources,
            )
        except RegistrarError as exc:
            row.update(dependency_status="invalid-or-missing", dependency_errors=[str(exc)])
            body += f"\n\nUnmet prerequisite: {exc}"
        else:
            row.update(dependency_status="resolved", dependency_errors=[])
        if declaration.fleet.enabled:
            body += "\n\nFleet hosts are probed by FleetSpawner at dispatch time; readiness is unknown here."
        rows.append(_cards(row, body))
    rows.extend(builtin_template_rows())
    if errors:
        for row in rows:
            if "pool_toggleable" in row:
                row["pool_toggleable"] = "false"
    for row in provider_rows:
        if row["instantiable"] == "true":
            row["fields"] = _fields("", {}, row["source"]["root"])
            row["fields"][1]["label"] = "Declaration overrides JSON (recipe params supported)"
            _cards(row, row["card"]["body"])
        project(row, row.get("operator_parameters"))
        if row.get("operator_unsupported_reason"):
            row["card"]["body"] += "\n\nOperator controls unavailable: " + row["operator_unsupported_reason"]
    rows.extend(provider_rows)
    for index, finding in enumerate(template_discovery["findings"]):
        detail = f"{finding['source']}: {finding['reason']}: {finding['detail']}"
        rows.append({
            "id": f"template-error:{index}", "title": "Template discovery requires attention",
            "group": "Discovery errors", "finding_scope": "templates", "description": detail,
            "provenance": finding["source"], "kind": "error", "validity": "error",
            "enabled": "unknown", "activity": "not-applicable",
            "editable": "false", "instantiable": "false",
            "components": [], "components_basis": "unknown",
            "card": {"title": "Template discovery requires attention", "body": detail},
        })
    return {
        "schema_version": 1,
        "fetched_at": time.time(),
        "entries": rows,
        "summary": {
            "configured": len(records), "source_declarations": sum(r["group"] == "Source declarations" for r in rows),
            "templates": len(templates()) + len(provider_rows), "errors": errors,
            "template_discovery": template_discovery,
            "activity_known": observed["known"], "activity_reason": observed.get("reason"),
            "activity_updated_at": observed.get("updated_at"),
            "target": "CLI-local machine; independent of operational machine selection",
        },
    }


def command(args: argparse.Namespace) -> int:
    try:
        if args.workers_command == "catalog":
            if getattr(args, "stream", False):
                from .workers_catalog_stream import stream_catalog
                return stream_catalog()
            result = catalog()
        else:
            fields = {}
            for value in args.field:
                name, separator, content = value.partition("=")
                if not separator or name in fields:
                    raise RegistrarError("fields must be unique name=value pairs")
                fields[name] = content
            result = save_instance(
                args.id, args.revision, fields,
                activate=args.activate, consent=args.consent,
                operator_inputs=getattr(args, "operator_inputs", False),
            )
        print(json.dumps(result, indent=2))
        return 1 if result.get("activation") == "failed" else 0
    except (RegistrarError, OSError, ValueError, KeyError, TypeError) as exc:
        if getattr(args, "stream", False):
            print(json.dumps({"type": "error", "message": f"Workers discovery failed: {exc}"}), flush=True)
        print(f"agent-dispatch workers: {exc}", file=sys.stderr)
        return 2


def register_commands(sub: Any) -> None:
    listing = sub.add_parser("catalog", help="read-only local worker instances, source declarations and templates")
    listing.add_argument("--stream", action="store_true", help="stream known templates before source discovery")
    listing.set_defaults(func=command)
    save = sub.add_parser("save", help="save user-local configuration; activation requires explicit consent")
    save.add_argument("id")
    save.add_argument("--revision", required=True)
    save.add_argument("--field", action="append", default=[])
    save.add_argument("--operator-inputs", action="store_true",
                      help="accept only source-declared operator controls, never declaration overrides")
    save.add_argument("--activate", action="store_true")
    save.add_argument("--consent", choices=[ACTIVATION_CONSENT])
    save.set_defaults(func=command)
